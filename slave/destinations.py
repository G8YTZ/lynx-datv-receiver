"""Where a Remote Rx sends its pictures: up to three receivers, in order.

(G8YTZ, 16 Dec 2026.) One LYNX_HOST meant one receiver: if that receiver
was off, or its site lost its internet, the Remote Rx went on calling it
for ever. Now it holds a list, and sends its video to the first receiver
in the list that is answering, moving down the list when one stops and
back up when a better one has been answering steadily.

How "answering" is known. The heartbeat goes to EVERY receiver in the
list (a few hundred bytes every two seconds each), and a receiver that
knows about lists replies to each heartbeat with LYNXACK1. The video,
which is the costly part, goes to the active one only. A receiver too old
to reply never answers, so:

- With nothing answering at all, the first in the list stays active: on a
  list of one, or with older receivers, this is exactly the old
  behaviour, and silence is never a reason to move (UPDATE-DISCIPLINE
  rule 8).
- Mixing an old receiver and a new one in the same list would look like
  the old one being down. Every receiver in a list needs this version.

Settings and update commands are taken only from the active receiver, so
two receivers holding different settings cannot tug the Remote Rx between
them.

Pure Python, no third-party imports, and nothing here can stop the
heartbeat: every failure costs a decision, never the thread.
"""

import re
import socket
import time

ACK_MAGIC = b"LYNXACK1"

# How long without a reply before a receiver counts as gone, and how long a
# better receiver must answer before the Remote Rx goes back to it. The
# second is longer so that a receiver which is restarting, or a link that
# flickers, does not bounce the pictures back and forth.
DOWN_AFTER_S = 10.0
BACK_AFTER_S = 30.0
RESOLVE_EVERY_S = 60.0

MAX_SENT = 3          # what a receiver may send; the conf's own come after

_HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")


def clean_hosts(raw, limit=MAX_SENT):
    """A list of host names or IPv4 addresses from a list or a string
    ("a, b c"), in order, duplicates and junk dropped. None if raw is
    None (meaning "not given")."""
    if raw is None:
        return None
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[\s,;]+", str(raw))
    out = []
    for h in items:
        h = str(h).strip()
        if h and _HOST.match(h) and h not in out:
            out.append(h)
    return out[:limit]


def merge(sent, conf):
    """The receiver's list first, then the conf's own as a last resort.

    The conf is what the owner set when the card was built, so a list
    pushed by mistake (a typo, a receiver since retired) can never leave a
    Remote Rx with nowhere it can reach: it works down to the address it
    was installed with.
    """
    out = []
    for h in list(sent or []) + list(conf or []):
        if h and h not in out:
            out.append(h)
    return out or list(conf or [])


class Destinations:
    def __init__(self, hosts, clock=time.monotonic, resolve=None):
        self.hosts = list(hosts)
        self.clock = clock
        self._resolve = resolve or _resolve_ipv4
        now = clock()
        self.started = now
        self.last_reply = [None] * len(self.hosts)
        self.answering_since = [None] * len(self.hosts)
        self.addrs = [set() for _ in self.hosts]
        self.resolved_at = None
        self.active = 0
        self.on_switch = []     # callables(host), e.g. the SRT sender's retarget
        self.switches = 0

    # -- what the rest of the Remote Rx asks --------------------------------
    @property
    def host(self):
        return self.hosts[self.active]

    def several(self):
        return len(self.hosts) > 1

    def heartbeat_targets(self):
        """(host, the DST line for it): every receiver in the list."""
        out = []
        for i, h in enumerate(self.hosts):
            if i == self.active:
                out.append((h, f"DST active {i + 1}/{len(self.hosts)} {h}"))
            else:
                out.append((h, f"DST standby {i + 1}/{len(self.hosts)} {self.host}"))
        return out

    def is_active_addr(self, ip):
        """May a packet from this address configure or update us? Only
        from the active receiver when there are several; from anywhere
        when there is one, as before."""
        if not self.several():
            return True
        self.refresh_addrs()
        return ip in self.addrs[self.active] or ip == self.hosts[self.active]

    # -- what the socket reader tells us ------------------------------------
    def note_reply(self, ip):
        """Any packet from a receiver in the list (an ACK, settings, an
        update) shows it is there."""
        self.refresh_addrs()
        now = self.clock()
        for i, h in enumerate(self.hosts):
            if ip == h or ip in self.addrs[i]:
                if self.last_reply[i] is None or now - self.last_reply[i] > DOWN_AFTER_S:
                    self.answering_since[i] = now
                self.last_reply[i] = now

    # -- the decision, once per heartbeat -----------------------------------
    def answering(self, i, now=None):
        now = self.clock() if now is None else now
        t = self.last_reply[i]
        return t is not None and now - t <= DOWN_AFTER_S

    def tick(self):
        """Choose the active receiver. Returns the new host if it changed."""
        if not self.several():
            return None
        now = self.clock()
        if not any(t is not None for t in self.last_reply):
            return None          # nobody has ever answered: stay first in list
        want = self.active
        if not self.answering(self.active, now):
            # Gone (or never answered) for DOWN_AFTER_S: the first in the
            # list that is answering. With none answering, stay put: the
            # SRT sender keeps calling, and moving achieves nothing.
            gone_for = now - (self.last_reply[self.active] or self.started)
            if gone_for > DOWN_AFTER_S:
                for i in range(len(self.hosts)):
                    if self.answering(i, now):
                        want = i
                        break
        else:
            # Healthy: go back up only to a better one that has been
            # answering steadily for BACK_AFTER_S.
            for i in range(self.active):
                since = self.answering_since[i]
                if self.answering(i, now) and since is not None and now - since >= BACK_AFTER_S:
                    want = i
                    break
        if want == self.active:
            return None
        old = self.hosts[self.active]
        self.active = want
        self.switches += 1
        print(f"[dest] {old} -> {self.host} "
              f"({'not answering' if not self.answering(self.hosts.index(old), now) else 'a better receiver is back'})",
              flush=True)
        for fn in list(self.on_switch):
            try:
                fn(self.host)
            except Exception as e:      # a switch must never stop the heartbeat
                print(f"[dest] could not move to {self.host}: {e}", flush=True)
        return self.host

    def refresh_addrs(self, force=False):
        now = self.clock()
        if not force and self.resolved_at is not None and now - self.resolved_at < RESOLVE_EVERY_S:
            return
        self.resolved_at = now
        for i, h in enumerate(self.hosts):
            try:
                found = self._resolve(h)
            except Exception:
                found = None
            if found:                   # keep the last good answer on a DNS failure
                self.addrs[i] = set(found)


def _resolve_ipv4(host):
    return {ai[4][0] for ai in socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)}


def is_ack(data):
    return data[:len(ACK_MAGIC)] == ACK_MAGIC
