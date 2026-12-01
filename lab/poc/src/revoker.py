"""Revoker: disables keys of disabled, deleted and moved Keycloak users (stdlib only).

Each cycle pages all realm users once (+ the team groups' members) and diffs against key owners.
 - deleted user (owner unknown)            -> disable, only after GET /users/{id} returns 404
 - user enabled=false                       -> disable; if the realm uses PERMANENT lockout (where Keycloak itself
                                               sets enabled=false) and brute-force status says locked -> skip
 - user no longer in the key's team group  -> disable (mover), only after the user's own group list confirms it
Fail safe: any Keycloak/policy error aborts the cycle with no action; a policy group missing in Keycloak is an
error (otherwise every member would look moved); a per-user re-check that disagrees with the paged listing (page
shift) drops the action. Circuit breaker: no action if more than
max(POC_CB_UNKNOWN_MIN, 5%) of key owners are unknown, or if the cycle would disable more than
max(POC_CB_REVOKE_MIN, 1%) of active managed keys. The absolute floors exist so a lab with a handful of keys can
still revoke one; at the Project's scale the percentages dominate. Heartbeat metric:
revoker_last_success_timestamp_seconds (ok cycles only); revoker_consecutive_breaker_trips counts trips in a row.
"""
from __future__ import annotations

import math
import socket
import threading
import time

import gov
import kc as kclib
import poclib
import policy as pol

METRICS = poclib.Metrics()
for n, k, h in [("revoker_cycles_total", "counter", "Cycles by outcome (ok, keycloak_error, policy_error, "
                                                   "gateway_error, breaker_unknown, breaker_revoke)"),
                ("revoker_keys_disabled_total", "counter", "Keys disabled, by reason"),
                ("revoker_lockouts_skipped_total", "counter", "Keys left active because the owner is only brute-force locked"),
                ("revoker_breaker_trips_total", "counter", "Circuit-breaker trips, by kind"),
                ("revoker_last_success_timestamp_seconds", "gauge", "Heartbeat: end of the last cycle that completed"),
                ("revoker_last_cycle_seconds", "gauge", "Duration of the last completed cycle"),
                ("revoker_users", "gauge", "Realm users seen in the last cycle"),
                ("revoker_keys_active_managed", "gauge", "Active managed keys seen in the last cycle"),
                ("revoker_consecutive_breaker_trips", "gauge", "Breaker trips in a row (0 after an ok cycle)"),
                ("revoker_unconfirmed_total", "counter", "Planned actions dropped because a per-user re-check disagreed")]:
    METRICS.declare(n, k, h)


class Revoker:
    def __init__(self, g: gov.Gov, kc: kclib.Keycloak, policy_path: str, revoke_pct=1.0, revoke_min=5,
                 unknown_pct=5.0, unknown_min=3):
        self.g, self.kc, self.policy_path = g, kc, policy_path
        self.revoke_pct, self.revoke_min, self.unknown_pct, self.unknown_min = revoke_pct, revoke_min, unknown_pct, unknown_min
        self.status = {"started_at": time.time(), "hostname": socket.gethostname(), "cycles": 0, "last": None}

    def _finish(self, outcome: str, t0: float, **info) -> dict:
        res = {"outcome": outcome, "started": t0, "seconds": round(time.time() - t0, 3), **info}
        METRICS.inc("revoker_cycles_total", outcome=outcome)
        self.status["cycles"] += 1
        self.status["last"] = res
        if outcome == "ok":   # heartbeat = a cycle that could act; a tripped breaker is not health
            METRICS.set("revoker_last_success_timestamp_seconds", time.time())
            METRICS.set("revoker_last_cycle_seconds", time.time() - t0)
            METRICS.set("revoker_consecutive_breaker_trips", 0)
            self.status["last_success"] = res
        elif outcome.startswith("breaker_"):
            METRICS.set("revoker_consecutive_breaker_trips", METRICS.get("revoker_consecutive_breaker_trips") + 1)
        poclib.log("revoker_cycle", **{k: v for k, v in res.items() if k != "actions"},
                   actions=len(res.get("actions", [])))
        return res

    def plan(self, p: dict) -> tuple[list[tuple[dict, str]], dict]:
        """Read-only part of a cycle. Raises KcError/GovError; returns (planned disables, info)."""
        users = self.kc.all_users()
        permanent = self.kc.permanent_lockout()
        gids = self.kc.groups()
        member_teams: dict[str, set] = {}
        for team, t in p["teams"].items():
            gid = gids.get(t.get("group", team))
            if gid is None:   # a missing group would make every member look "moved"
                raise kclib.KcError(f"policy group {t.get('group', team)} not found in Keycloak")
            for m in self.kc.group_members(gid):
                member_teams.setdefault(m["id"], set()).add(team)
        keys = [k for k in self.g.list_keys() if gov.is_managed(k) and gov.is_active(k)]
        owners = {gov.identity(k)["owner_sub"] for k in keys}
        unknown = {o for o in owners if o not in users}
        info = {"users": len(users), "active_managed_keys": len(keys), "owners": len(owners), "unknown_owners": len(unknown),
                "lockouts_skipped": 0, "unconfirmed": 0, "permanent_lockout": permanent}
        planned, bf_cache = [], {}
        for k in keys:
            ident = gov.identity(k)
            sub = ident["owner_sub"]
            u = users.get(sub)
            if u is None:
                planned.append((k, "deleted"))
                continue
            if u.get("enabled") is False:
                if permanent and sub not in bf_cache:
                    bf_cache[sub] = self.kc.brute_force(sub)
                if permanent and bf_cache[sub].get("disabled") is True:
                    info["lockouts_skipped"] += 1
                    continue
                planned.append((k, "disabled"))
                continue
            if ident["team"] not in member_teams.get(sub, set()):
                planned.append((k, "moved"))
        return planned, info

    def confirm(self, p: dict, planned: list[tuple[dict, str]], info: dict) -> list[tuple[dict, str]]:
        """Per-user re-check of what the paged listing implied (a page shift can hide a user): "deleted" needs
        GET /users/{id} == 404, "moved" needs the user's own group list to lack the key's team group.
        Any other answer drops the action; any Keycloak error raises (no action this cycle)."""
        out, exists, groups = [], {}, {}
        for k, reason in planned:
            ident = gov.identity(k)
            sub = ident["owner_sub"]
            if reason == "deleted":
                if sub not in exists:
                    exists[sub] = self.kc.user_exists(sub)
                ok = exists[sub] is False
            elif reason == "moved":
                if sub not in groups:
                    groups[sub] = set(self.kc.user_groups(sub))
                team = p["teams"].get(ident["team"], {})
                ok = team.get("group", ident["team"]) not in groups[sub]
            else:
                ok = True
            if ok:
                out.append((k, reason))
            else:
                info["unconfirmed"] += 1
                METRICS.inc("revoker_unconfirmed_total", reason=reason)
                poclib.log("revoker_unconfirmed", key_id=k.get("id"), reason=reason)
        return out

    def cycle(self) -> dict:
        t0 = time.time()
        try:
            p = pol.load(self.policy_path)
        except (OSError, ValueError, pol.PolicyError) as e:
            return self._finish("policy_error", t0, error=type(e).__name__)
        try:
            planned, info = self.plan(p)
        except kclib.KcError as e:
            return self._finish("keycloak_error", t0, error=str(e)[:200])
        except (gov.GovError, OSError) as e:
            return self._finish("gateway_error", t0, error=str(e)[:200])
        except (KeyError, TypeError, ValueError) as e:
            return self._finish("keycloak_error", t0, error=f"unexpected shape: {type(e).__name__}")
        METRICS.set("revoker_users", info["users"])
        METRICS.set("revoker_keys_active_managed", info["active_managed_keys"])
        if info["lockouts_skipped"]:
            METRICS.inc("revoker_lockouts_skipped_total", info["lockouts_skipped"])
        unknown_limit = max(self.unknown_min, math.floor(info["owners"] * self.unknown_pct / 100))
        if info["unknown_owners"] > unknown_limit:
            METRICS.inc("revoker_breaker_trips_total", kind="unknown_owners")
            return self._finish("breaker_unknown", t0, limit=unknown_limit, planned=len(planned), **info)
        try:
            planned = self.confirm(p, planned, info)
        except kclib.KcError as e:
            return self._finish("keycloak_error", t0, error=str(e)[:200])
        revoke_limit = max(self.revoke_min, math.floor(info["active_managed_keys"] * self.revoke_pct / 100))
        if len(planned) > revoke_limit:
            METRICS.inc("revoker_breaker_trips_total", kind="revoke_volume")
            return self._finish("breaker_revoke", t0, limit=revoke_limit, planned=len(planned), **info)
        actions = []
        for k, reason in planned:
            try:
                self.g.update_key(k["id"], {"is_active": False})
                METRICS.inc("revoker_keys_disabled_total", reason=reason)
                actions.append({"key_id": k["id"], "owner_sub": gov.identity(k)["owner_sub"], "reason": reason,
                                "at": time.time()})
            except (gov.GovError, OSError) as e:
                actions.append({"key_id": k["id"], "reason": reason, "error": str(e)[:200]})
        return self._finish("ok", t0, planned=len(planned), actions=actions, **info)

    def run_forever(self, interval: float):
        while True:
            self.cycle()
            time.sleep(interval)


REVOKER: Revoker | None = None


class Handler(poclib.JsonHandler):
    def route(self, method, path, query, body):
        if path == "/healthz":
            return 200, {"status": "ok"}, "application/json"
        if path == "/metrics":
            return 200, METRICS.render(), "text/plain; version=0.0.4"
        if path == "/status":
            return 200, REVOKER.status, "application/json"
        return 404, {"error": "not found"}, "application/json"


def main():
    global REVOKER
    g = gov.Gov(poclib.env("POC_PROXY_URL", "http://poc-admin-proxy:8080"), poclib.env("POC_PROXY_TOKEN", required=True))
    k = kclib.Keycloak(poclib.env("POC_KEYCLOAK_URL", "http://poc-keycloak:8080"), poclib.env("POC_REALM", "poc"),
                       poclib.env("POC_REVOKER_CLIENT_ID", "poc-revoker"),
                       poclib.env("POC_REVOKER_CLIENT_SECRET", required=True))
    REVOKER = Revoker(g, k, poclib.env("POC_POLICY_PATH", "/policy/policy.json"),
                      revoke_pct=float(poclib.env("POC_CB_REVOKE_PCT", "1")), revoke_min=int(poclib.env("POC_CB_REVOKE_MIN", "5")),
                      unknown_pct=float(poclib.env("POC_CB_UNKNOWN_PCT", "5")), unknown_min=int(poclib.env("POC_CB_UNKNOWN_MIN", "3")))
    poclib.serve(Handler, int(poclib.env("PORT", "8080")))
    poclib.log("revoker_started")
    threading.Thread(target=REVOKER.run_forever, args=(float(poclib.env("POC_REVOKE_INTERVAL", "60")),), daemon=True).start()
    threading.Event().wait()


if __name__ == "__main__":
    main()
