# 2. Tiered retention and age-off, with storage impact

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** a retention design for the targets (full resolution 3 months, downsampled 6 months, further reduced
12 months, longer if affordable), what it costs, and the limits that keep it bounded.

## 2.1 The design

| Tier | Resolution | Kept | Where |
|---|---|---|---|
| Local | raw (scrape interval) | **15 days** (or `retentionSize`, whichever first) | each Prometheus, PersistentVolume |
| Raw | raw | **90 days** | object storage (Thanos) |
| Downsampled | **5-minute** aggregates | **180 days** | object storage |
| Reduced | **1-hour** aggregates | **365 days**; extend after the pilot (2.4) | object storage |

**Mechanism (Thanos).** The compactor builds 5-minute blocks for data older than 40 hours and 1-hour blocks for data
older than 10 days, and deletes per resolution:
`--retention.resolution-raw=90d --retention.resolution-5m=180d --retention.resolution-1h=365d`
(unset or `0d` = kept forever). Blocks are deleted whole by their end time, so real raw retention is ~90-104 days.

**Caveats from Thanos's documentation:**
- Downsampling *"doesn't save you any space"*; downsampled blocks are added **alongside** raw. Keeping all
  resolutions "can increase the size of your storage a bit (~3x)".
- Once raw is deleted, you **cannot zoom into** older periods at full resolution: queries over months 4-6 see 5-minute
  points, over months 7-12 hourly points. Thanos also advises keeping retention equal across resolutions to avoid
  surprises; the tiers here are a deliberate trade-off.

**So what are the tiers for?** Not saving storage. They make long-range queries fast (a 12-month dashboard reads
hourly points, not millions of raw samples) and they **bound** the raw footprint. The comparison that matters:

| Plan (500,000 series, 3 B/sample on disk) | Live data in object storage |
|---|---|
| Raw only, kept 365 days (no tiers) | 1.6 TB |
| Tiered 90 / 180 / 365 (planning model) | 1.8 TB |
| Tiered 90 / 180 / 365 (documented-typical model) | 2.7 TB |

**Recommendation:** the tiered plan, because 12-month dashboards over raw data are slow and expensive to query; but
present it as a query-performance decision, and keep the raw-365 option open if the pilot shows similar cost.

## 2.2 Storage impact

**Formula (Prometheus documentation):** raw bytes per day = samples/s × 86,400 × **on-disk** bytes per sample.
Downsampled tiers use three models, because Thanos publishes no size ratios:

| Model | 5 m / raw | 1 h / raw | Use |
|---|---|---|---|
| documented-typical | 1.0 | 1.0 | size the limit on this |
| planning | 1.0 | 0.4 | working estimate |
| sample-count | ~1.0 at 30 s scrape | ~0.22 | speculative lower bound |

**On top of the live data:**
- **Backup versioning** (page 4): every compaction and every age-off deletes objects, which become non-current
  versions kept 30 days. Steady state adds roughly **+35-50%**.
- **HA pair:** two Prometheus replicas upload two copies (×2) unless the compactor deduplicates them (vertical
  compaction, which Thanos documents as having irreversible risks: decide deliberately).
- **Growth:** series growth over 12 months (new models, users, keys) multiplies everything.

**Worked estimates** (30 s scrape, **3 B/sample on disk**, one copy, 30-day versioning, no growth;
`scripts/prom_retention_estimate.py`):

| Active series | Raw / day | Tiered live (sample → planning → typical) | Planning + versioning | Limit ×1.3 (planning → typical) | Raw-only 365 d | Local volume per Prometheus |
|---|---|---|---|---|---|---|
| 100,000 | 0.86 GB | 303 → 359 → 549 GB | 536 GB | 0.70 → 0.96 TB | 315 GB | 16 GB |
| 500,000 | 4.3 GB | 1.5 → 1.8 → 2.7 TB | 2.7 TB | 3.5 → 4.8 TB | 1.6 TB | 82 GB |
| 2,000,000 | 17.3 GB | 6.1 → 7.2 → 11.0 TB | 10.7 TB | 13.9 → 19.3 TB | 6.3 TB | 327 GB |

Run with the Project's numbers: `python3 scripts/prom_retention_estimate.py --series <N> --samples-per-second <S>
--bytes-per-sample <on-disk B> [--object-copies 2] [--growth-per-month 0.05]`. The ×1.3 headroom is a judgement call.

## 2.3 Storage limits (keeping it bounded)

| Where | Limit | How |
|---|---|---|
| Local Prometheus | 15 days or ~80% of the volume, whichever first | `retention: 15d`, `retentionSize` ≈ 80% of the PersistentVolume (with the sidecar, local blocks stay 2-hour blocks, each with its own index: size on on-disk bytes/sample) |
| Object storage | the calculator's limit (documented-typical model, with growth) | bucket quota; alerts at 70% and 85%. **A full bucket is silent data loss**: uploads fail and the local copy ages out after 15 days, so the alerts are mandatory |
| Cardinality (the real cost driver) | per-job series budgets | **alert first** on `prometheus_target_scrapes_exceeded_sample_limit_total` and series growth; enforce `sample_limit` only with care: exceeding it **drops the whole scrape** (itself a "metrics lost" cause) |

## 2.4 Pilot and longer retention

Run the tiers for **5-6 weeks** (1-hour blocks only appear after the 14-day compactions, ~2-4 weeks in), then measure
real block sizes per resolution (`thanos tools bucket inspect`), replace the model ratios with measured ones, and set
the quota. **Then decide 365 vs 730 days for the 1-hour tier:** each extra year adds 1h-ratio × raw/day × 365
(e.g. +0.35 to +1.6 TB at 500,000 series).

**Usage numbers are a separate question** (page 1, B6): keep exact usage records outside Prometheus if a source exists;
for long-lived usage trends in Prometheus, recording rules that aggregate by team and model (few series) are cheap at
any resolution.
