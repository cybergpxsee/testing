# -*- coding: utf-8 -*-
"""按用戶 2026-11-22 規格回測恒指（Wind 日線 + 30m + 5m）。逐條對應原話：

 R1 日線先判大方向（各系統用自己日線規則；綜合層 = ≥2 票多數）。只用 date < 當日 嘅日線。
 R2 切入位與止損由 30 分鐘／5 分鐘圖決定：先試 5m（結構最細），5m 無效再用 30m；兩者都只用「上一交易日已收」嘅 bar。
 R3 只掛當日單：每日開市前重新分析、重新掛；當日 16:00 未觸發 → 取消（計入 cancelled）。
 R4 觸發後：當日達目標 → 當日推倉（30m/5m 前高/前低減半 → 剩餘推保本）並平倉；
    當日未達 → 可跨日持有，到目標或止損為止（無收市強制平仓；設 20 個交易日硬上限並如實報告）。
 R5 潛在盈虧比 < 2 → 唔開單（min_rr 全部覆蓋成 2）。
 R6 獵人兩款下單：A＝2B 直接入（唔要求共鳴數）；B＝2B 之後嘅趨勢回調（突破回測／61.8）且共鳴 ≥3。

防前視：同一根 5m 內止損優先於目標；每個系統同時只持一倉。
"""
from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from briefing import intraday as ID  # noqa: E402
from briefing import systems as S  # noqa: E402

DATA = ROOT / "backtest_data"
NAMES = list(S.SYSTEM_NAMES) + [S.COMPOSITE_NAME]
PKEY = {"量價系統": "hunter", "動量系統": "momentum", "纏論系統": "chan", S.COMPOSITE_NAME: "composite"}


def load(name: str) -> list[dict]:
    return json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))["bars"]


def sessions_of(bars: list[dict]) -> dict[str, list[int]]:
    g: dict[str, list[int]] = {}
    for i, b in enumerate(bars):
        g.setdefault((b.get("date") or b["ts"][:10]), []).append(i)
    return g


def rr_ok(entry: float, stop: float, target: float, need: float) -> bool:
    risk = abs(entry - stop)
    return risk > 0 and abs(target - entry) / risk >= need


def partial_level(cx: S.Ctx, k: int, side: str, entry: float) -> float | None:
    up = side == "做多"
    a = cx.atr_at(k) or 0.0
    floor_pts = max(0.6 * a, 15.0)
    cand = [x["price"] for x in cx.pivots(k) if x["kind"] == ("high" if up else "low")
            and ((x["price"] > entry + floor_pts) if up else (x["price"] < entry - floor_pts))]
    cand.sort(key=lambda x: abs(x - entry))
    if cand:
        return round(cand[0], 2)
    return round(entry + (a if up else -a), 2) if a else None


def hunter_ok(pl: dict, mode: str) -> bool:
    st = pl.get("setup") or ""
    is_2b = ("2B" in st) or ("假跌破" in st)
    is_pull = ("突破回測" in st) or ("61.8" in st)
    score = (pl.get("score") or [0, 0])[0]
    return is_2b if mode == "A" else (is_pull and score >= 3) if mode == "B" else True


def level_plan(nm: str, cx, i: int, want: str, mode: str) -> dict | None:
    """喺指定層級（5m 或 30m ctx）攞呢個系統嘅切入位/止損/目標。"""
    if nm == S.COMPOSITE_NAME:
        sub = {}
        for x in S.SYSTEM_NAMES:
            q = S.safe_plan(S.ENGINE[x], cx, i, None, x)
            if q.get("side") in ("做多", "做空"):
                sub[x] = q
        pl = S.composite_plan(sub, i, cx)
    else:
        pl = S.safe_plan(S.ENGINE[nm], cx, i, None, nm)
    if not pl or pl.get("side") != want or not pl.get("entry"):
        return None
    if nm == "量價系統" and not hunter_ok(pl, mode):
        return None
    return pl


def simulate(daily, m30, m5, mode: str, need_rr: float, votes_min: int,
             look5: int = 8, look30: int = 4, floor_atr30: float = 1.0) -> dict:
    """look5/look30：盤前睇圖時，5m 圖最近 look5 根、30m 圖最近 look30 根之內形成嘅位都算「而家仲睇到」
       （用最新嗰個）。只取最後一根會把幾個鐘之前嘅結構位當消失，唔符合「睇圖搵切入位」。"""
    def params(base, extra=None):
        p = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
        p["composite"]["votes_min"] = votes_min
        for key in PKEY.values():
            p[key]["min_rr"] = need_rr
        if extra:
            for k, v in extra.items():
                p[k].update(v)
        return p

    ctxD = S.Ctx(daily, params(S.P))
    ctx30 = S.Ctx(m30, params(ID.p30_params()))
    p5extra = {"dual_ma": {"clock_win": 250, "ann_bars": 32472}}
    ctx5 = S.Ctx(m5, params(ID.p30_params(), p5extra))
    s30, s5 = sessions_of(m30), sessions_of(m5)
    d_dates = [b["date"] for b in daily]
    trades: list[dict] = []
    openp: dict[str, dict] = {}
    filled = cancelled = rr_reject = same_day = overnight = cap_hit = 0
    lvl_src = collections.Counter()
    min_live = params(S.P)["min_live_bars"]

    for sd in sorted(s5):
        j = max([k for k, dd in enumerate(d_dates) if dd < sd], default=-1)
        prev30 = [d for d in s30 if d < sd]
        prev5 = [d for d in s5 if d < sd]
        if j < min_live or not prev30 or not prev5:
            cancelled += 0
            continue
        i30, i5 = s30[max(prev30)][-1], s5[max(prev5)][-1]
        # R1：日線方向（只用 date < 當日）
        dpl = {}
        for nm in S.SYSTEM_NAMES:
            q = S.safe_plan(S.ENGINE[nm], ctxD, j, None, nm)
            if q.get("side") in ("做多", "做空"):
                dpl[nm] = q
        dpl[S.COMPOSITE_NAME] = S.composite_plan({nm: dpl.get(nm, {}) for nm in S.SYSTEM_NAMES}, j, ctxD)
        # R2/R3：開市前重掛當日單（優先 5m，唔得用 30m）
        pend: dict[str, dict] = {}
        for nm in NAMES:
            if nm in openp:
                continue
            want = (dpl.get(nm) or {}).get("side")
            if want not in ("做多", "做空"):
                continue
            chosen = None
            for cx, cand_idx, tag, look in ((ctx5, s5[max(prev5)], "5m", look5),
                                            (ctx30, s30[max(prev30)], "30m", look30)):
                first = cand_idx[-look] if len(cand_idx) >= look else cand_idx[0]
                for ii in [x for x in cand_idx if x >= first][::-1]:   # 由最新往舊搵，取最新有效位
                    pl = level_plan(nm, cx, ii, want, mode)
                    if not pl:
                        continue
                    stop = pl["stop"]
                    a30 = ctx30.atr_at(i30) or 0.0
                    if floor_atr30 > 0 and a30 > 0:
                        # 結構止損唔准細過 floor×ATR30：細過就向外推到下限，再重新計 R:R
                        min_risk = floor_atr30 * a30
                        if abs(pl["entry"] - stop) < min_risk:
                            stop = (pl["entry"] - min_risk) if want == "做多" else (pl["entry"] + min_risk)
                    if not rr_ok(pl["entry"], stop, pl["target"], need_rr):
                        rr_reject += 1
                        continue
                    pl = {**pl, "stop": stop}
                    chosen = (pl, tag, cx, ii)
                    break
                if chosen:
                    break
            if chosen:
                pl, tag, cx, ii = chosen
                pend[nm] = {"sys": nm, "side": want, "lvl_entry": pl["entry"], "stop": pl["stop"],
                            "target": pl["target"], "src": tag, "signal_date": sd,
                            "half": partial_level(ctx30, i30, want, pl["entry"]),
                            "risk": abs(pl["entry"] - pl["stop"])}
                lvl_src[tag] += 1
        # 日內逐根 5m：觸發成交 → 管理
        for k5 in s5[sd]:
            b = m5[k5]
            for nm in NAMES:
                tr = openp.get(nm)
                if tr is None and nm in pend:
                    p = pend[nm]
                    up = p["side"] == "做多"
                    if (b["low"] <= p["lvl_entry"] <= b["high"]) or (
                            up and b["low"] < p["lvl_entry"] <= b["high"]) or (
                            not up and b["high"] > p["lvl_entry"] >= b["low"]):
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
        cancelled += len(pend)          # R3：收市未觸發 → 全部取消
    diag = {"sessions": len(s5), "filled": filled, "cancelled": cancelled, "rr_reject": rr_reject,
            "same_day_target": same_day, "overnight_target": overnight, "cap_hit": cap_hit,
            "level_from": dict(lvl_src), "still_open": len(openp)}
    return {"trades": trades, "diag": diag}


def stat(rows):
    n = len(rows)
    if not n:
        return {"n": 0}
    pts = [r["points"] for r in rows]
    wins = [p for p in pts if p > 0]
    sc = [r for r in rows if r["scratch"]]
    real = [r for r in rows if r["win"] and not r["scratch"]]
    cum = sum(pts)
    eq = peak = dd = 0.0
    for p in pts:
        eq += p
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    rs = [r["r_multiple"] for r in rows if r.get("r_multiple") is not None]
    rk = sorted(r["risk_pts"] for r in rows)
    bh = sorted(r["bars_held"] for r in rows)
    return {"n": n, "wr": len(wins) / n * 100, "cum": cum, "exp": cum / n,
            "aw": (sum(wins) / len(wins)) if wins else 0.0,
            "al": (sum(p for p in pts if p <= 0) / max(1, n - len(wins))),
            "pf": (sum(wins) / abs(sum(p for p in pts if p <= 0))) if wins and any(p <= 0 for p in pts) else None,
            "dd": dd, "r": (sum(rs) / len(rs)) if rs else None, "sc": len(sc),
            "wr_real": (len(real) / (n - len(sc)) * 100) if n > len(sc) else None,
            "risk_med": rk[n // 2], "hold_med": bh[n // 2]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", type=int, default=2000, help="日線窗口根數（用戶指定 2000）")
    ap.add_argument("--rr", type=float, default=2.0)
    ap.add_argument("--votes", type=int, default=2)
    ap.add_argument("--mode", default="both", choices=("A", "B", "both"))
    ap.add_argument("--look5", type=int, default=8, help="5m 圖回看幾多根搵位（盤前睇圖）")
    ap.add_argument("--look30", type=int, default=4, help="30m 圖回看幾多根搵位")
    ap.add_argument("--floor", type=float, default=1.0,
                    help="止損下限 = floor×ATR30（0=唔設，即純用 5m 結構止損）")
    a = ap.parse_args()
    daily = load("hsi_daily_wind")[-a.bars:]
    m30, m5 = load("hsi_m30_wind"), load("hsi_m5_wind")
    print(f"日線窗口 {a.bars} 根（{daily[0]['date']} → {daily[-1]['date']}）｜30m {len(m30)} 根｜5m {len(m5)} 根")
    print(f"可交易窗口受分鐘資料限制：{m5[0]['date']} → {m5[-1]['date']}（{len(sessions_of(m5))} 個交易日）"
          f"｜R:R≥{a.rr}｜綜合 ≥{a.votes} 票｜同一系統同時只持一倉｜掛單只當日有效"
          f"｜盤前睇圖回看：5m {a.look5} 根、30m {a.look30} 根"
          f"｜止損下限 {a.floor}×ATR30")
    for hm in (("A", "B") if a.mode == "both" else (a.mode,)):
        lab = {"A": "獵人 A＝2B 直接入（唔要求共鳴）", "B": "獵人 B＝2B 後趨勢回調 ＋ 共鳴≥3"}[hm]
        res = simulate(daily, m30, m5, hm, a.rr, a.votes, a.look5, a.look30, a.floor)
        d = res["diag"]
        print(f"\n===== {lab} =====")
        print(f"切入層級分佈 {d['level_from']}｜成交 {d['filled']}｜當日未觸發取消 {d['cancelled']}｜"
              f"R:R 唔夠被拒 {d['rr_reject']}｜當日達標 {d['same_day_target']}｜跨日後達標 {d['overnight_target']}｜"
              f"硬上限 {d['cap_hit']}｜期末仍持倉 {d['still_open']}")
        print(f"{'系統':10s} {'筆':>4s} {'勝率':>6s} {'累積點':>9s} {'期望/筆':>8s} {'平均贏':>7s} {'平均輸':>7s} "
              f"{'PF':>5s} {'平均R':>6s} {'回撤':>9s} {'保本出':>7s} {'剔保本勝率':>10s} {'止損中位':>8s} {'持有中位(5m根)':>13s}")
        for nm in NAMES:
            st = stat([t for t in res["trades"] if t["sys"] == nm])
            if not st["n"]:
                print(f"{nm:10s} {0:>4d}  ← 無成交")
                continue
            print(f"{nm:10s} {st['n']:>4d} {st['wr']:>5.1f}% {st['cum']:>9,.0f} {st['exp']:>+8,.0f} "
                  f"{st['aw']:>7,.0f} {st['al']:>7,.0f} {(st['pf'] or 0):>5.2f} "
                  f"{(st['r'] if st['r'] is not None else 0):>6.2f} {st['dd']:>9,.0f} "
                  f"{st['sc']:>4d}({st['sc']/st['n']*100:>3.0f}%) {(st['wr_real'] or 0):>9.1f}% "
                  f"{st['risk_med']:>8,.0f} {st['hold_med']:>13d}")
        (DATA / f"_spec_v4_hunter{hm}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
