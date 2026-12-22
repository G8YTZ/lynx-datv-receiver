#!/usr/bin/env python3
"""Update on a card where root's own services run from the same checkout.

Run:  python3 test_update_on_a_card.py

22 Dec 2026: on the first plug-and-play cards, lynx_setup.py (root) made
slave/__pycache__ before the receiver (user pi) ever ran, and every Update
was refused: "agc_table.py does not compile: Permission denied".
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "slave"))
import updater                                                  # noqa: E402


class CardTest(unittest.TestCase):
    def setUp(self):
        self.slave = os.path.join(tempfile.mkdtemp(), "slave")
        shutil.copytree(os.path.join(ROOT, "slave"), self.slave,
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.cache = os.path.join(self.slave, "__pycache__")

    def test_the_gates_write_nothing_they_need(self):
        # A file where the directory would go: nobody can write in it, root
        # included, so this holds whoever runs the test.
        open(self.cache, "w").close()
        self.assertTrue(*updater.smoke_test(self.slave))

    def test_a_broken_file_is_still_refused(self):
        with open(os.path.join(self.slave, "agc_table.py"), "a") as f:
            f.write("\ndef broken(:\n")
        ok, why = updater.smoke_test(self.slave)
        self.assertFalse(ok)
        self.assertIn("agc_table.py does not compile", why)

    def test_an_update_is_on_the_card_before_it_goes_on(self):
        repo = os.path.join(tempfile.mkdtemp(), "r")
        g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", repo, *a],
                                      check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", repo], check=True)
        g("commit", "-q", "--allow-empty", "-m", "a")
        real, calls = os.sync, []
        updater.os.sync = lambda: calls.append(1)
        try:
            self.assertTrue(updater.git(repo, "rev-parse", "HEAD")[0])
            self.assertEqual(len(calls), 0)
            self.assertTrue(updater.git(repo, "fetch", repo, "HEAD")[0])
            self.assertTrue(updater.git(repo, "checkout", "--force", "-B", "b", "FETCH_HEAD")[0])
            self.assertEqual(len(calls), 2)
        finally:
            os.sync = real

    def test_roots_programs_leave_nothing_in_the_checkout(self):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
        for name in ("lynx_setup.py", "lynx_wifi.py", "join_hub.py"):
            subprocess.run([sys.executable, os.path.join(self.slave, name), "--help"],
                           capture_output=True, env=env, timeout=60)
            self.assertFalse(os.path.exists(self.cache), name)


if __name__ == "__main__":
    unittest.main()
