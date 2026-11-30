# -*- coding: utf-8 -*-
"""載入 Wind 現貨恒指本地資料集 → 標準 bar → 跨源互證（騰訊日線 / 通達信日線 / 30m 聚合）。

用法：python scripts/load_wind_hsi.py [--out backtest_data] [--verify]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from briefing import sources  # noqa: E402

DATA_DIR = Path(r"D:\AI working place\Doubao")
MIN_XLSX = DATA_DIR / r"恒指分钟数据_20241120-20261119\恒生指数_分钟K线_20241120-20261119.xlsx"
DAY_XLSX = DATA_DIR / r"日線數據_20261120\恆生指數_日K線_1986-2026.xlsx"
SHEET_MIN = {"1分钟": 1, "5分钟": 5, "10分钟": 10, "15分钟": 15, "30分钟": 30, "60分钟": 60}


def _num(v):
    try:
        f = float(v)
        return None if f != f else f
    except Exception:  # noqa: BLE001
        return None


def min_sheet_to_bars(df: pd.DataFrame, minutes: int) -> list[dict]:
    """Wind sheet（時間戳＝bar **結束**時間）→ 本項目 bar（ts＝bar **開始**時間）。

    转换同 `sources.norm_tdx_rows` 一致：日/周線唔減，intraday 一律減返周期分鐘數。
    1 分鐘 sheet 有 09:30 嗰根（開集合競價嗰下）→ 減 1 分鐘會變 09:29，需要挾返 09:30。
    """
    out: list[dict] = []
    for r in df.to_dict("records"):
        d = str(r.get("日期") or "")[:10]
        tm = str(r.get("时间") or "")[:5]
        o, h, l, c = (_num(r.get("开盘")), _num(r.get("最高")), _num(r.get("最低")), _num(r.get("收盘")))
        if not d or not tm or None in (o, h, l, c) or h < l:
            continue
        try:
            t = dt.datetime.strptime(f"{d} {tm}", "%Y-%m-%d %H:%M") - dt.timedelta(minutes=minutes)
        except ValueError:
            continue
        if minutes == 1 and t.strftime("%H:%M") < "09:30":
            t = dt.datetime.strptime(f"{d} 09:30", "%Y-%m-%d %H:%M")   # 開市競價嗰根唔使退
        amt = _num(r.get("成交金额(港币)"))
        out.append({"ts": t.strftime("%Y-%m-%d %H:%M"), "date": d, "time": t.strftime("%H:%M"),
                    "open": o, "high": h, "low": l, "close": c,
                    "volume": _num(r.get("成交量(股)")),          # 股
                    "amount_hkd": amt,                            # 港幣
                    # 引擎嘅量能門吃「億港元」口徑（同日線一致）→ 喺度就預先換好，唔俾下游再猜
                    "amount_yi_hkd": (amt / 1e8) if amt else None,
                    "vwap": _num(r.get("均价")),
                    "end_time": tm})
    out.sort(key=lambda x: x["ts"])
    return out


def daily_sheet_to_bars(path: Path) -> tuple[list[dict], dict]:
    xl = pd.ExcelFile(path)
    sheet = xl.sheet_names[0]
    df = xl.parse(sheet)
    cols = {str(c).strip(): c for c in df.columns}
    dcol = next((cols[k] for k in cols if "日" in k or k.lower() in ("date", "日期")), None)
    ocol = next((cols[k] for k in cols if "開" in k or "开" in k or k.lower() == "open"), None)
    hcol = next((cols[k] for k in cols if "高" in k or k.lower() == "high"), None)
    lcol = next((cols[k] for k in cols if "低" in k or k.lower() == "low"), None)
    ccol = next((cols[k] for k in cols if "收" in k or k.lower() == "close"), None)
    # ⚠️ Wind 匯出用繁中「成交金額(港元)」；之前只配簡中「成交额/金额」→ 匹配唔到、amount 全 None，
    #    引擎嘅放量門喺 40 年回測入面就形同虛設（食 0），統計結果同線上簡報唔可比。兩邊都要配。
    acol = next((cols[k] for k in cols if any(x in k for x in
                 ("成交額", "成交额", "成交金额", "成交金額", "金額", "金额", "額", "额"))
                 or k.lower() in ("amount", "turnover")), None)
    vcol = next((cols[k] for k in cols if "成交量" in k or k.lower() == "volume"), None)
    out = []
    for r in df.to_dict("records"):
        raw = r.get(dcol)
        if hasattr(raw, "strftime"):
            d = raw.strftime("%Y-%m-%d")
        else:
            s = str(raw or "")
            d = s[:10].replace("/", "-")
            if len(d) == 7:
                d = d + "-01"
        o, h, l, c = (_num(r.get(ocol)), _num(r.get(hcol)), _num(r.get(lcol)), _num(r.get(ccol)))
        if not d or None in (o, h, l, c) or h < l:
            continue
        amt = _num(r.get(acol)) if acol else None
        vol = _num(r.get(vcol)) if vcol else None
        # 港幣原值 → 億港元（引擎量能門吃億港元口徑，與日產簡報一致）
        out.append({"date": d, "open": o, "high": h, "low": l, "close": c,
                    "volume": vol,
                    "amount_yi_hkd": (amt / 1e8) if (amt and amt > 1e6) else amt})
    out.sort(key=lambda x: x["date"])
    n_amt = sum(1 for x in out if x.get("amount_yi_hkd") is not None)
    first_amt = next((x["date"] for x in out if x.get("amount_yi_hkd") is not None), None)
    return out, {"sheet": sheet, "columns": list(map(str, df.columns)),
                 "amount_col": str(acol) if acol else None, "volume_col": str(vcol) if vcol else None,
                 "rows_with_amount": n_amt, "first_date_with_amount": first_amt}


def aggregate_daily(bars: list[dict]) -> dict[str, dict]:
    agg: dict[str, dict] = {}
    for b in bars:
        a = agg.get(b["date"])
        if a is None:
            agg[b["date"]] = {"_first": b, "_last": b, "high": b["high"], "low": b["low"]}
            continue
        a["high"] = max(a["high"], b["high"])
        a["low"] = min(a["low"], b["low"])
        if b["ts"] > a["_last"]["ts"]:
            a["_last"] = b
        if b["ts"] < a["_first"]["ts"]:
            a["_first"] = b
    return {d: {"open": v["_first"]["open"], "high": v["high"], "low": v["low"], "close": v["_last"]["close"]}
            for d, v in agg.items()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "backtest_data"))
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--sheets", default="30,5,60")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    print("minute file:", MIN_XLSX, MIN_XLSX.exists())
    print("daily  file:", DAY_XLSX, DAY_XLSX.exists())

    daily, meta = daily_sheet_to_bars(DAY_XLSX)
    print(f"\n日線（Wind）: {len(daily)} 根  {daily[0]['date']} -> {daily[-1]['date']}")
    print("   sheet/欄:", meta["sheet"], meta["columns"][:10])
    print("   尾 3 根:", [(d["date"], d["open"], d["high"], d["low"], d["close"]) for d in daily[-3:]])
    (out / "hsi_daily_wind.json").write_text(json.dumps(
        {"bars": daily, "provenance": [{"source": "Wind HSI.HI 日線 1986-2026（本地 xlsx）",
                                        "instrument": "恒指現貨", "units": "點；amount=億港元（若原值>1e6 已除 1e8）",
                                        "file": str(DAY_XLSX), "columns": meta["columns"]}]},
        ensure_ascii=False, indent=1), encoding="utf-8")

    all_daily_agg: dict[str, dict] = {}
    for s in [int(x) for x in a.sheets.split(",") if x.strip()]:
        name = {v: k for k, v in SHEET_MIN.items()}[s]
        df = pd.read_excel(MIN_XLSX, sheet_name=name)
        bars = min_sheet_to_bars(df, s)
        days = sorted({b["date"] for b in bars})
        (out / f"hsi_m{s}_wind.json").write_text(json.dumps(
            {"bars": bars, "provenance": [{"source": f"Wind HSI.HI {name}（本地 xlsx）",
                                          "instrument": "恒指現貨（非期貨）",
                                          "units": "price=點；volume=股；amount_hkd=港幣；vwap=區間均價",
                                          "ts_convention": "ts=bar 開始時間（已從 Wind 嘅結束時間減 s 分鐘換算）",
                                          "file": str(MIN_XLSX), "sheet": name, "n_sessions": len(days)}]},
            ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{name}: {len(bars)} 根 / {len(days)} 個交易日  {days[0]} -> {days[-1]}"
              f"   每日平均 {len(bars)/max(1,len(days)):.1f} 根")
        if s == 30:
            all_daily_agg["m30"] = aggregate_daily(bars)

    if a.verify:
        print("\n=== 跨源互證 ===")
        tx = (sources.collect_hsi_history(40) or {}).get("HSI") or []
        tmap = {b["date"]: b for b in tx}
        for tag, agg in all_daily_agg.items():
            bad = []
            for d, a2 in sorted(agg.items()):
                if d in tmap:
                    t = tmap[d]
                    for k in ("open", "high", "low", "close"):
                        if abs(a2[k] - t[k]) > max(0.6, abs(t[k]) * 2e-5):
                            bad.append((d, k, a2[k], t[k]))
            common = sum(1 for d in agg if d in tmap)
            print(f"  {tag} 聚合 vs 騰訊日線：重疊 {common} 日，差異 {len(bad)} 項", bad[:4])
        # Wind 日線 vs 通達信日線（兩個獨立源，同為現貨恒指）
        tdx = sources.tdx_hsi_kline("daily", 700)
        tdxm = {b["date"]: b for b in tdx}
        wm = {b["date"]: b for b in daily}
        bad = [(d, k, wm[d][k], tdxm[d][k]) for d in sorted(set(wm) & set(tdxm))
               for k in ("open", "high", "low", "close") if abs(wm[d][k] - tdxm[d][k]) > 0.6]
        print(f"  Wind 日線 vs 通達信日線：重疊 {len(set(wm)&set(tdxm))} 日，差異 {len(bad)} 項", bad[:4])
        # 內部一致性：1/5/30 分鐘互相對唔對（同一天同一小時）
    return 0


if __name__ == "__main__":
    sys.exit(main())
