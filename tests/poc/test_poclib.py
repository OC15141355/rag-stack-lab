import json
import socket
import struct
import threading
import time

import pytest

import poclib
from fakes import ISSUER, RsaKey, claims

KEY = RsaKey()
OTHER = RsaKey(kid="other")


def jwks(*keys):
    return poclib.JwksCache("http://x/certs", fetch=lambda u: {"keys": [k.jwk() for k in keys]}, min_refresh=0)


def test_scrub_redacts_key_values():
    v = "sk" + "-bf-" + "abcdef0123456789"
    out = poclib.scrub(json.dumps({"value": v, "note": f"x {v} y"}))
    assert v not in out and out.count("[redacted]") == 2


def test_metrics_render_and_clear():
    m = poclib.Metrics()
    m.declare("a_total", "counter", "help")
    m.inc("a_total", team="x")
    m.inc("a_total", 2, team="x")
    text = m.render().decode()
    assert '# TYPE a_total counter' in text and 'a_total{team="x"} 3.0' in text
    m.clear("a_total")
    assert 'a_total{' not in m.render().decode()


def test_scram_rfc7677_vector():
    # RFC 7677 section 3 (user "user", password "pencil")
    bare = "n=user,r=rOprNGfwEbeRWgbNEkqO"
    server_first = "r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096"
    final, server_sig = poclib.scram_client_final(bare, server_first, "pencil")
    assert final == ("c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,"
                     "p=dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=")
    import base64
    assert base64.b64encode(server_sig).decode() == "6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="


def test_jwt_valid():
    c = poclib.verify_jwt(KEY.sign(claims()), jwks(KEY), ISSUER, "poc-broker")
    assert c["sub"] == "u-a1"


def test_jwt_audience_list_ok():
    tok = KEY.sign(claims(aud=["account", "poc-broker"]))
    assert poclib.verify_jwt(tok, jwks(KEY), ISSUER, "poc-broker")["sub"] == "u-a1"


@pytest.mark.parametrize("make,err", [
    (lambda: KEY.sign(claims(aud="poc-grafana")), "wrong audience"),
    (lambda: KEY.sign(claims(iss="http://evil/realms/poc")), "wrong issuer"),
    (lambda: KEY.sign(claims(exp_in=-120)), "expired"),
    (lambda: KEY.sign({k: v for k, v in claims().items() if k != "sub"}), "no subject"),
    (lambda: OTHER.sign(claims(), header={"alg": "RS256", "kid": KEY.kid}), "bad signature"),
    (lambda: KEY.sign(claims(), header={"alg": "HS256", "kid": KEY.kid}), "unsupported alg"),
    (lambda: KEY.sign(claims(), header={"alg": "none", "kid": KEY.kid}), "unsupported alg"),
    (lambda: KEY.sign(claims(), header={"alg": "RS256", "kid": "nope"}), "unknown signing key"),
    (lambda: "a.b", "malformed"),
    (lambda: KEY.sign(claims(nbf=int(time.time()) + 600)), "not yet valid"),
])
def test_jwt_rejections(make, err):
    with pytest.raises(poclib.JwtError, match=err):
        poclib.verify_jwt(make(), jwks(KEY), ISSUER, "poc-broker")


def test_jwt_tampered_payload_rejected():
    tok = KEY.sign(claims())
    h, p, s = tok.split(".")
    forged = json.loads(poclib.b64url_decode(p))
    forged["groups"] = ["team-b"]
    with pytest.raises(poclib.JwtError, match="bad signature"):
        poclib.verify_jwt(f"{h}.{poclib.b64url_encode(json.dumps(forged).encode())}.{s}", jwks(KEY), ISSUER, "poc-broker")


def test_rs256_rejects_short_keys():
    assert poclib.rs256_verify(b"x", b"\x01" * 64, 2**511 + 1, 65537) is False


# ---------------------------------------------------------------- pg wire protocol against a scripted fake server

def _msg(t: bytes, payload: bytes) -> bytes:
    return t + struct.pack("!i", len(payload) + 4) + payload


def _rowdesc(cols):
    out = struct.pack("!h", len(cols))
    for name, oid in cols:
        out += name.encode() + b"\0" + struct.pack("!ihihih", 0, 0, oid, -1, -1, 0)
    return out


def _datarow(vals):
    out = struct.pack("!h", len(vals))
    for v in vals:
        out += struct.pack("!i", -1) if v is None else struct.pack("!i", len(v)) + v
    return out


def _fake_pg(script):
    a, b = socket.socketpair()
    received = []

    def run():
        (ln,) = struct.unpack("!i", b.recv(4))
        b.recv(ln - 4)
        b.sendall(_msg(b"R", struct.pack("!i", 0)) + _msg(b"Z", b"I"))
        for reply in script:
            data = b.recv(65536)
            received.append(data)
            b.sendall(reply)
        b.close()
    threading.Thread(target=run, daemon=True).start()
    return a, received


def test_pg_simple_query_types_and_nulls():
    reply = (_msg(b"T", _rowdesc([("n", 23), ("f", 701), ("t", 25), ("b", 16)]))
             + _msg(b"D", _datarow([b"42", b"1.5", None, b"t"])) + _msg(b"C", b"SELECT 1\0") + _msg(b"Z", b"I"))
    sock, _ = _fake_pg([reply])
    c = poclib.PgConn("x", 0, "u", "p", "d", sock=sock)
    cols, rows = c.query("SELECT 1")
    assert cols == ["n", "f", "t", "b"] and rows == [[42, 1.5, None, True]]


def test_pg_error_raises_after_ready():
    reply = _msg(b"E", b"SERROR\0C42501\0Mpermission denied for table logs\0\0") + _msg(b"Z", b"I")
    sock, _ = _fake_pg([reply])
    c = poclib.PgConn("x", 0, "u", "p", "d", sock=sock)
    with pytest.raises(poclib.PgError) as e:
        c.query("SELECT input_history FROM logs")
    assert e.value.code == "42501"


def test_pg_extended_query_sends_params_as_text():
    reply = (_msg(b"1", b"") + _msg(b"2", b"") + _msg(b"T", _rowdesc([("x", 25)])) + _msg(b"D", _datarow([b"ok"]))
             + _msg(b"C", b"SELECT 1\0") + _msg(b"Z", b"I"))
    sock, received = _fake_pg([reply])
    c = poclib.PgConn("x", 0, "u", "p", "d", sock=sock)
    _, rows = c.query("SELECT $1", [["a'b", 'c"d']])
    assert rows == [["ok"]]
    assert b'{"a\'b","c\\"d"}' in received[0]


def test_quote_helpers():
    assert poclib.quote_literal("it's") == "'it''s'"
    assert poclib.quote_ident('a"b') == '"a""b"'
    with pytest.raises(ValueError):
        poclib.quote_literal("a\0b")


# ---- fix round 1: SCRAM strictness (M5) and JWKS key use (nit) ----

def _fake_auth(replies):
    """Server that answers each client message with the next scripted bytes."""
    a, b = socket.socketpair()

    def run():
        (ln,) = struct.unpack("!i", b.recv(4))
        b.recv(ln - 4)
        b.sendall(replies[0])
        for rep in replies[1:]:
            b.recv(65536)
            b.sendall(rep)
        try:
            b.recv(65536)
        finally:
            b.close()
    threading.Thread(target=run, daemon=True).start()
    return a


def _sasl():
    return _msg(b"R", struct.pack("!i", 10) + b"SCRAM-SHA-256\0\0")


@pytest.mark.parametrize("code", [3, 5])
def test_pg_refuses_cleartext_and_md5(code):
    sock = _fake_auth([_msg(b"R", struct.pack("!i", code) + b"salt")])
    with pytest.raises(poclib.PgError):
        poclib.PgConn("x", 0, "u", "p", "d", sock=sock)


def test_pg_scram_requires_server_nonce_prefix():
    cont = _msg(b"R", struct.pack("!i", 11) + b"r=attackerchosen,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096")
    sock = _fake_auth([_sasl(), cont])
    with pytest.raises(poclib.PgError, match="nonce"):
        poclib.PgConn("x", 0, "u", "p", "d", sock=sock)


def test_pg_scram_requires_final_before_ok(monkeypatch):
    monkeypatch.setattr(poclib.secrets, "token_bytes", lambda n: b"\x01" * n)
    import base64
    nonce = base64.b64encode(b"\x01" * 18).decode()
    cont = _msg(b"R", struct.pack("!i", 11) + f"r={nonce}srv,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096".encode())
    ok = _msg(b"R", struct.pack("!i", 0)) + _msg(b"Z", b"I")
    sock = _fake_auth([_sasl(), cont + ok])
    with pytest.raises(poclib.PgError, match="SASL final"):
        poclib.PgConn("x", 0, "u", "p", "d", sock=sock)


def test_jwks_ignores_encryption_keys():
    enc = dict(KEY.jwk(), use="enc")
    cache = poclib.JwksCache("x", fetch=lambda u: {"keys": [enc]}, min_refresh=0)
    with pytest.raises(poclib.JwtError, match="unknown signing key"):
        poclib.verify_jwt(KEY.sign(claims()), cache, ISSUER, "poc-broker")



def test_list_keys_reads_every_page_when_server_caps_page_size():
    """Found live: Bifrost caps pages at 100; asking for 500 and stopping on a 'short' page saw 100 of 5,791 keys."""
    import gov
    from fakes import FakeBifrost, proxied
    fake = FakeBifrost()
    http, _ = proxied(fake)
    g = gov.Gov("http://proxy", "tok-tester", http=http, page=500)
    for i in range(250):
        g.create_key({"name": f"k{i}", "metadata": {"poc_synthetic": "true"}})
    assert len(g.list_keys()) == 250


def test_list_keys_refuses_a_partial_read():
    """If the server reports more keys than were read, raise (callers act on the list: fail safe)."""
    import gov, pytest
    pages = [{"virtual_keys": [{"id": str(i)} for i in range(100)], "total_count": 300}, {"virtual_keys": [], "total_count": 300}]
    calls = []
    class G(gov.Gov):
        def call(self, method, path, params=None, body=None):
            calls.append(params); return pages[min(len(calls) - 1, 1)]
    with pytest.raises(gov.GovError):
        G("http://x", "t").list_keys()
