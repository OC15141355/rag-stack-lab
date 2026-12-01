import json
import urllib.parse

import dbsetup
import grafana_setup as gs
import mock_upstream as mu
import poclib

CONTENT = {"input_history", "responses_input_history", "output_message", "responses_output", "raw_request",
           "raw_response", "content_summary", "params", "tools", "tool_calls", "embedding_input", "metadata",
           "error_details"}


def test_mock_token_counts():
    out = mu.completion({"model": "m", "messages": [{"role": "user", "content": "x" * 400}], "max_tokens": 4}, 16)
    assert out["usage"] == {"prompt_tokens": 100, "completion_tokens": 4, "total_tokens": 104}
    assert mu.Handler.sse(out).endswith(b"data: [DONE]\n\n")


def test_team_view_content_free_and_filtered():
    mv = {c: "text" for c in dbsetup.SAFE_COLUMNS} | {c: "text" for c in CONTENT}
    sql, src = dbsetup.team_view_sql("team-a", "abc'1", mv, {"timestamp": "ts"})
    assert src == "mv_logs_hourly" and "security_barrier" in sql and "team_id = 'abc''1'" in sql
    assert not any(f'"{c}"' in sql for c in CONTENT)
    sql, _ = dbsetup.team_view_sql("team-a", None, mv, {})
    assert sql.endswith("WHERE false")


def test_team_view_fallback_on_logs():
    logs = {c: "text" for c in ["provider", "model", "status", "virtual_key_id", "timestamp"]} | {c: "t" for c in CONTENT}
    sql, src = dbsetup.team_view_sql("team-b", "id", {}, logs)
    assert src == "logs" and "FROM public.logs" in sql and not any(f'"{c}"' in sql for c in CONTENT)


def test_usage_by_key_content_free():
    sql = dbsetup.usage_by_key_sql({c: "t" for c in dbsetup.LOG_COLUMNS} | {c: "t" for c in CONTENT})
    assert not any(f'"{c}"' in sql for c in CONTENT) and "security_barrier" in sql


class FakeGrafana:
    def __init__(self):
        self.orgs = {"Main Org.": 1}
        self.ds = {1: {"leftover": {"uid": "leftover"}}}
        self.dash = {}

    def __call__(self, method, url, headers=None, body=None, timeout=None):
        u = urllib.parse.urlsplit(url).path
        org = int((headers or {}).get("X-Grafana-Org-Id", 1))
        doc = json.loads(body) if isinstance(body, (bytes, str)) and body else body
        r = lambda s, o=None: poclib.HttpResponse(s, {}, json.dumps(o).encode() if o is not None else b"")
        if u.startswith("/api/orgs/name/"):
            n = u.rsplit("/", 1)[1]
            return r(200, {"id": self.orgs[n]}) if n in self.orgs else r(404, {})
        if u == "/api/orgs" and method == "POST":
            self.orgs[doc["name"]] = max(self.orgs.values()) + 1
            return r(200, {"orgId": self.orgs[doc["name"]]})
        if u.startswith("/api/datasources/uid/"):
            uid = u.rsplit("/", 1)[1]
            if method == "GET":
                return r(200, self.ds.get(org, {})[uid]) if uid in self.ds.get(org, {}) else r(404, {})
            if method == "PUT":
                self.ds[org][uid] = doc
                return r(200, {})
            if method == "DELETE":
                del self.ds[org][uid]
                return r(200, {})
        if u == "/api/datasources":
            if method == "POST":
                self.ds.setdefault(org, {})[doc["uid"]] = doc
                return r(200, {})
            return r(200, list(self.ds.get(org, {}).values()))
        if u == "/api/dashboards/db":
            self.dash[(org, doc["dashboard"]["uid"])] = doc["dashboard"]
            return r(200, {})
        return r(404, {})


def test_grafana_setup_org_per_team_and_empty_main_org():
    f = FakeGrafana()
    g = gs.Grafana("http://g", "admin", "pw", http=f)
    teams = ["team-a", "team-b"]
    st = gs.run_once(g, teams, {t: "pw-" + t for t in teams}, "poc-postgres", "http://prom:9090")
    assert st["ready"] and set(st["orgs"]) == {"team-a", "team-b", "ops"}
    assert f.ds[1] == {}
    a = st["orgs"]["team-a"]
    assert f.ds[a]["usage-team-a"]["user"] == "grafana_team_a" and "usage-team-b" not in f.ds[a]
    assert f.ds[a]["usage-team-a"]["jsonData"]["timeout"] == 30   # M4: Grafana-side query timeout (UNVERIFIED key)
    sqls = json.dumps(f.dash[(a, "usage-team-a")])
    assert "poc_usage.team_a_usage" in sqls and "team_b" not in sqls
    assert gs.run_once(g, teams, {t: "pw" for t in teams}, "h", "p")["orgs"] == st["orgs"]   # idempotent
