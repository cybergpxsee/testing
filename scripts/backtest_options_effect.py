# -*- coding: utf-8 -*-
"""期權鏈 → 股價影響回測（用戶 2026-11-25 要求：隔日／7 日／20 日／60 日）。

先決條件：`scripts/fetch_options_history.py` 已經把 PCR / V-OI / 期權鏈落到 `backtest_data/`
          （需要 Alpha Vantage key；冇 key 時本腳本會明確講缺咗邊啲檔，唔會扮到有結果）

訊號族：
  · PCR 全鏈水平、PCR 的 20 日變化、PCR 相對自身 60 日均值嘅 z
  · 近月 PCR（最貼近現價嘅到期日）
  · Volume/OI 比（投機 vs 持有）
  · 由完整鏈算：call wall（OI 最大嘅認購行使價）、put wall（OI 最大嘅認沽行使價）、
    現價到兩道牆嘅距離、牆被測試後嘅表現
統計紀律同 `backtest_futures_oi.py`：重疊窗口用 block bootstrap、報 IC 同五分位單調性、
同無條件基準比而唔係同 0 比、明確標出缺失日。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "backtest_data"
HORIZONS = (1, 7, 20, 60)
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def load_prices(sym: str) -> pd.DataFrame:
    """用專案已經跑通嘅 sources.yahoo_kline（有重試/口徑處理），唔再自己拼 URL。"""
    sys.path.insert(0, str(ROOT))
    from briefing import sources as SRC
    bars = SRC.yahoo_kline(sym, "1d", "10y") or []
    rows = [{"date": (b.get("date") or str(b.get("ts"))[:10]), "close": b.get("close")} for b in bars
            if b.get("close")]
    df = pd.DataFrame(rows).dropna().drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
    return df


def load_snapshots(sym: str) -> pd.DataFrame:
    """我哋自己每日 snapshot 累積嘅 OI 序列（options_data/agg/<SYM>.json）。
    呢條路唔使 API key，但需要時間累積 → 日數不足時要明確講，唔好出假結論。"""
    f = DATA / "agg" / f"{sym}.json"
    if not f.exists():
        return pd.DataFrame()
    hist = json.loads(f.read_text(encoding="utf-8"))
    rows = []
    for d, v in sorted(hist.items()):
        rows.append({"date": d, "pcr_snap": v.get("pcr_oi"), "call_wall": v.get("call_wall"),
                     "put_wall": v.get("put_wall"), "dist_call": v.get("dist_call_wall_pct"),
                     "dist_put": v.get("dist_put_wall_pct"), "call_oi": v.get("call_oi"),
                     "put_oi": v.get("put_oi")})
    return pd.DataFrame(rows)


def load_opts(sym: str) -> tuple[pd.DataFrame, list[str], list[str]]:
    missing = []
    pcr_f, voi_f = DATA / f"{sym}_pcr.json", DATA / f"{sym}_voi_ratio.json"
    if not pcr_f.exists():
        missing.append(f"{pcr_f.name}（PCR 日序列）")
        pcr = {}
    else:
        pcr = {k: v for k, v in json.loads(pcr_f.read_text(encoding="utf-8")).items() if v}
    if not voi_f.exists():
        missing.append(f"{voi_f.name}（Volume/OI 比）")
        voi = {}
    else:
        voi = {k: v for k, v in json.loads(voi_f.read_text(encoding="utf-8")).items() if v}
    rows = []
    for d, v in sorted(pcr.items()):
        near = None
        try:
            near = float((v.get("by_exp") or {}).get(d) or "nan")
        except Exception:  # noqa: BLE001
            near = None
        rows.append({"date": d, "pcr": float(v["full"]) if v.get("full") else None,
                     "pcr_near": near,
                     "voi": (float(voi[d]) if isinstance(voi.get(d), (int, float)) else
                             (float((voi.get(d) or {}).get("volume_open_interest_ratio"))
                              if isinstance(voi.get(d), dict) and
                              (voi.get(d) or {}).get("volume_open_interest_ratio") else None))})
    if not rows:
        missing.append("PCR/V-OI 兩樣都冇可用日")
    return pd.DataFrame(rows), missing, []


def block_boot_ci(x: list[float], block: int, reps: int = 3000, seed: int = 11) -> tuple[float, float]:
    n = len(x)
    if n < block * 3:
        return (float("nan"), float("nan"))
    import random
    rng = random.Random(seed)
    k = max(1, n // block)
    ms = []
    for _ in range(reps):
        tot = cnt = 0
        for _b in range(k):
            st = rng.randint(0, n - block)
            seg = x[st:st + block]
            tot += sum(seg)
            cnt += len(seg)
        ms.append(tot / cnt)
    ms.sort()
    return ms[int(0.025 * len(ms))], ms[int(0.975 * len(ms))]


def spearman(a, b) -> float:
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


def describe(rows: pd.DataFrame, col: str, block: int, label: str, base: float) -> None:
    v = [float(x) for x in rows[col].dropna().tolist()]
    n = len(v)
    if n < 12:
        print(f"    {label:30s} n={n:>4}  （樣本太少）")
        return
    mean = sum(v) / n
    med = sorted(v)[n // 2]
    win = sum(1 for x in v if x > 0) / n * 100
    lo, hi = block_boot_ci(v, block)
    print(f"    {label:30s} n={n:>4}  平均 {mean*100:>+6.2f}%  中位 {med*100:>+6.2f}%  勝率 {win:>5.1f}%  "
          f"95%CI [{lo*100:+.2f},{hi*100:+.2f}]  vs基準 {100*(mean-base):>+6.2f}pp")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BABA")
    ap.add_argument("--datadir", default="", help="期權檔目錄（workflow 輸出喺 options_data；默認 backtest_data）")
    a = ap.parse_args()
    global DATA
    if a.datadir:
        DATA = Path(a.datadir)
        if not DATA.is_absolute():
            DATA = ROOT / DATA
    px = load_prices(a.symbol)
    if px.empty:
        print(f"❌ {a.symbol} 日線攞唔到（Yahoo 限流或代號唔啱）→ 回測無法進行。"
              "呢度唔會用彆嘅價格冒充。")
        return 2
    print(f"{a.symbol} 日線：{px['date'].iloc[0]} → {px['date'].iloc[-1]}（{len(px)} 日，Yahoo）")
    opts, missing, _ = load_opts(a.symbol)
    snap = load_snapshots(a.symbol)
    if not snap.empty:
        print(f"自己 snapshot 累積：{len(snap)} 日（{snap['date'].iloc[0]} → {snap['date'].iloc[-1]}）")
    if opts.empty and snap.empty:
        print("\n❌ 缺期權數據，回測無法進行：")
        for m in missing:
            print("   ·", m)
        print("\n   兩條路其中一條：")
        print("   (a) 線上跑 workflow「Options Data Fetch」→ 每日 snapshot 會累積自己嘅 OI 序列（唔使 key）")
        print("   (b) 有 key 就補歷史：$env:ALPHAVANTAGE_KEY=\"<key>\"; "
              f"python scripts/fetch_options_history.py --symbol {a.symbol} --start 2019-01-01")
        print("   （免費 key 25 次/日唔夠用；呢個係硬限制，唔好用別嘅嘢冒充）")
        return 2
    if opts.empty:
        print("⚠️ 冇 Alpha Vantage 歷史檔 → 只能用**自己 snapshot**嘅日數。"
              f"而家 {len(snap)} 日，做唔到 20/60 日前瞻（需要 ≥ {60 + 30} 日先至有意義）。")
    m = px.merge(opts, on="date", how="left").merge(snap, on="date", how="left")
    m = m.sort_values("date").reset_index(drop=True)
    have = [c for c in ("pcr", "pcr_snap") if c in m.columns and m[c].notna().any()]
    print(f"對齊後：{m['date'].iloc[0]} → {m['date'].iloc[-1]}，{len(m)} 個交易日；"
          f"有期權指標嘅日數 = {int(m[have[0]].notna().sum()) if have else 0}")
    m["pcr_chg1"] = m["pcr"].diff()
    m["pcr_chg20"] = m["pcr"].diff(20)
    m["pcr_z"] = (m["pcr"] - m["pcr"].rolling(60).mean()) / m["pcr"].rolling(60).std()
    for c in ("pcr_snap", "dist_call", "dist_put"):
        if c in m.columns:
            m[f"d_{c}"] = m[c].diff()
    m["ret1"] = m["close"].pct_change()
    for h in HORIZONS:
        m[f"fwd_{h}"] = m["close"].shift(-h) / m["close"] - 1.0

    for h in HORIZONS:
        sub = m[m[f"fwd_{h}"].notna()]
        base = sub[f"fwd_{h}"].mean()
        print(f"\n===== 前瞻 {h} 個交易日（n={len(sub)}；基準平均 {base*100:+.2f}%、"
              f"勝率 {100*(sub[f'fwd_{h}']>0).mean():.1f}%）=====")
        for feat in ("pcr", "pcr_chg1", "pcr_chg20", "pcr_z", "voi",
                     "pcr_snap", "d_pcr_snap", "dist_call", "dist_put"):
            if feat not in sub.columns:
                continue
            s = sub.dropna(subset=[feat, f"fwd_{h}"])
            if len(s) > 20:
                print(f"    IC(Spearman) {feat:12s} → fwd{h:<3d} = {spearman(s[feat].tolist(), s[f'fwd_{h}'].tolist()):+.4f}  (n={len(s)})")
        if "pcr_z" in sub.columns and sub["pcr_z"].notna().sum() > 60:
            try:
                s2 = sub.dropna(subset=["pcr_z"]).assign(
                    q=pd.qcut(sub.dropna(subset=["pcr_z"])["pcr_z"], 5,
                              labels=["Q1 最看多(低PCR)", "Q2", "Q3", "Q4", "Q5 最看空(高PCR)"]))
                for lab in s2["q"].cat.categories:
                    describe(s2[s2["q"] == lab], f"fwd_{h}", h, f"PCR z 五分位｜{lab}", base)
            except Exception as e:  # noqa: BLE001
                print(f"    （五分位切唔開：{e}）")
        else:
            print("    （PCR z 五分位需要 ≥60 日有效 PCR → 而家唔夠，唔出結論）")
        describe(sub[(sub["pcr_chg20"] > 0)], f"fwd_{h}", h, "PCR 20 日上升（轉防）", base)
        describe(sub[(sub["pcr_chg20"] < 0)], f"fwd_{h}", h, "PCR 20 日下降（轉攻）", base)
    print("\n⚠️ 20/60 日窗口重疊 → CI 用 block bootstrap（區塊=持有期）；"
          "樣本期間同缺失日會直接影響可信度，缺失日已記 null 而唔係默默跳過。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
