# 5. Implementation plan and effort

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** order of work, effort, and a check per phase that cannot pass while the problem remains. Effort is
person-days for one engineer who knows the cluster, **for the first environment**; see the multiplier below.

| Phase | Outcome | Effort | Done when |
|---|---|---|---|
| **0. Measure and confirm** | return sheet per environment; candidate causes A1-A4 / B1-B6 confirmed or ruled out with the page-1 queries; topology (clusters, flow directions) known | 1-2 d | sheet complete; the estimator run on real numbers; root cause(s) named |
| **1. Stop the loss** | Prometheus on a PersistentVolume (`storageSpec`, block storage class, not NFS), `retention` 15d + `retentionSize` ~80%; A3: unscraped exporters scraped (e.g. NIMService `spec.metrics.serviceMonitor`); A4: Grafana not reading replicas behind one Service; B1/B2: panels and relabel rules fixed. **The cutover recreates the pod, so the current emptyDir history is lost one last time (change window)** | 3-6 d | **`kubectl delete pod`** on Prometheus, rescheduled to a different node: `prometheus_tsdb_lowest_timestamp_seconds` unchanged (a container restart alone would pass even on emptyDir) |
| **2. Object storage** | bucket(s) with versioning, lifecycle, quota, Object Lock if available; least-privilege credentials (no `DeleteObjectVersion`); independent replica (delete replication off) | 4-8 d (depends on the storage team) | per-credential tests (sidecar can write not delete; compactor cannot delete versions); replica lag measured |
| **3. Thanos** | topology chosen (sidecar or receive, page 3); components (sidecar/receive, compactor, store gateway, querier with replica label and auto-downsampling, query-frontend + cache); external labels (`cluster` + replica); images mirrored, scanned and accredited; network policies / mTLS; deployed through GitOps. **Migration:** disable local compaction, then upload already-compacted local blocks once (`--shipper.upload-compacted`) | 8-14 d | blocks appear every ~2 h; after migration, a query over the pre-migration days returns data from the bucket; HA replicas deduplicated in the querier |
| **4. Backup and restore** | page-4 procedures; CI check on retention flags; restore drill with a compactor running | 4-6 d | drill passes; measured RTO recorded |
| **5. Monitor the monitoring** | alerts: compactor halted, upload stalled, bucket 70/85%, bucket bytes falling, replication lag, series growth; storage dashboard | 2-3 d | each alert fired once in test |
| **6. Dashboard migration** | Grafana data source → querier/query-frontend; queries reviewed for downsampled ranges (rate windows longer than the resolution) | 2-5 d | 12-month dashboards render with data at 5 m and 1 h resolutions |
| **7. Cardinality work** (if phase 0 shows high or fast-growing series) | top metrics/labels reduced or aggregated before storage; sample-limit **alerts** before enforcement | 2-6 d | series within the sizing budget |
| **8. Pilot and re-size** | 5-6 weeks of real blocks; measured 5 m / 1 h ratios into the estimator; quota set; 365 vs 730 days decided | 1-2 d (over 5-6 weeks) | measured ratios recorded |
| **9. Runbooks** | compactor halt, bucket full, restore A/B/C, retention change | 2-3 d | reviewed by a second engineer |
| **Usage statistics** (precondition: an exact per-request source exists) | usage and cost reports from that source; long-lived usage trends via aggregated recording rules | 2-4 d | a monthly usage report reconciles with the exact source |

**If native retention is enough (page 2.1), the plan is much smaller:**

| Step | Effort |
|---|---|
| Measure and confirm causes (incl. B7 remote-write and B8 double scrape) | 1-3 d |
| Retention `365d` + `retentionSize` ~80% of the volume; confirm the volume's reclaim policy and size | 0.5-1 d |
| Scheduled volume snapshots (CSI VolumeSnapshot or the storage platform's), restore drill | 2-4 d |
| Recording rules for the series 12-month dashboards need; dashboards switched to them | 2-4 d |
| Per-user labels: remove or aggregate (privacy and growth), usage reporting from an exact source | 1-4 d |
| Stale targets cleaned; alerts on disk use, retention and series growth | 1-2 d |
| **Total** | **about 8-18 person-days**, with a growth trigger (e.g. projected year > 300 GB, or a second cluster) to move to Thanos |

**Thanos path, first environment: about 31-59 person-days**, plus 5-6 weeks of pilot elapsed time. **Each further environment:
about 6-12 days** (phases 0, 1, the per-environment parts of 3, 4's drill). **Phase 1 alone fixes "lost on restart"**
(if A1/A3/A4 is the cause) and can ship in the first week or two.

## Dependencies and unknowns (each moves a phase up its range)

- A block storage class for Prometheus (if only NFS exists, phase 1 is blocked).
- On-prem S3-compatible object storage, its owner and lead time (phase 2).
- Topology: number of clusters and allowed network flows (sidecar vs receive).
- Operator / chart versions (the Thanos sidecar block is experimental in the chart; the Operator does not resize
  existing PVCs, so size volumes right the first time).
- Image accreditation lead time in the restricted environment.
- Series count, churn and growth (phase 7).
- Whether an exact per-request usage source exists.

## Risks

| Risk | Mitigation |
|---|---|
| Compactor halts; age-off stops; storage grows | alert on `thanos_compact_halted`; runbook |
| Bucket fills; uploads fail; local copy ages out after 15 days (silent loss) | quota sized with growth and versioning; 70/85% alerts; upload-age alert |
| A retention typo deletes months of data | CI policy check; bytes-falling alert; 90-day versioning in the first quarter |
| Storage larger than estimated (downsampling adds) | size on the documented-typical model; pilot |
| Cardinality growth (users, keys, models) | budgets, alerts, aggregation before storage |
| Prometheus totals used for billing | exact usage source (page 1, B6) |
