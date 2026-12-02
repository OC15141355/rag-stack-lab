"""Revoker against an HTTP-level Keycloak fake (real kc.Keycloak client): paging races and confirmations."""
from pathlib import Path

import pytest

import gov
import kc as kclib
import reconciler as rc
import revoker as rv
from fakes import FakeBifrost, FakeKeycloakHttp, proxied

ROOT = Path(__file__).resolve().parents[2]
from conftest import BASE_POLICY_JSON
POLICY = str(BASE_POLICY_JSON)


@pytest.fixture
def env():
    fake = FakeBifrost()
    http, _ = proxied(fake)
    rc.Reconciler(gov.Gov("http://p", "tok-reconciler", http=http), POLICY).sweep()
    kh = FakeKeycloakHttp()
    client = kclib.Keycloak("http://kc", "poc", "poc-revoker", "s", http=kh, page=100)
    bg = gov.Gov("http://p", "tok-broker", http=http)
    r = rv.Revoker(gov.Gov("http://p", "tok-revoker", http=http), client, POLICY)

    def key(sub, team="team-a"):
        tid = next(t["id"] for t in fake.teams.values() if t["name"] == team)
        return bg.create_key({"name": gov.key_name(team, "standard", sub, "k"), "team_id": tid,
                              "metadata": {"owner_sub": sub, "team": team, "tier": "standard", "label": "k"}})["id"]
    return fake, kh, r, key


def active(fake, kid):
    return fake.keys[kid]["is_active"]


def test_paging_shift_does_not_revoke_a_skipped_user(env):
    fake, kh, r, key = env
    for i in range(250):
        kh.add(f"u{i:03d}")
    ids = {u: key(u) for u in ("u050", "u100", "u150")}

    def shift(first):
        if first == 0:   # after page 1: one user deleted before the cursor, one added after it
            del kh.users["u010"]
            kh.members["g-a"].discard("u010")
            kh.add("u999")
    kh.after_users_page = shift
    res = r.cycle()
    assert res["outcome"] == "ok", res
    assert all(active(fake, k) for k in ids.values()), res.get("actions")
    assert res["unconfirmed"] >= 1


def test_deleted_user_confirmed_by_404_is_revoked(env):
    fake, kh, r, key = env
    kh.add("a")
    kid = key("gone")
    assert r.cycle()["outcome"] == "ok" and not active(fake, kid)


def test_moved_requires_confirmation_from_user_groups(env):
    fake, kh, r, key = env
    kh.add("stay")
    kh.add("mover")
    k_stay, k_mover = key("stay"), key("mover")
    kh.hide_from_members.add("stay")            # group listing misses "stay" (paging/shape glitch)
    kh.members["g-a"].discard("mover")
    kh.members["g-b"].add("mover")              # real move
    res = r.cycle()
    assert active(fake, k_stay) and not active(fake, k_mover)
    assert {a["reason"] for a in res["actions"]} == {"moved"}


def test_policy_group_missing_in_keycloak_aborts(env):
    fake, kh, r, key = env
    kh.add("x", enabled=False)
    kid = key("x")
    del kh.groups["team-c"]
    res = r.cycle()
    assert res["outcome"] == "keycloak_error" and active(fake, kid)


def test_temporary_lockout_realm_treats_enabled_false_as_disable(env):
    fake, kh, r, key = env
    kh.add("dis", enabled=False)
    kh.locked.add("dis")
    kid = key("dis")
    res = r.cycle()
    assert res["outcome"] == "ok" and not active(fake, kid) and res["lockouts_skipped"] == 0


def test_permanent_lockout_realm_skips_locked_user(env):
    fake, kh, r, key = env
    kh.permanent = True
    kh.add("locked", enabled=False)
    kh.locked.add("locked")
    kid = key("locked")
    res = r.cycle()
    assert res["outcome"] == "ok" and active(fake, kid) and res["lockouts_skipped"] == 1


def test_heartbeat_only_on_ok_and_consecutive_trip_gauge(env):
    fake, kh, r, key = env
    kh.add("real")
    key("real")
    r.cycle()
    hb = rv.METRICS.get("revoker_last_success_timestamp_seconds")
    ghosts = [key(f"ghost{i}") for i in range(10)]
    assert r.cycle()["outcome"] == "breaker_unknown"
    assert r.cycle()["outcome"] == "breaker_unknown"
    assert rv.METRICS.get("revoker_last_success_timestamp_seconds") == hb
    assert rv.METRICS.get("revoker_consecutive_breaker_trips") == 2
    for g in ghosts:
        fake.keys.pop(g)
    assert r.cycle()["outcome"] == "ok"
    assert rv.METRICS.get("revoker_consecutive_breaker_trips") == 0
    assert rv.METRICS.get("revoker_last_success_timestamp_seconds") >= hb
