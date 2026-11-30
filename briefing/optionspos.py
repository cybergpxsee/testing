# -*- coding: utf-8 -*-
"""模組 11：期權與大戶持倉（HKEX 免費官方數據）。

口徑紀律（同全專案一致）：
  · 只報**事實與口径**，唔報方向建議。IV 係風險定價描述，唔係訊號。
  · 參與者持倉要寫明三個限制：匿名、每週、只恒指期貨。
  · 參與者可能**同時**擴大長倉同短倉 → 嗰個係倉位規模擴大（做市／對沖），唔係方向。
    方向性讀法只用「長倉變化 − 短倉變化」呢一欄，並標明係描述唔係預測。
  · 推導得出嘅嘢（call/put 分類）要標口径；互證唔過嘅底層標「口径可疑」並唔准入結論。
  · 冇 per-strike OI（HKEX 免費檔冇呢個欄）→ 唔准用 IV 或成交量冒充持倉。
"""
from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Optional

from . import hkexdata

TITLE = "期權與大戶持倉"
UNDERLYINGS = ("HSI", "PHS", "MHI", "TCH", "ALB")
NAME_CN = {"HSI": "恒指期貨", "PHS": "恒指期貨期權", "MHI": "小恒指期權",
           "TCH": "騰訊期權", "ALB": "阿里期權"}
# 邊啲產品可以用恒指現貨計已實現波動（指數期權嘅底層就係恒指／恒指期貨）
RV_INDEX = {"HSI": "HSI", "PHS": "HSI", "MHI": "HSI"}

# 兩項回測嘅結論（寫死喺度，模型唔會忘記、亦唔准推翻）：
#   ① 恒指期貨持倉量加減倉 → 1,398 個交易日（新浪主連，2021-03-12 起）
#      ΔOI1/5/20 對 1/7/20/60 日前瞻收益：全部 |IC| ≤ 0.035、五分位唔單調、組別差異喺 CI 入面
#   ② 期權 IV／Skew → 見 scripts/backtest_hkex_iv.py 產出嘅報告
VERDICT_FUT_OI = ("恒指期貨**持倉量加減倉**回測（新浪主連 2021-03-12 起，1,398 個交易日）：ΔOI1／ΔOI5／ΔOI20 "
                  "對 1／7／20／60 日前瞻收益嘅 Spearman IC **全部 |IC| ≤ 0.035**，五分位唔單調，"
                  "組別差異喺 block bootstrap 95% 區間入面 → **冇可用邊際**，只可當倉位狀態描述。")
VERDICT_IV = ("期權 **IV／Skew** 回測（HKEX RP006 每週取樣 151 個樣本日，2024-01-05 → 2026-11-20；"
              "5 底層 × 4 特徵 × 4 持有期 = 80 個檢定）：**0 個**檢定嘅 block bootstrap 95% 區間唔跨 0"
              "（純隨機已預計會有 ~4 個假陽性）；最大 |IC| = 0.52（阿里 ATM IV 水平 × 60 日）但 CI "
              "[-0.36, 0.37] → **冇邊際**。腳本：scripts/backtest_hkex_iv.py --freq we")


def _pct_rank(hist: list[float], v: Optional[float]) -> Optional[float]:
    """v 喺 hist 入面嘅分位（0–100）。樣本不足 20 點就返 None，唔准報分位。"""
    if v is None or len(hist) < 20:
        return None
    return round(sum(1 for x in hist if x <= v) / len(hist) * 100, 1)


def _chg(hist: list[dict], key: str, days: int) -> Optional[float]:
    """最新值 − 大約 days 個日曆日前嘅值（用序列入面最接近嗰點）。"""
    if len(hist) < 2:
        return None
    last = hist[-1].get(key)
    if last is None:
        return None
    try:
        anchor = datetime.fromisoformat(hist[-1]["date"]).toordinal() - days
    except (KeyError, ValueError):
        return None
    best, bd = None, 10**9
    for p in hist[:-1]:
        try:
            o = datetime.fromisoformat(p["date"]).toordinal()
        except (KeyError, ValueError):
            continue
        d = abs(o - anchor)
        if d < bd and p.get(key) is not None:
            best, bd = p[key], d
    return round(last - best, 2) if best is not None else None


def _rv_ann(closes: list[float], n: int = 20) -> Optional[float]:
    """n 日已實現波動（年化 %，對數收益、總體標準差）。"""
    if len(closes) < n + 1:
        return None
    rets = [math.log(closes[-i] / closes[-i - 1]) for i in range(1, n + 1)
            if closes[-i - 1] > 0 and closes[-i] > 0]
    if len(rets) < n:
        return None
    m = sum(rets) / len(rets)
    var = sum((r - m) ** 2 for r in rets) / len(rets)
    return round(math.sqrt(var) * math.sqrt(252) * 100, 2)


_MON = {m: i + 1 for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"))}


def _week_end(label: str) -> Optional[str]:
    """「Nov 16 2026 → Nov 20 2026」→ 結束日 ISO 日期（搵唔到返 None）。"""
    m = re.findall(r"([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{4})", label or "")
    if not m:
        return None
    mon, day, yr = m[-1]
    if mon not in _MON:
        return None
    return f"{yr}-{_MON[mon]:02d}-{int(day):02d}"


def _spot_on(closes: list[dict], iso: str) -> Optional[float]:
    """搵 **<= 該日**嘅最後一個收市。

    v4.8.6 更正：之前用嚴格 `<`，結果「同期恒指現貨（11-13 → 11-20）」呢行**標籤係 11-13/11-20、
    實際取嘅卻係 11-12/11-19 嘅收市**（線上 45757805548 實測：標籤 24,009→22,842，
    而 11-13 真值係 23,637.6、11-20 係 22,410.8）。披露週嘅期末收市喺我哋撰寫時早已公開，
    用佢唔構成前瞻；用 `<` 先係錯（窗口偏一日）。
    """
    val = None
    for row in closes:
        if (row.get("date") or "") <= iso:
            val = row.get("close")
        else:
            break
    return val



def analyze(data: dict) -> dict:
    """讀已累積嘅 HKEX 檔；缺檔就標 missing，唔會扮到有結果。"""
    days = hkexdata.load_rp006(int(data.get("_opt_days", 10)))
    part = hkexdata.participant_moves()
    seed = hkexdata.load_iv_seed()
    out: dict = {"status": "missing", "iv": None, "participant": part}
    if seed.get("series"):
        out["iv_seed"] = {
            "built_at": seed.get("built_at"), "n_files": seed.get("n_files"),
            "points": {u: (len(rec.get("points", [])),
                           (rec["points"][0]["date"] if rec.get("points") else None),
                           (rec["points"][-1]["date"] if rec.get("points") else None))
                       for u, rec in seed["series"].items()},
        }
    if days:
        out["iv"] = hkexdata.iv_surface(days, UNDERLYINGS)
        out["iv_dates"] = [d["date"] for d in days]
        out["status"] = "ok"
    if part.get("status") == "ok":
        out["status"] = "ok"
    if out["status"] == "missing":
        out["note"] = ("未搵到 HKEX 期權檔 → 先跑 scripts/collect_hkex_derivatives.py "
                       "同 scripts/collect_hkex_participant_oi.py（每日簡報會自動補）")
    try:
        out["analysis"] = _analysis(out, data, seed)
    except Exception as e:  # noqa: BLE001  解讀層出錯唔准拖垮取數
        out["analysis"] = {"status": "error", "note": f"{type(e).__name__}: {e}"}
    return out


def _analysis(res: dict, data: dict, seed: dict) -> dict:
    """程式側解讀用指標：IV 分位／變化／對已實現波動、參與者持倉合計與象限。

    呢啲全部係**狀態描述**。有冇預測力要睇回測結論（見 verdicts），模型唔准自行加邊際。
    """
    out: dict = {"iv": {}, "participant": {}, "verdicts": [VERDICT_FUT_OI, VERDICT_IV]}
    surface = res.get("iv") or {}

    closes = ((data.get("hsi_history") or {}).get("HSI")) or []
    cl = [c.get("close") for c in closes if isinstance(c.get("close"), (int, float))]
    rv20 = _rv_ann(cl)

    for u in UNDERLYINGS:
        hist = hkexdata.iv_history(u, seed, surface)
        if not hist:
            continue
        atm = hist[-1].get("atm")
        ivs = [p["atm"] for p in hist if p.get("atm")]
        # v4.8.6：分位**唔計自身**（之前把当期值都擺入分母 → 最新值永遠至少 1/n，
        # 而且最高只能報 100%，讀者會以為「歷史最高」）。而家係「過去 N 個觀測入面有幾多個 <= 而家」。
        prior = [p["atm"] for p in hist[:-1] if p.get("atm")]
        rec = {"n_hist": len(hist), "hist_from": hist[0]["date"], "hist_to": hist[-1]["date"],
               "atm": atm, "atm_rank": _pct_rank(prior, atm), "n_prior": len(prior),
               "atm_med": round(sorted(prior)[len(prior) // 2], 2) if prior else None,
               "atm_chg_4w": _chg(hist, "atm", 28),
               "skew": hist[-1].get("skew"), "skew_chg_4w": _chg(hist, "skew", 28),
               "rv20": rv20 if u in RV_INDEX else None}
        if rec["rv20"] is not None and atm is not None:
            rec["iv_minus_rv"] = round(atm - rec["rv20"], 2)
        # 本期日檔標咗「口径可疑」→ 分位都要帶住同一個標記，唔准只喺上面張表標
        ser = ((surface.get("by_underlying") or {}).get(u) or {}).get("series") or []
        if ser and ser[-1].get("suspect"):
            rec["suspect"] = True
        out["iv"][u] = rec
    if rv20 is not None:
        out["rv20_note"] = f"恒指現貨 20 日已實現波動（年化）= {rv20}%"

    part = res.get("participant") or {}
    tb = part.get("tables") or {}
    L, Sh = tb.get("long_oi"), tb.get("short_oi")
    if L and Sh:
        p = {}
        for key, t in (("long", L), ("short", Sh)):
            tot, pct = t["total"], t["pct_of_market"]
            p[f"{key}_prev"], p[f"{key}_last"] = tot[0], tot[1]
            p[f"{key}_pct_prev"], p[f"{key}_pct_last"] = pct[0], pct[1]
            # 市場總 OI 由「Top10 合計 ÷ 佔市場比例」推導（兩側應接近，唔同就標出）
            try:
                p[f"mkt_{key}"] = round(tot[1] / (pct[1] / 100.0))
            except ZeroDivisionError:
                p[f"mkt_{key}"] = None
        if p.get("mkt_long") and p.get("mkt_short"):
            gap = abs(p["mkt_long"] - p["mkt_short"]) / p["mkt_short"] * 100
            p["mkt_oi"] = round((p["mkt_long"] + p["mkt_short"]) / 2)
            p["mkt_oi_consistent"] = gap <= 2.0
            p["mkt_oi_gap_pct"] = round(gap, 2)
        p["net_prev"] = p["long_prev"] - p["short_prev"]
        p["net_last"] = p["long_last"] - p["short_last"]
        p["net_chg"] = p["net_last"] - p["net_prev"]
        p["long_chg_pct"] = round((p["long_last"] - p["long_prev"]) / max(1, p["long_prev"]) * 100, 1)
        p["short_chg_pct"] = round((p["short_last"] - p["short_prev"]) / max(1, p["short_prev"]) * 100, 1)
        # 同期現貨（披露係上週期末 → 用現貨收市對照，唔係預測窗口）
        wks = part.get("weeks") or []
        iso_prev = _week_end(wks[0]) if wks else None
        iso_last = _week_end(wks[-1]) if wks else None
        if iso_prev and iso_last and cl:
            s0, s1 = _spot_on(closes, iso_prev), _spot_on(closes, iso_last)
            if s0 and s1:
                p["spot_prev_date"], p["spot_last_date"] = iso_prev, iso_last
                p["spot_prev"], p["spot_last"] = s0, s1
                p["spot_chg_pct"] = round((s1 / s0 - 1) * 100, 2)
                up = s1 >= s0
                oi_up = p["long_last"] >= p["long_prev"]
                p["quadrant"] = ("升市增倉" if (up and oi_up) else "升市減倉" if up
                                 else "跌市增倉" if oi_up else "跌市減倉")
        out["participant"] = p
    return out



def _analysis_lines(res: dict) -> list[str]:
    """解讀用指標（程式算好，模型照抄）。缺就寫缺，唔准補數。"""
    a = res.get("analysis") or {}
    if not a or a.get("status") == "error":
        return ["", f"> ⚠️ 解讀指標生成失敗：{a.get('note', '無輸出')}"]
    lines: list[str] = []
    ivm = a.get("iv") or {}
    if ivm:
        lines += ["", "**解讀用指標（程式計算，模型照抄、唔准改）**", "",
                  "| 產品 | ATM IV | 歷史分位 | 歷史中位 | 4 週 IV 變化 | Skew | 4 週 Skew 變化 | 20 日已實現波動 | IV−已實現 | 標記 |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for u, m in ivm.items():
            rank = f"{m['atm_rank']}%" if m.get("atm_rank") is not None else "樣本不足"
            lines.append(
                f"| {NAME_CN.get(u, u)} | {m.get('atm')}% | {rank} | {m.get('atm_med')}% "
                f"| {m.get('atm_chg_4w') if m.get('atm_chg_4w') is not None else '—'} "
                f"| {m.get('skew') if m.get('skew') is not None else '—'} "
                f"| {m.get('skew_chg_4w') if m.get('skew_chg_4w') is not None else '—'} "
                f"| {m.get('rv20') if m.get('rv20') is not None else '—'} "
                f"| {m.get('iv_minus_rv') if m.get('iv_minus_rv') is not None else '—'} "
                f"| {'⚠️ 口径可疑' if m.get('suspect') else ''} |")
        seed = res.get("iv_seed") or {}
        pts = (seed.get("points") or {}).get("HSI") or []
        lines += ["", f"> 分位口径：HKEX RP006 每週取樣種子 {pts[1] if len(pts) > 1 else '?'} → "
                      f"{pts[2] if len(pts) > 2 else '?'}（{pts[0] if pts else 0} 個星期點），"
                      "唔係日頻分位；**分位唔計自身**（分母係之前 N 個觀測）。"
                      "「IV−已實現」只用恒指現貨 20 日年化波動對照恒指系數產品，"
                      "個股期權冇現貨日線 → 留空。"]
    p = a.get("participant") or {}
    if p:
        lines += ["", "**參與者持倉合計與對照（程式計算）**", "",
                  "| 項目 | 上期末 | 本期末 | 變化 |", "|---|---|---|---|"]
        lines.append(f"| Top 10 長倉合計 | {p['long_prev']:,} 張 | {p['long_last']:,} 張 | "
                     f"{p['long_last'] - p['long_prev']:+,} 張（{p['long_chg_pct']:+.1f}%） |")
        lines.append(f"| Top 10 短倉合計 | {p['short_prev']:,} 張 | {p['short_last']:,} 張 | "
                     f"{p['short_last'] - p['short_prev']:+,} 張（{p['short_chg_pct']:+.1f}%） |")
        lines.append(f"| 淨差（長−短） | {p['net_prev']:+,} 張 | {p['net_last']:+,} 張 | {p['net_chg']:+,} 張 |")
        if p.get("mkt_oi"):
            ok = "兩側推導一致" if p.get("mkt_oi_consistent") else f"⚠️ 兩側推導差 {p.get('mkt_oi_gap_pct')}%"
            lines.append(f"| 市場總 OI（由佔比推導） | — | ≈{p['mkt_oi']:,} 張 | {ok} |")
        if p.get("spot_chg_pct") is not None:
            lines.append(f"| 同期恒指現貨（{p['spot_prev_date']} → {p['spot_last_date']}） "
                         f"| {p['spot_prev']:,.0f} | {p['spot_last']:,.0f} | {p['spot_chg_pct']:+.2f}% |")
            lines.append(f"| 持倉量×價格象限 | — | — | **{p.get('quadrant')}** |")
        lines += ["", "> 淨差（長−短）係**持倉規模差**，唔係淨看多／淨看空：參與者兩側同時掛倉（做市／對沖）"
                  "會把兩邊都推高。象限標籤只描述上週發生咗乜，唔係對下一週嘅判斷。"]
    for v in a.get("verdicts") or []:
        lines += ["", f"> 📉 **回測證據**：{v}"]
    return lines


def table(res: dict) -> str:
    lines = [f"### {TITLE}", ""]
    iv = res.get("iv")
    if iv and iv.get("by_underlying"):
        lines += ["**期權隱含波動率（HKEX 官方 RP006 檔，日終結算口径）**", "",
                  "| 產品 | 系列數 | 參考價（來源） | ATM IV | 5 日 IV 變化 | Skew | Skew 口径 | 標記 |",
                  "|---|---|---|---|---|---|---|---|"]
        for u, rec in iv["by_underlying"].items():
            ser = rec.get("series") or []
            if not ser:
                continue
            last = ser[-1]
            ivs = [s["atm"] for s in ser if s.get("atm")]
            chg = f"{ivs[-1] - ivs[0]:+.2f}" if len(ivs) >= 2 else "—"
            tag = "⚠️ 口径可疑" if last.get("suspect") else ""
            lines.append(f"| {NAME_CN.get(u, u)} | {last['n']:,} | {last['ref']}（{rec['ref_src']}） "
                         f"| {last['atm']}% | {chg} | {last['skew']} | {last['skew_basis']} | {tag} |")
        lines.append("")
        lines.append("> IV 係**市場點樣定價風險**嘅描述，唔係方向訊號。Skew「退化口径」= 未分 call/put，"
                     "只比較低/高行使價側。")
    for w in (iv or {}).get("warnings", []):
        lines += ["", f"> ⚠️ {w}"]
    part = res.get("participant") or {}
    if part.get("status") == "ok":
        lines += ["", "**恒指期貨 Top 10 參與者持倉（HKEX 每週披露，真未平仓張數）**", ""]
        if part.get("weeks"):
            lines.append(f"> 週期：{' ／ '.join(part['weeks'])}｜已累積 {part.get('n_weeks_stored', 0)} 個週期")
        for key, cn in (("long_oi", "長倉"), ("short_oi", "短倉")):
            t = (part.get("tables") or {}).get(key)
            if not t:
                continue
            tot = t["total"]
            lines.append(f"> {cn}合計 {tot[0]:,} → {tot[1]:,} 張（{(tot[1] - tot[0]) / max(1, tot[0]) * 100:+.1f}%）"
                         f"｜佔市場 OI {t['pct_of_market'][0]}% → {t['pct_of_market'][1]}%")
        sc = part.get("spread_change") or {}
        if sc:
            lines += ["", "| 參與者 | 長倉變化 | 短倉變化 | 長−短（方向性讀法） |", "|---|---|---|---|"]
            L = (part["tables"].get("long_oi") or {}).get("moves") or {}
            Sh = (part["tables"].get("short_oi") or {}).get("moves") or {}
            for p, v in list(sc.items())[:6]:
                lines.append(f"| {p} | {L.get(p, {}).get('delta_pp', 0):+.2f}pp "
                             f"| {Sh.get(p, {}).get('delta_pp', 0):+.2f}pp | {v:+.2f}pp |")
            lines += ["", "> ⚠️ 三個硬限制：參與者**匿名**（唔係券商名）、**每週**、只**恒指期貨**（冇期權行權價維度）。"
                      "長倉同短倉**同時**擴大＝倉位規模擴大（做市／對沖性質），唔係方向性睇多；"
                      "要睇方向只可以用「長−短」呢一欄，而且佢係描述唔係預測。"]
    lines += _analysis_lines(res)
    if res.get("status") == "missing":
        lines += [f"> {res.get('note', '數據缺失')}", "",
                  "> ⚠️ HKEX 免費檔**冇 per-strike 未平仓量**；要行使價層級持倉只能付费或用券商 API。"
                  "唔會用 IV 或成交量冒充持倉。"]
    return "\n".join(lines)


def digest_short(res: Optional[dict], oi: Optional[dict] = None) -> str:
    """Discord 用嘅**一句**摘要（程序生成、精簡）。缺 analysis 就退化到 digest。

    用戶 2026-11-26 要求：新增嘅期權／期貨分析要有簡要文字到 Discord，而且 Discord 文字盡量精簡
    → 呢度只俾「而家喺邊＋上週發生咗乜」，唔搬表、唔搬回測結論（嗰啲喺附件）。
    """
    if not res or res.get("status") == "missing":
        return ""
    a = res.get("analysis") or {}
    if not a or a.get("status") == "error":
        return digest(res)[:300]
    bits = []
    ivm = a.get("iv") or {}
    for u in ("HSI", "TCH", "ALB"):
        m = ivm.get(u)
        if not m or m.get("atm") is None:
            continue
        rank = f"（分位 {m['atm_rank']:.0f}%）" if m.get("atm_rank") is not None else ""
        bits.append(f"{NAME_CN.get(u, u)} IV {m['atm']:.1f}%{rank}")
    hsi = ivm.get("HSI") or {}
    if hsi.get("atm_chg_4w") is not None:
        bits.append(f"4 週 {hsi['atm_chg_4w']:+.1f}")
    if hsi.get("iv_minus_rv") is not None:
        bits.append(f"IV−已實現 {hsi['iv_minus_rv']:+.1f}pp")
    p = a.get("participant") or {}
    if p.get("quadrant"):
        bits.append(f"大戶上週 {p['quadrant']}"
                    f"（長 {p['long_chg_pct']:+.1f}%／短 {p['short_chg_pct']:+.1f}%、淨差 {p['net_chg']:+,} 張）")
    if oi and oi.get("status") == "ok":
        seg = f"期貨 OI {int(oi['oi']):,} 張（分位 {oi['oi_pct_rank']:.0f}%"
        if oi.get("d5") is not None:
            seg += f"、5 日 {oi['d5']:+,}"
        if oi.get("roll_suspect"):
            seg += "⚠️換月"
        bits.append(seg + "）")
    return "｜".join(bits)


def digest(res: Optional[dict]) -> str:
    if not res or res.get("status") == "missing":
        return f"**{TITLE}：** 數據缺失（HKEX 期權檔未累積）。"
    bits = []
    iv = res.get("iv") or {}
    for u, rec in (iv.get("by_underlying") or {}).items():
        ser = rec.get("series") or []
        if ser and ser[-1].get("atm"):
            tag = "（口径可疑）" if ser[-1].get("suspect") else ""
            bits.append(f"{NAME_CN.get(u, u)} ATM IV {ser[-1]['atm']}%{tag}")
    part = res.get("participant") or {}
    if part.get("status") == "ok":
        sc = (part.get("spread_change") or {})
        top = list(sc.items())[0] if sc else None
        if top:
            bits.append(f"參與者持倉：{top[0]} 長−短 {top[1]:+.2f}pp")
    a = res.get("analysis") or {}
    for u, m in (a.get("iv") or {}).items():
        if u == "HSI" and m.get("atm_rank") is not None:
            bits.append(f"恒指 ATM IV 分位 {m['atm_rank']}%（{m['hist_from']} 起 {m['n_hist']} 週點）")
            if m.get("iv_minus_rv") is not None:
                bits.append(f"IV−20 日已實現 {m['iv_minus_rv']:+.2f}pp")
    p = a.get("participant") or {}
    if p.get("quadrant"):
        bits.append(f"上週持倉×價格：{p['quadrant']}（長 {p['long_chg_pct']:+.1f}%／短 {p['short_chg_pct']:+.1f}%、"
                    f"現貨 {p.get('spot_chg_pct'):+.2f}%）")
    return f"**{TITLE}：** " + "；".join(bits) if bits else f"**{TITLE}：** 已取檔，但可算指標不足。"


def appendix(res: Optional[dict]) -> str:
    if not res:
        return ""
    lines = [f"### 附錄：{TITLE} 口径與限制", ""]
    if res.get("iv_dates"):
        lines.append(f"- 期權檔日期：{res['iv_dates'][0]} → {res['iv_dates'][-1]}"
                     f"（{len(res['iv_dates'])} 日）。HKEX RP006 起點約 2023 年末"
                     "（實測 2024-01-02 有、2023-10-03 404）→ 回測可用約 2 年。")
    part = res.get("participant") or {}
    if part.get("status") == "ok":
        lines.append(f"- 參與者持倉：已累積 {part.get('n_weeks_stored', 0)} 個週期。"
                     "頁面只渲染最新兩週 → 要每週向前累積，唔係歷史庫。")
    lines += ["- 數據源：HKEX 官方免費檔（RP006 Series Prices Raw Data File）"
              "＋ HKEX 官網「Market Share Data on HSI Futures」。",
              "- RP006 欄位含**結算價＋隱含波動率**，**冇未平仓量**；"
              "call/put 分類係內在價值擬合推導（官方 File Format 規格未攞到），推唔到嘅系列唔入 skew。",
              "- 期權乘數與期貨乘數未計：恒指期貨 1 點 = 50 港元、小恒指 10 港元；"
              "未計手續費、滑點、按金。"]
    for w in ((res.get("iv") or {}).get("warnings") or []):
        lines.append(f"- ⚠️ {w}")
    return "\n".join(lines)
