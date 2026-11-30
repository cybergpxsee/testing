# -*- coding: utf-8 -*-
"""每日 snapshot 期權鏈（Yahoo，唔使 API key）→ 自己累積 OI 歷史。

點解要呢個：Alpha Vantage 有 15+ 年歷史鏈但要 key 同速率；Yahoo 只有**當前**鏈，但每日抓一次，
時間一長就係**自己嘅 OI 日序列**，唔使 key、唔使付费。呢個係唯一免費可持續嘅路。

輸出（每個標的一個檔，按日期 append，可重跑唔會重複）：
    options_data/snapshots/<SYM>.jsonl        每行一日：到期日、行使價、OI、成交量、IV、bid/ask
    options_data/agg/<SYM>.json               每日聚合：call/put OI 合計、PCR、call wall、put wall

wall 定義（市場慣例，唔自創）：call wall = OI 最大嘅認購行使價；put wall = OI 最大嘅認沽行使價。
同時俾 top-5 OI 行使價，因為單個 wall 好時俾單一大單扭曲。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "options_data"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}


def yahoo_chain(sym: str) -> dict:
    """行一次完整 cookie+crumb 握手，攞全部到期日嘅鏈。"""
    s = urllib.parse.quote(sym, safe="")
    sess = requests.Session()
    sess.headers.update(UA)
    crumb = ""
    try:
        sess.get("https://fc.yahoo.com", timeout=20)
        rc = sess.get("https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=20)
        crumb = rc.text.strip() if rc.status_code == 200 and len(rc.text) < 32 else ""
    except Exception:  # noqa: BLE001
        crumb = ""
    u = f"https://query2.finance.yahoo.com/v7/finance/options/{s}"
    if crumb:
        u += f"?crumb={urllib.parse.quote(crumb)}"
    r = sess.get(u, timeout=30)
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    res = ((j.get("optionChain") or {}).get("result") or [{}])
    if not res:
        return {"status": r.status_code, "error": str((j.get("optionChain") or {}).get("error"))[:200],
                "expirations": [], "chains": []}
    quote = res[0].get("quote") or {}
    exps = res[0].get("expirationDates") or []
    chains = []
    for opt in (res[0].get("options") or []):
        chains.append({"expiration": opt.get("expirationDate"),
                       "calls": opt.get("calls") or [], "puts": opt.get("puts") or []})
    return {"status": r.status_code, "error": None, "underlying": quote.get("regularMarketPrice"),
            "expirations": exps, "chains": chains, "crumb": bool(crumb)}


def yahoo_all_expirations(sym: str, max_exp: int) -> dict:
    """v7 預設只返回**最近一個**到期日嘅鏈；要全部就要逐個 date= 再呼叫。
    呼叫次數 = 到期日數（BABA 18 個）→ 用 max_exp 封頂，唔好無界打 Yahoo。"""
    base = yahoo_chain(sym)
    if not base.get("expirations"):
        return base
    sess = requests.Session()
    sess.headers.update(UA)
    crumb = ""
    try:
        sess.get("https://fc.yahoo.com", timeout=20)
        rc = sess.get("https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=20)
        crumb = rc.text.strip() if rc.status_code == 200 and len(rc.text) < 32 else ""
    except Exception:  # noqa: BLE001
        crumb = ""
    s = urllib.parse.quote(sym, safe="")
    got = 0
    have = {ch.get("expiration") for ch in base["chains"]}
    for ts in (base["expirations"] or [])[:max_exp]:
        if ts in have:      # 2026-11-25 線上 artifact 發現：預設返回嗰個到期日會被重複加入 → 先去重
            continue
        u = f"https://query2.finance.yahoo.com/v7/finance/options/{s}?date={ts}"
        if crumb:
            u += f"&crumb={urllib.parse.quote(crumb)}"
        try:
            j = sess.get(u, timeout=30).json()
            res = ((j.get("optionChain") or {}).get("result") or [{}])
            for opt in ((res[0].get("options") or []) if res else []):
                base["chains"].append({"expiration": opt.get("expirationDate"),
                                       "calls": opt.get("calls") or [], "puts": opt.get("puts") or []})
                got += 1
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.5)
    base["expirations_fetched"] = got
    return base


def aggregate(day: dict) -> dict:
    """由鏈算聚合。

    ⚠️ 2026-11-25 實測（我頭一版判錯，更正）：Yahoo v7 **預設只返回最近一個到期日**，而嗰個通常係
       最新開嘅週權、OI 未落數 → 73 張合約得 1 張非零，睇落好似「OI 欄位廢咗」。
       加上 `--all-expirations` 逐個到期日抓之後，OI 有真值（BABA：call 2,277／put 4,092、
       PCR(OI) 1.80、call wall 270、put wall 25）。
       → 所以**一定要用 --all-expirations**；而本函數嘅 OI 健康檢查係防呆：萬一全部 0，
         會標 oi_available=false 並留 null，**唔准把 0 當真持倉**（否則 PCR(OI)=0 會俾人
         誤讀成「無人買認沽」）。
    """
    calls, puts = [], []
    for ch in day.get("chains") or []:
        for c in ch.get("calls") or []:
            calls.append((float(c.get("strike") or 0), int(c.get("openInterest") or 0),
                          int(c.get("volume") or 0)))
        for p in ch.get("puts") or []:
            puts.append((float(p.get("strike") or 0), int(p.get("openInterest") or 0),
                         int(p.get("volume") or 0)))
    co = sum(x[1] for x in calls)
    po = sum(x[1] for x in puts)
    cv = sum(x[2] for x in calls)
    pv = sum(x[2] for x in puts)
    n_all = len(calls) + len(puts)
    n_oi = sum(1 for x in calls + puts if x[1] > 0)
    cov = round(n_oi / n_all, 4) if n_all else 0.0
    # 2026-11-25 線上 artifact 同合約直比：AV 2026-11-20 對 BABA261218P00050000 報 OI 8,030，
    # Yahoo 2026-11-25 報 0；P00055000 AV 4,221 vs Yahoo 0。全鏈只有 5% 合約有非零 OI。
    # → 有非零值 ≠ 可用。覆蓋率低于 30% 就標記不可靠，wall/PCR 要當「疑似」而唔係事實。
    oi_live = co > 0 and po > 0
    oi_reliable = oi_live and cov >= 0.30
    top_c = sorted(calls, key=lambda x: -(x[1] if oi_live else x[2]))[:5]
    top_p = sorted(puts, key=lambda x: -(x[1] if oi_live else x[2]))[:5]
    und = day.get("underlying")
    return {"oi_available": oi_live, "oi_nonzero_coverage": cov, "oi_reliable": oi_reliable,
            "oi_contracts_with_data": n_oi, "oi_contracts_total": n_all,
            "n_call_contracts": len(calls), "n_put_contracts": len(puts),
            "call_oi": (co if oi_live else None), "put_oi": (po if oi_live else None),
            "call_volume": cv, "put_volume": pv,
            "pcr_oi": (round(po / co, 4) if (oi_live and co) else None),
            "pcr_volume": round(pv / cv, 4) if cv else None,
            "wall_basis": ("OI" if oi_reliable else
                           ("OI（⚠️覆蓋率過低，疑似唔完整）" if oi_live
                            else "成交量（OI 欄位不可用，退化口径）")),
            "call_wall": top_c[0][0] if top_c else None,
            "put_wall": top_p[0][0] if top_p else None,
            "underlying": und,
            "dist_call_wall_pct": (round((top_c[0][0] / und - 1) * 100, 2) if top_c and und else None),
            "dist_put_wall_pct": (round((top_p[0][0] / und - 1) * 100, 2) if top_p and und else None),
            "top5_call": [[x[0], (x[1] if oi_live else x[2])] for x in top_c],
            "top5_put": [[x[0], (x[1] if oi_live else x[2])] for x in top_p]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BABA,KWEB")
    ap.add_argument("--date", default="", help="snapshot 歸屬日（YYYY-MM-DD），默認今日 UTC")
    ap.add_argument("--all-expirations", action="store_true",
                    help="逐個到期日再呼叫（v7 預設只俾最近一個）；呼叫次數 = 到期日數，用 --max-exp 封頂")
    ap.add_argument("--max-exp", type=int, default=12, help="--all-expirations 時最多抓幾個到期日")
    a = ap.parse_args()
    from datetime import datetime, timezone
    day = a.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    (OUT / "snapshots").mkdir(parents=True, exist_ok=True)
    (OUT / "agg").mkdir(parents=True, exist_ok=True)
    ok = 0
    for sym in [x.strip() for x in a.symbols.split(",") if x.strip()]:
        d = yahoo_all_expirations(sym, a.max_exp) if a.all_expirations else yahoo_chain(sym)
        print(f"\n=== {sym} http={d['status']} crumb={'有' if d['crumb'] else '冇'} "
              f"到期日={len(d['expirations'])} 現價={d.get('underlying')} ===")
        if d.get("error"):
            print(f"    錯誤：{d['error'][:160]}")
        if not d.get("chains"):
            print("    ❌ 冇鏈數據（呢個標的喺 Yahoo 冇上市期權，或者被擋）")
            continue
        d["date"] = day
        d["fetched_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        f = OUT / "snapshots" / f"{sym}.jsonl"
        # 按日期去重：同一天重跑會覆蓋，唔會累積重複行
        lines = [x for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.exists() else []
        lines = [x for x in lines if json.loads(x).get("date") != day]
        lines.append(json.dumps(d, ensure_ascii=False))
        lines.sort(key=lambda x: json.loads(x)["date"])
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
        ag = aggregate(d)
        af = OUT / "agg" / f"{sym}.json"
        hist = json.loads(af.read_text(encoding="utf-8")) if af.exists() else {}
        hist[day] = ag
        af.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"    ✅ 鏈 {len(d['chains'])} 個到期日（Yahoo 列出 {len(d['expirations'])} 個）、"
              f"call {ag['n_call_contracts']}／put {ag['n_put_contracts']} 張合約")
        if not ag["oi_available"]:
            print("       ⚠️ 全部合約 OI 為 0 → 好可能係只抓咗**最近一個到期日**（最新週權 OI 未落數）。")
            print("          加 --all-expirations 重跑；本次 OI 欄位一律留 null，唔把 0 當真持倉。")
            print(f"          可用嘅只有**成交量分佈**：call vol {ag['call_volume']:,}／put vol {ag['put_volume']:,}、"
                  f"PCR(vol) {ag['pcr_volume']}")
        else:
            print(f"       OI：call {ag['call_oi']:,}／put {ag['put_oi']:,}  PCR(OI) {ag['pcr_oi']}  "
                  f"PCR(vol) {ag['pcr_volume']}")
            if not ag["oi_reliable"]:
                print(f"       ⚠️ **OI 覆蓋率只有 {ag['oi_nonzero_coverage']*100:.0f}%**"
                      f"（{ag['oi_contracts_with_data']}/{ag['oi_contracts_total']} 張合約有非零 OI）。")
                print("          同合約直比（AV 2026-11-20）：BABA261218P00050000 AV OI 8,030 vs Yahoo 0；")
                print("          P00055000 AV 4,221 vs Yahoo 0 → Yahoo 嘅 OI 唔完整，下面嘅 wall/PCR 當**疑似**，"
                      "唔好當持倉事實用。要真 OI 一定要 Alpha Vantage key 或券商 API。")
        print(f"       wall 口径：{ag['wall_basis']}｜call wall {ag['call_wall']}"
              f"（{ag['dist_call_wall_pct']}%）  put wall {ag['put_wall']}（{ag['dist_put_wall_pct']}%）")
        print(f"       top5 call {ag['top5_call']}  top5 put {ag['top5_put']}")
        print(f"       已寫 {f.relative_to(ROOT)}（累計 {len(lines)} 日）、{af.relative_to(ROOT)}")
        ok += 1
        time.sleep(3)
    print(f"\n完成：{ok} 個標的有鏈數據。snapshot 每日跑一次就會累積自己嘅 OI 日序列。")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
