#!/usr/bin/env python3
"""The plug-and-play Remote Rx: its own set-up page, and asking to join.

On a card made by slave/card/build-card.sh this runs all the time, as root
(lynx-setup.service). The person at the site needs a phone and nothing else:

1. No Wi-Fi it knows works: it puts up its own, "Lynx-Rx-AB12", open, and
   any phone that joins it is shown the set-up page (a captive portal, also
   at http://4.3.2.1). They pick their Wi-Fi and type its password.
2. It joins that Wi-Fi. If it can't, its own Wi-Fi comes back and the page
   says why.
3. On the internet but not on a hub yet, it asks the hub to join
   (join_hub.py) and waits, for as long as it takes, for someone to press
   Approve on the hub's page. From then on lynx-slave and lynx-wifi run it
   like any other Remote Rx.

No one-way streets (Justin, 22 Dec 2026): step 1 isn't only for the first
time. Whenever no known network works, or the hub it was sent to never
answers, the set-up page comes back by itself. While it is up the known networks are tried again every few
minutes, because the usual cause is a router slower to start than the Pi.

The Wi-Fi password goes into NetworkManager on this card and nowhere else:
not to the hub, not to a log, not to the page again.

On the site's own network there is a page to look at, with nothing to press:
what the small display shows. It closes four hours after switching on, or
after the set-up page joined a network, and then nothing listens (Justin, 27
Dec 2026). Switching the receiver off and on opens it again.

Who does what: lynx_wifi.py moves between networks that connect but don't
reach the hub. This steps in when nothing connects at all, or nothing has
reached the internet for ten minutes. While it does, BUSY is fresh and
lynx_wifi.py leaves the radio alone.

Standard library only, NetworkManager only.
"""

import argparse
import html
import http.server
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True     # runs as root, in a checkout that must stay the user's (see updater.py)
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
import join_hub                                                 # noqa: E402
import lynx_wifi                                                # noqa: E402
try:
    import oled                                                 # noqa: E402
except Exception as e:                  # a display is optional; the set-up page is not
    oled = None
    print(f"display: {type(e).__name__}: {e}", flush=True)

CONF = join_hub.CONF
STATE = "/var/lib/lynx-setup/state.json"
JOIN_STATE = "/var/lib/lynx-setup/join.json"    # the waiting request, kept through a power cut
UPDATE_STATE = "/var/lib/lynx-slave/update.json"
BUSY = lynx_wifi.SETUP_BUSY
AP = lynx_wifi.SETUP_PROFILE
TRYING = "lynx-site-new"
SITE = "lynx-site-"
JOIN_CODE = "/etc/lynx-join-code"         # the members' joining code: it says which hub, too

# Not a private address on purpose: newer Android phones take a name that
# resolves to a private one as "no internet" and never open the page.
AP_ADDR = "4.3.2.1"
HTTP_PORT = 80

TICK = 3
STATUS_SECS = 4 * 3600    # how long the status page stays open on the site's network
NO_LINK_SECS = 120        # known networks, none connected: then the set-up page
NO_NET_SECS = 600         # connected, but no internet and no hub
AP_RETRY_SECS = 180       # the page is up: how often the known networks are tried again
AP_RESCAN_SECS = 600      # the same with no known network: only to refresh the list
HOLD_SECS = 300           # not while someone used the page this recently...
HOLD_MAX_SECS = 1200      # ...but not put off for ever by a phone left on it
REACH_SECS = 40           # joined: time to get to the internet
NO_HUB_SECS = 600         # on the internet, asking, and the hub never answers: the page again...
NO_HUB_AGAIN_SECS = 120   # ...and asking for this long between pages, until it does
REFUSED_SECS = 3600       # refused on the hub's page: ask again after this

lock = threading.Lock()


def log(msg):
    print(msg, flush=True)


def run(*cmd, timeout=60):
    """(ok, output), never raising: nobody is here to restart us."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return r.returncode == 0, (r.stderr.strip() or r.stdout.strip())


def load(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save(path, d):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def set_conf(new):
    lines, _ = join_hub.read_conf(CONF)
    join_hub.write_conf(CONF, join_hub.with_settings(lines, new), backup=False)


# ---------------------------------------------------------------- first start
def short_id():
    """Four characters that stay with this Pi: the end of its serial number."""
    for path in ("/proc/device-tree/serial-number", "/sys/class/net/wlan0/address"):
        try:
            with open(path) as f:
                s = re.sub(r"[^0-9a-f]", "", f.read().lower())
            if len(s) >= 4:
                return s[-4:]
        except OSError:
            pass
    st = load(STATE)
    if not st.get("id"):
        st["id"] = secrets.token_hex(2)
        save(STATE, st)
    return st["id"]


def first_start():
    """What must differ on every card, so can't be in the image."""
    want = f"lynx-rx-{short_id()}"
    if socket.gethostname() == "lynx-rx":
        run("hostnamectl", "set-hostname", want)
        try:
            with open("/etc/hosts") as f:
                hosts = f.read()
            with open("/etc/hosts", "w") as f:
                f.write(re.sub(r"(?m)^(127\.0\.1\.1\s+).*$", rf"\g<1>{want}", hosts))
        except OSError as e:
            log(f"/etc/hosts: {e}")
        run("systemctl", "try-restart", "avahi-daemon")
        log(f"this receiver is {want}")
    if not lynx_wifi.conf_value("KEY"):
        set_conf({"KEY": secrets.token_hex(16)})
    # An earlier version of this left root's files where the user's updater
    # writes, which stopped every Update.
    cache = os.path.join(HERE, "__pycache__")
    if os.path.isdir(cache) and os.stat(cache).st_uid != os.stat(HERE).st_uid:
        shutil.rmtree(cache, ignore_errors=True)
    ssh_key()
    # Raspberry Pi OS keeps Wi-Fi blocked until a country is set; the card's
    # cmdline.txt sets one.
    run("rfkill", "unblock", "wifi")
    run("nmcli", "radio", "wifi", "on")
    return want


def join_code():
    try:
        with open(JOIN_CODE) as f:
            return f.read().strip()
    except OSError:
        return ""


def keep_code(code):
    tmp = JOIN_CODE + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(code + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, JOIN_CODE)


def ssh_key(src="/boot/firmware/authorized_keys", home="/home/pi"):
    """A way in for whoever looks after it: the card has no password and SSH
    is off, unless a public key is put on its boot partition (which any
    computer can read) as a file called authorized_keys."""
    try:
        with open(src) as f:
            keys = f.read()
    except OSError:
        return
    if "ssh-" not in keys and "ecdsa-" not in keys:
        return
    run("install", "-d", "-o", "pi", "-g", "pi", "-m", "700", f"{home}/.ssh")
    run("install", "-o", "pi", "-g", "pi", "-m", "600", src, f"{home}/.ssh/authorized_keys")
    run("sh", "-c", "umask 337; echo 'pi ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/lynx-ssh")
    run("systemctl", "enable", "--now", "ssh")
    log("SSH is on, for the key on the card")


KNUCKER = "/home/pi/knucker/CombiTunerExpress"
KNUCKER_URL = ("https://raw.githubusercontent.com/BritishAmateurTelevisionClub/"
               "ryde-build/master/configs/dvbt/CombiTunerExpress")


def knucker_driver():
    """The Knucker's driver is the BATC's own closed binary, so it isn't in
    an image anyone can download: it is fetched from them the first time a
    Knucker is found plugged in. True when there is nothing left to do."""
    if os.path.exists(KNUCKER):
        return True
    ok, kind = run(sys.executable, os.path.join(HERE, "detect_tuner.py"))
    if kind != "knucker":
        return True
    log("a Knucker is plugged in: fetching its driver")
    tmp = KNUCKER + ".tmp"
    run("install", "-d", "-o", "pi", "-g", "pi", os.path.dirname(KNUCKER))
    ok, out = run("curl", "-fsSL", "--max-time", "120", "-o", tmp, KNUCKER_URL, timeout=150)
    try:
        with open(tmp, "rb") as f:
            ok = ok and f.read(4) == b"\x7fELF"
    except OSError:
        ok = False
    if not ok:
        log(f"couldn't fetch the Knucker's driver, trying again later: {out}")
        return False
    os.chmod(tmp, 0o755)
    os.replace(tmp, KNUCKER)
    if lynx_wifi.conf_value("HUB_NAME"):
        run("systemctl", "restart", "lynx-slave")
    return True


# ---------------------------------------------------------------- the Wi-Fi
def known():
    """Networks this receiver has been given: profile -> {ssid, priority}."""
    return {n: p for n, p in lynx_wifi.wifi_profiles().items() if n != TRYING}


def scan(tries=3):
    """Networks in range, strongest first. The Zero 2 W only sees 2.4 GHz.
    Tried again if there are none: the radio may have only just started."""
    run("nmcli", "device", "wifi", "rescan")
    time.sleep(6)
    best = {}
    for line in lynx_wifi.nmcli("-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                                "--rescan", "no").splitlines():
        f = lynx_wifi.split(line)
        if len(f) < 3 or not f[0] or f[0].startswith("Lynx-Rx-"):
            continue
        sig = int(f[1]) if f[1].isdigit() else 0
        if f[0] not in best or sig > best[f[0]]["signal"]:
            best[f[0]] = {"ssid": f[0], "signal": sig, "security": f[2]}
    if not best and tries > 1:
        return scan(tries - 1)
    return sorted(best.values(), key=lambda n: -n["signal"])


def linked():
    return bool(lynx_wifi.active_wifi()) or lynx_wifi.wired_up()


def reaches():
    """The internet, or the hub: either will do (a hub on the same network
    needs no internet, and some networks block what internet_ok tries)."""
    return lynx_wifi.now_ok() or lynx_wifi.internet_ok() or lynx_wifi.hub_udp()


def wait_reaches(secs):
    end = time.time() + secs
    while time.time() < end:
        busy(True)
        if lynx_wifi.internet_ok() or lynx_wifi.hub_udp():
            return True
        time.sleep(3)
    return False


def busy(on):
    try:
        if on:
            os.makedirs(os.path.dirname(BUSY), exist_ok=True)
            with open(BUSY, "w") as f:
                f.write(f"{time.time():.0f}\n")
        elif os.path.exists(BUSY):
            os.remove(BUSY)
    except OSError:
        pass


LED_DIRS = ("/sys/class/leds/ACT", "/sys/class/leds/led0")
FLASH = {"set-up": (500, 500), "streaming": (80, 80), "no tuner": (80, 1900)}     # ms on, ms off


def led(how):
    """The Pi's green light, the only one a Zero 2 W has: "set-up" blinks
    evenly (its page is up), "heartbeat" beats (waiting for Approve),
    "default-on" is on (hub reached, no signal), "streaming" flashes fast
    (locked, and the picture is going to the hub), "no tuner" is a short
    flash every two seconds."""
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


def led_on_hub(st):
    """Which of them, once the hub is reached. st is the receiver's own
    status, None if it isn't saying (or an older one, that never did)."""
    st = st or {}
    return "no tuner" if st.get("fault") else "streaming" if st.get("streaming") else "default-on"


class Setup:
    def __init__(self, name):
        self.name = name                        # lynx-rx-ab12
        self.ap_ssid = "Lynx-Rx-" + name[-4:].upper()
        self.ap_up = False
        self.ap_since = 0
        self.used_at = 0                        # someone used the page
        self.networks = []
        self.request = None                     # what the page sent
        self.message = None                     # the last try's result, for the page
        self.down_since = None
        self.net_checked = 0
        self.net_ok = False
        self.joiner = Joiner()
        self.no_hub = False                     # the page came back because the hub never answered
        self.driver_at = 0                      # when to look for a Knucker next
        # In seconds since the Pi started, so that an Update (it restarts this)
        # or the clock being set doesn't open the page again.
        self.status_until = STATUS_SECS
        self.web = None                         # the pages' server, while there is one
        self.named = None                       # the .local name: on, off, not looked at yet

    # -------------------------------------------------- the port
    def status_left(self):
        return max(0, self.status_until - time.monotonic())

    def port(self):
        """Open while the set-up Wi-Fi is up, always: it is the only way in.
        Otherwise for as long as the status page has. Tried again every tick."""
        want = self.ap_up or self.status_left() > 0
        if want and not self.web:
            try:
                web = http.server.ThreadingHTTPServer(("", HTTP_PORT), handler(self))
            except OSError as e:
                log(f"the page can't start: {e}")
                return
            web.daemon_threads = True
            threading.Thread(target=web.serve_forever, daemon=True).start()
            self.web = web
        elif self.web and not want:
            web, self.web = self.web, None
            web.shutdown()
            web.server_close()
            log("the status page has closed: nothing listens on the site's network now")
        if want != self.named:
            # The .local name goes with it, unless somebody has SSH and needs it.
            if want or not run("systemctl", "is-enabled", "--quiet", "ssh")[0]:
                run("systemctl", "start" if want else "stop", "avahi-daemon.socket", "avahi-daemon.service")
            self.named = want

    # -------------------------------------------------- its own Wi-Fi
    def start_ap(self):
        busy(True)
        if AP not in lynx_wifi.nmcli("-g", "NAME", "connection", "show").splitlines():
            ok, out = run("nmcli", "connection", "add", "type", "wifi", "ifname", "*", "con-name", AP,
                          "autoconnect", "no", "ssid", self.ap_ssid, "802-11-wireless.mode", "ap",
                          "802-11-wireless.band", "bg", "ipv4.method", "shared",
                          "ipv4.addresses", f"{AP_ADDR}/24", "ipv6.method", "disabled")
            if not ok:
                log(f"couldn't make the set-up Wi-Fi: {out}")
        ok, out = run("nmcli", "-w", "40", "connection", "up", AP, timeout=60)
        self.ap_up, self.ap_since, self.used_at = ok, time.time(), 0
        self.port()
        self.down_since = None
        log(f"set-up Wi-Fi {self.ap_ssid} is up: http://{AP_ADDR}" if ok
            else f"the set-up Wi-Fi didn't start: {out}")
        if not ok:
            busy(False)
            self.down_since = time.time()       # NetworkManager may still find a known one
        return ok

    def stop_ap(self):
        busy(True)
        self.ap_up = False
        run("nmcli", "connection", "down", AP)

    def held(self):
        now = time.time()
        return now - self.used_at < HOLD_SECS and now - self.ap_since < HOLD_MAX_SECS

    # -------------------------------------------------- joining a network
    def try_known(self):
        """The set-up page is up and nobody is using it: is a known network
        back? The page is away for some seconds, or up to a minute for each
        known network in range."""
        self.stop_ap()
        if lynx_wifi.wired_up() and join_code() and wait_reaches(REACH_SECS):
            self.message = None
            self.done()
            return True
        self.networks = scan() or self.networks
        profiles = known()
        here = {n["ssid"] for n in self.networks}
        last = lynx_wifi.load_state().get("last_good")
        for n in sorted(profiles, key=lambda n: (n != last, -profiles[n]["priority"], n)):
            hidden = lynx_wifi.nmcli("-g", "802-11-wireless.hidden", "connection", "show", n).strip() == "yes"
            if profiles[n]["ssid"] not in here and not hidden:
                continue
            busy(True)
            ok, out = lynx_wifi.join({}, n, profiles[n]["ssid"])
            if ok and wait_reaches(REACH_SECS):
                log(f"back on '{profiles[n]['ssid']}'")
                self.message = None
                self.done()
                return True
            log(f"'{profiles[n]['ssid']}': " + ("joined, but no internet" if ok else out))
        if (self.message or {}).get("result") == "nohub":
            self.message = None                 # not the trouble any more
        self.start_ap()
        return False

    def try_site(self, r):
        """The network typed on the page. In a profile of its own until it has
        worked, so a slip never spoils one that did."""
        ssid = r["ssid"]
        log(f"trying '{ssid}' from the set-up page")
        time.sleep(3)                           # let the page's answer get to the phone
        self.stop_ap()
        found = {n["ssid"]: n for n in scan()}
        if found:
            self.networks = list(found.values())
        run("nmcli", "connection", "delete", TRYING)
        cmd = ["nmcli", "connection", "add", "type", "wifi", "ifname", "*", "con-name", TRYING,
               "autoconnect", "no", "ssid", ssid]
        if ssid not in found:
            cmd += ["802-11-wireless.hidden", "yes"]
        if r["psk"]:
            sec = found.get(ssid, {}).get("security", "")
            sae = "WPA3" in sec and "WPA2" not in sec
            cmd += ["wifi-sec.key-mgmt", "sae" if sae else "wpa-psk", "wifi-sec.psk", r["psk"]]
        ok, out = run(*cmd)
        result, st = "nojoin", {}
        if ok:
            busy(True)
            ok, out = lynx_wifi.join(st, TRYING, ssid)
        if ok:
            result = "ok" if wait_reaches(REACH_SECS) else "nonet"
        elif st.get("auth", {}).get(ssid) == "failed":
            result = "password"
        if ssid not in found and result in ("password", "nojoin"):
            result = "notfound"
        log(f"'{ssid}': {result}" + ("" if ok else f" ({out})"))
        if result in ("ok", "nonet"):
            self.keep(ssid, r["psk"])
        else:
            run("nmcli", "connection", "delete", TRYING)
        self.message = None if result == "ok" else {"ssid": ssid, "result": result}
        if result == "ok":
            self.status_until = time.monotonic() + STATUS_SECS      # someone is there: let them see it work
            self.done()
        else:
            self.start_ap()

    def keep(self, ssid, psk):
        """It joined: it takes the place of any other profile for this network."""
        for n, p in known().items():
            if p["ssid"] != ssid:
                continue
            if n.startswith(SITE):
                run("nmcli", "connection", "delete", n)
            elif psk:                           # the hub's page made this one: same network, new password
                run("nmcli", "connection", "modify", n, "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", psk)
        have = known()
        name = next(f"{SITE}{i}" for i in range(1, 100) if f"{SITE}{i}" not in have)
        run("nmcli", "connection", "modify", TRYING, "connection.id", name,
            "connection.autoconnect", "yes", "connection.autoconnect-priority", "60")

    def done(self):
        self.down_since = None
        self.net_ok, self.net_checked = True, time.time()
        busy(False)

    # -------------------------------------------------- once a tick
    def tick(self):
        now = time.time()
        self.port()
        if self.ap_up:
            busy(True)
            led("set-up")
            with lock:
                r, self.request = self.request, None
            if r:
                if r["code"]:
                    keep_code(r["code"])
                    self.joiner.stop()          # it was asking with the old one
                    self.no_hub = False
                if r["about"]:
                    set_conf(r["about"])
                if r["ssid"]:
                    self.try_site(r)
                else:                           # only the joining code: back to the Wi-Fi it has
                    time.sleep(3)
                    self.message = None
                    self.try_known()
            elif lynx_wifi.wired_up() and join_code() and not self.message:
                log("a network cable: the set-up Wi-Fi isn't needed")
                self.stop_ap()
                self.done()
            elif not self.held() and now - self.ap_since > (AP_RETRY_SECS if known() else AP_RESCAN_SECS):
                self.try_known()
            return
        up = linked()
        if up and now - self.net_checked > (20 if not self.net_ok else 60):
            self.net_ok, self.net_checked = reaches(), now
        if up and self.net_ok:
            self.down_since = None
            joined = bool(lynx_wifi.conf_value("HUB_NAME"))
            led(led_on_hub(oled and oled.read_status()) if joined and lynx_wifi.now_ok() else "heartbeat")
            if not joined:
                self.joiner.keep_asking()
                if self.joiner.wrong_code:      # only a person can put that right
                    self.joiner.wrong_code = False
                    log("the hub wants a joining code this receiver doesn't have")
                    self.message = {"ssid": "", "result": "code"}
                    busy(True)
                    self.networks = scan() or self.networks
                    self.start_ap()
                    return
                quiet = self.joiner.quiet()
                if self.joiner.heard:
                    self.no_hub = False
                elif quiet > (NO_HUB_AGAIN_SECS if self.no_hub else NO_HUB_SECS):
                    # The code may carry an old address, or the hub may be
                    # off: the page lets a person change the code, and the
                    # receiver goes back to asking if nobody does.
                    log("the hub doesn't answer: putting up the set-up page")
                    self.no_hub = True
                    self.joiner.stop()
                    self.message = {"ssid": "", "result": "nohub"}
                    busy(True)
                    self.networks = scan() or self.networks
                    self.start_ap()
                    return
            if now > self.driver_at:
                self.driver_at = now + 60
                knucker_driver()
            return
        self.net_ok = self.net_ok and up
        if self.down_since is None:
            self.down_since = now
        wait = NO_NET_SECS if up else (NO_LINK_SECS if known() else 0)
        if now - self.down_since < wait:
            return
        # lynx-wifi may be part way through a change of its own.
        if run("systemctl", "is-active", "lynx-wifi.service")[1] == "activating" \
                and now - self.down_since < wait + 300:
            return
        log("no network that works: putting up the set-up page")
        busy(True)
        self.networks = scan() or self.networks
        self.start_ap()


class Joiner:
    """join_hub.py, kept asking until the hub's page says yes."""

    def __init__(self):
        self.proc = None
        self.code = ""
        self.refused = False
        self.wrong_code = False
        self.again_at = 0
        self._quiet, self._at, self._seen, self.heard = 0, None, None, False

    def stop(self):
        """Give up this request: the next one starts at once, with whatever
        code there is by then."""
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc, self.code, self.again_at = None, "", 0
        self.refused = self.wrong_code = False
        self._quiet, self._at = 0, None

    def quiet(self):
        """How long it has been asking since the hub last answered. Counted
        in time spent asking (this is called at every tick that asks), so
        neither a router that was off nor the clock being set counts."""
        now = time.monotonic()
        try:
            with open(lynx_wifi.HUB_SEEN) as f:   # join_hub.py notes every answer here
                seen = f.read()
        except OSError:
            seen = ""
        self.heard = self.refused or (self._seen is not None and seen != self._seen)
        if self.heard:
            self._quiet = 0
        elif self._at is not None:
            self._quiet += min(now - self._at, 60)
        self._at, self._seen = now, seen
        return self._quiet

    def keep_asking(self):
        if self.proc and self.proc.poll() is None:
            return
        if self.proc:
            log(f"join_hub ended ({self.proc.returncode})")
            self.wrong_code = self.proc.returncode == 4
            self.proc = None
            if self.wrong_code:
                self.again_at = 0
                return
            self.again_at = time.time() + (REFUSED_SECS if self.refused else 30)
            return
        if time.time() < self.again_at:
            return
        code = join_code()
        if not code:
            self.wrong_code = True
            return
        self.code, self.refused = "", False
        self.proc = subprocess.Popen(
            [sys.executable, "-u", os.path.join(HERE, "join_hub.py"), "--code", code,
             "--state", JOIN_STATE, "--wait", str(60 * 24)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()

    def _read(self, proc):
        for line in proc.stdout:
            line = line.rstrip()
            if line.strip():
                log("join: " + line.strip())
            m = re.search(r"Code:\s+(\d{3} \d{3})", line)
            if m:
                self.code = m.group(1)
            if "refused this receiver" in line:
                self.refused = True


# ---------------------------------------------------------------- the page
CSS = """
:root{--bg:#f4f6f8;--card:#fff;--ink:#17212b;--dim:#5b6875;--line:#d5dce3;--go:#0b63a8;--bad:#a32018;--badbg:#fdeceb}
@media(prefers-color-scheme:dark){:root{--bg:#10161c;--card:#1a232c;--ink:#e8edf2;--dim:#9fadba;--line:#33404c;--go:#3b94dc;--bad:#ff9d94;--badbg:#3a1d1b}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.45 system-ui,-apple-system,Roboto,sans-serif}
main{max-width:30rem;margin:0 auto;padding:1.25rem 1rem 3rem}
h1{font-size:1.35rem;margin:0 0 .25rem}p{margin:.5rem 0}.dim{color:var(--dim);font-size:.92rem}
fieldset,.box{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:.25rem 1rem;margin:1rem 0}
summary{padding:.6rem 0;font-weight:600}details .go{margin:.2rem 0 1rem}
legend{font-weight:600;padding:0 .3rem}
.net{display:flex;align-items:center;gap:.7rem;padding:.7rem 0;border-top:1px solid var(--line)}
.net:first-of-type{border-top:0}.net input{width:1.25rem;height:1.25rem;margin:0;flex:none}
.net b{font-weight:500;flex:1;overflow-wrap:anywhere}.net span{color:var(--dim);font-size:.85rem;white-space:nowrap}
label.f{display:block;margin:.8rem 0;font-weight:500}
.f input{display:block;width:100%;margin-top:.3rem;padding:.7rem;font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);border-radius:8px}
.pw{display:flex;gap:.5rem;align-items:flex-end}.pw label{flex:1}
.pw button{margin:.8rem 0;padding:.7rem .8rem;font:inherit;color:inherit;background:var(--bg);border:1px solid var(--line);border-radius:8px}
.go{width:100%;padding:.95rem;font:inherit;font-weight:600;color:#fff;background:var(--go);border:0;border-radius:10px}
.bad{background:var(--badbg);color:var(--bad);border-radius:10px;padding:.7rem 1rem;margin:1rem 0}
.code{font-size:2rem;font-weight:600;letter-spacing:.08em;margin:.3rem 0}
"""

SAID = {
    "password": "The password for <b>{}</b> wasn’t accepted. Check it and try again. Capitals matter.",
    "nojoin": "It couldn’t join <b>{}</b>. Try again, or move the receiver nearer the router.",
    "notfound": "It can’t find <b>{}</b>. Check the name. If it’s a 5 GHz network, use the router’s 2.4 GHz one.",
    "code": "It’s on the internet, but it needs the current Enigma code before it can go any further.",
    "nohub": "It’s on the internet, but the hub hasn’t answered. The Enigma code may be an old one, or the hub "
             "may be off for now. It keeps asking by itself every few minutes.",
    "nonet": "It joined <b>{}</b>, but there’s no internet there. Check the router, or choose another Wi-Fi.",
}


def page(title, body, refresh=0):
    r = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"{r}<title>{html.escape(title)}</title><style>{CSS}</style></head>"
            f"<body><main>{body}</main></body></html>")


def bars(sig):
    return "strong" if sig >= 65 else "fair" if sig >= 40 else "weak"


def setup_page(s, error="", old=None):
    old = old or {}
    e = html.escape
    _, vals = join_hub.read_conf(CONF)
    town = old.get("town", vals.get("NAME", ""))
    loc = old.get("locator", vals.get("LOCATOR", ""))
    if error:
        top = f'<p class="bad">{e(error)}</p>'
    elif s.message:
        top = f'<p class="bad">{SAID[s.message["result"]].format(e(s.message["ssid"]))}</p>'
    else:
        top = ""
    # Asked for only when it is missing or turned down: a card normally has it.
    wrong = (s.message or {}).get("result") == "code" or old.get("just_code")
    ask = wrong or "code" in old or not join_code()
    code = "" if not ask else (
        '<div class="box"><label class="f">Enigma code'
        f'<input name="code" maxlength="200" autocomplete="off" autocapitalize="characters" autocorrect="off" '
        f'placeholder="7 groups of 5 letters" value="{e(old.get("code", ""), True)}" required></label>'
        '<p class="dim">You were sent it for this receiver. You can paste it.</p></div>')
    if wrong:
        return page("Enigma code", f"""
<h1>Enigma code needed</h1><p class="dim">{e(s.ap_ssid)}</p>{top}
<form method="post" action="/join"><input type="hidden" name="just_code" value="1">{code}
<button class="go">Try again</button></form>""")
    change = ""
    if not ask and not vals.get("HUB_NAME"):    # waiting to join: a code that leads nowhere can be replaced
        change = f"""
<details class="box"{" open" if (s.message or {}).get("result") == "nohub" else ""}><summary>Change the Enigma code</summary>
<form method="post" action="/join"><input type="hidden" name="just_code" value="1">
<label class="f">New Enigma code<input name="code" maxlength="200" autocomplete="off" autocapitalize="characters" autocorrect="off" placeholder="7 groups of 5 letters" required></label>
<button class="go">Use this code</button></form></details>"""
    pick = old.get("ssid") or (s.message or {}).get("ssid")
    rows, seen = "", False
    for n in s.networks[:20]:
        on = n["ssid"] == pick
        seen = seen or on
        if "802.1X" in n["security"]:
            continue                            # a works or college log-in: no way to do it here
        rows += (f'<label class="net"><input type="radio" name="ssid" value="{e(n["ssid"], True)}" required'
                 f'{" checked" if on else ""}><b>{e(n["ssid"])}</b><span>{bars(n["signal"])}'
                 f'{"" if n["security"] else ", open"}</span></label>')
    other = pick if pick and not seen else ""
    rows += (f'<label class="net"><input type="radio" name="ssid" value="" id="o" required'
             f'{" checked" if other or not s.networks else ""}><b>Another network</b></label>'
             f'<label class="f" id="on">Its name<input name="other" maxlength="32" autocapitalize="none" '
             f'autocorrect="off" value="{e(other, True)}"></label>')
    return page("Set up this receiver", f"""
<h1>Set up this receiver</h1><p class="dim">{e(s.ap_ssid)}</p>{top}{change}
<form method="post" action="/join">{code}
<fieldset><legend>Your Wi-Fi</legend>{rows}</fieldset>
<div class="box"><div class="pw"><label class="f">Wi-Fi password
<input type="password" name="psk" id="pw" maxlength="63" autocomplete="off" autocapitalize="none" autocorrect="off"></label>
<button type="button" id="eye">Show</button></div>
<p class="dim">It’s kept on this receiver only.</p></div>
<fieldset><legend>Where it is (optional)</legend>
<label class="f">Town<input name="town" maxlength="40" value="{e(town, True)}"></label>
<label class="f">Locator, 6 characters<input name="locator" maxlength="6" placeholder="JO01AJ" autocapitalize="characters" autocorrect="off" value="{e(loc, True)}"></label>
</fieldset>
<button class="go">Connect</button></form>
<script>
var pw=document.getElementById('pw'),eye=document.getElementById('eye'),on=document.getElementById('on'),o=document.getElementById('o');
eye.onclick=function(){{var h=pw.type=='password';pw.type=h?'text':'password';eye.textContent=h?'Hide':'Show'}};
function v(){{on.style.display=o.checked?'block':'none'}}
v();document.addEventListener('change',v);
var t=0;document.addEventListener('input',function(){{if(Date.now()-t>30000){{t=Date.now();fetch('/here',{{method:'POST'}}).catch(function(){{}})}}}});
</script>""")


def joining_page(s, ssid):
    e = html.escape
    return page("Connecting", f"""
<h1>Connecting to {e(ssid)}</h1>
<p>This set-up Wi-Fi, <b>{e(s.ap_ssid)}</b>, now switches off, so your phone goes back to its usual Wi-Fi.</p>
<div class="box"><p><b>If it stays off, you’re done.</b> The receiver is asking the hub to let it in, and you can leave it switched on.</p></div>
<div class="box"><p><b>If {e(s.ap_ssid)} comes back within 3 minutes,</b> join it again. The page will say what went wrong.</p></div>
<p class="dim">It also comes back if the hub doesn’t answer for 10 minutes.</p>
<p class="dim">To see how it’s getting on, use a phone on {e(ssid)} and open http://{e(s.name)}.local within 4 hours.</p>""")


def receiving(st):
    """What the small display shows. The callsign and the rest came over the
    air, from whoever is transmitting: never trusted, always escaped."""
    e = html.escape

    def num(k, form, div=1):
        try:
            return format(float(st[k]) / div, form)
        except (KeyError, TypeError, ValueError):
            return ""
    locked = bool(st.get("locked"))
    khz = num("frequency_khz", ".3f", 1000) if locked and st.get("frequency_khz") else num("freq", ".3f", 1000)
    tuned = f"{khz or '-'} MHz, {num('sr', '.0f') or '-'} {'kS/s' if st.get('units') == 'kS/s' else 'kHz'}"
    level = num("dbm", ".0f")
    if st.get("fault"):
        big, says = "NO TUNER", e(str(st["fault"])[:60])
    elif locked:
        call = re.sub(r"[^ -~]", "?", str(st.get("callsign") or "")).strip()[:40]
        big = e(call) or "LOCKED"
        q = [f"{n} {num(k, '.1f')} dB" for k, n in (("mer_db", "MER"), ("snr_db", "SNR")) if st.get(k) and num(k, ".1f")]
        says = ", ".join(q + ([f"{level} dBm"] if level else []))
    else:
        big, says = "NO SIGNAL", f"Level {level} dBm" if level else ""
    if st.get("fault"):
        foot = "Check the tuner’s cable and its power."
    elif not st.get("linked"):
        foot = "Calling the hub."
    elif locked and st.get("streaming"):
        foot = "<b>STREAMING:</b> The picture is going to the hub."
    elif locked:
        foot = "Connected to the hub, but no picture is being sent yet."
    else:
        foot = "Connected to the hub."
    return (f'<p>{tuned}</p><p class="code">{big}</p>' + (f"<p>{says}</p>" if says else "") + f"<p>{foot}</p>")


def status_page(s):
    """On the site's own network: how it is getting on. Nothing to press."""
    e = html.escape
    if lynx_wifi.conf_value("HUB_NAME"):
        st = oled and oled.read_status()
        body = (receiving(st) if st else "<p>The receiver is starting.</p>" if lynx_wifi.now_ok()
                else "<p>It’s approved, and is calling the hub.</p>")
    elif s.joiner.refused:
        body = "<p>The hub’s page turned this receiver down. It asks again every hour.</p>"
    elif s.joiner.code:
        body = (f'<p>It’s on the internet and waiting to be approved on the hub’s page.</p>'
                f'<p class="code">{e(s.joiner.code)}</p>'
                f'<p class="dim">The hub’s page shows the same code beside {e(s.name)}.</p>')
    else:
        body = "<p>It’s on the internet and calling the hub.</p>"
        if s.joiner._quiet > 60:
            body += (f"<p>The hub hasn’t answered yet. If it stays silent, the set-up Wi-Fi {e(s.ap_ssid)} "
                     "comes back, and the Enigma code can be changed there.</p>")
    m = int(s.status_left() // 60)
    left = f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min" if m else "less than a minute"
    return page(s.name, f"""<h1>{e(s.name)}</h1><div class="box">{body}</div>
<p class="dim">This page closes in {left}. The receiver carries on. To open the page again, switch the receiver off and on.</p>""", refresh=3)


def checked_form(f):
    """The form as a request, or ValueError with what to tell the person."""
    get = lambda k: (f.get(k) or [""])[0]
    code, hub = "", {}
    if get("code").strip() or get("just_code"):
        try:
            host, port, code = join_hub.read_join_code(get("code"))
        except ValueError:
            raise ValueError("That Enigma code isn’t right. Check it against the one you were sent.") from None
        ip = ipaddress.ip_address(host)
        if not ip.is_global or ip.is_multicast or not port:
            raise ValueError("That Enigma code was made with a private address in it, so no receiver can reach "
                             "the hub with it. Ask whoever sent it for a new one.")
        hub = {"LYNX_HOST": host, "HUB_CONTROL_PORT": str(port)}     # so reaches() can ask it
    elif not join_code():
        raise ValueError("Type the Enigma code you were sent.")
    if get("just_code"):
        return {"ssid": "", "psk": "", "code": code, "about": hub}
    ssid = get("ssid") or get("other")
    psk = get("psk")
    if not ssid or len(ssid.encode()) > 32 or any(ord(c) < 32 for c in ssid):
        raise ValueError("Choose your Wi-Fi, or type its name.")
    if psk and not (8 <= len(psk) <= 63 and all(32 <= ord(c) < 127 for c in psk)):
        raise ValueError("A Wi-Fi password has 8 to 63 characters.")
    town = re.sub(r"[^A-Za-z0-9 ._:/@+-]", "", get("town")).strip()[:40]
    loc = get("locator").strip()
    if loc and not re.fullmatch(r"[A-Ra-r]{2}[0-9]{2}[A-Xa-x]{2}", loc):
        raise ValueError("A locator is 6 characters, like JO01AJ. You can leave it empty.")
    return {"ssid": ssid, "psk": psk, "code": code,
            "about": {**hub, **{k: v for k, v in (("NAME", town), ("LOCATOR", loc.upper())) if v}}}


def handler(s):
    class H(http.server.BaseHTTPRequestHandler):
        timeout = 20

        def log_message(self, *a):
            pass

        def send(self, body, code=200, head=()):
            b = body.encode()
            self.send_response(code)
            for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(b))),
                         ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"), *head):
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b)

        def ours(self):
            """Asked of the set-up page itself, not of some website that our
            DNS answered for."""
            return self.headers.get("Host", "").split(":")[0] == AP_ADDR

        def by_name(self):
            """Asked for by address or by this receiver's own name, and not
            through a website that points its own name here to read the page."""
            host = re.sub(r":\d+$", "", self.headers.get("Host", "")).strip("[]").lower()
            try:
                ipaddress.ip_address(host)
                return True
            except ValueError:
                return host.split(".")[0] == s.name.lower()

        def do_GET(self):
            if not s.ap_up:
                if not self.by_name():
                    return self.send("", 403)
                if self.path.split("?")[0] != "/":
                    return self.send("", 404)
                # No scripts, whatever a transmission calls itself.
                return self.send(status_page(s), head=[(
                    "Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")])
            if not self.ours() or self.path.split("?")[0] != "/":
                # Every phone's "is there internet?" question lands here, and
                # being sent elsewhere is what makes it open the page.
                return self.send("", 302, [("Location", f"http://{AP_ADDR}/")])
            s.used_at = time.time()
            self.send(setup_page(s))

        do_HEAD = do_GET

        def do_POST(self):
            # Only from the set-up page on our own Wi-Fi: never from the
            # site's network, nor from another site's page in a browser.
            if not s.ap_up or not self.ours() or \
                    self.headers.get("Origin", f"http://{AP_ADDR}") not in (f"http://{AP_ADDR}", "null"):
                return self.send("", 403)
            s.used_at = time.time()
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 4000)
            except ValueError:
                n = 0
            f = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)
            if self.path != "/join":
                return self.send("", 204)
            try:
                r = checked_form(f)
            except ValueError as e:
                old = {k: (f.get(k) or [""])[0] for k in ("ssid", "town", "locator", "code", "just_code") if k in f}
                old.setdefault("ssid", "")
                old["ssid"] = old["ssid"] or (f.get("other") or [""])[0]
                return self.send(setup_page(s, str(e), old))
            self.send(joining_page(s, r["ssid"] or "your Wi-Fi"))
            with lock:
                s.request = r
    return H


def code_time():
    return max(os.path.getmtime(os.path.join(HERE, f)) for f in ("lynx_setup.py", "lynx_wifi.py", "join_hub.py", "oled.py", "oled_font.py")
               if os.path.exists(os.path.join(HERE, f)))


def for_display(s):
    """What the small display needs to know that the receiver doesn't."""
    return {"name": s.name, "ap": s.ap_ssid if s.ap_up else "",
            "joining": not lynx_wifi.conf_value("HUB_NAME"),
            "code": s.joiner.code, "refused": s.joiner.refused}


def main():
    argparse.ArgumentParser(description="The plug-and-play Remote Rx's set-up page. Run by "
                                        "lynx-setup.service.").parse_args()
    started_with = code_time()
    s = Setup(first_start())
    run("nmcli", "connection", "down", AP)      # left up by a restart of this service
    busy(False)
    s.port()
    if oled:
        oled.Panel(setup=lambda: for_display(s), conf=lambda: lynx_wifi.conf_value("OLED"), log=log).start()
    while True:
        try:
            s.tick()
            # An Update from the hub changed our code: start again on it, once
            # it is off probation and nobody is on the page. systemd restarts us.
            if code_time() != started_with and not s.ap_up and not load(UPDATE_STATE):
                log("updated: restarting")
                return 0
        except Exception as e:                  # never leave the site without a way in
            log(f"{type(e).__name__}: {e}")
        time.sleep(TICK)


if __name__ == "__main__":
    sys.exit(main())
