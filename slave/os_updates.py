#!/usr/bin/env python3
"""Debian's security updates, installed by the receiver itself.

A receiver in somebody's loft is never logged in to, so a flaw in a system
package (SRT's own library had two, Debian DSA-6450-1) would stay there for
good. This sets up Debian's unattended-upgrades, once: security updates
only, installed overnight, never a restart of the Pi.

lynx_wifi.py (root, every 30 s) calls check() while the hub is heard, so a
receiver already in use gets this with an ordinary Update. A new card has it
from the start: slave/card/in-image.sh runs this file with --install.

Raspberry Pi's own packages (the kernel, the Wi-Fi firmware, its build of
OpenSSL) are left alone: they aren't in Debian's security archive, and a
kernel that doesn't start needs a visit.

Standard library only.
"""

import argparse
import os
import subprocess
import sys
import time

VERSION = "1"                   # raise it to have every receiver set this up again
DONE = "/var/lib/lynx-os-updates/done"
TRIED = "/var/lib/lynx-os-updates/tried"
RETRY_SECS = 6 * 3600
UNIT = "lynx-os-updates"

# "52": after the package's own 50unattended-upgrades, whose list it empties.
FILES = {
    "/etc/apt/apt.conf.d/52lynx-security": '''// Written by slave/os_updates.py: security updates only.
#clear Unattended-Upgrade::Origins-Pattern;
#clear Unattended-Upgrade::Allowed-Origins;
Unattended-Upgrade::Origins-Pattern {
    "origin=Debian,codename=${distro_codename}-security,label=Debian-Security";
};
Unattended-Upgrade::MinimalSteps "true";
Unattended-Upgrade::Automatic-Reboot "false";
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
''',
    # A program goes on using the old library until it starts again. Only
    # when that has happened: a restart costs half a minute of picture.
    "/etc/systemd/system/apt-daily-upgrade.service.d/lynx.conf": '''[Service]
ExecStartPost=-/usr/bin/python3 -B {here}/os_updates.py --restart-if-stale
''',
}


def log(msg):
    print(msg, flush=True)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path + ".tmp", 0o644)
    os.replace(path + ".tmp", path)


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def check():
    """Called often: starts the set-up if it is still to do. In a unit of its
    own, because it takes minutes on a Pi Zero and the caller can't wait."""
    if read(DONE) == VERSION:
        return False
    try:
        since = time.time() - os.path.getmtime(TRIED)
    except OSError:
        since = RETRY_SECS
    if 0 <= since < RETRY_SECS:
        return False
    write(TRIED, VERSION + "\n")
    r = subprocess.run(["systemd-run", "--unit", UNIT, "--collect", "--quiet", "-p", "Nice=10",
                        "/usr/bin/python3", "-B", "-u", os.path.abspath(__file__), "--install"],
                       capture_output=True, text=True, timeout=30)
    log(f"setting up Debian's security updates (journalctl -u {UNIT})" if r.returncode == 0
        else f"couldn't start setting up security updates: {(r.stderr or r.stdout).strip()}")
    return r.returncode == 0


def install():
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", APT_LISTCHANGES_FRONTEND="none")
    # The first is for a power cut in the middle of an earlier try.
    for cmd in (["dpkg", "--configure", "-a"],
                ["apt-get", "-qq", "-o", "DPkg::Lock::Timeout=300", "update"],
                ["apt-get", "-qq", "-y", "-o", "DPkg::Lock::Timeout=300", "-o", "Dpkg::Options::=--force-confold",
                 "install", "--no-install-recommends", "unattended-upgrades"]):
        r = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL)
        if r.returncode:
            log(f"{' '.join(cmd[:1] + cmd[-1:])} failed ({r.returncode}): trying again in {RETRY_SECS // 3600} hours")
            return 1
    here = os.path.dirname(os.path.abspath(__file__))
    for path, text in FILES.items():
        write(path, text.replace("{here}", here))
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    # Not --now where nothing runs (building a card).
    now = [] if os.environ.get("SYSTEMD_OFFLINE") else ["--now"]
    r = subprocess.run(["systemctl", "enable", *now, "apt-daily.timer", "apt-daily-upgrade.timer"])
    if r.returncode:
        return 1
    write(DONE, VERSION + "\n")
    log("Debian's security updates now install by themselves")
    return 0


def stale(pid, proc="/proc"):
    """Is this process using a library that has been replaced since?"""
    try:
        with open(f"{proc}/{pid}/maps") as f:
            return any(".so" in line and line.rstrip().endswith("(deleted)") for line in f)
    except OSError:
        return False


def restart_if_stale(cgroup="/sys/fs/cgroup/system.slice/lynx-slave.service/cgroup.procs"):
    if any(stale(pid) for pid in read(cgroup).split()):
        log("a library the receiver uses was updated: restarting it")
        return subprocess.run(["systemctl", "restart", "lynx-slave"]).returncode
    return 0


def main():
    ap = argparse.ArgumentParser(description="Debian's security updates on a Remote Rx. Run by lynx_wifi.py.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--install", action="store_true")
    g.add_argument("--restart-if-stale", action="store_true")
    a = ap.parse_args()
    return install() if a.install else restart_if_stale()


if __name__ == "__main__":
    sys.exit(main())
