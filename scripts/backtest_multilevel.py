# -*- coding: utf-8 -*-
"""三級聯立回測（本地 Wind 現貨恒指，492 個交易日）：
   日線先定大方向與位置 → 30 分鐘搵結構位（entry/stop/目標/前高前低）→ 5 分鐘搵細節觸發並收窄止損。

嚴防前視（三條硬規則）：
  1) 第 D 個交易日嘅日線判斷，只能用 date < D 嘅日線；
  2) 某根 30m（開 09:30 → 收 10:00）只能在**之後**嘅 5m bar 上使用（5m ts ≥ 10:00）；
  3) 5m 第 i 根只能用 bars[0..i]；同一根內止損優先於目標（保守口径）。

兩種出场對照：推倉（到 30m 前高/前低減半 → 推保本 → 目標或 16:00 了結）vs 唔推倉（固定止損/目標 + 收市了結）。
另外記錄「止損點數」同「R」，因為 5m 細節嘅真正價值應該係**收窄止損、提高 R:R**，唔係提高勝率。

用法：python scripts/backtest_multilevel.py [--levels both|30only] [--systems 量價系統,動量系統]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from briefing import intraday as ID  # noqa: E402
from briefing import systems as S  # noqa: E402

DATA = ROOT / "backtest_data"
MODES = ("推倉", "唔推倉")


def load(name: str) -> list[dict]:
    p = DATA / f"{name}.json"
    if not p.exists():
        raise SystemExit(f"缺少 {p}（先跑 python scripts/load_wind_hsi.py）")
    return json.loads(p.read_text(encoding="utf-8"))["bars"]


def sessions(bars: list[dict]) -> dict[str, list[int]]:
    g: dict[str, list[int]] = {}
    for i, b in enumerate(bars):
        g.setdefault(b["date"], []).append(i)
    return g


def daily_views(daily: list[dict], day_names: list[str]) -> dict[str, dict]:
    """每個交易日開市前可用嘅日線判斷（嚴格 date < 當日）。"""
    d_dates = [b["date"] for b in daily]
    p30 = ID.p30_params()
    ctx = S.Ctx(daily, S.P)
    views: dict[str, dict] = {}
    for sd in day_names:
        idx = [k for k, d in enumerate(d_dates) if d < sd]
        if not idx or len(idx) < S.P["min_live_bars"]:
            views[sd] = {}
            continue
        j = idx[-1]
        plans = {}
        for nm in S.SYSTEM_NAMES:
            pl = S.safe_plan(S.ENGINE[nm], ctx, j, None, nm)
            if pl:
                plans[nm] = pl
        comp = S.composite_plan(plans, j, ctx)
        plans[S.COMPOSITE_NAME] = comp
        plans["_bar"] = d_dates[j]
        # 日線淨表決（大方向）
        net = sum(1 for p in plans.values() if isinstance(p, dict) and p.get("side") == "做多")
        net -= sum(1 for p in plans.values() if isinstance(p, dict) and p.get("side") == "做空")
        plans["_net"] = net
        plans["_bias"] = "做多" if net > 0 else ("做空" if net < 0 else "觀望")
        views[sd] = plans
    return views


def swing_level(ctx: S.Ctx, k: int, side: str, entry: float, p: dict) -> float | None:
    """30m「短期前高/前低」：最近已確認同向擺動極值，冇就用 entry ± 1×ATR30。"""
    up = side == "做多"
    a = ctx.atr_at(k)
    floor_pts = max(0.6 * (a or 0), 15.0)      # 同 intraday._partial_level 一樣嘅地板
    cand = [x["price"] for x in ctx.pivots(k) if x["kind"] == ("high" if up else "low")
            and ((x["price"] > entry + floor_pts) if up else (x["price"] < entry - floor_pts))]
    cand.sort(key=lambda x: abs(x - entry))
    if cand:
        return round(cand[0], 2)
    return round(entry + (a if up else -a) * p["partial_floor_atr"], 2) if a else None


def tight_stop(ctx5: S.Ctx, k5: int, side: str, entry: float, wide_stop: float,
               atr30: float | None) -> tuple[float, str]:
    """用 5m 結構收緊止損，但**唔可以收到噪音以內**。

    教訓（本機第一版就係咁錯）：只按 5m 最近擺動點收止損，喺恒指上會收到 3–14 點，
    即一根 5m 陰陽燳嘅正常波動都企唔住 → 勝率被噪音打晒、R:R 又變異形（風險 3 點、目標幾千點），
    成組統計直接失去意義。所以止損地板 = **0.6×ATR30**（呢單係用 30m 結構做嘅，風險必須同
    30m 嘅噪音尺度匹配），同時唔准寬過 30m 原止損。
    """
    up = side == "做多"
    a5 = ctx5.atr_at(k5) or 0.0
    floor_pts = max(0.6 * (atr30 or 0.0), 0.5 * a5, 15.0)   # 15 點係恒指現貨日内嘅絕對下限量級
    cand = [x["price"] for x in ctx5.pivots(k5) if x["kind"] == ("low" if up else "high")
            and ((x["price"] < entry) if up else (x["price"] > entry))]
    cand.sort(key=lambda x: abs(x - entry))
    s = wide_stop
    kind = "沿用 30m 止損"
    if cand:
        raw = cand[0] + (-0.15 * a5 if up else 0.15 * a5)
        s = max(raw, entry - floor_pts) if up else min(raw, entry + floor_pts)
        kind = "5m 結構止損（有地板）"
    # 唔准寬過 30m 原止損（否則 30m 位置失效條件就俾我改大咗）
    if up:
        s = min(s, wide_stop)
    else:
        s = max(s, wide_stop)
    if (s >= entry) if up else (s <= entry):
        return wide_stop, "沿用 30m 止損（5m 收紧无效）"
    return round(s, 2), kind


def run(daily: list[dict], m30: list[dict], m5: list[dict], levels: str = "both",
        systems_sel: list[str] | None = None, use_5m_stop: bool = True, gate: str = "same",
        votes_min: int | None = None) -> dict:
    p = ID.p30_params()
    p5 = ID.p30_params()
    if votes_min:
        p["composite"]["votes_min"] = int(votes_min)
        p5["composite"]["votes_min"] = int(votes_min)
    p5["atr_n"] = 14
    p5["swing_atr"] = 0.5
    p5["dual_ma"]["clock_win"] = 250        # 5m：250 根 ≈ 4 個交易日做時鐘帶回歸
    p5["dual_ma"]["ann_bars"] = 32472       # 5m：一年 ≈ 492 日 × 66 根（唔准用日線嘅 250）
    p5["momentum"]["look"] = 24            # 5m：24 根 ≈ 2 個鐘
    p5["momentum"]["time_stop"] = 12
    p5["hunter"]["max_hold"] = 24          # 5m：24 根 ≈ 2 個鐘（橫跨半日；收市一律強制了結）
    p5["entry_valid_bars"] = 8             # 5m 掛單有效期 8 根（40 分鐘）

    ctx30 = S.Ctx(m30, p)
    ctx5 = S.Ctx(m5, p5)
    s30, s5 = sessions(m30), sessions(m5)
    day_names = sorted(s5)
    views = daily_views(daily, day_names)

    trades = []
    diag = {"sessions": len(day_names), "daily_bias_days": 0, "m30_signal_days": 0,
            "m5_triggers": 0, "no_daily": 0}
    sel = list(systems_sel) if systems_sel else list(S.SYSTEM_NAMES)
    sel.append(S.COMPOSITE_NAME)   # 綜合層一齊計，先至有「最終」對照

    for mode in MODES:
        for sd in day_names:
            dv = views.get(sd) or {}
            bias = dv.get("_bias")
            if bias not in ("做多", "做空"):
                continue
            closed_today: set[str] = set()      # 每個系統每個交易日最多一張單
            ks30 = s30.get(sd) or []
            ks5 = s5[sd]
            # 30m：逐根出判斷，記錄「邊個時間點之後」可用
            m30_state: dict[str, dict] = {}     # nm -> plan（最近一根已收 30m）
            open_pos: dict[str, dict] = {}
            pending: dict[str, tuple] = {}
            for j, k30 in enumerate(ks30):
                plans30: dict[str, dict] = {}
                for nm in [x for x in sel if x in S.ENGINE]:   # 綜合層唔係引擎，靠表決產生
                    dplan = dv.get(nm) or {}
                    want = bias if gate == "bias" else dplan.get("side")
                    if want not in ("做多", "做空"):
                        continue
                    pl30 = S.safe_plan(S.ENGINE[nm], ctx30, k30, None, nm)
                    if pl30 and pl30["side"] == want and pl30.get("entry"):
                        pl30["_half"] = swing_level(ctx30, k30, pl30["side"], pl30["entry"], p)
                        m30_state[nm] = pl30
                        plans30[nm] = pl30
                # 綜合層：用「同一根 30m 上五系統嘅 30m 判斷」表決（>=votes_min 先出手），
                # 同日線綜合方向唔衝突才留單 → 呢個先至係「五系統綜合判斷」喺日內層嘅定義。
                if S.COMPOSITE_NAME in sel and plans30:
                    dcomp = dv.get(S.COMPOSITE_NAME) or {}
                    cwant = bias if gate == "bias" else dcomp.get("side")
                    comp = S.composite_plan(plans30, k30, ctx30)
                    if (comp.get("side") in ("做多", "做空") and comp.get("entry")
                            and comp["side"] == cwant):
                        comp["_half"] = swing_level(ctx30, k30, comp["side"], comp["entry"], p)
                        m30_state[S.COMPOSITE_NAME] = comp
            # 5m：用「已收 30m」嘅判斷搵細節觸發
            usable_until = None   # 可用 30m 判斷嘅時間界線
            ptr = 0
            for k5 in ks5:
                b5 = m5[k5]
                # 推進：嗰根 30m 收咗未？（30m ts 係開始時間 → 結束 = ts + 30min）
                while ptr < len(ks30):
                    k30 = ks30[ptr]
                    end30 = dt.datetime.strptime(m30[k30]["ts"], "%Y-%m-%d %H:%M") + dt.timedelta(minutes=30)
                    if end30 <= dt.datetime.strptime(b5["ts"], "%Y-%m-%d %H:%M"):
                        ptr += 1
                        usable_until = end30
                    else:
                        break
                for nm in sel:
                    dplan = dv.get(nm) or {}
                    want = bias if gate == "bias" else dplan.get("side")
                    if want not in ("做多", "做空"):
                        continue
                    up = want == "做多"
                    # 開倉／掛單
                    if nm not in open_pos and nm in pending:
                        pl, exp = pending[nm]
                        if k5 > exp:
                            pending.pop(nm, None)
                        else:
                            f = S.try_fill(pl, ctx5, k5)
                            if f:
                                a30 = ctx30.atr_at(ks30[ptr - 1]) if ptr > 0 else None
                                if use_5m_stop:
                                    f["stop"], f["stop_kind"] = tight_stop(
                                        ctx5, k5, f["side"], f["entry"], f["stop"], a30)
                                else:
                                    f["stop_kind"] = "只用 30m 止損（5m 唔收緊）"
                                open_pos[nm] = {"side": f["side"], "entry": f["entry"], "stop": f["stop"],
                                                "target": f["target"], "stop_now": f["stop"],
                                                "half": pl.get("_half"), "halved": False, "booked": 0.0,
                                                "entry_ts": b5["ts"], "bars": 0, "risk": abs(f["entry"] - f["stop"]),
                                                "stop_kind": f["stop_kind"], "setup": pl.get("setup")}
                                pending.pop(nm, None)
                    if (nm not in open_pos and nm not in pending and nm not in closed_today
                            and m30_state.get(nm) and ptr > 0):
                        pl = m30_state[nm]
                        if pl.get("side") == want and pl.get("entry"):
                            pl = dict(pl)
                            pl["_i"] = k5
                            pending[nm] = (pl, k5 + p5["entry_valid_bars"])
                            diag["m5_triggers"] += 1
                    tr = open_pos.get(nm)
                    if not tr:
                        continue
                    tr["bars"] += 1
                    # 減半 + 推保本
                    if mode == "推倉" and not tr["halved"] and tr["half"]:
                        hit = (b5["high"] >= tr["half"]) if up else (b5["low"] <= tr["half"])
                        if hit:
                            tr["halved"] = True
                            sign = 1.0 if up else -1.0
                            tr["booked"] += 0.5 * sign * (tr["half"] - tr["entry"])
                            tr["stop_now"] = tr["entry"]
                    stop_hit = (b5["low"] <= tr["stop_now"]) if up else (b5["high"] >= tr["stop_now"])
                    tgt_hit = (b5["high"] >= tr["target"]) if up else (b5["low"] <= tr["target"])
                    sign = 1.0 if up else -1.0
                    exit_px = exit_why = None
                    if stop_hit:
                        exit_px = min(tr["stop_now"], b5["open"]) if up else max(tr["stop_now"], b5["open"])
                        exit_why = "止損（5m）" + ("，剩餘保本出" if tr["halved"] else "")
                    elif tgt_hit:
                        exit_px = tr["target"]
                        exit_why = "達目標（5m）"
                    elif k5 == ks5[-1]:
                        exit_px = b5["close"]
                        exit_why = "收市了結（16:00）"
                    if exit_px is not None:
                        pts = sign * (exit_px - tr["entry"]) + tr["booked"]
                        trades.append({"sys": nm, "mode": mode, "side": tr["side"], "date": sd,
                                       "stop": round(tr["stop"], 1), "target": round(tr["target"], 1),
                                       "half_at": tr["half"], "entry_minus_half": (round(tr["half"] - tr["entry"], 1) if tr["half"] else None),
                                       "entry": round(tr["entry"], 1), "exit": round(exit_px, 1),
                                       "points": round(pts, 1), "risk_pts": round(tr["risk"], 1),
                                       "r_multiple": round(pts / tr["risk"], 2) if tr["risk"] else None,
                                       "win": pts > 0, "scratch": bool(tr["halved"] and abs(sign * (exit_px - tr["entry"])) < 1.0),
                                       "halved": tr["halved"], "bars_held": tr["bars"],
                                       "stop_kind": tr["stop_kind"], "exit": round(exit_px, 1),
                                       "exit_reason": exit_why, "entry_ts": tr["entry_ts"],
                                       "signal_date": sd})
                        open_pos.pop(nm, None)
                        closed_today.add(nm)
            if ptr > 0:
                diag["m30_signal_days"] += 1
    diag["daily_bias_days"] = sum(1 for sd in day_names if (views.get(sd) or {}).get("_bias") in ("做多", "做空"))
    diag["no_daily"] = len(day_names) - diag["daily_bias_days"]
    return {"trades": trades, "diag": diag, "params_5m": {"look": p5["momentum"]["look"],
            "valid": p5["entry_valid_bars"], "swing_atr": p5["swing_atr"]}}


def summarize(res: dict) -> None:
    tr = res["trades"]
    print(f"\n交易日 {res['diag']['sessions']}；日線有方向 {res['diag']['daily_bias_days']} 日；"
          f"日線無方向 {res['diag']['no_daily']} 日；5m 觸發嘗試 {res['diag']['m5_triggers']} 次；"
          f"成交 {len(tr)} 筆")
    print(f"\n{'系統':10s} {'模式':6s} {'筆':>4s} {'勝率':>7s} {'累積點':>9s} {'期望/筆':>8s} "
          f"{'平均R':>7s} {'保本出局':>8s} {'剔保本勝率':>11s} {'止損中位(點)':>12s}")
    for nm in list(S.SYSTEM_NAMES) + [S.COMPOSITE_NAME]:
        for mode in MODES:
            sub = [t for t in tr if t["sys"] == nm and t["mode"] == mode]
            if not sub:
                print(f"{nm:12s} {mode:6s} {0:>4d}    —        —        —       —        —          —            —")
                continue
            n = len(sub)
            wins = [t for t in sub if t["win"]]
            sc = [t for t in sub if t["scratch"]]
            real = [t for t in wins if not t["scratch"]]
            cum = sum(t["points"] for t in sub)
            rk = sorted(t["risk_pts"] for t in sub)
            rs = [t["r_multiple"] for t in sub if t["r_multiple"] is not None]
            print(f"{nm:12s} {mode:6s} {n:>4d} {len(wins)/n*100:>6.1f}% {cum:>9,.0f} {cum/n:>8,.0f} "
                  f"{(sum(rs)/len(rs) if rs else 0):>7.2f} {len(sc):>5d}({len(sc)/n*100:>4.0f}%) "
                  f"{(len(real)/(n-len(sc))*100 if n>len(sc) else 0):>10.1f}% {rk[n//2]:>12,.0f}")
    tot = {}
    for mode in MODES:
        sub = [t for t in tr if t["mode"] == mode]
        if sub:
            cum = sum(t["points"] for t in sub)
            sc = sum(1 for t in sub if t["scratch"])
            tot[mode] = (len(sub), sum(1 for t in sub if t["win"]) / len(sub) * 100, cum, cum / len(sub), sc)
            print(f"\n全部系統｜{mode}: n={tot[mode][0]} 勝率 {tot[mode][1]:.1f}% 累積 {tot[mode][2]:+,.0f} 點 "
                  f"期望 {tot[mode][3]:+,.0f} 保本出局 {tot[mode][4]}")
    if len(tot) == 2:
        d_win = tot["推倉"][1] - tot["唔推倉"][1]
        d_cum = tot["推倉"][2] - tot["唔推倉"][2]
        print(f"\n推倉嘅淨效應：勝率 {d_win:+.1f}pp，累積點 {d_cum:+,.0f}（勝率升而累積跌＝口径被保本單扭曲）")
    # 例子
    ex = [t for t in tr if t["sys"] == "量價系統"][:4]
    if ex:
        print("\n例（量價系統）:")
        for t in ex:
            print(f"  {t['date']} {t['side']} 入 {t['entry']:,.0f} 止 {t['risk_pts']:,.0f} 點 "
                  f"出 {t['exit']:,.0f} → {t['points']:+,.0f} 點（{t['r_multiple']}R） {t['exit_reason']} 止損类型={t['stop_kind']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--levels", default="both")
    ap.add_argument("--systems", default="")
    ap.add_argument("--votes", type=int, default=0,
                    help="覆蓋綜合層投票門檻（0=用預設 ≥3 票；2 = 用戶要求嘅 ≥2 票對照）")
    ap.add_argument("--gate", default="same", choices=("same", "bias"),
                    help="same=同一系統嘅日線信號+30m信號都要同向（預設，最嚴）；"
                         "bias=日線淨表決定大方向，30m 信號同向即可（鬆啲）")
    ap.add_argument("--no-5m-stop", action="store_true",
                    help="對照組：止損只用 30m 結構位，唔用 5m 收緊（睇 5m 細節有冇貢獻）")
    a = ap.parse_args()
    daily = load("hsi_daily_wind")
    m30 = load("hsi_m30_wind")
    m5 = load("hsi_m5_wind")
    print(f"日線 {len(daily)} 根（{daily[0]['date']} → {daily[-1]['date']}）｜"
          f"30m {len(m30)} 根｜5m {len(m5)} 根")
    sel = [x for x in a.systems.split(",") if x.strip()] or None
    res = run(daily, m30, m5, a.levels, sel, not a.no_5m_stop, a.gate, a.votes or None)
    print("止損口徑：", "5m 收緊（有地板）" if not a.no_5m_stop else "只用 30m 止損")
    summarize(res)
    tag = ("g" + a.gate) + ("5m" if not a.no_5m_stop else "30") + (f"v{a.votes}" if a.votes else "")
    (DATA / f"_multilevel_trades_{tag}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1),
                                                          encoding="utf-8")
    print(f"明細寫入 {DATA / ('_multilevel_trades_' + tag + '.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
