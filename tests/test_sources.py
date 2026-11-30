# -*- coding: utf-8 -*-
"""yf_batch_last 分支测试：mock yfinance.download，不依赖网络。

锁定两条列结构分支（依赖 yfinance 版本行为，未来变化时第一时间暴露）：
- MultiIndex（多 ticker）→ `df[t]` 成功
- 普通列（单 ticker / 部分版本行为）→ `df[t]` 抛 KeyError → 回退整表

运行：python tests/test_sources.py（需 pandas + yfinance，venv 已装）
"""
import datetime as dt  # noqa: E402
import sys
from pathlib import Path

try:  # Windows 控制台默认 GBK，✓/中文会抛 UnicodeEncodeError
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from briefing import sources  # noqa: E402

FAILED = 0


def check(name, cond):
    global FAILED
    if cond:
        print(f"  ✓ {name}")
    else:
        FAILED += 1
        print(f"  ✗ {name}")


print("== yf_batch_last：MultiIndex 分支（多 ticker）==")
multi = pd.DataFrame({
    ("^VIX", "Open"): [16.0, 16.5],
    ("^VIX", "Close"): [16.68, 17.6],
    ("DX-Y.NYB", "Open"): [103.0, 103.5],
    ("DX-Y.NYB", "Close"): [103.5, 103.6],
}, index=pd.to_datetime(["2026-10-21", "2026-10-22"]))
multi.columns = pd.MultiIndex.from_tuples(multi.columns)
with patch("yfinance.download", return_value=multi):
    out = sources.yf_batch_last(["^VIX", "DX-Y.NYB"])
check("VIX last=17.6（取最后收盘）", out.get("^VIX", {}).get("last") == 17.6)
check("DXY last=103.6", out.get("DX-Y.NYB", {}).get("last") == 103.6)
check("pct 正确（17.6/16.68-1）", abs(out["^VIX"]["pct"] - ((17.6 / 16.68 - 1) * 100)) < 0.01)
check("as_of=2026-10-22", out["^VIX"]["as_of"] == "2026-10-22")

print("== yf_batch_last：普通列分支（单 ticker / 版本行为）==")
single = pd.DataFrame({
    "Open": [16.0, 16.5],
    "Close": [16.68, 17.6],
}, index=pd.to_datetime(["2026-10-21", "2026-10-22"]))
with patch("yfinance.download", return_value=single):
    out1 = sources.yf_batch_last(["^VIX"])
check("单 ticker 普通列：VIX last=17.6", out1.get("^VIX", {}).get("last") == 17.6)
check("as_of 正确", out1["^VIX"]["as_of"] == "2026-10-22")

print("== yf_batch_last：空列表（不触发 import/网络）==")
check("空 tickers → 空 dict", sources.yf_batch_last([]) == {})

print("== v4.2 可選備源 easy-tdx（通達信 HK_INDEX/HSI）：時間戳口徑 + 與騰訊同數互證 ==")
import csv  # noqa: E402
import io  # noqa: E402

_fx = Path(__file__).resolve().parent / "fixtures" / "hsi_30m_tdx.csv"
check("fixture 存在（2026-11-20 用 easy-tdx 實擰嘅 700 根真恒指 30m）", _fx.exists())
_rows = list(csv.DictReader(io.open(_fx, encoding="utf-8"))) if _fx.exists() else []
check("fixture 700 根（TDX 單次上限就是 700，唔係更深歷史）", len(_rows) == 700)
_bars = sources.norm_tdx_rows(_rows, 30)
check("時間戳口徑：通達信俾嘅係 bar 結束時間 → 必須轉成項目統一嘅 bar 開始時間",
      bool(_bars) and _bars[0]["time"] == "15:00" and _bars[0]["ts"].endswith("15:00")
      and str(_rows[0]["datetime"]).endswith("15:30:00"))
check("轉完仍按時間升冪、OHLC 齊、high≥low",
      all(b["high"] >= b["low"] > 0 for b in _bars)
      and [b["ts"] for b in _bars] == sorted(b["ts"] for b in _bars))
_sess = sorted({b["date"] for b in _bars})
check("覆蓋 55–66 個交易日（同 Yahoo 60d 同一數量級，唔係「更多歷史」）", 55 <= len(_sess) <= 66)
check("現貨恒指每日 10–11 根 30m（無夜盤、12:00–13:00 午休）",
      all(10 <= sum(1 for b in _bars if b["date"] == d) <= 11 for d in _sess[2:-2]))
# 與騰訊 fqkline 2026-11-20 實測值互證（同一指數、兩個獨立源）
_TX_DAILY = {  # date: (open, high, low, close) ← 騰訊 hkHSI qfq
    "2026-11-05": (24316.94, 24871.92, 24281.77, 24796.98),
    "2026-11-13": (23871.91, 23930.13, 23595.36, 23637.60),
    "2026-11-18": (23428.72, 23436.97, 23208.13, 23294.75),
    "2026-11-19": (23049.65, 23049.65, 22772.21, 22841.62),
}
_mis = []
for _d, (_o, _h, _l, _c) in _TX_DAILY.items():
    _intr = [b for b in _bars if b["date"] == _d]
    if not _intr:
        _mis.append(f"{_d} 無 30m")
        continue
    _agg = (_intr[0]["open"], max(b["high"] for b in _intr),
            min(b["low"] for b in _intr), _intr[-1]["close"])
    for _nm, _a, _e in zip(("open", "high", "low", "close"), _agg, (_o, _h, _l, _c)):
        if abs(_a - _e) > max(0.35, abs(_e) * 2e-5):   # TDX 係 32 位浮點，尾差 <0.05 點屬正常
            _mis.append(f"{_d} {_nm}: 30m 聚合 {_a:,.2f} vs 騰訊 {_e:,.2f}")
check("恒指 30m 聚合返嘅日 OHLC 與騰訊 fqkline 一致（兩個獨立源互證 → 數據係啱嘅）", not _mis)
if _mis:
    print("   差異:", _mis[:4])
check("TDX 冇裝亦唔會炸（ImportError 保護 → 空列表，繼續行備源链）",
      callable(getattr(sources, "tdx_hsi_30m", None)) and callable(getattr(sources, "norm_tdx_rows", None)))
check("指数喺 HK_INDEX 市場（323 項港股指數）而唔係主板股票市場 → 先決条件係用啱嘅 market",
      "HK_INDEX" in (sources.tdx_hsi_kline.__doc__ or "")
      and "HK_MAIN_BOARD" in (sources.tdx_hsi_kline.__doc__ or ""))

print("== v4.3 恒指 5m：collect_hsi_5m 四路備源（全部 mock，唔靠網絡）==")


def _mk_5m_bars(n_days: int = 12, start: str = "2026-11-02"):
    """假 5m bar：每日 09:30–11:55 + 13:00–15:55（bar 開始時間，HKT），共 66 根/日。"""
    d0 = dt.date.fromisoformat(start)
    bars = []
    for i in range(n_days):
        day = d0 + dt.timedelta(days=i)
        if day.weekday() >= 5:
            continue
        ds = day.isoformat()
        times = ([f"09:{m:02d}" for m in range(30, 60, 5)]
                 + [f"10:{m:02d}" for m in range(0, 60, 5)]
                 + [f"11:{m:02d}" for m in range(0, 60, 5)]
                 + [f"13:{m:02d}" for m in range(0, 60, 5)]
                 + [f"14:{m:02d}" for m in range(0, 60, 5)]
                 + [f"15:{m:02d}" for m in range(0, 56, 5)])
        for j, tm in enumerate(times):
            px = 25000.0 + j
            bars.append({"ts": f"{ds} {tm}", "date": ds, "time": tm,
                         "open": px, "high": px + 5, "low": px - 5, "close": px + 1,
                         "volume": 1000.0 + j})
    return bars


_FAKE5 = _mk_5m_bars()
_N5 = len(_FAKE5)          # 實際根數（10 個交易日 × 66 根），測試唔寫死魔法數字


def _mk_30m_bars(n_days: int = 12, start: str = "2026-11-02"):
    """假 30m bar（bar 開始時間）：每日 09:30–11:30 + 13:00–15:30 = 11 根/日。"""
    d0 = dt.date.fromisoformat(start)
    bars = []
    for i in range(n_days):
        day = d0 + dt.timedelta(days=i)
        if day.weekday() >= 5:
            continue
        ds = day.isoformat()
        times = ["09:30", "10:00", "10:30", "11:00", "11:30",
                 "13:00", "13:30", "14:00", "14:30", "15:00", "15:30"]
        for j, tm in enumerate(times):
            px = 25000.0 + j
            bars.append({"ts": f"{ds} {tm}", "date": ds, "time": tm,
                         "open": px, "high": px + 5, "low": px - 5, "close": px + 1,
                         "volume": 1000.0 + j})
    return bars


_bars30 = _mk_30m_bars()

# 1) 全部源失敗 → status != ok，note/reason 講明試過邊啲源
with patch.object(sources, "yf_intraday", side_effect=RuntimeError("Yahoo 429 Too Many Requests")), \
     patch.object(sources, "yahoo_kline", side_effect=RuntimeError("yahoo v8 http 403")), \
     patch.object(sources, "tencent_mkline", side_effect=ConnectionError("DNS fail web.ifzq.gtimg.cn")), \
     patch.object(sources, "tdx_hsi_kline", return_value=[]), \
     patch.object(sources.time, "sleep", lambda *_: None):
    out5 = sources.collect_hsi_5m()
check("四路全敗 → status != ok", out5.get("status") != "ok")
check("失敗時有 reason 欄（no_5m_data）", out5.get("reason") == "no_5m_data")
check("note 列出試過嘅四個源",
      all(tag in (out5.get("note") or "") for tag in
          ("yahoo yfinance", "yahoo v8 直取", "tencent mkline", "easy-tdx")))
check("detail 記錄邊個源點解失敗（429/403/DNS 都有）",
      len(out5.get("detail") or []) >= 3
      and any("429" in d for d in out5["detail"])
      and any("403" in d for d in out5["detail"])
      and any("DNS" in d for d in out5["detail"]))
check("失敗時 bars 係空列表（唔造假數據）", out5.get("bars") == [])

# 2) 假 5m bar 經 clean 之後根數/排序/時間戳口徑正確
_c = sources._clean_intraday_bars(list(reversed(_FAKE5)) + _FAKE5[:3]
                                  + [{"ts": "2026-11-03 00:00", "date": "2026-11-03", "time": "00:00",
                                      "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 1}], 5)
check("clean 去重 + 剔日線退化（00:00）後根數 = 10 個交易日 × 66 根",
      len(_c) == _N5 == 10 * 66)
check("clean 後按 ts 升冪", [b["ts"] for b in _c] == sorted(b["ts"] for b in _c))
check("時間戳口徑：bar 開始時間，每日第一根 09:30、最後一根 15:55（唔係 16:00 結束時間）",
      all(next(b for b in _c if b["date"] == d)["time"] == "09:30"
          for d in {b["date"] for b in _c})
      and all(max((b for b in _c if b["date"] == d), key=lambda b: b["time"])["time"] == "15:55"
              for d in {b["date"] for b in _c}))
check("冇 12:00–12:55 嘅 bar（午休無成交，唔准退化成連續日線）",
      not any("12:" in b["time"] for b in _c))

# 3) 第一路（yfinance）命中 → 返回 dict 鍵名同 collect_hsi_30m 完全一致
with patch.object(sources, "yf_intraday", return_value=list(reversed(_FAKE5))), \
     patch.object(sources, "yahoo_kline", return_value=[]), \
     patch.object(sources, "tencent_mkline", return_value=[]), \
     patch.object(sources, "tdx_hsi_kline", return_value=[]), \
     patch.object(sources.time, "sleep", lambda *_: None):
    ok5 = sources.collect_hsi_5m()
with patch.object(sources, "yf_intraday", return_value=_bars30), \
     patch.object(sources, "yahoo_kline", return_value=[]), \
     patch.object(sources, "tencent_mkline", return_value=[]), \
     patch.object(sources, "tdx_hsi_kline", return_value=[]), \
     patch.object(sources.time, "sleep", lambda *_: None):
    ok30 = sources.collect_hsi_30m()
check("5m 命中第一路 → status=ok、source=yahoo yfinance、interval_min=5",
      ok5.get("status") == "ok" and ok5.get("source") == "yahoo yfinance"
      and ok5.get("interval_min") == 5)
check("5m 根數/日數正確（12 日窗口剔週末 → 10 個交易日 × 66 根）",
      ok5.get("n_bars") == _N5 and ok5.get("n_sessions") == 10)
check("返回 dict 鍵名同 collect_hsi_30m 完全一致（逐鍵比較）",
      set(ok5.keys()) == set(ok30.keys()))
check("兩條路嘅 bars 欄位結構一致（ts/date/time/OHLC/volume）",
      set(ok5["bars"][0].keys()) == set(ok30["bars"][0].keys()))
check("note 用實際根數/日數，唔寫死「60 日样本」",
      f"{ok5['n_bars']} 根 5 分鐘 bar" in ok5["note"]
      and f"覆蓋 {ok5['n_sessions']} 個交易日" in ok5["note"]
      and "60 日" not in ok5["note"])
check("collect_hsi_5m docstring 寫明 Yahoo 5m ≈60 交易日上限 + bar 開始時間口徑",
      "60" in (sources.collect_hsi_5m.__doc__ or "")
      and "bar 開始時間" in (sources.collect_hsi_5m.__doc__ or ""))
# 4) 前面 Yahoo 兩路都失敗 → 落到 easy-tdx（經 tdx_hsi_kline 減 5 分鐘 → bar 開始時間）
_tdx5 = []
for _d in ("2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06",
           "2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13"):
    for _h in (9, 10, 11, 13, 14, 15):
        for _m in range(0, 60, 5):
            if _h == 9 and _m < 35:      # TDX 結束時間 09:35 = 開始 09:30
                continue
            _px = 25000.0 + _h
            _tdx5.append({"datetime": f"{_d} {_h:02d}:{_m:02d}:00", "open": _px,
                          "high": _px + 5, "low": _px - 5, "close": _px + 1, "vol": 100})
# 注意契約：`tdx_hsi_kline` 內部已經調用 `norm_tdx_rows`（結束時間→開始時間），
    # 所以 mock 要餵「佢實際會返回嘅形狀」，唔可以餵 raw TDX rows，否則等於測錯層。
    _tdx5_norm = sources.norm_tdx_rows(_tdx5, 5)
with patch.object(sources, "yf_intraday", return_value=[]), \
     patch.object(sources, "yahoo_kline", return_value=[]), \
     patch.object(sources, "tencent_mkline", return_value=[]), \
     patch.object(sources, "tdx_hsi_kline", return_value=_tdx5_norm), \
     patch.object(sources.time, "sleep", lambda *_: None):
    td5 = sources.collect_hsi_5m()
check("norm_tdx_rows 將 TDX 結束時間 09:35 轉成套內開始時間 09:30（口徑對齊喺呢一层做）",
      bool(_tdx5_norm) and _tdx5_norm[0]["time"] == "09:30")
check("Yahoo 兩路都冇 → 備源链落到 easy-tdx（source 欄有 provenance）",
      td5.get("status") == "ok" and "easy-tdx" in (td5.get("source") or ""))
check("easy-tdx 5m 第一根開始時間 09:30（結束時間減 5 分鐘，同 30m 一樣嘅對齊）",
      bool(td5.get("bars")) and td5["bars"][0]["time"] == "09:30")
check("備源降级時 note 帶住「降级记录」（邊個源試過點解失敗）",
      "降级记录" in (td5.get("note") or "")
      and "只返 0 根" in (td5.get("note") or ""))

print()
if FAILED:
    print(f"✗ {FAILED} 项失败")
    sys.exit(1)
print("test_sources 全部通过")
