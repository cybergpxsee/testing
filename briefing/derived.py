# -*- coding: utf-8 -*-
"""派生指标与「反转线索」计算（v3 新增）。

模块 11 原来的情景只有 基准/乐观/悲観（方向单一），缺少「高開低走 / 低開高走」这类
日内反转路径的判断。反转判断需要的是「开盘方向」与「开盘后的持续性」两组不同的证据，
而这些证据应该由程序算出来给模型，而不是让模型自己心算（它会编数字、也会漏看背离）。

本模块输出：
1. 汇总值：ADR 均值折溢价（正式盘 / 盘后）、七巨头 AH 均值、期指隔夜变动、基差；
2. 背离信号（→ 反转线索）：开盘指向 vs 持续性指向；
3. 结构位置：现货距牛证重货带 / 熊证重货带的点数（杀牛/杀熊风险），以及六日街货趋势方向；
4. 资金与情绪：南向 5 日累计与连续天数、VIX/VIX 期货变动；
5. 技术位置：恒指 5 日涨跌、收盘在当日区间的位置（贴近日低 → 反弹概率，贴近日高 → 回吐概率）。

全部是「事实描述 + 阈值提示」，不预测价格；模型据此写四情景（高開高走 / 高開低走 /
低開高走 / 低開低走 + 區間震盪）并给出触发条件。
"""
from __future__ import annotations

import re
from typing import Any, Optional

# 与 predict.py 保持同口径：|点数| 小于该值视为「平开/横盘」，不认定为反转路径
DIR_FLAT = 30.0


def _mean(vals: list[float]) -> Optional[float]:
    vals = [_num(v) for v in vals if _num(v) is not None]
    return round(sum(vals) / len(vals), 3) if vals else None


def _num(v) -> Optional[float]:
    """兼容把数值当字符串返回的源（恒生街货、CCASS 持股）。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _sign(v) -> int:
    v = _num(v)
    if v is None:
        return 0
    return 1 if v > 0 else (-1 if v < 0 else 0)


def compute(data: dict) -> dict:
    out: dict[str, Any] = {}

    # ---------- 1) 开盘指向（隔夜证据） ----------
    us = data.get("us_market") or {}
    ah_rows = (data.get("us_afterhours") or {}).get("rows") or []
    ah_map = {r.get("ticker"): r for r in ah_rows}

    def _ext_pct(ticker: str) -> Optional[float]:
        """取某只票的延展时段（盘后/盘前）涨跌幅。

        v3.2 修复（实测 10-30 21:54 线上崩溃）：collect_us_afterhours 会把没有延展时段报价的行
        写成 `after_hours: None`（键存在但值是 None），`.get("after_hours", {})` 于是返回 None，
        紧接着 .get("pct") 就 AttributeError。必须在每一层都 `or {}`。
        """
        row = ah_map.get(ticker) or {}
        return ((row.get("after_hours") or {}) or {}).get("pct")

    reg_pct = [(v or {}).get("pct") for v in (us.get("megacap") or {}).values()]
    ah_pct = [_ext_pct(t) for t in (us.get("megacap") or {})]
    fut = (data.get("us_futures") or {}).get("futures") or {}
    nq = (fut.get("納斯達克期貨") or {}).get("pct")
    es = (fut.get("標普500期貨") or {}).get("pct")
    a50 = (fut.get("富時A50期貨") or {}).get("pct")
    vix_f = (fut.get("VIX期貨") or {}).get("pct")

    adr = (data.get("adr") or {}).get("rows") or []
    adr_reg = _mean([(r.get("regular") or {}).get("discount_pct") for r in adr])
    adr_ah = _mean([(r.get("after_hours") or {}).get("discount_pct") for r in adr])
    adr_ah_n = sum(1 for r in adr if (r.get("after_hours") or {}).get("discount_pct") is not None)
    kweb = _ext_pct("KWEB")
    fxi = _ext_pct("FXI")

    out["open_bias"] = {
        "us_megacap_close_pct_mean": _mean(reg_pct),
        "us_megacap_ah_pct_mean": _mean(ah_pct),
        "es_pct": es, "nq_pct": nq, "a50_pct": a50, "vix_fut_pct": vix_f,
        "adr_discount_mean": adr_reg,
        "adr_discount_ah_mean": adr_ah, "adr_ah_coverage": adr_ah_n,
        "kweb_ah_pct": kweb, "fxi_ah_pct": fxi,
    }

    # ---------- 2) 持续性 / 反转线索（背离） ----------
    clues: list[str] = []
    risk = 0

    # 2.1 常规盘与延展时段反向 → 隔夜情绪未确认，开盘容易反复
    # v3：新浪 gb_ 的 f[21..24] 在美股盘前时段(ET 04:00–09:30)会被盘前价占用，
    # 这时它不是「盘后确认」，只能当「盘前风向」，且不计入反转共振分。
    mix = (data.get("us_afterhours") or {}).get("window_mix") or {}
    out["open_bias"]["ext_window_mix"] = mix
    ext_is_pre = bool(mix.get("pre_market")) and not mix.get("after_hours")
    # 全局口径标签：gb_ 的 f[21..24] 在美股盘前时段会被盘前价占用，ADR/KWEB/FXI 同源，必须一起改名
    ext_lbl = "盤前" if ext_is_pre else "盤後"
    _el = ext_lbl
    out["ext_label"] = ext_lbl
    if ext_is_pre:
        out["open_bias"]["ext_is_pre_market"] = True
        out["open_bias"]["adr_ext_mean_is_pre"] = True
    # v3.4（fix.txt 一.2）：均值必须同口径比较。延展时段只覆盖部分 ADR，
    # 拿「4 只的延展均值」去比「6 只的常规盘均值」会得出假的「明显偏负」。
    _both = [r for r in adr if (r.get("after_hours") or {}).get("discount_pct") is not None
             and (r.get("regular") or {}).get("discount_pct") is not None]
    _reg_common = _mean([(r.get("regular") or {}).get("discount_pct") for r in _both])
    out["open_bias"]["adr_common_n"] = len(_both)
    out["open_bias"]["adr_discount_mean_common"] = _reg_common
    if _both and adr_ah is not None and _reg_common is not None:
        _d = adr_ah - _reg_common
        out["open_bias"]["adr_common_delta"] = round(_d, 3)
        _sent = ("基本持平（变化不足 0.15pp），**不得寫「明顯偏負/折價擴大」**"
                 if abs(_d) < 0.15 else f"同口径下延展較常規盤{'擴大' if _d < 0 else '收窄'} {abs(_d):.2f}pp")
        clues.append(f"ADR 同口径比較（{len(_both)} 只同時有常規盤與延展報價）：常規盤均值 {_reg_common:+.2f}% vs "
                     f"延展均值 {adr_ah:+.2f}% → {_sent}；"
                     f"（全樣本 {len(adr)} 只的常規盤均值 {adr_reg:+.2f}% 口径不同，不可直接對比）")
    a, b = _sign(_mean(reg_pct)), _sign(_mean(ah_pct))
    if ext_is_pre:
        out["open_bias"]["ext_is_pre_market"] = True
        clues.append("注意：gb_ f[21..24] 本期為美股**盤前**報價（ET 04:00–09:30），不是盤後確認 → "
                     "它對「下一交易日港股開盤」的时点反而更贴近，但口徑必須寫「盤前」；"
                     "「常規盤 vs 盤後」的背离判斷本期不計分，改以 ES/NQ/A50 期指為準")
    elif a and b and a != b:
        clues.append(f"美股七巨頭常規盤（{'+' if a > 0 else '-'}）與盤後（{'+' if b > 0 else '-'}）方向相反 → "
                     "隔夜方向未獲盤后確認，高/低開後延續性存疑")
        risk += 1
    elif a and b and a == b:
        clues.append("美股常規盤與盤後同向 → 开盘方向延续性较强")

    # 2.2 期指与 ADR 盘后折溢价反向 → 科网与大市分歧
    c = _sign(nq)
    d = _sign(adr_ah)
    if c and d and c != d:
        clues.append(f"納指期貨 {nq:+.2f}% 與 ADR {_el}均值折溢價 {adr_ah:+.2f}% 方向相反 → "
                     "大市与中概/科网权重背离，指数容易被权重股带偏")
        risk += 1

    # 2.3 夜期升水 + 恒指前一日尾盘走弱（收在当日区间下沿）→ 高开后回吐
    f4 = data.get("futures") or {}
    cash = f4.get("hsi_cash") or {}
    basis = _num(f4.get("basis"))
    # 盘中采集时程序会把基差标 suspect（期现同为盘中值，不能当「夜期指向」用）
    basis_ok = basis is not None and not f4.get("basis_suspect")
    if basis is not None and not basis_ok:
        clues.append("基差為盤中口徑（basis_suspect=true），本期不用它判斷隔夜指向")
    hist = (data.get("hsi_history") or {}).get("HSI") or []
    last_bar = hist[-1] if hist else {}
    day_pos = None
    hi, lo, cl = _num(last_bar.get("high")), _num(last_bar.get("low")), _num(last_bar.get("close"))
    if hi and lo and cl is not None and (hi - lo):
        rng = hi - lo
        day_pos = round((cl - lo) / rng, 2)   # 0=贴日低, 1=贴日高
    if day_pos is not None:
        out["last_day_close_position"] = day_pos
        if basis_ok and day_pos <= 0.25 and _sign(basis) > 0:
            clues.append(f"恒指上一交易日收在當日區間下沿（位置 {day_pos:.2f}）但夜期升水 "
                         f"{basis:+.0f} 點 → 低開拉回後若上攻乏力的概率上升；"
                         "若高开則高開低走風險上升")
            risk += 1
        elif basis_ok and day_pos >= 0.75 and _sign(basis) < 0:
            clues.append(f"恒指上一交易日收在當日區間上沿（位置 {day_pos:.2f}）但夜期貼水 {basis:+.0f} 點 → "
                         "高開低走（獲利回吐）概率上升")
            risk += 1

    # 2.4 隐含跳空指向（只在盘前窗口有意义）：夜期最新价 − 上一交易日现货收盘
    tm = data.get("timing") or {}
    fut_last = _num((f4.get("futures") or {}).get("last"))
    prev_close = _num(last_bar.get("close"))
    if tm.get("hk_phase") == "pre_open" and fut_last and prev_close:
        out["open_bias"]["implied_gap_pts"] = round(fut_last - prev_close, 1)
        out["open_bias"]["implied_gap_note"] = "夜期最新 vs 上一交易日現貨收盤＝盤前窗口的隱含跳空指向"
    else:
        out["open_bias"]["implied_gap_pts"] = None
        out["open_bias"]["implied_gap_note"] = (
            "非盤前窗口（" + str(tm.get("hk_phase") or "未標注") +
            "）：期貨與現貨同為當日數據，兩者之差只是期現基差，不能當作開盤指向")
    if prev_close:
        out["open_bias"]["hk_reference_close"] = prev_close

    # 2.5 上一交易日自身的路径（反转形态是否已在盘中演练过）
    if len(hist) >= 2:
        pcl = _num(hist[-2].get("close"))
        op = _num(last_bar.get("open"))
        cl2 = _num(last_bar.get("close"))
        if pcl and op is not None and cl2 is not None:
            g, mv = op - pcl, cl2 - op
            path = (("高開" if g > DIR_FLAT else "低開" if g < -DIR_FLAT else "平開")
                    + ("高走" if mv > DIR_FLAT else "低走" if mv < -DIR_FLAT else "震盪"))
            out["last_day_path"] = {"gap_pts": round(g, 1), "close_minus_open_pts": round(mv, 1),
                                    "path": path, "date": last_bar.get("date")}
            if path in ("高開低走", "低開高走"):
                clues.append(f"上一交易日（{last_bar.get('date')}）本身即為「{path}」"
                             f"（跳空 {g:+.0f} 點、收盤較開盤 {mv:+.0f} 點）→ 反轉形態剛在盤中演練過，"
                             "今日重復同一形态的概率上升")
                risk += 1
            elif path in ("高開高走", "低開低走"):
                clues.append(f"上一交易日為「{path}」单边（跳空 {g:+.0f} 點、收盤較開盤 {mv:+.0f} 點）→ "
                             "趋势延续中，反轉需要新的催化")

    # 2.6 箱体/震荡度量（v3.2：模块 11 缺「盘整震荡」这条路径，需要程序给出可判定的量化依据）
    vol = data.get("hk_stocks") or {}
    ranges, amounts = [], []
    for b in hist:
        hi_b, lo_b = _num(b.get("high")), _num(b.get("low"))
        if hi_b and lo_b and hi_b > lo_b:
            ranges.append(hi_b - lo_b)
        am = _num(b.get("amount_yi_hkd"))
        if am is None:
            raw_amt = _num(b.get("amount_hkd"))
            am = round(raw_amt / 1e8, 2) if raw_amt else None   # 港元 → 億港元
        if am:
            amounts.append(am)
    box: dict[str, Any] = {}
    if ranges:
        avg5 = sum(ranges[-5:]) / len(ranges[-5:])
        box["avg_range_5d_pts"] = round(avg5, 1)
        box["last_range_pts"] = round(ranges[-1], 1)
        box["range_vs_avg5_pct"] = round((ranges[-1] / avg5 - 1) * 100, 1)
        box["range_shrinking"] = ranges[-1] < avg5
    if amounts:   # amounts 已统一为「億港元」
        a_avg5 = sum(amounts[-5:]) / len(amounts[-5:])
        box["avg_turnover_5d_yi_hkd"] = round(a_avg5, 1)
        box["last_turnover_yi_hkd"] = round(amounts[-1], 1)
        box["turnover_ratio_vs_5d"] = round(amounts[-1] / a_avg5, 2) if a_avg5 else None
        box["turnover_shrinking"] = bool(box["turnover_ratio_vs_5d"] and box["turnover_ratio_vs_5d"] < 0.9)
    # 开盘方向「均衡度」：用票差衡量，票差小 → 平开/箱体概率上升
    votes_up = sum(1 for v in (a50, nq, es, adr_ah, kweb, fxi) if v is not None and v > 0)
    votes_dn = sum(1 for v in (a50, nq, es, adr_ah, kweb, fxi) if v is not None and v < 0)
    box["open_votes"] = {"up": votes_up, "down": votes_dn, "balance": abs(votes_up - votes_dn)}
    ig = out["open_bias"].get("implied_gap_pts")
    if ig is not None and ranges:
        box["implied_gap_vs_avg_range"] = round(abs(ig) / (sum(ranges[-5:]) / len(ranges[-5:])), 2)
    osc = 0
    osc_clues = []
    if box.get("open_votes", {}).get("balance", 9) <= 1:
        osc += 1
        osc_clues.append(f"開盤方向票多{votes_up}/空{votes_dn}，接近平衡 → 平開或箱體整理的概率上升")
    if box.get("implied_gap_vs_avg_range") is not None and box["implied_gap_vs_avg_range"] < 0.5:
        osc += 1
        osc_clues.append(f"隱含跳空只相當於近5日平均振幅的 {box['implied_gap_vs_avg_range']:.2f} 倍（<0.5）"
                         "→ 跳空幅度本身不足以形成单边")
    if box.get("range_shrinking"):
        osc += 1
        osc_clues.append(f"昨日振幅 {box['last_range_pts']:.0f} 點 < 近5日均值 {box['avg_range_5d_pts']:.0f} 點"
                         "（波動收縮）→ 容易走出區間震盪，突破後才谈趋势")
    if box.get("turnover_shrinking"):
        osc += 1
        osc_clues.append(f"恒指成交 {box['last_turnover_yi_hkd']} 億港元，為近5日均量的 "
                         f"{box['turnover_ratio_vs_5d']} 倍（縮量）→ 承接与抛压都有限，倾向拉锯")
    if box:
        box["oscillation_score"] = osc          # 0-4，与 reversal_risk_score 并列看
        box["oscillation_clues"] = osc_clues
        # v3.3（fix.txt 四.3）：程序直接给出「开盘箱体」上下沿，避免模型把箱体和全日区间混用
        # 参考收盘价：优先日 K 最后一根，其次 hsi 快照的 prev_close（v3.7：修掉
        # 「hsi_history 缺失时引用后面才定义的 closes」导致的 UnboundLocalError）
        _ref = (_num(hist[-1].get("close")) if hist else None) \
            or _num(((data.get("hsi") or {}).get("prev_close"))) \
            or _num(((data.get("hsi") or {}).get("last")))
        _avg5 = box.get("avg_range_5d_pts")
        if _ref and _avg5:
            _half = _avg5 / 2.0
            box["ref_close"] = round(_ref, 2)
            box["box_low"] = round(_ref - _half)
            box["box_high"] = round(_ref + _half)
            box["box_note"] = (f"開盤箱体＝参考收盤 {_ref:,.0f} ± 0.5×近5日平均振幅（{_half:.0f} 點）"
                               f"＝{box['box_low']:,.0f}–{box['box_high']:,.0f}（不是全日区間，別與 base_low/base_high 混用）")
        out["box"] = box
        out["oscillation_score"] = osc
        clues.extend(osc_clues)

    # ---------- 3) 结构位置：牛熊街货带（杀牛/杀熊） ----------
    cs = data.get("cbbc_street") or {}
    spot = _num(cash.get("last"))
    bh = (cs.get("bull_heavy") or {}).get("band")
    sh = (cs.get("bear_heavy") or {}).get("band")

    def _mid(band: Optional[str]) -> Optional[float]:
        if not band:
            return None
        try:
            lo, hi = band.split("-")
            return (float(lo) + float(hi)) / 2
        except (ValueError, AttributeError):
            return None

    bull_mid, bear_mid = _mid(bh), _mid(sh)
    struct: dict[str, Any] = {"bull_heavy_band": bh, "bear_heavy_band": sh,
                              "bull_heavy_mid": bull_mid, "bear_heavy_mid": bear_mid,
                              "spot": spot, "basis": basis}
    # v3.4（fix.txt 一.4）：「牛证重货带相对稀疏」这种说法要靠单带量与总街货两个数支撑，
    # 实测牛证单带 1,003.7 张 > 熊证单带 986.3 张，但牛证总街货 < 熊证总街货 —— 两者不能混为一谈。
    # v3.9 修正：源头给的重货带是 {"band":…, "count":…}，不是 {"oi":…}。读错键让
    # bull_heavy_oi/bear_heavy_oi 一直是 None → band_oi_note、「稀疏」矛盾复核、
    # 以及街货图上的重货带张数全都静默失效（11-02~11-09 每天如此）。
    def _heavy_oi(h: Any) -> Optional[float]:
        h = h or {}
        v = h.get("oi")
        if v is None:
            v = h.get("count")
        return _num(v)

    _bo, _so = _heavy_oi(cs.get("bull_heavy")), _heavy_oi(cs.get("bear_heavy"))
    struct["bull_heavy_oi"], struct["bear_heavy_oi"] = _bo, _so
    _bt = sum(v for _, v in (cs.get("bull") or []) if isinstance(v, (int, float)))
    _st = sum(v for _, v in (cs.get("bear") or []) if isinstance(v, (int, float)))
    struct["bull_total_oi"], struct["bear_total_oi"] = round(_bt, 1), round(_st, 1)
    struct["listed_bands_note"] = ("此處合計＝街貨圖展示的 10 檔合計，不是全场街貨；"
                                   "全场口径以網站披露的占比為準")
    _pcts = [float(x) for x in re.findall(r"([0-9.]+)\s*%", str(cs.get("ratio") or ""))]
    if len(_pcts) >= 2:
        struct["bull_share_pct"], struct["bear_share_pct"] = _pcts[0], _pcts[1]

    # v3.9：为「把牛熊街货叠加到恒指图上」准备的数据层（归一化档位 + 攻击目标候选）。
    # 攻击目标的定义：该侧**张数前三**的档位里，离现价最近的那一档——牛证在现价下方（下破可杀牛）、
    # 熊证在现价上方（上破可杀熊）。这不是预测，只是「哪一边更容易被当靶子打」的位置描述。
    def _bands_of(rows: Any) -> list:
        outb: list = []
        for r in (rows or []):
            k = v = None
            if isinstance(r, dict):
                k = r.get("band") or r.get("strike") or r.get("low")
                v = r.get("oi") if r.get("oi") is not None else r.get("count")
                k = str(k).split("-")[0] if k is not None else None
            elif isinstance(r, (list, tuple)) and len(r) >= 2:
                k, v = r[0], r[1]
            k2, v2 = _num(k), _num(v)
            if k2 and v2 is not None:
                low = int(k2) // 100 * 100
                outb.append({"band_low": low, "band": f"{low}-{low + 99}", "oi": float(v2)})
        return outb

    struct["bull_bands"], struct["bear_bands"] = _bands_of(cs.get("bull")), _bands_of(cs.get("bear"))

    def _nearest_target(bands: list, side: str) -> Optional[dict]:
        if not bands or spot is None:
            return None
        top = sorted(bands, key=lambda b: b["oi"], reverse=True)[:3]
        if side == "bear":
            cand = [b for b in top if b["band_low"] >= spot]
            pick = min(cand, key=lambda b: b["band_low"] - spot) if cand else max(top, key=lambda b: b["band_low"])
        else:
            cand = [b for b in top if b["band_low"] + 99 <= spot]
            pick = min(cand, key=lambda b: spot - b["band_low"]) if cand else min(top, key=lambda b: b["band_low"])
        if not pick:
            return None
        mid = pick["band_low"] + 50
        d = round(mid - spot, 1)
        return {"band": pick["band"], "oi": pick["oi"], "mid": mid, "dist_pts": d, "side": side,
                "why": (f"熊證張數前三的檔位中距現貨最近（{abs(d):,.0f} 點）→ 上破至此易殺熊"
                        if side == "bear" else
                        f"牛證張數前三的檔位中距現貨最近（{abs(d):,.0f} 點）→ 回落至此易殺牛")}

    struct["attack_bear"] = _nearest_target(struct["bear_bands"], "bear")
    struct["attack_bull"] = _nearest_target(struct["bull_bands"], "bull")
    if _bo and _so:
        struct["band_oi_note"] = (f"單帶街貨：牛 {struct['bull_heavy_band']}＝{_bo:,.1f} "
                                  f"{'≥' if _bo >= _so else '<'} 熊 {struct['bear_heavy_band']}＝{_so:,.1f}；"
                                  f"總街貨：牛 {_bt:,.1f} {'<' if _bt < _st else '≥'} 熊 {_st:,.1f}。"
                                  "「單帶不稀疏」與「總量较少」是两件事，措辞不要混用")
    if spot and bull_mid:
        struct["dist_to_bull_heavy_pts"] = round(spot - bull_mid, 1)
        if 0 <= spot - bull_mid <= 250:
            clues.append(f"現貨距牛證重貨帶 {bh} 僅 {spot - bull_mid:.0f} 點 → 一旦回落到該帶可能引發"
                         "「殺牛」加速下跌（高開低走 / 低開低走的放大因子）")
            risk += 1
    if spot and bear_mid:
        struct["dist_to_bear_heavy_pts"] = round(bear_mid - spot, 1)
        if 0 <= bear_mid - spot <= 250:
            clues.append(f"現貨距熊證重貨帶 {sh} 僅 {bear_mid - spot:.0f} 點 → 上破該帶可能引發"
                         "「殺熊」加速上行（低開高走 / 高開高走的放大因子）")
            risk += 1
    # 六日街货趋势（v3：sources 已统一为「舊→新」，最后一项＝最新交易日）
    # 旧快照（v2 及更早）没有 order 标注 → 顺序不确定，不据此判趋势，避免给出方向错误的线索
    h6 = cs.get("history") or {}
    ordered = str(h6.get("order") or "").startswith("舊")
    bull6 = [_num(v) for v in (h6.get("bull") or [])]
    bull6 = [v for v in bull6 if v is not None]
    bear6 = [_num(v) for v in (h6.get("bear") or [])]
    bear6 = [v for v in bear6 if v is not None]
    if not ordered and (bull6 or bear6):
        struct_note = "未知（快照未標注序列方向）"
    else:
        struct_note = None
    if len(bull6) >= 2 and len(bear6) >= 2 and struct_note is None:
        # v3.3（fix.txt #7）：不能用「首→尾」两点就写「递增」。
        # 实测牛证序列 7505→7035→7102→7819→7469→7709：首尾是增，但中间两次回落，
        # 写成「递增」会夸大拥挤程度。现在区分：嚴格遞增/嚴格遞減/整體增加（中間有回落）/整体减少/大致持平。
        def _trend6(seq: list[float]) -> tuple[str, float]:
            net = (seq[-1] / seq[0] - 1) * 100 if seq[0] else 0.0
            if all(seq[i] >= seq[i - 1] for i in range(1, len(seq))):
                return "嚴格遞增", net
            if all(seq[i] <= seq[i - 1] for i in range(1, len(seq))):
                return "嚴格遞減", net
            if net > 1:
                return f"整體增加（中間有回落，{net:+.1f}%）", net
            if net < -1:
                return f"整體減少（中間有反彈，{net:+.1f}%）", net
            return "大致持平", net
        struct["bull_6d_trend"], _bn = _trend6(bull6)
        struct["bear_6d_trend"], _rn = _trend6(bear6)
        struct["bull_6d_net_pct"], struct["bear_6d_net_pct"] = round(_bn, 1), round(_rn, 1)
        # 供逻辑判断用的布尔量（别再拿字符串做等值比较）
        struct["bull_6d_up"], struct["bear_6d_up"] = _bn > 1, _rn > 1
        struct["bull_6d_strict"], struct["bear_6d_strict"] = (struct["bull_6d_trend"] == "嚴格遞增",
                                                              struct["bear_6d_trend"] == "嚴格遞增")
        struct["bull_6d_from_to"] = [round(bull6[0], 1), round(bull6[-1], 1)]
        struct["bear_6d_from_to"] = [round(bear6[0], 1), round(bear6[-1], 1)]
        if struct["bear_6d_up"] and not struct["bull_6d_up"]:
            clues.append("六日街貨：熊證增加、牛證減少 → 悲观拥挤，上破熊證重貨帶易觸發軋空式反彈（低開高走催化）")
            risk += 1
        elif struct["bull_6d_up"] and not struct["bear_6d_up"]:
            clues.append("六日街貨：牛證增加、熊證減少 → 乐观拥挤，回落至牛證重貨帶易觸發多頭踩踏（高開低走催化）")
            risk += 1
    if struct_note:
        struct["bull_6d_trend"] = struct["bear_6d_trend"] = struct_note
    out["structure"] = struct

    # ---------- 4) 资金与情绪 ----------
    sbh = [h for h in ((data.get("southbound") or {}).get("history") or []) if h.get("total") is not None]
    flow: dict[str, Any] = {"south_5d_sum": None, "south_streak": None}
    if sbh:
        tots = [_num(h.get("total")) for h in sbh[-5:]]
        tots = [t for t in tots if t is not None]
        if tots:
            flow["south_5d_sum"] = round(sum(tots), 2)
        s0 = _sign(sbh[-1].get("total"))
        n = 0
        for h in reversed(sbh):
            if _sign(h["total"]) == s0 and s0:
                n += 1
            else:
                break
        flow["south_streak_days"], flow["south_streak_dir"] = n, ("流入" if s0 > 0 else "流出")
        # 连续天数受历史窗口限制（sources 只回传近 10 条），触及窗口上限时要标「≥」
        flow["south_streak_capped"] = (n >= len(sbh))
        streak_txt = f"{'≥' if flow['south_streak_capped'] else ''}{n} 日{flow['south_streak_dir']}"
        if s0 < 0 and n >= 3:
            clues.append(f"南向連續 {streak_txt}淨流出（5 日合計 {flow['south_5d_sum']:+.2f} 億）→ "
                         "承接力弱，反彈高度受限（高開低走概率上升）")
            risk += 1
        elif s0 > 0 and n >= 3:
            clues.append(f"南向連續 {streak_txt}淨流入（5 日合計 {flow['south_5d_sum']:+.2f} 億）→ "
                         "回落有承接（低開高走概率上升）")
            risk += 1
    if vix_f is not None and vix_f >= 5:
        clues.append(f"VIX 期貨 {vix_f:+.2f}%（升波）→ 波動放大，日內反抽/杀跌更容易走扩")
        risk += 1
    out["flow"] = flow

    # ---------- 5) 技术位置 ----------
    if len(hist) >= 6:
        closes = [_num(x.get("close")) for x in hist]
        closes = [c for c in closes if c is not None]
    else:
        closes = []
    if len(closes) >= 6:
        hs = [_num(x.get("high")) or _num(x.get("close")) for x in hist]
        ls = [_num(x.get("low")) or _num(x.get("close")) for x in hist]
        hs = [v for v in hs if v is not None]
        ls = [v for v in ls if v is not None]
        out["technicals"] = {"hsi_5d_change_pct": round((closes[-1] / closes[-6] - 1) * 100, 2),
                             "ma5": round(sum(closes[-5:]) / 5, 2),
                             "ma10": round(sum(closes[-10:]) / 10, 2) if len(closes) >= 10 else None,
                             # v3.9：日 K 扩到 30 根后，「最高/最低」必须写清窗口，
                             # 否则「近5日最高」会变成“近30日最高”（11-05 之前只有 12 根，误差小）
                             "recent_high_5d": max(hs[-5:]) if hs else None,
                             "recent_low_5d": min(ls[-5:]) if ls else None,
                             "window_bars": len(hs),
                             "recent_high": max(hs) if hs else None,
                             "recent_low": min(ls) if ls else None}
        ma5 = out["technicals"]["ma5"]
        if ma5 and spot:
            out["technicals"]["spot_vs_ma5_pct"] = round((spot / ma5 - 1) * 100, 2)

    # ---------- 4.6) 散户拥挤度：三个独立代理投票（v3.6）----------
    # 单一代理噪音大（牛熊证街货含发行商对冲、T+1；南向不是纯散户；杠反ETF份额才是散户申赎），
    # 所以要求≥2 票同向才定义「散户方向」，否则记中性、不下注。
    prox: dict[str, Any] = {"votes": {}, "watch": {}, "detail": [], "crowd": None,
                            "contrarian_side": None}
    # ① 牛熊證：优先用「网站自身披露的街货占比」，与模块 9 同一口径。
    #    上一版用 bands 求和（牛 6,290.7 vs 熊 5,069.2）而模块 9 用占比（43.2% vs 56.8%），
    #    两处数字不同 → 读者以为结论翻转（fix.txt 三.2）。
    _rs = str((data.get("cbbc_street") or {}).get("ratio") or "")
    if (data.get("cbbc_street") or {}).get("status") == "stale":
        # v4.8.7：源失效退回缓存值时，呢一票要喺度講明數據日（唔准睇落似當日值）
        _rs += f"（⚠️ 數據日 {(data.get('cbbc_street') or {}).get('date')}，源本期取唔到、用緊缓存值）"
    _pct = [float(x) for x in re.findall(r"([0-9.]+)\s*%", _rs)]
    _bt, _stt = struct.get("bull_total_oi"), struct.get("bear_total_oi")
    if len(_pct) >= 2:
        _bp, _sp = _pct[0], _pct[1]
        _v = "偏多" if _bp > _sp else ("偏空" if _sp > _bp else "中性")
        prox["votes"]["cbbc"] = _v
        _alt = (f"（附 bands 求和口径：牛 {_bt:,.1f} vs 熊 {_stt:,.1f}；两个口径定义不同，不是结论翻转）"
                if _bt and _stt else "")
        prox["detail"].append(f"① 牛熊證街貨占比（與模塊 9 同口径）：牛 {_bp:.1f}% vs 熊 {_sp:.1f}% → 散户{_v}"
                              f"{_alt}；含发行商对冲、T+1 披露，纯度有限")
    elif _bt and _stt:
        _v = "偏多" if _bt > _stt else "偏空"
        prox["votes"]["cbbc"] = _v
        prox["detail"].append(f"① 牛熊證街貨（bands 求和口径，网站占比缺失时的兜底）：牛 {_bt:,.1f} vs "
                              f"熊 {_stt:,.1f} → 散户{_v}；含发行商对冲、T+1，纯度有限")
    # ② 南向：明确这是「散户方向票」，不是「反向操作票」（fix.txt 三.3）
    if sbh:
        _sv = _num(sbh[-1].get("total"))
        if _sv is not None:
            _v2 = "偏多" if _sv > 0 else "偏空"
            prox["votes"]["south"] = _v2
            prox["detail"].append(f"② 南向（港股通）最新 {_sv:+.2f} 億、連續 "
                                  f"{flow.get('south_streak_days') or 0} 日{flow.get('south_streak_dir') or '—'}"
                                  f" → 散户方向{_v2}（此为方向票；反向操作方向见表内「反向方向」列）。"
                                  "研报口径提示：南向的反向价值集中在**买端**（大幅流入后表现差），"
                                  "卖端更接近顺向 → 这一票纯度中等，最终胜率以我们自己的样本为准")
    # ③ 杠反 ETF：份额差分未就绪前**只观察、不计入正式票**（fix.txt 三.4）
    li = data.get("li_etf") or {}
    lrows = li.get("rows") or []
    if lrows:
        lg = [r for r in lrows if r.get("side") == "long"]
        sh = [r for r in lrows if r.get("side") == "short"]

        def _mean_key(rows_, key):
            vals = [_num(r.get(key)) for r in rows_ if _num(r.get(key)) is not None]
            return (sum(vals) / len(vals)) if vals else None
        lc, sc = _mean_key(lg, "units_chg_pct"), _mean_key(sh, "units_chg_pct")
        basis = "units_chg_pct"
        formal = lc is not None or sc is not None
        if not formal:
            lc, sc = _mean_key(lg, "turnover_ratio_vs_5d"), _mean_key(sh, "turnover_ratio_vs_5d")
            basis = "turnover_ratio_vs_5d"
        if lc is not None or sc is not None:
            lc = lc if lc is not None else 0.0
            sc = sc if sc is not None else 0.0
            _v3 = "偏多" if lc > sc else ("偏空" if sc > lc else "中性")
            prox["li_detail"] = {"long_mean": round(lc, 3), "short_mean": round(sc, 3), "basis": basis,
                                 "n_long": len(lg), "n_short": len(sh), "formal": formal,
                                 "note": li.get("note") or ""}
            if formal:
                prox["votes"]["li_etf"] = _v3
                prox["detail"].append(f"③ 杠反 ETF **份額變化**：多方工具 {lc:+.2f}% vs 空方工具 {sc:+.2f}%"
                                      f"（{len(lg)} 多 / {len(sh)} 空）→ 散户{_v3}（正式票）")
            else:
                prox["watch"]["li_etf"] = _v3
                prox["detail"].append(f"③ 杠反 ETF（**观察，不计入正式票**）：成交額放量 多方 {lc:.2f}× vs "
                                      f"空方 {sc:.2f}×（{len(lg)} 多 / {len(sh)} 空，样本偏少）→ 方向提示{_v3}；"
                                      "份額差分就绪后才转为正式票（样本与口径都还在建立中，不说「纯度最高」这种话）")
    if prox["votes"]:
        from collections import Counter as _C2
        cnt = _C2(prox["votes"].values())
        top, n_top = cnt.most_common(1)[0]
        prox["crowd"] = top if n_top >= 2 else "中性"
        prox["n_votes"] = len(prox["votes"])
        prox["agree"] = n_top
        prox["vote_detail"] = prox["votes"]
        prox["counts"] = dict(cnt)
        prox["contrarian_side"] = ({"偏多": "偏空（反指：做空/避高开）", "偏空": "偏多（反指：做多/避低开）"}
                                   .get(prox["crowd"]))
        prox["label"] = (f"{prox['crowd']}（正式票 {prox['n_votes']} 票 = {prox['counts']}，"
                         f"最大同向 {n_top} 票，{'达到' if n_top >= 2 else '未达到'} ≥2 票门槛）")
    elif prox["watch"]:
        prox["crowd"] = "中性"
        prox["label"] = f"中性（无正式票，仅观察 {list(prox['watch'].items())}）"
    out["retail_proxies"] = prox

    # ---------- 5) 利率曲线（v3.4，fix.txt 一.1）：防止把 10Y>3M 说成「倒挂」 ----------
    yl = (data.get("rates_assets") or {}).get("yields") or {}
    y10, y5, y3m, y2 = _num(yl.get("y10")), _num(yl.get("y5")), _num(yl.get("y3m")), _num(yl.get("y2"))
    cur: dict[str, Any] = {"y10": y10, "y5": y5, "y3m": y3m, "y2": y2,
                           "spread_10y3m_bp": (round((y10 - y3m) * 100, 1)
                                               if y10 is not None and y3m is not None else None),
                           "spread_5y10y_bp": (round((y5 - y10) * 100, 1)
                                               if y5 is not None and y10 is not None else None),
                           "spread_2y10y_bp": None,
                           "can_judge_2s10s": y2 is not None,
                           "curve_state": "數據不足（關鍵期限缺失）"}
    if cur["spread_10y3m_bp"] is not None:
        if cur["spread_10y3m_bp"] > 0:
            cur["curve_state"] = (f"10Y-3M = {cur['spread_10y3m_bp']:+.1f}bp，**正斜率（未倒挂）**；"
                                  "正文不得寫「長短利差倒挂」"
                                  + ("；2Y 缺失 → 2s10s 無法判斷" if y2 is None else ""))
            clues.append(f"利率曲線：10Y-3M {cur['spread_10y3m_bp']:+.1f}bp 為正 → 無「倒挂」一说"
                         + ("（2Y 暫缺，2s10s 不判）" if y2 is None else ""))
        else:
            cur["curve_state"] = f"10Y-3M = {cur['spread_10y3m_bp']:+.1f}bp，曲線倒挂"
    if y2 is not None and y10 is not None:
        cur["spread_2y10y_bp"] = round((y10 - y2) * 100, 1)
    out["rates_curve"] = cur

    # ---------- 6) 支持/阻力阶梯（v3.4，fix.txt 一.5/六）：按距离排序，模块 10 必须照这个顺序写 ----------
    _spot = struct.get("spot") or (closes[-1] if closes else None)
    _tech = out.get("technicals") or {}          # 数据不足时 technicals 可能不存在，别 KeyError
    cands: list[tuple[float, str]] = []
    for lvl, lab in [(_num(_tech.get("ma5")), "MA5"), (_num(_tech.get("ma10")), "MA10"),
                     (_num(box.get("box_high")), "開盤箱体上沿"), (_num(box.get("box_low")), "開盤箱体下沿"),
                     (_num(struct.get("bull_heavy_mid")), f"牛證重貨帶({struct.get('bull_heavy_band')})"),
                     (_num(struct.get("bear_heavy_mid")), f"熊證重貨帶({struct.get('bear_heavy_band')})"),
                     # v3.9：把「攻击目标」档位（该侧张数前三中离现价最近的一档）也纳入阶梯，
                     # 这样模块 10 的支持/阻力与叠加图上的标注是同一批位置，不会各说各话。
                     (_num((struct.get("attack_bull") or {}).get("mid")),
                      f"牛證攻擊目標({(struct.get('attack_bull') or {}).get('band')})"),
                     (_num((struct.get("attack_bear") or {}).get("mid")),
                      f"熊證攻擊目標({(struct.get('attack_bear') or {}).get('band')})")]:
        if lvl:
            cands.append((lvl, lab))
    if len(hist) >= 5:
        _hi = _num(max((b.get("high") or 0) for b in hist[-5:]))
        _lo = _num(min((b.get("low") or 0) for b in hist[-5:]))
        if _hi:
            cands.append((_hi, "近5日最高"))
        if _lo:
            cands.append((_lo, "近5日最低"))
    ladder: dict[str, Any] = {"resistances": [], "supports": []}
    if _spot and cands:
        seen: set[float] = set()
        for lvl, lab in sorted(cands, key=lambda x: abs(x[0] - _spot)):
            if lvl in seen:
                continue
            seen.add(lvl)
            row = {"level": round(lvl, 2), "label": lab, "dist_pts": round(lvl - _spot, 1),
                   "dist_pct": round((lvl / _spot - 1) * 100, 2)}
            (ladder["resistances"] if lvl >= _spot else ladder["supports"]).append(row)
        ladder["resistances"] = sorted(ladder["resistances"], key=lambda r: r["level"])[:4]
        ladder["supports"] = sorted(ladder["supports"], key=lambda r: -r["level"])[:4]
        ladder["spot"] = round(_spot, 2)
    out["ladder"] = ladder

    out["reversal_risk_score"] = risk          # 0-4：背离/结构/资金共振程度
    out["reversal_clues"] = clues
    return out


def path_grid(dv: dict) -> str:
    """四条开盘路径的「程序侧证据」骨架：开盘方向票 + 日内持续性证据，概率留给模型填。

    这一张表是为了修掉「只给多空两情景、缺高开低走/低开高走」的问题：
    开盘方向与日内走向是两组不同证据，程序先把它们分开摆出来，模型只做取舍与措辞。
    """
    ob = dv.get("open_bias") or {}
    st = dv.get("structure") or {}
    fl = dv.get("flow") or {}

    def vote(v, want_up):
        return v is not None and ((v > 0) if want_up else (v < 0))

    _EL = dv.get("ext_label") or "盤後"
    open_items = [("夜期隱含跳空", ob.get("implied_gap_pts")), ("A50期貨", ob.get("a50_pct")),
                  ("納指期貨", ob.get("nq_pct")), ("標普期貨", ob.get("es_pct")),
                  (f"ADR {_EL}均值折溢價", ob.get("adr_discount_ah_mean")),
                  (f"KWEB {_EL}", ob.get("kweb_ah_pct")), (f"FXI {_EL}", ob.get("fxi_ah_pct"))]
    up_open = [f"{n} {v:+.2f}" for n, v in open_items if v is not None and vote(v, True)]
    dn_open = [f"{n} {v:+.2f}" for n, v in open_items if v is not None and vote(v, False)]

    up_day, dn_day = [], []
    _tr = lambda key: st.get(key)  # noqa: E731
    # v3.3 硬错误修正（fix.txt #1，会反转交易含义）：上一版在「距离较远」的分支里
    # 直接把带子说成在现货的另一侧（实测：牛证带 22500-22599 在 23294 下方 745 点，
    # 却写成「已在現貨上方 745 點」；熊证带 23800-23899 在上方 555 点，却写成「已在現貨下方」）。
    # 现在按符号判定在哪一侧，按距离判定是否构成触发位。
    db = st.get("dist_to_bear_heavy_pts")     # 正 = 熊证带在现货上方
    du = st.get("dist_to_bull_heavy_pts")     # 正 = 牛证带在现货下方
    neutral: list[str] = []                   # v3.4（fix.txt 一.8）：不构成触发位的带子只做背景，不计入上行/下行票
    if db is not None:
        if db > 0:
            if db <= 250:
                up_day.append(f"熊證重貨帶在現貨上方 {db:.0f} 點（上破可觸發殺熊）")
            else:
                neutral.append(f"熊證重貨帶在現貨上方 {db:.0f} 點（距離較遠，**不計入走向票**）")
        else:
            neutral.append(f"熊證重貨帶已在現貨下方 {abs(db):.0f} 點（殺熊已兌現，**不計入走向票**）")
    if du is not None:
        if du > 0:
            if du <= 250:
                dn_day.append(f"牛證重貨帶在現貨下方 {du:.0f} 點（回落可觸發殺牛）")
            else:
                neutral.append(f"牛證重貨帶在現貨下方 {du:.0f} 點（距離較遠，**不計入走向票**）")
        else:
            neutral.append(f"牛證重貨帶已在現貨上方 {abs(du):.0f} 點（**不計入走向票**）")
    if (st.get("bear_6d_up") and not st.get("bull_6d_up")) or (st.get("bull_6d_up") and not st.get("bear_6d_up")):
        neutral.append(f"街貨擁擠方向：牛證{st.get('bull_6d_trend')}、熊證{st.get('bear_6d_trend')}"
                       "（背景信息，只有当价格进入重货带 ±250 点内才会兑现）")
    _cap = "≥" if fl.get("south_streak_capped") else ""
    if (fl.get("south_streak_dir") == "流入" and (fl.get("south_streak_days") or 0) >= 3):
        up_day.append(f"南向連續 {_cap}{fl['south_streak_days']} 日流入")
    if (fl.get("south_streak_dir") == "流出" and (fl.get("south_streak_days") or 0) >= 3):
        dn_day.append(f"南向連續 {_cap}{fl['south_streak_days']} 日流出")
    ext_lbl = "盤前" if ob.get("ext_is_pre_market") else "盤後"
    if (ob.get("us_megacap_ah_pct_mean") or 0) > 0:
        up_day.append(f"七巨頭{ext_lbl}均值轉漲")
    elif (ob.get("us_megacap_ah_pct_mean") or 0) < 0:
        dn_day.append(f"七巨頭{ext_lbl}均值續跌")
    if (ob.get("vix_fut_pct") or 0) >= 5:
        dn_day.append(f"VIX 期貨 {ob['vix_fut_pct']:+.1f}%（升波，殺跌易走擴）")

    def cell(lst):
        return "、".join(lst) if lst else "無支持證據"

    bx = dv.get("box") or {}
    osc = []
    if bx.get("open_votes", {}).get("balance", 9) <= 1:
        osc.append(f"開盤方向票多{bx['open_votes']['up']}/空{bx['open_votes']['down']}，接近平衡")
    if bx.get("implied_gap_vs_avg_range") is not None and bx["implied_gap_vs_avg_range"] < 0.5:
        osc.append(f"隱含跳空≈近5日平均振幅的 {bx['implied_gap_vs_avg_range']:.2f} 倍（<0.5）")
    if bx.get("range_shrinking"):
        osc.append(f"昨日振幅 {bx['last_range_pts']:.0f} 點 < 近5日均值 {bx['avg_range_5d_pts']:.0f} 點")
    if bx.get("turnover_shrinking"):
        osc.append(f"恒指成交 {bx['last_turnover_yi_hkd']} 億＝近5日均量 {bx['turnover_ratio_vs_5d']} 倍（縮量）")
    if bx.get("avg_range_5d_pts"):
        osc.append(f"近5日平均振幅 {bx['avg_range_5d_pts']:.0f} 點（約為箱體可用寬度）")

    rows = ["| 路徑 | 開盤方向證據（程序側） | 日內走向證據（程序側） | 概率傾向（模型填） |",
            "|---|---|---|---|"]
    rows.append(f"| 高開高走 | 多頭開盤票 {len(up_open)}：{cell(up_open)} | 上行日內票 {len(up_day)}：{cell(up_day)} | __ |")
    rows.append(f"| **高開低走（反轉）** | 多頭開盤票 {len(up_open)}：{cell(up_open)} | 下行日內票 {len(dn_day)}：{cell(dn_day)} | __ |")
    rows.append(f"| **低開高走（反轉）** | 空頭開盤票 {len(dn_open)}：{cell(dn_open)} | 上行日內票 {len(up_day)}：{cell(up_day)} | __ |")
    rows.append(f"| 低開低走 | 空頭開盤票 {len(dn_open)}：{cell(dn_open)} | 下行日內票 {len(dn_day)}：{cell(dn_day)} | __ |")
    rows.append(f"| **區間震盪（箱體拉鋸／平開）** | 無明確開盤指向：{cell(osc)} | "
                f"雙向皆無持續動力（上行票 {len(up_day)} vs 下行票 {len(dn_day)}） | __ |")
    if neutral:
        rows.append(f"| 中性/背景（**不計入走向票**） | {cell(neutral)} | —（不构成触发位，只是结构背景） | __ |")
    return ("\n".join(rows)
            + f"\n\n> 反轉共振計分 {dv.get('reversal_risk_score', 0)}/4；"
              f"震盪共振計分 {bx.get('oscillation_score', 0)}/4（"
              f"開盤票差 {bx.get('open_votes', {}).get('balance', '—')}、"
              f"昨日振幅/近5日均值 {bx.get('range_vs_avg5_pct', '—')}%、"
              f"量能/近5日 {bx.get('turnover_ratio_vs_5d', '—')} 倍）。"
              "五條路徑的概率之和應≈100%；反轉＝高開低走 或 低開高走；"
              "區間震盪要寫出箱體上下沿（可用「参考收盤 ± 近5日平均振幅的一半」交叉校验模块 10 的支持阻力位）。")


def markdown_table(derived: dict) -> str:
    # v3.2：派生层失败时（collect_all 会兜底成 {"error": ...}）不能连累渲染
    if derived.get("error"):
        return (f"> ⚠️ 程序側派生指標計算失敗：{derived['error']}\n\n"
                "請在模組 10/11 標註「程序未給出派生證據」，按原始表格自行判讀；"
                "五條路徑的概率仍需給出，但要說明缺少程序證據、可信度較低。")
    ob = derived.get("open_bias") or {}
    st = derived.get("structure") or {}
    fl = derived.get("flow") or {}
    tc = derived.get("technicals") or {}
    rows = ["| 派生指標（程式計算，模型不得重算） | 數值 |", "|---|---|"]

    def add(label, v, fmt="{:+.2f}"):
        if v is None:
            rows.append(f"| {label} | 暫缺 |")
        else:
            rows.append(f"| {label} | {fmt.format(v) if isinstance(v, (int, float)) else v} |")

    add("七巨頭常規盤漲跌幅均值 %", ob.get("us_megacap_close_pct_mean"))
    add(("七巨頭盤前漲跌幅均值 %（注意：非盤後）" if ob.get("ext_is_pre_market")
         else "七巨頭盤後漲跌幅均值 %"), ob.get("us_megacap_ah_pct_mean"))
    _EL = derived.get("ext_label") or "盤後"
    add("ADR 正式盤折溢價均值 %", ob.get("adr_discount_mean"))
    add(f"ADR {_EL}折溢價均值 %（覆蓋 {ob.get('adr_ah_coverage')}/有{_EL}之 ADR）", ob.get("adr_discount_ah_mean"))
    if ob.get("adr_discount_mean_common") is not None:
        add(f"　同口径比較（{ob.get('adr_common_n')} 只同時有兩段報價）：常規盤 vs {_EL}",
            f"{ob['adr_discount_mean_common']:+.2f}% vs {(ob.get('adr_discount_ah_mean') or 0):+.2f}%"
            + (f"（{(ob.get('adr_common_delta')):+.2f}pp）" if ob.get("adr_common_delta") is not None else ""),
            "{}")
    add(f"KWEB {_EL} %", ob.get("kweb_ah_pct"))
    add(f"FXI {_EL} %", ob.get("fxi_ah_pct"))
    add("標普期貨 %", ob.get("es_pct"))
    add("納指期貨 %", ob.get("nq_pct"))
    add("A50 期貨 %", ob.get("a50_pct"))
    add("VIX 期貨 %", ob.get("vix_fut_pct"))
    add("恒指参考收盤（上一交易日）", ob.get("hk_reference_close"), "{:,.2f}")
    add("隱含跳空指向（夜期−參考收盤，點）", ob.get("implied_gap_pts"), "{:+.1f}")
    if ob.get("implied_gap_note"):
        rows.append(f"| 指向口徑 | {ob['implied_gap_note']} |")
    add("夜期基差（點）", st.get("basis"), "{:+.1f}")
    add("上一交易日收盤在當日區間位置（0=日低,1=日高）", derived.get("last_day_close_position"), "{:.2f}")
    ldp = derived.get("last_day_path") or {}
    if ldp:
        add(f"上一交易日自身路徑（{ldp.get('date')}）", ldp.get("path"), "{}")
        add("　其開盤跳空 / 收盤較開盤（點）",
            f"{ldp.get('gap_pts'):+.0f} / {ldp.get('close_minus_open_pts'):+.0f}", "{}")
    add("牛證重貨帶相對現貨（點；正=帶在現貨下方，回落可殺牛）", st.get("dist_to_bull_heavy_pts"), "{:+.0f}")
    add("熊證重貨帶相對現貨（點；正=帶在現貨上方，上破可殺熊）", st.get("dist_to_bear_heavy_pts"), "{:+.0f}")
    for _k, _lbl in (("attack_bull", "牛證攻擊目標（張數前三中離現貨最近的一檔）"),
                     ("attack_bear", "熊證攻擊目標（張數前三中離現貨最近的一檔）")):
        _a = st.get(_k) or {}
        if _a:
            add(_lbl, f"{_a.get('band')}｜{_a.get('oi'):,.1f} 張｜距現貨 {_a.get('dist_pts'):+,.0f} 點", "{}")
    if st.get("bull_share_pct") is not None:
        add("牛熊街貨占比（網站披露，全场口径）",
            f"牛 {st.get('bull_share_pct'):.1f}% : 熊 {st.get('bear_share_pct'):.1f}%", "{}")
    add("牛證六日街貨趨勢", st.get("bull_6d_trend"), "{}")
    add("熊證六日街貨趨勢", st.get("bear_6d_trend"), "{}")
    if st.get("band_oi_note"):
        add("　單帶 vs 總街貨（勿混用）", st.get("band_oi_note"), "{}")
    rc = derived.get("rates_curve") or {}
    add("美債 10Y−3M（bp）", rc.get("spread_10y3m_bp"), "{:+.1f}")
    add("美債 5Y−10Y（bp）", rc.get("spread_5y10y_bp"), "{:+.1f}")
    add("美債 2Y（有無）", ("有" if rc.get("can_judge_2s10s") else "暫缺（無法判斷 2s10s）"), "{}")
    add("曲線狀態（程序判定）", rc.get("curve_state"), "{}")
    ld = derived.get("ladder") or {}
    if ld.get("resistances"):
        add("阻力階梯（由近到遠）", "、".join(f"{r['level']:,.0f}（{r['label']}，{r['dist_pts']:+.0f} 點）"
                                            for r in ld["resistances"]), "{}")
    if ld.get("supports"):
        add("支持階梯（由近到遠）", "、".join(f"{s['level']:,.0f}（{s['label']}，{s['dist_pts']:+.0f} 點）"
                                            for s in ld["supports"]), "{}")
    add("南向 5 日合計（億）", fl.get("south_5d_sum"))
    add("南向連續天數/方向", (f"{'≥' if fl.get('south_streak_capped') else ''}{fl.get('south_streak_days')} "
                              f"日{fl.get('south_streak_dir')}" if fl.get("south_streak_days") else None), "{}")
    add("恒指 5 日漲跌幅 %", tc.get("hsi_5d_change_pct"))
    add("現價 vs MA5 %", tc.get("spot_vs_ma5_pct"))
    bx = derived.get("box") or {}
    ov = bx.get("open_votes") or {}
    add("近5日平均振幅（點）", bx.get("avg_range_5d_pts"), "{:,.0f}")
    add("昨日振幅（點）/ 較均值 %",
        (f"{bx['last_range_pts']:,.0f} / {bx['range_vs_avg5_pct']:+.1f}"
         if bx.get("last_range_pts") is not None and bx.get("range_vs_avg5_pct") is not None else None), "{}")
    add("恒指成交額（億港元）：昨日 / 近5日均",
        (f"{bx['last_turnover_yi_hkd']:,.0f} / {bx['avg_turnover_5d_yi_hkd']:,.0f}"
         if bx.get("last_turnover_yi_hkd") is not None else None), "{}")
    add("量能比（昨日/近5日均）", bx.get("turnover_ratio_vs_5d"), "{:.2f}")
    add("隱含跳空 ÷ 近5日平均振幅", bx.get("implied_gap_vs_avg_range"), "{:.2f}")
    add("開盤方向票（多/空，差值）",
        (f"{ov.get('up')}/{ov.get('down')}，差 {ov.get('balance')}" if ov else None), "{}")
    add("反轉共振計分（0-4）", derived.get("reversal_risk_score"), "{}")
    add("震盪共振計分（0-4）", bx.get("oscillation_score"), "{}")
    if bx.get("box_low") and bx.get("box_high"):
        add("開盤箱体（程序口徑：参考收盤±0.5×近5日均振幅）", f"{bx['box_low']:,.0f}–{bx['box_high']:,.0f}", "{}")
    _leg = ["", "**口徑與閾值（可复核）**",
            "- `開盤方向票`：A50 / ES / NQ / ADR延展时段均值 / KWEB / FXI 六个指标各自按符号投票；`差值`＝|多票−空票|，差值 ≤1 记 1 分（震荡计分）。",
            "- `隱含跳空`：仅在 `timing.is_pre_open=true` 时计算（夜期−港股参考收盤）；否则一律「暫缺」——非盘前窗时期货与现货同为当日数据，其差只是**期现基差**，不是开盘指向。",
            "- `隱含跳空 ÷ 近5日平均振幅` < 0.5 记 1 分（跳空不足以形成单边）。",
            "- `昨日振幅 < 近5日均值`（波动收缩）记 1 分；`恒指成交額 < 0.9×近5日均量`（缩量）记 1 分。两者构成震荡计分的其余两票。",
            "- `反轉共振計分`：①七巨头常规盘与延展时段方向相反 ②上一交易日收在区间极端位置（≤0.15 或 ≥0.85）③**牛/熊证重货带落在现货 ±250 点内**（这是「可触发距离」的明确阈值；超出 250 点只作背景、不计分也不计走向票）④南向连续 ≥3 日净流出或流入。每条 1 分。",
            "- `prob` 的口径：＝`path_probs[intraday]`，即**基准情景那条路径**的概率；要表达「低开/高开的总概率」请另外把两条相加写出来（例：低開高走 0.25 + 低開低走 0.40 = 0.65）。",
            "- 利率曲线只有**当期水平**（没有前值序列）→ 不得写「陡峭化/平坦化」这类变化判断，只能写正斜率/倒挂与利差水平；2Y 缺失时 2s10s 不判。",
            "- 非 `pre_open` 时窗：**任何路径的触发/失效条件都不得引用夜期基差**（那时夜期与现货同为当日数据，差值只是基差）；引用为「暫缺」的指标（如隱含跳空）也不得写进触发条件。",
            "- 震盪計分 0 ＝ 缺乏箱体拉锯证据（日内容易走单边），**不等于趋势一定延续**；反轉分高时提示方向可能反覆（例如低開後低開高走）。",
            "- 路径判定口径（回填也用同一口径）：`|開盤−前收| ≤30 點`＝平開/區間震盪；`|收盤−開盤| ≤30 點`＝日內無方向（區間震盪）；`>120 點` 才记明显单边。",
            "- 散戶方向代理投票（≥2 张**正式票**同向才算方向，否则中性不下注）：①牛熊證街貨**占比**（与模块 9 同口径；注意它与「重货带 bands 求和」是两个不同口径，数字不同不是结论翻转）②南向港股通（纯度中等，研报称反向价值集中在买端）③杠反 ETF（**份额差分就绪前只观察、不计入正式票**）。表内「反向操作方向」列才是反指要做的那一边，别把方向票当操作信号。",
            ]
    # v3.6：散户拥挤度三代理（放进派生表，模型只需引用，不必自己凑代理变量）
    rp = derived.get("retail_proxies") or {}
    if rp.get("votes") or rp.get("watch"):
        add("散戶方向代理投票（≥2 票同向才算方向）", rp.get("label") or rp.get("crowd"), "{}")
        add("　反向操作方向（记录反指用）", rp.get("contrarian_side") or "中性（不下注，只记录）", "{}")
        if rp.get("li_detail"):
            _l = rp["li_detail"]
            add("　杠反 ETF 明细（份額差分就绪前仅作观察）",
                f"口径={_l.get('basis')}；多方均值 {_l.get('long_mean')} vs 空方均值 {_l.get('short_mean')}"
                f"（{_l.get('n_long')} 只多 / {_l.get('n_short')} 只空）；"
                f"{'计入正式票' if _l.get('formal') else '本期不计入正式票'}"
                + (f"；{_l.get('note')}" if _l.get("note") else ""), "{}")
    md = "\n".join(rows)
    if rp.get("detail"):
        md += "\n\n**散戶擁擠度三代理（程序判讀）：**\n\n" + "\n".join(f"- {d}" for d in rp["detail"])
    clues = derived.get("reversal_clues") or []
    if clues:
        md += "\n\n**反轉/延續線索（程式按閾值生成）：**\n\n" + "\n".join(f"- {c}" for c in clues)
    md += "\n" + "\n".join(_leg)
    md += "\n\n**五條開盤路徑 + 中性背景的證據骨架（程序側，概率由模型填）：**\n\n" + path_grid(derived)
    return md
