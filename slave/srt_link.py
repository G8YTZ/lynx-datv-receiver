"""
SRT transport for a Slave Rx: line the stream up, then call the repeater.

    Longmynd --UDP 510-byte pieces--> TsAligner --UDP 1316--> srt-live-transmit --SRT--> Lynx

WHY ALIGN HERE
--------------
Longmynd sends 510-byte pieces, which is what is left of the FTDI chip's
framing, and 510 is not a multiple of 188, so every datagram straddles TS
packets. SRT carries whatever it is given in 1316-byte chunks, so a
misaligned stream would arrive misaligned. Doing it on the Slave means
the repeater receives the same clean 7 x 188 datagrams a Picotuner sends,
and its own _align() becomes a safety net rather than a necessity.

WHY THE SLAVE CALLS
-------------------
A Slave on somebody's home broadband can always call out; nobody can
call in without port forwarding at every site. The repeater listens, one
port per Slave, and that is the only place a port needs opening.

WHY A SUPERVISED srt-live-transmit
----------------------------------
There is no maintained Python binding for libsrt. srt-live-transmit is
the reference tool, small and already on the Zero (Debian trixie,
srt-tools). It is restarted whenever it exits, so a dropped link or a
repeater restart heals by itself: the Slave is the end nobody can reach.
"""

import socket
import shutil
import subprocess
import sys
import threading
import re
import time
from urllib.parse import quote

TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47
TS_DATAGRAM_SIZE = TS_PACKET_SIZE * 7          # 1316, as a Picotuner sends
TS_MAX_RESYNC_BYTES = TS_PACKET_SIZE * 16

# Local hop: Longmynd sends here, the aligner forwards to the next port,
# srt-live-transmit reads that. Loopback only, never seen on the network.
LONGMYND_LOCAL_PORT = 15998
ALIGNED_LOCAL_PORT = 15999

# The repeater listens on the Slave's status port minus this, derived
# the same way at both ends, as the quality port is.
SRT_PORT_OFFSET = 50

RESTART_DELAY_SECS = 2.0

PASSPHRASE_RE = re.compile(r"(passphrase=)[^&\s'\"]+")


class TsAligner:
    """Turns arbitrary-length chunks into whole, sync-aligned 1316-byte
    datagrams. The same rules as the repeater's lynx_relay._align():
    every packet in a group is checked before any of it is sent, and
    anything doubtful is dropped rather than passed on."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        buf = self.buf
        buf.extend(data)
        if not buf or buf[0] != TS_SYNC_BYTE:
            idx = buf.find(TS_SYNC_BYTE)
            if idx < 0:
                if len(buf) > TS_MAX_RESYNC_BYTES:
                    del buf[:-TS_PACKET_SIZE]
                return
            del buf[:idx]
        while len(buf) >= TS_DATAGRAM_SIZE:
            first_bad = None
            for off in range(0, TS_DATAGRAM_SIZE, TS_PACKET_SIZE):
                if buf[off] != TS_SYNC_BYTE:
                    first_bad = off
                    break
            if first_bad is None:
                yield bytes(buf[:TS_DATAGRAM_SIZE])
                del buf[:TS_DATAGRAM_SIZE]
                continue
            if first_bad >= TS_PACKET_SIZE:
                yield bytes(buf[:first_bad])
            del buf[:first_bad + 1]
            idx = buf.find(TS_SYNC_BYTE)
            if idx < 0:
                buf.clear()
                return
            del buf[:idx]


class AlignerThread(threading.Thread):
    """Receives Longmynd's pieces on loopback and forwards aligned groups."""

    def __init__(self, stop):
        super().__init__(daemon=True, name="ts-aligner")
        self.stop = stop
        self.datagrams = 0

    def run(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        rx.bind(("127.0.0.1", LONGMYND_LOCAL_PORT))
        rx.settimeout(0.5)
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        out = ("127.0.0.1", ALIGNED_LOCAL_PORT)
        aligner = TsAligner()
        while not self.stop.is_set():
            try:
                data = rx.recv(4096)
            except socket.timeout:
                continue
            except OSError as e:
                print(f"[srt] aligner receive failed: {e}", file=sys.stderr)
                time.sleep(0.5)
                continue
            for dg in aligner.feed(data):
                try:
                    tx.sendto(dg, out)
                    self.datagrams += 1
                except OSError:
                    pass   # nothing listening yet: srt-live-transmit restarting


def srt_target(host, port, latency_ms, streamid, passphrase=""):
    """The caller URI. streamid carries the Slave's name for the
    repeater's logs; the port is what identifies the Slave.

    passphrase: for a hub (the BATC box), where each Remote Rx calls a
    port of its own with a passphrase of its own, so nobody else can
    send as it. A repeater's own Lynx listens without one."""
    q = f"mode=caller&latency={int(latency_ms)}"
    if streamid:
        # ':' left as it is: a hub reads "publish:rx-g4xyz", and
        # srt-live-transmit passes the stream ID on without decoding it.
        q += "&streamid=" + quote(streamid, safe=":")
    if passphrase:
        q += "&passphrase=" + quote(passphrase, safe="")
    return f"srt://{host}:{port}?{q}"


# Touched every 15 s while our SRT is connected: proof the far end (the hub)
# is reachable from the network we are on.
HUB_OK_FILE = "/dev/shm/lynx-slave-hub-ok"
# Touched when the far end answers but refuses us (a new passphrase, say):
# the network is fine, so lynx-wifi asks to join again rather than moving
# to another network.
HUB_SEEN_FILE = "/dev/shm/lynx-slave-hub-seen"
# Touched at each fresh SRT connection. After a change of Wi-Fi the old
# connection can still read as up for a few seconds, so lynx-wifi asks for a
# connection made since the change before it calls a network good.
HUB_CONNECT_FILE = "/dev/shm/lynx-slave-hub-connect"
# srt-live-transmit's last word that wasn't routine (passphrase masked): why
# a network that should reach the hub didn't, for lynx-wifi to report.
SRT_MSG_FILE = "/dev/shm/lynx-slave-srt-msg"


def mark_seen():
    try:
        with open(HUB_SEEN_FILE, "w") as f:
            f.write(f"{time.time():.0f}\n")
    except OSError:
        pass


def udp_waiting(port, path="/proc/net/udp"):
    """Bytes nobody has read yet on this loopback port."""
    try:
        with open(path) as f:
            for line in f.readlines()[1:]:
                p = line.split()
                if int(p[1].rsplit(":", 1)[1], 16) == port:
                    return int(p[4].split(":")[1], 16)
    except (OSError, ValueError, IndexError):
        pass
    return 0


class SrtSender(threading.Thread):
    """Keeps srt-live-transmit running, restarting it whenever it exits."""

    def __init__(self, host, port, latency_ms, streamid, stop, passphrase=""):
        super().__init__(daemon=True, name="srt-sender")
        self.cmd = ["srt-live-transmit",
                    f"udp://127.0.0.1:{ALIGNED_LOCAL_PORT}",
                    srt_target(host, port, latency_ms, streamid, passphrase)]
        # What the journal shows: never the passphrase itself.
        self.shown = srt_target(host, port, latency_ms, streamid,
                                "***" if passphrase else "")
        self._target = (host, port, latency_ms, streamid, passphrase)
        self.stop = stop
        self.proc = None
        self.starts = 0
        self.connected = False
        threading.Thread(target=self._mark, daemon=True, name="srt-ok").start()
        threading.Thread(target=self._watch, daemon=True, name="srt-watch").start()

    def _watch(self):
        """A caller that has stopped doing its job without ending: the
        picture piles up unread in front of it, or it has been calling for a
        minute. run() starts another."""
        proc, since, piled = None, 0.0, 0
        while not self.stop.is_set():
            self.stop.wait(5)
            if self.proc is not proc:
                proc, since, piled = self.proc, time.monotonic(), 0
                continue
            if proc is None or proc.poll() is not None:
                continue
            piled = piled + 1 if udp_waiting(ALIGNED_LOCAL_PORT) > 50000 else 0
            if self.connected:
                since = time.monotonic()
            if piled >= 6 or time.monotonic() - since > 60:
                print("[srt] srt-live-transmit is stuck " + ("(it has stopped reading)" if piled >= 6
                      else "(no connection after a minute)") + " - starting it again", flush=True)
                proc.kill()

    def cmd_now(self):
        """The call, with the hub's IPv4 address looked up afresh each time:
        on a network that also has IPv6 (Starlink's does), srt-live-transmit
        could try an IPv6 address the hub doesn't listen on, and a name
        looked up on the last network may not be the right one on this."""
        host, port, latency_ms, streamid, passphrase = self._target
        try:
            ip = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]
        except (OSError, IndexError):
            return self.cmd
        return [self.cmd[0], self.cmd[1], srt_target(ip, port, latency_ms, streamid, passphrase)]

    def _mark(self):
        """While the far end has us, say so in HUB_OK_FILE (memory, not the
        card): lynx-wifi tries another network when it goes stale."""
        while not self.stop.is_set():
            if self.connected:
                try:
                    with open(HUB_OK_FILE, "w") as f:
                        f.write(f"{time.time():.0f}\n")
                except OSError:
                    pass
            self.stop.wait(15)

    def run(self):
        while not self.stop.is_set():
            self.starts += 1
            print(f"[srt] calling {self.shown}")
            try:
                # Its messages are read here and passed to the journal:
                # connect, disconnect and errors are exactly what a remote
                # fault report needs. Line-buffered so we see them at once.
                cmd = self.cmd_now()
                if shutil.which("stdbuf"):
                    cmd = ["stdbuf", "-oL", "-eL"] + cmd
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT,
                                             text=True, bufsize=1)
                for line in self.proc.stdout:
                    # srt-live-transmit prints the whole URL ("Media path:"),
                    # passphrase and all: never let that reach the journal.
                    line = PASSPHRASE_RE.sub(r"\1***", line.rstrip())
                    if line:
                        print(line, flush=True)
                    # srt-live-transmit does not call again once the far end
                    # has gone (a reboot of the receiver, a broken link): it
                    # carries on reading UDP and throwing it away for ever.
                    # So a disconnect means start a fresh caller.
                    low = line.lower()
                    if line and not line.startswith("Media path"):
                        try:
                            with open(SRT_MSG_FILE, "w") as fh:
                                fh.write(line[:200] + "\n")
                        except OSError:
                            pass
                    if "reject" in low:
                        mark_seen()
                    if "connected" in low and "disconnected" not in low:
                        self.connected = True
                        for f in (HUB_CONNECT_FILE, HUB_OK_FILE):
                            try:
                                with open(f, "w") as fh:
                                    fh.write(f"{time.time():.0f}\n")
                            except OSError:
                                pass
                    if "disconnected" in low:
                        self.connected = False
                        print("[srt] receiver went away - calling again",
                              flush=True)
                        self.proc.terminate()
                        break
                self.connected = False
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
                rc = self.proc.returncode
            except FileNotFoundError:
                print("[srt] srt-live-transmit not found: sudo apt install srt-tools",
                      file=sys.stderr)
                rc = None
            if self.stop.is_set():
                break
            print(f"[srt] srt-live-transmit exited (rc={rc}) - "
                  f"calling again in {RESTART_DELAY_SECS:.0f}s", flush=True)
            time.sleep(RESTART_DELAY_SECS)

    def terminate(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
