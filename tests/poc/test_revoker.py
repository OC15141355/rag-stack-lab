from pathlib import Path

import pytest

import gov
import reconciler as rc
import revoker as rv
from fakes import FakeBifrost, FakeKeycloak, proxied

ROOT = Path(__file__).resolve().parents[2]
from conftest import BASE_POLICY_JSON
POLICY = str(BASE_POLICY_JSON)


@pytest.fixture
def env():
    fake = FakeBifrost()
    http, _ = proxied(fake)
    rc.Reconciler(gov.Gov("http://p", "tok-reconciler", http=http), POLICY).sweep()
    kc = FakeKeycloak()
    bg = gov.Gov("http://p", "tok-broker", http=http)
    r = rv.Revoker(gov.Gov("http://p", "tok-revoker", http=http), kc, POLICY)

    def key(sub, team="team-a"):
        tid = next(t["id"] for t in fake.teams.values() if t["name"] == team)
        return bg.create_key({"name": gov.key_name(team, "standard", sub, "k"), "team_id": tid,
                              "metadata": {"owner_sub": sub, "team": team, "tier": "standard", "label": "k"}})["id"]
    return fake, kc, r, key


def active(fake, kid):
    return fake.keys[kid]["is_active"]


def test_disabled_deleted_moved(env):
    fake, kc, r, key = env
    for u in ("ok", "dis", "mov"):
        kc.add(u, "team-a")
    kc.add("gone", "team-a")
    ids = {u: key(u) for u in ("ok", "dis", "mov", "gone")}
    kc.users["dis"]["enabled"] = False
    del kc.users["gone"]
    kc.members["g-a"].discard("mov")
    kc.members["g-b"].add("mov")
    res = r.cycle()
    assert res["outcome"] == "ok"
    assert {a["reason"] for a in res["actions"]} == {"disabled", "deleted", "moved"}
    assert active(fake, ids["ok"]) and not any(active(fake, ids[u]) for u in ("dis", "mov", "gone"))
    assert rv.METRICS.get("revoker_last_success_timestamp_seconds") > 0


def test_bruteforce_lockout_does_not_revoke(env):
    fake, kc, r, key = env
    kc.permanent = True   # only with permanent lockout does Keycloak flip enabled=false for a locked user
    kc.add("locked", "team-a", enabled=False)
    kc.locked.add("locked")
    kid = key("locked")
    res = r.cycle()
    assert res["outcome"] == "ok" and res["lockouts_skipped"] == 1 and active(fake, kid)


def test_keycloak_unreachable_means_zero_revocations(env):
    fake, kc, r, key = env
    kc.add("dis", "team-a", enabled=False)
    kid = key("dis")
    kc.down = True
    n = len(fake.mutating_calls())
    res = r.cycle()
    assert res["outcome"] == "keycloak_error" and active(fake, kid) and len(fake.mutating_calls()) == n


def test_breaker_on_mass_unknown_owners(env):
    fake, kc, r, key = env
    kc.add("real", "team-a")
    key("real")
    ids = [key(f"ghost{i}") for i in range(10)]
    res = r.cycle()
    assert res["outcome"] == "breaker_unknown"
    assert all(active(fake, i) for i in ids)


def test_breaker_on_revoke_volume(env):
    fake, kc, r, key = env
    r.revoke_min = 2
    for i in range(5):
        kc.add(f"u{i}", "team-a", enabled=False)
        key(f"u{i}")
    res = r.cycle()
    assert res["outcome"] == "breaker_revoke" and res["planned"] == 5
    assert all(v["is_active"] for v in fake.keys.values())


def test_already_disabled_keys_ignored(env):
    fake, kc, r, key = env
    kc.add("dis", "team-a", enabled=False)
    kid = key("dis")
    r.cycle()
    n = len(fake.mutating_calls())
    res = r.cycle()
    assert res["planned"] == 0 and len(fake.mutating_calls()) == n and not active(fake, kid)
