# 11. Bifrost operating model: evaluation

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** decide how the gateway is operated for ~7,000-10,000+ users, each holding several keys (chat portal,
OpenCode, Cline, scripts): ~20,000-50,000 virtual keys, constant joiners, movers and leavers, and full prompt and
response retention. Evidence: a live proof of concept on Bifrost v2.6.0 (open source) in the lab, with positive and
negative tests (`docs/raglab-phase-c-findings.md`). Enterprise features are from vendor documentation (not tested).

## The options

| | Option | Shape |
|---|---|---|
| A | **Ticketed keys** | every key: Jira → GitLab pipeline → Bifrost API; Grafana on Bifrost's Postgres behind Keycloak |
| B | **Enterprise portal** | Bifrost Enterprise: Keycloak SSO, fine-grained RBAC, users self-serve keys, SCIM deprovisioning |
| C-OSS | **Policy-as-code + self-service, open source** | users self-serve keys bound to their Keycloak identity, inside policy (teams, tiers, models, budgets, limits) defined in git and reconciled into Bifrost; exceptions Jira → merge request; automatic revocation; Prometheus for operations, team-isolated Grafana for usage. The Project owns 4 small services (broker, reconciler, revoker, admin proxy) |
| C-Ent | **Policy-as-code on Enterprise** | the same governance idea, with Enterprise providing identity (SSO), self-service (portal), deprovisioning (SCIM) and clustering; git policy reconciled into Enterprise teams/access profiles |

## Scored

| Criterion | A | B | C-OSS | C-Ent |
|---|---|---|---|---|
| Scales to 20-50k keys of self-service | ❌ ticket per key | ✅ | ✅ mechanics proven | ✅ |
| Chain of custody (who, what, approved by whom) | ✅ per key | ◐ portal audit log; policy edited in a UI | ✅ policy in git + MR approvals; key ↔ identity binding proven | ✅ git policy + Enterprise audit log |
| Offboarding | ❌ manual | ✅ SCIM (vendor claim) | ✅ **30-41 s** after disable/delete (proven); fail-safe when Keycloak is down (proven) | ✅ SCIM + reconciler backstop |
| Movers (team changes) | ❌ manual | ◐ depends on RBAC model | ✅ old key cut off in 30 s (proven) | ✅ |
| Drift (UI edits vs intended policy) | ✅ | ❌ policy lives in the gateway's database | ✅ corrected in 4-15 s without resetting spend (proven) | ✅ if Enterprise objects are reconciled from git |
| **High availability (≥ 2 replicas)** | depends on edition | ✅ clustering | ❌ **disqualifying:** replicas do not share governance state; a disabled key kept working on the other replica (proven) | ✅ clustering |
| Policy change at scale | n/a | ✅ access profiles (vendor claim) | ❌ rewrites every key: 12.8 min for 10k keys, ~64 min for 50k (proven, lab VM) | ✅ if access profiles apply at team level (to verify) |
| Gateway memory at scale | same gateway | same gateway | ~87 KB per key: ~4.9 GiB per replica at 50k (proven at 10k) | same engine: verify |
| Prompt retention handling | same | same | content in a separate logs database; teams cannot read content (proven) | same, plus Enterprise redaction/guardrails |
| What the Project must build and run | pipeline + scripts | nothing extra | **4 services** (broker, reconciler, revoker, proxy): on-call, security review, sizing | the reconciler (policy from git) and exception flow |
| Licence dependency | none | Enterprise | none | Enterprise |
| Sovereignty / data residency | self-hosted | self-hosted (licence server terms to check) | self-hosted | self-hosted (licence terms to check) |

## Recommendation

**C on Enterprise (C-Ent)**, confirmed by a short Enterprise trial, with open-source single-replica C as a fallback
only if Enterprise is rejected.

- **Keep from your proposal (B):** users self-serve keys through a portal with SSO and fine-grained permissions.
  At 20-50k keys nothing else scales, and open-source Bifrost cannot run highly available.
- **Keep from the original idea (A):** the *policy* (teams, tiers, allowed models, budgets, limits, exceptions) lives in
  git and changes by approved merge request; Jira approvals for exceptions only, not for every key. That is the chain
  of custody, and it stops the gateway's database becoming an unreviewed source of truth.
- **Grafana:** operations dashboards from Prometheus; usage and cost from the logs (Prometheus over-counted by 64%
  across a restart; the logs were exact). Per-team views need one Grafana org per team and a read replica (page 12).

## What to verify in the Enterprise trial (one day, targeted)

1. **Clustering really shares governance state:** disable a key on one node, request through the other (our T14).
2. **SCIM/directory deprovisioning:** time from disabling a user in the directory to their keys failing.
3. **Access profiles / team-level allowed models:** does a policy change apply at team level, without rewriting every key?
4. **Memory at 10k+ keys** per node.
5. **Key reveal:** can admins read key values (open source returns them in cleartext on list), and can that permission
   be withheld?
6. **Reconcilability:** can teams, access profiles and budgets be managed from git through the API without the
   portal fighting it (the "split" config problem)?

## Facts the team should know regardless of edition

- The key-list API caps pages at 100: any automation must page until empty and refuse partial reads (a client that
  didn't saw 100 of 5,791 keys while reporting success).
- A provider configuration without `key_ids` denies everything ("no keys found for provider").
- Model-specific reasoning switches are dropped unless `x-bf-passthrough-extra-params: true` (briefing §5).
- Gateway overhead is small: p50 0.95 ms, p95 3.7 ms (lab).
- The admin API returns key values in cleartext: whoever holds the admin credential can read every key. Contain it
  (the PoC's proxy strips values except on create; proven).
