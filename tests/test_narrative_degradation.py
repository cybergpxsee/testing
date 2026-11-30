#!/usr/bin/env python3
"""關鍵資產缺失時的降級行為：不能靜默把相對值當 0 繼續算。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import yaml  # noqa: E402

from generate_narrative import detect_money_flow, generate_narrative  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SECTORS = yaml.safe_load((ROOT / "config" / "sectors.yaml").read_text(encoding="utf-8"))


def _macro(name, rep, rel20=0.02, raw=0.01):
    return {"資產": name, "代表": rep, "漲幅": f"{raw * 100:+.1f}%", "絕對": f"{raw * 100:+.1f}%",
            "5日": "+1.0%", "20日": f"{rel20 * 100:+.1f}%", "短期": "整理", "中期": "改善",
            "動作": "觀察", "_day_rel": raw, "_rel5": 0.01, "_rel20": rel20, "_raw_day": raw}


def _core(name, raw, rel20=0.0):
    return {"板塊": name, "代碼": "X", "漲幅": "+0.5%", "絕對": f"{raw * 100:+.1f}%",
            "5日": "+0.5%", "20日": f"{rel20 * 100:+.1f}%", "短期": "整理", "中期": "中性",
            "動作": "觀察", "_day_rel": 0.005, "_rel5": 0.005, "_rel20": rel20, "_raw_day": raw}


def test_missing_key_asset_stops_money_flow_conclusion():
    macro = [_macro("大盤", "SPY"), _macro("科技", "QQQ")]   # 沒有高收債/長債/小盤
    out = detect_money_flow(macro, [_core("科技", 0.01)], [], {})
    assert out["type"] == "unknown"
    assert "高收債" in out["desc"] and "長債" in out["desc"] and "小盤" in out["desc"]


def test_full_narrative_does_not_crash_without_them():
    data = {
        "core_sectors": [_core("科技", 0.01), _core("公用", 0.01), _core("必消", 0.01)],
        "theme_sectors": [],
        "macro_assets": [_macro("大盤", "SPY")],
        "streaks": [],
        "report_date": "2026-11-27",
        "volume_signals": {},
        "data_quality": {"critical_missing": ["TLT", "HYG", "IWM"], "missing_symbols": ["TLT"]},
    }
    n = generate_narrative(data, SECTORS)
    assert "無法判定" in n["macro_headline"] or "缺少關鍵資產" in n["interpretation"]
    assert "關鍵資產缺失" in n["interpretation"]


def test_sample_flagged_when_critical_missing():
    data = {
        "core_sectors": [_core("科技", 0.01)],
        "theme_sectors": [],
        "macro_assets": [_macro("大盤", "SPY"), _macro("高收債", "HYG"),
                         _macro("長債", "TLT"), _macro("小盤", "IWM")],
        "streaks": [],
        "data_quality": {"critical_missing": ["TLT"], "missing_symbols": ["TLT"],
                         "dropped_by_alignment": [], "missing_macro_groups": []},
    }
    n = generate_narrative(data, SECTORS)
    assert "樣本不完整" in n["interpretation"]
