import copy
import datetime as dt
import json
from pathlib import Path

import pytest

import policy as pol

ROOT = Path(__file__).resolve().parents[2]
from conftest import BASE_POLICY_JSON
P = json.loads(BASE_POLICY_JSON.read_text())


def test_repo_policy_is_valid():
    pol.check(P)
    assert set(P["teams"]) == {"team-a", "team-b", "team-c"}


def test_effective_key_standard_and_tier_refusal():
    k = pol.effective_key(P, "team-b", "standard")
    assert k["models"] == {"mock-upstream": ["mock/small"], "nvidia-hosted": ["chat/nemotron"]}
    assert pol.effective_key(P, "team-b", "power") is None
    assert pol.effective_key(P, "nope", "standard") is None


def test_exception_adds_model_until_expiry():
    p = copy.deepcopy(P)
    p["teams"]["team-a"]["exceptions"].append({"ticket": "POC-1", "models": {"mock-upstream": ["mock/premium"]},
                                               "expires": "2027-01-31"})
    before = pol.effective_key(p, "team-a", "standard", dt.date(2027, 1, 31))
    after = pol.effective_key(p, "team-a", "standard", dt.date(2027, 2, 1))
    assert "mock/premium" in before["models"]["mock-upstream"]
    assert "mock/premium" not in after["models"]["mock-upstream"]
    assert before["hash"] != after["hash"]


def test_exception_raises_team_budget():
    p = copy.deepcopy(P)
    p["teams"]["team-b"]["exceptions"].append({"ticket": "POC-2", "team_budget_usd": 300})
    assert pol.effective_team(p, "team-b")["budget"]["max_usd"] == 300


@pytest.mark.parametrize("mutate,msg", [
    (lambda p: p["teams"]["team-a"]["budget"].update(max_usd=5000), "budget above ceiling"),
    (lambda p: p["tiers"]["power"]["key_budget"].update(max_usd=500), "key budget above ceiling"),
    (lambda p: p["teams"]["team-a"]["exceptions"].append({"ticket": "POC-3", "models": {"mock-upstream": ["mock/huge"]}}),
     "not allowed"),
    (lambda p: p["teams"]["team-a"]["exceptions"].append({"ticket": "POC-4", "models": {"mock-upstream": ["mock/small"]}}),
     "not allowed"),
    (lambda p: p["teams"]["team-a"].update(default_tier="gold"), "default_tier"),
    (lambda p: p["teams"]["team-b"].update(group="team-a"), "two teams"),
])
def test_semantic_rejections(mutate, msg):
    p = copy.deepcopy(P)
    mutate(p)
    with pytest.raises(pol.PolicyError, match=msg):
        pol.check(p)


def test_team_for_groups_tolerates_full_paths():
    assert pol.team_for_groups(P, ["/team-a"]) == ["team-a"]
    assert pol.team_for_groups(P, ["team-a", "team-b"]) == ["team-a", "team-b"]
    assert pol.team_for_groups(P, ["other"]) == []


def test_version_changes_with_content():
    p = copy.deepcopy(P)
    v = pol.version_of(p)
    p["teams"]["team-c"]["budget"]["max_usd"] = 501
    assert pol.version_of(p) != v
