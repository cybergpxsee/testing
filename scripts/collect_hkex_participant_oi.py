# -*- coding: utf-8 -*-
"""HKEX「Top 10 參與者持倉」採集器（路 B，技能 hkex-derivatives-data）。

點解要向前累積：呢個頁面**只渲染最新兩個週**，冇週參數、冇 archive 連結（實測：option 項 0、
無 date 參數、相關連結只有語言切換）。所以同 hkex-tools 一樣——佢解決「解析」唔解決「歷史庫」。
兩週有重疊 → 每週抓一次就會接成連續序列。

輸出：
    options_data/hkex/participant_oi.json   {週標籤: {long_oi_top10, short_oi_top10, 逐參與者占比…}}
    終端印：兩週對比 → 邊個加倉、邊個減倉（呢個先係用戶問嘅「大戶增減倉」）

⚠️ 三個硬限制（輸出都要寫）：參與者**匿名**（Participant 1..10，唔係券商名）、**每週**、
   只**恒指期貨**（冇期權行權價維度）。占比係「佔市場 OI」，唔係絕對張數（除咗 Top10 合計）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "options_data" / "hkex"
URL = ("https://www.hkex.com.hk/Market-Data/Statistics/Derivatives-Market/"
       "Market-Share-Data-on-HSI-Futures?sc_lang=en")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124",
      "Accept-Language": "en-US,en;q=0.9"}
TABLES = {
    "long_oi": "Top 10 Exchange Participants' Long Open Interest (Contracts, End-period)",
    "short_oi": "Top 10 Exchange Participants' Short Open Interest (Contracts, End-period)",
    "ls_turnover": "Top 10 Exchange Participants' Long and Short Turnover (Contracts)",
    "long_turnover": "Top 10 Exchange Participants' Long Turnover (Contracts)",
}


def to_text(html: str) -> str:
    t = re.sub(r"(?is)<script.*?</script>", " ", html)
    t = re.sub(r"(?is)<style.*?</style>", " ", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = t.replace("&nbsp;", " ").replace("&#39;", "'").replace("&amp;", "&")
    return re.sub(r"\s+", " ", t)


def parse(html: str) -> dict:
    body = to_text(html)
    weeks = re.findall(r"Week\s+([A-Z][a-z]{2}\s+\d{1,2}\s+\d{4})\s*-\s*([A-Z][a-z]{2}\s+\d{1,2}\s+\d{4})", body)
    out = {"weeks": [f"{a} → {b}" for a, b in weeks], "tables": {}, "as_of_utc":
           datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for key, title in TABLES.items():
        i = body.find(title)
        if i < 0:
            out["tables"][key] = None      # 明確記缺，唔准默默跳過
            continue
        seg = body[i + len(title): i + len(title) + 1400]
        # 有序掃描：帶千分位嘅先係「張數」，帶 % 嘅先係「占比」。
        # ⚠️ 千萬唔好寫成 (\d[\d,]*)|(\d+\.\d+)% —— 呢樣會把 "89.50%" 先配走 "89" 做整數，
        #    後果係占比欄全部移位（2026-11-25 實測踩過）。
        toks = []
        for m in re.finditer(r"(?P<int>\d{1,3}(?:,\d{3})+)|(?P<pct>\d{1,3}(?:\.\d{1,2})?)%", seg):
            if m.group("int"):
                toks.append(("int", int(m.group("int").replace(",", ""))))
            else:
                toks.append(("pct", float(m.group("pct"))))
        ints = [v for k, v in toks if k == "int"]
        pcts = [v for k, v in toks if k == "pct"]
        rec = {"total": ints[:2], "pct_of_market": pcts[:2], "participants": {},
               "n_int_tokens": len(ints), "n_pct_tokens": len(pcts)}
        p = pcts[2:22]
        for k in range(10):
            if 2 * k + 1 < len(p):
                rec["participants"][f"Participant {k + 1}"] = [p[2 * k], p[2 * k + 1]]
        if len(pcts) < 22:
            rec["parse_warning"] = f"占比 token 只有 {len(pcts)} 個（預期 ≥22）→ 表格可能改咗結構"
        out["tables"][key] = rec
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    try:
        r = requests.get(URL, headers=UA, timeout=60)
    except Exception as e:  # noqa: BLE001
        print(f"❌ 連線失敗 {type(e).__name__}: {str(e)[:80]}")
        print("   本機對 hkex.com.hk 會遇 SSL/代理干預 → 喺乾淨網絡（CI runner）重試先至判得到。")
        return 2
    if r.status_code != 200:
        print(f"❌ http={r.status_code}")
        return 2
    d = parse(r.text)
    if not d["weeks"]:
        print("❌ 拆唔到週標籤 → HKEX 可能改咗頁面結構。要重新用菜单發現路徑（見技能第二節）。")
        return 1
    f = OUT / "participant_oi.json"
    hist = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    for wk in d["weeks"]:
        hist[wk] = d          # 同一週重跑會覆蓋，唔會重複累積
    f.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"週期：{d['weeks']}")
    for key, rec in d["tables"].items():
        if rec is None:
            print(f"  {key}: ❌ 呢度冇呢張表（結構改咗？）")
            continue
        if rec.get("parse_warning"):
            print(f"  ⚠️ {key}: {rec['parse_warning']}")
        if len(rec["total"]) < 2 or len(rec["pct_of_market"]) < 2:
            print(f"  {key}: ❌ 拆唔齊（int token {rec['n_int_tokens']}、pct token {rec['n_pct_tokens']}）→ 唔出結論")
            continue
        print(f"\n  【{key}】合計 {rec['total'][0]:,} → {rec['total'][1]:,} 張"
              f"（{(rec['total'][1] - rec['total'][0]) / max(1, rec['total'][0]) * 100:+.1f}%）"
              f"｜佔市場 OI {rec['pct_of_market'][0]}% → {rec['pct_of_market'][1]}%")
        moves = []
        for p, (w0, w1) in rec["participants"].items():
            moves.append((w1 - w0, p, w0, w1))
        moves.sort()
        for dd, p, w0, w1 in moves:
            tag = "減倉" if dd < 0 else "加倉"
            print(f"      {p:15s} {w0:>6.2f}% → {w1:>6.2f}%  {dd:+6.2f}pp  {tag}")
    print(f"\n已寫 {f.relative_to(ROOT)}（累計 {len(hist)} 個週期）。")
    print("⚠️ 參與者匿名、每週、只恒指期貨。要接成連續序列要每週跑一次（頁面只俾最新兩週）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
