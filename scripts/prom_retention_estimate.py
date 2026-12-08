#!/usr/bin/env python3
"""Estimate Prometheus + Thanos storage for a tiered retention plan (stdlib only).

Inputs come from the return sheet (docs/project-investigation/prometheus-retention/return-template.md): active series,
samples/s and ON-DISK bytes per sample (blocks bytes / (retained seconds x samples/s), which includes the index; the
chunk-only figure from compaction metrics understates disk by ~4x at lab scale).

Thanos publishes no size ratios for downsampled blocks ("only slightly smaller or relatively similar size to raw
blocks"; keeping all resolutions "can increase the size of your storage a bit (~3x)"), so three models are reported:
  - documented-typical : a 5m or 1h block is as large as the raw block for the same span (ratio 1.0). Size on this.
  - planning           : 5m 1.0, 1h 0.4 (a conservative floor).
  - sample-count       : 5 aggregates per series per bucket at --aggregate-bytes-factor x raw bytes, plus an index
                         share that does not shrink. Speculative lower bound; NOT capped (can exceed 1.0 at slow scrapes).
Also reported: raw-only for the longest retention (no tiers), for an honest comparison; the object-versioning overhead
of the backup design (deleted objects kept --noncurrent-days, plus --delete-delay-days); object copies (an HA pair
uploads twice unless the compactor deduplicates); 12-month series growth. Headroom (default 1.3) is a judgement call.
Re-size after a pilot measures real block sizes (`thanos tools bucket inspect`; 1h blocks appear after ~2-4 weeks).
"""
import argparse
import json
import sys

AGGREGATES = 5          # count, sum, min, max, counter (Thanos downsampling)
DAY = 86_400
COMPACTION_REWRITES = 3  # raw bytes rewritten 2h->8h->2d->14d; each rewrite deletes the sources


def ratios(scrape_interval_s: float, aggregate_bytes_factor: float, index_share: float) -> dict:
    chunk = 1 - index_share
    return {
        "documented-typical": {"5m": 1.0, "1h": 1.0},
        "planning": {"5m": 1.0, "1h": 0.4},
        "sample-count": {
            "5m": index_share + chunk * AGGREGATES * aggregate_bytes_factor / (300 / scrape_interval_s),
            "1h": index_share + chunk * AGGREGATES * aggregate_bytes_factor / (3600 / scrape_interval_s),
        },
    }


def estimate(series: float, samples_per_second: float, bytes_per_sample: float, raw_days: int, d5m_days: int,
             d1h_days: int, scrape_interval_s: float | None = None, local_days: int = 15, replicas: int = 2,
             object_copies: int = 1, aggregate_bytes_factor: float = 2.0, index_share: float = 0.15,
             noncurrent_days: int = 30, delete_delay_days: float = 2, growth_per_month: float = 0.0,
             headroom: float = 1.3) -> dict:
    if min(series, samples_per_second, bytes_per_sample) <= 0:
        raise ValueError("series, samples/s and bytes/sample must be positive")
    if not raw_days <= d5m_days <= d1h_days:
        raise ValueError("retention must not shrink with coarser resolution (raw <= 5m <= 1h)")
    derived_interval = series / samples_per_second
    warnings = []
    if scrape_interval_s is None:
        scrape_interval_s = derived_interval
    elif abs(scrape_interval_s - derived_interval) / derived_interval > 0.25:
        warnings.append(f"--scrape-interval {scrape_interval_s}s disagrees with series/samples-per-second "
                        f"({derived_interval:.1f}s): mixed scrape intervals or a wrong input")
    raw_per_day = samples_per_second * DAY * bytes_per_sample
    growth_12m = (1 + growth_per_month) ** 12
    out = {"inputs": {"series": series, "samples_per_second": samples_per_second, "bytes_per_sample": bytes_per_sample,
                      "scrape_interval_s": round(scrape_interval_s, 2), "raw_days": raw_days, "d5m_days": d5m_days,
                      "d1h_days": d1h_days, "local_days": local_days, "replicas": replicas,
                      "object_copies": object_copies, "noncurrent_days": noncurrent_days,
                      "growth_per_month": growth_per_month},
           "raw_bytes_per_day": raw_per_day, "warnings": warnings, "models": {}}
    for name, r in ratios(scrape_interval_s, aggregate_bytes_factor, index_share).items():
        d5m, d1h = raw_per_day * r["5m"], raw_per_day * r["1h"]
        tiers = {"raw": raw_per_day * raw_days, "5m": d5m * d5m_days, "1h": d1h * d1h_days}
        live = sum(tiers.values()) * object_copies
        # Bytes deleted per day in steady state become non-current versions: compaction sources + age-off per tier,
        # plus the 5m rewrite as 5m blocks compact. Held for noncurrent_days (versioning) + delete-delay.
        deleted_per_day = (raw_per_day * (COMPACTION_REWRITES + 1) + d5m * 2 + d1h) * object_copies
        versioning = deleted_per_day * (noncurrent_days + delete_delay_days)
        now = live + versioning
        out["models"][name] = {"ratios": r, "tiers_bytes": tiers, "live_bytes": live, "versioning_bytes": versioning,
                               "total_bytes": now, "month12_bytes": now * growth_12m,
                               "limit_bytes": now * growth_12m * headroom,
                               "per_extra_year_of_1h_bytes": d1h * 365 * object_copies}
    raw_only = raw_per_day * d1h_days * object_copies
    out["raw_only_longest"] = {"days": d1h_days, "live_bytes": raw_only,
                               "versioning_bytes": raw_per_day * (COMPACTION_REWRITES + 1) * object_copies
                               * (noncurrent_days + delete_delay_days)}
    # Local TSDB per replica: with the Thanos sidecar local compaction is off (blocks stay 2h, each with its own
    # index), so size on the on-disk bytes/sample; WAL ~3h. retentionSize at ~80% of the volume.
    local = raw_per_day * local_days + samples_per_second * 3 * 3600 * bytes_per_sample
    out["local_prometheus_bytes_per_replica"] = local * growth_12m
    out["local_prometheus_volume_bytes_per_replica"] = local * growth_12m / 0.8
    out["local_prometheus_total_bytes"] = local * growth_12m * replicas
    return out


def project(series: float, samples_per_second: float, user_series: float, users_measured: float,
            users_target: float, other_scale: float = 1.0) -> dict:
    """Project a target environment from a measured one when the target cannot be measured.

    Series carrying per-user labels (e.g. user_name, user_email) scale with the number of users; the rest scales with
    infrastructure (pods, models, replicas): other_scale. Samples/s scales with series (same scrape intervals).
    This is a planning estimate, not a measurement: per-user series depend on how many users are active per scrape
    window and which endpoints they use."""
    if not 0 <= user_series <= series:
        raise ValueError("user-labelled series must be between 0 and the total series")
    if min(users_measured, users_target, other_scale) <= 0:
        raise ValueError("users and scale must be positive")
    user_factor = users_target / users_measured
    projected = (series - user_series) * other_scale + user_series * user_factor
    return {"series": projected, "samples_per_second": samples_per_second * projected / series,
            "user_series_share_measured": user_series / series, "user_factor": user_factor,
            "user_series_projected": user_series * user_factor}


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(n) < 1000:
            return f"{n:,.1f} {unit}"
        n /= 1000
    return f"{n:,.1f} EB"


def report(e: dict) -> str:
    i = e["inputs"]
    lines = [f"Inputs: {i['series']:,.0f} series, {i['samples_per_second']:,.0f} samples/s (scrape {i['scrape_interval_s']}s), "
             f"{i['bytes_per_sample']} B/sample on disk; tiers raw {i['raw_days']}d / 5m {i['d5m_days']}d / 1h {i['d1h_days']}d; "
             f"object copies {i['object_copies']}; versions kept {i['noncurrent_days']}d; growth {i['growth_per_month']:.0%}/month",
             f"Raw data per day: {human(e['raw_bytes_per_day'])}"]
    lines += [f"WARNING: {w}" for w in e["warnings"]] + [""]
    for name, m in e["models"].items():
        t = m["tiers_bytes"]
        lines.append(f"[{name}]  ratio 5m {m['ratios']['5m']:.2f}, 1h {m['ratios']['1h']:.2f}")
        lines.append(f"  raw {human(t['raw'])} + 5m {human(t['5m'])} + 1h {human(t['1h'])} = live {human(m['live_bytes'])}"
                     f"; + versioning {human(m['versioning_bytes'])} = {human(m['total_bytes'])}")
        lines.append(f"  at month 12: {human(m['month12_bytes'])} -> limit {human(m['limit_bytes'])} (x1.3, judgement)"
                     f"; each extra year of 1h: +{human(m['per_extra_year_of_1h_bytes'])}")
    r = e["raw_only_longest"]
    lines.append(f"[raw only, {r['days']}d, no tiers]  live {human(r['live_bytes'])}; + versioning {human(r['versioning_bytes'])}")
    lines += ["", f"Local Prometheus per replica ({i['local_days']}d + WAL, month 12): {human(e['local_prometheus_bytes_per_replica'])}"
              f" -> volume {human(e['local_prometheus_volume_bytes_per_replica'])}; x{i['replicas']} replicas"
              f" = {human(e['local_prometheus_total_bytes'])}"]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--series", type=float, required=True)
    ap.add_argument("--samples-per-second", type=float, required=True)
    ap.add_argument("--bytes-per-sample", type=float, required=True, help="ON-DISK bytes/sample incl. index")
    ap.add_argument("--scrape-interval", type=float, default=None, help="default: series / samples-per-second")
    ap.add_argument("--raw-days", type=int, default=90)
    ap.add_argument("--d5m-days", type=int, default=180)
    ap.add_argument("--d1h-days", type=int, default=365)
    ap.add_argument("--local-days", type=int, default=15)
    ap.add_argument("--replicas", type=int, default=2)
    ap.add_argument("--object-copies", type=int, default=1, help="2 for an HA pair without compactor dedup")
    ap.add_argument("--noncurrent-days", type=int, default=30)
    ap.add_argument("--growth-per-month", type=float, default=0.0)
    ap.add_argument("--aggregate-bytes-factor", type=float, default=2.0)
    ap.add_argument("--index-share", type=float, default=0.15)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--user-series", type=float, help="projection: series that carry per-user labels (measured)")
    ap.add_argument("--users-measured", type=float, help="projection: distinct users in the measured environment")
    ap.add_argument("--users-target", type=float, help="projection: users expected in the target environment")
    ap.add_argument("--other-scale", type=float, default=1.0, help="projection: infrastructure scale for other series")
    a = ap.parse_args(argv)
    proj = None
    if a.user_series is not None or a.users_target is not None:
        if None in (a.user_series, a.users_measured, a.users_target):
            print("error: projection needs --user-series, --users-measured and --users-target", file=sys.stderr)
            return 2
        try:
            proj = project(a.series, a.samples_per_second, a.user_series, a.users_measured, a.users_target, a.other_scale)
        except ValueError as ex:
            print(f"error: {ex}", file=sys.stderr)
            return 2
        a.series, a.samples_per_second = proj["series"], proj["samples_per_second"]
    try:
        e = estimate(a.series, a.samples_per_second, a.bytes_per_sample, a.raw_days, a.d5m_days, a.d1h_days,
                     a.scrape_interval, a.local_days, a.replicas, a.object_copies, a.aggregate_bytes_factor,
                     a.index_share, a.noncurrent_days, 2, a.growth_per_month)
    except ValueError as ex:
        print(f"error: {ex}", file=sys.stderr)
        return 2
    if proj:
        e["projection"] = proj
    head = ("" if not proj else f"PROJECTION (planning estimate, not a measurement): {proj['user_series_share_measured']:.0%} of "
            f"measured series carry user labels, scaled x{proj['user_factor']:,.1f}; other series x{a.other_scale} -> "
            f"{proj['series']:,.0f} series, {proj['samples_per_second']:,.0f} samples/s\n\n")
    print(json.dumps(e, indent=2) if a.json else head + report(e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
