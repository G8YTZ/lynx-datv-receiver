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
HUB_CONNECT = "/dev/shm/lynx-slave-hub-connect"   # touched at each fresh SRT connection
SRT_MSG = "/dev/shm/lynx-slave-srt-msg"           # srt-live-transmit's last word
ASK_FOR = 600              # a Use now or Test older than this is stale: not acted on
STATUS = "/dev/shm/lynx-wifi-status"      # for the heartbeat: what the hub's page shows
PREFIX = "lynx-wifi-"
# The plug-and-play receiver's own Wi-Fi (lynx_setup.py): never a network to
# join or report. While its set-up page is up, or it is trying a network,
# BUSY is fresh and this leaves the radio alone.
SETUP_PROFILE = "lynx-setup"
SETUP_BUSY = "/run/lynx-setup/busy"
SETUP_BUSY_FOR = 180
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
        if len(f) >= 2 and f[1] == "802-11-wireless" and f[0] != SETUP_PROFILE:
            info = nmcli("-g", "802-11-wireless.ssid,connection.autoconnect-priority",
                         "connection", "show", f[0]).splitlines()
            out[f[0]] = {"ssid": split(info[0])[0] if info else "",   # a ':' in the name comes escaped
                         "priority": int(info[1]) if len(info) > 1 and info[1].lstrip("-").isdigit() else 0}
    return out


def active_wifi():
    for line in nmcli("-f", "NAME,TYPE,DEVICE", "connection", "show", "--active").splitlines():
        f = split(line)
        if len(f) >= 2 and f[1] == "802-11-wireless" and f[0] != SETUP_PROFILE:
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
    # Only a fresh request: settings sent again later (after an update, or a
    # hub restart) still carry this morning's Use now, which must not move
    # the receiver again by itself (22 Dec 2026).
    fresh = lambda r: time.time() - int(r.get("at", 0) or 0) < ASK_FOR
    use = want.get("use") or {}
    if use.get("ssid") and int(use.get("at", 0) or 0) > int(st.get("used_at", 0) or 0):
        st["used_at"] = int(use.get("at", 0) or 0)
        if fresh(use):
            st["use"] = use             # switched to below, once the profiles are in
        else:
            log(f"ignoring an old request to use '{use['ssid']}'")
    t = want.get("test") or {}
    if t.get("ssid") and int(t.get("at", 0) or 0) > int(st.get("tested_at", 0) or 0):
        st["tested_at"] = int(t.get("at", 0) or 0)
        if fresh(t):
            st["test"] = t
        else:
            log(f"ignoring an old request to test '{t['ssid']}'")
    # Both at once (settings that carried each): only the newer one counts.
    if st.get("use") and st.get("test"):
        older = "use" if int(st["use"].get("at", 0) or 0) < int(st["test"].get("at", 0) or 0) else "test"
        log(f"ignoring the older request to {older} '{st.pop(older)['ssid']}'")
    if want.get("networks") is None:
        os.remove(PENDING)
        asked = set(want.get("remove") or [])
        have = wifi_profiles()
        remove_networks(st, [n for n in have if not n.startswith(PREFIX) and have[n]["ssid"] in asked])
        set_preferred(st, want.get("pref"))
        return
    nets = [n for n in want.get("networks", []) if n.get("ssid")][:8]
    have = wifi_profiles()
    # Matched by network name, not by position: a profile is only rewritten
    # for its own network, so taking one off the list removes that one only.
    mine = {have[n]["ssid"]: n for n in have if n.startswith(PREFIX)}
    used = set(mine.values())
    for i, n in enumerate(nets, 1):
        name = mine.get(n["ssid"])
        if not name:
            name = next(f"{PREFIX}{k}" for k in range(1, 50) if f"{PREFIX}{k}" not in have and f"{PREFIX}{k}" not in used)
            used.add(name)
        sec = (["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", n["psk"]] if n.get("psk") else [])
        common = ["802-11-wireless.ssid", n["ssid"], "connection.autoconnect", "yes",
                  "connection.autoconnect-priority", str(50 - i)]
        # The hub keeps no passwords: one comes only when just typed there.
        # Without one, and not marked open, the password we have stays.
        keep = not n.get("psk") and not n.get("open")
        if keep and name not in have:
            log(f"network {i}: '{n['ssid']}' came without its password: type it again on the hub's page")
            continue
        try:
            if name in have:
                if n.get("open"):
                    nmcli("connection", "modify", name, "remove", "802-11-wireless-security", check=False)
                nmcli("connection", "modify", name, *common, *sec, check=True)
            else:
                nmcli("connection", "add", "type", "wifi", "ifname", "*", "con-name", name,
                      *common, *sec, check=True)
            log(f"network {i}: '{n['ssid']}' set")
        except RuntimeError as e:
            log(f"network {i}: '{n['ssid']}' not set: {e}")
    # A new password: nothing is known about it yet.
    import hashlib
    hashes = st.setdefault("psk_hash", {})
    for n in nets:
        if not n.get("psk") and not n.get("open"):
            continue                    # password kept: nothing new to know
        h = hashlib.sha256(("lynx-psk\n" + n.get("psk", "")).encode()).hexdigest()[:16]
        if hashes.get(n["ssid"]) not in (None, h):
            for k in ("auth", "proven", "tests"):
                st.get(k, {}).pop(n["ssid"], None)
            log(f"'{n['ssid']}' has a new password: not tested yet")
        hashes[n["ssid"]] = h
    wanted = {n["ssid"] for n in nets}
    asked = set(want.get("remove") or [])
    going = [n for n in have if (n.startswith(PREFIX) and have[n]["ssid"] not in wanted)
             or (not n.startswith(PREFIX) and have[n]["ssid"] in asked and have[n]["ssid"] not in wanted)]
    remove_networks(st, going)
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


def join(st, name, ssid):
    """nmcli connection up, noting whether the saved password worked:
    st["auth"][ssid] is "ok" once joined, "failed" when refused for its
    password (NetworkManager asks for secrets it doesn't have)."""
    r = subprocess.run(["nmcli", "connection", "up", name], capture_output=True, text=True, timeout=90)
    auth = st.setdefault("auth", {})
    out = (r.stderr or r.stdout).strip()
    if r.returncode == 0:
        auth[ssid] = "ok"
        fresh_call()
    elif re.search(r"secrets were required|802-1x|supplicant|wrong.*(key|password)|psk", out, re.I):
        auth[ssid] = "failed"
    return r.returncode == 0, out


def net_ready():
    """An address and a default route: the new network is up."""
    try:
        a = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True).stdout
        r = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True).stdout
        return bool(a.strip()), bool(r.strip())
    except OSError:                     # no iproute2: the kernel's routing table will do
        try:
            route = any(l.split()[1] == "00000000" for l in open("/proc/net/route").read().splitlines()[1:])
        except (OSError, IndexError):
            route = True
        return route, route


def fresh_call():
    """A fresh SRT call from the network just joined. srt-live-transmit keeps
    retrying from the socket it had, and on Starlink it never connected after
    a change of Wi-Fi, though the same call went through at once back on the
    first network (22 Dec 2026). Waits for an address and route first, then
    ends the old one; lynx-slave starts another at once."""
    for _ in range(20):
        if all(net_ready()):
            break
        time.sleep(1)
    try:
        subprocess.run(["pkill", "-f", "^srt-live-transmit udp://127.0.0.1:"], capture_output=True)   # -x: names cut to 15 characters
    except OSError:
        pass


def hub_udp():
    """Does the hub answer on its control port from here? (UDP both ways.)
    Asks to follow a receiver that doesn't exist: the hub says no, harmlessly."""
    import socket
    try:
        with open(SETTINGS) as f:
            saved = json.load(f) or {}
    except (OSError, ValueError):
        saved = {}
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        from remote_common import hub_hosts, hub_host_index
        hosts = hub_hosts(saved, conf_value("LYNX_HOST"))
        host = hosts[hub_host_index() % len(hosts)]
    except Exception:
        host = conf_value("LYNX_HOST")
    port = int(saved.get("hub_control_port") or conf_value("HUB_CONTROL_PORT") or 9930)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(3)
        for _ in range(2):
            s.sendto(b"LXH1 sub lynx-probe\n", (host, port))
            try:
                if s.recv(200).startswith(b"LXH1 "):
                    return True
            except socket.timeout:
                pass
        return False
    except OSError:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def reached_since(t):
    """Has the hub been reached since time t, on the network we're on now?
    A fresh SRT connection, or the hub answering at all. Not merely the "ok"
    file: after a change of Wi-Fi the old connection reads as up for a few
    seconds, which once passed a network that couldn't reach the hub."""
    for f in (HUB_CONNECT, HUB_SEEN):
        try:
            if os.path.getmtime(f) > t:
                return True
        except OSError:
            pass
    if not os.path.exists(HUB_CONNECT):          # a receiver not restarted since its update
        try:
            return os.path.getmtime(HUB_OK) > t + 20
        except OSError:
            pass
    return False


def note(st, what, ssid, result, other=None, why=None, detail=None):
    """The last thing asked of the Wi-Fi and how it ended, for the hub's page."""
    st["last"] = {"what": what, "ssid": ssid, "result": result, "at": int(time.time()),
                  **({"other": other} if other else {}), **({"why": why} if why else {}),
                  **({"detail": detail} if detail else {})}
    log(f"{what} '{ssid}': {result}" + (f" ({other})" if other else "") +
        (f", because {why}" if why else "") + (f": {detail}" if detail else ""))


def why_no_hub(since):
    """Why the hub wasn't reached on this network since a time: a short word
    for the page, and the detail behind it. Checked while still on it."""
    import socket
    def newer(f):
        try:
            return os.path.getmtime(f) > since
        except OSError:
            return False
    try:
        msg = open(SRT_MSG).read().strip() if newer(SRT_MSG) else ""
    except OSError:
        msg = ""
    if newer(HUB_CONNECT):
        return "lost", msg                      # reached it, then lost it
    if newer(HUB_SEEN):
        return "refused", msg                   # the hub answered, but said no
    addr, route = net_ready()
    if not addr:
        return "noaddress", "no IPv4 address from this network"
    if not route:
        return "noroute", "no default route on this network"
    host = conf_value("LYNX_HOST")
    try:
        if host:
            socket.getaddrinfo(host, None)
    except OSError as e:
        return "nodns", f"{host}: {e}"
    if not internet_ok():
        return "nointernet", "can't reach 1.1.1.1, 8.8.8.8 or 9.9.9.9"
    if not hub_udp():
        return "nohubudp", "the hub doesn't answer on its control port from here"
    return "nohub", msg


def test_network(st):
    """Test from the page: join the network, see whether the hub is reached
    from it, then go back to the one we were on. The picture drops while it
    runs (about two minutes at most)."""
    t = st.pop("test", None)
    if not t:
        return
    st["tested_at"] = int(t.get("at", 0) or 0)
    profiles = wifi_profiles()
    name = next((n for n in sorted(profiles, key=lambda n: (not n.startswith(PREFIX), n))
                 if profiles[n]["ssid"] == t["ssid"]), None)
    cur = active_wifi()
    tests = st.setdefault("tests", {})
    if not name:
        tests[t["ssid"]] = "missing"
        note(st, "test", t["ssid"], "missing")
        return
    if name == cur:
        # Already on it. Just switched to it, the old network's "ok" says
        # nothing about this one (a false pass, 22 Dec 2026): wait for a
        # connection made since.
        since = st.get("switched_at", 0) if time.time() - st.get("switched_at", 0) < SETTLE else None
        if since is not None:
            st["test"] = t                  # ask again next run
            return
        tests[t["ssid"]] = "hub" if now_ok() else "nohub"
        note(st, "test", t["ssid"], tests[t["ssid"]])
        return
    note(st, "test", t["ssid"], "running")
    write_status(st)
    log(f"testing '{t['ssid']}' as asked: back to '{profiles.get(cur, {}).get('ssid')}' afterwards")
    start = time.time()
    ok, out = join(st, name, t["ssid"])
    if not ok:
        tests[t["ssid"]] = "password" if st["auth"].get(t["ssid"]) == "failed" else "nojoin"
        log(f"test: '{t['ssid']}' didn't join: {out}")
    else:
        result = "nohub"
        while time.time() - start < 120:
            if reached_since(start):
                result = "hub"
                break
            time.sleep(5)
        tests[t["ssid"]] = result
        log(f"test: '{t['ssid']}' joined; {'reached' if result == 'hub' else 'did not reach'} the hub")
        if result != "hub":
            t["why"] = why_no_hub(start)          # while still on it
    back = ""
    if cur:
        ok_back, out = join(st, cur, profiles[cur]["ssid"])
        st["switched_at"] = time.time()
        back = profiles[cur]["ssid"] if ok_back else f"couldn't rejoin {profiles[cur]['ssid']}: {out[:60]}"
    why, detail = t.get("why") or (None, None)
    note(st, "test", t["ssid"], tests[t["ssid"]], back, why, detail)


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
        note(st, "use", use["ssid"], "missing")
        return
    cur = active_wifi()
    if cur == name:
        note(st, "use", use["ssid"], "hub" if now_ok() else "joined")
        return
    if cur and now_ok():
        st["last_good"] = cur
    st["switched_at"], st["tried"], st["trial"] = time.time(), [name], name
    st.pop("recalled", None)
    log(f"switching to '{use['ssid']}' as asked; back to '{st.get('last_good')}' if it can't reach the hub")
    ok, out = join(st, name, use["ssid"])
    if not ok:
        log(f"'{use['ssid']}' didn't connect: {out}")
        st.pop("trial", None)
        back = None
        if st.get("last_good"):
            subprocess.run(["nmcli", "connection", "up", st["last_good"]], capture_output=True, timeout=90)
            back = profiles.get(st["last_good"], {}).get("ssid")
        note(st, "use", use["ssid"], "password" if st["auth"].get(use["ssid"]) == "failed" else "nojoin", back)
    else:
        note(st, "use", use["ssid"], "joined")


PROVEN_S = 3600            # a network must have reached the hub this long, unbroken, to be relied on


def removal_ok(st, going_ssids):
    """Justin's rule (22 Dec 2026): never take a network away unless what is
    left includes one that has reached the hub for a continuous hour."""
    left = {p["ssid"] for p in wifi_profiles().values()} - set(going_ssids)
    proven = st.get("proven", {})
    return any(proven.get(s, 0) >= PROVEN_S for s in left)


def remove_networks(st, names):
    if not names:
        return
    profiles = wifi_profiles()
    ssids = [profiles[n]["ssid"] for n in names if n in profiles]
    if not removal_ok(st, ssids):
        st["refused"] = ssids
        log(f"kept {', '.join(ssids)}: removing would leave no network that has reached the hub"
            f" for an hour without a break")
        return
    st.pop("refused", None)
    cur = active_wifi()
    for n in names:
        if n == cur:
            # Onto the proven one first, then take this one away.
            proven = st.get("proven", {})
            best = max((m for m in profiles if m not in names), default=None,
                       key=lambda m: proven.get(profiles[m]["ssid"], 0))
            if best:
                log(f"moving to '{profiles[best]['ssid']}' before removing '{profiles[n]['ssid']}'")
                r = subprocess.run(["nmcli", "connection", "up", best], capture_output=True, text=True, timeout=90)
                if r.returncode:
                    log(f"couldn't move: '{profiles[n]['ssid']}' kept")
                    continue
                st["switched_at"] = time.time()
        nmcli("connection", "delete", n)
        log(f"'{profiles[n]['ssid']}' removed")


def track_proven(st):
    """How long each network has reached the hub without a break: the best
    unbroken run, kept by network name."""
    now = time.time()
    cur = active_wifi()
    ssid = wifi_profiles().get(cur, {}).get("ssid") if cur else None
    run = st.get("run") or {}
    if ssid:
        st.setdefault("auth", {})[ssid] = "ok"   # it's on it: the saved password works
    if ssid and now_ok():
        if run.get("ssid") != ssid:
            run = {"ssid": ssid, "since": now}
        proven = st.setdefault("proven", {})
        proven[ssid] = max(proven.get(ssid, 0), int(now - run["since"]))
        if proven[ssid] >= 300 and st.get("trial") == cur:
            st.pop("trial", None)       # it has proved itself: no longer on trial
    else:
        run = {}
    st["run"] = run


def internet_ok():
    """Does this network reach the internet at all? If it does and only the
    hub is silent, the hub is down or restarting (an update on the BATC box,
    22 Dec 2026): moving to another network wouldn't help, and did harm."""
    import socket
    for host in ("1.1.1.1", "8.8.8.8", "9.9.9.9"):
        try:
            socket.create_connection((host, 443), timeout=3).close()
            return True
        except OSError:
            pass
    return False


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
    trial = st.get("trial") and st.get("trial") == cur
    if trial and reached_since(st.get("switched_at", 0)):
        last = st.get("last") or {}
        if last.get("what") == "use" and last.get("result") == "joined":
            note(st, "use", last.get("ssid"), "hub")
    elif trial:
        ok_at = 0                       # the old connection's "ok" doesn't count for it
        if now - st.get("switched_at", now) > 45 and not st.get("recalled"):
            st["recalled"] = True
            log(f"no SRT connection on '{cur}' yet: calling the hub afresh")
            fresh_call()
    if now - ok_at < 60:
        if cur and st.get("last_good") != cur:
            st["last_good"] = cur
            log(f"'{cur}' reaches the hub")
        return
    up_s = float(open("/proc/uptime").read().split()[0])
    quiet = min(now - ok_at, up_s)
    # A network on trial (just switched to from the page) must reach the hub
    # itself; any other only has to reach the internet to be kept.
    if quiet >= RESCUE_AFTER and st.get("trial") != cur and internet_ok():
        if not st.get("hub_quiet_said"):
            log(f"no hub for {quiet:.0f}s, but '{cur}' reaches the internet: staying on it")
            st["hub_quiet_said"] = True
        return
    st.pop("hub_quiet_said", None)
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
    log((f"'{cur}' (switched to as asked) has no hub" if trial
          else f"no hub for {quiet:.0f}s on '{cur or 'no Wi-Fi'}'") + f": trying '{nxt}' ({profiles[nxt]['ssid']})")
    st["tried"] = tried + [nxt]
    was = profiles.get(cur, {}).get("ssid") if cur else None
    why, detail = why_no_hub(st.get("switched_at", 0) if trial else ok_at)   # asked while still on it
    st["switched_at"] = now
    ok, out = join(st, nxt, profiles[nxt]["ssid"])
    if not ok:
        log(f"'{nxt}' didn't connect: {out}")
    elif trial:
        st.pop("trial", None)
        note(st, "use", was, "back", profiles[nxt]["ssid"], why, detail)
    else:
        note(st, "moved", profiles[nxt]["ssid"], "nohub", was, why, detail)


def give_back_cache():
    """One-off repair, 22 Dec 2026: on the first plug-and-play cards root owns
    slave/__pycache__, so the updater (user pi) can't write there and every
    Update is refused. Handed over rather than removed: this card's
    lynx_setup.py would only make it again, as root."""
    here = os.path.dirname(os.path.abspath(__file__))
    cache = os.path.join(here, "__pycache__")
    try:
        own = os.lstat(here)
        if os.path.islink(cache) or os.lstat(cache).st_uid == own.st_uid:
            return
        for n in os.listdir(cache):
            os.lchown(os.path.join(cache, n), own.st_uid, own.st_gid)
        os.lchown(cache, own.st_uid, own.st_gid)
        log("slave/__pycache__ handed to the receiver's user: Updates work again")
    except OSError as e:
        log(f"slave/__pycache__: {e}")


def main():
    give_back_cache()
    os.sync()       # git doesn't: a power cut now must not leave half-written files
    if not conf_value("HUB_NAME"):
        return 0                        # not through a hub: nothing to watch
    try:
        if time.time() - os.path.getmtime(SETUP_BUSY) < SETUP_BUSY_FOR:
            return 0                    # the set-up page has the radio
    except OSError:
        pass
    st = load_state()
    if subprocess.run(["which", "nmcli"], capture_output=True).returncode:
        if os.path.exists(PENDING):
            log("Wi-Fi from the hub needs NetworkManager (Raspberry Pi OS Bookworm or later)")
            os.remove(PENDING)
    else:
        track_proven(st)
        apply_pending(st)
        use_now(st)
        test_network(st)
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
    now = time.time()
    if now - st.get("scan_at", 0) >= SCAN_EVERY:
        # A fresh scan now and then: NetworkManager hardly scans while it is
        # connected with a good signal, so the last results held little but
        # the network in use ("not in range" for one that was, 22 Dec 2026).
        st["scan_at"] = now
        nmcli("device", "wifi", "rescan")
        time.sleep(6)
    memo = st.setdefault("seen", {})
    for ssid, dbm in in_range().items():
        memo[ssid] = [dbm, now]
    for ssid in [k for k, v in memo.items() if now - v[1] > SEEN_FOR]:
        memo.pop(ssid)
    proven = st.get("proven", {})
    out = {"seen": {s: memo[s][0] for s in have if s in memo},
           "proven": {s: int(proven[s]) for s in have if s in proven},
           "refused": st.get("refused") or [],
           "auth": {s: st.get("auth", {})[s] for s in have if s in st.get("auth", {})},
           "tests": {s: st.get("tests", {})[s] for s in have if s in st.get("tests", {})},
           "last": st.get("last"),
           "v": st.get("version"), "pref": st.get("pref") or None, "now": profiles.get(cur, {}).get("ssid") if cur else None, "have": have}
    tmp = STATUS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATUS)


SCAN_EVERY = 300           # seconds between our own scans
SEEN_FOR = 900             # a network seen in a scan this recently counts as in range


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
