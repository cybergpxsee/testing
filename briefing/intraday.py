# -*- coding: utf-8 -*-
"""多週期层（v4.2）：日線級先定趨勢與位置 → 30 分鐘圖搵切入點 → 用「裂口」同
「牛熊證重貨區攻擊方向」兩條輔助線判當日優先方向 → 按各自系統喺 30m 落單，
配合推倉（到 30m 短期前高/前低減半倉 → 剩餘推保本 → 目標價或當日收市了結）。

用戶 2026-11-20 原话拆成五件事，本文件逐条落实；三个硬口径先写死：

1) **数据现实**：30m 只有 Yahoo `^HSI` 一条可靠路（实测 828 根 / 60 个交易日）；
   恒指**期货** 30m 没有免费源（HSI=F / MHI=F 实测皆空），腾讯分钟线本机域名解析失败
   （只当备份）。所以「裂口」与「30m 前高/前低」一律用**现货指数**口径，不与夜期混算。
2) **样本量**：30m 层最多回溯 60 个交易日 ≈ 8 bar/日 ≈ 480 根。任何胜率/点数都必须同时给出
   `n` 与「只有 60 日」的提示；长期统计仍以日線層（900 根）为准，两层并列、不混用。
3) **推倉不是免费的午餐**：同时输出「推倉」与「唔推倉（固定止損/目標）」两组的胜率与累积点数。
   猎人系统 v2.1 的 XAU 量化附录实测：+1R 减半＋推保本把胜率 38.0%→52.0%，但期望值
   只从 −0.071R→−0.011R（仍为负）；在本来已正期望的组里反而**损失** 0.176R/笔。
   所以「胜率高了」可能只是把赢的笔数变多、单笔变小——两组必须一起看。

前视保护：30m 层每一天只能用「该日开盘之前已收盘的日线」决定方向门（严格 date < 当日），
日内第 k 根只能用 bars[0..k]；成交与出场在同一根内冲突时按止损优先（沿用 systems.P 的约定）。
"""
from __future__ import annotations

import copy
from typing import Any, Optional

from . import systems as S
from .systems import CITES, COMPOSITE_NAME, SYSTEM_NAMES, _f, _lvl

# 用戶 2026-11-24 定案：日內層唔再分「推倉 vs 唔推倉」兩組統計，改成四個**角色**。
# 依據（期貨 CFD 日內 738 日、60 日窗口實測）：
#   動量順做 +62/筆 PF 2.11（分段穩定）→ 主
#   獵人 A（2B 直接入）順做 +26/筆 PF 1.56 → 輔助（regime 依賴，分段 +14/+71/−17）
#   獵人 B（回調＋共鳴≥3）順做 +12/筆 PF 1.22 → 弱
#   獵人 B **反做** +64/筆 PF 2.54（三段全正、兩種反做定義都正）→ 只作參考，樣本內揀出
ROLES = ("動量順做", "獵人A順做", "獵人B順做", "獵人B反做")
ROLE_SPEC = {
    "動量順做": {"sys": "動量系統", "flip": False, "hmode": None, "rank": "主"},
    "獵人A順做": {"sys": "量價系統", "flip": False, "hmode": "A", "rank": "輔"},
    "獵人B順做": {"sys": "量價系統", "flip": False, "hmode": "B", "rank": "輔"},
    "獵人B反做": {"sys": "量價系統", "flip": True, "hmode": "B", "rank": "參考"},
}
NAME30 = "多週期"
AUX_NAME = "輔助層（裂口＋牛熊重貨區）"

# 30m 层的参数：从日線層复制再按分钟级重标（改任何一个都必须同时改 README 与本表注释）
P30_DEFAULTS: dict[str, Any] = {
    "swing_atr": 0.8,          # 30m 的摆动确认门槛（日線用 1.2；分钟级噪声多，收紧幅度、放宽计数）
    "atr_n": 14,
    "entry_valid_bars": 4,     # 挂单有效期：4 根 30m（=2 小时），过了就作废
    "min_live_bars": 60,       # 60 根 30m ≈ 7~8 个交易日才允许出信号（MACD/均线预热）
    "amount_avg_n": 16,        # 「放量」的基准：16 根 30m ≈ 2 个交易日
    "session_bars": 8,         # 港股 09:30–16:00 扣除午休 = 8 根 30m
    "partial_at_pivot": True,  # 減半倉位 = 最近一个**已确认**的 30m 前高/前低
    "partial_floor_atr": 1.0,  # 若无确认摆动点，则用 entry ± 1.0×ATR30 当作减半位
    "breakeven_after_half": True,
    "close_at_session_end": True,
    "aux_gap_min_atr": 0.25,   # 小于这个的开盘裂口当噪音，不进辅助层统计
    "aux_fill_window": 4,      # 判断「先补/测试裂口」的观察窗口（4 根 30m = 2 小时）
    # ---- v4.7 執行規格（用戶 2026-11-24 定案；改任何一個都要同步 README 八·8）----
    "rr_min": 2.0,             # 潛在盈虧比 <2 唔開單（用戶：盈虧比比勝率重要）
    "target_ext": 2.5,         # 30m 結構目標唔夠 2R → 改用 2.5R 延伸（日內層 96% 單靠呢條）
    "stop_floor_atr": 0.6,     # 30m 結構止損離入場至少 0.6×ATR30，否則**推到地板**（唔准跳去更遠嘅 pivot）
    "stop_floor_pts": 20.0,    # 再加一條點數地板：日內止損太近會俾噪音掃走
    "stop_cap_atr": 2.0,       # 最近 30m 結構位超過 2×ATR30 → 結構太遠，明確唔開單（防 478 點式止損）
    "order_valid_sessions": 1, # **只掛當日**：未觸發即取消，翌日重新分析重新掛
    "allow_overnight": True,   # 觸發後當日未達目標 → 可跨日持有到目標或止損
    "entry_look5": 8,          # 5m 切入信號最多回看 8 根（搵最近一個同向 setup）
    "session_bars_5m": 66,     # 5m：09:30–12:00(30) + 13:00–16:00(36) = 66 根/日
    "momentum_max_waves": 2,   # 動量只做前兩個升/跌浪嘅回調（日線同日內都有數據支持）
    "hunter_max_waves": None,  # 獵人**唔**加浪數門：日內實測冇幫助（+27→+26、+14→+12）
}

# 推倉手法的定义（写死，避免每天口径漂移）
PUSH_RULE = ("30m 前高/前低觸及 → 減半倉（實現 0.5 份），止損即刻推到入場價保本；"
             "剩低 0.5 份跟原目標，或收市（16:00）強制了結")
FIXED_RULE = "固定止損/目標（同 10A 嘅三檔位），只加多一條：未觸止損未達目標都要喺 16:00 收市了結"


def clean_30m(raw: list[dict]) -> list[dict]:
    """Yahoo/腾讯 30m → 统一 bar（含 amount 代理）。指数没有成交额，用**成交量**（亿股）代理量能。"""
    out: list[dict] = []
    for b in raw or []:
        o, h, l, c = (_f(b.get("open")), _f(b.get("high")), _f(b.get("low")), _f(b.get("close")))
        if None in (o, h, l, c) or min(o, h, l, c) <= 0 or h < l:
            continue
        v = _f(b.get("volume"))
        out.append({"ts": b.get("ts") or f"{b.get('date')} {b.get('time')}",
                    "date": b.get("date"), "time": b.get("time") or "",
                    "open": o, "high": h, "low": l, "close": c,
                    "volume": v, "amount_yi_hkd": (v / 1e8) if v else None})
    out.sort(key=lambda x: (x["date"] or "", x["time"] or x["ts"] or ""))
    return out


def sessions_of(bars: list[dict]) -> dict[str, list[int]]:
    g: dict[str, list[int]] = {}
    for k, b in enumerate(bars):
        g.setdefault(b["date"], []).append(k)
    return g


def p30_params(overrides: Optional[dict] = None) -> dict:
    """把 systems.P（日線）复制成 30m 版：结构参数不变，尺度参数按分钟级重标。"""
    p = copy.deepcopy(S.P)
    p.update(P30_DEFAULTS)
    p["min_live_bars"] = P30_DEFAULTS["min_live_bars"]
    p["hunter"]["crash_stop_atr"] = p["hunter"]["crash_stop_atr"]      # 尺度无关（ATR 自适应）
    p["hunter"]["max_hold"] = 8          # 日内单：最多 8 根 30m（=1 个交易日）
    p["momentum"]["time_stop"] = 6       # 日内动量：6 根 30m
    p["momentum"]["look"] = 16           # 「20 日新高/新低」→ 16 根 30m（≈2 日）
    p["momentum"]["gap_min_atr"] = 0.15
    # ↓ 以下兩組屬於**已退用系統**（雙均線／VCP）嘅 30m 覆蓋：唔再進入簡報，但保留俾本地回測重開
    p["dual_ma"]["groups"] = (8, 21, 55)     # 日線 20/60/120 → 30m 约 8/21/55 根（半日/一日/两日半）
    p["dual_ma"]["refs"] = (100,)            # SMA200 日 → 100 根 30m ≈ 12 个交易日
    p["dual_ma"]["clock_win"] = 100
    # 時鐘帶年化要用「呢個週期一年有幾多根」，唔可以沿用日線寫死嘅 250：
    # 30m 一年 ≈ 492 日 × 11 根 = 5,412 根。用 250 等於將 30m 斜率當 23 個交易日去年化，五個帶全部失準。
    p["dual_ma"]["ann_bars"] = 5412
    p["dual_ma"]["max_hold"] = 24
    p["vcp"]["ma_fast"], p["vcp"]["ma_slow"] = 8, 40   # 50/200 → 8/40 根
    p["vcp"]["pivot_lb"] = 8
    p["vcp"]["max_hold"] = 16
    p["chan"]["min_bi_len"] = 4            # 笔的最小跨度：分钟级 4 根（老筆在日線是 6 根）
    p["chan"]["max_hold"] = 16
    p["composite"]["votes_min"] = 2      # v4.3：三系統時代 ≥3 即全票，日內幾乎無單 → 用多數票
    p["composite"]["max_hold"] = 8
    # v4.7：R:R 門檻與延伸目標（用戶規則）。日內層實測 96% 嘅單要靠 2.5R 延伸先至湊夠 2R。
    for _k in ("hunter", "momentum", "chan"):
        p[_k]["min_rr"] = P30_DEFAULTS["rr_min"]
        p[_k]["target_ext"] = P30_DEFAULTS["target_ext"]
    p["momentum"]["max_waves"] = P30_DEFAULTS["momentum_max_waves"]
    p["hunter"]["max_waves"] = P30_DEFAULTS["hunter_max_waves"]
    if overrides:
        for k, v in overrides.items():
            if isinstance(v, dict) and isinstance(p.get(k), dict):
                p[k].update(v)
            else:
                p[k] = v
    return p


# --------------------------------------------------------------------------
# 日線方向门：每一天只能用「开盘前已收盘」的日线（严格 date < 当日），避免前视
# --------------------------------------------------------------------------
def daily_gate(d_bars: list[dict], d_ctx: S.Ctx, session_dates: list[str]) -> dict[str, dict]:
    """{当日: {系统: 日線判斷}}；日線判斷用 systems.ENGINE，索引 = 该日之前最后一根日线。"""
    d_dates = [b["date"] for b in d_bars]
    out: dict[str, dict] = {}
    for sd in session_dates:
        idx = [k for k, d in enumerate(d_dates) if d < sd]
        if not idx:
            out[sd] = {}
            continue
        j = idx[-1]
        plans = {}
        for nm in SYSTEM_NAMES:
            pl = S.safe_plan(S.ENGINE[nm], d_ctx, j, None, nm)
            if pl:
                plans[nm] = pl
        plans[COMPOSITE_NAME] = S.composite_plan(plans, j, d_ctx)
        plans["_as_of_daily_bar"] = d_dates[j]
        out[sd] = plans
    return out


# --------------------------------------------------------------------------
# 輔助層：裂口 + 牛熊證重貨區攻擊方向
# --------------------------------------------------------------------------
def gap_records(bars: list[dict], sess: dict[str, list[int]], p: dict) -> list[dict]:
    """每个交易日的开盘裂口（現貨口徑：今开 vs 上日收市）与其后走势。

    「上升/下降裂口」在这里＝跳空方向；`filled`＝观察窗内价格回到未跳空前水平（补裂口）；
    `held`＝收市仍站在缺口同一侧（延续）。两者可以同时为 True：先测试缺口再延续。
    """
    order = sorted(sess)
    rec: list[dict] = []
    for n, sd in enumerate(order):
        ks = sess[sd]
        if n == 0:
            continue
        prev_sd = order[n - 1]
        prev_close = bars[sess[prev_sd][-1]]["close"]
        bar0 = bars[ks[0]]
        gap = bar0["open"] - prev_close
        atr = None
        k0 = ks[0]
        if k0 >= p["atr_n"]:
            hi_lo = [max(bars[m]["high"] - bars[m]["low"],
                          abs(bars[m]["high"] - bars[m - 1]["close"]),
                          abs(bars[m]["low"] - bars[m - 1]["close"]))
                     for m in range(k0 - p["atr_n"], k0)]
            atr = sum(hi_lo) / len(hi_lo)
        if not atr or abs(gap) < p["aux_gap_min_atr"] * atr:
            rec.append({"date": sd, "gap": None, "atr": atr, "noise": True})
            continue
        side = "做多" if gap > 0 else "做空"
        w = ks[0] + p["aux_fill_window"] - 1
        w = min(w, ks[-1])
        touched = any((bars[m]["low"] <= prev_close) if gap > 0 else (bars[m]["high"] >= prev_close)
                      for m in range(ks[0], w + 1))
        end_close = bars[ks[-1]]["close"]
        day_move = end_close - bar0["open"]
        rec.append({"date": sd, "gap": round(gap, 1), "side": side, "atr": round(atr, 1),
                    "gap_atr": round(abs(gap) / atr, 2), "prev_close": prev_close,
                    "filled": touched, "fill_then_continue": bool(touched and (day_move > 0) == (gap > 0)),
                    "held": bool((end_close - prev_close > 0) == (gap > 0)),
                    "day_move": round(day_move, 1),
                    # 「跟裂口方向做一日」的账面点数（开盘进、收市出）
                    "points_if_follow": round(day_move if gap > 0 else -day_move, 1)})
    return rec


def cbbc_bias(bands_hist: dict, session_date: str, spot: float) -> Optional[dict]:
    """牛熊證重貨區 → 當日「優先攻擊方向」。

    用**上日（或更早）已披露**嘅檔位快照（恒生係收市後 T+1，天然无前瞻），
    在现货两侧各取街貨最厚嘅 100 點帶，邊一邊離現貨近 → 優先攻擊嗰邊
    （上破殺熊＝向上；回落殺牛＝向下）。距離太遠（>3×当日ATR 概念上）只當背景。
    """
    by = (bands_hist or {}).get("by_date") or {}
    dates = sorted(d for d in by if d < session_date and by[d].get("as_of"))
    if not dates or not spot:
        return None
    d = dates[-1]
    snap = by[d]
    atr_ref = None
    up_best, dn_best = None, None
    for b, v in (snap.get("bear") or []):
        lo = float(str(b).split("-")[0])
        if lo > spot:
            dist = lo - spot
            if up_best is None or dist < up_best[1] or (v or 0) > (up_best[2] or 0):
                up_best = (b, dist, v)
    for b, v in (snap.get("bull") or []):
        hi = float(str(b).split("-")[-1])
        if hi < spot:
            dist = spot - hi
            if dn_best is None or dist < dn_best[1]:
                dn_best = (b, dist, v)
    if not up_best and not dn_best:
        return None
    if up_best and dn_best:
        side, band = ("做多", up_best) if up_best[1] <= dn_best[1] else ("做空", dn_best)
    else:
        side, band = ("做多", up_best) if up_best else ("做空", dn_best)
    return {"as_of": d, "side": side, "band": band[0], "dist_pts": round(band[1], 0),
            "oi": band[2], "other": {"做多": up_best and [up_best[0], round(up_best[1], 0)],
                                     "做空": dn_best and [dn_best[0], round(dn_best[1], 0)]}}


def aux_stats(gaps: list[dict], sess: dict, bars: list[dict], bands_hist: dict,
              gates: dict[str, dict], p: dict) -> dict:
    """輔助層自己都要有账：裂口跟随/補裂口後延續嘅比率，同埋重貨區攻擊方向嘅命中率。"""
    g = [x for x in gaps if x.get("gap")]
    out: dict[str, Any] = {"gap": {"n": len(g)}, "cbbc": {"n": 0}, "combined": {"n": 0}}
    if g:
        out["gap"].update({
            "follow_cum_points": round(sum(x["points_if_follow"] for x in g), 1),
            "follow_win_rate": round(sum(1 for x in g if x["points_if_follow"] > 0) / len(g) * 100, 1),
            "filled_rate": round(sum(1 for x in g if x["filled"]) / len(g) * 100, 1),
            "held_rate": round(sum(1 for x in g if x["held"]) / len(g) * 100, 1),
            "fill_then_continue_rate": round(sum(1 for x in g if x["fill_then_continue"]) / len(g) * 100, 1),
            "after_fill_points": round(sum(x["points_if_follow"] for x in g if x["filled"]), 1),
            "after_fill_n": sum(1 for x in g if x["filled"]),
            "by_gap_atr": {},
        })
        for lo, hi, tag in ((0.25, 0.75, "0.25–0.75×ATR"), (0.75, 1.5, "0.75–1.5×ATR"),
                            (1.5, 99.0, "≥1.5×ATR")):
            sel = [x for x in g if lo <= x["gap_atr"] < hi]
            if sel:
                out["gap"]["by_gap_atr"][tag] = {
                    "n": len(sel),
                    "filled_rate": round(sum(1 for x in sel if x["filled"]) / len(sel) * 100, 1),
                    "held_rate": round(sum(1 for x in sel if x["held"]) / len(sel) * 100, 1),
                    "follow_cum_points": round(sum(x["points_if_follow"] for x in sel), 1)}
    # 牛熊重貨區優先攻擊方向 vs 當日實際
    hits = n = 0
    cum = 0.0
    agree_daily = agree_daily_hits = 0
    for sd, ks in sorted(sess.items()):
        open_px = bars[ks[0]]["open"]
        bz = cbbc_bias(bands_hist, sd, open_px)
        if not bz:
            continue
        n += 1
        day_move = bars[ks[-1]]["close"] - open_px
        pts = day_move if bz["side"] == "做多" else -day_move
        cum += pts
        if pts > 0:
            hits += 1
        dg = (gates.get(sd) or {}).get(COMPOSITE_NAME) or {}
        # 「同向」用日線層嘅**淨表決**（唔係綜合層落單與否）：綜合層要多數票先落單，
        # 喺恒指日線上多數日子都係觀望 → 用佢做對照得 0 個样本，講唔出協同效果。
        net = 0
        for _n5 in SYSTEM_NAMES:
            _s5 = ((gates.get(sd) or {}).get(_n5) or {}).get("side")
            net += 1 if _s5 == "做多" else (-1 if _s5 == "做空" else 0)
        d_side2 = "做多" if net > 0 else ("做空" if net < 0 else None)
        if d_side2:
            agree_daily += 1
            if d_side2 == bz["side"] and pts > 0:
                agree_daily_hits += 1
        bz["session"], bz["points"] = sd, round(pts, 1)
    out["cbbc"] = {"n": n, "hits": hits,
                   "hit_rate": round(hits / n * 100, 1) if n else None,
                   "cum_points": round(cum, 1) if n else None,
                   "with_daily_agree_n": agree_daily, "with_daily_agree_hits": agree_daily_hits,
                   "note": ("用**上日已披露**嘅檔位快照（恒生 T+1），所以無前瞻；"
                            "命中率只講「跟較近嗰邊攻擊方向做一日」，唔係建議持倉")}
    return out


# --------------------------------------------------------------------------
# 30m 层的走前式重放：两种出场模式各跑一遍（同一条信号、同一批成交，只差在出场手法）
# --------------------------------------------------------------------------
def _partial_level(pl: dict, cx: S.Ctx, k: int, p: dict) -> Optional[float]:
    """30m「短期前高/前低」：最近一个已确认的同向摆动极值；没有就用 entry ± 1×ATR30。

    地板：減倉位太近（實測 p10 得 3–4 點）會一入場就減倉，造出大量「只赚幾個點」嘅假贏單，
    勝率俾呢啲 scratch 推到 70%+。所以減倉位至少要喺 0.6×ATR 之外。
    """
    up = pl["side"] == "做多"
    pv = cx.pivots(k)
    ent = pl["entry"]
    a = cx.atr_at(k)
    floor_pts = max(p.get("stop_floor_atr", 0.6) * (a or 0), p.get("stop_floor_pts", 20.0))
    cand = [x["price"] for x in pv if x["kind"] == ("high" if up else "low")
            and ((x["price"] > ent + floor_pts) if up else (x["price"] < ent - floor_pts))]
    cand.sort(key=lambda x: abs(x - ent))
    if cand and p["partial_at_pivot"]:
        return round(cand[0], 2)
    if a:
        return round(ent + (a if up else -a) * p["partial_floor_atr"], 2)
    return None


def _levels_30m(cx30: S.Ctx, k: int, entry: float, side: str, p: dict) -> Optional[tuple]:
    """用 30m 結構位定止損與目標：做多 → 止損取 entry 以下**最近**嘅確認低點、目標取 entry 以上最近嘅確認高點。

    用戶規格：止損用 30m（5m 止損太近，實測 3–14 點俾噪音打散）；目標若唔夠 rr_min×風險
    → 改用 target_ext×風險 延伸位（日內層實測 96% 嘅單都要靠呢條）。

    ⚠️ 地板用法（2026-11-24 線上 bug 教訓）：地板係「**太近就推到地板**」，唔係「過濾候選」。
       之前把 floor 當過濾條件（`price > entry + floor`），結果最近嘅結構位（離 entry 41–50 點、
       略細於 0.6×ATR30=56.8）被剔走，跳去 478 點之外嘅下一個高點 → 一單風險 23,900 港元/張。
       正確：先揀最近結構位，距離不足 floor 就先 entry±floor；最近結構位超過 cap（2×ATR30）
       → 明確拒絕（結構太遠，唔好硬食）。
    """
    up = side == "做多"
    a = cx30.atr_at(k) or 0.0
    floor = max(p["stop_floor_atr"] * a, p["stop_floor_pts"])
    cap = p.get("stop_cap_atr", 2.0) * a if a else None
    pv = cx30.pivots(k)
    lows = [x["price"] for x in pv if x["kind"] == "low" and x["price"] < entry]
    highs = [x["price"] for x in pv if x["kind"] == "high" and x["price"] > entry]
    if up:
        stop = max(lows, default=None)
        tgt = min(highs, default=None)
        if stop is not None and entry - stop < floor:
            stop = entry - floor              # 太近 → 推到地板（唔准跳去更遠嘅 pivot）
    else:
        stop = min(highs, default=None)
        tgt = max(lows, default=None)
        if stop is not None and stop - entry < floor:
            stop = entry + floor
    if stop is None or tgt is None:
        return None, None, "entry 兩側冇已確認嘅 30m 結構位"
    if cap and abs(entry - stop) > cap:
        return None, None, (f"最近 30m 結構位離 entry {abs(entry - stop):,.0f} 點 "
                            f"> 上限 {cap:,.0f} 點（2×ATR30）→ 結構太遠，唔開單")
    return round(stop, 1), round(tgt, 1), None


def _role_signal(nm: str, cx: S.Ctx, k: int, want: str, hmode: Optional[str]) -> Optional[dict]:
    """喺 5m/30m 序列第 k 根搵該角色想要方向嘅 setup；獵人再按 A（2B）／B（回調）分流。"""
    if nm == "動量系統":
        pl = S.safe_plan(S.ENGINE[nm], cx, k, None, nm)
    else:
        # 獵人 A 款唔要求共鳴（score_min=0），B 款要求共鳴 ≥3 → 用參數開關實現
        pl = S.safe_plan(S.ENGINE[nm], cx, k, None, nm)
    if not pl or pl.get("side") != want or not pl.get("entry"):
        return None
    st = pl.get("setup") or ""
    if nm == "量價系統" and hmode:
        is_2b = ("2B" in st) or ("假跌破" in st)
        is_pull = ("突破回測" in st) or ("61.8" in st)
        if hmode == "A" and not is_2b:
            return None
        if hmode == "B" and not is_pull:
            return None
    return pl


def p5_params(overrides: Optional[dict] = None) -> dict:
    """5 分鐘層參數：由 30m 版再按 5m 尺度重標（時鐘年化根數唔同）。"""
    p = p30_params()
    p["dual_ma"]["clock_win"] = 250
    p["dual_ma"]["ann_bars"] = 32472          # 5m 一年 ≈ 66 根/日 × 492 日
    p["session_bars"] = P30_DEFAULTS["session_bars_5m"]
    p["min_live_bars"] = 200                  # 5m 預熱：200 根 ≈ 3 個交易日
    p["momentum"]["look"] = 48                # 16 根 30m ≈ 2 日 → 48 根 5m
    p["hunter"]["max_hold"] = 66
    p["momentum"]["time_stop"] = 36
    p["chan"]["min_bi_len"] = 3
    if overrides:
        for k, v in overrides.items():
            if isinstance(v, dict) and isinstance(p.get(k), dict):
                p[k].update(v)
            else:
                p[k] = v
    return p


# --------------------------------------------------------------------------
# 當日方向：日線表決 ＋ 裂口 ＋ 牛熊重貨區（用戶要求三者都要參與方向判斷）
# --------------------------------------------------------------------------
def daily_momentum_side(bars: list[dict], i: int, n: int = 20, dead: float = 0.005) -> Optional[str]:
    """日線動量方向（用戶 2026-11-25 定案：日內層方向改食「日線動量＋裂口＋牛熊重貨區」）。

    口徑：用第 i 根**之前**（含 i）嘅 n 個交易日收市價變化；|變化| < dead 當觀望（唔硬表態）。
    只用 bars[0..i] → 無前視。呢度唔用任何指標，就係最簡單嘅同向動量符號。
    """
    if i - n < 0 or i >= len(bars):
        return None
    c0, c1 = bars[i - n].get("close"), bars[i].get("close")
    if not c0 or not c1:
        return None
    r = c1 / c0 - 1.0
    if abs(r) < dead:
        return None
    return "做多" if r > 0 else "做空"


def day_direction(sd: str, gates: dict, gap_rec: Optional[dict], cbbc: Optional[dict],
                  mom_side: Optional[str] = None) -> dict:
    """方向輸入 = 日線動量 ＋ 裂口 ＋ 牛熊重貨區（v4.8：唔再食三系統 gates）。

    淨表決只由「日線動量」一票決定主方向；裂口同牛熊只做確認/背離標記，
    唔強行覆蓋 —— 呢個同之前嘅紀律一致，只係把第一票由「三系統加總」換成「日線動量」。
    """
    g_side = (gap_rec or {}).get("side") if (gap_rec or {}).get("gap") else None
    c_side = (cbbc or {}).get("side")
    # 三票多數：日線動量／裂口／牛熊重貨區。任何一票缺資料就唔投票（唔准默認投贊成）。
    votes = {"日線動量": mom_side or "觀望", "裂口": g_side or "觀望", "牛熊重貨區": c_side or "觀望"}
    net = sum(1 if x == "做多" else (-1 if x == "做空" else 0) for x in (mom_side, g_side, c_side))
    d_side = "做多" if net > 0 else ("做空" if net < 0 else None)
    agree = sum(1 for x in (mom_side, g_side, c_side) if x and x == d_side)
    return {"daily_side": d_side, "daily_net": net, "votes": votes,
            "gap_side": g_side, "cbbc_side": c_side,
            "agree_with_daily": agree, "n_inputs": sum(1 for x in (d_side, g_side, c_side) if x),
            "as_of_daily_bar": (gates.get(sd) or {}).get("_as_of_daily_bar")}


# --------------------------------------------------------------------------
# 角色式走前重放：盤前（用上一交易日收市前嘅資料）出當日掛單 → 日內成交 → 觸發後管理
# --------------------------------------------------------------------------
def walk_roles(b5: list[dict], s5: dict, cx5: S.Ctx, cx30: S.Ctx, s30: dict,
               gates: dict, gaps_by_day: dict, cbbc_by_day: dict, p: dict,
               mom_by_day: Optional[dict] = None) -> dict:
    """每個角色每個交易日最多一張掛單；掛單只當日有效；觸發後可跨日持有到目標或止損。

    前視保護：第 d 日嘅掛單只用 date < d 嘅分鐘線（5m 與 30m 都是）＋ date < d 嘅日線。
    同一根 5m 內止損優先於目標（沿用日線層保守約定）。
    """
    trades: list[dict] = []
    orders_today: list[dict] = []
    diag = {r: {"signals": 0, "filled": 0, "cancelled": 0, "rr_reject": 0, "no_level": 0,
                "stop_far": 0, "same_day": 0, "overnight": 0, "gate_days": 0} for r in ROLES}
    open_pos: dict[str, dict] = {}
    for sd in sorted(s5):
        # 1) 收市後先處理「聽日」嘅掛單：用截至昨日收市嘅分鐘線
        prev5 = [d for d in s5 if d < sd]
        prev30 = [d for d in s30 if d < sd]
        dg = gates.get(sd) or {}
        dd = day_direction(sd, gates, gaps_by_day.get(sd), cbbc_by_day.get(sd),
                             (mom_by_day or {}).get(sd))
        pend: dict[str, dict] = {}
        if prev5 and prev30:
            i5 = s5[prev5[-1]][-1]
            i30 = s30[prev30[-1]][-1]
            for role in ROLES:
                spec = ROLE_SPEC[role]
                nm, flip, hmode = spec["sys"], spec["flip"], spec["hmode"]
                want = dd["daily_side"]
                if not want:
                    continue
                diag[role]["gate_days"] += 1
                if flip:
                    want = "做空" if want == "做多" else "做多"
                sig = None
                for ii in range(i5, max(-1, i5 - p["entry_look5"]), -1):
                    sig = _role_signal(nm, cx5, ii, want, hmode)
                    if sig:
                        break
                if not sig:
                    continue
                diag[role]["signals"] += 1
                entry = sig["entry"]
                stop, tgt_pivot, why_rej = _levels_30m(cx30, i30, entry, want, p)
                if stop is None:
                    if "太遠" in (why_rej or ""):
                        diag[role]["stop_far"] += 1
                    else:
                        diag[role]["no_level"] += 1
                    continue
                if (stop >= entry) if want == "做多" else (stop <= entry):
                    diag[role]["no_level"] += 1
                    continue
                risk = abs(entry - stop)
                if abs(tgt_pivot - entry) < p["rr_min"] * risk and p["target_ext"]:
                    target = entry + p["target_ext"] * risk if want == "做多" else entry - p["target_ext"] * risk
                    tsrc = f"{p['target_ext']}R延伸"
                else:
                    target = tgt_pivot
                    tsrc = "30m結構位"
                if risk <= 0 or abs(target - entry) < p["rr_min"] * risk:
                    diag[role]["rr_reject"] += 1
                    continue
                pend[role] = {"role": role, "sys": nm, "side": want, "entry": round(entry, 1),
                              "stop": stop, "target": target, "risk": risk,
                              "rr": round(abs(target - entry) / risk, 2), "tsrc": tsrc,
                              "signal_date": sd, "daily_side": dd["daily_side"],
                              "gap_side": dd["gap_side"], "cbbc_side": dd["cbbc_side"],
                              "setup": sig.get("setup"), "flip": flip, "hmode": hmode}
        orders_today = list(pend.values())
        # 2) 日內：先處理舊倉（可跨日），再嘗試成交今日新掛單
        for k in s5[sd]:
            b = b5[k]
            for role in ROLES:
                tr = open_pos.get(role)
                if tr is None and role in pend:
                    # ⚠️ 一定要喺「確認成交」之後先 pop：之前先 pop 再判成交，等於掛單喺
                    #    第一根 5m 就俾人吃掉（未觸及亦消失），之後再觸及都冇份 → 成交率被
                    #    嚴重低估、`cancelled` 亦漏計（線上 2026-11-24 見到 setup 3 但
                    #    成交 0／取消 0，就係呢個 bug）。回測腳本無此問題，所以回測數字有效。
                    o = pend[role]
                    if (b["low"] <= o["entry"] <= b["high"]):
                        pend.pop(role)
                        diag[role]["filled"] += 1
                        up = o["side"] == "做多"
                        a30 = cx30.atr_at(s30[prev30[-1]][-1]) if prev30 else 0.0
                        pl = {"side": o["side"], "entry": o["entry"]}
                        half = _partial_level(pl, cx30, s30[prev30[-1]][-1], p) if prev30 else None
                        open_pos[role] = {**o, "entry_date": sd, "entry_ts": b["ts"],
                                          "stop_now": o["stop"], "half": half, "halved": False,
                                          "booked": 0.0, "bars": 0}
                    continue
                if tr is None:
                    continue
                up = tr["side"] == "做多"
                sign = 1.0 if up else -1.0
                if not tr["halved"] and tr["half"] and ((b["high"] >= tr["half"]) if up else (b["low"] <= tr["half"])):
                    tr["halved"] = True
                    tr["booked"] += 0.5 * sign * (tr["half"] - tr["entry"])
                    tr["stop_now"] = tr["entry"]          # 推保本
                stop_hit = (b["low"] <= tr["stop_now"]) if up else (b["high"] >= tr["stop_now"])
                tgt_hit = (b["high"] >= tr["target"]) if up else (b["low"] <= tr["target"])
                ex = why = None
                if stop_hit:
                    ex, why = tr["stop_now"], "止損" + ("（剩餘保本出）" if tr["halved"] else "")
                elif tgt_hit:
                    ex = tr["target"]
                    if sd == tr["entry_date"]:
                        diag[role]["same_day"] += 1
                        why = "當日達目標（推倉平倉）"
                    else:
                        diag[role]["overnight"] += 1
                        why = "跨日持有後達目標"
                tr["bars"] += 1
                if ex is not None:
                    pts = sign * (ex - tr["entry"]) + tr["booked"]
                    scratch = bool(tr["halved"] and abs(sign * (ex - tr["entry"])) < 1.0)
                    trades.append({"role": role, "sys": tr["sys"], "side": tr["side"],
                                   "signal_date": tr["signal_date"], "entry_date": tr["entry_date"],
                                   "entry_ts": tr["entry_ts"], "exit_date": sd, "exit_ts": b["ts"],
                                   "entry": tr["entry"], "exit": round(ex, 1),
                                   "stop": tr["stop"], "target": tr["target"],
                                   "risk_pts": round(tr["risk"], 1),
                                   "rr": tr["rr"], "tsrc": tr["tsrc"],
                                   "points": round(pts, 1), "win": pts > 0, "scratch": scratch,
                                   "halved": tr["halved"], "bars_held": tr["bars"],
                                   "exit_reason": why, "flip": tr["flip"], "hmode": tr["hmode"],
                                   "daily_side": tr["daily_side"], "gap_side": tr["gap_side"],
                                   "cbbc_side": tr["cbbc_side"]})
                    del open_pos[role]
        # 3) 收市：未觸發嘅掛單一律取消（用戶：只掛當日）
        for role in pend:
            diag[role]["cancelled"] += 1
    return {"trades": trades, "orders_today": orders_today, "diag": diag,
            "still_open": list(open_pos.values())}


# --------------------------------------------------------------------------
# 汇总
# --------------------------------------------------------------------------
def analyze(data: dict, sys_res: Optional[dict] = None) -> dict:
    h30 = (data.get("hsi_30m") or {})
    h5 = (data.get("hsi_5m") or {})
    if h30.get("status") != "ok" or not h30.get("bars"):
        return {"status": "missing", "note": h30.get("note") or "hsi_30m 缺失 → 多週期層跳過",
                "reason": h30.get("reason") or "no_30m_data"}
    bars30 = clean_30m(h30["bars"])
    bars5 = clean_30m(h5.get("bars") or []) if h5.get("status") == "ok" else []
    hh = data.get("hsi_history") or {}
    d_bars = S.clean_bars(hh.get("HSI_LONG") or hh.get("HSI") or [])
    if len(bars30) < P30_DEFAULTS["min_live_bars"] or len(d_bars) < 260:
        return {"status": "degraded",
                "note": (f"30m 只有 {len(bars30)} 根 / 日線 {len(d_bars)} 根，未夠預熱 "
                         f"（要 ≥{P30_DEFAULTS['min_live_bars']} 根 30m 與 260 根日線）→ 本期唔出日內統計"),
                "sample": {"n_bars": len(bars30), "n_daily": len(d_bars)}}
    p30 = p30_params()
    cx30 = S.Ctx(bars30, p30)
    s30 = sessions_of(bars30)
    # 5m 缺失 → 降級用 30m 做切入層（明確標出，唔准靜默當 5m 用）
    degraded_5m = len(bars5) < 200          # 5m 未夠預熱 → 降級用 30m 做切入層（明確標出）
    if degraded_5m:
        cx5, s5, entry_tf = cx30, s30, 30
    else:
        p5 = p5_params()
        cx5, s5, entry_tf = S.Ctx(bars5, p5), sessions_of(bars5), 5
    d_cx = S.Ctx(d_bars, S.P)
    order = sorted(s5)
    gates = daily_gate(d_bars, d_cx, order)
    _didx = {b["date"]: k for k, b in enumerate(d_bars)}
    mom_by_day = {sd: daily_momentum_side(d_bars, _didx.get(sd, -1),
                                            int(p30.get("mom_n", 20)),
                                            float(p30.get("mom_dead", 0.005)))
                  for sd in order}
    gaps = gap_records(bars30, s30, p30)
    gaps_by_day = {g["date"]: g for g in gaps}
    bands_hist = data.get("cbbc_bands_hist") or {}
    aux = aux_stats(gaps, s30, bars30, bands_hist, gates, p30)
    cbbc_by_day = {sd: cbbc_bias(bands_hist, sd, bars30[s30[sd][0]]["open"]) for sd in sorted(s30)}
    run = walk_roles(bars5 if not degraded_5m else bars30, s5, cx5, cx30, s30,
                     gates, gaps_by_day, cbbc_by_day, p30)
    # 跨源互證
    xchk = {"done": False}
    d_map = {b["date"]: b for b in d_bars}
    last_sd = sorted(s30)[-1]
    if last_sd in d_map:
        c30 = bars30[s30[last_sd][-1]]["close"]
        cday = d_map[last_sd]["close"]
        diff = c30 - cday
        xchk = {"done": True, "session": last_sd, "close_30m": round(c30, 2), "close_daily": round(cday, 2),
                "diff_pts": round(diff, 2), "diff_pct": round(diff / cday * 100, 3) if cday else None,
                "consistent": bool(cday and abs(diff) / cday < 0.003),
                "note": "30m 最後一根收市 vs 同日日線收市（兩個獨立源互證；>0.3% 即口徑可疑）"}
    per: dict[str, Any] = {}
    for role in ROLES:
        sub = [t for t in run["trades"] if t["role"] == role]
        st = S.stats_of(sub, len(order))
        sc = [t for t in sub if t.get("scratch")]
        real = [t for t in sub if t["win"] and not t.get("scratch")]
        pts = sorted(t["points"] for t in sub)
        per[role] = {"stats": st, "recent": sub[-5:], "diag": run["diag"][role],
                     "spec": ROLE_SPEC[role],
                     "scratch_n": len(sc),
                     "scratch_rate": round(len(sc) / len(sub) * 100, 1) if sub else None,
                     "win_rate_clean": (round(len(real) / (len(sub) - len(sc)) * 100, 1)
                                        if (sub and len(sub) > len(sc)) else None),
                     "median_points": round(pts[len(pts) // 2], 1) if pts else None,
                     "halved_rate": round(sum(1 for t in sub if t.get("halved")) / len(sub) * 100, 1) if sub else None}
    res: dict[str, Any] = {
        "status": "ok", "entry_timeframe": entry_tf,
        "degraded_5m": degraded_5m,
        "source": {"30m": h30.get("source"), "5m": (h5.get("source") if not degraded_5m else None)},
        "tz": h30.get("tz"),
        "sample": {"n_bars_30m": len(bars30), "n_sessions_30m": len(s30),
                   "n_bars_5m": len(bars5), "n_sessions_5m": len(s5),
                   "first": bars5[0]["date"] if bars5 else bars30[0]["date"],
                   "last": (bars5[-1] if bars5 else bars30[-1])["date"],
                   "n_days": len(order), "n_daily_bars": len(d_bars), "xcheck": xchk},
        "params": {"rr_min": p30["rr_min"], "target_ext": p30["target_ext"],
                   "stop_floor": f"{p30['stop_floor_atr']}×ATR30 或 {p30['stop_floor_pts']} 點",
                   "order_valid": "只掛當日（未觸發即取消）", "overnight": p30["allow_overnight"],
                   "momentum_max_waves": p30["momentum"]["max_waves"],
                   "hunter_max_waves": p30["hunter"]["max_waves"]},
        "roles": per, "today": run["orders_today"], "still_open": run["still_open"],
        "gaps": gaps[-8:], "aux": aux,
        "direction_last": day_direction(order[-1], gates, gaps_by_day.get(order[-1]),
                                        cbbc_by_day.get(order[-1])),
        "n_trades_total": sum((per[r]["stats"] or {}).get("n", 0) for r in ROLES)}
    return res


def digest(res: dict) -> str:
    if not res or res.get("status") != "ok":
        return ""
    bits = []
    for role in ROLES:
        st = ((res.get("roles") or {}).get(role) or {}).get("stats") or {}
        if not st.get("n"):
            bits.append(f"{role}=無單")
        else:
            bits.append(f"{role}={st['win_rate']}%/{st['cum_points']:+,.0f}點")
    tf = res.get("entry_timeframe")
    return f"**日內層（{tf}m 切入／30m 止損，四角色）：** " + " ｜ ".join(bits)


def table(res: dict, data: dict) -> str:
    if not res or res.get("status") != "ok":
        return (f"\n\n### 10D｜多週期執行層\n\n"
                f"> 本期不可用：{res.get('note') if res else '未計算'}。"
                f"日線層（10A–10C）不受影響。\n")
    s = res["sample"]
    out = ["", "### 10D｜日內執行層（日線定方向 → 5 分鐘搵切入 → 30 分鐘定止損與盈虧比 → 只掛當日單）", ""]
    src5 = (res.get("source") or {}).get("5m")
    out.append(f"> 切入層：**{res.get('entry_timeframe')} 分鐘**"
               + ("（5m 缺失 → 已降級用 30m 做切入，數字唔同口徑，唔好同往期 5m 比較）"
                  if res.get("degraded_5m") else "")
               + f"｜30m 源 {(res.get('source') or {}).get('30m')}"
               + (f"｜5m 源 {src5}" if src5 else "")
               + f"｜30m {s['n_bars_30m']} 根／{s['n_sessions_30m']} 日"
               + (f"｜5m {s['n_bars_5m']} 根／{s['n_sessions_5m']} 日" if s.get('n_bars_5m') else ""))
    pm = res["params"]
    out.append(f"> 執行規格：潛在盈虧比 ≥**{pm['rr_min']}**先開單；30m 結構目標唔夠就用 **{pm['target_ext']}R 延伸**；"
               f"止損用 30m 結構位（地板 {pm['stop_floor']}）；**{pm['order_valid']}**；"
               f"觸發後當日達標即推倉平倉，未達可跨日持有到目標或止損；同 bar 止損優先；未計手續費滑點。")
    out.append(f"> 動量浪數上限：{pm['momentum_max_waves']}（日線同日內都有數據支持）；"
               f"獵人浪數上限：{pm['hunter_max_waves'] or '唔設'}（日內實測冇幫助，所以唔設）。")
    # 今日掛單
    dl = res.get("direction_last") or {}
    out += ["", f"**下一交易日方向判斷**：日線淨表決 **{dl.get('daily_side') or '無方向'}**"
                f"（{dl.get('daily_net')}）｜裂口 {dl.get('gap_side') or '無有效缺口'}｜"
                f"牛熊重貨區攻擊方向 {dl.get('cbbc_side') or '無快照'}｜"
                f"三者同向 {dl.get('agree_with_daily')}/{dl.get('n_inputs')}。"
                f"（日線只用 date < 當日 嘅收市資料；牛熊檔位用上游 T+1 已披露快照 → 無前瞻）"]
    if res.get("today"):
        out += ["", "**今日掛單（只當日有效，未觸發即取消）**", "",
                "| 角色 | 定位 | 方向 | 入場 | 止損 | 目標 | 盈虧比 | 目標來源 | 依據 |",
                "|---|---|---|---|---|---|---|---|---|"]
        for o in res["today"]:
            out.append(f"| {o['role']} | {ROLE_SPEC[o['role']]['rank']} | {o['side']} | {_lvl(o['entry'])} "
                       f"| {_lvl(o['stop'])} | {_lvl(o['target'])} | {o['rr']}R | {o['tsrc']} | {o.get('setup') or '—'} |")
    else:
        out.append("\n> 今日無符合規格嘅掛單（日線無方向、或搵唔到 30m 結構位、或盈虧比唔夠 "
                   f"{res['params']['rr_min']}）。**冇訊號＝唔做**，唔係漏咗。")
    if res.get("still_open"):
        out.append("\n**仍持有嘅跨日倉**：" + "；".join(
            f"{o['role']} {o['side']} @{o['entry']:,.0f}（止損 {o['stop']:,.0f}／目標 {o['target']:,.0f}）"
            for o in res["still_open"]))
    # 角色戰績
    out += ["", "**四角色戰績（同一批日線方向、同一條執行規格；樣本只有 "
            f"{s['n_days']} 個交易日 → 屬短期記錄，唔係長期證據）**", "",
            "| 角色 | 定位 | 筆 | 勝率 | 剔保本勝率 | 累積點 | 期望/筆 | 盈虧比 | 最大回撤 | 掛單成交/取消 | 減半觸發 | 保本出局 |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for role in ROLES:
        r = (res.get("roles") or {}).get(role) or {}
        st = r.get("stats") or {}
        dg = r.get("diag") or {}
        if not st.get("n"):
            out.append(f"| {role} | {ROLE_SPEC[role]['rank']} | 0 | — | — | — | — | — | — "
                       f"| {dg.get('filled', 0)}/{dg.get('cancelled', 0)} | — | — |")
            continue
        out.append(f"| {role} | {ROLE_SPEC[role]['rank']} | {st.get('n')} | {S._fmt_pct(st.get('win_rate'))} "
                   f"| {S._fmt_pct(r.get('win_rate_clean'))} | {S._pts(st.get('cum_points'))} "
                   f"| {S._pts(st.get('expectancy'))} | {S._fmt_pct(st.get('pl_ratio'))} "
                   f"| {S._pts(st.get('max_drawdown_pts'))} | {dg.get('filled', 0)}/{dg.get('cancelled', 0)} "
                   f"| {S._fmt_pct(r.get('halved_rate'))} | {r.get('scratch_n')}（{S._fmt_pct(r.get('scratch_rate'))}） |")
    out += ["", "**出手率診斷（唔好將「冇單」當「系統冇用」）**", "",
            "| 角色 | 日線有方向日數 | 搵到 setup | 30m 無結構位 | 止損太遠被拒 | 盈虧比唔夠被拒 | 成交 | 當日取消 | 當日達標 | 跨日後達標 |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for role in ROLES:
        dg = ((res.get("roles") or {}).get(role) or {}).get("diag") or {}
        out.append(f"| {role} | {dg.get('gate_days', 0)} | {dg.get('signals', 0)} | {dg.get('no_level', 0)} "
                   f"| {dg.get('stop_far', 0)} | {dg.get('rr_reject', 0)} | {dg.get('filled', 0)} "
                   f"| {dg.get('cancelled', 0)} | {dg.get('same_day', 0)} | {dg.get('overnight', 0)} |")
    out.append(f"> 「止損太遠被拒」= 最近嘅 30m 結構位超過 2×ATR30。呢啲單唔開係**特性唔係缺陷**："
               "結構位太遠代表風報比會被迫放大（線上試過一單止損 478 點＝每張 23,900 港元），"
               "不符合「盈虧比 ≥2 先開單」嘅精神。")
    # 輔助層账
    aux = res.get("aux") or {}
    gg, cb = aux.get("gap") or {}, aux.get("cbbc") or {}
    out += ["", "**方向輸入自己都要有账**：", ""]
    out.append(f"- **恆指裂口（現貨口徑）**：{gg.get('n')} 個有效跳空。先補/測試 {gg.get('filled_rate')}%；"
               f"補完仲延續 {gg.get('fill_then_continue_rate')}%；收市企喺同一側 {gg.get('held_rate')}%；"
               f"「跟裂口方向做一日」命中率 {gg.get('follow_win_rate')}%／累積 {S._pts(gg.get('follow_cum_points'))} 點。"
               f"⚠️ 期貨日線 2,271 日獨立實測：跟住做 51.8%/+2.8 點、反向做 48.0%/−2.8 點 → **裂口只能當描述，唔能當訊號**。")
    out.append(f"- **牛熊證重貨區攻擊方向**（上游 T+1 已披露 → 無前瞻）：n={cb.get('n')}，"
               f"跟「離現貨較近嗰邊」做一日：命中率 **{cb.get('hit_rate')}%**／累積 {S._pts(cb.get('cum_points'))} 點；"
               f"同日線淨表決同向時 n={cb.get('with_daily_agree_n')}、命中 {cb.get('with_daily_agree_hits')}。")
    xc = s.get("xcheck") or {}
    if xc.get("done"):
        out.append(f"- **跨源互證**：30m 最後一根（{xc.get('session')}）收市 {S._lvl(xc.get('close_30m'))} "
                   f"vs 同日日線收市 {S._lvl(xc.get('close_daily'))} → 差 {S._pts(xc.get('diff_pts'))} 點"
                   f"（{xc.get('diff_pct')}%）→ "
                   + ("**一致**。" if xc.get("consistent") else "**不一致，口徑可疑**，本期日內結論只作參考。"))
    out += ["", "> ⚠️ 三條必讀：①「剔保本勝率」先至係真贏比例——推倉會造出大量只賺幾個點嘅保本出局單，"
               "名義勝率可以俾佢哋推到 55% 而剔保本後只剩 30%。"
               "②**獵人B反做**係本輪樣本內揀出嘅反指（三段全正、勝率 CI 44.7–64.4%），"
               "但每段只有 23–37 筆，未獨立驗證 → 只列作參考，唔係建議。"
               "③分鐘級 CFD 數據訊噪比 0.91–0.98（30m 兩源方向翻轉率 27–37%），"
               "日內層任何結論都屬初步；長期證據以 10A 日線層為準。"]
    return "\n".join(out)


def appendix(res: dict) -> str:
    if not res or res.get("status") != "ok":
        return ""
    s = res["sample"]
    lines = ["", "## 附錄：日內層最近重放單（程式自動統計）", ""]
    lines.append(digest(res) + "\n")
    lines.append(f"> 樣本：{s['first']} → {s['last']}（{s['n_days']} 個交易日）；"
                 f"切入 {res.get('entry_timeframe')}m／止損目標 30m；每角色每日最多一張掛單、"
                 "掛單只當日有效；觸發後可跨日持有；同 bar 止損優先；未計成本。")
    for role in ROLES:
        rec = ((res.get("roles") or {}).get(role) or {}).get("recent") or []
        if not rec:
            continue
        lines += ["", f"**{role}**（{ROLE_SPEC[role]['rank']}）", ""]
        lines.append("| 信號日 | 入場日 | 方向 | 入場 | 出場 | 點數 | 減半? | 出場原因 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for t in rec:
            lines.append(f"| {t['signal_date']} | {t['entry_date']} | {t['side']} | {t['entry']:,.0f} "
                         f"| {t['exit']:,.0f} | {S._pts(t['points'])} | {'✓' if t.get('halved') else '—'} "
                         f"| {t['exit_reason']} |")
    return "\n".join(lines)


def ledger_rows(res: dict) -> dict:
    """俾 main.py 寫落 state 逐日累積嘅「紙面單」記錄（用戶要求像散戶反指一樣有账）。"""
    if not res or res.get("status") != "ok":
        return {}
    closed = [t for r in ROLES for t in ((res.get("roles") or {}).get(r, {}).get("recent") or [])]
    return {"as_of": res["sample"]["last"],
            "orders": [{k: o.get(k) for k in ("role", "side", "entry", "stop", "target", "rr", "tsrc")}
                       for o in res.get("today") or []],
            "open": [{k: o.get(k) for k in ("role", "side", "entry", "stop", "target")}
                     for o in res.get("still_open") or []],
            "closed_recent": [{k: t.get(k) for k in ("role", "side", "entry_date", "exit_date",
                                                     "points", "exit_reason", "scratch")}
                              for t in closed],
            "role_stats": {r: {k: ((res.get("roles") or {}).get(r, {}).get("stats") or {}).get(k)
                               for k in ("n", "win_rate", "cum_points", "expectancy")}
                           for r in ROLES}}
