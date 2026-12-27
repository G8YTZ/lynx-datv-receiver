#!/usr/bin/env python3
"""The Remote Rx's green light (slave/status_display.py), on a pretend one that
does what the kernel's does: choosing "timer" sets both delays to 500."""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "slave"))
import status_display                                           # noqa: E402

state = {"trigger": "mmc0"}
writes = []


class File:
    def __init__(self, path, mode="r"):
        self.name = os.path.basename(path)
        if not path.startswith("/led/") or self.name not in state:
            raise OSError(2, path)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def seek(self, n):
        pass

    def read(self):
        v = state[self.name]
        return " ".join(f"[{t}]" if t == v else t for t in ("none", "mmc0", "timer", "heartbeat", "default-on")) + "\n" \
            if self.name == "trigger" else v + "\n"

    def write(self, v):
        writes.append((self.name, v))
        state[self.name] = v
        if self.name == "trigger":
            state.pop("delay_on", 0), state.pop("delay_off", 0)
            if v == "timer":
                state.update(delay_on="500", delay_off="500")


status_display.open = File
status_display.LED_DIRS = ("/none", "/led")
T = "timer"
for how, want in (("heartbeat", ("heartbeat", None, None)), ("default-on", ("default-on", None, None)),
                  ("streaming", (T, "80", "80")), ("no tuner", (T, "80", "1900")),
                  ("streaming", (T, "80", "80")), ("default-on", ("default-on", None, None)),
                  ("mmc0", ("mmc0", None, None))):
    status_display.led(how)
    assert (state["trigger"], state.get("delay_on"), state.get("delay_off")) == want, (how, state)
    writes.clear()
    status_display.led(how)
    assert not writes, f"{how}: written again, which would make it stutter"
status_display.LED_DIRS = ("/none",)
status_display.led("streaming")             # no light at all: no matter

f = status_display.light_for
assert f(None) == "mmc0"                                                    # the program isn't running
assert f({}) == f({"locked": True, "streaming": False}) == "default-on"     # linked, no signal
assert f({"linked": None}) == "default-on"                                  # plain UDP can't tell
assert f({"linked": False}) == f({"linked": False, "locked": True}) == "heartbeat"   # calling the Lynx
assert f({"streaming": True, "linked": True}) == "streaming"
assert f({"fault": "gone", "streaming": True}) == "no tuner"                # a fault beats everything

del status_display.open                   # the real one again
# conf: the OLED= line, quotes and comments
with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as t:
    t.write('NAME="Lenham"\nOLED="sh1106 flip"   # my 1.3 inch one\n#OLED=off\n')
assert status_display.conf_value("OLED", t.name) == "sh1106 flip"
assert status_display.conf_value("NOPE", t.name) == "" and status_display.conf_value("OLED", "/nonexistent") == ""
os.unlink(t.name)
print("OK")
