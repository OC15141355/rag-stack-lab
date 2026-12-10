# Prometheus history and retention (Investigation / proposal)

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Date <date> · Jira <ticket>

**Deliverable:** a plan, not an implementation. Evidence: reproductions on a lab Prometheus (2026-12-03), primary
documentation (`docs/research/2026-12-03-prometheus-long-term-storage-research.md`), and an adversarial review whose
findings are folded in.

## Bottom line

1. **Metrics lost on restart: four candidate causes, each with a confirming query (page 1).** The most likely is
   **Prometheus on `emptyDir`** (the kube-prometheus-stack / Operator default when no `storageSpec` is set), confirmed
   at the Project if `spec.storage` is empty. Reproduced in the lab: one pod replacement took stored data from
   20.9 MB / 26 hours to 0 / 17 seconds. The others: retention rolling off (defaults 10 days in the chart, 24 hours in
   the Operator), exporters that are never scraped (reported for the NIM metrics), and Grafana reading two replicas
   behind one Service.
2. **"Overridden" usage statistics: six candidate mechanisms with detection queries** (counter resets read as raw
   values, label collisions, recording-rule name clashes, Pushgateway groups, approximations used as totals, retention
   and replica effects). Phase 0 names the actual one(s). Prometheus totals are approximate (lab: a 10-minute window
   across a restart reported 1,162 requests where 710 were sent); **exact usage needs an exact source**.
3. **Long-term storage depends on size.** If a year of raw data fits on one volume (thousands of series at a 10-15 s
   scrape are tens of GB a year), **native Prometheus retention** with recording rules and snapshot backups is simplest.
   For large or fast-growing estates (per-user labels at thousands of users, several clusters, HA): **Thanos on on-prem
   S3-compatible object storage**, the only open-source option researched whose per-resolution retention implements the
   tiers directly (raw 90, 5-minute 180, 1-hour 365 days).
4. **Storage, honestly:** downsampling **adds** storage (Thanos documentation); the tiers are for fast 12-month queries
   and a bounded raw footprint, **not** savings. At 500,000 series and 3 bytes/sample on disk: tiered **1.8-2.7 TB**
   live (vs 1.6 TB for raw kept a year), **2.7-3.7 TB** with backup versioning, limit **3.5-4.8 TB**; ×2 for an HA pair
   without deduplication; plus series growth. The calculator turns the Project's numbers into the same figures.
5. **Backup:** bucket versioning with deletes of versions withheld from all Thanos credentials, an independent replica
   (delete replication off), Object Lock where available, CSI snapshots for local volumes, configuration in git, and a
   quarterly restore drill with the compactor running. RPO ~2-3 hours of newest data per Prometheus.
6. **Effort:** about **31-59 person-days** for the first environment (+6-12 per further environment) and a 5-6 week
   pilot. Phase 1 (persistent volume, retention limits, scraping and panel fixes) stops the loss within the first
   week or two.

## Update 2026-12-10 (answers received)

Per-user labels stay for business insights (smallest set of metrics); an S3 tenancy is available; Bifrost will later
carry per-user usage. Proposal: **(1)** Prometheus done properly now (page 7: 365-day retention with a size cap,
*Retain*, snapshots, recording rules, external labels); **(2)** Thanos on the S3 tenancy next (pages 2-5); **(3)** retire
the per-user labels once Bifrost carries per-user usage. Cross-ticket summary: `../EXECUTIVE-SUMMARY.md`.

## Acceptance criteria

| AC | Where | Status |
|---|---|---|
| Root cause of metrics override identified | Page 1 §1.2-1.3 | **Candidate causes identified, each with a detection query; two reproduced in the lab. Confirmation at the Project is phase 0 (return sheet)** |
| Storage size and growth rate quantified | Page 1 §1.1 (method + lab values), page 2 (formula, calculator, worked table) | method proven; Project values from the return sheet |
| Tiered retention strategy with storage impact estimates | Page 2 | done (three models + raw-only comparison) |
| Long-term storage options recommended with rationale | Page 3 | done |
| Backup/restore procedure documented | Page 4 | done (RPO/RTO proposed; drill defined) |
| Implementation plan and effort | Page 5 | done |

## Decisions needed

1. Thanos as the long-term store; sidecar or receive (topology).
2. Object store for the bucket (existing platform S3 or Ceph RGW) and its quota.
3. Tiers (90 / 180 / 365) versus raw kept 365 days, after the pilot; 1-hour tier 365 or 730 days.
4. Exact usage and cost reporting from a per-request source (if one exists) rather than Prometheus.
5. HA pair deduplication in the compactor (halves storage; irreversible-risk feature) or accept ×2.

## Pages

1. Current state: measurement and candidate causes · 2. Retention strategy and storage · 3. Long-term storage options ·
4. Backup and restore · 5. Implementation plan and effort · [6. Why Thanos, weighed against the volume](06-thanos-vs-pvc.md) · [7. Native Prometheus retention done properly](07-native-prometheus-option.md) ·
[Return sheet](return-template.md)
