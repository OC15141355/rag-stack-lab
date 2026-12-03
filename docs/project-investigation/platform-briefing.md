# Platform briefing: summary and understanding

For: the owner, to read end to end and relay to the Project team lead. Date: 2026-11-30.
Lab results come only from our own rebuildable environments: Phase A (our lab cluster, Argo CD, Bifrost,
NVIDIA-hosted models) and Phase B (a rented A100 serving a real NIM through the NIM Operator). Statements about the
Project's current state come from the investigation pages (page 01) and the team's brief, marked *believed* or
*to confirm* where unconfirmed. Each section links its backing.

**Contents:** 1 Summary for the team lead · 2 The stack · 3 How a request flows · 4 What changes and why ·
5 Bifrost as the gateway (the team's question) · 6 What we proved in the lab · 7 How this was stress-tested ·
8 Dates and risks · 9 Open questions · 10 What to say · 11 Glossary · 12 Where to read more

---

## 1. Summary for the team lead (one page)

**Bottom line.** Keep the direction already proposed: NIM Operator resources in git, Bifrost in front, a model
catalogue, promotion by merge request with smoke tests, and the NeMo microservices layer frozen. What this work adds
is **how to run it as a lifecycle** rather than per-model manual deploys, and **evidence** that it works, including
the traps we hit doing it for real.

**Five things to know.**
1. **NVIDIA's product line is moving under us, on dates.** NeMo Microservices reached end of support on 2026-10-01.
   **Production Branch 6 and the model-specific Llama/Nemotron LLM NIMs reach end of support in January 2027.**
   NVIDIA offers the model-free NIM or another supported model-specific NIM as replacements. The platform needs a
   routine for this, not a scramble.
2. **The fix for today's deployment state is structural, not a tool.** One `main` branch, one folder per environment
   (never environment branches), a catalogue of what runs where, generated manifests that show the exact PROD change
   in each merge request, and Ansible reduced to cluster bootstrap. It can start **before** Argo CD or Bifrost exist.
3. **It has been proven end to end.** On a rented A100 (about USD 6.40) we served a NIM through the NIM Operator and
   Argo CD and did cutover, failure injection, rollback by `git revert` and roll forward. Cutover and roll-forward
   smoke were clean (6 passed, 0 failed); the gate caught the injected failure; after rollback to the hosted API the
   smoke's tools step timed out on that API's latency from the rented host (an external limit, not the mechanism).
4. **Several "obvious" settings break NVIDIA's stack** (read-only weights volume, deny-all network policies, Bifrost's
   private-network block, tool calling off). They are now known defaults, not production incidents.
5. **Bifrost is plug-and-play for clients, not for every backend.** One OpenAI-compatible API, reasoning returned in
   standard fields, tools and JSON mode working. But each backend is configured, model-specific reasoning switches are
   silently dropped unless a header is set, single sign-on is an Enterprise feature, and its rate limits don't hold
   in our concurrent-burst test. Details in §5.

**Decisions needed** (unchanged from the investigation, plus one):
1. Freeze the NeMo microservices layer; build model management on NIM Operator resources in git: yes/no.
2. Bifrost as the single entry point for model traffic: yes/no.
3. Accept the re-scoped and new tickets: yes/no.
4. **New:** adopt the one-`main`, folder-per-environment structure and its stepwise migration (§4): yes/no.
5. **New:** the gateway operating model: self-service keys inside policy kept in git, on **Bifrost Enterprise**, after a
   one-day trial of the points open source failed (§5.6, page 11): yes/no.

**Effort:** about 30-50 person-days for phases 0-5 of the recommended path across DEV/QA/PROD (the phases sum to
28-52), plus 2-15 for the NeMo-layer phase depending on retire-or-keep; building the original tickets on the sunset
NeMo layer: about 60-95+, with redo risk (investigation page 07).

---

## 2. The stack: products, services, versions, status

| Layer | Product / service | What it does | Status and lifecycle |
|---|---|---|---|
| Hardware | NVIDIA H200 (Project: 8 for the large model, *believed*); A100 (lab) | runs the models | — |
| Kubernetes | VMware Tanzu / VKS (Project, per the team's brief); k3s (lab) | the cluster | layout per env to confirm (§9) |
| GPU enablement | **NVIDIA GPU Operator** | driver, container toolkit, device plugin, GPU metrics, node labels | Project v25.10.0; latest 26.7.3. NVIDIA **Infrastructure Branch** (1 year; 3 for LTSB infra). The 26.7 DCGM exporter renames metrics: check dashboards on each upgrade; driver upgrades disrupt GPU workloads on the node (*confirm the procedure for the version in use*) |
| Model serving control | **NVIDIA NIM Operator** | two resources per model: **NIMCache** (put weights on storage) and **NIMService** (run the model on N GPUs); writes the Deployment, Service, probes | v3.1.4 current; its own NeMo CRDs deprecated (v3.1.3); support window not published (ask NVIDIA) |
| Model runtime | **NIM** (NVIDIA Inference Microservice) | the model server (vLLM inside) with an OpenAI-compatible API | model-specific NIMs bundle one model; the **model-free NIM** serves weights you point it at. NIM images follow **Production Branches** (9 months) |
| Models (Project) | GLM 5.2 (≈750 GB of FP8 weights, 8×H200, *believed*), Nemotron 3 Super, Whisper (speech, *believed*) | the services users call | speech may be a community image, not a NIM (to confirm) |
| NVIDIA model management | **NeMo Microservices** (Deployment Management, Entity Store, Data Store, NIM Proxy) | API layer over the NIM Operator | **end of support 2026-10-01**: freeze, build nothing new |
| NVIDIA successor | **NeMo Helix** (was NeMo Platform) | customisation, evaluation, workflows | 0.x, Helm, no GA statement: off the critical path |
| Gateway | **Bifrost** (Maxim, Apache-2.0; Enterprise edition separate) | one front door: virtual keys, limits, routing, logging, format translation | v2.6.0 tested; planned, not deployed at the Project |
| Ingress / identity | **Traefik** (+ Traefik Hub routes); **Keycloak** SSO | TLS, routing, user identity at the edge | today the portal calls NIMs directly, no gateway |
| GitOps | **Argo CD** | applies git to clusters and keeps them matching | planned, not deployed; v3.6.2 in the lab |
| CI and repos | **GitLab** (+ CI) | merge requests, gates, protected jobs | tier to confirm (Community Edition cannot enforce approvals) |
| Provisioning | **Ansible** | today: installs and deploys; target: cluster bootstrap only | — |
| Secrets | **HashiCorp Vault** + External Secrets Operator (target) | values stay in Vault; git holds only references; each cluster reads only its environment's paths; Vault audits every read | today: mixed (Ansible, manual); see page 01 |
| Registry | **Harbor** | mirrored images and charts for the restricted network | — |
| Scheduling / data | Volcano; OpenSearch (in the install sequence); Neo4j, NV-Ingest (wider RAG stack, per the brief) | GPU batch scheduling; vector search; graph; document ingestion | not this change |
| Applications | Chat portal + inference service; Clio-style insights (per the brief) | user-facing app; usage insight reports | consumers of the gateway |
| Observability | Prometheus/Grafana, OpenTelemetry | metrics, traces | NIM, GPU and gateway metrics to wire up |

---

## 3. How a request flows

**Today:** browser → Traefik (Keycloak SSO) → portal → inference service → **NIM directly**. No gateway, no rate
limits, nothing metered; any in-cluster client can call a model.

**Target:** browser or coding tool (Cline) → Traefik (identity) → **Bifrost** (virtual key, limits, routing, logging)
→ NIM Service → NIM pod (weights on a pre-staged volume, GPUs via the GPU Operator).

**Control plane vs data plane.** Git, the catalogue, CI gates and Argo CD are the control plane: they decide *what*
runs. Traefik, Bifrost, the NIMs and storage are the data plane: they *serve*. A promotion is a git change; serving is
a direct path whose only intermediary is the gateway.

---

## 4. What changes and why (the lifecycle)

**Root cause of today's state:** nobody can answer "what should be running in PROD?" from one place. Desired state is
spread over branches, Ansible variables and memory; deploys are human sequences that can be half done.

**Two lifecycles, two layers, one repository:**

| | Platform layer | Service layer (models) |
|---|---|---|
| What | GPU Operator, NIM Operator, Bifrost, Argo CD, cert-manager, storage, registry, policies | each model or service |
| Driven by | NVIDIA's release and end-of-life cadence | users and new models |
| Moves through | evaluate → adopt → upgrade → deprecate → remove | DEV → QA → PROD → deprecated → retired |

**Repository rules:** one `main`; a folder per environment; `catalogue/services.yaml` and `catalogue/platform.yaml`
list, **per environment**, image digest, profile ID, GPUs, weights revision, limits, tool parser, owner and NVIDIA
support date; the final manifests for each environment are **generated and committed**, so a merge request shows the
exact PROD change; secrets stay in HashiCorp Vault, referenced from git (External Secrets), one Vault role per environment.

**Promotion:** a merge request copies a model's (or component's) block from the previous environment. CI refuses it
unless that exact *(image, profile, weights)* has a recorded smoke pass in the previous environment. Smoke runs
**after** deploy (chat, streaming, tools, unauthenticated rejected, rate limit, a real completion) and records that
evidence. PROD syncs manually, inside change windows: one replica of a large model means a sync is an outage.

**Migration, each step useful alone:** 0 inventory and freeze → 0.5 rotate every credential that was ever in a `.env`
→ 1 one `main` (done when the generated manifests diff empty against each live cluster) → 2 catalogue and CI gates →
3 deploy from `main` by protected CI jobs → 4 Argo CD per cluster on the same folders → 5 Bifrost with evidence-gated
promotion → 6 lifecycle routine (model-free NIM proven; PB6 successor).

Reference design, reviewed: `docs/superpowers/specs/2026-11-26-platform-gitops-lifecycle-design.md`. Working template,
tested in CI: `reference/platform-gitops/`. Review of the team's proposed architecture: confluence page 09.

---

## 5. Bifrost as the gateway: what it gives us, and how it handles different backends

**The question:** "As a bridge (endpoints and model configuration), how does Bifrost handle different backends,
especially reasoning?" **The assumption:** it standardises on an OpenAI-compatible API, so a backend is configure and
plug-and-play. **The answer: true for clients, partly true for backends, and not true for model-specific reasoning
controls.** Verified from Bifrost's docs and source (v2.6.0) *and* by live tests through our gateway against two
reasoning models.

### 5.1 What clients see (plug and play: confirmed)

- One OpenAI-compatible API: `/v1/chat/completions`, `/v1/responses`, `/v1/embeddings`, `/v1/models`, plus audio,
  images and batch. Also native-format adapters (`/anthropic`, `/genai`, `/bedrock`, `/cohere`).
- **Format translation works:** live, an Anthropic-format client and an OpenAI Responses-API client both got
  correctly shaped replies from a chat-completion backend, through the same provider (the Anthropic reply carried no
  thinking block).
- A model is addressed as `<provider>/<model>`, e.g. `nvidia-hosted/chat/glm`; aliases map our served names to each
  backend's model IDs.
- **Reasoning comes back normalised:** whatever the backend returns, Bifrost answers with `message.reasoning` (plus
  `reasoning_content` and `reasoning_details`) and reasoning tokens in `usage.completion_tokens_details`, in normal and
  streaming responses. Live-confirmed on both models for normal responses and on GLM for streaming (the backends
  themselves only return `reasoning_content`).
- Tool calls pass through (live, both models); JSON mode passes through (live, Nemotron).

### 5.2 What each backend needs (configure: not zero-config)

There is no built-in NIM provider. A NIM (or vLLM) is added either as a **custom provider** with
`base_provider_type: openai` or as the built-in **`vllm`** provider type. Per backend:
- `base_url`, a key (a placeholder for a NIM), the model list and aliases;
- `allowed_requests` (which request types the provider accepts);
- **`allow_private_network: true` for in-cluster backends:** without it Bifrost returns HTTP 502 for private IPs
  (found on the A100);
- timeouts sized for large models; TLS settings if the NIM is behind a private CA.

The model catalogue generates all of this, so adding a backend is a catalogue entry, not hand-written gateway config.

### 5.3 Reasoning controls (requests): the part that is not plug and play

| Control | What Bifrost does | Live result |
|---|---|---|
| `reasoning_effort` (or Bifrost's `reasoning: {effort}`) | normalised and forwarded; translated to each vendor's form for built-in providers (Anthropic thinking budget, Gemini thinking config, Bedrock) | forwarded: identical to calling the backend directly. Whether it changes anything **depends on the model** (in our small test it reduced GLM's reasoning tokens and Nemotron ignored it) |
| `reasoning: {max_tokens}` (a thinking budget) | translated for Anthropic/Gemini; **not** forwarded to OpenAI-compatible backends | accepted, no effect |
| **Model-specific thinking switches**, e.g. `chat_template_kwargs: {enable_thinking: false}` (Nemotron, Qwen, GLM-family servers) | **silently dropped** unless the request carries `x-bf-passthrough-extra-params: true` (the built-in `vllm` provider forwards them automatically per Bifrost's source; untested live and unconfirmed against a NIM) | **Without the header: ignored** (Nemotron still produced 225-284 reasoning tokens; directly it produced 0). **With the header: honoured** (thinking off, 4 tokens). Repeated twice |
| A per-model *default* thinking mode set at the gateway | not available (open feature request) | — |

**What this means for the Project:** reasoning models (GLM 5.2 and Nemotron think by default) need a decision per
model: is thinking on or off by default, and who controls it? Either clients send the switch plus the pass-through
header, or the gateway provider type forwards it. Without that, users pay for reasoning tokens they tried to turn off,
silently. Also budget `max_tokens` generously: reasoning tokens count against it, and a too-small budget returns
empty answers.

### 5.4 Requirements as a gateway: what Bifrost covers

| Requirement | Bifrost (open source) | Note |
|---|---|---|
| Single entry point, OpenAI-compatible | yes | plus Anthropic/Responses translation |
| Authentication | **virtual keys** (header `x-bf-vk`) | **SSO / OIDC user identity is Enterprise-only.** With open source, identity stays at Traefik/Keycloak, and requests are mapped to virtual keys (per app or team) |
| Model allow-lists per key | yes | key IDs must be set explicitly: empty = deny all (Phase A) |
| Rate limits and budgets | per key / team / provider, requests and tokens | **treat as fair-use, not overload protection:** live, 28/min held for sequential requests, but in our test (one replica, 40 concurrent requests, run twice) **all 40 reached the backend**; mechanism not identified. Protect GPUs with backend-side concurrency limits too |
| Retries, fallbacks, load balancing | retries (off by default), fallbacks, weighted key balancing | health-based routing and circuit breaking are Enterprise |
| Logging and observability | request logs (SQLite/Postgres/ClickHouse), Prometheus, OpenTelemetry | **prompt content is logged by default**: turn it off explicitly |
| Guardrails (PII, content safety) | Enterprise | or a separate guardrail service |
| High availability / clustering | Enterprise | open source: one instance, or several in file-only config mode |
| MCP (tool server) gateway | yes | — |
| Config as code | `config.json` as source of truth | avoid the default "split" mode where UI edits diverge from git |

### 5.5 Gotchas to plan for

- Two kinds of HTTP 429: the gateway's own (message `rate limit violated for vk`) and the backend's
  (`provider API error (status 429)`), both with `is_bifrost_error: false`. Read the message, not the flag.
- Multi-turn conversations that replay reasoning to vLLM-style backends are fragile in current versions (open
  issues on field naming); test multi-turn tool use per model.
- Reasoning-only models with tools may be rerouted to the Responses API by default and lose thinking settings
  (`force_reasoning_only_models_to_responses`): set it deliberately.
- Bifrost's container must not be given `args` (they break its entrypoint); configure with `APP_*` environment variables.

### 5.6 Operating model for ~10,000 users (live proof of concept, page 11)

Tested: self-service keys bound to Keycloak identity, inside policy defined in git (teams, tiers, models, budgets,
limits), approvals only for exceptions, automatic revocation, team-isolated Grafana. **The mechanics work**
(offboarding in 30-41 s, movers in 30 s, drift corrected without resetting spend, team isolation held under SQL and API
attempts). **But open-source Bifrost cannot run it highly available:** replicas do not share key state, so a disabled
key kept working on the other replica. It also needs ~87 KB of memory per key (~4.9 GiB at 50k) and a policy change
rewrites every key (12.8 min for 10k). Recommendation: **the policy-as-code approach on Bifrost Enterprise**, confirmed by
a one-day trial on exactly those points; users get the self-service portal, and the policy stays in git.

### 5.7 Onboarding checklist for a new backend (what "plug in" really means)

1. Catalogue entry → generated provider (base URL, aliases, `allowed_requests`, `allow_private_network` if in-cluster).
2. `/v1/models` lists it under its served name.
3. Plain chat, streaming, a tool call and JSON mode succeed through the gateway.
4. Reasoning: confirm the `reasoning` field comes back; test `reasoning_effort`; test the model's own thinking switch
   **with the pass-through header**, and decide the default.
5. A multi-turn conversation with tool calls.
6. Gateway limit and backend limit both produce the expected 429s; size backend concurrency.
7. Content logging off; smoke test added to the promotion gate.

Evidence: `docs/research/2026-11-29-bifrost-live-tests.md` (live) and `docs/research/2026-11-29-bifrost-gateway-research.md` (docs and source).

---

## 6. What we proved in the lab

**Phase A (home lab, hosted models):** catalogue → generated Bifrost config; promotion DEV → QA → PROD by merge
request with smoke evidence; a limit change propagated to a running gateway and was read back; rebuild from the
runbook in about 16 minutes. Findings: Bifrost virtual keys deny everything unless key IDs are set; prompt logging is
on by default; Argo CD's `default` project allows everything; in one probe GitHub push protection did not block a
fake `nvapi-` NVIDIA key (so a dedicated secret scanner is needed).

**Phase B (rented A100, real NIM):** GPU working in pods through the GPU Operator; model weights cached in 2.5 min;
NIM ready in 129 s (107 s warm); cutover from hosted to local NIM passing every smoke check; failure injection caught
by the gate; rollback by `git revert` (its smoke's tools step timed out on the slow hosted API) and roll forward
(clean). The hosted-API baseline smoke never passed on the rented host, because of that API's latency there.
Findings, each now a default in the design:

1. A **read-only weights volume** stops the NIM starting: mount read-write; protect weights with separate volumes.
2. A **deny-all network policy** blocks the NIM Operator's own readiness check: the model is healthy but reported
   NotReady forever. Admit the gateway *and* the operator.
3. **Bifrost blocks private-IP backends** by default: `allow_private_network` per in-cluster provider.
4. **Tool calling is off** on the NIM, and the documented environment variables didn't turn it on;
   `NIM_PASSTHROUGH_ARGS="--enable-auto-tool-choice --tool-call-parser <parser>"` did. Matters for Cline and agents.
5. The gateway's **model list answers with the model down**: health checks must make a real request.
6. NVIDIA **retired a hosted model overnight** (HTTP 410), and hosted response time varied from 2-4 s (from our own
   region) to 150-260 s (from the US cloud host).
7. A `git revert` rollback can **conflict in generated config**: regenerate from the catalogue, never hand-merge.

Plus from this round (§5): thinking switches dropped without the pass-through header; the per-key rate limit did not
hold in our concurrent-burst test.

**Phase C (gateway governance proof of concept, page 11/12):** open-source Bifrost replicas do not share governance
state; the key-list API caps pages at 100 (a client that trusted its page size acted on 100 of 5,791 keys while
reporting success); provider configs without `key_ids` deny everything; Prometheus over-counted requests by 64% across
a restart while the request log was exact; a team user could lift the database query timeout from Grafana.

---

## 7. How this was stress-tested

- **Design:** two independent reviews in separate contexts: a reviewer that fact-checked NVIDIA's lifecycle claims
  against NVIDIA's own pages (branch lengths, PB6 end of support, the model-NIM end of support: all confirmed) and a
  devil's advocate. Between them they raised 11 critical findings on the first draft, about 8 distinct
  (contradictory layout rules, platform edits hitting all environments at once, plaintext-secret history surviving
  the migration, CI holding PROD cluster-admin, unverified weights, an unproven model-free default); every claim we
  checked reproduced, and all were addressed in revision 2 (spec §15).
- **Template:** built and tested in CI (more than 20 gates, each with a fixture that proves it fails when it should);
  a code review found 13 important gaps (secrets never deployed, an egress check that could be bypassed, environments
  silently coupled by YAML anchors); all fixed, each with a failing fixture (spec §16), and the bypass re-tried by
  hand against the fixed check, which rejected it.
- **Bifrost:** documentation and source research, then 16 live tests (including the pass-through and rate-limit
  tests, §5), with a deliberate concurrent burst.
- **Real hardware:** the Phase B A100 session (§6).

**Still unproven:** the model-free NIM serving pre-staged weights in an air gap (the next GPU session; needed before
the January 2027 end of support); manual Argo CD sync ordering on a live Argo for QA/PROD; the GitLab CI file (a
translation of the tested GitHub CI); the large model's real cold-start time.

---

## 8. Dates and risks

| When | What | Action |
|---|---|---|
| 2026-10-01 (past) | NeMo Microservices end of support | freeze; decision record (page 08) |
| January 2027 | Production Branch 6 end of support; model-specific Llama-3.1-8B, Llama-3.3-70B, Nemotron Super 49B, Nemotron 3 Nano NIMs end of support | confirm which NIM images the Project runs and their branch; plan the move (model-free NIM or a supported model-specific NIM) |
| October 2027 (planned) | LTSB 2 end of life | — |
| Ongoing | GPU Operator upgrades rename metrics and restart GPU pods | dashboards and outage windows are part of each upgrade |

Top risks: single-replica upgrades of large models are outages (operator rollout is fixed at one-at-a-time); deleting
a weights cache deletes its volume (~750 GB to re-stage in an air gap); two controllers (Ansible and GitOps) fighting
over the same models during migration; new secrets added the old way; knowledge concentrated in the people who know
the manual steps. Full register: page 05 (R1-R11, L1-L14).

---

## 9. Open questions

**For the team:** cluster layout and Argo CD instances per environment · GitLab tier · whether PROD reads from a
mirror · which NIM images and branches run in each environment · whether QA hardware matches PROD · the large model's
cold-start time · default thinking mode per model, and who controls it · age-key custody.
**For NVIDIA:** the NIM Operator's support window · the PB6 successor and date · the model-free NIM with custom
weights from a pre-staged volume, air-gapped.

---

## 10. What to say (talking points)

1. "The direction holds: NIM Operator in git, Bifrost in front, catalogue, MR promotion, NeMo layer frozen."
2. "NVIDIA has dated deadlines for us: NeMo already ended; PB6 and the model-specific LLM NIMs end in January 2027."
3. "The real fix is one `main` with a folder per environment and generated manifests; it starts before Argo and
   Bifrost, step by step."
4. "We proved it on real GPUs for about six dollars, including rollback, and found the settings that break NIMs."
5. "Bifrost gives us one OpenAI-compatible endpoint and normalises reasoning output. Each backend still needs
   configuring, reasoning switches need a pass-through header, SSO is Enterprise-only, and its rate limits should be
   treated as fair-use, not overload protection."
6. "For 10,000 users: self-service keys inside policy kept in git works, proven live. Open source can't run it highly
   available, so the answer is Enterprise with our policy-as-code on top, after a one-day trial."
7. "Dashboards: Prometheus for health, the request log for usage and cost (Prometheus over-counted by 64% across a
   restart). NIM metrics aren't lost if Prometheus scrapes them; prompts need their own restricted, audited store."
8. "Decisions needed: freeze NeMo, Bifrost as the single entry point, the re-scoped tickets, the repo structure, and
   the gateway edition (Enterprise trial)."

---

## 11. Glossary (short)

**NIM:** NVIDIA's packaged model server. **NIMCache / NIMService:** the NIM Operator's two resources: weights on
storage; the running model. **Profile:** a NIM's precompiled variant for a GPU type and precision (pin its ID).
**Model-free NIM:** a NIM image that serves weights you supply. **Production / LTSB / Infrastructure Branch:** NVIDIA's
supported release lines (9 months / 3 years / 1 year). **GitOps:** git holds the desired state; a controller applies
it. **Argo CD:** that controller. **Virtual key:** a Bifrost credential carrying limits and allowed models.
**Catalogue:** our list of what runs where per environment. **Evidence:** the recorded smoke pass that a promotion
needs. **Vault + External Secrets:** secrets live in Vault; git holds references; an operator syncs them into each cluster. Full glossary: page C.

## 12. Where to read more

| Topic | Document |
|---|---|
| The ticket pages | `docs/project-investigation/confluence/` (00-09, appendices) |
| My plain-language understanding of the lifecycle | `docs/notes/understanding-gitops-ai-platform-lifecycle.md` |
| Reference design and its review triage | `docs/superpowers/specs/2026-11-26-platform-gitops-lifecycle-design.md` |
| Working template | `reference/platform-gitops/` |
| How Argo CD integrates (app-of-apps, projects, sync per env, health, secrets) | `docs/project-investigation/confluence/10-argo-cd-integration.md` |
| Bifrost operating model evaluation (A / B / C-OSS / C-Ent) | `docs/project-investigation/confluence/11-bifrost-operating-model-evaluation.md` |
| Dashboards, observability, prompt retention | `docs/project-investigation/confluence/12-dashboards-observability-retention.md` |
| Gateway governance proof of concept (results) | `docs/raglab-phase-c-findings.md` |
| Prometheus history and retention (separate ticket: causes, tiers, storage, backup, plan) | `docs/project-investigation/prometheus-retention/00-summary.md` |
| Lab evidence | `docs/raglab-phase-a-findings.md`, `docs/raglab-phase-b-findings.md` |
| Bifrost evidence | `docs/research/2026-11-29-bifrost-live-tests.md`, `docs/research/2026-11-29-bifrost-gateway-research.md` |
| NVIDIA lifecycle research | `docs/research/2026-11-26-lifecycle-gitops-research.md` |
