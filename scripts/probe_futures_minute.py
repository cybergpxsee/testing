# -*- coding: utf-8 -*-
"""期貨分鐘源探測器（線上跑一次就判死所有路）。

背景：用戶指出 HKFE 官方代碼 HSI（小型 MHI）、東方財富 secid 體系（推測 242.HSI）、
QuantConnect `Futures.Indices.HANG_SENG`。本機實測（2026-11-24）：
  - Yahoo：期貨 5m **通用支援**（ES=F 17,093 根，instrumentType=FUTURE），但
    `MHI=F` / `HSI=F` / `HI=F` 連**日線都 404**；Yahoo 搜尋端點對「hang seng index futures」
    只返 ^HSI(INDEX)/ETF，**冇任何 FUTURE 類型** → Yahoo 無 HKEX 恒指期貨呢個標嘅。
  - 新浪：`GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=HSI` ✅ 2,534 根日線；
    `getGlobalFuturesMiniKLine5m/30m` ❌ 「Service not found」。
  - 東方財富 MCP（妙想）：問「恒生指數期貨 HSI 日K/5分鐘」→ 映射返**指數 HSI.HI**，
    並冇期貨序列；搜尋端點對「恒指期货」只返 `100.HSI`(指數)。
  - 本機對 `push2his.eastmoney.com` / `*.gtimg.cn` 有 ProxyError/SSLError（網絡干預）
    → 東方財富原始 API 與騰訊分鐘線**本機判唔死**，要線上再測。

用法（喺 GitHub Runner 或任何境外/無代理環境）：
    python scripts/probe_futures_minute.py
輸出：每條路嘅 http 狀態、根數、首尾時間戳、同「呢條路可用/唔可用」結論。
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse

import requests

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
SINA_UA = dict(UA, Referer="https://finance.sina.com.cn")


def row(name: str, ok, detail: str) -> None:
    flag = "✅ 可用" if ok else "❌ 唔可用"
    print(f"{flag}  {name:44s} {detail}")


def yahoo(sym: str, interval: str, rng: str = "60d") -> None:
    s = urllib.parse.quote(sym, safe="")
    for host in ("query1", "query2"):
        u = f"https://{host}.finance.yahoo.com/v8/finance/chart/{s}?interval={interval}&range={rng}"
        try:
            r = requests.get(u, headers=UA, timeout=25)
            res = ((r.json().get("chart") or {}).get("result") or [{}])
            ts = res[0].get("timestamp") or []
            meta = res[0].get("meta") or {}
            row(f"Yahoo {sym} {interval}", bool(ts),
                f"http={r.status_code} 根數={len(ts)} 類型={meta.get('instrumentType')} "
                f"交易所={meta.get('exchangeName')}")
            if ts:
                return
        except Exception as e:  # noqa: BLE001
            row(f"Yahoo {sym} {interval} ({host})", False, f"{type(e).__name__}: {str(e)[:70]}")
        time.sleep(1.5)


def sina(sym: str, fn: str) -> None:
    u = (f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_="
         f"/GlobalFuturesService.{fn}?symbol={sym}")
    try:
        r = requests.get(u, headers=SINA_UA, timeout=25)
        m = re.search(r"\((.*)\)\s*;?\s*$", r.text, re.S)
        arr = json.loads(m.group(1)) if m else []
        if isinstance(arr, dict):        # 錯誤回應會係 {"__ERROR":3,...}
            row(f"新浪 {fn} {sym}", False, f"回應={str(arr)[:110]}")
            return
        ok = isinstance(arr, list) and len(arr) > 0
        row(f"新浪 {fn} {sym}", ok,
            f"http={r.status_code} 根數={len(arr) if isinstance(arr, list) else 'N/A'} "
            f"首={(arr[0] if ok else '')!s:.60}")
    except Exception as e:  # noqa: BLE001
        row(f"新浪 {fn} {sym}", False, f"{type(e).__name__}: {str(e)[:70]}")
    time.sleep(1.2)


def eastmoney(secid: str, klt: int) -> None:
    u = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    p = {"secid": secid, "klt": klt, "fqt": "0", "beg": "0", "end": "20500101", "lmt": "500",
         "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56,f57"}
    try:
        j = requests.get(u, params=p, headers=UA, timeout=25).json()
        d = (j.get("data") or {})
        k = d.get("klines") or []
        row(f"東方財富 secid={secid} klt={klt}", bool(k),
            f"根數={len(k)} 名稱={d.get('name')} 尾={(k[-1] if k else '')!s:.46}")
    except Exception as e:  # noqa: BLE001
        row(f"東方財富 secid={secid} klt={klt}", False, f"{type(e).__name__}: {str(e)[:70]}")
    time.sleep(1.2)


def eastmoney_suggest(q: str) -> None:
    try:
        j = requests.get("https://searchapi.eastmoney.com/api/suggest/get",
                         params={"input": q, "type": "14",
                                 "token": "D43BF722C8E33BDC906FB84D85E326E8", "count": "12"},
                         headers=UA, timeout=25).json()
        items = ((j.get("QuotationCodeTable") or {}).get("Data") or [])
        fut = [x for x in items if "期货" in str(x.get("SecurityTypeName")) or "FUTURE" in str(x.get("QuoteType")).upper()]
        row(f"東方財富搜尋「{q}」有冇期貨類", bool(fut),
            f"命中 {len(items)} 筆，期貨類 {len(fut)} 筆 → "
            + ("；".join(f"{x.get('QuoteID')}({x.get('Name')},{x.get('SecurityTypeName')})" for x in (fut or items)[:5]))
            )
    except Exception as e:  # noqa: BLE001
        row(f"東方財富搜尋「{q}」", False, f"{type(e).__name__}: {str(e)[:70]}")
    time.sleep(1.2)


def tencent(sym: str, minutes: int) -> None:
    for host in ("https://web.ifzq.gtimg.cn", "https://ifzq.gtimg.cn", "https://proxy.finance.qq.com"):
        u = f"{host}/appstock/app/kline/mkline?param={sym},m{minutes},320"
        try:
            r = requests.get(u, headers=UA, timeout=20)
            j = r.json()
            node = (j.get("data") or {}).get(sym) or {}
            rows = node.get(f"m{minutes}") or []
            row(f"騰訊 {sym} m{minutes} ({host.split('/')[2]})", bool(rows),
                f"http={r.status_code} 根數={len(rows)} 尾={(rows[-1] if rows else '')!s:.60}")
            if rows:
                return
        except Exception as e:  # noqa: BLE001
            row(f"騰訊 {sym} m{minutes} ({host.split('/')[2]})", False, f"{type(e).__name__}: {str(e)[:60]}")
        time.sleep(1.0)


def main() -> int:
    print("=" * 108)
    print("恒指期貨分鐘線可行性探測（邊條路攏到真期貨分鐘數據）")
    print("=" * 108)
    print("\n【0】控制組：證明端點本身冇問題（現貨指數 5 分鐘）")
    yahoo("^HSI", "5m")

    print("\n【1】Yahoo 期貨：先確認支援期貨分鐘，再確認有冇恒指期貨")
    yahoo("ES=F", "5m")          # 應該 200 → 證明 Yahoo 支援期貨分鐘
    for sym in ("MHI=F", "HSI=F", "HI=F", "MHI", "HSI"):
        yahoo(sym, "5m")
        yahoo(sym, "1d")         # 日線都 404 → 個代號根本唔存在

    print("\n【2】新浪：日線已知可用，分鐘服務本機回報 Service not found")
    sina("HSI", "getGlobalFuturesDailyKLine")
    for fn in ("getGlobalFuturesMiniKLine5m", "getGlobalFuturesMiniKLine30m", "getGlobalFuturesKLine"):
        for sym in ("HSI", "MHI"):
            sina(sym, fn)

    print("\n【3】東方財富：搜尋端點搵期貨代碼 → 再用搵到嘅 secid 打 kline")
    for q in ("恒指期货", "恒生指数期货", "HSI", "小恒指期货", "恒指"):
        eastmoney_suggest(q)
    for sec in ("242.HSI", "242.MHI", "242.HSI2611", "242.HSI2612", "100.HSI"):
        for klt in (5, 30, 101):
            eastmoney(sec, klt)
    print("  （控制組：中金所滬深 300 期貨，證明 kline 端點可用）")
    for sec in ("220.IF2503", "220.IF", "8.040120"):
        eastmoney(sec, 5)

    print("\n【4】騰訊：本機 SSL 干預，線上先至判得到")
    for sym in ("hkHSI", "hf_HSI", "whHSI", "r_hkHSI"):
        tencent(sym, 5)

    print("\n【點解呢個探測要喺線上跑】本機對 push2his.eastmoney.com / *.gtimg.cn 有 "
          "ProxyError/SSLError（網絡干預），")
    print("所以東方財富原始 API 同騰訊分鐘線喺呢部機判唔死；Yahoo／新浪兩條已經判死（見上）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
