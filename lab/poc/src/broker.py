"""Key broker: self-service virtual keys bound to a Keycloak identity, inside policy (stdlib only).

POST /keys {label, tier?, team?}  create (value returned once)   GET /keys     caller's own keys (no values)
DELETE /keys/{id}                 delete own key                   GET /usage    caller's own usage only
Token checks: RS256 signature (JWKS), issuer, audience, expiry, sub present; then introspection (user still enabled,
token active). Groups -> team via policy; tier must be allowed for the team; label [a-z0-9-]{1,32}; per-user cap under
a per-subject lock; mandatory expires_at (policy key_defaults.expires_days). Any Keycloak error fails closed.
NOTE: the per-subject lock is per process; run one replica (a multi-replica broker needs a DB advisory lock).
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
import time

import gov
import poclib
import policy as pol

LABEL_RE = re.compile(r"^[a-z0-9-]{1,32}$")
KEY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,255}$")
METRICS = poclib.Metrics()
METRICS.declare("broker_requests_total", "counter", "Broker requests by endpoint and outcome")
METRICS.declare("broker_keys_created_total", "counter", "Keys created")


class Refusal(Exception):
    def __init__(self, status: int, reason: str, public: str | None = None):
        self.status, self.reason, self.public = status, reason, public or reason
        super().__init__(reason)


class Broker:
    def __init__(self, g: gov.Gov, verify, introspect, policy_path: str, usage_query=None, now=time.time):
        self.g, self.verify, self.introspect = g, verify, introspect
        self.policy_path, self.usage_query, self.now = policy_path, usage_query, now
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def lock_for(self, sub: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(sub, threading.Lock())

    # -- identity
    def authenticate(self, authz: str, require_active: bool = True) -> dict:
        if not authz.startswith("Bearer "):
            raise Refusal(401, "missing bearer token", "invalid token")
        token = authz[7:].strip()
        try:
            claims = self.verify(token)
        except poclib.JwtError as e:
            raise Refusal(401, f"token rejected: {e}", "invalid token") from e
        if require_active:
            try:
                active = self.introspect(token)
            except (OSError, ValueError) as e:
                raise Refusal(503, f"introspection failed: {type(e).__name__}", "identity provider unavailable") from e
            if not active:
                raise Refusal(403, "token inactive or user disabled", "user not active")
        return claims

    def policy(self) -> dict:
        try:
            return pol.load(self.policy_path)
        except (OSError, ValueError, pol.PolicyError) as e:
            raise Refusal(503, f"policy unavailable: {type(e).__name__}", "policy unavailable") from e

    def resolve_team(self, p: dict, claims: dict, requested: str | None) -> str:
        teams = pol.team_for_groups(p, claims.get("groups") or [])
        if not teams:
            raise Refusal(403, "user is in no policy team", "no team")
        if requested:
            if requested not in teams:
                raise Refusal(403, "requested team is not one of the user's teams", "team not allowed")
            return requested
        if len(teams) > 1:
            raise Refusal(400, "user is in several teams; pass 'team'", "team required")
        return teams[0]

    # -- endpoints
    def create(self, authz: str, req: dict) -> dict:
        claims = self.authenticate(authz)
        sub = claims["sub"]
        if not isinstance(req, dict):
            raise Refusal(400, "body must be an object")
        label = req.get("label")
        if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
            raise Refusal(400, "label must match [a-z0-9-]{1,32}")
        p = self.policy()
        team = self.resolve_team(p, claims, req.get("team"))
        tier = req.get("tier") or p["teams"][team]["default_tier"]
        desired = pol.effective_key(p, team, tier) if isinstance(tier, str) else None
        if desired is None:
            raise Refusal(403, f"tier not allowed for team {team}", "tier not allowed")
        cap = int(p["key_defaults"]["keys_per_user"])
        teams = {t.get("name"): t for t in self.g.list_teams()}
        if not teams.get(team, {}).get("id"):
            raise Refusal(503, f"team {team} not yet reconciled", "team not ready")
        with self.lock_for(sub):
            mine = self.g.keys_by_owner(sub)
            active = [k for k in mine if gov.is_active(k)]
            if any(gov.identity(k).get("label") == label for k in mine):
                raise Refusal(409, "label already used")
            if len(active) >= cap:
                raise Refusal(409, f"key limit reached ({cap})", "key limit reached")
            expires = dt.datetime.fromtimestamp(self.now(), dt.timezone.utc) + \
                dt.timedelta(days=int(p["key_defaults"]["expires_days"]))
            body = {
                "name": gov.key_name(team, tier, sub, label),
                "description": "self-service key (poc broker)",
                "team_id": teams[team]["id"],
                "provider_configs": [{"provider": prov, "allowed_models": ms, "weight": 1, "key_ids": ["*"]}
                                     for prov, ms in desired["models"].items()],
                "budgets": [{"max_limit": float(desired["budget"]["max_usd"]), "reset_duration": desired["budget"]["reset"]}],
                "rate_limit": pol.bifrost_rate_limit(desired["rate_limit"]),
                "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "metadata": {"owner_sub": sub, "team": team, "tier": tier, "label": label,
                             "policy_version": desired["hash"], "managed_by": "poc-broker"},
            }
            created = self.g.create_key(body)
        METRICS.inc("broker_keys_created_total", team=team, tier=tier)
        poclib.log("key_created", owner_sub=sub, team=team, tier=tier, label=label, key_id=created.get("id"))
        return {"id": created.get("id"), "name": body["name"], "label": label, "team": team, "tier": tier,
                "models": desired["models"], "expires_at": body["expires_at"], "value": created.get("value")}

    def list(self, authz: str) -> list[dict]:
        sub = self.authenticate(authz, require_active=False)["sub"]
        return [self._public(k) for k in self.g.keys_by_owner(sub)]

    @staticmethod
    def _public(k: dict) -> dict:
        i = gov.identity(k)
        return {"id": k.get("id"), "name": k.get("name"), "label": i.get("label"), "team": i.get("team"),
                "tier": i.get("tier"), "is_active": gov.is_active(k), "expires_at": k.get("expires_at"),
                "models": gov.provider_models(k)}

    def delete(self, authz: str, key_id: str) -> dict:
        sub = self.authenticate(authz, require_active=False)["sub"]
        if not KEY_ID_RE.fullmatch(key_id):
            raise Refusal(404, "no such key")
        try:
            k = self.g.get_key(key_id)
        except gov.GovError as e:
            raise Refusal(404, "no such key") from e
        if gov.identity(k).get("owner_sub") != sub:
            raise Refusal(404, "no such key")  # do not reveal other users' keys
        self.g.delete_key(key_id)
        poclib.log("key_deleted", owner_sub=sub, key_id=key_id)
        return {"deleted": key_id}

    def usage(self, authz: str) -> dict:
        sub = self.authenticate(authz, require_active=False)["sub"]
        keys = self.g.keys_by_owner(sub)
        ids = [k["id"] for k in keys if k.get("id")]
        rows = []
        if ids:
            if self.usage_query is None:
                raise Refusal(503, "usage store not configured")
            try:
                rows = self.usage_query(ids)
            except (OSError, poclib.PgError) as e:
                raise Refusal(503, f"usage store error: {type(e).__name__}", "usage unavailable") from e
        labels = {k["id"]: gov.identity(k).get("label") for k in keys}
        return {"subject": sub, "window_days": 30,
                "usage": [{"key_id": r[0], "label": labels.get(r[0]), "model": r[1], "requests": int(r[2]),
                           "tokens": int(r[3] or 0), "cost_usd": float(r[4] or 0)} for r in rows]}


USAGE_SQL = ("SELECT virtual_key_id, model, count(*), coalesce(sum(total_tokens),0), coalesce(sum(cost),0) "
             "FROM poc_usage.usage_by_key WHERE virtual_key_id = ANY($1::text[]) "
             "AND ts >= now() - interval '30 days' GROUP BY 1, 2 ORDER BY 1, 2")


def pg_usage_query(host, port, user, password, db):
    def q(ids):
        c = poclib.PgConn(host, port, user, password, db, timeout=10)
        try:
            return c.query(USAGE_SQL, [ids])[1]
        finally:
            c.close()
    return q


def keycloak_introspect(url: str, client_id: str, secret: str):
    def f(token: str) -> bool:
        r = poclib.http("POST", url, headers={"Authorization": poclib.basic(client_id, secret),
                                              "Content-Type": "application/x-www-form-urlencoded"},
                        body=poclib.form({"token": token}), timeout=5)
        if r.status != 200:
            raise OSError(f"introspection status {r.status}")
        return r.json().get("active") is True
    return f


BROKER: Broker | None = None


class Handler(poclib.JsonHandler):
    def route(self, method, path, query, body):
        if path == "/healthz":
            return 200, {"status": "ok"}, "application/json"
        if path == "/metrics":
            return 200, METRICS.render(), "text/plain; version=0.0.4"
        authz = self.headers.get("Authorization", "")
        endpoint = "other"
        try:
            if query:
                raise Refusal(400, "query parameters are not accepted")
            if path == "/keys" and method == "POST":
                endpoint = "create"
                try:
                    req = json.loads(body or b"{}")
                except ValueError as e:
                    raise Refusal(400, "body is not JSON") from e
                out = (201, BROKER.create(authz, req))
            elif path == "/keys" and method == "GET":
                endpoint, out = "list", (200, BROKER.list(authz))
            elif path.startswith("/keys/") and method == "DELETE":
                endpoint, out = "delete", (200, BROKER.delete(authz, path[len("/keys/"):]))
            elif path == "/usage" and method == "GET":
                endpoint, out = "usage", (200, BROKER.usage(authz))
            else:
                return 404, {"error": "not found"}, "application/json"
            METRICS.inc("broker_requests_total", endpoint=endpoint, outcome="ok")
            return out[0], out[1], "application/json"
        except Refusal as r:
            METRICS.inc("broker_requests_total", endpoint=endpoint, outcome=str(r.status))
            poclib.log("broker_refused", endpoint=endpoint, status=r.status, reason=r.reason)
            return r.status, {"error": r.public}, "application/json"
        except gov.GovError as e:
            METRICS.inc("broker_requests_total", endpoint=endpoint, outcome="gateway_error")
            poclib.log("broker_gateway_error", endpoint=endpoint, error=str(e)[:200])
            return 502, {"error": "gateway error"}, "application/json"


def main():
    global BROKER
    issuer = poclib.env("POC_OIDC_ISSUER", required=True)
    jwks = poclib.JwksCache(issuer + "/protocol/openid-connect/certs")
    audience = poclib.env("POC_BROKER_AUDIENCE", "poc-broker")
    g = gov.Gov(poclib.env("POC_PROXY_URL", "http://poc-admin-proxy:8080"), poclib.env("POC_PROXY_TOKEN", required=True))
    BROKER = Broker(
        g, lambda t: poclib.verify_jwt(t, jwks, issuer, audience),
        keycloak_introspect(issuer + "/protocol/openid-connect/token/introspect",
                            poclib.env("POC_BROKER_CLIENT_ID", "poc-broker"),
                            poclib.env("POC_BROKER_CLIENT_SECRET", required=True)),
        poclib.env("POC_POLICY_PATH", "/policy/policy.json"),
        usage_query=pg_usage_query(poclib.env("POC_PG_HOST", "poc-postgres"), 5432, "poc_broker",
                                   poclib.env("POC_BROKER_DB_PASSWORD", required=True), "bifrost_logs"))
    poclib.serve(Handler, int(poclib.env("PORT", "8080")))
    poclib.log("broker_started", issuer=issuer, audience=audience)
    threading.Event().wait()


if __name__ == "__main__":
    main()
