# raglab Phase C: gateway governance and observability proof of concept

Date: 2026-12-01 · Status: rev 2 (research folded in; pre-review) · Research: `docs/research/2026-12-01-bifrost-governance-observability-research.md`

## 1. Why

The Project must choose how Bifrost is operated for ~7,000-10,000+ users, each holding several keys (chat portal,
OpenCode, Cline, scripts): roughly 20,000-50,000 virtual keys with constant joiners, leavers and rotations.

- **Option A (owner's first idea):** every key through Jira → GitLab pipeline → Bifrost API; Grafana on Bifrost's
  Postgres behind Keycloak.
- **Option B (team's proposal):** Bifrost Enterprise as a portal: Keycloak SSO, fine-grained RBAC, users self-serve
  keys; Grafana as "another set of metrics".
- **Option C (hypothesis under test):** **self-service keys inside policy-as-code.** Users self-serve keys bound to
  their Keycloak identity; the *policy* (teams, tiers, allowed models, budgets, rate limits) lives in git and is applied
  to Bifrost by a reconciler; exceptions go Jira → merge request; leavers' keys are revoked automatically; Prometheus for
  operations, team-scoped usage in Grafana.

Goal: **prove option C works**, on open-source Bifrost, with live positive and negative tests, and measure the parts
that decide the evaluation (scale, isolation, revocation latency, drift correction). The Enterprise portal is not
tested (no licence; trial held in reserve); a small **key broker** stands in for it, driving the same governance API.

## 2. Scope

In: a throwaway Keycloak realm, a second Bifrost on Postgres, the policy file + reconciler, the key broker, the
revoker, the Jira→MR exception flow, Prometheus + Grafana with team isolation, the real Postgres schema, a scale test.
Out: the owner's real Keycloak (never touched), Bifrost Enterprise, NIM/GPU metrics (documented; verified on the next
GPU session), Elastic/Kibana and Neo4j (notes only), production HA.

## 3. Architecture (namespace `raglab-poc` on the Phase A lab cluster)

```
 test users ──token──▶ Keycloak (realm "poc": users, groups team-a / team-b, tiers via group attributes)
     │                      ▲  admin API (user enabled?)            ▲ OIDC / JWT
     ▼                      │                                       │
 key broker ──governance API──▶ Bifrost-poc ◀──reconciler── policy.yaml (git, via ConfigMap)
  (create/list/delete own keys;     │  ▲ config store + log store
   own usage)                       ▼  │
                                  Postgres ◀── Grafana (Keycloak SSO/JWT, team isolation) ◀── Prometheus ◀── Bifrost /metrics
 revoker ── polls Keycloak, disables/deletes keys of disabled users
 jira_to_mr.py (Mac/CI) ── Jira webhook JSON ─▶ branch + PR editing policy.yaml
```

- **Bifrost-poc** is a separate instance; the Phase A dev gateway is untouched. Providers (the NVIDIA-hosted models)
  come from `config.json`; **governance objects come only from the API** (reconciler: teams/customers/budgets/limits;
  broker: user keys). Whether `config.json` reconciliation leaves API-created objects alone is the first thing proven.
- **Ownership marker:** every object the reconciler owns is named or tagged `policy:`; every user key is named
  `u:<keycloak-sub>:<label>` (or carries the subject in a description/metadata field if Bifrost has one). The
  reconciler never touches user keys except to enforce their team's policy; the broker never touches policy objects.
- **Broker:** validates the caller's Keycloak access token (JWKS, issuer, audience), maps groups → team → tier, refuses
  anything the tier does not allow, enforces a per-user key cap, returns the key value once, never logs it.
- **Revoker:** every 30 s lists keys, extracts owner subjects, asks Keycloak whether each is enabled, and disables (then
  deletes after a grace period) keys of disabled or deleted users. Production option documented: Keycloak event
  listener for push-based revocation.
- **Exceptions:** `scripts/poc/jira_to_mr.py` turns a Jira-style webhook payload (`team`, `request: add-model|raise-budget`,
  `value`, `ticket`) into a branch and PR editing `policy.yaml`, with the ticket key in the commit. CI validates the
  policy schema; merge → Argo syncs the ConfigMap → reconciler applies.
- **Grafana** with Keycloak login and team isolation by the safest OSS mechanism the research identifies (expected: one
  Grafana org per team, or per-team data sources with database row-level security). Includes a negative test through
  Grafana's query API, not just the UI.
- **Prometheus** with a static scrape of Bifrost-poc (no RBAC needed).

## 3a. Research facts that shape the build (rev 2)

From `docs/research/2026-12-01-bifrost-governance-observability-research.md` (Bifrost v2.6.0 source):
- Governance API: `/api/governance/virtual-keys`, `/teams`, `/customers` (full CRUD); budgets and rate limits inline;
  keys carry `metadata` (owner subject: `owner_sub`, listable via `?metadata_owner_sub=`), `description`,
  `expires_at`, `is_active` (disable = PUT `is_active:false`). Admin auth: one user/password (`governance.auth_config`).
- **The admin API returns key values in cleartext on GET/list, not only at creation.** The broker therefore holds a
  credential that can read every key. Test 12 verifies this live; mitigations are part of the evaluation.
- No team-level allowed-models in OSS: the reconciler stamps `provider_configs[].allowed_models` (and limits) onto every
  user key of a team. An empty list denies everything (Phase A). Scale test measures a policy change across all keys.
- `config.json` holds providers only and **no** `governance.virtual_keys` section (a present section would delete
  API-created keys at startup under `source_of_truth: config.json`). Test 3 proves API keys survive a restart.
- Postgres 16+ (UTF8, no transaction pooler). Tables `governance_*`, `logs`, view `mv_logs_hourly` (content-free);
  `client.disable_content_logging: true`; retention `client.log_retention_days`.
- `/metrics` (admin auth) labels every LLM metric with key/team/customer ids: Prometheus drops those labels at scrape
  (`metric_relabel_configs: labeldrop`); per-user usage comes from Postgres. Test 9 measures series before/after.
- Grafana OSS: no data-source permissions, no team sync; any org member can query any org data source. Isolation =
  **one Grafana org per team** (`org_mapping` from Keycloak groups) + a **per-team Postgres role** that can only read a
  `security_barrier` view filtered to that team. Individual usage is served by the broker (`GET /usage`), not Grafana.

## 4. Tests (acceptance)

| # | Claim | Positive test | Negative test |
|---|---|---|---|
| 1 | Policy from git reaches Bifrost | apply policy → teams/budgets/limits read back via API | — |
| 2 | Drift is corrected | hand-edit a team's budget via API → reconciler restores it within one loop | — |
| 3 | User keys coexist with config.json reconciliation | restart Bifrost-poc → user keys survive | — |
| 4 | Self-service inside policy | team-a user creates a key → chat works on an allowed model | same key on a disallowed model → refused by Bifrost; broker refuses a key for a tier the user lacks; key cap enforced |
| 5 | Identity binding | the key's owner is the Keycloak subject; the user lists only their own keys | user B cannot list/delete user A's keys; a forged/expired/wrong-issuer token is rejected |
| 6 | Offboarding | — | disable the user in Keycloak → their key returns an auth error within N s (measured) |
| 7 | Exceptions via approval | webhook payload → PR → merge → team can use the new model | unmerged PR → no change |
| 8 | Team-scoped usage | team-a user lands in the team-a org and sees team-a usage | team-a user cannot read team-b data via dashboards, Grafana's query API, or by writing SQL against the team-a data source (the DB role only sees its view) |
| 9 | Ops metrics | Prometheus scrapes Bifrost; ops dashboard shows request rate, errors, latency | series count with key labels vs after `labeldrop`, measured across ~200 active keys and extrapolated |
| 10 | Schema | real table list and columns dumped from Postgres and documented | — |
| 12 | Admin credential exposure | — | listing keys with the admin credential returns cleartext key values (verified, then documented with mitigations) |
| 13 | Personal usage | a user reads their own usage from the broker | user A cannot read user B's usage |
| 11 | Scale | create 2,000 keys via the API; measure creation rate, reconciler loop time (including a team policy change re-stamped onto every key), revoker loop time, list latency; ~100k synthetic usage rows → dashboard query time with and without an index/rollup | — |

All secrets SOPS-encrypted with the lab key (Keycloak admin, test-user passwords, Postgres, Bifrost admin, broker
client secret, Grafana OIDC secret). No key value is ever printed or committed.

## 5. Constraints

- Deployed the Phase A way: manifests in `lab/poc/`, an Argo app in `lab/argocd/apps/` (project `raglab`, namespace
  `raglab-poc` added to the hand-applied project and namespaces), secrets via the existing `raglab-secrets` path.
- Only namespace-scoped kinds already allowed by the project (Deployment, Service, ConfigMap, Secret, PVC, Job,
  NetworkPolicy); loops are Deployments, not CronJobs.
- Lab VM: 8 GiB (raised 2026-12-01). Keycloak dev mode (embedded DB) is acceptable for a PoC; Postgres on emptyDir
  (keys are lost on Postgres restart: acceptable, documented).
- Tests run as in-cluster Jobs (no issuer/hostname mismatch) and their results are distilled into the findings doc.
- Nothing touches the owner's real Keycloak, the homelab cluster or Phase A's dev/qa/prod gateways.

## 6. Deliverables

1. Working PoC in `lab/poc/` + tests, merged with green CI.
2. `docs/raglab-phase-c-findings.md`: results of every test, measured numbers, the Postgres schema.
3. Ticket pages: **11 Bifrost operating-model evaluation** (A vs B vs C scored on scale, chain of custody, offboarding,
   drift, operations, user experience, licence dependency, sovereignty; what Enterprise adds) and **12 Dashboards and
   observability** (ops vs usage tiers, Grafana isolation, metric sources incl. NIM/DCGM, later Elastic/Kibana, Neo4j note).
4. Briefing updated.
