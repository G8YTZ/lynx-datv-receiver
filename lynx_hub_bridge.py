#!/usr/bin/env python3
"""
Lynx hub bridge: manage a Remote Rx that reaches us through a hub (the BATC
box) as if it called this receiver directly.

    Remote Rx --calls--> hub <--calls-- this bridge --loopback--> Lynx

Neither end can be called through a hub, so both call it. The Remote Rx
sends its heartbeat to the hub's control port; this bridge subscribes to it
there by name, hands each heartbeat to Lynx on loopback exactly where a
Remote Rx on the internet would send it (its status port and the quality
port 96 below), and passes Lynx's replies (signed settings, and the Update
command) back up to the hub, which sends them on to the Remote Rx. The video
comes from the hub's viewing port as read:NAME and is handed to Lynx's own
SRT listener for that Remote Rx.

So Lynx needs nothing new: configure the Remote Rx in its Config page as
usual (enabled, its key, frequency and so on, status port and SRT port as
below), and run one bridge per Remote Rx.

Lynx replies to the address a heartbeat came from, so each bridge sends from
a loopback address of its own (127.0.0.2 by default; the whole of 127/8 is
this machine). That keeps a bridged Remote Rx from sharing 127.0.0.1 with a
Minitiouner plugged into the receiver itself.

The hub never holds the Remote Rx's key: it can pass the settings on but
cannot make or change them, and the Remote Rx checks every one.

    lynx_hub_bridge.py --hub hub.example.org --name rx-g4xyz
    (or as the lynx-hub-bridge@rx-g4xyz service, from /etc/lynx-hub-bridge/rx-g4xyz.conf)
"""
import argparse
import shutil
import socket
import subprocess
import sys
import threading
import time

MAGIC = "LXH1"
SUBSCRIBE_EVERY = 10          # the hub forgets a subscription after 30 s
QUALITY_PORT_OFFSET = 96      # as Lynx and the Remote Rx derive it


def log(msg):
    print(msg, flush=True)


class Bridge:
    def __init__(self, a):
        self.a = a
        self.hub_addr = None
        self.state = "starting"
        self.last_hb = 0.0
        self.up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)       # to and from the hub
        self.up.bind(("", 0))
        self.up.settimeout(1.0)
        self.down = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)     # to and from Lynx
        self.down.bind((a.loopback, 0))
        self.down.settimeout(1.0)
        self.status_to = ("127.0.0.1", a.status_port)
        self.quality_to = ("127.0.0.1", a.status_port - QUALITY_PORT_OFFSET)

    def resolve(self):
        try:
            self.hub_addr = (socket.gethostbyname(self.a.hub), self.a.control_port)
        except OSError as e:
            log(f"[bridge] cannot find {self.a.hub}: {e}")
            self.hub_addr = None

    def subscriber(self):
        """Subscribe now and every few seconds after; look the hub up again
        now and then, in case its address moves."""
        n = 0
        while True:
            if self.hub_addr is None or n % 30 == 0:
                self.resolve()
            if self.hub_addr:
                try:
                    self.up.sendto(f"{MAGIC} sub {self.a.name}\n".encode(), self.hub_addr)
                except OSError as e:
                    log(f"[bridge] subscribe failed: {e}")
            n += 1
            time.sleep(SUBSCRIBE_EVERY)

    def from_hub(self):
        while True:
            try:
                data, addr = self.up.recvfrom(8192)
            except socket.timeout:
                if self.last_hb and time.time() - self.last_hb > 15 and self.state == "receiving":
                    self.state = "silent"
                    log(f"[bridge] nothing from {self.a.name} for 15 s")
                continue
            except OSError:
                time.sleep(1)
                continue
            if self.hub_addr is None or addr[0] != self.hub_addr[0]:
                continue
            head, _, body = data.partition(b"\n")
            parts = head.decode(errors="replace").split()
            if len(parts) < 3 or parts[0] != MAGIC or parts[2] != self.a.name:
                continue
            kind = parts[1]
            if kind in ("status", "quality"):
                try:
                    self.down.sendto(body, self.status_to if kind == "status" else self.quality_to)
                except OSError:
                    pass
                if kind == "status":
                    self.last_hb = time.time()
                    if self.state != "receiving":
                        self.state = "receiving"
                        log(f"[bridge] heartbeat from {self.a.name} arriving")
            elif kind == "ok" and self.state == "starting":
                self.state = "subscribed"
                log(f"[bridge] subscribed to {self.a.name} at {self.a.hub}")
            elif kind == "no" and self.state != "unknown":
                self.state = "unknown"
                log(f"[bridge] the hub has no receiver called {self.a.name}")

    def from_lynx(self):
        """Lynx's replies to the heartbeat: settings, or the Update command."""
        while True:
            try:
                data, addr = self.down.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                time.sleep(1)
                continue
            if addr[0] != "127.0.0.1" or self.hub_addr is None:
                continue
            try:
                self.up.sendto(f"{MAGIC} cfg {self.a.name}\n".encode() + data, self.hub_addr)
                log(f"[bridge] passed {len(data)} bytes from Lynx to {self.a.name} "
                    f"({data[:8].decode(errors='replace')})")
            except OSError as e:
                log(f"[bridge] could not pass Lynx's reply on: {e}")

    def video(self):
        """The Remote Rx's stream from the hub, into Lynx's SRT listener for it.
        Started again whenever it ends, as the Remote Rx's own sender is."""
        src = (f"srt://{self.a.hub}:{self.a.view_port}?mode=caller&latency={self.a.latency}"
               f"&streamid=read:{self.a.name}")     # as it is: srt-live-transmit doesn't decode %3A
        dst = f"srt://127.0.0.1:{self.a.srt_port}?mode=caller&latency=120"
        while True:
            # -loglevel:error: a refused call is retried many times a second,
            # and libsrt's warning for each would bury everything else.
            cmd = ["srt-live-transmit", "-loglevel:error"] + (["-q"] if self.a.quiet else []) + [src, dst]
            if shutil.which("stdbuf"):
                cmd = ["stdbuf", "-oL", "-eL"] + cmd
            log(f"[video] {src} -> {dst}")
            try:
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, bufsize=1)
                for line in p.stdout:
                    line = line.rstrip()
                    if line:
                        log(f"[video] {line}")
                    if "disconnected" in line.lower():
                        p.terminate()
                        break
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            except FileNotFoundError:
                log("[video] srt-live-transmit not found: sudo apt install srt-tools")
            time.sleep(3)

    def run(self):
        log(f"[bridge] {self.a.name} through {self.a.hub}: control {self.a.control_port}, "
            f"video {self.a.view_port}; to Lynx on status port {self.a.status_port}, "
            f"SRT port {self.a.srt_port}, from {self.a.loopback}")
        for fn in (self.subscriber, self.from_hub, self.from_lynx):
            threading.Thread(target=fn, daemon=True).start()
        if self.a.srt_port:
            self.video()
        else:
            while True:
                time.sleep(3600)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--hub", required=True, help="the hub's address, e.g. hub.example.org")
    ap.add_argument("--name", required=True, help="the Remote Rx's name on the hub, e.g. rx-g4xyz")
    ap.add_argument("--control-port", type=int, default=9930, help="the hub's control port")
    ap.add_argument("--view-port", type=int, default=9900, help="the hub's viewing port")
    ap.add_argument("--status-port", type=int, default=10997,
                    help="this Remote Rx's status port in Lynx's Config (default 10997)")
    ap.add_argument("--srt-port", type=int, default=None,
                    help="its SRT port in Lynx's Config; default the status port minus 50. "
                         "0: no video, heartbeat and settings only")
    ap.add_argument("--latency", type=int, default=500, help="SRT latency from the hub, ms")
    ap.add_argument("--loopback", default="127.0.0.2",
                    help="the loopback address this bridge sends from (one per bridge)")
    ap.add_argument("--quiet", action="store_true", help="less from srt-live-transmit")
    a = ap.parse_args()
    if a.srt_port is None:
        a.srt_port = a.status_port - 50
    if not a.loopback.startswith("127."):
        sys.exit("--loopback must be a 127.x.x.x address")
    Bridge(a).run()


if __name__ == "__main__":
    main()
