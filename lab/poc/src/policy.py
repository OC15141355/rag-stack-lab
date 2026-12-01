"""Policy model shared by the reconciler, the broker and the exception tooling (stdlib only).

The source of truth is lab/poc/policy/policy.yaml (validated by policy.schema.json in CI). Pods read the
rendered policy.json from an unhashed ConfigMap, so a merged change reaches them without a restart.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json

BUDGET_RESETS = {"1d", "1w", "1M", "1Q"}


class PolicyError(ValueError):
    pass


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def version_of(policy: dict) -> str:
    """Content hash: any change to the policy file changes the version."""
    return hashlib.sha256(canonical(policy).encode()).hexdigest()[:12]


def load(path: str) -> dict:
    with open(path) as f:
        p = json.load(f)
    check(p)
    return p


def check(p: dict) -> None:
    """Semantic checks beyond the JSON schema (also run in the pods, which have no jsonschema)."""
    if not isinstance(p, dict) or not isinstance(p.get("teams"), dict) or not isinstance(p.get("tiers"), dict):
        raise PolicyError("policy needs teams and tiers maps")
    if not p["teams"] or not p["tiers"]:
        raise PolicyError("policy with no teams or no tiers is refused (would remove everything)")
    prov_models = {prov: set(v.get("models", [])) for prov, v in p.get("providers", {}).items()}
    for tname, tier in p["tiers"].items():
        for prov, models in tier.get("models", {}).items():
            if prov not in prov_models or not set(models) <= prov_models[prov]:
                raise PolicyError(f"tier {tname}: unknown provider/model")
    groups = set()
    for team, t in p["teams"].items():
        if not t.get("tiers") or any(x not in p["tiers"] for x in t["tiers"]):
            raise PolicyError(f"team {team}: unknown tier")
        if t.get("default_tier") not in t["tiers"]:
            raise PolicyError(f"team {team}: default_tier not in tiers")
        g = t.get("group", team)
        if g in groups:
            raise PolicyError(f"group {g} mapped to two teams")
        groups.add(g)
    for msg in ceiling_violations(p):
        raise PolicyError(msg)


def _active(exc: dict, today: dt.date) -> bool:
    exp = exc.get("expires")
    if not exp:
        return True
    return dt.date.fromisoformat(str(exp)) >= today


def ceiling_violations(p: dict) -> list[str]:
    c = p.get("ceilings", {})
    out = []
    prov_models = {prov: set(v.get("models", [])) for prov, v in p.get("providers", {}).items()}
    for name, tier in p.get("tiers", {}).items():
        if tier["key_budget"]["max_usd"] > c.get("key_budget_usd", 0):
            out.append(f"tier {name}: key budget above ceiling")
        rl = tier.get("key_rate_limit", {})
        if rl.get("requests_per_min", 0) > c.get("requests_per_min", 0):
            out.append(f"tier {name}: key request rate above ceiling")
        if rl.get("tokens_per_min", 0) > c.get("tokens_per_min", 0):
            out.append(f"tier {name}: key token rate above ceiling")
    if p.get("key_defaults", {}).get("keys_per_user", 0) > c.get("keys_per_user", 0):
        out.append("key_defaults: keys_per_user above ceiling")
    for team, t in p.get("teams", {}).items():
        if t["budget"]["max_usd"] > c.get("team_budget_usd", 0):
            out.append(f"team {team}: budget above ceiling")
        rl = t.get("rate_limit", {})
        if rl.get("requests_per_min", 0) > c.get("team_requests_per_min", 0):
            out.append(f"team {team}: request rate above ceiling")
        if rl.get("tokens_per_min", 0) > c.get("team_tokens_per_min", 0):
            out.append(f"team {team}: token rate above ceiling")
        for e in t.get("exceptions", []):
            if e.get("team_budget_usd", 0) > c.get("team_budget_usd", 0):
                out.append(f"team {team}: exception {e.get('ticket')} budget above ceiling")
            for prov, models in e.get("models", {}).items():
                for m in models:
                    if m not in c.get("exception_models", []) or m not in prov_models.get(prov, set()):
                        out.append(f"team {team}: exception {e.get('ticket')} model {prov}/{m} not allowed")
    return out


def team_for_groups(p: dict, groups: list[str]) -> list[str]:
    """Teams whose Keycloak group is in the token's groups claim (leading '/' tolerated)."""
    gs = {g.lstrip("/") for g in groups or []}
    return sorted(team for team, t in p["teams"].items() if t.get("group", team) in gs)


def effective_team(p: dict, team: str, today: dt.date | None = None) -> dict:
    """Team budget/limits after active exceptions."""
    today = today or dt.date.today()
    t = p["teams"][team]
    budget = t["budget"]["max_usd"]
    for e in t.get("exceptions", []):
        if _active(e, today) and "team_budget_usd" in e:
            budget = max(budget, e["team_budget_usd"])
    return {"name": team, "budget": {"max_usd": budget, "reset": t["budget"]["reset"]},
            "rate_limit": dict(t.get("rate_limit", {}))}


def effective_key(p: dict, team: str, tier: str, today: dt.date | None = None) -> dict | None:
    """Desired key policy for (team, tier); None if the team may not use that tier (any more)."""
    today = today or dt.date.today()
    t = p["teams"].get(team)
    if t is None or tier not in t.get("tiers", []) or tier not in p["tiers"]:
        return None
    ti = p["tiers"][tier]
    models: dict[str, set] = {prov: set(ms) for prov, ms in ti.get("models", {}).items()}
    for e in t.get("exceptions", []):
        if _active(e, today):
            for prov, ms in e.get("models", {}).items():
                models.setdefault(prov, set()).update(ms)
    out = {"models": {prov: sorted(ms) for prov, ms in sorted(models.items()) if ms},
           "budget": {"max_usd": ti["key_budget"]["max_usd"], "reset": ti["key_budget"]["reset"]},
           "rate_limit": dict(ti.get("key_rate_limit", {}))}
    out["hash"] = hashlib.sha256(canonical(out).encode()).hexdigest()[:12]
    return out


def bifrost_rate_limit(rl: dict) -> dict:
    out = {}
    if "requests_per_min" in rl:
        out.update(request_max_limit=int(rl["requests_per_min"]), request_reset_duration="1m")
    if "tokens_per_min" in rl:
        out.update(token_max_limit=int(rl["tokens_per_min"]), token_reset_duration="1m")
    return out
