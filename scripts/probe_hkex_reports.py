# -*- coding: utf-8 -*-
"""HKEX 官方衍生品報告（期權/期貨 OI）探測器。

點解要呢個：用戶提議用 `hkex-tools` 解析港交所日報。實測（2026-11-25）：
  · `hkex-tools` 0.0.1 喺 PyPI 存在，但 **裝唔落**：依賴一個唔存在嘅包 `datatime`（datetime 打錯）。
    用 --no-deps 裝到之後睇源碼：佢**唔抓數**，只解析你自己落返嚟嘅定寬文字報告
    （檔名前綴 `hsif`／`hhif`／`dqe`），而且 `open_file()` 冇 self 參數卻引用 self → 一叫就 NameError。
    → 所以 hkex-tools 唔係解法，最多係「落咗檔之後嘅解析器」，而且本身壞咗。
  · `openhkex` 0.1.0 喺 PyPI 有列，但本機 pip 俾代理/SSL 干預裝唔到 → 要線上再試。
  · 我直接猜嘅 HKEX URL 全部 404（網站重構過）。所以呢個探測器改用 **sitemap / robots 發現路徑**，
    唔再靠猜。

線上跑：`python scripts/probe_hkex_reports.py`
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

import requests

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}
S = requests.Session()
S.headers.update(UA)


def row(name: str, ok: bool, detail: str) -> None:
    print(f"{'✅ 可用  ' if ok else '❌ 唔可用'}  {name:52s} {detail}")


def get(u: str, timeout: int = 30, stream_head: bool = False):
    try:
        r = S.get(u, timeout=timeout, allow_redirects=True,
                  stream=stream_head)
        return r
    except Exception as e:  # noqa: BLE001
        print(f"    ERR {u[:70]} → {type(e).__name__}: {str(e)[:60]}")
        return None


def discover_via_sitemap() -> list[str]:
    """用 robots.txt / sitemap 搵而家真正嘅路徑，唔好再猜 URL。"""
    cands: list[str] = []
    r = get("https://www.hkex.com.hk/robots.txt", 20)
    if r is not None and r.status_code == 200:
        sm = re.findall(r"(?i)sitemap[^\s]*", r.text)
        print(f"  robots.txt OK，列咗 {len(sm)} 個 sitemap 引用：{sm[:6]}")
        maps = re.findall(r"(?i)^Sitemap:\s*(\S+)", r.text, re.M) or []
        for m in maps[:4]:
            rs = get(m, 30)
            if rs is None or rs.status_code != 200:
                continue
            urls = re.findall(r"<loc>([^<]+)</loc>", rs.text)
            print(f"  {m} → {len(urls)} 個 URL")
            for u in urls:
                if re.search(r"(?i)(option|derivativ|statistic|open-?interest|market-data)", u):
                    cands.append(u)
    else:
        print("  robots.txt 攞唔到")
    # 主站頁面都掃一次
    for page in ("https://www.hkex.com.hk/?sc_lang=en",
                 "https://www.hkex.com.hk/eng/market/data/statistics?sc_lang=en"):
        r = get(page, 30)
        if r is None or r.status_code != 200:
            continue
        links = set(re.findall(r'href="([^"]*(?:statistic|derivativ|option|market-data)[^"]*)"', r.text, re.I))
        print(f"  {page[:52]} → 搵到 {len(links)} 個相關連結")
        cands += [l if l.startswith("http") else "https://www.hkex.com.hk" + l for l in links]
    seen, out = set(), []
    for c in cands:
        c = c.split("?")[0] if "sc_lang" not in c else c
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out[:40]


def try_report_files() -> None:
    """HKEX 日報/統計檔常見命名同路徑（包括 hkex-tools 期望嘅 hsif/hhif/dqe）。"""
    paths = [
        "/eng/market/data/statistics/derivatives/options/openinterest.htm",
        "/eng/market/data/statistics/derivatives/options/openinterestandvolume.htm",
        "/hkexwidget/data/getOptionOpenInterest?symbol=HSI",
        "/gateway/DerivativesMarket/v1/options/open-interest?underlying=HSI",
        "/-/media/HKEX-Market/Market-Data/Statistics/Consolidated-Reports/Daily-Quotations/Derivatives/hsif.txt",
        "/-/media/HKEX-Market/Services/Market-Data/Reports/hsif.txt",
        "/eng/market/data/derivatives/options/statistics",
        "/Market-Data/Market-Statistics/Derivatives-Market-Statistics",
    ]
    for p in paths:
        r = get("https://www.hkex.com.hk" + p, 25, stream_head=True)
        if r is None:
            row(f"HKEX {p[:48]}", False, "連線失敗")
            continue
        ct = r.headers.get("content-type", "")
        ok = r.status_code == 200 and ("json" in ct or "text" in ct or "excel" in ct or "csv" in ct)
        row(f"HKEX {p[:48]}", ok, f"http={r.status_code} {ct[:30]}")
        time.sleep(0.8)


def try_pypi_pkgs() -> None:
    """線上再試 PyPI 包（本機俾代理/SSL 干預）。重點唔係包本身，係**抽出佢用開嘅 HKEX API 端點**
    再逐個直測——呢個先至係 hkex-filing-scraper 「直接打未公開 JSON API」思路嘅可用產出。"""
    import subprocess

    pkgs = ("openhkex", "hkex-tools", "hkex-filing-scraper", "hkexscraper")
    for pkg in pkgs:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", pkg],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
        out = (r.stdout or "") + (r.stderr or "")
        ok = "Successfully installed" in out or "already satisfied" in out
        row(f"pip install {pkg}", ok, out.strip().splitlines()[-1][:90] if out.strip() else "")

    print("\n  【3b】從已裝包抽出 HKEX API 端點，再逐個直測")
    import glob
    import inspect
    import site

    roots = [site.getsitepackages()[0]] if site.getsitepackages() else []
    needles = ("hkex", "filing", "scraper", "open_hkex", "openhkex")
    pyfiles: list[str] = []
    for rt in roots:
        for pkg in ("hkex_scraper", "hkexfiling", "hkex_filing_scraper", "openhkex", "hkex"):
            pyfiles += glob.glob(os.path.join(rt, pkg, "**", "*.py"), recursive=True)
            pyfiles += glob.glob(os.path.join(rt, pkg + "*.py"))
    urls: set[str] = set()
    for f in pyfiles:
        try:
            txt = open(f, encoding="utf-8", errors="replace").read()
        except Exception:  # noqa: BLE001
            continue
        for u in re.findall(r"https?://[A-Za-z0-9._/\-?=&%{}]+", txt):
            if "hkex" in u.lower():
                urls.add(u)
    if not pyfiles:
        print("    （冇裝到任何 HKEX 包 → 抽唔到端點）")
    elif not urls:
        print(f"    裝到 {len(pyfiles)} 個 .py 但抽唔到 HKEX URL")
    else:
        print(f"    抽到 {len(urls)} 個 HKEX URL（首 25）：")
        for u in sorted(urls)[:25]:
            print("     ", u[:120])
        # 將含 api/gateway/json/data 嘅端點實際打一次
        cand = [u for u in urls if re.search(r"(?i)(api|gateway|json|query|data|search)", u)][:12]
        print(f"\n    直測其中 {len(cand)} 個 API 型端點：")
        for u in cand:
            u2 = re.sub(r"\{[^}]*\}", "", u).rstrip("?&=")
            r = get(u2, 25, stream_head=True)
            if r is None:
                row(f"API {u2[:56]}", False, "連線失敗")
                continue
            ct = r.headers.get("content-type", "")
            row(f"API {u2[:56]}", r.status_code == 200, f"http={r.status_code} {ct[:28]}")
            time.sleep(0.6)


def main() -> int:
    print("=" * 104)
    print("HKEX 官方衍生品報告（期權/期貨 OI）探測")
    print("=" * 104)
    print("\n【1】用 robots.txt / sitemap 發現真正路徑")
    cands = discover_via_sitemap()
    print(f"\n  候選路徑 {len(cands)} 個（首 20）：")
    for c in cands[:20]:
        print("   ", c[:120])

    print("\n【2】試已知/推測嘅報告檔案路徑")
    try_report_files()

    print("\n【3】線上再試 PyPI 包")
    try_pypi_pkgs()

    print("\n【4】已知事實（本機實測，唔使重測）")
    print("  · hkex-tools 0.0.1：PyPI 依賴 `datatime`（唔存在）→ 正常 pip install 直接失敗。")
    print("    --no-deps 裝到後睇源碼：佢唔抓數，只解析你落返嚟嘅定寬文字報告（hsif/hhif/dqe），")
    print("    而且 open_file() 冇 self 參數卻引用 self → 叫就 NameError。唔係解法。")
    print("  · Yahoo 期權 OI 唔可靠：同合約直比 AV 2026-11-20 → BABA261218P00050000 AV OI 8,030 vs Yahoo 0；")
    print("    P00055000 AV 4,221 vs Yahoo 0。Yahoo 全鏈只有 5% 合約有非零 OI。")
    print("\n【5】如果 1–3 全部 ❌：HKEX 期權 OI 得返兩條路")
    print("  · 券商 API（富途 futu-api / 老虎 TigerOpenAPI / IB ib_insync）→ 要帳戶 token")
    print("  · HKEX Market Data Services（付费，官方按行使價 OI 日序列）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
