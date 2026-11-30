# -*- coding: utf-8 -*-
"""用戶要求嘅三個最終變體（全部喺 40 年 Wind 日線上跑，走前式、參數只改 cx.p 副本）：
   ① 綜合層投票門檻 ≥2 票 vs ≥3 票
   ② 推倉手法（到已確認前高/前低減半 → 止損推保本 → 剩餘跟目標或 max_hold 了結）vs 唔推倉
   ③ 獵人共鳴門檻 score_min = 2 / 3 / 4 / 5 嘅曲線

重要：推倉與唔推倉用**同一條訊號流**（我喺呢個腳本自己行一次 walk，保證兩組筆數 1:1 可比），
基線筆數會同生產 `systems.walk_forward`（表 A）有小差異 → 兩边都要睇，唔好混用做跨表比較。
"""
from __future__ import annotations

import argparse
import collections
import copy
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from briefing import systems as S  # noqa: E402

DATA = ROOT / "backtest_data"
PKEY = {"量價系統": "hunter", "雙均線系統": "dual_ma", "VCP系統": "vcp",
        "動量系統": "momentum", "纏論系統": "chan", S.COMPOSITE_NAME: "composite"}


def load_daily() -> list[dict]:
    bars = json.loads((DATA / "hsi_daily_wind.json").read_text(encoding="utf-8"))["bars"]
    for b in bars:
        b.setdefault("amount_yi_hkd", 0.0)
    return bars


def half_level(cx: S.Ctx, i: int, side: str, entry: float) -> float | None:
    """日線級「已確認前高/前低」：要喺 0.6×ATR 之外，太近唔算（同日內層同一條地板邏輯）。"""
    up = side == "做多"
    a = cx.atr_at(i) or 0.0
    floor_pts = 0.6 * a
    cand = [x["price"] for x in cx.pivots(i) if x["kind"] == ("high" if up else "low")
            and ((x["price"] > entry + floor_pts) if up else (x["price"] < entry - floor_pts))]
    cand.sort(key=lambda x: abs(x - entry))
    if cand:
        return round(cand[0], 2)
    return round(entry + (a if up else -a), 2) if a else None


def walk(bars: list[dict], p: dict, start: int, push: bool) -> dict[str, list[dict]]:
    """走前式日線重放：掛單有效期 entry_valid_bars → 觸發成交 → 止損優先於目標 → 可選減半/保本 → max_hold 收市了結。"""
    cx = S.Ctx(bars, p)
    names = list(S.SYSTEM_NAMES) + [S.COMPOSITE_NAME]
    out: dict[str, list[dict]] = {nm: [] for nm in names}
    open_pos: dict[str, dict] = {}
    pending: dict[str, tuple] = {}
    for i in range(start, len(bars)):
        b = bars[i]
        # 先記錄今日嘅判斷（只用 bars[0..i]），綜合層用五系統当日判斷表決
        todays = {}
        for nm in S.SYSTEM_NAMES:
            pl = S.safe_plan(S.ENGINE[nm], cx, i, None, nm)
            if pl.get("side") in ("做多", "做空"):
                todays[nm] = pl
        comp = S.composite_plan(todays, i, cx)
        if comp.get("side") in ("做多", "做空"):
            todays[S.COMPOSITE_NAME] = comp
        for nm in names:
            st = PKEY[nm]
            mh = p[st].get("max_hold", 15)
            evb = p["entry_valid_bars"]
            tr = open_pos.get(nm)
            # 1) 有倉 → 管理
            if tr:
                up = tr["side"] == "做多"
                sign = 1.0 if up else -1.0
                if push and not tr["halved"] and tr["half"]:
                    if (b["high"] >= tr["half"]) if up else (b["low"] <= tr["half"]):
                        tr["halved"] = True
                        tr["booked"] += 0.5 * sign * (tr["half"] - tr["entry"])
                        tr["stop_now"] = tr["entry"]
                stop_hit = (b["low"] <= tr["stop_now"]) if up else (b["high"] >= tr["stop_now"])
                tgt_hit = (b["high"] >= tr["target"]) if up else (b["low"] <= tr["target"])
                exp = None
                why = None
                if stop_hit:
                    exp = min(tr["stop_now"], b["open"]) if up else max(tr["stop_now"], b["open"])
                    why = "止損" + ("（剩餘保本出）" if tr["halved"] else "")
                elif tgt_hit:
                    exp, why = tr["target"], "達目標"
                elif tr["bars"] >= mh:
                    exp, why = b["close"], f"持倉滿 {mh} 根強制了結"
                tr["bars"] += 1
                if exp is not None:
                    pts = sign * (exp - tr["entry"]) + tr["booked"]
                    out[nm].append({"sys": nm, "side": tr["side"], "signal_date": tr["signal_date"],
                                    "entry_date": b["date"] if tr["bars"] == 1 else tr["entry_date"],
                                    "exit_date": b["date"], "entry": round(tr["entry"], 1),
                                    "exit": round(exp, 1), "points": round(pts, 1),
                                    "risk_pts": round(tr["risk"], 1),
                                    "r_multiple": round(pts / tr["risk"], 2) if tr["risk"] else None,
                                    "reason": why, "halved": tr["halved"],
                                    "scratch": bool(tr["halved"] and abs(sign * (exp - tr["entry"])) < 1e-9),
                                    "win": pts > 0})
                    open_pos.pop(nm, None)
                continue
            # 2) 掛單待觸發
            if nm in pending:
                pl, exp_i = pending[nm]
                if i > exp_i:
                    pending.pop(nm, None)
                else:
                    f = S.try_fill(pl, cx, i)
                    if f:
                        open_pos[nm] = {"side": f["side"], "entry": f["entry"], "stop": f["stop"],
                                        "target": f["target"], "stop_now": f["stop"],
                                        "half": (half_level(cx, i, f["side"], f["entry"]) if push else None),
                                        "halved": False, "booked": 0.0, "bars": 0,
                                        "risk": abs(f["entry"] - f["stop"]),
                                        "signal_date": pl.get("signal_date") or b["date"],
                                        "entry_date": b["date"]}
                        pending.pop(nm, None)
                    continue
            # 3) 新訊號 → 掛單
            pl = todays.get(nm)
            if pl and pl.get("entry"):
                pending[nm] = (dict(pl), i + evb)
    return out


def stat(trades: list[dict]) -> dict:
    n = len(trades)
    if not n:
        return {"n": 0}
    pts = [t["points"] for t in trades]
    wins = [p for p in pts if p > 0]
    sc = [t for t in trades if t.get("scratch")]
    real = [t for t in trades if t["win"] and not t.get("scratch")]
    cum = sum(pts)
    eq = peak = dd = 0.0
    for p in pts:
        eq += p
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    rs = [t["r_multiple"] for t in trades if t.get("r_multiple") is not None]
    return {"n": n, "wr": len(wins) / n * 100, "cum": cum, "exp": cum / n,
            "aw": (sum(wins) / len(wins)) if wins else 0.0,
            "al": (sum(p for p in pts if p <= 0) / max(1, (n - len(wins)))),
            "dd": dd, "pf": (sum(wins) / abs(sum(p for p in pts if p <= 0))) if any(p <= 0 for p in pts) and wins else None,
            "r": (sum(rs) / len(rs)) if rs else None,
            "sc": len(sc), "wr_real": (len(real) / (n - len(sc)) * 100) if n > len(sc) else None,
            "risk_med": sorted(t["risk_pts"] for t in trades)[n // 2]}


def ci95(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    hw = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, (c - hw) * 100), min(100.0, (c + hw) * 100))


def show(label: str, res: dict, push: bool) -> None:
    print(f"\n----- {label}（{'推倉' if push else '唔推倉'}）-----")
    print(f"{'系統':10s} {'筆':>5s} {'勝率':>6s} {'95%CI':>13s} {'累積點':>10s} {'期望/筆':>8s} "
          f"{'平均贏':>7s} {'平均蝕':>7s} {'平均R':>6s} {'PF':>5s} {'最大回撤':>9s} "
          f"{'保本出':>7s} {'剔保本勝率':>10s} {'止損中位':>9s}")
    for nm, trades in res.items():
        st = stat(trades)
        if not st["n"]:
            print(f"{nm:10s} {0:>5d}  ← 無成交")
            continue
        lo, hi = ci95(int(round(st["wr"] * st["n"] / 100)), st["n"])
        print(f"{nm:10s} {st['n']:>5d} {st['wr']:>5.1f}% {lo:>5.1f}–{hi:<5.1f} {st['cum']:>10,.0f} "
              f"{st['exp']:>+8,.0f} {st['aw']:>7,.0f} {st['al']:>7,.0f} "
              f"{(st['r'] if st['r'] is not None else 0):>6.2f} {(st['pf'] or 0):>5.2f} {st['dd']:>9,.0f} "
              f"{st['sc']:>4d}({st['sc']/st['n']*100:>3.0f}%) "
              f"{(st['wr_real'] if st['wr_real'] is not None else 0):>9.1f}% {st['risk_med']:>9,.0f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="1986")
    ap.add_argument("--push-only", action="store_true")
    a = ap.parse_args()
    bars = [x for x in load_daily() if a.since <= x["date"]]
    start = max(S.P["min_live_bars"], 300)
    print(f"日線 {len(bars)} 根（{bars[0]['date']} → {bars[-1]['date']}），走前式由第 {start} 根開始")

    base = copy.deepcopy(S.P)
    v2 = copy.deepcopy(S.P); v2["composite"]["votes_min"] = 2
    for sm in (2, 3, 4, 5):
        lab = f"獵人共鳴 ≥{sm}＋綜合 ≥3 票"
        pv = copy.deepcopy(S.P); pv["hunter"]["score_min"] = sm
        show(lab, walk(bars, pv, start, False), False)
        show(lab, walk(bars, pv, start, True), True)
    lab = "獵人共鳴 ≥3＋綜合 ≥2 票"
    show(lab, walk(bars, v2, start, False), False)
    show(lab, walk(bars, v2, start, True), True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
