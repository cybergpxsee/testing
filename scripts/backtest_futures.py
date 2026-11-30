# -*- coding: utf-8 -*-
"""恒指期貨回測（用戶 2026-11-23 規格）：用**真實期貨日線**（新浪主連，2016-11-23 → 2026-11-19，2,531 日）
   而唔係現貨指數，因為用戶早上做期貨。現貨裂口只做參考對照。

用戶規則（逐條落地）：
 U1 開單必須潛在盈虧比 ≥ 2；結構目標唔夠遠 → 改用 2.5R 延伸位（盈虧比優先於勝率）。
 U2 動量只做前兩個升浪／跌浪嘅回調，第三浪之後唔做（跌浪同理）。
 U3 獵人分兩款：A＝2B 直接入；B＝2B 後趨勢回調 ＋ 共鳴 ≥3。
 U4 夜期橫盤區作為支持/阻力參考（用 Dukascopy 30m afterhours 計算，结果用真實期貨日線衡量）。
 U5 現貨指數裂口只做參考，同期貨自身裂口對照邊個有用。

⚠️ 數據邊界（必須同結果一齊報）：
 - 分鐘級 CFD 兩源 noise/signal ≈ 0.91–0.98（30m 方向翻轉率 27–37%）→ 分鐘級信號不可信，
   所以本檔主體用**期貨日線**；夜期橫盤區只用 CFD 計「位置形狀」，盈虧用期貨日線計。
 - CFD 日內高低幅度比真實期貨細約 22%（HL ratio 0.785）→ 夜期區間寬度要 ×1.27 先對應期貨。
 - 未計手續費、滑點、按金；期貨 1 張 = 50 港元/點，小恒指 10 港元/點。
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

from briefing import systems as S  # noqa: E402

DATA = ROOT / "backtest_data"
FUT_XLSX = Path(r"D:\Trading Course\data\恒指期貨_日K線_2016-2026.xlsx")
CFD_DIR = Path(r"D:\Trading Course\data\cfd hsi future")
MULT = 50.0          # 恒指期貨每點港元
HL_FIX = 1 / 0.785   # CFD 振幅低估 22% → 還原到期貨尺度


def load_futures() -> list[dict]:
    d = pd.read_excel(FUT_XLSX, sheet_name="恒指期貨_主連日K")
    d["日期"] = pd.to_datetime(d["日期"])
    d = d.sort_values("日期")
    out = []
    for r in d.to_dict("records"):
        o, h, l, c = (float(r["開盤"]), float(r["最高"]), float(r["最低"]), float(r["收盤"]))
        vol = float(r.get("成交量(手)") or 0.0)
        out.append({"date": r["日期"].strftime("%Y-%m-%d"), "open": o, "high": h, "low": l, "close": c,
                    "volume": vol,
                    # 引擎量能門吃「億港元」口徑 → 用期貨名義額（手 × 點 × 50）換算，口徑一致先可以横比
                    "amount_yi_hkd": (vol * c * MULT / 1e8) if vol else None,
                    "oi": float(r.get("持倉量(手)") or 0.0)})
    return out


def load_spot() -> list[dict]:
    bars = json.loads((DATA / "hsi_daily_wind.json").read_text(encoding="utf-8"))["bars"]
    return bars


def night_ranges(days_back: int = 4000) -> dict[str, dict]:
    """用 Dukascopy 30m 計算每個交易日嘅「前一晚夜期區間」：17:15 → 翌日 09:00 HKT。
       橫盤判定：夜期淨位移 / 夜期高低幅 ≤ 0.35 → 視為橫盤區（用戶講嘅「夜期橫盤區」）。"""
    f = CFD_DIR / "HKGIDXHKD_dukascopy_M30.parquet"
    if not f.exists():
        return {}
    d = pd.read_parquet(f, columns=["ts_hkt", "open", "high", "low", "close", "n"])
    d["ts_hkt"] = pd.to_datetime(d["ts_hkt"])
    d = d[(d["n"] >= 25)]
    d["h"] = d["ts_hkt"].dt.hour
    d["d"] = d["ts_hkt"].dt.date
    night = d[(d["h"] >= 17) | (d["h"] < 9)]          # 17:00 之後 + 09:00 之前
    out: dict[str, dict] = {}
    for day, grp in night.groupby("d"):
        g = grp.sort_values("ts_hkt")
        if len(g) < 6:
            continue
        hi, lo = float(g["high"].max()), float(g["low"].min())
        first, last = float(g["open"].iloc[0]), float(g["close"].iloc[-1])
        rng = hi - lo
        if rng <= 0:
            continue
        out[str(day)] = {"high": hi, "low": lo, "range": rng, "range_fut": rng * HL_FIX,
                         "drift": abs(last - first), "drift_ratio": abs(last - first) / rng,
                         "bars": len(g)}
    return out


def stat(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"n": 0}
    for r in rows:                      # walk_forward 嘅逐筆無 risk_pts → 由 entry/stop 推
        if r.get("risk_pts") is None:
            r["risk_pts"] = abs(float(r["entry"]) - float(r["stop"])) if r.get("stop") is not None else 0.0
        if r.get("r_multiple") is None and r["risk_pts"]:
            r["r_multiple"] = round(r["points"] / r["risk_pts"], 2)
    pts = [r["points"] for r in rows]
    wins = [p for p in pts if p > 0]
    losses = [p for p in pts if p <= 0]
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
            "dd": dd, "r": (sum(rs) / len(rs)) if rs else None,
            "risk_med": sorted(r["risk_pts"] for r in rows)[n // 2],
            "hold_med": sorted(r["bars_held"] for r in rows)[n // 2]}


def hunter_mode_ok(tr: dict, mode: str) -> bool:
    """A＝2B 直接入（引擎共鳴門檻設 0，只留 2B 類 setup）；
       B＝2B 之後嘅趨勢回調（突破回測／61.8）＋共鳴 ≥3（引擎 score_min=3）。
       共鳴分喺引擎內已把關，逐筆記錄無 score 欄 → 用 setup 類型 + score_min 開關實現。"""
    st = tr.get("setup") or ""
    if mode == "A":
        return ("2B" in st) or ("假跌破" in st)
    if mode == "B":
        return ("突破回測" in st) or ("61.8" in st)
    return True


def run_config(bars: list[dict], cfg: dict, start: int, hmode: str) -> dict:
    p = copy.deepcopy(S.P)
    p["composite"]["votes_min"] = cfg.get("votes", 2)
    # A 款（2B 直接入）唔要求共鳴 → score_min=0；B 款要共鳴 ≥3
    p["hunter"]["score_min"] = 0 if hmode == "A" else cfg.get("score_min", 3)
    for key in ("hunter", "momentum", "chan", "composite"):
        if not isinstance(p.get(key), dict):
            continue
        if "min_rr" in p[key]:
            p[key]["min_rr"] = cfg.get("min_rr", p[key]["min_rr"])
        if cfg.get("target_ext"):
            p[key]["target_ext"] = cfg["target_ext"]
    if cfg.get("max_waves"):
        p["momentum"]["max_waves"] = cfg["max_waves"]
    if cfg.get("hunter_waves"):
        p["hunter"]["max_waves"] = cfg["hunter_waves"]
    cx = S.Ctx(bars, p)
    res = S.walk_forward(cx, start)
    out = {}
    for nm, lst in (res.get("trades") or {}).items():
        rows = [t for t in lst if (nm != "量價系統" or hunter_mode_ok(t, hmode))]
        out[nm] = {"stats": stat(rows), "rows": rows}
    return {"per": out, "sample": {"start": res.get("sample_start"), "end": res.get("sample_end"),
                                   "n_days": res.get("n_days")}}


def show(tag: str, r: dict, names: list[str]) -> None:
    print(f"\n----- {tag}｜樣本 {r['sample']['start']} → {r['sample']['end']}"
          f"（{r['sample']['n_days']} 個交易日）-----")
    print(f"{'系統':10s} {'筆':>5s} {'勝率':>6s} {'累積點':>10s} {'期望/筆':>8s} {'平均贏':>7s} {'平均輸':>7s} "
          f"{'PF':>5s} {'平均R':>6s} {'最大回撤':>10s} {'止損中位':>8s} {'持有中位':>8s}")
    for nm in names:
        st = r["per"].get(nm, {}).get("stats") or {"n": 0}
        if not st["n"]:
            print(f"{nm:10s} {0:>5d}  ← 無成交")
            continue
        print(f"{nm:10s} {st['n']:>5d} {st['wr']:>5.1f}% {st['cum']:>10,.0f} {st['exp']:>+8,.0f} "
              f"{st['aw']:>7,.0f} {st['al']:>7,.0f} {(st['pf'] or 0):>5.2f} "
              f"{(st['r'] if st['r'] is not None else 0):>6.2f} {st['dd']:>10,.0f} "
              f"{st['risk_med']:>8,.0f} {st['hold_med']:>8d}")


def night_range_test(fut: list[dict], nr: dict[str, dict]) -> None:
    """U4：夜期橫盤區作為支持/阻力。兩個非循環測試（盈虧一律用真實期貨）。"""
    fmap = {b["date"]: b for b in fut}
    dates = sorted(fmap)
    nxt = {dates[k]: dates[k + 1] for k in range(len(dates) - 1)}

    # (a) 今日期貨觸及夜期高位/低位 → 被拒定被突破 → 聽日開→收
    rows = collections.defaultdict(list)
    for k, d in enumerate(dates):
        prev = dates[k - 1] if k else None
        if prev is None or prev not in nr or d not in nxt:
            continue
        n, b = nr[prev], fmap[d]
        if n["drift_ratio"] > 0.35:
            continue
        nh, nl = n["high"], n["low"]
        nd = nxt[d]
        if nd not in fmap:
            continue
        ret = fmap[nd]["close"] - fmap[nd]["open"]
        if b["high"] >= nh:
            rows["夜期高位：收喺其下（被拒）" if b["close"] <= nh else "夜期高位：收喺其上（突破）"].append(ret)
        if b["low"] <= nl:
            rows["夜期低位：收喺其上（被拒）" if b["close"] >= nl else "夜期低位：收喺其下（跌破）"].append(-ret)
    print("\n===== U4(a)｜今日觸及夜期橫盤區邊界 → 聽日期貨開→收（非循環）=====")
    print(f"    橫盤夜期樣本日數：{sum(len(v) for v in rows.values())}（判定：夜期淨位移/高低幅 ≤0.35）")
    for k, v in sorted(rows.items()):
        if not v:
            continue
        win = sum(1 for x in v if x > 0) / len(v) * 100
        print(f"  {k:26s} n={len(v):>4d}  聽日順住個方向 {win:>5.1f}%  平均 {sum(v)/len(v):>+8,.1f} 點")

    # (b) 喺夜期邊界掛限價單：支持做多／阻力做空；止損區間外 0.5×寬度；目標對側或 2.5R
    tr = []
    for k, d in enumerate(dates):
        prev = dates[k - 1] if k else None
        if prev is None or prev not in nr:
            continue
        n, b = nr[prev], fmap[d]
        if n["drift_ratio"] > 0.35:
            continue
        nh, nl, w = n["high"], n["low"], n["range_fut"]
        for side, entry, stop in (("做多", nl, nl - 0.5 * w), ("做空", nh, nh + 0.5 * w)):
            up = side == "做多"
            filled = (b["low"] <= entry) if up else (b["high"] >= entry)
            if not filled:
                continue
            risk = abs(entry - stop)
            tgt_struct = nh if up else nl
            tgt = tgt_struct if abs(tgt_struct - entry) >= 2 * risk else entry + (2.5 * risk if up else -2.5 * risk)
            if abs(tgt - entry) < 2 * risk:
                continue
            # 同 bar 保守：入場嗰根先計止損
            base = {"side": side, "date": d, "entry": entry, "stop": stop,
                    "risk_pts": round(risk, 1), "bars_held": 1,
                    "r_multiple": None}
            if (b["low"] <= stop) if up else (b["high"] >= stop):
                tr.append({**base, "points": -risk, "why": "入場當日即止損"})
            elif (b["high"] >= tgt) if up else (b["low"] <= tgt):
                tr.append({**base, "points": tgt - entry, "why": "當日達目標"})
            else:
                px = b["close"]
                tr.append({**base, "points": (px - entry) if up else (entry - px),
                           "why": "收市了結"})
    print("\n===== U4(b)｜喺夜期橫盤區邊界掛限價單（止損區間外 0.5×寬度、目標對側或 2.5R、R:R≥2）=====")
    st = stat(tr)
    if st["n"]:
        print(f"  全部      n={st['n']:>4d} 勝率 {st['wr']:>5.1f}% 累積 {st['cum']:>+9,.0f} 點 "
              f"期望 {st['exp']:>+7,.0f} PF {(st['pf'] or 0):.2f} 止損中位 {st['risk_med']:,.0f} 點")
        for side in ("做多", "做空"):
            s2 = stat([x for x in tr if x["side"] == side])
            if s2["n"]:
                print(f"  {side}      n={s2['n']:>4d} 勝率 {s2['wr']:>5.1f}% 累積 {s2['cum']:>+9,.0f} 點 "
                      f"期望 {s2['exp']:>+7,.0f} PF {(s2['pf'] or 0):.2f}")
        print(f"  出场分佈：{dict(collections.Counter(x['why'] for x in tr))}")
    print("\n  夜期區間寬度（CFD 原值 → 校正到期貨尺度 ×1.27）："
          f"中位 {sorted(v['range'] for v in nr.values())[len(nr)//2]:,.0f} → "
          f"{sorted(v['range_fut'] for v in nr.values())[len(nr)//2]:,.0f} 點")


def gap_test(fut: list[dict], spot: list[dict]) -> None:
    """U5：現貨指數裂口 vs 期貨自身裂口，邊個對當日方向有用（都係用期貨計盈虧）。"""
    fmap = {b["date"]: b for b in fut}
    smap = {b["date"]: b for b in spot}
    rows = collections.defaultdict(list)
    dates = sorted(set(fmap) & set(smap))
    for i in range(1, len(dates)):
        d, p = dates[i], dates[i - 1]
        f, s = fmap[d], smap[p]
        f_gap = fmap[d]["open"] - f["close"] if d in fmap else None
        s_gap = s["close"] - smap[dates[i - 1]]["close"] if dates[i - 1] in smap else None
        # 現貨裂口 = 今收 vs 昨收（現貨無夜盤，呢個就係用戶講嘅「恆指指數裂口」參考）
        sg = s["open"] - smap[dates[i - 1]]["close"]
        fg = f["open"] - fmap[dates[i - 1]]["close"]
        day_move = f["close"] - f["open"]
        for tag, g in (("現貨裂口", sg), ("期貨裂口", fg)):
            if abs(g) < 30:
                rows[tag + " 細（<30 點）"].append(day_move)
                continue
            same = (g > 0) == (day_move > 0)
            rows[tag + " 跟住做"].append(day_move if same else -day_move)
            rows[tag + " 反向做"].append(-day_move if same else day_move)
    print("\n===== U5｜現貨指數裂口 vs 期貨裂口（盈虧一律用期貨當日開→收計）=====")
    for k, v in sorted(rows.items()):
        if not v:
            continue
        win = sum(1 for x in v if x > 0) / len(v) * 100
        print(f"  {k:22s} n={len(v):>4d}  命中 {win:>5.1f}%  平均 {sum(v)/len(v):>+8,.1f} 點")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=260, help="走前式起點根數（預熱）")
    ap.add_argument("--hmode", default="both", choices=("A", "B", "both"))
    ap.add_argument("--skip-night", action="store_true")
    a = ap.parse_args()
    fut = load_futures()
    spot = load_spot()
    print(f"期貨日線 {len(fut)} 根（{fut[0]['date']} → {fut[-1]['date']}）｜"
          f"現貨日線 {len(spot)} 根（{spot[0]['date']} → {spot[-1]['date']}）")
    names = list(S.SYSTEM_NAMES) + [S.COMPOSITE_NAME]
    configs = [
        ("基準（現有規則：min_rr 各系統原值、唔限浪數、無延伸目標）", {}),
        ("用戶規則 U1+U2（min_rr=2、結構位唔夠用 2.5R、動量只做前 2 浪）",
         {"min_rr": 2.0, "target_ext": 2.5, "max_waves": 2}),
        ("只加 U1（min_rr=2 + 2.5R 延伸，唔限浪數）", {"min_rr": 2.0, "target_ext": 2.5}),
        ("只加 U2（動量限前 2 浪，其餘照舊）", {"max_waves": 2}),
    ]
    for hm in (("A", "B") if a.hmode == "both" else (a.hmode,)):
        lab = {"A": "獵人 A＝2B 直接入", "B": "獵人 B＝2B 後回調＋共鳴≥3"}[hm]
        print(f"\n############ {lab} ############")
        for tag, cfg in configs:
            show(tag, run_config(fut, cfg, a.start, hm), names)
    if not a.skip_night:
        nr = night_ranges()
        if nr:
            night_range_test(fut, nr)
        else:
            print("\n（夜期數據檔唔在 → 跳過 U4）")
        gap_test(fut, spot)
    return 0


if __name__ == "__main__":
    sys.exit(main())
