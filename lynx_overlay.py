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
#  Lynx — Fullscreen Transparent OSD Overlay
#  G8YTZ / EI3IOB  —  July 2026
#
#  A GTK4 layer-shell overlay that sits above whatever video
#  player is running underneath (mpv, VLC, etc). Renders OSD
#  text and graphics at native display resolution, completely
#  independent of the underlying video source's resolution.
#
#  Layout:
#    Top right    — MER, Margin, Callsign
#    Top left     — Frequency, Symbol rate, modcod/codec, diversity split
#    Bottom right — Magic eye (dBm for RF / BER-PER for streams)
#    Bottom left  — BBC-style PPM audio meter, calibrated PPM4=-18dBFS,
#                    driven by a real, live PipeWire audio tap
#                    independent of mpv (see audio_ppm_monitor)
#    Centre       — Lynx logo, shown only when not locked
#
#  This decouples the OSD from the player entirely — swapping
#  players in future (e.g. for H.266 support) needs no OSD
#  changes at all.
#
#  DIVERSITY MODE FIX (this version): this file long predates
#  Diversity mode, and originally only ever read the top-level
#  "picotuner" field from /api/status — which only ever reflects
#  tuner A (rcv=1). With A's antenna unplugged and B carrying the
#  picture entirely on its own via the combiner, this showed
#  "SEARCHING" and covered the screen with the opaque logo even
#  though a perfectly good picture (and audio) was actually
#  playing underneath — confirmed directly: audio was audible the
#  whole time the cover was shown. Now checks both tuners and
#  falls back to tuner B's own callsign/MER/frequency/etc for
#  display when B is the one actually locked, so the OSD shows
#  real, correct info rather than blank fields.
#
#  Usage: python3 lynx_overlay.py
# ============================================================

import gi
gi.require_version('Gtk', '4.0')
gi.require_foreign('cairo')
gi.require_version('Gtk4LayerShell', '1.0')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gtk, Gtk4LayerShell, GLib, Gdk, GdkPixbuf
import cairo
import lynx_map
import glob
import os
import math

import urllib.request
import json
import threading
import time
import subprocess
import re
import struct
import select
import signal
import faulthandler

# Same SIGUSR1-triggered stack dump lynx_app.py already has, in its
# own, separate log file (this is a genuinely different process, so
# sharing lynx_app.py's own stacktrace.log would interleave two
# processes' dumps together confusingly). Prefers the persistent
# /var/log/lynx/ directory install.sh sets up, same reasoning as
# lynx_app.py's own version - /tmp is typically RAM-backed on
# Raspberry Pi OS and loses its contents on every reboot, which would
# be a real problem if a crash/reboot happens shortly after the one
# moment this data would actually matter.
try:
    os.makedirs("/var/log/lynx", exist_ok=True)
    _faulthandler_log = open('/var/log/lynx/stacktrace_overlay.log', 'a')
except OSError:
    _faulthandler_log = open('/tmp/lynx_stacktrace_overlay.log', 'a')
faulthandler.register(signal.SIGUSR1, file=_faulthandler_log, all_threads=True)

# Heartbeat file, touched from inside on_draw() itself (see the call
# there for the full rationale) - deliberately /tmp, not /var/log/lynx:
# this gets touched up to 10x/second, and /tmp being RAM-backed on
# Raspberry Pi OS is exactly what you want for something written this
# often, avoiding needless SD card wear the persistent log directory
# would incur for a file that only ever needs to answer "how recently
# did a real render last happen", not survive a reboot.
OVERLAY_HEARTBEAT_FILE = "/tmp/lynx_overlay_heartbeat"

# Mutable container (not a plain variable) so on_draw() can update it
# with a simple index assignment, no `global` needed - written from
# the main thread (see on_draw()), read from heartbeat_writer() below,
# running on its own separate thread.
_overlay_last_render_time = [0.0]

def heartbeat_writer():
    """Runs on its own dedicated thread, deliberately never the main
    GTK/rendering thread - see on_draw()'s own comment for the full
    rationale. Only actually writes to the heartbeat file (and so only
    updates its mtime, which is the only thing the watchdog reading it
    actually checks) when _overlay_last_render_time has genuinely
    changed since the last write - if the main thread has truly
    stalled, this value stops changing, and this correctly notices
    there is nothing new to write rather than refreshing the file's
    timestamp regardless, which would silently defeat the entire
    point of this feature."""
    last_written = None
    while True:
        current = _overlay_last_render_time[0]
        if current and current != last_written:
            try:
                with open(OVERLAY_HEARTBEAT_FILE, "w") as f:
                    f.write(str(current))
                last_written = current
            except OSError:
                pass
        time.sleep(5)

LYNX_API = "http://localhost:8080/api/status"
MPV_TRANSITION_MARKER = "/tmp/lynx_mpv_transitioning"
POLL_SECS = 2

# Longest the cover may stay up before the overlay stops honouring it,
# however long the marker file itself persists: the configured
# Pathfinder window, delay_secs + duration_secs, which is the same
# total the config page already calls the Pathfinder window and warns
# against setting too high. Not a separate number - a cover exists to
# carry the screen until something replaces it, and there is nothing
# left for it to carry once the card it was covering for would itself
# have finished.
#
# A cap is needed at all because the cover is not always lowered by
# whoever raised it. The tri_watch loss-of-lock path raises it and
# deliberately never lowers it, leaving that to whatever displays next -
# which is right when something does display next, and leaves the
# screen covered for ever when nothing does. A transmission that simply
# ends, with no follow-on and no other source waiting, is exactly that
# case.
#
# Enforced here rather than in lynx_app.py on purpose: this way a
# marker leaked by any path at all, including one nobody has thought of
# yet, still recovers. Past the cap the overlay behaves as though no
# transition were in progress - picture if there genuinely is one,
# otherwise the normal idle screen, which is opaque either way, so
# nothing underneath is ever exposed by giving up.
def _cover_max_secs():
    return state["pathfinder_delay_secs"] + state["pathfinder_duration_secs"]

# tri_watch's "someone else wants in" notification sound - place the
# actual audio file here yourself (not fetched/bundled by Claude - see
# chat). Any format mpv can play (mp3, wav, etc) works, since mpv
# itself is what plays it below.
NOTIFICATION_SOUND_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "tri_watch_notification.mp3")

# tri_watch source-switch placeholder - shown full-frame in place of
# the plain "SWITCHING" caption whenever Pathfinder has nothing to
# draw for the switch (a stream-only transition, or an RF station
# with no resolved QRZ result). Built to the video frame size
# (1920x1080) so it can be drawn edge-to-edge with no letterboxing.
# Entirely optional - if no file is found, on_draw() falls back to the
# original black slide with the "SWITCHING" caption.
#
# Two places are looked at, in order. config/ comes first and holds
# whatever was uploaded from the config page; the repo root holds the
# card shipped with Lynx. That split matters more than it looks:
# lynx_testcard.png in the repo root is a TRACKED file, so writing an
# upload over it would leave the receiver's working tree dirty and
# every later `git pull` would refuse to fast-forward. config/ is
# gitignored, so an uploaded card survives updates and never collides
# with one.
#
# Any extension GdkPixbuf can read works - it sniffs the content
# rather than trusting the name - so png, jpg and webp are all fine.
def _find_switching_graphic():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = sorted(glob.glob(os.path.join(here, "config", "lynx_testcard.*")))
    candidates.append(os.path.join(here, "lynx_testcard.png"))
    for path in candidates:
        if os.path.exists(path):
            return path
    return None

def play_notification_sound():
    """Fire-and-forget playback of the notification sound via a short-
    lived, audio-only mpv process - completely separate from the main,
    video-playing mpv instance, so it can never interfere with it.
    Silently does nothing if the sound file isn't present, rather than
    erroring - this feature is opt-in by placing the file, not
    required for Lynx to run."""
    if not os.path.exists(NOTIFICATION_SOUND_PATH):
        return
    try:
        subprocess.Popen(
            ["mpv", "--no-video", "--really-quiet", NOTIFICATION_SOUND_PATH],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except Exception as e:
        print(f"Could not play notification sound: {e}")

# ── Magic eye calibration ───────────────────────────────────────
# Re-calibrated 2026-07-23 against the real dBm values now available
# from ptwh0v3k+'s look-up table (see draw_bottom_right) - the old
# -85/-25 range was tuned against the previous "level"-based rough
# approximation, not genuine dBm readings.
EYE_DBM_MIN = -70   # fully open (nothing / weakest signal)
EYE_DBM_MAX = -30   # fully closed (full scale / strongest signal)

# ── BBC-style PPM ballistics ────────────────────────────────────
# Calibration: PPM4 = -18dBFS, matching EBU R68's digital reference
# alignment (specified directly).
#
# Ballistic time constants confirmed against multiple independent
# sources (Sound on Sound, Wikipedia/IEC 60268-10 summaries, and a
# detailed technical DIY audio project citing the exact circuit-level
# constants): 1.7ms attack, 650ms decay.
#
# Critical detail, found only by testing against the documented spec
# numbers rather than assumed correct: the smoothing must happen in
# the LINEAR amplitude domain, not the dB domain. A real, physical
# PPM's moving coil responds to rectified linear voltage - the dB
# scale is only the faceplate markings, not the domain the ballistics
# actually operate in. Smoothing directly in dB (tried first) gave a
# 20dB decay in ~0.15s instead of the documented ~1.5s - roughly 10x
# too fast. Smoothing in linear amplitude and converting to dB only
# for display reproduces the documented spec numbers closely:
#   - Calibration: settles to exactly -18.000dBFS for a steady
#     -18dBFS input (verified).
#   - Decay: 1.497s to fall 20dB (documented spec: ~1.5s).
#   - Attack: 1.20/2.79/4.68dB down for a genuine, sample-by-sample
#     1kHz tone burst of 10/5/3ms respectively (documented spec:
#     ~1/2/4dB down) - also confirmed that feeding the filter a
#     pre-computed "peak over N ms" block value, rather than
#     individual samples, gives badly wrong attack timing; the filter
#     must run on (or very close to) individual samples.
PPM_ATTACK_TC = 0.0017    # seconds
PPM_DECAY_TC = 0.650      # seconds
PPM4_DBFS = -18.0          # calibration point
PPM_DB_PER_DIVISION = 4.0
PPM_FLOOR_LINEAR = 10 ** (-100.0 / 20)  # effective silence, avoids log(0)

class PpmBallistics:
    """Feed it a stream of peak-amplitude readings (linear, 0.0-1.0+)
    at a known interval; it tracks the smoothed, ballistics-correct
    meter position in PPM scale units (e.g. 4.0 = sitting exactly on
    PPM4)."""

    def __init__(self):
        self._level_linear = PPM_FLOOR_LINEAR

    def update(self, peak_amplitude, dt_seconds):
        target = max(peak_amplitude, PPM_FLOOR_LINEAR)
        tc = PPM_ATTACK_TC if target > self._level_linear else PPM_DECAY_TC
        alpha = 1 - math.exp(-dt_seconds / tc)
        self._level_linear += (target - self._level_linear) * alpha

    def ppm_position(self):
        return 4.0 + (self.level_dbfs - PPM4_DBFS) / PPM_DB_PER_DIVISION

    @property
    def level_dbfs(self):
        return 20 * math.log10(self._level_linear)


# ── Shared state, updated by the polling thread ────────────────
state = {
    "online": False,
    "locked": False,
    "mpv_running_for_rf": False,
    "callsign": "",
    "callsign_name": "",
    "frequency": "",
    "downlink_frequency": None,
    "mer": "",
    "margin": "",
    "locked_a": False,
    "mer_a": "",
    "margin_a": "",
    "locked_b": False,
    "mer_b": "",
    "margin_b": "",
    "frequency_b": "",
    "downlink_frequency_b": None,
    "sr_ks_b": "",
    "tri_watch_show_searching_rx2": False,
    "tri_watch_enabled": False,
    "dbm_a": "",
    "level_a": "",
    "dbm_b": "",
    "level_b": "",
    "level": "",
    "dbm": "",
    "audio_device": "hdmi",           # which device mpv is sending audio to
    "audio_device_resolved": "",      # what "hdmi" actually resolved to
    "ppm_position_l": None,   # set by audio_ppm_monitor() - None until the audio tap produces its first real reading
    "ppm_level_dbfs_l": None,
    "ppm_position_r": None,
    "ppm_level_dbfs_r": None,
    "ppm_style": "skeleton",   # "skeleton" or "full_fat" - set by poll_status() from /api/status; defaults to skeleton if the API doesn't provide it (e.g. an older lynx_app.py)
    "modcod": "",
    "codec": "",
    "audio_codec": "",
    "programme": "",
    # DVB-T/T2 quality, from whichever tuner is on screen: an
    # HDHomeRun on the LAN, or a Knucker at a Remote Rx. One set of
    # fields and one piece of drawing code for both - they are the same
    # measurements and they should not acquire two implementations that
    # can drift apart.
    #
    # Deliberately their own keys rather than reusing mer/margin: those
    # are DVB-S2 measurements, and a 0-100 quality percentage drawn
    # under "MER" would invite exactly the comparison it is not valid
    # to make.
    #
    # dvbt_metrics says these are filled and should be drawn. It is
    # NOT the same question as mode == "dvbt": a Knucker Remote Rx is
    # mode "rf" like any other receiver, and still reports these.
    "dvbt_metrics": False,
    "hdhr_online": False,
    "dvbt_locked": False,
    "hdhr_lock_mode": "",
    "dvbt_level": "",
    "dvbt_snq": "",
    # SEQ comes from an HDHomeRun only. A Knucker has no equivalent -
    # its PER is an error rate, where more is worse, and SEQ is a
    # quality score, where more is better. One is not the other.
    "dvbt_seq": "",
    # dB, from a Knucker only. An HDHomeRun reports no SNR at all.
    "dvbt_snr": "",
    "hdhr_bitrate_bps": 0,
    "hdhr_frequency_hz": None,
    "hdhr_service_name": "",
    "hdhr_callsign": "",
    "mode": "idle",
    "freq_khz": 437000,
    "sr_ks": 333,
    # The units for sr_ks. A symbol rate for a DVB-S2 tuner, a channel
    # bandwidth for the DVB-T/T2 Knucker, which measures no symbol rate
    # at all. Carried beside the figure rather than hardcoded at the
    # point it is drawn, so the two can never disagree.
    "sr_units": "kS/s",
    # SNR in dB, from a Knucker Remote Rx. Deliberately not "mer": see
    # slave/knucker_source.py for why they are not interchangeable.
    "snr": "",
    "stream_name": "",
    "stream_bitrate_kbps": None,
    "stream_video_codec": "",
    "stream_audio_codec": "",
    "video_in": None,
    "stream_protocol": "",
    "mpv_transitioning": False,
    # None means the registry is not being published, so the old
    # mode-enumerating logic runs. True/False is the registry's answer.
    "sources_showing_picture": None,
    "portable_locator": "",
    # The Remote Rx's locator while one is on screen; "" otherwise.
    "remote_locator": "",
    # The station's own QRZ square, and the receiver the picture came
    # from. Both on the Lynx Bar's callsign chip.
    "callsign_locator": "",
    "rx_name": "",
    "rx_locator": "",
    "tri_watch_notification": None,   # the current "someone else wants in" message text, or None
    "pathfinder": None,              # end-of-contact card dict, or None if none is due
    # How long the switch cover waits before drawing anything - the same
    # configured value Pathfinder uses for its own appearance delay, sent
    # by lynx_app.py so there is only ever one timer. Defaults to 2 if
    # the API doesn't provide it (an older lynx_app.py).
    "pathfinder_delay_secs": 2.0,
    "pathfinder_placeholder": True,
    # Lynx Bar: how long it holds before sliding back down (0 keeps it
    # up), and the receiver page's button. Both arrive from
    # /api/status - declared here so the first draw, which happens
    # before the first poll returns, has something sane to read.
    "lynx_bar_secs": 15,
    "lynx_bar_cmd": None,
    # The on-screen display's own timeout and Screen button, the same
    # way: 0 Always, N seconds, -1 Off.
    "osd_secs": 0,
    "osd_cmd": None,
    # The other half of the configured Pathfinder window - see
    # _cover_max_secs(). Defaults to 30 if the API doesn't provide it
    # (an older lynx_app.py).
    "pathfinder_duration_secs": 30.0,
    "squeak": None,                  # Auto-Squeak results card, or None
    "site_locator": "",
    "site_location": "",
    # Diversity mode — which tuner is actually the one supplying the
    # locked/displayed state.
    "diversity_enabled": False,
    # Slave Rx - a receiver at another site, reporting over the
    # network. Kept separate from the tuner fields above rather than
    # swapped into them: a Slave is an additional source, not an
    # alternative reading of the same one, and nothing downstream
    # should mistake its callsign for something this receiver heard
    # on its own antenna.
    "remote_enabled": False,
    "remote_online": False,
    "remote_locked": False,
    "remote_callsign": "",
    # What the Slave calls itself, from its own announcement rather
    # than anything configured here - see lynx_app.py's SITE parsing.
    "remote_name": "",
    "remote_frequency": "",
    "locked_via": "a",  # "a" or "b" — which tuner's data populated the fields above
    # Tuner B's %NUL — an interim signal-quality proxy until Brian
    # adds proper $15-equivalent level data for rcv=2 to the
    # firmware. Deliberately NOT part of the source-swapping fields
    # above (mer/margin/etc) — this always reflects tuner B
    # specifically, regardless of which tuner is currently "primary",
    # since the point is visibility into B on its own.
    "tuner_b_pct_nul": "",
    "diversity_stats": {},  # combiner's live rolling-window A/B/gaps stats
}

LOCK_STABLE_POLLS = 5  # ~10s of sustained lock at POLL_SECS=2 before trusting it. Was 2 (~2-4s) -
                        # confirmed live that's short enough for genuine noise-induced false locks
                        # (common on an open, signal-free frequency) to persist through, briefly
                        # uncovering the screen and exposing whatever mpv last actually decoded,
                        # potentially hours-stale since mpv never restarts without a genuine re-tune.
                        # A real transmission locks almost immediately and stays locked continuously
                        # for the whole broadcast, so this costs nothing perceptible for genuine signal.
_raw_lock_history = []

ONLINE_STABLE_POLLS = 3  # slightly more tolerant than lock, since "online" flapping is more visually jarring (whole zones disappear) than a lock badge changing colour
_raw_online_history = []
_last_notification_sound_played_for = None  # triggered_at of the last tri_watch
                                              # notification a sound was played for -
                                              # lets a genuinely new notification be
                                              # distinguished from the same one still
                                              # being displayed across multiple polls

def _squash(text):
    """Lowercase with punctuation removed, for comparing names the same
    system spells differently in different places."""
    return re.sub(r'[^a-z0-9]', '', str(text or "").lower())


def _alsa_card_from_mpv_device(mpv_device):
    """The ALSA card name inside an mpv --audio-device string, or None.

    mpv reports ALSA devices as e.g. alsa/sysdefault:CARD=vc4hdmi0.
    Only needed on systems without PipeWire - see ppm_monitor_target().
    """
    if not mpv_device:
        return None
    m = re.search(r'CARD=([A-Za-z0-9_\-]+)', mpv_device)
    return m.group(1) if m else None


def _pipewire_monitor_for_card(card_name):
    """The PipeWire monitor source matching an ALSA card, or None.

    Only used as a fallback: when mpv is on a pipewire/... device the
    node name is already in the device string and no searching is
    needed. This covers the case where mpv is on a raw ALSA device but
    PipeWire is nonetheless running.
    """
    if not card_name:
        return None
    try:
        r = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=10)
        nodes = json.loads(r.stdout)
    except Exception as e:
        print(f"[ppm] could not read the PipeWire node list: {e}")
        return None

    for n in nodes:
        try:
            if n.get("type") != "PipeWire:Interface:Node":
                continue
            props = n.get("info", {}).get("props", {})
            if props.get("media.class") != "Audio/Sink":
                continue
            haystack = " ".join(str(props.get(k, "")) for k in (
                "alsa.card_name", "api.alsa.card.name", "alsa.long_card_name",
                "api.alsa.path", "node.name", "device.name", "node.description"))
            # Punctuation stripped from both sides: ALSA calls a card
            # "vc4hdmi0" while PipeWire records it as "vc4-hdmi-0", so a
            # plain substring test fails on the hyphens.
            if _squash(card_name) and _squash(card_name) in _squash(haystack):
                name = props.get("node.name")
                if name:
                    return name + ".monitor"
        except Exception:
            continue
    return None


def ppm_monitor_target():
    """What pw-cat should listen to for the PPM.

    The meter taps the system's audio output independently of mpv, which
    is deliberate - mpv's own astats path is broken upstream. But that
    independence became a problem once the output device was made
    selectable: with mpv sent to HDMI while the default sink was a USB
    dongle, the meter would sit watching a silent dongle and read
    nothing, with no indication why.

    So it follows mpv. On a PipeWire system that is exact rather than
    inferred: mpv's device name is "pipewire/<node>", so the monitor is
    simply "<node>.monitor". Falling back, in order, to searching
    PipeWire for a matching ALSA card, then to the default sink.
    """
    fallback = None  # None = default sink's monitor, via stream.capture.sink
    try:
        dev = state.get("audio_device", "hdmi")
        if not dev or str(dev).lower() == "auto":
            return fallback

        # "hdmi" is resolved by lynx_app and published in the status, so
        # the overlay does not duplicate that logic.
        resolved = state.get("audio_device_resolved") or dev

        if str(resolved).startswith("pipewire/"):
            return resolved.split("/", 1)[1]

        card = _alsa_card_from_mpv_device(resolved)
        if not card:
            return fallback
        target = _pipewire_monitor_for_card(card)
        if not target:
            print(f"[ppm] no PipeWire sink found for ALSA card '{card}' - "
                  f"falling back to the default sink. The meter may read "
                  f"nothing if mpv is playing to a different device.")
            return fallback
        return target.removesuffix(".monitor")
    except Exception as e:
        print(f"[ppm] target resolution failed ({e}) - using the default sink")
        return fallback


def audio_ppm_monitor():
    """Background thread: drives the stereo PPM meter with real, live
    audio levels - taps the system's actual audio output via PipeWire
    directly, deliberately independent of mpv. mpv's own af-metadata/
    astats property path for this exact purpose is confirmed broken in
    current mpv versions (a real, active mpv upstream bug, not
    specific to this project - see mpv-player/mpv#14464), so this
    bypasses mpv's audio pipeline entirely rather than depend on it -
    matching the same "OSD and player fully decoupled" principle the
    rest of this file already follows.

    Runs pw-cat as a subprocess, reading raw s16 PCM straight from the
    default sink's monitor (i.e. "whatever's actually playing right
    now"), stereo - left and right are each tracked with their own,
    independent PpmBallistics instance, for a genuine two-needle
    stereo display rather than a single combined reading.

    Feeds the ballistics filter one individual sample at a time per
    channel - see PpmBallistics' own docstring for why this
    specifically matters for getting the attack timing right,
    confirmed by direct testing.

    Confirmed working against real PipeWire/real audio hardware
    (2026-07-29) - the --target=@DEFAULT_SINK@.monitor approach is
    genuinely correct, not just reasoned. Still fails gracefully
    (leaves ppm_position_l/r as None, so draw_bottom_left() simply
    doesn't draw anything) if pw-cat isn't found or misbehaves, since
    this remains a separate subsystem nothing else in this file
    depends on.
    """
    SAMPLE_RATE = 48000
    CHANNELS = 2
    FRAME_BYTES = 2 * CHANNELS  # s16 = 2 bytes/sample
    READ_FRAMES = 240           # ~5ms worth per read - keeps the meter responsive
    dt = 1.0 / SAMPLE_RATE

    meter_l = PpmBallistics()
    meter_r = PpmBallistics()
    proc = None
    target = None
    target_for_device = None
    carry = b""
    resolved = False

    while True:
        try:
            # Re-resolve when the configured device changes, so altering
            # it on the Config page moves the meter with it rather than
            # needing a restart - and when what it resolves to changes:
            # SRT screen output moves mpv to the lynx_srt sink and back
            # without touching the setting, and the meter stayed on the
            # silent SRT sink after a return to HDMI (5C, 11 Nov 2026).
            current_device = (state.get("audio_device", "hdmi"),
                              state.get("audio_device_resolved"))
            # Compare against the device seen last time, not target: None
            # is a real answer (the default sink), and testing "target is
            # None" re-resolved and killed pw-cat on every pass whenever
            # the meter fell back to the default, so it never settled.
            if not resolved or current_device != target_for_device:
                resolved = True
                target = ppm_monitor_target()
                target_for_device = current_device
                print(f"[ppm] monitoring {target or 'default sink'}")
                if proc is not None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    proc = None
                    carry = b""

            if proc is None or proc.poll() is not None:
                proc = subprocess.Popen(
                    ["pw-cat", "-r", "-P", "{ stream.capture.sink=true }"] + ([f"--target={target}"] if target else []) + [
                     "--format=s16", "--rate", str(SAMPLE_RATE),
                     "--channels", str(CHANNELS), "-"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
                )

            # Wait for audio with a timeout. PipeWire sends nothing at all
            # from a monitor whose sink isn't playing, and a blocking read
            # then froze the needles at their last reading, so on a Pi 5
            # watching the wrong HDMI output they sat on 5 and 6 on every
            # station (Gareth G4XAT, 16 Nov 2026). No audio is silence:
            # let the needles fall as a real PPM's would.
            ready, _, _ = select.select([proc.stdout], [], [], 0.05)
            if not ready:
                quiet = int(SAMPLE_RATE * 0.05)
                meter_l.update(0.0, quiet * dt)
                meter_r.update(0.0, quiet * dt)
                state["ppm_position_l"] = meter_l.ppm_position()
                state["ppm_level_dbfs_l"] = meter_l.level_dbfs
                state["ppm_position_r"] = meter_r.ppm_position()
                state["ppm_level_dbfs_r"] = meter_r.level_dbfs
                continue
            chunk = os.read(proc.stdout.fileno(), FRAME_BYTES * READ_FRAMES)
            if not chunk:
                time.sleep(0.05)
                continue
            # os.read can return part of a frame; keep the remainder for
            # next time so left and right never swap places.
            chunk = carry + chunk
            whole = len(chunk) - len(chunk) % FRAME_BYTES
            carry = chunk[whole:]
            chunk = chunk[:whole]

            n_frames = len(chunk) // FRAME_BYTES
            if n_frames == 0:
                continue
            # Bulk-unpack rather than per-sample int.from_bytes() calls -
            # this runs continuously at 48kHz, so the unpack cost adds up.
            samples = struct.unpack(f"<{n_frames * CHANNELS}h", chunk[:n_frames * FRAME_BYTES])
            for i in range(n_frames):
                left = samples[i * CHANNELS]
                right = samples[i * CHANNELS + 1]
                meter_l.update(abs(left) / 32768.0, dt)
                meter_r.update(abs(right) / 32768.0, dt)

            state["ppm_position_l"] = meter_l.ppm_position()
            state["ppm_level_dbfs_l"] = meter_l.level_dbfs
            state["ppm_position_r"] = meter_r.ppm_position()
            state["ppm_level_dbfs_r"] = meter_r.level_dbfs

        except FileNotFoundError:
            print("[overlay] pw-cat not found - PPM meter unavailable (is pipewire-bin installed?)")
            time.sleep(30)
        except Exception as e:
            print(f"[overlay] PPM audio tap error: {type(e).__name__}: {e}")
            if proc:
                proc.kill()
                proc = None
            time.sleep(2)

def poll_status():
    """Background thread — polls the Lynx API continuously."""
    global _raw_lock_history, _raw_online_history, _last_notification_sound_played_for
    while True:
        raw_online = False
        # The Slave whose video is on screen, if it is a Slave.
        # Reset every poll so a stale one cannot outlive the
        # selection that produced it.
        _remote_display = None
        try:
            with urllib.request.urlopen(LYNX_API, timeout=2) as r:
                data = json.loads(r.read().decode())
            pt = data.get('picotuner', {})

            # Absent on an older lynx_app.py, and absent on a receiver
            # with no device found - both are "nothing to draw", not an
            # error, so .get() with a default rather than a branch.
            # Nested under 'lynx' alongside mode and preset,
            # which is where the status dict actually builds it.
            # Top level checked too, so a future move does not
            # silently empty the panel.
            hh = ((data.get('lynx') or {}).get('hdhomerun')
                  or data.get('hdhomerun') or {})
            state["hdhr_online"] = bool(hh.get('online', False))
            state["dvbt_locked"] = bool(hh.get('locked', False))
            state["hdhr_lock_mode"] = hh.get('lock_mode', "") or ""
            state["hdhr_tuned_mode"] = hh.get('tuned_mode', "") or ""
            state["dvbt_level"] = hh.get('level', "")
            state["dvbt_snq"] = hh.get('snq', "")
            state["dvbt_seq"] = hh.get('seq', "")
            state["dvbt_snr"] = ""      # an HDHomeRun reports none
            state["hdhr_bitrate_bps"] = hh.get('bitrate_bps', 0) or 0
            state["hdhr_frequency_hz"] = hh.get('frequency_hz')
            state["hdhr_service_name"] = hh.get('service_name', "") or ""
            # Fed into the shared callsign field as well, so the QRZ
            # lookup and Pathfinder treat a DVB-T2 station exactly as
            # they treat a DVB-S2 one. Empty on a broadcast frequency,
            # by design - lynx_app.py gates it on the band.
            hdhr_call = hh.get('callsign', "") or ""
            state["hdhr_callsign"] = hdhr_call
            # Its own key, set unconditionally. The earlier version
            # gated this on state["mode"] == "dvbt", but mode is not
            # assigned until later in this same function, so it was
            # reading the previous poll's value and usually skipping.
            # The draw code only looks at it inside the dvbt branch
            # anyway, so there is nothing to guard against here.
            state["hdhr_callsign_name"] = hh.get('callsign_name', "") or ""
            state["hdhr_callsign_locator"] = hh.get('callsign_locator', "") or ""

            div = data.get('diversity', {})
            diversity_enabled = div.get('enabled', False)
            tuner_b = div.get('tuner_b', {})

            # Diversity mode: locked means EITHER tuner is locked, not
            # just tuner A — the combiner can produce a perfectly good
            # picture from just one healthy receiver. Without this,
            # pulling A's antenna showed "SEARCHING" and covered the
            # screen even while B alone was locked and the combined
            # output was playing completely fine.
            a_locked = pt.get('locked', False)
            b_locked = tuner_b.get('locked', False)

            # tri_watch: which receiver (if any) is it currently
            # displaying? Matched via the "idx" field each source entry
            # carries, against tri_watch's own displayed_source_idx.
            # Computed here, before raw_locked below, specifically so
            # raw_locked (which drives the OSD's green/orange lock
            # colour) can correctly account for it too - confirmed as
            # the actual cause of a real, reported bug: the display
            # stayed permanently orange while tri_watch showed Rx2, no
            # matter how solidly locked Rx2 genuinely was, since the
            # diversity-only formula below never considered b_locked at
            # all outside diversity mode.
            tri_watch = data.get('tri_watch') or {}
            tri_watch_use_b = False
            if tri_watch.get('enabled'):
                displayed_idx = tri_watch.get('displayed_source_idx')
                if displayed_idx is not None:
                    for src in tri_watch.get('sources', []):
                        if src.get('idx') == displayed_idx and src.get('type') == 'rf':
                            tri_watch_use_b = (src.get('rcv') == 2)
                            break

            # Diversity mode: locked means EITHER tuner is locked, not
            # just tuner A — the combiner can produce a perfectly good
            # picture from just one healthy receiver. Without this,
            # pulling A's antenna showed "SEARCHING" and covered the
            # screen even while B alone was locked and the combined
            # output was playing completely fine. tri_watch: locked
            # means specifically whichever receiver it's currently
            # displaying is locked - a genuinely different question
            # from diversity's "is either one locked", so it needs its
            # own branch here rather than reusing that formula.
            if tri_watch_use_b:
                raw_locked = b_locked
            elif tri_watch.get('enabled') and tri_watch.get('displayed_source_idx') is not None:
                raw_locked = a_locked
            else:
                raw_locked = a_locked or (diversity_enabled and b_locked)

            # Independent per-tuner MER/margin, for the diversity-mode
            # top-right display which shows both tuners at once -
            # separate from state["mer"]/state["margin"] below, which
            # only ever reflect whichever single tuner is currently
            # driving the video.
            state["locked_a"] = a_locked
            state["mer_a"] = pt.get('mer', '')
            state["margin_a"] = pt.get('margin', '')
            state["locked_b"] = b_locked
            state["mer_b"] = tuner_b.get('mer', '')
            state["margin_b"] = tuner_b.get('margin', '')
            state["frequency_b"] = tuner_b.get('frequency', '')
            # Tuner B's real on-air frequency, the same as tuner A gets.
            # Without this the second OSD line showed the IF - 170 MHz
            # for a 6m source through a SpyVerter, where the first line
            # was correctly showing 71 MHz for its own converter. Two
            # lines, two different meanings, which is worse than either.
            state["downlink_frequency_b"] = tuner_b.get('downlink_frequency')
            state["sr_ks_b"] = tuner_b.get('symbol_rate', '')
            # Independent per-tuner dBm (ptwh0v3k+) / level fallback,
            # for the split magic eye - top half driven by A, bottom by B.
            state["dbm_a"] = pt.get('dbm', '')
            state["level_a"] = pt.get('level', '')
            state["dbm_b"] = tuner_b.get('dbm', '')
            state["level_b"] = tuner_b.get('level', '')

            _raw_lock_history.append(raw_locked)
            if len(_raw_lock_history) > LOCK_STABLE_POLLS:
                _raw_lock_history.pop(0)
            if all(_raw_lock_history):
                state["locked"] = True
            elif not any(_raw_lock_history):
                state["locked"] = False

            raw_online = pt.get('online', False) or (diversity_enabled and tuner_b.get('online', False))
            state["diversity_enabled"] = diversity_enabled

            # Read straight across, with no lock-stability smoothing.
            # The Slave's own heartbeat is already slow (2s) and its
            # offline threshold generous (15s), so the value arriving
            # here has been debounced at source - smoothing it again
            # would only add delay to a state that is already
            # deliberately unhurried.
            rem = data.get('remote', {}) or {}
            state["remote_enabled"] = bool(rem.get('enabled'))
            state["remote_online"] = bool(rem.get('online'))
            state["remote_locked"] = bool(rem.get('locked'))
            state["remote_callsign"] = rem.get('callsign') or ""
            state["remote_name"] = rem.get('name') or ""
            state["remote_frequency"] = rem.get('frequency') or ""

            # Which tuner's data actually populates the display fields
            # below — tri_watch's own choice takes priority when it
            # applies; otherwise, in diversity mode, prefer A whenever
            # it's genuinely locked, falling back to B only when A
            # isn't locked but B is. tri_watch and diversity are
            # mutually exclusive modes, so these two conditions never
            # genuinely compete in practice.
            # Or Rx 2 put on screen with its Watch button, which the
            # backend reports as active_receiver 2. Without this the
            # OSD and the Lynx Bar would describe Rx 1 over Rx 2's
            # picture.
            watched_b = (data.get('lynx', {}) or {}).get('active_receiver') == 2
            use_b = (tri_watch_use_b or watched_b
                     or (diversity_enabled and not a_locked and b_locked))
            source = tuner_b if use_b else pt
            state["locked_via"] = "b" if use_b else "a"
            state["tuner_b_pct_nul"] = tuner_b.get("pct_nul", "")
            state["diversity_stats"] = div.get("stats") or {}

            # While tri_watch is enabled but hasn't selected anything to
            # display yet (still "searching" - displayed_source_idx is
            # None), also show Rx2's own frequency on a second line, if
            # tri_watch has an Rx2 source configured at all - neither
            # receiver is "winning" yet in this state, and there's no
            # video underneath being obscured by showing both. Once
            # something is actually selected, this reverts to showing
            # only that one receiver, same as any other RF display.
            state["tri_watch_show_searching_rx2"] = False
            if tri_watch.get('enabled') and tri_watch.get('displayed_source_idx') is None:
                for src in tri_watch.get('sources', []):
                    if src.get('type') == 'rf' and src.get('rcv') == 2:
                        state["tri_watch_show_searching_rx2"] = True
                        break

            state["callsign"]  = source.get('callsign', '')
            # Picked up from the same source dict as the callsign, so it
            # follows whichever receiver is being displayed without any
            # per-mode handling: tri_watch's choice, diversity's A/B
            # fallback and plain single-receiver operation all populate
            # `source` the same way.
            state["callsign_name"] = source.get('callsign_name', '')
            state["callsign_locator"] = source.get('callsign_locator', '')
            state["frequency"] = source.get('frequency', '')
            # The real on-air frequency where a converter is in use -
            # what the station is actually transmitting on, rather than
            # the IF the tuner happens to see it at. Ku, C-band and
            # up-converters alike: with a SpyVerter on 6m the tuner is
            # on 170 MHz, and 50 MHz is the number that means anything
            # to anyone watching.
            state["downlink_frequency"] = source.get('downlink_frequency')
            state["mer"]       = source.get('mer', '')
            state["margin"]    = source.get('margin', '')
            state["level"]     = source.get('level', '')
            state["ppm_style"] = data.get('lynx', {}).get('ppm_style', 'skeleton')
            # ptwh0v3k+ (2026-07-23): real dBm from the firmware's own
            # look-up table - preferred over the "level"-based
            # approximation below when available, kept as a fallback
            # for older firmware that doesn't send this field.
            state["dbm"]       = source.get('dbm', '')
            state["modcod"]    = source.get('modcod', '')
            state["codec"]     = source.get('codec', '')
            state["audio_codec"] = source.get('audio_codec', '')
            state["programme"] = source.get('programme', '')
            live_sr = source.get('symbol_rate', '')
            if live_sr:
                state["sr_ks"] = live_sr
            # Local tuners are DVB-S2 and have no SNR of their own.
            # All reset explicitly, because the last thing on screen
            # may have been a Knucker Remote Rx measuring a bandwidth,
            # and its units, SNR and percentages must not outlive it.
            state["sr_units"] = "kS/s"
            state["snr"] = ""
            lynx = data.get('lynx', {})
            state["mode"]      = lynx.get('mode', 'idle')
            # Set HERE, not up in the HDHomeRun block, because mode is
            # only known at this point in the poll: doing it earlier
            # read the PREVIOUS poll's mode and left the eye and the
            # quality line one poll behind every source change.
            # The Remote Rx block below overrides it for a Knucker,
            # which reports these same figures while in mode "rf".
            state["dvbt_metrics"] = (state["mode"] == "dvbt")
            # Matched on index rather than position in the list:
            # a disabled Slave still has a record, so the two are
            # not the same thing.
            # Keyed on which receiver is on screen rather than on
            # the mode. A displayed Slave is now mode "rf" like any
            # other receiver, so the old stream_is_remote test
            # would never fire and the OSD would quietly show a
            # Slave using Rx 1's callsign and MER.
            #
            # Only while the source IS a receiver. lynx_app.py's
            # active_receiver_id() already returns None outside RF
            # mode; checked here too because this branch rewrites the
            # mode to "rf", and doing that to a stream would take its
            # Lynx Bar and corner boxes away with it.
            _active = lynx.get('active_receiver')
            if (state["mode"] == "rf" and _active is not None
                    and _active >= 11):
                for _rem in data.get('remotes', []):
                    if _rem.get('index') == _active - 11:
                        _remote_display = _rem
                        break
            state["mpv_running_for_rf"] = lynx.get('mpv_running_for_rf', False)
            state["stream_name"] = lynx.get('stream_name', '')
            state["active_receiver"] = lynx.get('active_receiver')
            stream_info = lynx.get('stream_info') or {}
            state["stream_bitrate_kbps"] = stream_info.get('bitrate_kbps')
            state["stream_video_codec"] = stream_info.get('video_codec') or ""
            state["stream_audio_codec"] = stream_info.get('audio_codec') or ""
            # What mpv is decoding, as the page's IN badge shows it.
            state["video_in"] = lynx.get('video_in') or None
            state["stream_protocol"] = lynx.get('stream_protocol') or ""
            state["mpv_transitioning"] = lynx.get('mpv_transitioning', False)
            # Lynx+ step 3. The app publishes its registry's own view
            # of whether a picture is on screen; the overlay reads the
            # answer rather than reassembling it from a mode string and
            # three lock flags. None when the flag is off, which is how
            # the old path knows to run instead.
            _srcs = lynx.get('sources')
            state["sources_showing_picture"] = (
                _srcs.get('showing_picture') if isinstance(_srcs, dict)
                and 'showing_picture' in _srcs else None)
            state["portable_locator"] = lynx.get('portable_locator', '')
            state["remote_locator"] = ""
            state["site_locator"] = lynx.get('site_locator', '')
            state["audio_device"] = lynx.get('audio_device', 'hdmi')
            state["audio_device_resolved"] = lynx.get('audio_device_resolved', '')
            state["site_location"] = lynx.get('site_location', '')
            # The receiver the picture is coming from. This site unless
            # a Remote Rx is on screen, in which case the branch below
            # replaces both - reset here every poll so a Remote's name
            # cannot outlive switching back to a local tuner.
            state["rx_name"] = state["site_location"]
            # Portable operation moves the receiver, so the portable
            # square is where the signal was actually heard. The old
            # corner said "PORTABLE: <square>"; this keeps that.
            state["rx_locator"] = (state["portable_locator"]
                                   or state["site_locator"])
            # End-of-contact map. As with the tri_watch bubble, the
            # backend has already decided whether a card is due - this
            # side only ever checks presence.
            state["pathfinder"] = lynx.get('pathfinder')
            state["pathfinder_delay_secs"] = lynx.get('pathfinder_delay_secs', 2.0)
            state["pathfinder_duration_secs"] = lynx.get('pathfinder_duration_secs', 30.0)
            state["pathfinder_placeholder"] = lynx.get('pathfinder_placeholder', True)
            # Lynx Bar. The overlay has no config of its own, so both
            # the auto-hide setting and a button press from the
            # receiver page arrive here, the same way the pathfinder
            # timings do. Defaults cover an older lynx_app.py that
            # sends neither.
            state["lynx_bar_secs"] = lynx.get('lynx_bar_secs', 15)
            state["lynx_bar_cmd"] = lynx.get('lynx_bar_cmd')
            state["osd_secs"] = lynx.get('osd_secs', 0)
            state["osd_cmd"] = lynx.get('osd_cmd')
            state["squeak"] = lynx.get('squeak')
            # tri_watch's "someone else wants in" notification - the
            # backend already handles its own expiry (get_notification()
            # returns None once past the configured display window), so
            # this side just needs to check presence, not compute timing.
            tri_watch = data.get('tri_watch') or {}
            notification = tri_watch.get('notification') if tri_watch.get('enabled') else None
            state["tri_watch_notification"] = notification.get('message') if notification else None
            state["tri_watch_enabled"] = bool(
                (data.get('tri_watch') or {}).get('enabled', False))
            if notification:
                triggered_at = notification.get('triggered_at')
                if triggered_at is not None and triggered_at != _last_notification_sound_played_for:
                    _last_notification_sound_played_for = triggered_at
                    play_notification_sound()
        except Exception:
            raw_online = False  # request itself failed (timeout, connection refused, etc) — treated the same as a genuine "not online" reading, fed into the same debounced history below rather than forcing the displayed state immediately

        # Debounced "online" — a single missed/failed poll (this can be
        # caused by Lynx's own web server being briefly slow, entirely
        # local and nothing to do with Wi-Fi) no longer immediately
        # flashes "Picotuner offline" across the whole OSD. Only a
        # sustained run of bad polls flips the displayed state, same
        # principle already proven for the lock indicator above.
        _raw_online_history.append(raw_online)
        if len(_raw_online_history) > ONLINE_STABLE_POLLS:
            _raw_online_history.pop(0)
        if any(_raw_online_history):
            state["online"] = True
        elif not any(_raw_online_history) and len(_raw_online_history) >= ONLINE_STABLE_POLLS:
            state["online"] = False

        # ── A Slave is a receiver, so draw it as one ──────────
        # Applied last, after online and lock have settled from
        # the local tuner: those describe hardware in this box,
        # and none of it is what is on screen right now.
        if _remote_display is not None:
            rem = _remote_display
            state["mode"] = "rf"
            # The Slave's own reachability, not the Picotuner's.
            state["online"] = bool(rem.get('online'))
            state["locked"] = bool(rem.get('locked'))
            # mpv is running and playing the relay's output, which
            # is what this flag means. False here would cover live
            # video with the transition cover and leave it there.
            state["mpv_running_for_rf"] = True
            state["callsign"] = rem.get('callsign', '')
            state["callsign_name"] = rem.get('callsign_name', '')
            state["callsign_locator"] = rem.get('callsign_locator', '')
            state["rx_name"] = rem.get('name') or ""
            state["rx_locator"] = rem.get('locator') or ""
            state["frequency"] = rem.get('frequency', '')
            # A Slave reports what it is tuned to. Any converter
            # at its end is its business, and inventing a downlink
            # frequency from this end would be a guess.
            state["downlink_frequency"] = None
            state["mer"] = rem.get('mer', '')
            state["margin"] = rem.get('margin', '')
            # dBm arrives directly, so the level approximation the
            # RF path falls back to is not wanted here.
            state["level"] = ''
            state["dbm"] = rem.get('dbm', '')
            state["modcod"] = rem.get('modcod', '')
            state["codec"] = rem.get('codec', '')
            state["audio_codec"] = rem.get('audio_codec', '')
            state["programme"] = rem.get('programme', '')
            # The receiver on screen is at the Slave's site, so the
            # locator shown should be the Slave's. The local one is
            # right only when both happen to be in the same place,
            # which is a coincidence of the bench rather than a
            # design. Blank when the Slave has not reported one:
            # the line is then dropped, which beats confidently
            # showing somewhere else.
            #
            # Its own line, "REMOTE: JO01IF" (21 Nov 2026). It used the
            # portable line, so watching the Lenham Remote Rx said
            # "PORTABLE: JO01IF", as if this receiver had been taken out
            # portable, with GNSS off and no portable locator set.
            state["portable_locator"] = ""
            state["remote_locator"] = rem.get('locator', '')
            # What the second tuning figure IS depends on the tuner at
            # the far end: a Minitiouner measures a symbol rate, and a
            # Knucker is tuned to a bandwidth and measures no symbol
            # rate at all.
            #
            # Assigned unconditionally. It used to be assigned only when
            # the Slave reported a symbol rate, to avoid blanking a good
            # reading - but for a Knucker, which never reports one, that
            # left the LOCAL tuner's figure standing: the OSD showed a
            # Knucker on 436 MHz at "1000 kS/s", a number belonging to a
            # different receiver in a different box. Exactly the fault
            # the tagged status format exists to prevent, arriving by
            # another route. A blank figure is dropped from the line; a
            # wrong one is read out by whoever is watching.
            if rem.get('tuner') == 'knucker':
                state["sr_ks"] = rem.get('bandwidth', '')
                state["sr_units"] = "kHz"
                state["snr"] = rem.get('snr', '')
                # The same table the HDHomeRun fills, because these are
                # the same measurements: one set of fields, one piece of
                # drawing code, no second implementation to drift.
                #
                # SSI and SQI are 0-100 from the tuner, exactly as the
                # HDHomeRun's ss and snq are. No dvbt_seq: a Knucker has
                # no equivalent, and its PER is not one - PER rises as
                # things get worse and SEQ falls, so putting one in the
                # other's field would read backwards.
                state["dvbt_metrics"] = True
                state["dvbt_locked"] = bool(rem.get('locked'))
                state["dvbt_level"] = rem.get('ssi', '')
                state["dvbt_snq"] = rem.get('sqi', '')
                state["dvbt_seq"] = ''
                state["dvbt_snr"] = rem.get('snr', '')
            else:
                state["sr_ks"] = rem.get('symbol_rate', '')
                state["sr_units"] = "kS/s"
                state["snr"] = ""
                # A Minitiouner Remote Rx is DVB-S2 and fills the
                # mer/margin fields instead. Cleared so a Knucker
                # watched a moment ago cannot leave its percentages
                # under a DVB-S2 receiver's panel.
                state["dvbt_metrics"] = False
            # Two local tuners' worth of state, describing hardware
            # that is not the source. Left set, it would draw a
            # diversity row or a tri_watch indicator over a Slave.
            state["diversity_enabled"] = False
            state["diversity_stats"] = {}
            state["tri_watch_show_searching_rx2"] = False
            state["locked_via"] = "a"

        time.sleep(POLL_SECS)


def _dvbt_standard(mode_name, locked=True):
    """"DVB-T2 8 MHz", "ATSC 3.0 6 MHz" - what an operator would say,
    from the HDHomeRun's lock mode (t8dvbt2, atsc3, 8vsb). The standard
    only once locked, as the old corner did: before that, the tuner has
    not decided what it is receiving."""
    mode_name = mode_name or ""
    if not mode_name or mode_name == "none":   # the device, unlocked
        return ""
    if mode_name == "atsc3":
        std, bw = "ATSC 3.0", "6 MHz"
    elif mode_name == "8vsb":
        std, bw = "ATSC 1.0", "6 MHz"
    elif len(mode_name) > 1 and mode_name[1].isdigit():
        bw = "%s MHz" % mode_name[1]
        std = "DVB-T2" if mode_name.endswith("dvbt2") else "DVB-T"
    else:
        std, bw = mode_name, ""
    return " ".join(x for x in ((std if locked else ""), bw) if x)


def _source_view(state):
    """The state as the Lynx graphics should read it.

    Unchanged except in DVB-T/ATSC mode, where the HDHomeRun's figures
    are put under the shared names the bar, the chip and the corner
    boxes read. Without this they read the PICOTUNER's fields - its
    frequency, symbol rate, mode, MER and lock - over an HDHomeRun
    picture, because those are what "frequency", "mer" and "locked"
    hold. One translation, so all three agree and none can drift.
    """
    if state.get("mode") == "stream":
        # "locked" is the Picotuner's, which a stream does not use - it
        # plays with the tuner off. A stream on screen is the stream
        # received, as far as the graphics are concerned: without this
        # a stream never counted as a new station, so the Lynx Bar only
        # showed one if it happened to be up already.
        v = dict(state)
        v["locked"] = True
        # "codec" is the Picotuner's, from its last RF station: every
        # BATC stream came up as H265 (1 Dec 2026). A stream's own are
        # in the stream fields.
        v["codec"] = None
        v["audio_codec"] = None
        # Nor is any callsign a stream's: the Picotuner's and the
        # HDHomeRun's are their last stations', and the HDHomeRun's put
        # "VK3RTV2" over Rob VK3IE's VK3RGL-2 stream (3 Dec 2026). The
        # stream's own name is what names it.
        v.update({"callsign": "", "hdhr_callsign": "",
                  "callsign_name": "", "callsign_locator": ""})
        return v
    if state.get("mode") != "dvbt":
        v = dict(state)
        # The HDHomeRun's callsign belongs to DVB-T mode only; on an RF
        # receiver searching it stood in for the missing callsign.
        v["hdhr_callsign"] = ""
        # lynx_app.py keeps the name of the last stream played - and
        # choosing a Remote Rx plays one, named after it - long after
        # the stream has gone. Outside stream mode it names nothing on
        # screen, and as a fallback for the callsign it put "Lenham
        # Remote Rx" on a local tuner's searching box.
        v["stream_name"] = ""
        return v
    v = dict(state)
    locked = bool(state.get("dvbt_locked"))
    call = (state.get("hdhr_callsign") or "").strip()
    hz = state.get("hdhr_frequency_hz")
    try:
        mhz = float(hz) / 1e6 if hz else None
    except (TypeError, ValueError):
        mhz = None
    v.update({
        "locked": locked,
        # A broadcast multiplex has no callsign - lynx_app.py refuses to
        # call "BBC ONE Lon HD" one - so its service name stands in, as
        # it did in the old corner.
        # Only while locked: searching, the last channel's name would
        # describe a station that is not there.
        "callsign": call or ((state.get("hdhr_service_name") or "").strip()
                             if locked else ""),
        # The last stream's name - a Remote Rx's, say - is no fallback
        # for a DVB-T/ATSC callsign (1 Dec 2026: "Lenham" on an ATSC
        # tune with no signal).
        "stream_name": "",
        "hdhr_callsign": "",
        "callsign_name": (state.get("hdhr_callsign_name") or "") if call else "",
        "callsign_locator": (state.get("hdhr_callsign_locator") or "") if call else "",
        "frequency": mhz, "downlink_frequency": None,
        "sr_ks": None,
        # What it is locked to; searching, what it was tuned to - the
        # device's own lock mode reads "none" by then.
        "modcod": _dvbt_standard(
            (state.get("hdhr_lock_mode") if locked else "")
            or state.get("hdhr_tuned_mode")
            or state.get("hdhr_lock_mode"), locked) or None,
        "mer": None, "margin": None, "diversity_enabled": False,
        # The codecs come from what mpv is decoding, which the poll puts
        # in the stream fields for dvbt as well - and keeps from the last
        # source, so they count only while locked.
        "codec": None, "audio_codec": None,
        "stream_video_codec": state.get("stream_video_codec") if locked else "",
        "stream_audio_codec": state.get("stream_audio_codec") if locked else "",
        "dvbt_view": True,
    })
    return v


def _video_label(vin):
    """ "1080p50", "576i25", "2160p50": the incoming picture, the way
    the receiver page's IN badge and Lynx for Enigma2 and Apple TV write
    it. "" when nothing is being decoded."""
    if not isinstance(vin, dict):
        return ""
    try:
        h = int(vin.get("height") or 0)
    except (TypeError, ValueError):
        return ""
    if h <= 0:
        return ""
    label = "%d%s" % (h, "i" if vin.get("interlaced") else "p")
    try:
        fps = float(vin.get("fps") or 0)
    except (TypeError, ValueError):
        fps = 0
    if fps > 0:
        label += ("%d" % round(fps)) if abs(fps - round(fps)) < 0.01 \
            else ("%.2f" % fps)
    # No HDR mark: the receiver page's IN badge carries it, and on the
    # bar the four characters push the widest diversity row off the end.
    return label


def _codec_name(name):
    """mpv's video-format, as the bar writes codecs: HEVC is H265."""
    name = str(name or "").upper().replace(".", "")
    return {"HEVC": "H265", "AVC": "H264", "AVC1": "H264",
            "MPEG2VIDEO": "MPEG2"}.get(name, name)


def _bar_cells(state):
    """What goes in the bar, as (label, value, dim) tuples.

    Built from state rather than inline in the drawing code, so the
    layout code stays about layout and the preview harness can render
    every variant without a running receiver.

    Diversity keeps its split, as the corner OSD always has: two tuners
    means two columns, not an average. An average of two tuners is a
    number describing nothing. Each column carries that tuner's MER and
    margin as a pair, again following the corner OSD - four separate
    columns will not fit across the bar.
    """
    state = _source_view(state)
    locked = bool(state.get("locked"))
    cells = []
    if state.get("mode") == "stream":
        cells.append(("SOURCE", state.get("stream_name") or "stream", False))
        if state.get("stream_protocol"):
            cells.append(("LINK", str(state["stream_protocol"]).upper(), False))
        rate = state.get("stream_bitrate_kbps")
        if rate:
            cells.append(("RATE", "%.2f Mb/s" % (float(rate) / 1000.0), False))
    else:
        freq = _on_air_mhz(state)
        if freq:
            cells.append(("FREQUENCY", freq, not locked))
        sr = state.get("sr_ks")
        if sr:
            cells.append(("SYMBOL RATE",
                          "%s %s" % (sr, state.get("sr_units") or "kS/s"),
                          not locked))
        if state.get("modcod"):
            cells.append(("MODE", str(state["modcod"]), not locked))
        if state.get("dvbt_view") and locked:
            # The multiplex's rate - DVB-T has no symbol rate to show.
            try:
                bps = float(state.get("hdhr_bitrate_bps") or 0)
            except (TypeError, ValueError):
                bps = 0
            if bps > 0:
                cells.append(("RATE", "%.1f Mb/s" % (bps / 1e6), False))
    codec = state.get("codec") or state.get("stream_video_codec")
    # The incoming picture, asked for by Ian (1 Dec 2026), shares the
    # codec's column: "1080p50 H265". A column of its own does not fit
    # a diversity row. The audio codec gives way for it - the picture is
    # the thing being judged. Only while locked: mpv's last frame lingers
    # after a signal goes, and its size would describe a picture that is
    # no longer arriving.
    res = _video_label(state.get("video_in")) if locked else ""
    if res:
        # What mpv is actually decoding beats what anything announced.
        decoded = _codec_name((state.get("video_in") or {}).get("codec"))
        codec = decoded or codec
        cells.append(("VIDEO", ("%s %s" % (res, codec)) if codec else res,
                      False))
    elif codec:
        audio = state.get("audio_codec") or state.get("stream_audio_codec")
        cells.append(("CODEC", "%s/%s" % (codec, audio) if audio else str(codec),
                      not locked))

    if state.get("diversity_enabled"):
        # MER and margin together per tuner, which is how the corner
        # OSD has always written a diversity pair ("A: MER/D 23.4/17.0
        # dB"). Four separate columns would not fit, and dropping
        # margin - which is what this did at first - loses the single
        # most actionable number on the screen in the one mode where
        # there are two of it.
        #
        # The units live in the label rather than on each value. That
        # is not cosmetic: with " dB" on both numbers the row runs 11px
        # past the end of the bar and the gap between columns hits its
        # floor, so the whole row goes tight to buy nothing. In the
        # label it costs no width at all.
        for suffix, name in (("_a", "A   MER/D   dB"),
                             ("_b", "B   MER/D   dB")):
            mer = state.get("mer" + suffix)
            mar = state.get("margin" + suffix)
            up = bool(state.get("locked" + suffix))
            # No spaces around the slash: that is how the corner OSD
            # writes it, and at 29px each space costs 17px of column.
            # With them, a broadcast symbol rate in diversity leaves
            # under 2px of slack across the whole row.
            if mer and mar:
                value = "%.1f/%.1f" % (float(mer), float(mar))
            elif mer:
                value = "%.1f/\u2014" % float(mer)
            else:
                value = "\u2014"
            cells.append((name, value, not up))
    elif state.get("dvbt_view"):
        # SNQ and SEQ where an RF receiver has MER and margin: SNQ is
        # the demodulator's view before error correction, SEQ how well
        # the FEC is coping - it sits at 100 until it starts to struggle.
        for label, key in (("SNQ", "dvbt_snq"), ("SEQ", "dvbt_seq")):
            try:
                val = float(state.get(key))
            except (TypeError, ValueError):
                continue
            if locked:
                cells.append((label, "%.0f %%" % val, False))
    elif state.get("mer"):
        cells.append(("MER", "%.1f dB" % float(state["mer"]), not locked))
        if state.get("margin"):
            cells.append(("MARGIN", "%.1f dB" % float(state["margin"]),
                          not locked))
    return cells


CHIP_W, CHIP_H = 236, 100      # the callsign chip, bar and corner alike

# The Lynx graphics - bar, corner boxes, PPM, magic eye - are laid out
# in a fixed 1920 x 1080 space and scaled to the real screen. They used
# to be drawn in raw pixels, which on a 720p screen (G8KOE's) made them
# half as large again relative to the picture and pushed the Lynx Bar's
# columns off its right-hand end: MER ran into the magic eye and margin
# off the screen. On 1080p nothing changes; on 4K they stop being half
# size.
UI_W, UI_H = 1920.0, 1080.0
# How large the graphics are, as a share of their full layout size,
# chosen on a 4K screen and then adopted for 1080p too: 0.75 of the
# layout from 1080p upwards. Screens of 720 lines or fewer keep the
# full layout size, because they tend to be small physical screens
# where smaller graphics would stop being readable. In between, the
# share moves smoothly from one to the other, so no screen size sits
# on a jump.
UI_SIZE = 0.75
UI_FULL_SIZE_LINES = 720.0


def _ui_space(width, height):
    """(scale, virtual width, virtual height) for a real screen size.

    The scale is the screen's ratio to 1920 x 1080 times the share in
    UI_SIZE - so 0.75 on 1080p, 1.5 on 4K, and on 720p the full 0.667
    that fits the layout exactly.

    The SMALLER ratio, so the 1920-wide layout always fits across:
    a 16:9 screen gets exactly 1920 x 1080, a squarer one (4:3, 5:4)
    gets the full width and some extra height at the bottom - the bar
    and the meters follow the bottom edge, so they stay where they
    belong."""
    r = min(width / UI_W, height / UI_H)
    if r <= 0:
        return 1.0, float(width), float(height)
    lines = r * UI_H                    # the screen's size in 16:9 terms
    if lines <= UI_FULL_SIZE_LINES:
        share = 1.0
    elif lines >= UI_H:
        share = UI_SIZE
    else:
        t = (lines - UI_FULL_SIZE_LINES) / (UI_H - UI_FULL_SIZE_LINES)
        share = 1.0 + (UI_SIZE - 1.0) * t
    k = r * share
    return k, width / k, height / k
CORNER_MARGIN = 40              # from the screen edge; clear of overscan


def _on_air_mhz(state):
    """"438.021 MHz", or "" if unknown.

    The on-air frequency where a converter is in use, the tuner's own
    otherwise. The bar used to show the IF unconditionally, so a QO-100
    or up-converter setup put the wrong number on the screen; the old
    top-left corner already preferred the downlink and was right.
    """
    f = state.get("downlink_frequency") or state.get("frequency")
    try:
        return "%.3f MHz" % float(f) if f not in ("", None) else ""
    except (TypeError, ValueError):
        return ""


def _fit_name_loc(cr, name, loc, size, room):
    """"Name · LOCATOR", shortened to `room` by measurement. The NAME
    gives way, never the locator: a square is the thing you point an
    aerial at, and "Paddlesworth Remot..." with no locator after it is
    a name with the useful half gone."""
    name, loc = (name or "").strip(), (loc or "").strip()
    cr.set_font_size(size)

    def join(n):
        return " \u00b7 ".join(b for b in (n, loc) if b)

    text = join(name)
    if cr.text_extents(text).width <= room:
        return text
    while name:
        name = name[:-1].rstrip()
        text = join(name + "\u2026" if name else "")
        if cr.text_extents(text).width <= room:
            return text
    while text and cr.text_extents(text).width > room:
        text = text[:-1]
    return text


def render_callsign_chip(cr, ov, state, cx0, cy0, panel=True):
    """The navy callsign chip, CHIP_W x CHIP_H, top-left at (cx0, cy0).

    ONE function for the bar and the corner box, so the two can never
    drift apart - the corner box is meant to read as the bar's chip
    having been lifted off it, and a copy would stop meaning that the
    first time one of them was touched.

        G8YTZ
        Justin · JO01AJ      the station: QRZ name and its own square
        Lenham · JO01KG      where it was heard, in Pathfinder amber
    """
    state = _source_view(state)
    locked = bool(state.get("locked"))
    call = (state.get("callsign") or state.get("hdhr_callsign")
            or state.get("stream_name")
            or ("SEARCHING" if not locked else "\u2014"))
    # The navy panel belongs to the bar, where it marks the chip out
    # from the columns beside it. A corner box IS the chip, so there it
    # sits straight on the box's own tint - panel=False.
    if panel:
        cr.set_source_rgba(*ov.BAR_HEAD)
        ov._rounded_rect_path(cr, cx0, cy0, CHIP_W, CHIP_H, 13)
        cr.fill()
    cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL,
                        cairo.FONT_WEIGHT_BOLD)
    mid = cx0 + CHIP_W / 2.0
    room = CHIP_W - 18
    # A callsign fits at 34px. A DVB-T service name ("BBC ONE Lon HD")
    # often does not, so it is set smaller rather than cut off - and
    # cut only if even 20px will not hold it.
    call_sz = 34.0
    cr.set_font_size(call_sz)
    w = cr.text_extents(call).x_advance
    if w > room:
        call_sz = max(20.0, call_sz * room / w * 0.97)
        cr.set_font_size(call_sz)
        while len(call) > 1 and cr.text_extents(call).x_advance > room:
            call = call[:-1]
    ov.draw_text(cr, mid, cy0 + 36 - (34 - call_sz) / 3.0, call,
                 size=call_sz, align="center",
                 colour=ov.BAR_VALUE if locked else ov.BAR_DIM)
    station = _fit_name_loc(cr, state.get("callsign_name"),
                            state.get("callsign_locator"), 18, room)
    if station:
        ov.draw_text(cr, mid, cy0 + 64, station, size=18, align="center",
                     colour=ov.BAR_LABEL)
    if state.get("mode") == "stream":
        # A stream is not heard at a receiving site; it arrives over a
        # link. Saying the receiver's own site here would read as the
        # station having been received off air there.
        proto = str(state.get("stream_protocol") or "").upper()
        rx = _fit_name_loc(cr, (proto + " stream") if proto else "Stream",
                           "", 15, room)
    else:
        rx = _fit_name_loc(cr, state.get("rx_name"), state.get("rx_locator"),
                           15, room)
    if rx:
        ov.draw_text(cr, mid, cy0 + 89, rx, size=15, align="center",
                     colour=ov.BAR_RX)


def _lynx_box(cr, ov, x, y, w, h, radius=16):
    """The backing every Lynx box shares - the bar and both corner
    boxes - so they always agree: shadow, dark fill, edge.

    The fill is see-through (BAR_FILL), so the shadow is drawn only
    where it falls OUTSIDE the box. A whole shadow under a translucent
    fill shows through it as a darker offset patch, and the box reads
    as two-tone rather than as one pane of tinted glass.
    """
    # Both outlines into ONE path, then fill even-odd so only the strip
    # between them is painted. The box outline is captured and appended
    # rather than traced second, because _rounded_rect_path() starts
    # with new_path(): tracing it twice in a row keeps only the second
    # outline, and that filled the whole box with 45% black - on the
    # television, though not in a preview that used its own copy of
    # the helper.
    ov._rounded_rect_path(cr, x, y, w, h, radius)
    box = cr.copy_path()
    ov._rounded_rect_path(cr, x + 3, y + 5, w, h, radius)
    cr.append_path(box)
    cr.save()
    cr.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
    cr.set_source_rgba(0, 0, 0, 0.45)
    cr.fill()
    cr.restore()
    cr.set_source_rgba(*ov.BAR_FILL)
    ov._rounded_rect_path(cr, x, y, w, h, radius)
    cr.fill()
    cr.set_source_rgba(*ov.BAR_EDGE)
    cr.set_line_width(1.5)
    ov._rounded_rect_path(cr, x, y, w, h, radius)
    cr.stroke()


def _corner_numbers(state):
    """What the right-hand corner box says: (frequency, lines, dim).

    lines are (label, value, dim). One MER/D line for a single tuner;
    one per antenna, A and B, in diversity - a dead antenna keeps its
    line as a dimmed dash, because its absence is the information. A
    Knucker Remote has no MER or margin, so it gets the DVB-T figures
    the old corner showed for it instead.
    """
    locked = bool(state.get("locked"))

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    # Read through the view, so "locked" is the source's own: a stream
    # was dimmed by the Picotuner's lock, which is never set while a
    # stream plays (1 Dec 2026), and DVB-T by the wrong tuner's.
    state = _source_view(state)
    locked = bool(state.get("locked"))
    if state.get("dvbt_view"):
        # The frequency, then the standard and SNQ/SEQ - the pair that
        # sits where an RF receiver's MER/D does.
        lines = []
        if state.get("modcod"):
            lines.append(("MODE", str(state["modcod"]), not locked))
        snq, seq = num(state.get("dvbt_snq")), num(state.get("dvbt_seq"))
        if locked and snq is not None:
            lines.append(("SNQ/SEQ", "%.0f/%.0f %%" % (snq, seq or 0), False))
        return (_on_air_mhz(state) or "--", lines, not locked)

    if state.get("mode") == "stream":
        # A stream has no frequency and no MER. Its rate takes the
        # frequency's place, and the link and codecs - what the old
        # top-left corner showed for a stream - take the two lines.
        rate = num(state.get("stream_bitrate_kbps"))
        big = ("%.2f Mb/s" % (rate / 1000.0)) if rate else \
            (str(state.get("stream_protocol") or "STREAM").upper())
        lines = []
        if state.get("stream_protocol"):
            lines.append(("LINK", str(state["stream_protocol"]).upper(), False))
        codecs = [str(c).upper() for c in (state.get("stream_video_codec"),
                                           state.get("stream_audio_codec")) if c]
        if codecs:
            lines.append(("CODEC", "/".join(codecs), False))
        return (big, lines, not locked)

    lines = []
    if state.get("diversity_enabled"):
        for sfx, label in (("_a", "A"), ("_b", "B")):
            up = bool(state.get("locked" + sfx))
            mer, mar = num(state.get("mer" + sfx)), num(state.get("margin" + sfx))
            if up and mer is not None and mar is not None:
                lines.append((label, "%.1f/%.1f dB" % (mer, mar), False))
            elif up and mer is not None:
                lines.append((label, "%.1f dB" % mer, False))
            else:
                lines.append((label, "\u2014", True))
    else:
        mer, mar = num(state.get("mer")), num(state.get("margin"))
        if mer is not None and mar is not None:
            lines.append(("MER/D", "%.1f/%.1f dB" % (mer, mar), not locked))
        elif locked and state.get("dvbt_metrics"):
            for label, key, fmt in (("SNR", "dvbt_snr", "%.1f dB"),
                                    ("SNQ", "dvbt_snq", "%.0f%%")):
                v = num(state.get(key))
                if v is not None:
                    lines.append((label, fmt % v, False))
    return (_on_air_mhz(state) or "--", lines, not locked)


def render_corner_boxes(cr, width, height, state, ov):
    """The two top corners while the Lynx Bar is down: the bar's
    callsign chip top left, and a compact box top right with the
    frequency and MER/D, one line per antenna in diversity.

    Outside the overlay class for the same reason render_lynx_bar is:
    it can be rendered to a PNG and looked at before anyone walks next
    door to a television.
    """
    cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL,
                        cairo.FONT_WEIGHT_BOLD)
    # No padding and no navy panel: the box is exactly the chip's area,
    # so it takes no more of the picture than the text needs. The chip's
    # own text already sits 9px in from its edges.
    m = CORNER_MARGIN
    box_w = CHIP_W

    # Left: the chip's content, as it sits in the bar.
    _lynx_box(cr, ov, m, m, CHIP_W, CHIP_H, radius=13)
    render_callsign_chip(cr, ov, state, m, m, panel=False)

    # Right: the same size as the left, so the two corners read as a
    # matched pair. The content is centred in it: three lines use the
    # chip's own three baselines, so frequency sits level with the
    # callsign; fewer lines move down to the middle.
    freq, lines, dim = _corner_numbers(state)
    x = width - m - box_w
    _lynx_box(cr, ov, x, m, CHIP_W, CHIP_H, radius=13)
    cx0, cy0 = x, m
    mid = cx0 + CHIP_W / 2.0
    line_sz = 18
    if len(lines) >= 2:
        freq_y, line_ys = 36, (64, 89)
    elif lines:
        freq_y, line_ys = 44, (78,)
    else:
        freq_y, line_ys = 58, ()
    ov.draw_text(cr, mid, cy0 + freq_y, freq, size=26, align="center",
                 colour=ov.BAR_DIM if dim else ov.BAR_VALUE)
    lines = lines[:len(line_ys)]
    if not lines:
        return
    # One left edge for every line, set by the widest, so A and B read
    # as a column even when one of them is only a dash.
    # Smaller rather than over the edge: "MODE  DVB-T2 8 MHz" is wider
    # than any MER/D line, and a box is the chip's width, no more.
    while True:
        cr.set_font_size(line_sz)
        label_w = max(cr.text_extents(l + "  ").x_advance for l, _v, _d in lines)
        value_w = max(cr.text_extents(v).width for _l, v, _d in lines)
        if label_w + value_w <= CHIP_W - 18 or line_sz <= 12:
            break
        line_sz -= 1
    x0 = mid - (label_w + value_w) / 2.0
    for (label, value, ldim), ly in zip(lines, line_ys):
        ov.draw_text(cr, x0, cy0 + ly, label, size=line_sz, colour=ov.BAR_LABEL)
        ov.draw_text(cr, x0 + label_w, cy0 + ly, value, size=line_sz,
                     colour=ov.BAR_DIM if (dim or ldim) else ov.BAR_VALUE)

def render_lynx_bar(cr, width, height, state, progress, ov):
    """Draw the Lynx Bar at `progress` (0 hidden, 1 fully up).

    Outside the overlay class on purpose: it takes everything it needs
    as arguments, so it can be rendered to a PNG off-screen and LOOKED
    AT. A bar only ever seen on a television in another room, after a
    deploy, is a bar designed by guesswork.
    """
    # Its design width, centred - never stretched to fill a wider
    # screen. Stretched, its columns (whose gaps are capped, so a
    # sparse bar does not fling two cells to opposite edges) could not
    # follow, and on a 4K or ultrawide screen all the text bunched up
    # at the left-hand end.
    bar_w = max(420, min(width, UI_W) - 2 * ov.LYNX_BAR_SIDE_GAP)
    bar_h = ov.LYNX_BAR_HEIGHT
    x = (width - bar_w) / 2.0
    # Below the bottom edge at 0, in place at 1. The Apple TV's pops up
    # from off-screen rather than fading in on the spot, and the travel
    # is what makes it read as arriving.
    y_up = height - ov.LYNX_BAR_BOTTOM_GAP - bar_h
    y = y_up + (1.0 - progress) * (bar_h + ov.LYNX_BAR_BOTTOM_GAP)

    cr.push_group()

    _lynx_box(cr, ov, x, y, bar_w, bar_h, ov.LYNX_BAR_RADIUS)

    # The callsign in a navy chip at the left, echoing the panel
    # headers on the web pages: the one element that makes this read as
    # Lynx rather than as a generic infobar.
    chip_w, chip_m = 236, 14
    render_callsign_chip(cr, ov, state, x + chip_m, y + chip_m)

    # The rest as label-over-value columns: the pairing the web panels
    # use, turned on its side because a bar is wide and shallow.
    cells = _bar_cells(state)
    if cells:
        first = x + chip_m + chip_w + 32
        avail = (x + bar_w - 26) - first
        # MEASURED, not evenly stepped. Even steps put every column the
        # same distance apart regardless of how wide its contents are,
        # so "438.021 MHz" ran straight into the symbol rate beside it
        # while the right-hand end of the bar sat empty. Each column
        # gets the width of its widest line, and the slack is shared
        # out between them as equal gaps.
        natural = []
        for label, value, _dim in cells:
            cr.set_font_size(15)
            lw = cr.text_extents(label).width
            cr.set_font_size(29)
            vw = cr.text_extents(str(value)).width
            natural.append(max(lw, vw))
        total = sum(natural)
        gaps = max(1, len(cells) - 1)
        # A floor on the gap so columns never actually touch, even when
        # the contents are too wide for the bar; they are allowed to run
        # narrow rather than overlap, which at least stays readable.
        # Capped as well as floored. Without a cap, a searching tuner
        # with only two things to say put FREQUENCY against the left
        # edge and SYMBOL RATE against the right, with a yard of
        # nothing between them - which reads as a broken layout rather
        # than a quiet moment. Capped, sparse states group tidily to
        # the left and the bar simply has room to spare.
        gap = min(96.0, max(26.0, (avail - total) / gaps)) \
            if len(cells) > 1 else 0.0
        cx = first
        for (label, value, dim), w in zip(cells, natural):
            ov.draw_text(cr, cx, y + 52, label, size=15, colour=ov.BAR_LABEL)
            ov.draw_text(cr, cx, y + 92, str(value), size=29,
                         colour=ov.BAR_DIM if dim else ov.BAR_VALUE)
            cx += w + gap

    cr.pop_group_to_source()
    # Fades as it travels, so the first frames do not flash at full
    # strength while still half off-screen.
    cr.paint_with_alpha(0.25 + 0.75 * progress)



class LynxOverlay(Gtk.Window):
    def __init__(self):
        super().__init__()

        Gtk4LayerShell.init_for_window(self)
        Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.OVERLAY)
        for edge in (Gtk4LayerShell.Edge.TOP, Gtk4LayerShell.Edge.BOTTOM,
                     Gtk4LayerShell.Edge.LEFT, Gtk4LayerShell.Edge.RIGHT):
            Gtk4LayerShell.set_anchor(self, edge, True)
        Gtk4LayerShell.set_exclusive_zone(self, -1)
        Gtk4LayerShell.set_keyboard_mode(self, Gtk4LayerShell.KeyboardMode.NONE)

        self.set_decorated(False)
        # A vanished output closes a layer-shell window, which would
        # end the whole overlay - see patch_overlay_reattach.py.
        self.connect("close-request", self._on_close_request)

        css = Gtk.CssProvider()
        css.load_from_data(b"""
            window, drawingarea {
                background-color: transparent;
                background-image: none;
            }
        """)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        drawing_area = Gtk.DrawingArea()
        drawing_area.set_draw_func(self.on_draw)
        drawing_area.set_hexpand(True)
        drawing_area.set_vexpand(True)
        self.set_child(drawing_area)
        self.drawing_area = drawing_area

        self.logo_pixbuf = None
        logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lynx_logo_transparent.png")
        if not os.path.exists(logo_path):
            logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lynx_bg.png")
        if os.path.exists(logo_path):
            try:
                self.logo_pixbuf = GdkPixbuf.Pixbuf.new_from_file(logo_path)
            except Exception as e:
                print(f"Could not load logo: {e}")

        # See _find_switching_graphic() - entirely optional, so finding
        # nothing here is not an error, just a fall-through to the plain
        # "SWITCHING" caption. Re-checked periodically rather than only
        # here, so a card uploaded from the config page takes effect
        # without restarting the overlay.
        self.switching_pixbuf = None
        self._switching_pixbuf_path = None
        self._load_switching_graphic()

        GLib.timeout_add(100, self.tick)
        # Deliberately its own, much slower timer rather than anything
        # in tick()/on_draw(): those run ten times a second and must
        # never touch the filesystem. Two seconds is far more often than
        # anyone changes a test card and still costs only a stat().
        GLib.timeout_add(2000, self._switching_graphic_tick)

        self._pf_surface = None
        self._pf_surface_key = None
        self._pf_renderer = None

    def _on_close_request(self, *args):
        """Hide rather than close. gtk4-layer-shell closes the window
        when its output disappears (monitor switched to another input,
        or into standby); LynxOverlayApp re-shows it when a monitor
        comes back."""
        print("[overlay] output gone - hiding until a monitor returns", flush=True)
        self.set_visible(False)
        return True

    def tick(self):
        self.drawing_area.queue_draw()
        return True

    def _switching_graphic_tick(self):
        self._load_switching_graphic()
        return True

    def _load_switching_graphic(self):
        """Load the placeholder card, or reload it if the file on disk
        has changed since last time.

        Cheap enough to call repeatedly: it only touches the filesystem
        to resolve the path and read the mtime, and only decodes the
        image when one of those has actually changed.

        Reloading at all is what lets a card uploaded from the config
        page take effect without restarting the overlay.
        """
        path = _find_switching_graphic()
        if path is None:
            self.switching_pixbuf = None
            self._switching_pixbuf_path = None
            return
        try:
            key = (path, os.stat(path).st_mtime)
        except OSError:
            return
        if key == self._switching_pixbuf_path:
            return
        try:
            self.switching_pixbuf = GdkPixbuf.Pixbuf.new_from_file(path)
            self._switching_pixbuf_path = key
        except Exception as e:
            print(f"Could not load tri_watch switching graphic {path}: {e}")
            self.switching_pixbuf = None
            self._switching_pixbuf_path = key   # don't retry a bad file every poll

    def on_draw(self, area, cr, width, height):
        # Proof a real render actually happened, not just that tick()
        # requested one - see this file's own top-of-file comment for
        # the full incident this is fixed against, and heartbeat_writer()
        # below for why the actual file write happens on a completely
        # separate thread rather than here. This line is deliberately
        # as cheap as it can possibly be - a plain in-memory list
        # assignment, no syscall, no file I/O - so it can never itself
        # become a factor in main-thread timing, no matter how often
        # on_draw() runs or when.
        _overlay_last_render_time[0] = time.time()

        showing_map = False
        # One stat rather than an exists() followed by a getmtime(): the
        # marker's mtime IS the moment the switch began, because
        # start_transition_cover() creates the file before anything else
        # happens - before the old ffmpeg is killed, before the Picotuner
        # is retuned. Nothing has to be remembered between frames, and a
        # cover started mid-transition (overlay restarted, say) still
        # gets the right age rather than starting its clock over.
        try:
            transition_age = time.time() - os.stat(MPV_TRANSITION_MARKER).st_mtime
            # Capped rather than merely present - see COVER_MAX_SECS. A
            # cover nobody ever lowers stops being honoured here, so the
            # screen recovers on its own instead of staying covered for
            # ever after a transmission that had nothing following it.
            mpv_transitioning = transition_age < _cover_max_secs()
        except OSError:
            transition_age = 0.0
            mpv_transitioning = False
        # The registry answers this when it is being published, and
        # the old logic runs when it is not - so the two can be
        # compared on air by changing one line of config.
        #
        # What the old logic was: three sources enumerated, each with
        # its own clause, and a fourth waiting to be written for
        # ATSC 3.0. Every clause here was added after something was
        # visibly wrong on screen - the dvbt one after the logo screen
        # covered live video while mpv decoded away underneath.
        _reg = state["sources_showing_picture"]
        if _reg is not None:
            genuinely_locked = bool(_reg)
        else:
            genuinely_locked = ((state["locked"] and state["mpv_running_for_rf"])
                                or state["mode"] == "stream"
                                or (state["mode"] == "dvbt" and state["dvbt_locked"]))
        showing_picture = genuinely_locked and not mpv_transitioning

        # Auto-Squeak is drawn BEFORE the showing_picture branch and
        # over the top of live video, which is the one place it differs
        # from Pathfinder.
        #
        # Pathfinder deliberately never covers a picture: it appears
        # only once a station has stopped, so there is nothing
        # underneath worth protecting. Auto-Squeak is the opposite - the
        # results are wanted DURING the transmission, in the gap between
        # passes, precisely so an adjustment can be made and the next
        # pass seen. Waiting for the signal to drop would defeat the
        # purpose, and what it covers is a test card rather than
        # anything anyone wants to watch.
        #
        # Where both fall due, Auto-Squeak goes first and Pathfinder
        # QUEUES behind it rather than being suppressed - the waiting
        # is done in lynx_app.py, which holds the Pathfinder card back
        # until the squeak measurement has finished and its card has
        # cleared, so the map still gets its full display window
        # afterwards. This priority is only the last line of defence
        # for the case where the two somehow overlap anyway; it decides
        # which is drawn, never whether the other happens at all.
        showing_squeak = self.draw_squeak(cr, width, height)
        if showing_squeak:
            showing_map = True          # suppress the corner OSD zones too
        elif not showing_picture:
            # In tri_watch, a source switch produces exactly this state -
            # tuner locked, mpv restarting, no picture yet - and it is
            # entirely normal rather than a fault. Showing "RECONNECTING"
            # for it implies something has gone wrong when nothing has,
            # so tri_watch gets a cover instead: a cut, which is what it
            # actually is.
            #
            # The word is kept for the single-source case, where this
            # state does mean a decoder or freeze recovery is underway
            # and saying so is useful.
            #
            # Deliberately NOT gated on genuinely_locked, which it was
            # originally and which made this fire in one direction only.
            # Switching TO a stream sets mode="stream" immediately, so
            # genuinely_locked was true and the cover appeared. Switching
            # TO RF sets mode="rf" while mpv_running_for_rf is still
            # false (mpv is being restarted - that is the whole point of
            # the transition), so genuinely_locked was false, this branch
            # was skipped entirely, and the switch fell through to the
            # idle screen below - logo, no cover, no caption. Confirmed
            # live: stream-to-RF showed a blank page where RF-to-stream
            # showed the cover correctly.
            #
            # The marker file alone is the right test. It exists only
            # between start_transition_cover() and end_transition_cover(),
            # so its presence already means a real, bounded transition is
            # underway; what the tuner happens to be doing partway
            # through one does not change what should be on screen.
            # NOT gated on tri_watch. The cover exists because mpv
            # holds its last frame when a source changes, which is true
            # whatever is doing the changing - and gated that way, a
            # receiver with tri_watch off never got one at all.
            # Confirmed live: tuning DVB-T2 left the previous source on
            # screen for the whole attempt, which reads as the tune
            # having done nothing.
            if mpv_transitioning:
                # Fill the gap with something to look at rather than a
                # plain caption, where there's something valid to show.
                #
                # Pathfinder is tried IMMEDIATELY, with no delay applied
                # here at all. It already has its own, measured from the
                # moment the station stopped rather than from the moment
                # the switch began, and enforced in get_card() before the
                # card is ever sent. Gating it again on the cover's age
                # applies the same wait twice, to a card that has already
                # served it - and confirmed live as a real fault: the map
                # appeared on the idle screen when the contact ended,
                # then vanished into black the instant the cover went up,
                # then came back a couple of seconds later. One cover
                # throughout, one card, taken off the screen in the
                # middle for no reason. If Pathfinder says a card is due,
                # it is due, and a cover starting underneath it changes
                # nothing about that.
                #
                # The placeholder is different: it has no timer of its
                # own, so the delay is applied to it here. Same reason
                # Pathfinder has one - a signal that drops for a moment
                # may be a fade rather than an ending, and throwing a
                # full-screen card up over it is a worse mistake than
                # showing nothing for a second or two. The arbitrator's
                # own lock_confirm_seconds already declines to switch on
                # a brief drop; the placeholder has no business being
                # quicker to draw a conclusion than the thing that
                # decides.
                #
                # draw_pathfinder() decides for itself whether it has
                # anything, so nothing here needs to know about QRZ at
                # all. The placeholder follows where it declines (a
                # stream-only transition, or an RF station with no QRZ
                # result), and the caption remains the last resort for
                # when no placeholder image has been supplied.
                showing_map = self.draw_pathfinder(cr, width, height)
                # The placeholder switch off: no card and no caption, only
                # the plain black cover (Justin, 2 Nov 2026).
                placeholder = state.get("pathfinder_placeholder", True)
                if not showing_map and placeholder and \
                        transition_age >= state["pathfinder_delay_secs"]:
                    showing_map = self.draw_switching_graphic(cr, width, height)
                if not showing_map:
                    cr.set_source_rgba(0, 0, 0, 1.0)
                    cr.set_operator(cairo.OPERATOR_SOURCE)
                    cr.paint()
                    cr.set_operator(cairo.OPERATOR_OVER)
                    # Only once the delay has passed and nothing else
                    # drew. During the delay the screen stays plain black
                    # and says nothing, which is the point: a fade that
                    # recovers should leave no trace of having been
                    # noticed.
                    #
                    # Smaller and quieter than RECONNECTING: this is a normal
                    # source change, not a fault, and the wording should not
                    # suggest otherwise. Sized so it reads as a caption rather
                    # than an alarm.
                    if placeholder and transition_age >= state["pathfinder_delay_secs"]:
                        self.draw_text(cr, width / 2, height / 2, "SWITCHING",
                                       size=32, align="center")
                # Suppress the corner OSD zones for the WHOLE cover, not
                # just the part of it where a card happens to be drawn.
                # They were previously left on during the delay, and the
                # result was reported as a distinct screen in its own
                # right - "showing RF not locked" - when it was really
                # this same cover with the frequency block, SEARCHING
                # flag and magic eye still painted over the top of it.
                #
                # Nothing they report means anything mid-switch: the old
                # source has gone and the new one has not arrived, so
                # SEARCHING is true but irrelevant and the frequency is
                # whatever is being left behind. The cover exists to say
                # "wait", and the OSD contradicted it.
                showing_map = True
            elif mpv_transitioning and genuinely_locked:
                # mpv is being restarted (decoder/freeze recovery)
                # while the tuner itself remains genuinely locked - a
                # plain black slide reads as a brief, minor interruption
                # rather than the full logo screen reappearing, which
                # looks like a fresh "searching" state starting over.
                cr.set_source_rgba(0, 0, 0, 1.0)
                cr.set_operator(cairo.OPERATOR_SOURCE)
                cr.paint()
                cr.set_operator(cairo.OPERATOR_OVER)
                self.draw_text(cr, width / 2, height / 2, "RECONNECTING", size=48, align="center")
            else:
                cr.set_source_rgba(0.04, 0.04, 0.08, 1.0)
                cr.set_operator(cairo.OPERATOR_SOURCE)
                cr.paint()
                cr.set_operator(cairo.OPERATOR_OVER)
                # The end-of-contact map replaces the logo screen when
                # one is due; if it declines to draw (no card, no site
                # locator, render failure) the logo appears as normal.
                showing_map = self.draw_pathfinder(cr, width, height)
                if not showing_map:
                    if self.logo_pixbuf:
                        self.draw_centered_logo(cr, width, height)
        else:
            cr.set_source_rgba(0, 0, 0, 0)
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.paint()
            cr.set_operator(cairo.OPERATOR_OVER)

        cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)

        # The end-of-contact map is a full-screen card with its own
        # header and data strip, so the normal corner-anchored OSD zones
        # are suppressed while it is up - otherwise the frequency block,
        # SEARCHING flag, PPM and magic eye all land straight on top of
        # it. They are meaningless at that moment anyway: the contact is
        # over and the tuner is back to searching.
        # Logged whenever what the overlay decides to show changes, so a
        # missing OSD can be traced to its cause (10 Nov 2026: the orange
        # status went missing on a ROCK 5C for half a minute at a time).
        _why = (state["mode"], bool(state.get("locked")), bool(state["mpv_running_for_rf"]),
                _reg, mpv_transitioning, showing_picture, bool(showing_squeak), bool(showing_map))
        if _why != getattr(self, "_last_why", None):
            self._last_why = _why
            print(time.strftime("%H:%M:%S") +
                  " [overlay] mode=%s locked=%s mpv=%s registry=%s cover=%s picture=%s squeak=%s "
                  "osd_hidden=%s" % _why + (f" cover_age={transition_age:.1f}s" if mpv_transitioning else ""),
                  flush=True)

        # The Lynx Bar stands in for the TEXT zones while it is up, and
        # only for those. The PPM meter and the magic eye are
        # continuous instruments - watching them is the whole point -
        # so they are never suppressed, and the bar is sized to span
        # the gap between them rather than cover them.
        # Moved here from the old DVB-T corner drawing, which set it as a
        # side effect: mpv IS playing an HDHomeRun source. Here it is set
        # whatever the corners draw - and whether the display is hidden,
        # which since the Screen timeout meant that code did not run.
        if state.get("mode") == "dvbt":
            state["mpv_running_for_rf"] = True
        self.apply_lynx_bar_command()
        self.apply_osd_command()
        self.update_lynx_bar()
        self.update_osd()
        bar_up = False
        if not showing_map:
            # The Lynx graphics draw in the 1920 x 1080 layout space,
            # scaled to the real screen - see _ui_space(). The old text
            # corners for DVB-T2 and streams are left exactly as they
            # were, in real pixels.
            k, vw, vh = _ui_space(width, height)
            cr.save()
            cr.scale(k, k)
            bar_up = self.draw_lynx_bar(cr, vw, vh)
            cr.restore()
            # The rest of the display fades as ONE layer, drawn into a
            # group and painted at its alpha, so the corners, the PPM
            # and the eye go together rather than each at its own rate.
            osd = self._osd_alpha()
            if osd > 0.001:
                faded = osd < 0.999
                if faded:
                    cr.push_group()
                if not bar_up:
                    if self._corner_boxes_apply():
                        cr.save()
                        cr.scale(k, k)
                        render_corner_boxes(cr, vw, vh, state, self)
                        cr.restore()
                    else:
                        self.draw_top_right(cr, width, height)
                        self.draw_top_left(cr, width, height)
                cr.save()
                cr.scale(k, k)
                self.draw_bottom_left(cr, vw, vh)
                self.draw_bottom_right(cr, vw, vh)
                cr.restore()
                if faded:
                    cr.pop_group_to_source()
                    cr.paint_with_alpha(osd)
        # The tri_watch bubble is NOT suppressed - someone waiting to
        # get in matters more than finishing the card, and it is drawn
        # over the middle-right where the card has no text of its own.
        self.draw_waiting_bubble(cr, width, height)

    # ── The Lynx Bar ────────────────────────────────────────────
    #
    # A bar along the bottom, after Enigma2's infobar and the Apple
    # TV's: it pops up from below the bottom edge when a new
    # transmission starts, holds for a configurable while, and slides
    # back down.
    #
    # It takes the place of the TEXT zones, not of the meters. The PPM
    # meter and the magic eye stay exactly where they are in the bottom
    # corners, and the bar spans the gap between them. They are
    # continuous instruments and watching them is the point; the text
    # is reference information that has only ever been on screen
    # permanently for want of anywhere better to put it.
    #
    # Drawn to the family look rather than invented: the deep navy and
    # slate of the web panels, muted blue-grey labels over green
    # monospace values, which is what every other Lynx surface does.

    LYNX_BAR_SLIDE_SECS = 0.42      # the Apple TV's is quick; slower reads as sluggish
    # With the bar set to Off it never rises on its own, but the button
    # still brings it up - for this long, so it never sticks.
    LYNX_BAR_ON_DEMAND_SECS = 15.0
    # The on-screen display (corner boxes, PPM, magic eye) fades rather
    # than slides: it is spread over the whole picture, and a fade is
    # the one motion that reads the same in every corner at once.
    LYNX_OSD_FADE_SECS = 0.6
    LYNX_OSD_ON_DEMAND_SECS = 15.0
    LYNX_BAR_HEIGHT = 128
    LYNX_BAR_BOTTOM_GAP = 38        # clear of the screen edge when up
    LYNX_BAR_SIDE_GAP = 208         # clear of the PPM meter and the magic eye
    LYNX_BAR_RADIUS = 20

    # The family palette, taken from the web panels.
    # 50% opaque (was 93%): a tint rather than a panel, so the bar and
    # the boxes sit over the picture instead of covering it. Readability
    # comes from the text's own drop shadow, not from the fill. The navy
    # callsign chip stays nearly solid - it carries the text that
    # matters most, and it is what makes the family read as Lynx.
    BAR_FILL = (0.047, 0.078, 0.145, 0.50)      # panel body navy
    BAR_HEAD = (0.059, 0.204, 0.376, 0.96)      # #0f3460
    BAR_EDGE = (0.227, 0.290, 0.388, 0.85)      # #3a4a63
    BAR_LABEL = (0.659, 0.710, 0.780)           # #a8b5c7
    BAR_VALUE = (0.0, 1.0, 0.25)                # the overlay's green
    BAR_DIM = (0.45, 0.52, 0.60)                # a tuner with no lock
    BAR_RX = (1.000, 0.647, 0.157)              # Pathfinder's receiving-site amber

    def _bar_hold_secs(self):
        """How long it stays up once risen. 0 means permanently, which
        is a fair choice for somebody watching a repeater's input
        rather than a programme. Negative means Off: it never rises on
        its own, for somebody who wants a clean picture at home."""
        try:
            v = float(state.get("lynx_bar_secs", 15))
        except (TypeError, ValueError):
            return 15.0
        if v != v:                      # NaN
            return 15.0
        return -1.0 if v < 0 else v

    def _bar_progress(self):
        """0 hidden, 1 fully up. Eased, so it does not arrive with a
        jolt, which is what makes a slide look cheap."""
        shown = getattr(self, "_bar_shown_at", None)
        if shown is None:
            return 0.0
        now = time.monotonic()
        age = now - shown
        if age < 0:
            return 0.0
        rise = min(1.0, age / self.LYNX_BAR_SLIDE_SECS)
        hide_at = getattr(self, "_bar_hide_at", None)
        hold = self._bar_hold_secs()
        if hold < 0:
            # Off, but brought up by hand: a fixed stay, never "for ever".
            hold = self.LYNX_BAR_ON_DEMAND_SECS
        if hide_at is not None:
            # Sent away by hand. Beats the auto-hide, including "keep it
            # up" - somebody pressing the button has said what they want
            # more recently than the settings page did.
            fall = 1.0 - max(0.0, min(1.0,
                                      (now - hide_at) / self.LYNX_BAR_SLIDE_SECS))
        elif hold <= 0 or getattr(self, "_bar_waiting", False):
            fall = 1.0                      # kept up: never falls on its own
        else:
            falling = age - (self.LYNX_BAR_SLIDE_SECS + hold)
            fall = 1.0 - max(0.0, min(1.0, falling / self.LYNX_BAR_SLIDE_SECS))
        if fall <= 0.0:
            self._bar_shown_at = None       # finished; stop drawing it
            self._bar_hide_at = None
            return 0.0
        t = min(rise, fall)
        return t * t * (3.0 - 2.0 * t)      # smoothstep

    def _bar_trigger_signature(self):
        """What counts as "something new to show".

        A different source chosen - a tune, a stream, a Remote Rx -
        locked or not, so the bar says SEARCHING straight away; then a
        lock arriving, or the callsign changing under one. A signal
        dropping and coming back on the same source does not count.
        """
        v = _source_view(state)
        mode = v.get("mode", "rf")
        if mode not in ("rf", "stream", "dvbt"):
            return None                 # idle: nothing chosen
        # Which source is chosen: a new one raises the bar whether or
        # not anything is received yet, so a tune always says so -
        # "SEARCHING" until a station arrives, then the station.
        # The DVB-T channel counts, being exactly what was tuned; the
        # Picotuner's frequency does not, because it is the measured
        # carrier and moves under a lock.
        if mode == "stream":
            source = ("stream", v.get("stream_name"))
        elif mode == "dvbt":
            source = ("dvbt", v.get("hdhr_frequency_hz"))
        else:
            source = ("rf", v.get("active_receiver"))
        if not v.get("locked"):
            return (source, None)
        return (source, v.get("callsign") or v.get("hdhr_callsign")
                or v.get("stream_name") or "?")

    @staticmethod
    def _is_news(last, sig):
        """Between two trigger signatures: a new source, or a station
        arriving on this one. NOT the station going - a fade is not
        news, and popping up to say SEARCHING through every dropout
        would be an irritation."""
        if sig is None or sig == last:
            return False
        source, station = sig
        return (last is None or last[0] != source
                or (station is not None and station != last[1]))

    def update_lynx_bar(self):
        """Once per tick, before drawing. Raises the bar when a new
        transmission appears."""
        sig = self._bar_trigger_signature()
        last = getattr(self, "_bar_last_sig", None)
        self._bar_last_sig = sig
        hold = self._bar_hold_secs()
        news = self._is_news(last, sig)
        if news:
            self._bar_put_away = False
        # Nothing received - the idle screen. Justin, 1 Dec 2026: the
        # bar stays up there, whatever its timeout, until a signal
        # arrives; the timeout then runs from the arrival.
        self._bar_waiting = (sig is None or sig[1] is None) and hold >= 0
        # Off means off: a new station is noted but raises nothing.
        if hold < 0:
            return
        if news or (self._bar_waiting
                    and not getattr(self, "_bar_put_away", False)
                    and getattr(self, "_bar_shown_at", None) is None):
            self._raise_bar()

    def _raise_bar(self):
        """Up, with its timeout starting now. Already fully up, it stays
        put rather than dropping to slide in again."""
        now = time.monotonic()
        if (getattr(self, "_bar_shown_at", None) is not None
                and getattr(self, "_bar_hide_at", None) is None
                and now - self._bar_shown_at >= self.LYNX_BAR_SLIDE_SECS):
            now -= self.LYNX_BAR_SLIDE_SECS
        self._bar_shown_at = now
        self._bar_hide_at = None

    # ── The on-screen display: its own timeout ─────────────────
    #
    # Everything that stays on the picture while the bar is down: the
    # corner boxes (or the old text corners for DVB-T2 and streams),
    # the PPM meter and the magic eye. Its own setting, separate from
    # the bar's, because they answer different questions: the bar is
    # "who's this?", the rest is the instruments - and at home, as
    # G8KOE put it, all of it can get between you and the station.
    #
    #   0   Always (the default - nobody's screen changes unasked)
    #   N   fade out N seconds after a new station or a button press
    #  -1   Off: a clean picture, until the button asks for it

    def _osd_hold_secs(self):
        try:
            v = float(state.get("osd_secs", 0))
        except (TypeError, ValueError):
            return 0.0
        if v != v:                      # NaN
            return 0.0
        return -1.0 if v < 0 else v

    def _osd_alpha(self):
        """0 gone, 1 fully there; eased either way."""
        now = time.monotonic()
        fade = self.LYNX_OSD_FADE_SECS
        hold = self._osd_hold_secs()
        shown = getattr(self, "_osd_shown_at", None)
        hide_at = getattr(self, "_osd_hide_at", None)
        if hide_at is not None:
            a = 1.0 - (now - hide_at) / fade
            if a <= 0.0:
                self._osd_hide_at = None
                self._osd_shown_at = None
                self._osd_dismissed = True
                return 0.0
            a = min(1.0, a)
            return a * a * (3.0 - 2.0 * a)
        if shown is None:
            # Never shown, or its time ran out. On "Always" that is the
            # resting state, so it is up - unless sent away by hand.
            if hold == 0 and not getattr(self, "_osd_dismissed", False):
                return 1.0
            return 0.0
        age = max(0.0, now - shown)
        rise = min(1.0, age / fade)
        if hold == 0:
            fall = 1.0
        else:
            stay = hold if hold > 0 else self.LYNX_OSD_ON_DEMAND_SECS
            fall = 1.0 - max(0.0, min(1.0, (age - fade - stay) / fade))
            if fall <= 0.0:
                self._osd_shown_at = None
                self._osd_dismissed = True
                return 0.0
        t = min(rise, fall)
        return t * t * (3.0 - 2.0 * t)

    def show_osd(self):
        """Bring it up, or restart its timer if it is already up -
        without dipping first, which would read as a flicker."""
        now = time.monotonic()
        # Where it is NOW, fading or not: caught half-way out, it comes
        # back from half-way rather than snapping to nothing first.
        current = self._osd_alpha()
        self._osd_hide_at = None
        self._osd_dismissed = False
        # Start the rise from where it already is.
        self._osd_shown_at = now - self.LYNX_OSD_FADE_SECS * current

    def hide_osd(self):
        a = self._osd_alpha()
        if a <= 0.0 or getattr(self, "_osd_hide_at", None) is not None:
            self._osd_dismissed = True
            return
        # Fade from where it is, not from full.
        self._osd_hide_at = time.monotonic() - self.LYNX_OSD_FADE_SECS * (1.0 - a)

    def toggle_osd(self):
        up = (self._osd_alpha() > 0.001
              and getattr(self, "_osd_hide_at", None) is None)
        if up:
            self.hide_osd()
        else:
            self.show_osd()

    def update_osd(self):
        """A new station brings the display back - unless it is Off,
        which means a clean picture until somebody asks."""
        sig = self._bar_trigger_signature()
        last = getattr(self, "_osd_last_sig", None)
        self._osd_last_sig = sig
        if self._is_news(last, sig) and self._osd_hold_secs() >= 0:
            self.show_osd()

    def apply_osd_command(self):
        """The Screen button, by the same token scheme as the bar's."""
        cmd = state.get("osd_cmd") or {}
        token = cmd.get("token")
        if token is None or token == getattr(self, "_osd_cmd_token", None):
            return
        seen_before = hasattr(self, "_osd_cmd_token")
        self._osd_cmd_token = token
        if not seen_before:
            return
        {"show": self.show_osd, "hide": self.hide_osd}.get(
            cmd.get("action"), self.toggle_osd)()

    def _corner_boxes_apply(self):
        """Whether the top corners are the Lynx boxes or the old text.

        The boxes for an RF receiver - local, diversity or Remote -
        for idle, for a stream (rate, link and codecs) and for DVB-T
        and ATSC from the HDHomeRun (frequency, standard, SNQ/SEQ). The
        old text still for an offline Picotuner and Tri-Watch's
        two-receiver searching state, each of which has a layout there
        the boxes do not carry.
        """
        if state.get("tri_watch_show_searching_rx2"):
            return False
        mode = state.get("mode")
        # A stream needs no tuner, so it gets the boxes whatever the
        # Picotuner is doing. Idle - nothing tuned yet - gets them over
        # the logo screen, the same as an RF receiver searching.
        if mode in ("stream", "dvbt"):
            return True             # neither needs the Picotuner
        return mode in ("rf", "idle") and bool(state.get("online"))

    def show_lynx_bar(self):
        """Bring it up on demand: the button on the receiver page."""
        self._bar_put_away = False
        self._bar_shown_at = time.monotonic()
        self._bar_hide_at = None

    def hide_lynx_bar(self):
        """Send it away now, sliding rather than vanishing - the same
        motion in reverse, so it reads as being dismissed rather than
        as a glitch."""
        # Put away by hand on the idle screen, it stays away until
        # something new arrives rather than bouncing straight back.
        self._bar_put_away = True
        if getattr(self, "_bar_shown_at", None) is not None:
            self._bar_hide_at = time.monotonic()

    def toggle_lynx_bar(self):
        """What the button does. Up and staying up means put it away;
        anything else means bring it up."""
        up = (self._bar_progress() > 0.001
              and getattr(self, "_bar_hide_at", None) is None)
        if up:
            self.hide_lynx_bar()
        else:
            self.show_lynx_bar()

    def apply_lynx_bar_command(self):
        """The receiver page has no way to reach this process, so a
        press is left in the status payload as a token and picked up on
        the next poll. Acting on the TOKEN rather than on a flag means a
        press is never missed and never repeated."""
        cmd = state.get("lynx_bar_cmd") or {}
        token = cmd.get("token")
        if token is None or token == getattr(self, "_bar_cmd_token", None):
            return
        seen_before = hasattr(self, "_bar_cmd_token")
        self._bar_cmd_token = token
        # The first poll after the overlay starts carries whatever token
        # the receiver already had. Acting on that would pop the bar up
        # every time the overlay restarted, for a button nobody pressed.
        if not seen_before:
            return
        {"show": self.show_lynx_bar, "hide": self.hide_lynx_bar}.get(
            cmd.get("action"), self.toggle_lynx_bar)()

    def draw_lynx_bar(self, cr, width, height):
        """True if it drew, so the caller knows to suppress the text
        zones it stands in for."""
        p = self._bar_progress()
        if p <= 0.001:
            return False
        render_lynx_bar(cr, width, height, state, p, self)
        return True

    def draw_text(self, cr, x, y, text, size=30, align="left", colour=(0.0, 1.0, 0.25)):
        cr.set_font_size(size)
        extents = cr.text_extents(text)
        if align == "right":
            x = x - extents.width
        elif align == "center":
            x = x - extents.width / 2
        cr.set_source_rgba(0, 0, 0, 0.75)
        cr.move_to(x + 2, y + 2)
        cr.show_text(text)
        cr.set_source_rgba(*colour, 0.95)
        cr.move_to(x, y)
        cr.show_text(text)
        cr.new_path()  # show_text() advances the current point rather than clearing it (unlike fill()) - without this, whatever draws next inherits a stray point and gets an unintended connector line on its first arc()/line_to()

    def _wrap_text(self, cr, text, max_width):
        """Balanced word-wrap: rather than greedily filling each line
        all the way to max_width (which can leave an awkward, near-
        empty final line, e.g. a single word by itself), finds the
        narrowest width that still only needs as many lines as filling
        to the true max_width would - a standard technique for more
        evenly-distributed line lengths. Assumes the font/size are
        already set on cr before calling."""
        words = text.split()
        if not words:
            return []

        def wrap_at(width):
            lines = []
            current = ""
            for word in words:
                candidate = (current + " " + word).strip()
                if cr.text_extents(candidate).width <= width or not current:
                    current = candidate
                else:
                    lines.append(current)
                    current = word
            if current:
                lines.append(current)
            return lines

        lines_at_max = wrap_at(max_width)
        if len(lines_at_max) <= 1:
            return lines_at_max

        target_line_count = len(lines_at_max)
        lo = max(cr.text_extents(w).width for w in words)  # can't go narrower than the single widest word
        hi = max_width
        for _ in range(20):  # plenty of precision for pixel-level text
            mid = (lo + hi) / 2
            if len(wrap_at(mid)) <= target_line_count:
                hi = mid
            else:
                lo = mid
        return wrap_at(hi)

    def _rounded_rect_path(self, cr, x, y, w, h, r):
        """Traces a rounded-rectangle path on cr - does not fill/stroke
        itself, so the caller can do either (or both, for a border)."""
        cr.new_path()
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.arc(x + w - r, y + r, r, 3 * math.pi / 2, 2 * math.pi)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.close_path()

    def draw_squeak(self, cr, width, height):
        """Auto-Squeak results card - full screen, drawn over whatever
        is on air.

        Cached on the measurement timestamp like Pathfinder's, because
        rendering the response plot takes long enough that repeating it
        every frame would be wasteful on a Pi that may also be encoding
        a stream."""
        card = state.get("squeak")
        if not card:
            self._sq_surface = None
            self._sq_key = None
            return False
        key = (card.get('measured_at'), int(width), int(height))
        if key != getattr(self, '_sq_key', None):
            try:
                import lynx_squeak
                self._sq_surface = lynx_squeak.render_card(
                    card, int(width), int(height),
                    seq_name=card.get('seq_name', ''),
                    duration_s=card.get('duration_s'))
            except Exception as e:
                print(f"[overlay] Auto-Squeak render failed: {e}")
                self._sq_surface = None
            self._sq_key = key
        if not self._sq_surface:
            return False
        # SOURCE rather than OVER: this replaces the frame outright,
        # including where live video would otherwise show through the
        # transparent overlay. With OVER, anything left in the surface
        # from the previous frame could remain visible around the card.
        cr.set_source_surface(self._sq_surface, 0, 0)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        return True

    def draw_pathfinder(self, cr, width, height):
        """End-of-contact card - full screen, drawn INSTEAD of the idle
        logo rather than over the top of live video.

        The card only ever appears once a station has stopped
        transmitting, so there is no picture underneath worth
        protecting, and using the whole frame lets the map be read at a
        glance from across a room.

        Rendering takes a few tenths of a second, so the surface is
        built once when the card first appears and cached for the rest
        of its display window - redrawing identical geography 60 times a
        second would be pointless work on a Pi that may also be decoding
        video for the web stream.
        """
        card = state.get("pathfinder")
        if not card:
            self._pf_surface = None
            self._pf_surface_key = None
            return False

        home = state.get("site_locator") or ""
        if not home:
            return False

        key = (card.get('callsign'), card.get('locator'),
               card.get('unlocked_at'), int(width), int(height),
               tuple(sorted((x or {}).get('locator', '')
                            for x in (card.get('heard_by') or []))))
        if key != getattr(self, '_pf_surface_key', None):
            if getattr(self, '_pf_renderer', None) is None or \
                    self._pf_renderer.home_locator != home.upper():
                self._pf_renderer = lynx_map.MapRenderer(home)
            try:
                self._pf_surface = self._pf_renderer.render(
                    int(width), int(height),
                    card.get('callsign', ''), card.get('locator', ''),
                    name=card.get('name'), mer=card.get('mer'),
                    modcod=card.get('modcod'),
                    symbol_rate=card.get('symbol_rate'),
                    frequency=card.get('frequency'),
                    site_name=state.get("site_location") or "",
                    via_qo100=bool(card.get('via_qo100')),
                    heard_by=card.get('heard_by'))
            except Exception as e:
                # A map that will not draw must never take the OSD down -
                # fall back silently to the normal idle screen.
                print(f"[overlay] station map render failed: {e}")
                self._pf_surface = None
            self._pf_surface_key = key

        if self._pf_surface is None:
            return False

        cr.set_source_surface(self._pf_surface, 0, 0)
        cr.paint()
        return True

    def draw_switching_graphic(self, cr, width, height):
        """tri_watch source-switch placeholder - full-frame, drawn only
        when draw_pathfinder() has already declined (nothing to show).
        See TRI_WATCH_SWITCHING_GRAPHIC_PATH's own comment for what this
        is and why it's optional.

        Unlike draw_centered_logo() this scales to fill the frame
        exactly rather than fitting within it - the asset is built to
        the video frame size for precisely that reason, so there is no
        letterboxing to avoid and no aspect ratio to preserve against a
        differently-shaped source.
        """
        pb = self.switching_pixbuf
        if pb is None:
            return False
        pw, ph = pb.get_width(), pb.get_height()
        if not pw or not ph:
            return False

        cr.save()
        cr.scale(width / pw, height / ph)
        Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
        cr.paint()
        cr.restore()
        return True

    def draw_waiting_bubble(self, cr, width, height):
        """tri_watch's "someone else wants in" notification - an
        iMessage-style speech bubble, positioned middle-right so it's
        clearly visible without overlapping any of the existing
        corner-anchored OSD elements. The backend already handles
        timing/expiry (state["tri_watch_notification"] is simply None
        once the notification's display window has passed), so this
        only ever needs to check presence, not compute anything
        time-based itself."""
        message = state.get("tri_watch_notification")
        if not message:
            return

        font_size = 26
        line_height = font_size * 1.35
        padding_x = 24
        padding_y = 20
        tail_size = 30  # made longer per feedback (was 18)
        max_text_width = width * 0.32  # keeps the bubble from dominating the screen, since it sits over live video

        cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(font_size)
        lines = self._wrap_text(cr, message, max_text_width)
        text_width = max((cr.text_extents(line).width for line in lines), default=0)
        cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)  # restored immediately after measuring, so nothing else drawn this frame is affected

        bubble_w = text_width + padding_x * 2
        bubble_h = line_height * len(lines) + padding_y * 2

        # Middle-right placement, with margin from the screen edge and
        # room for the tail pointing left toward the video content.
        right_margin = 40
        bubble_x = width - right_margin - bubble_w - tail_size
        bubble_y = height / 2 - bubble_h / 2

        corner_radius = 18
        bubble_colour = (0.0, 0.478, 1.0)  # Apple's system blue, #007AFF - the actual iMessage outgoing-bubble colour, confirmed rather than approximated

        # Drop shadow first, offset slightly, so the bubble reads clearly against any video content behind it
        cr.set_source_rgba(0, 0, 0, 0.35)
        self._rounded_rect_path(cr, bubble_x + 4, bubble_y + 4, bubble_w, bubble_h, corner_radius)
        cr.fill()

        # Main bubble body
        cr.set_source_rgba(*bubble_colour, 0.92)
        self._rounded_rect_path(cr, bubble_x, bubble_y, bubble_w, bubble_h, corner_radius)
        cr.fill()

        # Tail - emerges from the lower-left corner area, pointing
        # down and further left, matching Apple's own bubble style
        # (moved from the middle of the left edge per feedback). Three
        # points: one attachment higher up the left edge (past where
        # the rounded corner starts), the outward-pointing tip below
        # and to the left of the bubble, and a second attachment along
        # the bottom edge (past where the rounded corner ends) - this
        # triangle reads as a tail emerging from the corner rather than
        # a fin sticking out of a flat edge.
        tail_attach_top_y = bubble_y + bubble_h - corner_radius - 6
        tail_attach_bottom_x = bubble_x + corner_radius + 12
        cr.new_path()
        cr.move_to(bubble_x, tail_attach_top_y)
        cr.line_to(bubble_x - tail_size, bubble_y + bubble_h + tail_size * 0.45)
        cr.line_to(tail_attach_bottom_x, bubble_y + bubble_h)
        cr.close_path()
        cr.set_source_rgba(*bubble_colour, 0.92)
        cr.fill()

        # Text, left-aligned within the bubble (matching the
        # conventional messaging-app look, and avoiding each line
        # appearing to float at a different horizontal position when
        # line lengths vary, even with the balanced wrap above)
        cr.select_font_face("sans-serif", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(font_size)
        text_block_h = line_height * len(lines)
        first_line_y = bubble_y + (bubble_h - text_block_h) / 2 + font_size
        for i, line in enumerate(lines):
            line_x = bubble_x + padding_x
            line_y = first_line_y + i * line_height
            cr.set_source_rgba(1, 1, 1, 0.98)
            cr.move_to(line_x, line_y)
            cr.show_text(line)
        cr.new_path()
        cr.select_font_face("monospace", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)  # restore the OSD's normal font for anything drawn after this

    def draw_top_right(self, cr, width, height):
        if (not state["online"] and state["mode"] != "stream"
                and state["mode"] != "dvbt"):
            return
        margin = 16  # matches the bottom-left zone's margin
        size = 30
        line_h = size * 1.3
        lines = []

        if state["mode"] == "dvbt":
            # Level here rather than on the eye: both halves of the eye
            # are quality readings, so strength needs somewhere to live.
            # The service name goes last, in the callsign's place - on
            # an amateur transmission that is exactly what it is.
            colour = ((0.0, 1.0, 0.25) if state["dvbt_locked"]
                      else (0.9, 0.5, 0.1))
            # SNQ/SEQ as a pair, where the DVB-S2 block shows MER/D.
            # SNQ is the closest thing this tuner has to MER: the
            # demodulator's view before error correction. SEQ is how
            # well the FEC is coping, which behaves like margin - it
            # sits at 100 until the correction starts struggling, and
            # it is the one that warns you a picture is about to break.
            snq = state.get("dvbt_snq")
            seq = state.get("dvbt_seq")
            if state["dvbt_locked"] and snq not in ("", None):
                lines.append(f"SNQ/SEQ {float(snq):>4.0f}/{float(seq or 0):>4.0f} %")
            # "Justin - G8YTZ" when QRZ has told us a name, the bare
            # callsign otherwise, and the raw service name when there
            # is no callsign at all - which is what a broadcast
            # frequency gives, since the band gate in lynx_app.py
            # refuses to call "BBC ONE Lon HD" a callsign.
            call = (state.get("hdhr_callsign") or "").strip()
            if call:
                qrz_name = (state.get("hdhr_callsign_name") or "").strip()
                lines.append(f"{qrz_name} - {call}" if qrz_name else call)
            else:
                svc = (state.get("hdhr_service_name") or "").strip()
                if svc:
                    lines.append(svc)
        elif state["mode"] == "stream":
            lines.append(state["stream_name"] or "STREAMING")
            colour = (0.0, 1.0, 0.25)
        else:
            colour = (0.0, 1.0, 0.25) if state["locked"] else (0.9, 0.5, 0.1)

            # Shown whenever set, regardless of lock state - a constant,
            # deliberately visible reminder that QRZ logging is currently
            # using an overridden locator rather than each contacted
            # station's own registered one, so it isn't left on by
            # accident after a portable session ends.
            if state["portable_locator"]:
                lines.append(f"PORTABLE: {state['portable_locator']}")
            elif state.get("remote_locator"):
                lines.append(f"REMOTE: {state['remote_locator']}")

            if state["diversity_enabled"]:
                # Compact per-tuner MER/margin - one row per tuner,
                # each independently suppressed if that tuner isn't
                # currently producing valid readings, rather than
                # always showing two rows regardless of which
                # antenna/receiver is actually working right now.
                if state["locked_a"] and state["mer_a"] and state["margin_a"]:
                    lines.append(f"A: MER/D {state['mer_a']:>5}/{state['margin_a']:>5} dB")
                if state["locked_b"] and state["mer_b"] and state["margin_b"]:
                    lines.append(f"B: MER/D {state['mer_b']:>5}/{state['margin_b']:>5} dB")
            else:
                if state["locked"] and state["mer"] and state["margin"]:
                    lines.append(f"MER/D {state['mer']:>5}/{state['margin']:>5} dB")
                elif state["locked"] and state["dvbt_metrics"]:
                    # A DVB-T/T2 Remote Rx - a Knucker. No MER and no
                    # margin, so the MER/D row cannot be drawn and the
                    # OSD would otherwise carry no quality figure at
                    # all. Drawn from the same fields and with the same
                    # labels the HDHomeRun block uses above, because it
                    # is the same measurement: SNQ is the demodulator's
                    # view, LVL the RF strength. SNR leads, because it
                    # is the one figure here that is in dB and the one
                    # an operator will quote.
                    bits = []
                    for label, key, fmt in (("SNR", "dvbt_snr", "{:.1f} dB"),
                                            ("SNQ", "dvbt_snq", "{:.0f}%"),
                                            ("LVL", "dvbt_level", "{:.0f}%")):
                        v = state.get(key)
                        if v in ("", None):
                            continue
                        try:
                            bits.append(f"{label} {fmt.format(float(v))}")
                        except (TypeError, ValueError):
                            pass
                    if bits:
                        lines.append("  ".join(bits))

            # Callsign/searching indicator goes last - it takes up
            # less visual real estate than the MER/margin rows above it.
            if state["locked"]:
                if state["callsign"]:
                    # "Justin - G8YTZ" when QRZ has told us a name, the
                    # bare callsign otherwise. A callsign is a licence;
                    # a name is a person, and the whole point of the
                    # display is that someone is on the air.
                    #
                    # Only ever from cache (see qrz_first_name), so it
                    # appears a moment after the callsign rather than
                    # with it, and simply never appears for anyone not
                    # on QRZ - which must look deliberate rather than
                    # broken, hence falling straight back to the
                    # callsign alone.
                    label = state["callsign"]
                    name = (state.get("callsign_name") or "").strip()
                    if name:
                        label = f"{name} - {label}"
                    if state["diversity_enabled"] and state["locked_via"] == "b":
                        label += " (B)"
                    lines.append(label)
            else:
                if state["callsign"] and state["callsign"] not in ("lost", "search", ""):
                    lines.append(f">> {state['callsign']} <<")
                else:
                    lines.append("SEARCHING")

            # tri_watch, still "searching" (nothing selected/displayed
            # yet): Rx2 gets its own "SEARCHING" indicator too, right
            # below Rx1's - by definition of this state, Rx2 hasn't
            # been confirmed locked and selected yet either (otherwise
            # tri_watch would have already picked it), so this is
            # always exactly "SEARCHING", mirroring the top-left zone's
            # own two-line pattern for the same state.
            if state["tri_watch_show_searching_rx2"]:
                lines.append("SEARCHING")

        for i, line in enumerate(lines):
            y = margin + size + (i * line_h)
            self.draw_text(cr, width - margin, y, line, size=size, align="right", colour=colour)

        # No Slave line here. The OSD shows the source being received,
        # not an inventory of every source configured - four Slaves
        # would mean four permanent lines on air. A Slave appears on
        # screen when it IS the source, drawn in the zones above like
        # any other receiver. Seeing every source's state at once is
        # the web page's job.


    def draw_top_left(self, cr, width, height):
        LEFT_MARGIN = 16  # ~1 character in from the screen edge at size=30
        if state["mode"] == "stream":
            margin = LEFT_MARGIN
            size = 30
            line_h = size * 1.3
            lines = []
            if state["stream_protocol"]:
                lines.append(state["stream_protocol"])
            codec_parts = []
            if state["stream_video_codec"]:
                codec_parts.append(state["stream_video_codec"].upper())
            if state["stream_audio_codec"]:
                codec_parts.append(state["stream_audio_codec"].upper())
            if codec_parts:
                lines.append("/".join(codec_parts))
            if not lines:
                lines = ["--"]
            for i, line in enumerate(lines):
                y = margin + size + (i * line_h)
                self.draw_text(cr, margin, y, line, size=size)
            return

        if state["mode"] == "dvbt":
            # Same reason as the Slave block above: mpv IS running and
            # playing this source, which is what the flag means. Left
            # False, the transition cover stays up over live video and
            # takes the sound with it.
            state["mpv_running_for_rf"] = True
            # Its own branch, returning before the Picotuner check
            # below. Without this it fell through to the DVB-S2 path,
            # which reads state["online"] - the PICOTUNER's status, not
            # this tuner's - and drew "Picotuner offline" across a
            # picture that was decoding perfectly underneath.
            DVBT_NOT_LOCKED = (0.9, 0.5, 0.1)
            DVBT_LOCKED = (0.0, 1.0, 0.25)
            margin = LEFT_MARGIN
            size = 30
            line_h = size * 1.3
            colour = DVBT_LOCKED if state["dvbt_locked"] else DVBT_NOT_LOCKED

            # Two lines, the same shape as the DVB-S2 block above:
            # what it is tuned to, then how it is coded and at what
            # rate. Quality goes top right and the meters bottom, so
            # neither belongs here - the first version put all five on
            # one side and it read as a wall rather than a display.
            freq_hz = state.get("hdhr_frequency_hz")
            mode_name = state.get("hdhr_lock_mode") or ""
            std, bw = "", ""
            if mode_name:
                # t8dvbt2 -> "DVB-T2" and "8 MHz": what an operator
                # would say out loud, not what the API calls it.
                # atsc3 / 8vsb are ATSC, 6 MHz by definition: read as
                # t-style names they came out "t MHz, DVB-T".
                if mode_name == "atsc3":
                    std, bw = "ATSC 3.0", "6 MHz"
                elif mode_name == "8vsb":
                    std, bw = "ATSC 1.0", "6 MHz"
                else:
                    try:
                        bw = f"{mode_name[1]} MHz"
                        std = "DVB-T2" if mode_name.endswith("dvbt2") else "DVB-T"
                    except Exception:
                        std = mode_name

            # Line 1 is the RF: where it is, how wide, which standard.
            # Line 2 is the payload: how much of it, in what codec.
            # A cleaner division than putting the standard with the
            # bitrate, and it leaves the two lines about the same
            # length rather than one short and one long.
            line1 = f"{freq_hz / 1e6:.3f} MHz" if freq_hz else "--"
            if bw:
                line1 += f"  {bw}"
            if std and state["dvbt_locked"]:
                line1 += f"  {std}"

            if state["dvbt_locked"]:
                bps = state.get("hdhr_bitrate_bps") or 0
                line2 = f"{bps / 1e6:.2f} Mb/s" if bps else "--"
                # Codecs from the same fields the stream branch uses,
                # filled by poll_status() from stream_info - which the
                # API now provides for dvbt as well. The tuner knows
                # nothing about what is inside the multiplex; mpv does.
                codecs = [c.upper() for c in
                          (state.get("stream_video_codec") or "",
                           state.get("stream_audio_codec") or "") if c]
                if codecs:
                    line2 += f"   {'/'.join(codecs)}"
            else:
                line2 = "SEARCHING"

            lines = [line1, line2]
            for i, line in enumerate(lines):
                y = margin + size + (i * line_h)
                self.draw_text(cr, margin, y, line, size=size,
                               colour=colour)
            return

        NOT_LOCKED_COLOUR = (0.9, 0.5, 0.1)
        LOCKED_COLOUR = (0.0, 1.0, 0.25)

        if not state["online"]:
            self.draw_text(cr, LEFT_MARGIN, LEFT_MARGIN + 30, "Picotuner offline", size=30, colour=NOT_LOCKED_COLOUR)
            return
        margin = LEFT_MARGIN
        size = 30
        line_h = size * 1.3
        # Prefer the real on-air frequency over the IF - see where this
        # is populated. Falls back to the IF when no converter is in
        # use, which is when the two are the same thing anyway.
        dl = state.get("downlink_frequency")
        if dl:
            freq = f"{float(dl):.3f}"
        else:
            freq = state["frequency"] or f"{state['freq_khz']/1000:.3f}"
        # Dropped entirely when there is no figure, rather than drawn as
        # a bare unit with nothing in front of it. Same shape as the
        # Rx2 line below.
        sr = f"  {state['sr_ks']} {state['sr_units']}" if state['sr_ks'] else ""
        lines = [f"{freq} MHz{sr}"]

        # tri_watch, still "searching" (nothing selected/displayed yet):
        # also show Rx2's own frequency on the line right below Rx1's -
        # no naming/labelling needed, the frequency itself already
        # tells the audience which input it is. Reverts to the normal,
        # single-receiver view automatically once something locks and
        # gets selected (state["tri_watch_show_searching_rx2"] goes
        # False the moment tri_watch's own displayed_source_idx is set).
        if state["tri_watch_show_searching_rx2"] and state["frequency_b"]:
            sr_b = f"  {state['sr_ks_b']} kS/s" if state["sr_ks_b"] else ""
            dl_b = state.get("downlink_frequency_b")
            freq_b = f"{float(dl_b):.3f}" if dl_b else state['frequency_b']
            lines.append(f"{freq_b} MHz{sr_b}")

        if state["modcod"]:
            modcod_line = state["modcod"]
            if state["codec"]:
                modcod_line += f"  {state['codec']}"
            if state["audio_codec"]:
                modcod_line += f"/{state['audio_codec']}"
            lines.append(modcod_line)

        # Diversity mode: a 3rd row showing the combiner's own live
        # A/B/gaps split — this is the combiner's genuine rolling-window
        # figures (see diversity_combiner_pcr.py), not a cumulative
        # since-start average, so it reflects current conditions.
        if state["diversity_enabled"]:
            st = state.get("diversity_stats") or {}
            if st:
                a = st.get("window_pct_a")
                b = st.get("window_pct_b")
                gaps = st.get("window_pct_gap")
                if a is not None and b is not None:
                    lines.append(f"A:{a:.0f}% B:{b:.0f}% gaps:{gaps:.1f}%")
                else:
                    lines.append("Diversity: starting...")
            else:
                lines.append("Diversity: starting...")

        text_colour = LOCKED_COLOUR if state["locked"] else NOT_LOCKED_COLOUR
        for i, line in enumerate(lines):
            y = margin + size + (i * line_h)
            self.draw_text(cr, margin, y, line, size=size, colour=text_colour)

    def draw_ppm_frame(self, cr, frame_cx, frame_cy, frame_radius):
        """The round, vintage-style meter housing - deliberately a
        separate, self-contained piece from the needle/graduation core
        below, so it can be toggled on ('Full Fat') or off ('Skeleton')
        independently, per Justin's own architecture: construct the
        frame separately, switch it on or off as a user preference.
        Styled after genuine round BBC-era PPM housings (dark bakelite-
        style body with a lighter rim/bezel), sized to exactly match
        the magic eye's own 75px radius.
        """
        cr.set_source_rgba(0.08, 0.08, 0.08, 0.9)
        cr.arc(frame_cx, frame_cy, frame_radius, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.6)
        cr.set_line_width(2.0)
        cr.arc(frame_cx, frame_cy, frame_radius, 0, 2 * math.pi)
        cr.stroke()
        cr.set_source_rgba(0.3, 0.3, 0.3, 0.5)
        cr.set_line_width(1.0)
        cr.arc(frame_cx, frame_cy, frame_radius - 4, 0, 2 * math.pi)
        cr.stroke()
        self.draw_text(cr, frame_cx, frame_cy + frame_radius - 14, "PPM", size=14,
                        align="center", colour=(0.55, 0.55, 0.55))

    def draw_bottom_left(self, cr, width, height):
        """BBC-style stereo PPM (Peak Programme Meter), classic analogue
        needle-meter styling - calibrated PPM4 = -18dBFS per spec,
        ballistics verified separately against the documented
        IEC 60268-10 Type IIa timing (1.7ms attack / 650ms decay time
        constants, smoothed in the linear amplitude domain - see
        PpmBallistics). Sized to exactly match the magic eye's own
        75px radius (verified: every element's distance from the
        frame's own centre stays within it, max ~52px of 75px,
        confirmed numerically before shipping), mirrored to the
        opposite bottom corner so the two meters visually balance.

        Left/right channels each get their own needle - confirmed
        directly from Wikipedia's own Peak Programme Meter article
        that red=left, green=right is the genuine, documented UK
        convention, not an arbitrary choice.

        The optional round housing ('Full Fat' style) is a separate,
        self-contained piece (see draw_ppm_frame) that can be toggled
        independently of this needle/graduation core, which stays
        identical either way ('Skeleton' style is just this, with no
        frame call).
        """
        if (not state["online"] and state["mode"] != "stream"
                and state["mode"] != "dvbt"):
            return

        pos_l = state.get("ppm_position_l")
        pos_r = state.get("ppm_position_r")
        if pos_l is None or pos_r is None:
            return  # no audio level data available yet - draw nothing
                     # rather than a static, misleading meter

        # Frame centre mirrors the magic eye's own exact convention
        # (95px in from the left edge, 95px up from the bottom) - safe
        # to do now that the whole meter is sized to match it; the
        # larger, wider-armed earlier design needed pivot_x=120 to
        # avoid the screen edge, but this smaller scale doesn't.
        frame_cx = 95
        frame_cy = height - 95
        frame_radius = 75

        # The needle pivot sits below the frame's own centre, not at
        # it - the genuine, vintage round-housing design has the
        # needle sweep only the UPPER portion of the circle, leaving
        # the lower portion for housing/branding (see draw_ppm_frame).
        pivot_x = frame_cx
        pivot_y = frame_cy + 25
        needle_radius = 55
        ARC_HALF_SPAN_DEG = 40  # tightened from the original 50 degrees
                                  # to leave room for the minor marks
                                  # below PPM1/above PPM7 while still
                                  # fitting inside the 75px frame -
                                  # verified numerically before shipping
                                  # (max element distance from frame
                                  # centre ~52px, comfortable margin).
        MINOR_MARK_EXTRA_DEG = 6  # how far beyond PPM1/PPM7 the minor,
                                    # unlabelled half-graduations sit

        def angle_for_ppm(ppm_value):
            """0 degrees = straight up. Negative = left (toward PPM1),
            positive = right (toward PPM7)."""
            frac = (ppm_value - 4.0) / 3.0  # -1.0 at PPM1, 0.0 at PPM4, +1.0 at PPM7
            return frac * ARC_HALF_SPAN_DEG

        def point_at(radius, angle_deg):
            """angle_deg: 0 = straight up from the pivot, positive =
            clockwise (right). Screen y increases downward, so 'up'
            is a NEGATIVE y offset - verified directly (not assumed)
            with a bounds check below before shipping."""
            theta = math.radians(angle_deg)
            dx = radius * math.sin(theta)
            dy = -radius * math.cos(theta)
            return pivot_x + dx, pivot_y + dy

        if state.get("ppm_style") == "full_fat":
            self.draw_ppm_frame(cr, frame_cx, frame_cy, frame_radius)

        # Minor, unlabelled half-graduations just beyond PPM1 and PPM7
        # - genuine UK PPMs have these (confirmed directly from a real
        # reference photo), shorter than the main, numbered ticks and
        # without their own number.
        for extreme_angle in (-ARC_HALF_SPAN_DEG - MINOR_MARK_EXTRA_DEG,
                                ARC_HALF_SPAN_DEG + MINOR_MARK_EXTRA_DEG):
            inner = point_at(needle_radius - 3, extreme_angle)
            outer = point_at(needle_radius + 4, extreme_angle)
            cr.set_source_rgba(1, 1, 1, 1.0)
            cr.set_line_width(1.2)
            cr.move_to(*inner)
            cr.line_to(*outer)
            cr.stroke()

        # Tick marks (graduations) and numbers 1-7. No connecting arc
        # line between them - genuine UK PPMs never had one, just the
        # graduations themselves. PPM4 (alignment level) still
        # emphasised via line weight as the actual calibration
        # reference point, since all graduations are peak white -
        # colour itself no longer distinguishes it. Digits themselves
        # also peak white, matching the genuine BBC PPM's own
        # black-background/white-digits scale convention.
        for mark in range(1, 8):
            angle = angle_for_ppm(mark)
            inner = point_at(needle_radius - 9, angle)
            outer = point_at(needle_radius + 4, angle)
            cr.set_source_rgba(1, 1, 1, 1.0)
            cr.set_line_width(2.2 if mark == 4 else 1.4)
            cr.move_to(*inner)
            cr.line_to(*outer)
            cr.stroke()
            label_x, label_y = point_at(needle_radius + 14, angle)
            self.draw_text(cr, label_x, label_y + 5, str(mark), size=13, align="center",
                            colour=(1.0, 1.0, 1.0))

        # The two needles - red (left) and green (right), vivid,
        # fully-saturated colours and equal length. Green drawn first,
        # red second - Cairo paints in the order given, so whatever's
        # drawn last ends up in front; red needs to be in front.
        for position, colour in (
            (pos_r, (0.0, 1.0, 0.0)),
            (pos_l, (1.0, 0.0, 0.0)),
        ):
            clamped = max(0.0, min(8.0, position))
            angle = angle_for_ppm(max(1.0, min(7.0, clamped)))
            # A small amount of genuine overshoot past the physical
            # scale ends, matching how a real needle can briefly swing
            # a little past its own printed extremes.
            if clamped < 1.0:
                angle = angle_for_ppm(1.0) - (1.0 - clamped) * 3
            elif clamped > 7.0:
                angle = angle_for_ppm(7.0) + (clamped - 7.0) * 3
            tip = point_at(needle_radius, angle)
            cr.set_source_rgba(*colour, 1.0)
            cr.set_line_width(2.5)
            cr.move_to(pivot_x, pivot_y)
            cr.line_to(*tip)
            cr.stroke()

        # Zero-adjustment screw head over the pivot - a real analogue
        # meter's needle pivot sits behind exactly this: a black,
        # slotted screw used to mechanically zero the needle. Scaled
        # proportionally down from the previous design (16 -> 10) to
        # match the smaller overall meter. Slot drawn at a slight angle
        # (20 degrees) rather than perfectly horizontal/vertical, since
        # a genuinely hand-adjusted screw is never exactly aligned to
        # the meter face.
        screw_radius = 10
        cr.set_source_rgba(0.05, 0.05, 0.05, 1.0)
        cr.arc(pivot_x, pivot_y, screw_radius, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(0.4, 0.4, 0.4, 0.8)
        cr.set_line_width(1.0)
        cr.arc(pivot_x, pivot_y, screw_radius, 0, 2 * math.pi)
        cr.stroke()
        slot_angle = math.radians(20)
        slot_dx = screw_radius * 0.8 * math.cos(slot_angle)
        slot_dy = screw_radius * 0.8 * math.sin(slot_angle)
        cr.set_source_rgba(0.55, 0.55, 0.55, 0.9)
        cr.set_line_width(1.6)
        cr.move_to(pivot_x - slot_dx, pivot_y - slot_dy)
        cr.line_to(pivot_x + slot_dx, pivot_y + slot_dy)
        cr.stroke()

    def draw_bottom_right(self, cr, width, height):
        if (not state["online"] and state["mode"] != "stream"
                and state["mode"] != "dvbt"):
            return

        eye_cx = width - 95
        eye_cy = height - 95
        eye_radius = 75

        def dbm_to_fraction(dbm_str, level_str):
            # A literal "0" is a confirmed, documented Picotuner firmware
            # quirk (seen consistently for tuner B) rather than a genuine
            # reading - a real dBm value is always meaningfully negative.
            # Treated the same as "no reading" here, same fix as the Web
            # UI's own equivalent logic.
            dbm_valid = bool(dbm_str) and dbm_str != "0"
            try:
                if dbm_valid:
                    # ptwh0v3k+ (2026-07-23): real dBm from the firmware's
                    # own look-up table - already correctly signed.
                    dbm = float(dbm_str)
                elif level_str:
                    dbm = -float(level_str)  # older-firmware approximation
                else:
                    dbm = EYE_DBM_MIN
            except (ValueError, TypeError):
                dbm = EYE_DBM_MIN
            frac = (dbm - EYE_DBM_MIN) / (EYE_DBM_MAX - EYE_DBM_MIN)
            frac = max(0.0, min(1.0, frac))
            frac = frac ** 0.5
            text = f"{dbm:.0f} dBm" if (dbm_valid or level_str) else "--"
            return frac, text

        if state["dvbt_metrics"]:
            # Any DVB-T/T2 tuner on screen - an HDHomeRun on the LAN or
            # a Knucker at a Remote Rx. Tested on the metrics rather
            # than on mode == "dvbt", because a Knucker Remote Rx is
            # mode "rf" like any other receiver and still reports
            # exactly these figures.
            #
            # The device reports level as 0-100, not dBm. Shown as the
            # percentage it is rather than converted into a dBm figure
            # it never measured - the same choice stream mode makes
            # with its bitrate. Both halves show the same reading:
            # there is one tuner, so there is one answer.
            # EYE_DVBT: two halves, two readings - the same use the
            # eye was built for in diversity mode, except that here
            # they are two properties of one tuner rather than two
            # tuners. Top: SEQ. Bottom: level.
            #
            # Both are 0-100 from the device, shown as the percentages
            # they are rather than converted into a dBm figure it never
            # measured. If a model is ever found that reports dBmV,
            # that converts to dBm properly and the bottom half can
            # become directly comparable with the DVB-S2 side.
            # SEQ when the tuner reports one, SNQ when it does not. An
            # HDHomeRun reports both and keeps the SEQ it has always
            # shown here; a Knucker reports no SEQ at all, and its PER
            # is not a substitute - PER rises as things get worse and
            # SEQ falls, so the eye would read backwards. SNQ is the
            # honest second reading for that tuner.
            top, top_label = state.get("dvbt_seq"), "SEQ"
            if top in ("", None):
                top, top_label = state.get("dvbt_snq"), "SNQ"
            if top in ("", None):
                value_text_a = "--"
                fraction_a = 0.0
            else:
                value_text_a = f"{top_label} {float(top):.0f}%"
                fraction_a = min(1.0, float(top) / 100.0) ** 0.5

            lvl = state.get("dvbt_level")
            if lvl in ("", None):
                value_text_b = "--"
                fraction_b = 0.0
            else:
                value_text_b = f"LVL {float(lvl):.0f}%"
                fraction_b = min(1.0, float(lvl) / 100.0) ** 0.5

            # One tuner, so one lock state - both halves agree.
            locked_a = locked_b = state.get("dvbt_locked", False)
        elif state["mode"] == "stream":
            # No independent tuners in stream mode - both halves show
            # the same bitrate-derived value, per "otherwise both
            # segments show the single tuner that's being displayed".
            EYE_BITRATE_MAX_KBPS = 3000
            bitrate = state["stream_bitrate_kbps"]
            if bitrate is None:
                text = "-- kbps"
                frac = 0.0
            else:
                text = f"{bitrate:.0f} kbps"
                frac = min(1.0, bitrate / EYE_BITRATE_MAX_KBPS) ** 0.3
            fraction_a = fraction_b = frac
            value_text_a = value_text_b = text
            locked_a = locked_b = True  # a playing stream is "active" by definition
        elif state["diversity_enabled"]:
            # Diversity mode: top half is genuinely tuner A, bottom is
            # genuinely tuner B - independent readings, independent
            # lock states.
            fraction_a, value_text_a = dbm_to_fraction(state["dbm_a"], state["level_a"])
            fraction_b, value_text_b = dbm_to_fraction(state["dbm_b"], state["level_b"])
            locked_a = state["locked_a"]
            locked_b = state["locked_b"]
        else:
            # Not diversity mode - both halves show the single tuner
            # actually being displayed (state["dbm"]/state["level"],
            # already resolved to whichever plug is in use).
            frac, text = dbm_to_fraction(state["dbm"], state["level"])
            fraction_a = fraction_b = frac
            value_text_a = value_text_b = text
            locked_a = locked_b = state["locked"]

        self.draw_magic_eye(cr, eye_cx, eye_cy, eye_radius,
                             fraction_a, fraction_b, locked_a, locked_b,
                             value_text_a, value_text_b)

    def draw_magic_eye(self, cr, cx, cy, radius, fraction_a, fraction_b,
                        locked_a, locked_b, value_text_a, value_text_b):
        """Split magic eye - top half independently reflects tuner A,
        bottom half tuner B (or both halves show the same single value
        when there's only one active source - see draw_bottom_right).
        Built by splitting the original, single-fraction wedge geometry
        into four independent quarter-wedges (top-left/top-right driven
        by fraction_a, bottom-left/bottom-right by fraction_b) rather
        than two - the classic EM84 look already opens at top and
        bottom, which is what makes this split possible without
        changing the overall aesthetic."""
        glow_a = (0.0, 0.85, 0.25) if locked_a else (0.85, 0.15, 0.1)
        glow_b = (0.0, 0.85, 0.25) if locked_b else (0.85, 0.15, 0.1)
        active = locked_a or locked_b
        glow = (0.0, 0.85, 0.25) if active else (0.85, 0.15, 0.1)
        outer_r = radius
        inner_r = radius * 0.48

        cr.new_path()  # defensive - ensure no stray point from anything drawn before this, regardless of source
        cr.set_source_rgba(*glow, 0.25)
        cr.set_line_width(2)
        cr.arc(cx, cy, outer_r + 6, 0, 2 * math.pi)
        cr.stroke()

        glow_bright = 0.10 + 0.20 * ((fraction_a + fraction_b) / 2)
        gradient = cairo.RadialGradient(cx, cy, inner_r * 0.1, cx, cy, inner_r)
        gradient.add_color_stop_rgba(0.0, 0.0, 0.0, 0.0, 1.0)
        gradient.add_color_stop_rgba(1.0,
            min(1, glow[0] * glow_bright * 2),
            min(1, glow[1] * glow_bright * 2),
            min(1, glow[2] * glow_bright * 2), 1.0)
        cr.set_source(gradient)
        cr.arc(cx, cy, inner_r, 0, 2 * math.pi)
        cr.fill()

        cr.save()
        cr.new_path()
        cr.arc(cx, cy, outer_r, 0, 2 * math.pi)
        cr.new_sub_path()
        cr.arc(cx, cy, inner_r, 0, 2 * math.pi)
        cr.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
        cr.clip()

        # Phosphor background - top half brightness from fraction_a,
        # bottom half from fraction_b, each clipped to its own half.
        for half_glow, half_frac, y0, y1 in (
            (glow_a, fraction_a, cy - outer_r - 1, cy),
            (glow_b, fraction_b, cy, cy + outer_r + 1),
        ):
            cr.save()
            cr.new_path()
            cr.rectangle(cx - outer_r - 1, y0, (outer_r + 1) * 2, y1 - y0)
            cr.clip()
            bg_bright = 0.24 + 0.40 * half_frac
            cr.set_source_rgba(min(1, half_glow[0] * bg_bright * 3),
                                min(1, half_glow[1] * bg_bright * 3),
                                min(1, half_glow[2] * bg_bright * 3), 0.9)
            cr.arc(cx, cy, outer_r, 0, 2 * math.pi)
            cr.fill()
            cr.restore()

        # Shadow wedges - four independent quarter-pieces instead of
        # the original two symmetric halves, so the top opening
        # (fraction_a) and bottom opening (fraction_b) can differ.
        # NOTE: Cairo angles are clockwise in this Y-down coordinate
        # system - angle pi/2 is visually the BOTTOM of the circle,
        # not the top (confirmed directly: sin(pi/2)=1, and larger y
        # is lower on screen). So the wedge portions bordering the
        # bottom opening use half_angle_b, and the portions bordering
        # the top opening use half_angle_a - easy to get backwards,
        # confirmed correct here before shipping rather than assumed.
        #
        # Each wedge only ever needs to span up to 90deg to correctly
        # meet the wedge from the other side, with zero gap and zero
        # overlap, at fraction=0 (weakest signal, "nothing"). An
        # earlier version of this formula (matching the original,
        # single-eye version's math) could produce a half_angle up to
        # 180deg, and was first "fixed" by clamping to 90deg - but that
        # clamp left a hard, flat dead zone: for ANY dBm between -70
        # and roughly -56 (fraction below ~0.59), the unclamped value
        # already exceeded 90deg, so the clamp pinned EVERY one of
        # those readings to exactly 90deg - an identical, permanent
        # zero-degree opening across that whole sub-range, confirmed
        # live as "still nothing below -60dBm" even after that fix.
        # Rescaled here so half_angle itself never exceeds 90deg for
        # any fraction in [0,1] - no clamp needed, and the opening
        # varies smoothly and monotonically across the entire range,
        # from exactly 0deg at fraction=0 up to 126deg at fraction=1.
        half_angle_a = (math.pi / 2) * (1.0 - 0.7 * fraction_a)
        half_angle_b = (math.pi / 2) * (1.0 - 0.7 * fraction_b)
        cr.set_source_rgba(0.02, 0.02, 0.03, 0.92)
        for start, end in (
            (math.pi - half_angle_b, math.pi),            # bottom-left
            (math.pi, math.pi + half_angle_a),             # top-left
            (-half_angle_a, 0),                            # top-right
            (0, half_angle_b),                             # bottom-right
        ):
            cr.move_to(cx, cy)
            cr.arc(cx, cy, outer_r * 1.5, start, end)
            cr.close_path()
            cr.fill()
        cr.restore()

        # Thin horizontal divider across the ring (not the hole) to
        # visually reinforce the top/bottom split.
        cr.set_source_rgba(0, 0, 0, 0.5)
        cr.set_line_width(1.5)
        cr.move_to(cx - outer_r, cy)
        cr.line_to(cx - inner_r, cy)
        cr.stroke()
        cr.move_to(cx + inner_r, cy)
        cr.line_to(cx + outer_r, cy)
        cr.stroke()

        # Two stacked value lines in the hole - A on top, B below,
        # smaller font than the original single-value version to fit
        # both comfortably in the same hole.
        font_size = max(14, int(inner_r * 0.55))
        cr.set_font_size(font_size)
        line_gap = font_size * 1.15

        def draw_eye_line(text, y, colour):
            extents = cr.text_extents(text)
            fs = font_size
            while extents.width > inner_r * 1.75 and fs > 9:
                fs -= 1
                cr.set_font_size(fs)
                extents = cr.text_extents(text)
            tx = cx - extents.width / 2
            cr.set_source_rgba(0, 0, 0, 0.8)
            cr.move_to(tx + 1, y + 1)
            cr.show_text(text)
            cr.set_source_rgba(*colour, 0.95)
            cr.move_to(tx, y)
            cr.show_text(text)
            cr.set_font_size(font_size)

        draw_eye_line(value_text_a, cy - line_gap * 0.15, glow_a)
        draw_eye_line(value_text_b, cy + line_gap * 0.85, glow_b)
        cr.new_path()  # show_text() leaves a stray current point otherwise

    def draw_centered_logo(self, cr, width, height):
        pb = self.logo_pixbuf
        pw, ph = pb.get_width(), pb.get_height()
        max_w = width * 0.55
        max_h = height * 0.55
        scale = min(max_w / pw, max_h / ph)
        draw_w = pw * scale
        draw_h = ph * scale
        x = (width - draw_w) / 2
        y = (height - draw_h) / 2 - 30

        cr.save()
        cr.translate(x, y)
        cr.scale(scale, scale)
        Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
        cr.paint()
        cr.restore()


class LynxOverlayApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="uk.co.g8ytz.lynxoverlay")

    def do_activate(self):
        # Stay alive with no window showing: while the screen is away
        # the overlay is hidden, not gone.
        self.hold()
        win = LynxOverlay()
        win.set_application(self)
        win.present()
        self.win = win
        monitors = Gdk.Display.get_default().get_monitors()
        monitors.connect("items-changed", self._on_monitors_changed)

    def _on_monitors_changed(self, model, position, removed, added):
        """A monitor came (back): re-show the overlay on it. Hiding and
        showing again gives the window a fresh layer surface on the new
        output. Half a second's delay lets the compositor finish setting
        the output up first."""
        if model.get_n_items() == 0:
            return
        def reshow():
            print("[overlay] monitor back - re-showing", flush=True)
            self.win.set_visible(False)
            self.win.set_visible(True)
            return False
        GLib.timeout_add(500, reshow)


if __name__ == "__main__":
    poll_thread = threading.Thread(target=poll_status, daemon=True)
    poll_thread.start()
    ppm_thread = threading.Thread(target=audio_ppm_monitor, daemon=True)
    ppm_thread.start()
    heartbeat_thread = threading.Thread(target=heartbeat_writer, daemon=True)
    heartbeat_thread.start()

    app = LynxOverlayApp()
    app.run(None)
