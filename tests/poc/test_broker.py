import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import broker as br
import gov
import poclib
import reconciler as rc
from fakes import FAKE_PREFIX, ISSUER, FakeBifrost, RsaKey, claims, proxied

ROOT = Path(__file__).resolve().parents[2]
from conftest import BASE_POLICY_JSON
POLICY = BASE_POLICY_JSON
KEY = RsaKey()


@pytest.fixture
def env():
    fake = FakeBifrost()
    http, _ = proxied(fake)
    rc.Reconciler(gov.Gov("http://p", "tok-reconciler", http=http), str(POLICY)).sweep()   # teams exist
    jwks = poclib.JwksCache("x", fetch=lambda u: {"keys": [KEY.jwk()]}, min_refresh=0)
    state = {"active": True, "kc_down": False, "usage_ids": None}

    def introspect(tok):
        if state["kc_down"]:
            raise OSError("down")
        return state["active"]

    def usage(ids):
        state["usage_ids"] = list(ids)
        return [[i, "mock-upstream/mock/small", 3, 30, 0.01] for i in ids]

    b = br.Broker(gov.Gov("http://p", "tok-broker", http=http),
                  lambda t: poclib.verify_jwt(t, jwks, ISSUER, "poc-broker"), introspect, str(POLICY), usage_query=usage)
    return fake, b, state


def bearer(**kw):
    return "Bearer " + KEY.sign(claims(**kw))


def test_create_returns_value_once_and_binds_identity(env):
    fake, b, _ = env
    out = b.create(bearer(sub="alice"), {"label": "laptop"})
    assert out["value"].startswith(FAKE_PREFIX) and out["team"] == "team-a" and out["tier"] == "standard"
    vk = fake.keys[out["id"]]
    assert vk["metadata"]["owner_sub"] == "alice" and vk["expires_at"] and vk["team_id"]
    assert gov.provider_models(vk) == out["models"]
    listed = b.list(bearer(sub="alice"))
    assert len(listed) == 1 and "value" not in listed[0] and FAKE_PREFIX not in json.dumps(listed)


def test_expiry_is_90_days(env):
    _, b, _ = env
    b.now = lambda: 1_800_000_000
    out = b.create(bearer(sub="al"), {"label": "x"})
    import datetime as dt
    want = dt.datetime.fromtimestamp(1_800_000_000 + 90 * 86400, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert out["expires_at"] == want


@pytest.mark.parametrize("req,status", [
    ({"label": "Bad_Label"}, 400), ({"label": "x" * 33}, 400), ({"label": ""}, 400), ({}, 400),
    ({"label": "ok", "tier": "power", "team": "team-b"}, 403), ({"label": "ok", "tier": "gold"}, 403),
])
def test_refusals(env, req, status):
    _, b, _ = env
    groups = ("team-b",) if req.get("team") == "team-b" else ("team-a",)
    with pytest.raises(br.Refusal) as e:
        b.create(bearer(sub="bob", groups=groups), req)
    assert e.value.status == status


def test_tier_user_lacks_refused(env):
    _, b, _ = env
    with pytest.raises(br.Refusal) as e:
        b.create(bearer(sub="bob", groups=("team-b",)), {"label": "x", "tier": "power"})
    assert e.value.status == 403


def test_no_team_and_two_teams(env):
    _, b, _ = env
    with pytest.raises(br.Refusal) as e:
        b.create(bearer(sub="n", groups=()), {"label": "x"})
    assert e.value.status == 403
    with pytest.raises(br.Refusal) as e:
        b.create(bearer(sub="two", groups=("team-a", "team-b")), {"label": "x"})
    assert e.value.status == 400
    assert b.create(bearer(sub="two", groups=("team-a", "team-b")), {"label": "x", "team": "team-b"})["team"] == "team-b"


@pytest.mark.parametrize("kw", [dict(aud="poc-grafana"), dict(iss="http://evil/realms/poc"), dict(exp_in=-100)])
def test_bad_tokens(env, kw):
    _, b, _ = env
    with pytest.raises(br.Refusal) as e:
        b.create(bearer(**kw), {"label": "x"})
    assert e.value.status == 401


def test_disabled_user_cannot_create_and_keycloak_down_fails_closed(env):
    _, b, state = env
    state["active"] = False
    with pytest.raises(br.Refusal) as e:
        b.create(bearer(), {"label": "x"})
    assert e.value.status == 403
    state.update(active=True, kc_down=True)
    with pytest.raises(br.Refusal) as e:
        b.create(bearer(), {"label": "x"})
    assert e.value.status == 503


def test_cap_holds_under_20_parallel_creates(env):
    fake, b, _ = env
    tok = bearer(sub="carol")

    def one(i):
        try:
            b.create(tok, {"label": f"k{i}"})
            return "ok"
        except br.Refusal as e:
            return e.status
    with ThreadPoolExecutor(20) as ex:
        res = list(ex.map(one, range(20)))
    assert res.count("ok") == 3 and res.count(409) == 17
    assert len([k for k in fake.keys.values() if k["metadata"]["owner_sub"] == "carol"]) == 3


def test_duplicate_label_refused(env):
    _, b, _ = env
    b.create(bearer(sub="d"), {"label": "x"})
    with pytest.raises(br.Refusal) as e:
        b.create(bearer(sub="d"), {"label": "x"})
    assert e.value.status == 409


def test_delete_only_own(env):
    fake, b, _ = env
    k = b.create(bearer(sub="alice"), {"label": "x"})
    with pytest.raises(br.Refusal) as e:
        b.delete(bearer(sub="mallory"), k["id"])
    assert e.value.status == 404 and k["id"] in fake.keys
    b.delete(bearer(sub="alice"), k["id"])
    assert k["id"] not in fake.keys


def test_usage_only_own_keys(env):
    _, b, state = env
    a = b.create(bearer(sub="alice"), {"label": "x"})
    m = b.create(bearer(sub="mallory"), {"label": "y"})
    out = b.usage(bearer(sub="alice"))
    assert state["usage_ids"] == [a["id"]] and m["id"] not in json.dumps(out)


def test_http_handler_rejects_query_params(env):
    _, b, _ = env
    br.BROKER = b

    class H(br.Handler):
        def __init__(self):
            self.headers = {"Authorization": bearer(sub="alice")}
    assert H().route("GET", "/usage", {"sub": ["bob"]}, b"")[0] == 400


def test_created_key_allows_all_provider_keys(env):
    """Found live: without key_ids every chat fails with "no keys found for provider"."""
    fake, b, _ = env
    out = b.create(bearer(sub="kid"), {"label": "x"})
    pcs = fake.keys[out["id"]]["provider_configs"]
    assert pcs and all(gov.allows_all_keys(pc) for pc in pcs)
