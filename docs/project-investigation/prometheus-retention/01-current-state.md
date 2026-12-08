# 1. Current state: how to measure it, and why metrics are "overridden" and "lost"

> **[MACRO: Page Properties]** Status DRAFT · Owner <author> · Last updated <date>

**Purpose:** answer the ticket's current-state questions with numbers, and identify the **candidate** root causes of the
two symptoms (usage statistics that look overridden; metrics lost when Prometheus restarts), each with a query that
confirms or rules it out. Every query below was run against a lab Prometheus on 2026-12-03. **The lab proves each
mechanism; which one applies at the Project is confirmed in phase 0** by filling the [return sheet](return-template.md).

## 1.1 What is stored, and how fast it grows

Run in Prometheus (Explore or `/api/v1/query`). Replace `<prom job>` with the Prometheus job name (in
kube-prometheus-stack it is the service name, e.g. `kube-prometheus-stack-prometheus`, not `prometheus`).

| Question | Query | Lab value |
|---|---|---|
| Active series now | `prometheus_tsdb_head_series` | 914 |
| Ingestion rate (samples/s) | `sum(rate(prometheus_tsdb_head_samples_appended_total[1h]))` | 61 |
| Scrape interval (effective) | active series ÷ samples/s (or the scrape configs; note any jobs at 15 s or faster) | ~15 s |
| **Bytes per sample on disk** (includes the index) | `prometheus_tsdb_storage_blocks_bytes / ((time() - prometheus_tsdb_lowest_timestamp_seconds) * <samples/s>)` | **3.7** |
| Bytes per sample in chunks only (excludes the index) | `rate(prometheus_tsdb_compaction_chunk_size_bytes_sum[6h]) / rate(prometheus_tsdb_compaction_chunk_samples_sum[6h])` | 1.03 |
| Size of persisted blocks | `prometheus_tsdb_storage_blocks_bytes` | 20.9 MB |
| Size of the write-ahead log | `prometheus_tsdb_wal_storage_size_bytes` | 10.0 MB |
| How far back data goes | `time() - prometheus_tsdb_lowest_timestamp_seconds` | 26 h |
| Uptime | `time() - process_start_time_seconds{job="<prom job>"}` | 26 h |
| Series churn (new series per day) | `rate(prometheus_tsdb_head_series_created_total[1d]) * 86400` | (low in the lab) |
| Data deleted early by the size limit | `increase(prometheus_tsdb_size_retentions_total[7d])` | 0 |
| Which metrics and labels cost most | `/api/v1/status/tsdb` → `seriesCountByMetricName`, `labelValueCountByLabelName` | |

**Use the on-disk bytes per sample for sizing.** The chunk-only figure leaves out the index; in the lab the on-disk
figure was 3.6× higher (lab scale exaggerates the index share; at the Project expect roughly 1.5-3 B/sample).

**Growth rate.** Disk per day ≈ samples/s × 86,400 × on-disk bytes per sample. Record active series and samples/s
weekly for a month: series growth (new pods, models, users, virtual keys) is what grows Prometheus, not time.

Also record: storage type of the volume (`kubectl get prometheus -A -o yaml` → `spec.storage`; empty = emptyDir),
replica count and `externalLabels`, retention flags, remote write, how many clusters and environments, and which
direction network flows are allowed between them (this decides sidecar vs receive, page 3).

## 1.2 Candidate causes: "metrics lost when Prometheus restarts"

| # | Cause | Confirm with |
|---|---|---|
| A1 | **TSDB on emptyDir.** kube-prometheus-stack / the Prometheus Operator use `emptyDir` unless `storageSpec` is set; when the **pod** is recreated (reschedule, drain, upgrade, eviction), the data is gone. (A *container* restart inside the same pod keeps emptyDir data, so this shows up on pod replacement.) | `spec.storage` empty; `prometheus_tsdb_lowest_timestamp_seconds` jumps to about the new pod's start time after a pod replacement |
| A2 | **Retention rolling data off.** Chart default `retention: 10d`; the Operator's default if unset is 24h; `retentionSize` deletes early when the volume fills | the retention flags; `time() - prometheus_tsdb_lowest_timestamp_seconds` ≈ retention; `prometheus_tsdb_size_retentions_total` increasing |
| A3 | **The exporter is not scraped, or only read live.** A metric endpoint (e.g. the NIM's `/v1/metrics`) holds in-memory counters; if nothing scrapes it, "history" exists only while the pod lives. *(Reported by the owner for NIM metrics, 2026-12-01.)* | the target missing from `/api/v1/targets`; no series for the metric name |
| A4 | **Two replicas behind one Service, read directly by Grafana** (no Thanos). Each query hits one replica at random; a recently recreated replica has short history, so history appears and disappears between refreshes | Grafana's data source URL points at the Service; compare `prometheus_tsdb_lowest_timestamp_seconds` per replica |

**Reproduced in the lab (A1), 2026-12-03:** a Prometheus on emptyDir with 26 hours of data had its pod deleted once:

| | Before | After the pod was recreated |
|---|---|---|
| Persisted blocks | 20.9 MB | **0** |
| Oldest data | 26 h ago | **17 s ago** |
| Hourly history points for a usage metric (last 30 h) | 7 | **0** |

## 1.3 Candidate causes: usage statistics look "overridden"

| # | Mechanism | Symptom | Detect |
|---|---|---|---|
| B1 | **Counter reset when the exporting pod restarts** (gateway, NIM). Queries that use raw counter values (a "current value" panel, `max_over_time`, subtracting two points) show usage dropping or replaced | yesterday's total smaller than last week's | `resets(<counter>[30d]) > 0`; panels using raw counters instead of `increase()` |
| B2 | **Labels dropped at scrape/relabel** (`labeldrop`, `labelkeep`, `honor_labels`, missing pod/instance labels), so several sources write the same series | values jump between sources | scrape configs; `count by (instance, pod) (<metric>)` smaller than the number of sources; `changes()` on series that should be monotonic. (The duplicate/out-of-order sample counters catch only same-timestamp clashes, so a zero there proves little) |
| B3 | Two Prometheus replicas without distinct `externalLabels` feeding one long-term store | interleaved values | **a future risk** once a long-term store exists (phase 3 sets the labels) |
| B4 | A recording rule writing an existing metric name | the recorded series masks the scraped one | `/api/v1/rules` names that are also scraped |
| B5 | Pushgateway: a PUT replaces the whole group; the same grouping key for different jobs | last push wins | grouping keys |
| B6 | **Approximations used as totals:** `increase()`/`rate()` are reset-aware but extrapolate at the window edges; over short windows across a restart the error can be large | totals off around restarts | compare a Prometheus total with an exact source |
| B7 | **Metrics pushed in through the remote-write receiver** (e.g. an OpenTelemetry collector exporting into Prometheus). Delta-temporality counters, several collector replicas writing the same series, or collector restarts make counters jump or restart. **The scrape duplicate/out-of-order counters do not cover pushed data** | usage counters with OTel-style names misbehave while scrape checks are clean | receiver enabled (`--web.enable-remote-write-receiver`); `prometheus_http_requests_total{handler="/api/v1/write",code!~"2.."}`; `prometheus_tsdb_out_of_order_samples_total`; collector exporter temporality and replica count |
| B8 | **The same pods scraped by two jobs** (e.g. a Service and a headless Service). Dashboards summing across jobs double-count; when one job's targets go stale (`up == 0`), totals drop | totals halve or double around config changes | `sum by (job) (<usage counter>)` over the retention window; stale targets in `/api/v1/targets` |
| A2/A4 | Retention roll-off and replica alternation (1.2) also look like "overridden" history | | as above |

**Reproduced in the lab (B6, B2):**
- B6: over a **10-minute window containing a gateway restart**, `sum(increase(...[10m]))` reported 1,162 requests
  where 710 were actually sent; the gateway's request log held exactly 710 (`docs/raglab-phase-c-findings.md`, T13).
  The exact cause was not isolated (likely extrapolation across two partial series); over daily or monthly windows
  the error is much smaller. The point is not the size of the error but that Prometheus totals are approximate.
- B2: dropping per-key labels at scrape time makes identical series collide and corrupts counters (Phase C design
  review; avoided in the lab design).

**Per-user labels.** Labels such as `user_name` or `user_email` on metrics are (a) personal data kept for the whole
retention period, and (b) the dominant growth driver: every user multiplies every metric carrying them (histogram
`_bucket` series especially). Measure `count({user_name!=""})` and the distinct users
(`count(count by (user_name) ({user_name!=""}))`). Per-user usage belongs in an exact per-request store, not in
Prometheus labels; dropping or aggregating these labels is usually the single biggest sizing decision.

**Measured in non-production?** Configuration findings (retention, storage, receivers, relabelling) usually carry over
but must be confirmed; **volumes do not**. Use the projection in page 2.2 and label every figure as projected.

**Usage statistics in particular.** Prometheus is not a ledger. If an **exact per-request record** exists (a gateway
request log or similar), usage and cost reports should come from it, with Prometheus for rates, health and trends.
Whether such a source exists at the Project is a return-sheet question.

## 1.4 Lab measurement record (2026-12-03)

Lab Prometheus (Phase C proof of concept): 914 active series, ~61 samples/s, on-disk 3.7 B/sample (chunks alone 1.03),
20.9 MB blocks + 10.0 MB WAL for 26 h, retention 3 days on emptyDir. After the pod was recreated: 0 bytes of blocks,
history 17 s. Lab-scale numbers prove the method; the Project's numbers come from the return sheet.
