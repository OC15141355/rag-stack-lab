# 3. Long-term storage: options and recommendation

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** the options for keeping Prometheus data 12+ months, self-hosted and restricted-network, and which fits the
tiered targets. Sources: `docs/research/2026-12-03-prometheus-long-term-storage-research.md` (primary docs, 2026-12-03);
licences checked against each project's LICENSE file.

## 3.1 Options researched

| Option | How it works | Tiered retention | Downsampling | Operational weight | Licence |
|---|---|---|---|---|---|
| A. Prometheus only, big volume | longer retention on a large PersistentVolume | ❌ one retention | ❌ | lowest | Apache-2.0 |
| **B. Thanos, sidecar** | sidecar uploads 2 h blocks to object storage; querier reads Prometheus + bucket | ✅ per-resolution flags map 1:1 to the targets | ✅ 5 m, 1 h built in (adds storage) | medium | Apache-2.0 |
| **C. Thanos, receive** | Prometheus remote-writes to a Thanos ingest tier | ✅ same compactor | ✅ | higher (stateful ingest) | Apache-2.0 |
| D. Grafana Mimir | remote write to a scaled store on object storage | ◐ retention per tenant; reduced tiers via recording rules into a longer-retention tenant | ❌ | high | **AGPL-3.0** |
| E. VictoriaMetrics | remote write to a single binary or cluster; strong compression | ◐ OSS: one retention; downsampling and retention filters are **Enterprise**. Stream aggregation into a second, longer-retention instance is a way to *reduce* data (OSS status to verify) | Enterprise | low-medium | Apache-2.0 / commercial |
| F. Cortex | predecessor of Mimir | ◐ | ❌ | high | Apache-2.0 |
| Raw-only on Thanos | as B, raw kept 365 d, no downsampling | n/a | none | medium | Apache-2.0 |

## 3.2 Recommendation: by size (page 2.1); Thanos when native retention is not enough

If a year of raw data fits comfortably on one volume and there is one cluster, **native Prometheus retention** (option A)
with recording rules and snapshot backups is the simplest correct answer. The rest of this section applies when it does
not: large or fast-growing series (per-user labels at thousands of users), several clusters, or HA.

### Thanos; sidecar or receive by topology

Of the options researched, **Thanos is the only open-source one whose per-resolution retention implements the
requested tiers directly**; it keeps Prometheus as it is (scraping, alerting), is Apache-2.0, and all components are
images that can be mirrored. Downsampling costs storage (page 2) and is chosen for query speed.

**Sidecar or receive is a topology question, not a preference:**

| | Sidecar | Receive |
|---|---|---|
| Network | the querier must reach **every** Prometheus over gRPC (inbound to each cluster: firewall, mTLS) | Prometheus only sends **outbound** remote write |
| Fits | one cluster, or clusters the central querier can reach | many clusters, or environments that allow egress only (Thanos docs recommend receive for air-gapped / egress-only) |
| Moving parts | fewest | a stateful ingest tier to run and size |
| Existing guidance | — | page 12 of the NeMo investigation suggested remote write; align with this choice |

**Decision input (return sheet):** number of clusters/environments and allowed flow directions. Default: sidecar per
cluster with a querier in the same cluster if each environment is self-contained; receive if one central store must
collect from several clusters.

**Choose otherwise when:** VictoriaMetrics if simplicity and compression matter more than tiers (or with Enterprise);
Mimir if the platform is building a large multi-tenant metrics service on the Grafana stack.

## 3.3 Components and capacity (Thanos)

| Component | Role | Sizing notes |
|---|---|---|
| Sidecar (per Prometheus) | uploads blocks; serves recent data | needs `--shipper.upload-compacted` once at migration if local compaction ran before (page 5) |
| Compactor (**singleton**) | compaction, downsampling, retention, dedup | ~10 GB RAM / ~100 GB disk for a medium bucket (Thanos); scratch disk up to ~2× two weeks of blocks at large scale. Alert on `thanos_compact_halted` |
| Store gateway | serves the bucket | PersistentVolume for index headers; memory grows with blocks |
| Querier | merges and deduplicates | `--query.replica-label=<replica label>` (dedup of HA pairs), `--query.auto-downsampling` (else short-step queries on > 90-day data return nothing) |
| Query-frontend (recommended) | splits and caches long-range queries | with a cache (memcached or in-memory): another image to mirror |
| External labels | identify each source | a **`cluster`/environment label** on every Prometheus (the Operator's default `prometheus=<ns/name>` repeats across environments; overlapping blocks halt the compactor) plus a replica label |

Dashboards built with fixed `[5m]` windows or `$__rate_interval` need review: over downsampled ranges they must use
windows longer than the resolution (part of the implementation plan).

## 3.4 Object storage (required for B-F)

| Option | Notes |
|---|---|
| **The platform's existing S3-compatible object store**, if one exists | preferred: already operated and backed up |
| **Ceph RGW** | versioning, lifecycle, multisite replication (replicas are eventually consistent); heavier to operate |
| MinIO community edition | **not recommended:** GitHub repository archived 2026-04-25, no longer maintained, no binaries shipped (verified 2026-12-03); the commercial product has different terms |

Bucket requirements: S3 API with strong read-after-write and list consistency (Thanos depends on it), path-style
addressing, the internal CA bundle, multipart upload, versioning, lifecycle, quota, and Object Lock if available.

## 3.5 What not to do

- Don't put the Prometheus TSDB on NFS (not supported; corruption risk). Confirm a block storage class exists.
- Don't promise storage savings from downsampling.
- Don't drop labels at scrape to cut cardinality without aggregating first (page 1, B2).
