"""Keeps the content-free usage views and grants in place (stdlib only; idempotent loop).

Bifrost creates `logs` and `mv_logs_hourly` itself on first start, so the views cannot be created by the
Postgres init script. Every POC_DBSETUP_INTERVAL seconds this:
  - reads team name -> id from bifrost_config.governance_teams (ids are server-assigned);
  - (re)creates poc_usage.team_<x>_usage WITH (security_barrier) over mv_logs_hourly (falling back to an
    aggregate over logs if the matview does not exist), filtered by that team's id, with an allow-list of
    content-free columns only, and grants SELECT on it to grafana_team_<x> only;
  - (re)creates poc_usage.usage_by_key (content-free projection of logs) for the broker role.
Roles, passwords, connection limits, statement_timeout and the TEMP/CONNECT revokes come from the init script.
"""
from __future__ import annotations

import hashlib
import threading
import time

import poclib
from poclib import quote_ident as qi, quote_literal as ql

SAFE_COLUMNS = ["hour", "bucket", "timestamp", "provider", "model", "status", "object_type", "virtual_key_id",
                "team_id", "alias", "canonical_model_name", "count", "success_count", "error_count",
                "cancelled_count", "avg_latency", "p90_latency", "p95_latency", "p99_latency", "total_prompt_tokens",
                "total_completion_tokens", "total_tokens", "total_cached_read_tokens", "total_cost",
                "total_input_cost", "total_output_cost"]
LOG_COLUMNS = ["virtual_key_id", "provider", "model", "status", "prompt_tokens", "completion_tokens",
               "total_tokens", "cost", "latency"]
STATUS = {"ready": False, "teams": {}, "last_run": None, "error": None, "source": None}


def team_role(team: str) -> str:
    return "grafana_" + team.replace("-", "_")


def team_view(team: str) -> str:
    return "poc_usage." + team.replace("-", "_") + "_usage"


def columns(c: poclib.PgConn, rel: str) -> dict[str, str]:
    _, rows = c.query("SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                      "JOIN pg_class k ON k.oid = a.attrelid JOIN pg_namespace n ON n.oid = k.relnamespace "
                      "WHERE n.nspname = 'public' AND k.relname = $1 AND a.attnum > 0 AND NOT a.attisdropped", [rel])
    return {r[0]: r[1] for r in rows}


def team_view_sql(team: str, team_id: str | None, mv_cols: dict[str, str], log_cols: dict[str, str]) -> tuple[str, str]:
    where = f"team_id = {ql(team_id)}" if team_id else "false"
    if mv_cols:
        cols = [c for c in SAFE_COLUMNS if c in mv_cols]
        sel = ", ".join(qi(c) for c in cols)
        return (f"CREATE VIEW {team_view(team)} WITH (security_barrier = true) AS "
                f"SELECT {sel} FROM public.mv_logs_hourly WHERE {where}"), "mv_logs_hourly"
    keep = [c for c in ("provider", "model", "status", "virtual_key_id") if c in log_cols]
    sel = ", ".join(qi(c) for c in keep)
    return (f"CREATE VIEW {team_view(team)} WITH (security_barrier = true) AS "
            f"SELECT date_trunc('hour', \"timestamp\") AS hour, {sel}, count(*) AS count, "
            f"sum(total_tokens) AS total_tokens, sum(cost) AS total_cost FROM public.logs WHERE {where} "
            f"GROUP BY 1, {', '.join(str(i + 2) for i in range(len(keep)))}"), "logs"


def usage_by_key_sql(log_cols: dict[str, str]) -> str:
    keep = [c for c in LOG_COLUMNS if c in log_cols]
    return ("CREATE VIEW poc_usage.usage_by_key WITH (security_barrier = true) AS SELECT "
            + ", ".join(qi(c) for c in keep) + ", \"timestamp\" AS ts FROM public.logs")


def ensure_view(c: poclib.PgConn, name: str, create_sql: str, grantee: str) -> bool:
    """Drop+create (CREATE OR REPLACE cannot change a column list) only when the definition changed; the
    definition hash is kept in the view comment. Grants are re-applied every run. Returns True if recreated."""
    digest = hashlib.sha256(create_sql.encode()).hexdigest()[:16]
    current = c.scalar("SELECT obj_description(to_regclass($1), 'pg_class')", [name])
    changed = current != digest
    c.query("BEGIN")
    try:
        if changed:
            c.query(f"DROP VIEW IF EXISTS {name}")
            c.query(create_sql)
            c.query(f"COMMENT ON VIEW {name} IS {ql(digest)}")
        c.query(f"REVOKE ALL ON {name} FROM PUBLIC")
        c.query(f"GRANT SELECT ON {name} TO {qi(grantee)}")
        c.query("COMMIT")
    except poclib.PgError:
        c.query("ROLLBACK")
        raise
    return changed


def run_once(connect, teams: list[str]) -> dict:
    cfg = connect("bifrost_config")
    try:
        if cfg.scalar("SELECT to_regclass('public.governance_teams') IS NOT NULL"):
            _, rows = cfg.query("SELECT name, id FROM governance_teams")
            ids = {r[0]: r[1] for r in rows}
        else:
            ids = {}
    finally:
        cfg.close()
    c = connect("bifrost_logs")
    try:
        log_cols = columns(c, "logs")
        if not log_cols:
            STATUS.update(ready=False, error="logs table not created yet (Bifrost not started?)")
            return STATUS
        mv_cols = columns(c, "mv_logs_hourly")
        c.query("CREATE SCHEMA IF NOT EXISTS poc_usage")
        c.query("REVOKE ALL ON SCHEMA poc_usage FROM PUBLIC")
        source = None
        for team in teams:
            sql, source = team_view_sql(team, ids.get(team), mv_cols, log_cols)
            c.query(f"GRANT USAGE ON SCHEMA poc_usage TO {qi(team_role(team))}")
            ensure_view(c, team_view(team), sql, team_role(team))
        c.query("GRANT USAGE ON SCHEMA poc_usage TO poc_broker")
        ensure_view(c, "poc_usage.usage_by_key", usage_by_key_sql(log_cols), "poc_broker")
        STATUS.update(ready=all(t in ids for t in teams), teams={t: ids.get(t) for t in teams}, source=source,
                      error=None, last_run=time.time())
        return STATUS
    finally:
        c.close()


class Handler(poclib.JsonHandler):
    def route(self, method, path, query, body):
        if path == "/healthz":
            return 200, {"status": "ok"}, "application/json"
        if path == "/status":
            return 200, STATUS, "application/json"
        return 404, {"error": "not found"}, "application/json"


def main():
    host = poclib.env("POC_PG_HOST", "poc-postgres")
    pw = poclib.env("POSTGRES_PASSWORD", required=True)
    teams = [t for t in poclib.env("POC_TEAMS", "team-a,team-b,team-c").split(",") if t]
    poclib.serve(Handler, int(poclib.env("PORT", "8080")))
    interval = float(poclib.env("POC_DBSETUP_INTERVAL", "30"))
    while True:
        try:
            st = run_once(lambda db: poclib.PgConn(host, 5432, "postgres", pw, db, timeout=30), teams)
            poclib.log("dbsetup_run", ready=st["ready"], source=st["source"], error=st["error"])
        except (OSError, poclib.PgError) as e:
            STATUS.update(error=str(e)[:200], last_run=time.time())
            poclib.log("dbsetup_failed", error=str(e)[:200])
        time.sleep(interval)


if __name__ == "__main__":
    threading.current_thread().name = "dbsetup"
    main()
