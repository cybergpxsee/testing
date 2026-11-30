# -*- coding: utf-8 -*-
"""入口 v2：采集 → 生成 → 校验 → 渲染 → 落库（快照/预测/健康度）。

用法：
    python main.py                                  # 当天（Asia/Shanghai）
    BRIEFING_DATE=2026-10-20 python main.py         # 指定日期（注意：实时源拿不到历史行情）
    python main.py --collect-only                   # 只采集 + 落 data.json（不跑 LLM，本地调试/内地网络友好）
    python main.py --from-data output/2026-10-30/data.json   # 用已落盘快照重跑渲染/校验（真正的回测与 fixture）

环境变量：NVIDIA_API_KEY（必填，GitHub Secrets 或 .env）；数据源开关见 briefing/config.py。
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import logging
import os
import sys
import warnings
import zoneinfo
from pathlib import Path

# yfinance/pandas 的内部 deprecation 噪声（实测 Runner 日志里 Pandas4Warning 刷了 17 遍，
# 把真正的 WARNING 淹没）。我们不改第三方代码，只压掉这一类。
# 放在 briefing 导入之前：briefing.sources 会 import yfinance，早设过滤器更稳。
# filterwarnings 的 message 是从头匹配的，所以前面加 .* 兜住任何前缀。
warnings.filterwarnings("ignore", message=r".*inplace keyword.*")
warnings.filterwarnings("ignore", message=r".*PDEP-8.*")
warnings.filterwarnings("ignore", category=FutureWarning, module=r"yfinance.*")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"yfinance.*")
try:  # pandas 3.x 的 Pandas4Warning 是自定义类目，按类过滤最稳（本地 pandas 2.3 无此类 → 跳过）
    import pandas.errors as _pe
    for _n in [n for n in dir(_pe) if n.startswith("Pandas") and n.endswith("Warning")]:
        warnings.filterwarnings("ignore", category=getattr(_pe, _n))
except Exception:  # noqa: BLE001
    pass

try:
    from dotenv import load_dotenv
except ImportError:  # 未装 python-dotenv 时退化为「只读系统环境变量」，不阻断运行
    load_dotenv = None

from briefing import (config, derived, intraday, llm, optionspos, predict, prompt,
                     render, sources, systems, timing, verify)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")

# Windows 控制台默认 GBK，中文/符号输出会抛 UnicodeEncodeError；GitHub Runner 上无影响
for _s in ("stdout", "stderr"):
    try:
        getattr(sys, _s).reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
# 关键：把 warnings 交给 logging（showwarning 被全局替换成 logger 输出），再把 py.warnings 静音。
# 为什么不用 filterwarnings 就够了？实测 Runner 上 yfinance/pandas 内部自带
# `with warnings.catch_warnings(): simplefilter("always")`（所以同一句 Pandas4Warning 才会刷 17 遍，
# 我们设的 ignore 过滤器被它们局部覆盖）。而 showwarning 是全局的，它们覆盖不掉 → 这条路才真正有效。
logging.captureWarnings(True)
logging.getLogger("py.warnings").setLevel(logging.ERROR)

if load_dotenv:
    load_dotenv(config.BASE_DIR / ".env")

TZ = zoneinfo.ZoneInfo("Asia/Shanghai")


def last_trading_date(d: dt.date, now_local: dt.datetime | None = None) -> dt.date:
    """最近一个「已完成」的港股交易日（ADR 折算基准、跳空基准、历史序列都以此为参考）。

    优先用腾讯恒指日 K 反推（自动覆盖香港公众假期，如佛诞/重阳等非周末休市）；
    K 线拉取失败时退回周末跳过逻辑。

    v3.2 修正（实测 10-30 19:36 收市后触发那次）：日 K 里已经有当日 bar，但旧写法只在
    `ld < d` 时采用 K 线日期，于是回落到 d-1 → 结果
      ① 当日已收市的完整 K 线被 collect_hsi_history 当 partial bar 丢掉（均线/振幅/量能少一天）；
      ② ADR 折算基准与「上一交易日」整体错后一天（阿里用 96.1 而非当日 97.05），
         模型据此写出的跳空与「收在区间下沿」这类线索也跟着错。
    规则：日 K 最大日期 == 今天时，只有本地时间 ≥16:10（收市竞价结束）才算「今天已完成」。
    """
    try:
        k = sources.tencent_kline("hkHSI", days=6)
        if k:
            dates = sorted({dt.date.fromisoformat(x["date"]) for x in k if x.get("date")})
            if dates:
                ld = dates[-1]
                if ld < d:                      # 当天还没有 bar：假期或尚未开盘
                    log.info("last_trading_date via tencent kline: %s", ld)
                    return ld
                now = now_local or dt.datetime.now(TZ)
                if now.time() >= dt.time(16, 10):
                    log.info("last_trading_date = 今日 %s（已收市，当日 K 线纳入历史与基准）", ld)
                    return ld
                if len(dates) >= 2:
                    log.info("last_trading_date = %s（今日 %s 未收市，取上一交易日）", dates[-2], ld)
                    return dates[-2]
    except Exception as e:  # noqa: BLE001
        log.warning("tencent kline fallback unavailable: %s", e)
    if d.weekday() == 0:      # 周一 → 上周五
        return d - dt.timedelta(days=3)
    if d.weekday() == 6:      # 周日 → 上周五
        return d - dt.timedelta(days=2)
    return d - dt.timedelta(days=1)


def load_state() -> dict:
    if config.STATE_FILE.exists():
        try:
            return json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _append_ledger(old: list, rows: dict, day: str) -> list:
    """日內層紙面單台账：每日追加一筆（掛單/持倉/最近成交/角色累計），保留最近 120 日。

    呢個係用戶要求嘅「記錄」：唔係承諾勝率，而係將每天出嘅單同結果留低，
    一段時間後可以同回測對帳，睇見樣本內同樣本外係咪一致。
    """
    if not rows:
        return old[-120:]
    out = [r for r in old if r.get("day") != day]
    out.append({"day": day, **rows})
    return out[-120:]


def _slim_snapshot(data: dict) -> dict:
    """git 入面份 `data.json`：剔走只俾重放／圖表用嘅大陣列。

    線上實測（45757805548）：`data.json` 715.7 KB／日，入面 `hsi_history` 336 KB（其中
    `HSI_LONG`＋`HSTECH_LONG` 各 900 根 ≈ 230 KB）、`hsi_30m` 133 KB（767 根 bars）、
    `cbbc_bands_hist.by_date` 20 KB。成份 output 每日 ≈ 976 KB → 一年 ≈ 350 MB 全部落 git。
    完整版改落 `data_full.json.gz`（artifact 有、git 冇），精簡版先 commit。
    """
    d = dict(data)
    hh = d.get("hsi_history")
    if isinstance(hh, dict):
        d["hsi_history"] = {k: v for k, v in hh.items() if not str(k).endswith("_LONG")}
    for key in ("hsi_30m", "hsi_5m"):
        blk = d.get(key)
        if isinstance(blk, dict) and blk.get("bars"):
            d[key] = {k: v for k, v in blk.items() if k != "bars"}
            d[key]["bars_已剔"] = f"{len(blk['bars'])} 根（只喺 data_full.json.gz）"
    bh = d.get("cbbc_bands_hist")
    if isinstance(bh, dict) and bh.get("by_date"):
        d["cbbc_bands_hist"] = {k: v for k, v in bh.items() if k != "by_date"}
        d["cbbc_bands_hist"]["by_date_已剔"] = f"{len(bh['by_date'])} 日（只喺 data_full.json.gz）"
    d["_snapshot"] = "精簡版；完整版（含 bars／長序列／檔位快照）見 data_full.json.gz"
    return d


def _write_snapshots(out_dir: Path, data: dict) -> None:
    """寫兩份快照：`data.json`（精簡，入 git）＋ `data_full.json.gz`（完整，只入 artifact）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "data.json").write_text(
        json.dumps(_slim_snapshot(data), ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    with gzip.open(out_dir / "data_full.json.gz", "wt", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, default=str)


def _load_snapshot(path: str) -> dict:
    """`--from-data` 讀快照：有完整版（.gz）就用完整版，精簡版會缺 bars／長序列。"""
    p = Path(path)
    if p.suffix == ".gz":
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    full = p.parent / "data_full.json.gz"
    if full.exists():
        log.info("--from-data：改用完整版 %s（精簡版 data.json 冇 bars／長序列）", full.name)
        with gzip.open(full, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(p.read_text(encoding="utf-8"))


def save_state(state: dict, data: dict) -> None:
    """落库：南向（兜底快照）、CCASS 上一期快照（次日差分）、开盘预测（次日回填）。"""
    # 1) 南向：主源已自带逐日历史；这里只再存一份精简快照，供接口挂掉时兜底
    hist = state.setdefault("southbound_history", [])
    latest = (data.get("southbound") or {}).get("latest") or {}
    if latest.get("date") and latest.get("total") is not None:
        if not [h for h in hist if h.get("date") == latest["date"]]:
            hist.append({"date": latest["date"], "total": latest["total"],
                         "sh2hk": latest.get("sh2hk"), "sz2hk": latest.get("sz2hk")})
            hist.sort(key=lambda h: h["date"])
            state["southbound_history"] = hist[-40:]

    # 2) CCASS 快照（v2 新增）：次日 ccass_diff 的对比基期
    #    v3.6：同一數據日的重复快照不再覆盖基期（否则差分永远等不到新数据日）
    cc = data.get("ccass") or {}
    if cc.get("status") in ("ok", "partial") and cc.get("data"):
        prev_cc = state.get("ccass_prev") or {}
        if not prev_cc.get("data") or prev_cc.get("date") != cc.get("date"):
            state["ccass_prev"] = cc

    # 2b) 杠反 ETF 份额快照（v3.6）：下一次的 units_chg_pct 基期
    li = data.get("li_etf") or {}
    snap = (li.get("snapshot") or {})
    if snap.get("units"):
        prev_li = state.get("li_etf_prev") or {}
        if not prev_li.get("units") or prev_li.get("date") != snap.get("date"):
            state["li_etf_prev"] = snap

    # 3) 开盘预测（v2 新增）：由 predict 模块写入 state["predictions"]，这里只裁剪
    state["predictions"] = (state.get("predictions") or [])[-60:]
    # v3.8.2：散户反指记录同样要裁剪（每天约 300B，不设限会一直涨）
    state["retail_signals"] = (state.get("retail_signals") or [])[-400:]
    # v4.3：三系統＋綜合實盤單記錄（每天 4 條，每條 ~350B；舊期可能有 6 條）
    state["sys_signals"] = (state.get("sys_signals") or [])[-400:]
    # v4.2：牛熊證檔位街貨的按日快照缓存（多週期層的輔助層要有历史才講得出胜率）。
    # 只留最近 60 個交易日（30m 本身就只能回溯 60 日，留更多无用），每天約 1.5KB。
    bands = ((data.get("cbbc_bands_hist") or {}).get("by_date") or {})
    if bands:
        merged = {**(state.get("cbbc_bands") or {}), **bands}
        state["cbbc_bands"] = {k: merged[k] for k in sorted(merged)[-60:]}

    # 4) 数据源连续缺失计数（v2 新增）：连续 3 期同源缺失 → 告警
    state["source_streak"] = _streaks(state, data)
    state["last_run"] = data["briefing_date"]
    config.STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# v3：崩在生成之后的阶段时，也要能把已采集的 state/快照落盘（见 __main__ 的异常处理）
_SNAPSHOT: dict = {}

_HEALTH_KEYS = {
    "us": lambda d: (d.get("us_market") or {}).get("status"),
    "us_futures": lambda d: (d.get("us_futures") or {}).get("status"),
    "us_afterhours": lambda d: (d.get("us_afterhours") or {}).get("status"),
    "rates": lambda d: "ok" if (d.get("rates_assets") or {}).get("yields") else "missing",
    "adr": lambda d: (d.get("adr") or {}).get("status"),
    "futures": lambda d: (d.get("futures") or {}).get("status"),
    "southbound": lambda d: (d.get("southbound") or {}).get("status"),
    "global": lambda d: "ok" if ((d.get("global") or {}).get("asia") or (d.get("global") or {}).get("a_share")) else "missing",
    "hsi_history": lambda d: "ok" if (d.get("hsi_history") or {}).get("HSI") else "missing",
    "ccass": lambda d: (d.get("ccass") or {}).get("status"),
    "cbbc": lambda d: (d.get("cbbc_street") or {}).get("status"),
    # v4.3：三系統（ok / degraded / error / missing=開關關掉）
    "systems": lambda d: ((d.get("systems") or {}).get("status")
                          if (d.get("systems") or {}).get("status") in ("ok", "degraded", "error")
                          else ("off" if not (d.get("systems") or {}) else "missing")),
    # v4.2：30m 現貨序列（源被限流會连续 missing → 第 3 期開始告警，用戶要知多週期層仲有冇數據）
    "hsi_30m": lambda d: (d.get("hsi_30m") or {}).get("status") or ("off" if not (d.get("hsi_30m") or {}) else "missing"),
    "hsi_5m": lambda d: ("off" if not getattr(config, "INTRA_ON", True)
                         else ((d.get("hsi_5m") or {}).get("status")
                               or ("off" if not (d.get("hsi_5m") or {}) else "missing"))),
    "cbbc_bands_hist": lambda d: (d.get("cbbc_bands_hist") or {}).get("status") or "off",
    "intraday": lambda d: (d.get("intraday") or {}).get("status") or "off",
    # v4.8.3：期權/大戶持倉模組同期貨主連持倉量要落 health——之前只喺 data.json 睇到，
    # 線上出問題（HKEX 改頁、新浪欄位消失）時 health 睇唔到、streak 告警亦覆蓋唔到。
    "options_pos": lambda d: (d.get("options_pos") or {}).get("status") or "off",
    "futures_oi": lambda d: ((d.get("futures") or {}).get("oi") or {}).get("status") or "missing",
}


def _health(data: dict) -> dict:
    h = {"date": data["briefing_date"]}
    for k, fn in _HEALTH_KEYS.items():
        h[k] = fn(data) or "missing"
    return h


def _streaks(state: dict, data: dict) -> dict:
    # v4.8.6：同一個 briefing_date 重跑唔准把 streak 再 +1（之前手動重跑三次就會報
    # 「已連續 3 期缺數」，其實只係一日）。做法：记住當日開工前嘅基線，重跑用基線重算。
    day = data.get("briefing_date")
    if state.get("streak_date") == day:
        prev = state.get("streak_base") or {}
    else:
        prev = state.get("source_streak") or {}
        state["streak_base"] = prev
        state["streak_date"] = day
    h = _health(data)
    cur = {}
    for k in _HEALTH_KEYS:
        bad = h[k] in ("missing", "partial")
        cur[k] = int(prev.get(k, 0)) + 1 if bad else 0
    return cur


def _streak_alerts(streak: dict) -> list[str]:
    return [f"{k} 已連續 {v} 期缺數/降級" for k, v in streak.items() if v >= 3]


# 简报应覆盖的 11 个模块标题（输出校验用）。
# 用关键词组匹配而非精确字符串：LLM 措辞变体（如「關鍵支撐與阻力位」「支持及阻力位」）
# 只要关键词都在即算命中，避免误报 missing。
MODULE_TITLE_KEYS = [
    ("隔夜美股盤後分析", ["隔夜", "美股"]),
    ("宏觀與資產", ["宏觀"]),
    ("ADR 盤前折價", ["ADR"]),
    ("夜期與期指", ["夜期"]),
    ("南向資金", ["南向"]),
    ("權重板塊速覽", ["權重", "板塊"]),
    ("港股今日焦點", ["焦點"]),
    ("牛熊證街貨分布", ["牛熊"]),
    ("期權與大戶持倉", ["期權", "持倉"]),
    ("開盤預測總結", ["預測總結", "開盤預測"]),
]


def check_output_modules(content: str, data: dict) -> None:
    """轻量输出校验：模型是否生成全部模块；缺的在简报头部提示。"""
    missing = [name for name, keys in MODULE_TITLE_KEYS if not all(k in content for k in keys)]
    if missing:
        data.setdefault("validation", {})["missing_modules"] = missing
        log.warning("输出校验：缺少模块 %s", "、".join(missing))


def read_cli() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="每日港股盘前简报")
    ap.add_argument("--collect-only", action="store_true", help="只采集并写 data.json，不调用 LLM")
    ap.add_argument("--from-data", metavar="PATH", help="用已落盘的 data.json 快照重跑（不重新采集）")
    ap.add_argument("--no-llm", action="store_true",
                    help="不调用模型，只用采集数据渲染程序生成的表格（无 Key / 内地网络 / CI 冒烟用）")
    ap.add_argument("--date", metavar="YYYY-MM-DD", help="简报日期（等同 BRIEFING_DATE）")
    ap.add_argument("--no-discord", action="store_true", help="本次不推送 Discord")
    return ap.parse_args()


def main() -> int:
    args = read_cli()

    # 1. 日期
    env_date = (args.date or os.environ.get("BRIEFING_DATE", "")).strip()
    try:
        today = dt.date.fromisoformat(env_date) if env_date else dt.datetime.now(TZ).date()
    except ValueError:
        log.error("BRIEFING_DATE/--date 格式非法：%r（应为 YYYY-MM-DD）", env_date)
        return 2
    ltd = last_trading_date(today)
    log.info("briefing_date=%s last_trade_date=%s", today, ltd)

    # 2. 采集（或从快照重放）
    state = load_state()
    if args.from_data:
        data = _load_snapshot(args.from_data)
        log.info("replay from snapshot: %s（不重新采集，适合回测/回归）", args.from_data)
    else:
        data = sources.collect_all(today, ltd.isoformat(), state)
    # v3：整体断网/接口全挂时不要发布一份「全暫缺」的简报，直接失败告警
    ok, got = sources.core_data_ok(data)
    if not ok:
        msg = (f"❌ 採集失敗：核心數據不足（可用組：{got}），已中止發佈。"
               f"常見原因：執行環境到新浪/東方財富/騰訊的網絡被切斷（本地調試常見），"
               f"或接口整體風控。date={today.isoformat()}")
        log.error(msg)
        (config.OUTPUT_DIR / today.isoformat()).mkdir(parents=True, exist_ok=True)
        _write_snapshots(config.OUTPUT_DIR / today.isoformat(), data)
        if not args.no_discord:
            try:
                from briefing import notify
                notify.send_alert(os.environ.get("DISCORD_WEBHOOK_URL"), msg)
            except Exception as e:  # noqa: BLE001
                log.warning("告警推送失敗：%s", e)
        save_state(state, data)
        print(msg)
        return 3

    log.info("data collected: us=%s ah=%s fut_idx=%s adr=%s fut=%s south=%s ccass=%s "
             "ccass_diff=%s cbbc=%s",
             data["us_market"].get("status"), data.get("us_afterhours", {}).get("status"),
             data.get("us_futures", {}).get("status"), data["adr"].get("status"),
             data["futures"].get("status"), data["southbound"].get("status"),
             data["ccass"].get("status"), data.get("ccass_diff", {}).get("status"),
             data["cbbc_street"].get("status"))

    # 2.5 预测回填（v2 新增）：先用恒指日 K 回填历史预测，再解析本期预测
    # v3：--from-data 复跑旧快照时，快照里可能没有 timing/derived（或 derived 是旧版结构，缺 box/ext_label）
    #     → 就地补齐/重算，保证表格与骨架用的是当前口径（实测复跑 10-30 快照时旧 derived 没有箱体字段）
    if not data.get("derived") or "box" not in (data.get("derived") or {}) \
            or "ext_label" not in (data.get("derived") or {}) \
            or "box_low" not in ((data.get("derived") or {}).get("box") or {}):
        try:
            if not data.get("timing"):
                now_snap = timing.parse_collected(data.get("collected_at_utc")) \
                    or dt.datetime.now(dt.timezone.utc)
                data["timing"] = timing.describe(
                    now_snap,
                    (data.get("futures") or {}).get("hsi_cash") or {},
                    (data.get("us_market") or {}).get("indices") or {},
                    (data.get("us_afterhours") or {}).get("rows") or [])
            data["derived"] = derived.compute(data)
        except Exception as e:  # noqa: BLE001
            log.warning("derived/timing 補算失敗：%s", e)
    hsi_hist = (data.get("hsi_history") or {}).get("HSI") or []
    # v3：回填/统计属于「附录」性质的功能，绝不能因为它自己的 bug 把整份简报带崩
    # （实测 10-30 19:05 那次：review_markdown 对 actual_gap=None 格式化 → TypeError，采集 138s 白跑）
    try:
        # v4.2：用戶要求移除【預測】結構化行 → 默认不再解析/回填/落库/渲染「開盤預測回填」。
        # predict.backfill / stats / review_markdown 及它們的測試**保留但停用**：设 PREDICTION_LINE=1
        # 可整体恢复（state["predictions"] 里的历史记录不会消失，只是不再新增）。
        if config.PREDICTION_LINE:
            newly = predict.backfill(state, hsi_hist)
            if newly:
                log.info("prediction backfilled: %d 条（%s）", len(newly),
                         "、".join(p["date"] for p in newly))
        # v3.5：散户拥挤（牛熊证街货 + 南向港股通）信号 → 记录「与散户反向」的胜率，长期对照
        r_new = predict.backfill_retail(state, hsi_hist)
        if r_new:
            log.info("retail signals evaluated: %d 条（%s）", len(r_new),
                     "、".join(f"{s['date']}:{s['crowd']}→{'✓' if s.get('contrarian_hit') else '✗'}"
                               for s in r_new))
        sig = predict.record_retail_signal(state, data)
        if sig:
            log.info("retail crowd recorded: %s", {k: sig[k] for k in
                                                   ("target_date", "crowd", "bull_oi", "bear_oi", "south_latest")})
        try:
            _rmd = "\n\n" + predict.retail_markdown(state)
        except Exception as e:  # noqa: BLE001
            log.warning("散戶反指附錄生成失敗：%s", e)
            _rmd = ""
        data["prediction_review"] = {
            # 键名保留（render / 测试都吃这个键），但内文已不再含「開盤預測回填」
            "markdown": ((predict.review_markdown(state) + "\n\n") if config.PREDICTION_LINE else "") + _rmd,
            "retail_stats": predict.retail_stats(state)}
        if config.PREDICTION_LINE:
            data["prediction_review"]["stats"] = predict.stats(state)
    except Exception as e:  # noqa: BLE001
        log.exception("回填/統計異常（不阻斷發稿）")
        data["prediction_review"] = {
            "markdown": ("## 附錄：散戶反指回填\n\n本期回填統計生成失敗（"
                         f"{type(e).__name__}: {e}），已記錄到 health.json。\n"),
            "error": f"{type(e).__name__}: {e}"}

    # 2.6 v4.3：三系統技術判斷（VCP／雙均線已退用；一樣取代舊版模組 10 嘅即興技術分析）
    #     引擎離線跑、只用 data["hsi_history"]；單個系統拋錯只會讓該系統變「觀望」（safe_plan 兜底），
    #     整段再包一層 try，避免新模組把整份簡報帶崩（v3.2.1 的教訓：附錄性質的功能不得殺正文）。
    if getattr(config, "SYSTEMS_ON", True):
        try:
            res = systems.analyze(data)
            data["systems"] = res
            if res.get("status") != "ok":
                log.warning("三系統降級：%s", res.get("note") or res.get("status"))
            else:
                bars = ((data.get("hsi_history") or {}).get("HSI_LONG")
                        or (data.get("hsi_history") or {}).get("HSI") or [])
                moved = systems.settle_signals(state, bars)
                if moved:
                    done = [r for r in moved if r.get("status") == "已結算"]
                    log.info("三系統實盤單推進 %d 筆（其中結算 %d 筆）：%s", len(moved), len(done),
                             "、".join(f"{r['sys']}|{r['side']}|{r.get('points')}點|{r.get('reason')}"
                                       for r in done[:6]) or "無新結算")
                new = systems.record_signals(state, res)
                tr = systems.track_stats(state)
                res["track"] = tr
                log.info("三系統今日判斷：%s",
                         systems.digest(res).replace(f"**{systems.COMPOSITE_NAME}今日判斷：** ", ""))
                if new:
                    log.info("三系統實盤記錄新增 %d 條（目標交易日 %s）", len(new), res.get("target_date"))
                data["systems_appendix"] = systems.appendix(res, state, tr)
                data["prediction_review"]["systems_stats"] = {
                    n: (res.get("systems") or {}).get(n, {}).get("stats") for n in systems.ALL_LINES}
                data["prediction_review"]["systems_track"] = tr
        except Exception as e:  # noqa: BLE001
            log.exception("三系統計算異常（不阻斷發稿）")
            data["systems"] = {"status": "error", "note": f"{type(e).__name__}: {e}"}

    # 2.7 v4.7：日內執行層（日線定方向 → 5m 搵切入 → 30m 定止損與盈虧比 → 只掛當日單）。
    #     角色：動量順做（主）／獵人A順做／獵人B順做／獵人B反做（參考）。
    #     方向判斷同時參考「恆指裂口」與「最近牛熊重貨區攻擊方向」（用戶 2026-11-24 指定）。
    #     30m 取不到就整段降級（10D 寫「本期不可用」）；5m 取不到則降級用 30m 做切入層並標明。
    if getattr(config, "HSI30_ON", True) and getattr(config, "INTRA_ON", True):
        # v4.8：日內層唔再綁 SYSTEMS_ON（三系統展示已關，10D 要照跑）
        # v4.8.4（用戶 2026-11-26）：INTRA_ON 預設 0 → 成段唔跑，簡報／附錄／Discord 都唔出日內層內容。
        #         引擎與測試保留，`INTRA_ON=1` 可整體恢復（包括 state["intraday_ledger"] 續記）。
        try:
            res30 = intraday.analyze(data, data.get("systems"))
            data["intraday"] = res30
            data["intraday_appendix"] = intraday.appendix(res30)
            if res30.get("status") == "ok":
                data["prediction_review"]["intraday_stats"] = {
                    role: ((res30.get("roles") or {}).get(role) or {}).get("stats")
                    for role in intraday.ROLES}
                # 紙面單逐日累積（用戶要求「像散戶反指一樣有記錄」）
                state["intraday_ledger"] = _append_ledger(
                    state.get("intraday_ledger") or [], intraday.ledger_rows(res30),
                    data["briefing_date"])
                log.info("日內執行層（%sm 切入）：%s", res30.get("entry_timeframe"),
                         intraday.digest(res30).replace("**日內層（", "").split("：** ")[-1])
                if res30.get("degraded_5m"):
                    log.warning("5m 分鐘線缺失 → 日內層降級用 30m 做切入層（口徑與往期 5m 唔可比）")
            else:
                log.warning("30m 多週期層降級：%s", res30.get("note"))
        except Exception as e:  # noqa: BLE001
            log.exception("多週期層計算異常（不阻斷發稿）")
            data["intraday"] = {"status": "error", "note": f"{type(e).__name__}: {e}"}
            data["intraday_appendix"] = ""

    # v4.8：模組 11 期權與大戶持倉（HKEX 免費官方數據；缺檔就明確講缺，唔扮有）
    try:
        _op = optionspos.analyze(data)
        data["options_pos"] = _op
        data["options_pos_appendix"] = optionspos.appendix(_op)
    except Exception as e:  # noqa: BLE001
        log.exception("期權與大戶持倉模組異常（不阻斷發稿）")
        data["options_pos"] = {"status": "error", "note": f"{type(e).__name__}: {e}"}
        data["options_pos_appendix"] = ""

    # 3. 生成
    out_dir = config.OUTPUT_DIR / today.isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    # 采集快照先落盘：即使 LLM 失败，数据也可复现/做 fixture（README 的回测能力靠它成立）
    # v4.8.6：寫兩份——`data.json`（精簡，入 git）＋ `data_full.json.gz`（完整，只入 artifact）
    _write_snapshots(out_dir, data)
    _SNAPSHOT.update({"state": state, "data": data, "dir": out_dir})
    if args.collect_only:
        log.info("--collect-only：跳过 LLM 与 Discord；快照见 %s", out_dir / "data.json")
        save_state(state, data)
        print(f"採集快照已寫入 {out_dir / 'data.json'}")
        return 0

    if args.no_llm:
        # 无 Key / 内地网络 / CI 冒烟：只验证采集与「程序生成表格」这段链路
        content = ("（--no-llm 試跑：本期未調用模型，僅展示程式採集到的數據表；"
                   "模組解讀章節在正式運行時由模型產生）")
        result = llm.LLMResult(content=content, reasoning="", finish_reason="no-llm")
        data.setdefault("validation", {}).setdefault("notes", []).append("--no-llm 試跑，跳過模型解讀")
    else:
        result = llm.generate_briefing(prompt.SYSTEM_PROMPT, prompt.build_user_prompt(data))
    content = result.content
    if not args.no_llm:
        check_output_modules(content, data)
        # v3.7：正文被 max_tokens 截断（线上实测那次只写到模块 3，模块 4–11 与【預測】行全没了，
        # 结果只剩附录表、无法回填）→ 自动补一轮，只要求续写缺失模块 + 预测行，只补一次。
        _miss = (data.get("validation") or {}).get("missing_modules") or []
        if _miss or result.finish_reason == "length":
            log.warning("正文不完整（缺 %d 个模块：%s；finish_reason=%s）→ 触发补全续写",
                        len(_miss), "、".join(_miss) or "剩余部分", result.finish_reason)
            try:
                _tail = (content or "")[-900:]
                _cont = (prompt.build_user_prompt(data)
                         + "\n\n【補全任務（第 2 次調用）】上一次输出在 token 上限处被截断，最后 900 字是：\n"
                         + _tail
                         + "\n\n**从被打断处接着写，只输出缺失模块**："
                         + "、".join(_miss) +
                         "。已输出过的模块一律不要再写；每个模块以 `## N. 标题` 开头；"
                         "模块 3 若被截断，请把那只股票的这一行写完；"
                          + ("最后必须输出 `【預測】direction=…; gap_range=…; intraday=…; path_probs=…; "
                             "reversal_prob=…; osc_prob=…; base_low=…; base_high=…; prob=…; key_signal=…` 一行。"
                             if config.PREDICTION_LINE else
                             "**不要输出 `【預測】…` 这种用分号串起来的字段行**（用户 2026-11-20 已要求移除，程序不再解析）。"))
                r2 = llm.generate_briefing(prompt.SYSTEM_PROMPT, _cont)
                add = (r2.content or "").strip()
                if add:
                    content = (content.rstrip() + "\n\n" + add).strip()
                    result.content = content
                    data.setdefault("validation", {}).setdefault("notes", []).append(
                        f"本輪觸發補全續寫（缺 {len(_miss)} 個模組，補回 {len(add)} 字）")
                    check_output_modules(content, data)
                    log.info("补全续写完成：补回 %d 字，剩余缺失 %s", len(add),
                             "、".join((data.get("validation") or {}).get("missing_modules") or []) or "无")
            except Exception as e:  # noqa: BLE001
                log.warning("补全续写失败（不阻断发稿）：%s", e)

    # 3.5 数字溯源（v2 新增）：正文数字必须能在本期数据里找到依据，否则列入 banner
    # 3.6 本期预测落库（v2 新增）：解析模块 11 的【預測】结构化行，供次日回填统计
    if not args.no_llm:
        try:
            bad = verify.verify_numbers(content, data)
            if bad:
                data.setdefault("validation", {})["number_check"] = bad
                log.warning("數字溯源：%d 個數字找不到依據 → %s", len(bad), "；".join(bad[:5]))
        except Exception as e:  # noqa: BLE001
            log.exception("數字溯源異常（不阻斷發稿）")
            data.setdefault("validation", {})["number_check"] = [f"溯源模組異常：{type(e).__name__}"]

        try:
            ref_close = ((data.get("futures") or {}).get("hsi_cash") or {}).get("last")
            # v3：预测应指向「下一个待开盘的交易日」。盘前采集 = 今天；盘中/盘后采集 = 下一交易日，
            # 否则回填会拿已经发生过的开盘去「验证」，命中率统计失真（10-30 那次 15:36 触发就是这种）。
            tm = data.get("timing") or {}
            pr_date = tm.get("target_date") or today.isoformat()
            hist = (data.get("hsi_history") or {}).get("HSI") or []
            if hist:
                ref_close = hist[-1].get("close") or ref_close
            pr = predict.extract_prediction(content, pr_date, ref_close) if config.PREDICTION_LINE else None
            if pr:
                pr["run_phase"] = tm.get("hk_phase")
                pr["run_target_date"] = pr_date
                # v3.8：模型漏写的派生字段先程序补（prob/reversal_prob/osc_prob 都能从 path_probs 推）；
                # 推不出来的（gap_range、全日区间）追问一次，只要求重发【預測】一行。
                _miss_p = predict.repair_prediction(pr)
                if _miss_p:
                    log.warning("預測行缺字段：%s → 追问一次（只要求重发【預測】行）", "、".join(_miss_p))
                    try:
                        _ask = ("你上一輪的【預測】行不完整，缺少：" + "、".join(_miss_p)
                                + "。\n**只输出一行**【預測】，字段必须齐全：\n"
                                  "【預測】direction=高開|低開|平開; gap_range=低~高（點，相对前收）; "
                                  "intraday=高開高走|高開低走|低開高走|低開低走|區間震盪; "
                                  "path_probs=高開高走:x,高開低走:x,低開高走:x,低開低走:x,區間震盪:x; "
                                  "reversal_prob=x; osc_prob=x; base_low=数值; base_high=数值; "
                                  "prob=基準路徑概率; key_signal=字段名\n"
                                  "不要输出任何其他文字。\n\n参考你自己上一轮的结论：\n" + content[-2500:])
                        r3 = llm.generate_briefing(prompt.SYSTEM_PROMPT, _ask)
                        pr2 = predict.extract_prediction((r3.content or ""), pr_date, ref_close)
                        if pr2:
                            predict.repair_prediction(pr2)
                            for _k in ("direction", "gap_low", "gap_high", "intraday", "path_probs",
                                       "reversal_prob", "osc_prob", "base_low", "base_high", "prob",
                                       "key_signal"):
                                if pr.get(_k) in (None, "", {}) and pr2.get(_k) not in (None, "", {}):
                                    pr[_k] = pr2[_k]
                            _miss_p = predict.repair_prediction(pr)
                            log.info("追问后仍缺：%s", "、".join(_miss_p) or "无")
                    except Exception as e:  # noqa: BLE001
                        log.warning("追问补齐失败（不阻断）：%s", e)
                    if _miss_p:
                        data.setdefault("validation", {}).setdefault("notes", []).append(
                            f"預測行仍缺 {'、'.join(_miss_p)}（程序已补：{pr.get('filled_by_program') or '无'}）"
                            "→ 本期该笔记录的跳空/全日区间无法回填，命中率统计会少一项")
                # v3.9.4：正文里的【預測】行必须与落库/附录统计同一口径。线上实测（run 42780756927）
                # 模型第一次写的行残缺（gap_range 只剩 `~+200`、后面四个字段空着），追问补齐后
                # 落库与附录用的是完整值，正文却还留着残缺那行 → 读者看到两处数字打架。
                try:
                    content, _chg = predict.normalize_line_in_content(content, pr)
                    if _chg:
                        result.content = content
                        pr["line_normalized"] = True
                        log.info("正文【預測】行已按落库值重写，确保与附录统计一致")
                except Exception as e:  # noqa: BLE001
                    log.warning("【預測】行回写失败（不阻断）：%s", e)
                # v3.3：概率自洽复核（reversal_prob 必须＝高開低走+低開高走；osc_prob＝區間震盪；
                # 五路径之和≈1；正文不应出现第二个缺口区间）→ 不一致就写进校验提示让读者看到
                try:
                    _cn = predict.consistency_notes({**pr, "_content": content,
                                                     "_derived": data.get("derived") or {}})
                except Exception as e:  # noqa: BLE001
                    log.warning("consistency_notes 異常：%s", e)
                    _cn = []
                if _cn:
                    pr["consistency_notes"] = _cn
                    data.setdefault("validation", {}).setdefault("notes", []).extend(_cn)
                    log.warning("預測自洽性：%s", "；".join(_cn))
                # v3.2：全日区间宽度与近5日平均振幅不相容时标可疑（模型常给出过窄的箱体）
                bx = (data.get("derived") or {}).get("box") or {}
                avg_rng = bx.get("avg_range_5d_pts")
                if avg_rng and pr.get("base_low") and pr.get("base_high"):
                    width = pr["base_high"] - pr["base_low"]
                    if width < 0.4 * avg_rng or width > 2.5 * avg_rng:
                        pr["range_width_suspect"] = True
                        data.setdefault("validation", {}).setdefault("notes", []).append(
                            f"預測全日區間寬度 {width:.0f} 點 與近5日平均振幅 {avg_rng:.0f} 點不相容"
                            f"（{width / avg_rng:.2f} 倍）→ 區間估計可能過窄/過寬")
                data["prediction_today"] = pr      # Discord 摘要用
                # v4.8.6：同一日重跑要覆蓋而唔係追加（否則回填勝率會把同一個目標日計多次）
                _pl = state.setdefault("predictions", [])
                state["predictions"] = [p for p in _pl if p.get("date") != pr.get("date")] + [pr]
                log.info("prediction stored: %s", pr)
            else:
                if config.PREDICTION_LINE:
                    data.setdefault("validation", {}).setdefault("notes", []).append(
                        "模型未輸出【預測】結構化行 → 本期無法拉回測統計")
        except Exception as e:  # noqa: BLE001
            log.exception("預測解析異常（不阻斷發稿）")
            data.setdefault("validation", {}).setdefault("notes", []).append(
                f"預測解析異常：{type(e).__name__}: {e}")

    # v3.8：生成之后再回写一次 data.json —— 采集时写的那份不含 prediction_today / validation /
    # number_check，线上 artifact 里就查不到当天的结构化预测（run 41941657913 就是这样）。
    try:
        _write_snapshots(out_dir, data)
    except Exception as e:  # noqa: BLE001
        log.warning("data.json 回写失敗：%s", e)

    # 4. 渲染
    render.render_markdown(content, result.reasoning, data, out_dir)
    render.render_html(data, content, out_dir)
    save_state(state, data)

    # 4.1 v4.0：把「恒指一年 × 牛熊街货重货区」叠加图渲成 PNG。
    # Discord 文字消息不能内嵌网页图表，图片只有作为附件（PNG）才会在消息里显示，
    # 所以这里用同一份图表 option 走 echarts SSR → resvg 出图；失败就只发文字+md/html。
    png_fp = None
    try:
        from briefing import chart_image
        spec_fp = render.write_overlay_spec(data, out_dir)
        png_fp = chart_image.render_overlay_png(spec_fp, out_dir / "chart_overlay.png")
    except Exception as e:  # noqa: BLE001
        log.warning("圖片附件生成異常（不阻斷發稿）：%s: %s", type(e).__name__, e)

    # 4.5 Discord 推送（可选：配置了 DISCORD_WEBHOOK_URL 才发送）
    if config.DISCORD_WEBHOOK_URL and not args.no_discord:
        from briefing import notify
        md_text = (out_dir / "briefing.md").read_text(encoding="utf-8")
        # v3.2：按用户要求，Discord 同时附 briefing.md 与 briefing.html
        # （notify 已支持多附件 + text/html MIME；单附件时 HTML 只能下载后打开，图表看不到排版）
        files = [out_dir / "briefing.md"]
        html_fp = out_dir / "briefing.html"
        if html_fp.exists():
            files.append(html_fp)
        # v4.0：图片放第一个附件，Discord 会把图片显示在消息里（点开可看大图）
        if png_fp is not None and png_fp.exists():
            files.insert(0, png_fp)
        ok = notify.send_discord(config.DISCORD_WEBHOOK_URL, md_text, files, date=today.isoformat(),
                                 pred=(data.get("prediction_today") or None), data=data)
        log.info("discord push: %s（附件 %d 個）", "ok" if ok else "skipped/failed", len(files))
    else:
        log.info("DISCORD_WEBHOOK_URL 未配置或 --no-discord，跳過 Discord 推送")

    # 5. 摘要（GitHub Actions 日志可见）+ 数据源健康表（health.json 供回溯）
    health = _health(data)
    health["validation"] = data.get("validation", {}).get("notes", [])
    health["missing_modules"] = data.get("validation", {}).get("missing_modules", [])
    health["number_check"] = data.get("validation", {}).get("number_check", [])
    health["afterhours_count"] = (data.get("us_afterhours") or {}).get("n_with_ah")
    if config.PREDICTION_LINE:
        health["prediction_stats"] = data.get("prediction_review", {}).get("stats")
    streak = state.get("source_streak") or {}
    health["source_streak"] = streak
    alerts = _streak_alerts(streak)
    health["streak_alerts"] = alerts
    (out_dir / "health.json").write_text(json.dumps(health, ensure_ascii=False, indent=2), encoding="utf-8")

    if alerts and config.DISCORD_WEBHOOK_URL and not args.no_discord:
        from briefing import notify
        notify.send_alert(config.DISCORD_WEBHOOK_URL,
                          "⚠️ 數據源連續缺數提示（" + today.isoformat() + "）：" + "；".join(alerts))

    print("\n===== 簡報生成完成 =====")
    print(f"日期: {today}")
    print(f"輸出目錄: {out_dir}")
    print(f"正文: {len(result.content)} 字 | 推理鏈: {len(result.reasoning)} 字")
    print("檔案: briefing.md / briefing.html / data.json" + (" / reasoning.md" if result.reasoning else ""))
    print("數據源健康表:", " | ".join(f"{k}={v}" for k, v in health.items()
                                     if k in _HEALTH_KEYS or k in ("date", "afterhours_count")))
    if health["validation"]:
        print("數據校驗:", "；".join(health["validation"]))
    if health["number_check"]:
        print("數字溯源可疑:", "；".join(health["number_check"]))
    if health["missing_modules"]:
        print("輸出校驗: 缺少模組", "、".join(health["missing_modules"]))
    ps = health.get("prediction_stats") or {}
    if config.PREDICTION_LINE and ps.get("n"):
        print(f"預測回填: n={ps['n']} 方向命中 {ps.get('direction_rate')}% "
              f"跳空區間命中 {ps.get('gap_range_rate')}% MAE {ps.get('gap_mae')} 點")
        if ps.get("path_n"):
            print(f"        路徑命中 {ps.get('path_rate')}%（{ps.get('path_hit')}/{ps.get('path_n')}）"
                  f"｜實際反轉比例 {ps.get('reversal_actual_rate')}%"
                  f"｜反轉 Brier {ps.get('reversal_brier')}")
    if alerts:
        print("連續缺數提示:", "；".join(alerts))
    print("=" * 26)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except llm.LLMConfigError as e:
        # v2：缺 key / quota 问题也发 Discord 告警（原实现只 exit(2)，静默失败）
        log.error("%s", e)
        if config.DISCORD_WEBHOOK_URL:
            try:
                from briefing import notify
                notify.send_alert(config.DISCORD_WEBHOOK_URL,
                                  f"⚠️ 港股盤前簡報無法生成（配置錯誤）：{e}")
            except Exception:  # noqa: BLE001
                log.warning("failure alert to Discord also failed")
        sys.exit(2)
    except Exception as e:  # noqa: BLE001
        log.exception("运行失败: %s", e)
        # v3：崩在渲染/统计阶段时，已采集的数据与 state 仍要落盘
        # （否则 CCASS 快照/预测记录丢失，下一次运行又变「无上一期」，白跑一轮）
        try:
            if _SNAPSHOT.get("state") is not None:
                save_state(_SNAPSHOT["state"], _SNAPSHOT["data"] or {})
                log.info("已把崩潰前採集的 state/快照落盘")
        except Exception as e2:  # noqa: BLE001
            log.warning("崩潰后落盤也失敗：%s", e2)
        # 失败告警：Discord 收不到简报时也要收到一条纯文本通知（不发长日志）
        if config.DISCORD_WEBHOOK_URL:
            try:
                from briefing import notify
                notify.send_alert(config.DISCORD_WEBHOOK_URL,
                                  f"⚠️ 今日港股盤前簡報生成失敗：{type(e).__name__}: {e}（詳情見 GitHub Actions 日誌）")
            except Exception:  # noqa: BLE001
                log.warning("failure alert to Discord also failed")
        sys.exit(1)
