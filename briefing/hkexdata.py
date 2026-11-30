# -*- coding: utf-8 -*-
"""HKEX 免費官方衍生品數據（庫層）。技能：hkex-derivatives-data。

兩條已實測打通嘅路：
  路 A  每日檔 `.../riskdata/srprices/RP006_YYMMDD.zip`
        → 每行使價嘅**結算價＋隱含波動率**（恒指期貨期權 PSE1/HSI/MHI/WK1＋個股期權 TCH/ALB…）
        → ⚠️ 冇 OI。深度：2024-01-02 有、2023-10-03 404 → 起點約 2023 年末。
  路 B  `Market-Share-Data-on-HSI-Futures` 頁面（伺服器端渲染）
        → Top 10 參與者**長倉／短倉未平仓張數**＋佔市場比例（真 OI、每週、參與者匿名）
        → 頁面只渲染最新兩週 → 要向前累積。

本模組唔做解讀，只做取數＋解析＋互證標記；解讀喺 optionspos.py。
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import statistics as st
import zipfile
from datetime import date, timedelta
from pathlib import Path

import requests

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "options_data" / "hkex"
# 精簡 IV 歷史種子（每週一點，2024-01 起）：由 scripts/build_iv_seed.py 從回測落檔壓出，
# 目的係俾簡報可以算「IV 喺過去 ~2.9 年嘅分位」，唔使每日落 3MB × 幾年嘅 zip。
SEED_PATH = ROOT / "backtest_data" / "hkex_iv_weekly.json"
# 每日派生序列（一行＝一個底層一個交易日）：原始 RP006 檔 2.5MB/日，唔入庫；
# 呢個 CSV 先至係要 commit 返 repo 嘅嘢——積落去先至有日頻 IV 歷史可以做分位與回測。
IV_CSV = DATA / "iv_daily.csv"
IV_CSV_COLS = ["date", "u", "n", "ref", "atm", "skew", "skew_basis", "cp_known"]
RP006_URL = "https://www.hkex.com.hk/eng/market/rm/rm_dcrm/riskdata/srprices/RP006_{}.zip"
PART_URL = ("https://www.hkex.com.hk/Market-Data/Statistics/Derivatives-Market/"
            "Market-Share-Data-on-HSI-Futures?sc_lang=en")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124",
      "Accept-Language": "en-US,en;q=0.9"}
CODE_RE = re.compile(r"^(?P<u>[A-Z0-9]+?)(?P<strike>\d+(?:\.\d+)?)(?P<cp>[A-Z])(?P<exp>\d)$")
PART_TABLES = {
    "long_oi": "Top 10 Exchange Participants' Long Open Interest (Contracts, End-period)",
    "short_oi": "Top 10 Exchange Participants' Short Open Interest (Contracts, End-period)",
    "ls_turnover": "Top 10 Exchange Participants' Long and Short Turnover (Contracts)",
    "long_turnover": "Top 10 Exchange Participants' Long Turnover (Contracts)",
}
REF_ALIAS = {"PHS": "HSI", "MHI": "HSI", "HHI": "HSI"}


def _sess() -> requests.Session:
    s = requests.Session()
    s.headers.update(UA)
    return s


# ---------------------------------------------------------------- 路 A：RP006

def rp006_path(key: str) -> Path:
    return DATA / f"RP006_{key}.json"


def fetch_rp006(key: str, sess: requests.Session) -> dict | None:
    try:
        r = sess.get(RP006_URL.format(key), timeout=90)
    except Exception as e:  # noqa: BLE001
        log.warning("RP006 %s 連線失敗 %s", key, type(e).__name__)
        return None
    if r.status_code != 200 or len(r.content) < 2000:
        return None
    try:
        z = zipfile.ZipFile(io.BytesIO(r.content))
        files = {n: z.read(n).decode("utf-8", "replace").splitlines() for n in z.namelist()}
    except Exception as e:  # noqa: BLE001
        log.warning("RP006 %s 解壓失敗 %s", key, type(e).__name__)
        return None
    return {"zip_bytes": len(r.content), "files": files}


def parse_rp006(files: dict) -> tuple[list[dict], dict]:
    """解析 .raw → 行列表＋底層參考價（SP 行／期貨行）。"""
    rows: list[dict] = []
    spot: dict[str, float] = {}
    for fname, lines in files.items():
        if not lines:
            continue
        kind = "futures_index" if "_f" in fname else "stock_options"
        for ln in lines[1:]:
            a = next(csv.reader([ln]))
            if len(a) < 11:
                continue
            code, prod, pdesc, ucode, udesc = a[1], a[2], a[3], a[4], a[5]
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
                   "underlying": ucode, "underlying_desc": udesc, "currency": a[6],
                   "prev_settle": prev_s, "settle": cur_s, "change": chg, "iv": iv}
            m = CODE_RE.match(code)
            if m and not code.endswith("SP"):
                rec["strike"] = float(m.group("strike"))
                rec["exp_code"] = m.group("exp")
                rec["cp_letter"] = m.group("cp")
            rows.append(rec)
            if code.endswith("SP"):
                try:
                    spot[ucode] = float(a[8])
                except ValueError:
                    pass
    _assign_cp(rows, spot)
    return rows, spot


def _assign_cp(rows: list[dict], spot: dict) -> None:
    """call/put 用內在價值擬合推導（官方 File Format 規格未攞到）。平手就留 None。"""
    ref2 = dict(spot)
    for u in {r["underlying"] for r in rows}:
        if u in ref2:
            continue
        fut = [r for r in rows if r["underlying"] == u and not r.get("strike")
               and not r["code"].endswith("SP")]
        if fut:
            near = [r for r in fut if re.search(r"X\d$", r["code"])]
            ref2[u] = (near or fut)[0]["settle"]
    for r in rows:
        if not r.get("strike"):
            continue
        ref = ref2.get(r["underlying"]) or ref2.get(REF_ALIAS.get(r["underlying"], ""), None)
        if not ref or r.get("iv") is None:
            r["cp"] = None
            r["cp_basis"] = "冇參考價，無法推導"
            continue
        intr_c = max(0.0, ref - r["strike"])
        intr_p = max(0.0, r["strike"] - ref)
        ec, ep = abs(r["settle"] - intr_c), abs(r["settle"] - intr_p)
        if abs(ec - ep) > 1e-9:
            r["cp"] = "call" if ec < ep else "put"
            r["cp_basis"] = "推導（內在價值擬合，非官方規格）"
        else:
            r["cp"] = None
            r["cp_basis"] = "推導失敗（兩側擬合同）"


def collect_rp006(days: int = 3, end: str = "", underlyings: str = "HSI,PHS,TCH,ALB,MHI") -> dict:
    """落檔→解析→按底層過濾→寫 JSON。已存在嘅日期跳過（可續跑）。"""
    DATA.mkdir(parents=True, exist_ok=True)
    keep = {x.strip().upper() for x in underlyings.split(",") if x.strip()}
    sess = _sess()
    end_d = date.fromisoformat(end) if end else date.today()
    got, skipped = 0, 0
    for i in range(days + 6):
        d = end_d - timedelta(days=i)
        key = d.strftime("%y%m%d")
        f = rp006_path(key)
        if f.exists():
            skipped += 1
            continue
        raw = fetch_rp006(key, sess)
        if not raw:
            continue
        files = {n: v for n, v in raw["files"].items() if "-final" in n} or raw["files"]
        rows, spot = parse_rp006(files)
        rows = [r for r in rows if r["underlying"] in keep]
        f.write_text(json.dumps({"date": d.isoformat(), "zip_bytes": raw["zip_bytes"],
                                 "spot_ref": spot, "n_rows": len(rows), "rows": rows},
                                ensure_ascii=False), encoding="utf-8")
        append_iv_csv({"date": d.isoformat(), "rows": rows, "spot_ref": spot})
        got += 1
        if got >= days:
            break
    return {"status": "ok" if got or skipped else "missing", "new": got, "cached": skipped}


def append_iv_csv(day: dict) -> int:
    """把一個交易日嘅 ATM IV／Skew 寫入 `iv_daily.csv`（同日同底層覆蓋）。

    原始 RP006 檔太大（2.5MB/日）唔適合 commit；呢份派生 CSV 先係每日要累積落庫嘅嘢。
    """
    surf = iv_surface([day])
    rows = []
    for u, rec in (surf.get("by_underlying") or {}).items():
        for s in rec.get("series", []):
            rows.append({"date": day["date"], "u": u, "n": s.get("n"), "ref": s.get("ref"),
                         "atm": s.get("atm"), "skew": s.get("skew"),
                         "skew_basis": s.get("skew_basis"), "cp_known": s.get("cp_known")})
    if not rows:
        return 0
    seen = {r["date"] for r in rows}
    old = []
    if IV_CSV.exists():
        with IV_CSV.open(encoding="utf-8") as fh:
            old = [r for r in csv.DictReader(fh) if r.get("date") not in seen]
    DATA.mkdir(parents=True, exist_ok=True)
    with IV_CSV.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=IV_CSV_COLS)
        w.writeheader()
        for r in old + rows:
            w.writerow({k: r.get(k) for k in IV_CSV_COLS})
    return len(rows)


def load_iv_csv() -> dict:
    """讀每日派生 CSV → {u: [{"date","atm","skew"}, ...]}（數值欄轉 float）。"""
    if not IV_CSV.exists():
        return {}
    out: dict[str, list[dict]] = {}
    try:
        with IV_CSV.open(encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                try:
                    atm = float(r["atm"]) if r.get("atm") not in (None, "", "None") else None
                    skew = float(r["skew"]) if r.get("skew") not in (None, "", "None") else None
                except (TypeError, ValueError, KeyError):
                    continue
                if atm is None or not r.get("date"):
                    continue
                out.setdefault(r["u"], []).append({"date": r["date"], "atm": atm, "skew": skew,
                                                   "n": int(float(r["n"])) if r.get("n") else None})
    except Exception as e:  # noqa: BLE001
        log.warning("iv_daily.csv 讀取失敗：%s", e)
        return {}
    for u in out:
        out[u].sort(key=lambda p: p["date"])
    return out


def load_rp006(days: int = 10) -> list[dict]:
    out = []
    for f in sorted(DATA.glob("RP006_*.json"))[-days:]:
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    return out


def load_iv_seed() -> dict:
    """讀精簡 IV 歷史種子；冇檔／壞檔 → 空 dict（唔准當成分位存在）。"""
    try:
        d = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        log.warning("IV 種子讀取失敗：%s", e)
        return {}
    return d if isinstance(d, dict) else {}


def iv_history(u: str, seed: dict, surface: dict | None = None) -> list[dict]:
    """種子（每週一點）＋ 每日派生 CSV（日頻）＋ 本期日檔，合併去重排序。

    返回 [{"date","atm","skew"}, ...]；冇該底層 → 空列表。
    """
    pts: dict[str, dict] = {}
    for src in (((seed.get("series") or {}).get(u) or {}).get("points", []),
                load_iv_csv().get(u, []),
                ((surface or {}).get("by_underlying", {}).get(u) or {}).get("series", [])):
        for p in src:
            if p.get("atm") and p.get("date"):
                pts[p["date"]] = p
    return [pts[k] for k in sorted(pts)]



def ref_of(day: dict, u: str) -> tuple[float | None, str]:
    sp = (day.get("spot_ref") or {}).get(u)
    if sp:
        return sp, "SP 行"
    fut = [r for r in day["rows"] if r["underlying"] == u and not r.get("strike")
           and not r["code"].endswith("SP")]
    if fut:
        near = [r for r in fut if re.search(r"X\d$", r["code"])]
        pick = (near or fut)[0]
        return pick["settle"], f"期貨行 {pick['code']}"
    alt = REF_ALIAS.get(u)
    if alt:
        v, how = ref_of(day, alt)
        if v:
            return v, f"別名 {alt}（{how}）"
    return None, "搵唔到參考價"


def iv_surface(days: list[dict], underlyings: tuple[str, ...] = ("HSI", "PHS", "MHI", "TCH", "ALB")) -> dict:
    """ATM IV／smile／skew＋指數參考價互證。互證唔過嘅底層會標 suspect，唔准入結論。"""
    out: dict = {"by_underlying": {}, "warnings": []}
    refs: dict[str, float] = {}
    for d in days:
        for u in underlyings:
            rows = [r for r in d["rows"] if r["underlying"] == u and r.get("strike")]
            if not rows:
                continue
            ref, src = ref_of(d, u)
            ivs = sorted([(abs(r["strike"] - ref), r["iv"]) for r in rows
                          if r.get("iv") and ref], key=lambda x: x[0])
            atm = ivs[0][1] if ivs else None
            cp = [r for r in rows if r.get("cp") and r.get("iv") and ref]
            skew, basis = None, "系列不足"
            if cp:
                p = [r["iv"] for r in cp if r["cp"] == "put" and abs(r["strike"] / ref - 0.90) <= 0.08]
                c = [r["iv"] for r in cp if r["cp"] == "call" and abs(r["strike"] / ref - 1.10) <= 0.08]
                if p and c:
                    skew, basis = round(st.median(p) - st.median(c), 2), f"標準（put {len(p)}／call {len(c)}）"
            if skew is None:
                lo = [r["iv"] for r in rows if r.get("iv") and ref and r["strike"] <= 0.90 * ref]
                hi = [r["iv"] for r in rows if r.get("iv") and ref and r["strike"] >= 1.10 * ref]
                if lo and hi:
                    skew, basis = round(st.median(lo) - st.median(hi), 2), "退化（未分 call/put）"
            rec = out["by_underlying"].setdefault(u, {"series": [], "ref_src": src})
            rec["series"].append({"date": d["date"], "n": len(rows), "ref": ref, "atm": atm,
                                  "skew": skew, "skew_basis": basis,
                                  "cp_known": len(cp)})
            if ref:
                refs[u] = ref
    idx = {u: v for u, v in refs.items() if u in ("HSI", "PHS", "MHI", "HHI")}
    if len(idx) >= 2:
        hi, lo = max(idx.values()), min(idx.values())
        gap = (hi - lo) / lo * 100
        if gap > 0.5:
            out["warnings"].append(
                f"指數參考價互證失敗：{idx} 最大差 {gap:.2f}% → 月碼/產品理解可疑，"
                "受影響底層嘅 ATM IV／Skew 標『口径可疑』，唔准入結論")
            for u, v in idx.items():
                if v == hi:
                    for rec in out["by_underlying"].get(u, {}).get("series", []):
                        rec["suspect"] = True
    return out


# ---------------------------------------------------------------- 路 B：參與者 OI

def _to_text(html: str) -> str:
    t = re.sub(r"(?is)<script.*?</script>", " ", html)
    t = re.sub(r"(?is)<style.*?</style>", " ", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = t.replace("&nbsp;", " ").replace("&#39;", "'").replace("&amp;", "&")
    return re.sub(r"\s+", " ", t)


def parse_participant(html: str) -> dict:
    body = _to_text(html)
    weeks = re.findall(r"Week\s+([A-Z][a-z]{2}\s+\d{1,2}\s+\d{4})\s*-\s*([A-Z][a-z]{2}\s+\d{1,2}\s+\d{4})", body)
    out = {"weeks": [f"{a} → {b}" for a, b in weeks], "tables": {}}
    for key, title in PART_TABLES.items():
        i = body.find(title)
        if i < 0:
            out["tables"][key] = None
            continue
        seg = body[i + len(title): i + len(title) + 1400]
        # 有序掃描：帶千分位→張數；帶 %→占比。
        # ⚠️ 唔好寫 (\d[\d,]*)|(\d+\.\d+)% —— 會把 "89.50%" 先配走 "89" 做整數，占比欄全部移位。
        ints, pcts = [], []
        for m in re.finditer(r"(?P<int>\d{1,3}(?:,\d{3})+)|(?P<pct>\d{1,3}(?:\.\d{1,2})?)%", seg):
            if m.group("int"):
                ints.append(int(m.group("int").replace(",", "")))
            else:
                pcts.append(float(m.group("pct")))
        rec = {"total": ints[:2], "pct_of_market": pcts[:2], "participants": {},
               "n_int": len(ints), "n_pct": len(pcts)}
        p = pcts[2:22]
        for k in range(10):
            if 2 * k + 1 < len(p):
                rec["participants"][f"Participant {k + 1}"] = [p[2 * k], p[2 * k + 1]]
        if len(pcts) < 22:
            rec["parse_warning"] = f"占比 token 只有 {len(pcts)}（預期 ≥22）→ 表格結構可能改咗"
        out["tables"][key] = rec
    return out


def collect_participant() -> dict:
    DATA.mkdir(parents=True, exist_ok=True)
    try:
        r = _sess().get(PART_URL, timeout=60)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "note": f"{type(e).__name__}（本機對 hkex.com.hk 會遇 SSL/代理干預）"}
    if r.status_code != 200:
        return {"status": "error", "note": f"http={r.status_code}"}
    d = parse_participant(r.text)
    if not d["weeks"]:
        return {"status": "error", "note": "拆唔到週標籤 → HKEX 可能改咗頁面結構"}
    f = DATA / "participant_oi.json"
    hist = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    for wk in d["weeks"]:
        hist[wk] = d
    f.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"status": "ok", "weeks": d["weeks"], "n_weeks": len(hist)}


def participant_moves() -> dict:
    """最新一組兩週 → 長/短倉占比變化＋「長−短」擴spread 變化（方向性讀法）。"""
    f = DATA / "participant_oi.json"
    if not f.exists():
        return {"status": "missing"}
    hist = json.loads(f.read_text(encoding="utf-8"))
    if not hist:
        return {"status": "missing"}
    last = hist[max(hist)]
    out = {"status": "ok", "weeks": last.get("weeks"), "as_of_utc": last.get("as_of_utc"),
           "n_weeks_stored": len(hist), "tables": {}}
    for key in ("long_oi", "short_oi"):
        rec = (last.get("tables") or {}).get(key)
        if not rec or len(rec.get("total", [])) < 2 or len(rec.get("pct_of_market", [])) < 2:
            continue
        moves = {p: {"from": v[0], "to": v[1], "delta_pp": round(v[1] - v[0], 2)}
                 for p, v in (rec.get("participants") or {}).items()}
        out["tables"][key] = {"total": rec["total"], "pct_of_market": rec["pct_of_market"],
                              "moves": moves}
    L = (out["tables"].get("long_oi") or {}).get("moves") or {}
    Sh = (out["tables"].get("short_oi") or {}).get("moves") or {}
    spread = {p: round(L[p]["delta_pp"] - Sh[p]["delta_pp"], 2)
              for p in L if p in Sh}
    out["spread_change"] = dict(sorted(spread.items(), key=lambda x: -abs(x[1])))
    return out
