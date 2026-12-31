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

import destinations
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

# Remote configuration. The repeater answers our heartbeat with our
# settings when we are running an older version; we check its signature
# with the key shared at install, save them so a power cut brings us
# back the same, and restart to apply them.
SETTINGS_MAGIC = "LYNXCFG1"
DEFAULT_SETTINGS_FILE = "/var/lib/lynx-slave/settings.json"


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


def clean_second(v):
    """{"freq_khz": n, "sr": n} for a second tuner, or None for no such
    thing, which is also what anything malformed means."""
    try:
        freq, sr = int(v["freq_khz"]), int(v["sr"])
    except (TypeError, KeyError, ValueError):
        return None
    return {"freq_khz": freq, "sr": sr} if 144000 <= freq <= 2450000 and 33 <= sr <= 27500 else None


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
    # Where to send the pictures, optional (16 Dec 2026). Absent from an
    # older repeater, which must mean "leave the list alone": None. An
    # empty list means "only the addresses in the conf".
    st["hosts"] = destinations.clean_hosts(st.get("hosts"))
    # A USB PicoTuner's second tuner, on the receiver itself (--local).
    st["second"] = clean_second(st.get("second"))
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


# What this Remote Rx is doing, for its own small display and its green
# light (status_display.py). In memory, never on the card.
LOCAL_STATUS_FILE = "/dev/shm/lynx-slave-status.json"


def write_local_status(snap, args, sender=None, sent=None, dbm=None, fault="", path=LOCAL_STATUS_FILE):
    """streaming: locked, not known to be unlinked, and the count of pieces
    handed to SRT went up since last time. sent None means this source
    doesn't count them, and locked and linked have to do. Never raises: the
    heartbeat's thread calls this, and a display is not worth losing that
    for."""
    try:
        if getattr(args, "tuner_kind", "") == "picotuner_nodriver":
            fault = fault or "No driver for it"
        # Plain UDP can't tell whether anyone is there: None, not False.
        linked = bool(sender.connected) if sender else None
        d = {k: snap.get(k) for k in ("locked", "callsign", "frequency_khz", "mer_db", "snr_db")}
        d.update(freq=args.freq, sr=args.sr, units=getattr(args, "sr_units", "kS/s"),
                 hub=False, linked=linked,
                 streaming=bool(snap.get("locked") and linked is not False and sent is not False),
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
        # For the display and the green light: set by the source once it has
        # them (see write_local_status). A second tuner's sender turns
        # local_display off, so two of them don't write the one file.
        self.local_display = True
        self.srt_sender = None
        self.srt_aligner = None
        self._pieces = 0
        # Bound now, so the settings receiver can listen on it from the
        # start: the repeater replies to the address and port our
        # heartbeat comes from, which is what gets through NAT.
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", 0))
        # With no key there is no SettingsReceiver on this socket, but a
        # list of receivers still needs their replies read to know which
        # are answering. With a key, the SettingsReceiver reads them.
        dest = getattr(args, "dest", None)
        if dest is not None and dest.several() and not args.key:
            threading.Thread(target=self._read_replies, daemon=True,
                             name="replies").start()

    def _read_replies(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
                self.args.dest.note_reply(addr[0])
            except OSError:
                time.sleep(1)

    def run(self):
        sock = self.sock
        site = build_site_line(self.args.name, self.args.locator) if self.args.name else None
        # "CFG <version>": the settings we are running, so the repeater
        # knows whether to send newer ones. "CFG -": no key, so none can
        # be applied here.
        cfg_line = f"CFG {self.args.settings_version}" if self.args.key else "CFG -"
        # "VER <commit> <branch>": what code this Remote Rx is running,
        # so the repeater can say whether it is behind. Fixed two
        # fields, "-" when unknown, so the parser never has to guess.
        ver_line = f"VER {self.args.version_commit} {self.args.version_branch}"
        # "TUN <kind>": which tuner this is, so the repeater can show the
        # fields that tuner actually measures rather than a Minitiouner's
        # labels with gaps in them. One token, no spaces. An older Remote
        # Rx sends no TUN line at all, which the repeater has to read as
        # a Minitiouner - every one built so far is one.
        # Built on each heartbeat, below: a second tuner's says why when it
        # is not running, and that can change.
        # "NET <kind> <dbm> <link>": how this Remote Rx is attached to
        # the network. Rebuilt every poll rather than once, because the
        # whole point is to watch it change - a card that drifts from
        # -66 to -78 over an afternoon is the story, and a figure read
        # at boot would never tell it.
        #
        # Cheap: two small reads from /proc and sysfs, no subprocess.
        # See net_info.py for why it is not `iw`.
        dest = getattr(self.args, "dest", None)
        while self.running:
            snap = self.tuner.snapshot()
            rx = build_status_line(snap, self.args.freq)
            payload = f"{site}\n{rx}" if site else rx
            tun_line = f"TUN {getattr(self.args, 'tuner_kind', 'minitiouner')}"
            payload += ("\n" + cfg_line + "\n" + ver_line + "\n" + tun_line
                        + "\n" + net_info.heartbeat_line())
            quality = ""
            # With a list of receivers (16 Dec 2026), the heartbeat goes
            # to every one of them, each told whether it is getting the
            # pictures ("DST active ..." or "DST standby ..."), so a
            # receiver that has gone can be seen coming back. The
            # quality block and the video go to the active one only.
            # With one receiver nothing changes, not even the bytes.
            if dest is not None and dest.several():
                try:
                    dest.tick()
                except Exception as e:      # never the heartbeat's end
                    print(f"[dest] {e}", file=sys.stderr)
                self.args.host = dest.host
                for h, dst_line in dest.heartbeat_targets():
                    if h == self.args.host:
                        continue
                    try:
                        sock.sendto((payload + "\n" + dst_line + "\n").encode(),
                                    (h, self.args.status_port))
                    except OSError as e:
                        print(f"[status] send to {h} failed ({e}) - continuing",
                              file=sys.stderr)
                payload += "\n" + dest.heartbeat_targets()[dest.active][1]
            quality = ""
            try:
                sock.sendto((payload + "\n").encode(),
                            (self.args.host, self.args.status_port))
                self.sent += 1
                # Second port, same thread and same cadence. A
                # separate thread would let the two drift apart, and
                # a panel showing a MER from one moment beside a lock
                # state from another is how you chase a fault that is
                # not there.
                quality = self.quality_builder(snap)
                if quality:
                    sock.sendto((quality + "\n").encode(),
                                (self.args.host, self.args.quality_port))
            except OSError as e:
                # Never fatal. A Remote Rx whose link is down keeps
                # trying: it is the end nobody can reach to restart
                # anything.
                print(f"[status] send failed ({e}) - continuing", file=sys.stderr)
            if self.local_display:
                self.local_status(snap, quality, getattr(self.tuner, "fault", ""))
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
        if ok and restart:
            self.on_new()

    def run(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
            except OSError:
                time.sleep(1)
                continue
            # Any reply shows that receiver is there (16 Dec 2026). An
            # ACK says nothing else. With several receivers, only the
            # one getting our pictures may configure or update us, so
            # two holding different settings cannot pull us about.
            dest = getattr(self.args, "dest", None)
            if dest is not None:
                dest.note_reply(addr[0])
                if destinations.is_ack(data):
                    continue
                if not dest.is_active_addr(addr[0]):
                    continue
            elif destinations.is_ack(data):
                continue
            # An update command, on the same socket and signed the same
            # way, under its own magic. Checked first: both parsers
            # reject anything that is not theirs, so order only decides
            # which does the rejecting.
            cmd = updater.parse_command_packet(data, self.args.key)
            if cmd is not None:
                self.handle_update(cmd, addr)
                continue
            st = parse_settings_packet(data, self.args.key)
            if st is None:
                continue
            if st["v"] <= self.args.settings_version:
                continue   # what we have, or older: a late or replayed packet
            try:
                save_settings(self.args.settings_file, st)
            except OSError as e:
                print(f"[settings] could not save {self.args.settings_file}: {e}",
                      file=sys.stderr)
                continue
            print(f"[settings] version {st['v']} from {addr[0]}: "
                  f"{st['freq_khz']} kHz, {st['sr']} ({self.args.sr_units}), "
                  f"name {st['name']!r}, locator {st['locator']!r}, "
                  f"receivers {st['hosts'] if st['hosts'] is not None else '(unchanged)'} "
                  f"- saved, restarting to apply")
            self.on_new()
            return


def add_common_args(ap, sr_help: str):
    """The arguments every Remote Rx takes, whatever its tuner.

    sr_help differs because the second tuning parameter does: symbol
    rate for a Minitiouner, channel bandwidth for a Knucker.
    """
    ap.add_argument("host", help="Lynx receiver's address at the repeater end")
    ap.add_argument("--hosts", default="",
                    help="more receivers to fall back to, in order "
                         "(LYNX_HOSTS in the conf): the pictures go to the "
                         "first one answering")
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
    args.second = clean_second(saved.get("second")) if args.local else None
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

    # The receivers, in order (16 Dec 2026): those the repeater sent first,
    # then the conf's own, so a list pushed by mistake can never leave the
    # card with nowhere to go. A local Remote Rx has only its receiver.
    conf_hosts = [args.host] + (destinations.clean_hosts(
        getattr(args, "hosts", "") or "", limit=8) or [])
    # Plain UDP video (on a LAN) is sent from the tuner's own start-up
    # and cannot follow a move, so a list applies to SRT only.
    single = args.local or getattr(args, "transport", "srt") != "srt"
    if single:
        conf_hosts = [args.host]
    sent = destinations.clean_hosts(saved.get("hosts")) if saved and not single else None
    args.dest = destinations.Destinations(destinations.merge(sent, conf_hosts))
    args.host = args.dest.host
    if args.dest.several():
        print(f"[dest] receivers in order: {', '.join(args.dest.hosts)}")

    if args.status_port == 9997:
        print("Refusing port 9997: Lynx binds that for its own local Picotuner.",
              file=sys.stderr)
        return 2
    return None
