# 6. Why Thanos, weighed against extending the volume (native retention)

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** the evidence for proposing Thanos instead of simply raising retention on the existing Prometheus volume.
Evidence tags: **measured** (non-production environment, 2026-12), **projected** (from that measurement with
`scripts/prom_retention_estimate.py`), **documented** (vendor documentation, `docs/research/2026-12-03-…`).

## 6.1 Measured baseline (non-production)

| Item | Value | How |
|---|---|---|
| Deployment | one standalone Prometheus replica; persistent volume 500 GiB; retention 15 days, no size limit; volume reclaim policy *Delete* | configuration |
| History available | 15.3 days (equals retention: history is rolling off, not lost on restart) | `time() - prometheus_tsdb_lowest_timestamp_seconds` |
| Active series | ~14,800 | `prometheus_tsdb_head_series` |
| Samples per second | ~1,450 (average scrape ~10 s; some jobs at 5 s) | head samples appended rate |
| Bytes per sample on disk | **1.27** | 2.44 GB of blocks ÷ (15.3 days × 1,453 samples/s) |
| Blocks / WAL | 2.27 GiB / 183 MiB (peak 239 MiB) | TSDB self-metrics |
| Raw data per day | ~159 MB | 1,453 × 86,400 × 1.27 |
| **A year of raw data** | **~58 GB (54 GiB)** | same, × 365 |
| Per-user labels on metrics | present (user name and email), ~80 distinct users | `/api/v1/status/tsdb` |
| Counter resets / duplicate / out-of-order samples | none (7 days) on scraped data; pushed (remote-write) data not yet checked | page 1, B1/B2/B7 |

**At this scale the volume alone would hold a year many times over.** That is why the case for Thanos below is not
about storage.

## 6.2 Projected production

Production could not be measured. It serves ~9,000 users. Series carrying per-user labels grow with users (×111:
9,000 ÷ ~81). **Measured share of series with per-user labels: ~2-4%** (≈330-640 series). With other series scaled by
production's infrastructure (×1 to ×5 of non-production; to confirm):

| Production infrastructure vs non-production | Raw per year **with** per-user labels | Raw per year, **labels stripped** |
|---|---|---|
| ×1 | ~200-340 GB | ~57 GB |
| ×3 | ~320-450 GB | ~170 GB |
| ×5 | ~430-560 GB | ~285 GB |

A small share of series becomes the dominant cost at 9,000 users. Earlier general range (before the share was
measured):

| Share of series with user labels | Projected series | Samples/s | **Raw, 12 months** | Thanos tiered (planning model, incl. backup versioning) | Bucket limit ×1.3 |
|---|---|---|---|---|---|
| 5% | ~96,000 | ~9,500 | **~380 GB** | ~640 GB | ~840 GB |
| 10% | ~178,000 | ~17,500 | **~700 GB** | ~1.2 TB | ~1.5 TB |
| 25% | ~423,000 | ~41,500 | **~1.7 TB** | ~2.8 TB | ~3.7 TB |
| 50% | ~831,000 | ~81,500 | **~3.3 TB** | ~5.5 TB | ~7.2 TB |

Even the lowest scenario takes a year of raw data out of "comfortably on one volume". Removing or aggregating the
per-user labels (a privacy fix in its own right) would bring production back towards the non-production scale.

## 6.3 Comparison

| Criterion | Extend the volume (native retention) | Thanos (object storage) | Evidence |
|---|---|---|---|
| Storage at non-production scale | ✅ ~58 GB/year; fits | ❌ uses more (raw + downsampled tiers + versioning: ~99 GB) | measured; documented ("downsampling doesn't save you any space") |
| Storage at production scale | ⚠️ ~0.4-3.3 TB/year projected: beyond a single volume at the upper end | ✅ object storage scales independently of Prometheus | projected |
| History if the volume or claim is deleted | ❌ reclaim policy *Delete*: history is destroyed with the claim; one copy | ✅ history held in object storage with versioning and an independent replica | measured; page 4 |
| One replica | ❌ any outage is a gap; no HA | ✅ an HA pair can be added and deduplicated | measured |
| 12-month dashboards | ❌ a year of raw samples per query (slow); needs recording rules | ✅ 5-minute and 1-hour downsampled data for long ranges | documented |
| Several environments | ❌ one Prometheus each, no shared view | ✅ one querier across clusters | architecture |
| Growth without re-platforming | ❌ hits a limit, then migrates under pressure | ✅ in place | projected |
| Effort | ✅ ~8-18 person-days | ❌ ~31-59 person-days (first environment) | page 5 |
| Moving parts | ✅ none new | ❌ compactor, store gateway, querier, object storage | page 3 |

## 6.4 Recommendation

**Answers received (2026-12-10):** the per-user labels are required for business insights today (kept on the smallest
set of metrics); an **S3 tenancy is now available**; Bifrost will later capture per-user usage, so those insights can
move there. Audit logs with user identifiers go to the audit team and are not stored.

**So, in three steps:** (1) Prometheus done properly now (page 7); (2) **Thanos on the S3 tenancy as the next step**:
with the labels staying, production is projected at ~0.2-0.56 TB/year, too close to one 500 GiB volume, and the main
prerequisite (object storage) now exists; (3) once Bifrost carries per-user usage, retire the per-user labels, which
brings production back to ~57-290 GB/year.

The general rule this follows:
- **Per-user labels stripped, one cluster, no HA requirement:** native Prometheus retention on the existing volume is
  sufficient for 12 months in production (~57-290 GB/year projected) and far simpler: see page 7 for doing it properly
  (size cap, *Retain*, snapshots, recording rules, triggers to move later).
- **Per-user labels kept, or several clusters / HA / object storage available:** Thanos, as below.

The case for Thanos, when it applies: not to save storage (it uses more), but because production cannot yet be
measured and is projected to grow with ~9,000 users beyond a single volume; because history today depends on one
replica and one volume whose deletion destroys it; because 12-month dashboards need downsampled data; and because
several environments need one view.

**Use the volume as phase 1, not as the rejected option:** raise retention on the existing volume (with a size cap),
set the reclaim policy to *Retain* or schedule volume snapshots, and fix the stale targets. That stops the history
loss within days while Thanos is built.

## 6.5 What this does not claim

- That Thanos saves storage (it does not; documented).
- Production sizes as facts: they are **projected** from a non-production measurement and a user count.
- A confirmed cause for the "overridden" statistics: two mechanisms are ruled out on scraped data; pushed
  (remote-write) data and double scraping across jobs are still to check (page 1, B7/B8).
