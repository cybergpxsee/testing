# -*- coding: utf-8 -*-
"""数据采集层 v2。

数据源设计（全部免 API Key，面向 GitHub Runner 场景；内地网络下 Yahoo/stockanalysis
常被限流，属正常现象，代码已做多级降级，本地跑不通不代表线上不可用）：

- 新浪财经 hq.sinajs.cn：美股指数/板块/个股/ADR（含【盘后 f[21..24]】）、港股、期货、汇率
- 新浪财经 hf_ES/hf_NQ/hf_YM/hf_VX：美股期指与 VIX 期货（近 24h 连续，盘后方向代理）
- stockanalysis.com /api/quotes/s/{T}：盘后互证（ms/fms 市场状态 + ep/ec/ecp/es/eu）
- yfinance（prepost bars）：盘后兜底 + VIX/DXY/亚太指数备用
- 东方财富 push2 stock/get（secid 快照，带 f86 时间戳）：指数类免 key 备份源
- 东方财富 datacenter RPT_MUTUAL_DEAL_HISTORY：南向资金逐日净买额（含已结算上一交易日）
- 美债收益率：默认 yfinance（^TNX/^FVX/^IRX）；可选 美国财政部日频 CSV（RATES_USE_TREASURY=1，含 2Y）
  FRED 已默认停用（Runner 上必超时），仅 RATES_USE_FRED=1 时启用
- 腾讯财经 fqkline：恒指/恒生科技/港股个股日 K（ADR 折算基准）
- 港交所 CCASS：表单流程 + 逐日差分（模块 8 的真实信号来源）
- 恒生银行 cbbcBandChart：牛熊街货分布

每个采集函数都不抛异常：失败时返回空值/None，并在返回结构中标记 source_status。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
import zoneinfo
from typing import Any, Optional

import requests

from . import config, derived, timing

log = logging.getLogger("briefing.sources")

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
SINA_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"}
SA_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
              "Accept": "application/json"}

UTC = dt.timezone.utc


# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------
def _to_float(v: Any) -> Optional[float]:
    try:
        f = float(v)
        return f if f == f else None  # 排除 NaN
    except (TypeError, ValueError):
        return None


def _safe(fn, default=None):
    """执行 fn，任何异常都返回 default（数据采集层不允许抛异常）。"""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        log.warning("source call failed: %s", e)
        return default


def _retry(fn, tries: int = 3, delay: float = 2.0):
    """带退避重试的 _safe：网络抖动（如 FRED/yfinance 偶发超时/限流）时更稳。"""
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            if i < tries - 1:
                time.sleep(delay * (i + 1))
    log.warning("source call failed after %d tries: %s", tries, last)
    return None


def _parse_et_stamp(s: Optional[str]) -> Optional[dt.date]:
    """把新浪 gb_ 的 'Oct 29 04:00PM EDT' / stockanalysis 的 'Oct 29, 2026, 4:00 PM EDT'
    解析成日期（date，美东口径）。解析失败返回 None。"""
    if not s:
        return None
    m = re.search(r"([A-Z][a-z]{2})\s+(\d{1,2}),?\s+(?:(\d{4}),?\s+)?(\d{1,2}):(\d{2})", s)
    if not m:
        m = re.search(r"([A-Z][a-z]{2})\s+(\d{1,2})", s)
        if not m:
            return None
        mon, day, year = m.group(1), int(m.group(2)), None
    else:
        mon, day, year = m.group(1), int(m.group(2)), m.group(3)
    months = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
              "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}
    if mon not in months:
        return None
    year = int(year) if year else dt.datetime.now(UTC).year
    try:
        return dt.date(year, months[mon], day)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# 新浪财经
# --------------------------------------------------------------------------
def sina_fetch(codes: str) -> dict[str, str]:
    """批量拉取新浪行情，返回 {代码: 原始逗号字符串}。网络抖动时重试（退避 1s → 2s）。"""
    url = f"https://hq.sinajs.cn/list={codes}"
    last_err = None
    for i in range(3):
        try:
            r = requests.get(url, headers=SINA_HEADERS, timeout=15)
            r.raise_for_status()
            txt = r.content.decode("gbk", errors="replace")
            out: dict[str, str] = {}
            for line in txt.strip().splitlines():
                m = re.match(r'var hq_str_(\w+)="([^"]*)"', line)
                if m:
                    out[m.group(1)] = m.group(2)
            return out
        except Exception as e:  # noqa: BLE001
            last_err = e
            if i < 2:
                time.sleep(1.0 * (i + 1))
    log.warning("sina_fetch failed after retry: %s", last_err)
    return {}


def parse_sina_int(raw: str) -> Optional[dict]:
    """解析新浪 int_ 全球指数（实测：名称,现价,涨跌额,涨跌幅）。

    v2 备用源：东财 push2 与 yfinance 都失败时的第三级备份（日经/KOSPI/恒指可用，
    实测 int_taiex 返回空串）。
    """
    if not raw:
        return None
    f = raw.split(",")
    if len(f) < 4:
        return None
    last, chg, pct = _to_float(f[1]), _to_float(f[2]), _to_float(f[3])
    if last is None:
        return None
    return {"last": last, "change": chg, "pct": pct,
            "prev_close": (round(last - chg, 4) if chg is not None else None),
            "name": f[0], "source": "sina_int"}


def _as_of_date(*cands: Optional[str]) -> Optional[str]:
    """从若干候选字段里挑出日期（新浪在不同时段会用 '-' 或 '/' 两种分隔符）。"""
    for c in cands:
        if not c:
            continue
        m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", c.strip())
        if m:
            return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return None


def parse_rt_hk(raw: str) -> Optional[dict]:
    """解析新浪 rt_hk 港股/指数字段（含数据时点 f[17]/f[18]）。"""
    if not raw:
        return None
    f = raw.split(",")
    if len(f) < 9:
        return None
    return {
        "en_name": f[0], "name": f[1],
        "open": _to_float(f[2]), "prev_close": _to_float(f[3]),
        "high": _to_float(f[4]), "low": _to_float(f[5]),
        "last": _to_float(f[6]), "change": _to_float(f[7]), "pct": _to_float(f[8]),
        "turnover": _to_float(f[11]) if len(f) > 11 else None,
        "volume": _to_float(f[12]) if len(f) > 12 else None,
        "high52w": _to_float(f[15]) if len(f) > 15 else None,
        "low52w": _to_float(f[16]) if len(f) > 16 else None,
        # v2：数据时点。rt_hk f[17]=日期、f[18]=时间；盘中/盘后分隔符可能是 2026-10-30 或 2026/10/30
        "as_of_date": _as_of_date(*(f[i] for i in range(16, min(len(f), 21)))),
        "as_of_time": next((x for i, x in enumerate(f) if i >= 16 and re.match(r"^\d{1,2}:\d{2}(:\d{2})?$", x or "")), None),
    }


def _gb_session_window(s: Optional[str]) -> Optional[str]:
    """把新浪/东财的 ET 时间戳（'Oct 29 08:01PM EDT'）归到所属交易时段。

    v3 必要：新浪 gb_ 的 f[21..24] 名义上是「盘后」，但美股**盘前时段（ET 04:00–09:30）**
    同一组字段会被盘前报价占用。08:30 北京采集 = 20:30(EDT)/19:30(EST) ET，属盘后；
    若在白天补跑（实测 18:28 北京 = 06:28 ET），拿到的其实是当日**盘前**值 →
    必须标出来，否则模型会把盘前当成隔夜盘后写进简报。

    实测坑（v3.2.1）：时间戳有两种形态——新浪是 12 小时制（'Oct 29 08:01PM EDT'），
    stockanalysis 兜底源是 ISO 24 小时带时区（'2026-10-29 19:55:00-04:00'）。
    只匹配 AM/PM 会让后者 window=None → window_mix 里 7 条全成 unknown，
    于是表头与「AH 不在盘后窗口」的脚注全线误判（实测 22:42 那次）。
    """
    s = s or ""
    has_ampm = bool(re.search(r"\d{1,2}:\d{2}\s*(AM|PM)", s, re.I))
    m24 = None if has_ampm else re.search(r"[T ](\d{1,2}):(\d{2})(?::\d{2})?", s)
    if m24:
        h = int(m24.group(1)) % 24
    else:
        m = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", s, re.I)
        if not m:
            return None
        h = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "PM" else 0)
    if 16 <= h < 21:
        return "after_hours"
    if 4 <= h < 10:
        return "pre_market"
    if 10 <= h < 16:
        return "regular"
    return "other"


def parse_gb(raw: str) -> Optional[dict]:
    """解析新浪 gb_ 美股/ETF/ADR 字段。

    实测字段（2026-10-30 复核，AH 收市后）：
      f[1] 现价（美股收市后＝常规盘收盘价）、f[2] 涨跌幅%、f[3] 北京时间、f[4] 涨跌额、
      f[5] 今开、f[6] 最高、f[7] 最低、f[8]/f[9] 52周高/低、f[10] 成交量(股)、
      f[21] 盘后最新价、f[22] 盘后涨跌幅%、f[23] 盘后涨跌额、f[24] 盘后时刻(ET)、
      f[25] 常规盘时刻(ET)、f[26] 前收盘。
    OTC ADR（TCEHY/MPNGY）的 f[21..24] 恒为 0/空 → 无盘后成交。
    """
    if not raw:
        return None
    f = raw.split(",")
    if len(f) < 8:
        return None
    sess_et = f[25] if len(f) > 25 else None
    sess_date = _parse_et_stamp(sess_et)
    out = {
        "name": f[0],
        "last": _to_float(f[1]), "pct": _to_float(f[2]),
        "time_bj": f[3] if len(f) > 3 else None,
        "change": _to_float(f[4]) if len(f) > 4 else None,
        "open": _to_float(f[5]) if len(f) > 5 else None,
        "high": _to_float(f[6]) if len(f) > 6 else None,
        "low": _to_float(f[7]) if len(f) > 7 else None,
        "high52w": _to_float(f[8]) if len(f) > 8 else None,
        "low52w": _to_float(f[9]) if len(f) > 9 else None,
        "volume": _to_float(f[10]) if len(f) > 10 else None,
        "volume_unit": "股",
        # v2：常规盘收盘价与数据时点（美股收市后 last 即收盘，另取 f[26] 前收盘便于复核）
        "prev_close": _to_float(f[26]) if len(f) > 26 else None,
        "regular_close": _to_float(f[1]) if len(f) > 1 else None,
        "session_end_et": sess_et,
        "as_of_et_date": sess_date.isoformat() if sess_date else None,
    }
    # v2：盘后（after-hours）字段
    ah_last = _to_float(f[21]) if len(f) > 21 else None
    ah_time = (f[24] or "").strip() if len(f) > 24 else ""
    if ah_last and ah_time:  # OTC ADR 该组恒为 0/空 → 自动判为「无盘后」
        out["after_hours"] = {
            "last": ah_last,
            "pct": _to_float(f[22]) if len(f) > 22 else None,
            "change": _to_float(f[23]) if len(f) > 23 else None,
            "as_of_et": ah_time,
            "as_of_et_date": _parse_et_stamp(ah_time).isoformat() if _parse_et_stamp(ah_time) else None,
            "window": _gb_session_window(ah_time),   # after_hours / pre_market / regular / other
            "source": "sina_gb_f21_24",
        }
    return out


def parse_sina_int(raw: str) -> Optional[dict]:
    """解析新浪 int_ 全球指数（实测格式：名称,现价,涨跌额,涨跌幅）。

    v2 第三级备份源（东财 push2 与 yfinance 都失败时）。实测 int_nikkei 有值，
    int_kospi / int_taiex 常返回空串 → 取不到就跳过，不做猜测。
    """
    if not raw:
        return None
    f = raw.split(",")
    if len(f) < 4:
        return None
    last, chg, pct = _to_float(f[1]), _to_float(f[2]), _to_float(f[3])
    if last is None:
        return None
    return {"last": last, "change": chg, "pct": pct,
            "prev_close": (round(last - chg, 4) if chg is not None else None),
            "name": f[0], "as_of": None, "ticker": "sina_int", "source": "sina_int"}


def _session_state(name: str, rec: dict, now_utc: dt.datetime) -> str:
    """判断该指数数值是「已收盘」还是「盘中」，供模型正确表述（防把盘中瞬时值当收盘）。"""
    close_hm = config.INDEX_CLOSE_UTC.get(name)
    if not close_hm:
        return "unknown"
    d = None
    a = rec.get("as_of")
    if a:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})", str(a))
        if m:
            d = dt.date.fromisoformat(m.group(1))
    if d is None:
        d = now_utc.date()
    close_dt = dt.datetime.combine(d, dt.time(*close_hm), tzinfo=UTC)
    if now_utc < close_dt + dt.timedelta(minutes=config.YF_CLOSE_BUFFER_MIN):
        return "盘中未收盘"
    return "已收盘"


def parse_hf(raw: str) -> Optional[dict]:
    """解析新浪 hf_ 期货字段：最新/最高/最低/昨收/今开/时间/日期/**持倉量**。

    v2：补充涨跌幅（用 f[7] 昨收自算）。
    v4.8.3 更正：f[9] 係**未平仓量（持倉量）**唔係成交量。證據：恒指期貨 hf_HSI 即時
    f[9]=95,850，同新浪期貨日線（GlobalFuturesService）同一個交易日嘅 `position`=95,850
    完全一致，而嗰日 `volume`=8,429 → 之前把 f[9] 當成交量係錯標。
    """
    if not raw:
        return None
    f = raw.split(",")
    if len(f) < 9:
        return None
    last = _to_float(f[0])
    prev = _to_float(f[7])
    open_ = _to_float(f[8])
    out = {
        "last": last,
        "high": _to_float(f[4]), "low": _to_float(f[5]),
        "time": f[6], "date": f[12] if len(f) > 12 else None,
        "prev": prev, "open": open_,
        # f[9] = 持倉量（OI）。⚠️ 唔好再叫 volume：ES/NQ 呢欄係 0（新浪唔提供），唔係「無成交」
        "open_interest": _to_float(f[9]) if len(f) > 9 else None,
        # f[13] 是名称（f[-1] 在部分代码里是持仓/数字，取 f[-1] 会把名称解析成数字）
        "name": (f[13] if len(f) > 13 and not str(f[13]).isdigit() else (f[-1] if f and not str(f[-1]).isdigit() else None)),
    }
    if last and prev:
        out["change"] = round(last - prev, 3)
        out["pct"] = round((last / prev - 1) * 100, 2)
    return out


def parse_a_share(raw: str) -> Optional[dict]:
    """解析新浪 A 股指数/个股字段（與 rt_hk 不同！）。

    实测 A 股格式：名称,今开,昨收,现价,最高,最低,买一,卖一,成交量,成交额,...,日期,时间
    → f[1] 今開、f[2] 昨收、f[3] 現價、f[4] 最高、f[5] 最低。
    """
    if not raw:
        return None
    f = raw.split(",")
    if len(f) < 6:
        return None
    last = _to_float(f[3])
    prev = _to_float(f[2])
    change = (last - prev) if (last is not None and prev is not None) else None
    pct = (last / prev - 1) * 100 if (last is not None and prev) else None
    return {
        "name": f[0],
        "open": _to_float(f[1]), "prev_close": prev, "last": last,
        "high": _to_float(f[4]), "low": _to_float(f[5]),
        "change": round(change, 2) if change is not None else None,
        "pct": round(pct, 2) if pct is not None else None,
        "volume": _to_float(f[8]) if len(f) > 8 else None,
        "amount": _to_float(f[9]) if len(f) > 9 else None,
    }


def parse_fx(raw: str) -> Optional[dict]:
    """解析新浪 fx_ 汇率字段。

    实测格式：时间,买价,卖价,昨收,昨结,最高,最低,开盘,中间价(现价),名称,涨跌额,涨跌幅,...
    f[8] 為中間價（現價）；f[1]/f[2] 為買/賣價；f[9] 為名稱（末尾是日期，勿取 f[-1]）。
    """
    if not raw:
        return None
    f = raw.split(",")
    if len(f) < 3:
        return None
    bid = _to_float(f[1])
    ask = _to_float(f[2])
    mid = _to_float(f[8]) if len(f) > 8 else None
    last = mid if mid is not None else ((bid + ask) / 2 if (bid is not None and ask is not None) else bid)
    name = f[9] if len(f) > 9 and f[9] else None
    if name and re.match(r"^\d{4}-\d{2}-\d{2}", name):
        name = None
    return {
        "time": f[0], "last": last, "bid": bid, "ask": ask,
        "prev_close": _to_float(f[3]) if len(f) > 3 else None,
        "name": name,
    }


# --------------------------------------------------------------------------
# 模块 1：隔夜美股（常规盘 + 盘后）
# --------------------------------------------------------------------------
def collect_us_market() -> dict:
    """模块1：隔夜美股（指数 / 板块 / 大市值个股），个股与 ETF 同时带出盘后字段。"""
    codes = ",".join(list(config.US_INDEX_SINA.values()) + list(config.US_SECTOR_ETF.values())
                     + list(config.US_MEGACAP.values()))
    data = _safe(lambda: sina_fetch(codes), {})
    indices, sectors, megacap = {}, {}, {}
    for k, c in config.US_INDEX_SINA.items():
        indices[k] = parse_gb(data.get(c))
    for k, c in config.US_SECTOR_ETF.items():
        sectors[k] = parse_gb(data.get(c))
    for k, c in config.US_MEGACAP.items():
        megacap[k] = parse_gb(data.get(c))
    # v2：常规盘收盘时点（美东），供简报标注「隔夜」到底是哪一天
    sess = [ (indices.get("spx") or {}).get("session_end_et") ]
    return {"indices": indices, "sectors": sectors, "megacap": megacap,
            "session_end_et": sess[0],
            "source": "sina_gb", "status": "ok" if indices.get("spx") else "missing"}


# --------------------------------------------------------------------------
# 模块 1b：美股期指 / VIX 期货（盘后与亚洲时段连续 → 盘后方向代理）
# --------------------------------------------------------------------------
def collect_us_futures() -> dict:
    """美股期指 + VIX 期货 + A50。实测 08:30 采集时为最新连续报价（含盘后与亚洲时段）。"""
    codes = ",".join(list(config.US_FUTURES_SINA.values()) + [config.A50_SINA]
                     + list(config.COMMODITY_SINA.values()))
    data = _safe(lambda: sina_fetch(codes), {})
    out = {}
    for k, c in config.US_FUTURES_SINA.items():
        p = parse_hf(data.get(c))
        if p:
            out[k] = p
    a50 = parse_hf(data.get(config.A50_SINA))
    if a50:
        out["富時A50期貨"] = a50
    return {"futures": out,
            "note": "期指為近 24 小時連續報價（含美股盤後與亞洲時段），常規盤收盤後的方向延續以它為準",
            "oi_note": "新浪 hf_ 字段未確認持倉量(OI)，本期暫缺",
            "source": "sina_hf", "status": "ok" if out else "missing"}


# --------------------------------------------------------------------------
# 模块 1c：美股盘后（after-hours）—— 三层：新浪(主) / stockanalysis(互证) / yfinance(兜底)
# --------------------------------------------------------------------------
def _ah_sina() -> dict:
    """主源：新浪 gb_ 的 f[21..24]（与模块 1 同一接口，不额外增加请求种类）。"""
    data = _safe(lambda: sina_fetch(",".join(config.AH_SYMBOLS_SINA)), {})
    out: dict[str, dict] = {}
    for code in config.AH_SYMBOLS_SINA:
        p = parse_gb(data.get(code))
        if not p:
            continue
        ticker = code.replace("gb_", "").upper()
        rec = {"ticker": ticker, "name": p.get("name"),
               "close": p.get("regular_close"), "close_pct": p.get("pct"),
               "session_end_et": p.get("session_end_et"),
               "after_hours": p.get("after_hours")}
        if ticker in config.AH_NO_AH_MAP and not rec["after_hours"]:
            rec["no_ah_reason"] = config.AH_NO_AH_MAP[ticker]
        out[ticker] = rec
    return out


def _ah_stockanalysis() -> dict:
    """互证源：stockanalysis.com（实测 ms/fms + ep/ec/ecp/es/eu；OTC ADR 404）。"""
    if not config.USE_STOCKANALYSIS_AH:
        return {}
    out: dict[str, dict] = {}

    def _one(t: str) -> None:
        try:
            r = requests.get(f"https://stockanalysis.com/api/quotes/s/{t}", headers=SA_HEADERS, timeout=15)
            if r.status_code != 200:
                return
            j = (r.json() or {}).get("data") or {}
            if not j:
                return
            rec = {"ticker": t, "market_status": j.get("ms") or j.get("fms"),
                   "close": _to_float(j.get("p")), "prev_close": _to_float(j.get("cl")),
                   "volume": _to_float(j.get("v"))}
            if j.get("ep"):
                _es = str(j.get("es") or "")
                rec["after_hours"] = {"last": _to_float(j.get("ep")),
                                      "change": _to_float(j.get("ec")),
                                      "pct": _to_float(j.get("ecp")),
                                      "status": _es or None,
                                      "as_of_et": j.get("eu"),
                                      # stockanalysis 的 es 会直接写 Pre-Market / After-hours
                                      "window": ("pre_market" if "pre" in _es.lower()
                                                 else _gb_session_window(j.get("eu"))),
                                      "source": "stockanalysis"}
            elif t in config.AH_NO_AH_MAP:
                rec["no_ah_reason"] = config.AH_NO_AH_MAP[t]
            out[t] = rec
        except Exception as e:  # noqa: BLE001
            log.warning("stockanalysis AH failed for %s: %s", t, e)

    for t in config.AH_TICKERS_SA:
        _one(t)
    return out


def _ah_yfinance(tickers: list[str]) -> dict:
    """兜底源：yfinance prepost 分钟线，取每交易日 16:00 ET 之后最后一根（盘后最新/收盘）。

    注意：Yahoo 对数据中心 IP 与内地网络都可能限流（429）→ 失败不影响主流程。
    """
    if not config.USE_YF_AFTERHOURS or not config.USE_YF or not tickers:
        return {}
    import yfinance as yf

    out: dict[str, dict] = {}
    for t in tickers:
        rec = _retry(lambda tt=t: _yf_ah_one(yf, tt), tries=2, delay=3.0)
        if rec:
            out[t] = rec
        time.sleep(0.6)  # 轻微节流，避免连打触发 429
    return out


def _yf_ah_one(yf, ticker: str) -> Optional[dict]:
    h = yf.Ticker(ticker).history(period="5d", interval="5m", prepost=True, auto_adjust=False)
    if h is None or h.empty:
        return None
    idx = list(h.index)
    # yfinance 返回带时区（多为 America/New_York）；无 tz 时按 ET 处理
    post = [i for i in idx if (i.hour >= 16) or (i.hour < 4)]
    if not post:
        return None
    day = post[-1].date()
    same = [i for i in post if i.date() == day]
    row_last = h.loc[[same[-1]]].iloc[0]
    row_first = h.loc[[same[0]]].iloc[0]
    reg = [i for i in idx if 9 <= i.hour < 16 and i.date() == day]
    close = float(h.loc[[reg[-1]]].iloc[0]["Close"]) if reg else None
    ah = float(row_last["Close"])
    return {"ticker": ticker, "close": close,
            "after_hours": {"last": ah,
                            "change": round(ah - close, 3) if close else None,
                            "pct": round((ah / close - 1) * 100, 2) if close else None,
                            "as_of_et": str(same[-1]),
                            "n_bars": len(same),
                            "first_bar": str(same[0]),
                            "ah_vol": int(row_last["Volume"]) if row_last["Volume"] == row_last["Volume"] else None,
                            "source": "yfinance_prepost"}}


def collect_us_afterhours(sina_rows: Optional[dict] = None, yf_rows: Optional[dict] = None) -> dict:
    """美股盘后聚合：新浪为主，stockanalysis 互证，yfinance 兜底；OTC ADR 明确标注无盘后。

    sina_rows：可直接传入已解析的 {ticker: rec}（collect_all 会复用，避免重复请求）。
    返回 rows: [{ticker, name, close, after_hours:{last,pct,change,as_of_et,source},
                 cross_check_pct?, no_ah_reason?, note?}]
    """
    sina = sina_rows if sina_rows is not None else _ah_sina()
    sa = _ah_stockanalysis()
    # yfinance 只补前两层都没拿到盘后的 ticker（省请求、降限流风险）
    missing = [t for t in config.AH_TICKERS_YF
               if t not in config.AH_NO_AH_MAP
               and not (sina.get(t) or {}).get("after_hours")
               and not (sa.get(t) or {}).get("after_hours")]
    yf_ah = yf_rows if yf_rows is not None else (_ah_yfinance(missing) if missing else {})

    rows: list[dict] = []
    tickers = list(dict.fromkeys(list(sina.keys()) + list(sa.keys()) + list(yf_ah.keys())))
    for t in tickers:
        s, a, y = sina.get(t) or {}, sa.get(t) or {}, yf_ah.get(t) or {}
        ah = s.get("after_hours") or y.get("after_hours") or a.get("after_hours")
        row = {"ticker": t, "name": s.get("name") or a.get("name"),
               "close": s.get("close") or a.get("close") or y.get("close"),
               "close_pct": s.get("close_pct"),
               "session_end_et": s.get("session_end_et"),
               "after_hours": ah,
               "sources": [k for k, v in (("sina", s), ("stockanalysis", a), ("yfinance", y)) if v]}
        # 互证：新浪与 stockanalysis 盘后价差 > 0.5% 时标 suspect
        if s.get("after_hours") and a.get("after_hours"):
            try:
                d = abs(s["after_hours"]["last"] - a["after_hours"]["last"]) / a["after_hours"]["last"] * 100
                row["cross_check_pct"] = round(d, 3)
                if d > 0.5:
                    row["suspect"] = True
                    row["note"] = f"新浪與 stockanalysis 盤後價差 {d:.2f}%，盤後數據僅供參考"
            except (TypeError, ZeroDivisionError, KeyError):
                pass
        if not ah:
            reason = s.get("no_ah_reason") or a.get("no_ah_reason") or config.AH_NO_AH_MAP.get(t)
            if reason:
                row["no_ah_reason"] = reason
            else:
                row["note"] = "盤後數據暫缺（源無回傳或限流）"
        rows.append(row)

    with_ah = [r for r in rows if r.get("after_hours")]
    # v3：gb_ f[21..24] 名义上是「盘后」，但盘前时段同组字段会被盘前报价占用 → 统计窗口占比并提示
    mix: dict[str, int] = {}
    for r in with_ah:
        w = (r.get("after_hours") or {}).get("window") or "unknown"
        mix[w] = mix.get(w, 0) + 1
    note = ("盤後價取自新浪 gb_ f[21..24]（實測可用），stockanalysis/yfinance 為互證與兜底；"
            "指數無盤後報價 → 指數層面用 hf_ES/hf_NQ/hf_YM 期指；OTC ADR（TCEHY/MPNGY）無正式盤後時段")
    if mix.get("pre_market"):
        note += (f"；本期有 {mix['pre_market']} 條時間戳落在 ET 04:00–09:30，屬**美股盤前**報價而非盤後，"
                 "引用時必須寫「盤前」，不可當隔夜盤後")
    return {"rows": rows, "n_with_ah": len(with_ah), "window_mix": mix,
            "note": note,
            "status": "ok" if with_ah else ("partial" if rows else "missing")}


# --------------------------------------------------------------------------
# 模块 2：美债 / 商品 / VIX / DXY
# --------------------------------------------------------------------------
def parse_treasury_csv(text: str) -> dict:
    """解析美国财政部日频收益率 CSV（列名带空格，值为百分点）；取最近一行有 10Y 的数据。"""
    want = {"3 Mo": "y3m", "2 Yr": "y2", "5 Yr": "y5", "10 Yr": "y10", "30 Yr": "y30"}
    lines = [l for l in (text or "").replace("\ufeff", "").splitlines() if l.strip()]
    head = next((i for i, l in enumerate(lines) if l.lower().startswith("date,")), None)
    if head is None or head + 1 >= len(lines):
        return {}
    cols = [c.strip().strip('"') for c in lines[head].split(",")]
    idx = {k: cols.index(k) for k in want if k in cols}
    if not idx:
        return {}
    for l in reversed(lines[head + 1:]):
        cells = [c.strip().strip('"') for c in l.split(",")]
        if len(cells) <= max(idx.values()) or not cells[0][:1].isdigit():
            continue
        row = {"date": cells[0]}
        for k, i in idx.items():
            v = _to_float(cells[i])
            if v is not None:
                row[want[k]] = v
        if row.get("y10") is not None:
            return row
    return {}


def collect_rates_and_assets(yf_cache: Optional[dict] = None, em_cache: Optional[dict] = None) -> dict:
    """模块2：美债收益率曲线 + 油/金/VIX/DXY。

    v3.8.1：按用户要求 **FRED 不再默认调用**（Runner 到 fred.stlouisfed.org 稳定读超时，
    11-05 那次白烧 40s 还刷一条 WARNING）。利率默认只走 yfinance；
    需要 2Y/2s10s 时用 `RATES_USE_TREASURY=1` 走美国财政部官方 CSV（同「百分点」口径），
    `RATES_USE_FRED=1` 保留给确实想用 FRED 的环境。
    """
    out = {"yields": {}, "commodities": {}, "vix": None, "dxy": None, "source": {}}

    # 1) 可选：美国财政部官方 CSV（一条链给 3M/2Y/5Y/10Y，能判 2s10s）
    if getattr(config, "RATES_USE_TREASURY", False):
        def _ust():
            end = dt.date.today()
            urls = [config.TREASURY_CSV_URL,
                    (config.TREASURY_CSV_URL + f"?field_tend_date={end:%Y%m}"
                     f"&field_tstart_date={(end - dt.timedelta(days=12)):%Y%m}")]
            for u in urls:
                r = requests.get(u, headers=UA, timeout=12)
                r.raise_for_status()
                got = parse_treasury_csv(r.text)
                if got:
                    return got
            return {}
        ust = _safe(lambda: _retry(_ust, tries=1, delay=0.0), {})
        if ust.get("y10") is not None:
            out["yields"] = {**ust, "note": "利率取自美国财政部日频 CSV（3M/2Y/5Y/10Y 同源同口径）"}
            out["source"]["yields"] = "treasury.gov"

    # 2) 主源：yfinance（^TNX=10Y、^FVX=5Y、^IRX=13W；Yahoo 没有 2Y 指数）
    if not out["yields"]:
        yf_yields = {}
        _yf = yf_cache if yf_cache else yf_batch_last(
            ["^TNX", "^FVX", "^IRX"], max_pcts={"^TNX": 6.0, "^FVX": 6.0, "^IRX": 6.0})
        for key, ticker in (("y10", "^TNX"), ("y5", "^FVX"), ("y3m", "^IRX")):
            v = _yf.get(ticker)
            if v and v.get("last") is not None:
                yf_yields[key] = v["last"]
                if v.get("suspect"):
                    yf_yields["suspect"] = True
        if yf_yields:
            out["yields"] = {"date": dt.date.today().isoformat(), **yf_yields,
                             "note": ("利率源＝yfinance（^TNX=10Y、^FVX=5Y、^IRX=13W）。"
                                      "Yahoo 无 2Y 指数 → 2Y 缺失、2s10s 不判；要 2Y 请设 "
                                      "RATES_USE_TREASURY=1（财政部 CSV）。FRED 已默认停用（Runner 上必超时）")}
            out["source"]["yields"] = "yfinance"

    # 3) 可选兜底：FRED（默认关闭）
    if not out["yields"] and getattr(config, "RATES_USE_FRED", False):
        def _fred():
            url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS2,DGS10"
            r = requests.get(url, headers=UA, timeout=20)
            r.raise_for_status()
            lines = [l for l in r.text.strip().splitlines() if l and l[0].isdigit()]
            if not lines:
                return {}
            last = lines[-1].split(",")
            return {"date": last[0], "y2": _to_float(last[1]), "y10": _to_float(last[2])}
        fred = _retry(_fred, tries=2, delay=2.0) or {}
        if fred.get("y2") and fred.get("y10"):
            out["yields"] = {**fred, "note": "利率源＝FRED（RATES_USE_FRED=1 手工开启）"}
            out["source"]["yields"] = "fred"

    # 油/金（新浪期货）
    codes = ",".join(config.COMMODITY_SINA.values())
    data = _safe(lambda: sina_fetch(codes), {})
    for k, c in config.COMMODITY_SINA.items():
        p = parse_hf(data.get(c))
        if p:
            out["commodities"][k] = p
    if out["commodities"]:
        out["source"]["commodities"] = "sina_hf"

    # VIX / DXY：主源 yfinance（批量 K 线收盘 + 幅度校验），失败则东财 push2 快照备份
    _yf = yf_cache if yf_cache else yf_batch_last(
        ["^VIX", "DX-Y.NYB"], max_pcts={"^VIX": 12.0, "DX-Y.NYB": 3.0})
    for key, ticker in (("VIX", "^VIX"), ("DXY", "DX-Y.NYB")):
        v = _yf.get(ticker)
        if v:
            out["vix" if key == "VIX" else "dxy"] = v
            out["source"][key] = "yfinance_batch"
    _em = em_cache if em_cache else em_index_snapshot(list(config.EM_INDEX_SECID.items()))
    if not out["dxy"] and _em.get("美元指數DXY"):
        out["dxy"] = _em["美元指數DXY"]
        out["source"]["DXY"] = "eastmoney_push2"
    if not out["vix"]:
        vxf = (collect_us_futures().get("futures") or {}).get("VIX期貨")
        if vxf:
            out["vix"] = dict(vxf, ticker="hf_VX", is_future=True,
                              note="VIX 現貨指數暫缺，改以 VIX 期貨(f hf_VX)替代，口徑為期貨報價")
            out["source"]["VIX"] = "sina_hf_vx"
    return out


# --------------------------------------------------------------------------
# 备用源：东财 push2 指数快照（免 key、带时间戳）
# --------------------------------------------------------------------------
# 东财 push2 在 GitHub Runner 上会被 WAF 拦（实测 2026-10-30 07:36 UTC 连续返回非 JSON，
# 8 个 secid × 重试 3 次 = 白烧 ~160 秒）。所以：单次探测，失败即整个源置死，不再重试。
_EM_STATE = {"dead": False, "host": "push2.eastmoney.com"}
# 备用域名 push2delay（这是你仓库里自己加的兜底，v3.8.2 吸收进包里，整包替换就不会丢掉它）
EM_HOSTS = ("push2.eastmoney.com", "push2delay.eastmoney.com")
EM_HEADERS = {**UA, "Referer": "https://quote.eastmoney.com/", "Accept": "application/json"}


def em_index_snapshot(pairs: list[tuple[str, str]]) -> dict:
    """东财 push2 指数快照 → {name: {last, change, pct, as_of, ticker, source, session_state}}。

    实测本地（内地网络）：100.N225 / 100.KS11 / 100.HSI / 124.HSTECH / 100.DJIA / 100.SPX /
    100.NDX / 100.UDI 全部可用；但 GitHub Runner 上会被拦（返回 HTML）。
    策略：只探一次（首个 secid，tries=1、8s 超时），两个域名都失败即置 _EM_STATE['dead']，
    本次进程内其余调用直接返回空 → 把时间让给 yfinance。
    """
    if not pairs or _EM_STATE["dead"]:
        return {}
    out: dict[str, dict] = {}

    def _one(secid: str):
        last_err = None
        hosts = [_EM_STATE["host"]] + [h for h in EM_HOSTS if h != _EM_STATE["host"]]
        for h in hosts:
            url = (f"https://{h}/api/qt/stock/get"
                   "?ut=b2884a393a59ad64002292a3e90d46a5&invt=2&fltt=2"
                   "&fields=f43,f57,f58,f86,f169,f170,f171&secid=" + secid)
            try:
                r = requests.get(url, headers=EM_HEADERS, timeout=8)
                r.raise_for_status()
                j = r.json()          # 被拦时这里抛 JSONDecodeError → 换下一个域名
                _EM_STATE["host"] = h
                return j
            except Exception as e:  # noqa: BLE001
                last_err = e
        raise last_err

    probe_name, probe_secid = pairs[0]
    try:
        j = _one(probe_secid)
    except Exception as e:  # noqa: BLE001
        _EM_STATE["dead"] = True
        log.warning("eastmoney push2/push2delay 均不可用（%s），本次改用 yfinance；若是 GitHub Runner 上被 WAF 拦属正常",
                    str(e)[:120])
        return {}

    def _fill(name: str, secid: str, j: dict) -> None:
        d = (j or {}).get("data")
        if not d:
            return
        last, chg, pct = _to_float(d.get("f43")), _to_float(d.get("f169")), _to_float(d.get("f170"))
        ts = _to_float(d.get("f86"))
        as_of = (dt.datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%d %H:%M UTC") if ts else None)
        if last is None:
            return
        out[name] = {"last": last, "change": chg, "pct": pct,
                     "prev_close": (round(last - chg, 4) if (chg is not None) else None),
                     "as_of": as_of, "ticker": secid, "source": "eastmoney_push2",
                     "session_state": _session_state(name, {"as_of": as_of}, dt.datetime.now(UTC))}

    _fill(probe_name, probe_secid, j)
    for name, secid in pairs[1:]:
        j2 = _safe(lambda s=secid: _one(s))
        if j2 is None:
            continue
        _fill(name, secid, j2)
    return out


# --------------------------------------------------------------------------
# yfinance 批量
# --------------------------------------------------------------------------
def _pct_sanity(pct: Optional[float], max_pct: Optional[float]):
    """单日幅度合理性校验：超阈值 → (suspect=True, note)，否则 (False, None)。"""
    if max_pct is None or pct is None or abs(pct) <= max_pct:
        return False, None
    return True, f"單日漲跌幅 {pct:.2f}% 超出合理範圍（>{max_pct}%），數據異常僅供參考"


def _bar_settled(ticker: str, bar_date: dt.date, now_utc: dt.datetime) -> bool:
    """判断该 ticker 这根日线是否已收盘结算（防 08:30 采集时把亚太当日盘中值当收盘）。

    规则：bar 日期 == 今天(UTC) 且现在 < 该市场收盘时刻 + buffer → 未结算，丢弃该根。
    """
    close_hm = config.YF_MARKET_CLOSE_UTC.get(ticker)
    if not close_hm:
        return True
    if bar_date != now_utc.date():
        return True
    close_dt = dt.datetime.combine(bar_date, dt.time(*close_hm), tzinfo=UTC)
    return now_utc >= close_dt + dt.timedelta(minutes=config.YF_CLOSE_BUFFER_MIN)


def yf_batch_last(tickers: list[str], period: str = "10d",
                  max_pcts: Optional[dict] = None) -> dict:
    """一次下载多个 yfinance 标的（替代 N 次独立 history()，规避 cookie/crumb 竞争）。

    返回 {ticker: {last, pct, prev_close, as_of, ticker, source, suspect?, note?}}。
    v2 变更：
    - download 加重试（Yahoo 限流/数据中心抖动）；
    - 未收盘的当日 partial bar 自动剔除（见 _bar_settled），并记 `dropped_partial`。
    """
    if not tickers or not config.USE_YF:
        return {}
    import yfinance as yf
    df = _retry(lambda: yf.download(
        tickers, period=period, interval="1d", auto_adjust=False,
        progress=False, group_by="ticker", threads=False), tries=3, delay=3.0)
    if df is None or df.empty:
        return {}
    out = {}
    max_pcts = max_pcts or {}
    now_utc = dt.datetime.now(UTC)
    for t in tickers:
        try:
            try:
                sub = df[t]  # MultiIndex：按 ticker 取子表
            except (KeyError, IndexError):
                sub = df    # 普通列：整表即该 ticker
            closes = sub["Close"].dropna()
            if len(closes) < 2:
                continue
            rec = {}
            if not _bar_settled(t, closes.index[-1].date(), now_utc):
                rec["dropped_partial"] = closes.index[-1].strftime("%Y-%m-%d")
                closes = closes.iloc[:-1]
            if len(closes) < 2:
                continue
            last = float(closes.iloc[-1])
            prev = float(closes.iloc[-2])
            pct = (last / prev - 1) * 100 if prev else None
            suspect, note = _pct_sanity(pct, max_pcts.get(t))
            out[t] = {"last": last,
                      "pct": round(pct, 2) if pct is not None else None,
                      "prev_close": prev,
                      "as_of": closes.index[-1].strftime("%Y-%m-%d"),
                      "ticker": t, "source": "yfinance_batch"}
            if rec.get("dropped_partial"):
                out[t]["dropped_partial"] = rec["dropped_partial"]
                out[t]["note"] = f"已剔除未收盤的當日 partial bar（{rec['dropped_partial']}），取上一收盤"
            if suspect:
                out[t]["suspect"] = True
                out[t]["note"] = note
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return out


def yf_history(ticker: str, days: int = 8):
    """yfinance 最近 days 个交易日 {date, close} 列表。"""
    if not config.USE_YF:
        return []
    import yfinance as yf
    df = yf.download(ticker, period=f"{max(days + 3, 5)}d", interval="1d", progress=False, auto_adjust=True)
    if df is None or df.empty:
        return []
    rows = []
    for idx, row in df.iterrows():
        close = _to_float(row.get("Close"))
        if close is not None:
            rows.append({"date": idx.strftime("%Y-%m-%d"), "close": round(close, 2)})
    return rows[-days:]


# --------------------------------------------------------------------------
# 模块 3：ADR 盘前折溢价（v2：港股基准改日 K，避免实时接口会话切换口径漂移）
# --------------------------------------------------------------------------
def collect_adr_premarket(last_trade_date: str, afterhours: Optional[dict] = None) -> dict:
    """模块3：ADR 盘前折价（对比港股最近一个交易日收盘）。

    afterhours：可传入 collect_us_afterhours() 的结果，用于生成「盘后折算折溢价」列
                （不传则本函数自己抓一次，方便单独调用/测试）。

    v2：
    - 基准价优先用腾讯日 K 的 `last_trade_date` 当日收盘（口径确定，不受新浪会话切换影响）；
      新浪 rt_hk 的 prev_close 只作互证，两者偏离 > 0.5% 会记入 validation。
    - 同时输出「正式盘折算」与「盘后折算」两套折溢价（ADR 有盘后时）。
    """
    gb_codes = ",".join(v["gb"] for v in config.ADR_MAP.values())
    # 新浪 rt_hk 港股代码须 5 位补零（如 0700 → 00700）
    hk_codes = ",".join("rt_hk" + k.split(".")[0].zfill(5)
                        for k in config.ADR_MAP if k.endswith(".HK"))
    data = _safe(lambda: sina_fetch(gb_codes + "," + hk_codes + ",fx_susdhkd"), {})
    ah_src = afterhours if afterhours is not None else collect_us_afterhours()
    ah_rows = {r["ticker"]: r for r in (ah_src.get("rows") or [])}

    usdhkd = parse_fx(data.get("fx_susdhkd"))
    rows = []
    for hk_code, cfg in config.ADR_MAP.items():
        adr = parse_gb(data.get(cfg["gb"]))
        is_hk = hk_code.endswith(".HK")
        hk = parse_rt_hk(data.get("rt_hk" + hk_code.split(".")[0].zfill(5))) if is_hk else None
        ref_close, ref_src, ref_date = None, None, None
        if hk:
            ref_close, ref_src = hk["prev_close"], f"sina_rt_hk(prev_close, as_of={hk.get('as_of_date')})"
        # v2：日 K 基准
        if is_hk:
            k = _safe(lambda s="hk" + hk_code.split(".")[0].zfill(5): tencent_kline(s, days=10), [])
            hit = next((x for x in (k or []) if x["date"] == last_trade_date), None)
            if hit:
                # v3.2：互证要用「同一日」的值比。收市后采集时 last_trade_date=今天，
                # 新浪的 prev_close 是昨天收盘（今日收盘在 last 里）→ 直接比 prev_close 会全线误报
                # （实测 21:54 那次 5 只全报「ADR 基准不一致」）。
                cmp_val, cmp_label = None, None
                if hk:
                    if hk.get("as_of_date") == last_trade_date:
                        cmp_val, cmp_label = hk.get("last"), "sina last"
                    elif hk.get("as_of_date") and hk["as_of_date"] < last_trade_date:
                        cmp_val, cmp_label = hk.get("last"), "sina last（新浪数据日更早）"
                    else:
                        cmp_val, cmp_label = hk.get("prev_close"), "sina prev_close"
                if cmp_val and abs(hit["close"] - cmp_val) / cmp_val > 0.005:
                    log.info("ADR 基准互证差异 %s: 日K[%s]=%s vs %s=%s（以更接近基准日的日 K 为准）",
                             hk_code, hit["date"], hit["close"], cmp_label, cmp_val)
                ref_close, ref_src, ref_date = hit["close"], f"tencent_daily_k[{hit['date']}]", hit["date"]
        row = {"name": cfg["name"], "hk_code": hk_code, "ticker": cfg.get("ticker"),
               "adr": adr, "hk": hk, "hk_ref_close": ref_close,
               "hk_ref_source": ref_src, "hk_ref_date": ref_date or (hk.get("as_of_date") if hk else None)}
        fx_last = usdhkd.get("last") if usdhkd else None

        def _implied(price: Optional[float]) -> Optional[dict]:
            if price and ref_close and fx_last:
                implied = price * fx_last / cfg["ratio"]
                return {"adr_usd": round(price, 4), "implied_hkd": round(implied, 2),
                        "discount_pct": round((implied / ref_close - 1) * 100, 2)}
            return None

        if adr:
            reg = _implied(adr.get("regular_close") or adr.get("last"))
            if reg:
                row.update({"regular": reg, "implied_hkd": reg["implied_hkd"],
                            "discount_pct": reg["discount_pct"], "adr_close": reg["adr_usd"]})
            ah_info = ((ah_rows.get(cfg.get("ticker") or "") or {}).get("after_hours"))
            if ah_info:
                ahimp = _implied(ah_info.get("last"))
                if ahimp:
                    ahimp["as_of_et"] = ah_info.get("as_of_et")
                    ahimp["as_of_et_date"] = ah_info.get("as_of_et_date")
                    # v3.2：把时段标记带过去（ET 04:00–09:30 是盘前，不是盘后）
                    ahimp["window"] = ah_info.get("window")
                    ahimp["ah_pct"] = ah_info.get("pct")
                    row["after_hours"] = ahimp
                    row["discount_pct_ah"] = ahimp["discount_pct"]
            elif cfg.get("ticker") in config.AH_NO_AH_MAP:
                row["ah_note"] = config.AH_NO_AH_MAP[cfg["ticker"]] + "，故僅有正式盤折溢價"
        rows.append(row)

    return {"rows": rows, "usdhkd": usdhkd, "ref_mode": "tencent_daily_k_then_sina",
            "source": "sina_gb+rt_hk+tencent_k", "status": "ok" if rows else "missing"}


# --------------------------------------------------------------------------
# 模块 4：恒指期货（夜期）+ 期现基差
# --------------------------------------------------------------------------
SINA_FUT_KLINE = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20t=/"
                  "GlobalFuturesService.getGlobalFuturesDailyKLine?symbol={sym}")
VERDICT_FUT_OI = ("持倉量加減倉回測（新浪主連 2021-03-12 起，1,398 個交易日）：ΔOI1／ΔOI5／ΔOI20 對 "
                  "1／7／20／60 日前瞻收益 Spearman IC 全部 |IC| ≤ 0.035、五分位唔單調 → 冇可用邊際")


def collect_futures_oi(symbol: str = "HSI", as_of: str = "") -> dict:
    """恒指期貨**主連日線持倉量（OI）**序列 → 加減倉與分位（模組 4／10 用）。

    實測（2026-11-25 本地）：`position` 欄自 **2021-03-12** 起先有值（2016–2021 全部 0）
    → 可用約 1,4xx 個交易日，呢個係硬限制。與本地 `恒指期貨_日K線_2016-2026.xlsx`
    （同樣係新浪主連）2,529 個重疊日互證：收盤價 100% 相同、position 100% 相同。
    ⚠️ 主連係**拼接**序列：換月會造成人造跳變（實測 11-24→11-25 position 27,519→55,183），
    ΔOI 超過 25% 要標「疑換月」，唔准當真加倉。
    ⚠️ 同一互證證明新浪 `hf_` 即時報價 f[9] 係**持倉量**唔係成交量（f[9]=95,850 == 日線 position）。

    v4.8.6：多一個 `as_of`（本期最後**已結算**交易日）。新浪會把夜盤歸到下一日嘅合約日，
    所以盤前採集時最後一行往往係**進行中**嘅 session（實測 11-26 行 position 95,850 而嗰日未收市）。
    ΔOI／分位一律用**已結算行**計，進行中行另外報 `oi_live`，唔准混做加減倉。
    """
    try:
        r = requests.get(SINA_FUT_KLINE.format(sym=symbol), timeout=30,
                         headers={"Referer": "https://finance.sina.com.cn/futures/quotes/HSI.shtml",
                                  "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        txt = r.text
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "note": f"{type(e).__name__}（新浪期貨日線）"}
    m = re.search(r"=\((\[.*\])\)", txt, re.S) or re.search(r"=(\[.*\])", txt, re.S)
    if not m:
        return {"status": "error", "note": "拆唔到 JSON（接口可能改格式或被攔）"}
    try:
        rows = json.loads(m.group(1))
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "note": f"JSON 解析失敗 {type(e).__name__}"}
    ser = []
    for x in rows:
        try:
            oi = float(x.get("position") or 0)
            cl = float(x.get("close") or 0)
        except (TypeError, ValueError):
            continue
        if oi <= 0 or not x.get("date"):
            continue          # 2021-03-12 之前 position 欄係 0 → 唔准入序列
        ser.append({"date": x["date"], "close": cl,
                    "volume": float(x.get("volume") or 0), "oi": oi})
    if len(ser) < 30:
        return {"status": "missing", "note": f"有效持倉量觀測只有 {len(ser)} 個交易日"}
    ser.sort(key=lambda d: d["date"])
    live = [d for d in ser if as_of and d["date"] > as_of]
    base = [d for d in ser if not (as_of and d["date"] > as_of)]
    if len(base) < 30:
        return {"status": "missing", "note": f"已結算持倉量觀測只有 {len(base)} 個交易日"}
    ois = [d["oi"] for d in base]
    last, prev = base[-1], base[-2]

    def _chg(n: int):
        return round(last["oi"] - base[-1 - n]["oi"]) if len(base) > n else None

    def _px_chg(n: int):
        b = base[-1 - n]["close"]
        return round((last["close"] / b - 1) * 100, 2) if b else None

    d1, d5, d20 = _chg(1), _chg(5), _chg(20)
    p5, p20 = _px_chg(5), _px_chg(20)
    out = {"status": "ok", "source": "sina_global_futures_daily_kline", "symbol": symbol,
           "as_of": last["date"], "n_obs": len(base),
           "first_date": base[0]["date"], "last_date": base[-1]["date"],
           "oi": int(last["oi"]), "oi_prev": int(prev["oi"]),
           "d1": d1, "d5": d5, "d20": d20,
           "px_chg_5d": p5, "px_chg_20d": p20,
           "oi_min": int(min(ois)), "oi_max": int(max(ois)),
           "oi_pct_rank": round(sum(1 for v in ois if v <= last["oi"]) / len(ois) * 100, 1),
           "tail": base[-25:]}
    if live:
        out["oi_live"] = int(live[-1]["oi"])
        out["live_dates"] = [d["date"] for d in live]
        out["live_note"] = (f"{live[-1]['date']} 嗰行係**進行中 session**（夜盤歸下一合約日）"
                            f"，持倉 {int(live[-1]['oi']):,} 張未定稿 → 唔計入 ΔOI／分位")
    if prev["oi"] and abs((last["oi"] - prev["oi"]) / prev["oi"]) > 0.25:
        out["roll_suspect"] = (f"持倉量單日 {(last['oi'] - prev['oi']) / prev['oi'] * 100:+.0f}% "
                               "→ 主連換月跳變，唔准當真加倉")
    if p5 is not None and d5 is not None:
        up, oi_up = p5 >= 0, d5 >= 0
        out["quadrant_5d"] = ("升市增倉" if (up and oi_up) else "升市減倉" if up
                              else "跌市增倉" if oi_up else "跌市減倉")
    out["verdict"] = VERDICT_FUT_OI
    return out


def collect_futures_and_basis(as_of: str = "") -> dict:
    """模块4：恒指期货（夜期）+ 期现基差 + 主連持倉量（v4.8.3 起有免費源）。"""
    data = _safe(lambda: sina_fetch("hf_HSI,rt_hkHSI"), {})
    fut = parse_hf(data.get("hf_HSI"))
    hsi = parse_rt_hk(data.get("rt_hkHSI"))
    basis = None
    if fut and hsi and fut.get("last") and hsi.get("last"):
        basis = round(fut["last"] - hsi["last"], 2)
    note = ""
    basis_suspect = False
    if fut and fut.get("time") and fut.get("date"):
        # 期貨行情時點：早晨採集時可能為前一日日盤收盤價（夜盤已收但接口未刷新），基差含義不同
        # 日盤時段 09:30–16:00；夜盤 17:15–次日03:00。落在日盤時段 → 不是夜盤收盤價
        try:
            t = dt.datetime.strptime(f"{fut['date']} {fut['time']}", "%Y-%m-%d %H:%M:%S")
            if 9 <= t.hour < 17:
                basis_suspect = True
                note = f"期貨時點 {fut['time']} 疑為日盤收盤價，基差僅供參考"
        except (ValueError, TypeError):
            pass
    oi = _safe(lambda: collect_futures_oi(as_of=as_of), {})
    if oi.get("status") != "ok":
        oi_note = f"恒指期貨持倉量本期暫缺（{oi.get('note') or oi.get('status')}）"
    else:
        oi_note = (f"主連持倉量 {oi['oi']:,} 張（已結算日 {oi['as_of']}；{oi['n_obs']} 個交易日歷史，"
                   f"{oi['first_date']} 起）；1 日 {oi['d1']:+,}／5 日 {oi['d5']:+,}／"
                   f"20 日 {oi['d20']:+,} 張；歷史分位 {oi['oi_pct_rank']}%"
                   + (f"；⚠️ {oi['roll_suspect']}" if oi.get("roll_suspect") else "")
                   + (f"；{oi['live_note']}" if oi.get("live_note") else ""))
    return {"futures": fut, "hsi_cash": hsi, "basis": basis,
            "basis_suspect": basis_suspect,
            "cash_as_of": (hsi or {}).get("as_of_date"),
            "futures_as_of": f"{(fut or {}).get('date')} {(fut or {}).get('time')}",
            "oi": oi, "oi_note": oi_note,
            "note": note,
            "status": "ok" if fut else "missing"}


# --------------------------------------------------------------------------
# 模块 5：南向资金（v2：改东财 datacenter 历史源，含已结算的上一交易日）
# --------------------------------------------------------------------------
def collect_southbound(state: dict) -> dict:
    """南向资金。

    v2 关键修复：原实现只用 push2 kamt/get（当日实时额度口径），08:30 采集时港股未开盘，
    只会回吐占位值（dayNetAmtIn == dayAmtThreshold、remain == 0），而该接口**从不返回
    上一交易日的结算净额** → 结果连续多次运行 100% missing、state 历史为空。

    新主源：东财 datacenter RPT_MUTUAL_DEAL_HISTORY（免 key，逐日）。实测：
      MUTUAL_TYPE 002=港股通(滬) / 004=港股通(深) / 006=南向合計，且 006 = 002 + 004 逐日精确成立；
      金额单位 = 百万元（÷100 → 亿元）；001/003/005 为北向（净买额已停止披露，为 null）。
    旧接口 kamt/get 保留为「当日盘中补充」（只在有有效实时值时使用）。
    """
    def _hist():
        url = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
               "?reportName=RPT_MUTUAL_DEAL_HISTORY&columns=ALL&pageSize=200&pageNumber=1"
               "&sortColumns=TRADE_DATE,MUTUAL_TYPE&sortTypes=-1,1")
        r = requests.get(url, headers=UA, timeout=25)
        r.raise_for_status()
        rows = ((r.json() or {}).get("result") or {}).get("data") or []
        if not rows:
            raise ValueError("empty RPT_MUTUAL_DEAL_HISTORY")
        return rows

    raw_rows = _retry(_hist, tries=3, delay=3.0) or []
    by_date: dict[str, dict] = {}
    for row in raw_rows:
        t = row.get("MUTUAL_TYPE")
        if t not in config.EM_MUTUAL_TYPES:
            continue
        d = (row.get("TRADE_DATE") or "")[:10]
        if not d:
            continue
        rec = by_date.setdefault(d, {"date": d})
        val = _to_float(row.get("NET_DEAL_AMT"))
        deal = _to_float(row.get("DEAL_AMT"))
        u = config.EM_MUTUAL_UNIT_TO_YI
        if t == "002":
            rec["sh2hk"] = None if val is None else round(val / u, 2)
            rec["sh2hk_deal"] = None if deal is None else round(deal / u, 2)
        elif t == "004":
            rec["sz2hk"] = None if val is None else round(val / u, 2)
            rec["sz2hk_deal"] = None if deal is None else round(deal / u, 2)
        else:  # 006 合计
            rec["total"] = None if val is None else round(val / u, 2)
            rec["deal"] = None if deal is None else round(deal / u, 2)
        rec["index_change"] = _to_float(row.get("INDEX_CHANGE_RATE"))

    history = [by_date[d] for d in sorted(by_date)][-12:]
    settled = [h for h in history if h.get("total") is not None]

    # 旧接口：仅在有有效（非占位）实时值时补充当日
    realtime = _safe(_kamt_realtime, {}) or {}
    today = realtime.get("today") or {}

    latest = settled[-1] if settled else {}
    if not latest and not today:
        note = ("南向資金數據暫缺：東財 datacenter（RPT_MUTUAL_DEAL_HISTORY）與 kamt 均無有效值"
                if raw_rows else "南向資金數據暫缺：東財 datacenter 接口無返回（可能被限流）")
    else:
        note = ""
    return {"latest": latest, "today": today, "history": settled[-10:],
            "realtime_source": realtime.get("source"),
            "unit": "億元人民幣（東財 datacenter 淨買入口徑，百萬元÷100）",
            "source": "eastmoney_datacenter_RPT_MUTUAL_DEAL_HISTORY",
            "status": "ok" if (latest or today) else "missing", "note": note}


def _kamt_realtime() -> dict:
    """旧源 push2 kamt/get：当日实时（盘中可用，盘后为占位值）。"""
    url = ("https://push2.eastmoney.com/api/qt/kamt/get"
           "?fields1=f1,f2,f3,f4&fields2=f51,f52,f53,f54,f55,f56"
           "&ut=b2884a393a59ad64002292a3e90d46a5")
    r = requests.get(url, headers=UA, timeout=20)
    d = r.json().get("data") or {}
    out = {}
    for k in ("sh2hk", "sz2hk", "hk2sh", "hk2sz"):
        v = d.get(k)
        if not v:
            out[k] = {"net": None, "date": None, "placeholder": True}
            continue
        net = _to_float(v.get("dayNetAmtIn"))
        th = _to_float(v.get("dayAmtThreshold"))
        # 休市/未刷新时东财返回占位值：净流入==当日额度 且 剩余额度==0（status=3）
        placeholder = (net is not None and th is not None and net >= th
                       and _to_float(v.get("dayAmtRemain")) == 0)
        out[k] = {"net": None if placeholder else net, "date": v.get("date2"),
                  "placeholder": placeholder}
    sh_raw = out["sh2hk"]["net"]
    sz_raw = out["sz2hk"]["net"]
    placeholder_hit = bool(out["sh2hk"]["placeholder"] or out["sz2hk"]["placeholder"])
    today = {}
    if sh_raw is not None or sz_raw is not None:
        sh = round(sh_raw / 10000, 2) if sh_raw is not None else None
        sz = round(sz_raw / 10000, 2) if sz_raw is not None else None
        today = {"sh2hk": sh, "sz2hk": sz, "total": round((sh or 0) + (sz or 0), 2),
                 "date": out["sh2hk"]["date"], "placeholder": placeholder_hit,
                 "source": "eastmoney_kamt_realtime"}
    return {"today": today, "source": "eastmoney_kamt_realtime"}


# --------------------------------------------------------------------------
# 模块 7：亚太 + A 股（v2：东财 push2 优先，yfinance 补，并防 partial bar）
# --------------------------------------------------------------------------
def collect_global_indices(yf_cache: Optional[dict] = None, em_cache: Optional[dict] = None) -> dict:
    """亚太市场（日经/KOSPI/台湾）+ A 股指数。

    v2：指数类主源改为东财 push2 快照（免 key、带 f86 时间戳，可判断数据新鲜度）；
        yfinance 作为补充/备份，且已剔除「未收盘的当日 partial bar」。
    """
    out: dict[str, dict] = {}
    _em = em_cache if em_cache else (em_index_snapshot(
        [(k, v) for k, v in config.EM_INDEX_SECID.items()
         if k in ("日經225", "韓國KOSPI")]) if config.USE_EM_INDEX else {})
    if config.USE_EM_INDEX and not config.USE_YF_PRIMARY_ASIA:
        for k in ("日經225", "韓國KOSPI"):
            if _em.get(k):
                out[k] = _em[k]
    _yf = yf_cache if yf_cache else yf_batch_last(
        ["^N225", "^KS11", "^TWII"], max_pcts={"^N225": 8.0, "^KS11": 8.0, "^TWII": 8.0})
    for key, ticker in (("日經225", "^N225"), ("韓國KOSPI", "^KS11"), ("台灣加權", "^TWII")):
        v = _yf.get(ticker)
        if v and (config.USE_YF_PRIMARY_ASIA or key not in out):
            out[key] = v
    # 第三级备份：新浪 int_ 系列（实测 int_nikkei 有值；int_kospi/int_taiex 常返回空串）
    missing_keys = [k for k in ("日經225", "韓國KOSPI", "台灣加權") if k not in out]
    if missing_keys:
        code_map = {"日經225": "int_nikkei", "韓國KOSPI": "int_kospi", "台灣加權": "int_taiex"}
        si = _safe(lambda: sina_fetch(",".join(code_map[k] for k in missing_keys)), {})
        for k in missing_keys:
            p = parse_sina_int(si.get(code_map[k]))
            if p:
                out[k] = p
    # 标注每根数据是「已收盘」还是「盘中」：08:30 采集时东京/首尔已开盘 30~60 分钟，
    # 若不标注，模型会把盘中瞬时值当昨日收盘引用（10-28 那次 KOSPI +6.62% 就是这么来的）
    now_utc = dt.datetime.now(UTC)
    for name, rec in out.items():
        rec["session_state"] = _session_state(name, rec, now_utc)
    # A股（新浪；字段与 rt_hk 不同，必须用 parse_a_share）
    a = _safe(lambda: sina_fetch("sh000001,sz399001,sz399006"), {})
    a_out = {}
    for c, n in (("sh000001", "上證指數"), ("sz399001", "深證成指"), ("sz399006", "創業板指")):
        p = parse_a_share(a.get(c))
        if p:
            a_out[n] = {"last": p["last"], "pct": p["pct"], "prev_close": p["prev_close"],
                        "open": p["open"], "high": p["high"], "low": p["low"], "name": p["name"]}
    return {"asia": out, "a_share": a_out,
            "note": "" if out else "亚太指数暂缺：东财 push2 与 yfinance 均无回传（限流/网络），请核查",
            "source": ("eastmoney_push2+yfinance+sina" if config.USE_EM_INDEX else "yfinance+sina")}


# --------------------------------------------------------------------------
# 港股核心权重股 / 历史序列
# --------------------------------------------------------------------------
def collect_hk_stocks() -> dict:
    """港股核心权重股快照（收盘/涨跌/成交额/成交量）。

    v3.2：带上 turnover(f[11], 港元) 与 volume(f[12], 股)。上一版这里只保留了价格字段，
    模型写「成交 2143 億港元」时无数据可溯源，被数字溯源判成幻觉（实测 10-30 19:43 那次）。
    """
    codes = ",".join("rt_hk" + c for c in config.HK_CORE)
    data = _safe(lambda: sina_fetch(codes), {})
    out = {}
    for c, name in config.HK_CORE.items():
        p = parse_rt_hk(data.get("rt_hk" + c))
        if p:
            out[c] = {"name": name, "last": p["last"], "pct": p["pct"],
                      "prev_close": p["prev_close"], "high": p["high"], "low": p["low"],
                      "turnover_hkd": p.get("turnover"),
                      "turnover_yi_hkd": (round(p["turnover"] / 1e8, 2)
                                          if p.get("turnover") else None),
                      "volume_share": p.get("volume"),
                      "as_of_date": p.get("as_of_date")}
    # 单位实测：个股 rt_hk 的 f[11]=成交额(港元)、f[12]=成交量(股)；
    # 但指数 rt_hkHSI 的 f[11] 单位是**千港元**（实测 214,317,819.786 = 2143 亿港元，
    # 与腾讯日 K 的 amount=214,317,819,786 完全对上）。为避免单位坑，整市成交额改用日 K 的 amount。
    return {"stocks": out, "source": "sina_rt_hk",
            "status": "ok" if out else "missing",
            "unit_note": "turnover_yi_hkd 單位=億港元（個股口徑 f[11]/1e8）；volume_share 單位=股"}


def tencent_kline(symbol: str, days: int = 8) -> list[dict]:
    """腾讯财经日 K 线：symbol 形如 hkHSI / hkHSTECH / hk00700（已实测可用）。

    返回 [{date, open, close, high, low}]，按日期升序。Yahoo 无 ^HSTECH 符号，恒生科技改用此源。
    """
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{days + 2},qfq"
    r = requests.get(url, headers=UA, timeout=20)
    j = r.json()
    if j.get("code") != 0:
        return []
    node = j.get("data", {}).get(symbol, {})
    rows_raw = node.get("day") or node.get("qfqday") or []
    rows = []
    for row in rows_raw:
        if len(row) < 3:
            continue
        close = _to_float(row[2])  # [date, open, close, high, low, amount(港元), ...]
        if close is not None:
            rec = {"date": row[0], "close": round(close, 2)}
            if len(row) > 4:
                rec["open"] = _to_float(row[1])
                rec["high"] = _to_float(row[3])
                rec["low"] = _to_float(row[4])
            if len(row) > 5:
                amt = _to_float(row[5])
                if amt:   # v3.2：整市成交额（港元）。实测 hkHSI 10-30 = 214,317,819,786 ≈ 2143 亿
                    rec["amount_hkd"] = amt
                    rec["amount_yi_hkd"] = round(amt / 1e8, 2)
            rows.append(rec)
    return rows[-days:]


def collect_hsi_history(days: int = 8, last_trade_date: Optional[str] = None,
                        long_days: Optional[int] = None) -> dict:
    """恒指/恒生科技近 N 个交易日收盘序列（腾讯 K 线主源，yfinance 备用）。

    v2：过滤 date > last_trade_date 的 bar —— 盘中/午后手工跑时，腾讯日 K 会带上当日
        未收盘的 partial bar，混进「近 8 日收盘」会污染支持/阻力与预测回填。
    v4.1：`long_days` 额外回传 `HSI_LONG/HSTECH_LONG`（给 systems.py 的五大系统用：
        双均线要 SMA250、VCP 要 SMA200、走前式重放还要留样本）。只多发一次 HTTP，
        因为腾讯 fqkline 同一条链就能回 900 根；图表/正文仍只吃 days 根。
    """
    out = {}
    fetch_days = max(int(days), int(long_days or 0))
    for key, symbol in (("HSI", "hkHSI"), ("HSTECH", "hkHSTECH")):
        h = _safe(lambda s=symbol, d=fetch_days: tencent_kline(s, d), [])
        if not h:
            h = _safe(lambda s=key, d=fetch_days: yf_history({"HSI": "^HSI", "HSTECH": "^HSTECH"}[s], d), [])
        if last_trade_date:
            h = [x for x in (h or []) if x["date"] <= last_trade_date]
        if not h:
            continue
        out[key] = h[-days:]
        if long_days and long_days > days:
            out[key + "_LONG"] = h[-long_days:]
    return out


# --------------------------------------------------------------------------
# CCASS（best-effort）
# --------------------------------------------------------------------------
def collect_hkex_options(days: int = 3, underlyings: str = "HSI,PHS,MHI,TCH,ALB") -> dict:
    """v4.8：每日簡報順便補 HKEX 期權檔＋參與者持倉（用戶要求唔另設排程）。
    失敗唔阻住簡報出街 → 只記 status。"""
    try:
        from . import hkexdata
        a = hkexdata.collect_rp006(days=days, underlyings=underlyings)
        b = hkexdata.collect_participant()
        st = "ok" if a.get("status") == "ok" and b.get("status") == "ok" else "degraded"
        return {"status": st, "rp006": a, "participant": b}
    except Exception as e:  # noqa: BLE001
        log.warning("HKEX 期權採集失敗：%s", e)
        return {"status": "error", "note": f"{type(e).__name__}: {e}"}


def collect_ccass(date_str: str) -> dict:
    """模块8：CCASS 核心权重持仓（精简版）。

    标准 ASP.NET 表单流程（已实测修复）：
    - 搜索按钮是 LinkButton（__doPostBack），提交必须带 __EVENTTARGET=btnSearch；
    - 日期格式必须为 YYYY/MM/DD（txtShareholdingDate / originalShareholdingDate），
      today 为紧凑 YYYYMMDD；
    - 每次 POST 后 __VIEWSTATE 会更新，下一次查询必须复用新的令牌；
    - 成功标志：返回表格含 class 'table-sort' / 'table-mobile-list'。
    失败则优雅降级，由渲染层标注暂缺。
    """
    try:
        import bs4
        s = requests.Session()
        s.headers.update(UA)
        page = None
        for _try in range(3):          # v4.8.3：線上實測偶爾整批「搜索未返回結果」→ 首頁重試三次
            try:
                page = s.get("https://www3.hkexnews.hk/sdw/search/searchsdw.aspx", timeout=30)
                if page.status_code == 200 and "__VIEWSTATE" in page.text:
                    break
            except Exception as e:  # noqa: BLE001
                log.warning("CCASS 首頁第 %d 次失敗：%s", _try + 1, type(e).__name__)
            time.sleep(3 * (_try + 1))
        pt = page.text if page is not None else ""
        vs = re.search(r'name="__VIEWSTATE" id="__VIEWSTATE" value="([^"]*)"', pt)
        vg = re.search(r'name="__VIEWSTATEGENERATOR" id="__VIEWSTATEGENERATOR" value="([^"]*)"', pt)
        if not (vs and vg):
            return {"status": "missing", "note": "無法獲取 CCASS 表單令牌（已重試 3 次）"}

        y, m, d = date_str.split("-")
        date_slash = f"{y}/{m}/{d}"
        date_compact = f"{y}{m}{d}"

        results = {}
        ok_count = 0
        viewstate = vs.group(1)
        viewgen = vg.group(1)
        deadline = time.time() + 120  # 8 隻股 × 40s 最壞 5 分+；被攔截時總超時 120s 提前結束
        for code in config.CCASS_WATCH:
            if time.time() > deadline:
                log.warning("CCASS deadline hit after %d stocks, return partial", ok_count)
                break
            data = {
                "__VIEWSTATE": viewstate, "__VIEWSTATEGENERATOR": viewgen,
                "__EVENTTARGET": "btnSearch", "__EVENTARGUMENT": "",
                "today": date_compact, "sortBy": "shareholding", "sortDirection": "desc",
                "originalShareholdingDate": date_slash, "alertMsg": "",
                "txtShareholdingDate": date_slash, "txtStockCode": code, "txtStockName": "",
                "txtParticipantID": "", "txtParticipantName": "", "txtSelPartID": "",
            }
            tbl = None
            for _try in range(2):      # v4.8.3：單隻搜索偶爾俾人攔 → 每隻重試一次（受 deadline 管）
                r = None
                try:
                    r = s.post("https://www3.hkexnews.hk/sdw/search/searchsdw.aspx", data=data, timeout=40)
                except Exception as e:  # noqa: BLE001
                    log.warning("CCASS %s 第 %d 次搜索失敗：%s", code, _try + 1, type(e).__name__)
                if r is not None:
                    m_vs = re.search(r'name="__VIEWSTATE" id="__VIEWSTATE" value="([^"]*)"', r.text)
                    if m_vs:
                        viewstate = m_vs.group(1)
                    m_vg = re.search(r'name="__VIEWSTATEGENERATOR" id="__VIEWSTATEGENERATOR" value="([^"]*)"', r.text)
                    if m_vg:
                        viewgen = m_vg.group(1)
                    soup = bs4.BeautifulSoup(r.text, "lxml")
                    tbl = (soup.find("table", class_=re.compile("table-sort"))
                           or soup.find("table", class_=re.compile("mobile-list"))
                           or soup.find("table", {"id": "searchResult"}))
                if tbl is not None:
                    break
                if time.time() < deadline:
                    time.sleep(4)
            if not tbl:
                results[code] = {"error": "no result table"}
                continue
            rows = []
            for tr in tbl.find_all("tr")[1:]:
                tds = [td.get_text(strip=True) for td in tr.find_all("td")]
                if len(tds) >= 5:
                    pid = re.sub(r"^Participant ID\s*:?\s*", "", tds[0])
                    name = re.sub(r"^Name of CCASS Participant[^:]*:?\s*", "", tds[1])
                    shares = re.sub(r"[^\d]", "", tds[3])
                    pct_raw = re.sub(r"^% of the total[^:]*:?\s*", "", tds[4])
                    pct = re.sub(r"[^\d.%-]", "", pct_raw)
                    rows.append({"participant": name, "id": pid,
                                 "shares": shares, "pct": pct})
            if not rows:
                results[code] = {"error": "empty table"}
                continue
            results[code] = {"top": rows[:10], "total_rows": len(rows)}
            ok_count += 1
        if ok_count == 0:
            return {"status": "missing", "date": date_str,
                    "note": "CCASS 搜索未返回結果（可能被網絡攔截），本期暫缺", "data": {}}
        if ok_count < len(config.CCASS_WATCH):
            return {"status": "partial", "date": date_str, "data": results,
                    "note": f"CCASS 部分完成（{ok_count}/{len(config.CCASS_WATCH)} 隻，總超時提前結束）"}
        return {"status": "ok", "date": date_str, "data": results}
    except Exception as e:  # noqa: BLE001
        log.warning("CCASS unavailable: %s", e)
        return {"status": "missing", "note": f"CCASS 抓取失敗（{type(e).__name__}），本期暫缺"}


def _li_side(name: str) -> str:
    """判断杠反产品是「多方工具」还是「空方工具」（名字来自行情返回，不硬编码，避免贴错名）。

    实测南方东英 CSOP 的命名：FL2＝每日 (+2x) 杠杆、FI2＝每日反向 (-2x)、XI2＝每日 (-2x) 极端反向、
    SI＝每日反向 (-1x)。所以看的是 FL/FI/XI/SI 前缀 + 中文「多/空/反向」，不是 `\bXI\b` 这种词边界
    （"XI2CSOPHSTECH" 里 XI 后面紧跟 2，词边界写法会全部判成 unknown——实测踩过）。
    """
    n = (name or "").upper()
    if re.search(r"XI2|FI2|\bSI\b|-2X|2X ?(INVERSE|SHORT)|REVERSE|INVERSE|反向|做空|每日反向", n):
        return "short"
    if re.search(r"FL2|\+2X|2X ?(LONG|LEVERAGE)|LEVERAGE|做多|每日 \+|每日（?\+", n):
        return "long"
    return "unknown"


def collect_li_etfs(prev_snapshot: Optional[dict] = None) -> dict:
    """v3.6 新增：杠反 ETF（散户拥挤度代理）。两层数据：

    1) 当日成交额 + 近 5 日均成交额（腾讯日 K 的 amount 列）→ 立刻可用的「放量」代理；
    2) 已发行单位（份额）与每单位净值：腾讯 hk 行情尾部字段带这两列（实测 07552 返回
       814,600,000 与 2.509）→ 落 state 后下次运行做差分，得到真正的「份额变化」。
    方向按名字判：XI/-2x/Reverse/反向/做空 = 空方工具；XL/2x/Long/做多 = 多方工具。
    """
    out: dict[str, Any] = {"status": "missing", "rows": [], "note": "",
                           "unit_note": "turnover 單位=港元；units=已發行單位（個）；units_chg_pct=相對上一次快照"}
    codes = [str(c) for c in (getattr(config, "LI_ETF_CODES", []) or [])]
    if not getattr(config, "LI_ETF_ON", True) or not codes:
        out["note"] = "LI_ETF_ON=0，杠反 ETF 代理未啟用"
        return out
    txt = _safe(lambda: requests.get(
        "https://hq.sinajs.cn/list=" + ",".join("rt_hk" + c for c in codes),
        headers=SINA_HEADERS, timeout=15).text, "")
    rows: list[dict] = []
    for ln in txt.strip().splitlines():
        if "=" not in ln:
            continue
        m = re.search(r"hq_str_rt_hk(\d+)", ln)
        code = m.group(1) if m else None
        q = parse_rt_hk(ln.split("=", 1)[1])
        if not q or not code:
            continue
        name = f"{q.get('name') or ''} {q.get('en_name') or ''}".strip()
        k = _safe(lambda c="hk" + code: tencent_kline(c, 8), [])
        amts = [b.get("amount_hkd") for b in (k or []) if b.get("amount_hkd")]
        avg5 = (sum(amts[-5:]) / len(amts[-5:])) if amts else None
        cur = q.get("turnover")
        rows.append({"code": code, "name": name, "side": _li_side(name),
                     "last": q.get("last"), "pct": q.get("pct"),
                     "turnover_hkd": cur,
                     "turnover_yi_hkd": (round(cur / 1e8, 2) if cur else None),
                     "avg_turnover_5d_yi_hkd": (round(avg5 / 1e8, 2) if avg5 else None),
                     "turnover_ratio_vs_5d": (round(cur / avg5, 2) if cur and avg5 else None),
                     "as_of_date": q.get("as_of_date")})
    tx = _safe(lambda: requests.get("https://qt.gtimg.cn/q=" + ",".join("hk" + c for c in codes),
                                    headers=UA, timeout=15).text, "")
    unit_map: dict[str, dict] = {}
    for ln in tx.strip().splitlines():
        m = re.match(r'v_hk(\d+)="(.*)"', ln.strip().rstrip(";"))
        if not m:
            continue
        code, f = m.group(1), m.group(2).split("~")
        price = _to_float(f[3]) if len(f) > 3 else None
        gp = next((i for i, v in enumerate(f) if str(v).startswith("GP-")), None)
        seg = f[gp:] if gp is not None else f[-16:]
        nums = [(_to_float(v) or 0.0) for v in seg]
        big = [v for v in nums if v > 1e7]
        # 每单位净值：取「与现价最接近」的那个（实测 07552 尾部既有 2.509 也有 50.0，
        # 用「最小的正数」会挑到 50.0 这种发行价/面值 → 溢价率算出来是错的）
        nav = None
        if price:
            cand = [v for v in nums if 0 < v < 1e6 and abs(v / price - 1) < 0.6]
            nav = min(cand, key=lambda v: abs(v / price - 1)) if cand else None
        unit_map[code] = {"units": (max(big) if big else None), "nav": nav, "tx_price": price}
    prev = (prev_snapshot or {}).get("units") or {}
    prev_date = (prev_snapshot or {}).get("date")
    for r in rows:
        u = unit_map.get(r["code"]) or {}
        r["units"] = u.get("units")
        r["nav"] = u.get("nav")
        if r.get("last") and u.get("nav"):
            r["prem_disc_pct"] = round((r["last"] / u["nav"] - 1) * 100, 2)
        pu = prev.get(r["code"])
        if r.get("units") and pu and prev_date and prev_date != r.get("as_of_date"):
            r["units_prev"], r["units_prev_date"] = pu, prev_date
            r["units_chg_pct"] = round((r["units"] / pu - 1) * 100, 3)
    out["rows"] = rows
    out["status"] = "ok" if rows else "missing"
    if rows and not any(r.get("units_chg_pct") is not None for r in rows):
        out["note"] = (f"份額差分要等下一次运行（需兩個不同數據日的快照；上次快照日={prev_date or '無'}）"
                       "→ 本期先用成交額放量代理")
    out["snapshot"] = {"date": (rows[0].get("as_of_date") if rows else None),
                       "units": {r["code"]: r.get("units") for r in rows if r.get("units")}}
    return out


def ccass_diff(cur: dict, prev: Optional[dict]) -> dict:
    """v2 新增：把两日 CCASS 快照按参与者 ID 对齐，产出真实的增/减仓（模块 8 的信号来源）。

    原实现只给「前八大托管结构」静态快照，模型自己也只能说「無法判斷增減倉方向」。
    差分不落 HTTP，只吃 state 里存的上一期快照。
    """
    out: dict[str, Any] = {"status": "missing", "moved": {}, "note": ""}
    if not prev or prev.get("status") not in ("ok", "partial"):
        out["note"] = "無上一交易日 CCASS 快照，本期僅為靜態快照（下次運行起可做增減倉差分）"
        return out
    if not cur or cur.get("status") not in ("ok", "partial"):
        out["note"] = "本期 CCASS 未取到，無法差分"
        return out
    # v3.2：CCASS 披露滞后（T+1）。同一天内多次运行时，两期快照的「數據日」相同 →
    # 没有新披露可比，这不是故障，别再用「無可對齊的持股變動」这种误导文案（实测 10-30 两次运行）。
    if prev.get("date") and prev.get("date") == cur.get("date"):
        out["status"] = "same_date"
        out["note"] = (f"兩期快照的 CCASS 數據日均為 {cur.get('date')}（披露滞后 T+1，尚未出新數据）"
                       "→ 本期只列靜態持倉結構，差分需等到下一個數據日")
        return out
    moved: dict[str, list] = {}
    for code, c in (cur.get("data") or {}).items():
        p = prev.get("data", {}).get(code)
        if not p or "top" not in p or "top" not in c:
            continue
        prev_map = {r["id"]: r for r in p["top"]}
        rows = []
        for r in c["top"]:
            old = prev_map.get(r["id"])
            if not old:
                continue
            a, b = _to_float(r["shares"]), _to_float(old["shares"])
            if a is None or b is None or a == b:
                continue
            rows.append({"participant": r["participant"], "id": r["id"],
                         "shares": int(a), "delta": int(a - b),
                         "delta_pct": round((a / b - 1) * 100, 3) if b else None,
                         "pct_of_total": r["pct"],
                         "prev_shares": int(b)})
        rows.sort(key=lambda x: abs(x["delta"]), reverse=True)
        if rows:
            moved[code] = rows[:6]
    if not moved:
        out["note"] = f"兩日快照（{prev.get('date')} → {cur.get('date')}）無可對齊的持股變動"
        return out
    return {"status": "ok", "moved": moved,
            "prev_date": prev.get("date"), "cur_date": cur.get("date"),
            "unit": "股（CCASS 持股量差分）",
            "note": f"差分區間 {prev.get('date')} → {cur.get('date')}"}


# --------------------------------------------------------------------------
# 牛熊证街货（best-effort）
# --------------------------------------------------------------------------
# 恒生「認股證及牛熊證超級市場」街貨分布圖嘅 JSON 接口。
# ⚠️ 2026-11-30 實測記錄（用戶問「點解冇牛熊證資料」）：舊 microsite **整套遷移**——
#   `cbbc.hangseng.com/*` 全部 **301 → https://www.hangseng.com/warrants/**，
#   舊 data path 冇咗，跟住 301 攞返嘅係 153 KB HTML 站殼，`r.json()` 就爆
#   `Expecting value: line 1 column 1 (char 0)`（線上 run 46330788867 就係咁，11-03→11-27 全部 ok、11-30 起 missing）。
#   新 path 由站殼 page JS `/warrants/home/js/page/cbbc/osMap.js` 搵到：
#   `$.getJSON(${window.basePath}/${lang}/data/cbbcBandChart?pricedetails=1&ucode=..&step=10&spread=..&sdate=..)`，
#   `basePath='/warrants'`、`lang='zh-hk'`。實測返嚟嘅 **Content-Type 居然係 `text/html`，但 body 係 JSON**
#   → 判據必須係「body 開頭係唔係 `{`」，唔准睇 content-type。字段結構與舊站完全相同
#   （`mainData[].{fr,to,ty,d1..d6,o1..o6}`、`furtherData.{sdate,sumBull,sumBear,udates}`）。
_CBBC_BASES = [
    "https://www.hangseng.com/warrants/zh-hk/data/cbbcBandChart",     # 2026-11-30 實測可用
    "https://www.hangseng.com/warrants/en/data/cbbcBandChart",        # 同站英文版（404，留住等佢返嚟）
    "https://www.cbbc.hangseng.com/zh-cn/data/cbbcBandChart",         # 舊站（已 301，留住等佢 cut back）
]
_CBBC_PREFER: list[str] = []     # 本進程實測成功嘅 base，下次擺前試


def _cbbc_json(base: str, date_str: str):
    """打一個 cbbcBandChart base，返 (dict|None, 錯誤說明|None)。"""
    q = f"?pricedetails=0&ucode=HSI&step=10&spread=100" + (f"&sdate={date_str}" if date_str else "")
    try:
        r = requests.get(base + q, headers=UA, timeout=30)
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}"
    body = getattr(r, "text", None)
    if body is None:                      # 測試用嘅 fake response 只有 json()
        try:
            return r.json(), None
        except Exception as e:  # noqa: BLE001
            return None, f"无 text 且 json() 失败：{type(e).__name__}"
    body = body.lstrip()
    if r.status_code != 200 or not body.startswith("{"):
        head = re.sub(r"\s+", " ", body[:30])
        return None, (f"HTTP {r.status_code}／非 JSON（{len(getattr(r, 'content', '') or body)} bytes，"
                      f"開頭「{head}」）")
    try:
        return json.loads(body), None
    except Exception as e:  # noqa: BLE001
        return None, f"JSON 解析失敗 {type(e).__name__}"


def _cbbc_from_cache(state: dict, date_str: str) -> Optional[dict]:
    """源整組失效時，用上一個成功日嘅**完整街貨**（存喺 state["cbbc_last"]）頂住，
    但一律標 `stale`＋數據日，唔准當做當日值。超過 `CBBC_STALE_MAX_DAYS` 日就照樣报 missing。
    """
    last = (state or {}).get("cbbc_last") or {}
    if not (last.get("bull") or last.get("bear")):
        return None
    d0, d1 = last.get("date"), date_str
    age = None
    try:
        import datetime as _dt
        age = (_dt.date.fromisoformat(d1) - _dt.date.fromisoformat(d0)).days
    except (TypeError, ValueError):
        pass
    if age is not None and age > int(getattr(config, "CBBC_STALE_MAX_DAYS", 3)):
        return None
    out = dict(last)
    out["status"] = "stale"
    out["stale_age_days"] = age
    out["note"] = (f"⚠️ 恒生街貨源本期取唔到，以下係 **{d0}** 嘅最近可用值"
                   + (f"（{age} 日前）" if age is not None else "")
                   + "；唔准當做當日值，趨勢/占比都要講明數據日")
    return out


def collect_cbbc_street(date_str: str, state: dict | None = None) -> dict:
    """模块9：恒指牛熊证街货分布（双向条形图数据源）。

    数据源：恒生银行认权证及牛熊证超级市场 cbbcBandChart JSON 接口
    （与豆包原定时任务同源；港交所每日 xls 已实测各种 URL 模式全 404，属死路）。
    v4.8.7：接口 URL 改做**候選清單**逐一試（站點 2026-11-30 遷移，見 `_CBBC_BASES` 記錄），
    全部失敗再用 `state["cbbc_last"]` 退做 `stale`，两者都冇先报 missing。

    接口字段（已实测）：
    - mainData[]: {fr, to, ty(bull/bear), d1..d6(相對期指張數近6日), o1..o6(對沖股數千)}
    - furtherData: {sdate(实际数据日期), sumBull[6], sumBear[6], udates[6]}

    v2：除 d1（最新一日）外，额外取 d1..d6 做 6 日街货趋势与重心移动。
    """
    attempts: list[str] = []
    j = used = None
    order = _CBBC_PREFER + [b for b in _CBBC_BASES if b not in _CBBC_PREFER]
    for base in order:
        got, err = _cbbc_json(base, date_str)
        if got is None:
            attempts.append(f"{base}: {err}")
            continue
        if got.get("mainData"):
            j, used = got, base
            if _CBBC_PREFER[:1] != [base]:
                _CBBC_PREFER.insert(0, base)
            break
        attempts.append(f"{base}: mainData 空")
    if j is None:
        cached = _cbbc_from_cache(state, date_str)
        if cached:
            cached["attempts"] = attempts
            log.warning("CBBC street 全部源失效，退回缓存值（數據日 %s）", cached.get("date"))
            return cached
        log.warning("CBBC street unavailable: %s", " | ".join(attempts)[:400])
        return {"status": "missing", "note": "牛熊街貨數據源暫不可用，本期暫缺", "attempts": attempts}
    try:
        md = j.get("mainData") or []
        if not md:
            return {"status": "missing", "note": "恒生街貨接口未返回數據，本期暫缺", "attempts": attempts}
        bulls, bears = [], []
        bull_hist, bear_hist = [], []   # 6 日合计（sumBull/sumBear 优先，缺失则自算）
        for item in md:
            ty = item.get("ty")
            fr = _to_float(item.get("fr"))
            d1 = _to_float(item.get("d1"))
            series = [ _to_float(item.get(f"d{n}")) for n in range(1, 7) ]
            if fr is None or d1 is None:
                continue
            if ty == "bull":
                bulls.append((int(fr), round(d1, 1)))
                bull_hist.append(series)
            elif ty == "bear":
                bears.append((int(fr), round(d1, 1)))
                bear_hist.append(series)
        bulls.sort(key=lambda kv: -kv[0])
        bears.sort(key=lambda kv: -kv[0])
        if not bulls and not bears:
            return {"status": "missing", "note": "恒生街貨接口返回空表，本期暫缺"}
        fd = j.get("furtherData") or {}
        sum_bull = fd.get("sumBull") or []
        sum_bear = fd.get("sumBear") or []
        ratio_note = ""
        if sum_bull and sum_bear:
            try:
                tb, tr = float(sum_bull[0]), float(sum_bear[0])
                if tb + tr > 0:
                    ratio_note = (f"牛證 {tb/(tb+tr)*100:.1f}% : 熊證 {tr/(tb+tr)*100:.1f}%"
                                  f"（數據日期 {fd.get('sdate') or date_str} 收市後）")
            except (TypeError, ValueError):
                pass

        def _sum_series(mat):
            if not mat:
                return []
            return [round(sum((row[i] or 0) for row in mat), 1) for i in range(6)]

        hist_bull = sum_bull or _sum_series(bull_hist)
        hist_bear = sum_bear or _sum_series(bear_hist)

        # v3：接口给的 sumBull[0]=最新（udates[0]=最新），模型极易把顺序读反（10-30 那次它写
        # “由 8679 遞減至 7469” 恰好是逆序读法）。这里统一成「按日期升序 + 数值」的序列，
        # 并保留原始顺序说明，杜绝方向性错误。
        hist_dates = fd.get("udates") or []
        pairs_hist = []
        for i in range(min(len(hist_bull), len(hist_bear), 6)):
            pairs_hist.append({"date_newest_first": (hist_dates[i] if i < len(hist_dates) else None),
                               "bull": _to_float(hist_bull[i]), "bear": _to_float(hist_bear[i])})
        # 升序（旧→新）供趋势判断与绘图
        pairs_hist_asc = list(reversed(pairs_hist))
        hist_dates_asc = list(reversed(hist_dates))[:6]

        def _heavy_zone(pairs):
            """重货带：街货张数合计最大的 100 点区间段。"""
            m = {fr: 0.0 for fr, _ in pairs}
            for fr, oi in pairs:
                m[fr] = m.get(fr, 0.0) + oi
            if not m:
                return None
            best = max(m.items(), key=lambda kv: kv[1])
            return {"band": f"{best[0]}-{best[0]+99}", "count": best[1]}

        return {"status": "ok", "bull": bulls, "bear": bears,
                "date": fd.get("sdate") or date_str,
                # v3：history 为「旧→新」的 {date, bull, bear}，避免模型把顺序读反
                "history_asc": [{"date": (hist_dates_asc[i] if i < len(hist_dates_asc) else None),
                                 "bull": p["bull"], "bear": p["bear"]}
                                for i, p in enumerate(pairs_hist_asc)],
                "history_raw_order": "接口 sumBull/udates 的第 0 项＝最新一天",
                "udates": fd.get("udates") or [],
                "ratio": ratio_note,
                "history": {"order": "舊→新（最後一項＝最新交易日）",
                            "dates": hist_dates_asc,
                            "bull": [p["bull"] for p in pairs_hist_asc],
                            "bear": [p["bear"] for p in pairs_hist_asc]},
                "bull_heavy": _heavy_zone(bulls), "bear_heavy": _heavy_zone(bears),
                # v4.1 口徑更正（用戶問「數據是不是最新」時查出來的）：接口欄位是「相對期指張數」
                # （按恒指期貨合約歸一），唔係牛熊證實際張數。舊版喺圖同正文寫「878 張」係口徑錯誤。
                "unit": "相對期指張數（恒生銀行官網口徑；按恒指期貨合約歸一，唔係牛熊證實際張數）",
                "cadence": "收市後更新嘅 T-1 結算值（唔係即時）：盤前 08:30 觸發時能拿到嘅最新值就係「對上一交易日收市後」。"
                           "實測 2026-11-20 03:00 要求 sdate=2026-11-20 → 返回 sdate=2026-11-19。",
                "coverage": "全市場口徑（所有發行商合併），由恒生銀行「認股證及牛熊證超級市場」發布，"
                            "資訊由財經智珠網／港交所資訊服務提供。",
                "note": ratio_note,
                "source_url": used,
                "attempts": attempts}
    except Exception as e:  # noqa: BLE001
        log.warning("CBBC street 解析失敗：%s（url=%s）", e, used)
        cached = _cbbc_from_cache(state, date_str)
        if cached:
            return cached
        return {"status": "missing", "note": f"牛熊街貨接口解析失敗（{type(e).__name__}），本期暫缺",
                "attempts": attempts}


def _cbbc_with_state_cache(state: dict, date_str: str) -> dict:
    """取街貨；成功就把完整结果存落 `state["cbbc_last"]`，畀下次全組源失效時兜底（stale）。

    點解要自己存一份：`state["cbbc_bands"]` 得返兩側頭 30 檔同張數，冇 `history`（六日趨勢）、
    冇占比、冇重貨帶，頂唔住模組 9 成個表格。呢份完整 street dict 只有幾 KB，一日覆蓋一次。
    """
    got = collect_cbbc_street(date_str, state)
    if got.get("status") == "ok" and state is not None:
        try:
            state["cbbc_last"] = dict(got, saved_on=dt.date.today().isoformat())
        except Exception:  # noqa: BLE001
            pass
    return got


# --------------------------------------------------------------------------
def yahoo_daily(symbol: str = "^HSI", rng: str = "max") -> list[dict]:
    """Yahoo 日線（本地回測用：`range=max` 可攞到幾十年；Runner/本机常被限流就有就冇，唔造假）。

    與 `collect_hsi_history`（日產簡報用、騰訊為主）分開：呢個只俾回測腳本用，
    帶 tz＝港股當地時區、单位＝點。回測要多源互證見 `scripts/fetch_backtest_data.py`。
    """
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol.replace('^', '%5E')}"
           f"?interval=1d&range={rng}&includePrePost=false")
    r = requests.get(url, headers={**UA, "Accept": "application/json"}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"yahoo v8 http {r.status_code}")
    res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
    ts, quote = res.get("timestamp") or [], ((res.get("indicators") or {}).get("quote") or [{}])[0]
    try:
        tz = zoneinfo.ZoneInfo("Asia/Hong_Kong")
    except Exception:  # noqa: BLE001
        tz = dt.timezone.utc
    out = []
    for k, t in enumerate(ts):
        o, h, l, c = (_to_float((quote.get("open") or [None] * len(ts))[k]),
                      _to_float((quote.get("high") or [None] * len(ts))[k]),
                      _to_float((quote.get("low") or [None] * len(ts))[k]),
                      _to_float((quote.get("close") or [None] * len(ts))[k]))
        if None in (o, h, l, c) or h < l:
            continue
        d = dt.datetime.fromtimestamp(t, dt.timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        out.append({"date": d, "open": o, "high": h, "low": l, "close": c,
                    "volume": _to_float((quote.get("volume") or [None] * len(ts))[k])})
    out.sort(key=lambda x: x["date"])
    return out


def sina_hsi_futures_daily() -> list[dict]:
    """恒指**期貨**主連日線（新浪 `getGlobalFuturesDailyKLine?symbol=HSI`）。

    2026-11-20 实测：2,534 根，**2016-11-21 → 今**（≈9 年），免費無 key、唔使跑 JS。
    用途：本地回測想要比現貨更長的日線，或想互證「期貨口徑 vs 現貨口徑」（基差、换月）。
    ⚠️ 口徑：呢度係**期貨**（含夜期結算價、未做換月調整 → 跨月有人为跳空），
       唔係恒指現貨。做現貨策略時唔好用它做回測基准；兩者混用会污染結果。
    """
    url = ("https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20t=/"
           "GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=HSI")
    txt = requests.get(url, headers=UA, timeout=30).text
    body = txt[txt.find("(") + 1:txt.rfind(")")]
    arr = json.loads(body)
    out: list[dict] = []
    for r in arr or []:
        o, h, l, c = (_to_float(r.get("open")), _to_float(r.get("high")),
                      _to_float(r.get("low")), _to_float(r.get("close")))
        d = str(r.get("date") or "")[:10]
        if not d or None in (o, h, l, c) or h < l:
            continue
        out.append({"date": d, "open": o, "high": h, "low": l, "close": c,
                    "volume": _to_float(r.get("volume")) or _to_float(r.get("amount"))})
    out.sort(key=lambda x: x["date"])
    return out


# --------------------------------------------------------------------------
# 30 分鐘現貨恒指（v4.2，多週期層用）
# --------------------------------------------------------------------------
def yahoo_kline(symbol: str = "^HSI", interval: str = "30m", rng: str = "60d") -> list[dict]:
    """Yahoo v8 chart API 直取 intraday K 線（通用：interval 支援 5m/15m/30m/60m/1d…）。

    yfinance 被限流时的备份路；30m 實測 200 時返回 828 根。
    ⚠️ Yahoo 對 intraday 有深度上限：5m 只俾到大約 60 個交易日（range 最大 60d），
       8 小時 × 60 日 ≈ 每交易日 78 根（09:30–16:00 扣午休）→ 輸出欄位一律用實際根數/日數，
       唔准寫死「60 日样本」。
    """
    import datetime as _dt

    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol.replace('^', '%5E')}"
           f"?interval={interval}&range={rng}&includePrePost=false&events=div%2Csplit")
    r = requests.get(url, headers={**UA, "Accept": "application/json"}, timeout=25)
    if r.status_code != 200:
        raise RuntimeError(f"yahoo v8 http {r.status_code}")
    res = ((r.json().get("chart") or {}).get("result") or [{}])[0]
    ts, quote = res.get("timestamp") or [], ((res.get("indicators") or {}).get("quote") or [{}])[0]
    try:
        import zoneinfo
        tz = zoneinfo.ZoneInfo("Asia/Hong_Kong")
    except Exception:  # noqa: BLE001
        tz = _dt.timezone.utc
    out = []
    for k, t in enumerate(ts):
        o, h, l, c = (_to_float((quote.get("open") or [None] * len(ts))[k]),
                      _to_float((quote.get("high") or [None] * len(ts))[k]),
                      _to_float((quote.get("low") or [None] * len(ts))[k]),
                      _to_float((quote.get("close") or [None] * len(ts))[k]))
        if None in (o, h, l, c) or h < l:
            continue
        tt = _dt.datetime.fromtimestamp(t, _dt.timezone.utc).astimezone(tz)
        out.append({"ts": tt.strftime("%Y-%m-%d %H:%M"), "date": tt.strftime("%Y-%m-%d"),
                    "time": tt.strftime("%H:%M"), "open": o, "high": h, "low": l, "close": c,
                    "volume": _to_float((quote.get("volume") or [None] * len(ts))[k])})
    out.sort(key=lambda x: x["ts"])
    return out


def _yahoo_30m_raw(symbol: str = "^HSI", interval: str = "30m", days: str = "60d") -> list[dict]:
    """舊名保留：Yahoo v8 intraday 直取（委派通用版 `yahoo_kline`）。"""
    return yahoo_kline(symbol, interval, days)


def yf_intraday(symbol: str = "^HSI", interval: str = "30m", days: str = "60d") -> list[dict]:
    """Yahoo 30m 现貨恒指：实測 2026-11-20 得 828 根（60 個交易日）。

    只喺 GitHub Runner（境外）可靠；内地常被限流 → 上层会标 missing 并降级，不用近似值补。
    时间一律转成**港股当地时区（Asia/Hong_Kong）**再落字，避免 UTC/HKT 混用（数据契约要求）。
    """
    import yfinance as yf

    df = yf.Ticker(symbol).history(interval=interval, period=days, auto_adjust=False)
    if df is None or df.empty:
        return []
    try:
        import zoneinfo
        tz = zoneinfo.ZoneInfo("Asia/Hong_Kong")
    except Exception:  # noqa: BLE001
        tz = None
    out = []
    for idx, row in df.iterrows():
        try:
            t = idx.to_pydatetime()
        except Exception:  # noqa: BLE001
            continue
        if tz is not None:
            t = (t.astimezone(tz) if t.tzinfo else tz.localize(t))
        o, h, l, c = (_to_float(row.get("Open")), _to_float(row.get("High")),
                      _to_float(row.get("Low")), _to_float(row.get("Close")))
        if None in (o, h, l, c) or h < l:
            continue
        out.append({"ts": t.strftime("%Y-%m-%d %H:%M"), "date": t.strftime("%Y-%m-%d"),
                    "time": t.strftime("%H:%M"), "open": o, "high": h, "low": l, "close": c,
                    "volume": _to_float(row.get("Volume"))})
    out.sort(key=lambda x: x["ts"])
    return out


TDX_PERIODS = {  # 本項目名稱 → (通達信 Period, 需要減嘅分鐘數（bar 結束→開始）, 實測深度 2026-11-20)
    "1m": ("MIN_1", 1, "700 根 ≈ 2–3 個交易日"),
    "5m": ("MIN_5", 5, "700 根 ≈ 11 個交易日"),
    "15m": ("MIN_15", 15, "700 根 ≈ 1.5 個月"),
    "30m": ("MIN_30", 30, "700 根 ≈ 64 個交易日"),
    "60m": ("MIN_60", 60, "700 根 ≈ 5.5 個月"),
    "daily": ("DAILY", 0, "700 根 ≈ 2.8 年（2024-01 → 今）"),
    "weekly": ("WEEKLY", 0, "700 根 ≈ 13 年（2013 → 今）"),
    "monthly": ("MONTHLY", 0, "443 根 = 恒指全歷史（1989/1990 → 今）"),
}


def tdx_hsi_kline(period: str = "30m", count: int = 700) -> list[dict]:
    """可選備源 easy-tdx（通達信 MAC-EX）嘅恒指指數 K 線，市場 = `HK_INDEX`、code = `HSI`。

    ⚠️ 必須用 `HK_INDEX`：`HK_MAIN_BOARD`（2,563 隻主板股票）入面冇指數，code=HSI 會返 0 根
       ——用錯市場會誤判成「呢個源唔支持港股指數」。
    ⚠️ 通達信 intraday 嘅 timestamp 係 **bar 結束時間**（10:00 嗰根＝09:30–10:00），
       Yahoo 係 **開始時間** → 本函數統一減返對應分鐘數（日/周/月唔減）。
    ⚠️ 指數量能：TDX 嘅 `amount` 對恒指係「**百萬港元**」量級（實測 356,666 ≈ 騰訊 3,566.7 億），
       `vol` 口徑亦同騰訊唔同 → 只取 OHLC，量能唔跨源混用。
    ⚠️ 服務器全係中國境內機房 IP（7709/7727）→ GitHub Runner（境外）可能連唔到；
       未裝 easy-tdx 或未連上時返回 []，由調用方降级，唔好拿 approx 值補。
    ⚠️ 單次上限 700 根、無 offset 參數 → 唔可以拼更長歷史（月/周線例外，本身已經好長）。
    """
    try:
        from easy_tdx import ExMarket, MacExClient, Period  # 可選依賴
    except Exception:  # noqa: BLE001
        return []
    spec = TDX_PERIODS.get(str(period).lower())
    if not spec:
        return []
    per_name, shift_min, _depth = spec
    per = getattr(Period, per_name, None)
    if per is None:
        return []
    try:
        with MacExClient.from_best_host() as c:
            df = c.goods_kline(ExMarket.HK_INDEX, "HSI", per, count=min(int(count), 700))
    except Exception:  # noqa: BLE001
        return []
    if df is None or len(df) == 0:
        return []
    return norm_tdx_rows(df.to_dict("records"), shift_min)


def norm_tdx_rows(rows: list[dict], minutes: int = 30) -> list[dict]:
    """通達信 bar（`datetime/open/high/low/close/vol`，時間戳＝**bar 結束時間**）→ 本項目 bar。

    關鍵口徑转换：減返 `minutes` 分鐘變成套內統一嘅「bar 開始時間」（同 Yahoo 一致）。
    呢一步做錯，缺口/前高/前低會全部錯一格，30m 統計會安靜地錯——所以拆出嚟俾測試直接打。
    """
    out: list[dict] = []
    for row in rows or []:
        ts = row.get("datetime") or row.get("ts")
        o, h, l, cl = (_to_float(row.get("open")), _to_float(row.get("high")),
                       _to_float(row.get("low")), _to_float(row.get("close") if row.get("close") is not None
                                                            else row.get("closed")))
        if ts is None or None in (o, h, l, cl) or h < l or min(o, h, l, cl) <= 0:
            continue
        try:
            t = _pd_to_dt(ts) - dt.timedelta(minutes=int(minutes))
        except Exception:  # noqa: BLE001
            continue
        out.append({"ts": t.strftime("%Y-%m-%d %H:%M"), "date": t.strftime("%Y-%m-%d"),
                    "time": t.strftime("%H:%M"), "open": o, "high": h, "low": l, "close": cl,
                    "volume": _to_float(row.get("vol") if row.get("vol") is not None else row.get("volume"))})
    out.sort(key=lambda x: x["ts"])
    return out


def tdx_hsi_30m(count: int = 700, minutes: int = 30) -> list[dict]:
    """舊名保留：30 分鐘恒指（内部委派 `tdx_hsi_kline`）。見該函數嘅口径與深度警告。"""
    key = {1: "1m", 5: "5m", 15: "15m", 30: "30m", 60: "60m"}.get(int(minutes), "30m")
    return tdx_hsi_kline(key, count)


def _pd_to_dt(v):
    """pandas Timestamp / str → naive datetime（TDX 嘅時間戳本来就係境內當地時間）。"""
    if hasattr(v, "to_pydatetime"):
        t = v.to_pydatetime()
    else:
        t = dt.datetime.strptime(str(v)[:16], "%Y-%m-%d %H:%M")
    return t.replace(tzinfo=None)


def _clean_intraday_bars(bars: list[dict], minutes: int) -> list[dict]:
    """多週期層共用清洗：剔空值/高低倒掛、去重、按 ts 升冪，並擋「退化成日線」嘅源。

    判據：intraday bar 嘅 time 唔可以係 00:00（日線口徑）；剔完先再計根數。
    """
    seen: set[str] = set()
    out: list[dict] = []
    for b in bars or []:
        ts, o, h, l, c = b.get("ts"), b.get("open"), b.get("high"), b.get("low"), b.get("close")
        if not ts or None in (o, h, l, c) or (h is not None and l is not None and h < l):
            continue
        if str(b.get("time") or ts[-5:]) == "00:00":
            continue  # 日線退化 → 唔好混入 intraday 序列
        if ts in seen:
            continue
        seen.add(ts)
        out.append(b)
    out.sort(key=lambda x: x["ts"])
    return out


def _collect_hsi_intraday(minutes: int, days: str, last_trade_date: Optional[str]) -> dict:
    """現貨恒指 intraday K 線（通用：30m / 5m 同一條四路備源链）。

    順序：yfinance → Yahoo v8 直取 → 騰訊 mkline → easy-tdx。每路都記 provenance（source 欄）；
    失敗路記到 detail（邊個源、點解失敗 / 只返幾多根），全敗時 note 列出試過嘅源。
    返回 dict 鍵名固定：status / source / interval_min / bars / first / last / n_bars /
    n_sessions / tz / note（失敗時另有 reason / detail）。
    """
    if not config.USE_YF:
        return {"status": "missing", "note": "USE_YF=0（本机/内网调试）→ intraday 層本期停用", "bars": []}
    interval = f"{minutes}m"
    tried, notes = [], []
    bars: list[dict] = []
    src = ""
    for tag, fn in (("yahoo yfinance", lambda: yf_intraday("^HSI", interval, days)),
                    ("yahoo v8 直取", lambda: yahoo_kline("^HSI", interval, days)),
                    ("tencent mkline", lambda: tencent_mkline("hkHSI", minutes)),
                    ("easy-tdx HK_INDEX(可選)", lambda: tdx_hsi_kline(interval))):
        tried.append(tag)
        try:
            got = _clean_intraday_bars(fn() or [], minutes)
        except Exception as e:  # noqa: BLE001
            got = []
            notes.append(f"{tag}: {type(e).__name__}: {str(e)[:70]}")
        if len(got) >= 30:
            bars, src = got, tag
            break
        notes.append(f"{tag}: 只返 {len(got)} 根")
        time.sleep(4)
    if not bars:
        return {"status": "missing", "reason": f"no_{minutes}m_data",
                "note": (f"{minutes}m 序列四條路都取不到（Yahoo 被限流 / 腾讯分钟线域名失败 / "
                         "easy-tdx 未裝或連唔到）→ 本期降級；试过的源：" + "；".join(tried)),
                "detail": notes, "bars": []}
    first, last = bars[0]["date"], bars[-1]["date"]
    if last_trade_date:
        kept = [b for b in bars if b["date"] <= last_trade_date]
        if len(kept) >= 30:
            bars = kept
    sessions = sorted({b["date"] for b in bars})
    return {"status": "ok", "source": src, "interval_min": minutes, "bars": bars,
            "first": bars[0]["date"], "last": bars[-1]["date"], "n_bars": len(bars),
            "n_sessions": len(sessions),
            "tz": "Asia/Hong_Kong（港股当地时区）",
            "note": (f"{len(bars)} 根 {minutes} 分鐘 bar，覆蓋 {len(sessions)} 個交易日"
                     f"（{first} → {last}）；現貨指數口徑，無夜盤、12:00–13:00 午休有跳空"
                     + ("；降级记录：" + "；".join(notes) if notes else ""))}


def collect_hsi_30m(days: str = "60d", minutes: int = 30, last_trade_date: Optional[str] = None) -> dict:
    """模块 10 多週期层的 30m 序列（四路備源：yfinance → Yahoo v8 直取 → 腾讯 mkline → easy-tdx）。

    Yahoo 对 intraday 有速率限制（本机实测：同一 IP 连续请求会 429/403），所以四条路各试一次，
    中间退避 4s；全部失败就 status=missing 让上层降级（不用近似值补，见数据契约）。

    ⚠️ 口径：这是**现货指数**的 30m，恒指**没有夜盘**，所以「跨日跳空」发生在 09:30 开市那一根；
        日内还有一次 12:00→13:00 的午休跳空。恒指期货 30m 无免费源（实测 HSI=F/MHI=F 全空），
        因此缺口与前高前低一律用现货口径，不与夜期混算。
    """
    return _collect_hsi_intraday(int(minutes), days, last_trade_date)


def collect_hsi_5m(days: str = "60d", minutes: int = 5, last_trade_date: Optional[str] = None) -> dict:
    """現貨恒指 5 分鐘序列（v4.3）：四路備源同 `collect_hsi_30m`（yfinance → Yahoo v8 → 腾讯 mkline → easy-tdx）。

    返回 dict 鍵名與 `collect_hsi_30m()` 完全一致（status / source / interval_min / bars /
    first / last / n_bars / n_sessions / tz / note；失敗時另有 reason / detail），
    令 main.py 可以直接 `data["hsi_5m"] = collect_hsi_5m(...)`。

    ⚠️ Yahoo 5m 深度硬限制：Yahoo 只俾到大約 60 個交易日嘅 5 分鐘資料
       （8 小時 × 60 日 ≈ 每交易日 78 根，09:30–16:00 扣午休）。實際根數/日數以返回嘅
       n_bars / n_sessions 為準，任何輸出欄位唔准寫死「60 日样本」。
    ⚠️ easy-tdx 5m 深度更淺：單次上限 700 根 ≈ 11 個交易日（見 TDX_PERIODS 實測備註）。
    ⚠️ 時間戳口徑：全部源統一用 **bar 開始時間**（HKT）。通達信俾嘅係 bar **結束**時間，
       `tdx_hsi_kline` 已經減 5 分鐘對齊（同佢為 30m 做嘅一樣）。
    ⚠️ 現貨指數口徑：無夜盤、12:00–13:00 午休有跳空；跨日跳空發生喺 09:30 開市嗰一根。
    """
    return _collect_hsi_intraday(int(minutes), days, last_trade_date)


def tencent_mkline(symbol: str = "hkHSI", minutes: int = 30, count: int = 480) -> list[dict]:
    """腾讯分钟线备份源（本机实测 web3.ifzq 域名解析失败；境外 runner 上可能可用，故只当备份）。"""
    url = (f"https://web.ifzq.gtimg.cn/appstock/app/kline/mkline?param={symbol},"
           f"m{minutes},,{count}")
    r = requests.get(url, headers=UA, timeout=20)
    j = r.json()
    node = (j.get("data") or {}).get(symbol) or {}
    rows = node.get(f"m{minutes}") or []
    out = []
    for row in rows:
        if len(row) < 5:
            continue
        ts = str(row[0])
        d, t = ts[:8], ts[8:12]
        if not (len(d) == 8 and len(t) == 4):
            continue
        o, c, h, l = (_to_float(row[1]), _to_float(row[2]), _to_float(row[3]), _to_float(row[4]))
        if None in (o, c, h, l):
            continue
        ds = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
        out.append({"ts": f"{ds} {t[:2]}:{t[2:4]}", "date": ds, "time": f"{t[:2]}:{t[2:4]}",
                    "open": o, "high": h, "low": l, "close": c, "volume": _to_float(row[5]) if len(row) > 5 else None})
    out.sort(key=lambda x: x["ts"])
    return out


# --------------------------------------------------------------------------
# 牛熊證檔位街貨的歷史快照（v4.2：輔助層要有历史才讲得出胜率）
# --------------------------------------------------------------------------
def collect_cbbc_bands_history(dates: list[str]) -> dict:
    """按 sdate 回看恒生 cbbcBandChart，取最近 N 個交易日的重貨帶/攻擊目標原料。

    實測（2026-11-20）：`sdate=2026-11-18` 会返回以 11-18 为最新一期的六日窗口 → 可以逐日回看。
    成本：每天一个 HTTP 请求（默认 20 天）；取回后由上层缓存进 state，以后每天只补新增那一天。
    """
    out: dict[str, Any] = {}
    ok = 0
    fails = 0
    for d in dates:
        # 唔傳 state：回看歷史要**当日真值**，唔准用缓存頂（否则 by_date 会塞满同一份旧数据）。
        # 連隨两次全組源失敗就停手：站點遷移嗰陣（2026-11-30）逐日重试會變成 3 URL × 60 日 = 180 個請求。
        if fails >= 2:
            out[d] = {"as_of": None, "bull": [], "bear": [],
                      "note": "源連續失效，本期唔再重試"}
            continue
        one = collect_cbbc_street(d)
        if one.get("status") == "ok":
            # 只留必要字段，避免 state.json 胀大（每档 100 点的两侧张数 + 占比 + 实际数据日）
            out[d] = {"as_of": one.get("date"),
                      "bull": [[b, v] for b, v in (one.get("bull") or [])][:30],
                      "bear": [[b, v] for b, v in (one.get("bear") or [])][:30]}
            ok += 1
        else:
            fails += 1
            out[d] = {"as_of": None, "bull": [], "bear": [], "note": one.get("note") or "missing"}
    return {"status": "ok" if ok else "missing", "n": ok, "by_date": out,
            "unit": "相對期指張數（恒生官網口徑）",
            "note": f"按 sdate 回看 {len(dates)} 天，成功 {ok} 天"}


# --------------------------------------------------------------------------
# 汇总
# --------------------------------------------------------------------------
def _validate_data(data: dict) -> list[str]:
    """輕量數據質量校驗：明显越界值打 suspect 標記，供 LLM 謹慎引用。

    注意：各源失败时对应字段可能是 None（不是缺键），所以这里一律用 `or {}` / `or []` 兜底，
    否则一个 None 会把整次运行带崩（实测 10-30 本地断网时就崩在 .get("spx", {})）。
    """
    notes = []
    for row in (data.get("adr") or {}).get("rows") or []:
        for key, label in (("discount_pct", "正式盤"), ("discount_pct_ah", "盤後")):
            d = row.get(key)
            if d is not None and abs(d) > 15:
                row["suspect"] = True
                notes.append(f"ADR {label}折溢價異常（{row.get('name')} {d:+.1f}%）→ 疑折算比/拆股錯配")
    f4 = data.get("futures") or {}
    cash = f4.get("hsi_cash") or {}
    last = cash.get("last")
    if last is not None and not (10000 <= last <= 40000):
        cash["suspect"] = True
        notes.append(f"恒指現貨異常（{last:,.0f}）")
    if cash.get("suspect"):
        f4["basis_suspect"] = True
    # v2：ADR 所属美股交易日应与本期基准日一致（不一致通常是美股休市/接口陈旧，需要人工核对口径）
    ltd = data.get("last_trade_date")
    adr_sess = {(r.get("adr") or {}).get("as_of_et_date")
                for r in (data.get("adr") or {}).get("rows") or []
                if (r.get("adr") or {}).get("as_of_et_date")}
    if adr_sess and ltd and ltd not in adr_sess:
        notes.append(f"ADR 所屬美股交易日 {sorted(adr_sess)} 與本期基準日 {ltd} 不一致"
                     "（可能美股休市或行情陈旧，請複核隔夜口徑）")
    # v2：美股收盘日与港股基准日相差过大 → 行情陈旧/日历错位
    us_d = (((data.get("us_market") or {}).get("indices") or {}).get("spx") or {}).get("as_of_et_date")
    if us_d and ltd:
        try:
            gap = (dt.date.fromisoformat(ltd) - dt.date.fromisoformat(us_d)).days
            if gap > 4 or gap < -2:
                notes.append(f"美股收盤日 {us_d} 與港股基準日 {ltd} 相差 {gap} 天，隔夜口徑可疑")
        except ValueError:
            pass
    # v2：盘后数据应来自「同一次」美股交易日；只在其**早于**收盘日时才判为陈旧
    # （v3：实测新浪会把 AH 时间戳标成下一个交易日，晚于收盘日不算异常，别误报）
    for r in (data.get("us_afterhours") or {}).get("rows") or []:
        ah = r.get("after_hours") or {}
        if ah.get("as_of_et_date") and us_d and str(ah["as_of_et_date"])[:10] < str(us_d)[:10]:
            r["stale_ah"] = True
            notes.append(f"{r.get('ticker')} 盤後時點 {ah['as_of_et_date']} 早於美股收盤日 {us_d}，屬陳舊值")
            break
    # v2：南向合计与两通道合计不自洽
    sb = data.get("southbound", {}).get("latest") or {}
    if sb.get("total") is not None and sb.get("sh2hk") is not None and sb.get("sz2hk") is not None:
        if abs(sb["total"] - (sb["sh2hk"] + sb["sz2hk"])) > 0.6:
            notes.append(f"南向合計 {sb['total']} ≠ 滬({sb['sh2hk']})+深({sb['sz2hk']})，口徑需複核")
    return notes


# 一次性拉全的 yfinance 标的（合并 download，省固定开销）。
_YF_ALL_TICKERS = ["^VIX", "DX-Y.NYB", "^N225", "^KS11", "^TWII",
                   "^TNX", "^FVX", "^IRX"]
_YF_ALL_MAX_PCTS = {"^VIX": 12.0, "DX-Y.NYB": 3.0,
                    "^N225": 8.0, "^KS11": 8.0, "^TWII": 8.0,
                    "^TNX": 6.0, "^FVX": 6.0, "^IRX": 6.0}


def core_data_ok(data: dict) -> tuple[bool, str]:
    """核心数据是否够用：五组关键数据至少两组非空。

    本地/线上都可能整体断网（实测 10-30 18:22 连 sina 都 DNS 失败），
    这时不应该发一份「全暫缺」的简报占位，而应明确失败并告警。
    """
    got = []
    if ((data.get("us_market") or {}).get("indices") or {}).get("spx"):
        got.append("us")
    if (data.get("hk_stocks") or {}).get("stocks"):
        got.append("hk")
    if (data.get("futures") or {}).get("futures"):
        got.append("futures")
    if (data.get("adr") or {}).get("rows"):
        got.append("adr")
    if (data.get("hsi_history") or {}).get("HSI"):
        got.append("hsi_hist")
    return (len(got) >= 2), ",".join(got) or "none"


def collect_all(briefing_date: dt.date, last_trade_date: str, state: dict) -> dict:
    """采集全部模块数据，返回结构化 dict（供 LLM prompt 使用）。

    并行策略：CCASS 是最慢的一步（8 只 × GET+POST，deadline 120s）且不依赖其他模块
    → 单独线程后台跑；美股盘后的 stockanalysis/yfinance 两层也不依赖新浪 → 同样后台线程，
    与主流程重叠，主流程结束后合并。其余新浪同源调用保持串行，规避限流。
    """
    t0 = time.perf_counter()
    yf_cache = yf_batch_last(_YF_ALL_TICKERS, max_pcts=_YF_ALL_MAX_PCTS)
    em_cache = em_index_snapshot(list(config.EM_INDEX_SECID.items())) if config.USE_EM_INDEX else {}
    # CCASS 最慢（8 只 × GET+POST，deadline 120s）且不依赖其他模块 → 后台跑。
    # v2：改用 daemon 线程。原 ThreadPoolExecutor 是非 daemon 线程，主流程异常时
    #     解释器退出仍会 join 它（README 声称的「立即返回」在 Python 里不成立）。
    box: dict[str, Any] = {}

    def _ccass_bg() -> None:
        try:
            box["ccass"] = collect_ccass(last_trade_date) if getattr(config, "CCASS_ON", False) \
                else {"status": "off", "note": "CCASS_ON=0 → 本模組已關閉（v4.8.1 起預設開）"}
        except Exception as e:  # noqa: BLE001
            box["ccass"] = {"status": "missing", "note": f"{type(e).__name__}: {e}"}

    th = threading.Thread(target=_ccass_bg, daemon=True)
    th.start()
    ah = collect_us_afterhours()               # 新浪（主）+ stockanalysis（互证）+ yfinance（兜底）
    try:
        # v4.2：30m 层先取，交易日历直接从 30m 的 session 推出来（不额外请求）；
        # 牛熊檔位街貨按日缓存到 state["cbbc_bands"]，每天只补没缓存过的那几天。
        h30 = (collect_hsi_30m(getattr(config, "HSI30_RANGE", "60d"),
                               int(getattr(config, "HSI30_MINUTES", 30)), last_trade_date)
               if getattr(config, "HSI30_ON", True)
               else {"status": "missing", "note": "HSI30_ON=0 → 30m 層已關閉", "bars": []})
        # v4.7：日內執行層用 5m 搵切入（用戶：5m 搵切入、30m 定止損與盈虧比）。
        # 5m 攞唔到 → intraday.analyze 會降級用 30m 做切入層並喺 10D 公開標明，唔准靜默冒充。
        # v4.8.4：日內層預設退出（INTRA_ON=0）→ 5m 唔再採集（得日內層用）。
        #         ⚠️ 30m **照舊採集**：牛熊檔位快照嘅交易日历（band_days）係由 30m session 推出，
        #         關咗 30m 會連帶 stop 掉 cbbc_bands_hist 累積與疊加圖檔位線。
        h5 = (collect_hsi_5m(getattr(config, "HSI5_RANGE", "60d"),
                             int(getattr(config, "HSI5_MINUTES", 5)), last_trade_date)
              if getattr(config, "HSI5_ON", True) and getattr(config, "INTRA_ON", True)
              else {"status": "missing", "note": "INTRA_ON=0 → 日內層已退出簡報，5m 層唔再採集", "bars": []})
        band_days = sorted({b["date"] for b in (h30.get("bars") or []) if b["date"] <= last_trade_date})
        band_days = band_days[-int(getattr(config, "CBBC_BAND_DAYS", 20)):]
        prev_bands = ((state or {}).get("cbbc_bands") or {})
        need = [d for d in band_days if d not in prev_bands]
        fresh = collect_cbbc_bands_history(need) if need else {"by_date": {}, "n": 0, "status": "cached"}
        merged: dict[str, Any] = {d: prev_bands[d] for d in band_days if d in prev_bands}
        merged.update(fresh.get("by_date") or {})
        bands_hist = {"status": ("ok" if merged else fresh.get("status", "missing")),
                      "by_date": merged, "n": len(merged), "fetched_now": fresh.get("n", 0),
                      "cached_from_state": len(band_days) - len(need),
                      "dates": band_days,
                      "unit": fresh.get("unit") or "相對期指張數（恒生官網口徑）",
                      "note": (f"輔助層要回溯嘅交易日 {len(band_days)} 天：本次新抓 {fresh.get('n', 0)} 天、"
                               f"用 state 缓存 {len(band_days) - len(need)} 天")}
        data = {
            "briefing_date": briefing_date.isoformat(),
            "last_trade_date": last_trade_date,
            "collected_at_utc": dt.datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
            "us_market": collect_us_market(),
            "us_futures": collect_us_futures(),
            "us_afterhours": ah,
            "rates_assets": collect_rates_and_assets(yf_cache, em_cache),
            "adr": collect_adr_premarket(last_trade_date, afterhours=ah),
            "futures": collect_futures_and_basis(last_trade_date),
            "southbound": collect_southbound(state),
            "global": collect_global_indices(yf_cache, em_cache),
            "hk_stocks": collect_hk_stocks(),
            # v3.9.2：30 → 一年（260 根，实测腾讯 fqkline 可得）。用户要求叠加图能看到整条
            # 恒指走势 + 阴阳烛；近5日/近6日类计算各自按窗口取数，加长不影响这些计算。
            # v4.8.6：`HSI_LONG/HSTECH_LONG`（各 900 根 ≈ 230 KB／日）**只喺有人用先取**——
            #   systems.py（SYSTEMS_ON）同 intraday 日線層（INTRA_ON）先食長序列；兩個開關都關咗
            #   就傳 0，data.json 每日細返 230 KB，都慳一次腾讯 fqkline 請求。
            "hsi_history": collect_hsi_history(
                int(getattr(config, "HSI_HIST_BARS", 260)), last_trade_date,
                int(getattr(config, "SYSTEMS_HIST_BARS", 0))
                if (getattr(config, "SYSTEMS_ON", False) or getattr(config, "INTRA_ON", False)) else 0),
            # v4.2：30 分鐘現貨恒指（多週期層）+ 牛熊檔位街貨的歷史快照（輔助層要有历史才講得出胜率）
            "hsi_30m": h30,
            "hsi_5m": h5,
        # v4.8：HKEX 期權檔＋參與者持倉并入每日採集（用戶要求唔另設排程）
        "hkex_options": (collect_hkex_options(int(getattr(config, "HKEX_OPT_DAYS", 3)),
                                             getattr(config, "HKEX_OPT_UNDERLYINGS",
                                                     "HSI,PHS,MHI,TCH,ALB"))
                           if getattr(config, "HKEX_OPT_ON", True) else {"status": "off"}),
            "cbbc_bands_hist": bands_hist,
            "cbbc_street": _cbbc_with_state_cache(state, last_trade_date),
        }
        th.join(timeout=140)   # 正常路径等 CCASS；超时则按暂缺处理，不阻断简报
        data["ccass"] = box.get("ccass") or {"status": "missing",
                                             "note": "CCASS 背景執行未在原期限內完成，本期暫缺"}
    finally:
        if th.is_alive():
            log.warning("CCASS 仍在執行，以 daemon 線程帶離（不阻塞進程退出）")
    # v2：CCASS 逐日差分（信号来源）
    data["ccass_diff"] = (ccass_diff(data.get("ccass") or {}, state.get("ccass_prev"))
                          if getattr(config, "CCASS_ON", False) else {"status": "off"})
    # v3.6：杠反 ETF 散户代理（份额差分依赖上一次快照）
    data["li_etf"] = collect_li_etfs(state.get("li_etf_prev"))
    if (data["li_etf"] or {}).get("snapshot", {}).get("units"):
        data["save_li_etf_snapshot"] = data["li_etf"]["snapshot"]
    # v3：时窗判定 + 派生信号（模块 11 的四条路径要靠这些「程序算好的证据」，不能让模型自己心算）
    now_utc = dt.datetime.now(UTC)
    data["timing"] = timing.describe(
        now_utc,
        (data.get("futures") or {}).get("hsi_cash") or {},
        (data.get("us_market") or {}).get("indices") or {},
        (data.get("us_afterhours") or {}).get("rows") or [])
    data["collected_at_utc"] = data["timing"]["collected_utc"]
    # v3.2.2：美股层自身也标一个 session_state（新浪 gb_ 不带这个字段）。实测 22:42 触发时
    # 头部写「美股收市 10:42AM EDT」而美股其实正在盘中——按 us_phase 回填，渲染层据此选词。
    _ph2lbl = {"us_regular": "盘中", "us_pre": "盘前", "us_afterhours": "盘后", "us_closed": "已收盘"}
    _lbl = _ph2lbl.get(data["timing"].get("us_phase"))
    if _lbl and isinstance(data.get("us_market"), dict):
        data["us_market"]["session_state"] = _lbl
    # v3.2：派生层连续两次线上崩溃（_validate_data 一次、derived 的 after_hours=None 一次）。
    # 它不该有能力杀掉整次运行：崩了就记 note、照常出稿（缺的是骨架表，不是简报本身）。
    try:
        data["derived"] = derived.compute(data)
    except Exception as e:  # noqa: BLE001
        log.exception("derived.compute 失敗（不阻斷發稿，但派生表與五條路徑骨架會缺）")
        data["derived"] = {"error": f"derived.compute 失敗：{type(e).__name__}: {e}",
                           "path_grid": f"> ⚠️ 派生指標計算失敗（{type(e).__name__}: {e}），本節無程序側證據骨架。"}
    try:
        notes = _validate_data(data)
    except Exception as e:  # noqa: BLE001
        log.exception("_validate_data 異常（不阻斷發稿）")
        notes = [f"數據校驗模組異常：{type(e).__name__}: {e}"]
    if not data["timing"]["is_pre_open"]:        notes.append("採集時刻不在盤前窗（" + data["timing"]["note"] + "）")
    if data["timing"]["ah_status"] == "live" and now_utc.astimezone(dt.timezone(dt.timedelta(hours=8))).time() < dt.time(16, 10):
        notes.append("美股盤后可能仍在進行：本輪 AH 數值為進行中快照")
    elif data["timing"]["ah_status"] == "stale":
        notes.append("美股盤后數據疑似陳舊值")
    # v3.2：21:54（=ET 13:54）触发那次，美股正在盘中——模块 1 的「收盘」口径必须改写，否则会误导
    if data["timing"].get("us_phase") in ("us_regular", "us_pre", "us_afterhours"):
        notes.append("美股時窗：" + data["timing"]["us_phase_note"])
    data["validation"] = {"notes": notes}
    log.info("[collect] total %.1fs", time.perf_counter() - t0)
    return data
