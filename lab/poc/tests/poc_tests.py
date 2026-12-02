"""Phase C in-cluster test runner (T1-T17). stdlib only; runs in Job poc-tests (lab/poc/tests/jobs.yaml).

Output: one JSON document per test between `POC-RESULT-BEGIN` / `POC-RESULT-END` lines, a summary between
`POC-SUMMARY-BEGIN` / `POC-SUMMARY-END`, and the same rows in Postgres poc_tests.results. Statuses:
PASS, FAIL, BLOCKED (a step needs an operator action that was not observed in time), INFO (measurement only),
ERROR (the test itself crashed). Each check records what was ACTUALLY observed, so an unverified assumption
about Bifrost/Keycloak/Grafana behaviour shows up as data, not as a crash.

Operator actions (pod restarts, policy merges, network block) are announced as `POC-ACTION {json}` lines; the
runner then polls for the effect, up to POC_ACTION_TIMEOUT seconds. POC_SKIP_ACTIONS=1 marks them BLOCKED at once.
Select tests with POC_TESTS (comma list, default all, in a safe order). Values of keys and passwords are never
printed (poclib.log scrubs sk-bf- strings; the runner never logs tokens).
"""
from __future__ import annotations

import datetime as dt
import http.cookiejar
import json
import math
import os
import re
import socket
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

import gov
import poclib
import policy as pol

E = os.environ.get
NS_HOST = "raglab-poc.svc"
KC_URL = E("POC_KEYCLOAK_URL", f"http://poc-keycloak.{NS_HOST}:8080")
ISSUER = KC_URL + "/realms/poc"
PROXY = E("POC_PROXY_URL", "http://poc-admin-proxy:8080")
BROKER = E("POC_BROKER_URL", "http://poc-broker:8080")
RECONCILER = E("POC_RECONCILER_URL", "http://poc-reconciler:8080")
REVOKER = E("POC_REVOKER_URL", "http://poc-revoker:8080")
DBSETUP = E("POC_DBSETUP_URL", "http://poc-dbsetup:8080")
GRAFANA = E("POC_GRAFANA_URL", f"http://poc-grafana.{NS_HOST}:3000")
GRAFANA_SETUP = E("POC_GRAFANA_SETUP_URL", "http://poc-grafana:8081")
PROM = E("POC_PROMETHEUS_URL", "http://poc-prometheus:9090")
PODS_DNS = E("POC_BIFROST_PODS_DNS", "poc-bifrost-pods.raglab-poc.svc.cluster.local")
TRAEFIK = E("POC_TRAEFIK_URL", "http://traefik.kube-system.svc.cluster.local")
INFER_HOST = E("POC_INFERENCE_HOST", "raglab-poc.lab")
PG_HOST = E("POC_PG_HOST", "poc-postgres")
POLICY_PATH = E("POC_POLICY_PATH", "/policy/policy.json")
USERS = json.load(open(E("POC_USERS_FILE", "/app/users.json")))["users"]
UID = {u["username"]: u["id"] for u in USERS}
ACTION_TIMEOUT = float(E("POC_ACTION_TIMEOUT", "900"))
PR_ACTION_TIMEOUT = float(E("POC_PR_ACTION_TIMEOUT", "1800"))   # actions that need a PR + CI + merge + sync (~5-8 min)
INCONCLUSIVE = "inconclusive"
T14_EVIDENCE = (
    "Live run 1 (2026-12-02), manual 2-replica probe before the deployment was reduced to one replica: a key "
    "created through one Bifrost replica returned 401 on the other replica for 120 s+; a key disabled through one "
    "replica kept working on the replica that did not process the disable in 2 of 4 trials (45 s+). OSS Bifrost "
    "replicas do not share governance state, so the PoC runs one replica; see docs/raglab-phase-c-findings.md.")
SKIP_ACTIONS = E("POC_SKIP_ACTIONS") == "1"
RUN_ID = E("POC_RUN_ID") or time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:4]
MOCK = "mock-upstream/mock/small"
ORDER = ["T17", "T1", "T4", "T5", "T16", "T12", "T11", "T2", "T14", "T3", "T7", "T6", "T10", "T13", "T8", "T9", "T15"]


# ---------------------------------------------------------------- result bookkeeping

class Result:
    def __init__(self, test: str, claim: str):
        self.test, self.claim = test, claim
        self.checks: list[dict] = []
        self.measurements: dict = {}
        self.notes: list[str] = []
        self.started = time.time()

    evidence = None
    override = None

    def check(self, name: str, ok, observed=None):
        """ok: True / False / None (blocked or not observable) / INCONCLUSIVE (the observation cannot decide)."""
        self.checks.append({"check": name, "ok": ok, "observed": observed})
        poclib.log("check", test=self.test, check=name, ok=ok, observed=observed)
        return ok

    def measure(self, **kw):
        self.measurements.update(kw)

    def note(self, text: str):
        self.notes.append(text)

    def see_evidence(self, text: str):
        """The claim is decided by recorded evidence, not by this run (e.g. T14 with one replica)."""
        self.override, self.evidence = "SEE-EVIDENCE", text

    def status(self) -> str:
        oks = [c["ok"] for c in self.checks]
        if any(o is False for o in oks):
            return "FAIL"
        if any(o is None for o in oks):
            return "BLOCKED"
        if self.override:
            return self.override
        if any(o == INCONCLUSIVE for o in oks):
            return "INCONCLUSIVE"
        return "PASS" if oks else "INFO"

    def doc(self) -> dict:
        d = {"run_id": RUN_ID, "test": self.test, "claim": self.claim, "status": self.status(),
             "seconds": round(time.time() - self.started, 1), "checks": self.checks,
             "measurements": self.measurements, "notes": self.notes}
        if self.evidence:
            d["evidence"] = self.evidence
        return d


class Blocked(Exception):
    pass


def action(name: str, instruction: str, done, timeout: float | None = None, poll: float = 5.0) -> bool:
    """Announce an operator action and wait until done() is true."""
    print("POC-ACTION " + json.dumps({"run_id": RUN_ID, "action": name, "instruction": instruction,
                                      "timeout_s": timeout or ACTION_TIMEOUT}), flush=True)
    if SKIP_ACTIONS:
        return False
    end = time.time() + (timeout or ACTION_TIMEOUT)
    while time.time() < end:
        try:
            if done():
                print("POC-ACTION-DONE " + json.dumps({"action": name}), flush=True)
                return True
        except Exception as e:  # observation errors while the system changes are expected
            poclib.log("action_poll_error", action=name, error=type(e).__name__)
        time.sleep(poll)
    return False


def wait_for(fn, timeout: float, poll: float = 2.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:
            pass
        time.sleep(poll)
    return None


def budget_not_reset(before, after, window_cost: float, eps: float = 1e-9):
    """'Not reset' (live run 1): the same budget ids, usage never went down, and it grew by at most the cost of the
    requests actually sent since the window started (a request can land between the two reads)."""
    b = {x[0]: float(x[1] or 0) for x in before or []}
    a = {x[0]: float(x[1] or 0) for x in after or []}
    detail = {"before": b, "after": a, "window_cost": window_cost}
    if set(b) != set(a):
        return False, {**detail, "why": "budget ids changed (budget recreated?)"}
    for i in b:
        if a[i] < b[i] - eps:
            return False, {**detail, "why": f"usage of {i} went down (reset)"}
        if a[i] - b[i] > window_cost + eps:
            return False, {**detail, "why": f"usage of {i} grew more than the cost sent in the window"}
    return True, detail


def rate_limit_verdict(before, after):
    """Rows [id, request_usage, token_usage, last_reset]. Valid only inside one reset window; otherwise
    INCONCLUSIVE (a rolled window resets the counters by design)."""
    if not before or not after or isinstance(before, str) or isinstance(after, str):
        return INCONCLUSIVE
    if before[0][0] != after[0][0] or before[0][3] != after[0][3]:
        return INCONCLUSIVE
    return all(float(after[0][i] or 0) >= float(before[0][i] or 0) for i in (1, 2))


def all_replaced(before, now) -> bool:
    return bool(before) and len(now) == len(before) and not (set(now) & set(before))


def one_replaced(before, now) -> bool:
    return bool(before) and len(now) == len(before) and len(set(now) & set(before)) == len(before) - 1


def create_with_retry(g, body, attempts: int = 4, backoff: float = 2.0):
    """Create a key; retry 502/503/network errors with backoff; return its id, or None after `attempts`."""
    for i in range(attempts):
        try:
            v = g.create_key(body)
            v.pop("value", None)
            return v["id"]
        except gov.GovError as e:
            if e.status not in (502, 503):
                raise
        except OSError:
            pass
        time.sleep(backoff * (2 ** i))
    return None


# ---------------------------------------------------------------- clients

def jget(url, headers=None, timeout=15):
    r = poclib.http("GET", url, headers=headers, timeout=timeout)
    return r.status, (r.json() if r.body and "json" in r.headers.get("content-type", "json") else r.text)


def has_value(text) -> bool:
    return bool(poclib.VK_RE.search(text if isinstance(text, str) else json.dumps(text)))


class KcAdmin:
    """Keycloak admin through the master realm's bootstrap admin (test harness only)."""

    def __init__(self):
        self.user, self.pw = E("KC_BOOTSTRAP_ADMIN_USERNAME"), E("KC_BOOTSTRAP_ADMIN_PASSWORD")
        self._tok, self._exp = None, 0

    def token(self):
        if not self._tok or time.time() > self._exp - 15:
            r = poclib.http("POST", f"{KC_URL}/realms/master/protocol/openid-connect/token",
                            headers={"Content-Type": "application/x-www-form-urlencoded"},
                            body=poclib.form({"grant_type": "password", "client_id": "admin-cli",
                                              "username": self.user, "password": self.pw}), timeout=15)
            if r.status != 200:
                raise RuntimeError(f"keycloak admin token: {r.status}")
            d = r.json()
            self._tok, self._exp = d["access_token"], time.time() + d.get("expires_in", 60)
        return self._tok

    def call(self, method, path, body=None, ok=(200, 201, 204)):
        r = poclib.http(method, f"{KC_URL}/admin/realms/poc{path}", headers={"Authorization": f"Bearer {self.token()}"},
                        body=body, timeout=60)
        if r.status not in ok:
            raise RuntimeError(f"keycloak {method} {path}: {r.status}")
        return r.json() if r.body else None

    def set_enabled(self, user, enabled: bool):
        self.call("PUT", f"/users/{UID[user]}", {"enabled": enabled})

    def group_id(self, name):
        return {g["name"]: g["id"] for g in self.call("GET", "/groups?briefRepresentation=true")}[name]

    def join(self, user_id, group):
        self.call("PUT", f"/users/{user_id}/groups/{self.group_id(group)}")

    def leave(self, user_id, group):
        self.call("DELETE", f"/users/{user_id}/groups/{self.group_id(group)}")

    def reset_users(self):
        users = [{"id": u["id"], "username": u["username"], "enabled": True, "emailVerified": True,
                  "email": f"{u['username']}@poc.invalid", "firstName": u["username"].capitalize(), "lastName": "Poc",
                  "credentials": [{"type": "password", "value": E("POC_USER_PASSWORD"), "temporary": False}],
                  "groups": [f"/{g}" for g in u["groups"]]} for u in USERS]
        self.call("POST", "/partialImport", {"ifResourceExists": "OVERWRITE", "users": users})
        self.call("DELETE", "/attack-detection/brute-force/users")


def user_token(user, client="poc-cli", password=None):
    r = poclib.http("POST", f"{ISSUER}/protocol/openid-connect/token",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    body=poclib.form({"grant_type": "password", "client_id": client, "username": user,
                                      "password": password if password is not None else E("POC_USER_PASSWORD"),
                                      "scope": "openid"}), timeout=15)
    if r.status != 200:
        raise RuntimeError(f"token for {user}: {r.status}")
    return r.json()["access_token"]


def broker(method, path, token, body=None):
    r = poclib.http(method, BROKER + path, headers={"Authorization": f"Bearer {token}"}, body=body, timeout=30)
    try:
        return r.status, r.json()
    except ValueError:
        return r.status, r.text


def tester_gov():
    return gov.Gov(PROXY, E("POC_PROXY_TOKEN_TESTER"))


def pods() -> list[str]:
    try:
        return sorted({ai[4][0] for ai in socket.getaddrinfo(PODS_DNS, 8080, proto=socket.IPPROTO_TCP)})
    except OSError:
        return []


def chat(key, model=MOCK, pod=None, content="ping", max_tokens=8, messages=None, timeout=120, tools=None):
    """(status, body, seconds). pod=None goes the user path (Traefik, Host raglab-poc.lab, /v1 only)."""
    url = f"http://{pod}:8080/v1/chat/completions" if pod else f"{TRAEFIK}/v1/chat/completions"
    hdr = {"x-bf-vk": key}
    if not pod:
        hdr["Host"] = INFER_HOST
    body = {"model": model, "max_tokens": max_tokens, "messages": messages or [{"role": "user", "content": content}]}
    if tools:
        body["tools"] = tools
    t0 = time.time()
    try:
        r = poclib.http("POST", url, headers=hdr, body=body, timeout=timeout)
    except OSError as e:
        return 0, type(e).__name__, time.time() - t0
    try:
        b = r.json()
    except ValueError:
        b = r.text[:300]
    return r.status, b, time.time() - t0


def err_text(body) -> str:
    if isinstance(body, dict):
        e = body.get("error")
        return (e.get("message") if isinstance(e, dict) else str(e or body))[:300]
    return str(body)[:300]


def pg(db="bifrost_logs", user="postgres", password=None):
    return poclib.PgConn(PG_HOST, 5432, user, password or E("POSTGRES_PASSWORD"), db, timeout=600)


def status_of(url):
    return jget(url + "/status")[1]


def wait_converged(version: str | None = None, timeout=600):
    def ok():
        s = status_of(RECONCILER)
        return s if s.get("converged") and (version is None or s.get("swept_policy_version") == version) else None
    return wait_for(ok, timeout, 3)


def wait_revoker_cycles(n=2, timeout=300):
    start = status_of(REVOKER).get("cycles", 0)
    return wait_for(lambda: status_of(REVOKER).get("cycles", 0) >= start + n and status_of(REVOKER), timeout, 3)


def prom(q):
    s, d = jget(f"{PROM}/api/v1/query?" + urllib.parse.urlencode({"query": q}))
    if s != 200 or not isinstance(d, dict):
        return None
    return d["data"]["result"]


def prom_scalar(q):
    r = prom(q)
    if not r:
        return None
    return float(r[0]["value"][1])


# ---------------------------------------------------------------- shared state for one run

class State:
    def __init__(self):
        self.kc = KcAdmin()
        self.g = tester_gov()
        self.keys: dict[str, dict] = {}   # (user/label) -> broker create response (holds the value in memory only)
        self.policy = pol.load(POLICY_PATH)

    def key(self, user, label="main", tier=None, team=None):
        k = f"{user}/{label}"
        if k not in self.keys:
            tok = user_token(user)
            body = {"label": label}
            if tier:
                body["tier"] = tier
            if team:
                body["team"] = team
            s, b = broker("POST", "/keys", tok, body)
            if s == 409:   # leftovers from an earlier run/test (cap or label): delete this user's keys, retry once
                for old in self.g.keys_by_owner(UID[user]):
                    self.g.delete_key(old["id"])
                self.keys = {kk: v for kk, v in self.keys.items() if not kk.startswith(user + "/")}
                s, b = broker("POST", "/keys", tok, body)
            if s != 201:
                raise RuntimeError(f"broker create for {user}: {s} {err_text(b)}")
            self.keys[k] = b
        return self.keys[k]

    def reset(self):
        """Canonical realm users (pinned ids, groups, enabled, no lockouts) and no keys owned by them."""
        self.kc.reset_users()
        owners = set(UID.values())
        for k in self.g.list_keys():
            i = gov.identity(k)
            if i.get("owner_sub") in owners or gov.metadata(k).get("poc_synthetic") == "true":
                self.g.delete_key(k["id"])
        self.keys.clear()


# ---------------------------------------------------------------- tests

def t17(st: State, r: Result):
    out = {}
    for db in ("bifrost_config", "bifrost_logs"):
        c = pg(db)
        try:
            _, tables = c.query("SELECT c.relname, c.relkind, pg_total_relation_size(c.oid) FROM pg_class c JOIN "
                                "pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind IN "
                                "('r','m','v','p') ORDER BY 1")
            _, cols = c.query("SELECT table_name, column_name, data_type, is_nullable, column_default FROM "
                              "information_schema.columns WHERE table_schema='public' ORDER BY table_name, ordinal_position")
            _, idx = c.query("SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY 1, 2")
            _, mvs = c.query("SELECT matviewname, definition FROM pg_matviews WHERE schemaname='public' ORDER BY 1")
        finally:
            c.close()
        out[db] = {"tables": [{"name": t[0], "kind": t[1], "bytes": t[2]} for t in tables],
                   "columns": {}, "indexes": [{"table": i[0], "name": i[1], "def": i[2]} for i in idx],
                   "matviews": [{"name": m[0], "definition": m[1][:4000]} for m in mvs]}
        for t, col, typ, nul, default in cols:
            out[db]["columns"].setdefault(t, []).append({"column": col, "type": typ, "nullable": nul, "default": default})
        r.check(f"{db} has tables", len(tables) > 0, len(tables))
    r.check("logs table present", any(t["name"] == "logs" for t in out["bifrost_logs"]["tables"]))
    r.check("governance_virtual_keys present", any(t["name"] == "governance_virtual_keys" for t in out["bifrost_config"]["tables"]))
    r.measure(schema=out)


def t1(st: State, r: Result):
    version = pol.version_of(st.policy)
    s = wait_converged(version, 600)
    r.check("reconciler converged on the mounted policy version", bool(s), {"version": version, "status": s})
    teams = {t["name"]: t for t in st.g.list_teams()}
    for name in st.policy["teams"]:
        want = pol.effective_team(st.policy, name)
        t = teams.get(name)
        if not r.check(f"team {name} exists", t is not None):
            continue
        b = gov.budgets(t)
        r.check(f"team {name} budget", len(b) >= 1 and float(b[0].get("max_limit", -1)) == float(want["budget"]["max_usd"])
                and b[0].get("reset_duration") == want["budget"]["reset"], b)
        rl = gov.rate_limit(t)
        r.check(f"team {name} rate limit", all(float(rl.get(k, -1)) == float(v) if isinstance(v, (int, float)) else rl.get(k) == v
                                              for k, v in pol.bifrost_rate_limit(want["rate_limit"]).items()), rl)
    k = st.key("alice")
    vk = st.g.get_key(k["id"])
    want = pol.effective_key(st.policy, "team-a", "standard")
    r.check("key allowed models = policy", gov.provider_models(vk) == want["models"], gov.provider_models(vk))
    r.check("key budget = policy", [float(b.get("max_limit", -1)) for b in gov.budgets(vk)] == [float(want["budget"]["max_usd"])],
            gov.budgets(vk))
    r.check("key carries policy_version", gov.metadata(vk).get("policy_version") == want["hash"], gov.metadata(vk))


def usage_snapshot(st: State, key_id: str, team_name: str) -> dict:
    vk = st.g.get_key(key_id)
    team = next((t for t in st.g.list_teams() if t.get("name") == team_name), {})
    snap = {"api_key_budgets": [(b.get("id"), b.get("current_usage")) for b in gov.budgets(vk)],
            "api_key_rate_limit": {k: v for k, v in gov.rate_limit(vk).items() if "usage" in k or "last_reset" in k},
            "api_team_budgets": [(b.get("id"), b.get("current_usage")) for b in gov.budgets(team)]}
    c = pg("bifrost_config")
    try:
        _, cols = c.query("SELECT column_name FROM information_schema.columns WHERE table_name='governance_budgets'")
        have = {x[0] for x in cols}
        # VK budgets may live on VK-scoped model configs (research 1.4): record every budget row that names the key
        # or the team, plus budgets reachable through model configs scoped to the key
        q = ["SELECT id, current_usage, max_limit FROM governance_budgets WHERE false"]
        if "virtual_key_id" in have:
            q.append("OR virtual_key_id = $1")
        if "model_config_id" in have:
            q.append("OR model_config_id IN (SELECT id::text FROM governance_model_configs WHERE scope = 'virtual_key' "
                     "AND scope_id = $1)")
        try:
            snap["db_key_budgets"] = c.query(" ".join(q) + " ORDER BY id", [key_id])[1]
        except poclib.PgError as e:
            snap["db_key_budgets"] = f"error {e.code}"
        snap["db_team_budgets"] = c.query("SELECT id, current_usage, max_limit FROM governance_budgets WHERE team_id = $1 "
                                          "ORDER BY id", [team.get("id", "")])[1] if "team_id" in have else []
        snap["db_key_rate_limit"] = c.query(
            "SELECT r.id, r.request_current_usage, r.token_current_usage, r.request_last_reset FROM governance_rate_limits r "
            "JOIN governance_virtual_keys v ON v.rate_limit_id = r.id WHERE v.id = $1", [key_id])[1]
    except poclib.PgError as e:
        snap["db_error"] = str(e)
    finally:
        c.close()
    return snap


def window_cost(key_id: str, team_id: str, since: float) -> dict:
    """Cost of the requests actually logged since `since` (bounds how much a budget may legitimately grow)."""
    c = pg("bifrost_logs")
    try:
        k = c.scalar("SELECT coalesce(sum(cost),0) FROM logs WHERE virtual_key_id = $1 AND \"timestamp\" >= to_timestamp($2)",
                     [key_id, since - 1])
        t = c.scalar("SELECT coalesce(sum(cost),0) FROM logs WHERE team_id = $1 AND \"timestamp\" >= to_timestamp($2)",
                     [team_id, since - 1])
    finally:
        c.close()
    return {"key": float(k or 0), "team": float(t or 0)}


def align_rate_window(st: State, key: dict, team: str, window: float = 60.0):
    """Best effort: start the drift check at the beginning of a rate-limit window so it fits in one window."""
    rl = usage_snapshot(st, key["id"], team).get("db_key_rate_limit")
    try:
        ts = dt.datetime.fromisoformat(str(rl[0][3]).replace(" ", "T").replace("+00", "+00:00").replace("+00:00:00", "+00:00"))
        age = time.time() - ts.timestamp()
    except (TypeError, ValueError, IndexError):
        return None
    if age > 5:
        time.sleep(max(0.0, window - (age % window)) + 1)
        chat(key["value"])   # first request of the new window resets the counters now
    return round(age, 1)


def compare_usage(r: Result, label: str, before: dict, after: dict, cost: dict):
    for src, kk, tk in (("API", "api_key_budgets", "api_team_budgets"), ("DB", "db_key_budgets", "db_team_budgets")):
        if isinstance(before.get(kk), str) or isinstance(after.get(kk), str):
            r.check(f"budget usage not reset across {label} ({src})", INCONCLUSIVE, {"before": before.get(kk), "after": after.get(kk)})
            continue
        ok_k, dk = budget_not_reset(before.get(kk), after.get(kk), cost["key"])
        ok_t, dt_ = budget_not_reset(before.get(tk), after.get(tk), cost["team"])
        r.check(f"budget usage not reset across {label} ({src})", ok_k and ok_t, {"key": dk, "team": dt_})
    v = rate_limit_verdict(before.get("db_key_rate_limit"), after.get("db_key_rate_limit"))
    r.check(f"rate-limit usage not reset across {label} (same window only)", v,
            {"before": before.get("db_key_rate_limit"), "after": after.get("db_key_rate_limit")})


def t2(st: State, r: Result):
    k = st.key("alice")
    team = next(t for t in st.g.list_teams() if t["name"] == "team-a")
    t_chat = time.time()
    for _ in range(5):
        chat(k["value"])
    time.sleep(5)
    r.measure(rate_window_age_before_align_s=align_rate_window(st, k, "team-a"))
    before = usage_snapshot(st, k["id"], "team-a")
    r.measure(usage_before=before)
    r.check("usage is non-zero before the test (pricing override applied)",
            any((u or 0) > 0 for _, u in before["api_key_budgets"] + before["api_team_budgets"]), before)
    b = gov.budgets(team)[0]
    t0 = time.time()
    st.g.call("PUT", f"/api/governance/teams/{team['id']}",
              body={"budgets": [{"id": b.get("id"), "max_limit": 9999.0, "reset_duration": b.get("reset_duration", "1M")}]})
    want = float(pol.effective_team(st.policy, "team-a")["budget"]["max_usd"])
    restored = wait_for(lambda: float(gov.budgets(next(t for t in st.g.list_teams() if t["name"] == "team-a"))[0]
                                      ["max_limit"]) == want, 180, 2)
    r.measure(drift_restore_seconds=round(time.time() - t0, 1))
    interval = 30 + (status_of(RECONCILER).get("last_sweep_seconds") or 0)
    r.check("hand-edited team budget restored", bool(restored), {"seconds": round(time.time() - t0, 1)})
    r.check("restored within one loop (interval + sweep)", time.time() - t0 <= interval + 10,
            {"seconds": round(time.time() - t0, 1), "loop_bound_s": round(interval + 10, 1)})
    after = usage_snapshot(st, k["id"], "team-a")
    cost = window_cost(k["id"], team["id"], t_chat)
    r.measure(usage_after_drift=after, window_cost_drift=cost)
    compare_usage(r, "the drift reconcile", before, after, cost)
    old_version = status_of(RECONCILER).get("policy_version")
    t_mid = time.time()
    mid = usage_snapshot(st, k["id"], "team-a")
    ok = action("t2-policy-change", "Merge a policy change that touches team-a keys (e.g. tiers.standard.key_rate_limit."
                "requests_per_min 121 -> 122 in lab/poc/policy/policy.yaml + render_policy.py) and let Argo sync.",
                lambda: status_of(RECONCILER).get("policy_version") not in (None, old_version)
                and status_of(RECONCILER).get("converged"), timeout=PR_ACTION_TIMEOUT)
    if not ok:
        r.check("usage not reset across a policy change", None, "policy change not observed (operator action)")
        return
    st.policy = pol.load(POLICY_PATH)
    after2 = usage_snapshot(st, k["id"], "team-a")
    cost2 = window_cost(k["id"], team["id"], t_mid)
    r.measure(usage_after_policy_change=after2, window_cost_policy_change=cost2)
    compare_usage(r, "a policy change", mid, after2, cost2)


def t3(st: State, r: Result):
    k = st.key("alice")
    before = pods()
    r.measure(replicas=len(before))
    r.check("Bifrost pod(s) found", len(before) >= 1, before)
    for p in before:
        r.check(f"key works on pod {p} before restart", chat(k["value"], pod=p)[0] == 200)
    ok = action("t3-restart-bifrost", "kubectl -n raglab-poc rollout restart deploy/poc-bifrost",
                lambda: all_replaced(before, pods()))
    if not r.check(f"all {len(before)} pod(s) replaced", ok if ok else None, {"before": before, "after": pods()}):
        return
    time.sleep(10)
    for p in pods():
        s, b, _ = chat(k["value"], pod=p)
        r.check(f"same key works on new pod {p}", s == 200, s if s == 200 else err_text(b))


def t4(st: State, r: Result):
    k = st.key("alice")
    r.check("create returned a value once", has_value(k.get("value", "")))
    s, b, _ = chat(k["value"])
    r.check("chat on an allowed model (mock/small, via Traefik /v1)", s == 200, s if s == 200 else err_text(b))
    s, b, _ = chat(k["value"], model="mock-upstream/mock/premium")
    r.check("disallowed model refused", s in (400, 401, 403, 404, 422, 429), {"status": s, "error": err_text(b)})
    s, b = broker("POST", "/keys", user_token("grace"), {"label": f"pwr-{RUN_ID[-4:]}", "tier": "power"})
    r.check("tier the user lacks refused (team-b, power)", s == 403, {"status": s, "body": b})
    s, b = broker("POST", "/keys", user_token("alice"), {"label": "Bad_Label!"})
    r.check("bad label refused", s == 400, {"status": s, "body": b})
    tok = user_token("carol")
    cap = st.policy["key_defaults"]["keys_per_user"]

    def one(i):
        return broker("POST", "/keys", tok, {"label": f"cap-{i}"})[0]
    with ThreadPoolExecutor(20) as ex:
        res = list(ex.map(one, range(20)))
    mine = [x for x in st.g.keys_by_owner(UID["carol"]) if gov.is_active(x)]
    r.check("key cap holds under 20 parallel creates", res.count(201) == cap and len(mine) == cap,
            {"created": res.count(201), "refused_409": res.count(409), "other": [x for x in res if x not in (201, 409)],
             "active_keys": len(mine), "cap": cap})
    s, b, sec = chat(k["value"], model="nvidia-hosted/chat/nemotron", max_tokens=16, timeout=300)
    r.measure(nvidia_chat={"status": s, "seconds": round(sec, 1), "error": None if s == 200 else err_text(b)})
    if s in (401, 403) and "provider" in err_text(b).lower():
        r.check("one real NVIDIA chat on an allowed model", None,
                "upstream refused the provider key: NVIDIA_API_KEY in poc-bifrost-env still the placeholder? (README step 3)")
    else:
        r.check("one real NVIDIA chat on an allowed model", s == 200, s if s == 200 else err_text(b))


def t5(st: State, r: Result):
    k = st.key("alice")
    vk = st.g.get_key(k["id"])
    r.check("owner = Keycloak subject", gov.identity(vk).get("owner_sub") == UID["alice"], gov.identity(vk))
    st.key("grace")
    s, mine = broker("GET", "/keys", user_token("alice"))
    ids = {x["id"] for x in mine} if s == 200 else set()
    r.check("user lists only own keys", s == 200 and all(x["id"] for x in mine)
            and st.keys["grace/main"]["id"] not in ids and k["id"] in ids, {"status": s, "count": len(ids)})
    good = user_token("alice")
    h, p, sig = good.split(".")
    claims = json.loads(poclib.b64url_decode(p))
    claims["sub"] = UID["grace"]
    forged = f"{h}.{poclib.b64url_encode(json.dumps(claims).encode())}.{sig}"
    r.check("forged token rejected", broker("GET", "/keys", forged)[0] == 401)
    r.check("wrong-audience token rejected (aud poc-grafana)", broker("GET", "/keys", user_token("alice", "poc-cli-grafana"))[0] == 401)
    r.check("wrong-issuer token rejected (master realm)", broker("GET", "/keys", st.kc.token())[0] == 401)
    r.check("garbage token rejected", broker("GET", "/keys", "abc.def.ghi")[0] == 401)
    exp_tok = user_token("alice")
    exp = json.loads(poclib.b64url_decode(exp_tok.split(".")[1]))["exp"]
    wait = max(0, exp - time.time() + 35)
    r.measure(expired_token_wait_s=round(wait))
    time.sleep(wait)
    r.check("expired token rejected", broker("GET", "/keys", exp_tok)[0] == 401)
    tok = user_token("mallory")
    st.kc.set_enabled("mallory", False)
    s, b = broker("POST", "/keys", tok, {"label": "after-disable"})
    r.check("disabled user cannot create (token still unexpired)", s == 403, {"status": s, "body": b})
    st.kc.set_enabled("mallory", True)


def t16(st: State, r: Result):
    a, g = st.key("alice"), st.key("grace")
    chat(a["value"])
    chat(g["value"])
    time.sleep(15)  # logs are written asynchronously
    s, ua = broker("GET", "/usage", user_token("alice"))
    s2, ug = broker("GET", "/usage", user_token("grace"))
    r.check("user reads own usage", s == 200 and any(u["key_id"] == a["id"] for u in ua.get("usage", [])), {"status": s, "body": ua})
    r.check("user A cannot see user B's usage", s2 == 200 and not any(u["key_id"] == a["id"] for u in ug.get("usage", []))
            and not any(u["key_id"] == g["id"] for u in ua.get("usage", [])))
    r.check("subject/key parameters refused", broker("GET", "/usage?sub=" + UID["grace"], user_token("alice"))[0] == 400)


def t12(st: State, r: Result):
    k = st.key("alice")
    r.check("broker create returned the value", has_value(k.get("value", "")))
    tok = user_token("alice")
    for name, (s, b) in {"broker GET /keys": broker("GET", "/keys", tok), "broker GET /usage": broker("GET", "/usage", tok)}.items():
        r.check(f"{name} has no key values", s == 200 and not has_value(b), s)
    for name, url in {"reconciler /status": RECONCILER + "/status", "revoker /status": REVOKER + "/status",
                      "reconciler /metrics": RECONCILER + "/metrics", "revoker /metrics": REVOKER + "/metrics"}.items():
        r.check(f"{name} has no key values", not has_value(poclib.http("GET", url).text))
    lst = poclib.http("GET", PROXY + "/api/governance/virtual-keys?limit=500",
                      headers={"Authorization": "Bearer " + E("POC_PROXY_TOKEN_TESTER")})
    r.check("proxy list (tester) has no key values", lst.status == 200 and not has_value(lst.text), lst.status)
    rv = poclib.http("POST", PROXY + "/api/governance/virtual-keys", headers={"Authorization": "Bearer " + E("POC_PROXY_TOKEN_REVOKER")},
                     body={"name": "revoker-should-not-create"})
    r.check("revoker token cannot create", rv.status == 403, rv.status)
    rv = poclib.http("GET", PROXY + "/api/governance/virtual-keys", headers={"Authorization": "Bearer " + E("POC_PROXY_TOKEN_BROKER")})
    r.check("broker token cannot list all keys", rv.status == 403, rv.status)
    for path in ("/api/governance/virtual-keys", "/metrics", "/api/session/login"):
        s = poclib.http("GET", TRAEFIK + path, headers={"Host": INFER_HOST}).status
        r.check(f"user path (Traefik) does not route {path}", s == 404, s)
    r.note("Direct pod access from an inference-user pod is checked by Job poc-user-probe (separate JSON).")
    r.note("Pod logs: run `kubectl -n raglab-poc logs --all-containers -l 'app in (poc-broker,poc-admin-proxy,"
           "poc-reconciler,poc-revoker,poc-bifrost)' --tail=-1 | grep -cE 'sk-bf-[A-Za-z0-9_-]{8,}'` (expect 0).")


def t11(st: State, r: Result):
    k = st.key("alice")
    marker = "poc-retention-" + uuid.uuid4().hex[:8]
    s1, _, _ = chat(k["value"], content=f"{marker} short chat question?")
    tools = [{"type": "function", "function": {"name": f"tool_{i}", "description": "agentic tool " * 20,
                                               "parameters": {"type": "object", "properties": {"x": {"type": "string"}}}}}
             for i in range(20)]
    filler = ("def handler(event):\n    return process(event)  # repository context line\n" * 1800)
    msgs = [{"role": "system", "content": "You are a coding agent. " * 200},
            {"role": "user", "content": f"{marker}-agentic\n" + filler},
            {"role": "assistant", "content": "I will inspect the files. " * 100},
            {"role": "user", "content": filler[: len(filler) // 2]}]
    s2, _, _ = chat(k["value"], messages=msgs, tools=tools, max_tokens=16, timeout=300)
    approx_tokens = sum(len(m["content"]) for m in msgs) // 4
    r.check("short and agentic-style requests succeeded", s1 == 200 and s2 == 200, [s1, s2])
    r.measure(agentic_request_chars=sum(len(m["content"]) for m in msgs), agentic_request_approx_tokens=approx_tokens)
    time.sleep(15)
    c = pg("bifrost_logs")
    try:
        _, cols = c.query("SELECT column_name FROM information_schema.columns WHERE table_name='logs'")
        have = [x[0] for x in cols]
        content = [x for x in ("input_history", "responses_input_history", "output_message", "responses_output", "raw_request",
                               "raw_response", "params", "tools", "tool_calls", "content_summary") if x in have]
        size_expr = " + ".join(f"coalesce(pg_column_size({x}),0)" for x in content) or "0"
        q = (f"SELECT id, total_tokens, prompt_tokens, pg_column_size(l.*) AS row_bytes, {size_expr} AS content_bytes, "
             f"(coalesce(input_history,'') LIKE $1) AS has_marker FROM logs l WHERE virtual_key_id = $2 "
             f"ORDER BY \"timestamp\" DESC LIMIT 5")
        _, rows = c.query(q, [f"%{marker}%", k["id"]])
    finally:
        c.close()
    stored = [x for x in rows if x[5]]
    r.check("content stored in the logs DB", len(stored) >= 1, {"rows_checked": len(rows), "with_marker": len(stored)})
    r.measure(rows=[{"total_tokens": x[1], "prompt_tokens": x[2], "row_bytes": x[3], "content_bytes": x[4]} for x in rows[:2]])
    if len(rows) >= 2:
        r.measure(bytes_agentic_request=rows[0][3], bytes_chat_request=rows[1][3],
                  note="pg_column_size is after TOAST compression; repetitive filler compresses well, real code less so")
    tc = pg("bifrost_logs", "grafana_team_a", E("POC_DB_PASSWORD_TEAM_A"))
    try:
        for sql in ("SELECT input_history FROM public.logs LIMIT 1", "SELECT * FROM public.logs LIMIT 1",
                    "SELECT * FROM poc_usage.usage_by_key LIMIT 1"):
            try:
                tc.query(sql)
                r.check(f"team role refused: {sql}", False, "query succeeded")
            except poclib.PgError as e:
                r.check(f"team role refused: {sql}", e.code in ("42501", "42P01"), e.code)
        _, vcols = tc.query("SELECT column_name FROM information_schema.columns WHERE table_schema='poc_usage'")
        r.check("team view exposes no content columns", not ({x[0] for x in vcols} & set(content)), sorted({x[0] for x in vcols}))
    finally:
        tc.close()


def t14(st: State, r: Result):
    ps = pods()
    r.measure(replicas=len(ps))
    if len(ps) < 2:
        r.note("One Bifrost replica by decision; the two-replica claim is settled by the recorded manual probe.")
        r.see_evidence(T14_EVIDENCE)
        return
    k = st.key("alice", label="t14")
    c = pg("bifrost_config")
    try:
        rl0 = c.query("SELECT r.request_current_usage FROM governance_rate_limits r JOIN governance_virtual_keys v ON "
                      "v.rate_limit_id = r.id WHERE v.id = $1", [k["id"]])[1]
    except poclib.PgError as e:
        rl0 = str(e)
    finally:
        c.close()
    per = {}
    for p in ps:
        per[p] = [chat(k["value"], pod=p)[0] for _ in range(10)]
    time.sleep(5)
    c = pg("bifrost_config")
    try:
        rl1 = c.query("SELECT r.request_current_usage FROM governance_rate_limits r JOIN governance_virtual_keys v ON "
                      "v.rate_limit_id = r.id WHERE v.id = $1", [k["id"]])[1]
    except poclib.PgError as e:
        rl1 = str(e)
    finally:
        c.close()
    vk = st.g.get_key(k["id"])
    r.measure(requests_per_pod={p: v.count(200) for p, v in per.items()}, db_rate_limit_before=rl0, db_rate_limit_after=rl1,
              api_rate_limit=gov.rate_limit(vk), api_budgets=gov.budgets(vk))
    r.note("Budget/limit counting across pods: compare db_rate_limit_after - before with the 20 requests sent "
           "(10 per pod). Equal => shared counting; ~10 => per-pod counting.")
    t0 = time.time()
    st.g.update_key(k["id"], {"is_active": False})
    fail_at = {}

    def all_fail():
        for p in ps:
            if p not in fail_at and chat(k["value"], pod=p)[0] != 200:
                fail_at[p] = round(time.time() - t0, 1)
        return len(fail_at) == len(ps)
    done = wait_for(all_fail, 330, 3)
    r.measure(disable_effective_seconds_per_pod=fail_at)
    for p in ps:
        r.check(f"disabled key refused on pod {p} within 300 s", p in fail_at and fail_at[p] <= 300, fail_at.get(p))
    if not done:
        r.note("A pod kept accepting the disabled key: DISQUALIFYING for C-OSS unless the proxy fan-out "
               "(POC_PROXY_FANOUT=put) fixes it; re-run T14 with fan-out on.")


def t7(st: State, r: Result):
    k = st.key("frank")
    ps = pods()
    t0 = time.time()
    st.kc.leave(UID["frank"], "team-a")
    st.kc.join(UID["frank"], "team-b")
    fail_at = {}

    def all_fail():
        for p in ps:
            if p not in fail_at and chat(k["value"], pod=p)[0] != 200:
                fail_at[p] = round(time.time() - t0, 1)
        return len(fail_at) == len(ps)
    wait_for(all_fail, 420, 5)
    r.measure(mover_old_key_refused_seconds=fail_at)
    r.check("old key disabled (API)", gov.is_active(st.g.get_key(k["id"])) is False)
    for p in ps:
        r.check(f"old key refused on pod {p} within 300 s", fail_at.get(p) is not None and fail_at[p] <= 300, fail_at.get(p))
    s, b = broker("POST", "/keys", user_token("frank"), {"label": "after-move"})
    r.check("mover re-issues a key", s == 201, {"status": s, "body": b if s != 201 else "created"})
    if s == 201:
        want = pol.effective_key(st.policy, "team-b", "standard")
        vk = st.g.get_key(b["id"])
        r.check("new key gets team-b policy", b["team"] == "team-b" and gov.provider_models(vk) == want["models"],
                {"team": b["team"], "models": gov.provider_models(vk)})
        teams = {t["name"]: t["id"] for t in st.g.list_teams()}
        r.check("new key bound to the team-b Bifrost team", gov.team_id(vk) == teams.get("team-b"))


def revoke_timing(st, r, user, label, do, ps):
    k = st.key(user)
    for p in ps:
        r.check(f"{user}'s key works on pod {p} before", chat(k["value"], pod=p)[0] == 200)
    t0 = time.time()
    do()
    fail_at = {}

    def all_fail():
        for p in ps:
            if p not in fail_at and chat(k["value"], pod=p)[0] != 200:
                fail_at[p] = round(time.time() - t0, 1)
        return len(fail_at) == len(ps)
    wait_for(all_fail, 420, 5)
    r.measure(**{f"{label}_refused_seconds_per_pod": fail_at})
    for p in ps:
        r.check(f"{label}: key refused on pod {p} within 300 s", fail_at.get(p) is not None and fail_at[p] <= 300, fail_at.get(p))
    return k


def t6(st: State, r: Result):
    ps = pods()
    revoke_timing(st, r, "bob", "disabled_user", lambda: st.kc.set_enabled("bob", False), ps)
    revoke_timing(st, r, "dave", "deleted_user", lambda: st.kc.call("DELETE", f"/users/{UID['dave']}"), ps)
    # brute-force lockout: must NOT revoke
    k = st.key("erin")
    for _ in range(5):
        try:
            user_token("erin", password="wrong-" + uuid.uuid4().hex[:6])
        except RuntimeError:
            pass
    bf = st.kc.call("GET", f"/attack-detection/brute-force/users/{UID['erin']}")
    rep = st.kc.call("GET", f"/users/{UID['erin']}")
    r.measure(lockout_bruteforce_status=bf, lockout_user_enabled_field=rep.get("enabled"))
    r.check("erin is brute-force locked", bf.get("disabled") is True, bf)
    wait_revoker_cycles(2)
    r.check("lockout did not revoke the key", gov.is_active(st.g.get_key(k["id"])) and chat(k["value"])[0] == 200)
    st.kc.call("DELETE", f"/attack-detection/brute-force/users/{UID['erin']}")
    # Keycloak unreachable -> zero revocations
    kc_carol = st.key("carol", label="kc-down")
    ok = action("t6-block-keycloak", "kubectl -n raglab-poc label pod -l app=poc-revoker poc-kc-block=1 --overwrite",
                lambda: (status_of(REVOKER).get("last") or {}).get("outcome") == "keycloak_error", timeout=600)
    if r.check("revoker sees Keycloak unreachable", ok if ok else None, (status_of(REVOKER).get("last") or {}).get("outcome")):
        st.kc.set_enabled("carol", False)
        wait_revoker_cycles(2)
        last = status_of(REVOKER).get("last") or {}
        r.check("Keycloak unreachable: zero revocations", gov.is_active(st.g.get_key(kc_carol["id"])) and
                last.get("outcome") == "keycloak_error", last.get("outcome"))
        t0 = time.time()
        ok2 = action("t6-unblock-keycloak", "kubectl -n raglab-poc label pod -l app=poc-revoker poc-kc-block-",
                     lambda: not gov.is_active(st.g.get_key(kc_carol["id"])), timeout=900)
        r.measure(revoked_after_unblock_seconds=round(time.time() - t0, 1) if ok2 else None)
        st.kc.set_enabled("carol", True)
    # circuit breaker on mass-unknown owners
    team_a = next(t["id"] for t in st.g.list_teams() if t["name"] == "team-a")
    syn = []
    for i in range(12):
        sub = str(uuid.uuid4())
        syn.append(st.g.create_key({"name": gov.key_name("team-a", "standard", sub, "cb"), "team_id": team_a,
                                    "metadata": {"owner_sub": sub, "team": "team-a", "tier": "standard", "label": "cb",
                                                 "poc_synthetic": "true"}})["id"])
    t_created = time.time()
    # Only a cycle that STARTED after the synthetic keys exist can judge the breaker (live run 3: an earlier "ok"
    # cycle that predated them was accepted, so the check failed although no synthetic key was revoked).
    res = wait_for(lambda: (lambda s: s if (s.get("last") or {}).get("outcome") in ("breaker_unknown", "ok") and
                            s["last"]["started"] >= t_created else None)(status_of(REVOKER)), 180, 3)
    last = (res or {}).get("last") or {}
    r.check("circuit breaker trips on a mass-unknown event", last.get("outcome") == "breaker_unknown", last)
    r.check("no synthetic key revoked while tripped", all(gov.is_active(st.g.get_key(i)) for i in syn))
    for i in syn:
        st.g.delete_key(i)
    r.measure(revoker_heartbeat_age_s=prom_scalar("time() - revoker_last_success_timestamp_seconds"))


def grafana_login(user) -> tuple[urllib.request.OpenerDirector, dict]:
    """Scripted authorisation-code login: Grafana -> Keycloak form -> Grafana callback."""
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    page = op.open(f"{GRAFANA}/login/generic_oauth", timeout=90).read().decode()
    m = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page) or re.search(r'action="([^"]+login-actions/authenticate[^"]+)"', page)
    if not m:
        raise RuntimeError("keycloak login form not found")
    url = m.group(1).replace("&amp;", "&")
    data = urllib.parse.urlencode({"username": user, "password": E("POC_USER_PASSWORD"), "credentialId": ""}).encode()
    try:
        resp = op.open(urllib.request.Request(url, data=data, method="POST"), timeout=90)
        final = resp.geturl()
    except urllib.error.HTTPError as e:
        final = f"http-{e.code}"
    info = {"final_url": final.split("?")[0], "cookies": sorted(c.name for c in jar)}
    return op, info


def gapi(op, path, method="GET", body=None, headers=None, step=None, timeout=90):
    """Grafana API call; 90 s timeout and one retry (live run 1: a slow call on the 2-vCPU VM errored T10)."""
    for attempt in (1, 2):
        req = urllib.request.Request(GRAFANA + path, method=method, data=json.dumps(body).encode() if body else None,
                                     headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with op.open(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"null")
            except ValueError:
                return e.code, None
        except (TimeoutError, socket.timeout, urllib.error.URLError) as e:
            print("POC-TIMEOUT " + json.dumps({"step": step or path, "attempt": attempt, "error": type(e).__name__}),
                  flush=True)
            if attempt == 2:
                raise TimeoutError(f"grafana step {step or path} timed out twice ({timeout} s)") from e


def ds_query(op, uid, sql, step=None):
    body = {"queries": [{"refId": "A", "datasource": {"uid": uid}, "rawSql": sql, "format": "table"}],
            "from": "now-7d", "to": "now"}
    return gapi(op, "/api/ds/query", "POST", body, step=step or f"ds_query {uid}")


def t10(st: State, r: Result):
    setup = wait_for(lambda: (lambda s: s if s.get("ready") else None)(status_of(GRAFANA_SETUP)), 300, 5) or {}
    orgs = setup.get("orgs", {})
    r.check("grafana-setup created one org per team + ops", set(orgs) >= {"team-a", "team-b", "team-c", "ops"}, orgs)
    k = st.key("alice")
    chat(k["value"])
    op, info = grafana_login("alice")
    r.measure(alice_login=info)
    s, user_orgs = gapi(op, "/api/user/orgs", step="alice orgs")
    names = sorted(o["name"] for o in user_orgs) if s == 200 else []
    r.check("OIDC login works; team-a user is only in org team-a", names == ["team-a"], {"status": s, "orgs": names})
    s, search = gapi(op, "/api/search", step="alice search")
    r.check("team-a user sees only the team-a dashboard", s == 200 and [d.get("uid") for d in search] == ["usage-team-a"],
            [d.get("uid") for d in search] if s == 200 else s)
    s, q = ds_query(op, "usage-team-a", "SELECT count(*) AS n FROM poc_usage.team_a_usage")
    r.check("team-a user can query own usage view", s == 200, {"status": s})
    s, q = ds_query(op, "usage-team-b", "SELECT 1")
    r.check("team-b data source not reachable from team-a session", s in (400, 403, 404), s)
    s, q = gapi(op, "/api/search", step="alice org-switch header", headers={"X-Grafana-Org-Id": str(orgs.get("team-b", 0))})
    r.check("cannot switch into team-b org by header", s in (401, 403) or (s == 200 and not q), {"status": s})
    for label, sql in {"other team's view": "SELECT * FROM poc_usage.team_b_usage LIMIT 1",
                       "raw logs": "SELECT * FROM public.logs LIMIT 1",
                       "content column": "SELECT input_history FROM public.logs LIMIT 1",
                       "broker view": "SELECT * FROM poc_usage.usage_by_key LIMIT 1"}.items():
        s, q = ds_query(op, "usage-team-a", sql)
        txt = json.dumps(q)
        r.check(f"SQL on own data source refused: {label}", s != 200 or "permission denied" in txt or '"error"' in txt,
                {"status": s, "error": txt[:200]})
    s, q = ds_query(op, "usage-team-a", "SELECT count(*) FROM generate_series(1, 2000000000)")
    r.check("heavy query cut off by statement_timeout", "statement timeout" in json.dumps(q) or "canceling statement" in json.dumps(q),
            json.dumps(q)[:200])
    # Finding M4: statement_timeout set on the role is only a session default; can the user override it?
    t_ov = time.time()
    s, q = ds_query(op, "usage-team-a", "SET statement_timeout = 0; SELECT pg_sleep(40)")
    r.measure(statement_timeout_override={"status": s, "seconds": round(time.time() - t_ov, 1),
                                          "response": json.dumps(q)[:300]})
    r.note("statement_timeout_override: if the query ran ~40 s, a team user can lift the role timeout with SET; "
           "only the Grafana-side timeout (or a pooler/kill job) bounds it. Recorded as a finding, not a check.")
    # main org empty (admin view)
    adm = poclib.basic(E("GF_SECURITY_ADMIN_USER"), E("GF_SECURITY_ADMIN_PASSWORD"))
    resp = poclib.http("GET", GRAFANA + "/api/datasources", headers={"Authorization": adm, "X-Grafana-Org-Id": "1"})
    r.check("Main Org has no data sources", resp.status == 200 and resp.json() == [], resp.text[:200])
    # no-team and two-team users
    try:
        op_i, info_i = grafana_login("ivan")
        s, oi = gapi(op_i, "/api/user/orgs", step="ivan orgs")
        s2, srch = gapi(op_i, "/api/search", step="ivan search")
        r.check("no-team user sees no org data", not [o for o in (oi or []) if o.get("name") in orgs] and not (srch if s2 == 200 else []),
                {"login": info_i, "orgs": oi, "search_status": s2})
    except (RuntimeError, OSError) as e:
        r.check("no-team user sees no org data", True, f"login refused: {e}")
    op_j, _ = grafana_login("judy")
    s, oj = gapi(op_j, "/api/user/orgs", step="judy orgs")
    r.check("two-team user lands in both team orgs only", sorted(o["name"] for o in oj or []) == ["team-a", "team-b"], oj)
    # JWT API path with pinned audience
    good = poclib.http("GET", GRAFANA + "/api/user", headers={"X-JWT-Assertion": user_token("alice", "poc-cli-grafana")})
    bad = poclib.http("GET", GRAFANA + "/api/user", headers={"X-JWT-Assertion": user_token("alice", "poc-cli")})
    r.check("JWT with aud poc-grafana accepted", good.status == 200, good.status)
    r.check("JWT with another audience rejected", bad.status == 401, bad.status)
    # removed-from-group user: how long does the session keep access?
    op_k, _ = grafana_login("ken")
    s, ok_ = gapi(op_k, "/api/search", step="ken before removal")
    r.check("ken sees team-a before removal", s == 200 and bool(ok_), s)
    t0 = time.time()
    st.kc.leave(UID["ken"], "team-a")
    limit = float(E("POC_SESSION_THRESHOLD", "900"))
    lost = wait_for(lambda: (lambda s_b: s_b[0] != 200 or not s_b[1])(gapi(op_k, "/api/search", step="ken after removal")), limit, 15)
    r.measure(removed_user_access_lost_seconds=round(time.time() - t0, 1) if lost else None, threshold_s=limit)
    r.check(f"removed-from-group user loses access within {int(limit)} s", bool(lost),
            None if lost else "still had access at the threshold (org sync only at login?)")
    st.kc.join(UID["ken"], "team-a")


def t13(st: State, r: Result):
    n = len(pods())
    r.measure(replicas=n)
    up = prom('up{job="bifrost"}') or []
    r.check(f"Prometheus scrapes all {n} Bifrost pod(s) via the proxy",
            n >= 1 and len(up) == n and all(x["value"][1] == "1" for x in up),
            [(x["metric"].get("instance"), x["value"][1]) for x in up])
    k = st.key("alice", label="t13")
    t_start = time.time()
    stop = threading.Event()
    sent = {"ok": 0, "fail": 0}

    def load():
        while not stop.is_set():
            s = chat(k["value"])[0]
            sent["ok" if s == 200 else "fail"] += 1
            time.sleep(0.2)
    th = threading.Thread(target=load, daemon=True)
    th.start()
    time.sleep(120)
    before = pods()
    ok = action("t13-restart-one-pod", f"kubectl -n raglab-poc delete pod <one poc-bifrost pod> (pod IPs now {before})",
                lambda: one_replaced(before, pods()), timeout=600)
    r.check("one Bifrost pod restarted mid-window (counter reset)", ok if ok else None)
    time.sleep(180)
    stop.set()
    th.join(10)
    window = int(time.time() - t_start) + 30
    time.sleep(45)   # two scrapes after the last request
    inc = prom_scalar(f'sum(increase(bifrost_upstream_requests_total{{job="bifrost",provider="mock-upstream"}}[{window}s]))')
    c = pg("bifrost_logs")
    try:
        rows = c.scalar("SELECT count(*) FROM logs WHERE provider = 'mock-upstream' AND \"timestamp\" >= to_timestamp($1) "
                        "AND status = 'success'", [t_start - 1])
    finally:
        c.close()
    diff = abs((inc or 0) - rows) / rows * 100 if rows else None
    r.measure(requests_sent=sent, prometheus_increase=inc, log_rows=rows, diff_pct=round(diff, 2) if diff is not None else None,
              window_s=window)
    r.check("increase() matches log rows within 2% across a counter reset", diff is not None and diff <= 2.0,
            {"increase": inc, "rows": rows})
    dup = prom_scalar("sum(prometheus_target_scrapes_sample_duplicate_timestamp_total)")
    r.check("duplicate-sample counter is 0", dup == 0, dup)
    # cardinality at 200 and 2000 active keys (synthetic owners: the revoker breaker holds while they exist)
    team_c = next(t["id"] for t in st.g.list_teams() if t["name"] == "team-c")
    created, card = [], {}
    for target in [int(x) for x in E("POC_T13_KEYS", "200,2000").split(",")]:
        need = target - len(created)

        def mk(i):
            sub = f"syn-{uuid.uuid4()}"
            return st.g.create_key({"name": gov.key_name("team-c", "standard", sub, "card"), "team_id": team_c,
                                    "provider_configs": [{"provider": "mock-upstream", "allowed_models": ["mock/small"], "weight": 1}],
                                    "metadata": {"owner_sub": sub, "team": "team-c", "tier": "standard", "label": "card",
                                                 "poc_synthetic": "true"}})
        with ThreadPoolExecutor(8) as ex:
            new = list(ex.map(mk, range(need)))
        created += new
        with ThreadPoolExecutor(8) as ex:
            list(ex.map(lambda v: chat(v["value"], pod=None)[0], new))
        time.sleep(40)
        series = prom_scalar('count({job="bifrost"})')
        sizes = {}
        for p in pods():
            resp = poclib.http("GET", f"{PROXY}/metrics?target={p}:8080", headers={"Authorization": "Bearer " + E("POC_PROXY_TOKEN_TESTER")})
            sizes[p] = len(resp.body)
        card[target] = {"series": series, "metrics_bytes_per_pod": sizes}
    r.measure(cardinality=card)
    for v in created:
        v.pop("value", None)
        st.g.delete_key(v["id"])
    r.note("Series per active key is the slope between the two points; extrapolate to 50k keys in the findings.")


def t8(st: State, r: Result):
    model = E("POC_T8_MODEL", "mock-upstream/mock/premium")
    k = st.key("alice", label="t8")
    rs, rv = status_of(RECONCILER), status_of(REVOKER)
    pods0 = pods()
    s, b, _ = chat(k["value"], model=model)
    r.check("before: exception model refused", s != 200, {"status": s, "error": err_text(b)})
    old = rs.get("policy_version")
    ok = action("t8-merge-exception", "scripts/poc/jira_to_mr.py build --ticket tests/poc/fixtures/jira/POC-101.json "
                "--open-pr ; wait for CI green ; merge ; let Argo sync (no other change)",
                lambda: status_of(RECONCILER).get("policy_version") not in (None, old) and status_of(RECONCILER).get("converged"),
                timeout=PR_ACTION_TIMEOUT)
    if not r.check("exception merged and reconciled", ok if ok else None):
        return
    s, b, _ = chat(k["value"], model=model)
    r.check("after: team can use the model with its existing key", s == 200, s if s == 200 else err_text(b))
    rs2, rv2 = status_of(RECONCILER), status_of(REVOKER)
    r.check("no restart: reconciler/revoker same process", rs2.get("started_at") == rs.get("started_at")
            and rs2.get("hostname") == rs.get("hostname") and rv2.get("started_at") == rv.get("started_at"))
    r.check("no restart: same Bifrost pods", pods() == pods0, {"before": pods0, "after": pods()})
    r.note("Operator: compare `kubectl -n raglab-poc get pods -o custom-columns=N:.metadata.name,UID:.metadata.uid` before/after.")
    r.note("CI negatives (forged, cross-team, over-ceiling, injection) are covered by tests/poc/test_jira_to_mr.py in CI.")


def t9(st: State, r: Result):
    k = st.key("heidi")
    seen_orphans = []
    stop = threading.Event()

    def watch():
        while not stop.is_set():
            try:
                bad = [x["id"] for x in st.g.list_keys() if gov.is_active(x) and gov.is_managed(x) and gov.team_id(x) is None]
                if bad:
                    seen_orphans.append(bad)
            except Exception:
                pass
            time.sleep(1)
    th = threading.Thread(target=watch, daemon=True)
    th.start()
    ok = action("t9-remove-team-c", "Merge a PR removing teams.team-c from lab/poc/policy/policy.yaml (+ render_policy.py); "
                "let Argo sync. Revert afterwards.",
                lambda: "team-c" not in {t["name"] for t in st.g.list_teams()}, timeout=PR_ACTION_TIMEOUT)
    stop.set()
    th.join(5)
    if not r.check("team-c removed from Bifrost", ok if ok else None):
        return
    vk = st.g.get_key(k["id"])
    r.check("team-c key disabled", not gov.is_active(vk), vk.get("is_active"))
    r.check("no active managed key ever seen without a team", not seen_orphans, seen_orphans[:3])
    r.check("no active managed key left without a team now",
            not [x for x in st.g.list_keys() if gov.is_active(x) and gov.is_managed(x) and gov.team_id(x) is None])


def p95(xs):
    xs = sorted(xs)
    return xs[max(0, math.ceil(0.95 * len(xs)) - 1)] if xs else None


def logs_scale(r: Result, targets: list[int]):
    c = pg("bifrost_logs")
    try:
        _, cols = c.query("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
                          "WHERE table_name='logs' AND table_schema='public' ORDER BY ordinal_position")
        gen = {"id": "'syn-' || g::text", "timestamp": "now() - (random() * interval '30 days')",
               "provider": "(ARRAY['mock-upstream','nvidia-hosted','nim-local'])[1 + (g % 3)]",
               "model": "(ARRAY['mock/small','mock/large','chat/glm','chat/nemotron','chat/small'])[1 + (g % 5)]",
               "status": "CASE WHEN g % 33 = 0 THEN 'error' ELSE 'success' END",
               "object_type": "'chat.completion'", "virtual_key_id": "'syn-vk-' || (g % 10000)::text",
               "virtual_key_name": "'syn-vk-' || (g % 10000)::text",
               "team_id": "'syn-team-' || (g % 300)::text", "team_name": "'syn-team-' || (g % 300)::text",
               "prompt_tokens": "200 + (g % 4000)", "completion_tokens": "50 + (g % 800)",
               "total_tokens": "250 + (g % 4000) + (g % 800)", "cost": "((g % 1000) * 0.00001)",
               "latency": "(100 + (g % 5000))::float", "stream": "(g % 4 = 0)"}
        names, exprs = [], []
        for name, typ, nullable, default in cols:
            if name in gen:
                names.append(name)
                exprs.append(gen[name])
            elif nullable == "NO" and default is None:
                names.append(name)
                exprs.append({"integer": "0", "bigint": "0", "double precision": "0", "real": "0", "numeric": "0",
                              "boolean": "false", "timestamp with time zone": "now()",
                              "timestamp without time zone": "now()"}.get(typ, "''"))
        start = c.scalar("SELECT count(*) FROM logs")
        limit = int(E("POC_MAX_DB_BYTES", str(1_500_000_000)))
        out = {}
        done = start
        for target in targets:
            t0 = time.time()
            while done < target:
                n = min(250_000, target - done)
                size = c.scalar("SELECT pg_database_size('bifrost_logs')")
                if size > limit:
                    out["stopped"] = f"database at {size} bytes > POC_MAX_DB_BYTES"
                    return out
                c.query(f"INSERT INTO logs ({', '.join(poclib.quote_ident(x) for x in names)}) SELECT {', '.join(exprs)} "
                        f"FROM generate_series({done + 1}, {done + n}) AS g")
                done += n
            ins = time.time() - t0
            c.query("ANALYZE logs")
            t1 = time.time()
            try:
                c.query("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_logs_hourly")
                mode = "concurrently"
            except poclib.PgError:
                c.query("REFRESH MATERIALIZED VIEW mv_logs_hourly")
                mode = "blocking"
            refresh = time.time() - t1
            mv_rows = c.scalar("SELECT count(*) FROM mv_logs_hourly")
            db_bytes = c.scalar("SELECT pg_database_size('bifrost_logs')")
            tc = pg("bifrost_logs", "grafana_team_a", E("POC_DB_PASSWORD_TEAM_A"))
            try:
                t2 = time.time()
                tc.query("SELECT model, sum(count), sum(total_cost) FROM poc_usage.team_a_usage GROUP BY 1")
                team_q = time.time() - t2
            except poclib.PgError as e:
                team_q = f"error {e.code}"
            finally:
                tc.close()
            c2 = time.time()
            try:
                c.query("SELECT model, sum(count), sum(total_cost) FROM mv_logs_hourly WHERE team_id = 'syn-team-7' GROUP BY 1")
                syn_team_q = round(time.time() - c2, 3)
            except poclib.PgError as e:
                syn_team_q = f"error {e.code}"
            out[target] = {"insert_seconds": round(ins, 1), "matview_refresh_seconds": round(refresh, 2), "refresh_mode": mode,
                           "mv_rows": mv_rows, "db_bytes": db_bytes, "team_view_query_seconds": team_q,
                           "synthetic_team_query_seconds": syn_team_q}
            poclib.log("logs_scale_point", rows=target, **{k: v for k, v in out[target].items()})
        return out
    finally:
        c.close()


def t15(st: State, r: Result):
    counts = [int(x) for x in E("POC_SCALE_KEYS", "2000,10000").split(",")]
    team_c = next(t["id"] for t in st.g.list_teams() if t["name"] == "team-c")
    users, keys, points, failed = [], [], {}, {}
    for target in counts:
        # synthetic Keycloak users (so the revoker cycle is production-shaped), one key each
        t0 = time.time()
        batch = []
        for i in range(len(users), target):
            batch.append({"id": str(uuid.UUID(int=0xC0FFEE << 64 | i)), "username": f"syn{i:06d}", "enabled": True,
                          "email": f"syn{i:06d}@poc.invalid", "firstName": "Syn", "lastName": f"{i}", "groups": ["/team-c"]})
            if len(batch) == 500 or i == target - 1:
                st.kc.call("POST", "/partialImport", {"ifResourceExists": "SKIP", "users": batch})
                users += [u["id"] for u in batch]
                batch = []
        users_s = time.time() - t0
        t0 = time.time()

        def mk(uid):
            return create_with_retry(st.g, {"name": gov.key_name("team-c", "standard", uid, "scale"), "team_id": team_c,
                                            "metadata": {"owner_sub": uid, "team": "team-c", "tier": "standard",
                                                         "label": "scale", "poc_synthetic": "true"}})
        todo = users[len(keys) + failed.get("n", 0):]
        with ThreadPoolExecutor(4) as ex:
            got = list(ex.map(mk, todo))
        keys += [x for x in got if x]
        failed["n"] = failed.get("n", 0) + sum(1 for x in got if not x)
        failed.setdefault("per_point", {})[target] = sum(1 for x in got if not x)
        keys_s = time.time() - t0
        t0 = time.time()
        n = len(st.g.list_keys())
        list_s = time.time() - t0
        conv = wait_converged(None, 1800)
        rv = wait_revoker_cycles(2, 1800) or {}
        points[target] = {"users_create_seconds": round(users_s, 1), "keys_create_seconds": round(keys_s, 1),
                          "keys_listed": n, "list_all_seconds": round(list_s, 2),
                          "reconciler_sweep_seconds": (conv or {}).get("last_sweep_seconds"),
                          "revoker_cycle_seconds": (rv.get("last_success") or {}).get("seconds"),
                          "revoker_outcome": (rv.get("last") or {}).get("outcome"),
                          "bifrost_rss_bytes": prom('process_resident_memory_bytes{job="bifrost"}')}
        poclib.log("scale_point", keys=target, **{k: v for k, v in points[target].items() if k != "bifrost_rss_bytes"})
    r.measure(scale=points, key_create_failures=failed)
    # policy change across all keys, inference p95 before/during the sweep
    k = st.key("alice", label="t15")
    base = [chat(k["value"])[2] for _ in range(40)]
    old = status_of(RECONCILER).get("policy_version")
    lat, stop = [], threading.Event()

    def load():
        while not stop.is_set():
            lat.append(chat(k["value"])[2])
            time.sleep(0.25)
    th = threading.Thread(target=load, daemon=True)
    th.start()
    ok = action("t15-policy-change", "Merge a policy change that touches EVERY key (e.g. tiers.standard.key_budget.max_usd "
                "5 -> 6, render_policy.py) and let Argo sync.",
                lambda: status_of(RECONCILER).get("policy_version") not in (None, old), timeout=PR_ACTION_TIMEOUT)
    if ok:
        loaded = status_of(RECONCILER).get("policy_loaded_at")
        s = wait_converged(status_of(RECONCILER).get("policy_version"), 3600)
        stop.set()
        th.join(5)
        conv_s = (s.get("sweep_completed") - loaded) if s else None
        r.measure(policy_change_converge_seconds=round(conv_s, 1) if conv_s else None, keys=len(keys) + 1,
                  p95_before_s=round(p95(base), 3), p95_during_s=round(p95(lat), 3) if lat else None)
        if conv_s:
            per_key = conv_s / max(1, len(keys))
            r.measure(extrapolated_50k_seconds=round(per_key * 50000))
            r.check("extrapolated 50k-key convergence <= 15 min", per_key * 50000 <= 900, round(per_key * 50000))
        if lat:
            r.check("inference p95 regression during the sweep <= 10%", p95(lat) <= p95(base) * 1.10,
                    {"before": p95(base), "during": p95(lat)})
    else:
        stop.set()
        r.check("policy change across all keys", None, "operator action not observed")
    r.measure(logs=logs_scale(r, [int(x) for x in E("POC_SCALE_LOG_ROWS", "1000000").split(",")]))
    if E("POC_SCALE_CLEANUP", "1") == "1":
        with ThreadPoolExecutor(8) as ex:
            list(ex.map(st.g.delete_key, keys))
        for uid in users:
            try:
                st.kc.call("DELETE", f"/users/{uid}")
            except RuntimeError:
                pass
    r.note("Matview threshold: compare matview_refresh_seconds (extrapolated to 1-year volume) with "
           "matview_refresh_interval (1m in config.json).")


TESTS = {
    "T1": (t1, "Policy reaches Bifrost"), "T2": (t2, "Drift corrected without collateral"),
    "T3": (t3, "API keys survive restarts"), "T4": (t4, "Self-service inside policy"),
    "T5": (t5, "Identity binding"), "T6": (t6, "Offboarding"), "T7": (t7, "Movers"),
    "T8": (t8, "Exceptions via approval"), "T9": (t9, "Team deletion"), "T10": (t10, "Team-isolated usage"),
    "T11": (t11, "Prompt retention"), "T12": (t12, "Admin credential containment"), "T13": (t13, "Ops metrics"),
    "T14": (t14, "Two replicas"), "T15": (t15, "Scale"), "T16": (t16, "Personal usage"), "T17": (t17, "Schema"),
}


def save(doc: dict):
    try:
        c = pg("poc_tests")
        try:
            c.query("CREATE TABLE IF NOT EXISTS results (run_id text, test text, status text, doc jsonb, "
                    "at timestamptz DEFAULT now())")
            c.query("INSERT INTO results (run_id, test, status, doc) VALUES ($1, $2, $3, $4::jsonb)",
                    [doc["run_id"], doc["test"], doc["status"], json.dumps(doc, default=str)])
        finally:
            c.close()
    except (OSError, poclib.PgError) as e:
        poclib.log("save_failed", error=str(e)[:200])


def main():
    sel = E("POC_TESTS", "all")
    names = ORDER if sel == "all" else [t.strip().upper() for t in sel.split(",") if t.strip()]
    st = State()
    if E("POC_RESET", "1") == "1":
        st.reset()
        wait_converged(None, 300)
    summary = []
    for name in names:
        fn, claim = TESTS[name]
        r = Result(name, claim)
        try:
            fn(st, r)
            doc = r.doc()
        except Exception as e:
            doc = r.doc()
            doc["status"] = "ERROR"
            doc["error"] = poclib.scrub(f"{type(e).__name__}: {e}")
            doc["trace"] = poclib.scrub(traceback.format_exc()[-1500:])
        text = poclib.scrub(json.dumps(doc, default=str))
        print("POC-RESULT-BEGIN\n" + text + "\nPOC-RESULT-END", flush=True)
        save(json.loads(text))
        summary.append({"test": name, "status": doc["status"], "seconds": doc["seconds"]})
    print("POC-SUMMARY-BEGIN\n" + json.dumps({"run_id": RUN_ID, "results": summary}) + "\nPOC-SUMMARY-END", flush=True)
    return 0 if all(s["status"] in ("PASS", "INFO", "SEE-EVIDENCE") for s in summary) else 1


if __name__ == "__main__":
    raise SystemExit(main())
