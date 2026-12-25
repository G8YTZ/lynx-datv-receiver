#!/usr/bin/env python3

# Copyright (C) 2026 Justin, G8YTZ / EI3IOB
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

# ============================================================
#  Lynx DATV Receiver — Web API and Configuration Interface
#  G8YTZ / EI3IOB  —  July 2026
#
#  FastAPI backend providing:
#    - REST API for tuning, streaming, status
#    - Web configuration interface
#    - Compatible with Bitfocus Companion, Home Assistant,
#      M5Stack Dial, and any HTTP client
#
#  Usage: python3 lynx_app.py
#  API docs: http://localhost:8080/docs
# ============================================================

import asyncio
import faulthandler
import hashlib
import hmac
import json
import threading
import base64
import os
import re
import signal
import socket
import shlex
import subprocess
import time
import urllib.request
import yaml

from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException, BackgroundTasks, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import lynx_notifications
import lynx_platform   # what differs between boards - see that file
import lynx_screen_output   # HDMI, SRT or both - see that file
import lynx_gnss
import lynx_map
import lynx_relay

# Auto-Squeak needs numpy, which older installs may not have - it was
# added to install.sh at the same time as this feature, and anyone who
# updates by copying files rather than running the installer will not
# have picked it up. A missing optional feature must never stop the
# receiver starting, so this degrades to "Auto-Squeak unavailable"
# rather than taking Lynx down on an import error.
try:
    import lynx_squeak
    SQUEAK_AVAILABLE = True
except Exception as _e:
    lynx_squeak = None
    SQUEAK_AVAILABLE = False
    print(f"[squeak] unavailable ({_e}) - install numpy to enable "
          f"audio measurement: pip install --break-system-packages numpy")
import lynx_rtmp_probe
import lynx_hub_list

# Diagnostic: dump every thread's current stack trace to a log file on
# demand (kill -USR1 <pid of lynx_app.py>) - added 2026-08-01 after a
# real, confirmed incident where the Web UI became completely
# unresponsive while mpv (a genuinely separate process) kept running
# fine - strongly suggesting something stuck INSIDE this process (a
# held lock, a hung background thread) rather than anything display/
# GPU-related. lynx_start.sh's own health-check loop also triggers
# this automatically right before concluding the web app isn't
# responding, so a dump gets captured at the actual moment of failure
# without needing anyone to catch it manually in the act. Purely
# diagnostic and read-only - registering this cannot itself cause the
# hang it's meant to help catch, and does nothing at all unless the
# signal is actually sent.
#
# Prefers /var/log/lynx/ (persistent - install.sh creates this with
# the right ownership on a fresh install) over /tmp, which is
# typically RAM-backed on Raspberry Pi OS - confirmed directly that a
# second, later freeze lost this exact log for that reason, right when
# it would have mattered most. Falls back to /tmp rather than fail to
# start at all if /var/log/lynx/ doesn't exist yet and can't be
# created - this process runs as a regular user, not root, so it
# can't reliably create a new directory under /var/log/ itself if
# install.sh hasn't already set it up with the right ownership.
try:
    os.makedirs("/var/log/lynx", exist_ok=True)
    _faulthandler_log = open('/var/log/lynx/stacktrace.log', 'a')
except OSError:
    _faulthandler_log = open('/tmp/lynx_stacktrace.log', 'a')
faulthandler.register(signal.SIGUSR1, file=_faulthandler_log, all_threads=True)

def utc_now_iso() -> str:
    """Same output format as the deprecated datetime.utcnow().isoformat()
    (naive, no timezone suffix) via the current, non-deprecated API -
    avoids changing the string format for anything already parsing it
    (the web UI, Bitfocus Companion, the M5Dial)."""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()

# ── Config ───────────────────────────────────────────────────
CONFIG_PATH = Path(__file__).parent / "config" / "lynx_config.yaml"
STATE_PATH = Path(__file__).parent / "lynx_state.json"
DRIFT_SCRIPT_PATH = Path(__file__).parent / "lynx_drift_correction.lua"

# Every writer of lynx_config.yaml (the /api/config POST handler, the
# update-channel switcher, and the GNSS confirmed-fix callback) reads
# the file fresh, modifies it, writes to the SAME "<config>.tmp" path,
# then os.replace()s it into place - and none of that was ever guarded
# by a lock, even before GNSS existed. Two human-triggered saves
# genuinely landing in the same instant was rare enough not to matter
# in practice. GNSS changes that: its callback is an AUTOMATIC,
# high-frequency writer that can fire every time a fix is confirmed,
# which meaningfully raises the odds of colliding with someone editing
# Config in a browser tab at the same time - two processes opening the
# same tmp path concurrently can truncate each other's write, and
# whichever os.replace() lands second wins outright, silently
# discarding the other save in full (not just the fields it touched).
# One shared lock around the read-modify-write-replace cycle, used by
# every writer, closes this for GNSS and for the two pre-existing
# paths at the same time.
# RLock, not Lock: update_config() holds this for its whole body and
# calls _apply_gnss_mode() while still inside it, which in turn calls
# _on_gnss_locator_change() to apply an already-established fix - a
# nested acquisition by the same thread, and a legitimate one (a
# config save applying a setting that itself writes config). A plain
# Lock deadlocks there, holding the lock while it hangs so GNSS's own
# writes pile up behind it. Re-entrant only for the holding thread;
# every other caller blocks exactly as before.
_config_write_lock = threading.RLock()

def load_config():
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)

def save_config(cfg):
    with open(CONFIG_PATH, 'w') as f:
        yaml.dump(cfg, f, default_flow_style=False, allow_unicode=True)

def save_last_state(state: dict):
    """Persist the most recent successful tune/stream so Lynx can
    resume it automatically after any restart — whether from a crash,
    the watchdog, a scheduled 12-hour reboot, or a genuine power
    cycle. Written on every successful tune()/start_stream() call."""
    try:
        with open(STATE_PATH, 'w') as f:
            json.dump(state, f)
    except Exception as e:
        print(f"Could not save last state: {e}")

def load_last_state():
    """Returns the last saved state, or None if there isn't one
    (e.g. genuinely first boot) or it's corrupted."""
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return None

config = load_config()

def display_max_height() -> int:
    """The display height cap in force: the config's if it sets one,
    otherwise the board's default (1080 on a Pi, 2160 on a ROCK 5T).
    lynx_start.sh applies the same rule at start-up."""
    try:
        v = (config.get('display') or {}).get('max_height')
        return int(v) if v is not None else lynx_platform.DEFAULT_MAX_HEIGHT
    except (TypeError, ValueError):
        return lynx_platform.DEFAULT_MAX_HEIGHT

print(f"[platform] {lynx_platform.BOARD_NAME} ({lynx_platform.MODEL or 'model unknown'}): "
      f"mpv {lynx_platform.MPV_VIDEO_FLAGS}, "
      f"height cap {display_max_height()}")

# ── GNSS (portable locator) ─────────────────────────────────────
# Waveshare L76K HAT, GPIO header UART - see lynx_gnss.py's own
# docstring for why /dev/ttyAMA0 rather than the /dev/serial0 symlink,
# and why 9600 baud. Fixed here rather than exposed in config: a
# repeater site simply doesn't have the HAT fitted, and GnssReader
# already fails quietly and keeps retrying when there's nothing on
# the port - so there is nothing here for a fixed site to configure
# wrong. What IS configurable is gnss.mode (see GnssConfigUpdate) -
# whether a fix, once confirmed, is trusted to drive the locator at
# all.

def _on_gnss_locator_change(locator: str):
    """Called by GnssReader only once a fix has held the same 6-char
    square for the full stability window (30s by default) - i.e. on a
    genuinely confirmed fix, not on every NMEA sentence.

    Writes straight into notifications.qrz.portable_locator, the same
    field an operator would otherwise type by hand into the Config
    page's QRZ card. This is not a new field: lynx_notifications.
    submit_qrz_logbook's own docstring already anticipated exactly
    this - "a future, automated source - an onboard GPS module ...
    could populate the same underlying config value on its own, and
    this function would need no changes at all to use it." GPS is
    just that automated source now.

    Only actually writes in "automatic" mode. "GPS always wins when
    there's a fix" is a decision about automatic mode specifically -
    manual mode's entire point is a fixed, operator-chosen value that
    GPS must never silently overwrite, even with a HAT fitted and
    locked. Any mode value other than "automatic" (which today just
    means "manual", but also covers a legacy "off" from a config
    written before that mode was removed) is treated the same way:
    don't write.

    Uses the shared _config_write_lock (see its own comment by
    CONFIG_PATH) - this fires from GnssReader's own background thread,
    completely independent of and concurrent with any /api/config POST
    a browser tab might be doing at the same moment, and both write the
    same file via the same tmp path. Distinct from tune_lock, which
    serializes an unrelated pair of operations (tune/start_stream)."""
    global config
    with _config_write_lock:
        mode = config.get('gnss', {}).get('mode', 'automatic')
        if mode != 'automatic':
            return
        on_disk = load_config()
        on_disk.setdefault('notifications', {}).setdefault('qrz', {})['portable_locator'] = locator
        tmp_path = str(CONFIG_PATH) + ".tmp"
        with open(tmp_path, 'w') as f:
            yaml.safe_dump(on_disk, f, default_flow_style=False, sort_keys=False)
        os.replace(tmp_path, CONFIG_PATH)
        config = on_disk
        print(f"[gnss] confirmed fix - portable_locator set to {locator}")

gnss_reader = lynx_gnss.GnssReader(
    port="/dev/ttyAMA0", baud=9600, stable_secs=30.0, length=6,
    on_change=_on_gnss_locator_change,
    # Mode 7 = GPS + BeiDou + GLONASS, all three the L76K can actually
    # be told to use - QZSS is always on regardless and can't be
    # configured, so this is every constellation available. Sent once
    # via $PCAS04 on each serial connect; the module keeps the setting
    # in its own memory afterwards. The board ships as GPS + GLONASS
    # only - this was discussed and settled on, but never actually
    # passed through until now.
    constellations=7,
)

# Fixed, like the port/baud above - matched by a chrony.conf refclock
# entry install.sh sets up automatically. Not user-configurable:
# there's nothing about this path that varies per installation, only
# whether it's used at all (gnss.time_sync).
GNSS_CHRONY_SOCK_PATH = "/var/run/chrony.gnss.sock"

def _apply_gnss_mode():
    """Applies gnss.time_sync live. Called once at startup and again
    after every /api/config save that touches the gnss section.

    The reader itself is started once, unconditionally, at startup
    (see the bottom of this file) and stays running for the life of
    the process - there is deliberately no mode that stops it. A site
    with no HAT fitted costs nothing either way: GnssReader already
    fails quietly and keeps retrying forever with nothing on the port.
    A site WITH a HAT fitted should almost always want at least GPS
    time sync active regardless of whether GPS is trusted to drive the
    locator - an earlier "Off" mode that stopped the whole reader,
    time sync included, defeated that for no benefit: Manual mode
    already gives an operator everything Off was for (GPS never
    touches portable_locator) without also losing the clock
    correction. Removed rather than kept as a third option nobody had
    a real use for.

    time_sync's own on/off is still separate from locator mode -
    useful even while Manual is driving the locator. Setting
    chrony_sock_path to None when disabled means _run()'s next
    reconnect simply won't attempt a chrony connection at all. Like
    constellations, this is only re-read once per serial reconnect,
    not instantaneously mid-connection - toggling it off takes effect
    on the next reconnect cycle, same limitation this module already
    has for constellation changes."""
    gnss_reader.chrony_sock_path = (
        GNSS_CHRONY_SOCK_PATH if config.get('gnss', {}).get('time_sync', True) else None
    )

    # Apply the locator already held, if any, now rather than waiting
    # for the next one. _on_gnss_locator_change() fires only when the
    # tracker accepts a DIFFERENT square, so switching Manual ->
    # Automatic with a fix already established did nothing whatsoever:
    # the square was confirmed minutes ago and will not change again
    # while the receiver sits still, which is the normal case at a
    # repeater. Rebooting appeared to fix it, but only because the
    # reader starts with no locator at all, making the first confirmed
    # fix a change - the setting was never actually being applied.
    #
    # Reuses the same callback rather than repeating the write: it
    # already holds the config write lock, already re-checks the mode
    # (so a switch to Manual correctly does nothing here), and already
    # logs. Calling it directly is a no-op in every case except the
    # one this exists for.
    if (config.get('gnss', {}).get('mode', 'automatic') == 'automatic'
            and gnss_reader.tracker.locator):
        _on_gnss_locator_change(gnss_reader.tracker.locator)

def _gnss_provenance() -> str:
    """'gnss' if the value currently in portable_locator is live,
    GPS-derived data; 'config' if it's the operator's own configured
    value - because mode is manual, or because mode is automatic but
    there's no confirmed fix yet (cold start, indoors, or simply no
    HAT - a fixed repeater site, exactly as expected)."""
    mode = config.get('gnss', {}).get('mode', 'automatic')
    if mode == 'automatic' and gnss_reader.tracker.locator:
        return 'gnss'
    return 'config'

# ── App ───────────────────────────────────────────────────────
app = FastAPI(
    title="Lynx DATV Receiver",
    description="REST API for the Lynx software DATV receiver. "
                "Compatible with Bitfocus Companion, Home Assistant, "
                "M5Stack Dial, and any HTTP client.",
    version="1.0.0",
    contact={"name": "G8YTZ / EI3IOB"}
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── State ─────────────────────────────────────────────────────
current_mode: str = "idle"    # idle | rf | stream
mpv_running_for_rf: bool = False  # tracks whether mpv has actually been started for the
                                   # current RF tune (as opposed to just tuned-and-waiting-
                                   # for-lock) - see rf_mpv_lifecycle_monitor()
switch_generation = 0     # bumped by every tune/stream request: a waiting start gives way
rf_tuned_at: float = 0.0  # when the last RF tune was sent (rf_mpv_lifecycle_monitor)
programme_wanted = None  # {"program": n, "key": ...}: the programme chosen by hand, kept
#   across mpv restarts on the same tune (programme_keeper); None = programme 1
programme_switched_at: float = 0.0  # a programme change in the same stream: the decoder waits for
#   that programme's next keyframe, so the health monitor gives it the start-up grace too
mpv_last_started_at: float = 0.0  # timestamp of the most recent mpv start - lets
                                   # mpv_decoder_health_monitor grant a startup grace period
# Tri-watch (up to 3 sources - any mix of RF-A, RF-B, and a stream
# input - watched simultaneously) - Stage 1: infrastructure only.
# Generalized from an earlier, more limited "dual-watch" (RF-A + one
# fixed stream) design after a genuinely good real-world use case
# surfaced: two RF sources on the SAME frequency but different symbol
# rates, since a tuner given one specific, known symbol rate to lock
# onto (rather than scanning a range) does noticeably better on weak
# signals - this needed the source list to be generic (any type, any
# combination), not RF-vs-stream-shaped, so it was worth generalizing
# now rather than bolting a special case onto the earlier, narrower
# design.
#
# Each configured, enabled source is watched continuously in the
# background regardless of what's actually being displayed right now -
# no priority/arbitration logic yet (Stage 2+), and RF sources are NOT
# automatically tuned to their configured frequency/symbol-rate by this
# stage either (that's active control, not detection - deliberately
# left for Stage 2, matching the same scope boundary drawn for the
# original, narrower dual-watch design). For now, getting an RF
# source's configured tuning actually applied still means using the
# existing Manual Tune feature by hand.
#
# Created once at startup from config, since this was described as a
# fixed, permanent setup rather than something reconfigured often -
# changing tri_watch config currently needs a restart to take effect,
# not a live reload.
tri_watch_enabled: bool = False
tri_watch_sources_cfg = []  # a STABLE SNAPSHOT of config's tri_watch.sources[]
                             # taken once at startup, alongside tri_watch_probes
                             # below - deliberately NOT re-read live from config,
                             # unlike most other settings in this file. Confirmed
                             # as a real, reported bug otherwise: tri_watch_probes
                             # (and the arbitrator's own internal per-index state)
                             # are only ever built once at startup from this exact
                             # list; if the arbitrator's own loop or the status
                             # endpoint instead read the LIVE config.tri_watch.sources
                             # after a Config-page save (which reloads config
                             # immediately, before any restart), a source removed
                             # or reordered there would silently shift every
                             # later index - a stream probe built at startup
                             # index 2 would suddenly be looked up at whatever
                             # index 1 now means, mismatching real probes against
                             # the wrong sources and breaking tri_watch's actual,
                             # live status entirely, well before the restart the
                             # UI already warns is required actually happens.
tri_watch_probes = {}  # maps config's tri_watch.sources[] list index -> a
                        # lynx_rtmp_probe.RTMPStreamProbe instance, for
                        # type:stream sources only - RF sources need no
                        # separate probe object, since their status is
                        # already tracked by the existing
                        # picotuner_state/picotuner_state_b globals
nona_hub = None         # a lynx_hub_list.HubWatch while there are remote receivers
                        # (Nona-Watch, 25 Dec 2026: Tri-Watch's three sources
                        # and up to six of the BATC hub's; still "tri_watch"
                        # in the config and the API, so nothing is lost)
tri_watch_arbitrator = None  # a TriWatchArbitrator instance once tri_watch
                              # is enabled, or None otherwise - actually
                              # instantiated further down, after its own
                              # class and callback functions are defined
tri_watch_target_rcv = None  # 1, 2, or None - which receiver tri_watch's
                              # own arbitrator currently wants displayed,
                              # if any (None while a stream is showing, or
                              # while idle). Read by rf_mpv_lifecycle_monitor()
                              # so it knows which receiver to actually watch
                              # and start mpv for, instead of assuming Rx1
                              # the way it always has for normal, non-
                              # tri_watch RF mode.
current_preset: str = ""
current_stream_name: str = ""  # friendly name for the OSD, set by whoever
                                # initiated the stream — not inspected from
                                # the stream content itself.
current_stream_url: str = ""   # the actual URL, tracked separately from
                                # the friendly name for protocol detection
# The converter in front of each receiver - THE single source of truth.
#
# Was four loose globals (current_lnb_lo_khz / _side / _b), which any
# code could set independently. That is exactly how the resume shortcut
# came to set the LO without the side and leave every display showing
# 311.010 MHz for a 71.010 MHz contact: the side stayed at its default
# while the LO was correct, and nothing could detect the mismatch
# because the two were separate values.
#
# freq_khz is the WANTED on-air frequency, not the IF. It is kept
# because converter_side() needs it and because a record that cannot
# say what it was tuned to cannot be checked.
#
# Written ONLY by set_converter_state(). Read only through
# on_air_from_if() / on_air_frequency(). Nothing else touches it.
converter_state = {
    1: {"freq_khz": 0, "lo_khz": 0, "side": "low"},
    2: {"freq_khz": 0, "lo_khz": 0, "side": "low"},
}


def get_converter(rcv):
    """This receiver's converter record. Never None - an unconfigured
    receiver reads as no converter, which is the honest answer."""
    return converter_state.get(2 if int(rcv or 1) == 2 else 1)
current_lnb_psu_a: str = config.get('lnb_psu', {}).get('plug_a', 'off')
                                # "off"/"lo"/"hi" - Plug A's (rcv=1's
                                # own) LNB PSU voltage, sent to the
                                # Picotuner as its own standalone
                                # command (VGX=), independent of
                                # tuning - see set_lnb_psu() for the
                                # full rationale.
current_lnb_psu_b: str = config.get('lnb_psu', {}).get('plug_b', 'off')
                                # Same as above, for Plug B (rcv=2's
                                # own LNB PSU / VGY=) - only relevant
                                # on units with the optional second
                                # LNB PSU board fitted.
current_lnb_tone_a: bool = config.get('lnb_psu', {}).get('plug_a_tone', False)
                                # Hi-Band LO tone for Plug A - defaults
                                # off (Lo-Band), since Amateur TV never
                                # uses the Hi-Band LO. Combines with
                                # current_lnb_psu_a into the Picotuner's
                                # own single combined value (see
                                # set_lnb_psu()).
current_lnb_tone_b: bool = config.get('lnb_psu', {}).get('plug_b_tone', False)
                                # Same as above, for Plug B.
current_volume: int = config.get('audio', {}).get('default_volume', 100)
                                # the user's actual current session
                                # volume, distinct from the config's
                                # own "default_volume" (the boot-time
                                # starting point only). restart_mpv()
                                # was reapplying the config default on
                                # EVERY tune, silently discarding
                                # whatever the user had actually set
                                # via the volume slider — that's the
                                # bug this variable fixes: restart_mpv()
                                # now reapplies THIS value instead.

tune_lock = threading.Lock()  # serializes tune()/start_stream() calls end-to-
                               # end (including the async mpv restart, not

# ── Versioning / update checking ────────────────────────────────
# LYNX_DIR is the repo root (this file's own directory) - used to run
# git commands against the right checkout regardless of exactly where
# it's installed, rather than assuming ~/lynx specifically.
LYNX_DIR = os.path.dirname(os.path.abspath(__file__))

update_state = {
    "current_version": None,   # populated lazily on first GET /api/update/status (see ensure_current_version)
    "checked_at": None,        # ISO timestamp of the last check (auto or manual)
    "check_error": None,       # set if the last check itself failed (e.g. no network) - distinct from "no update available"
    "update_available": False,
    "commits_behind": 0,
    "new_commits": [],         # list of "abc1234 commit subject" strings, most recent first
    "channel": None,           # 'stable' or 'beta' - populated lazily, same timing as current_version (see ensure_current_version)
}

def git_cmd(*args, timeout=15):
    """Run a git command against the Lynx repo. Never raises - callers
    just check the returned success flag, so a git failure (no
    network, corrupted checkout, misconfigured remote, etc) degrades
    to a clear error message rather than crashing anything that calls
    this."""
    try:
        env = os.environ.copy()
        # If a remote were ever configured to need credentials, this
        # makes git fail fast and cleanly instead of trying to prompt
        # interactively for them - there's no terminal attached here
        # to prompt on, and this is a defensive measure against that
        # ever behaving unpredictably rather than a confirmed fix for
        # a specific observed problem.
        env["GIT_TERMINAL_PROMPT"] = "0"
        result = subprocess.run(
            ["git", "-C", LYNX_DIR, *args],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        if result.returncode != 0:
            return False, result.stderr.strip() or f"git {' '.join(args)} failed"
        return True, result.stdout.strip()
    except Exception as e:
        return False, str(e)

def detect_current_version():
    """git describe --tags --always - falls back to a short commit SHA
    if no tags exist yet, which is genuinely true for every existing
    install until the first vYYYY.MM.DD tag is actually created and
    pushed. Called once at startup; the result doesn't change while
    this process keeps running (only a restart after a real update
    would pick up a new one)."""
    ok, out = git_cmd("describe", "--tags", "--match", "v*", "--always")
    return out if ok and out else "unknown"

def get_default_branch():
    """The actual default branch name (main/master/whatever) rather
    than assuming - confirmed correct either way, since guessing wrong
    here would silently compare against the wrong branch."""
    ok, ref = git_cmd("symbolic-ref", "refs/remotes/origin/HEAD")
    if ok and ref:
        return ref.rsplit("/", 1)[-1]
    return "main"  # reasonable fallback if the symbolic ref isn't set for some reason

def get_update_branch():
    """Which branch update checks/pulls should actually use, based on
    the configured update channel - added to support a beta channel
    (per Justin's own request) alongside the existing stable one,
    mirroring the model BATC's own Portsdown project already uses:
    regular users stay on the repo's normal default branch (whatever
    it's actually named - unaffected by any of this), while
    experimenters can opt into tracking a separate 'beta' branch for
    newer, less-proven code, and switch back to stable at any time.
    'beta' is intentionally a fixed, literal branch name rather than
    also going through get_default_branch()'s own auto-detection -
    there's only ever one beta branch, by definition, so there's
    nothing to detect."""
    # The branch actually checked out wins over the configured
    # channel when the two disagree.
    #
    # They can: install.sh clones whatever --branch says, while this
    # reads a config setting, and nothing kept them in step. A receiver
    # cloned on main with channel: beta compared HEAD against
    # origin/beta, declared itself behind, and pulled beta commits onto
    # a main checkout - which is how a receiver ends up running a
    # mixture and showing the desktop through a half-started overlay.
    #
    # Trusting git means a receiver updates from where it actually
    # lives, and the config setting becomes a preference rather than an
    # instruction that can be wrong.
    channel = config.get('update', {}).get('channel', 'stable')
    ok, actual = git_cmd("rev-parse", "--abbrev-ref", "HEAD")
    if ok and actual and actual != "HEAD":
        want = 'beta' if channel == 'beta' else get_default_branch()
        if actual != want:
            print(f"[update] config says '{channel}' but this receiver is "
                  f"on branch '{actual}' - following git, not the config")
        return actual
    if channel == 'beta':
        return 'beta'
    return get_default_branch()

def check_for_updates():
    """Safe and read-only: git fetch, then compare local HEAD to the
    remote's HEAD - never touches working files or applies anything.
    Called both by the background auto-check loop and the on-demand
    /api/update/check endpoint, so they share one, single code path
    rather than two that could quietly drift apart."""
    global update_state
    ok, err = git_cmd("fetch", "origin", "--quiet")
    if not ok:
        update_state["check_error"] = f"Could not reach GitHub: {err}"
        update_state["checked_at"] = utc_now_iso()
        return

    branch = get_update_branch()
    ok, behind_str = git_cmd("rev-list", "--count", f"HEAD..origin/{branch}")
    if not ok:
        update_state["check_error"] = f"Could not compare versions: {behind_str}"
        update_state["checked_at"] = utc_now_iso()
        return

    behind = int(behind_str) if behind_str.isdigit() else 0
    update_state["check_error"] = None
    update_state["checked_at"] = utc_now_iso()
    update_state["update_available"] = behind > 0
    update_state["commits_behind"] = behind

    if behind > 0:
        ok, log_out = git_cmd("log", f"HEAD..origin/{branch}", "--oneline", "--max-count=20")
        update_state["new_commits"] = log_out.split("\n") if ok and log_out else []
    else:
        update_state["new_commits"] = []

def ensure_current_version():
    """Detects the current version on first call only, caching the
    result - not a background thread, not periodic, nothing runs
    until this is actually called (from GET /api/update/status, which
    happens once when the page loads). git describe is local-only, no
    network needed, so this is safe regardless of connectivity - the
    thing that must never run automatically is the actual update
    CHECK (git fetch), which only ever happens from an explicit
    button press now. Not all Lynx receivers are reliably online,
    sometimes running RF-only with no internet at all - background
    network activity has no place interfering with that."""
    if update_state["current_version"] is None:
        try:
            update_state["current_version"] = detect_current_version()
        except Exception as e:
            update_state["current_version"] = "unknown"
            print(f"[update-check] version detection failed unexpectedly: {e}")
    if update_state["channel"] is None:
        # From git, not from config. A receiver cloned on beta with no
        # update: section in its config described itself as stable -
        # what it was told rather than what it is. get_update_branch()
        # was corrected the same way; this function sits next to it and
        # was missed.
        update_state["channel"] = get_update_branch()


                               # just the initial synchronous part) — both
                               # share the same underlying resources (mpv,
                               # the transition-cover marker, the combiner)
                               # so both must serialize against each other,
                               # not just against themselves. FastAPI runs
                               # plain (non-async) route handlers like these
                               # in a threadpool, so requests fired close
                               # together (e.g. rapid preset/stream
                               # switching) could genuinely execute
                               # concurrently with no locking at all: both
                               # trying to kill/start mpv and the combiner
                               # at the same time, both mutating shared
                               # global state (diversity_enabled,
                               # current_mode, etc) without coordination,
                               # and racing on the shared transition-cover
                               # marker (briefly exposing the desktop
                               # underneath - confirmed live). Confirmed as
                               # the likely cause of reported "random"
                               # crashes specifically when switching
                               # presets/modes in quick succession. Lock
                               # release is now guaranteed via thin
                               # tune()/start_stream() wrapper functions
                               # around _tune_impl()/_start_stream_impl() -
                               # confirmed live that a prior, bounded-
                               # timeout-only approach could leave the lock
                               # stuck forever if _tune_impl raised before
                               # its async thread started, silently
                               # blocking all future RF tunes while
                               # streaming kept working (since it didn't
                               # touch this lock at all at the time).
FFMPEG_BG_CMD = None

MPV_SOCKET = "/tmp/mpv-socket"
MPV_TRANSITION_MARKER = "/tmp/lynx_mpv_transitioning"

mpv_transitioning = False  # mirrored to a local marker file (see
                            # MPV_TRANSITION_MARKER) which the overlay
                            # checks directly and instantly on every
                            # fast draw tick, rather than relying on
                            # its own HTTP poll cycle to notice the
                            # change — a local file check has no such
                            # delay since both processes run on the
                            # same machine.

def start_transition_cover():
    """Signal the overlay to show its opaque Lynx-logo cover, and mute
    whatever mpv is currently playing immediately. Called well BEFORE
    any actual source-switching begins (killing the old ffmpeg, tuning
    the Picotuner, starting the new ffmpeg) — not just around the mpv
    restart itself — so there's generous margin on the front end even
    if the Pi is under load and scheduling is delayed."""
    global mpv_transitioning
    mpv_transitioning = True
    # Created only if it isn't already there, and atomically so.
    # Re-touching an existing marker updates its mtime, and the overlay
    # measures the age of the cover from exactly that - so a second
    # start_transition_cover() during a cover that is already up would
    # silently restart its clock. That is not hypothetical: the tri_watch
    # loss-of-lock path in rf_mpv_lifecycle_monitor() raises the cover and
    # deliberately never lowers it, leaving it up for whatever displays
    # next; _start_stream_impl() then raises it again for its own switch.
    # Confirmed live as a visible fault - the Pathfinder card appeared,
    # vanished back to a black screen, and reappeared, because the second
    # call sent the overlay back inside its own appearance delay.
    #
    # The cover has genuinely been up continuously the whole time, so the
    # original timestamp is the honest one. Nesting starts is normal here
    # and should extend a cover, never restart it.
    # No cover by default (Justin, 11 Nov 2026, after testing on a Pi 5 and
    # the ROCK 5C: "no need for a cover"). The overlay is never told, so it
    # shows what it would anyway: the logo screen and the status until a
    # picture is confirmed in RF, mpv itself on a stream. Everything else
    # here still happens. To bring the cover back:
    #   systemctl --user set-environment LYNX_COVER=1
    #   systemctl --user restart lynx
    if os.environ.get("LYNX_COVER") == "1":
        try:
            os.close(os.open(MPV_TRANSITION_MARKER,
                             os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            pass
    # Mute the OLD process right away — launching the new one with
    # --mute=yes only silences audio from the new source, it does
    # nothing about the old source still being audible for however
    # long it takes to actually get killed.
    try:
        mpv_cmd({"command": ["set_property", "mute", True]})
    except Exception:
        pass

def end_transition_cover():
    """Let the overlay uncover the screen again."""
    global mpv_transitioning
    mpv_transitioning = False
    try:
        os.remove(MPV_TRANSITION_MARKER)
    except FileNotFoundError:
        pass

def kill_mpv():
    """Kills the current mpv process, if any, and waits for it to
    genuinely release its resources — including the UDP port it may
    have bound (e.g. 9941 for direct RF playback). Extracted out of
    restart_mpv() so diversity mode can call this explicitly BEFORE
    starting the combiner, which needs that same port free to bind
    for itself. Without this, starting the combiner immediately
    while the old mpv was still bound to 9941 caused it to crash on
    startup with "Address already in use" — confirmed directly."""
    # SIGKILL cannot be caught or handled — the old mpv process never
    # gets a chance to release its own DRM/GPU resources (framebuffers,
    # planes, GBM buffers) before dying. Trying a graceful IPC quit
    # first, so it can clean up properly, in case that's what's been
    # leaving stale GPU state for the next process to inherit — only
    # falling back to SIGKILL if it doesn't exit promptly on its own.
    try:
        mpv_cmd({"command": ["quit"]})
    except Exception:
        pass
    for _ in range(10):  # up to ~1s grace period
        result = subprocess.run(["pgrep", "-f", f"mpv.*input-ipc-server={MPV_SOCKET}"],
                                 capture_output=True)
        if result.returncode != 0:  # no longer running — exited cleanly
            break
        time.sleep(0.1)
    else:
        # Didn't exit in time — force it.
        subprocess.run(["pkill", "-9", "-f", f"mpv.*input-ipc-server={MPV_SOCKET}"],
                        capture_output=True)
    try:
        os.remove(MPV_SOCKET)
    except FileNotFoundError:
        pass
    time.sleep(0.5)

MPV_DRIFT_STATUS_PATH = "/tmp/lynx_mpv_drift.json"

def get_mpv_drift_status():
    """Reads the drift-from-live status the lynx_drift_correction.lua
    script writes out. Returns None cleanly if it doesn't exist yet
    (mpv just started, or the script isn't loaded) rather than raising."""
    try:
        with open(MPV_DRIFT_STATUS_PATH) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None

def current_rf_target_port():
    """Returns the UDP port mpv should currently be pointed at for RF
    playback, given whatever mode is actually active right now -
    tri_watch's own chosen receiver, diversity's combiner output, or
    normal single-receiver mode's own port.

    Centralises this decision specifically because it was previously
    duplicated, inconsistently, across multiple call sites - two of
    which (both inside mpv_decoder_health_monitor(), its playback-delay
    and hard-freeze restart triggers) were never updated for tri_watch
    at all, and kept silently restarting to Rx1's port even while
    tri_watch was actively, correctly displaying Rx2. Confirmed as a
    real, reproduced bug via the diagnostics timeline: a hard-freeze
    restart during a genuine tri_watch Rx2 session pointed mpv at the
    wrong receiver's port, which could never render there, producing a
    repeated "restart did not confirm rendering" failure specifically
    during Rx2 sessions - the freeze detection itself was correct, but
    the recovery attempt was restarting the wrong thing entirely.

    rf_mpv_lifecycle_monitor()'s own tri_watch-aware branch is left as
    it already was rather than switched over to this helper too - it's
    already proven correct and tested, and touching genuinely-working
    code for its own sake adds risk without benefit."""
    cfg = config['picotuner']
    # Checked before the local cases: a Slave being displayed is
    # not a mode the receiver puts itself into, it is an explicit
    # choice, and while it holds neither tri_watch nor diversity
    # describes what is on screen. Getting this wrong would send
    # a freeze recovery to a local tuner's port while a Slave is
    # playing — the same shape of bug this function exists to
    # prevent.
    # DVB-T2 first: an HDHomeRun streams to its own port and none of
    # the cases below describe it. Left out originally because this
    # function predates it, which meant a freeze recovery during a
    # DVB-T2 session would restart mpv on a Picotuner port that has
    # nothing on it - the same shape of bug the Slave case above was
    # added to prevent.
    if current_mode == "dvbt":
        return HDHR_VIDEO_PORT
    if receiver_is_remote(active_receiver_id() or 0):
        return REMOTE_VIDEO_OUT_PORT
    # Rx 2 chosen with its Watch button. Asked through the one
    # derivation point so a freeze recovery lands on Rx 2's port,
    # not Rx 1's - the exact bug this function exists to prevent.
    if active_receiver_id() == 2 and not tri_watch_enabled \
            and not diversity_enabled:
        return picotuner_ts_port('b', cfg)
    if tri_watch_enabled and tri_watch_target_rcv == 2:
        return picotuner_ts_port('b', cfg)
    elif diversity_enabled:
        return config['diversity']['combiner_out_port']
    else:
        return picotuner_ts_port('a', cfg)

# What mpv was last asked to play, whatever asked (restart_mpv records
# it): the screen-return check and the SRT output's screen change
# restart mpv on it. Was the UDP network output's record, until that
# output was removed in favour of SRT (11 Nov 2026).
playing_source = ""
playing_source_is_rf = True


# Screen output: HDMI or SRT (lynx_screen_output.py, 11 Nov 2026).
# The finished screen (picture, overlay, chat) captured, hardware
# encoded and sent over SRT. Built here, started with the other
# watchdogs; the lambdas look their functions up when called.
def _screen_output_service_name():
    call = str((config.get('site') or {}).get('callsign', '') or '').strip()
    return f"Lynx {call}" if call and call.upper() != "XXXXX" else "Lynx"


def _screen_output_changed():
    """The screens changed under mpv (virtual screen added or removed,
    HDMI on or off, its mode changed): one restart on the same source,
    so mpv settles on the new screen at its rate and, in SRT mode,
    plays its sound into the lynx_srt sink."""
    src, is_rf = playing_source, playing_source_is_rf
    if not src:
        return
    if tune_lock.acquire(timeout=10):
        try:
            print(f"[srt] screens changed - restarting mpv on {src}", flush=True)
            restart_mpv(src, is_rf=is_rf)
            wait_for_mpv_rendering()
        finally:
            tune_lock.release()


screen_output = lynx_screen_output.ScreenOutput(
    get_config=lambda: config,
    service_name=lambda: _screen_output_service_name(),
    on_screen_change=lambda: threading.Thread(
        target=_screen_output_changed, daemon=True).start())


def _programme_track_flags() -> str:
    """mpv's --vid/--aid for a programme chosen by hand on what is tuned
    now, or "" for mpv's own choice (the first programme).

    Each programme in a multiplex runs on its own clock: Lynx-Tx's carousel
    was 104 s behind the live picture (10 Nov 2026). Swapping tracks in a
    running mpv kept the old programme's clock, so the new one's pictures
    were all "late" and mostly dropped (a minute for a picture), or held,
    which stopped mpv reading until FFmpeg's buffer overran. So a programme
    is chosen by starting mpv on it, as a set-top box restarts its decoder."""
    want = programme_wanted
    if not want or want.get("key") != _programme_key():
        return ""
    aid = want.get("audio")
    return f"--vid={want['video']} --aid={aid if aid is not None else 'no'} "


def _udp_url_for_mpv(url: str) -> str:
    """A udp:// source with FFmpeg's overrun made survivable.

    FFmpeg reads a UDP socket in a thread of its own into a 5 MB ring. If
    mpv stops taking from the ring for a few seconds the ring overruns, and
    by default the reading thread then STOPS for good: the socket is never
    read again, the kernel queue sits full (428 kB) and throws everything
    away, and mpv freezes on its last picture with an empty cache. Seen 10
    Nov 2026 on a ROCK 5C watching Lynx-Tx's carousel (programme 2):
    pictures took up to a minute, came in with their bottom missing, then
    stopped altogether. overrun_nonfatal keeps the thread reading and
    loses only what did not fit."""
    if url.startswith("udp://") and "overrun_nonfatal" not in url:
        return url + ("&" if "?" in url else "?") + "overrun_nonfatal=1"
    return url


def restart_mpv(target_url: str, is_rf: bool = True):
    """Fully kill and restart the mpv process, pointing it at a fresh
    target URL. Used instead of IPC-only reload commands (loadfile,
    stop+loadfile, video-track cycling) — all of these were tried and
    either failed to fix a stuck video output (decoder diagnostics
    showed mpv genuinely decoding, core-idle false, but the displayed
    picture never updating) or actively made things worse (cycling the
    video track off/on broke the RF path too). A fresh process cannot
    carry over whatever stale VO state was causing this.

    is_rf distinguishes the local Picotuner UDP port from a remote
    stream URL — several flags below are only correct for one or the
    other, not both. Forcing --demuxer-lavf-format=mpegts is correct
    for RF (the Picotuner genuinely sends raw MPEG-TS over UDP), but
    actively wrong for something like an RTMP stream (FLV-based, not
    MPEG-TS at all) — forcing that interpretation was confirmed to
    prevent mpv from detecting the video track at all (audio still
    got through, giving a black window with sound). Similarly the
    tight demuxer-max-bytes buffer cap (needed to fix RF's delay
    slowly growing over a long session) was found to be too small for
    RTMP to buffer enough data to identify its video track during the
    initial connection — confirmed directly by testing the exact same
    command by hand with and without these flags.

    VO backend: --vo=gpu with --hwdec=drm-copy is the correct, working
    configuration — genuinely hardware-accelerated decode, ~30% CPU
    even on 1080p HEVC, confirmed stable through RF resume and stream
    switches. A long investigation earlier blamed this combination for
    a restart-freeze and a display-flashing bug, and tried x11 as a
    CPU-heavy fallback while ruling out GPU memory/CMA allocation,
    thermal throttling, mesa version differences, and abrupt-vs-
    graceful process termination as the cause. The ACTUAL root cause
    turned out to be unrelated to any of that: a physical HDMI signal
    integrity problem, caused by a case's carrier/riser card rotating
    the HDMI connector 90 degrees. Once the physical connection was
    solid, gpu worked correctly first time, with no code changes at
    all. Worth remembering if a similar symptom (decoder healthy,
    picture not updating, or display flashing/resyncing) shows up
    again on different hardware — check the physical display
    connection before assuming it's a driver/software bug.

    Callers are responsible for the transition cover (see
    start_transition_cover/end_transition_cover) — this function only
    handles the actual process mechanics, so callers can make the
    covered window deliberately wider than just this restart."""
    global playing_source, playing_source_is_rf
    playing_source, playing_source_is_rf = target_url, is_rf
    kill_mpv()

    # Launch muted so there's no audio pop/glitch as the new process
    # spins up and briefly plays whatever it first receives before
    # everything has settled.
    if is_rf:
        source_flags = (
            "--demuxer=lavf --demuxer-lavf-format=mpegts "
            "--demuxer-max-bytes=512KiB --demuxer-max-back-bytes=128KiB "
            # No --profile=low-latency (21 Nov 2026). It is a webcam
            # profile: no input buffering (fflags=nobuffer, a 4k stream
            # buffer), one decoding thread (H.264 is software on a Pi 5)
            # and latency hacks that assume a tidy stream. Two of its
            # settings had already been overridden below because they
            # broke things. A weak QO-100 signal from a home-made
            # transmitter needs the opposite: half a second in hand to
            # ride out bursts of errors and gaps, as Ryde/VLC have.
            # cache-pause=no stays, so a live stream never stops to fill.
            "--cache-pause=no --demuxer-readahead-secs=0.5 "
            # The profile set analyzeduration to zero, which means mpv
            # decides what the stream contains from whatever bytes turn
            # up first. Joining a live stream lands mid-GOP, so it
            # starts decoding slices before it has the PPS describing
            # them — "non-existing PPS 0 referenced", then no picture
            # until the next keyframe. It also leaves a sparse audio
            # track unidentified: "0 channels: unspecified sample
            # format".
            #
            # A second is enough to find a keyframe at any sane GOP
            # length and to identify both tracks properly. It is spent
            # once per source switch, behind a transition cover that
            # already waits far longer than that for rendering, and
            # adds nothing to running latency.
            "--demuxer-lavf-analyzeduration=1 "
            # The profile also set probe-info=nostreams: no
            # probing at all once the first table names a stream, so a
            # second programme in the stream (Lynx-Tx's 4K carousel) never
            # became a track and could not be chosen. "yes" probes for the
            # second above as intended (tested 23 Oct 2026, mpv 0.37:
            # programme 2 listed with it, missing without).
            "--demuxer-lavf-probe-info=yes "
        )
    else:
        # No format-forcing (let mpv auto-detect the real container —
        # RTMP/FLV, HLS, whatever it actually is), no tight buffer cap,
        # and no low-latency profile either — that profile bundles its
        # own internal cache/readahead settings that were found to
        # still block video track detection on RTMP even after the
        # explicit demuxer-max-bytes flags above were removed. Streams
        # get mpv's plain default caching behaviour, matching exactly
        # what was confirmed working in a direct hand-run test.
        source_flags = ""

    # A Pi in SRT mode draws natively on Wayland, not through XWayland:
    # XWayland held frames for a while labwc then captured, so the SRT
    # picture ran 300 ms (BBC HD) to 475 ms (4K) behind its sound; native
    # it was right with no delay (Pi 5, 11 Nov 2026). HDMI mode keeps the
    # Pi's proven XWayland path. An explicit LYNX_MPV_VIDEO_FLAGS wins.
    pi_srt_native = (not lynx_platform.IS_ROCK
                     and screen_output.mpv_audio_device() is not None
                     and not os.environ.get("LYNX_MPV_VIDEO_FLAGS"))
    video_flags = ("--vo=gpu --gpu-context=wayland --hwdec=drm-copy"
                   if pi_srt_native else lynx_platform.MPV_VIDEO_FLAGS)
    cmd = (
        f"mpv --fullscreen --ontop --border=no --no-osc --no-input-default-bindings "
        f"--cursor-autohide=always --force-window=yes {video_flags} --mute=yes "
        f"{audio_device_flag()}"
        f"--audio-pitch-correction=no --script={DRIFT_SCRIPT_PATH} "
        f"{source_flags}"
        # SRT mode: a 100 ms audio buffer, after source_flags so RF's
        # source flags cannot reset it. With almost none, mpv
        # missed every other block into the lynx_srt sink (a scrubbing
        # sound on the SRT feed, 5C, 11 Nov 2026). mpv allows for it in
        # lip-sync.
        f"{'--audio-buffer=0.1 ' if screen_output.mpv_audio_device() else ''}"
        f"--keep-open=yes --idle=yes "
        f"{_programme_track_flags()}"
        f"--input-ipc-server={MPV_SOCKET} "
        f"'{_udp_url_for_mpv(target_url)}'"
    )
    env = os.environ.copy()
    env["DISPLAY"] = ":0"
    env["XAUTHORITY"] = os.path.expanduser("~/.Xauthority")
    # Explicitly set rather than relying on inheritance from
    # lynx_app.py's own environment — that varied depending on how the
    # whole process chain was originally started (local desktop
    # terminal vs SSH session), causing intermittent video freezes
    # where mpv's playback stayed internally healthy (time-pos still
    # advancing, no eof) but nothing reached the actual display.
    # Was hardcoded to "/home/pi/..." until 2026-07-31 - broke for a
    # user who'd chosen a different username during setup (increasingly
    # common, since Raspberry Pi Imager now commonly prompts for a
    # custom username rather than defaulting to "pi"). Confirmed via a
    # real report: install completed and Lynx worked fine when started
    # manually, but not via the autostart line - installed by install.sh
    # with the same hardcoded assumption, fixed there too.
    env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    # Force Xwayland rather than native Wayland — confirmed fix for a
    # freeze that only occurred when launched from within the actual
    # desktop/labwc session (local terminal or autostart), never via
    # SSH. The distinguishing factor wasn't autostart timing at all:
    # SSH sessions never have WAYLAND_DISPLAY set, so mpv was always
    # accidentally forced onto the older Xwayland/X11 path, which
    # works fine. Launched from within the real session, mpv has a
    # genuine WAYLAND_DISPLAY available and prefers native Wayland
    # EGL/Vulkan — confirmed to be the actually-broken path (this is
    # what the "VK_ERROR_OUT_OF_HOST_MEMORY" swapchain failures were).
    # Clearing WAYLAND_DISPLAY here removes that choice entirely.
    #
    # Pi only. On the ROCK 5T mpv is Wayland-only (dmabuf-wayland),
    # so it must keep the variable - see lynx_platform.py.
    if lynx_platform.KEEP_WAYLAND_DISPLAY or pi_srt_native:
        env.setdefault("WAYLAND_DISPLAY", "wayland-0")
    else:
        env.pop("WAYLAND_DISPLAY", None)
    # Truncate and redirect to a real log file on every restart -
    # confirmed this was previously going to DEVNULL entirely, meaning
    # /tmp/mpv.log never actually reflected the current, running mpv
    # process at all, only whatever mpv was first launched at boot by
    # lynx_start.sh. Every diagnostic read of this file across an
    # entire session was showing stale, potentially very old content -
    # this is what made repeated identical-looking "av_find_stream_info
    # failed" tails appear across genuinely different live situations.
    # Truncating (not appending) on each restart specifically so the
    # file always unambiguously reflects only the CURRENT mpv instance.
    mpv_log_fh = open('/tmp/mpv.log', 'w')
    subprocess.Popen(cmd, shell=True, env=env,
                      stdin=subprocess.DEVNULL,
                      stdout=mpv_log_fh,
                      stderr=subprocess.STDOUT,
                      preexec_fn=os.setsid)
    mpv_log_fh.close()  # the child has its own duplicated fd - safe to close our handle immediately
    # RF connects to a local UDP port almost instantly, but a stream
    # URL needs a genuine network connection (DNS, TCP handshake,
    # RTMP/SRT negotiation) which can easily take longer than the 2s
    # this used to be — sending IPC commands too early was found to
    # abruptly disconnect a socket mid-startup and disrupt mpv's own
    # loading process entirely ("client removed during hook handling"
    # followed by broken pipe errors, with mpv never actually reaching
    # video/audio format detection at all).
    #
    # Poll for the actual IPC socket file to exist rather than a blind
    # fixed sleep - addresses the root cause directly (don't connect
    # until the socket genuinely exists) instead of guessing how long
    # that takes. Confirmed live as worth doing: the fixed 4s was a
    # meaningful chunk of a 20+ second recovery delay after a genuine
    # freeze, and mpv typically creates this socket well under a
    # second after launch when nothing's actually wrong. Small safety
    # margin kept after detection since file existence alone doesn't
    # 100% guarantee mpv's own IPC server loop is fully listening yet;
    # generous timeout ceiling (6s, slightly above the original fixed
    # value) as a fallback so a genuine problem still can't hang
    # forever - if the socket never appears, proceeds anyway rather
    # than blocking indefinitely, same risk profile as the original
    # fixed sleep in a worst case.
    socket_wait_start = time.time()
    while not os.path.exists(MPV_SOCKET):
        if time.time() - socket_wait_start > 6.0:
            break
        time.sleep(0.05)
    time.sleep(0.3)  # small safety margin after the socket first appears

    # Unmute and reapply the CURRENT SESSION volume now that it's
    # settled — NOT the config default. Previously always used the
    # config default here, meaning any volume change made via the
    # slider silently reverted on every single tune/restart, even
    # though the slider itself kept showing the value the user had
    # actually set (confirmed: set to 50%, tune elsewhere, mpv's
    # real volume snapped back to 100% while the UI still read 50%).
    global current_volume
    mpv_cmd({"command": ["set_property", "volume", current_volume]})
    mpv_cmd({"command": ["set_property", "mute", False]})

def _kernel_uptime() -> float:
    """Seconds since boot, on the same clock as dmesg's [   159.496] stamps."""
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


_DMESG_STAMP = re.compile(r"^\[\s*(\d+\.\d+)\]")


def _recent_hevc_decoder_error(since_uptime: float) -> bool:
    """Checks dmesg for the hardware HEVC decoder error ("rpi-hevc-dec ...
    Missing inuse DPB ent") logged AFTER since_uptime, a reading of
    _kernel_uptime(). Compared on the kernel's own seconds-since-boot
    stamps (2 Nov 2026): the old "dmesg -T --since <clock time>" worked to
    the whole second, so the one line the driver logs as mpv joins a
    stream between keyframes counted again at the "look again" a moment
    later, every start was failed, and Lynx restarted mpv about once a
    second for ever (no picture, then a brief one, then the Pathfinder
    screen). Best-effort only: any failure reading dmesg counts as "no
    error found"."""
    try:
        out = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=2).stdout
    except Exception as e:
        print(f"[mpv_render] dmesg check failed (non-fatal, treating as no error found): {e}")
        return False
    for line in out.splitlines():
        if "rpi-hevc-dec" in line and "DPB" in line:
            m = _DMESG_STAMP.match(line)
            if m and float(m.group(1)) > since_uptime:
                return True
    return False


_MPV_AV_TIME = re.compile(r"AV: (\d+):(\d\d):(\d\d)")


def _mpv_play_position() -> Optional[int]:
    """mpv's playing position in seconds, from the last "AV: h:mm:ss" in
    its log; None if there is none yet."""
    try:
        with open('/tmp/mpv.log') as f:
            found = _MPV_AV_TIME.findall(f.read()[-4000:])
    except OSError:
        return None
    if not found:
        return None
    h, m, sec = found[-1]
    return int(h) * 3600 + int(m) * 60 + int(sec)


# How long the HEVC join noise may last before the decoder counts as
# wedged (see wait_for_mpv_rendering). It only has to outlast the wait for
# the first keyframe, at most one GOP; 20 s covers GOPs up to about 18 s,
# as slow QO-100 stations may use. A normal station confirms as soon as
# the decoder goes quiet, so only a truly wedged decoder waits it out
# (21 Nov 2026; was 10 s).
HEVC_SETTLE_MAX_SECS = 20.0


def wait_for_mpv_rendering(timeout: float = 8.0) -> bool:
    """Polls mpv's own log (freshly truncated by restart_mpv() just
    before this is called) for concrete evidence it has actually
    started rendering - not just that the process was launched.

    Confirmed live as a real, necessary distinction: mpv_running_for_rf
    being True only ever meant "the process was launched", never
    "something is genuinely on screen yet". The existing fixed delays
    (4s inside restart_mpv() plus another 0.5s at the call site, 4.5s
    total) were still not always enough - mpv can take a variable
    amount of time to reach a valid keyframe (the PPS-error/NALU-skip
    pattern seen earlier tonight can repeat for several seconds before
    resolving), so a fixed guess can't reliably cover every case. This
    polls for real evidence instead, bounded by a timeout so a genuine
    problem never blocks the caller indefinitely.

    Also checks dmesg for a recent hardware HEVC decoder error before
    trusting mpv's own "AV:"/"VO:" markers - confirmed as a real gap
    otherwise: those markers only prove mpv's own software pipeline is
    progressing (demuxing, decoding, submitting frames onward), not
    that a frame actually reached the screen. If an earlier freeze left
    the GPU decoder itself wedged, a fresh mpv process can still print
    entirely normal progress markers while the hardware never produces
    a real frame - reported directly as a stream switch that "swapped
    OK" (this function returning True, cover dropped) but exposed the
    desktop underneath, recovered only by a full Pi reboot, not a
    simple mpv restart. Treating a detected decoder error as an
    immediate, definite failure rather than retrying within this same
    call - the hardware is confirmed wedged at that point, not just
    "not ready yet", so further polling here would only waste the
    remaining timeout.

    Returns True if confirmed within the timeout, False if it timed
    out. Callers now check this return value (a real bug, confirmed
    live: this docstring used to say "callers should proceed either
    way", which was true of every actual call site at the time - the
    cover was removed unconditionally regardless of this return value,
    meaning a genuine timeout still uncovered onto whatever mpv hadn't
    actually rendered yet). All three call sites now keep the cover up
    and retry rather than uncover on a timeout.

    Every call logs how long confirmation actually took (or that it
    timed out) - a permanent, ongoing record specifically so a future
    "is this slow start getting worse over time" question can be
    answered directly from the logs, rather than requiring a fresh
    manual measurement with no earlier data point to compare against."""
    start = time.time()
    start_up = _kernel_uptime()
    deadline = start + timeout
    markers = ("VO:", "AV:")
    gen = switch_generation
    while time.time() < deadline:
        # A newer tune or stream was asked for: stop waiting on this one,
        # so the new request gets the lock at once. A stream that was not
        # sending held everything up for 12 + 20 s of render checks (and
        # the new request gave up after 15 s), so for about a minute
        # nothing could be tuned (11 Nov 2026, Pi and ROCK).
        if switch_generation != gen:
            print("[mpv_render] a newer tune or stream was asked for: no longer waiting")
            return False
        try:
            with open('/tmp/mpv.log') as f:
                content = f.read()
            if any(m in content for m in markers):
                elapsed = time.time() - start
                # A few "Missing inuse DPB ent" lines are what the Pi's HEVC
                # driver says while it joins a 4K stream between keyframes;
                # a wedged decoder keeps saying it. Treated as fatal at the
                # first line, every 4K start failed and was retried: the
                # player restarted about once a second and motion was never
                # smooth at 4K (23 Oct 2026). So look again 2 s later: only
                # an error that is still being logged means wedged.
                # The kernel's own seconds-since-boot stamps decide what
                # is new (2 Nov 2026), so the one line logged as mpv joins
                # is not counted twice.
                #
                # NOT "is mpv's clock still moving" (2 Nov to 3 Nov 2026): a
                # wedged decoder putting out purple frames still has a
                # moving clock, so that test passed a purple picture and
                # left it on screen. Five beta testers saw exactly that.
                #
                # Keep looking for that quiet 2 s for up to
                # HEVC_SETTLE_MAX_SECS after the markers, not just once.
                # Join noise lasts until the first keyframe, and a low-rate
                # station sends one only every few seconds: Martin G8KOE's
                # own 333 kS SDR TV signal (3 s GOP) was still joining at
                # the single 2 s look, so every start was judged wedged
                # and restarted, for ever, with no picture (21 Nov 2026).
                # A truly wedged decoder never goes quiet, so it is still
                # caught, just a few seconds later.
                still_erroring = False
                if _recent_hevc_decoder_error(start_up):
                    still_erroring = True
                    settle_by = time.time() + HEVC_SETTLE_MAX_SECS
                    while time.time() < settle_by:
                        if switch_generation != gen:
                            print("[mpv_render] a newer tune or stream was asked for: "
                                  "no longer waiting")
                            return False
                        look_from = _kernel_uptime()
                        time.sleep(2.0)
                        if not _recent_hevc_decoder_error(look_from):
                            print(f"[mpv_render] confirmed rendering after "
                                  f"{time.time() - start:.1f}s (HEVC decoder settled "
                                  f"after joining between keyframes)")
                            return True
                if still_erroring:
                    print(f"[mpv_render] mpv log shows rendering markers after {elapsed:.1f}s, "
                          f"but a hardware HEVC decoder error was also just logged - treating "
                          f"this as NOT genuinely rendering despite mpv's own pipeline appearing "
                          f"to progress normally (likely a wedged GPU decoder from an earlier "
                          f"crash - a full Pi reboot, not just an mpv restart, may be needed)")
                    record_diagnostic_event(
                        "mpv_render_hevc_decoder_error",
                        "Rendering markers present but a hardware HEVC decoder error was also "
                        "logged - treating as a failed render, GPU may be wedged and need a full "
                        "Pi reboot to clear",
                        count_as_mpv_restart=False)
                    return False
                print(f"[mpv_render] confirmed rendering after {elapsed:.1f}s")
                return True
        except OSError:
            pass
        time.sleep(0.1)
    print(f"[mpv_render] did NOT confirm rendering within {timeout:.1f}s timeout")
    return False

_audio_resolved_cache = {"value": "", "at": 0.0}


def _cached_audio_device_resolved():
    """What the configured device actually resolves to.

    Cached for a minute: resolving "hdmi" shells out to mpv, and the
    status endpoint is polled every second by the overlay - running mpv
    that often to answer a question whose answer almost never changes
    would be silly.
    """
    srt_dev = screen_output.mpv_audio_device()
    if srt_dev:
        return srt_dev
    dev = str(config.get('display', {}).get('audio_device', 'hdmi')).strip()
    if dev.lower() != 'hdmi':
        return dev
    now = time.time()
    if now - _audio_resolved_cache["at"] > 60:
        _audio_resolved_cache["value"] = _first_hdmi_device() or ""
        _audio_resolved_cache["at"] = now
    return _audio_resolved_cache["value"]


def audio_device_flag():
    """The --audio-device flag for mpv, or nothing if set to auto.

    Defaults to HDMI rather than mpv's own auto-selection. Auto picks
    whatever ALSA offers first, and a USB audio dongle left plugged in
    outsorts the HDMI output - so sound disappears into a device nobody
    is listening to, with no indication anything is wrong. Reported by
    G8GKQ, who spent a while on it before finding a dongle was the
    cause. A receiver driving a television should send its audio to the
    television unless told otherwise.
    """
    srt_dev = screen_output.mpv_audio_device()
    if srt_dev:
        # SRT mode: sound into the lynx_srt sink, which is captured.
        # (Its audio buffer is set after the source flags, below.)
        return f"--audio-device={shlex.quote(srt_dev)} "
    dev = str(config.get('display', {}).get('audio_device', 'hdmi')).strip()
    if not dev or dev.lower() == 'auto':
        return ""
    if dev.lower() == 'hdmi':
        # Ask mpv for the first HDMI output ALSA is offering. Resolved
        # at launch rather than baked in, since the card number varies
        # between Pi models and between HDMI ports.
        found = _first_hdmi_device()
        if not found:
            print("[mpv] audio_device is 'hdmi' but no HDMI output found - "
                  "letting mpv choose")
            return ""
        dev = found
    return f"--audio-device={shlex.quote(dev)} "


def list_audio_devices():
    """Every audio output mpv can see, as (name, description) pairs.

    Asks mpv itself rather than parsing ALSA directly, so the names are
    exactly what --audio-device will accept.
    """
    out = []
    try:
        r = subprocess.run(["mpv", "--audio-device=help"],
                           capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line.startswith("'"):
                continue
            # Format: 'name' (Description)
            try:
                name = line.split("'")[1]
            except IndexError:
                continue
            desc = ""
            if "(" in line:
                desc = line[line.index("(") + 1:].rstrip(")").strip()
            if name and name != "auto":
                out.append({"name": name, "description": desc or name})
    except Exception as e:
        print(f"[mpv] could not list audio devices: {e}")
    return out


def physical_audio_devices():
    """One entry per real output, and via PipeWire where it exists.

    Two things matter here, and the first version got the second wrong.

    mpv's raw list is mostly plumbing: a Pi with two HDMI ports reports
    around twenty devices, being several ALSA access paths to each card
    plus backend defaults for pipewire, pulse, alsa, jack, sdl and
    sndio. Only a couple are things anyone would recognise.

    But on a PipeWire system the "pipewire/..." entries are the ones to
    use, not the raw ALSA ones. PipeWire owns the sound card; telling
    mpv to open alsa/sysdefault:CARD=... directly either fights it for
    the device or bypasses the graph altogether. Filtering those entries
    out as "not physical devices" produced exactly that - no sound at
    all, and no PPM either, since nothing then appeared on any PipeWire
    node for the meter to tap.

    So: prefer PipeWire node entries when they exist, and fall back to
    grouped ALSA cards only on systems without it. The bonus is that a
    PipeWire device name carries its node name, which makes the PPM's
    monitor target exact rather than something to be inferred.
    """
    raw = list_audio_devices()

    pw = []
    for d in raw:
        name = d["name"]
        if name.startswith("pipewire/"):
            pw.append({
                "name": name,
                "description": _friendly_audio_name(name, d["description"]),
                "node": name.split("/", 1)[1],
            })
    if pw:
        return pw

    # No PipeWire: group the ALSA access paths down to one per card.
    # sysdefault first because it does software format conversion;
    # plughw and hw are the least forgiving, dmix is a mixing layer.
    PREFER = ["sysdefault", "default", "hdmi", "dmix", "plughw", "hw"]
    by_card = {}
    for d in raw:
        name = d["name"]
        card = _alsa_card_from_device_name(name)
        if not card:
            continue
        access = name.split("/", 1)[1].split(":", 1)[0] if "/" in name else ""
        rank = PREFER.index(access) if access in PREFER else len(PREFER)
        if card not in by_card or rank < by_card[card][0]:
            by_card[card] = (rank, d)

    return [{"name": d["name"],
             "description": _friendly_audio_name(card, d["description"]),
             "node": ""}
            for card, (_, d) in sorted(by_card.items())]


def _alsa_card_from_device_name(name):
    """The ALSA card in an mpv device string, or None if it hasn't one."""
    m = re.search(r'CARD=([A-Za-z0-9_\-]+)', name or "")
    return m.group(1) if m else None


def _friendly_audio_name(key, description):
    """Something a person would recognise, rather than
    'vc4-hdmi-0, MAI PCM i2s-hifi-0/Default Audio Device'."""
    blob = f"{key} {description}"
    m = re.search(r'vc4hdmi(\d+)', key, re.I)
    if m:
        return f"HDMI {int(m.group(1)) + 1}"
    if "hdmi" in blob.lower():
        # PipeWire names its HDMI sinks by platform address rather than
        # port number, so there is nothing reliable to number them by.
        return description.split("(")[0].strip() or "HDMI"
    base = description.split("/")[0].strip()
    base = re.sub(r',\s*(MAI PCM|USB Audio).*$', '', base).strip()
    return base or key


def _first_hdmi_device():
    """The first HDMI output mpv reports, or None.

    On a PipeWire system with no HDMI sink at all (a screen without
    speakers), the silent lynx_meter sink instead, so the PPM still
    reads the programme's sound rather than sitting still."""
    # Uses the same filtered list the Config page offers, so the
    # automatic choice and the visible choice can never disagree.
    devices = physical_audio_devices()
    for d in devices:
        if "hdmi" in (d["name"] + " " + d["description"]).lower():
            return d["name"]
    # Only when PipeWire has no real output at all: its "Dummy Output"
    # placeholder (node auto_null) and Lynx's own silent sinks don't count.
    not_real = ("auto_null", lynx_screen_output.METER_SINK,
                lynx_screen_output.NULL_SINK)
    if _pipewire_running() and not any(
            d["name"].startswith("pipewire/")
            and not any(n in d["name"] for n in not_real)
            and "dummy" not in d["description"].lower()
            for d in devices):
        meter = lynx_screen_output.ensure_meter_sink()
        if meter:
            print("[audio] no audio output on this screen - playing into "
                  "the silent lynx_meter sink so the PPM still works",
                  flush=True)
            return meter
    return None


def _pipewire_running():
    try:
        return subprocess.run(["pw-cli", "info", "0"], capture_output=True,
                              timeout=5).returncode == 0
    except Exception:
        return False


def mpv_cmd(cmd: dict):
    """Send a JSON command to mpv via IPC socket (fire and forget)."""
    import json as _json
    try:
        import socket as _socket
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect('/tmp/mpv-socket')
        s.sendall((_json.dumps(cmd) + '\n').encode())
        # Graceful shutdown rather than an immediate close() — closing
        # abruptly right after sendall() was found to sometimes log
        # "client removed during hook handling" on mpv's side and
        # appeared to disrupt its own startup sequence when a command
        # arrived while it was still mid-load. shutdown() tells the
        # OS we're done sending but lets any in-flight processing on
        # mpv's end complete cleanly first.
        try:
            s.shutdown(_socket.SHUT_WR)
        except Exception:
            pass
        s.close()
    except Exception:
        pass

def mpv_query(cmd: dict):
    """Send a JSON command to mpv via IPC socket and return its response
    (used for get_property calls where we need the actual value back)."""
    import json as _json
    try:
        import socket as _socket
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect('/tmp/mpv-socket')
        s.sendall((_json.dumps(cmd) + '\n').encode())
        response = s.recv(4096).decode()
        s.close()
        return _json.loads(response.splitlines()[0])
    except Exception:
        return None

def _kill_process_reliably(proc, pkill_pattern=None):
    """Reliably terminate a subprocess started with shell=True.
    proc.terminate() alone sends SIGTERM to the shell wrapper, not
    necessarily to the actual child process (e.g. ffmpeg) it spawned —
    on Linux this frequently leaves the real process running. Using
    a dedicated process group (via preexec_fn=os.setsid at spawn time)
    and killing the whole group fixes this properly. A pattern-based
    pkill is also run as a belt-and-braces fallback in case the
    process group approach doesn't catch everything (e.g. old
    processes started before this fix was in place)."""
    if proc and proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()
    if pkill_pattern:
        subprocess.run(["pkill", "-9", "-f", pkill_pattern], capture_output=True)

def start_ffmpeg_bg():
    """Start ffmpeg background stream to port 9941."""
    global FFMPEG_BG_CMD
    stop_ffmpeg_bg()
    bg_path = Path(__file__).parent / "lynx_bg.png"
    if bg_path.exists():
        import subprocess as _sp
        my_ip = _sp.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()[0]
        cmd = (f"ffmpeg -nostdin -hide_banner -loglevel error "
               f"-loop 1 -i {bg_path} -vf scale=1920:1080 -r 25 -g 50 "
               f"-c:v libx264 -preset ultrafast -tune stillimage "
               f"-f mpegts udp://127.0.0.1:9941")
        FFMPEG_BG_CMD = subprocess.Popen(cmd, shell=True,
                                          stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL,
                                          preexec_fn=os.setsid)

def stop_ffmpeg_bg():
    """Stop ffmpeg background stream."""
    global FFMPEG_BG_CMD
    _kill_process_reliably(FFMPEG_BG_CMD, pkill_pattern="ffmpeg.*lynx_bg")
    FFMPEG_BG_CMD = None

# ── Picotuner monitor state ──────────────────────────────────
# Updated by background thread reading port 9997 broadcast.
# Unrecognised "LNB supply X/Y" values already reported, so each one is
# logged once rather than at one broadcast per second.
_lnb_unknown_seen = set()

picotuner_state = {
    "online": False,
    "locked": False,
    "callsign": "",
    "frequency": "",
    "symbol_rate": "",
    "rx1_raw": "",
    "firmware": "",
    "last_seen": 0,
    "mer": "",
    "margin": "",
    "programme": "",
    "modcod": "",
    "codec": "",
    "audio_codec": "",
    "level": "",
    # ptwh0v3k+ (2026-07-23): a real dBm value from the firmware's own
    # look-up table, plus raw AGC1/AGC2 - confirmed live via tcpdump
    # against genuinely flashed hardware before this was added, not
    # assumed from documentation alone. Kept separate from "level"
    # above (the old, rough approximation) rather than replacing it,
    # so older firmware without these fields still works unchanged.
    "dbm": "",
    "agc1": "",
    "agc2": "",
}

def rx_line_callsign(parts, unlocked_states):
    """The callsign in a tuner's RX line ("1304.072 GB3OO" -> "GB3OO"), or ""
    when it is not locked. The service name can be more than one word: with
    a second programme in the stream (Lynx-Tx's "GB3OO 4K") the line read
    "1304.072 GB3OO 4K", the last word "4K" is no callsign, and the
    receiver showed SEARCHING at 25 dB MER (23 Oct 2026). So take the first
    word after the frequency that looks like a callsign, not the last."""
    if len(parts) < 2 or parts[-1] in unlocked_states:
        return ""
    for word in parts[1:]:
        if looks_like_callsign(word):
            return word
    return ""


def rx_line_bare_lock(parts):
    """A tuner line that is a frequency and nothing else ("1316.074B").

    WinterHill always says when it is NOT locked, in words: "search",
    "lost", "header". A bare frequency is a lock whose service name it is
    not showing. With two programmes in the multiplex (Lynx-Tx's 4K
    carousel) the name appears for about a second every half minute or
    so, and the rest of the time the line is bare (10 Nov 2026, ROCK 5C,
    both receivers on 1316 MHz at 30 dB MER):

        21:32:59 RX1 1316.074T header      RX2 (blank)
        21:33:00 RX1 1316.074T G8YTZ       RX2 1316.074B G8YTZ
        21:33:01 RX1 1316.074T             RX2 1316.074B   ... for 30 s+

    Lynx used to count a lock only once it had seen the name, and kept it
    through bare lines after that (rx_line_held_callsign). But the blank
    and "header" lines in between dropped the lock and the held name, so
    each receiver then read as unlocked for half a minute at a time: mpv
    stopped and started, and diversity re-tuned a receiver at 30 dB."""
    if len(parts) != 1 or not parts[0][-1:] in ("T", "B"):
        return False
    try:
        float(parts[0][:-1])
    except ValueError:
        return False
    return True


def rx_line_held_callsign(parts, state):
    """A locked tuner whose line has lost its name: "1304.072B" alone, after
    "1304.072B G8YTZ" on the same frequency. The tuner's firmware shows one
    service name; with a second programme in the stream (Lynx-Tx's 4K
    carousel) it showed the callsign for a second or two and then nothing,
    while still locked (23 Oct 2026). Search, lost and header always say so
    in words, so a bare frequency right after a lock is the same lock: keep
    its callsign rather than drop to SEARCHING."""
    if len(parts) != 1 or not state.get("locked") or not state.get("callsign"):
        return ""
    try:
        was = float(str(state.get("frequency", "")).rstrip("TB"))
        now = float(parts[0].rstrip("TB"))
    except ValueError:
        return ""
    return state["callsign"] if abs(now - was) < 0.5 else ""


def looks_like_callsign(token):
    """Is this plausibly an amateur callsign?

    The parser used to accept anything that was not "search", "lost" or
    empty. That is a blocklist, and blocklists are always one surprise
    behind: the Picotuner also emits "header", which sailed through and
    produced 53 pointless QRZ lookups in a single overnight session -
    one every eight minutes, none of which could ever succeed.

    So test positively instead. Every callsign in the world has at least
    one digit and at least two letters, which "header", "search",
    "lost", "idle" and anything else of that kind all fail. Deliberately
    permissive about length and about "/" and "-", so portable and
    special-event suffixes are not rejected.
    """
    if not token:
        return False
    t = str(token).strip().upper()
    if not (3 <= len(t) <= 16):
        return False
    if not all(c.isalnum() or c in "/-" for c in t):
        return False
    if not any(c.isdigit() for c in t):
        return False
    if sum(1 for c in t if c.isalpha()) < 2:
        return False
    # A short blocklist as well, for the handful of status tokens that
    # happen to share a valid callsign's shape. Secondary to the test
    # above, not a replacement for it - "K1A" is a real callsign and
    # "RX1" is not, and nothing about their form distinguishes them.
    # RX5-RX8 included because a board jumpered to be the second
    # WinterHill unit uses those labels, and they would otherwise be
    # mistaken for callsigns exactly as RX1-RX4 would.
    if t in {"RX1", "RX2", "RX3", "RX4", "RX5", "RX6", "RX7", "RX8"}:
        return False
    return True


def picotuner_monitor():
    """Background thread: reads Picotuner broadcast on port 9997.
    Keeps the socket open continuously for efficiency. Also parses
    RX2 from the SAME broadcast for Diversity mode's second tuner —
    confirmed via tcpdump that this single broadcast already
    contains both RX1 and RX2 lines together; no separate port
    needed. (An earlier version tried reading a supposedly-separate
    rich status port for rcv=2, based on an unverified assumption
    about the port scheme that turned out to be wrong — rcv=2 never
    actually sends anything to that port at all.)"""
    global picotuner_state, picotuner_state_b
    cfg = config['picotuner']
    sock = None
    while True:
        try:
            if sock is None:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                sock.settimeout(5)
                sock.bind(('', cfg['status_port']))
            
            data, addr = sock.recvfrom(4096)
            text = data.decode(errors='replace')

            # Discovery: this is a genuine broadcast, so it arrives here
            # from EVERY Picotuner on the local network, not just the
            # one currently configured - a side effect of how this
            # listener already works, not a separate discovery
            # mechanism. Confirmed live (2026-07-29) against a real v3
            # board's actual broadcast - format is a labelled table,
            # "Label   Value" separated by 2+ spaces (labels themselves
            # can contain a single space, e.g. "IP address"). Left
            # ungated deliberately - discovery genuinely wants every
            # unit, unlike the status parsing below.
            if "PicoTuner Broadcast" in text:
                fields = {}
                for line in text.splitlines():
                    parts = re.split(r'\s{2,}', line.strip())
                    if len(parts) == 2:
                        fields[parts[0].strip()] = parts[1].strip()
                mac = fields.get("MAC", "")
                if mac:
                    discovered_picotuners[mac] = {
                        "ip": fields.get("IP address", addr[0]),
                        # Kept per tuner, not globally: selecting a different board
                        # must bring its own base port with it, and one remembered
                        # value would be stale the moment someone switched to a
                        # differently-jumpered unit.
                        "base_port": fields.get("Base IP port", ""),
                        "mode": fields.get("Mode", ""),
                        "host_name": fields.get("Host name", ""),
                        "serial": fields.get("Pico serial", ""),
                        "software": fields.get("Software", ""),
                        "nim_type": fields.get("NIM type", ""),
                        "mac": mac,
                        "last_seen": time.time(),
                    }
                    # Follow the base port of the tuner actually in use - only
                    # that one, since a broadcast arrives from every board on
                    # the network and adopting someone else's would point Lynx
                    # at ports nothing is sending to.
                    if fields.get("IP address", addr[0]) == cfg['host']:
                        adopt_picotuner_base_port(fields.get("Base IP port"))
                        # The receiver numbers are in here too, as "RX5"/"RX6"
                        # labels. Taken from this broadcast rather than only from
                        # the table format, because of a deadlock: the command
                        # ports derive from the receiver numbers, the numbers came
                        # only from the table, and the table is only sent once the
                        # tuner has been successfully tuned - which needs the
                        # command ports. A jumpered board therefore sat in "search"
                        # for ever, broadcasting discovery while being tuned on the
                        # wrong ports. This broadcast is sent continuously WHILE the
                        # tuner is idle, which is exactly when they are needed.
                        learn_picotuner_rx_numbers(
                            k[2:] for k in fields
                            if k.startswith('RX') and k[2:].isdigit())

            # Everything below drives the actual status/OSD display, so -
            # unlike discovery above - it must only trust broadcasts from
            # the specifically configured Picotuner. This is a genuine
            # broadcast port: with two units on the same network (a real,
            # likely scenario now that discovery makes them easy to spot),
            # an unfiltered listener would let whichever one's packet
            # happened to arrive most recently silently overwrite the
            # other's status - including showing "online" from a
            # completely unrelated unit while the actually-configured one
            # was genuinely offline.
            if addr[0] != cfg['host']:
                continue

            picotuner_state["online"] = True
            picotuner_state["last_seen"] = time.time()

            # Reflects the Picotuner's own reported LNB supply state
            # (voltage + Hi-Band tone), not just "a command was last
            # sent" - confirmed directly as a real gap: a voltage/tone
            # changed via the API directly, or a Picotuner that
            # already had a state configured before Lynx ever sent a
            # command, would otherwise show incorrectly. Same
            # "Label   Value" broadcast format as the discovery block
            # above (not reused directly since that dict is scoped to
            # this specific, gated, configured-host branch instead of
            # every broadcast on the network). Falls back gracefully
            # (leaves the existing value alone) if this field is ever
            # absent/unrecognized in a given broadcast (e.g. older
            # firmware) rather than incorrectly resetting to "off".
            global current_lnb_psu_a, current_lnb_psu_b, current_lnb_tone_a, current_lnb_tone_b
            # "absent" is NOT the same as "off" and must not be folded
            # into it. The PicoTuner has only one LNB voltage generator
            # fitted; a second (VGY, plug B) can be added by hand but
            # normally isn't, and the firmware reports "absent" to say
            # there is no hardware there to switch. Mapping that to
            # "off" made plug B look like a working control that simply
            # refused to stay on - the button went green on click and
            # reverted on the next broadcast, with no way to tell that
            # nothing was ever going to happen. Confirmed against the
            # BATC wiki and by sending vgy to every documented command
            # port (9920, 9921, 9922): the state never changes.
            lnb_supply_map = {
                "off": ("off", False), "absent": ("absent", False),
                "hi": ("hi", False), "hit": ("hi", True),
                "lo": ("lo", False), "lot": ("lo", True),
            }
            for line in text.splitlines():
                parts = re.split(r'\s{2,}', line.strip())
                if len(parts) != 2:
                    continue
                label, value = parts[0].strip().lower(), parts[1].strip().lower()
                if label in ("lnb supply x", "lnb supply y"):
                    if value in lnb_supply_map:
                        if label.endswith("x"):
                            current_lnb_psu_a, current_lnb_tone_a = lnb_supply_map[value]
                        else:
                            current_lnb_psu_b, current_lnb_tone_b = lnb_supply_map[value]
                    else:
                        # Deliberately logged rather than silently ignored.
                        # The existing value is still left alone (an
                        # unrecognised state must not be mistaken for
                        # "off"), but an unknown value is worth knowing
                        # about: the firmware already distinguishes real
                        # hardware states in this field ("absent" means no
                        # generator fitted), so a future overload or fault
                        # indication would most naturally appear here too.
                        # Without this, a new state would be invisible -
                        # Lynx would quietly carry on showing the last
                        # thing it understood. Logged once per distinct
                        # value so a persistent fault can't flood the log
                        # at one broadcast per second.
                        if value not in _lnb_unknown_seen:
                            _lnb_unknown_seen.add(value)
                            print(f"[picotuner] {parts[0].strip()} reports "
                                  f"'{parts[1].strip()}', which this version "
                                  f"doesn't recognise - leaving the displayed "
                                  f"state unchanged. If this is a fault or "
                                  f"overload indication, please report it so "
                                  f"it can be shown properly.")

            # Parse tuner A's RX line: "437.024 G8YTZ" or "437.000T
            # search". The label carries the board's OWN receiver number,
            # so it is "RX1" on a normal board and "RX5" on one jumpered
            # to be the second WinterHill. Matched against the learned
            # number rather than the literal - otherwise a jumpered board
            # reports its lock, callsign and frequency and Lynx sees none
            # of it, leaving the OSD stuck on the last frequency it knew
            # and permanently SEARCHING while the tuner is locked and
            # decoding perfectly. Confirmed exactly that way on real
            # hardware.
            # Where each receiver is sending its stream: "TS target RX1
            # 192.168.0.188:9941". Labelled with the board's own receiver
            # numbers, like the RX lines below. Used to tell a receiver
            # another device has taken over from one that has lost its
            # tuning (see _picotuner_taken_over).
            for line in text.splitlines():
                parts = re.split(r'\s{2,}', line.strip())
                if len(parts) != 2 or not parts[0].lower().startswith("ts target rx"):
                    continue
                num = parts[0][len("TS target RX"):].strip()
                value = parts[1].strip().split()[0] if parts[1].strip() else ""
                if num == str(picotuner_rx_numbers['a']):
                    picotuner_state["ts_target"] = value
                elif num == str(picotuner_rx_numbers['b']):
                    picotuner_state_b["ts_target"] = value

            rx_label_a = f"RX{picotuner_rx_numbers['a']}"
            rx_label_b = f"RX{picotuner_rx_numbers['b']}"
            for line in text.splitlines():
                line = line.strip()
                if line.startswith(rx_label_a):
                    rx1 = line.replace(rx_label_a, "").strip()
                    picotuner_state["rx1_raw"] = rx1
                    parts = rx1.split()
                    # Not-locked states. "header" is WinterHill's
                    # intermediate state: it has found something
                    # transport-stream-shaped and is trying to acquire,
                    # but has no callsign and no picture yet - confirmed
                    # by watching the broadcast, where a "header" line
                    # carries a wandering frequency (436.085, 436.281,
                    # 436.351...) while "search" sits exactly on the
                    # tuned value. It was previously accepted as a
                    # callsign and looked up on QRZ 53 times overnight.
                    unlocked_states = {"search", "lost", "header", ""}
                    call = rx_line_callsign(parts, unlocked_states) or \
                        rx_line_held_callsign(parts, picotuner_state)
                    if call or rx_line_bare_lock(parts):
                        picotuner_state["locked"] = True
                        # Only what this line says, or the name held for
                        # the SAME frequency (rx_line_held_callsign). Holding
                        # the last name whatever the frequency kept the old
                        # station's callsign after a jump straight to
                        # another while locked (QuickLynx, Martin G8KOE,
                        # 15 Dec 2026: Callsign PA5EN, Service DH1RK).
                        picotuner_state["callsign"] = call
                        picotuner_state["frequency"] = parts[0].rstrip("TB")
                    else:
                        picotuner_state["locked"] = False
                        picotuner_state["callsign"] = ""
                        if parts:
                            picotuner_state["frequency"] = parts[0].rstrip("TB")
                if line.startswith(rx_label_b):
                    # Same format as RX1 — confirmed live: "437.024B G8YTZ".
                    # The trailing letter (T/B here) appears to indicate
                    # which physical plug that receiver is currently on,
                    # not something specific to RX1 vs RX2 — strip either.
                    rx2 = line.replace(rx_label_b, "").strip()
                    picotuner_state_b["online"] = True
                    picotuner_state_b["last_seen"] = time.time()
                    parts = rx2.split()
                    # Same set as RX1 above - see the note there on
                    # "header".
                    unlocked_states = {"search", "lost", "header", ""}
                    call = rx_line_callsign(parts, unlocked_states) or \
                        rx_line_held_callsign(parts, picotuner_state_b)
                    if call or rx_line_bare_lock(parts):
                        picotuner_state_b["locked"] = True
                        # Only what this line says, or the name held for
                        # the SAME frequency (rx_line_held_callsign). Holding
                        # the last name whatever the frequency kept the old
                        # station's callsign after a jump straight to
                        # another while locked (QuickLynx, Martin G8KOE,
                        # 15 Dec 2026: Callsign PA5EN, Service DH1RK).
                        picotuner_state_b["callsign"] = call
                        picotuner_state_b["frequency"] = parts[0].rstrip("TB")
                    else:
                        picotuner_state_b["locked"] = False
                        picotuner_state_b["callsign"] = ""
                        if parts:
                            picotuner_state_b["frequency"] = parts[0].rstrip("TB")
                if line.startswith("Software"):
                    picotuner_state["firmware"] = line.split()[-1] if line.split() else ""
        
        except socket.timeout:
            if time.time() - picotuner_state["last_seen"] > 10:
                picotuner_state["online"] = False
                picotuner_state["locked"] = False
            if time.time() - picotuner_state_b.get("last_seen", 0) > 10:
                picotuner_state_b["online"] = False
                picotuner_state_b["locked"] = False
        except Exception as e:
            if sock:
                try: sock.close()
                except: pass
                sock = None
            if time.time() - picotuner_state["last_seen"] > 10:
                picotuner_state["online"] = False
            time.sleep(1)

MER_PUBLISH_PATH = "/tmp/lynx_tuner_mer.json"

HEVC_RESTART_DIAGNOSTIC_MODE = False  # Diagnostic complete - live evidence confirmed the decoder
# genuinely self-recovers from bursts up to 6 errors with no freeze and no growing buffer delay
# (Cache: stayed 0.0-0.4s throughout, playback_delay never fired). The restart trigger was firing
# on things that would have cleared themselves - see ERROR_THRESHOLD below, raised accordingly.
HEVC_DIAGNOSTIC_LOG_PATH = "/tmp/hevc_error_diagnostic.log"

DELAY_RESTART_DIAGNOSTIC_MODE = False  # Diagnostic complete - unlike the HEVC trigger, this one
# appears to be catching something genuinely real: live evidence showed the gap stuck at exactly
# 4.0s, completely unchanging, for 28+ seconds with no sign of recovering on its own - both
# playback and buffered position frozen together, not a decoder hiccup that clears itself. The
# normal restart trigger was legitimate and stays active. Also revealed a real gap in
# DELAY_EMERGENCY_THRESHOLD_SECS's design: it was built to catch a gap that GROWS large, but
# never accounts for a gap that STAYS STUCK at a modest, non-growing value indefinitely - the
# emergency safety net would never have fired in this exact scenario. Left the emergency
# threshold in place as a backstop for a different, more severe failure mode, but it should not
# be relied on as the only protection while this flag is False.
DELAY_DIAGNOSTIC_LOG_PATH = "/tmp/delay_diagnostic.log"
# A gap this large, sustained AND with playback frozen, is unambiguously
# bad. The frozen-playback condition is not optional: a gap this size is
# ordinary at a low bitrate, because --demuxer-max-bytes is a BYTE cap
# and the time it represents scales inversely with the rate - about 2.7s
# at 1.5 Mb/s, about 28s at the 0.15 Mb/s a narrowband Knucker Remote Rx
# delivers. Without the test this fired continuously on a healthy
# picture (23 Nov 2026).
DELAY_EMERGENCY_THRESHOLD_SECS = 20.0
DELAY_EMERGENCY_CONSECUTIVE_CHECKS = 5        # ...for this many consecutive checks (~10s) always restarts

# ── Video badges: what is received (IN), what HDMI sends (OUT) ───
# See patch_video_badges.py for the reasoning. One thread polls both
# every few seconds and caches the answer; /api/status only reads it.
VIDEO_BADGE_POLL_SECS = 3.0
video_in_info = None     # dict, or None when nothing is decoding
video_out_info = []      # one dict per enabled output, [] if unknown
_video_badge_lock = threading.Lock()


def _parse_wlr_randr(text):
    """Every ENABLED output and its current mode, from plain wlr-randr
    output. Plain text rather than --json: bookworm's wlr-randr (0.2)
    has no --json, and the layout below is the same in every version.

        HDMI-A-1 "LG Electronics LG HDR 4K ..."
          Enabled: yes
          Modes:
            3840x2160 px, 50.000000 Hz (current)
    """
    outputs, cur = [], None
    for line in text.splitlines():
        if line and not line[0].isspace():
            cur = {"name": line.split()[0], "enabled": True,
                   "width": None, "height": None, "refresh": None}
            outputs.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("Enabled:"):
            cur["enabled"] = s.split(":", 1)[1].strip() == "yes"
        elif "current" in s and " px" in s:
            m = re.match(r"(\d+)x(\d+)\s+px,\s+([\d.]+)\s+Hz", s)
            if m:
                cur["width"], cur["height"] = int(m.group(1)), int(m.group(2))
                cur["refresh"] = round(float(m.group(3)), 3)
    return [o for o in outputs if o["enabled"] and o["height"]]


def _read_video_out():
    env = os.environ.copy()
    # The service does not always carry the session's variables, so the
    # same defaults lynx.service itself assumes.
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")
    try:
        out = subprocess.run(["wlr-randr"], capture_output=True, text=True,
                             timeout=3, env=env)
        return _parse_wlr_randr(out.stdout) if out.returncode == 0 else []
    except Exception:
        return []


def _mpv_prop(name):
    r = mpv_query({"command": ["get_property", name]})
    if r and r.get("error") == "success":
        return r.get("data")
    return None


def _read_video_in():
    params = _mpv_prop("video-params")
    if not isinstance(params, dict) or not params.get("h"):
        return None
    fps = _mpv_prop("container-fps")
    shown_fps = _mpv_prop("estimated-vf-fps")
    finfo = _mpv_prop("video-frame-info") or {}
    # Interlaced if the decoder put out twice the stream's frame
    # rate (fields bobbed to frames - see patch_badges_interlace.py),
    # or a frame is still flagged interlaced (not deinterlaced).
    interlaced = bool(finfo.get("interlaced")) or bool(
        fps and shown_fps and abs(float(shown_fps) / float(fps) - 2) < 0.05)
    if not fps:
        fps = shown_fps
    gamma = (params.get("gamma") or "").lower()
    return {
        "width": params.get("w"),
        "height": params.get("h"),
        "fps": round(float(fps), 3) if fps else None,
        "shown_fps": round(float(shown_fps), 3) if shown_fps else None,
        "interlaced": interlaced,
        "display_width": params.get("dw"),
        "codec": (_mpv_prop("video-format") or "").upper() or None,
        "hwdec": _mpv_prop("hwdec-current") or "no",
        # Transfer characteristic: what tells SDR from HDR.
        "range": "PQ" if gamma == "pq" else "HLG" if gamma == "hlg" else "SDR",
        "primaries": params.get("primaries"),
        "pixelformat": params.get("hw-pixelformat") or params.get("pixelformat"),
    }


board_info = None        # processor temperature and fan - see patch_board_badge.py
THERMAL_SYSFS = os.environ.get("LYNX_THERMAL_SYSFS", "/sys/class")


def _read_board():
    """Processor temperature and fan speed, from the kernel. Prefers the
    ROCK's soc-thermal or the Pi's cpu-thermal sensor, otherwise the
    first one. None if there is no sensor at all."""
    import glob as _glob
    def _rd(p):
        with open(p) as f:
            return f.read().strip()
    zones = {}
    for z in sorted(_glob.glob(f"{THERMAL_SYSFS}/thermal/thermal_zone*")):
        try:
            zones[_rd(f"{z}/type")] = z
        except OSError:
            pass
    if not zones:
        return None
    sensor = next((n for n in ("soc-thermal", "cpu-thermal") if n in zones),
                  next(iter(zones)))
    try:
        temp_c = round(int(_rd(f"{zones[sensor]}/temp")) / 1000.0, 1)
    except (OSError, ValueError):
        return None
    info = {"temp_c": temp_c, "sensor": sensor,
            "fan_pwm": None, "fan_pct": None, "fan_rpm": None}
    for h in sorted(_glob.glob(f"{THERMAL_SYSFS}/hwmon/hwmon*")):
        try:
            if _rd(f"{h}/name") not in ("pwmfan", "pwm-fan", "cooling_fan"):
                continue
            pwm = int(_rd(f"{h}/pwm1"))
            info["fan_pwm"] = pwm
            info["fan_pct"] = round(pwm * 100 / 255)
            try:
                info["fan_rpm"] = int(_rd(f"{h}/fan1_input"))
            except (OSError, ValueError):
                pass
            break
        except (OSError, ValueError):
            continue
    return info


def video_badge_monitor():
    global video_in_info, video_out_info, board_info
    while True:
        try:
            outs = _read_video_out()
            vin = _read_video_in()
            brd = _read_board()
            with _video_badge_lock:
                board_info = brd
                video_out_info = outs
                video_in_info = vin
        except Exception as e:
            print(f"[video_badges] {e}")
        time.sleep(VIDEO_BADGE_POLL_SECS)


# ── Screen presence (see patch_mpv_screen_return.py) ─────────────
DRM_SYSFS = os.environ.get("LYNX_DRM_SYSFS", "/sys/class/drm")


def screen_connected() -> bool:
    """True unless the kernel says no display is connected. Connector
    status files present and none "connected" means no screen - a
    monitor switched to another input or asleep. No status files at
    all means assume a screen, i.e. behave exactly as before.
    The SRT virtual screen counts as a screen: it asks for frames."""
    if os.path.exists(lynx_screen_output.VIRTUAL_MARKER):
        return True
    states = []
    try:
        for name in os.listdir(DRM_SYSFS):
            if not name.startswith("card") or "-" not in name or "Writeback" in name:
                continue
            try:
                with open(os.path.join(DRM_SYSFS, name, "status")) as f:
                    states.append(f.read().strip())
            except OSError:
                pass
    except OSError:
        return True
    return (not states) or ("connected" in states)


def _mpv_has_picture_problem() -> bool:
    """mpv is playing something with a video track, but has no picture.
    False when mpv is not running, the source has no video, or all is
    well."""
    vp = mpv_query({"command": ["get_property", "video-params"]})
    if vp and vp.get("error") == "success" and isinstance(vp.get("data"), dict) \
            and vp["data"].get("h"):
        return False
    tl = mpv_query({"command": ["get_property", "track-list"]})
    if not tl or tl.get("error") != "success":
        return False          # no mpv answering: nothing to fix here
    return any(t.get("type") == "video" for t in (tl.get("data") or []))


def _reapply_refresh_rate(reason: str = "came back") -> Optional[bool]:
    """Puts the screen at the configured refresh rate, at its current size.

    Called when Lynx starts, when the setting is saved, and when a
    screen comes back (a monitor coming back is driven at its own
    preferred mode: 60 Hz on an LG 27UK850, 60 Hz on an ATEM). A listed
    mode at the current size first, then, on the ROCK and Pi 5 only, a
    custom mode - the same rule as lynx_start.sh.

    Every board for a listed mode (3 Nov 2026): the Refresh rate setting
    is offered on every board, and a mode the display itself lists is one
    it has said it accepts. Live, not at the next restart: the size does
    not change, only the rate, which this already did on every screen
    return. Returns True if changed, False if refused, None if nothing
    needed doing (or no screen to ask)."""
    if lynx_screen_output.settings(config)["mode"] == "srt":
        return None     # the virtual screen's mode is set by lynx_screen_output
    try:
        want = int((config.get('display') or {}).get('refresh_hz', 50) or 50)
    except (TypeError, ValueError):
        want = 50
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")
    try:
        text = subprocess.run(["wlr-randr"], capture_output=True, text=True,
                              timeout=3, env=env).stdout
    except Exception:
        return
    name, modes = None, []
    for line in text.splitlines():
        if line and not line[0].isspace():
            if name:
                break          # first output only
            name = line.split()[0]
            continue
        m = re.match(r"\s+(\d+x\d+) px, ([\d.]+) Hz(.*)", line)
        if m:
            modes.append((m.group(1), float(m.group(2)), "current" in m.group(3)))
    current = next((m for m in modes if m[2]), None)
    if not name or not current:
        return None
    # The height cap first. lynx_start.sh applies it before anything
    # draws, but only if the screen has finished its HDMI handshake by
    # then; this path only ever changed the rate, so a monitor that woke
    # late stayed at its preferred mode (Pi 5 into an LG 4K, 14 Nov 2026:
    # 3840x2160 at 60 Hz with max_height 1080 and 50 Hz saved). The same
    # rule as lynx_start.sh: the wanted rate at the capped height if
    # listed, else the highest rate listed there.
    cap = display_max_height()
    if int(current[0].split("x")[1]) > cap:
        at_cap = [m for m in modes if int(m[0].split("x")[1]) == cap]
        if not at_cap:
            print(f"[screen] {name} at {current[0]} ({reason}) - no {cap}p mode "
                  f"listed, leaving it", flush=True)
            return False
        exact = [m for m in at_cap if round(m[1]) == want]
        pick = (max(exact, key=lambda m: int(m[0].split("x")[0])) if exact
                else max(at_cap, key=lambda m: (m[1], int(m[0].split("x")[0]))))
        r = subprocess.run(["wlr-randr", "--output", name, "--mode",
                            f"{pick[0]}@{pick[1]:.6f}Hz"],
                           capture_output=True, text=True, timeout=5, env=env)
        print(f"[screen] {name} at {current[0]} {current[1]:g} Hz ({reason}) - over the "
              f"{cap}p cap, asked for {pick[0]} {pick[1]:g} Hz: "
              f"{'ok' if r.returncode == 0 else 'not accepted'}", flush=True)
        return r.returncode == 0
    if round(current[1]) == want:
        return None
    res = current[0]
    listed = next((m for m in modes if m[0] == res and round(m[1]) == want), None)
    if not listed and not lynx_platform.CUSTOM_REFRESH_MODES:
        print(f"[screen] {name} at {res} {current[1]:g} Hz ({reason}) - {want} Hz is not "
              f"in its mode list, leaving it", flush=True)
        return False
    args = (["--mode", f"{res}@{listed[1]:.6f}Hz"] if listed
            else ["--custom-mode", f"{res}@{want}Hz"])
    r = subprocess.run(["wlr-randr", "--output", name, *args],
                       capture_output=True, text=True, timeout=5, env=env)
    print(f"[screen] {name} at {res} {current[1]:g} Hz ({reason}) - asked for {want} Hz: "
          f"{'ok' if r.returncode == 0 else 'not accepted'}", flush=True)
    return r.returncode == 0


def _check_mpv_after_mode_change(why: str):
    """After the screen mode changes under a playing mpv: if it has lost
    its picture, restart it on the same source, as a screen return does."""
    src, is_rf = playing_source, playing_source_is_rf
    if not src:
        return
    time.sleep(2)
    if not _mpv_has_picture_problem():
        return
    if tune_lock.acquire(timeout=2):
        try:
            print(f"[screen] mpv lost its picture after {why} - restarting it on {src}",
                  flush=True)
            record_diagnostic_event("refresh_change_restart",
                                    f"mpv lost its picture after {why} - restarted it")
            start_transition_cover()
            time.sleep(0.3)
            restart_mpv(src, is_rf=is_rf)
            wait_for_mpv_rendering()
            end_transition_cover()
        finally:
            tune_lock.release()


def refresh_rate_at_start():
    """Once, as Lynx starts: put the screen at the saved rate. lynx_start.sh
    asks too, before anything draws, but it can run before the display has
    finished its HDMI handshake, and what it says goes nowhere a receiver
    keeps (3 Nov 2026: a Pi 5 into an ATEM sat at 1080p60, its preferred
    mode, with 50 saved and 50 listed, and nothing to say why). Logged here.
    Waits up to a minute for a screen; none, and the screen return does it."""
    deadline = time.time() + 60
    while time.time() < deadline and not screen_connected():
        time.sleep(2)
    time.sleep(5)   # let the compositor finish setting the output up
    if _reapply_refresh_rate("Lynx starting"):
        _check_mpv_after_mode_change("the refresh change at start-up")


# _mpv_prop() comes from patch_video_badges.py.


def _mpv_playback_problem():
    """None if mpv is playing normally (or not running, or paused).
    Otherwise a short reason: playback not moving, or no sound output
    although the source has sound. See patch_screen_return_stall.py."""
    tracks = _mpv_prop("track-list")
    if not isinstance(tracks, list):
        return None                      # no mpv answering
    if _mpv_prop("pause"):
        return None                      # paused on purpose
    has_audio = any(t.get("type") == "audio" and t.get("selected") for t in tracks)
    reasons = []
    if has_audio and not _mpv_prop("current-ao"):
        reasons.append("no sound output")
    t1 = _mpv_prop("playback-time")
    time.sleep(3)
    t2 = _mpv_prop("playback-time")
    if isinstance(t1, (int, float)) and isinstance(t2, (int, float)):
        if t2 - t1 < 0.5:
            reasons.append(f"playback not moving ({t1:.1f}s -> {t2:.1f}s)")
    elif t1 is None and t2 is None:
        reasons.append("no playback position")
    return ", ".join(reasons) or None


def _mpv_state_line():
    """mpv's state in one log line, for working out what went wrong."""
    names = ("playback-time", "core-idle", "paused-for-cache", "pause",
             "current-ao", "audio-device", "eof-reached", "demuxer-cache-idle")
    return " ".join(f"{n}={_mpv_prop(n)!r}" for n in names)


def screen_return_monitor():
    """When a screen comes back: put the refresh rate back, then make
    sure mpv has its picture. An mpv (re)started while no screen was
    connected plays sound but never sets up its video output, and
    nothing else tells it to try again."""
    global mpv_last_started_at
    was = screen_connected()
    while True:
        time.sleep(2)
        try:
            now = screen_connected()
            if now and not was:
                print("[screen] screen back - checking mpv has its picture", flush=True)
                time.sleep(4)   # let the compositor set the output up first
                _reapply_refresh_rate("came back")
                time.sleep(2)
                src = playing_source
                is_rf = playing_source_is_rf
                why, event = None, None
                if src:
                    if _mpv_has_picture_problem():
                        why, event = "mpv has sound but no picture", "screen_back_restart"
                    else:
                        problem = _mpv_playback_problem()
                        if problem:
                            # Log first: this is the evidence for next time.
                            print(f"[screen] mpv stuck ({problem}): {_mpv_state_line()}",
                                  flush=True)
                            mpv_query({"command": ["ao-reload"]})
                            time.sleep(2)
                            problem = _mpv_playback_problem()
                            if problem:
                                why, event = (f"mpv still stuck after reopening sound "
                                              f"({problem})"), "screen_back_stall_restart"
                            else:
                                print("[screen] reopening mpv's sound output fixed it",
                                      flush=True)
                                record_diagnostic_event(
                                    "screen_back_ao_reload",
                                    "screen came back with mpv stuck - reopening its "
                                    "sound output fixed it")
                if why and tune_lock.acquire(timeout=2):
                    try:
                        print(f"[screen] {why} - restarting it on {src}", flush=True)
                        record_diagnostic_event(event,
                                                f"screen came back: {why} - restarted it")
                        start_transition_cover()
                        time.sleep(0.3)
                        restart_mpv(src, is_rf=is_rf)
                        if is_rf:
                            mpv_last_started_at = time.time()
                        wait_for_mpv_rendering()
                        end_transition_cover()
                    finally:
                        tune_lock.release()
            was = now
        except Exception as e:
            print(f"[screen] {type(e).__name__}: {e}", flush=True)


def mpv_decoder_health_monitor():
    """Background thread, RF mode only: watches mpv's own log for two
    related but distinct symptoms of the decoder falling behind, and
    restarts mpv if either recurs - rather than leaving it silently
    stuck (or steadily drifting later and later) while other health
    signals (combiner, tuner status) all look completely normal.

    Only possible to discover after fixing restart_mpv()'s stdout/
    stderr previously going to /dev/null on every restart (see that
    function) - once genuinely captured, mpv's log revealed two
    related, live-observed failure modes:

    1. Repeated "[ffmpeg/video] hevc: Could not find ref with POC N"
       errors clustering in a short window - the decoder losing track
       of a reference frame, observed during a hard freeze. A single
       occurrence is often self-concealing in HEVC decoders; several
       clustered together suggests the decoder's own internal state
       has genuinely diverged from the bitstream.

    2. A persistently growing gap between mpv's own playback position
       and its buffered/demuxed position (the two timestamps in every
       "AV: X / Y" line) - observed separately as "massive delay
       building up" without necessarily a burst of the error above.
       Plausibly the same underlying mechanism (occasional reference-
       frame recovery costing the decoder real processing time) but
       spread out sparsely enough to never cluster past threshold #1 -
       each hiccup adds a little permanent delay rather than causing
       a hard stop.

    Both plausibly stem from switching between tuner A and B mid-GOP,
    unique to diversity mode (non-diversity never switches physical
    sources, so has nothing to misalign).

    These are new hypotheses from evidence only just made visible -
    worth treating the thresholds/windows below as reasonable starting
    points to refine with real data, not finally-tuned constants."""
    ERROR_PATTERN = "Could not find ref"
    ERROR_THRESHOLD = 10    # this many occurrences...
    ERROR_WINDOW = 5.0      # ...within this many seconds triggers a restart. Threshold was 3,
                              # raised to 10 after live diagnostic testing confirmed the decoder
                              # cleanly self-recovers from bursts up to 6 (no freeze, no growing
                              # buffer delay) - the old threshold was firing on things that would
                              # have cleared themselves. Window was 10.0, halved earlier tonight -
                              # evidence under real, dynamic content showed observed freeze
                              # duration closely matching this window, suggesting it was setting
                              # the freeze length rather than mpv's own recovery time. Halved to
                              # reduce worst-case detection latency, now paired with the raised
                              # 10-error threshold above rather than the original 3.
    DELAY_THRESHOLD_SECS = 3.0   # gap between playback and buffered position...
                                 # 3.0 -> 6.0 -> 3.0, and the round trip is the point.
                                 #
                                 # It went up because a healthy stream could reach 3.0 on
                                 # its own: a Remote Rx in good health measures 2.6-2.7s of
                                 # cache with no underrun AND THE CLOCK ADVANCING NORMALLY,
                                 # so routine variation crossed the line and restarted mpv
                                 # for no reason. Fifteen restarts in a few minutes, each
                                 # rendering successfully before being restarted again,
                                 # until the circuit breaker backed off and let a picture
                                 # settle. The restart is also counterproductive: it
                                 # discards the buffer and forces a fresh acquisition,
                                 # which on a five-second GOP costs more delay than it
                                 # recovers.
                                 #
                                 # Every one of those false positives had playback
                                 # advancing, which the trigger now requires to be frozen.
                                 # So the reason for 6.0 no longer applies, and 6.0 had a
                                 # cost: the wedge this trigger was validated against sat
                                 # at a gap of 4.0s, so raising the threshold quietly
                                 # disabled the protection for the exact fault that
                                 # justified it, for two months.
                                 #
                                 # Back at 3.0 with the frozen-playback test: the slow feed
                                 # that provoked all this produces no restarts, and the 4.0s
                                 # wedge is caught again.
    DELAY_CONSECUTIVE_CHECKS = 2  # ...persisting for this many consecutive checks triggers a restart.
                                    # Was 3 - reduced given this trigger was already confirmed (via
                                    # direct diagnostic testing) to catch a genuine, non-self-recovering
                                    # problem, not a false positive - part of trimming a 20+ second
                                    # real-world recovery delay down toward something more reasonable.
    CHECK_INTERVAL = 2.0
    LOG_PATH = "/tmp/mpv.log"
    AV_LINE_RE = re.compile(r'AV:\s*(\d+):(\d+):(\d+)\s*/\s*(\d+):(\d+):(\d+)')

    # Circuit breaker: if restarting mpv isn't actually resolving the
    # condition - it keeps recurring rapidly, restart after restart -
    # that's strong evidence the real problem is upstream of mpv
    # entirely (the combiner falling behind, or the RF signal itself),
    # not mpv's own decoder. A fresh mpv process inherits no state
    # from the last one, so a genuinely mpv-side problem should NOT
    # recur immediately after a restart. Confirmed live as a real
    # failure mode: up to 70 restarts in a few minutes, none of them
    # actually fixing anything - just repeatedly covering and
    # uncovering the screen for no benefit.
    CIRCUIT_BREAKER_THRESHOLD = 5   # this many restarts...
    CIRCUIT_BREAKER_WINDOW = 300.0  # ...within this many seconds (5 min)...
    CIRCUIT_BREAKER_COOLDOWN = 300.0  # ...trips a 5 min cooldown with no further restarts

    def hms_to_secs(h, m, s):
        return int(h) * 3600 + int(m) * 60 + int(s)

    STARTUP_GRACE_SECS = 12.0   # no evaluation at all for this long after mpv starts -
                                  # covers mpv's own normal initial buffering, which can
                                  # legitimately show a temporarily large playback/buffered
                                  # gap that isn't a real problem

    last_size = 0
    recent_error_times = []
    high_delay_streak = 0
    emergency_delay_streak = 0
    recent_restart_times = []
    breaker_tripped_until = 0.0
    # The playback position at the previous reading, and when that was.
    # A high gap on its own does not mean a wedged decoder: a slow feed
    # has a high gap with playback advancing perfectly well. What a
    # wedge actually looks like is a gap that stays put with playback
    # frozen, which is exactly what the 11 Nov diagnostic recorded.
    last_playback = None
    last_playback_at = 0.0
    last_slow_feed_note_at = 0.0

    while True:
        time.sleep(CHECK_INTERVAL)
        try:
            # No screen: playback stalls by design (nothing asks for
            # frames), which is not a decoder fault.
            if current_mode != "rf" or not mpv_running_for_rf or not screen_connected():
                last_size = 0
                recent_error_times = []
                high_delay_streak = 0
                emergency_delay_streak = 0
                last_playback = None
                continue
            try:
                size = os.path.getsize(LOG_PATH)
            except OSError:
                continue
            if size < last_size:
                # restart_mpv() truncates this file on every restart -
                # a smaller size means a genuinely new mpv instance,
                # not something to interpret as an error.
                last_size = 0
                recent_error_times = []
                high_delay_streak = 0
                emergency_delay_streak = 0
                # A new mpv instance starts its playback clock again,
                # so the previous position says nothing about this one.
                last_playback = None
            if size == last_size:
                continue
            # A second programme chosen by hand (Lynx-Tx's stills carousel)
            # shows a new picture every few seconds and has no sound, so
            # its playback clock creeps forward in jumps: to these checks
            # that is a stall, and they restarted mpv every half minute
            # (10 Nov 2026). Left alone while one is being watched.
            if (programme_wanted and not programme_wanted.get("first")) or \
                    time.time() - max(mpv_last_started_at, programme_switched_at) < STARTUP_GRACE_SECS:
                # Still within the startup grace window - advance our
                # read position so nothing backlogs, but don't evaluate
                # anything yet.
                last_size = size
                continue
            with open(LOG_PATH) as f:
                f.seek(last_size)
                new_content = f.read()
            last_size = size

            now = time.time()
            occurrences = new_content.count(ERROR_PATTERN)
            recent_error_times.extend([now] * occurrences)
            recent_error_times = [t for t in recent_error_times if now - t <= ERROR_WINDOW]

            if HEVC_RESTART_DIAGNOSTIC_MODE and occurrences > 0:
                try:
                    with open(HEVC_DIAGNOSTIC_LOG_PATH, 'a') as f:
                        f.write(f"{utc_now_iso()}  "
                                f"+{occurrences} new (total in window: {len(recent_error_times)})\n")
                except OSError:
                    pass

            # Check the gap using the LAST "AV:" line in this chunk -
            # the most recent, current reading.
            av_matches = AV_LINE_RE.findall(new_content)
            if av_matches:
                h1, m1, s1, h2, m2, s2 = av_matches[-1]
                playback = hms_to_secs(h1, m1, s1)
                buffered = hms_to_secs(h2, m2, s2)
                gap = buffered - playback
                # Sanity cap: confirmed live that mpv can occasionally
                # misinterpret a corrupted timestamp in the stream as
                # an absurdly long total duration (observed: 27+
                # hours) rather than a genuine buffered position. Given
                # the demuxer's own small cache cap, a real delay
                # should never plausibly exceed well under a minute -
                # anything wildly larger is a bogus duration reading,
                # not a real one, and must be ignored rather than
                # acted on (it previously triggered a restart every
                # single time, regardless of anything actually wrong).
                GAP_SANITY_CAP_SECS = 60.0
                DRIFT_ACTION_GRACE_SECS = 5.0  # confirmed live: a speed change from the drift
                # correction script can plausibly cause a brief, misleading blip in this gap
                # reading that isn't a genuine new problem - a restart fired 9s after the drift
                # script itself reported catching up, right around when it reverted speed back
                # to normal. Suppress this trigger briefly after any such action rather than
                # mistake our own correction's side effect for something needing a full restart.
                drift_status = get_mpv_drift_status()
                in_drift_grace = False
                if drift_status is not None:
                    # Both last_action_at and t come from mpv's own internal clock
                    # (mp.get_time()), which mpv's own docs describe as "basically
                    # the system time, with an arbitrary offset" - NOT guaranteed to
                    # share an epoch with Python's time.time(). Compare the two
                    # entirely within that same clock domain rather than mixing them.
                    action_age = drift_status.get("t", 0) - drift_status.get("last_action_at", 0)
                    in_drift_grace = 0 <= action_age < DRIFT_ACTION_GRACE_SECS
                if gap > GAP_SANITY_CAP_SECS or in_drift_grace:
                    pass  # ignore this reading entirely - don't affect either streak
                else:
                    if DELAY_RESTART_DIAGNOSTIC_MODE:
                        try:
                            with open(DELAY_DIAGNOSTIC_LOG_PATH, 'a') as f:
                                f.write(f"{utc_now_iso()}  gap={gap:.1f}s\n")
                        except OSError:
                            pass
                    # Is playback actually moving? A wedged decoder
                    # freezes it; a slow feed does not. Measured against
                    # wall-clock time rather than a fixed step, because
                    # these checks are not evenly spaced: the loop only
                    # evaluates when the log has grown.
                    #
                    # This is what let a healthy 0.23 Mb/s narrowband
                    # DVB-T2 Remote Rx be killed every half minute (23
                    # Nov 2026). At that rate the end-to-end delay is
                    # genuinely past a threshold set against a 1.5 Mb/s
                    # DVB-S2 feed, and restarting the decoder blanked a
                    # picture that was working. The circuit breaker
                    # eventually said "likely upstream of mpv", which
                    # was right, but only after five restarts.
                    elapsed = now - last_playback_at
                    if last_playback is None or elapsed < 1.0:
                        # Nothing to compare against yet, or too soon to
                        # tell advancing from frozen. Give it the
                        # benefit of the doubt: the emergency threshold
                        # is the backstop.
                        playback_frozen = False
                    else:
                        playback_frozen = (playback - last_playback) <= 0.2
                    last_playback = playback
                    last_playback_at = now

                    if gap >= DELAY_THRESHOLD_SECS and playback_frozen:
                        high_delay_streak += 1
                    else:
                        if (gap >= DELAY_THRESHOLD_SECS
                                and now - last_slow_feed_note_at >= 60.0):
                            last_slow_feed_note_at = now
                            print(f"[mpv_decoder_health] playback delay is "
                                  f"{gap:.1f}s but playback is advancing - a "
                                  f"slow feed, not a wedged decoder; not "
                                  f"restarting")
                        high_delay_streak = 0
                    # The same test, for the same reason. The emergency
                    # threshold was built to catch a gap that GROWS
                    # without bound, and a gap that is merely LARGE is
                    # not that: at 0.15 Mb/s from a Knucker Remote Rx,
                    # --demuxer-max-bytes=512KiB holds about 28 seconds
                    # of stream, so the gap sits past 20s permanently
                    # while the picture plays perfectly. Restarting
                    # rebuilt the same 28-second buffer and blanked the
                    # picture again, every time.
                    #
                    # Fixing the ordinary threshold this morning and
                    # leaving this one was my oversight: it meant the
                    # frozen-playback test was bypassed by whichever
                    # threshold the bitrate happened to trip first, and
                    # a low enough bitrate always trips this one.
                    if gap >= DELAY_EMERGENCY_THRESHOLD_SECS and playback_frozen:
                        emergency_delay_streak += 1
                    else:
                        emergency_delay_streak = 0

            restart_reason = None
            restart_category = None
            if len(recent_error_times) >= ERROR_THRESHOLD:
                actual_span = max(recent_error_times) - min(recent_error_times)
                if HEVC_RESTART_DIAGNOSTIC_MODE:
                    try:
                        with open(HEVC_DIAGNOSTIC_LOG_PATH, 'a') as f:
                            f.write(f"{utc_now_iso()}  WOULD HAVE RESTARTED HERE - "
                                    f"{len(recent_error_times)} errors, span {actual_span:.1f}s "
                                    f"(diagnostic mode: not actually restarting)\n")
                    except OSError:
                        pass
                    recent_error_times = []  # matches normal post-restart reset, so we keep
                                               # measuring fresh clusters rather than one giant one
                else:
                    restart_reason = (f"{len(recent_error_times)} HEVC reference errors "
                                       f"in {ERROR_WINDOW:.0f}s window (actual span: {actual_span:.1f}s)")
                    restart_category = "decoder_hevc_errors"
            elif emergency_delay_streak >= DELAY_EMERGENCY_CONSECUTIVE_CHECKS:
                # Safety net - always active regardless of diagnostic mode, so
                # testing can never leave the picture stuck indefinitely.
                restart_reason = (f"playback delay stayed >= {DELAY_EMERGENCY_THRESHOLD_SECS:.0f}s "
                                   f"(EMERGENCY threshold) for {emergency_delay_streak} consecutive checks")
                restart_category = "decoder_playback_delay_emergency"
            elif high_delay_streak >= DELAY_CONSECUTIVE_CHECKS:
                if DELAY_RESTART_DIAGNOSTIC_MODE:
                    try:
                        with open(DELAY_DIAGNOSTIC_LOG_PATH, 'a') as f:
                            f.write(f"{utc_now_iso()}  WOULD HAVE RESTARTED HERE - delay stayed "
                                    f">= {DELAY_THRESHOLD_SECS:.0f}s for {high_delay_streak} "
                                    f"consecutive checks (diagnostic mode: not actually restarting)\n")
                    except OSError:
                        pass
                    high_delay_streak = 0  # matches normal post-restart reset
                else:
                    restart_reason = (f"playback delay stayed >= {DELAY_THRESHOLD_SECS:.0f}s for "
                                       f"{high_delay_streak} consecutive checks")
                    restart_category = "decoder_playback_delay"

            if restart_reason:
                now2 = time.time()
                if now2 < breaker_tripped_until:
                    # Circuit breaker is active - skip restarting, but
                    # still clear the triggering condition's own state
                    # so we don't re-trip the instant the cooldown ends
                    # on stale, already-counted evidence.
                    recent_error_times = []
                    high_delay_streak = 0
                    emergency_delay_streak = 0
                elif tune_lock.acquire(timeout=2):
                    try:
                        print(f"[mpv_decoder_health] {restart_reason} - restarting mpv for a fresh decoder")
                        start_transition_cover()
                        time.sleep(0.3)
                        # Was: hardcoded to Rx1's port outside diversity
                        # mode, regardless of what tri_watch actually
                        # wanted displayed - see current_rf_target_port()'s
                        # own docstring for the confirmed, real bug this
                        # caused.
                        restart_mpv(f"udp://@:{current_rf_target_port()}")
                        rendering_confirmed = wait_for_mpv_rendering()  # real rendering, not a guess
                        record_diagnostic_event(restart_category, restart_reason)
                        if rendering_confirmed:
                            # Same safety margin as the stream-mode restart
                            # path (§5.5) - mpv's log confirming rendering
                            # doesn't guarantee the compositor has actually
                            # painted a frame yet (a sub-0.5s gap). Unlike
                            # the initial lock-triggered start,
                            # mpv_running_for_rf is already True and never
                            # changes here, so there's no incidental
                            # protection from the overlay's own status-poll
                            # staleness - confirmed live as a genuine,
                            # repeatable desktop flash without this.
                            time.sleep(0.3)
                            end_transition_cover()
                        else:
                            # Confirmed live as a genuine bug when this return
                            # value was ignored: the cover would come off
                            # anyway, exposing the desktop/terminal until mpv
                            # eventually caught up. Leaving the cover up here
                            # means the NEXT decoder-health check (or the RF
                            # lifecycle monitor, or drift monitor) picks this
                            # up rather than silently showing a blank/stale
                            # screen behind an already-removed cover.
                            print("[mpv_decoder_health] mpv did not confirm rendering in time - "
                                  "keeping the cover up")
                            record_diagnostic_event("decoder_render_not_confirmed",
                                              f"restart for '{restart_reason}' did not confirm "
                                              f"rendering within the timeout", count_as_mpv_restart=False)

                        recent_restart_times.append(now2)
                        recent_restart_times = [t for t in recent_restart_times if now2 - t <= CIRCUIT_BREAKER_WINDOW]
                        if len(recent_restart_times) >= CIRCUIT_BREAKER_THRESHOLD:
                            breaker_tripped_until = now2 + CIRCUIT_BREAKER_COOLDOWN
                            recent_restart_times = []
                            print(f"[mpv_decoder_health] Circuit breaker tripped - "
                                  f"{CIRCUIT_BREAKER_THRESHOLD} restarts within "
                                  f"{CIRCUIT_BREAKER_WINDOW:.0f}s clearly aren't resolving "
                                  f"whatever's actually wrong (likely upstream of mpv) - "
                                  f"backing off for {CIRCUIT_BREAKER_COOLDOWN:.0f}s")
                            record_diagnostic_event("decoder_circuit_breaker_tripped",
                                                     f"{CIRCUIT_BREAKER_THRESHOLD} restarts in "
                                                     f"{CIRCUIT_BREAKER_WINDOW:.0f}s - backing off "
                                                     f"{CIRCUIT_BREAKER_COOLDOWN:.0f}s",
                                                     count_as_mpv_restart=False)
                        last_size = 0  # restart_mpv() genuinely truncated the log - reset tracking to match
                    finally:
                        tune_lock.release()
                recent_error_times = []
                high_delay_streak = 0
                emergency_delay_streak = 0
        except Exception as e:
            print(f"[mpv_decoder_health] error: {e}")

def _get_process_rss_mb(pid: int):
    """Reads a process's resident set size in MB directly from /proc -
    no external dependency (e.g. psutil) needed for this."""
    try:
        with open(f'/proc/{pid}/status') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        return None
    return None

def _find_overlay_pid():
    try:
        out = subprocess.run(['pgrep', '-f', 'lynx_overlay.py'],
                              capture_output=True, text=True, timeout=2)
        pids = [p for p in out.stdout.strip().split('\n') if p]
        return int(pids[0]) if pids else None
    except Exception:
        return None

def memory_rss_monitor():
    """Background thread: periodically logs this process's own RSS and
    the overlay's RSS. Confirmed useful directly: a single, one-off `ps`
    snapshot can show current size but not growth - there's no way to
    tell "always been this size" from "climbing since boot" without an
    earlier data point already on record. This gives every future
    memory-leak question a real trend to look back at, rather than
    needing a fresh measurement with nothing to compare it against."""
    INTERVAL_SECS = 300  # 5 minutes - frequent enough to catch a real
                         # trend developing, infrequent enough not to
                         # add noise to the log
    self_pid = os.getpid()
    while True:
        time.sleep(INTERVAL_SECS)
        try:
            app_rss = _get_process_rss_mb(self_pid)
            overlay_pid = _find_overlay_pid()
            overlay_rss = _get_process_rss_mb(overlay_pid) if overlay_pid else None
            app_str = f"{app_rss:.1f}MB" if app_rss is not None else "unavailable"
            overlay_str = f"{overlay_rss:.1f}MB" if overlay_rss is not None else "unavailable"
            print(f"[memory_rss] lynx_app.py: {app_str}  overlay: {overlay_str}")
        except Exception as e:
            print(f"[memory_rss] monitor error: {type(e).__name__}: {e}")

DIAL_DISCOVERY_PORT = 9998
DIAL_DISCOVERY_MAGIC = "LYNX_DISCOVER_V1"

def _get_local_ip():
    """Best-effort local IP for the discovery response - opens a UDP
    socket 'connected' to a public address (no packets actually sent
    for UDP connect()) purely to ask the OS which local IP would be
    used for outbound traffic. The standard, portable way to find this
    without parsing interface lists directly."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        return s.getsockname()[0]
    except Exception:
        return '127.0.0.1'
    finally:
        s.close()

def dial_discovery_responder():
    """Background thread: answers M5Dial auto-discovery requests.
    Listens for a UDP broadcast carrying the fixed magic string below,
    and replies - unicast, straight back to the sender's own address,
    not broadcast - with this receiver's name, callsign, IP, and
    actual configured API port, so a Dial on the same subnet can find
    and start polling Lynx without any manual IP entry.

    Deliberately minimal: checks the magic string for an exact match
    and ignores anything else outright, rather than attempting to
    parse arbitrary broadcast traffic that happens to land on this
    port - matches the same discipline used for the Picotuner's own
    $-field parsing elsewhere in this file."""
    sock = None
    while True:
        try:
            if sock is None:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.settimeout(5)
                sock.bind(('', DIAL_DISCOVERY_PORT))
            data, addr = sock.recvfrom(1024)
            if data.decode(errors='replace').strip() != DIAL_DISCOVERY_MAGIC:
                continue  # not a genuine discovery request - ignore silently
            web_cfg = config.get('web', {})
            response = json.dumps({
                "name": config.get('site', {}).get('name', 'Lynx Receiver'),
                "callsign": config.get('site', {}).get('callsign', ''),
                "ip": _get_local_ip(),
                "api_port": web_cfg.get('port', 8080),
            })
            sock.sendto(response.encode(), addr)
            print(f"[dial_discovery] answered a discovery request from {addr[0]}")
        except socket.timeout:
            pass
        except Exception as e:
            print(f"[dial_discovery] error: {type(e).__name__}: {e}")
            if sock:
                try: sock.close()
                except: pass
                sock = None
            time.sleep(1)

def mpv_drift_monitor():
    """Background thread: watches the drift-correction status file
    (written by lynx_drift_correction.lua) for state transitions and
    logs them to the same diagnostics timeline as everything else -
    a running commentary of when drift was detected and corrected,
    not just a snapshot of the current state. Nudges/drop-buffers are
    not counted as mpv restarts, since the process itself is never
    killed/relaunched for either.

    Also handles the hard-freeze signal directly: confirmed live that
    routing a genuine freeze through the full tiered drift-correction
    sequence (nudge -> drop-buffers -> breaker cooldown -> more
    nudging) before ever reaching a full restart added real, unhelpful
    delay - none of those steps can fix playback that isn't advancing
    at all. When the Lua script confirms a hard freeze, this restarts
    mpv immediately rather than waiting for the separate, slower
    playback-delay trigger to independently notice and confirm the
    same thing. Poll interval reduced from 2.0 to 1.0s given this now
    carries a time-critical signal, not just diagnostic logging."""
    POLL_SECS = 1.0
    last_nudge_active = False
    last_drop_buffers_count = 0
    last_breaker_active = False
    last_handled_hard_freeze_at = 0.0

    # Circuit breaker for the hard-freeze restart path. Thresholds are
    # now read fresh from config each time (see below) rather than
    # hardcoded, so they're tunable from /config without a restart.
    # Confirmed live (2026-07-21): the original fixed-cooldown design
    # suppressed every restart for ~6 minutes while the combiner's own
    # output had already been fully clean for over a minute - once
    # tripped, this now checks that condition before each retry rather
    # than blindly waiting out a fixed timer either way.
    recent_hard_freeze_restarts = []
    hard_freeze_breaker_tripped_until = 0.0
    last_condition_retry_at = 0.0  # floor for how often a condition-based
                                     # early retry can happen, even if the
                                     # combiner looks clean throughout -
                                     # guards against a tight loop if that
                                     # signal itself is flapping

    while True:
        time.sleep(POLL_SECS)
        try:
            status = get_mpv_drift_status()
            if status is None:
                continue

            nudge_active = status.get("nudge_active", False)
            drift_secs = status.get("estimated_drift_secs", 0.0)
            drop_buffers_count = status.get("drop_buffers_count", 0)
            breaker_active = status.get("breaker_active", False)
            hard_freeze_detected_at = status.get("hard_freeze_detected_at", 0.0)

            if nudge_active and not last_nudge_active:
                record_diagnostic_event("drift_nudge_started",
                                         f"estimated drift {drift_secs:.2f}s - speed nudged to catch up",
                                         count_as_mpv_restart=False)
            elif not nudge_active and last_nudge_active:
                record_diagnostic_event("drift_nudge_stopped",
                                         "caught up to live - speed back to normal",
                                         count_as_mpv_restart=False)
            last_nudge_active = nudge_active

            if drop_buffers_count > last_drop_buffers_count:
                fired = drop_buffers_count - last_drop_buffers_count
                record_diagnostic_event("drift_drop_buffers",
                                         f"fired {fired} time(s) - drift exceeded the nudge-only "
                                         f"threshold, forced an immediate resync",
                                         count_as_mpv_restart=False)
            last_drop_buffers_count = drop_buffers_count

            if breaker_active and not last_breaker_active:
                record_diagnostic_event("drift_breaker_tripped",
                                         "repeated drop-buffers calls weren't resolving the "
                                         "issue - suppressed for a cooldown, external restart "
                                         "monitor takes over if needed",
                                         count_as_mpv_restart=False)
            last_breaker_active = breaker_active

            # Streams count too, not just RF. This was gated to
            # `current_mode == "rf" and mpv_running_for_rf`, so a frozen
            # STREAM was detected by the Lua script, wrote
            # hard_freeze_detected_at, and then nothing ever read it -
            # the flag sat set while the picture stayed frozen. Confirmed
            # twice on a real receiver watching a BATC stream: five
            # drop-buffers resyncs, the breaker tripping with "external
            # restart monitor takes over if needed", and then silence for
            # an hour and forty minutes. The restart monitor was the very
            # thing that never took over.
            hard_freeze_target = None
            hard_freeze_is_rf = True
            if current_mode == "rf" and mpv_running_for_rf:
                hard_freeze_target = f"udp://@:{current_rf_target_port()}"
            elif current_mode == "stream" and current_stream_url:
                hard_freeze_target = current_stream_url
                # is_rf=False, exactly as the normal stream path calls
                # it - the flag changes how mpv is set up for a remote
                # source rather than a local Picotuner port.
                hard_freeze_is_rf = lynx_hub_list.is_hub_url(current_stream_url)

            if (hard_freeze_detected_at > 0 and
                    hard_freeze_detected_at != last_handled_hard_freeze_at and
                    hard_freeze_target and not screen_connected()):
                # No screen: nothing asks mpv for frames, so playback
                # stopping is expected. Restarting here would start an
                # mpv that cannot set up its picture at all - see
                # patch_mpv_screen_return.py.
                print("[mpv_drift] playback stopped with no screen connected - "
                      "expected, not restarting")
                last_handled_hard_freeze_at = hard_freeze_detected_at
            if (hard_freeze_detected_at > 0 and
                    hard_freeze_detected_at != last_handled_hard_freeze_at and
                    hard_freeze_target and
                    mpv_transitioning):
                # A source switch is in progress. mpv was killed
                # deliberately, so playback stopping is expected, not a
                # freeze - and restarting it here lands on top of the
                # switch already underway. Confirmed as a real, repeating
                # fault: every stream switch in the diagnostics log was
                # preceded seconds earlier by a hard-freeze restart and a
                # "did not confirm rendering" immediately after it, with
                # user_stream_start (recorded only once the switch
                # genuinely completes) arriving last.
                #
                # Marked handled rather than left pending: leaving it
                # would simply fire the moment the cover comes down,
                # moving the same race one step later. A freeze that is
                # still genuinely present afterwards raises a fresh
                # hard_freeze_detected_at from the Lua script and is
                # caught then, on its own merits.
                print("[mpv_drift] hard freeze flag seen during a source "
                      "switch - expected while mpv is being replaced, "
                      "ignoring")
                last_handled_hard_freeze_at = hard_freeze_detected_at

            elif (hard_freeze_detected_at > 0 and
                    hard_freeze_detected_at != last_handled_hard_freeze_at and
                    hard_freeze_target):
                now2 = time.time()
                div_cfg = config.get('diversity', {})
                breaker_enabled = div_cfg.get('hard_freeze_breaker_enabled', True)
                breaker_threshold = div_cfg.get('hard_freeze_breaker_threshold', 5)
                breaker_window = div_cfg.get('hard_freeze_breaker_window_secs', 300.0)
                breaker_cooldown = div_cfg.get('hard_freeze_breaker_cooldown_secs', 300.0)
                required_clean = div_cfg.get('hard_freeze_breaker_required_clean_secs', 2.0)
                min_retry_interval = div_cfg.get('hard_freeze_breaker_min_retry_interval_secs', 5.0)

                should_suppress = False
                early_retry = False
                if breaker_enabled and now2 < hard_freeze_breaker_tripped_until:
                    # Nominally tripped - but check the combiner's own
                    # tight, immediate signal before blindly suppressing.
                    # Genuinely clean output ends this early; anything
                    # else (or retrying too soon) keeps it suppressed.
                    stats = read_diversity_stats() if diversity_enabled else None
                    seconds_clean = stats.get('seconds_since_bad_segment') if stats else None
                    condition_met = seconds_clean is not None and seconds_clean >= required_clean
                    rate_limited = (now2 - last_condition_retry_at) < min_retry_interval
                    if condition_met and not rate_limited:
                        early_retry = True
                        last_condition_retry_at = now2
                    else:
                        should_suppress = True

                if should_suppress:
                    detail = ("hard freeze detected but the restart breaker is active - "
                              "repeated restarts weren't resolving this")
                    stats = read_diversity_stats() if diversity_enabled else None
                    seconds_clean = stats.get('seconds_since_bad_segment') if stats else None
                    if seconds_clean is not None:
                        detail += f" (combiner output clean for {seconds_clean:.1f}s, needs {required_clean:.1f}s)"
                    record_diagnostic_event("drift_hard_freeze_suppressed", detail,
                                             count_as_mpv_restart=False)
                elif tune_lock.acquire(timeout=2):
                    try:
                        if early_retry:
                            record_diagnostic_event("drift_hard_freeze_early_retry",
                                                     "restart breaker nominally still active, but the "
                                                     "combiner's own output has genuinely been clean for "
                                                     f"at least {required_clean:.1f}s - retrying now rather "
                                                     "than waiting out the rest of the cooldown")
                        else:
                            record_diagnostic_event("drift_hard_freeze_restart",
                                                     "playback stopped advancing entirely - "
                                                     "restarting immediately rather than waiting on "
                                                     "the slower playback-delay trigger")
                        start_transition_cover()
                        time.sleep(0.3)
                        # Was: hardcoded to Rx1's port outside diversity
                        # mode, regardless of what tri_watch actually
                        # wanted displayed - the same bug as the
                        # playback-delay trigger above, confirmed as the
                        # real, reproduced cause of "restart did not
                        # confirm rendering" specifically during
                        # tri_watch Rx2 sessions.
                        # Whichever source is actually playing - an RF port or a
                        # stream URL. See hard_freeze_target above.
                        restart_mpv(hard_freeze_target, is_rf=hard_freeze_is_rf)
                        rendering_confirmed = wait_for_mpv_rendering()  # real rendering, not a guess
                        if rendering_confirmed:
                            # Same safety margin as the stream-mode restart
                            # path (§5.5) and the decoder-health path above -
                            # confirmed live twice tonight as the direct
                            # source of a real, repeatable desktop flash
                            # without this: mpv_running_for_rf stays True
                            # throughout a hard-freeze restart, so the
                            # overlay's own status-poll staleness gives no
                            # incidental protection here at all.
                            time.sleep(0.3)
                            end_transition_cover()
                        else:
                            print("[mpv_drift] mpv did not confirm rendering in time after "
                                  "hard-freeze restart - keeping the cover up")
                            record_diagnostic_event("hard_freeze_render_not_confirmed",
                                              "restart did not confirm rendering within the timeout",
                                              count_as_mpv_restart=False)

                        if breaker_enabled:
                            recent_hard_freeze_restarts.append(now2)
                            recent_hard_freeze_restarts[:] = [
                                t for t in recent_hard_freeze_restarts
                                if now2 - t <= breaker_window]
                            if len(recent_hard_freeze_restarts) >= breaker_threshold:
                                hard_freeze_breaker_tripped_until = now2 + breaker_cooldown
                                recent_hard_freeze_restarts.clear()
                                record_diagnostic_event("drift_hard_freeze_breaker_tripped",
                                                         f"{breaker_threshold} hard-freeze "
                                                         f"restarts within {breaker_window:.0f}s "
                                                         f"- backing off for up to {breaker_cooldown:.0f}s "
                                                         f"(sooner if the combiner's own output confirms "
                                                         f"it's genuinely clean again)",
                                                         count_as_mpv_restart=False)
                    finally:
                        tune_lock.release()
                last_handled_hard_freeze_at = hard_freeze_detected_at
        except Exception as e:
            print(f"[mpv_drift_monitor] error: {e}")

def picotuner_modcod_monitor():
    """Background thread: logs modcod changes for both tuners to the
    diagnostics timeline. Exists specifically to test a live hypothesis:
    that a slow lock after a long idle period is caused by the
    Picotuner's own demodulator falsely locking onto an unexpected
    modcod (e.g. 8PSK/16APSK rather than the expected QPSK) while
    scanning with no real signal present, then taking longer than
    usual to recover from that false lock. This doesn't fix anything -
    the modcod detection itself is entirely inside the Picotuner's own
    firmware, outside anything Lynx controls - but it turns "what did
    the OSD seem to show" into a concrete, timestamped sequence."""
    POLL_SECS = 1.0
    last_modcod_a = None
    last_modcod_b = None

    while True:
        time.sleep(POLL_SECS)
        try:
            modcod_a = picotuner_state.get("modcod") or None
            modcod_b = picotuner_state_b.get("modcod") or None

            if modcod_a and modcod_a != last_modcod_a:
                record_diagnostic_event("modcod_change_a", f"Tuner A: {modcod_a}",
                                         count_as_mpv_restart=False)
                last_modcod_a = modcod_a
            if modcod_b and modcod_b != last_modcod_b:
                record_diagnostic_event("modcod_change_b", f"Tuner B: {modcod_b}",
                                         count_as_mpv_restart=False)
                last_modcod_b = modcod_b
        except Exception as e:
            print(f"[picotuner_modcod] error: {e}")

def picotuner_connectivity_monitor():
    """Background thread: tracks Picotuner online/offline transitions
    (its status broadcast stopping/resuming entirely - a more severe
    condition than just losing signal lock) with the same hysteresis
    pattern as the overlay's own ONLINE_STABLE_POLLS, and logs
    transitions to the same diagnostics timeline as mpv events.

    Directly addresses a live-observed gap: a Wi-Fi connectivity
    event's full progression (lock lost -> brief recovery -> HEVC
    errors -> Picotuner offline) could previously only be reconstructed
    by manually cross-referencing what appeared on the OSD against the
    mpv event log by eye. With this, the connectivity event itself
    lands on the same timeline, so cause and effect are visible
    directly rather than inferred after the fact."""
    ONLINE_STABLE_POLLS = 3
    POLL_SECS = 2
    online_streak = 0
    offline_streak = 0
    known_online = True  # optimistic start - avoids a spurious "went offline"
                          # event firing before the very first real poll lands

    while True:
        time.sleep(POLL_SECS)
        try:
            raw_online = picotuner_state.get("online", False)
            if raw_online:
                online_streak += 1
                offline_streak = 0
                if online_streak >= ONLINE_STABLE_POLLS and not known_online:
                    record_diagnostic_event("picotuner_online", "status broadcast resumed",
                                             count_as_mpv_restart=False)
                    known_online = True
            else:
                offline_streak += 1
                online_streak = 0
                if offline_streak >= ONLINE_STABLE_POLLS and known_online:
                    record_diagnostic_event("picotuner_offline", "status broadcast stopped",
                                             count_as_mpv_restart=False)
                    known_online = False
        except Exception as e:
            print(f"[picotuner_connectivity] error: {e}")

def mer_publisher():
    """Background thread: periodically writes both tuners' current MER
    to a shared file for the combiner (a separate process) to read.

    Used only for the diversity combiner's MER tie-break: when both
    sources are clean for a given segment (a genuine tie), it prefers
    the stronger signal rather than whichever happened to arrive
    fractionally first. The fast, per-segment clean/error check
    remains the primary, unchanged mechanism for everything else -
    this only ever resolves an otherwise-arbitrary tie.

    Deliberately a separate, simple thread rather than added to the
    existing, already-complex monitor threads - keeps this narrow and
    easy to reason about independently."""
    while True:
        time.sleep(1.0)
        try:
            def to_float(s):
                try:
                    return float(s) if s not in (None, '') else None
                except (ValueError, TypeError):
                    return None
            payload = {
                "mer_a": to_float(picotuner_state.get("mer")),
                "mer_b": to_float(picotuner_state_b.get("mer")),
                "t": time.time(),
            }
            tmp_path = MER_PUBLISH_PATH + ".tmp"
            with open(tmp_path, 'w') as f:
                json.dump(payload, f)
            os.replace(tmp_path, MER_PUBLISH_PATH)  # atomic - the combiner never sees a partial write
        except Exception as e:
            print(f"[mer_publisher] error: {e}")

DIVERSITY_STUCK_UNLOCKED_SECS = 25.0    # how long unlocked-with-margin counts as "stuck"
DIVERSITY_STUCK_MARGIN_THRESHOLD = 0.0  # a positive margin means this SHOULD be locking
DIVERSITY_STUCK_RETUNE_COOLDOWN_SECS = 60.0  # don't re-trigger more often than this
_diversity_stuck_since = {"a": None, "b": None}
_diversity_stuck_last_retune = 0.0

def diversity_stuck_lock_monitor():
    """Background thread, diversity mode only: watches for a receiver
    that's genuinely unlocked despite reporting a positive margin -
    see this patch's own module docstring for the full rationale and
    real-hardware evidence behind it."""
    global _diversity_stuck_last_retune
    while True:
        time.sleep(5)
        try:
            if not diversity_enabled:
                _diversity_stuck_since["a"] = None
                _diversity_stuck_since["b"] = None
                continue

            def check(key, state):
                if state.get("locked"):
                    _diversity_stuck_since[key] = None
                    return False
                try:
                    margin = float(state.get("margin", ""))
                except (ValueError, TypeError):
                    _diversity_stuck_since[key] = None
                    return False
                if margin <= DIVERSITY_STUCK_MARGIN_THRESHOLD:
                    _diversity_stuck_since[key] = None
                    return False
                if _diversity_stuck_since[key] is None:
                    _diversity_stuck_since[key] = time.time()
                    return False
                return (time.time() - _diversity_stuck_since[key]) >= DIVERSITY_STUCK_UNLOCKED_SECS

            stuck_a = check("a", picotuner_state)
            stuck_b = check("b", picotuner_state_b)
            # A receiver another device has tuned stops reporting to us,
            # which can look stuck. It isn't ours to recover.
            if stuck_a and _picotuner_taken_over(1):
                stuck_a = False
            if stuck_b and _picotuner_taken_over(2):
                stuck_b = False

            # Only when RF is what the receiver is actually showing.
            # This recovers a stuck tuner by retuning it from the last
            # saved RF state - which, with another source selected,
            # drags the player back to RF and away from what the
            # operator asked for. Confirmed live: selecting DVB-T2 with
            # nothing transmitting reverted to DVB-S2 about a minute
            # later, via this path.
            if current_mode != "rf":
                continue

            if stuck_a or stuck_b:
                now = time.time()
                if now - _diversity_stuck_last_retune < DIVERSITY_STUCK_RETUNE_COOLDOWN_SECS:
                    continue
                last_state = load_last_state()
                if last_state and last_state.get("mode") == "rf" and last_state.get("plug", "").lower() == "diversity":
                    which = "A" if stuck_a else "B"
                    detail = f"Rx {which} unlocked with positive margin for {DIVERSITY_STUCK_UNLOCKED_SECS:.0f}s+ - auto re-tune sent"
                    print(f"Diversity: {detail}")
                    record_diagnostic_event("Diversity: stuck-lock auto-recovery", detail, count_as_mpv_restart=False)
                    _diversity_stuck_last_retune = now
                    _diversity_stuck_since["a"] = None
                    _diversity_stuck_since["b"] = None
                    tune(TuneRequest(
                        freq=last_state["freq"], sr=last_state["sr"],
                        plug=last_state["plug"], lnb_lo_khz=last_state.get("lnb_lo_khz", 0)
                    ))
        except Exception as e:
            print(f"[diversity_stuck_lock_monitor] error: {e}")

def rf_mpv_lifecycle_monitor():
    """Background thread, RF mode only: mpv is only ever STARTED once a
    signal lock has been confirmed stable for a few seconds, and is
    STOPPED again once loss of lock has been confirmed stable.

    This replaces an earlier, more reactive fix (restarting mpv after
    the fact once it was found stuck) with an architectural one: mpv is
    now never left running against a dead/no-signal stream for any
    extended period at all, which eliminates the underlying condition
    that let its own MPEG-TS demuxer get confused in the first place
    (confirmed live: mpv sat with no genuine input for 90+ minutes, then
    failed to properly re-probe once a real signal resumed, silently
    displaying stale, hours-old content despite the combiner and tuner
    status both being genuinely healthy the whole time).

    It also means the overlay's opaque cover - which already displays
    all the useful status/metadata (callsign, MER, modcod) during
    weak-signal acquisition on its own, independent of mpv - is
    genuinely the only thing ever shown until mpv has actually started
    for real, never racing with or exposing whatever mpv last decoded.

    _tune_impl() no longer starts mpv itself for RF tunes; it now just
    ensures nothing is left running against a now-stale target, clears
    mpv_running_for_rf, and leaves the cover up - this function owns
    starting mpv (and clearing the cover) from that point on.
    """
    global mpv_running_for_rf, mpv_last_started_at
    # 10 Nov 2026: mpv now starts on the FIRST lock reading (was 3 s of
    # steady lock), at half-second polls. The 3 s cost every start 3 s, and
    # guarded against false locks that were mostly Lynx misreading the
    # tuner (a lock shown without its service name, fixed the same day).
    # A false lock costs nothing on screen: mpv starts behind the cover,
    # finds no picture, and the cover never lifts.
    LOCK_CONFIRM_POLLS = 1
    LOSS_CONFIRM_POLLS = 6   # ~3s of sustained loss before stopping mpv - avoids stopping on a brief, normal fade.
                               # Was ~6s (POLL_SECS=2) - live testing with a co-channel interference edge case
                               # (two overlapping transmissions) showed the receiver can flicker between locked/
                               # unlocked fast enough that the unbroken streak this requires never completed,
                               # leaving mpv stuck on stale content with neither a stop nor a fresh restart ever
                               # triggering. A shorter window helps but doesn't fully close this if flickering is
                               # faster than even this - worth further testing per Justin's plan.
    POLL_SECS = 0.5

    lock_streak = 0
    loss_streak = 0
    lock_seen_at = None   # first reading of the current lock: for "lock to picture" timing

    while True:
        time.sleep(POLL_SECS)
        try:
            # tri_watch, when enabled, gets its own genuinely separate
            # branch here rather than being skipped entirely - it needs
            # this same lock-confirm/start-mpv machinery just as much
            # as normal RF mode does, just watching whichever receiver
            # tri_watch_target_rcv currently points at (set by the
            # arbitrator) instead of always assuming Rx1. Kept as a
            # fully separate branch, not interleaved with the existing,
            # proven non-tri_watch logic below, specifically to leave
            # that logic completely untouched and at zero added risk.
            if tri_watch_enabled:
                if tri_watch_target_rcv is None:
                    # No RF source is what tri_watch currently wants
                    # displayed (a stream is showing, or it's idle) -
                    # nothing for this monitor to do.
                    lock_streak = 0
                    loss_streak = 0
                    continue
                cfg = config['picotuner']
                target_rcv = tri_watch_target_rcv
                target_state = picotuner_state_b if target_rcv == 2 else picotuner_state
                target_port = picotuner_ts_port('b' if target_rcv == 2 else 'a', cfg)
                raw_locked = target_state.get("locked", False)

                if raw_locked:
                    loss_streak = 0
                    lock_streak += 1
                    if lock_streak >= LOCK_CONFIRM_POLLS and not mpv_running_for_rf:
                        if tune_lock.acquire(timeout=2):
                            try:
                                print(f"[rf_mpv_lifecycle/tri_watch] Confirmed lock on Rx{target_rcv} "
                                      f"after {lock_streak * POLL_SECS}s - starting mpv on {target_port}")
                                restart_mpv(f"udp://@:{target_port}")
                                rendering_confirmed = wait_for_mpv_rendering()
                                if rendering_confirmed:
                                    time.sleep(0.3)
                                    end_transition_cover()
                                    mpv_running_for_rf = True
                                    mpv_last_started_at = time.time()
                                    record_diagnostic_event("rf_lock_confirmed_start",
                                                      f"after {lock_streak * POLL_SECS}s idle (tri_watch Rx{target_rcv})")
                                else:
                                    print("[rf_mpv_lifecycle/tri_watch] mpv did not confirm rendering "
                                          "in time - keeping the cover up and retrying next poll")
                                    record_diagnostic_event("rf_lock_render_not_confirmed",
                                                      "mpv started but did not confirm rendering within "
                                                      "the timeout - will retry (tri_watch)", count_as_mpv_restart=False)
                            finally:
                                tune_lock.release()
                        # If the lock was busy, a user-initiated tune/
                        # stream switch is already in progress and will
                        # itself establish the correct mpv state - try
                        # again next poll.
                else:
                    lock_streak = 0
                    loss_streak += 1
                    if loss_streak >= LOSS_CONFIRM_POLLS and mpv_running_for_rf:
                        if tune_lock.acquire(timeout=2):
                            try:
                                print(f"[rf_mpv_lifecycle/tri_watch] Confirmed loss of lock on Rx{target_rcv} "
                                      "- stopping mpv rather than leaving it running with no data")
                                start_transition_cover()
                                kill_mpv()
                                mpv_running_for_rf = False
                                record_diagnostic_event("rf_loss_confirmed_stop",
                                                  f"after {loss_streak * POLL_SECS}s of confirmed loss (tri_watch Rx{target_rcv})")
                            finally:
                                tune_lock.release()
                continue

            if current_mode != "rf":
                lock_streak = 0
                loss_streak = 0
                mpv_running_for_rf = False  # streaming/idle modes manage mpv themselves
                continue

            # Whichever receiver is actually on screen. Reading the
            # local tuner here would stop mpv when IT lost lock while
            # a Slave was playing quite happily, and restart it onto
            # the wrong source when it came back.
            #
            # This is also what gives a Slave a clean restart when a
            # transmission ends. Without it nothing tells mpv the
            # source went away: it holds reference frames from a
            # stream that stopped and smears them over the new one
            # until a keyframe arrives.
            _lifecycle_active = active_receiver()
            raw_locked = (_lifecycle_active.get("locked", False)
                          if _lifecycle_active else False) or \
                         (diversity_enabled and picotuner_state_b.get("locked", False))
            # A lock read in the first moment after a tune can be the old
            # frequency's: the tuner's next status line (once a second) has
            # not arrived yet. With mpv now started on the first reading,
            # that would start it on nothing and wait out the 8 s render
            # check. So readings start counting 1.5 s after a tune.
            if time.time() - rf_tuned_at < 1.5:
                raw_locked = False

            if raw_locked:
                loss_streak = 0
                lock_streak += 1
                if lock_seen_at is None:
                    lock_seen_at = time.time()
                if lock_streak >= LOCK_CONFIRM_POLLS and not mpv_running_for_rf:
                    if tune_lock.acquire(timeout=2):
                        try:
                            print(f"[rf_mpv_lifecycle] Confirmed lock after "
                                  f"{lock_streak * POLL_SECS}s - starting mpv")
                            mpv_asked_at = time.time()
                            # Same answer as before for diversity and
                            # for receiver A, and the right one for a
                            # Slave. Asking beats deciding again:
                            # current_rf_target_port() exists because
                            # call sites making this choice themselves
                            # is how one of them ended up recovering
                            # onto the wrong receiver's port.
                            restart_mpv(f"udp://@:{current_rf_target_port()}")
                            rendering_confirmed = wait_for_mpv_rendering()  # real rendering, not a guess
                            if rendering_confirmed:
                                # Same safety margin as the other two RF
                                # restart paths and stream mode (§5.5). This
                                # path is currently, incidentally protected
                                # anyway - mpv_running_for_rf transitions
                                # False->True here, and only reaches the
                                # overlay on its next status poll, which
                                # happens to buy enough time on its own. But
                                # that's a side effect of poll timing, not a
                                # deliberate guarantee, so this makes it
                                # correct by design rather than by accident.
                                time.sleep(0.3)
                                end_transition_cover()
                                mpv_running_for_rf = True
                                mpv_last_started_at = time.time()
                                took = time.time() - lock_seen_at
                                print(f"[rf_mpv_lifecycle] lock to picture {took:.1f}s "
                                      f"(waiting for lock reading "
                                      f"{mpv_asked_at - lock_seen_at:.1f}s, mpv to picture "
                                      f"{time.time() - mpv_asked_at:.1f}s)")
                                record_diagnostic_event("rf_lock_confirmed_start",
                                                  f"lock to picture {took:.1f}s")
                            else:
                                # mpv never confirmed real rendering within the
                                # timeout - confirmed live as a genuine bug when
                                # this was ignored: the cover would come off
                                # anyway, exposing the desktop/terminal
                                # underneath until mpv eventually caught up.
                                # Leaving mpv_running_for_rf False here means
                                # the next poll (still locked) naturally
                                # retries the whole start sequence instead,
                                # with the cover staying up throughout.
                                print("[rf_mpv_lifecycle] mpv did not confirm rendering in time - "
                                      "keeping the cover up and retrying next poll")
                                record_diagnostic_event("rf_lock_render_not_confirmed",
                                                  "mpv started but did not confirm rendering within "
                                                  "the timeout - will retry", count_as_mpv_restart=False)
                        finally:
                            tune_lock.release()
                    # If the lock was busy, a user-initiated tune/stream
                    # switch is already in progress and will itself
                    # establish the correct mpv state - try again next poll.
            else:
                lock_streak = 0
                lock_seen_at = None
                loss_streak += 1
                if loss_streak >= LOSS_CONFIRM_POLLS and mpv_running_for_rf:
                    if tune_lock.acquire(timeout=2):
                        try:
                            print("[rf_mpv_lifecycle] Confirmed loss of lock - stopping mpv "
                                  "rather than leaving it running with no data")
                            start_transition_cover()
                            kill_mpv()
                            mpv_running_for_rf = False
                            # mpv is gone, so nothing is left underneath to
                            # hide: lower the cover and let the overlay say
                            # what the receiver is doing (the orange status).
                            # Left up, it stayed until its 30 s cap, hiding the
                            # OSD by design for a switch, and the screen sat
                            # black for half a minute after every loss of
                            # signal (10 Nov 2026, Justin, ROCK 5C).
                            end_transition_cover()
                            record_diagnostic_event("rf_loss_confirmed_stop",
                                              f"after {loss_streak * POLL_SECS}s of confirmed loss")
                        finally:
                            tune_lock.release()
        except Exception as e:
            print(f"[rf_mpv_lifecycle] error: {e}")

# ── Port arithmetic ──────────────────────────────────────────────
# Every port a PicoTuner uses derives from its BASE IP PORT, which the
# board announces in its own broadcast. Base is 9900 normally, or 9904
# when jumpered to present as the SECOND WinterHill unit, and it can be
# set to any even number from xx00 to xx14 by remote command.
#
# Rules from Brian G4EWJ, confirmed live against a genuinely jumpered
# board (2026-08-29):
#
#     command   9920 + receiver number      (NOT base-relative)
#     TS        base + 41, base + 42
#     $ info    (base & ~3) + 1
#     table     base + 4
#
# The $ info rule is the trap. All four receivers of a WinterHill send
# their $ info to ONE port, so the base is masked down to a multiple of
# four first - meaning base 9912 and base 9914 both give 9913, not 9913
# and 9915. Deriving it as base+1 works for 9900 and quietly breaks
# everywhere else.
#
# Lynx previously derived these by subtracting from status_port (9997):
# 9997-96 = 9901 and 9997-93 = 9904. Correct for base 9900 by
# coincidence, wrong for every other base. A jumpered board sends its
# status to 9905 and 9908 while Lynx listens on 9901 and 9904, so it
# hears nothing at all - the tuner sits in "search" broadcasting
# discovery, present and doing nothing. Confirmed exactly that way on
# real hardware before this was written.
PICOTUNER_DEFAULT_BASE_PORT = 9900

picotuner_base_port = PICOTUNER_DEFAULT_BASE_PORT


def picotuner_info_port(base=None):
    """Port the $-tagged status arrives on. Masked - see above."""
    b = picotuner_base_port if base is None else base
    return (b & ~3) + 1


def picotuner_table_port(base=None):
    """Port the table-format status arrives on."""
    b = picotuner_base_port if base is None else base
    return b + 4


def picotuner_ts_port(slot, cfg):
    """Transport stream port for tuner A or B: base + 41 / base + 42.

    Falls back to the configured value while the base port is still the
    default, so a manually-addressed tuner - one on another subnet,
    whose broadcasts never reach us at all - keeps working exactly as
    before.
    """
    if picotuner_base_port != PICOTUNER_DEFAULT_BASE_PORT:
        return picotuner_base_port + (41 if slot == 'a' else 42)
    return cfg['ts_port'] if slot == 'a' else cfg['ts_port_b']


def adopt_picotuner_base_port(base):
    """Adopt a base port announced by the CONFIGURED tuner.

    Deliberately not from just any board: a broadcast arrives from every
    PicoTuner on the network, and taking the base port from someone
    else's would point Lynx at ports nothing is sending to.

    Nothing is auto-selected here - the user chooses which tuner to use
    and this only follows what the chosen one says about itself. That
    matters because a tuner on another subnet never broadcasts to us, so
    its address must remain enterable by hand.
    """
    global picotuner_base_port
    try:
        b = int(base)
    except (TypeError, ValueError):
        return
    if b == picotuner_base_port or not (9000 <= b <= 9999):
        return
    print(f"[picotuner] base IP port is {b} - status on "
          f"{picotuner_info_port(b)}/{picotuner_table_port(b)}, "
          f"TS on {b + 41}/{b + 42}")
    # The board has restarted or been rejumpered, so nothing it was
    # previously told still holds.
    forget_commanded_tune()
    picotuner_base_port = b


# ── Which receiver numbers this board actually uses ──────────────
# A PicoTunerWH can be jumpered (GP28 to ground - see the BATC PicoTuner
# Ethernet Interface wiki) to present itself as the SECOND WinterHill
# unit: receivers 5 and 6 on base port 9904, rather than 1 and 2 on
# 9900. The jumper exists so two boards can share one network, and
# WinterHill users are told to fit it. It is a configuration to live
# with, not a mistake to correct - telling someone to remove it fixes
# Lynx and breaks their WinterHill setup, which they then have to
# remember to undo.
#
# Lynx assumed 1 and 2 unconditionally. On a jumpered board that means
# addressing receivers which do not exist, on ports nothing is
# listening to - so every command vanishes, while the status broadcasts,
# which need no addressing at all, keep arriving perfectly. Two
# receivers unusable while looking entirely healthy: right frequencies
# on screen, every tune accepted, nothing ever happening.
#
# The board announces its own numbering in the broadcast Lynx already
# reads, so it is taken from there rather than added as a setting for
# anyone to get wrong. Read from the RX column of the table format on
# 9904 - which lists both receivers in one packet, so a single broadcast
# establishes the pair - with "Base IP port" as corroboration.
#
# Defaults to 1 and 2 so an unjumpered board behaves exactly as before
# and nothing depends on a broadcast having been seen yet.
picotuner_rx_numbers = {"a": 1, "b": 2}


def learn_picotuner_rx_numbers(seen):
    """Adopt the receiver numbers a broadcast actually reported.

    seen: every RX number in one table broadcast. The lower is tuner A,
    the higher tuner B - the firmware always lists them in that order,
    and the pair is always consecutive (1/2, 5/6).
    """
    global picotuner_rx_numbers
    nums = sorted({int(n) for n in seen if str(n).isdigit()})
    if len(nums) < 2:
        return
    a, b = nums[0], nums[1]
    if (a, b) != (picotuner_rx_numbers["a"], picotuner_rx_numbers["b"]):
        print(f"[picotuner] board reports receivers {a} and {b} "
              f"(command ports {9920 + a} and {9920 + b})")
        picotuner_rx_numbers = {"a": a, "b": b}


# Callsigns whose name lookup is in flight or has already been tried
# and found nothing. Without this, /api/status - polled about twice a
# second - would fire a fresh QRZ lookup on EVERY poll for any station
# not in the cache: dozens of requests during one contact, for a
# station that may simply not be on QRZ.
_osd_name_lookups = set()
_osd_name_absent = set()
# {callsign: when_it_failed} - a lookup that ERRORED, as distinct from
# one that succeeded with no name. Errors are usually transient (QRZ
# down, no internet), so they are retried - but not immediately, or a
# persistent outage means a fresh failed request on every poll for the
# whole contact. Measured at 12 attempts and 12 log lines in a single
# 60-second contact before this.
_osd_name_failed_at = {}
OSD_NAME_RETRY_SECS = 300
_osd_name_lock = threading.Lock()


def _start_osd_name_lookup(callsign):
    """Warm the name cache for a callsign, off the request thread.

    Without this the name only appeared on the SECOND contact with a
    station: the cache is otherwise populated as a side effect of the
    notifications module or Pathfinder looking the callsign up, which
    happens on a confirmed lock or at end of contact - so on a first
    contact there was nothing cached and the OSD showed the bare
    callsign throughout.

    Fires once per callsign and never blocks: /api/status returns
    immediately with no name, and the next poll a second or two later
    picks it up from the cache.
    """
    qrz_cfg = config.get('notifications', {}).get('qrz', {})
    username = qrz_cfg.get('lookup_username', '')
    password = qrz_cfg.get('lookup_password', '')
    if not username or not password:
        return

    with _osd_name_lock:
        if callsign in _osd_name_lookups or callsign in _osd_name_absent:
            return
        failed_at = _osd_name_failed_at.get(callsign)
        if failed_at and (time.time() - failed_at) < OSD_NAME_RETRY_SECS:
            return
        _osd_name_lookups.add(callsign)

    def _lookup():
        try:
            name, _grid = lynx_notifications.qrz_callsign_details(
                username, password, callsign)
            with _osd_name_lock:
                if not name:
                    # Not on QRZ, or no name recorded there. Permanent
                    # as far as we care, so never looked up again -
                    # cleared only on restart.
                    _osd_name_absent.add(callsign)
                else:
                    _osd_name_failed_at.pop(callsign, None)
        except Exception as e:
            # Transient - retried, but not before OSD_NAME_RETRY_SECS.
            with _osd_name_lock:
                _osd_name_failed_at[callsign] = time.time()
            print(f"[osd] name lookup for {callsign} failed: {e}")
        finally:
            with _osd_name_lock:
                _osd_name_lookups.discard(callsign)

    threading.Thread(target=_lookup, daemon=True,
                     name=f"osd-name-{callsign}").start()


def qrz_grid(callsign):
    """The station's own QRZ locator for the OSD, or "" if not known.

    CACHE ONLY, for the same reason as qrz_first_name() below: this runs
    while /api/status is being built. The grid arrives in the same cache
    entry as the name, so it costs nothing extra and never asks QRZ
    anything; qrz_first_name() is what warms the entry.

    Exists because the Lynx Bar showed the station's name next to the
    RECEIVER's locator, which read as the station's square and was only
    right by coincidence when the station happened to be near by.
    """
    if not callsign or callsign in ("lost", "search", ""):
        return ""
    try:
        cached = lynx_notifications._qrz_lookup_cache.get(
            callsign.strip().upper())
        if not isinstance(cached, (tuple, list)) or len(cached) != 2:
            return ""
        grid = lynx_notifications._as_details(cached[0])[1]
        return grid.strip().upper() if isinstance(grid, str) else ""
    except Exception:
        return ""


def qrz_first_name(callsign):
    """The operator's first name for the OSD, or "" if not known.

    CACHE ONLY - never performs a lookup. This is called while building
    /api/status, which the overlay polls about twice a second, and a QRZ
    round trip there would stall every poll and the OSD with it.

    The name arrives in the cache as a side effect of work already being
    done: the notifications module looks it up on a confirmed lock, and
    Pathfinder looks it up for the end-of-contact card. So it appears a
    moment after the callsign does, and the OSD simply shows the
    callsign alone until then - which is also what happens for anyone
    not on QRZ, or when the lookup is not configured.
    """
    if not callsign or callsign in ("lost", "search", ""):
        return ""
    try:
        cached = lynx_notifications._qrz_lookup_cache.get(
            callsign.strip().upper())
        # Entries are (details, cached_at). Checked rather than assumed:
        # indexing blindly into an entry of some other shape - a bare
        # string, say - yields its FIRST CHARACTER, which would put a
        # single stray letter on the OSD instead of a name. Nothing
        # writes such an entry today, but a garbage name on screen is a
        # worse failure than no name at all.
        if not isinstance(cached, (tuple, list)) or len(cached) != 2:
            # Nothing cached - warm it in the background so the name
            # appears on the FIRST contact rather than the second.
            _start_osd_name_lookup(callsign.strip().upper())
            return ""
        name = lynx_notifications._as_details(cached[0])[0]
        return name if isinstance(name, str) and name.strip() else ""
    except Exception:
        # A missing name must never break the status endpoint.
        return ""


def picotuner_rcv(slot):
    """The receiver number to put in a command's rcv= field.

    Not the same thing as choosing the right port. A command is
    addressed BOTH ways - it goes to 9920 + receiver number, and it
    names the receiver again inside the payload:

        [to@wh] rcv=1 fplug=a offset=0 freq=1249000 srate=1000

    Getting only the port right is not enough. Confirmed live on a
    jumpered board: commands arrived correctly at 9925 and 9926, and the
    board ignored every one of them because they said rcv=1 and rcv=2
    while its receivers are 5 and 6. It sat in "search" looking
    perfectly healthy - which is exactly the symptom that started all
    this.
    """
    return picotuner_rx_numbers.get(slot, 1 if slot == 'a' else 2)


def picotuner_cmd_port(slot, cfg):
    """Command port for tuner A or B.

    9920 + receiver number, per Brian G4EWJ: "Command port is 9920 +
    receiver number." So a jumpered board answers on 9925/9926 rather
    than 9921/9922.

    Derived from what the board reports rather than from config, because
    the board is authoritative about its own numbering and a stale
    config value sends commands into silence. The configured value is
    still used when nothing has been discovered yet - on the very first
    tune after a cold start, before any broadcast has arrived.
    """
    n = picotuner_rx_numbers.get(slot)
    if n:
        return 9920 + n
    return cfg['cmd_port'] if slot == 'a' else cfg['cmd_port_b']


def picotuner_quality_monitor():
    """Background thread: reads rich status from Picotuner port 9901.

    Originally filtered strictly for $0,1 (RX=1's own report) — this
    port was assumed to only ever carry rcv=1's data based on a short
    (20s) capture window, but confirmed via live comparison against
    the table-format broadcast that rcv=2's own report DOES
    occasionally arrive here too, and this function had no defense
    against silently adopting it into tuner A's state. That's exactly
    what was happening: tuner A's displayed MER/margin intermittently
    matched tuner B's real values precisely, traced directly to a
    live side-by-side comparison of raw broadcast data against the
    API's own output. $0,2 is now handled deliberately rather than
    rejected, but narrowly - see below.

    ptwh0v3k+ (2026-07-23): confirmed live via tcpdump against
    genuinely flashed hardware (not assumed from documentation alone)
    that this same port now also carries two further things: tuner
    B's own full report ($0,2, previously discarded outright by the
    old filter), and a separate, much faster (~125ms vs 500ms) update
    carrying just lock state, AGC1/AGC2, and dBm for whichever
    receiver $77 identifies ($0,0 - "receiver 0" is the firmware's own
    marker for this special, not-a-normal-report packet type)."""
    global picotuner_state, picotuner_state_b
    cfg = config['picotuner']
    sock = None
    bound_port = None
    while True:
        try:
            # Rebind when the derived port changes. The base port is
            # learned from a broadcast by the discovery thread, which
            # happens AFTER these sockets are first created - and
            # picotuner_base_port resets to the default on every start, so
            # it is always learned late. Without rebinding, a jumpered
            # board's status goes to 9905/9908 while this stays bound to
            # 9901/9904 and hears nothing, for ever. Confirmed exactly
            # that way on real hardware: base port correctly adopted and
            # logged, sockets still on the old ports, tuner stuck.
            if sock is None or bound_port != picotuner_info_port():
                if sock is not None:
                    try: sock.close()
                    except Exception: pass
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                sock.settimeout(5)
                bound_port = picotuner_info_port()
                sock.bind(('', bound_port))
            data, addr = sock.recvfrom(4096)
            # Only accept status from the PicoTuner we are actually using.
            # Without this, ANY PicoTuner broadcasting on these ports is
            # believed - and Brian G4EWJ confirms two boards sharing a base
            # IP port both broadcast to the same place, so a second unit on
            # the network would interleave its readings with ours at twice
            # a second: MER from one, callsign from the other. That is the
            # same shared-state corruption as the MER/modcod bug, except arriving
            # from outside the process, where no amount of internal locking
            # would help. The discovery listener has always filtered this
            # way; these two monitors never did.
            if addr[0] != cfg['host']:
                continue
            fields = {}
            for line in data.decode(errors='replace').splitlines():
                line = line.strip()
                if line.startswith('$'):
                    parts = line.split(',', 1)
                    if len(parts) == 2:
                        fields[parts[0]] = parts[1].strip()
            if not fields:
                continue

            # $0 names which receiver this report is for, using the
            # board's own numbering - so 5 and 6 on a jumpered board,
            # not 1 and 2. Compared against what the board reports
            # rather than against literals, or every packet from a
            # jumpered board is silently discarded and the receiver
            # looks entirely healthy while nothing works.
            rx_id = fields.get('$0')
            rx_a = str(picotuner_rx_numbers["a"])
            rx_b = str(picotuner_rx_numbers["b"])

            if rx_id == rx_a:
                picotuner_state["mer"]         = fields.get('$12', '')
                picotuner_state["symbol_rate"] = fields.get('$9', '')
                picotuner_state["margin"]      = fields.get('$30', '')
                picotuner_state["programme"]   = fields.get('$14', '').replace('_', ' ')
                picotuner_state["modcod"]      = fields.get('$18', '')
                picotuner_state["codec"]       = fields.get('$31', '')
                picotuner_state["audio_codec"] = fields.get('$34', '')
                picotuner_state["level"]       = fields.get('$15', '')
                if '$85' in fields: picotuner_state["dbm"]  = fields['$85']
                if '$26' in fields: picotuner_state["agc1"] = fields['$26']
                if '$27' in fields: picotuner_state["agc2"] = fields['$27']

            elif rx_id == rx_b:
                # Deliberately narrow, matching the same principle
                # already established for tuner B elsewhere in this
                # file: only fields genuinely new here, not
                # mer/margin/modcod/etc, which continue to come from
                # the existing, working table-format port (9904) as
                # before - not touching a path that already works.
                # "programme" is a genuine addition, not a duplicate -
                # confirmed present in the live capture ($14) and
                # never available for rcv=2 from the table format at
                # all (it has no such column), unlike dBm/AGC below.
                if '$14' in fields: picotuner_state_b["programme"] = fields['$14'].replace('_', ' ')
                if '$85' in fields: picotuner_state_b["dbm"]  = fields['$85']
                if '$26' in fields: picotuner_state_b["agc1"] = fields['$26']
                if '$27' in fields: picotuner_state_b["agc2"] = fields['$27']

            elif rx_id == '0':
                receiver_num = fields.get('$77')
                # $77 names the receiver for the fast lock/AGC update,
                # again in the board's own numbering.
                target = (picotuner_state if receiver_num == rx_a else
                          picotuner_state_b if receiver_num == rx_b else None)
                if target is not None:
                    if '$85' in fields: target["dbm"]  = fields['$85']
                    if '$26' in fields: target["agc1"] = fields['$26']
                    if '$27' in fields: target["agc2"] = fields['$27']
        except socket.timeout:
            pass
        except Exception:
            if sock:
                try: sock.close()
                except: pass
                sock = None
            time.sleep(1)

# ── Second tuner (rcv=2) state — Diversity mode only ─────────
# Populated by picotuner_monitor() above, which parses the RX2 line
# from the SAME port 9997 broadcast already used for rcv=1 — no
# separate monitor or port needed. Confirmed via tcpdump that rcv=2
# never sends the richer $-field report rcv=1 does (that appears to
# only be available for the primary receiver on this firmware), so
# this only has the same basic fields RX1/RX2 both provide: lock
# state, callsign, frequency. No MER/margin/modcod for tuner B — a
# genuine hardware/firmware limitation, not a bug to work around.
picotuner_state_b = {
    "online": False,
    "locked": False,          # from picotuner_monitor()'s RX2 line (port 9997) — that format cleanly reports search/lost states
    "callsign": "",
    "frequency": "",
    "last_seen": 0,
    # Richer fields below — from picotuner_table_monitor_b() (port
    # 9904), confirmed via live testing to carry both receivers'
    # full status together. Kept as a second monitor rather than
    # folded into picotuner_monitor() above, since 'locked' is more
    # reliably determined from the RX2 line's explicit search/lost
    # states — this table's own unlocked-row format hasn't been
    # confirmed, so it's used purely for the extra detail once we
    # already know from elsewhere that the receiver is locked.
    "mer": "",
    "margin": "",
    "symbol_rate": "",
    "modcod": "",
    "fec_profile": "",
    "codec": "",
    "audio_codec": "",
    "plug": "",
    "pct_nul": "",  # interim signal-quality proxy for B until Brian adds proper $15-equivalent level data to the firmware
    # ptwh0v3k+ (2026-07-23): this is that proper data, and better -
    # a real dBm value from the firmware's own look-up table, not just
    # a $15-equivalent. Confirmed live via tcpdump that tuner B's own
    # full report (marked $0,2) now arrives on the same $-field port
    # as tuner A's (9901) - previously discarded entirely by that
    # monitor's $0=='1' filter. Sourced from there, not this table
    # format, which was never extended to carry these fields.
    "dbm": "",
    "agc1": "",
    "agc2": "",
    "programme": "",  # same source as above ($14 in the $0,2 report) -
                      # genuinely new, not previously available for B
                      # from any source at all, unlike mer/margin/etc.
}

# Any Picotuner heard on the local network, not just the one currently
# configured - this is a genuine UDP broadcast, so picotuner_quality_
# monitor() below already receives it from every unit on the segment,
# not just the configured one, purely as a side effect of how it's
# already listening. Keyed by MAC (the most stable identifier - IP can
# change on DHCP renewal, host name is operator-set and could collide).
# Pruned of stale entries (>10s since last seen) whenever read via the
# API, matching the same staleness window picotuner_state itself uses.
discovered_picotuners = {}

def _rejoin_callsign(parts):
    """Rejoin a callsign that contains spaces in a Picotuner table row.

    Columns: RX STATUS CALLSIGN MER D FREQUENCY SR ... The FREQUENCY/SR
    pair (a number >= 50 then an integer) belongs at index 5; if it is
    found further right, the callsign took that many extra slots. Rows
    with no such pair (unlocked, acquiring) are returned unchanged.
    """
    for f in range(5, len(parts) - 1):
        try:
            if float(parts[f]) >= 50 and parts[f + 1].isdigit():
                extra = f - 5
                if extra > 0:
                    return (parts[:2] + [" ".join(parts[2:3 + extra])]
                            + parts[3 + extra:])
                return parts
        except ValueError:
            continue
    return parts


def picotuner_table_monitor_b():
    """Background thread: reads the rich table-format status from
    Picotuner port 9904 (a confirmed duplicate of 9902). Live-tested
    directly: this table contains BOTH receivers' rows together
    (RX 1 and RX 2), each with STATUS/CALLSIGN/MER/D(margin)/
    FREQUENCY/SR/MODULATION/FPRO/CODECS/ANT/PACKETS/%NUL/NIMTYPE/
    TS DESTINATION.

    SHARED-STATE WARNING: this is the ONLY function that writes fields
    picotuner_quality_monitor() also owns - specifically
    picotuner_state["mer"] and ["margin"] for tuner A. Every other
    field in picotuner_state / picotuner_state_b has exactly one
    writing function (verified by a full audit of both dicts). That
    shared ownership caused a real, confirmed bug: this function reads
    fixed whitespace COLUMN POSITIONS, whereas the 9901 monitor reads
    explicitly TAGGED fields ($12 = MER, $30 = margin). Column
    positions are not stable across firmware revisions, so on
    ptwh0v3k-w5100s this wrote non-numeric junk over values that had
    arrived correctly moments earlier, roughly twice a second - the
    Web UI showed MER and Margin permanently blank while tcpdump
    proved the correct values were being received. The writes below
    are now guarded so a column mismatch leaves the tagged values
    alone. If any further field is ever added here, check first
    whether the 9901 monitor already owns it, and guard it the same
    way - tagged data should always win over positional data.

    Primarily extracts the RX=2 row for tuner B's rich stats (rcv=1's
    own equivalent monitor already exists separately, reading the
    $-field format on port 9901 — left untouched since it's confirmed
    working for callsign/frequency/programme/modcod).

    ALSO extracts RX=1's mer/margin specifically as a supplement for
    tuner A: confirmed live that the $-format source on port 9901 only
    reports once tuner A has at least some lock, leaving mer/margin
    empty while genuinely unlocked/searching - even though this same
    table broadcast already includes RX1's row the whole time (this is
    exactly why tuner B's MER/margin were showing on the "searching"
    overlay while tuner A's weren't, despite both being displayed with
    identical logic - the underlying data itself was asymmetric, not
    the display code). Deliberately narrow: only mer/margin for tuner
    A here, not the full field set, to avoid touching anything already
    reliably sourced elsewhere.

    Rx2's row is genuinely variable-width, not a fixed 16-column
    layout - confirmed directly against real captured broadcasts: the
    Picotuner sends a shorter row whenever it doesn't yet have the
    full field set (no callsign while purely searching, a modulation-
    type field appearing partway through acquisition, different column
    counts seen live at different stages), and symbol_rate is present
    in every one of these shorter rows too, just at a different column
    position each time depending on what else is or isn't present.
    Rows with the full 16+ columns (once genuinely locked) are parsed
    by fixed column index as before; shorter rows use a second,
    position-independent extraction instead, built around the one
    pattern confirmed consistent across every real, observed variant:
    the tuned frequency (a number >= 50, matching the tuner's own
    valid 50-2500MHz range - low enough to rule out other numeric
    fields seen in these same rows, like MER or NUL%) is always
    immediately followed by the symbol rate, regardless of what comes
    before it in that particular row.
    """
    global picotuner_state_b
    cfg = config['picotuner']
    sock = None
    bound_port = None
    while True:
        try:
            # Rebind when the derived port changes. The base port is
            # learned from a broadcast by the discovery thread, which
            # happens AFTER these sockets are first created - and
            # picotuner_base_port resets to the default on every start, so
            # it is always learned late. Without rebinding, a jumpered
            # board's status goes to 9905/9908 while this stays bound to
            # 9901/9904 and hears nothing, for ever. Confirmed exactly
            # that way on real hardware: base port correctly adopted and
            # logged, sockets still on the old ports, tuner stuck.
            if sock is None or bound_port != picotuner_table_port():
                if sock is not None:
                    try: sock.close()
                    except Exception: pass
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                sock.settimeout(5)
                bound_port = picotuner_table_port()
                sock.bind(('', bound_port))
            data, addr = sock.recvfrom(4096)
            # Only accept status from the PicoTuner we are actually using.
            # Without this, ANY PicoTuner broadcasting on these ports is
            # believed - and Brian G4EWJ confirms two boards sharing a base
            # IP port both broadcast to the same place, so a second unit on
            # the network would interleave its readings with ours at twice
            # a second: MER from one, callsign from the other. That is the
            # same shared-state corruption as the MER/modcod bug, except arriving
            # from outside the process, where no amount of internal locking
            # would help. The discovery listener has always filtered this
            # way; these two monitors never did.
            if addr[0] != cfg['host']:
                continue
            text = data.decode(errors='replace')
            # Adopt the board's own receiver numbering. The table lists
            # both receivers in a single packet, so one broadcast
            # establishes the pair - see learn_picotuner_rx_numbers().
            learn_picotuner_rx_numbers(
                l.split()[0] for l in text.splitlines()
                if l.split() and l.split()[0].isdigit())
            rx_a = str(picotuner_rx_numbers["a"])
            # Tuner B's rows too - the last hardcoded receiver numbers.
            # Only reachable on a jumpered board, where B's row is 6
            # rather than 2, which is why everything about tuner B
            # worked EXCEPT its MER: that is the one field which comes
            # from this table rather than from the $-tagged report, and
            # rcv=2 never sends the richer report at all.
            rx_b = str(picotuner_rx_numbers["b"])
            for line in text.splitlines():
                parts = line.split()
                parts = _rejoin_callsign(parts)  # names with spaces
                # Full service name - the table's CALLSIGN column. Only on
                # full rows, so a searching tuner cannot post 'search'.
                if len(parts) >= 16 and parts[0] in (rx_a, rx_b):
                    (picotuner_state if parts[0] == rx_a else picotuner_state_b)["service"] = parts[2].replace('_', ' ')
                # Data rows start with the RX number - 1 and 2 on a normal
                # board, 5 and 6 on a jumpered one, so compared against
                # what the board reports rather than a literal. Header and
                # separator rows don't parse as a leading digit, so this
                # alone is enough to skip them.
                if not parts or not parts[0].isdigit():
                    continue
                if parts[0] == rx_a and len(parts) >= 16:
                    # Supplement tuner A's mer/margin only - see
                    # docstring above for why this specific gap exists.
                    #
                    # Guarded because this is the SECOND writer of these
                    # two fields: picotuner_quality_monitor() already
                    # sets them from the $-tagged broadcast on 9901,
                    # where they arrive correctly tagged ($12 = MER,
                    # $30 = margin). This function instead reads fixed
                    # whitespace column positions from the table-format
                    # broadcast, and those positions are not stable
                    # across firmware revisions. Confirmed live on
                    # ptwh0v3k-w5100s: the $-tagged packets carried
                    # $12,25.0 and $30,14.3 while the Web UI showed
                    # both fields blank, because this ran afterwards
                    # and overwrote them with non-numeric junk from the
                    # wrong columns. MER and Margin were exactly - and
                    # only - the two fields affected, which is exactly
                    # the pair written here.
                    #
                    # Now only supplements when the columns genuinely
                    # hold numbers, so a column-layout mismatch quietly
                    # leaves the already-correct tagged values alone
                    # instead of destroying them.
                    def _numeric(tok):
                        try:
                            float(tok)
                            return True
                        except ValueError:
                            return False
                    # Only supplement when the TAGGED source hasn't
                    # provided a value yet - i.e. exactly the
                    # unlocked/searching case this branch exists for
                    # (see docstring). Once port 9901 is reporting,
                    # its tagged values are authoritative and are
                    # never overwritten from column positions here.
                    #
                    # A numeric-only guard is NOT sufficient on its
                    # own: this table's rows are variable-width (the
                    # docstring above documents that for Rx2, and the
                    # same acquisition-stage variation applies to
                    # Rx1), so a shifted layout can put a genuine but
                    # WRONG number in parts[3]/parts[4] - which would
                    # pass a numeric check and silently corrupt a good
                    # reading rather than blanking it. That is the
                    # intermittent, hard-to-reproduce form of this same
                    # bug: values that look plausible but are wrong,
                    # appearing and clearing at random depending on
                    # what the tuner happened to include in the row.
                    if not picotuner_state.get("mer"):
                        if _numeric(parts[3]) and _numeric(parts[4]):
                            picotuner_state["mer"] = parts[3]
                            picotuner_state["margin"] = parts[4]
                    continue
                if parts[0] == rx_b and len(parts) < 16:
                    # Shorter row - see docstring above. Still worth
                    # checking for a usable symbol_rate even though it
                    # doesn't have the full field set for MER/margin/
                    # modcod/etc.
                    for i, token in enumerate(parts):
                        try:
                            freq_val = float(token)
                        except ValueError:
                            continue
                        if freq_val >= 50 and i + 1 < len(parts) and parts[i + 1].isdigit():
                            picotuner_state_b["symbol_rate"] = parts[i + 1]
                            break
                if parts[0] != rx_b or len(parts) < 16:
                    continue
                # Column indices confirmed directly against real
                # captured output before deployment — see the
                # verification test this was built from.
                picotuner_state_b["mer"] = parts[3]
                picotuner_state_b["margin"] = parts[4]
                picotuner_state_b["symbol_rate"] = parts[6]
                picotuner_state_b["modcod"] = parts[7] + " " + parts[8]
                picotuner_state_b["fec_profile"] = parts[9]
                # CODECS column is combined video-audio, e.g.
                # "H265-AAC" — split on the first hyphen to match
                # tuner A's separate codec/audio_codec fields.
                codec_combined = parts[10]
                if '-' in codec_combined:
                    v, a = codec_combined.split('-', 1)
                    picotuner_state_b["codec"] = v
                    picotuner_state_b["audio_codec"] = a
                else:
                    picotuner_state_b["codec"] = codec_combined
                    picotuner_state_b["audio_codec"] = ""
                picotuner_state_b["plug"] = parts[11]
                picotuner_state_b["pct_nul"] = parts[13]  # column index confirmed earlier: PACKETS(12) %NUL(13) NIMTYPE(14)
        except socket.timeout:
            pass
        except Exception:
            if sock:
                try: sock.close()
                except: pass
                sock = None
            time.sleep(1)

# ── BATC reachability ────────────────────────────────────────
# Whether BATC can be reached at all, as distinct from whether a stream
# happens to be playing. Without it the Stream panel could only say
# "nothing playing", which reads identically whether the band is quiet
# or the receiver has lost its internet.
#
# Checked by refreshing the BATC stream list rather than by pinging
# something unrelated. That request has to happen anyway, so the health
# signal is free, and it answers the question actually being asked -
# a ping to 8.8.8.8 would report success while BATC itself was down,
# which is precisely the case worth catching.
batc_health = {
    "online": True,      # optimistic until proven otherwise, so a
                          # receiver does not show red for the first few
                          # seconds of every boot
    "last_ok": 0,
    "last_error": "",
}

BATC_CHECK_INTERVAL_SECS = 1800.0


def batc_health_monitor():
    """Background thread: refreshes the BATC stream cache every five
    minutes and records whether it worked.

    Failure is recorded, never raised - BATC being unreachable is a
    perfectly ordinary condition at a site on a flaky connection, and
    must not disturb anything else. The previous cache is deliberately
    left in place on failure: a stale stream list is more useful than
    an empty one, and the health flag already says it may be old.
    """
    global _batc_cache, _batc_cache_time
    while True:
        time.sleep(BATC_CHECK_INTERVAL_SECS)
        try:
            streams = fetch_batc_streams_from_api()
            _batc_cache = streams
            _batc_cache_time = time.time()
            batc_health["online"] = True
            batc_health["last_ok"] = time.time()
            batc_health["last_error"] = ""
        except Exception as e:
            batc_health["online"] = False
            batc_health["last_error"] = f"{type(e).__name__}: {e}"
            print(f"[batc] unreachable: {batc_health['last_error']}")


# ── Remote source (Slave Rx) state ───────────────────────────
# A Slave Rx is a receiver at another site - a converted MiniTiouner
# and a Pi - forwarding its tuner status here over the network, so a
# repeater can have an RF input somewhere it has no antenna. See the
# Lynx-Slave-Rx repository for the remote end.
#
# Shaped as a subset of picotuner_state deliberately: the same field
# names, so anything downstream that already reads a tuner's state can
# read this one without a second shape to handle. Fields that only a
# richer status port can fill (MER, margin, modcod) are absent rather
# than present-and-empty, so their absence is visible rather than
# looking like a tuner reporting zeros.
# ── Remote sources (Slave Rx) ────────────────────────────────
# A Slave Rx is a receiver at another site - a converted MiniTiouner
# and a Pi, or a camera, or anything else that can send a transport
# stream and say whether it has a signal - forwarding its status here
# over the network. See the Lynx-Slave-Rx repository for the remote
# end.
#
# A LIST, not a single source. A repeater whose coverage is the union
# of several receive sites is the entire point of the feature, so one
# Slave was only ever the first case. Making this a list before there
# are several is far cheaper than retrofitting it afterwards, when
# every consumer would have to change at once.

# How long without a packet before a Slave counts as gone. The sender's
# default heartbeat is every 2s, so this allows several to be missed
# before anything is said - a single dropped UDP packet on a WAN hop is
# ordinary and should not make a receiver appear to come and go.
REMOTE_OFFLINE_AFTER_SECS = 15.0

# Not 9997: picotuner_monitor() binds that on all interfaces for the
# LOCAL Picotuner, and a Slave sending there would collide with the
# receiver's own tuner status. The Slave's sender refuses 9997 for the
# same reason at its own end. Subsequent Slaves get their own ports,
# which is why the config carries one per source rather than deriving
# them - a derived scheme looks tidy until somebody needs a gap in it.
REMOTE_DEFAULT_STATUS_PORT = 10997

# Every Slave sends its video to this one port, and the relay tells
# them apart by source address — the same address that is already
# sending that Slave's status, so identity comes free and there is no
# per-Slave port to allocate, configure, or firewall.
# A Slave's rich status arrives on its status port minus this, the
# same relationship the Picotuner uses between 9997 and 9901. Derived
# rather than configured: it has a natural answer, and a configurable
# one would be a third port per Slave to keep in step at both ends.
REMOTE_QUALITY_PORT_OFFSET = 96

# Tuners a Remote Rx can report in its TUN line. A closed set because
# this decides which fields the panel draws: an unrecognised name falls
# back to a Minitiouner rather than inventing a layout for a tuner this
# receiver knows nothing about.
REMOTE_TUNER_KINDS = ("minitiouner", "knucker",
                      "picotuner", "picotuner_nodriver")

# A USB PicoTuner driven by Ryde's longmynd is DVB-S/S2 through the same
# Serit NIM as a Minitiouner and reports the same measurements, so it
# deliberately gets the Minitiouner's row set rather than one of its own.
# Nothing to add here: it falls through to the default.

# Tuners a Remote Rx can report but is NOT driving. It heartbeats, takes
# settings and takes updates; it simply never locks, so the panel says
# why instead of drawing a row set full of dashes, which reads as a dead
# aerial. A PicoTuner lands here only when the longmynd that can drive
# it has not been built on that card (slave/install.sh --picotuner).
REMOTE_TUNER_UNDRIVEN = {
    "picotuner_nodriver": "PicoTuner (USB) — no driver built on this card",
}

# How long a resume waits for a saved Slave to report in before
# giving up. It cannot be selected until its address is known, and
# at boot nothing has been heard yet. Bounded rather than endless:
# a site that is off the air should leave the receiver idle and
# usable, not stuck waiting for it.
REMOTE_RESUME_WAIT_SECS = 30

# Filled only from the quality port, and only once it has actually sent
# something. Same names as picotuner_state so a panel or overlay that
# already reads a tuner can read a Slave without a second shape.
REMOTE_QUALITY_FIELDS = (
    "mer", "margin", "symbol_rate", "modcod", "programme",
    "dbm", "agc1", "agc2", "codec", "audio_codec",
    # DVB-T/T2 measurements, from a Knucker Remote Rx. Separate names
    # from the DVB-S2 ones above for the same reason HDHR_QUALITY_FIELDS
    # is separate: an SNR is not a MER and an SSI percentage is not a
    # calibrated dBm, and one name for both would invite a comparison
    # that does not hold. A Remote Rx fills one group or the other,
    # never both, so the panel shows whichever arrived.
    "snr", "ssi", "sqi", "per", "standard", "bandwidth",
)


def remote_quality_port(i: int) -> int:
    return remote_states[i]["status_port"] - REMOTE_QUALITY_PORT_OFFSET


REMOTE_VIDEO_INGRESS_PORT = 10998

# The relay forwards the selected Slave here, and nothing is selected
# until a later patch adds that path — so it currently receives, counts
# and discards. Kept as a module-level singleton because the socket must
# outlive any one request.
# Where the relay puts the selected Slave, and the only thing mpv
# is ever pointed at for a Slave. Its own port rather than sharing
# one with the Picotuner or a stream: two writers on one port is
# how you get a picture that is half one source and half another,
# with nothing in the logs to say so.
REMOTE_VIDEO_OUT_PORT = 10999

slave_relay = lynx_relay.SlaveVideoRelay(
    ingress_port=REMOTE_VIDEO_INGRESS_PORT,
    mpv_port=REMOTE_VIDEO_OUT_PORT,
)


# One SRT listener per enabled Slave (21 Nov 2026). A Slave set to SRT
# calls its own port, the status port minus 50 (10947 for the first),
# unless its config names srt_port; the listener hands the stream to the
# relay on a loopback port of that Slave's own, so the relay knows whose
# it is without looking at addresses. A Slave still on plain UDP keeps
# using the shared port 10998: both work side by side.
slave_srt_listeners = []


slave_srt_by_index = {}


def _slave_link_for(i: int) -> dict:
    """SRT link figures for Slave i when it is connected over SRT;
    otherwise "UDP" if video is arriving on the shared port, else None."""
    lst = slave_srt_by_index.get(i)
    if lst is not None:
        # A Remote Rx with an SRT listener is on SRT, and its link is
        # whatever that listener says - connected, or waiting. Never
        # "UDP", however the video happens to be reaching the relay.
        #
        # The relay cannot tell the difference: SRT video arrives at it
        # on a loopback port and reads as live exactly like UDP video
        # does. So testing "is video live" before falling back made any
        # momentary flicker in the SRT connected flag display
        # "UDP (LAN)" under a Remote Rx that has never sent a UDP
        # packet in its life - alarming, and untrue.
        return lst.link()
    vid = _relay_video_for(i) or {}
    if vid.get("live"):
        return {"transport": "UDP", "connected": True}
    return None


def start_slave_srt_listeners():
    for i, cfg in enumerate(remote_sources_cfg()):
        if not cfg.get('enabled') or i in slave_srt_by_index:
            continue
        if cfg.get('local'):
            continue   # loopback, plain UDP: nothing to listen for
        status_port = int(cfg.get('status_port', REMOTE_DEFAULT_STATUS_PORT))
        srt_port = int(cfg.get('srt_port') or status_port - lynx_relay.SRT_PORT_OFFSET)
        loopback = lynx_relay.SRT_LOOPBACK_BASE + i
        if not slave_relay.bind_slave_port(loopback, i):
            continue
        listener = lynx_relay.SrtListener(srt_port, loopback, f"slave {i}")
        listener.start()
        slave_srt_listeners.append(listener)
        slave_srt_by_index[i] = listener
        print(f"[srt] Slave {i}: listening for SRT on port {srt_port}")


def relay_refresh_sources():
    """Hand the relay the current address -> Slave index mapping.

    Called whenever an address is learned or changes. Only Slaves that
    have actually sent something appear, so an unheard-from Slave cannot
    claim video, and a Slave that moves (DHCP) is followed automatically
    on its next status packet.
    """
    try:
        slave_relay.set_sources({
            st["addr"]: i
            for i, st in enumerate(remote_states)
            if st.get("addr")
        })
    except Exception as e:
        print(f"[relay] could not refresh sources: {type(e).__name__}: {e}")


# One state record per configured Slave, built at startup and indexed
# in step with remote_sources_cfg(). Built once rather than created on
# demand so that a Slave which has never sent anything still has a
# record, and still shows as offline rather than being absent - "not
# there yet" and "not configured" are different things.
# --- HDHomeRun (DVB-T/T2/C) ------------------------------------------
# Imported here rather than in the header block at the top: this is an
# optional source whose module sits beside the Slave code it most
# resembles, and keeping the two together means somebody reading one
# finds the other.
import lynx_hdhomerun
import lynx_sources

# Its own port, not 9941. That port is already shared between the RF
# direct-play path, stop_ffmpeg_bg()'s transcode and the diversity
# combiner, and has already produced one "Address already in use"
# crash when two of them overlapped. A third writer would be asking
# for the same failure, and a tuner that can stay locked while another
# source is on screen is worth having anyway.
HDHR_VIDEO_PORT = 10996

# The box sends to the relay, and the relay to mpv on HDHR_VIDEO_PORT,
# reading the service names on the way (see lynx_relay.HdhrNameRelay):
# an ATSC 3.0 box passes the SDT through but does not read it.
hdhr_relay = lynx_relay.HdhrNameRelay(
    ingress_port=lynx_relay.HDHR_INGRESS_PORT,
    mpv_port=HDHR_VIDEO_PORT,
)

# How often each known device is asked for status. It does not
# broadcast, so this is a request rather than a packet arriving:
# often enough for the overlay to feel live, not so often that a busy
# device is being interrogated for no reason.
HDHR_POLL_INTERVAL_SECS = 2.0

# How long without a successful status read before a device counts as
# gone. Several polls, so one timeout on a busy network does not make
# a tuner appear to come and go.
HDHR_OFFLINE_AFTER_SECS = 15.0

# Deliberately NOT the same names as REMOTE_QUALITY_FIELDS. Those are
# DVB-S2 measurements; these are DVB-T/T2 ones. Presenting SNQ as MER
# would make two different things look comparable on one overlay, and
# somebody would eventually compare them.
HDHR_QUALITY_FIELDS = (
    "lock_mode",        # e.g. "t8dvbt2"; "" when unlocked
    "signal_strength",  # ss,  0-100
    "signal_quality",   # snq, 0-100
    "symbol_quality",   # seq, 0-100
    "bitrate_bps",      # bps
    "frequency_hz",
)

# Discovered devices, keyed by device ID. Unlike remote_states this is
# NOT built from config and NOT a list indexed in step with anything:
# there is no configured set for a device to be absent from, so one
# that has never been seen simply is not here. Keyed rather than
# indexed because a device's identity is its ID, and discovery returns
# them in whatever order they answer.
hdhr_states: dict = {}
hdhr_lock = threading.Lock()


def hdhr_presets_cfg() -> list:
    """The configured presets, as a list.

    Presets are configured because which frequencies and services
    matter is not discoverable. The devices themselves are not: they
    announce themselves on the LAN, and anything that announces itself
    should not also have to be declared.
    """
    presets = config.get('hdhomerun_presets')
    return presets if isinstance(presets, list) else []


def hdhr_devices() -> list:
    """Known devices, newest state, as a list of records.

    Sorted by device ID so the order on screen is stable: discovery
    returns them in whatever order they answer, which is not an order
    anybody wants to watch a list re-sort itself into.
    """
    with hdhr_lock:
        return [dict(st) for _, st in sorted(hdhr_states.items())]


def hdhr_discover_once() -> int:
    """Sweep the network for HDHomeRun devices. Returns how many.

    Called once at startup rather than from a background thread: an
    HDHomeRun is installed once, not plugged in and out, and a
    receiver with none should run no thread and send no broadcast -
    absent hardware means absent behaviour, the same principle the
    Slave threads follow for absent configuration. A device added
    later is picked up on the next restart.

    Discovery returns one row per ADDRESS, so a device reachable over
    IPv4 and IPv6 answers three times (global v6, link-local v6, v4).
    Keyed by device ID so those collapse to one record, and the IPv4
    address is preferred because that is what the rest of the site is
    addressed by.
    """
    try:
        found = lynx_hdhomerun.discover()
    except lynx_hdhomerun.HDHomeRunError as e:
        # No devices, or hdhomerun_config not installed. Neither is an
        # error: this source is optional.
        print(f"[hdhr] discovery: {e}")
        return 0

    with hdhr_lock:
        for device in found:
            device_id = device["device_id"]
            address = device["address"]
            st = hdhr_states.setdefault(device_id, {
                "device_id": device_id,
                "name": f"HDHomeRun {device_id}",
                "tuner": 0,
                "address": address,
                "online": False,
                "locked": False,
                "streaming": False,
                "last_seen": 0.0,
                "last_error": "",
                **{field: None for field in HDHR_QUALITY_FIELDS},
            })
            if ":" not in address:
                st["address"] = address        # prefer IPv4
        count = len(hdhr_states)

    # A configured address, asked directly. Discovery is a broadcast
    # and stops at the first router, so a device on another subnet can
    # never answer it - but it is perfectly reachable once named, and
    # everything after this point is ordinary unicast.
    #
    # Additive rather than exclusive: a receiver may have one tuner on
    # the local segment and another at a site across a link, and there
    # is no reason to make it choose.
    _manual = (config.get('hdhomerun') or {}).get('address', '')
    if _manual:
        try:
            info = lynx_hdhomerun.discover_http(_manual)
            _did = (info.get('DeviceID') or '').upper()
            if _did:
                with hdhr_lock:
                    st = hdhr_states.setdefault(_did, {
                        "device_id": _did,
                        "name": info.get('FriendlyName') or f"HDHomeRun {_did}",
                        "tuner": 0,
                        "address": _manual,
                        "online": False,
                        "locked": False,
                        "streaming": False,
                        "last_seen": 0.0,
                        "last_error": "",
                        **{field: None for field in HDHR_QUALITY_FIELDS},
                    })
                    # A configured address wins over a discovered one
                    # for the same device: somebody typed it, which is
                    # a stronger statement than a broadcast reply.
                    st["address"] = _manual
                    st["configured"] = True
                count = len(hdhr_states)
        except lynx_hdhomerun.HDHomeRunError as e:
            print(f"[hdhr] configured address {_manual}: {e}")

    _hdhr_apply_names()
    if count:
        for st in hdhr_devices():
            print(f"[hdhr] found {st['name']} {st['device_id']} at {st['address']}")
    return count


def hdhr_default_device_id():
    """Which device a tune goes to when none is named.

    A configured preference wins if that device is actually present;
    otherwise the first one by ID. Returns None when nothing has been
    found, which the caller reports rather than guessing.
    """
    # The box in use first: see patch_hdhr_after_atsc3.py. The lowest ID
    # alone made the US ATSC box "the HDHomeRun" for the DVB-T2 re-lock
    # restart and Pathfinder, whichever box was playing.
    preferred = ((config.get('hdhomerun') or {}).get('prefer_device_id') or "").upper()
    with hdhr_lock:
        if hdhr_active_device and hdhr_active_device in hdhr_states:
            return hdhr_active_device
        if preferred and preferred in hdhr_states:
            return preferred
        ids = sorted(hdhr_states)
    # Outside the lock: asking a box its kind takes the lock itself.
    for device_id in ids:
        if hdhr_device_kind(device_id) == "dvb":
            return device_id
    return ids[0] if ids else None


_hdhr_features: dict = {}
_hdhr_features_failed: dict = {}
# The device Lynx last tuned: the one whose picture is on screen while in
# DVB-T2 / ATSC 3.0 mode. Set by the tune route.
hdhr_active_device = None
# The modulation last tuned on the active device. The device's own
# lock_mode drops to "none" within a second when nothing locks, so the
# Lynx Bar lost the channel width it was searching on (1 Dec 2026).
hdhr_tuned_modulation = ""


def hdhr_device_modulations(device_id):
    """The modulations a device says it supports (its /sys/features), or
    None if it cannot be asked. Cached: a box's features do not change. A
    failure is remembered for a minute, so a box that does not answer is
    not asked again on every status poll."""
    if device_id in _hdhr_features:
        return _hdhr_features[device_id]
    if time.time() - _hdhr_features_failed.get(device_id, 0) < 60:
        return None
    with hdhr_lock:
        st = dict(hdhr_states.get(device_id) or {})
    try:
        tuner = lynx_hdhomerun.HDHomeRunTuner(device_id=device_id, tuner=st.get("tuner", 0))
        mods = set()
        for line in tuner.get("/sys/features").splitlines():
            key, _, rest = line.partition(":")
            if key.strip() == "modulation":
                mods.update(rest.split())
        _hdhr_features[device_id] = mods
        return mods
    except Exception as e:
        print(f"[hdhr] features of {device_id}: {type(e).__name__}: {e}")
        _hdhr_features_failed[device_id] = time.time()
        return None


def hdhr_device_kind(device_id) -> str:
    """"atsc" for an ATSC model (it lists atsc3), "dvb" for anything else -
    including a box that could not be asked, which is what every HDHomeRun
    Lynx knew before ATSC 3.0."""
    mods = hdhr_device_modulations(device_id)
    return "atsc" if mods and "atsc3" in mods else "dvb"


def hdhr_device_supports(device_id, modulation):
    """True / False, or None when the device could not be asked.

    ATSC modes must be listed by name. A DVB mode is assumed on any box
    that lists DVB at all: its QAM entries are wildcards, and the DVB-T2
    bandwidths it accepts are more than it advertises (see
    lynx_hdhomerun's notes)."""
    mods = hdhr_device_modulations(device_id)
    if mods is None:
        return None
    if modulation in lynx_hdhomerun.ATSC_MODULATIONS:
        return modulation in mods
    return any(("dvb" in m) or ("qam" in m and m.startswith("a")) for m in mods)


def hdhr_device_for(modulation, requested=None):
    """Which device a tune goes to.

    A named device always wins. Otherwise the default - if it can do this
    modulation - then any other that can. With an ATSC Flex 4K and a DVB-T2
    box on one network, "the first one found" sent ATSC 3.0 tunes to a box
    that cannot demodulate it (16 Oct 2026)."""
    if requested:
        return requested
    default = hdhr_default_device_id()
    with hdhr_lock:
        others = [d for d in sorted(hdhr_states) if d != default]
    for d in ([default] if default else []) + others:
        if hdhr_device_supports(d, modulation):
            return d
    return default


def _hdhr_pick(which):
    """A device record for the status payload, or None.

    "dvb" / "atsc": the first device of that kind. "active": the one Lynx
    tuned last while in DVB-T2 / ATSC 3.0 mode - whose picture is on
    screen - and otherwise the DVB box, as before ATSC 3.0, then any."""
    devices = hdhr_devices()
    if which == "active":
        if current_mode == "dvbt" and hdhr_active_device:
            for d in devices:
                if d["device_id"] == hdhr_active_device:
                    return d
        which = "dvb"
        fallback = devices[0] if devices else None
    else:
        fallback = None
    for d in devices:
        if hdhr_device_kind(d["device_id"]) == which:
            return d
    return fallback


def _hdhr_block(d):
    """One device as the page and the overlay see it."""
    if not d:
        return None
    return {
        "device_id": d["device_id"],
        "name": d.get("name", ""),
        "kind": hdhr_device_kind(d["device_id"]),
        # Whether this device's picture is the one on screen. The codec
        # rows come from the player, so they belong to this device only.
        "active": current_mode == "dvbt" and d["device_id"] == hdhr_active_device,
        "online": d["online"],
        "locked": d["locked"],
        "lock_mode": d["lock_mode"],
        # What was asked for, which holds while nothing is locked.
        "tuned_mode": (hdhr_tuned_modulation
                       if d["device_id"] == hdhr_active_device else ""),
        "level": d["signal_strength"],
        "snq": d["signal_quality"],
        "seq": d["symbol_quality"],
        "bitrate_bps": d["bitrate_bps"],
        "frequency_hz": d["frequency_hz"],
        "service_name": d.get("service_name", ""),
        # Empty unless the tuned frequency was in an amateur band - see
        # hdhr_is_amateur_band(). The overlay feeds this to the callsign
        # field, which reaches QRZ and Pathfinder, so a broadcast channel
        # name must never arrive here.
        "callsign": d.get("callsign", ""),
        # The name from QRZ when it is cached, so a DVB-T2 or ATSC 3.0
        # station reads "Justin - G8YTZ" like any other contact.
        "callsign_name": qrz_first_name(d.get("callsign", "")),
        "callsign_locator": qrz_grid(d.get("callsign", "")),
    }


def hdhr_programme_name(programs, wanted) -> str:
    """The name the device gives a programme, or "".

    wanted is a programme number, or "*" for an ATSC 3.0 tune, where the
    box carries one TS and none is chosen: then the first programme the
    box can actually deliver. Entries it flags ("no data", "encrypted")
    are never it - an ATSC 3.0 SLT can announce a service that is not
    present, and taking its name put "W6RZ-DT" over our own stream
    (16 Oct 2026)."""
    for prog in programs:
        if wanted == "*":
            if prog.get("flags"):
                continue
            return prog.get("name", "")
        if prog.get("program") == wanted:
            return prog.get("name", "")
    return ""


def _hdhr_release_ours(st):
    """Stop this box's tuner only if it is sending to us. A box can be
    shared by several receivers; stopping every tuner on leaving cut
    off the other receiver's picture (Pi and ROCK 5C, 14 Nov 2026)."""
    device_id = st["device_id"]
    try:
        ours = hdhr_local_address(st.get("address") or device_id)
        lynx_hdhomerun.HDHomeRunTuner(
            device_id=device_id, tuner=st.get("tuner", 0)).release_if_ours(ours)
    except Exception as e:
        print(f"[hdhr] release {device_id} failed: {type(e).__name__}: {e}")


def hdhr_choose_tuner(device_id):
    """Pick the tuner this receiver tunes, before every tune.

    Every receiver used tuner 0, so two sharing a box retuned each
    other's channel and the second tuner sat idle (14 Nov 2026). Now:
    the tuner this receiver had, if it is free or still ours; else the
    first free one; else a refusal naming who has them, never a tuner
    taken from someone else. Free = no target; ours = target is our
    address."""
    with hdhr_lock:
        st = dict(hdhr_states.get(device_id) or {})
    ours = hdhr_local_address(st.get("address") or device_id)
    count = lynx_hdhomerun.tuner_count(device_id)
    current = int(st.get("tuner", 0) or 0)
    owners = {}
    for n in [current] + [i for i in range(count) if i != current]:
        try:
            owner = lynx_hdhomerun.target_host(
                lynx_hdhomerun.HDHomeRunTuner(device_id=device_id, tuner=n).target())
        except lynx_hdhomerun.HDHomeRunError as e:
            owners[n] = f"unreadable ({e})"
            continue
        if not owner or owner == ours:
            if n != current:
                print(f"[hdhr] {device_id}: tuner {current} is in use by "
                      f"{owners.get(current, '?')} - using tuner {n}", flush=True)
            with hdhr_lock:
                live = hdhr_states.get(device_id)
                if live is not None:
                    live["tuner"] = n
            return n
        owners[n] = owner
    busy = ", ".join(f"tuner {n} by {o}" for n, o in sorted(owners.items()))
    raise HTTPException(
        status_code=409,
        detail=f"Every tuner on this HDHomeRun is in use ({busy}). "
               "Stop it on the other receiver first.")


def hdhr_release_others(keep_device_id):
    """Stop every OTHER device streaming to us.

    All of them send to the same port. A DVB-T2 box left streaming from
    the last tune kept its H.264 broadcast arriving alongside the new
    ATSC 3.0 stream, and mpv stayed on the old one: the right figures on
    the status panel over the wrong picture (16 Oct 2026)."""
    for st in hdhr_devices():
        if st["device_id"] == keep_device_id:
            continue
        _hdhr_release_ours(st)


def _hdhr_apply_names():
    """Each box's name: the one given on the config page, else one from
    what it receives. Two boxes with the same default get the end of
    their ID added. See patch_hdhr_after_atsc3.py."""
    given = (config.get('hdhomerun') or {}).get('names') or {}
    kinds = {d["device_id"]: hdhr_device_kind(d["device_id"]) for d in hdhr_devices()}
    defaults = {did: ("HDHomeRun ATSC 3.0" if k == "atsc" else "HDHomeRun DVB-T2")
                for did, k in kinds.items()}
    with hdhr_lock:
        for did, st in hdhr_states.items():
            d = defaults.get(did, f"HDHomeRun {did}")
            if list(defaults.values()).count(d) > 1:
                d = f"{d} {did[-4:]}"
            st["default_name"] = d
            st["name"] = (given.get(did) or "").strip() or d


def hdhr_local_address(device_address: str) -> str:
    """Which of OUR addresses the device should stream to.

    Asked of the kernel rather than configured, and asked again on
    every tune rather than remembered. A UDP connect() sends nothing -
    it only consults the routing table - so this costs nothing and is
    correct on a multi-homed receiver, after a DHCP change, and after
    a move between Ethernet and Wi-Fi.

    This exists because the first version passed "127.0.0.1", which
    the device accepted and reported back perfectly while sending the
    stream to its OWN loopback. Nothing arrived, and nothing said why:
    status showed locked and streaming, pps was non-zero, and tcpdump
    on every interface here saw nothing at all. A wrong address that
    the far end cheerfully confirms is worth guarding against properly.
    """
    family = socket.AF_INET6 if ":" in device_address else socket.AF_INET
    s = socket.socket(family, socket.SOCK_DGRAM)
    try:
        # Port 1 is arbitrary: no packet is sent, and the device is
        # never contacted. Only the routing decision is wanted.
        s.connect((device_address, 1))
        return s.getsockname()[0]
    finally:
        s.close()


# Where a service name is a channel name rather than a callsign, and
# must never reach QRZ as one. Everything NOT listed here is treated
# as amateur.
#
# Inverted from an allowlist of amateur bands deliberately. A
# converter puts the tuner somewhere that is not an amateur band at
# all - the IC-9700's 23cm converter brings 1304 MHz down to 375 MHz -
# so listing the amateur bands silently refused a callsign, a QRZ
# lookup and a Pathfinder card to every contact made through one. The
# same is true of any converter, and of the ATSC 3.0 tuner, which
# cannot reach 23cm except through one.
BROADCAST_BANDS = [
    (174.0, 230.0),   # Band III - DAB and DVB-T
    (470.0, 694.0),   # Bands IV/V - DVB-T2, post-700MHz-clearance
]


def hdhr_is_amateur_band(freq_hz) -> bool:
    """Should a service name from this frequency be treated as a callsign?

    True for anything outside the broadcast bands. Not a claim that
    the frequency IS an amateur allocation - a receiver behind a
    converter is legitimately tuned to an IF that belongs to nobody -
    only that a name found there is worth believing.
    """
    try:
        mhz = float(freq_hz) / 1e6
    except (TypeError, ValueError):
        return False
    if mhz <= 0:
        return False
    return not any(low <= mhz <= high for low, high in BROADCAST_BANDS)


def hdhr_source(device_id=None):
    """A source object for the named device, or the default one."""
    device_id = device_id or hdhr_default_device_id()
    if not device_id:
        raise HTTPException(status_code=404,
                            detail="No HDHomeRun found on the network")
    with hdhr_lock:
        st = hdhr_states.get(device_id)
    if not st:
        raise HTTPException(
            status_code=404,
            detail=f"HDHomeRun {device_id} not found on the network")
    # Through the relay when it is running - started here, so every path
    # that tunes (the card, a preset, the boot resume) has it - and
    # straight to mpv if its port could not be bound, as before.
    port = (lynx_relay.HDHR_INGRESS_PORT if hdhr_relay.start()
            else HDHR_VIDEO_PORT)
    return lynx_hdhomerun.HDHomeRunSource(
        device_id=device_id,
        lynx_host=hdhr_local_address(st.get("address") or device_id),
        tuner=st.get("tuner", 0),
        udp_port=port,
    )


def hdhomerun_monitor():
    """Background thread: polls each known HDHomeRun for status.

    Polls rather than listens, because unlike the Picotuner and the
    Slaves an HDHomeRun does not broadcast - it answers when asked.
    That difference is the whole reason this is a separate monitor
    rather than another branch inside an existing one.

    Runs regardless of current_mode, deliberately: knowing whether a
    tuner is locked BEFORE selecting it is more useful than finding
    out afterwards, and the cost is one small request every couple of
    seconds.
    """
    while True:
        for st in hdhr_devices():
            device_id = st["device_id"]
            try:
                tuner = lynx_hdhomerun.HDHomeRunTuner(
                    device_id=device_id, tuner=st.get("tuner", 0))
                status = tuner.status()
                pending_program = None
                pending_freq = None
                # Captured BEFORE the update below overwrites it: the
                # transition from not-locked to locked is the whole
                # signal this monitor acts on.
                was_locked = bool(st.get("locked"))
                with hdhr_lock:
                    live = hdhr_states.get(device_id)
                    if live is None:
                        continue
                    live.update({
                        "online": True,
                        "last_error": "",
                        "last_seen": time.time(),
                        "locked": status.locked,
                        "streaming": status.streaming,
                        "lock_mode": status.lock if status.locked else "",
                        "signal_strength": status.signal_strength,
                        "signal_quality": status.signal_quality,
                        "symbol_quality": status.symbol_quality,
                        "bitrate_bps": status.bits_per_second,
                        "frequency_hz": status.frequency_hz,
                    })
                    pending_program = live.get("pending_program")
                    pending_freq = live.get("pending_freq_hz")

                # Outside the lock deliberately: this makes a request to
                # the device, and holding a lock across network I/O is
                # how a poller stops everything else in the process.
                if pending_program and status.locked:
                    raw = ""
                    try:
                        raw = hdhr_programme_name(tuner.stream_info(),
                                                  pending_program)
                    except lynx_hdhomerun.HDHomeRunError:
                        # Not ready yet, most likely. Left to the retry
                        # below rather than treated as a failure.
                        raw = ""
                    # The box's list first, as always; then the stream's own
                    # SDT, read by the relay. An ATSC 3.0 box lists our TS
                    # programme with no name ("1: 0") because it reads names
                    # from the SLT, not the SDT it passes through.
                    if not raw:
                        raw = hdhr_relay.name_for(pending_program)[0]

                    # Same truncation as Ryde's logbook code: keep
                    # characters up to the first non-alphanumeric one,
                    # so "G8YTZ /P" becomes "G8YTZ".
                    call = ""
                    for ch in raw:
                        if ch.isalnum():
                            call += ch
                        else:
                            break

                    with hdhr_lock:
                        live = hdhr_states.get(device_id)
                        if live is not None:
                            live["service_name"] = raw
                            live["callsign"] = (
                                call.upper()
                                if hdhr_is_amateur_band(pending_freq) else "")
                            # Cleared on success only. The earlier version
                            # cleared it either way, so an empty first
                            # read - which is the usual case, since the
                            # tables lag the lock - gave up permanently
                            # and left the callsign blank until the next
                            # tune. That is what "flaky, works after a
                            # retune" was.
                            if raw:
                                live["pending_program"] = None
                            else:
                                _left = int(live.get("pending_attempts", 0)) - 1
                                live["pending_attempts"] = _left
                                if _left <= 0:
                                    live["pending_program"] = None

                    # A callsign, on an amateur frequency, not already
                    # logged for this transmission: that is a contact.
                    # Armed here rather than at lock, because at lock
                    # there is no callsign yet - it arrives with the
                    # service name a moment later.
                    _new_call = call.upper() if hdhr_is_amateur_band(
                        pending_freq) else ""
                    if (_new_call and current_mode == "dvbt"
                            and notification_manager is not None):
                        with hdhr_lock:
                            _l = hdhr_states.get(device_id)
                            _already = _l.get("logged_callsign") if _l else ""
                            if _l is not None:
                                _l["logged_callsign"] = _new_call
                        if _already != _new_call:
                            try:
                                notification_manager.arm_external_contact(
                                    _hdhr_contact_source(device_id),
                                    key="dvbt")
                            except Exception as e:
                                print(f"[hdhr] logging: "
                                      f"{type(e).__name__}: {e}")

                # A station has keyed up. mpv will happily sit there
                # showing the last frame of whoever was on before -
                # confirmed on air, and the same stuck-output behaviour
                # restart_mpv()'s docstring describes. A full restart is
                # the only thing that reliably clears it.
                #
                # Without this, somebody has to re-tune by hand after
                # every transmission, which is no use at a repeater.
                if (status.locked and not was_locked
                        and current_mode == "dvbt"
                        and device_id == hdhr_default_device_id()):
                    # Non-blocking: a tune in progress is already
                    # restarting mpv itself, and two restarts racing
                    # gives you a dead player rather than a fresh one.
                    # Ask for the service name again. A different
                    # station may be on now, and keeping the previous
                    # one's callsign would log the wrong contact.
                    with hdhr_lock:
                        _live = hdhr_states.get(device_id)
                        if _live is not None:
                            _live["pending_program"] = _live.get("last_program")
                            _live["logged_callsign"] = ""
                    if tune_lock.acquire(blocking=False):
                        try:
                            print(f"[hdhr] {device_id} re-locked - "
                                  "restarting mpv")
                            restart_mpv(f"udp://@:{HDHR_VIDEO_PORT}",
                                        is_rf=False)
                            end_transition_cover()
                        except Exception as e:
                            print(f"[hdhr] restart failed: "
                                  f"{type(e).__name__}: {e}")
                        finally:
                            tune_lock.release()
            except lynx_hdhomerun.HDHomeRunError as e:
                # An unreachable device is ordinary - unplugged, or a
                # site link down. Recorded, not logged every two seconds.
                with hdhr_lock:
                    live = hdhr_states.get(device_id)
                    if live is not None:
                        if (time.time() - live.get("last_seen", 0)
                                > HDHR_OFFLINE_AFTER_SECS):
                            live["online"] = False
                            live["locked"] = False
                            live["streaming"] = False
                        live["last_error"] = str(e)
        time.sleep(HDHR_POLL_INTERVAL_SECS)


def _hdhr_contact_source(device_id):
    """A picotuner_state-shaped source dict for a DVB-T2 contact.

    The notifications module reads a fixed set of field names, so the
    honest ones are filled and the rest left empty rather than
    approximated. mer and margin stay None: SNQ is the closest thing
    this tuner reports and it is still not MER.

    mode_name, comment and rst carry what DVB-T2 actually measures.
    The comment field is free text, which is where a percentage can go
    without being mistaken for a dB figure.
    """
    st = None
    for d in hdhr_devices():
        if d["device_id"] == device_id:
            st = d
            break
    if not st:
        return {}

    lm = st.get("lock_mode") or ""
    std = "DVB-T2" if lm.endswith("dvbt2") else ("DVB-T" if "dvbt" in lm else "")
    bw = lm[1:2]
    mode_name = f"{std} {bw} MHz" if (std and bw) else (std or "DVB-T2")
    freq_hz = st.get("frequency_hz") or 0

    snq = st.get("signal_quality")
    seq = st.get("symbol_quality")
    lvl = st.get("signal_strength")

    return {
        "rx_callsign": st.get("callsign", ""),
        # kHz, matching the module's own convention - it divides by
        # 1000 again for the ADIF frequency, and a value in the wrong
        # unit here once put a 437 MHz contact outside every defined
        # band and had the whole submission rejected.
        "frequency_khz": freq_hz / 1000.0,
        "mer": None,
        "margin": None,
        "modcod": mode_name,
        "symbol_rate": "",
        "mode_name": mode_name,
        # The mode is already in the MODE column, so repeating it here
        # just crowds the comment.
        "comment": f"SNQ {snq}% | SEQ {seq}% | LVL {lvl}%",
        # RST_SENT is a signal report, and level is the closest thing
        # this tuner has to one. SNQ and SEQ describe how well the
        # demodulator coped, which is what the comment is for.
        "rst": f"{lvl}%",
    }


def hdhr_stop_all():
    """Stop every known device streaming.

    The device keeps sending until told otherwise, so every path that
    leaves this source must call this. Without it a tuner stays busy
    and keeps pushing packets at a port nobody is reading - not
    harmful, but exactly the kind of thing that stays invisible until
    the day it matters.
    """
    for st in hdhr_devices():
        _hdhr_release_ours(st)
# --- end HDHomeRun ---------------------------------------------------

remote_states: list = []


# A Minitiouner plugged into THIS receiver's USB (2 Dec 2026, for
# GB3OO, which has a Minitiouner and no spare Picotuner). Lynx has never
# driven a Minitiouner itself; the Remote Rx software has, through
# Longmynd. So slave/install.sh --local runs that on this box, sending
# here over loopback, and the receiver treats it as one more entry in
# the Remote Rx list with its own Config card and its own panel.
#
# Its own status port, so a real Remote Rx can keep 10997: the quality
# port is 10801 and the SRT port (unused: loopback is plain UDP) 10847.
# The installer writes this into /etc/lynx-slave.conf, and the key the
# installer made is read from there too, so nothing is typed in twice.
#
# Not a diversity input: Rx 1/Rx 2 diversity stays the Picotuner pair.
LOCAL_MINI_STATUS_PORT = 10897
LOCAL_SLAVE_CONF = "/etc/lynx-slave.conf"


def local_slave_conf() -> dict:
    """KEY and STATUS_PORT from the local Remote Rx's conf, or {} when
    it has not been installed. Read each time: it is a few lines, and
    re-running the installer must not need a Lynx restart to be seen."""
    out = {}
    try:
        with open(LOCAL_SLAVE_CONF) as f:
            for line in f:
                line = line.strip()
                for k in ("KEY", "STATUS_PORT", "LOCAL"):
                    if line.startswith(k + "="):
                        out[k] = line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def remote_sources_cfg() -> list:
    """The configured Slaves, as a list.

    Migrates the older single 'remote_source' section transparently, so
    a receiver configured before this became a list carries on working
    without anyone editing a file. Config written from here on uses
    'remote_sources'.

    The USB Minitiouner, when configured, is appended LAST, after at
    least one Remote Rx slot (a disabled placeholder if none is set
    up). That keeps the Config page's Remote Rx at index 0 and the
    Minitiouner's index fixed, so switching either on or off later
    never moves the other's panel, state or video.
    """
    srcs = config.get('remote_sources')
    if isinstance(srcs, list):
        out = list(srcs)
    else:
        single = config.get('remote_source')
        out = [single] if isinstance(single, dict) and single else []
    lm = config.get('local_minitiouner')
    if isinstance(lm, dict) and lm:
        if not out:
            out.append({"enabled": False, "_placeholder": True})
        conf = local_slave_conf()
        try:
            port = int(conf.get("STATUS_PORT") or LOCAL_MINI_STATUS_PORT)
        except ValueError:
            port = LOCAL_MINI_STATUS_PORT
        out.append({
            "enabled": bool(lm.get("enabled")),
            "status_port": port,
            "key": conf.get("KEY", ""),
            "freq_khz": lm.get("freq_khz") or 0,
            "sr": lm.get("sr") or 0,
            "name": lm.get("name") or "USB Minitiouner",
            "locator": "",
            "settings_version": lm.get("settings_version") or 0,
            "local": True,
        })
    return out


def remote_is_local(i: int) -> bool:
    cfgs = remote_sources_cfg()
    return i < len(cfgs) and bool(cfgs[i].get("local"))


def remote_is_hidden(i: int) -> bool:
    """A placeholder slot nobody has switched on: no panel for it."""
    cfgs = remote_sources_cfg()
    return (i < len(cfgs) and bool(cfgs[i].get("_placeholder"))
            and not remote_states[i]["enabled"])


def _remote_int_or_none(parts, i):
    """parts[i] as an int, or None for "-", a missing field or rubbish.

    The heartbeat's numeric fields are all optional in practice: a
    Remote Rx that cannot read one sends "-" rather than inventing a
    zero, and zero is a real value for several of them.
    """
    try:
        return int(parts[i])
    except (IndexError, ValueError):
        return None


def _blank_remote_state(cfg: dict) -> dict:
    """A state record for one Slave.

    Shaped as a subset of picotuner_state deliberately: the same field
    names, so anything downstream that already reads a tuner's state
    can read this one without a second shape to handle. Fields only a
    richer status port can fill (MER, margin, modcod) are absent rather
    than present-and-empty, so their absence is visible rather than
    looking like a tuner reporting zeros.
    """
    return {
        "status_port": int(cfg.get('status_port', REMOTE_DEFAULT_STATUS_PORT)),
        "enabled": bool(cfg.get('enabled')),
        "locked": False,
        "callsign": "",
        "frequency": "",
        "rx1_raw": "",
        # What the Slave calls itself, from its own SITE line. Held here
        # rather than in config: the Slave is the only thing that knows,
        # and a name typed in at this end would be one more copy to go
        # out of date. Empty until the first packet arrives.
        "name": "",
        "locator": "",
        # Where this Slave's packets come from, learned from its own
        # status traffic rather than configured. The video relay uses
        # it to tell one Slave's stream from another's. Empty until
        # the first packet arrives.
        "addr": "",
        # Which tuner is on the end of that Remote Rx, from its own TUN
        # line: "minitiouner" or "knucker". They measure different
        # things, so the panel labels different fields. Defaults to a
        # Minitiouner because a Remote Rx old enough to send no TUN line
        # is certainly one - and so is any unit whose tuner we failed to
        # recognise.
        "tuner": "minitiouner",
        # How that Remote Rx reaches the network, from its NET line.
        # None rather than a default: a unit old enough to send no NET
        # line has an UNKNOWN connection, and showing "wired" for it
        # would be a reassuring guess about the very thing most likely
        # to be wrong.
        "net_kind": None,       # "wifi", "wired", or None
        "net_dbm": None,        # signal in dBm, Wi-Fi only
        "net_link": None,       # driver's own 0-100 link quality
        "last_seen": 0,
    }


def init_remote_states():
    """Build the state list from config. Called once at startup."""
    global remote_states
    remote_states = [_blank_remote_state(c) for c in remote_sources_cfg()]


_remote_threads_started = set()


def remote_start_enabled():
    """Start the status and quality threads for each enabled Remote Rx
    that has none yet. At startup, and again when one is switched on in
    Config, so switching on needs no restart (21 Nov 2026). Threads are
    never stopped: switching off just marks the state, which refuses
    selection and hides nothing else."""
    for i, st in enumerate(remote_states):
        if not st["enabled"] or i in _remote_threads_started:
            continue
        _remote_threads_started.add(i)
        threading.Thread(target=remote_source_monitor, args=(i,),
                         daemon=True).start()
        # Separate thread from remote_source_monitor rather than parsing
        # both formats in one: the two ports update at different rates and
        # a stall on either must not hold up the other.
        threading.Thread(target=remote_quality_monitor, args=(i,),
                         daemon=True).start()


def remote_start_video():
    """SRT listeners and the video relay, for whatever is enabled. Safe to
    call again: running parts are left alone. A failed bind is not fatal;
    the reason is on the console and in /api/status."""
    if not remote_any_enabled():
        return
    # SRT first, so each loopback port is in place before the relay
    # watches its sockets (it picks up new ones while running, too).
    start_slave_srt_listeners()
    was_running = slave_relay.stats()["running"]
    if slave_relay.start():
        if not was_running:
            print(f"[relay] Slave video ingress listening on {REMOTE_VIDEO_INGRESS_PORT}")
    else:
        print(f"[relay] NOT listening: {slave_relay.bind_error}")


def remote_apply_enabled():
    """After a Config save: take up the Enabled switches now."""
    cfgs = remote_sources_cfg()
    while len(remote_states) < len(cfgs):
        remote_states.append(_blank_remote_state(cfgs[len(remote_states)]))
    for i, c in enumerate(cfgs):
        remote_states[i]["enabled"] = bool(c.get('enabled'))
    remote_start_enabled()
    remote_start_video()


def remote_any_enabled() -> bool:
    return any(s["enabled"] for s in remote_states)


def remote_display_name(i: int) -> str:
    """What to call a Slave on screen.

    Its own announced name when it has sent one, otherwise a generic
    label - an older sender, or the first couple of seconds before the
    first packet lands. Numbered when there is more than one, so two
    unnamed Slaves are still tellable apart. A blank label would look
    broken; a generic one only looks generic.
    """
    st = remote_states[i]
    if st["name"]:
        return st["name"]
    # The USB Minitiouner is named in its own Config card, so use that
    # before it has said anything, rather than a generic "Slave Rx 2".
    cfgs = remote_sources_cfg()
    if i < len(cfgs) and cfgs[i].get("local"):
        return str(cfgs[i].get("name") or "USB Minitiouner")
    return "Slave Rx" if len(remote_states) == 1 else f"Slave Rx {i + 1}"


def _relay_video_for(i: int) -> dict:
    """Per-Slave video counters, or a blank record if the relay is not
    running. Always the same shape so a consumer never has to test
    whether the key exists — the same reasoning as the remotes list
    itself always being present."""
    blank = {"live": False, "kbps": 0, "packets": 0}
    try:
        s = slave_relay.stats()
        v = s.get("sources", {}).get(i)
        if not v:
            return blank
        return {"live": v["live"], "kbps": v["kbps"], "packets": v["packets"]}
    except Exception:
        return blank


# ── Receiver registry ────────────────────────────────────────────
#
# Every receiver Lynx can display, under one numbering:
#
#     1, 2      local Picotuner receivers
#     11 - 15   Slaves
#
# 3 to 10 are left free for a WinterHill, which presents its own
# receivers 5 and 6 and would collide with anything numbered into that
# range.
REMOTE_RECEIVER_ID_BASE = 11
MAX_REMOTE_RECEIVERS = 5

# Which receiver is on screen, when it is one that had to be
# chosen rather than one the receiver arrived at by itself.
# None means a local tuner, and which local tuner is then a
# question tri_watch and diversity already answer.
#
# 2 is the one local value it can hold: Rx 2 chosen with its Watch
# button outside diversity and Tri-Watch. Rx 1 is never stored,
# because None already means Rx 1 there. Anything reading this must
# not assume a non-None value is a Remote - use receiver_is_remote().
#
# Real state, deliberately. This was originally inferred from
# current_stream_url still holding the relay's port, which is
# true when a Slave is displayed and stays true afterwards,
# because nothing clears it when tuning back to RF. The result
# was a local tuner on the panel and a Slave on the screen.
displayed_receiver_id = None


def receiver_state(rid: int):
    """The state record for one receiver, or None if there is no such
    receiver.

    Returns the live dict, not a copy — the monitor threads write to
    these, and a caller holding a snapshot would be reading a receiver's
    state from whenever it happened to ask. One record per receiver,
    one place that hands it out.
    """
    if rid == 1:
        return picotuner_state
    if rid == 2:
        return picotuner_state_b
    if REMOTE_RECEIVER_ID_BASE <= rid < REMOTE_RECEIVER_ID_BASE + MAX_REMOTE_RECEIVERS:
        i = rid - REMOTE_RECEIVER_ID_BASE
        if 0 <= i < len(remote_states):
            return remote_states[i]
    return None


def receiver_ids() -> list:
    """Every receiver that exists, in display order.

    Local receivers always exist, whether or not anything is connected
    to them — the hardware is either there or it is a fault worth
    showing. A Slave exists once it is configured, enabled or not, so a
    disabled one appears switched off rather than vanishing.
    """
    ids = [1, 2]
    for i in range(min(len(remote_states), MAX_REMOTE_RECEIVERS)):
        ids.append(REMOTE_RECEIVER_ID_BASE + i)
    return ids


def receiver_is_remote(rid: int) -> bool:
    return rid >= REMOTE_RECEIVER_ID_BASE


def active_receiver_id():
    """Which receiver is on screen, or None if a stream is.

    THE one derivation point. The port equivalent of this question,
    current_rf_target_port(), already exists and its docstring records
    what happened when it did not: the decision was duplicated across
    call sites, two of them were never taught about tri_watch, and a
    freeze recovery restarted mpv pointed at the wrong receiver's port
    for the whole of a tri_watch session. Same question, same reason to
    answer it in one place.

    Order matters. A Slave is checked first because selecting one is an
    explicit act by somebody at the front panel, where diversity and
    tri_watch are modes the receiver puts itself into.
    """
    # The mode comes first. A Remote Rx is an RF source, so if this
    # receiver is not in RF mode then no receiver is on screen,
    # whatever was selected before.
    #
    # This used to be tested after displayed_receiver_id, and the
    # docstring for that variable says why it looked safe: it is
    # "cleared when anything tunes to RF". Switching to a STREAM does
    # not tune to RF and does not clear it, so a Remote Rx chosen
    # earlier stayed on the OSD while a BATC stream was playing.
    # Reported from a live receiver, 23 Nov 2026.
    if current_mode != "rf":
        return None

    # Set when a Slave is chosen, cleared when anything tunes to
    # RF. The relay keeps its own selection across a switch to a
    # local tuner, so what the relay is forwarding and what is on
    # screen are different questions.
    if displayed_receiver_id is not None:
        if receiver_state(displayed_receiver_id) is not None:
            return displayed_receiver_id
        # Configured away underneath us — a Slave that no longer
        # exists is not on screen, whatever was chosen earlier.
        return None
    if tri_watch_enabled and tri_watch_target_rcv == 2:
        return 2
    # Diversity combines both receivers into one output. Reported as 1
    # because that is the receiver whose tuning and callsign describe
    # what is being watched; rcv 2 is contributing, not being displayed.
    return 1


def active_receiver():
    """The state record for whatever is on screen, or None."""
    rid = active_receiver_id()
    return receiver_state(rid) if rid is not None else None


def remote_online(i: int) -> bool:
    """Derived from last_seen rather than stored. A Slave that stops
    sending must stop appearing present, and a flag set True on receipt
    has no way back to False on its own."""
    last = remote_states[i]["last_seen"]
    return bool(last) and (time.time() - last) < REMOTE_OFFLINE_AFTER_SECS


def remote_quality_monitor(index: int):
    """Background thread: rich status for one Slave, tagged $n,m only.

    Deliberately the tagged format and never the 9904-style column
    table. The comments on picotuner_quality_monitor() and its table
    counterpart record a real, live-confirmed bug where a column shift
    fed one receiver's MER and modcod into another receiver's display,
    with nothing to indicate it. Tagged fields cannot drift: a value is
    whatever its own tag says it is, and an unrecognised tag is ignored
    rather than silently adopted as the next field along.

    Values are stored exactly as sent, as strings. The Slave has already
    done the arithmetic — margin against the modcod threshold, dBm from
    the AGC table — and re-deriving either at this end would be a second
    implementation to keep in step with the first.
    """
    sock = None
    bound_port = None
    while True:
        try:
            st = remote_states[index]
            want_port = st["status_port"] - REMOTE_QUALITY_PORT_OFFSET
            if sock is None or bound_port != want_port:
                if sock is not None:
                    try: sock.close()
                    except Exception: pass
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                # No SO_REUSEADDR/SO_REUSEPORT here, unlike the Picotuner
                # monitors. One Slave, one quality port, one reader: with
                # them set a second process binds the same port and shares
                # the packets silently, which is how a stray listener once
                # ate Picotuner status. A clash should be loud.
                sock.settimeout(5)
                sock.bind(('', want_port))
                bound_port = want_port
                print(f"[remote {index}] quality monitor listening on {want_port}")

            data, addr = sock.recvfrom(4096)

            # Only from the address this Slave's own status comes from.
            # Until that is known the packet cannot be attributed to
            # anybody, and adopting it on the strength of the port alone
            # is how one site's MER ends up on another site's panel.
            if not st["addr"] or addr[0] != st["addr"]:
                continue

            fields = {}
            for line in data.decode(errors='replace').splitlines():
                line = line.strip()
                if line.startswith('$'):
                    parts = line.split(',', 1)
                    if len(parts) == 2:
                        fields[parts[0]] = parts[1].strip()
            if not fields:
                continue

            # Each field written only if the sender actually included it,
            # so a sender that emits a subset leaves the rest absent
            # rather than blanking values it never mentioned.
            if '$12' in fields: st["mer"]         = fields['$12']
            if '$30' in fields: st["margin"]      = fields['$30']
            if '$9'  in fields: st["symbol_rate"] = fields['$9']
            if '$18' in fields: st["modcod"]      = fields['$18']
            if '$14' in fields: st["programme"]   = fields['$14'].replace('_', ' ')
            if '$85' in fields: st["dbm"]         = fields['$85']
            if '$26' in fields: st["agc1"]        = fields['$26']
            if '$27' in fields: st["agc2"]        = fields['$27']
            # Same tags the Picotuner uses, so a Slave and a local
            # tuner fill these rows by the same route.
            if '$31' in fields: st["codec"]       = fields['$31']
            if '$34' in fields: st["audio_codec"] = fields['$34']

            # DVB-T/T2, from a Knucker. Named tags rather than numbers:
            # the numbered ones mirror Longmynd's own status IDs, and
            # these measurements have no Longmynd equivalent, so a
            # number here would be invented and could collide with a
            # real one later. Deliberately NOT folded into "mer" and
            # "dbm" above, however convenient that would be for the
            # panel: an SNR in the MER row would sit beside a
            # Minitiouner's MER and be compared with it.
            if '$SNR' in fields: st["snr"]       = fields['$SNR']
            if '$SSI' in fields: st["ssi"]       = fields['$SSI']
            if '$SQI' in fields: st["sqi"]       = fields['$SQI']
            if '$PER' in fields: st["per"]       = fields['$PER']
            if '$STD' in fields: st["standard"]  = fields['$STD']
            if '$BW'  in fields: st["bandwidth"] = fields['$BW']

        except socket.timeout:
            # Silence is normal and says nothing on its own: the status
            # port decides online/offline, and duplicating that judgement
            # here would give two answers to one question.
            continue
        except Exception as e:
            print(f"[remote {index}] quality monitor: {type(e).__name__}: {e}")
            if sock is not None:
                try: sock.close()
                except Exception: pass
                sock = None
            time.sleep(2)


# ── Remote configuration of a Slave (21 Nov 2026) ──────────────────────
# The Master answers a Slave's heartbeat with that Slave's settings
# whenever the Slave is running an older version. Signed with the key
# shared at build time, so nobody else can retune a Slave; versioned with
# the time Save was pressed, so a replayed old packet cannot wind it back.
REMOTE_CFG_MAGIC = "LYNXCFG1"
REMOTE_CFG_FIELDS = ("freq_khz", "sr", "name", "locator", "srt_latency", "hosts")

# The receivers a Remote Rx sends its pictures to, in order (16 Dec 2026):
# names or IPv4 addresses, up to three. The Remote Rx keeps the address it
# was installed with on the end of whatever is sent, so a wrong list can
# never strand it.
REMOTE_HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")
REMOTE_MAX_HOSTS = 3


def remote_hosts_list(raw):
    """"a, b c" -> ["a", "b", "c"]; None for blank (leave the Remote Rx's
    own list alone). Raises ValueError naming anything that is not a
    host name or address, or more than three."""
    if raw is None:
        return None
    items = [h for h in re.split(r"[\s,;]+", str(raw).strip()) if h]
    if not items:
        return None
    bad = [h for h in items if not REMOTE_HOST_RE.match(h)]
    if bad:
        raise ValueError(f"not a host name or address: {', '.join(bad)}")
    out = []
    for h in items:
        if h not in out:
            out.append(h)
    if len(out) > REMOTE_MAX_HOSTS:
        raise ValueError(f"at most {REMOTE_MAX_HOSTS} receivers")
    return out


def _remote_cfg_latency(cfg: dict):
    """The configured SRT latency in ms, or None when unset.

    Bounded at both ends on the way out as well as on the way in. The
    Remote Rx clamps it too - belt and braces, because the far end is
    the one that cannot be reached when a typo takes it off the air.
    """
    raw = cfg.get("srt_latency")
    if raw in (None, ""):
        return None
    try:
        return max(20, min(8000, int(raw)))
    except (TypeError, ValueError):
        return None


def _remote_cfg_hosts(cfg: dict):
    try:
        return remote_hosts_list(cfg.get("hosts"))
    except ValueError:
        return None


def remote_wanted_settings(i: int):
    """The settings this Master wants Slave i to run, or None when it has
    none to give (no key, or no frequency and symbol rate yet)."""
    cfgs = remote_sources_cfg()
    if i >= len(cfgs):
        return None
    cfg = cfgs[i]
    key = str(cfg.get("key") or "").strip()
    try:
        freq, sr = int(cfg.get("freq_khz") or 0), int(cfg.get("sr") or 0)
    except (TypeError, ValueError):
        return None
    if not key or freq <= 0 or sr <= 0:
        return None
    return {
        "key": key,
        # srt_latency is sent as null when it has never been set, which
        # the Remote Rx reads as "leave whatever the conf says alone".
        # Sending 0 or a default instead would quietly overwrite a value
        # somebody set by hand on the card.
        #
        # It belongs here because it is the one setting that matters on
        # a lossy link, and the sites that need it are the ones nobody
        # can reach (24 Nov 2026: a card with 18.7 dB of margin dropping
        # SRT packets on a distant AP, fixable only over ssh).
        "body": {"v": int(cfg.get("settings_version") or 0), "freq_khz": freq, "sr": sr,
                 "name": str(cfg.get("name") or ""), "locator": str(cfg.get("locator") or ""),
                 "srt_latency": _remote_cfg_latency(cfg),
                 # null when never set: the Remote Rx keeps its own list.
                 "hosts": _remote_cfg_hosts(cfg)},
    }


def remote_settings_packet(body: dict, key: str) -> bytes:
    """MAGIC, the settings as JSON, and an HMAC-SHA256 of both, one per line."""
    head = REMOTE_CFG_MAGIC + "\n" + json.dumps(body, separators=(",", ":"))
    sig = hmac.new(key.encode(), head.encode(), hashlib.sha256).hexdigest()
    return (head + "\n" + sig + "\n").encode()


# An update command: same signing as the settings, under its own magic
# so the two can never be mistaken for one another. Versioned with the
# time the button was pressed, so a captured packet cannot be replayed
# later to force an update nobody asked for.
REMOTE_UPD_MAGIC = "LYNXUPD1"


def remote_update_packet(version: int, ref: str, key: str) -> bytes:
    body = {"v": int(version), "cmd": "update", "ref": str(ref)}
    head = REMOTE_UPD_MAGIC + "\n" + json.dumps(body, separators=(",", ":"))
    sig = hmac.new(key.encode(), head.encode(), hashlib.sha256).hexdigest()
    return (head + "\n" + sig + "\n").encode()


def remote_send_update_if_due(i: int, sock, addr):
    """Send a pending update command, in reply to the heartbeat.

    The same path the settings take, and for the same reason: nothing
    at the Remote Rx's site needs a port open, because this goes back
    to wherever its heartbeat came from.

    Sent on each heartbeat until the Remote Rx reports a different
    version, because a single UDP packet is not a delivery guarantee.
    The Remote Rx ignores a repeat of a command it has already acted
    on, so repeating costs nothing.
    """
    st = remote_states[i]
    pend = st.get("update_pending")
    if not pend:
        return
    cfgs = remote_sources_cfg()
    key = str(cfgs[i].get("key") or "").strip() if i < len(cfgs) else ""
    if not key:
        st["update_pending"] = None
        return
    # Give up after a while rather than ask for ever: a Remote Rx that
    # has not taken it in two minutes is not going to.
    if time.time() - pend["at"] > 120:
        print(f"[remote {i}] update command not taken up, giving up")
        st["update_pending"] = None
        st["update_result"] = "no response"
        return
    try:
        sock.sendto(remote_update_packet(pend["v"], pend["ref"], key), addr)
    except OSError as e:
        print(f"[remote {i}] could not send update command: {e}")


def remote_send_settings_if_due(i: int, sock, addr):
    st = remote_states[i]
    if not st.get("cfg_capable"):
        return   # an older Slave, or one with no key: nothing it could apply
    want = remote_wanted_settings(i)
    if want is None or st.get("cfg_version") == want["body"]["v"]:
        return
    try:
        sock.sendto(remote_settings_packet(want["body"], want["key"]), addr)
        if st.get("cfg_sent_v") != want["body"]["v"]:
            st["cfg_sent_v"] = want["body"]["v"]
            print(f"[remote {i}] sending settings version {want['body']['v']} "
                  f"(Slave has {st.get('cfg_version')})")
    except OSError as e:
        print(f"[remote {i}] could not send settings: {e}")


def lynx_local_version():
    """This receiver's own short commit and branch, or ("-", "-").

    Uses git_cmd rather than its own subprocess call, so it inherits
    the non-interactive environment that stops git trying to prompt for
    credentials where there is no terminal to prompt on.
    """
    ok_c, commit = git_cmd("rev-parse", "--short", "HEAD")
    ok_b, branch = git_cmd("rev-parse", "--abbrev-ref", "HEAD")
    return (commit if ok_c and commit else "-",
            branch if ok_b and branch else "-")


# Paths under slave/ that a Remote Rx carries but never executes.
SLAVE_DOC_SUFFIXES = (".md",)
SLAVE_DOC_PREFIXES = ("slave/docs/",)

# (theirs, ours) -> True/False. Keyed on a pair of commits, so the
# answer cannot change once known. "Cannot tell" is deliberately NOT
# cached: it usually means we do not have their commit yet, and a later
# fetch can turn it into a real answer. Written from request threads
# without a lock, which is safe because the value for a given key is
# always the same - the worst a race can do is run git twice.
_slave_diff_cache: dict = {}
SLAVE_DIFF_CACHE_MAX = 256


def slave_code_changed(theirs: str, ours: str):
    """Does anything the Remote Rx actually RUNS differ between these
    two commits? True, False, or None for "cannot tell".

    A Remote Rx holds a full checkout of this same repository, so its
    commit stops matching ours after any change at all: a QuickLynx
    fix, a line in the CHANGELOG. Offering an update for those is not
    free. It fetches, checks out, restarts the service and then sits on
    probation for two minutes, which costs a picture interruption and a
    write cycle on an SD card in a loft nobody can reach.

    Everything under slave/ counts except documentation, which the card
    carries but never runs. install.sh, the unit file and the conf
    example DO count, even though pressing Update re-runs none of them:
    deciding for ourselves which files matter is exactly the cleverness
    that ends with a real fix never reaching anybody.

    None rather than False when git cannot answer - a commit we do not
    have, a shallow clone, no repo at all. The caller then falls back to
    comparing the commits, so this can only ever be more precise than
    that and never blinder.
    """
    key = (theirs, ours)
    if key in _slave_diff_cache:
        return _slave_diff_cache[key]
    ok, out = git_cmd("diff", "--name-only", theirs, ours, "--", "slave/")
    if not ok:
        return None
    changed = False
    for path in out.splitlines():
        path = path.strip()
        if not path or path.endswith(SLAVE_DOC_SUFFIXES) \
                or path.startswith(SLAVE_DOC_PREFIXES):
            continue
        changed = True
        break
    if len(_slave_diff_cache) >= SLAVE_DIFF_CACHE_MAX:
        _slave_diff_cache.clear()
    _slave_diff_cache[key] = changed
    return changed


def remote_version_state(i: int) -> dict:
    """For the panel: what the Remote Rx runs, against what we run.

    Only compares when both ends are on the same branch and both
    reported a commit. A Remote Rx deliberately held on another branch
    is not "behind", and neither is one whose version we do not know:
    saying so would put an Update button in front of somebody with
    nothing to go on.

    "behind" is the plain fact that the commits differ. "stale" is the
    one the Update button switches on: behind AND carrying a change to
    something the Remote Rx runs. The two are separate because a
    receiver that is behind by a documentation commit should say so
    honestly without asking anybody to restart it over it.
    """
    st = remote_states[i]
    theirs, their_branch = st.get("version"), st.get("branch")
    ours, our_branch = lynx_local_version()
    comparable = bool(theirs and theirs != "-" and ours != "-"
                      and their_branch == our_branch)
    behind = bool(comparable and theirs.rstrip("+") != ours)
    # Both ends know their branch and the branches differ. Separate
    # from "behind", which only has meaning within one branch: a Remote
    # Rx on beta-wip is not an older beta, it is somewhere else.
    #
    # Reported because the panel has to offer a way back. Merging
    # beta-wip into beta and moving the receiver across leaves every
    # Remote Rx still on beta-wip, and "not behind" meant no button
    # ever appeared again - a card strandable by an ordinary merge,
    # recoverable only over ssh (G8YTZ, 24 Nov 2026). The Remote Rx is
    # the one machine nobody can get to, so it must not be possible to
    # strand it from here.
    branch_differs = bool(theirs and theirs != "-" and ours != "-"
                          and their_branch and their_branch != "-"
                          and our_branch and our_branch != "-"
                          and their_branch != our_branch)
    slave_changed = slave_code_changed(theirs.rstrip("+"), ours) if behind \
        else False
    return {
        "remote": theirs or None,
        "remote_branch": their_branch or None,
        "local": ours,
        "local_branch": our_branch,
        "comparable": comparable,
        "behind": behind,
        "branch_differs": branch_differs,
        # True, False, or None when git could not tell us.
        "slave_changed": slave_changed,
        # Unknown counts as yes: never withhold a real fix because we
        # could not prove it was one.
        "stale": bool(behind and slave_changed is not False),
        "modified": bool(theirs and theirs.endswith("+")),
    }


def remote_settings_state(i: int) -> dict:
    """For the panel: is the Slave running what this Master wants?"""
    st = remote_states[i]
    want = remote_wanted_settings(i)
    if not st.get("cfg_capable"):
        state = "no key on the Slave" if st.get("cfg_capable") is False else "not reported"
    elif want is None:
        state = "not set here"
    elif st.get("cfg_version") == want["body"]["v"]:
        state = "applied"
    else:
        state = "sending"
    return {"state": state, "applied": st.get("cfg_version"),
            "wanted": want["body"]["v"] if want else None}


def remote_source_monitor(index: int):
    """Background thread: reads one Slave Rx's status on its own port.

    One thread per Slave, each with its own socket. They could have
    been multiplexed with select(), but a thread that only ever deals
    with one Slave cannot confuse two of them, and the cost is a
    sleeping thread per remote site.

    The parsing is deliberately identical to picotuner_monitor()'s RX1
    handling, because the Slave sends that exact format - the whole
    point of the remote end speaking WinterHill rather than inventing
    something is that no new parser is needed here.

    Same socket handling as the local monitors: REUSEADDR/REUSEPORT, a
    timeout so the loop can notice a closed socket, and a rebuild on
    any error rather than dying. This runs unattended for months.
    """
    st = remote_states[index]
    port = st["status_port"]
    sock = None
    print(f"[remote {index}] listening for a Slave Rx on port {port}")
    while True:
        try:
            if sock is None:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                sock.settimeout(5)
                sock.bind(('', port))

            data, addr = sock.recvfrom(4096)
            st["last_seen"] = time.time()
            # Only on change: this runs on every heartbeat from every
            # Slave, and rebuilding the relay map two or three times a
            # second for no reason would take its lock needlessly.
            if st["addr"] != addr[0]:
                print(f"[remote {index}] source address {st['addr'] or '(none)'} -> {addr[0]}")
                st["addr"] = addr[0]
                relay_refresh_sources()

            for line in data.decode(errors='replace').splitlines():
                line = line.strip()
                if line.startswith("CFG"):
                    # "CFG <version>": the settings the Slave is running,
                    # or "CFG -" for a Slave with no key, which cannot be
                    # configured from here (21 Nov 2026).
                    v = line[3:].strip()
                    st["cfg_version"] = int(v) if v.isdigit() else None
                    st["cfg_capable"] = v != "-"
                    continue
                if line.startswith("VER"):
                    # "VER <commit> <branch>": the code the Remote Rx is
                    # running, so the panel can say whether it is behind
                    # this receiver. Two fixed fields, "-" when the
                    # remote has no git metadata to report.
                    parts = line.split()
                    was = st.get("version")
                    st["version"] = parts[1] if len(parts) >= 2 else None
                    st["branch"] = parts[2] if len(parts) >= 3 else None
                    # The version changing is how an update reports
                    # itself finished: there is no acknowledgement to
                    # wait for, and the Remote Rx restarts to apply it,
                    # so the next heartbeat is the first word back.
                    if st.get("update_pending") and st["version"] != was:
                        print(f"[remote {index}] now running {st['version']}")
                        st["update_pending"] = None
                        st["update_result"] = f"updated to {st['version']}"
                    continue
                if line.startswith("TUN"):
                    # "TUN <kind>": which tuner the Remote Rx found on
                    # its USB. The panel shows the fields that tuner
                    # actually measures: a Knucker reports SNR and
                    # bandwidth, a Minitiouner MER and symbol rate, and
                    # showing one tuner's labels over the other's
                    # numbers would be worse than showing nothing.
                    #
                    # An unknown kind is left as it was rather than
                    # stored: a newer Remote Rx reporting a tuner this
                    # receiver has never heard of is better served by a
                    # Minitiouner's panel than by a blank one.
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] in REMOTE_TUNER_KINDS:
                        st["tuner"] = parts[1]
                    continue
                if line.startswith("NET"):
                    # "NET <kind> <dbm> <link>": how the Remote Rx is
                    # attached to the network, with "-" for anything it
                    # could not read. Three fixed fields.
                    #
                    # Here because the RF figures can be immaculate
                    # while the pictures are broken, and until now the
                    # panel had no way to say so. 24 Nov 2026: a card at
                    # 25.1 dB MER and 18.7 dB margin produced grey
                    # frames and freezes at the repeater, and the cause
                    # was its Wi-Fi being on a distant AP. Hours went on
                    # the decoder, the branch, the SD card and the
                    # encoder before anybody looked at the radio.
                    #
                    # An older Remote Rx sends no NET line, which leaves
                    # these as None and the panel simply omits the row -
                    # right, because "unknown" and "wired" are different
                    # things and only one of them is reassuring.
                    parts = line.split()
                    if len(parts) >= 2 and parts[1] in ("wifi", "wired", "-"):
                        st["net_kind"] = None if parts[1] == "-" else parts[1]
                        st["net_dbm"] = _remote_int_or_none(parts, 2)
                        st["net_link"] = _remote_int_or_none(parts, 3)
                    continue
                if line.startswith("DST"):
                    # "DST active n/N host" or "DST standby n/N host"
                    # (16 Dec 2026): this Remote Rx has a list of
                    # receivers; "active" means its pictures come here,
                    # "standby" that they go to the host named. An older
                    # Remote Rx, or one with a single receiver, sends no
                    # DST line, and the panel shows no row.
                    parts = line.split()
                    if len(parts) >= 4 and parts[1] in ("active", "standby"):
                        st["dst_role"] = parts[1]
                        st["dst_pos"] = parts[2]
                        st["dst_host"] = parts[3]
                        st["dst_seen"] = time.time()
                    continue
                if line.startswith("SITE"):
                    # "SITE <locator> <name>" - locator first because a
                    # name contains spaces and a locator does not, so
                    # name-first cannot be split reliably. "-" means no
                    # locator given; the field is always present so the
                    # parser never has to guess whether the first token
                    # is a locator or the start of a name.
                    parts = line.split(None, 2)
                    if len(parts) >= 2:
                        loc = parts[1]
                        st["locator"] = "" if loc == "-" else loc
                    st["name"] = parts[2].strip() if len(parts) >= 3 else ""
                    continue
                if not line.startswith("RX1"):
                    continue
                rx1 = line.replace("RX1", "").strip()
                st["rx1_raw"] = rx1
                parts = rx1.split()
                # "search" and "lost" both mean not locked - same set
                # picotuner_monitor() uses, for the same reason.
                unlocked_states = {"search", "lost", ""}
                if len(parts) >= 2 and parts[-1] not in unlocked_states:
                    st["locked"] = True
                    # The first callsign-like word, as for a Picotuner
                    # (rx_line_callsign), and the whole name as the
                    # service. The Slave sends the service name, which
                    # can be several words: "GB3OO HD" gave the callsign
                    # "HD" and a blank Service (Bench Tuner, 21 Nov 2026).
                    # "LOCKED" (no SDT) is a lock with neither.
                    name = " ".join(parts[1:])
                    st["callsign"] = rx_line_callsign(parts, unlocked_states)
                    st["service"] = "" if name == "LOCKED" else name
                    st["frequency"] = parts[0].rstrip("TB")
                else:
                    st["locked"] = False
                    st["callsign"] = ""
                    st["service"] = ""
                    if parts:
                        st["frequency"] = parts[0].rstrip("TB")
            # The reply goes back to the address and port the heartbeat came
            # from: the Slave's router keeps that path open, so this works
            # behind NAT with no port forwarding at the Slave's site.
            # A reply to every heartbeat (16 Dec 2026): how a Remote Rx with
            # a list of receivers knows this one is here. Unsigned, as it
            # carries nothing; an older Remote Rx's parsers reject it.
            try:
                sock.sendto(b"LYNXACK1\n", addr)
            except OSError:
                pass
            remote_send_settings_if_due(index, sock, addr)
            remote_send_update_if_due(index, sock, addr)
        except socket.timeout:
            pass
        except Exception as e:
            print(f"[remote {index}] monitor error: {type(e).__name__}: {e}")
            if sock:
                try: sock.close()
                except Exception: pass
                sock = None
            time.sleep(1)


# ── Diversity combiner process management ────────────────────
diversity_enabled: bool = False
# The receivers were last TUNED as a diversity pair. Outlives
# diversity_enabled across a Remote Rx being watched (which stops the
# combining but tunes nothing), and keeps the local Watch buttons greyed
# until a tune leaves diversity: Justin, 1 Dec 2026, after watching Rx 2
# back from a Remote gave a lock and no picture.
diversity_tuned: bool = False

MAX_DIAGNOSTIC_EVENTS = 200
diagnostics = {
    "mpv_restarts_total": 0,
    "mpv_restarts_by_reason": {},
    "started_at": time.time(),
    "events": [],  # each: {"t": timestamp, "category": str, "detail": str}
}

def record_diagnostic_event(category: str, detail: str = "", count_as_mpv_restart: bool = True):
    """Records an event for the diagnostics page - mpv starts/stops/
    restarts (routine tunes, and the anomaly-driven restarts from
    rf_mpv_lifecycle_monitor and mpv_decoder_health_monitor), and other
    correlatable events like Picotuner connectivity, all land on the
    same timeline so cause and effect (e.g. a connectivity drop
    followed by decode errors) can be read directly rather than
    manually cross-referencing the OSD against separate logs.
    count_as_mpv_restart=False for non-mpv events, so the summary
    counter (labelled "mpv" in the UI) stays accurate."""
    now = time.time()
    if count_as_mpv_restart:
        diagnostics["mpv_restarts_total"] += 1
        diagnostics["mpv_restarts_by_reason"][category] = diagnostics["mpv_restarts_by_reason"].get(category, 0) + 1
    diagnostics["events"].append({"t": now, "category": category, "detail": detail})
    if len(diagnostics["events"]) > MAX_DIAGNOSTIC_EVENTS:
        diagnostics["events"] = diagnostics["events"][-MAX_DIAGNOSTIC_EVENTS:]
DIVERSITY_COMBINER_CMD = None  # subprocess.Popen handle, or None if not running
DIVERSITY_STATS_PATH = "/tmp/lynx_diversity_stats.json"

def start_diversity_combiner():
    """Launches diversity_combiner_pcr.py as a managed background
    process. Idempotent — calling this while already running is a
    safe no-op, matching the pattern used for mpv/ffmpeg elsewhere
    in this file.

    Defensively kills any orphaned instance first, regardless of
    what DIVERSITY_COMBINER_CMD's in-memory state says. The combiner
    is launched with os.setsid, detaching it into its own process
    group — if Lynx itself crashes or is restarted while the
    combiner is running, the combiner does NOT die with it and keeps
    holding its ports, but Lynx's own in-memory tracking of it is
    lost on restart either way. Without this, the next diversity
    launch attempt fails to bind those same ports with "Address
    already in use" — confirmed as a real, repeatable cause of
    diversity mode failing after any earlier crash."""
    global DIVERSITY_COMBINER_CMD
    if DIVERSITY_COMBINER_CMD is not None and DIVERSITY_COMBINER_CMD.poll() is None:
        return  # already running under our own tracking
    subprocess.run(["pkill", "-9", "-f", "diversity_combiner_pcr.py"], capture_output=True)
    time.sleep(0.3)  # let the OS actually release the ports before we try to bind them again
    cfg = config['picotuner']
    div_cfg = config['diversity']
    script_path = Path(__file__).parent / "diversity_combiner_pcr.py"
    cmd = (
        f"python3 -u {script_path} "
        f"--port-a {picotuner_ts_port('a', cfg)} "
        f"--port-b {picotuner_ts_port('b', cfg)} "
        f"--out-ip 127.0.0.1 --out-port {div_cfg['combiner_out_port']} "
        f"--live-stats-file {DIVERSITY_STATS_PATH} --stats-interval 1.0 "
        f"--mer-switch-dwell-secs {div_cfg.get('mer_switch_dwell_secs', 10.0)} "
        f"--mer-switch-margin-db {div_cfg.get('mer_switch_margin_db', 1.0)}"
    )
    DIVERSITY_COMBINER_CMD = subprocess.Popen(
        cmd, shell=True,
        stdin=subprocess.DEVNULL,
        stdout=open("/tmp/diversity_combiner.log", "w"),
        stderr=subprocess.STDOUT,
        preexec_fn=os.setsid
    )

def stop_diversity_combiner():
    """Stops the combiner process if running. Safe no-op otherwise."""
    global DIVERSITY_COMBINER_CMD
    _kill_process_reliably(DIVERSITY_COMBINER_CMD, pkill_pattern="diversity_combiner_pcr.py")
    DIVERSITY_COMBINER_CMD = None
    # Stats file reflects a now-dead process — remove it rather than
    # leaving stale numbers behind for /api/status to keep reporting.
    try:
        os.remove(DIVERSITY_STATS_PATH)
    except FileNotFoundError:
        pass

def read_diversity_stats():
    """Returns the combiner's own live rolling-window stats, written
    to a small file once a second — see diversity_combiner_pcr.py.
    Returns None if diversity mode isn't active or the file isn't
    there yet (e.g. combiner only just started). Deliberately cheap:
    a single file existence check and read, no polling loop or
    socket of its own — reuses work the combiner was already doing
    for its own console output."""
    if not diversity_enabled:
        return None
    try:
        with open(DIVERSITY_STATS_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None

# ── BATC stream cache ─────────────────────────────────────────
# Cached server-side to avoid hammering the BATC API.
# Refreshed on startup, manually via /api/streams/refresh,
# and automatically every hour.
BATC_CACHE_TTL = 3600  # seconds
_batc_cache: list = []
_batc_cache_time: float = 0

# ── Pydantic models ───────────────────────────────────────────
class TuneRequest(BaseModel):
    freq: int               # kHz — the REAL downlink/satellite frequency
                             # when lnb_lo_khz is set, otherwise the
                             # direct frequency to tune to
    sr: int                 # kS/s
    plug: str = "a"
    lnb_lo_khz: int = 0      # LNB local oscillator frequency in kHz.
                             # 0 = no LNB, freq is sent directly.
                             # When set, Lynx subtracts this from freq
                             # before sending to the Picotuner — e.g.
                             # a standard Ku-band LNB (9750000 kHz LO)
                             # downconverts a QO-100 downlink of
                             # 10489500 kHz to an IF of 739500 kHz,
                             # which is what the Picotuner actually
                             # needs to be tuned to.
    rcv: int = 1             # 1 or 2 — which actual receiver circuit
                             # (NOT the same thing as plug, which only
                             # selects the physical antenna input — see
                             # tri_watch's own config comments for the
                             # full rcv/fplug distinction). Only
                             # meaningful outside diversity mode, which
                             # always tunes both receivers together.
                             # Defaults to 1, preserving every existing
                             # caller's behaviour exactly - added
                             # specifically so tri_watch's arbitrator
                             # can reuse this exact, proven tune/display
                             # path for Rx2 too, rather than maintaining
                             # its own, separate reimplementation of it.

class DvbtTuneRequest(BaseModel):
    freq: int                 # Hz - the actual frequency. No LNB and no
                              # transverter arithmetic: this tuner is on
                              # an aerial, not behind a down-converter.
                              # Hz rather than kHz because that is what
                              # the device's own API takes, and a unit
                              # converted at the edge is a unit somebody
                              # eventually converts twice.
    modulation: str = "t8dvbt2"
                              # tNdvbt2 / tNdvbt / aNqamNNN, where N is the
                              # nominal channel bandwidth in MHz. Explicit
                              # rather than "auto": auto was confirmed to
                              # fail repeatedly on a mux that locks within
                              # seconds when the modulation is given.
    program: Optional[str] = None
                              # Program number within the multiplex. None
                              # locks the mux without selecting a service,
                              # which is useful for checking a signal.
    device_id: Optional[str] = None
                              # Which HDHomeRun. None uses the default -
                              # the configured preference if present,
                              # otherwise the first one found.

class StreamRequest(BaseModel):
    url: str
    name: str = ""  # friendly display name, e.g. "GB3OO" — chosen by
                     # whoever initiated the stream, not inspected from
                     # the stream's own content. Shown on the OSD.

class PresetTuneRequest(BaseModel):
    name: str

class PresetSaveRequest(BaseModel):
    type: str = "rf"  # "rf" or "stream" - determines which fields below are used
    name: str = ""  # if blank, auto-generated from frequency (rf only)
    # RF fields (type="rf")
    freq: Optional[int] = None
    sr: Optional[int] = None
    plug: str = "a"
    lnb_lo_khz: int = 0
    # Stream field (type="stream")
    url: Optional[str] = None
    # DVB-T2 fields (type="dvbt"). freq_hz rather than reusing freq:
    # that one is kHz by long-standing convention throughout Lynx, and
    # the device's own API works in Hz. Two units in one field is how a
    # 437 MHz contact once got logged as 0.437 MHz.
    freq_hz: Optional[int] = None
    modulation: Optional[str] = None
    program: Optional[str] = None

class SiteConfigUpdate(BaseModel):
    name: str
    callsign: str
    location: str
    locator: str

class PicotunerConfigUpdate(BaseModel):
    host: str
    cmd_port: int
    cmd_port_b: int
    ts_port: int
    ts_port_b: int
    status_port: int
    receivers: Optional[str] = None   # "share" or "protect"

class DiversityConfigUpdate(BaseModel):
    mer_switch_dwell_secs: Optional[float] = None
    mer_switch_margin_db: Optional[float] = None
    hard_freeze_breaker_enabled: Optional[bool] = None
    hard_freeze_breaker_threshold: Optional[int] = None
    hard_freeze_breaker_window_secs: Optional[float] = None
    hard_freeze_breaker_cooldown_secs: Optional[float] = None
    hard_freeze_breaker_required_clean_secs: Optional[float] = None
    hard_freeze_breaker_min_retry_interval_secs: Optional[float] = None

class SqueakConfigUpdate(BaseModel):
    # On by default - it is idle until a sequence arrives, and a
    # receiver that measures itself when someone sends a test is more
    # useful than one that must be configured first.
    enabled: bool = True
    # Blank means "monitor of the default output", which is what almost
    # everyone wants and needs no maintenance if the output changes.
    source: str = ""
    # Worth matching to the gap between passes in the test file, so the
    # previous result is still on screen while an adjustment is made.
    hold_secs: float = 45.0


class GnssConfigUpdate(BaseModel):
    # automatic (default): GPS always wins once it has a confirmed,
    # stable fix (see lynx_gnss.LocatorTracker) - it overwrites
    # portable_locator itself, live, no restart. Until then - cold
    # start, indoors, or simply no HAT - portable_locator is untouched,
    # so it quietly falls back to whatever is already configured there.
    # manual: the operator's own typed value in the QRZ card is
    # authoritative and GPS, even if a HAT is fitted and locked, is
    # never allowed to overwrite it.
    #
    # No "off": an earlier version had one, stopping the whole reader.
    # Removed - a site with no HAT costs nothing either way (the
    # reader fails quietly and keeps retrying), and a site WITH a HAT
    # fitted should almost always want at least GPS time sync (see
    # time_sync below) even while keeping GPS out of the locator,
    # which Manual mode already gives with no downside. If an older
    # config still has "off" saved, it's treated the same as "manual"
    # (see _on_gnss_locator_change) - it just never gets cleaned up to
    # "manual" automatically.
    mode: str = "automatic"
    # Independent of mode above (deliberately - a fixed value entered
    # for Manual locator mode is still worth correcting the system
    # clock from, and the two questions "should GPS drive the
    # portable locator" and "should GPS feed chrony" are genuinely
    # separate ones). Default on: it fails quietly if chrony isn't
    # configured for it (see lynx_gnss._connect_chrony_sock), so
    # there's no downside to leaving it on for an install that hasn't
    # set up the chrony side yet.
    time_sync: bool = True

class QrzConfigUpdate(BaseModel):
    enabled: bool
    api_key: str
    settle_secs: float
    suppress_mins: float
    portable_locator: str = ""
    lookup_username: str = ""    # QRZ XML Data API login - a genuinely
    lookup_password: str = ""    # separate credential from api_key above
                                   # (that one's for the Logbook API only).
                                   # Both blank by default; the lookup
                                   # feature simply does nothing if either
                                   # is empty, rather than erroring.
    lookup_for_notifications: bool = False  # whether tri_watch's own
                                              # "someone else wants in"
                                              # notification does a name
                                              # lookup at all - independent
                                              # of whether QRZ logging
                                              # itself (enabled, above) is on
class SlackConfigUpdate(BaseModel):
    enabled: bool
    webhook_url: str
    settle_secs: float
    message_template: str

class CompanionConfigUpdate(BaseModel):
    enabled: bool
    lock_url: str
    lock_settle_secs: float
    unlock_url: str
    unlock_settle_secs: float
    gpio_enabled: bool
    gpio_pin: int
    gpio_polarity: str

class GpioTxConfigUpdate(BaseModel):
    enabled: bool
    pin: int
    polarity: str
    power_up_settle_secs: float
    power_down_settle_secs: float
    schedule_weekday_start: str
    schedule_weekday_end: str
    schedule_weekend_start: str
    schedule_weekend_end: str
    on_url: str = ""    # fired once on each Tx on/off transition, same
    off_url: str = ""   # timings as the pin - e.g. Companion stream start/stop

class QuickLynxConfigUpdate(BaseModel):
    """Off by default. It holds an outbound connection to BATC, and most
    Lynx installations are terrestrial repeaters that would never use
    it - so opt-in rather than opt-out."""
    enabled: bool = False


class DisplayConfigUpdate(BaseModel):
    ppm_style: str = "full_fat"  # "skeleton" or "full_fat"
    # Display refresh rate, 50 or 60. 50 by default: broadcast
    # television here is 25 fps, so each frame occupies exactly two
    # refreshes. At 60 Hz a 25 fps source needs 3:2 pulldown - frames
    # held alternately for two refreshes and three - which shows as
    # judder on any horizontal pan. Applied at start-up, on save and when
    # a screen comes back - see _reapply_refresh_rate().
    refresh_hz: int = 50
    # Cap on display height in lines. Read by lynx_start.sh at startup,
    # so a change needs a restart to take effect.
    max_height: int = lynx_platform.DEFAULT_MAX_HEIGHT
    # "hdmi" (resolved to the first HDMI output at launch), "auto" to let
    # mpv choose, or an explicit mpv device name from /api/audio/devices.
    audio_device: str = "hdmi"

class TriWatchRfSourceUpdate(BaseModel):
    enabled: bool = True   # unchecked = this source is omitted from
                            # tri_watch entirely, same as not listing
                            # it in config.yaml at all
    rcv: int                # 1 or 2 - which receiver this source uses
    fplug: str = "a"        # which physical Picotuner plug feeds this receiver
    freq: int                # kHz, matching the same convention used
                              # throughout Lynx's own tuning UI
    sr: int                  # kS/s
    lnb_lo_khz: int = 0
    label: str = ""
    callsign: str = ""

class TriWatchStreamSourceUpdate(BaseModel):
    enabled: bool = True
    domain: str = ""
    app: str = ""
    streamname: str = ""
    port: int = 1935
    label: str = ""
    waiting_message: str = ""

class NonaRemoteUpdate(BaseModel):
    name: str               # as the hub lists it: rx-g8ytz
    freq: int = 0           # kHz; shown only while it is tuned to this, 0 = whatever it is on
    label: str = ""

class TriWatchSourcesUpdate(BaseModel):
    enabled: bool
    rx1: TriWatchRfSourceUpdate
    rx2: TriWatchRfSourceUpdate
    stream: TriWatchStreamSourceUpdate
    remotes: Optional[List[NonaRemoteUpdate]] = None    # None: a page from before Nona-Watch, keep them
    hub: Optional[str] = None
    loop_guard: Optional[bool] = None

class LynxBarConfigUpdate(BaseModel):
    """How long the Lynx Bar stays up after a new transmission.

    0 means permanently, which is a fair choice for somebody watching a
    repeater's input rather than a programme: the bar is then a
    standing readout instead of a notification.
    """
    hold_secs: int = 15


class OsdConfigUpdate(BaseModel):
    """How long the rest of the on-screen display - corner boxes, PPM,
    magic eye - stays up after a new station. 0 is Always (the default,
    so nobody's screen changes unasked); -1 is Off, a clean picture
    until the Screen button asks for it. The Lynx Bar's hold_secs takes
    -1 for Off in the same way.

    Separate from the bar's own setting because they answer different
    questions: the bar is "who's this?", the rest is the instruments.
    Asked for by G8KOE, who watches at home and finds them in the way.
    """
    hold_secs: int = 0


class PathfinderConfigUpdate(BaseModel):
    """Only the three settings worth changing from the UI. The span and
    distance limits stay in config.yaml deliberately - they are tuned
    once against the shipped map data and then never touched, and
    exposing every knob makes the page harder to scan."""
    enabled: bool = True
    delay_secs: float = 2.0
    duration_secs: float = 30.0
    # The test card shown when Pathfinder has no map (a stream, or a
    # station with no QRZ locator). Off: plain black, no card, no caption
    # (Justin, 2 Nov 2026). Pathfinder's own maps are not affected.
    placeholder_card: bool = True


class RemoteSourceConfigUpdate(BaseModel):
    """A Slave Rx - a receiver at another site forwarding its tuner
    status here over the network. See the Lynx-Slave-Rx repository for
    the remote end.

    Off by default: a receiver with no Slave should need no
    configuration at all, and should bind no extra port.

    status_port is NOT the local Picotuner's 9997. picotuner_monitor()
    binds that on all interfaces, so a Slave sending there would
    collide with the receiver's own tuner status. 10997 keeps Lynx's
    own -93/-96 offsets free for the table and $n,m ports when those
    are added.
    """
    enabled: bool = False
    status_port: int = 10997
    # The SRT listener's port; 0 = the status port minus 50 (10947), which
    # is what the Slave assumes too unless its conf says otherwise.
    srt_port: int = 0
    # Remote configuration: the key shared with the Slave at build time,
    # and the settings sent to it. A settings_version is stamped on save.
    key: str = ""
    freq_khz: int = 0
    sr: int = 0
    name: str = ""
    locator: str = ""
    # None means "leave whatever the Remote Rx already has". Not 300:
    # a default here would push a value at every card the first time
    # anybody pressed Save on this page.
    srt_latency: Optional[int] = None
    # Receivers to send the pictures to, in order: "a, b, c". Blank or
    # None leaves the Remote Rx's own list alone.
    hosts: Optional[str] = None


class LocalMinitiounerConfigUpdate(BaseModel):
    """The USB Minitiouner card: a Minitiouner on this receiver's own
    USB, run by slave/install.sh --local. No port or key here: both are
    read from /etc/lynx-slave.conf, which the installer wrote."""
    enabled: bool = False
    freq_khz: int = 0
    sr: int = 0
    name: str = ""


class HdhomerunConfigUpdate(BaseModel):
    """The HDHomeRun card on the config page. There was no such section
    before, so its Save button saved nothing (patch_hdhr_after_atsc3.py)."""
    address: str = ""
    names: dict = {}           # device ID -> friendly name; empty = default
    prefer_device_id: Optional[str] = None   # None = leave as it is


class ConfigUpdateRequest(BaseModel):
    site: Optional[SiteConfigUpdate] = None
    picotuner: Optional[PicotunerConfigUpdate] = None
    diversity: Optional[DiversityConfigUpdate] = None
    notifications_qrz: Optional[QrzConfigUpdate] = None
    notifications_slack: Optional[SlackConfigUpdate] = None
    notifications_companion: Optional[CompanionConfigUpdate] = None
    notifications_gpio_tx: Optional[GpioTxConfigUpdate] = None
    quicklynx: Optional[QuickLynxConfigUpdate] = None
    display: Optional[DisplayConfigUpdate] = None
    tri_watch: Optional[TriWatchSourcesUpdate] = None
    pathfinder: Optional[PathfinderConfigUpdate] = None
    lynx_bar: Optional[LynxBarConfigUpdate] = None
    osd: Optional[OsdConfigUpdate] = None
    gnss: Optional[GnssConfigUpdate] = None
    squeak: Optional[SqueakConfigUpdate] = None
    remote_source: Optional[RemoteSourceConfigUpdate] = None
    local_minitiouner: Optional[LocalMinitiounerConfigUpdate] = None
    hdhomerun: Optional[HdhomerunConfigUpdate] = None

# ── Helpers ───────────────────────────────────────────────────
def stop_current():
    """Stop current stream/transcode/RF reception entirely - kills mpv
    and deliberately does NOT restart it, unlike every other tune/
    stream path in this file. This previously pointed mpv at the raw,
    single-tuner Picotuner UDP port (9941) instead of actually
    stopping anything - but the Picotuner is a hardware demodulator
    that keeps transmitting TS data on that port continuously
    regardless of what Lynx's own software does, so if that tuner was
    genuinely locked, mpv would just start playing its raw feed
    directly instead of stopping. Since one source usually dominates
    the diversity combiner's output anyway, this could look nearly
    identical to what was already on screen - confirmed live as the
    reason Stop appeared to do nothing at all. The overlay's own
    cover stays up as soon as current_mode is "idle" regardless
    (state["mode"] isn't "rf" or "stream"), which is exactly the
    intended, visible "nothing is playing" result."""
    global current_mode, current_preset, mpv_running_for_rf
    # One-time defensive sweep for any leftover ffmpeg transcode
    # process from before streams were switched to direct mpv
    # playback — harmless no-op once none remain.
    subprocess.run(["pkill", "-9", "-f", "ffmpeg.*udp://127.0.0.1:9945"], capture_output=True)
    subprocess.run(["pkill", "-9", "-f", "ffplay"], capture_output=True)
    stop_ffmpeg_bg()  # in case an old background stream is somehow still running
    current_mode = "idle"
    current_preset = ""
    mpv_running_for_rf = False

    def _stop_mpv():
        start_transition_cover()
        kill_mpv()  # deliberately NOT restart_mpv() - Stop means stop, not "switch to
                     # whatever the raw tuner happens to be showing"
        # Deliberately NOT end_transition_cover() here - confirmed as
        # the real cause of a reported ~1s flash of raw desktop when a
        # tri_watch stream ends. The cover's own marker file is
        # checked by the overlay in near-real-time (every frame), but
        # state["mode"]/state["mpv_running_for_rf"] only update via
        # its own, much slower periodic /api/status poll. Removing the
        # marker here happened fast enough that the overlay could
        # still be working off stale "still streaming" state for a
        # second or two afterwards - marker gone + stale-but-still-
        # "locked" belief together briefly told it to show through the
        # now-transparent cover, except mpv had already been killed,
        # so there was nothing left behind it but the desktop. The
        # cover should simply stay up indefinitely after a genuine
        # stop - only a path that starts a NEW, successfully-rendering
        # source (which already calls end_transition_cover() itself,
        # only once rendering is actually confirmed) should ever take
        # it back down.
    threading.Thread(target=_stop_mpv, daemon=True).start()

def fetch_batc_streams_from_api() -> list:
    """Fetch live streams directly from BATC API. Call sparingly."""
    url = "https://batc.org.uk/live-api/stream_list.php"
    with urllib.request.urlopen(url, timeout=10) as r:
        data = json.loads(r.read().decode())
    results = []
    for category, streams in data.items():
        if not isinstance(streams, list):
            continue
        for s in streams:
            if not isinstance(s, dict) or not s.get('active'):
                continue
            if s.get('stream_listed') != '1':
                continue
            title = s.get('stream_title', '').strip()
            stream_url = s.get('stream_output_url', '').strip()
            if not title or not stream_url:
                continue
            results.append({
                "name": title,
                "url": f"rtmp://rtmp.batc.org.uk/live/{stream_url}",
                "repeater": s.get('stream_type_repeater', '0') == '1',
                "active": s.get('active')
            })
    results.sort(key=lambda x: (0 if x['repeater'] else 1, x['name']))
    return results

def get_batc_streams_cached() -> list:
    """Return cached BATC stream list, refreshing if stale (>1 hour)."""
    global _batc_cache, _batc_cache_time
    age = time.time() - _batc_cache_time
    if age > BATC_CACHE_TTL or not _batc_cache:
        try:
            _batc_cache = fetch_batc_streams_from_api()
            _batc_cache_time = time.time()
        except Exception as e:
            pass  # Return stale cache on error
    return _batc_cache
    """Send a command to the Picotuner."""
    cfg = config['picotuner']
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.sendto(cmd.encode(), (cfg['host'], picotuner_cmd_port('a', cfg)))
    sock.close()

def ryde_cmd(request: dict) -> dict:
    """Send a command to the Ryde network interface.

    RYDE DISABLED (temporarily, at user request) — Ryde's own preset
    list was found to grow without bound over time (a leak on Ryde's
    own side, outside Lynx's visibility), and was crashing Ryde
    itself. Body commented out rather than removed, for easy
    re-enabling later if wanted.
    """
    raise HTTPException(status_code=503, detail="Ryde integration is currently disabled")
    # cfg = config['ryde']
    # try:
    #     with socket.create_connection((cfg['host'], cfg['port']), timeout=3) as s:
    #         s.sendall(json.dumps(request).encode())
    #         response = b""
    #         while True:
    #             chunk = s.recv(4096)
    #             if not chunk:
    #                 break
    #             response += chunk
    #             try:
    #                 return json.loads(response.decode())
    #             except json.JSONDecodeError:
    #                 continue
    # except Exception as e:
    #     raise HTTPException(status_code=503, detail=f"Ryde unavailable: {e}")

# ── API: Status ───────────────────────────────────────────────
@app.get("/api/nona/receivers", tags=["Status"],
         summary="The BATC hub's remote receivers",
         description="Every receiver on the hub, as Nona-Watch sees it, for choosing from. Asks the hub if Lynx isn't watching it already.")
def nona_receivers(hub: str = ""):
    tw = config.get('tri_watch') or {}
    where = lynx_hub_list.parse_hub(hub or tw.get('hub') or lynx_hub_list.DEFAULT_HUB)
    if where is None:
        raise HTTPException(status_code=400, detail="The hub's address is a name or number and a port, such as 192.0.2.1:9900")
    if nona_hub is not None and nona_hub.hub == where and nona_hub.heard_at and time.monotonic() - nona_hub.heard_at < 10:
        got = nona_hub.receivers
    else:
        try:
            got = lynx_hub_list.fetch(where)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Couldn't ask the hub: {e}")
        if got is None:
            raise HTTPException(status_code=502, detail="The hub isn't answering.")
    return {"receivers": sorted(got.values(), key=lambda r: r["name"]), "most": lynx_hub_list.MAX_REMOTES}

def _default_tri_watch_label(src_cfg):
    """A sensible fallback label for a tri_watch source that wasn't
    given an explicit one in config."""
    if src_cfg.get('type') == 'rf':
        return f"RF Rx{src_cfg.get('rcv', 1)} ({src_cfg.get('freq', '?')} kHz)"
    elif src_cfg.get('type') == 'stream':
        return src_cfg.get('streamname', 'Stream')
    elif src_cfg.get('type') == 'remote':
        return _nona_short(src_cfg.get('name'))
    return "Unknown source"

def _nona_short(name):
    """rx-g8ytz-2 as people say it: G8YTZ-2."""
    name = str(name or '')
    return (name[3:] if name.startswith('rx-') else name).upper()

def _nona_remote(src_cfg):
    """(the receiver as the hub last described it or None, its state in lynx_hub_list.state's words)."""
    rx = nona_hub.get(src_cfg.get('name')) if nona_hub is not None else None
    own = (config.get('site') or {}).get('callsign', '')
    return rx, lynx_hub_list.state(rx, src_cfg, own if lynx_hub_list.guard_loops(config.get('tri_watch'), own) else '')

def _nona_station(src_cfg):
    """Whose picture a source has, if it can tell: "" for a stream."""
    if src_cfg.get('type') == 'rf':
        st = picotuner_state_b if src_cfg.get('rcv', 1) == 2 else picotuner_state
        return (st.get('callsign') or '') if st.get('locked') else ''
    if src_cfg.get('type') == 'remote':
        rx, now = _nona_remote(src_cfg)
        return rx['callsign'] if now == 'live' else ''
    return ''

def get_tri_watch_status():
    """Builds the /api/status "tri_watch" section - a list of every
    configured, enabled source (Rx1, Rx2, a stream input and up to six
    remote receivers), each with its own current active/locked status,
    determined however is appropriate for that source's type. Purely a
    status snapshot - no priority/arbitration logic here (Stage 2+).

    RF sources are distinguished by `rcv` (1 or 2 - which actual
    receiver/demodulator circuit), NOT `plug` (a/b - which physical
    antenna input that circuit reads from). Confirmed directly against
    _tune_impl()'s own, existing logic (2026-08-01): outside diversity
    mode, a manual tune ALWAYS sends rcv=1 regardless of which plug was
    selected - "plug B" in ordinary use still runs through the same
    rcv=1 circuit, not a second one. picotuner_state_b (rcv=2's status)
    is only ever genuinely populated during diversity mode, where rcv=1
    and rcv=2 are each tuned separately and explicitly. An earlier
    version of this function checked plug instead of rcv, which would
    have silently, permanently shown "no lock" for any RF source
    configured with plug: b outside diversity mode, regardless of
    actual signal quality - caught and fixed before ever being deployed
    to real hardware."""
    if not tri_watch_enabled:
        return {"enabled": False, "sources": []}

    sources_out = []
    # Deliberately the startup snapshot, NOT config.get('tri_watch',
    # {}).get('sources', []) - see tri_watch_sources_cfg's own
    # module-level comment. Confirmed as a real, reported bug when this
    # read the live config directly: saving a Tri-Watch Sources change
    # on the Config page reassigns the in-memory config immediately,
    # well before any restart - reading it here would desync this
    # status display from tri_watch_probes (built once at startup) the
    # instant a source was added/removed/reordered, breaking the whole
    # display rather than just leaving it correctly showing the old,
    # still-actually-running configuration until a genuine restart.
    for idx, src_cfg in enumerate(tri_watch_sources_cfg):
        if not src_cfg.get('enabled', False):
            continue
        src_type = src_cfg.get('type')
        entry = {
            "idx": idx,
            "type": src_type,
            "label": src_cfg.get('label') or _default_tri_watch_label(src_cfg),
        }
        if src_type == 'rf':
            rcv = src_cfg.get('rcv', 1)
            state = picotuner_state_b if rcv == 2 else picotuner_state
            entry["rcv"] = rcv
            entry["active"] = state["locked"]
        elif src_type == 'stream':
            probe = tri_watch_probes.get(idx)
            entry["active"] = probe.is_active if probe is not None else None
            entry["last_change"] = probe.last_change if probe is not None else None
        elif src_type == 'remote':
            rx, now = _nona_remote(src_cfg)
            entry.update(name=src_cfg.get('name'), active=now == 'live', state=now,
                         callsign=(rx or {}).get('callsign', ''), khz=(rx or {}).get('khz', 0))
        else:
            entry["active"] = None
        sources_out.append(entry)

    return {
        "enabled": True,
        "sources": sources_out,
        "displayed_source_idx": tri_watch_arbitrator.displayed_idx,
        "notification": tri_watch_arbitrator.get_notification(),
    }

def tri_watch_startup_tune():
    """Actively tunes every enabled RF source in tri_watch to its own
    configured frequency/symbol-rate at startup, rather than resuming
    whatever was previously tuned - the whole point for a dedicated
    repeater receiver is coming up on known, correct inputs every time,
    regardless of what happened before the restart.

    Sends raw tune commands directly rather than going through tune()/
    _tune_impl() - confirmed neither can actually do what's needed
    here: outside diversity mode, tune() only ever commands rcv=1
    regardless of which plug is requested; in diversity mode it forces
    rcv=1 and rcv=2 to the SAME frequency/symbol-rate, for combining.
    Neither can independently tune two receivers to two different
    values, which is exactly what two tri_watch RF sources need (e.g.
    the same-frequency/different-symbol-rate weak-signal technique).

    rcv=2 genuinely needs its own command port (cmd_port_b) - sending
    it to the shared port with a different rcv= value in the command
    text does NOT work, confirmed the hard way during diversity mode's
    own development. Same 0.3s settling delay between commands that
    diversity-mode tuning already proved necessary too: sent back-to-
    back with no gap, rcv=1 could intermittently fail to lock despite
    a strong signal.

    Deliberately does NOT touch mpv, the display, or current_mode at
    all - deciding what's actually worth showing is Stage 2's job
    (once priority/arbitration logic exists), not this one's."""
    cfg = config['picotuner']
    # tri_watch_sources_cfg (the startup snapshot - see its own
    # module-level comment) rather than reading config directly - by
    # the time this runs (after _resume_on_startup's own 7s delay) the
    # two are identical anyway, since this only ever executes once,
    # immediately at startup, before any Config-page edit could
    # possibly have happened - but reading the same source of truth as
    # everything else here avoids any doubt.
    for idx, src in enumerate(tri_watch_sources_cfg):
        if not src.get('enabled', False) or src.get('type') != 'rf':
            continue
        rcv = src.get('rcv')
        if rcv not in (1, 2):
            print(f"[tri_watch] startup tune: source {idx} has an invalid rcv - skipping")
            continue
        try:
            tuner_freq = calc_tuner_freq(src['freq'], src.get('lnb_lo_khz', 0))
            # Record the converter in use for this receiver, so the OSD
            # and Web UI can show the real on-air frequency rather than
            # the IF. tri_watch tunes the board itself rather than going
            # through tune(), so without this nothing ever set these and
            # a tri_watch source with a converter displayed the IF.
            set_converter_state(rcv, src['freq'], src.get('lnb_lo_khz', 0),
                                'tri_watch startup tune')
            fplug = src.get('fplug', 'a' if rcv == 1 else 'b')
            cmd = (f"[to@wh] rcv={picotuner_rcv('a' if rcv == 1 else 'b')} "
                   f"fplug={fplug} offset=0 freq={tuner_freq} srate={src['sr']}")
            if rcv == 1:
                picotuner_cmd(cmd)
            else:
                sock_b = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock_b.sendto(cmd.encode(), (cfg['host'], picotuner_cmd_port('b', cfg)))
                finally:
                    sock_b.close()
            record_commanded_tune(rcv, src['freq'], src['sr'],
                                  src.get('lnb_lo_khz', 0), fplug)
            print(f"[tri_watch] startup tune: Rx{rcv} -> {src['freq']} kHz / {src['sr']} kS/s")
        except Exception as e:
            print(f"[tri_watch] startup tune: source {idx} (Rx{rcv}) failed: {e}")
        time.sleep(0.3)  # same settling delay diversity-mode tuning already proved necessary

class PortDrainer:
    """Continuously reads and discards UDP packets from a port -
    used to keep a non-displayed RF source's TS stream from going
    completely unread while another source is what's actually being
    shown.

    Built to test a specific hypothesis (2026-08-01, not yet confirmed
    on real hardware): every other proven-working RF path that runs
    both receivers simultaneously (diversity mode) always has SOMETHING
    continuously reading from both TS ports - the combiner process.
    tri_watch never did: only whichever port mpv is actively watching
    ever gets read at all, and the other, non-displayed source's full
    TS stream goes into a port with nothing on the other end. If the
    Picotuner shares any internal buffering/resources between its two
    output paths, a permanently unread stream could plausibly
    destabilize the other one too - consistent with the reported
    pattern: both receivers failing together (not just the unread one),
    and even matching same-frequency/same-symbol-rate diversity-mode
    settings (ruling out an RF-domain explanation) still failing under
    tri_watch specifically, where this draining never happened.

    Tested directly with real UDP sockets: correctly receives packets
    sent to its port, and correctly releases the port on stop() so
    something else (mpv) can bind to it afterward."""
    def __init__(self, port):
        self.port = port
        self._sock = None
        self._thread = None
        self._stop_flag = threading.Event()

    def start(self):
        if self._thread is not None:
            return
        self._stop_flag.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                         name=f"tri_watch-drain-{self.port}")
        self._thread.start()

    def stop(self):
        self._stop_flag.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._thread = None
        self._sock = None

    def _run(self):
        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.bind(('0.0.0.0', self.port))
            self._sock.settimeout(1.0)
            while not self._stop_flag.is_set():
                try:
                    self._sock.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
        except Exception as e:
            print(f"[tri_watch] port drainer for port {self.port} failed: {e}")

tri_watch_port_drainers = {}  # idx -> PortDrainer, for enabled RF sources not currently displayed

def _tri_watch_sync_drainers(currently_displayed_rf_idx):
    """Ensures every enabled RF source EXCEPT the one currently being
    displayed by mpv (if any) has an active port-drainer running -
    call this any time the displayed source changes (to RF, to
    stream, or to idle) so the set of drained ports always matches
    reality. Pass None if no RF source is currently displayed (stream
    playing, or idle) - every enabled RF source gets drained in that
    case."""
    # Deliberately the startup snapshot - see tri_watch_sources_cfg's
    # own module-level comment. This runs repeatedly during live
    # operation (any time the displayed source changes), so it has the
    # exact same index-mismatch risk as the arbitrator loop if it read
    # the live config instead - tri_watch_port_drainers is keyed by
    # the same startup indices as tri_watch_probes.
    # Disabled by default. PortDrainer was built to test a hypothesis
    # that was never confirmed on real hardware - see its own docstring -
    # and it causes a definite, reproducible failure: the drainer holds
    # the TS port of a source that has since become the displayed one,
    # so mpv cannot bind it, fails instantly with "Address already in
    # use", and the lifecycle logic retries for ever while the cover
    # stays up. Tuner locked, stream arriving at full rate, and a black
    # screen - which looks like a hardware fault and is not.
    #
    # Confirmed live: `ss -ulnp` showing python3 holding 9942 while mpv
    # died on every attempt, surviving restarts because the drainer
    # re-acquires the port during startup. The stop path evidently does
    # not always release it, and the exact mechanism is not yet
    # understood.
    #
    # An unproven mitigation for a hypothetical problem should not stay
    # switched on when it is causing a proven one. Re-enable with
    # tri_watch.port_drainers: true to investigate the original
    # hypothesis again, once the release path is properly understood.
    if not (config.get('tri_watch', {}) or {}).get('port_drainers', False):
        # Release anything already running, so turning it off takes
        # effect immediately rather than only after a restart.
        for idx in list(tri_watch_port_drainers):
            drainer = tri_watch_port_drainers.pop(idx, None)
            if drainer is not None:
                try: drainer.stop()
                except Exception: pass
        return

    sources = tri_watch_sources_cfg
    cfg = config['picotuner']
    for idx, src in enumerate(sources):
        if not src.get('enabled', False) or src.get('type') != 'rf':
            continue
        rcv = src.get('rcv', 1)
        port = picotuner_ts_port('b' if rcv == 2 else 'a', cfg)
        if idx == currently_displayed_rf_idx:
            drainer = tri_watch_port_drainers.pop(idx, None)
            if drainer is not None:
                drainer.stop()
        else:
            if idx not in tri_watch_port_drainers:
                drainer = PortDrainer(port)
                drainer.start()
                tri_watch_port_drainers[idx] = drainer

class TriWatchArbitrator:
    """Decides which tri_watch source (if any) should currently be
    displayed, and tracks "someone else wants in" notifications for
    the OSD to show. Built and unit-tested as a standalone, pure-logic
    class before ever being wired to real mpv/Picotuner control (7
    scenarios confirmed directly: idle-to-active, notification-while-
    displayed, no duplicate re-notification, handover on the displayed
    source going inactive, notification expiry, everything-inactive-
    goes-idle, and re-notification after a source drops out and comes
    back) - kept exactly as tested, so display_callback/idle_callback
    are the only genuinely new, untested surface here.

    display_callback(idx, source_cfg) is called whenever the
    arbitrator decides a NEW source should become the one shown -
    responsible for actually starting mpv/RF playback. idle_callback()
    is called when nothing should be shown anymore. Both are only ever
    called on a genuine transition, never repeatedly for a source
    that's already displayed.

    settling_seconds: a source must be continuously active for at
    least this long before the arbitrator acts on it at all (for
    either display switching or a notification) - confirmed live as
    genuinely needed: brief, noise-induced or accidental short-burst
    "locks" were triggering notifications (and could equally have
    triggered an unwanted switch) for something that was never a real,
    sustained transmission. Applied uniformly to both the initial
    display decision and notifications, not just notifications
    specifically - a brief noise burst causing an unwanted switch when
    nothing was previously displayed seemed just as worth filtering out
    as an unwanted notification while something else plays.
    """
    def __init__(self, display_callback, idle_callback, notification_duration_secs=20,
                 settling_seconds=15, lock_confirm_seconds=3):
        self.display_callback = display_callback
        self.idle_callback = idle_callback
        self.notification_duration_secs = notification_duration_secs
        self.settling_seconds = settling_seconds
        self.lock_confirm_seconds = lock_confirm_seconds
        self.displayed_idx = None
        self.notification = None  # {"message": str, "triggered_at": float, "source_idx": int} or None
        self._notified_while_active = set()
        self._pending_since = {}  # idx -> monotonic time first seen active, not yet "settled" (for notifications)
        self._confirmed_active = {}  # idx -> bool, the debounced state actually used for switching decisions
        self._pending_confirm_change = {}  # idx -> (candidate_state, monotonic time first seen) - for the short switching debounce

    def _confirm_for_switching(self, active_map: dict) -> dict:
        """A SEPARATE, much SHORTER debounce than _settle() below -
        requires lock_confirm_seconds of a sustained state change
        (either direction: becoming active OR becoming inactive)
        before it's reported here, used only for the actual display-
        switching decision (both showing something new and noticing
        the current source went away). Matches the same, already-
        proven ~3s "confirm before acting" pattern normal RF mode
        already gets from rf_mpv_lifecycle_monitor() (its own
        LOCK_CONFIRM_POLLS/LOSS_CONFIRM_POLLS, deliberately bypassed
        entirely while tri_watch is enabled, since that monitor has no
        concept of tri_watch's own source selection at all - see its
        own docstring). Without this, tri_watch's arbitrator inherited
        none of that protection once the display decision was changed
        to react immediately to the raw signal - confirmed live as a
        real, reported symptom: brief flicker in the raw lock signal
        (invisible on the OSD, which applies its own, separate
        smoothing) was repeatedly tearing down and re-establishing the
        display, most visible as a picture briefly appearing then
        disappearing again, or on a source with more flicker, never
        getting a complete cycle to show anything at all."""
        now = time.monotonic()
        confirmed = {}
        for idx, raw_active in active_map.items():
            last_confirmed = self._confirmed_active.get(idx, False)
            if raw_active == last_confirmed:
                self._pending_confirm_change.pop(idx, None)
            else:
                pending = self._pending_confirm_change.get(idx)
                if pending is None or pending[0] != raw_active:
                    self._pending_confirm_change[idx] = (raw_active, now)
                elif (now - pending[1]) >= self.lock_confirm_seconds:
                    self._confirmed_active[idx] = raw_active
                    last_confirmed = raw_active
                    self._pending_confirm_change.pop(idx, None)
            confirmed[idx] = last_confirmed
        return confirmed

    def _settle(self, active_map: dict) -> dict:
        """Filters a raw active_map down to only sources that have been
        CONTINUOUSLY active for at least settling_seconds - a source
        that drops out and comes back starts its settling clock over
        from scratch, same as a genuinely fresh activation."""
        now = time.monotonic()
        settled = {}
        for idx, active in active_map.items():
            if not active:
                self._pending_since.pop(idx, None)
                settled[idx] = False
                continue
            if idx not in self._pending_since:
                self._pending_since[idx] = now
            settled[idx] = (now - self._pending_since[idx]) >= self.settling_seconds
        # Sources present in _pending_since but no longer in active_map
        # at all (e.g. a source got disabled) shouldn't linger forever.
        for idx in list(self._pending_since):
            if idx not in active_map:
                self._pending_since.pop(idx, None)
        return settled

    def step(self, active_map: dict, sources_cfg: list, build_message_fn, order=None, quiet=()):
        """active_map: {source_idx: bool} - current active/locked state
        for every enabled source, RAW (not debounced at all).
        sources_cfg: the tri_watch.sources config list.
        build_message_fn(idx, src_cfg) -> str, called only when a
        genuinely new notification is actually needed.
        order, quiet: from lynx_hub_list.plan() - the order to try
        sources in when nothing is on screen (the list's own when not
        given), and sources whose station is on screen already or has
        been announced, which are therefore not waiting for anything.

        Two SEPARATE debounces, for two genuinely different concerns:
        - _confirm_for_switching() (short, ~lock_confirm_seconds):
          used for the actual display/switching decision - matches the
          same, already-proven "confirm before acting" protection
          normal RF mode already gets from rf_mpv_lifecycle_monitor(),
          which tri_watch's arbitrator otherwise inherits none of at
          all, since that monitor is deliberately bypassed while
          tri_watch is enabled. Confirmed live as genuinely necessary:
          without it, brief flicker in the raw lock signal (invisible
          on the OSD, which applies its own, separate smoothing) was
          repeatedly tearing the display down and re-establishing it,
          sometimes never completing a full cycle at all.
        - _settle() (much longer, ~settling_seconds): used ONLY for
          deciding whether a notification appears for a new, waiting
          source - filtering brief, noise-induced "locks" out of the
          notification specifically, not the actual switch. Confirmed
          live as a real bug when this and the switching decision were
          accidentally the same debounce: a flickering raw signal could
          then also block the actual picture from ever appearing,
          despite the OSD showing a solid green light throughout."""
        switch_map = self._confirm_for_switching(active_map)
        settled_map = self._settle(active_map)

        for idx in list(self._notified_while_active):
            if not settled_map.get(idx, False):
                self._notified_while_active.discard(idx)

        # Noticing the displayed source going inactive uses the SHORT
        # switching debounce, not the raw signal directly - a brief
        # flicker shouldn't tear down an already-good display.
        if self.displayed_idx is not None and not switch_map.get(self.displayed_idx, False):
            self.displayed_idx = None
            self.notification = None

        if self.displayed_idx is None:
            # The initial display decision ALSO uses the SHORT
            # switching debounce - confirmed sustained for
            # lock_confirm_seconds, not just a momentary blip, but
            # still far short of the much longer notification-only
            # settling_seconds. Tries every currently-confirmed-active
            # source in order, moving on immediately if one fails,
            # rather than stopping at the first (failing) one -
            # confirmed as a real, live bug otherwise: if the earliest-
            # indexed source's display attempt failed, the arbitrator
            # would keep retrying only that same source forever on
            # every subsequent step(), never even attempting a
            # different, genuinely active source that might actually
            # work.
            last_exception = None
            for idx in (order if order is not None else range(len(sources_cfg))):
                if not switch_map.get(idx, False):
                    continue
                try:
                    # displayed_idx is only set AFTER display_callback
                    # genuinely succeeds (doesn't raise) - confirmed as
                    # a real, live bug otherwise: if the switch silently
                    # failed or got reverted by something else, the
                    # arbitrator would believe it had already succeeded
                    # and never retry, leaving the display stuck wrong
                    # indefinitely with no way to notice.
                    self.display_callback(idx, sources_cfg[idx])
                except Exception as e:
                    last_exception = e
                    print(f"[tri_watch] source {idx} failed to display, trying next active source if any: {e}")
                    continue
                self.displayed_idx = idx
                self._notified_while_active.discard(idx)
                self.notification = None
                return
            if last_exception is not None:
                raise last_exception  # every active source failed - still surface this rather than going silently idle
            self.idle_callback()
            return

        # Notifications about a NEW, waiting source DO use the settled
        # view - this is what the settling timer was actually meant
        # for, filtering out brief, noise-induced or accidental short-
        # burst "locks" from popping up a notification for something
        # that was never a real, sustained transmission.
        for idx in range(len(sources_cfg)):
            if idx == self.displayed_idx or idx in quiet:
                continue
            if settled_map.get(idx, False) and idx not in self._notified_while_active:
                message = build_message_fn(idx, sources_cfg[idx])
                self.notification = {"message": message, "triggered_at": time.time(), "source_idx": idx}
                self._notified_while_active.add(idx)
                break  # one new notification per step - avoids piling several up if multiple go active in the same instant

    def get_notification(self):
        """Returns the current notification dict if still within its
        display window, else None."""
        if self.notification is None:
            return None
        if time.time() - self.notification["triggered_at"] > self.notification_duration_secs:
            return None
        return self.notification

def _build_tri_watch_message(idx, src_cfg):
    """Builds the "someone else wants in" notification text for a
    given source. RF uses a configurable template (tri_watch's own,
    genuinely separate from the existing Slack notification system's
    template - that one's built specifically around RF-lock events
    with fields a stream source has no equivalent for, and wiring the
    two together properly is Stage 4's job, not this one's) - default
    wording matches what was actually asked for. Stream sources use
    plain, user-typed text, since there's no live "who's transmitting"
    data available for a stream the way there is for RF.

    No format-based callsign validation here (an earlier version tried
    filtering on "contains at least one digit", after the Picotuner's
    own status parsing was observed picking up a stray word as though
    it were a genuine callsign) - removed after Justin's own, direct
    correction: callsign formats are genuinely diverse across countries
    (his own EI3IOB/EI3IO span both 2- and 3-letter suffixes, and
    GB3RS-style calls exist too), and a heuristic risks rejecting a
    real, valid callsign in some format this doesn't account for. The
    settling timer (see TriWatchArbitrator) already solves the actual
    underlying problem more robustly - a transient parsing artifact
    can't survive settling_seconds of sustained activity, so there's no
    need to also guess at which specific values are "real"."""
    if src_cfg.get('type') == 'rf':
        rcv = src_cfg.get('rcv', 1)
        state = picotuner_state_b if rcv == 2 else picotuner_state
        live_callsign = state.get('callsign') or 'A station'

        # QRZ name lookup, if configured, happens entirely in the
        # BACKGROUND - never synchronously here. Confirmed as a real,
        # serious risk otherwise: this function runs inside the
        # arbitrator's own step() loop, which must stay responsive for
        # tri_watch to work at all - a slow/unreachable QRZ could
        # block it for the better part of a minute (multiple chained
        # network timeouts: login, lookup, retry-after-expiry),
        # delaying every other tri_watch decision for that entire
        # window. The notification fires immediately with just the
        # callsign; _kick_off_qrz_notification_lookup() below handles
        # updating it in place afterwards, only if the same
        # notification (matched by source_idx) is still showing by
        # the time the lookup completes.
        qrz_cfg = config.get('notifications', {}).get('qrz', {})
        if qrz_cfg.get('lookup_for_notifications') and live_callsign != 'A station':
            _kick_off_qrz_notification_lookup(idx, live_callsign, qrz_cfg, src_cfg)

        return _format_rf_notification(live_callsign, "", src_cfg)
    elif src_cfg.get('type') == 'stream':
        site_callsign = config.get('site', {}).get('callsign') or 'this input'
        return src_cfg.get('waiting_message') or f"Someone is waiting to access {site_callsign} via the web stream"
    elif src_cfg.get('type') == 'remote':
        rx, _ = _nona_remote(src_cfg)
        who = (rx or {}).get('callsign') or 'A station'
        return f"{who} is waiting, received by {src_cfg.get('label') or _nona_short(src_cfg.get('name'))}"
    return "Another source wants attention"


def _format_rf_notification(live_callsign, name, src_cfg):
    """Builds the actual RF notification text, given whatever name is
    currently known (empty string if none). Shared by both
    _build_tri_watch_message()'s own immediate, name-less call and
    _kick_off_qrz_notification_lookup()'s later, name-included one, so
    the two can never drift apart in formatting."""
    name_prefix = f"{name} " if name else ""
    template = config.get('tri_watch', {}).get(
        'rf_notification_template',
        "{name_prefix}{callsign} is waiting to access {configured_callsign} on {frequency}")
    try:
        result = template.format(
            callsign=live_callsign,
            name=name,
            name_prefix=name_prefix,
            configured_callsign=src_cfg.get('callsign') or src_cfg.get('label') or 'this input',
            frequency=f"{src_cfg.get('freq', 0) / 1000:.3f} MHz",
        )
    except (KeyError, ValueError) as e:
        print(f"[tri_watch] rf_notification_template has an unusable placeholder ({e}) - using a plain fallback")
        return f"{name_prefix}{live_callsign} is waiting on {src_cfg.get('label') or 'another input'}"

    # A known name that the (possibly custom, possibly predating this
    # feature) template doesn't actually reference anywhere would
    # otherwise be silently dropped - confirmed as a real, reported
    # gap: Python's str.format() ignores any keyword it's given that
    # the template string doesn't use, so a template written before
    # this feature existed computed the name correctly and then simply
    # never showed it. Prepend it directly in that case, rather than
    # requiring every existing, already-configured template to be
    # manually updated just for the feature to do anything at all.
    if name and "{name_prefix}" not in template and "{name}" not in template:
        result = f"{name} {result}"

    return result


def _kick_off_qrz_notification_lookup(idx, live_callsign, qrz_cfg, src_cfg):
    """Runs the QRZ name lookup in a background thread - see
    _build_tri_watch_message()'s own comment for why this must never
    run synchronously on the arbitrator's own step() loop. If it
    completes while the SAME notification (matched by source_idx) is
    still the one showing, rebuilds and replaces its message to
    include the name. If a different/newer notification has since
    replaced it, or it's already expired, the result is simply
    discarded - never overwrites something unrelated."""
    def _worker():
        looked_up = lynx_notifications.qrz_callsign_lookup(
            qrz_cfg.get('lookup_username', ''),
            qrz_cfg.get('lookup_password', ''),
            live_callsign)
        if not looked_up:
            return

        # Wait briefly for the arbitrator to actually set
        # self.notification. Confirmed as a real, reproduced race
        # otherwise: this thread is started from INSIDE
        # _build_tri_watch_message(), before that function has even
        # returned its own message string back to the arbitrator's
        # step() - which only sets self.notification on the very next
        # line after that return. Normally a gap of microseconds, but
        # a cached lookup (near-instant, e.g. the same callsign
        # checked moments earlier via the /diagnostics test tool) can
        # genuinely complete and check here before that single
        # assignment has happened at all, silently discarding a
        # perfectly good result. This bounded wait costs nothing in
        # the normal case and only ever matters for this brief window.
        deadline = time.time() + 2.0
        current = tri_watch_arbitrator.notification
        while (current is None or current.get("source_idx") != idx) and time.time() < deadline:
            time.sleep(0.05)
            current = tri_watch_arbitrator.notification
        if current is None or current.get("source_idx") != idx:
            return  # never appeared in time, or a different one is showing now

        updated_message = _format_rf_notification(live_callsign, looked_up, src_cfg)
        # Re-check immediately before writing - a best-effort UI
        # enhancement, not something safety-critical, so this narrows
        # the race against the notification expiring/changing between
        # the check above and now without needing a full lock.
        current = tri_watch_arbitrator.notification
        if current is not None and current.get("source_idx") == idx:
            current["message"] = updated_message

    threading.Thread(target=_worker, daemon=True).start()


def _tri_watch_display_source(idx, src_cfg):
    global displayed_receiver_id
    """The arbitrator's display_callback - actually switches to show
    the given source. Reuses the exact same, proven tune()/
    start_stream() paths a manual memory/preset selection would use,
    rather than a separate, custom reimplementation of the display
    logic - per Justin's own suggestion, after tri_watch's earlier,
    hand-built RF-switching code missed a subtle but critical detail
    (re-sending a fresh tune command every time, exactly like manual
    selection always does) that a parallel reimplementation was always
    at genuine risk of drifting from, and did.

    For RF sources: sets tri_watch_target_rcv so the now tri_watch-
    aware rf_mpv_lifecycle_monitor() knows which receiver to actually
    watch and start mpv for, then calls tune() itself. This is
    genuinely fire-and-forget for the mpv-starting part - exactly like
    a normal, manual RF tune already is - since tune() itself never
    starts mpv directly; the monitor handles confirming a stable lock
    and getting mpv running from there, with its own, already-proven
    retry logic, rather than this function needing its own, separate
    copy of that same logic.

    RF and stream sources need genuinely different locking: tune() and
    start_stream() both acquire tune_lock internally, so this function
    must never also acquire it itself, or it would deadlock against
    itself."""
    global tri_watch_target_rcv, mpv_running_for_rf, current_mode
    src_type = src_cfg.get('type')
    if src_type == 'rf':
        rcv = src_cfg.get('rcv', 1)
        # Stop draining THIS source's own port before mpv (once
        # rf_mpv_lifecycle_monitor confirms lock) tries to bind to it -
        # a drainer and mpv can't both be bound to the same UDP port at
        # once - while every other enabled RF source keeps being
        # drained. See PortDrainer's own docstring for why this might
        # matter.
        _tri_watch_sync_drainers(idx)
        tri_watch_target_rcv = rcv
        # Confirmed as a real bug: mpv_running_for_rf is a single,
        # shared flag that doesn't distinguish which receiver mpv is
        # actually running for. Switching targets here (e.g. Rx1 to
        # Rx2) left it True from the previous receiver's session, so
        # rf_mpv_lifecycle_monitor()'s own `not mpv_running_for_rf`
        # check believed mpv was "already running" and never attempted
        # to start it for the new target - it only got reset
        # asynchronously by tune()'s own _kick_mpv() thread, after a
        # delay, which wasn't reliably resolving this. Reset it
        # immediately, synchronously, right here instead, so the very
        # next poll correctly sees nothing running yet for this target.
        mpv_running_for_rf = False
        # Raised here, for BOTH paths below, rather than being left to
        # fall out of tune() as a side effect.
        #
        # The cover belongs to the switch, not to the retune. It was
        # only ever raised inside tune(), so when the retune-skip below
        # was added - correctly, since re-tuning a receiver already on
        # frequency just drops the lock and costs seconds - the cover
        # silently went with it. Confirmed live: switching to an
        # already-tuned Rx1 showed the bare acquisition screen, OSD and
        # all, with no cover at all, while an Rx2 switch that happened
        # to still need a retune covered correctly. The difference was
        # never the receiver; it was whether that particular switch had
        # a retune to hide behind.
        #
        # mpv is restarted either way - rf_mpv_lifecycle_monitor() owns
        # that, and lowers this once it has confirmed real rendering -
        # so either way there is a gap, and either way it wants
        # covering. tune() calling start_transition_cover() again on the
        # retune path is harmless: nested starts extend a cover rather
        # than restarting its clock.
        start_transition_cover()
        _fplug = src_cfg.get('fplug', 'a' if rcv == 1 else 'b')
        _lo = src_cfg.get('lnb_lo_khz', 0)
        # Skip the tuner command when it would change nothing. tri_watch
        # tunes every enabled RF source once at startup and leaves them
        # there, so switching which one is DISPLAYED normally needs no
        # tuning at all - but this went through tune() regardless, which
        # dropped the lock and made the receiver reacquire from scratch:
        # several seconds of black screen every time the display changed.
        #
        # The comparison is against what Lynx last COMMANDED this
        # receiver, not against what the board reports. A reported
        # frequency lags by a second or two and is briefly stale at
        # exactly the moment of a switch, which is when it would be
        # consulted; an earlier attempt compared against it and wrongly
        # skipped retunes. What was commanded is exact and immediate.
        #
        # Anything unknown or different retunes as before, and the
        # record is discarded whenever the board might have changed
        # underneath - see forget_commanded_tune().
        if commanded_tune_matches(rcv, src_cfg['freq'], src_cfg['sr'],
                                  _lo, _fplug):
            current_mode = "rf"
            # A local tuner is being displayed now, whatever was
            # chosen before.
            displayed_receiver_id = None
            set_converter_state(rcv, src_cfg['freq'], _lo,
                                'tri_watch display, already tuned')
            print(f"[tri_watch] now displaying source {idx}: RF Rx{rcv} "
                  f"(no retune - already commanded to this)")
        else:
            tune(TuneRequest(
                freq=src_cfg['freq'],
                sr=src_cfg['sr'],
                plug=_fplug,
                lnb_lo_khz=_lo,
                rcv=rcv,
            ))
            print(f"[tri_watch] now displaying source {idx}: RF Rx{rcv}")
    elif src_type == 'stream':
        # No RF source is being displayed while a stream plays - every
        # enabled RF source should be drained, and tri_watch_target_rcv
        # cleared so rf_mpv_lifecycle_monitor() knows there's nothing
        # for it to do.
        _tri_watch_sync_drainers(None)
        tri_watch_target_rcv = None
        url = f"rtmp://{src_cfg['domain']}/{src_cfg['app']}/{src_cfg['streamname']}"
        start_stream(StreamRequest(url=url, name=src_cfg.get('label', '')))
        print(f"[tri_watch] now displaying source {idx}: stream")
    elif src_type == 'remote':
        # A remote receiver on the hub: its transport stream, untouched, over
        # SRT. Played as a stream is, so the local tuners carry on watching.
        _tri_watch_sync_drainers(None)
        tri_watch_target_rcv = None
        rx, _ = _nona_remote(src_cfg)
        where = src_cfg.get('label') or _nona_short(src_cfg.get('name'))
        who = (rx or {}).get('callsign')
        start_stream(StreamRequest(url=lynx_hub_list.stream_url(nona_hub.hub, src_cfg['name']),
                                   name=f"{who} via {where}" if who else where))
        print(f"[tri_watch] now displaying source {idx}: remote receiver {src_cfg['name']}")

def _tri_watch_go_idle():
    global tri_watch_target_rcv
    if current_mode != "idle":
        stop_current()
        print("[tri_watch] no sources active - going idle")
    # No RF source is displayed while idle either - drain everything
    # and clear the target so rf_mpv_lifecycle_monitor() has nothing
    # to watch.
    _tri_watch_sync_drainers(None)
    tri_watch_target_rcv = None

tri_watch_arbitrator = TriWatchArbitrator(
    _tri_watch_display_source, _tri_watch_go_idle,
    notification_duration_secs=config.get('tri_watch', {}).get('notification_duration_secs', 20),
    settling_seconds=config.get('tri_watch', {}).get('settling_seconds', 15),
    lock_confirm_seconds=config.get('tri_watch', {}).get('lock_confirm_seconds', 3))

# ---------------------------------------------------------------------
#  End-of-contact station map
# ---------------------------------------------------------------------
#  Shows a full-screen card - where the station was, the path back here,
#  and the signal figures from the contact - for a configurable window
#  after the station stops transmitting. It replaces the idle logo
#  screen rather than compositing over video, so it can never obscure a
#  live picture.
#
#  No timers anywhere, deliberately. This follows the same pattern as
#  TriWatchArbitrator.get_notification(): store a timestamp, work out on
#  read whether the card is due, showing, or finished. A stale timer
#  firing a card over a station that has since come back simply cannot
#  happen, because nothing is ever scheduled.
#
#  WHY A WATCHER LOOP AND NOT A HOOK IN picotuner_monitor()
#  --------------------------------------------------------
#  The first version of this hooked the RX1 lock transition directly
#  inside picotuner_monitor(), which is wrong in both of the modes that
#  matter:
#
#    * Diversity - A and B receive the SAME station, and either one
#      alone can carry the picture. Arming on A dropping would put a
#      card up while B was still locked and the picture still playing.
#      "Unlocked" here has to mean BOTH tuners unlocked, exactly as the
#      OSD's own lock indicator already treats it.
#
#    * Tri-Watch - RX1 dropping is irrelevant if the arbitrator is
#      currently displaying RX2 or a stream, and a station stopping on
#      RX2 wouldn't have armed anything at all, because that monitor
#      only parses RX1.
#
#  So the question is not "did a tuner unlock" but "did the thing we
#  were actually SHOWING stop", which is a composite of mode, diversity
#  state and the arbitrator's current choice. That is computed in one
#  place below and evaluated on a slow poll - the same shape as the
#  arbitrator's own loop.

_pathfinder_cfg = config.get('pathfinder', {}) or {}
pathfinder_tracker = lynx_map.PathfinderTracker(
    delay_secs=_pathfinder_cfg.get('delay_secs', 2),
    duration_secs=_pathfinder_cfg.get('duration_secs', 30),
    max_distance_km=_pathfinder_cfg.get('max_distance_km', 1200),
    enabled=_pathfinder_cfg.get('enabled', True))

_pathfinder_prev = {"receiving": False, "callsign": "", "rcv": 1, "telemetry": {}}


def pathfinder_source_changed(why=""):
    """Tell Pathfinder that Lynx has stopped listening to whatever it
    was listening to.

    Called whenever LYNX changes source - a tune, a preset, a stream -
    as opposed to the station going off air. pathfinder_watcher() cannot
    tell those apart on its own: both are simply a lock that is no
    longer there, so without this an operator switching channel armed an
    end-of-contact card for a contact that never ended. Confirmed live:
    switch away from a locked signal and back, and the card appeared in
    the gap before the new source produced a picture.

    Resetting 'receiving' rather than setting a flag for the watcher to
    consume is deliberate. The unlock is only noticed a poll or two
    later, so a flag would have to survive an unknown delay. With prev
    already reset there is no transition left for the watcher to see, so
    no card is ever armed - nothing to suppress, hold or expire.

    Telemetry is dropped with it: it belongs to the contact just left,
    and keeping it would put the old station's MER and frequency on a
    later card.
    """
    try:
        _pathfinder_prev["receiving"] = False
        _pathfinder_prev["callsign"] = ""
        _pathfinder_prev["telemetry"] = {}
        # Existing method for "cancel any card pending or showing" -
        # covers a card already armed by an unlock the watcher noticed
        # before this ran.
        pathfinder_tracker.station_locked()
        if why:
            print(f"[map] source changed ({why}) - not an end of contact")
    except Exception as e:
        print(f"[map] could not reset on source change: {e}")

# ---------------------------------------------------------------------
#  Auto-Squeak - Lindos sequence measurement
# ---------------------------------------------------------------------
# Listens continuously for a Lindos test sequence and measures the
# audio path.
#
# OFF by default. It was on, on the reasoning that it costs only one
# more reader on a monitor already being read for the PPM and does
# nothing until a sequence arrives. That reasoning was wrong in a way
# that only showed up on real hardware: a capture client influences how
# PipeWire schedules the WHOLE audio graph, so an idle capture is not
# free at all. Two receivers stuttered for days - audio breaking up,
# video stalling - with provably perfect RF, and both were cured by
# turning this off. The capture is now asked to be served in large lazy
# chunks (see lynx_squeak.py), which should remove the cost, but a
# feature most owners will never use should not be running on their
# receiver by default while that is still a "should".
_squeak_cfg = config.get('squeak', {}) or {}
squeak_tracker = (lynx_squeak.SqueakTracker(
    hold_secs=_squeak_cfg.get('hold_secs', 45),
    enabled=_squeak_cfg.get('enabled', False))
    if SQUEAK_AVAILABLE else None)
squeak_listener = None

# Longest Pathfinder will wait for an Auto-Squeak card to clear.
SQUEAK_DEFER_MAX_S = 120.0


def _squeak_monitor_target():
    """Which monitor Auto-Squeak should listen on.

    Follows mpv's output device, exactly as the PPM meter does, and for
    the same reason it had to: the meter originally watched the default
    sink, so with mpv sent to HDMI while a USB dongle was the system
    default it sat reading silence with no indication why. Auto-Squeak
    would fail the same way and look like a broken detector rather than
    a misdirected one.

    On PipeWire this is exact rather than inferred: mpv's device name
    is "pipewire/<node>", so the monitor is "<node>.monitor". Falling
    back to the default sink's monitor otherwise, which is right for a
    single-output receiver and no worse than guessing on any other.
    """
    fallback = '@DEFAULT_SINK@.monitor'
    try:
        dev = str(config.get('display', {}).get('audio_device', 'hdmi')).strip()
        if not dev or dev.lower() == 'auto':
            return fallback
        resolved = _cached_audio_device_resolved() or dev
        if resolved.startswith('pipewire/'):
            return resolved.split('/', 1)[1] + '.monitor'
        m = re.search(r'CARD=([A-Za-z0-9_\-]+)', resolved)
        if m:
            for mon in list_audio_monitors():
                if m.group(1).lower() in mon['name'].lower():
                    return mon['name']
        return fallback
    except Exception as e:
        print(f"[squeak] could not resolve the audio monitor ({e}) - "
              f"using the default sink")
        return fallback


def list_audio_monitors():
    """Monitor sources available for Auto-Squeak to listen on.

    Uses pw-cli rather than pactl: pactl belongs to the PulseAudio
    utilities package, which is not installed on a stock Raspberry Pi
    OS running PipeWire, whereas pw-cli comes with PipeWire itself.
    Confirmed the hard way on a receiver where pactl simply did not
    exist."""
    out = [{'name': '', 'description': 'Automatic (default output)'}]
    try:
        r = subprocess.run(['pw-cli', 'list-objects', 'Node'],
                           capture_output=True, text=True, timeout=5)
        name = None
        for line in r.stdout.splitlines():
            line = line.strip()
            if line.startswith('node.name'):
                name = line.split('=', 1)[1].strip().strip('"')
            elif line.startswith('media.class') and name:
                cls = line.split('=', 1)[1].strip().strip('"')
                if cls == 'Audio/Sink':
                    out.append({'name': name + '.monitor',
                                'description': name + ' (monitor)'})
                name = None
    except Exception as e:
        print(f"[squeak] could not list audio monitors: {e}")
    return out


def _squeak_status():
    if squeak_tracker is None:
        return None
    """The card, trimmed for JSON. The response curves are numpy arrays
    of a couple of hundred points each and are not JSON-serialisable,
    so they are converted to plain lists here rather than anywhere that
    would have to know about numpy."""
    c = squeak_tracker.get_card()
    if not c:
        return None
    out = {}
    for k, v in c.items():
        if k in ('resp_l', 'resp_r'):
            out[k] = [list(map(float, v[0])), list(map(float, v[1]))]
        elif k == 'segments':
            continue
        elif isinstance(v, (int, float, str, bool)) or v is None:
            out[k] = v
    return out


def _squeak_result(res):
    """Called by the listener when a pass completes."""
    res['measured_at'] = time.time()
    res['seq_name'] = _squeak_cfg.get('label', 'off-air')
    if squeak_tracker is not None:
        squeak_tracker.on_result(res)


def _start_squeak():
    """Started unconditionally like the other background threads, but
    returns immediately unless enabled - the audio source is only
    opened when the feature is actually wanted."""
    global squeak_listener
    if not SQUEAK_AVAILABLE or not _squeak_cfg.get('enabled', False):
        return
    # Blank means "follow whatever mpv is playing to" - see
    # _squeak_monitor_target. An explicit name overrides it.
    src = (_squeak_cfg.get('source') or '').strip() or _squeak_monitor_target()
    print(f"[squeak] listening on {src}")
    squeak_listener = lynx_squeak.SqueakListener(src, on_result=_squeak_result)
    squeak_tracker.listener = squeak_listener
    squeak_listener.start()




def _pathfinder_site_for(st):
    """Where the signal was actually received, as {locator, name}.

    A Remote Rx carries its own locator and name, learned from its SITE
    heartbeat rather than configured at this end, so the presence of a
    locator in the source state is what identifies one. Everything else
    - both local tuners, DVB-T2, a tri-watch RF source - is here, so it
    takes the configured site.

    This is the whole point of the change: Pathfinder used to plot from
    home whatever heard the signal, which on a Remote Rx contact drew a
    path the signal never travelled and a distance that was simply
    wrong.
    """
    loc = str((st or {}).get('locator') or '')
    if loc:
        return {'locator': loc, 'name': str((st or {}).get('name') or '')}
    site = config.get('site', {}) or {}
    return {'locator': str(site.get('locator') or ''),
            'name': str(site.get('location') or '')}


def _pathfinder_current_source():
    """Which tuner, if any, is currently supplying the displayed picture.

    Returns (receiving, rcv) where rcv is 1 or 2. receiving is False
    whenever nothing RF is on screen - including when Tri-Watch is
    showing a stream, which has no callsign or locator and therefore no
    card to draw.
    """
    tw = config.get('tri_watch', {}) or {}
    if tw.get('enabled') and tri_watch_arbitrator is not None:
        idx = tri_watch_arbitrator.displayed_idx
        if idx is None:
            return (False, 1, picotuner_state)
        try:
            src = tri_watch_sources_cfg[idx]
        except (IndexError, TypeError):
            return (False, 1, picotuner_state)
        if src.get('type') != 'rf':
            return (False, 1, picotuner_state)   # a stream - no card
        rcv = src.get('rcv', 1)
        st = picotuner_state_b if rcv == 2 else picotuner_state
        return (bool(st.get('locked')), rcv, st)

    # DVB-T2. Checked before the Picotuner branches because when this
    # is what is on screen, the Picotuner's own lock state is not
    # merely irrelevant - on a receiver without one it is permanently
    # false, which is why Pathfinder never drew a card for a DVB-T2
    # contact while the OSD showed it perfectly.
    if current_mode == "dvbt":
        return (_pathfinder_dvbt_state(), None, _pathfinder_dvbt_state.last)

    # A Slave: a receiver at another site, whose telemetry already
    # arrives in the same field names a local tuner uses, so nothing
    # here has to translate anything.
    # Rx 2 chosen with its Watch button. Checked before the Remote
    # branch below, which would read 2 as a Remote index of -9, find
    # nothing, and fall through to describe Rx 1's station instead.
    if displayed_receiver_id == 2:
        return (bool(picotuner_state_b.get('locked')), 2, picotuner_state_b)
    if displayed_receiver_id is not None:
        try:
            _idx = displayed_receiver_id - REMOTE_RECEIVER_ID_BASE
            if 0 <= _idx < len(remote_states):
                _rst = remote_states[_idx]
                return (bool(_rst.get('locked')), None, _rst)
        except (TypeError, ValueError):
            pass

    # The RUNTIME flag, not config['diversity']['enabled']. Turning
    # diversity on by tuning sets the global and does not write the
    # config, so reading the file reports False - this branch was
    # skipped entirely and the fall-through below looked only at tuner
    # A. Pathfinder therefore drew nothing for a contact carried by Rx2
    # alone, while mpv and the OSD showed it perfectly. The same
    # mistake, in the same session, as the one that stopped QRZ logging
    # an Rx2-only diversity contact.
    if diversity_enabled:
        # Either tuner alone can carry the picture, so the contact is
        # only over once both have dropped.
        a = bool(picotuner_state.get('locked'))
        b = bool(picotuner_state_b.get('locked'))
        if a:
            return (True, 1, picotuner_state)
        if b:
            return (True, 2, picotuner_state_b)
        return (False, 1, picotuner_state)

    return (bool(picotuner_state.get('locked')), 1, picotuner_state)


def pathfinder_watcher():
    """Background thread - watches for the displayed station stopping,
    and arms the end-of-contact card when it does.

    Polls every second: fast enough that the configured delay is
    accurate to within a second, slow enough to be free. Deliberately
    tolerant of anything going wrong, since nothing here is worth taking
    the receiver down for.
    """
    while True:
        time.sleep(1)
        try:
            if not pathfinder_tracker.enabled:
                continue
            # The state comes back with the answer now: with four kinds
            # of source and only two of them Picotuner receivers, "which
            # state does rcv mean" stopped being a question this loop
            # could answer.
            receiving, rcv, st = _pathfinder_current_source()
            prev = _pathfinder_prev

            if receiving:
                cs = st.get('callsign', '')
                if cs:
                    prev['callsign'] = cs
                    prev['rcv'] = rcv
                    # Refreshed on every poll alongside rcv, so it is
                    # the site of whichever source was carrying the
                    # picture when the contact ended. The card is
                    # armed after the lock has gone, by which time
                    # asking again would find nothing to ask.
                    prev['site'] = _pathfinder_site_for(st)
                if not prev['receiving']:
                    # Something is on air again - cancel any card that
                    # is pending or currently showing, and drop the
                    # previous contact's telemetry. Done BEFORE caching
                    # below, so this poll's own readings survive.
                    pathfinder_tracker.station_locked()
                    prev['telemetry'] = {}
                prev['receiving'] = True
                # Cache quality telemetry WHILE the signal is live.
                # picotuner_quality_monitor() rebuilds these fields from
                # each broadcast with fields.get('$12', '') /
                # fields.get('$18', '') - so the moment the signal drops
                # and the Picotuner stops sending those fields, mer and
                # modcod are overwritten with empty strings, typically
                # within ~500ms. Reading them at unlock is therefore a
                # race that is essentially always lost: confirmed live,
                # with a diagnostic print showing mer='10.8' one line
                # before the snapshot that captured ''. symbol_rate and
                # frequency survive that transition (they're not blanked
                # the same way), which is exactly why those two kept
                # appearing on the card while MER/MODCOD did not.
                # Only overwrite with non-empty values, so a single
                # broadcast missing a field can't wipe a good reading.
                for k in ('modcod', 'symbol_rate', 'frequency'):
                    v = st.get(k, '')
                    if v:
                        prev['telemetry'][k] = v
                # MER is kept at its BEST value for the contact, not its
                # most recent. Caching the latest reading on every poll
                # sounds right but isn't: the final poll before unlock
                # catches the signal already collapsing as the operator
                # unkeys, so the card reported a far worse figure than
                # the contact actually achieved (25.0 dB live on the
                # tuner, 3.7 dB on the card, dropping further on repeat
                # transmissions). The best reading is the honest
                # summary of how the path actually performed, and it's
                # what an operator means by "what was my MER".
                # Margin is captured alongside whichever poll produced
                # that best MER, so the two always come from the same
                # instant rather than being mixed from different ones.
                mer_now = st.get('mer', '')
                if mer_now:
                    try:
                        if float(mer_now) > float(prev['telemetry'].get('mer') or '-inf'):
                            prev['telemetry']['mer'] = mer_now
                            margin_now = st.get('margin', '')
                            if margin_now:
                                prev['telemetry']['margin'] = margin_now
                    except ValueError:
                        pass
                continue

            if prev['receiving']:
                prev['receiving'] = False
                if prev['callsign']:
                    _pathfinder_arm(prev['callsign'], prev['rcv'],
                                     dict(prev['telemetry']),
                                     site=prev.get('site'))
        except Exception as e:
            print(f"[map] watcher: {e}")


def _pathfinder_lnb_lo_khz(rcv):  # noqa: F811  - retained, see converter_state
    """The LNB local oscillator currently in front of a receiver, in kHz.

    Needed because the frequency the Picotuner reports is the IF, not
    the downlink - the tuner has no idea an LNB sits in front of it.
    With a 9750 LNB a QO-100 contact reports as roughly 743 MHz, and
    with a 9000 LNB as roughly 1493 MHz; neither is the frequency being
    received, and testing either against the 3cm bandplan would simply
    return False for a contact that plainly did come via the satellite.
    Adding the LO back reconstructs the real downlink, which is the
    only number worth testing.

    Mirrors _picotuner_expected_tuning()'s own source-of-truth rules
    deliberately: tri_watch's per-source config when it is driving,
    otherwise the saved tuning state."""
    try:
        if _tri_watch_present():
            for src in globals().get('tri_watch_sources_cfg', []):
                if src.get('enabled') and src.get('type') == 'rf' \
                        and src.get('rcv') == rcv:
                    return int(src.get('lnb_lo_khz', 0) or 0)
            return 0
        state = load_last_state() or {}
        return int(state.get('lnb_lo_khz', 0) or 0)
    except Exception as e:
        print(f"[map] could not determine LNB LO: {e}")
        return 0


def _pathfinder_via_qo100(rcv, telemetry):
    """Did this contact come via QO-100?

    Config switch first: pathfinder.qo100_test forces the globe view on
    for any contact, so the card can be developed and demonstrated at a
    site with no 3cm satellite installation at all. Deliberately not
    exposed on the Config page - it makes every card wrong, and is only
    ever wanted by someone editing the file by hand.

    Otherwise the downlink is reconstructed from the reported IF plus
    the LNB LO and tested against the bandplan's satellite-only
    segment. See lynx_map.is_qo100()."""
    try:
        if config.get('pathfinder', {}).get('qo100_test', False):
            print("[map] pathfinder.qo100_test is set - forcing QO-100 globe view")
            return True
        raw = str(telemetry.get('frequency', '') or '').strip()
        if not raw:
            return False
        if_khz = float(raw) * 1000.0     # Picotuner reports MHz
        # Through the same single derivation as everything else. This
        # used to add the LO itself, which was right for a down-converter
        # and wrong for anything else - harmless in practice, since no
        # up-converter contact is ever a 3cm satellite one, but a fifth
        # copy of a rule that only needs to exist once.
        on_air_mhz = on_air_from_if(rcv, if_khz / 1000.0)
        return lynx_map.is_qo100(if_khz if on_air_mhz is None
                                 else on_air_mhz * 1000.0)
    except Exception as e:
        print(f"[map] QO-100 check failed, assuming terrestrial: {e}")
        return False


def _pathfinder_dvbt_state():
    """Is the DVB-T2 tuner locked, and what is it hearing?

    Returns a bool, and leaves the state dict on .last for the caller -
    an unusual shape, but it keeps _pathfinder_current_source()'s two
    lines readable and avoids building the dict twice.

    The dict uses the same field names the watcher caches for a local
    tuner, so the watcher needs no branch of its own. Fields this tuner
    genuinely does not report are left EMPTY rather than filled with an
    approximation: there is no symbol rate, and SNQ is not MER however
    similar it looks on a meter.
    """
    _dev = hdhr_default_device_id()
    _st = None
    if _dev:
        for _d in hdhr_devices():
            if _d["device_id"] == _dev:
                _st = _d
                break
    if not _st:
        _pathfinder_dvbt_state.last = {}
        return False

    _lm = _st.get("lock_mode") or ""
    _std = "DVB-T2" if _lm.endswith("dvbt2") else ("DVB-T" if "dvbt" in _lm else "")
    _bw = _lm[1:2]
    _freq = _st.get("frequency_hz")

    _pathfinder_dvbt_state.last = {
        "locked": bool(_st.get("locked")),
        "callsign": _st.get("callsign", ""),
        # Standard and channel width together, which is what an
        # operator would say out loud and what Portsdown writes in a
        # log entry. The card's symbol-rate row appends kS/s, so the
        # bandwidth cannot go there instead.
        "modcod": (f"{_std} {_bw} MHz" if _std and _bw else _std),
        "symbol_rate": "",
        "frequency": (f"{_freq / 1e6:.3f}" if _freq else ""),
        "mer": "",
        "margin": "",
    }
    return bool(_st.get("locked"))


_pathfinder_dvbt_state.last = {}


def _pathfinder_on_air_frequency(rcv, reported_mhz):
    """The card's frequency: the on-air one, not the IF.

    Reads on_air_from_if() rather than working anything out. An earlier
    version of this function had its own converter lookup and its own
    call into the display maths - a fourth copy of the very thing that
    made the card wrong in the first place.

    Takes the IF as an argument because the card is built from telemetry
    captured while the signal was still live, not from whatever the
    board reports by the time the QRZ lookup returns.

    Returns the reported value unchanged when there is no converter: a
    card showing the IF is a far smaller problem than a card with no
    frequency on it.
    """
    raw = str(reported_mhz or '').strip()
    if not raw:
        return reported_mhz
    # rcv None means the source is not a local Picotuner receiver - a
    # Slave, or the DVB-T2 tuner. Neither goes through a converter at
    # this end: a Slave's is its own business and reported as such,
    # and the DVB-T2 tuner is fed from an aerial. Applying Rx1's LNB LO
    # to either would be wrong by construction, even where the LO is
    # currently zero and the answer happens to come out right.
    if rcv is None:
        return reported_mhz
    on_air = on_air_from_if(rcv, raw)
    return reported_mhz if on_air is None else f"{on_air:.3f}"


def _pathfinder_arm(callsign, rcv, telemetry, site=None):
    """Looks the station up and arms the card if it has a usable
    locator. The QRZ lookup runs on its own thread - never inline, for
    the same reason tri_watch's name lookup doesn't: a slow or
    unreachable QRZ must not stall anything.

    telemetry (mer/modcod/symbol_rate/frequency) is passed in by
    pathfinder_watcher(), which caches it continuously while the
    signal is still LIVE. It is deliberately NOT read from
    picotuner_state here, and this is the whole fix for a
    long-standing bug where the card showed no MER or MODCOD:
    picotuner_quality_monitor() rebuilds those fields from every
    broadcast via fields.get('$12', '') / fields.get('$18', ''), so
    the instant a signal drops and the Picotuner stops sending them,
    both are overwritten with empty strings - typically within about
    500ms, and always before this function gets to run. Confirmed
    live: a diagnostic print here read mer='10.8' and modcod='QPSK
    8/9', and the snapshot taken on the very next line captured ''
    for both. symbol_rate and frequency aren't blanked on that
    transition, which is exactly why they kept appearing on the card
    while MER and MODCOD didn't - the one clue that separated a lost
    race from a rendering problem.

    Two earlier attempts at this misdiagnosed it as a startup race and
    added a bounded wait for MER to *arrive*; both were wrong, because
    the data was already there and about to be destroyed rather than
    still on its way. Waiting made it strictly worse.
    """
    snapshot = {
        'mer': telemetry.get('mer', ''),
        'modcod': telemetry.get('modcod', ''),
        'symbol_rate': telemetry.get('symbol_rate', ''),
        'frequency': _pathfinder_on_air_frequency(
            rcv, telemetry.get('frequency', '')),
    }

    def _lookup():
        try:
            qrz_cfg = config.get('notifications', {}).get('qrz', {})
            name, grid = lynx_notifications.qrz_callsign_details(
                qrz_cfg.get('lookup_username', ''),
                qrz_cfg.get('lookup_password', ''),
                callsign)
            if not grid:
                print(f"[map] {callsign}: no locator on QRZ - no card")
                return
            # From the RECEIVING site, not home. A remote 200km away
            # would otherwise be measured against the wrong end, and a
            # contact well inside max_distance_km of the Remote Rx
            # could be thrown out for being too far from the study.
            home = (site or {}).get('locator') \
                or config.get('site', {}).get('locator', '')
            pos_h = lynx_map.locator_to_latlon(home)
            pos_s = lynx_map.locator_to_latlon(grid)
            via_qo100 = _pathfinder_via_qo100(rcv, telemetry)
            # max_distance_km exists to catch a stale or default QRZ
            # locator on a terrestrial contact, where a few thousand km
            # really does mean the data is wrong rather than the contact
            # extraordinary. Via QO-100 that reasoning inverts: the
            # satellite's footprint is most of a hemisphere, so a South
            # African or Brazilian station is entirely ordinary and
            # rejecting it is the bug. The sanity check the globe view
            # relies on instead is the bandplan test that got us here -
            # a contact in the satellite-only part of 3cm genuinely did
            # come via the bird, whatever the distance.
            if pos_h and pos_s and not via_qo100:
                d = lynx_map.haversine_km(*pos_h, *pos_s)
                if d > pathfinder_tracker.max_distance_km:
                    # Almost always a stale or default QRZ locator rather
                    # than a genuinely extraordinary contact. Better to
                    # show nothing than to publish a confidently wrong
                    # map on a live stream.
                    print(f"[map] {callsign}: {d:.0f}km exceeds max_distance_km "
                          f"- treating locator {grid} as unreliable, no card")
                    return
            # Queue behind Auto-Squeak rather than fighting it. A test
            # transmission ends like any other, so Pathfinder arms as
            # normal - but the squeak measurement is still running and
            # its card is the one wanted first. Waiting here rather
            # than suppressing means Pathfinder still gets its full
            # display window afterwards instead of being lost.
            #
            # This runs on the QRZ lookup thread, so blocking is free.
            # Bounded, because a card several minutes after the contact
            # would be worse than none: if Auto-Squeak somehow never
            # finishes, Pathfinder goes ahead anyway.
            waited = 0.0
            while squeak_tracker is not None and squeak_tracker.busy() \
                    and waited < SQUEAK_DEFER_MAX_S:
                if waited == 0.0:
                    print(f"[map] {callsign}: holding card while Auto-Squeak finishes")
                time.sleep(0.5)
                waited += 0.5
            if waited:
                print(f"[map] {callsign}: resuming after {waited:.0f}s")

            pathfinder_tracker.station_unlocked(
                callsign, grid, name=name, via_qo100=via_qo100,
                heard_by=[site] if site and site.get('locator') else None,
                **snapshot)
        except Exception as e:
            print(f"[map] lookup for {callsign} failed: {e}")

    threading.Thread(target=_lookup, daemon=True).start()


# ---------------------------------------------------------------------
#  Picotuner tuning watchdog
# ---------------------------------------------------------------------
#  The Picotuner is powered separately from the Pi, so it can restart on
#  its own - a PoE renegotiation, a supply blip, a knocked plug, static.
#  Its WinterHill firmware keeps NEITHER tuning nor LNB supply across a
#  power cycle: it comes back with nothing tuned at all.
#
#  Lynx would previously never notice. Broadcasts resume, the Web UI
#  shows a healthy tuner, and the receiver sits deaf indefinitely -
#  because the only things that ever tune are Lynx's own startup and an
#  explicit API call. At an unattended repeater that is silent, total,
#  and indistinguishable from a quiet band.
#
#  WHY THIS WATCHES STATE, NOT TIMING
#  ----------------------------------
#  The obvious approach is to spot the broadcasts stopping and restarting.
#  It is also the wrong one. A Pico reboots in a couple of seconds and
#  most of the outage is the W5100S bringing its Ethernet link back, so
#  the gap to catch is short and unpredictable - too short and a reboot
#  is missed entirely; too eager and network jitter triggers spurious
#  re-tunes. Worse, it only catches that one cause. Anything else that
#  leaves the tuner untuned - a command lost in flight, static, a
#  firmware hiccup - looks completely normal to a timing check.
#
#  So this compares what the Picotuner REPORTS it is tuned to against
#  what Lynx believes it should be, and fixes any disagreement. That is
#  safe to do continuously because a tuned receiver keeps reporting its
#  frequency even with no signal on it at all - confirmed directly:
#  "437.000B lost" and "1249.000T search" are both a correctly tuned
#  receiver saying it can't hear anything. Only a receiver that has
#  genuinely lost its tuning reports nothing. A quiet band is therefore
#  left completely alone, which is the trap a naive level-triggered
#  check would fall into.

PICOTUNER_CHECK_SECS = 2.0          # how often to compare
PICOTUNER_MISMATCH_SECS = 20.0      # sustained disagreement before acting
PICOTUNER_RETUNE_SETTLE_SECS = 8.0  # let its firmware finish booting first
PICOTUNER_RETUNE_COOLDOWN_SECS = 90.0   # don't hammer a tuner that won't take

PICOTUNER_TAKEOVER_ASK_SECS = 30.0  # how often to ask a taker if it has finished
_my_ips_cache = (0.0, set())
_takeover_seen = {}                 # rcv -> (ip, last asked, answer)


def _my_ips():
    """This Pi's own addresses, refreshed once a minute."""
    global _my_ips_cache
    when, ips = _my_ips_cache
    if time.time() - when > 60:
        try:
            out = subprocess.run(["hostname", "-I"], capture_output=True,
                                 text=True, timeout=5).stdout
            ips = set(out.split())
        except Exception:
            pass
        _my_ips_cache = (time.time(), ips)
    return ips


def _ask_lynx_presence(ip, rcv):
    """The question Lynx Apple TV and iPhone answer on UDP 9950:
    "LYNX? n" -> "LYNX WATCHING n" or "LYNX IDLE". None when nothing
    answers (not a Lynx, asleep, or a phone with Lynx in the background)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(1.2)
        q = f"LYNX? {rcv}".encode()
        sock.sendto(q, (ip, 9950))
        sock.sendto(q, (ip, 9950))
        while True:
            data, addr = sock.recvfrom(256)
            if addr[0] == ip:
                return data.decode(errors="replace").strip()
    except Exception:
        return None
    finally:
        sock.close()


PICOTUNER_PROTECT_RECLAIM_SECS = 15.0  # protected: at most one take-back per 15 s


def _picotuner_mode():
    """"share" (the default) or "protect", from the Config page."""
    m = str((config.get('picotuner', {}) or {}).get('receivers', 'share')).lower()
    return 'protect' if m == 'protect' else 'share'


def _picotuner_target_other(rcv):
    """The address receiver rcv is sending to, when that is another
    device; None when it is sending to this Pi, to nowhere, or unknown."""
    st = picotuner_state_b if rcv == 2 else picotuner_state
    ip = str(st.get("ts_target", "") or "").split(":")[0]
    if not ip or ip == "0.0.0.0" or ip in _my_ips():
        return None
    return ip


def _picotuner_taken_over(rcv):
    """The address of the device that has taken over receiver rcv (1 or
    2), or None when it is still ours (or nobody's).

    The Picotuner sends a receiver's $-status only to whoever tuned it, so
    a receiver someone else has tuned looks, from here, exactly like one
    that has lost its tuning: no symbol rate. Without this check the
    watchdogs "restored" it within 30 s, snatching it back from an
    iPhone watching over a VPN (3 Nov 2026)."""
    st = picotuner_state_b if rcv == 2 else picotuner_state
    target = str(st.get("ts_target", "") or "")
    ip = target.split(":")[0]
    if not ip or ip == "0.0.0.0" or ip in _my_ips():
        _takeover_seen.pop(rcv, None)
        return None
    if _picotuner_mode() == 'protect':
        return None          # protected: the tuning watchdog takes it straight back
    now = time.time()
    seen = _takeover_seen.get(rcv)
    if seen is None or seen[0] != ip or now - seen[1] >= PICOTUNER_TAKEOVER_ASK_SECS:
        answer = _ask_lynx_presence(ip, rcv)
        if seen is None or seen[0] != ip:
            print(f"[picotuner] Rx{rcv} taken over by {ip} - leaving it alone "
                  f"(presence answer: {answer or 'none'})")
        elif answer != seen[2]:
            print(f"[picotuner] Rx{rcv} at {ip}: presence answer now {answer or 'none'}")
        seen = (ip, now, answer)
        _takeover_seen[rcv] = seen
    if seen[2] and seen[2].startswith("LYNX") and seen[2] != f"LYNX WATCHING {rcv}":
        return None          # a Lynx that has finished with it: ours again
    return ip


def _tri_watch_present():
    """True only on builds that actually have tri_watch.

    The main branch doesn't yet, so this code must not assume the name
    exists - a bare reference would raise NameError inside the watchdog
    thread, and since that loop catches exceptions it would log the same
    error every couple of seconds and silently protect nothing at all.

    Deliberately a runtime lookup rather than two different versions of
    this file: keeping main and beta identical here means no divergence
    to merge, and no conflict to resolve wrongly the day tri_watch does
    land on main.
    """
    return bool(globals().get('tri_watch_enabled'))


def _displayed_remote_state():
    """The state of the Remote Rx on screen, or None.

    For the notifications manager. Only in RF mode and only for an
    enabled Remote Rx, so a stream or a local tuner on screen gives
    None and the manager behaves exactly as it always did.
    """
    try:
        rid = displayed_receiver_id
        if current_mode != "rf" or rid is None or rid < REMOTE_RECEIVER_ID_BASE:
            return None
        i = rid - REMOTE_RECEIVER_ID_BASE
        if 0 <= i < len(remote_states) and remote_states[i]["enabled"]:
            return remote_states[i]
    except Exception:
        pass
    return None


def _stream_is_being_shown():
    """True when a web stream is what's currently on screen.

    Supplied to the notifications manager so Companion's source-switching
    webhook and the GPIO Tx pin can follow "is there a picture to
    transmit" rather than "is RF locked" - which are different questions
    in three of the four modes. A repeater relaying a stream needs its
    transmitter keyed and its vision mixer switched exactly as it would
    for an RF signal.

    Under tri_watch, follows whichever source the arbitrator is actually
    displaying, so a background stream that isn't on screen doesn't key
    anything. Outside it, plain stream mode is the whole answer.
    """
    try:
        tw = config.get('tri_watch', {}) or {}
        if tw.get('enabled') and tri_watch_arbitrator is not None:
            idx = tri_watch_arbitrator.displayed_idx
            if idx is None:
                return False
            try:
                src = tri_watch_sources_cfg[idx]
            except (IndexError, TypeError):
                return False
            return src.get('type') in ('stream', 'remote')
        return current_mode == 'stream'
    except Exception as e:
        print(f"[notifications] stream-active check failed: {e}")
        return False


def _picotuner_expected_tuning():
    """What each receiver SHOULD be tuned to.

    Returns {rcv: (freq_khz, symbol_rate)}. Empty when Lynx has no
    opinion - idle, a web stream, or nothing ever tuned - in which case
    there is nothing to check and the watchdog stays quiet.
    """
    out = {}
    try:
        if _tri_watch_present():
            for src in globals().get('tri_watch_sources_cfg', []):
                if not src.get('enabled') or src.get('type') != 'rf':
                    continue
                rcv = src.get('rcv')
                if rcv in (1, 2):
                    out[rcv] = (calc_tuner_freq(src['freq'],
                                                src.get('lnb_lo_khz', 0)),
                                src.get('sr'))
            return out

        if current_mode != "rf":
            return out

        state = load_last_state()
        if not state or state.get("mode") != "rf":
            return out
        f = calc_tuner_freq(state["freq"], state.get("lnb_lo_khz", 0))
        sr = state.get("sr")
        out[1] = (f, sr)
        # Diversity drives both receivers to the same frequency
        if str(state.get("plug", "")).lower() == "diversity" or diversity_enabled:
            out[2] = (f, sr)
    except Exception as e:
        print(f"[picotuner] could not work out expected tuning: {e}")
    return out


def _picotuner_expected_lnb():
    """The LNB supply each plug SHOULD have, from the CONFIG.

    Deliberately not from current_lnb_psu_a/b: those track what the
    Picotuner is REPORTING, since the broadcast carries "LNB supply X/Y"
    and Lynx updates them from it so the UI buttons show the truth.

    That reporting is exactly why the first version of this restore was
    useless. When the Picotuner power-cycles it comes back with the
    supply off and says so, Lynx dutifully updates its globals to "off",
    and a restore built on those globals then faithfully re-applies...
    off. The configured value is the only thing that still knows what
    the supply is meant to be.
    """
    cfg = config.get('lnb_psu', {}) or {}
    return {
        'a': (str(cfg.get('plug_a', 'off')).lower(), bool(cfg.get('plug_a_tone', False))),
        'b': (str(cfg.get('plug_b', 'off')).lower(), bool(cfg.get('plug_b_tone', False))),
    }


def _picotuner_reported_khz(st):
    """The frequency a receiver says it is tuned to, in kHz, or None if
    it isn't reporting one at all - which is what an untuned receiver
    looks like."""
    raw = str(st.get("frequency", "") or "").strip()
    if not raw:
        return None
    try:
        mhz = float(raw)
    except ValueError:
        return None
    if mhz <= 0:
        return None          # a freshly booted, untuned receiver
    return mhz * 1000.0


def _picotuner_reported_sr(st):
    """The symbol rate a receiver reports, or None if it isn't reporting
    one - which, like a missing frequency, is what an untuned receiver
    looks like."""
    raw = str(st.get("symbol_rate", "") or "").strip()
    if not raw:
        return None
    try:
        sr = float(raw)
    except ValueError:
        return None
    return sr if sr > 0 else None


def lynx_presence_responder():
    """Answers the question Lynx Apple TV and iPhone ask before taking a
    Picotuner receiver: "LYNX? n" on UDP 9950, answered from the same
    socket straight back to the asker. "LYNX WATCHING n" while this Lynx is
    using receiver n (tuned for it, and its stream still comes here),
    otherwise "LYNX IDLE". The exact text existing app builds compare
    against, so a receiver in use here is reported as in use."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", 9950))
    except OSError as e:
        print(f"[presence] could not listen on UDP 9950: {e}")
        return
    print("[presence] answering Lynx devices on UDP 9950")
    while True:
        try:
            data, addr = sock.recvfrom(256)
            text = data.decode(errors="replace").strip()
            if not text.startswith("LYNX?"):
                continue
            try:
                n = int(text.split()[1])
            except (IndexError, ValueError):
                continue
            answer = "LYNX IDLE"
            if n in _picotuner_expected_tuning() and not _picotuner_target_other(n):
                answer = f"LYNX WATCHING {n}"
            sock.sendto(answer.encode(), addr)
            print(f"[presence] {addr[0]} asked about Rx{n}: {answer}")
        except Exception as e:
            print(f"[presence] {e}")
            time.sleep(1)


def picotuner_tuning_watchdog():
    """Puts the Picotuner back where it belongs whenever it has lost its
    tuning, whatever the cause."""
    bad_since = None
    last_fix = 0.0
    while True:
        time.sleep(PICOTUNER_CHECK_SECS)
        try:
            if not picotuner_state.get("online"):
                bad_since = None      # can't judge what we can't hear
                continue

            expected = _picotuner_expected_tuning()
            if not expected:
                bad_since = None
                continue

            # Protected (a repeater): a receiver Lynx is using that another
            # device has tuned is taken back at once, not after the 20 s a
            # lost tuning waits, and with a shorter cooldown than a restore
            # that isn't taking.
            if _picotuner_mode() == 'protect':
                grabbed = [(r, _picotuner_target_other(r)) for r in expected]
                grabbed = [(r, ip) for r, ip in grabbed if ip]
                if grabbed:
                    now = time.time()
                    if now - last_fix >= PICOTUNER_PROTECT_RECLAIM_SECS:
                        for r, ip in grabbed:
                            print(f"[picotuner] Rx{r} taken by {ip} - receivers "
                                  f"are protected (repeater), taking it back")
                        last_fix = now
                        bad_since = None
                        threading.Thread(target=_picotuner_restore_tuning,
                                         daemon=True).start()
                    continue

            wrong = []
            for rcv, (want_khz, want_sr) in expected.items():
                st = picotuner_state_b if rcv == 2 else picotuner_state
                if rcv == 2 and not st.get("online"):
                    continue          # Rx2 not reporting at all - nothing to compare
                if _picotuner_taken_over(rcv):
                    continue          # another device is using it: not a lost tuning
                got_khz = _picotuner_reported_khz(st)
                if got_khz is None:
                    wrong.append(f"Rx{rcv} not tuned "
                                 f"(should be {want_khz/1000:.3f} MHz)")
                    continue
                if abs(got_khz - want_khz) > 1000.0:
                    # 1 MHz of slack. A locked receiver reports the
                    # frequency it actually found, not the one it was
                    # asked for - "437.023" against a commanded 437.000
                    # is a transmitter's own offset, not a fault. Only a
                    # genuinely different channel is worth acting on.
                    wrong.append(f"Rx{rcv} on {got_khz/1000:.3f} MHz "
                                 f"(should be {want_khz/1000:.3f})")
                    continue
                # Symbol rate, checked only once the frequency is right -
                # otherwise a receiver on the wrong channel would report
                # two faults for one cause.
                if want_sr:
                    got_sr = _picotuner_reported_sr(st)
                    if got_sr is None:
                        wrong.append(f"Rx{rcv} reports no symbol rate "
                                     f"(should be {want_sr} kS)")
                    elif abs(got_sr - float(want_sr)) > 2.0:
                        wrong.append(f"Rx{rcv} at {got_sr:.0f} kS "
                                     f"(should be {want_sr})")

            # LNB supply. The configured value is the intent; the global
            # is what the Picotuner is reporting back. They disagree when
            # the tuner has lost its supply setting - which it does on
            # every power cycle, silently, while continuing to look
            # perfectly healthy.
            want_lnb = _picotuner_expected_lnb()
            for plug, (want_v, want_t) in want_lnb.items():
                got_v = current_lnb_psu_a if plug == 'a' else current_lnb_psu_b
                got_t = current_lnb_tone_a if plug == 'a' else current_lnb_tone_b
                # Checked in BOTH directions. An earlier version skipped
                # plugs configured "off" on the reasoning that there was
                # nothing to restore - which was exactly backwards. A
                # Picotuner comes back from a power cycle with its supply
                # ON (18V observed on plug A on real hardware, every
                # time), so a plug that should be off is the case that
                # matters most: unexpected voltage can reach a preamp or
                # an antenna that isn't expecting it. Failing to apply a
                # supply costs a picture; applying one that shouldn't be
                # there can cost hardware.
                if got_v == 'absent':
                    # No voltage generator fitted on this plug - there is
                    # nothing to correct, and retrying forever would just
                    # fill the log.
                    continue
                if got_v != want_v or (want_v != 'off' and got_t != want_t):
                    wrong.append(f"LNB supply {plug.upper()} is "
                                 f"{got_v}{'+tone' if got_t else ''} "
                                 f"(should be {want_v}{'+tone' if want_t else ''})")

            if not wrong:
                bad_since = None
                continue

            now = time.time()
            if bad_since is None:
                bad_since = now
                continue
            if now - bad_since < PICOTUNER_MISMATCH_SECS:
                continue
            if now - last_fix < PICOTUNER_RETUNE_COOLDOWN_SECS:
                continue

            print("[picotuner] state does not match what it should be - "
                  "its firmware keeps neither tuning nor LNB supply across a "
                  "power cycle, so restoring:")
            for why in wrong:
                print(f"[picotuner]     {why}")
            last_fix = now
            bad_since = None
            threading.Thread(target=_picotuner_restore_tuning,
                             daemon=True).start()

        except Exception as e:
            print(f"[picotuner] tuning watchdog: {e}")


def _picotuner_restore_tuning():
    """Re-applies LNB supply then tuning, in the same order and with the
    same settling delays startup uses - so there is one behaviour to
    reason about rather than two."""
    global _tune_lock_handed_off
    try:
        time.sleep(PICOTUNER_RETUNE_SETTLE_SECS)

        if not picotuner_state.get("online"):
            print("[picotuner] went away before restore - will pick it up "
                  "again when it returns")
            return

        # ---- LNB supply first, same as startup ----
        # Commanded from the CONFIG, never from current_lnb_psu_a/b.
        # Those globals are overwritten by the Picotuner's own broadcast,
        # so after a power cycle they already say "off" - and an earlier
        # version of this restore, built on them, therefore re-applied
        # "off" and achieved precisely nothing. The configured value is
        # the only thing that still knows what the supply is meant to be.
        want_lnb = _picotuner_expected_lnb()
        sent_psu = False
        try:
            # "off" is commanded explicitly, not skipped. The Picotuner
            # powers up with its supply ON, so leaving a plug alone
            # because it is configured off would leave 18V sitting on it.
            v_a, t_a = want_lnb['a']
            cmd_a = v_a if v_a == "off" else f"{v_a}{'t' if t_a else ''}"
            if current_lnb_psu_a != v_a or (v_a != "off" and current_lnb_tone_a != t_a):
                picotuner_cmd(f"[to@wh] vgx={cmd_a}")
                print(f"[picotuner] restore: LNB supply A -> {cmd_a}")
                sent_psu = sent_psu or v_a != "off"

            v_b, t_b = want_lnb['b']
            cmd_b = v_b if v_b == "off" else f"{v_b}{'t' if t_b else ''}"
            if current_lnb_psu_b == 'absent':
                pass          # no generator fitted - nothing to command
            elif current_lnb_psu_b != v_b or (v_b != "off" and current_lnb_tone_b != t_b):
                picotuner_rcv2_cmd(f"[to@wh] vgy={cmd_b}", config['picotuner'])
                print(f"[picotuner] restore: LNB supply B -> {cmd_b}")
                sent_psu = sent_psu or v_b != "off"
        except Exception as e:
            print(f"[picotuner] restore: LNB supply failed ({e}) - "
                  "continuing to the tune anyway")

        if sent_psu:
            # Same 5s the startup path uses, for the same confirmed
            # reason: a cold PSU start with the tune sent too soon after
            # took minutes to lock on a genuinely good signal.
            time.sleep(5.0)

        # ---- then the tuning ----
        if _tri_watch_present():
            print("[picotuner] restore: re-tuning tri_watch RF sources")
            # Looked up rather than called directly, for the same reason
            # as _tri_watch_present(): this file is identical on main,
            # which has no tri_watch at all.
            _startup_tune = globals().get('tri_watch_startup_tune')
            if not _startup_tune:
                print("[picotuner] restore: tri_watch enabled but its tune "
                      "function is missing - nothing to re-tune")
                return
            _startup_tune()
            try:
                _arb = globals().get('tri_watch_arbitrator')
                _sync = globals().get('_tri_watch_sync_drainers')
                if _sync:
                    _sync(_arb.displayed_idx if _arb else None)
            except Exception as e:
                print(f"[picotuner] restore: drainer sync failed: {e}")
            return

        state = load_last_state()
        if not state or state.get("mode") != "rf":
            print("[picotuner] restore: no previous RF tuning to restore")
            return

        req = TuneRequest(freq=state["freq"], sr=state["sr"],
                          plug=state.get("plug", "a"),
                          lnb_lo_khz=state.get("lnb_lo_khz", 0))
        print(f"[picotuner] restore: re-tuning to {state['freq']} kHz / "
              f"{state['sr']} kS/s on plug {req.plug}")

        # Acquire tune_lock exactly as tune() does, rather than calling
        # _tune_impl() bare.
        #
        # _tune_impl() is written on the assumption that its caller
        # already holds the lock: it hands ownership to its own
        # _kick_mpv() thread, which releases it unconditionally in a
        # finally. Calling it without the lock therefore has that thread
        # release a lock nobody ever acquired - "RuntimeError: release
        # unlocked lock", confirmed in the field on a receiver whose
        # tuning had stopped responding entirely.
        #
        # The traceback is the mild part. The real damage is that the
        # stray release frees the lock REGARDLESS of who is holding it:
        # if an operator tune held it when the watchdog fired, it is
        # handed away mid-sequence and two tune sequences then run against
        # the Picotuner at once, interleaving their commands. A tuner that
        # ignores the frequency it is given is exactly what that looks
        # like from the outside.
        #
        # (It does NOT strand the lock - tune() resets
        # _tune_lock_handed_off immediately after acquiring, so a stale
        # True from this path is always cleared. Verified rather than
        # assumed; the failure here is theft, not deadlock.)
        #
        # Safe to block here: this runs on its own daemon thread, spawned
        # by the watchdog loop, holding nothing.
        if not tune_lock.acquire(timeout=15):
            print("[picotuner] restore: another tune is already in progress "
                  "- leaving it to finish, will retry on the next check")
            return
        _tune_lock_handed_off = False
        try:
            _tune_impl(req)
        except Exception:
            if not _tune_lock_handed_off:
                tune_lock.release()
            raise
        # On success the lock is deliberately still held - _tune_impl()'s
        # own async thread releases it once the tune is genuinely complete.

    except Exception as e:
        print(f"[picotuner] restore failed: {e}")


def tri_watch_arbitrator_loop():
    """Background thread - periodically builds the current active/
    locked state for every enabled tri_watch source and feeds it to
    the arbitrator's step() to decide what, if anything, needs to
    change. Every 2s: frequent enough that switching feels reasonably
    prompt, infrequent enough not to spam restart_mpv()/picotuner_cmd()
    if something is flapping right at the edge of lock."""
    last_station, last_seen = "", 0.0
    while True:
        time.sleep(2)
        if not tri_watch_enabled:
            continue
        # Deliberately the startup snapshot, NOT config.get('tri_watch',
        # {}).get('sources', []) - see tri_watch_sources_cfg's own
        # module-level comment for why: this list's indices must stay
        # exactly matched to tri_watch_probes, which is also only ever
        # built once at startup.
        sources_cfg = tri_watch_sources_cfg
        active_map = {}
        for idx, src in enumerate(sources_cfg):
            if not src.get('enabled', False):
                continue
            if src.get('type') == 'rf':
                rcv = src.get('rcv', 1)
                state = picotuner_state_b if rcv == 2 else picotuner_state
                active_map[idx] = state['locked']
            elif src.get('type') == 'stream':
                probe = tri_watch_probes.get(idx)
                active_map[idx] = probe.is_active if probe is not None else False
            elif src.get('type') == 'remote':
                active_map[idx] = _nona_remote(src)[1] == 'live'
        try:
            # One station heard by several receivers is one station.
            stations = {i: _nona_station(sources_cfg[i]) for i in active_map}
            shown = tri_watch_arbitrator.displayed_idx
            if shown is not None and stations.get(shown):
                last_station, last_seen = stations[shown], time.monotonic()
            elif time.monotonic() - last_seen > 30:
                last_station = ""       # that over has ended
            order, quiet = lynx_hub_list.plan(active_map, stations, shown, last_station)
            tri_watch_arbitrator.step(active_map, sources_cfg, _build_tri_watch_message, order, quiet)
        except Exception as e:
            print(f"[tri_watch] arbitrator step failed: {e}")

def _reverse_converter(if_mhz, lo_khz, side):
    """The on-air frequency for an IF, given a converter. THE only place
    this arithmetic exists.

    Exactly the inverse of calc_tuner_freq(), which is why no band
    boundaries appear here: the side was already decided by
    converter_side() from the wanted frequency and the LO, in the one
    place that rule lives.

    Rounded to 3 dp because binary floating point cannot represent these
    subtractions exactly - 191.010 - 120.0 is 71.00999999999999, which
    reached QRZ as a logged frequency before this rounding was central.
    """
    lo_mhz = lo_khz / 1000
    if side == "up":
        # Up-converter (transverter): IF = freq + LO, so freq = IF - LO.
        # 6m/4m/10m depend on this; without it the answer is wrong by
        # twice the LO.
        return round(if_mhz - lo_mhz, 3)
    if side == "high":
        # High-side injection (C-band): IF = LO - freq
        return round(lo_mhz - if_mhz, 3)
    # Low-side (Ku LNB, or an IF down-converter like the IC-9700's):
    # IF = freq - LO
    return round(if_mhz + lo_mhz, 3)


def on_air_from_if(rcv, if_mhz):
    """The real on-air frequency for an IF this receiver reported.

    Takes the IF as an argument rather than reading it, because the
    callers that matter most - the Pathfinder card and the notifications
    manager - work from an IF captured at the moment of a contact, not
    from whatever the board happens to be reporting when they run.

    Returns None when there is no converter, or when the IF is not a
    usable number. None means "no separate on-air frequency", not an
    error: consumers show the reported figure as-is.
    """
    try:
        conv = get_converter(rcv)
        if not conv["lo_khz"]:
            return None
        return _reverse_converter(float(if_mhz), conv["lo_khz"], conv["side"])
    except (TypeError, ValueError):
        return None


def on_air_frequency(rcv=1):
    """on_air_from_if() for whatever this receiver is reporting now.

    Used by the API, and through it by the OSD and Web UI, neither of
    which does any arithmetic of its own.
    """
    st = picotuner_state_b if int(rcv or 1) == 2 else picotuner_state
    return on_air_from_if(rcv, st.get("frequency", ""))


def init_converter_state():
    """Seed both receivers' records at startup, before anything reads
    them.

    Without this there is a window at startup where the records hold
    their defaults while the receivers are already locked and reporting.
    Confirmed live 2026-09-02: the notifications manager's 5s settle
    timer fired before _resume_on_startup()'s 7s delay had set any
    converter state, so a 70.010 MHz contact was logged to QRZ as
    190.010 - the raw IF, with no LO applied. Everything looked correct
    seconds later, which is what made it so hard to see.

    Same sources of truth the tune paths use: tri_watch's per-source
    config when it is driving, otherwise the saved tuning state.
    """
    try:
        if bool(globals().get('tri_watch_enabled')):
            for src in globals().get('tri_watch_sources_cfg', []) or []:
                if src.get('enabled') and src.get('type') == 'rf' \
                        and src.get('rcv') in (1, 2):
                    set_converter_state(src['rcv'], int(src.get('freq', 0) or 0),
                                        int(src.get('lnb_lo_khz', 0) or 0),
                                        'startup, tri_watch config')
            return
        state = load_last_state() or {}
        if state.get('mode') != 'rf':
            return
        freq = int(state.get('freq', 0) or 0)
        lo = int(state.get('lnb_lo_khz', 0) or 0)
        set_converter_state(1, freq, lo, 'startup, saved state')
        if str(state.get('plug', '')).lower() == 'diversity':
            set_converter_state(2, freq, lo, 'startup, saved state')
    except Exception as e:
        print(f"[converter] could not seed startup state: {e}")

@app.get("/api/picotuner/discovered", tags=["Status"],
         summary="List Picotuners currently heard on the local network",
         description="Every Picotuner broadcasting on this network segment, "
                     "not just the one currently configured - a genuine UDP "
                     "broadcast, so this includes units never yet pointed at "
                     "this Lynx instance. Entries not heard from in the last "
                     "10 seconds are treated as offline and left out.")
def get_discovered_picotuners():
    now = time.time()
    return {
        "picotuners": [
            info for info in discovered_picotuners.values()
            if now - info["last_seen"] <= 10
        ]
    }

@app.get("/quicklynx", include_in_schema=False)
def serve_quicklynx():
    """Serves QuickLynx from this receiver, when enabled.

    Two things this buys over running it from a laptop. Served from the
    same origin as /api/tune there is no host to configure and no
    cross-origin question - the setting people most often get wrong
    otherwise. And it is reachable from any device on the network
    without running anything locally.

    Off by default: it holds an outbound connection to BATC, and most
    installations are repeaters that would never use it. QuickLynx's own
    standalone server still works unchanged for anyone who prefers it.
    """
    if not config.get('quicklynx', {}).get('enabled', False):
        return HTMLResponse(
            "<h3>QuickLynx is not enabled</h3>"
            "<p>Turn it on in <a href='/config'>Config</a>, under "
            "QuickLynx Spectrum Tuner.</p>", status_code=404)

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "quicklynx.html")
    if not os.path.exists(path):
        return HTMLResponse(
            "<h3>quicklynx.html not found</h3>"
            "<p>It is expected alongside lynx_app.py. Copy it from the "
            "QuickLynx repository.</p>", status_code=404)
    with open(path, encoding='utf-8') as f:
        html = f.read()
    # Tells the page which server it is under, so it can pick the right
    # chat proxy path and default the receiver address to this origin.
    # The same file is also served by QuickLynx's own standalone server,
    # where neither applies.
    html = html.replace("<head>", '<head>\n<meta name="lynx-hosted" content="1">', 1)
    return HTMLResponse(html)


@app.get("/quicklynx/chat", include_in_schema=False)
def proxy_quicklynx_chat():
    """Re-serves BATC's wideband chat page so it can be framed.

    BATC send X-Frame-Options, which stops the page being embedded from
    another origin - it loads fine in its own tab but comes up blank in
    an iframe. Fetching it here and serving it from this origin sidesteps
    that: the browser's frame check only cares where the framed DOCUMENT
    came from, not where its scripts and sockets subsequently talk to,
    which continue to reach BATC directly.
    """
    if not config.get('quicklynx', {}).get('enabled', False):
        return HTMLResponse("QuickLynx is not enabled", status_code=404)
    CHAT_URL = "https://eshail.batc.org.uk/wb/chat/"
    try:
        req = urllib.request.Request(
            CHAT_URL,
            # Some servers reject urllib's default User-Agent outright.
            headers={"User-Agent": "Mozilla/5.0 (compatible; Lynx QuickLynx proxy)"})
        with urllib.request.urlopen(req, timeout=15) as r:
            charset = r.headers.get_content_charset() or "utf-8"
            html = r.read().decode(charset, errors="replace")

        # A <base> tag is essential, not cosmetic. Without it every
        # relative URL in the page - stylesheets, scripts, and any
        # relative Socket.IO connection its own JavaScript builds -
        # resolves against THIS server instead of BATC. The browser then
        # fetches a pile of files that do not exist here and renders a
        # blank white block, which is exactly what happened when this was
        # first written without one.
        base_tag = f'<base href="{CHAT_URL}">'
        if "<head>" in html:
            html = html.replace("<head>", "<head>" + base_tag, 1)
        elif "<head " in html:
            # a <head> with attributes: insert just after its closing >
            idx = html.index("<head ")
            close = html.index(">", idx) + 1
            html = html[:close] + base_tag + html[close:]
        else:
            html = base_tag + html

        # Deliberately a fresh response from this origin rather than a
        # forwarding of BATC's own headers - not carrying their
        # X-Frame-Options across is the entire point of proxying.
        return HTMLResponse(html)
    except Exception as e:
        print(f"[quicklynx] chat proxy failed: {e}")
        return HTMLResponse(
            f"<p style='font-family:sans-serif;padding:1em'>"
            f"Chat unavailable: {e}</p>", status_code=502)


# ── Source registry (Lynx+ step 2) ────────────────────────────
#
# Built from the state dicts above rather than replacing them. Nothing
# consumes it yet: every existing consumer keeps its own logic, so the
# receiver behaves identically whether this is published or not.
#
# The state dicts are passed as callables rather than references
# because several of these globals are rebound rather than mutated,
# and a reference captured here would quietly stop updating - which is
# the kind of fault that shows up as a figure frozen an hour ago.
source_registry = lynx_sources.SourceRegistry()


def build_source_registry():
    """Populate the registry from whatever this receiver actually has.

    Called after discovery and after the config is loaded, so it sees
    the real hardware rather than the possible hardware. Rebuilt rather
    than patched when sources appear or disappear - there are at most a
    handful, and a rebuild cannot leave a stale entry behind.
    """
    reg = lynx_sources.SourceRegistry()

    reg.add(lynx_sources.PicotunerSource(
        "rf:a", "Tuner Rx 1",
        get_state=lambda: picotuner_state,
        rcv=1,
        get_mpv_running=lambda: mpv_running_for_rf,
        get_on_air_freq=on_air_from_if))

    # Tuner B only when something actually uses it. A source in the
    # registry that nothing can select is a lie, and a receiver with
    # one plug should not list two.
    _tw = (config.get('tri_watch') or {})
    _tw_has_b = _tw.get('enabled') and any(
        s.get('type') == 'rf' and s.get('rcv') == 2 and s.get('enabled')
        for s in (_tw.get('sources') or []))
    if diversity_enabled or _tw_has_b:
        reg.add(lynx_sources.PicotunerSource(
            "rf:b", "Tuner Rx 2",
            get_state=lambda: picotuner_state_b,
            rcv=2,
            get_mpv_running=lambda: mpv_running_for_rf,
            get_on_air_freq=on_air_from_if))

    for _i, _rs in enumerate(remote_states):
        if not _rs.get('enabled', True):
            continue
        reg.add(lynx_sources.SlaveSource(
            f"slave:{_i}", _rs.get('name') or f"Slave Rx {_i + 1}",
            get_state=(lambda i=_i: remote_states[i])))

    # Tuner 0 only for now - nothing tunes tuner 1 yet. The index is in
    # the identifier from the start so adding it later changes nothing
    # else, here or in any config file that has stored one.
    for _dev in hdhr_devices():
        _did = _dev["device_id"]
        reg.add(lynx_sources.HdhrSource(
            f"dvbt:{_did}:0", "DVB-T2",
            get_state=(lambda d=_did: next(
                (x for x in hdhr_devices() if x["device_id"] == d), None)),
            device_id=_did, tuner=0,
            get_stream_info=lambda: (get_live_stream_info()
                                     if current_mode == "dvbt" else {}),
            is_broadcast=lambda hz: not hdhr_is_amateur_band(hz)))

    reg.add(lynx_sources.StreamSource(
        "stream", "Stream",
        get_name=lambda: current_stream_name,
        get_stream_info=lambda: (get_live_stream_info()
                                 if current_mode == "stream" else {}),
        get_active=lambda: current_mode == "stream"))

    return reg


def _published_sources():
    """The registry as plain data, rebuilt on each call.

    Rebuilt rather than cached because sources appear and disappear -
    a Slave comes online, an HDHomeRun is unplugged - and this runs
    twice a second at most, against a handful of entries. Cheap enough
    not to need a cache, and a cache is how a stale entry survives.

    Never allowed to fail: this is diagnostic, and a receiver must not
    stop reporting its status because an experimental block raised.
    """
    try:
        reg = build_source_registry()
        reg.set_active(_registry_active_id())
        return {
            "active": reg.active_id(),
            "showing_picture": reg.showing_picture(),
            "list": reg.describe(),
        }
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def _registry_active_id():
    """Which registry id corresponds to the current mode.

    A translation rather than a source of truth: current_mode remains
    the authority until consumers move across, and this exists so the
    published registry can say which source is active without anything
    depending on it.
    """
    if current_mode == "stream":
        return "stream"
    if current_mode == "dvbt":
        # The box actually tuned, not the default one: with a DVB-T2 box
        # and an ATSC 3.0 box both present, the default named the other
        # box, the registry said "no picture" and the overlay blanked a
        # perfectly good one.
        _d = hdhr_active_device or hdhr_default_device_id()
        return f"dvbt:{_d}:0" if _d else None
    if current_mode == "rf":
        if displayed_receiver_id == 2:
            return "rf:b"
        if displayed_receiver_id is not None:
            try:
                return f"slave:{displayed_receiver_id - REMOTE_RECEIVER_ID_BASE}"
            except (TypeError, ValueError):
                return None
        # Diversity can be carried by either tuner; the one reporting a
        # lock is the honest answer, A first.
        if picotuner_state.get('locked'):
            return "rf:a"
        if diversity_enabled and picotuner_state_b.get('locked'):
            return "rf:b"
        return "rf:a"
    return None


def _in_use_status():
    nm = globals().get("notification_manager")
    if nm is None:
        return {"active": False, "since": None}
    return {"active": bool(nm.in_use), "since": nm.in_use_since}


@app.get("/api/status", tags=["Status"],
         summary="Get current receiver status",
         description="Returns lock state, MER, callsign, frequency and more. "
                     "Suitable for polling by Bitfocus Companion or the M5Dial.")
def get_status():
    status = {
        "lynx": {
            "mode": current_mode,
            # Lynx+ step 2: the registry's own view, for comparison
            # against everything else in this payload. Off by default,
            # and nothing consumes it - it is here to be looked at.
            **({"sources": _published_sources()}
               if (config.get('sources') or {}).get('publish') else {}),
            # The overlay polls this endpoint and only this
            # endpoint, so a source it has to draw has to be here.
            # None when no device was found at startup, which the
            # overlay treats as "not this receiver's problem" rather
            # than as a fault.
            # The device on screen (or the DVB box when none is), under
            # the long-standing key the overlay reads; and one block per
            # kind for the page's DVB-T2 and ATSC 3.0 panels.
            "hdhomerun": _hdhr_block(_hdhr_pick("active")),
            "hdhomerun_dvb": _hdhr_block(_hdhr_pick("dvb")),
            "hdhomerun_atsc": _hdhr_block(_hdhr_pick("atsc")),

            "preset": current_preset,
            "stream_name": current_stream_name,
            # True when what is playing is a Slave rather than a real
            # stream. Derived from the URL rather than stored: the relay
            # output port is the only thing a Slave is ever played from,
            # so this cannot disagree with reality the way a separate
            # flag set in one place and cleared in three eventually
            # would. The Stream panel uses it to stand down.
            # Which Slave, not just that it is one. Read from the
            # relay rather than stored: the relay is what decides
            # whose packets reach mpv, so it cannot disagree with
            # what is actually on screen.
            "remote_selected": slave_relay.selected(),
            # Which receiver is on screen: 1 or 2 for the local
            # Picotuner, 11+ for a Slave, null for a stream. The
            # single answer, derived in one place, for anything
            # that needs to know — panels, overlay, and whatever
            # comes next.
            "active_receiver": active_receiver_id(),
            "stream_is_remote": (current_mode == "stream"
                                 and current_stream_url == f"udp://@:{REMOTE_VIDEO_OUT_PORT}"),
            # Called for dvbt too: it reads the codecs from mpv, which
            # is the only thing that knows them - the HDHomeRun reports
            # bitrate and quality but nothing about what is inside the
            # multiplex. One function, both sources, rather than a
            # second copy that drifts.
            "stream_info": (get_live_stream_info()
                            if current_mode in ("stream", "dvbt") else None),
            "stream_protocol": get_stream_protocol(current_stream_url) if current_mode == "stream" and current_stream_url else None,
            "mpv_transitioning": mpv_transitioning,
            "mpv_running_for_rf": mpv_running_for_rf,
            "mpv_restarts_total": diagnostics["mpv_restarts_total"],
            "mpv_drift": get_mpv_drift_status(),
            "portable_locator": config.get('notifications', {}).get('qrz', {}).get('portable_locator', ''),
            "portable_locator_provenance": _gnss_provenance(),
            "gnss": {"mode": config.get('gnss', {}).get('mode', 'automatic'),
                      "running": gnss_reader.running, **gnss_reader.status()},
            "ppm_style": config.get('display', {}).get('ppm_style', 'full_fat'),
            "refresh_hz": config.get('display', {}).get('refresh_hz', 50),
            "max_height": display_max_height(),
            "board": lynx_platform.BOARD,
            "board_name": lynx_platform.BOARD_NAME,
            "quicklynx_enabled": bool(config.get('quicklynx', {}).get('enabled', False)),
            "site_locator": config.get('site', {}).get('locator', ''),
            # Published so the overlay's PPM can follow mpv to whichever
            # device it is actually using. Without this the meter taps
            # the default sink and would read silence whenever mpv is
            # sent somewhere else.
            "audio_device": config.get('display', {}).get('audio_device', 'hdmi'),
            "audio_device_resolved": _cached_audio_device_resolved(),
            "site_location": config.get('site', {}).get('location', ''),
            # End-of-contact map: None unless a card is due to be on
            # screen right now. The overlay only has to check presence -
            # all the timing is worked out here, from a timestamp.
            # Told whether there is genuinely a picture on screen, so the
            # card is held across the gap between a station locking and
            # its picture appearing, rather than vanishing on the lock and
            # leaving the idle screen up while the source acquires.
            # mpv_running_for_rf is set only once mpv has confirmed it is
            # rendering, which is exactly when the picture arrives.
            #
            # Deliberately only applied to RF, the case this was reported
            # for. Anything else reports ready immediately, so behaviour
            # elsewhere is unchanged.
            "pathfinder": pathfinder_tracker.get_card(
                picture_ready=(current_mode != "rf" or mpv_running_for_rf)
            ),
            # Published so the overlay can hold its own switch cover back
            # by the same delay, for the same reason. The Pathfinder card
            # waits this long before appearing so a brief fade doesn't
            # throw a full-screen card up over a contact that hasn't
            # actually ended; a placeholder shown instantly during a
            # source change makes exactly that mistake in a different
            # place. One configured value, one behaviour, rather than the
            # overlay carrying a second timer that could disagree with
            # this one.
            "pathfinder_delay_secs": pathfinder_tracker.delay_secs,
            # The other half of the configured Pathfinder window. The
            # overlay adds the two together for the longest it will hold
            # a switch cover - the same total the config page already
            # calls the Pathfinder window and warns against setting too
            # high (see pathfinderWindow() there). A cover exists to
            # carry the screen until something replaces it, and there is
            # nothing left for it to carry once the card it was covering
            # for would itself have finished.
            "pathfinder_duration_secs": pathfinder_tracker.duration_secs,
            # Whether the overlay may draw the placeholder card (or the
            # SWITCHING caption) when Pathfinder has no map to show.
            "pathfinder_placeholder": bool((config.get('pathfinder') or {}).get('placeholder_card', True)),
            # How long the Lynx Bar holds before sliding back down; 0
            # keeps it up. Delivered here rather than read from the
            # config by the overlay, which has no config of its own -
            # the same route the pathfinder timings take.
            "lynx_bar_secs": int((config.get('lynx_bar') or {}).get('hold_secs', 15)),
            # The button on the receiver page. A copy, not the dict
            # itself, so a press landing mid-serialisation cannot be
            # seen half-applied.
            "lynx_bar_cmd": dict(lynx_bar_cmd),
            # The rest of the on-screen display: its timeout and the
            # Screen button, delivered exactly as the bar's are.
            "osd_secs": int((config.get('osd') or {}).get('hold_secs', 0)),
            "osd_cmd": dict(osd_cmd),
            "squeak": _squeak_status(),
            # Something to show, settled with the Video Switching card's
            # settle times: what it switches on, whether or not Companion
            # or its pin is enabled. RF and relayed streams alike.
            "in_use": _in_use_status(),
            # Cached by video_badge_monitor(); never waits on mpv or wlr-randr.
            "video_in": video_in_info,
            "video_out": video_out_info,
            "board": board_info,
            "timestamp": utc_now_iso()
        },
        "picotuner": {
            "online": picotuner_state["online"],
            "locked": picotuner_state["locked"],
            "callsign": picotuner_state["callsign"],
            "callsign_name": qrz_first_name(picotuner_state["callsign"]),
            "callsign_locator": qrz_grid(picotuner_state["callsign"]),
            "frequency": picotuner_state["frequency"],
            "downlink_frequency": on_air_frequency(1),
            "lnb_lo_khz": get_converter(1)["lo_khz"],
            "symbol_rate": picotuner_state["symbol_rate"],
            "rx1": picotuner_state["rx1_raw"],
            "firmware": picotuner_state["firmware"],
            "last_seen": picotuner_state["last_seen"],
            "mer": picotuner_state["mer"],
            "margin": picotuner_state["margin"],
            "programme": picotuner_state["programme"],
            "service": picotuner_state.get("service", ""),
            "modcod": picotuner_state["modcod"],
            "codec": picotuner_state["codec"],
            "audio_codec": picotuner_state["audio_codec"],
            "level": picotuner_state["level"],
            # ptwh0v3k+ (2026-07-23) - real dBm from the firmware's own
            # look-up table, plus raw AGC1/AGC2. Empty strings on older
            # firmware that doesn't send these fields.
            "dbm": picotuner_state["dbm"],
            "agc1": picotuner_state["agc1"],
            "agc2": picotuner_state["agc2"],
            "lnb_psu": {
                "plug_a": current_lnb_psu_a, "plug_a_tone": current_lnb_tone_a,
                "plug_b": current_lnb_psu_b, "plug_b_tone": current_lnb_tone_b,
            },
        },
        # Remote source (Slave Rx). Always present in the response
        # rather than appearing only when configured, so a consumer
        # can read remote.enabled once instead of testing whether the
        # key exists at all - the same reason the diversity block
        # below is always present even when idle.
        "batc": {
            "online": batc_health["online"],
            "last_ok": batc_health["last_ok"],
        },
        # One entry per configured Slave, in config order. Always
        # present even when empty, so a consumer can iterate without
        # first testing whether the key exists.
        "remotes": [
            {
                "index": i,
                "enabled": st["enabled"],
                # The USB Minitiouner on this box, and a placeholder slot
                # nobody has switched on (no panel drawn for that).
                "local": remote_is_local(i),
                "hidden": remote_is_hidden(i),
                "installed": (bool(local_slave_conf().get("KEY"))
                              if remote_is_local(i) else None),
                "online": remote_online(i),
                "locked": st["locked"],
                "callsign": st["callsign"],
                "service": st.get("service", ""),
                "frequency": st["frequency"],
                "rx1": st["rx1_raw"],
                # How the video is arriving: SRT with its link figures, or
                # plain UDP on the shared port (21 Nov 2026).
                "link": _slave_link_for(i),
                # Which tuner is out there, so the panel can label the
                # fields that tuner measures rather than the ones a
                # Minitiouner would.
                "tuner": st.get("tuner", "minitiouner"),
                # Set only for a tuner the Remote Rx can see but cannot
                # drive. The panel shows this instead of a row set full
                # of dashes, which would read as a broken aerial.
                "tuner_note": REMOTE_TUNER_UNDRIVEN.get(
                    st.get("tuner", "minitiouner")),
                # How it reaches the network. All three are null for a
                # Remote Rx that sends no NET line, and the panel then
                # shows no row at all rather than guessing.
                "net_kind": st.get("net_kind"),
                "net_dbm": st.get("net_dbm"),
                "net_link": st.get("net_link"),
                # With a list of receivers: "active" (pictures come here)
                # or "standby" (they go to dst_host). Dropped once the
                # Remote Rx stops saying, so an old answer never lingers.
                "dst_role": st.get("dst_role") if time.time() - (st.get("dst_seen") or 0) < 15 else None,
                "dst_pos": st.get("dst_pos"),
                "dst_host": st.get("dst_host"),
                "settings": remote_settings_state(i),
                # What the Remote Rx is running, and whether that
                # matches this receiver. "behind" is only ever True when
                # both ends actually reported a commit: an unknown
                # version is not evidence of being out of date. "stale"
                # narrows that to a change in code the Remote Rx runs,
                # and is what the Update button switches on.
                "version": remote_version_state(i),
                "name": remote_display_name(i),
                "locator": st["locator"],
                "status_port": st["status_port"],
                "addr": st["addr"],
                # Video presence, deliberately separate from "locked":
                # a Slave can be heartbeating happily while its own
                # receiver is unlocked and no TS is flowing, and the
                # two states need telling apart on the panel.
                "video": _relay_video_for(i),
                # Same call the local receivers get. Asking is also
                # what warms the cache, so a station heard on a
                # Slave gets its name on the first contact rather
                # than the second — or never, which is what
                # happened while nothing asked.
                "callsign_name": qrz_first_name(st["callsign"]),
                "callsign_locator": qrz_grid(st["callsign"]),
                # Only the fields the Slave has actually sent. A
                # Slave with no quality port simply has none of
                # these, which reads differently from a Slave
                # reporting zeros — and it should.
                **{k: st[k] for k in REMOTE_QUALITY_FIELDS if k in st},
                "last_seen": st["last_seen"],
            }
            for i, st in enumerate(remote_states)
        ],
        # The first Slave, for anything still expecting a single one -
        # the overlay, at the time of writing. Goes when that learns
        # about source selection; kept for now so both do not have to
        # change in the same patch.
        "remote": (
            {
                "enabled": remote_states[0]["enabled"],
                "online": remote_online(0),
                "locked": remote_states[0]["locked"],
                "callsign": remote_states[0]["callsign"],
                "frequency": remote_states[0]["frequency"],
                "rx1": remote_states[0]["rx1_raw"],
                "name": remote_display_name(0),
                "locator": remote_states[0]["locator"],
                "last_seen": remote_states[0]["last_seen"],
            }
            if remote_states else
            {"enabled": False, "online": False, "locked": False,
             "callsign": "", "frequency": "", "rx1": "",
             "name": "Slave Rx", "locator": "", "last_seen": 0}
        ),
        "diversity": {
            "enabled": diversity_enabled,
            # Tuned as a pair, even while a Remote Rx is watched.
            "tuned": diversity_tuned,
            # rcv=2's own native status — only meaningful while
            # diversity mode is active, but harmless to include the
            # (idle/offline) values otherwise rather than special-
            # casing the response shape. Rich fields confirmed
            # available for rcv=2 via the table-format broadcast on
            # port 9904 (live-tested directly) — an earlier version
            # of this comment incorrectly said only basic fields
            # were available; that was based on the wrong port.
            "tuner_b": {
                "online": picotuner_state_b["online"],
                "locked": picotuner_state_b["locked"],
                "callsign": picotuner_state_b["callsign"],
                "downlink_frequency": on_air_frequency(2),
                "lnb_lo_khz": get_converter(2)["lo_khz"],
                "callsign_name": qrz_first_name(picotuner_state_b["callsign"]),
                "callsign_locator": qrz_grid(picotuner_state_b["callsign"]),
                "frequency": picotuner_state_b["frequency"],
                "mer": picotuner_state_b["mer"],
                "margin": picotuner_state_b["margin"],
                "symbol_rate": picotuner_state_b["symbol_rate"],
                "modcod": picotuner_state_b["modcod"],
                "codec": picotuner_state_b["codec"],
                "plug": picotuner_state_b["plug"],
                "audio_codec": picotuner_state_b["audio_codec"],
                "firmware": picotuner_state["firmware"],  # same physical unit, not per-receiver
                "pct_nul": picotuner_state_b["pct_nul"],
                "dbm": picotuner_state_b["dbm"],
                "agc1": picotuner_state_b["agc1"],
                "agc2": picotuner_state_b["agc2"],
                "programme": picotuner_state_b["programme"],
                "service": picotuner_state_b.get("service", ""),
            },
            # Combiner's own live rolling-window stats (see
            # diversity_combiner_pcr.py) — None when not running.
            # Deliberately NOT the cumulative-since-start figures,
            # which get less representative of current conditions
            # the longer the combiner has been running.
            "stats": read_diversity_stats(),
        },
        "tri_watch": get_tri_watch_status()
    }
    # Ryde status block — commented out, see ryde_cmd() docstring for why.
    # if config['ryde']['enabled']:
    #     try:
    #         ryde_status = ryde_cmd({"request": "getStatus"})
    #         status["ryde"] = ryde_status
    #     except Exception:
    #         status["ryde"] = {"available": False}
    
    return status

def _num(v, scale=1.0):
    """A tuner field ("9.2", "1304.072", "-61.5 dBm", "") as a number, or 0."""
    try:
        return float(str(v).split()[0]) * scale
    except (ValueError, IndexError, TypeError):
        return 0.0


def snmp_values():
    """The lynxRx branch of LYNX-MIB (mibs/LYNX-MIB.txt), flat, for the
    SNMP agent (tools/lynx-rx-snmp-agent.py) and the MIC page.

    Built from the same state the receiver page shows: whichever receiver
    is on screen (Rx 1, Rx 2 or a Remote Rx) supplies the station and
    signal; a stream supplies its own name. (G8YTZ, 12 Dec 2026.)"""
    active = active_receiver_id()
    on = _in_use_status().get("active", False)
    st, source = None, ""
    name = loc = ""
    remote = None
    if current_mode == "rf":
        if active is not None and active >= 11:
            i = active - 11
            if 0 <= i < len(remote_states):
                remote = remote_states[i]
                st, source = remote, remote_display_name(i)
        elif active == 2:
            st, source = picotuner_state_b, "Rx 2"
        else:
            st, source = picotuner_state, "Rx 1"
            # No Picotuner here (none has answered since start) but a USB
            # Minitiouner on the box: that is the receiver, not "Rx 1"
            # (GB3OO's 5C, G8YTZ 12 Dec 2026).
            if not picotuner_state.get("last_seen"):
                for i, r in enumerate(remote_states):
                    if r.get("enabled") and remote_is_local(i):
                        remote = r
                        st, source = r, remote_display_name(i)
                        break
    elif current_mode == "stream":
        source = current_stream_name or ""
    locked = bool(st and st.get("locked"))
    callsign = st.get("callsign", "") if locked else ""
    sig = st if locked else {}          # no leftover figures from an unlocked tuner
    if callsign:
        name, loc = qrz_first_name(callsign) or "", qrz_grid(callsign) or ""
    if remote is not None:
        freq_mhz = _num(remote.get("frequency"))
    elif st is not None:
        freq_mhz = (_num(on_air_frequency(2 if st is picotuner_state_b else 1))
                    or _num(st.get("frequency")))
    else:
        freq_mhz = 0.0
    # What it is tuned to, searching or not: a Remote Rx's own frequency, or
    # the receiver's last tune (on-air kHz, as resumed at start-up).
    tuned_khz = tuned_sr = 0
    rcfgs = remote_sources_cfg()
    if remote is not None:
        tuned_khz = int(round(_num(remote.get("frequency")) * 1000))
        i = remote_states.index(remote)
        if i < len(rcfgs):
            tuned_sr = int(_num(rcfgs[i].get("sr")))
    elif st is picotuner_state:
        last = load_last_state() or {}
        if last.get("mode") == "rf":
            tuned_khz = int(_num(last.get("freq")))
            tuned_sr = int(_num(last.get("sr")))
    elif st is picotuner_state_b:
        tuned_khz = int(round(_num(on_air_frequency(2)) * 1000))
    vin = video_in_info or {}
    video = ""
    if vin.get("height"):
        fps = vin.get("fps") or 0
        video = f"{vin['height']}{'i' if vin.get('interlaced') else 'p'}{round(fps) if fps else ''}"
        video += f" {vin.get('codec') or ''}".rstrip()
    if not video and locked and sig.get("codec"):
        # Not decoding it here: the tuner's own report of what is coming in.
        video = str(sig.get("codec")).upper().replace("HEVC", "H265").replace("AVC", "H264")
    audio = ""
    if current_mode == "stream":
        audio = (get_live_stream_info().get("audio_codec") or "").upper()
    elif locked:
        audio = str(st.get("audio_codec") or "").upper()
    # A Picotuner fault only where there is a Picotuner: one that has
    # answered since Lynx started, or none of anything else to receive with.
    # GB3OO's 5C has only a USB Minitiouner (a local Remote Rx), and read
    # "tuner offline" all the time (G8YTZ, 12 Dec 2026).
    has_pt = bool(picotuner_state.get("last_seen")) or not any(
        r.get("enabled") for r in remote_states)
    if current_mode == "rf" and not picotuner_state["online"] and remote is None and has_pt:
        state = 4
    elif on or locked:
        # Locked counts as receiving even when the picture is not on this
        # receiver's screen (a USB Minitiouner nobody has selected, a box
        # sending its stream on): the station is there (G8YTZ, 12 Dec 2026).
        state = 1
    elif current_mode in ("rf", "stream", "dvbt"):
        state = 2
    else:
        state = 3
    brd = board_info or {}
    try:
        load = round(os.getloadavg()[0] * 100 / (os.cpu_count() or 1))
    except OSError:
        load = 0
    try:
        import shutil as _sh
        free_mb = _sh.disk_usage("/").free // (1 << 20)
    except OSError:
        free_mb = 0
    commit, branch = lynx_local_version()
    enabled = [i for i, r in enumerate(remote_states)
               if r.get("enabled") and not remote_is_hidden(i)]
    rows = []
    for n, i in enumerate(enabled, 1):
        r = remote_states[i]
        up = remote_online(i)
        rows.append({"index": n, "name": remote_display_name(i),
                     "state": 1 if up and r.get("locked") else 2 if up else 3,
                     "callsign": r.get("callsign", "") if r.get("locked") else "",
                     "frequency_khz": int(_num(r.get("frequency"), 1000)),
                     "locator": r.get("locator", "") or "",
                     "sr": int(_num((rcfgs[i] if i < len(rcfgs) else {}).get("sr")))})
    return {
        "state": state, "mode": current_mode or "idle", "source": source,
        "callsign": callsign, "operator": name, "locator": loc,
        # One frequency and one symbol rate (G8YTZ, 12 Dec 2026): where it is
        # tuned or scanning while it searches, the station's once locked.
        "frequency_khz": (int(round(freq_mhz * 1000)) if locked and freq_mhz
                          else int(round(freq_mhz * 1000)) or tuned_khz),
        "symbol_rate": (int(_num(sig.get("symbol_rate"))) if locked else 0)
                       or int(_num((st or {}).get("symbol_rate"))) or tuned_sr,
        "mer_centi": int(round(_num(sig.get("mer"), 100))),
        "margin_centi": int(round(_num(sig.get("margin"), 100))),
        "level_deci": int(round(_num(sig.get("dbm"), 10))),
        "modcod": str(sig.get("modcod") or ""),
        "video": video, "audio": audio,
        "tuner_online": bool(picotuner_state["online"]),
        "diversity": bool(diversity_enabled), "tri_watch": bool(tri_watch_enabled),
        "player_restarts": int(diagnostics["mpv_restarts_total"]),
        "cpu_temp_deci": int(round((brd.get("temp_c") or 0) * 10)),
        "fan_pct": int(brd.get("fan_pct") or 0),
        "uptime_s": int(time.time() - diagnostics["started_at"]),
        "cpu_load_pct": load, "disk_free_mb": int(free_mb),
        "version": f"{branch} {commit}",
        "batc_online": bool(batc_health["online"]),
        "remotes": len(rows), "remotes_down": sum(1 for r in rows if r["state"] == 3),
        "remote_rows": rows,
    }


@app.get("/api/snmp", tags=["Status"],
         summary="The receiver's SNMP values (LYNX-MIB lynxRx), flat",
         description="What tools/lynx-rx-snmp-agent.py serves over SNMP. "
                     "Read by the agent every few seconds, never by snmpd itself.")
def get_snmp():
    v = snmp_values()
    v["oids"] = snmp_oids(v)
    return v


# The lynxRx branch of mibs/LYNX-MIB.txt: object number -> (key in
# snmp_values(), SNMP type). Kept here rather than in the agent, so a new
# object needs only an update, never sudo to reinstall the agent (which
# just serves "oids" as it finds them).
SNMP_BASE = ".1.3.6.1.4.1.8072.9999.1.2"
SNMP_SCALARS = {
    1: ("state", "integer"), 2: ("mode", "string"), 3: ("source", "string"),
    4: ("callsign", "string"), 5: ("operator", "string"), 6: ("locator", "string"),
    7: ("frequency_khz", "gauge"), 8: ("symbol_rate", "gauge"), 9: ("mer_centi", "integer"),
    10: ("margin_centi", "integer"), 11: ("level_deci", "integer"), 12: ("modcod", "string"),
    13: ("video", "string"), 14: ("audio", "string"), 15: ("tuner_online", "truth"),
    16: ("diversity", "truth"), 17: ("tri_watch", "truth"), 18: ("player_restarts", "counter"),
    19: ("cpu_temp_deci", "integer"), 20: ("fan_pct", "gauge"), 21: ("uptime_s", "gauge"),
    22: ("cpu_load_pct", "gauge"), 23: ("disk_free_mb", "gauge"), 24: ("version", "string"),
    25: ("batc_online", "truth"), 26: ("remotes", "gauge"), 27: ("remotes_down", "gauge"),
}
SNMP_REMOTE_COLUMNS = {1: ("index", "integer"), 2: ("name", "string"), 3: ("state", "integer"),
                       4: ("callsign", "string"), 5: ("frequency_khz", "gauge"),
                       6: ("locator", "string"), 7: ("sr", "gauge")}


def _snmp_typed(typ, v):
    if typ == "truth":
        return "integer", 1 if v else 2
    if typ == "counter":
        return typ, int(v or 0) % (1 << 32)
    if typ in ("gauge", "integer"):
        return typ, max(0, int(v or 0)) if typ == "gauge" else int(v or 0)
    return "string", str(v if v is not None else "").replace("\n", " ")


def snmp_oids(v):
    """[[oid, type, value]] in OID order, for the agent to serve as is."""
    out = []
    for n, (key, typ) in SNMP_SCALARS.items():
        out.append([f"{SNMP_BASE}.{n}.0", *_snmp_typed(typ, v.get(key))])
    rows = v.get("remote_rows") or []
    for col, (key, typ) in SNMP_REMOTE_COLUMNS.items():
        for row in rows:
            out.append([f"{SNMP_BASE}.30.1.{col}.{int(row['index'])}", *_snmp_typed(typ, row.get(key))])
    return out


@app.get("/api/diagnostics", tags=["Status"],
         summary="Get mpv restart/stop diagnostics",
         description="Per-reason counters and a rolling log of recent mpv "
                     "start/stop events, for tracking down intermittent issues.")
def get_diagnostics():
    return {
        "started_at": diagnostics["started_at"],
        "mpv_restarts_total": diagnostics["mpv_restarts_total"],
        "mpv_restarts_by_reason": diagnostics["mpv_restarts_by_reason"],
        "events": list(reversed(diagnostics["events"])),  # newest first
    }

class TestcardUploadRequest(BaseModel):
    """The switch placeholder card, posted as base64 rather than as a
    multipart file upload.

    Multipart would be the obvious choice, but FastAPI needs
    python-multipart for it and that isn't among Lynx's dependencies -
    adding one means every existing receiver has to complete a
    dependency refresh before the config page works at all, which is a
    poor trade for a single small upload. Base64 in a JSON body needs
    nothing that isn't already here, and a test card is a few hundred
    kilobytes to a local server."""
    filename: str = ""       # only used to pick the saved extension
    data_base64: str


# Where an uploaded card is written, and what it may be.
#
# config/ rather than the repo root, deliberately. lynx_testcard.png in
# the root is a TRACKED file - writing an upload over it would leave the
# receiver's working tree dirty and every later `git pull` would refuse
# to fast-forward, breaking updates for exactly the people who used this
# feature. config/ is gitignored (alongside lynx_config.yaml, for the
# same reason), so an uploaded card survives updates and never collides
# with the shipped one. The overlay looks here first and falls back to
# the repo copy - see _find_switching_graphic() in lynx_overlay.py.
TESTCARD_DIR = Path(__file__).parent / "config"
TESTCARD_MAX_BYTES = 12 * 1024 * 1024

# Checked against the file's own leading bytes, not its name. An
# extension is a claim by whoever uploaded the file; the magic number is
# what GdkPixbuf will actually act on when the overlay loads it, so that
# is what gets validated. Every format here is one GdkPixbuf reads.
TESTCARD_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)

def _testcard_existing():
    """The uploaded card currently in place, or None."""
    for p in sorted(TESTCARD_DIR.glob("lynx_testcard.*")):
        return p
    return None

def _testcard_kind(raw: bytes):
    """The extension implied by the data itself, or None if it isn't an
    image format the overlay can draw."""
    for magic, ext in TESTCARD_MAGIC:
        if raw.startswith(magic):
            return ext
    # WebP is the one that needs more than a prefix: "RIFF" then a
    # four-byte length then "WEBP".
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    return None

@app.get("/api/testcard", tags=["Configuration"],
         summary="Whether a switch placeholder card is in place",
         description="Reports which card the overlay would draw during a "
                     "Nona-Watch source change when Pathfinder has nothing "
                     "to show - an uploaded one, the card shipped with "
                     "Lynx, or none at all.")
def get_testcard():
    uploaded = _testcard_existing()
    shipped = Path(__file__).parent / "lynx_testcard.png"
    if uploaded is not None:
        return {"source": "uploaded", "filename": uploaded.name,
                "bytes": uploaded.stat().st_size}
    if shipped.exists():
        return {"source": "shipped", "filename": shipped.name,
                "bytes": shipped.stat().st_size}
    return {"source": "none", "filename": "", "bytes": 0}

@app.post("/api/testcard", tags=["Configuration"],
          summary="Upload a switch placeholder card",
          description="Replaces the card shown during a Nona-Watch source "
                      "change when Pathfinder has nothing to show. PNG, "
                      "JPEG, GIF or WebP; 1920x1080 suits the video frame "
                      "exactly, though anything is scaled to fill. Takes "
                      "effect within a couple of seconds - no restart. The "
                      "file is written outside the repository, so updates "
                      "never overwrite it.")
def post_testcard(req: TestcardUploadRequest):
    try:
        raw = base64.b64decode(req.data_base64, validate=True)
    except Exception:
        raise HTTPException(status_code=400,
            detail="Could not decode the uploaded data")
    if not raw:
        raise HTTPException(status_code=400, detail="The file is empty")
    if len(raw) > TESTCARD_MAX_BYTES:
        raise HTTPException(status_code=413,
            detail=f"That file is {len(raw) / 1048576:.1f} MB - the limit is "
                   f"{TESTCARD_MAX_BYTES // 1048576} MB")
    ext = _testcard_kind(raw)
    if ext is None:
        raise HTTPException(status_code=400,
            detail="That doesn't look like a PNG, JPEG, GIF or WebP image")

    TESTCARD_DIR.mkdir(parents=True, exist_ok=True)
    # Any previous upload goes first, whatever its extension - otherwise
    # replacing a .png with a .jpg would leave both behind and the
    # overlay would pick whichever sorted first, which is not
    # necessarily the new one.
    for old in TESTCARD_DIR.glob("lynx_testcard.*"):
        try:
            old.unlink()
        except OSError:
            pass
    # Written via a temporary file and renamed, same as every other
    # write in this file: the overlay re-reads this path on a timer of
    # its own, and could otherwise catch a half-written image.
    dest = TESTCARD_DIR / f"lynx_testcard{ext}"
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, dest)
    print(f"[testcard] uploaded {len(raw)} bytes -> {dest}")
    return {"result": "ok", "filename": dest.name, "bytes": len(raw)}

@app.delete("/api/testcard", tags=["Configuration"],
            summary="Remove an uploaded switch placeholder card",
            description="Deletes the uploaded card, so the overlay falls "
                        "back to the one shipped with Lynx - or, if there "
                        "isn't one, to a plain caption.")
def delete_testcard():
    existing = _testcard_existing()
    if existing is None:
        return {"result": "ok", "removed": False}
    try:
        existing.unlink()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not remove it: {e}")
    return {"result": "ok", "removed": True}

class PathfinderTestRequest(BaseModel):
    """Injects a card directly, bypassing lock detection and QRZ - the
    only practical way to iterate on the layout without waiting for a
    real station to appear and then stop."""
    callsign: str = "DL5BCA"
    locator: str = "JO31KL"
    name: str = ""
    mer: str = "9.4"
    modcod: str = "QPSK 2/3"
    symbol_rate: str = "333"
    # Which site or sites heard it, each {"locator": "...", "name":
    # "..."}. Left out, the card plots from whichever source is
    # currently selected, exactly as a real contact would. Given, it
    # plots from these - which is the only way to see a two-leg
    # diversity card without owning two receive sites.
    heard_by: Optional[List[Dict[str, str]]] = None


@app.get("/api/audio/monitors", tags=["Control"],
         summary="List audio monitor sources for Auto-Squeak",
         description="Monitor sources Auto-Squeak can listen on. The blank "
                     "entry means the monitor of whatever output is current, "
                     "which is the sensible default.")
def api_audio_monitors():
    return {"current": (config.get('squeak', {}) or {}).get('source', ''),
            "monitors": list_audio_monitors()}


@app.get("/api/audio/devices", tags=["Control"],
         summary="List the audio outputs mpv can see",
         description="Asks mpv directly, so the names returned are exactly "
                     "what the audio_device setting will accept. Used to "
                     "populate the Config page selector.")
def api_audio_devices():
    devices = physical_audio_devices()
    current = str(config.get('display', {}).get('audio_device', 'hdmi'))
    return {
        "current": current,
        "resolved": _first_hdmi_device() if current.lower() == 'hdmi' else current,
        "devices": devices,
    }


@app.post("/api/remote/{index}/update", tags=["RF Reception"],
          summary="Tell a Remote Rx to update itself",
          description="Queues a signed update command, sent in reply to the "
                      "Remote Rx's next heartbeat, so nothing needs a port "
                      "open at its site. The Remote Rx fetches this "
                      "receiver's branch, refuses the update unless the new "
                      "code compiles and starts, and restores the previous "
                      "version if the new one fails to stay running. "
                      "Progress is reported by the version on its panel.")
def remote_update(index: int):
    if index < 0 or index >= len(remote_states):
        raise HTTPException(status_code=404, detail=f"no Remote Rx {index}")
    cfgs = remote_sources_cfg()
    if index < len(cfgs) and cfgs[index].get("local"):
        raise HTTPException(status_code=400,
                            detail="the USB Minitiouner runs from this "
                                   "receiver's own code: Update Now updates it")
    key = str(cfgs[index].get("key") or "").strip() if index < len(cfgs) else ""
    if not key:
        raise HTTPException(status_code=400,
                            detail="no key for this Remote Rx: it cannot be "
                                   "sent commands")
    st = remote_states[index]
    if not remote_online(index):
        raise HTTPException(status_code=400,
                            detail="this Remote Rx is not currently heard "
                                   "from, so nothing can be sent to it")
    ver = remote_version_state(index)
    # Only ever to the branch this receiver is on. A Remote Rx is
    # deliberately not given an arbitrary ref to fetch: it is the one
    # machine nobody can get to if it goes wrong.
    ref = ver["local_branch"]
    if not ref or ref == "-":
        raise HTTPException(status_code=400,
                            detail="this receiver is not a git checkout, so "
                                   "it has no branch to point the Remote Rx at")
    st["update_pending"] = {"v": int(time.time()), "ref": ref,
                            "at": time.time()}
    st["update_result"] = None
    print(f"[remote {index}] update to {ref} queued, sending on next heartbeat")
    return {"ok": True, "ref": ref,
            "detail": "queued; it is sent on the next heartbeat"}


@app.post("/api/pathfinder/test", tags=["Status"],
          summary="Show a test end-of-contact map card",
          description="Arms the end-of-contact map for the given callsign "
                      "and locator as though that station had just stopped "
                      "transmitting. Honours the configured delay, so the "
                      "card appears after delay_secs and clears after "
                      "duration_secs. Any real station locking will cancel "
                      "it, exactly as it would a genuine card.")
def pathfinder_test(req: PathfinderTestRequest):
    if not pathfinder_tracker.enabled:
        raise HTTPException(status_code=400,
                            detail="pathfinder is disabled in the config")
    pos = lynx_map.locator_to_latlon(req.locator)
    if pos is None:
        raise HTTPException(status_code=400,
                            detail=f"'{req.locator}' is not a usable Maidenhead locator")
    # Honours pathfinder.qo100_test, so this endpoint is the way to
    # exercise the QO-100 globe at a site with no 3cm satellite
    # installation: set the switch, POST a distant locator, watch the
    # card. Without that the globe could only ever be seen by someone
    # who already had the hardware working.
    # No sites given: use whatever is actually on screen, so a test
    # card lands where a real one would. That makes this endpoint a
    # check of the Remote Rx plotting too, not only of the layout.
    heard = req.heard_by
    if not heard:
        _recv, _rcv, _st = _pathfinder_current_source()
        site = _pathfinder_site_for(_st)
        heard = [site] if site.get('locator') else None
    bad = [h.get('locator') for h in (heard or [])
           if lynx_map.locator_to_latlon(h.get('locator') or '') is None]
    if bad:
        raise HTTPException(status_code=400,
                            detail="unusable receiving locator(s): "
                                   + ", ".join(repr(b) for b in bad))
    pathfinder_tracker.station_unlocked(
        req.callsign, req.locator, name=req.name or None, mer=req.mer,
        modcod=req.modcod, symbol_rate=req.symbol_rate, heard_by=heard,
        via_qo100=bool(config.get('pathfinder', {}).get('qo100_test', False)))
    # Measured from the site that heard it, which is what the card now
    # draws. Reporting the distance from home would disagree with the
    # picture on the screen.
    home = ((heard or [{}])[0].get('locator')
            or config.get('site', {}).get('locator', ''))
    pos_h = lynx_map.locator_to_latlon(home)
    dist = lynx_map.haversine_km(*pos_h, *pos) if pos_h else None
    return {
        "armed": True,
        "callsign": req.callsign,
        "locator": req.locator,
        "distance_km": round(dist, 1) if dist is not None else None,
        "home_locator": home,
        "heard_by": heard,
        "appears_in_secs": pathfinder_tracker.delay_secs,
        "visible_for_secs": pathfinder_tracker.duration_secs,
        "note": None if home else
                "site.locator is not set in the config - no card can be drawn",
    }


# A Lynx Bar button press, left here for the overlay to collect.
#
# The overlay is a separate process with no server of its own, so a
# press travels the only way anything reaches it: in the /api/status
# payload. It is a TOKEN rather than a flag because the web app has no
# way of knowing whether the overlay collected one - with a flag, the
# server would have to guess when to clear it, and would either lose a
# press or replay it. A number the overlay compares against the last
# one it saw cannot do either.
lynx_bar_cmd = {"token": 0, "action": "toggle"}


class LynxBarCommand(BaseModel):
    action: str = "toggle"


@app.post("/api/lynx-bar", tags=["Status"],
          summary="Show, hide or toggle the Lynx Bar",
          description="Asks the on-screen overlay to bring the Lynx Bar up "
                      "or send it away. 'toggle' is what the button on the "
                      "receiver page sends; 'show' and 'hide' are there for "
                      "anything driving the receiver from outside, such as a "
                      "Companion button.\n\n"
                      "The press is handed to the overlay on its next status "
                      "poll, so it lands within a fraction of a second. A "
                      "bar brought up this way still auto-hides on the "
                      "configured hold; one sent away this way goes now, "
                      "whatever the hold says - the person pressing the "
                      "button has spoken more recently than the settings "
                      "page did. Returns ok even when no overlay is "
                      "running: the web app cannot see it, and has nothing "
                      "to report about it.")
def lynx_bar_press(req: Optional[LynxBarCommand] = None):
    action = ((req.action if req else None) or "toggle").strip().lower()
    if action not in ("toggle", "show", "hide"):
        raise HTTPException(status_code=400,
                            detail="action must be toggle, show or hide")
    lynx_bar_cmd["action"] = action
    lynx_bar_cmd["token"] += 1
    return {"ok": True, "action": action, "token": lynx_bar_cmd["token"]}


# The Screen button, by the same token scheme as the Lynx Bar's above.
osd_cmd = {"token": 0, "action": "toggle"}


@app.post("/api/osd", tags=["Status"],
          summary="Show, hide or toggle the on-screen display",
          description="Asks the overlay to bring the on-screen display "
                      "(corner boxes, PPM, magic eye) up or take it away, "
                      "independently of the Lynx Bar. 'toggle' is what the "
                      "Screen button on the receiver page sends; 'show' and "
                      "'hide' are for anything driving the receiver from "
                      "outside, such as a Companion button.\n\n"
                      "Brought up by hand, it stays for the configured "
                      "timeout (15 seconds if the setting is Off); taken "
                      "away by hand, it stays away until the next station "
                      "or the next press. Takes an empty body.")
def osd_press(req: Optional[LynxBarCommand] = None):
    action = ((req.action if req else None) or "toggle").strip().lower()
    if action not in ("toggle", "show", "hide"):
        raise HTTPException(status_code=400,
                            detail="action must be toggle, show or hide")
    osd_cmd["action"] = action
    osd_cmd["token"] += 1
    return {"ok": True, "action": action, "token": osd_cmd["token"]}


class QrzTestRequest(BaseModel):
    mode: str = "DVB-S2"
    test_callsign: str = "TESTQRZ"

@app.post("/api/qrz/test", tags=["Status"],
          summary="Send a test QRZ Logbook entry",
          description="Sends a real, clearly-marked test entry to QRZ Logbook "
                      "using the configured API key, and returns QRZ's own, full "
                      "response - the exact result/reason it gave, not just "
                      "success/failure. Useful for diagnosing why real logging "
                      "might be failing (e.g. a rejected mode value) without "
                      "waiting for a genuine RF lock or using a terminal. Uses a "
                      "clearly-marked test callsign so it's easy to spot and "
                      "delete from the real logbook afterwards.")
def qrz_test(req: QrzTestRequest):
    qrz_cfg = config.get('notifications', {}).get('qrz', {})
    api_key = qrz_cfg.get('api_key', '')
    if not api_key:
        raise HTTPException(status_code=400,
                             detail="No QRZ API key configured - set one on the Config page first")
    site_callsign = config.get('site', {}).get('callsign', '')
    result = lynx_notifications.submit_qrz_logbook(
        api_key, site_callsign, req.test_callsign, 437024,
        req.mode, "20", "5",  # freq_khz, mer, margin - realistic dummy test values
        comment_override="Lynx diagnostic test entry - safe to delete"
    )
    return result

class QrzLookupTestRequest(BaseModel):
    test_callsign: str = "G8YTZ"

@app.post("/api/qrz/lookup_test", tags=["Status"],
          summary="Test the QRZ XML Data API name lookup",
          description="Directly tests the callsign-name lookup used for "
                      "tri_watch's notification, independent of an actual "
                      "notification firing - reports exactly which "
                      "pre-condition (if any) isn't met, or the real lookup "
                      "result. Deliberately synchronous/blocking here, unlike "
                      "the notification path itself - this is a one-off, "
                      "user-initiated test request, not something running "
                      "inside any time-critical loop.")
def qrz_lookup_test(req: QrzLookupTestRequest):
    qrz_cfg = config.get('notifications', {}).get('qrz', {})
    username = qrz_cfg.get('lookup_username', '')
    password = qrz_cfg.get('lookup_password', '')
    lookup_for_notifications = qrz_cfg.get('lookup_for_notifications', False)

    if not username or not password:
        return {
            "success": False,
            "reason": "No lookup_username/lookup_password configured - set both on "
                      "the Config page (or in config.yaml directly) first. These are "
                      "your normal QRZ.com login, separate from the Logbook API key above.",
            "lookup_for_notifications": lookup_for_notifications,
        }

    name = lynx_notifications.qrz_callsign_lookup(username, password, req.test_callsign)

    return {
        "success": name is not None,
        "test_callsign": req.test_callsign.strip().upper(),
        "name_found": name,
        "lookup_for_notifications": lookup_for_notifications,
        "note": (None if lookup_for_notifications else
                 "lookup_for_notifications is currently OFF - the lookup itself just "
                 "worked, but real notifications won't use it until this is turned on."),
    }

@app.get("/diagnostics", response_class=HTMLResponse, include_in_schema=False)
def diagnostics_page():
    return """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Lynx Diagnostics</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background: #1a1a2e; color: #e0e0e0; }
        .card { background: #16213e; border: 1px solid #0f3460; color: #e0e0e0; }
        .card-header { background: #0f3460; color: #ffffff; font-weight: 500; }
        .lynx-title { color: #e94560; font-weight: bold; letter-spacing: 2px; }
        .text-muted { color: #a8b5c7 !important; }
        table { font-family: monospace; font-size: 0.9em; }
        .reason-badge { font-family: monospace; }
        #events-table td { vertical-align: top; }
        a { color: #00d4aa; }
    </style>
</head>
<body>
<div class="container-fluid py-3">
    <div class="row mb-3">
        <div class="col">
            <h2 class="lynx-title">&#x25B6; LYNX DIAGNOSTICS</h2>
            <div class="d-flex gap-2 mb-2">
                <a href="/" class="btn btn-sm btn-outline-light">&#x1F3E0; Receiver</a>
                <a href="/config" class="btn btn-sm btn-outline-light">&#x2699;&#xFE0F; Config</a>
                <a href="/docs" class="btn btn-sm btn-outline-light">&#x1F4D6; API Docs</a>
            </div>
            <small class="text-muted">mpv start/stop events - auto-refreshes every 5s.</small>
        </div>
    </div>

    <div class="card mb-3">
        <div class="card-header">Test QRZ Logging</div>
        <div class="card-body">
            <p class="text-muted small">Sends one real, clearly-marked test entry to your QRZ Logbook
                (callsign TESTQRZ, comment noting it's a diagnostic test - safe to delete afterwards),
                and shows QRZ's own, full response. Useful for checking your QRZ setup is genuinely
                working without waiting for a real RF lock. Uses whatever API key is currently
                configured on the Config page.</p>
            <button class="btn btn-outline-warning btn-sm" onclick="sendQrzTest()">Send Test Entry</button>
            <pre id="qrz-test-result" class="mt-3 mb-0 small" style="white-space: pre-wrap;"></pre>
        </div>
    </div>

    <div class="card mb-3">
        <div class="card-header">Test QRZ Name Lookup</div>
        <div class="card-body">
            <p class="text-muted small">Directly tests the callsign-name lookup used for Nona-Watch's
                waiting-station notification, independent of an actual notification firing. Shows
                exactly which pre-condition (if any) isn't met, or the real lookup result. Uses
                whatever lookup_username/lookup_password are currently configured on the Config
                page - a genuinely separate login from the Logbook API key above.</p>
            <div class="input-group input-group-sm mb-2" style="max-width: 300px;">
                <input type="text" class="form-control" id="qrz-lookup-test-callsign" value="G8YTZ"
                       placeholder="Callsign to look up">
                <button class="btn btn-outline-warning" onclick="sendQrzLookupTest()">Test Lookup</button>
            </div>
            <pre id="qrz-lookup-test-result" class="mt-3 mb-0 small" style="white-space: pre-wrap;"></pre>
        </div>
    </div>

    <div class="row g-3 mb-3">
        <div class="col-md-4">
            <div class="card">
                <div class="card-header">Total mpv events</div>
                <div class="card-body text-center">
                    <span style="font-size:2rem; font-family:monospace;" id="total-count">-</span>
                </div>
            </div>
        </div>
        <div class="col-md-8">
            <div class="card">
                <div class="card-header">By reason</div>
                <div class="card-body" id="by-reason">
                    <div class="text-muted">Loading...</div>
                </div>
            </div>
        </div>
    </div>

    <div class="card">
        <div class="card-header">Recent events (newest first, last 200 kept)</div>
        <div class="card-body p-0">
            <table class="table table-dark table-sm mb-0" id="events-table">
                <thead><tr><th style="width:180px">Time</th><th style="width:220px">Reason</th><th>Detail</th></tr></thead>
                <tbody><tr><td colspan="3" class="text-muted p-3">Loading...</td></tr></tbody>
            </table>
        </div>
    </div>
</div>

<script>
const REASON_LABELS = {
    "rf_lock_confirmed_start": "RF: lock confirmed, mpv started",
    "rf_loss_confirmed_stop": "RF: lock lost, mpv stopped",
    "decoder_hevc_errors": "Decoder: HEVC reference errors",
    "decoder_playback_delay": "Decoder: playback delay grew",
    "decoder_playback_delay_emergency": "Decoder: EMERGENCY delay threshold (diagnostic safety net)",
    "user_stream_start": "Stream started",
    "picotuner_offline": "Picotuner went offline",
    "picotuner_online": "Picotuner back online",
    "decoder_circuit_breaker_tripped": "Decoder: restarts not helping, backed off",
    "modcod_change_a": "Modcod changed",
    "modcod_change_b": "Modcod changed",
    "drift_nudge_started": "Drift correction: speed nudged up",
    "drift_nudge_stopped": "Drift correction: caught up, back to normal speed",
    "drift_drop_buffers": "Drift correction: drop-buffers resync",
    "drift_breaker_tripped": "Drift correction: repeated resyncs not helping, backed off",
    "drift_hard_freeze_restart": "Hard freeze detected - immediate mpv restart",
    "screen_back_restart": "Screen came back with no picture - mpv restarted",
    "screen_back_stall_restart": "Screen came back with mpv stuck - mpv restarted",
    "screen_back_ao_reload": "Screen came back with mpv stuck - sound output reopened",
    "drift_hard_freeze_suppressed": "Hard freeze detected - restart breaker active, suppressed",
    "drift_hard_freeze_breaker_tripped": "Hard freeze restarts not helping, backed off",
    "notif_confirmed_lock": "Notifications: own lock confirmation (arms settle timers)",
    "notif_confirmed_unlock": "Notifications: own unlock confirmation (cancels pending timers)",
    "notif_action_cancelled": "Notifications: a pending action was cancelled before firing",
    "qrz_skipped": "QRZ: entry skipped",
    "qrz_logged": "QRZ: logged successfully",
    "qrz_failed": "QRZ: submission failed",
};

function fmtTime(t) {
    const d = new Date(t * 1000);
    return d.toLocaleString();
}

async function sendQrzTest() {
    const resultEl = document.getElementById('qrz-test-result');
    resultEl.textContent = 'Sending...';
    try {
        const r = await fetch('/api/qrz/test', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({})
        });
        const data = await r.json();
        if (!r.ok) {
            resultEl.textContent = 'Error: ' + (data.detail || 'request failed');
            return;
        }
        resultEl.textContent =
            'result:       ' + data.result + '\\n' +
            'reason:       ' + data.reason + '\\n' +
            'logid:        ' + data.logid + '\\n' +
            'http_status:  ' + data.http_status + '\\n' +
            'mode_sent:    ' + data.mode_sent + '\\n' +
            'band_sent:    ' + data.band_sent + '\\n' +
            'raw_response: ' + data.raw_response;
    } catch (e) {
        resultEl.textContent = 'Request failed: ' + e;
    }
}

async function sendQrzLookupTest() {
    const resultEl = document.getElementById('qrz-lookup-test-result');
    const callsign = document.getElementById('qrz-lookup-test-callsign').value.trim() || 'G8YTZ';
    resultEl.textContent = 'Looking up...';
    try {
        const r = await fetch('/api/qrz/lookup_test', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({test_callsign: callsign})
        });
        const data = await r.json();
        if (!r.ok) {
            resultEl.textContent = 'Error: ' + (data.detail || 'request failed');
            return;
        }
        let lines = [
            'success:                  ' + data.success,
        ];
        if (data.reason) {
            lines.push('reason:                   ' + data.reason);
        } else {
            lines.push('test_callsign:            ' + data.test_callsign);
            lines.push('name_found:               ' + data.name_found);
        }
        lines.push('lookup_for_notifications: ' + data.lookup_for_notifications);
        if (data.note) {
            lines.push('note:                     ' + data.note);
        }
        resultEl.textContent = lines.join('\\n');
    } catch (e) {
        resultEl.textContent = 'Request failed: ' + e;
    }
}

async function refresh() {
    try {
        const r = await fetch('/api/diagnostics');
        const data = await r.json();

        document.getElementById('total-count').textContent = data.mpv_restarts_total;

        const reasons = Object.entries(data.mpv_restarts_by_reason)
            .sort((a, b) => b[1] - a[1]);
        const byReasonEl = document.getElementById('by-reason');
        if (reasons.length === 0) {
            byReasonEl.innerHTML = '<div class="text-muted">No events yet.</div>';
        } else {
            byReasonEl.innerHTML = reasons.map(([reason, count]) =>
                `<div class="d-flex justify-content-between mb-1">
                    <span class="reason-badge">${REASON_LABELS[reason] || reason}</span>
                    <span class="badge bg-secondary">${count}</span>
                </div>`
            ).join('');
        }

        const tbody = document.querySelector('#events-table tbody');
        if (data.events.length === 0) {
            tbody.innerHTML = '<tr><td colspan="3" class="text-muted p-3">No events yet.</td></tr>';
        } else {
            tbody.innerHTML = data.events.map(ev =>
                `<tr>
                    <td>${fmtTime(ev.t)}</td>
                    <td>${REASON_LABELS[ev.category] || ev.category}</td>
                    <td class="text-muted">${ev.detail || ''}</td>
                </tr>`
            ).join('');
        }
    } catch (e) {
        console.error('Failed to load diagnostics', e);
    }
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>"""

@app.get("/config", response_class=HTMLResponse, include_in_schema=False)
def config_page():
    return """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Lynx Configuration</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background: #1a1a2e; color: #e0e0e0; }
        .card { background: #16213e; border: 1px solid #0f3460; color: #e0e0e0; }
        .card-header { background: #0f3460; color: #ffffff; font-weight: 500; }
        .lynx-title { color: #e94560; font-weight: bold; letter-spacing: 2px; }
        .text-muted { color: #a8b5c7 !important; }
        a { color: #00d4aa; }
        label { color: #a8b5c7; font-size: 0.85em; margin-bottom: 2px; }
        .form-control { background: #0f3460; border: 1px solid #1e4a7a; color: #e0e0e0; }
        .form-control:focus { background: #0f3460; border-color: #00d4aa; color: #e0e0e0; box-shadow: none; }
        /* .form-select is a genuinely different Bootstrap 5 class from
           .form-control (used for <select> specifically) - every select
           on this page already deliberately uses form-control instead,
           which is why they've always matched; audio-device-select is
           the one exception that used the more "correct" Bootstrap
           class, which meant it fell through to Bootstrap's own default
           (light) select styling with nothing here overriding it. Styled
           to match form-control exactly rather than changing that
           input's own class, in case anything future uses form-select
           deliberately. */
        .form-select { background: #0f3460; border: 1px solid #1e4a7a; color: #e0e0e0; }
        .form-select:focus { background: #0f3460; border-color: #00d4aa; color: #e0e0e0; box-shadow: none; }
        /* Disabled inputs (e.g. the QRZ card's portable-locator field
           while GNSS Automatic mode is driving it) had no override at
           all, so they fell back to the browser's own default disabled
           styling - a light, out-of-place box against this dark theme.
           Keeps the same dark background, dims the text to signal
           "not editable right now" without breaking the theme. */
        .form-control:disabled, .form-select:disabled { background: #0f3460; opacity: 0.55; color: #a8b5c7; }
        /* Tells the browser to render native form-control chrome - the
           time-picker spinner/icon on <input type="time"> (GPIO Tx's
           schedule fields), and any date/datetime-local input - using
           its own built-in dark variant. background/color on the outer
           input don't reach into that native widget chrome at all,
           which is why those specific fields were still showing white
           despite already having the same form-control styling as
           every other input on the page. */
        input[type="time"], input[type="date"], input[type="datetime-local"] { color-scheme: dark; }
        .btn-save { background: #e94560; border-color: #e94560; }
        .btn-save:hover { background: #c73652; border-color: #c73652; }
        .save-status { font-size: 0.85em; min-height: 1.2em; }
        .placeholder-card { opacity: 0.6; }
        .gnss-unavailable { opacity: 0.5; }
        /* Visually masks sensitive fields (API keys, passwords) the same
           way type="password" would, without actually using that type -
           deliberately avoids browsers treating these as login
           credentials to offer saving/autofilling, which type="password"
           triggers regardless of autocomplete="off" (browsers routinely
           ignore that specific override on real password fields).
           -webkit-text-security is Chromium/WebKit-only (Chrome, Safari,
           Edge) - Firefox has no equivalent, so the field there falls
           back to showing plain text rather than being masked at all;
           an acceptable trade-off given the alternative was a genuinely
           broken, unwanted save-password prompt on every visit. */
        .mask-field { -webkit-text-security: disc; }
    </style>
</head>
<body>
<div class="container-fluid py-3">
    <div class="row mb-3">
        <div class="col">
            <h2 class="lynx-title">&#x25B6; LYNX CONFIGURATION</h2>
            <div class="d-flex gap-2">
                <a href="/" class="btn btn-sm btn-outline-light">&#x1F3E0; Receiver</a>
                <a href="/diagnostics" class="btn btn-sm btn-outline-light">&#x1F4CA; Diagnostics</a>
                <a href="/docs" class="btn btn-sm btn-outline-light">&#x1F4D6; API Docs</a>
            </div>
        </div>
    </div>

    <div class="row g-3 align-items-start">

        <div class="col-md-4">
                <div class="card mb-3">
                    <div class="card-header">&#x1F3AC; Video Switching (Bitfocus Companion / GPIO)</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            Switches your video source to this receiver when it has
                            something to show, and away again when it hasn't. Fires a
                            webhook, a GPIO pin, or both. Bitfocus Companion is the
                            usual thing on the other end, but anything that accepts an
                            HTTP request or a contact closure will do - you don't need
                            Companion to use this.
                        </p>
                        <p class="text-muted small">
                            Follows RF <em>and</em> streams: a relayed stream switches
                            the source just as an off-air signal does. To key a
                            transmitter rather than switch a source, see GPIO Tx On/Off
                            below.
                        </p>
                        <div class="form-check form-switch mb-3">
                            <input class="form-check-input" type="checkbox" id="companion-enabled-input">
                            <label class="form-check-label" for="companion-enabled">Enabled</label>
                        </div>
                        <label for="companion-lock-url">Lock URL</label>
                        <input type="text" class="form-control mb-1" id="companion-lock-url-input"
                               placeholder="http://companion-ip:8888/api/...">
                        <label for="companion-lock-settle" class="small text-muted">Settle time (s)</label>
                        <input type="number" step="1" min="0" class="form-control mb-2" id="companion-lock-settle-input">
                        <label for="companion-unlock-url">Unlock URL</label>
                        <input type="text" class="form-control mb-1" id="companion-unlock-url-input"
                               placeholder="http://companion-ip:8888/api/...">
                        <label for="companion-unlock-settle" class="small text-muted">Settle time (s)</label>
                        <input type="number" step="1" min="0" class="form-control" id="companion-unlock-settle-input">
                        <div id="companion-pathfinder-warning" class="alert alert-warning py-2 px-2 small mt-2 mb-0" style="display:none;"></div>
                        <hr>
                        <div class="form-check form-switch mb-2">
                            <input class="form-check-input" type="checkbox" id="companion-gpio-enabled-input">
                            <label class="form-check-label" for="companion-gpio-enabled">
                                Also mirror on a GPIO pin (relay-based switching)
                            </label>
                        </div>
                        <p class="text-muted small mb-2">
                            Follows lock/unlock using the same settle times above - no separate timing.
                        </p>
                        <div class="row g-2">
                            <div class="col-8">
                                <label for="companion-gpio-pin" class="small">Physical pin</label>
                                <select class="form-control" id="companion-gpio-pin-input"></select>
                            </div>
                            <div class="col-4">
                                <label for="companion-gpio-polarity" class="small">Polarity</label>
                                <select class="form-control" id="companion-gpio-polarity-input">
                                    <option value="high">Active high</option>
                                    <option value="low">Active low</option>
                                </select>
                            </div>
                        </div>
                        <div class="mt-3 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveCompanion()">Save Companion settings</button>
                            <span class="save-status" id="companion-save-status"></span>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F50C; GPIO Tx On/Off</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            Keys a transmitter when there is something to send, with
                            long settle times so it isn't cycled by brief gaps, and
                            optional scheduled on-air windows.
                        </p>
                        <p class="text-muted small">
                            This is <em>not</em> the pin for switching a video source -
                            for that use Video Switching above, which has its own pin
                            and much shorter timings.
                        </p>
                        <div class="form-check form-switch mb-3">
                            <input class="form-check-input" type="checkbox" id="gpio-enabled-input">
                            <label class="form-check-label" for="gpio-enabled">Enabled</label>
                        </div>
                        <div class="row g-2 mb-2">
                            <div class="col-8">
                                <label for="gpio-pin">Physical pin</label>
                                <select class="form-control" id="gpio-pin-input"></select>
                            </div>
                            <div class="col-4">
                                <label for="gpio-polarity">Polarity</label>
                                <select class="form-control" id="gpio-polarity-input">
                                    <option value="high">Active high</option>
                                    <option value="low">Active low</option>
                                </select>
                            </div>
                        </div>
                        <div class="row g-2 mb-2">
                            <div class="col-6">
                                <label for="gpio-power-up" class="small">Power-up settle (s)</label>
                                <input type="number" step="1" min="0" class="form-control" id="gpio-power-up-input">
                            </div>
                            <div class="col-6">
                                <label for="gpio-power-down" class="small">Power-down settle (s)</label>
                                <input type="number" step="1" min="0" class="form-control" id="gpio-power-down-input">
                            </div>
                        </div>
                        <p class="text-muted small mb-2">
                            Power-down settle of <strong>0</strong> means never auto power-down once
                            triggered on.
                        </p>
                        <hr>
                        <p class="text-muted small mb-2">
                            Inside a configured schedule window, the pin is forced on immediately
                            (no settling). Outside a window, or with no schedule set for that day
                            type, normal power-up/power-down timing above applies 24 hours a day.
                        </p>
                        <label class="small">Weekday schedule</label>
                        <div class="row g-2 mb-2">
                            <div class="col-6">
                                <input type="time" class="form-control" id="gpio-weekday-start-input">
                            </div>
                            <div class="col-6">
                                <input type="time" class="form-control" id="gpio-weekday-end-input">
                            </div>
                        </div>
                        <div class="form-check mb-2">
                            <input class="form-check-input" type="checkbox" id="gpio-weekday-none-input">
                            <label class="form-check-label small" for="gpio-weekday-none">No schedule (24hr auto)</label>
                        </div>
                        <label class="small">Weekend schedule</label>
                        <div class="row g-2 mb-2">
                            <div class="col-6">
                                <input type="time" class="form-control" id="gpio-weekend-start-input">
                            </div>
                            <div class="col-6">
                                <input type="time" class="form-control" id="gpio-weekend-end-input">
                            </div>
                        </div>
                        <div class="form-check mb-2">
                            <input class="form-check-input" type="checkbox" id="gpio-weekend-none-input">
                            <label class="form-check-label small" for="gpio-weekend-none">No schedule (24hr auto)</label>
                        </div>
                        <hr>
                        <p class="text-muted small mb-2">
                            Optional: also call a URL when Tx turns on and off - for example to
                            start and stop a stream in Companion. Same schedule and settle times
                            as the pin, fired once per change. Use explicit start/stop actions,
                            never a toggle. Works without a transmitter relay fitted.
                        </p>
                        <label for="gpio-on-url">Tx on URL</label>
                        <input type="text" class="form-control mb-2" id="gpio-on-url-input"
                               placeholder="http://companion-ip:8000/api/location/1/3/0/press">
                        <label for="gpio-off-url">Tx off URL</label>
                        <input type="text" class="form-control" id="gpio-off-url-input"
                               placeholder="http://companion-ip:8000/api/location/1/3/1/press">
                        <div class="mt-3 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveGpioTx()">Save GPIO settings</button>
                            <span class="save-status" id="gpio-save-status"></span>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F500; Diversity Source Switching</div>
                    <div class="card-body">
                        <div class="alert alert-warning py-2 small mb-3">
                            Changing these requires restarting the diversity combiner to take effect -
                            it reads these once at startup, not continuously.
                        </div>
                        <p class="text-muted small mb-3">
                            When both tuners are clean, the combiner sticks with whichever source is
                            currently preferred rather than re-deciding every segment. The preferred
                            source only changes when the other tuner's MER has been consistently,
                            meaningfully better for a sustained period - not on a single momentary
                            blip. These two settings control how sustained and how meaningful that has
                            to be.
                        </p>
                        <div class="row g-3">
                            <div class="col-md-6">
                                <label for="div-dwell">Dwell time (seconds)</label>
                                <input type="number" step="0.5" min="0" class="form-control" id="div-dwell-input">
                            </div>
                            <div class="col-md-6">
                                <label for="div-margin">MER margin (dB)</label>
                                <input type="number" step="0.1" min="0" class="form-control" id="div-margin-input">
                            </div>
                        </div>
                        <div class="mt-3 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveDiversity()">Save diversity settings</button>
                            <span class="save-status" id="div-save-status"></span>
                        </div>
                    </div>
                </div>

                <div class="card mb-3">
                    <div class="card-header">&#x1F4AC; Slack</div>
                    <div class="card-body">
                        <div class="form-check form-switch mb-3">
                            <input class="form-check-input" type="checkbox" id="slack-enabled-input">
                            <label class="form-check-label" for="slack-enabled">Enabled</label>
                        </div>
                        <label for="slack-webhook-url">Webhook URL</label>
                        <input type="text" class="form-control mb-2" id="slack-webhook-url-input"
                               placeholder="https://hooks.slack.com/services/...">
                        <label for="slack-settle">Settle time (seconds)</label>
                        <input type="number" step="1" min="0" class="form-control mb-2" id="slack-settle-input">
                        <label for="slack-template">Message template</label>
                        <textarea class="form-control" id="slack-template-input" rows="5"></textarea>
                        <p class="text-muted small mt-2 mb-0">
                            Placeholders: <code>{site_callsign}</code> <code>{site_callsign_lower}</code>
                            <code>{rx_callsign}</code> <code>{mer}</code> <code>{margin}</code>
                            <code>{modcod}</code> <code>{frequency}</code>
                        </p>
                        <div class="mt-3 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveSlack()">Save Slack settings</button>
                            <span class="save-status" id="slack-save-status"></span>
                        </div>
                    </div>
                </div>
        </div>

        <div class="col-md-4">
                <div class="card mb-3">
                <div class="card mb-3">
                    <div class="card-header">&#x1F50A; Audio Output</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            Which device mpv sends audio to. Defaults to HDMI, so sound
                            follows the picture to the television. Left on automatic,
                            a USB audio dongle plugged in for some other purpose can
                            quietly capture the audio instead. The PPM meter follows
                            this setting, so it always reads whatever is actually
                            being sent out.
                        </p>
                        <label class="small text-muted mb-1" for="audio-device-select">Device</label>
                        <select class="form-select form-select-sm mb-2" id="audio-device-select">
                            <option value="hdmi">HDMI (recommended)</option>
                            <option value="auto">Automatic - let mpv choose</option>
                        </select>
                        <div id="audio-device-resolved" class="small text-muted mb-2"></div>
                        <button class="btn btn-save" onclick="saveAudioDevice()">Save Audio settings</button>
                        <span id="audio-save-status" class="save-status ms-2"></span>
                    </div>
                </div>

                    <div class="card-header">&#x1F3AF; PPM Meter Style</div>
                    <div class="card-body">
                        <p class="text-muted small">Applies live within a few seconds - no restart needed.</p>
                        <div class="form-check">
                            <input class="form-check-input" type="radio" name="ppm-style" id="ppm-style-skeleton" value="skeleton">
                            <label class="form-check-label" for="ppm-style-skeleton">
                                Skeleton <span class="text-muted small">- needles and graduations only</span>
                            </label>
                        </div>
                        <div class="form-check mb-2">
                            <input class="form-check-input" type="radio" name="ppm-style" id="ppm-style-full-fat" value="full_fat">
                            <label class="form-check-label" for="ppm-style-full-fat">
                                Full Fat <span class="text-muted small">- with the round meter housing</span>
                            </label>
                        </div>
                        <button class="btn btn-save" onclick="savePpmStyle()">Save PPM style</button>
                        <span id="ppm-style-status" class="save-status ms-2"></span>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F5A5;&#xFE0F; Screen</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            On a Raspberry Pi, Lynx caps the screen at 1080 lines, switching a 4K
                            monitor down when it starts. A 4K screen is more than a Pi can drive while also
                            decoding a live picture &mdash; it causes picture glitches, audio dropouts
                            and a missing overlay. Nothing is lost: DATV video is well below 1080
                            anyway, so a bigger screen buffer only draws more pixels for exactly the
                            same picture. An ultrawide monitor is unaffected. On a ROCK 5T the full 4K
                            output is kept.
                        </p>
                        <input type="hidden" id="max-height-hidden" value="1080">
                        <label class="small text-muted mb-1" for="refresh-hz-select">Refresh rate</label>
                        <select class="form-select form-select-sm mb-2" id="refresh-hz-select">
                            <option value="50">50 Hz &mdash; UK, Europe (25 fps)</option>
                            <option value="60">60 Hz &mdash; North America, Japan (30 fps)</option>
                        </select>
                        <p class="text-muted small mb-2">
                            Applied when Lynx starts, when you save, and when a screen comes back,
                            if the screen offers it. 50 Hz suits 25 fps
                            television: each frame then lasts exactly two refreshes. At 60 Hz a 25 fps
                            picture judders on pans, because frames are held alternately for two
                            refreshes and three. A screen with no mode at the chosen rate is left
                            at its own (a ROCK or Pi 5 asks for a custom mode first).
                        </p>
                        <div class="mt-2 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveScreen()">Save screen settings</button>
                            <span class="save-status" id="screen-save-status"></span>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F4E1; Remote Rx</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            A receiver at another site, sending its picture and tuner status
                            here over the network, so a repeater can have an RF input somewhere
                            it has no antenna. The remote end is a Minitiouner and a Pi Zero 2 W:
                            see slave/README.md in the Lynx repository.
                        </p>
                        <div class="form-check form-switch mb-3">
                            <input class="form-check-input" type="checkbox" id="rs-enabled">
                            <label class="form-check-label" for="rs-enabled">Enabled</label>
                        </div>
                        <div class="row g-2 mb-2">
                            <div class="col-6">
                                <label class="form-label small mb-1" for="rs-status-port">Status port</label>
                                <input type="number" min="1024" max="65535" step="1" class="form-control form-control-sm" id="rs-status-port">
                                <div class="small text-muted mt-1">Not 9997: that is this receiver's own Picotuner.</div>
                            </div>
                            <div class="col-6">
                                <label class="form-label small mb-1" for="rs-srt-port">SRT port</label>
                                <input type="number" min="0" max="65535" step="1" class="form-control form-control-sm" id="rs-srt-port" placeholder="status port − 50">
                                <div class="small text-muted mt-1">Blank: status port minus 50 (<span id="rs-srt-derived">10947</span>). Forward this UDP port for a Remote Rx off-site.</div>
                            </div>
                        </div>
                        <div class="fw-semibold small mt-3 mb-1">Settings sent to the Remote Rx</div>
                        <p class="text-muted small mb-2">
                            Sent in reply to its heartbeat, so no port is needed at its site. It keeps them
                            through a power cut. Needs the key printed when the Remote Rx was installed.
                        </p>
                        <div class="row g-2 mb-2">
                            <div class="col-6">
                                <label class="form-label small mb-1" for="rs-freq">Frequency (kHz)</label>
                                <input type="number" min="0" step="1" class="form-control form-control-sm" id="rs-freq" placeholder="1304000">
                            </div>
                            <div class="col-6">
                                <label class="form-label small mb-1" for="rs-sr">Symbol rate (kS/s)</label>
                                <input type="number" min="0" step="1" class="form-control form-control-sm" id="rs-sr" placeholder="2000">
                            </div>
                            <div class="col-6">
                                <label class="form-label small mb-1" for="rs-name">Name</label>
                                <input type="text" maxlength="40" class="form-control form-control-sm" id="rs-name" placeholder="Remote Rx">
                            </div>
                            <div class="col-6">
                                <label class="form-label small mb-1" for="rs-locator">Locator</label>
                                <input type="text" maxlength="10" class="form-control form-control-sm" id="rs-locator" placeholder="JO01AJ">
                            </div>
                            <div class="col-6">
                                <label class="form-label small mb-1" for="rs-latency">SRT latency (ms)</label>
                                <input type="number" min="20" max="8000" step="10" class="form-control form-control-sm" id="rs-latency" placeholder="300">
                                <div class="small text-muted mt-1">How long SRT may spend recovering lost packets. Blank leaves the Remote Rx's own setting alone. Raise it (1000) for a site on Wi-Fi or a poor link: the cost is that much extra delay.</div>
                            </div>
                            <div class="col-12">
                                <label class="form-label small mb-1" for="rs-hosts">Receivers, in order</label>
                                <input type="text" maxlength="200" class="form-control form-control-sm" id="rs-hosts" placeholder="gb3oo.example.net, 192.168.70.71">
                                <div class="small text-muted mt-1">Where the Remote Rx sends its pictures: up to three names or addresses. It uses the first one that is answering and comes back up the list when a better one has answered for 30 s. The address it was installed with always stays on the end, so a mistake here cannot strand it. Blank leaves its own list alone. Every receiver listed needs this version of Lynx. SRT only.</div>
                            </div>
                            <div class="col-12">
                                <label class="form-label small mb-1" for="rs-key">Key</label>
                                <input type="password" autocomplete="off" class="form-control form-control-sm" id="rs-key" placeholder="from the Remote Rx's install">
                            </div>
                        </div>
                        <div id="rs-warning" class="alert alert-warning py-2 px-2 small mb-2" style="display:none;"></div>
                        <button class="btn btn-save" onclick="saveRemoteSource()">Save Remote Rx settings</button>
                        <span id="rs-status" class="save-status ms-2"></span>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F50C; USB Minitiouner</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            A Minitiouner plugged into this receiver's own USB. It gets its own panel,
                            separate from the Picotuner and from any Remote Rx. Not a diversity input:
                            diversity stays with the Picotuner pair. Install it once on this receiver
                            with <code>~/lynx/slave/install.sh --local</code>; there is no port or key to enter.
                        </p>
                        <div class="form-check form-switch mb-3">
                            <input class="form-check-input" type="checkbox" id="lm-enabled">
                            <label class="form-check-label" for="lm-enabled">Enabled</label>
                        </div>
                        <div class="row g-2 mb-2">
                            <div class="col-6">
                                <label class="form-label small mb-1" for="lm-freq">Frequency (kHz)</label>
                                <input type="number" min="0" step="1" class="form-control form-control-sm" id="lm-freq" placeholder="1249000">
                            </div>
                            <div class="col-6">
                                <label class="form-label small mb-1" for="lm-sr">Symbol rate (kS/s)</label>
                                <input type="number" min="0" step="1" class="form-control form-control-sm" id="lm-sr" placeholder="1500">
                            </div>
                            <div class="col-12">
                                <label class="form-label small mb-1" for="lm-name">Name</label>
                                <input type="text" maxlength="40" class="form-control form-control-sm" id="lm-name" placeholder="USB Minitiouner">
                            </div>
                        </div>
                        <button class="btn btn-save" onclick="saveLocalMinitiouner()">Save USB Minitiouner settings</button>
                        <span id="lm-status" class="save-status ms-2"></span>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F5FA;&#xFE0F; Pathfinder</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            Shows a full-screen map after a station stops transmitting -
                            where they were, the path back here, and the signal figures
                            from the contact. Needs the QRZ.com lookup below configured,
                            since the station's position comes from their QRZ locator.
                        </p>
                        <div class="form-check form-switch mb-3">
                            <input class="form-check-input" type="checkbox" id="pf-enabled">
                            <label class="form-check-label" for="pf-enabled">Enabled</label>
                        </div>
                        <div class="row g-2 mb-2">
                            <div class="col-6">
                                <label class="form-label small mb-1" for="pf-delay">Delay (s)</label>
                                <input type="number" min="0" max="300" step="1" class="form-control form-control-sm" id="pf-delay">
                                <div class="small text-muted mt-1">Quiet gap after unlock</div>
                            </div>
                            <div class="col-6">
                                <label class="form-label small mb-1" for="pf-duration">Duration (s)</label>
                                <input type="number" min="1" max="300" step="1" class="form-control form-control-sm" id="pf-duration">
                                <div class="small text-muted mt-1">How long it stays up</div>
                            </div>
                        </div>
                        <div id="pf-window" class="text-muted small mb-2"></div>
                        <div id="pf-warning" class="alert alert-warning py-2 px-2 small mb-2" style="display:none;"></div>
                        <div class="text-muted small mb-2">
                            At a repeater, also check your controller's own hang/tail timer -
                            Lynx can't see that, and it will cut the transmitter regardless
                            of anything set here.
                        </div>
                        <button class="btn btn-save" onclick="savePathfinder()">Save Pathfinder settings</button>
                        <span id="pf-status" class="save-status ms-2"></span>
                        <hr class="my-3">
                        <div class="fw-semibold small mb-1">Lynx Bar and on-screen display</div>
                        <p class="text-muted small mb-2">
                            Their timeouts are on the receiver page now, each beside its
                            own button, since they are set at the same moment the buttons
                            are pressed. Set both to Off there for a clean picture at home.
                        </p>
                        <hr class="my-3">
                        <div class="fw-semibold small mb-1">Switch placeholder card</div>
                        <div class="form-check form-switch mb-2">
                            <input class="form-check-input" type="checkbox" id="pf-placeholder"
                                   onchange="savePathfinder('pf-placeholder-status')">
                            <label class="form-check-label small" for="pf-placeholder">Show a card when there is no
                                Pathfinder map (off: plain black, no card and no caption; the maps themselves
                                are unaffected). Saved as soon as you change it; takes effect after a restart.</label>
                            <span id="pf-placeholder-status" class="save-status ms-2"></span>
                        </div>
                        <p class="text-muted small mb-2">
                            Shown full-screen during a Nona-Watch source change when there is
                            no Pathfinder map to show &mdash; a stream, or a station with no
                            QRZ locator. Your own test card, club logo or holding slide.
                            PNG, JPEG, GIF or WebP; 1920&times;1080 fits the picture exactly,
                            anything else is scaled to fill. Takes effect within a couple of
                            seconds, with no restart, and is kept outside the repository so
                            updates never overwrite it.
                        </p>
                        <div id="tc-current" class="text-muted small mb-2">Checking...</div>
                        <div class="d-flex align-items-center gap-2 flex-wrap">
                            <input type="file" class="form-control form-control-sm" id="tc-file"
                                   accept="image/png,image/jpeg,image/gif,image/webp" style="max-width:20rem;">
                            <button class="btn btn-save" onclick="uploadTestcard()">Upload</button>
                            <button class="btn btn-outline-secondary btn-sm" onclick="removeTestcard()">Use the shipped card</button>
                            <span id="tc-status" class="save-status"></span>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F4D6; QRZ.com Logbook</div>
                    <div class="card-body">
                        <div class="form-check form-switch mb-3">
                            <input class="form-check-input" type="checkbox" id="qrz-enabled-input">
                            <label class="form-check-label" for="qrz-enabled">Enabled</label>
                        </div>
                        <label for="qrz-api-key">API key</label>
                        <div class="input-group mb-2">
                            <input type="text" class="form-control mask-field" id="qrz-api-key-input"
                                   autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false"
                                   placeholder="Your QRZ Logbook API key">
                            <button class="btn btn-outline-secondary reveal-btn" type="button" tabindex="-1"
                                    data-reveal-target="qrz-api-key-input" title="Hold to reveal">&#x1F441;&#xFE0F;</button>
                        </div>
                        <div class="row g-2">
                            <div class="col-6">
                                <label for="qrz-settle">Settle time (s)</label>
                                <input type="number" step="1" min="0" class="form-control" id="qrz-settle-input">
                            </div>
                            <div class="col-6">
                                <label for="qrz-suppress">Suppress (min)</label>
                                <input type="number" step="1" min="0" class="form-control" id="qrz-suppress-input">
                            </div>
                        </div>
                        <label for="qrz-portable-locator" class="mt-2">Portable locator (this receiver's own position)</label>
                        <input type="text" class="form-control" id="qrz-portable-locator-input"
                               placeholder="e.g. IO91VG - leave blank for normal operation">
                        <p class="text-muted small mt-2 mb-0">
                            Settle time: delay after lock before logging, so the callsign has time to
                            decode. Suppress: don't log the same callsign again within this many minutes.
                            Portable locator: set this when Lynx itself is operating away from its
                            normal, registered site - it's attached to every logged contact as Lynx's
                            own current position (ADIF MY_GRIDSQUARE), so QRZ's distance/bearing figures
                            are correct for wherever Lynx actually is right now, not its usual fixed
                            site. It does not touch the worked station's own locator, which QRZ
                            continues to derive from their profile as normal. Clear it (empty + save)
                            once the portable session ends. See GNSS Portable Locator below to populate
                            this automatically from a GPS receiver instead of typing it by hand.
                        </p>
                        <hr class="my-3">
                        <p class="text-muted small mb-2">
                            <strong>Callsign lookup</strong> (used to add a station's first name to
                            Nona-Watch's "someone else wants in" notification) uses QRZ's separate XML
                            Data API - a genuinely different login to the Logbook API key above, since
                            it authenticates with your normal QRZ username/password rather than an API
                            key. Requires an XML-subscriber-level QRZ account.
                        </p>
                        <div class="row g-2 mb-2">
                            <div class="col-6">
                                <label for="qrz-lookup-username">QRZ username</label>
                                <input type="text" class="form-control" id="qrz-lookup-username-input"
                                       autocomplete="off"
                                       placeholder="Your QRZ.com login">
                            </div>
                            <div class="col-6">
                                <label for="qrz-lookup-password">QRZ password</label>
                                <div class="input-group">
                                    <input type="text" class="form-control mask-field" id="qrz-lookup-password-input"
                                           autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false"
                                           placeholder="Your QRZ.com password">
                                    <button class="btn btn-outline-secondary reveal-btn" type="button" tabindex="-1"
                                            data-reveal-target="qrz-lookup-password-input" title="Hold to reveal">&#x1F441;&#xFE0F;</button>
                                </div>
                            </div>
                        </div>
                        <div class="form-check form-switch">
                            <input class="form-check-input" type="checkbox" id="qrz-lookup-notif-input">
                            <label class="form-check-label" for="qrz-lookup-notif">
                                Add looked-up name to Nona-Watch's waiting-station notification
                            </label>
                        </div>
                        <div class="mt-3 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveQrz()">Save QRZ settings</button>
                            <span class="save-status" id="qrz-save-status"></span>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                <div class="card mb-3">
                    <div class="card-header">&#x1F4C8; Auto-Squeak &mdash; audio measurement</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            Listens for a Lindos test sequence on the received audio and puts a
                            measurement card on screen after each pass: level against alignment,
                            channel balance, frequency response, noise, separation and distortion.
                            Nothing to send from here &mdash; whoever transmits the sequence provides
                            the signal, and Lindos publish the standard sequences as WAV files, so
                            no test equipment is needed at either end. On by default: it stays idle
                            until a sequence actually arrives.
                        </p>
                        <div class="form-check form-switch mb-2">
                            <input class="form-check-input" type="checkbox" id="squeak-enabled-input">
                            <label class="form-check-label" for="squeak-enabled-input">
                                Measure the audio path when a test sequence is received
                            </label>
                        </div>
                        <label class="small text-muted mb-1" for="squeak-source-select">Listen on</label>
                        <select class="form-select form-select-sm mb-2" id="squeak-source-select"></select>
                        <p class="text-muted small mb-2">
                            Automatic follows whatever output is selected above, so it keeps working
                            if that is changed. Only pick a specific monitor to override this.
                        </p>
                        <label class="small text-muted mb-1" for="squeak-hold-input">Card on screen for (seconds)</label>
                        <input type="number" min="10" max="300" step="5"
                               class="form-control mb-2" id="squeak-hold-input">
                        <p class="text-muted small mb-2">
                            Worth matching to the gap between passes in the test file, so the previous
                            result is still visible while an adjustment is being made. The card is drawn
                            over the picture, and takes precedence over a Pathfinder map &mdash; the map
                            waits its turn rather than being lost.
                        </p>
                        <div class="mt-2 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveSqueak()">Save Auto-Squeak settings</button>
                            <span class="save-status" id="squeak-save-status"></span>
                        </div>
                    </div>
                </div>

                </div>
        </div>

        <div class="col-md-4">
                <div class="card mb-3">
                    <div class="card-header">&#x1F6E1;&#xFE0F; Hard-Freeze Recovery</div>
                    <div class="card-body">
                        <p class="text-muted small mb-3">
                            Applies immediately, no restart needed - these are read fresh on every check.
                            After enough restarts in quick succession, further attempts pause for a
                            cooldown - but resume early the moment the combiner's own output confirms
                            it's genuinely been clean for long enough, rather than always waiting out
                            the full cooldown regardless.
                        </p>
                        <div class="form-check form-switch mb-3">
                            <input class="form-check-input" type="checkbox" id="breaker-enabled-input">
                            <label class="form-check-label" for="breaker-enabled">Enabled</label>
                        </div>
                        <div class="row g-2">
                            <div class="col-6">
                                <label for="breaker-threshold" class="small">Trip after this many restarts</label>
                                <input type="number" step="1" min="1" class="form-control" id="breaker-threshold-input">
                            </div>
                            <div class="col-6">
                                <label for="breaker-window" class="small">...within this many seconds</label>
                                <input type="number" step="10" min="1" class="form-control" id="breaker-window-input">
                            </div>
                            <div class="col-6">
                                <label for="breaker-cooldown" class="small">Max cooldown (s)</label>
                                <input type="number" step="10" min="0" class="form-control" id="breaker-cooldown-input">
                            </div>
                            <div class="col-6">
                                <label for="breaker-clean" class="small">Required clean time (s)</label>
                                <input type="number" step="0.5" min="0" class="form-control" id="breaker-clean-input">
                            </div>
                            <div class="col-12">
                                <label for="breaker-retry-interval" class="small">Min. seconds between early retries</label>
                                <input type="number" step="0.5" min="0" class="form-control" id="breaker-retry-interval-input">
                            </div>
                        </div>
                        <div class="mt-3 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveBreaker()">Save recovery settings</button>
                            <span class="save-status" id="breaker-save-status"></span>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F4E1; Picotuner Network Settings</div>
                    <div class="card-body">
                        <div class="alert alert-warning py-2 small mb-3">
                            Changing these requires a restart of Lynx to take effect safely - background
                            monitoring threads read these once at startup.
                        </div>
                        <div class="row g-3">
                            <div class="col-md-6">
                                <label for="pt-host">Picotuner IP address</label>
                                <input type="text" class="form-control" id="pt-host-input">
                            </div>
                            <div class="col-md-3">
                                <label for="pt-status-port">Status port</label>
                                <input type="number" class="form-control" id="pt-status-port-input">
                            </div>
                            <div class="col-md-3"></div>
                            <div class="col-md-3">
                                <label for="pt-cmd-port">Cmd port (A)</label>
                                <input type="number" class="form-control" id="pt-cmd-port-input">
                            </div>
                            <div class="col-md-3">
                                <label for="pt-ts-port">TS port (A)</label>
                                <input type="number" class="form-control" id="pt-ts-port-input">
                            </div>
                            <div class="col-md-3">
                                <label for="pt-cmd-port-b">Cmd port (B)</label>
                                <input type="number" class="form-control" id="pt-cmd-port-b-input">
                            </div>
                            <div class="col-md-3">
                                <label for="pt-ts-port-b">TS port (B)</label>
                                <input type="number" class="form-control" id="pt-ts-port-b-input">
                            </div>
                            <div class="col-md-6">
                                <label for="pt-receivers">Receivers</label>
                                <select class="form-select" id="pt-receivers-input">
                                    <option value="share">Share with other devices</option>
                                    <option value="protect">Protect (repeater)</option>
                                </select>
                            </div>
                            <div class="col-12">
                                <p class="text-muted small mb-0">
                                    Share: another device (an iPhone or Apple TV, say) may take a
                                    receiver this Lynx is using; Lynx takes it back when that device has
                                    finished. Protect: a receiver Lynx is using is always taken straight
                                    back, about 10 s later. Use Protect on a repeater. Takes effect on Save,
                                    with no restart.
                                </p>
                            </div>
                        </div>
                        <div class="mt-3 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="savePicotuner()">Save Picotuner settings</button>
                            <span class="save-status" id="pt-save-status"></span>
                        </div>
                    </div>
                </div>

                <div class="card mb-3">
                    <div class="card-header">&#x1F50D; Discovered on this network</div>
                    <div class="card-body">
                        <p class="text-muted small">Any Picotuner currently broadcasting nearby, not just the
                            one configured above - click "Use" to fill in its IP address directly, rather
                            than finding it by hand.</p>
                        <div id="discovered-picotuners-list">
                            <p class="text-muted small">Checking...</p>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F4FA; HDHomeRun Tuners</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            SiliconDust HDHomeRuns on the network: DVB-T/T2/C
                            boxes, and ATSC boxes. Found automatically on the
                            same subnet, and each tune goes to a box that can
                            receive it. Name them here if you like.
                        </p>
                        <div class="alert alert-warning py-2 small mb-3">
                            Auto-discovery is a broadcast, so it does not cross
                            a router. A tuner on another subnet - at a repeater
                            site, say - works perfectly once its address is
                            given here, but will never be found on its own.
                        </div>
                        <label class="small">Discovered</label>
                        <div class="mb-3">
                            <span class="status-value" id="hdhr-discovered">-</span>
                        </div>
                        <label class="small">Address (optional)</label>
                        <input type="text" class="form-control mb-2"
                               id="hdhr-address-input"
                               placeholder="e.g. 10.20.30.40">
                        <p class="text-muted small">
                            Leave empty unless the tuner is on another subnet.
                            An address given here is asked directly rather than
                            broadcast for, and is used in addition to anything
                            discovered locally.
                        </p>
                        <div class="mt-3 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveHdhr()">Save HDHomeRun settings</button>
                            <span class="save-status" id="hdhr-status"></span>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F3E0; Site Information</div>
                    <div class="card-body">
                        <div class="row g-3">
                            <div class="col-md-6">
                                <label for="site-name">Receiver name</label>
                                <input type="text" class="form-control" id="site-name-input">
                            </div>
                            <div class="col-md-6">
                                <label for="site-callsign">Callsign</label>
                                <input type="text" class="form-control" id="site-callsign-input">
                            </div>
                            <div class="col-md-6">
                                <label for="site-location">Location</label>
                                <input type="text" class="form-control" id="site-location-input">
                            </div>
                            <div class="col-md-6">
                                <label for="site-locator">Locator</label>
                                <input type="text" class="form-control" id="site-locator-input">
                            </div>
                        </div>
                        <div class="mt-3 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveSite()">Save site info</button>
                            <span class="save-status" id="site-save-status"></span>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F9EA; Update Channel</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            Stable is the recommended channel for everyday/repeater use -
                            known-working releases only. Beta tracks newer, less-tested code
                            for anyone who wants to try new features early, mirroring how
                            BATC Portsdown offers its own beta channel. Switchable back to
                            Stable at any time.
                        </p>
                        <div class="form-check">
                            <input class="form-check-input" type="radio" name="update-channel"
                                   id="channel-stable" value="stable" onchange="onChannelRadioChange()">
                            <label class="form-check-label" for="channel-stable">
                                <strong>Stable</strong>
                                <span class="text-muted small">- recommended</span>
                            </label>
                        </div>
                        <div class="form-check mb-2">
                            <input class="form-check-input" type="radio" name="update-channel"
                                   id="channel-beta" value="beta" onchange="onChannelRadioChange()">
                            <label class="form-check-label" for="channel-beta">
                                <strong>Beta</strong>
                                <span class="text-muted small">- newer, experimental code</span>
                            </label>
                        </div>
                        <div id="beta-warning" class="alert alert-warning py-2 px-3 small mb-2" style="display:none;">
                            &#x26A0;&#xFE0F; <strong>Beta channel:</strong> newer code that hasn't
                            been as thoroughly tested - may be less stable, and could contain
                            bugs not yet caught. Not recommended for an unattended repeater
                            without someone available to fix issues if something goes wrong.
                        </div>
                        <div class="mt-2 d-flex align-items-center gap-2">
                            <button class="btn btn-outline-warning btn-sm" onclick="switchUpdateChannel()">Switch Channel</button>
                            <span class="save-status" id="channel-save-status"></span>
                        </div>
                    </div>
                </div>
                <div class="card mb-3">
                    <div class="card-header">&#x1F4F6; WiFi</div>
                    <div class="card-body">
                        <p class="text-muted small" style="color:#d98a1e !important">
                            &#x26A0;&#xFE0F; WiFi is not recommended for this receiver, especially
                            with more than one saved network - a roaming/reconnect event can
                            land on a different subnet and silently break the
                            Picotuner/Knobler's local discovery. Wired Ethernet is strongly
                            preferred. If WiFi must be used, power-save is now disabled
                            automatically at startup.
                        </p>
                        <p class="text-muted small">
                            WARNING: if this Pi is only reachable over WiFi right now,
                            disabling it will cut off Web UI access until it's re-enabled
                            locally or via SSH (<code>sudo rfkill unblock wifi</code>).
                        </p>
                        <div class="d-flex align-items-center gap-2">
                            <button class="btn btn-outline-danger btn-sm" onclick="killWifi()">Disable WiFi</button>
                            <button class="btn btn-outline-light btn-sm" onclick="restoreWifi()">Re-enable WiFi</button>
                            <span class="save-status" id="wifi-status"></span>
                        </div>
                    </div>
                </div>

                <div class="card mb-3">
                    <div class="card-header">&#x1F4E1; QuickLynx Spectrum Tuner</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            Serves QuickLynx from this receiver: the QO-100 wideband
                            spectrum, with click-to-tune straight into Lynx. Served
                            from here it needs no address configuring and can be
                            opened from any device on your network.
                        </p>
                        <div class="form-check form-switch mb-2">
                            <input class="form-check-input" type="checkbox" id="quicklynx-enabled">
                            <label class="form-check-label" for="quicklynx-enabled">Enabled</label>
                        </div>
                        <div class="small text-muted mb-2">
                            Off by default. Needs internet access for the spectrum feed
                            and the chat pane, so it is opt-in rather than something a
                            repeater carries unasked.
                        </div>
                        <button class="btn btn-save" onclick="saveQuickLynx()">Save QuickLynx settings</button>
                        <span id="quicklynx-status" class="save-status ms-2"></span>
                    </div>
                </div>
                    <div class="card mb-3">
                    <div class="card-header">&#x1F6F0;&#xFE0F; GNSS Portable Locator</div>
                    <div class="card-body">
                        <p class="text-muted small">
                            Reads a Waveshare L76K HAT on /dev/ttyAMA0 and, once a fix has held
                            steady in the same 6-character square for 30 seconds, writes it straight
                            into the "Portable locator" field above - the same field an operator
                            would otherwise type by hand, attached to every logged contact as this
                            receiver's own current position. A fixed repeater site simply doesn't
                            have the HAT fitted, so this fails quietly and does nothing there.
                            Configures the module for GPS + BeiDou + GLONASS (plus QZSS, always on
                            regardless) on each connect - every constellation the L76K can actually
                            use, for the widest satellite visibility.
                        </p>
                        <div class="form-check">
                            <input class="form-check-input" type="radio" name="gnss-mode"
                                   id="gnss-mode-manual" value="manual" onchange="onGnssModeChange()">
                            <label class="form-check-label" for="gnss-mode-manual">
                                <strong>Manual</strong>
                                <span class="text-muted small">- the typed value above is authoritative; GPS is only shown</span>
                            </label>
                        </div>
                        <div id="gnss-no-module-warning" class="alert alert-warning py-1 px-2 small mb-2" style="display:none;">
                            &#x26A0;&#xFE0F; No GNSS module detected on /dev/ttyAMA0. Automatic is greyed
                            out below until one responds - Manual above is unaffected either way, and
                            un-greys live, no reload, the moment a fitted HAT starts answering.
                        </div>
                        <div id="gnss-hw-dependent">
                        <div class="form-check mb-2">
                            <input class="form-check-input" type="radio" name="gnss-mode"
                                   id="gnss-mode-automatic" value="automatic" onchange="onGnssModeChange()">
                            <label class="form-check-label" for="gnss-mode-automatic">
                                <strong>Automatic</strong>
                                <span class="text-muted small">- GPS drives the locator on every confirmed fix (default)</span>
                            </label>
                        </div>
                        <hr class="my-2">
                        <div class="form-check form-switch mb-2">
                            <input class="form-check-input" type="checkbox" id="gnss-time-sync-input">
                            <label class="form-check-label" for="gnss-time-sync">
                                Set the clock from GPS when there's no internet
                            </label>
                            <p class="text-muted small mt-1 mb-0">
                                Keeps logged contacts correctly timestamped at a site with no
                                network. Uses the internet as usual whenever it's available.
                            </p>
                        </div>
                        </div>
                        <div id="gnss-status-box" class="small p-2 mb-2" style="background:#0f3460; border-radius:4px;">
                            <div class="d-flex justify-content-between"><span>Receiver</span><span class="status-value" id="gnss-connected">—</span></div>
                            <div class="d-flex justify-content-between"><span>Locator (8-char)</span><span class="status-value" id="gnss-locator-display">—</span></div>
                            <div class="d-flex justify-content-between"><span>Satellites / HDOP</span><span class="status-value" id="gnss-quality">—</span></div>
                            <div class="d-flex justify-content-between"><span>Time sync</span><span class="status-value" id="gnss-time-sync-status">—</span></div>
                            <div class="d-flex justify-content-between"><span>Status</span><span class="status-value" id="gnss-detail">—</span></div>
                        </div>
                        <div class="mt-2 d-flex align-items-center gap-2">
                            <button class="btn btn-save" onclick="saveGnssMode()">Save GNSS mode</button>
                            <span class="save-status" id="gnss-save-status"></span>
                        </div>
                    </div>
                    </div>

        </div>

    </div>

    <div class="row g-3 mt-1">
        <div class="col-12">
            <div class="card mb-3">
                <div class="card-header">&#x1F500; Nona-Watch Sources</div>
                <div class="card-body">
                    <div class="form-check form-switch mb-2">
                        <input class="form-check-input" type="checkbox" id="tw-enabled-input">
                        <label class="form-check-label" for="tw-enabled-input">Nona-Watch enabled</label>
                    </div>
                    <p class="text-muted small">
                        Watches up to nine sources at once: Rx 1, Rx 2, a stream, and six
                        remote receivers. The first to come up is shown and stays until it
                        ends; anybody else brings up a "waiting" message. If several are up
                        when it ends, the order here decides. One station heard by several
                        receivers counts once, and if one loses it, the next carries on.
                        Frequencies are in kHz. Restart Lynx after saving.
                    </p>
                    <div class="row g-3">
                        <div class="col-md-4">
                            <h6 class="mb-2">Rx 1</h6>
                            <div class="form-check form-switch mb-2">
                                <input class="form-check-input" type="checkbox" id="tw-rx1-enabled-input">
                                <label class="form-check-label" for="tw-rx1-enabled">Include Rx1</label>
                            </div>
                            <label for="tw-rx1-freq" class="small">Frequency (kHz)</label>
                            <input type="number" step="1" class="form-control mb-2" id="tw-rx1-freq-input" placeholder="e.g. 437000">
                            <label for="tw-rx1-sr" class="small">Symbol rate (kS/s)</label>
                            <input type="number" step="1" class="form-control mb-2" id="tw-rx1-sr-input" placeholder="e.g. 1000">
                            <label for="tw-rx1-lnb" class="small">Converter LO</label>
                            <select class="form-control mb-2" id="tw-rx1-lnb-input"
                                    onchange="onTwLnbSelectChange('1')">
                                <option value="0">None (direct)</option>
                                <option value="9750000">Ku 9750 MHz (QO-100 std.)</option>
                                <option value="9000000">Ku 9000 MHz (QO-100, 9-10GHz mod. LNB)</option>
                                <option value="10600000">Ku 10600 MHz</option>
                                <option value="10750000">Ku 10750 MHz</option>
                                <option value="5150000">C-band 5150 MHz (3.4 GHz)</option>
                                <option value="929000" data-nodc="1">Icom IC-9700 23cm IF (929 MHz) - plug B only</option>
                                <option value="120000" data-nodc="1">Airspy SpyVerter up-conv. (120 MHz) - plug B only</option>
                                <option value="custom">Custom LO...</option>
                            </select>
                            <input type="number" step="1" class="form-control mb-2" id="tw-rx1-lnb-custom"
                                   placeholder="Converter LO (kHz)" style="display:none">
                            <div class="text-muted small mb-2" style="color:#d98a1e !important">
                                &#x26A0;&#xFE0F; <strong>Using an up-converter or an IF output?
                                Check the PicoTuner's LNB supply jumper first.</strong>
                                Plug A carries 13/18V from the moment the board powers up, long
                                before Lynx is running, so nothing in software can make it safe.
                                A SpyVerter expects 4.2-5.5V on that pin and an IC-9700's IF is
                                an output - either is destroyed by it, once, silently. Remove
                                the jumper for whichever plug it is on, or fit a DC block
                                inline.
                            </div>
                            <label for="tw-rx1-plug" class="small">Plug</label>
                            <select class="form-control mb-2" id="tw-rx1-plug-input"
                                    onchange="onTwLnbSelectChange('1')">
                                <option value="a">A</option>
                                <option value="b">B</option>
                            </select>
                            <label for="tw-rx1-label" class="small">Label</label>
                            <input type="text" class="form-control mb-2" id="tw-rx1-label-input" placeholder="e.g. 70cm Live">
                            <label for="tw-rx1-callsign" class="small">Expected callsign</label>
                            <input type="text" class="form-control" id="tw-rx1-callsign-input" placeholder="e.g. GB3JT">
                        </div>
                        <div class="col-md-4">
                            <h6 class="mb-2">Rx 2</h6>
                            <div class="form-check form-switch mb-2">
                                <input class="form-check-input" type="checkbox" id="tw-rx2-enabled-input">
                                <label class="form-check-label" for="tw-rx2-enabled">Include Rx2</label>
                            </div>
                            <label for="tw-rx2-freq" class="small">Frequency (kHz)</label>
                            <input type="number" step="1" class="form-control mb-2" id="tw-rx2-freq-input" placeholder="e.g. 1249000">
                            <label for="tw-rx2-sr" class="small">Symbol rate (kS/s)</label>
                            <input type="number" step="1" class="form-control mb-2" id="tw-rx2-sr-input" placeholder="e.g. 1000">
                            <label for="tw-rx2-lnb" class="small">Converter LO</label>
                            <select class="form-control mb-2" id="tw-rx2-lnb-input"
                                    onchange="onTwLnbSelectChange('2')">
                                <option value="0">None (direct)</option>
                                <option value="9750000">Ku 9750 MHz (QO-100 std.)</option>
                                <option value="9000000">Ku 9000 MHz (QO-100, 9-10GHz mod. LNB)</option>
                                <option value="10600000">Ku 10600 MHz</option>
                                <option value="10750000">Ku 10750 MHz</option>
                                <option value="5150000">C-band 5150 MHz (3.4 GHz)</option>
                                <option value="929000" data-nodc="1">Icom IC-9700 23cm IF (929 MHz) - plug B only</option>
                                <option value="120000" data-nodc="1">Airspy SpyVerter up-conv. (120 MHz) - plug B only</option>
                                <option value="custom">Custom LO...</option>
                            </select>
                            <input type="number" step="1" class="form-control mb-2" id="tw-rx2-lnb-custom"
                                   placeholder="Converter LO (kHz)" style="display:none">
                            <div class="text-muted small mb-2" style="color:#d98a1e !important">
                                &#x26A0;&#xFE0F; <strong>Using an up-converter or an IF output?
                                Check the PicoTuner's LNB supply jumper first.</strong>
                                Plug A carries 13/18V from the moment the board powers up, long
                                before Lynx is running, so nothing in software can make it safe.
                                A SpyVerter expects 4.2-5.5V on that pin and an IC-9700's IF is
                                an output - either is destroyed by it, once, silently. Remove
                                the jumper for whichever plug it is on, or fit a DC block
                                inline.
                            </div>
                            <label for="tw-rx2-plug" class="small">Plug</label>
                            <select class="form-control mb-2" id="tw-rx2-plug-input"
                                    onchange="onTwLnbSelectChange('2')">
                                <option value="a">A</option>
                                <option value="b" selected>B</option>
                            </select>
                            <label for="tw-rx2-label" class="small">Label</label>
                            <input type="text" class="form-control mb-2" id="tw-rx2-label-input" placeholder="e.g. 23cm Live">
                            <label for="tw-rx2-callsign" class="small">Expected callsign</label>
                            <input type="text" class="form-control" id="tw-rx2-callsign-input" placeholder="e.g. GB3JT">
                        </div>
                        <div class="col-md-4">
                            <h6 class="mb-2">Stream</h6>
                            <div class="form-check form-switch mb-2">
                                <input class="form-check-input" type="checkbox" id="tw-stream-enabled-input">
                                <label class="form-check-label" for="tw-stream-enabled">Include stream</label>
                            </div>
                            <label for="tw-stream-domain" class="small">RTMP domain</label>
                            <input type="text" class="form-control mb-2" id="tw-stream-domain-input" placeholder="e.g. rtmp.batc.org.uk">
                            <label for="tw-stream-app" class="small">App</label>
                            <input type="text" class="form-control mb-2" id="tw-stream-app-input" placeholder="e.g. live">
                            <label for="tw-stream-name" class="small">Stream name</label>
                            <input type="text" class="form-control mb-2" id="tw-stream-name-input" placeholder="e.g. gb3jtinput">
                            <label for="tw-stream-port" class="small">Port</label>
                            <input type="number" step="1" class="form-control mb-2" id="tw-stream-port-input" placeholder="1935">
                            <label for="tw-stream-label" class="small">Label</label>
                            <input type="text" class="form-control mb-2" id="tw-stream-label-input" placeholder="e.g. Live Stream">
                            <label for="tw-stream-waiting-message" class="small">Notification text</label>
                            <input type="text" class="form-control" id="tw-stream-waiting-message-input"
                                   placeholder="Leave blank for the default wording">
                        </div>
                    </div>
                    <hr>
                    <h6 class="mb-1">Remote receivers</h6>
                    <p class="text-muted small mb-2">
                        Members' receivers on the BATC hub. Lynx shows one only while it is on
                        the frequency given here, as its owner can retune it; 0 is any.
                    </p>
                    <div class="form-check form-switch mb-2">
                        <input class="form-check-input" type="checkbox" id="nona-loop-input">
                        <label class="form-check-label" for="nona-loop-input">This Lynx feeds a repeater: never show a receiver that is hearing our own callsign, as that would make a loop</label>
                    </div>
                    <div id="nona-chosen"></div>
                    <div class="d-flex align-items-center gap-2 mt-2">
                        <button type="button" class="btn btn-sm btn-outline-light" onclick="findNona()">Find receivers</button>
                        <span class="small text-muted" id="nona-status" role="status"></span>
                    </div>
                    <div id="nona-found" class="mt-2"></div>
                    <label for="nona-hub-input" class="small mt-2">Hub address (blank: the BATC hub)</label>
                    <input type="text" class="form-control mb-2" id="nona-hub-input" style="max-width:20rem" placeholder="blank: the BATC hub" autocomplete="off">
                    <div class="mt-3 d-flex align-items-center gap-2">
                        <button class="btn btn-save" onclick="saveTriWatch()">Save Nona-Watch sources</button>
                        <span class="save-status" id="tw-save-status"></span>
                    </div>
                </div>
            </div>
        </div>
    </div>

</div>

<script>
// ── Reveal sensitive fields (API keys, passwords) ────────────────
// Click-to-toggle (not hold-to-view - that was tried first and,
// despite passing every isolated event-dispatch test, repeatedly
// didn't work for Justin in practice; a genuinely quick click on a
// hold-only control can reveal-and-immediately-re-hide within
// milliseconds, easy to miss and easy to mistake for "does nothing"
// at all). A plain click is the simplest, most universally-reliable
// interaction there is - identical for mouse and touch, with no
// press-duration timing involved anywhere. Auto-hides after 10s so a
// revealed value still can't be left exposed indefinitely if someone
// walks away - keeping the original camera/shoulder-surfing concern
// addressed without needing a sustained hold to do it. Toggles the
// CSS masking (see .mask-field) directly rather than the input's
// type - these fields are genuinely type="text" throughout,
// deliberately never type="password", so browsers never treat them
// as login credentials to offer saving/autofilling (confirmed as a
// real, reported annoyance when they briefly were: an unwanted
// save-password prompt on every visit, sometimes guessing a
// nonsensical "username" from an unrelated nearby field).
function revealField(id) {
    const el = document.getElementById(id);
    if (el) el.style.webkitTextSecurity = 'none';
}
function hideField(id) {
    const el = document.getElementById(id);
    if (el) el.style.webkitTextSecurity = 'disc';
}
function setupRevealButtons() {
    document.querySelectorAll('.reveal-btn').forEach(btn => {
        const targetId = btn.getAttribute('data-reveal-target');
        let autoHideTimer = null;
        btn.addEventListener('click', () => {
            const el = document.getElementById(targetId);
            if (!el) return;
            const isRevealed = el.style.webkitTextSecurity === 'none';
            clearTimeout(autoHideTimer);
            if (isRevealed) {
                hideField(targetId);
                btn.textContent = '\U0001F441\uFE0F';
            } else {
                revealField(targetId);
                btn.textContent = '\U0001F648';  // visually distinct "currently revealed" state
                autoHideTimer = setTimeout(() => {
                    hideField(targetId);
                    btn.textContent = '\U0001F441\uFE0F';
                }, 10000);
            }
        });
    });
}
setupRevealButtons();

// Tri-Watch's converter selectors. These live on THIS page because the
// Tri-Watch fields do - the Config and Receiver pages are separate
// documents with separate scripts, and a function defined on one is
// simply not there on the other. Defining these alongside the manual
// tune page's equivalents left the calls below throwing
// "setTwLnbLo is not defined", which aborted the rest of the form load
// and left every field after it - the whole stream section - blank.
function twLnbLoKhz(rx) {
    const sel = document.getElementById('tw-rx' + rx + '-lnb-input');
    if (!sel) return 0;
    if (sel.value === 'custom') {
        return parseInt(document.getElementById('tw-rx' + rx + '-lnb-custom').value) || 0;
    }
    return parseInt(sel.value) || 0;
}

function onTwLnbSelectChange(rx) {
    const sel = document.getElementById('tw-rx' + rx + '-lnb-input');
    const custom = document.getElementById('tw-rx' + rx + '-lnb-custom');
    const plugSel = document.getElementById('tw-rx' + rx + '-plug-input');
    if (!sel) return;
    if (custom) custom.style.display = (sel.value === 'custom') ? '' : 'none';

    // Same rule as the manual tune page, plus the plug restriction. Two
    // conditions have to hold before an up-converter or an IF output can
    // be chosen at all:
    //
    //   1. plug B has no voltage generator fitted, and
    //   2. plug B is the plug selected
    //
    // Plug A always carries 13/18V from the moment the board powers up,
    // before Lynx is running, so its own software state is irrelevant -
    // it can never be made safe. Only the absence of a generator, or a
    // DC block, protects the equipment, which is what the warning below
    // the selector says.
    //
    // The rule works in both directions, since it is the COMBINATION
    // that is unsafe: the converters cannot be chosen while plug A is
    // selected, and plug A cannot be chosen while one of them is.
    //
    // A Custom LO is left alone deliberately - it may perfectly well be
    // an unlisted LNB that needs its supply.
    const bAbsent = !!(twLnbPsuState && twLnbPsuState['plug_b'] === 'absent');
    const onPlugA = !!(plugSel && plugSel.value === 'a');
    for (const opt of sel.options) {
        if (opt.dataset && opt.dataset.nodc === '1') {
            opt.disabled = onPlugA || !bAbsent;
            opt.title = onPlugA
                ? 'Not available on plug A: it carries 13/18V LNB supply from the moment the '
                  + 'board powers up, before Lynx starts, and would destroy this equipment. '
                  + 'Select plug B first.'
                : (!bAbsent
                    ? 'Unavailable: a voltage generator is fitted on plug B, or its state is '
                      + 'not yet known. It has to be physically removed before this can be '
                      + 'connected.'
                    : 'Connect to plug B, with the PicoTuner supply jumper removed.');
        }
    }

    const chosen = sel.options[sel.selectedIndex];
    const noDc = !!(chosen && chosen.dataset && chosen.dataset.nodc === '1');
    if (plugSel) {
        for (const opt of plugSel.options) {
            if (opt.value === 'a') {
                opt.disabled = noDc;
                opt.title = noDc
                    ? 'Plug A carries 13/18V from power-up, before Lynx starts. The selected '
                      + 'converter would be destroyed. Use plug B.'
                    : '';
            }
        }
    }
}

let twLnbPsuState = null;

// Read plug B's generator state, so the no-DC converters can be offered
// only where there is none. Plain fetch, as the rest of this page uses -
// api() is defined on the Receiver page, not this one.
async function loadTwLnbPsuState() {
    try {
        const r = await fetch('/api/status');
        const st = await r.json();
        twLnbPsuState = st?.picotuner?.lnb_psu || null;
    } catch (e) {
        // Logged rather than swallowed: a silent failure here disables
        // the presets, which is indistinguishable from a deliberate
        // restriction and very hard to diagnose.
        console.error('could not read LNB PSU state:', e);
        twLnbPsuState = null;
    }
    onTwLnbSelectChange('1');
    onTwLnbSelectChange('2');
}

// Put a stored LO back into the selector, choosing Custom LO for
// anything that is not one of the presets.
function setTwLnbLo(rx, lo) {
    const sel = document.getElementById('tw-rx' + rx + '-lnb-input');
    const custom = document.getElementById('tw-rx' + rx + '-lnb-custom');
    if (!sel) return;
    const v = String(lo || 0);
    if (Array.from(sel.options).some(o => o.value === v)) {
        sel.value = v;
        if (custom) custom.value = '';
    } else {
        sel.value = 'custom';
        if (custom) custom.value = lo;
    }
    onTwLnbSelectChange(rx);
}


async function loadCurrentConfig() {
    try {
        const cfg = await fetch('/api/config').then(r => r.json());
        document.getElementById('site-name-input').value = cfg.site?.name || '';
        document.getElementById('site-callsign-input').value = cfg.site?.callsign || '';
        document.getElementById('site-location-input').value = cfg.site?.location || '';
        document.getElementById('site-locator-input').value = cfg.site?.locator || '';

        const hdhrCfg = cfg.hdhomerun || {};
        const hdhrAddr = document.getElementById('hdhr-address-input');
        if (hdhrAddr) { hdhrAddr.value = hdhrCfg.address || ''; }
        // What was actually found, from the live endpoint rather than
        // the config: the whole point of the field is to cover the case
        // where discovery found nothing, so showing the configured
        // value back as "discovered" would be worse than useless.
        try {
            const hr = await fetch('/api/hdhomerun');
            const hd = await hr.json();
            const el = document.getElementById('hdhr-discovered');
            if (el) {
                const devs = (hd && hd.devices) || [];
                if (!devs.length) {
                    el.textContent = 'none found';
                } else {
                    // One row per box: its name, editable, in ordinary
                    // text, and what it is. Left at the default, a name
                    // saves as no name given. See patch_hdhr_after_atsc3.py.
                    const given = (hdhrCfg.names || {});
                    el.textContent = '';
                    devs.forEach(function (d) {
                        const row = document.createElement('div');
                        row.className = 'mb-2';
                        const inp = document.createElement('input');
                        inp.type = 'text';
                        inp.className = 'form-control form-control-sm';
                        inp.id = 'hdhr-name-' + d.device_id;
                        inp.dataset.def = d.default_name || '';
                        inp.value = given[d.device_id] || d.default_name || d.name || '';
                        const info = document.createElement('div');
                        info.className = 'small text-muted';
                        info.textContent = (d.kind === 'atsc' ? 'ATSC / ATSC 3.0' : 'DVB-T / T2 / C')
                            + ' - ' + d.device_id + ' at ' + (d.address || '?')
                            + (d.online ? '' : ' - offline') + (d.active ? ' - in use' : '');
                        row.appendChild(inp);
                        row.appendChild(info);
                        el.appendChild(row);
                    });
                }
            }
        } catch (e) { /* the card still works without it */ }

        // The first Remote Rx: remote_sources[0] once saved, remote_source
        // on an older config. Every field must come from the same place:
        // saving moves the config to remote_sources and drops
        // remote_source, so reading Enabled from the old key showed it
        // off after a save, and the next save wrote it off for real -
        // the Remote Rx then vanished at the next restart (21 Nov 2026).
        const lm = cfg.local_minitiouner || {};
        document.getElementById('lm-enabled').checked = lm.enabled === true;
        // A value saved before freqBoxToKhz() existed may be 1000 times
        // too big; show it as it was meant so the next Save corrects it.
        const lmKhz = lm.freq_khz > 100000000 ? lm.freq_khz / 1000 : lm.freq_khz;
        document.getElementById('lm-freq').value = lmKhz || '';
        document.getElementById('lm-sr').value = lm.sr || '';
        document.getElementById('lm-name').value = lm.name || '';

        const rs0 = (cfg.remote_sources && cfg.remote_sources[0]) || cfg.remote_source || {};
        document.getElementById('rs-enabled').checked = rs0.enabled === true;
        document.getElementById('rs-status-port').value = rs0.status_port ?? 10997;
        document.getElementById('rs-srt-port').value = rs0.srt_port ? rs0.srt_port : '';
        document.getElementById('rs-freq').value = rs0.freq_khz || '';
        document.getElementById('rs-sr').value = rs0.sr || '';
        document.getElementById('rs-name').value = rs0.name || '';
        document.getElementById('rs-locator').value = rs0.locator || '';
        // Blank, not 300, when unset: blank MEANS "leave the card's own
        // value alone", and showing a default here would turn opening
        // the page and pressing Save into a silent change.
        document.getElementById('rs-latency').value = rs0.srt_latency || '';
        document.getElementById('rs-hosts').value = rs0.hosts || '';
        document.getElementById('rs-key').value = rs0.key || '';
        // The second tuning figure is not the same quantity on both
        // tuners: a Minitiouner takes a symbol rate in kS/s, a Knucker
        // a channel bandwidth in kHz. Labelled "Symbol rate (kS/s)"
        // regardless, the box asks for 333 and means two different
        // things depending on what is plugged in at the far end.
        //
        // Only relabelled once the Remote Rx has actually said what it
        // is. Before that it keeps the Minitiouner wording, which is
        // what every Remote Rx built so far is.
        remoteSrLabel();
        // Remembered so the save can say whether a restart is really
        // needed, rather than mentioning one every time.
        window.__rsPortAtLoad = rs0.status_port ?? 10997;
        updateRemoteSourceWarning();
        document.getElementById('rs-status-port').addEventListener('input', updateRemoteSourceWarning);

        const pf = cfg.pathfinder || {};
        document.getElementById('pf-enabled').checked = pf.enabled !== false;
        document.getElementById('pf-delay').value = pf.delay_secs ?? 2;
        document.getElementById('pf-duration').value = pf.duration_secs ?? 30;
        document.getElementById('pf-placeholder').checked = pf.placeholder_card !== false;
        // ?? not ||, so a stored 0 ("keep it up") survives being read
        // back: 0 is falsy and || would quietly turn it into 15.
        updatePathfinderWarning();
        // Which placeholder card is in place isn't part of the config
        // (it's a file, not a setting), so it's fetched separately.
        refreshTestcard();
        // Re-check whenever any of the four inputs move, so the warning
        // appears the moment a conflict is created rather than only on
        // reload. Bound here (after the values are populated) rather
        // than at page load, so setting the initial values can't itself
        // fire the handler before the config has arrived.
        ['pf-enabled', 'pf-delay', 'pf-duration',
         'companion-unlock-settle-input', 'companion-enabled-input'
        ].forEach(id => {
            const el = document.getElementById(id);
            if (el && !el.dataset.pfBound) {
                el.addEventListener('change', updatePathfinderWarning);
                el.addEventListener('input', updatePathfinderWarning);
                el.dataset.pfBound = '1';
            }
        });

        loadAudioDevices(cfg.display?.audio_device || 'hdmi');

        document.getElementById('refresh-hz-select').value = String(cfg.display?.refresh_hz ?? 50);
        document.getElementById('max-height-hidden').value = String(cfg.display?.max_height ?? 1080);

        const ppmStyle = cfg.display?.ppm_style || 'full_fat';
        document.getElementById(ppmStyle === 'full_fat' ? 'ppm-style-full-fat' : 'ppm-style-skeleton').checked = true;

        const updateChannel = cfg.update?.channel || 'stable';
        document.getElementById(updateChannel === 'beta' ? 'channel-beta' : 'channel-stable').checked = true;
        onChannelRadioChange();

        document.getElementById('pt-host-input').value = cfg.picotuner?.host || '';
        document.getElementById('pt-status-port-input').value = cfg.picotuner?.status_port || '';
        document.getElementById('pt-cmd-port-input').value = cfg.picotuner?.cmd_port || '';
        document.getElementById('pt-ts-port-input').value = cfg.picotuner?.ts_port || '';
        document.getElementById('pt-cmd-port-b-input').value = cfg.picotuner?.cmd_port_b || '';
        document.getElementById('pt-ts-port-b-input').value = cfg.picotuner?.ts_port_b || '';
        document.getElementById('pt-receivers-input').value = cfg.picotuner?.receivers === 'protect' ? 'protect' : 'share';

        document.getElementById('div-dwell-input').value = cfg.diversity?.mer_switch_dwell_secs ?? 10.0;
        document.getElementById('div-margin-input').value = cfg.diversity?.mer_switch_margin_db ?? 1.0;
        document.getElementById('breaker-enabled-input').checked = cfg.diversity?.hard_freeze_breaker_enabled ?? true;
        document.getElementById('breaker-threshold-input').value = cfg.diversity?.hard_freeze_breaker_threshold ?? 5;
        document.getElementById('breaker-window-input').value = cfg.diversity?.hard_freeze_breaker_window_secs ?? 300.0;
        document.getElementById('breaker-cooldown-input').value = cfg.diversity?.hard_freeze_breaker_cooldown_secs ?? 300.0;
        document.getElementById('breaker-clean-input').value = cfg.diversity?.hard_freeze_breaker_required_clean_secs ?? 2.0;
        document.getElementById('breaker-retry-interval-input').value = cfg.diversity?.hard_freeze_breaker_min_retry_interval_secs ?? 5.0;

        const qrz = cfg.notifications?.qrz || {};
        document.getElementById('qrz-enabled-input').checked = qrz.enabled || false;
        document.getElementById('qrz-api-key-input').value = qrz.api_key || '';
        document.getElementById('qrz-settle-input').value = qrz.settle_secs ?? 15;
        document.getElementById('qrz-suppress-input').value = qrz.suppress_mins ?? 60;
        document.getElementById('qrz-portable-locator-input').value = qrz.portable_locator || '';

        // Off unless explicitly on, matching the server-side default.
        // Was "!== false", which showed the box ticked on any config
        // with no squeak section at all - i.e. claiming a feature was
        // running that the server had not started.
        document.getElementById('squeak-enabled-input').checked = (cfg.squeak?.enabled === true);
        document.getElementById('squeak-hold-input').value = cfg.squeak?.hold_secs ?? 45;
        loadSqueakSources();

        const rawGnssMode = cfg.gnss?.mode;
        // Anything other than exactly 'automatic' displays as Manual -
        // covers a genuinely unset config (defaults to automatic,
        // matching the backend) as well as a legacy 'off' value from
        // before that mode was removed, which the backend already
        // treats the same as manual (see _on_gnss_locator_change).
        const gnssMode = (rawGnssMode === undefined || rawGnssMode === 'automatic')
            ? 'automatic' : 'manual';
        document.getElementById('gnss-mode-' + gnssMode).checked = true;
        document.getElementById('gnss-time-sync-input').checked = cfg.gnss?.time_sync ?? true;
        onGnssModeChange();
        document.getElementById('qrz-lookup-username-input').value = qrz.lookup_username || '';
        document.getElementById('qrz-lookup-password-input').value = qrz.lookup_password || '';
        document.getElementById('qrz-lookup-notif-input').checked = qrz.lookup_for_notifications || false;

        const slack = cfg.notifications?.slack || {};
        document.getElementById('slack-enabled-input').checked = slack.enabled || false;
        document.getElementById('slack-webhook-url-input').value = slack.webhook_url || '';
        document.getElementById('slack-settle-input').value = slack.settle_secs ?? 15;
        document.getElementById('slack-template-input').value = slack.message_template || '';

        const comp = cfg.notifications?.companion || {};
        document.getElementById('companion-enabled-input').checked = comp.enabled || false;
        document.getElementById('companion-lock-url-input').value = comp.lock_url || '';
        document.getElementById('companion-lock-settle-input').value = comp.lock_settle_secs ?? 5;
        document.getElementById('companion-unlock-url-input').value = comp.unlock_url || '';
        document.getElementById('companion-unlock-settle-input').value = comp.unlock_settle_secs ?? 5;
        document.getElementById('companion-gpio-enabled-input').checked = comp.gpio_enabled || false;
        document.getElementById('companion-gpio-polarity-input').value = comp.gpio_polarity || 'high';
        await loadGpioPinList(comp.gpio_pin ?? 13, 'companion-gpio-pin-input');

        const gpio = cfg.notifications?.gpio_tx || {};
        document.getElementById('gpio-enabled-input').checked = gpio.enabled || false;
        document.getElementById('gpio-polarity-input').value = gpio.polarity || 'high';
        document.getElementById('gpio-power-up-input').value = gpio.power_up_settle_secs ?? 5;
        document.getElementById('gpio-power-down-input').value = gpio.power_down_settle_secs ?? 900;
        document.getElementById('gpio-on-url-input').value = gpio.on_url || '';
        document.getElementById('gpio-off-url-input').value = gpio.off_url || '';
        setScheduleFields('weekday', gpio.schedule_weekday_start, gpio.schedule_weekday_end);
        setScheduleFields('weekend', gpio.schedule_weekend_start, gpio.schedule_weekend_end);

        // Pin dropdown is built dynamically (see loadGpioPinList) - set
        // its value once populated, defaulting sensibly if unset.
        await loadGpioPinList(gpio.pin ?? 11);

        // Tri-Watch: sources is a list (any mix of Rx1/Rx2/stream, in
        // any order) rather than fixed fields, so each is found by
        // type/rcv rather than assumed to be at a fixed index.
        const tw = cfg.tri_watch || {};
        const twSources = tw.sources || [];
        const twRx1 = twSources.find(s => s.type === 'rf' && s.rcv === 1 && s.enabled !== false);
        const twRx2 = twSources.find(s => s.type === 'rf' && s.rcv === 2 && s.enabled !== false);
        const twStream = twSources.find(s => s.type === 'stream' && s.enabled !== false);

        document.getElementById('tw-enabled-input').checked = tw.enabled || false;

        document.getElementById('tw-rx1-enabled-input').checked = !!twRx1;
        document.getElementById('tw-rx1-freq-input').value = twRx1?.freq ?? '';
        document.getElementById('tw-rx1-sr-input').value = twRx1?.sr ?? '';
        setTwLnbLo('1', twRx1?.lnb_lo_khz ?? 0);
        document.getElementById('tw-rx1-plug-input').value = twRx1?.fplug || 'a';
        document.getElementById('tw-rx1-label-input').value = twRx1?.label || '';
        document.getElementById('tw-rx1-callsign-input').value = twRx1?.callsign || '';

        document.getElementById('tw-rx2-enabled-input').checked = !!twRx2;
        document.getElementById('tw-rx2-freq-input').value = twRx2?.freq ?? '';
        document.getElementById('tw-rx2-sr-input').value = twRx2?.sr ?? '';
        setTwLnbLo('2', twRx2?.lnb_lo_khz ?? 0);
        document.getElementById('tw-rx2-plug-input').value = twRx2?.fplug || 'b';
        document.getElementById('tw-rx2-label-input').value = twRx2?.label || '';
        document.getElementById('tw-rx2-callsign-input').value = twRx2?.callsign || '';

        document.getElementById('tw-stream-enabled-input').checked = !!twStream;
        document.getElementById('tw-stream-domain-input').value = twStream?.domain || '';
        document.getElementById('tw-stream-app-input').value = twStream?.app || '';
        document.getElementById('tw-stream-name-input').value = twStream?.streamname || '';
        document.getElementById('tw-stream-port-input').value = twStream?.port ?? 1935;
        document.getElementById('tw-stream-label-input').value = twStream?.label || '';
        document.getElementById('tw-stream-waiting-message-input').value = twStream?.waiting_message || '';

        nonaChosen = twSources.filter(s => s.type === 'remote' && s.enabled !== false)
            .map(s => ({name: s.name, freq: s.freq || 0, label: s.label || ''}));
        document.getElementById('nona-hub-input').value = tw.hub || '';
        document.getElementById('nona-loop-input').checked = tw.loop_guard ?? /^GB[37]/i.test(cfg.site?.callsign || '');
        drawNona();
    } catch (e) {
        console.error('Failed to load config', e);
    }
}

function setScheduleFields(prefix, start, end) {
    const noSchedule = !start || !end;
    document.getElementById(`gpio-${prefix}-none-input`).checked = noSchedule;
    document.getElementById(`gpio-${prefix}-start-input`).value = start || '';
    document.getElementById(`gpio-${prefix}-end-input`).value = end || '';
    document.getElementById(`gpio-${prefix}-start-input`).disabled = noSchedule;
    document.getElementById(`gpio-${prefix}-end-input`).disabled = noSchedule;
}

function getScheduleFields(prefix) {
    if (document.getElementById(`gpio-${prefix}-none-input`).checked) {
        return {start: '', end: ''};
    }
    return {
        start: document.getElementById(`gpio-${prefix}-start-input`).value || '',
        end: document.getElementById(`gpio-${prefix}-end-input`).value || '',
    };
}

let _gpioPinListCache = null;
async function loadGpioPinList(selectedPin, elementId = 'gpio-pin-input') {
    try {
        const pins = _gpioPinListCache || await fetch('/api/notifications/gpio-pins').then(r => r.json());
        _gpioPinListCache = pins;
        const select = document.getElementById(elementId);
        select.innerHTML = pins.map(p =>
            `<option value="${p.pin}" ${p.pin === selectedPin ? 'selected' : ''}>${p.label}</option>`
        ).join('');
    } catch (e) {
        console.error('Failed to load GPIO pin list', e);
    }
}

// "No schedule" checkboxes disable/enable their paired time inputs live
for (const prefix of ['weekday', 'weekend']) {
    document.addEventListener('DOMContentLoaded', () => {
        const cb = document.getElementById(`gpio-${prefix}-none-input`);
        if (cb) {
            cb.addEventListener('change', () => {
                document.getElementById(`gpio-${prefix}-start-input`).disabled = cb.checked;
                document.getElementById(`gpio-${prefix}-end-input`).disabled = cb.checked;
            });
        }
    });
}

async function saveSite() {
    const statusEl = document.getElementById('site-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = {
            site: {
                name: document.getElementById('site-name-input').value,
                callsign: document.getElementById('site-callsign-input').value,
                location: document.getElementById('site-location-input').value,
                locator: document.getElementById('site-locator-input').value,
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - applied immediately.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

function onChannelRadioChange() {
    const selected = document.querySelector('input[name="update-channel"]:checked')?.value;
    document.getElementById('beta-warning').style.display = (selected === 'beta') ? 'block' : 'none';
}

async function switchUpdateChannel() {
    const statusEl = document.getElementById('channel-save-status');
    const selected = document.querySelector('input[name="update-channel"]:checked')?.value;
    if (!selected) return;

    try {
        const current = await fetch('/api/update/status').then(r => r.json());
        if ((current.channel || 'stable') === selected) {
            statusEl.textContent = 'Already on this channel.';
            statusEl.className = 'save-status text-muted';
            return;
        }
    } catch (e) { /* if this check fails, fall through and let the switch itself report any real problem */ }

    const warning = selected === 'beta'
        ? 'Switch to the Beta channel? This pulls newer, less-tested code and reboots the Pi. ' +
          'You can switch back to Stable at any time.'
        : 'Switch back to the Stable channel? This pulls the known-working release and reboots the Pi.';
    if (!confirm(warning)) return;

    statusEl.textContent = 'Switching...';
    statusEl.className = 'save-status text-muted';
    try {
        const r = await fetch('/api/update/channel', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({channel: selected})
        });
        const result = await r.json();
        if (!r.ok) {
            statusEl.textContent = 'Failed: ' + (result.detail || 'unknown error');
            statusEl.className = 'save-status text-danger';
            return;
        }
        statusEl.textContent = 'Switched - rebooting the Pi now, back in about a minute.';
        statusEl.className = 'save-status text-warning';
    } catch (e) {
        // The server may already be going down as part of the reboot by
        // the time this resolves - not itself a sign anything went wrong.
        statusEl.textContent = 'Switched - rebooting the Pi now, back in about a minute.';
        statusEl.className = 'save-status text-warning';
    }
}

async function killWifi() {
    const statusEl = document.getElementById('wifi-status');
    if (!confirm('Disable WiFi now? If this Pi is only reachable over WiFi, you will lose ' +
                 'Web UI access immediately until it is re-enabled locally or via SSH.')) return;
    statusEl.textContent = 'Disabling...';
    statusEl.className = 'save-status text-muted';
    try {
        const r = await fetch('/api/wifi/kill', {method: 'POST'});
        const result = await r.json();
        statusEl.textContent = r.ok ? 'WiFi disabled.' : ('Failed: ' + (result.detail || 'unknown error'));
        statusEl.className = r.ok ? 'save-status text-success' : 'save-status text-danger';
    } catch (e) {
        statusEl.textContent = 'Request failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function restoreWifi() {
    const statusEl = document.getElementById('wifi-status');
    statusEl.textContent = 'Re-enabling...';
    statusEl.className = 'save-status text-muted';
    try {
        const r = await fetch('/api/wifi/restore', {method: 'POST'});
        const result = await r.json();
        statusEl.textContent = r.ok ? 'WiFi re-enabled.' : ('Failed: ' + (result.detail || 'unknown error'));
        statusEl.className = r.ok ? 'save-status text-success' : 'save-status text-danger';
    } catch (e) {
        statusEl.textContent = 'Request failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

// The card is on screen from delay_secs to delay_secs + duration_secs
// after unlock. Anything reacting to that unlock can cut away before
// viewers see it - so cross-check the Companion unlock action here and
// say so, rather than silently rewriting a value the operator set
// deliberately. Note unlock_settle_secs is a DEBOUNCE ("has it really
// unlocked?"), not a hold-off, so lengthening it delays every unlock
// notification, not just the source switch. That is the operator's call
// to make knowingly, which is why the field stays editable.
function pathfinderWindow() {
    const d = parseFloat(document.getElementById('pf-delay').value) || 0;
    const u = parseFloat(document.getElementById('pf-duration').value) || 0;
    return d + u;
}

function updatePathfinderWarning() {
    const on = document.getElementById('pf-enabled').checked;
    const total = pathfinderWindow();
    const winEl = document.getElementById('pf-window');
    const warnEl = document.getElementById('pf-warning');
    const compWarnEl = document.getElementById('companion-pathfinder-warning');

    winEl.textContent = on
        ? `Card is on screen until ${total.toFixed(0)}s after the station stops.`
        : '';

    const hide = () => {
        if (warnEl) warnEl.style.display = 'none';
        if (compWarnEl) compWarnEl.style.display = 'none';
    };

    const settleEl = document.getElementById('companion-unlock-settle-input');
    const compEnabled = document.getElementById('companion-enabled-input');
    // No conflict worth flagging if the map is off, or if Companion
    // isn't enabled - nothing is firing on unlock to switch away.
    if (!on || !settleEl || !compEnabled || !compEnabled.checked) { hide(); return; }

    const settle = parseFloat(settleEl.value);
    if (isNaN(settle) || settle >= total) { hide(); return; }

    const btn = `<button type="button" class="btn btn-sm btn-outline-dark py-0 px-2 ms-1" ` +
                `onclick="matchCompanionSettle()">Match to ${total.toFixed(0)}s</button>`;

    // Shown in BOTH cards deliberately. The Station Map card is where
    // the timings were just changed; the Companion card is where the
    // field that needs changing actually lives, and someone editing
    // settle times may never scroll past it.
    if (warnEl) {
        warnEl.innerHTML =
            `&#9888; The Companion unlock action fires at <strong>${settle}s</strong>, ` +
            `before this card finishes at <strong>${total.toFixed(0)}s</strong>. ` +
            `If it switches the output away from Lynx, nobody will see the map. ` + btn;
        warnEl.style.display = 'block';
    }
    if (compWarnEl) {
        compWarnEl.innerHTML =
            `&#9888; Pathfinder shows a card until <strong>${total.toFixed(0)}s</strong> ` +
            `after unlock, but this action fires at <strong>${settle}s</strong>. ` +
            `If it switches the output away from Lynx, the map won't be seen. ` + btn;
        compWarnEl.style.display = 'block';
    }
}

function matchCompanionSettle() {
    const settleEl = document.getElementById('companion-unlock-settle-input');
    if (settleEl) {
        settleEl.value = pathfinderWindow().toFixed(0);
        settleEl.dispatchEvent(new Event('change'));
        updatePathfinderWarning();
        const st = document.getElementById('pf-status');
        if (st) {
            st.textContent = 'Companion settle updated - save the Companion section too.';
            st.className = 'save-status text-warning';
        }
        // Deliberately not saved for you: writing to another section on
        // your behalf is exactly the silent-change behaviour this design
        // set out to avoid.
        const cs = document.getElementById('companion-save-status');
        if (cs) {
            cs.textContent = 'Settle time changed - press Save Companion settings.';
            cs.className = 'save-status text-warning';
        }
    }
}

async function refreshTestcard() {
    const el = document.getElementById('tc-current');
    if (!el) return;
    try {
        const r = await fetch('/api/testcard');
        const info = await r.json();
        const kb = Math.round(info.bytes / 1024);
        if (info.source === 'uploaded') {
            el.innerHTML = 'Currently using <strong>your uploaded card</strong> (' +
                           info.filename + ', ' + kb + ' KB).';
        } else if (info.source === 'shipped') {
            el.innerHTML = 'Currently using the <strong>card shipped with Lynx</strong> (' + kb + ' KB).';
        } else {
            el.innerHTML = 'No card in place &mdash; a plain <strong>SWITCHING</strong> caption is shown instead.';
        }
    } catch (e) {
        el.textContent = 'Could not check which card is in place.';
        console.error(e);
    }
}

async function uploadTestcard() {
    const statusEl = document.getElementById('tc-status');
    const input = document.getElementById('tc-file');
    const file = input.files && input.files[0];
    if (!file) {
        statusEl.textContent = 'Choose a file first.';
        statusEl.className = 'save-status text-danger';
        return;
    }
    statusEl.textContent = 'Uploading...';
    statusEl.className = 'save-status text-muted';
    try {
        // Read as base64 rather than posting multipart - the backend
        // deliberately takes JSON, so it needs no extra dependency.
        // readAsDataURL gives "data:<type>;base64,<data>"; only the part
        // after the comma is sent.
        const b64 = await new Promise((resolve, reject) => {
            const fr = new FileReader();
            fr.onload = () => resolve(String(fr.result).split(',')[1]);
            fr.onerror = () => reject(new Error('Could not read the file'));
            fr.readAsDataURL(file);
        });
        const r = await fetch('/api/testcard', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({filename: file.name, data_base64: b64})
        });
        const result = await r.json();
        if (!r.ok) throw new Error(result.detail || 'upload failed');
        statusEl.textContent = 'Uploaded - it will appear on the next switch.';
        statusEl.className = 'save-status text-success';
        input.value = '';
        refreshTestcard();
    } catch (e) {
        statusEl.textContent = 'Upload failed: ' + e.message;
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function removeTestcard() {
    const statusEl = document.getElementById('tc-status');
    statusEl.textContent = 'Removing...';
    statusEl.className = 'save-status text-muted';
    try {
        const r = await fetch('/api/testcard', {method: 'DELETE'});
        const result = await r.json();
        if (!r.ok) throw new Error(result.detail || 'failed');
        statusEl.textContent = result.removed
            ? 'Removed - back to the shipped card.'
            : 'Nothing uploaded, already using the shipped card.';
        statusEl.className = 'save-status text-success';
        refreshTestcard();
    } catch (e) {
        statusEl.textContent = 'Failed: ' + e.message;
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

function updateRemoteSourceWarning() {
    // 9997 is the one value that cannot work: picotuner_monitor() binds
    // it for this receiver's own tuner, so a Slave sending there would
    // be read as the local Picotuner. Caught here as well as in the
    // Slave's own sender, because a wrong port produces confusing
    // symptoms rather than an obvious failure - the local tuner would
    // appear to report things it never sent.
    const el = document.getElementById('rs-warning');
    const port = parseInt(document.getElementById('rs-status-port').value, 10);
    // The derived SRT port, shown live. It used to be hard-coded at
    // 10947, so changing the status port left the hint stating a number
    // that was no longer true - which is how an evening got spent
    // chasing a port mismatch that the page itself had invented.
    const derived = document.getElementById('rs-srt-derived');
    if (derived) {
        derived.textContent = (Number.isFinite(port) && port > 1074)
                              ? String(port - 50) : '\u2014';
    }
    if (port === 9997) {
        el.textContent = 'Port 9997 belongs to this receiver and its own ' +
                          'Picotuner. Choose another - 10997 is the default.';
        el.style.display = '';
    } else {
        el.style.display = 'none';
    }
}

async function saveHdhr() {
    const statusEl = document.getElementById('hdhr-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = { hdhomerun: {
            address: document.getElementById('hdhr-address-input').value.trim(),
            names: (function () {
                const n = {};
                document.querySelectorAll('[id^="hdhr-name-"]').forEach(function (i) {
                    const v = i.value.trim();
                    n[i.id.slice(10)] = (v === (i.dataset.def || '')) ? '' : v;
                });
                return n;
            })()
        }};
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        // Restart required: the address is read once, during the single
        // discovery sweep at startup. A device is installed rather than
        // plugged in and out, so there is no reason to poll for one.
        statusEl.textContent = 'Saved. Names apply now; a new address needs a restart.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function remoteSrLabel() {
    // Relabel the second tuning box for whatever tuner the Remote Rx
    // has reported. Only ever away from the Minitiouner wording: that
    // is the HTML default and what every Remote Rx built so far is, so
    // a failure here leaves the box saying what it always said.
    try {
        const r = await fetch('/api/status');
        if (!r.ok) return;
        const s = await r.json();
        const rem = (s.remotes || [])[0];
        if (!rem || rem.tuner !== 'knucker') return;
        const lab = document.querySelector('label[for="rs-sr"]');
        if (lab) lab.textContent = 'Bandwidth (kHz)';
        const box = document.getElementById('rs-sr');
        if (box) box.placeholder = '1000';
    } catch (e) {
        // Leave the label alone. A wrong label is worse than a
        // general one.
    }
}

// The box is in kHz, like the tuning boxes on the Rx page (Justin,
// 2 Dec 2026: the MHz box here was the odd one out, and 438000 typed
// into it saved 438 GHz). A figure typed in MHz (438.0) is still taken:
// no DATV band is below 10 MHz, so anything under 10000 was meant as
// MHz. The box is rewritten so the page shows what was saved.
function freqBoxToKhz(id) {
    const box = document.getElementById(id);
    let v = parseFloat(box.value) || 0;
    if (v > 0 && v < 10000) {
        v = v * 1000;
        box.value = Math.round(v);
    }
    return Math.round(v);
}

async function saveLocalMinitiouner() {
    const statusEl = document.getElementById('lm-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = { local_minitiouner: {
            enabled: document.getElementById('lm-enabled').checked,
            freq_khz: freqBoxToKhz('lm-freq'),
            sr: parseInt(document.getElementById('lm-sr').value, 10) || 0,
            name: document.getElementById('lm-name').value.trim()
        }};
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved. The Minitiouner retunes within seconds.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function saveRemoteSource() {
    const statusEl = document.getElementById('rs-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = { remote_source: {
            enabled: document.getElementById('rs-enabled').checked,
            status_port: parseInt(document.getElementById('rs-status-port').value, 10),
            srt_port: parseInt(document.getElementById('rs-srt-port').value, 10) || 0,
            freq_khz: freqBoxToKhz('rs-freq'),
            sr: parseInt(document.getElementById('rs-sr').value, 10) || 0,
            name: document.getElementById('rs-name').value.trim(),
            locator: document.getElementById('rs-locator').value.trim().toUpperCase(),
            srt_latency: parseInt(document.getElementById('rs-latency').value, 10) || null,
            hosts: document.getElementById('rs-hosts').value.trim() || null,
            key: document.getElementById('rs-key').value.trim()
        }};
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        // Only mention a restart when one is genuinely needed. The
        // frequency, the second tuning figure, the name and the
        // locator are signed and pushed to the Remote Rx in reply to
        // its next heartbeat, and it applies them within seconds. Only
        // the status port needs a restart here, because the monitor
        // thread binds it once at start-up. Saying "needs a restart"
        // after every save taught people to restart for changes that
        // never required it.
        const portChanged = parseInt(document.getElementById('rs-status-port').value, 10)
                            !== window.__rsPortAtLoad;
        statusEl.textContent = portChanged
            ? 'Saved. The status port changed, so this receiver needs a restart to listen on it.'
            : 'Saved. Pushed to the Remote Rx - it applies them within seconds.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function savePathfinder(statusId) {
    // The placeholder switch saves itself, with its own status beside it
    // (it sits below the Save button, and flicking it alone saved nothing).
    const statusEl = document.getElementById(statusId || 'pf-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = { pathfinder: {
            enabled: document.getElementById('pf-enabled').checked,
            delay_secs: parseFloat(document.getElementById('pf-delay').value),
            duration_secs: parseFloat(document.getElementById('pf-duration').value),
            placeholder_card: document.getElementById('pf-placeholder').checked
        }};
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - restart required.';
        statusEl.className = 'save-status text-success';
        updatePathfinderWarning();
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function loadAudioDevices(current) {
    const sel = document.getElementById('audio-device-select');
    const note = document.getElementById('audio-device-resolved');
    if (!sel) return;
    try {
        const r = await fetch('/api/audio/devices');
        const d = await r.json();
        // Keep the two friendly options at the top, then whatever mpv
        // actually reports - asked of mpv rather than ALSA so the names
        // are exactly what --audio-device will accept.
        sel.length = 2;
        (d.devices || []).forEach(dev => {
            const o = document.createElement('option');
            o.value = dev.name;
            o.textContent = dev.description + '  (' + dev.name + ')';
            sel.appendChild(o);
        });
        sel.value = current;
        if (sel.value !== current) {
            // The saved device is no longer present - a dongle unplugged,
            // or a card renumbered. Say so rather than silently showing
            // something else as selected.
            const o = document.createElement('option');
            o.value = current;
            o.textContent = current + '  (not currently present)';
            sel.appendChild(o);
            sel.value = current;
        }
        if (note) {
            note.textContent = (current === 'hdmi' && d.resolved)
                ? 'Currently resolves to: ' + d.resolved
                : '';
        }
    } catch (e) {
        console.error('audio device list failed', e);
        if (note) note.textContent = 'Could not read the device list from mpv.';
    }
}

async function saveAudioDevice() {
    const st = document.getElementById('audio-save-status');
    st.textContent = 'Saving...';
    st.className = 'save-status text-muted';
    try {
        const body = { display: {
            ppm_style: document.querySelector('input[name="ppm-style"]:checked')?.value || 'full_fat',
            audio_device: document.getElementById('audio-device-select').value
        }};
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        st.textContent = 'Saved - takes effect when mpv next starts.';
        st.className = 'save-status text-success';
    } catch (e) {
        st.textContent = 'Save failed - see console.';
        st.className = 'save-status text-danger';
        console.error(e);
    }
}

async function saveScreen() {
    const el = document.getElementById('screen-save-status');
    el.textContent = 'Saving...'; el.className = 'save-status text-muted';
    try {
        // Every display field must be sent, not just the ones this card
        // owns. The API merges with update(model_dump()), and model_dump
        // fills anything unsent with the model's DEFAULT - so omitting a
        // field silently resets it on disk rather than leaving it alone.
        // savePpmStyle() already sends audio_device for exactly this
        // reason; refresh_hz and max_height now need the same treatment
        // from both.
        const body = {display: {
            refresh_hz: parseInt(document.getElementById('refresh-hz-select').value, 10) || 50,
            max_height: parseInt(document.getElementById('max-height-hidden').value, 10) || 1080,
            ppm_style: document.querySelector('input[name="ppm-style"]:checked')?.value || 'full_fat',
            audio_device: document.getElementById('audio-device-select')?.value || 'hdmi'
        }};
        const r = await fetch('/api/config', {method: 'POST',
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        if (!r.ok) throw new Error(await r.text());
        // The refresh rate is applied as it is saved (same size, new
        // rate, as a screen return has always done). The height cap
        // still waits for a restart: changing the SIZE underneath mpv
        // and the overlay is what breaks them.
        el.textContent = 'Saved. Refresh rate applied now; a height change needs a restart.';
        el.className = 'save-status text-success';
    } catch (e) {
        el.textContent = 'Save failed - see console.';
        el.className = 'save-status text-danger';
        console.error(e);
    }
}

async function savePpmStyle() {
    const statusEl = document.getElementById('ppm-style-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const style = document.querySelector('input[name="ppm-style"]:checked').value;
        // Both fields are sent together: the config save merges the
        // whole display block, so sending only one would drop the other.
        const body = { display: {
            ppm_style: style,
            // Carried through for the same reason this already carries
            // audio_device - see saveScreen().
            refresh_hz: parseInt(document.getElementById('refresh-hz-select')?.value, 10) || 50,
            max_height: parseInt(document.getElementById('max-height-hidden')?.value, 10) || 1080,
            audio_device: document.getElementById('audio-device-select')?.value || 'hdmi'
        }};
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - applies within a few seconds.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function savePicotuner() {
    const statusEl = document.getElementById('pt-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = {
            picotuner: {
                host: document.getElementById('pt-host-input').value,
                status_port: parseInt(document.getElementById('pt-status-port-input').value),
                cmd_port: parseInt(document.getElementById('pt-cmd-port-input').value),
                ts_port: parseInt(document.getElementById('pt-ts-port-input').value),
                cmd_port_b: parseInt(document.getElementById('pt-cmd-port-b-input').value),
                ts_port_b: parseInt(document.getElementById('pt-ts-port-b-input').value),
                receivers: document.getElementById('pt-receivers-input').value,
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        const result = await r.json();
        if (result.restart_required) {
            statusEl.textContent = 'Saved - restart Lynx to apply.';
            statusEl.className = 'save-status text-warning';
        } else {
            statusEl.textContent = 'Saved - no changes needed restart.';
            statusEl.className = 'save-status text-success';
        }
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function saveDiversity() {
    const statusEl = document.getElementById('div-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = {
            diversity: {
                mer_switch_dwell_secs: parseFloat(document.getElementById('div-dwell-input').value),
                mer_switch_margin_db: parseFloat(document.getElementById('div-margin-input').value),
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        const result = await r.json();
        if (result.restart_required) {
            statusEl.textContent = 'Saved - restart the diversity combiner to apply.';
            statusEl.className = 'save-status text-warning';
        } else {
            statusEl.textContent = 'Saved - no changes needed restart.';
            statusEl.className = 'save-status text-success';
        }
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function saveBreaker() {
    const statusEl = document.getElementById('breaker-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = {
            diversity: {
                hard_freeze_breaker_enabled: document.getElementById('breaker-enabled-input').checked,
                hard_freeze_breaker_threshold: parseInt(document.getElementById('breaker-threshold-input').value),
                hard_freeze_breaker_window_secs: parseFloat(document.getElementById('breaker-window-input').value),
                hard_freeze_breaker_cooldown_secs: parseFloat(document.getElementById('breaker-cooldown-input').value),
                hard_freeze_breaker_required_clean_secs: parseFloat(document.getElementById('breaker-clean-input').value),
                hard_freeze_breaker_min_retry_interval_secs: parseFloat(document.getElementById('breaker-retry-interval-input').value),
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - applied immediately, no restart needed.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function saveQrz() {
    const statusEl = document.getElementById('qrz-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = {
            notifications_qrz: {
                enabled: document.getElementById('qrz-enabled-input').checked,
                api_key: document.getElementById('qrz-api-key-input').value,
                settle_secs: parseFloat(document.getElementById('qrz-settle-input').value),
                suppress_mins: parseFloat(document.getElementById('qrz-suppress-input').value),
                portable_locator: document.getElementById('qrz-portable-locator-input').value.trim(),
                lookup_username: document.getElementById('qrz-lookup-username-input').value.trim(),
                lookup_password: document.getElementById('qrz-lookup-password-input').value,
                lookup_for_notifications: document.getElementById('qrz-lookup-notif-input').checked,
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - applied immediately.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

function onGnssModeChange() {
    // In Automatic mode GPS is authoritative and will overwrite the
    // QRZ field on its own next confirmed fix, so it's disabled here
    // to avoid a typed edit that looks saved but is about to be
    // silently overwritten - and, while disabled, loadGnssStatus()
    // keeps its value live-updated to whatever GPS actually currently
    // reports, rather than leaving it showing a stale config snapshot
    // from page load. Manual leaves it a normal, editable field - the
    // operator's typed value is the whole point.
    const mode = document.querySelector('input[name="gnss-mode"]:checked')?.value || 'automatic';
    const qrzInput = document.getElementById('qrz-portable-locator-input');
    qrzInput.disabled = (mode === 'automatic');
    qrzInput.placeholder = mode === 'automatic'
        ? 'Driven by GPS - see GNSS card below'
        : 'e.g. IO91VG - leave blank for normal operation';
}

async function loadSqueakSources() {
    try {
        const r = await fetch('/api/audio/monitors').then(r => r.json());
        const sel = document.getElementById('squeak-source-select');
        sel.innerHTML = '';
        (r.monitors || []).forEach(m => {
            const o = document.createElement('option');
            o.value = m.name; o.textContent = m.description;
            sel.appendChild(o);
        });
        sel.value = r.current || '';
    } catch (e) { console.error(e); }
}

async function saveSqueak() {
    const el = document.getElementById('squeak-save-status');
    el.textContent = 'Saving...'; el.className = 'save-status text-muted';
    try {
        const body = {squeak: {
            enabled: document.getElementById('squeak-enabled-input').checked,
            source: document.getElementById('squeak-source-select').value,
            hold_secs: parseFloat(document.getElementById('squeak-hold-input').value) || 45
        }};
        const r = await fetch('/api/config', {method: 'POST',
            headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        if (!r.ok) throw new Error(await r.text());
        // Enabling or changing the source needs a restart: the listener
        // holds an open reader on the audio monitor for the life of the
        // process. The display time alone applies to the next card.
        el.textContent = 'Saved - restart Lynx to start or stop listening.';
        el.className = 'save-status text-success';
    } catch (e) {
        el.textContent = 'Save failed - see console.';
        el.className = 'save-status text-danger';
        console.error(e);
    }
}

async function saveGnssMode() {
    const statusEl = document.getElementById('gnss-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const mode = document.querySelector('input[name="gnss-mode"]:checked')?.value || 'automatic';
        const timeSync = document.getElementById('gnss-time-sync-input').checked;
        // Also submits the QRZ card's current field values, portable_locator
        // included - not just gnss.mode/time_sync. Without this, switching
        // to Manual and clearing the locator field looked saved (the field
        // itself went blank) but wasn't: this button only ever wrote the
        // gnss section, so GPS's last-written value stayed sitting in
        // notifications.qrz.portable_locator until "Save QRZ settings" was
        // ALSO clicked separately - confirmed as the actual cause of a
        // reported bug (a stale GPS locator kept appearing in the logbook
        // after switching to Manual, since nothing had told the backend
        // the field was now meant to be empty). One save now covers both.
        const body = {
            gnss: {mode: mode, time_sync: timeSync},
            notifications_qrz: {
                enabled: document.getElementById('qrz-enabled-input').checked,
                api_key: document.getElementById('qrz-api-key-input').value,
                settle_secs: parseFloat(document.getElementById('qrz-settle-input').value),
                suppress_mins: parseFloat(document.getElementById('qrz-suppress-input').value),
                portable_locator: document.getElementById('qrz-portable-locator-input').value.trim(),
                lookup_username: document.getElementById('qrz-lookup-username-input').value.trim(),
                lookup_password: document.getElementById('qrz-lookup-password-input').value,
                lookup_for_notifications: document.getElementById('qrz-lookup-notif-input').checked,
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - applied immediately.';
        statusEl.className = 'save-status text-success';
        onGnssModeChange();
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

function setGnssHardwareAvailable(available) {
    // No module fitted (a repeater site, or the HAT not wired up yet)
    // gets the same treatment as the PicoTuner's own LNB-plug-absent
    // buttons: disabled and dimmed rather than left looking live, with
    // the reason moved onto a hover tooltip. pointerEvents is forced
    // back to 'auto' because a disabled control's own title attribute
    // doesn't reliably show on hover in every browser otherwise - the
    // same fix already proven there.
    //
    // Manual (gnss-mode-manual) is deliberately outside
    // #gnss-hw-dependent and never touched here - unlike Automatic
    // (which does nothing at all without a HAT actually answering),
    // Manual's whole behaviour is hardware-independent by definition:
    // it just means GPS doesn't touch the typed value, which is true
    // and useful whether or not a HAT exists. It stays the always-
    // selectable option, including to back out of Automatic if a HAT
    // stops answering.
    const why = 'No GNSS module detected on /dev/ttyAMA0 - fit the HAT ' +
                '(or check the serial connection) to use this mode.';
    document.getElementById('gnss-no-module-warning').style.display = available ? 'none' : 'block';

    const wrap = document.getElementById('gnss-hw-dependent');
    wrap.classList.toggle('gnss-unavailable', !available);

    for (const id of ['gnss-mode-automatic']) {
        const input = document.getElementById(id);
        input.disabled = !available;
        for (const el of [input, input.closest('.form-check')]) {
            if (!el) continue;
            if (!available) {
                if (!el.dataset.titleOrig) el.dataset.titleOrig = el.title || '';
                el.title = why;
                el.style.cursor = 'not-allowed';
                el.style.pointerEvents = 'auto';
            } else if (el.dataset.titleOrig !== undefined) {
                el.title = el.dataset.titleOrig;
                el.style.cursor = '';
            }
        }
    }
}

async function loadGnssStatus() {
    // Polls regardless of which mode is currently selected - the
    // no-module warning/greying needs to track real hardware state
    // continuously, not just while Automatic happens to be selected.
    try {
        const s = await fetch('/api/status').then(r => r.json());
        const g = s.lynx?.gnss || {};
        const noModule = g.running && !g.connected;
        setGnssHardwareAvailable(!noModule);

        document.getElementById('gnss-connected').textContent =
            noModule ? 'No GNSS Module' : (g.connected ? 'Connected' : 'Not connected');
        document.getElementById('gnss-locator-display').textContent = g.locator_display || g.locator || '—';
        const sats = g.satellites != null ? g.satellites : '—';
        const hdop = g.hdop != null ? g.hdop : '—';
        document.getElementById('gnss-quality').textContent = sats + ' / ' + hdop;
        const tsEl = document.getElementById('gnss-time-sync-status');
        if (!document.getElementById('gnss-time-sync-input').checked) {
            tsEl.textContent = 'Off';
        } else if (g.time_synced) {
            tsEl.textContent = 'Active';
        } else if (g.time_quality_ok) {
            tsEl.textContent = 'Unavailable on this receiver';
        } else {
            tsEl.textContent = 'Waiting for a fix';
        }
        let detail;
        if (noModule) {
            detail = 'No GNSS Module';
        } else if (!g.connected) {
            detail = g.last_error || 'Not yet connected';
        } else if (g.pending_secs != null) {
            detail = 'New square settling, ' + Math.ceil(g.pending_secs) + 's to confirm';
        } else if (g.locator) {
            detail = 'Confirmed fix';
        } else {
            detail = 'Waiting for a fix';
        }
        document.getElementById('gnss-detail').textContent = detail;

        // In Automatic mode the QRZ field is disabled (see
        // onGnssModeChange) and shows the live GPS value rather than
        // a stale config snapshot from whenever the page happened to
        // load - keeps it visibly in sync with whatever's actually
        // about to be logged, not just at load time.
        const currentMode = document.querySelector('input[name="gnss-mode"]:checked')?.value;
        if (currentMode === 'automatic') {
            document.getElementById('qrz-portable-locator-input').value = g.locator || '';
        }
    } catch (e) {
        console.error(e);
    }
}
setInterval(loadGnssStatus, 3000);

async function saveSlack() {
    const statusEl = document.getElementById('slack-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = {
            notifications_slack: {
                enabled: document.getElementById('slack-enabled-input').checked,
                webhook_url: document.getElementById('slack-webhook-url-input').value,
                settle_secs: parseFloat(document.getElementById('slack-settle-input').value),
                message_template: document.getElementById('slack-template-input').value,
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - applied immediately.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function saveCompanion() {
    const statusEl = document.getElementById('companion-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = {
            notifications_companion: {
                enabled: document.getElementById('companion-enabled-input').checked,
                lock_url: document.getElementById('companion-lock-url-input').value,
                lock_settle_secs: parseFloat(document.getElementById('companion-lock-settle-input').value),
                unlock_url: document.getElementById('companion-unlock-url-input').value,
                unlock_settle_secs: parseFloat(document.getElementById('companion-unlock-settle-input').value),
                gpio_enabled: document.getElementById('companion-gpio-enabled-input').checked,
                gpio_pin: parseInt(document.getElementById('companion-gpio-pin-input').value),
                gpio_polarity: document.getElementById('companion-gpio-polarity-input').value,
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - applied immediately.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function saveGpioTx() {
    const statusEl = document.getElementById('gpio-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const weekday = getScheduleFields('weekday');
        const weekend = getScheduleFields('weekend');
        const body = {
            notifications_gpio_tx: {
                enabled: document.getElementById('gpio-enabled-input').checked,
                pin: parseInt(document.getElementById('gpio-pin-input').value),
                polarity: document.getElementById('gpio-polarity-input').value,
                power_up_settle_secs: parseFloat(document.getElementById('gpio-power-up-input').value),
                power_down_settle_secs: parseFloat(document.getElementById('gpio-power-down-input').value),
                schedule_weekday_start: weekday.start,
                schedule_weekday_end: weekday.end,
                schedule_weekend_start: weekend.start,
                schedule_weekend_end: weekend.end,
                on_url: document.getElementById('gpio-on-url-input').value.trim(),
                off_url: document.getElementById('gpio-off-url-input').value.trim(),
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - applied immediately, no restart needed.';
        statusEl.className = 'save-status text-success';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

// Nona-Watch's remote receivers, in the order they are tried. What the hub
// says goes in as text, never as HTML.
let nonaChosen = [];
const NONA_MOST = 6;
function nonaEl(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
}
function nonaCall(name) { return (name.startsWith('rx-') ? name.slice(3) : name).toUpperCase(); }
function nonaButton(text, label, click, off) {
    const b = nonaEl('button', 'btn btn-sm btn-outline-light', text);
    b.type = 'button'; b.disabled = !!off; b.onclick = click;
    b.setAttribute('aria-label', label); b.title = label;
    return b;
}
function drawNona() {
    const box = document.getElementById('nona-chosen');
    box.replaceChildren(...nonaChosen.map((r, i) => {
        const row = nonaEl('div', 'd-flex align-items-center flex-wrap gap-2 mb-2'), who = nonaCall(r.name);
        const name = nonaEl('strong', '', (i + 1) + '. ' + who); name.style.minWidth = '8rem';
        const field = (kind, value, words, width, set) => {
            const e = nonaEl('input', 'form-control'); e.type = kind; e.value = value; e.placeholder = words;
            e.style.width = width; e.setAttribute('aria-label', who + ': ' + words); e.oninput = () => set(e.value);
            return e;
        };
        const move = by => { const [x] = nonaChosen.splice(i, 1); nonaChosen.splice(i + by, 0, x); drawNona(); };
        row.append(name,
            field('number', r.freq || 0, 'Frequency, kHz (0: any)', '9rem', v => { r.freq = parseInt(v) || 0; }),
            field('text', r.label || '', 'Label (optional)', '11rem', v => { r.label = v; }),
            nonaButton('\u2191', 'Move ' + who + ' up', () => move(-1), i === 0),
            nonaButton('\u2193', 'Move ' + who + ' down', () => move(1), i === nonaChosen.length - 1),
            nonaButton('Remove', 'Remove ' + who, () => { nonaChosen.splice(i, 1); drawNona(); }));
        return row;
    }));
    if (!nonaChosen.length) box.append(nonaEl('div', 'small text-muted', 'None yet: press Find receivers.'));
    drawNonaFound();
}
let nonaFound = [];
function drawNonaFound() {
    const have = nonaChosen.map(r => r.name);
    document.getElementById('nona-found').replaceChildren(...nonaFound.filter(r => !have.includes(r.name)).map(r => {
        const row = nonaEl('div', 'd-flex align-items-center flex-wrap gap-2 mb-1');
        const name = nonaEl('strong', '', nonaCall(r.name)); name.style.minWidth = '8rem';
        row.append(nonaButton('Add', 'Add ' + nonaCall(r.name), () => {
            nonaChosen.push({name: r.name, freq: r.khz ? Math.round(r.khz / 100) * 100 : 0, label: ''}); drawNona();
        }, have.length >= NONA_MOST), name, nonaEl('span', 'small text-muted',
            [r.town, r.locator, r.khz ? (r.khz / 1000).toFixed(3) + ' MHz' : '', r.live ? 'receiving ' + (r.callsign || 'a signal') : 'no signal'].filter(Boolean).join(', ')));
        return row;
    }));
}
async function findNona() {
    const st = document.getElementById('nona-status');
    st.textContent = 'Asking the hub...';
    try {
        const r = await fetch('/api/nona/receivers?hub=' + encodeURIComponent(document.getElementById('nona-hub-input').value.trim()));
        const d = await r.json();
        if (!r.ok) throw new Error(d.detail || 'the hub did not answer');
        nonaFound = d.receivers;
        const left = nonaFound.filter(x => !nonaChosen.some(c => c.name === x.name)).length;
        st.textContent = left ? '' : nonaFound.length ? 'You have them all.' : 'The hub has no receivers.';
        drawNonaFound();
    } catch (e) { st.textContent = e.message; }
}

async function saveTriWatch() {
    const statusEl = document.getElementById('tw-save-status');
    statusEl.textContent = 'Saving...';
    statusEl.className = 'save-status text-muted';
    try {
        const body = {
            tri_watch: {
                enabled: document.getElementById('tw-enabled-input').checked,
                rx1: {
                    enabled: document.getElementById('tw-rx1-enabled-input').checked,
                    rcv: 1,
                    fplug: document.getElementById('tw-rx1-plug-input').value,
                    freq: parseInt(document.getElementById('tw-rx1-freq-input').value) || 0,
                    sr: parseInt(document.getElementById('tw-rx1-sr-input').value) || 0,
                    lnb_lo_khz: twLnbLoKhz('1'),
                    label: document.getElementById('tw-rx1-label-input').value,
                    callsign: document.getElementById('tw-rx1-callsign-input').value,
                },
                rx2: {
                    enabled: document.getElementById('tw-rx2-enabled-input').checked,
                    rcv: 2,
                    fplug: document.getElementById('tw-rx2-plug-input').value,
                    freq: parseInt(document.getElementById('tw-rx2-freq-input').value) || 0,
                    sr: parseInt(document.getElementById('tw-rx2-sr-input').value) || 0,
                    lnb_lo_khz: twLnbLoKhz('2'),
                    label: document.getElementById('tw-rx2-label-input').value,
                    callsign: document.getElementById('tw-rx2-callsign-input').value,
                },
                stream: {
                    enabled: document.getElementById('tw-stream-enabled-input').checked,
                    domain: document.getElementById('tw-stream-domain-input').value,
                    app: document.getElementById('tw-stream-app-input').value,
                    streamname: document.getElementById('tw-stream-name-input').value,
                    port: parseInt(document.getElementById('tw-stream-port-input').value) || 1935,
                    label: document.getElementById('tw-stream-label-input').value,
                    waiting_message: document.getElementById('tw-stream-waiting-message-input').value,
                },
                remotes: nonaChosen.map(r => ({name: r.name, freq: r.freq || 0, label: r.label || ''})),
                hub: document.getElementById('nona-hub-input').value.trim(),
                loop_guard: document.getElementById('nona-loop-input').checked,
            }
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error(await r.text());
        statusEl.textContent = 'Saved - restart Lynx to apply.';
        statusEl.className = 'save-status text-warning';
    } catch (e) {
        statusEl.textContent = 'Save failed - see console.';
        statusEl.className = 'save-status text-danger';
        console.error(e);
    }
}

async function loadDiscoveredPicotuners() {
    const listEl = document.getElementById('discovered-picotuners-list');
    try {
        const data = await fetch('/api/picotuner/discovered').then(r => r.json());
        const units = data.picotuners || [];
        if (units.length === 0) {
            listEl.innerHTML = '<p class="text-muted small mb-0">None heard yet - give it a few seconds.</p>';
            return;
        }
        listEl.innerHTML = units.map(u => `
            <div class="d-flex justify-content-between align-items-center mb-2 pb-2" style="border-bottom: 1px solid #333;">
                <div>
                    <div>${u.host_name || u.ip}</div>
                    <small class="text-muted">${u.ip} &middot; ${u.software || 'unknown firmware'}</small>
                </div>
                <button class="btn btn-outline-light btn-sm" onclick="document.getElementById('pt-host-input').value='${u.ip}'">Use</button>
            </div>
        `).join('');
    } catch (e) {
        listEl.innerHTML = '<p class="text-muted small mb-0">Could not check.</p>';
    }
}

loadCurrentConfig();
loadTwLnbPsuState();
loadGnssStatus();
loadDiscoveredPicotuners();
setInterval(loadDiscoveredPicotuners, 5000);

// ── QuickLynx ────────────────────────────────────────────────
// Deliberately self-contained, with its own polling rather than a hook
// into an existing update function. An earlier attempt edited the middle
// of a large handler and left it broken, which took the whole page down
// with it. This way a fault here fails alone.
async function saveQuickLynx() {
    const st = document.getElementById('quicklynx-status');
    if (!st) return;
    st.textContent = 'Saving...';
    st.className = 'save-status text-muted';
    try {
        const r = await fetch('/api/config', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ quicklynx: {
                enabled: document.getElementById('quicklynx-enabled').checked
            }})
        });
        if (!r.ok) throw new Error(await r.text());
        st.textContent = 'Saved.';
        st.className = 'save-status text-success';
    } catch (e) {
        st.textContent = 'Save failed - see console.';
        st.className = 'save-status text-danger';
        console.error('QuickLynx save failed', e);
    }
}

async function loadQuickLynxSetting() {
    try {
        const r = await fetch('/api/config');
        const cfg = await r.json();
        const el = document.getElementById('quicklynx-enabled');
        if (el) el.checked = !!(cfg.quicklynx && cfg.quicklynx.enabled);
    } catch (e) {
        console.error('QuickLynx setting load failed', e);
    }
}
document.addEventListener('DOMContentLoaded', loadQuickLynxSetting);

</script>
</body>
</html>"""

# ── API: RF Reception ─────────────────────────────────────────
def get_my_ip():
    """Our own LAN IP address, used both for the Picotuner's TS target
    and for ffmpeg's stream output destination."""
    result = subprocess.run(["hostname", "-I"], capture_output=True, text=True)
    return result.stdout.split()[0]

def picotuner_cmd(cmd: str):
    """Send a UDP command to the Picotuner. Deliberately never raises -
    this is fire-and-forget UDP with no response or acknowledgement
    expected, so a caller shouldn't be able to fail just because this
    couldn't be sent. Confirmed directly (2026-07-31) that the config
    template's own placeholder host value ("192.168.0.XXX", set before
    the Config page is ever visited on a fresh install) isn't a valid
    IP, so Python tries to resolve it as a hostname via DNS - which
    fails with socket.gaierror. With no try/except around this call in
    _start_stream_impl(), that crashed the ENTIRE stream-start request,
    meaning network streams (RTMP/SRT/UDP/RTSP - architecturally
    unrelated to the Picotuner at all) couldn't be played until the
    Picotuner was configured, on a receiver some people run for
    streaming only. Returns True/False rather than raising, so callers
    that genuinely need to know (RF tuning) still can, via the
    Picotuner's own separate, already-visible "offline" status rather
    than a raw exception."""
    try:
        cfg = config['picotuner']
        host = cfg.get('host', '')
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(cmd.encode(), (host, picotuner_cmd_port('a', cfg)))
        finally:
            sock.close()
        return True
    except Exception as e:
        print(f"[picotuner_cmd] could not send (Picotuner likely not configured/reachable): {e}")
        return False

def picotuner_rcv2_cmd(cmd: str, cfg: dict):
    """Same fire-and-forget, never-raises contract as picotuner_cmd()
    above - sends to Rx2's own, separate command port instead of Rx1's,
    since the Picotuner genuinely requires this (a single shared port
    with different rcv= values in the command text does NOT work,
    confirmed the hard way during diversity mode's own development).
    Takes cfg explicitly (config['picotuner']) rather than reading it
    itself, since callers already have it in scope."""
    try:
        host = cfg.get('host', '')
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(cmd.encode(), (host, picotuner_cmd_port('b', cfg)))
        finally:
            sock.close()
        return True
    except Exception as e:
        print(f"[picotuner_rcv2_cmd] could not send (Picotuner likely not configured/reachable): {e}")
        return False

# Lowest frequency the Picotuner's own NIM can reach, in kHz.
#
# Used only to tell an UP-converter apart from a down-converting LNB,
# and the distinction is unambiguous: an up-converter exists precisely
# because its input is below what the tuner can reach, while a
# satellite downlink is always GHz. Nothing here restricts what can be
# tuned - it is a discriminator, not a limit.
PICOTUNER_MIN_TUNE_KHZ = 145000   # 145 MHz - the NIM's own lower limit


# What Lynx last COMMANDED each receiver to, keyed by receiver number.
#
# Deliberately not what the board reports. A reported frequency lags the
# command by a second or two and is briefly stale at exactly the moment
# a switch happens - which is when it would be consulted. An earlier
# attempt at this compared against the reported state and got it wrong,
# skipping retunes it should have made. What was commanded is exact and
# immediate, and it is the thing that actually determines whether a
# retune would change anything.
#
# Cleared on anything that could invalidate it, so an empty entry always
# means "retune", never "assume it is still there".
picotuner_last_commanded = {}


def record_commanded_tune(rcv: int, freq_khz: int, sr_ks: int, lnb_lo_khz: int,
                          fplug: str):
    """Remember exactly what this receiver was last told to do."""
    picotuner_last_commanded[int(rcv)] = {
        'freq': int(freq_khz), 'sr': int(sr_ks),
        'lnb_lo_khz': int(lnb_lo_khz or 0), 'fplug': str(fplug or '').lower(),
    }


def forget_commanded_tune(rcv=None):
    """Forget what a receiver was told - or all of them.

    Called wherever the board might no longer be doing what it was last
    asked: a power cycle, a base-port change, losing contact with it. The
    cost of forgetting unnecessarily is one retune; the cost of
    remembering wrongly is a receiver left on the wrong channel.
    """
    if rcv is None:
        picotuner_last_commanded.clear()
    else:
        picotuner_last_commanded.pop(int(rcv), None)


def commanded_tune_matches(rcv: int, freq_khz: int, sr_ks: int,
                           lnb_lo_khz: int, fplug: str) -> bool:
    """Would retuning this receiver change anything at all?

    Exact comparison of every parameter that goes into the tune command.
    Anything unknown or different returns False, meaning retune as
    before.
    """
    last = picotuner_last_commanded.get(int(rcv))
    if not last:
        return False
    return (last['freq'] == int(freq_khz)
            and last['sr'] == int(sr_ks)
            and last['lnb_lo_khz'] == int(lnb_lo_khz or 0)
            and last['fplug'] == str(fplug or '').lower())


def set_converter_state(rcv: int, freq_khz: int, lnb_lo_khz: int, why: str):
    """Record which converter is in use for a receiver, and log it.

    One function so there is one place to look, and one log line per
    change so a fault can be read from the log rather than inferred.
    The state feeds the on-air frequency shown on the OSD and in the Web
    UI: get it wrong and the IF is displayed instead, which is a
    confusing symptom a long way from its cause.
    """
    side = converter_side(freq_khz, lnb_lo_khz)
    # Drop the frequency the board last reported, at the same moment.
    #
    # The two are only meaningful together: the reported figure is an IF,
    # and the converter state is what turns it back into an on-air
    # frequency. The board takes a second or two to report a new tune, so
    # keeping the old figure while the converter state has already
    # changed pairs them wrongly and shows a number that is simply false.
    #
    # Confirmed as the cause of "the OSD shows the IF sometimes, then
    # corrects itself": tune the IC-9700 (board reports 320, LO 929000,
    # shown as 1249 - right), then tune something with no converter, and
    # the LO becomes 0 while the board is still reporting 320. It shows
    # 320 until the board catches up. The reverse gives a different
    # nonsense - 1129 for a direct 1249 with a SpyVerter selected.
    #
    # Cleared rather than guessed at, so the OSD shows nothing for that
    # moment instead of something wrong. A blank field for a second is
    # honest; a confident wrong number is not.
    st = picotuner_state_b if rcv == 2 else picotuner_state
    st["frequency"] = ""
    # One record, written whole. The frequency, the LO and the side can
    # no longer be set apart from one another, which is what the resume
    # shortcut managed to do when these were four separate globals.
    conv = get_converter(rcv)
    conv["freq_khz"] = int(freq_khz or 0)
    conv["lo_khz"] = int(lnb_lo_khz or 0)
    conv["side"] = side
    print(f"[converter] Rx{rcv}: freq={freq_khz} lo={lnb_lo_khz} "
          f"side={side} ({why})")


def converter_side(freq_khz: int, lnb_lo_khz: int) -> str:
    """Which converter arrangement calc_tuner_freq() will use: "up",
    "low" or "high".

    Exists so the answer is computed in ONE place. The rule was already
    duplicated between the tune path, the browser and the display
    reversal, and they disagreed - which is how a frequency below the
    tuner's range came to be rejected outright in the Web UI while the
    backend handled it correctly. Anything needing to know the side asks
    here.
    """
    if not lnb_lo_khz:
        return "low"
    if freq_khz < PICOTUNER_MIN_TUNE_KHZ:
        return "up"
    if freq_khz >= lnb_lo_khz:
        return "low"
    return "high"


def calc_tuner_freq(freq_khz: int, lnb_lo_khz: int) -> int:
    """Given a wanted frequency and a converter LO (0 = none), returns
    the actual IF frequency the Picotuner needs to be tuned to.

    Handles all three converter arrangements, distinguished from the
    numbers themselves rather than from a setting anyone has to get
    right:

        Up-converter   freq below the        IF = freq + LO
                       tuner's own range
        Down-converter freq >= LO            IF = freq - LO
        C-band LNB     GHz downlink < LO     IF = LO - freq

    The up-converter case is what makes 6m and 4m possible: a
    transverter takes 50 or 70 MHz up into the Picotuner's range, so
    the LO is ADDED rather than subtracted. It is told apart safely
    because an up-converter is only ever used when the wanted frequency
    is below what the tuner can reach - if it were reachable directly,
    nobody would need the converter. A satellite downlink, by contrast,
    is always thousands of MHz, so the two can never be confused.

    Without this, entering 50 MHz with a 1000 MHz transverter LO fell
    into the C-band branch and produced 950 MHz - a plausible-looking
    number, on which nothing would ever be found.

    Shared so the startup resume logic can check whether the Picotuner
    is already correctly tuned without duplicating this calculation.
    """
    if not lnb_lo_khz:
        return freq_khz
    # Up-conversion is tested FIRST, because a wanted frequency below
    # what the tuner can reach is unambiguous evidence of it regardless
    # of how that frequency compares to the LO. Testing freq >= LO
    # first gets this wrong whenever the LO is itself low: an Airspy
    # SpyVerter has a 120 MHz LO, so 130 MHz would satisfy freq >= LO
    # and be subtracted down to 10 MHz - below the tuner's range, and
    # nonsense.
    if freq_khz < PICOTUNER_MIN_TUNE_KHZ:
        return freq_khz + lnb_lo_khz          # up-converter (transverter)
    if freq_khz >= lnb_lo_khz:
        return freq_khz - lnb_lo_khz          # low-side (Ku LNB, or an IF down-converter)
    return lnb_lo_khz - freq_khz              # high-side (C-band LNB)

_tune_lock_handed_off = False  # set by _tune_impl() once the async thread has taken over
                                # responsibility for releasing tune_lock - protects against a
                                # double-release if anything AFTER that point in _tune_impl
                                # were ever to throw (nothing currently does, since
                                # save_last_state() already catches its own exceptions, but
                                # this makes that safe by construction rather than by
                                # happening to currently be true)

@app.post("/api/tune", tags=["RF Reception"],
          summary="Tune Picotuner to a frequency",
          description="Tunes the Picotuner and starts mpv playing the stream. "
                      "Stops any current reception first.")
def tune(req: TuneRequest):
    # Thin wrapper around _tune_impl() specifically so the lock's
    # release is guaranteed regardless of where/how _tune_impl fails,
    # without needing to restructure that large function's own body.
    # Confirmed live that the previous approach (a bounded 15s
    # acquisition timeout, with release left to _tune_impl's own async
    # thread) was a real gap, not just a theoretical one: an exception
    # inside _tune_impl before that async thread ever started left the
    # lock stuck forever, silently blocking every future RF tune
    # (returning the 503 below on each attempt) while streaming kept
    # working fine, since it never touched this lock at all — exactly
    # what was reported after a burst of rapid, overlapping preset/
    # stream switches.
    global _tune_lock_handed_off, switch_generation, programme_wanted
    switch_generation += 1          # anything still waiting on a picture gives way
    # A tune from the front panel starts on programme 1, as a television
    # does on changing channel. The choice used to survive a re-tune to
    # the same frequency and symbol rate, and 1 Dec 2026 that left mpv
    # asking for the GB3OO test's programme 2 from a station on 437 MHz
    # that has no programme 2: no picture at all, and with a programme
    # chosen the freeze checks stand down, so nothing recovered it. Lynx's
    # own re-tunes (resume, recovery) do not come through here and keep
    # the choice.
    if programme_wanted:
        print("[programme] tuned by hand - back to programme 1")
        programme_wanted = None
    if not tune_lock.acquire(timeout=15):
        raise HTTPException(status_code=503, detail="Another tune operation is already in progress — please try again shortly")
    _tune_lock_handed_off = False
    try:
        return _tune_impl(req)
    except Exception:
        if not _tune_lock_handed_off:
            tune_lock.release()
        raise
    # NOTE: on success, the lock is deliberately still held here — it's
    # released later by _tune_impl's own async mpv-restart thread, once
    # the actual tune is fully complete, not just accepted.

def _tune_impl(req: TuneRequest):
    global displayed_receiver_id
    global current_mode, current_preset, diversity_enabled, _tune_lock_handed_off
    global diversity_tuned
    cfg = config['picotuner']
    is_diversity = req.plug.lower() == "diversity"

    # One-time defensive sweep for any leftover ffmpeg transcode
    # process from before streams were switched to direct mpv
    # playback — harmless no-op once none remain.
    subprocess.run(["pkill", "-9", "-f", "ffmpeg.*udp://127.0.0.1:9945"], capture_output=True)
    stop_ffmpeg_bg()
    time.sleep(0.3)
    
    # If an LNB LO is given, req.freq is the real downlink/satellite
    # frequency — subtract the LO to get the actual IF frequency the
    # Picotuner needs to be tuned to (standard low-side-injection LNB
    # architecture, e.g. 9750000 kHz LO for a Ku-band Universal LNB).
    # LNBs use two different mixing architectures depending on band:
    #   - Ku-band (9750/10600/10750 MHz LO): LOW-side injection —
    #     the LO sits BELOW the downlink frequency, IF = downlink - LO
    #   - C-band (5150 MHz LO): HIGH-side injection — the LO sits
    #     ABOVE the downlink frequency, IF = LO - downlink
    # Rather than requiring the operator to know/select which side,
    # auto-detect it from which value is larger — this always
    # produces a positive IF for a correctly-matched LNB/frequency
    # pair, regardless of band. (A previous version always subtracted
    # LO from downlink regardless of which was larger, which produced
    # a nonsensical negative frequency for C-band — that was a genuine
    # calculation bug, not a case of that frequency being unreceivable.)
    # Uses the shared calc_tuner_freq() rather than repeating the
    # arithmetic. This block had its own copy, which meant up-converter
    # support reached Tri-Watch and the startup-resume check but NOT a
    # manual tune - the path most people use. Two copies of one
    # calculation is exactly how that happens.
    # Lynx is changing source, so whatever was being received is no
    # longer being listened to - see pathfinder_source_changed(). Done
    # here, before the tuner is touched, so the watcher's next poll
    # already knows rather than racing the lock going away.
    pathfinder_source_changed("RF tune")
    tuner_freq = calc_tuner_freq(req.freq, req.lnb_lo_khz)
    # Recorded against the receiver actually being tuned. This used to
    # write tuner A's state unconditionally, whatever req.rcv said - so
    # displaying Rx2 overwrote Rx1's converter with Rx2's, and tuner B's
    # was never set at all. The visible symptom was the OSD showing the
    # IF instead of the on-air frequency for whichever receiver had been
    # displaced, which is a long way from its cause.
    #
    # In diversity both receivers carry the same frequency and converter,
    # so both are set.
    _rcv = 1 if is_diversity else int(getattr(req, 'rcv', 1) or 1)
    if is_diversity:
        set_converter_state(1, req.freq, req.lnb_lo_khz, 'tune() diversity')
        set_converter_state(2, req.freq, req.lnb_lo_khz, 'tune() diversity')
    else:
        set_converter_state(_rcv, req.freq, req.lnb_lo_khz, 'tune()')

    # CRITICAL SAFETY CHECK — a mismatched LNB selection can produce a
    # negative or nonsensical frequency (e.g. downlink 3404 MHz minus a
    # 5150 MHz LO = -1746 MHz). Sending that straight to the Picotuner
    # over the WinterHill protocol has been confirmed to hang the unit,
    # requiring a physical power cycle to recover. Reject anything
    # outside the FTS4334L NIM's realistic tuning range (50–2500 MHz)
    # rather than ever sending it to the hardware.
    if tuner_freq < 50000 or tuner_freq > 2500000:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Calculated tuner frequency {tuner_freq/1000:.3f} MHz is out of "
                f"range (50–2500 MHz). Check the LNB LO selection matches the "
                f"downlink frequency entered — this was NOT sent to the Picotuner."
            )
        )

    # (the converter state is recorded above, per receiver)

    # Cover the screen well before touching the source. This must come
    # AFTER the safety check above — if it started earlier and the
    # frequency was then rejected, the screen would be left covered
    # with no matching uncover ever running.
    start_transition_cover()
    time.sleep(1.0)

    # Send tune command(s) to the Picotuner. Its TS target was set to
    # our IP and the configured port the very first time and is never
    # touched again — it keeps sending there regardless of what Lynx
    # is doing, which is exactly why streams use a separate port
    # instead of trying to fight that behaviour.
    if is_diversity:
        # Both receivers, same frequency/SR — plug assignment for
        # each is configurable (config['diversity']['rcv1_plug'] /
        # 'rcv2_plug'), NOT a fixed rcv=1-must-be-plug-a rule. rcv=
        # and fplug= are independent settings on the Picotuner —
        # which physical input each receiver actually uses depends
        # on real wiring, which varies by site. Each receiver has
        # its own dedicated command port; a single shared port with
        # different rcv= values in the command text does NOT work —
        # confirmed the hard way during tonight's standalone testing.
        div_cfg = config['diversity']
        record_commanded_tune(1, req.freq, req.sr, req.lnb_lo_khz,
                              div_cfg.get('rcv1_plug', 'a'))
        picotuner_cmd(
            f"[to@wh] rcv={picotuner_rcv('a')} fplug={div_cfg.get('rcv1_plug', 'a')} offset=0 freq={tuner_freq} srate={req.sr}"
        )
        # Give rcv=1's own tune command time to fully register on the
        # Picotuner's firmware before rcv=2's arrives - confirmed these
        # were previously sent back-to-back with zero gap (picotuner_cmd()
        # itself has no inherent delay), which is a strong candidate for
        # a real, intermittent bug reported live: rcv=1 sometimes failing
        # to lock in diversity mode despite a strong signal, while rcv=2
        # (sent second, with nothing after it to interrupt it) always
        # locked - and rcv=1 always locked fine in non-diversity mode,
        # where only one tune command is ever sent at all.
        time.sleep(0.3)
        sock_b = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock_b.sendto(
            f"[to@wh] rcv={picotuner_rcv('b')} fplug={div_cfg.get('rcv2_plug', 'b')} offset=0 freq={tuner_freq} srate={req.sr}".encode(),
            # (recorded below, once the send has been attempted)
            (cfg['host'], picotuner_cmd_port('b', cfg))
        )
        sock_b.close()
        # Same settling delay as rcv=1 above, closing the one clear
        # asymmetry left in this sequence: rcv=1's own command already
        # gets 0.3s to fully register before anything else happens, but
        # rcv=2's previously had no equivalent protection at all -
        # kill_mpv()/start_diversity_combiner() ran immediately after
        # it with no gap. Live evidence: only tuner A locked at 8PSK,
        # both locked at 16APSK after a long delay - consistent with
        # (though not conclusively proven to be) rcv=2's tune command
        # being similarly exposed to the same class of timing issue
        # rcv=1's fix above already addresses.
        time.sleep(0.3)
        # Ensure the port the combiner needs to bind (9941, same as
        # RF's own direct-play port) is genuinely free first — if
        # mpv from a previous tune is still bound to it, the
        # combiner crashes immediately on startup with "Address
        # already in use" (confirmed directly). restart_mpv() itself
        # only kills the old process ~1s later via the async
        # _kick_mpv() thread below, which is too late for the
        # combiner's own startup.
        record_commanded_tune(2, req.freq, req.sr, req.lnb_lo_khz,
                              div_cfg.get('rcv2_plug', 'b'))
        kill_mpv()
        start_diversity_combiner()
        diversity_enabled = True
        diversity_tuned = True
    else:
        record_commanded_tune(int(getattr(req, 'rcv', 1) or 1), req.freq,
                              req.sr, req.lnb_lo_khz, req.plug)
        if req.rcv == 2:
            # Same command format and port already confirmed working
            # via tri_watch's own startup-tuning and diversity mode's
            # own rcv=2 command - reused directly, not reimplemented.
            picotuner_rcv2_cmd(
                f"[to@wh] rcv={picotuner_rcv('b')} fplug={req.plug} offset=0 "
                f"freq={tuner_freq} srate={req.sr}",
                cfg
            )
        else:
            picotuner_cmd(
                f"[to@wh] rcv={picotuner_rcv('a')} fplug={req.plug} offset=0 "
                f"freq={tuner_freq} srate={req.sr}"
            )
        if diversity_enabled:
            # Switching away from diversity mode — stop the combiner
            # rather than leaving it running with nothing using its
            # output, which would just waste CPU on both Picotuner
            # sockets for no reason.
            stop_diversity_combiner()
        # Leaving diversity for Rx 1 alone: Rx 2 is detuned, as Rx 1 is
        # for a stream. Left on the pair's frequency it showed a lock
        # and offered a Watch that gave no picture (1 Dec 2026). Not
        # under Tri-Watch, which tunes Rx 2 for itself, and not when it
        # is Rx 2 being tuned now.
        if ((diversity_enabled or diversity_tuned) and not tri_watch_enabled
                and int(getattr(req, 'rcv', 1) or 1) != 2):
            picotuner_rcv2_cmd(
                f"[to@wh] rcv={picotuner_rcv('b')} fplug=b offset=0 freq=0 srate=333",
                cfg)
            print("[tune] left diversity - Rx 2 detuned")
        diversity_enabled = False
        diversity_tuned = False
    
    global rf_tuned_at
    rf_tuned_at = time.time()
    current_mode = "rf"
    # Tuning clears a Remote, and tuning Rx 1 returns the picture to
    # Rx 1 - you tuned it, so you want to see it. But retuning Rx 2
    # while watching Rx 2 must not snatch the picture back to Rx 1.
    displayed_receiver_id = 2 if (
        displayed_receiver_id == 2
        and int(getattr(req, 'rcv', 1) or 1) == 2
        and not diversity_enabled) else None
    if req.lnb_lo_khz:
        current_preset = f"{req.freq/1000:.3f} MHz (LNB LO {req.lnb_lo_khz/1000:.3f} MHz) / {req.sr} kS/s"
    else:
        current_preset = f"{req.freq/1000:.3f} MHz / {req.sr} kS/s"

    # Switch back to the correct source via a full mpv restart — see
    # restart_mpv() docstring for why IPC-only reload commands were
    # abandoned in favour of this. In diversity mode, mpv plays the
    # COMBINER's output, not the Picotuner's raw TS port directly —
    # this is the one line that actually makes diversity mode work
    # end-to-end, everything else is just getting both tuners locked
    # and the combiner running.
    def _kick_mpv():
        global mpv_running_for_rf
        try:
            time.sleep(1)
            if not tri_watch_enabled:
                # Deliberately do NOT start mpv here. It's only started once
                # rf_mpv_lifecycle_monitor confirms a stable signal lock -
                # see that function's docstring for why. Just ensure nothing
                # from a previous tune/stream is left running against what
                # is now a stale target, and leave the cover up; the
                # overlay already shows the useful status/metadata (call-
                # sign, MER, modcod) during acquisition on its own.
                kill_mpv()
                mpv_running_for_rf = False
            # else: tri_watch is enabled. Confirmed as a genuine, serious
            # race condition otherwise: this unconditional kill_mpv(),
            # delayed by a fixed 1s, has no way to know whether a NEWLY,
            # correctly-started mpv process (from rf_mpv_lifecycle_monitor()'s
            # own tri_watch-aware branch, which can legitimately fire
            # within that same second - tri_watch's receivers are often
            # already continuously locked, unlike normal RF mode where a
            # genuinely fresh lock confirmation always takes at least
            # LOCK_CONFIRM_POLLS seconds after any tune) is what's
            # actually running by the time this delay elapses, and would
            # kill it just as readily as a genuinely stale one - this was
            # confirmed as the actual reason Rx2 never showed video even
            # after the earlier mpv_running_for_rf fix, which addressed a
            # real but different problem and didn't touch this one at
            # all. tri_watch's own caller (_tri_watch_display_source())
            # already resets mpv_running_for_rf itself, synchronously,
            # and restart_mpv() (called by rf_mpv_lifecycle_monitor()'s
            # own tri_watch-aware branch) already kills any existing
            # process immediately before starting the new one - nothing
            # further is needed or safe to do here in that case.
        finally:
            tune_lock.release()
    threading.Thread(target=_kick_mpv, daemon=True).start()
    _tune_lock_handed_off = True

    # Remember this so we can resume automatically after any restart —
    # crash, watchdog, scheduled 12-hour reboot, or a genuine power cycle.
    save_last_state({
        "mode": "rf",
        "freq": req.freq,
        "sr": req.sr,
        "plug": req.plug,
        "lnb_lo_khz": req.lnb_lo_khz
    })
    
    return {
        "success": True,
        "mode": "rf",
        "freq_khz": req.freq,
        "tuner_freq_khz": tuner_freq,
        "lnb_lo_khz": req.lnb_lo_khz,
        "sr_ks": req.sr,
        "plug": req.plug
    }

@app.post("/api/tune_dvbt", tags=["RF Reception"],
          summary="Tune an HDHomeRun to a DVB-T/T2/C frequency",
          description="Tunes a network-attached HDHomeRun tuner and starts "
                      "mpv playing its stream. Stops any current reception "
                      "first.")
def tune_dvbt(req: DvbtTuneRequest):
    # Same thin-wrapper split as tune(), and for the same reason: a
    # failure inside the implementation before the async thread starts
    # must not leave tune_lock held, or every future tune returns 503
    # while streaming carries on working and nothing says why.
    global _tune_lock_handed_off
    if not tune_lock.acquire(timeout=15):
        raise HTTPException(
            status_code=503,
            detail="Another tune operation is already in progress - "
                   "please try again shortly")
    _tune_lock_handed_off = False
    try:
        return _tune_dvbt_impl(req)
    except Exception:
        if not _tune_lock_handed_off:
            tune_lock.release()
        raise


def _tune_dvbt_impl(req: DvbtTuneRequest):
    global current_mode, current_preset, displayed_receiver_id
    global diversity_enabled, mpv_running_for_rf, _tune_lock_handed_off
    global diversity_tuned
    diversity_tuned = False

    # The device that can do this modulation, chosen before anything else
    # so every step below - the cover, the OSD state, the tune, the saved
    # state - talks about the same box.
    _dev = hdhr_device_for(req.modulation, req.device_id)
    hdhr_choose_tuner(_dev)
    source = hdhr_source(_dev)
    global hdhr_active_device, hdhr_tuned_modulation
    hdhr_active_device = _dev
    hdhr_tuned_modulation = req.modulation

    # Lynx is changing source, so whatever was being received is no
    # longer being listened to - same reason and same placement as in
    # _tune_impl(), before anything is tuned, so the watcher's next
    # poll already knows rather than racing.
    try:
        pathfinder_source_changed()
    except Exception:
        pass

    # Tear down whatever owns the video path now. The HDHomeRun has its
    # own port, so this is not about port contention - it is so that a
    # Picotuner still pushing to 9941, or a combiner still running, is
    # not left burning CPU and confusing the lifecycle monitor while a
    # different source is on screen.
    stop_ffmpeg_bg()
    if diversity_enabled:
        stop_diversity_combiner()
        diversity_enabled = False
    # Any other HDHomeRun still sending to our port goes quiet first.
    hdhr_release_others(_dev)
    hdhr_relay.clear()

    # Cover the screen before anything else. Without it mpv carries on
    # showing whatever was on before - a stream, or the previous
    # multiplex - for the several seconds a tune takes, which reads as
    # the tune having done nothing at all. _kick_mpv() lowers it again
    # when the new picture arrives.
    start_transition_cover()

    # Mode and frequency BEFORE the attempt, so the OSD can show it
    # while the tune runs - and keeps showing it if the tune fails.
    #
    # Setting them afterwards meant a receiver displayed the PREVIOUS
    # source for the twenty seconds a lock attempt takes, and went on
    # displaying it for ever if no lock came. That is arbitration
    # behaviour, which belongs in tri_watch where sources genuinely
    # compete; in manual mode the operator asked for a frequency and
    # is entitled to see what is happening on it. A tune to an empty
    # channel should look like one.
    current_mode = "dvbt"
    displayed_receiver_id = None
    with hdhr_lock:
        _live_early = hdhr_states.get(_dev)
        if _live_early is not None:
            _live_early["frequency_hz"] = req.freq
            _live_early["lock_mode"] = req.modulation

    # Tune and wait for lock. Unlike the RF path - which defers mpv
    # until rf_mpv_lifecycle_monitor() confirms a stable lock - the
    # device reports its own lock and its own packet rate, so there is
    # nothing to infer and no reason to wait twice.
    try:
        source.tune(
            modulation=req.modulation,
            frequency_hz=req.freq,
            program=req.program,
        )
    except lynx_hdhomerun.HDHomeRunLockTimeout as e:
        # The box is armed for when the signal arrives (see
        # patch_hdhr_arm_on_timeout.py): remember what it is waiting
        # for, so the name and callsign are fetched on lock, and so a
        # restart resumes the same repeater rather than the last one
        # that happened to be on air.
        with hdhr_lock:
            _w = hdhr_states.get(_dev)
            if _w is not None:
                _w["service_name"] = ""
                _w["callsign"] = ""
                _w["pending_program"] = (str(req.program)
                                         if req.program is not None else None)
                _w["pending_freq_hz"] = req.freq
                _w["last_program"] = _w["pending_program"]
                _w["logged_callsign"] = ""
                _w["pending_attempts"] = 10
        try:
            save_last_state({
                "mode": "dvbt",
                "freq": req.freq,
                "modulation": req.modulation,
                "program": req.program,
                "device_id": req.device_id,
            })
        except Exception as _e:
            print(f"[hdhr] could not save the armed tune: {_e}")
        print(f"[hdhr] no signal on {req.freq / 1e6:.3f} MHz yet - "
              f"armed, will play when it arrives", flush=True)
        # Lower the cover before giving up, or a failed tune leaves the
        # screen covered until something else happens to raise and
        # lower it - which on a receiver doing nothing else is never.
        end_transition_cover()
        raise HTTPException(status_code=504, detail=str(e))
    except lynx_hdhomerun.HDHomeRunError as e:
        end_transition_cover()
        raise HTTPException(status_code=502, detail=str(e))

    # Ask the poller to fetch the service name on its next pass rather
    # than fetching it here. An earlier version called streaminfo
    # inline and deadlocked the whole app - see this patch's own notes.
    # A tune has no business waiting on a name lookup anyway.
    #
    # device_id resolved BEFORE the lock is taken: hdhr_default_device_id()
    # takes hdhr_lock itself, and threading.Lock is not reentrant. The
    # device's kind likewise - hdhr_device_kind() can take it too.
    _atsc = hdhr_device_kind(_dev) == "atsc"
    with hdhr_lock:
        live = hdhr_states.get(_dev)
        if live is not None:
            # Cleared, not left stale: the previous service's name over
            # a new one is worse than no name at all.
            live["service_name"] = ""
            live["callsign"] = ""
            # "*" for an ATSC 3.0 tune: no programme is chosen there (the
            # box carries one TS), but its name is still wanted.
            live["pending_program"] = (
                str(req.program) if req.program is not None
                else ("*" if _atsc else None))
            live["pending_freq_hz"] = req.freq
            # Kept so a re-lock can ask again. Without it, a station
            # keying up after a gap kept the previous contact's name
            # and was never logged a second time.
            live["last_program"] = live["pending_program"]
            live["logged_callsign"] = ""
            # Attempts remaining. The device reports lock before its
            # service tables can be read, so the first ask usually
            # comes back empty - bounded rather than endless, since a
            # multiplex that genuinely never names its services should
            # not be interrogated about it every two seconds for ever.
            live["pending_attempts"] = 10

    current_mode = "dvbt"
    displayed_receiver_id = None
    current_preset = f"{req.freq / 1e6:.3f} MHz / {req.modulation}"

    # is_rf=True is correct here and is not a fudge: the device sends
    # raw MPEG-TS over UDP, which is exactly what that flag set was
    # written for. The RTMP-specific concerns in restart_mpv()'s own
    # docstring do not apply to it.
    def _kick_mpv():
        global mpv_running_for_rf
        try:
            time.sleep(1)
            # is_rf=False despite this being a raw MPEG-TS over UDP.
            # is_rf=True forces --demuxer-lavf-format=mpegts, which
            # skips lavf's own probe - and that probe is what finds
            # the AAC LATM audio in a broadcast multiplex. With the
            # flag on, mpv listed video and subtitles only and played
            # in silence; with it off, the audio track appears. The
            # Picotuner's own TS carries simpler audio and does not
            # need the probe, which is why the flag was right there
            # and wrong here.
            restart_mpv(f"udp://@:{HDHR_VIDEO_PORT}", is_rf=False)
            mpv_running_for_rf = True
            # Lower it here rather than leaving it to the cap. The RF
            # path lowers it from rf_mpv_lifecycle_monitor() once a
            # Picotuner lock is confirmed - a confirmation that never
            # arrives on a receiver with no Picotuner, so the cover
            # would sit over live video, with its sound, until the
            # timeout expired.
            end_transition_cover()
        finally:
            tune_lock.release()

    threading.Thread(target=_kick_mpv, daemon=True).start()
    _tune_lock_handed_off = True

    save_last_state({
        "mode": "dvbt",
        "freq": req.freq,
        "modulation": req.modulation,
        "program": req.program,
        "device_id": _dev,
    })

    return {
        "success": True,
        "mode": "dvbt",
        "freq_hz": req.freq,
        "modulation": req.modulation,
        "program": req.program,
        "device_id": _dev,
    }


@app.get("/api/hdhomerun", tags=["RF Reception"],
         summary="HDHomeRun tuners found on the network",
         description="Devices discovered at startup, their current status, "
                     "and the configured presets.")
def hdhomerun_status():
    _active = hdhr_default_device_id()
    return {
        "devices": [
            {
                "device_id": st["device_id"],
                "name": st["name"],
                "default_name": st.get("default_name", st["name"]),
                "kind": hdhr_device_kind(st["device_id"]),
                "active": (current_mode == "dvbt" and st["device_id"] == _active),
                "address": st.get("address"),
                "online": st["online"],
                "locked": st["locked"],
                "streaming": st["streaming"],
                "lock_mode": st["lock_mode"],
                "level": st["signal_strength"],      # ss
                "quality": st["signal_quality"],     # snq - NOT MER
                "errors": st["symbol_quality"],      # seq
                "bitrate_bps": st["bitrate_bps"],
                "frequency_hz": st["frequency_hz"],
            }
            for st in hdhr_devices()
        ],
        "presets": hdhr_presets_cfg(),
    }


# ── Programmes in a DVB-S2 stream (mpv's own tracks) ──────────────────
# A transmitter can carry more than one programme in one carrier: Lynx-Tx
# sends a 4K stills carousel as programme 2 alongside the live picture.
# mpv already demuxes every programme in the transport stream; choosing one
# is choosing its video track (and its sound, if it has any). mpv 0.37 has
# no "program" property any more, so it is done by track (tested 23 Oct
# 2026 on a two-programme stream from Lynx-Tx's merge).
def mpv_programmes() -> list:
    n = _mpv_prop("track-list/count") or 0
    progs = {}
    for i in range(int(n)):
        t = _mpv_prop(f"track-list/{i}") or {}
        pid = t.get("program-id")
        if pid is None or t.get("type") not in ("video", "audio"):
            continue
        p = progs.setdefault(int(pid), {"program": int(pid), "video": None, "audio": None,
                                        "width": None, "height": None, "codec": "",
                                        "selected": False})
        if t["type"] == "video" and p["video"] is None:
            p.update(video=t.get("id"), width=t.get("demux-w"), height=t.get("demux-h"),
                     codec=t.get("codec") or "", selected=bool(t.get("selected")))
        elif t["type"] == "audio" and p["audio"] is None:
            p["audio"] = t.get("id")
    return [p for _, p in sorted(progs.items()) if p["video"] is not None]


@app.get("/api/programmes", tags=["RF Reception"],
         summary="Programmes in the stream now playing",
         description="Every programme with a picture in the transport stream mpv is "
                     "playing, from mpv's own tracks. More than one when the "
                     "transmitter sends a second programme (Lynx-Tx's 4K carousel).")
def api_programmes():
    """The programmes in what is playing now, from mpv: the picker shows
    only when there are two or more.

    Justin's rule (1 Dec 2026): the box appears only when the current
    stream is sending two programmes. It used to fall back on a list
    remembered per tune, so that a second programme starting a few
    seconds after mpv did could still be chosen; tied to the frequency,
    that offered a GB3OO test's two programmes on a single-programme
    station on the same frequency. The remembered list is still written
    (api_programme() can restart mpv onto a programme from it) but is no
    longer shown."""
    progs = mpv_programmes()
    if len(progs) >= 2:
        key = _programme_key_str()
        if (_programmes_strip(progs) != (_programmes_known().get(key) or []) or
                time.time() - (_programmes_cache or {}).get(key, {}).get("seen", 0) > 3600):
            _programmes_remember(key, progs, _programme_station())
    return {"programmes": progs}


# In /tmp: forgotten at every reboot, as Justin wanted (11 Nov 2026), and
# kept across a restart of Lynx. An entry not seen again for 7 days goes too.
PROGRAMMES_PATH = Path("/tmp/lynx_programmes.json")
PROGRAMMES_KEEP_SECS = 7 * 24 * 3600
_programmes_cache = None


def _programme_key_str() -> str:
    return json.dumps(_programme_key())


def _programmes_known() -> dict:
    global _programmes_cache
    if _programmes_cache is None:
        try:
            _programmes_cache = json.loads(PROGRAMMES_PATH.read_text())
        except Exception:
            _programmes_cache = {}
    now = time.time()
    for k in [k for k, v in _programmes_cache.items()
              if not isinstance(v, dict) or now - v.get("seen", 0) > PROGRAMMES_KEEP_SECS]:
        del _programmes_cache[k]
    return {k: v["programmes"] for k, v in _programmes_cache.items()}


def _programmes_strip(progs: list) -> list:
    return [{k: x.get(k) for k in ("program", "video", "audio", "width", "height", "codec")}
            for x in progs]


def _programme_station() -> str:
    """The callsign of what is on screen, "" for a stream or when none
    has been decoded. Stored with a remembered programme list, which is
    only trusted again for the same station."""
    if current_mode != "rf":
        return ""
    st = receiver_state(active_receiver_id() or 1) or {}
    return (st.get("callsign") or "").strip().upper()


def _programmes_remember(key: str, progs: list, station: str = ""):
    _programmes_known()                       # loads, and drops the expired
    known = _programmes_cache
    known[key] = {"programmes": _programmes_strip(progs), "seen": time.time(),
                  "station": station}
    try:
        PROGRAMMES_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PROGRAMMES_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(known, indent=1))
        tmp.replace(PROGRAMMES_PATH)
        print(f"[programme] remembered {len(progs)} programmes for this tune")
    except OSError as e:
        print(f"[programme] could not save the programme list: {e}")


class ProgrammeRequest(BaseModel):
    program: int


def _programme_key():
    """What is tuned, as the saved state says: a programme chosen by hand
    belongs to this tune and no other."""
    st = load_last_state() or {}
    return (st.get("mode"), st.get("freq"), st.get("sr"), st.get("plug"), st.get("url"))


def mpv_programmes_known(progs) -> bool:
    """mpv is up and has found at least one programme with a picture."""
    return bool(progs)


def programme_keeper():
    """Background thread: puts the chosen programme back after mpv restarts.

    mpv always starts on the first programme, and Lynx restarts it for many
    reasons (a lock regained, a freeze, the screen coming back), so a choice
    of programme 2 lasted only until the next one: 10 Nov 2026, the 4K
    carousel chosen on a ROCK 5C went back to the live picture by itself
    after two minutes. The choice is kept for as long as the same thing is
    tuned (a re-tune to the same frequency keeps it), and forgotten when
    something else is."""
    global programme_wanted
    while True:
        time.sleep(2)
        try:
            want = programme_wanted
            if not want:
                continue
            if _programme_key() != want["key"]:
                programme_wanted = None
                print("[programme] something else tuned - back to programme 1")
                continue
            # Never restarts mpv by itself (Justin, 11 Nov 2026: one restart
            # per choice, no automatic ones). It only keeps the record true.
            progs = mpv_programmes()
            if not progs or time.time() - programme_switched_at < 20:
                continue
            p = next((x for x in progs if x["program"] == want["program"]), None)
            if p is None and not want.get("first"):
                programme_wanted = None
                print(f"[programme] programme {want['program']} is not on air: choice "
                      f"dropped (choose it again once it is)")
            elif p and not p["selected"] and (want.get("video"), want.get("audio")) != (p["video"], p["audio"]):
                # mpv numbered its tracks differently this time: remember the
                # right numbers for the next start (no restart now).
                want["video"], want["audio"] = p["video"], p["audio"]
                print(f"[programme] programme {want['program']} has new track numbers "
                      f"(video {p['video']}): used from the next start")
        except Exception as e:
            print(f"[programme] {type(e).__name__}: {e}")


@app.post("/api/programme", tags=["RF Reception"],
          summary="Watch another programme in the same stream",
          description="Chooses that programme's picture and sound. A programme "
                      "with no sound (a stills carousel) keeps none. The picture "
                      "appears at its next keyframe (up to 10 s for Lynx-Tx's carousel).")
def api_programme(req: ProgrammeRequest):
    global programme_wanted
    progs = mpv_programmes()
    p = next((x for x in progs if x["program"] == req.program), None)
    if not p:
        # Remembered from an earlier time on this tune but not (yet) in mpv:
        # restart mpv on it, with the track numbers it had then.
        known = _programmes_known().get(_programme_key_str()) or []
        p = next((dict(x, selected=False) for x in known if x["program"] == req.program), None)
        progs = known or progs
    if not p:
        raise HTTPException(404, f"No programme {req.program} in this stream")
    first = progs[0]["program"] if progs else req.program
    # Every choice is remembered with its track numbers, the first
    # programme's too: mpv's own first pick is whichever video it found
    # first, which on a two-programme stream can be the other one.
    programme_wanted = {"program": req.program, "key": _programme_key(),
                        "video": p["video"], "audio": p["audio"],
                        "first": req.program == first}
    if not p["selected"]:
        threading.Thread(target=_restart_on_programme,
                         args=(f"chosen: programme {req.program}",), daemon=True).start()
    return {"success": True, "programme": p}


def _restart_on_programme(why: str):
    """Restart mpv on the programme in programme_wanted (or the first). Up
    to 15 s for a picture: the carousel's keyframes are 10 s apart."""
    global programme_switched_at, mpv_last_started_at, mpv_running_for_rf
    src, is_rf = playing_source, playing_source_is_rf
    if not src:
        return
    # Waits for a restart already under way (up to 15 s for a carousel
    # picture) rather than giving up: with 5 s, choosing programme 1 while
    # programme 2 was still starting did nothing at all (10 Nov 2026).
    if not tune_lock.acquire(timeout=25):
        print(f"[programme] could not restart mpv ({why}): something else held it for 25 s")
        return
    try:
        if programme_wanted and programme_wanted.get("program") is not None \
                and f"programme {programme_wanted['program']}" not in why \
                and why.startswith("chosen"):
            why = f"chosen: programme {programme_wanted['program']} (latest choice)"
        print(f"[programme] restarting mpv ({why}) {_programme_track_flags().strip() or 'programme 1'}")
        programme_switched_at = time.time()
        if is_rf:
            # RF: no cover. Marking mpv as not yet running makes the overlay
            # show what it shows while a receiver acquires: the logo and the
            # status, frequency, lock and MER, which all still hold on the
            # same carrier (Justin, 11 Nov 2026: "no orange overlay between
            # channels"). Back to the picture once mpv has one; if it never
            # does, rf_mpv_lifecycle_monitor() starts it again as on a lock.
            mpv_running_for_rf = False
            restart_mpv(src, is_rf=True)
            mpv_last_started_at = time.time()
            if wait_for_mpv_rendering(timeout=15):
                time.sleep(0.3)
                mpv_running_for_rf = True
        else:
            start_transition_cover()
            time.sleep(0.3)
            restart_mpv(src, is_rf=is_rf)
            wait_for_mpv_rendering(timeout=15)
            end_transition_cover()
    finally:
        tune_lock.release()


@app.get("/api/hdhomerun/programs", tags=["RF Reception"],
         summary="Services in the currently tuned multiplex",
         description="Read from the device's own streaminfo. Empty when "
                     "the tuner is not locked, since an unlocked tuner "
                     "has nothing to list.")
def hdhomerun_programs(device_id: str = None):
    # Read live rather than from the polled state: this is wanted when
    # somebody opens the dropdown, which is rare, and there is no
    # reason to fetch it every two seconds alongside the status.
    try:
        # The DVB box when none is named: the service list is the DVB-T2
        # card's, and an ATSC box carrying TS has no programmes to list.
        _dvb = _hdhr_pick("dvb")
        _did = (device_id or (_dvb or {}).get("device_id")
                or hdhr_default_device_id() or "")
        with hdhr_lock:
            _t = int((hdhr_states.get(_did) or {}).get("tuner", 0) or 0)
        tuner = lynx_hdhomerun.HDHomeRunTuner(device_id=_did, tuner=_t)
        return {"programs": tuner.stream_info()}
    except lynx_hdhomerun.HDHomeRunError as e:
        return {"programs": [], "error": str(e)}


class ScreenOutputRequest(BaseModel):
    mode: Optional[str] = None          # hdmi | srt
    format: Optional[str] = None        # 1080p50 | 1080p25 | 2160p25 | 2160p50
    codec: Optional[str] = None         # hevc | h264
    audio_delay_ms: Optional[int] = None
    host: Optional[str] = None
    port: Optional[int] = None
    srt_mode: Optional[str] = None      # caller | listener
    latency_ms: Optional[int] = None
    bitrate_kbps: Optional[int] = None
    passphrase: Optional[str] = None    # None keeps it; "" clears it
    streamid: Optional[str] = None


@app.get("/api/screen_output", tags=["Configuration"],
         summary="Where the finished screen goes: HDMI or SRT")
def get_screen_output():
    return screen_output.status()


@app.post("/api/screen_output", tags=["Configuration"],
          summary="Send the finished screen over SRT, or show it on HDMI",
          description="SRT carries what is on the screen, overlay and "
                      "chat included, encoded in hardware (ROCK). In SRT "
                      "mode Lynx draws on a virtual 1920x1080 screen at "
                      "the Refresh rate setting, so no monitor is needed. "
                      "Lynx calls the far end by default (caller).")
def set_screen_output(req: ScreenOutputRequest):
    cur = dict(config.get('screen_output') or {})
    new = req.model_dump(exclude_none=True)
    if 'mode' in new and new['mode'] not in lynx_screen_output.MODES:
        raise HTTPException(status_code=400, detail="mode must be hdmi or srt")
    if 'format' in new and new['format'] not in lynx_screen_output.FORMATS:
        raise HTTPException(status_code=400, detail="format must be one of "
                            + ", ".join(lynx_screen_output.FORMATS))
    if 'codec' in new and new['codec'] not in ("hevc", "h264"):
        raise HTTPException(status_code=400, detail="codec must be hevc or h264")
    if new.get('bitrate_kbps') == 0:
        new['bitrate_kbps'] = None      # 0 from the page: back to the default
        cur.pop('bitrate_kbps', None)
    if 'srt_mode' in new and new['srt_mode'] not in ("caller", "listener"):
        raise HTTPException(status_code=400, detail="srt_mode must be caller or listener")
    if 'passphrase' in new and new['passphrase'] and not 10 <= len(new['passphrase']) <= 79:
        raise HTTPException(status_code=400,
                            detail="An SRT passphrase is 10 to 79 characters")
    if 'latency_ms' in new:
        new['latency_ms'] = max(20, min(8000, int(new['latency_ms'])))
    if new.get('bitrate_kbps'):
        new['bitrate_kbps'] = max(500, min(60000, int(new['bitrate_kbps'])))
    new = {k: v for k, v in new.items() if v is not None}
    if 'host' in new:
        new['host'] = new['host'].strip()
    cur.update(new)
    config['screen_output'] = cur
    try:
        save_config(config)
    except Exception as e:
        print(f"[srt] could not save: {e}")
    screen_output.apply_now()
    return screen_output.status()


@app.post("/api/hdhomerun/stop", tags=["RF Reception"],
          summary="Stop HDHomeRun streaming",
          description="Releases this receiver's tuners. With force=true, "
                      "every tuner on every box, whoever it is sending to: "
                      "for a tuner left streaming by a receiver that was "
                      "switched off, which nothing else will free.")
def hdhomerun_stop(force: bool = False):
    if not force:
        hdhr_stop_all()
        return {"success": True}
    for st in hdhr_devices():
        for n in range(lynx_hdhomerun.tuner_count(st["device_id"])):
            try:
                lynx_hdhomerun.HDHomeRunTuner(
                    device_id=st["device_id"], tuner=n).release()
            except Exception as e:
                print(f"[hdhr] forced release {st['device_id']}/{n} failed: {e}")
    return {"success": True, "forced": True}


@app.get("/api/tune", tags=["RF Reception"],
         summary="Tune Picotuner to a frequency (URL/GET version)",
         description="Identical to POST /api/tune, but takes the same "
                     "values as URL query parameters instead of a JSON "
                     "body — so it can be triggered by simply visiting "
                     "a link. A browser navigating to a URL can only "
                     "ever send a GET request, never a POST with a JSON "
                     "body, so this exists specifically for browser "
                     "bookmarks, Bitfocus Companion buttons, or any "
                     "tool that can only fire a plain URL. Reuses the "
                     "exact same tune() logic as the POST version below "
                     "— nothing is duplicated.")
def tune_via_url(freq: int, sr: int, plug: str = "a", lnb_lo_khz: int = 0):
    return tune(TuneRequest(freq=freq, sr=sr, plug=plug, lnb_lo_khz=lnb_lo_khz))

@app.post("/api/preset", tags=["RF Reception"],
          summary="Tune to a named preset",
          description="Looks up the preset by name in lynx_config.yaml and tunes to it. "
                      "Also works with Ryde presets via the Ryde API. The name is "
                      "sent in the request body rather than the URL path, since "
                      "preset names can contain characters (like '/') that are "
                      "unreliable when embedded in a URL path across browsers.")
def tune_preset(req: PresetTuneRequest):
    global current_preset
    name = req.name
    # Check local presets first
    for p in config.get('presets', []):
        if p['name'].lower() == name.lower():
            preset_type = p.get('type', 'rf')  # missing type = saved
                                                 # before RF/stream memories
                                                 # existed - always RF back then
            if preset_type == "stream":
                result = start_stream(StreamRequest(url=p['url'], name=p['name']))
                current_preset = p['name']
                return result
            elif preset_type == "dvbt":
                # Dispatched on the preset's own type rather than kept
                # in a separate list. The two were split because a
                # DVB-T2 memory clicked on the Picotuner's card would
                # have tuned it to a frequency in kHz that was really
                # MHz - a number it accepts without complaint. Knowing
                # what a preset IS fixes that properly, and means the
                # Knobler can reach every memory rather than two
                # thirds of them.
                result = tune_dvbt(DvbtTuneRequest(
                    freq=p['freq_hz'],
                    modulation=p.get('modulation', 't8dvbt2'),
                    program=p.get('program'),
                    device_id=p.get('device_id'),
                ))
                current_preset = p['name']
                return result
            else:
                result = tune(TuneRequest(
                    freq=p['freq'], sr=p['sr'],
                    plug=p.get('plug', 'a'),
                    lnb_lo_khz=p.get('lnb_lo_khz', 0)
                ))
                current_preset = p['name']
                return result
    
    # Ryde preset fallback — commented out, see ryde_cmd() docstring for why.
    # if config['ryde']['enabled']:
    #     try:
    #         result = ryde_cmd({"request": "setPreset", "name": name})
    #         if result.get('success'):
    #             current_preset = name
    #             return {"success": True, "mode": "ryde_preset", "preset": name}
    #     except Exception:
    #         pass
    
    raise HTTPException(status_code=404, detail=f"Preset '{name}' not found")

@app.get("/api/presets", tags=["RF Reception"],
         summary="List all tuning presets",
         description="Returns local presets from config plus Ryde presets if available.")
def list_presets():
    local = config.get('presets', [])
    ryde_presets = []
    # Ryde preset fetch — commented out, see ryde_cmd() docstring for why.
    # if config['ryde']['enabled']:
    #     try:
    #         result = ryde_cmd({"request": "getPresets"})
    #         ryde_presets = result.get('presets', [])
    #     except Exception:
    #         pass
    return {
        "local": local,
        "ryde": ryde_presets
    }

@app.post("/api/presets/add", tags=["RF Reception"],
          summary="Save a new memory preset (RF or stream)",
          description="Adds either an RF (frequency/symbol-rate/plug) or a "
                      "stream (URL) memory to the local preset list and "
                      "persists it to lynx_config.yaml, so it survives "
                      "restarts. If no name is given for an RF save, one "
                      "is generated from the frequency (e.g. '437.025 MHz') "
                      "- a stream save always requires an explicit name.")
def add_preset(req: PresetSaveRequest):
    preset_type = req.type if req.type in ("rf", "stream", "dvbt") else "rf"
    config.setdefault('presets', [])

    if preset_type == "stream":
        if not req.url or not req.url.strip():
            raise HTTPException(status_code=400, detail="A stream memory needs a URL")
        if not req.name.strip():
            raise HTTPException(status_code=400, detail="A stream memory needs a name")
        name = req.name.strip()
    elif preset_type == "dvbt":
        if req.freq_hz is None or not req.modulation:
            raise HTTPException(status_code=400,
                                detail="A DVB-T2 memory needs a frequency and modulation")
        name = (req.name.strip() if req.name.strip()
                else f"{req.freq_hz/1e6:.3f} MHz")
    else:
        if req.freq is None or req.sr is None:
            raise HTTPException(status_code=400, detail="An RF memory needs a frequency and symbol rate")
        name = req.name.strip() if req.name.strip() else f"{req.freq/1000:.3f} MHz"

    # Names must stay unique — remove_preset() identifies a preset by
    # name alone, so two presets sharing a name would make deletion
    # ambiguous (removing one would silently remove both). Reusing
    # the same tuning/URL under a genuinely different name is fine and
    # explicitly allowed here - what counts as "the same" depends on
    # the type, since RF and stream memories don't share a comparable
    # identity (a frequency isn't a URL).
    for p in config['presets']:
        if p.get('name') == name:
            if p.get('type', 'rf') != preset_type:
                return {"success": False, "presets": config['presets'],
                        "note": "name already used by a different memory type"}
            if preset_type == "stream":
                same = (p.get('url') == req.url)
            elif preset_type == "dvbt":
                same = (p.get('freq_hz') == req.freq_hz
                        and p.get('modulation') == req.modulation
                        and p.get('program') == req.program)
            else:
                same = (p.get('freq') == req.freq and p.get('sr') == req.sr
                        and p.get('plug', 'a') == req.plug
                        and p.get('lnb_lo_khz', 0) == req.lnb_lo_khz)
            if same:
                return {"success": True, "presets": config['presets'], "note": "already saved"}
            else:
                return {"success": False, "presets": config['presets'], "note": "name already used"}

    if preset_type == "stream":
        config['presets'].append({
            "type": "stream",
            "name": name,
            "url": req.url.strip(),
            "note": "User saved via web UI"
        })
    elif preset_type == "dvbt":
        config['presets'].append({
            "type": "dvbt",
            "name": name,
            "freq_hz": req.freq_hz,
            "modulation": req.modulation,
            "program": req.program,
            "note": "User saved via web UI"
        })
    else:
        config['presets'].append({
            "type": "rf",
            "name": name,
            "freq": req.freq,
            "sr": req.sr,
            "plug": req.plug,
            "lnb_lo_khz": req.lnb_lo_khz,
            "note": "User saved via web UI"
        })
    save_config(config)
    return {"success": True, "presets": config['presets']}

@app.post("/api/presets/remove", tags=["RF Reception"],
          summary="Remove a saved memory preset",
          description="Removes a local preset by name and persists the change.")
def remove_preset(req: PresetTuneRequest):
    config['presets'] = [p for p in config.get('presets', []) if p.get('name') != req.name]
    save_config(config)
    return {"success": True, "presets": config['presets']}

# ── API: Streaming ────────────────────────────────────────────
def get_live_stream_info():
    """Queries mpv directly via IPC for live bitrate and codec info.
    Replaces the old ffmpeg-progress-file-based approach entirely —
    streams are now played directly by mpv via its own native RTMP/
    SRT/HTTP demuxers, with no separate transcode process to monitor
    at all. Bitrate here is a genuine instantaneous reading from mpv
    itself, not a rolling average parsed from a file."""
    result = {"bitrate_kbps": None, "video_codec": None, "audio_codec": None}
    try:
        vb = mpv_query({"command": ["get_property", "video-bitrate"]})
        ab = mpv_query({"command": ["get_property", "audio-bitrate"]})
        v = vb.get("data", 0) if vb and vb.get("error") == "success" else 0
        a = ab.get("data", 0) if ab and ab.get("error") == "success" else 0
        if v or a:
            result["bitrate_kbps"] = (v + a) / 1000.0  # mpv reports bits/s
    except Exception:
        pass
    try:
        # video-codec gives a long descriptive string like "H.265 / HEVC
        # (High Efficiency Video Coding)" — video-format gives the short
        # code ("hevc") that's actually usable on the OSD.
        vf = mpv_query({"command": ["get_property", "video-format"]})
        if vf and vf.get("error") == "success":
            result["video_codec"] = vf.get("data")
    except Exception:
        pass
    try:
        # audio-codec-name is the short-form equivalent for audio (e.g.
        # "aac") — audio-codec itself is the same overly long style as
        # video-codec above.
        acn = mpv_query({"command": ["get_property", "audio-codec-name"]})
        if acn and acn.get("error") == "success":
            result["audio_codec"] = acn.get("data")
    except Exception:
        pass
    return result

def get_stream_protocol(url: str) -> str:
    """Best-effort protocol label parsed from the stream URL's scheme,
    for display purposes (e.g. 'RTMP', 'SRT', 'HTTP')."""
    if "://" not in url:
        return ""
    return url.split("://", 1)[0].upper()

@app.post("/api/stream", tags=["Streaming"],
          summary="Start playing a network stream",
          description="Plays an RTMP, SRT, UDP or RTSP stream directly in "
                      "mpv, using mpv's own native demuxers — no transcode "
                      "step. Stops any current reception first.")
def start_stream(req: StreamRequest):
    # Thin wrapper, same pattern and same tune_lock as tune()/_tune_impl().
    # Confirmed live: streaming had NO locking at all, sharing the same
    # start_transition_cover()/end_transition_cover() marker as RF tuning
    # with zero coordination between them. Rapid, overlapping stream
    # switches (or a stream switch overlapping an RF tune) could race on
    # that shared marker - one request's end_transition_cover() removing
    # the cover while another request's mpv restart was still mid-flight,
    # briefly exposing the desktop underneath. Reported directly: a
    # "flash of desktop" during rapid stream switching, right before RF
    # tuning stopped responding entirely from the related tune_lock bug.
    global _tune_lock_handed_off, switch_generation
    switch_generation += 1          # anything still waiting on a picture gives way
    if not tune_lock.acquire(timeout=15):
        raise HTTPException(status_code=503, detail="Another tune/stream operation is already in progress — please try again shortly")
    _tune_lock_handed_off = False
    try:
        return _start_stream_impl(req)
    except Exception:
        if not _tune_lock_handed_off:
            tune_lock.release()
        raise
    # NOTE: on success, the lock is deliberately still held here - it's
    # released later by _start_stream_impl's own async mpv-restart thread.

def _is_transport_stream(url):
    """A remote receiver's own signal, by either road: a Slave's through the
    relay, or one on the hub. Not a web stream, whatever plays it."""
    return url == f"udp://@:{REMOTE_VIDEO_OUT_PORT}" or lynx_hub_list.is_hub_url(url)

def _start_stream_impl(req: StreamRequest):
    global current_mode, current_preset, current_stream_name, current_stream_url, _tune_lock_handed_off
    global diversity_enabled

    # Cover the screen well before touching the source — a full second
    # of head start, generous enough to absorb scheduling jitter if the
    # Pi is under load, before we switch mpv to the new source.
    start_transition_cover()
    time.sleep(1.0)

    # NOTE: we tried multiple WinterHill commands (ts=0, ts=1 with a
    # null/zero target, changing tsport) to stop the Picotuner sending
    # its own TS while a stream plays, and confirmed NONE of them
    # actually change the broadcast TS target — the Picotuner appears
    # to keep sending to whatever address was set the very first time,
    # indefinitely, regardless of further commands. Retuning it to a
    # frequency with no usable signal means there's nothing to lock
    # onto, so no valid demodulated TS is ever produced regardless of
    # target address — this also frees up genuine RF/network bandwidth
    # a locked Picotuner would otherwise be consuming the whole time a
    # stream plays.
    #
    # Skipped entirely when tri-watch is enabled (2026-08-01, renamed
    # from an earlier "dual-watch") - the whole point of that feature is
    # keeping the Picotuner genuinely tuned and monitored continuously,
    # regardless of what's currently being displayed, so real RF
    # activity on a configured repeater frequency is never missed just
    # because the stream happens to be on screen right now. The
    # RF/network bandwidth this normally frees up is a deliberate,
    # accepted trade-off for anyone who's turned this on.
    # A Remote Rx arrives by this path too, and is NOT a stream in that
    # sense: it is another receiver, and the local tuners carry on as they
    # were, so that their Watch buttons can put them straight back on
    # screen. Detuned, Rx 1 came back from a Remote "on screen" with an
    # Unlocked magic eye over a good signal, tuned to nothing (1 Dec 2026).
    is_remote_rx = req.url == f"udp://@:{REMOTE_VIDEO_OUT_PORT}"
    if not tri_watch_enabled and not is_remote_rx:
        picotuner_cmd(f"[to@wh] rcv={picotuner_rcv('a')} fplug=a offset=0 freq=0 srate=333")
        global diversity_tuned
        diversity_tuned = False
    if not tri_watch_enabled:
        # Same reasoning as the detune above, and as _tune_impl()'s own
        # switching-away-from-diversity branch: a combiner left running
        # with nothing consuming its output reads both Picotuner TS
        # sockets and produces a stream nobody watches, for as long as
        # the stream is up. This path never did it, so diversity ->
        # stream left the combiner running indefinitely - visible as a
        # stale Rx 2 panel and a live combining-stats line on the main
        # page while a stream played, both of which the front end hides
        # correctly once diversity.enabled actually goes false.
        #
        # Inside the tri_watch gate deliberately: that feature exists to
        # keep sources genuinely live regardless of what is on screen,
        # so it keeps its combiner too.
        if diversity_enabled:
            stop_diversity_combiner()
            diversity_enabled = False

    # Same as the RF tune path: this is Lynx changing source, not a
    # station going off air, so no end-of-contact card is due.
    pathfinder_source_changed("stream start")
    current_mode = "stream"
    # The friendly name is whatever the caller says it is — this is our
    # own record of what WE chose to play, not anything read from the
    # stream's content, so there's no privacy concern in displaying it.
    current_stream_name = req.name or req.url
    current_stream_url = req.url
    current_preset = current_stream_name

    # mpv plays the stream URL directly via its own native RTMP/SRT/
    # HTTP demuxers — no ffmpeg transcode step, no separate process,
    # no re-encode pass at all. This removes real CPU/thermal load and
    # a full latency hop, now that mpv restarts on every switch anyway
    # — the original reason for transcoding (keeping mpv's input on a
    # single fixed port so it never had to change) no longer applies
    # once mpv itself is routinely killed and relaunched on switches.
    def _kick_mpv():
        try:
            time.sleep(1)
            # A Slave sends genuine MPEG-TS over UDP, exactly what the
            # RF flags exist for, and only reaches this path because it
            # borrows start_stream()'s lock and cover handling. Without
            # the mpegts hint mpv probes instead of being told, and on a
            # sparse feed it infers a bogus finite duration and parks
            # itself paused at position zero.
            #
            # Derived from the URL rather than passed in: the relay's
            # output port is the only source a Slave is ever played
            # from, so there is nothing to set and nothing to clear.
            _is_ts = _is_transport_stream(req.url)
            restart_mpv(req.url, is_rf=_is_ts)
            # Confirms real rendering rather than guessing with a fixed
            # delay - a weak/low-bandwidth stream source can genuinely
            # take longer to start producing a real picture than RF
            # ever does, and uncovering too early exposes whatever's
            # behind mpv (the desktop, on this non-headless build) for
            # the gap. A fixed delay was tried before (bumped 0.5s ->
            # 2.5s) but that's still just a guess - this waits as long
            # as actually needed, bounded by a timeout.
            #
            # The return value is now actually checked - confirmed
            # live as a genuine bug when it wasn't: this call already
            # existed, but its True/False result was silently ignored,
            # so a stream that took longer than the 12s timeout still
            # got uncovered anyway, exposing the desktop/terminal
            # behind it. A second, more patient attempt is tried
            # before giving up; if that also fails, the cover stays up
            # rather than exposing anything - a stuck cover is a far
            # smaller problem than a silently exposed desktop.
            _my_gen = switch_generation
            rendering_confirmed = wait_for_mpv_rendering(timeout=12.0)
            if not rendering_confirmed and switch_generation == _my_gen:
                print(f"[stream_start] mpv did not confirm rendering within 12s for "
                      f"'{req.name or req.url}' - giving it one more, longer attempt "
                      f"before uncovering")
                record_diagnostic_event("stream_render_slow",
                                  "did not confirm rendering within the initial timeout - "
                                  "retrying with a longer one", count_as_mpv_restart=False)
                rendering_confirmed = wait_for_mpv_rendering(timeout=20.0)

            if rendering_confirmed:
                # Small safety margin after log-confirmed rendering, before
                # uncovering - confirmed live that mpv's log line appearing
                # doesn't guarantee the compositor has painted a frame yet
                # (a sub-0.5s gap). RF mode is incidentally protected from
                # this same gap by mpv_running_for_rf only being set after
                # end_transition_cover() and only reaching the overlay on
                # its next status poll; stream mode's uncover condition has
                # no equivalent gate, so it needs this explicitly.
                time.sleep(0.3)
                end_transition_cover()
                record_diagnostic_event("user_stream_start", req.name or req.url)
            else:
                print(f"[stream_start] mpv still did not confirm rendering for "
                      f"'{req.name or req.url}' after a second, longer attempt - "
                      f"leaving the cover up rather than exposing whatever's underneath")
                record_diagnostic_event("stream_render_not_confirmed",
                                  f"mpv never confirmed rendering for '{req.name or req.url}' "
                                  f"- cover left up", count_as_mpv_restart=False)
        finally:
            tune_lock.release()
    threading.Thread(target=_kick_mpv, daemon=True).start()
    _tune_lock_handed_off = True

    # Remember this so we can resume automatically after any restart.
    save_last_state({
        "mode": "stream",
        "url": req.url,
        "name": current_stream_name
    })
    
    return {"success": True, "mode": "stream", "url": req.url, "name": current_stream_name}

@app.post("/api/stream/{name}", tags=["Streaming"],
          summary="Start a named stream",
          description="Looks up a stream by name in config and starts it.")
def start_named_stream(name: str):
    for s in config.get('streams', []):
        if s['name'].lower() == name.lower():
            return start_stream(StreamRequest(url=s['url'], name=s['name']))
    raise HTTPException(status_code=404, detail=f"Stream '{name}' not found")

@app.get("/api/streams", tags=["Streaming"],
         summary="List configured streams")
def list_streams():
    return {"streams": config.get('streams', [])}

@app.get("/api/streams/live", tags=["Streaming"],
         summary="Get currently live BATC streams",
         description="Returns cached live stream list from BATC. "
                     "Cache is refreshed automatically every hour, "
                     "or manually via POST /api/streams/refresh. "
                     "This avoids hammering the BATC API from multiple receivers.")
def list_live_streams():
    streams = get_batc_streams_cached()
    age = int(time.time() - _batc_cache_time)
    return {
        "streams": streams,
        "count": len(streams),
        "cache_age_seconds": age,
        "cache_expires_seconds": max(0, BATC_CACHE_TTL - age)
    }

@app.post("/api/remote/{index}/select", tags=["Streaming"],
          summary="Display a Slave Rx",
          description="Routes the chosen Slave's video to mpv. The Slave must be "
                      "enabled and must have been heard from, since its video is "
                      "identified by the address its status arrives from.")
def select_remote_source(index: int):
    if index < 0 or index >= len(remote_states):
        raise HTTPException(status_code=404, detail=f"No Slave at index {index}")
    st = remote_states[index]
    if not st["enabled"]:
        raise HTTPException(status_code=409, detail="That Slave is configured but not enabled")
    # Refused rather than attempted: without an address the relay cannot
    # tell this Slave's packets from any other's, so selecting it would
    # produce a black screen with nothing to explain it.
    if not st["addr"]:
        raise HTTPException(status_code=409,
                            detail="Nothing heard from that Slave yet — it must send status before its video can be identified")
    if not slave_relay.stats()["running"]:
        raise HTTPException(status_code=503,
                            detail=f"Slave video relay is not running: {slave_relay.bind_error or 'not started'}")

    slave_relay.select(index)
    # start_stream() below saves the URL, which says where mpv
    # should listen but not whose video belongs there. Saved after
    # it returns, so this write is the one that survives.
    _remote_resume_index = index
    # Handing off to start_stream() rather than restarting mpv here: it
    # already holds the lock discipline, the transition cover and the
    # render confirmation, and a second copy of that sequence would be a
    # second place for it to go wrong.
    result = start_stream(StreamRequest(
        url=f"udp://@:{REMOTE_VIDEO_OUT_PORT}",
        name=remote_display_name(index),
    ))
    save_last_state({
        "mode": "stream",
        "url": f"udp://@:{REMOTE_VIDEO_OUT_PORT}",
        "name": remote_display_name(index),
        "remote_index": _remote_resume_index,
    })
    # start_stream() sets the mode to "stream" because that is
    # what it does. A Slave is a receiver, so the mode is
    # corrected here, once the machinery that actually needed
    # borrowing — the lock hand-off and the transition cover —
    # has done its work.
    #
    # Safe after the call: _start_stream_impl sets the mode
    # before handing off to its background thread, and nothing
    # in that thread touches it again.
    global current_mode, displayed_receiver_id
    current_mode = "rf"
    displayed_receiver_id = REMOTE_RECEIVER_ID_BASE + index
    return result


DIVERSITY_WATCH_NOTE = ("In diversity mode - leave diversity first (tune a "
                        "single receiver) to watch one tuner")


@app.post("/api/receiver/{rid}/watch", tags=["RF Reception"],
          summary="Put a local receiver on screen",
          description="The local-tuner twin of a Remote Rx's Watch button. "
                      "Switches the picture without retuning anything: the "
                      "tuner keeps doing exactly what it was doing, and mpv "
                      "is pointed at it once its lock is confirmed.\n\n"
                      "Refused in diversity (leave it first by tuning a "
                      "single receiver), under Nona-Watch, which chooses "
                      "what is on screen itself, and outside RF mode, where "
                      "returning to a tuner means tuning it.")
def watch_local_receiver(rid: int):
    global displayed_receiver_id, mpv_running_for_rf, rf_tuned_at
    if rid not in (1, 2):
        raise HTTPException(status_code=404,
                            detail="Local receivers are 1 and 2; a Remote Rx "
                                   "uses /api/remote/{index}/select")
    if tri_watch_enabled:
        raise HTTPException(status_code=409,
                            detail="Nona-Watch is choosing what is on screen")
    if current_mode != "rf":
        raise HTTPException(status_code=409,
                            detail="Not in RF mode - tune or choose a preset "
                                   "to return to a receiver")
    # Justin, 1 Dec 2026: no Watch in diversity - leave it first. Watching
    # one tuner out of a combined pair, or the pair back from a Remote Rx,
    # both went wrong in testing (an unlocked eye over a good signal, Rx 2
    # marked on screen); a tune is the one clean way out of diversity.
    if diversity_enabled or diversity_tuned:
        raise HTTPException(status_code=409, detail=DIVERSITY_WATCH_NOTE)
    if rid == 2 and not picotuner_state_b.get("locked"):
        # Outside diversity and Tri-Watch nothing tunes Rx 2, so
        # watching it would be a cover with nothing behind it.
        raise HTTPException(status_code=409,
                            detail="Rx 2 is not locked on anything")
    target = 2 if rid == 2 else None
    if not tune_lock.acquire(timeout=5):
        raise HTTPException(status_code=503,
                            detail="Busy with a tune - try again")
    try:
        if displayed_receiver_id == target and mpv_running_for_rf:
            return {"ok": True, "receiver": rid, "changed": False}
        # The same hand-off a tune does, without the tune: raise the
        # cover, drop the old picture, and let rf_mpv_lifecycle_monitor
        # start mpv on the new receiver once its lock is confirmed. It
        # asks active_receiver() and current_rf_target_port(), which
        # both follow displayed_receiver_id, so nothing here has to
        # choose a port. rf_tuned_at makes it ignore the first 1.5 s,
        # so it cannot start mpv on the OLD receiver's lock state.
        start_transition_cover()
        displayed_receiver_id = target
        rf_tuned_at = time.time()
        kill_mpv()
        mpv_running_for_rf = False
    finally:
        tune_lock.release()
    return {"ok": True, "receiver": rid, "changed": True,
            "on_screen": active_receiver_id()}


@app.post("/api/streams/refresh", tags=["Streaming"],
          summary="Force refresh of BATC live stream list",
          description="Fetches a fresh copy from the BATC API immediately. "
                      "Use sparingly — the cache updates automatically every hour.")
def refresh_live_streams():
    global _batc_cache, _batc_cache_time
    try:
        _batc_cache = fetch_batc_streams_from_api()
        _batc_cache_time = time.time()
        return {"success": True, "count": len(_batc_cache), "refreshed_at": utc_now_iso()}
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"BATC API unavailable: {e}")

# ── API: Control ──────────────────────────────────────────────

# Privileged actions below are fire-and-forget by necessity - the server
# cannot wait around to report on its own reboot - so each checks its
# permissions first rather than returning a hopeful "ok" for something
# that never happens.
#
# The check asks about the COMMAND ABOUT TO RUN. It used to run
# 'sudo -n true', which asks whether /usr/bin/true may run without a
# password - a different question entirely. A drop-in granting only
# /sbin/reboot fails that test, so the fix these errors recommended did
# not satisfy the check that produced it, and the advice sent operators
# in a circle. 'sudo -n -l <cmd>' resolves the real command against the
# sudoers rules and reports whether it is permitted, without running it.
SUDO_CMDS = ("/sbin/reboot", "/usr/sbin/reboot",
             "/sbin/shutdown", "/usr/sbin/shutdown",
             "/sbin/poweroff", "/usr/sbin/poweroff",
             "/usr/sbin/rfkill", "/usr/bin/rfkill")

# ONE line, deliberately. The previous advice was three commands joined
# by newlines inside a JSON error detail; browsers collapse that to a
# single line, operators paste the lot, and 'tee' swallows the rest as
# filenames and reports "-c invalid argument" - confirmed in the field.
# A single &&-chained line survives being collapsed, and validates the
# rule with visudo before installing it, so a typo cannot lock anyone
# out of sudo.
SUDO_FIX = (
    "printf '%s ALL=(ALL) NOPASSWD: " + ", ".join(SUDO_CMDS) + "\\n' \"$USER\""
    " > /tmp/lynx.sudo && sudo visudo -c -f /tmp/lynx.sudo"
    " && sudo install -m 0440 -o root -g root /tmp/lynx.sudo /etc/sudoers.d/lynx"
    " && rm -f /tmp/lynx.sudo"
)


def sudo_ready(command):
    """True if `command` can be run under sudo without a password.

    'sudo -l <cmd>' resolves the command against the sudoers rules and
    exits 0 if it is permitted. It never executes it, so this is safe to
    call on 'reboot'.

    If that says no, fall back to the blanket 'sudo -n true' check this
    replaced. 'sudo -l <cmd>' has to resolve the command against the
    caller's PATH and is also subject to the sudoers 'listpw' policy, so
    it can report failure for reasons that have nothing to do with
    whether the command itself is permitted - confirmed in the field on a
    Pi where Reboot worked and Shutdown did not, despite both being
    runnable. Keeping the old check as a fallback means this function can
    only ever be MORE permissive than the behaviour it replaced, so a
    stricter resolver can never take away a button that used to work.
    The precision is a bonus, not something worth a regression for."""
    for probe in (["sudo", "-n", "-l", command], ["sudo", "-n", "true"]):
        try:
            if subprocess.run(probe, capture_output=True,
                              timeout=5).returncode == 0:
                return True
        except Exception:
            continue
    return False


def power_action(argv, what):
    """Reboot or power off, and say so if it doesn't happen.

    On success this process is killed mid-call, so anything reached
    afterwards is by definition a failure. Under a bare Popen that
    failure was discarded, which is what made a refusing Reboot button
    indistinguishable from a working one and turned a one-line error into
    a two-day hunt. sudo and systemd both explain themselves perfectly
    well on stderr; the only bug was nobody listening.

    Always passes -i. Power actions go through logind, which can refuse
    while a user is logged in on seat0 - permanently true on a receiver,
    where pi is auto-logged-in running the desktop - and being root does
    not override it. Observed once in the field, refusing with exactly
    that message and recommending -i itself; not reproducible on demand
    afterwards, so the trigger is not fully understood. -i costs nothing
    when it is unnecessary and is decisive when it is not, which is the
    right trade for something that has to work unattended on a hilltop.

    poweroff rather than `shutdown -h now`: same systemd action, but
    shutdown has no -i. Both are already granted with any arguments by
    /etc/sudoers.d/lynx, so this needs no rule change."""
    r = subprocess.run(["sudo", *argv], capture_output=True, text=True)
    msg = (r.stderr or r.stdout or "").strip() or "no output"
    print(f"[power] {what} did not happen (exit {r.returncode}): {msg}")
    record_diagnostic_event("power_action_failed",
                            f"{what}: exit {r.returncode}: {msg}",
                            count_as_mpv_restart=False)
    return False


def sudo_error(problem):
    """A 500 that says what failed, what still stands, and how to fix it
    permanently - in a form that survives being rendered as one line."""
    return HTTPException(
        status_code=500,
        detail=(f"{problem} Passwordless sudo isn't configured for this user. "
                f"Re-running install.sh sets this up, or paste this single "
                f"command on the Pi over SSH:\n\n{SUDO_FIX}"))


@app.post("/api/stop", tags=["Control"],
          summary="Stop current reception/stream")
def stop():
    stop_current()
    return {"success": True, "mode": "idle"}

@app.post("/api/restart", tags=["Control"],
          summary="Reboot the Pi",
          description="Reboots the entire Raspberry Pi (not just the Lynx "
                      "software) via 'sudo reboot'. Takes roughly 30-60 "
                      "seconds for the Pi to come back up and be reachable "
                      "again. Requires the user Lynx runs as to have "
                      "passwordless sudo for this command - the default on "
                      "standard Raspberry Pi OS. Checked synchronously "
                      "before responding, rather than assumed.")
def restart_lynx():
    # Checked before responding: the reboot below is fire-and-forget by
    # necessity, so without this a missing sudo rule would return a
    # false "success" and nothing would happen, with no way for the
    # operator to know why. See sudo_ready() for why it tests the real
    # command rather than sudo in general.
    if not sudo_ready("reboot"):
        raise sudo_error("The Pi was NOT rebooted.")

    def _do_reboot():
        time.sleep(1.0)  # let this HTTP response actually reach the browser first
        power_action(["reboot", "-i"], "reboot")
    threading.Thread(target=_do_reboot, daemon=True).start()
    return {"success": True, "message": "Rebooting the Pi - back in about a minute"}

@app.post("/api/shutdown", tags=["Control"],
          summary="Shut down (power off) the Pi",
          description="Gracefully stops current reception, then powers off "
                      "the entire Raspberry Pi via 'sudo poweroff -i'. "
                      "Unlike Reboot, the Pi does NOT come back up on its "
                      "own afterwards - it needs power physically cycled "
                      "(or a remote power switch) to bring the receiver "
                      "back. Same passwordless-sudo requirement as Reboot, "
                      "checked synchronously before responding for the same "
                      "reason: a fire-and-forget shutdown can't report back "
                      "if it's actually going to work.")
def shutdown_pi():
    if not sudo_ready("shutdown"):
        raise sudo_error("The Pi was NOT shut down.")

    stop_current()  # graceful cover-up + mpv stop first, same as the Stop button

    def _do_shutdown():
        time.sleep(1.5)  # let this HTTP response actually reach the browser first
        # run() with captured output, not a bare Popen. On success this
        # process is killed mid-call and nothing below runs, so the only
        # way execution continues past here is failure - which under
        # Popen was discarded entirely, leaving a Shutdown button that
        # stopped playback, reported success, and left the Pi running,
        power_action(["poweroff", "-i"], "shutdown")
    threading.Thread(target=_do_shutdown, daemon=True).start()
    return {"success": True, "message": "Shutting down - the Pi will power off shortly and will NOT restart on its own."}

@app.post("/api/app_stop", tags=["Control"],
          summary="Stop the Lynx app, back to the desktop",
          description="Gracefully stops current reception, then closes the "
                      "Lynx app itself (and its overlay) entirely, leaving "
                      "the Pi running and returning to its desktop - unlike "
                      "Stop, which only stops reception, and unlike Reboot/"
                      "Shutdown, which restart or power off the whole Pi. "
                      "Kills by process name rather than a tracked PID, "
                      "since the overlay is started independently of this "
                      "app rather than launched by it - works regardless of "
                      "how both were originally started. NOTE: if something "
                      "is separately supervising these processes with "
                      "auto-restart (e.g. a systemd service configured with "
                      "Restart=always), they may simply relaunch a moment "
                      "later - that would need stopping at the supervisor "
                      "level instead, not from here.")
def app_stop():
    stop_current()  # graceful cover-up + mpv stop first

    def _do_app_stop():
        time.sleep(1.0)  # let this HTTP response actually reach the browser first
        subprocess.run(["pkill", "-f", "lynx_overlay.py"])
        subprocess.run(["pkill", "-f", "lynx_app.py"])
        os._exit(0)  # hard exit - simpler and more reliable here than trying
                      # to gracefully unwind uvicorn's own event loop for what
                      # is, by design, an abrupt full stop
    threading.Thread(target=_do_app_stop, daemon=True).start()
    return {"success": True, "message": "Stopping Lynx - returning to the desktop."}

class VolumeRequest(BaseModel):
    level: int  # 0-100

@app.get("/api/volume", tags=["Control"],
         summary="Get current playback volume",
         description="Returns mpv's current volume, 0-100. 100 is unity "
                     "gain (no amplification/attenuation) — the correct "
                     "reference point for content already mastered to "
                     "EBU R128 standards, where a 24-bit source's normal "
                     "programme level sits around -18 dBFS.")
def get_volume():
    result = mpv_query({"command": ["get_property", "volume"]})
    if result and result.get("error") == "success":
        return {"success": True, "level": round(result.get("data", 100))}
    return {"success": False, "level": None}

@app.post("/api/volume", tags=["Control"],
          summary="Set playback volume",
          description="0-100, applied immediately via mpv's IPC socket. "
                      "100 is unity gain — see GET /api/volume for the "
                      "EBU R128 reference rationale. This only changes "
                      "the volume for the current session; use "
                      "POST /api/volume/default to change the level "
                      "applied automatically on every future startup.")
def set_volume(req: VolumeRequest):
    global current_volume
    level = max(0, min(100, req.level))
    current_volume = level
    mpv_cmd({"command": ["set_property", "volume", level]})
    return {"success": True, "level": level}

@app.post("/api/volume/default", tags=["Control"],
          summary="Set the default boot-time volume",
          description="Persists to lynx_config.yaml so this level is "
                      "applied automatically every time Lynx starts, "
                      "not just for the current session.")
def set_default_volume(req: VolumeRequest):
    level = max(0, min(100, req.level))
    config.setdefault('audio', {})['default_volume'] = level
    save_config(config)
    return {"success": True, "default_volume": level}

class LnbPsuRequest(BaseModel):
    plug: str                       # "a" or "b"
    voltage: Optional[str] = None   # "off"/"lo"/"hi" - omit to leave voltage unchanged
    tone: Optional[bool] = None     # Hi-Band LO tone - omit to leave tone unchanged

@app.get("/api/lnb_psu", tags=["Control"],
         summary="Get the current LNB PSU voltage/tone for both plugs",
         description="Returns the Picotuner's own last-reported LNB "
                     "supply state for each plug (voltage + Hi-Band "
                     "tone), parsed from its status broadcast - falls "
                     "back to the last-commanded value if that "
                     "broadcast field is ever briefly unavailable.")
def get_lnb_psu():
    return {
        "plug_a": current_lnb_psu_a, "plug_a_tone": current_lnb_tone_a,
        "plug_b": current_lnb_psu_b, "plug_b_tone": current_lnb_tone_b,
    }

@app.post("/api/lnb_psu", tags=["Control"],
          summary="Set the LNB PSU voltage and/or tone for one plug",
          description="voltage: off/lo (13V, Vertical)/hi (18V, "
                      "Horizontal - the correct setting for Amateur "
                      "TV). tone: Hi-Band LO (almost never needed for "
                      "Amateur TV - default is Lo-Band/off). Either "
                      "can be omitted to change only the other, "
                      "leaving the current value of whichever is "
                      "omitted untouched. Combined into the "
                      "Picotuner's own single VGX=/VGY= command value "
                      "(off/lo/hi/lot/hit) and sent immediately, "
                      "independent of any tune command - deliberately "
                      "persistent rather than tied to a preset, since "
                      "an LNB is normally meant to stay powered "
                      "continuously once connected. Also saved to "
                      "config so it's correctly re-applied on every "
                      "future Lynx startup, since the Picotuner's own "
                      "remote settings aren't guaranteed to survive "
                      "its own power cycle. Toggling tone while "
                      "voltage is currently off only updates the "
                      "stored preference - there's no voltage to "
                      "apply a tone to yet.")
def set_lnb_psu(req: LnbPsuRequest):
    global current_lnb_psu_a, current_lnb_psu_b, current_lnb_tone_a, current_lnb_tone_b
    plug = req.plug.lower()
    if plug not in ("a", "b"):
        return {"success": False, "error": "plug must be 'a' or 'b'"}

    cur_voltage = current_lnb_psu_a if plug == "a" else current_lnb_psu_b
    cur_tone = current_lnb_tone_a if plug == "a" else current_lnb_tone_b
    new_voltage = req.voltage.lower() if req.voltage is not None else cur_voltage
    new_tone = req.tone if req.tone is not None else cur_tone
    if new_voltage not in ("off", "lo", "hi"):
        return {"success": False, "error": "voltage must be 'off'/'lo'/'hi'"}

    # "off" always means genuinely off, regardless of the stored tone
    # preference - tone is only meaningful once voltage is actually on.
    combined = new_voltage if new_voltage == "off" else (new_voltage + ("t" if new_tone else ""))

    if plug == "a":
        picotuner_cmd(f"[to@wh] vgx={combined}")
        current_lnb_psu_a, current_lnb_tone_a = new_voltage, new_tone
    else:
        picotuner_rcv2_cmd(f"[to@wh] vgy={combined}", config['picotuner'])
        current_lnb_psu_b, current_lnb_tone_b = new_voltage, new_tone

    config.setdefault('lnb_psu', {})[f'plug_{plug}'] = new_voltage
    config.setdefault('lnb_psu', {})[f'plug_{plug}_tone'] = new_tone
    save_config(config)
    return {"success": True, "plug": plug, "voltage": new_voltage, "tone": new_tone}

@app.get("/api/update/status", tags=["Configuration"],
         summary="Current version and update-check status",
         description="Populates current_version on first call (local-"
                     "only, no network needed) if not already known. "
                     "Does NOT itself check for updates - that stays "
                     "fully manual (see POST /api/update/check) and "
                     "never runs automatically, since not every Lynx "
                     "receiver is reliably online. current_version is "
                     "'unknown' only if git itself isn't available or "
                     "this isn't a git checkout at all.")
def get_update_status():
    ensure_current_version()
    return update_state

@app.post("/api/update/check", tags=["Configuration"],
          summary="Check for updates now",
          description="Safe and read-only - runs git fetch and compares "
                      "against the remote. This is the ONLY way a check "
                      "ever happens - deliberately no automatic/"
                      "background checking, since not every Lynx "
                      "receiver is reliably online and this must never "
                      "touch the network on its own. Never applies "
                      "anything.")
def post_update_check():
    check_for_updates()
    return update_state

def refresh_dependencies(context):
    """Re-run install.sh --deps-only, so OS packages and every one of
    Lynx's own apt/pip dependencies are re-confirmed against whatever
    code is now checked out - not just Lynx's own source.

    Extracted from post_update_apply(), which was the only caller, so
    that post_update_channel() can use the identical logic rather than
    a second copy of it. That mattered in practice: a channel switch
    checks out an ENTIRELY different branch, which is far more likely
    to need a dependency the running system has never had than an
    ordinary same-branch pull is, and it was the one path that never
    refreshed anything. A receiver switched from stable to beta landed
    on beta code with a stable machine's setup underneath it.

    Delegates to install.sh rather than duplicating its lists here -
    install.sh is itself pulled fresh as part of the same update, so
    this always runs the current, correct list, maintained in one
    place.

    install.sh needs sudo for apt, for writing to /etc, for
    everything. A receiver without passwordless sudo cannot run it
    non-interactively at all - and an earlier attempt to let it try
    anyway, on the theory that install.sh is what configures
    passwordless sudo, was simply wrong: install.sh needs sudo to
    write the sudoers file, so it can never bootstrap the permission
    it depends on. `sudo apt update` inside the script asked for a
    password, found no terminal to ask on because it was running
    inside this process, and sat there until the 1200s timeout - a
    twenty-minute silent hang in place of an immediate, honest
    refusal. Confirmed in the field.

    So: if sudo is unavailable, skip the dependency step rather than
    hang on it. The pull or checkout has already succeeded by this
    point, so the code IS updated either way; what is lost is only the
    OS/dependency refresh.

    The BLANKET check, deliberately - not sudo_ready(), and not any
    single command. install.sh runs apt, writes to /etc and more, so
    "may I run one specific command" answers the wrong question. A
    receiver carrying only a narrow rule - the /etc/sudoers.d/
    lynx-reboot left by the old manual instructions, which grants
    reboot and nothing else - passes sudo_ready("reboot") happily and
    then hangs in apt, which is exactly the case this is here to
    catch.

    Never raises: callers reboot afterwards regardless, because on a
    narrow-rule receiver rebooting is permitted even though the
    installer is not, and skipping the refresh should not cost the
    restart as well.
    """
    try:
        can_run_installer = subprocess.run(
            ["sudo", "-n", "true"], capture_output=True,
            timeout=5).returncode == 0
    except Exception:
        can_run_installer = False

    if not can_run_installer:
        print(f"[{context}] passwordless sudo is not configured for this "
              "user - skipping the dependency refresh, which needs "
              "sudo throughout and would stop at a password prompt "
              "with no terminal to answer it. The code IS updated. "
              "Run ~/lynx/install.sh by hand once, from a terminal "
              "where you can type your password, to sort this "
              "permanently. Still attempting the reboot below.")
        record_diagnostic_event("update_deps_skipped_no_sudo",
                                f"{context}: dependency refresh skipped - "
                                "no passwordless sudo",
                                count_as_mpv_restart=False)
        try:
            p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "logs", "update.log")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} {context}: "
                        "dependency refresh SKIPPED, no passwordless sudo. "
                        "Run ~/lynx/install.sh --deps-only in a terminal.\n")
        except Exception:
            pass
        return

    # The output goes to ~/lynx/logs/update.log (the one before kept as
    # update.prev.log), not to Lynx's log in /tmp: the reboot straight
    # after wiped /tmp, so a failed refresh left no trace (Gareth's Pi 5,
    # 12 Nov 2026: Update Now ran, wf-recorder never built, and nothing
    # said why).
    here = os.path.dirname(os.path.abspath(__file__))
    log_path = os.path.join(here, "logs", "update.log")
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        if os.path.exists(log_path):
            os.replace(log_path, log_path.replace(".log", ".prev.log"))
        log = open(log_path, "w", buffering=1)
    except Exception:
        log = None

    def note(line):
        print(f"[{context}] {line}")
        if log:
            log.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")

    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    env["LYNX_DIR"] = here
    out = log or subprocess.DEVNULL

    def run(cmd, timeout):
        # stdin closed, belt and braces. The blanket check above says
        # this user has sudo, but it does not promise every command
        # install.sh runs is covered by the same rule - and a sudo that
        # decides to prompt with an inherited stdin waits for an answer
        # that cannot come. With no stdin it fails immediately instead,
        # which the timeout then does not have to catch twenty minutes
        # later.
        try:
            rc = subprocess.run(cmd, env=env, timeout=timeout,
                                stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT).returncode
        except Exception as e:
            note(f"{' '.join(cmd)}: did not finish ({e})")
            return False
        note(f"{' '.join(cmd)}: exit {rc}")
        return rc == 0

    note(f"dependency refresh ({context})")
    installer_ok = run(["bash", os.path.join(here, "install.sh"),
                        "--deps-only"], 1200)

    # install.sh runs under `set -e`, and the SRT screen output's pieces
    # come at the very end of its --deps-only path: any earlier step
    # failing (apt, pip), or the timeout above, stopped it before they
    # were built. They depend on none of those steps, so when the
    # installer did not finish they are run here on their own. Each
    # checks first and returns at once when already done.
    if not installer_ok:
        note("installer did not finish: building the SRT screen output on its own")
        if lynx_platform.IS_ROCK:
            run(["bash", os.path.join(here, "install", "rock5t.sh")], 1800)
        else:
            run(["bash", os.path.join(here, "install",
                                      "build_wf_recorder.sh")], 900)
            run(["python3", os.path.join(here, "install",
                                         "lynx_labwc_srt_keys.py")], 60)
    note("dependency refresh done")
    if log:
        log.close()

@app.post("/api/update/apply", tags=["Configuration"],
          summary="Pull the latest code and reboot",
          description="Fails safely: if git pull fails for any reason "
                      "(no network, local changes conflicting, etc), "
                      "this returns an error and nothing is touched - "
                      "no reboot is triggered unless the pull itself "
                      "succeeded cleanly first. Reboots the whole Pi "
                      "(same mechanism as the Reboot button) rather than "
                      "just restarting the Lynx process - deliberately "
                      "chosen (2026-07-31) over relying on systemd's "
                      "Restart=always, since the lynx.service unit's "
                      "auto-start currently has a known, unresolved issue "
                      "on labwc (graphical-session.target never "
                      "activating). A full reboot reliably brings Lynx "
                      "back up regardless via the proven autostart line, "
                      "at the cost of being slower than a simple process "
                      "restart would be.")
def post_update_apply():
    branch = get_update_branch()

    # Defensive: git pull merges into whatever's CURRENTLY checked out
    # locally, not necessarily the branch actually named in the
    # command below - if the local checkout ever drifted out of sync
    # with the configured channel (shouldn't normally happen, since
    # POST /api/update/channel always does an explicit checkout
    # whenever the channel itself changes, but worth guarding against
    # regardless given the stakes: a mismatched pull here could
    # silently merge beta content into what's meant to be a stable
    # checkout, or vice versa), self-heal by checking out the correct
    # branch first rather than trusting it's already right.
    ok, current_branch = git_cmd("branch", "--show-current")
    if ok and current_branch and current_branch != branch:
        print(f"[update] local branch '{current_branch}' doesn't match configured "
              f"channel's branch '{branch}' - checking out the correct one first")
        ok, err = git_cmd("checkout", branch)
        if not ok:
            raise HTTPException(status_code=502,
                detail=f"Update failed: local checkout ('{current_branch}') didn't match "
                       f"the configured channel ('{branch}'), and switching to it failed: {err}")

    ok, pull_output = git_cmd("pull", "--ff-only", "origin", branch)
    if not ok:
        raise HTTPException(status_code=502,
            detail=f"Update failed, nothing was changed: {pull_output}")

    # Refresh state immediately so a client that doesn't reload fast
    # enough after the reboot at least sees the truth if it asks again.
    update_state["update_available"] = False
    update_state["commits_behind"] = 0
    update_state["new_commits"] = []

    # Whether the dependency step can run at all is decided HERE, not
    # inside the thread, and on the BLANKET check rather than a specific
    # command.
    #
    # install.sh needs sudo for apt, for writing to /etc, for everything.
    # A receiver without passwordless sudo cannot run it non-interactively
    # at all - and an earlier attempt to let it try anyway, on the theory
    # that install.sh is what configures passwordless sudo, was simply
    # wrong: install.sh needs sudo to write the sudoers file, so it can
    # never bootstrap the permission it depends on. That attempt made
    # things worse rather than better. `sudo apt update` inside the
    # script asked for a password, found no terminal to ask on because it
    # was running inside this process, and sat there until the 1200s
    # timeout - a twenty-minute silent hang in place of an immediate,
    # honest refusal. Confirmed in the field.
    #
    # So: if sudo is unavailable, skip the dependency step rather than
    # hang on it. The pull has already succeeded, so the code IS updated
    # either way; what is lost is only the OS/dependency refresh.
    #
    # The BLANKET check, deliberately - not sudo_ready(), and not any
    # single command. install.sh runs apt, writes to /etc and more, so
    # "may I run one specific command" answers the wrong question. A
    # receiver carrying only a narrow rule - the /etc/sudoers.d/lynx-reboot
    # left by the old manual instructions, which grants reboot and
    # nothing else - passes sudo_ready("reboot") happily and then hangs
    # in apt, which is exactly the case this is here to catch.
    #
    # The reboot below is judged separately and always attempted, because
    # on that same narrow-rule receiver rebooting is permitted even
    # though the installer is not. Skipping the refresh should not cost
    # the restart as well.
    def _do_reboot():
        time.sleep(1.0)  # let this HTTP response actually reach the browser first
        refresh_dependencies("update")
        # Captured, not a bare Popen. This usually succeeds and kills the
        # process mid-call - meaning anything reached below is a genuine
        # failure, and worth saying out loud rather than discarding. An
        # The code is already updated at this point, so a refusal here
        # costs only the restart - which the log line says, so nobody
        # concludes the update itself failed.
        if not power_action(["reboot", "-i"], "post-update reboot"):
            print("[update] the code IS updated - reboot manually to run "
                  "the new version")
    threading.Thread(target=_do_reboot, daemon=True).start()

    return {"result": "ok",
            "message": "Update pulled successfully - now updating OS packages and rebooting (this can take a few minutes). If the Pi has not restarted after a few minutes, the update is still applied - reboot it manually to run the new version.",
            "pull_output": pull_output}

class UpdateChannelRequest(BaseModel):
    channel: str   # 'stable' or 'beta'

@app.post("/api/update/channel", tags=["Configuration"],
          summary="Switch update channel (stable/beta) and reboot",
          description="Per Justin's own request, mirroring BATC Portsdown's "
                      "existing beta-channel model: lets Lynx track a "
                      "separate 'beta' branch of newer, less-proven code "
                      "instead of the normal stable one, for anyone who "
                      "wants to experiment - switchable back to stable at "
                      "any time. Unlike a normal update (POST /api/update/"
                      "apply, which pulls within whatever branch is "
                      "already checked out), switching channels means "
                      "actually checking out a DIFFERENT branch entirely - "
                      "git checkout, not git pull. Fails safely: if the "
                      "fetch or checkout fails for any reason, this "
                      "returns an error and nothing is touched - no "
                      "reboot is triggered unless the switch itself "
                      "succeeded cleanly first.")
def post_update_channel(req: UpdateChannelRequest):
    global config
    if req.channel not in ("stable", "beta"):
        raise HTTPException(status_code=400,
            detail="channel must be 'stable' or 'beta'")

    target_branch = "beta" if req.channel == "beta" else get_default_branch()

    # Make sure the remote branch's latest content is actually known
    # locally before trying to check it out - a plain `git checkout
    # -B x origin/x` against a stale/never-fetched remote ref would
    # otherwise silently land on old content rather than genuinely
    # failing, which would be a much more confusing failure mode than
    # this fetch simply erroring out cleanly if the branch doesn't
    # exist or the network's unreachable.
    ok, err = git_cmd("fetch", "origin", target_branch)
    if not ok:
        raise HTTPException(status_code=502,
            detail=f"Could not fetch the '{target_branch}' branch: {err}")

    # -B creates the local branch if it doesn't exist yet (first time
    # ever switching to beta) or forcibly resets it to exactly match
    # the remote if it does (switching back again later, possibly
    # after diverging locally somehow) - one command handles both
    # cases identically rather than needing to detect which applies.
    ok, err = git_cmd("checkout", "-B", target_branch, f"origin/{target_branch}")
    if not ok:
        raise HTTPException(status_code=502,
            detail=f"Could not switch to the '{target_branch}' branch: {err}")

    # Persist the choice - same read-fresh-from-disk, write-via-tmp-
    # then-replace pattern as every other config write in this file,
    # now under the same shared lock as all of them (see
    # _config_write_lock's own comment by CONFIG_PATH).
    with _config_write_lock:
        with open(CONFIG_PATH) as f:
            on_disk = yaml.safe_load(f)
        on_disk.setdefault('update', {})['channel'] = req.channel
        tmp_path = str(CONFIG_PATH) + ".tmp"
        with open(tmp_path, 'w') as f:
            yaml.safe_dump(on_disk, f, default_flow_style=False, sort_keys=False)
        os.replace(tmp_path, CONFIG_PATH)
        config = on_disk

    # Refresh state immediately, same reasoning as post_update_apply()
    # above - a client that doesn't reload fast enough after the
    # reboot at least sees the truth if it asks again.
    update_state["current_version"] = detect_current_version()
    update_state["channel"] = req.channel
    update_state["update_available"] = False
    update_state["commits_behind"] = 0
    update_state["new_commits"] = []

    # Same passwordless-sudo check, and for the same reason, as Reboot/
    # update-apply above: a fire-and-forget reboot can't report back
    # if it silently fails to actually happen. The channel switch has
    # already succeeded by this point though, so a failed check here
    # still leaves the code genuinely on the new channel - just not
    # yet running - which the error message says explicitly.
    if not sudo_ready("reboot"):
        raise sudo_error(f"Switched to the '{req.channel}' channel successfully, "
                         "but the Pi could not be rebooted automatically. The "
                         "switch IS applied - reboot manually to run it.")

    def _do_reboot():
        time.sleep(1.0)  # let this HTTP response actually reach the browser first
        # Same dependency refresh as a normal update, and needed MORE
        # here, not less: this has just checked out a different branch
        # entirely, so the running system's packages and setup were
        # installed for other code. install.sh's own startup-mechanism
        # migration sits above its --deps-only exit for the same
        # reason, so a receiver switched from stable lands correctly
        # rather than on whatever the old branch left behind.
        refresh_dependencies("channel switch")
        power_action(["reboot", "-i"], "channel-switch reboot")
    threading.Thread(target=_do_reboot, daemon=True).start()

    return {"result": "ok", "channel": req.channel,
            "message": f"Switched to the '{req.channel}' channel - rebooting the Pi now."}

@app.post("/api/wifi/kill", tags=["Control"],
          summary="Disable WiFi entirely (rfkill block)",
          description="For sites where WiFi is causing problems "
                      "(power-save driver bugs, or roaming onto a "
                      "second saved network and breaking the "
                      "Picotuner/Knobler's local UDP broadcast "
                      "discovery) - disables the WiFi radio "
                      "completely via rfkill. Does NOT touch wired "
                      "Ethernet. WARNING: if this Pi is only reachable "
                      "over WiFi, this will cut off Web UI access "
                      "until WiFi is re-enabled locally or via SSH.")
def kill_wifi():
    if not sudo_ready("rfkill"):
        raise sudo_error("WiFi was NOT disabled.")
    result = subprocess.run(["sudo", "rfkill", "block", "wifi"],
                             capture_output=True, text=True, timeout=5)
    if result.returncode != 0:
        raise HTTPException(status_code=502, detail=f"Failed to disable WiFi: {result.stderr}")
    return {"result": "ok", "message": "WiFi disabled."}

@app.post("/api/wifi/restore", tags=["Control"],
          summary="Re-enable WiFi (rfkill unblock)",
          description="Reverses Kill WiFi.")
def restore_wifi():
    if not sudo_ready("rfkill"):
        raise sudo_error("WiFi was NOT re-enabled.")
    result = subprocess.run(["sudo", "rfkill", "unblock", "wifi"],
                             capture_output=True, text=True, timeout=5)
    if result.returncode != 0:
        raise HTTPException(status_code=502, detail=f"Failed to re-enable WiFi: {result.stderr}")
    return {"result": "ok", "message": "WiFi re-enabled."}

class DefaultBootRequest(BaseModel):
    # type tells the two kinds of fallback apart. Absent means "rf", so
    # an existing config and every existing caller keep working.
    type: str = "rf"
    # Optional now: a DVB-T2 default has neither, and required fields
    # would have the request rejected before the endpoint ever saw it.
    freq: Optional[int] = None
    sr: Optional[int] = None
    plug: str = "a"
    lnb_lo_khz: int = 0
    # DVB-T2 (type="dvbt"). Hz rather than kHz, matching the device's
    # own API and the dvbt preset type.
    freq_hz: Optional[int] = None
    modulation: Optional[str] = None
    program: Optional[str] = None

@app.post("/api/boot-default", tags=["Control"],
          summary="Set the default boot-time RF preset",
          description="Persists a frequency/SR/plug/LNB combination as "
                      "the fallback tune used on startup whenever there "
                      "is no valid previous state to resume (e.g. a "
                      "genuinely first boot, or a corrupted state file). "
                      "On any restart Lynx first tries to resume exactly "
                      "what it was last doing — this is only the safety "
                      "net for when that isn't possible.")
def set_boot_default(req: DefaultBootRequest):
    # A type, because the fallback can now be either kind of tuner and
    # the resume has to tell them apart. Absent means "rf", so an
    # existing config file keeps working untouched.
    if req.type == "dvbt":
        config['default_boot_preset'] = {
            "type": "dvbt",
            "freq_hz": req.freq_hz,
            "modulation": req.modulation,
            "program": req.program,
        }
        save_config(config)
        return {"success": True,
                "default_boot_preset": config['default_boot_preset']}
    config['default_boot_preset'] = {
        "freq": req.freq, "sr": req.sr, "plug": req.plug, "lnb_lo_khz": req.lnb_lo_khz
    }
    save_config(config)
    return {"success": True, "default_boot_preset": config['default_boot_preset']}

@app.get("/api/boot-default", tags=["Control"],
         summary="Get the current default boot-time RF preset")
def get_boot_default():
    return config.get('default_boot_preset')

# ── API: Configuration ────────────────────────────────────────
@app.get("/api/config", tags=["Configuration"],
         summary="Get current configuration")
def get_config():
    # The effective max_height is filled in when the file has none:
    # the config page round-trips it, and falling back to 1080 there
    # would cap a ROCK 5T at 1080 the first time Screen was saved.
    display = dict(config.get('display') or {})
    display.setdefault('max_height', display_max_height())
    return {**config, 'display': display}

@app.post("/api/config", tags=["Configuration"],
          summary="Save site and/or Picotuner configuration",
          description="Updates only the submitted sections, preserving everything else "
                      "(presets, streams, and all other settings) completely untouched.")
def update_config(req: ConfigUpdateRequest):
    global config
    # Everything below is one atomic read-modify-write-replace cycle,
    # held under the shared _config_write_lock (see its own comment by
    # CONFIG_PATH) - without this, a GNSS confirmed-fix write landing
    # mid-way through this handler could either corrupt the shared tmp
    # file both writers use, or silently discard whichever save
    # completed second. Confirmed as a real, reported failure: QRZ
    # logging stopped entirely after GNSS and a Config page save
    # happened to land close together during testing.
    with _config_write_lock:
        # Read the actual on-disk file fresh, not the in-memory config -
        # avoids clobbering anything changed directly on disk since the
        # last reload, and guarantees every other section (presets,
        # streams, ryde, relay, dial, web, diversity,
        # default_boot_preset) is preserved byte-for-byte.
        with open(CONFIG_PATH) as f:
            on_disk = yaml.safe_load(f)

        picotuner_changed = False
        if req.site is not None:
            on_disk.setdefault('site', {}).update(req.site.model_dump())
        if req.picotuner is not None:
            new_pt = req.picotuner.model_dump(exclude_none=True)
            if new_pt.get('receivers') not in (None, 'share', 'protect'):
                new_pt.pop('receivers')
            # receivers (share/protect) is read live by the tuning watchdog
            # and the presence responder: changing it needs no restart.
            restart_part = {k: v for k, v in new_pt.items() if k != 'receivers'}
            picotuner_changed = on_disk.get('picotuner', {}) != {**on_disk.get('picotuner', {}), **restart_part}
            on_disk.setdefault('picotuner', {}).update(new_pt)

        diversity_changed = False
        if req.diversity is not None:
            new_div = req.diversity.model_dump(exclude_none=True)
            # update() merges these in without disturbing enabled/
            # combiner_out_port/rcv1_plug/rcv2_plug, which this endpoint
            # never sees or sends. exclude_none above means a save from
            # either the MER-hysteresis card or the hard-freeze-recovery
            # card only touches its own fields, leaving the other
            # untouched, rather than requiring every field from both on
            # every single save.
            current_div = on_disk.get('diversity', {})
            # Only the MER-hysteresis fields actually require a restart -
            # they're passed as combiner CLI args, read once at process
            # launch. The hard_freeze_breaker_* fields are read fresh from
            # config on every check (mpv_drift_monitor's own loop) and take
            # effect immediately. Checked only against keys THIS request
            # actually included - otherwise a breaker-only save would
            # compare its own absent MER keys (None) against their real,
            # unrelated saved values and wrongly report a restart needed.
            RESTART_NEEDED_KEYS = ('mer_switch_dwell_secs', 'mer_switch_margin_db')
            diversity_changed = any(
                k in new_div and current_div.get(k) != new_div.get(k) for k in RESTART_NEEDED_KEYS
            )
            on_disk.setdefault('diversity', {}).update(new_div)

        # Notifications: none of these ever require a restart. QRZ/Slack/
        # Companion settings are re-read fresh on every poll (NotificationManager
        # holds a getter, not a captured config reference). The GPIO pin object
        # itself is also rebuilt automatically the moment its pin/polarity
        # config changes (see NotificationManager._poll_tx_pin's cfg_key check) -
        # so even that takes effect live, no restart needed.
        if req.notifications_qrz is not None:
            on_disk.setdefault('notifications', {}).setdefault('qrz', {}).update(
                req.notifications_qrz.model_dump())
        if req.notifications_slack is not None:
            on_disk.setdefault('notifications', {}).setdefault('slack', {}).update(
                req.notifications_slack.model_dump())
        if req.notifications_companion is not None:
            on_disk.setdefault('notifications', {}).setdefault('companion', {}).update(
                req.notifications_companion.model_dump())
        if req.notifications_gpio_tx is not None:
            on_disk.setdefault('notifications', {}).setdefault('gpio_tx', {}).update(
                req.notifications_gpio_tx.model_dump())

        # Display: takes effect live, no restart - the overlay picks this
        # up on its own next /api/status poll (a few seconds), same as
        # portable_locator and the notification settings above.
        if req.quicklynx is not None:
            on_disk.setdefault('quicklynx', {}).update(req.quicklynx.model_dump())

        if req.display is not None:
            on_disk.setdefault('display', {}).update(req.display.model_dump())

        # pathfinder: merges only the three fields the form sends, leaving
        # min_span_km/max_span_km/max_distance_km untouched - the form never
        # sees them, and a blind update() would wipe them.
        if req.pathfinder is not None:
            on_disk.setdefault('pathfinder', {}).update(req.pathfinder.model_dump())

        if req.lynx_bar is not None:
            on_disk.setdefault('lynx_bar', {}).update(req.lynx_bar.model_dump())
        if req.osd is not None:
            on_disk.setdefault('osd', {}).update(req.osd.model_dump())

        # tri_watch: rebuilds just the `sources` list and top-level
        # `enabled` flag from whichever of Rx1/Rx2/stream are actually
        # enabled in the submitted form - every other tri_watch field
        # (settling_seconds, lock_confirm_seconds, notification_duration_secs,
        # rf_notification_template) is left completely untouched, since
        # this form never sees or sends them. Always needs a restart to
        # take effect - tri_watch's own probes/arbitrator are set up once
        # at process start from this exact list, unlike most other
        # sections here which are re-read live.
        tri_watch_changed = req.tri_watch is not None
        if req.tri_watch is not None:
            new_sources = []
            # Every existing tri_watch reader (get_tri_watch_status, the
            # arbitrator loop, startup tune, the port drainer sync) checks
            # src_cfg.get('enabled', False) on each individual source dict
            # - defaulting to False if that key is absent entirely. This
            # form only ever appends a source here when its own "Include"
            # checkbox was on, so it's always enabled - but that must be
            # written explicitly as its own field, not left implied by
            # presence in the list, or every single saved source would
            # silently fail that check and disappear, not just an
            # intentionally-excluded one. Confirmed as a real, reported bug
            # otherwise: a save that only meant to drop Rx2 dropped Rx1 and
            # the stream too, since neither carried this field either.
            if req.tri_watch.rx1.enabled:
                r = req.tri_watch.rx1
                new_sources.append({
                    "type": "rf", "rcv": 1, "fplug": r.fplug, "freq": r.freq, "sr": r.sr,
                    "lnb_lo_khz": r.lnb_lo_khz, "label": r.label, "callsign": r.callsign,
                    "enabled": True,
                })
            if req.tri_watch.rx2.enabled:
                r = req.tri_watch.rx2
                new_sources.append({
                    "type": "rf", "rcv": 2, "fplug": r.fplug, "freq": r.freq, "sr": r.sr,
                    "lnb_lo_khz": r.lnb_lo_khz, "label": r.label, "callsign": r.callsign,
                    "enabled": True,
                })
            if req.tri_watch.stream.enabled:
                s = req.tri_watch.stream
                new_sources.append({
                    "type": "stream", "domain": s.domain, "app": s.app,
                    "streamname": s.streamname, "port": s.port, "label": s.label,
                    "waiting_message": s.waiting_message, "enabled": True,
                })
            if req.tri_watch.remotes is None:       # a page loaded before the update: it can't have meant to drop them
                new_sources += [x for x in (on_disk.get('tri_watch') or {}).get('sources') or [] if x.get('type') == 'remote']
            else:
                names = set()
                for r in req.tri_watch.remotes:
                    if not re.match(r"^[a-z0-9_-]{1,40}$", r.name) or r.name in names:
                        raise HTTPException(status_code=400, detail=f"Remote receiver {r.name!r}: not a receiver's name, or listed twice")
                    if r.freq and not 50000 <= r.freq <= 2500000:
                        raise HTTPException(status_code=400, detail=f"{r.name}: the frequency is in kHz, 50000 to 2500000, or 0 for any")
                    names.add(r.name)
                    new_sources.append({"type": "remote", "name": r.name, "freq": r.freq, "label": r.label.strip()[:40], "enabled": True})
                if len(names) > lynx_hub_list.MAX_REMOTES:
                    raise HTTPException(status_code=400, detail=f"{lynx_hub_list.MAX_REMOTES} remote receivers at most")
            if req.tri_watch.hub is not None:
                if req.tri_watch.hub.strip() and not lynx_hub_list.parse_hub(req.tri_watch.hub):
                    raise HTTPException(status_code=400, detail="The hub's address is a name or number and a port, such as 192.0.2.1:9900")
                on_disk.setdefault('tri_watch', {})['hub'] = req.tri_watch.hub.strip()
            if req.tri_watch.loop_guard is not None:
                on_disk.setdefault('tri_watch', {})['loop_guard'] = req.tri_watch.loop_guard
            on_disk.setdefault('tri_watch', {})['enabled'] = req.tri_watch.enabled
            on_disk.setdefault('tri_watch', {})['sources'] = new_sources

        # GNSS: no restart needed either - _apply_gnss_mode() below
        # applies time_sync live, immediately after config is
        # reassigned, the same "takes effect right away" pattern as
        # site. Mode itself needs no live-apply step at all: it only
        # gates whether _on_gnss_locator_change writes on the next
        # confirmed fix, which reads config fresh every time anyway.
        if req.gnss is not None:
            on_disk.setdefault('gnss', {}).update(req.gnss.model_dump())
        # Auto-Squeak: enabling or changing the source needs a restart,
        # because the listener holds an open ffmpeg reader on the audio
        # monitor for the life of the process. hold_secs alone is read
        # live and takes effect on the next card.
        if req.squeak is not None:
            on_disk.setdefault('squeak', {}).update(req.squeak.model_dump())
        # Slave Rx. Only the STATUS PORT needs a restart: the monitor
        # thread is started at boot and binds that port once, and
        # rebinding a socket underneath a running thread is real work
        # for a setting changed once in a Remote Rx's life.
        #
        # Everything else here is applied without one. The frequency,
        # the second tuning figure, the name and the locator are signed
        # and sent to the Remote Rx in reply to its next heartbeat, and
        # it applies them in seconds - which is the whole point of
        # configuring a Remote Rx from this end. The comment here used
        # to say a restart was needed "either way", which was true when
        # it was written and had not been true for some time.
        # Writes the FIRST Slave, and migrates the config to list form
        # while doing it. The card only edits one; the Slaves page will
        # edit them all, and building a list editor here that is about
        # to be replaced would be waste.
        if req.hdhomerun is not None:
            h = on_disk.setdefault('hdhomerun', {})
            h['address'] = (req.hdhomerun.address or "").strip()
            names = {str(k).upper(): str(v).strip()
                     for k, v in (req.hdhomerun.names or {}).items()
                     if v is not None and str(v).strip()}
            if names:
                h['names'] = names
            else:
                h.pop('names', None)
            if req.hdhomerun.prefer_device_id is not None:
                pref = req.hdhomerun.prefer_device_id.strip().upper()
                if pref:
                    h['prefer_device_id'] = pref
                else:
                    h.pop('prefer_device_id', None)
            # Names apply now; only a changed address waits for a restart.
            config.setdefault('hdhomerun', {})['names'] = names
            _hdhr_apply_names()
        if req.remote_source is not None:
            srcs = on_disk.get('remote_sources')
            if not isinstance(srcs, list) or not srcs:
                existing = on_disk.get('remote_source')
                srcs = [dict(existing)] if isinstance(existing, dict) and existing else [{}]
            new = req.remote_source.model_dump()
            try:
                hl = remote_hosts_list(new.get("hosts"))
            except ValueError as e:
                raise HTTPException(400, f"Remote Rx receivers: {e}")
            new["hosts"] = ", ".join(hl) if hl else None
            # Stamp the time of saving as the settings version whenever
            # anything the Slave runs (or its key) changes. Time always goes
            # up, even after a config restore, and the Slave only ever
            # accepts a newer version.
            if any(srcs[0].get(k) != new.get(k) for k in REMOTE_CFG_FIELDS + ("key",)):
                new["settings_version"] = int(time.time())
            srcs[0].update(new)
            on_disk['remote_sources'] = srcs
            on_disk.pop('remote_source', None)
        if req.local_minitiouner is not None:
            lm = dict(on_disk.get('local_minitiouner') or {})
            new = req.local_minitiouner.model_dump()
            # Same versioning as a Remote Rx: the time of saving, only
            # when something the Minitiouner runs changed.
            if any(lm.get(k) != new.get(k) for k in ("freq_khz", "sr", "name")):
                new["settings_version"] = int(time.time())
            lm.update(new)
            on_disk['local_minitiouner'] = lm

        tmp_path = str(CONFIG_PATH) + ".tmp"
        with open(tmp_path, 'w') as f:
            yaml.safe_dump(on_disk, f, default_flow_style=False, sort_keys=False)
        os.replace(tmp_path, CONFIG_PATH)

        config = on_disk  # reload in-memory immediately - site fields take effect right away
        if req.remote_source is not None or req.local_minitiouner is not None:
            try:
                remote_apply_enabled()
            except Exception as e:
                print(f"[remote] could not apply Enabled: {type(e).__name__}: {e}")
        # Refresh rate: live, on save (3 Nov 2026). Only the rate changes,
        # not the size, which a screen return has always done live.
        if req.display is not None:
            def _apply_saved_rate():
                if _reapply_refresh_rate("setting saved"):
                    _check_mpv_after_mode_change("the refresh change")
            threading.Thread(target=_apply_saved_rate, daemon=True).start()
        _apply_gnss_mode()
        return {
            "success": True,
            "restart_required": picotuner_changed or diversity_changed or tri_watch_changed,
        }

@app.post("/api/config/reload", tags=["Configuration"],
          summary="Reload configuration from disk")
def reload_config():
    global config
    config = load_config()
    return {"success": True}

@app.get("/api/notifications/gpio-pins", tags=["Configuration"],
         summary="List usable physical GPIO pins",
         description="Physical (board) pin numbers with their BCM equivalent shown "
                     "together, excluding power/ground pins and the two HAT-EEPROM-"
                     "reserved pins (27/28).")
def gpio_pin_list():
    return [{"pin": p, "label": lynx_notifications.pin_label(p)}
            for p in lynx_notifications.USABLE_PHYSICAL_PINS]

# ── Web UI ────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def web_ui():
    return """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Lynx DATV Receiver</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    <style>
        body { background: #1a1a2e; color: #e0e0e0; }
        .card { background: #16213e; border: 1px solid #0f3460; color: #e0e0e0; }
        .card-header { background: #0f3460; color: #ffffff; font-weight: 500; }
        .btn-primary { background: #e94560; border-color: #e94560; }
        .btn-primary:hover { background: #c73652; border-color: #c73652; }
        .badge-locked { background: #28a745; }
        .badge-unlocked { background: #dc3545; }
        .status-value { font-family: monospace; color: #00d4aa; font-size: 1.1em; word-break: break-word; text-align: right; }
        .lynx-title { color: #e94560; font-weight: bold; letter-spacing: 2px; }
        .stream-item { cursor: pointer; transition: background 0.2s; }
        .stream-item:hover { background: #0f3460 !important; }
        /* Bootstrap's default .text-muted is calibrated for light
           backgrounds and is nearly illegible on this dark theme —
           override to a lighter grey that still reads as
           de-emphasised without disappearing. */
        .text-muted { color: #a8b5c7 !important; }
        #status-panel .d-flex > span:first-child, #status-panel-b .d-flex > span:first-child { color: #dce3ec; }
        /* Both tuner panels share identical sizing — previously
           tuner A had an explicit 1.15em override that tuner B
           never got, making them visually inconsistent. Reduced
           rather than raising tuner B up to match, for a more
           compact overall look. */
        #status-panel, #status-panel-b { font-size: 1em; }
        #status-panel .d-flex, #status-panel-b .d-flex { margin-bottom: 0.15rem !important; }
        .led { display: inline-block; width: 16px; height: 16px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }
        .led-green { background: #00ff00; box-shadow: 0 0 10px #00ff00, 0 0 20px #00ff00; }
        .led-amber { background: #ffcc00; box-shadow: 0 0 10px #ffcc00, 0 0 20px #ffcc00; }
        .led-red   { background: #ff2020; box-shadow: 0 0 10px #ff2020, 0 0 20px #ff2020; }
        .led-grey  { background: #444; }
    </style>
</head>
<body>
<div class="container-fluid py-3">
    
    <!-- Header -->
    <div class="row mb-3">
        <div class="col">
            <h2 class="lynx-title">&#x25B6; LYNX DATV RECEIVER</h2>
            <div class="d-flex gap-2 mb-2">
                <a href="/diagnostics" class="btn btn-sm btn-outline-light">&#x1F4CA; Diagnostics</a>
                <a href="/config" class="btn btn-sm btn-outline-light">&#x2699;&#xFE0F; Config</a>
                <a href="/docs" class="btn btn-sm btn-outline-light">&#x1F4D6; API Docs</a>
                <!-- Rendered disabled rather than hidden when switched off:
                     a button that simply is not there teaches nobody the
                     feature exists. Greyed with an explanation on hover does. -->
                <a href="/quicklynx" target="_blank" rel="noopener"
                   id="quicklynx-btn"
                   style="pointer-events: auto; cursor: help;"
                   class="btn btn-sm btn-outline-light disabled"
                   aria-disabled="true"
                   title="QuickLynx is switched off. It shows the QO-100 wideband spectrum and lets you click a signal to tune this receiver to it. Turn it on in Config to use it.">&#x1F4E1; QuickLynx</a>
                <!-- Last in the row on purpose: the four before it go
                     somewhere, this one acts on the television. Momentary,
                     not a drawn toggle - the web app cannot see whether the
                     bar is up (the overlay owns that, and auto-hides on its
                     own), and a button drawn as pressed after the bar had
                     slid away would be worse than no indication at all. -->
                <button type="button" class="btn btn-sm btn-outline-light"
                        id="lynxbar-btn" onclick="onLynxBarClick()"
                        title="Show or hide the Lynx Bar on the screen. It slides up from the bottom with frequency, symbol rate, mode, codec, MER and margin, then hides itself again.">&#x2139;&#xFE0F; Lynx Bar</button>
                <!-- Each button's timeout sits beside it, not in Config:
                     it is set by the same person, at the same moment, as
                     the button is pressed. Saved as soon as it changes. -->
                <select class="form-select form-select-sm" id="lb-hold"
                        style="width:auto;" onchange="saveHolds()"
                        title="How long the Lynx Bar stays up after a new station. Off: it only appears when you press the button.">
                    <option value="-1">Off</option>
                    <option value="8">8 s</option>
                    <option value="15">15 s</option>
                    <option value="30">30 s</option>
                    <option value="60">60 s</option>
                    <option value="0">Keep up</option>
                </select>
                <!-- Its twin for everything else on the picture: the
                     callsign and frequency boxes, the PPM and the magic
                     eye. Momentary for the same reason as the Lynx Bar
                     button - the overlay owns whether they are showing. -->
                <button type="button" class="btn btn-sm btn-outline-light"
                        id="osd-btn" onclick="onOsdClick()"
                        title="Show or hide the on-screen display - the callsign and frequency boxes, the PPM meter and the magic eye.">&#x1F4FA; Screen</button>
                <select class="form-select form-select-sm" id="osd-hold"
                        style="width:auto;" onchange="saveHolds()"
                        title="How long the on-screen display stays up after a new station. Off: a clean picture until you press the button.">
                    <option value="-1">Off</option>
                    <option value="8">8 s</option>
                    <option value="15">15 s</option>
                    <option value="30">30 s</option>
                    <option value="60">60 s</option>
                    <option value="0">Always</option>
                </select>
            </div>
            <small class="text-muted" id="site-name"></small>
            <!-- Diversity: replaces the site-name line above with a highlighted stats box while diversity mode is active -->
            <div id="diversity-stats-line" style="display:none; background:#0f3460; color:#ffffff; font-weight:500; padding: 4px 10px; border-radius: 4px; font-size: 1rem;"></div>
            <!-- Tri-watch (Stage 1): shows status for every currently-enabled source (any mix of RF-A/RF-B/stream), only when enabled in config. Element id kept as "dual-watch-line" from the earlier, narrower design - purely cosmetic, no need to rename it -->
            <div id="dual-watch-line" style="display:none; background:#3a2a5c; color:#ffffff; font-weight:500; padding: 4px 10px; border-radius: 4px; font-size: 1rem;"></div>
        </div>
        <div class="col-auto d-flex flex-wrap align-items-start gap-2 pt-1">
            <span><span class="led led-grey" id="picotuner-led"></span><small id="picotuner-status" class="text-muted">Picotuner</small></span>
            <span class="d-flex align-items-center gap-1" title="LNB PSU, Plug A - press the active button again to turn off. Amateur TV is always Horizontal (18V), labelled by voltage since some LNBs are physically mounted rotated 90 degrees.">
                <small class="text-muted">LNB&nbsp;A</small>
                <button class="btn btn-sm" id="lnb-psu-a-h" onclick="onLnbPsuClick('a','hi')" title="18V (Horizontal, for Amateur TV)">18V</button>
                <button class="btn btn-sm" id="lnb-psu-a-v" onclick="onLnbPsuClick('a','lo')" title="13V (Vertical)">13V</button>
                <button class="btn btn-sm" id="lnb-psu-a-tone" onclick="onLnbToneClick('a')" title="Hi-Band LO (22kHz tone) - almost never needed for Amateur TV, default is Lo-Band">Tone</button>
            </span>
            <span class="d-flex align-items-center gap-1" title="LNB PSU, Plug B - press the active button again to turn off. Amateur TV is always Horizontal (18V), labelled by voltage since some LNBs are physically mounted rotated 90 degrees.">
                <small class="text-muted">LNB&nbsp;B</small>
                <button class="btn btn-sm" id="lnb-psu-b-h" onclick="onLnbPsuClick('b','hi')" title="18V (Horizontal, for Amateur TV)">18V</button>
                <button class="btn btn-sm" id="lnb-psu-b-v" onclick="onLnbPsuClick('b','lo')" title="13V (Vertical)">13V</button>
                <button class="btn btn-sm" id="lnb-psu-b-tone" onclick="onLnbToneClick('b')" title="Hi-Band LO (22kHz tone) - almost never needed for Amateur TV, default is Lo-Band">Tone</button>
            </span>
            <span class="btn btn-sm" id="mode-badge" style="background:#3a4a63; color:#fff; cursor:default;">IDLE</span>
            <span class="btn btn-sm" id="video-in-badge" style="background:#3a4a63; color:#fff; cursor:default;" title="Received video">NO VIDEO</span>
            <span class="btn btn-sm" id="video-out-badge" style="background:#3a4a63; color:#fff; cursor:default;" title="HDMI output">OUT ?</span>
            <span class="btn btn-sm" id="board-badge" style="background:#3a4a63; color:#fff; cursor:default; display:none;" title="Processor temperature and fan">--</span>
            <a href="/config" class="btn btn-sm" id="locator-badge" style="background:#3a4a63; color:#fff;" title="Portable locator">&#x1F4CD; —</a>
            <a href="/diagnostics" class="btn btn-sm btn-outline-light" title="mpv restart/stop diagnostics" id="diagnostics-link">mpv: <span id="mpv-restart-count">0</span></a>
            <span class="btn btn-sm" id="version-badge" style="background:#3a4a63; color:#fff; cursor:default;" title="Current version">v?</span>
            <button class="btn btn-sm btn-outline-light" onclick="checkForUpdates()" id="update-check-btn" title="Check for updates now">&#x1F504; Check Updates</button>
            <button class="btn btn-sm btn-success" onclick="applyUpdate()" id="update-apply-btn" style="display:none" title="Pull the latest code and restart">&#x2B06;&#xFE0F; Update</button>
        </div>
    </div>

    <div class="row g-3">
        
        <!-- Status Panel -->
        <div class="col-md-4">
            <div class="card">
                <div class="card-header" id="status-panel-header">&#x1F4E1; Tuner Rx 1</div>
                <div class="card-body" id="status-panel">
                    <div class="text-center text-muted py-3">Loading...</div>
                </div>
            </div>
            <!-- Diversity: second tuner's own native status, shown only when diversity mode is active -->
            <div class="card mt-2" id="diversity-panel-b" style="display:none">
                <div class="card-header" id="status-panel-b-header">&#x1F4E1; Tuner Rx 2</div>
                <div class="card-body" id="status-panel-b"></div>
            </div>
            <!-- tri_watch: the active stream's own info, shown independently
                 of Rx1's panel above rather than sharing its slot - confirmed
                 as a real, reported bug otherwise: Rx1 stays continuously,
                 independently tuned in the background under tri_watch
                 regardless of what's actually being displayed, but the main
                 panel above used to switch entirely to stream info whenever
                 a stream was on screen, hiding Rx1's own status completely
                 until whichever one "came up first" lost that slot again. -->
            <!-- DVB-T2 (HDHomeRun): a network tuner, so it may not be
                 there at all. Hidden rather than shown red when none
                 was discovered, the same as the Slave panels - a
                 receiver without one should not carry a permanent
                 fault indication for hardware it does not have. -->
            <div class="card mt-2" id="dvbt-panel" style="display:none">
                <div class="card-header" id="dvbt-header">&#x1F4FA; DVB-T2</div>
                <div class="card-body" id="dvbt-status"></div>
            </div>
            <!-- ATSC 3.0 (HDHomeRun Flex 4K): its own source, beside the
                 DVB-T2 box rather than instead of it. Hidden when there
                 is no ATSC model on the network. -->
            <div class="card mt-2" id="atsc-panel" style="display:none">
                <div class="card-header" id="atsc-header">&#x1F4FA; ATSC 3.0</div>
                <div class="card-body" id="atsc-status"></div>
            </div>
            <div class="card mt-2" id="tri-watch-stream-panel" style="display:none">
                <div class="card-header" id="tri-watch-stream-header">&#x1F4FA; Stream</div>
                <div class="card-body" id="tri-watch-stream-status"></div>
            </div>
            <!-- Slave Rx: a receiver at another site forwarding its tuner
                 status over the network. Shown only when one is configured -
                 a receiver with no Slave should not carry a permanently red
                 panel for hardware it does not have. -->
            <!-- Slave panels are built here at runtime, one per
                 configured Slave, because how many there are is not
                 known until the page has asked. -->
            <!-- Slave panels are built here at runtime, one per
                 configured Slave, because how many there are is not
                 known until the page has asked. -->
            <div id="remote-panels"></div>
        </div>

        <!-- RF Tuning -->
        <div class="col-md-4">
            <div class="card">
                <div class="card-header" id="rf-reception-header">&#x1F4FB; RF Reception (Picotuner)</div>
                <div class="card-body">
                    <!-- Presets -->
                    <h6 class="text-muted">Presets</h6>
                    <div id="preset-list" class="mb-3" style="max-height: 220px; overflow-y: auto;">
                        <div class="text-muted small">Loading presets...</div>
                    </div>
                    <hr>
                    <!-- Manual tune -->
                    <h6 class="text-muted">Manual Tune (kHz)</h6>
                    <div class="row g-2">
                        <div class="col">
                            <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary" 
                                   id="freq-input" placeholder="Freq (kHz)" value="437000">
                        </div>
                        <div class="col">
                            <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary"
                                   id="sr-input" placeholder="SR (kS/s)" value="333">
                        </div>
                    </div>
                    <div class="row g-2 mt-1">
                        <div class="col">
                            <select class="form-select form-select-sm bg-dark text-light border-secondary"
                                    id="lnb-select" onchange="onLnbSelectChange()" title="Converter local oscillator — the frequency above is then the real on-air frequency, whether the converter works up or down">
                                <option value="0">None (direct)</option>
                                <option value="9750000">Ku 9750 MHz (QO-100 std.)</option>
                                <option value="9000000">Ku 9000 MHz (QO-100, 9-10GHz mod. LNB)</option>
                                <option value="10600000">Ku 10600 MHz</option>
                                <option value="10750000">Ku 10750 MHz</option>
                                <option value="5150000">C-band 5150 MHz (3.4 GHz)</option>
                                <option value="929000" data-nodc="1">Icom IC-9700 23cm IF (929 MHz) - plug B only</option>
                                <option value="120000" data-nodc="1">Airspy SpyVerter up-conv. (120 MHz) - plug B only</option>
                                <option value="custom">Custom LO...</option>
                            </select>
                        </div>
                        <div class="col" id="lnb-custom-col" style="display:none">
                            <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary"
                                   id="lnb-custom-input" placeholder="Converter LO (kHz)">
                        </div>
                    </div>
                    <div class="text-muted small mt-1" style="color:#d98a1e !important">
                        &#x26A0;&#xFE0F; <strong>Up-converters and IF outputs: never plug A.</strong>
                        Plug A carries 13/18V LNB supply from the moment the PicoTuner powers
                        up, before Lynx is running - it would destroy a SpyVerter (4.2-5.5V)
                        or an IC-9700's IF output. Software cannot prevent this; remove the
                        PicoTuner's LNB supply jumpers, or fit a DC block. The two presets
                        above are offered only when plug B has no voltage generator fitted.
                        A Custom LO gets the right maths but none of that protection - manage
                        the supply yourself.
                    </div>
                    <div class="mt-2 d-flex gap-2">
                        <select class="form-select form-select-sm bg-dark text-light border-secondary" id="plug-select">
                            <option value="a">Plug A (top)</option>
                            <option value="b">Plug B (bottom)</option>
                            <option value="diversity">Diversity (A+B)</option>
                        </select>
                        <button class="btn btn-primary btn-sm" onclick="tuneTo()">Tune</button>
                        <button class="btn btn-outline-warning btn-sm" onclick="saveMemory()" title="Save current frequency/SR as a preset">&#x1F4BE;</button>
                        <button class="btn btn-outline-info btn-sm" onclick="saveBootDefault()" title="Use this as the fallback frequency on startup, if there's nothing to resume">&#x1F3E0;</button>
                    </div>
                    <div class="mt-2 d-flex gap-2 align-items-center" id="s2-prog-row" style="display:none !important">
                        <label class="small text-muted mb-0" for="s2-programme">Programme</label>
                        <select class="form-select form-select-sm bg-dark text-light border-secondary"
                                id="s2-programme" onchange="switchS2Programme()"></select>
                    </div>
                    <div id="boot-default-note" class="text-muted small mt-1"></div>
                </div>
            </div>

            <!-- DVB-T2 Reception (HDHomeRun) -->
            <div class="card mt-3" id="dvbt-tune-card" style="display:none">
                <div class="card-header">&#x1F4FA; DVB-T2 Reception (HDHomeRun)</div>
                <div class="card-body">
                    <!-- No preset list here: DVB-T2 memories live in the
                         one list on the RF card above, alongside DVB-S2
                         and streams, so the Knobler and the Web UI show
                         the same thing. -->
                    <h6 class="text-muted">Manual Tune (kHz)</h6>
                    <div class="row g-2 mb-2">
                        <div class="col-7">
                            <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary"
                                   id="dvbt-freq" placeholder="Freq (kHz)" value="437000">
                        </div>
                        <div class="col-5">
                            <select class="form-select form-select-sm bg-dark text-light border-secondary" id="dvbt-bw">
                                <option value="1">1 MHz</option>
                                <option value="2">2 MHz</option>
                                <option value="3">3 MHz</option>
                                <option value="4">4 MHz</option>
                                <option value="5">5 MHz</option>
                                <option value="6">6 MHz</option>
                                <option value="7">7 MHz</option>
                                <option value="8" selected>8 MHz</option>
                            </select>
                        </div>
                    </div>
                    <div class="d-flex gap-2 align-items-center">
                        <select class="form-select form-select-sm bg-dark text-light border-secondary"
                                id="dvbt-program" onchange="switchDvbtProgram()">
                            <option value="">Service...</option>
                        </select>
                        <button class="btn btn-danger btn-sm" onclick="tuneDvbtManual()">Tune</button>
                        <button class="btn btn-outline-warning btn-sm"
                                onclick="saveDvbtMemory()"
                                title="Save this frequency and mode as a preset">&#x1F4BE;</button>
                        <button class="btn btn-outline-info btn-sm"
                                onclick="saveDvbtBootDefault()"
                                title="Use this as the fallback on startup, if there's nothing to resume">&#x1F3E0;</button>
                    </div>
                    <div id="dvbt-boot-note" class="text-muted small mt-1"></div>
                    <div class="text-muted small mt-2">
                        Frequency in kHz, as on the Picotuner card above. Bandwidth is the channel width, not
                        the bitrate - 1 and 2 MHz are the narrowband amateur
                        modes, 7 and 8 MHz are broadcast. DVB-T2 is tried
                        first and DVB-T after it, so there is nothing to
                        choose.
                    </div>
                </div>
            </div>

            <!-- ATSC 3.0 Reception (HDHomeRun Flex 4K) -->
            <div class="card mt-3" id="atsc-tune-card" style="display:none">
                <div class="card-header">&#x1F4FA; ATSC 3.0 Reception (HDHomeRun)</div>
                <div class="card-body">
                    <h6 class="text-muted">Manual Tune (kHz)</h6>
                    <div class="d-flex gap-2 align-items-center">
                        <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary"
                               id="atsc-freq" placeholder="Freq (kHz)" value="437000">
                        <button class="btn btn-danger btn-sm" onclick="tuneAtscManual()">Tune</button>
                        <button class="btn btn-outline-warning btn-sm"
                                onclick="saveAtscMemory()"
                                title="Save this frequency as a preset">&#x1F4BE;</button>
                        <button class="btn btn-outline-info btn-sm"
                                onclick="saveAtscBootDefault()"
                                title="Use this as the fallback on startup, if there's nothing to resume">&#x1F3E0;</button>
                    </div>
                    <div class="text-muted small mt-2">
                        6 MHz ATSC 3.0, as sent by Lynx-Tx. The tuner takes any
                        frequency it reaches, not just the US channel plan: 70cm
                        directly, 23cm through a down-converter.
                    </div>
                </div>
            </div>

            <!-- Slave Receivers -->
            <div class="card mt-3">
                <div class="card-header">&#x1F4E1; Remote Receivers</div>
                <div class="card-body p-0">
                    <div id="slave-list" style="max-height: 300px; overflow-y: auto;">
                        <div class="text-muted small p-3">Loading Remote Rx...</div>
                    </div>
                </div>
            </div>

            <!-- Streams -->
            <div class="card mt-3">
                <div class="card-header d-flex justify-content-between align-items-center">
                    <span>&#x1F4F6; Network Streams</span>
                    <button class="btn btn-outline-light btn-sm" onclick="refreshLiveStreams()">&#x21BB; Refresh</button>
                </div>
                <div class="card-body p-0">
                    <div id="stream-list" style="max-height: 300px; overflow-y: auto;">
                        <div class="text-muted small p-3">Loading live streams...</div>
                    </div>
                    <div class="p-2 border-top border-secondary">
                        <div class="input-group input-group-sm">
                            <input type="text" class="form-control bg-dark text-light border-secondary" 
                                   id="custom-url" placeholder="Custom URL (rtmp/srt/udp/rtsp)">
                            <button class="btn btn-outline-light" onclick="playCustom()">Play</button>
                            <button class="btn btn-outline-warning" title="Save as a Dial memory"
                                    onclick="saveStreamMemory(document.getElementById('custom-url').value.trim(), '')">&#x1F4BE;</button>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <!-- Control & Config -->
        <div class="col-md-4">
            <!-- Screen output: HDMI or SRT (lynx_screen_output.py). -->
            <div class="card mb-3">
                <div class="card-header">&#x1F4E1; Screen output</div>
                <div class="card-body">
                    <div class="btn-group btn-group-sm w-100 mb-2" role="group" id="scrout-mode">
                        <button class="btn btn-outline-light" data-mode="hdmi" onclick="setScreenOutputMode('hdmi')">HDMI</button>
                        <button class="btn btn-outline-light" data-mode="srt" onclick="setScreenOutputMode('srt')">SRT</button>
                    </div>
                    <p class="text-muted small mb-2">
                        SRT sends the finished screen (picture, overlay and chat)
                        to another machine. In SRT mode Lynx draws on a virtual
                        screen in the format chosen below, so nothing need be
                        plugged in; the HDMI screen is switched off meanwhile.
                    </p>
                    <label class="small text-muted mb-1" for="scrout-host">Port, and the far end's address if Lynx calls it</label>
                    <div class="input-group input-group-sm mb-2">
                        <input type="text" class="form-control bg-dark text-light border-secondary" id="scrout-host"
                               placeholder="192.168.1.50" onchange="saveScreenOutput()">
                        <span class="input-group-text">:</span>
                        <input type="number" class="form-control bg-dark text-light border-secondary" id="scrout-port"
                               style="max-width:6em" value="9000" onchange="saveScreenOutput()">
                    </div>
                    <label class="small text-muted mb-1" for="scrout-format">Picture</label>
                    <select class="form-select form-select-sm mb-2 bg-dark text-light border-secondary"
                            id="scrout-format" onchange="saveScreenOutput()">
                        <option value="720p50">720p50</option>
                        <option value="720p25">720p25</option>
                        <option value="1080p50">1080p50</option>
                        <option value="1080p25">1080p25</option>
                        <option value="2160p25">2160p25 (4K)</option>
                        <option value="2160p50">2160p50 (4K)</option>
                    </select>
                    <label class="small text-muted mb-1" for="scrout-codec">Coding</label>
                    <select class="form-select form-select-sm mb-2 bg-dark text-light border-secondary"
                            id="scrout-codec" onchange="saveScreenOutput()">
                        <option value="hevc">H.265 (HEVC)</option>
                        <option value="h264">H.264</option>
                    </select>
                    <div class="row g-2 mb-2">
                        <div class="col-6">
                            <label class="small text-muted mb-1" for="scrout-bitrate">Bit rate (kb/s)</label>
                            <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary"
                                   id="scrout-bitrate" placeholder="automatic" step="500" onchange="saveScreenOutput()">
                        </div>
                        <div class="col-6">
                            <label class="small text-muted mb-1" for="scrout-latency">Latency (ms)</label>
                            <input type="number" class="form-control form-control-sm bg-dark text-light border-secondary"
                                   id="scrout-latency" value="500" step="50" onchange="saveScreenOutput()">
                        </div>
                    </div>
                    <details class="mb-2">
                        <summary class="small" style="cursor:pointer; color:#cfd8e3;">&#x2699;&#xFE0F; More SRT settings (who connects, passphrase, sound delay)</summary>
                        <div class="mt-2">
                            <label class="small text-muted mb-1" for="scrout-delay">Sound delay (ms): plus if the picture is late</label>
                            <input type="number" class="form-control form-control-sm mb-2 bg-dark text-light border-secondary"
                                   id="scrout-delay" step="20" onchange="saveScreenOutput()">
                            <label class="small text-muted mb-1" for="scrout-srtmode">Who connects</label>
                            <select class="form-select form-select-sm mb-2 bg-dark text-light border-secondary"
                                    id="scrout-srtmode" onchange="saveScreenOutput()">
                                <option value="listener">The far end calls Lynx (listener)</option>
                                <option value="caller">Lynx calls the far end (caller)</option>
                            </select>
                            <label class="small text-muted mb-1" for="scrout-pass">Passphrase (10 to 79 characters, blank for none)</label>
                            <!-- Masked with an eye button, like the other passwords;
                                 the saved phrase is filled in, so deleting it clears it. -->
                            <div class="input-group input-group-sm mb-2">
                                <input type="text" class="form-control mask-field bg-dark text-light border-secondary"
                                       id="scrout-pass" placeholder="none"
                                       autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false"
                                       onchange="saveScreenOutput(true)">
                                <button class="btn btn-outline-secondary reveal-btn" type="button" tabindex="-1"
                                        data-reveal-target="scrout-pass" title="Hold to reveal">&#x1F441;&#xFE0F;</button>
                            </div>
                            <label class="small text-muted mb-1" for="scrout-streamid">Stream ID (if the far end wants one)</label>
                            <input type="text" class="form-control form-control-sm bg-dark text-light border-secondary"
                                   id="scrout-streamid" onchange="saveScreenOutput()">
                        </div>
                    </details>
                    <div class="small text-muted mb-1" id="scrout-note" style="display:none">
                        This receiver encodes in software: SRT is for sources up to 1080p.
                        A 4K source plays here, but its SRT sound and picture drift apart;
                        for 4K over SRT use a ROCK.
                    </div>
                    <div class="small" id="scrout-status">&nbsp;</div>
                </div>
            </div>


            <div class="card">
                <div class="card-header">&#x2699;&#xFE0F; Control</div>
                <div class="card-body">
                    <div class="d-flex gap-2 mb-2">
                        <button class="btn btn-dark flex-fill" onclick="shutdownPi()">&#x23FB; Shutdown</button>
                        <button class="btn btn-danger flex-fill" onclick="stopApp()">&#x23F9; Stop</button>
                        <button class="btn btn-warning flex-fill" onclick="restartLynx()">&#x1F504; Reboot</button>
                    </div>
                    <hr>
                    <h6 class="text-muted">Volume</h6>
                    <div class="d-flex align-items-center gap-2 mb-1">
                        <span style="font-size:1.1em">&#x1F50A;</span>
                        <input type="range" class="form-range flex-grow-1" id="volume-slider"
                               min="-60" max="0" step="0.5" value="0" title="These go to eleven"
                               oninput="onVolumeInput(this.value)" onchange="setVolume(this.value)">
                        <span class="status-value" id="volume-value" style="min-width:9em; text-align:right;">+0.0 dB (11.0/11)</span>
                    </div>
                    <div class="text-muted small mb-2">
                        0 dB = unity gain (11) — correct reference for
                        24-bit sources already mastered to EBU R128
                        (normal programme level ≈ -18 dBFS). dB shown
                        relative to 24-bit full scale, in 0.5 dB steps -
                        mpv's own volume scale is cubic, not linear, so
                        percent alone doesn't correspond evenly to
                        level. The (x/11) alongside it is exactly what
                        it looks like.
                    </div>
                    <div class="text-muted small mb-2" style="color:#d98a1e !important">
                        &#x26A0;&#xFE0F; The OSD's PPM meter is only correctly
                        calibrated at 0dB (11) - it reads mpv's actual
                        output after this gain is applied, and doesn't
                        currently compensate for it.
                    </div>
                    <div class="input-group input-group-sm mb-2">
                        <span class="input-group-text bg-dark text-light border-secondary" style="font-size:0.8em">Default on boot</span>
                        <input type="number" class="form-control bg-dark text-light border-secondary"
                               id="default-volume-input" min="-60" max="0" step="0.5" value="0"
                               oninput="onDefaultVolumeInput()">
                        <span class="input-group-text bg-dark text-light border-secondary" id="default-volume-eleven" style="font-size:0.8em; min-width:5em;">(11.0/11)</span>
                        <button class="btn btn-outline-light" onclick="saveDefaultVolume()">Save</button>
                    </div>
                    <hr>
                    <h6 class="text-muted">API Quick Reference</h6>
                    <div class="small text-muted">
                        <div><code>GET /api/status</code> — live status</div>
                        <div><code>POST /api/tune</code> — tune RF</div>
                        <div><code>POST /api/stream</code> — play stream</div>
                        <div><code>POST /api/volume</code> — set volume</div>
                        <div><code>POST /api/stop</code> — stop</div>
                        <div><code>GET /api/streams/live</code> — BATC live list</div>
                        <div class="mt-1"><a href="/docs" target="_blank" class="text-info">Full API docs &#x2192;</a></div>
                    </div>
                </div>
            </div>

            <div class="card mt-3">
                <div class="card-header d-flex justify-content-between align-items-center">
                    <span>&#x1F4CB; Current Config</span>
                    <a href="/config" class="btn btn-sm btn-outline-light py-0">Edit</a>
                </div>
                <div class="card-body small" id="config-panel">
                    <div class="text-muted">Loading...</div>
                </div>
            </div>
        </div>

    </div>
</div>

<script>
// ── API helpers ───────────────────────────────────────────────
async function api(method, path, body) {
    const opts = { method, headers: {'Content-Type': 'application/json'} };
    if (body) opts.body = JSON.stringify(body);
    const r = await fetch(path, opts);
    return r.json();
}

// ── Status polling ────────────────────────────────────────────
let lastLnbPsuState = null;

function renderLnbPsuButtons(lnbPsu) {
    // Green = on, grey = off - reads the Picotuner's own last-reported
    // state from /api/status (parsed from its real status broadcast,
    // not just "a command was last sent" - see this feature's own
    // backend comments for the full rationale) so this stays correct
    // across a page reload, a second browser tab, or a change made
    // some other way entirely (direct API call, pre-existing
    // Picotuner configuration), not just within one session's own
    // in-memory state.
    const lnbPsuState = lnbPsu || {plug_a: 'off', plug_a_tone: false, plug_b: 'off', plug_b_tone: false};
    // Kept where applyNoDcPlugRules() can see it. Leaving it local meant
    // a reference from outside silently read `undefined` and fell back
    // to "plug B is free", so the plug-B-only rule appeared to work
    // while never actually checking anything.
    lastLnbPsuState = lnbPsuState;
    for (const plug of ['a', 'b']) {
        const current = lnbPsuState['plug_' + plug] || 'off';
        const tone = lnbPsuState['plug_' + plug + '_tone'] || false;
        const hBtn = document.getElementById('lnb-psu-' + plug + '-h');
        const vBtn = document.getElementById('lnb-psu-' + plug + '-v');
        const toneBtn = document.getElementById('lnb-psu-' + plug + '-tone');

        // "absent" means the Picotuner has no voltage generator fitted
        // on this plug - normally the case for plug B, since only one
        // is populated as standard and a second has to be added by
        // hand. Disable rather than leave the buttons looking live:
        // clicking them turned the button green for one poll and then
        // reverted, which looked like a fault in Lynx rather than
        // hardware that simply isn't there.
        const absent = (current === 'absent');
        const why = absent
            ? 'No LNB voltage generator is fitted on plug ' + plug.toUpperCase() +
              '. The PicoTuner has only one as standard (plug A); a second ' +
              'can be added by hand - see the BATC PicoTuner wiki.'
            : null;

        for (const [btn, active] of [[hBtn, current === 'hi'],
                                     [vBtn, current === 'lo'],
                                     [toneBtn, tone]]) {
            btn.disabled = absent;
            btn.className = 'btn btn-sm ' +
                (absent ? 'btn-outline-secondary opacity-50'
                        : (active ? 'btn-success' : 'btn-outline-secondary'));
            if (absent) {
                if (!btn.dataset.titleOrig) btn.dataset.titleOrig = btn.title || '';
                btn.title = why;
                btn.style.cursor = 'not-allowed';
                btn.style.pointerEvents = 'auto';   // so the tooltip still shows
            } else if (btn.dataset.titleOrig !== undefined) {
                btn.title = btn.dataset.titleOrig;
                btn.style.cursor = '';
            }
        }

        // The surrounding span carries its own explanatory tooltip -
        // replace it too, or hovering anywhere but the buttons still
        // claims this is a working control.
        const wrap = hBtn.parentElement;
        if (wrap) {
            if (!wrap.dataset.titleOrig) wrap.dataset.titleOrig = wrap.title || '';
            wrap.title = absent ? why : wrap.dataset.titleOrig;
        }
    }
}

async function onLnbPsuClick(plug, voltage) {
    // Disabled buttons shouldn't fire, but guard anyway - a keyboard
    // activation or a stale page could still get here, and sending a
    // command to a plug with no generator just produces a button that
    // flicks green and reverts.
    const probe = document.getElementById('lnb-psu-' + plug + '-h');
    if (probe && probe.disabled) return;
    // Pressing the currently-active button again turns it off, rather
    // than needing a separate Off button - matches exactly what was
    // asked for. Reads the CURRENT state from the button's own class
    // (already kept in sync by renderLnbPsuButtons() on every status
    // poll) rather than a separate tracked variable, so there's only
    // ever one source of truth for what's currently showing. Only
    // ever touches this one plug's own two buttons - the other
    // plug's state, and the tone toggle, are untouched either way
    // (the backend preserves the current tone when only voltage is
    // sent - see set_lnb_psu()'s own docstring).
    const hBtn = document.getElementById('lnb-psu-' + plug + '-h');
    const vBtn = document.getElementById('lnb-psu-' + plug + '-v');
    const clickedBtn = voltage === 'hi' ? hBtn : vBtn;
    const alreadyActive = clickedBtn.classList.contains('btn-success');
    const newVoltage = alreadyActive ? 'off' : voltage;
    const result = await api('POST', '/api/lnb_psu', {plug: plug, voltage: newVoltage});
    if (result.success) {
        hBtn.className = 'btn btn-sm ' + (newVoltage === 'hi' ? 'btn-success' : 'btn-outline-secondary');
        vBtn.className = 'btn btn-sm ' + (newVoltage === 'lo' ? 'btn-success' : 'btn-outline-secondary');
    }
}

async function onLnbToneClick(plug) {
    const probeT = document.getElementById('lnb-psu-' + plug + '-tone');
    if (probeT && probeT.disabled) return;
    // Simple on/off toggle, unlike the mutually-exclusive H/V pair
    // above - Hi-Band is rarely/never needed for Amateur TV, so this
    // stays a single button rather than a Hi-Band/Lo-Band pair.
    // Sending only {plug, tone} leaves the current voltage untouched
    // on the backend (see set_lnb_psu()'s own docstring) - if voltage
    // is currently off, this only updates the stored preference for
    // whenever it's next turned on, without sending a voltage change.
    const toneBtn = document.getElementById('lnb-psu-' + plug + '-tone');
    const newTone = !toneBtn.classList.contains('btn-success');
    const result = await api('POST', '/api/lnb_psu', {plug: plug, tone: newTone});
    if (result.success) {
        toneBtn.className = 'btn btn-sm ' + (newTone ? 'btn-success' : 'btn-outline-secondary');
    }
}

// Panels a human has opened or closed by hand, keyed by body id.
// undefined means "follow the lock", true and false mean somebody
// decided. Held here rather than read back off the element because the
// status poll rewrites the panel two or three times a second, and
// anything inferred from the DOM at that rate is a race.
const panelManual = {};

function setPanelState(headerId, bodyId, label, state, extra) {
    // One place sets the header, its badge and whether the body is shown,
    // so a header can never disagree with what is underneath it - which
    // is precisely how the Rx 1 panel came to be headed "Tuner Rx 1"
    // above an RTMP stream.
    //
    // Three states, not two: "present but hearing nothing" (amber) and
    // "not there at all" (red) are different things, and on an input at
    // another site that difference is the whole point.
    const badges = {
        locked:  ['bg-success', 'LOCKED'],
        idle:    ['bg-warning text-dark', 'NO LOCK'],
        offline: ['bg-danger', 'OFFLINE'],
    };
    const [cls, text] = badges[state] || badges.offline;
    const h = document.getElementById(headerId);
    if (h) {
        // "extra" is anything that must stay reachable while the body
        // is hidden - the Remote Rx Update button, at the time of
        // writing. Floated like the badge, so it lands beside it.
        const drawn = label +
            '<span class="badge ' + cls + '" style="float:right; font-size:0.75em;">' +
            text + '</span>' + (extra || '');
        // Only when it changed. Rewriting the header on every poll
        // replaces any button in it, and a button replaced between
        // press and release swallows the click - Watch and Update
        // alike. Compared against what was last WRITTEN, because the
        // browser normalises innerHTML and it would never match.
        if (h.dataset.drawn !== drawn) {
            h.innerHTML = drawn;
            h.dataset.drawn = drawn;
        }
        // Click the header to open a panel that is not locked, or shut
        // one that is. Bound once: innerHTML above replaces the
        // header's CONTENTS on every poll, but not the header itself,
        // so a listener on the element survives - and an onclick
        // written into that innerHTML would be rebuilt two or three
        // times a second for no reason.
        if (!h.dataset.toggleBound) {
            h.dataset.toggleBound = '1';
            h.style.cursor = 'pointer';
            h.addEventListener('click', () => {
                const el = document.getElementById(bodyId);
                if (!el) return;
                panelManual[bodyId] = (el.style.display === 'none');
                el.style.display = panelManual[bodyId] ? '' : 'none';
            });
        }
    }
    const b = document.getElementById(bodyId);
    // Closed unless locked, so the panel list stays scannable at a
    // glance - opening every unlocked panel was tried and left a column
    // of panels full of dashes.
    //
    // Unless somebody has said otherwise by clicking, which wins and
    // keeps winning: the poll runs two or three times a second, so a
    // panel opened by hand that was not also remembered would shut
    // again before it could be read.
    if (b) {
        const manual = panelManual[bodyId];
        b.style.display = (manual === undefined ? state === 'locked' : manual)
                          ? '' : 'none';
    }
}

// Video badges - see patch_video_badges.py.
function videoLabel(h, rate, interlaced) {
    const scan = interlaced ? 'i' : 'p';
    if (!h) return '?';
    if (!rate) return h + scan;
    const r = Math.abs(rate - Math.round(rate)) < 0.01 ? Math.round(rate) : rate.toFixed(2);
    return h + scan + r;
}

function renderVideoBadges(vin, vout) {
    const NORMAL = '#3a4a63', WARN = '#b7791f', HDR = '#7c3aed';
    const inB = document.getElementById('video-in-badge');
    const outB = document.getElementById('video-out-badge');
    if (!inB || !outB) return;
    const outs = Array.isArray(vout) ? vout : [];
    const warnings = [];

    if (vin && vin.height) {
        let txt = 'IN ' + videoLabel(vin.height, vin.fps, vin.interlaced);
        if (vin.codec) txt += ' ' + vin.codec;
        if (vin.range && vin.range !== 'SDR') txt += ' ' + vin.range;
        inB.textContent = txt;
        inB.style.background = (vin.range && vin.range !== 'SDR') ? HDR : NORMAL;
        inB.title = 'Received: ' + vin.width + ' x ' + vin.height
            + (vin.display_width && vin.display_width !== vin.width
               ? ' (shown ' + vin.display_width + ' wide)' : '')
            + (vin.fps ? ', ' + vin.fps + ' fps' : '')
            + (vin.interlaced ? ', interlaced' : '')
            + (vin.interlaced && vin.shown_fps && vin.shown_fps !== vin.fps
               ? ', deinterlaced to ' + vin.shown_fps + ' fps' : '')
            + (vin.codec ? ', ' + vin.codec : '')
            + ', ' + (vin.range || 'SDR')
            + (vin.primaries ? ' (' + vin.primaries + ')' : '')
            + '. Decode: ' + (vin.hwdec && vin.hwdec !== 'no' ? 'hardware (' + vin.hwdec + ')' : 'software');
    } else {
        inB.textContent = 'NO VIDEO';
        inB.style.background = NORMAL;
        inB.title = 'Nothing is being decoded';
    }

    if (!outs.length) {
        outB.textContent = 'OUT ?';
        outB.style.background = NORMAL;
        outB.title = 'Output mode unknown (wlr-randr gave no answer)';
        return;
    }
    outB.textContent = 'OUT ' + outs.map(o => videoLabel(o.height, o.refresh)).join(' + ');
    outB.title = outs.map(o => o.name + ': ' + o.width + ' x ' + o.height + ' at ' + o.refresh + ' Hz').join('; ');

    if (vin && vin.height) {
        const o = outs[0];
        if (o.height < vin.height) {
            warnings.push('Output is smaller than the picture: ' + vin.height + ' lines shown on ' + o.height);
        }
        // The frames actually shown: a bobbed 25i is 50 a second.
        const shown = vin.shown_fps || vin.fps;
        if (shown && o.refresh) {
            const ratio = o.refresh / shown;
            if (Math.abs(ratio - Math.round(ratio)) > 0.01) {
                warnings.push(shown + ' fps on ' + o.refresh + ' Hz is not a whole multiple: motion will judder');
            }
        }
    }
    outB.style.background = warnings.length ? WARN : NORMAL;
    if (warnings.length) outB.title += '. ' + warnings.join('. ');
}

// Board badge - see patch_board_badge.py.
function renderBoardBadge(b) {
    const el = document.getElementById('board-badge');
    if (!el) return;
    if (!b || b.temp_c === null || b.temp_c === undefined) {
        el.style.display = 'none';
        return;
    }
    el.style.display = '';
    const deg = String.fromCharCode(176);
    let stalled = false;
    let txt = Math.round(b.temp_c) + deg + 'C';
    let tip = 'Processor ' + b.temp_c + deg + 'C (' + b.sensor + ')';
    if (b.fan_pct !== null && b.fan_pct !== undefined) {
        txt += b.fan_pct > 0 ? ' fan ' + b.fan_pct + '%' : ' fan off';
        tip += '. Fan ' + (b.fan_pct > 0 ? b.fan_pct + '% (PWM ' + b.fan_pwm + ')' : 'off');
        if (b.fan_pct > 0 && b.fan_rpm !== null && b.fan_rpm !== undefined) {
            if (b.fan_rpm === 0) {
                stalled = true;
                txt += ' STALLED';
                tip += ', but not turning (0 rpm)';
            } else {
                txt += ' ' + b.fan_rpm + 'rpm';
                tip += ', ' + b.fan_rpm + ' rpm';
            }
        }
    }
    el.textContent = txt;
    el.title = tip;
    el.style.background = (stalled || b.temp_c >= 80) ? '#c0392b'
                        : b.temp_c >= 60 ? '#b7791f' : '#3a4a63';
}

async function updateStatus() {
    try {
        const s = await api('GET', '/api/status');
        
        // Mode badge
        const mode = s.lynx?.mode || 'idle';
        const badge = document.getElementById('mode-badge');
        badge.textContent = mode.toUpperCase();
        if (mode === 'dvbt') {
            // The tuner says which: t8dvbt2 and so on. See
            // patch_badges_interlace.py.
            const lmode = ((s.lynx && s.lynx.hdhomerun) || s.hdhomerun || {}).lock_mode || '';
            badge.textContent = lmode.indexOf('dvbt2') >= 0 ? 'DVB-T2'
                              : lmode.indexOf('dvbt') >= 0 ? 'DVB-T' : 'DVB-T/T2';
        }
        badge.style.background = mode === 'idle' ? '#3a4a63' : mode === 'rf' ? '#1a9850' : '#3b82c4';

        renderVideoBadges(s.lynx?.video_in, s.lynx?.video_out);
        renderBoardBadge(s.lynx?.board);
        syncHolds(s);

        // Locator badge - value AND provenance (GPS vs configured),
        // per the task: the two must always be shown together, since
        // a GPS-driven value and an operator-typed one carry very
        // different confidence for anyone reading the display.
        const loc = s.lynx?.portable_locator || '';
        const provenance = s.lynx?.portable_locator_provenance || 'config';
        const gnss = s.lynx?.gnss || {};
        const locBadge = document.getElementById('locator-badge');
        if (gnss.running && !gnss.connected) {
            // Reader is meant to be talking to the HAT (mode isn't
            // Off) but isn't - either no HAT is physically fitted (a
            // fixed repeater site, exactly as expected) or the serial
            // port isn't answering. Takes priority over the value/
            // provenance display below: whatever locator is in use
            // right now is necessarily the configured one, and that's
            // secondary information to "there's no GPS talking to
            // this receiver at all".
            locBadge.textContent = '\U0001F4CD No GNSS Module';
            locBadge.style.background = '#3a4a63';
            locBadge.title = (gnss.last_error ? gnss.last_error + ' \u2014 ' : '') +
                              (loc ? 'using configured locator ' + loc : 'no locator configured');
        } else if (!loc) {
            locBadge.textContent = '\U0001F4CD \u2014';
            locBadge.style.background = '#3a4a63';
            locBadge.title = 'Portable locator: not set';
        } else if (provenance === 'gnss') {
            locBadge.textContent = '\U0001F4CD ' + (gnss.locator_display || loc) + ' (GPS)';
            locBadge.style.background = '#1a9850';
            const sats = gnss.satellites != null ? gnss.satellites + ' sats' : 'sats \u2014';
            const hdop = gnss.hdop != null ? 'HDOP ' + gnss.hdop : '';
            locBadge.title = 'Confirmed GNSS fix - ' + sats + (hdop ? ', ' + hdop : '');
        } else {
            locBadge.textContent = '\U0001F4CD ' + loc + ' (config)';
            locBadge.style.background = '#3a4a63';
            if (gnss.mode === 'automatic' && gnss.pending_secs != null) {
                locBadge.title = 'Configured value - GPS fix settling, ' +
                                  Math.ceil(gnss.pending_secs) + 's to confirm';
            } else if (gnss.mode === 'automatic') {
                locBadge.title = 'Configured value - no GNSS fix (no HAT, or indoors)';
            } else {
                locBadge.title = 'Configured value - GNSS mode is Manual';
            }
        }

        // Tri-watch (Stage 1) - status of every currently-enabled source
        // (any mix of RF-A, RF-B, a stream) shown side by side. No
        // priority/switching logic yet - this is purely informational.
        const tw = s.tri_watch || {};
        const twLine = document.getElementById('dual-watch-line');
        if (tw.enabled && (tw.sources || []).length > 0) {
            const parts = tw.sources.map(src => {
                const icon = src.active ? '🟢' : (src.active === false ? '⚪' : '❓');
                // A remote receiver says whom it hears, or why it is passed over.
                const why = src.type !== 'remote' ? '' : src.active ? src.callsign
                    : {elsewhere: 'on ' + (src.khz / 1000).toFixed(3) + ' MHz', ourselves: 'hearing us', unknown: 'not on the hub'}[src.state] || '';
                return `${icon} ${src.label}${why ? ' (' + why + ')' : ''}`;
            });
            twLine.textContent = `Nona-Watch: ${parts.join('  |  ')}`;
            twLine.style.display = 'block';
        } else {
            twLine.style.display = 'none';
        }

        // mpv restart counter - links through to /diagnostics for detail
        const restartCount = s.lynx?.mpv_restarts_total ?? 0;
        document.getElementById('mpv-restart-count').textContent = restartCount;

        renderLnbPsuButtons(s.picotuner?.lnb_psu);
        applyNoDcPlugRules();
        
        // Picotuner LED — in diversity mode, "locked" should mean
        // EITHER tuner is locked, since the combiner can produce a
        // perfectly good picture from just one healthy receiver.
        // Previously only ever checked tuner A, so pulling A's
        // antenna showed "Searching" even while B alone was locked
        // and the combined output was working completely fine.
        const pt = s.picotuner || {};
        const div = s.diversity || {};
        const effectiveLocked = pt.locked || (div.enabled && div.tuner_b?.locked);
        const effectiveOnline = pt.online || (div.enabled && div.tuner_b?.online);
        const led = document.getElementById('picotuner-led');
        const ptLabel = document.getElementById('picotuner-status');
        if (effectiveOnline && effectiveLocked) {
            led.className = 'led led-green';
            ptLabel.textContent = (pt.locked ? pt.callsign : div.tuner_b?.callsign) || 'Locked';
            ptLabel.className = 'small fw-bold'; ptLabel.style.color='#00ff00';
        } else if (effectiveOnline && !effectiveLocked) {
            led.className = 'led led-amber';
            ptLabel.textContent = 'Searching';
            ptLabel.className = 'small fw-bold'; ptLabel.style.color='#ffcc00';
        } else {
            led.className = 'led led-red';
            ptLabel.textContent = 'Offline';
            ptLabel.className = 'small fw-bold'; ptLabel.style.color='#ff4040';
        }

        // Status panel — RF, stream, or offline
        const panel = document.getElementById('status-panel');
        const locked = pt.locked;
        const lynxMode = s.lynx?.mode || 'idle';

        // tri_watch: Rx1 stays continuously, independently tuned in the
        // background regardless of what's currently being displayed -
        // its own panel should never be taken over by stream info in
        // that case, same principle already proven correct for Tuner
        // B's own panel below. Confirmed as a real, reported bug
        // otherwise: whichever of Rx1/stream "came up first" took this
        // shared slot, hiding the other's status entirely.
        const triWatchUsesRx1 = tw.enabled && (tw.sources || []).some(src => src.type === 'rf' && src.rcv === 1);
        // Rx 1's panel always shows Rx 1. It used to be taken over by
        // stream information whenever a stream played outside Tri-Watch,
        // which made Rx 1 and Rx 2 vanish from the page entirely rather
        // than sitting collapsed with their badges - and put an RTMP feed
        // from another repeater under a heading claiming it was this
        // receiver's own tuner. The stream has its own panel further
        // down; it was simply gated to Tri-Watch until now.
        // The same button on the Picotuner's own card, which is the
        // twin of the Remote Receivers card and so where a Watch button
        // is looked for first. Rx 1, or the pair in diversity.
        const rfHdr = document.getElementById('rf-reception-header');
        if (rfHdr) {
            const html = '&#x1F4FB; RF Reception (Picotuner)'
                       + (pt.online ? localWatchHtml(1, s) : '');
            // Only when it changed, so a click is never lost to a redraw.
            // Compared against what was last WRITTEN, not innerHTML: the
            // browser normalises innerHTML (entities become characters),
            // so that comparison never matches and redraws every poll.
            if (rfHdr.dataset.drawn !== html) {
                rfHdr.innerHTML = html;
                rfHdr.dataset.drawn = html;
            }
        }
        setPanelState('status-panel-header', 'status-panel',
                      '&#x1F4E1; Tuner Rx 1',
                      !pt.online ? 'offline' : (locked ? 'locked' : 'idle'),
                      pt.online ? localWatchHtml(1, s) : '');

        if (!pt.online) {
            panel.innerHTML = '<div class="text-danger small text-center mt-2">Picotuner offline</div>';
        } else if (locked) {
            // No "Lock" row: the header badge above says it, and saying
            // it twice a few pixels apart is noise.
            const rows = [
                ['Callsign',  pt.callsign || '—'],
                ['Service',  pt.service || '—'],
                ['Provider', pt.programme || '—'],
            ];
            if (pt.lnb_lo_khz && pt.downlink_frequency != null) {
                rows.push(['Downlink', pt.downlink_frequency.toFixed(3) + ' MHz']);
                rows.push(['IF', pt.frequency ? pt.frequency + ' MHz' : '—']);
                rows.push(['LNB LO', (pt.lnb_lo_khz/1000).toFixed(3) + ' MHz']);
            } else {
                rows.push(['Frequency', pt.frequency ? pt.frequency + ' MHz' : '—']);
            }
            rows.push(
                ['Symbol Rate', pt.symbol_rate ? pt.symbol_rate + ' kS/s' : '—'],
                ['MER',       pt.mer ? pt.mer + ' dB' : '—'],
                ['Margin',    pt.margin ? pt.margin + ' dB' : '—'],
                ['Level',     (pt.dbm && pt.dbm !== '0') ? pt.dbm + ' dBm' : (pt.level ? '-' + pt.level + ' dBm' : '—')],
                ['Mode',      pt.modcod || '—'],
                ['Codec',     pt.codec || '—'],
                ['Audio Codec', pt.audio_codec || '—'],
                ['Firmware',  '<span style="font-size:0.85em">' + (pt.firmware || '—') + '</span>'],
            );
            panel.innerHTML = rows.map(r =>
                '<div class="d-flex justify-content-between mb-1" style="flex-wrap:wrap; gap: 4px 12px;"><span>' + r[0] + '</span>' +
                '<span class="status-value">' + r[1] + '</span></div>'
            ).join('');
        } else {
            panel.innerHTML =
                '<div class="d-flex justify-content-between mb-2"><span>Lock</span>' +
                '<span class="badge bg-danger">NO LOCK</span></div>' +
                '<div class="text-muted small text-center mt-2">Searching for signal...</div>';
        }

        // Diversity: second tuner panel, shown while diversity mode is
        // active OR while tri_watch has an RF source configured for
        // rcv=2 - picotuner_state_b is always correctly populated
        // either way, but this panel used to be the ONLY place any of
        // that data (callsign, MER, margin, etc.) was ever shown, and
        // it was gated to diversity mode specifically. tri_watch users
        // previously had no way to see Rx2's detailed lock info at all
        // beyond the arbitrator's own simple green/grey indicator -
        // confirmed as a real, reported gap.
        const triWatchUsesRx2 = (s.tri_watch?.sources || []).some(src => src.type === 'rf' && src.rcv === 2);
        const panelB = document.getElementById('diversity-panel-b');
        // Always shown. It used to appear only under diversity or
        // Tri-Watch, so on an ordinary receiver Rx 2 was absent from the
        // page entirely - and an input you cannot see is one you have to
        // remember to miss. Red OFFLINE when nothing is using it, which
        // is what rcv=2 genuinely is outside those modes: never tuned,
        // so never locked.
        panelB.style.display = '';
        if (true) {
            panelB.style.display = '';
            const b = div.tuner_b || {};
            const bodyB = document.getElementById('status-panel-b');
            if (b.online && b.locked) {
                const rowsB = [
                    ['Callsign',  b.callsign || '—'],
                    ['Service',  b.service || '—'],
                    ['Provider', b.programme || '—'],  // ptwh0v3k+ (2026-07-23): now genuinely available for rcv=2, confirmed in the live $0,2 capture
                    ['Frequency', b.frequency ? b.frequency + ' MHz' : '—'],
                    ['Symbol Rate', b.symbol_rate ? b.symbol_rate + ' kS/s' : '—'],
                    ['MER',       b.mer ? b.mer + ' dB' : '—'],
                    ['Margin',    b.margin ? b.margin + ' dB' : '—'],
                    ['Level',     (b.dbm && b.dbm !== '0') ? b.dbm + ' dBm' : '—'],  // a literal "0" is a known, documented Picotuner firmware quirk for rcv=2, not a genuine reading - treated the same as no data
                    ['Mode',      b.modcod || '—'],
                    ['Codec',     b.codec || '—'],
                    ['Audio Codec', b.audio_codec || '—'],
                    ['Firmware',  '<span style="font-size:0.85em">' + (b.firmware || '—') + '</span>'],
                ];
                bodyB.innerHTML = rowsB.map(r =>
                    '<div class="d-flex justify-content-between mb-1" style="flex-wrap:wrap; gap: 4px 12px;"><span>' + r[0] + '</span>' +
                    '<span class="status-value">' + r[1] + '</span></div>'
                ).join('');
            }
            // Body collapses when there is no lock - the header's own
            // badge already says why, and the space belongs to whichever
            // input is actually working.
            setPanelState('status-panel-b-header', 'status-panel-b',
                          '&#x1F4E1; Tuner Rx 2',
                          (b.online && b.locked) ? 'locked' : (b.online ? 'idle' : 'offline'),
                          b.online ? localWatchHtml(2, s) : '');
            // Live combining stats - the combiner's own rolling window,
            // not a cumulative-since-start figure. Diversity-only,
            // deliberately not shown for tri_watch - there's no
            // combiner running in that mode, so nothing to report here.
            if (div.enabled) {
                const statsLine = document.getElementById('diversity-stats-line');
                const siteName = document.getElementById('site-name');
                statsLine.style.display = '';
                siteName.style.display = 'none';
                const st = div.stats;
                if (st) {
                    statsLine.textContent =
                        `Diversity: A ${st.window_pct_a?.toFixed(0) ?? '—'}% \u00b7 B ${st.window_pct_b?.toFixed(0) ?? '—'}% \u00b7 gaps ${st.window_pct_gap?.toFixed(1) ?? '—'}%`;
                } else {
                    statsLine.textContent = 'Diversity: combiner starting...';
                }
            }
        }
        if (!(div.enabled || triWatchUsesRx2)) {
            // The combining-stats line belongs to diversity alone and is
            // still hidden when it is not running - only the panel itself
            // became permanent, not the stats.
            document.getElementById('diversity-stats-line').style.display = 'none';
            document.getElementById('site-name').style.display = '';
            // Amber, not red: Rx 2 is a second receiver on the SAME
            // Picotuner, so if the Picotuner is online then so is Rx 2 -
            // it is simply not tuned to anything outside diversity or
            // Tri-Watch. Red is reserved for genuinely unreachable, which
            // for Rx 2 means the Picotuner itself being off.
            // Locked is still possible here: something can tune rcv 2
            // through the API, and its Watch button exists for exactly
            // that case. Reported as it is rather than assumed idle.
            const bPlain = div.tuner_b || {};
            setPanelState('status-panel-b-header', 'status-panel-b',
                          '&#x1F4E1; Tuner Rx 2',
                          !pt.online ? 'offline' : (bPlain.locked ? 'locked' : 'idle'),
                          pt.online ? localWatchHtml(2, s) : '');
        }

        // tri_watch: the stream's own info, shown independently of Rx1's
        // panel above - only needed when that panel is actually showing
        // Rx1's own RF details instead (triWatchUsesRx1), since otherwise
        // the stream info is already correctly shown there and showing it
        // twice would just be a duplicate.
        const streamPanel = document.getElementById('tri-watch-stream-panel');
        // Whenever a stream is playing, in any mode. Previously gated to
        // Tri-Watch, which is the only reason ordinary stream mode had to
        // borrow Rx 1's panel at all.
        // Always shown, for the same reason as Rx 2 above: red OFFLINE
        // when nothing is playing rather than absent from the page.
        streamPanel.style.display = '';
        // A Slave plays through the stream path but is not a stream,
        // and showing it in both panels leaves no way to tell which
        // input is actually on screen once there is more than one of
        // either. Its own panel reports it; this one stays idle.
        const streamIsRemote = s.lynx?.stream_is_remote === true;
        if (lynxMode === 'stream' && !streamIsRemote) {
            streamPanel.style.display = '';
            const info = s.lynx?.stream_info || {};
            const bitrate = info.bitrate_kbps;
            const protocol = s.lynx?.stream_protocol;
            const streamRows = [
                ['Stream',     s.lynx?.stream_name || '—'],
                ['Protocol',   protocol || '—'],
                ['Bitrate',    bitrate != null ? bitrate.toFixed(0) + ' kbps' : '—'],
                ['Video',      info.video_codec || '—'],
                ['Audio',      info.audio_codec || '—'],
            ];
            document.getElementById('tri-watch-stream-status').innerHTML = streamRows.map(r =>
                '<div class="d-flex justify-content-between mb-1" style="flex-wrap:wrap; gap: 4px 12px;"><span>' + r[0] + '</span>' +
                '<span class="status-value">' + r[1] + '</span></div>'
            ).join('');
            // Green only if data is actually arriving. mpv reports a
            // bitrate while a stream is flowing and nothing when it is
            // not, so this is the honest signal - and it was already
            // being displayed in the body, just not consulted for the
            // badge. Amber here means the stream is selected but silent,
            // which is a real and useful distinction from playing.
            setPanelState('tri-watch-stream-header', 'tri-watch-stream-status',
                          '&#x1F4FA; Stream',
                          (bitrate != null && bitrate > 0) ? 'locked' : 'idle');
        } else {
            // Amber when BATC is reachable and nothing is simply playing;
            // red only when BATC itself cannot be reached. "Nothing on"
            // and "no internet" look identical otherwise, and only one of
            // them is a fault.
            setPanelState('tri-watch-stream-header', 'tri-watch-stream-status',
                          '&#x1F4FA; Stream',
                          (s.batc?.online === false) ? 'offline' : 'idle');
        }

        // Slave Rx - a receiver at another site. Only the text status port
        // exists so far, so there is no MER or margin to show: online,
        // lock state, frequency and callsign is genuinely all there is,
        // and the header carries most of it.
        // One panel per Slave, built on first sight and updated in
        // place thereafter. Rebuilding the markup on every poll would
        // throw away and recreate DOM three times a second on a page
        // somebody may be reading, and would fight any control added to
        // these panels later by destroying it mid-click.
        // HDHomeRun panels: DVB-T2 and ATSC 3.0, one per kind of box.
        // Looked up both ways: the status payload nests some blocks under
        // "lynx" and exposes others at the top level, and this renderer is
        // called with both shapes. An older server without the per-kind
        // blocks is shown in the DVB-T2 panel, as before.
        const L_ = s.lynx || {};
        const si = L_.stream_info || s.stream_info || {};
        const hdvb = L_.hdhomerun_dvb || s.hdhomerun_dvb
            || ((L_.hdhomerun_atsc || s.hdhomerun_atsc) ? null : (L_.hdhomerun || s.hdhomerun || null));
        const hatsc = L_.hdhomerun_atsc || s.hdhomerun_atsc || null;
        renderHdhrPanel(hdvb, si, 'dvbt', '&#x1F4FA; DVB-T2');
        renderHdhrPanel(hatsc, si, 'atsc', '&#x1F4FA; ATSC 3.0');

        const remotes = s.remotes || [];
        const remoteHost = document.getElementById('remote-panels');
        remotes.forEach(function (rem) {
            const id = 'remote-' + rem.index;
            let panel = document.getElementById(id);
            // A placeholder Remote Rx slot (only there to keep the USB
            // Minitiouner's index fixed): no panel until it is switched on.
            if (rem.hidden) {
                if (panel) panel.remove();
                return;
            }
            if (!panel) {
                panel = document.createElement('div');
                panel.className = 'card mt-2';
                panel.id = id;
                panel.innerHTML =
                    '<div class="card-header" id="' + id + '-header">&#x1F4E1; Remote Rx</div>' +
                    '<div class="card-body" id="' + id + '-status"></div>';
                remoteHost.appendChild(panel);
            }
            // Locator in the header rather than as a row: it is the one
            // thing a Slave has that a local receiver does not, and putting
            // it in the rows is what stopped the two panels looking alike.
            // The USB Minitiouner is on this box: a plug, not a dish, and
            // no locator, so it never reads as a site somewhere else.
            const label = rem.local
                ? '&#x1F50C; ' + (rem.name || 'USB Minitiouner')
                : '&#x1F4E1; ' + (rem.name || 'Remote Rx')
                        + (rem.locator ? ' — ' + rem.locator : '');
            // Shown like every other panel, used or not (21 Nov 2026). A
            // Remote Rx switched off in Config says so instead of vanishing,
            // which looked exactly like a fault.
            if (!rem.enabled) {
                setPanelState(id + '-header', id + '-status', label, 'offline');
                document.getElementById(id + '-status').innerHTML =
                    '<div class="text-muted small">Switched off in Config ('
                    + (rem.local ? 'USB Minitiouner' : 'Remote Rx') + ': Enabled).</div>';
                return;
            }
            if (rem.local && rem.installed === false) {
                setPanelState(id + '-header', id + '-status', label, 'offline');
                document.getElementById(id + '-status').innerHTML =
                    '<div class="text-muted small">Not installed yet: run '
                    + '<code>~/lynx/slave/install.sh --local</code> on this receiver.</div>';
                return;
            }
            // The Update button goes in the HEADER, not in the rows
            // below. setPanelState hides the body of a panel that is
            // not locked, so a button in the rows was invisible on
            // exactly the Remote Rx that most needed it: the one that
            // is unlocked, deaf or misbehaving. The protocol had no
            // such restriction - the heartbeat and the update command
            // never cared about lock - but the interface did, which
            // from the operator's side is the same thing.
            const vr = rem.version;
            // "stale", not "behind": the Remote Rx holds a checkout of
            // this whole repository, so its commit stops matching ours
            // after any change at all, documentation included. Pressing
            // Update restarts the service and writes to the card's SD,
            // so the button appears only when something the Remote Rx
            // actually runs has changed.
            //
            // It ALSO appears when the two are on different branches,
            // with a different word on it. The update command only
            // ever points a Remote Rx at this receiver's own branch,
            // so the same button does the job - but calling it Update
            // would be wrong, because it may well be going backwards.
            //
            // Without this, merging beta-wip into beta and moving the
            // receiver across strands every Remote Rx on beta-wip with
            // no button, for ever, recoverable only over ssh. The one
            // machine nobody can reach must not be strandable from
            // here (G8YTZ, 24 Nov 2026).
            const moveTo = vr && vr.branch_differs ? vr.local_branch : null;
            // Never on the USB Minitiouner: it runs this receiver's own
            // checkout, which Update Now looks after.
            const hdrBtn = (!rem.local && vr && (vr.stale || moveTo))
                ? '<button class="btn btn-sm btn-danger py-0 px-2" '
                  + 'style="float:right; margin-right:8px; font-size:0.75em;" '
                  // stopPropagation so pressing it can never also
                  // act on the panel it is sitting on.
                  + 'onclick="event.stopPropagation(); updateSlave('
                  + rem.index + ')">'
                  + (moveTo ? 'Move to ' + moveTo : 'Update') + '</button>'
                : '';
            const st = !rem.online ? 'offline' : (rem.locked ? 'locked' : 'idle');
            // Watch sits beside Update: every receiver panel, local or
            // Remote, now says in its own header whether it is the one
            // on screen and offers to put it there.
            setPanelState(id + '-header', id + '-status', label, st,
                          hdrBtn + remoteWatchHtml(rem, s));
            // A Knucker is a DVB-T/T2 receiver and measures different
            // things, so it gets the HDHomeRun's row set rather than the
            // Minitiouner's: the same rows, labels and units as the
            // HDHomeRun panel already uses, because that is the other
            // DVB-T/T2 receiver here and two DVB-T/T2 panels that read
            // differently would be a fault.
            //
            // The dash tests are "not null and not empty" rather than
            // truthy, deliberately: 0 % is a real reading from a tuner
            // that has lost the signal, and a truthy test would show it
            // as a dash - which looks like a tuner saying nothing
            // instead of one saying zero.
            const val = v => (v !== null && v !== undefined && v !== '') ? v : null;
            // A tuner the Remote Rx can name but not drive. Say so,
            // rather than drawing a Minitiouner's rows with a dash in
            // every one: that reads as a signal problem and sends
            // somebody up a ladder to check an aerial that is fine.
            const rows = rem.tuner_note ? [
                ['Tuner',       rem.tuner_note],
                ['Frequency',   rem.frequency ? rem.frequency + ' MHz' : '—'],
                ['Receiving',   'nothing — no driver for this tuner here'],
                ['Fix',         'slave/install.sh --picotuner on that card'],
                ['Updatable',   'yes — the fix can arrive by Update'],
            ] : rem.tuner === 'knucker' ? [
                ['Callsign',    rem.callsign || '—'],
                ['Service',     rem.service || '—'],
                ['Frequency',   rem.frequency ? rem.frequency + ' MHz' : '—'],
                ['Bandwidth',   val(rem.bandwidth) !== null ? rem.bandwidth + ' kHz' : '—'],
                ['Standard',    rem.standard || '—'],
                ['Mode',        rem.modcod || '—'],
                ['SNR',         val(rem.snr) !== null ? rem.snr + ' dB' : '—'],
                ['Level',       val(rem.ssi) !== null ? rem.ssi + ' %' : '—'],
                ['SNQ',         val(rem.sqi) !== null ? rem.sqi + ' %' : '—'],
                ['PER',         val(rem.per) !== null ? rem.per : '—'],
            ] : [
                // A Minitiouner Remote Rx: deliberately the local
                // receiver's row set, in its order and with its units. It
                // sends the same fields under the same tags, so anything
                // that reads differently here is a fault rather than a
                // difference worth preserving.
                ['Callsign',    rem.callsign || '—'],
                ['Service',  rem.service || '—'],
                ['Provider',    rem.programme || '—'],
                ['Frequency',   rem.frequency ? rem.frequency + ' MHz' : '—'],
                ['Symbol Rate', rem.symbol_rate ? rem.symbol_rate + ' kS/s' : '—'],
                ['MER',         rem.mer ? rem.mer + ' dB' : '—'],
                ['Margin',      rem.margin ? rem.margin + ' dB' : '—'],
                ['Level',       (rem.dbm && rem.dbm !== '0') ? rem.dbm + ' dBm' : '—'],
                ['Mode',        rem.modcod || '—'],
                ['Codec',       rem.codec || '—'],
                ['Audio Codec', rem.audio_codec || '—'],
                // A Slave runs Longmynd on a Pico adaptor, not Picotuner
                // firmware. There is no equivalent to report, and a dash
                // says so more honestly than something invented.
                ['Firmware',    '—'],
            ];
            // The link back to here (21 Nov 2026): SRT with its health,
            // or plain UDP on the LAN.
            const lk = rem.link;
            if (lk && lk.transport === 'SRT') {
                if (lk.connected) {
                    rows.push(['Link', 'SRT, port ' + lk.port]);
                    rows.push(['Round trip', lk.rtt_ms != null ? lk.rtt_ms + ' ms' : '—']);
                    rows.push(['Link rate', lk.mbps != null ? lk.mbps.toFixed(2) + ' Mb/s' : '—']);
                    rows.push(['SRT latency', lk.latency_ms != null ? lk.latency_ms + ' ms' : '—']);
                    rows.push(['Lost / resent / dropped', lk.lost + ' / ' + lk.resent + ' / ' + lk.dropped]);
                } else {
                    rows.push(['Link', 'SRT, waiting on port ' + lk.port + (lk.error ? ' (' + lk.error + ')' : '')]);
                }
            } else if (lk && lk.transport === 'UDP') {
                rows.push(['Link', 'UDP (LAN)']);
            }
            // OUTSIDE the link block on purpose. This is a property of
            // the Remote Rx, not of the SRT session, and it was first
            // written inside it - so every time the link flickered the
            // signal reading vanished with it (G8YTZ, 24 Nov 2026).
            // That is exactly backwards: the moment the link drops is
            // the moment you most want to know the radio is weak.
            //
            // Drawn whenever the Remote Rx has reported one, connected
            // or not. Older units report nothing and get no row, which
            // is honest: "unknown" and "wired" are different things and
            // only one of them is reassuring.
            if (rem.net_kind === 'wifi') {
                const s = rem.net_dbm != null
                    ? rem.net_dbm + ' dBm' + (
                        rem.net_dbm >= -60 ? ' — strong'
                        : rem.net_dbm >= -70 ? ' — fine'
                        : rem.net_dbm >= -80 ? ' — marginal, expect loss'
                        : ' — poor, expect loss')
                    : 'signal unknown';
                rows.push(['Wi-Fi', s]);
            } else if (rem.net_kind === 'wired') {
                rows.push(['Network', 'wired']);
            }
            // A Remote Rx with a list of receivers says which one its
            // pictures go to. None for one receiver, or an older unit.
            if (rem.dst_role === 'active') {
                rows.push(['Pictures', 'Coming here (receiver ' + rem.dst_pos + ')']);
            } else if (rem.dst_role === 'standby') {
                rows.push(['Pictures', 'Going to ' + rem.dst_host + ' (this receiver is ' + rem.dst_pos.split('/')[0] + ' of ' + rem.dst_pos.split('/')[1] + ')']);
            }
            const se = rem.settings;
            if (se && se.state !== 'not reported') {
                const word = {applied: 'Applied', sending: 'Sending…',
                              'not set here': 'Not set on this receiver',
                              'no key on the Slave': 'No key on the Remote Rx'}[se.state] || se.state;
                rows.push(['Settings', word]);
            }
            // What the Remote Rx is running. Shown only once it has
            // reported one: a dash here would suggest the feature is
            // broken on a Remote Rx too old to send it.
            if (vr && vr.remote) {
                let v = vr.remote;
                if (vr.remote_branch && vr.remote_branch !== '-') {
                    v += ' on ' + vr.remote_branch;
                }
                if (vr.modified) { v += ' (edited here)'; }
                // The row says what it runs; the header button is where
                // you act. Deliberately not both: two Update buttons on
                // one panel is a question about whether they do the
                // same thing.
                if (vr.branch_differs) {
                    // Named explicitly. "on beta-wip" alone leaves the
                    // reader to remember what this receiver is on, and
                    // the whole point of the row is the mismatch.
                    v += ' — this receiver is on ' + vr.local_branch;
                } else if (vr.stale) {
                    v += ' — update available';
                } else if (vr.behind) {
                    // Said plainly rather than hidden: the operator can
                    // see it is not on our commit, and also that there
                    // is no reason to do anything about it.
                    v += ' — behind, nothing it runs';
                }
                rows.push(['Version', v]);
            }
            document.getElementById(id + '-status').innerHTML = rows.map(r =>
                '<div class="d-flex justify-content-between mb-1" style="flex-wrap:wrap; gap: 4px 12px;"><span>' + r[0] + '</span>' +
                '<span class="status-value">' + r[1] + '</span></div>'
            ).join('');
        });
    } catch(e) {
        document.getElementById('status-panel').innerHTML = '<div class="text-danger small">Status unavailable</div>';
    }
}

// ── Load presets ──────────────────────────────────────────────
async function loadPresets() {
    try {
        const data = await api('GET', '/api/presets');
        const local = (data.local || []).map(p => ({...p, _local: true}));
        // One list, every kind. /api/preset dispatches on the preset's
        // own type, so clicking a DVB-T2 memory tunes the HDHomeRun
        // rather than handing the Picotuner a number in the wrong
        // unit - which is why these used to be filtered apart.
        //
        // One list also because the Knobler turns through one, and a
        // memory the front panel cannot reach may as well not exist.
        const all = [...local, ...(data.ryde || [])];
        const el = document.getElementById('preset-list');
        if (!all.length) { el.innerHTML = '<div class="text-muted small">No presets</div>'; return; }
        el.innerHTML = all.map(p => `
            <div class="d-flex align-items-center gap-1 mb-1">
                <button class="btn btn-outline-secondary btn-sm flex-grow-1 text-start text-light" 
                        onclick="tunePreset('${p.name}')">
                    ${(p.type === 'stream') ? '&#x1F4F6; ' : (p.type === 'dvbt') ? '&#x1F4FA; ' : '&#x1F4E1; '}${p.name}
                    ${p.freq ? '<small class="text-muted float-end">' + (p.freq/1000).toFixed(3) + ' MHz</small>'
                             : p.freq_hz ? '<small class="text-muted float-end">' + (p.freq_hz/1e6).toFixed(3) + ' MHz</small>' : ''}
                </button>
                ${p._local ? `<button class="btn btn-outline-danger btn-sm" title="Delete" onclick="deletePreset('${p.name}')">&times;</button>` : ''}
            </div>
        `).join('');
    } catch(e) {}
}

function getLnbLoKhz() {
    const sel = document.getElementById('lnb-select').value;
    if (sel === 'custom') {
        return parseInt(document.getElementById('lnb-custom-input').value) || 0;
    }
    return parseInt(sel) || 0;
}

// Equipment that LNB supply voltage destroys: a SpyVerter expects
// 4.2-5.5V on the pin an LNB gets 13 or 18V on, and an IC-9700's IF is
// a receiver OUTPUT.
//
// The only real protection is that no voltage generator is fitted on
// the plug it is connected to. Plug A always has one and is live from
// the moment the board powers up - before Lynx runs - so nothing in
// software can make plug A safe. Plug B has none as standard; one has
// to be added by hand.
//
// So the rule is simply: these converters are plug B, and only when
// plug B has no generator fitted. Anything else is not offered. That
// is as far as software can honestly go.
function applyNoDcPlugRules() {
    const sel = document.getElementById('lnb-select');
    const plugSel = document.getElementById('plug-select');
    if (!sel || !plugSel) return;

    // Only usable once the Picotuner has actually said plug B has no
    // generator. Before the first status arrives the safe assumption is
    // that it HAS one - offering the converter and withdrawing it a
    // second later would be worse than a brief wait.
    const bAbsent = !!(lastLnbPsuState && lastLnbPsuState['plug_b'] === 'absent');

    for (const opt of sel.options) {
        if (opt.dataset && opt.dataset.nodc === '1') {
            opt.disabled = !bAbsent;
            opt.title = bAbsent
                ? 'Connect to plug B. Plug A carries LNB voltage from power-up and would destroy it.'
                : 'Unavailable: a voltage generator is fitted on plug B. It has to be physically '
                  + 'removed before this can be connected - LNB voltage destroys a SpyVerter or an '
                  + "IC-9700's IF output, and plug A is live from power-up so it can never be used.";
        }
    }

    const chosen = sel.options[sel.selectedIndex];
    const noDc = !!(chosen && chosen.dataset && chosen.dataset.nodc === '1');
    for (const opt of plugSel.options) {
        if (opt.value === 'a' || opt.value === 'diversity') {
            opt.disabled = noDc;
            opt.title = noDc
                ? 'Plug A carries LNB voltage from the moment the board powers up, before Lynx '
                  + 'starts. The selected converter would be destroyed. Use plug B.'
                : '';
        }
    }
    if (noDc && plugSel.value !== 'b') plugSel.value = 'b';
}

function onLnbSelectChange() {
    const isCustom = document.getElementById('lnb-select').value === 'custom';
    document.getElementById('lnb-custom-col').style.display = isCustom ? '' : 'none';
    applyNoDcPlugRules();
}

async function saveMemory() {
    const freq = parseInt(document.getElementById('freq-input').value);
    const sr = parseInt(document.getElementById('sr-input').value);
    const plug = document.getElementById('plug-select').value;
    const lnb_lo_khz = getLnbLoKhz();
    if (!freq || !sr) return;
    const name = prompt('Name this preset:', `${(freq/1000).toFixed(3)} MHz`);
    if (name === null) return;  // cancelled
    const result = await api('POST', '/api/presets/add', {type: 'rf', freq, sr, plug, lnb_lo_khz, name});
    if (result?.note === 'already saved') {
        alert('A preset with this exact name, frequency, symbol rate, plug, and LNB LO already exists — not saved as a duplicate.');
    } else if (result?.note === 'name already used') {
        alert(`A preset named "${name}" already exists with different tuning — please choose a different name.`);
    }
    await loadPresets();
}

async function saveStreamMemory(url, suggestedName) {
    if (!url) { alert('No stream URL to save.'); return; }
    const name = prompt('Name this stream memory:', suggestedName || '');
    if (name === null) return;  // cancelled
    if (!name.trim()) { alert('A stream memory needs a name.'); return; }
    const result = await api('POST', '/api/presets/add', {type: 'stream', url, name});
    if (result?.note === 'already saved') {
        alert('A memory with this exact name and URL already exists — not saved as a duplicate.');
    } else if (result?.note === 'name already used') {
        alert(`A memory named "${name}" already exists — please choose a different name.`);
    }
    await loadPresets();
}

async function saveBootDefault() {
    const freq = parseInt(document.getElementById('freq-input').value);
    const sr = parseInt(document.getElementById('sr-input').value);
    const plug = document.getElementById('plug-select').value;
    const lnb_lo_khz = getLnbLoKhz();
    if (!freq || !sr) return;
    if (!confirm(`Use ${(freq/1000).toFixed(3)} MHz / ${sr} kS/s as the fallback ` +
                 `frequency on startup, whenever there's nothing previous to resume?`)) return;
    await api('POST', '/api/boot-default', {freq, sr, plug, lnb_lo_khz});
    await loadBootDefault();
}

async function loadBootDefault() {
    try {
        const data = await api('GET', '/api/boot-default');
        const note = document.getElementById('boot-default-note');
        if (data && data.freq) {
            note.textContent = `Default boot: ${(data.freq/1000).toFixed(3)} MHz / ${data.sr} kS/s`;
        } else {
            note.textContent = 'No default boot preset set';
        }
    } catch(e) {}
}

async function deletePreset(name) {
    if (!confirm(`Remove preset "${name}"?`)) return;
    await api('POST', '/api/presets/remove', {name});
    await loadPresets();
}

// ── Load live streams ─────────────────────────────────────────
async function loadLiveStreams() {
    const el = document.getElementById('stream-list');
    el.innerHTML = '<div class="text-muted small p-3">Fetching live streams...</div>';
    try {
        const data = await api('GET', '/api/streams/live');
        if (!data.streams?.length) {
            el.innerHTML = '<div class="text-muted small p-3">No live streams right now</div>';
            return;
        }
        // Show cache age in the card header
        const age = data.cache_age_seconds;
        const ageStr = age < 60 ? `${age}s ago` : `${Math.floor(age/60)}m ago`;
        const btn = document.querySelector('[onclick="refreshLiveStreams()"]'); if(btn) btn.textContent = `↻ ${ageStr}`;
        
        el.innerHTML = data.streams.map((s,i) => `
            <div class="stream-item p-2 border-bottom border-secondary d-flex justify-content-between align-items-center"
                 data-url="${s.url}" data-name="${s.name}" data-idx="${i}"
                 onclick="playStream(this.dataset.url, this.dataset.name)">
                <span class="small text-light">${s.name}</span>
                <span class="d-flex align-items-center gap-1">
                    ${s.repeater ? '<span class="badge bg-primary" style="font-size:0.65em">REP</span>' : ''}
                    <button class="btn btn-outline-warning btn-sm py-0 px-1" title="Save as a Dial memory"
                            onclick="event.stopPropagation(); saveStreamMemory(this.closest('.stream-item').dataset.url, this.closest('.stream-item').dataset.name)">&#x1F4BE;</button>
                </span>
            </div>
        `).join('');
    } catch(e) {
        el.innerHTML = '<div class="text-danger small p-3">BATC API unavailable</div>';
    }
}

// ── Slave Receivers ──────────────────────────────────────────
// Reads the same /api/status the panels read rather than its own
// endpoint: the list and the panels then cannot disagree about which
// Slaves exist or what they are called.
async function loadSlaves() {
    const el = document.getElementById('slave-list');
    if (!el) return;
    try {
        const s = await api('GET', '/api/status');
        const remotes = (s.remotes || []).filter(function (r) { return !r.hidden; });
        if (!remotes.length) {
            el.innerHTML = '<div class="text-muted small p-3">No Remote Rx configured</div>';
            return;
        }
        const L_ = s.lynx || {};
        const onAir = L_.active_receiver ?? s.active_receiver;
        const html = remotes.map(function (r) {
            // Three states, same meanings as the panel badges: video
            // arriving, heard from but no video, nothing at all.
            var live = r.video && r.video.live;
            var onScreen = onAir === 11 + r.index;
            var badge = !r.enabled
                ? '<span class="badge bg-secondary" style="font-size:0.65em">OFF</span>'
                : (!r.online
                    ? '<span class="badge bg-danger" style="font-size:0.65em">OFFLINE</span>'
                    : (live
                        ? '<span class="badge bg-success" style="font-size:0.65em">VIDEO</span>'
                        : '<span class="badge bg-warning text-dark" style="font-size:0.65em">NO VIDEO</span>'));
            // A Watch button, like a preset (21 Nov 2026). Only a Remote Rx
            // that is actually sending video can be chosen: selecting one
            // that is not would just black the screen, so the greyed
            // button says why instead.
            var why = !r.enabled ? 'Switched off in Config'
                    : (!r.online ? 'Not heard from' : (live ? '' : 'No video arriving yet'));
            var btn = onScreen
                ? '<span class="badge bg-success">&#x25B6; On screen</span>'
                : (why
                    ? '<button class="btn btn-sm btn-outline-secondary py-0" disabled title="' + why + '">&#x25B6; Watch</button>'
                    : '<button class="btn btn-sm btn-outline-success py-0" onclick="playSlave(' + r.index + ')">&#x25B6; Watch</button>');
            var kbps = live ? (r.video.kbps + ' kbps') : '';
            return '<div class="stream-item p-2 border-bottom border-secondary d-flex justify-content-between align-items-center gap-2">'
                 + '<span class="small text-light">' + (r.local ? '&#x1F50C; ' : '')
                 + (r.name || (r.local ? 'USB Minitiouner' : ('Remote Rx ' + (r.index + 1))))
                 + (r.locator ? ' <span class="text-muted">' + r.locator + '</span>' : '')
                 + (r.callsign ? '<br><span class="text-muted">' + r.callsign + '</span>' : '')
                 + (why && !onScreen ? '<br><span class="text-muted" style="font-size:0.8em">' + why + '</span>' : '')
                 + '</span><span class="d-flex align-items-center gap-2">'
                 + '<span class="text-muted small">' + kbps + '</span>' + badge + btn + '</span></div>';
        }).join('');
        // Redrawn only when something changed, so a click is never lost.
        if (el.innerHTML !== html) el.innerHTML = html;
    } catch (e) {
        el.innerHTML = '<div class="text-danger small p-3">Remote Rx list unavailable</div>';
    }
}

// The local twin of a Remote Rx's Watch button, sitting in the
// panel header where the Remote panels keep their Update button. The
// badge for the receiver on screen is real state - the server owns
// it - unlike the Lynx Bar's toggle, which has to stay momentary.
//
// Diversity makes Rx 1 and Rx 2 one picture, so both panels show the
// same pair button and the same On screen badge. Tri-Watch is choosing
// for itself, so it gets the badge but no button.
function localWatchHtml(rid, s) {
    const L_ = s.lynx || {};
    const onAir = L_.active_receiver ?? s.active_receiver;
    const pair = !!(s.diversity || {}).enabled;
    const triWatch = !!(s.tri_watch || {}).enabled;
    const rf = (L_.mode || '') === 'rf';
    const onScreen = rf && (pair ? onAir === 1 : onAir === rid);
    const style = 'style="float:right; margin-right:8px; font-size:0.75em;"';
    if (onScreen) {
        return '<span class="badge bg-success" ' + style + '>&#x25B6; On screen</span>';
    }
    if (triWatch) return '';
    const bLocked = !!((s.diversity || {}).tuner_b || {}).locked;
    // In diversity there is no Watch: leave diversity first (Justin,
    // 1 Dec 2026). The greyed button carries the note on hover.
    const divTuned = pair || !!(s.diversity || {}).tuned;
    const why = divTuned ? 'In diversity mode - leave diversity first (tune a single receiver) to watch one tuner'
              : !rf ? 'Not in RF mode - tune or choose a preset to return to a receiver'
              : (rid === 2 && !bLocked ? 'Rx 2 is not tuned to anything' : '');
    const label = '&#x25B6; Watch';
    // The note goes on a wrapper: Bootstrap gives a disabled button
    // pointer-events: none, so a title on the button itself never shows.
    return why
        ? '<span title="' + why + '" style="float:right; margin-right:8px; cursor:help;">'
          + '<button class="btn btn-sm btn-outline-secondary py-0 px-2" style="font-size:0.75em;"'
          + ' disabled>' + label + '</button></span>'
        : '<button class="btn btn-sm btn-outline-success py-0 px-2" ' + style
          // stopPropagation: a click on the button must not also open
          // or shut the panel it sits on.
          + ' onclick="event.stopPropagation(); watchLocal(' + rid + ')">'
          + label + '</button>';
}

// The same button for a Remote Rx panel. Same rules as the Remote
// Receivers list it mirrors: only a unit actually sending video can be
// chosen, since choosing one that is not would just black the screen,
// so the greyed button says why instead.
function remoteWatchHtml(rem, s) {
    const L_ = s.lynx || {};
    const onAir = L_.active_receiver ?? s.active_receiver;
    const style = 'style="float:right; margin-right:8px; font-size:0.75em;"';
    if ((L_.mode || '') === 'rf' && onAir === 11 + rem.index) {
        return '<span class="badge bg-success" ' + style + '>&#x25B6; On screen</span>';
    }
    const live = rem.video && rem.video.live;
    const why = !rem.enabled ? 'Switched off in Config'
              : (!rem.online ? 'Not heard from'
                 : (live ? '' : 'No video arriving yet'));
    return why
        ? '<span title="' + why + '" style="float:right; margin-right:8px; cursor:help;">'
          + '<button class="btn btn-sm btn-outline-secondary py-0 px-2" style="font-size:0.75em;"'
          + ' disabled>&#x25B6; Watch</button></span>'
        : '<button class="btn btn-sm btn-outline-success py-0 px-2" ' + style
          + ' onclick="event.stopPropagation(); playSlave(' + rem.index + ')">'
          + '&#x25B6; Watch</button>';
}

async function watchLocal(rid) {
    try {
        await api('POST', '/api/receiver/' + rid + '/watch');
    } catch (e) {
        alert('Could not put that receiver on screen: ' + e);
    }
}

async function playSlave(index) {
    try {
        await api('POST', '/api/remote/' + index + '/select');
    } catch (e) {
        alert('Could not select that Remote Rx: ' + e);
    }
    setTimeout(loadSlaves, 1500);
}

async function updateSlave(index) {
    if (!confirm('Update this Remote Rx to the version this receiver is running? ' +
                 'It fetches, checks the new code compiles and starts, then restarts. ' +
                 'If the new version will not run it puts the old one back by itself. ' +
                 'It is off the air for a few seconds.')) {
        return;
    }
    try {
        const r = await api('POST', '/api/remote/' + index + '/update');
        alert('Update queued for ' + r.ref + '. Watch the Version row: it changes ' +
              'when the Remote Rx comes back on the new code.');
    } catch (e) {
        alert('Could not ask that Remote Rx to update: ' + e);
    }
    setTimeout(loadSlaves, 2000);
}

async function refreshLiveStreams() {
    try {
        await api('POST', '/api/streams/refresh');
    } catch(e) {}
    await loadLiveStreams();
}

// ── Load config summary ───────────────────────────────────────
async function loadConfig() {
    try {
        const cfg = await api('GET', '/api/config');
        document.getElementById('config-panel').innerHTML = `
            <div class="d-flex justify-content-between"><span>Picotuner</span><span class="status-value">${cfg.picotuner?.host}</span></div>
            <div class="d-flex justify-content-between"><span>Callsign</span><span class="status-value">${cfg.site?.callsign}</span></div>
            <div class="d-flex justify-content-between"><span>Location</span><span class="status-value">${cfg.site?.locator}</span></div>
        `;
    } catch(e) {}
}

// Mirrors calc_tuner_freq() in the backend. This check previously did
// a bare `freq - lnb_lo_khz`, which is only ever right for a low-side
// Ku LNB: it made C-band look out of range, and it rejected every
// up-converted frequency outright, since 71.5 MHz minus a 120 MHz LO
// is negative. Nothing was sent to the tuner at all, so the entered
// frequency simply appeared to be unusable.
//
// Kept deliberately identical to the Python, in the same order - the
// up-conversion test first, because a frequency below what the tuner
// can reach means something is up-converting however it compares to
// the LO.
const PICOTUNER_MIN_TUNE_KHZ_JS = 145000;

function calcTunerFreqJs(freqKhz, loKhz) {
    if (!loKhz) return freqKhz;
    if (freqKhz < PICOTUNER_MIN_TUNE_KHZ_JS) return freqKhz + loKhz;  // up-converter
    if (freqKhz >= loKhz) return freqKhz - loKhz;                     // low-side
    return loKhz - freqKhz;                                            // high-side (C-band)
}

// ── Actions ───────────────────────────────────────────────────
async function tuneTo() {
    const freq = parseInt(document.getElementById('freq-input').value);
    const sr = parseInt(document.getElementById('sr-input').value);
    const plug = document.getElementById('plug-select').value;
    const lnb_lo_khz = getLnbLoKhz();
    const tunerFreq = calcTunerFreqJs(freq, lnb_lo_khz);
    if (tunerFreq < 50000 || tunerFreq > 2500000) {
        alert(`Calculated tuner frequency ${(tunerFreq/1000).toFixed(3)} MHz is out of range.\\n` +
              `Check the LNB LO selection matches the frequency entered — nothing was sent.`);
        return;
    }
    await api('POST', '/api/tune', {freq, sr, plug, lnb_lo_khz});
}

// One HDHomeRun panel and its tuning card: prefix 'dvbt' or 'atsc'.
// The codec rows come from the player, so they are shown only for the
// box whose picture is actually on screen.
function renderHdhrPanel(hh, si, prefix, title) {
    var panel = document.getElementById(prefix + '-panel');
    var card = document.getElementById(prefix + '-tune-card');
    if (!panel) { return; }
    if (!hh) {
        panel.style.display = 'none';
        if (card) { card.style.display = 'none'; }
        return;
    }
    panel.style.display = '';
    if (card) { card.style.display = ''; }
    var dstate = 'offline';
    if (hh.online) { dstate = hh.locked ? 'locked' : 'idle'; }
    setPanelState(prefix + '-header', prefix + '-status', title, dstate);
    var dbody = document.getElementById(prefix + '-status');
    if (!dbody) { return; }
    if (!hh.online) {
        dbody.innerHTML = '<div class="text-danger small text-center mt-2">HDHomeRun offline</div>';
        return;
    }
    if (!hh.locked) {
        dbody.innerHTML = '<div class="text-muted small text-center mt-2">Searching for signal...</div>';
        return;
    }
    // t8dvbt2 gives "8 MHz" and "DVB-T2": the second character is the
    // nominal bandwidth in MHz. atsc3 and 8vsb are 6 MHz by definition.
    var lm = hh.lock_mode || '';
    // Kept so the DVB form does not have to ask which standard this is.
    if (lm && prefix === 'dvbt') { window._dvbtLockMode = lm; }
    // Service list: see patch_dvbt_service_list.py. Once per multiplex,
    // whoever tuned it, so a refresh or a tune from elsewhere still fills
    // it. The frequency box follows the multiplex actually locked, so
    // changing service retunes the right one (patch_rock_codecs_dvbt_freq.py),
    // but never while somebody is typing in it.
    if (prefix === 'dvbt') {
        window._dvbtServiceName = hh.service_name || '';
        var fkey = hh.frequency_hz || 0;
        var stale = window._dvbtProgramsFor !== fkey;
        var retry = window._dvbtProgramsEmptyAt &&
                    (Date.now() - window._dvbtProgramsEmptyAt > 10000);
        if (fkey && (stale || retry) && !window._dvbtProgramsBusy) {
            window._dvbtProgramsFor = fkey;
            if (stale) {
                var fbox = document.getElementById('dvbt-freq');
                if (fbox && document.activeElement !== fbox) {
                    fbox.value = Math.round(fkey / 1000);
                }
            }
            window._dvbtProgramsBusy = true;
            loadDvbtPrograms(8).finally(function () {
                window._dvbtProgramsBusy = false;
            });
        }
    }
    var dbw = '', dstd = '-';
    if (lm === 'atsc3') { dstd = 'ATSC 3.0'; dbw = '6'; }
    else if (lm === '8vsb') { dstd = 'ATSC 1.0'; dbw = '6'; }
    else if (lm.indexOf('dvbt2') >= 0) { dstd = 'DVB-T2'; dbw = lm.charAt(1); }
    else if (lm.indexOf('dvbt') >= 0) { dstd = 'DVB-T'; dbw = lm.charAt(1); }
    var onScreen = (hh.active === undefined) ? true : hh.active;
    var drows = [
        ['Callsign', hh.callsign || '-'],
        ['Service', hh.service_name || '-'],
        ['Frequency', hh.frequency_hz ? (hh.frequency_hz / 1e6).toFixed(3) + ' MHz' : '-'],
        ['Bandwidth', dbw ? dbw + ' MHz' : '-'],
        ['Standard', dstd],
        ['SNQ', (hh.snq !== null && hh.snq !== undefined) ? hh.snq + ' %' : '-'],
        ['SEQ', (hh.seq !== null && hh.seq !== undefined) ? hh.seq + ' %' : '-'],
        ['Level', (hh.level !== null && hh.level !== undefined) ? hh.level + ' %' : '-'],
        ['Bitrate', hh.bitrate_bps ? (hh.bitrate_bps / 1e6).toFixed(2) + ' Mb/s' : '-'],
        ['Codec', onScreen ? (si.video_codec || '-') : 'not on screen'],
        ['Audio Codec', onScreen ? (si.audio_codec || '-') : '-']
    ];
    var dhtml = '';
    for (var di = 0; di < drows.length; di++) {
        dhtml += '<div class="d-flex justify-content-between mb-1" style="flex-wrap:wrap; gap: 4px 12px;">';
        dhtml += '<span>' + drows[di][0] + '</span>';
        dhtml += '<span class="status-value">' + drows[di][1] + '</span></div>';
    }
    dbody.innerHTML = dhtml;
}

async function tuneDvbt(freqMhz, modulation, program) {
    // MHz in the form, Hz on the wire: the device's own API works in
    // Hz and nobody wants to type nine digits. Converted here, in one
    // place, rather than at each caller.
    await api('POST', '/api/tune_dvbt', {
        // kHz in the form, Hz on the wire. kHz rather than MHz so
        // both tuning cards on this page agree with each other and
        // with Lynx's own convention everywhere else.
        freq: Math.round(parseFloat(freqMhz) * 1000),
        modulation: modulation,
        program: program ? String(program) : null
    });
}

async function loadDvbtPrograms(retries) {
    // Filled from the multiplex itself rather than typed. A number box
    // let any number be entered, and the device would accept one that
    // did not exist - a lock with no picture and nothing to say why.
    var sel = document.getElementById('dvbt-program');
    if (!sel) { return; }
    var wanted = sel.value;
    try {
        var r = await api('GET', '/api/hdhomerun/programs');
        var progs = (r && r.programs) || [];
        // Nothing yet, and attempts left: the tables lag the lock, so
        // an empty answer this soon means "not ready" rather than "no
        // services". Stops as soon as there is something, so a device
        // that answers immediately waits for nothing at all.
        if (!progs.length && retries && retries > 0) {
            await new Promise(function (r2) { setTimeout(r2, 500); });
            return await loadDvbtPrograms(retries - 1);
        }
        // Rebuilt with DOM calls rather than innerHTML: service names
        // come from the broadcaster and can contain anything at all,
        // and concatenating them into markup is how a stray quote
        // takes the whole page down.
        while (sel.firstChild) { sel.removeChild(sel.firstChild); }
        window._dvbtProgramsEmptyAt = progs.length ? 0 : Date.now();
        if (!progs.length) {
            var none = document.createElement('option');
            none.value = '';
            none.textContent = 'No services';
            sel.appendChild(none);
            return;
        }
        for (var i = 0; i < progs.length; i++) {
            var o = document.createElement('option');
            o.value = progs[i].program;
            o.textContent = progs[i].name || progs[i].program;
            sel.appendChild(o);
        }
        // Keep the current selection if it survived the retune,
        // otherwise take the first service - which is the right
        // default for an amateur transmission carrying only one.
        // The service the tuner says is playing comes first: a
        // service number kept from the previous multiplex can
        // name a different service on this one.
        var playing = -1;
        for (var k = 0; k < sel.options.length; k++) {
            if (window._dvbtServiceName &&
                sel.options[k].textContent === window._dvbtServiceName) {
                playing = k;
                break;
            }
        }
        if (playing >= 0) { sel.selectedIndex = playing; }
        else { sel.value = wanted; }
        if (!sel.value) { sel.selectedIndex = 0; }
    } catch (e) {
        while (sel.firstChild) { sel.removeChild(sel.firstChild); }
        var err = document.createElement('option');
        err.value = '';
        err.textContent = 'Unavailable';
        sel.appendChild(err);
    }
}

async function loadS2Programmes() {
    // Shown only when the stream carries more than one programme with a
    // picture (Lynx-Tx's 4K carousel as programme 2). Polled gently: it is
    // a handful of property reads from mpv.
    var row = document.getElementById('s2-prog-row');
    var sel = document.getElementById('s2-programme');
    if (!row || !sel) { return; }
    try {
        var r = await fetch('/api/programmes');
        var progs = ((await r.json()) || {}).programmes || [];
        if (progs.length < 2) { row.style.setProperty('display', 'none', 'important'); return; }
        row.style.setProperty('display', 'flex', 'important');
        if (document.activeElement === sel) { return; }   // not while it is being chosen
        while (sel.firstChild) { sel.removeChild(sel.firstChild); }
        for (var i = 0; i < progs.length; i++) {
            var p = progs[i], o = document.createElement('option');
            o.value = p.program;
            o.textContent = 'Programme ' + p.program +
                (p.width ? ' \u00b7 ' + p.width + '\u00d7' + p.height : '') +
                (p.codec ? ' ' + p.codec.toUpperCase() : '') +
                (p.audio === null ? ' (no sound)' : '');
            if (p.selected) { o.selected = true; }
            sel.appendChild(o);
        }
    } catch (e) { /* mpv not up yet: try again next time */ }
}

async function switchS2Programme() {
    var sel = document.getElementById('s2-programme');
    await api('POST', '/api/programme', {program: parseInt(sel.value, 10)});
    sel.blur();
}
setInterval(loadS2Programmes, 3000);
loadS2Programmes();

// The device's modulation string for what the form says. "atsc3" stands
// alone; the DVB modes are tNdvbt2 / tNdvbt, N the bandwidth in MHz.
function dvbtModulation(bw, std) {
    return bw === 'atsc3' ? 'atsc3' : 't' + bw + std;
}
function dvbtLockedStd() {
    var lm = window._dvbtLockMode || '';
    return lm.indexOf('dvbt2') >= 0 ? 'dvbt2' : (lm.indexOf('dvbt') >= 0 ? 'dvbt' : 'dvbt2');
}

async function switchDvbtProgram() {
    // No retune: the tuner is already locked on the multiplex, so this
    // is a demultiplexer change and takes effect immediately. Sending
    // a full tune here would drop the lock and reacquire it for no
    // reason, with several seconds of black screen to show for it.
    var sel = document.getElementById('dvbt-program');
    if (!sel || !sel.value) { return; }
    var f = document.getElementById('dvbt-freq').value;
    var bw = document.getElementById('dvbt-bw').value;
    // Whatever is locked now - the tuner reports it, so there is no
    // need to guess or retry here.
    var lm = (window._dvbtLockMode || dvbtModulation(bw, 'dvbt2'));
    await tuneDvbt(f, lm, sel.value);
}

async function saveDvbtMemory() {
    var f = document.getElementById('dvbt-freq').value;
    var bw = document.getElementById('dvbt-bw').value;
    var std = dvbtLockedStd();
    var progSel = document.getElementById('dvbt-program');
    if (!f) { return; }
    var name = prompt('Name this preset:', (parseFloat(f)/1000).toFixed(3) + ' MHz');
    if (name === null) { return; }
    var result = await api('POST', '/api/presets/add', {
        type: 'dvbt',
        name: name,
        freq_hz: Math.round(parseFloat(f) * 1000),
        modulation: dvbtModulation(bw, std),
        program: (progSel && progSel.value) ? progSel.value : null
    });
    if (result && result.note === 'already saved') {
        alert('A preset with this exact name and tuning already exists.');
    } else if (result && result.note === 'name already used') {
        alert('A preset named "' + name + '" already exists with different tuning.');
    }
    await loadDvbtPresets();
}

async function saveDvbtBootDefault() {
    var f = document.getElementById('dvbt-freq').value;
    var bw = document.getElementById('dvbt-bw').value;
    var progSel = document.getElementById('dvbt-program');
    if (!f) { return; }
    if (!confirm('Use ' + (parseFloat(f)/1000).toFixed(3) + ' MHz as the fallback on '
                 + 'startup, whenever there is nothing previous to resume?')) { return; }
    var std = dvbtLockedStd();
    await api('POST', '/api/boot-default', {
        type: 'dvbt',
        freq_hz: Math.round(parseFloat(f) * 1000),
        modulation: dvbtModulation(bw, std),
        program: (progSel && progSel.value) ? progSel.value : null
    });
    await loadDvbtBootDefault();
}

async function loadDvbtBootDefault() {
    var note = document.getElementById('dvbt-boot-note');
    if (!note) { return; }
    try {
        var d = await api('GET', '/api/boot-default');
        if (d && d.type === 'dvbt' && d.freq_hz) {
            note.textContent = 'Default boot: '
                + (d.freq_hz / 1e6).toFixed(3) + ' MHz';
        } else {
            note.textContent = '';
        }
    } catch (e) { note.textContent = ''; }
}

async function loadDvbtPresets() {
    var el = document.getElementById('dvbt-preset-list');
    if (!el) { return; }
    try {
        var data = await api('GET', '/api/presets');
        var all = (data.local || []).filter(function (p) {
            return p.type === 'dvbt';
        });
        // Rebuilt with DOM calls rather than innerHTML. A preset name
        // is whatever somebody typed, and concatenating it into an
        // onclick attribute means one apostrophe takes the page down.
        while (el.firstChild) { el.removeChild(el.firstChild); }
        if (!all.length) {
            var none = document.createElement('div');
            none.className = 'text-muted small';
            none.textContent = 'No presets';
            el.appendChild(none);
            return;
        }
        all.forEach(function (p) {
            var row = document.createElement('div');
            row.className = 'd-flex align-items-center gap-1 mb-1';

            var b = document.createElement('button');
            b.className = 'btn btn-outline-secondary btn-sm flex-grow-1 text-start text-light';
            b.textContent = p.name;
            var mhz = document.createElement('small');
            mhz.className = 'text-muted float-end';
            mhz.textContent = (p.freq_hz / 1e6).toFixed(3) + ' MHz';
            b.appendChild(mhz);
            b.addEventListener('click', async function () {
                // The frequency box follows the preset, so a save or a
                // service change afterwards works on what is actually
                // tuned rather than whatever was typed last.
                var f = document.getElementById('dvbt-freq');
                if (f) { f.value = Math.round(p.freq_hz / 1000); }
                await tuneDvbt(p.freq_hz / 1000, p.modulation, p.program);
                // Same refresh the manual tune does: a preset changes
                // multiplex, so the old service list is wrong.
                await loadDvbtPrograms(8);
            });
            row.appendChild(b);

            var d = document.createElement('button');
            d.className = 'btn btn-outline-danger btn-sm';
            d.title = 'Delete';
            d.textContent = '\u00d7';
            d.addEventListener('click', function () {
                deletePreset(p.name);
                setTimeout(loadDvbtPresets, 300);
            });
            row.appendChild(d);

            el.appendChild(row);
        });
    } catch (e) { /* the card still tunes without its presets */ }
}

async function tuneAtscManual() {
    var f = document.getElementById('atsc-freq').value;
    if (!f) { return; }
    // The server sends an atsc3 tune to the ATSC box and releases the
    // DVB one, so nothing else needs choosing here.
    await tuneDvbt(f, 'atsc3', null);
}

async function saveAtscMemory() {
    var f = document.getElementById('atsc-freq').value;
    if (!f) { return; }
    var name = prompt('Name this preset:', (parseFloat(f)/1000).toFixed(3) + ' MHz ATSC 3.0');
    if (name === null) { return; }
    var result = await api('POST', '/api/presets/add', {
        type: 'dvbt', name: name,
        freq_hz: Math.round(parseFloat(f) * 1000),
        modulation: 'atsc3', program: null
    });
    if (result && result.note === 'already saved') {
        alert('A preset with this exact name and tuning already exists.');
    } else if (result && result.note === 'name already used') {
        alert('A preset named "' + name + '" already exists with different tuning.');
    }
    await loadDvbtPresets();
}

async function saveAtscBootDefault() {
    var f = document.getElementById('atsc-freq').value;
    if (!f) { return; }
    if (!confirm('Use ' + (parseFloat(f)/1000).toFixed(3) + ' MHz ATSC 3.0 as the fallback on '
                 + 'startup, whenever there is nothing previous to resume?')) { return; }
    await api('POST', '/api/boot-default', {
        type: 'dvbt', freq_hz: Math.round(parseFloat(f) * 1000),
        modulation: 'atsc3', program: null
    });
    await loadDvbtBootDefault();
}

async function tuneDvbtManual() {
    var f = document.getElementById('dvbt-freq').value;
    var bw = document.getElementById('dvbt-bw').value;
    var prog = document.getElementById('dvbt-program').value;
    if (!f) { return; }
    // DVB-T2 first, DVB-T if that does not lock. The device's own
    // "auto" modulation exists but was confirmed unreliable - it
    // repeatedly failed to lock a mux that locked within seconds when
    // the modulation was named - so two explicit attempts it is. The
    // second only runs when the first genuinely fails, which costs
    // the lock timeout once and nothing thereafter.
    try {
        await tuneDvbt(f, 't' + bw + 'dvbt2', prog);
    } catch (e) {
        await tuneDvbt(f, 't' + bw + 'dvbt', prog);
    }
    // After the tune, not before: the list comes from the multiplex,
    // and until the tuner has locked there is no multiplex to ask.
    //
    // Retried rather than delayed. The tune returns once the device
    // reports lock, but streaminfo needs the service tables, which
    // lag it by an amount nobody can predict - a fixed wait was
    // either too short sometimes or too long always, and the one it
    // replaces managed both.
    await loadDvbtPrograms(8);
    await loadDvbtPresets();
    await loadDvbtBootDefault();
}

async function tunePreset(name) {
    await api('POST', '/api/preset', {name});
}

async function playStream(url, name) {
    await api('POST', '/api/stream', {url, name: name || ''});
}

async function playCustom() {
    const url = document.getElementById('custom-url').value.trim();
    if (url) await playStream(url);
}

async function stopApp() {
    if (!confirm('Stop Lynx? This closes the app and returns the Pi to its desktop - ' +
                 'the receiver will be off the air until Lynx is started again.')) {
        return;
    }
    try {
        const result = await api('POST', '/api/app_stop');
        if (result && result.detail) {
            alert('Could not stop: ' + result.detail);
            return;
        }
    } catch (e) {
        // The server is expected to go down as part of this - not itself
        // a sign anything went wrong.
    }
}

        // ── Short messages at the foot of the page ────────────
// The network output card called showToast() from the start, but it
// was never defined, so its messages were lost to the console. Now
// shared by that card and the Screen output card.
// -- Lynx Bar button --------------------------------------
// The press goes to the receiver, which leaves it for the overlay to
// collect on its next status poll - so there is a fraction of a
// second between the click and the bar moving. The button is held
// disabled across that gap: without it, an impatient second click
// sends a second toggle and puts the bar straight back down.
const overlayBusy = {};
async function overlayToggle(btnId, url, label) {
    if (overlayBusy[btnId]) return;
    overlayBusy[btnId] = true;
    const btn = document.getElementById(btnId);
    if (btn) btn.classList.add('disabled');
    const free = () => {
        overlayBusy[btnId] = false;
        if (btn) btn.classList.remove('disabled');
    };
    try {
        const r = await fetch(url, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action: 'toggle'})
        });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        showToast(label + ' toggled on the screen');
        // Long enough for the slide or fade to finish, so the button is
        // not offering to reverse something still in motion.
        setTimeout(free, 700);
    } catch (e) {
        showToast('Could not reach the receiver: ' + e.message, true);
        free();     // nothing is moving, so no reason to make them wait
    }
}
// The two timeouts, read back from the receiver on every poll so a
// change made from another browser shows here too - but never while
// somebody has one of them open, which would snatch it from under them.
function syncHolds(s) {
    const L_ = s.lynx || {};
    for (const [id, v] of [['lb-hold', L_.lynx_bar_secs ?? 15],
                           ['osd-hold', L_.osd_secs ?? 0]]) {
        const el = document.getElementById(id);
        if (el && document.activeElement !== el && el.value !== String(v)) {
            el.value = String(v);
        }
    }
}

async function saveHolds() {
    try {
        const body = {
            lynx_bar: { hold_secs: parseInt(document.getElementById('lb-hold').value, 10) },
            osd: { hold_secs: parseInt(document.getElementById('osd-hold').value, 10) },
        };
        const r = await fetch('/api/config', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)
        });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        // No restart: the overlay reads both on its next status poll.
        showToast('Saved - takes effect straight away');
    } catch (e) {
        showToast('Could not save: ' + e.message, true);
    }
}

function onLynxBarClick() { return overlayToggle('lynxbar-btn', '/api/lynx-bar', 'Lynx Bar'); }
function onOsdClick() { return overlayToggle('osd-btn', '/api/osd', 'On-screen display'); }

function showToast(text, isError) {
    let box = document.getElementById('lynx-toast');
    if (!box) {
        box = document.createElement('div');
        box.id = 'lynx-toast';
        box.style.cssText = 'position:fixed;left:50%;bottom:24px;transform:translateX(-50%);' +
            'z-index:2000;padding:10px 18px;border-radius:8px;font-size:0.95em;' +
            'box-shadow:0 4px 16px rgba(0,0,0,.5);transition:opacity .3s;max-width:90vw';
        document.body.appendChild(box);
    }
    box.textContent = text;
    box.style.background = isError ? '#8b2d2d' : '#2d5f3a';
    box.style.color = '#fff';
    box.style.opacity = '1';
    clearTimeout(box._hide);
    box._hide = setTimeout(() => { box.style.opacity = '0'; }, isError ? 6000 : 3000);
}

        // ── Screen output: HDMI or SRT ────────────────────────
let screenOutputLoaded = false;
function showScreenOutput(st) {
    if (!st) return;
    document.querySelectorAll('#scrout-mode button').forEach(b => {
        const on = b.dataset.mode === st.mode;
        b.classList.toggle('btn-light', on);
        b.classList.toggle('btn-outline-light', !on);
    });
    const set = st.settings || {};
    if (!screenOutputLoaded) {
        document.getElementById('scrout-host').value = set.host || '';
        document.getElementById('scrout-port').value = set.port || 9000;
        // A Pi has no hardware encoder: H.264, sources up to 1080p.
        document.getElementById('scrout-note').style.display =
            st.hardware_encoder ? 'none' : 'block';
        const fmts = st.formats || [];
        document.querySelectorAll('#scrout-format option').forEach(o => {
            o.hidden = fmts.length && !fmts.includes(o.value);
        });
        document.querySelectorAll('#scrout-codec option').forEach(o => {
            o.hidden = !st.hardware_encoder && o.value === 'hevc';
        });
        document.getElementById('scrout-format').value = set.format || '1080p50';
        document.getElementById('scrout-codec').value = set.codec || 'hevc';
        document.getElementById('scrout-delay').value = set.audio_delay_ms ?? 0;
        document.getElementById('scrout-bitrate').value =
            (st.bitrate_set ? set.bitrate_kbps : '');
        document.getElementById('scrout-bitrate').placeholder =
            'automatic (' + set.bitrate_kbps + ')';
        document.getElementById('scrout-latency').value = set.latency_ms || 500;
        document.getElementById('scrout-srtmode').value = set.srt_mode || 'listener';
        document.getElementById('scrout-streamid').value = set.streamid || '';
        document.getElementById('scrout-pass').value = set.passphrase || '';
        screenOutputLoaded = true;
    }
    const el = document.getElementById('scrout-status');
    let txt, colour = '';
    if (st.missing && st.missing.length && st.mode !== 'hdmi') {
        txt = 'Missing on this receiver: ' + st.missing.join(', ') + '. Run the installer again.';
        colour = '#e8a33d';
    } else if (st.mode === 'hdmi') {
        txt = 'Picture on HDMI only.';
    } else if (st.connected) {
        txt = (set.srt_mode === 'caller' ? 'Sending to ' + (set.host || '?') :
               'A caller is connected') + ': ' + st.connected_for_s + ' s.';
        colour = '#5cb85c';
    } else if (!st.error && set.srt_mode !== 'caller' && st.sending) {
        // Listener, waiting: say exactly how to connect, with this
        // receiver's own address (Thomas DL5BCA worked it out himself).
        const url = 'srt://' + window.location.hostname + ':' + (set.port || 9000);
        txt = 'Waiting for a caller: in VLC open ' + url +
              ' (OBS Media Source: ' + url + '?mode=caller).';
    } else {
        txt = st.error ? st.error : 'Connecting...';
        colour = st.error ? '#e8a33d' : '';
    }
    el.textContent = txt;
    el.style.color = colour;
}

// api() returns the JSON whatever the status: a refusal comes back
// as {detail: "..."}, which is shown rather than taken as a status.
async function screenOutputCall(method, body) {
    const r = await api(method, '/api/screen_output', body);
    if (r && r.detail) throw new Error(r.detail);
    return r;
}

async function loadScreenOutput() {
    try { showScreenOutput(await screenOutputCall('GET')); } catch (e) {}
}

async function setScreenOutputMode(mode) {
    if (mode === 'srt' && !document.getElementById('scrout-host').value.trim() &&
        document.getElementById('scrout-srtmode').value === 'caller') {
        showToast('Enter the address to send to first', true);
        return;
    }
    if (mode === 'srt' && !confirm('SRT mode switches this receiver\\'s HDMI screen off ' +
                                   'and draws on a virtual screen instead. Carry on?')) {
        return;
    }
    try {
        showScreenOutput(await screenOutputCall('POST', {mode: mode}));
        showToast(mode === 'hdmi' ? 'Picture on HDMI' : 'Picture going out over SRT');
    } catch (e) {
        showToast('Could not change screen output: ' + e.message, true);
    }
}

async function saveScreenOutput(withPass) {
    const body = {
        host: document.getElementById('scrout-host').value.trim(),
        port: parseInt(document.getElementById('scrout-port').value, 10) || 9000,
        format: document.getElementById('scrout-format').value,
        codec: document.getElementById('scrout-codec').value,
        audio_delay_ms: parseInt(document.getElementById('scrout-delay').value, 10) || 0,
        bitrate_kbps: parseInt(document.getElementById('scrout-bitrate').value, 10) || 0,
        latency_ms: parseInt(document.getElementById('scrout-latency').value, 10) || 500,
        srt_mode: document.getElementById('scrout-srtmode').value,
        streamid: document.getElementById('scrout-streamid').value.trim(),
    };
    if (withPass) {
        body.passphrase = document.getElementById('scrout-pass').value;
    }
    try {
        showScreenOutput(await screenOutputCall('POST', body));
        if (withPass) {
            showToast(body.passphrase ? 'Passphrase saved' : 'Passphrase cleared');
        }
    } catch (e) {
        showToast('Could not save: ' + e, true);
    }
}

loadScreenOutput();
setInterval(loadScreenOutput, 3000);

async function shutdownPi() {
    if (!confirm('Shut down the Pi completely? Unlike Reboot, it will NOT come back up on ' +
                 'its own - you will need to physically power it back on (or use a remote ' +
                 'power switch) to bring the receiver back.')) {
        return;
    }
    try {
        const result = await api('POST', '/api/shutdown');
        if (result && result.detail) {
            alert('Could not shut down: ' + result.detail);
            return;
        }
    } catch (e) {
        // The server is expected to go down as part of this - not itself
        // a sign anything went wrong.
    }
    alert('Shutting down - the Pi will power off shortly.');
}

async function restartLynx() {
    if (!confirm('Reboot the whole Pi? This will take the receiver and this page ' +
                 'offline for roughly 30-60 seconds while it comes back up.')) {
        return;
    }
    try {
        const result = await api('POST', '/api/restart');
        if (result && result.detail) {
            // A genuine, informative error response (e.g. passwordless
            // sudo isn't configured) - the Pi was NOT rebooted. The
            // shared api() helper doesn't check the HTTP status, so
            // this has to be checked explicitly here rather than
            // relying on the catch block below to ever see it.
            alert('Could not reboot: ' + result.detail);
            return;
        }
    } catch (e) {
        // The server may already be going down by the time this
        // resolves - not itself a sign anything went wrong.
    }
    alert('Rebooting the Pi - give it about a minute, then refresh this page.');
}

// ── Volume ────────────────────────────────────────────────────
// dB is the actual, functional unit throughout the UI now (0.5dB
// steps) - the backend's own /api/volume is completely unchanged and
// still speaks 0-100 percent, so every value crosses this conversion
// at the boundary rather than the underlying representation changing
// everywhere. -60dB is the slider's floor: mpv's own volume scale is
// cubic (percent = 100 * 10^(dB/60)), so percent asymptotically
// approaches but never reaches exactly 0 as dB decreases - a
// continuous slider needs a genuine, finite minimum rather than -∞,
// and -60dB (10% - already very quiet) is a practical, sensible one.
// The "(x/11)" alongside it is the Spinal Tap joke Justin actually
// asked for - a cosmetic-only value derived FROM the dB figure, not
// the other way around as an earlier version of this had it.
let volumeDebounce = null;
const VOLUME_MIN_DB = -60;

function dbToPercent(db) {
    return Math.round(100 * Math.pow(10, db / 60));
}
function percentToDb(percent) {
    if (percent <= 0) return VOLUME_MIN_DB;
    const db = 60 * Math.log10(percent / 100);
    return Math.max(VOLUME_MIN_DB, db);
}
function dbToEleven(db) {
    const raw = 11 * (db - VOLUME_MIN_DB) / (0 - VOLUME_MIN_DB);
    return Math.max(0, Math.min(11, raw)).toFixed(1);
}
function volumeReadoutText(db) {
    const dbNum = parseFloat(db);
    const sign = dbNum >= 0 ? '+' : '';
    return sign + dbNum.toFixed(1) + ' dB (' + dbToEleven(dbNum) + '/11)';
}

function onVolumeInput(dbValue) {
    // Update the live readout immediately as the slider moves, but
    // debounce the actual API call so dragging doesn't flood requests
    document.getElementById('volume-value').textContent = volumeReadoutText(dbValue);
    clearTimeout(volumeDebounce);
    volumeDebounce = setTimeout(() => setVolume(dbValue), 150);
}

async function setVolume(dbValue) {
    await api('POST', '/api/volume', {level: dbToPercent(parseFloat(dbValue))});
}

function onDefaultVolumeInput() {
    // Keeps the (x/11) readout next to the Default on boot field live
    // as the dB value is typed/adjusted, matching the main slider's
    // own readout - separate from saveDefaultVolume() below, which
    // only actually persists the value once "Save" is clicked.
    const db = parseFloat(document.getElementById('default-volume-input').value) || 0;
    document.getElementById('default-volume-eleven').textContent = '(' + dbToEleven(db) + '/11)';
}

async function saveDefaultVolume() {
    const db = parseFloat(document.getElementById('default-volume-input').value) || 0;
    await api('POST', '/api/volume/default', {level: dbToPercent(db)});
}

async function loadVolume() {
    try {
        const data = await api('GET', '/api/volume');
        if (data.level != null) {
            const db = percentToDb(data.level);
            document.getElementById('volume-slider').value = db;
            document.getElementById('volume-value').textContent = volumeReadoutText(db);
        }
    } catch(e) {}
    try {
        const cfg = await api('GET', '/api/config');
        const defaultVolPercent = cfg.audio?.default_volume ?? 100;
        const defaultDb = percentToDb(defaultVolPercent);
        document.getElementById('default-volume-input').value = defaultDb;
        document.getElementById('default-volume-eleven').textContent = '(' + dbToEleven(defaultDb) + '/11)';
    } catch(e) {}
}

function renderUpdateStatus(status) {
    const badge = document.getElementById('version-badge');
    const applyBtn = document.getElementById('update-apply-btn');
    const version = status.current_version || '?';
    // Shown on ALL four branches below via versionText, rather than
    // repeating it in each one separately - which channel is active
    // matters regardless of whether an update check has ever run or
    // what it found.
    const versionText = 'v' + version.replace(/^v/, '') + (status.channel === 'beta' ? ' [BETA]' : '');

    if (status.check_error) {
        badge.textContent = versionText;
        badge.title = 'Update check failed: ' + status.check_error;
        badge.style.background = '#3a4a63';
        applyBtn.style.display = 'none';
    } else if (status.update_available) {
        badge.textContent = versionText + ' — ' +
            status.commits_behind + ' update' + (status.commits_behind === 1 ? '' : 's') + ' available';
        badge.title = (status.new_commits || []).join('\\n') || 'Update available';
        badge.style.background = '#e8a33d';
        applyBtn.style.display = 'inline-block';
    } else if (status.checked_at) {
        badge.textContent = versionText + ' — up to date';
        badge.title = 'Last checked: ' + status.checked_at;
        badge.style.background = '#1a9850';
        applyBtn.style.display = 'none';
    } else {
        // Never actually checked yet - checking is entirely manual,
        // so this is the normal, expected state until "Check Updates"
        // is clicked, not an error or something stale.
        badge.textContent = versionText;
        badge.title = 'Not yet checked - click "Check Updates"';
        badge.style.background = '#3a4a63';
        applyBtn.style.display = 'none';
    }
}

async function loadUpdateStatus() {
    try {
        const status = await api('GET', '/api/update/status');
        renderUpdateStatus(status);
    } catch (e) {}
}

async function checkForUpdates() {
    const btn = document.getElementById('update-check-btn');
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = '…';
    try {
        const status = await api('POST', '/api/update/check');
        renderUpdateStatus(status);
    } catch (e) {
        document.getElementById('version-badge').title = 'Check failed: ' + e.message;
    } finally {
        btn.disabled = false;
        btn.textContent = original;
    }
}

async function applyUpdate() {
    const commits = (document.getElementById('version-badge').title || '').trim();
    const preview = commits ? ('\\n\\nChanges:\\n' + commits) : '';
    if (!confirm('Pull the latest code and reboot the Pi now? This reboots the whole ' +
                 'system (not just Lynx), so it takes longer than a simple restart - ' +
                 'roughly 30-60 seconds.' + preview)) {
        return;
    }
    const btn = document.getElementById('update-apply-btn');
    btn.disabled = true;
    btn.textContent = 'Updating…';

    let result;
    try {
        result = await api('POST', '/api/update/apply');
    } catch (e) {
        result = { detail: e.message };
    }
    // api() returns the parsed body regardless of HTTP status - a
    // failure comes back as {detail: "..."} (FastAPI's own error
    // shape), not a thrown exception, so check for that explicitly
    // rather than relying on a catch block that wouldn't actually fire.
    // Shows the backend's own message directly rather than prefixing
    // "nothing was changed" - that's only true for a failed pull, not
    // for the separate case where the pull succeeded but the automatic
    // reboot itself couldn't run (passwordless sudo not configured) -
    // the backend's own wording already covers both cases correctly.
    if (!result || result.detail) {
        alert(result?.detail || 'Update failed: unknown error');
        btn.disabled = false;
        btn.textContent = '⬆️ Update';
        return;
    }

    btn.textContent = 'Rebooting…';
    // Poll for the server coming back rather than a fixed delay - the
    // retry loop below handles however long the actual reboot takes
    // regardless, but starting the first attempt after a reasonable
    // pause avoids wasting several retries on a Pi that's still mid-
    // shutdown.
    setTimeout(() => {
        const tryReload = async () => {
            try {
                const r = await fetch('/api/status');
                if (!r.ok) throw new Error('not ready');
                location.reload();
            } catch (e) {
                setTimeout(tryReload, 2000);
            }
        };
        tryReload();
    }, 10000);
}

// ── Init ──────────────────────────────────────────────────────
loadConfig();
loadPresets();
loadDvbtPresets();
loadDvbtBootDefault();
loadLiveStreams();
loadSlaves();
// Its own interval rather than a call inside updateStatus(): the
// comment on QuickLynx below applies for the same reason, and a
// fault in this list must not be able to stop the status poll.
setInterval(loadSlaves, 5000);
loadVolume();
loadBootDefault();
loadUpdateStatus();
updateStatus();
setInterval(updateStatus, 3000);
setInterval(loadLiveStreams, 3600000);

// ── QuickLynx button ─────────────────────────────────────────
// Its own poll, deliberately not hooked into updateStatus(). Editing
// the middle of that function is what broke this page once already;
// keeping it separate means a fault here cannot stop the rest of the
// page updating.
// Bootstrap's .disabled class sets pointer-events:none, which stops the
// browser registering a hover at all - so the title never appeared,
// which defeated the point of greying the button rather than hiding it.
// Pointer events are re-enabled inline; this handler then swallows the
// click so a disabled button still does not navigate.
document.addEventListener('DOMContentLoaded', () => {
    const b = document.getElementById('quicklynx-btn');
    if (b) b.addEventListener('click', (ev) => {
        if (b.classList.contains('disabled')) {
            ev.preventDefault();
            ev.stopPropagation();
        }
    });
});

async function refreshQuickLynxButton() {
    const btn = document.getElementById('quicklynx-btn');
    if (!btn) return;
    try {
        const r = await fetch('/api/status');
        const s = await r.json();
        if (s.lynx && s.lynx.quicklynx_enabled) {
            btn.classList.remove('disabled');
            btn.removeAttribute('aria-disabled');
            btn.title = 'Open QuickLynx - the QO-100 wideband spectrum, '
                      + 'click a signal to tune this receiver to it.';
            btn.style.cursor = 'pointer';
        } else {
            btn.classList.add('disabled');
            btn.setAttribute('aria-disabled', 'true');
            btn.title = 'QuickLynx is switched off. It shows the QO-100 '
                      + 'wideband spectrum and lets you click a signal to '
                      + 'tune this receiver to it. Turn it on in Config to use it.';
            btn.style.cursor = 'help';
        }
    } catch (e) {
        // Silent: the status poll elsewhere already reports connection
        // trouble, and a second complaint about the same thing helps
        // nobody.
    }
}
refreshQuickLynxButton();
setInterval(refreshQuickLynxButton, 5000);

</script>
</body>
</html>"""

# ── Run ───────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    # Version detection is lazy (see ensure_current_version) and
    # update checking is entirely manual (POST /api/update/check) -
    # deliberately nothing here at startup: not all Lynx receivers
    # are reliably online, sometimes running RF-only with no internet
    # at all, and this must never touch the network unless a user
    # explicitly asks it to.
    # GNSS (portable locator) - started unconditionally, like the
    # Picotuner monitor threads just below. There is no mode that
    # stops the reader itself anymore (see _apply_gnss_mode's own
    # docstring) - a site with no HAT fails quietly regardless, and a
    # site with one fitted should keep the option of GPS time sync
    # even while Manual mode keeps GPS out of the locator.
    gnss_reader.start()
    _apply_gnss_mode()
    # Start Picotuner monitor background threads
    monitor = threading.Thread(target=picotuner_monitor, daemon=True)
    monitor.start()
    quality = threading.Thread(target=picotuner_quality_monitor, daemon=True)
    quality.start()
    quality_b = threading.Thread(target=picotuner_table_monitor_b, daemon=True)
    quality_b.start()
    freshness = threading.Thread(target=rf_mpv_lifecycle_monitor, daemon=True)
    freshness.start()
    screen_output.start()
    threading.Thread(target=programme_keeper, daemon=True).start()
    diversity_stuck = threading.Thread(target=diversity_stuck_lock_monitor, daemon=True)
    diversity_stuck.start()
    mer_pub = threading.Thread(target=mer_publisher, daemon=True)
    mer_pub.start()
    decoder_health = threading.Thread(target=mpv_decoder_health_monitor, daemon=True)
    decoder_health.start()
    video_badges = threading.Thread(target=video_badge_monitor, daemon=True)
    video_badges.start()
    screen_return = threading.Thread(target=screen_return_monitor, daemon=True)
    screen_return.start()
    threading.Thread(target=refresh_rate_at_start, daemon=True).start()
    connectivity = threading.Thread(target=picotuner_connectivity_monitor, daemon=True)
    connectivity.start()
    modcod_monitor = threading.Thread(target=picotuner_modcod_monitor, daemon=True)
    modcod_monitor.start()
    # Before any consumer thread exists. The notifications manager can
    # submit a contact within seconds of startup, and _resume_on_startup()
    # does not run for another seven - see init_converter_state().
    init_converter_state()
    drift_monitor = threading.Thread(target=mpv_drift_monitor, daemon=True)
    drift_monitor.start()
    rss_monitor = threading.Thread(target=memory_rss_monitor, daemon=True)
    rss_monitor.start()
    dial_discovery = threading.Thread(target=dial_discovery_responder, daemon=True)
    dial_discovery.start()
    # One thread per ENABLED Slave. A receiver with none binds no extra
    # port and runs no extra thread - absent configuration means absent
    # behaviour, not a default that has to be turned off. A configured
    # but disabled Slave still has a state record, so it appears in the
    # UI as switched off rather than vanishing.
    init_remote_states()
    remote_start_enabled()
    # One sweep rather than a background discovery thread: an HDHomeRun
    # is installed once, not plugged in and out, and a receiver with
    # none should run no thread and send no broadcast - absent hardware
    # means absent behaviour, the same principle the Slave threads
    # follow for absent configuration. A device added later is picked
    # up on the next restart.
    if hdhr_discover_once():
        hdhr_monitor = threading.Thread(target=hdhomerun_monitor,
                                        daemon=True)
        hdhr_monitor.start()
    # Started whenever any Slave is configured. A failed bind is not
    # fatal — status, panels and every local source carry on exactly
    # as before; only Slave video would be unavailable, and the reason
    # is on the console and in /api/status rather than silent.
    remote_start_video()
    # Always started: BATC reachability is not conditional on anything
    # being configured, and it is what tells "nothing playing" apart
    # from "no internet" on the Stream panel.
    batc_monitor = threading.Thread(target=batc_health_monitor, daemon=True)
    batc_monitor.start()
    # Tri-watch (up to 3 sources, Stage 1) - probes for any enabled
    # stream sources are started here, once, rather than lazily on
    # first use, so their connect/handshake/reconnect cycle is already
    # warmed up and settled by the time anyone actually looks at their
    # status, matching how the Picotuner's own monitoring threads work.
    # RF sources need no separate startup step at all - their status is
    # already tracked by the existing picotuner_state/picotuner_state_b
    # globals, and this stage deliberately doesn't auto-tune them (see
    # the tri_watch_enabled global's own docstring for why).
    # NOT yet validated against the real BATC RTMP server for more than
    # one simultaneous stream source - the single-stream case has been
    # confirmed working directly against real hardware; a second,
    # concurrent stream probe alongside it is untested.
    _tw_cfg = config.get('tri_watch', {})
    if _tw_cfg.get('enabled', False):
        tri_watch_enabled = True
        tri_watch_sources_cfg = _tw_cfg.get('sources', [])
        for _tw_idx, _tw_src in enumerate(_tw_cfg.get('sources', [])):
            if not _tw_src.get('enabled', False):
                continue
            _tw_type = _tw_src.get('type')
            if _tw_type == 'rf':
                if _tw_src.get('rcv') not in (1, 2):
                    print(f"[tri_watch] source {_tw_idx}: type rf needs rcv 1 or 2 - skipping")
                    continue
                print(f"[tri_watch] source {_tw_idx}: RF Rx{_tw_src.get('rcv')} - status tracked, not auto-tuned (Stage 2)")
            elif _tw_type == 'stream':
                if _tw_src.get('domain') and _tw_src.get('app') and _tw_src.get('streamname'):
                    _probe = lynx_rtmp_probe.RTMPStreamProbe(
                        domain=_tw_src['domain'],
                        app=_tw_src['app'],
                        stream_name=_tw_src['streamname'],
                        rtmp_port=_tw_src.get('port', 1935),
                    )
                    _probe.start()
                    tri_watch_probes[_tw_idx] = _probe
                    print(f"[tri_watch] source {_tw_idx}: stream probe started for {_tw_src['domain']}/{_tw_src['app']}/{_tw_src['streamname']}")
                else:
                    print(f"[tri_watch] source {_tw_idx}: type stream missing domain/app/streamname - skipping")
            elif _tw_type == 'remote':
                if nona_hub is None:
                    _hub = lynx_hub_list.parse_hub(_tw_cfg.get('hub') or lynx_hub_list.DEFAULT_HUB)
                    if _hub is None:
                        print(f"[tri_watch] source {_tw_idx}: the hub's address makes no sense - skipping")
                        continue
                    nona_hub = lynx_hub_list.HubWatch(_hub)
                    nona_hub.start()
                print(f"[tri_watch] source {_tw_idx}: remote receiver {_tw_src.get('name')} on the hub")
            else:
                print(f"[tri_watch] source {_tw_idx}: unknown type {_tw_type!r} - skipping")
    # Started unconditionally, matching every other monitor thread here -
    # the loop itself checks tri_watch_enabled before doing anything.
    tri_watch_arbitrator_thread = threading.Thread(target=tri_watch_arbitrator_loop, daemon=True)
    tri_watch_arbitrator_thread.start()
    # End-of-contact station map - started unconditionally for the same
    # reason as the arbitrator above; the loop checks whether the
    # feature is enabled before doing anything, and works out for itself
    # whether plain RF, diversity or tri_watch rules apply.
    pathfinder_thread = threading.Thread(target=pathfinder_watcher, daemon=True)
    pathfinder_thread.start()
    # Auto-Squeak - see _start_squeak for why this is safe to call
    # unconditionally even when the feature is off.
    _start_squeak()
    # Picotuner tuning watchdog - catches the tuner losing its tuning
    # for ANY reason (its own reboot, a lost command, static), which
    # otherwise leaves a repeater deaf and reporting itself healthy.
    picotuner_watchdog_thread = threading.Thread(
        target=picotuner_tuning_watchdog, daemon=True)
    picotuner_watchdog_thread.start()
    threading.Thread(target=lynx_presence_responder, daemon=True).start()
    # Repeater-activity notifications (QRZ/Slack/Companion/GPIO Tx) - its
    # own, independent monitor, deliberately not gated on current_mode the
    # way rf_mpv_lifecycle_monitor() is (see lynx_notifications.py's own
    # docstring for why). `lambda: config` is passed rather than the
    # config object itself, since config gets REASSIGNED (not just
    # mutated) on every save - a captured reference would silently go
    # stale after the first config change.
    notification_manager = lynx_notifications.NotificationManager(
        picotuner_state, picotuner_state_b, lambda: config,
        record_event=record_diagnostic_event,
        get_on_air_from_if=on_air_from_if,
        get_tri_watch_displayed_rcv=lambda: tri_watch_target_rcv,
        get_tri_watch_enabled=lambda: tri_watch_enabled,
        get_stream_active=_stream_is_being_shown,
        # Runtime diversity state, not the saved config. Turning
        # diversity on by tuning sets a module global and does NOT write
        # the config file, so the manager was reading a flag that stayed
        # False - and tuner B's lock was therefore ignored for QRZ,
        # Slack, Companion and GPIO Tx. Pathfinder, mpv and the OSD all
        # read the tuner state directly, so they worked perfectly and
        # hid the problem: a receiver could sit showing a picture from
        # Rx2 while logging nothing at all.
        get_diversity_enabled=lambda: diversity_enabled,
        # The Remote Rx on screen, USB Minitiouner included, so it
        # switches Companion, keys GPIO Tx and logs QRZ/Slack like a
        # local tuner (2 Dec 2026).
        get_displayed_remote=_displayed_remote_state)
    notification_manager.start()
    print("Picotuner monitor started.")

    # Pre-populate BATC stream cache on startup
    print("Fetching BATC live streams...")
    try:
        _batc_cache = fetch_batc_streams_from_api()
        _batc_cache_time = time.time()
        print(f"  {len(_batc_cache)} active streams cached.")
    except Exception as e:
        print(f"  BATC API unavailable at startup: {e}")

    # Apply the configured default boot volume to mpv once it's
    # actually running. mpv is launched by lynx_start.sh, separately
    # from this app, and only starts once a genuine RF lock (or a
    # stream) is confirmed - which could take anywhere from a few
    # seconds to much longer, entirely dependent on when a signal
    # actually shows up. Confirmed live as a genuine bug: the previous
    # version made a single, blind attempt after a fixed 6s sleep
    # using mpv_cmd() (fire-and-forget - it swallows connection
    # errors, giving no way to know if the command actually landed).
    # If mpv wasn't up yet at that exact moment, the default was
    # silently never applied for the rest of that boot session - mpv
    # would go on to start later at its own native 100% default
    # instead, with nothing left to correct it. Now polls with
    # mpv_query() (which returns a real, checkable response) until it
    # genuinely succeeds, rather than hoping a single blind attempt
    # landed at the right moment.
    def _apply_default_volume():
        global current_volume
        default_vol = config.get('audio', {}).get('default_volume', 100)
        while True:
            result = mpv_query({"command": ["set_property", "volume", default_vol]})
            if result and result.get("error") == "success":
                current_volume = default_vol
                print(f"Applied default volume: {default_vol}%")
                return
            time.sleep(2.0)
    threading.Thread(target=_apply_default_volume, daemon=True).start()

    # Re-apply the saved LNB PSU voltage for both plugs every startup -
    # the Picotuner's own remote settings aren't guaranteed to survive
    # its own power cycle, and this needs to be sent regardless of
    # what's being tuned (or whether anything is), unlike a tune
    # command - see set_lnb_psu()'s own docstring for the full
    # rationale. Fire-and-forget, same as every other picotuner_cmd()
    # call - if the Picotuner isn't reachable yet at this exact
    # moment, there's nothing more useful to do than what already
    # happens (a clear, logged failure) rather than blocking startup
    # on it.
    # Sent for both plugs unconditionally, INCLUDING "off". A Picotuner
    # powers up with its supply on - 18V observed on plug A on real
    # hardware, every time - so skipping a plug configured off would
    # leave voltage sitting on it after any power cycle the Pi didn't
    # share. Commanded from the config rather than current_lnb_psu_a/b,
    # which by this point may already have been overwritten by the
    # Picotuner's own broadcast telling us what IT came up with.
    _startup_lnb = config.get('lnb_psu', {}) or {}
    _v_a = str(_startup_lnb.get('plug_a', 'off')).lower()
    _t_a = bool(_startup_lnb.get('plug_a_tone', False))
    _v_b = str(_startup_lnb.get('plug_b', 'off')).lower()
    _t_b = bool(_startup_lnb.get('plug_b_tone', False))
    picotuner_cmd(f"[to@wh] vgx={_v_a if _v_a == 'off' else _v_a + ('t' if _t_a else '')}")
    # Plug B skipped entirely when the Picotuner reports no generator
    # fitted - the usual case, since only one is populated as standard.
    if current_lnb_psu_b != 'absent':
        picotuner_rcv2_cmd(f"[to@wh] vgy={_v_b if _v_b == 'off' else _v_b + ('t' if _t_b else '')}",
                           config['picotuner'])

    # A short pause for the LNB PSU voltage to physically stabilise
    # before the very first tune attempt below - confirmed directly on
    # real hardware (main): a cold PoE power cycle with Plug A's PSU
    # freshly turned on saw Rx A take roughly 4 minutes to lock on an
    # otherwise genuinely good signal; follow-up testing found 2s
    # wasn't quite enough margin, 5s resolved it reliably. Only pauses
    # if a voltage was actually turned ON above - keyed off the CONFIG,
    # not current_lnb_psu_a/b, which may already have been overwritten
    # by the Picotuner reporting whatever it powered up with, and would
    # then skip this pause in precisely the case it exists for.
    if _v_a != "off" or _v_b != "off":
        LNB_PSU_STARTUP_SETTLE_SECS = 5.0
        time.sleep(LNB_PSU_STARTUP_SETTLE_SECS)

    # Resume whatever Lynx was last doing before this restart — crash,
    # watchdog recovery, scheduled 12-hour reboot, or a genuine power
    # cycle. Falls back to the explicitly-configured default boot
    # preset only when there's no valid saved state to resume (e.g. a
    # genuinely first boot, or a corrupted/missing state file) — this
    # is deliberately a separate, explicit setting rather than always
    # falling back to some arbitrary hardcoded frequency, so unattended
    # repeater-site equipment always comes up somewhere sensible.
    def _resume_tune(freq, sr, plug, lnb_lo_khz):
        """tune(), with a follow-up identical re-tune for diversity mode
        specifically. Confirmed live: if a signal is already present
        before a diversity tune command arrives at startup (e.g. the
        operator's Tx was switched on before Lynx had finished
        rebooting), one receiver's own in-progress lock acquisition can
        be left in a stuck state - correctly tuned, decent MER, but
        never locking - that a manual re-tune to the exact same
        frequency reliably clears. This automates that same, already-
        proven recovery step once at startup, rather than requiring a
        manual re-tune every time this happens.

        Deliberately scoped to the startup-resume path only, not every
        diversity tune - there's no evidence this risk applies outside
        the specific "signal already present when Lynx boots" scenario,
        and doubling every manual preset switch's tune time in the
        normal, already-running case would be a real, felt cost for no
        proven benefit.

        tune()'s own lock serialises the two calls naturally - the
        second blocks until the first's async mpv-restart thread has
        genuinely finished and released the lock, not just been
        accepted, so no explicit delay needs guessing at here."""
        tune(TuneRequest(freq=freq, sr=sr, plug=plug, lnb_lo_khz=lnb_lo_khz))
        if plug.lower() == "diversity":
            print("Diversity mode - sending a second, identical tune command as a "
                  "precaution against a stuck-acquisition state on one receiver")
            tune(TuneRequest(freq=freq, sr=sr, plug=plug, lnb_lo_khz=lnb_lo_khz))

    def _resume_on_startup():
        time.sleep(7)  # let mpv/overlay settle first

        # tri_watch, when enabled, deliberately replaces the whole
        # resume-last-state concept below - a dedicated repeater
        # receiver should always come up on its configured inputs,
        # not whatever a human happened to be doing before the last
        # restart. Applies even with only one source enabled within
        # tri_watch, not just 2 or 3 - the behavioural switch is
        # tri_watch.enabled itself, not how many sources are in use.
        if tri_watch_enabled:
            print("[tri_watch] enabled - skipping resume-last-state, tuning configured RF sources instead")
            tri_watch_startup_tune()
            # Both receivers start transmitting TS data as soon as
            # they're tuned, well before the arbitrator ever decides
            # what to display - drain everything immediately so
            # nothing goes unread even during this initial window.
            _tri_watch_sync_drainers(None)
            return

        state = load_last_state()
        if state and state.get("mode") == "rf":
            target_tuner_freq = calc_tuner_freq(state["freq"], state.get("lnb_lo_khz", 0))
            already_tuned = False
            try:
                if picotuner_state["locked"]:
                    live_freq_mhz = float(picotuner_state["frequency"])
                    live_sr = float(picotuner_state["symbol_rate"])
                    # Picotuner reports frequency in MHz with limited
                    # precision — small tolerances account for that,
                    # not for genuine mistuning.
                    already_tuned = (
                        abs(live_freq_mhz - target_tuner_freq / 1000) < 0.01 and
                        abs(live_sr - state["sr"]) < 1
                    )
            except (ValueError, TypeError):
                pass

            if already_tuned and state.get("plug", "a").lower() != "diversity":
                # The Picotuner is a physical device — it doesn't forget
                # its own tuning just because Lynx restarts. If it's
                # already locked on exactly the frequency/SR we'd be
                # asking for, skip the whole tune()/restart_mpv() cycle
                # entirely. Calling tune() unconditionally here was
                # triggering an avoidable mpv restart on every single
                # startup, even when the picture was already live and
                # correct — genuinely unnecessary, and any instability
                # in that restart path was being triggered needlessly
                # on every boot as a result.
                #
                # Deliberately excluded for diversity mode: this check
                # only looks at rcv=1's own lock state, with no idea
                # whether rcv=2 is tuned or whether the combiner is
                # even running. Skipping the full tune() here would
                # risk resuming with mpv still pointed at the raw
                # single-tuner port instead of the combiner's output.
                print(f"Already locked on {state['freq']} kHz / {state['sr']} kS/s — skipping resume tune.")
                global current_mode, current_preset, displayed_receiver_id
                current_mode = "rf"
                displayed_receiver_id = None
                current_preset = f"{state['freq']/1000:.3f} MHz / {state['sr']} kS/s"
                # Via set_converter_state() rather than assigning
                # current_lnb_lo_khz directly, because the LO alone is
                # not enough: current_lnb_side must be set with it, and
                # this path used to set only the LO. Confirmed live -
                # resuming on 71 MHz through a 120 MHz SpyVerter left the
                # side at its "low" default, so the down-converter branch
                # ADDED the LO and every consumer of these globals (OSD,
                # Web UI Downlink, QRZ) showed 311.010 instead of 71.010.
                #
                # Also means this path finally logs a [converter] line.
                # Its silence is why the fault looked like a value
                # flipping at random: a manual retune set the side
                # correctly and logged it, a restart quietly reverted it
                # and logged nothing.
                #
                # rcv=1 deliberately - this branch is already gated on the
                # non-diversity case, and the already-tuned check above
                # only ever looks at rcv=1's own lock state.
                set_converter_state(1, state["freq"],
                                    state.get("lnb_lo_khz", 0),
                                    'resume, already tuned')
                return

            print(f"Resuming previous RF state: {state.get('freq')} kHz / {state.get('sr')} kS/s")
            try:
                _resume_tune(
                    freq=state["freq"], sr=state["sr"],
                    plug=state.get("plug", "a"),
                    lnb_lo_khz=state.get("lnb_lo_khz", 0)
                )
                return
            except Exception as e:
                print(f"Could not resume previous RF state: {e}")
        elif state and state.get("mode") == "stream":
            # A Slave is saved as a stream, because that is how it
            # plays, plus the index of which Slave it was. Without
            # telling the relay, resuming the URL alone points mpv
            # at a port nothing is being forwarded to.
            _rem_idx = state.get("remote_index")
            if _rem_idx is not None:
                print(f"Resuming Slave Rx {_rem_idx}: waiting for it to report")
                for _ in range(REMOTE_RESUME_WAIT_SECS):
                    if (0 <= _rem_idx < len(remote_states)
                            and remote_states[_rem_idx]["enabled"]
                            and remote_states[_rem_idx]["addr"]):
                        break
                    time.sleep(1)
                try:
                    select_remote_source(_rem_idx)
                    print(f"Resumed Slave Rx {_rem_idx}")
                    return
                except Exception as e:
                    # Left idle rather than falling through to the
                    # plain stream resume: that would point mpv at
                    # the relay output with nothing selected, which
                    # is a black screen with no explanation.
                    print(f"Could not resume Slave Rx {_rem_idx}: {e}")
            else:
                print(f"Resuming previous stream: {state.get('name')}")
                try:
                    start_stream(StreamRequest(url=state["url"], name=state.get("name", "")))
                    return
                except Exception as e:
                    print(f"Could not resume previous stream: {e}")

        if state and state.get("mode") == "dvbt":
            # Discovery has normally finished by now - it runs at
            # startup and this is seven seconds later - but a device
            # slow to answer, or a switch still bringing its port up,
            # would leave nothing found. Bounded wait rather than an
            # immediate failure, same principle as REMOTE_RESUME_WAIT_SECS.
            _waited = 0
            while not hdhr_devices() and _waited < 20:
                time.sleep(2)
                _waited += 2
                hdhr_discover_once()

            _dev = state.get("device_id") or hdhr_default_device_id()
            if not _dev:
                print("Could not resume DVB-T2: no HDHomeRun found")
            else:
                try:
                    # Already tuned? An HDHomeRun keeps its channel and
                    # its stream target across a Lynx restart - it is a
                    # separate box on the network and has no idea we
                    # went away. Confirmed live: after a reboot it was
                    # still locked and still streaming. So retuning is
                    # usually unnecessary; mpv is the part that needs
                    # restarting, and the tune route does both.
                    _st = None
                    for _d in hdhr_devices():
                        if _d["device_id"] == _dev:
                            _st = _d
                            break
                    _same = bool(_st and _st.get("locked")
                                 and _st.get("frequency_hz") == state["freq"])

                    print(f"Resuming previous DVB-T2: "
                          f"{state['freq']/1e6:.3f} MHz / "
                          f"{state.get('modulation')}"
                          f"{' (already locked)' if _same else ''}")

                    tune_dvbt(DvbtTuneRequest(
                        freq=state["freq"],
                        modulation=state.get("modulation", "t8dvbt2"),
                        program=state.get("program"),
                        device_id=state.get("device_id"),
                    ))
                    return
                except Exception as e:
                    # Left idle rather than falling through to the
                    # default boot preset: that is a Picotuner preset,
                    # and tuning a tuner this receiver may not even
                    # have is not a useful recovery.
                    print(f"Could not resume DVB-T2: {type(e).__name__}: {e}")
                    return

        # No valid previous state — fall back to the explicit default
        # boot preset, if one has been configured.
        default_preset = config.get('default_boot_preset')
        if default_preset and default_preset.get('type') == 'dvbt':
            # A DVB-T2 fallback. Handed to _resume_tune() it would ask
            # a Picotuner - which this receiver may not even have - for
            # a frequency in the wrong unit.
            print(f"No previous state - using default boot preset: "
                  f"{default_preset.get('freq_hz', 0)/1e6:.3f} MHz DVB-T2")
            try:
                tune_dvbt(DvbtTuneRequest(
                    freq=default_preset["freq_hz"],
                    modulation=default_preset.get("modulation", "t8dvbt2"),
                    program=default_preset.get("program"),
                ))
            except Exception as e:
                print(f"Could not apply default boot preset: "
                      f"{type(e).__name__}: {e}")
        elif default_preset:
            print(f"No previous state — using default boot preset: {default_preset}")
            try:
                _resume_tune(
                    freq=default_preset["freq"], sr=default_preset["sr"],
                    plug=default_preset.get("plug", "a"),
                    lnb_lo_khz=default_preset.get("lnb_lo_khz", 0)
                )
            except Exception as e:
                print(f"Could not apply default boot preset: {e}")
        else:
            print("No previous state and no default boot preset configured — staying idle.")
    threading.Thread(target=_resume_on_startup, daemon=True).start()

    cfg = config.get('web', {})
    uvicorn.run(app, host=cfg.get('host', '0.0.0.0'),
                port=cfg.get('port', 8080))
