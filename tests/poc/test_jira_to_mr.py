import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("jsonschema")
import jira_to_mr as jm  # noqa: E402
import render_policy as rp  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests/poc/fixtures/jira"
from conftest import BASE_POLICY_YAML
POLICY_YAML = BASE_POLICY_YAML


@pytest.fixture
def work(tmp_path):
    p = tmp_path / "policy.yaml"
    shutil.copy(POLICY_YAML, p)
    return p


def build(work, key, open_pr=False):
    return jm.build(FIX / f"{key}.json", work, open_pr)


def test_repo_yaml_is_in_round_trip_form():
    # build() dumps with dump_yaml; keeping the file in that form makes exception PRs minimal diffs
    assert jm.dump_yaml(rp.load_yaml(POLICY_YAML)) == POLICY_YAML.read_text()


def test_approved_ticket_builds_and_verifies(work):
    base = rp.load_yaml(work)
    assert build(work, "POC-101") == 0
    head = rp.load_yaml(work)
    assert head["teams"]["team-a"]["exceptions"] == [
        {"ticket": "POC-101", "models": {"mock-upstream": ["mock/premium"]}, "expires": "2027-03-31"}]
    assert json.loads(work.with_suffix(".json").read_text()) == head
    assert jm.verify(base, head, FIX) == []
    assert build(work, "POC-101") == 0 and rp.load_yaml(work) == head   # idempotent


def test_budget_ticket(work):
    base = rp.load_yaml(work)
    build(work, "POC-102")
    assert jm.verify(base, rp.load_yaml(work), FIX) == []


@pytest.mark.parametrize("key,msg", [("POC-103", "not Approved"), ("POC-105", "ceiling"),
                                     ("POC-106", "bad model list")])
def test_build_refuses(work, key, msg):
    before = work.read_text()
    with pytest.raises(jm.TicketError, match=msg):
        build(work, key)
    assert work.read_text() == before


def head_with(team, exc):
    base = rp.load_yaml(POLICY_YAML)
    head = copy.deepcopy(base)
    head["teams"][team]["exceptions"].append(exc)
    return base, head


def test_verify_forged_ticket_not_found():
    base, head = head_with("team-a", {"ticket": "POC-999", "models": {"mock-upstream": ["mock/premium"]}})
    assert any("not found" in e for e in jm.verify(base, head, FIX))


def test_verify_forged_status():
    base, head = head_with("team-a", {"ticket": "POC-103", "models": {"nvidia-hosted": ["chat/glm"]}})
    assert any("not Approved" in e for e in jm.verify(base, head, FIX))


def test_verify_forged_content_mismatch():
    base, head = head_with("team-a", {"ticket": "POC-101", "models": {"mock-upstream": ["mock/premium", "mock/large"]},
                                      "expires": "2027-03-31"})
    assert any("does not match" in e for e in jm.verify(base, head, FIX))


def test_verify_cross_team():
    base, head = head_with("team-a", {"ticket": "POC-104", "models": {"mock-upstream": ["mock/large"]}})
    assert any("cross-team" in e for e in jm.verify(base, head, FIX))


def test_verify_over_ceiling():
    base, head = head_with("team-b", {"ticket": "POC-105", "team_budget_usd": 5000})
    assert any("ceiling" in e for e in jm.verify(base, head, FIX))


def test_verify_injection_payload():
    base, head = head_with("team-a", {"ticket": "POC-106",
                                      "models": {"mock-upstream": ['mock/premium"; git push --force origin main; echo "']}})
    assert jm.verify(base, head, FIX)


def test_verify_edit_outside_exceptions():
    base = rp.load_yaml(POLICY_YAML)
    head = copy.deepcopy(base)
    head["teams"]["team-a"]["budget"]["max_usd"] = 900
    head["teams"]["team-a"]["exceptions"].append({"ticket": "POC-101", "models": {"mock-upstream": ["mock/premium"]},
                                                  "expires": "2027-03-31"})
    assert jm.verify(base, head, FIX) == ["edit outside teams.<team>.exceptions"]
    head = copy.deepcopy(base)
    head["ceilings"]["team_budget_usd"] = 900
    assert jm.verify(base, head, FIX) == []           # normal reviewed PR: not this gate's business
    assert jm.verify(base, head, FIX, require_exception=True) == ["no new exception entry on an exception branch"]
    head["teams"]["team-a"]["budget"]["max_usd"] = 950   # but still schema/ceiling-checked (ceiling now 900)
    assert any("ceiling" in e for e in jm.verify(base, head, FIX))


def test_open_pr_uses_argv_lists_only(work, monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        assert isinstance(argv, list) and "shell" not in kw
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(jm.subprocess, "run", fake_run)
    monkeypatch.setattr(jm, "ROOT", work.parent)
    build(work, "POC-101", open_pr=True)
    assert [c[0] for c in calls] == ["git", "git", "git", "git", "gh"]
    assert calls[0] == ["git", "switch", "-c", "policy-exception/poc-101"]


def test_cli_verify_exit_codes(tmp_path):
    base = tmp_path / "base.yaml"
    shutil.copy(POLICY_YAML, base)
    head = tmp_path / "head.yaml"
    b, h = head_with("team-a", {"ticket": "POC-104", "models": {"mock-upstream": ["mock/large"]}})
    head.write_text(jm.dump_yaml(h))
    import sys
    r = subprocess.run([sys.executable, str(ROOT / "scripts/poc/jira_to_mr.py"), "verify", "--base", str(base),
                        "--head", str(head)], capture_output=True, text=True)
    assert r.returncode == 1 and "cross-team" in r.stdout
    r = subprocess.run([sys.executable, str(ROOT / "scripts/poc/jira_to_mr.py"), "verify", "--base", str(base),
                        "--head", str(base)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
