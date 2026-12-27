#!/usr/bin/env python3
"""A small display on a Remote Rx: is it locked, and is it streaming?

A 128 x 64 OLED on the Pi's I2C pins, 0.96" (SSD1306 or SSD1315, which takes
the same commands) or 1.3" (SH1106). Some 0.96" ones are yellow for the top 16
rows and blue below, so no line of text crosses from row 15 to row 16.
Asked for by Ian G8XZD, the first outside tester, 23 Dec 2026.

    VCC -> pin 1 (3.3 V)     SDA -> pin 3
    GND -> pin 9             SCL -> pin 5

Go by the names printed on the display: makers put VCC and GND either way
round.

Nothing to set up. status_display.py (the lynx-slave-display service) runs this
in a thread of its own; it turns I2C on, looks for a display, and goes on
looking if there isn't one. With
no display fitted nothing else changes, and no fault here can reach the
receiver: everything is caught, and the picture never passes through it.

The two chips differ in one way that shows: an SH1106 has 132 columns with
the glass on the middle 128, so code for the other one is two dots out with
rubbish down the edge. They answer a status read differently, which tells
them apart. If that ever guesses wrong, OLED= in /etc/lynx-slave.conf says:
ssd1306, sh1106 or off, and "flip" as well (OLED="sh1106 flip") turns the
picture upside down.

Try it by hand: sudo python3 oled.py --test
Standard library only.
"""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from oled_font import FONTS                                     # noqa: E402

STATUS_FILE = "/dev/shm/lynx-slave-status.json"     # remote_common.StatusSender writes it
BUS = "/dev/i2c-1"
ADDRESSES = (0x3C, 0x3D)
I2C_SLAVE = 0x0703
W, H = 128, 64
STALE_SECS = 10
LOOK_SECS = 30          # no display: how often to look again


# ---------------------------------------------------------------- drawing
class Canvas:
    """The picture as eight pages of 128 bytes, the way both chips store it."""

    def __init__(self):
        self.pages = [bytearray(W) for _ in range(H // 8)]

    def dot(self, x, y, on=True):
        if 0 <= x < W and 0 <= y < H:
            if on:
                self.pages[y >> 3][x] |= 1 << (y & 7)
            else:
                self.pages[y >> 3][x] &= ~(1 << (y & 7))

    def box(self, x, y, w, h):
        for yy in range(y, y + h):
            for xx in range(x, x + w):
                self.dot(xx, yy)

    def text(self, x, y, s, font="small", on=True):
        w, h, data = FONTS[font]
        n = (w + 3) // 4
        for ch in s:
            i = ord(ch) - 32
            if not 0 <= i < 95:
                i = ord("?") - 32
            for row in range(h):
                at = (i * h + row) * n
                bits = int(data[at:at + n], 16)
                for col in range(w):
                    if bits >> (w - 1 - col) & 1:
                        self.dot(x + col, y + row, on)
            x += w

    def shifted(self, dx):
        """Moved sideways a dot or two, so no dot is lit for ever: these
        displays burn in."""
        return [bytes(dx) + bytes(p[:W - dx]) for p in self.pages]


def fit(s, font, width=W - 2):
    return s[:width // FONTS[font][0]]


def plain(s):
    return re.sub(r"[^ -~]", "?", str(s or "")).strip()


def centre(c, y, s, font):
    s = fit(s, font)
    c.text((W - 2 - len(s) * FONTS[font][0]) // 2, y, s, font)


def bar(c, s):
    """The bottom line, light on dark or dark on light."""
    c.box(0, 50, W - 2, 14)
    s = fit(s, "bold")
    c.text((W - 2 - len(s) * FONTS["bold"][0]) // 2, 51, s, "bold", on=False)


def message(top, big="", lines=(), foot=""):
    c = Canvas()
    centre(c, 0, top, "bold")
    y = 14 if big else 16
    if big:
        centre(c, y, big, "big")
        y += 20
    for s in lines:
        centre(c, y, s, "small")
        y += 13
    if foot:
        bar(c, foot)
    return c


def receiving(st):
    """On a hub or a repeater: what it is tuned to, what it hears, and
    whether the picture is getting away."""
    c = Canvas()
    locked = bool(st.get("locked"))
    khz = (locked and st.get("frequency_khz")) or st.get("freq") or 0
    unit = "kS" if st.get("units") == "kS/s" else "kHz"
    c.text(0, 0, fit(f"{khz / 1000:.3f}", "small"), "small")
    right = f"{st.get('sr') or '-'}{unit}"
    c.text(W - 2 - len(right) * FONTS["small"][0], 0, right, "small")
    if st.get("fault"):
        centre(c, 14, "NO TUNER", "big")
        c.text(0, 36, fit(plain(st["fault"]), "small"), "small")
    elif locked:
        centre(c, 14, plain(st.get("callsign")) or "LOCKED", "big")
        q = [f"{name} {st[k]:.1f}dB" for k, name in (("mer_db", "MER"), ("snr_db", "SNR")) if st.get(k)]
        if st.get("dbm") is not None:
            q.append(f"{st['dbm']:.0f}dBm")
        centre(c, 36, " ".join(q), "small")
    else:
        centre(c, 14, "NO SIGNAL", "big")
        if st.get("dbm") is not None:
            centre(c, 36, f"Level {st['dbm']:.0f}dBm", "small")
    if locked and st.get("streaming"):
        bar(c, "STREAMING")
    elif st.get("linked") is None:
        centre(c, 51, "LOCKED" if locked else "SEARCHING", "bold")
    elif not st["linked"]:
        centre(c, 51, "CALLING THE HUB" if st.get("hub") else "NO LINK", "bold")
    elif locked:
        centre(c, 51, "NO VIDEO SENT", "bold")
    else:
        centre(c, 51, "HUB OK" if st.get("hub") else "LINK OK", "bold")
    return c


def read_status(path=STATUS_FILE):
    """What the receiver last said, or None if it has stopped saying it."""
    try:
        if not -5 < time.time() - os.path.getmtime(path) < STALE_SECS:
            return None
        with open(path) as f:
            st = json.load(f)
        return st if isinstance(st, dict) else None
    except (OSError, ValueError):
        return None


def picture(st, setup=None):
    """setup is what lynx_setup.py knows, for before it is on a hub."""
    s = setup or {}
    if s.get("ap"):
        return message("SET-UP: JOIN WI-FI", "", (plain(s["ap"]), "then open", "http://4.3.2.1"))
    if s.get("joining"):
        if s.get("refused"):
            return message(plain(s.get("name")), "REFUSED", ("by the hub. Asks", "again each hour."))
        if s.get("code"):
            return message(plain(s.get("name")), plain(s["code"]), (), "WAITING: APPROVE")
        return message(plain(s.get("name")), "", ("Looking for the", "hub..."))
    if st is None:
        return message("LYNX REMOTE RX", "STARTING")
    return receiving(st)


# ---------------------------------------------------------------- the display
class Display:
    """One OLED. Raises OSError when it isn't there."""

    def __init__(self, bus=BUS, kind="", flip=False):
        self.f = None
        self.shown = [None] * (H // 8)
        for addr in ADDRESSES:
            f = open(bus, "r+b", buffering=0)
            try:
                fcntl.ioctl(f, I2C_SLAVE, addr)
                f.write(bytes((0x00, 0xE3)))            # "do nothing": is anyone there?
                self.f, self.addr = f, addr
                break
            except OSError:
                f.close()
        if not self.f:
            raise OSError("no display")
        self.kind = kind or self.which()
        self.first_col = 2 if self.kind == "sh1106" else 0
        self.start(flip)

    def which(self):
        """The low half of the status byte: 8 (or 0) from an SH1106, 3 or 6
        and the like from an SSD1306."""
        try:
            self.f.write(b"\x00")
            low = self.f.read(1)[0] & 0x0F
        except (OSError, IndexError):
            return "ssd1306"
        return "sh1106" if low in (0x00, 0x08) else "ssd1306"

    def commands(self, *cmd):
        self.f.write(bytes((0x00, *cmd)))

    def start(self, flip):
        power = (0xAD, 0x8B) if self.kind == "sh1106" else (0x8D, 0x14, 0x20, 0x02)
        way = (0xA0, 0xC0) if flip else (0xA1, 0xC8)
        self.commands(0xAE, 0xD5, 0x80, 0xA8, 0x3F, 0xD3, 0x00, 0x40, *power, *way,
                      0xDA, 0x12, 0x81, 0x60, 0xD9, 0x22, 0xDB, 0x40, 0xA4, 0xA6)
        self.show([bytes(W)] * (H // 8))                # blank first: it starts up full of rubbish
        self.commands(0xAF)

    def show(self, pages):
        for n, page in enumerate(pages):
            if page == self.shown[n]:
                continue
            self.commands(0xB0 | n, self.first_col & 0x0F, 0x10 | self.first_col >> 4)
            self.f.write(b"\x40" + page)
            self.shown[n] = page
        # Asked every time, changed or not: a display unplugged and put
        # back is blank, and this is what notices.
        self.commands(0xE3)

    def close(self, off=False):
        try:
            if off:
                self.commands(0xAE)
        except OSError:
            pass
        self.f.close()


def turn_i2c_on():
    """Without a reboot or a line in config.txt, neither of which an Update
    could do. Needs root, and is done again at each start."""
    if os.path.exists(BUS):
        return
    for cmd in (["dtparam", "i2c_arm=on"], ["modprobe", "i2c-dev"]):
        try:
            subprocess.run(cmd, capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    for _ in range(20):
        if os.path.exists(BUS):
            return
        time.sleep(0.1)


def wanted(conf):
    """OLED= in the conf -> (kind, flip), or None for off."""
    words = str(conf or "").lower().split()
    if "off" in words:
        return None
    return next((w for w in words if w in ("ssd1306", "sh1106")), ""), "flip" in words


class Panel(threading.Thread):
    """Keeps the display right for as long as the program runs."""

    def __init__(self, setup=lambda: None, conf=lambda: "", log=print):
        super().__init__(daemon=True, name="oled")
        self.setup, self.conf, self.log = setup, conf, log

    def run(self):
        d = None
        said = False
        while True:
            try:
                want = wanted(self.conf())
                if want is None:
                    if d:
                        d.close(off=True)
                        d = None
                    time.sleep(LOOK_SECS)
                    continue
                if d is None:
                    turn_i2c_on()
                    d = Display(kind=want[0], flip=want[1])
                    self.log(f"display: {d.kind} at 0x{d.addr:02x}")
                    said = False
                d.show(picture(read_status(), self.setup()).shifted(int(time.time() // 60) % 3))
                time.sleep(1)
            except Exception as e:              # the display is never worth stopping for
                if d:
                    self.log(f"display: lost ({e})")
                    d.close()
                    d = None
                elif not isinstance(e, OSError) and not said:
                    self.log(f"display: {type(e).__name__}: {e}")
                    said = True
                time.sleep(LOOK_SECS)


def main():
    ap = argparse.ArgumentParser(description="The Remote Rx's small display. lynx-slave-display runs it; "
                                             "by hand it needs sudo.")
    ap.add_argument("--test", action="store_true", help="find the display, show a made-up signal for 20 s, and say what was found")
    ap.add_argument("--kind", default="", choices=("", "ssd1306", "sh1106"), help="if it guesses the chip wrong")
    ap.add_argument("--flip", action="store_true", help="upside down")
    a = ap.parse_args()
    if a.test:
        turn_i2c_on()
        try:
            d = Display(kind=a.kind, flip=a.flip)
        except OSError as e:
            print(f"No display found on {BUS} ({e}). Check the four wires, and that this was run with sudo.")
            return 1
        print(f"Found a display at 0x{d.addr:02x}, taken as {d.kind}. There should be a thin frame all the way "
              "round, then a made-up signal.")
        c = Canvas()
        for x in range(W):
            c.dot(x, 0), c.dot(x, H - 1)
        for y in range(H):
            c.dot(0, y), c.dot(W - 1, y)
        centre(c, 12, "LYNX", "big")
        centre(c, 36, d.kind.upper(), "small")
        d.show(c.shifted(0))
        time.sleep(8)
        d.show(receiving({"freq": 437000, "sr": 333, "locked": True, "callsign": "TEST", "mer_db": 19.9,
                          "dbm": -47, "streaming": True, "linked": True, "hub": True}).shifted(0))
        time.sleep(12)
        d.close(off=True)
        return 0
    p = Panel(conf=lambda: " ".join((a.kind, "flip" if a.flip else "")))
    p.start()
    p.join()


if __name__ == "__main__":
    sys.exit(main())
