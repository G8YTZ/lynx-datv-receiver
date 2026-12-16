"""A Remote Rx with a list of receivers (16 Dec 2026).

Run: python3 test_remote_destinations.py
"""
import ast
import hashlib
import hmac
import json
import os
import re
import socket
import sys
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "slave"))

import destinations  # noqa: E402
import remote_common  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def ips(table):
    return lambda host: table.get(host, set())


class ChoosingTest(unittest.TestCase):
    def make(self, hosts=("rx1", "rx2", "rx3")):
        c = Clock()
        d = destinations.Destinations(list(hosts), clock=c,
                                      resolve=ips({"rx1": {"10.0.0.1"}, "rx2": {"10.0.0.2"},
                                                   "rx3": {"10.0.0.3"}}))
        return d, c

    def run_for(self, d, c, seconds, answering):
        for _ in range(int(seconds / 2)):
            c.t += 2
            for ip in answering:
                d.note_reply(ip)
            d.tick()

    def test_nobody_answering_stays_first(self):
        # Older receivers never answer: exactly the old behaviour.
        d, c = self.make()
        self.run_for(d, c, 120, [])
        self.assertEqual(d.host, "rx1")
        self.assertEqual(d.switches, 0)

    def test_first_down_from_the_start(self):
        d, c = self.make()
        self.run_for(d, c, 8, ["10.0.0.2"])
        self.assertEqual(d.host, "rx1", "not before DOWN_AFTER_S")
        self.run_for(d, c, 6, ["10.0.0.2"])
        self.assertEqual(d.host, "rx2")

    def test_goes_down_the_list_and_back_up(self):
        d, c = self.make()
        self.run_for(d, c, 20, ["10.0.0.1", "10.0.0.2", "10.0.0.3"])
        self.assertEqual(d.host, "rx1")
        self.run_for(d, c, 14, ["10.0.0.2", "10.0.0.3"])    # rx1 goes
        self.assertEqual(d.host, "rx2")
        self.run_for(d, c, 14, ["10.0.0.3"])                # rx2 goes too
        self.assertEqual(d.host, "rx3")
        self.run_for(d, c, 20, ["10.0.0.1", "10.0.0.3"])    # rx1 back, not yet 30 s
        self.assertEqual(d.host, "rx3")
        self.run_for(d, c, 14, ["10.0.0.1", "10.0.0.3"])
        self.assertEqual(d.host, "rx1", "back to the best after 30 s answering")

    def test_a_flicker_does_not_move_it(self):
        d, c = self.make()
        self.run_for(d, c, 20, ["10.0.0.1", "10.0.0.2"])
        self.run_for(d, c, 6, ["10.0.0.2"])        # rx1 quiet for 6 s
        self.run_for(d, c, 20, ["10.0.0.1", "10.0.0.2"])
        self.assertEqual(d.host, "rx1")
        self.assertEqual(d.switches, 0)

    def test_all_gone_stays_put(self):
        d, c = self.make()
        self.run_for(d, c, 14, ["10.0.0.2"])
        self.assertEqual(d.host, "rx2")
        self.run_for(d, c, 60, [])
        self.assertEqual(d.host, "rx2", "nowhere better to go: no move")

    def test_settings_only_from_the_active_receiver(self):
        d, c = self.make()
        self.assertTrue(d.is_active_addr("10.0.0.1"))
        self.assertFalse(d.is_active_addr("10.0.0.2"))
        one = destinations.Destinations(["rx1"], clock=c, resolve=ips({}))
        self.assertTrue(one.is_active_addr("192.0.2.9"), "one receiver: as before")

    def test_switch_tells_the_srt_sender(self):
        d, c = self.make()
        moved = []
        d.on_switch.append(moved.append)
        d.on_switch.append(lambda h: 1 / 0)     # a broken hook must not matter
        self.run_for(d, c, 14, ["10.0.0.2"])
        self.assertEqual(moved, ["rx2"])

    def test_dst_lines(self):
        d, c = self.make(("rx1", "rx2"))
        self.assertEqual(d.heartbeat_targets(),
                         [("rx1", "DST active 1/2 rx1"), ("rx2", "DST standby 2/2 rx1")])


class ListTest(unittest.TestCase):
    def test_clean(self):
        self.assertIsNone(destinations.clean_hosts(None))
        self.assertEqual(destinations.clean_hosts("a.example, 10.0.0.2  a.example;b"),
                         ["a.example", "10.0.0.2", "b"])
        self.assertEqual(destinations.clean_hosts(["x", "bad host!", "y", "z", "w"]),
                         ["x", "y", "z"])

    def test_conf_always_on_the_end(self):
        self.assertEqual(destinations.merge(["new"], ["installed"]), ["new", "installed"])
        self.assertEqual(destinations.merge([], ["installed"]), ["installed"])
        self.assertEqual(destinations.merge(None, ["a", "b"]), ["a", "b"])
        self.assertEqual(destinations.merge(["b", "a"], ["a"]), ["b", "a"])


class SettingsTest(unittest.TestCase):
    KEY = "k3y"

    def packet(self, body):
        head = remote_common.SETTINGS_MAGIC + "\n" + json.dumps(body)
        sig = hmac.new(self.KEY.encode(), head.encode(), hashlib.sha256).hexdigest()
        return (head + "\n" + sig + "\n").encode()

    def test_old_receiver_leaves_the_list_alone(self):
        st = remote_common.parse_settings_packet(
            self.packet({"v": 5, "freq_khz": 437000, "sr": 333}), self.KEY)
        self.assertIsNone(st["hosts"])

    def test_new_receiver_sends_a_list(self):
        st = remote_common.parse_settings_packet(
            self.packet({"v": 5, "freq_khz": 437000, "sr": 333,
                         "hosts": ["gb3oo.example", "10.0.0.2", "no good", "x", "y"]}), self.KEY)
        self.assertEqual(st["hosts"], ["gb3oo.example", "10.0.0.2", "x"])

    def test_ack_is_ignored_by_both_old_parsers(self):
        import updater
        self.assertIsNone(remote_common.parse_settings_packet(b"LYNXACK1\n", self.KEY))
        self.assertIsNone(updater.parse_command_packet(b"LYNXACK1\n", self.KEY))


def prepared(argv):
    import argparse
    ap = remote_common.add_common_args(argparse.ArgumentParser(), "")
    ap.add_argument("--transport", default="srt")
    args = ap.parse_args(argv)
    args.settings_file = os.path.join(HERE, ".test-settings-none.json")
    import updater
    orig = updater.startup_check
    updater.startup_check = lambda *a: (False, "")
    try:
        remote_common.prepare(args, "kS/s", "minitiouner")
    finally:
        updater.startup_check = orig
    return args


class PrepareTest(unittest.TestCase):
    def test_single_receiver_unchanged(self):
        args = prepared(["10.0.0.1", "--freq", "437000", "--sr", "333"])
        self.assertEqual(args.host, "10.0.0.1")
        self.assertFalse(args.dest.several())

    def test_conf_list(self):
        args = prepared(["10.0.0.1", "--freq", "437000", "--sr", "333",
                         "--hosts", "10.0.0.2 10.0.0.3"])
        self.assertEqual(args.dest.hosts, ["10.0.0.1", "10.0.0.2", "10.0.0.3"])

    def test_udp_video_keeps_one(self):
        args = prepared(["10.0.0.1", "--freq", "437000", "--sr", "333",
                         "--hosts", "10.0.0.2", "--transport", "udp"])
        self.assertFalse(args.dest.several())

    def test_local_keeps_one(self):
        args = prepared(["127.0.0.1", "--freq", "437000", "--sr", "333",
                         "--hosts", "10.0.0.2", "--local"])
        self.assertFalse(args.dest.several())


class OverTheWireTest(unittest.TestCase):
    """The heartbeat really goes to both, each with its DST line, and the
    pictures move when the first receiver stops answering."""

    def test_heartbeat_and_switch(self):
        rx = []
        for _ in range(2):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            s.settimeout(0.2)
            rx.append(s)
        port1, port2 = rx[0].getsockname()[1], rx[1].getsockname()[1]
        # Two receivers on one machine need two ports, so the "hosts"
        # are two names that resolve to 127.0.0.1 and the sender is
        # pointed at each in turn by a small shim around sendto.
        args = types.SimpleNamespace(
            host="rxa", key="", interval=0.1, status_port=0, quality_port=0,
            name="Test", locator="JO01", settings_version=0,
            version_commit="-", version_branch="-", tuner_kind="minitiouner",
            freq=437000)
        clock = Clock()
        d = destinations.Destinations(["rxa", "rxb"], clock=clock,
                                      resolve=ips({"rxa": {"10.9.9.1"}, "rxb": {"10.9.9.2"}}))
        args.dest = d
        where = {"rxa": port1, "rxb": port2}

        class Tuner:
            def snapshot(self):
                return {"frequency_khz": 437000, "locked": True, "callsign": "G8YTZ"}

        sender = remote_common.StatusSender(args, Tuner(), lambda snap: "Q 1")
        real = sender.sock

        class Shim:
            def sendto(self, data, addr):
                return real.sendto(data, ("127.0.0.1", where[addr[0]]))

            def recvfrom(self, n):
                return real.recvfrom(n)

        sender.sock = Shim()
        sender.start()

        def heard(s):
            got = []
            end = time.time() + 1.0
            while time.time() < end:
                try:
                    got.append(s.recvfrom(4096)[0].decode())
                except socket.timeout:
                    pass
            return got

        a, b = heard(rx[0]), heard(rx[1])
        self.assertTrue(any("DST active 1/2 rxa" in m for m in a), a[:2])
        self.assertTrue(any("DST standby 2/2 rxa" in m for m in b), b[:2])
        self.assertTrue(any(m.startswith("Q 1") for m in a), "quality to the active one")
        self.assertFalse(any(m.startswith("Q 1") for m in b), "not to the standby")

        # rxb answers, rxa does not: after DOWN_AFTER_S the pictures move.
        for _ in range(8):
            clock.t += 2
            d.note_reply("10.9.9.2")
            time.sleep(0.15)
        b = heard(rx[1])
        self.assertEqual(d.host, "rxb")
        self.assertTrue(any("DST active 2/2 rxb" in m for m in b), b[:2])
        sender.running = False
        for s in rx:
            s.close()


class ReceiverSideTest(unittest.TestCase):
    """lynx_app.remote_hosts_list, lifted out without starting Lynx."""

    def setUp(self):
        src = open(os.path.join(HERE, "lynx_app.py")).read()
        tree = ast.parse(src)
        g = {"re": re}
        for n in tree.body:
            if isinstance(n, ast.Assign) and any(getattr(t, "id", "") in
                                                 ("REMOTE_HOST_RE", "REMOTE_MAX_HOSTS")
                                                 for t in n.targets):
                exec(ast.get_source_segment(src, n), g)
            if isinstance(n, ast.FunctionDef) and n.name == "remote_hosts_list":
                exec(ast.get_source_segment(src, n), g)
        self.f = g["remote_hosts_list"]

    def test_lists(self):
        self.assertIsNone(self.f(None))
        self.assertIsNone(self.f("  "))
        self.assertEqual(self.f("gb3oo.example.net, 192.168.70.71"),
                         ["gb3oo.example.net", "192.168.70.71"])
        with self.assertRaises(ValueError):
            self.f("a b c d")
        with self.assertRaises(ValueError):
            self.f("http://bad")


if __name__ == "__main__":
    unittest.main(verbosity=1)
