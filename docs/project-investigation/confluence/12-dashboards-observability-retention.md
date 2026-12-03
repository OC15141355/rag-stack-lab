# 12. Dashboards, observability and prompt retention

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** what to measure, where it is stored, who can see it, and how prompt and response retention works at
~10,000 users. Evidence: the Phase C proof of concept (`docs/raglab-phase-c-findings.md`) and vendor research
(`docs/research/2026-12-01-bifrost-governance-observability-research.md`). Items marked *UNVERIFIED* are from
documentation only.

## 1. Two kinds of numbers, two stores

| | Operations | Usage and cost |
|---|---|---|
| Question it answers | is the platform healthy right now? | who used what, how much did it cost, per team / user |
| Source | Prometheus (scraped metrics) | the gateway's request log (Bifrost `logs` table) |
| Accuracy | trends and alerts; **approximate across restarts** | **exact per request** |
| Audience | platform team (one ops org in Grafana) | each team (its own Grafana org); individuals (self-service portal) |

**Why the split is not optional (proven live):** after a gateway pod restart, Prometheus `increase()` reported
**1,162 requests where 710 were actually sent (+64%)**; the log table held exactly 710. Counter resets plus
extrapolation make Prometheus unsuitable for billing or chargeback. Use it for rates, errors, latency and alerts.

## 2. Operations metrics (Prometheus)

| Component | Endpoint | Key metrics |
|---|---|---|
| Bifrost | `/metrics` (needs admin auth; keep it off the user path) | request rate, errors, latency, upstream latency; gateway overhead measured p50 0.95 ms / p95 3.7 ms |
| NIM (vLLM engine) | `GET /v1/metrics` on port 8000 | `vllm:time_to_first_token_seconds`, `vllm:inter_token_latency_seconds`, `vllm:e2e_request_latency_seconds`, `vllm:num_requests_running` / `_waiting`, `vllm:kv_cache_usage_perc`, `vllm:prompt_tokens_total`, `vllm:generation_tokens_total`, `vllm:request_success_total` (*names per vLLM docs; confirm on a live scrape*) |
| GPUs | DCGM exporter, port 9400 | utilisation, memory, power, temperature. **Names changed in the current exporter** (e.g. `DCGM_FI_DEV_GPU_UTIL` → `DCGM_FI_DEV_GPU_UTIL_RATIO`, `DCGM_FI_DEV_FB_USED` (MiB) → `DCGM_FI_DEV_FB_USED_BYTES`): pin the exporter version with the GPU Operator and update dashboards on upgrade |
| NIM Operator, GPU Operator, Argo CD | their own `/metrics` | reconcile errors, sync status, ClusterPolicy state |

### NIM metrics are "lost on restart": the fix

A NIM's `/v1/metrics` is a set of in-memory counters. It was never meant to store anything; it resets when the pod
restarts or the model changes. Storing history is Prometheus's job:
1. Turn on the NIMService's built-in scraping (`spec.metrics.enabled` + `spec.metrics.serviceMonitor`), so every model
   is scraped automatically, including after a model change (needs the Prometheus Operator CRDs).
2. Keep **model name and version as labels**, so history survives a model swap and before/after is comparable.
3. Set retention to the operational need (weeks); for months or a year, a long-term store: see the separate
   proposal `docs/project-investigation/prometheus-retention/` (Thanos, sidecar or receive by topology; tiered retention).
4. Prometheus's `rate()` / `increase()` handle counter resets for trends; exact counts still come from the logs (§1).

### Cardinality warning (Bifrost)

Bifrost labels every request metric with the virtual key, team and customer. At 20-50k keys that is on the order of
**10 million series** (research estimate), which will overload Prometheus. **Do not simply drop the labels at scrape
time:** identical series then collide and the counters become wrong (the PoC design was changed for this). Options:
aggregate before storage (a scraping agent with stream aggregation, keeping team-level labels only), or scrape only
the aggregate metrics, and take per-key detail from the logs.

## 3. Usage dashboards (Grafana on the request log)

**Isolation in Grafana open source (proven live):** one **Grafana org per team**, users mapped to their team's org from
Keycloak groups (`org_mapping`), Main Org empty, and each team's data source logging in as a **per-team database role
that can read only a content-free view of its own team's usage**. Tested: a team user landed only in their org; another
team's data source returned 404; SQL through the team's own data source was refused for other teams' views, the raw
log table, the prompt-content columns and the portal's view.
(Open-source Grafana has no data-source permissions or team sync; those are Enterprise. Viewers can still send queries
through the API, which is why the database role, not the UI, is the boundary.)

**Two risks found live, with fixes:**
- **A team user can switch off the query timeout** (`SET statement_timeout = 0` succeeded) and run unbounded queries
  against the database the gateway depends on. Fix: point Grafana at a **read replica**, behind a pooler that refuses
  `SET`, with its own resource limits.
- **Access changes are not instant:** a user removed from a team kept Grafana access for ~120 s (session refresh).
  Acceptable for usage data; document it.

**Scale:** the `logs` table is not partitioned (retention is a batch delete). At ~500k requests/day that is ~180M rows a
year; dashboards should read Bifrost's hourly materialised view (`mv_logs_hourly`, content-free) or a separate
analytics copy, not the raw table. (The PoC could not complete its log-volume test: see findings.)

**Individuals** see their own usage through the self-service portal (the PoC's broker served `GET /usage` scoped to the
caller; proven), not Grafana: thousands of per-user Grafana dashboards are neither needed nor safe.

**Peer visibility:** inside a team's org, members can see each other's per-key usage. Decide whether that is acceptable
(privacy policy) before rollout.

## 4. Prompt and response retention

**What is stored:** the `logs` table has ~140 columns, including the full content (`input_history`, `output_message`,
`raw_request`, `raw_response`, `tool_calls`) and personal data (`user_email`, `client_ip`, `user_agent`), with
`content_hidden` / `redaction_mapping` fields (live schema dump).

**Size:** agentic tools (OpenCode, Cline) resend their whole working context every turn. A 51k-token request was
~205,000 characters raw (stored compressed as 8 KB in the test, but the test's filler compresses far better than real
code; size with raw bytes). Order of magnitude: 500k requests/day × ~50 KB average ≈ **25 GB/day, ~9 TB/year raw**;
several times more if agentic use dominates. Compression and de-duplication of repeated context matter.

**Design:**
1. **Separate content from usage.** Usage metadata stays where dashboards read it; content goes to a store built for it
   (Bifrost's logs database at minimum, separate from its configuration database, as in the PoC; at scale, an export to
   the planned Elastic stack or object storage with write-once retention).
2. **Restrict and audit content access.** This is the most sensitive data on the platform. Named roles only, every read
   audited; dashboard roles must never reach content columns (proven possible with views and roles).
3. **Retention and deletion:** a defined period, deletion that actually runs, legal-hold handling, and
   partitioning/rotation so deletion is cheap.
4. **Downstream use** (Clio-style insights): aggregated or redacted text, not raw prompts.

## 5. Elastic / Kibana (planned later)

Fits the **content** side: full-text search over prompts and responses for investigations and audit, with Kibana
access control. Not a replacement for the usage dashboards (exact counts from the gateway log) or for Prometheus.
How Bifrost's logs reach Elastic (direct export vs a pipeline from the logs database) is *UNVERIFIED*; prove it on a
sample before sizing the cluster from §4.

## 6. Neo4j (future)

Graph retrieval for the RAG stage, not an observability component. Out of scope here; plan it with the RAG work.
