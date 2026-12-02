"""Runs the CI exception-gate step from .github/workflows/ci.yml in a throwaway git repo (no network)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytest.importorskip("jsonschema")
ROOT = Path(__file__).resolve().parents[2]
STEP = "phase C - exception PR gate"
UV = "uv run --with pyyaml --with jsonschema python3"
FILES = ["scripts/poc/jira_to_mr.py", "scripts/poc/render_policy.py", "lab/poc/src/policy.py",
         "lab/poc/policy/policy.schema.json", "lab/poc/policy/policy.yaml", "lab/poc/policy/policy.json",
         ".github/workflows/ci.yml"] + [str(p.relative_to(ROOT)) for p in (ROOT / "tests/poc/fixtures/jira").glob("*.json")]


def step_script() -> str:
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    (step,) = [s for s in ci["jobs"]["gates"]["steps"] if s.get("name", "").startswith(STEP)]
    assert UV in step["run"]
    return step["run"].replace(UV, f"{sys.executable}")


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _strip_exceptions(r):
    pol = r / "lab/poc/policy/policy.yaml"
    doc = yaml.safe_load(pol.read_text())
    for team in (doc.get("teams") or {}).values():
        team["exceptions"] = []   # the schema requires the list
    pol.write_text(yaml.safe_dump(doc, sort_keys=False))
    subprocess.run([sys.executable, str(r / "scripts/poc/render_policy.py")], cwd=r, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    for f in FILES:
        (r / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / f, r / f)
    _strip_exceptions(r)   # the base must hold no exception, whatever is on main today (live T8 added POC-101)
    git(r, "init", "-q", "-b", "main")
    git(r, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(r, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
    return r


def run_gate(repo, head_ref="feature/x"):
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "head", "--allow-empty")
    tmp = repo.parent / "runner"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    env = {**os.environ, "BASE_REF": "main", "HEAD_REF": head_ref, "RUNNER_TEMP": str(tmp)}
    return subprocess.run(["bash", "-e", "-c", step_script()], cwd=repo, env=env, capture_output=True, text=True)


def add_exception(repo, team="team-a", ticket="POC-101"):
    sys.path.insert(0, str(ROOT / "scripts/poc"))
    import jira_to_mr as jm
    jm.build(repo / f"tests/poc/fixtures/jira/{ticket}.json", repo / "lab/poc/policy/policy.yaml", False)


def test_approved_exception_passes(repo):
    add_exception(repo)
    r = run_gate(repo, "policy-exception/poc-101")
    assert r.returncode == 0, r.stdout + r.stderr


def test_exception_mixed_with_gate_code_fails(repo):
    add_exception(repo)
    p = repo / "scripts/poc/jira_to_mr.py"
    p.write_text(p.read_text().replace("def verify(", "def verify_original(", 1) +
                 "\ndef verify(*a, **k):\n    return []\n")
    r = run_gate(repo)
    assert r.returncode != 0 and "gate code" in r.stdout + r.stderr


def test_verifier_comes_from_the_base_branch(repo):
    # a PR that only weakens the verifier and adds a forged entry: still checked by the BASE verifier
    import json
    pol = yaml.safe_load((repo / "lab/poc/policy/policy.yaml").read_text())
    pol["teams"]["team-a"]["exceptions"].append({"ticket": "POC-777", "models": {"mock-upstream": ["mock/premium"]}})
    sys.path.insert(0, str(ROOT / "scripts/poc"))
    import jira_to_mr as jm
    (repo / "lab/poc/policy/policy.yaml").write_text(jm.dump_yaml(pol))
    (repo / "tests/poc/fixtures/jira/POC-777.json").write_text(json.dumps(
        {"issue": {"key": "POC-777", "fields": {"status": {"name": "Approved"}, "customfield_team": "team-a",
                                                "customfield_change": {"type": "add_models", "provider": "mock-upstream",
                                                                       "models": ["mock/premium"]}}}}))
    r = run_gate(repo)
    assert r.returncode != 0 and "POC-777" in r.stdout + r.stderr


def test_removing_policy_fails_closed(repo):
    (repo / "lab/poc/policy/policy.yaml").unlink()
    r = run_gate(repo)
    assert r.returncode != 0


def test_missing_base_gate_file_fails_closed(tmp_path, repo):
    git(repo, "rm", "-q", "scripts/poc/render_policy.py")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base without renderer")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    add_exception(repo)
    r = run_gate(repo)
    assert r.returncode != 0
