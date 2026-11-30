# -*- coding: utf-8 -*-
"""由 HKEX RP006 檔算期權隱含波動率面（技能 hkex-derivatives-data 路 A）。

可算嘅嘢（全部有官方欄位支撐）：
  · ATM IV：用同檔 `SP` 行嘅底層結算價搵最近行使價
  · IV smile：行使價 → IV 分佈（同行使價有多系列時取中位）
  · Skew：0.90× 參考價嘅 put 側 IV − 1.10× 參考價嘅 call 側 IV（冇 call/put 就用
    「低行使價側 − 高行使價側」退化口径，並標明）
  · 期限結構：到期碼 → ATM IV
  · 跨底層對比：恒指現貨期權(HSI)／恒指期貨期權(PHS)／小恒指(MHI)／騰訊(TCH)／阿里(ALB)
  · IV 日變化（需要 ≥2 日檔）

⚠️ 呢啲全部係**風險定價嘅描述**，唔係方向訊號。call/put 分類係推導口径（見 cp_basis），
   推唔到嘅系列唔會入 skew，只會入 smile。
"""
from __future__ import annotations

import argparse
import json
import re
import statistics as st
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "options_data" / "hkex"


def load(days: int) -> list[dict]:
    files = sorted(DATA.glob("RP006_*.json"))
    out = []
    for f in files[-days:]:
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    return out


REF_ALIAS = {"PHS": "HSI", "MHI": "HSI", "HHI": "HSI"}
# 指數期權嘅底層就係恒指期貨價（underlying desc 寫 "HANG SENG INDEX (OOF)"），
# 但 PHS/MHI 本身冇期貨行 → 用 HSI 期貨行做參考價，並在輸出標明係 alias。


def ref_of(day: dict, u: str) -> tuple[float | None, str]:
    """參考價優先級：SP 行（個股）→ 同期貨行（指數）→ 別名底層嘅期貨行。"""
    sp = (day.get("spot_ref") or {}).get(u)
    if sp:
        return sp, "SP 行"
    fut = [r for r in day["rows"] if r["underlying"] == u and not r.get("strike")
           and not r["code"].endswith("SP")]
    if fut:
        near = [r for r in fut if re.search(r"X\d$", r["code"])]   # HKEX 慣例 X=近月
        pick = (near or fut)[0]
        return pick["settle"], f"期貨行 {pick['code']}"
    alt = REF_ALIAS.get(u)
    if alt:
        v, how = ref_of(day, alt)
        if v:
            return v, f"別名 {alt}（{how}）"
    return None, "搵唔到參考價"


def atm_iv(rows: list[dict], ref: float | None) -> tuple[float | None, float | None]:
    if not ref:
        return None, None
    cand = [(abs(r["strike"] - ref), r["iv"]) for r in rows if r.get("strike") and r.get("iv")]
    if not cand:
        return None, None
    d, iv = min(cand, key=lambda x: x[0])
    return iv, ref + d if d else ref


def skew(rows: list[dict], ref: float | None) -> tuple[float | None, str]:
    """有 call/put 就用標準 0.9/1.1 口径；冇就退化做低/高行使價側，並標明。"""
    if not ref:
        return None, "冇參考價"
    cp_rows = [r for r in rows if r.get("cp") and r.get("iv") and r.get("strike")]
    if cp_rows:
        p = [r["iv"] for r in cp_rows if r["cp"] == "put" and abs(r["strike"] / ref - 0.90) <= 0.08]
        c = [r["iv"] for r in cp_rows if r["cp"] == "call" and abs(r["strike"] / ref - 1.10) <= 0.08]
        if p and c:
            return round(st.median(p) - st.median(c), 2), f"標準口径（put {len(p)}／call {len(c)} 系列）"
    lo = [r["iv"] for r in rows if r.get("iv") and r.get("strike") and r["strike"] <= 0.90 * ref]
    hi = [r["iv"] for r in rows if r.get("iv") and r.get("strike") and r["strike"] >= 1.10 * ref]
    if lo and hi:
        return round(st.median(lo) - st.median(hi), 2), f"退化口径（低側 {len(lo)}／高側 {len(hi)}，未分 call/put）"
    return None, "系列不足"


def smile(rows: list[dict], ref: float | None, nb: int = 6) -> list[tuple[str, float]]:
    if not ref:
        return []
    pts = [(r["strike"], r["iv"]) for r in rows if r.get("strike") and r.get("iv")]
    if not pts:
        return []
    lo, hi = min(p[0] for p in pts), max(p[0] for p in pts)
    step = (hi - lo) / nb
    out = []
    for i in range(nb):
        a, b = lo + i * step, lo + (i + 1) * step
        v = [iv for s, iv in pts if a <= s < b]
        if v:
            out.append((f"{a:,.0f}–{b:,.0f}", round(st.median(v), 2)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10, help="讀最近幾日檔")
    ap.add_argument("--underlyings", default="HSI,PHS,MHI,TCH,ALB")
    a = ap.parse_args()
    days = load(a.days)
    if not days:
        print(f"❌ {DATA} 冇 RP006_*.json → 先跑 scripts/collect_hkex_derivatives.py")
        return 2
    keep = {x.strip().upper() for x in a.underlyings.split(",") if x.strip()}
    print(f"讀 {len(days)} 日檔：{days[0]['date']} → {days[-1]['date']}")
    print("⚠️ 以下全部係風險定價描述，唔係方向訊號。\n")

    for u in sorted(keep):
        series = []
        for d in days:
            rows = [r for r in d["rows"] if r["underlying"] == u and r.get("strike")]
            if not rows:
                continue
            ref, ref_src = ref_of(d, u)
            iv, k = atm_iv(rows, ref)
            sk, basis = skew(rows, ref)
            series.append({"date": d["date"], "n": len(rows), "ref": ref, "ref_src": ref_src, "atm": iv,
                           "atm_strike": k, "skew": sk, "skew_basis": basis,
                           "smile": smile(rows, ref),
                           "cp_known": sum(1 for r in rows if r.get("cp"))})
        if not series:
            print(f"--- {u}: 冇系列 ---")
            continue
        last = series[-1]
        print(f"--- {u}（{last['n']:,} 系列，可推 call/put {last['cp_known']:,}）---")
        print(f"    參考價 {last['ref']}（{last['ref_src']}）  ATM IV {last['atm']}%（行使價 {last['atm_strike']}）")
        print(f"    Skew {last['skew']} 點｜口径：{last['skew_basis']}")
        print("    Smile：" + "  ".join(f"{b} → {v}%" for b, v in last["smile"]))
        if len(series) >= 2:
            ivs = [s["atm"] for s in series if s["atm"]]
            if len(ivs) >= 2:
                print(f"    ATM IV 序列：{' → '.join(f'{x:.1f}' for x in ivs)}"
                      f"   變化 {ivs[-1] - ivs[0]:+.2f} 點")
        print()

    print("跨底層對比（最新日）：")
    print("| 底層 | 系列數 | 參考價（來源） | ATM IV | Skew | Skew 口径 |")
    print("|---|---|---|---|---|---|")
    refs = {}
    for u in sorted(keep):
        for d in days[::-1]:
            rows = [r for r in d["rows"] if r["underlying"] == u and r.get("strike")]
            if not rows:
                continue
            ref, ref_src = ref_of(d, u)
            iv, _ = atm_iv(rows, ref)
            sk, basis = skew(rows, ref)
            refs[u] = ref
            print(f"| {u} | {len(rows):,} | {ref}（{ref_src}） | {iv}% | {sk} | {basis} |")
            break
    # 互證：同一指數嘅期貨參考價應該貼近。差太遠即係月碼/產品理解錯，唔好繼續用。
    idx = {u: v for u, v in refs.items() if u in ("HSI", "PHS", "MHI", "HHI") and v}
    if len(idx) >= 2:
        hi, lo = max(idx.values()), min(idx.values())
        gap = (hi - lo) / lo * 100
        if gap > 0.5:
            print(f"\n⚠️ **指數參考價互證失敗**：{idx} 最大差 {gap:.2f}%"
                  f"（{hi:,.0f} vs {lo:,.0f}）。同一指數嘅期貨唔應該差咁多 → "
                  "好可能係月碼解讀錯（`X` 唔一定係近月）或該產品結算於不同合約。"
                  "\n   呢個底層嘅 ATM IV／Skew 要標「口径可疑」，唔准入簡報結論。")
    print("\n⚠️ call/put 分類係內在價值擬合推導（官方 File Format 規格未攞到）；"
          "推唔到嘅系列只入 smile、唔入 skew。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
