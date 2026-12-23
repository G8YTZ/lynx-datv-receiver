#!/usr/bin/env python3
"""What every Remote Rx does, whatever tuner is in front of it.

A Remote Rx is a tuner plus a contract with the repeater, and the
contract is the same whether the tuner is a Minitiouner driven by
Longmynd or a Knucker driven by CombiTunerExpress: Send a heartbeat
every couple of seconds, carry the picture over SRT, accept signed
settings in reply to that heartbeat, and accept a signed command to
update yourself.

This module is the contract. The tuner modules are the parts that
differ: How to drive the hardware, how to read its status, and what
rich quality figures it can honestly report.

WHAT IS HERE AND WHAT IS NOT
----------------------------
Here: The heartbeat and its sockets, the settings and update channel,
the on-card settings file, and reading this checkout's version.

Not here: Anything that knows what a MER is, or an AGC, or a PLP. A
tuner module supplies a snapshot dict and a function that turns it into
quality lines, and this module neither knows nor cares what is in them.
That is why StatusSender takes the quality builder as an argument
rather than calling one by name: Two tuners with different capabilities
would otherwise be fighting over the same function.
"""

import hashlib
import hmac
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time

from urllib.parse import quote

import net_info
import updater

# Lynx binds 9997 on all interfaces for its own local Picotuner, so a
# Remote Rx sending there would collide with the receiver's own tuner.
DEFAULT_STATUS_PORT = 10997

# Heartbeat cadence. Slow on purpose: a Picotuner emits status about 19
# times a second regardless of lock, which is roughly 11 GB a month of
# saying nothing is happening. On a cellular or solar site that is a
# third of a typical allowance spent on silence.
DEFAULT_INTERVAL = 2.0

# The quality port sits this far below the status port, matching the
# relationship Lynx's own Picotuner uses between 9997 and 9901. Derived
# at both ends from one configured number rather than being a second
# number to keep in step.
QUALITY_PORT_OFFSET = 96

# MPEG-2 stream types. Shared because both tuners end up looking at
# the same numbers by different routes: Longmynd parses the PMT and
# reports the type on $17, and the Knucker's source reads the PMT
# itself because its binary reports nothing at all about the content.
# One table, so a codec added for one tuner is not missing from the
# other.
#
# Split by kind rather than by arrival order: the elementary streams
# come in whatever order they come in, which is not something to rely
# on, particularly on a service carrying more than one audio track.
VIDEO_STREAM_TYPES = {
    1:  "MPEG1",
    2:  "MPEG2",
    27: "H264",
    36: "H265",
}
AUDIO_STREAM_TYPES = {
    3:   "MPA",
    4:   "MPA",
    15:  "AAC",
    17:  "AAC",
    129: "AC3",
}

# Both together, only so an unknown type can be told from a known one
# without asking twice.
STREAM_TYPES = {**VIDEO_STREAM_TYPES, **AUDIO_STREAM_TYPES}

# Through a hub (the BATC box) rather than straight to the repeater:
# the hub can't call us and can't call the repeater's Lynx either, so
# both call the hub. Our heartbeat goes to its control port with a first
# line naming us, the hub passes it to whichever Lynx has subscribed to
# us, and that Lynx's settings come back the same way, to the socket the
# heartbeat left from. They are signed with our key exactly as before:
# the hub never holds it, so it can pass them on but not forge them.
HUB_MAGIC = "LXH1"
DEFAULT_HUB_CONTROL_PORT = 9930

# Remote configuration. The repeater answers our heartbeat with our
# settings when we are running an older version; we check its signature
# with the key shared at install, save them so a power cut brings us
# back the same, and restart to apply them.
SETTINGS_MAGIC = "LYNXCFG1"
DEFAULT_SETTINGS_FILE = "/var/lib/lynx-slave/settings.json"

# Wi-Fi networks from the hub's page ride in the settings, their passwords
# encrypted with the key the packet is signed with (the signature covers
# them too). They are handed to lynx-wifi (root, slave/lynx_wifi.py) in
# this file, readable by us and root only, and taken out of the saved
# settings so no password sits in settings.json.
WIFI_PENDING_FILE = "/var/lib/lynx-slave/wifi.json"
REKEY_FILE = "/dev/shm/lynx-slave-rekey"


def wifi_stream(key: str, nonce: bytes, n: int) -> bytes:
    enc = hmac.new(key.encode(), b"lynx-wifi-enc", hashlib.sha256).digest()
    out = b""
    while len(out) < n:
        out += hmac.new(enc, nonce + (len(out) // 32).to_bytes(4, "big"), hashlib.sha256).digest()
    return out[:n]


HUB_HOST_FILE = "/var/lib/lynx-slave/hub-host"


def hub_hosts(saved: dict, conf_host: str) -> list:
    """The hub's addresses, first preferred: what it last told us, then the
    one in the conf (so an address typed at joining is never lost)."""
    out = []
    for h in list(saved.get("hub_hosts") or []) + [conf_host]:
        h = str(h).strip()
        if h and len(h) <= 100 and all(c.isalnum() or c in ".-" for c in h) and h not in out:
            out.append(h)
    return out or [conf_host]


def hub_host_index() -> int:
    try:
        with open(HUB_HOST_FILE) as f:
            return max(0, int(f.read().strip() or 0))
    except (OSError, ValueError):
        return 0


def wifi_line(path: str = "/dev/shm/lynx-wifi-status"):
    """"WIFI <version> <network now> <known networks> <preferred> <in range>
    <proven> <kept>", names %-encoded, "-" for none, lists comma separated:
    in range as name:dBm, proven as name:seconds (its longest unbroken run
    reaching the hub), kept: networks it refused to remove; then <auth>
    as name:ok|failed (whether the saved password has worked) and <tests>
    as name:hub|nohub|password|nojoin, the last Test's result. Known
    networks only. What lynx-wifi last found."""
    try:
        with open(path) as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    q = lambda t: quote(str(t), safe="") if t else "-"
    seen = s.get("seen") or {}
    return "WIFI {} {} {} {} {}".format(
        s.get("v") or "-", q(s.get("now")), ",".join(q(h) for h in s.get("have", [])[:10]) or "-",
        q(s.get("pref")), ",".join(f"{q(k)}:{int(v)}" for k, v in list(seen.items())[:10]) or "-") + " {} {}".format(
        ",".join(f"{q(k)}:{int(v)}" for k, v in list((s.get("proven") or {}).items())[:10]) or "-",
        ",".join(q(k) for k in (s.get("refused") or [])[:8]) or "-") + " {} {}".format(
        ",".join(f"{q(k)}:{v}" for k, v in list((s.get("auth") or {}).items())[:10]) or "-",
        ",".join(f"{q(k)}:{v}" for k, v in list((s.get("tests") or {}).items())[:10]) or "-") + " " + last_field(s.get("last"))


def last_field(last) -> str:
    """The last thing asked of the Wi-Fi, and how it ended:
    what:ssid:result:unixtime[:other ssid], each %-encoded; "-" for none."""
    if not isinstance(last, dict) or not last.get("what"):
        return "-"
    q = lambda t: quote(str(t), safe="")
    f = [q(last["what"]), q(last.get("ssid", "")), q(last.get("result", "")), str(int(last.get("at") or 0))]
    if last.get("other") or last.get("why"):
        f.append(q(last.get("other") or ""))
    if last.get("why"):
        f += [q(last["why"]), q(str(last.get("detail") or "")[:80])]
    return ":".join(f)


def update_line():
    """"UPD <unix time> <ok|refused|back|failed> <message %-encoded>": how the
    last Update went, so the hub's page can say without the journal."""
    st = updater.last_result()
    if not st:
        return None
    return f"UPD {int(st.get('at') or 0)} {st['result']} {quote(str(st.get('msg', ''))[:100], safe="()'.,") or '-'}"


def take_wifi(st: dict, key: str, path: str = WIFI_PENDING_FILE):
    """Pull the Wi-Fi list out of a settings set, decrypt its passwords and
    leave it for lynx-wifi. Returns how many networks, or None if none came."""
    wifi = st.pop("wifi", None)
    use = st.pop("wifi_use", None)
    pref = st.pop("wifi_pref", None)
    remove = st.pop("wifi_remove", None)
    test = st.pop("wifi_test", None)
    if not isinstance(wifi, list) and not isinstance(use, dict) and not isinstance(pref, str) \
            and not isinstance(test, dict):
        return None
    nets = [] if isinstance(wifi, list) else None
    for w in (wifi or [])[:8]:
        try:
            ssid = str(w["ssid"])[:32]
            psk = ""
            if w.get("psk"):
                nonce, ct = bytes.fromhex(w["psk"]["n"]), bytes.fromhex(w["psk"]["ct"])
                psk = bytes(a ^ b for a, b in zip(ct, wifi_stream(key, nonce, len(ct)))).decode()
        except (KeyError, TypeError, ValueError, UnicodeDecodeError):
            continue
        # A password only when one was just typed on the hub's page (the hub
        # keeps none); "open" for a network without one; neither: keep ours.
        if ssid and psk and 8 <= len(psk) <= 63:
            nets.append({"ssid": ssid, "psk": psk})
        elif ssid and not psk:
            nets.append({"ssid": ssid, **({"open": True} if w.get("open") else {})})
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"v": st.get("v"), "networks": nets,
                   "use": {"ssid": str(use.get("ssid", ""))[:32], "at": int(use.get("at", 0) or 0)}
                   if isinstance(use, dict) else None,
                   "pref": pref[:32] if isinstance(pref, str) else None,
                   "remove": [str(r)[:32] for r in remove[:8]] if isinstance(remove, list) else [],
                   "test": {"ssid": str(test.get("ssid", ""))[:32], "at": int(test.get("at", 0) or 0)}
                   if isinstance(test, dict) else None}, f)
    os.replace(tmp, path)
    return len(nets or [])


def load_settings(path):
    """The last settings the repeater sent, or {} if there are none."""
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(path, data):
    """Write the settings so that a power cut at any moment leaves either
    the old file or the new one, never half of one: write a temporary
    file, flush it to the card, rename it over the old one, flush the
    directory. The previous version is kept beside it."""
    d = os.path.dirname(path)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        try:
            os.replace(path, path + ".prev")
        except OSError:
            pass
    os.replace(tmp, path)
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def local_version(slave_dir: str):
    """This checkout's short commit and branch, or ("-", "-").

    Read once at start-up rather than per heartbeat: it only changes
    when the Remote Rx is updated, and that restarts the service.

    A Remote Rx installed by copying files rather than by cloning has
    no git metadata, and a repeater that cannot be told what the remote
    is running simply says so instead of guessing.
    """
    def git(*a):
        try:
            out = subprocess.run(["git", "-C", slave_dir, *a],
                                 capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return ""
        return out.stdout.strip() if out.returncode == 0 else ""

    commit = git("rev-parse", "--short", "HEAD")
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    # A dirty checkout is worth flagging: it means somebody edited the
    # Remote Rx in place, and an update would overwrite their work.
    # Tracked files only: the repository ignores __pycache__, but a
    # stray file somebody left in the directory is not a reason to
    # call their checkout modified.
    if commit and git("status", "--porcelain", "--untracked-files=no"):
        commit += "+"
    return (commit or "-", branch or "-")


def parse_settings_packet(data: bytes, key: str):
    """The settings in a reply from the repeater, or None if it is not
    one, is not signed with our key, or is malformed.

    "sr" is the second tuning parameter, whatever that means for the
    tuner in question: Symbol rate in kS/s for a Minitiouner, channel
    bandwidth in kHz for a Knucker. The repeater sends one number and
    the tuner module decides what it is called.
    """
    try:
        magic, body, sig = data.decode().split("\n")[:3]
    except (UnicodeDecodeError, ValueError):
        return None
    if magic != SETTINGS_MAGIC:
        return None
    want = hmac.new(key.encode(), (magic + "\n" + body).encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, sig.strip()):
        return None
    try:
        st = json.loads(body)
        st["v"], st["freq_khz"], st["sr"] = int(st["v"]), int(st["freq_khz"]), int(st["sr"])
    except (ValueError, KeyError, TypeError):
        return None
    if st["freq_khz"] <= 0 or st["sr"] <= 0:
        return None
    st["name"] = str(st.get("name", ""))[:40]
    st["locator"] = str(st.get("locator", ""))[:10]
    # SRT latency, optional. Absent in a packet from an older repeater,
    # which must mean "leave it alone" rather than "set it to zero" -
    # hence None here and a presence test where it is applied.
    #
    # It earns a place among the settings because it is the one knob
    # that matters on a lossy link, and the sites that need it are the
    # ones nobody can reach: 24 Nov 2026, a Remote Rx with 18.7 dB of
    # margin off the air made grey frames and freezes at the repeater
    # because its Wi-Fi was on a distant AP and 300 ms was not enough
    # for SRT to recover the bursts. Changing that meant an ssh.
    #
    # Bounded rather than trusted. Below about 20 ms SRT cannot
    # retransmit anything at all and the link becomes worse than plain
    # UDP; above a few seconds the delay is its own fault, and a typo
    # that put 300000 in the box would take a repeater's input off the
    # air in a way that looked like a dead receiver.
    if st.get("srt_latency") is None:
        st["srt_latency"] = None
    else:
        try:
            lat = int(st["srt_latency"])
        except (ValueError, TypeError):
            return None
        st["srt_latency"] = max(20, min(8000, lat))
    return st


def build_status_line(snap: dict, fallback_khz: int) -> str:
    """One line in the format Lynx's picotuner_monitor() already parses.

    Locked:    "RX1 438.021 G8YTZ"
    Unlocked:  "RX1 438.000 search"

    ALWAYS two fields. Lynx reads the first token as the frequency, so a
    single-field line would display the word "search" where a number
    belongs.

    The frequency reported is the tuner's own measurement when it gives
    one, falling back to what we asked for. They differ by the carrier
    offset - Longmynd read 438021 for a 438000 request - and the
    measured value is the more useful of the two.
    """
    khz = snap["frequency_khz"] or fallback_khz
    freq = f"{khz / 1000.0:.3f}"
    if snap["locked"] and snap["callsign"]:
        return f"RX1 {freq} {snap['callsign']}"
    if snap["locked"]:
        # Locked, but no callsign to report: either the transmitter did
        # not populate the SDT, or this tuner does not read it at all.
        # The lock is still worth reporting.
        return f"RX1 {freq} LOCKED"
    return f"RX1 {freq} search"


def build_site_line(name, locator) -> str:
    """"SITE <locator> <name>", locator first and always present.

    Locator first because a name contains spaces and a locator does not,
    so name-first cannot be split reliably. "-" when unset keeps the
    field count fixed.
    """
    return f"SITE {locator or '-'} {name}"


# What this Remote Rx is doing, for its own small display (oled.py). In
# memory, never on the card.
LOCAL_STATUS_FILE = "/dev/shm/lynx-slave-status.json"


def write_local_status(snap, args, sender=None, sent=None, dbm=None, fault="", path=LOCAL_STATUS_FILE):
    """streaming: locked, connected, and the count of pieces handed to SRT
    went up since last time. sent None means this source doesn't count them,
    and locked and connected have to do. Never raises: the heartbeat's thread
    calls this, and a display is not worth losing that for."""
    try:
        if getattr(args, "tuner_kind", "") == "picotuner_nodriver":
            fault = fault or "No driver for it"
        # Plain UDP can't tell whether anyone is there: None, not False.
        linked = bool(sender.connected) if sender else None
        d = {k: snap.get(k) for k in ("locked", "callsign", "frequency_khz", "mer_db", "snr_db")}
        d.update(freq=args.freq, sr=args.sr, units=args.sr_units, hub=bool(args.hub_name),
                 linked=linked, streaming=bool(snap.get("locked") and linked and sent is not False),
                 dbm=dbm, fault=fault)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[status] local status: {e}", file=sys.stderr)


class StatusSender(threading.Thread):
    """Sends the heartbeat, independently of everything else.

    Its own thread deliberately: it must keep going while the tuner
    software is restarting, and must not be delayed by anything
    happening to the tuner. The heartbeat stopping is what tells the
    repeater the site has gone, so it stops only when this process does.

    quality_builder is the tuner module's own function: it takes a
    snapshot and returns the tagged quality block, or "" when the tuner
    has nothing rich to say. Passed in rather than imported so that two
    tuners reporting different things do not have to share one
    function.
    """

    def __init__(self, args, tuner, quality_builder):
        super().__init__(daemon=True)
        self.args = args
        self.tuner = tuner
        self.quality_builder = quality_builder
        self.running = True
        self.sent = 0
        # Set by the source once it has them: see write_local_status.
        self.srt_sender = None
        self.srt_aligner = None
        self._pieces = 0
        # Bound now, so the settings receiver can listen on it from the
        # start: the repeater replies to the address and port our
        # heartbeat comes from, which is what gets through NAT.
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", 0))

    def run(self):
        sock = self.sock
        site = build_site_line(self.args.name, self.args.locator) if self.args.name else None
        # "CFG <version>": the settings we are running, so the repeater
        # knows whether to send newer ones. "CFG -": no key, so none can
        # be applied here.
        cfg_line = lambda: f"CFG {self.args.settings_version}" if self.args.key else "CFG -"
        # "VER <commit> <branch>": what code this Remote Rx is running,
        # so the repeater can say whether it is behind. Fixed two
        # fields, "-" when unknown, so the parser never has to guess.
        # Then what this version can do that a hub needs to know: "wk", a
        # Wi-Fi network sent without its password keeps the one it has.
        ver_line = f"VER {self.args.version_commit} {self.args.version_branch} wk"
        # "TUN <kind>": which tuner this is, so the repeater can show the
        # fields that tuner actually measures rather than a Minitiouner's
        # labels with gaps in them. One token, no spaces. An older Remote
        # Rx sends no TUN line at all, which the repeater has to read as
        # a Minitiouner - every one built so far is one.
        tun_line = f"TUN {getattr(self.args, 'tuner_kind', 'minitiouner')}"
        # "NET <kind> <dbm> <link>": how this Remote Rx is attached to
        # the network. Rebuilt every poll rather than once, because the
        # whole point is to watch it change - a card that drifts from
        # -66 to -78 over an afternoon is the story, and a figure read
        # at boot would never tell it.
        #
        # Cheap: two small reads from /proc and sysfs, no subprocess.
        # See net_info.py for why it is not `iw`.
        # Through a hub: both lines to its control port, each headed
        # with what it is and whose. Straight to the repeater: two ports.
        hub = getattr(self.args, "hub_name", "")
        if hub:
            status_to = quality_to = (self.args.host, self.args.hub_control_port)
            # With this run's token, which our SRT stream ID carries too: the
            # hub then takes the heartbeat whatever address it leaves from.
            # Behind Starlink's carrier NAT the heartbeat and the SRT left
            # from different public addresses, and the hub, matching by
            # address, ignored every heartbeat (22 Dec 2026).
            tok = getattr(self.args, "hub_token", "")
            status_head = f"{HUB_MAGIC} status {hub} {tok}".rstrip() + "\n"
            quality_head = f"{HUB_MAGIC} quality {hub} {tok}".rstrip() + "\n"
        else:
            status_to = (self.args.host, self.args.status_port)
            quality_to = (self.args.host, self.args.quality_port)
            status_head = quality_head = ""
        while self.running:
            snap = self.tuner.snapshot()
            rx = build_status_line(snap, self.args.freq)
            payload = f"{site}\n{rx}" if site else rx
            payload += ("\n" + cfg_line() + "\n" + ver_line + "\n" + tun_line
                        + "\n" + net_info.heartbeat_line())
            wifi = wifi_line()
            if wifi:
                payload += "\n" + wifi
            upd = update_line()
            if upd:
                payload += "\n" + upd
            # "FLT <message, %-encoded>": why the tuner isn't working, only
            # while it isn't. Without it a driver that never starts looks the
            # same at the other end as a quiet band (22 Dec 2026).
            fault = getattr(self.tuner, "fault", "")
            if fault:
                payload += "\n" + f"FLT {quote(fault[:120], safe='')}"
            quality = self.quality_builder(snap)
            self.local_status(snap, quality, fault)
            try:
                sock.sendto((status_head + payload + "\n").encode(), status_to)
                self.sent += 1
                # Second port, same thread and same cadence. A
                # separate thread would let the two drift apart, and
                # a panel showing a MER from one moment beside a lock
                # state from another is how you chase a fault that is
                # not there.
                # A hub keeps the last one it was sent, so with nothing to
                # say it is told so: a tuner taken away went on showing the
                # signal it last had (22 Dec 2026).
                if quality or hub:
                    sock.sendto((quality_head + quality + "\n").encode(),
                                quality_to)
            except OSError as e:
                # Never fatal. A Remote Rx whose link is down keeps
                # trying: it is the end nobody can reach to restart
                # anything.
                print(f"[status] send failed ({e}) - continuing", file=sys.stderr)
            time.sleep(self.args.interval)

    def local_status(self, snap, quality, fault):
        moved = None
        if self.srt_aligner is not None:
            n = self.srt_aligner.datagrams
            moved, self._pieces = n > self._pieces, n
        m = re.search(r"(?m)^\$85,(-?\d+)", quality or "")
        write_local_status(snap, self.args, self.srt_sender, moved, int(m.group(1)) if m else None, fault)


class SettingsReceiver(threading.Thread):
    """Listens on the heartbeat's own socket for settings from the
    repeater. A newer, correctly signed set is saved, then the service
    restarts itself to apply it (systemd brings it back in about five
    seconds, reading the saved file)."""

    def __init__(self, args, sock, on_new):
        super().__init__(daemon=True, name="settings")
        self.args = args
        self.sock = sock
        self.on_new = on_new

    def handle_update(self, cmd, addr):
        """Act on an update command, once.

        Runs on this thread: it takes a minute or two and the heartbeat
        is on its own thread, so the repeater keeps hearing from the
        Remote Rx throughout. A failed update is reported and life goes
        on with the code that is already running.
        """
        if cmd["v"] <= self.args.update_version:
            return   # already done, or a replayed packet
        self.args.update_version = cmd["v"]
        if getattr(self.args, "local", False):
            # A local Remote Rx runs from the receiver's own checkout
            # (~/lynx/slave). An update here is a forced checkout of
            # THAT tree, which would switch the whole receiver to
            # another branch behind its back. The receiver's own Update
            # Now looks after this code instead.
            print(f"[update] refused: this is a local Remote Rx sharing "
                  f"the receiver's checkout - use Update Now on the "
                  f"receiver instead")
            return
        print(f"[update] asked by {addr[0]} to update to {cmd['ref']}")
        ok, msg, restart = updater.perform_update(
            self.args.slave_dir, self.args.slave_dir, cmd["ref"],
            self.args.update_file)
        print(f"[update] {msg}")
        if not ok:
            updater.note_result("refused", msg)
        elif not restart:
            updater.note_result("ok", msg)
        if ok and restart:
            self.on_new()

    def run(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
            except OSError:
                time.sleep(1)
                continue
            # An update command, on the same socket and signed the same
            # way, under its own magic. Checked first: both parsers
            # reject anything that is not theirs, so order only decides
            # which does the rejecting.
            # Signed with our own key (the repeater's Lynx) or the hub's:
            # either may manage us, and each can be withdrawn on its own.
            keys = getattr(self.args, "keys", None) or [self.args.key]
            cmd = next((c for c in (updater.parse_command_packet(data, k) for k in keys)
                        if c is not None), None)
            if cmd is not None:
                self.handle_update(cmd, addr)
                continue
            st, signed_by = None, None
            for k in keys:
                st = parse_settings_packet(data, k)
                if st is not None:
                    signed_by = k
                    break
            if st is None:
                if data.startswith((SETTINGS_MAGIC + "\n").encode(), 0) or data.startswith(b"LYNXUPD1\n"):
                    # Settings we can't check: the hub's page has a hub key we
                    # don't. lynx-wifi asks to join again, which brings it.
                    try:
                        with open(REKEY_FILE, "w") as f:
                            f.write(f"{time.time():.0f}\n")
                    except OSError:
                        pass
                continue
            if st["v"] <= self.args.settings_version:
                continue   # what we have, or older: a late or replayed packet
            try:
                n = take_wifi(st, signed_by)
                if n is not None:
                    print(f"[settings] {n} Wi-Fi network(s) from the hub, passed to lynx-wifi")
            except OSError as e:
                print(f"[settings] could not keep the Wi-Fi networks: {e}", file=sys.stderr)
            before = load_settings(self.args.settings_file)
            try:
                save_settings(self.args.settings_file, st)
            except OSError as e:
                print(f"[settings] could not save {self.args.settings_file}: {e}",
                      file=sys.stderr)
                continue
            if before and {k: v for k, v in before.items() if k != "v"} == \
                    {k: v for k, v in st.items() if k != "v"}:
                # Only its Wi-Fi changed (taken out above, for lynx-wifi):
                # nothing here to restart for. A restart for each Use now,
                # Test or Apply cost the picture every time, and during an
                # update's trial three of them rolled a good version back.
                self.args.settings_version = st["v"]
                print(f"[settings] version {st['v']} from {addr[0]}: Wi-Fi only, no restart needed")
                continue
            print(f"[settings] version {st['v']} from {addr[0]}: "
                  f"{st['freq_khz']} kHz, {st['sr']} ({self.args.sr_units}), "
                  f"name {st['name']!r}, locator {st['locator']!r} "
                  f"- saved, restarting to apply")
            updater.planned_restart(self.args.update_file)
            self.on_new()
            return


def add_common_args(ap, sr_help: str):
    """The arguments every Remote Rx takes, whatever its tuner.

    sr_help differs because the second tuning parameter does: symbol
    rate for a Minitiouner, channel bandwidth for a Knucker.
    """
    ap.add_argument("host", help="Lynx receiver's address at the repeater end")
    ap.add_argument("--freq", type=int, required=True,
                    help="frequency in kHz, e.g. 438000")
    ap.add_argument("--sr", type=int, required=True, help=sr_help)
    ap.add_argument("--name", default="",
                    help='what this Remote Rx calls itself, e.g. "GB3OO North"')
    ap.add_argument("--locator", default="", help="Maidenhead locator of this site")
    ap.add_argument("--status-port", type=int, default=DEFAULT_STATUS_PORT)
    ap.add_argument("--quality-port", type=int, default=None,
                    help=f"defaults to the status port minus {QUALITY_PORT_OFFSET}")
    ap.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    ap.add_argument("--key", default="",
                    help="shared key for settings and update commands from "
                         "the repeater; without it this Remote Rx is "
                         "configured locally only")
    ap.add_argument("--settings-file", default=DEFAULT_SETTINGS_FILE)
    ap.add_argument("--hub-name", default="",
                    help="through a hub (the BATC box): this Remote Rx's "
                         "name there, e.g. rx-g4xyz. host is then the hub")
    ap.add_argument("--hub-control-port", type=int,
                    default=DEFAULT_HUB_CONTROL_PORT,
                    help="the hub's control port for heartbeat and settings "
                         f"(default {DEFAULT_HUB_CONTROL_PORT})")
    ap.add_argument("--hub-key", default="",
                    help="a second key, given by the hub, so the hub's page "
                         "can set this Remote Rx up too")
    ap.add_argument("--srt-passphrase", default="",
                    help="SRT passphrase: a hub gives each Remote Rx its own")
    ap.add_argument("--local", action="store_true",
                    help="running on the receiver itself, from the "
                         "receiver's checkout: remote updates are refused "
                         "and the receiver's own Update Now applies")
    return ap


def prepare(args, sr_units: str, tuner_kind: str):
    """Everything between parsing the arguments and starting the tuner.

    Resolves the derived ports, applies any settings the repeater sent
    before, works out what version this is, and runs the update
    rollback check.

    tuner_kind is what this source module drives, reported in the
    heartbeat so the repeater can label the panel for the right tuner.
    Each module states its own rather than being asked to detect it:
    detection decides which module to RUN, and once running a module
    knows perfectly well what it is.

    Returns None to carry on, or an exit code the caller should return
    at once: 0 after a rollback (systemd is about to bring us back on
    the restored version), 2 for a configuration error.
    """
    args.sr_units = sr_units
    args.tuner_kind = tuner_kind
    args.hub_token = os.urandom(8).hex()   # see the heartbeat's header
    # Whoever may send us settings: the repeater's Lynx (KEY), the hub
    # (HUB_KEY), or both. args.key stays "is there any key at all", which
    # is what every source tests before listening for settings.
    args.keys = [k for k in (args.key, getattr(args, "hub_key", "")) if k]
    if not args.key and args.keys:
        args.key = args.keys[0]
    if args.quality_port is None:
        args.quality_port = args.status_port - QUALITY_PORT_OFFSET

    # Settings from the repeater win over the conf: they are the latest
    # thing anyone asked for, and they survive a power cut on the card.
    saved = load_settings(args.settings_file) if args.key else {}
    args.slave_dir = os.path.dirname(os.path.abspath(__file__))
    args.update_file = updater.DEFAULT_UPDATE_FILE
    args.update_version = 0

    # Before anything else: was the last start a new version that has
    # not yet proved itself? Each start counts against it, and past the
    # limit the previous commit is restored and we exit so systemd
    # brings us back on the old code. This is the net under a bad
    # update that got past the compile and start checks.
    # Not for a local Remote Rx: it never takes a remote update, and a
    # rollback here would rewind the receiver's own checkout.
    rolled, why = (False, "") if args.local else \
        updater.startup_check(args.slave_dir, args.update_file)
    if rolled:
        print(f"[update] {why} - restarting on the restored version")
        return 0

    args.version_commit, args.version_branch = local_version(args.slave_dir)

    args.settings_version = int(saved.get("v", 0) or 0)
    if saved:
        args.freq = int(saved.get("freq_khz") or args.freq)
        args.sr = int(saved.get("sr") or args.sr)
        if saved.get("name"):
            args.name = saved["name"]
        # Tested for presence rather than truth, so the repeater can
        # clear a locator by sending an empty one. "or" here would make
        # an empty locator mean "keep the old one", and a Remote Rx
        # that cannot be told to forget where it was is a nuisance.
        if "locator" in saved:
            args.locator = saved["locator"]
        # Presence AND not-None: the field exists in every settings file
        # written since 24 Nov 2026, but is null in one saved by a
        # repeater that did not send a latency. Null means "whatever the
        # conf says", not "zero".
        #
        # Only the SRT sources have this argument at all; a Remote Rx
        # sending plain UDP has no latency to set, and getattr keeps it
        # from being a special case in three source modules.
        if saved.get("srt_latency") is not None and \
                hasattr(args, "srt_latency"):
            args.srt_latency = int(saved["srt_latency"])

    # Through a hub: where the hub is, as it last told us. A new control
    # port is sent before the hub stops listening on the old one, and the
    # hub's other addresses before it moves; lynx-wifi picks which address
    # to use (HUB_HOST_FILE) when the current one stops answering.
    if getattr(args, "hub_name", "") and saved:
        try:
            if int(saved.get("hub_control_port") or 0) > 0:
                args.hub_control_port = int(saved["hub_control_port"])
        except (TypeError, ValueError):
            pass
        hosts = hub_hosts(saved, args.host)
        args.host = hosts[hub_host_index() % len(hosts)]

    if args.status_port == 9997:
        print("Refusing port 9997: Lynx binds that for its own local Picotuner.",
              file=sys.stderr)
        return 2
    return None
