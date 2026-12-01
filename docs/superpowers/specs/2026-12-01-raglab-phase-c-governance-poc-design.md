# raglab Phase C: gateway governance and observability proof of concept

Date: 2026-12-01 · Status: **rev 3** (research + devil's advocate + prompt-retention requirement; triage in §9)
Research: `docs/research/2026-12-01-bifrost-governance-observability-research.md`,
`docs/research/2026-11-29-bifrost-gateway-research.md`, live tests `docs/research/2026-11-29-bifrost-live-tests.md`.

## 1. Why, and what is being tested

The Project must choose how Bifrost is operated for ~7,000-10,000+ users holding several keys each (chat portal,
OpenCode, Cline, scripts): ~20,000-50,000 virtual keys, constant joiners/movers/leavers, and **full prompt and response
retention**.

| Option | Shape |
|---|---|
| A | every key through Jira → GitLab pipeline → Bifrost API; Grafana on Bifrost's Postgres behind Keycloak |
| B | Bifrost Enterprise as the portal: Keycloak SSO, RBAC, user self-service, SCIM deprovisioning |
| C-OSS | self-service keys bound to Keycloak identity, inside **policy-as-code** reconciled into open-source Bifrost; exceptions Jira → MR; automatic revocation; Prometheus for ops, team-isolated Grafana for usage. The Project would own 3-4 small services (broker, reconciler, revoker, admin proxy) |
| C-Ent | the same policy-as-code idea on Bifrost Enterprise: policy reconciled into Enterprise teams/access profiles, SCIM for leavers, Enterprise portal for self-service |

**Goal: test whether C-OSS works at the Project's scale, and find what would disqualify it** (in which case C-Ent is
the likely answer). Thresholds (§6) are written before anything runs. Enterprise is not tested (no licence; the trial
is held in reserve and recommended for a one-day smoke of the contested claims, §8).

## 2. Scope

In: throwaway Keycloak realm, two-replica Bifrost-poc on Postgres (separate config and log databases), admin-API
proxy, policy file + reconciler, key broker, revoker, Jira→MR exception flow, a mock upstream for load, Prometheus +
Grafana with team isolation, prompt-retention sizing and content access control, the real Postgres schema, a scale
test with production-shaped data.
Out (documented, not built): LDAP/AD federation (test at the Project against their directory), Bifrost upgrade/migration
behaviour, NIM/GPU metrics: scraping via the NIMService ServiceMonitor, model/version labels, retention and long-term storage (next GPU session; page 12), Elastic/Kibana and Neo4j (notes), production HA of Postgres/Keycloak.

## 3. Architecture (namespace `raglab-poc`, Phase A lab cluster)

```
users ─token─▶ Keycloak (realm poc: users with pinned IDs; groups team-a/team-b/team-c; short token lifespan)
                 ▲ admin API (paged user list)                         ▲ OIDC (humans) / JWT (tests, aud pinned)
broker ──┐       │                                                      │
reconciler ├─▶ admin-API proxy ──▶ Bifrost-poc ×2 replicas ──▶ mock upstream (load) / NVIDIA hosted (one real chat)
revoker ──┘   (only holder of the        │  config DB: bifrost_config   logs DB: bifrost_logs (content ON)
              admin credential;          ▼
              per-caller allow-lists;  Postgres 16 ◀── Grafana: one org per team, per-team DB role on a
              strips key values)                      content-free security_barrier view; Main Org empty
Prometheus ◀── proxy (/metrics)       jira_to_mr.py: webhook JSON → PR on policy.yaml (CI verifies ticket)
```

### Components and their rules
- **Bifrost-poc, 2 replicas**, `config.json` with providers only (no `governance.virtual_keys`). Inference reachable on
  `/v1` only; `/api` and `/metrics` only from the admin proxy (NetworkPolicy). Content logging **on** (retention
  requirement) into a **separate logs database**.
- **Admin-API proxy** (the mitigation for "the admin API returns every key in cleartext"): the only holder of the admin
  credential; per-caller tokens with method+path allow-lists (broker: create key, read keys by its owner subject,
  delete own; revoker: list, set `is_active`; reconciler: teams/customers + update keys; Prometheus: `/metrics`); strips
  `value` from every response except a key-create response.
- **Reconciler:** level-triggered full sweep every loop with **compare-and-skip**; updates only changed fields, carries
  existing provider-config ids, never rewrites budget usage; stamps `policy_version` in key metadata; disables a
  team's keys before deleting a team; resumes after a crash.
- **Broker:** validates Keycloak tokens (issuer, audience, signature, expiry; `sub` present); checks the user is still
  enabled (introspection) before creating; maps groups → team → tier; refuses what the tier does not allow; per-user key
  cap enforced with a per-subject lock; label `[a-z0-9-]{1,32}`; mandatory `expires_at` (90 days); returns the value once;
  `GET /usage` returns the caller's own usage only.
- **Revoker:** each cycle pages all realm users once and diffs against key owners; acts on disabled, deleted and
  **moved** users (team changed: key disabled, user re-issues); distinguishes brute-force lockout from admin disable;
  **fails safe**: any Keycloak error means no action; circuit breaker refuses to revoke more than 1% of keys per cycle
  or act if more than 5% of owners are unknown; exposes a heartbeat metric.
- **Exceptions:** `jira_to_mr.py` builds the change by YAML round-trip and `subprocess` argv lists (no string
  templating); CI verifies against a Jira fixture that the ticket is Approved and names the same team, and that the
  edit stays inside that team's block and below ceilings.
- **Grafana:** OIDC login for humans (tested by a scripted authorisation-code login) and JWT for API tests (audience
  pinned); `auto_assign_org` off, Main Org has no data sources; one org per team via `org_mapping`; each team's data
  source uses a per-team Postgres role (`statement_timeout`, connection limit, no TEMP) that can read only a
  content-free view of its team's usage. No join to the governance tables (they hold key values).
- **Prometheus:** keeps the raw series (no `labeldrop`, which corrupts counters); the test measures cardinality and
  checks counter correctness; the aggregation needed at scale (stream aggregation before storage) is documented, not
  built.
- **Secrets:** SOPS file `lab/secrets/poc.sops.yaml`, every Secret `namespace: raglab-poc`, names prefixed `poc-`
  (CI-checked). Keycloak realm import pins user IDs. No revision annotations on Postgres/Keycloak pods. A hand-applied
  ResourceQuota caps the namespace; every pod has limits.

## 4. Tests

| # | Claim | Positive | Negative / correctness |
|---|---|---|---|
| T1 | Policy reaches Bifrost | apply policy → teams, budgets, limits, allowed models read back | — |
| T2 | Drift corrected without collateral | hand-edit a team budget → restored in one loop | **budget and rate-limit usage unchanged** across a reconcile and a policy change (read from API and DB) |
| T3 | API keys survive restarts | restart both Bifrost pods → user keys still work | — |
| T4 | Self-service inside policy | team-a user creates a key; chat works on an allowed model | disallowed model refused; tier the user lacks refused; key cap holds under 20 parallel creates; bad label refused |
| T5 | Identity binding | owner = Keycloak subject; user lists only own keys | other user's keys invisible; forged, expired, wrong-issuer and **wrong-audience** tokens rejected; disabled user cannot create |
| T6 | Offboarding | — | disabled user's key fails within the threshold **on both replicas**; deleted user likewise; brute-force lockout does **not** revoke; Keycloak unreachable → zero revocations; circuit breaker trips on a mass-unknown event |
| T7 | Movers | — | user moved team-a → team-b: old keys disabled; new key gets team-b policy |
| T8 | Exceptions via approval | approved fixture ticket → PR → CI green → merge → team can use the model, **with no pod restart** (same pod UIDs) | forged ticket, cross-team edit, value above ceiling, injection payload all fail CI |
| T9 | Team deletion | — | removing a team disables its keys first; no key left with no team |
| T10 | Team-isolated usage | team-a user (OIDC login) sees team-a usage | cannot read team-b data via dashboards, the query API, or SQL on its own data source; no-team user and two-team user land correctly; Main Org has nothing; removed-from-group user loses access within the session-refresh threshold; a heavy query is cut off by `statement_timeout` |
| T11 | Prompt retention | content stored in the logs DB; bytes per request measured for a chat request and a 40k-token agentic-style request | team data-source role cannot read content columns; proxy/broker responses and pod logs contain no `sk-bf-` values |
| T12 | Admin credential containment | create through broker returns the key once | broker list/usage, reconciler, revoker responses contain zero key values; revoker token cannot create; inference users cannot reach `/api` or `/metrics` |
| T13 | Ops metrics | Prometheus scrapes via the proxy; **a Bifrost pod restart mid-window: stored `increase()` stays correct across the counter reset** (the principle behind keeping NIM metrics, which reset on pod restart or model change) | `sum(increase(requests[10m]))` matches log rows ±2%; duplicate-sample counter 0; series count and `/metrics` bytes at 200 vs 2,000 active keys |
| T14 | Two replicas | — | key disabled via one path stops working on **each** pod (requests sent to each pod directly); budget/limit counting compared across pods |
| T15 | Scale | 2,000 and 10,000 keys created; policy change converges across all (time, inference p95 during the sweep); revoker cycle time; list time at 2k/10k; logs at 1M and 3M rows (lab disk: 5.7 GB free) with production-shaped cardinality: matview refresh time, team query time, DB size; Bifrost memory | — |
| T16 | Personal usage | user reads own usage from the broker | user A cannot read user B's |
| T17 | Schema | real table list, columns, indexes dumped from both databases | — |

## 5. Load and upstream

A mock OpenAI-compatible upstream (fixed latency, token counts, a pricing override so cost is non-zero) serves all
load, scale and cardinality tests. The real NVIDIA key is used for one chat in T4 only, so Phase A's smoke rate budget
is not consumed.

## 6. Thresholds (decide C-OSS; set before running)

| Measure | Pass | Disqualifying for C-OSS |
|---|---|---|
| Revocation, Keycloak disable → key fails on every replica | ≤ 5 min | keys keep working on another replica until restart (T14) |
| Budget usage preserved across reconciles | exactly preserved | any reset |
| Policy change across 50k keys (extrapolated from 2k/10k) | ≤ 15 min, inference p95 regression ≤ 10% | > 60 min |
| Matview refresh at projected 1-year volume (extrapolated) | ≤ half the refresh interval | exceeds the interval |
| Key values outside the create response | 0 | any |
| Team isolation negatives | all pass | any cross-team read |

## 7. Constraints

Phase A wiring (manifests `lab/poc/`, an Argo app in `lab/argocd/apps/`, project `raglab`); the hand-applied project,
namespaces and ResourceQuota changes are recorded with their SHA and removed after the PoC. Only already-allowed
namespace-scoped kinds. 8 GiB lab VM (README updated). Tests run as in-cluster Jobs; results distilled into
`docs/raglab-phase-c-findings.md`. Never touches the owner's real Keycloak, the homelab cluster, or Phase A's gateways.

## 8. Deliverables

1. Working PoC (`lab/poc/`) with tests, merged with green CI; live run against §6.
2. `docs/raglab-phase-c-findings.md`: every test result, measurements, schema, prompt-retention sizing.
3. Ticket page **11, Bifrost operating model evaluation**: A, B, C-OSS, C-Ent scored on scale, chain of custody,
   offboarding, drift, HA, prompt-retention handling, operations (including the services the Project would own),
   user experience, licence dependency, sovereignty; what Enterprise adds; the recommended one-day Enterprise trial
   smoke (SCIM disable → keys removed and how fast; access-profile propagation; key-reveal permission).
4. Ticket page **12, Dashboards, observability and retention**: ops vs usage tiers, Grafana isolation, metric sources
   (Bifrost, NIM/vLLM, DCGM), Prometheus cardinality and aggregation, prompt-retention storage/access/retention,
   Elastic/Kibana later, Neo4j note.
5. Briefing updated.

## 9. Review triage (rev 2 → rev 3)

Devil's advocate (Opus): 3 Critical, 13 Important, 7 Minor; none phantom (each grounded in the research or lab files).
Adopted: C1 two replicas + C-Ent option (T14, §1); C2 usage-preservation test + compare-and-skip (T2); C3 no `labeldrop`,
correctness check (T13); I1 owned services priced, Enterprise trial smoke recommended (§8); I2/I3 admin-API proxy and
`/v1`-only inference (T12); I4 revoker redesign (T6); I5 lockout vs disable (T6), LDAP federation **deferred** to the
Project's directory (documented); I6 movers (T7); I7 level-triggered, `policy_version`, no-restart assertion, crash
resume, p95 during sweep (T8, T15); I8 team deletion (T9); I9 Grafana: Main Org empty, OIDC path, aud pinned, session
staleness, statement limits, no governance joins (T10), upgrade behaviour deferred; I10 production-shaped scale (T15);
I11 lab safety (§3, §7); I12 verified tickets and injection safety (T8); I13 thresholds (§6) and reworded goal (§1);
M1-M7 adopted (broker enabled check, 90-day expiry + revoker heartbeat, per-subject lock, audience test, label rule,
quota/limits/README, mock upstream).
Owner requirement added: full prompt retention (T11, separate logs DB, content access control, sizing).

Owner input (2026-12-01): the Project's NIM metrics are not stored and are lost on pod restart or model change. Cause: nothing scrapes and stores them (NIM `/v1/metrics` is in-memory by design). Answer: Prometheus scraping via the NIMService ServiceMonitor, model/version labels, retention + optional long-term store; principle tested in T13, NIM-specific on the next GPU session.
