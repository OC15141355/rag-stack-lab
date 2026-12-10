# Executive summary and proposal: model platform and observability

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Date <date> · Covers: <model-deployment ticket>,
> <Prometheus ticket>

**Purpose:** one page for decision-makers covering both investigations: how models are deployed and run (the NVIDIA
NIM / NeMo operator ticket), how metrics history is kept (the Prometheus ticket), and how the Bifrost gateway ties them
together, seen from the side of the people and applications that use the platform. Detail and evidence sit in the
linked pages; every claim there is tagged as measured, projected or documented.

---

## 1. The short version

| | Finding | Proposal |
|---|---|---|
| **Model deployment** | Model serving runs on NVIDIA's NIM Operator, but most installs are manual, environments are built from fragmented branches, and the NeMo microservices layer the original tickets build on reached **end of support on 2026-10-01**. Production Branch 6 and several model-specific NIMs follow in **January 2027** | **Freeze the NeMo microservices layer.** Run models as NIM Operator resources in git, one `main` with a folder per environment, a model catalogue, promotion by merge request gated by smoke tests, Argo CD per cluster, secrets from HashiCorp Vault. About **30-50 person-days** (+2-15 for the NeMo layer) |
| **Gateway (Bifrost)** | One OpenAI-compatible entry point works; per-backend configuration and reasoning switches need care. For ~9,000 users holding several keys each, self-service keys are required; open-source Bifrost cannot run highly available (proven in a lab) | **Bifrost Enterprise with policy kept in git** (self-service portal for users; teams, models, budgets and limits as reviewed code), confirmed by a one-day trial |
| **Metrics history** | History "disappears" because retention is 15 days (not because of restarts); the volume is a single copy that is deleted with its claim; per-user labels needed for business insights make production several times larger than non-production | **Now:** Prometheus done properly (12-month retention with a size cap, *Retain*, snapshots, recording rules). **Next:** **Thanos on the new S3 tenancy** for durable, downsampled 12-month+ history. **Later:** move per-user business insights to Bifrost and retire the per-user labels |

## 2. Model deployment (NIM Operator approach)

- **Where things stand:** GPU Operator and NIM Operator are installed; 8 of 14 platform install steps are fully or
  partly manual; NeMo microservices (including Deployment Management) are deployed; there is no gateway, model
  metadata or promotion process yet; secrets are mixed (Ansible, manual).
- **NVIDIA's direction:** the NIM Operator (NIMCache, NIMService) is current; the NeMo microservices layer is sunset
  (successor NeMo Helix is pre-1.0); model-free NIMs are NVIDIA's offered replacement for retiring model-specific ones.
- **Proposal:** models as NIM Operator resources in git; one repository, one `main`, a folder per environment,
  generated manifests reviewed as the exact production change; a catalogue of what runs where (with NVIDIA support
  dates); promotion DEV → QA → PROD by merge request with recorded smoke evidence; Ansible reduced to cluster
  bootstrap; Argo CD per cluster; secrets from Vault through the External Secrets Operator.
- **The five original tickets:** model store and metadata re-scoped to the catalogue; entity store frozen; Postgres
  only if the NeMo layer is kept; promotion re-scoped to merge requests with smoke gates.
- **Proven in a lab** on a rented A100 (about USD 6.40): NIM served through the NIM Operator and Argo CD; cutover,
  failure injection, rollback by `git revert` and roll forward, all smoke-gated; and several settings that break NIMs
  in practice (read-only weights volume, deny-all network policy blocking the operator, gateway private-network block,
  tool calling off by default) are now known defaults.

Detail: `confluence/00-summary.md` … `12`, `platform-briefing.md`, `confluence/09-target-architecture-review.md`.

## 3. Metrics history (Prometheus)

**Measured (non-production):** one Prometheus, 500 GiB persistent volume, 15-day retention, ~14,800 series,
~1,450 samples/s, 1.27 bytes per sample → **~59 GB (55 GiB) per year** of raw data. History stops at 15 days because
of the retention setting. Counter resets, label drops, recording-rule clashes and Pushgateway are ruled out; pushed
(remote-write) data from the OpenTelemetry collector and a stale duplicate scrape job remain the candidate causes of
"overridden" statistics.

**Projected (production, ~9,000 users):** per-user labels are only ~2-4% of series but scale with users (×~111):
**~0.2-0.56 TB per year with them, ~57-290 GB without**. Those labels are required for business insights today,
so production sits in the larger range: too close to a single 500 GiB volume to rely on it alone.

**Proposal, in three steps:**

| Step | What | Why | Effort |
|---|---|---|---|
| **1. Prometheus done properly (now)** | retention 365 days with a size cap; volume reclaim policy *Retain*; scheduled snapshots and a restore drill; `external_labels` set; recording rules for 12-month dashboards; stale scrape job removed; collector configuration back in git | stops history loss within days; makes step 2 additive | ~8-18 person-days |
| **2. Thanos on the S3 tenancy (next)** | Thanos sidecar uploads to the new S3 tenancy; compactor keeps raw 90 days, 5-minute 180 days, 1-hour 365+ days; bucket versioning and an independent copy | history survives volume loss; scales with users; fast 12-month dashboards; one view across environments. Uses more storage than raw (documented), so it is chosen for durability and scale, not cost | ~31-59 person-days, 5-6 week pilot |
| **3. Retire per-user labels (when Bifrost carries per-user usage)** | business insights from Bifrost's per-request records and dashboards; per-user labels dropped from Prometheus metrics | removes personal data from metrics and the main growth driver (production drops to ~57-290 GB/year) | small, once step 3's source exists |

Logs: audit logs that carry user identifiers go to the audit team and are not stored; remaining persisted logs that
still mention users ("user hit endpoint") are to be cleaned up.

Detail: `prometheus-retention/00-summary.md` … `07`, return sheet.

## 4. How Bifrost ties it together, from the client's side

"Clients" are the people and applications using the platform: the chat portal, agentic coding tools (Cline,
OpenCode), scripts, business-insight dashboards and future RAG services.

| For clients | What changes | Note |
|---|---|---|
| **One endpoint** | every model is reached through Bifrost's OpenAI-compatible API (also Anthropic and Responses formats); model names follow the catalogue (e.g. `chat/<model>`) | existing served names are preserved through aliases |
| **Keys** | users get their own keys per tool through self-service (SSO), inside policy set per team: which models, budgets, rate limits | leavers' keys revoked automatically; exceptions by approved request |
| **Reasoning models** | reasoning output arrives in standard fields; model-specific "thinking" switches need the header `x-bf-passthrough-extra-params: true` or they are silently dropped | budget `max_tokens` generously: reasoning counts against it |
| **Limits** | two kinds of HTTP 429: the gateway's (fair-use per key) and the model backend's | clients should read the message, not just the status |
| **Usage visibility** | users see their own usage in the portal; teams see team dashboards | from Bifrost's exact per-request records |

**Where Bifrost meets the two tickets:**
- **Business insights move to Bifrost.** Its request log records user/key, team, model, tokens, cost and latency per
  request, **exactly** (in the lab, Prometheus over-counted by 64% across a restart; the log was exact). That is what
  lets the per-user labels leave Prometheus (step 3 above).
- **Don't put Bifrost's per-key detail into Prometheus.** Bifrost labels every metric with the virtual key; at tens of
  thousands of keys that is millions of series. Scrape it for health (rates, errors, latency) and aggregate away the
  per-key labels; take per-key and per-user detail from the request log.
- **Prompt retention** (required) is the largest data set on the platform (order of terabytes a year); it belongs in
  its own store with restricted, audited access. The S3 tenancy is a candidate.
- **Models behind Bifrost** are the NIMs from section 2: the catalogue generates both the NIM resources and Bifrost's
  configuration, so adding or retiring a model is one change.

Detail: `confluence/11-bifrost-operating-model-evaluation.md`, `confluence/12-dashboards-observability-retention.md`,
`platform-briefing.md` §5.

## 5. Decisions needed

1. Freeze the NeMo microservices layer; build model management on NIM Operator resources in git.
2. Adopt the one-`main`, folder-per-environment repository structure and its stepwise migration.
3. Bifrost as the single entry point; Enterprise with policy in git, after a one-day trial.
4. Prometheus step 1 now; Thanos on the S3 tenancy as the next step; per-user labels retired once Bifrost carries
   per-user usage.
5. Prompt retention: store, retention period and who may read it.

## 6. Dates that drive urgency

| When | What |
|---|---|
| 2026-10-01 (past) | NeMo Microservices end of support |
| January 2027 | Production Branch 6 and model-specific Llama/Nemotron NIMs end of support |
| Now | metrics older than 15 days are being deleted every day |
