#!/usr/bin/env python3
"""slave/os_updates.py, with systemd and apt pretended.

Run:  python3 test_os_updates.py
"""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "slave"))
import os_updates as ou                                         # noqa: E402


class OsUpdatesTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.ran, self.fail = [], ""
        for name, v in (("DONE", self.d + "/done"), ("TRIED", self.d + "/tried"), ("log", lambda m: None),
                        ("FILES", {self.d + p: t for p, t in ou.FILES.items()})):
            m = mock.patch.object(ou, name, v)
            m.start()
            self.addCleanup(m.stop)

        def run(cmd, **k):
            self.ran.append(cmd)
            return mock.Mock(returncode=int(bool(self.fail) and self.fail in cmd), stdout="", stderr="")
        m = mock.patch.object(ou.subprocess, "run", run)
        m.start()
        self.addCleanup(m.stop)

    def test_starts_once_then_waits(self):
        self.assertTrue(ou.check())
        self.assertEqual(self.ran[0][0], "systemd-run")
        self.assertFalse(ou.check())
        os.utime(ou.TRIED, (time.time() - ou.RETRY_SECS - 1,) * 2)
        self.assertTrue(ou.check())

    def test_a_clock_set_back_doesnt_stop_it(self):
        ou.write(ou.TRIED, "1")
        os.utime(ou.TRIED, (time.time() + 9e6,) * 2)
        self.assertTrue(ou.check())

    def test_done_is_done_until_a_new_version(self):
        self.assertEqual(ou.install(), 0)
        self.assertFalse(ou.check())
        with mock.patch.object(ou, "VERSION", "2"):
            self.assertTrue(ou.check())

    def test_no_network_is_tried_again(self):
        self.fail = "update"
        self.assertEqual(ou.install(), 1)
        self.assertEqual(ou.read(ou.DONE), "")
        self.assertFalse(any("unattended-upgrades" in c for c in self.ran))

    def test_restarts_only_for_a_replaced_library(self):
        with open(self.d + "/procs", "w") as f:
            f.write(f"{os.getpid()}\n")
        ou.restart_if_stale(self.d + "/procs")
        self.assertEqual(self.ran, [])
        os.mkdir(self.d + "/7")
        with open(self.d + "/7/maps", "w") as f:
            f.write("7f00-7f01 r-xp 0 00:00 1 /usr/lib/libsrt-gnutls.so.1.5.4 (deleted)\n")
        self.assertTrue(ou.stale(7, self.d))
        with mock.patch.object(ou, "stale", lambda pid: True):
            ou.restart_if_stale(self.d + "/procs")
        self.assertEqual(self.ran, [["systemctl", "restart", "lynx-slave"]])


if __name__ == "__main__":
    unittest.main()
