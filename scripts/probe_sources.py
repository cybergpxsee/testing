# -*- coding: utf-8 -*-
"""数据源探针：确认「美股盘后 / 指数 / 南向」等字段在当前网络下是否真的可用。

为什么需要它：
- 美股盘后（after-hours）字段只在特定时窗有值。以 cron 00:30 UTC（08:30 北京）为例：
  夏令时 AH 时段为北京 04:00–08:00（AH 收市后 30 分钟采集，理想）；
  冬令时 AH 时段为北京 05:00–09:00（08:30 采集时 AH 还差 30 分钟才收市，拿到的是盘中值）。
- 内地网络下 Yahoo / stockanalysis 常被限流或不可达，GitHub Runner 上通常可用；
  本地探针失败不代表线上失败，反之亦然。跑一次拿到字段实况，比看文档可靠。

用法：
    python scripts/probe_sources.py --now              # 立即抓一次
    python scripts/probe_sources.py --at 04:20,08:35   # 定点抓（北京时间，逗号分隔；可跨天用 4-4:20 形式）
    python scripts/probe_sources.py --ah-window        # 自动排：今天 04:20 / 07:50 / 08:35（AH 时段中/末/采集窗）
输出：stdout + scripts/probe_result.log
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from briefing import config, sources  # noqa: E402

LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "probe_result.log")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def w(msg: str) -> None:
    print(msg)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def probe_sina_gb() -> None:
    """新浪 gb_ 盘后字段（主源）。关注 f[21..24]：盘后价 / 盘后涨跌% / 盘后涨跌额 / 盘后时刻。"""
    w("\n--- 新浪 gb_（盘后字段 f[21..24]）---")
    codes = config.AH_SYMBOLS_SINA + list(config.US_INDEX_SINA.values())
    data = sources.sina_fetch(",".join(codes))
    for c in codes:
        p = sources.parse_gb(data.get(c))
        if not p:
            w(f"  {c:10s} 无数据（网络或代码无效）")
            continue
        ah = p.get("after_hours")
        w(f"  {c:10s} close={p.get('regular_close')} pct={p.get('pct')} "
          f"prev={p.get('prev_close')} session_end={p.get('session_end_et')} | "
          f"AH={ah.get('last') if ah else '无'} {(ah.get('pct') if ah else '')} "
          f"{(ah.get('as_of_et') if ah else '')}")


def probe_stockanalysis() -> None:
    w("\n--- stockanalysis.com（ep/ec/ecp/es = 盘后价/涨跌/涨跌%/状态；OTC ADR 会 404）---")
    for t in config.AH_TICKERS_SA[:6]:
        try:
            r = requests.get(f"https://stockanalysis.com/api/quotes/s/{t}", headers=UA, timeout=15)
            j = (r.json() or {}).get("data") or {}
            w(f"  {t:6s} HTTP{r.status_code} ms={j.get('ms')} ep={j.get('ep')} ec={j.get('ec')} "
              f"ecp={j.get('ecp')} es={j.get('es')} eu={j.get('eu')}")
        except Exception as e:  # noqa: BLE001
            w(f"  {t:6s} FAILED {type(e).__name__}: {e}")


def probe_yfinance_prepost() -> None:
    w("\n--- yfinance prepost（上一交易日 16:00–20:00 ET 盘后分钟线）---")
    if not config.USE_YF:
        w("  USE_YF=0，跳过（设 USE_YF=1 再跑）")
        return
    try:
        import yfinance as yf
    except Exception as e:  # noqa: BLE001
        w(f"  yfinance 未安装：{e}")
        return
    for t in ("AAPL", "BABA", "TCEHY"):
        try:
            h = yf.Ticker(t).history(period="5d", interval="5m", prepost=True, auto_adjust=False)
            if h is None or h.empty:
                w(f"  {t:6s} empty（可能被限流/无该符号）")
                continue
            post = [i for i in h.index if i.hour >= 16 or i.hour < 4]
            if not post:
                w(f"  {t:6s} bars={len(h)} 但无盘后 bar（可能无盘后成交）")
                continue
            day = post[-1].date()
            same = [i for i in post if i.date() == day]
            last = h.loc[[same[-1]]].iloc[0]
            w(f"  {t:6s} bars={len(h)} post={len(post)} {day} AH末根 {same[-1]} "
              f"close={float(last['Close']):.2f} vol={int(last['Volume'])}")
        except Exception as e:  # noqa: BLE001
            w(f"  {t:6s} FAILED {type(e).__name__}: {e}")
        time.sleep(2)


def probe_indices() -> None:
    w("\n--- 东财 push2 指数快照（100.N225/100.KS11/100.DJIA/100.SPX/100.NDX/100.HSI/124.HSTECH/100.UDI）---")
    snap = sources.em_index_snapshot(list(config.EM_INDEX_SECID.items()))
    for k, v in snap.items():
        w(f"  {k:10s} last={v['last']} pct={v['pct']} as_of={v.get('as_of')} session={v.get('session_state')}")
    if not snap:
        w("  全部失败（网络/限流）")
    w("--- 美股期指/VIX 期货/中概 ETF（盘后方向代理）---")
    fut = sources.collect_us_futures()
    for k, v in (fut.get("futures") or {}).items():
        w(f"  {k:12s} last={v.get('last')} pct={v.get('pct')} as_of={v.get('date')} {v.get('time')}")
    ah = sources.collect_us_afterhours()
    w(f"--- 盘后聚合：n_with_ah={ah.get('n_with_ah')} status={ah.get('status')} ---")
    for r in ah.get("rows", [])[:16]:
        a = r.get("after_hours") or {}
        w(f"  {r['ticker']:7s} close={r.get('close')} AH={a.get('last')} {a.get('pct')} "
          f"{a.get('as_of_et') or r.get('no_ah_reason') or r.get('note')} xchk={r.get('cross_check_pct')}")


def probe_southbound() -> None:
    w("\n--- 南向资金（东财 datacenter；006=合计，单位百万元）---")
    sb = sources.collect_southbound({})
    w(f"  status={sb['status']} latest={sb.get('latest')}")
    w(f"  history={[(h['date'], h.get('total')) for h in sb.get('history', [])]}")
    w(f"  today(实时 kamt)={sb.get('today')}")


def run(tag: str) -> None:
    w(f"\n########## {tag} 本地 {dt.datetime.now():%Y-%m-%d %H:%M:%S} / "
      f"UTC {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M:%S} ##########")
    for fn in (probe_sina_gb, probe_stockanalysis, probe_indices,
               probe_southbound, probe_yfinance_prepost):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            w(f"  {fn.__name__} FAILED {type(e).__name__}: {e}")


def parse_at(spec: str) -> list[dt.datetime]:
    out = []
    now = dt.datetime.now()
    for s in spec.split(","):
        s = s.strip()
        if "-" in s:                      # 形如 4-4:20 表示 4 日 04:20
            dpart, tpart = s.split("-", 1)
            d = dt.date(now.year, now.month, int(dpart))
        else:
            d = now.date()
        hh, mm = s.split(":")
        t = dt.datetime.combine(d, dt.time(int(hh), int(mm)))
        if t <= now:
            t += dt.timedelta(days=1)
        out.append(t)
    return sorted(out)


if __name__ == "__main__":
    for _s in ("stdout", "stderr"):
        try:
            getattr(sys, _s).reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true")
    ap.add_argument("--at", metavar="HH:MM[,D-HH:MM]", help="定点抓取（北京时间）")
    ap.add_argument("--ah-window", action="store_true", help="自动排 04:20 / 07:50 / 08:35 三次")
    a = ap.parse_args()
    w(f"=== probe start {dt.datetime.now():%Y-%m-%d %H:%M:%S} ===")
    if a.now or not (a.at or a.ah_window):
        run("即时")
    targets = parse_at(a.at) if a.at else (
        parse_at(f"{dt.datetime.now().day}-4:20,{dt.datetime.now().day}-7:50,{dt.datetime.now().day}-8:35")
        if a.ah_window else [])
    for t in targets:
        while dt.datetime.now() < t:
            time.sleep(min(60, (t - dt.datetime.now()).total_seconds()))
        run(f"定点 {t:%H:%M}")
    w(f"=== probe end {dt.datetime.now():%Y-%m-%d %H:%M:%S} ===")
