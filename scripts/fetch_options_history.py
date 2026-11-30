# -*- coding: utf-8 -*-
"""期權歷史取數器（Alpha Vantage，需 API key）。

點解要 key：usstock 橋入面嘅 Alpha Vantage key 係管理員配置、我攞唔到；而 MCP 每次呼叫都會把
整段回應塞進對話上下文 → 用 MCP 批量取 15 年日頻數據（≈4,000 次呼叫）會撐爆上下文。
所以批量取數一定要用本機腳本直連 API，輸出直接落盤。

用法：
    $env:ALPHAVANTAGE_KEY = "你的key"
    python scripts/fetch_options_history.py --symbol BABA --start 2019-01-01 --end 2026-11-25
    python scripts/fetch_options_history.py --symbol KWEB --start 2019-01-01 --end 2026-11-25

輸出（全部落 `backtest_data/`，可中斷續跑，已抓嘅日期會跳過）：
    <SYM>_pcr.json                 日頻 put/call ratio（全鏈 + 逐到期日）  ← 2008-01-01 起可得
    <SYM>_voi_ratio.json           日頻 volume/open-interest 比
    <SYM>_chain_<YYYY-MM-DD>.json  指定日嘅完整期權鏈（OI、成交量、Greeks、bid/ask）
    <SYM>_daily.json               日線（用 Yahoo，唔使 AV key）

免費層速率：Alpha Vantage 免費 key 得 25 次/日 → 6 年日頻 PCR 要 ~150 個日曆日。
付費層（75+ 次/分鐘）先至跑得郁。腳本會顯示進度同剩餘次數，並支援 `--sleep`。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "backtest_data"
AV = "https://www.alphavantage.co/query"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def av_get(key: str, action: str, params: dict, sleep: float) -> dict:
    q = dict(function=action, apikey=key, **params)
    for attempt in range(4):
        try:
            r = requests.get(AV, params=q, headers=UA, timeout=45)
            j = r.json()
        except Exception as e:  # noqa: BLE001
            print(f"    網絡異常 {type(e).__name__}，重試 {attempt + 1}/4")
            time.sleep(5 * (attempt + 1))
            continue
        if isinstance(j, dict) and (j.get("Note") or j.get("Information") or j.get("Error Message")):
            msg = str(j.get("Note") or j.get("Information") or j.get("Error Message"))[:150]
            print(f"    速率/參數提示：{msg} → 等 60s 再試")
            time.sleep(60)
            continue
        time.sleep(sleep)
        return j
    return {}


def trading_days(start: str, end: str) -> list[str]:
    """用 Yahoo 日線推交易日历（唔靠 AV，唔使 key）。"""
    import pandas as pd
    u = (f"https://query2.finance.yahoo.com/v8/finance/chart/{sym_global}"
         f"?interval=1d&range=10y")
    try:
        j = requests.get(u, headers=UA, timeout=30).json()
        ts = ((j.get("chart") or {}).get("result") or [{}])[0].get("timestamp") or []
        ds = [date.utcfromtimestamp(t).strftime("%Y-%m-%d") for t in ts]
    except Exception:  # noqa: BLE001
        ds = []
    if not ds:      # Yahoo 失敗就用工作日近似
        d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
        ds, cur = [], d0
        while cur <= d1:
            if cur.weekday() < 5:
                ds.append(cur.strftime("%Y-%m-%d"))
            cur += timedelta(days=1)
    return [x for x in ds if start <= x <= end]


def main() -> int:
    global sym_global, DATA
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", required=True, help="BABA / KWEB / ...")
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--end", default=date.today().strftime("%Y-%m-%d"))
    ap.add_argument("--chain-dates", default="", help="要抓完整鏈嘅日期，逗號分隔（鏈很大，建議每月 1 日）")
    ap.add_argument("--sleep", type=float, default=12.5, help="兩次 AV 呼叫之間嘅間隔（免費層 25/日 → 用大啲）")
    ap.add_argument("--limit", type=int, default=0, help="本次最多抓幾多日（0=全部），方便試跑")
    ap.add_argument("--max-calls", type=int, default=0,
                    help="本次最多做幾次 AV 呼叫（0=唔設）。免費層 25/日 → workflow 建議 20 留餘地")
    ap.add_argument("--outdir", default="", help="輸出目錄（workflow 用 options_data，方便 commit 返 repo 續跑）")
    a = ap.parse_args()
    key = os.environ.get("ALPHAVANTAGE_KEY") or os.environ.get("ALPHA_VANTAGE_KEY")
    sym_global = a.symbol
    if a.outdir:
        DATA = Path(a.outdir)
        if not DATA.is_absolute():
            DATA = ROOT / DATA
    DATA.mkdir(parents=True, exist_ok=True)
    budget = {"left": a.max_calls} if a.max_calls else None

    days = trading_days(a.start, a.end)
    print(f"{a.symbol}：{a.start} → {a.end} 共 {len(days)} 個交易日")

    pcr_f = DATA / f"{a.symbol}_pcr.json"
    pcr = json.loads(pcr_f.read_text(encoding="utf-8")) if pcr_f.exists() else {}
    voi_f = DATA / f"{a.symbol}_voi_ratio.json"
    voi = json.loads(voi_f.read_text(encoding="utf-8")) if voi_f.exists() else {}

    if not key:
        print("\n⚠️ 冇 ALPHAVANTAGE_KEY → 只寫出交易日历，唔抓期權數據。")
        (DATA / f"{a.symbol}_trading_days.json").write_text(json.dumps(days), encoding="utf-8")
        print(f"    已寫 {DATA / (a.symbol + '_trading_days.json')}（{len(days)} 日）")
        print("    設定 key 之後重跑同一條命令就會續抓（已抓過嘅日期會跳過）。")
        return 2

    def spend() -> bool:
        """呼叫預算控制：免費層 25 次/日，workflow 每次跑要識得收手。"""
        if budget is None:
            return True
        if budget["left"] <= 0:
            return False
        budget["left"] -= 1
        return True

    todo = [d for d in days if d not in pcr]
    if a.limit:
        todo = todo[:a.limit]
    print(f"待抓 PCR：{len(todo)} 日（已快取 {len(pcr)} 日）"
          + (f"；本次呼叫上限 {a.max_calls} 次" if a.max_calls else ""))
    for i, d in enumerate(todo, 1):
        if not spend():
            print(f"  ⏸ 呼叫預算用盡，PCR 停在 {i - 1}/{len(todo)}；下次跑會由 {d} 續（已抓日期會跳過）")
            break
        j = av_get(key, "HISTORICAL_PUT_CALL_RATIO", {"symbol": a.symbol, "date": d}, a.sleep)
        if j.get("put_call_ratio_full_chain") is not None:
            pcr[d] = {"full": j.get("put_call_ratio_full_chain"),
                      "by_exp": {x["date"]: x["value"] for x in (j.get("put_call_ratio_by_expiration") or [])}}
        else:
            pcr[d] = None          # 明確記 null，唔准默默跳過（後果：回測要知道邊日缺）
        if i % 10 == 0 or i == len(todo):
            pcr_f.write_text(json.dumps(pcr, ensure_ascii=False), encoding="utf-8")
            print(f"  PCR {i}/{len(todo)} 已存（成功 {sum(1 for v in pcr.values() if v)}）")
    pcr_f.write_text(json.dumps(pcr, ensure_ascii=False), encoding="utf-8")

    todo2 = [d for d in days if d not in voi]
    if a.limit:
        todo2 = todo2[:a.limit]
    for i, d in enumerate(todo2, 1):
        if not spend():
            print(f"  ⏸ 呼叫預算用盡，V/OI 停在 {i - 1}/{len(todo2)}")
            break
        j = av_get(key, "HISTORICAL_VOLUME_OPEN_INTEREST_RATIO", {"symbol": a.symbol, "date": d}, a.sleep)
        voi[d] = j if j else None
        if i % 10 == 0 or i == len(todo2):
            voi_f.write_text(json.dumps(voi, ensure_ascii=False), encoding="utf-8")
            print(f"  V/OI {i}/{len(todo2)} 已存")
    voi_f.write_text(json.dumps(voi, ensure_ascii=False), encoding="utf-8")

    for d in [x.strip() for x in a.chain_dates.split(",") if x.strip()]:
        f = DATA / f"{a.symbol}_chain_{d}.json"
        if f.exists():
            continue
        if not spend():
            print(f"  ⏸ 呼叫預算用盡，鏈快照停在 {d}")
            break
        j = av_get(key, "HISTORICAL_OPTIONS", {"symbol": a.symbol, "date": d}, a.sleep)
        f.write_text(json.dumps(j, ensure_ascii=False), encoding="utf-8")
        n = len(((j.get("objects") or [{}])[0].get("top100CallContracts") or [])) if j else 0
        print(f"  鏈 {d} 已存（call 欄位數 {n}）")

    print("\n完成。下一步：python scripts/backtest_options_effect.py --symbol " + a.symbol)
    return 0


if __name__ == "__main__":
    sys.exit(main())
