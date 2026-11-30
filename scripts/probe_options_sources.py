# -*- coding: utf-8 -*-
"""期權持倉（OI）源探測器：恒指期權 / 騰訊 / 阿里 邊啲源攏到「按行使價嘅未平仓量 + 每日增減倉」。

本機（2026-11-25）已判死/判明嘅結論：
  ✅ Alpha Vantage（經 usstock 橋）：**美股期權**齊 —— `HISTORICAL_OPTIONS`（15+ 年、含 OI 與 Greeks）、
     `HISTORICAL_PUT_CALL_RATIO`（2008 起）、`HISTORICAL_VOLUME_OPEN_INTEREST_RATIO`、`REALTIME_OPTIONS`。
     實測 BABA 2026-11-20：全鏈 PCR 0.59、19 個到期日逐個 PCR → **阿里可以用**。
  ❌ Alpha Vantage 對 `0700.HK` 回 `Invalid symbol` → 港股期權唔支持。
  ❌ 妙想（mx_hk_finance_data）問「騰訊個股期權期權鏈/未平仓量」→ 只返回**股票成交量**，冇期權序列。
  ❌ 東方財富（妙想 MCP）問「恒生指數期貨/期權」→ 映射返指數，冇衍生工具序列。
  ⚠️ Yahoo v7 options 端點本機回 **401**（要 crumb+cookie，連 BABA 都 401）；yfinance 本機被限流
     → Yahoo 有冇 `0700.HK`/`9988.HK`/`^HSI` 期權鏈，**要線上先判得到**（本腳本第 1 節就係做呢件事）。
  ❌ HKEX 官網重構過：`/eng/market/data/statistics/derivatives/options*`、`/api/derivatives/...`、
     `/gateway/SecuritiesMarket/v1/stock-options/...` 全部 404；搜尋搵唔到免費批量下載端點。

線上跑：`python scripts/probe_options_sources.py`
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse

import requests

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}
SYMS = ("^HSI", "0700.HK", "9988.HK", "BABA", "TCEHY")


def row(name: str, ok: bool, detail: str) -> None:
    print(f"{'✅ 可用  ' if ok else '❌ 唔可用'}  {name:46s} {detail}")


def yahoo_with_crumb(sym: str) -> bool:
    """Yahoo v7 options 需要 cookie+crumb。呢段自己行一次完整握手，先至判得到「冇數據」定「要鑑權」。"""
    s = urllib.parse.quote(sym, safe="")
    s = s if sym != "^HSI" else "%5EHSI"
    sess = requests.Session()
    sess.headers.update(UA)
    crumb = ""
    try:
        r = sess.get("https://fc.yahoo.com", timeout=20)          # 攞 cookie（呢個端點故意返錯，cookie 仍然落）
        try:
            rc = sess.get("https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=20)
            crumb = rc.text.strip() if rc.status_code == 200 and len(rc.text) < 32 else ""
        except Exception:  # noqa: BLE001
            crumb = ""
        u = f"https://query2.finance.yahoo.com/v7/finance/options/{s}"
        if crumb:
            u += f"?crumb={urllib.parse.quote(crumb)}"
        r = sess.get(u, timeout=25)
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        res = ((j.get("optionChain") or {}).get("result") or [{}])
        opts = (res[0].get("options") or []) if res else []
        first = (res[0].get("options") or [{}])[0] if opts else {}
        calls = first.get("calls") or []
        puts = first.get("puts") or []
        has_oi = bool(calls) and ("openInterest" in calls[0])
        row(f"Youhu v7 options {sym}", bool(opts),
            f"http={r.status_code} 到期日={len(opts)} call={len(calls)} put={len(puts)} "
            f"OI欄={has_oi} crumb={'有' if crumb else '冇'}")
        return bool(opts)
    except Exception as e:  # noqa: BLE001
        row(f"Youhu v7 options {sym}", False, f"{type(e).__name__}: {str(e)[:70]}")
        return False


def yfinance_options(sym: str) -> None:
    try:
        import yfinance as yf
        t = yf.Ticker(sym)
        exp = list(t.options or [])
        ok = len(exp) > 0
        det = f"到期日數={len(exp)}"
        if ok:
            ch = t.option_chain(exp[0])
            det += (f" 首期 {exp[0]} call={len(ch.calls)} put={len(ch.puts)} "
                    f"OI欄={'openInterest' in ch.calls.columns} "
                    f"OI合計={int(ch.calls['openInterest'].fillna(0).sum()) if 'openInterest' in ch.calls.columns else 'n/a'}")
        row(f"yfinance options {sym}", ok, det)
    except Exception as e:  # noqa: BLE001
        row(f"yfinance options {sym}", False, f"{type(e).__name__}: {str(e)[:70]}")
    time.sleep(2)


def hkex_candidates() -> None:
    """HKEX 官網/端點候選。全部 404 就代表免費批量下載呢條路唔通，要改走券商 API 或付费源。"""
    cands = [
        "https://www.hkex.com.hk/eng/market/data/statistics/derivatives/options/open-interest-and-volume",
        "https://www.hkex.com.hk/eng/market/data/statistics/derivatives",
        "https://www.hkex.com.hk/Market-Data/Market-Statistics/Derivatives-Market-Statistics",
        "https://www.hkex.com.hk/api/derivatives/options/openinterest?underlying=700",
        "https://www.hkex.com.hk/gateway/SecuritiesMarket/v1/stock-options/700/open-interest",
        "https://www1.hkexnews.hk/derivatives/options/openinterest.htm",
    ]
    for u in cands:
        try:
            r = requests.get(u, headers=UA, timeout=25, allow_redirects=True)
            ct = r.headers.get("content-type", "")
            row(f"HKEX {u.split('hkex.com.hk')[-1][:44] or u[:44]}", r.status_code == 200 and len(r.text) > 3000,
                f"http={r.status_code} len={len(r.text)} {ct[:26]}")
        except Exception as e:  # noqa: BLE001
            row(f"HKEX {u[:48]}", False, f"{type(e).__name__}")
        time.sleep(1.2)


def main() -> int:
    print("=" * 104)
    print("期權持倉（OI）源探測：恒指期權 / 騰訊 / 阿里")
    print("=" * 104)
    print("\n【1】Yahoo 期權鏈（自己行 cookie+crumb 握手；本機 401 判唔到，線上先判得到）")
    for s in SYMS:
        yahoo_with_crumb(s)
        time.sleep(2)

    print("\n【2】yfinance（佢自己處理 crumb；本機常被限流）")
    for s in SYMS:
        yfinance_options(s)

    print("\n【3】HKEX 官網候選端點（404 → 免費批量下載唔通）")
    hkex_candidates()

    print("\n【4】已喺本機判明、唔使重測嘅結論")
    print("  ✅ Alpha Vantage 美股期權：HISTORICAL_OPTIONS（15+ 年、OI+Greeks）、"
          "HISTORICAL_PUT_CALL_RATIO（2008 起）、HISTORICAL_VOLUME_OPEN_INTEREST_RATIO")
    print("     實測 BABA 2026-11-20：全鏈 PCR 0.59、19 個到期日逐個 PCR → 阿里可用")
    print("  ❌ Alpha Vantage 對 0700.HK 回 Invalid symbol（港股期權唔支持）")
    print("  ❌ 妙想 mx_hk_finance_data 問騰訊個股期權 → 只返回股票成交量，冇期權序列")
    print("  ❌ 東方財富（妙想 MCP）問恒指期貨/期權 → 映射返指數 HSI.HI")
    print("\n【5】如果 1–3 全部 ❌，剩低嘅路（要帳戶或付费，唔係免費 HTTP）")
    print("  · 券商 API：富途 OpenAPI (futu-api) / 老虎 TigerOpenAPI / Interactive Brokers (ib_insync)")
    print("    → 三者都要帳戶＋token，但係唯一攏到 HKEX 個股期權與恒指期權 OI 嘅實際做法")
    print("  · HKEX Market Data Services（付费，官方按行使價 OI 日序列）")
    print("  · 第三方：Portara CQG / DataCentral / 優選期權數據商")
    return 0


if __name__ == "__main__":
    sys.exit(main())
