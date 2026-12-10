# What changed, and when (for syncing copies of these pages)

Newest first. **Corrections** (an earlier figure or claim was wrong) are marked ⚠️: check those in any copy first.

## Corrections to re-check in copies

| ⚠️ | Page | Was | Now | Changed |
|---|---|---|---|---|
| ⚠️ | 00 Summary, 07 Recommendation | effort "~30-50 person-days" | **~30-50 for phases 0-5, plus 2-15 for the NeMo-layer phase** (the phase table summed to 30-67) | 2026-11-30 |
| ⚠️ | Platform briefing §8 | "1.5 TB to re-stage" | **~750 GB** (1.5 TiB is the volume size, not the weights) | 2026-11-30 |
| ⚠️ | Platform briefing §1, §6 | rollback "gated by smoke tests" | the rollback's smoke **timed out** on the slow hosted API; cutover and roll-forward were clean | 2026-11-30 |
| ⚠️ | 09, 10, briefing, understanding doc | secrets with **SOPS + age** | **HashiCorp Vault via the External Secrets Operator** (git holds references only) | 2026-12-03 |
| ⚠️ | Briefing §5, page 11 | rate limits "don't hold under bursts" (general) | "did not hold **in our test** (one replica, 40 concurrent requests)" | 2026-11-30 |
| ⚠️ | investigation/08 (background, not a Confluence page) | NIM cache `readOnly: true`; gateway-only NetworkPolicy | cache **read-write**; NetworkPolicy must also admit the **NIM Operator** | 2026-11-26 |

## Added pages and sections

| Date | Page(s) | What |
|---|---|---|
| 2026-12-10 | prereading 30 OpenShell (new) | what it is, fit with Bifrost/NIM/Keycloak/Vault, maturity (0.1.x, weekly breaking releases), air-gap fit, evaluation checklist |
| 2026-12-10 | `EXECUTIVE-SUMMARY.md` (new); `prometheus-retention/` 00, 06, 07 | one-page summary and proposal across both tickets, with Bifrost from the client's side; Prometheus answers folded in (labels stay for now, S3 tenancy available, Bifrost to carry per-user usage): Prometheus done properly now → Thanos on S3 next → retire per-user labels |
| 2026-12-09 | `prometheus-retention/` 07 (new), 06 | native Prometheus retention done properly (sizing, *Retain*, snapshots, recording rules, triggers to move); page 6 projection tightened with the measured per-user share (~2-4% of series → ~0.2-0.56 TB/year with labels, ~57-290 GB stripped); recommendation by condition |
| 2026-12-08 | `prometheus-retention/` 06 (new) | Thanos vs extending the volume, with the non-production measurement and projected production (~9,000 users) |
| 2026-12-08 | `prometheus-retention/` 00, 01, 02, 03, 05, return sheet; estimator | architecture **by size** (native retention when a year fits on one volume; Thanos otherwise); override mechanisms B7 (remote-write ingest, e.g. OTel) and B8 (double scrape across jobs); per-user labels as privacy and growth risk; projecting production from a non-production measurement (`--user-series/--users-measured/--users-target`); a smaller plan for the native path |
| 2026-12-03 | `prometheus-retention/` (separate ticket) | Prometheus history and retention proposal, return sheet, storage estimator |
| 2026-12-03 | 11 Bifrost operating model evaluation; 12 Dashboards, observability, retention; briefing §5.6 | gateway for ~10,000 users: policy-as-code on Bifrost Enterprise (open source cannot run highly available, proven live); ops vs usage metrics; prompt retention |
| 2026-12-03 | 12 | long-term metrics now points to the Prometheus proposal (Thanos, sidecar or receive by topology) |
| 2026-11-30 | 10 Argo CD integration | app-of-apps per cluster, projects, per-environment sync, health checks, lifecycle flows |
| 2026-11-30 | platform briefing (new) | the one document to read and relay; fact-checked |
| 2026-11-26 | 09 Target architecture review | the team's proposed description reviewed; five changes and a corrected version |
| 2026-11-26 | 07 | target-structure panel (one `main`, folder per environment, catalogue) |
| 2026-11-26 | 05 risks L8-L14; Appendix A | risks found on a real GPU (read-only cache, operator readiness vs NetworkPolicy, Bifrost private-network block, tool-calling flags, ...) |
| 2026-11-25 | 02, 03, 03a, 05 (L1-L7), 06, 07, A | "Verified in lab" panels |

## Before publishing a copy at work

- Replace `<author>`, `<date>`, `<ticket>` and the `[MACRO: ...]` markers with real values and Confluence macros.
- Keep every *UNVERIFIED*, *believed* and *to confirm* marker until the fact is confirmed; the lab proves mechanisms,
  not the Project's current state.
- Answer the open questions (page 00, Q1-Q7) and the page-01 gaps; update the recommendation and effort if they change.
- Lab-only details (lab gateway names, test IDs, "home lab") are evidence references; in a work copy, cite them as
  "lab evidence" or drop them, as preferred.
- For the Prometheus ticket: fill the return sheet once you have access, then rerun the estimator.

The full history of every page is in git (`git log -- docs/project-investigation/`).
