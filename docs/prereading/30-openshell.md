# OpenShell: a sandbox and policy runtime for AI agents (prereading)

Research date: 2026-12-10. Sources are primary (vendor docs, GitHub repository, releases, advisories); the research
notes with every link are in `docs/research/2026-12-10-openshell-research.md`. Anything not confirmed in a primary
source is marked `UNVERIFIED`. Repository, licence, latest release and the advisories' fixed versions were re-checked
against the GitHub API on 2026-12-10.

## 1. In one paragraph

**NVIDIA OpenShell** runs autonomous AI agents (coding agents such as Claude Code, OpenCode, Codex) inside a sandbox
whose rules the agent cannot change: which files it may touch, which hosts it may reach, which processes it may run,
and which credentials it may use. The rules are enforced **outside** the agent, so a prompt-injected or misbehaving
agent cannot talk its way past them, and the agent **never holds real credentials**: it gets placeholders, and
OpenShell swaps in the real secret only on requests to endpoints the policy allows. It is Apache-2.0, announced in
March 2026, and donated to the CNCF as a Sandbox project in November 2026.

Not to be confused with unrelated projects of the same name (a Windows Start-menu replacement, a .NET CLI framework).
**NemoClaw** is a separate NVIDIA stack that runs OpenClaw-type agents *inside* OpenShell.

## 2. Why a platform team should care

Agentic coding tools are already on the platform's roadmap (Cline, OpenCode). Today an agent runs with the user's own
permissions: it can read whatever the user can, call any host, and see any key in its environment. OpenShell's pitch
is to make that bounded and auditable:

| Risk with agents | What OpenShell does |
|---|---|
| Agent exfiltrates data to an arbitrary host (incl. via DNS) | deny-by-default egress; only hosts/ports/paths in policy; optional per-request HTTP inspection |
| Agent reads or leaks API keys | placeholders only; real secret injected by the supervisor at allowed endpoints |
| Agent edits files outside its workspace | Landlock filesystem rules, fixed at sandbox creation |
| A policy change quietly widens access | a prover checks changes (new credentialed reach, new methods, cloud metadata) and blocks auto-approval |
| No record of what the agent did | structured audit events (OCSF) and OpenTelemetry traces/metrics |

## 3. How it works

| Component | Trust | Role |
|---|---|---|
| **Gateway** | trusted (control plane) | authentication (OIDC, mTLS or reverse proxy), sandbox records, policy delivery, credentials ("providers"), the policy prover; SQLite, or Postgres for HA |
| **Supervisor** | trusted | evaluates every request against policy, injects credentials, resolves DNS, opens approved connections; a separate pod on Kubernetes |
| **Sandbox** | **untrusted** | where the agent runs: Landlock (filesystem), seccomp, non-root, no capabilities, its own network namespace |

- **Policy** is declarative YAML (moving to Cedar). Filesystem and process rules are fixed when the sandbox is
  created; network rules can be reloaded. `openshell policy lint` and a standalone prover run offline, so policy can be
  checked in CI like any other code.
- **Runs on** Docker, Podman, a MicroVM driver (VM-grade isolation), and **Kubernetes** (Helm chart
  `oci://quay.io/ai-openshell/charts/openshell`, using the kubernetes-sigs **Agent Sandbox** controller and CRDs,
  installed separately). Kubernetes 1.33+; the CNI must enforce **ingress and egress** NetworkPolicy.
- **Users sign in** through OIDC; the default roles claim is `realm_access.roles`, which is Keycloak's shape, and a
  private issuer CA is supported.

## 4. Where it would fit in the platform

```
user's agent (Cline / OpenCode) in an OpenShell sandbox
   └─ only allowed egress: Bifrost (virtual key injected by OpenShell; the agent never sees it)
         └─ NIMs (via the model catalogue)
```

- **Models:** OpenShell no longer routes models itself (the managed `inference.local` route was removed in 0.1.12).
  The agent calls its provider's own endpoint; OpenShell checks the host/path and injects the credential.
  Self-hosted OpenAI-compatible servers work through a custom provider profile (the docs' example is Ollama).
  **A NIM-specific setup is not documented: `UNVERIFIED` in practice.**
- **Bifrost as the single allowed endpoint** fits the design well (routing, budgets and the exact per-request log stay
  in Bifrost; OpenShell injects the user's virtual key). **This arrangement is our inference, not a documented
  pattern: test it.**
- **Secrets:** how provider credentials are sourced from HashiCorp Vault (e.g. through the External Secrets Operator)
  needs checking (`UNVERIFIED`).
- **GitOps:** the Helm chart and policies can be managed by Argo CD; the Agent Sandbox CRDs must be applied first.

## 5. Maturity and caveats (read before getting excited)

- **Pre-1.0.** Latest stable release **v0.1.12 (2026-12-08)**, weekly releases, and **each of 0.1.9 to 0.1.12 carried
  breaking changes** (renames, registry move to quay.io, Helm defaults, removal of the inference route, a blocking DB
  migration). Rollback after the 0.1.12 upgrade is not supported. Expect an upgrade treadmill.
- **Security advisories:** three medium GitHub advisories (Landlock following a planted symlink; provider secrets
  reflected to the agent; policy DNS authorisation), **all fixed in 0.1.7/0.1.8**. Worth reading as a guide to what to
  test.
- **Isolation is container-grade** on Docker/Podman/Kubernetes (shared kernel, plus Landlock/seccomp); VM-grade only
  with the MicroVM driver. gVisor/Kata on Kubernetes is not documented (`UNVERIFIED`).
- **Footguns** (vendor best-practice doc): an endpoint without `protocol: rest` allows any method and path; `tls: skip`
  disables credential injection and inspection; Landlock's default `best_effort` can silently skip paths (use
  `hard_requirement`, kernel 6.2+); broad binary globs widen credential exposure.
- **Telemetry is on by default** (anonymous counts): disable with `server.telemetryEnabled=false`.
- **Agents:** Claude Code, OpenCode, Codex and Copilot CLI are named as working; **Cline is not** (it is IDE-centric;
  `UNVERIFIED`).

## 6. Air-gapped / sovereign fit

Workable on paper: self-hosted, open source, images and chart mirrorable (SBOM attestations published), an explicit
air-gap note in the docs (mirror the gateway, supervisor and sandbox images plus the Agent Sandbox controller; render
the chart offline; use a forward proxy; private OIDC CA). Sandbox images must be pre-built with the agent CLIs baked
in. Confirm an offline copy of the docs exists.

## 7. If we evaluate it: checklist

1. Worker kernels support Landlock ABI 3+ (Linux 6.2+) and seccomp user notification; prove on the real node OS.
2. The CNI enforces egress NetworkPolicy: prove with a negative test.
3. Mirror images, chart and Agent Sandbox controller; verify signatures/SBOMs; build sandbox images with OpenCode
   (and Cline, if it can run headless).
4. Keycloak OIDC: roles claim, admin/user roles, private CA.
5. Credentials from Vault without secrets in git.
6. Argo CD: CRD ordering, persistence (SQLite vs Postgres), pinned chart version.
7. Model path: custom profiles for Bifrost (and, for comparison, a NIM directly); streaming, long timeouts; only
   Bifrost reachable; virtual-key injection works and the agent cannot read it.
8. Audit: OCSF events into the log store, OTLP into the existing collector.
9. Telemetry off; no outbound calls with egress blocked.
10. Threat tests on the pinned version: DNS exfiltration, metadata endpoint, symlink escape, credential reflection.
11. Upgrade plan: pinned versions, release notes read, migration downtime.

**Questions for the maintainers:** when 1.0 and a stable-interface list arrive; an LTS or N-1 support window; a NIM or
gateway reference profile; Cedar migration timeline; RuntimeClass (gVisor/Kata) hardening; a commercial support path
(`UNVERIFIED` whether NVIDIA AI Enterprise covers it).

## 8. Bottom line

A good idea aimed squarely at the agent risks the platform will face, and the design (enforcement outside the agent,
no real credentials inside it, provable policy, Keycloak-shaped OIDC, air-gap notes) fits a sovereign platform. But at
**0.1.x with weekly breaking releases** it is a candidate for a **time-boxed lab evaluation**, not a production
dependency yet. Re-assess at 1.0 or when it reaches CNCF Incubation.
