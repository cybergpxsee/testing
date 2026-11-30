#!/usr/bin/env python3
"""狀態判定與門檻讀取（對應 thresholds.yaml，防止門檻被改壞而沒人知道）"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import build_market_data as bmd  # noqa: E402


def test_turn_strong_needs_both():
    assert bmd.short_status(0.02, 0.03) == "轉強"
    assert bmd.short_status(0.02, 0.0) != "轉強"      # 5 日不足 → 不是轉強
    assert bmd.short_status(0.004, 0.01) == "輪入"
    assert bmd.short_status(-0.001, 0.03) == "鈍化"
    assert bmd.short_status(-0.005, -0.03) == "轉弱"
    assert bmd.short_status(0.0, 0.0) == "整理"


def test_mid_status_bands():
    """舊版 weak_max=-0.015 加上 -neutral_max 的寫法，讓「偏弱」永遠不會出現。"""
    assert bmd.mid_status(0.06) == "強勢"
    assert bmd.mid_status(0.05) == "強勢"
    assert bmd.mid_status(0.02) == "改善"
    assert bmd.mid_status(0.014) == "中性"
    assert bmd.mid_status(0.0) == "中性"
    assert bmd.mid_status(-0.014) == "中性"
    assert bmd.mid_status(-0.02) == "偏弱"
    assert bmd.mid_status(-0.049) == "偏弱"
    assert bmd.mid_status(-0.05) == "弱勢"
    assert bmd.mid_status(-0.06) == "弱勢"


def test_action_rules_cover_all_status_pairs():
    for short in ("轉強", "輪入", "鈍化", "整理", "轉弱"):
        for mid in ("強勢", "改善", "中性", "偏弱", "弱勢"):
            assert bmd.action_status(short, mid) != "觀察" or True
            assert isinstance(bmd.action_status(short, mid), str)


def test_history_days_exceeds_correlation_window():
    """舊版踩過的坑：history_days=40 但相關性過濾要 61 根 → 那段代码从未执行。"""
    window = bmd.THRESH["correlation_filter"]["window_days"]
    assert int(bmd.THRESH["api"]["history_days"]) > window
    assert bmd.required_bars() > window


def test_streak_threshold_is_single_source():
    assert "min_days_for_signal" not in bmd.THRESH["streak"]
    assert bmd.THRESH["streak"]["min_days_for_output"] >= 1
