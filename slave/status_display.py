#!/usr/bin/env python3
"""The Remote Rx's small display and its green light, as a service of their own.

Run by lynx-slave-display.service as root, because the display needs I2C turned
on and the light is the kernel's. Separate from the receiver on purpose: it
only reads the status file the receiver writes (/dev/shm/lynx-slave-status.json),
so nothing that goes wrong here can reach the picture, and the receiver never
waits for it.

The green light, the only one a Zero 2 W has:

    double beat          calling the Lynx at the repeater, no link yet
    steady               linked, but no signal
    fast flash           locked, and the picture is going to the Lynx
    short flash / 2 s    the tuner isn't working
    the Pi's own flicker the Remote Rx program isn't running (the kernel's
                         disk-activity default, put back)

It can take two or three seconds to change after the status does.

The display is optional and found by itself: see oled.py. Standard library only.
"""

import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import oled                                                     # noqa: E402

CONF = "/etc/lynx-slave.conf"
LED_DIRS = ("/sys/class/leds/ACT", "/sys/class/leds/led0")
FLASH = {"streaming": (80, 80), "no tuner": (80, 1900)}         # ms on, ms off
REASSERT_SECS = 30


def conf_value(name, path=CONF):
    """NAME="value" from the conf, which the receiver's wrapper sources as
    shell. Only plain assignments, which is all that is ever in it."""
    try:
        with open(path) as f:
            for line in f:
                m = re.match(r"\s*" + re.escape(name) + r"=(.*)$", line)
                if m:
                    return m.group(1).split("#")[0].strip().strip("\"'")
    except OSError:
        pass
    return ""


def led(how):
    """Set the Pi's green light. "heartbeat", "default-on" and "mmc0" are the
    kernel's own triggers; "streaming" and "no tuner" are the timer one with
    their own on and off times. Writes nothing that is already right, because
    rewriting a blink makes it stutter."""
    trigger = "timer" if how in FLASH else how
    for d in LED_DIRS:
        try:
            with open(d + "/trigger", "r+") as f:
                if f"[{trigger}]" not in f.read():
                    f.seek(0)
                    f.write(trigger)
            for name, ms in zip(("delay_on", "delay_off"), FLASH.get(how, ())):
                with open(f"{d}/{name}", "r+") as f:
                    if f.read().strip() != str(ms):
                        f.seek(0)
                        f.write(str(ms))
            return
        except OSError:
            pass


def light_for(st):
    """st is the receiver's own status, None if it has stopped saying it."""
    if st is None:
        return "mmc0"
    if st.get("fault"):
        return "no tuner"
    if st.get("streaming"):
        return "streaming"
    if st.get("linked") is False:
        return "heartbeat"
    return "default-on"


def main():
    oled.Panel(conf=lambda: conf_value("OLED"), log=lambda m: print(f"[display] {m}", flush=True)).start()
    shown, at = None, 0.0
    try:
        while True:
            how = light_for(oled.read_status())
            if how != shown or time.time() - at > REASSERT_SECS:
                led(how)
                shown, at = how, time.time()
            time.sleep(1)
    finally:
        led("mmc0")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
