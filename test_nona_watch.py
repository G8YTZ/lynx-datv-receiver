#!/usr/bin/env python3
"""Tests for Nona-Watch: reading the hub's list, what a subscription may
show, and how the picker treats one station heard by several receivers.

Run:  python3 test_nona_watch.py

The picker is the real one, lifted out of lynx_app.py by AST: importing the
module would start the whole receiver.
"""

import ast
import json
import os
import time
import unittest

import lynx_hub_list as H

HERE = os.path.dirname(os.path.abspath(__file__))


def picker():
    with open(os.path.join(HERE, "lynx_app.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TriWatchArbitrator")
    ns = {"time": Clock}
    exec(compile(ast.Module([node], []), "lynx_app.py", "exec"), ns)
    shown = []
    a = ns["TriWatchArbitrator"](lambda i, s: shown.append(i), lambda: shown.append(None))
    return a, shown


class Clock:
    now = 0.0
    monotonic = time = staticmethod(lambda: Clock.now)


def rx(name="rx-a", live=True, rx_="437.021 G8YTZ", **k):
    return json.dumps({"name": name, "town": "Petts%20Wood", "locator": "JO01AJ", "live": live, "rx": rx_, **k}).encode()


class List(unittest.TestCase):
    def test_whole(self):
        g = H.parse([b'{"v":1,"n":2}', rx(), rx("rx-b", False, "438.000 search")])
        self.assertEqual((g["rx-a"]["khz"], g["rx-a"]["callsign"], g["rx-a"]["town"]), (437021, "G8YTZ", "Petts Wood"))
        self.assertEqual((g["rx-b"]["live"], g["rx-b"]["callsign"]), (False, ""))

    def test_not_whole(self):
        for m in ([], [rx()], [b'{"v":1,"n":2}', rx()], [b'{"v":2,"n":0}'], [b"junk"], [b"[1]"]):
            self.assertIsNone(H.parse(m))

    def test_locked_is_no_callsign(self):
        for w in ("LOCKED", "header", ""):
            self.assertEqual(H.parse([b'{"v":1,"n":1}', rx(rx_="437.0 " + w)])["rx-a"]["callsign"], "")

    def test_odd_names_and_addresses(self):
        self.assertEqual(H.parse([b'{"v":1,"n":1}', rx("a'; rm -rf")]), {})
        with self.assertRaises(ValueError):
            H.stream_url(("h", 1), "a'; rm")
        self.assertIsNone(H.parse_hub("host';x:1"))
        self.assertEqual(H.parse_hub("1.2.3.4"), ("1.2.3.4", 9900))
        u = H.stream_url(H.parse_hub(H.DEFAULT_HUB), "rx-g8ytz-2")
        self.assertTrue(H.is_hub_url(u))
        self.assertFalse(H.is_hub_url("rtmp://rtmp.batc.org.uk/live/gb3jt"))

    def test_goes_stale(self):
        w = H.HubWatch(("h", 1), lambda h: {"rx-a": {}})
        self.assertIsNone(w.get("rx-a"))
        w.once()
        self.assertEqual(w.get("rx-a"), {})
        w.heard_at -= 60
        self.assertIsNone(w.get("rx-a"))
        w.fetch_fn = lambda h: 1 / 0
        w.once()                                # a failure keeps the thread and the last list


class State(unittest.TestCase):
    R = {"live": True, "khz": 437021, "callsign": "GB3OO"}

    def test_states(self):
        self.assertEqual(H.state(self.R, {"freq": 437000}), "live")
        self.assertEqual(H.state(self.R, {"freq": 0}), "live")
        self.assertEqual(H.state(self.R, {"freq": 438000}), "elsewhere")
        self.assertEqual(H.state({**self.R, "live": False}, {}), "no signal")
        self.assertEqual(H.state(None, {}), "unknown")
        self.assertEqual(H.state(self.R, {}, "gb3oo"), "ourselves")

    def test_loop_guard(self):
        self.assertTrue(H.guard_loops({}, "GB3OO"))
        self.assertFalse(H.guard_loops({}, "G8YTZ"))        # at home: see yourself
        self.assertFalse(H.guard_loops({"loop_guard": False}, "GB3OO"))
        self.assertTrue(H.guard_loops({"loop_guard": True}, "ON0CTV"))


class Picker(unittest.TestCase):
    """Sources 0 to 8, stepped every 2 seconds as the loop does."""

    def setUp(self):
        Clock.now = 1000.0
        self.a, self.shown = picker()
        self.cfg, self.last, self.news = [{} for _ in range(9)], "", []

    def go(self, seconds, **up):
        up = {int(k[1:]): v for k, v in up.items()}
        for _ in range(int(seconds / 2)):
            Clock.now += 2
            active = {i: i in up for i in range(9)}
            at = self.a.displayed_idx
            if at in up and up[at]:
                self.last = up[at]
            order, quiet = H.plan(active, {i: up.get(i, "") for i in range(9)}, at, self.last)
            self.a.step(active, self.cfg, lambda i, s: self.news.append(i) or str(i), order, quiet)

    def test_first_come_stays(self):
        self.go(10, s8="G4XYZ")
        self.go(40, s8="G4XYZ", s0="G8YTZ")
        self.assertEqual((self.a.displayed_idx, self.news), (8, [0]))
        self.go(10, s0="G8YTZ")
        self.assertEqual(self.a.displayed_idx, 0)

    def test_local_first_when_together(self):
        self.go(10, s0="G8YTZ", s3="G8YTZ", s4="G8YTZ")
        self.assertEqual(self.a.displayed_idx, 0)

    def test_one_station_is_not_waiting_for_itself(self):
        self.go(60, s3="G8YTZ", s0="G8YTZ", s5="g8ytz/p")
        self.assertEqual((self.a.displayed_idx, self.news), (0, []))

    def test_same_over_carries_on_elsewhere(self):
        self.go(10, s5="G8YTZ")
        self.go(40, s5="G8YTZ", s1="G4XYZ", s7="G8YTZ")
        self.assertEqual(self.a.displayed_idx, 5)
        self.go(10, s1="G4XYZ", s7="G8YTZ")             # 5 has faded; 1 has waited, but 7 has the over
        self.assertEqual(self.a.displayed_idx, 7)
        self.go(10, s1="G4XYZ")
        self.assertEqual(self.a.displayed_idx, 1)

    def test_newcomer_announced_once(self):
        self.go(10, s0="G8YTZ")
        self.go(40, s0="G8YTZ", s3="G4XYZ", s4="G4XYZ", s6="G7ABC")
        self.assertEqual(sorted(self.news), [3, 6])

    def test_unknown_callsigns_stay_apart(self):
        self.go(40, s0="", s3="", s4="")
        self.assertEqual((self.a.displayed_idx, sorted(self.news)), (0, [3, 4]))

    def test_without_a_plan_as_before(self):
        for _ in range(4):
            Clock.now += 2
            self.a.step({0: False, 2: True}, self.cfg, lambda i, s: "")
        self.assertEqual(self.a.displayed_idx, 2)


class MiniTiouner(unittest.TestCase):
    """The USB MiniTiouner and a direct Remote Rx, by their slots."""
    WANT = {"_nona_slot", "_nona_slave", "_nona_slaves_for_log", "_nona_rest", "_tri_watch_go_idle"}

    def setUp(self):
        with open(os.path.join(HERE, "lynx_app.py"), encoding="utf-8") as f:
            body = [n for n in ast.parse(f.read()).body if getattr(n, "name", None) in self.WANT]
        self.assertEqual(len(body), len(self.WANT))
        self.did = did = []
        st = lambda **k: {"enabled": True, "addr": "127.0.0.1", "locked": False, "callsign": "", "on": True, **k}
        self.ns = ns = {"cfgs": [{"_placeholder": True}, {"local": True}], "HTTPException": KeyError, "current_mode": "stream",
                        "remote_states": [st(enabled=False), st()], "tri_watch_sources_cfg": [{"type": "slave", "slot": "usb", "enabled": True}],
                        "_nona_show_slave": lambda i: did.append(i), "stop_current": lambda: did.append("idle"),
                        "_tri_watch_sync_drainers": lambda i: None, "_default_tri_watch_label": lambda s: "x"}
        ns["remote_sources_cfg"] = lambda: ns["cfgs"]
        ns["remote_online"] = lambda i: ns["remote_states"][i]["on"]
        exec(compile(ast.Module(body, []), "lynx_app.py", "exec"), ns)

    def now(self, slot):
        return self.ns["_nona_slave"]({"slot": slot})[1]

    def test_slots(self):
        ns, mini = self.ns, self.ns["remote_states"][1]
        self.assertEqual((self.now("usb"), self.now("0"), self.now("1"), self.now("9"), self.now(None)),
                         ("no signal", "not set up", "not set up", "not set up", "not set up"))
        mini["locked"] = True
        self.assertEqual(self.now("usb"), "live")
        self.assertTrue(ns["_nona_slaves_for_log"]()["slot usb"]["locked"])
        mini["on"] = False                      # unplugged while locked
        self.assertEqual(self.now("usb"), "offline")
        self.assertFalse(ns["_nona_slaves_for_log"]()["slot usb"]["locked"])
        ns["cfgs"], ns["remote_states"] = [{}, {}, {"local": True}], [mini, dict(mini, on=True), mini]
        self.assertEqual((self.now("1"), ns["_nona_slot"]({"slot": "usb"})), ("live", 2))

    def test_rests_on_it_only_without_a_picotuner(self):
        self.ns["_tri_watch_go_idle"]()
        self.assertEqual(self.did, [1])
        self.ns["remote_states"][1]["on"] = False
        self.ns["_tri_watch_go_idle"]()
        self.assertEqual(self.did, [1, "idle"])
        self.ns["remote_states"][1]["on"] = True
        self.ns["tri_watch_sources_cfg"].insert(0, {"type": "rf", "rcv": 1, "enabled": True})
        self.ns["_tri_watch_go_idle"]()
        self.assertEqual(self.did, [1, "idle", "idle"])


if __name__ == "__main__":
    unittest.main()
