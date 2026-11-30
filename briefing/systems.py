# -*- coding: utf-8 -*-
"""三系統技術判斷對恒指的機械化判斷（取代舊版「關鍵支持/阻力位」的即興技術分析）。

三套系統各自成線，互不混用規則（v4.3 起 VCP／雙均線退用，分工備註：hunter＝純價格行為、dual-ma＝雙均線、
jlaw＝VCP 趨勢突破、us-momentum＝動量、chanlun＝纏論結構）：

    ① 量價系統   ← 獵人交易系統（用戶要求簡報裡輸出名為「量價系統」；全白圖、位置先於方向）
    ② 雙均線系統 ← SMA+EMA 三組均線、排列/密集、對數斜率「幾點鐘」、抵扣價推演
    ③ VCP 系統   ← Minervini/J.Law 波動收窄突破（做空側走「做空創新低」鏡像）
    ④ 動量系統   ←  Warrior 式動量（只交易「已經在動」的：突破/新高新低/回踩/假突破反轉）
    ⑤ 纏論系統   ←  筆 → 筆中樞 → 三買/三賣（背馳三口徑作記錄，見附錄）
    ⑥ 三系統綜合 ←  多數票 ≥2 才下注，入場/止損/目標取同向系統的統計中位

三條硬設計（這是整套東西能不能被審計的关键，改之前先讀）：

1. **走前式重放（point-in-time）**：第 i 日的判斷只能用 bars[0..i]（含 i 这根**已收盤**日 K），
   倉在 i+1 那根建立。所有「過往勝率 / 累積贏輸點數」都是这样重放出來的，不是事后挑位。
   同一根 bar 內止損與目標都觸及時，**一律按止損先成交**（悲觀假設）。
2. **三系統共用同一樣本窗口**（`min_live_bars=250`，即 SMA250 預熱；退用嘅雙均線都係同一個理由），
   否則勝率之間不可比。
3. **全部參數凍結在本檔 P 常數表**，每個信號帶 rule_ids 回接技能出處；正文不得自己发明位。

數據前提：恒指日 K（騰訊 fqkline，前復權，含成交額 but **無成交量**）。
指数层面的「量能」一律用**成交額**（億港元）作代理，凡用到它的規則都在輸出裡标「成交額代理」。
本檔所有數字都是**日線級、鏡像重放、未計手续费滑點**，不是可实现盈亏承诺（见 appendix 的紅線段）。
"""
from __future__ import annotations

import datetime as dt
import math
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# 系統登記
# ---------------------------------------------------------------------------
# v4.3（用戶決定）：VCP 系統 與 雙均線系統 退出簡報任務。引擎與凍結參數照留喺倉內（P / ENGINE / CITES），
# 日後想重開只要加返入 SYSTEM_NAMES；但而家佢哋唔再進入任何表格、回測統計、附錄、prompt、圖表或通知，
# 亦唔再計入綜合層票數。退用理由（實測）：40 年日線下雙均線只有 26–28 筆、PF 0.59–0.66；
# VCP 只有 24–35 筆（勝率 CI 10–36%），樣本太細，加埋 30m/5m 層幾乎無参与 → 擺喺每日簡報得製造噪音。
SYSTEM_NAMES = ["量價系統", "動量系統", "纏論系統"]
RETIRED_NAMES = ["雙均線系統", "VCP系統"]
# 10A-2「逐日方向記帳」照舊列三個票數口徑（記帳係統計、唔係規則）；邊一個口徑等如而家嘅落單門檻，
# 喺使用處由 P["composite"]["votes_min"] 動態標，唔喺度寫死 ≥3。
_LEDGER_THRS = ("≥1 票", "≥2 票", "≥3 票")
COMPOSITE_NAME = "三系統綜合"
ALL_LINES = SYSTEM_NAMES + [COMPOSITE_NAME]

# 規則出處（rule_id → 課堂/附錄出處）。輸出裡的「依據」列只准引用這些句子，
# 模型不得自造引用；獵人的規則陳述按技能要求帶堂號＋時間碼。
CITES = {
    "H.pos": "位置先於方向（獵人 L01，內聯 router 規則）",
    "H.two_pos": "可操作位置只有兩類：支持/阻力 或 禁区（L09 [00:03:23]）",
    "H.retrace618": "回調只用 61.8，0.382/0.5 一律不做（L01；原話 L03 [02:26:19]）",
    "H.retr_over70": "回調超過 70% 屬過深、不视为有效回調（L02 [00:21:27]-[00:21:39]）",
    "H.no_buy_broken": "支持被有效跌破之後唔准喺嗰度接貨（L06 [01:13:08]）",
    "H.stop_first": "止蝕先係真真實實、先恁防守（L04 [01:32:58]/[01:33:51]）",
    "H.ext_targets": "目標只用延伸 1／1.618／2.618／4.236 四檔（L01 [01:22:22]-[01:22:34]）",
    "H.rr15": "最保守目標要大過止損距離、R:R ≥ 1.5（L01 [01:24:52]-[01:24:59]）",
    "H.resonance": "永遠唔可以用單一焦點做決定，要多條件共鳴（L12 [00:49:06]）",
    "H.2b": "假突破／2B（停動·翼動·假突破 2B·回測四類訊號，L03-L04 檔）",
    "H.retest": "突破回測入場（L07-L08 檔：吸貨/洗倉與回測）",
    "H.crash_ladder": "撞盤掛單 ladder 0.618／0.88（L09 [00:49:24]-[00:50:28]；0.88 首選止損）",
    "M.core2": "均線方向 = 價格最小阻力方向（雙均線核心信條 2）",
    "M.deduce": "抵扣價：今日 SMA 上行 ⟺ 今收 > N 根前收（附錄 A.3/H.2）",
    "M.clock": "五種趨勢類型（幾點鐘方向），加速段不追（附錄 B）",
    "M.align": "排列按規範順序逐條比較，極差 ≤2% 判密集（附錄 H.3/H.5）",
    "M.pullback": "穩定趨勢中回踩 60/120 均線組買入（附錄 E.2）",
    "M.no_trade_mid": "横盤震盪中期不建議交易，除非密集+剛形成排列（禁止事項）",
    "M.exit_same": "什麼原則進，就什麼原則出（附錄 F.2）",
    "M.bottom_build": "沒有底部構造就不會見底；在可能改變均線方向的位置行動（附錄 C.4）",
    "V.trend": "只做趨勢交易：順勢而為，做多創新高（系統核心原則 1、贏家守則 13）",
    "V.vcp": "VCP 波動收窄＋樞紐點＋形態期量能萎縮（買入前檢查清單）",
    "V.no_chase5": "不要高於突破點 5% 以上追入（贏家守則 8）",
    "V.rr2": "回報與風險比率經常維持高於 2:1（贏家守則 17）",
    "V.stop": "每一個交易必須設置停損點（贏家守則 1）",
    "V.short_new_low": "做空創新低的股票（沽空系統／守則 13）",
    "O.moving": "只交易「已經在動」的股票：買高、賣更高，不猜底（核心原則 2）",
    "O.rr2": "盈虧比至少 2:1，每筆先設止損（核心原則 4）",
    "O.momentum8": "動量 Setup：HOD 突破／VWAP 突破／微回撤／半整數關口（entry-setups）",
    "O.fake_break": "做空 Setup：假突破／VWAP 衰竭／跳空回落（Pro）",
    "O.time_stop": "時間紀律：10:00 前未賺錢就收工（Pro）→ 日線近似為持有不超過 N 根",
    "C.bi": "筆：包含處理後分型 + min_bi_len（纏論技能 §3，mbl=6 ≈ 老筆）",
    "C.center": "筆中樞＝相鄰三筆重疊區 [ZD,ZG]（本技能自寫口徑，非 czsc 退化中枢）",
    "C.third": "三買＝突破中枢後回抽不回中枢；三賣鏡像（原著定義）",
    "C.beichi": "背馳三口徑（位移/線圖面積/DIF 峰），單口徑不得單獨引用（技能 §4）",
    "C.prov": "序列末尾的離開段一律按未完成處理（技能 §4 provisional）",
    "X.no_cost": "机房規則（非課堂原話）：同 bar 止損優先、樣本未計手續費滑點、三系統同窗口可比",
    "X.target_ext": "用戶規則（非課堂原話）：開單必須潛在盈虧比 ≥2；結構目標唔夠遠時改用 ext×風險 延伸位，"
                   "而唔係直接放棄（盈虧比比勝率重要）",
    "O.waves": "用戶實盤經驗（非課堂原話）：動量只做前兩個升浪／跌浪嘅回調，第三浪之後成功率降低 → 寧願唔做（跌浪同理）",
    "H.waves": "用戶實盤經驗（非課堂原話）：同一條浪數上限套用到獵人（量價系統）——第 3 浪之後嘅回調唔做",
}

# ---------------------------------------------------------------------------
# 凍結參數（改任何一個都要在 changelog 寫明改了哪個；對應技能要求「參數門表」）
# ---------------------------------------------------------------------------
P: dict[str, Any] = {
    "start_i": 260,          # 走前式重放起點：三系統同窗口（<120/250 均線預熱不足會自行跳過）
    "min_live_bars": 250,    # 少於此數不給三系統判斷（缺數據 → 降級，不補值）
    "entry_valid_bars": 3,   # 掛單（限價/突破單）在之後幾根 K 線內有效
    "flat_gap_pts": 30.0,    # 與既有 DIS_FLAT_PT 對齊：小於此幅度的差當「持平」
    "atr_n": 14,
    "amount_avg_n": 20,
    "swing_atr": 1.2,        # 擺動pivot 的反轉閘（ATR 倍數）
    "hunter": {
        "retrace": 0.618, "retr_over70": 0.70,
        "ext": (1.0, 1.618, 2.618, 4.236), "ext_use": 1.0,
        "min_rr": 1.5, "impulse_min_atr": 1.2, "impulse_min_bars": 4,
        "target_ext": None,   # v4.4：結構目標唔夠 min_rr 時改用幾多 R 延伸（None=唔開，直接放棄）
        "max_waves": None,    # v4.6：None=唔限浪數；設 2 = 只做前兩個升/跌浪嘅回調（同動量同一條門）
        "stop_buf_atr": 0.15, "stop_max_atr": 2.2, "crash_stop_atr": 0.88,
        "near_atr": 0.50, "zone_tol_atr": 0.35, "max_hold": 15, "score_min": 3,
        "fake_max_atr": 0.8,
    },
    "dual_ma": {
        "groups": (20, 60, 120), "refs": (200,),
        "conv_pct": 2.0, "clock_win": 120,
        "bands": {"accel_up": 0.70, "stable_up": 0.18, "flat": -0.10, "stable_dn": -0.60},
        "zone_atr": 0.90, "zone_far_atr": 1.80, "stop_buf_atr": 0.60,
        "min_rr": 1.2, "max_hold": 60, "vol_break_mult": 1.2, "consol_bars": 20,
    },
    "vcp": {
        "ma_fast": 50, "ma_slow": 200, "pivot_lb": 20, "pivot_age": 3,
        "tight_atr_min": 1.2, "tight_atr_max": 4.5, "contract_ratio": 0.75,
        "vol_dry_max": 0.95, "vol_break": 1.20, "chase_max_pct": 5.0,
        "min_rr": 2.0, "max_hold": 30, "stop_consol": True,
    },
    "momentum": {
        "look": 20, "vol_break": 1.15, "time_stop": 3, "min_rr": 2.0,
        "max_waves": None,      # v4.4：None=唔限浪數；設 2 = 只做前兩個升/跌浪嘅回調
        "stop_atr": 1.0, "buf_atr": 0.05, "gap_min_atr": 0.20,
        "rs_look": 20, "strong_atr": 2.2, "micro_bars": 2,
    },
    "chan": {
        "min_bi_len": 6, "fractal_mode": "strict_both", "gap_mode": "no_gap",
        "center_units": 3, "third_within": 2, "third_max_age": 12,
        "near_atr": 0.80, "stop_buf_atr": 0.15, "min_rr": 1.5, "max_hold": 25,
        # v4.4 用戶規則開關（None=沿用舊行為；回測/簡報用 2.5 先至生效）
        "target_ext": None,
        "div_gate": False,   # 背馳只記錄，不否決三買/三賣（三口徑本身存在分歧，見技能 §4）
    },
    # v4.3：得返三套系統 → 門檻由 ≥3（全票）改做 ≥2（多數）。40 年實測：≥3 全票只得 7–8 筆（無統計力），
    # ≥2 票先至有 167–178 筆可用樣本（推倉 +9,655 點 / 唔推倉 −1,313 點）。
"composite": {"votes_min": 2, "max_hold": 15},
}

# 系統 → 引擎函數（在檔尾綁定，方便先行定義）
ENGINE: dict[str, Callable[..., dict]] = {}


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _f(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        return x if x == x else None
    if isinstance(v, str):
        s = v.strip().replace(",", "")
        try:
            x = float(s)
            return x if x == x else None
        except ValueError:
            return None
    return None


def clean_bars(raw: Any) -> list[dict]:
    """把日 K 清成「date<str, open/high/low/close<float」且升序、去重、剔 OHLC 倒掛的 bar。

    數據契約口徑：來源＝騰訊 fqkline（前復權）、頻率＝日、時區＝港股交易日。
    未收盤的 bar 已在採集層按 last_trade_date 過濾，這裡再防一次：呼叫方傳入的
    最後一根必須是已收盤（analyze 會把 as_of 寫進輸出）。
    """
    out: list[dict] = []
    seen: set[str] = set()
    for b in (raw or []):
        if not isinstance(b, dict):
            continue
        d = str(b.get("date") or "")
        o, h, l, c = (_f(b.get("open")), _f(b.get("high")), _f(b.get("low")), _f(b.get("close")))
        if not d or None in (o, h, l, c) or d in seen:
            continue
        if h < l or not (0 < o and 0 < h and 0 < l and 0 < c):
            continue
        seen.add(d)
        out.append({"date": d, "open": o, "high": h, "low": l, "close": c,
                    "amount_yi_hkd": _f(b.get("amount_yi_hkd")) or
                    ((_f(b.get("amount_hkd")) or 0.0) / 1e8 or None),
                    "raw": b})
    out.sort(key=lambda x: x["date"])
    return out


def sma_series(vals: list[float], n: int) -> list[Optional[float]]:
    out: list[Optional[float]] = [None] * len(vals)
    if n <= 0 or len(vals) < n:
        return out
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema_series(vals: list[float], n: int) -> list[Optional[float]]:
    """標準 EMA，種子 = 前 n 根算術平均（附錄 H.1 口徑）。"""
    out: list[Optional[float]] = [None] * len(vals)
    if n <= 0 or len(vals) < n:
        return out
    k = 2.0 / (n + 1)
    acc = 0.0
    prev = None
    for i, v in enumerate(vals):
        if i < n - 1:
            acc += v
            continue
        if i == n - 1:
            acc += v
            prev = acc / n
            out[i] = prev
            continue
        prev = v * k + prev * (1 - k)
        out[i] = prev
    return out


def atr_series(bars: list[dict], n: int = 14) -> list[Optional[float]]:
    """TR = max(h−l, |h−pc|, |l−pc|)；ATR = TR 的 n 根簡單平均（非 Wilder 遞推，機房口徑）。"""
    trs: list[float] = []
    for i, b in enumerate(bars):
        pc = bars[i - 1]["close"] if i else b["close"]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc)))
    return sma_series(trs, n)


def macd_series(closes: list[float], fast: int = 12, slow: int = 26, sig: int = 9
                ) -> tuple[list[float], list[float]]:
    """DIF = EMA12−EMA26，hist = DIF−DEA9。缺值補 0（只用於面積/峰值比較）。"""
    ef, es = ema_series(closes, fast), ema_series(closes, slow)
    dif = [(0.0 if (a is None or b is None) else a - b) for a, b in zip(ef, es)]
    dea = ema_series(dif, sig)
    hist = [d - (z or 0.0) for d, z in zip(dif, dea)]
    return dif, hist


def _mean(xs: list[float]) -> Optional[float]:
    return (sum(xs) / len(xs)) if xs else None


def _median(xs: list[float]) -> Optional[float]:
    if not xs:
        return None
    s = sorted(xs)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2.0


def _ratio(a: float, b: float) -> Optional[float]:
    """a÷b，b≈0 時 None（未知就是未知，不補 0）。"""
    return (a / b) if b and abs(b) > 1e-9 else None


def _lvl(v: Any) -> str:
    x = _f(v)
    return "—" if x is None else f"{x:,.0f}"


def _pts(v: Any) -> str:
    x = _f(v)
    return "—" if x is None else f"{x:+,.0f}"


# ---------------------------------------------------------------------------
# 指標上下文（全序列預算一次，引擎只讀第 i 格 → 走前式重放才不會 O(n²) 爆掉）
# ---------------------------------------------------------------------------
class Ctx:
    def __init__(self, bars: list[dict], p: dict = P):
        self.bars, self.p = bars, p
        c = [b["close"] for b in bars]
        self.closes, self.highs, self.lows = c, [b["high"] for b in bars], [b["low"] for b in bars]
        # 注意：呢度要收齊**所有會俾引擎當 key 撳嘅窗口**。v4.2 踩過坑：只收 ma_fast 唔收 ma_slow，
        # 日線 200 啱啱俾後面嘅字面值補到、睇唔出问题；30m 覆蓋成 8/40 之後 `sma[40]` KeyError，
        # 被 safe_plan 吞咗 → 表上表現成「VCP 零單」，睇落似市場冇形態，其實係程式壞。
        ns = set(list(p["dual_ma"]["groups"]) + list(p["dual_ma"]["refs"]) +
                 [5, 10, 20, p["vcp"]["ma_fast"], p["vcp"]["ma_slow"], p["momentum"]["look"],
                 200, 250, p["atr_n"], p["amount_avg_n"], p.get("clock_win", 0)])
        ns = {n for n in ns if isinstance(n, int) and n > 0}
        self.sma = {n: sma_series(c, n) for n in sorted(ns)}
        self.ema = {n: ema_series(c, n) for n in (9, 12, 20, 26,
                                                  *p["dual_ma"]["groups"])}
        self.atr = atr_series(bars, p["atr_n"])
        self._atr_tail = [a for a in self.atr if a is not None]
        amts = [(b["amount_yi_hkd"] or 0.0) for b in bars]
        self.amt_avg = sma_series(amts, p["amount_avg_n"])
        self.dif, self.hist = macd_series(c)
        self.piv = self._zigzag()
        self._cache: dict[int, Any] = {}
        self._pivq: dict[int, list] = {}     # pivot 查询缓存（按 i，保证无后视、且可复算）

    def atr_at(self, i: int) -> Optional[float]:
        a = self.atr[i] if 0 <= i < len(self.atr) else None
        if a is None and self._atr_tail:
            a = self._atr_tail[-1]
        return a

    def _zigzag(self) -> list[dict]:
        """ZigZag 擺動點：**只順序輸出**，每個 pivot 帶 confirm（呢根收盤之後先知道）。

        呢處有一個踩過的坑（v4.1 測試抓出）：之前喺呢度就把同類 pivot 替換成「更極端嘅後一根」，
        但 replacement 係由**未來**嘅 confirm 触发嘅 → 第 i 日睇到嘅 pivot 集合會隨未来变化，
        屬前視偏差。所以本函數只吐原始事件，去重放到 `pivots(i)` 查询时做（随 i 单调，可复算）。
        """
        bars, p = self.bars, self.p
        mult, piv = p["swing_atr"], []
        ch, ci, cl, li = bars[0]["high"], 0, bars[0]["low"], 0
        trend = 0
        for i, b in enumerate(bars):
            a = self.atr_at(i)
            thr = mult * (a or (b["high"] * 0.01))
            if b["high"] > ch:
                ch, ci = b["high"], i
            if b["low"] < cl:
                cl, li = b["low"], i
            if trend >= 0 and ch - b["low"] >= thr:
                piv.append({"kind": "high", "bar": ci, "price": ch, "confirm": i})
                trend, cl, li = -1, b["low"], i
            elif trend <= 0 and b["high"] - cl >= thr:
                piv.append({"kind": "low", "bar": li, "price": cl, "confirm": i})
                trend, ch, ci = 1, b["high"], i
        return piv

    def pivots(self, i: int) -> list[dict]:
        """已確認 pivot（按 bar 升序、同類只留最極端）。結果對 i 單調 → 無前視。"""
        cached = self._pivq.get(i)
        if cached is not None:
            return cached
        seq = sorted([q for q in self.piv if q["confirm"] <= i], key=lambda q: q["bar"])
        out: list[dict] = []
        for q in seq:
            if out and q["bar"] <= out[-1]["bar"]:
                continue
            if out and out[-1]["kind"] == q["kind"]:
                better = (q["price"] > out[-1]["price"]) if q["kind"] == "high" else (q["price"] < out[-1]["price"])
                if better:
                    out[-1] = q
                continue
            out.append(q)
        self._pivq[i] = out
        return out

    # ---- 共用判定 -------------------------------------------------------
    def hh_hl(self, i: int) -> Optional[str]:
        pv = self.pivots(i)
        highs = [q for q in pv if q["kind"] == "high"]
        lows = [q for q in pv if q["kind"] == "low"]
        if len(highs) < 2 or len(lows) < 2:
            return None
        hh = highs[-1]["price"] > highs[-2]["price"]
        hl = lows[-1]["price"] > lows[-2]["price"]
        lh = highs[-1]["price"] < highs[-2]["price"]
        ll = lows[-1]["price"] < lows[-2]["price"]
        if hh and hl:
            return "up"
        if lh and ll:
            return "down"
        return "range"

    def nearest_below(self, i: int, levels: list[Optional[float]], spot: float) -> Optional[float]:
        xs = sorted([x for x in levels if x is not None and x < spot], reverse=True)
        return xs[0] if xs else None

    def nearest_above(self, i: int, levels: list[Optional[float]], spot: float) -> Optional[float]:
        xs = sorted([x for x in levels if x is not None and x > spot])
        return xs[0] if xs else None

    def amount_ratio(self, i: int, n: Optional[int] = None) -> Optional[float]:
        avg = self.amt_avg[i]
        a = self.bars[i]["amount_yi_hkd"]
        if not avg or a is None:
            return None
        return a / avg

    def rs_note(self, i: int) -> str:
        """恒指自身 20 日動量 vs 前 20 日（相對強弱旁註，不參與任何計分）。"""
        n = self.p["momentum"]["rs_look"]
        if i < 2 * n:
            return ""
        r1 = self.closes[i] / self.closes[i - n] - 1
        r2 = self.closes[i - n] / self.closes[i - 2 * n] - 1
        return f"恒指近 {n} 日{(r1 * 100):+.1f}%（對前 {n} 日{(r2 * 100):+.1f}%）"


# ---------------------------------------------------------------------------
# 計畫物件
# ---------------------------------------------------------------------------
def plan(sys_name: str, side: str, entry: Optional[float], stop: Optional[float],
         target: Optional[float], setup: str, why: list[str], gates: dict, score: tuple,
         rule_ids: list[str], *, entry_type: str = "limit", max_hold: Optional[int] = None,
         extra: Optional[dict] = None) -> dict:
    """side ∈ {做多, 做空, 觀望}；觀望也要帶著當前位置（支持/阻力）回來，不能交空白。"""
    a, b = _f(entry), _f(stop)
    risk = None if (a is None or b is None) else abs(a - b)
    rr = None
    if risk and _f(target) is not None:
        rr = abs(target - a) / risk if risk else None
    ex = extra or {}
    _atr = _f(ex.get("atr"))
    wide = bool(_atr and risk and risk > 3 * _atr)
    if wide:
        why = list(why) + [f"止損距離 {risk:,.0f} 點 = {risk / _atr:.1f}×ATR14（超過 3×ATR）→ 呢檔位對日線指數偏闊；"
                           "實際執行若改用牛熊證/期指，風報比會因行權價、財務費用、換倉而变形，"
                           "表入面嘅「點數」唔等同實際可實現損益"]
    return {"sys": sys_name, "side": side, "entry": a, "stop": _f(stop), "target": _f(target),
            "risk_pts": None if risk is None else round(risk, 1),
            "rr": None if rr is None else round(rr, 2), "wide_stop": wide,
            "entry_type": entry_type, "setup": setup, "why": why, "gates": gates,
            "score": list(score), "rules": rule_ids,
            "max_hold": max_hold, "extra": ex}


def flat(sys_name: str, setup: str, why: list[str], gates: dict, score: tuple,
         rule_ids: list[str], levels: Optional[dict] = None, max_hold: Optional[int] = None,
         extra: Optional[dict] = None) -> dict:
    pl = plan(sys_name, "觀望", None, None, None, setup, why, gates, score, rule_ids,
              max_hold=max_hold)
    pl["extra"]["levels"] = levels or {}
    pl["extra"].update(extra or {})
    return pl


# ---------------------------------------------------------------------------
# ① 量價系統（獵人）
# ---------------------------------------------------------------------------
def plan_hunter(bars: list[dict], cx: Ctx, i: int, prev_plan: Optional[dict] = None) -> dict:
    """全白圖：支持/阻力＋61.8 回調＋突破回測＋2B 假突破；無任何技术指标。"""
    hp, name = cx.p["hunter"], "量價系統"
    spot = cx.closes[i]
    a = cx.atr_at(i)
    pv = cx.pivots(i)
    highs = [q for q in pv if q["kind"] == "high"]
    lows = [q for q in pv if q["kind"] == "low"]
    if a is None or len(pv) < 4 or len(highs) < 2 or len(lows) < 2:
        return flat(name, "資料不足", ["擺動結構不足 4 個已確認 pivot → 按技能「睇唔明唔做」跳過"],
                    {"結構就緒": False}, (0, 3), ["H.pos"])
    # 支持/阻力（最近的一條已確認 pivot）
    sup = max([q["price"] for q in lows if q["price"] < spot], default=None)
    res = min([q["price"] for q in highs if q["price"] > spot], default=None)
    lvl = {"支持": sup, "阻力": res, "支持距現貨": None if sup is None else round(spot - sup, 0),
           "阻力距現貨": None if res is None else round(res - spot, 0)}
    trend = cx.hh_hl(i) or "range"
    # 已破位嘅舊水平（先破後回踩，先決条件：舊阻力变支持 / 舊支持变阻力）
    broken_res = max([q["price"] for q in highs if q["price"] < spot * 0.999], default=None)
    broken_sup = min([q["price"] for q in lows if q["price"] > spot * 1.001], default=None)
    # 2B 假突破（今日高點破前一個 pivot 高、收盤回到其下）
    fake = None
    ref_h = highs[-1]
    if ref_h["bar"] != i and cx.highs[i] > ref_h["price"] and cx.closes[i] < ref_h["price"]:
        ov = cx.highs[i] - ref_h["price"]
        if ov <= hp["fake_max_atr"] * a:
            fake = {"level": ref_h["price"], "over_pts": round(ov, 1), "hi": cx.highs[i]}
    # 2B 鏡像（今日低點插破前一個 pivot 低、收盤回到其上）
    fake_dn = None
    ref_l = lows[-1]
    if ref_l["bar"] != i and cx.lows[i] < ref_l["price"] and cx.closes[i] > ref_l["price"]:
        ov = ref_l["price"] - cx.lows[i]
        if ov <= hp["fake_max_atr"] * a:
            fake_dn = {"level": ref_l["price"], "over_pts": round(ov, 1), "lo": cx.lows[i]}
    # 回測（突破後回踩舊阻力不破、收盤仍在其上 → 舊阻力變支持）
    retest = None
    if broken_res is not None and cx.closes[i] > broken_res and \
            min(cx.lows[max(0, i - 2):i + 1]) >= broken_res - hp["zone_tol_atr"] * a:
        retest = {"level": broken_res, "kind": "up"}
    if retest is None and broken_sup is not None and cx.closes[i] < broken_sup and \
            max(cx.highs[max(0, i - 2):i + 1]) <= broken_sup + hp["zone_tol_atr"] * a:
        retest = {"level": broken_sup, "kind": "down"}
    # 61.8 回調（第一段 impulse → 回調）
    leg = None
    seq = pv[-2:]
    if len(seq) == 2:
        p1, p2 = seq[0], seq[1]
        if p1["kind"] != p2["kind"]:
            rng = abs(p2["price"] - p1["price"])
            nbars = abs(p2["bar"] - p1["bar"]) + 1
            dirn = "up" if p2["kind"] == "high" else "down"
            if rng >= hp["impulse_min_atr"] * a and nbars >= hp["impulse_min_bars"]:
                if dirn == "up":
                    fib = p2["price"] - hp["retrace"] * rng
                    dd = (p2["price"] - min(cx.lows[p2["bar"]:i + 1])) / rng
                    leg = {"dir": "up", "from": p1["price"], "to": p2["price"], "rng": rng,
                           "entry": fib, "depth": dd, "pivot_bar": p2["bar"]}
                else:
                    fib = p2["price"] + hp["retrace"] * rng
                    dd = (max(cx.highs[p2["bar"]:i + 1]) - p2["price"]) / rng
                    leg = {"dir": "down", "from": p1["price"], "to": p2["price"], "rng": rng,
                           "entry": fib, "depth": dd, "pivot_bar": p2["bar"]}
    # 支持跌破 → 唔准喺嗰度接貨（硬規則：舊支持被有效跌破後唔准喺該位做多）
    support_broken = bool(broken_sup is not None and cx.closes[i] < broken_sup - 0.15 * a
                          and (i == 0 or cx.closes[i - 1] < broken_sup))
    res_broken_up = bool(broken_res is not None and cx.closes[i] > broken_res + 0.15 * a)
    gates = {"支持/阻力成立": bool(sup or res),
             "61.8 回調在容忍帶內(≤70%)": bool(leg and leg["depth"] <= hp["retr_over70"]),
             "支持未被有效跌破": not support_broken,
             "阻力未被有效突破": not res_broken_up,
             "大級別同向": False, "成交額放量": False,
             "止損距離在可控範圍": False, "價格已到觸發區(±0.5×ATR)": False}
    why: list[str] = []
    rules = ["H.pos", "H.two_pos"]
    # 選信號優先級寫死：2B 假突破/假跌破 > 突破回測 > 61.8 回調
    # （寫死優先級係因為「同一張圖可以有多個講得出嘅位」，如果留俾人揀，勝率就唔可復算）
    cand = None
    if fake:
        cand = {"side": "做空", "setup": f"2B 假突破：高點衝破 {fake['level']:,.0f} "
                                         f"{fake['over_pts']:+.0f} 點後收回其下",
                "entry": fake["level"], "entry_type": "limit",
                "stop": fake["hi"] + hp["crash_stop_atr"] * a,
                "leg": None, "rules": rules + ["H.2b", "H.crash_ladder", "H.stop_first"]}
        gates["大級別同向"] = (trend == "down")
    elif fake_dn:
        cand = {"side": "做多", "setup": f"假跌破（2B 鏡像）：低點插破 {fake_dn['level']:,.0f} "
                                         f"{fake_dn['over_pts']:+.0f} 點後收回其上",
                "entry": fake_dn["level"], "entry_type": "limit",
                "stop": fake_dn["lo"] - hp["crash_stop_atr"] * a,
                "leg": None, "rules": rules + ["H.2b", "H.crash_ladder", "H.stop_first"]}
        gates["大級別同向"] = (trend == "up")
    elif retest:
        up = retest["kind"] == "up"
        lv0 = retest["level"]
        cand = {"side": "做多" if up else "做空",
                "setup": f"突破回測：舊{'阻力轉支持' if up else '支持轉阻力'} {lv0:,.0f} 回踩不破",
                "entry": lv0, "entry_type": "limit",
                "stop": (lv0 - hp["crash_stop_atr"] * a) if up else (lv0 + hp["crash_stop_atr"] * a),
                "leg": None, "rules": rules + ["H.retest", "H.stop_first"]}
        gates["大級別同向"] = (trend == ("up" if up else "down"))
        if up:
            gates["支持未被有效跌破"] = not support_broken
        else:
            gates["阻力未被有效突破"] = not res_broken_up
    elif leg and leg["depth"] <= hp["retr_over70"]:
        up = leg["dir"] == "up"
        crossed = (spot < leg["entry"] - 0.15 * a) if up else (spot > leg["entry"] + 0.15 * a)
        if crossed:
            why.append(f"現貨已穿過 61.8 位 {leg['entry']:,.0f}"
                       f"（{'低' if up else '高'}於該位 {abs(spot - leg['entry']):,.0f} 點）"
                       "→ 该檔 61.8 已失效，唔追；按規則只用 61.8，唔改用 0.382/0.5 補位")
        else:
            cand = {"side": "做多" if up else "做空",
                    "setup": f"61.8 回調：第一段 {leg['from']:,.0f}→{leg['to']:,.0f}"
                             f"（幅度 {leg['rng']:,.0f} 點）回調目標 {leg['entry']:,.0f}，"
                             f"目前深度 {leg['depth'] * 100:.0f}%",
                    "entry": leg["entry"], "entry_type": "limit",
                    "stop": (leg["from"] - hp["stop_buf_atr"] * a) if up else (leg["from"] + hp["stop_buf_atr"] * a),
                    "leg": leg, "rules": rules + ["H.retrace618", "H.retr_over70", "H.stop_first"]}
            gates["大級別同向"] = (trend == ("up" if up else "down"))
            if up:
                gates["支持未被有效跌破"] = not support_broken
            else:
                gates["阻力未被有效突破"] = not res_broken_up
    if cand is None:
        if not why:
            why.append("圖上沒有可操作位置（不在支持/阻力、不在 61.8、未見假突破/回測）"
                       "→ 按信條「一系就系支持阻力一系就系禁区，兩樣都唔係嘅位就唔係位」跳過")
        if leg and leg["depth"] > hp["retr_over70"]:
            why.append(f"最近一段回調已達 {leg['depth'] * 100:.0f}%（>70%）→ 不視為有效回調")
        if support_broken:
            why.append(f"舊支持 {broken_sup:,.0f} 已被有效跌破 → 按規則禁止喺該位接貨做多")
        if res_broken_up:
            why.append(f"舊阻力 {broken_res:,.0f} 已被有效突破 → 按規則禁止喺該位撈頂做空")
        return flat(name, "沒有可操作位置", why, gates, (0, 5), rules, levels=lvl,
                    max_hold=hp["max_hold"])

    up = cand["side"] == "做多"
    entry, stop = cand["entry"], cand["stop"]
    # 只保留与本次方向相关的否决门；另一侧的门删掉，免得输出里出现「做多但阻力被突破✗」这种误导
    for _irrelevant in ((["阻力未被有效突破"] if up else ["支持未被有效跌破"])):
        gates.pop(_irrelevant, None)
    if (up and stop >= entry) or ((not up) and stop <= entry):
        return flat(name, "止損位置無法落在入場另一側", ["結構與入場位關係不成立 → 放棄"],
                    gates, (0, 3), cand["rules"], levels=lvl, max_hold=hp["max_hold"])
    risk = abs(entry - stop)
    # v4.6 用戶規則：同動量一樣，只做前 N 個升浪／跌浪嘅回調，第 N+1 浪之後唔做。
    hw = hp.get("max_waves")
    if hw:
        w = wave_count(cx, i, cand["side"])
        gates[f"喺前 {hw} 浪之內（第 {hw + 1} 浪後唔做）"] = bool(w <= hw)
        if w > hw:
            why.append(f"呢一段已行到第 {w} 浪（>上限 {hw}）→ 按用戶規則唔做第 {hw + 1} 浪之後嘅回調")
            return flat(name, f"浪數已達 {w}（超過上限 {hw}）", why, gates, (0, 3),
                        cand["rules"] + ["H.waves"], levels=lvl, max_hold=hp["max_hold"])
    # 目標只用四檔延伸，取「第一個满足 R:R≥1.5」的檔位；都唔满足 → 唔開單
    base = cand["leg"]["rng"] if cand["leg"] else risk
    target, ext_used = None, None
    for e in hp["ext"]:
        t = entry + e * base if up else entry - e * base
        if abs(t - entry) >= hp["min_rr"] * risk:
            target, ext_used = t, e
            break
    if target is None:
        target = entry + hp["ext_use"] * base if up else entry - hp["ext_use"] * base
    if abs(target - entry) < hp["min_rr"] * risk:
        # 用戶規則：結構目標唔夠遠唔代表放棄，改用 ext×風險 延伸位（盈虧比優先於勝率）。
        # target_ext 未設（None）→ 維持舊行為：唔開單。
        te = hp.get("target_ext")
        if te and te >= hp["min_rr"]:
            target, ext_used = (entry + te * risk if up else entry - te * risk), te
            why.append(f"結構目標細過止損距離 {risk:,.0f} 點 → 改用 {te}R 延伸目標 {target:,.0f}"
                       f"（用戶規則：結構位唔夠就用延伸位）")
            rules_used = ["H.rr15", "H.ext_targets", "X.target_ext"]
        else:
            why.append(f"最保守目標（延伸 1.0×{base:,.0f} 點）細過止損距離 {risk:,.0f} 點 → 按規則唔開單")
            return flat(name, "R:R 不足 1.5", why, gates, (0, 3), ["H.rr15", "H.ext_targets"],
                        levels=lvl, max_hold=hp["max_hold"])
    else:
        rules_used = ["H.rr15", "H.ext_targets"]
    # 共鳴計分（信條 9：唔准用單一焦點）。只計「加分條件」，否決型門（跌破/突破）唔計分、只一票否決。
    ar = cx.amount_ratio(i)
    gates["成交額放量"] = bool(ar and ar >= 1.1)
    gates["止損距離在可控範圍"] = bool(risk <= hp["stop_max_atr"] * a)
    near = abs(spot - entry) <= hp["near_atr"] * a
    gates["價格已到觸發區(±0.5×ATR)"] = near
    RES_KEYS = ("大級別同向", "成交額放量", "止損距離在可控範圍",
                "價格已到觸發區(±0.5×ATR)", "61.8 回調在容忍帶內(≤70%)")
    score = sum(1 for k in RES_KEYS if gates.get(k))
    why.append(cand["setup"])
    why.append(f"現貨 {spot:,.0f}；支持 {_lvl(sup)}／阻力 {_lvl(res)}；擺動結構 {trend}")
    if ar is not None:
        why.append(f"今日成交額為 20 日均量 {ar:.2f} 倍（指数無成交量，用量能代理）")
    if not near:
        why.append(f"入場位距現貨 {abs(spot - entry):,.0f} 點（>0.5×ATR）→ 屬掛單等待，唔係現價追")
    if score < hp["score_min"]:
        why.append(f"共鳴計分 {score}/{len(RES_KEYS)} < {hp['score_min']} → 條件未足，按「冇訊號＝唔做」跳過")
        return flat(name, "共鳴條件不足", why, gates, (score, len(RES_KEYS)),
                    cand["rules"] + ["H.resonance"], levels=lvl, max_hold=hp["max_hold"])
    return plan(name, cand["side"], entry, stop, target, cand["setup"], why, gates,
                (score, len(RES_KEYS)), cand["rules"] + rules_used + ["H.resonance"],
                entry_type=cand["entry_type"], max_hold=hp["max_hold"],
                extra={"levels": lvl, "atr": a, "ext_used": ext_used, "trend": trend,
                       "fake": fake, "fake_dn": fake_dn, "retest": retest, "leg": leg, "amount_ratio": ar})


# ---------------------------------------------------------------------------
# ② 雙均線系統
# ---------------------------------------------------------------------------
def dual_alignment(cx: Ctx, i: int) -> dict:
    """附錄 H.3 的規範順序比較（唔准排好序再看單調，否則亂序會被判成排列）。"""
    dm = cx.p["dual_ma"]
    g, ref = dm["groups"], dm["refs"]
    v = {}
    for n in g:
        v[f"ema{n}"] = cx.ema.get(n, [None] * (i + 1))[i] if n in cx.ema else None
        v[f"sma{n}"] = cx.sma.get(n, [None] * (i + 1))[i]
    for n in ref:
        v[f"sma{n}"] = cx.sma.get(n, [None] * (i + 1))[i]
    need = [v[f"ema{n}"] for n in g] + [v[f"sma{n}"] for n in g]
    if any(x is None for x in need):
        return {"state": "資料不足", "v": v, "note": "120 日組均線預熱不足 → 不給排列結論"}
    xs = [x for x in need if x is not None]
    spread = (max(xs) - min(xs)) / cx.closes[i] * 100
    if spread <= dm["conv_pct"]:
        return {"state": "密集", "spread_pct": round(spread, 2), "v": v,
                "note": f"六線極差 {spread:.2f}% ≤{dm['conv_pct']}% → 密集成交區，排列結論讓位給密集"}
    # ⚠️ 呢度以前寫死 ema20/sma20/ema60/sma60/ema120/sma120：只要把 groups 覆蓋成別嘅組合
    #    （30m 層用 8/21/55），就 KeyError，而且俾 safe_plan 吞咗 → 表現成「雙均線日內零單／少量單」，
    #    睇落似市場無形態，其實係程式壞。改成按 groups 排序生成規範鏈（對預設 20/60/120 完全等價：
    #    原本附加嘅 sma20>=ema60、sma60>=ema120 已由鏈條隱含，無喪失任何條件）。
    gs = sorted(g)
    def _chain(keys):
        vals = [v[k] for k in keys]
        return all(x is not None and y is not None and x >= y for x, y in zip(vals, vals[1:]))
    bull = _chain([f"{kind}{n}" for n in gs for kind in ("ema", "sma")])
    bear = _chain([f"{kind}{n}" for n in gs for kind in ("sma", "ema")])
    state = "多頭排列" if bull else ("空頭排列" if bear else "混亂")
    return {"state": state, "spread_pct": round(spread, 2), "v": v,
            "note": "多頭/空頭排列按附錄 H.3 規範順序逐條判定；混亂=排列不成立"}


def clock_band(cx: Ctx, i: int) -> dict:
    """附錄 H.4：對 log(close) 做回歸，g250 = 斜率×250，分五個時鐘帶。"""
    dm, w = cx.p["dual_ma"], cx.p["dual_ma"]["clock_win"]
    if i + 1 < w:
        return {"band": None, "g250": None, "r2": None, "note": "時鐘帶需 120 根"}
    ys = [math.log(cx.closes[j]) for j in range(i - w + 1, i + 1)]
    n = len(ys)
    mx, my = (n - 1) / 2.0, sum(ys) / n
    sxx = sxy = syy = 0.0
    for k, y in enumerate(ys):
        sxx += (k - mx) ** 2
        sxy += (k - mx) * (y - my)
        syy += (y - my) ** 2
    if sxx <= 0:
        return {"band": None, "g250": None, "r2": None, "note": "回歸退化"}
    slope = sxy / sxx
    # 年化要用「呢個週期一年有幾多根」，唔可以寫死 250（日線一年）。30m ≈ 5,412 根/年、5m ≈ 32,472 根/年。
    # 寫死 250 等於將 30m 嘅斜率當 250 根＝23 個交易日去年化，五個時鐘帶閾值全部失準。
    g250 = slope * dm.get("ann_bars", 250)
    r2 = (sxy * sxy / (sxx * syy)) if syy > 0 else None
    b = dm["bands"]
    if g250 >= b["accel_up"]:
        band, tradable = "12→1 點（加速上漲）", "不追多"
    elif g250 >= b["stable_up"]:
        band, tradable = "1→2:30 點（穩定上漲）", "主做多區：回踩均線組買入"
    elif g250 >= b["flat"]:
        band, tradable = "2:30→3:30 點（横盤/密集）", "平時不交易；僅密集末期埋伏突破"
    elif g250 >= b["stable_dn"]:
        band, tradable = "3:30→5 點（穩定下跌）", "主做空區：反彈到均線組做空"
    else:
        band, tradable = "5→6 點（加速下跌）", "不追空"
    return {"band": band, "g250": round(g250, 3), "r2": None if r2 is None else round(r2, 3),
            "tradable": tradable,
            "note": ("R² 偏低 → 這是「大致朝邊」的統計拟合，唔係趨勢確認" if r2 is not None and r2 < 0.5 else "")}


def deduction(cx: Ctx, i: int, n: int) -> dict:
    """附錄 A.3/H.2：SMA(N) 上行 ⟺ 今收 > 抵扣價；走平價 ≡ 當前窗口最舊嗰根收盤。
    推演 horizon ≤ N（超過就是拿未来价格抵扣未来价格，无意义）。"""
    if i + 1 < n:
        return {"n": n, "ready": False}
    ded = cx.closes[i - n + 1]
    cur, now = cx.sma[n][i], cx.closes[i]
    up = cur is not None and ded is not None and now > ded
    up_days = 0
    for k in range(1, n + 1):
        if i - n + k >= 0 and now > cx.closes[i - n + k]:
            up_days += 1
    return {"n": n, "ready": True, "deduction_price": round(ded, 1),
            "sma_now": None if cur is None else round(cur, 1), "sma_up": bool(up),
            "flat_price": round(ded, 1), "up_days": up_days, "horizon": n,
            "verdict": "上行" if up_days >= n * 0.7 else ("下行" if up_days <= n * 0.3 else "混合"),
            "horizon_note": f"假設未來收盤停在現價，未來 {n} 根裡有 {up_days} 根 SMA{n} 上行（推演上限 {n} 根）"}


def plan_dual(bars: list[dict], cx: Ctx, i: int, prev_plan: Optional[dict] = None) -> dict:
    name, dm = "雙均線系統", cx.p["dual_ma"]
    if cx.sma.get(dm["groups"][-1], [None] * (i + 1))[i] is None:
        return flat(name, "均線預熱不足", [f"SMA{dm['groups'][-1]} 未就緒 → 按附錄 H.0 不給排列/時鐘結論"],
                    {"均線就緒": False}, (0, 3), ["M.align"])
    al, ck = dual_alignment(cx, i), clock_band(cx, i)
    ded = {n: deduction(cx, i, n) for n in dm["groups"]}
    spot = cx.closes[i]
    a = cx.atr_at(i) or (spot * 0.01)
    lv = {"ma": {k: None if v is None else round(v, 1) for k, v in al.get("v", {}).items()}}
    gates = {"排列與方向同向": False, "時鐘帶可交易（非加速段）": False,
             "回踩到均線組且均線方向未變": False, "抵扣價支持均線續向": False,
             "底部/頂部構造出現": False}
    why = [f"排列：{al['state']}", f"時鐘：{ck.get('band') or '—'}"
           + (f"（g250={ck['g250']}，R²={ck['r2']}）" if ck.get("g250") is not None else ""),
           f"SMA20 抵扣價 {ded.get(20, {}).get('deduction_price', '—')}，現價 {spot:,.0f} → SMA20 {ded.get(20, {}).get('verdict', '—')}"]
    rules = ["M.align", "M.clock", "M.deduce"]
    band = ck.get("band") or ""
    if al["state"] in ("資料不足",):
        return flat(name, al["state"], why + [al.get("note", "")], gates, (0, 3), rules, levels=lv)
    if band.startswith("12→1") or band.startswith("5→6"):
        why.append("處于加速段（12 點/6 點方向）→ 按禁止事項「不要在加速方向追單」，本系統今日不下注")
        return flat(name, "加速段不追", why, gates, (0, 3), rules + ["M.clock"], levels=lv)

    # 密集狀態：只允许横盤末期突破埋伏（附錄 E.3）
    if al["state"] == "密集":
        nb = dm["consol_bars"]
        if i >= nb:
            hi = max(cx.highs[i - nb:i])
            lo = min(cx.lows[i - nb:i])
            ar = cx.amount_ratio(i)
            if cx.closes[i] > hi and (ar or 0) >= dm["vol_break_mult"]:
                stop = max(lo, cx.closes[i] - 2.0 * a)
                risk = cx.closes[i] - stop
                tgt = cx.closes[i] + dm["min_rr"] * 2 * risk
                gates.update({"排列與方向同向": True, "時鐘帶可交易（非加速段）": True,
                              "底部/頂部構造出現": True})
                why.append(f"均线密集（極差 {al.get('spread_pct')}%）且放量突破近 {nb} 根高點 {hi:,.0f} → 密集末期埋伏（附錄 E.3）")
                return plan(name, "做多", cx.closes[i], stop, tgt, f"密集後向上突破 {hi:,.0f}",
                            why, gates, (3, 5), rules + ["M.no_trade_mid", "M.bottom_build"],
                            entry_type="stop", max_hold=dm["max_hold"], extra=lv)
            if cx.closes[i] < lo and (ar or 0) >= dm["vol_break_mult"]:
                stop = min(hi, cx.closes[i] + 2.0 * a)
                risk = stop - cx.closes[i]
                tgt = cx.closes[i] - 2 * dm["min_rr"] * risk
                gates.update({"排列與方向同向": True, "時鐘帶可交易（非加速段）": True,
                              "底部/頂部構造出現": True})
                why.append(f"均线密集（極差 {al.get('spread_pct')}%）且放量跌破近 {nb} 根低點 {lo:,.0f} → 密集末期向下突破")
                return plan(name, "做空", cx.closes[i], stop, tgt, f"密集後向下跌破 {lo:,.0f}",
                            why, gates, (3, 5), rules + ["M.no_trade_mid"], entry_type="stop",
                            max_hold=dm["max_hold"], extra=lv)
        why.append("均線密集＝横盤中段 → 按禁止事項「横盘震荡中期不建议交易」")
        return flat(name, "密集/横盤不交易", why, gates, (0, 5), rules + ["M.no_trade_mid"], levels=lv)

    if al["state"] == "混亂":
        why.append("排列不成立（混亂）→ 不給方向；等破線→拐頭→交叉→排列（附錄 C）走完再說")
        return flat(name, "排列混亂", why, gates, (0, 5), rules + ["M.align"], levels=lv)

    up = al["state"] == "多頭排列"
    if (up and not band.startswith("1→2:30")) or ((not up) and not band.startswith("3:30→5")):
        why.append(f"排列方向（{al['state']}）與時鐘帶（{band}）不在同一個可交易區 → 不下注")
        return flat(name, "排列與時鐘帶不符", why, gates, (1, 5), rules + ["M.clock"], levels=lv)

    lines = [al["v"][k] for k in al["v"] if al["v"][k] is not None]
    zone = cx.nearest_below(i, lines, spot) if up else cx.nearest_above(i, lines, spot)
    if zone is None:
        why.append("沒有均線在現價正確一側 → 無回踩位")
        return flat(name, "無回踩位", why, gates, (0, 5), rules + ["M.pullback"], levels=lv)
    far = abs(spot - zone)
    touch = min(cx.lows[max(0, i - 3):i + 1]) <= zone + 0.5 * a if up else \
        max(cx.highs[max(0, i - 3):i + 1]) >= zone - 0.5 * a
    if far > dm["zone_far_atr"] * a:
        why.append(f"最近均線組在 {zone:,.0f}，距現貨 {far:,.0f} 點（>{dm['zone_far_atr']}×ATR）→ 回踩未到，等價到位")
    if a and far <= dm["zone_atr"] * a:
        touch = True
    lo5 = min(cx.lows[max(0, i - 5):i + 1])
    hi5 = max(cx.highs[max(0, i - 5):i + 1])
    entry = zone
    stop = min(lo5, zone - dm["stop_buf_atr"] * a) if up else max(hi5, zone + dm["stop_buf_atr"] * a)
    if (up and stop >= entry) or ((not up) and stop <= entry):
        stop = entry - 1.0 * a if up else entry + 1.0 * a
    risk = abs(entry - stop)
    piv = cx.pivots(i)
    ph = max([q["price"] for q in piv if q["kind"] == "high" and q["bar"] > i - 40], default=None)
    pl_ = min([q["price"] for q in piv if q["kind"] == "low" and q["bar"] > i - 40], default=None)
    target = None
    if up:
        target = max(ph or (entry + 2 * risk), entry + dm["min_rr"] * risk)
    else:
        target = min(pl_ or (entry - 2 * risk), entry - dm["min_rr"] * risk)
    d20 = ded.get(20, {})
    gates["排列與方向同向"] = True
    gates["時鐘帶可交易（非加速段）"] = True
    gates["回踩到均線組且均線方向未變"] = bool(touch)
    gates["抵扣價支持均線續向"] = bool(d20.get("sma_up") is up)
    body = abs(cx.closes[i] - cx.bars[i]["open"])
    rng = max(cx.highs[i] - cx.lows[i], 1e-9)
    rev = (cx.closes[i] > cx.bars[i]["open"] if up else cx.closes[i] < cx.bars[i]["open"])
    gates["底部/頂部構造出現"] = bool(rev and body / rng >= 0.5)
    score = sum(1 for v in gates.values() if v)
    why.append(f"回踩{'均線組支持' if up else '反彈到均線組壓力'} {zone:,.0f} → "
               f"{'做多' if up else '做空'}優勢（附錄 E.2 穩定趨勢中的回踩/反彈）")
    if not gates["回踩到均線組且均線方向未變"]:
        why.append("近 3 根未觸及該均線 → 回踩未發生，屬等待")
    if not gates["抵扣價支持均線續向"]:
        why.append(f"抵扣價門未過：SMA20 目前方向{'上行' if d20.get('sma_up') else '下行'}，與排列方向不一致")
    if not gates["底部/頂部構造出現"]:
        why.append("未見實體反向的底部/頂部構造 → 按附錄 C.4「没有构造就不会见底/顶」，屬條件未成立")
    if abs(target - entry) < dm["min_rr"] * risk:
        why.append(f"目標距離不足 {dm['min_rr']}R → 不下注")
        return flat(name, "目標距離不足", why, gates, (score, 5), rules, levels=lv)
    return plan(name, "做多" if up else "做空", entry, stop, target,
                f"{al['state']}｜{band}｜回踩 {zone:,.0f}", why, gates, (score, 5),
                rules + ["M.pullback", "M.exit_same", "M.bottom_build"],
                entry_type="limit", max_hold=dm["max_hold"],
                extra={**lv, "align": al, "clock": ck, "deduction": ded, "atr": a,
                       "zone": zone, "amount_ratio": cx.amount_ratio(i)})


# ---------------------------------------------------------------------------
# ③ VCP 系統（J.Law / Minervini）
# ---------------------------------------------------------------------------
def vcp_state(cx: Ctx, i: int) -> dict:
    """整理形態：枢紐點、兩段收窄、形態期量能萎縮。VCP 檢測腳本在技能側只回看 30 天且偏嚴，
    這裡按本系統需要重寫為「樞紐 + 前/後半段波幅 + 量能萎縮」，並把口徑寫進輸出。"""
    vp = cx.p["vcp"]
    lb = vp["pivot_lb"]
    a = cx.atr_at(i)
    if a is None or i < lb + vp["ma_slow"]:
        return {"ready": False, "why": ["形態或均線樣本不足"]}
    win = slice(i - lb, i + 1)
    hi_all = max(cx.highs[win])
    lo_all = min(cx.lows[win])
    half = lb // 2
    h1 = max(cx.highs[i - lb:i - half + 1]) - min(cx.lows[i - lb:i - half + 1])
    h2 = max(cx.highs[i - half:i + 1]) - min(cx.lows[i - half:i + 1])
    piv = max(cx.closes[i - lb:i - vp["pivot_age"] + 1])   # 樞紐點的收盤高（需形成 ≥3 天前）
    amt1 = _mean([(cx.bars[j]["amount_yi_hkd"] or 0.0) for j in range(i - lb, i - half + 1)]) or 0.0
    amt2 = _mean([(cx.bars[j]["amount_yi_hkd"] or 0.0) for j in range(i - half, i + 1)]) or 0.0
    dry = (amt2 / amt1) if amt1 else None
    height = hi_all - lo_all
    contr = (h2 / h1) if h1 else None
    tight = (height / a) if a else None
    ok_trend_up = (cx.closes[i] > (cx.sma[vp["ma_fast"]][i] or 1e18)
                   > (cx.sma[vp["ma_slow"]][i] or 1e18)
                   and (cx.sma[vp["ma_slow"]][i] or 0) > (cx.sma[vp["ma_slow"]][i - 20] or -1))
    ok_trend_dn = (cx.closes[i] < (cx.sma[vp["ma_fast"]][i] or -1)
                   < (cx.sma[vp["ma_slow"]][i] or -1)
                   and (cx.sma[vp["ma_slow"]][i] or 0) < (cx.sma[vp["ma_slow"]][i - 20] or 1e18))
    return {"ready": True, "pivot_up": round(piv, 1), "pivot_dn": round(min(cx.closes[i - lb:i - vp["pivot_age"] + 1]), 1),
            "height_pts": round(height, 1), "tight_atr": None if tight is None else round(tight, 2),
            "contraction_ratio": None if contr is None else round(contr, 2),
            "vol_dryup": None if dry is None else round(dry, 2),
            "contraction_ok": bool(contr is not None and contr <= vp["contract_ratio"]),
            "tight_ok": bool(tight is not None and vp["tight_atr_min"] <= tight <= vp["tight_atr_max"]),
            "dry_ok": bool(dry is not None and dry <= vp["vol_dry_max"]),
            "trend_up": bool(ok_trend_up), "trend_dn": bool(ok_trend_dn),
            "consol_low": round(lo_all, 1), "consol_high": round(hi_all, 1)}


def plan_vcp(bars: list[dict], cx: Ctx, i: int, prev_plan: Optional[dict] = None) -> dict:
    name, vp = "VCP系統", cx.p["vcp"]
    st = vcp_state(cx, i)
    if not st.get("ready"):
        return flat(name, "樣本不足", st.get("why") or ["日 K 不足 200+20 根 → VCP 形態無法判定"],
                    {"形態就緒": False}, (0, 5), ["V.trend"])
    spot = cx.closes[i]
    a = cx.atr_at(i) or 0
    ar = cx.amount_ratio(i)
    # 形態門：沒有收窄＋整理幅度不合規，就唔算 VCP（VCP 系統唔做無形態嘅突破）
    form_ok = bool(st["contraction_ok"] and st["tight_ok"])
    side_dir = "做多" if st["trend_up"] else ("做空" if st["trend_dn"] else None)
    trend_line = ("50/200 均線多頭排列且 200 日均線向上" if st["trend_up"]
                  else ("50/200 均線空頭排列且 200 日均線向下" if st["trend_dn"]
                        else "50/200 均線趨勢過濾未成立"))
    gates = {"趨勢過濾（50/200 同向、200 斜率同向）": bool(st["trend_up"] or st["trend_dn"]),
             "形態收窄（後半段/前半段 ≤0.75）": st["contraction_ok"],
             "整理幅度合理（1.2–4.5×ATR）": st["tight_ok"],
             "形態期量能萎縮（後半/前半 ≤0.95）": st["dry_ok"],
             "突破/跌破放量（≥1.2×20 日均量）": bool(ar and ar >= vp["vol_break"])}
    why = [f"樞紐點 {st['pivot_up']:,.0f}／整理低點 {st['pivot_dn']:,.0f}"
           f"（近 {vp['pivot_lb']} 根收盤，形成 ≥{vp['pivot_age']} 天）；"
           f"整理高度 {st['height_pts']:,.0f} 點 = {st['tight_atr']}×ATR",
           f"收窄比 後半/前半 = {st['contraction_ratio']}（門檻 ≤{vp['contract_ratio']}）；"
           f"量能萎縮比 = {st['vol_dryup']}（門檻 ≤{vp['vol_dry_max']}）；{trend_line}",
           "指數無成交量，此處量能一律指**成交額**（億港元）"]
    rules = ["V.trend", "V.vcp", "V.stop", "V.rr2"]
    if not form_ok:
        why.append("形態未成立（未見逐段收窄，或整理幅度偏離 1.2–4.5×ATR）→ 本系統唔做無形態嘅突破")
        return flat(name, "形態未成立", why, gates, (sum(gates.values()), 5), rules,
                    levels={"樞紐": st["pivot_up"], "整理低": st["consol_low"]}, max_hold=vp["max_hold"])
    if side_dir is None:
        why.append("50/200 均線趨勢過濾未成立（VCP 只服務趨勢交易，不做左側抄底/摸頂）→ 觀望")
        return flat(name, "趨勢過濾未成立", why, gates, (sum(gates.values()), 5), rules,
                    levels={"樞紐": st["pivot_up"], "整理低": st["consol_low"]}, max_hold=vp["max_hold"])
    if side_dir == "做多":
        brk = spot > st["pivot_up"]
        pivot = st["pivot_up"]
        if brk:
            chase = (spot / pivot - 1) * 100
            if chase > vp["chase_max_pct"]:
                why.append(f"現價已高於突破點 {chase:.1f}%（>5%）→ 按守則 8 不追")
                return flat(name, "已延伸，不追高", why, gates, (sum(gates.values()), 5),
                            rules + ["V.no_chase5"], levels={"樞紐": pivot}, max_hold=vp["max_hold"])
            stop = max(st["consol_low"], spot - vp["tight_atr_max"] * a)
            risk = spot - stop
            tgt = max(pivot + st["height_pts"], spot + vp["min_rr"] * risk)
            if risk <= 0 or (tgt - spot) / risk < vp["min_rr"]:
                why.append(f"止損距離過大（{risk:,.0f} 點），R:R 不足 {vp['min_rr']} → 放棄")
                return flat(name, "R:R 不足", why, gates, (sum(gates.values()), 5), rules,
                            levels={"樞紐": pivot}, max_hold=vp["max_hold"])
            why.append(f"突破樞紐 {pivot:,.0f} 收盤站穩（現 {spot:,.0f}）→ 順勢做多（守則 13）")
            return plan(name, "做多", spot, stop, tgt, f"VCP 突破 {pivot:,.0f}", why, gates,
                        (sum(gates.values()), 5), rules, entry_type="stop",
                        max_hold=vp["max_hold"], extra={"vcp": st, "atr": a, "amount_ratio": ar})
        stop = max(st["consol_low"], pivot - vp["tight_atr_max"] * a)
        risk = pivot - stop
        if risk <= 0:
            return flat(name, "形態結構不成立", why, gates, (sum(gates.values()), 5), rules)
        tgt = max(pivot + st["height_pts"], pivot + vp["min_rr"] * risk)
        why.append(f"未突破：等待上破 {pivot:,.0f}（突破單），形態仍在形成中")
        return plan(name, "做多", pivot, stop, tgt, f"待上破樞紐 {pivot:,.0f}", why, gates,
                    (sum(gates.values()), 5), rules, entry_type="stop",
                    max_hold=vp["max_hold"], extra={"vcp": st, "pending": True, "atr": a,
                                                    "amount_ratio": ar})
    if st["trend_dn"]:
        pivot = st["pivot_dn"]
        brk = spot < pivot
        stop = min(st["consol_high"], pivot + vp["tight_atr_max"] * a)
        entry = spot if brk else pivot
        risk = stop - entry
        if risk <= 0:
            return flat(name, "形態結構不成立", why, gates, (sum(gates.values()), 5), rules)
        tgt = min(pivot - st["height_pts"], entry - vp["min_rr"] * risk)
        why.append(("已向下跌破整理低點 " if brk else f"等待下破整理低點 {pivot:,.0f}（做空創新低，守則 13) ")
                   + f"整理高度 {st['height_pts']:,.0f} 點")
        return plan(name, "做空", entry, stop, tgt, f"VCP 向下突破 {pivot:,.0f}", why, gates,
                    (sum(gates.values()), 5), rules + ["V.short_new_low"],
                    entry_type="stop", max_hold=vp["max_hold"],
                    extra={"vcp": st, "pending": not brk, "atr": a, "amount_ratio": ar})
    why.append("50/200 均線趨勢過濾未成立（VCP 只服務趨勢交易，不做左側抄底/摸頂）→ 觀望")
    return flat(name, "趨勢過濾未成立", why, gates, (sum(gates.values()), 5), rules,
                levels={"樞紐": st["pivot_up"], "整理低": st["consol_low"]}, max_hold=vp["max_hold"])


# ---------------------------------------------------------------------------
# ④ 動量系統（Warrior adapted）
# ---------------------------------------------------------------------------
def wave_count(cx: Ctx, i: int, side: str) -> int:
    """數「呢一段行情已經行咗幾個衝浪」，用已確認 pivot，可復算、唔靠人眼數浪。

    升浪定義（做多適用）：按時間順序取 pivot 高點序列 H1..Hm，只有當
      H_{k+1} > H_k  **且**  H_k 與 H_{k+1} 之間嘅回調低點 > 上一段嘅回調低點（higher low）
    先算同一浪序列嘅延續；一旦斷就重新起計。回傳「最尾嗰段連續升浪嘅個數」。
    跌浪鏡像（低點創新低 AND 反彈高點都創新低）。

    ⚠️ 之前用「最近一個反向 pivot 之後數同向 pivot」→ 日線 zigzag 每 4 根就有一個 pivot，
       結果永遠得 0 或 1，等於呢條門冇運作。呢個定義先至對應「第一浪、第二浪、第三浪」嘅講法。
    """
    pv = cx.pivots(i)
    up = side == "做多"
    same_kind = "high" if up else "low"
    opp_kind = "low" if up else "high"
    same = [x for x in pv if x["kind"] == same_kind]
    opp = [x for x in pv if x["kind"] == opp_kind]
    if len(same) < 2:
        return len(same)

    def _between(a, b):
        return [x for x in opp if a["bar"] < x["bar"] < b["bar"]]

    # 逐段判斷「k → k+1 係咪同一浪序列嘅延續」，再數最尾一段連續長度
    cont = []
    for k in range(len(same) - 1):
        a, b = same[k], same[k + 1]
        ok_same = (a["price"] < b["price"]) if up else (a["price"] > b["price"])
        cur_opp, prev_opp = _between(a, b), (_between(same[k - 1], a) if k >= 1 else [])
        ok_opp = True
        if cur_opp and prev_opp:
            ok_opp = ((max(x["price"] for x in cur_opp) > max(x["price"] for x in prev_opp)) if up
                      else (min(x["price"] for x in cur_opp) < min(x["price"] for x in prev_opp)))
        cont.append(bool(ok_same and ok_opp))
    waves, run = 1, 1
    for k in range(len(cont) - 1, -1, -1):
        if cont[k]:
            run += 1
        else:
            break
    return min(run, len(same))


def plan_momentum(bars: list[dict], cx: Ctx, i: int, prev_plan: Optional[dict] = None) -> dict:
    name, mp = "動量系統", cx.p["momentum"]
    a = cx.atr_at(i)
    if a is None or i < mp["look"] * 2:
        return flat(name, "樣本不足", ["ATR/回溯窗口未就緒 → 動量條件無法判定"],
                    {"動量就緒": False}, (0, 4), ["O.moving"])
    look = mp["look"]
    spot, bar = cx.closes[i], cx.bars[i]
    hi_prior = max(cx.closes[i - look:i])
    lo_prior = min(cx.closes[i - look:i])
    hh_prior = max(cx.highs[i - look:i])
    ll_prior = min(cx.lows[i - look:i])
    ar = cx.amount_ratio(i)
    g = {}
    g["量能擴張（≥1.15×20 日均量）"] = bool(ar and ar >= mp["vol_break"])
    g["已在新高/新低（不猜底）"] = (spot >= hi_prior or spot <= lo_prior)
    win = min(i, mp["micro_bars"])
    g["微回撤後反轉（動量未斷）"] = bool(i >= mp["micro_bars"] + 1 and (
        (spot > max(cx.highs[i - win:i]) and spot > cx.closes[i - 1]) or
        (spot < min(cx.lows[i - win:i]) and spot < cx.closes[i - 1])))
    why = [f"近 {look} 根區間：高 {_lvl(hh_prior)}／低 {_lvl(ll_prior)}；今日收盤 {spot:,.0f}",
           f"成交額為 20 日均量 {ar:.2f} 倍" if ar is not None else "整市成交額缺失 → 量能門無法判定",
           "恒指無個股 float/盤口/逐筆數據 → S1–S7 選股規格與讀盤類條件本期不可評分（技能對照表）",
           cx.rs_note(i)]
    rules = ["O.moving", "O.rr2", "O.time_stop"]
    cand = None
    if spot >= hi_prior and ar and ar >= mp["vol_break"]:
        entry = max(spot, hh_prior + mp["buf_atr"] * a)
        stop = max(entry - mp["stop_atr"] * a, min(cx.lows[i - 3:i + 1]))
        if stop < entry:
            cand = {"side": "做多", "setup": f"HOD 突破：創 {look} 日新高且放量（動量做多 Setup）",
                    "entry": entry, "stop": stop, "etype": "stop",
                    "rules": rules + ["O.momentum8"]}
            g["已在新高/新低（不猜底）"] = True
    if cand is None and spot <= lo_prior and ar and ar >= mp["vol_break"]:
        entry = min(spot, ll_prior - mp["buf_atr"] * a)
        stop = min(entry + mp["stop_atr"] * a, max(cx.highs[i - 3:i + 1]))
        if stop > entry:
            cand = {"side": "做空", "setup": f"創新低動能：破 {look} 日低且放量",
                    "entry": entry, "stop": stop, "etype": "stop",
                    "rules": rules + ["O.momentum8"]}
    # 假突破反轉（Warrior 六種空頭 Setup 之一）：衝高破前高但收回其下
    if cand is None and bar["high"] > hh_prior and spot < hh_prior:
        entry = min(spot, hh_prior)
        stop = bar["high"] + mp["buf_atr"] * 2 * a
        if stop > entry:
            cand = {"side": "做空", "setup": f"假突破反轉：衝上 {hh_prior:,.0f} 之上但收回其下",
                    "entry": entry, "stop": stop, "etype": "limit",
                    "rules": rules + ["O.fake_break"]}
    # 跳空回落（gap fade）：上一根跳空低開後今日反抽未破前收
    if cand is None and i >= 1:
        pb = cx.bars[i - 1]
        gap_dn = pb["open"] < cx.closes[i - 2] - mp["gap_min_atr"] * a if i >= 2 else False
        if gap_dn and bar["high"] <= cx.closes[i - 1] and spot < cx.closes[i - 1]:
            entry = spot
            stop = max(cx.closes[i - 1] + mp["buf_atr"] * a, bar["high"] + mp["buf_atr"] * a)
            if stop > entry:
                cand = {"side": "做空", "setup": f"跳空回落：前一日低開 {pb['open']:,.0f}，反抽未過前收 {cx.closes[i - 1]:,.0f}",
                        "entry": entry, "stop": stop, "etype": "limit",
                        "rules": rules + ["O.fake_break"]}
    if cand is None:
        why.append("沒有「已經在動」的跡象（未創區間新高/新低、未放量、未見假突破）→ 按核心原則 2/3 不做")
        return flat(name, "無動量條件", why, gates=g, score=(sum(g.values()), 4), rule_ids=rules,
                    levels={"區間高": hh_prior, "區間低": ll_prior}, max_hold=mp["time_stop"])
    entry, stop = cand["entry"], cand["stop"]
    # 用戶實盤經驗：動量只做前兩個升浪／跌浪嘅回調，第三浪之後成功率降低 → 寧願唔做。
    mw = mp.get("max_waves")
    if mw:
        w = wave_count(cx, i, cand["side"])
        g[f"喺前 {mw} 浪之內（第 {mw + 1} 浪後唔做）"] = bool(w <= mw)
        if w > mw:
            why.append(f"呢一段已行到第 {w} 浪（>上限 {mw}）→ 按用戶規則唔做第三浪之後嘅回調")
            return flat(name, f"浪數已達 {w}（超過上限 {mw}）", why, gates=g,
                        score=(sum(g.values()), len(g)), rule_ids=cand["rules"] + ["O.waves"],
                        levels={"區間高": hh_prior, "區間低": ll_prior}, max_hold=mp["time_stop"])
    risk = abs(entry - stop)
    tgt = entry + mp["min_rr"] * risk if cand["side"] == "做多" else entry - mp["min_rr"] * risk
    score = sum(g.values())
    why.insert(0, cand["setup"])
    why.append(f"止損 {stop:,.0f}（形態失效點），目標 {tgt:,.0f} = {mp['min_rr']}R；日線近似持有 ≤{mp['time_stop']} 根")
    return plan(name, cand["side"], entry, stop, tgt, cand["setup"], why, g, (score, 4),
                cand["rules"], entry_type=cand["etype"], max_hold=mp["time_stop"],
                extra={"atr": a, "range_high": hh_prior, "range_low": ll_prior,
                       "amount_ratio": ar, "levels": {"區間高": hh_prior, "區間低": ll_prior}})


# ---------------------------------------------------------------------------
# ⑤ 纏論系統（筆 → 筆中樞 → 三買/三賣）
# ---------------------------------------------------------------------------
def _chan_klines(bars: list[dict], upto: int) -> list[dict]:
    """包含處理（同向取高高/取高低，反向取低低/取低高）。merge_features=True 的口径。"""
    out: list[dict] = []
    for j in range(0, upto + 1):
        h, l = bars[j]["high"], bars[j]["low"]
        if not out:
            out.append({"h": h, "l": l, "i": j, "ie": j})
            continue
        last = out[-1]
        if (last["h"] >= h and last["l"] <= l) or (last["h"] <= h and last["l"] >= l):
            up = len(out) >= 2 and out[-1]["h"] > out[-2]["h"]
            if up:
                last["h"], last["l"] = max(last["h"], h), max(last["l"], l)
            else:
                last["h"], last["l"] = min(last["h"], h), min(last["l"], l)
            last["ie"] = j
        else:
            out.append({"h": h, "l": l, "i": j, "ie": j})
    return out


def _chan_fractals(K: list[dict], mode: str) -> list[dict]:
    out: list[dict] = []
    for k in range(1, len(K) - 1):
        a, b, c = K[k - 1], K[k], K[k + 1]
        top = b["h"] > a["h"] and b["h"] > c["h"] and (mode == "high_only" or b["l"] > a["l"] and b["l"] > c["l"])
        bot = b["l"] < a["l"] and b["l"] < c["l"] and (mode == "high_only" or b["h"] < a["h"] and b["h"] < c["h"])
        if top:
            out.append({"kind": "top", "k": k, "price": b["h"], "i": b["i"], "confirm": c["ie"]})
        elif bot:
            out.append({"kind": "bot", "k": k, "price": b["l"], "i": b["i"], "confirm": c["ie"]})
    return out


def _chan_strokes(K: list[dict], fr: list[dict], p: dict) -> list[dict]:
    """筆：min_bi_len=6 ≈ 老筆；gap_mode=no_gap（第一種情況）= 不要求兩分型區間無重疊。"""
    mbl, gap = p["min_bi_len"], p["gap_mode"]
    st: list[dict] = []
    pend = fr[0] if fr else None
    for f in fr[1:]:
        if pend is None:
            pend = f
            continue
        if f["kind"] == pend["kind"]:
            better = (f["price"] > pend["price"]) if f["kind"] == "top" else (f["price"] < pend["price"])
            if better:
                pend = f
            continue
        if f["k"] - pend["k"] + 1 < mbl:
            continue
        if gap == "gap_confirm":
            if pend["kind"] == "bot" and not (f["price"] > K[pend["k"]]["h"]):
                continue
            if pend["kind"] == "top" and not (f["price"] < K[pend["k"]]["l"]):
                continue
        st.append({"dir": "up" if pend["kind"] == "bot" else "down",
                   "from": pend["price"], "to": f["price"], "a_i": pend["i"], "b_i": f["i"],
                   "confirm": f["confirm"], "hi": max(pend["price"], f["price"]),
                   "lo": min(pend["price"], f["price"]), "len": f["k"] - pend["k"] + 1})
        pend = f
    return st


def _chan_centers(st: list[dict], units: int) -> list[dict]:
    """筆中樞：相鄰 units 筆的重疊區 [ZD,ZG]，GG/DD 為區間包絡；延伸不改 ZG/ZD。
    （czsc 的 zs_list 含退化中樞且起点不同 → 本口徑與其計數不可直接比較，見技能 §4）"""
    Z, j = [], 0
    while j + units <= len(st):
        grp = st[j:j + units]
        ZG = min(q["hi"] for q in grp)
        ZD = max(q["lo"] for q in grp)
        if ZG > ZD:
            k = j + units
            while k < len(st) and st[k]["hi"] >= ZD and st[k]["lo"] <= ZG:
                k += 1
            Z.append({"a": j, "b": k - 1, "units": k - j, "ZG": round(ZG, 1), "ZD": round(ZD, 1),
                      "GG": round(max(q["hi"] for q in st[j:k]), 1),
                      "DD": round(min(q["lo"] for q in st[j:k]), 1),
                      "confirm": st[k - 1]["confirm"], "extend": k - j > units})
            j = k
        else:
            j += 1
    return Z


def _beichi(cx: Ctx, s_enter: dict, s_leave: dict) -> dict:
    """背馳三口徑（位移 / 線圖面積 / DIF 峰）。單一口徑不得單獨引用（技能 §4）。"""
    e0, e1 = s_enter["a_i"], s_enter["b_i"]
    l0, l1 = s_leave["a_i"], s_leave["b_i"]
    amp_e, amp_l = abs(s_enter["to"] - s_enter["from"]), abs(s_leave["to"] - s_leave["from"])
    area_e = sum(abs(x) for x in cx.hist[e0:e1 + 1])
    area_l = sum(abs(x) for x in cx.hist[l0:l1 + 1])
    pk_e = max(abs(x) for x in cx.dif[e0:e1 + 1]) if e1 >= e0 else 0.0
    pk_l = max(abs(x) for x in cx.dif[l0:l1 + 1]) if l1 >= l0 else 0.0
    rs = {"amp": _ratio(amp_l, amp_e), "hist_area": _ratio(area_l, area_e), "dif_peak": _ratio(pk_l, pk_e)}
    vals = [v for v in rs.values() if v is not None]
    if not vals:
        verdict = "無法計算（口徑分母為 0）"
    elif all(v < 1 for v in vals) and len(vals) == 3:
        verdict = "一致背馳（離開段三口徑均弱於進入段）"
    elif all(v >= 1 for v in vals) and len(vals) == 3:
        verdict = "無背馳（三口徑均更強）"
    else:
        verdict = "口徑分歧（不得單引其中一口徑）"
    return {"ratios": {k: None if v is None else round(v, 3) for k, v in rs.items()},
            "verdict": verdict, "note": "MACD 只作為背馳的力度度量，不是本系統的進場條件"}


def chan_structure(cx: Ctx, i: int) -> dict:
    cp = cx.p["chan"]
    key = (i // 3, "chan")          # 每 3 根重算一次（筆/中枢的確認粒度本身就是分型級）
    cached = cx._cache.get(key)
    if cached is not None:
        return cached
    K = _chan_klines(cx.bars, i)
    fr = _chan_fractals(K, cp["fractal_mode"])
    st = _chan_strokes(K, fr, cp)
    Z = _chan_centers(st, cp["center_units"])
    # 三買/三賣：中樞之後向上離開段 + 回抽段低點 > ZG（不回中枢）
    thirds: list[dict] = []
    for z in Z:
        for m in range(z["b"] + 1, min(len(st), z["b"] + 1 + cp["third_within"] + 1)):
            leave = st[m]
            if leave["dir"] != "up" or leave["hi"] <= z["ZG"]:
                continue
            if m + 1 >= len(st):
                break
            back = st[m + 1]
            if back["dir"] != "down" or back["lo"] <= z["ZG"]:
                break
            enter = st[z["a"] - 1] if z["a"] - 1 >= 0 else None
            thirds.append({"kind": "三買", "center": z, "leave": leave, "back": back,
                           "confirm": back["confirm"], "provisional": back["b_i"] >= i,
                           "beichi": None if enter is None else _beichi(cx, enter, leave)})
            break
        for m in range(z["b"] + 1, min(len(st), z["b"] + 1 + cp["third_within"] + 1)):
            leave = st[m]
            if leave["dir"] != "down" or leave["lo"] >= z["ZD"]:
                continue
            if m + 1 >= len(st):
                break
            back = st[m + 1]
            if back["dir"] != "up" or back["hi"] >= z["ZD"]:
                break
            enter = st[z["a"] - 1] if z["a"] - 1 >= 0 else None
            thirds.append({"kind": "三賣", "center": z, "leave": leave, "back": back,
                           "confirm": back["confirm"], "provisional": back["b_i"] >= i,
                           "beichi": None if enter is None else _beichi(cx, enter, leave)})
            break
    out = {"ready": len(st) >= 3 and len(Z) >= 1, "n_bi": len(st), "n_fractal": len(fr),
           "n_center": len(Z), "strokes": st[-6:], "centers": Z[-3:], "thirds": thirds[-4:],
           "params": {k: cp[k] for k in ("min_bi_len", "fractal_mode", "gap_mode", "center_units")},
           "why": ([] if (len(st) >= 3 and len(Z)) else
                   ["筆數或筆中樞不足（mbl=6、strict_both、no_gap 口徑下未形成 3 筆重疊）→ 不給結構結論"])}
    cx._cache[key] = out
    return out


def plan_chan(bars: list[dict], cx: Ctx, i: int, prev_plan: Optional[dict] = None) -> dict:
    name, cp = "纏論系統", cx.p["chan"]
    s = chan_structure(cx, i)
    a = cx.atr_at(i) or (cx.closes[i] * 0.01)
    if not s.get("ready"):
        return flat(name, "結構未成立", s.get("why") or ["筆/中樞未形成"], {"結構就緒": False},
                    (0, 3), ["C.bi", "C.center"])
    spot = cx.closes[i]
    recent = [t for t in s["thirds"] if t["confirm"] <= i and i - t["back"]["b_i"] <= cp["third_max_age"]]
    t = recent[-1] if recent else None
    gates = {"筆與筆中樞已成立": True,
             "最近一個結構是三買/三賣": bool(t),
             "回抽段已確認（非末尾未完成筆）": bool(t and not t["provisional"]),
             "結構未失效（回抽未重回中枢）": bool(t and ((t["kind"] == "三買" and t["center"]["ZG"] < spot)
                                                    or (t["kind"] == "三賣" and spot < t["center"]["ZD"]))),
             "背馳門": True}
    why = [f"筆 {s['n_bi']} 條／筆中樞 {s['n_center']} 個（參數 min_bi_len={cp['min_bi_len']}、"
           f"fractal={cp['fractal_mode']}、gap={cp['gap_mode']}）→ 線段層未實作，本系統在筆層出信號",
           "最近中樞：" + (f"[ZD {s['centers'][-1]['ZD']:,.0f} , ZG {s['centers'][-1]['ZG']:,.0f}]"
                            f"（{s['centers'][-1]['units']} 筆，{'延伸' if s['centers'][-1]['extend'] else '標準'}）"
                            if s["centers"] else "無")]
    if t:
        bc = t.get("beichi") or {}
        why.append(f"最近結構信號：{t['kind']}（確認日 {cx.bars[t['confirm']]['date']}，"
                   f"回抽段 {t['back']['from']:,.0f}→{t['back']['to']:,.0f}）；"
                   f"離開段背馳三口徑 {bc.get('verdict', '無法計算')} {bc.get('ratios', {})}"
                   if bc else f"最近結構信號：{t['kind']}（背馳無法計算：缺進入段）")
        if t["provisional"]:
            why.append("回抽段落在序列末尾 → 按技能 provisional 規則，只當觀察，不入信號")
    if cp.get("div_gate") and t and (t.get("beichi") or {}).get("verdict", "").startswith("一致背馳"):
        gates["背馳門"] = False
    if t is None:
        why.append("最近的筆不是三買/三賣（本系統不用一類買點/二類買點/背馳反轉來下注，只認三買三賣）→ 觀望")
        z = s["centers"][-1]
        return flat(name, "無三買三賣", why, gates, (1, 4), ["C.third"],
                    levels={"中枢 ZG": z["ZG"], "中枢 ZD": z["ZD"]}, max_hold=cp["max_hold"])
    if t["provisional"] or not gates["結構未失效（回抽未重回中枢）"]:
        why.append("信號已失效或尚未確認 → 本期不下注（失效條件寫在括號內）")
        return flat(name, "信號未確認/已失效", why, gates, (2, 4), ["C.third", "C.prov"],
                    levels={"中枢 ZG": t["center"]["ZG"], "中枢 ZD": t["center"]["ZD"]},
                    max_hold=cp["max_hold"])
    if not gates["背馳門"]:
        why.append("離開段三口徑一致背馳 → 按 div_gate=True 否決本次三買/三賣（此門目前預設关闭，只記錄）")
        return flat(name, "背馳否決", why, gates, (3, 4), ["C.beichi"], max_hold=cp["max_hold"])
    up = t["kind"] == "三買"
    piv_hi, piv_lo = t["leave"]["hi"], t["leave"]["lo"]
    if up:
        entry = max(t["back"]["lo"], t["center"]["ZG"] + 0.05 * a)
        near = spot - entry <= cp["near_atr"] * a
        stop = t["center"]["ZG"] - cp["stop_buf_atr"] * a
        base = abs(piv_hi - piv_lo)
        target = entry + max(base, 2 * abs(entry - stop))
        setup = f"三買回調入場 {entry:,.0f}" + ("" if near else f"（現價已高於該位 {spot - entry:,.0f} 點，改用突破單 {piv_hi:,.0f}）")
        if not near:
            entry = piv_hi + 0.05 * a
            stop = t["center"]["ZG"] - cp["stop_buf_atr"] * a
            target = entry + max(base, 2 * abs(entry - stop))
            setup = f"三買成立後向上突破單 {entry:,.0f}（回抽點已遠）"
    else:
        entry = min(t["back"]["hi"], t["center"]["ZD"] - 0.05 * a)
        near = entry - spot <= cp["near_atr"] * a
        stop = t["center"]["ZD"] + cp["stop_buf_atr"] * a
        base = abs(piv_hi - piv_lo)
        target = entry - max(base, 2 * abs(entry - stop))
        setup = f"三賣反彈入場 {entry:,.0f}"
        if not near:
            entry = piv_lo - 0.05 * a
            stop = t["center"]["ZD"] + cp["stop_buf_atr"] * a
            target = entry - max(base, 2 * abs(entry - stop))
            setup = f"三賣成立後向下突破單 {entry:,.0f}（回抽點已遠）"
    risk = abs(entry - stop)
    chan_rules = ["C.third"]
    if risk <= 0:
        why.append("止損距離無效 → 放棄")
        return flat(name, "R:R 不足", why, gates, (3, 4), chan_rules, max_hold=cp["max_hold"])
    if abs(target - entry) < cp["min_rr"] * risk:
        te = cp.get("target_ext")
        if te and te >= cp["min_rr"]:
            target = entry + te * risk if up else entry - te * risk
            chan_rules = chan_rules + ["X.target_ext"]
            why.append(f"中枢邊界目標唔夠 {cp['min_rr']}R → 改用 {te}R 延伸目標 {target:,.0f}")
        else:
            why.append(f"以中枢邊界作失效位時 R:R 不足 {cp['min_rr']} → 放棄")
            return flat(name, "R:R 不足", why, gates, (3, 4), chan_rules, max_hold=cp["max_hold"])
    why.append(f"{t['kind']}成立：回抽{'低點' if up else '高點'} {t['back']['to']:,.0f} "
               f"{'未重回' if up else '未重回'}中枢上沿 {t['center']['ZG']:,.0f}" if up else
               f"{t['kind']}成立：回抽高點 {t['back']['to']:,.0f} 未重回中枢下沿 {t['center']['ZD']:,.0f}")
    why.append(f"失效條件：{'收盤跌回' if up else '收盤漲回'}中枢（{'ZG' if up else 'ZD'} {t['center']['ZG'] if up else t['center']['ZD']:,.0f}）")
    return plan(name, "做多" if up else "做空", entry, stop, target, setup, why, gates,
                (4, 4), ["C.bi", "C.center", "C.third", "C.prov"] + (["C.beichi"] if t.get("beichi") else []),
                entry_type="limit" if near else "stop", max_hold=cp["max_hold"],
                extra={"chan": {"n_bi": s["n_bi"], "n_center": s["n_center"],
                                "center": t["center"], "last_center": s["centers"][-1],
                                "signal": t["kind"],
                                "confirm_date": cx.bars[t["confirm"]]["date"],
                                "beichi": (t.get("beichi") or {}).get("verdict"),
                                "params": s["params"]},
                       "atr": a,
                       "levels": {"中枢 ZG": t["center"]["ZG"], "中枢 ZD": t["center"]["ZD"]}})


ENGINE.update({"量價系統": plan_hunter, "雙均線系統": plan_dual, "VCP系統": plan_vcp,
               "動量系統": plan_momentum, "纏論系統": plan_chan})


# ---------------------------------------------------------------------------
# ⑥ 三系統綜合
# ---------------------------------------------------------------------------
def composite_plan(plans: dict[str, dict], i: int, cx: Ctx) -> dict:
    """多數票 ≥3 才下注；入場/止損/目標取同向系統的**中位數**（不是平均，抗離群值）。"""
    cp = cx.p["composite"]
    # 票數只數 SYSTEM_NAMES（三系統）→ 門檻 ≥2 係多數、≥3 係全票（全票喺 40 年樣本淨得 7–8 筆）
    votes = {n: (plans.get(n) or {}).get("side") or "觀望" for n in SYSTEM_NAMES}
    nl = sum(1 for v in votes.values() if v == "做多")
    ns = sum(1 for v in votes.values() if v == "做空")
    side = "做多" if (nl >= cp["votes_min"] and nl > ns) else ("做空" if (ns >= cp["votes_min"] and ns > nl) else "觀望")
    name = COMPOSITE_NAME
    detail = "／".join(f"{n.replace('系統','')}:{votes[n]}" for n in SYSTEM_NAMES)
    why = [f"票數 多{nl}／空{ns}／觀望{len(SYSTEM_NAMES) - nl - ns}"
           f"（門檻：≥{cp['votes_min']} 票且多於對向）→ {detail}"]
    if side == "觀望":
        why.append("未達門檻 → 綜合層今日不下注（分歧本身就是信息，不硬湊方向）")
        return flat(name, "票數不足", why,
                    {f"達到 ≥{cp['votes_min']} 票": False, "多於對向票": False},
                    (0, len(SYSTEM_NAMES)), ["X.no_cost"], levels={"票數": detail},
                    max_hold=cp["max_hold"],
                    extra={"votes": votes, "tally": {"long": nl, "short": ns}})
    agree = [plans[n] for n in SYSTEM_NAMES if votes[n] == side]
    entry = _median([a["entry"] for a in agree if a.get("entry") is not None])
    stop = _median([a["stop"] for a in agree if a.get("stop") is not None])
    target = _median([a["target"] for a in agree if a.get("target") is not None])
    if entry is None or stop is None or target is None:
        return flat(name, "同向系統缺少可平均的價位", why,
                {f"達到 ≥{cp['votes_min']} 票": True},
                (1, len(SYSTEM_NAMES)), ["X.no_cost"])
    up = side == "做多"
    risk = abs(entry - stop)
    if risk <= 0:
        return flat(name, "止損與入場中位數重疊", why,
                {f"達到 ≥{cp['votes_min']} 票": True},
                (1, len(SYSTEM_NAMES)), ["X.no_cost"])
    if abs(target - entry) < 1.2 * risk:      # 機房閘：中位目標太近就補到 1.2R
        target = entry + 1.2 * risk if up else entry - 1.2 * risk
        why.append("同向系統目標的中位數不足 1.2R → 按機房規則補到 1.2R（非課堂規則，已在規則列標明）")
    why.append(f"同向 {len(agree)} 個系統：{ '、'.join(a['sys'] for a in agree) }")
    why.append("入場/止損/目標 = 同向系統三檔位的中位數（機房口徑，非任何單一系統的規則）")
    return plan(name, side, entry, stop, target, f"多{nl}/空{ns} 多數票", why,
                {f"達到 ≥{cp['votes_min']} 票": True, "多於對向票": (nl > ns) if up else (ns > nl)},
                ((nl if up else ns), 5), ["X.no_cost"],
                entry_type="stop" if any(a.get("entry_type") == "stop" for a in agree) else "limit",
                max_hold=cp["max_hold"],
                extra={"votes": votes, "agree": [a["sys"] for a in agree], "levels": {"票數": detail}})


# ---------------------------------------------------------------------------
# 走前式重放（backtest）：第 i 日只看 bars[0..i]，倉在 i+1 建立
# ---------------------------------------------------------------------------
def safe_plan(fn: Callable, cx: Ctx, i: int, prev: Optional[dict], name: str = "?") -> dict:
    """任何一個系統引擎出錯都不能带崩整份簡報 → 降級為「引擎異常、本期該系統不下注」。"""
    try:
        return fn(cx.bars, cx, i, prev)
    except Exception as e:  # noqa: BLE001
        return flat(name, "引擎異常", [f"{type(e).__name__}: {e} → 該系統本期不計入信號與統計"],
                    {"引擎正常": False}, (0, 1), ["X.no_cost"])


def try_fill(pl: dict, cx: Ctx, j: int) -> Optional[dict]:
    """在 bar j 嘗試成交（限價單/突破單）。成交價按對交易者和「同一根先止損」的保守口徑。"""
    up = pl["side"] == "做多"
    e = pl["entry"]
    bar = cx.bars[j]
    if pl.get("entry_type") == "limit":
        if up and bar["low"] <= e:
            px = min(e, bar["open"])
        elif (not up) and bar["high"] >= e:
            px = max(e, bar["open"])
        else:
            return None
    else:
        if up and bar["high"] >= e:
            px = max(e, bar["open"])
        elif (not up) and bar["low"] <= e:
            px = min(e, bar["open"])
        else:
            return None
    return {"sys": pl["sys"], "side": pl["side"], "entry": round(px, 1), "stop": pl["stop"],
            "target": pl["target"], "rr": pl.get("rr"), "i_entry": j, "setup": pl.get("setup", ""),
            "rules": list(pl.get("rules") or []), "max_hold": pl.get("max_hold"),
            "structure": _structure_of(pl)}


def _structure_of(pl: dict) -> dict:
    ex = pl.get("extra") or {}
    lv = ex.get("levels") or {}
    st = {"sup": lv.get("支持"), "res": lv.get("阻力")}
    if pl["sys"] == "VCP系統" and (ex.get("vcp") or {}).get("pivot_up") is not None:
        st["pivot_up"] = ex["vcp"]["pivot_up"]
        st["pivot_dn"] = ex["vcp"].get("pivot_dn")
    if pl["sys"] == "纏論系統":
        z = (ex.get("chan") or {}).get("center") or {}
        st["zg"], st["zd"] = z.get("ZG"), z.get("ZD")
    return st


def struct_exit(op: dict, cx: Ctx, j: int, new_plan: Optional[dict]) -> Optional[tuple[float, str]]:
    """各系統自己的出場結構（「什麼原則進，就什麼原則出」）。"""
    bar = cx.bars[j]
    up = op["side"] == "做多"
    if new_plan and new_plan.get("side") in ("做多", "做空") and new_plan["side"] != op["side"]:
        return round(bar["close"], 1), "該系統改口（反向訊號）"
    st = op.get("structure") or {}
    if op["sys"] == "雙均線系統":
        al = dual_alignment(cx, j)
        bad = ("空頭排列", "混亂", "密集") if up else ("多頭排列", "混亂", "密集")
        if al.get("state") in bad:
            return round(bar["close"], 1), f"排列結構反轉（{al['state']}）"
    if op["sys"] == "纏論系統":
        if up and st.get("zg") is not None and bar["close"] < st["zg"]:
            return round(bar["close"], 1), "收盤重回中枢上沿（三買失效）"
        if (not up) and st.get("zd") is not None and bar["close"] > st["zd"]:
            return round(bar["close"], 1), "收盤重回中枢下沿（三賣失效）"
    if op["sys"] == "VCP系統":
        pv_up, pv_dn = st.get("pivot_up"), st.get("pivot_dn")
        if up and pv_up is not None and bar["close"] < pv_up:
            return round(bar["close"], 1), "收盤跌回樞紐下方（突破失敗）"
        if (not up) and pv_dn is not None and bar["close"] > pv_dn:
            return round(bar["close"], 1), "收盤漲回跌破位上方（跌破失敗）"
    if op["sys"] == "量價系統":
        if up and st.get("sup") is not None and bar["close"] < st["sup"]:
            return round(bar["close"], 1), "支持再度跌破（持倉結構失效）"
        if (not up) and st.get("res") is not None and bar["close"] > st["res"]:
            return round(bar["close"], 1), "阻力再度突破（持倉結構失效）"
    return None


def manage_open(op: dict, cx: Ctx, j: int, new_plan: Optional[dict], *, same_bar: bool = False) -> Optional[tuple[float, str]]:
    """同一根 bar 內止損與目標都觸及 → 一律算止損（悲觀假設，機房規則）。"""
    bar = cx.bars[j]
    up = op["side"] == "做多"
    if up:
        if bar["low"] <= op["stop"]:
            return round(min(op["stop"], bar["open"]), 1), "止損"
        if bar["high"] >= op["target"]:
            return round(max(op["target"], bar["open"]), 1), "達標"
    else:
        if bar["high"] >= op["stop"]:
            return round(max(op["stop"], bar["open"]), 1), "止損"
        if bar["low"] <= op["target"]:
            return round(min(op["target"], bar["open"]), 1), "達標"
    if same_bar:
        return None
    sr = struct_exit(op, cx, j, new_plan)
    if sr:
        return sr
    mh = op.get("max_hold") or 10
    if j - op["i_entry"] >= mh:
        return round(bar["close"], 1), f"時間出場（已持有 {j - op['i_entry']} 根 > {mh} 根上限）"
    return None


def close_trade(op: dict, cx: Ctx, j: int, px: float, reason: str, sig_date: str) -> dict:
    pts = (px - op["entry"]) if op["side"] == "做多" else (op["entry"] - px)
    return {"sys": op["sys"], "side": op["side"], "signal_date": sig_date,
            "entry_date": cx.bars[op["i_entry"]]["date"], "entry": op["entry"],
            "stop": op["stop"], "target": op["target"], "rr": op.get("rr"),
            "exit_date": cx.bars[j]["date"], "exit": round(px, 1), "points": round(pts, 1),
            "reason": reason, "bars_held": j - op["i_entry"], "setup": op.get("setup", ""),
            "rules": op.get("rules") or []}


def walk_forward(cx: Ctx, start: int) -> dict:
    n = len(cx.bars)
    trades: dict[str, list] = {name: [] for name in ALL_LINES}
    openp: dict[str, Optional[dict]] = {name: None for name in ALL_LINES}
    sigd: dict[str, Optional[str]] = {name: None for name in ALL_LINES}
    pending: dict[str, Optional[tuple]] = {name: None for name in ALL_LINES}
    unfilled = {name: 0 for name in ALL_LINES}
    plans_hist: dict[str, dict] = {name: {} for name in ALL_LINES}
    engines = {name: ENGINE[name] for name in SYSTEM_NAMES}   # v4.3：只跑在用的三套（退用系統唔再進入重放）
    for i in range(start, n):
        date = cx.bars[i]["date"]
        plans: dict[str, dict] = {}
        for name, fn in engines.items():
            prev = plans_hist[name].get(i - 1)
            pl = safe_plan(fn, cx, i, prev, name)
            pl["sys"] = name
            plans[name] = pl
            plans_hist[name][i] = pl
            # A) 先處理持仓
            if openp[name] is not None:
                r = manage_open(openp[name], cx, i, pl)
                if r:
                    trades[name].append(close_trade(openp[name], cx, i, r[0], r[1], sigd[name] or date))
                    openp[name], sigd[name] = None, None
                else:
                    continue          # 仍持有 → 不另開新倉
            # B) 掛單成交
            if openp[name] is None and pending[name] is not None:
                pl0, exp = pending[name]
                if i > exp:
                    pending[name], unfilled[name] = None, unfilled[name] + 1
                else:
                    filled = try_fill(pl0, cx, i)
                    if filled:
                        r = manage_open(filled, cx, i, None, same_bar=True)
                        if r:
                            trades[name].append(close_trade(filled, cx, i, r[0], r[1] + "（入場當日）",
                                                            cx.bars[pl0["_i"]]["date"]))
                            openp[name] = None
                        else:
                            openp[name], sigd[name] = filled, cx.bars[pl0["_i"]]["date"]
                        pending[name] = None
            # C) 新信號 → 掛單（最早 i+1 成交）
            if openp[name] is None and pending[name] is None and pl["side"] in ("做多", "做空"):
                pl["_i"] = i
                pending[name] = (pl, i + cx.p["entry_valid_bars"])
        # D) 綜合層：多數票 → 掛單（最早 i+1 成交）
        comp = composite_plan(plans, i, cx)
        comp["sys"] = COMPOSITE_NAME
        plans[COMPOSITE_NAME] = comp
        plans_hist[COMPOSITE_NAME][i] = comp
        if openp[COMPOSITE_NAME] is not None:
            r = manage_open(openp[COMPOSITE_NAME], cx, i, comp)
            if r:
                trades[COMPOSITE_NAME].append(close_trade(openp[COMPOSITE_NAME], cx, i, r[0], r[1],
                                                          sigd[COMPOSITE_NAME] or date))
                openp[COMPOSITE_NAME], sigd[COMPOSITE_NAME] = None, None
        if openp[COMPOSITE_NAME] is None and pending[COMPOSITE_NAME] is not None:
            pl0, exp = pending[COMPOSITE_NAME]
            if i > exp:
                pending[COMPOSITE_NAME], unfilled[COMPOSITE_NAME] = None, unfilled[COMPOSITE_NAME] + 1
            else:
                filled = try_fill(pl0, cx, i)
                if filled:
                    r = manage_open(filled, cx, i, None, same_bar=True)
                    if r:
                        trades[COMPOSITE_NAME].append(close_trade(filled, cx, i, r[0],
                                                                  r[1] + "（入場當日）", cx.bars[pl0["_i"]]["date"]))
                    else:
                        openp[COMPOSITE_NAME], sigd[COMPOSITE_NAME] = filled, cx.bars[pl0["_i"]]["date"]
                    pending[COMPOSITE_NAME] = None
        if (openp[COMPOSITE_NAME] is None and pending[COMPOSITE_NAME] is None
                and comp["side"] in ("做多", "做空")):
            comp["_i"] = i
            pending[COMPOSITE_NAME] = (comp, i + cx.p["entry_valid_bars"])
    # 重放結束時仍打開的倉 → 帶出來，讓讀者知道「回測裡目前還持有邊一單」
    last = n - 1
    open_now = {}
    for name in ALL_LINES:
        if openp[name] is not None:
            mk = manage_open(openp[name], cx, last, None, same_bar=True)
            if mk:
                trades[name].append(close_trade(openp[name], cx, last, mk[0], mk[1] + "（重放截止日強制結算）",
                                                sigd[name] or cx.bars[last]["date"]))
                openp[name] = None
            else:
                op = openp[name]
                open_now[name] = {"side": op["side"], "entry": op["entry"], "stop": op["stop"],
                                  "target": op["target"], "entry_date": cx.bars[op["i_entry"]]["date"],
                                  "bars_held": last - op["i_entry"], "unrealized_pts":
                                      round((cx.closes[last] - op["entry"]) if op["side"] == "做多"
                                            else (op["entry"] - cx.closes[last]), 1)}
    return {"trades": trades, "open": open_now, "unfilled": unfilled,
            "plans_hist": plans_hist, "sample_start": cx.bars[start]["date"],
            "sample_end": cx.bars[last]["date"], "n_days": last - start + 1}


# ---------------------------------------------------------------------------
# 統計
# ---------------------------------------------------------------------------
def vote_ledger(plans_hist: dict[str, dict], bars: list[dict], start: int) -> dict:
    """逐日「方向記帳」：唔使等成交，只要有傾向就計次日收盤對收盤嘅方向與點數。

    呢度先至係「三系統綜合過往勝率 + 累積贏輸點數」最有样本嘅講法：
    落單式統計（stats_of）要求湊齊 3 票，喺恒指日線上極少觸發；逐日方向記帳
    每一天都有样本，同「散戶反指」嗰張表同一種統計。兩種都要俾，先唔會误导。
    """
    out: dict[str, Any] = {}
    for thr in (1, 2, 3):
        n = hits = 0
        cum = 0.0
        by_side = {"做多": [0, 0], "做空": [0, 0]}   # [n, hits]
        for i in range(start, len(bars) - 1):
            net = 0
            for nm in SYSTEM_NAMES:
                s = (plans_hist[nm].get(i) or {}).get("side")
                if s == "做多":
                    net += 1
                elif s == "做空":
                    net -= 1
            if abs(net) < thr:
                continue
            chg = bars[i + 1]["close"] - bars[i]["close"]
            d = "做多" if net > 0 else "做空"
            n += 1
            by_side[d][0] += 1
            if (chg > 0) == (net > 0):
                hits += 1
                by_side[d][1] += 1
            cum += chg if net > 0 else -chg
        out[f"≥{thr} 票"] = {"n": n, "hits": hits,
                            "hit_rate": round(hits / n * 100, 1) if n else None,
                            "cum_points": round(cum, 1),
                            "avg_pts": round(cum / n, 1) if n else None,
                            "by_side": {k: {"n": v[0], "hits": v[1],
                                            "hit_rate": round(v[1] / v[0] * 100, 1) if v[0] else None}
                                        for k, v in by_side.items()}}
    # 每個系統自身嘅逐日方向記帳（1 票即傾向）
    per: dict[str, Any] = {}
    for nm in SYSTEM_NAMES:
        n = hits = 0
        cum = 0.0
        for i in range(start, len(bars) - 1):
            s = (plans_hist[nm].get(i) or {}).get("side")
            if s not in ("做多", "做空"):
                continue
            chg = bars[i + 1]["close"] - bars[i]["close"]
            n += 1
            if (chg > 0) == (s == "做多"):
                hits += 1
            cum += chg if s == "做多" else -chg
        per[nm] = {"n": n, "hits": hits, "hit_rate": round(hits / n * 100, 1) if n else None,
                   "cum_points": round(cum, 1)}
    out["各系統自身"] = per
    return out


def stats_of(trades: list[dict], n_days: int) -> dict:
    n = len(trades)
    if not n:
        return {"n": 0, "wins": 0, "win_rate": None, "cum_points": 0.0, "expectancy": None,
                "avg_win": None, "avg_loss": None, "pl_ratio": None, "profit_factor": None,
                "max_drawdown_pts": 0.0, "avg_hold": None, "participation_pct": 0.0,
                "by_side": {}, "closed": 0}
    pts = [t["points"] for t in trades]
    wins = [p for p in pts if p > 0]
    losses = [p for p in pts if p <= 0]
    cum = 0.0
    peak = dd = 0.0
    for p in pts:
        cum += p
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    by_side = {}
    for sd in ("做多", "做空"):
        sub = [t for t in trades if t["side"] == sd]
        by_side[sd] = {"n": len(sub), "wins": sum(1 for t in sub if t["points"] > 0),
                       "cum_points": round(sum(t["points"] for t in sub), 1),
                       "win_rate": (round(sum(1 for t in sub if t["points"] > 0) / len(sub) * 100, 1)
                                    if sub else None)}
    return {"n": n, "wins": len(wins), "win_rate": round(len(wins) / n * 100, 1),
            "cum_points": round(sum(pts), 1),
            "expectancy": round(sum(pts) / n, 1),
            "avg_win": round(_mean(wins), 1) if wins else None,
            "avg_loss": round(_mean(losses), 1) if losses else None,
            "pl_ratio": (round(abs(_mean(wins) / _mean(losses)), 2) if wins and losses and _mean(losses) else None),
            "profit_factor": (round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else None),
            "max_drawdown_pts": round(dd, 1),
            "avg_hold": round(_mean([t["bars_held"] for t in trades]), 1),
            "participation_pct": round(n / max(n_days, 1) * 100, 1),
            "by_side": by_side, "closed": n}


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def analyze(data: dict) -> dict:
    hist = ((data.get("hsi_history") or {}).get("HSI_LONG")
            or (data.get("hsi_history") or {}).get("HSI") or [])
    bars = clean_bars(hist)
    res: dict[str, Any] = {"status": "ok", "engine": "systems.py v1",
                           "contract": {"instrument": "恆生指數（hkHSI）", "freq": "日",
                                        "adjust": "前復權（騰訊 fqkline）", "volume_proxy": "整市成交額（億港元，指數無成交量）",
                                        "cost_model": "未計手續費/滑點/期指換倉成本",
                                        "assumption": "同一根 K 線內止損與目標都觸及 → 按止損先成交"}}
    if len(bars) < P["min_live_bars"]:
        res.update(status="degraded",
                   note=(f"恒指日 K 只有 {len(bars)} 根，不足 {P['min_live_bars']} 根 → "
                         "三系統判斷與勝率統計本期**不予輸出**（缺數據就降級，不用近似值補）"),
                   bars=len(bars))
        return res
    cx = Ctx(bars)
    i = len(bars) - 1
    plans: dict[str, dict] = {}
    for name in SYSTEM_NAMES:          # v4.3：只算在用嘅三套（退用系統唔進入今日判斷）
        fn = ENGINE[name]
        pl = safe_plan(fn, cx, i, None, name)
        pl["sys"] = name
        pl["as_of"] = bars[i]["date"]
        plans[name] = pl
    comp = composite_plan(plans, i, cx)
    comp["as_of"] = bars[i]["date"]
    plans[COMPOSITE_NAME] = comp
    # 起點：正常 260（約一年）；日 K 不夠時往前提，但留夠 120 根樣本先統計
    start = max(120, min(P["start_i"], len(bars) - 120))
    wf = walk_forward(cx, start)
    out = {"systems": {}, "plans": plans, "composite_votes": comp.get("extra", {}).get("votes") or {}}
    for name in ALL_LINES:
        stt = stats_of(wf["trades"][name], wf["n_days"])
        eq, cum = [], 0.0
        for t in wf["trades"][name]:
            cum = round(cum + t["points"], 1)
            eq.append([t["exit_date"], cum])
        out["systems"][name] = {
            "stats": stt,
            "open": wf["open"].get(name),
            "unfilled_orders": wf["unfilled"].get(name),
            "recent_trades": wf["trades"][name][-6:][::-1],
            "equity": eq,          # 累積點數曲線（只給圖表用，prompt 裡會被剔掉）
        }
    out["sample"] = {"start": wf["sample_start"], "end": wf["sample_end"], "n_days": wf["n_days"],
                     "bars": len(bars), "start_i": start}
    out["ledger"] = vote_ledger(wf["plans_hist"], bars, start)
    out["as_of_bar"] = bars[i]["date"]
    out["target_date"] = ((data.get("timing") or {}).get("target_date")
                          or (bars[i + 1]["date"] if i + 1 < len(bars) else bars[i]["date"]))
    out["spot"] = bars[i]["close"]
    out["notes"] = [
        "三系統同用同一個走前式重放窗口（起點 " + wf["sample_start"] + "），勝率與累積點數才可横向比較",
        "獵人系統喺簡報裡輸出名為「量價系統」（用戶要求）；該系統本身唔用任何指标",
        "纏論層只到筆＋筆中枢（線段層未實作），三買/三賣只喺已確認結構上出手；背馳三口徑並列入附錄",
        "動量系統喺港股指數上只能退化為日線口徑：個股層嘅 float/盤口/逐筆/VWAP 本機無源，相關條件標「無法評分」",
        "全部統計為**鏡像重放**結果，唔係實盤成交紀錄，亦唔承諾未來勝率",
    ]
    res.update(out)
    return res


# ---------------------------------------------------------------------------
# 實盤追蹤（與散戶反指同一套路：記錄 → 回填 → 勝率 → 附錄）
# ---------------------------------------------------------------------------
def record_signals(state: dict, res: dict) -> list[dict]:
    """把今日三系統＋綜合的判斷落成實盤追蹤記錄。同日重跑不重複記。

    v4.1 保护（与 v3 对 run_phase 缺失的保护同一类）：实盘单的前提係「判断在先、成交在后」。
    用 `--from-data` 复跑旧快照时，快照里的 timing.target_date 可能已经等于（甚至早于）
    日 K 最后一根 → 这时候记录会「喺判断当日就成交」，属同一根 bar 的前视污染。
    这种记录一律不入实盘账（宁可少一条，也不要一条算错的）。
    """
    day = res.get("as_of_bar")
    if not day:
        return []
    tgt = res.get("target_date") or day
    if tgt <= day:
        res["record_skipped"] = (f"target_date={tgt} ≤ 最後一根已收盤日 K={day}（复跑旧快照的时窗错位）"
                                 "→ 本期不記實盤單，避免同一根 bar 先判断后成交嘅前视污染")
        return []
    lst = state.setdefault("sys_signals", [])
    if any(r.get("signal_date") == day and r.get("sys") == COMPOSITE_NAME for r in lst):
        return []
    added = []
    for name in ALL_LINES:
        pl = (res.get("plans") or {}).get(name) or {}
        if pl.get("side") not in ("做多", "做空", "觀望"):
            continue
        rec = {"sys": name, "signal_date": day, "target_date": tgt, "side": pl.get("side"),
               "entry": pl.get("entry"), "stop": pl.get("stop"), "target": pl.get("target"),
               "rr": pl.get("rr"), "entry_type": pl.get("entry_type"), "setup": pl.get("setup"),
               "rules": pl.get("rules") or [], "max_hold": pl.get("max_hold"),
               "status": "pending", "evaluated": False}
        lst.append(rec)
        added.append(rec)
    return added


def settle_signals(state: dict, raw_bars: list[dict]) -> list[dict]:
    """用恒指日 K 把 pending 記錄推進：掛單→成交→止損/目標/時間出場。冪等，不重複計。"""
    bars = clean_bars(raw_bars)
    if not bars:
        return []
    idx = {b["date"]: n for n, b in enumerate(bars)}
    changed: list[dict] = []
    for r in state.get("sys_signals") or []:
        if r.get("evaluated"):
            continue
        if r.get("side") not in ("做多", "做空"):
            r.update(status="無信號（該系統當日觀望）", evaluated=True,
                     note="不計入勝率樣本，只記錄該系統當日出手率")
            changed.append(r)
            continue
        j = idx.get(r.get("target_date"))
        if j is None:
            continue                      # 目標日未收盤/無該 bar → 再等（不猜）
        if r.get("status") == "pending":
            for k in range(j, min(j + P["entry_valid_bars"], len(bars))):
                px = _fill_rec(r, bars[k])
                if px is not None:
                    r.update(status="open", entry_px=px, entry_date=bars[k]["date"], i0=k)
                    # 入場當日先查一次止損（保守）
                    mk = _exit_rec(r, bars[k], k, same_bar=True)
                    if mk:
                        _finish_rec(r, bars[k], mk)
                    break
            if r.get("status") == "pending" and j + P["entry_valid_bars"] < len(bars):
                r.update(status="掛單未觸發", evaluated=True,
                         note=f"{P['entry_valid_bars']} 根日 K 內未成交 → 不入勝率樣本")
                changed.append(r)
                continue
        if r.get("status") == "open":
            last = len(bars) - 1
            for k in range(r["i0"] + 1, last + 1):
                mk = _exit_rec(r, bars[k], k)
                if mk:
                    _finish_rec(r, bars[k], mk)
                    break
            if r.get("status") == "open":
                continue
        if r.get("evaluated"):
            changed.append(r)
    return changed


def _fill_rec(r: dict, bar: dict) -> Optional[float]:
    up = r["side"] == "做多"
    e = _f(r.get("entry"))
    if e is None:
        return None
    if (r.get("entry_type") or "limit") == "limit":
        if up and _f(bar["low"]) is not None and bar["low"] <= e:
            return round(min(e, bar["open"]), 1)
        if (not up) and _f(bar["high"]) is not None and bar["high"] >= e:
            return round(max(e, bar["open"]), 1)
    else:
        if up and _f(bar["high"]) is not None and bar["high"] >= e:
            return round(max(e, bar["open"]), 1)
        if (not up) and _f(bar["low"]) is not None and bar["low"] <= e:
            return round(min(e, bar["open"]), 1)
    return None


def _exit_rec(r: dict, bar: dict, k: int, same_bar: bool = False) -> Optional[tuple[float, str]]:
    up = r["side"] == "做多"
    stop, tgt = _f(r.get("stop")), _f(r.get("target"))
    if up:
        if stop is not None and bar["low"] <= stop:
            return round(min(stop, bar["open"]), 1), "止損"
        if tgt is not None and bar["high"] >= tgt:
            return round(max(tgt, bar["open"]), 1), "達標"
    else:
        if stop is not None and bar["high"] >= stop:
            return round(max(stop, bar["open"]), 1), "止損"
        if tgt is not None and bar["low"] <= tgt:
            return round(min(tgt, bar["open"]), 1), "達標"
    if same_bar:
        return None
    mh = r.get("max_hold") or 10
    if k - r.get("i0", k) >= mh:
        return round(bar["close"], 1), f"時間出場（{k - r.get('i0', k)} 根 ≥ {mh} 根）"
    return None


def _finish_rec(r: dict, bar: dict, mk: tuple) -> None:
    px, reason = mk
    e = r.get("entry_px") or r.get("entry")
    pts = (px - e) if r["side"] == "做多" else (e - px)
    r.update(status="已結算", exit_date=bar["date"], exit_px=round(px, 1),
             points=round(pts, 1), reason=reason, evaluated=True)


def track_stats(state: dict) -> dict:
    out = {}
    for name in ALL_LINES:
        rs = [r for r in (state.get("sys_signals") or []) if r.get("sys") == name]
        ev = [r for r in rs if r.get("evaluated") and r.get("status") == "已結算"]
        pts = [r["points"] for r in ev if _f(r.get("points")) is not None]
        wins = [p for p in pts if p > 0]
        out[name] = {"n": len(pts), "wins": len(wins),
                     "win_rate": round(len(wins) / len(pts) * 100, 1) if pts else None,
                     "cum_points": round(sum(pts), 1) if pts else 0.0,
                     "avg_win": round(_mean(wins), 1) if wins else None,
                     "avg_loss": round(_mean([p for p in pts if p <= 0]), 1) if any(p <= 0 for p in pts) else None,
                     "pending": sum(1 for r in rs if not r.get("evaluated")),
                     "untriggered": sum(1 for r in rs if r.get("status") == "掛單未觸發"),
                     "no_signal": sum(1 for r in rs if r.get("status", "").startswith("無信號")),
                     "calls": sum(1 for r in rs if r.get("side") in ("做多", "做空"))}
    return out


# ---------------------------------------------------------------------------
# 輸出：注入到模組 10 的表格 + 文末附錄 + Discord 摘要
# ---------------------------------------------------------------------------
def _score_txt(pl: dict) -> str:
    s = pl.get("score") or [0, 0]
    return f"{s[0]}/{s[1]}"


def table(res: dict, track: Optional[dict] = None, data: Optional[dict] = None) -> str:
    """模組 10 的程序表。三系統＋綜合，一行一個：方向、位置、止損、目標、R:R、回測與實盤战绩。"""
    plans = res.get("plans") or {}
    spot = _f(res.get("spot"))
    rows = ["### 10A｜三系統今日判斷（程式按各系統自身規則推論，模型只准解讀、不得改寫數字）", "",
            "| 系統 | 今日優勢 | 觸發方式 | 入場位 | 距現貨 | 止損位 | 目標位 | R:R | 條件滿足 | 回測勝率 | 回測累積點 | 實盤勝率 | 實盤累積點 |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for name in ALL_LINES:
        pl = plans.get(name) or {}
        stt = ((res.get("systems") or {}).get(name) or {}).get("stats") or {}
        tk = (track or {}).get(name) or {}
        e, s2, t3 = pl.get("entry"), pl.get("stop"), pl.get("target")
        dist = "—" if (e is None or spot is None) else f"{e - spot:+,.0f}"
        rr = "—" if not pl.get("rr") else "{:.1f}".format(float(pl["rr"]))
        bt = "無樣本" if not stt.get("n") else "{}%（{}/{}）".format(stt["win_rate"], stt["wins"], stt["n"])
        fw = "建立中" if not tk.get("n") else "{}%（{}/{}）".format(tk["win_rate"], tk["wins"], tk["n"])
        rows.append(f"| **{name}** | {pl.get('side') or '—'} | {pl.get('setup') or '—'} | {_lvl(e)} | {dist} "
                    f"| {_lvl(s2)} | {_lvl(t3)} | {rr} | {_score_txt(pl)} "
                    f"| {bt} | {_pts(stt.get('cum_points'))} "
                    f"| {fw} | {_pts(tk.get('cum_points'))} |")
    out = "\n".join(rows)
    sm = res.get("sample") or {}
    out += (f"\n\n> **統計口徑（重要）**：回測欄 = 程式喺恒指日 K 上做**走前式重放**（{sm.get('start')} → "
            f"{sm.get('end')}，{sm.get('n_days')} 個交易日），第 i 日只能用 bars[0..i]，倉喺 i+1 建；"
            "同一根 K 線內止損與目標都觸及时**一律算止損**；未計手續費/滑點。"
            "實盤欄 = 本系統自上線日起逐日記錄、逐日回填嘅紙面單（樣本尚少，只作對照）。"
            "三系統同窗口，先可以横比。勝率唔係承諾，樣本小嘅時候只能當記錄。")
    # 10A-2 逐日方向記帳（落單式統計样本少嘅時候，呢張先至講得出「過往勝率與累積點」）
    lg = res.get("ledger") or {}
    if lg:
        rows2b = ["", "### 10A-2｜逐日方向記帳（唔使等成交：今日傾向 vs 次日收盤對收盤）", "",
                  "| 口徑 | 有傾向嘅日數 | 方向命中 | 命中率 | 累積點 | 平均每日(點) | 做多命中 | 做空命中 |",
                  "|---|---|---|---|---|---|---|---|"]
        _entry_thr = f"≥{P['composite']['votes_min']} 票"
        for thr in _LEDGER_THRS:
            v = lg.get(thr) or {}
            bs = v.get("by_side") or {}
            lg1, ls1 = bs.get("做多") or {}, bs.get("做空") or {}
            rows2b.append(f"| {thr}（{'綜合落單門檻' if thr == _entry_thr else '含單系統傾向'}） "
                          f"| {v.get('n')} | {v.get('hits')} | {_fmt_pct(v.get('hit_rate'))} "
                          f"| {_pts(v.get('cum_points'))} | {_pts(v.get('avg_pts'))} "
                          f"| {_fmt_pct(lg1.get('hit_rate'))}（{lg1.get('hits')}/{lg1.get('n')}） "
                          f"| {_fmt_pct(ls1.get('hit_rate'))}（{ls1.get('hits')}/{ls1.get('n')}） |")
        per = lg.get("各系統自身") or {}
        rows2b.append("| **各系統自身**（1 票即傾向） | | | | | | | |")
        for nm in SYSTEM_NAMES:
            p = per.get(nm) or {}
            rows2b.append(f"| {nm} | {p.get('n')} | {p.get('hits')} | {_fmt_pct(p.get('hit_rate'))} "
                          f"| {_pts(p.get('cum_points'))} | {_pts(round((p.get('cum_points') or 0) / p['n'], 1)) if p.get('n') else '—'} | — | — |")
        out += "\n" + "\n".join(rows2b)
        out += ("\n\n> 點解要有呢張：落單式統計（10A 嗰兩欄）要湊齊綜合門檻票數先至會開倉，喺恒指日線上樣本極少；"
                "呢張係**每個交易日都計**嘅方向記帳（收盤對收盤、無止損無目標），"
                "所以先至講得出「綜合判斷嘅過往勝率與累積贏輸點數」。兩張口徑唔同，唔好混用。")
    # 10B 依據與失效
    rows2 = ["", "### 10B｜各系統今日嘅依據、未滿足條件與失效條件", "",
             "| 系統 | 主要依據 | 未滿足嘅條件 | 失效條件（出現就要改口） | 規則出處 |",
             "|---|---|---|---|---|"]
    for name in ALL_LINES:
        pl = plans.get(name) or {}
        gates = pl.get("gates") or {}
        miss = "；".join(f"{k}✗" for k, v in gates.items() if v is False) or "（全部通過）"
        fail = _fail_condition(pl)
        cites = "；".join(CITES.get(r, r) for r in (pl.get("rules") or [])[:4])
        why = "；".join((pl.get("why") or [])[:2]) or "—"
        rows2.append(f"| {name} | {why} | {miss} | {fail} | {cites} |")
    out += "\n" + "\n".join(rows2)
    # 10C 目前持有
    rows3 = [n for n in ALL_LINES if ((res.get("systems") or {}).get(n) or {}).get("open")]
    if rows3:
        out += ("\n\n### 10C｜重放窗口入場、截至今日仍未平倉嘅單（計入勝率前要等它收口）\n\n"
                "| 系統 | 方向 | 入場日 | 入場 | 止損 | 目標 | 已持有 | 未實現盈虧(點) |\n|---|---|---|---|---|---|---|---|")
        for n in rows3:
            op = res["systems"][n]["open"]
            out += (f"\n| {n} | {op['side']} | {op['entry_date']} | {_lvl(op['entry'])} | {_lvl(op['stop'])} "
                    f"| {_lvl(op['target'])} | {op['bars_held']} 根 | {_pts(op['unrealized_pts'])} |")
    return out


def _fail_condition(pl: dict) -> str:
    side, stop, tgt = pl.get("side"), pl.get("stop"), pl.get("target")
    ex = pl.get("extra") or {}
    if side not in ("做多", "做空"):
        return pl.get("setup") or "—"
    if pl["sys"] == "纏論系統":
        z = (ex.get("chan") or {}).get("center") or {}
        return f"收盤重回中枢（{'ZG' if side == '做多' else 'ZD'} {_lvl(z.get('ZG') if side == '做多' else z.get('ZD'))}）"
    if pl["sys"] == "VCP系統":
        _vv = ex.get("vcp") or {}
        _pv = _vv.get("pivot_up") if side == "做多" else _vv.get("pivot_dn")
        return (f"收盤{'跌回' if side == '做多' else '漲回'}樞紐/跌破位 {_lvl(_pv)}，或觸止損 {_lvl(stop)}")
    if pl["sys"] == "雙均線系統":
        return f"排列反轉/轉為混亂或密集，或觸止損 {_lvl(stop)}（附錄 F.2 原則同進出）"
    if pl["sys"] == "動量系統":
        return f"觸止損 {_lvl(stop)}，或持有滿 {pl.get('max_hold')} 根日 K 未達目標 {_lvl(tgt)}"
    return f"觸止損 {_lvl(stop)}；或支持/阻力結構被反向穿過"


def appendix(res: dict, state: dict, track: Optional[dict] = None) -> str:
    track = track or track_stats(state)
    sm = res.get("sample") or {}
    head = ("## 附錄：三系統技術判斷回測與實盤紀錄（程式自動統計，非模型推演）\n\n"
            + digest(res) + "\n"
            + track_digest(res, track) + "\n"
            + "- 逐日方向記帳：" + " ｜ ".join(
                f"{thr}：{((res.get('ledger') or {}).get(thr) or {}).get('hit_rate')}%（"
                f"{((res.get('ledger') or {}).get(thr) or {}).get('hits')}/"
                f"{((res.get('ledger') or {}).get(thr) or {}).get('n')} 日）/"
                f"{_pts(((res.get('ledger') or {}).get(thr) or {}).get('cum_points'))} 點"
                for thr in _LEDGER_THRS if (res.get("ledger") or {}).get(thr)) + "\n"
            f"- 樣本：{sm.get('start')} → {sm.get('end')}（{sm.get('n_days')} 個交易日，恒指日 K 前復權）\n"
            f"- 口徑：走前式重放；掛單有效期 {P['entry_valid_bars']} 根；同 bar 止損優先；未計成本；"
            f"指數量能一律用**成交額**代理\n")
    rows = ["", "| 系統 | 交易數 | 勝率 | 累積點 | 期望/筆 | 平均贏(點) | 平均輸(點) | 盈虧比 | 獲利因子 | 最大回撤(點) | 平均持有(根) | 出手率 | 多/空勝率 | 掛單未觸發 |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for name in ALL_LINES:
        s = ((res.get("systems") or {}).get(name) or {}).get("stats") or {}
        bs = s.get("by_side") or {}
        lg, sh = bs.get("做多") or {}, bs.get("做空") or {}
        rows.append(f"| {name} | {s.get('n')} | {_fmt_pct(s.get('win_rate'))} | {_pts(s.get('cum_points'))} "
                    f"| {_pts(s.get('expectancy'))} | {_pts(s.get('avg_win'))} | {_pts(s.get('avg_loss'))} "
                    f"| {s.get('pl_ratio') or '—'} | {s.get('profit_factor') or '—'} "
                    f"| {_pts(s.get('max_drawdown_pts'))} | {s.get('avg_hold') or '—'} "
                    f"| {s.get('participation_pct')}% "
                    f"| 多 {_fmt_pct(lg.get('win_rate'))}({lg.get('n')})／空 {_fmt_pct(sh.get('win_rate'))}({sh.get('n')}) "
                    f"| {((res.get('systems') or {}).get(name) or {}).get('unfilled_orders')} |")
    out = head + "\n".join(rows)
    out += ("\n\n> 對照「散戶反指」呢一行：三系統同一段樣本、同一套成交假設，所以勝率與累積點可以直接横比；"
            "**累積點係恒指點數、未計成本**，換成實際牛熊證/期指會差一大截（期指一只點=50 港元、牛熊證有行權價與財務費用）。")
    # 每系統最近交易
    out += "\n\n### 各系統最近 5 筆重放交易\n"
    for name in ALL_LINES:
        rs = ((res.get("systems") or {}).get(name) or {}).get("recent_trades") or []
        if not rs:
            out += f"\n**{name}**：本期樣本內沒有產生可成交嘅單（條件未成立，唔係數據缺失）。\n"
            continue
        out += f"\n**{name}**\n\n| 信號日 | 方向 | 入場日 | 入場 | 出場日 | 出場 | 點數 | 出場原因 |\n|---|---|---|---|---|---|---|---|"
        for t in rs:
            out += (f"\n| {t['signal_date']} | {t['side']} | {t['entry_date']} | {_lvl(t['entry'])} "
                    f"| {t['exit_date']} | {_lvl(t['exit'])} | {_pts(t['points'])} | {t['reason']} |")
        out += "\n"
    # 實盤追蹤
    tk = track or {}
    ev_all = [r for r in (state.get("sys_signals") or []) if r.get("evaluated") and r.get("status") == "已結算"]
    pend = [r for r in (state.get("sys_signals") or []) if not r.get("evaluated")]
    out += (f"\n\n## 附錄：三系統＋綜合**實盤紙面單**追蹤（上線後逐日記錄，同回測分開計）\n\n"
            f"已結算 {len(ev_all)} 張、待評估 {len(pend)} 張。\n")
    for name in ALL_LINES:
        t = tk.get(name) or {}
        out += (f"\n- **{name}**：已結算 {t.get('n')} 張，勝率 {_fmt_pct(t.get('win_rate'))}，"
                f"累積 {_pts(t.get('cum_points'))} 點；觀望日 {t.get('no_signal')} 日、掛單未觸發 {t.get('untriggered')} 次")
    last = (state.get("sys_signals") or [])[-12:]
    if last:
        out += ("\n\n| 信號日 | 系統 | 方向 | 入場 | 止損 | 目標 | 狀態 | 入場價 | 出場價 | 點數 | 原因 |\n"
                "|---|---|---|---|---|---|---|---|---|---|---|")
        for r in last:
            out += (f"\n| {r.get('signal_date')} | {r.get('sys')} | {r.get('side')} | {_lvl(r.get('entry'))} "
                    f"| {_lvl(r.get('stop'))} | {_lvl(r.get('target'))} | {r.get('status')} "
                    f"| {_lvl(r.get('entry_px'))} | {_lvl(r.get('exit_px'))} | {_pts(r.get('points'))} "
                    f"| {r.get('reason') or r.get('note') or '—'} |")
        out += "\n"
    out += ("\n\n> **紅線（一定要睇）**：① 以上全部係**規則重放**唔係實盤成交，冇計手續費、滑點、"
            "期指保證金與展期、牛熊證財務費用與被收回風險；② 每個系統嘅參數都係凍結值，"
            "換參數會換一套完全唔同嘅勝率（呢個正正說明勝率唔係穩定優勢）；③ 樣本只有 "
            f"{sm.get('n_days')} 個交易日，三系統之中出手少嘅（例如纏論）樣本更小，"
            "統計上只可以當**記錄**，唔可以當優勢證明；④ 獵人系統本身唔承諾勝率（技能紅線 7），"
            "佢俾嘅係條件式計劃；⑤ 纏論線段層未實作、筆嘅划分存在多義（min_bi_len 4→10 筆數 242→6），"
            "所以纏論嗰一列對參數最敏感，睇結果時要先假設佢最唔穩。")
    return out


def _fmt_pct(v: Any) -> str:
    return "—" if v is None else f"{v}%"


def digest(res: dict) -> str:
    plans = res.get("plans") or {}
    parts = []
    for name in ALL_LINES:
        pl = plans.get(name) or {}
        stt = ((res.get("systems") or {}).get(name) or {}).get("stats") or {}
        wr = f"{stt['win_rate']}%" if stt.get("n") else "無樣本"
        _lbl = "綜合" if name == COMPOSITE_NAME else name.replace("系統", "")
        parts.append(f"{_lbl}={pl.get('side')}"
                     + (f"@{_lvl(pl.get('entry'))}" if pl.get("entry") else "")
                     + f"(回測{wr}/{_pts(stt.get('cum_points'))}點)")
    return f"**{COMPOSITE_NAME}今日判斷：** " + " ｜ ".join(parts)


def track_digest(res: dict, track: dict) -> str:
    parts = []
    for name in ALL_LINES:
        t = (track or {}).get(name) or {}
        _lbl = "綜合" if name == COMPOSITE_NAME else name.replace("系統", "")
        parts.append(f"{_lbl}=" + (
            f"{t['win_rate']}%/{_pts(t.get('cum_points'))}點（{t['n']} 筆）" if t.get("n")
            else f"未結算（{t.get('pending') or 0} 筆待評估）"))
    return f"**{COMPOSITE_NAME}實盤累計：** " + " ｜ ".join(parts)


def params_note() -> str:
    """把凍結參數攤開，讀者可以照住復算。"""
    h, d, v, m, c, x = (P["hunter"], P["dual_ma"], P["vcp"], P["momentum"], P["chan"], P["composite"])
    return ("量價(獵人)：61.8 唯一回調位、回調深度上限 "
            f"{h['retr_over70'] * 100:.0f}%、目標只用延伸 {h['ext']}、R:R≥{h['min_rr']}、"
            f"止損距≤{h['stop_max_atr']}×ATR{P['atr_n']}、持有≤{h['max_hold']} 根、"
            f"共鳴計分≥{h['score_min']}\n"
            f"雙均線（v4.3 已退用，参数照留俾日後重開）：EMA/SMA {d['groups']}＋SMA{d['refs']}、密集門檻極差≤{d['conv_pct']}%、"
            f"時鐘帶 g250 閾值 {d['bands']}、回踩區≤{d['zone_atr']}×ATR、R:R≥{d['min_rr']}、持有≤{d['max_hold']} 根\n"
            f"VCP（v4.3 已退用）：趨勢 {v['ma_fast']}/{v['ma_slow']} 同向、樞紐={v['pivot_lb']} 根收盤高且形成≥{v['pivot_age']} 天、"
            f"收窄比≤{v['contract_ratio']}、整理高 {v['tight_atr_min']}–{v['tight_atr_max']}×ATR、"
            f"量能萎縮≤{v['vol_dry_max']}、突破≥{v['vol_break']}×、不追高>{v['chase_max_pct']}%、R:R≥{v['min_rr']}、持有≤{v['max_hold']} 根\n"
            f"動量：回溯 {m['look']} 根、突破量能≥{m['vol_break']}×、止損 {m['stop_atr']}×ATR、"
            f"R:R≥{m['min_rr']}、時間止損 {m['time_stop']} 根\n"
            f"纏論：min_bi_len={c['min_bi_len']}（≈老筆）、fractal={c['fractal_mode']}、gap={c['gap_mode']}、"
            f"中枢={c['center_units']} 筆重疊、三買/三賣窗口 {c['third_within']} 筆、"
            f"信號最遲 {c['third_max_age']} 根內、失效=重回中枢、R:R≥{c['min_rr']}、持有≤{c['max_hold']} 根"
            f"（線段層未實作）\n綜合：≥{x['votes_min']} 票同向且多於對向、價位取同向系統中位數、持有≤{x['max_hold']} 根"
            f"；掛單有效期 {P['entry_valid_bars']} 根")
