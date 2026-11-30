#!/usr/bin/env python3
"""
量價分析（純計算，不做任何網路抓取 —— 抓取統一由 providers.py 負責）

對應舊版修正：
- 舊版在本檔內定義了兩份 fetch_ohlcv（後者覆蓋前者），現已移除，只留計算。
- 舊版 obv_trend_pct = OBV[t]/OBV[t-19] - 1，而 OBV 起點是強制的 0，
  絕對值本身沒有意義、還可能接近 0 或負，導致實測出現 -2353%、+2771% 這種數字，
  再拿去判背離 → 每天產出隨機雜訊。
  新版改用「OBV 淨變動 ÷ 20 日均量」，單位是「相當於幾天的量」，
  正值=期間淨吸籌、負值=期間淨派發，可橫向比較、不會爆炸。
- 視窗與門檻全部讀 config/thresholds.yaml 的 volume_analysis（舊版寫死 0.02）。
"""
from __future__ import annotations

import statistics
from typing import Any

DEFAULTS = {
    "obv_window": 20,
    "volume_ma_window": 20,
    "spike_threshold": 1.5,
    "divergence_price_threshold": 0.02,      # 價格 20 日變動 > 2% 才考慮背離
    "divergence_obv_threshold": 0.30,       # OBV 淨變動 > 0.30 倍的日均量才算有效
    "min_bars": 25,
}

SIGNAL_LABELS = {
    "strong_exit": "🔥 放量派發，資金加速離場",
    "strong_accumulation": "🚀 放量吸籌，聰明錢在佈局",
    "weak_exit": "⚠️ 量價背離，資金逐步撤離",
    "weak_accumulation": "🔍 底部背離，關注左側機會",
    "volume_spike": "📊 成交量異動，方向待確認",
    "neutral": "➖ 量價關係正常",
    "no_data": "➖ 量能資料不足，不判定",
}


def calculate_obv(ohlcv: list[dict[str, Any]]) -> list[float]:
    if len(ohlcv) < 2:
        return [0.0] * len(ohlcv)
    obv = [0.0]
    for i in range(1, len(ohlcv)):
        if ohlcv[i]["close"] > ohlcv[i - 1]["close"]:
            obv.append(obv[-1] + ohlcv[i]["volume"])
        elif ohlcv[i]["close"] < ohlcv[i - 1]["close"]:
            obv.append(obv[-1] - ohlcv[i]["volume"])
        else:
            obv.append(obv[-1])
    return obv


def calculate_slope(values: list[float]) -> float:
    """最小二乘法斜率，不做歸一化（舊版除以均值時，均值为負會反號）。"""
    n = len(values)
    if n < 2:
        return 0.0
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(values) / n
    den = sum((x - mean_x) ** 2 for x in xs)
    if den == 0:
        return 0.0
    return sum((xs[i] - mean_x) * (values[i] - mean_y) for i in range(n)) / den


def analyze_volume(ohlcv: list[dict[str, Any]], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    回傳：
      price_trend_pct      20 日價格變動%（絕對，非相對 SPY）
      obv_delta_vs_avgvol  期間 OBV 淨變動 ÷ 日均量（正值=吸籌、負值=派發）
      obv_slope_vol_units  OBV 斜率（同上單位，每日）
      volume_spike_ratio   當日量 ÷ 前 N 日均量
      divergence           none / bearish_divergence / bullish_divergence
      signal / signal_label / flags
    """
    c = {**DEFAULTS, **(cfg or {})}
    window = int(c["obv_window"])
    ma_window = int(c["volume_ma_window"])

    if len(ohlcv) < max(int(c["min_bars"]), window + 5):
        return {"signal": "no_data", "signal_label": SIGNAL_LABELS["no_data"],
                "flags": ["insufficient_bars"], "bars": len(ohlcv)}

    vols = [d["volume"] for d in ohlcv]
    if sum(vols[-window:]) <= 0:
        # 部分來源對某些 ETF 不提供成交量（Stooq 常見），此時不硬判
        return {"signal": "no_data", "signal_label": SIGNAL_LABELS["no_data"],
                "flags": ["no_volume_data"], "bars": len(ohlcv)}

    recent = ohlcv[-window:]
    closes = [d["close"] for d in recent]
    price_change_pct = closes[-1] / closes[0] - 1.0

    # 均量基準不含當日，避免當日的異常同時出現在分子與分母
    base = [d["volume"] for d in ohlcv[-(ma_window + 1):-1]] or [d["volume"] for d in recent[:-1]]
    avg_volume = statistics.mean(base) if base else 0.0
    current_vol = ohlcv[-1]["volume"]
    vol_spike_ratio = current_vol / avg_volume if avg_volume > 0 else 1.0

    obv = calculate_obv(ohlcv)
    # 期間淨變動：從 window 天前到今天的 OBV 增量
    obv_delta = obv[-1] - obv[-1 - window] if len(obv) > window else obv[-1] - obv[0]
    obv_norm = obv_delta / avg_volume if avg_volume > 0 else 0.0
    obv_slope_norm = (
        calculate_slope(obv[-(window + 1):]) / avg_volume if avg_volume > 0 else 0.0
    )

    price_th = float(c["divergence_price_threshold"])
    obv_th = float(c["divergence_obv_threshold"])

    divergence = "none"
    if price_change_pct > price_th and obv_norm < -obv_th:
        divergence = "bearish_divergence"     # 價漲、量未跟 → 派發
    elif price_change_pct < -price_th and obv_norm > obv_th:
        divergence = "bullish_divergence"     # 價跌、量在接 → 吸籌

    spike = vol_spike_ratio > float(c["spike_threshold"])
    if divergence == "bearish_divergence" and spike:
        signal = "strong_exit"
    elif divergence == "bullish_divergence" and spike:
        signal = "strong_accumulation"
    elif divergence == "bearish_divergence":
        signal = "weak_exit"
    elif divergence == "bullish_divergence":
        signal = "weak_accumulation"
    elif spike:
        signal = "volume_spike"
    else:
        signal = "neutral"

    return {
        "price_trend_pct": round(price_change_pct * 100, 2),
        "obv_delta_vs_avgvol": round(obv_norm, 2),
        "obv_slope_vol_units": round(obv_slope_norm, 3),
        "volume_spike_ratio": round(vol_spike_ratio, 2),
        "avg_volume": int(avg_volume),
        "divergence": divergence,
        "signal": signal,
        "signal_label": SIGNAL_LABELS.get(signal, SIGNAL_LABELS["neutral"]),
        "flags": [],
    }
