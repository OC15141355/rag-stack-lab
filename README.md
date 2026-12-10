# rag-stack-lab

A personal lab for learning, and proving, an NVIDIA-style enterprise chat and RAG platform on Kubernetes: what each
part is, how it is deployed and run as a lifecycle with GitOps, and the evidence from actually running it.

## Repo map: what is where

| Area | What it is | Start with |
|---|---|---|
| **Executive summary (both tickets)** | One page: model deployment, gateway, metrics history; decisions; dates | [`docs/project-investigation/EXECUTIVE-SUMMARY.md`](docs/project-investigation/EXECUTIVE-SUMMARY.md) |
| **Briefing (read first)** | One document: summary for the team lead, the stack, the lifecycle, Bifrost as the gateway (live-tested), lab proof, dates, open questions | [`docs/project-investigation/platform-briefing.md`](docs/project-investigation/platform-briefing.md) |
| **Prometheus history and retention (ticket 2)** | Why metrics are lost/overridden, tiered retention (3/6/12 months) with storage estimates, long-term storage, backup/restore, plan + effort | [`docs/project-investigation/prometheus-retention/`](docs/project-investigation/prometheus-retention/00-summary.md) |
| **Platform GitOps reference** | The target structure for running NVIDIA AI as a platform + service lifecycle (one `main`, folders per env, catalogue, rendered manifests, gates). A working template, tested in CI. | [`reference/platform-gitops/`](reference/platform-gitops/) · design [`specs/2026-11-26-platform-gitops-lifecycle-design.md`](docs/superpowers/specs/2026-11-26-platform-gitops-lifecycle-design.md) |
| **Understanding (owner notes)** | The why behind the design, in plain terms | [`docs/notes/understanding-gitops-ai-platform-lifecycle.md`](docs/notes/understanding-gitops-ai-platform-lifecycle.md) |
| **Ticket deliverable** | Confluence page set for the Project investigation (NeMo operator approach) | [`docs/project-investigation/confluence/`](docs/project-investigation/confluence/README.md) |
| **Lab (working proof)** | Phase A: home-lab k3s + Argo + Bifrost + hosted NIMs. Phase B: rented A100 serving a real NIM. | [`lab/README.md`](lab/README.md), findings [Phase A](docs/raglab-phase-a-findings.md), [Phase B](docs/raglab-phase-b-findings.md), [Phase C](docs/raglab-phase-c-findings.md) (gateway governance PoC), GPU runbook [`lab/gpu/README.md`](lab/gpu/README.md) |
| **Research and pre-reading** | Vendor research, the stack explained component by component | [`docs/research/`](docs/research/), [`docs/00-map/`](docs/00-map/README.md), [`docs/prereading/`](docs/prereading/) |
| **Investigation kit** | Generic templates used to build the ticket pages | [`docs/investigation/`](docs/investigation/README.md) |
| Superseded | Early sketches, kept for history | [`examples/`](examples/README.md) (replaced by `reference/`) |

Design history (specs, plans, review triage) lives in [`docs/superpowers/`](docs/superpowers/).

## Working on the Project ticket? Start here

The ticket: *investigate moving the Project's model deployment to the NVIDIA NeMo microservices operator
approach (steps, prerequisites, gaps, risks, effort across DEV/QA/PROD; map to the five NeMo operator tickets).*

**The deliverable** (paste into Confluence):
- [docs/project-investigation/confluence/](docs/project-investigation/confluence/README.md): final page set, 00–08 + appendices
- [docs/project-investigation/return-template.md](docs/project-investigation/return-template.md): current-state facts still to collect

**Supporting research** (cite it, or read to defend the pages):

| Need | Read |
|---|---|
| What NVIDIA recommends now, prerequisites, lifecycle | [investigation/03](docs/investigation/03-nvidia-recommended-deployment.md) |
| What Entity Store / Data Store really do vs the tickets | [investigation/04](docs/investigation/04-nemo-entity-and-data-store.md) |
| Deploying the NIM Operator and NeMo CRDs, step by step | [prereading/23](docs/prereading/23-nemo-nim-operator-deployment.md) |
| NeMo Helix (successor) | [prereading/28](docs/prereading/28-nemo-helix.md) |
| Target-state structure and manifests | **[reference/platform-gitops](reference/platform-gitops/)** (supersedes investigation/08 + examples/) |
| Model catalogue + promotion pipeline (metadata and promotion tickets) | [reference/platform-gitops](reference/platform-gitops/) catalogue + evidence rule; background [investigation/09](docs/investigation/09-model-catalogue-and-promotion.md) |
| Smoke tests (promotion gate) | [investigation/10](docs/investigation/10-smoke-tests.md) + [examples/smoke](examples/smoke/) |
| Cutover / rollback per env | [investigation/12](docs/investigation/12-cutover-runbook-template.md) |
| Questions for the NVIDIA account team | [investigation/13](docs/investigation/13-questions-for-nvidia.md) |
| Speech (Whisper) under the operator | [investigation/14](docs/investigation/14-speech-nims-under-the-operator.md) |
| Bifrost (where metadata/limits get enforced) | [prereading/06](docs/prereading/06-bifrost-llm-gateway.md), [prereading/22](docs/prereading/22-bifrost-deployment.md) |
| The Ansible + GitLab + Argo context the automation work lands in | [prereading/26](docs/prereading/26-ansible-gitlab-iac.md), [prereading/27](docs/prereading/27-argocd-in-an-ansible-gitlab-shop.md) |
| Background on NIM / NeMo microservices | [prereading/01](docs/prereading/01-nvidia-nim.md), [prereading/02](docs/prereading/02-nemo-microservices.md) |

**Superseded for this ticket** (generic templates; the Project versions live in `confluence/`):
investigation/01, 02, 05, 06, 07, 11.

**Not relevant to this ticket:** the rest of the pre-reading (RAG Blueprint, NV-Ingest, OpenSearch, Neo4j, Clio,
OpenTelemetry, Traefik, Tanzu, Volcano, Harbor, dev containers, Tilt, Cline, portal-as-assistant, day-one guides).
It's for the wider stack.

## Start here

1. Read [the map](docs/00-map/README.md). It shows the whole system and the
   reading order.
   Then read [how it fits together](docs/prereading/20-how-it-fits-together.md),
   the engineer's version: bytes on the wire, who owns what, GPU serving,
   failure map.
2. Work through the pre-reading in [docs/prereading/](docs/prereading/) in that
   order. Each document ends with "Check yourself" questions.
3. Note what clicked and what is still fuzzy in [LEARNING.md](LEARNING.md).

The original learning-lab plan is in
[the design spec](docs/superpowers/specs/2026-11-13-rag-stack-lab-design.md); hands-on work became `lab/`.

## Investigation kit

[docs/investigation/](docs/investigation/README.md): a kit for investigating a move from an existing NIM
deployment to NVIDIA's operator-based approach. It has a question bank, current-state template,
research on NVIDIA's current guidance and the NeMo stores, gap analysis, risk register and the
recommendation document template. Personal pages are in [docs/notes/](docs/notes/).

## Project investigation

[docs/project-investigation/confluence/](docs/project-investigation/confluence/README.md): the final
Confluence page set for an investigation into moving a placeholder "Project" to NVIDIA's operator approach
(summary, current state, NVIDIA approach, gap analysis and ticket assessment, Helix, risks, smoke tests,
recommendation, decision record). Plus a current-state [return sheet](docs/project-investigation/return-template.md).

## Pre-reading index

| # | Document | Stage |
|---|---|---|
| 01 | [NVIDIA NIM](docs/prereading/01-nvidia-nim.md) | Chat |
| 02 | [NeMo microservices](docs/prereading/02-nemo-microservices.md) | RAG |
| 03 | [NVIDIA RAG Blueprint](docs/prereading/03-nvidia-rag-blueprint.md) | RAG |
| 04 | [NV-Ingest and extraction](docs/prereading/04-nv-ingest-extraction.md) | RAG |
| 05 | [Traefik](docs/prereading/05-traefik.md) | Chat |
| 06 | [Bifrost LLM gateway](docs/prereading/06-bifrost-llm-gateway.md) | Chat |
| 07 | [OpenTelemetry](docs/prereading/07-opentelemetry.md) | Chat |
| 08 | [OpenSearch and Elasticsearch vector search](docs/prereading/08-opensearch-elasticsearch-vector-search.md) | RAG |
| 09 | [Neo4j and graph retrieval](docs/prereading/09-neo4j-graph.md) | RAG |
| 10 | [Tanzu Kubernetes](docs/prereading/10-vmware-tanzu-kubernetes.md) | Platform |
| 11 | [Volcano and GPU scheduling](docs/prereading/11-volcano-gpu-scheduling.md) | Platform |
| 12 | [Harbor, Podman and images](docs/prereading/12-harbor-podman-images.md) | Platform |
| 13 | [Dev containers](docs/prereading/13-dev-containers.md) | Dev loop |
| 14 | [Tilt](docs/prereading/14-tilt.md) | Dev loop |
| 15 | [Cline with a self-hosted model](docs/prereading/15-cline-with-a-self-hosted-model.md) | Coding assistant |
| 16 | [uv, FastAPI and React primer](docs/prereading/16-uv-fastapi-react-primer.md) | Chat |
| 17 | [Clio-style conversation insights](docs/prereading/17-clio-conversation-insights.md) | Insights |
| 18 | [Reading an established repo](docs/prereading/18-reading-an-established-repo.md) | Method |
| 19 | [Day-one field guide](docs/prereading/19-day-one-field-guide.md) | Method |
| 20 | [How it fits together](docs/prereading/20-how-it-fits-together.md) | Whole system |
| 21 | [Dev environment setup](docs/prereading/21-dev-environment-setup.md) | Dev loop |
| 22 | [Deploying Bifrost on Kubernetes](docs/prereading/22-bifrost-deployment.md) | Runbook |
| 23 | [Deploying the NIM Operator and NeMo microservices](docs/prereading/23-nemo-nim-operator-deployment.md) | Runbook |
| 24 | [Clio-style insights: reading one and deploying one](docs/prereading/24-clio-pipeline-reading-and-deploying.md) | Insights |
| 25 | [Using a chat portal as your coding assistant](docs/prereading/25-chat-portal-as-coding-assistant.md) | Method |
| 26 | [Ansible and GitLab as infrastructure-as-code](docs/prereading/26-ansible-gitlab-iac.md) | Platform |
| 27 | [Argo CD in an Ansible + GitLab shop](docs/prereading/27-argocd-in-an-ansible-gitlab-shop.md) | Platform |
| 28 | [NeMo Helix: what it is and whether you need it](docs/prereading/28-nemo-helix.md) | Platform |
| 29 | [NVIDIA developer access and GPU options](docs/prereading/29-nvidia-developer-access-and-gpu-options.md) | Platform |
| 30 | [OpenShell: sandbox and policy runtime for AI agents](docs/prereading/30-openshell.md) | Platform |

A blank [day-one notes template](templates/day-one-notes.md) is in `templates/`.
Copy it somewhere private before filling it in.

## How to read the pre-reading

Every document opens with **The plain version**: an everyday-language
explanation with one analogy and five things to remember. Read that first,
then the technical sections. If the plain version does not make sense, that
is a defect in the document; note it in `LEARNING.md`.

The documents were researched against vendor documentation on 2026-11-13.
Anything that could not be confirmed from a source is marked `UNVERIFIED:`.
Treat those lines as open questions, not facts, and check the linked
references before relying on a command in a real environment.
