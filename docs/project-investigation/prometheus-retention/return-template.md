# Return sheet: Prometheus current state (fill in, then run the estimator)

Queries are explained on [page 1](01-current-state.md). One row per Prometheus instance (and per environment).

| # | Item | How | Value |
|---|---|---|---|
| 1 | Environment / cluster | | |
| 2 | Deployed how (kube-prometheus-stack chart version / Operator / plain) | `helm list -A`, `kubectl get prometheus -A` | |
| 3 | Replicas, and `externalLabels` per replica | `kubectl get prometheus -A -o yaml` | |
| 4 | **Storage type** of the TSDB volume (emptyDir or PVC + size + storage class) | `spec.storage` / pod volumes | |
| 5 | Retention flags (time, size) | Status → Runtime & Build Info | |
| 6 | Uptime | `time() - process_start_time_seconds{job="<prom job>"}` (the Prometheus job, e.g. `kube-prometheus-stack-prometheus`) | |
| 7 | How far back data goes | `time() - prometheus_tsdb_lowest_timestamp_seconds` | |
| 8 | **Active series** | `prometheus_tsdb_head_series` | |
| 9 | **Samples per second** | `sum(rate(prometheus_tsdb_head_samples_appended_total[1h]))` | |
| 10 | **Bytes per sample on disk** (for sizing) | `prometheus_tsdb_storage_blocks_bytes / ((time() - prometheus_tsdb_lowest_timestamp_seconds) * <row 9>)` | |
| 10a | Scrape interval(s) | scrape configs; or row 8 ÷ row 9; list jobs at 15 s or faster | |
| 10b | Series churn per day | `rate(prometheus_tsdb_head_series_created_total[1d]) * 86400` | |
| 11 | Blocks size / WAL size | `prometheus_tsdb_storage_blocks_bytes`, `prometheus_tsdb_wal_storage_size_bytes` | |
| 12 | Top 10 metrics by series | `/api/v1/status/tsdb` → `seriesCountByMetricName` | |
| 13 | Top labels by value count | `/api/v1/status/tsdb` → `labelValueCountByLabelName` | |
| 14 | Duplicate / out-of-order samples (override evidence) | `sum(increase(prometheus_target_scrapes_sample_duplicate_timestamp_total[1d]))`, `..._out_of_order_total` | |
| 15 | Counter resets on usage metrics | `resets(<usage counter>[7d])` for the gateway / NIM usage counters | |
| 16 | Relabel rules that drop labels | scrape configs / ServiceMonitors: `labeldrop`, `labelkeep`, `honor_labels` | |
| 17 | Recording rules that reuse scraped metric names | `/api/v1/rules` | |
| 18 | Pushgateway in use? grouping keys | | |
| 19 | Remote write configured? to where | `spec.remoteWrite` | |
| 20 | Object storage available on-prem (S3-compatible)? which, capacity, Object Lock? | | |
| 20a | Block storage class for Prometheus (not NFS)? | `kubectl get storageclass` | |
| 20b | Clusters/environments, and allowed network directions between them (decides sidecar vs receive) | | |
| 20c | Is NIM (or any exporter) **not** scraped? | `/api/v1/targets` vs expected exporters | |
| 20d | Does Grafana read Prometheus through a Service in front of 2+ replicas? | Grafana data source URL | |
| 20e | Is there an exact per-request usage source (gateway request log or similar)? | | |
| 20f | Remote-write ingest: receiver on? rejected pushes? who pushes (collector, temporality, replicas) | `prometheus_http_requests_total{handler="/api/v1/write",code!~"2.."}`, `prometheus_tsdb_out_of_order_samples_total`, collector config | |
| 20g | Same pods scraped by two jobs? | `sum by (job) (<usage counter>)`; targets with `up == 0` | |
| 20h | Per-user labels: series carrying them; distinct users | `count({user_name!=""})`, `count(count by (user_name) ({user_name!=""}))` | |
| 20j | Samples per second by job (to size a scrape-interval change) | `sum by (job) (scrape_samples_scraped) / <job interval s>` | |
| 20i | Volume reclaim policy | `kubectl get pv <volume> -o jsonpath='{.spec.persistentVolumeReclaimPolicy}'` (Delete = history goes with the claim) | |
| 21 | Which dashboards/reports need 12-month history (names) | | |

Then: `python3 scripts/prom_retention_estimate.py --series <8> --samples-per-second <9> --bytes-per-sample <10> [--object-copies 2] [--growth-per-month <g>]`
(see [page 2](02-retention-strategy.md)).
