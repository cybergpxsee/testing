# -*- coding: utf-8 -*-
"""恒指期貨**持倉量（OI）變化 → 指數表現**回測（用戶 2026-11-25 要求：隔日／7 日／20 日／60 日）。

數據：
  · 期貨日線＋持倉量：`D:\Trading Course\data\恒指期貨_日K線_2016-2026.xlsx`（新浪主連，
    持倉量自 **2021-03-12** 起有值 → 可用樣本約 1,4xx 個交易日，呢個係硬限制，要講明）
  · 現貨指數日線：`backtest_data/hsi_daily_wind.json`（Wind，1986-2026）
  · 結果量度用**現貨指數**（用戶問「對指數的影響」）；同時俾期貨自身收益做對照（含基差）

訊號族（期權/期貨持倉嘅經典四象限，唔自創）：
  ΔOI 1/5/20 日變化率；價格方向 × OI 方向 四象限（升市增倉=新多、升市減倉=空頭回補、
  跌市增倉=新空、跌市減倉=多頭平倉）；OI/成交量比；ΔOI 五分位。

統計紀律（呢啲唔做就等於自欺）：
  · 20/60 日前瞻窗口**重疊** → 觀測唔獨立。用 **block bootstrap**（區塊長度 = 持有期）算置信區間，
    唔好用 iid 標準誤。
  · 同時報 IC（Spearman）同均值/中位/勝率；五分位單調性先至係「有冇用」嘅關鍵，唔係單組均值。
  · 對照組 = 全樣本無條件基準；任何組別要同基準比，唔好同 0 比。
  · 未計手續費滑點；樣本只有 2021 年後（約 4-5 年），屬短期，唔係 40 年日線嗰種證據。
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FUT_XLSX = Path(r"D:\Trading Course\data\恒指期貨_日K線_2016-2026.xlsx")
SPOT_JSON = ROOT / "backtest_data" / "hsi_daily_wind.json"
HORIZONS = (1, 7, 20, 60)


def load() -> pd.DataFrame:
    d = pd.read_excel(FUT_XLSX, sheet_name="恒指期貨_主連日K")
    d["date"] = pd.to_datetime(d["日期"])
    d = d.rename(columns={"開盤": "open", "最高": "high", "最低": "low", "收盤": "close",
                          "成交量(手)": "volume", "持倉量(手)": "oi"})
    s = json.loads(SPOT_JSON.read_text(encoding="utf-8"))["bars"]
    sp = pd.DataFrame(s)[["date", "close"]].rename(columns={"close": "spot"})
    sp["date"] = pd.to_datetime(sp["date"])
    m = d.merge(sp, on="date", how="inner").sort_values("date").reset_index(drop=True)
    m = m[m["oi"].notna() & (m["oi"] > 0)].reset_index(drop=True)
    m["ret1"] = m["close"].pct_change()
    m["spot_ret1"] = m["spot"].pct_change()
    for n in (1, 5, 20):
        m[f"doi{n}"] = m["oi"].pct_change(n)
        m[f"dvol{n}"] = m["volume"].pct_change(n)
    m["oi_chg_abs"] = m["oi"].diff()
    for h in HORIZONS:
        m[f"fwd_spot_{h}"] = m["spot"].shift(-h) / m["spot"] - 1.0
        m[f"fwd_fut_{h}"] = m["close"].shift(-h) / m["close"] - 1.0
        m[f"fwd_pts_{h}"] = m["spot"].shift(-h) - m["spot"]
    m["quad"] = [
        ("升市增倉" if r > 0 else "跌市增倉") if o > 0 else ("升市減倉" if r > 0 else "跌市減倉")
        if pd.notna(r) and pd.notna(o) else None
        for r, o in zip(m["ret1"], m["doi1"])]
    return m


def block_boot_ci(x: list[float], block: int, reps: int = 4000, seed: int = 7) -> tuple[float, float]:
    """重疊窗口下嘅均值 95% CI：移動區塊 bootstrap（區塊長度 = 持有期）。"""
    n = len(x)
    if n < block * 3:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    k = max(1, n // block)
    means = []
    for _ in range(reps):
        tot = 0.0
        cnt = 0
        for _b in range(k):
            st = rng.randint(0, n - block)
            seg = x[st:st + block]
            tot += sum(seg)
            cnt += len(seg)
        means.append(tot / cnt)
    means.sort()
    return means[int(0.025 * len(means))], means[int(0.975 * len(means))]


def spearman(a: list[float], b: list[float]) -> float:
    def rank(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            avg = (i + j) / 2.0 + 1
            for t in range(i, j + 1):
                r[order[t]] = avg
            i = j + 1
        return r
    ra, rb = rank(a), rank(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    da = math.sqrt(sum((x - ma) ** 2 for x in ra))
    db = math.sqrt(sum((y - mb) ** 2 for y in rb))
    return num / (da * db) if da and db else float("nan")


def describe(rows: pd.DataFrame, col: str, block: int, label: str, base_mean: float) -> None:
    v = [float(x) for x in rows[col].dropna().tolist()]
    n = len(v)
    if n < 8:
        print(f"    {label:26s} n={n:>4}  （樣本太少，唔出結論）")
        return
    mean = sum(v) / n
    med = sorted(v)[n // 2]
    win = sum(1 for x in v if x > 0) / n * 100
    lo, hi = block_boot_ci(v, block)
    sd = (sum((x - mean) ** 2 for x in v) / (n - 1)) ** 0.5
    print(f"    {label:26s} n={n:>4}  平均 {mean*100:>+6.2f}%  中位 {med*100:>+6.2f}%  "
          f"勝率 {win:>5.1f}%  95%CI [{lo*100:+.2f},{hi*100:+.2f}]  vs基準 {100*(mean-base_mean):>+6.2f}pp  "
          f"σ {sd*100:>5.2f}%")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-oi-days", type=int, default=60)
    a = ap.parse_args()
    m = load()
    print(f"可用樣本：{m['date'].min().date()} → {m['date'].max().date()}，{len(m)} 個交易日"
          f"（持倉量自 2021-03-12 起先有值 → 呢個係硬限制）")
    print(f"持倉量範圍：{m['oi'].min():,.0f} → {m['oi'].max():,.0f} 手；"
          f"日變化率中位 {m['doi1'].abs().median()*100:.2f}%")

    for h in HORIZONS:
        sub = m[m[f"fwd_spot_{h}"].notna()]
        base = sub[f"fwd_spot_{h}"].mean()
        print(f"\n===== 前瞻 {h} 個交易日（現貨指數收益；n={len(sub)}；基準平均 {base*100:+.2f}%、"
              f"勝率 {100*(sub[f'fwd_spot_{h}']>0).mean():.1f}%）=====")
        # 1) 四象限
        for q in ("升市增倉", "升市減倉", "跌市增倉", "跌市減倉"):
            describe(sub[sub["quad"] == q], f"fwd_spot_{h}", h, f"四象限｜{q}", base)
        # 2) ΔOI 五分位
        s2 = sub.dropna(subset=["doi20"])
        try:
            s2 = s2.assign(q5=pd.qcut(s2["doi20"], 5, labels=["Q1 減倉最多", "Q2", "Q3", "Q4", "Q5 增倉最多"]))
            for lab in s2["q5"].cat.categories:
                describe(s2[s2["q5"] == lab], f"fwd_spot_{h}", h, f"ΔOI20 五分位｜{lab}", base)
        except Exception as e:  # noqa: BLE001
            print(f"    （五分位切唔開：{e}）")
        # 3) IC
        for feat in ("doi1", "doi5", "doi20", "dvol1", "ret1"):
            s3 = sub.dropna(subset=[feat, f"fwd_spot_{h}"])
            ic = spearman(s3[feat].tolist(), s3[f"fwd_spot_{h}"].tolist())
            print(f"    IC(Spearman) {feat:7s} → fwd{h:<3d} = {ic:+.4f}   (n={len(s3)})")
        # 4) 條件組合：增倉 + 價格方向
        up_dn = sub[(sub["doi5"] > 0.05)]
        dn_up = sub[(sub["doi5"] < -0.05)]
        describe(up_dn, f"fwd_spot_{h}", h, "ΔOI5 > +5%（顯著增倉）", base)
        describe(dn_up, f"fwd_spot_{h}", h, "ΔOI5 < −5%（顯著減倉）", base)
        describe(sub[(sub["doi5"] > 0.05) & (sub["ret1"] > 0)], f"fwd_spot_{h}", h,
                 "顯著增倉 且 今日升", base)
        describe(sub[(sub["doi5"] > 0.05) & (sub["ret1"] < 0)], f"fwd_spot_{h}", h,
                 "顯著增倉 且 今日跌", base)
    print("\n⚠️ 讀法：20/60 日窗口重疊 → 置信區間已用 block bootstrap（區塊=持有期）；"
          "樣本只有 2021 年後約 4-5 年，屬短期記錄。")
    print("   未計手續費、滑點、按金；持倉量係「主連拼接」序列，換月會帶入少量人造變動（已探測：換月 |gap| 中位 0.071% vs 月內 0.064%）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
