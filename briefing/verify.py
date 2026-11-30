# -*- coding: utf-8 -*-
"""数字溯源校验（防幻觉）。

用途：模型生成正文后，扫描其中的数字，逐个回到本期采集结果里找依据；
找不到依据的数字列入 validation["number_check"]，在简报顶部 banner 提示。

设计取舍：
- 允许「两数之和/差」与「同数量级的舍入」作为合法派生（否则误报太多）；
- 忽略年份、模块编号、括号内的字段路径（adr.rows[2] 之类）、小于 20 的裸整数（多为列举计数）；
- 只做提示不做阻断：LLM 输出仍会发布，但可疑数字会被明确列出。
"""
from __future__ import annotations

import bisect
import datetime as dt
import re
from typing import Any, Iterable

_NUM = re.compile(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+\.\d+|-?\d{2,}")
_SKIP_LINE = re.compile(r"^\s*(#{1,6}\s|\||>|```|-{3,}\s*$)")
# 字段路径 / 时间戳 / 日期 里的数字先抹掉，避免误判
_MASK = [
    re.compile(r"\b[a-z_][a-z_0-9]*\.[a-z_0-9.\[\]]+"),      # southbound.latest.total
    re.compile(r"rows\[\d+\]|\[\d+\]"),                        # adr.rows[2]
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),                     # 日期
    re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b"),              # 时间
    re.compile(r"\b(?:AM|PM)\b", re.I),
    re.compile(r"\b(EDT|EST|UTC|HKT|ET)\b"),
    re.compile(r"【預測】[^\n]*"),                              # 结构化预测行（程序自己解析）
]


def _iter_numbers(obj: Any) -> Iterable[float]:
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        v = float(obj)
        if v == v:
            yield v
    elif isinstance(obj, str):
        # 有些源把数值当字符串返回（恒生街货 sumBull、CCASS 持股 "1,234,567"）。
        # 不收：股票代码类（前导零，如 "00700"）、年份/日期/时间串——否则会掩盖真幻觉。
        s = obj.strip().replace(",", "")
        if not re.fullmatch(r"-?\d{1,15}(\.\d+)?", s):
            return
        if s.startswith("0") and len(s) > 2:
            return
        try:
            v = float(s)
        except ValueError:
            return
        if v == v and not (1900 <= abs(v) <= 2100 and float(v).is_integer()):
            yield v
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_numbers(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _iter_numbers(v)


def build_pool(data: dict) -> tuple[list[float], set[float]]:
    """把采集结果里出现过的数字摊平（升序表 + 哈希集），作为「可溯源」白名单。

    注意：返回的 sorted list 供 bisect 用（必须有序），set 供「两数相加/相减」派生查询。
    """
    base = {round(v, 6) for v in _iter_numbers(data)}
    base = {v for v in base if abs(v) < 1e15}          # 剔除时间戳/ID 类超大整数
    # 同时收录相反数：正文常用「淨流出 33.59 億」表达 -33.59，符号翻转不应判成幻觉
    both = set(base) | {-v for v in base}
    # v3.3：常见单位换算也入池（实测把 CCASS「Citi +324.1 萬」判成幻觉：源里是 3,240,504 股）。
    # 只补 萬/億 两档，且保留 1 位小数，避免把无关小数全塞进白名单。
    for v in list(both):
        a = abs(v)
        if a >= 1e4:
            both.add(round(v / 1e4, 1))
        if a >= 1e7:
            both.add(round(v / 1e8, 2))
    return sorted(both), both


def code_ids(data: dict) -> set[float]:
    """正文里写股票代码（如 9988/BABA、01398）不是「数据」，不该进溯源判定。

    v3.3 修正：实测一次运行把 9988/9618/9888/9999/1398/1299/883/2020 全标成可疑，
    这些都是港股代码（我们有意不把带前导零的代码当数字入池），改为按代码集合豁免。
    """
    ids: set[float] = set()

    def add(tok: Any) -> None:
        s = str(tok or "").strip()
        if s.isdigit():
            try:
                ids.add(float(int(s)))
            except ValueError:
                pass

    for k in ((data.get("hk_stocks") or {}).get("stocks") or {}):
        add(k)
    for r in (data.get("adr") or {}).get("rows") or []:
        add(str(r.get("hk_code") or "").split(".")[0])
        add(r.get("ticker"))
    for c in ((data.get("ccass") or {}).get("data") or {}):
        add(c)
    for lst in ((data.get("ccass_diff") or {}).get("moved") or {}):
        add(lst)
    return ids


def extract_numbers(text: str) -> list[tuple[str, float]]:
    """从正文抽取候选数字（已抹掉日期/时间/字段路径），返回 (原文片段, 数值)。"""
    out: list[tuple[str, float]] = []
    for line in text.splitlines():
        if _SKIP_LINE.match(line):
            continue
        s = line
        for pat in _MASK:
            s = pat.sub(" ", s)
        for m in _NUM.finditer(s):
            tok = m.group(0)
            try:
                v = float(tok.replace(",", ""))
            except ValueError:
                continue
            # 忽略年份与裸小整数（列举/编号）
            if re.fullmatch(r"-?\d{4}", tok) and 1900 <= abs(v) <= 2100:
                continue
            if re.fullmatch(r"-?\d{1,2}", tok) and abs(v) <= 20:
                continue
            ctx = s[max(0, m.start() - 24): m.end() + 6].strip()
            out.append((ctx, v))
    return out


def _matched(v: float, pool: list[float], pool_set: set[float]) -> bool:
    tol = max(abs(v) * 0.008, 0.05)
    lo, hi = v - tol, v + tol
    i = bisect.bisect_left(pool, lo)
    if i < len(pool) and pool[i] <= hi:
        return True
    # 派生值：正文里合法的两数之和/差（例如「滬+深合计」「现价-昨收」）
    for a in pool_set:
        if round(v - a, 6) in pool_set:
            return True
    return False


def verify_numbers(content: str, data: dict) -> list[str]:
    """返回「正文中出现但在本期数据里找不到依据」的可疑数字列表（含上下文）。"""
    pool, pool_set = build_pool(data)
    codes = code_ids(data)
    bad: list[str] = []
    seen: set[float] = set()
    for ctx, v in extract_numbers(content):
        if v in codes:                 # 股票代码（9988/01398…）不是数据，勿判为幻觉
            continue
        if v in seen:
            continue
        if _matched(v, pool, pool_set):
            continue
        seen.add(v)
        bad.append(f"{v:g}（上下文：…{ctx.replace(chr(10), ' ')}…）")
    return bad[:15]


def review_markdown(bad: list[str]) -> str:
    if not bad:
        return ""
    return ("**數字溯源提示：** 以下數字在本期採集數據中找不到直接依據，"
            "可能為模型推演/合併計算結果，引用前請人工複核：\n\n"
            + "\n".join(f"- {b}" for b in bad))


def as_of_note(data: dict) -> str:
    """给简报头部的数据时点串（含美股收市与盘后时点、采集时刻）。"""
    us = data.get("us_market") or {}
    ah = [r for r in (data.get("us_afterhours") or {}).get("rows") or [] if r.get("after_hours")]
    parts = [f"採集 {data.get('collected_at_utc', '-')}"]
    if us.get("session_end_et"):
        parts.append(f"美股常規盤收市 {us['session_end_et']}")
    if ah:
        ts = sorted({(r["after_hours"] or {}).get("as_of_et") for r in ah if r.get("after_hours")})
        parts.append(f"美股盤後截至 {ts[-1] if ts else '-'}")
    if data.get("futures", {}).get("futures"):
        parts.append(f"恒指期貨 {(data['futures']['futures'] or {}).get('date')} {(data['futures']['futures'] or {}).get('time')}")
    return " ｜ ".join(parts)
