# -*- coding: utf-8 -*-
"""本地回測取數工具（v4.2）：一次過把恒指多週期歷史拉到本地 cache，俾回測離線重用。

    python scripts/fetch_backtest_data.py                 # 全部拉/增量更新
    python scripts/fetch_backtest_data.py --only daily,30m
    python scripts/fetch_backtest_data.py --check          # 只做跨源互證，唔寫檔
    python scripts/fetch_backtest_data.py --out D:\\data\\hsi

設計原則（全部來自本實測，唔係照抄介紹）：
1. **每個檔都帶 provenance**（來源、擷取時間、覆蓋區間、根數、單位、時間戳口径）。
   回測出問題第一步要能回答「呢堆 bar 嚟自邊個源、咩口径」——呢個檔就係答案。
2. **增量 append、按 key 去重**（日線用 date、intraday 用 ts），唔重複拉、唔整檔覆蓋歷史。
3. **跨源互證**：拉完即比較（現貨日線 騰訊 vs 新浪期貨 vs 通達信 vs Yahoo），
   差異超過閾值就打警告並寫進 `_check.json`。兩個獨立源对唔上，通常係口径错（复權/時間戳錯格/現貨vs期貨）。
4. **唔混口徑**：現貨指數同期貨主連分開存檔；TDX 嘅量能單位同騰訊唔同 → 只留 OHLC，
   需要量能就用騰訊日線嘅 amount_yi_hkd（億港元）。

實測深度（2026-11-20，全部本機跑過）：
  • 騰訊 fqkline 現貨恒指日線：n=2000 → 2,001 根（2018-10 → 今）；n=5000 返 0 根（有上限）
  • 新浪期貨主連日線：2,534 根（2016-11 → 今）〔期端口徑、未做換月調整〕
  • 通達信 easy-tdx HK_INDEX/HSI：月線 443 根（1989/1990 → 今）、周線 700（2013 → 今）、
    日線 700（2024-01 → 今）、60m/30m/15m/5m/1m 各 700 根（30m ≈ 64 個交易日）
  • Yahoo：日線 range=max / 60m=730d / 30m=60d；⚠️ 本机而家常被 403/429（境外 Runner 一般正常）
  • Stooq：免費 CSV 已改反爬（返 HTML challenge）→ 唔可用
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from briefing import sources  # noqa: E402

DEFAULT_OUT = ROOT / "backtest_data"
KEYS_DAILY = "date"


def _now() -> str:
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _key_of(b: dict) -> str:
    return b.get("ts") or b.get("date") or ""


def load_cache(out: Path, name: str) -> dict:
    p = out / f"{name}.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {"bars": [], "provenance": []}


def merge_bars(old: list[dict], new: list[dict]) -> tuple[list[dict], int, int]:
    """按 key 去重合併；新值覆蓋舊值（源修數/复權重算時要覆蓋，唔係保留舊值）。"""
    m = {}
    for b in old:
        m[_key_of(b)] = b
    added = updated = 0
    for b in new:
        k = _key_of(b)
        if not k:
            continue
        if k in m:
            updated += 1
        else:
            added += 1
        m[k] = b
    return sorted(m.values(), key=lambda x: _key_of(x)), added, updated


def save(out: Path, name: str, bars: list[dict], prov: dict) -> dict:
    cur = load_cache(out, name)
    merged, added, updated = merge_bars(cur["bars"], bars)
    hist = cur.get("provenance") or []
    hist = [h for h in hist if h.get("source") != prov.get("source")]
    hist.append({**prov, "fetched_at": _now(), "bars_now": len(merged)})
    doc = {"bars": merged, "provenance": hist[-12:],
           "coverage": {"first": _key_of(merged[0]) if merged else None,
                        "last": _key_of(merged[-1]) if merged else None, "n": len(merged)}}
    (out / f"{name}.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"file": f"{name}.json", "n": len(merged), "added": added, "updated": updated,
            "first": doc["coverage"]["first"], "last": doc["coverage"]["last"]}


def check_sources(out: Path) -> list[dict]:
    """跨源互證：現貨日線（騰訊 / 通達信 / Yahoo）+ 現貨 vs 期貨（新浪）逐日收市對照。"""
    def closes(name):
        """日線类 cache 一律用 `date` 做 key（TDX 嘅 bar 有 ts="2024-01-17 00:00"，
        拿 ts 做 key 會同 Wind/騰訊 嘅 "2024-01-17" 对唔上 → n=0 假象）。"""
        d = load_cache(out, name)
        res = {}
        for b in d["bars"]:
            k = b.get("date") or str(b.get("ts") or "")[:10]
            if k and b.get("close") is not None:
                res[k] = b["close"]
        return res

    spot_tx = closes("hsi_daily_tencent")
    spot_wd = closes("hsi_daily_wind")        # 本地 Wind 集（用戶提供，最長 40 年）
    spot_tdx = closes("hsi_daily_tdx")
    spot_yh = closes("hsi_daily_yahoo")
    fut_sina = closes("hsi_futures_daily")
    out_rows = []
    pairs = [("現貨 Wind vs 通達信", spot_wd, spot_tdx, 0.5),
             ("現貨 Wind vs 騰訊", spot_wd, spot_tx, 0.5),
             ("現貨 Wind vs Yahoo", spot_wd, spot_yh, 0.5),
             ("現貨 騰訊 vs 通達信", spot_tx, spot_tdx, 0.5),
             ("現貨 騰訊 vs Yahoo", spot_tx, spot_yh, 0.5),
             ("現貨 Wind vs 期貨主連(新浪)", spot_wd, fut_sina, 300.0)]
    for tag, a, b, tol in pairs:
        common = sorted(set(a) & set(b))
        if not common:
            out_rows.append({"pair": tag, "n": 0, "note": "兩邊無重疊（可能未拉其中一個）"})
            continue
        diffs = [(d, round(float(a[d]) - float(b[d]), 2)) for d in common
                 if a[d] is not None and b[d] is not None]
        big = [x for x in diffs if abs(x[1]) > tol]
        out_rows.append({"pair": tag, "n": len(diffs),
                         "max_abs_diff": max((abs(x[1]) for x in diffs), default=None),
                         "mismatch_days": len(big),
                         "tol_pts": tol,
                         "sample_mismatch": big[:4],
                         "verdict": "一致" if not big else "有差異（見 sample_mismatch；現貨vs期貨屬正常，"
                                                          "現貨vs現貨就要查复權/時間戳口径）"})
    (out / "_check.json").write_text(json.dumps({"at": _now(), "rows": out_rows},
                                                ensure_ascii=False, indent=1), encoding="utf-8")
    return out_rows


def main() -> int:
    ap = argparse.ArgumentParser(description="恒指多週期回測取數（增量 + provenance + 跨源互證）")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--only", default="all",
                    help="逗號清單：daily,30m,15m,5m,1m,60m,weekly,monthly,futures,cbbs,bands,hstech")
    ap.add_argument("--daily", type=int, default=2000, help="騰訊現貨日線根數（實測上限 2000 可用、5000 返 0）")
    ap.add_argument("--tdx-count", type=int, default=700)
    ap.add_argument("--bands", type=int, default=60, help="牛熊檔位快照回看交易日數")
    ap.add_argument("--check", action="store_true", help="只做互證，唔拉數")
    ap.add_argument("--no-tdx", action="store_true", help="唔用可選源 easy-tdx（未裝就自動跳過）")
    a = ap.parse_args()
    want = set() if a.only == "all" else {x.strip() for x in a.only.split(",")}
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = []

    if a.check:
        for r in check_sources(out):
            print(f"  {r['pair']:28s} n={r.get('n')} max={r.get('max_abs_diff')} "
                  f"差異日={r.get('mismatch_days')} → {r.get('verdict')}")
        return 0

    def do(name, fetch, prov):
        try:
            bars = fetch() or []
        except Exception as e:  # noqa: BLE001
            print(f"  {name:26s} 失敗 {type(e).__name__}: {str(e)[:70]}")
            return
        if not bars:
            print(f"  {name:26s} 無數據（源被限流/未裝可選依賴）→ 保留舊 cache")
            return
        r = save(out, name, bars, prov)
        rows.append(r)
        print(f"  {name:26s} {r['n']:5d} 根（+{r['added']} / ~{r['updated']}）{r['first']} → {r['last']}")

    need = lambda k: not want or k in want  # noqa: E731
    print(f"取數 → {out}   ({_now()})")
    if need("daily"):
        do("hsi_daily_tencent",
           lambda: (sources.collect_hsi_history(60, None, a.daily).get("HSI_LONG")
                    or sources.collect_hsi_history(a.daily).get("HSI") or []),
           {"source": "tencent fqkline (hkHSI, qfq 前复權)", "instrument": "恒指現貨",
            "units": "點；amount_yi_hkd=億港元", "ts_convention": "date（交易日）"})
    if need("daily"):
        do("hsi_daily_yahoo", lambda: sources.yahoo_daily("^HSI", "max"),
           {"source": "yahoo chart API ^HSI 1d", "instrument": "恒指現貨",
            "units": "點", "ts_convention": "date（港股当地時區）"})
    if need("futures"):
        do("hsi_futures_daily", sources.sina_hsi_futures_daily,
           {"source": "sina GlobalFuturesDailyKLine (HSI 主連)", "instrument": "恒指期貨",
            "units": "點；volume=手", "ts_convention": "date",
            "warning": "期端口徑、未做換月調整 → 唔好同一份現貨策略回測混用"})
    if need("hstech"):
        do("hstech_daily_tencent",
           lambda: (sources.collect_hsi_history(60, None, a.daily).get("HSTECH_LONG")
                    or sources.collect_hsi_history(a.daily).get("HSTECH") or []),
           {"source": "tencent fqkline (hkHSTECH, qfq)", "instrument": "恒生科技現貨",
            "units": "點；amount_yi_hkd=億港元", "ts_convention": "date"})
    if need("monthly") and not a.no_tdx:
        do("hsi_monthly_tdx", lambda: sources.tdx_hsi_kline("monthly", a.tdx_count),
           {"source": "easy-tdx 通達信 HK_INDEX/HSI MONTHLY", "instrument": "恒指現貨",
            "units": "點（只取 OHLC，量能口径唔同）", "ts_convention": "date（月）",
            "note": "1989/1990 → 今，恒指全歷史；單次上限 700 根"})
    if need("weekly") and not a.no_tdx:
        do("hsi_weekly_tdx", lambda: sources.tdx_hsi_kline("weekly", a.tdx_count),
           {"source": "easy-tdx 通達信 HK_INDEX/HSI WEEKLY", "instrument": "恒指現貨",
            "units": "點（只取 OHLC）", "ts_convention": "date（周）", "note": "2013 → 今（700 根）"})
    if not a.no_tdx:
        for per in ("daily", "60m", "30m", "15m", "5m", "1m"):
            if not need(per):
                continue
            do(f"hsi_{per if per != 'daily' else 'daily'}_tdx",
               lambda p=per: sources.tdx_hsi_kline(p, a.tdx_count),
               {"source": f"easy-tdx 通達信 HK_INDEX/HSI {per}", "instrument": "恒指現貨",
                "units": "點（只取 OHLC）",
                "ts_convention": "ts = bar **開始**時間（已從 TDX 嘅結束時間減返去，對齊 Yahoo）",
                "note": sources.TDX_PERIODS[per][2]})
    if need("30m"):
        h30 = sources.collect_hsi_30m("60d", 30) or {}
        do("hsi_30m_yahoo", lambda: h30.get("bars") or [],
           {"source": f"collect_hsi_30m 實際用嘅源 = {h30.get('source') or h30.get('status')}"
                      f"（檔名保留 yahoo 只係槽位名，實際源以呢行為準）",
            "instrument": "恒指現貨",
            "units": "price=點；volume=成交量（亿股级）",
            "ts_convention": "ts = bar 開始時間（Asia/Hong_Kong）"})
    if need("bands"):
        days = sorted({b["date"] for b in load_cache(out, "hsi_30m_yahoo")["bars"]}
                      | {b["date"] for b in load_cache(out, "hsi_30m_tdx")["bars"]})
        today = __import__("datetime").date.today().isoformat()
        days = [d for d in days if d <= today]
        days = days[-a.bands:]
        if days:
            bh = sources.collect_cbbc_bands_history(days)
            r = save(out, "cbbc_bands",
                     [{"date": d, **v} for d, v in (bh.get("by_date") or {}).items()],
                     {"source": "恒生 cbbcBandChart（按 sdate 回看）",
                      "units": "相對期指張數（唔係牛熊證實際張數）",
                      "ts_convention": "date = 該日；as_of = 實際數據日（收市後 T+1）"})
            print(f"  cbbc_bands                 {r['n']} 日（+{r['added']}）{r['first']} → {r['last']}")
        else:
            print("  cbbc_bands                 跳過（先拉 30m 先有交易日清單）")

    print("\n跨源互證：")
    for r in check_sources(out):
        print(f"  {r['pair']:30s} n={r.get('n')} max|diff|={r.get('max_abs_diff')} "
              f"差異日={r.get('mismatch_days')} → {r.get('verdict')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
