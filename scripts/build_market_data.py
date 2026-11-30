#!/usr/bin/env python3
"""
US Sector Rotation - Market Data Builder
抓取 OHLCV → 計算相對強弱與量價信號 → 輸出 data/live_input.json

【本版修正】
1. 來源降級鏈：Nasdaq → Yahoo → Stooq（舊版只吃 Nasdaq，IBIT/HDRO/FIVG 這類
   「HTTP 200 但 rows=0」的標的會被靜默丟掉，簡報上完全看不見）。
2. 時間預算：per-source 短 timeout + 全域 global_budget_seconds，
   不會再出現 47 檔 × 30s × 3 次重試撞爆 job timeout 的情況。
3. 日期對齊閘：每個標的最後一根 K 的日期必須等於 report_date，否則排除並記入
   data_quality（舊版直接拿各標的 closes[-1] 對 SPY closes[-1]，停牌/延遲一天
   就會算錯一整天）。
4. 缺檔可見化：payload 新增 data_quality，簡報與 GitHub 行動頁都會顯示。
5. 保留 _day_rel/_rel5/_rel20 到 JSON：舊版 clean_rows 把它們洗掉，但
   render_brief.py 又重算一次 narrative，第二次算時這些欄位全是 0，
   資金流向判定整段失效 → 同一天出現兩個互相矛盾的結論。
6. 欄位拆開：漲幅=相對 SPY 單日超額、絕對=標的本身單日漲跌、5日/20日=數字，
   狀態詞移到 短期/中期（舊版把狀態詞改名成「5日」「20日」，表頭卻像數字欄）。
7. 移除死代碼 fetch_history / core_breadth_summary（廣度判定統一在
   generate_narrative，且讀 thresholds.yaml 的 breadth 設定）。
8. 相關性過濾真正可跑：history_days 提升到 90（舊版只抓 40 根、程式碼要求 61 根，
   那段過濾从未执行，SOXX/SMH 這種高共線標的一直並列出現）。
9. streak 門檻單一來源：thresholds.streak.min_days_for_output，模板標題動態顯示。
10. stale 閘門：report_date 距今超過 report.max_report_age_days 時以非零退出碼中止
    （休市日照樣跑、生出一份「看起來像今天」的簡報）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from providers import FetchBudget, fetch_all, log  # noqa: E402
from volume_analyzer import analyze_volume  # noqa: E402

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


def load_config() -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    for name in ("assets.yaml", "thresholds.yaml", "sectors.yaml"):
        with (CONFIG_DIR / name).open("r", encoding="utf-8") as f:
            cfg[name.split(".")[0]] = yaml.safe_load(f)
    return cfg


CFG = load_config()
THRESH = CFG["thresholds"]
SECTORS_CFG = CFG["sectors"]
ASSETS_CFG = CFG["assets"]

CORE_SECTORS = SECTORS_CFG["core_sectors"]
THEME_SECTORS = SECTORS_CFG["theme_sectors"]
MACRO_ASSETS = ASSETS_CFG["macro_assets"]
ASSETCLASS = ASSETS_CFG["asset_class"]

ALL_SYMBOLS = sorted(ASSETCLASS.keys())
SYMBOL_CATEGORY = {
    s["symbol"]: s.get("category", "unknown")
    for s in CORE_SECTORS + THEME_SECTORS
}

API_CFG = THRESH["api"]
SRC_CFG = THRESH["sources"]
ST_CFG = THRESH["short_term"]
MT_CFG = THRESH["mid_term"]
STREAK_CFG = THRESH["streak"]
CORR_CFG = THRESH["correlation_filter"]
VOL_CFG = THRESH.get("volume_analysis", {})
REPORT_CFG = THRESH["report"]


def required_bars() -> int:
    """所有計算所需的最少交易日數（20 日相對需要 21 根）。"""
    need = 21
    need = max(need, int(CORR_CFG.get("window_days", 60)) + 1)
    need = max(need, int(VOL_CFG.get("obv_window", 20)) + 5)
    need = max(need, int(VOL_CFG.get("volume_ma_window", 20)) + 1)
    return need


def pct(new: float, old: float) -> float:
    return new / old - 1.0


def fmt_pct(value: float) -> str:
    return f"{value * 100:+.1f}%"


# ──────────────────────────────────────────────
# 狀態判定
# ──────────────────────────────────────────────
def short_status(day_rel: float, rel5: float) -> str:
    if day_rel >= ST_CFG["turn_strong"]["day_rel_min"] and rel5 >= ST_CFG["turn_strong"]["rel5_min"]:
        return "轉強"
    if day_rel >= ST_CFG["rotate_in"]["day_rel_min"] and rel5 >= ST_CFG["rotate_in"]["rel5_min"]:
        return "輪入"
    if day_rel <= ST_CFG["fade"]["day_rel_max"] and rel5 >= ST_CFG["fade"]["rel5_min"]:
        return "鈍化"
    if rel5 <= ST_CFG["turn_weak"]["rel5_max"] and day_rel <= ST_CFG["turn_weak"]["day_rel_max"]:
        return "轉弱"
    return "整理"


def mid_status(rel20: float) -> str:
    """
    注意：舊版這裡有個真實存在的 bug ——
        if rel20 > -MT_CFG["neutral_max"]: return "中性"
        if rel20 > MT_CFG["weak_max"]:     return "偏弱"
    neutral_max=0.015 → 第一個條件其實是 rel20 > -0.015，
    於是 rel20=-0.02 直接跳到 weak_max=-0.015 比較、也 false → 被判成「弱勢」。
    結果：偏弱這一檔永遠不會出現，-1.5%~-5% 的板塊全被標成弱勢
    （11-25 那份簡報 QQQ 20日 -2%、GLD -4% 都被印成「弱勢」而不是「偏弱」）。
    改用明確的上下界，並在 thresholds.yaml 補 neutral_min。
    """
    if rel20 >= MT_CFG["strong_min"]:
        return "強勢"
    if rel20 >= MT_CFG["improve_min"]:
        return "改善"
    neutral_min = MT_CFG.get("neutral_min", -MT_CFG["neutral_max"])
    if rel20 > neutral_min:
        return "中性"
    if rel20 > MT_CFG["weak_max"]:
        return "偏弱"
    return "弱勢"


def action_status(short: str, mid: str) -> str:
    return THRESH["action_rules"].get(short, {}).get(mid, "觀察")


# ──────────────────────────────────────────────
# 計算
# ──────────────────────────────────────────────
def _metrics(closes: list[float], spy_day: float, spy_5: float, spy_20: float) -> dict[str, float]:
    raw_day = pct(closes[-1], closes[-2])
    return {
        "raw_day": raw_day,                      # 標的本身單日漲跌（絕對口徑）
        "day_rel": raw_day - spy_day,            # 相對 SPY 單日超額
        "rel5": pct(closes[-1], closes[-6]) - spy_5,
        "rel20": pct(closes[-1], closes[-21]) - spy_20,
    }


def build_relative_row(label_key: str, label: str, symbol: str, history_map: dict,
                       spy_day: float, spy_5: float, spy_20: float) -> dict:
    closes = [c for _, c in history_map[symbol]]
    m = _metrics(closes, spy_day, spy_5, spy_20)
    short = short_status(m["day_rel"], m["rel5"])
    mid = mid_status(m["rel20"])
    return {
        label_key: label,
        "代碼": symbol,
        "漲幅": fmt_pct(m["day_rel"]),
        "絕對": fmt_pct(m["raw_day"]),
        "5日": fmt_pct(m["rel5"]),
        "20日": fmt_pct(m["rel20"]),
        "短期": short,
        "中期": mid,
        "動作": action_status(short, mid),
        "_day_rel": m["day_rel"],
        "_rel5": m["rel5"],
        "_rel20": m["rel20"],
        "_raw_day": m["raw_day"],
        "_category": SYMBOL_CATEGORY.get(symbol, "unknown"),
    }


def build_macro_row(group: str, symbols: list[str], display: str, history_map: dict,
                    spy_day: float, spy_5: float, spy_20: float,
                    weights: list[float] | None = None) -> dict:
    """大類資產：相對 SPY（多標的加權，權重在可用標的間重新歸一化）。"""
    pairs = list(zip(symbols, weights or [1.0] * len(symbols)))
    valid = [(s, w) for s, w in pairs if s in history_map]
    if not valid:
        raise ValueError(f"Macro group '{group}' 沒有可用的 symbol 數據")

    total_w = sum(w for _, w in valid)
    acc = {"raw_day": 0.0, "day_rel": 0.0, "rel5": 0.0, "rel20": 0.0}
    for sym, w in valid:
        closes = [c for _, c in history_map[sym]]
        m = _metrics(closes, spy_day, spy_5, spy_20)
        k = w / total_w
        for key in acc:
            acc[key] += m[key] * k

    short = short_status(acc["day_rel"], acc["rel5"])
    mid = mid_status(acc["rel20"])
    is_baseline = group == "美股大盤"     # SPY 對自己永遠是 0，那幾欄是結構性零值
    return {
        "資產": group,
        "代表": display,
        "漲幅": fmt_pct(acc["day_rel"]),
        "絕對": fmt_pct(acc["raw_day"]),
        "5日": fmt_pct(acc["rel5"]),
        "20日": fmt_pct(acc["rel20"]),
        "短期": "基準" if is_baseline else short,
        "中期": "基準" if is_baseline else mid,
        "動作": "＝基準" if is_baseline else action_status(short, mid),
        "_day_rel": acc["day_rel"],
        "_rel5": acc["rel5"],
        "_rel20": acc["rel20"],
        "_raw_day": acc["raw_day"],
    }


def streak_vs_spy(symbol_hist: list[tuple[str, float]], spy_hist: list[tuple[str, float]]) -> int:
    """連續跑贏 SPY 的天數（只比雙方都有資料的交易日）。"""
    sym = {d: c for d, c in symbol_hist}
    spy = {d: c for d, c in spy_hist}
    common = sorted(set(sym) & set(spy), reverse=True)
    if len(common) < 2:
        return 0
    streak = 0
    for i in range(len(common) - 1):
        d0, d1 = common[i], common[i + 1]
        if pct(sym[d0], sym[d1]) > pct(spy[d0], spy[d1]):
            streak += 1
        else:
            break
    return streak


def filter_correlated_themes(theme_rows: list[dict], history_map: dict) -> tuple[list[dict], list[str]]:
    """主題板塊滾動相關性去重：> threshold 只留 20 日動能較強者。"""
    if not CORR_CFG.get("enabled") or len(theme_rows) < 2:
        return theme_rows, []
    window = int(CORR_CFG.get("window_days", 60))
    spy_hist = history_map.get("SPY", [])
    if len(spy_hist) <= window:
        log(f"SPY 歷史 {len(spy_hist)} 根 <= 相關性窗口 {window}，跳過相關性過濾", "WARN")
        return theme_rows, []

    spy_dates = [d for d, _ in spy_hist[-window:]]
    rets_map: dict[str, list[float]] = {}
    for r in theme_rows:
        sym = r["代碼"]
        close_map = {d: c for d, c in history_map.get(sym, [])}
        aligned = [close_map[d] for d in spy_dates if d in close_map]
        if len(aligned) < max(30, window // 2):
            continue
        rets_map[sym] = [pct(aligned[i], aligned[i - 1]) for i in range(1, len(aligned))]

    threshold = float(CORR_CFG.get("threshold", 0.95))
    keep_stronger = bool(CORR_CFG.get("keep_stronger", True))
    removed: list[str] = []
    syms = list(rets_map)
    for i in range(len(syms)):
        for j in range(i + 1, len(syms)):
            a, b = syms[i], syms[j]
            ra, rb = rets_map[a][-window:], rets_map[b][-window:]
            n = min(len(ra), len(rb))
            if n < 20:
                continue
            ma, mb = sum(ra) / n, sum(rb) / n
            num = sum((ra[k] - ma) * (rb[k] - mb) for k in range(n))
            den = (sum((x - ma) ** 2 for x in ra) * sum((x - mb) ** 2 for x in rb)) ** 0.5
            if den <= 0:
                continue
            corr = num / den
            if corr > threshold:
                row_a = next(r for r in theme_rows if r["代碼"] == a)
                row_b = next(r for r in theme_rows if r["代碼"] == b)
                loser = a if row_a["_rel20"] < row_b["_rel20"] else b
                if not keep_stronger:
                    continue
                if loser not in removed:
                    removed.append(loser)
                    log(f"相關性過濾：{a}-{b} corr={corr:.3f} > {threshold}，移除 {loser}")
    if not removed:
        return theme_rows, []

    # 安全網：相關性去重不能把同一個「子題材」清空。
    # 例：SOXX 與 SMH 相關性 0.99，兩者都被砍 → 簡報裡「半導體」整個消失。
    # 分組鍵優先用 sectors.yaml 的 dedup_group，沒有則退回 category。
    by_symbol = {r["代碼"]: r for r in theme_rows}
    groups: dict[str, list[str]] = {}
    for item in THEME_SECTORS:
        if item["symbol"] not in by_symbol:
            continue
        key = item.get("dedup_group") or item.get("category", "unknown")
        groups.setdefault(key, []).append(item["symbol"])
    restored: list[str] = []
    for key, syms in groups.items():
        survivors = [s for s in syms if s not in removed]
        if not survivors and syms:
            best = max(syms, key=lambda s: by_symbol[s]["_rel20"])
            removed.remove(best)
            restored.append(f"{best}[{key}]")
    if restored:
        log(f"相關性安全網：為避免子题材消失，保留 {'、'.join(restored)}")

    return [r for r in theme_rows if r["代碼"] not in removed], removed


# ──────────────────────────────────────────────
# 主流程
# ──────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", required=True, help="輸出 JSON 路徑")
    ap.add_argument("--cache-dir", default=None,
                    help="抓取快取目錄（本地重複渲染用；CI 不帶就不快取）")
    ap.add_argument("--allow-stale", action="store_true",
                    help="即使 report_date 距今過久也照常輸出（預設會以非零退出碼中止）")
    args = ap.parse_args()

    need = required_bars()
    history_days = max(int(API_CFG["history_days"]), need)
    fromdate = (dt.date.today() - dt.timedelta(days=int(API_CFG["from_date_offset_days"]))).isoformat()
    budget = FetchBudget(float(SRC_CFG.get("global_budget_seconds", 360)))
    cache_dir = Path(args.cache_dir) if args.cache_dir else None

    log(f"抓取 {len(ALL_SYMBOLS)} 個標的（每檔至少 {need} 根，history_days={history_days}，"
        f"全域預算 {budget.total:.0f}s，來源鏈 {SRC_CFG.get('order')}）")

    # sources.known_unavailable：三個來源都確定沒有這個標的（HDRO/FIVG 之類）。
    # 直接跳過抓取，別再讓它燒掉 stooq 的 timeout 時間，也不與「當日抓取失敗」混在同一個警示裡。
    uncovered = [s for s in SRC_CFG.get("known_unavailable", []) if s in ASSETCLASS]
    to_fetch = [s for s in ALL_SYMBOLS if s not in uncovered]
    fetch_errors: dict[str, str] = {
        s: "來源無此標的（已標記於 sources.known_unavailable，本次跳過抓取）" for s in uncovered
    }
    if uncovered:
        log(f"跳過已知無資料標的 {len(uncovered)} 檔：{', '.join(uncovered)}"
            "（要恢复請從 sources.known_unavailable 移除，或換標的）", "WARN")

    results = fetch_all(to_fetch, ASSETCLASS, SRC_CFG,
                        days=history_days, fromdate=fromdate, budget=budget,
                        cache_dir=cache_dir)

    # 基準日先取 SPY；SPY 抓不到就整個中止（沒有基準，所有相對數字段都是錯的）
    spy_rows = results.get("SPY", ([], "none"))[0]
    if not spy_rows:
        log("SPY 數據抓取失敗，無法計算基準 —— 中止", "ERROR")
        return 2
    baseline_date = spy_rows[-1]["date"]
    max_gap = int(SRC_CFG.get("cross_source_max_date_gap_days", 5))

    history_map: dict[str, list[tuple[str, float]]] = {}
    volume_signals: dict[str, dict] = {}
    source_used: dict[str, str] = {}
    dropped_by_alignment: list[str] = []
    cross_source_aligned: list[str] = []

    for sym in to_fetch:
        rows, src = results.get(sym, ([], "none"))
        source_used[sym] = src
        if not rows:
            fetch_errors[sym] = "所有來源皆失敗或無此標的"
            continue
        if len(rows) < need:
            fetch_errors[sym] = f"僅 {len(rows)} 根（需 {need}）"
            continue
        # 跨來源時基準日可能不同（例：Nasdaq 的 SPY 停在 11-25、Yahoo 的 IBIT 到 11-27）
        # → 先把較新的來源截到基準日，而不是直接丟檔
        if rows[-1]["date"] > baseline_date:
            rows = [r for r in rows if r["date"] <= baseline_date]
            cross_source_aligned.append(sym)
            if not rows or len(rows) < need:
                fetch_errors[sym] = f"截到基準日 {baseline_date} 後不足 {need} 根"
                continue
        if rows[-1]["date"] != baseline_date:
            gap = (dt.date.fromisoformat(baseline_date) - dt.date.fromisoformat(rows[-1]["date"])).days
            log(f"{sym} 最後交易日 {rows[-1]['date']} 落後基準 {baseline_date} 達 {gap} 天 → 排除", "WARN")
            dropped_by_alignment.append(sym)
            fetch_errors[sym] = f"最後交易日 {rows[-1]['date']} 落後基準 {gap} 天（> {max_gap} 容忍）"
            continue
        history_map[sym] = [(d["date"], d["close"]) for d in rows]
        volume_signals[sym] = analyze_volume(rows, VOL_CFG)

    if cross_source_aligned:
        log(f"跨來源基準日對齊（已截到 {baseline_date}）：{', '.join(cross_source_aligned)}")

    report_date = baseline_date
    spy_hist = history_map["SPY"]
    spy_closes = [c for _, c in spy_hist]
    spy_day = pct(spy_closes[-1], spy_closes[-2])
    spy_5 = pct(spy_closes[-1], spy_closes[-6])
    spy_20 = pct(spy_closes[-1], spy_closes[-21])
    log(f"report_date={report_date}  SPY 單日={spy_day:+.4f} 5日={spy_5:+.4f} 20日={spy_20:+.4f}")

    valid = set(history_map)

    core_rows = [build_relative_row("板塊", i["name"], i["symbol"], history_map, spy_day, spy_5, spy_20)
                 for i in CORE_SECTORS if i["symbol"] in valid]
    theme_raw = [build_relative_row("主題板塊", i["name"], i["symbol"], history_map, spy_day, spy_5, spy_20)
                 for i in THEME_SECTORS if i["symbol"] in valid]
    theme_rows, corr_removed = filter_correlated_themes(theme_raw, history_map)

    macro_rows = []
    for item in MACRO_ASSETS:
        if not any(s in valid for s in item["symbols"]):
            log(f"大類資產群 '{item['group']}' 全部標的不可用，跳過", "WARN")
            continue
        macro_rows.append(build_macro_row(item["group"], item["symbols"], item["display"],
                                          history_map, spy_day, spy_5, spy_20,
                                          item.get("weights")))

    min_streak = int(STREAK_CFG["min_days_for_output"])
    streaks = []
    for item in CORE_SECTORS + THEME_SECTORS:
        if item["symbol"] not in valid:
            continue
        s = streak_vs_spy(history_map[item["symbol"]], spy_hist)
        if s >= min_streak:
            streaks.append({"板塊": item["name"], "連續上漲天數": s})
    streaks.sort(key=lambda x: x["連續上漲天數"], reverse=True)

    # ── 資料品質 ──
    expected_groups = {m["group"] for m in MACRO_ASSETS}
    missing_groups = sorted(expected_groups - {m["資產"] for m in macro_rows})
    critical = list(SRC_CFG.get("critical_symbols", []))
    critical_missing = [s for s in critical if s not in history_map]
    if critical_missing:
        log(f"關鍵標的缺檔：{critical_missing} —— 資金流向/大環境判定會失去這些輸入，"
            "相關結論請視為不可靠", "ERROR")
    age_days = (dt.date.today() - dt.date.fromisoformat(report_date)).days
    stale_limit = int(REPORT_CFG.get("max_report_age_days", 4))
    data_quality = {
        "report_date": report_date,
        "report_date_age_days": age_days,
        "is_stale": age_days > stale_limit,
        "stale_limit_days": stale_limit,
        "expected_symbols": len(ALL_SYMBOLS),
        "uncovered_symbols": sorted(uncovered),
        "usable_symbols": len(history_map),
        "missing_symbols": sorted(s for s in fetch_errors if s not in uncovered),
        "critical_symbols": critical,
        "critical_missing": critical_missing,
        "fetch_errors": fetch_errors,
        "dropped_by_alignment": dropped_by_alignment,
        "dropped_by_correlation": corr_removed,
        "skipped_by_budget": [s for s, e in fetch_errors.items() if "所有來源皆失敗" in e
                              and budget.exhausted()],
        "cross_source_aligned": cross_source_aligned,
        "missing_macro_groups": missing_groups,
        "sources_used": source_used,
        "elapsed_seconds": round(budget.elapsed(), 1),
    }

    if data_quality["is_stale"]:
        log(f"report_date {report_date} 距今 {age_days} 天 > {stale_limit} 天"
            "（休市日或來源延遲）", "WARN")
        if not args.allow_stale:
            log("中止（可用 --allow-stale 強制輸出）", "ERROR")
            return 3

    # ── narrative（只算一次；保留內部欄位讓 render 端不會算出不同結果）──
    from generate_narrative import generate_narrative
    from render_brief import prepare_data

    staged = {
        "core_sectors": core_rows,
        "theme_sectors": theme_rows,
        "macro_assets": macro_rows,
        "streaks": streaks,
        "report_date": report_date,
        "volume_signals": volume_signals,
        "data_quality": data_quality,
    }
    staged = prepare_data(staged)
    narrative = generate_narrative(staged, SECTORS_CFG)

    payload = {
        "report_date": report_date,
        "data_source": REPORT_CFG["data_source_template"],
        "headline": narrative["headline"],
        "macro_headline": narrative["macro_headline"],
        "macro_assets": [dict(r) for r in staged["macro_assets"]],
        "core_sectors": [dict(r) for r in staged["core_sectors"]],
        "theme_sectors": [dict(r) for r in staged["theme_sectors"]],
        "streaks": streaks,
        "interpretation": narrative["interpretation"],
        "volume_signals": volume_signals,
        "data_quality": data_quality,
    }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"WROTE {out_path}")
    log(f"REPORT_DATE={report_date}")
    log(f"資料品質：可用 {data_quality['usable_symbols']}/{data_quality['expected_symbols']}；"
        f"缺檔 {data_quality['missing_symbols'] or '無'}；"
        f"相關性移除 {corr_removed or '無'}；對齊排除 {dropped_by_alignment or '無'}；"
        f"耗時 {data_quality['elapsed_seconds']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
