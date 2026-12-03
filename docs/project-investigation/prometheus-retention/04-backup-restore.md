# 4. Backup and restore

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** how Prometheus data is protected, how it is restored, and the recovery objectives.

## 4.1 Recovery objectives (proposed)

| | Target | Why |
|---|---|---|
| **RPO** (data that can be lost) | ~2-3 hours of the newest data per Prometheus (the head is cut into a block at ~1.5× the 2 h block range), plus replication lag for the off-site copy; less with an HA pair | the part not yet uploaded |
| **RTO** (time to restore history) | same day for history in the bucket; hours for a single Prometheus | measured in the restore drill (4.5) |

## 4.2 What needs protecting

| Data | Where | Protection |
|---|---|---|
| Newest ~2-3 h | Prometheus WAL + head (PersistentVolume) | the volume survives restarts; the other HA replica has the same data |
| 15 days local | Prometheus PersistentVolume | the bucket is the copy once Thanos runs; CSI VolumeSnapshots before Thanos exists |
| **History (3-12+ months)** | **object storage bucket** | **versioning, independent replica, least-privilege deletes, alerts (4.3)** |
| Scrape configs, rules, alerts, dashboards, retention flags | git (GitOps) | git is the backup; a CI check guards retention flags (4.3) |

## 4.3 Protecting the bucket

Versioning plus replication is **not** a backup by itself: the Thanos compactor deletes constantly (compaction sources,
retention), and replication can carry deletes and corruption to the replica. So:

1. **Versioning on**, non-current versions kept **30 days** (90 days for the first quarter after go-live).
2. **No Thanos credential may delete object *versions*:** withhold `s3:DeleteObjectVersion` (and lifecycle-policy edits)
   from the compactor, sidecars and store gateways. Use **Object Lock** (governance mode) where the store supports it.
3. **Independent replica** in a second failure domain: delete-marker replication **off**, versioning on at the replica,
   a separate credential. This is the off-site copy.
4. **Guard against a bad retention change:** a CI policy check rejects retention flags below the agreed minimums; alert
   on **bucket bytes falling** sharply and on spikes in blocks marked for deletion.
5. **Alerts:** `thanos_compact_halted`, the age of the newest uploaded block (uploads stopped = backups stopped), bucket
   usage 70% / 85%, replication lag.

## 4.4 Restore procedures

**A. History in object storage (deleted or corrupted blocks).**
1. **Stop the compactor** (scale to 0 through git). Otherwise it re-deletes restored blocks (retention, deletion marks)
   or halts on overlaps.
2. Restore the block objects (previous versions, or copy from the replica). Restore **only complete blocks**: a block is
   a directory with `meta.json`, `index` and `chunks/`; skip any without `meta.json` (partial uploads, replication lag).
3. Remove `deletion-mark.json` (and any `no-compact-mark.json`) from restored blocks.
4. Check for overlaps with existing compacted blocks: `thanos tools bucket verify` / `bucket inspect`. Remove the
   duplicate side, or enable vertical compaction knowingly.
5. If the restored range is older than the retention flags, raise retention (through git) before resuming, or the
   compactor deletes it again.
6. Restart the store gateway, query the range, then **resume the compactor**.

**B. A single Prometheus (Operator- and GitOps-managed), from a CSI VolumeSnapshot.**
1. Pause reconciliation: set `spec.paused: true` (or `replicas: 0`) on the Prometheus resource **in git** (Argo CD would
   undo a manual edit; the Operator would recreate a manually scaled StatefulSet).
2. Restore the PersistentVolumeClaim from the snapshot.
3. If retention is shorter than the snapshot's age, raise it temporarily, or Prometheus deletes the restored blocks at
   start.
4. With Thanos running: the snapshot lacks the sidecar's upload record, so the sidecar would re-upload restored blocks
   and create overlaps. Restore the sidecar's `thanos.shipper.json` alongside, or start without the sidecar until
   checked.
5. Unpause; confirm `prometheus_tsdb_lowest_timestamp_seconds` matches the snapshot.

The Prometheus admin snapshot API is **not recommended**: it needs `--web.enable-admin-api`, which also exposes
`delete_series` on the same port Grafana and the sidecar use, with no authentication. Use CSI VolumeSnapshots.

**C. Total loss of a Prometheus.** Recreate from git; history returns from the bucket through the querier; only the
un-uploaded newest ~2-3 hours are lost (none with the HA partner).

## 4.5 Restore drill

Quarterly, non-production: restore one week of blocks from the replica into a scratch bucket **with a compactor running
against it** (so retention, deletion marks and overlaps are exercised), query it through a store gateway, compare with
production for the same range, and record the time (that is the measured RTO).
