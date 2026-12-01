#!/usr/bin/env python3
"""Exceptions via approval: Jira ticket -> policy change (PR), and the CI check that verifies it.

  jira_to_mr.py build  --ticket T.json [--policy lab/poc/policy/policy.yaml] [--open-pr]
      Validates the ticket (strict patterns, status Approved), adds/updates the exception in that team's block by
      YAML round-trip (load -> edit -> dump; never string templating), re-renders policy.json, and with --open-pr
      creates a branch, commit, push and PR using subprocess argv lists only (no shell).
  jira_to_mr.py verify --base BASE.yaml --head HEAD.yaml [--fixtures tests/poc/fixtures/jira]
      CI gate: head is schema-valid and under ceilings. If any exception entry is new/changed: base and head differ
      only inside teams.<t>.exceptions, and every such entry names a ticket that exists, is Approved, belongs to the
      same team, and asks for exactly what the entry grants. --require-exception (exception branches) also fails a
      PR that adds no exception. Exit 1 with a JSON report on any failure.
In the lab the "Jira" is the fixture directory; at the Project the same check would query Jira's API.
Needs PyYAML and jsonschema.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "poc"))
import render_policy as rp  # noqa: E402

import yaml  # noqa: E402

TICKET_RE = re.compile(r"^POC-[0-9]{1,6}$")
TEAM_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
PROVIDER_RE = TEAM_RE
MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9./_-]{0,63}$")
DATE_RE = re.compile(r"^20[0-9]{2}-[01][0-9]-[0-3][0-9]$")
DEFAULT_FIXTURES = ROOT / "tests" / "poc" / "fixtures" / "jira"


class TicketError(ValueError):
    pass


def parse_ticket(doc: dict) -> dict:
    """Strictly extract (key, status, team, exception) from a Jira webhook-shaped document."""
    issue = doc.get("issue") if isinstance(doc, dict) else None
    if not isinstance(issue, dict):
        raise TicketError("no issue object")
    key = issue.get("key")
    f = issue.get("fields") or {}
    status = ((f.get("status") or {}).get("name"))
    team = f.get("customfield_team")
    ch = f.get("customfield_change") or {}
    if not isinstance(key, str) or not TICKET_RE.fullmatch(key):
        raise TicketError("bad ticket key")
    if not isinstance(team, str) or not TEAM_RE.fullmatch(team):
        raise TicketError("bad team")
    exc = {"ticket": key}
    kind = ch.get("type")
    if kind == "add_models":
        prov, models = ch.get("provider"), ch.get("models")
        if not isinstance(prov, str) or not PROVIDER_RE.fullmatch(prov):
            raise TicketError("bad provider")
        if not isinstance(models, list) or not models or not all(isinstance(m, str) and MODEL_RE.fullmatch(m) for m in models):
            raise TicketError("bad model list")
        exc["models"] = {prov: sorted(set(models))}
    elif kind == "team_budget":
        v = ch.get("team_budget_usd")
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 < v <= 100000:
            raise TicketError("bad budget")
        exc["team_budget_usd"] = v
    else:
        raise TicketError("unknown change type")
    if "expires" in ch:
        if not isinstance(ch["expires"], str) or not DATE_RE.fullmatch(ch["expires"]):
            raise TicketError("bad expiry date")
        exc["expires"] = ch["expires"]
    return {"key": key, "status": status, "team": team, "exception": exc}


def load_fixture(fixtures: Path, key: str) -> dict | None:
    p = fixtures / f"{key}.json"
    if not TICKET_RE.fullmatch(key) or not p.is_file():
        return None
    return json.loads(p.read_text())


def apply_exception(policy: dict, team: str, exc: dict) -> dict:
    p = copy.deepcopy(policy)
    if team not in p.get("teams", {}):
        raise TicketError(f"team {team} not in policy")
    lst = [e for e in p["teams"][team].get("exceptions", []) if e.get("ticket") != exc["ticket"]]
    lst.append(exc)
    p["teams"][team]["exceptions"] = lst
    return p


def dump_yaml(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=None, width=120)


def run(argv: list[str]) -> subprocess.CompletedProcess:
    assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
    return subprocess.run(argv, check=True, cwd=ROOT, capture_output=True, text=True)


def build(ticket_path: Path, policy_path: Path, open_pr: bool) -> int:
    t = parse_ticket(json.loads(ticket_path.read_text()))
    if t["status"] != "Approved":
        raise TicketError(f"ticket {t['key']} is not Approved")
    doc = rp.load_yaml(policy_path)
    new = apply_exception(doc, t["team"], t["exception"])
    errs = rp.validate(new)
    if errs:
        raise TicketError("; ".join(errs))
    policy_path.write_text(dump_yaml(new))
    json_path = policy_path.with_suffix(".json")
    json_path.write_text(rp.render(new))
    print(json.dumps({"ticket": t["key"], "team": t["team"], "exception": t["exception"]}))
    if open_pr:
        branch = f"policy-exception/{t['key'].lower()}"
        msg = f"policy: exception {t['key']} for {t['team']}"
        rel = [str(policy_path.relative_to(ROOT)), str(json_path.relative_to(ROOT))]
        run(["git", "switch", "-c", branch])
        run(["git", "add", "--", *rel])
        run(["git", "commit", "-m", msg])
        run(["git", "push", "-u", "origin", branch])
        run(["gh", "pr", "create", "--base", "main", "--head", branch, "--title", msg,
             "--body", f"Automated from approved ticket {t['key']} (team {t['team']}). CI verifies the ticket."])
    return 0


def _exceptions(d: dict) -> dict:
    return {n: t.get("exceptions", []) for n, t in d.get("teams", {}).items()}


def verify(base: dict, head: dict, fixtures: Path, require_exception: bool = False) -> list[str]:
    """Exception entries are the automated path: any new/changed entry must be ticket-backed and the PR must change
    nothing else. A PR that changes no exception is a normal human-reviewed policy PR (not this gate's business)
    unless require_exception is set (branches created by `build`)."""
    errs = rp.validate(head)
    if errs:
        return errs
    exc_changed = any(e not in _exceptions(base).get(n, []) for n, lst in _exceptions(head).items() for e in lst)
    strip = lambda d: {**d, "teams": {n: {**t, "exceptions": []} for n, t in d["teams"].items()}}  # noqa: E731
    if not exc_changed:
        return ["no new exception entry on an exception branch"] if require_exception else []
    if set(base.get("teams", {})) != set(head.get("teams", {})) or strip(base) != strip(head):
        return ["edit outside teams.<team>.exceptions"]
    out, seen = [], set()
    for team, t in head["teams"].items():
        old = base["teams"][team].get("exceptions", [])
        for e in t.get("exceptions", []):
            if e in old:
                continue
            key = e.get("ticket", "")
            if key in seen:
                out.append(f"{team}: ticket {key} used twice")
            seen.add(key)
            doc = load_fixture(fixtures, key)
            if doc is None:
                out.append(f"{team}: ticket {key} not found (forged?)")
                continue
            try:
                tk = parse_ticket(doc)
            except TicketError as x:
                out.append(f"{team}: ticket {key} invalid: {x}")
                continue
            if tk["status"] != "Approved":
                out.append(f"{team}: ticket {key} status is {tk['status']!r}, not Approved")
            if tk["team"] != team:
                out.append(f"{team}: ticket {key} belongs to {tk['team']} (cross-team edit)")
            if tk["exception"] != e:
                out.append(f"{team}: entry does not match what ticket {key} approved")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--ticket", required=True)
    b.add_argument("--policy", default=str(ROOT / "lab/poc/policy/policy.yaml"))
    b.add_argument("--open-pr", action="store_true")
    v = sub.add_parser("verify")
    v.add_argument("--base", required=True)
    v.add_argument("--head", default=str(ROOT / "lab/poc/policy/policy.yaml"))
    v.add_argument("--fixtures", default=str(DEFAULT_FIXTURES))
    v.add_argument("--require-exception", action="store_true", help="the PR must be an exception change (exception branches)")
    a = ap.parse_args()
    if a.cmd == "build":
        try:
            return build(Path(a.ticket), Path(a.policy), a.open_pr)
        except (TicketError, ValueError) as e:
            print(json.dumps({"ok": False, "error": str(e)}))
            return 1
    errs = verify(rp.load_yaml(Path(a.base)), rp.load_yaml(Path(a.head)), Path(a.fixtures), a.require_exception)
    print(json.dumps({"ok": not errs, "errors": errs}, indent=2))
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
