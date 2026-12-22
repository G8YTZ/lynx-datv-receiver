#!/usr/bin/env python3
"""Keeps a tuner going whatever happens to its plug or its power.

Justin, 22 Dec 2026: "we can never be sure if the Tuner and Pi come up at
the same time." A PicoTuner put in place of a Minitiouner on a running card
gave nothing until the Pi was switched off and on: the wrapper looks at
what is plugged in when the service starts, and never again. And a lock is
no proof of a picture, so it has to be seen to flow.

Three things, the same for every tuner:

    Another tuner   the one we were started for has gone and a different
                    kind is there: end cleanly, so that the wrapper starts
                    the right source.
    A stuck driver  its program runs but the tuner has gone, it says
                    nothing, or it says "locked" and no picture comes out:
                    stop it. The source's own loop starts it again.
    A stuck tuner   that keeps happening: reset it over USB, which is as
                    near to pulling the plug as can be done from here.

Never touches a tuner that works, and never swaps one that is still
plugged in for another, however much better the other might be.
"""

import fcntl
import glob
import os
import signal
import time

import detect_tuner

USBDEVFS_RESET = 0x5514          # _IO('U', 20), from linux/usbdevice_fs.h
CHECK_SECS = 3.0                 # how often to look
GONE_SECS = 6.0                  # unplugged for this long, not a loose contact
SILENT_SECS = 30.0               # no word from a driver that speaks every second
# Locked and nothing coming out: how long to wait, longer each time it
# happens again, because a carrier with no TV on it looks the same.
NO_PICTURE_SECS = (20.0, 30.0, 60.0, 300.0)
FLOWING_SECS = 30.0              # a picture for this long: whatever it was is over
RESET_EVERY = 3                  # this many quick exits in a row: a USB reset


def fitted(root=None):
    """Every tuner plugged in, as [(kind, USB device node)]."""
    out = []
    pattern = detect_tuner.SYSFS_DEVICES if root is None else os.path.join(
        root, "sys", "bus", "usb", "devices", "*/")
    for d in sorted(glob.glob(pattern)):
        rd = lambda n: detect_tuner._read(os.path.join(d, n))
        low = rd("product").lower()
        kind = next((k for needle, k, _p in detect_tuner.SIGNATURES if needle in low), None)
        if kind is None and (rd("idVendor"), rd("idProduct")) == detect_tuner.FTDI_ID:
            kind = "minitiouner"
        if kind:
            try:
                node = f"/dev/bus/usb/{int(rd('busnum')):03d}/{int(rd('devnum')):03d}"
            except ValueError:
                node = ""
            out.append((kind, node))
    return out


def usb_reset(node):
    try:
        fd = os.open(node, os.O_WRONLY)
        try:
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
        finally:
            os.close(fd)
        return True
    except OSError as e:
        # A device that comes back as a new one says so with ENODEV: done.
        print(f"[tuner] USB reset: {e}")
        return False


def stop_driver(proc, wait=5.0):
    """The whole group: asked first, then made to."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except OSError:
            pass
        end = time.monotonic() + wait
        while proc.poll() is None and time.monotonic() < end:
            time.sleep(0.1)
        if proc.poll() is not None:
            return


class TunerWatch:
    """kind: what this source was started for. swap: called when another
    kind has taken its place. Used by the source's own loop, one thread."""

    def __init__(self, kind, swap, forced=None, root=None):
        self.kind = kind
        self.swap = swap
        # TUNER= in the conf: somebody chose, so nothing here chooses again.
        self.forced = bool(os.environ.get("LYNX_TUNER_FORCED")) if forced is None else forced
        self.root = root
        self.checked = 0.0
        self.gone_since = None
        self.swapped = False
        self.level = 0              # times in a row that a lock gave no picture
        self.dry_since = None
        self.flow_since = None
        self.count = None
        self.quick = 0
        self.fault = ""             # why it was last stopped, for the heartbeat

    def _now(self):
        return time.monotonic()

    def absent(self):
        """Has our tuner been away for a while? Ends us if another is there."""
        now = self._now()
        if self.checked and now - self.checked < CHECK_SECS:
            return False
        self.checked = now
        there = [k for k, _n in fitted(self.root)]
        if self.kind in there or self.forced:
            self.gone_since = None
            return False
        if self.gone_since is None:
            self.gone_since = now
        if now - self.gone_since < GONE_SECS:
            return False
        if there and not self.swapped:
            self.swapped = True
            print(f"[tuner] the {self.kind} has gone and there is a {there[0]}: starting again for it")
            self.swap()
        return True

    def running(self, started, locked, last_word, count):
        """Called while the driver runs. started and last_word: time.time()
        when it started and last said anything. count: pieces of picture
        sent on so far, or None if they don't pass through here. Returns
        why to stop the driver, or ""."""
        now = self._now()
        if self.absent():
            self.fault = "the tuner has been unplugged"
            return self.fault
        if time.time() - max(started, last_word) > SILENT_SECS:
            self.fault = "the tuner driver stopped answering: restarting it"
            self.quick = RESET_EVERY
            return self.fault
        if self.fault and time.time() - started > 15 and not (self.level and locked):
            self.fault = ""                 # it is back; an old lock without a picture has gone
        if count is None:
            return ""
        if count != self.count or not locked:
            if count != self.count and self.count is not None:
                self.flow_since = self.flow_since or now
                if now - self.flow_since > FLOWING_SECS:
                    self.level, self.quick, self.fault = 0, 0, ""
            else:
                self.flow_since = None
            self.count, self.dry_since = count, None
            return ""
        if self.dry_since is None:
            self.dry_since = now
        limit = NO_PICTURE_SECS[min(self.level, len(NO_PICTURE_SECS) - 1)]
        if now - self.dry_since < limit:
            return ""
        self.level += 1
        self.dry_since = self.flow_since = None
        self.quick = RESET_EVERY
        self.fault = "locked, but no picture is coming out of the tuner: restarting it"
        return self.fault

    def before_start(self, last_run):
        """Called before each start but the first, with how long the last run
        lasted: the reset, if it is due."""
        self.quick = self.quick + 1 if last_run < 15 else self.quick
        self.dry_since = self.flow_since = None
        self.absent()
        if self.quick < RESET_EVERY:
            return
        self.quick = 0
        for kind, node in fitted(self.root):
            if kind == self.kind and node:
                print(f"[tuner] resetting the {kind} over USB")
                usb_reset(node)
                time.sleep(2)
                return
