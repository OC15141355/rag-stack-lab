import copy
import json

import pytest

import gov
import reconciler as rc
from fakes import FakeBifrost, proxied

from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
from conftest import BASE_POLICY_JSON
POLICY = json.loads(BASE_POLICY_JSON.read_text())
STD = POLICY["tiers"]["standard"]  # fixtures derive from the policy, so a policy change never breaks them


@pytest.fixture
def env(tmp_path):
    fake = FakeBifrost()
    http, _ = proxied(fake)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(POLICY))
    r = rc.Reconciler(gov.Gov("http://proxy", "tok-reconciler", http=http), str(path), workers=2)
    broker_gov = gov.Gov("http://proxy", "tok-broker", http=http)
    return fake, r, path, broker_gov


def add_key(fake, broker_gov, team="team-a", tier="standard", sub="s1", label="k1", models=None):
    tid = next(t["id"] for t in fake.teams.values() if t["name"] == team)
    return broker_gov.create_key({
        "name": gov.key_name(team, tier, sub, label), "team_id": tid,
        "provider_configs": [{"provider": p, "allowed_models": m, "weight": 1, "key_ids": ["*"]}
                             for p, m in (models or {"mock-upstream": ["mock/small"], "nvidia-hosted": ["chat/nemotron"]}).items()],
        "budgets": [{"max_limit": float(STD["key_budget"]["max_usd"]), "reset_duration": STD["key_budget"]["reset"]}],
        "rate_limit": {"request_max_limit": STD["key_rate_limit"]["requests_per_min"], "request_reset_duration": "1m",
                       "token_max_limit": STD["key_rate_limit"]["tokens_per_min"],
                       "token_reset_duration": "1m"},
        "metadata": {"owner_sub": sub, "team": team, "tier": tier, "label": label}})


def write(path, p):
    path.write_text(json.dumps(p))


def test_first_sweep_creates_teams_then_converges(env):
    fake, r, _, _ = env
    c = r.sweep()
    assert c["teams_created"] == 3
    assert {t["name"] for t in fake.teams.values()} == {"team-a", "team-b", "team-c"}
    n = len(fake.mutating_calls())
    c = r.sweep()
    assert sum(c.values()) == 0 and len(fake.mutating_calls()) == n and r.status["converged"]


def test_compare_and_skip_only_stamps_version_once(env):
    fake, r, _, bg = env
    r.sweep()
    k = add_key(fake, bg)
    r.sweep()
    puts = [c for c in fake.calls if c[0] == "PUT" and k["id"] in c[1]]
    assert len(puts) == 1 and set(puts[0][2]) == {"metadata"}
    assert fake.keys[k["id"]]["metadata"]["policy_version"]
    r.sweep()
    assert len([c for c in fake.calls if c[0] == "PUT" and k["id"] in c[1]]) == 1


def test_team_budget_drift_restored_and_usage_kept(env):
    fake, r, _, _ = env
    r.sweep()
    t = next(t for t in fake.teams.values() if t["name"] == "team-a")
    t["budgets"][0]["current_usage"] = 12.5
    t["budgets"][0]["max_limit"] = 9999.0  # hand edit (drift)
    r.sweep()
    assert t["budgets"][0]["max_limit"] == 200.0
    assert t["budgets"][0]["current_usage"] == 12.5


def test_policy_change_updates_keys_without_resetting_usage(env):
    fake, r, path, bg = env
    r.sweep()
    k = add_key(fake, bg)
    r.sweep()
    vk = fake.keys[k["id"]]
    vk["budgets"][0]["current_usage"] = 3.25
    vk["rate_limit"]["request_current_usage"] = 7
    p = copy.deepcopy(POLICY)
    p["tiers"]["standard"]["key_budget"]["max_usd"] = 6
    p["tiers"]["standard"]["models"]["mock-upstream"] = ["mock/small", "mock/large"]
    write(path, p)
    r.sweep()
    assert vk["budgets"][0]["max_limit"] == 6.0 and vk["budgets"][0]["current_usage"] == 3.25
    assert vk["rate_limit"]["request_current_usage"] == 7
    assert gov.provider_models(vk)["mock-upstream"] == ["mock/large", "mock/small"]
    for m, _, body in fake.mutating_calls():
        if body:
            assert "reset_budget_usage" not in body and "current_usage" not in json.dumps(body)


def test_provider_config_ids_carried(env):
    fake, r, path, bg = env
    r.sweep()
    k = add_key(fake, bg)
    ids = {pc["provider"]: pc["id"] for pc in fake.keys[k["id"]]["provider_configs"]}
    p = copy.deepcopy(POLICY)
    p["tiers"]["standard"]["models"]["nvidia-hosted"] = ["chat/nemotron", "chat/glm"]
    write(path, p)
    r.sweep()
    body = [b for m, u, b in fake.calls if m == "PUT" and k["id"] in u and "provider_configs" in b][0]
    assert {pc["provider"]: pc["id"] for pc in body["provider_configs"]} == ids


def test_tier_withdrawn_disables_and_never_reenables(env):
    fake, r, path, bg = env
    r.sweep()
    k = add_key(fake, bg, tier="power", models={"mock-upstream": ["mock/small", "mock/large"]})
    p = copy.deepcopy(POLICY)
    p["teams"]["team-a"]["tiers"] = ["standard"]
    write(path, p)
    r.sweep()
    assert fake.keys[k["id"]]["is_active"] is False
    write(path, POLICY)
    r.sweep()
    assert fake.keys[k["id"]]["is_active"] is False
    assert not any(b == {"is_active": True} for _, _, b in fake.mutating_calls())


def test_team_removed_disables_keys_before_delete(env):
    fake, r, path, bg = env
    r.sweep()
    k = add_key(fake, bg, team="team-c")
    p = copy.deepcopy(POLICY)
    del p["teams"]["team-c"]
    write(path, p)
    r.sweep()
    order = [(m, u) for m, u, _ in fake.mutating_calls()]
    i_disable = order.index(("PUT", f"/api/governance/virtual-keys/{k['id']}"))
    i_delete = next(i for i, (m, u) in enumerate(order) if m == "DELETE" and "/teams/" in u)
    assert i_disable < i_delete
    assert fake.keys[k["id"]]["is_active"] is False
    assert all(not (v["is_active"] and v["team_id"] is None) for v in fake.keys.values())


def test_key_without_team_is_an_anomaly_not_a_disable(env):
    fake, r, _, bg = env
    r.sweep()
    k = add_key(fake, bg)
    fake.keys[k["id"]]["team_id"] = None
    r.sweep()
    assert fake.keys[k["id"]]["is_active"] is True
    assert r.status["last_counts"]["anomalies"] == 1


def disables(fake):
    return [c for c in fake.mutating_calls() if c[0] == "PUT" and c[2] == {"is_active": False}]


def test_list_without_team_id_disables_nothing(env):
    fake, r, _, bg = env
    r.sweep()
    for i in range(8):
        add_key(fake, bg, sub=f"s{i}")
    fake.list_without_team_id = True
    r.sweep()
    assert disables(fake) == [] and all(v["is_active"] for v in fake.keys.values())


def test_empty_team_list_aborts_without_duplicates_or_disables(env):
    fake, r, _, bg = env
    r.sweep()
    for i in range(3):
        add_key(fake, bg, sub=f"s{i}")
    fake.teams_list_override = {"teams": [], "count": 0}
    res = r.sweep()
    assert res.get("aborted")
    assert len(fake.teams) == 3 and disables(fake) == []
    assert not [c for c in fake.mutating_calls() if c[0] == "POST" and c[1].endswith("/teams")][3:]


def test_unrecognised_list_wrapper_raises_and_sweep_takes_no_action(env):
    fake, r, _, bg = env
    r.sweep()
    add_key(fake, bg)
    fake.keys_wrapper = "data_v2"
    n = len(fake.mutating_calls())
    with pytest.raises(gov.GovError):
        r.sweep()
    assert len(fake.mutating_calls()) == n


def test_disable_breaker(env):
    fake, r, path, bg = env
    r.sweep()
    for i in range(8):
        add_key(fake, bg, tier="power", sub=f"p{i}", models={"mock-upstream": ["mock/small", "mock/large"]})
    p = copy.deepcopy(POLICY)
    p["teams"]["team-a"]["tiers"] = ["standard"]
    write(path, p)
    res = r.sweep()
    assert res.get("aborted") == "disable breaker" and disables(fake) == []
    assert rc.METRICS.get("reconciler_breaker_trips_total") >= 1


def test_at_most_one_team_deleted_per_sweep(env):
    fake, r, path, _ = env
    r.sweep()
    p = copy.deepcopy(POLICY)
    p["teams"] = {"team-a": p["teams"]["team-a"]}
    write(path, p)
    r.sweep()
    assert len(fake.teams) == 2
    r.sweep()
    assert len(fake.teams) == 1


@pytest.mark.parametrize("content", ["{not json", json.dumps({"teams": {}, "tiers": {}})])
def test_invalid_policy_means_no_action(env, content):
    fake, r, path, _ = env
    r.sweep()
    n = len(fake.mutating_calls())
    path.write_text(content)
    assert r.sweep() == {"skipped": "policy unavailable"}
    assert len(fake.mutating_calls()) == n


def test_crash_mid_sweep_resumes(env):
    fake, r, path, bg = env
    r.sweep()
    keys = [add_key(fake, bg, sub=f"s{i}", label="k") for i in range(6)]
    r.sweep()
    p = copy.deepcopy(POLICY)
    p["tiers"]["standard"]["key_budget"]["max_usd"] = 7
    write(path, p)
    fake.fail_key_puts = 4  # the pod "dies" part-way: 4 of 6 key updates fail
    r.sweep()
    assert not r.status["converged"]
    r.sweep()
    assert all(fake.keys[k["id"]]["budgets"][0]["max_limit"] == 7.0 for k in keys)
    r.sweep()
    assert r.status["converged"]


def test_unmanaged_keys_untouched(env):
    fake, r, _, bg = env
    r.sweep()
    other = bg.create_key({"name": "someone-else", "metadata": {"owner_sub": "x"}})
    r.sweep()
    assert not any(other["id"] in u for m, u, _ in fake.mutating_calls() if m == "PUT")


def test_key_without_allow_all_keys_is_repaired(env):
    """Found live: a provider config with no key_ids is deny-all ("no keys found for provider")."""
    fake, r, _, bg = env
    r.sweep()
    k = add_key(fake, bg)
    for pc in fake.keys[k["id"]]["provider_configs"]:
        pc["allow_all_keys"] = False
    r.sweep()
    pcs = fake.keys[k["id"]]["provider_configs"]
    assert pcs and all(gov.allows_all_keys(pc) for pc in pcs)
    put = [c for c in fake.calls if c[0] == "PUT" and k["id"] in c[1] and "provider_configs" in c[2]]
    assert put and all(pc.get("key_ids") == ["*"] for pc in put[-1][2]["provider_configs"])
    n = len(fake.mutating_calls())
    r.sweep()
    assert len(fake.mutating_calls()) == n  # converged: no repeat PUT
