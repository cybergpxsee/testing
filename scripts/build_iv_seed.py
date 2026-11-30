# -*- coding: utf-8 -*-
"""由已落檔嘅 HKEX RP006（`options_data/hkex_bt/`）產生**精簡 IV 歷史種子**。

點解要種子：每日簡報只補最近 3 日 RP006（每檔 ~3MB），冇辦法逐日落 2 年。
但回測嗰陣已經落咗 2024-01 → 2026-11 嘅**每週**檔（172 個）。呢度把佢哋壓成
一份細 JSON（每底層每日一行：ATM IV／Skew／參考價／系列數），commit 入 repo，
簡報就可以算「IV 喺過去 2.9 年嘅分位」而唔使再落幾百個 zip。

用法：python scripts/build_iv_seed.py [--src options_data/hkex_bt] [--out backtest_data/hkex_iv_weekly.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from briefing import hkexdata  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
UNDERLYINGS = ("HSI", "PHS", "MHI", "TCH", "ALB")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(ROOT / "options_data" / "hkex_bt"))
    ap.add_argument("--out", default=str(ROOT / "backtest_data" / "hkex_iv_weekly.json"))
    a = ap.parse_args()

    src = Path(a.src)
    days = []
    for f in sorted(src.glob("RP006_*.json")):
        try:
            days.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception as e:  # noqa: BLE001
            print(f"跳過 {f.name}：{type(e).__name__}")
    if not days:
        print(f"源無檔：{src}")
        return 1
    days.sort(key=lambda d: d.get("date") or "")

    surf = hkexdata.iv_surface(days, UNDERLYINGS)
    out = {"source": "HKEX RP006（每週取樣，回測落檔壓成精簡序列）",
           "built_at": days[-1].get("date"),
           "n_files": len(days),
           "warnings": surf.get("warnings", []),
           "series": {}}
    for u, rec in (surf.get("by_underlying") or {}).items():
        rows = [{k: s.get(k) for k in ("date", "n", "ref", "atm", "skew", "skew_basis", "cp_known")}
                for s in rec.get("series", []) if s.get("atm")]
        if rows:
            out["series"][u] = {"ref_src": rec.get("ref_src"), "points": rows}
    p = Path(a.out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"寫入 {p}（{p.stat().st_size/1024:.0f} KB）")
    for u, rec in out["series"].items():
        pts = rec["points"]
        ivs = [x["atm"] for x in pts]
        print(f"  {u}: {len(pts)} 點  {pts[0]['date']} → {pts[-1]['date']}  "
              f"ATM IV {min(ivs):.1f}–{max(ivs):.1f}%  最新 {ivs[-1]:.2f}%")
    for w in out["warnings"]:
        print(f"  ⚠️ {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
