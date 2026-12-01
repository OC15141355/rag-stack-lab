"""Shared helpers for the Phase C PoC services (stdlib only).

HTTP client/server helpers, JSON logging with key-value scrubbing, a tiny Prometheus registry,
RS256 JWT verification (public-key operation only), and a minimal PostgreSQL wire-protocol client
(SCRAM-SHA-256 / md5 / cleartext auth, simple + extended query). Nothing here prints secret values.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# A Bifrost virtual key value. Written as a concatenation so this file never matches the gitleaks rule.
VK_RE = re.compile("sk" + r"-bf-[A-Za-z0-9_-]+")
REDACTED_VK = "sk" + "-bf-[redacted]"


def scrub(text: str) -> str:
    """Replace any virtual-key value in a string."""
    return VK_RE.sub(REDACTED_VK, text)


def env(name: str, default: str | None = None, required: bool = False) -> str:
    v = os.environ.get(name, default)
    if required and not v:
        print(json.dumps({"event": "config_error", "missing": name}), file=sys.stderr, flush=True)
        sys.exit(2)
    return v or ""


_log_lock = threading.Lock()


def log(event: str, **fields) -> None:
    """One JSON line per event on stdout; every value is scrubbed of key values."""
    rec = {"ts": round(time.time(), 3), "event": event, **fields}
    line = scrub(json.dumps(rec, default=str, sort_keys=True))
    with _log_lock:
        print(line, flush=True)


# ---------------------------------------------------------------- HTTP client

class HttpResponse:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status, self.headers, self.body = status, headers, body

    def json(self):
        return json.loads(self.body.decode() or "null")

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def http(method: str, url: str, headers: dict | None = None, body: bytes | dict | list | None = None,
         timeout: float = 10.0) -> HttpResponse:
    """Plain HTTP call. Network errors raise OSError (incl. URLError/timeout); HTTP errors return a response."""
    hdrs = dict(headers or {})
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (in-cluster http only)
            return HttpResponse(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
    except urllib.error.HTTPError as e:
        return HttpResponse(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b"")


def form(data: dict) -> bytes:
    return urllib.parse.urlencode(data).encode()


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


# ---------------------------------------------------------------- HTTP server

class JsonHandler(BaseHTTPRequestHandler):
    """Subclasses implement route(method, path, query, body) -> (status, obj|bytes, content_type)."""
    server_version = "poc"
    sys_version = ""

    def log_message(self, *a):  # access logs off: they could carry tokens in URLs
        pass

    def _dispatch(self, method: str):
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        try:
            status, obj, ctype = self.route(method, u.path, q, body)
        except Exception as e:  # never leak details
            log("handler_error", path=u.path, error=type(e).__name__)
            status, obj, ctype = 500, {"error": "internal error"}, "application/json"
        self.reply(status, obj, ctype)

    def reply(self, status: int, obj, ctype: str = "application/json"):
        data = obj if isinstance(obj, (bytes, bytearray)) else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self): self._dispatch("GET")
    def do_POST(self): self._dispatch("POST")
    def do_PUT(self): self._dispatch("PUT")
    def do_DELETE(self): self._dispatch("DELETE")
    def do_PATCH(self): self._dispatch("PATCH")

    def route(self, method, path, query, body):  # pragma: no cover - abstract
        return 404, {"error": "not found"}, "application/json"


def serve(handler_cls, port: int) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("0.0.0.0", port), handler_cls)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


# ---------------------------------------------------------------- metrics

class Metrics:
    """Minimal Prometheus text-format registry (counters and gauges with labels)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._kinds: dict[str, tuple[str, str]] = {}
        self._vals: dict[tuple[str, tuple], float] = {}

    def declare(self, name: str, kind: str, help_: str):
        self._kinds[name] = (kind, help_)

    def inc(self, name: str, value: float = 1.0, **labels):
        k = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._vals[k] = self._vals.get(k, 0.0) + value

    def set(self, name: str, value: float, **labels):
        with self._lock:
            self._vals[(name, tuple(sorted(labels.items())))] = float(value)

    def clear(self, name: str):
        with self._lock:
            self._vals = {k: v for k, v in self._vals.items() if k[0] != name}

    def get(self, name: str, **labels) -> float:
        return self._vals.get((name, tuple(sorted(labels.items()))), 0.0)

    def render(self) -> bytes:
        out = []
        with self._lock:
            for name, (kind, help_) in sorted(self._kinds.items()):
                out.append(f"# HELP {name} {help_}")
                out.append(f"# TYPE {name} {kind}")
                for (n, labels), v in sorted(self._vals.items()):
                    if n != name:
                        continue
                    lab = ",".join(f'{k}="{_esc(str(val))}"' for k, val in labels)
                    out.append(f"{name}{{{lab}}} {v}" if lab else f"{name} {v}")
        return ("\n".join(out) + "\n").encode()


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


# ---------------------------------------------------------------- JWT (RS256 verification only)

def b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def b64url_encode(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


_SHA256_DIGESTINFO = bytes.fromhex("3031300d060960864801650304020105000420")


class JwtError(Exception):
    pass


def rs256_verify(signing_input: bytes, sig: bytes, n: int, e: int) -> bool:
    """RSASSA-PKCS1-v1_5 / SHA-256 verification (RFC 8017 8.2.2)."""
    k = (n.bit_length() + 7) // 8
    if len(sig) != k or k < 128:  # reject short keys (< 1024 bit) and wrong-length signatures
        return False
    s = int.from_bytes(sig, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = _SHA256_DIGESTINFO + hashlib.sha256(signing_input).digest()
    if k < len(t) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


def jwk_to_ne(jwk: dict) -> tuple[int, int]:
    return int.from_bytes(b64url_decode(jwk["n"]), "big"), int.from_bytes(b64url_decode(jwk["e"]), "big")


class JwksCache:
    """Fetches a JWKS URL; refetches on unknown kid at most once per `min_refresh` seconds."""

    def __init__(self, url: str, fetch=None, min_refresh: float = 30.0):
        self.url, self.min_refresh = url, min_refresh
        self._fetch = fetch or (lambda u: http("GET", u, timeout=5).json())
        self._keys: dict[str, dict] = {}
        self._last = 0.0
        self._lock = threading.Lock()

    def get(self, kid: str) -> dict | None:
        with self._lock:
            if kid not in self._keys and time.time() - self._last >= self.min_refresh:
                self._last = time.time()
                try:
                    doc = self._fetch(self.url)
                    self._keys = {k["kid"]: k for k in doc.get("keys", [])
                                  if k.get("kty") == "RSA" and k.get("use") == "sig" and "kid" in k}
                except (OSError, ValueError, KeyError, TypeError) as e:
                    log("jwks_fetch_failed", error=type(e).__name__)
            return self._keys.get(kid)


def verify_jwt(token: str, jwks: JwksCache, issuer: str, audience: str, leeway: int = 30,
               now: float | None = None) -> dict:
    """Validate signature (RS256 only), iss, aud, exp, nbf and presence of sub. Returns claims."""
    try:
        h_b64, p_b64, s_b64 = token.split(".")
        header = json.loads(b64url_decode(h_b64))
        claims = json.loads(b64url_decode(p_b64))
        sig = b64url_decode(s_b64)
    except (ValueError, TypeError) as e:
        raise JwtError("malformed token") from e
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise JwtError("malformed token")
    if header.get("alg") != "RS256":
        raise JwtError("unsupported alg")
    jwk = jwks.get(str(header.get("kid", "")))
    if jwk is None:
        raise JwtError("unknown signing key")
    n, e = jwk_to_ne(jwk)
    if not rs256_verify(f"{h_b64}.{p_b64}".encode(), sig, n, e):
        raise JwtError("bad signature")
    now = time.time() if now is None else now
    if claims.get("iss") != issuer:
        raise JwtError("wrong issuer")
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if audience not in auds:
        raise JwtError("wrong audience")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or now > exp + leeway:
        raise JwtError("expired")
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and now + leeway < nbf:
        raise JwtError("not yet valid")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise JwtError("no subject")
    return claims


# ---------------------------------------------------------------- PostgreSQL wire protocol (v3)

class PgError(Exception):
    def __init__(self, fields: dict):
        self.fields = fields
        self.code = fields.get("C", "")
        super().__init__(f"{fields.get('S', 'ERROR')} {self.code}: {fields.get('M', '')}")


_INT_OIDS = {20, 21, 23, 26}
_FLOAT_OIDS = {700, 701, 1700}


def scram_client_first(nonce: str) -> str:
    return f"n=,r={nonce}"


def scram_client_final(client_first_bare: str, server_first: str, password: str) -> tuple[str, bytes]:
    """Returns (client-final-message, expected server signature)."""
    attrs = dict(kv.split("=", 1) for kv in server_first.split(","))
    salt, iters, nonce = base64.b64decode(attrs["s"]), int(attrs["i"]), attrs["r"]
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iters)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored = hashlib.sha256(client_key).digest()
    without_proof = f"c=biws,r={nonce}"
    auth_msg = f"{client_first_bare},{server_first},{without_proof}".encode()
    client_sig = hmac.new(stored, auth_msg, hashlib.sha256).digest()
    proof = bytes(a ^ b for a, b in zip(client_key, client_sig))
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    server_sig = hmac.new(server_key, auth_msg, hashlib.sha256).digest()
    return f"{without_proof},p={base64.b64encode(proof).decode()}", server_sig


class PgConn:
    """Blocking, single-threaded connection. query() returns (columns, rows); rows are lists."""

    def __init__(self, host: str, port: int, user: str, password: str, database: str,
                 timeout: float = 30.0, sock: socket.socket | None = None):
        self.sock = sock or socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = b""
        params = b"".join(k.encode() + b"\0" + v.encode() + b"\0" for k, v in
                          (("user", user), ("database", database), ("application_name", "raglab-poc"),
                           ("client_encoding", "UTF8")))
        payload = struct.pack("!i", 196608) + params + b"\0"
        self.sock.sendall(struct.pack("!i", len(payload) + 4) + payload)
        self._auth(user, password)

    # -- framing
    def _recv(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("postgres closed the connection")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_msg(self) -> tuple[bytes, bytes]:
        t = self._recv(1)
        (ln,) = struct.unpack("!i", self._recv(4))
        return t, self._recv(ln - 4)

    def _send(self, t: bytes, payload: bytes):
        self.sock.sendall(t + struct.pack("!i", len(payload) + 4) + payload)

    @staticmethod
    def _fields(payload: bytes) -> dict:
        out = {}
        for part in payload.split(b"\0"):
            if part:
                out[chr(part[0])] = part[1:].decode(errors="replace")
        return out

    # -- auth
    def _auth(self, user: str, password: str):
        """SCRAM-SHA-256 only. Cleartext (3) and md5 (5) are refused (they hand the password, or a replayable hash,
        to whoever answers); the server nonce must extend ours; SASLFinal must verify before AuthenticationOk."""
        client_first_bare = server_sig = nonce = None
        sasl_started = sasl_verified = False
        while True:
            t, p = self._read_msg()
            if t == b"E":
                raise PgError(self._fields(p))
            if t == b"R":
                (code,) = struct.unpack("!i", p[:4])
                if code == 0:
                    if sasl_started and not sasl_verified:
                        raise PgError({"M": "AuthenticationOk before SASL final verification"})
                    continue
                if code in (3, 5):
                    raise PgError({"M": f"refusing password auth method {code} (SCRAM-SHA-256 required)"})
                elif code == 10:
                    sasl_started = True
                    if b"SCRAM-SHA-256\0" not in p[4:]:
                        raise PgError({"M": "no supported SASL mechanism"})
                    nonce = base64.b64encode(secrets.token_bytes(18)).decode()
                    client_first_bare = scram_client_first(nonce)
                    msg = ("n,," + client_first_bare).encode()
                    self._send(b"p", b"SCRAM-SHA-256\0" + struct.pack("!i", len(msg)) + msg)
                elif code == 11:
                    if not sasl_started:
                        raise PgError({"M": "SASL continue without SASL start"})
                    server_first = p[4:].decode()
                    attrs = dict(kv.split("=", 1) for kv in server_first.split(",") if "=" in kv)
                    r = attrs.get("r", "")
                    if not r.startswith(nonce) or len(r) <= len(nonce):
                        raise PgError({"M": "server nonce does not extend the client nonce"})
                    final, server_sig = scram_client_final(client_first_bare, server_first, password)
                    self._send(b"p", final.encode())
                elif code == 12:
                    if server_sig is None:
                        raise PgError({"M": "SASL final before SASL continue"})
                    attrs = dict(kv.split("=", 1) for kv in p[4:].decode().split(","))
                    if not hmac.compare_digest(base64.b64decode(attrs.get("v", "")), server_sig):
                        raise PgError({"M": "server signature mismatch"})
                    sasl_verified = True
                else:
                    raise PgError({"M": f"unsupported auth method {code}"})
            elif t == b"Z":
                return
            # S (parameter status), K (backend key data), N (notice): ignore

    # -- queries
    def _collect(self):
        cols, oids, rows, err = [], [], [], None
        while True:
            t, p = self._read_msg()
            if t == b"T":
                (nf,) = struct.unpack("!h", p[:2])
                off = 2
                cols, oids = [], []
                for _ in range(nf):
                    end = p.index(b"\0", off)
                    cols.append(p[off:end].decode())
                    off = end + 1
                    _tbl, _col, oid, _sz, _mod, _fmt = struct.unpack("!ihihih", p[off:off + 18])
                    oids.append(oid)
                    off += 18
                rows = []
            elif t == b"D":
                (nf,) = struct.unpack("!h", p[:2])
                off, row = 2, []
                for i in range(nf):
                    (ln,) = struct.unpack("!i", p[off:off + 4])
                    off += 4
                    if ln == -1:
                        row.append(None)
                        continue
                    raw = p[off:off + ln].decode()
                    off += ln
                    oid = oids[i] if i < len(oids) else 25
                    if oid in _INT_OIDS:
                        row.append(int(raw))
                    elif oid in _FLOAT_OIDS:
                        row.append(float(raw))
                    elif oid == 16:
                        row.append(raw == "t")
                    else:
                        row.append(raw)
                rows.append(row)
            elif t == b"E":
                err = PgError(self._fields(p))
            elif t == b"Z":
                if err:
                    raise err
                return cols, rows
            # C, I, N, 1, 2, n, s, S: nothing to do

    def query(self, sql: str, params: list | tuple | None = None):
        if params is None:
            self._send(b"Q", sql.encode() + b"\0")
            return self._collect()
        bind = struct.pack("!hh", 0, len(params))  # no format codes (all text), n params
        for v in params:
            if v is None:
                bind += struct.pack("!i", -1)
            else:
                b = (json.dumps(v) if isinstance(v, (dict,)) else
                     ("{" + ",".join('"' + str(x).replace("\\", "\\\\").replace('"', '\\"') + '"' for x in v) + "}")
                     if isinstance(v, (list, tuple)) else ("true" if v is True else "false" if v is False else str(v))
                     ).encode()
                bind += struct.pack("!i", len(b)) + b
        bind += struct.pack("!h", 0)
        msgs = [(b"P", b"\0" + sql.encode() + b"\0" + struct.pack("!h", 0)), (b"B", b"\0\0" + bind),
                (b"D", b"P\0"), (b"E", b"\0" + struct.pack("!i", 0)), (b"S", b"")]
        self.sock.sendall(b"".join(t + struct.pack("!i", len(pl) + 4) + pl for t, pl in msgs))
        return self._collect()

    def scalar(self, sql: str, params=None):
        _, rows = self.query(sql, params)
        return rows[0][0] if rows and rows[0] else None

    def close(self):
        try:
            self._send(b"X", b"")
        except OSError:
            pass
        self.sock.close()


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    if "\0" in value:
        raise ValueError("NUL in literal")
    return "'" + value.replace("'", "''") + "'"
