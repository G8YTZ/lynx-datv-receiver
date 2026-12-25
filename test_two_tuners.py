#!/usr/bin/env python3
"""A USB PicoTuner's two tuners: slave/longmynd_source.py run for real,
against stand-in longmynds that write status and pictures as it does.

Run:  python3 test_two_tuners.py
"""
import json, os, signal, socket, subprocess, sys, tempfile, textwrap, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "slave"))
import remote_common                                            # noqa: E402

FAKE = textwrap.dedent("""\
    #!%s
    import os, socket, sys, time
    a = sys.argv[1:]
    here = os.path.dirname(os.path.abspath(__file__))
    open(os.path.join(here, "runs"), "a").write(" ".join(a) + "\\n")
    how = open(os.path.join(here, "how")).read().strip()
    print("Flow: main", flush=True)
    if how == "crash":
        print("ERROR: made to fail", flush=True); sys.exit(42)
    if how == "silent":
        time.sleep(600)
    def opt(name, n):
        i = a.index(name); return a[i + 1:i + 1 + n]
    out = [("longmynd_main_status", int(opt("-i", 2)[1]), a[-2], a[-1], b"A", "G1AAA")]
    if "--second" in a:
        f, s = opt("--second", 2)
        out.append((opt("--second-status-fifo", 1)[0], int(opt("--second-ts-ip", 2)[1]), f, s, b"B", "G2BBB"))
    fifos = [open(o[0], "w") for o in out]
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        for f, (_, port, freq, sr, mark, call) in zip(fifos, out):
            f.write("$1,4\\n$6,%%s\\n$9,%%d\\n$12,95\\n$13,%%s\\n$18,4\\n" %% (freq, int(sr) * 1000, call)); f.flush()
            tx.sendto((b"G" + mark * 187) * 7, ("127.0.0.1", port))
        time.sleep(0.05)
    """) % sys.executable


def free_ports():
    """A status port whose neighbours, as the source works them out, are free."""
    for p in range(20897, 30000, 200):
        try:
            for q in (p, p - 10, p - 96, p - 106):
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.1", q)); s.close()
            return p
        except OSError:
            continue
    raise RuntimeError("no ports")


class TwoTuners(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lynx-two-")
        self.rs, self.pico = os.path.join(self.d, "rs"), os.path.join(self.d, "pico")
        for x in (self.rs, self.pico):
            os.makedirs(x)
            open(os.path.join(x, "longmynd"), "w").write(FAKE)
            os.chmod(os.path.join(x, "longmynd"), 0o755)
            self.how(x, "work")
        self.port, self.proc = free_ports(), None
        self.rx = {}
        for name, p in (("one", self.port), ("two", self.port - 10), ("q2", self.port - 106), ("ts1", 0), ("ts2", 11190)):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.1", p)); s.settimeout(0.2)
            self.rx[name] = s

    def tearDown(self):
        if self.proc:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
        subprocess.run(["pkill", "-9", "-f", self.d])
        for s in self.rx.values():
            s.close()

    def how(self, where, what):
        open(os.path.join(where, "how"), "w").write(what)

    def runs(self, where):
        try:
            return open(os.path.join(where, "runs")).read().splitlines()
        except OSError:
            return []

    def start(self, second={"freq_khz": 437000, "sr": 1000}, kind="picotuner", quick=True):
        st = os.path.join(self.d, "settings.json")
        json.dump({"v": 1, "freq_khz": 437000, "sr": 333, "name": "USB", "second": second}, open(st, "w"))
        src = open(os.path.join(HERE, "slave", "longmynd_source.py")).read()
        if quick:
            src = src.replace("RESTART_DELAY_SECS = 5.0", "RESTART_DELAY_SECS = 0.3").replace("PAIR_SILENT_SECS = 20.0", "PAIR_SILENT_SECS = 1.5")
        run = os.path.join(self.d, "run.py")
        open(run, "w").write("import sys; sys.path.insert(0, %r)\n" % os.path.join(HERE, "slave") + src)
        self.log = open(os.path.join(self.d, "log"), "w+")
        self.proc = subprocess.Popen(
            [sys.executable, "-u", run, "127.0.0.1", "--freq", "437000", "--sr", "333", "--local", "--key", "k",
             "--settings-file", st, "--status-port", str(self.port), "--interval", "0.1",
             "--video-port", str(self.rx["ts1"].getsockname()[1]), "--tuner-kind", kind, "--longmynd-dir", self.pico],
            env=dict(os.environ, LONGMYND_RS_DIR=self.rs, LYNX_TUNER_CHOSEN="1"),
            stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)

    def wait(self, name, want, secs=10):
        end, last = time.time() + secs, ""
        while time.time() < end:
            try:
                last = self.rx[name].recv(4096).decode("latin-1")
            except socket.timeout:
                continue
            if want in last:
                return last
        self.log.seek(0)
        self.fail(f"{name}: no {want!r}. Last: {last!r}\nLog:\n{self.log.read()}")

    def test_both_report_and_send_their_own_pictures(self):
        self.start()
        self.assertIn("437", self.wait("one", "G1AAA"))
        two = self.wait("two", "G2BBB")
        self.assertIn("TUN picotuner", two)
        self.assertIn("USB 2", two)
        self.assertIn("CFG -", two)
        self.assertIn("$9,1000", self.wait("q2", "$9,"))
        self.assertIn("GAAA", self.wait("ts1", "G"))
        self.assertIn("GBBB", self.wait("ts2", "G"))
        self.assertEqual([], self.runs(self.pico))
        self.assertEqual(1, len(self.runs(self.rs)))

    def test_a_failing_pair_leaves_tuner_1_on_its_usual_driver(self):
        self.how(self.rs, "crash")
        self.start()
        self.wait("two", "TUN second_failed")
        self.wait("one", "G1AAA")
        self.assertEqual(3, len(self.runs(self.rs)))
        self.assertNotIn("--second", self.runs(self.pico)[0])

    def test_unplugging_gives_both_another_chance(self):
        self.how(self.rs, "crash")
        self.start()
        self.wait("two", "TUN second_failed")
        self.wait("one", "G1AAA")
        self.how(self.rs, "work")
        subprocess.run(["pkill", "-9", "-f", os.path.join(self.pico, "longmynd")])
        self.wait("two", "G2BBB")

    def test_a_silent_pair_is_a_failing_one(self):
        self.how(self.rs, "silent")
        self.start()
        self.wait("two", "TUN second_failed", 20)
        self.wait("one", "G1AAA")

    def test_nothing_changes_without_a_second_tuner(self):
        self.start(second=None)
        self.wait("one", "G1AAA")
        self.assertEqual([], self.runs(self.rs))
        with self.assertRaises(socket.timeout):
            self.rx["two"].recv(4096)

    def test_says_why_when_it_cannot(self):
        os.remove(os.path.join(self.rs, "longmynd"))
        self.start()
        self.wait("two", "TUN second_nodriver")
        self.wait("one", "G1AAA")

    def test_a_minitiouner_has_one(self):
        self.start(kind="minitiouner")
        self.wait("two", "TUN second_needs_picotuner")
        self.wait("one", "G1AAA")

    def test_only_sense_is_taken(self):
        ok = remote_common.clean_second
        self.assertEqual({"freq_khz": 437000, "sr": 1000}, ok({"freq_khz": "437000", "sr": 1000}))
        for bad in (None, {}, [], "x", {"freq_khz": 0, "sr": 1}, {"freq_khz": 437, "sr": 1000}, {"freq_khz": 437000, "sr": 0}):
            self.assertIsNone(ok(bad))


if __name__ == "__main__":
    unittest.main(verbosity=2, warnings="ignore")
