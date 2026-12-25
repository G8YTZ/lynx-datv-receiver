"""Nona-Watch: the remote receivers on the BATC hub (Lynx-Edge).

A subscription is a name from the hub's list. Lynx asks the hub every few
seconds which receivers are sending, on what frequency and whose callsign
they hear, and fetches a picture only from the one on screen. So watching
six costs no more than watching one.

The list is an SRT connection with the stream ID "list:receivers"; the hub's
own notes (hub/lynx_srt_hub.c in Lynx-Edge) say what is in it. It is read
with the libsrt that mpv's ffmpeg already brought, through ctypes. From
Lynx-Enigma2's srt.py and remote.py, which do the same on a satellite box.

No Lynx imports, so it tests anywhere: test_nona_watch.py.
"""

import ctypes
import ctypes.util
import json
import re
import socket
import struct
import threading
import time
from urllib.parse import unquote

# The BATC hub, by number: its name also leads to an IPv6 address that does
# not answer (24 Dec 2026).
DEFAULT_HUB = "172.239.118.160:9900"
POLL_S = 4.0
STALE_S = 20.0              # no list for this long: nothing on it counts as live
READ_S = 3.0
SAME_KHZ = 300              # a carrier may be this far off and still be on the frequency

_HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
_NAME = re.compile(r"^[a-z0-9_-]{1,40}$")
_LOCATOR = re.compile(r"^[A-R]{2}[0-9]{2}[A-X]{2}$")
KINDS = {"knucker": "DVB-T/T2", "minitiouner": "DVB-S/S2", "picotuner": "DVB-S/S2"}
_NOT_A_CALL = ("", "locked", "search", "lost", "header", "no")

SRTO_RCVTIMEO, SRTO_CONNTIMEO, SRTO_STREAMID = 14, 36, 46
SRTS_CONNECTED = 5


def parse_hub(text):
    """(host, port) from "host:port", or None."""
    host, _, port = str(text or "").strip().partition(":")
    port = port or "9900"
    if not _HOST.match(host) or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    return host, int(port)


def stream_url(hub, name):
    """What mpv opens. Every part is checked: it goes on a command line."""
    if not hub or not _NAME.match(str(name)):
        raise ValueError("no such receiver")
    return "srt://%s:%d?streamid=read:%s" % (hub[0], hub[1], name)


def is_hub_url(url):
    return bool(re.match(r"^srt://[^/?]+\?streamid=read:[a-z0-9_-]+$", str(url or "")))


def parse(messages):
    """The hub's messages as {name: receiver}, or None if they are not a whole
    list (yet). It sends the list again every second in case a message is
    lost, so they may come twice or start part way."""
    found, want = {}, None
    for raw in messages:
        try:
            d = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(d, dict):
            return None
        if "n" in d:
            if d.get("v") != 1 or not isinstance(d["n"], int):
                return None
            want = d["n"]
            continue
        name = str(d.get("name", ""))
        now = (str(d.get("rx") or "").split() + ["", ""])[:2]
        loc = str(d.get("locator") or "").upper()
        try:
            khz = int(round(float(now[0]) * 1000))
        except ValueError:
            khz = 0
        town = "".join(c if c.isprintable() else " " for c in unquote(str(d.get("town") or "")))
        found[name] = {"name": name, "town": " ".join(town.split())[:40],
                       "locator": loc if _LOCATOR.match(loc) else "", "live": d.get("live") is True,
                       "kind": KINDS.get(str(d.get("tuner") or "").lower(), ""),   # "" from a hub before 0.40
                       "khz": khz, "callsign": now[1][:20] if now[1].lower() not in _NOT_A_CALL else ""}
    if want is None or len(found) < want:
        return None
    return {n: r for n, r in found.items() if _NAME.match(n)}


_lib = []


def _libsrt():
    if not _lib:
        found = None
        for n in (ctypes.util.find_library("srt"), "libsrt.so.1.5", "libsrt-gnutls.so.1.5", "libsrt.so.1.4",
                  "libsrt-gnutls.so.1.4", "libsrt.so"):
            try:
                found = ctypes.CDLL(n) if n else None
            except OSError:
                continue
            if found is not None:
                found.srt_startup()
                found.srt_setloglevel(2)        # critical only
                break
        _lib.append(found)
    return _lib[0]


class _SockAddrIn(ctypes.Structure):
    _fields_ = [("family", ctypes.c_ushort), ("port", ctypes.c_ushort),
                ("addr", ctypes.c_uint32), ("zero", ctypes.c_ubyte * 8)]


def _call_hub(hub, sid, seconds):
    """(library, socket) calling hub with this stream ID; socket None if it
    didn't answer. Its reads give up after `seconds`."""
    lib = _libsrt()
    if lib is None:
        raise RuntimeError("no SRT library on this machine")
    addr = socket.getaddrinfo(hub[0], hub[1], socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]
    sa = _SockAddrIn(socket.AF_INET, socket.htons(hub[1]), struct.unpack("=I", socket.inet_aton(addr))[0])
    s = lib.srt_create_socket()
    if s < 0:
        return lib, None
    ms = ctypes.c_int(int(seconds * 1000))
    lib.srt_setsockflag(s, SRTO_STREAMID, ctypes.c_char_p(sid), len(sid))
    for o in (SRTO_CONNTIMEO, SRTO_RCVTIMEO):
        lib.srt_setsockflag(s, o, ctypes.byref(ms), ctypes.sizeof(ms))
    if lib.srt_connect(s, ctypes.byref(sa), ctypes.sizeof(sa)) < 0:
        lib.srt_close(s)
        return lib, None
    return lib, s


def messages(hub, seconds, enough):
    """What the hub sends to "list:receivers", as a list of bytes. Blocks."""
    lib, s = _call_hub(hub, b"list:receivers", seconds)
    out = []
    if s is None:
        return out
    try:
        buf, end = ctypes.create_string_buffer(1500), time.monotonic() + seconds
        while time.monotonic() < end:
            n = lib.srt_recvmsg(s, buf, 1500)
            if n <= 0:
                break
            out.append(buf.raw[:n])
            if enough(out):
                break
        return out
    finally:
        lib.srt_close(s)


def sends_pictures(hub, name, seconds):
    """Whether stream `name` is live there: True at its first packet, False
    after `seconds` without one. None if the hub can't be reached or won't
    give it. Closes at once, so a live stream costs a moment, not the lot."""
    lib, s = _call_hub(hub, b"read:" + name.encode(), 3)
    if s is None:
        return None
    try:
        buf, end = ctypes.create_string_buffer(1500), time.monotonic() + seconds
        while time.monotonic() < end:
            if lib.srt_recvmsg(s, buf, 1500) > 0:
                return True
            if lib.srt_getsockstate(s) != SRTS_CONNECTED:
                return None
        return False
    finally:
        lib.srt_close(s)


class StreamWatch(threading.Thread):
    """Whether an SRT stream is live: for a stream what RTMPStreamProbe is for
    a BATC one. While there is nothing it waits on the line, so a start is
    seen at once. While it is live it only looks in: every few seconds on
    screen, less often off it, as a site may be on a monthly allowance."""

    def __init__(self, hub, name, on_screen=lambda: False, look=sends_pictures):
        super().__init__(daemon=True, name=f"nona-srt-{name}")
        self.hub, self.stream, self.on_screen, self.look = hub, name, on_screen, look
        self.is_active, self.reachable, self.last_change, self.misses = False, None, None, 0

    def once(self):
        """One look; returns how long to leave it before the next."""
        try:
            got = self.look(self.hub, self.stream, 3 if self.is_active else 60)
        except Exception as e:
            got = None
            if self.reachable is not False:
                print(f"[nona] {self.stream}: {str(e) or type(e).__name__}")
        self.reachable = got is not None
        self.misses = 0 if got else self.misses + 1
        # A single empty look while live may only be a lost packet or a busy hub.
        now = bool(got) or (self.is_active and self.misses < 2)
        if now != self.is_active:
            self.is_active, self.last_change = now, time.time()
        if got is None:
            return 5
        if not got:
            return 0
        return 5 if self.on_screen() else 15

    def run(self):
        while True:
            time.sleep(self.once())


def fetch(hub, messages_fn=messages):
    """{name: receiver}, or None if the hub did not give its list."""
    got = messages_fn(hub, READ_S, lambda m: parse(m) is not None)
    return parse(got) if got else None


class HubWatch(threading.Thread):
    """Keeps the hub's list fresh while Nona-Watch has remote receivers."""

    def __init__(self, hub, fetch_fn=fetch):
        super().__init__(daemon=True, name="nona-hub-list")
        self.hub, self.fetch_fn = hub, fetch_fn
        self.receivers, self.heard_at, self.error = {}, None, ""

    def once(self):
        try:
            got = self.fetch_fn(self.hub)
            error = "" if got is not None else "the hub isn't answering"
        except Exception as e:
            got, error = None, str(e) or type(e).__name__
        if error != self.error:
            print(f"[nona] {error or 'the hub is answering'}")
            self.error = error
        if got is not None:
            self.receivers, self.heard_at = got, time.monotonic()

    def run(self):
        while True:
            self.once()
            time.sleep(POLL_S)

    def get(self, name):
        """The receiver as last heard of, or None if the hub is silent or doesn't have it."""
        if self.heard_at is None or time.monotonic() - self.heard_at > STALE_S:
            return None
        return self.receivers.get(name)


def call(text):
    """A callsign to compare by: G8YTZ, g8ytz and G8YTZ/P are one station."""
    parts = [p for p in re.split(r"[/\s]+", str(text or "").upper()) if p]
    return max(parts, key=len) if parts else ""


def guard_loops(cfg, own):
    """Whether to leave out receivers hearing this station's own callsign: for
    a repeater. At home, seeing yourself on somebody's receiver is the point."""
    g = (cfg or {}).get("loop_guard")
    return bool(re.match(r"^GB[37]", str(own or "").upper())) if g is None else bool(g)


def state(rx, src, own=""):
    """Whether a subscription has something to show, and why not:
    "live", "no signal", "elsewhere" (its owner has retuned it), "ourselves"
    (it hears this repeater's own output: showing that would make a loop) or
    "unknown"."""
    if rx is None:
        return "unknown"
    if not rx["live"]:
        return "no signal"
    want = int(src.get("freq") or 0)
    if want and rx["khz"] and abs(rx["khz"] - want) > SAME_KHZ:
        return "elsewhere"
    if own and call(rx["callsign"]) == call(own):
        return "ourselves"
    return "live"


def plan(active, stations, shown, last_station):
    """How the picker should treat stations heard by more than one receiver.

    active: {idx: bool}; stations: {idx: callsign or ""}; shown: the source on
    screen or None; last_station: whose picture was last on screen.

    (order, quiet): the order to try sources in when nothing is on screen,
    and those not to be announced as "wants in". If the receiver on screen
    loses a station that another still hears, that other one is next, ahead
    of anybody waiting: it is the same over going on. A station that is on
    screen already is not waiting to get in."""
    want = call(last_station)
    same = [i for i in active if want and active[i] and call(stations.get(i)) == want]
    order = same + [i for i in sorted(active) if i not in same]
    here = call(stations.get(shown)) if shown is not None else ""
    quiet = {i for i in active if here and i != shown and call(stations.get(i)) == here}
    # Two receivers with the same newcomer: announced once.
    seen = set()
    for i in sorted(active):
        c = call(stations.get(i))
        if active[i] and i != shown and c and i not in quiet:
            if c in seen:
                quiet.add(i)
            seen.add(c)
    return order, quiet
