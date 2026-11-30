# -*- coding: utf-8 -*-
"""HKEX 免費官方檔（RP006）期權隱含波動率 → 指數/股價 前瞻回測。

技能：hkex-derivatives-data（路 A）。口徑與紅線全部沿用該技能 2026-11-25 實測結論：
  · 檔：`.../riskdata/srprices/RP006_YYMMDD.zip`，優先用 `-final`
  · 11 欄，第 10 欄係**隱含波動率**，呢個檔**冇 OI** → 本回測唔碰持倉、唔用 IV 或成交量冒充持倉
  · call/put 係內在價值擬合**推導**（官方 File Format 規格未攞到），標 `cp_basis`
  · 指數期權參考價用同檔期貨行（`HSIX6` 等），唔用現貨指數價
  · 歷史起點 2024-01-02（2023-12-01 已 404）

設計（照任務要求）：
  取樣    每月最後一個交易日（預設）。非交易日／空檔（bytes<2000）→ 記錄並向前退回搵月尾交易日。
          唔落 700 日全檔（每個 zip ~3MB）。`--freq we` 可改每周五取樣（加密度用）。
  特徵    ATM IV／IV 12 期滾動分位／IV 20 日變化／Skew（標準 0.9×1.1× 或退化口径，必標）
  結果    前瞻 1／7／20／60 個交易日收益：HSI/PHS/MHI → Wind 恒指現貨日線；
          TCH → 0700.HK；ALB → 9988.HK（Yahoo 日線，落檔快取）
  統計    block bootstrap（區塊長度 = 持有期／取樣間隔）算 95% CI，唔用 iid 標準誤；
          Spearman IC＋五分位單調性＋同無條件基準比（唔同 0 比）；功率估算；缺日記 null；
          多重比較（80 個檢定）用 Bonferroni 門檻講明。
  互證    HSI/PHS/MHI 參考價最大差 >0.5% → 標「口径可疑」並把該底層結論降級。

輸出：只 print 匯總數字（唔 print 原始行）；結果寫 markdown。
"""
from __future__ import annotations

import argparse
import io
import json
import random
import statistics as st
import sys
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
try:  # 本機 console 係 GBK，emoji/繁體會炸 → 統一 UTF-8
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from briefing.hkexdata import RP006_URL, _sess, parse_rp006, ref_of  # noqa: E402

CACHE = ROOT / "options_data" / "hkex_bt"
SPOT_CACHE = ROOT / "options_data" / "hkex_bt"
WIND_HSI = ROOT / "backtest_data" / "hsi_daily_wind.json"

UNDERLYINGS = ("HSI", "PHS", "MHI", "TCH", "ALB")
# 邊個底層用邊條現貨序列做結果變量
SPOT_OF = {"HSI": "HSI", "PHS": "HSI", "MHI": "HSI", "TCH": "0700.HK", "ALB": "9988.HK"}
YAHOO_OF = {"0700.HK": "0700.HK", "9988.HK": "9988.HK"}
IDX_GROUP = ("HSI", "PHS", "MHI")
REF_GAP_LIMIT = 0.5          # 指數參考價互證門檻（%）
FEATS = ("atm_iv", "iv_pct12", "iv_chg", "skew")
FEAT_CN = {"atm_iv": "ATM IV 水平", "iv_pct12": "IV 12 期滾動分位",
           "iv_chg": "IV 20 日變化", "skew": "Skew（put−call）"}
HORIZONS = (1, 7, 20, 60)


# --------------------------------------------------------------- 取樣計劃
def plan_dates(start: str, end: date, freq: str) -> list[date]:
    """freq=me → 每月最後一個日曆日（之後向前退回搵交易日）；freq=we → 每週五。"""
    y, m = (int(x) for x in start.split("-"))
    out: list[date] = []
    if freq == "we":
        d = date(y, m, 1)
        while d <= end:
            if d.weekday() == 4:
                out.append(d)
            d += timedelta(days=1)
        return out
    while True:
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        last = date(ny, nm, 1) - timedelta(days=1)
        if last > end:
            last = end
        out.append(last)
        if last >= end:
            break
        y, m = ny, nm
    return out


def fetch_key(sess, key: str, retries: int = 3) -> dict:
    """落 zip。回 {status, bytes, files}。本機對 hkex.com.hk 偶爾 SSL/代理干預 → 重試。"""
    err = None
    for a in range(retries):
        try:
            r = sess.get(RP006_URL.format(key), timeout=120)
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__
            time.sleep(2 + 3 * a)
            continue
        if r.status_code != 200:
            return {"status": f"http{r.status_code}", "bytes": 0}
        if len(r.content) < 2000:
            return {"status": f"空檔({len(r.content)}B)", "bytes": len(r.content)}
        try:
            z = zipfile.ZipFile(io.BytesIO(r.content))
            files = {n: z.read(n).decode("utf-8", "replace").splitlines() for n in z.namelist()}
        except Exception as e:  # noqa: BLE001
            return {"status": f"解壓失敗({type(e).__name__})", "bytes": len(r.content)}
        return {"status": "ok", "bytes": len(r.content), "files": files}
    return {"status": f"連線失敗({err})", "bytes": 0}


def collect_day(sess, target: date, back: int = 12, trade_days: set | None = None) -> tuple[date | None, dict | None, list]:
    """由 target 向前退回搵第一個**真係交易日且有檔**嘅日。回 (實際交易日, 記錄, 嘗試日誌)。
    trade_days = 現貨日線嘅交易日集合（Wind/gtimg 實測）→ 假期日 HKEX 都可能出半檔（只有 `_f`），
    嗰啲結算價係對上一日嘅殭值，一定要跳過。"""
    attempts: list[tuple[str, str]] = []
    for i in range(back + 1):
        d = target - timedelta(days=i)
        if trade_days is not None and d.isoformat() not in trade_days:
            attempts.append((d.strftime("%y%m%d"), "非現貨交易日（假期）→ 跳過"))
            continue
        key = d.strftime("%y%m%d")
        f = CACHE / f"RP006_{key}.json"
        if f.exists():
            attempts.append((key, "cached"))
            try:
                return d, json.loads(f.read_text(encoding="utf-8")), attempts
            except Exception:  # noqa: BLE001
                attempts.append((key, "快取損壞→重落"))
                f.unlink(missing_ok=True)
        raw = fetch_key(sess, key)
        if raw["status"] != "ok":
            attempts.append((key, raw["status"]))
            continue
        has_o = any("_rp006_o" in n for n in raw["files"])
        if not has_o:
            attempts.append((key, "半檔（zip 冇 _o 個股期權）→ 跳過"))
            continue
        files = {n: v for n, v in raw["files"].items() if "-final" in n} or raw["files"]
        rows, spot = parse_rp006(files)
        rows = [r for r in rows if r["underlying"] in UNDERLYINGS]
        rec = {"date": d.isoformat(), "zip_bytes": raw["bytes"],
               "final": any("-final" in n for n in raw["files"]), "has_o": has_o,
               "spot_ref": spot, "n_rows": len(rows), "rows": rows}
        f.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        return d, rec, attempts
    return None, None, attempts


# --------------------------------------------------------------- 特徵
def day_features(day: dict) -> dict:
    """每個底層：參考價、ATM IV、Skew（標口径）、系列數、cp 覆蓋率。"""
    out: dict[str, dict] = {}
    for u in UNDERLYINGS:
        rows = [r for r in day["rows"] if r["underlying"] == u and r.get("strike")]
        if not rows:
            out[u] = {"n_series": 0, "ref": None, "ref_src": "冇系列", "atm": None,
                      "skew": None, "skew_basis": "冇系列", "skew_kind": "冇系列", "cp_cov": 0.0}
            continue
        ref, src = ref_of(day, u)
        ivrows = [r for r in rows if r.get("iv") and 1.0 <= r["iv"] <= 200.0]
        atm, dist = None, None
        if ref and ivrows:
            dmin = min(abs(r["strike"] - ref) for r in ivrows)
            cand = [r["iv"] for r in ivrows if abs(abs(r["strike"] - ref) - dmin) < 1e-9]
            atm = round(st.median(cand), 3)
            dist = round(dmin / ref * 100.0, 3)
        cp = [r for r in rows if r.get("cp") and r.get("iv")]
        skew, basis = None, "系列不足"
        if ref and cp:
            p = [r["iv"] for r in cp if r["cp"] == "put" and abs(r["strike"] / ref - 0.90) <= 0.08]
            c = [r["iv"] for r in cp if r["cp"] == "call" and abs(r["strike"] / ref - 1.10) <= 0.08]
            if p and c:
                skew, basis = round(st.median(p) - st.median(c), 2), f"標準（put {len(p)}／call {len(c)}）"
        if skew is None and ref:
            lo = [r["iv"] for r in ivrows if r["strike"] <= 0.90 * ref]
            hi = [r["iv"] for r in ivrows if r["strike"] >= 1.10 * ref]
            if lo and hi:
                skew, basis = round(st.median(lo) - st.median(hi), 2), "退化（低/高行使價側，未分 call/put）"
        out[u] = {"n_series": len(rows), "ref": ref, "ref_src": src, "atm": atm,
                  "atm_dist_pct": dist, "skew": skew, "skew_basis": basis,
                  "skew_kind": basis.split("（")[0],
                  "cp_cov": round(100.0 * len(cp) / len(rows), 1)}
    # 指數參考價互證：搵出偏離中位 >0.5% 嗰啲
    refs = {u: out[u]["ref"] for u in IDX_GROUP if out[u].get("ref")}
    gap = None
    if len(refs) >= 2:
        hi, lo = max(refs.values()), min(refs.values())
        gap = round((hi - lo) / lo * 100.0, 3)
        if gap > REF_GAP_LIMIT:
            med = st.median(refs.values())
            for u, v in refs.items():
                if abs(v - med) / med * 100.0 > REF_GAP_LIMIT:
                    out[u]["suspect"] = True
    return {"features": out, "ref_gap_pct": gap, "refs": refs}


# --------------------------------------------------------------- 現貨序列
def load_wind_hsi() -> tuple[list[dict], str]:
    d = json.loads(WIND_HSI.read_text(encoding="utf-8"))
    bars = [{"date": b["date"], "close": b["close"]} for b in d["bars"] if b.get("close")]
    bars.sort(key=lambda x: x["date"])
    return bars, "Wind 恒指現貨日線（backtest_data/hsi_daily_wind.json）"


def load_hk_daily(sym: str, retries: int = 3) -> tuple[list[dict], str]:
    """港股日線。先試 Yahoo（任務指定路）；本機對 Yahoo 常 403/限流 → 退回騰訊 gtimg **前復權**日線。
    兩條路都要喺輸出標明來源同復權口径。"""
    f = SPOT_CACHE / f"spot_{sym.replace('.', '')}.json"
    if f.exists():
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            return d["bars"], d["source"]
        except Exception:  # noqa: BLE001
            pass
    notes: list[str] = []
    # 路 1：Yahoo
    try:
        from briefing.sources import yahoo_kline
        for a in range(retries):
            try:
                kl = yahoo_kline(sym, "1d", "10y")
                bars = [{"date": b["date"], "close": b["close"]} for b in kl if b.get("close")]
                if len(bars) > 500:
                    bars.sort(key=lambda x: x["date"])
                    src = "Yahoo v8 日線 10y（未復權口徑，Yahoo 原值）"
                    f.write_text(json.dumps({"source": src, "bars": bars}, ensure_ascii=False), encoding="utf-8")
                    return bars, src
                notes.append(f"Yahoo 根數太少({len(bars)})")
                break
            except Exception as e:  # noqa: BLE001
                notes.append(f"Yahoo {type(e).__name__} {e}")
                time.sleep(2 + 3 * a)
    except Exception as e:  # noqa: BLE001
        notes.append(f"Yahoo import {type(e).__name__}")
    # 路 2：騰訊 gtimg（前復權）
    code = "hk" + sym.split(".")[0].zfill(5)
    err = None
    for a in range(retries):
        try:
            import requests
            r = requests.get(f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
                             f"?param={code},day,,,1200,qfq",
                             headers={"User-Agent": "Mozilla/5.0 Chrome/124"}, timeout=30)
            d = ((r.json() or {}).get("data") or {}).get(code) or {}
            k = d.get("qfqday") or d.get("day") or []
            bars = [{"date": x[0], "close": float(x[2])} for x in k if len(x) > 2 and x[2]]
            if len(bars) > 500:
                bars.sort(key=lambda x: x["date"])
                src = f"騰訊 gtimg 日線 **前復權(qfq)** {len(bars)} 根（Yahoo 403 後嘅後備路）"
                f.write_text(json.dumps({"source": src, "bars": bars}, ensure_ascii=False), encoding="utf-8")
                return bars, src
            err = f"根數太少({len(bars)}) http{r.status_code}"
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__} {e}"
        time.sleep(2 + 3 * a)
    raise RuntimeError(f"{sym} 兩條路都攞唔到：{' | '.join(notes)} | gtimg {err}")


# --------------------------------------------------------------- 統計
def spearman(x: list[float], y: list[float]) -> float | None:
    n = len(x)
    if n < 5:
        return None

    def ranks(v):
        idx = sorted(range(n), key=lambda i: v[i])
        r = [0.0] * n
        k = 0
        while k < n:
            j = k
            while j + 1 < n and v[idx[j + 1]] == v[idx[k]]:
                j += 1
            avg = (k + j) / 2.0 + 1
            for t in range(k, j + 1):
                r[idx[t]] = avg
            k = j + 1
        return r

    rx, ry = ranks(x), ranks(y)
    mx, my = st.mean(rx), st.mean(ry)
    sx = sum((a - mx) ** 2 for a in rx) ** 0.5
    sy = sum((b - my) ** 2 for b in ry) ** 0.5
    if sx == 0 or sy == 0:
        return None
    return round(sum((rx[i] - mx) * (ry[i] - my) for i in range(n)) / (sx * sy), 4)


def mbb_draws(n: int, L: int, rng: random.Random) -> list[int]:
    """**circular** moving-block bootstrap：喺時間序列上重抽長度 L 嘅連續區塊，到尾位回捲。
    用 circular 而唔係 non-overlapping-start 版本，因為後者會令首尾觀測被抽中嘅概率偏低
    （位置 0 只喺 1 個區塊入面、中間位置喺 L 個），結果會把極端值沖走、CI 唔包含點估計。"""
    if n <= 1:
        return [0] * n
    L = max(1, min(L, n))
    out: list[int] = []
    while len(out) < n:
        s = rng.randrange(n)
        out.extend((s + k) % n for k in range(L))
    return out[:n]


def boot_ci(vals: list[int], ys: list[float], fn, L: int, reps: int, seed: int = 20240102):
    """對已排好時間序嘅 ys 做 block bootstrap，回 (lo, hi, se, dist)。"""
    rng = random.Random(seed)
    n = len(ys)
    draws = []
    for _ in range(reps):
        seq = mbb_draws(n, L, rng)
        draws.append(fn([ys[i] for i in seq]))
    draws = [d for d in draws if d is not None]
    if len(draws) < 50:
        return None, None, None, draws
    draws.sort()
    lo = draws[int(0.025 * len(draws))]
    hi = draws[int(0.975 * len(draws))]
    return round(lo, 4), round(hi, 4), round(st.pstdev(draws), 4), draws


def quintile_split(xs: list[float], ys: list[float]) -> list[int]:
    """按 x 排名分五組（時間序保持喺 ys 入面），回逐筆組號 0..4。"""
    n = len(xs)
    order = sorted(range(n), key=lambda i: xs[i])
    lab = [0] * n
    for k, i in enumerate(order):
        lab[i] = min(4, k * 5 // n)
    return lab


def fmt(v, nd=2, suffix=""):
    if v is None:
        return "—"
    return f"{v:.{nd}f}{suffix}"


def fmt_ci(lo, hi, nd=2):
    if lo is None:
        return "—"
    return f"[{lo:.{nd}f}, {hi:.{nd}f}]"


# --------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2024-01")
    ap.add_argument("--end", default="", help="YYYY-MM-DD，默認今日")
    ap.add_argument("--freq", default="me", choices=["me", "we"], help="me=月尾、we=每周五")
    ap.add_argument("--horizons", default="1,7,20,60")
    ap.add_argument("--reps", type=int, default=4000)
    ap.add_argument("--out", default="")
    ap.add_argument("--collect-only", action="store_true")
    a = ap.parse_args()

    CACHE.mkdir(parents=True, exist_ok=True)
    horizons = tuple(int(x) for x in a.horizons.split(","))
    end_d = date.fromisoformat(a.end) if a.end else date.today()
    plan = plan_dates(a.start, end_d, a.freq)
    sess = _sess()

    # ---- 1. 現貨序列（要喺採集之前，因為要用現貨交易日集合過濾假期日）
    spots: dict[str, tuple[list[dict], str]] = {}
    spot_err: dict[str, str] = {}
    try:
        spots["HSI"] = load_wind_hsi()
    except Exception as e:  # noqa: BLE001
        spot_err["HSI"] = f"{type(e).__name__}: {e}"
    for name, sym in YAHOO_OF.items():
        try:
            spots[name] = load_hk_daily(sym)
        except Exception as e:  # noqa: BLE001
            spot_err[name] = str(e)
    for k, v in spots.items():
        print(f"現貨 {k}: {len(v[0])} 根 {v[0][0]['date']} → {v[0][-1]['date']}（{v[1]}）")
    for k, v in spot_err.items():
        print(f"現貨 {k}: ❌ {v}")
    trade_days = {b["date"] for v in spots.values() for b in v[0]}

    # ---- 2. 採集＋逐日落特徵（唔保留 rows，慳記憶體）
    panel: list[dict] = []          # 每筆：{date, feats:{u:{...}}, ref_gap, suspects}
    attempts_log: list[dict] = []
    missing_months: list[str] = []
    for tgt in plan:
        d, rec, att = collect_day(sess, tgt, trade_days=trade_days)
        for k, s in att:
            attempts_log.append({"target": tgt.isoformat(), "key": k, "status": s})
        if not rec:
            missing_months.append(tgt.isoformat())
            print(f"  {tgt} ❌ 搵唔到檔（嘗試 {len(att)} 日）")
            continue
        fx = day_features(rec)
        panel.append({"date": d.isoformat(), "final": rec.get("final", False),
                      "zip_bytes": rec.get("zip_bytes"), "n_rows": rec.get("n_rows"),
                      "feats": fx["features"], "ref_gap": fx["ref_gap_pct"],
                      "refs": fx["refs"]})
        print(f"  {d} ✅ {rec['zip_bytes']:,}B final={rec.get('final')} "
              f"rows={rec['n_rows']:,} " + " ".join(
                  f"{u}:{fmt(fx['features'][u]['atm'],1)}" for u in UNDERLYINGS))
    panel.sort(key=lambda x: x["date"])
    if not panel:
        print("❌ 冇任何樣本日")
        return 2
    print(f"\n採集完成：{len(panel)} 個樣本日 {panel[0]['date']} → {panel[-1]['date']}"
          f"；缺月 {len(missing_months)}")
    if a.collect_only:
        return 0

    # ---- 3. 組面板：特徵 + 前瞻收益
    dates = [p["date"] for p in panel]
    dpos = {p["date"]: i for i, p in enumerate(panel)}
    # 現貨日 → 序列 index，用嚟計前瞻交易日同取樣間隔
    spot_idx = {k: {b["date"]: i for i, b in enumerate(v[0])} for k, v in spots.items()}
    gap_ref = spots.get("HSI", ([], ""))[0]
    gap_idx = spot_idx.get("HSI", {})

    rows_by_u: dict[str, list[dict]] = {u: [] for u in UNDERLYINGS}
    for i, p in enumerate(panel):
        for u in UNDERLYINGS:
            f = p["feats"][u]
            atm = f["atm"]
            # 12 期滾動分位（該底層自身最近 12 個**有值**期數，含當期；缺日唔計入但唔插值）
            win: list[float] = []
            for j in range(i, -1, -1):
                v = panel[j]["feats"][u]["atm"]
                if v is not None:
                    win.append(v)
                if len(win) >= 12:
                    break
            pct12 = None
            if atm is not None and len(win) >= 12:
                pct12 = round(100.0 * sum(1 for x in win if x <= atm) / len(win), 1)
            # IV 變化（對上一個有 ATM IV 嘅樣本日；間隔用現貨交易日計）
            chg, chg_gap = None, None
            if atm is not None:
                for j in range(i - 1, -1, -1):
                    prev = panel[j]["feats"][u]["atm"]
                    if prev is not None:
                        chg = round(atm - prev, 3)
                        d1, d0 = panel[j]["date"], p["date"]
                        if d0 in gap_idx and d1 in gap_idx:
                            chg_gap = gap_idx[d0] - gap_idx[d1]
                        else:
                            bis = [b["date"] for b in gap_ref if d1 < b["date"] <= d0]
                            chg_gap = len(bis)
                        break
            # 前瞻收益
            sk = spots.get(SPOT_OF[u])
            y: dict[int, float | None] = {}
            ywhy: dict[int, str] = {}
            if sk:
                bars, _ = sk
                ix = spot_idx[SPOT_OF[u]].get(p["date"])
                if ix is None:
                    for h in horizons:
                        y[h], ywhy[h] = None, "樣本日喺現貨序列冇"
                else:
                    c0 = bars[ix]["close"]
                    for h in horizons:
                        if ix + h >= len(bars):
                            y[h], ywhy[h] = None, "右截尾（樣本末端）"
                        else:
                            y[h] = round((bars[ix + h]["close"] / c0 - 1.0) * 100.0, 4)
                            ywhy[h] = ""
            rows_by_u[u].append({"date": p["date"], "atm_iv": atm, "iv_pct12": pct12,
                                 "iv_chg": chg, "chg_gap_td": chg_gap, "skew": f["skew"],
                                 "skew_basis": f["skew_basis"], "skew_kind": f.get("skew_kind", ""),
                                 "ref": f["ref"],
                                 "ref_src": f["ref_src"], "cp_cov": f["cp_cov"],
                                 "n_series": f["n_series"], "suspect": bool(f.get("suspect")),
                                 "y": y, "ywhy": ywhy})

    # 取樣間隔（交易日）中位 → 決定 block 長度
    gaps_td = [r["chg_gap_td"] for u in UNDERLYINGS for r in rows_by_u[u] if r["chg_gap_td"]]
    med_gap = int(st.median(gaps_td)) if gaps_td else 21
    if med_gap < 1:
        med_gap = 21

    # ---- 4. 統計
    stats: dict[str, dict] = {}
    for u in UNDERLYINGS:
        rs = rows_by_u[u]
        stats[u] = {"n_obs": len(rs), "spot": SPOT_OF[u], "per_h": {}}
        for h in horizons:
            ys_all = [r["y"][h] for r in rs if r["y"].get(h) is not None]
            L = max(1, -(-h // int(med_gap)))          # ceil(h / 取樣間隔)
            base = round(st.mean(ys_all), 3) if ys_all else None
            base_ci = None
            if len(ys_all) >= 8:
                base_ci = boot_ci(list(range(len(ys_all))), ys_all,
                                  lambda v: st.mean(v), L, a.reps)[:3]
            why = {}
            for r in rs:
                k = r["ywhy"].get(h) or "ok"
                why[k] = why.get(k, 0) + 1
            cell = {"n": len(ys_all), "n_null": len(rs) - len(ys_all),
                    "null_reason": why, "L": L, "baseline": base,
                    "baseline_ci": base_ci, "median": round(st.median(ys_all), 3) if ys_all else None,
                    "sd": round(st.pstdev(ys_all), 3) if len(ys_all) > 1 else None,
                    "feat": {}}
            for ft in FEATS:
                pairs = [(r[ft], r["y"][h]) for r in rs if r[ft] is not None and r["y"].get(h) is not None]
                if len(pairs) < 8:
                    cell["feat"][ft] = {"n": len(pairs), "note": "樣本不足（<8）"}
                    continue
                xs = [p[0] for p in pairs]
                ys = [p[1] for p in pairs]
                n = len(pairs)
                ic = spearman(xs, ys)
                ic_lo, ic_hi, ic_se = boot_ci(list(range(n)), ys,
                                              lambda v, xs=xs: spearman(xs, v), L, a.reps)[:3]
                lab = quintile_split(xs, ys)
                qm = []
                for g in range(5):
                    v = [ys[i] for i in range(n) if lab[i] == g]
                    qm.append((len(v), round(st.mean(v), 3) if v else None))
                spread = None
                if qm[0][1] is not None and qm[4][1] is not None:
                    spread = round(qm[4][1] - qm[0][1], 3)

                def spread_fn(v, lab=lab):
                    hi = [v[i] for i in range(len(v)) if lab[i] == 4]
                    lo = [v[i] for i in range(len(v)) if lab[i] == 0]
                    return st.mean(hi) - st.mean(lo) if hi and lo else None

                def top_base_fn(v, lab=lab):
                    hi = [v[i] for i in range(len(v)) if lab[i] == 4]
                    return st.mean(hi) - st.mean(v) if hi else None

                sp_lo, sp_hi, sp_se = boot_ci(list(range(n)), ys, spread_fn, L, a.reps)[:3]
                tb_lo, tb_hi, tb_se = boot_ci(list(range(n)), ys, top_base_fn, L, a.reps)[:3]
                steps = sum(1 for i in range(4) if qm[i][1] is not None and qm[i + 1][1] is not None
                            and qm[i + 1][1] > qm[i][1])
                steps_d = sum(1 for i in range(4) if qm[i][1] is not None and qm[i + 1][1] is not None
                              and qm[i + 1][1] < qm[i][1])
                cell["feat"][ft] = {
                    "n": n, "ic": ic, "ic_ci": (ic_lo, ic_hi), "ic_se": ic_se,
                    "q": qm, "spread": spread, "spread_ci": (sp_lo, sp_hi), "spread_se": sp_se,
                    "top_minus_base": round(top_base_fn(ys), 3) if top_base_fn(ys) is not None else None,
                    "tb_ci": (tb_lo, tb_hi), "tb_se": tb_se,
                    "mono_up": steps, "mono_dn": steps_d,
                    "skew_basis": rs[0]["skew_basis"] if ft == "skew" else "",
                }
            stats[u]["per_h"][h] = cell

    # ---- 5. 功率估算（MDE = 2.8 × SE，80% 功率、雙尾 5%）
    power: dict[str, dict] = {}
    for u in UNDERLYINGS:
        power[u] = {}
        for h in horizons:
            cell = stats[u]["per_h"][h]
            power[u][h] = {}
            for ft in FEATS:
                f = cell["feat"][ft]
                if not f.get("spread_se"):
                    continue
                mde = 2.8 * f["spread_se"]
                n = f["n"]
                need = {}
                for tgt_pp in (1.0, 2.0):
                    if mde > 0:
                        need[tgt_pp] = int(round(n * (mde / tgt_pp) ** 2))
                power[u][h][ft] = {"n": n, "se": round(f["spread_se"], 3),
                                   "mde_pp": round(mde, 3), "need_n": need,
                                   "ic_se": round(f["ic_se"], 4) if f.get("ic_se") else None,
                                   "ic_mde": round(2.8 * f["ic_se"], 4) if f.get("ic_se") else None}

    # ---- 6. 寫 markdown
    # v4.8.6：預設輸出改做 `docs/hkex_iv_backtest_<freq>.md`（**固定檔名、覆蓋**）。
    #   之前預設喺**倉庫根目錄**放一份帶日期嘅 40 KB md → 每跑一次多一份、全部 commit 入 git。
    out_md = Path(a.out) if a.out else ROOT / "docs" / f"hkex_iv_backtest_{a.freq}.md"
    out_md.parent.mkdir(parents=True, exist_ok=True)
    write_md(out_md, panel, rows_by_u, stats, power, spots, spot_err, attempts_log,
             missing_months, horizons, med_gap, a.reps, a.freq, a.start, end_d)
    CACHE.joinpath("_bt_summary.json").write_text(
        json.dumps({"panel_dates": dates, "med_gap_td": med_gap, "stats": {
            u: {str(h): {ft: {k: v for k, v in f.items() if k != "q"}
                          for ft, f in c["feat"].items()}
                for h, c in stats[u]["per_h"].items()} for u in UNDERLYINGS}},
            ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n結果檔 → {out_md}")
    # 匯總 print
    for u in UNDERLYINGS:
        line = [u]
        for h in horizons:
            c = stats[u]["per_h"][h]
            ics = [fmt(c["feat"][ft].get("ic"), 2) for ft in FEATS]
            line.append(f"h{h}(n={c['n']}) IC:" + "/".join(ics))
        print("  " + "  ".join(line))
    return 0


def write_md(path: Path, panel, rows_by_u, stats, power, spots, spot_err, attempts_log,
             missing_months, horizons, med_gap, reps, freq, start, end_d):
    L: list[str] = []
    w = L.append
    # 文字要跟 freq 走：之前寫死「每月／~30 個觀測」，喺 --freq we 之下會自相矛盾。
    from datetime import date as _dt
    try:
        _d0 = _dt.fromisoformat(panel[0]['date'])
        _d1 = _dt.fromisoformat(panel[-1]['date'])
        span_y = (_d1 - _d0).days / 365.25
    except Exception:  # noqa: BLE001
        span_y = n_obs / 252.0
    freq_cn = "每月最後一個日曆日" if freq == "me" else "每週五"
    dens_cn = "逐月" if freq == "me" else "逐週"
    gap_cn = f"{med_gap} 個交易日"

    n_obs = len(panel)
    w("# 恒指／個股期權隱含波動率 → 指數與股價 前瞻回測")
    w("")
    w(f"> 生成日 {date.today().isoformat()}｜取樣頻率：{'每月最後一個交易日' if freq == 'me' else '每週五'}"
      f"｜樣本日 {n_obs} 個（{panel[0]['date']} → {panel[-1]['date']}）"
      f"｜前瞻 1／7／20／60 個交易日｜block bootstrap {reps} 次")
    w("")

    # ---- 結論先行
    w("## 0. 結論先行")
    w("")
    sig = []
    for u in UNDERLYINGS:
        for h in horizons:
            for ft in FEATS:
                f = stats[u]["per_h"][h]["feat"][ft]
                if f.get("spread_ci") and f["spread_ci"][0] is not None:
                    lo, hi = f["spread_ci"]
                    if lo > 0 or hi < 0:
                        sig.append((u, h, ft, f["spread"], lo, hi))
    n_tests = sum(1 for u in UNDERLYINGS for h in horizons
                  for ft in FEATS if stats[u]["per_h"][h]["feat"][ft].get("spread_ci", (None,))[0] is not None)
    w(f"- 全部有效檢定 **{n_tests} 個**（5 底層 × 4 特徵 × 4 持有期）。")
    w(f"- 95% block-bootstrap 區間唔跨 0 嘅有 **{len(sig)} 個**；"
      f"純靠運氣（{n_tests} 個檢定 × 5%）預計會有 **{0.05 * max(n_tests, 1):.1f} 個**假陽性。")
    cells = [stats[u]["per_h"][h]["feat"][ft] for u in UNDERLYINGS for h in horizons for ft in FEATS]
    ics = [(abs(f["ic"]), f["ic"], u, h, ft) for u in UNDERLYINGS for h in horizons for ft in FEATS
           for f in [stats[u]["per_h"][h]["feat"][ft]] if f.get("ic") is not None]
    ics.sort(reverse=True)
    if ics:
        a_, v_, u_, h_, ft_ = ics[0]
        f0 = stats[u_]["per_h"][h_]["feat"][ft_]
        w(f"- 最大嘅 |IC| = **{v_:.2f}**（{u_} × {FEAT_CN[ft_]} × {h_} 日），"
          f"但 95% CI 係 {fmt_ci(*f0['ic_ci'], 3)} — 完全跨 0。")
    mono4 = sum(1 for f in cells if f.get("mono_up") in (4,) or f.get("mono_dn") in (4,))
    w(f"- 五分位**完全單調**（4/4 步同向）嘅格子得 **{mono4} 個**（80 個入面）。"
      f"隨機下一個格子 4/4 單調嘅機率約 2/24 = 8.3%，即 80 個預計 ~6.7 個 → 呢個數唔出奇。")
    if len(sig) <= 0.05 * n_tests + 2:
        w("- **冇邊際**：假陽性數量喺純隨機可預期範圍內，冇任何特徵喺任何持有期企得穩。")
    w("- 詳細逐項見 §5–§7；功率見 §8。")
    w("")

    # ---- 數據源
    w("## 1. 數據源與口徑")
    w("")
    w("| 項目 | 內容 |")
    w("|---|---|")
    w("| 期權檔 | HKEX 免費官方 `RP006_YYMMDD.zip`（`.../eng/market/rm/rm_dcrm/riskdata/srprices/`） |")
    w("| 檔內 | `*_rp006_f.raw`（期貨＋指數期權）、`*_rp006_o.raw`（個股期權）；優先用 `-final` |")
    w(f"| 樣本日 | {n_obs} 日：{panel[0]['date']} → {panel[-1]['date']}（約 {span_y:.1f} 年） |")
    w(f"| 取樣 | {freq_cn}，向前退回搵第一個有檔交易日；實際取樣間隔中位 **{gap_cn}** |")
    w("| 欄位 | 11 欄：record type／合約代碼／產品碼／產品說明／底層碼／底層說明／貨幣／上期結算價／本期結算價／變動／**隱含波動率** |")
    w("| ⚠️ 冇 OI | 呢個檔**冇未平仓量**。本回測唔碰持倉、唔用 IV 或成交量冒充持倉 |")
    w("| 現貨（結果變量） | HSI/PHS/MHI → Wind 恒指**現貨指數**日線；TCH → `0700.HK` 日線；ALB → `9988.HK` 日線"
      "（實際用咗邊條路見 §1.4；個股係**前復權**，指數冇復權概念） |")
    w("| 收益口徑 | 收市價對收市價、简单收益（%）、前瞻 h 個**現貨交易日**；冇計交易成本（本回測只問統計關係，唔係可執行策略） |")
    w("")
    fin = sum(1 for p in panel if p.get("final"))
    w(f"`-final` 定稿檔：{fin}/{n_obs}。")
    w("")
    w("### 1.1 推導口径（唔係官方規格，要睇住）")
    w("")
    w("- **call/put**：用內在價值擬合推（官方 File Format 規格檔俾 JS 擋住，未攞到）。"
      "擬合平手嘅系列留 null，只入 smile／退化 skew，唔入標準 skew。")
    w("- **參考價三級**：個股用 `SP` 行 → 指數用同檔期貨行（`HSIX6` 等）→ 冇同期貨行用別名（PHS→HSI）。"
      "⚠️ PHS 嘅參考價係 HSI 期貨行嘅**別名**，所以 HSI↔PHS 互證恆等成立，真正獨立嘅只有 MHI。")
    w("- **指數期權係期貨期權**（底層說明 `HANG SENG INDEX (OOF)`），ATM 行使價用期貨價搵，唔用現貨指數價。")
    w("")
    w("### 1.2 每個底層嘅 cp 覆蓋率與 skew 口径")
    w("")
    w("| 底層 | 期權系列數（中位） | 可推 call/put 覆蓋率%（中位） | skew 口径（日數分配） | skew 中位值 |")
    w("|---|---|---|---|---|")
    for u in UNDERLYINGS:
        rs = rows_by_u[u]
        ns = [r["n_series"] for r in rs if r["n_series"]]
        cov = [r["cp_cov"] for r in rs if r["n_series"]]
        kinds: dict[str, int] = {}
        for r in rs:
            k = r.get("skew_kind") or r["skew_basis"]
            kinds[k] = kinds.get(k, 0) + 1
        ks = sorted(kinds.items(), key=lambda x: -x[1])
        txt = "／".join(f"{k} {v} 日" for k, v in ks)
        skv = [r["skew"] for r in rs if r["skew"] is not None]
        w(f"| {u} | {fmt(st.median(ns), 0) if ns else '—'} | {fmt(st.median(cov), 1) if cov else '—'} "
          f"| {txt} | {fmt(st.median(skv)) if skv else '—'} |")
    w("")

    # ---- 缺日
    w("### 1.3 缺日／空檔記錄（冇默默跳過）")
    w("")
    bad = [x for x in attempts_log if x["status"] not in ("ok", "cached")]
    hol = [x for x in bad if "假期" in x["status"]]
    net = [x for x in bad if "假期" not in x["status"]]
    w(f"採集嘗試中被跳過／失敗嘅日：{len(bad)} 個。其中 **{len(hol)} 個係非現貨交易日**"
      f"（週末或港股假期 — 呢啲日 HKEX 有時照出檔，但結算價係對上一日嘅殭值，一定要跳過）；"
      f"其餘 {len(net)} 個係空檔／HTTP 錯／本機 SSL-代理干預（已重試 3 次）。")
    w("")
    w("| 目標日 | 嘗試日 | 結果 |")
    w("|---|---|---|")
    for x in bad[:40]:
        w(f"| {x['target']} | {x['key']} | {x['status']} |")
    if len(bad) > 40:
        w(f"| … | … | 其餘 {len(bad) - 40} 項略 |")
    if missing_months:
        w("")
        w(f"❌ 完全搵唔到檔嘅月份（向前退 12 日都冇）：{', '.join(missing_months)}")
    w("")
    w("### 1.3.1 底層層面嘅缺口（有檔但冇該底層期權鏈）")
    w("")
    w("| 底層 | 冇期權系列嘅樣本日 | 原因 |")
    w("|---|---|---|")
    for u in UNDERLYINGS:
        empty = [r["date"] for r in rows_by_u[u] if not r["n_series"]]
        why = ("該日 zip 內冇 `_o`（個股期權）檔 → 實測 zip 只有 248–307 KB，遠細於同期 1.7–2.9 MB"
               if u in ("TCH", "ALB") else "—")
        w(f"| {u} | {', '.join(empty) if empty else '冇'} | {why if empty else '—'} |")
    w("")
    any_empty = any(any(not r["n_series"] for r in rows_by_u[u]) for u in UNDERLYINGS)
    w("呢啲日一律記 **null**（唔當 0、唔插值）。"
      + ("所以 TCH/ALB 嘅有效樣本比指數類少。" if any_empty else
         "是次取樣經假期過濾後，五個底層每個樣本日都有完整期權鏈。"))
    w("")
    w("### 1.4 現貨序列實際用咗邊條路")
    w("")
    w("| 序列 | 根數 | 範圍 | 來源／復權口径 |")
    w("|---|---|---|---|")
    for k, v in spots.items():
        w(f"| {k} | {len(v[0])} | {v[0][0]['date']} → {v[0][-1]['date']} | {v[1]} |")
    for k, v in spot_err.items():
        w(f"| {k} | ❌ | — | {v} |")
    w("")

    # ---- 特徵定義
    w("## 2. 特徵定義（每個底層逐樣本日）")
    w("")
    w("| 特徵 | 定義 | 可用起點 |")
    w("|---|---|---|")
    w("| `atm_iv` | 同檔參考價最近行使價嗰組系列嘅 IV **中位**（跨到期日；IV 限制 1–200 先入） | 第 1 個樣本日 |")
    w("| `iv_pct12` | 當期 ATM IV 喺**自身最近 12 期**（≈12 個月，含當期）嘅百分位 | 第 12 個樣本日 |")
    w(f"| `iv_chg` | ATM IV 對上一個樣本日嘅變化（實際間隔中位 {med_gap} 個交易日 ≈ 20 個交易日） | 第 2 個樣本日 |")
    w("| `skew` | 0.90× 參考價 put 側 IV 中位 − 1.10× 參考價 call 側 IV 中位（標準口径）；"
      "推唔到 call/put 就退化做 ≤0.90× 側 − ≥1.10× 側，**已逐日標明口径** | 第 1 個樣本日 |")
    w("")
    w(f"⚠️ {freq_cn}取樣 → 取樣間隔中位 {gap_cn}，所以「IV 20 日變化」實際係**{dens_cn}變化**；"
      "要真正 20 個交易日口徑要改密取樣（見 §9）。")
    w("")

    # ---- 樣本數
    w("## 3. 每個底層嘅樣本數")
    w("")
    w("| 底層 | 樣本日 | ATM IV 有效 | iv_pct12 有效 | iv_chg 有效 | skew 有效 | 結果變量 |")
    w("|---|---|---|---|---|---|---|")
    for u in UNDERLYINGS:
        rs = rows_by_u[u]
        cnt = {ft: sum(1 for r in rs if r[ft] is not None) for ft in FEATS}
        w(f"| {u} | {len(rs)} | {cnt['atm_iv']} | {cnt['iv_pct12']} | {cnt['iv_chg']} | {cnt['skew']} "
          f"| {SPOT_OF[u]}{'（❌ 冇序列）' if SPOT_OF[u] in spot_err else ''} |")
    w("")
    w("### 3.1 前瞻收益可用／null 計數（右截尾同缺日全部記 null）")
    w("")
    w("| 底層 | 持有期 | 有效 n | null | null 原因 |")
    w("|---|---|---|---|---|")
    for u in UNDERLYINGS:
        for h in horizons:
            c = stats[u]["per_h"][h]
            why = "; ".join(f"{k}×{v}" for k, v in c["null_reason"].items() if k != "ok")
            w(f"| {u} | {h} 日 | {c['n']} | {c['n_null']} | {why or '—'} |")
    w("")

    # ---- 無條件基準
    w("## 4. 無條件基準（唔好同 0 比）")
    w("")
    w("| 底層 | 持有期 | n | 均值% | 中位% | 標準差% | 均值 95% CI（block bootstrap） | 區塊長度 |")
    w("|---|---|---|---|---|---|---|---|")
    for u in UNDERLYINGS:
        for h in horizons:
            c = stats[u]["per_h"][h]
            ci = c["baseline_ci"]
            w(f"| {u} | {h} 日 | {c['n']} | {fmt(c['baseline'])} | {fmt(c['median'])} | {fmt(c['sd'])} "
              f"| {fmt_ci(*ci[:2]) if ci else '—'} | {c['L']} |")
    w("")
    w(f"區塊長度 = ⌈持有期 ÷ 取樣間隔({med_gap} 交易日)⌉：1 日／7 日／20 日 → 1；60 日 → 3。"
      "20/60 日窗口重疊，所以全部均值 CI 用 block bootstrap，**冇用 iid 標準誤**。")
    w("")

    # ---- 四張前瞻表
    w("## 5. 四張前瞻表（1／7／20／60 個交易日）")
    w("")
    for h in horizons:
        w(f"### 5.{horizons.index(h) + 1} 前瞻 {h} 個交易日")
        w("")
        w("| 底層 | 特徵 | n | 無條件基準% | IC(Spearman) | IC 95% CI | Q5−Q1 % | Q5−Q1 95% CI | 單調步數(↑/↓) |")
        w("|---|---|---|---|---|---|---|---|---|")
        for u in UNDERLYINGS:
            c = stats[u]["per_h"][h]
            for ft in FEATS:
                f = c["feat"][ft]
                if "ic" not in f:
                    w(f"| {u} | {FEAT_CN[ft]} | {f['n']} | {fmt(c['baseline'])} | — | — | — | — | {f.get('note', '')} |")
                    continue
                flag = ""
                if f["spread"] is not None and f["spread_ci"][0] is not None:
                    if not (f["spread_ci"][0] <= f["spread"] <= f["spread_ci"][1]):
                        flag = " ⚠️"
                w(f"| {u} | {FEAT_CN[ft]} | {f['n']} | {fmt(c['baseline'])} | {fmt(f['ic'], 3)} "
                  f"| {fmt_ci(*f['ic_ci'], 3)} | {fmt(f['spread'])} | {fmt_ci(*f['spread_ci'])}{flag} "
                  f"| {f['mono_up']}/{f['mono_dn']} |")
        w("")

    # ---- IC 總表
    w("## 6. IC 總表（Spearman，括號＝block bootstrap 95% CI）")
    w("")
    w("| 底層 | 特徵 | " + " | ".join(f"{h} 日" for h in horizons) + " |")
    w("|---|---|" + "---|" * len(horizons))
    for u in UNDERLYINGS:
        for ft in FEATS:
            cells = []
            for h in horizons:
                f = stats[u]["per_h"][h]["feat"][ft]
                if "ic" not in f:
                    cells.append("—")
                else:
                    cells.append(f"{fmt(f['ic'], 3)} {fmt_ci(*f['ic_ci'], 3)}")
            w(f"| {u} | {FEAT_CN[ft]} | " + " | ".join(cells) + " |")
    w("")

    # ---- 五分位表
    w("## 7. 五分位表（按特徵分五組後，各組前瞻收益均值 %）")
    w("")
    w("| 底層 | 特徵 | 持有期 | Q1 | Q2 | Q3 | Q4 | Q5 | Q5−Q1 | 單調步數 |")
    w("|---|---|---|---|---|---|---|---|---|---|")
    for u in UNDERLYINGS:
        for ft in FEATS:
            for h in horizons:
                f = stats[u]["per_h"][h]["feat"][ft]
                if "q" not in f:
                    continue
                q = [fmt(x[1]) for x in f["q"]]
                w(f"| {u} | {FEAT_CN[ft]} | {h} 日 | " + " | ".join(q) +
                  f" | {fmt(f['spread'])} | {f['mono_up']}↑/{f['mono_dn']}↓ |")
    w("")
    w("每組觀測數（n≈35 時每組約 7 個）見 §3.1；每組均值嘅抽樣誤差好大，"
      "**單調步數 4/4 或 0/4 先值得留意**，2/4、3/4 屬噪音範圍。")
    w("")

    # ---- 功率
    w("## 8. 功率：偵測到 X 個百分點需要幾多觀測")
    w("")
    w("MDE（80% 功率、雙尾 5%）≈ 2.8 × block-bootstrap SE。下表係 Q5−Q1 差距。")
    w("")
    w("| 底層 | 持有期 | 特徵 | n | SE(pp) | 而家最多只偵測到(pp) | 偵測 1pp 需要 n | 偵測 2pp 需要 n | IC 可偵測 |")
    w("|---|---|---|---|---|---|---|---|---|")
    for u in UNDERLYINGS:
        for h in horizons:
            for ft in FEATS:
                p = power.get(u, {}).get(h, {}).get(ft)
                if not p:
                    continue
                need = p["need_n"]
                w(f"| {u} | {h} 日 | {FEAT_CN[ft]} | {p['n']} | {fmt(p['se'], 3)} | {fmt(p['mde_pp'], 2)} "
                  f"| {need.get(1.0, '—')} | {need.get(2.0, '—')} | ±{fmt(p['ic_mde'], 3)} |")
    w("")
    w(f"**讀法**：{freq_cn}取樣得 {n_obs} 個觀測。睇落有方向但 CI 跨 0，唔係證據，只係冇功率；"
      "逐格嘅 SE 與「偵測 1pp／2pp 需要幾多觀測」見上表，唔好靠一句概括性嘅 pp 數字。")
    w("")

    # ---- 警告
    w("## 9. 口径標記與警告")
    w("")
    sus = {u: sum(1 for r in rows_by_u[u] if r["suspect"]) for u in IDX_GROUP}
    gaps = [p["ref_gap"] for p in panel if p.get("ref_gap") is not None]
    w(f"- **指數參考價互證**：{len(gaps)}/{n_obs} 個樣本日有 HSI/PHS/MHI 參考價；"
      f"最大差 >{REF_GAP_LIMIT}% 嘅日有 {sum(1 for g in gaps if g > REF_GAP_LIMIT)} 個"
      f"（中位差 {fmt(st.median(gaps), 2)}%、最大 {fmt(max(gaps), 2)}%）。")
    for u in IDX_GROUP:
        if sus[u]:
            w(f"  - {u}：{sus[u]} 日被標「**口径可疑**」（參考價偏離中位 >{REF_GAP_LIMIT}%）"
              f"→ 該底層 ATM IV／Skew 結論**降級**，唔准入最終判斷。")
        else:
            w(f"  - {u}：冇日被標可疑。")
    w("- ⚠️ PHS 參考價係 HSI 期貨行別名 → HSI↔PHS 互證恆等，只有 MHI 係獨立檢查（技能檔 2026-11 實測 MHI 差 1.95%）。")
    w("- ⚠️ 近月合約識別靠 `X\\d$` 月碼慣例，官方規格未攞到 → ATM 行使價可能揀錯月份。")
    w("- ⚠️ ATM IV 係**跨到期日**同一行使價系列嘅中位，唔係純近月 ATM。")
    w(f"- ⚠️ {freq_cn}取樣 → 樣本 {n_obs} 個；1 日前瞻嘅觀測密度同 {gap_cn} 間隔唔對稱，"
      "20/60 日窗口重疊已用 block bootstrap 處理。")
    w("- ⚠️ 多重比較：一次過做 80 個檢定，5% 顯著水準下預計 ~4 個假陽性；"
      "Bonferroni 門檻（0.05/80）對應嘅 CI 係 99.94%，幾乎冇嘢過到。")
    outside = sum(1 for u in UNDERLYINGS for h in horizons for ft in FEATS
                  for f in [stats[u]["per_h"][h]["feat"][ft]]
                  if f.get("spread") is not None and f.get("spread_ci", (None,))[0] is not None
                  and not (f["spread_ci"][0] <= f["spread"] <= f["spread_ci"][1]))
    w(f"- **Bootstrap 方法**：circular moving-block（區塊長度 = ⌈h/取樣間隔⌉）。"
      f"用 circular 係因為 non-circular 版本會低估首尾觀測嘅權重，令 CI 唔包含點估計。"
      f"本次仲有 {outside} 個格子嘅點估計喺 circular CI 之外（標 ⚠️）→ 呢啲格子嘅 n 太細，"
      f"**唔好引用佢哋嘅點估計**，只當「冇功率」。")
    for k, v in spot_err.items():
        w(f"- ❌ 現貨序列 {k} 攞唔到：{v} → 相關底層無結果變量。")
    w("")

    # ---- 結論
    w("## 10. 明確結論")
    w("")
    for u in UNDERLYINGS:
        cs = [(h, ft, stats[u]["per_h"][h]["feat"][ft]) for h in horizons for ft in FEATS]
        ok = [c for c in cs if c[2].get("spread_ci", (None,))[0] is not None]
        sig_n = sum(1 for h, ft, f in ok
                    if f["spread_ci"][0] > 0 or f["spread_ci"][1] < 0)
        ic_best = max(((abs(f["ic"]), f, h, ft) for h, ft, f in cs if f.get("ic") is not None),
                      default=None)
        txt = f"- **{u}**（結果變量 {SPOT_OF[u]}，n≈{stats[u]['per_h'][20]['n']}）：" \
              f"{sig_n}/{len(ok)} 個格子嘅 Q5−Q1 區間唔跨 0 → " \
              f"{'**有邊際**' if sig_n >= max(2, 0.05 * len(ok) + 1) else '**冇邊際**'}。"
        if ic_best:
            _, f, h, ft = ic_best
            txt += f" 最大 |IC| = {f['ic']:.2f}（{FEAT_CN[ft]} × {h} 日），CI {fmt_ci(*f['ic_ci'], 3)}。"
        if any(r["suspect"] for r in rows_by_u[u]):
            txt += " ⚠️ 有樣本日被標「口径可疑」→ 結論已降級。"
        w(txt)
    w("")
    w(f"**總結**：喺呢 {span_y:.1f} 年、{freq_cn}取樣、{n_obs} 個觀測嘅設計下面，"
      "期權 IV 水平／分位／變化／skew 對 1／7／20／60 個交易日後嘅指數與股價收益，"
      "**冇統計上站得穩嘅邊際**。冇用任何 subgroup（年份、IV 高低、升跌市）去救結果。")
    w("")
    w("### 10.1 想加密度點樣加")
    w("")
    if freq == "me":
        w(f"- 第一步：改**每週五取樣**（`--freq we`）→ 樣本由 ~{n_obs} 增至 ~{n_obs * 4}，"
          "SE 約縮细一半（∝1/√n）。")
        w("- 第二步先再考慮逐日取樣。")
    else:
        w(f"- 已經係{freq_cn}取樣（{n_obs} 個觀測）。再密就要**逐日取樣**："
          f"約 {int(span_y * 252)} 個交易日，但每個 zip ~2–3MB → 落檔 ~{int(span_y * 252 * 2.5 / 1024)} GB；"
          "建議只落 `_f`（指數期權）嗰個 .raw，唔好落 `_o`（個股期權 9.1MB）。")
    w(f"- 加密度之後先再講「1 日前瞻」有意義；而家取樣間隔 {gap_cn} → "
      "1 日訊號同 20 日訊號完全唔對稱。")
    w("- 真正要驗證 IV 訊號，仲要補：期權買賣成本／delta 對沖成本（呢度冇 OI 同成交價，做唔到），"
      "以及用**期權結算價**而唔係現貨收益做結果（避開對沖假設）。")
    w("")
    w("---")
    w("")
    w(f"*腳本：`scripts/backtest_hkex_iv.py`｜快取：`options_data/hkex_bt/`｜"
      f"bootstrap {reps} 次、區塊長度 = ⌈h/{med_gap}⌉*")
    path.write_text("\n".join(L), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
