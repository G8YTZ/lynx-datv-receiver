#!/usr/bin/env python3
"""Tests for the plug-and-play set-up page (slave/lynx_setup.py).

Run:  python3 test_lynx_setup.py

The one promise that matters is that no path through this leaves a
receiver with neither a working network nor its own set-up Wi-Fi. A
stand-in nmcli plays a site: networks in range, their passwords, and
whether each has internet. The page is asked for over real HTTP.
"""

import http.client
import http.server
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "slave"))
import join_hub                                                 # noqa: E402
import lynx_setup as ls                                         # noqa: E402
import lynx_wifi as lw                                          # noqa: E402

FAKE = r'''#!/usr/bin/env python3
import json, os, sys
W = os.environ["FAKE_WORLD"]
w = json.load(open(W))
a = [x for x in sys.argv[1:]]
opt = {}
while a and a[0].startswith("-"):
    if a[0] == "-t": a.pop(0)
    else: k = a.pop(0); opt[k] = a.pop(0)
esc = lambda s: str(s).replace(":", "\\:")
def done(code=0, err=""):
    json.dump(w, open(W, "w"))
    if err: print(err, file=sys.stderr)
    sys.exit(code)
def props(args):
    return dict(zip(args[::2], args[1::2]))
KEYS = {"ssid": "802-11-wireless.ssid", "wifi-sec.psk": "psk"}
P = w["profiles"]
if a[:2] == ["connection", "show"]:
    rest = a[2:]
    if rest == ["--active"]:
        if w["active"]: print(esc(w["active"]) + ":802-11-wireless:wlan0")
    elif rest:
        for f in opt["-g"].split(","): print(esc(P[rest[0]].get(f, "0" if "priority" in f else "no")))
    else:
        f = opt.get("-f") or opt.get("-g")
        for n in P: print(esc(n) + (":802-11-wireless" if "TYPE" in f else ""))
    done()
if a[:2] == ["connection", "add"]:
    d = {KEYS.get(k, k): v for k, v in props(a[2:]).items()}
    P[d["con-name"]] = d; done()
if a[:2] == ["connection", "modify"]:
    d = {KEYS.get(k, k): v for k, v in props(a[3:]).items()}
    P[a[2]].update(d)
    if "connection.id" in d:
        P[d["connection.id"]] = P.pop(a[2])
        if w["active"] == a[2]: w["active"] = d["connection.id"]
    done()
if a[:2] == ["connection", "delete"]:
    if a[2] not in P: done(10, "unknown connection")
    P.pop(a[2])
    if w["active"] == a[2]: w["active"] = None
    done()
if a[:2] == ["connection", "down"]:
    if w["active"] == a[2]: w["active"] = None
    done()
if a[:2] == ["connection", "up"]:
    p = P.get(a[2]); w["ups"].append(a[2])
    if not p: done(10, "unknown connection")
    w["active"] = None
    if p.get("802-11-wireless.mode") == "ap": w["active"] = a[2]; done()
    net = w["air"].get(p["802-11-wireless.ssid"])
    if net is None or (net.get("hidden") and p.get("802-11-wireless.hidden") != "yes"):
        done(4, "Error: The Wi-Fi network could not be found")
    if net.get("psk", "") != p.get("psk", ""):
        done(4, "Error: Secrets were required, but not provided")
    w["active"] = a[2]; done()
if a[:2] == ["device", "wifi"]:
    if a[2] == "list":
        assert w["active"] != "lynx-setup", "scanned while the set-up Wi-Fi was up"
        for s, n in w["air"].items():
            if not n.get("hidden"): print(f"{esc(s)}:{n.get('sig', 70)}:{n.get('sec', 'WPA2')}")
    done()
if a == ["device"]:
    if w.get("wired"): print("ethernet:connected")
    done()
done()
'''


GOOD, NEWER = (join_hub.read_join_code(join_hub.make_join_code("1.2.3.4", 9930, s * 12))[2]
               for s in (b"a", b"b"))


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        p = lambda n: os.path.join(self.d, n)
        with open(p("nmcli"), "w") as f:
            f.write(FAKE)
        for n in ("systemctl", "pkill", "rfkill", "hostnamectl"):
            with open(p(n), "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
        for n in ("nmcli", "systemctl", "pkill", "rfkill", "hostnamectl"):
            os.chmod(p(n), 0o755)
        self._path = os.environ["PATH"]
        os.environ["PATH"] = self.d + ":" + self._path
        os.environ["FAKE_WORLD"] = self.world_file = p("world.json")
        self.world({"profiles": {}, "active": None, "ups": [], "wired": False, "air": {
            "Home: 2G": {"psk": "correct horse", "sig": 80, "net": True},
            "Neighbour": {"psk": "someone else", "sig": 30, "net": True},
            "Dead router": {"psk": "deadrouter", "net": False},
            "Open": {"sec": "", "net": True},
            "Works": {"sec": "WPA2 802.1X"},
            "Hidden": {"psk": "hiddenpass", "hidden": True, "net": True}}})
        ls.CONF = p("conf")
        lw.CONF = ls.CONF
        with open(ls.CONF, "w") as f:
            f.write('LYNX_HOST=""\nTRANSPORT="srt"\n')
        ls.JOIN_CODE = p("code")
        self.set_code(GOOD)
        ls.STATE, ls.JOIN_STATE, lw.STATE = p("s.json"), p("j.json"), p("w.json")
        ls.BUSY = lw.SETUP_BUSY = p("run/busy")
        lw.HUB_OK, lw.HUB_SEEN = p("hub-ok"), p("hub-seen")
        lw.net_ready = lambda: (True, True)
        lw.hub_udp = lambda: False
        lw.internet_ok = self.internet
        self._sleep, time.sleep = time.sleep, lambda s: None
        ls.REACH_SECS = 0.2
        self._port = ls.HTTP_PORT
        with socket.create_server(("127.0.0.1", 0)) as free:
            ls.HTTP_PORT = free.getsockname()[1]
        self.s = ls.Setup("lynx-rx-ab12")
        self.s.status_until = time.monotonic() + ls.STATUS_SECS     # as if just switched on
        ls.knucker_driver = lambda: True
        self.asked = []
        self.s.joiner.keep_asking = lambda: self.asked.append(1)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ls.handler(self.s))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        time.sleep = self._sleep
        os.environ["PATH"] = self._path
        self.srv.shutdown()
        self.srv.server_close()
        self.s.ap_up, self.s.status_until = False, 0
        self.s.port()
        ls.HTTP_PORT = self._port

    # ---- helpers
    def set_code(self, code):
        with open(ls.JOIN_CODE, "w") as f:
            f.write(code + "\n")

    def world(self, w=None, **kw):
        if w is None:
            with open(self.world_file) as f:
                w = json.load(f)
        w.update(kw)
        with open(self.world_file, "w") as f:
            json.dump(w, f)
        return w

    def internet(self):
        w = self.world()
        p = w["profiles"].get(w["active"] or "", {})
        return bool(w["wired"] or w["air"].get(p.get("802-11-wireless.ssid"), {}).get("net"))

    def ask(self, path="/", host=ls.AP_ADDR, form=None, **head):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)
        body = urllib.parse.urlencode(form) if form is not None else None
        c.request("POST" if form is not None else "GET", path, body, {"Host": host, **head})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read().decode()

    def later(self, secs):
        """As if this much time had passed."""
        for k in ("ap_since", "used_at", "down_since", "net_checked"):
            v = getattr(self.s, k)
            if v:
                setattr(self.s, k, v - secs)

    def set_up(self, **form):
        self.s.tick()
        self.assertTrue(self.s.ap_up)
        r = self.ask("/join", form=form)
        self.s.tick()
        return r

    # ---- the first time
    def test_new_card_offers_its_wifi_at_once(self):
        self.s.tick()
        self.assertEqual(self.world()["active"], "lynx-setup")
        ap = self.world()["profiles"]["lynx-setup"]
        self.assertEqual(ap["802-11-wireless.ssid"], "Lynx-Rx-AB12")
        self.assertEqual(ap["autoconnect"], "no")

    def test_a_phones_question_is_sent_to_the_page(self):
        self.s.tick()
        for host, path in (("connectivitycheck.gstatic.com", "/generate_204"),
                           ("captive.apple.com", "/hotspot-detect.html"),
                           ("www.msftconnecttest.com", "/connecttest.txt")):
            code, head, _ = self.ask(path, host)
            self.assertEqual((code, head["Location"]), (302, "http://4.3.2.1/"))
        self.assertEqual(self.s.used_at, 0, "a phone's own questions are not a person")
        code, _, body = self.ask()
        self.assertEqual(code, 200)
        self.assertIn("Home: 2G", body)
        self.assertNotIn("Works", body)

    def test_joins_and_asks_the_hub(self):
        code, _, body = self.set_up(ssid="Home: 2G", psk="correct horse", town="Crystal Palace", locator="io91xk")
        self.assertEqual(code, 200)
        self.assertNotIn("correct horse", body)
        w = self.world()
        self.assertEqual(w["active"], "lynx-site-1")
        self.assertEqual(w["profiles"]["lynx-site-1"]["connection.autoconnect"], "yes")
        self.assertNotIn(ls.TRYING, w["profiles"])
        self.assertFalse(os.path.exists(ls.BUSY))
        self.assertEqual(lw.conf_value("NAME"), "Crystal Palace")
        self.assertEqual(lw.conf_value("LOCATOR"), "IO91XK")
        self.s.tick()
        self.assertTrue(self.asked)
        with open(ls.CONF) as f:
            self.assertNotIn("correct horse", f.read())

    def test_hidden_and_open(self):
        self.set_up(ssid="", other="Hidden", psk="hiddenpass")
        self.assertEqual(self.world()["active"], "lynx-site-1")
        self.world(active=None)
        self.s.down_since = time.time() - 9999
        self.set_up(ssid="Open", psk="")
        self.assertEqual(self.world()["profiles"]["lynx-site-2"]["802-11-wireless.ssid"], "Open")

    # ---- what goes wrong
    def test_each_failure_brings_the_page_back_and_says_why(self):
        for form, says in (({"ssid": "Home: 2G", "psk": "wrong horse"}, "wasn’t accepted"),
                           ({"ssid": "", "other": "Hoem", "psk": "correct horse"}, "can’t find"),
                           ({"ssid": "Dead router", "psk": "deadrouter"}, "no internet")):
            self.set_up(**form)
            self.assertEqual(self.world()["active"], "lynx-setup", form)
            body = self.ask()[2]
            self.assertIn(says, body)
            self.assertNotIn(form["psk"], body)
            self.assertNotIn(ls.TRYING, self.world()["profiles"])

    def test_bad_entries_never_leave_the_page(self):
        self.s.tick()
        for form in ({"ssid": "Home: 2G", "psk": "short"}, {"psk": "correct horse"},
                     {"ssid": "x" * 33}, {"ssid": "Open", "locator": "nonsense"}):
            code, _, body = self.ask("/join", form=form)
            self.assertIn('class="bad"', body)
            self.assertIsNone(self.s.request)

    def test_a_wrong_new_password_keeps_the_old_one(self):
        self.set_up(ssid="Home: 2G", psk="correct horse")
        self.world(active=None)
        self.s.down_since = time.time() - 9999
        self.set_up(ssid="Home: 2G", psk="wrong horse")
        self.assertEqual(self.world()["profiles"]["lynx-site-1"]["psk"], "correct horse")
        self.later(9999)
        self.s.tick()
        self.assertEqual(self.world()["active"], "lynx-site-1")

    def test_new_password_reaches_the_hubs_profile_too(self):
        w = self.world()
        w["profiles"]["lynx-wifi-1"] = {"802-11-wireless.ssid": "Home: 2G", "psk": "last years"}
        self.world(w)
        self.s.down_since = time.time() - 9999
        self.set_up(ssid="Home: 2G", psk="correct horse")
        self.assertEqual(self.world()["profiles"]["lynx-wifi-1"]["psk"], "correct horse")

    # ---- no one-way streets
    def test_power_cut_with_a_slow_router(self):
        self.set_up(ssid="Home: 2G", psk="correct horse")
        home = self.world()["air"].pop("Home: 2G")
        w = self.world(active=None)
        w["air"].pop("Home: 2G")
        self.world(w)
        self.s = ls.Setup("lynx-rx-ab12")               # it starts again
        self.s.joiner.keep_asking = lambda: None
        self.s.tick()
        self.assertFalse(self.s.ap_up, "a known network gets its chance first")
        self.later(ls.NO_LINK_SECS + 1)
        self.s.tick()
        self.assertTrue(self.s.ap_up, "the set-up page comes back by itself")
        self.later(ls.AP_RETRY_SECS + 1)
        self.s.tick()
        self.assertTrue(self.s.ap_up, "still no router: still a way in")
        w = self.world()
        w["air"]["Home: 2G"] = home
        self.world(w)
        self.later(ls.AP_RETRY_SECS + 1)
        self.s.tick()
        self.assertEqual(self.world()["active"], "lynx-site-1", "back by itself, no visit")

    def test_someone_on_the_page_is_not_cut_off(self):
        self.set_up(ssid="Dead router", psk="deadrouter")
        self.later(ls.AP_RETRY_SECS + 1)
        self.ask()
        n = len(self.world()["ups"])
        self.s.tick()
        self.assertEqual(len(self.world()["ups"]), n)
        self.later(ls.HOLD_MAX_SECS)                    # but a phone left on it can't block it for ever
        self.ask()
        self.s.tick()
        self.assertGreater(len(self.world()["ups"]), n)

    def test_no_internet_for_ten_minutes(self):
        self.set_up(ssid="Home: 2G", psk="correct horse")
        w = self.world()
        w["air"]["Home: 2G"]["net"] = False
        self.world(w)
        self.later(61)
        self.s.tick()
        self.assertFalse(self.s.ap_up)
        self.later(ls.NO_NET_SECS + 1)
        self.s.tick()
        self.assertTrue(self.s.ap_up)

    def test_a_cable_ends_it(self):
        self.s.tick()
        self.world(wired=True)
        self.s.tick()
        self.assertFalse(self.s.ap_up)
        self.s.tick()
        self.assertTrue(self.asked)

    def test_a_new_card_asks_for_the_code(self):
        os.remove(ls.JOIN_CODE)
        self.s.tick()
        self.assertIn("Enigma code", self.ask()[2])
        f = {"ssid": "Home: 2G", "psk": "correct horse"}
        for bad in ({}, {"code": GOOD[:9] + ("A" if GOOD[9] != "A" else "B") + GOOD[10:]}, {"code": "?"}):
            self.assertIn('class="bad"', self.ask("/join", form={**f, **bad})[2])
        typed = " \n -".join(GOOD[i:i + 5] for i in range(0, len(GOOD), 5)).lower()
        self.ask("/join", form={**f, "code": typed})
        self.s.tick()
        self.assertEqual(self.world()["active"], "lynx-site-1")
        self.assertEqual(ls.join_code(), GOOD)
        self.assertEqual(stat.S_IMODE(os.stat(ls.JOIN_CODE).st_mode), 0o600)

    def test_a_changed_joining_code_brings_the_page_back(self):
        self.s.tick()
        self.assertNotIn("You were sent it", self.ask()[2], "asked once, not every time")
        self.ask("/join", form={"ssid": "Home: 2G", "psk": "correct horse"})
        self.s.tick()
        self.s.joiner.wrong_code = True
        self.s.tick()
        self.assertTrue(self.s.ap_up)
        self.assertIn("Enigma code needed", self.ask()[2])
        self.assertIn('class="bad"', self.ask("/join", form={"just_code": "1", "code": "?"})[2])
        self.ask("/join", form={"just_code": "1", "code": NEWER})
        self.s.tick()
        self.assertEqual(self.world()["active"], "lynx-site-1")
        self.assertEqual(ls.join_code(), NEWER)

    def test_a_hub_that_never_answers_brings_the_page_back(self):
        self.set_up(ssid="Home: 2G", psk="correct horse")
        self.s.tick()
        def silence(secs):                      # as if it had asked for this long
            self.s.joiner._quiet += secs
            self.s.tick()
        silence(ls.NO_HUB_SECS - 60)
        self.assertFalse(self.s.ap_up)
        with open(lw.HUB_SEEN, "w") as f:
            f.write("1\n")
        silence(ls.NO_HUB_SECS)
        self.assertFalse(self.s.ap_up, "the hub had just answered")
        silence(ls.NO_HUB_SECS + 1)
        self.assertTrue(self.s.ap_up)
        self.assertIn("hub hasn’t answered", self.ask()[2])
        # Nobody comes: it goes back to asking, then the page again.
        self.later(ls.HOLD_MAX_SECS)
        n = len(self.asked)
        self.s.tick()
        self.s.tick()
        self.assertFalse(self.s.ap_up)
        self.assertGreater(len(self.asked), n)
        silence(ls.NO_HUB_AGAIN_SECS + 1)
        self.assertTrue(self.s.ap_up)
        # Someone does, with a new code and no Wi-Fi password to type again.
        self.ask("/join", form={"just_code": "1", "code": NEWER})
        self.s.tick()
        self.assertEqual((self.world()["active"], ls.join_code()), ("lynx-site-1", NEWER))
        silence(ls.NO_HUB_AGAIN_SECS + 1)
        self.assertFalse(self.s.ap_up, "a new code gets the full time")

    def test_no_answer_over_a_cable(self):
        self.world(wired=True)
        self.s.tick()
        self.s.tick()
        self.s.joiner._quiet = ls.NO_HUB_SECS + 1
        self.s.tick()
        self.assertTrue(self.s.ap_up)
        self.later(ls.HOLD_MAX_SECS)
        self.s.tick()
        self.assertFalse(self.s.ap_up, "asking again")

    def test_a_refusal_is_an_answer(self):
        j = ls.Joiner()
        j.quiet()
        j._quiet, j.refused = 9999, True
        self.assertEqual(j.quiet(), 0)

    def test_a_new_code_stops_the_old_request(self):
        j = ls.Joiner()
        j.proc = p = ls.subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
        j.stop()
        self.assertIsNotNone(p.poll())
        self.assertIsNone(j.proc)

    def test_a_code_with_a_private_address_is_refused(self):
        self.s.tick()
        for ip in ("10.0.3.1", "192.168.0.10", "172.17.0.2", "127.0.0.1", "100.64.0.1", "0.0.0.0", "224.0.0.1"):
            r = self.ask("/join", form={"just_code": "1", "code": join_hub.make_join_code(ip, 9930, b"a" * 12)})
            self.assertIn("private address", r[2], ip)
        self.assertIsNone(self.s.request)

    def test_the_code_can_be_changed_until_it_has_joined(self):
        self.s.tick()
        self.assertIn("Change the Enigma code", self.ask()[2])
        ls.set_conf({"HUB_NAME": "rx-test"})
        self.assertNotIn("Enigma code", self.ask()[2])

    def test_a_cable_and_no_code_still_has_a_way_in(self):
        os.remove(ls.JOIN_CODE)
        self.world(wired=True)
        self.s.joiner = ls.Joiner()
        self.s.tick()
        self.assertTrue(self.s.ap_up)
        self.s.tick()
        self.assertTrue(self.s.ap_up)

    # ---- who may use it
    def test_settings_only_from_its_own_wifi(self):
        self.s.tick()
        f = {"ssid": "Open"}
        self.assertEqual(self.ask("/join", host="evil.example", form=f)[0], 403)
        self.assertEqual(self.ask("/join", form=f, Origin="http://evil.example")[0], 403)
        self.assertIsNone(self.s.request)
        self.ask("/join", form={"ssid": "Home: 2G", "psk": "correct horse"})
        self.s.tick()
        self.assertEqual(self.ask("/join", form=f)[0], 403, "not from the site's network")
        self.assertNotIn("<form", self.ask(host="lynx-rx-ab12.local")[2])

    def test_names_are_escaped(self):
        w = self.world()
        w["air"]['<script>x</script>"'] = {"net": True}
        self.world(w)
        self.s.tick()
        self.assertNotIn("<script>x", self.ask()[2])

    # ---- the status page, and when it closes
    LAN = "192.168.1.20"

    def reachable(self):
        try:
            socket.create_connection(("127.0.0.1", ls.HTTP_PORT), timeout=2).close()
            return True
        except OSError:
            return False

    def on_hub(self, **st):
        ls.set_conf({"HUB_NAME": "rx-test"})
        self.world(wired=True)
        d = dict(locked=True, callsign="G8YTZ", frequency_khz=437000, mer_db=21.4, snr_db=None, freq=437000,
                 sr=333, units="kHz", hub=True, linked=True, streaming=True, dbm=-61, fault="")
        d.update(st)
        was = ls.oled.read_status
        ls.oled.read_status = lambda *a: d
        self.addCleanup(setattr, ls.oled, "read_status", was)

    def test_it_shows_what_the_display_does(self):
        self.on_hub()
        r = self.ask(host=self.LAN)
        for t in ("437.000 MHz, 333 kHz", "G8YTZ", "MER 21.4 dB", "-61 dBm", "STREAMING", "closes in 3 h 59 min"):
            self.assertIn(t, r[2])
        self.on_hub(locked=False, streaming=False)
        self.assertIn("NO SIGNAL", self.ask(host=self.LAN)[2])
        self.on_hub(fault="No tuner <b>")
        self.assertIn("No tuner &lt;b&gt;", self.ask(host=self.LAN)[2])

    def test_nothing_from_the_air_is_trusted(self):
        for bad in ("<script>alert(1)</script>", '"><img src=x onerror=alert(1)>', "\x00\u202e<b>", "&lt;", 7, ["<i>"]):
            self.on_hub(callsign=bad, mer_db="<b>9</b>", dbm="<b>", sr="<u>", frequency_khz="<s>", freq=None)
            code, _, body = self.ask(host=self.LAN)
            self.assertEqual(code, 200)
            for t in ("<script", "<img", "<b>9", "<b><", "<u>", "<s>", "<i>"):
                self.assertNotIn(t, body)

    def test_no_secrets_on_it(self):
        self.on_hub()
        ls.set_conf({"SRT_PASSPHRASE": "sesame-sesame", "HUB_KEY": "sesame-sesame", "LYNX_HOST": "203.0.113.9"})
        body = self.ask(host=self.LAN)[2]
        for t in (GOOD, "sesame", "203.0.113.9", "<form", "<script"):
            self.assertNotIn(t, body)

    def test_not_through_another_website(self):
        self.on_hub()
        self.assertEqual(self.ask(host="evil.example")[0], 403)
        self.assertEqual(self.ask(host="LYNX-RX-AB12.local")[0], 200)
        self.assertEqual(self.ask("/x", host=self.LAN)[0], 404)

    def test_it_closes_after_four_hours(self):
        self.on_hub()
        self.s.tick()
        self.assertTrue(self.reachable())
        self.s.status_until = time.monotonic() - 1
        self.s.tick()
        self.assertFalse(self.reachable())
        self.s.tick()
        self.assertFalse(self.reachable())

    def test_an_update_does_not_open_it_again(self):
        """Four hours from the Pi starting, not from this program starting."""
        self.assertEqual(ls.Setup("x").status_until, ls.STATUS_SECS)

    def test_the_setup_page_always_opens(self):
        self.s.status_until = 0
        for _ in range(5):
            self.s.start_ap()
            self.assertTrue(self.reachable())
            self.s.stop_ap()
            self.s.port()
            self.assertFalse(self.reachable())
        self.s.start_ap()
        self.ask("/join", form={"ssid": "Home: 2G", "psk": "correct horse"})
        self.s.tick()
        self.assertFalse(self.s.ap_up)
        self.assertGreater(self.s.status_left(), ls.STATUS_SECS - 60, "four hours more, to see it work")

    def test_a_taken_port_is_tried_again(self):
        hog = socket.create_server(("", ls.HTTP_PORT))
        self.s.tick()
        self.assertIsNone(self.s.web)
        hog.close()
        self.s.tick()
        self.assertTrue(self.reachable())

    # ---- beside lynx_wifi.py
    def test_lynx_wifi_never_sees_the_setup_wifi(self):
        self.s.tick()
        self.assertIsNone(lw.active_wifi())
        self.assertEqual(lw.wifi_profiles(), {})

    def test_lynx_wifi_waits_while_it_is_busy(self):
        with open(ls.CONF, "a") as f:
            f.write('HUB_NAME="rx-x"\n')
        self.s.tick()
        was, lw.track_proven = lw.track_proven, lambda st: self.fail("used the radio")
        try:
            self.assertEqual(lw.main(), 0)
        finally:
            lw.track_proven = was


class IdentityTest(unittest.TestCase):
    def test_same_request_after_a_power_cut(self):
        p = os.path.join(tempfile.mkdtemp(), "join.json")
        a, b = join_hub.identity(p), join_hub.identity(p)
        self.assertEqual(a, b)
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertNotEqual(join_hub.identity()[0], join_hub.identity()[0])


if __name__ == "__main__":
    unittest.main(verbosity=1)
