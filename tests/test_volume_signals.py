#!/usr/bin/env python3
"""量價信號計算：重點守著舊版最嚴重的 bug（OBV 比值爆炸）不要回來"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from volume_analyzer import analyze_volume, calculate_obv  # noqa: E402

CFG = {"obv_window": 20, "volume_ma_window": 20, "spike_threshold": 1.5,
       "divergence_price_threshold": 0.02, "divergence_obv_threshold": 0.30, "min_bars": 25}


def _bars(closes, volumes):
    return [{"date": f"2026-01-{i + 1:02d}", "open": c, "high": c, "low": c,
             "close": c, "volume": v} for i, (c, v) in enumerate(zip(closes, volumes))]


def test_obv_normalisation_stays_in_human_range():
    """舊版這裡會產出 ±2000% 這種數字（除以 OBV 起點）。"""
    closes = [100 + i * 0.5 for i in range(45)]          # 穩定上漲
    vols = [1_000_000] * 45
    out = analyze_volume(_bars(closes, vols), CFG)
    assert out["signal"] != "no_data"
    assert abs(out["obv_delta_vs_avgvol"]) <= 30          # 20 天最多 20 倍的量
    assert abs(out["obv_slope_vol_units"]) <= 5
    assert out["divergence"] == "none"                    # 價漲量平 → 不該判背離


def test_bearish_divergence_detected():
    # 20 日淨漲約 12%，但下跌日放量、上漲日縮量 → OBV 淨變動為負
    closes = [100.0] * 25
    vols = [1_000_000] * 25
    price = 100.0
    for i in range(20):
        if i % 3 == 2:
            price -= 0.5
            vols.append(2_000_000)     # 跌的時候量大
        else:
            price += 0.9
            vols.append(300_000)       # 漲的時候量小
        closes.append(price)
    out = analyze_volume(_bars(closes, vols), CFG)
    assert out["price_trend_pct"] > 2
    assert out["obv_delta_vs_avgvol"] < -0.30
    assert out["divergence"] == "bearish_divergence"
    assert out["signal"] in ("weak_exit", "strong_exit")


def test_volume_spike_flagged():
    closes = [100.0] * 45
    vols = [1_000_000] * 44 + [3_000_000]
    out = analyze_volume(_bars(closes, vols), CFG)
    assert out["volume_spike_ratio"] > 1.5
    assert out["signal"] == "volume_spike"


def test_missing_volume_is_explicit_not_garbage():
    closes = [100 + i for i in range(45)]
    out = analyze_volume(_bars(closes, [0] * 45), CFG)
    assert out["signal"] == "no_data"
    assert "no_volume_data" in out["flags"]


def test_insufficient_bars_is_explicit():
    out = analyze_volume(_bars([100.0] * 10, [1000] * 10), CFG)
    assert out["signal"] == "no_data"
    assert "insufficient_bars" in out["flags"]


def test_calculate_obv_length_matches_input():
    bars = _bars([100, 101, 100.5, 102], [10, 20, 30, 40])
    assert len(calculate_obv(bars)) == 4
