"""Offline fakes for the Phase C services: an in-memory Bifrost governance API, a JWT signer, Keycloak."""
from __future__ import annotations

import copy
import json
import random


def _stored_pc(pc):
    """Real Bifrost v2.6 stores key_ids [\"*\"] as allow_all_keys=true (governance_virtual_key_provider_configs)."""
    pc = dict(pc)
    pc["allow_all_keys"] = "*" in (pc.pop("key_ids", None) or [])
    return pc
import time
import urllib.parse
import uuid

import poclib

FAKE_PREFIX = "sk" + "-bf-"   # never a literal key in the repo (gitleaks)


# ---------------------------------------------------------------- Bifrost

class FakeBifrost:
    """Subset of /api/governance with the behaviours the PoC depends on (shapes per the research notes).
    Budgets sent without their id are recreated with usage 0 (the risk the reconciler must avoid)."""

    def __init__(self):
        self.keys: dict[str, dict] = {}
        self.teams: dict[str, dict] = {}
        self.calls: list[tuple[str, str, object]] = []
        self.fail_key_puts = 0   # number of upcoming key PUTs that fail with 500
        # shape faults (I1): drop team_id from list items, override the teams list, rename the list wrapper
        self.list_without_team_id = False
        self.teams_list_override = None
        self.keys_wrapper = "virtual_keys"

    def _resp(self, status, obj):
        return poclib.HttpResponse(status, {"content-type": "application/json"}, json.dumps(obj).encode())

    def _budgets(self, items, old):
        out = []
        old_by_id = {b["id"]: b for b in old}
        for b in items or []:
            if b.get("id") in old_by_id:
                nb = dict(old_by_id[b["id"]])
                nb.update(max_limit=b["max_limit"], reset_duration=b["reset_duration"])
            else:
                nb = {"id": "b-" + uuid.uuid4().hex[:8], "max_limit": b["max_limit"],
                      "reset_duration": b["reset_duration"], "current_usage": 0.0}
            out.append(nb)
        return out

    def _rl(self, rl, old):
        if rl is None:
            return old
        out = dict(old or {"id": "rl-" + uuid.uuid4().hex[:8], "token_current_usage": 0, "request_current_usage": 0})
        out.update(rl)
        return out

    def __call__(self, method, url, headers=None, body=None, timeout=None):
        u = urllib.parse.urlsplit(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        doc = json.loads(body) if body else None
        self.calls.append((method, u.path, doc))
        if self.fail_key_puts and method == "PUT" and "/virtual-keys/" in u.path:
            self.fail_key_puts -= 1
            return self._resp(500, {"error": {"message": "injected failure"}})
        p = u.path
        if p == "/metrics":
            return poclib.HttpResponse(200, {"content-type": "text/plain"}, b"bifrost_up 1\n")
        if p == "/api/governance/virtual-keys":
            if method == "GET":
                items = list(self.keys.values())
                for k, v in q.items():
                    if k.startswith("metadata_"):
                        items = [x for x in items if x["metadata"].get(k[9:]) == v]
                    elif k == "team_id":
                        items = [x for x in items if x.get("team_id") == v]
                # Real Bifrost v2.6 caps a page at 100 whatever limit is asked (found live, 2026-12-02).
                off, lim = int(q.get("offset", 0)), min(int(q.get("limit", 100)), 100)
                page = copy.deepcopy(items[off:off + lim])
                if self.list_without_team_id:
                    for x in page:
                        x.pop("team_id", None)
                return self._resp(200, {self.keys_wrapper: page, "count": len(page),
                                        "total_count": len(items), "limit": lim, "offset": off})
            if method == "POST":
                if any(k["name"] == doc["name"] for k in self.keys.values()):
                    return self._resp(400, {"error": {"message": "duplicate name"}})
                vid = "vk-" + uuid.uuid4().hex[:10]
                vk = {"id": vid, "name": doc["name"], "value": FAKE_PREFIX + uuid.uuid4().hex,
                      "is_active": True, "team_id": doc.get("team_id"), "metadata": dict(doc.get("metadata") or {}),
                      "expires_at": doc.get("expires_at"),
                      "provider_configs": [_stored_pc({"id": random.randint(1, 10**6), **pc}) for pc in doc.get("provider_configs", [])],
                      "budgets": self._budgets(doc.get("budgets"), []), "rate_limit": self._rl(doc.get("rate_limit"), None)}
                self.keys[vid] = vk
                return self._resp(200, {"message": "Virtual key created successfully", "virtual_key": copy.deepcopy(vk)})
        if p.startswith("/api/governance/virtual-keys/"):
            vid = p.rsplit("/", 1)[1]
            vk = self.keys.get(vid)
            if vk is None:
                return self._resp(404, {"error": {"message": "not found"}})
            if method == "GET":
                return self._resp(200, {"virtual_key": copy.deepcopy(vk)})
            if method == "DELETE":
                del self.keys[vid]
                return self._resp(200, {"message": "deleted"})
            if method == "PUT":
                for k, v in doc.items():
                    if k == "budgets":
                        vk["budgets"] = self._budgets(v, vk["budgets"])
                    elif k == "rate_limit":
                        vk["rate_limit"] = self._rl(v, vk["rate_limit"])
                    elif k == "provider_configs":
                        vk["provider_configs"] = [_stored_pc({"id": pc.get("id") or random.randint(1, 10**6), **pc}) for pc in v]
                    else:
                        vk[k] = v
                return self._resp(200, {"message": "updated", "virtual_key": copy.deepcopy(vk)})
        if p == "/api/governance/teams":
            if method == "GET":
                if self.teams_list_override is not None:
                    return self._resp(200, self.teams_list_override)
                return self._resp(200, {"teams": copy.deepcopy(list(self.teams.values())), "count": len(self.teams)})
            if method == "POST":
                tid = "team-" + uuid.uuid4().hex[:8]
                t = {"id": tid, "name": doc["name"], "budgets": self._budgets(doc.get("budgets"), []),
                     "rate_limit": self._rl(doc.get("rate_limit"), None)}
                self.teams[tid] = t
                return self._resp(200, {"team": copy.deepcopy(t)})
        if p.startswith("/api/governance/teams/"):
            tid = p.rsplit("/", 1)[1]
            t = self.teams.get(tid)
            if t is None:
                return self._resp(404, {"error": {"message": "not found"}})
            if method == "GET":
                return self._resp(200, {"team": copy.deepcopy(t)})
            if method == "PUT":
                if "budgets" in doc:
                    t["budgets"] = self._budgets(doc["budgets"], t["budgets"])
                if "rate_limit" in doc:
                    t["rate_limit"] = self._rl(doc["rate_limit"], t["rate_limit"])
                return self._resp(200, {"team": copy.deepcopy(t)})
            if method == "DELETE":
                del self.teams[tid]
                for k in self.keys.values():   # Bifrost DeleteTeam nulls team_id on its keys
                    if k.get("team_id") == tid:
                        k["team_id"] = None
                return self._resp(200, {"message": "deleted"})
        return self._resp(404, {"error": {"message": "no route"}})

    def mutating_calls(self):
        return [c for c in self.calls if c[0] in ("POST", "PUT", "DELETE")]


def proxied(fake, caller_tokens=None, **kw):
    """An http() callable that goes through the real admin proxy logic into `fake`."""
    import admin_proxy
    tokens = caller_tokens or {c: f"tok-{c}" for c in admin_proxy.RULES}
    px = admin_proxy.Proxy("http://bifrost", "admin", "pw", tokens, http=fake, **kw)

    def http(method, url, headers=None, body=None, timeout=None):
        u = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
        raw = json.dumps(body).encode() if isinstance(body, (dict, list)) else (body or b"")
        status, payload, ctype = px.handle(method, u.path, q, raw, (headers or {}).get("Authorization", ""))
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return poclib.HttpResponse(status, {"content-type": ctype}, data)
    return http, px


# ---------------------------------------------------------------- RSA / JWT

def _is_probable_prime(n, rounds=20):
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29):
        if n % p == 0:
            return n == p
    d, s = n - 1, 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for _ in range(rounds):
        a = random.randrange(2, n - 2)
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits):
    while True:
        c = random.getrandbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(c):
            return c


class RsaKey:
    def __init__(self, bits=1024, kid="test-kid"):
        e = 65537
        while True:
            p, q = _prime(bits // 2), _prime(bits // 2)
            phi = (p - 1) * (q - 1)
            if p != q and phi % e:
                break
        self.n, self.e, self.d, self.kid = p * q, e, pow(e, -1, phi), kid

    def jwk(self):
        k = (self.n.bit_length() + 7) // 8
        return {"kty": "RSA", "kid": self.kid, "alg": "RS256", "use": "sig",
                "n": poclib.b64url_encode(self.n.to_bytes(k, "big")), "e": poclib.b64url_encode(self.e.to_bytes(3, "big"))}

    def sign(self, claims: dict, header: dict | None = None) -> str:
        import hashlib
        h = header or {"alg": "RS256", "typ": "JWT", "kid": self.kid}
        si = f"{poclib.b64url_encode(json.dumps(h).encode())}.{poclib.b64url_encode(json.dumps(claims).encode())}"
        k = (self.n.bit_length() + 7) // 8
        t = poclib._SHA256_DIGESTINFO + hashlib.sha256(si.encode()).digest()
        em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
        sig = pow(int.from_bytes(em, "big"), self.d, self.n).to_bytes(k, "big")
        return f"{si}.{poclib.b64url_encode(sig)}"


ISSUER = "http://poc-keycloak.raglab-poc.svc:8080/realms/poc"


def claims(sub="u-a1", groups=("team-a",), aud="poc-broker", iss=ISSUER, exp_in=300, **extra):
    now = int(time.time())
    return {"iss": iss, "aud": aud, "sub": sub, "exp": now + exp_in, "iat": now, "groups": list(groups), **extra}


# ---------------------------------------------------------------- Keycloak (for the revoker)

class FakeKeycloak:
    def __init__(self):
        self.users: dict[str, dict] = {}
        self.groups_: dict[str, str] = {"team-a": "g-a", "team-b": "g-b", "team-c": "g-c"}
        self.members: dict[str, set] = {"g-a": set(), "g-b": set(), "g-c": set()}
        self.locked: set[str] = set()
        self.down = False
        self.calls = 0

    def add(self, uid, team=None, enabled=True):
        self.users[uid] = {"id": uid, "username": uid, "enabled": enabled}
        if team:
            self.members[self.groups_[team]].add(uid)

    def _check(self):
        self.calls += 1
        if self.down:
            import kc
            raise kc.KcError("connection refused")

    def all_users(self):
        self._check()
        return {k: dict(v) for k, v in self.users.items()}

    def groups(self):
        self._check()
        return dict(self.groups_)

    def group_members(self, gid):
        self._check()
        return [{"id": u} for u in sorted(self.members[gid])]

    def brute_force(self, uid):
        self._check()
        return {"disabled": uid in self.locked, "numFailures": 5 if uid in self.locked else 0}

    permanent = False

    def permanent_lockout(self):
        self._check()
        return self.permanent

    def user_exists(self, uid):
        self._check()
        return uid in self.users

    def user_groups(self, uid):
        self._check()
        return sorted(n for n, g in self.groups_.items() if uid in self.members[g])


class FakeKeycloakHttp:
    """HTTP-level Keycloak admin API (enough for kc.Keycloak), with a hook called after each /users page."""

    def __init__(self, permanent_lockout=False):
        self.users: dict[str, dict] = {}
        self.groups = {"team-a": "g-a", "team-b": "g-b", "team-c": "g-c"}
        self.members: dict[str, set] = {g: set() for g in self.groups.values()}
        self.locked: set = set()
        self.permanent = permanent_lockout
        self.after_users_page = None
        self.hide_from_members: set = set()

    def add(self, uid, team="team-a", enabled=True):
        self.users[uid] = {"id": uid, "username": uid, "enabled": enabled}
        if team:
            self.members[self.groups[team]].add(uid)

    def __call__(self, method, url, headers=None, body=None, timeout=None):
        u = urllib.parse.urlsplit(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        r = lambda s, o: poclib.HttpResponse(s, {"content-type": "application/json"}, json.dumps(o).encode())  # noqa: E731
        p = u.path
        if p.endswith("/protocol/openid-connect/token"):
            return r(200, {"access_token": "t", "expires_in": 300})
        base = "/admin/realms/poc"
        if p == base:
            return r(200, {"realm": "poc", "permanentLockout": self.permanent, "bruteForceProtected": True})
        if p == base + "/users/count":
            return r(200, len(self.users))
        if p == base + "/users":
            first, mx = int(q.get("first", 0)), int(q.get("max", 100))
            page = [dict(self.users[k]) for k in sorted(self.users, key=lambda i: self.users[i]["username"])][first:first + mx]
            if self.after_users_page:
                self.after_users_page(first)
            return r(200, page)
        if p.startswith(base + "/users/"):
            rest = p[len(base + "/users/"):].split("/")
            uid = rest[0]
            if uid not in self.users:
                return r(404, {"error": "User not found"})
            if len(rest) == 1:
                return r(200, dict(self.users[uid]))
            if rest[1] == "groups":
                return r(200, [{"id": g, "name": n} for n, g in self.groups.items() if uid in self.members[g]])
        if p == base + "/groups":
            return r(200, [{"id": g, "name": n} for n, g in self.groups.items()])
        if p.startswith(base + "/groups/") and p.endswith("/members"):
            gid = p.split("/")[-2]
            first, mx = int(q.get("first", 0)), int(q.get("max", 100))
            ms = sorted(m for m in self.members.get(gid, set()) if m not in self.hide_from_members)
            return r(200, [{"id": m} for m in ms[first:first + mx]])
        if p.startswith(base + "/attack-detection/brute-force/users/"):
            uid = p.rsplit("/", 1)[1]
            return r(200, {"disabled": uid in self.locked, "numFailures": 5 if uid in self.locked else 0})
        return r(404, {"error": "no route"})
