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
HUB_SEEN = "/dev/shm/lynx-slave-hub-seen"  # the hub answered, though it refused us
STATUS = "/dev/shm/lynx-wifi-status"      # for the heartbeat: what the hub's page shows
PREFIX = "lynx-wifi-"
RESCUE_AFTER = 180          # seconds without the hub before trying another network
REJOIN_AFTER = 150          # seconds without the hub before asking to join again
REJOIN_EVERY = 600          # and no more often than this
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
    use = want.get("use") or {}
    if use.get("ssid") and int(use.get("at", 0) or 0) > int(st.get("used_at", 0) or 0):
        st["use"] = use                 # switched to below, once the profiles are in
    if want.get("networks") is None:
        os.remove(PENDING)
        set_preferred(st, want.get("pref"))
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
    # The profiles made here were just rewritten with their own priority.
    st["pref_raised"] = {k: v for k, v in st.get("pref_raised", {}).items() if not k.startswith(PREFIX)}
    set_preferred(st, want.get("pref"), force=True)
    os.remove(PENDING)                  # it held the passwords: NetworkManager keeps them now


PREFERRED_PRIORITY = 100


def set_preferred(st, ssid, force=False):
    """The network ticked as preferred on the hub's page gets the highest
    start-up priority; the one it replaces goes back to what it had.
    None: no change. "": none preferred."""
    if ssid is None or (ssid == st.get("pref") and not force):
        return
    profiles = wifi_profiles()
    raised = st.get("pref_raised", {})
    for name, prio in list(raised.items()):
        if name in profiles:
            nmcli("connection", "modify", name, "connection.autoconnect-priority", str(prio))
        raised.pop(name)
    st["pref"] = ssid
    name = next((n for n in sorted(profiles, key=lambda n: (not n.startswith(PREFIX), n))
                 if ssid and profiles[n]["ssid"] == ssid), None)
    if name:
        raised[name] = profiles[name]["priority"] if profiles[name]["priority"] != PREFERRED_PRIORITY else 0
        nmcli("connection", "modify", name, "connection.autoconnect-priority", str(PREFERRED_PRIORITY))
        log(f"'{ssid}' is now the preferred network")
    elif ssid:
        log(f"preferred network '{ssid}' isn't known here")
    st["pref_raised"] = raised


def use_now(st):
    """Switch to the network the hub's page asked for, once. If it doesn't
    reach the hub, rescue() brings it back to the last good one."""
    use = st.pop("use", None)
    if not use:
        return
    st["used_at"] = int(use.get("at", 0) or 0)
    profiles = wifi_profiles()
    name = next((n for n in sorted(profiles, key=lambda n: (not n.startswith(PREFIX), n))
                 if profiles[n]["ssid"] == use["ssid"]), None)
    if not name:
        log(f"asked to use '{use['ssid']}': no such network here")
        return
    cur = active_wifi()
    if cur == name:
        return
    if cur and now_ok():
        st["last_good"] = cur
    st["switched_at"], st["tried"] = time.time(), [name]
    log(f"switching to '{use['ssid']}' as asked; back to '{st.get('last_good')}' if it can't reach the hub")
    r = subprocess.run(["nmcli", "connection", "up", name], capture_output=True, text=True, timeout=90)
    if r.returncode:
        log(f"'{use['ssid']}' didn't connect: {(r.stderr or r.stdout).strip()}")
        if st.get("last_good"):
            subprocess.run(["nmcli", "connection", "up", st["last_good"]], capture_output=True, timeout=90)


def rescue(st):
    """Back to a network that reaches the hub, if this one doesn't. A hub
    that answers but refuses us is reached: that is for maybe_rejoin()."""
    now = time.time()
    ok_at = 0
    for f in (HUB_OK, HUB_SEEN):
        try:
            ok_at = max(ok_at, os.path.getmtime(f))
        except OSError:
            pass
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
    st = load_state()
    if subprocess.run(["which", "nmcli"], capture_output=True).returncode:
        if os.path.exists(PENDING):
            log("Wi-Fi from the hub needs NetworkManager (Raspberry Pi OS Bookworm or later)")
            os.remove(PENDING)
    else:
        apply_pending(st)
        use_now(st)
        rescue(st)
        write_status(st)
    next_hub_address(st)
    maybe_rejoin(st)
    if st.get("last_good") and now_ok() and st.get("tried"):
        st["tried"] = []
    save_state(st)
    return 0


def write_status(st):
    """Which of the hub's networks this receiver has, and which it is on."""
    profiles = wifi_profiles()
    cur = active_wifi()
    # Every network it knows, names only: the hub's and the one from the card.
    have = []
    for n in sorted(profiles, key=lambda n: (-profiles[n]["priority"], n)):
        if profiles[n]["ssid"] and profiles[n]["ssid"] not in have:
            have.append(profiles[n]["ssid"])
    seen = in_range()
    out = {"seen": {s: seen[s] for s in have if s in seen},
           "v": st.get("version"), "pref": st.get("pref") or None, "now": profiles.get(cur, {}).get("ssid") if cur else None, "have": have}
    tmp = STATUS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATUS)


def in_range():
    """SSID -> signal in dBm, for networks in range now. From iw's last scan
    results when iw is there (real dBm), else NetworkManager's list (a
    percentage, turned into rough dBm). Root sees every network; a user
    sees only the one in use. No new scan is started here: NetworkManager
    scans by itself, and scanning moves the radio off its channel."""
    seen = {}
    dev = next((split(l)[0] for l in nmcli("-f", "DEVICE,TYPE", "device").splitlines()
                if len(split(l)) > 1 and split(l)[1] == "wifi"), "wlan0")
    try:
        r = subprocess.run(["iw", "dev", dev, "scan", "dump"], capture_output=True, text=True, timeout=20)
        dbm = None
        for line in r.stdout.splitlines():
            t = line.strip()
            if t.startswith("BSS "):
                dbm = None
            elif t.startswith("signal:"):
                try:
                    dbm = round(float(t.split()[1]))
                except (IndexError, ValueError):
                    dbm = None
            elif t.startswith("SSID:") and dbm is not None:
                ssid = t[5:].strip()
                if ssid and (ssid not in seen or dbm > seen[ssid]):
                    seen[ssid] = dbm
    except (OSError, subprocess.SubprocessError):
        pass
    if not seen:
        for line in nmcli("-f", "SSID,SIGNAL", "device", "wifi", "list", "--rescan", "no").splitlines():
            f = split(line)
            if len(f) >= 2 and f[0] and f[1].isdigit():
                d = int(f[1]) // 2 - 100
                seen[f[0]] = max(d, seen.get(f[0], -999))
    return seen


HOST_AFTER = 240            # seconds without any answer from the hub before trying its next address
SETTINGS = "/var/lib/lynx-slave/settings.json"
HUB_HOST_FILE = "/var/lib/lynx-slave/hub-host"


def next_hub_address(st):
    """The hub has said where else it can be found (it is moving, or has
    moved). If nothing has answered for a while, try the next address."""
    try:
        with open(SETTINGS) as f:
            hosts = list(json.load(f).get("hub_hosts") or [])
    except (OSError, ValueError, AttributeError):
        return
    conf_host = conf_value("LYNX_HOST")
    hosts = [h for i, h in enumerate(hosts + [conf_host]) if h and h not in (hosts + [conf_host])[:i]]
    if len(hosts) < 2:
        return
    now = time.time()
    heard = 0
    for f in (HUB_OK, HUB_SEEN):
        try:
            heard = max(heard, os.path.getmtime(f))
        except OSError:
            pass
    up_s = float(open("/proc/uptime").read().split()[0])
    if min(now - heard, up_s) < HOST_AFTER or now - st.get("host_at", 0) < HOST_AFTER:
        return
    try:
        idx = int(open(HUB_HOST_FILE).read().strip() or 0)
    except (OSError, ValueError):
        idx = 0
    idx = (idx + 1) % len(hosts)
    with open(HUB_HOST_FILE, "w") as f:
        f.write(f"{idx}\n")
    os.chmod(HUB_HOST_FILE, 0o644)
    st["host_at"] = now
    log(f"no answer from the hub for a while: trying its address {hosts[idx]}")
    subprocess.run(["systemctl", "restart", "lynx-slave"], capture_output=True, timeout=60)


def maybe_rejoin(st):
    """The hub has stopped taking us (a new passphrase or hub key on its
    page, a new name or port, or we were deleted there): ask to join again,
    signed with our hub key, so the hub can let us back in with its current
    details, by itself or with a press of Approve. Also harmless when the
    hub is simply down: nobody answers, and it tries again later.
    In its own transient unit, so it outlives this 30-second run and two
    can't run at once."""
    now = time.time()
    try:
        ok_at = os.path.getmtime(HUB_OK)
    except OSError:
        ok_at = 0
    up_s = float(open("/proc/uptime").read().split()[0])
    try:
        rekey = now - os.path.getmtime("/dev/shm/lynx-slave-rekey") < 120
    except OSError:
        rekey = False
    if (min(now - ok_at, up_s) < REJOIN_AFTER and not rekey) or now - st.get("rejoin_at", 0) < REJOIN_EVERY:
        return
    st["rejoin_at"] = now
    here = os.path.dirname(os.path.abspath(__file__))
    r = subprocess.run(["systemd-run", "--unit", "lynx-rejoin", "--collect", "--quiet",
                        "/usr/bin/python3", "-u", os.path.join(here, "join_hub.py"), "--auto", "--wait", "9"],
                       capture_output=True, text=True, timeout=30)
    log("no hub for a while: asking to join again (journalctl -u lynx-rejoin)" if r.returncode == 0
        else f"couldn't start asking to join again: {(r.stderr or r.stdout).strip()}")


def now_ok():
    try:
        return time.time() - os.path.getmtime(HUB_OK) < 60
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())
