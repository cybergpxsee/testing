# -*- coding: utf-8 -*-
"""最終結果彙總：日線層（Wind 1986–2026，40 年）＋ 三級聯立層（492 日），每系統＋綜合，含年代分解。

用法：python scripts/final_report.py            # 日線 40 年 + 讀三級聯立快取
      python scripts/final_report.py --since 2000   # 只看 2000 年之後
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from briefing import systems as S  # noqa: E402

DATA = ROOT / "backtest_data"


def load(name: str) -> list[dict]:
    p = DATA / f"{name}.json"
    if not p.exists():
        raise SystemExit(f"缺少 {p}（先跑 scripts/load_wind_hsi.py）")
    return json.loads(p.read_text(encoding="utf-8"))["bars"]


def sys_of(tr: dict) -> str:
    return tr.get("sys") or tr.get("name") or "?"


def pct(x):
    return "  —  " if x is None else f"{x:5.1f}%"


def row(nm, st, n_days):
    n = st["n"]
    return (f"{nm:10s} {n:>5d} {pct(st['win_rate']):>7s} {st['cum_points']:>10,.0f} "
            f"{(st['expectancy'] if st['expectancy'] is not None else 0):>8,.0f} "
            f"{(st['avg_win'] or 0):>8,.0f} {(st['avg_loss'] or 0):>8,.0f} "
            f"{(st['pl_ratio'] or 0):>6.2f} {(st['profit_factor'] or 0):>6.2f} "
            f"{st['max_drawdown_pts']:>10,.0f} {pct(st['participation_pct']):>7s}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="1986")
    ap.add_argument("--until", default="9999")
    a = ap.parse_args()
    daily = [b for b in load("hsi_daily_wind") if a.since <= b["date"] <= a.until]
    for b in daily:
        b.setdefault("amount_yi_hkd", 0.0)
    print(f"日線層樣本：{len(daily)} 根  {daily[0]['date']} → {daily[-1]['date']}")

    cx = S.Ctx(daily, S.P)
    start = max(S.P["min_live_bars"], 260)
    res = S.walk_forward(cx, start)
    tr = res["trades"]            # walk_forward 回傳 {系統名: [逐筆]}
    n_days = res["n_days"]
    by = collections.defaultdict(list)
    if isinstance(tr, dict):
        for _nm, _lst in tr.items():
            by[_nm] = list(_lst)
    else:
        for t in tr:
            by[sys_of(t)].append(t)
    print(f"   走前式樣本起點 {res.get('sample_start')} → {res.get('sample_end')}（{n_days} 個交易日）")

    print(f"\n===== 表 A｜日線層（參數凍結 systems.P，無推倉：固定止損/目標，走前式重放）=====")
    print(f"{'系統':10s} {'筆':>5s} {'勝率':>6s} {'累積點':>11s} {'期望/筆':>8s} "
          f"{'平均贏':>8s} {'平均蝕':>8s} {'盈虧比':>6s} {'PF':>6s} {'最大回撤':>10s} {'出手率':>7s}")
    order = list(S.SYSTEM_NAMES) + [S.COMPOSITE_NAME]
    for nm in order:
        st = S.stats_of(by.get(nm, []), n_days)
        print(row(nm, st, n_days) + ("" if st["n"] else "   ← 無成交"))

    print(f"\n----- 年代分解（同規格、無事后選窗；睇結論係唔係靠某一段行情）-----")
    decades = ["1986-1989", "1990-1999", "2000-2009", "2010-2019", "2020-2026"]

    def bucket(d: str) -> str:
        y = int(d[:4])
        if y < 1990:
            return decades[0]
        if y < 2000:
            return decades[1]
        if y < 2010:
            return decades[2]
        if y < 2020:
            return decades[3]
        return decades[4]

    for nm in order:
        parts = collections.defaultdict(list)
        for t in by.get(nm, []):
            # 逐筆記錄用 signal_date / entry_date / exit_date（無 date 欄）→ 用訊號日歸年，
            # 呢先至係「邊一年嘅訊號」，唔係「邊一年平倉」，先至唔會把跨年單計錯。
            d = t.get("signal_date") or t.get("entry_date") or t.get("exit_date") or ""
            parts[bucket(d)].append(t)
        cells = []
        for d in decades:
            sub = parts.get(d, [])
            if not sub:
                cells.append(f"{d}: —")
                continue
            st = S.stats_of(sub, max(1, len(sub)))
            cells.append(f"{d}: n={st['n']} {pct(st['win_rate'])} {st['cum_points']:+,.0f}")
        print(f"  {nm:10s} " + " | ".join(cells))

    print(f"\n----- 做多久/做空 -----")
    for nm in order:
        st = S.stats_of(by.get(nm, []), n_days)
        bs = st.get("by_side") or {}
        lo, sh = bs.get("做多", {}), bs.get("做空", {})
        print(f"  {nm:10s} 做多 n={lo.get('n',0)} 勝率 {pct((lo.get('wins',0)/lo['n']*100) if lo.get('n') else None)} "
              f"{lo.get('cum_points',0):+,.0f} 點｜做空 n={sh.get('n',0)} 勝率 "
              f"{pct((sh.get('wins',0)/sh['n']*100) if sh.get('n') else None)} {sh.get('cum_points',0):+,.0f} 點")

    # 表 B：三級聯立
    print("\n===== 表 B｜三級聯立（日線定方向 → 30m 出位 → 5m 執行；492 個交易日）=====")
    for fn, lab in (("_multilevel_trades_gsame5m.json", "主規格 same"),
                    ("_multilevel_trades_gbias5m.json", "對照規格 bias（事後補，唔係主結論）")):
        p = DATA / fn
        if not p.exists():
            print(f"  （缺 {fn}，先跑 backtest_multilevel.py --gate {lab.split()[0]}）")
            continue
        d = json.loads(p.read_text(encoding="utf-8"))
        tds = d["trades"]
        print(f"\n  [{lab}] 交易日 {d['diag']['sessions']}／日線有方向 {d['diag']['daily_bias_days']}")
        print(f"  {'系統':10s} {'模式':6s} {'筆':>4s} {'勝率':>6s} {'累積點':>9s} {'期望':>6s} "
              f"{'平均R':>6s} {'保本出':>7s} {'剔保本勝率':>10s} {'止損中位':>9s}")
        for nm in order:
            for mode in ("唔推倉", "推倉"):
                sub = [t for t in tds if sys_of(t) == nm and t["mode"] == mode]
                if not sub:
                    print(f"  {nm:10s} {mode:6s} {0:>4d}")
                    continue
                n = len(sub)
                sc = sum(1 for t in sub if t.get("scratch"))
                real = sum(1 for t in sub if t["win"] and not t.get("scratch"))
                cum = sum(t["points"] for t in sub)
                rs = [t["r_multiple"] for t in sub if t.get("r_multiple") is not None]
                rk = sorted(t["risk_pts"] for t in sub if t.get("risk_pts"))
                wr = sum(1 for t in sub if t["win"]) / n * 100
                wrc = (real / (n - sc) * 100) if n > sc else 0.0
                print(f"  {nm:10s} {mode:6s} {n:>4d} {wr:>5.1f}% {cum:>9,.0f} {cum/n:>+6,.0f} "
                      f"{(sum(rs)/len(rs) if rs else 0):>6.2f} {sc:>4d}({sc/n*100:>3.0f}%) {wrc:>9.1f}% "
                      f"{(rk[len(rk)//2] if rk else 0):>9,.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
