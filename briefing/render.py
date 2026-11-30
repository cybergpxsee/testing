# -*- coding: utf-8 -*-
"""渲染层 v2：Markdown 简报 + ECharts HTML + **由程序生成的关键数据表**。

设计原则（v2 新增）：
- 所有「数字表」由 Python 直接生成并注入到对应模块标题下方，模型只写解读，
  不再自己抄数字/做算术 → 数字错误率归零，且省 token。
- 注入失败（模型没生成该模块标题）时，全部表格退到文末附录，绝不丢数据。

图表约定（与原豆包定时任务保持一致）：
- 牛证：蓝色 #2563EB；熊证：红色 #DC2626
- 收回价指数区间由高至低排列（高收回价在上方、低收回价在下方、现货价居中标注）

图表两条硬规则（11-09 线上把整页图表搞坏之后写死，别再犯）：
1. option 必须是**纯 JSON**：json.dumps 不会把 "function(...)" 变成 JS 函数，只会被当文字打印
   （当时坐标轴上直接出现 `function(v){return v.toLocaleString();}`）。要格式化就用 ECharts
   的字符串模板（{b}/{c}/{value}）或不填让默认生效；`_sanitize_option` 会把违规写法清掉并告警。
2. 每个图表 init 必须独立 try/catch：所有 init 在同一段 script 里顺序跑，前一个 setOption 抛错
   （当时 markArea 用了 `{"yAxis":[lo,hi]}` 这种不存在的写法 → Cannot read 'coord'）会让后面所有
   图表都不再初始化，页面一片空白。现在坏一个只坏一个，错误文字显示在该框里。
本地可用 `node scripts/check_charts.cjs output/<日期>/briefing.html` 以 SSR 方式真实跑一遍 ECharts。
"""
from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from . import config

log = logging.getLogger(__name__)

ECHARTS_CDN = "https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"


def _f(v, nd=2, dash="暫缺"):
    if v is None:
        return dash
    try:
        return f"{float(v):,.{nd}f}"
    except (TypeError, ValueError):
        return str(v)


def _pf(v, dash="暫缺"):
    """百分比带符号。"""
    if v is None:
        return dash
    try:
        return f"{float(v):+.2f}%"
    except (TypeError, ValueError):
        return str(v)


# --------------------------------------------------------------------------
# 程序生成的数据表（模块标题下注入）
# --------------------------------------------------------------------------
def build_tables(data: dict) -> dict[str, str]:
    """返回 {模块关键词: markdown 表格}，供 inject_tables / 附录使用。"""
    tables: dict[str, str] = {}

    # ---- 模块 1：隔夜美股（常规盘收盘 + 盘后） ----
    us = data.get("us_market") or {}
    ah_map = {r.get("ticker"): r for r in (data.get("us_afterhours") or {}).get("rows") or []}
    # 延展时段口径：gb_ f[21..24] 在美股盘前时段(ET 04:00–09:30)会被盘前价占用（实测 10-30 19:36 那次全是 pre_market）
    _mix = (data.get("us_afterhours") or {}).get("window_mix") or {}
    _EL = "盤前" if (_mix.get("pre_market") and not _mix.get("after_hours")) else "盤後"
    # 美股盘中触发时，gb_ f[1] 是盘中最新价而不是收盘价（实测 22:42/23:5x 北京 = 美股盘中）
    _REG = "常規盤（盤中最新價）" if ((us.get("session_state") or "") in ("盘中", "盤中")) else "常規盤收盤"
    rows = [f"| 品種 | {_REG} | 漲跌 | 漲跌幅 | {_EL}最新 | {_EL}漲跌幅 | {_EL}時點(ET) |",
            "|---|---|---|---|---|---|---|"]
    idx_names = {"dji": "道瓊斯", "spx": "標普500", "ixic": "納斯達克"}
    for k, nm in idx_names.items():
        q = (us.get("indices") or {}).get(k)
        if q and q.get("last") is not None:
            rows.append(f"| {nm} | {_f(q.get('regular_close') or q.get('last'), 2)} | {_f(q.get('change'), 2)} "
                        f"| {_pf(q.get('pct'))} | 指數無{_EL}報價 | — | {q.get('session_end_et') or '—'} |")
    for sym, q in (us.get("megacap") or {}).items():
        if not q or q.get("last") is None:
            continue
        ahr = ah_map.get(sym) or {}
        ah = ahr.get("after_hours") or {}
        rows.append(f"| {sym} | {_f(q.get('regular_close') or q.get('last'), 2)} | {_f(q.get('change'), 2)} "
                    f"| {_pf(q.get('pct'))} | {_f(ah.get('last'), 2) if ah else '無/' + (ahr.get('no_ah_reason') or '暫缺')} "
                    f"| {_pf(ah.get('pct')) if ah else '—'} | {(ah.get('as_of_et') or '—')} |")
    for nm, q in (us.get("sectors") or {}).items():
        if q and q.get("last") is not None:
            sah = q.get("after_hours") or {}
            rows.append(f"| 板塊:{nm} | {_f(q.get('last'), 2)} | {_f(q.get('change'), 2)} | {_pf(q.get('pct'))} "
                        f"| {_f(sah.get('last'), 2) if sah else '無盤後'} | {_pf(sah.get('pct')) if sah else '—'} "
                        f"| {(sah.get('as_of_et') or q.get('session_end_et') or '—')} |")
    fut = (data.get("us_futures") or {}).get("futures") or {}
    # v3.3（fix.txt #4）：新浪 hf_NQ 是**纳斯达克100 E-mini**，不是纳斯达克综合指数；
    # 与 IXIC 现货直接比点位会误导（本表 IXIC 25,437 vs NQ 28,520），只能比涨跌幅方向。
    _FUT_NAME = {"納斯達克期貨": "納指100期貨（NQ）", "標普500期貨": "標普500期貨（ES）",
                 "道瓊斯期貨": "道瓊斯期貨（YM）", "VIX期貨": "VIX 期貨（VX）",
                 "富時A50期貨": "富時A50期貨（A50）"}
    for nm, q in fut.items():
        if q and q.get("last") is not None:
            rows.append(f"| **{_FUT_NAME.get(nm, nm)}**（連續報價，覆蓋盤后與亞洲時段） | {_f(q.get('last'), 2)} "
                        f"| {_f(q.get('change'), 2)} "
                        f"| {_pf(q.get('pct'))} | 不適用（本身就是連續價） | — | {q.get('date')} {q.get('time')}（北京時間） |")
    if len(rows) > 2:
        tables["美股"] = "\n".join(rows)
        tables["美股"] += ("\n\n> 比較口徑：期指（ES/NQ/YM）報的是**期貨点位**，與同名現貨指數点位不同"
                           "（NQ=納指100 E-mini，不是納斯達克綜合指數 IXIC；本表 IXIC 與 NQ 相差数千点属正常），"
                           "两者只能比**涨跌幅方向**，不能比点位高低。")
        if (us.get("session_state") or "") in ("盘中", "盤中"):
            tables["美股"] += ("\n\n> 口徑：本輪採集時**美股正在盤中**，因此「常規盤（盤中最新價）」是进行中的价格，"
                               "不是收盘价；涨跌幅也是当日盘中临时值。ADR 折溢价同理（对当日港股收盘基准仍可比）。")
        mix = (data.get("us_afterhours") or {}).get("window_mix") or {}
        if mix:
            _dist = "、".join(f"{k}={v}" for k, v in sorted(mix.items()))
            if mix.get("pre_market"):
                tables["美股"] += (f"\n\n> ⚠️ 「{_EL}」列的時間戳分布：{_dist}。其中有 {mix['pre_market']} 條落在 "
                                   "ET 04:00–09:30，屬**美股盤前**報價（新浪 gb_ 的 f[21..24] 在盘前时段会被盘前价占用），"
                                   "解读为「隔夜盘后」会错；表头已按多数口径改名，仍请逐行看 as_of_et。")
            elif not mix.get("after_hours"):
                tables["美股"] += (f"\n\n> AH 列時間戳分布：{_dist}（after_hours=真盤後 16:00–20:00 ET、"
                                   "pre_market=盤前、regular=盤中）。本期沒有落在盤後窗口的記錄 → "
                                   "「隔夜盤後」這一層缺失，隔夜方向請以期指（ES/NQ/A50）為準。")
            else:
                tables["美股"] += (f"\n\n> AH 列時間戳分布：{_dist}；after_hours 為**上一交易日 ET 16:00–20:00 的盤後終值**，"
                                   "可作隔夜指向（若美股今日尚未收市，今日盤後要等明早才有）。")

    # ---- 模块 3：ADR 折算（正式盘 vs 延展时段；延展时段口径由 window_mix 决定） ----
    _mix = (data.get("us_afterhours") or {}).get("window_mix") or {}
    _EL = "盤前" if (_mix.get("pre_market") and not _mix.get("after_hours")) else "盤後"
    adr = (data.get("adr") or {}).get("rows") or []
    _ADR_REG = "ADR現價（盤中）" if _REG.endswith("（盤中最新價）") else "ADR常規收盤"
    arows = [f"| 股票 | {_ADR_REG}(USD) | ADS:普通股 | 折算(HKD/普通股) | 折溢價(常規盤) | ADR{_EL}(USD) | {_EL}折算 | {_EL}折溢價 | 港股參考收(HKD)(來源) |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in adr:
        reg = r.get("regular") or {}
        ah = r.get("after_hours") or {}
        ratio = (config.ADR_MAP.get(r.get("hk_code")) or {}).get("ratio")
        no_hk = not str(r.get("hk_code") or "").endswith(".HK")
        ref_txt = "無港股對標" if no_hk else f"{_f(r.get('hk_ref_close'))}（{r.get('hk_ref_source') or '—'}）"
        arows.append(
            f"| {r.get('name')} | {_f(reg.get('adr_usd'))} | 1:{ratio if ratio else '—'} | {_f(reg.get('implied_hkd'))} "
            f"| {('—' if no_hk else _pf(reg.get('discount_pct')))} "
            f"| {_f(ah.get('adr_usd')) if ah else (r.get('ah_note') or '—')} | {_f(ah.get('implied_hkd')) if ah else '—'} "
            f"| {('—' if no_hk else _pf(ah.get('discount_pct')) if ah else '—')} | {ref_txt} |")
    if len(arows) > 2:
        u = (data.get("adr") or {}).get("usdhkd") or {}
        tables["ADR"] = ("\n".join(arows)
                         + f"\n\n> USDHKD = {_f(u.get('last'), 4)}（{u.get('time') or '-'}，中間價口徑）；"
                           "折算價 = ADR(USD) × USDHKD ÷ (ADS:普通股比率)，比率随拆股變化（騰訊1:1、阿里1:8、美團1:2、"
                           "京東1:2、百度1:8、網易1:5），拆合股後需核對 config.ADR_MAP.ratio。"
                           "拼多多無港股對標，僅作中概代理，不計折溢價。")
        if _EL == "盤前":
            tables["ADR"] += ("\n> ⚠️ 口徑：本表「盤前」列取自新浪 gb_ f[21..24]（ET 04:00–09:30 的盘前报价），"
                              "**不是上一交易日的盘后**；与「折溢價(正式盤)」对比时请注意两者代表的时点不同。")

    # ---- 模块 4：夜期与基差 ----
    f4 = data.get("futures") or {}
    if f4.get("futures"):
        q = f4["futures"]
        cash = f4.get("hsi_cash") or {}
        basis = f4.get("basis")
        basis_txt = "暫缺" if basis is None else ("%+.2f 點" % basis)
        if basis is not None and f4.get("basis_suspect"):
            basis_txt += "（標記 suspect，僅供參考）"
        tables["夜期"] = (
            "| 項目 | 數值 |\n|---|---|\n"
            f"| 恒指期貨最新 | {_f(q.get('last'), 2)}（{_f(q.get('change'),2)} / {_pf(q.get('pct'))}） |\n"
            f"| 期貨數據時點 | {q.get('date')} {q.get('time')} |\n"
            f"| 恒指現貨收盤 | {_f(cash.get('last'), 2)}（{_pf(cash.get('pct'))}，as_of {f4.get('cash_as_of') or '—'}） |\n"
            f"| 期現基差 | {basis_txt} |\n"
            f"| 持倉量(OI) | {f4.get('oi_note') or '暫缺'} |")
        _oi = f4.get("oi") or {}
        if _oi.get("status") == "ok":
            tables["夜期"] += (
                f"\n\n> 持倉量口徑：新浪**主連拼接**日線（非港交所分月合約），`position` 欄 2021-03-12 起先有值；"
                f"最新 {int(_oi['oi']):,} 張喺自身歷史（{_oi['oi_min']:,}–{_oi['oi_max']:,} 張）嘅 "
                f"{_oi['oi_pct_rank']}% 分位（⚠️ 分位喺**拼接序列**上計，受換月影響，只作粗參考）"
                + (f"；5 日持倉 × 5 日價格象限＝**{_oi['quadrant_5d']}**" if _oi.get("quadrant_5d") else "")
                + f"。⚠️ 換月會造成人造跳變，單日 |ΔOI|>25% 已標記。回測結論：{_oi.get('verdict', '')}。"
                "持倉量變化只當**倉位狀態描述**，唔准當方向訊號。")

    # ---- 模块 5：南向资金 ----
    sb = data.get("southbound") or {}
    srows = ["| 交易日 | 滬港股通 | 深港股通 | 合計 | 恒指漲跌 |", "|---|---|---|---|---|"]
    for h in (sb.get("history") or [])[-10:]:
        srows.append(f"| {h.get('date')} | {_f(h.get('sh2hk'))} | {_f(h.get('sz2hk'))} "
                     f"| {_f(h.get('total'))} | {_pf(h.get('index_change'))} |")
    if len(srows) > 2:
        tables["南向"] = ("\n".join(srows)
                          + f"\n\n> 口徑：{sb.get('unit') or '億元'}（幣種未逐一核實，見 README 已知限制）；"
                            f"源：{sb.get('source')}；本表與下方南向圖**同一窗口**（近 {min(10, len((sb.get('history') or [])))} 個交易日）。")
    # ---- 模块 6：板块（港股权重） ----
    hk = (data.get("hk_stocks") or {}).get("stocks") or {}
    if hk:
        hrows = ["| 股票 | 收盤 | 漲跌幅 | 成交額(億港元) | 成交量(股) |", "|---|---|---|---|---|"]
        for c, v in sorted(hk.items(), key=lambda kv: (kv[1].get("pct") if kv[1].get("pct") is not None else 0),
                           reverse=True):
            hrows.append(f"| {v.get('name')}({c}) | {_f(v.get('last'), 3)} | {_pf(v.get('pct'))} "
                         f"| {_f(v.get('turnover_yi_hkd'), 1)} | "
                         f"{format(int(v['volume_share']), ',') if v.get('volume_share') else '—'} |")
        tables["板塊"] = "\n".join(hrows)
        mkt = [b for b in ((data.get("hsi_history") or {}).get("HSI") or []) if b.get("amount_yi_hkd")]
        if mkt:
            tables["板塊"] += (f"\n\n> 恒指整市成交額：{mkt[-1].get('date')} 為 {_f(mkt[-1].get('amount_yi_hkd'), 0)} 億港元；"
                              "量能縮放請对比 hsi_history 逐日 amount_yi_hkd（個股成交額與整市口徑不同，勿混用）。")

    # ---- 模块 8：CCASS 差分（真信号） ----
    # v3.8：股票列同时给出中文名（config.HK_CORE），否则模型会自己猜名字——线上把 00939 建行写成「中行」两次
    def _stk(code: str) -> str:
        nm = (getattr(config, "HK_CORE", {}) or {}).get(str(code), "")
        return f"{code} {nm}".strip()

    cd = data.get("ccass_diff") or {}
    if cd.get("status") == "ok" and cd.get("moved"):
        crows = ["| 股票 | 參與者（ID） | 持股(股) | 增減(股) | 增減% | 佔比 |", "|---|---|---|---|---|---|"]
        for code, lst in cd["moved"].items():
            for r in lst[:4]:
                crows.append(f"| {_stk(code)} | {_cc_name(r['participant'], r.get('id'))} | {_f(r['shares'], 0)} | {r['delta']:+,} "
                             f"| {_pf(r['delta_pct'])} | {r.get('pct_of_total') or '—'} |")
        tables["CCASS"] = ("\n".join(crows) + f"\n\n> 差分區間：{cd.get('prev_date')} → {cd.get('cur_date')}；"
                                              "此表由程式按兩日快照差分產生，是模塊 8 的信號來源。"
                                              + _CCASS_GLOSS)
    else:
        snap = (data.get("ccass") or {}).get("data") or {}
        if snap:
            crows = ["| 股票 | 參與者（ID） | 持股(股) | 佔比 |", "|---|---|---|---|"]
            for code, v in snap.items():
                for r in (v.get("top") or [])[:4]:
                    crows.append(f"| {_stk(code)} | {_cc_name(r['participant'], r.get('id'))} | "
                                 f"{_f(_num(r['shares']), 0)} | {r.get('pct') or '—'} |")
            tables["CCASS"] = ("\n".join(crows)
                               + "\n\n> " + (cd.get("note") or "本期無差分，僅靜態快照") + _CCASS_GLOSS)

    # ---- 模块 11（v4.8）：期權與大戶持倉（HKEX 免費官方數據）----
    # 表格由 hkexdata/optionspos 機械產生；模型只准解讀，不得改寫數字。
    op = data.get("options_pos") or {}
    if op:
        try:
            from . import optionspos as _op
            tables["期權"] = _op.table(op)
        except Exception:  # noqa: BLE001
            log.exception("期權持倉表格產生失敗（該節會標『表格生成失敗』而非留空）")
            tables["期權"] = "> ⚠️ 期權與大戶持倉表格生成失敗，本期該節數字不可信。"

    # ---- 模块 11：开盘路径判定的程序侧输入（高開低走/低開高走这类反转要靠这些） ----
    dv = data.get("derived") or {}
    if dv:
        from . import derived as _derived
        tables["預測"] = _derived.markdown_table(dv)

    # ---- 模块 10（v4.3，v4.8 起預設退用）：三系統技術判斷表格 ----
    # SYSTEMS_ON=0 → data["systems"] 唔存在 → 唔產生「系統」表（避免留低一個空標題）。
    sy = data.get("systems") or {}
    if sy:
        try:
            from . import systems as _systems
            if sy.get("status") == "ok":
                tables["系統"] = _systems.table(
                    sy, (data.get("prediction_review") or {}).get("systems_track"), data)
            else:
                tables["系統"] = ("### 10A｜三系統本期不可用\n\n"
                                  + str(sy.get("note") or sy.get("status"))
                                  + "\n\n> 按資料契約：缺數據就降級說明，不用近似值補出一個方向。")
        except Exception as e:  # noqa: BLE001
            log.warning("三系統表格生成失敗：%s", e)
    # ---- 模块 11（v4.7）：日內執行層 10D（日線 → 5m 切入 → 30m 止損/盈虧比 → 只掛當日單）----
    # v4.8.3：三系統退用後呢張表唔再掛喺「系統」鍵下面（之前會變成附錄入面一個空「### 系統」標題），
    # 改用「日內」鍵並注入到模組 11，模型先至可以照抄方向判斷一行、唔會誤寫「本期無 30 分鐘數據」。
    i30 = data.get("intraday") or {}
    if i30:
        try:
            from . import intraday as _intraday
            key = "系統" if tables.get("系統") else "日內"
            tables[key] = (tables.get(key) or "") + _intraday.table(i30, data)
        except Exception as e:  # noqa: BLE001
            log.warning("多週期表格生成失敗：%s", e)
    return tables


def _num(s):
    try:
        return int(str(s).replace(",", ""))
    except (TypeError, ValueError):
        return None


# v3.3（fix.txt #5/#6）：CCASS 参与者中文名 + 术语纠正。
# CCASS 参与者 ID 是关键：A00003/A00004 都叫 CHINA SECURITIES DEPOSITORY AND CLEARING，
# 但一个是沪港通（沪侧结算通道）、一个是深港通（深侧结算通道），持股不同、必须按 ID 区分；
# 它们是内地投资者经**港股通**买入后在 HKEX 的托管记录（南向），写成「北向」是方向性错误。
_CC_ALIAS = {
    "A00003": "中國結算（港股通·滬通道）",
    "A00004": "中國結算（港股通·深通道）",
    "C00019": "匯豐（代客通道）", "C00010": "花旗（代客通道）", "C00039": "渣打（代客通道）",
    "B01161": "UBS", "B01451": "高盛", "B01274": "摩根士丹利", "B01555": "摩根大通",
}
_CCASS_GLOSS = ("\n> 術語口徑：`A00003/A00004` 均為中國證券登記結算（CSDC），分別是**港股通滬/深兩條結算通道**的托管记录，"
                "代表内地投资者经港股通（南向）持有的股份，**不是「北向」**；同一股票出现两行 CSDC 属正常。"
                "正文引用增减持时必须带 ID，避免与同名行混淆。")


def _cc_name(name, pid: str = "") -> str:
    pid = str(pid or "").upper().strip()
    zh = _CC_ALIAS.get(pid)
    out = f"{name}（{pid}）" if pid else str(name)
    return f"{out}｜{zh}" if zh else out


# 程序注入块的起止标记（Discord 摘要据此剔除；markdown 渲染器不显示 HTML 注释）
_PROG_BEGIN = "<!-- PROGRAM-BLOCK-BEGIN 以下内容由程式產生，數字以此為準 -->"
_PROG_END = "<!-- PROGRAM-BLOCK-END -->"


_PATH_SEG = r"[A-Za-z0-9_\u4e00-\u9fff]+"
# 字段路径可能带中文段（实测模型写 sectors.科技.regular_close：上一版只匹配 ASCII 段，
# 于是中文段之后的路径没删掉，还把斜体星号留在原地 → 线上出现 megacap[</em>] 这类乱码）。
# 所以：段内允许 CJK；首段必须小写开头（避免把 U.S. 这种正常写法删掉）；
# 并且把包裹路径的 * _ ` 一起删，防止留下空的 emphasis 标记被 Markdown 配对成斜体。
_FIELD_PATH = re.compile(r"[*_`]{0,3}(?<![A-Za-z0-9_])[a-z][a-z0-9_]+(?:\." + _PATH_SEG + r"|\[[0-9]{0,4}\])+\.?(?![\d])(?:\s*=\s*[^\s，。；、）)】]*)?[*_`]{0,3}")
_FIELD_KV = re.compile(r"[*_`]{0,3}\b[a-z][a-z0-9_]{3,}\s*=\s*(?:true|false|True|False|None|null|-?[\d.]+)[*_`]{0,3}")
# 反引號包住的純 ASCII 片段（字段名／路徑／key=value）一律剔走；含中文嘅反引號唔郁。
_BT_FIELD = re.compile(r"`[A-Za-z0-9_./\[\]()=+\-%]{4,}`")


def _normalize_bullets(line: str) -> str:
    """把 `* 项目` 这种单星号列表统一成 `- 项目`。

    模型有时用 `*` 做列表符（有时还和 `*斜体*` 混在一行），markdown 转 HTML 时会把配不上对的
    星号变成 <em>，线上出现过「megacap[</em>]」这类乱码（fix.txt 一.4）。
    只处理「星号 + 空格」开头的行；`*text*` 这种斜体没有空格，不会误伤。
    """
    return re.sub(r"^(\s*)\*(\s+)", r"\1- \2", line, count=1)


def _strip_field_paths(line: str) -> str:
    """把正文里夹带的字段路径（bear_heavy.band、rates_assets.vix、bull_6d_strict=false…）机械剔除。

    prompt 里几版都要求「别在正文写路径」，但模型照旧（实测 10-31 17:5x 那次模块 9 又写了
    `ratio`、`bear_heavy.band`、`bull_6d_strict=true`）。既然要求不管用，就在渲染层删掉：
    只删路径本身，保留它旁边的数字/单位，读者看到的仍是完整信息。表格行/标题行不动。
    """
    if line.lstrip().startswith(("|", "#", "<!--", "`")):
        return line
    if ("." not in line and not re.search(r"[a-z_]{4,}\s*=\s*\w", line)
            and not _BT_FIELD.search(line)):
        return line
    s = line
    for m in list(re.finditer(r"https?://\S+|www\.\S+", s)):        # 保护 URL
        s = s.replace(m.group(0), " ")
    # v4.8.5：反引號包住嘅**純 ASCII** token 一律當字段路徑刪走。
    #   線上 45757805548 實測：模型寫「4 週顯著上升 +6.8%（`atm_chg_4w`）」呢類裸字段名，
    #   舊規則要麼有 `.` 要麼有 `=值`，全部漏走；而 `roll_suspect=持倉量單日 +95% → …` 呢種
    #   只刪到第一個空格，留低半句（「基差 +14.48 點， 僅供參考**」呢類殘缺）。
    s = re.sub(r"`\s*[A-Za-z_][A-Za-z0-9_]*\s*=\s*([^`]*)`", r"\1", s)   # `key=說明` → 說明（留低中文解釋）
    s = _BT_FIELD.sub("", s)
    s = _FIELD_PATH.sub("", s)
    s = _FIELD_KV.sub("", s)
    s = re.sub(r"\*\*\s*\*\*", "", s)                                # 刪走字段後留低嘅空粗體對
    s = re.sub(r"[（(]\s*[，,]\s*", "（", s)                          # （，xxx → （xxx
    s = re.sub(r"[，,]\s*[)）]", "）", s)                              # xxx，） → xxx）
    s = re.sub(r"[（(]\s*[)）]", "", s)                              # 空括号
    s = re.sub(r"([，、；])\s*(?=[，、；])", "", s)                    # 删掉路径后留下的连续标点
    s = re.sub(r"(?<=[一-鿿（【])\s*[，,](?=\s*\d)", " ", s)           # 「另有 ，986.3 張」→「另有 986.3 張」
    s = re.sub(r"^[\s，、；]+", "", s)                                # 行首残留标点
    # （不再单独删「孤立句点」：实测会误伤 e.g. / U.S. 这类正常缩写；
    #   路径结尾的点号已由 _FIELD_PATH 里的 `\.?(?![\d])` 吃掉）
    s = re.sub(r"\s+([，。、；）])", r"\1", s)
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"（\s*）", "", s)
    return s


def strip_program_blocks(text: str) -> str:
    """去掉程序注入块（表格、派生指标、口径阈值、五路径骨架）。

    Discord 摘要只给读者看模型的结论，程序证据在附件 md/html 里看。
    没有标记的旧快照/旧正文则退化到按标题剔除。
    """
    if not text:
        return text
    out, skip = [], False
    has_marks = _PROG_BEGIN in text
    for ln in text.splitlines():
        s = ln.strip()
        if s == _PROG_BEGIN or s.startswith("<!-- 以下數據表由程式"):
            skip = True
            continue
        if s == _PROG_END:
            skip = False
            continue
        if not skip and not has_marks and (s.startswith("**反轉/延續線索") or s.startswith("**口徑與閾值")
                                           or s.startswith("**五條開盤路徑的證據骨架")
                                           or s.startswith("**派生指標")):
            skip = True          # 没有起止标记时的退化路径
            continue
        if not skip:
            out.append(ln)
    return "\n".join(out)


# 模块关键词 → 注入位置（按 ## 标题匹配）
_INJECT_KEYS = [("美股", ["隔夜", "美股"]), ("夜期", ["夜期", "期指"]), ("南向", ["南向"]),
                ("ADR", ["ADR"]), ("板塊", ["權重", "板塊"]),
                ("期權", ["期權", "持倉"]),  # v4.8：三系統/CCASS 退用 → 期權與大戶持倉
                ("預測", ["開盤預測", "預測總結"]),
                # v4.8.5：CCASS 重新開啟後漏咗注入鍵 → 張表永遠跌入「未能插入對應模組」附錄，
                # 模組 8 正文得返模型自己嘅講法（線上 45757805548 實測）。
                ("CCASS", ["CCASS"]),
                # v4.8.3：10D 日內執行層注入到模組 11（之前掛喺「系統」鍵 → 永遠跌入附錄，
                # 模型喺模組 10 睇唔到張表，就寫出「本期無 30 分鐘數據」呢種與 health 相反嘅講法）
                ("日內", ["開盤預測", "預測總結"])]


def _clean_content(text: str) -> str:
    """清掉模型输出里的替换字符/孤立代理对（实测标题出现「\ufffd 港股盤前市場簡報」乱码）。

    成因：LLM 返回的 emoji 有时是半个代理对（surrogate），拼进 md/html 就变成替换字符。
    我们不猜它原本是什么，直接删掉坏字符，保证标题与正文可读。
    """
    if not text:
        return text
    text = re.sub(r"[\ud800-\udfff]", "", text)          # 孤立代理对
    text = text.replace("\ufffd", "")                     # U+FFFD 替换字符
    text = re.sub(r"^\s*[\s]*\uFFFD+", "", text, flags=re.M)
    return text


def inject_tables(content: str, tables: dict[str, str]) -> tuple[str, list[str]]:
    """把程序生成的表格插到对应模块标题下方。返回 (新正文, 未能注入的表名)。

    v3.4 关键修正（实测 10-31 那次）：模型有时把模块标题写成 `### 1. …`（h3）而不是 `## 1.`，
    旧正则只认 `## 数字.` → **七张程序表格全部没插进去**，模型只能自己编表格与列
    （「今日预期观察方向」那种自制列、ADR 拼多多正文与表不一致、支持阻力层级乱，根子都在这里）。
    现在容忍 2–4 级标题；并对没匹配上的表做第二轮模糊注入。
    """
    if not tables:
        return content, []
    content = _clean_content(content)
    lines = content.split("\n")
    used: set[str] = set()
    out: list[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        # 正文里的字段路径剔除（表格行/标题/标记行不动，避免破坏表格与标题）
        if not ln.lstrip().startswith(("|", "<!--", "#", "`")):
            ln = _normalize_bullets(_strip_field_paths(ln))
        out.append(ln)
        m = re.match(r"^#{2,4}\s*\d+\.\s*(.+?)\s*$", ln.strip())
        if m:
            title = m.group(1)
            for key, keys in _INJECT_KEYS:
                tbl = tables.get(key)
                if not tbl or key in used:
                    continue
                if all(k.lower() in title.lower() for k in keys):
                    out.append("")
                    # v3.5：给程序注入块加起止标记，Discord 摘要据此剔除（正文里那些
                    # 「反轉/延續線索」「口徑與閾值」是给我们的、不是给读者的）
                    out.append(_PROG_BEGIN)
                    out.append(tbl)
                    out.append(_PROG_END)
                    out.append("")
                    used.add(key)
        i += 1
    # 第二轮：标题写法不规范（无编号/用了别的词）时，按关键词宽松匹配再插一次
    missed = [k for k in tables if k not in used]
    if missed:
        out2: list[str] = []
        for ln in out:
            out2.append(ln)
            m2 = re.match(r"^#{2,4}\s*(.+?)\s*$", ln.strip())
            if not m2:
                continue
            title = m2.group(1)
            for key in list(missed):
                for k in dict(_INJECT_KEYS).get(key, []):
                    if k.lower() in title.lower():
                        out2 += ["", _PROG_BEGIN, tables[key], _PROG_END, ""]
                        missed.remove(key)
                        used.add(key)
                        break
        out = out2
    missed = [k for k in tables if k not in used]
    return "\n".join(out), missed


_TODAY_MAP = (("今日開盤", "下一交易日開盤"), ("今日开盘", "下一交易日開盤"),
              ("今日焦點", "下一交易日焦點"), ("今日焦点", "下一交易日焦點"),
              ("今日重點觀察", "下一交易日重點觀察"), ("今日重點观察", "下一交易日重點觀察"),
              ("今日面臨", "下一交易日面臨"), ("今日面临", "下一交易日面臨"))


def _relabel_today(content: str, timing: dict) -> str:
    """非盘前窗采集时，模型照样写「今日開盤/今日焦點」（11-09 那次 5 处，被校验点名也不改）。
    校验只能提示、改不了正文，所以在渲染层做**定向替换**：只换这几个短语，
    「今日已收市」「今日盤中」这类指采集日的正确说法不动。
    """
    tm = timing or {}
    if tm.get("is_pre_open") or tm.get("hk_phase") == "pre_open":
        return content
    out = content
    for a, b in _TODAY_MAP:
        out = out.replace(a, b)
    return out


def render_markdown(content: str, reasoning: str, data: dict, output_dir) -> None:
    """輸出 briefing.md 與 reasoning.md（思考過程）。表格注入 + 缺数提示 + 溯源校验结果。"""
    date = data["briefing_date"]
    gap_lines = _collect_gaps(data)
    tables = build_tables(data)
    content = _relabel_today(content.strip(), data.get("timing") or {})
    content, missed = inject_tables(content, tables)

    tm = data.get("timing") or {}
    phase_label = {"pre_open": "盤前窗", "intraday": "恒指盤中", "post_close": "恒指收市後",
                   "non_session": "非交易日/休市", "closed_day": "非交易日"}.get(tm.get("hk_phase"), "未標注")
    # 「美股收市」这个词在美股盘中触发时是错的（实测 22:42 北京=10:42 ET，标着「美股收市 10:42AM EDT」）。
    _us_state = ((data.get("us_market") or {}).get("session_state") or "").strip()
    _us_lbl = "美股" + ({"盘中": "盤中", "交易中": "盤中", "已收盘": "收市", "已收市": "收市"}.get(_us_state, "收市"))
    _us_stamp = ((data.get("us_market") or {}).get("session_end_et") or "-")
    title = f"# 每日港股盤前簡報（{date}）"
    if tm.get("hk_phase") and tm["hk_phase"] != "pre_open":
        title = f"# 每日港股簡報（{date}，採集於{phase_label}）"
    md = (
        title + "\n\n"
        f"> 數據時點：港股 {data.get('last_trade_date', '-')} 收盤 ｜ {_us_lbl} {_us_stamp} ｜ 採集 {data.get('collected_at_utc', '-')}\n"
        f"> 採集時窗：{phase_label}（{tm.get('collected_local') or '-'}）｜ 美股盤後口徑：{tm.get('ah_status') or '-'} ｜ 本期預測對應交易日：{tm.get('target_date') or date}\n"
        f"> 生成方式：GitHub Actions（手動或外部定時器觸發）+ NVIDIA nemotron-3-ultra-550b-a55b\n"
        f"> 說明：文中數據表一律由程式產生並注入，模型僅作解讀；標記 suspect 的數據僅供參考\n\n"
    )
    if tm.get("note"):
        _extra = "；".join(x for x in (tm.get("ah_note"),
                                      tm.get("us_phase_note") if tm.get("us_phase") not in (None, "us_closed") else None)
                          if x)
        md += f"> **時窗說明：** {tm['note']}" + (f"（{_extra}）" if _extra else "") + "\n\n"
    if gap_lines:
        md += "**數據可用性提示：**\n\n" + "\n".join(f"- {g}" for g in gap_lines) + "\n\n---\n\n"
    vnotes = data.get("validation", {}).get("notes", [])
    vmissing = data.get("validation", {}).get("missing_modules", [])
    numcheck = data.get("validation", {}).get("number_check", [])
    if vnotes or vmissing or numcheck:
        items = []
        if vnotes:
            items += [f"數據異常：{n}" for n in vnotes]
        if numcheck:
            items += [f"數字溯源可疑：{n}" for n in numcheck[:8]]
        if vmissing:
            items += [f"缺少模組：{'、'.join(vmissing)}"]
        md += "\n> ⚠️ 本期校驗未完全通過：" + "；".join(items) + "\n"
    md += content + "\n"
    if missed:
        md += "\n---\n\n## 附錄：程式產生的關鍵數據表（未能插入對應模組）\n\n"
        for k in missed:
            md += f"### {k}\n\n{tables[k]}\n\n"
    review = (data.get("prediction_review") or {}).get("markdown")
    if review:
        md += "\n---\n\n" + review + "\n"
    # v4.3：三系統嘅回測／實盤附錄（含各系統最近交易與凍結參數）
    sapx = data.get("systems_appendix")
    if sapx:
        md += "\n---\n\n" + sapx + "\n"
    # v4.7：日內層最近重放單附錄（四角色：動量順做／獵人A順做／獵人B順做／獵人B反做）
    iapx = data.get("intraday_appendix")
    if iapx:
        md += "\n---\n\n" + iapx + "\n"
    if reasoning.strip():
        md += ("\n---\n\n<details><summary>模型思考過程（推理鏈，可展開）</summary>\n\n```\n"
               + reasoning.strip() + "\n```\n\n</details>\n")
    (output_dir / "briefing.md").write_text(md, encoding="utf-8")
    if reasoning.strip():
        (output_dir / "reasoning.md").write_text(reasoning.strip(), encoding="utf-8")


def _collect_gaps(data: dict) -> list[str]:
    """匯總本期數據暫缺的模組，供簡報頭部提示。"""
    gaps = []
    cs = data.get("cbbc_street") or {}
    st = cs.get("status")
    if st == "stale":
        gaps.append("牛熊證街貨分布：" + (cs.get("note") or "用緊上一個成功日嘅值"))
    elif st != "ok":
        gaps.append("牛熊證街貨分布：數據暫缺（" + (cs.get("note", "無免費穩定接口") or "") + "）")
        if cs.get("attempts"):
            gaps.append("　└ 已試過嘅源：" + "；".join(str(a).split("/")[-1][:60] for a in cs["attempts"][:3]))
    cc = data.get("ccass", {}).get("status")
    if cc != "ok":
        gaps.append("CCASS 持倉：數據暫缺（" + (data.get("ccass", {}).get("note", "接口不可用") or "") + "）")
    elif (data.get("ccass_diff") or {}).get("status") != "ok":
        gaps.append("CCASS 增減倉差分：" + ((data.get("ccass_diff") or {}).get("note") or "尚無可差分快照"))
    if not data.get("rates_assets", {}).get("yields"):
        gaps.append("美債收益率：數據暫缺")
    if not (data.get("southbound") or {}).get("latest") and not (data.get("southbound") or {}).get("today"):
        sb_note = data.get("southbound", {}).get("note") or "接口暫不可用"
        gaps.append(f"南向資金：數據暫缺（{sb_note}）")
    if not data.get("futures", {}).get("futures"):
        gaps.append("恒指期貨/夜期：數據暫缺")
    if not (data.get("global") or {}).get("asia"):
        gaps.append("亚太指數（日經/KOSPI/台股）：數據暫缺（"
                    + ((data.get("global") or {}).get("note") or "東財與 yfinance 均無回傳") + "）")
    if not (data.get("us_futures") or {}).get("futures"):
        gaps.append("美股期指（ES/NQ/YM）：數據暫缺")
    ah = data.get("us_afterhours") or {}
    if ah.get("status") == "missing":
        gaps.append("美股盤後（after-hours）：本期暫缺（源無回傳/限流；指數層請看期指）")
    elif ah.get("status") == "partial":
        gaps.append("美股盤後：部分標的無盤後報價（OTC ADR 無正式盤後時段屬正常）")
    for note in data.get("validation", {}).get("notes", []):
        # 时窗/口径类说明不是「数据异常」，不该都挂 suspect（实测把 --no-llm 试跑也标成异常）
        if note.startswith(("採集時刻", "美股時窗", "美股盤后可能", "--no-llm", "派生指標")):
            gaps.append(f"時窗/口徑：{note}")
        else:
            gaps.append(f"數據校驗：{note}（標記為 suspect，請謹慎引用）")
    for m in data.get("validation", {}).get("missing_modules", []):
        gaps.append(f"輸出校驗：缺少模組「{m}」（模型未生成該章節）")
    return gaps


# --------------------------------------------------------------------------
# HTML 输出
# --------------------------------------------------------------------------
def render_html(data: dict, content: str, output_dir) -> None:
    date = data["briefing_date"]
    tables = build_tables(data)
    content = _relabel_today(content.strip(), data.get("timing") or {})
    content, missed = inject_tables(content, tables)
    charts_js = _build_charts_js(data, tables)
    # v4.3：附錄（預測回填 + 散戶反指 + 三系統回測/實盤）以前只進 briefing.md，
    #       網頁看不到 → 現在兩者都渲染。
    _apx = []
    _rev = (data.get("prediction_review") or {}).get("markdown")
    if _rev:
        _apx.append(_rev)
    if data.get("systems_appendix"):
        _apx.append(data["systems_appendix"])
    if data.get("intraday_appendix"):
        _apx.append(data["intraday_appendix"])
    if _apx:
        content += "\n\n---\n\n" + "\n\n---\n\n".join(_apx)
    # v3.9：新增「恒指 × 牛熊街货档位」叠加图（放最前），原条形图保留在后面
    _ov_opt, _ov_note = _street_overlay_option(data)
    _ov_box = (
        '<div class="chart-box wide"><h3>恒指日 K（約一年，陰陽燭）× 牛熊證街貨檔位：'
        '橫線＝收回價區間（線粗＝街貨多，口徑為「相對期指張數」），加粗虛線＝離現貨最近的街貨前三重貨帶＝攻擊目標；'
        '可拖動下方滑塊或滾輪放大看每一根</h3>'
        '<div id="chart_overlay" class="chart tall"></div>'
        f'<p class="note">{_ov_note}</p></div>\n    '
        if _ov_opt else "")
    _tgt = ((data.get("timing") or {}).get("target_date") or date)
    body_html = _md_to_html(content)
    if missed:
        extra = "\n\n".join(f"### {k}\n\n{tables[k]}" for k in missed)
        body_html += "\n<hr><h2>附錄：程式產生的關鍵數據表</h2>\n" + _md_to_html(extra)
    sess = ((data.get("us_market") or {}).get("session_end_et") or "-")
    _uss = ((data.get("us_market") or {}).get("session_state") or "").strip()
    _uslbl = "美股" + {"盘中": "盤中", "交易中": "盤中", "已收盘": "收市", "已收市": "收市"}.get(_uss, "收市")
    html = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>港股盤前簡報 {date}</title>
<script src="{ECHARTS_CDN}"></script>
<script>if(!window.echarts){{document.write('<scr'+'ipt src="https://registry.npmmirror.com/echarts/5/files/dist/echarts.min.js"><\/scr'+'ipt>');}}</script>
<script>if(!window.echarts){{document.write('<scr'+'ipt src="https://cdnjs.cloudflare.com/ajax/libs/echarts/5.5.1/echarts.min.js"><\/scr'+'ipt>');}}</script>
<style>
  body {{ font-family: -apple-system, "Microsoft JhengHei", "PingFang TC", "Noto Sans TC", sans-serif; margin: 0; background: #F9FAFB; color: #111827; }}
  .wrap {{ max-width: 1080px; margin: 0 auto; padding: 24px 16px 64px; }}
  h1 {{ font-size: 22px; }}
  .charts {{ display: flex; flex-wrap: wrap; gap: 16px; margin: 20px 0; }}
  .chart-box {{ background: #fff; border: 1px solid #E5E7EB; border-radius: 8px; padding: 8px; flex: 1 1 46%; min-width: 340px; }}
  .chart-box h3 {{ font-size: 14px; margin: 6px 10px; color: #374151; }}
  .chart {{ width: 100%; height: 420px; }}
  .chart-box.wide {{ flex: 1 1 100%; }}
  .chart.tall {{ height: 520px; }}
  .briefing {{ background: #fff; border: 1px solid #E5E7EB; border-radius: 8px; padding: 16px 24px; line-height: 1.75; }}
  .briefing h2 {{ font-size: 18px; margin: 20px 0 8px; border-left: 4px solid #2563EB; padding-left: 10px; }}
  .briefing h3 {{ font-size: 15px; }}
  .briefing pre {{ background: #F3F4F6; padding: 10px 14px; border-radius: 6px; overflow-x: auto; }}
  .briefing code {{ background: #F3F4F6; padding: 1px 5px; border-radius: 4px; }}
  .briefing table {{ border-collapse: collapse; margin: 10px 0; font-size: 13px; width: 100%; }}
  .briefing th, .briefing td {{ border: 1px solid #E5E7EB; padding: 6px 8px; text-align: right; }}
  .briefing th:first-child, .briefing td:first-child {{ text-align: left; }}
  .briefing blockquote {{ margin: 0; padding: 4px 14px; border-left: 4px solid #D1D5DB; color: #6B7280; }}
  .note {{ color: #6B7280; font-size: 13px; }}
  .cerr {{ color: #B91C1C; font-size: 13px; padding: 16px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>每日港股盤前簡報（{date} 採集{'' if _tgt == date else f'，預測 {_tgt} 交易日'}）</h1>
  <p class="note">數據時點：港股 {data.get('last_trade_date', '-')} 收盤 ｜ {_uslbl} {sess} ｜ 採集 {data.get('collected_at_utc', '-')} ｜ 採集時窗 {((data.get('timing') or {}).get('hk_phase') or '-')} ｜ 預測對應交易日 {((data.get('timing') or {}).get('target_date') or date)} ｜ 生成：NVIDIA nemotron-3-ultra-550b-a55b</p>
  <div class="charts">
    {_ov_box}<div class="chart-box"><h3>恒指牛熊證街貨分布（收回價指數區間 高→低，牛藍/熊紅）</h3><div id="chart_street" class="chart"></div></div>
    <div class="chart-box"><h3>恒指 / 恒生科技收盤走勢（期現基差見圖內註記，只有最新一期）</h3><div id="chart_trend" class="chart"></div></div>
    <div class="chart-box"><h3>ADR 折溢價：常規盤 vs 延展時段（口徑見表內標注）</h3><div id="chart_adr" class="chart"></div></div>
    <div class="chart-box"><h3>美股七巨頭：常規盤漲幅 vs 延展時段漲幅</h3><div id="chart_ah" class="chart"></div></div>
    <div class="chart-box"><h3>南向資金逐日淨買入（合計；零軸以上=淨流入，以下=淨流出）</h3><div id="chart_south" class="chart"></div></div>
    <div class="chart-box"><h3>恒指牛熊街貨六日趨勢（舊→新；牛藍/熊紅，判殺牛/殺熊擁擠方向）</h3><div id="chart_cbbc6" class="chart"></div></div>
    <div class="chart-box"><h3>恒指逐日「開盤跳空」vs「收盤較開盤」（反轉判定口徑：跳空方向與日內方向相反，且兩者幅度均 &gt;30 點）</h3><div id="chart_path" class="chart"></div></div>
    <!-- v4.8：「三系統＋綜合累積贏輸點數」圖表已取消（三系統技術分析預設退出簡報） -->
  </div>
  <div class="briefing">
{body_html}
  </div>
  <p class="note">本簡報由自動數據採集與模型生成，僅供研究參考，不構成投資建議。</p>
</div>
<script>
(function() {{
  if (!window.echarts) {{
    document.querySelectorAll('.chart').forEach(function (el) {{
      el.innerHTML = '<div style="padding:28px 16px;color:#6B7280;font-size:13px">'
        + '圖表庫（ECharts）未能載入（三個 CDN 都連不到；內地下 jsDelivr/cdnjs 常被擋）。'
        + '請連網後刷新本頁；或直接看正文與附件 briefing.md 裡的數據表（數字都在）。</div>';
    }});
    return;
  }}
  var CHARTS = [];
{charts_js}
  window.addEventListener('resize', function () {{ CHARTS.forEach(function (c) {{ c.resize(); }}); }});
}})();
</script>
</body>
</html>
"""
    (output_dir / "briefing.html").write_text(html, encoding="utf-8")


def _inline(s: str) -> str:
    """行内 Markdown 转换：加粗/斜体/行内代码。

    顺序敏感：`**` 必须先于 `*`，否则 `**加粗**` 会被单星号规则吃掉；
    行内代码 `xxx` 最后处理，且不进入 code block（调用方保证）。
    """
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"\*(.+?)\*", r"<em>\1</em>", s)
    s = re.sub(r"`([^`]+?)`", r"<code>\1</code>", s)
    return s


def _md_to_html(md: str) -> str:
    """轻量 Markdown → HTML（标题/加粗/斜体/列表/表格/代码块/引用/分隔线），无第三方依赖。"""
    lines = md.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    in_code = False
    in_list = False
    while i < n:
        line = lines[i]
        if line.strip().startswith("<!--"):
            out.append("<!-- auto table marker -->")
            i += 1
            continue
        if line.strip().startswith("```"):
            if in_list:
                out.append("</ul>")
                in_list = False
            if not in_code:
                out.append("<pre><code>")
                in_code = True
            else:
                out.append("</code></pre>")
                in_code = False
            i += 1
            continue
        if in_code:
            out.append(line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
            i += 1
            continue
        if line.strip().startswith("|") and i + 1 < n and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            if in_list:
                out.append("</ul>")
                in_list = False
            header = [c.strip() for c in line.strip().strip("|").split("|")]
            out.append("<table><thead><tr>" + "".join(f"<th>{_inline(h)}</th>" for h in header) + "</tr></thead><tbody>")
            i += 2
            while i < n and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                out.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in cells) + "</tr>")
                i += 1
            out.append("</tbody></table>")
            continue
        s = line
        s = re.sub(r"^######\s+", "<h6>", s)
        s = re.sub(r"^#####\s+", "<h5>", s)
        s = re.sub(r"^####\s+", "<h4>", s)
        s = re.sub(r"^###\s+", "<h3>", s)
        s = re.sub(r"^##\s+", "<h2>", s)
        s = re.sub(r"^#\s+", "<h3>", s)  # 简报正文不用一级标题
        s = _inline(s)
        m = re.match(r"^(<h[2-6]>)(.*)$", s)
        if m:
            s = m.group(1) + m.group(2) + m.group(1).replace("<", "</")
        if s.startswith("<h"):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(s)
        elif s.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append("<li>" + s[2:] + "</li>")
        elif s.startswith("> "):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append("<blockquote>" + s[2:] + "</blockquote>")
        elif s.strip() == "---":
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append("<hr>")
        elif s.strip() == "":
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append("")
        else:
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append("<p>" + s + "</p>")
        i += 1
    if in_code:
        out.append("</code></pre>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


# --------------------------------------------------------------------------
# ECharts
# --------------------------------------------------------------------------
def _fnum(s):
    """浮点安全的取数（v3.9）。注意本模块原有的 _num 只走 int(str(...))，
    对 24481.86 这类价格会返回 None —— 叠加图取收盘价/现价必须用这个。"""
    try:
        if s is None or isinstance(s, bool):
            return None
        return float(str(s).replace(",", "").replace("%", ""))
    except (TypeError, ValueError):
        return None


def _norm_street_bands(rows: Any) -> list:
    """把牛熊街货档位统一成 [{band_low, band, oi}]（源格式是 [[100 点档位下沿, 张数], …]）。"""
    outb: list = []
    for r in rows or []:
        k = v = None
        if isinstance(r, dict):
            k = r.get("band") or r.get("strike") or r.get("low")
            v = r.get("oi") if r.get("oi") is not None else r.get("count")
            k = str(k).split("-")[0] if k is not None else None
        elif isinstance(r, (list, tuple)) and len(r) >= 2:
            k, v = r[0], r[1]
        k2, v2 = _fnum(k), _fnum(v)
        if k2 and v2 is not None:
            low = int(k2) // 100 * 100
            outb.append({"band_low": low, "band": f"{low}-{low + 99}", "oi": float(v2)})
    return outb


def _street_overlay_option(data: dict):
    """v3.9 新显示模式：把牛熊街货档位叠加在恒指收市走势上（用户要求）。

    读法：横线＝该 100 点档位的中点（牛蓝／熊红，线宽随张数增加）；浅色区间底色＝该侧张数前三的
    重货带；**加粗虚线＋「攻擊目標」标签＝该侧重货带里离现价最近的一档**——牛证在现价下方（回落至此
    易杀牛）、熊证在现价上方（上破至此易杀熊），因为离得近的重货带更容易被当成靶子。
    v3.9.5（用户反馈「多余的实线挡住字」）：默认只画重货档（该侧前三＋攻击目标）与現貨線，其余档位
    只在脚注列数字；标签还会按优先级避让，同侧隔得太近就不写字（线仍画）。
    返回 (option, 脚注文字)；数据不足时返回 (None, "")。
    """
    st = ((data.get("derived") or {}).get("structure") or {})
    cs = data.get("cbbc_street") or {}
    if cs.get("status") not in ("ok", "stale"):
        return None, ""
    hist = ((data.get("hsi_history") or {}).get("HSI")) or []
    rows = [r for r in hist if _fnum(r.get("close")) is not None]
    bull = st.get("bull_bands") or _norm_street_bands(cs.get("bull"))
    bear = st.get("bear_bands") or _norm_street_bands(cs.get("bear"))
    if len(rows) < 3 or not (bull or bear):
        return None, ""
    dates = [r.get("date") for r in rows]
    closes = [float(_fnum(r.get("close"))) for r in rows]
    # v3.9.2：改用阴阳烛（用户要求「起码近一年走势 + 牛熊分布线画在上面」）。
    # ECharts candlestick 的数据顺序是 [开, 收, 低, 高]；缺 open/high/low 的行退化成四价同值
    # （不会画错，只是那根看不出实体/影线）。
    kline = []
    for r in rows:
        c = float(_fnum(r.get("close")))
        o, hi_, lo_ = _fnum(r.get("open")), _fnum(r.get("high")), _fnum(r.get("low"))
        kline.append([o if o is not None else c, c, lo_ if lo_ is not None else c,
                      hi_ if hi_ is not None else c])
    fut = (data.get("futures") or {}).get("hsi_cash") or {}
    spot = _fnum(fut.get("last")) or closes[-1]
    bull_top = sorted(bull, key=lambda b: b["oi"], reverse=True)[:3]
    bear_top = sorted(bear, key=lambda b: b["oi"], reverse=True)[:3]
    heavy = bull_top + bear_top
    lows = [k[2] for k in kline]
    highs = [k[3] for k in kline]
    # 纵轴 = 「整段价格区间」与「所有街货档位」的并集：一年区间通常 5,000 点以上，档位都在现价附近，
    # 并集基本等于一年区间；这样保证每一档街货都能画上线（用户要的就是「分布线画在走势图上」）。
    band_mids = [b["band_low"] + 50 for b in (bull + bear)]
    lo_all = min(lows + [float(spot)] + band_mids)
    hi_all = max(highs + [float(spot)] + band_mids)
    pad = max(120.0, (hi_all - lo_all) * 0.02)
    ymin, ymax = lo_all - pad, hi_all + pad
    inside = [b for b in (bull + bear) if ymin <= b["band_low"] + 50 <= ymax]
    outside_heavy = [b for b in heavy if not (ymin <= b["band_low"] + 50 <= ymax)]

    max_oi = max([b["oi"] for b in inside] + [1.0])
    atk = {(st.get("attack_bull") or {}).get("band"), (st.get("attack_bear") or {}).get("band")}
    top_bands = {b["band"] for b in (bull_top + bear_top)}
    top_oi = {"bull": max([b["oi"] for b in bull_top] or [0.0]),
              "bear": max([b["oi"] for b in bear_top] or [0.0])}

    def _prio(b):
        """标签优先级：攻擊目標 > 该侧张数第一 > 其余重货档 > 非重货档（只在 all 模式出现）。"""
        if b["band"] in atk:
            return 3
        side = "bull" if b in bull else "bear"
        if abs(b["oi"] - top_oi[side]) < 1e-9:
            return 2
        return 1

    # v3.9.5（用户反馈：「多余的实线可以不用显示，只显示重货区的几条」）：
    # 一年尺度下 y 窗口常有 5,800 点，100 点的档位只隔 7~8px，21 条实线连成一片，
    # 标签互相压字、线也把蜡烛上的数字糊掉 → 默认只画重货档（该侧前三＋攻击目标）与現貨線，
    # 其余档位的张数照旧在脚注逐档列出（_band_list）。想全画：HSI_OVERLAY_LINE_MODE=all。
    line_mode = str(getattr(config, "HSI_OVERLAY_LINE_MODE", "heavy")).strip().lower()
    drawn = [b for b in inside
             if line_mode == "all" or b["band"] in top_bands or b["band"] in atk]
    # 标签避让：按优先级依次占位，同侧两条标签太近（< 15px）就把后者留空（线仍画，悬停可看数字），
    # 并在脚注点名，免得读者以为漏了一档。
    plot_px = float(getattr(config, "HSI_OVERLAY_PLOT_PX", 432))
    min_px = float(getattr(config, "HSI_OVERLAY_LABEL_MIN_PX", 15))
    px_per_pt = plot_px / max(1.0, ymax - ymin)
    taken = {"bull": [], "bear": []}
    hidden: list = []
    ml_data = []
    for b in sorted(drawn, key=lambda x: (-_prio(x), -x["oi"])):
        mid = b["band_low"] + 50
        side = "bull" if b in bull else "bear"
        is_atk = b["band"] in atk
        col = config.CHART_STYLE["bull_color" if side == "bull" else "bear_color"]
        ypx = (ymax - mid) * px_per_pt
        show_lab = all(abs(ypx - t) >= min_px for t in taken[side])
        if show_lab:
            taken[side].append(ypx)
        else:
            hidden.append(b)
        ml_data.append({
            "yAxis": mid,
            "lineStyle": {"color": col,
                          "width": (3.6 if is_atk else 1.2 + 2.4 * (b["oi"] / max_oi)),
                          "type": ("dashed" if is_atk else "solid"),
                          "opacity": 0.95 if is_atk else 0.8},
            "label": {
                "show": show_lab,
                "position": ("insideStartTop" if side == "bull" else "insideEndTop"),
                "fontSize": 11,
                "fontWeight": ("bold" if is_atk else "normal"),
                "color": col,
                # 白底＋细边框：字压在蜡烛上也能读（用户反馈「字看不清」）
                "backgroundColor": "rgba(255,255,255,0.85)",
                "borderColor": col, "borderWidth": 0.6, "borderRadius": 2,
                "padding": [2, 4],
                "formatter": (f"{'攻擊目標 ' if is_atk else ''}"
                              f"{'牛' if side == 'bull' else '熊'} {b['band']}｜{b['oi']:,.0f} 張"
                              f"｜距現貨 {mid - spot:+,.0f}"),
            },
        })
    ml_data.sort(key=lambda m: m["yAxis"], reverse=True)
    # 重货带底色提示（该侧张数前三，且在窗口内）。
    # v3.9.3 修正：markArea 的 data 必须是**成对两点**的写法 [[{yAxis:下沿},{yAxis:上沿}], …]；
    # 之前写成 [{"yAxis":[lo,hi]}] 会让 ECharts 5 抛 "Cannot read properties of undefined
    # (reading 'coord')"，而且因为所有图表在同一段 script 里顺序 init，一个抛错 → 后面六个图表
    # 全部空白（11-09 用户截图就是这样）。用 SSR 复现确认（scripts/check_charts.mjs）。
    # v3.9.4：一年尺度下 y 窗口常有 ~5,800 点，100 点的档位只占高度 1.7%，底色几乎看不见。
    # 于是底色高度取 max(100, 窗口的 2%)，并给「该侧张数第一」的重货带更高的不透明度＋描边，
    # 让读者一眼看到最厚的那一块在哪里。
    band_h = int(round(max(100.0, (ymax - ymin) * 0.02) / 5.0) * 5)
    ar = []
    for b in heavy:
        if not (ymin <= b["band_low"] + 50 <= ymax):
            continue
        side2 = "bull" if b in bull_top else "bear"
        col = config.CHART_STYLE["bull_color" if side2 == "bull" else "bear_color"]
        heaviest = abs(b["oi"] - top_oi[side2]) < 1e-9
        ar.append([{"yAxis": b["band_low"],
                    "itemStyle": {"color": col,
                                  "opacity": 0.18 if heaviest else 0.11,
                                  "borderColor": col,
                                  "borderWidth": 1.2 if heaviest else 0.6}},
                   {"yAxis": b["band_low"] + band_h}])

    # v3.9.4：260 根蜡烛挤在一张图里每根只有 ~4px，街货线与重货带会被压糊 →
    # 默认只显示最近 HSI_OVERLAY_ZOOM_BARS 根（滑块/滚轮仍可拉回整年）。
    zb = int(getattr(config, "HSI_OVERLAY_ZOOM_BARS", 120))
    zstart = 0 if len(kline) <= zb else round(100.0 * (1.0 - zb / float(len(kline))), 1)

    option: dict[str, Any] = {
        "title": {"text": "", "show": False},
        "grid": {"left": 74, "right": 92, "top": 26, "bottom": 62},
        # 不写 formatter：ECharts 对 candlestick 的默认 tooltip 就是 开/收/低/高；
        # 写 "function(...)" 只会被 JSON 变成字符串、当成文字打印出来（见 _sanitize_option）。
        "tooltip": {"trigger": "axis", "confine": True, "axisPointer": {"type": "cross"}},
        "xAxis": {"type": "category", "data": dates, "boundaryGap": True,
                  "axisLine": {"lineStyle": {"color": "#9CA3AF"}},
                  "axisLabel": {"fontSize": 10, "interval": "auto"}},
        "yAxis": {"type": "value", "min": round(ymin, 0), "max": round(ymax, 0),
                  "scale": True, "axisLabel": {"fontSize": 10},
                  "splitLine": {"lineStyle": {"color": "#EEEEEE"}}},
        # 默认聚焦最近 zb 根（其余留在窗口里，用滑块/滚轮可拉回整年并看到每一根阴阳烛）。
        # filterMode:'none' 保证 x 轴缩放时不会把街货横线/底色这些 y 向元素过滤掉。
        "dataZoom": [{"type": "inside", "start": zstart, "end": 100},
                     {"type": "slider", "height": 16, "bottom": 10, "start": zstart, "end": 100,
                      "filterMode": "none"}],
        "series": [{
            "name": "恒指日 K", "type": "candlestick", "data": kline,
            # 中性色（涨＝空心、跌＝实心深灰）：蓝/红留给牛/熊街货线，避免撞色误读
            "itemStyle": {"color": "#FFFFFF", "color0": "#374151",
                          "borderColor": "#374151", "borderColor0": "#374151"},
            "markLine": {"silent": True, "symbol": "none",
                         "data": ([{"yAxis": float(spot),
                                    "lineStyle": {"color": "#111827", "width": 1, "type": "dotted"},
                                    "label": {"show": True, "position": "insideEndBottom",
                                              "fontSize": 10, "color": "#111827",
                                              "formatter": f"現貨 {float(spot):,.0f}"}}] + ml_data)},
            "markArea": {"silent": True, "data": ar},
        }],
    }
    notes = [f"蠟燭圖＝恒指日 K（共 {len(kline)} 根，約一年；預設顯示最近 {min(zb, len(kline))} 根，"
             "漲＝空心、跌＝實心；下方滑塊或滾輪可拉回整年看每一根）；"]
    px100 = 100.0 * px_per_pt
    if line_mode == "all":
        notes.append(f"橫線＝牛熊證收回價 100 點區間的中點（全部 {len(drawn)} 檔都画，線粗＝張數多）；")
    else:
        notes.append(f"橫線＝**只画該側張數前三的重貨檔與攻擊目標（共 {len(drawn)} 條）**，其餘 "
                     f"{max(0, len(inside) - len(drawn))} 檔不画線：一年尺度下 100 點的檔位在圖上只隔約 "
                     f"{px100:.1f} 像素，線多會互相壓字、也糊住蠟燭上的數字（要全画設 HSI_OVERLAY_LINE_MODE=all）；")
    notes.append(f"底色帶＝該側張數前三的重貨帶（帶高約 {band_h} 點，該側最厚的一塊底色更深並有描邊）；")
    if hidden:
        notes.append("圖中因位置太近只画線未標字的档位："
                     + "、".join(f"{('牛' if b in bull else '熊')} {b['band']}（{b['oi']:,.0f} 張）"
                                 for b in hidden) + "；")
    ab, abe = st.get("attack_bull"), st.get("attack_bear")
    if ab:
        notes.append(f"牛證攻擊目標 {ab['band']}（{ab['oi']:,.0f} 張，距現貨 {ab['dist_pts']:+,.0f} 點，"
                     f"回落至此易殺牛）；")
    if abe:
        notes.append(f"熊證攻擊目標 {abe['band']}（{abe['oi']:,.0f} 張，距現貨 {abe['dist_pts']:+,.0f} 點，"
                     f"上破至此易殺熊）；")
    if outside_heavy:
        notes.append("超出本圖縱軸範圍、未画線的重貨帶："
                     + "、".join(f"{('牛' if b in bull_top else '熊')} {b['band']}（{b['oi']:,.0f} 張）"
                                for b in outside_heavy) + "；")
    def _band_list(rows_, side_label):
        items = sorted([b for b in rows_ if ymin <= b["band_low"] + 50 <= ymax],
                       key=lambda b: b["band_low"], reverse=True)
        if not items:
            return ""
        return (f"{side_label}（由高到低，張數）："
                + " · ".join(f"{b['band_low']:,}/{b['oi']:,.0f}" for b in items))
    _lst = "；".join(x for x in (_band_list(bull, "牛證線"), _band_list(bear, "熊證線")) if x)
    if _lst:
        notes.append(_lst + "。")
    notes.append(f"街貨口徑＝**相對期指張數**（按恒指期貨合約歸一，唔係牛熊證實際張數；恒生官網口徑）；"
                 f"數據為收市後 T+1 披露（數據日 {cs.get('date') or '-'}），全场占比 "
                 f"{cs.get('ratio') or '—'}。位置描述只说明「哪边离得近」，不构成方向预测。")
    return option, " ".join(notes)


# 静态图（Discord 附件）用的文件名；scripts/render_chart_png.cjs 读它。
CHART_PNG_SPEC = "chart_overlay.json"


def write_overlay_spec(data: dict, output_dir) -> Optional[Path]:
    """v4.0：把叠加图**同一份** option 落成 JSON，交给 node 脚本渲成 PNG 发到 Discord。

    为什么单独落一份 JSON：网页里的 option 是嵌在 JS 里的，让 node 去 html 里抓容易受模板改动影响；
    直接落一份纯 JSON，渲染脚本只认这份数据，出问题时两边都能单独查。
    静态图与网页版的差异只有三处（其余完全同源）：去掉 dataZoom 滑块（静态图拖不动，整年蜡烛全画）、
    把省下的底部空间给绘图区、标题与「攻擊目標」那行短结论用 ECharts title 画在图内。
    """
    option, _full_note = _street_overlay_option(data)
    if not option:
        return None
    fam = config.CHART_PNG_CJK_FAMILY
    spec_opt = _sanitize_option(copy.deepcopy(option), "overlay_png")
    spec_opt["dataZoom"] = []
    spec_opt["grid"] = {"left": 78, "right": 96, "top": 78, "bottom": 34}
    spec_opt["textStyle"] = {"fontFamily": fam}
    # 短结论直接从 markLine 标签里取（同源，不再重算一遍，免得两边口径不一致）
    atk: list[str] = []
    for ser in spec_opt.get("series", []):
        for m in ((ser.get("markLine") or {}).get("data") or []):
            fmt = str(((m.get("label") or {}) or {}).get("formatter") or "")
            if fmt.startswith("攻擊目標"):
                atk.append(fmt.replace("攻擊目標 ", ""))
    sub = "  ｜  ".join(atk) if atk else "攻擊目標＝離現貨最近的張數前三重貨帶（虛線加粗）"
    spec_opt["title"] = {
        "text": "恒指日 K（近一年）× 牛熊證街貨：重貨區與攻擊目標",
        "subtext": ("只画該側張數前三的重貨檔＋攻擊目標（虛線加粗）；藍＝牛證、紅＝熊證；"
                    "張數為 T+1 披露。" + sub)[:230],
        "left": 10, "top": 8,
        "textStyle": {"fontSize": 17, "fontWeight": "bold", "color": "#111827", "fontFamily": fam},
        "subtextStyle": {"fontSize": 12, "color": "#4B5563", "fontFamily": fam},
    }
    spec_opt["title"] = _sanitize_option(spec_opt["title"], "overlay_png_title")
    spec = {
        "date": data.get("briefing_date"),
        "width": config.CHART_PNG_WIDTH,
        "height": config.CHART_PNG_HEIGHT,
        "scale": config.CHART_PNG_SCALE,
        "family": fam,
        "option": spec_opt,
    }
    fp = Path(output_dir) / CHART_PNG_SPEC
    try:
        fp.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log.warning("寫 %s 失敗：%s", CHART_PNG_SPEC, e)
        return None
    return fp


def _build_charts_js(data: dict, tables: Optional[dict] = None) -> str:
    street = data.get("cbbc_street", {})
    hist = data.get("hsi_history", {})
    fut = data.get("futures", {})
    js: list[str] = []

    # ---- 图1：牛熊街货双向条形图 ----
    # v4.8.7：源失效但有用得上嘅缓存值（status=stale）時，圖照樣畫，唔准因為一個 status 就整塊消失
    bull = street.get("bull", []) if street.get("status") in ("ok", "stale") else []
    bear = street.get("bear", []) if street.get("status") in ("ok", "stale") else []
    spot = None
    if fut and fut.get("hsi_cash"):
        spot = fut["hsi_cash"].get("last")
    if bull or bear:
        bands: dict[int, dict] = {}
        for strike, oi in bull:
            bands.setdefault(int(strike), {"bull": 0.0, "bear": 0.0})["bull"] = float(oi)
        for strike, oi in bear:
            bands.setdefault(int(strike), {"bull": 0.0, "bear": 0.0})["bear"] = float(oi)
        strikes = sorted(bands.keys())
        # v3.3（fix.txt 三.1/2/3）：类目轴只列出「有街货」的区间会让现货落在被省略的档位上
        # （实测 23294 落在 23300/23200/23100/23000 全被跳过，图上还写「超出圖表區間」）。
        # 现在补齐 100 点一档的空区间，并把现货 ±1500 点以外的档位裁掉；inverse:true 让高档位在上。
        lo, hi = strikes[0] // 100 * 100, strikes[-1] // 100 * 100
        if spot is not None:
            lo, hi = max(lo, int(spot) - 1500), min(hi, int(spot) + 1500)
            lo, hi = lo // 100 * 100, hi // 100 * 100
        full = list(range(hi, lo - 1, -100))          # 高 → 低
        if len(full) > 40:
            full = full[:40]
        bull_vals = [bands.get(s, {"bull": 0.0})["bull"] for s in full]
        bear_vals = [-bands.get(s, {"bear": 0.0})["bear"] for s in full]
        cat = [f"{s}-{s + 99}" for s in full]
        option: dict[str, Any] = {
            # v3.9.3：不再写 formatter 函数（JSON 序列化后只是字符串，会被当文字打印）。
            # 默认 tooltip 会列出两个系列，熊證一侧本来就是负值 → 轴名直接说明这一点。
            "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
            "legend": {"data": ["牛證街貨", "熊證街貨"], "top": 0},
            "grid": {"left": 80, "right": 80, "top": 32, "bottom": 40},
            "xAxis": {"type": "value", "name": "街貨量（熊證以負值畫在左側）"},
            "yAxis": {"type": "category", "data": cat, "name": "收回價區間", "inverse": True,
                      "axisLabel": {"interval": 0, "fontSize": 10}},
            "series": [
                {"name": "牛證街貨", "type": "bar", "data": bull_vals,
                 "itemStyle": {"color": config.CHART_STYLE["bull_color"]}, "stack": "s"},
                {"name": "熊證街貨", "type": "bar", "data": bear_vals,
                 "itemStyle": {"color": config.CHART_STYLE["bear_color"]}, "stack": "s"},
            ],
        }
        if spot is not None:
            target_band = next((f"{s}-{s + 99}" for s in full if s <= spot < s + 100), None)
            mark = {
                "silent": True, "symbol": "none",
                "lineStyle": {"color": config.CHART_STYLE["spot_color"], "type": "dashed", "width": 1},
                # v3.4（fix.txt 三.2）：类目轴上的 markLine 只能落在档位中心，label 必须说明这一点，
                # 否则读者会以为线精确画在 23,294。
                "label": {"formatter": (f"現貨 {spot:,.0f}（落在 {target_band} 檔，線畫在檔位中心）"
                                        if target_band else f"現貨 {spot:,.0f}"),
                          "position": "insideEndTop"},
            }
            if target_band:
                # markLine 必须有 data 坐标，否则只画 label 不画线（fix.txt 三.3）
                mark["data"] = [{"yAxis": target_band}]
            else:
                mark["data"] = [{"yAxis": cat[0]}]
                mark["label"]["formatter"] = f"現貨 {spot:,.0f}（在本圖展示區間之外）"
            option["series"][0]["markLine"] = mark
        if street.get("status") == "stale":
            # 用缓存值嘅时候要喺張圖上面直接講明數據日，唔准睇落似當日值
            option["title"] = {"text": f"⚠️ 源本期取唔到：以下為數據日 {street.get('date')} 嘅最近可用值",
                               "left": "center", "top": 0, "textStyle": {"fontSize": 11, "color": "#c00"}}
            option["legend"]["top"] = 22
            option["grid"]["top"] = 48
        js.append(_echarts_init("chart_street", option))
    else:
        js.append(_echarts_init("chart_street", {
            "title": {"text": "牛熊街貨數據暫缺（" + (street.get("note") or "接口暫不可用") + "）",
                      "left": "center", "top": "middle", "textStyle": {"fontSize": 13, "color": "#9CA3AF"}},
            "xAxis": {"type": "value", "show": False},
            "yAxis": {"type": "category", "show": False},
            "series": [],
        }))

    # ---- 图1b（v3.9）：恒指收市 × 牛熊街货档位（叠加显示，攻击目标加粗虚线）----
    _ov, _ = _street_overlay_option(data)
    if _ov:
        js.append(_echarts_init("chart_overlay", _ov))

    # ---- 图2：恒指/恒生科技收盘走势（v3.3：日 K 已扩到 12 根；基差只有一个现值，不再挂进每日 tooltip） ----
    # v3.9.2：日 K 现在是一年（260 根）。这张「恒指 vs 恒生科技」对比图裁到最近 60 根，
    # 免得 260 个点在 46% 宽的小卡片里糊成一团；整年看盘请用上面的叠加图（可缩放）。
    _tb = int(getattr(config, "HSI_TREND_CHART_BARS", 60))
    _hrows = (hist.get("HSI") or [])[-_tb:]
    _trows = (hist.get("HSTECH") or [])[-_tb:]
    dates = [r.get("date") for r in _hrows]
    hsi_line = [r.get("close") for r in _hrows]
    htech_line = [r.get("close") for r in _trows]
    basis = fut.get("basis")
    basis_note = (f"最新一期期現基差 {basis:+.2f} 點（僅此一时点，非逐日序列）" if basis is not None
                  else "期現基差暫缺")
    js.append(_echarts_init("chart_trend", {
        "tooltip": {"trigger": "axis"},
        "legend": {"data": ["恒指（左轴）", "恒生科技（右轴）"], "top": 0},
        "grid": {"left": 60, "right": 66, "top": 44, "bottom": 30},
        "title": {"text": f"恒指 / 恒生科技近 {len(dates)} 日收盤", "subtext": basis_note,
                  "left": "center", "textStyle": {"fontSize": 13}, "subtextStyle": {"fontSize": 11, "color": "#6B7280"}},
        "xAxis": {"type": "category", "data": dates},
        # v3.4（fix.txt 三.1）：恒指 2.3 万 vs 恒生科技 3.7 千同轴会把 HSTECH 压成直线 → 改双 Y 轴
        "yAxis": [
            {"type": "value", "name": "恒指", "scale": True, "position": "left"},
            {"type": "value", "name": "恒生科技", "scale": True, "position": "right",
             "splitLine": {"show": False}},
        ],
        "series": [
            {"name": "恒指（左轴）", "type": "line", "data": hsi_line, "smooth": True,
             "yAxisIndex": 0, "itemStyle": {"color": "#2563EB"}},
            {"name": "恒生科技（右轴）", "type": "line", "data": htech_line, "smooth": True,
             "yAxisIndex": 1, "itemStyle": {"color": "#7C3AED"}},
        ],
    }))

    # ---- 图3：ADR 折溢价（正式盘 vs 盘后） ----
    rows = (data.get("adr") or {}).get("rows") or []
    names = [r.get("name") for r in rows if (r.get("regular") or {}).get("discount_pct") is not None]
    reg_vals = [(r.get("regular") or {}).get("discount_pct") for r in rows
                if (r.get("regular") or {}).get("discount_pct") is not None]
    ah_vals = [(r.get("after_hours") or {}).get("discount_pct") for r in rows
               if (r.get("regular") or {}).get("discount_pct") is not None]
    if names:
        js.append(_echarts_init("chart_adr", {
            "tooltip": {"trigger": "axis"},
            "legend": {"data": ["正式盤折溢價", "盤後折溢價"], "top": 0},
            "grid": {"left": 60, "right": 30, "top": 32, "bottom": 40},
            "xAxis": {"type": "category", "data": names, "axisLabel": {"rotate": 20}},
            "yAxis": {"type": "value", "name": "折溢價%"},
            "series": [
                {"name": "正式盤折溢價", "type": "bar", "data": reg_vals, "itemStyle": {"color": "#64748B"}},
                {"name": "盤後折溢價", "type": "bar", "data": ah_vals, "itemStyle": {"color": "#2563EB"}},
            ],
        }))
    else:
        js.append(_empty_chart("chart_adr", "ADR 折溢價數據暫缺"))

    # ---- 图4：七巨头 常规盘 vs 盘后 涨跌幅 ----
    us = data.get("us_market") or {}
    ah_map = {r.get("ticker"): r for r in (data.get("us_afterhours") or {}).get("rows") or []}
    syms = [s for s, q in (us.get("megacap") or {}).items() if q and q.get("pct") is not None]
    reg_p = [(us["megacap"][s].get("pct")) for s in syms]
    ah_p = [((ah_map.get(s) or {}).get("after_hours") or {}).get("pct") for s in syms]
    if syms:
        js.append(_echarts_init("chart_ah", {
            "tooltip": {"trigger": "axis"},
            "legend": {"data": ["常規盤漲跌幅", "盤後漲跌幅"], "top": 0},
            "grid": {"left": 50, "right": 30, "top": 32, "bottom": 30},
            "xAxis": {"type": "category", "data": syms},
            "yAxis": {"type": "value", "name": "%"},
            "series": [
                {"name": "常規盤漲跌幅", "type": "bar", "data": reg_p, "itemStyle": {"color": "#0EA5E9"}},
                {"name": "盤後漲跌幅", "type": "bar", "data": ah_p, "itemStyle": {"color": "#F59E0B"}},
            ],
        }))
    else:
        js.append(_empty_chart("chart_ah", "美股個股數據暫缺"))

    # ---- 图5：南向资金逐日净买入 ----
    sb = (data.get("southbound") or {}).get("history") or []
    if sb:
        js.append(_echarts_init("chart_south", {
            "tooltip": {"trigger": "axis"},
            "grid": {"left": 60, "right": 30, "top": 24, "bottom": 40},
            "xAxis": {"type": "category", "data": [h.get("date") for h in sb]},
            "yAxis": {"type": "value", "name": "億元"},
            # v3.4（fix.txt 三.3）：全为负值时肉眼看不出「流入/流出」的分界 → 加 0 轴 markLine
            "series": [{"name": "南向合計淨買入", "type": "bar",
                        "data": [h.get("total") for h in sb],
                        "itemStyle": {"color": "#16A34A"},
                        "markLine": {"silent": True, "symbol": "none",
                                     "lineStyle": {"color": "#9CA3AF", "type": "solid", "width": 1},
                                     "label": {"formatter": "0（以上淨流入 / 以下淨流出）"},
                                     "data": [{"yAxis": 0}]}}],
        }))
    else:
        js.append(_empty_chart("chart_south", "南向資金數據暫缺"))

    # ---- 图6：牛熊街货六日趋势（旧→新；用于判断杀牛/杀熊的拥挤方向） ----
    hh = (data.get("cbbc_street") or {}).get("history") or {}
    hbull, hbear = hh.get("bull") or [], hh.get("bear") or []
    if len(hbull) >= 2 and len(hbear) >= 2:
        js.append(_echarts_init("chart_cbbc6", {
            "tooltip": {"trigger": "axis"},
            "legend": {"data": ["牛證街貨", "熊證街貨"], "top": 0},
            "grid": {"left": 60, "right": 30, "top": 32, "bottom": 40},
            "xAxis": {"type": "category",
                      "data": [d or f"T-{len(hbull) - 1 - i}" for i, d in enumerate(hh.get("dates") or [])]},
            "yAxis": {"type": "value", "name": "相對期指張數"},
            "series": [
                {"name": "牛證街貨", "type": "line", "data": hbull, "smooth": True,
                 "itemStyle": {"color": "#2563EB"}},
                {"name": "熊證街貨", "type": "line", "data": hbear, "smooth": True,
                 "itemStyle": {"color": "#DC2626"}},
            ],
        }))
    else:
        js.append(_empty_chart("chart_cbbc6", "牛熊街貨六日序列暫缺"))

    # ---- 图7：恒指逐日「开盘跳空」vs「收盘较开盘」（反转到底常不常见，用事实说话） ----
    bars = (data.get("hsi_history") or {}).get("HSI") or []
    gaps, intra, dts = [], [], []
    for i in range(1, len(bars)):
        pc, op, cl = bars[i - 1].get("close"), bars[i].get("open"), bars[i].get("close")
        if None in (pc, op, cl):
            continue
        gaps.append(round(op - pc, 1))
        intra.append(round(cl - op, 1))
        dts.append(bars[i].get("date"))
    if dts:
        rev = sum(1 for g, v in zip(gaps, intra)
                  if abs(g) > 30 and abs(v) > 30 and (g > 0) != (v > 0))
        # v3.9.2：日 K 成了一年 → 统计口径用全样本（反转到底常不常见），但柱子只画最近 40 天，
        # 否则 260 组柱子在小卡片里完全看不出区别。
        _N = 40
        d_c, g_c, i_c = dts[-_N:], gaps[-_N:], intra[-_N:]
        js.append(_echarts_init("chart_path", {
            "tooltip": {"trigger": "axis"},
            "legend": {"data": ["開盤跳空", "收盤較開盤"], "top": 0},
            "title": {"text": (f"近 {len(dts)} 日出現反轉路徑 {rev} 次"
                               f"（圖中為最近 {len(d_c)} 日）"),
                       "right": 10, "top": 26, "textStyle": {"fontSize": 12, "color": "#6B7280"}},
            "grid": {"left": 60, "right": 30, "top": 52, "bottom": 40},
            "xAxis": {"type": "category", "data": d_c},
            "yAxis": {"type": "value", "name": "點"},
            "series": [
                {"name": "開盤跳空", "type": "bar", "data": g_c, "itemStyle": {"color": "#0EA5E9"}},
                {"name": "收盤較開盤", "type": "bar", "data": i_c, "itemStyle": {"color": "#F59E0B"}},
            ],
        }))
    else:
        js.append(_empty_chart("chart_path", "恒指日 K（開/收）序列暫缺"))
    # ---- 圖9 已移除（v4.8，用戶 2026-11-25：三系統＋綜合累積贏輸點數圖表取消）----
    # 三系統技術分析本身由 v4.8 起預設退出簡報（SYSTEMS_ON=0），對應嘅累積贏輸點數曲線
    # 都一齊取消：唔再產生 chart_sys 佔位圖，亦唔喺 HTML 留低標題。
    # 引擎仍然保留俾日內執行層（10D）用，但唔再畫呢條曲線。
    return "\n".join(js)


def _empty_chart(dom_id: str, text: str) -> str:
    return _echarts_init(dom_id, {
        "title": {"text": text, "left": "center", "top": "middle",
                  "textStyle": {"fontSize": 13, "color": "#9CA3AF"}},
        "xAxis": {"type": "value", "show": False},
        "yAxis": {"type": "category", "show": False},
        "series": [],
    })


def _sanitize_option(option: dict, where: str = "") -> dict:
    """递归清掉「被 JSON 序列化成字符串的 JS 函数」。

    线上事故（11-09 用户截图）：`"formatter": "function(v){return v.toLocaleString();}"` 经过
    json.dumps 之后在 JS 里只是**普通字符串**，ECharts 不会把它当函数，于是轴标签/tooltip 上
    直接把整段 `function(...)` 当文字打印出来。option 必须是纯 JSON——要格式化就用 ECharts
    的字符串模板（{b}/{c}/{value}）或者干脆不填（它自带默认格式）。这里发现就删掉该键并告警，
    避免再出现"能生成但看不懂"的图。
    """
    if isinstance(option, dict):
        out: dict = {}
        for k, v in option.items():
            if isinstance(v, str) and v.strip().startswith("function("):
                log.warning("图表 %s 的 %s 写成了函数字符串（JSON 序列化后不会生效），已移除", where or "?", k)
                continue
            out[k] = _sanitize_option(v, where)
        return out
    if isinstance(option, list):
        return [_sanitize_option(v, where) for v in option]
    return option


def _echarts_init(dom_id: str, option: dict) -> str:
    """生成一个图表的初始化代码：option 强制纯 JSON + **每个图表独立 try/catch**。

    为什么必须 try/catch：所有 init 都在同一段 script 里顺序执行，前一个 setOption 抛错会让
    后面的图表全部不再初始化（11-09 实测：叠加图 markArea 写法错误抛 'coord' → 趋势图、ADR、
    七巨头、南向、六日趋势、路径图六个框全空白）。现在坏一个只坏一个，并把错误文字显示在框里。
    """
    opt = _sanitize_option(option, dom_id)
    payload = json.dumps(opt, ensure_ascii=False)
    return ("(function(){try{var el=document.getElementById('" + dom_id + "');"
            "if(!el){return;}var ch=echarts.init(el);ch.setOption(" + payload + ");CHARTS.push(ch);}"
            "catch(e){var el2=document.getElementById('" + dom_id + "');"
            "if(el2){el2.innerHTML='<div class=\"cerr\">此圖表渲染失敗（不影響其他圖表）：'"
            "+(e&&e.message?e.message:e)+'</div>';}}})();")
