"""Policy reconciler: level-triggered full sweep of policy.json into Bifrost, through the admin proxy.

Rules (spec 3): compare-and-skip (only changed fields are sent); carries existing provider-config and budget ids;
never sends usage fields or reset_budget_usage; stamps metadata.policy_version (hash of the key's effective policy);
never re-enables a key; disables a team's keys (and verifies) before deleting the team; at most
POC_MAX_TEAM_DELETES per sweep; an unreadable/invalid policy means no action. A crash simply resumes on the next
sweep because every sweep recomputes from current state.
Fail-safe (fix round 1): an unrecognised list response raises (no action); the sweep aborts before any key action if
the team list is empty while keys reference teams, or a policy team is still missing after the team reconcile; a key
whose team binding cannot be confirmed is an anomaly (metric, no action), never an "orphan" to disable; and a sweep
that would disable more than max(POC_DISABLE_BREAKER_MIN, POC_DISABLE_BREAKER_PCT % of managed keys) aborts.
"""
from __future__ import annotations

import datetime as dt
import math
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import gov
import poclib
import policy as pol

METRICS = poclib.Metrics()
for n, k, h in [("reconciler_sweeps_total", "counter", "Completed sweeps"),
                ("reconciler_sweep_errors_total", "counter", "Sweeps aborted by an error"),
                ("reconciler_policy_load_errors_total", "counter", "Unreadable or invalid policy files"),
                ("reconciler_updates_total", "counter", "Objects changed, by kind and reason"),
                ("reconciler_last_sweep_seconds", "gauge", "Duration of the last completed sweep"),
                ("reconciler_last_success_timestamp_seconds", "gauge", "End time of the last completed sweep"),
                ("reconciler_keys_managed", "gauge", "Managed keys seen in the last sweep"),
                ("reconciler_policy_info", "gauge", "Current policy version (label)"),
                ("reconciler_aborts_total", "counter", "Sweeps aborted before any key action, by reason"),
                ("reconciler_breaker_trips_total", "counter", "Sweeps where planned disables exceeded the breaker"),
                ("reconciler_anomalies_total", "counter", "Keys left untouched because their team binding is inconsistent")]:
    METRICS.declare(n, k, h)

EPS = 1e-9


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def budget_diff(actual: list[dict], desired: dict, carry_ids: bool) -> list[dict] | None:
    """None if the actual budgets already match; else the budgets body (one budget, id carried)."""
    want_max, want_reset = float(desired["max_usd"]), desired["reset"]
    if len(actual) == 1 and actual[0].get("reset_duration") == want_reset and \
            abs((_num(actual[0].get("max_limit")) or -1) - want_max) < EPS:
        return None
    b = {"max_limit": want_max, "reset_duration": want_reset}
    same = [x for x in actual if x.get("reset_duration") == want_reset] or (actual if len(actual) == 1 else [])
    if carry_ids and same and same[0].get("id") is not None:
        b["id"] = same[0]["id"]
    return [b]


def rate_diff(actual: dict, desired_rl: dict) -> dict | None:
    want = pol.bifrost_rate_limit(desired_rl)

    def same(a, b):
        na, nb = _num(a), _num(b)
        return na == nb if na is not None and nb is not None else str(a) == str(b)

    if all(same(actual.get(k), v) for k, v in want.items()):
        return None
    return want


def key_update(vk: dict, desired: dict, version_key: str, carry_ids: bool) -> dict:
    """The minimal PUT body that brings vk to `desired` (empty dict = nothing to do)."""
    body = {}
    actual_models = gov.provider_models(vk)
    pcs_now = [pc for pc in vk.get("provider_configs") or [] if isinstance(pc, dict)]
    keys_ok = all(gov.allows_all_keys(pc) for pc in pcs_now if pc.get("provider") in desired["models"])
    if actual_models != desired["models"] or not keys_ok:
        by_prov = {pc.get("provider"): pc for pc in vk.get("provider_configs") or [] if isinstance(pc, dict)}
        pcs = []
        for prov in sorted(set(desired["models"]) | set(by_prov)):
            pc = {"provider": prov, "allowed_models": desired["models"].get(prov, []), "weight": 1, "key_ids": ["*"]}
            if carry_ids and by_prov.get(prov, {}).get("id") is not None:
                pc["id"] = by_prov[prov]["id"]
            pcs.append(pc)
        body["provider_configs"] = pcs
    b = budget_diff(gov.budgets(vk), desired["budget"], carry_ids)
    if b is not None:
        body["budgets"] = b
    rl = rate_diff(gov.rate_limit(vk), desired["rate_limit"])
    if rl is not None:
        body["rate_limit"] = rl
    md = gov.metadata(vk)
    if md.get(version_key) != desired["hash"] or body:
        new_md = {k: str(v) for k, v in md.items()}
        new_md[version_key] = desired["hash"]
        if new_md != md:
            body["metadata"] = new_md
    return body


class Reconciler:
    def __init__(self, g: gov.Gov, policy_path: str, workers: int = 4, carry_ids: bool = True,
                 max_team_deletes: int = 1, today=None, disable_pct: float = 1.0, disable_min: int = 5):
        self.g, self.policy_path, self.workers = g, policy_path, workers
        self.carry_ids, self.max_team_deletes = carry_ids, max_team_deletes
        self.today = today or dt.date.today
        self.disable_pct, self.disable_min = disable_pct, disable_min
        self._known_team_ids: set = set()
        self.status = {"started_at": time.time(), "hostname": socket.gethostname(), "sweeps": 0,
                       "policy_version": None, "policy_loaded_at": None, "converged": False}
        self._lock = threading.Lock()
        self._policy_mtime = None

    def load_policy(self) -> dict | None:
        try:
            p = pol.load(self.policy_path)
        except (OSError, ValueError, KeyError, TypeError, pol.PolicyError) as e:
            METRICS.inc("reconciler_policy_load_errors_total")
            poclib.log("policy_load_failed", error=type(e).__name__, detail=str(e)[:200])
            return None
        v = pol.version_of(p)
        if v != self.status["policy_version"]:
            self.status.update(policy_version=v, policy_loaded_at=time.time())
            METRICS.clear("reconciler_policy_info")
            METRICS.set("reconciler_policy_info", 1, version=v)
            poclib.log("policy_loaded", policy_version=v)
        return p

    # -- teams
    def reconcile_teams(self, p: dict, teams: dict[str, dict], counts: dict):
        for name in sorted(p["teams"]):
            want = pol.effective_team(p, name, self.today())
            cur = teams.get(name)
            if cur is None:
                body = {"name": name, "budgets": [{"max_limit": float(want["budget"]["max_usd"]),
                                                    "reset_duration": want["budget"]["reset"]}],
                        "rate_limit": pol.bifrost_rate_limit(want["rate_limit"])}
                teams[name] = self.g.create_team(body) or {"name": name}
                counts["teams_created"] += 1
                METRICS.inc("reconciler_updates_total", kind="team", reason="create")
                poclib.log("team_created", team=name)
                continue
            body = {}
            b = budget_diff(gov.budgets(cur), want["budget"], self.carry_ids)
            if b is not None:
                body["budgets"] = b
            rl = rate_diff(gov.rate_limit(cur), want["rate_limit"])
            if rl is not None:
                body["rate_limit"] = rl
            if body:
                self.g.update_team(cur["id"], body)
                counts["teams_updated"] += 1
                METRICS.inc("reconciler_updates_total", kind="team", reason="drift_or_policy")
                poclib.log("team_updated", team=name, fields=sorted(body))

    def delete_removed_teams(self, p: dict, teams: dict[str, dict], keys: list[dict], counts: dict, limit: int):
        removed = [t for n, t in teams.items() if n not in p["teams"] and t.get("id")]
        for t in removed[: self.max_team_deletes]:
            mine = [k for k in keys if gov.team_id(k) == t["id"]]
            if sum(gov.is_active(k) for k in mine) > limit:
                METRICS.inc("reconciler_breaker_trips_total")
                poclib.log("team_delete_breaker", team=t.get("name"), active_keys=sum(gov.is_active(k) for k in mine),
                           limit=limit)
                continue
            for k in mine:
                if gov.is_active(k):
                    self.g.update_key(k["id"], {"is_active": False})
                    counts["keys_disabled"] += 1
                    METRICS.inc("reconciler_updates_total", kind="key", reason="team_removed")
            still = [k for k in self.g.list_keys(team_id=t["id"]) if gov.team_id(k) == t["id"] and gov.is_active(k)]
            if still:
                poclib.log("team_delete_deferred", team=t.get("name"), active_keys=len(still))
                continue
            self.g.delete_team(t["id"])
            counts["teams_deleted"] += 1
            METRICS.inc("reconciler_updates_total", kind="team", reason="delete")
            poclib.log("team_deleted", team=t.get("name"), keys_disabled=len(mine))
        if len(removed) > self.max_team_deletes:
            poclib.log("team_delete_limited", pending=len(removed) - self.max_team_deletes)

    # -- keys
    def plan_key(self, p: dict, teams_by_id: dict, vk: dict) -> tuple[str, dict | None]:
        """("ok", body|None) or ("anomaly", None). A key whose team binding cannot be confirmed (no team_id, an
        unknown team id, or a team that does not match its metadata) is never acted on: a missing field in a
        response must not look like an orphan. Keys of a team removed by policy are handled (disabled before the
        team is deleted) by delete_removed_teams."""
        ident = gov.identity(vk)
        team, tier = ident["team"], ident["tier"]
        tid = gov.team_id(vk)
        if tid is None or tid not in teams_by_id or teams_by_id[tid].get("name") != team or team not in p["teams"]:
            return "anomaly", None
        desired = pol.effective_key(p, team, tier, self.today())
        if desired is None:
            return "ok", ({"is_active": False} if gov.is_active(vk) else None)
        return "ok", (key_update(vk, desired, "policy_version", self.carry_ids) or None)

    def _abort(self, reason: str, counts: dict, **info) -> dict:
        METRICS.inc("reconciler_aborts_total", reason=reason)
        self.status.update(converged=False, last_abort={"reason": reason, "at": time.time(), **info})
        poclib.log("sweep_aborted", reason=reason, **info)
        return {"aborted": reason, **counts}

    def sweep(self) -> dict:
        t0 = time.time()
        counts = dict(teams_created=0, teams_updated=0, teams_deleted=0, keys_updated=0, keys_disabled=0,
                      keys_failed=0, anomalies=0)
        p = self.load_policy()
        if p is None:
            return {"skipped": "policy unavailable"}
        version = pol.version_of(p)
        self.status.update(sweep_started=t0)
        keys = self.g.list_keys()            # raises on an unrecognised shape: no action this sweep
        teams = {t.get("name"): t for t in self.g.list_teams() if t.get("name")}
        managed = [k for k in keys if gov.is_managed(k)]
        referenced = {gov.team_id(k) for k in keys if gov.team_id(k)}
        if not teams and (referenced or self._known_team_ids):
            return self._abort("team list empty while keys reference teams", counts, referenced=len(referenced))
        self.reconcile_teams(p, teams, counts)
        teams = {t.get("name"): t for t in self.g.list_teams() if t.get("name")}
        missing = sorted(n for n in p["teams"] if not teams.get(n, {}).get("id"))
        if missing:
            return self._abort("policy teams missing after team reconcile", counts, missing=missing)
        self._known_team_ids = {t["id"] for t in teams.values() if t.get("id")}
        limit = max(self.disable_min, math.floor(len(managed) * self.disable_pct / 100))
        self.delete_removed_teams(p, teams, keys, counts, limit)
        teams_by_id = {t["id"]: t for n, t in teams.items() if n in p["teams"] and t.get("id")}
        plans = []
        for k in managed:
            kind, body = self.plan_key(p, teams_by_id, k)
            if kind == "anomaly":
                counts["anomalies"] += 1
                METRICS.inc("reconciler_anomalies_total")
                poclib.log("key_anomaly", key_id=k.get("id"), team_id=gov.team_id(k), team=gov.identity(k).get("team"))
            elif body:
                plans.append((k, body))
        n_disable = sum(1 for _, b in plans if b == {"is_active": False})
        if n_disable > limit:
            METRICS.inc("reconciler_breaker_trips_total")
            return self._abort("disable breaker", counts, planned_disables=n_disable, limit=limit)
        self.status.update(keys_pending=len(plans))

        def apply(item):
            k, body = item
            try:
                self.g.update_key(k["id"], body)
                return "disabled" if body == {"is_active": False} else "updated"
            except (gov.GovError, OSError) as e:
                poclib.log("key_update_failed", key_id=k.get("id"), error=str(e)[:200])
                return "failed"

        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            for res in ex.map(apply, plans):
                key = {"disabled": "keys_disabled", "updated": "keys_updated", "failed": "keys_failed"}[res]
                counts[key] += 1
                if res != "failed":
                    METRICS.inc("reconciler_updates_total", kind="key", reason=res)
        dur = time.time() - t0
        changed = sum(v for k, v in counts.items() if k not in ("keys_failed", "anomalies"))
        self.status.update(sweeps=self.status["sweeps"] + 1, sweep_completed=time.time(), last_sweep_seconds=round(dur, 3),
                           last_counts=counts, keys_total=len(keys), keys_managed=len(managed), keys_pending=0,
                           swept_policy_version=version,
                           converged=(changed == 0 and counts["keys_failed"] == 0 and
                                      version == self.status["policy_version"]))
        METRICS.inc("reconciler_sweeps_total")
        METRICS.set("reconciler_last_sweep_seconds", dur)
        METRICS.set("reconciler_last_success_timestamp_seconds", time.time())
        METRICS.set("reconciler_keys_managed", len(managed))
        poclib.log("sweep_done", policy_version=version, seconds=round(dur, 2), keys=len(keys), **counts)
        return counts

    def run_forever(self, interval: float):
        while True:
            try:
                self.sweep()
            except (gov.GovError, OSError, KeyError, ValueError) as e:
                METRICS.inc("reconciler_sweep_errors_total")
                self.status.update(last_error=str(e)[:200], last_error_at=time.time(), converged=False)
                poclib.log("sweep_failed", error=type(e).__name__, detail=str(e)[:200])
            time.sleep(interval)


RECONCILER: Reconciler | None = None


class Handler(poclib.JsonHandler):
    def route(self, method, path, query, body):
        if path == "/healthz":
            return 200, {"status": "ok"}, "application/json"
        if path == "/metrics":
            return 200, METRICS.render(), "text/plain; version=0.0.4"
        if path == "/status":
            return 200, RECONCILER.status, "application/json"
        return 404, {"error": "not found"}, "application/json"


def main():
    global RECONCILER
    g = gov.Gov(poclib.env("POC_PROXY_URL", "http://poc-admin-proxy:8080"),
                poclib.env("POC_PROXY_TOKEN", required=True))
    RECONCILER = Reconciler(g, poclib.env("POC_POLICY_PATH", "/policy/policy.json"),
                            workers=int(poclib.env("POC_RECONCILE_WORKERS", "4")),
                            carry_ids=poclib.env("POC_CARRY_IDS", "true") == "true",
                            max_team_deletes=int(poclib.env("POC_MAX_TEAM_DELETES", "1")),
                            disable_pct=float(poclib.env("POC_DISABLE_BREAKER_PCT", "1")),
                            disable_min=int(poclib.env("POC_DISABLE_BREAKER_MIN", "5")))
    poclib.serve(Handler, int(poclib.env("PORT", "8080")))
    poclib.log("reconciler_started", pid=os.getpid())
    RECONCILER.run_forever(float(poclib.env("POC_RECONCILE_INTERVAL", "30")))


if __name__ == "__main__":
    main()
