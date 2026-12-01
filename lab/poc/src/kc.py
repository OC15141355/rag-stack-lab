"""Keycloak admin REST client (client-credentials service account), stdlib only.

Every failure raises KcError so callers can fail safe. Paged listings re-check the user count after paging and
raise if it moved (a partial or shifting view must not be acted on).
"""
from __future__ import annotations

import threading
import time
import urllib.parse

import poclib


class KcError(Exception):
    pass


class Keycloak:
    def __init__(self, base: str, realm: str, client_id: str, secret: str, http=poclib.http, page: int = 100):
        self.base, self.realm, self.client_id, self.secret = base.rstrip("/"), realm, client_id, secret
        self.http, self.page = http, page
        self._tok, self._exp = None, 0.0
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            if self._tok and time.time() < self._exp - 30:
                return self._tok
            try:
                r = self.http("POST", f"{self.base}/realms/{self.realm}/protocol/openid-connect/token",
                              headers={"Content-Type": "application/x-www-form-urlencoded"},
                              body=poclib.form({"grant_type": "client_credentials", "client_id": self.client_id,
                                                "client_secret": self.secret}), timeout=10)
            except OSError as e:
                raise KcError(f"token request failed: {type(e).__name__}") from e
            if r.status != 200:
                raise KcError(f"token request status {r.status}")
            d = r.json()
            self._tok, self._exp = d["access_token"], time.time() + float(d.get("expires_in", 60))
            return self._tok

    def _get_raw(self, path: str, query: dict | None = None):
        url = f"{self.base}/admin/realms/{self.realm}{path}" + ("?" + urllib.parse.urlencode(query) if query else "")
        try:
            return self.http("GET", url, headers={"Authorization": f"Bearer {self.token()}"}, timeout=15)
        except OSError as e:
            raise KcError(f"GET {path} failed: {type(e).__name__}") from e

    def get(self, path: str, query: dict | None = None):
        r = self._get_raw(path, query)
        if r.status != 200:
            raise KcError(f"GET {path} status {r.status}")
        try:
            return r.json()
        except ValueError as e:
            raise KcError(f"GET {path}: bad JSON") from e

    def _paged(self, path: str, extra: dict | None = None) -> list[dict]:
        out, first = [], 0
        while True:
            items = self.get(path, {**(extra or {}), "first": first, "max": self.page})
            if not isinstance(items, list):
                raise KcError(f"{path}: expected a list")
            out.extend(items)
            if len(items) < self.page:
                return out
            first += self.page

    def users_count(self) -> int:
        c = self.get("/users/count")
        if not isinstance(c, int):
            raise KcError("users/count: not an int")
        return c

    def all_users(self) -> dict[str, dict]:
        before = self.users_count()
        users = self._paged("/users", {"briefRepresentation": "true"})
        after = self.users_count()
        ids = {u.get("id") for u in users}
        # users/count vs listing may differ by service-account users (UNVERIFIED), so only a moving count or
        # duplicate ids (page shift) count as inconsistent
        if before != after or len(ids) != len(users):
            raise KcError(f"user listing inconsistent (count {before}->{after}, listed {len(users)})")
        return {u["id"]: u for u in users}

    def groups(self) -> dict[str, str]:
        gs = self.get("/groups", {"briefRepresentation": "true", "max": 1000})
        if not isinstance(gs, list):
            raise KcError("groups: expected a list")
        return {g["name"]: g["id"] for g in gs}

    def group_members(self, group_id: str) -> list[dict]:
        return self._paged(f"/groups/{group_id}/members", {"briefRepresentation": "true"})

    def brute_force(self, user_id: str) -> dict:
        d = self.get(f"/attack-detection/brute-force/users/{user_id}")
        if not isinstance(d, dict):
            raise KcError("brute-force status: expected an object")
        return d

    def permanent_lockout(self) -> bool:
        """Realm setting: only with permanent lockout does Keycloak set enabled=false on a brute-force-locked user."""
        d = self.get("")
        if not isinstance(d, dict) or "permanentLockout" not in d:
            raise KcError("realm representation without permanentLockout")
        return d["permanentLockout"] is True

    def user_exists(self, user_id: str) -> bool:
        """True on 200, False only on 404; anything else raises (fail safe)."""
        r = self._get_raw(f"/users/{urllib.parse.quote(user_id, safe='')}")
        if r.status == 404:
            return False
        if r.status == 200:
            return True
        raise KcError(f"GET user status {r.status}")

    def user_groups(self, user_id: str) -> list[str]:
        gs = self.get(f"/users/{urllib.parse.quote(user_id, safe='')}/groups", {"briefRepresentation": "true"})
        if not isinstance(gs, list):
            raise KcError("user groups: expected a list")
        return [g["name"] for g in gs]
