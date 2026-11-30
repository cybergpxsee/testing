#!/usr/bin/env python3
"""
US Sector Rotation - Brief Renderer (Jinja2 版)
從 live_input.json 生成固定寬度對齊的文字版簡報

【本版修正】
- 欄位不再把狀態詞改名成「5日」「20日」：現在 5日/20日 是真正的相對數字，
  狀態詞在 短期/中期，表頭與內容一致。
- 新增 data_quality 提示列：缺檔、對齊排除、相關性去重、資料過舊都會直接印在
  簡報上（舊版靜默掉檔，只能靠數行數發現）。
- narrative 仍會重算一次，但 build_market_data 現在保留 _day_rel/_rel5/_rel20/
  _raw_day，兩邊算出來的結果一致（舊版第二次算時這些欄位是 0，
  同一天的 JSON 與簡報出現互相矛盾的結論）。
"""
from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from pathlib import Path
from typing import Any

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPTS_DIR.parent
TEMPLATES_DIR = ROOT_DIR / "templates"
CONFIG_DIR = ROOT_DIR / "config"

sys.path.insert(0, str(SCRIPTS_DIR))


def display_width(text: str) -> int:
    """計算字串顯示寬度（中文/全形算 2，其餘算 1）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in str(text))


def ljust_disp(text: str, width: int) -> str:
    pad = width - display_width(str(text))
    return str(text) + (" " * max(pad, 0))


COMPACT_MAP = {
    "macro": {
        "高收益債": "高收債",
        "美股大盤": "大盤",
        "大型科技": "科技",
        "中國相關": "中國",
        "中程美債": "中債",   # 4 個字會把該列推到 39 寬，手機上會折行
    },
    "core": {
        "公用事業": "公用",
        "必需消費": "必消",
        "原材料": "材料",
        "房地產": "房產",
        "通訊服務": "通訊",
        "非必需消費": "非必消",
    },
    "theme": {
        "比特幣概念": "比特幣",
        "生物科技": "生科",
        "太空概念": "太空",
        "網絡安全": "網安",
        "中概互聯網": "中概網",
        "清潔能源": "清能",
        "存儲概念": "存儲",
        "光通信": "光通",
        "人工智能": "AI",
        "半導體設備": "半導體裝",
        "機器人自動化": "機器人",
        "工業自動化": "工業自動",
        "基因組學": "基因組",
        "關鍵礦產": "關鍵礦",
        "5G通訊": "5G",
        "元宇宙/VR": "元宇宙",
    },
}


def compact_label(kind: str, text: str) -> str:
    return COMPACT_MAP.get(kind, {}).get(text, text)


def prepare_data(data: dict) -> dict:
    """名稱縮寫。冪等：縮寫表查不到時原樣保留，不會重複縮。"""
    for row in data.get("macro_assets", []):
        row["資產"] = compact_label("macro", row.get("資產") or row.get("資產群", ""))
    for row in data.get("core_sectors", []):
        row["板塊"] = compact_label("core", row.get("板塊") or row.get("板塊_orig", ""))
    for row in data.get("theme_sectors", []):
        row["主題"] = compact_label("theme", row.get("主題") or row.get("主題板塊", ""))
    for row in data.get("streaks", []):
        row["板塊"] = compact_label("theme", compact_label("core", row.get("板塊", "")))
    return data


CAT_DISPLAY = {
    "ai_hardtech": "🤖 AI / 硬科技",
    "robotics": "🤖 機器人/自動化",
    "biotech": "🧬 生物醫藥創新",
    "crypto_fintech": "₿ 加密/金融科技",
    "china_geo": "🇨🇳 中概/地緣",
    "energy_transition": "⚡ 能源轉型",
    "digital_infra": "🏗️ 數據中心/數位基建",
    "space_defense": "🚀 太空/國防",
    "metaverse": "🕶️ 元宇宙/VR",
    "water_infra": "💧 水資源/基建",
    "other": "📦 其他",
}


def build_data_quality_lines(dq: dict[str, Any] | None) -> list[str]:
    """把資料品質資訊轉成簡報上的提示行；沒問題時回空列表。"""
    if not dq:
        return []
    lines: list[str] = []
    if dq.get("critical_missing"):
        lines.append(
            f"🔴 關鍵標的缺檔：{', '.join(dq['critical_missing'])} "
            "→ 資金態度/大環境判定缺少輸入，該段落結論請視為不可靠"
        )
    if dq.get("is_stale"):
        lines.append(
            f"⛔ 資料已過舊：最後交易日 {dq.get('report_date')} 距今 "
            f"{dq.get('report_date_age_days')} 天（門檻 {dq.get('stale_limit_days')} 天）"
        )
    missing = dq.get("missing_symbols") or []
    if missing:
        lines.append(
            f"⚠️ 當日抓取失敗 {len(missing)}/{dq.get('expected_symbols', '?')}：{', '.join(missing)}"
            "（對應列未出現在上表）"
        )
    uncovered = dq.get("uncovered_symbols") or []
    if uncovered:
        lines.append(
            f"⚪ 來源無此標的（已跳過抓取，非今日故障）：{', '.join(uncovered)}"
        )
    if dq.get("dropped_by_alignment"):
        lines.append(f"⚠️ 最後交易日落後基準過久，已排除：{', '.join(dq['dropped_by_alignment'])}")
    if dq.get("cross_source_aligned"):
        lines.append(
            f"ℹ️ 備援來源最後交易日較新，已截到基準日：{', '.join(dq['cross_source_aligned'])}"
        )
    if dq.get("dropped_by_correlation"):
        lines.append(
            f"ℹ️ 相關性去重（保留 20 日動能較強者）已移除：{', '.join(dq['dropped_by_correlation'])}"
        )
    if dq.get("missing_macro_groups"):
        lines.append(f"⚠️ 大類資產群缺少：{', '.join(dq['missing_macro_groups'])}")
    if dq.get("skipped_by_budget"):
        lines.append(f"⚠️ 抓取預算用盡，未嘗試 {len(dq['skipped_by_budget'])} 個標的")
    return lines


def load_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="輸入 JSON 路徑")
    ap.add_argument("--output", required=True, help="輸出 brief.txt 路徑")
    ap.add_argument("--template", default="brief.j2", help="Jinja2 模板名稱")
    ap.add_argument("--use-stored-narrative", action="store_true",
                    help="直接用 JSON 裡已算好的 headline/interpretation，只重算主題分組")
    args = ap.parse_args()

    data = load_json(Path(args.input))
    data = prepare_data(data)

    with (CONFIG_DIR / "sectors.yaml").open("r", encoding="utf-8") as f:
        sectors_cfg = yaml.safe_load(f)
    with (CONFIG_DIR / "thresholds.yaml").open("r", encoding="utf-8") as f:
        thresholds = yaml.safe_load(f)

    from generate_narrative import generate_narrative

    narrative = generate_narrative(data, sectors_cfg)
    if args.use_stored_narrative and data.get("headline"):
        for key in ("headline", "macro_headline", "interpretation"):
            narrative[key] = data[key]

    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=select_autoescape(),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["ljust_disp"] = ljust_disp

    ctx = {
        **data,
        **narrative,
        "cat_display": CAT_DISPLAY,
        "dq_lines": build_data_quality_lines(data.get("data_quality")),
        "min_streak": thresholds["streak"]["min_days_for_output"],
        "corr_threshold": thresholds["correlation_filter"]["threshold"],
        "status_legend": "轉強/輪入/鈍化/整理/轉弱 · 強勢/改善/中性/偏弱/弱勢",
        "data_source_note": thresholds["report"].get("column_legend", ""),
    }
    text = env.get_template(args.template).render(**ctx)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    print(f"[OK] Rendered brief to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
