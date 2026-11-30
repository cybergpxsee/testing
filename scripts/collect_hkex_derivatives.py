# -*- coding: utf-8 -*-
"""HKEX 免費官方衍生品檔採集器（2026-11-25 實測打通）。

發現（全部實測，唔係推測）：
  · 每日檔：`https://www.hkex.com.hk/eng/market/rm/rm_dcrm/riskdata/srprices/RP006_YYMMDD.zip`
    內含 4 個 .raw：`_f`（期貨＋指數期權，HKCC 清算）、`_o`（個股期權，SEOCH 清算），
    各有 `-final` 版本。2026-11-24 嗰份：`_f` 14,100 行、`_o` 96,832 行（9.1 MB）。
  · 覆蓋產品（_f）：HSI 恒指期貨與期權 2,092 行、PSE1 恒指期貨期權 1,922、MHI 小恒指 864、
    WK1 週度恒指期權 469、HHI/PSE2 HSCEI、PSE3/HSTECH、RMB、MSCI、STOCK 期貨
  · 覆蓋產品（_o）：SOM 個股期權 72,348、SOM2 18,807、WSO 週度個股期權 2,972、WSO2 2,700
    → **騰訊 TCH 1,171 行、阿里 ALB 1,203 行**
  · 欄位（11 個）：record type, 合約代碼, 產品碼, 產品說明, 底層碼, 底層說明, 貨幣,
    上期結算價, 本期結算價, 變動, **隱含波動率**
    → 官方頁寫明：「contains day-end settlement price and **implied volatility** of each series」
    → **呢個檔冇 OI**。要 per-strike 持倉量只能付费或用券商 API。
  · 可追溯深度（HEAD 探測）：2026-11-24 ✅、2026-10-01 ✅、2026-07-01 ✅、2026-01-02 ✅、
    2025-10-02 ✅、2024-01-02 ✅；2023-01-04 ❌404 → 大約 2024 年起（要逐月確認起點）
  · 合約代碼格式：`<底層碼><行使價><類型字母><到期碼>`，例如 `PHS17800F9`、`TCH185.00K6`、`ALB32.00K6`
    類型字母觀察到 K/L/X/F/R 等多個；官方「File Format」規格檔俾 JS 擋住攞唔到
    → 本腳本用**內在價值擬合**推 call/put，並在輸出標明 `cp_basis="推導（非官方規格）"`。
      擬合唔到就留 None，唔准硬分類。

另有一條**大戶持倉**路（真正 OI，但只到參與者層級、每週）：
  `https://www.hkex.com.hk/Market-Data/Statistics/Derivatives-Market/Market-Share-Data-on-HSI-Futures`
  頁面伺服器端渲染，含「Top 10 Exchange Participants' Long Open Interest (Contracts, End-period)」
  同 Short OI、% of Market OI、逐參與者占比。2026-11-16→11-20 兩週：Top10 長倉 129,739→154,264 張、
  佔市場 89.50%→90.40%；Participant 1 長倉 20.65%→26.98%（大幅加倉）、Participant 10 5.34%→3.03%。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "options_data" / "hkex"
BASE = "https://www.hkex.com.hk/eng/market/rm/rm_dcrm/riskdata/srprices/RP006_{}.zip"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124",
      "Accept-Language": "en-US,en;q=0.9"}
CODE_RE = re.compile(r"^(?P<u>[A-Z0-9]+?)(?P<strike>\d+(?:\.\d+)?)(?P<cp>[A-Z])(?P<exp>\d)$")


def fetch_day(key: str, sess: requests.Session) -> dict | None:
    u = BASE.format(key)
    try:
        r = sess.get(u, timeout=90)
    except Exception as e:  # noqa: BLE001
        print(f"    {key} 連線失敗 {type(e).__name__}")
        return None
    if r.status_code != 200 or len(r.content) < 2000:
        print(f"    {key} http={r.status_code} bytes={len(r.content)} → 冇檔（非交易日或未保留）")
        return None
    try:
        z = zipfile.ZipFile(io.BytesIO(r.content))
    except Exception as e:  # noqa: BLE001
        print(f"    {key} 解壓失敗 {type(e).__name__}")
        return None
    out = {"zip_bytes": len(r.content), "files": {}}
    for n in z.namelist():
        txt = z.read(n).decode("utf-8", "replace").splitlines()
        out["files"][n] = txt
    return out


def parse_rows(files: dict, spot: dict) -> list[dict]:
    """解析 .raw 行。spot = {底層碼: 現貨/期貨結算價}，用嚟推 call/put（內在價值擬合）。"""
    rows = []
    for fname, lines in files.items():
        if not lines:
            continue
        kind = "futures_index" if "_f" in fname else "stock_options"
        for ln in lines[1:]:
            a = next(csv.reader([ln]))
            if len(a) < 11:
                continue
            code, prod, pdesc, ucode, udesc, ccy = a[1], a[2], a[3], a[4], a[5], a[6]
            try:
                prev_s, cur_s, chg = float(a[7]), float(a[8]), float(a[9])
            except ValueError:
                continue
            iv = None
            if a[10].strip():
                try:
                    iv = float(a[10])
                except ValueError:
                    iv = None
            rec = {"file_kind": kind, "code": code, "product": prod, "product_desc": pdesc,
                   "underlying": ucode, "underlying_desc": udesc, "currency": ccy,
                   "prev_settle": prev_s, "settle": cur_s, "change": chg, "iv": iv}
            m = CODE_RE.match(code)
            if m and not code.endswith("SP"):
                rec["strike"] = float(m.group("strike"))
                rec["exp_code"] = m.group("exp")
                rec["cp_letter"] = m.group("cp")
                ref = spot.get(ucode)
                if ref and iv is not None:
                    # 內在價值擬合：邊個假設嘅「溢價 − 內在價值」較細（且非負太多）就判邊個
                    intr_c = max(0.0, ref - rec["strike"])
                    intr_p = max(0.0, rec["strike"] - ref)
                    ec, ep = abs(cur_s - intr_c), abs(cur_s - intr_p)
                    if abs(ec - ep) > 1e-9:
                        rec["cp"] = "call" if ec < ep else "put"
                        rec["cp_basis"] = "推導（內在價值擬合，非官方規格）"
                    else:
                        rec["cp"] = None      # 平手 → 唔准硬分類
                        rec["cp_basis"] = "推導失敗（兩側擬合同）"
                else:
                    rec["cp"] = None
                    rec["cp_basis"] = "冇參考價，無法推導"
            rows.append(rec)
    return rows


def spot_map(files: dict) -> dict:
    """SP 行俾底層現貨/期貨結算價，做內在價值擬合嘅參考。"""
    m = {}
    for lines in files.values():
        for ln in lines[1:]:
            a = next(csv.reader([ln]))
            if len(a) >= 9 and a[1].endswith("SP"):
                try:
                    m[a[4]] = float(a[8])
                except ValueError:
                    pass
    return m


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3, help="由最後一日往前數幾多日（跳過非交易日）")
    ap.add_argument("--end", default="", help="結束日 YYYY-MM-DD，默認今日")
    ap.add_argument("--underlyings", default="HSI,PHS,TCH,ALB,MHI", help="只保留呢啲底層碼（省體積）")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    sess = requests.Session()
    sess.headers.update(UA)
    end = date.fromisoformat(a.end) if a.end else date.today()
    keep = {x.strip().upper() for x in a.underlyings.split(",") if x.strip()}
    got = 0
    for i in range(a.days + 4):          # 多掃幾日避開非交易日
        d = end - timedelta(days=i)
        key = d.strftime("%y%m%d")
        f = OUT / f"RP006_{key}.json"
        if f.exists():
            print(f"  {d} 已存在，跳過")
            got += 1
            continue
        data = fetch_day(key, sess)
        if not data:
            continue
        files = {n: v for n, v in data["files"].items() if "-final" in n} or data["files"]
        sp = spot_map(files)
        rows = [r for r in parse_rows(files, sp) if r["underlying"] in keep]
        f.write_text(json.dumps({"date": d.isoformat(), "zip_bytes": data["zip_bytes"],
                                 "spot_ref": sp, "n_rows": len(rows), "rows": rows},
                                ensure_ascii=False), encoding="utf-8")
        opts = [r for r in rows if r.get("strike")]
        cp_ok = sum(1 for r in opts if r.get("cp"))
        print(f"  {d} ✅ zip {data['zip_bytes']:,}B → 保留 {len(rows):,} 行（期權系列 {len(opts):,}，"
              f"可推 call/put {cp_ok:,}）→ {f.name}")
        for u in sorted(keep):
            sub = [r for r in opts if r["underlying"] == u]
            if sub:
                ivs = sorted(x["iv"] for x in sub if x.get("iv"))
                print(f"      {u:5s} 系列 {len(sub):>5,}  結算價中位 {sorted(x['settle'] for x in sub)[len(sub)//2]:>9,.2f}"
                      f"  IV 中位 {ivs[len(ivs)//2] if ivs else float('nan'):>6.2f}")
        got += 1
        if got >= a.days:
            break
        time.sleep(1.5)
    print(f"\n完成 {got} 日。⚠️ 呢啲檔俾嘅係**每行使價結算價＋IV**，唔係 OI；"
          "call/put 係推導口径，輸出已標 cp_basis。")
    return 0 if got else 1


if __name__ == "__main__":
    sys.exit(main())
