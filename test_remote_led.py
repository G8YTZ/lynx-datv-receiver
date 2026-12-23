#!/usr/bin/env python3
"""The Remote Rx's green light (slave/lynx_setup.py), on a pretend one that
does what the kernel's does: choosing "timer" sets both delays to 500."""
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "slave"))
import lynx_setup                                               # noqa: E402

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


lynx_setup.open = File
lynx_setup.LED_DIRS = ("/none", "/led")
T = "timer"
for how, want in (("set-up", (T, "500", "500")), ("heartbeat", ("heartbeat", None, None)), ("default-on", ("default-on", None, None)),
                  ("streaming", (T, "80", "80")), ("no tuner", (T, "80", "1900")), ("set-up", (T, "500", "500")),
                  ("streaming", (T, "80", "80")), ("default-on", ("default-on", None, None))):
    lynx_setup.led(how)
    assert (state["trigger"], state.get("delay_on"), state.get("delay_off")) == want, (how, state)
    writes.clear()
    lynx_setup.led(how)
    assert not writes, f"{how}: written again, which would make it stutter"
lynx_setup.LED_DIRS = ("/none",)
lynx_setup.led("streaming")                 # no light at all: no matter

h = lynx_setup.led_on_hub
assert h(None) == h({}) == h({"locked": True, "streaming": False}) == "default-on"
assert h({"streaming": True}) == "streaming" and h({"fault": "gone"}) == "no tuner"
print("OK")
