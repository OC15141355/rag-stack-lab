import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("est", ROOT / "scripts/prom_retention_estimate.py")
est = importlib.util.module_from_spec(spec)
spec.loader.exec_module(est)

BASE = dict(series=30_000, samples_per_second=1_000, bytes_per_sample=2, raw_days=90, d5m_days=180, d1h_days=365)


def test_raw_tier_is_the_prometheus_formula():
    e = est.estimate(**BASE)   # 1,000/s x 86,400 x 2 B = 172.8 MB/day
    assert e["raw_bytes_per_day"] == pytest.approx(172_800_000)
    for m in e["models"].values():
        assert m["tiers_bytes"]["raw"] == pytest.approx(172_800_000 * 90)


def test_scrape_interval_is_derived_from_series_and_rate():
    assert est.estimate(**BASE)["inputs"]["scrape_interval_s"] == pytest.approx(30)
    e = est.estimate(**BASE, scrape_interval_s=60)
    assert e["warnings"] and "disagrees" in e["warnings"][0]


def test_documented_typical_keeps_every_tier_at_raw_size():
    m = est.estimate(**BASE, noncurrent_days=0, delete_delay_days=0)["models"]["documented-typical"]
    assert m["live_bytes"] == pytest.approx(172_800_000 * (90 + 180 + 365))
    assert m["versioning_bytes"] == 0


def test_sample_count_is_not_capped_at_slow_scrapes():
    r = est.ratios(60, 2.0, 0.15)["sample-count"]["5m"]
    assert r == pytest.approx(0.15 + 0.85 * 2.0)            # 1.85: aggregates outweigh 5 raw samples per 5 min


def test_tiers_are_not_a_saving_versus_a_year_of_raw():
    e = est.estimate(**BASE)
    raw_year = e["raw_only_longest"]["live_bytes"]
    assert e["models"]["documented-typical"]["live_bytes"] > raw_year
    assert e["models"]["planning"]["live_bytes"] > 0.9 * raw_year


def test_versioning_and_copies_and_growth_add_up():
    one = est.estimate(**BASE)["models"]["planning"]
    two = est.estimate(**BASE, object_copies=2)["models"]["planning"]
    assert two["live_bytes"] == pytest.approx(2 * one["live_bytes"])
    assert one["versioning_bytes"] > 0.3 * one["live_bytes"]      # backup versioning is not small
    grown = est.estimate(**BASE, growth_per_month=0.05)["models"]["planning"]
    assert grown["month12_bytes"] == pytest.approx(one["total_bytes"] * 1.05 ** 12)
    assert grown["limit_bytes"] == pytest.approx(grown["month12_bytes"] * 1.3)


def test_local_volume_covers_retention_plus_wal_with_headroom():
    e = est.estimate(**BASE, local_days=15, replicas=2)
    local = 172_800_000 * 15 + 1_000 * 3 * 3600 * 2
    assert e["local_prometheus_bytes_per_replica"] == pytest.approx(local)
    assert e["local_prometheus_volume_bytes_per_replica"] == pytest.approx(local / 0.8)
    assert e["local_prometheus_total_bytes"] == pytest.approx(local * 2)


@pytest.mark.parametrize("bad", [dict(series=0), dict(raw_days=200)])
def test_rejects_bad_inputs(bad):
    with pytest.raises(ValueError):
        est.estimate(**{**BASE, **bad})


def test_cli_prints_all_models_and_raw_comparison(capsys):
    assert est.main(["--series", "30000", "--samples-per-second", "1000", "--bytes-per-sample", "2"]) == 0
    out = capsys.readouterr().out
    for s in ("documented-typical", "planning", "sample-count", "raw only", "versioning", "Local Prometheus"):
        assert s in out
    assert est.main(["--series", "1", "--samples-per-second", "1", "--bytes-per-sample", "1", "--raw-days", "400"]) == 2


def test_projection_scales_user_series_by_users_and_the_rest_by_infrastructure():
    p = est.project(series=15_000, samples_per_second=1_500, user_series=3_000, users_measured=80, users_target=8_000,
                    other_scale=2.0)
    assert p["series"] == pytest.approx(12_000 * 2 + 3_000 * 100)
    assert p["samples_per_second"] == pytest.approx(1_500 * p["series"] / 15_000)


def test_projection_without_user_labels_scales_only_infrastructure():
    p = est.project(15_000, 1_500, 0, 80, 8_000, other_scale=3.0)
    assert p["series"] == pytest.approx(45_000)


@pytest.mark.parametrize("bad", [dict(user_series=20_000), dict(users_measured=0)])
def test_projection_rejects_bad_inputs(bad):
    args = dict(series=15_000, samples_per_second=1_500, user_series=3_000, users_measured=80, users_target=8_000)
    with pytest.raises(ValueError):
        est.project(**{**args, **bad})


def test_cli_projection(capsys):
    assert est.main(["--series", "15000", "--samples-per-second", "1500", "--bytes-per-sample", "1.3",
                     "--user-series", "3000", "--users-measured", "80", "--users-target", "8000"]) == 0
    assert "PROJECTION" in capsys.readouterr().out
    assert est.main(["--series", "15000", "--samples-per-second", "1500", "--bytes-per-sample", "1.3",
                     "--users-target", "8000"]) == 2
