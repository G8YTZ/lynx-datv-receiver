#!/usr/bin/env python3
"""The Remote Rx's Wi-Fi, set from the hub's page, with a way back.

Runs as root every 30 seconds (lynx-wifi.timer). Two jobs:

1. Networks from the hub. lynx-slave leaves the hub's list in
   /var/lib/lynx-slave/wifi.json; they become NetworkManager profiles
   named lynx-wifi-1, -2 ... in the order given (the first is preferred).
   Profiles not made here (the one set when the card was written, say)
   are never touched, so the network that got it this far stays known.
   Nothing is switched over: NetworkManager joins a new network when it
   is the one in range, which is how a receiver moves to a new site.

2. The way back. lynx-slave marks /dev/shm/lynx-slave-hub-ok while its
   SRT to the hub is connected. If that goes stale for RESCUE_AFTER
   seconds while on Wi-Fi, the next known network in range is tried,
   the one that last reached the hub first. So a network that connects
   but never reaches the hub (a wrong guess, a captive portal, a router
   with no internet) can't strand the receiver: within a few minutes it
   is back on one that works.

Only in hub mode (HUB_NAME set), and only with NetworkManager (Raspberry
Pi OS Bookworm and later). Standard library only.
"""

import json
import os
import re
import subprocess
import sys
import time

CONF = "/etc/lynx-slave.conf"
PENDING = "/var/lib/lynx-slave/wifi.json"
STATE = "/var/lib/lynx-wifi/state.json"
HUB_OK = "/dev/shm/lynx-slave-hub-ok"
PREFIX = "lynx-wifi-"
RESCUE_AFTER = 180          # seconds without the hub before trying another network
SETTLE = 120                # seconds to give a network after switching to it


def log(msg):
    print(msg, flush=True)


def nmcli(*a, check=False):
    r = subprocess.run(["nmcli", "-t", *a], capture_output=True, text=True, timeout=60)
    if check and r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return r.stdout


def split(line):
    """nmcli -t fields: ':' separated, with '\\:' for a colon in a value."""
    return [f.replace("\\:", ":") for f in re.split(r"(?<!\\):", line)]


def conf_value(name):
    try:
        with open(CONF) as f:
            for line in f:
                m = re.match(rf"^\s*{name}=(.*)$", line)
                if m:
                    return m.group(1).strip().strip("\"'")
    except OSError:
        pass
    return ""


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE)


def wifi_profiles():
    """Every Wi-Fi profile: name -> {ssid, priority}."""
    out = {}
    for line in nmcli("-f", "NAME,TYPE", "connection", "show").splitlines():
        f = split(line)
        if len(f) >= 2 and f[1] == "802-11-wireless":
            info = nmcli("-g", "802-11-wireless.ssid,connection.autoconnect-priority",
                         "connection", "show", f[0]).splitlines()
            out[f[0]] = {"ssid": info[0] if info else "",
                         "priority": int(info[1]) if len(info) > 1 and info[1].lstrip("-").isdigit() else 0}
    return out


def active_wifi():
    for line in nmcli("-f", "NAME,TYPE,DEVICE", "connection", "show", "--active").splitlines():
        f = split(line)
        if len(f) >= 2 and f[1] == "802-11-wireless":
            return f[0]
    return None


def wired_up():
    for line in nmcli("-f", "TYPE,STATE", "device").splitlines():
        f = split(line)
        if len(f) >= 2 and f[0] == "ethernet" and f[1] == "connected":
            return True
    return False


def apply_pending(st):
    try:
        with open(PENDING) as f:
            want = json.load(f)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as e:
        log(f"can't read {PENDING}: {e}")
        os.remove(PENDING)
        return
    nets = [n for n in want.get("networks", []) if n.get("ssid")][:8]
    have = wifi_profiles()
    for i, n in enumerate(nets, 1):
        name = f"{PREFIX}{i}"
        sec = (["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", n["psk"]] if n.get("psk") else [])
        common = ["802-11-wireless.ssid", n["ssid"], "connection.autoconnect", "yes",
                  "connection.autoconnect-priority", str(50 - i)]
        try:
            if name in have:
                if not n.get("psk"):
                    nmcli("connection", "modify", name, "remove", "802-11-wireless-security", check=False)
                nmcli("connection", "modify", name, *common, *sec, check=True)
            else:
                nmcli("connection", "add", "type", "wifi", "ifname", "*", "con-name", name,
                      *common, *sec, check=True)
            log(f"network {i}: '{n['ssid']}' set")
        except RuntimeError as e:
            log(f"network {i}: '{n['ssid']}' not set: {e}")
    for name in have:
        if name.startswith(PREFIX) and name[len(PREFIX):].isdigit() and int(name[len(PREFIX):]) > len(nets):
            if name == active_wifi():
                log(f"{name} is in use: kept until the receiver is on another network")
                continue
            nmcli("connection", "delete", name)
            log(f"{name} removed")
    st["version"] = want.get("v")
    st["ssids"] = [n["ssid"] for n in nets]
    os.remove(PENDING)                  # it held the passwords: NetworkManager keeps them now


def rescue(st):
    """Back to a network that reaches the hub, if this one doesn't."""
    now = time.time()
    try:
        ok_at = os.path.getmtime(HUB_OK)
    except OSError:
        ok_at = 0
    cur = active_wifi()
    if now - ok_at < 60:
        if cur and st.get("last_good") != cur:
            st["last_good"] = cur
            log(f"'{cur}' reaches the hub")
        return
    up_s = float(open("/proc/uptime").read().split()[0])
    quiet = min(now - ok_at, up_s)
    if quiet < RESCUE_AFTER or now - st.get("switched_at", 0) < SETTLE or wired_up():
        return
    seen = set()
    nmcli("device", "wifi", "rescan")
    time.sleep(5)
    for line in nmcli("-f", "SSID", "device", "wifi", "list").splitlines():
        seen.add(split(line)[0])
    profiles = wifi_profiles()
    order = sorted(profiles, key=lambda n: (n != st.get("last_good"), -profiles[n]["priority"], n))
    candidates = [n for n in order if profiles[n]["ssid"] in seen]
    if not candidates or candidates == [cur]:
        return                          # nowhere else to go: wait for the hub to come back
    tried = st.get("tried", [])
    nxt = next((n for n in candidates if n != cur and n not in tried), None)
    if nxt is None:
        tried, nxt = [], next(n for n in candidates if n != cur)
    log(f"no hub for {quiet:.0f}s on '{cur or 'no Wi-Fi'}': trying '{nxt}' ({profiles[nxt]['ssid']})")
    st["tried"] = tried + [nxt]
    st["switched_at"] = now
    r = subprocess.run(["nmcli", "connection", "up", nxt], capture_output=True, text=True, timeout=90)
    if r.returncode:
        log(f"'{nxt}' didn't connect: {(r.stderr or r.stdout).strip()}")


def main():
    if not conf_value("HUB_NAME"):
        return 0                        # not through a hub: nothing to watch
    if subprocess.run(["which", "nmcli"], capture_output=True).returncode:
        if os.path.exists(PENDING):
            log("Wi-Fi from the hub needs NetworkManager (Raspberry Pi OS Bookworm or later)")
            os.remove(PENDING)
        return 0
    st = load_state()
    apply_pending(st)
    rescue(st)
    if (st.get("last_good") and
            now_ok() and st.get("tried")):
        st["tried"] = []
    save_state(st)
    return 0


def now_ok():
    try:
        return time.time() - os.path.getmtime(HUB_OK) < 60
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())
