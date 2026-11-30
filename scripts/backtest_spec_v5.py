# -*- coding: utf-8 -*-
"""v5：喺 v4 規格上再加兩條（用戶 2026-11-23 要求）：
   (1) 滾動窗口模擬 Yahoo 限制：每日開市前，分析只能見到「最近 window 個交易日」嘅 30m／5m 資料
       （預設 60），唔係全部 492 日歷史 → 引擎嘅預熱、pivot、ATR 都同線上一樣受限。
   (2) 切入用 5m（結構最細），但止損與目標用 30m 圖，盈虧比 1:2 都按 30m 嗰套位計。
       5m 位同 30m 止損方向唔一致（做多但 30m 止損喺入場位之上）→ 直接唔開單。
其餘保持 v4：只掛當日單、未觸發取消、翌日重掛；觸發後當日達標→推倉平倉，未達可跨日持有到目標/止損；
R:R≥2；獵人 A＝2B 直接入 / B＝2B 後趨勢回調＋共鳴≥3；綜合層 ≥2 票。
"""
from __future__ import annotations

import argparse
import collections
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("v4", str(ROOT / "scripts" / "backtest_spec_v4.py"))
v4 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(v4)          # 重用 load / sessions_of / rr_ok / partial_level / hunter_ok / stat

from briefing import intraday as ID  # noqa: E402
from briefing import systems as S  # noqa: E402

DATA = ROOT / "backtest_data"
NAMES = v4.NAMES
PKEY = v4.PKEY


def params(base, votes_min, need_rr, extra=None):
    p = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    p["composite"]["votes_min"] = votes_min
    for key in PKEY.values():
        p[key]["min_rr"] = need_rr
    if extra:
        for k, v in extra.items():
            p[k].update(v)
    return p


def level_plan_at(nm, cx, i, want, mode):
    return v4.level_plan(nm, cx, i, want, mode)


def levels_from_30m(cx30, i30, entry, want, floor_atr30):
    """用 30m 已確認結構定止損與目標（用戶原話：以 30 分圖找止損和盈虧比）。"""
    up = want == "做多"
    pv = cx30.pivots(i30)
    a = cx30.atr_at(i30) or 0.0
    floor_pts = max(floor_atr30 * a, 15.0)
    lows = [x["price"] for x in pv if x["kind"] == "low" and x["price"] < entry - floor_pts]
    highs = [x["price"] for x in pv if x["kind"] == "high" and x["price"] > entry + floor_pts]
    if up:
        stop = max(lows, default=None)
        tgt = min([x for x in highs if stop is None or x > entry], default=None)
    else:
        stop = min(highs, default=None)
        tgt = max(lows, default=None)
    if stop is None or tgt is None:
        return None
    return round(stop, 2), round(tgt, 2)


def simulate(daily, m30, m5, mode, need_rr, votes_min, window=60, look5=8, look30=4,
             risk_src="plan", floor_atr30=0.6, target_mode="pivot", ext=2.5):
    ctxD = S.Ctx(daily, params(S.P, votes_min, need_rr))
    p30 = params(ID.p30_params(), votes_min, need_rr)
    p5 = params(ID.p30_params(), votes_min, need_rr, {"dual_ma": {"clock_win": 250, "ann_bars": 32472}})
    s30, s5 = v4.sessions_of(m30), v4.sessions_of(m5)
    d_dates = [b["date"] for b in daily]
    min_live = params(S.P, votes_min, need_rr)["min_live_bars"]
    trades: list[dict] = []
    openp: dict[str, dict] = {}
    filled = cancelled = rr_reject = side_reject = same_day = overnight = cap_hit = 0
    lvl_src = collections.Counter()
    stop_from = collections.Counter()
    warm = 0

    for sd in sorted(s5):
        j = max([k for k, dd in enumerate(d_dates) if dd < sd], default=-1)
        prev30 = [d for d in s30 if d < sd][-window:]
        prev5 = [d for d in s5 if d < sd][-window:]
        if j < min_live or len(prev5) < 20 or len(prev30) < 20:
            warm += 1
            continue
        # 滾動窗口：只將「最近 window 個交易日」嘅分鐘 bar 交俾引擎（模擬 Yahoo 60d 上限）
        b30 = [m30[i] for dd in prev30 for i in s30[dd]]
        b5 = [m5[i] for dd in prev5 for i in s5[dd]]
        cx30 = S.Ctx(b30, p30)
        cx5 = S.Ctx(b5, p5)
        i30, i5 = len(b30) - 1, len(b5) - 1
        # R1 日線方向
        dpl = {}
        for nm in S.SYSTEM_NAMES:
            q = S.safe_plan(S.ENGINE[nm], ctxD, j, None, nm)
            if q.get("side") in ("做多", "做空"):
                dpl[nm] = q
        dpl[S.COMPOSITE_NAME] = S.composite_plan({x: dpl.get(x, {}) for x in S.SYSTEM_NAMES}, j, ctxD)
        # R2 切入用 5m、止損/目標用 30m；R3 只掛當日單
        pend: dict[str, dict] = {}
        for nm in NAMES:
            if nm in openp:
                continue
            want = (dpl.get(nm) or {}).get("side")
            if want not in ("做多", "做空"):
                continue
            e5 = None
            first5 = b5[-look5 if len(b5) >= look5 else 0]["ts"]
            for ii in range(i5, -1, -1):
                if ii < i5 - look5:
                    break
                q = level_plan_at(nm, cx5, ii, want, mode)
                if q:
                    e5 = q
                    break
            if not e5:
                continue
            entry = e5["entry"]
            if risk_src == "pivot":
                got = levels_from_30m(cx30, i30, entry, want, floor_atr30)
                if not got:
                    side_reject += 1      # 30m 無可用結構位（太近/無 pivot）→ 唔開單
                    continue
                stop, tgt_pivot = got
                if target_mode == "ext":
                    risk0 = abs(entry - stop)
                    target = round(entry + ext * risk0, 2) if want == "做多" else round(entry - ext * risk0, 2)
                else:
                    target = tgt_pivot
            else:
                r30 = None
                for ii in range(i30, -1, -1):
                    if ii < i30 - look30:
                        break
                    q = level_plan_at(nm, cx30, ii, want, mode)
                    if q:
                        r30 = q
                        break
                if not r30:
                    side_reject += 1
                    continue
                stop, target = r30["stop"], r30["target"]
            up = want == "做多"
            if (stop >= entry) if up else (stop <= entry):
                side_reject += 1          # 30m 止損喺錯邊 → 唔開單
                continue
            if not v4.rr_ok(entry, stop, target, need_rr):
                rr_reject += 1
                continue
            lvl_src["5m 切入"] += 1
            stop_from[f"30m（{'達標' if v4.rr_ok(entry, stop, target, need_rr) else '拒'}）"] += 1
            pend[nm] = {"sys": nm, "side": want, "lvl_entry": entry, "stop": stop, "target": target,
                        "src": "5m 切入／30m 止損", "signal_date": sd,
                        "half": v4.partial_level(cx30, i30, want, entry),
                        "risk": abs(entry - stop)}
        for k5 in s5[sd]:
            b = m5[k5]
            for nm in NAMES:
                tr = openp.get(nm)
                if tr is None and nm in pend:
                    p = pend[nm]
                    if b["low"] <= p["lvl_entry"] <= b["high"]:
                        del pend[nm]
                        filled += 1
                        openp[nm] = {**p, "stop_now": p["stop"], "halved": False, "booked": 0.0,
                                     "bars": 0, "entry_date": sd}
                    continue
                if tr is None:
                    continue
                up = tr["side"] == "做多"
                sign = 1.0 if up else -1.0
                if not tr["halved"] and tr["half"] and ((b["high"] >= tr["half"]) if up else (b["low"] <= tr["half"])):
                    tr["halved"] = True
                    tr["booked"] += 0.5 * sign * (tr["half"] - tr["lvl_entry"])
                    tr["stop_now"] = tr["lvl_entry"]
                stop_hit = (b["low"] <= tr["stop_now"]) if up else (b["high"] >= tr["stop_now"])
                tgt_hit = (b["high"] >= tr["target"]) if up else (b["low"] <= tr["target"])
                ex = why = None
                if stop_hit:
                    ex, why = tr["stop_now"], "止損" + ("（剩餘保本出）" if tr["halved"] else "")
                elif tgt_hit:
                    ex = tr["target"]
                    if sd == tr["entry_date"]:
                        same_day += 1
                        why = "當日達目標"
                    else:
                        overnight += 1
                        why = "跨日持有後達目標"
                tr["bars"] += 1
                if ex is None and tr["bars"] > 66 * 20:
                    ex, why = b["close"], "超過 20 個交易日硬上限"
                    cap_hit += 1
                if ex is not None:
                    pts = sign * (ex - tr["lvl_entry"]) + tr["booked"]
                    trades.append({"sys": nm, "side": tr["side"], "signal_date": tr["signal_date"],
                                   "entry_date": tr["entry_date"], "exit_date": sd,
                                   "entry": round(tr["lvl_entry"], 1), "exit": round(ex, 1),
                                   "stop0": round(tr["stop"], 1), "target": round(tr["target"], 1),
                                   "risk_pts": round(tr["risk"], 1), "points": round(pts, 1),
                                   "r_multiple": round(pts / tr["risk"], 2) if tr["risk"] else None,
                                   "reason": why, "halved": tr["halved"], "src": tr["src"],
                                   "bars_held": tr["bars"],
                                   "scratch": bool(tr["halved"] and abs(sign * (ex - tr["lvl_entry"])) < 1e-9),
                                   "win": pts > 0})
                    del openp[nm]
        cancelled += len(pend)
    return {"trades": trades,
            "diag": {"sessions": len(s5), "warm_skipped": warm, "filled": filled, "cancelled": cancelled,
                     "rr_reject": rr_reject, "side_reject": side_reject, "same_day_target": same_day,
                     "overnight_target": overnight, "cap_hit": cap_hit, "level_from": dict(lvl_src),
                     "still_open": len(openp)}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", type=int, default=2000)
    ap.add_argument("--rr", type=float, default=2.0)
    ap.add_argument("--votes", type=int, default=2)
    ap.add_argument("--window", type=int, default=60, help="每日可見嘅分鐘線交易日數（Yahoo 上限 60）")
    ap.add_argument("--look5", type=int, default=8)
    ap.add_argument("--look30", type=int, default=4)
    ap.add_argument("--risk-src", default="both", choices=("plan", "pivot", "both"),
                    help="plan=止損用 30m 信號自帶止損；pivot=止損/目標用 30m 結構位（用戶原話）")
    ap.add_argument("--target-mode", default="both", choices=("pivot", "ext", "both"),
                    help="pivot=目標用 30m 結構位；ext=目標用 ext×風險延伸位（獵人口徑）")
    ap.add_argument("--ext", type=float, default=2.5)
    ap.add_argument("--floor", type=float, default=0.6, help="30m 結構位離入場最少幾多 ATR30")
    ap.add_argument("--mode", default="both", choices=("A", "B", "both"))
    a = ap.parse_args()
    daily = v4.load("hsi_daily_wind")[-a.bars:]
    m30, m5 = v4.load("hsi_m30_wind"), v4.load("hsi_m5_wind")
    print(f"日線 {a.bars} 根（{daily[0]['date']} → {daily[-1]['date']}）｜分鐘線滾動窗口 **{a.window} 個交易日**"
          f"（模擬 Yahoo 上限）｜切入 5m、止損/目標 30m｜R:R≥{a.rr}｜綜合 ≥{a.votes} 票"
          f"｜只掛當日單｜未達目標可跨日持有")
    srcs = ("plan", "pivot") if a.risk_src == "both" else (a.risk_src,)
    tms = ("pivot", "ext") if a.target_mode == "both" else (a.target_mode,)
    for src in srcs:
     for tm in tms:
      if src == "plan" and tm == "ext":
          continue
      print(f"\n########## 止損/目標來源 = {src}（{'30m 信號自帶位' if src=='plan' else '30m 結構位（pivot）'}）｜目標來源={tm}）##########")
      for hm in (("A", "B") if a.mode == "both" else (a.mode,)):
        lab = {"A": "獵人 A＝2B 直接入（唔要求共鳴）", "B": "獵人 B＝2B 後趨勢回調 ＋ 共鳴≥3"}[hm]
        res = simulate(daily, m30, m5, hm, a.rr, a.votes, a.window, a.look5, a.look30,
                       src, a.floor, tm, a.ext)
        d = res["diag"]
        print(f"\n===== {lab} =====")
        print(f"成交 {d['filled']}｜當日未觸發取消 {d['cancelled']}｜R:R 唔够被拒 {d['rr_reject']}｜"
              f"30m 止損喺錯邊/無位被拒 {d['side_reject']}｜當日達標 {d['same_day_target']}｜"
              f"跨日後達標 {d['overnight_target']}｜硬上限 {d['cap_hit']}｜分鐘資料未夠嘅日數 {d['warm_skipped']}")
        print(f"{'系統':10s} {'筆':>4s} {'勝率':>6s} {'累積點':>9s} {'期望/筆':>8s} {'平均贏':>7s} {'平均輸':>7s} "
              f"{'PF':>5s} {'平均R':>6s} {'回撤':>9s} {'保本出':>7s} {'剔保本勝率':>10s} {'止損中位':>8s} {'持有中位(5m根)':>13s}")
        for nm in NAMES:
            st = v4.stat([t for t in res["trades"] if t["sys"] == nm])
            if not st["n"]:
                print(f"{nm:10s} {0:>4d}  ← 無成交")
                continue
            print(f"{nm:10s} {st['n']:>4d} {st['wr']:>5.1f}% {st['cum']:>9,.0f} {st['exp']:>+8,.0f} "
                  f"{st['aw']:>7,.0f} {st['al']:>7,.0f} {(st['pf'] or 0):>5.2f} "
                  f"{(st['r'] if st['r'] is not None else 0):>6.2f} {st['dd']:>9,.0f} "
                  f"{st['sc']:>4d}({st['sc']/st['n']*100:>3.0f}%) {(st['wr_real'] or 0):>9.1f}% "
                  f"{st['risk_med']:>8,.0f} {st['hold_med']:>13d}")
        (DATA / f"_spec_v5_{src}_{tm}_hunter{hm}_w{a.window}.json").write_text(
            json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
