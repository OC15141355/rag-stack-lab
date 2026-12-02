# raglab Phase C findings: gateway governance and observability proof of concept

Date: 2026-12-03 · Design: `docs/superpowers/specs/2026-12-01-raglab-phase-c-governance-poc-design.md` (rev 3) ·
Code: `lab/poc/` · Research: `docs/research/2026-12-01-bifrost-governance-observability-research.md`

**Question:** how should Bifrost be operated for ~7,000-10,000+ users holding ~20,000-50,000 virtual keys, with full
prompt retention? Option C (self-service keys bound to Keycloak identity, inside policy-as-code; Jira → merge request
for exceptions; automatic revocation; Prometheus for operations, team-isolated Grafana for usage) was tested on
**open-source Bifrost v2.6.0** with a home-made key broker standing in for Bifrost Enterprise's portal.

## Verdict

1. **Option C's mechanics work.** Identity-bound self-service, policy-as-code from git, drift correction without
   resetting spend, automatic offboarding (~30-40 s), movers, safe team deletion, approval-gated exceptions, Grafana team
   isolation and prompt retention all passed live, with negative tests.
2. **Open-source Bifrost cannot run it highly available. This disqualifies C-OSS for production.** Replicas do not share
   governance state: a new key works only on the replica that created it, and **a disabled key keeps working on a
   replica that did not process the disable** (proven live, T14). Production needs ≥ 2 replicas, so C must run on
   **Bifrost Enterprise** (clustering) or another gateway that shares state: **C-Ent**.
3. **Scale costs memory and time.** Open-source Bifrost holds every virtual key in memory: 747 MiB at 2,000 keys,
   1,445 MiB at 10,000 (≈ 87 KB per key; ~4.9 GiB per replica extrapolated to 50,000 keys). It was OOMKilled at 896 MiB
   near 10,000 keys under load and crash-looped until given more memory. And because open-source Bifrost has no
   team-level model allow-list, **a policy change rewrites every key**: 12.8 minutes for 10,001 keys on the lab VM
   (~64 minutes extrapolated to 50,000), against a 15-minute target.
4. **Usage and cost must come from the logs, not Prometheus.** Across a pod restart Prometheus over-counted requests by
   64% (1,162 vs 710 actually sent); the log table matched the ground truth exactly.
5. **Every serious defect appeared only live.** Each of the items in "Found live" passed offline tests and review.

## Results by test (final state after three live runs)

| # | Claim | Result | Evidence |
|---|---|---|---|
| T1 | Policy from git reaches Bifrost | **PASS** | teams, budgets, limits, allowed models read back |
| T2 | Drift corrected without resetting spend | **PASS (budgets) / INCONCLUSIVE (rate limits)** | hand-edited team budget restored in 4-15 s; budget usage preserved across drift and policy change (growth = cost of requests in the window, 0.00065); rate-limit counters are not exposed through the API, so preservation could not be shown |
| T3 | User keys survive a Bifrost restart | **PASS** | `config.json` holds no `governance.virtual_keys`; API keys survive |
| T4 | Self-service inside policy | **PASS** | allowed model 200 (mock and real NVIDIA); disallowed model 403 *"Model … is not allowed for virtual key"*; tier refused; bad label refused; per-user cap held under 20 parallel creates (3 created, 17 refused) in run 1, broker dropped connections under the same burst in run 2 (Python's built-in HTTP server, backlog 5) |
| T5 | Identity binding | **PASS** | forged, expired, wrong-audience, wrong-issuer, garbage tokens rejected; users see only their own keys |
| T6 | Offboarding | **PASS** | disabled user cut off in 30-35 s, deleted user 30-41 s (threshold 5 min); brute-force lockout does **not** revoke (2 cycles); Keycloak unreachable → zero revocations; circuit breaker trips on mass-unknown owners |
| T7 | Movers | **PASS** | old key refused 30.5 s after a team change; new key gets the new team's policy |
| T8 | Exceptions via approval | **PASS on the gate; live wait expired** | `jira_to_mr.py` turned an approved ticket into a policy PR; the real CI gate (verifier read from the base branch) passed it; merged; team-a then allowed `mock/premium`. Forged, cross-team, over-ceiling and injection cases are rejected by the gate's own CI tests. The runner's 30-min wait expired minutes before the merge (BLOCKED) |
| T9 | Team deletion is safe | **PASS** | removing team-c disabled its keys before deleting the team; no key left without a team |
| T10 | Team-isolated usage in Grafana | **PASS, one risk** | scripted OIDC login lands a user in their team's org only; other teams' data source 404; SQL on the team's own data source refused for other teams' views, raw logs, prompt content and the broker view. **A team user can disable `statement_timeout` (`SET statement_timeout = 0; SELECT pg_sleep(40)` succeeded)**: unbounded queries against Bifrost's database. Removed-from-group user lost access after 120 s |
| T11 | Prompt retention | **PASS** | content stored in the separate logs database; a ~51k-token agentic request (204,531 chars) stored as 8,072 bytes after compression, a chat request 2,424 bytes (filler compresses far better than real code: size with raw bytes) |
| T12 | Admin credential containment | **PASS** | no key value in any non-create response or pod log; inference users cannot reach `/api` or `/metrics` (incl. traversal tricks) |
| T13 | Ops metrics correct across a restart | **FAIL (finding)** | Prometheus `increase()` 1,162 vs 710 requests sent; log rows 710 (exact) |
| T14 | Two replicas | **DISQUALIFYING for C-OSS** | new key 401 on the other replica for 120 s+; disabled key still served by the other replica in 2 of 4 trials (45 s+) |
| T15 | Scale | **measured; policy-change threshold missed** | see below |
| T16 | Personal usage | **PASS** | users read their own usage from the broker; not others' |
| T17 | Schema | **PASS** | dumped live (below) |

## Scale (T15 and measurements)

| Measure | Value |
|---|---|
| Measure | 2,000 keys | 10,000 keys | 50,000 (linear extrapolation) |
|---|---|---|---|
| Create keys via the API (concurrency 4) | 138 s | 616 s (~16/s) | ~51 min |
| List every key (pages of 100) | 4.9 s | 25.5 s | ~2 min |
| Reconciler sweep, nothing to change | 2.3 s | 10.8 s | ~54 s |
| **Policy change rewriting every key** | — | **770 s (12.8 min), 0 failures** | **~64 min** (target ≤ 15) |
| Revoker cycle (10,012 users) | 10.0 s | 19.2 s | ~70 s |
| Bifrost resident memory | 747 MiB | 1,445 MiB | ~4.9 GiB per replica |

Other measurements: Bifrost idle with ~0 keys 289 MiB; gateway overhead over 7,565 requests p50 0.95 ms, p95 3.7 ms
(2-vCPU VM); during the 10k policy sweep Bifrost used ~1.3 CPU cores (the VM's limit is 2), so faster hardware would
shorten the sweep, but it stays proportional to the key count. Log-volume scaling (matview refresh at 500k rows) was not
reached: the run was stopped by the memory crash loop. Measured on a 2-vCPU, 8 GiB lab VM; production numbers will differ.

## Found live (each passed offline tests and review)

1. **Provider configs without `key_ids` are deny-all.** Every chat failed with "no keys found for provider" until keys
   carried `key_ids: ["*"]` (stored as `allow_all_keys`). Same behaviour Phase A hit in config files.
2. **Replicas do not share governance state** (T14).
3. **The key-list API caps pages at 100 whatever limit is asked.** The client asked for 500, saw a "short" page and
   stopped: the revoker and reconciler acted on 100 of 5,791 keys while reporting `ok` on every cycle. Any client of
   Bifrost's API must page until empty and refuse partial reads.
4. **Memory sizing:** Bifrost OOMKilled at 448 Mi (content logging), then at 896 Mi at ~9.8k keys; revoker at 96 Mi
   with 10k users; admin proxy at 64 Mi. The services the Project would own need sizing with the user and key count.
5. **Prometheus over-counts across counter resets** (T13).
6. **Team users can lift `statement_timeout`** (T10): a read replica or a pooler that forbids `SET` is needed.
7. **Environment:** Keycloak's current image needs an x86-64-v2 CPU (the VM's old default CPU type crash-looped it);
   Grafana 12 refuses a non-https JWKS URL; two CI steps shared a temp directory; unit tests that read the live policy
   broke on legitimate policy changes (now a frozen fixture).

Incident: the admin-proxy caller tokens were printed in an operator session's output (a filter that missed the
variable names). Lab-only credentials, never committed; rotated within the hour and the old token verified rejected (401).

## The real schema (live dump)

- `bifrost_config`: 74 tables. Governance: `governance_virtual_keys`, `governance_virtual_key_provider_configs`
  (`allowed_models`, `allow_all_keys`), `governance_virtual_key_provider_config_keys`, `governance_teams`,
  `governance_customers`, `governance_budgets`, `governance_rate_limits`, `governance_model_configs`,
  `governance_pricing_overrides`. Bifrost also stores prompts, routing rules, OAuth, MCP, skills and sessions here.
- `bifrost_logs`: `logs` has ~140 columns: identity (`virtual_key_id/name`, `team_*`, `customer_*`, `user_id`,
  `user_email`, `client_ip`, `user_agent`), usage (`prompt_tokens`, `completion_tokens`, `cost`, `latency`,
  `upstream_latency`, `overhead_latency`), and **content** (`input_history`, `output_message`, `raw_request`,
  `raw_response`, `tool_calls`, …) with `content_hidden` / `redaction_mapping`. Materialised views: `mv_logs_hourly`
  (content-free hourly aggregates) and filter views. No partitioning; retention by `log_retention_days`.

## What this means for the Project

- Choose between **C on Bifrost Enterprise** (clustering, SSO, SCIM, RBAC; recommended: a one-day trial on exactly
  T14 + offboarding latency + memory at 10k keys) and keeping open-source Bifrost **single-replica** (no HA) with option
  C's policy-as-code around it.
- Whatever the edition: page every API list; size gateway memory by key count; usage and chargeback from logs; prompt
  content in its own store with restricted, audited access; a read replica (or pooler) for dashboards.

Lab notes: Bifrost-poc runs one replica (T14); quota and memory changes are hand-applied and recorded; the VM CPU type
is now `x86-64-v2-AES`; 10,012 synthetic Keycloak users remain in the throwaway realm.
