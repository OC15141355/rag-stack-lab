# 10. How Argo CD integrates with the stack

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** exactly what Argo CD manages in this platform, how it is wired (app-of-apps), why that shape was chosen,
and how each lifecycle action (promote, upgrade, roll back, retire, break-glass) flows through it.
Backing: the reference template `reference/platform-gitops/argocd/`, the design (§7), and the lab, where the same
pattern ran live (Phase A: `lab/argocd/`; Phase B: `lab/gpu/argocd/`).

## The plain version

Argo CD is a clerk that keeps each cluster matching what git says. We give each cluster **one root "app of apps"**: an
Argo application whose only job is to create the other applications, one per layer of the stack (CRDs, platform,
secrets, weights, models, gateway). Each layer then has its own rules: who may change it, whether it syncs on its
own, and in what order. In DEV everything syncs automatically, in order. In QA and PROD nothing syncs until a person
presses sync, inside a change window, layer by layer (PROD's windows are narrower and it never retries a failed sync).

## 1. What Argo CD manages, and what it does not

| Managed by Argo CD (from `clusters/<env>/`) | Not managed by Argo CD |
|---|---|
| NIM Operator CRDs (`00-crds`) | Node preparation, OS, GPU drivers on hosts (Ansible `bootstrap/`) |
| Platform: GPU Operator, NIM Operator (rendered from vendored charts), namespaces, default-deny, quotas, Pod Security (`10-platform`) | Installing Argo CD itself, its projects, health checks and the decrypt plugin (hand-applied, see §4) |
| Secret **references** (`ExternalSecret`, `externalsecrets/<env>`); values come from Vault (§6) | Copying model weights into the cluster (a tracked transfer step) |
| Weights volumes (`20-weights`) and the verify Jobs (`20-weights/verify`) | Keycloak, Harbor, GitLab, monitoring backends (`kind: external` in the catalogue) |
| Models: NIMCache, NIMService, NetworkPolicy per model (`30-services`) | Anything an incident changed by hand (break-glass, §7) until it is reconciled |
| Gateway: Bifrost Deployment, generated config and model list, smoke Job (`40-gateway`) | |

**On operators:** the reference design puts the GPU Operator and NIM Operator under Argo (the platform app, PROD manual
and in windows), because the platform lifecycle is what NVIDIA's sunsets hit. The team's proposal keeps them under
Ansible. That works as a first step **if** their versions are pinned in the same repository and promoted DEV → QA →
PROD by merge request the same way (page 09, point 3). Moving them under Argo later means adding the `platform` app;
nothing else changes.

**Traefik routes** for the gateway belong in `40-gateway` (an IngressRoute per environment). The template does not
include them yet.

## 2. App-of-apps: the shape, per cluster

One Argo CD per cluster (air gap, blast radius). Each has one hand-applied root:

```
<env>-root            project: bootstrap    source: argocd/<env>/apps      (creates the children below)
├── <env>-crds        project: platform     path: clusters/<env>/00-crds
├── <env>-platform    project: platform     path: clusters/<env>/10-platform
├── <env>-secrets     project: services     path: externalsecrets/<env>  (references only; values from Vault)
├── <env>-services    project: services     path: clusters/<env>/30-services
└── <env>-gateway     project: services     path: clusters/<env>/40-gateway   (PostSync smoke)

<env>-weights         project: services     path: clusters/<env>/20-weights          (outside the chain)
<env>-weights-verify  project: services     path: clusters/<env>/20-weights/verify   (manual, after transfer)
```

The weights apps sit **outside** the root's chain on purpose: copying 750 GB can take hours, and it must never block an
urgent gateway or rate-limit fix behind it.

### Why app-of-apps (and not the alternatives)

| Option | Verdict | Reason |
|---|---|---|
| **One Application for everything** | rejected | one sync policy for CRDs and models alike; a failed model blocks a gateway fix; no per-layer permissions |
| **App-of-apps** (chosen) | ✅ | ordering between layers (DEV waves), a different sync policy per layer (PROD manual, retry 0), a different AppProject per layer (only the platform app may create cluster-wide objects), and each layer can be synced, paused or rolled back alone |
| **ApplicationSet** | only for identical fan-out | generates many similar apps from a template, ideal for "the same app on N clusters". With one Argo per cluster and layers that differ, there is nothing identical to fan out. Sync waves **across** ApplicationSet-generated apps are reported unreliable (research §4) |
| **Argo CD Source Hydrator** | not used | Beta in Argo CD 3.x, and cannot use OCI sources (confirmed against Argo's docs). We render per-environment manifests in CI ourselves instead (design P6) |
| **Kargo** (promotion tool) | not now | promotion is a merge request with recorded smoke evidence; revisit if promotions become frequent |

**Lab evidence:** Phase A ran this exact pattern: a hand-applied root (`raglab-root`) creating dev/qa/prod apps, the
secrets app and the NIM apps, with locked projects. Phase B repeated it on the GPU cluster (`raglab-gpu-root`), with
the operators as separate apps.

## 3. Sync behaviour per environment

| | DEV | QA | PROD |
|---|---|---|---|
| Root | automated, `selfHeal`, `prune: false` | manual | manual |
| Children | automated, in waves: crds 0 → platform 1 → secrets 2 → services 3 → gateway 4 | manual, **no waves** | manual, **no waves** |
| How a wave waits | a custom health check on the `Application` kind makes the root wait until the previous child is Healthy | — | — |
| Order | automatic | a person syncs: crds → platform → secrets → weights → (transfer) → weights-verify → services → gateway | same |
| Change windows | none | allow-windows on the platform and services projects (example: Mon-Thu, 8 h) | narrower allow-windows (example: Tue-Wed, 4 h) |
| Retries | limited (2, with backoff) | limited (2, with backoff) | `retry.limit: 0` (a failed PostSync smoke must not keep retrying the old revision) |
| Apply mode | `ServerSideApply=true` everywhere (large CRDs exceed client-side annotation limits; Secrets never land in annotations) | ← | ← |

Why PROD is manual: one replica of an 8-GPU model means every sync that touches it is an outage. A person chooses
when. (UNVERIFIED on a live Argo: that a manual root with manual, wave-less children never blocks; it is the documented
behaviour but has not been run on our PROD-shaped setup.)

## 4. What is hand-applied (and why a merge cannot change it)

The root apps, the **AppProjects**, the health checks (`argocd-cm`) and the Vault `ClusterSecretStore` are applied by hand or
by `bootstrap/`, **not** by Argo from git. Reason (Phase A): if Argo managed its own projects from `main`, anyone who
can merge could widen what Argo is allowed to do. Keeping them hand-applied means a merge can change *what* is
deployed, but never *what Argo may deploy*.

**Projects** (the permission boundaries):
- `default`: **locked** (no sources, no destinations). Argo's built-in `default` project allows everything (Phase A
  finding), so any app that forgets its project would otherwise be unrestricted.
- `bootstrap`: may only create Application objects (the root).
- `platform`: may create cluster-wide objects (CRDs, ClusterRoles), in the operator, model and gateway namespaces only.
  The NIM Operator lives only here: its ClusterRole can read every Secret in the cluster (Phase A).
- `services`: namespace-scoped objects in the model and gateway namespaces only; no cluster-wide objects.

## 5. Health: how Argo knows a model is up

Argo has no built-in health check for NVIDIA's resources, so custom Lua checks are installed (`argocd/config/argocd-cm.yaml`,
tested in CI with Argo's own Lua engine on fixtures):
- **NIMCache:** Healthy when the cache is Ready; Progressing while it downloads or copies.
- **NIMService:** Healthy when Ready. **Scaled to zero counts as Healthy** (Phase A), or a parked model would block syncs.
- **ClusterPolicy** (GPU Operator): Healthy when the GPU stack reports ready.
- **Application:** lets the DEV root wait for each child in order.

Two lab findings that make or break this:
- The NIM Operator decides NIMService readiness by calling the model itself. A deny-all NetworkPolicy blocked that call
  and the model stayed NotReady forever, so Argo showed Progressing forever (Phase B). The policy must admit the operator.
- Argo's apply of a NIMCache is protected: `Prune=false,Delete=false`, so removing it from git never deletes the
  weights volume by accident. Namespaces and CRDs carry the same protection.

## 6. Secrets: HashiCorp Vault through the External Secrets Operator

The Project uses **HashiCorp Vault**. Secret values never enter git or Argo CD:
- Git holds **`ExternalSecret` objects**: references such as "Bifrost's NVIDIA key is at `kv/<env>/bifrost/nvidia`",
  never values. Argo syncs them like any other manifest (`<env>-secrets` app, `externalsecrets/<env>`).
- The **External Secrets Operator** (a platform component, layer B) reads those references, fetches the values from
  Vault and writes ordinary Kubernetes Secrets into the target namespaces, refreshing on an interval.
- Each cluster authenticates to Vault with **Kubernetes auth**, bound to a Vault role and policy that can read **only
  that environment's paths** (DEV cannot read PROD secrets). The `ClusterSecretStore` defining this is hand-applied
  with the projects, so a merge cannot point an environment at another environment's secrets.
- Vault's audit log records every read: who (which cluster role) read which secret, when. That is the chain of custody
  for credentials, which SOPS in git could not give.

Points to plan for:
- **Rotation does not restart pods** that read a Secret through `envFrom` (found in the lab): add a reloader, or stamp
  a hash of the Secret on the pod template so a change rolls it.
- **Vault becomes a dependency:** if Vault is unreachable, the operator keeps the last synced Secret (running workloads
  are unaffected) but new or rotated secrets wait. Monitor the operator's sync status.
- **Network:** each cluster must reach Vault (restricted network: an allowed path per environment).
- **Bootstrap:** the External Secrets Operator and the Vault auth role are set up by `bootstrap/` before Argo syncs
  anything that needs a secret.

*(The lab used SOPS + age with a decrypt plugin instead, because it has no Vault. Its findings that still apply: the
`envFrom` rotation gap, and applying Secrets server-side so values never land in annotations.)*

## 7. How each lifecycle action flows through Argo

| Action | In git | In Argo |
|---|---|---|
| **Promote a model** | MR copies the model's block to the next environment, with smoke evidence; CI renders and checks | DEV: syncs automatically, smoke runs after sync. QA/PROD: a person syncs `services` then `gateway` in a window; smoke runs after sync and writes evidence |
| **Upgrade a platform component** | MR bumps the version for one environment | sync `crds` first (server-side), then `platform`; the GPU Operator's own pods restart |
| **Roll back** | `git revert` of the MR (if generated files conflict, regenerate from the catalogue) | sync the affected app. If a failed post-sync smoke is still retrying the old revision, **terminate that operation first** (Phase B), then sync |
| **Retire a model** | `retired: true`; the model's objects disappear from `30-services` | prune is a manual, reviewed sync in QA/PROD; the weights volume stays until a separate, labelled MR |
| **Break-glass** | none at first | pause sync on the one app, fix live, then a reconciling MR within a working day; otherwise self-heal reverts the fix |
| **Unrelated merge** | anything | nothing restarts: no revision annotations reach pod templates (an unrelated merge rolled pods in Phase A until this rule existed) |

## 8. Before Argo exists, and the handover

The folders deploy without Argo: protected CI jobs apply `clusters/<env>/` in the same order (CRDs, platform, secrets,
services, gateway) with plain server-side apply (design §7). Handover per environment: disable that environment's CI
apply jobs → apply the projects, health checks, plugin and root by hand → first sync with `ServerSideApply=true` and
`prune: false` → review the diff → enable syncing. Remove leftover Helm release Secrets deliberately; never run
`helm uninstall` on a chart Argo now owns.

## 9. Gotchas collected from the lab

| Gotcha | Fix |
|---|---|
| Built-in `default` project allows everything | lock it |
| A failed PostSync smoke retries the old revision and blocks newer syncs | retry 0 in PROD; terminate the stale operation before syncing a fix |
| Revision annotations in pod templates roll pods on every merge | none in pod templates |
| Large CRDs fail client-side apply | `ServerSideApply=true` |
| The NIM Operator's readiness call blocked by NetworkPolicy | admit the operator to the model port |
| Scaled-to-zero NIMService reported unhealthy | custom health check |
| The decrypt plugin guard keyed on the wrong app-name form | match `<namespace>_<name>` |
| The Argo CLI picked up another Argo's login context | isolate `ARGOCD_CONFIG` per cluster |
| `kubectl edit` changes vanish | expected (self-heal); use break-glass |

## 10. Still to confirm

- One Argo CD per cluster (assumes one cluster per environment; page 09, open question 1).
- The manual QA/PROD ordering on a live Argo CD (designed, tested in CI as configuration, not run live).
- Traefik routes added to `40-gateway`.
- Whether operators start under Ansible (team proposal) or Argo (design); either works if versions are pinned and
  promoted by MR.
