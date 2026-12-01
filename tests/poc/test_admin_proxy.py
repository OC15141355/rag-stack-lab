import json

import pytest

import admin_proxy as ap
import gov
from fakes import FAKE_PREFIX, FakeBifrost, proxied


def setup():
    fake = FakeBifrost()
    http, px = proxied(fake)
    return fake, http, px


def call(px, caller, method, path, query=None, body=None):
    raw = json.dumps(body).encode() if body is not None else b""
    return px.handle(method, path, query or {}, raw, f"Bearer tok-{caller}")


def make_key(fake, sub="s1"):
    g = gov.Gov("http://proxy", "tok-broker", http=proxied(fake)[0])
    return g.create_key({"name": f"poc:team-a:standard:{sub}:x", "metadata": {"owner_sub": sub}})


def test_unauthenticated_and_unknown_token():
    fake, _, px = setup()
    assert px.handle("GET", "/api/governance/virtual-keys", {}, b"", "")[0] == 401
    assert px.handle("GET", "/api/governance/virtual-keys", {}, b"", "Bearer nope")[0] == 401
    assert px.handle("GET", "/api/governance/virtual-keys", {}, b"", "Basic abc")[0] == 401


def test_broker_create_keeps_value_once_and_list_strips():
    fake, _, px = setup()
    created = make_key(fake)
    assert created["value"].startswith(FAKE_PREFIX)
    status, body, _ = call(px, "broker", "GET", "/api/governance/virtual-keys", {"metadata_owner_sub": ["s1"]})
    assert status == 200 and FAKE_PREFIX not in body.decode() and '"value"' not in body.decode()
    status, body, _ = call(px, "broker", "GET", f"/api/governance/virtual-keys/{created['id']}")
    assert status == 200 and FAKE_PREFIX not in body.decode()


def test_broker_list_requires_owner_filter():
    _, _, px = setup()
    assert call(px, "broker", "GET", "/api/governance/virtual-keys")[0] == 403
    assert call(px, "broker", "GET", "/api/governance/virtual-keys", {"metadata_owner_sub": [""]})[0] == 403
    assert call(px, "broker", "GET", "/api/governance/virtual-keys",
                {"metadata_owner_sub": ["s"], "export": ["true"]})[0] == 403


def test_broker_create_body_restricted():
    _, _, px = setup()
    r = call(px, "broker", "POST", "/api/governance/virtual-keys", body={"name": "x", "value": "chosen"})
    assert r[0] == 403


@pytest.mark.parametrize("body,ok", [({"is_active": False}, True), ({"is_active": True}, False),
                                     ({"is_active": False, "budgets": []}, False), ({}, False)])
def test_revoker_can_only_disable(body, ok):
    fake, _, px = setup()
    k = make_key(fake)
    status = call(px, "revoker", "PUT", f"/api/governance/virtual-keys/{k['id']}", body=body)[0]
    assert (status == 200) is ok


def test_revoker_cannot_create_or_delete():
    fake, _, px = setup()
    k = make_key(fake)
    assert call(px, "revoker", "POST", "/api/governance/virtual-keys", body={"name": "x"})[0] == 403
    assert call(px, "revoker", "DELETE", f"/api/governance/virtual-keys/{k['id']}")[0] == 403


def test_reconciler_cannot_reenable_or_reset_usage():
    fake, _, px = setup()
    k = make_key(fake)
    path = f"/api/governance/virtual-keys/{k['id']}"
    assert call(px, "reconciler", "PUT", path, body={"is_active": True})[0] == 403
    assert call(px, "reconciler", "PUT", path, body={"reset_budget_usage": True})[0] == 403
    assert call(px, "reconciler", "PUT", path, body={"metadata": {"a": "b"}})[0] == 200
    assert call(px, "reconciler", "POST", "/api/governance/virtual-keys", body={"name": "x"})[0] == 403


def test_only_create_responses_keep_values():
    fake, _, px = setup()
    keeping = {(c, r.method, r.path) for c, rules in ap.RULES.items() for r in rules if r.keep_value}
    assert keeping == {("broker", "POST", ap.VK), ("tester", "POST", ap.VK)}
    status, body, _ = call(px, "tester", "POST", "/api/governance/virtual-keys", body={"name": "syn"})
    assert status == 200 and FAKE_PREFIX in body.decode()
    status, body, _ = call(px, "tester", "GET", "/api/governance/virtual-keys")
    assert status == 200 and FAKE_PREFIX not in body.decode()


def test_paths_not_canonical_rejected():
    _, _, px = setup()
    for p in ["/api/governance/virtual-keys/../teams", "/api/governance/virtual-keys/%2e%2e", "//api/governance/teams"]:
        assert call(px, "tester", "GET", p)[0] == 403


def test_prometheus_only_metrics_and_target_must_be_a_pod():
    fake, _, _ = setup()
    _, px = proxied(fake, resolve=lambda: {"10.42.0.7"})
    assert call(px, "prometheus", "GET", "/api/governance/virtual-keys")[0] == 403
    assert call(px, "prometheus", "GET", "/metrics", {"target": ["10.42.0.7:8080"]})[0] == 200
    assert call(px, "prometheus", "GET", "/metrics", {"target": ["169.254.169.254:80"]})[0] == 403
    assert call(px, "prometheus", "GET", "/metrics", {"target": ["10.42.0.8:8080"]})[0] == 403


def test_leftover_key_strings_are_scrubbed_from_non_json():
    class Leaky(FakeBifrost):
        def __call__(self, *a, **k):
            import poclib
            return poclib.HttpResponse(200, {"content-type": "text/plain"}, ("x " + FAKE_PREFIX + "abcdefgh123").encode())
    _, px = proxied(Leaky(), resolve=lambda: set())
    status, body, _ = call(px, "prometheus", "GET", "/metrics")
    assert status == 200 and b"abcdefgh123" not in body


def test_fanout_replays_put_to_each_pod():
    fake = FakeBifrost()
    _, px = proxied(fake, resolve=lambda: {"10.0.0.1", "10.0.0.2"}, fanout="put")
    k = make_key(fake)
    n = len(fake.calls)
    assert call(px, "revoker", "PUT", f"/api/governance/virtual-keys/{k['id']}", body={"is_active": False})[0] == 200
    puts = [c for c in fake.calls[n:] if c[0] == "PUT"]
    assert len(puts) == 3


def test_strip_values_counts():
    doc, n = ap.strip_values({"a": [{"value": 1, "previous_value": 2, "b": {"value": 3}}]})
    assert doc == {"a": [{"b": {}}]} and n == 3


def test_key_id_must_start_alphanumeric():
    _, _, px = setup()
    for p in ["/api/governance/virtual-keys/.hidden", "/api/governance/virtual-keys/-x", "/api/governance/virtual-keys/:x"]:
        assert call(px, "tester", "GET", p)[0] == 403
        assert call(px, "revoker", "PUT", p, body={"is_active": False})[0] == 403


def test_duplicate_caller_tokens_refused():
    with pytest.raises(ValueError):
        ap.Proxy("http://b", "a", "p", {"broker": "same", "revoker": "same"})


def test_user_probe_checks_traversal_paths():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "lab/poc/tests/user_probe.py").read_text()
    for p in ("/v1/../metrics", "/v1/%2e%2e/api/governance/virtual-keys", "/v1/..%2Fmetrics"):
        assert p in src
