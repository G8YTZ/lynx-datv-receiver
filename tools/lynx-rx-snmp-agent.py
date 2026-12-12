#!/usr/bin/env python3
"""Lynx-Rx's SNMP agent: serves the lynxRx branch of mibs/LYNX-MIB.txt for
snmpd (pass_persist), as Lynx Deck's and Lynx-Tx's agents do for theirs.

snmpd starts this once and talks to it on stdin/stdout. The values come from
the receiver's own /api/snmp (snmp_values() in lynx_app.py), cached 5 s, so
a monitoring system polling every few seconds never reaches the player
itself. If Lynx does not answer, lynxRxState reads notAnswering(5) and the
rest reads empty or zero: an alarm, as it should be.

/etc/snmp/snmpd.conf.d/lynx-rx.conf (install/setup_snmp.sh writes it):
  pass_persist .1.3.6.1.4.1.8072.9999.1.2 /usr/bin/python3 /usr/local/lib/lynx-rx/lynx-rx-snmp-agent.py
"""
import json
import sys
import time
import urllib.request

BASE = ".1.3.6.1.4.1.8072.9999.1.2"          # lynxRx
URL = "http://127.0.0.1:8080/api/snmp"

# column: (key in /api/snmp, pass_persist type, value when Lynx is down)
SCALARS = {
    1: ("state", "integer", 5),
    2: ("mode", "string", ""),
    3: ("source", "string", ""),
    4: ("callsign", "string", ""),
    5: ("operator", "string", ""),
    6: ("locator", "string", ""),
    7: ("tuned_khz", "gauge", 0),
    8: ("tuned_sr", "gauge", 0),
    9: ("frequency_khz", "gauge", 0),
    10: ("symbol_rate", "gauge", 0),
    11: ("mer_centi", "integer", 0),
    12: ("margin_centi", "integer", 0),
    13: ("level_deci", "integer", 0),
    14: ("modcod", "string", ""),
    15: ("video", "string", ""),
    16: ("audio", "string", ""),
    17: ("tuner_online", "truth", False),
    18: ("diversity", "truth", False),
    19: ("tri_watch", "truth", False),
    20: ("player_restarts", "counter", 0),
    21: ("cpu_temp_deci", "integer", 0),
    22: ("fan_pct", "gauge", 0),
    23: ("uptime_s", "gauge", 0),
    24: ("cpu_load_pct", "gauge", 0),
    25: ("disk_free_mb", "gauge", 0),
    26: ("version", "string", "unknown"),
    27: ("batc_online", "truth", False),
    28: ("remotes", "gauge", 0),
    29: ("remotes_down", "gauge", 0),
}
# lynxRxRemoteTable (30), entry 1: column -> (row key, type)
REMOTE_COLUMNS = {
    1: ("index", "integer"),
    2: ("name", "string"),
    3: ("state", "integer"),
    4: ("callsign", "string"),
    5: ("frequency_khz", "gauge"),
    6: ("locator", "string"),
    7: ("sr", "gauge"),
}

_cache = {"t": 0.0, "v": None}


def values():
    if time.time() - _cache["t"] > 5:
        try:
            with urllib.request.urlopen(URL, timeout=3) as r:
                _cache["v"] = json.loads(r.read())
        except Exception:
            _cache["v"] = None
        _cache["t"] = time.time()
    return _cache["v"]


def typed(typ, v):
    if typ == "truth":
        return "integer", 1 if v else 2
    if typ == "counter":
        return typ, int(v or 0) % (1 << 32)
    if typ == "gauge":
        return typ, max(0, int(v or 0))
    if typ == "integer":
        return typ, int(v or 0)
    s = str(v if v is not None else "")
    return "string", s.replace("\n", " ")


def table():
    """{oid: (type, value)} for everything there is to serve now."""
    v = values()
    out = {}
    for n, (key, typ, down) in SCALARS.items():
        out[f"{BASE}.{n}.0"] = typed(typ, down if v is None else v.get(key, down))
    for row in (v or {}).get("remote_rows") or []:
        idx = int(row.get("index") or 0)
        if idx < 1:
            continue
        for col, (key, typ) in REMOTE_COLUMNS.items():
            out[f"{BASE}.30.1.{col}.{idx}"] = typed(typ, row.get(key))
    return out


def oid_key(oid):
    return [int(x) for x in oid.strip(".").split(".")]


def reply(*lines):
    sys.stdout.write("\n".join(str(x) for x in lines) + "\n")
    sys.stdout.flush()


def answer(cmd, oid):
    """(oid, type, value) for a get or getnext, or None."""
    if not oid.startswith("."):
        oid = "." + oid
    t = table()
    if cmd == "get":
        return (oid,) + t[oid] if oid in t else None
    k = oid_key(oid)
    nxt = min((o for o in t if oid_key(o) > k), key=oid_key, default=None)
    return (nxt,) + t[nxt] if nxt else None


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
