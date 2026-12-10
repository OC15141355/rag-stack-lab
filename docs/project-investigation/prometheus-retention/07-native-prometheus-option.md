# 7. Native Prometheus retention: doing it properly

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** if 12-month history stays on Prometheus's own volume (option A), this is what "properly" means: sizing,
configuration, backup, dashboards, and the triggers for moving to Thanos or VictoriaMetrics later. Evidence: the
non-production measurement and projection on page 6, and the research note.

> **Status (2026-12-10):** step 1 of the proposal. With the per-user labels required for now and an S3 tenancy
> available, this page is the immediate fix and the base that Thanos (step 2) is added to, not the final state.

## 7.1 When it is the right choice

All of these hold:
1. **A year of raw data fits on one volume with room to spare.** Measured non-production: ~59 GB (55 GiB) a year.
   Projected production at ~9,000 users: **~57-290 GB with per-user labels stripped**, but **~200-560 GB with them**
   (page 6.2). So the per-user labels decide it.
2. One cluster (or one Prometheus per cluster, each queried separately), and no requirement for HA.
3. A backup exists for the volume (7.4), because the volume is the only copy.

## 7.2 Configuration

| Setting | Value | Why |
|---|---|---|
| `--storage.tsdb.retention.time` | `365d` (or the agreed period) | the 12-month requirement |
| `--storage.tsdb.retention.size` | ~80% of the volume | deletes oldest data before the disk fills; without it a full disk stops ingestion |
| Volume | sized from the estimator **with growth**; block storage (not NFS) | the Operator/StatefulSet will not resize an existing claim easily: size once |
| Volume reclaim policy | **Retain** (set on the PersistentVolume, not the StorageClass) | with *Delete*, deleting the claim destroys a year of history. On platform-synced volumes (e.g. a supervisor cluster), the change may need to be made on the platform side |
| `external_labels` | `cluster: <name>` (plus `replica` if a second instance is added) | needed before any later move to Thanos/VictoriaMetrics or federation |
| Query limits | `--query.max-samples`, `--query.timeout` reviewed | a 12-month raw query can exhaust memory |

## 7.3 Reduce before you retain

Two changes cut the volume more than any storage technology:

1. **Per-user labels** (user name/email) on metrics: personal data kept for a year, and the main production growth
   driver (×users). Move per-user usage to an exact per-request store; drop or aggregate the labels with
   `metric_relabel_configs` (or, for pushed data, in the collector) **after** that store is confirmed. Note: dropping a
   label whose removal makes two series identical corrupts counters (page 1, B2); aggregate first if needed.
2. **Scrape intervals.** Jobs at 5 s produce 3× the samples of 15 s. Measure each job's share before claiming a
   saving: `sum by (job) (scrape_samples_scraped) / <job interval>` (samples per second per job). Keep 5 s only where
   it is needed (e.g. live latency panels) and serve long ranges from recording rules.

## 7.4 Backup and restore (the volume is the only copy)

- **Scheduled volume snapshots** (CSI VolumeSnapshot, e.g. through Velero with CSI, or the storage platform's own),
  daily, retained ≥ 14 days, and copied off the storage system where possible.
- **Restore:** stop Prometheus (through git, so reconciliation does not undo it), restore the claim from the snapshot,
  check `retention.time` covers the snapshot's age (or the restored blocks are deleted at start), start, confirm
  `prometheus_tsdb_lowest_timestamp_seconds`. Drill quarterly in non-production; record the time.
- **RPO:** the snapshot interval (e.g. 24 h); **RTO:** measured in the drill.
- Configuration (scrape configs, rules, dashboards) in git.

## 7.5 12-month dashboards

Queries over a year of raw samples are slow and memory-hungry. Add **recording rules** that pre-aggregate what the
long-range dashboards show (e.g. hourly request rate, latency percentiles and token throughput per model, by team
rather than by user), and point 12-month panels at them. Short-range panels keep using raw data.

## 7.6 Triggers to move to Thanos or VictoriaMetrics

Re-evaluate when any of these happens:
- projected 12-month data exceeds ~60% of the largest practical volume;
- a second cluster needs the same history in one view, or HA is required;
- the volume backup cannot meet the agreed RPO/RTO;
- 12-month dashboards stay slow after recording rules.

Because `external_labels` are already set, either move is additive (Thanos sidecar on the same Prometheus, or
remote write to VictoriaMetrics), not a rebuild.

## 7.7 Effort

About **8-18 person-days** (page 5, native path): configuration and sizing; reclaim policy and snapshots with a restore
drill; recording rules and dashboard changes; per-user label removal (after the usage store is confirmed); stale target
clean-up and alerts on disk, retention and series growth.
