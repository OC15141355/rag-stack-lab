# OpenShell research (prereading), 2026-12-10

Primary sources only unless marked. UNVERIFIED = not confirmed in a primary source.

## 0. Which "OpenShell"?
Several projects share the name; only one fits an AI platform team:
- **NVIDIA OpenShell (FITS)**: Apache-2.0 sandbox/policy runtime for autonomous AI agents. Announced 2026-03-23 (https://blogs.nvidia.com/blog/secure-autonomous-ai-agents-openshell). Repo moved to https://github.com/ai-openshell/openshell (NVIDIA/OpenShell redirects). Docs: https://docs.nvidia.com/openshell/latest
- Unrelated, ignore: Open-Shell (Windows Start menu, Classic Shell successor); OpenShell for .NET (rishit-singh, CLI framework, MIT); "OpenShell" Python shell on PyPI; TheOpenShell on SourceForge (Windows DOS shell, GPLv3). (Found via web search of PyPI/SourceForge/GitHub listings; not individually verified.)
- Related but distinct: **NemoClaw**, NVIDIA's reference stack that wraps OpenClaw (and Hermes, Deep Agents Code) in OpenShell (https://docs.nvidia.com/nemoclaw/latest/ , https://github.com/NVIDIA/NemoClaw). NemoClaw is a consumer of OpenShell, not the same thing.

## 1. What it is
- "Safe, private runtime for autonomous AI agents": each agent runs in its own sandbox; a declarative policy (filesystem, network, process, provider credentials) is enforced OUTSIDE the agent, so a compromised/prompt-injected agent cannot override it. Agents never see real credentials. (README https://github.com/ai-openshell/openshell ; blog above)
- Maker: NVIDIA, contributed to the CNCF as a **Sandbox** project (announced KubeCon Nov 2026; dev note dated 2026-11-09: https://nvidia.github.io/OpenShell-Research/dev-notes/posts/2026-11-09-donated-openshell-to-cncf/). Maintainers include NVIDIA, Red Hat, Docker, Canonical engineers. Goal: CNCF Incubation (no date). Repo migration to `ai-openshell` org is in progress; SDKs/drivers may split into separate repos.
- Licence: Apache-2.0 (GitHub API).
- Version/maturity: latest stable **v0.1.12 (2026-12-08)**; v0.1.11 (12-01), v0.1.10 (11-24), v0.1.9 (11-17) (https://github.com/NVIDIA/OpenShell/releases). Pre-1.0 (0.1.x). Weekly stable cadence (Tuesdays); dev + nightly pre-release + stable channels; stable = production use "within the support matrix"; Experimental interfaces may change in a patch release (https://docs.nvidia.com/openshell/latest/about/support-matrix). March 2026 launch was described as "early preview"; I did not find a GA announcement. Treat as pre-1.0 with fast-moving, repeatedly breaking releases (see section 5).
- Activity: ~22.4k stars, ~900 open issues+PRs (GitHub API, 2026-12-10), pushed same day.

## 2. Architecture
(https://docs.nvidia.com/openshell/latest/about/architecture ; security best practices .md ; setup .md)
- **Gateway** (control plane): authn/z, stores sandbox records, delivers policy, attaches providers, issues JWTs binding sessions to a sandbox "generation", hosts the **policy prover**. Postgres for HA (replicas>1), SQLite otherwise.
- **Supervisor** (trusted): evaluates each request vs policy, injects credentials, resolves DNS, opens approved upstream connections. Separate pod on Kubernetes.
- **Sandbox** (untrusted, shares boundary with agent): Landlock (filesystem; baseline needs Landlock ABI 3, i.e. Linux 6.2+ or backport), seccomp (incl. user-notification to intercept TCP/DNS), unprivileged identity, no capabilities; binary identity from trusted /proc. Network: deny-by-default egress via network namespace + outer fence; L4 by default, optional L7 inspection (REST/WebSocket/GraphQL rules) with TLS termination.
- **Policy**: declarative YAML (Cedar being adopted as policy language; Cedar authoring doc exists in 0.1.12). Filesystem/process fixed at creation; network hot-reloadable. **Prover** (Z3-based, standalone `openshell-prover` for CI) flags risky changes (new credentialed reach, new methods, cloud metadata) and blocks auto-approval; operator approval flow. `openshell policy lint` offline.
- **Credentials**: "providers" + "provider profiles"; agent gets opaque placeholder env vars; real secret substituted by supervisor only at endpoints/paths/binaries the profile authorises. Rotation/detach apply at runtime (new processes needed for new env vars).
- **Audit/observability**: OCSF structured events (JSON export for SIEM), OTel traces + OTLP metrics, Grafana mixin, agent-trace relay to operator collector. firewall_rule.name semantics changed in 0.1.12.
- **Compute drivers**: Docker, Podman, MicroVM (libkrun; KVM/Hypervisor.framework), Kubernetes, Windows MXC (experimental).
- **Kubernetes**: Helm chart `oci://quay.io/ai-openshell/charts/openshell`; requires the kubernetes-sigs **Agent Sandbox** controller+CRDs installed separately, a CNI enforcing ingress AND egress NetworkPolicy, K8s >=1.33 tested, Helm 3. Optional cert-manager, Gateway API ingress, HA with shared Postgres, per-workspace namespaces, OpenShift guide (capability-free). User auth: OIDC (recommended; configurable roles_claim default `realm_access.roles`, i.e. Keycloak-shaped; private issuer CA supported), mTLS, or reverse-proxy auth. Supervisor auth can use SPIFFE JWT-SVIDs.
- Platforms: Linux amd64/arm64 (Debian/Ubuntu), macOS Apple Silicon (Docker Desktop), Windows WSL2 experimental. Default workload image `nvcr.io/nvidia/base/ubuntu:24.04` (no agent CLIs); BYO OCI image via `--from`. SDKs: Python, TypeScript, Go, Rust.
- Agents: Claude Code, OpenCode, Codex, GitHub Copilot CLI work "out of the box" per README; OpenClaw/Hermes via NemoClaw. **Cline: UNVERIFIED** (any CLI agent in an OCI image should run, but not documented as supported).

## 3. Relationships
- **Model backend / NIM**: As of v0.1.12 the old shared `inference.local` managed route and `openshell inference` commands were REMOVED. Now: attach a provider profile; the workload calls the provider's NATIVE endpoint with its own base URL/model; OpenShell checks host/port/path/binary and injects the credential. Self-hosted OpenAI-compatible endpoints (Ollama example on `host.openshell.internal:11434`) are supported by importing a custom profile naming the endpoint + binaries (https://docs.nvidia.com/openshell/latest/how-it-works/inference.md). So a cluster-internal NIM (OpenAI-compatible /v1) should be reachable via a custom profile + egress policy. **No OpenShell-documented NIM setup found: UNVERIFIED in practice.** NemoClaw docs call local NIM "experimental" (https://docs.nvidia.com/nemoclaw/v0/user-guide/openclaw/inference/about-inference-routing.md; v0 docs, may lag). NVIDIA hosted endpoint (integrate.api.nvidia.com) has an example profile.
- **LLM gateway (Bifrost)**: No special integration, and no model routing in OpenShell any more (model choice is the client's). Bifrost fits naturally as the single permitted egress endpoint: profile allows only the Bifrost host/port/path, agent holds a placeholder, OpenShell injects the Bifrost virtual key. Keeps routing/budgets/logging in Bifrost. Inference of this arrangement is mine; UNVERIFIED by vendor docs. Note the old docs example had "one provider+model per gateway" which no longer applies.
- **NemoClaw**: reference stack/CLI/blueprint on top of OpenShell for OpenClaw-type agents; early preview from 2026-03-16.
- **NeMo / NeMo Agent Toolkit**: blog places OpenShell within the "NVIDIA Agent Toolkit"; no further documented integration found. UNVERIFIED.
- **Kubernetes**: runs as a gateway + Agent Sandbox CRD-provisioned pods (SIG Apps agent-sandbox); not an operator of its own beyond the Helm chart/CRD use.

## 4. Air-gapped / sovereign fit
- Positive: self-hostable, Apache-2.0, Rust, images + Helm chart on quay.io (mirrorable; SBOM attestations https://docs.nvidia.com/openshell/latest/security/verify-image-contents.md); docs have explicit air-gap note: mirror gateway/supervisor/sandbox-runtime images, the Agent Sandbox controller image (registry.k8s.io) and manifest, set `global.image.registry`; `helm template` offline with preflight disabled; operator-owned corporate HTTP forward proxy for egress; private OIDC CA; can build from source; local model via self-hosted endpoint.
- Telemetry: anonymous counts, ON by default; disable with `OPENSHELL_TELEMETRY_ENABLED=false` / Helm `server.telemetryEnabled=false`, or compile out (`defaults-without-telemetry`) (https://docs.nvidia.com/openshell/latest/observability/telemetry.md). In an air-gapped network it cannot egress anyway, but disable explicitly.
- Caveats: depends on separate Agent Sandbox project; sandbox images must be prebuilt with agent CLIs and mirrored; registry moved to quay.io in 0.1.10 (mirror paths changed); gateway docs/CDN were fetched live, so confirm an offline docs copy exists. Hosted-provider examples assume internet.

## 5. Security model, caveats, issues
- Model: enforcement outside the agent; fail-closed (agent frozen if supervisor drops); least-privilege JWTs per generation; deny-by-default egress; SSRF protections; policy changes need operator approval.
- Published GitHub advisories (all medium): GHSA-94c7-w546-2p4f (Landlock follows workload-planted symlink on later exec sessions, 2026-11-24); GHSA-ph5m-9489-x9qm (provider secrets resolvable into any request location and reflected to the agent, 2026-11-27); GHSA-rh98-cmrc-mr4w (policy DNS destination authorization, 2026-11-27) (https://github.com/ai-openshell/openshell/security/advisories). Fix versions not checked: UNVERIFIED.
- Caveats from best-practices doc (https://docs.nvidia.com/openshell/latest/security/best-practices.md): endpoints without `protocol: rest` allow any method/path once host/port/binary match; `tls: skip` disables credential injection and L7 inspection; Landlock default `best_effort` may silently skip paths (emits High OCSF finding) so use `hard_requirement` and kernel >=6.2; broad binary globs widen credential exposure; `allow_uninspected_credentials` removes visibility; credentials of already-running processes require restart.
- Shared kernel for Docker/Podman/K8s runtimes (container-grade isolation + Landlock/seccomp, not VM-grade; MicroVM driver gives VM isolation). Hardening via K8s RuntimeClass (gVisor/Kata) not documented here: UNVERIFIED.
- Churn: 0.1.9 to 0.1.12 each carried breaking changes (SDK/module renames, registry move, Helm defaults and resource limits, SSH host-key verification, log-field meaning change, DB migration blocking writes, removal of managed inference route). Rollback after upgrade not supported in 0.1.12. Weekly release cadence = upgrade treadmill.
- Telemetry on by default; docs say no prompts/creds/hosts collected.
- Governance in flux: repo org move, Cedar policy migration, CNCF Sandbox (lowest CNCF tier).

## 6. Evaluation checklist / questions
Checklist:
1. Kernel: Landlock ABI >=3 (Linux >=6.2 or backport) and seccomp-notify on worker nodes; verify on the actual node OS.
2. CNI enforces ingress+egress NetworkPolicy (prove with a negative test); K8s >=1.33.
3. Mirror: quay.io images (gateway, supervisor, sandbox-runtime), Helm chart, Agent Sandbox controller image/manifest, sandbox base images with Cline/OpenCode baked in; verify SBOM/signatures.
4. Keycloak OIDC: roles_claim mapping (`realm_access.roles`), openshell-admin/openshell-user roles, private CA ConfigMap.
5. Vault: how provider credentials are sourced (`--from-existing`, K8s Secrets, refresh config); can ESO/Vault inject without secrets in Git; credential driver extension point.
6. Argo CD: Helm chart via OCI, CRD ordering (Agent Sandbox CRDs first), Postgres/SQLite persistence, HA mode, value drift from Helm defaults changing release to release.
7. Model path: custom profile for NIM (/v1 chat completions, streaming, long timeouts) and Bifrost; test both; confirm only Bifrost egress is allowed and virtual-key injection works.
8. Agents: run Cline and OpenCode in sandboxes (binary matching globs, VS Code vs CLI form factor; Cline is IDE-centric, check headless mode).
9. Audit: OCSF export to SIEM/Loki, OTLP to existing collector; retention; tamper resistance.
10. Disable telemetry; confirm no outbound calls with egress blocked.
11. Resource sizing: gateway 2Gi limit note, per-sandbox pods, warm capacity.
12. Upgrade plan: pin versions, read breaking-change notes, DB migration downtime, N-1 support policy (RFC 0014).
13. Threat test: prompt-injected agent tries DNS exfil, metadata endpoint, symlink, credential reflection (see advisories) on the pinned version.
Questions for vendor/maintainers:
- When is 1.0 / what is the stable-interface list? Is there an LTS or N-1 support window in practice?
- Is a NIM-specific profile/test matrix planned? Any reference for Bifrost/LiteLLM-style gateways?
- Fix versions for the three advisories; security-committee plans under CNCF.
- Cedar migration timeline and whether YAML policies remain supported.
- Isolation hardening on K8s: RuntimeClass (gVisor/Kata) support? MicroVM driver on K8s?
- Commercial support path (NVIDIA AI Enterprise?) UNVERIFIED.
- Offline docs/mirroring of the policy prover (Z3) and CLI.

## Sources
- https://github.com/ai-openshell/openshell (and NVIDIA/OpenShell redirect), releases page, GitHub API (advisories, stars)
- https://docs.nvidia.com/openshell/latest/ (architecture, installation, support-matrix, kubernetes/setup, kubernetes/access-control, how-it-works/inference, security/best-practices, observability/telemetry) and llms-full.txt index
- https://blogs.nvidia.com/blog/secure-autonomous-ai-agents-openshell (2026-03-23)
- https://nvidia.github.io/OpenShell-Research/dev-notes/posts/2026-11-09-donated-openshell-to-cncf/
- NemoClaw docs: https://docs.nvidia.com/nemoclaw/latest/ ; https://github.com/NVIDIA/NemoClaw
