# -*- coding: utf-8 -*-
"""预测落库与回填统计：让「每日开盘预测」变成可评估的系统。

模型在模块 11 末尾输出结构化一行（见 prompt.MODULES_GUIDE）：

  【預測】direction=高開; gap_range=-120~-40; base_low=22850; base_high=23100; prob=0.55; key_signal=night_futures

流程：
1. 当天：extract_prediction() 解析该行 → 存入 state["predictions"]（保留最近 60 条）。
2. 以后：用恒指日 K（预测日当天的 open 与上一交易日 close）回填 → 判定方向命中、
   跳空区间命中、全日区间命中；已回填的记录不再重复处理。
3. review_markdown() 生成「近 N 次命中率」表格，渲染到简报里。

口径说明：
- 实际跳空 gap = 预测日 open - 上一交易日 close（恒指，单位：点）。
- direction 命中：预测 高開/低開 与实际 gap 符号一致；平開 认为 |gap|<=30 点即命中；
  區間震盪 认为 |gap|<=120 点即命中（可按需调整 DIR_FLAT_PT / DIR_RANGE_PT）。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

log = logging.getLogger("briefing.predict")

DIR_FLAT_PT = 30.0      # |gap| <= 此值视为「平開」
DIR_RANGE_PT = 120.0    # |gap| <= 此值视为「區間震盪」命中

_LINE = re.compile(r"【預測】(.+)")
_PAIR = re.compile(r"([a-zA-Z_]+)\s*=\s*([^;；]+)")


def _to_num(s: Any) -> Optional[float]:
    try:
        return float(str(s).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def extract_prediction(content: str, briefing_date: str, ref_close: Optional[float]) -> Optional[dict]:
    """从模型正文解析结构化预测行；解析失败返回 None（不影响简报发布）。"""
    m = _LINE.search(content or "")
    kv: dict[str, str] = {}
    if m:
        for k, v in _PAIR.findall(m.group(1)):
            kv[k.strip()] = v.strip()
    else:
        # v3.3（fix.txt 四.4）：也接受 JSON 形式。用「行内第一个 { 到最后一个 }」截取，
        # 不用正则贪婪匹配（带嵌套对象时正则会提前在内层 } 收尾 → json.loads 失败）。
        jm = None
        for ln in (content or "").splitlines():
            if '"direction"' in ln and "{" in ln and "}" in ln:
                jm = ln[ln.find("{"): ln.rfind("}") + 1]
                break
        if jm is None:
            log.warning("未找到【預測】結構化行或 JSON 預測块，本期不落庫")
            return None
        try:
            obj = json.loads(jm)
        except NameError:   # 本模块此前不 import json（v3.3 才发现）
            log.exception("predict 模块缺少 import json")
            return None
        except Exception as e:  # noqa: BLE001
            log.warning("JSON 預測块解析失败：%s | %s", type(e).__name__, jm[:120])
            return None
        for k, v in obj.items():
            if isinstance(v, (int, float)):
                kv[k] = str(v)
            elif isinstance(v, str):
                kv[k] = v
            elif isinstance(v, (list, tuple)) and len(v) == 2:      # gap_range: [-350, -150]
                kv[k] = f"{v[0]}~{v[1]}"
            elif isinstance(v, dict):                               # path_probs: {...}
                kv[k] = ",".join(f"{a}:{b}" for a, b in v.items())
    direction = (kv.get("direction") or "").strip()
    if direction not in ("高開", "低開", "平開", "區間震盪", "低开", "高开", "平开"):
        log.warning("【預測】direction 非法：%r", direction)
        return None
    direction = {"低开": "低開", "高开": "高開", "平开": "平開"}.get(direction, direction)
    # 五路径概率（v3.3）：用于复核 reversal_prob / osc_prob 是否自洽
    _PATHS = ("高開高走", "高開低走", "低開高走", "低開低走", "區間震盪")
    pp: dict[str, float] = {}
    for seg in (kv.get("path_probs") or "").split(","):
        if ":" in seg:
            k2, v2 = seg.split(":", 1)
            k2 = k2.strip().replace("高開低走（反轉）", "高開低走").replace("低開高走（反轉）", "低開高走")
            k2 = {"高开高走": "高開高走", "高开低走": "高開低走", "低开高走": "低開高走",
                  "低开低走": "低開低走", "区间震荡": "區間震盪"}.get(k2, k2)
            fv = _to_num(v2)
            if fv is not None and k2 in _PATHS:
                pp[k2] = fv / 100.0 if fv > 1.5 else fv      # 允许模型写百分数
    gap_low = gap_high = None
    gr = (kv.get("gap_range") or "").strip()
    # v3.8：允许正负号（模型写 gap_range=+80~+220 时，老正则 ^-?\d+ 直接不匹配 → 缺口回填丢失）
    mg = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*[~～\-–—至]\s*([+-]?\d+(?:\.\d+)?)$", gr.replace(",", "").replace(" ", ""))
    if mg:
        a, b = _to_num(mg.group(1)), _to_num(mg.group(2))
        gap_low, gap_high = (a, b) if a is not None and b is not None and a <= b else (b, a)
    elif _to_num(gr) is not None:
        gap_low = gap_high = _to_num(gr)
    intraday = (kv.get("intraday") or "").strip()
    intraday = {"高开高走": "高開高走", "高开低走": "高開低走", "低开高走": "低開高走",
                "低开低走": "低開低走", "区间震荡": "區間震盪", "区间振荡": "區間震盪"}.get(intraday, intraday)
    if intraday not in ("高開高走", "高開低走", "低開高走", "低開低走", "區間震盪"):
        intraday = None          # 老版本模型没输出该字段时留空，不影响其余回填
    return {
        "date": briefing_date,
        "direction": direction,
        "intraday": intraday,        # v3.8：规范键（此前只有 intraday_path，导致 Discord 路径行/自洽复核读不到）
        "intraday_path": intraday,   # 兼容旧记录与附录
        "reversal_prob": _to_num(kv.get("reversal_prob")),
        "osc_prob": _to_num(kv.get("osc_prob")),
        "gap_low": gap_low, "gap_high": gap_high,
        "base_low": _to_num(kv.get("base_low")), "base_high": _to_num(kv.get("base_high")),
        "path_probs": pp or None,
        "prob": _to_num(kv.get("prob")),
        "key_signal": kv.get("key_signal"),
        "ref_close": ref_close,
        "evaluated": False,
    }


def repair_prediction(pr: dict) -> list:
    """补齐模型漏写的派生字段，并返回「仍然缺的关键字段」列表。

    线上实测（11-05，run 41941657913）模型把预测行写成
    `direction=高開; ~550; intraday=高開低走; path_probs=…; ; ; ; ; ; key_signal=…`：
    base_low/base_high/prob/reversal_prob/osc_prob 全空，gap_range 也只剩一个 `~550`。
    能程序推出来的就别等模型填：prob＝path_probs[intraday]、reversal_prob＝高開低走+低開高走、
    osc_prob＝區間震盪。推不出来的（缺口区间、全日区间）返回给调用方去「追问一次」。
    """
    pp = pr.get("path_probs") or {}
    filled: list = []
    if pr.get("intraday") and pp.get(pr["intraday"]) is not None and pr.get("prob") is None:
        pr["prob"] = pp[pr["intraday"]]
        filled.append(f"prob={pr['prob']}（取自 path_probs[{pr['intraday']}]）")
    if pp and pr.get("reversal_prob") is None:
        rv = (pp.get("高開低走") or 0) + (pp.get("低開高走") or 0)
        if rv:
            pr["reversal_prob"] = round(float(rv), 3)
            filled.append(f"reversal_prob={pr['reversal_prob']}（高開低走+低開高走）")
    if pp and pr.get("osc_prob") is None and pp.get("區間震盪") is not None:
        pr["osc_prob"] = pp["區間震盪"]
        filled.append(f"osc_prob={pr['osc_prob']}（＝區間震盪概率）")
    pr["filled_by_program"] = filled
    missing: list = []
    if pr.get("gap_low") is None or pr.get("gap_high") is None:
        missing.append("gap_range")
    if pr.get("base_low") is None or pr.get("base_high") is None:
        missing.append("base_low/base_high")
    if not pr.get("intraday"):
        missing.append("intraday")
    if not pp:
        missing.append("path_probs")
    pr["missing_required"] = missing
    return missing


def _fmt(v: Any) -> str:
    """数字格式化：整数不带小数点，概率保留 2 位小数（避免 0.30000000000000004）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return ("%.2f" % f).rstrip("0").rstrip(".")


def render_line(pr: dict) -> str:
    """v3.9.4：把（程序补齐 + 追问合并后的）预测字典还原成**规范**的【預測】行。

    线上实测（run 42780756927，11-10）：模型第一次写的行残缺
    （`direction=高開; ~+200; intraday=…; path_probs=…; ; ; ; ; key_signal=…`），追问后
    程序拿到完整值并落库，附录统计用的是完整值，但**正文里显示的还是那条残缺行** → 读者看到
    「~+200 / 空字段」而附录写 +80~+150，两处口径打架。这里给出可回写正文的规范行。
    """
    pp = pr.get("path_probs") or {}
    seg = ["direction=%s" % (pr.get("direction") or "")]
    if pr.get("gap_low") is not None and pr.get("gap_high") is not None:
        seg.append("gap_range=%s~%s" % (_fmt(pr["gap_low"]), _fmt(pr["gap_high"])))
    elif pr.get("gap_low") is not None:
        seg.append("gap_range=%s" % _fmt(pr["gap_low"]))
    if pr.get("intraday"):
        seg.append("intraday=%s" % pr["intraday"])
    if pp:
        seg.append("path_probs=" + ",".join("%s:%s" % (k, _fmt(v)) for k, v in pp.items()))
    for k in ("reversal_prob", "osc_prob", "base_low", "base_high", "prob"):
        if pr.get(k) is not None:
            seg.append("%s=%s" % (k, _fmt(pr[k])))
    if pr.get("key_signal"):
        seg.append("key_signal=%s" % pr["key_signal"])
    miss = pr.get("missing_required") or []
    line = "【預測】" + "; ".join(seg)
    if miss:
        # 用 `;` 分隔而不是空格：解析器的字段正则是 `k=v[^;；]+`，
        # 不带分号会把这段说明并进上一个字段值里（key_signal 就会带上尾巴）。
        line += "; （程式未能推得：" + "、".join(miss) + "）"
    return line


def normalize_line_in_content(content: str, pr: dict) -> "tuple[str, bool]":
    """把正文里的【預測】行替换成落库口径的规范行（找不到就在末尾补一行）。

    返回 (新正文, 是否改动)。这样正文、附录统计、data.json 三处口径必然一致。
    """
    if not content:
        return content, False
    new = render_line(pr)
    m = re.search(r"【預測】[^\n]*", content)
    if not m:
        return (content.rstrip() + "\n\n" + new + "\n"), True
    if m.group(0).strip() == new.strip():
        return content, False
    return content[:m.start()] + new + content[m.end():], True


def consistency_notes(p: dict) -> list[str]:
    """v3.3：模型给出的路径概率之间必须自洽（fix.txt #2/#3）。返回可直接写进校验提示的中文说明。"""
    notes: list[str] = []
    pp = p.get("path_probs") or {}
    if pp:
        tot = sum(pp.values())
        if abs(tot - 1.0) > 0.12:
            notes.append(f"五條路徑概率之和 {tot:.2f}（应≈1.00）→ 概率分配不自洽，请核对模块 11 的表格")
        rev = pp.get("高開低走", 0.0) + pp.get("低開高走", 0.0)
        if p.get("reversal_prob") is not None and abs(rev - float(p["reversal_prob"])) > 0.08:
            notes.append(f"反轉概率不一致：正文路徑表「高開低走 {pp.get('高開低走', 0):.2f} + 低開高走 {pp.get('低開高走', 0):.2f}"
                         f" = {rev:.2f}」，但 reversal_prob={float(p['reversal_prob']):.2f}（定义上两者必须相等）")
        osc = pp.get("區間震盪")
        if osc is not None and p.get("osc_prob") is not None and abs(osc - float(p["osc_prob"])) > 0.08:
            notes.append(f"震盪概率不一致：路徑表「區間震盪 {osc:.2f}」但 osc_prob={float(p['osc_prob']):.2f}")
    elif p.get("reversal_prob") is not None:
        notes.append("模型未输出 path_probs（五條路徑概率），程序无法复核 reversal_prob/osc_prob 是否自洽")
    # 正文里的缺口区间只能有一个（fix.txt #3）
    gr_lo, gr_hi = p.get("gap_low"), p.get("gap_high")
    if gr_lo is not None and gr_hi is not None and p.get("_content"):
        others = set()
        for mt in re.finditer(r"(-?\d{2,4})\s*(?:~|～|至)\s*(-?\d{2,4})\s*(?:點|点)", str(p["_content"])):
            a, b = int(mt.group(1)), int(mt.group(2))
            if (a, b) != (int(gr_lo), int(gr_hi)) and (b, a) != (int(gr_lo), int(gr_hi)):
                others.add(f"{a}~{b}")
        if others:
            notes.append(f"正文出现了与 gap_range（{int(gr_lo)}~{int(gr_hi)} 點）不同的点数区间：{sorted(others)[:4]}"
                         "（同一份简报的开盘缺口只应有一个区间，其他模块引用必须与之一致）")
    # prob 的口径（fix.txt 一.9）：必须等于 path_probs 里 intraday 那条的概率
    if pp and p.get("intraday") and p.get("prob") is not None:
        _base = pp.get(p["intraday"])
        if _base is not None and abs(_base - float(p["prob"])) > 0.08:
            notes.append(f"prob={float(p['prob']):.2f} 与 path_probs[{p['intraday']}]={_base:.2f} 不一致"
                         "（口径：prob 就是基准情景 intraday 那条路径的概率）")
    # key_signal 的合法性（fix.txt 一.10）：非盘前窗时夜期基差不能当开盘驱动
    _ks = str(p.get("key_signal") or "")
    if p.get("run_phase") in ("post_close", "intraday", "non_session") and \
            re.search(r"night|basis|夜期|基差|hsi_futures|fut_basis", _ks, re.I):
        notes.append(f"key_signal={_ks or '（空）'} 与口径冲突：本轮非盘前采集，夜期与现货同为当日数据，"
                     "其差只是期现基差，不能当开盘指向。请改用 nq_futures / es_futures / a50_futures / "
                     "adr_ext / kweb / us_megacap / southbound / cbbc 等真实驱动字段名")
    _dv = (p.get("_derived") or {})
    if _dv and p.get("_content"):
        _rs = _dv.get("reversal_risk_score") or 0
        _os = (_dv.get("box") or {}).get("oscillation_score") or 0
        if _rs >= 2 and re.search(r"雙低|双低|反轉風險與震盪評分雙低", str(p["_content"])):
            notes.append(f"正文写「反轉/震盪評分雙低」，但程序計分 reversal_risk_score={_rs}、"
                         f"oscillation_score={_os} → 结论与分数矛盾（不得自问自答式表述）")
    if p.get("run_phase") in ("non_session", "post_close") and re.search(r"今日開盤|今日焦点|今日焦點",
                                                                        str(p.get("_content") or "")):
        notes.append(f"本轮为 {p.get('run_phase')} 采集，正文出现「今日開盤/今日焦點」→ 已按口径改为"
                     f"「下一交易日（{p.get('date')}）」（渲染层定向替换，模型不遵守也照样纠正）")
    _c = str(p.get("_content") or "")
    _st = (_dv.get("structure") or {})
    _bo, _so = _st.get("bull_heavy_oi"), _st.get("bear_heavy_oi")
    if _bo and _so and _bo >= _so and "稀疏" in _c:
        notes.append(f"正文称某条带「稀疏」，但程序给的單帶街貨是 牛 {float(_bo):,.1f} ≥ 熊 {float(_so):,.1f}"
                     "（只是牛證總街貨較少）→ 措辞与数据矛盾，应写「距離現貨 X 點，短期支撐/壓力力度一般」")
    if re.search(r"創近期新低|创近期新低|創年內新低|創年新低", _c):
        notes.append("正文出现「創近期新低」类断言，但本期只提供当日涨跌幅（无近期低点序列）→ 请删除或改为引用表内数值")
    return notes


def _push_signal(state: dict, sig: dict) -> dict:
    """落 `retail_signals`：同一個 signal 日重跑要**覆蓋**而唔係追加。

    線上實測（artifact 45630745154）出現三條「信號日 2026-11-25 → 目標 11-26」嘅行，
    因為嗰日手動重跑過多次；呢啲重複行會俾 `backfill_retail`／`retail_stats` 同一日計多次。
    """
    lst = state.setdefault("retail_signals", [])
    state["retail_signals"] = [s for s in lst if s.get("date") != sig.get("date")] + [sig]
    return sig


def record_retail_signal(state: dict, data: dict) -> Optional[dict]:
    """记录「散户拥挤方向」信号（牛熊证街货 + 港股通南向），用于统计**与散户反向**的胜率。

    口径：
      - 牛熊证：牛证总街货 > 熊证总街货 → 散户偏多（港股散户偏好牛证）；反之偏空。
        六日趋势同向时强度 +1（拥挤在累积）。
      - 南向（港股通，主要是内地个人与部分机构）：最新一日净流入 → 偏多；净流出 → 偏空。
      - 两票同向才记 crowd，否则记「中性（不计）」→ 反指只在单边拥挤时下注。
    评估：在 target_date 那根恒指日 K 上，收盘相对前收 **反方向** 变动即记为反指命中。
    """
    st = ((data.get("derived") or {}).get("structure") or {})
    fl = ((data.get("derived") or {}).get("flow") or {})
    prox = ((data.get("derived") or {}).get("retail_proxies") or {})
    cs = data.get("cbbc_street") or {}
    if prox.get("crowd"):
        # v3.8：记录牛熊街货的数据日；连续两期 as_of 相同说明 T+1 数据没更新（11-03/11-04 实测如此）
        _prev_sig = (state.get("retail_signals") or [{}])[-1]
        _as_of = (data.get("cbbc_street") or {}).get("date")
        _stale = bool(_as_of and _prev_sig.get("street_as_of") == _as_of)
        # v3.7：三代理投票（牛熊占比 / 南向 / 杠反ETF份额），≥2 张正式票同向才算散户方向
        return_ = {"date": data.get("briefing_date"),
                   "target_date": (data.get("timing") or {}).get("target_date") or data.get("briefing_date"),
                   "crowd": prox["crowd"], "votes": prox.get("vote_detail") or {},
                   "watch": prox.get("watch") or {},
                   "n_votes": prox.get("n_votes"), "agree": prox.get("agree"),
                   "contrarian_side": prox.get("contrarian_side"),
                   "street_as_of": _as_of, "street_stale": _stale,
                   "bull_oi": st.get("bull_total_oi"), "bear_oi": st.get("bear_total_oi"),
                   "oi_ratio": (round(st["bull_total_oi"] / st["bear_total_oi"], 3)
                                if st.get("bull_total_oi") and st.get("bear_total_oi") else None),
                   "south_latest": _to_num(((data.get("southbound") or {}).get("latest") or {}).get("total")),
                   "li": (prox.get("li_detail") or {}).get("basis"),
                   "li_formal": bool((prox.get("li_detail") or {}).get("formal")),
                   "evaluated": False}
        return _push_signal(state, return_)
    bt, stt = _to_num(st.get("bull_total_oi")), _to_num(st.get("bear_total_oi"))
    if bt is None:
        bt = sum(v for _, v in (cs.get("bull") or []) if isinstance(v, (int, float))) or None
    if stt is None:
        stt = sum(v for _, v in (cs.get("bear") or []) if isinstance(v, (int, float))) or None
    if bt is None or stt is None:
        return None
    c1 = "偏多" if bt > stt else ("偏空" if bt < stt else "中性")
    s0 = _to_num(((data.get("southbound") or {}).get("latest") or {}).get("total"))
    c2 = "偏多" if (s0 or 0) > 0 else ("偏空" if (s0 or 0) < 0 else "中性")
    crowd = c1 if (c1 == c2) else "中性"
    strengthen = bool(st.get("bull_6d_up") or st.get("bear_6d_up"))
    tm = data.get("timing") or {}
    sig = {"date": data.get("briefing_date"), "target_date": tm.get("target_date") or data.get("briefing_date"),
           "crowd": crowd, "bull_oi": round(bt, 1), "bear_oi": round(stt, 1),
           "oi_ratio": round(bt / stt, 3) if stt else None, "south_latest": s0,
           "crowd_strengthening": strengthen, "evaluated": False}
    return _push_signal(state, sig)


def backfill_retail(state: dict, hist: list[dict]) -> list[dict]:
    """用恒指日 K 评估往期的散户拥挤信号：反向那一侧赚了就算命中。"""
    newly: list[dict] = []
    for s in state.get("retail_signals", []):
        if s.get("evaluated") or s.get("crowd") == "中性":
            continue
        bar = next((b for b in hist if b.get("date") == s.get("target_date")), None)
        if not bar or bar.get("close") is None:
            continue
        i = hist.index(bar)
        if i == 0:
            continue
        prev_close = hist[i - 1].get("close")
        if prev_close is None:
            continue
        chg = (bar["close"] / prev_close - 1) * 100
        s["actual_change_pct"] = round(chg, 2)
        # 反指下注方向与散户拥挤相反：散户偏多 → 我们做空，收跌才算对
        s["contrarian_hit"] = (chg < 0) if s["crowd"] == "偏多" else (chg > 0)
        s["evaluated"] = True
        newly.append(s)
    return newly


def retail_stats(state: dict) -> dict:
    ev = [s for s in state.get("retail_signals", []) if s.get("evaluated") and s.get("crowd") != "中性"]
    n = len(ev)
    w = sum(1 for s in ev if s.get("contrarian_hit"))
    follow = sum(1 for s in ev if s.get("actual_change_pct") is not None
                 and ((s["actual_change_pct"] > 0) == (s["crowd"] == "偏多")))
    by_crowd: dict[str, dict] = {}
    for crowd in ("偏多", "偏空"):
        sub = [s for s in ev if s.get("crowd") == crowd]
        by_crowd[crowd] = {"n": len(sub),
                           "wins": sum(1 for s in sub if s.get("contrarian_hit")),
                           "rate": (round(sum(1 for s in sub if s.get("contrarian_hit")) / len(sub) * 100, 1)
                                    if sub else None)}
    return {"n": n, "contrarian_wins": w, "contrarian_rate": (round(w / n * 100, 1) if n else None),
            "by_crowd": by_crowd,
            "follow_wins": follow, "follow_rate": (round(follow / n * 100, 1) if n else None),
            "pending": sum(1 for s in state.get("retail_signals", [])
                           if not s.get("evaluated") and s.get("crowd") != "中性"),
            "neutral": sum(1 for s in state.get("retail_signals", []) if s.get("crowd") == "中性")}


def retail_markdown(state: dict) -> str:
    stt = retail_stats(state)
    head = (f"已評估 **{stt['n']} 條**散户单边拥挤信号（另有 {stt['pending']} 條待评估、"
            f"{stt['neutral']} 條因方向分歧记为中性不下注）")
    if stt["n"]:
        head += (f"：**与散户反向**胜率 {stt['contrarian_wins']}/{stt['n']} = {stt['contrarian_rate']}%；"
                 f"顺散户方向胜率 {stt['follow_wins']}/{stt['n']} = {stt['follow_rate']}%"
                 "（两者互补，若反指胜率明显>50%，说明散户拥挤方向是反向指标）")
    else:
        head += "，暂无可评估样本（需要跑过若干交易日后才有意义）。"
    if stt.get("by_crowd"):
        _bc = stt["by_crowd"]
        head += ("\n\n分方向看（样本小时仅记录）：" + "；".join(
            f"散户{k}：反指命中 {v['wins']}/{v['n']}"
            + (f"（{v['rate']}%）" if v.get("rate") is not None else "（暂无）")
            for k, v in _bc.items() if v.get("n")))
    rows = ["| 信号日 | 目标交易日 | 散户方向（票源） | 反向操作方向 | 牛證街貨 | 熊證街貨 | 牛/熊 | 南向最新(億) | 恒指当日涨跌% | 反指是否命中 |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for s in state.get("retail_signals", [])[-8:]:
        _c = s.get("crowd")
        _anti = {"偏多": "偏空（反指做空/回避追高）", "偏空": "偏多（反指做多/回避杀跌）"}.get(_c, "—（不下注）")
        _src = (f"{_c}（{s.get('n_votes') or 0} 票同向）"
                + (f" {s.get('votes')}" if s.get("votes") else "")
                + (f"｜街貨數據日 {s.get('street_as_of')}"
                   + ("（與上期相同＝未更新）" if s.get("street_stale") else "")
                   if s.get("street_as_of") else ""))
        rows.append(f"| {s.get('date')} | {s.get('target_date')} | {_src} | {_anti} | {s.get('bull_oi')} "
                    f"| {s.get('bear_oi')} | {s.get('oi_ratio')} | {s.get('south_latest')} "
                    f"| {('%+.2f' % s['actual_change_pct']) if s.get('actual_change_pct') is not None else '待评估'} "
                    f"| {'✓' if s.get('contrarian_hit') else ('✗' if s.get('evaluated') else '—')} |")
    _stale_any = any(x.get("street_stale") for x in (state.get("retail_signals") or [])[-8:])
    _units_flat = any(x.get("li") == "units_chg_pct" and x.get("li_formal") for x in (state.get("retail_signals") or [])[-8:])
    return ("## 附錄：散戶反指勝率（与散户拥挤方向相反）\n\n" + head
            + "\n\n> 口徑：散户方向由**代理投票**得出——① 牛熊證街貨占比（与模块 9 同口径；含发行商对冲、T+1）"
              "② 南向港股通（纯度中等，研报称反向价值集中在买端）③ 杠反 ETF 份額變化（份额差分就绪后才计入正式票，"
              "在此之前只用成交额放量做观察提示）。**≥2 张正式票同向**才记一个方向，否则中性、不下注、不进胜率样本。"
              "命中 = 目标交易日恒指收盘相对前收朝**散户方向的反面**变动。样本量小时只能当记录，不能当策略。"
            + ("\n> ⚠️ 出现连续两期牛熊街貨 as_of 相同的情况：T+1 披露滞后，该期的①号票沿用的是上期数值，"
               "统计里要按「未更新」看待。" if _stale_any else "")
            + "\n\n" + "\n".join(rows))


def _actual_gap(hist: list[dict], date: str) -> Optional[dict]:
    """在恒指日 K 里找 date 当天的 open/high/low/close 与上一交易日 close。"""
    for i, bar in enumerate(hist):
        if bar.get("date") == date:
            op = bar.get("open")
            if op is None or i == 0:
                return None
            prev_close = hist[i - 1].get("close")
            if prev_close is None:
                return None
            return {"open": op, "prev_close": prev_close, "close": bar.get("close"),
                    "high": bar.get("high"), "low": bar.get("low"),
                    "gap": round(op - prev_close, 2)}
    return None


def _classify_path(gap: float, close: float, open_: float) -> str:
    """按「跳空方向 + 日内方向」把实际走势归到四条路径（或区间震荡）。

    口径：|gap| <= DIR_FLAT_PT 视为平开；|close-open| <= DIR_FLAT_PT 视为日内横盘。
    """
    if abs(close - open_) <= DIR_FLAT_PT:
        return "區間震盪"
    up_day = close > open_
    if abs(gap) <= DIR_FLAT_PT:
        return "高開高走" if up_day else "高開低走"      # 平开按日内方向命名（便于统计）
    if gap > 0:
        return "高開高走" if up_day else "高開低走"
    return "低開高走" if up_day else "低開低走"


def backfill(state: dict, hsi_hist: list[dict]) -> list[dict]:
    """用日 K 回填历史预测，返回本次新回填的记录列表。"""
    preds = state.get("predictions") or []
    newly: list[dict] = []
    for p in preds:
        if p.get("evaluated"):
            continue
        # v3 迁移保护：v2 的记录没有 run_phase，无法判断当时是在开盘前还是盘中写的预测
        # （实测 10-30 那次 15:36 触发，预测已落在当天开盘之后）→ 直接跳过，不污染命中率
        if not p.get("run_phase"):
            p.update({"evaluated": True,
                      "skipped_reason": "v2 遗留記錄無 run_phase（無法確認預測時點在開盤前/盤中）→ 不計入命中率"})
            continue
        act = _actual_gap(hsi_hist, p["date"])
        if not act:
            continue          # 该交易日还没进入日 K（或当天休市），下次再试
        gap = act["gap"]
        actual_dir = ("平開" if abs(gap) <= DIR_FLAT_PT
                      else ("高開" if gap > 0 else "低開"))
        d = p.get("direction")
        if d == "區間震盪":
            dir_hit = abs(gap) <= DIR_RANGE_PT
        else:
            dir_hit = (d == actual_dir)
        rng_hit = None
        if p.get("gap_low") is not None and p.get("gap_high") is not None:
            rng_hit = p["gap_low"] <= gap <= p["gap_high"]
        rngday_hit = None
        if p.get("base_low") is not None and p.get("base_high") is not None and act.get("close") is not None:
            rngday_hit = p["base_low"] <= act["close"] <= p["base_high"]
        p.update({"evaluated": True, "actual_open": act["open"], "actual_close": act["close"],
                  "actual_high": act.get("high"), "actual_low": act.get("low"),
                  "actual_gap": gap, "actual_direction": actual_dir,
                  "direction_hit": dir_hit, "gap_range_hit": rng_hit, "day_range_hit": rngday_hit})
        # v3：日内路径（高開低走 / 低開高走 这类反转）
        act_path = _classify_path(gap, act["close"] or act["open"], act["open"])
        p["actual_path"] = act_path
        p["actual_reversal"] = act_path in ("高開低走", "低開高走")
        if p.get("intraday_path"):
            p["path_hit"] = (p["intraday_path"] == act_path)
        if p.get("reversal_prob") is not None:
            # 概率校准用：Brier 分数（越小越准），以及方向上是否判对「有没有反转」
            pred_r = max(0.0, min(1.0, float(p["reversal_prob"])))
            p["reversal_brier"] = round((pred_r - (1.0 if p["actual_reversal"] else 0.0)) ** 2, 4)
            p["reversal_call_hit"] = (pred_r >= 0.5) == p["actual_reversal"]
        # v3.2：震荡（區間震盪）概率的校准，口径同 reversal
        p["actual_oscillation"] = (act_path == "區間震盪")
        if p.get("osc_prob") is not None:
            po = max(0.0, min(1.0, float(p["osc_prob"])))
            p["osc_brier"] = round((po - (1.0 if p["actual_oscillation"] else 0.0)) ** 2, 4)
            p["osc_call_hit"] = (po >= 0.5) == p["actual_oscillation"]
        newly.append(p)
    return newly


def _scored(state: dict) -> list[dict]:
    """参与统计的记录：已回填且 actual_gap 有值。

    v3 修正：迁移保护会把 v2 遗留记录标成 `evaluated=True` 但没有 `actual_gap`
    （实测线上就在这里崩：`{None:+.0f}` → TypeError，整份简报生成失败）。
    """
    return [p for p in (state.get("predictions") or [])
            if p.get("evaluated") and p.get("actual_gap") is not None]


def _excluded(state: dict) -> list[dict]:
    """已标 evaluated 但不参与统计的记录（附带原因），用于在附录里说明。"""
    return [p for p in (state.get("predictions") or [])
            if p.get("evaluated") and p.get("actual_gap") is None]


def stats(state: dict) -> dict:
    ev = _scored(state)
    if not ev:
        return {"n": 0}
    n = len(ev)
    dh = sum(1 for p in ev if p.get("direction_hit"))
    rh = sum(1 for p in ev if p.get("gap_range_hit"))
    rn = sum(1 for p in ev if p.get("gap_range_hit") is not None)
    bh = sum(1 for p in ev if p.get("day_range_hit"))
    bn = sum(1 for p in ev if p.get("day_range_hit") is not None)
    mae = round(sum(abs(p.get("actual_gap", 0) - ((p.get("gap_low", 0) + p.get("gap_high", 0)) / 2))
                    for p in ev if p.get("gap_low") is not None) / max(rn, 1), 1) if rn else None
    # v3：路径（反转）统计
    pn = [p for p in ev if p.get("path_hit") is not None]
    ph = sum(1 for p in pn if p.get("path_hit"))
    rv = [p for p in ev if p.get("reversal_brier") is not None]
    rev_actual = sum(1 for p in ev if p.get("actual_reversal"))
    ov = [p for p in ev if p.get("osc_brier") is not None]
    osc_actual = sum(1 for p in ev if p.get("actual_oscillation"))
    return {"n": n, "direction_hit": dh, "direction_rate": round(dh / n * 100, 1),
            "gap_range_hit": rh, "gap_range_n": rn,
            "gap_range_rate": round(rh / rn * 100, 1) if rn else None,
            "day_range_hit": bh, "day_range_n": bn,
            "day_range_rate": round(bh / bn * 100, 1) if bn else None,
            "gap_mae": mae,
            "path_hit": ph, "path_n": len(pn),
            "path_rate": round(ph / len(pn) * 100, 1) if pn else None,
            "reversal_actual_rate": round(rev_actual / n * 100, 1),
            "reversal_brier": round(sum(p["reversal_brier"] for p in rv) / len(rv), 4) if rv else None,
            "reversal_call_hit": sum(1 for p in rv if p.get("reversal_call_hit")),
            "reversal_call_n": len(rv),
            "osc_actual_rate": round(osc_actual / n * 100, 1),
            "osc_brier": round(sum(p["osc_brier"] for p in ov) / len(ov), 4) if ov else None,
            "osc_call_hit": sum(1 for p in ov if p.get("osc_call_hit")),
            "osc_call_n": len(ov)}


def review_markdown(state: dict, limit: int = 10) -> str:
    """生成「预测 vs 实际」复盘表 + 累计命中率（渲染进简报）。"""
    ev = _scored(state)
    excl = _excluded(state)
    if not ev:
        extra = ""
        if excl:
            why = "；".join(sorted({str(p.get("skipped_reason") or "無 actual_gap（日K未覆蓋或預測時點不明）")
                                    for p in excl}))
            extra = f"\n\n> 本期有 {len(excl)} 條歷史預測**不参与**統計：{why}。"
        return ("## 附錄：開盤預測回填\n\n目前尚無可回填的歷史預測（首次運行，或日 K 還未覆蓋預測日）。"
                + extra + "\n")
    rows = ["| 預測日 | 預測方向 | 預測跳空(點) | 實際跳空(點) | 預測路徑 | 實際路徑 | 路徑 | 反轉概率 | 實際反轉 | 反轉Brier | 震盪概率 | 實際震盪 | 震盪Brier |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for p in ev[-limit:]:
        gap = p.get("actual_gap")
        gr = ("—" if p.get("gap_low") is None else f"{p['gap_low']:+.0f}~{p['gap_high']:+.0f}")
        mark = lambda b: "—" if b is None else ("✓" if b else "✗")  # noqa: E731
        rp = p.get("reversal_prob")
        br = p.get("reversal_brier")
        op = p.get("osc_prob")
        ob = p.get("osc_brier")
        rows.append(f"| {p['date']} | {p.get('direction')} | {gr} | {gap:+.0f} "
                    f"| {p.get('intraday_path') or '—'} | {p.get('actual_path') or '—'} "
                    f"| {mark(p.get('path_hit'))} | {('%0.2f' % rp) if rp is not None else '—'} "
                    f"| {'是' if p.get('actual_reversal') else '否'} "
                    f"| {('%0.3f' % br) if br is not None else '—'} "
                    f"| {('%0.2f' % op) if op is not None else '—'} "
                    f"| {'是' if p.get('actual_oscillation') else '否'} "
                    f"| {('%0.3f' % ob) if ob is not None else '—'} |")
    s = stats(state)
    head = (f"**累計統計（n={s['n']}）**：方向命中率 {s.get('direction_rate')}%（{s.get('direction_hit')}/{s['n']}）"
            + (f"；路徑命中率 {s.get('path_rate')}%（{s.get('path_hit')}/{s.get('path_n')}）" if s.get("path_n") else "")
            + (f"；跳空區間命中率 {s.get('gap_range_rate')}%（{s.get('gap_range_hit')}/{s.get('gap_range_n')}）" if s.get("gap_range_n") else "")
            + (f"；全日區間命中率 {s.get('day_range_rate')}%（{s.get('day_range_hit')}/{s.get('day_range_n')}）" if s.get("day_range_n") else "")
            + (f"；跳空預測平均絕對誤差 {s.get('gap_mae')} 點" if s.get("gap_mae") is not None else "")
            + f"；實際出現反轉（高開低走/低開高走）的比例 {s.get('reversal_actual_rate')}%"
            + (f"；反轉概率 Brier {s.get('reversal_brier')}（判定正確 {s.get('reversal_call_hit')}/{s.get('reversal_call_n')}）"
               if s.get("reversal_call_n") else "")
            + f"；實際出現區間震盪的比例 {s.get('osc_actual_rate')}%"
            + (f"；震盪概率 Brier {s.get('osc_brier')}（判定正確 {s.get('osc_call_hit')}/{s.get('osc_call_n')}）"
               if s.get("osc_call_n") else "")
            )
    note_excl = ""
    if excl:
        why = "；".join(sorted({str(p.get("skipped_reason") or "無 actual_gap（日K未覆蓋或預測時點不明）")
                                for p in excl}))
        note_excl = f"\n\n> 另有 {len(excl)} 條歷史預測**不参与**統計：{why}。"
    return ("## 附錄：開盤預測回填（程式自動統計，非模型推演）\n\n" + head + "\n\n" + "\n".join(rows)
            + "\n\n> 口徑：實際跳空 = 預測日恒指開盤 − 上一交易日收盤（點）。"
            f"平開判定 |gap|≤{DIR_FLAT_PT:.0f} 點，區間震盪判定 |gap|≤{DIR_RANGE_PT:.0f} 點。"
            "路徑判定：先按跳空定「高開/低開/平開」，再按「收盤 vs 開盤」定「高走/低走」，"
            f"兩者組合為四條路徑；|收盤−開盤|≤{DIR_FLAT_PT:.0f} 點記為區間震盪。"
            "反轉 = 高開低走 或 低開高走；Brier 為反轉概率的均方误差（0 完美，越小越好）。"
            + note_excl)
