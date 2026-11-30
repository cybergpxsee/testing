# -*- coding: utf-8 -*-
"""时窗判定：这次采集到底发生在「盘前 / 盘中 / 盘后 / 非交易日」，以及预测应指向哪一天。

为什么需要（实测触发）：2026-10-30 那次是通过外部定时器（cron-job.org）调 GitHub
workflow_dispatch 触发的，实际时刻是 15:36 北京 = 15:36 香港，**港股正在盘中**，
而程序所有措辞都是「盘前」。结果是恒指当天 +1.54% 被当成「上一交易日」口径、
预测被存成「对 10-30 开盘的预测」，次日回填会拿已经发生过的开盘去「验证」，统计失真。

这里只判定事实（不预测价格）：
- hk_phase：pre_open / intraday / post_close / non_session
- target_date：本期的开盘预测与回填所对应的交易日（盘前=今天，盘中/盘后=下一交易日）
- ah_status：美股盘后数据是「已收市最终值 / 盘后仍在进行 / 隔日陈旧」
- 交易日历只处理周末；港股/美股节假日通过「行情源的实际数据日期」间接识别，不硬编码假期表。
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from . import config

HK_TZ = dt.timezone(dt.timedelta(hours=8))   # 港股与北京同为 UTC+8，无需外部 tzdata
AH_OPEN_ET = dt.time(16, 0)
AH_CLOSE_ET = dt.time(20, 0)
AUCTION_END = dt.time(9, 25)     # 港股输入时段结束（09:00-09:30，09:25 后取消竞价，开盘价基本定型）
CLOSE_END = dt.time(16, 10)      # 收市竞价结束
OPEN_T = dt.time(9, 30)


def next_weekday(d: dt.date, n: int = 1) -> dt.date:
    cur = d
    while n:
        cur += dt.timedelta(days=1)
        if cur.weekday() < 5:
            n -= 1
    return cur


def _d(s: Optional[str]) -> Optional[dt.date]:
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def hk_phase(now_local: dt.datetime, today: dt.date, cash_as_of: Optional[str]) -> str:
    """恒指所处阶段；当日休市用「行情源数据日不是今天」间接识别。"""
    if today.weekday() >= 5:
        return "non_session"
    if cash_as_of and _d(cash_as_of) == today:
        t = now_local.time()
        if t < AUCTION_END:
            return "pre_open"
        if t <= CLOSE_END:
            return "intraday"
        return "post_close"
    # 当天没有当日数据：要么是盘前（数据日=上一交易日），要么是当日休市
    if now_local.time() < OPEN_T:
        return "pre_open"
    if _d(cash_as_of) and _d(cash_as_of) < today and now_local.time() <= CLOSE_END:
        return "non_session"     # 交易日但无当日行情 → 假期休市
    return "post_close"


def parse_collected(s: Optional[str]) -> Optional[dt.datetime]:
    """解析 data.json 里的 collected_at_utc（如 '2026-10-30 07:38 UTC'）。

    --from-data 复跑旧快照时必须用快照自己的采集时刻判定时窗，
    否则会把「当时的盘前简报」按「现在的时间」重新判定，口径全错。
    """
    if not s:
        return None
    txt = str(s).replace("UTC", "").replace("Z", "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(txt, fmt).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
    return None


def describe(now_utc: dt.datetime, cash: dict, us_indices: dict, ah_rows: list[dict]) -> dict:
    """产出 timing 字典，供 render/prompt/predict 使用。"""
    now_local = now_utc.astimezone(HK_TZ)
    today = now_local.date()
    cash_as_of = cash.get("as_of_date")
    phase = hk_phase(now_local, today, cash_as_of)
    ref = _d(cash_as_of) or today
    if phase == "pre_open":
        target = today
    else:
        target = next_weekday(ref)

    # 美股盘后状态：取「所有时间戳里最常见的那一天」作为参考日
    # （只用 max 会被某个源的单日错标带偏：实测 18:28 本地采集时，个股 AH 标 10-30、
    #  指数标 10-29，max 会误判成 10-30 → 于是把上一轮的 AH 说成陈旧值）
    from collections import Counter
    dates: list[str] = []
    for r in ah_rows:
        d = ((r.get("after_hours") or {}).get("as_of_et_date"))
        if d:
            dates.append(str(d)[:10])
    for k in ("spx", "dji", "ixic"):
        d = (us_indices.get(k) or {}).get("as_of_et_date")
        if d:
            dates.append(str(d)[:10])
    us_date = _d(Counter(dates).most_common(1)[0][0]) if dates else _d(
        (us_indices.get("spx") or {}).get("as_of_et_date"))
    ah_status, ah_note = "unknown", "無盤後時間戳，無法判斷口徑"
    et_now = None          # v3.2：us_phase 段要在 us_date 缺失时也能算，故先初始化
    if us_date:
        et_now, close_dt = None, None
        try:  # 优先用真正的America/New_York（自动处理夏/冬令时）
            from zoneinfo import ZoneInfo
            ny = ZoneInfo("America/New_York")
            et_now = now_utc.astimezone(ny)
            close_dt = dt.datetime.combine(us_date, AH_CLOSE_ET, tzinfo=ny)
        except Exception:  # noqa: BLE001  没有 tzdata 时退回 ±1 小时的保守判定
            close_dt = dt.datetime.combine(us_date, AH_CLOSE_ET,
                                           tzinfo=dt.timezone(dt.timedelta(hours=-4)))
        if et_now is None:   # 回退口径：按 UTC 4~5 小时窗口保守判断
            earliest = close_dt.astimezone(dt.timezone.utc)
            latest = earliest + dt.timedelta(hours=1)
            if now_utc >= latest:
                et_now = now_utc - dt.timedelta(hours=5)
                close_dt = latest
            else:
                ah_status = "live"
                ah_note = ("注意：美股盤後時段可能仍在進行（ET 16:00–20:00），"
                           "數值為進行中快照，非最終收市價（本机无 tzdata，按保守口径判定）")
                et_now = None
        if et_now is not None:
            # 「陈旧」的正确口径：不是距盘后收市多久，而是**更新的一场美股正式盘已经开始**。
            # 例：03:38 ET 采集，上一日 16:00–20:00 的盘后仍是最新一层数据 → settled；
            # 而 11:00 ET 采集（当日正式盘已开）→ 上一日盘后属陈旧背景。
            nxt = us_date + dt.timedelta(days=1)
            while nxt.weekday() >= 5:
                nxt += dt.timedelta(days=1)
            tz = close_dt.tzinfo
            next_open = dt.datetime.combine(nxt, dt.time(9, 30), tzinfo=tz) if tz else None
            if next_open is not None and et_now >= next_open:
                ah_status = "stale"
                h = (et_now - close_dt).total_seconds() / 3600.0
                ah_note = (f"盤後數據是 {us_date.isoformat()} 的（距其盤後收市已 {h:.0f} 小時），"
                           "且更新一盤美股已開市 → 請當作隔夜背景，不要當本輪隔夜")
            elif et_now >= close_dt:
                ah_status = "settled"
                ah_note = f"美股盤後已收市（{us_date.isoformat()} 16:00–20:00 ET），本表為該交易日盤後最終值"
            elif et_now >= dt.datetime.combine(us_date, AH_OPEN_ET, tzinfo=tz):
                ah_status = "live"
                ah_note = (f"注意：{us_date.isoformat()} 的盤後時段仍在進行（ET 16:00–20:00），"
                           "數值為進行中快照，非最終收市價")
            else:
                ah_status = "pre_session"
                ah_note = f"尚未進入 {us_date.isoformat()} 的盤後時段（所見為正式盤收盤值）"
    # v3.2：美股自身的时段状态。实测 21:54（=ET 13:54）触发时美股正在盘中，
    # 此时 gb_ 的「常规盘」是盘中最新价、ADR 也是盘中价，模块 1 的「隔夜美股收盘」口径必须改写。
    _et = et_now if et_now is not None else (now_utc - dt.timedelta(hours=5))
    _t = _et.time()
    if dt.time(4, 0) <= _t < dt.time(9, 30):
        us_phase, us_phase_note = "us_pre", f"美股盤前時段進行中（{_et:%H:%M} ET）：gb_ 的 f[21..24] 是盤前價"
    elif dt.time(9, 30) <= _t < dt.time(16, 0):
        us_phase, us_phase_note = "us_regular", (
            f"美股**正在盤中**（{_et:%H:%M} ET）：本表「常規盤收盤」實為盤中最新價，"
            "ADR/七巨頭 likewise 為盤中口徑；模組 1 標題與解讀請按「隔夜收盤＋今日盤中進行」寫，勿稱作已收市")
    elif dt.time(16, 0) <= _t < dt.time(20, 0):
        us_phase, us_phase_note = "us_afterhours", f"美股盤後時段進行中（{_et:%H:%M} ET）：盤後數值為進行中快照"
    else:
        us_phase, us_phase_note = "us_closed", "美股休市（非交易時段）：所見為最近一交易日的收盤/盤後最終值"
    return {
        "collected_utc": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
        "collected_local": now_local.strftime("%Y-%m-%d %H:%M") + "（北京/港時間）",
        "hk_phase": phase,
        "us_et_now": _et.strftime("%Y-%m-%d %H:%M ET"),
        "us_phase": us_phase,
        "us_phase_note": us_phase_note,
        "cash_as_of": cash_as_of,
        "reference_date": ref.isoformat(),
        "target_date": target.isoformat(),
        "is_pre_open": phase == "pre_open",
        "us_ah_date": us_date.isoformat() if us_date else None,
        "ah_status": ah_status,
        "ah_note": ah_note,
        "note": {
            "pre_open": "標準盤前窗：預測對應今日開盤",
            "intraday": "採集時恒指在盤中：今日漲跌幅為「進行中」口徑，預測與回填對應下一交易日開盤",
            "post_close": "採集時今日已收市：預測與回填對應下一交易日開盤",
            "non_session": "採集日非交易日或當日休市：預測對應下一交易日開盤",
        }[phase],
    }
