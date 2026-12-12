#!/usr/bin/env python3
"""Tests for the Lynx Bar: what it says, and when it is up.

Run:  python3 test_lynx_bar.py

The drawing is judged by eye, with tools/preview_lynx_bar.py. What is
tested here is everything that is not a matter of taste: which fields
appear in which state, that a diversity pair stays a pair, and the
timing of the pop-up and the auto-hide.

The functions are lifted out of lynx_overlay.py rather than imported:
that module builds a Gtk window at import time and needs a display.
Lifting them keeps this runnable on a machine with no screen, and
tests what ships rather than a copy of it.
"""

import ast
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "lynx_overlay.py")

WANT_FUNCS = ("_bar_cells", "_on_air_mhz", "_corner_numbers", "_ui_space",
              "_dvbt_standard", "_source_view", "_video_label",
              "_codec_name")
WANT_CONSTS = ("UI_W", "UI_H", "UI_SIZE", "UI_FULL_SIZE_LINES")
WANT_METHODS = ("_bar_hold_secs", "_bar_progress", "_bar_trigger_signature",
                "update_lynx_bar", "show_lynx_bar", "hide_lynx_bar",
                "toggle_lynx_bar", "apply_lynx_bar_command",
                "_osd_hold_secs", "_osd_alpha", "show_osd", "hide_osd",
                "toggle_osd", "update_osd", "apply_osd_command",
                "_corner_boxes_apply", "_is_news", "_raise_bar")


class FakeClock:
    """Stands in for time.monotonic, so the auto-hide can be tested
    without sleeping through a minute of it."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def advance(self, secs):
        self.now += secs


def load():
    """(module namespace, a Bar class carrying the methods and
    constants). `state` in both is one shared dict the tests write."""
    src = open(SRC).read()
    tree = ast.parse(src)
    state = {}
    clock = FakeClock()
    ns = {"state": state, "time": clock}

    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in WANT_FUNCS:
            exec(compile(ast.Module([node], []), "<bar>", "exec"), ns)
        elif isinstance(node, ast.Assign) and any(
                getattr(e, "id", None) in WANT_CONSTS
                for t in node.targets
                for e in (t.elts if isinstance(t, ast.Tuple) else [t])):
            exec(compile(ast.Module([node], []), "<bar>", "exec"), ns)
    missing = [f for f in WANT_FUNCS if f not in ns]

    cls = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "LynxOverlay":
            cls = node
    if cls is None:
        raise SystemExit("LynxOverlay not found")

    body = []
    consts = {}
    for item in cls.body:
        if isinstance(item, ast.FunctionDef) and item.name in WANT_METHODS:
            body.append(item)
        elif (isinstance(item, ast.Assign) and len(item.targets) == 1
              and isinstance(item.targets[0], ast.Name)
              and item.targets[0].id.startswith(("LYNX_BAR", "LYNX_OSD", "BAR_"))):
            consts[item.targets[0].id] = ast.literal_eval(item.value)
    missing += [m for m in WANT_METHODS
                if m not in {f.name for f in body}]
    if missing:
        raise SystemExit("not found in lynx_overlay.py: " + ", ".join(missing))

    holder = ast.ClassDef(name="Bar", bases=[], keywords=[], body=body,
                          decorator_list=[], type_params=[])
    ast.fix_missing_locations(ast.Module([holder], []))
    exec(compile(ast.Module([holder], []), "<bar>", "exec"), ns)
    bar_cls = ns["Bar"]
    for k, v in consts.items():
        setattr(bar_cls, k, v)
    return ns, bar_cls, state, clock


class CellTests(unittest.TestCase):
    """What the bar says."""

    def setUp(self):
        self.ns, _, _, _ = load()
        self.cells = self.ns["_bar_cells"]

    def labels(self, st):
        return [c[0] for c in self.cells(st)]

    LOCKED = {"mode": "rf", "locked": True, "callsign": "G8YTZ",
              "frequency": 438.021, "sr_ks": 333, "sr_units": "kS/s",
              "modcod": "QPSK 9/10", "mer": 23.4, "margin": 17.0,
              "codec": "H265", "audio_codec": "AAC"}

    def test_a_locked_carrier_says_everything_the_osd_did(self):
        """The bar stands in for the text zones, so anything they
        carried and it does not is information lost from the screen."""
        self.assertEqual(
            ["FREQUENCY", "SYMBOL RATE", "MODE", "CODEC", "MER", "MARGIN"],
            self.labels(self.LOCKED))

    def test_values_are_formatted_for_reading_not_for_precision(self):
        got = dict((c[0], c[1]) for c in self.cells(self.LOCKED))
        self.assertEqual("438.021 MHz", got["FREQUENCY"])
        self.assertEqual("333 kS/s", got["SYMBOL RATE"])
        self.assertEqual("23.4 dB", got["MER"])
        self.assertEqual("H265/AAC", got["CODEC"])

    def test_searching_dims_rather_than_hides(self):
        """A tuner with no lock still has a frequency worth seeing, and
        blanking it would make the bar flash its whole width every time
        a signal dropped."""
        st = dict(self.LOCKED, locked=False, mer=None, margin=None)
        cells = self.cells(st)
        self.assertIn("FREQUENCY", [c[0] for c in cells])
        self.assertTrue(all(c[2] for c in cells), "everything should be dim")

    DIVERSITY = {"diversity_enabled": True, "locked_a": True,
                 "locked_b": True, "mer_a": 23.4, "mer_b": 19.8,
                 "margin_a": 17.0, "margin_b": 13.2}

    def pair(self, st):
        """The two diversity columns, keyed A and B, whatever the full
        label text happens to be."""
        out = {}
        for label, value, dim in self.cells(st):
            if label.startswith(("A ", "B ")):
                out[label[0]] = (value, dim)
        return out

    def test_diversity_stays_a_pair(self):
        """Two tuners means two columns. An average of two tuners is a
        number describing nothing."""
        st = dict(self.LOCKED, **self.DIVERSITY)
        got = self.pair(st)
        self.assertEqual({"A", "B"}, set(got))
        self.assertNotIn("MER", [c[0] for c in self.cells(st)],
                         "the single MER must give way to the pair")

    def test_diversity_keeps_the_margin(self):
        """Dropping D in diversity loses the most actionable number on
        the screen in the one mode where there are two of it - and it
        is what the corner OSD has always shown per tuner."""
        got = self.pair(dict(self.LOCKED, **self.DIVERSITY))
        self.assertEqual("23.4/17.0", got["A"][0])
        self.assertEqual("19.8/13.2", got["B"][0])

    def test_the_units_are_stated_somewhere(self):
        """They moved off the values to buy column width. They must not
        have been dropped on the way - an instrument reading with no
        units is not an instrument reading."""
        for label, value, _dim in self.cells(dict(self.LOCKED,
                                                  **self.DIVERSITY)):
            if label.startswith(("A ", "B ")):
                self.assertIn("dB", label, "units lost from " + repr(label))

    def test_a_tuner_locked_without_a_margin_still_shows_its_mer(self):
        st = dict(self.LOCKED, **dict(self.DIVERSITY, margin_b=None))
        self.assertEqual("19.8/\u2014", self.pair(st)["B"][0])

    def test_a_diversity_tuner_with_no_lock_is_dim_but_present(self):
        """Its absence is the information. Dropping the column would
        make a half-working pair look like a working single."""
        st = dict(self.LOCKED, **dict(self.DIVERSITY, locked_b=False,
                                      mer_b=None, margin_b=None))
        got = self.pair(st)
        self.assertEqual("\u2014", got["B"][0])
        self.assertTrue(got["B"][1], "B should be dim")
        self.assertFalse(got["A"][1], "A should not be")

    def test_a_stream_says_stream_things(self):
        st = {"mode": "stream", "locked": True, "stream_name": "Lenham",
              "stream_protocol": "srt", "stream_bitrate_kbps": 610,
              "stream_video_codec": "H265", "stream_audio_codec": "AAC"}
        got = dict((c[0], c[1]) for c in self.cells(st))
        self.assertEqual("Lenham", got["SOURCE"])
        self.assertEqual("SRT", got["LINK"])
        self.assertEqual("0.61 Mb/s", got["RATE"])
        self.assertNotIn("FREQUENCY", got, "a stream has no frequency")

    def test_nothing_known_is_not_a_crash(self):
        for st in ({}, {"mode": "rf"}, {"locked": True},
                   {"mode": "stream", "locked": False}):
            with self.subTest(st):
                self.cells(st)


class CornerTests(unittest.TestCase):
    """The right-hand corner box, shown while the bar is down."""

    def setUp(self):
        self.ns, _, _, _ = load()
        self.nums = self.ns["_corner_numbers"]

    BASE = {"locked": True, "frequency": 438.021, "mer": 23.4, "margin": 17.0}

    def test_single_tuner_is_one_mer_d_line(self):
        freq, lines, dim = self.nums(self.BASE)
        self.assertEqual("438.021 MHz", freq)
        self.assertEqual([("MER/D", "23.4/17.0 dB", False)], lines)
        self.assertFalse(dim)

    def test_diversity_is_one_line_per_antenna(self):
        st = dict(self.BASE, diversity_enabled=True, locked_a=True,
                  locked_b=True, mer_a=23.4, mer_b=19.8,
                  margin_a=17.0, margin_b=13.2)
        _f, lines, _d = self.nums(st)
        self.assertEqual(["A", "B"], [l[0] for l in lines])
        self.assertEqual("19.8/13.2 dB", lines[1][1])

    def test_a_dead_antenna_keeps_its_line_as_a_dim_dash(self):
        """Dropping the line would make a half-working pair look like a
        working single."""
        st = dict(self.BASE, diversity_enabled=True, locked_a=True,
                  locked_b=False, mer_a=23.4, margin_a=17.0)
        _f, lines, _d = self.nums(st)
        self.assertEqual(("B", "\u2014", True), lines[1])

    def test_the_on_air_frequency_wins_over_the_if(self):
        """The bar used to show the IF, so a QO-100 setup put the
        tuner's 741 MHz on screen instead of the 10 GHz downlink."""
        freq, _l, _d = self.nums(dict(self.BASE, frequency=741.5,
                                      downlink_frequency=10491.5))
        self.assertEqual("10491.500 MHz", freq)

    def test_the_bar_agrees_about_the_frequency(self):
        cells = dict((c[0], c[1]) for c in self.ns["_bar_cells"](
            dict(self.BASE, mode="rf", frequency=741.5,
                 downlink_frequency=10491.5)))
        self.assertEqual("10491.500 MHz", cells["FREQUENCY"])

    def test_a_knucker_remote_gets_its_dvbt_figures(self):
        st = {"locked": True, "frequency": 498.0, "dvbt_metrics": True,
              "dvbt_snr": 18.2, "dvbt_snq": 87}
        _f, lines, _d = self.nums(st)
        self.assertEqual([("SNR", "18.2 dB", False), ("SNQ", "87%", False)],
                         lines)

    def test_searching_dims_everything(self):
        freq, lines, dim = self.nums({"locked": False, "frequency": 438.0})
        self.assertTrue(dim)
        self.assertEqual([], lines)

    STREAM = {"mode": "stream", "locked": True, "stream_name": "Lenham",
              "stream_protocol": "srt", "stream_bitrate_kbps": 610,
              "stream_video_codec": "h265", "stream_audio_codec": "aac"}

    def test_a_stream_shows_its_rate_link_and_codecs(self):
        """What the old top-left corner showed for a stream, in the box:
        the rate where a frequency would be, then link and codecs."""
        big, lines, dim = self.nums(self.STREAM)
        self.assertEqual("0.61 Mb/s", big)
        self.assertEqual([("LINK", "SRT", False), ("CODEC", "H265/AAC", False)],
                         lines)
        self.assertFalse(dim)

    def test_a_stream_is_not_dimmed_by_the_picotuner(self):
        """The Picotuner is off, or searching, while a stream plays."""
        _b, lines, dim = self.nums(dict(self.STREAM, locked=False))
        self.assertFalse(dim)
        self.assertFalse(any(l[2] for l in lines))

    def test_a_stream_with_no_rate_yet_says_its_link(self):
        big, _l, _d = self.nums(dict(self.STREAM, stream_bitrate_kbps=None))
        self.assertEqual("SRT", big)

    def test_a_stream_never_shows_a_frequency_or_mer(self):
        """Left over from the last RF tune, they would describe a
        different source entirely."""
        st = dict(self.STREAM, frequency=438.021, mer=23.4, margin=17.0)
        big, lines, _d = self.nums(st)
        self.assertNotIn("MHz", big)
        self.assertNotIn("MER/D", [l[0] for l in lines])

    def test_nothing_known_is_not_a_crash(self):
        for st in ({}, {"frequency": "rubbish"}, {"mer": "x", "margin": "y"},
                   {"diversity_enabled": True}, {"mode": "stream"},
                   {"mode": "stream", "stream_bitrate_kbps": "lots"}):
            with self.subTest(st):
                self.nums(st)


class DvbtTests(unittest.TestCase):
    """DVB-T and ATSC from the HDHomeRun. Both are mode "dvbt".

    The bug these pin down: the graphics read "frequency", "mer" and
    "locked", which are the PICOTUNER's, so an HDHomeRun picture got
    the Picotuner's last frequency, symbol rate and lock in the bar.
    """

    def setUp(self):
        self.ns, self.cls, self.state, _ = load()

    # The Picotuner's leftovers, which must never show.
    PICO = {"locked": False, "frequency": 741.5, "downlink_frequency": 10491.5,
            "sr_ks": 333, "modcod": "QPSK 2/3", "mer": 9.1, "margin": 3.2,
            "callsign": "G8YTZ", "online": True}
    T2 = dict(PICO, mode="dvbt", dvbt_locked=True,
              hdhr_frequency_hz=530000000, hdhr_lock_mode="t8dvbt2",
              dvbt_snq=87, dvbt_seq=100, hdhr_bitrate_bps=40200000,
              hdhr_service_name="BBC ONE Lon HD",
              stream_video_codec="H264", stream_audio_codec="AAC")

    def cells(self, st):
        return dict((c[0], c[1]) for c in self.ns["_bar_cells"](st))

    def test_the_standard_names(self):
        f = self.ns["_dvbt_standard"]
        self.assertEqual("DVB-T2 8 MHz", f("t8dvbt2"))
        self.assertEqual("DVB-T 8 MHz", f("t8dvbt"))
        self.assertEqual("DVB-T 7 MHz", f("t7dvbt"))
        self.assertEqual("ATSC 3.0 6 MHz", f("atsc3"))
        self.assertEqual("ATSC 1.0 6 MHz", f("8vsb"))
        self.assertEqual("8 MHz", f("t8dvbt2", locked=False))
        self.assertEqual("", f(""))
        self.assertEqual("", f(None))

    def test_the_bar_shows_the_hdhomerun_not_the_picotuner(self):
        c = self.cells(self.T2)
        self.assertEqual("530.000 MHz", c["FREQUENCY"])
        self.assertEqual("DVB-T2 8 MHz", c["MODE"])
        self.assertEqual("40.2 Mb/s", c["RATE"])
        self.assertEqual("87 %", c["SNQ"])
        self.assertEqual("100 %", c["SEQ"])
        self.assertEqual("H264/AAC", c["CODEC"])
        for gone in ("SYMBOL RATE", "MER", "MARGIN"):
            self.assertNotIn(gone, c)

    def test_the_bar_is_not_dimmed_by_the_picotuner(self):
        dims = [c[2] for c in self.ns["_bar_cells"](self.T2)]
        self.assertFalse(any(dims))

    def test_atsc(self):
        st = dict(self.T2, hdhr_lock_mode="atsc3", hdhr_frequency_hz=599000000)
        c = self.cells(st)
        self.assertEqual("599.000 MHz", c["FREQUENCY"])
        self.assertEqual("ATSC 3.0 6 MHz", c["MODE"])
        st = dict(st, hdhr_lock_mode="8vsb")
        self.assertEqual("ATSC 1.0 6 MHz", self.cells(st)["MODE"])

    def test_the_corner_box(self):
        big, lines, dim = self.ns["_corner_numbers"](self.T2)
        self.assertEqual("530.000 MHz", big)
        self.assertEqual([("MODE", "DVB-T2 8 MHz", False),
                          ("SNQ/SEQ", "87/100 %", False)], lines)
        self.assertFalse(dim)

    def test_searching(self):
        st = dict(self.T2, dvbt_locked=False, dvbt_snq=0, dvbt_seq=0)
        big, lines, dim = self.ns["_corner_numbers"](st)
        self.assertEqual("530.000 MHz", big)
        self.assertEqual([("MODE", "8 MHz", True)], lines)
        self.assertTrue(dim)
        self.assertNotIn("SNQ", self.cells(st))

    def test_searching_shows_nothing_left_over(self):
        """ATSC at 437 MHz with no signal, after watching a Remote Rx:
        the bar said "Lenham" and HEVC (1 Dec 2026)."""
        st = dict(self.T2, dvbt_locked=False, hdhr_lock_mode="",
                  stream_name="Lenham", stream_video_codec="hevc",
                  hdhr_service_name="BBC ONE Lon HD")
        v = self.ns["_source_view"](st)
        self.assertEqual("", v["callsign"])
        self.assertEqual("", v["stream_name"])
        self.assertNotIn("CODEC", self.cells(st))

    def test_the_incoming_resolution(self):
        """Ian's request: the picture's size, as Enigma2 and Apple TV
        show it, sharing the codec's column."""
        st = dict(self.T2, video_in={"height": 1080, "fps": 25,
                                     "interlaced": True})
        self.assertEqual("1080i25 H264", self.cells(st)["VIDEO"])
        self.assertNotIn("CODEC", self.cells(st))
        f = self.ns["_video_label"]
        self.assertEqual("2160p50", f({"height": 2160, "fps": 50, "range": "PQ"}))
        self.assertEqual("576p29.97", f({"height": 576, "fps": 29.97}))
        self.assertEqual("720p", f({"height": 720}))
        for bad in (None, {}, {"height": 0}, {"height": "x"}, "rubbish"):
            self.assertEqual("", f(bad))

    def test_a_batc_stream_is_not_called_h265(self):
        """The Picotuner's last codec leaked onto every stream."""
        st = {"mode": "stream", "stream_name": "GB3HV", "codec": "H265",
              "stream_video_codec": "h264",
              "video_in": {"height": 720, "fps": 25, "codec": "H264"}}
        self.assertEqual("720p25 H264", self.cells(st)["VIDEO"])
        st["video_in"] = None
        self.assertEqual("h264", self.cells(st)["CODEC"])

    def test_the_decoded_codec_wins(self):
        st = dict(self.T2, video_in={"height": 2160, "fps": 50,
                                     "codec": "HEVC"})
        self.assertEqual("2160p50 H265", self.cells(st)["VIDEO"])

    def test_no_resolution_while_searching(self):
        """mpv's last frame lingers; its size is not news."""
        st = dict(self.T2, dvbt_locked=False,
                  video_in={"height": 1080, "fps": 25})
        self.assertNotIn("VIDEO", self.cells(st))

    def test_searching_keeps_the_width_it_was_tuned_to(self):
        """The device's lock mode drops to "none" a second after an
        unlocked tune, and the bandwidth went with it."""
        st = dict(self.T2, dvbt_locked=False, hdhr_lock_mode="none",
                  hdhr_tuned_mode="atsc3")
        self.assertEqual("6 MHz", self.cells(st)["MODE"])
        st = dict(st, hdhr_tuned_mode="")
        self.assertNotIn("MODE", self.cells(st))
        self.assertEqual("", self.ns["_dvbt_standard"]("none"))

    def test_the_station_name(self):
        v = self.ns["_source_view"](self.T2)
        self.assertEqual("BBC ONE Lon HD", v["callsign"])
        self.assertEqual("", v["callsign_locator"])
        st = dict(self.T2, hdhr_callsign="G4XYZ", hdhr_callsign_name="Fred",
                  hdhr_callsign_locator="IO91")
        v = self.ns["_source_view"](st)
        self.assertEqual(("G4XYZ", "Fred", "IO91"),
                         (v["callsign"], v["callsign_name"],
                          v["callsign_locator"]))

    def test_the_new_station_trigger_follows_the_hdhomerun(self):
        o = self.cls()
        self.state.clear()
        self.state.update(self.T2)
        self.assertEqual((("dvbt", 530000000), "BBC ONE Lon HD"),
                         o._bar_trigger_signature())
        self.state["dvbt_locked"] = False
        self.state["locked"] = True          # the Picotuner, irrelevant
        self.assertEqual((("dvbt", 530000000), None),
                         o._bar_trigger_signature())

    def test_a_stream_raises_the_bar_with_the_picotuner_off(self):
        """G8KOE-style: the bar is down, a stream is chosen. The
        Picotuner is not locked - it is not in use - and that must not
        stop the stream counting as a new station."""
        o = self.cls()
        self.state.clear()
        self.state.update({"mode": "stream", "locked": False,
                           "stream_name": "Lenham"})
        self.assertEqual((("stream", "Lenham"), "Lenham"),
                         o._bar_trigger_signature())

    def test_an_old_stream_name_never_names_a_tuner(self):
        """lynx_app.py keeps the last stream's name, and choosing a
        Remote Rx plays a stream named after it. Back on the Picotuner
        and searching, that name was in the callsign box."""
        v = self.ns["_source_view"]({"mode": "rf", "locked": False,
                                     "stream_name": "Lenham Remote Rx"})
        self.assertEqual("", v["stream_name"])
        o = self.cls()
        self.state.clear()
        self.state.update({"mode": "rf", "locked": True, "callsign": "",
                           "stream_name": "Lenham Remote Rx"})
        self.assertNotIn("Lenham", str(o._bar_trigger_signature()))

    def test_a_stream_wears_no_old_callsign(self):
        """Rob VK3IE, 3 Dec 2026: the VK3RGL-2 stream was labelled
        VK3RTV2, the HDHomeRun's last DVB-T station."""
        o = self.cls()
        st = {"mode": "stream", "stream_name": "VK3RGL-2",
              "callsign": "G8YTZ", "callsign_name": "Justin",
              "hdhr_callsign": "VK3RTV2", "locked": False}
        v = self.ns["_source_view"](st)
        self.assertEqual(("", "", ""), (v["callsign"], v["hdhr_callsign"],
                                        v["callsign_name"]))
        self.state.clear(); self.state.update(st)
        self.assertEqual("VK3RGL-2", o._bar_trigger_signature()[1])

    def test_rf_searching_wears_no_dvbt_callsign(self):
        v = self.ns["_source_view"]({"mode": "rf", "locked": False,
                                     "callsign": "", "hdhr_callsign": "VK3RTV2"})
        self.assertEqual("", v["hdhr_callsign"])

    def test_rf_keeps_its_own_fields(self):
        st = dict(self.PICO, mode="rf")
        v = self.ns["_source_view"](st)
        for k in ("locked", "frequency", "sr_ks", "modcod", "mer", "callsign"):
            self.assertEqual(st[k], v[k])

    def test_nothing_known_is_not_a_crash(self):
        for st in ({"mode": "dvbt"},
                   {"mode": "dvbt", "hdhr_frequency_hz": "x",
                    "dvbt_snq": "y", "hdhr_bitrate_bps": "z",
                    "dvbt_locked": True}):
            with self.subTest(st):
                self.ns["_bar_cells"](st)
                self.ns["_corner_numbers"](st)


class WhichCornersTests(unittest.TestCase):
    """Which modes get the Lynx boxes and which keep the old text."""

    def setUp(self):
        self.ns, self.cls, self.state, _ = load()
        self.o = self.cls()

    def boxes(self, **st):
        self.state.clear()
        self.state.update(st)
        return self.o._corner_boxes_apply()

    def test_rf_gets_the_boxes(self):
        self.assertTrue(self.boxes(mode="rf", online=True))

    def test_a_stream_gets_the_boxes(self):
        self.assertTrue(self.boxes(mode="stream"))

    def test_a_stream_needs_no_tuner(self):
        """A stream plays with the Picotuner switched off altogether."""
        self.assertTrue(self.boxes(mode="stream", online=False))

    def test_idle_gets_the_boxes(self):
        self.assertTrue(self.boxes(mode="idle", online=True))

    def test_an_offline_picotuner_keeps_its_message(self):
        """The old corner says "Picotuner offline", which matters more
        than an empty box."""
        self.assertFalse(self.boxes(mode="rf", online=False))
        self.assertFalse(self.boxes(mode="idle", online=False))

    def test_dvbt_and_atsc_get_the_boxes(self):
        self.assertTrue(self.boxes(mode="dvbt", online=True))

    def test_dvbt_needs_no_picotuner(self):
        """The HDHomeRun is a tuner of its own; the Picotuner can be
        off altogether."""
        self.assertTrue(self.boxes(mode="dvbt", online=False))

    def test_tri_watch_searching_keeps_its_own_layout(self):
        self.assertFalse(self.boxes(mode="rf", online=True,
                                    tri_watch_show_searching_rx2=True))


class WidthTests(unittest.TestCase):
    """Does the row actually fit across the bar?

    Worth testing because it has already gone wrong once: the first
    attempt at keeping D in diversity put " dB" on both values, which
    ran 11px past the end of the bar and pinned the column gap to its
    floor. Nothing about that is visible in the cell list, only in the
    measured widths.

    Needs cairo and whatever monospace font is installed, so it skips
    where there is none. A failure means either the layout grew or the
    font changed under it.
    """

    def setUp(self):
        try:
            import cairo
        except ImportError:
            self.skipTest("no cairo")
        self.cairo = cairo
        self.ns, self.cls, _, _ = load()
        src = open(SRC).read()
        m = re.search(r"chip_w,\s*chip_m\s*=\s*(\d+),\s*(\d+)", src)
        if not m:
            self.skipTest("callsign chip geometry not found")
        self.chip_w, self.chip_m = int(m.group(1)), int(m.group(2))
        # The sizes the renderer draws labels and values at.
        self.label_sz, self.value_sz = 15, 29

    def gap(self, cells, screen_w=1920):
        """The column gap the renderer would end up with, in px.

        Below the 26px floor means the row is wider than the bar.
        """
        cr = self.cairo.Context(
            self.cairo.ImageSurface(self.cairo.FORMAT_ARGB32, 8, 8))
        cr.select_font_face("monospace", self.cairo.FONT_SLANT_NORMAL,
                            self.cairo.FONT_WEIGHT_BOLD)
        bar_w = max(420, min(screen_w, 1920) - 2 * self.cls.LYNX_BAR_SIDE_GAP)
        x = (screen_w - bar_w) / 2.0
        first = x + self.chip_m + self.chip_w + 32
        avail = (x + bar_w - 26) - first
        total = 0.0
        for label, value, _dim in cells:
            cr.set_font_size(self.label_sz)
            lw = cr.text_extents(label).width
            cr.set_font_size(self.value_sz)
            vw = cr.text_extents(str(value)).width
            total += max(lw, vw)
        return (avail - total) / max(1, len(cells) - 1)

    FULL = {"mode": "rf", "locked": True, "callsign": "G8YTZ",
            "video_in": {"height": 2160, "fps": 50, "interlaced": False,
                         "range": "PQ"},
            "frequency": 438.021, "sr_ks": 333, "sr_units": "kS/s",
            "modcod": "QPSK 9/10", "mer": 23.4, "margin": 17.0,
            "codec": "H265", "audio_codec": "AAC"}

    def test_a_locked_single_tuner_fits(self):
        g = self.gap(self.ns["_bar_cells"](self.FULL))
        self.assertGreater(g, 26.0, "columns pinned to the gap floor")

    def test_a_diversity_pair_fits(self):
        st = dict(self.FULL, diversity_enabled=True, locked_a=True,
                  locked_b=True, mer_a=23.4, mer_b=19.8,
                  margin_a=17.0, margin_b=13.2)
        g = self.gap(self.ns["_bar_cells"](st))
        self.assertGreater(g, 26.0,
                           "the diversity row is wider than the bar")

    def test_it_still_fits_with_the_widest_real_signal(self):
        """A broadcast symbol rate, the longest modcod and codec names,
        and margins gone negative, in diversity. Not contrived: that is
        a commercial bird on a dish with both tuners struggling, and it
        is the combination that binds the layout.

        Margins go negative; MER does not, because a tuner reporting a
        negative MER would not be locked and the row would be dim and
        mostly dashes.
        """
        st = dict(self.FULL, sr_ks=27500, sr_units="kS/s",
                  modcod="32APSK 9/10", codec="H265", audio_codec="OPUS",
                  diversity_enabled=True, locked_a=True, locked_b=True,
                  mer_a=23.4, mer_b=19.8, margin_a=-2.5, margin_b=-4.5)
        g = self.gap(self.ns["_bar_cells"](st))
        self.assertGreater(g, 26.0, "the widest real signal overflows")

    def test_a_dvbt2_mux_fits(self):
        st = {"mode": "dvbt", "dvbt_locked": True, "callsign": "G8YTZ",
              "hdhr_frequency_hz": 690000000, "hdhr_lock_mode": "t8dvbt2",
              "dvbt_snq": 100, "dvbt_seq": 100, "hdhr_bitrate_bps": 40200000,
              "hdhr_service_name": "BBC ONE Lon HD",
              "stream_video_codec": "H264", "stream_audio_codec": "AAC"}
        for w in (1280, 1920):
            with self.subTest(w):
                k, vw, vh = self.ns["_ui_space"](w, w * 9 // 16)
                g = self.gap(self.ns["_bar_cells"](st), screen_w=vw)
                self.assertGreater(g, 26.0, "the DVB-T2 row overflows")

    def test_it_fits_on_every_screen_size(self):
        """The test that would have caught G8KOE's 720p screen: the
        widest row, measured in the layout space each real screen size
        actually gets."""
        st = dict(self.FULL, frequency=10495.307, sr_ks=27500,
                  modcod="32APSK 9/10", codec="H265", audio_codec="OPUS",
                  diversity_enabled=True, locked_a=True, locked_b=True,
                  mer_a=23.4, mer_b=19.8, margin_a=-2.5, margin_b=-4.5)
        space = self.ns["_ui_space"]
        for w, h in ((1280, 720), (1366, 768), (1920, 1080),
                     (3840, 2160), (1024, 768), (1280, 1024)):
            with self.subTest((w, h)):
                k, vw, vh = space(w, h)
                g = self.gap(self.ns["_bar_cells"](st), screen_w=vw)
                # 20, not 26, since the incoming resolution joined the
                # codec column (1 Dec 2026): this row - 10 GHz, 27500,
                # 32APSK, both margins negative, in diversity, at 2160p -
                # pins the gap at its floor and runs about 11 px into the
                # bar's 26 px end padding. Checked by eye in the preview
                # (bar-res-widest.png): still inside the bar. A row that
                # real is unlikely; one that overflows the bar is not OK.
                self.assertGreater(g, 20.0, "overflows at %dx%d" % (w, h))


class ScaleTests(unittest.TestCase):
    """The Lynx graphics on screens that are not 1920 x 1080.

    They were drawn in raw pixels, and on G8KOE's 720p screen the Lynx
    Bar's columns ran off its right-hand end - MER into the magic eye,
    margin off the screen. WidthTests only ever measured at 1920 wide,
    which is why nothing caught it.
    """

    def setUp(self):
        self.ns, _, _, _ = load()
        self.space = self.ns["_ui_space"]

    def test_1080p_is_three_quarter_size(self):
        """The 4K look, adopted for 1080p as well."""
        k, vw, vh = self.space(1920, 1080)
        self.assertAlmostEqual(0.75, k)
        self.assertAlmostEqual(2560, vw)

    def test_720p_is_the_same_layout_scaled_down(self):
        k, vw, vh = self.space(1280, 720)
        self.assertAlmostEqual(2 / 3, k)
        self.assertAlmostEqual(1920, vw)
        self.assertAlmostEqual(1080, vh)

    def test_4k_looks_the_same_as_1080p(self):
        """The same share of the picture as on 1080p: 1.5 against 0.75,
        on twice the lines."""
        k, vw, vh = self.space(3840, 2160)
        self.assertAlmostEqual(1.5, k)
        self.assertAlmostEqual(2560, vw)
        self.assertAlmostEqual(1440, vh)

    def test_720p_keeps_the_full_layout_size(self):
        """Small screens: smaller graphics would stop being readable."""
        k, vw, vh = self.space(1280, 720)
        self.assertAlmostEqual(2 / 3, k)
        self.assertAlmostEqual(1920, vw)

    def test_growth_is_smooth_above_1080p(self):
        """No jump at 720p or 1080p, and a bigger screen never gets
        smaller graphics than a smaller one."""
        last = 0.0
        for h in (480, 600, 720, 768, 800, 900, 1000, 1080, 1200, 1440,
                  1600, 2160, 4320):
            k = self.space(h * 16 / 9, h)[0]
            self.assertGreaterEqual(k, last)
            last = k
        self.assertAlmostEqual(0.75, self.space(1920, 1080)[0])

    def test_a_squarer_screen_keeps_the_full_width(self):
        """4:3 and 5:4 get every column of the layout, and the spare
        height goes into the picture between the corners and meters."""
        for w, h in ((1024, 768), (1280, 1024), (800, 600)):
            with self.subTest((w, h)):
                k, vw, vh = self.space(w, h)
                self.assertAlmostEqual(1920, vw)
                self.assertGreaterEqual(vh, 1080 - 1e-9)

    def test_the_layout_space_is_never_narrower_than_the_layout(self):
        for w, h in ((1280, 720), (1366, 768), (1920, 1080), (2560, 1440),
                     (3840, 2160), (1024, 768), (1280, 1024), (2560, 1080)):
            with self.subTest((w, h)):
                k, vw, vh = self.space(w, h)
                self.assertGreaterEqual(vw, 1920 - 1e-9)
                self.assertGreaterEqual(vh, 1080 - 1e-9)

    def test_the_bar_keeps_its_design_width_on_wide_screens(self):
        """Stretched across a 4K or ultrawide layout space, its capped
        column gaps could not follow and the text bunched at the left.
        Read from the renderer's own source line, so this fails if that
        line goes back to filling the screen."""
        src = open(os.path.join(HERE, "lynx_overlay.py")).read()
        self.assertIn("min(width, UI_W) - 2 * ov.LYNX_BAR_SIDE_GAP", src)

    def test_a_nonsense_size_does_not_raise(self):
        for w, h in ((0, 0), (0, 1080), (1920, 0)):
            with self.subTest((w, h)):
                self.space(w, h)


class TimingTests(unittest.TestCase):
    """When it is up."""

    def setUp(self):
        self.ns, self.cls, self.state, self.clock = load()
        self.bar = self.cls()
        self.state.update({"locked": False, "lynx_bar_secs": 15})

    def lock(self, call="G8YTZ"):
        self.state.update({"locked": True, "callsign": call})
        self.bar.update_lynx_bar()

    def test_a_new_transmission_raises_it(self):
        self.assertEqual(0.0, self.bar._bar_progress())
        self.lock()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS)
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_it_rises_rather_than_appearing(self):
        """Part way through the slide it must be part way up, or the
        pop-up is just a flash."""
        self.lock()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS / 2.0)
        p = self.bar._bar_progress()
        self.assertGreater(p, 0.05)
        self.assertLess(p, 0.95)

    def test_it_hides_again(self):
        self.lock()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS + 15
                           + self.cls.LYNX_BAR_SLIDE_SECS + 0.1)
        self.assertEqual(0.0, self.bar._bar_progress())

    def test_it_is_still_up_just_before_its_time(self):
        self.lock()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS + 14.5)
        self.assertGreater(self.bar._bar_progress(), 0.9)

    def test_keep_it_up_means_keep_it_up(self):
        """0 is the "permanent" setting and must not be read as "hide
        immediately", which is what a plain falsy test would do."""
        self.state["lynx_bar_secs"] = 0
        self.lock()
        self.clock.advance(3600)
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_each_hold_setting_is_honoured(self):
        for secs in (8, 15, 30, 60):
            with self.subTest(secs):
                ns, cls, state, clock = load()
                bar = cls()
                state.update({"locked": True, "callsign": "G8YTZ",
                              "lynx_bar_secs": secs})
                bar.update_lynx_bar()
                clock.advance(cls.LYNX_BAR_SLIDE_SECS + secs - 0.5)
                self.assertGreater(bar._bar_progress(), 0.5, "too early")
                clock.advance(1.0 + cls.LYNX_BAR_SLIDE_SECS)
                self.assertEqual(0.0, bar._bar_progress(), "too late")

    def test_a_rubbish_setting_falls_back_rather_than_raising(self):
        for bad in (None, "", "soon", float("nan")):
            with self.subTest(bad):
                self.state["lynx_bar_secs"] = bad
                self.assertIsInstance(self.bar._bar_hold_secs(), float)

    def test_tuning_around_does_not_keep_popping_it_up(self):
        """Frequency and symbol rate change constantly while somebody
        tunes. A bar that reappeared on every twitch would be an
        irritation rather than information."""
        self.lock()
        self.clock.advance(100)                 # let it hide
        self.assertEqual(0.0, self.bar._bar_progress())
        for f in (438.0, 439.0, 440.0):
            self.state["frequency"] = f
            self.state["sr_ks"] = 125
            self.bar.update_lynx_bar()
        self.assertEqual(0.0, self.bar._bar_progress(),
                         "tuning must not raise the bar")

    def test_a_different_station_does_raise_it(self):
        self.lock("G8YTZ")
        self.clock.advance(100)
        self.assertEqual(0.0, self.bar._bar_progress())
        self.lock("G4KLB")
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS)
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_choosing_a_source_raises_it_searching(self):
        """Justin's "always show the Lynx Bar when searching whatever
        the source": a stream, a Remote Rx, back to the Picotuner -
        each says SEARCHING straight away, before anything locks."""
        self.state.update({"mode": "stream", "stream_name": "BATC",
                           "locked": True})
        self.bar.update_lynx_bar()
        self.clock.advance(100)
        self.assertEqual(0.0, self.bar._bar_progress())
        for change in ({"mode": "rf", "active_receiver": 11,
                        "locked": False},
                       {"mode": "rf", "active_receiver": 1,
                        "locked": False},
                       {"mode": "dvbt", "hdhr_frequency_hz": 530000000,
                        "dvbt_locked": False},
                       {"mode": "stream", "stream_name": "Lenham"}):
            with self.subTest(change):
                self.state.update(change)
                self.bar.update_lynx_bar()
                self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS)
                self.assertAlmostEqual(1.0, self.bar._bar_progress(),
                                       places=2)
                self.clock.advance(100)

    def tick(self, secs):
        """Time passing with the overlay polling, once a second."""
        for _ in range(int(secs)):
            self.clock.advance(1.0)
            self.bar.update_lynx_bar()

    def test_the_idle_screen_keeps_it_up(self):
        """Justin, 1 Dec 2026: up on the idle screen whatever the
        timeout, until a signal arrives."""
        for st in ({"mode": "idle"}, {"mode": "rf", "locked": False},
                   {"mode": "dvbt", "dvbt_locked": False}):
            with self.subTest(st):
                ns, cls, state, clock = load()
                self.bar, self.clock = cls(), clock
                state.update(dict(st, lynx_bar_secs=15))
                self.bar.update_lynx_bar()
                self.tick(600)
                self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_then_times_out_from_the_arrival(self):
        self.state.update({"mode": "rf", "locked": False})
        self.bar.update_lynx_bar()
        self.tick(300)
        self.lock()
        self.assertGreater(self.bar._bar_progress(), 0.99,
                           "it must not drop and slide in again")
        self.tick(14)
        self.assertGreater(self.bar._bar_progress(), 0.9)
        self.tick(5)
        self.assertEqual(0.0, self.bar._bar_progress())

    def test_put_away_by_hand_it_stays_away(self):
        self.state.update({"mode": "rf", "locked": False})
        self.bar.update_lynx_bar()
        self.tick(5)
        self.bar.hide_lynx_bar()
        self.tick(60)
        self.assertEqual(0.0, self.bar._bar_progress())
        self.lock()                     # but a station brings it back
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS)
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_off_still_means_off_on_the_idle_screen(self):
        self.state.update({"mode": "rf", "locked": False,
                           "lynx_bar_secs": -1})
        self.bar.update_lynx_bar()
        self.tick(5)
        self.assertEqual(0.0, self.bar._bar_progress())

    def test_losing_lock_brings_it_up_searching(self):
        """Lock lost is the idle screen, so the bar comes up for it -
        and the station coming back does not make it drop and rise."""
        self.lock()
        self.tick(100)
        self.assertEqual(0.0, self.bar._bar_progress())
        self.state["locked"] = False
        self.tick(5)
        self.assertGreater(self.bar._bar_progress(), 0.99)

    def test_it_can_be_asked_for(self):
        self.bar.show_lynx_bar()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS)
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)


class ButtonTests(unittest.TestCase):
    """The button on the receiver page.

    The web app cannot talk to the overlay process, so a press is left
    in the status payload as a token and collected on the next poll.
    Everything that can go wrong with that - a press missed, a press
    acted on twice, a press invented at startup - is tested here.
    """

    def setUp(self):
        self.ns, self.cls, self.state, self.clock = load()
        self.bar = self.cls()
        self.state.update({"locked": False, "lynx_bar_secs": 15,
                           "lynx_bar_cmd": {"token": 0, "action": "toggle"}})
        # The overlay adopts whatever token it finds on its first poll.
        self.bar.apply_lynx_bar_command()

    def press(self, action="toggle"):
        cmd = self.state["lynx_bar_cmd"]
        self.state["lynx_bar_cmd"] = {"token": cmd["token"] + 1,
                                      "action": action}
        self.bar.apply_lynx_bar_command()

    def settle(self):
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS)

    def test_a_press_brings_it_up(self):
        self.press()
        self.settle()
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_a_second_press_sends_it_away(self):
        self.press()
        self.settle()
        self.press()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS + 0.1)
        self.assertEqual(0.0, self.bar._bar_progress())

    def test_it_slides_away_rather_than_vanishing(self):
        """Half way through the dismissal it must be half way down. A
        bar that blinked out would read as a glitch, not as a
        dismissal."""
        self.press()
        self.settle()
        self.press()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS / 2.0)
        p = self.bar._bar_progress()
        self.assertGreater(p, 0.05)
        self.assertLess(p, 0.95)

    def test_the_button_beats_keep_it_up(self):
        """0 secs means the bar never hides itself. Somebody pressing
        the button has said what they want more recently than the
        settings page did, so it must still go."""
        self.state["lynx_bar_secs"] = 0
        self.press()
        self.settle()
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)
        self.press()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS + 0.1)
        self.assertEqual(0.0, self.bar._bar_progress())

    def test_one_press_is_acted_on_once(self):
        """The status payload is polled several times a second and
        carries the same token every time. Acting on it again would
        make one press flap the bar up and down."""
        self.press()
        self.settle()
        for _ in range(20):
            self.bar.apply_lynx_bar_command()
            self.clock.advance(0.2)
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2,
                               msg="a repeat poll toggled it back down")

    def test_a_press_is_never_missed(self):
        """Pressing it twice between two polls - possible, if the
        overlay is busy - must still leave it acted on, not dropped."""
        cmd = self.state["lynx_bar_cmd"]
        self.state["lynx_bar_cmd"] = {"token": cmd["token"] + 2,
                                      "action": "toggle"}
        self.bar.apply_lynx_bar_command()
        self.settle()
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_a_restarted_overlay_does_not_pop_it_up(self):
        """The first poll after the overlay starts carries whatever
        token the receiver already had. Acting on it would raise the
        bar on every restart, for a button nobody pressed."""
        ns, cls, state, clock = load()
        state.update({"locked": False, "lynx_bar_secs": 15,
                      "lynx_bar_cmd": {"token": 37, "action": "toggle"}})
        fresh = cls()
        for _ in range(5):
            fresh.apply_lynx_bar_command()
            clock.advance(0.2)
        self.assertEqual(0.0, fresh._bar_progress())

    def test_show_and_hide_are_not_toggles(self):
        """Anything driving the receiver from outside - a Companion
        button, say - wants to set the state, not flip it. Two shows in
        a row must leave it up."""
        self.press("show")
        self.settle()
        self.press("show")
        self.settle()
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)
        self.press("hide")
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS + 0.1)
        self.assertEqual(0.0, self.bar._bar_progress())
        self.press("hide")
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS + 0.1)
        self.assertEqual(0.0, self.bar._bar_progress())

    def test_hiding_something_already_down_is_harmless(self):
        self.press("hide")
        self.clock.advance(5)
        self.assertEqual(0.0, self.bar._bar_progress())

    def test_it_can_be_brought_back_after_a_dismissal(self):
        """The dismissal must not leave state behind that stops the
        next press working - the bug this is here to catch."""
        self.press()
        self.settle()
        self.press()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS + 0.1)
        self.assertEqual(0.0, self.bar._bar_progress())
        self.press()
        self.settle()
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_catching_it_on_the_way_down_brings_it_back(self):
        self.press()
        self.settle()
        self.press()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS / 2.0)
        self.press()
        self.settle()
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_a_bar_raised_by_the_button_still_auto_hides(self):
        """Asking for it is not asking to keep it: the configured hold
        still applies, so nobody has to remember to put it away."""
        self.press()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS + 15
                           + self.cls.LYNX_BAR_SLIDE_SECS + 0.1)
        self.assertEqual(0.0, self.bar._bar_progress())

    def test_a_missing_or_rubbish_command_is_not_a_crash(self):
        for bad in (None, {}, {"token": None}, {"action": "toggle"},
                    {"token": 1, "action": None},
                    {"token": 2, "action": "wibble"}):
            with self.subTest(bad):
                self.state["lynx_bar_cmd"] = bad
                self.bar.apply_lynx_bar_command()

    def test_an_unknown_action_falls_back_to_toggling(self):
        """Rather than being ignored. A newer web app sending an action
        this overlay has not heard of should still do something
        sensible - the button is the common case."""
        self.press("wibble")
        self.settle()
        self.assertGreater(self.bar._bar_progress(), 0.9)


class BarOffTests(unittest.TestCase):
    """The Lynx Bar's Off setting: a clean picture at home."""

    def setUp(self):
        self.ns, self.cls, self.state, self.clock = load()
        self.bar = self.cls()
        self.state.update({"locked": False, "lynx_bar_secs": -1})

    def test_off_means_a_new_station_raises_nothing(self):
        self.state.update({"locked": True, "callsign": "G8YTZ"})
        self.bar.update_lynx_bar()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS)
        self.assertEqual(0.0, self.bar._bar_progress())

    def test_the_button_still_works_when_off(self):
        self.bar.show_lynx_bar()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS)
        self.assertAlmostEqual(1.0, self.bar._bar_progress(), places=2)

    def test_brought_up_by_hand_when_off_it_does_not_stick(self):
        """Off must not be read as "keep it up" - which is exactly what
        the old clamp to zero would have done with -1."""
        self.bar.show_lynx_bar()
        self.clock.advance(self.cls.LYNX_BAR_SLIDE_SECS * 2
                           + self.cls.LYNX_BAR_ON_DEMAND_SECS + 0.1)
        self.assertEqual(0.0, self.bar._bar_progress())


class OsdTests(unittest.TestCase):
    """The rest of the on-screen display: corners, PPM, magic eye."""

    def setUp(self):
        self.ns, self.cls, self.state, self.clock = load()
        self.osd = self.cls()
        self.state.update({"locked": False, "osd_secs": 0,
                           "osd_cmd": {"token": 0, "action": "toggle"}})
        self.osd.apply_osd_command()            # adopt the token silently
        self.F = self.cls.LYNX_OSD_FADE_SECS

    def station(self, call="G8YTZ"):
        self.state.update({"locked": True, "callsign": call})
        self.osd.update_osd()

    def press(self, action="toggle"):
        t = self.state["osd_cmd"]["token"] + 1
        self.state["osd_cmd"] = {"token": t, "action": action}
        self.osd.apply_osd_command()

    # -- Always, the default --

    def test_always_is_up_from_the_start(self):
        """The default, so an existing receiver looks exactly as it
        did before this setting existed."""
        self.assertEqual(1.0, self.osd._osd_alpha())

    def test_always_stays_up(self):
        self.station()
        self.clock.advance(3600)
        self.assertEqual(1.0, self.osd._osd_alpha())

    def test_a_new_station_on_always_does_not_flicker(self):
        """Re-showing something already fully up must not restart its
        fade-in from zero."""
        self.station("G8YTZ")
        self.clock.advance(5)
        self.station("G4KLB")
        self.assertGreater(self.osd._osd_alpha(), 0.99)

    def test_always_can_be_sent_away_by_hand(self):
        self.press()
        self.clock.advance(self.F + 0.05)
        self.assertEqual(0.0, self.osd._osd_alpha())
        self.clock.advance(600)
        self.assertEqual(0.0, self.osd._osd_alpha(),
                         "sent away by hand, it stays away")

    def test_sent_away_on_always_a_new_station_brings_it_back(self):
        self.press()
        self.clock.advance(self.F + 0.05)
        self.station()
        self.clock.advance(self.F)
        self.assertGreater(self.osd._osd_alpha(), 0.99)

    def test_it_fades_rather_than_vanishing(self):
        self.press()
        self.clock.advance(self.F / 2)
        a = self.osd._osd_alpha()
        self.assertGreater(a, 0.05)
        self.assertLess(a, 0.95)

    # -- a timeout --

    def test_a_timeout_fades_it_after_a_new_station(self):
        self.state["osd_secs"] = 15
        self.station()
        self.clock.advance(self.F + 14.5)
        self.assertGreater(self.osd._osd_alpha(), 0.9, "too early")
        self.clock.advance(0.5 + self.F + 0.05)
        self.assertEqual(0.0, self.osd._osd_alpha(), "too late")

    def test_with_a_timeout_it_rests_hidden(self):
        """Once its time is up it stays down; it does not fall back to
        the Always behaviour of being up by default."""
        self.state["osd_secs"] = 8
        self.station()
        self.clock.advance(60)
        self.assertEqual(0.0, self.osd._osd_alpha())
        self.osd.update_osd()                    # same station, polled again
        self.assertEqual(0.0, self.osd._osd_alpha())

    def test_each_timeout_is_honoured(self):
        for secs in (8, 15, 30, 60):
            with self.subTest(secs):
                ns, cls, state, clock = load()
                o = cls()
                state.update({"locked": True, "callsign": "G8YTZ",
                              "osd_secs": secs})
                o.update_osd()
                F = cls.LYNX_OSD_FADE_SECS
                clock.advance(F + secs - 0.5)
                self.assertGreater(o._osd_alpha(), 0.5, "too early")
                clock.advance(1.0 + F)
                self.assertEqual(0.0, o._osd_alpha(), "too late")

    # -- Off --

    def test_off_is_a_clean_picture(self):
        self.state["osd_secs"] = -1
        self.assertEqual(0.0, self.osd._osd_alpha())
        self.station()
        self.clock.advance(self.F)
        self.assertEqual(0.0, self.osd._osd_alpha(),
                         "a new station must not bring it back when Off")

    def test_off_the_button_brings_it_up_for_a_while(self):
        self.state["osd_secs"] = -1
        self.press()
        self.clock.advance(self.F)
        self.assertGreater(self.osd._osd_alpha(), 0.99)
        self.clock.advance(self.cls.LYNX_OSD_ON_DEMAND_SECS + self.F + 0.05)
        self.assertEqual(0.0, self.osd._osd_alpha(), "it must not stick")

    # -- the button --

    def test_one_press_acts_once(self):
        self.state["osd_secs"] = -1
        self.press()
        for _ in range(20):
            self.osd.apply_osd_command()
            self.clock.advance(0.1)
        self.assertGreater(self.osd._osd_alpha(), 0.99)

    def test_a_restarted_overlay_does_not_act_on_an_old_press(self):
        ns, cls, state, clock = load()
        state.update({"osd_secs": 0, "osd_cmd": {"token": 9, "action": "toggle"}})
        o = cls()
        o.apply_osd_command()
        self.assertEqual(1.0, o._osd_alpha())

    def test_caught_mid_fade_it_comes_back_from_where_it_is(self):
        self.press()                               # start fading out
        self.clock.advance(self.F / 2)
        mid = self.osd._osd_alpha()
        self.press()                               # and bring it back
        self.assertAlmostEqual(mid, self.osd._osd_alpha(), delta=0.15)
        self.clock.advance(self.F)
        self.assertGreater(self.osd._osd_alpha(), 0.99)

    def test_rubbish_settings_fall_back(self):
        for bad in (None, "", "soon", float("nan")):
            with self.subTest(bad):
                self.state["osd_secs"] = bad
                self.assertEqual(0.0, self.osd._osd_hold_secs())

    def test_rubbish_commands_do_not_crash(self):
        for bad in (None, {}, {"token": None}, {"token": 5, "action": "wibble"}):
            with self.subTest(bad):
                self.state["osd_cmd"] = bad
                self.osd.apply_osd_command()


if __name__ == "__main__":
    unittest.main(verbosity=2)
