#!/usr/bin/env python3
"""Lynx-Rx's SNMP agent: serves the lynxRx branch of mibs/LYNX-MIB.txt for
snmpd (pass_persist), as Lynx Deck's and Lynx-Tx's agents do for theirs.

snmpd starts this once and talks to it on stdin/stdout. Everything it serves
comes from the receiver's own /api/snmp, "oids": [[oid, type, value]], built
by lynx_app.py (SNMP_SCALARS, snmp_oids()). So the list of objects lives in
the receiver, and a new object needs only an update, never sudo to reinstall
this file. Cached 5 s, so a monitoring system polling every few seconds never
reaches the player itself. If Lynx does not answer, lynxRxState reads
notAnswering(5) and nothing else is served: an alarm, as it should be.

/etc/snmp/snmpd.conf.d/lynx-rx.conf (install/setup_snmp.sh writes it):
  pass_persist .1.3.6.1.4.1.8072.9999.1.2 /usr/bin/python3 /usr/local/lib/lynx-rx/lynx-rx-snmp-agent.py
"""
import json
import sys
import time
import urllib.request

BASE = ".1.3.6.1.4.1.8072.9999.1.2"          # lynxRx
URL = "http://127.0.0.1:8080/api/snmp"
DOWN = {f"{BASE}.1.0": ("integer", 5)}       # lynxRxState = notAnswering

_cache = {"t": 0.0, "v": DOWN}


def oid_key(oid):
    return [int(x) for x in oid.strip(".").split(".")]


def table():
    """{oid: (type, value)}, newest within 5 s."""
    if time.time() - _cache["t"] > 5:
        try:
            with urllib.request.urlopen(URL, timeout=3) as r:
                rows = json.loads(r.read()).get("oids") or []
            t = {}
            for oid, typ, val in rows:
                if str(oid).startswith(BASE + "."):
                    t[str(oid)] = (str(typ), val)
            _cache["v"] = t or DOWN
        except Exception:
            _cache["v"] = DOWN
        _cache["t"] = time.time()
    return _cache["v"]


def reply(*lines):
    sys.stdout.write("\n".join(str(x) for x in lines) + "\n")
    sys.stdout.flush()


def answer(cmd, oid):
    """(oid, type, value) for a get or getnext, or None."""
    if not oid.startswith("."):
        oid = "." + oid
    t = table()
    if cmd == "get":
        return (oid,) + tuple(t[oid]) if oid in t else None
    k = oid_key(oid)
    nxt = min((o for o in t if oid_key(o) > k), key=oid_key, default=None)
    return (nxt,) + tuple(t[nxt]) if nxt else None


def main():
    while True:
        cmd = sys.stdin.readline()
        if not cmd:
            return
        cmd = cmd.strip().lower()
        if cmd == "ping":
            reply("PONG")
        elif cmd in ("get", "getnext"):
            got = answer(cmd, sys.stdin.readline().strip())
            if got is None:
                reply("NONE")
            else:
                reply(*got)
        elif cmd == "set":
            sys.stdin.readline()
            sys.stdin.readline()
            reply("not-writable")
        else:
            reply("NONE")


if __name__ == "__main__":
    main()
