"""Grafana side-car: orgs, data sources and dashboards through the HTTP API (idempotent loop, stdlib only).

OSS Grafana cannot provision orgs from files, and data-source provisioning into a missing org fails, so this
creates one org per team plus an `ops` org, then per org:
  team-x : data source `usage` = Postgres role grafana_team_x (it can only SELECT poc_usage.team_x_usage)
           + a "Team usage" dashboard over that view
  ops    : data source `prometheus` + an "Gateway operations" dashboard
Main Org (id 1) is kept empty of data sources (any found are deleted).
"""
from __future__ import annotations

import json
import time

import poclib

STATUS = {"ready": False, "orgs": {}, "error": None, "last_run": None}


def team_dashboard(team: str, view: str) -> dict:
    def sql_panel(pid, title, sql, kind="timeseries", x=0, y=0, w=12):
        return {"id": pid, "type": kind, "title": title, "gridPos": {"x": x, "y": y, "w": w, "h": 8},
                "datasource": {"type": "grafana-postgresql-datasource", "uid": f"usage-{team}"},
                "targets": [{"refId": "A", "rawQuery": True, "editorMode": "code", "rawSql": sql,
                             "format": "time_series" if kind == "timeseries" else "table"}]}
    tcol = "hour"
    return {"uid": f"usage-{team}", "title": f"Team usage ({team})", "tags": ["poc", "usage"], "schemaVersion": 39,
            "time": {"from": "now-7d", "to": "now"},
            "panels": [
                sql_panel(1, "Requests per hour by model",
                          f"SELECT {tcol} AS time, model AS metric, sum(count) AS value FROM {view} "
                          f"WHERE $__timeFilter({tcol}) GROUP BY 1, 2 ORDER BY 1"),
                sql_panel(2, "Cost (USD) per hour by model",
                          f"SELECT {tcol} AS time, model AS metric, sum(total_cost) AS value FROM {view} "
                          f"WHERE $__timeFilter({tcol}) GROUP BY 1, 2 ORDER BY 1", x=12),
                sql_panel(3, "Tokens and cost by key (period)",
                          f"SELECT virtual_key_id, model, sum(count) AS requests, sum(total_tokens) AS tokens, "
                          f"sum(total_cost) AS cost_usd FROM {view} WHERE $__timeFilter({tcol}) "
                          f"GROUP BY 1, 2 ORDER BY cost_usd DESC LIMIT 50", kind="table", y=8, w=24),
            ]}


def ops_dashboard() -> dict:
    def prom(pid, title, expr, x=0, y=0, w=12, unit=None):
        p = {"id": pid, "type": "timeseries", "title": title, "gridPos": {"x": x, "y": y, "w": w, "h": 8},
             "datasource": {"type": "prometheus", "uid": "prom-ops"},
             "targets": [{"refId": "A", "expr": expr, "legendFormat": "__auto"}]}
        if unit:
            p["fieldConfig"] = {"defaults": {"unit": unit}, "overrides": []}
        return p
    return {"uid": "gateway-ops", "title": "Gateway operations (PoC)", "tags": ["poc", "ops"], "schemaVersion": 39,
            "time": {"from": "now-6h", "to": "now"},
            "panels": [
                prom(1, "Requests/s by pod", 'sum by (instance) (rate(bifrost_upstream_requests_total[5m]))'),
                prom(2, "Errors/s by type", 'sum by (error_type) (rate(bifrost_error_requests_total[5m]))', x=12),
                prom(3, "Upstream latency p95", 'histogram_quantile(0.95, sum by (le) '
                     '(rate(bifrost_upstream_latency_seconds_bucket[5m])))', y=8, unit="s"),
                prom(4, "Active series (scrape)", 'scrape_series_added{job="bifrost"} or scrape_samples_scraped{job="bifrost"}',
                     x=12, y=8),
                prom(5, "Revoker heartbeat age", 'time() - revoker_last_success_timestamp_seconds', y=16, unit="s"),
                prom(6, "Reconciler last sweep (s)", 'reconciler_last_sweep_seconds', x=12, y=16, unit="s"),
                prom(7, "Proxy decisions/s", 'sum by (caller, decision) (rate(proxy_requests_total[5m]))', y=24, w=24),
            ]}


class Grafana:
    def __init__(self, base: str, user: str, password: str, http=poclib.http):
        self.base, self.auth, self.http = base.rstrip("/"), poclib.basic(user, password), http

    def call(self, method, path, org=None, body=None, ok=(200,)):
        h = {"Authorization": self.auth}
        if org:
            h["X-Grafana-Org-Id"] = str(org)
        r = self.http(method, self.base + path, headers=h, body=body, timeout=15)
        if r.status not in ok:
            raise OSError(f"{method} {path} -> {r.status}")
        return r.json() if r.body else None

    def ensure_org(self, name: str) -> int:
        r = self.http("GET", f"{self.base}/api/orgs/name/{name}", headers={"Authorization": self.auth}, timeout=15)
        if r.status == 200:
            return r.json()["id"]
        return self.call("POST", "/api/orgs", body={"name": name})["orgId"]

    def ensure_datasource(self, org: int, ds: dict):
        r = self.http("GET", f"{self.base}/api/datasources/uid/{ds['uid']}",
                      headers={"Authorization": self.auth, "X-Grafana-Org-Id": str(org)}, timeout=15)
        if r.status == 200:
            self.call("PUT", f"/api/datasources/uid/{ds['uid']}", org=org, body=ds)
        else:
            self.call("POST", "/api/datasources", org=org, body=ds)

    def ensure_dashboard(self, org: int, dash: dict):
        self.call("POST", "/api/dashboards/db", org=org, body={"dashboard": dash, "overwrite": True})

    def empty_main_org(self) -> int:
        removed = 0
        for ds in self.call("GET", "/api/datasources", org=1) or []:
            self.call("DELETE", f"/api/datasources/uid/{ds['uid']}", org=1)
            removed += 1
        return removed


def run_once(g: Grafana, teams: list[str], passwords: dict[str, str], pg_host: str, prom_url: str) -> dict:
    orgs = {}
    for team in teams:
        org = g.ensure_org(team)
        orgs[team] = org
        g.ensure_datasource(org, {
            "uid": f"usage-{team}", "name": "usage", "type": "grafana-postgresql-datasource", "access": "proxy",
            "url": f"{pg_host}:5432", "user": "grafana_" + team.replace("-", "_"), "isDefault": True,
            "jsonData": {"database": "bifrost_logs", "sslmode": "disable", "postgresVersion": 1600,
                         "maxOpenConns": 2, "maxIdleConns": 1, "connMaxLifetime": 300,
                         # Grafana-side cap: the role's statement_timeout is only a default that a team user can
                         # override with SET in the same query (finding M4). Key name UNVERIFIED for Grafana 12.
                         "timeout": 30},
            "secureJsonData": {"password": passwords[team]}})
        g.ensure_dashboard(org, team_dashboard(team, "poc_usage." + team.replace("-", "_") + "_usage"))
    ops = g.ensure_org("ops")
    orgs["ops"] = ops
    g.ensure_datasource(ops, {"uid": "prom-ops", "name": "prometheus", "type": "prometheus", "access": "proxy",
                              "url": prom_url, "isDefault": True, "jsonData": {"httpMethod": "POST"}})
    g.ensure_dashboard(ops, ops_dashboard())
    removed = g.empty_main_org()
    STATUS.update(ready=True, orgs=orgs, main_org_datasources_removed=removed, error=None, last_run=time.time())
    return STATUS


class Handler(poclib.JsonHandler):
    def route(self, method, path, query, body):
        if path == "/status":
            return 200, STATUS, "application/json"
        return 404, {"error": "not found"}, "application/json"


def main():
    teams = [t for t in poclib.env("POC_TEAMS", "team-a,team-b,team-c").split(",") if t]
    passwords = {t: poclib.env("POC_DB_PASSWORD_" + t.replace("-", "_").upper(), required=True) for t in teams}
    g = Grafana(poclib.env("POC_GRAFANA_URL", "http://127.0.0.1:3000"), poclib.env("GF_SECURITY_ADMIN_USER", required=True),
                poclib.env("GF_SECURITY_ADMIN_PASSWORD", required=True))
    poclib.serve(Handler, int(poclib.env("PORT", "8081")))
    while True:
        try:
            run_once(g, teams, passwords, poclib.env("POC_PG_HOST", "poc-postgres"),
                     poclib.env("POC_PROMETHEUS_URL", "http://poc-prometheus:9090"))
            poclib.log("grafana_setup_run", orgs=json.dumps(STATUS["orgs"]))
            time.sleep(float(poclib.env("POC_GRAFANA_SETUP_INTERVAL", "120")))
        except (OSError, KeyError, ValueError) as e:
            STATUS.update(error=str(e)[:200], last_run=time.time())
            poclib.log("grafana_setup_failed", error=str(e)[:200])
            time.sleep(10)


if __name__ == "__main__":
    main()
