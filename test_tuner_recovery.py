#!/usr/bin/env python3
"""A tuner unplugged, swapped, late or stuck: the receiver sorts itself out.

Run:  python3 test_tuner_recovery.py

Justin, 22 Dec 2026: "we can never be sure if the Tuner and Pi come up at
the same time." The real source modules run here against a pretend USB bus
and pretend tuner programs, with the waits shortened.
"""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))
SLAVE = os.path.join(ROOT, "slave")
sys.path.insert(0, SLAVE)
import srt_link                                                 # noqa: E402
import tuner_watch                                              # noqa: E402

START = """
import sys, runpy
sys.path.insert(0, {slave!r})
import detect_tuner, tuner_watch, srt_link
detect_tuner.SYSFS_DEVICES = {usb!r}
tuner_watch.CHECK_SECS, tuner_watch.GONE_SECS, tuner_watch.SILENT_SECS = 0.2, 0.6, 3.0
tuner_watch.NO_PICTURE_SECS = (1.5,)
tuner_watch.usb_reset = lambda node: print("RESET", node, flush=True)
module = sys.argv.pop(1)
sys.argv[0] = module
import importlib
m = importlib.import_module(module)
m.RESTART_DELAY_SECS = 0.3
sys.exit(m.main())
"""

# Speaks as Longmynd does. Sends a picture only while the file "picture" is
# there, says it is locked while "locked" is, and says nothing under "mute".
LONGMYND = """#!{py}
import os, socket, sys, time
print("Flow: start", flush=True)
port = int(sys.argv[sys.argv.index("-i") + 2])
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
open("starts", "a").write("x")
f = open("longmynd_main_status", "w")
while True:
    if not os.path.exists("mute"):
        f.write("$1,%d\\n$12,150\\n" % (4 if os.path.exists("locked") else 1)); f.flush()
    if os.path.exists("picture"):
        s.sendto((b"\\x47" + bytes(187)) * 7, ("127.0.0.1", port))
    time.sleep(0.1)
"""

KNUCKER = """#!{py}
import os, socket, sys, time
os.chdir(os.path.dirname(os.path.abspath(__file__)))
port = int(sys.argv[sys.argv.index("-p") + 1])
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
open("starts", "a").write("x")
while True:
    if not os.path.exists("mute"):
        print("locked" if os.path.exists("locked") else "Unlocked", flush=True)
    if os.path.exists("picture"):
        s.sendto((b"\\x47" + bytes(187)) * 7, ("127.0.0.1", port))
    time.sleep(0.1)
"""


class Recovery(unittest.TestCase):
    module, kind, program = "longmynd_source", "minitiouner", LONGMYND
    product, other = "USB <-> NIM tuner", ("picotuner", "BATC PicoTuner")

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="lynx-recovery-")
        self.d = os.path.join(self.root, "tuner")
        os.makedirs(self.d)
        os.makedirs(os.path.join(self.root, "usb"))
        self.binary = os.path.join(self.d, "longmynd")
        with open(self.binary, "w") as f:
            f.write(self.program.replace("{py}", sys.executable))
        os.chmod(self.binary, 0o755)
        self.said = []

    def tearDown(self):
        if self.p.poll() is None:
            self.p.terminate()
            self.p.wait(10)
        self.p.stdout.close()
        self.rx.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def plug(self, product, name="1-1"):
        d = os.path.join(self.root, "usb", name)
        os.makedirs(d)
        for k, v in (("product", product), ("busnum", "1"), ("devnum", "4")):
            with open(os.path.join(d, k), "w") as f:
                f.write(v + "\n")

    def unplug(self, name="1-1"):
        shutil.rmtree(os.path.join(self.root, "usb", name))

    def flag(self, name, on=True):
        p = os.path.join(self.d, name)
        if on:
            open(p, "w").close()
        elif os.path.exists(p):
            os.remove(p)

    def starts(self):
        try:
            return os.path.getsize(os.path.join(self.d, "starts"))
        except OSError:
            return 0

    def start(self, **env):
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind(("127.0.0.1", 0))
        code = START.format(slave=SLAVE, usb=os.path.join(self.root, "usb", "*/"))
        where = ["--binary", self.binary] if self.module == "knucker_source" else ["--longmynd-dir", self.d]
        if self.module == "longmynd_source":
            where += ["--tuner-kind", self.kind]
        self.p = subprocess.Popen(
            [sys.executable, "-u", "-c", code, self.module, "127.0.0.1", "--freq", "437000", "--sr", "333",
             "--transport", "srt", "--hub-name", "rx-test", "--interval", "0.2",
             "--hub-control-port", str(self.rx.getsockname()[1]),
             "--settings-file", os.path.join(self.root, "none.json"), *where],
            env=dict(os.environ, LYNX_TUNER_CHOSEN="1", **env),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        threading.Thread(target=lambda: [self.said.append(x) for x in self.p.stdout], daemon=True).start()

    def until(self, f, secs, what):
        end = time.time() + secs
        while time.time() < end:
            if f():
                return
            time.sleep(0.05)
        self.fail(f"{what}. It said:\n" + "".join(self.said[-30:]))

    def steady(self, secs=4):
        n = self.starts()
        time.sleep(secs)
        self.assertEqual(self.starts(), n, "restarted a tuner that was working:\n" + "".join(self.said[-20:]))
        self.assertIsNone(self.p.poll())

    # ----
    def test_a_working_tuner_is_left_alone(self):
        self.plug(self.product)
        self.flag("locked")
        self.flag("picture")
        self.start()
        self.until(lambda: self.starts() == 1, 10, "never started")
        self.steady()
        self.plug(self.other[1], "1-2")             # another beside it changes nothing
        self.steady(2)
        self.flag("locked", False)                  # the band goes quiet: nor does that
        self.flag("picture", False)
        self.steady()

    def test_swapped_for_another_kind_ends_for_the_wrapper(self):
        self.plug(self.product)
        self.start()
        self.until(lambda: self.starts() == 1, 10, "never started")
        self.unplug()
        time.sleep(0.4)
        self.plug(self.other[1])
        self.until(lambda: self.p.poll() is not None, 15, "still running for the old tuner")
        self.assertIn(f"there is a {self.other[0]}", "".join(self.said))

    def test_unplugged_and_plugged_in_again(self):
        self.plug(self.product)
        self.start()
        self.until(lambda: self.starts() == 1, 10, "never started")
        self.unplug()
        self.until(lambda: "unplugged" in "".join(self.said), 10, "didn't notice")
        self.plug(self.product)
        n = self.starts()
        self.until(lambda: self.starts() > n, 10, "didn't come back")
        time.sleep(1)
        self.steady(2)

    def test_locked_without_a_picture(self):
        self.plug(self.product)
        self.flag("locked")
        self.start()
        self.until(lambda: self.starts() >= 2, 15, "left it stuck")
        self.flag("picture")
        self.until(lambda: any("RESET /dev/bus/usb/001/004" in x for x in self.said), 10, "no USB reset")
        time.sleep(3)
        self.steady(3)

    def test_a_driver_that_goes_silent(self):
        self.plug(self.product)
        self.start()
        self.until(lambda: self.starts() == 1, 10, "never started")
        self.flag("mute")
        self.until(lambda: self.starts() >= 2, 15, "left it hanging")

    def test_a_tuner_chosen_in_the_conf_stays_chosen(self):
        self.plug(self.other[1])
        self.start(LYNX_TUNER_FORCED="1")
        self.until(lambda: self.starts() == 1, 10, "never started")
        self.steady(2)

    def test_the_hub_is_told_the_signal_has_gone(self):
        self.plug(self.product)
        self.start()
        self.rx.settimeout(5)
        end = time.time() + 10
        while time.time() < end:
            head, _, body = self.rx.recv(4096).decode().partition("\n")
            if head.startswith("LXH1 quality"):
                return
        self.fail("no quality packet without a signal")


class PicoRecovery(Recovery):
    kind, product = "picotuner", "BATC PicoTuner"
    other = ("knucker", "CombiTuner-Express")


class KnuckerRecovery(Recovery):
    module, kind, program = "knucker_source", "knucker", KNUCKER
    product, other = "CombiTuner-Express", ("minitiouner", "USB <-> NIM tuner")


class SrtStuck(unittest.TestCase):
    def test_bytes_waiting(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(s.close)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        self.assertEqual(srt_link.udp_waiting(port), 0)
        for _ in range(60):
            s.sendto(bytes(1316), ("127.0.0.1", port))
        self.assertGreater(srt_link.udp_waiting(port), 50000)


if __name__ == "__main__":
    unittest.main()
