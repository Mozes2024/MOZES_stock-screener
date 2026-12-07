"""Offline contract tests; CLI tests stub all market data access."""

import json
import os
import pickle
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import generate_breakout_signals_for_sp500 as exporter
from generate_breakout_signals_for_sp500 import _write_output, build_signal_entry
from src.screening.signal_engine import score_buy_signal


def raw_signal(score=124.3, vcp=None):
    return {
        "ticker": "TEST", "score": score, "phase": 2, "current_price": 100,
        "stop_loss": 95, "risk_reward_ratio": 3, "entry_quality": "Good",
        "breakout_price": 99, "reasons": ["Strong trend"],
        "details": {"rs_slope": 0.123, "vcp_data": vcp or {}},
    }


@pytest.fixture
def contract_fixture():
    return json.loads((Path(__file__).parent / "fixtures/breakout_contract.json").read_text(encoding="utf-8"))


def test_shared_fixture_matches_actual_producer(contract_fixture):
    entries = [build_signal_entry(i, signal) for i, signal in enumerate(contract_fixture["source_signals"], 1)]
    assert entries == contract_fixture["feed"]["top_signals"]


@pytest.fixture
def frozen_clock(monkeypatch):
    instant = datetime(2026, 10, 23, 16, 42, 15, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return instant.replace(tzinfo=None)

    monkeypatch.setattr(exporter, "datetime", FrozenDateTime)
    return instant


@pytest.fixture
def structured_scan(contract_fixture):
    return {
        "spy_analysis": {"phase": 2, "current_price": 500},
        "breadth": {"phase_2_pct": 45},
        "results": {"error_rate": 0},
        "buy_signals": contract_fixture["source_signals"],
    }


def test_run_from_pickle_exports_ranked_contract(tmp_path, frozen_clock, structured_scan, contract_fixture):
    output = tmp_path / "feed.json"
    assert exporter.run_from_pickle(SimpleNamespace(output=output, min_score=107), structured_scan)
    actual = json.loads(output.read_text(encoding="utf-8"))
    tickers = ["MAX", "CONFIRMED", "PARTIAL", "LEGACY"]
    entries = {entry["ticker"]: entry for entry in contract_fixture["feed"]["top_signals"]}
    assert actual == {
        "scan_date": "2026-10-23",
        "generated": "2026-10-23 16:42:15",
        "converted_at": "2026-10-23 16:42 UTC",
        "market_regime": "RISK-ON (Strong)",
        "breakout_score_max": 125,
        "total_buy_signals": 4,
        "phase2_pct": 45,
        "top_signals_count": 4,
        "top_signals": [dict(entries[ticker], rank=rank) for rank, ticker in enumerate(tickers, 1)],
    }
    assert [entry["breakout_score"] for entry in actual["top_signals"]] == [125, 124.3, 116.8, 107.8]
    for entry, expected in zip(actual["top_signals"], (True, True, False, False), strict=True):
        assert entry["has_vcp"] is expected
        assert entry["vcp_confirmed"] is expected


@pytest.mark.parametrize("scan_override, min_score", [
    ({"results": {"error_rate": 0.06}}, 107),
    ({"spy_analysis": {"phase": 2, "current_price": float("nan")}}, 107),
    ({}, 126),
], ids=["excessive-errors", "invalid-benchmark", "no-qualifying-signals"])
def test_run_from_pickle_preserves_good_feed(tmp_path, frozen_clock, structured_scan, scan_override, min_score):
    output = tmp_path / "feed.json"
    assert exporter.run_from_pickle(SimpleNamespace(output=output, min_score=107), structured_scan)
    original = output.read_bytes()
    assert not exporter.run_from_pickle(
        SimpleNamespace(output=output, min_score=min_score), {**structured_scan, **scan_override},
    )
    assert output.read_bytes() == original


def test_stale_cache_is_not_deserialized(tmp_path, monkeypatch, frozen_clock):
    cache = tmp_path / "scan.pkl"
    cache.touch()
    stale = (frozen_clock - timedelta(hours=7)).timestamp()
    os.utime(cache, (stale, stale))
    monkeypatch.setattr(exporter, "STRUCTURED_SCAN_PATH", cache)

    def unexpected_load(*args, **kwargs):
        pytest.fail("Tried to deserialize a stale structured scan")

    monkeypatch.setattr(exporter.pickle, "load", unexpected_load)
    assert exporter.load_structured_scan() is None


@pytest.mark.parametrize("hours_ago,accepted", [(2, True), (5, True), (7, False), (-1, False), (None, False)])
def test_checkout_mtime_does_not_override_generation_age(tmp_path, monkeypatch, frozen_clock, hours_ago, accepted):
    cache = tmp_path / "scan.pkl"
    payload = {"generated": (frozen_clock - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")} if hours_ago is not None else {}
    cache.write_bytes(pickle.dumps(payload))
    checkout = frozen_clock.timestamp()
    os.utime(cache, (checkout, checkout))
    monkeypatch.setattr(exporter, "STRUCTURED_SCAN_PATH", cache)
    assert (exporter.load_structured_scan(max_age_hours=5) is not None) is accepted


@pytest.mark.parametrize("fallback_succeeds", [True, False])
def test_stale_cache_falls_back_without_republishing_old_feed(tmp_path, monkeypatch, frozen_clock, fallback_succeeds):
    cache = tmp_path / "scan.pkl"
    cache.write_bytes(pickle.dumps({"generated": (frozen_clock - timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S")}))
    checkout = frozen_clock.timestamp()
    os.utime(cache, (checkout, checkout))
    output = tmp_path / "feed.json"
    old_feed = b'{"scan_date":"2026-10-22","top_signals_count":1}'
    output.write_bytes(old_feed)
    monkeypatch.setattr(exporter, "STRUCTURED_SCAN_PATH", cache)
    monkeypatch.setattr(sys, "argv", ["exporter", "--output", str(output), "--max-age", "6"])
    monkeypatch.setattr(exporter, "run_from_pickle", lambda *args: pytest.fail("Published stale structured data"))

    def fallback(args):
        return fallback_succeeds and _write_output(Path(args.output), [raw_signal()], "RISK-ON", {})

    monkeypatch.setattr(exporter, "run_full_scan", fallback)
    with pytest.raises(SystemExit) as status:
        exporter.main()
    assert status.value.code == (0 if fallback_succeeds else 1)
    if fallback_succeeds:
        assert json.loads(output.read_bytes())["scan_date"] == "2026-10-23"
    else:
        assert output.read_bytes() == old_feed


@pytest.mark.parametrize("vcp,confirmed", [
    ({"confirmed": True, "quality": 80, "pattern": "3 contractions"}, True),
    ({"confirmed": False, "quality": 28.3, "pattern": "1 contraction"}, False),
    ({"confirmed": False, "quality": 75}, False),
    ({"quality": 90, "pattern": "VCP confirmed"}, False),
    ({"confirmed": "true", "quality": 90}, False),
    ({"confirmed": 1, "quality": 90}, False),
    ({}, False),
])
def test_export_requires_explicit_boolean_confirmation(vcp, confirmed):
    entry = build_signal_entry(7, raw_signal(vcp=vcp))
    assert entry["has_vcp"] is confirmed
    assert entry["vcp_confirmed"] is confirmed
    assert entry["vcp_quality"] == vcp.get("quality", 0)
    assert entry["vcp_desc"] == vcp.get("pattern", "")
    assert {k: entry[k] for k in ("rank", "stop_loss", "risk", "reward", "risk_reward", "rs", "entry_quality")} == {
        "rank": 7, "stop_loss": 95, "risk": 5, "reward": 15,
        "risk_reward": 3, "rs": 0.123, "entry_quality": "Good",
    }


@pytest.mark.parametrize("score", [100, 124.3, 125])
def test_raw_source_scale_survives_json(tmp_path, score):
    output = tmp_path / "feed.json"
    assert _write_output(output, [raw_signal(score)], "RISK-ON", {"phase_2_pct": 40})
    feed = json.loads(output.read_text(encoding="utf-8"))
    assert feed["breakout_score_max"] == 125
    assert feed["top_signals"][0]["breakout_score"] == score


def scored_signal(vcp, fundamentals=None):
    close = pd.Series(np.linspace(50, 100, 260), index=pd.bdate_range("2025-01-01", periods=260))
    prices = pd.DataFrame({"Close": close, "Open": close, "High": close * 1.01,
                           "Low": close * 0.99, "Volume": 1_000_000})
    return score_buy_signal("TEST", prices, 100, {
        "phase": 2, "sma_50": 95, "sma_150": 85, "sma_200": 80,
        "slope_50": 0.08, "slope_200": 0.05,
        "distance_from_50sma": 5, "distance_from_200sma": 25,
        "week_52_high": 101, "week_52_low": 49,
    }, close, fundamentals=fundamentals, vcp_data=vcp)


@pytest.mark.parametrize("confirmed,quality,bonus", [(True, 85, 5), (True, 65, 3), (True, 55, 1), (False, 28.3, 0), (False, 75, 0)])
def test_engine_preserves_confirmation_without_changing_scores(confirmed, quality, bonus):
    result = scored_signal({"is_vcp": confirmed, "vcp_quality": quality,
                            "contraction_count": 1, "pattern_details": "synthetic"})
    baseline = scored_signal(None)
    assert result["details"]["vcp_data"]["confirmed"] is confirmed
    assert result["details"]["vcp_bonus"] == bonus
    assert result["score"] == round(baseline["score"] + bonus, 1)
    for field in ("stop_loss", "entry_quality", "risk_reward_ratio", "phase"):
        assert result[field] == baseline[field]
    assert build_signal_entry(1, result)["vcp_confirmed"] is confirmed

def _fundamentals(quarters, *, revenue_yoy=None, eps_yoy=20):
    return {
        "quarterly_revenue": dict(zip(("2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31"), quarters)),
        "revenue_yoy_change": revenue_yoy,
        "eps_yoy_change": eps_yoy,
        "inventory_qoq_change": 0,
    }


@pytest.mark.parametrize("missing", [float("nan"), float("inf"), float("-inf"), None, pd.NA])
@pytest.mark.parametrize("yoy", [None, 12])
def test_missing_latest_revenue_uses_only_finite_yoy(missing, yoy):
    result = scored_signal(None, _fundamentals([100, 96, 94, missing], revenue_yoy=yoy))
    baseline = scored_signal(None, _fundamentals([]))
    points = 0 if yoy is None else 9
    assert result["details"]["fundamental_score"] == baseline["details"]["fundamental_score"] + points
    assert result["score"] == pytest.approx(baseline["score"] + points)
    feed_reasons = build_signal_entry(1, result)["reasons"]
    assert any(("Revenue data unavailable" if yoy is None else "Revenue: 12% YoY") in reason
               for reason in feed_reasons)
    assert not any("nan%" in reason or "inf%" in reason for reason in result["reasons"])


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), pd.NA])
def test_nonfinite_yoy_revenue_and_eps_follow_existing_missing_data_behavior(bad):
    result = scored_signal(None, _fundamentals([], revenue_yoy=bad, eps_yoy=bad))
    baseline = scored_signal(None, _fundamentals([], eps_yoy=None))
    assert result["details"]["fundamental_score"] == baseline["details"]["fundamental_score"]
    assert result["score"] == baseline["score"]
    assert result["reasons"] == baseline["reasons"]


@pytest.mark.parametrize("quarters,revenue_points,reason", [
    ([100, 110, 121, 133.1], 15, "3Q avg 10.0%"),
    ([100, 105, 110.25, 115.7625], 7.5, "3Q avg 5.0%"),
    ([100, 100, 100, 97], -15, "Recent decline -3.0%"),
    ([0, 100, 100, 100], 0, "3Q avg 0.0%"),
])
def test_finite_revenue_preserves_points_reasons_and_zero_denominator(quarters, revenue_points, reason):
    result = scored_signal(None, _fundamentals(quarters, revenue_yoy=100))
    baseline = scored_signal(None, _fundamentals([]))
    assert result["details"]["fundamental_score"] == pytest.approx(
        baseline["details"]["fundamental_score"] + revenue_points
    )
    assert result["score"] == pytest.approx(baseline["score"] + revenue_points)
    assert any(reason in text for text in result["reasons"])


def test_older_missing_quarter_does_not_hide_a_verified_latest_decline():
    result = scored_signal(None, _fundamentals([100, None, 100, 97], revenue_yoy=12))
    baseline = scored_signal(None, _fundamentals([]))
    assert result["details"]["fundamental_score"] == baseline["details"]["fundamental_score"] + 9 - 15
    assert any("Recent decline -3.0%" in text for text in result["reasons"])
    assert any("12% YoY" in text for text in result["reasons"])
