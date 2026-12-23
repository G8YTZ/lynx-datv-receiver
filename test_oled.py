#!/usr/bin/env python3
"""The Remote Rx's small display (slave/oled.py), against pretend chips that
take the bytes the way an SSD1306 and an SH1106 do. No hardware needed; what
it can't show is that a real display likes them too."""
import json
import os
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "slave"))
import oled                                                     # noqa: E402
import remote_common                                            # noqa: E402

PAIRS = {0x20, 0x81, 0x8D, 0xA8, 0xAD, 0xD3, 0xD5, 0xD9, 0xDA, 0xDB}     # commands with a second byte


class Chip:
    """What is on the glass after the bytes sent to it."""

    def __init__(self, kind, addr=0x3C):
        self.kind, self.addr, self.to = kind, addr, None
        self.cols = 132 if kind == "sh1106" else 128
        self.ram = [bytearray(b"\xa5" * self.cols) for _ in range(8)]
        self.page = self.col = 0
        self.on = self.gone = False

    def write(self, b):
        if self.to != self.addr or self.gone:
            raise OSError(121, "Remote I/O error")
        if b[0] == 0x40:
            for v in b[1:]:
                assert self.col < self.cols, "ran off the edge"
                self.ram[self.page][self.col] = v
                self.col += 1
            return
        it = iter(b[1:])
        for c in it:
            if c in PAIRS:
                next(it)
            elif 0xB0 <= c <= 0xB7:
                self.page = c & 7
            elif c < 0x10:
                self.col = self.col & 0xF0 | c
            elif c < 0x20:
                self.col = self.col & 0x0F | (c & 15) << 4
            elif c in (0xAE, 0xAF):
                self.on = c == 0xAF

    def read(self, n):
        return bytes([0x08 if self.kind == "sh1106" else 0x03])

    def close(self):
        pass

    def glass(self):
        a = 2 if self.kind == "sh1106" else 0
        return [bytes(p[a:a + 128]) for p in self.ram]


def with_chip(chip):
    oled.open = lambda *a, **k: chip
    oled.fcntl = types.SimpleNamespace(ioctl=lambda f, req, addr: setattr(f, "to", addr))


SIGNAL = {"freq": 437000, "sr": 333, "units": "kS/s", "hub": True, "linked": True, "locked": True,
          "callsign": "G8XZD", "frequency_khz": 437021, "mer_db": 19.9, "dbm": -47, "streaming": True}

for kind in ("ssd1306", "sh1106"):
    for addr in (0x3C, 0x3D):
        chip = Chip(kind, addr)
        with_chip(chip)
        d = oled.Display()
        assert (d.kind, d.addr, chip.on) == (kind, addr, True)
        assert chip.glass() == [bytes(128)] * 8, "blank before it is switched on"
        for st in (SIGNAL, dict(SIGNAL, locked=False, streaming=False)):
            for dx in range(3):
                want = oled.picture(st).shifted(dx)
                d.show(want)
                assert chip.glass() == want
        chip.gone = True
        try:
            d.show(want)
            raise SystemExit("an unplugged display wasn't noticed")
        except OSError:
            pass
print("ok  both chips, both addresses, and one unplugged")

with_chip(Chip("ssd1306", 0x50))            # something else on the bus
try:
    oled.Display()
    raise SystemExit("found a display that isn't there")
except OSError:
    print("ok  no display fitted")

assert oled.wanted("") == ("", False) and oled.wanted("off") is None and oled.wanted("SH1106 flip") == ("sh1106", True)

# Every screen draws, whatever is or isn't known, and a strange callsign too.
shots = {"streaming": oled.picture(SIGNAL)}
for name, ch in {"no_signal": dict(locked=False, streaming=False, dbm=-92), "no_hub": dict(linked=False, streaming=False),
                 "no_video": dict(streaming=False), "udp": dict(linked=None, streaming=False),
                 "knucker": dict(units="kHz", sr=2000, freq=1318000, frequency_khz=0, mer_db=None, snr_db=18.2, dbm=None),
                 "fault": dict(locked=False, streaming=False, fault="No tuner found on USB"),
                 "odd": dict(callsign="G8\u00e9\u2022 LONG NAME INDEED")}.items():
    shots[name] = oled.picture(dict(SIGNAL, **ch))
oled.picture({})
for name, s in {"setup": dict(ap="Lynx-Rx-AB12"), "code": dict(name="lynx-rx-ab12", joining=True, code="123 456"),
                "refused": dict(name="lynx-rx-ab12", joining=True, refused=True), "asking": dict(name="lynx-rx-ab12", joining=True),
                "starting": {}}.items():
    shots[name] = oled.picture(None, s)
assert len({b"".join(c.shifted(0)) for c in shots.values()}) == len(shots), "two screens look the same"
# Yellow above row 16, blue below: no letter may be part one, part the other.
for name, c in shots.items():
    rows = [any(c.pages[y >> 3][x] >> (y & 7) & 1 for x in range(128)) for y in range(64)]
    assert not (rows[15] and rows[16]) and not any(rows[13:16]), name
print("ok  every screen")

# From the receiver to the display through the file between them.
del oled.open                                   # the real one again
with tempfile.TemporaryDirectory() as t:
    p = os.path.join(t, "s.json")
    a = types.SimpleNamespace(freq=437000, sr=333, sr_units="kS/s", hub_name="rx-g8xzd")
    snap = {"locked": True, "callsign": "G8XZD", "frequency_khz": 437021, "mer_db": 19.9}
    say = lambda up, sent, snap=snap: (remote_common.write_local_status(snap, a, types.SimpleNamespace(connected=up), sent, -47, path=p),
                                       oled.read_status(p))[1]
    assert say(True, True)["streaming"] is True
    assert say(True, None)["streaming"] is True         # a Knucker: not counted
    assert say(True, False)["streaming"] is False       # locked, but nothing is leaving
    assert say(False, True)["streaming"] is False
    assert say(True, True, dict(snap, locked=False))["streaming"] is False
    os.utime(p, (time.time() - 60,) * 2)
    assert oled.read_status(p) is None                  # the receiver has stopped
    open(p, "w").write("{")
    assert oled.read_status(p) is None
    remote_common.write_local_status(snap, a, path="/nowhere/at/all")
print("ok  what 'streaming' means, and a receiver that has stopped")

if len(sys.argv) > 1:                                   # pictures to look at
    from PIL import Image
    im = Image.new("RGB", (3 * 420, -(-len(shots) // 3) * 225), "#444")
    for i, (name, c) in enumerate(shots.items()):
        o = Image.new("1", (128, 64))
        o.putdata([c.pages[y >> 3][x] >> (y & 7) & 1 for y in range(64) for x in range(128)])
        im.paste(o.resize((384, 192), 0).convert("RGB"), (i % 3 * 420 + 18, i // 3 * 225 + 16))
    im.save(sys.argv[1])
