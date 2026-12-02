"""Bifrost governance API client used through the admin proxy, plus shape normalisers.

Response shapes are taken from the v2.6.0 source reading (docs/research/2026-12-01-...); several are UNVERIFIED
live, so every accessor tolerates the plausible alternatives (list vs wrapper object, `budget` vs `budgets`,
metadata as an object or a JSON string) instead of assuming one.
"""
from __future__ import annotations

import json
import urllib.parse

import poclib

KEY_PREFIX = "poc"


class GovError(Exception):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(f"{status}: {message}")


def _items(doc, *names):
    """A bare list, or the list under one of the expected wrapper keys (null = empty). Anything else RAISES:
    silently reading an unrecognised shape as "no items" would make callers act on a phantom empty state."""
    if isinstance(doc, list):
        return doc
    if isinstance(doc, dict):
        for n in names:
            if n in doc and (doc[n] is None or isinstance(doc[n], list)):
                return doc[n] or []
    raise GovError(0, f"unrecognised list response (expected a list or one of {names})")


def _one(doc, *names):
    if isinstance(doc, dict):
        for n in names:
            if isinstance(doc.get(n), dict):
                return doc[n]
    return doc if isinstance(doc, dict) else {}


class Gov:
    def __init__(self, base: str, token: str, http=poclib.http, page: int = 500):
        self.base, self.token, self.http, self.page = base.rstrip("/"), token, http, page

    def call(self, method: str, path: str, query: dict | None = None, body=None, ok=(200, 201, 204)):
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        r = self.http(method, url, headers={"Authorization": f"Bearer {self.token}"}, body=body, timeout=60)
        if r.status not in ok:
            msg = ""
            try:
                d = r.json()
                msg = d.get("error") if isinstance(d, dict) else ""
                if isinstance(msg, dict):
                    msg = msg.get("message", "")
            except ValueError:
                msg = r.text[:200]
            raise GovError(r.status, poclib.scrub(str(msg)))
        if not r.body:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    # -- virtual keys
    def list_keys(self, **filters) -> list[dict]:
        # Never infer the end from a "short" page: Bifrost caps pages at 100 whatever limit is asked, and stopping
        # on len(items) < limit read 100 of 5,791 keys while every caller reported ok (found live, 2026-12-02).
        out, offset, total = [], 0, None
        while True:
            doc = self.call("GET", "/api/governance/virtual-keys", {**filters, "limit": self.page, "offset": offset})
            items = _items(doc, "virtual_keys", "data")
            if isinstance(doc, dict) and isinstance(doc.get("total_count"), int):
                total = doc["total_count"]
            out.extend(items)
            offset += len(items)
            if not items or (total is not None and offset >= total):
                break
        if total is not None and len(out) < total:
            raise GovError(0, f"partial key list: read {len(out)} of {total}")   # callers act on this list: fail safe
        return out

    def keys_by_owner(self, sub: str) -> list[dict]:
        keys = self.list_keys(metadata_owner_sub=sub)
        # do not trust the server-side filter (spelling UNVERIFIED): re-check locally
        return [k for k in keys if identity(k).get("owner_sub") == sub]

    def get_key(self, key_id: str) -> dict:
        return _one(self.call("GET", f"/api/governance/virtual-keys/{key_id}"), "virtual_key")

    def create_key(self, body: dict) -> dict:
        return _one(self.call("POST", "/api/governance/virtual-keys", body=body), "virtual_key")

    def update_key(self, key_id: str, body: dict):
        return self.call("PUT", f"/api/governance/virtual-keys/{key_id}", body=body)

    def delete_key(self, key_id: str):
        return self.call("DELETE", f"/api/governance/virtual-keys/{key_id}")

    # -- teams
    def list_teams(self) -> list[dict]:
        return _items(self.call("GET", "/api/governance/teams"), "teams", "data")

    def create_team(self, body: dict) -> dict:
        return _one(self.call("POST", "/api/governance/teams", body=body), "team")

    def update_team(self, team_id: str, body: dict):
        return self.call("PUT", f"/api/governance/teams/{team_id}", body=body)

    def delete_team(self, team_id: str):
        return self.call("DELETE", f"/api/governance/teams/{team_id}")


# ---------------------------------------------------------------- normalisers

def metadata(vk: dict) -> dict:
    md = vk.get("metadata")
    if isinstance(md, str):
        try:
            md = json.loads(md)
        except ValueError:
            md = {}
    return md if isinstance(md, dict) else {}


def key_name(team: str, tier: str, sub: str, label: str) -> str:
    return f"{KEY_PREFIX}:{team}:{tier}:{sub}:{label}"


def identity(vk: dict) -> dict:
    """owner_sub/team/tier/label from metadata, falling back to the structured key name."""
    md = metadata(vk)
    out = {k: md.get(k) for k in ("owner_sub", "team", "tier", "label") if md.get(k)}
    parts = str(vk.get("name", "")).split(":")
    if len(parts) == 5 and parts[0] == KEY_PREFIX:
        for k, v in zip(("team", "tier", "owner_sub", "label"), parts[1:]):
            out.setdefault(k, v)
    return out


def is_managed(vk: dict) -> bool:
    i = identity(vk)
    return bool(i.get("owner_sub") and i.get("team") and i.get("tier"))


def is_active(vk: dict) -> bool:
    return vk.get("is_active", True) is not False


def budgets(obj: dict) -> list[dict]:
    b = obj.get("budgets")
    if isinstance(b, list):
        return [x for x in b if isinstance(x, dict)]
    if isinstance(obj.get("budget"), dict):
        return [obj["budget"]]
    return []


def rate_limit(obj: dict) -> dict:
    rl = obj.get("rate_limit")
    return rl if isinstance(rl, dict) else {}


def allows_all_keys(pc: dict) -> bool:
    """A provider config may use every provider key. Without this a virtual key is deny-all for that provider
    ("no keys found for provider", found live; Phase A: empty key_ids = deny all). Bifrost stores key_ids ["*"] as
    allow_all_keys=true."""
    return pc.get("allow_all_keys") is True or "*" in (pc.get("key_ids") or [])


def provider_models(vk: dict) -> dict[str, list[str]]:
    out = {}
    for pc in vk.get("provider_configs") or []:
        if not isinstance(pc, dict):
            continue
        am = pc.get("allowed_models")
        if isinstance(am, str):
            try:
                am = json.loads(am)
            except ValueError:
                am = []
        if am:
            out[pc.get("provider")] = sorted(am)
    return out


def team_id(vk: dict):
    t = vk.get("team_id")
    if t is None and isinstance(vk.get("team"), dict):
        t = vk["team"].get("id")
    return t or None
