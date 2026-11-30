# -*- coding: utf-8 -*-
"""恒指期貨 **30 分鐘／5 分鐘** 回測（用戶 2026-11-23 要求，預設最近 3 年）。

執行規格（沿用用戶先前指定）：
 R1 日線定大方向（用**真實期貨日線**，只用 date < 當日 嘅資料）。
 R2 切入位用 5m 圖；止損與目標用 30m 圖（結構位）；R:R≥2，唔夠就用 2.5R 延伸。
 R3 只掛當日單：每日開市前重新分析、重新掛；當日未觸發 → 取消。
 R4 觸發後：當日達目標 → 推倉（30m 前高/前低減半 → 剩餘推保本）並平倉；
    當日未達 → 可跨日持有到目標或止損。
 R5 同一系統同時只持一倉；同一根 5m 內止損優先於目標。
 R6 獵人 A＝2B 直接入 / B＝2B 後回調＋共鳴≥3；動量只做前 2 浪。

⚠️ 兩個數據限制（結果要連呢兩條一齊睇）：
 1. CFD 分鐘線兩源 noise/signal = 0.91–0.98（30m 方向翻轉率 27–37%）→ 日內信號有相當部分係
    「揀咗邊家 feed」嘅函數，唔係市場函數。呢度用 Dukascopy（兩源中較貼近真期貨：日收益相關 0.989）。
 2. CFD volume 不可用（HistData 全 0；Dukascopy 係 tick 計數，95 分位=0）→ 引擎嘅放量門無法評分。
    本檔跑兩款：
      vol=off  → amount 設 None，放量門一律 False（誠實但會餓死動量系統，因為量能係佢嘅先決門）
      vol=range→ 用「本根高低幅 / 20 根均高低幅」做**波動擴張代理**取代量能（明確標註係代理，唔係成交量）
"""
from __future__ import annotations

import argparse
import collections
import copy
import json
import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from briefing import intraday as ID  # noqa: E402
from briefing import systems as S  # noqa: E402

DATA = ROOT / "backtest_data"
CFD_DIR = Path(r"D:\Trading Course\data\cfd hsi future")
FUT_XLSX = Path(r"D:\Trading Course\data\恒指期貨_日K線_2016-2026.xlsx")
HL_FIX = 1 / 0.785          # CFD 振幅低估真期貨 22% → 止損/區間寬度校正
PKEY = {"量價系統": "hunter", "動量系統": "momentum", "纏論系統": "chan", "三系統綜合": "composite"}
NAMES = list(S.SYSTEM_NAMES) + [S.COMPOSITE_NAME]


def load_futures_daily() -> list[dict]:
    d = pd.read_excel(FUT_XLSX, sheet_name="恒指期貨_主連日K")
    d["日期"] = pd.to_datetime(d["日期"])
    out = []
    for r in d.sort_values("日期").to_dict("records"):
        out.append({"date": r["日期"].strftime("%Y-%m-%d"), "open": float(r["開盤"]),
                    "high": float(r["最高"]), "low": float(r["最低"]), "close": float(r["收盤"]),
                    "amount_yi_hkd": (float(r.get("成交量(手)") or 0) * float(r["收盤"]) * 50 / 1e8)
                    or None})
    return out


def load_spot_daily() -> list[dict]:
    """Wind 現貨日線 → simulate() 需要嘅 bar 形狀（含 amount_yi_hkd）。"""
    bars = json.loads((DATA / "hsi_daily_wind.json").read_text(encoding="utf-8"))["bars"]
    return [{"date": b["date"], "open": float(b["open"]), "high": float(b["high"]),
             "low": float(b["low"]), "close": float(b["close"]),
             "amount_yi_hkd": b.get("amount_yi_hkd")} for b in bars]


def load_spot_tf(tf: str, years: float, vol_mode: str) -> list[dict]:
    """Wind 現貨指數分鐘集（本地快取）→ 同 `load_cfd` 一樣嘅 bar 形狀，用嚟做同口徑跨源對照。"""
    f = DATA / f"hsi_m{tf}_wind.json"
    if not f.exists():
        return []
    bars = json.loads(f.read_text(encoding="utf-8"))["bars"]
    ds = sorted({b.get("date") or str(b.get("ts"))[:10] for b in bars})
    cut = ds[max(0, len(ds) - int(365.25 * years))] if years else None
    out = []
    for b in bars:
        d = b.get("date") or str(b.get("ts"))[:10]
        if cut and d < cut:
            continue
        ts = b.get("ts") or f"{d} {b.get('time') or ''}"
        out.append({"ts": ts, "date": d, "time": ts[-5:] if len(ts) >= 16 else (b.get("time") or ""),
                    "open": float(b["open"]), "high": float(b["high"]), "low": float(b["low"]),
                    "close": float(b["close"]), "volume": b.get("volume"),
                    "amount_yi_hkd": b.get("amount_yi_hkd")})
    out.sort(key=lambda x: x["ts"])
    return out


def load_cfd(tf: str, years: float, vol_mode: str) -> list[dict]:
    """讀 Dukascopy 30m/5m，只留 core 時段（HKT 09:15-12:00 / 13:00-16:15），取最近 years 年。"""
    f = CFD_DIR / f"HKGIDXHKD_dukascopy_M{tf}.parquet"
    d = pd.read_parquet(f)
    d["ts_hkt"] = pd.to_datetime(d["ts_hkt"])
    full = 30 if tf == "30" else 5
    d = d[(d["session"] == "core") & (d["n"] >= full)]
    d = d.sort_values("ts_hkt")
    cut = d["ts_hkt"].max() - pd.Timedelta(days=int(365.25 * years))
    d = d[d["ts_hkt"] >= cut]
    bars = []
    for r in d.to_dict("records"):
        ts = r["ts_hkt"]
        bars.append({"ts": ts.strftime("%Y-%m-%d %H:%M"), "date": ts.strftime("%Y-%m-%d"),
                     "time": ts.strftime("%H:%M"), "open": float(r["open"]), "high": float(r["high"]),
                     "low": float(r["low"]), "close": float(r["close"]), "volume": None,
                     "amount_yi_hkd": None})
    if vol_mode == "range":
        # 波動擴張代理：本根高低幅 × 收盤 × 50（換成同名義額量級），令引擎嘅「放量」門變成「波動擴張」門
        hl = [b["high"] - b["low"] for b in bars]
        for i, b in enumerate(bars):
            lo = max(0, i - 20)
            avg = sum(hl[lo:i]) / max(1, i - lo)
            b["amount_yi_hkd"] = round(hl[i] * b["close"] * 50 / 1e8, 4) if avg > 0 else None
            b["_range_ratio"] = round(hl[i] / avg, 3) if avg > 0 else None
    return bars


def sessions_of(bars: list[dict]) -> dict[str, list[int]]:
    g: dict[str, list[int]] = {}
    for i, b in enumerate(bars):
        g.setdefault(b["date"], []).append(i)
    return g


def rr_ok(entry, stop, target, need):
    risk = abs(entry - stop)
    return risk > 0 and abs(target - entry) / risk >= need


def levels_from_30m(cx30, i30, entry, want, floor_atr30):
    up = want == "做多"
    pv = cx30.pivots(i30)
    a = (cx30.atr_at(i30) or 0.0) * HL_FIX
    floor_pts = max(floor_atr30 * a, 20.0)
    lows = [x["price"] for x in pv if x["kind"] == "low" and x["price"] < entry - floor_pts]
    highs = [x["price"] for x in pv if x["kind"] == "high" and x["price"] > entry + floor_pts]
    if up:
        stop = max(lows, default=None)
        tgt = min(highs, default=None)
    else:
        stop = min(highs, default=None)
        tgt = max(lows, default=None)
    if stop is None or tgt is None:
        return None
    return round(stop, 1), round(tgt, 1)


def level_plan(nm, cx, i, want, hmode):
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
    st = pl.get("setup") or ""
    if nm == "量價系統":
        is_2b = ("2B" in st) or ("假跌破" in st)
        is_pull = ("突破回測" in st) or ("61.8" in st)
        if hmode == "A" and not is_2b:
            return None
        if hmode == "B" and not is_pull:
            return None
    return pl


def params_for(base, votes, min_rr, target_ext, max_waves, extra=None, hunter_waves=None):
    p = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    p["composite"]["votes_min"] = votes
    for key in PKEY.values():
        if isinstance(p.get(key), dict):
            if "min_rr" in p[key] and min_rr:
                p[key]["min_rr"] = min_rr
            if target_ext:
                p[key]["target_ext"] = target_ext
    if max_waves:
        p["momentum"]["max_waves"] = max_waves
    if hunter_waves:
        p["hunter"]["max_waves"] = hunter_waves
    if extra:
        for k, v in extra.items():
            p[k].update(v)
    return p


def simulate(daily, m30, m5, hmode, votes=2, min_rr=2.0, target_ext=2.5, max_waves=2,
             window=0, look5=8, look30=4, floor_atr30=0.6, hunter_waves=None, flip="none"):
    """window>0 → 每日只准見到最近 window 個交易日嘅分鐘線（模擬 Yahoo 60d 上限）；0 = 全部歷史。"""
    ctxD = S.Ctx(daily, params_for(S.P, votes, None, None, None))
    p30 = params_for(ID.p30_params(), votes, min_rr, target_ext, max_waves, hunter_waves=hunter_waves)
    p5 = params_for(ID.p30_params(), votes, min_rr, target_ext, max_waves,
                    {"dual_ma": {"clock_win": 250, "ann_bars": 32472}}, hunter_waves=hunter_waves)
    p5["hunter"]["score_min"] = 0 if hmode == "A" else p5["hunter"].get("score_min", 3)
    p30["hunter"]["score_min"] = 0 if hmode == "A" else p30["hunter"].get("score_min", 3)
    s30, s5 = sessions_of(m30), sessions_of(m5)
    d_dates = [b["date"] for b in daily]
    min_live = params_for(S.P, votes, None, None, None)["min_live_bars"]
    # 快路：window=0（全歷史可見）→ 全序列只建一次指標。引擎只讀 bars[0..i]，所以逐日推進本身
    # 已經係 point-in-time，唔使每日重建（重建會變 O(n²)，738 日 × 5 萬根跑唔完）。
    full30 = full5 = None
    if not window:
        full30, full5 = S.Ctx(m30, p30), S.Ctx(m5, p5)
    trades: list[dict] = []
    openp: dict[str, dict] = {}
    filled = cancelled = rr_reject = no_level = same_day = overnight = cap_hit = warm = 0
    lvl_src = collections.Counter()
    for sd in sorted(s5):
        j = max([k for k, dd in enumerate(d_dates) if dd < sd], default=-1)
        prev30 = [d for d in s30 if d < sd]
        prev5 = [d for d in s5 if d < sd]
        if window:
            prev30, prev5 = prev30[-window:], prev5[-window:]
        if j < min_live or not prev30 or not prev5:
            warm += 1
            continue
        if window:
            b30 = [m30[i] for dd in prev30 for i in s30[dd]]
            b5 = [m5[i] for dd in prev5 for i in s5[dd]]
            if len(b5) < 200 or len(b30) < 60:
                warm += 1
                continue
            cx30, cx5 = S.Ctx(b30, p30), S.Ctx(b5, p5)
            i30, i5 = len(b30) - 1, len(b5) - 1
        else:
            cx30, cx5 = full30, full5
            i30, i5 = s30[max(prev30)][-1], s5[max(prev5)][-1]
            if i5 < 200 or i30 < 60:
                warm += 1
                continue
        dpl = {}
        for nm in S.SYSTEM_NAMES:
            q = S.safe_plan(S.ENGINE[nm], ctxD, j, None, nm)
            if q.get("side") in ("做多", "做空"):
                dpl[nm] = q
        dpl[S.COMPOSITE_NAME] = S.composite_plan({x: dpl.get(x, {}) for x in S.SYSTEM_NAMES}, j, ctxD)
        pend: dict[str, dict] = {}
        for nm in NAMES:
            if nm in openp:
                continue
            want = (dpl.get(nm) or {}).get("side")
            if want not in ("做多", "做空"):
                continue
            e5 = None
            for ii in range(i5, max(-1, i5 - look5), -1):
                q = level_plan(nm, cx5, ii, want, hmode)
                if q:
                    e5 = q
                    break
            if not e5:
                continue
            entry = e5["entry"]
            # ---- 反著做（flip）----
            # fresh  ：方向取反，入場價用同一個價位，止損/目標按新方向用同一條規則重推
            # mirror ：完全鏡像同一張單（止損↔目標對調）→ R:R 會變成 1/原 R:R
            want_ord = want
            if flip == "mirror":
                want_ord = "做空" if want == "做多" else "做多"   # 鏡像單方向必須反轉，否則止損喺錯側
                got = levels_from_30m(cx30, i30, entry, want, floor_atr30)
                if not got:
                    no_level += 1
                    continue
                stop, tgt_pivot = got[1], got[0]          # 止損↔目標對調
            elif flip == "fresh":
                want_ord = "做空" if want == "做多" else "做多"
                got = levels_from_30m(cx30, i30, entry, want_ord, floor_atr30)
                if not got:
                    no_level += 1
                    continue
                stop, tgt_pivot = got
            else:
                got = levels_from_30m(cx30, i30, entry, want, floor_atr30)
                if not got:
                    no_level += 1
                    continue
                stop, tgt_pivot = got
            if (stop >= entry) if want_ord == "做多" else (stop <= entry):
                no_level += 1
                continue
            risk = abs(entry - stop)
            if flip == "mirror":
                target = tgt_pivot            # 鏡像單唔再套用延伸規則，否則唔係「同一張單反轉」
                tsrc = "鏡像（止損↔目標對調）"
            elif abs(tgt_pivot - entry) < min_rr * risk and target_ext:
                target = entry + target_ext * risk if want_ord == "做多" else entry - target_ext * risk
                tsrc = f"{target_ext}R延伸"
            else:
                target = tgt_pivot
                tsrc = "30m結構位"
            if flip != "mirror" and not rr_ok(entry, stop, target, min_rr):
                rr_reject += 1
                continue
            lvl_src[f"5m 切入／30m 止損／目標{tsrc}"] += 1
            pend[nm] = {"sys": nm, "side": want_ord, "lvl_entry": entry, "stop": stop, "target": target,
                        "signal_date": sd, "risk": risk, "tsrc": tsrc,
                        "half": None}
        for k5 in s5[sd]:
            b = m5[k5]
            for nm in NAMES:
                tr = openp.get(nm)
                if tr is None and nm in pend:
                    if b["low"] <= pend[nm]["lvl_entry"] <= b["high"]:
                        p = pend.pop(nm)
                        filled += 1
                        up = p["side"] == "做多"
                        a30 = (cx30.atr_at(i30) or 0.0) * HL_FIX
                        fp = max(0.6 * a30, 20.0)
                        pv = cx30.pivots(i30)
                        cand = [x["price"] for x in pv if x["kind"] == ("high" if up else "low")
                                and ((x["price"] > p["lvl_entry"] + fp) if up else (x["price"] < p["lvl_entry"] - fp))]
                        cand.sort(key=lambda x: abs(x - p["lvl_entry"]))
                        openp[nm] = {**p, "stop_now": p["stop"], "halved": False, "booked": 0.0, "bars": 0,
                                     "entry_date": sd,
                                     "half": (round(cand[0], 1) if cand else round(
                                         p["lvl_entry"] + (a30 if up else -a30), 1))}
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
                                   "reason": why, "halved": tr["halved"], "tsrc": tr["tsrc"],
                                   "bars_held": tr["bars"],
                                   "scratch": bool(tr["halved"] and abs(sign * (ex - tr["lvl_entry"])) < 1e-9),
                                   "win": pts > 0})
                    del openp[nm]
        cancelled += len(pend)
    return {"trades": trades,
            "diag": {"sessions": len(s5), "warm_skipped": warm, "filled": filled, "cancelled": cancelled,
                     "rr_reject": rr_reject, "no_level": no_level, "same_day_target": same_day,
                     "overnight_target": overnight, "cap_hit": cap_hit, "still_open": len(openp),
                     "order_kinds": dict(lvl_src)}}


def stat(rows):
    n = len(rows)
    if not n:
        return {"n": 0}
    pts = [r["points"] for r in rows]
    wins = [p for p in pts if p > 0]
    losses = [p for p in pts if p <= 0]
    sc = [r for r in rows if r["scratch"]]
    real = [r for r in rows if r["win"] and not r["scratch"]]
    eq = peak = dd = 0.0
    for p in pts:
        eq += p
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    rs = [r["r_multiple"] for r in rows if r.get("r_multiple") is not None]
    return {"n": n, "wr": len(wins) / n * 100, "cum": sum(pts), "exp": sum(pts) / n,
            "aw": (sum(wins) / len(wins)) if wins else 0.0,
            "al": (sum(losses) / len(losses)) if losses else 0.0,
            "pf": (sum(wins) / abs(sum(losses))) if losses and wins else None,
            "dd": dd, "r": (sum(rs) / len(rs)) if rs else None, "sc": len(sc),
            "wr_real": (len(real) / (n - len(sc)) * 100) if n > len(sc) else None,
            "risk_med": sorted(r["risk_pts"] for r in rows)[n // 2],
            "hold_med": sorted(r["bars_held"] for r in rows)[n // 2]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=3.0)
    ap.add_argument("--window", type=int, default=0, help="每日可見分鐘線交易日數（60=模擬 Yahoo；0=全部）")
    ap.add_argument("--votes", type=int, default=2)
    ap.add_argument("--rr", type=float, default=2.0)
    ap.add_argument("--ext", type=float, default=2.5)
    ap.add_argument("--waves", type=int, default=2)
    ap.add_argument("--hmode", default="both", choices=("A", "B", "both"))
    ap.add_argument("--hwaves", type=int, default=0, help="獵人浪數上限（0=唔限）")
    ap.add_argument("--flip", default="none", choices=("none", "fresh", "mirror", "both"),
                    help="反著做：fresh=方向取反重推止損目標；mirror=同一張單鏡像")
    ap.add_argument("--vol", default="both", choices=("off", "range", "both"))
    ap.add_argument("--source", default="cfd", choices=("cfd", "spot"),
                    help="cfd=期貨 CFD（Dukascopy）；spot=Wind 現貨指數分鐘集（同口徑跨源對照）")
    a = ap.parse_args()
    if a.source == "spot":
        daily = load_spot_daily()
        print(f"Wind 現貨日線 {len(daily)} 根（{daily[0]['date']} → {daily[-1]['date']}）")
    else:
        daily = load_futures_daily()
        print(f"真實期貨日線 {len(daily)} 根（{daily[0]['date']} → {daily[-1]['date']}）")
    vols = ("off", "range") if a.vol == "both" else (a.vol,)
    for vm in vols:
        ld = load_spot_tf if a.source == "spot" else load_cfd
        m30 = ld("30", a.years, vm)
        m5 = ld("5", a.years, vm)
        if not m30 or not m5:
            print(f"（{a.source} 缺少 m30/m5 本地集 → 跳過）")
            continue
        print(f"\n############ 數據源 = {a.source}｜量能門 = {vm}"
              f"（{'唔可評分（CFD volume 不可用）' if vm == 'off' else '波動擴張代理（唔係成交量）'}）"
              f"############")
        print(f"30m {len(m30)} 根／{len(sessions_of(m30))} 日｜5m {len(m5)} 根／{len(sessions_of(m5))} 日"
              f"｜{m5[0]['date']} → {m5[-1]['date']}｜每日可見窗口 {a.window or '全部'}")
        for hm in (("A", "B") if a.hmode == "both" else (a.hmode,)):
            lab = {"A": "獵人 A＝2B 直接入", "B": "獵人 B＝2B 後回調＋共鳴≥3"}[hm]
            flips = ("none", "fresh", "mirror") if a.flip == "both" else (a.flip,)
            for fl in flips:
                res = simulate(daily, m30, m5, hm, a.votes, a.rr, a.ext, a.waves, a.window,
                               hunter_waves=(a.hwaves or None), flip=fl)
                d = res["diag"]
                tag = {"none": "", "fresh": "｜反著做（方向取反、重推止損目標）",
                       "mirror": "｜反著做（同一張單鏡像）"}[fl]
                print(f"\n===== {lab}{tag} =====")
                print(f"成交 {d['filled']}｜當日未觸發取消 {d['cancelled']}｜R:R 唔夠被拒 {d['rr_reject']}｜"
                      f"30m 無可用結構位 {d['no_level']}｜當日達標 {d['same_day_target']}｜"
                      f"跨日後達標 {d['overnight_target']}｜硬上限 {d['cap_hit']}｜預熱不足跳過 {d['warm_skipped']}")
                print(f"掛單種類：{d['order_kinds']}")
                print(f"{'系統':10s} {'筆':>4s} {'勝率':>6s} {'累積點':>9s} {'期望/筆':>8s} {'平均贏':>7s} "
                  f"{'平均輸':>7s} {'PF':>5s} {'平均R':>6s} {'回撤':>9s} {'保本出':>7s} {'剔保本勝率':>10s} "
                  f"{'止損中位':>8s} {'持有中位':>8s}")
                for nm in NAMES:
                    st = stat([t for t in res["trades"] if t["sys"] == nm])
                    if not st["n"]:
                        print(f"{nm:10s} {0:>4d}  ← 無成交")
                        continue
                    print(f"{nm:10s} {st['n']:>4d} {st['wr']:>5.1f}% {st['cum']:>9,.0f} {st['exp']:>+8,.0f} "
                          f"{st['aw']:>7,.0f} {st['al']:>7,.0f} {(st['pf'] or 0):>5.2f} "
                          f"{(st['r'] if st['r'] is not None else 0):>6.2f} {st['dd']:>9,.0f} "
                          f"{st['sc']:>4d}({st['sc']/st['n']*100:>3.0f}%) {(st['wr_real'] or 0):>9.1f}% "
                          f"{st['risk_med']:>8,.0f} {st['hold_med']:>8d}")
                (DATA / f"_fut_intraday_{vm}_{hm}_y{a.years}_w{a.window}_waves{a.waves}"
                        f"_hw{a.hwaves}_flip{fl}_rr{a.rr}.json").write_text(
                    json.dumps({"diag": d, "trades": res["trades"],
                                "cfg": {"vol": vm, "hmode": hm, "years": a.years, "window": a.window,
                                        "waves": a.waves, "hunter_waves": a.hwaves, "flip": fl,
                                        "rr": a.rr, "ext": a.ext, "votes": a.votes}},
                               ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
