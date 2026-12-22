#!/usr/bin/env python3
"""A tuner driver built for another processor mends itself, and the hub is
told why there is no tuner (22 Dec 2026: the first ready-made card).

Run:  python3 test_longmynd_rebuild.py

A stand-in Longmynd dies of an illegal instruction, as that card's did; its
source, compiled here, stays up. Needs make and a C compiler.
"""

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "slave"))
import longmynd_source as lm                                    # noqa: E402


class RebuildTest(unittest.TestCase):
    def setUp(self):
        self.d = os.path.join(tempfile.mkdtemp(), "longmynd")
        os.mkdir(self.d)
        os.mkfifo(os.path.join(self.d, lm.FIFO_NAME))
        self.write("longmynd", "#!/bin/sh\nkill -ILL $$\n")
        os.chmod(os.path.join(self.d, "longmynd"), 0o755)
        self.write("Makefile", "longmynd: x.c x.h\n\tcc -o longmynd x.c\n")
        self.write("x.h", "")
        self.write("x.c", '#include "x.h"\n#include <unistd.h>\nint main(void){sleep(60);return 0;}\n')

    def write(self, name, text):
        with open(os.path.join(self.d, name), "w") as f:
            f.write(text)

    def start(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(1)
        self.addCleanup(rx.close)
        p = subprocess.Popen(
            [sys.executable, "-u", os.path.join(ROOT, "slave", "longmynd_source.py"), "127.0.0.1",
             "--freq", "437000", "--sr", "333", "--name", "Test", "--interval", "0.2",
             "--status-port", str(rx.getsockname()[1]), "--longmynd-dir", self.d,
             "--settings-file", os.path.join(self.d, "none.json")],
            # Forced: nothing is on USB here, which would read as unplugged.
            env=dict(os.environ, LYNX_TUNER_CHOSEN="1", LYNX_TUNER_FORCED="1"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.terminate(), p.wait(10)))
        return rx

    def faults(self, rx, until, secs):
        said, end = [], time.time() + secs
        while time.time() < end:
            f = [x[4:] for x in rx.recv(4096).decode().splitlines() if x.startswith("FLT ")]
            said.append(urllib.parse.unquote(f[0]) if f else "")
            if until(said):
                return said
        self.fail(f"heard only {sorted(set(said))}")

    def test_mends_itself_and_says_so(self):
        said = self.faults(self.start(), lambda s: any(s) and not s[-1], 40)
        self.assertTrue(any("different processor" in s for s in said))
        self.assertFalse(os.path.exists(self.d + ".build"))

    def test_a_failed_rebuild_keeps_what_there_was(self):
        self.write("x.c", "not C")
        self.faults(self.start(), lambda s: "failed" in s[-1], 20)
        with open(os.path.join(self.d, "longmynd")) as f:
            self.assertIn("kill -ILL", f.read())

    def test_words_for_each_fault(self):
        self.assertIn("DC supply", lm.why_stopped(42, "ERROR: failed to init a device - is the NIM powered on?"))
        self.assertIn("no tuner", lm.why_stopped(102, "ERROR: Unable to open device with VID and PID"))
        self.assertIn("code -11", lm.why_stopped(-signal.SIGSEGV, ""))


if __name__ == "__main__":
    unittest.main()
