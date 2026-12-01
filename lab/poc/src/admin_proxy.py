"""Admin-API proxy: the only holder of the Bifrost admin credential (stdlib only).

Callers authenticate with their own bearer token (POC_PROXY_TOKEN_<CALLER>). Each caller has a method + path
allow-list with query and body constraints. `value` / `previous_value` are stripped from every response except
the broker's key-create response, and any virtual-key string left anywhere is redacted. Prometheus scrapes one
Bifrost pod at a time through `/metrics?target=<pod-ip>:8080`, where the target must be a current address of
the headless pods Service (so counters are per pod and resets are visible).
"""
from __future__ import annotations

import hmac
import json
import re
import socket
import threading
import urllib.parse
from dataclasses import dataclass, field

import poclib

VK = r"/api/governance/virtual-keys"
ID = r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}"
VK_ID = r"/api/governance/virtual-keys/" + ID
TEAMS = r"/api/governance/teams"
TEAM_ID = r"/api/governance/teams/" + ID
CUSTOMERS = r"/api/governance/customers"
CUSTOMER_ID = r"/api/governance/customers/" + ID
PAGE = {"limit", "offset"}
BROKER_CREATE_KEYS = {"name", "description", "team_id", "provider_configs", "budgets", "rate_limit",
                      "expires_at", "metadata"}
RECONCILER_KEY_UPDATE = {"provider_configs", "budgets", "rate_limit", "metadata", "is_active"}


@dataclass
class Rule:
    method: str
    path: str
    query_allowed: set | None = None       # None = any query param
    query_required: set = field(default_factory=set)
    body_allowed: set | None = None        # None = any top-level key
    body_exact: dict | None = None         # body must equal this
    only_false: set = field(default_factory=set)  # boolean fields that may only be set to false
    keep_value: bool = False               # only the broker's create response

    def matches(self, method: str, path: str) -> bool:
        return method == self.method and re.fullmatch(self.path, path) is not None


RULES: dict[str, list[Rule]] = {
    "broker": [
        Rule("POST", VK, query_allowed=set(), body_allowed=BROKER_CREATE_KEYS, keep_value=True),
        Rule("GET", VK, query_allowed=PAGE | {"metadata_owner_sub"}, query_required={"metadata_owner_sub"}),
        Rule("GET", VK_ID, query_allowed=set()),
        Rule("DELETE", VK_ID, query_allowed=set()),
        Rule("GET", TEAMS, query_allowed=PAGE | {"search"}),
    ],
    "revoker": [
        Rule("GET", VK, query_allowed=PAGE),
        Rule("PUT", VK_ID, query_allowed=set(), body_exact={"is_active": False}),
    ],
    "reconciler": [
        Rule("GET", TEAMS, query_allowed=PAGE | {"search"}),
        Rule("POST", TEAMS, query_allowed=set()),
        Rule("GET", TEAM_ID, query_allowed=set()),
        Rule("PUT", TEAM_ID, query_allowed=set()),
        Rule("DELETE", TEAM_ID, query_allowed=set()),
        Rule("GET", CUSTOMERS, query_allowed=PAGE),
        Rule("GET", VK, query_allowed=PAGE | {"team_id"}),
        Rule("PUT", VK_ID, query_allowed=set(), body_allowed=RECONCILER_KEY_UPDATE, only_false={"is_active"}),
    ],
    "prometheus": [
        Rule("GET", r"/metrics", query_allowed={"target"}),
    ],
    # The in-cluster test harness: reads everything (values stripped), may edit (drift) and create synthetic
    # scale keys. Its create response keeps the value (still "the create response": scale/cardinality tests
    # need to call inference with those keys); every other response is stripped as for any caller.
    "tester": [
        Rule("GET", r"/api/governance/[a-z-]+(/" + ID + ")?"),
        Rule("POST", VK, query_allowed=set(), keep_value=True),
        Rule("PUT", VK_ID, query_allowed=set()),
        Rule("DELETE", VK_ID, query_allowed=set()),
        Rule("PUT", TEAM_ID, query_allowed=set()),
        Rule("GET", r"/metrics", query_allowed={"target"}),
    ],
}

METRICS = poclib.Metrics()
METRICS.declare("proxy_requests_total", "counter", "Proxied requests by caller and decision")
METRICS.declare("proxy_values_stripped_total", "counter", "Key values removed from responses")


def strip_values(obj):
    """Remove value/previous_value keys recursively. Returns (new_obj, count)."""
    n = 0
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("value", "previous_value"):
                n += 1
                continue
            out[k], c = strip_values(v)
            n += c
        return out, n
    if isinstance(obj, list):
        out = []
        for v in obj:
            nv, c = strip_values(v)
            out.append(nv)
            n += c
        return out, n
    return obj, 0


def check_request(caller: str, method: str, path: str, query: dict, body: bytes) -> tuple[Rule | None, str]:
    """Returns (rule, '') if allowed, else (None, reason)."""
    if "%" in path or ".." in path or "//" in path:
        return None, "path not canonical"
    rule = next((r for r in RULES.get(caller, []) if r.matches(method, path)), None)
    if rule is None:
        return None, "method/path not allowed for caller"
    if rule.query_allowed is not None and not set(query) <= rule.query_allowed:
        return None, "query parameter not allowed"
    if not rule.query_required <= set(query):
        return None, "required query parameter missing"
    for k in rule.query_required:
        if not all(v.strip() for v in query[k]):
            return None, "required query parameter empty"
    if rule.body_allowed is not None or rule.body_exact is not None or rule.only_false:
        try:
            doc = json.loads(body or b"{}")
        except ValueError:
            return None, "body is not JSON"
        if not isinstance(doc, dict):
            return None, "body is not an object"
        if rule.body_exact is not None and doc != rule.body_exact:
            return None, "body not allowed"
        if rule.body_allowed is not None and not set(doc) <= rule.body_allowed:
            return None, "body field not allowed"
        for k in rule.only_false:
            if k in doc and doc[k] is not False:
                return None, f"{k} may only be set to false"
    return rule, ""


class Proxy:
    def __init__(self, upstream: str, admin_user: str, admin_password: str, tokens: dict[str, str],
                 pods_dns: str = "", fanout: str = "off", http=poclib.http, resolve=None):
        live = [t for t in tokens.values() if t]
        if len(live) != len(set(live)):
            raise ValueError("two callers share a token: refusing to start")
        self.upstream = upstream.rstrip("/")
        self.auth = poclib.basic(admin_user, admin_password)
        self.tokens = tokens
        self.pods_dns = pods_dns
        self.fanout = fanout
        self.http = http
        self.resolve = resolve or self._resolve

    def _resolve(self) -> set[str]:
        if not self.pods_dns:
            return set()
        try:
            return {ai[4][0] for ai in socket.getaddrinfo(self.pods_dns, 8080, proto=socket.IPPROTO_TCP)}
        except OSError:
            return set()

    def caller_for(self, authz: str) -> str | None:
        if not authz.startswith("Bearer "):
            return None
        got = authz[7:].encode()
        found = None
        for name, tok in self.tokens.items():
            if tok and hmac.compare_digest(got, tok.encode()):
                found = name
        return found

    def handle(self, method: str, path: str, query: dict, body: bytes, authz: str):
        caller = self.caller_for(authz)
        if caller is None:
            METRICS.inc("proxy_requests_total", caller="unknown", decision="unauthenticated")
            return 401, {"error": "unauthenticated"}, "application/json"
        rule, reason = check_request(caller, method, path, query, body)
        if rule is None:
            METRICS.inc("proxy_requests_total", caller=caller, decision="denied")
            poclib.log("proxy_denied", caller=caller, method=method, path=path, reason=reason)
            return 403, {"error": reason}, "application/json"
        base = self.upstream
        q = {k: v for k, v in query.items()}
        if path == "/metrics" and "target" in q:
            target = q.pop("target")[0]
            host, _, port = target.rpartition(":")
            if port != "8080" or host not in self.resolve():
                METRICS.inc("proxy_requests_total", caller=caller, decision="denied")
                return 403, {"error": "target is not a current Bifrost pod"}, "application/json"
            base = f"http://{host}:8080"
        url = base + path + ("?" + urllib.parse.urlencode(q, doseq=True) if q else "")
        headers = {"Authorization": self.auth}
        if body:
            headers["Content-Type"] = "application/json"
        try:
            r = self.http(method, url, headers=headers, body=body or None, timeout=60)
        except OSError as e:
            METRICS.inc("proxy_requests_total", caller=caller, decision="upstream_error")
            poclib.log("proxy_upstream_error", caller=caller, path=path, error=type(e).__name__)
            return 502, {"error": "upstream unavailable"}, "application/json"
        out_headers_note = ""
        if method == "PUT" and self.fanout == "put" and 200 <= r.status < 300:
            out_headers_note = self._fanout(method, path, headers, body)
        ctype = r.headers.get("content-type", "application/json")
        payload = r.body
        if "json" in ctype:
            try:
                doc = json.loads(payload or b"null")
                if not rule.keep_value:
                    doc, n = strip_values(doc)
                    if n:
                        METRICS.inc("proxy_values_stripped_total", n, caller=caller)
                payload = json.dumps(doc).encode()
            except ValueError:
                pass
        if not rule.keep_value:
            payload = poclib.scrub(payload.decode("utf-8", errors="replace")).encode()
        METRICS.inc("proxy_requests_total", caller=caller, decision="allowed")
        poclib.log("proxy_allowed", caller=caller, method=method, path=path, status=r.status, fanout=out_headers_note)
        return r.status, payload, ctype

    def _fanout(self, method, path, headers, body) -> str:
        """Replay an idempotent PUT on every pod so per-pod in-memory state is refreshed (optional mitigation)."""
        pods = sorted(self.resolve())
        ok = 0
        for ip in pods:
            try:
                r = self.http(method, f"http://{ip}:8080{path}", headers=headers, body=body or None, timeout=30)
                ok += 200 <= r.status < 300
            except OSError:
                pass
        return f"{ok}/{len(pods)}"


PROXY: Proxy | None = None


class Handler(poclib.JsonHandler):
    def route(self, method, path, query, body):
        if path == "/-/healthz":
            return 200, {"status": "ok"}, "application/json"
        if path == "/-/metrics":
            return 200, METRICS.render(), "text/plain; version=0.0.4"
        return PROXY.handle(method, path, query, body, self.headers.get("Authorization", ""))


def main():
    global PROXY
    tokens = {c: poclib.env(f"POC_PROXY_TOKEN_{c.upper()}") for c in RULES}
    PROXY = Proxy(poclib.env("POC_BIFROST_URL", "http://poc-bifrost:8080"),
                  poclib.env("BIFROST_ADMIN_USER", required=True), poclib.env("BIFROST_ADMIN_PASSWORD", required=True),
                  tokens, pods_dns=poclib.env("POC_BIFROST_PODS_DNS", ""), fanout=poclib.env("POC_PROXY_FANOUT", "off"))
    port = int(poclib.env("PORT", "8080"))
    poclib.serve(Handler, port)
    poclib.log("admin_proxy_started", port=port, callers=sorted(c for c, t in tokens.items() if t), fanout=PROXY.fanout)
    threading.Event().wait()


if __name__ == "__main__":
    main()
