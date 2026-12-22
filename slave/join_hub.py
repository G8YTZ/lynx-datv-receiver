#!/usr/bin/env python3
"""Join this Remote Rx to a Lynx-Edge hub: one command, no copying.

    sudo python3 join_hub.py hub.example.org          (control port 9930)
    sudo python3 join_hub.py hub.example.org:9930

It asks the hub to join and shows a six-digit code. The same code shows on
the hub's web page, under Remote receivers, waiting to join: check that the
two match, give it a stream name and approve it there. The hub then sends
this receiver its stream name, SRT passphrase, hub key and settings,
encrypted to this receiver, and they are written into /etc/lynx-slave.conf
before lynx-slave is restarted. From then on the hub's page manages it.

The code is what makes this safe on an open port: both ends make a fresh
key pair and agree a secret (X25519), and the code is worked out from
both public keys. Anyone in the middle would have to swap a key, and the
two codes would then not match. Anyone can ask to join; nothing joins
until someone approves it on the page.

The conf is repaired on the way: any line that is not a comment or a
setting this Remote Rx knows is dropped (a copy of the old file is kept
beside it), so a command pasted into it by mistake stops doing harm.

Standard library only: a Remote Rx may have nothing else installed.
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time

sys.dont_write_bytecode = True     # runs as root, in a checkout that must stay the user's (see updater.py)

CONF = "/etc/lynx-slave.conf"
SETTINGS = "/var/lib/lynx-slave/settings.json"
DEFAULT_CONTROL_PORT = 9930
WAIT_MINUTES = 30

# Every setting the wrapper (slave/lynx-slave) reads. Keep in step with it.
KNOWN = ("LYNX_HOST FREQ SR NAME LOCATOR STATUS_PORT VIDEO_PORT QUALITY_PORT INTERVAL "
         "TRANSPORT SRT_PORT SRT_LATENCY KEY LOCAL HUB_NAME HUB_CONTROL_PORT SRT_PASSPHRASE "
         "HUB_KEY TUNER INPUT LYNX_SLAVE_DIR PICOTUNER_DIR").split()
SETTING_RE = re.compile(r"^\s*([A-Z_][A-Z0-9_]*)=(.*)$")
SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9 ._:/@+-]{0,100}$")

# ------------------------------------------------------------------ X25519
# RFC 7748, in plain Python: one key agreement per join, so speed and
# constant time do not matter here.
_P = 2 ** 255 - 19


def x25519(k: bytes, u: bytes) -> bytes:
    k = bytearray(k)
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    n = int.from_bytes(k, "little")
    x1 = int.from_bytes(u, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in reversed(range(255)):
        bit = (n >> t) & 1
        swap ^= bit
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b = x2 + z2, x2 - z2
        aa, bb = a * a % _P, b * b % _P
        e = aa - bb
        c, d = x3 + z3, x3 - z3
        da, cb = d * a % _P, c * b % _P
        x3, z3 = (da + cb) ** 2 % _P, x1 * (da - cb) ** 2 % _P
        x2, z2 = aa * bb % _P, e * (aa + 121665 * e) % _P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")


def keypair():
    priv = secrets.token_bytes(32)
    return priv, x25519(priv, (9).to_bytes(32, "little"))


def join_code(rx_pub: bytes, hub_pub: bytes) -> str:
    d = hashlib.sha256(b"lynx-join-code" + rx_pub + hub_pub).digest()
    n = int.from_bytes(d[:4], "big") % 1000000
    return f"{n // 1000:03d} {n % 1000:03d}"


def join_keys(shared: bytes, rx_pub: bytes, hub_pub: bytes):
    prk = hmac.new(b"lynx-join-1", shared + rx_pub + hub_pub, hashlib.sha256).digest()
    return (hmac.new(prk, b"enc\x01", hashlib.sha256).digest(),
            hmac.new(prk, b"mac\x01", hashlib.sha256).digest())


def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out = b""
    i = 0
    while len(out) < n:
        out += hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        i += 1
    return out[:n]


def open_sealed(enc: bytes, mac: bytes, msg: dict) -> bytes:
    nonce, ct, tag = bytes.fromhex(msg["n"]), bytes.fromhex(msg["ct"]), bytes.fromhex(msg["tag"])
    if not hmac.compare_digest(hmac.new(mac, nonce + ct, hashlib.sha256).digest(), tag):
        raise ValueError("does not check out")
    return bytes(a ^ b for a, b in zip(ct, _stream(enc, nonce, len(ct))))


# ------------------------------------------------------------------ the conf
def unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


def read_conf(path: str):
    """The conf's lines, and its settings as a dict."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    vals = {}
    for line in lines:
        m = SETTING_RE.match(line)
        if m and m.group(1) in KNOWN:
            vals[m.group(1)] = unquote(m.group(2))
    return lines, vals


def repaired(lines):
    """Only comments, blank lines and known settings survive."""
    keep, dropped = [], []
    for i, line in enumerate(lines, 1):
        s = line.strip()
        m = SETTING_RE.match(line)
        if not s or s.startswith("#") or (m and m.group(1) in KNOWN):
            keep.append(line)
        else:
            dropped.append((i, line))
    return keep, dropped


def with_settings(lines, new: dict):
    out, done = [], set()
    for line in lines:
        m = SETTING_RE.match(line)
        if m and m.group(1) in new:
            if m.group(1) in done:
                continue                 # a second copy of it: the new one stands alone
            out.append(f'{m.group(1)}="{new[m.group(1)]}"')
            done.add(m.group(1))
        else:
            out.append(line)
    added = [k for k in new if k not in done]
    if added:
        out.append("")
        out.append(f"# Joined to the hub {time.strftime('%Y-%m-%d %H:%M')}")
        out += [f'{k}="{new[k]}"' for k in added]
    return out


def service_user():
    try:
        u = subprocess.run(["systemctl", "show", "-p", "User", "--value", "lynx-slave"],
                           capture_output=True, text=True, timeout=10).stdout.strip()
        return u or None
    except (OSError, subprocess.SubprocessError):
        return None


def write_conf(path: str, lines, backup: bool):
    if backup and os.path.exists(path):
        bak = f"{path}.bak-{time.strftime('%Y%m%d%H%M%S')}"
        with open(path, "rb") as f, open(bak, "wb") as g:
            g.write(f.read())
        os.chmod(bak, 0o600)
        print(f"  Kept the old conf as {bak}")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines).rstrip("\n") + "\n")
        f.flush()
        os.fsync(f.fileno())
    # It holds secrets now: readable by root and by the service's own group.
    os.chmod(tmp, 0o640)
    user = service_user()
    if user and os.geteuid() == 0:
        try:
            import pwd
            os.chown(tmp, 0, pwd.getpwnam(user).pw_gid)
        except (KeyError, OSError):
            os.chmod(tmp, 0o644)
    else:
        os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# ------------------------------------------------------------------ joining
def about_me(vals: dict) -> dict:
    """What the hub's page shows beside the code, so it can be recognised."""
    saved = {}
    try:
        with open(SETTINGS) as f:
            saved = json.load(f) or {}
    except (OSError, ValueError):
        pass
    me = {"v": 1, "host": socket.gethostname()[:40]}
    for k, src, cast in (("name", "NAME", str), ("locator", "LOCATOR", str),
                         ("freq_khz", "FREQ", int), ("sr", "SR", int),
                         ("srt_latency", "SRT_LATENCY", int), ("had", "HUB_NAME", str)):
        v = saved.get(k) if k in ("name", "locator", "freq_khz", "sr", "srt_latency") else None
        if v in (None, ""):
            v = vals.get(src, "")
        try:
            v = cast(v) if v != "" else None
        except ValueError:
            v = None
        if v not in (None, ""):
            me[k] = v if not isinstance(v, str) else v[:40]
    # Which tuner is fitted, so the hub's page asks for a symbol rate or
    # (Knucker) a bandwidth from the start. TUNER in the conf wins, as it
    # does in lynx-slave.
    kind = str(vals.get("TUNER", "") or "").strip().lower()
    if not kind:
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import detect_tuner
            kind, _, found = detect_tuner.detect()
            kind = kind if found else ""
        except Exception:
            kind = ""
    if kind in ("minitiouner", "knucker", "picotuner"):
        me["tuner"] = kind
    return me


def resolve(host: str, port: int):
    return socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4]


CODE_FILE = "/etc/lynx-join-code"     # the hub's members' joining code, root only

# The joining code ("Enigma code", Justin, 22 Dec 2026): where the hub is,
# and the proof of membership, in one code a member types (sent to them by
# the hub's admin; the hub's address is then in no image or file anyone can
# download). 20 bytes: version 1, IPv4 address, control port, 12 random bytes
# (96 bits: not to be guessed, even offline from a captured request), first
# byte of sha256 of those 19; written as 35 letters A-Z (base 26), in groups
# of five like an Enigma message. Case, spaces and dashes don't matter.
CODE_LETTERS = 35


def norm_join_code(text: str) -> str:
    return re.sub(r"[\s-]", "", str(text or "")).upper()


def make_join_code(ip: str, port: int, secret: bytes) -> str:
    if len(secret) != 12:
        raise ValueError("12 random bytes")
    b = bytes([1]) + socket.inet_aton(ip) + int(port).to_bytes(2, "big") + secret
    b += hashlib.sha256(b).digest()[:1]
    n, out = int.from_bytes(b, "big"), ""
    for _ in range(CODE_LETTERS):
        n, d = divmod(n, 26)
        out = chr(65 + d) + out
    return " ".join(out[i:i + 5] for i in range(0, CODE_LETTERS, 5))


def read_join_code(text: str):
    """(host, port, normalised code) from a typed code; ValueError if it
    isn't one (a mistyped letter fails the check byte)."""
    c = norm_join_code(text)
    if len(c) != CODE_LETTERS or not re.match(r"^[A-Z]+$", c):
        raise ValueError(f"an Enigma code is {CODE_LETTERS} letters, in groups of five, as the hub's admin sent it")
    n = 0
    for ch in c:
        n = n * 26 + ord(ch) - 65
    if n >> 160:
        raise ValueError("that Enigma code has a mistake in it: check each letter")
    b = n.to_bytes(20, "big")
    if b[0] != 1 or hashlib.sha256(b[:19]).digest()[:1] != b[19:]:
        raise ValueError("that Enigma code has a mistake in it: check each letter")
    return socket.inet_ntoa(b[1:5]), int.from_bytes(b[5:7], "big"), c


def _auth(key: str, *parts: str) -> str:
    return hmac.new(key.encode(), "\n".join(parts).encode(), hashlib.sha256).hexdigest()


def identity(state: str = ""):
    """This request's id and key pair. With a state file they are kept, so a
    receiver switched off and on while it waits is still the same request,
    with the same code, on the hub's page."""
    try:
        with open(state) as f:
            d = json.load(f)
        jid, priv = str(d["id"]), bytes.fromhex(d["priv"])
        if re.match(r"^[0-9a-f]{16}$", jid) and len(priv) == 32:
            return jid, priv, x25519(priv, (9).to_bytes(32, "little"))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    jid = secrets.token_hex(8)
    priv, pub = keypair()
    if state:
        try:
            fd = os.open(state, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"id": jid, "priv": priv.hex()}, f)
        except OSError as e:
            print(f"  Could not keep this request in {state}: {e}")
    return jid, priv, pub


def join(host: str, port: int, me: dict, hub_key: str = "", auto: bool = False,
         wait_min: float = WAIT_MINUTES, member_code: str = "", state: str = ""):
    """Ask, show the code, wait for the hub's answer.

    With the hub key this receiver already has, the request is signed: a
    hub that still knows the key (now or as an earlier one) lets it back
    in by itself with its current details, and proves it with the same
    key, so no code needs checking. auto: no one is watching, so only an
    answer proved that way is taken (when there is a key to prove it)."""
    jid, priv, pub = identity(state)
    me = dict(me, pub=pub.hex())
    if hub_key:
        me["auth"] = _auth(hub_key, "lynx-join-auth", jid, pub.hex())
    if member_code:
        # Proves this receiver was given the hub's members' joining code,
        # without sending the code: the hub ignores requests that can't.
        me["member"] = _auth(re.sub(r"[\s-]", "", member_code).upper(), "lynx-join-member", jid, pub.hex())
    hello = f"LXH1 join {jid}\n{json.dumps(me, separators=(',', ':'))}".encode()
    addr = resolve(host, port)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(3)
    hub_pub, keys, code = None, None, None
    deadline = time.time() + wait_min * 60
    said_no_answer = False
    print(f"  Asking {host} (port {port}) to let this receiver join...")
    last_resolve = time.time()
    while time.time() < deadline:
        if time.time() - last_resolve > 60:
            try:
                addr = resolve(host, port)
            except OSError:
                pass
            last_resolve = time.time()
        try:
            s.sendto(hello, addr)
        except OSError as e:
            print(f"  Could not send ({e}); trying again")
            time.sleep(3)
            continue
        try:
            data, src = s.recvfrom(4096)
        except socket.timeout:
            if not code and not said_no_answer:
                print("  No answer yet. A hub ignores a receiver without its Enigma code (the joining code):"
                      + (" is the code right?" if member_code else " give it after the hub's name.")
                      + " Is the hub set up with a control port?")
                said_no_answer = True
            continue
        if src[0] != addr[0]:
            continue                    # only the hub may answer
        try:                            # the hub answers: this network reaches it
            with open("/dev/shm/lynx-slave-hub-seen", "w") as f:
                f.write(f"{time.time():.0f}\n")
        except OSError:
            pass
        head, _, body = data.decode("utf-8", "replace").partition("\n")
        parts = head.split()
        if len(parts) != 3 or parts[0] != "LXH1" or parts[2] != jid:
            continue
        try:
            msg = json.loads(body) if body.strip() else {}
        except ValueError:
            continue
        if parts[1] in ("wait", "welcome"):
            try:
                theirs = bytes.fromhex(msg.get("pub", ""))
            except ValueError:
                continue
            if len(theirs) != 32:
                continue
            if hub_pub is not None and theirs != hub_pub and parts[1] == "wait":
                # The hub was restarted, and has a new key for this request:
                # a new code on both sides, checked by eye as the first was.
                print("  The hub has started this request afresh: the code has changed")
                hub_pub = None
            if hub_pub is None:
                hub_pub = theirs
                shared = x25519(priv, hub_pub)
                keys = join_keys(shared, pub, hub_pub)
                code = join_code(pub, hub_pub)
                if auto:
                    print(f"  Asking to join again by itself (code {code})")
                    continue
                print()
                print(f"      Code:  {code}")
                print()
                print("  On the hub's web page, under Remote receivers, this receiver is")
                print("  waiting to join with the same code. Check the codes match, give")
                print("  it a stream name and press Approve. Waiting (Ctrl-C to give up)...")
            elif theirs != hub_pub:
                continue                # not the hub that gave us the code
            if parts[1] == "welcome":
                proved = bool(hub_key) and hmac.compare_digest(
                    str(msg.get("auth", "")), _auth(hub_key, "lynx-join-hub", jid, pub.hex() + hub_pub.hex()))
                if auto and hub_key and not proved:
                    print("  An approval came that the hub couldn't prove with this receiver's"
                          " hub key: ignored, still asking")
                    time.sleep(3)
                    continue
                try:
                    return json.loads(open_sealed(keys[0], keys[1], msg))
                except (ValueError, KeyError) as e:
                    print(f"  An approval came that {e}: ignored")
                    continue
            time.sleep(3)
        elif parts[1] == "refused":
            print("  The hub's page refused this receiver.")
            return None
        elif parts[1] == "nocode" and not hub_key:
            print("  The hub says the Enigma code isn't right: ask its admin for the current one.")
            raise SystemExit(4)
    print(f"  Nobody approved it in {wait_min:g} minutes." + ("" if auto else " Run this again to retry."))
    return None


def checked(w: dict) -> dict:
    """The hub's answer, as conf settings. Every value is checked to be a
    plain word or number before it goes into the conf."""
    name = str(w["hub_name"])
    if not re.match(r"^[a-z0-9_-]{1,40}$", name):
        raise ValueError("stream name")
    new = {"TRANSPORT": "srt", "HUB_NAME": name, "SRT_PORT": int(w["srt_port"]),
           "HUB_CONTROL_PORT": int(w["control_port"]),
           "SRT_PASSPHRASE": str(w["srt_passphrase"]), "HUB_KEY": str(w["hub_key"])}
    st = w.get("settings") or {}
    for k, src, cast in (("FREQ", "freq_khz", int), ("SR", "sr", int), ("NAME", "name", str),
                         ("LOCATOR", "locator", str), ("SRT_LATENCY", "srt_latency", int)):
        if st.get(src) not in (None, ""):
            new[k] = cast(st[src])
            if cast is str:              # a site name may have any character: keep the plain ones
                new[k] = re.sub(r"[^A-Za-z0-9 ._:/@+-]", "", new[k])[:60]
    for k, v in new.items():
        if not SAFE_VALUE_RE.match(str(v)) or (k in ("SRT_PASSPHRASE", "HUB_KEY") and " " in str(v)):
            raise ValueError(k)
    return {k: str(v) for k, v in new.items()}


def main() -> int:
    ap = argparse.ArgumentParser(description="Join this Remote Rx to a Lynx-Edge hub.")
    ap.add_argument("hub", nargs="?", default="",
                    help="the hub's address, such as hub.example.org or hub.example.org:9930 (--auto: from the conf)")
    ap.add_argument("--auto", action="store_true",
                    help="unattended, by lynx-wifi when the hub has stopped taking this receiver:"
                         " ask again with the details in the conf")
    ap.add_argument("--wait", type=float, default=WAIT_MINUTES, help="minutes to wait for an answer")
    ap.add_argument("--conf", default=CONF)
    ap.add_argument("--state", default="", help="keep this request here, so it is the same one if run again")
    ap.add_argument("--no-restart", action="store_true", help="write the conf, don't restart lynx-slave")
    ap.add_argument("--code", default="", help="the hub's members' joining code (else from " + CODE_FILE + ")")
    a = ap.parse_args()
    lines, vals = read_conf(a.conf)
    if a.auto and not a.hub:
        # Where the hub last said it is, as lynx-slave itself uses it.
        saved = {}
        try:
            with open(SETTINGS) as f:
                saved = json.load(f) or {}
        except (OSError, ValueError):
            pass
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from remote_common import hub_hosts, hub_host_index
        hosts = hub_hosts(saved, vals.get("LYNX_HOST", ""))
        port = saved.get("hub_control_port") or vals.get("HUB_CONTROL_PORT") or DEFAULT_CONTROL_PORT
        a.hub = f"{hosts[hub_host_index() % len(hosts)]}:{port}"
    if not a.hub and a.code:
        try:
            h_, p_, _ = read_join_code(a.code)
        except ValueError as e:
            print(f"  {e}", file=sys.stderr)
            return 4
        a.hub = f"{h_}:{p_}"
    if not a.hub:
        ap.error("which hub? For example: hub.example.org")
    host, _, p = a.hub.partition(":")
    port = int(p) if p else DEFAULT_CONTROL_PORT
    if not re.match(r"^[A-Za-z0-9.-]{1,100}$", host):
        print("The hub's address should be a name or address, such as hub.example.org", file=sys.stderr)
        return 2
    if os.geteuid() != 0 and a.conf == CONF:
        print("Run it with sudo: it writes /etc/lynx-slave.conf", file=sys.stderr)
        return 2

    if vals.get("LOCAL") == "yes":
        print("This is a local Remote Rx (LOCAL=yes): it feeds the Lynx on this box,"
              " not a hub.", file=sys.stderr)
        return 2
    keep, dropped = repaired(lines)
    if dropped:
        print(f"Repairing {a.conf}: these lines are not settings and were taken out:")
        for i, line in dropped:
            print(f"  line {i}: {line[:70]}")
        write_conf(a.conf, keep, backup=True)
        lines = keep

    code = re.sub(r"[\s-]", "", a.code).upper()     # as the hub reads it: case, spaces, dashes don't matter
    if not code:
        try:
            with open(CODE_FILE) as f:
                code = f.read().strip()
        except OSError:
            pass
    elif os.geteuid() == 0:
        # Kept for asking again later (a hub that has lost this receiver).
        fd = os.open(CODE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(code + "\n")
    w = join(host, port, about_me(vals), vals.get("HUB_KEY", ""), a.auto, a.wait, code, a.state)
    if not w:
        return 1
    try:
        new = checked(w)
    except (KeyError, ValueError, TypeError) as e:
        print(f"The hub's answer had a bad value ({e}); nothing changed.", file=sys.stderr)
        return 1
    # The hub's own name when it gives one: an address taken from a joining
    # code would strand this receiver if the hub's address changed.
    named = str(w.get("hub_host") or ((w.get("settings") or {}).get("hub_hosts") or [""])[0] or "")
    new["LYNX_HOST"] = named if re.match(r"^[A-Za-z0-9.-]{1,100}$", named) else host
    if a.auto and all(vals.get(k, "") == v for k, v in new.items() if k not in ("FREQ", "SR", "NAME", "LOCATOR", "SRT_LATENCY")):
        print("  The hub's details are the ones this receiver has: nothing to change.")
        return 0
    write_conf(a.conf, with_settings(lines, new), backup=not dropped)
    print(f"  Approved as {new['HUB_NAME']}: {a.conf} updated.")
    if a.state:
        try:
            os.remove(a.state)           # done with: a later request is a new one
        except OSError:
            pass
    # Settings saved from an earlier repeater would win over the conf;
    # the hub sends its own as soon as the receiver calls in.
    if not a.no_restart:
        subprocess.run(["systemctl", "restart", "lynx-slave"], check=False)
        print("  lynx-slave restarted. It shows on the hub's page within a minute.")
        print("  Follow it with:  journalctl -u lynx-slave -f")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nGave up; nothing changed beyond any repair.")
        sys.exit(1)
