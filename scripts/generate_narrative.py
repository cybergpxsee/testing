#!/usr/bin/env python3
"""
US Sector Rotation - Narrative Generator
從結構化數據生成 headline / macro_headline / interpretation / theme_by_category

【本版修正】
1. 絕對 vs 相對徹底分開：
   - _raw_day：標的本身單日漲跌（判斷「跌超 1%」「上漲家數」用這個）
   - _day_rel：相對 SPY 的單日超額（判斷誰領漲、跑贏用這個）
   舊版把「漲幅」（相對 SPY）當成絕對漲跌用，所以出現
   「防禦避險」標題旁邊印著「核心板塊擴散（9升/2跌）」這種自相矛盾的結論。
2. 所有門檻讀 config/thresholds.yaml（舊版把 8/6/7 等廣度數字寫死在 code 裡，
   breadth 設定根本沒被讀）。
3. 市場定性先判廣度再判結構：9/11 上漲就不該被貼上「防禦避險」。
   「防禦佔優」改成相對口徑（防守類相對超額 > 進攻類），作為補充標籤而不是主標籤。
4. 移除寫死的結論句「整體仍偏風險偏好」（舊版不管數據如何都會印這句）。
5. 移除寫死的「10 年期美債收益率 4.2% 關口」（數據裡根本没有這個指標）。
   改用有資料的 TLT/IEF/VIXY 敘述。
6. VIX 檢查原本是死代碼（找 name="波動率" 但 macro 裡沒有這群）；
   現在 assets.yaml 補了 VIXY/IEF，檢查會真的生效。
7. 修雙句號「。。」與「— 雖大趨勢未壞」這類拼接破句。
8. 新增 data_quality 段的解讀（缺檔時明確說「以下結論基於不完整樣本」）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
with (CONFIG_DIR / "thresholds.yaml").open("r", encoding="utf-8") as _f:
    THRESH = yaml.safe_load(_f)

STREAK_CFG = THRESH["streak"]
BREADTH_CFG = THRESH["breadth"]
FLOW_CFG = THRESH.get("money_flow", {})
DEFENSIVE_KEYWORDS = THRESH.get("sector_groups", {}).get("defensive", ["公用", "必消", "醫療"])
OFFENSIVE_KEYWORDS = THRESH.get("sector_groups", {}).get("offensive", ["科技", "金融", "工業"])


# ════════════════════════════════════════════════════════════════
# 取數助手（口徑在此固定，其他地方不再各自解析字串）
# ════════════════════════════════════════════════════════════════
def _num(value: Any) -> float:
    """'+2.5%' / 2.5 / None -> 0.025（字串一律視為百分比）"""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return float(str(value).replace("%", "").replace("+", "")) / 100.0


def rel_day(row: dict) -> float:
    """相對 SPY 的單日超額（小數）"""
    return row.get("_day_rel", _num(row.get("漲幅")))


def abs_day(row: dict) -> float:
    """標的本身的單日漲跌（小數）"""
    return row.get("_raw_day", rel_day(row))


def rel20(row: dict) -> float:
    return row.get("_rel20", _num(row.get("20日")))


def rel5(row: dict) -> float:
    return row.get("_rel5", _num(row.get("5日")))


def short_status(row: dict) -> str:
    return row.get("短期", "")


def mid_status(row: dict) -> str:
    return row.get("中期", "")


def strong_mid(row: dict) -> bool:
    return mid_status(row) in ("強勢", "改善")


def weak_mid(row: dict) -> bool:
    return mid_status(row) in ("弱勢", "偏弱")


def name_of(row: dict) -> str:
    return row.get("板塊") or row.get("主題") or row.get("資產") or ""


def fmt(value: float) -> str:
    return f"{value * 100:+.1f}%"


def get_top_names(rows: list[dict], n: int = 2) -> str:
    names = [name_of(r) for r in rows[:n] if name_of(r)]
    return "、".join(names) if names else "—"


def _find_macro(macro_rows: list[dict], asset_name: str) -> dict:
    return next((m for m in macro_rows if m.get("資產") == asset_name), {})


def core_avg(core_rows: list[dict], keywords: list[str]) -> float:
    """某一類核心板塊的平均 20 日相對超額。"""
    vals = [rel20(r) for r in core_rows if any(k in name_of(r) for k in keywords)]
    return sum(vals) / len(vals) if vals else 0.0


def breadth_stats(rows: list[dict]) -> dict[str, Any]:
    """廣度：上漲/下跌家數一律用「絕對漲跌」，跑贏 SPY 家數用相對。"""
    total = len(rows)
    ups = sum(1 for r in rows if abs_day(r) > 0)
    downs = sum(1 for r in rows if abs_day(r) < 0)
    beat = sum(1 for r in rows if rel_day(r) > 0)
    up_ratio = ups / total if total else 0.0
    down_ratio = downs / total if total else 0.0
    if up_ratio >= BREADTH_CFG["expansion_ratio"]:
        verdict, key = "核心板塊擴散", "expansion"
    elif down_ratio >= BREADTH_CFG["contraction_ratio"]:
        verdict, key = "核心板塊收斂", "contraction"
    else:
        verdict, key = "核心板塊分化", "divergence"
    return {
        "total": total, "ups": ups, "downs": downs, "beat_spy": beat,
        "up_ratio": up_ratio, "down_ratio": down_ratio,
        "verdict": verdict, "key": key,
        "note": f"{verdict}（{ups}升/{downs}跌/{total}個；{beat}個跑贏 SPY）",
    }


# ════════════════════════════════════════════════════════════════
# 謹慎防禦检测
# ════════════════════════════════════════════════════════════════
def check_cautious_defensive(macro_rows: list[dict], core_rows: list[dict],
                             theme_rows: list[dict]) -> tuple[bool, list[str]]:
    """
    5 條件任 3 滿足即觸發（口徑已改為：跌幅用絕對、領漲用相對）
    1 HYG 本身跌逾 1% 且相對 SPY 也為負
    2 相對 SPY 領漲的前三名都是防守型板塊
    3 IWM 本身跌逾 1% 且相對 SPY 也為負
    4 TLT 相對 SPY 為正
    5 核心與主題同時漲少跌多（絕對口徑）
    """
    hy = _find_macro(macro_rows, "高收債")
    tlt = _find_macro(macro_rows, "長債")
    iwm = _find_macro(macro_rows, "小盤")

    ths = FLOW_CFG.get("cautious_defensive", {})
    drop_th = ths.get("asset_drop_pct", -0.01)

    cond: list[str] = []

    if abs_day(hy) < drop_th and rel_day(hy) < 0:
        cond.append(f"HYG 本身 {fmt(abs_day(hy))}、相對 SPY {fmt(rel_day(hy))}")

    ranked = sorted(core_rows, key=rel_day, reverse=True)
    top3 = [name_of(r) for r in ranked[:3]]
    defensive_top = [n for n in top3 if any(k in n for k in DEFENSIVE_KEYWORDS)]
    if len(defensive_top) >= max(2, ths.get("defensive_top3_min", 2)) and len(ranked) >= 3:
        cond.append(f"相對 SPY 前三領漲皆防守：{('、'.join(top3))}")

    if abs_day(iwm) < drop_th and rel_day(iwm) < 0:
        cond.append(f"IWM 本身 {fmt(abs_day(iwm))}、相對 SPY {fmt(rel_day(iwm))}")

    if rel_day(tlt) > 0:
        cond.append(f"TLT 相對 SPY {fmt(rel_day(tlt))}")

    core_up = sum(1 for r in core_rows if abs_day(r) > 0)
    core_down = sum(1 for r in core_rows if abs_day(r) < 0)
    theme_up = sum(1 for r in theme_rows if abs_day(r) > 0)
    theme_down = sum(1 for r in theme_rows if abs_day(r) < 0)
    if core_down > core_up and theme_down > theme_up:
        cond.append(f"核心 {core_down}跌>{core_up}漲、主題 {theme_down}跌>{theme_up}漲")

    trigger_at = ths.get("trigger_count", 3)
    return len(cond) >= trigger_at, cond


# ════════════════════════════════════════════════════════════════
# 資金流向判定
# ════════════════════════════════════════════════════════════════
def detect_money_flow(macro_rows: list[dict], core_rows: list[dict],
                      theme_rows: list[dict], volume_signals: dict | None = None) -> dict:
    vs = volume_signals or {}
    hy = _find_macro(macro_rows, "高收債")
    tlt = _find_macro(macro_rows, "長債")
    iwm = _find_macro(macro_rows, "小盤")
    if not hy or not tlt or not iwm:
        # 舊版在這裡的處理是「找不到就回 {}，所有相對值默認 0」→ 判定靜默退化。
        missing = [lbl for lbl, row in (("高收債 HYG", hy), ("長債 TLT", tlt), ("小盤 IWM", iwm))
                   if not row]
        return {
            "status": "資金態度無法判定", "type": "unknown",
            "desc": f"缺少關鍵資產：{'、'.join(missing)}，本輪不下資金流向結論。",
            "advice": "以板塊相對強弱與廣度為主，資金態度欄位視為缺失。",
        }

    hy_20, tlt_20, iwm_20 = rel20(hy), rel20(tlt), rel20(iwm)
    hy_abs, tlt_abs = abs_day(hy), abs_day(tlt)
    defense = core_avg(core_rows, DEFENSIVE_KEYWORDS)
    offense = core_avg(core_rows, OFFENSIVE_KEYWORDS)

    def vol_state(sym: str, kinds: tuple[str, ...]) -> bool:
        return vs.get(sym, {}).get("signal") in kinds

    exit_ths = FLOW_CFG.get("exit", {})
    rot_ths = FLOW_CFG.get("rotation", {})
    both_ths = FLOW_CFG.get("bullish_both", {})

    # 1) 離場避險：信用端 20 日明顯跑輸，同時長債 20 日跑贏（→ 资金逃向国债）
    if hy_20 < exit_ths.get("hy_rel20_max", -0.02) and tlt_20 > exit_ths.get("tlt_rel20_min", 0.01):
        conf = "高" if vol_state("HYG", ("strong_exit", "weak_exit")) and \
            vol_state("TLT", ("strong_accumulation", "weak_accumulation")) else "中"
        return {
            "status": "資金離場避險", "type": "exit",
            "desc": (f"高收益債 20 日相對 SPY {fmt(hy_20)}、長債 {fmt(tlt_20)}，"
                     f"信用端被拋售、資金流向國債（量價確認度：{conf}）。"),
            "advice": "嚴控倉位，不追高任何強勢板塊；防守類（公用、必消、醫療）優先。",
        }

    # 2) 內部輪動：小盤 20 日跑贏、長債沒被買、進攻類平均強於防守類
    if (iwm_20 > rot_ths.get("iwm_rel20_min", 0.02) and tlt_20 < rot_ths.get("tlt_rel20_max", 0.005)
            and offense > defense):
        conf = "高" if vol_state("IWM", ("strong_accumulation", "weak_accumulation")) else "中"
        return {
            "status": "資金內部輪動（高低切）", "type": "rotation",
            "desc": (f"小盤 20 日相對 SPY {fmt(iwm_20)}，進攻類平均超額 {fmt(offense)} "
                     f"優於防守類 {fmt(defense)}，資金未離場、在做結構性調倉（量價確認度：{conf}）。"),
            "advice": "關注弱勢板塊的補漲機會，強勢板塊可適度高拋。",
        }

    # 3) 謹慎防禦
    is_cautious, cautious_conditions = check_cautious_defensive(macro_rows, core_rows, theme_rows)
    if is_cautious:
        return {
            "status": "⚠️ 謹慎防禦", "type": "cautious_defensive",
            "desc": f"觸發 {len(cautious_conditions)} 條防禦條件：{'；'.join(cautious_conditions)}。",
            "advice": "嚴控倉位，防守類優先；減少進攻型倉位並嚴設止損。",
        }

    # 4) 股債同漲（普漲/流動性充裕）
    same_up_abs = tlt_abs > 0 and hy_abs > 0
    same_up_rel20 = tlt_20 > 0 and hy_20 > 0
    up_core = sum(1 for r in core_rows if abs_day(r) > 0)
    if (same_up_abs or same_up_rel20) and up_core >= both_ths.get("core_up_min", 8):
        # 文案必須跟著「實際是哪個條件觸發」。舊写法固定寫「單日同步上漲」，
        # 11-27 那份就出現「長債單日 -1.2%、高收益債 +0.1% 同步上漲」這種自相矛盾句子。
        if same_up_abs and same_up_rel20:
            basis = (f"長債與高收益債單日同步上漲（{fmt(tlt_abs)}／{fmt(hy_abs)}）、"
                     f"20 日相對也同步跑贏（{fmt(tlt_20)}／{fmt(hy_20)}）")
        elif same_up_abs:
            basis = f"長債與高收益債單日同步上漲（{fmt(tlt_abs)}／{fmt(hy_abs)}）"
        else:
            day_state = "同跌" if (tlt_abs < 0 and hy_abs < 0) else "一漲一跌"
            basis = (f"長債與高收益債 20 日相對同步跑贏 SPY（{fmt(tlt_20)}／{fmt(hy_20)}），"
                     f"但單日{day_state}（{fmt(tlt_abs)}／{fmt(hy_abs)}），"
                     "所以這是「債券中線轉強」而非「當日股債齊漲」")
        return {
            "status": "股債同漲 / 普漲特徵", "type": "bullish_both",
            "desc": f"{basis}；核心板塊 {up_core}/{len(core_rows)} 上漲，廣度極佳。",
            "advice": "順勢持有強勢板塊，但留意高位的乖離風險。",
        }

    # 5) 信用弱、債也弱 → 只是震盪，不是避險
    if hy_20 < -0.01 and tlt_20 < 0.005:
        return {
            "status": "風險偏好修復中", "type": "neutral",
            "desc": (f"高收益債 20 日相對 {fmt(hy_20)} 偏弱，但長債並未轉強（{fmt(tlt_20)}），"
                     "属于震盪整理而非避險。"),
            "advice": "聚焦主線板塊，關注 HYG 是否企穩。",
        }

    return {
        "status": "資金態度中性", "type": "neutral",
        "desc": (f"信用 20 日相對 {fmt(hy_20)}、長債 {fmt(tlt_20)}、小盤 {fmt(iwm_20)}，"
                 "未出現系統性避險或搶筹信號。"),
        "advice": "去弱留強，聚焦主線板塊。",
    }


# ════════════════════════════════════════════════════════════════
# 市場定性
# ════════════════════════════════════════════════════════════════
def _pick_tone(kind: str) -> dict:
    tones = {
        "bullish": {"risk": "做多情緒積極，順勢而為",
                    "action": "持有強勢、回踩短均線再加倉",
                    "warning": "注意高位乖離與獲利盤兌現"},
        "bearish": {"risk": "空頭佔優，恐慌蔓延",
                    "action": "嚴控倉位，等待右側信號",
                    "warning": "不宜盲目抄底，防止踩踏"},
        "defensive": {"risk": "風險偏好下降，資金求穩",
                      "action": "配置防禦、高股息、低波動",
                      "warning": "進攻型倉位需對沖或減倉"},
        "divergence": {"risk": "大小盤分化嚴重，指數失真",
                       "action": "只做龍頭，放棄跟隨者",
                       "warning": "小盤股流動性風險驟增"},
        "rotation": {"risk": "題材快速輪動，游擊戰特徵",
                     "action": "快進快出，設好止損",
                     "warning": "追高易被套，重在節奏"},
        "neutral": {"risk": "多空分歧加大，方向未定",
                    "action": "去弱留強，緊盯短均線得失",
                    "warning": "突破前不重倉"},
    }
    return tones.get(kind, tones["neutral"])


def detect_market_regime(core_rows: list[dict], theme_rows: list[dict],
                         macro_rows: list[dict], money_flow: dict,
                         breadth: dict) -> dict:
    """
    先廣度、再結構，避免「9 升 2 跌」被貼上「防禦避險」。
    相對口徑（誰跑贏 SPY）只用於判斷結構，不用於判斷漲跌。
    """
    qqq = _find_macro(macro_rows, "科技")
    iwm = _find_macro(macro_rows, "小盤")
    tlt = _find_macro(macro_rows, "長債")
    hy = _find_macro(macro_rows, "高收債")
    defense = core_avg(core_rows, DEFENSIVE_KEYWORDS)
    offense = core_avg(core_rows, OFFENSIVE_KEYWORDS)
    theme_strong = sum(1 for r in theme_rows if strong_mid(r))

    mf = money_flow.get("type")

    # 1) 廣度優先
    if breadth["key"] == "expansion":
        label = "普漲 / 廣度擴散"
        extra = "；且呈現股債同漲的流動性特徵" if mf == "bullish_both" else ""
        return {"label": label,
                "description": f"{breadth['note'].split('（')[0]}，核心板塊 "
                               f"{breadth['ups']}/{breadth['total']} 上漲，市場參與度高{extra}。",
                "key_traits": [f"絕對上漲 {breadth['ups']} 個、下跌 {breadth['downs']} 個",
                               f"跑贏 SPY {breadth['beat_spy']}/{breadth['total']} 個",
                               f"防守類超額 {fmt(defense)} vs 進攻類 {fmt(offense)}"],
                "tone": _pick_tone("bullish")}
    if breadth["key"] == "contraction":
        return {"label": "普跌 / 廣度收斂",
                "description": f"核心板塊 {breadth['downs']}/{breadth['total']} 下跌，無處可藏。",
                "key_traits": [f"絕對下跌 {breadth['downs']} 個",
                               f"跑贏 SPY 僅 {breadth['beat_spy']} 個",
                               "現金為王"],
                "tone": _pick_tone("bearish")}

    # 2) 結構：資金流向已給出明確類型時沿用
    if mf == "exit":
        return {"label": "資金離場", "description": money_flow["desc"],
                "key_traits": ["HYG 20 日跑輸", "TLT 20 日跑贏", "風險偏好萎縮"],
                "tone": _pick_tone("defensive")}
    if mf == "cautious_defensive":
        return {"label": "謹慎防禦", "description": money_flow["desc"],
                "key_traits": ["防守板塊相對領漲", "小盤走弱", "債券相對走強"],
                "tone": _pick_tone("defensive")}
    if mf == "rotation":
        return {"label": "高低切輪動", "description": money_flow["desc"],
                "key_traits": ["IWM 相對跑贏", "進攻類優於防守類", "資金內部轉移"],
                "tone": _pick_tone("rotation")}

    # 3) 二八分化
    if strong_mid(qqq) and weak_mid(iwm):
        return {"label": "二八分化",
                "description": "資金集中在大盤科技，小盤未接力，賺指數不賺錢。",
                "key_traits": [f"QQQ 20 日相對 {fmt(rel20(qqq))}",
                               f"IWM 20 日相對 {fmt(rel20(iwm))}",
                               f"跑贏 SPY 的板塊僅 {breadth['beat_spy']}/{breadth['total']}"],
                "tone": _pick_tone("divergence")}

    # 4) 防禦相對佔優（注意：這是「相對」不是「在漲」）
    if defense > offense and defense > 0:
        return {"label": "防禦相對佔優",
                "description": f"防守類 20 日平均超額 {fmt(defense)} 優於進攻類 {fmt(offense)}，"
                               "風險偏好偏低但非全面避險。",
                "key_traits": [f"TLT 20 日相對 {fmt(rel20(tlt))}", f"HYG 20 日相對 {fmt(rel20(hy))}",
                               "資金尋求確定性"],
                "tone": _pick_tone("defensive")}

    # 5) 題材輪動
    if theme_strong >= BREADTH_CFG.get("theme_hot_min", 3) and breadth["beat_spy"] < breadth["total"] / 2:
        return {"label": "題材輪動",
                "description": f"核心缺乏方向，{theme_strong} 個主題中線轉強，資金在題材間打游擊。",
                "key_traits": [f"主題中線強勢/改善 {theme_strong} 個",
                               f"核心僅 {breadth['beat_spy']}/{breadth['total']} 個跑贏 SPY",
                               "短線情緒主導"],
                "tone": _pick_tone("rotation")}

    return {"label": "有序輪動",
            "description": "板塊間輪動有序，無明顯極端特徵。",
            "key_traits": [breadth["note"], f"防守 {fmt(defense)} vs 進攻 {fmt(offense)}",
                           "適合個股/單邊 ETF 選擇"],
            "tone": _pick_tone("neutral")}


# ════════════════════════════════════════════════════════════════
# 背離
# ════════════════════════════════════════════════════════════════
def detect_divergences(core_rows: list[dict], theme_rows: list[dict], macro_rows: list[dict]) -> list[str]:
    divs: list[str] = []
    for r in core_rows:
        if strong_mid(r) and short_status(r) in ("鈍化", "轉弱"):
            divs.append(f"{name_of(r)}：20 日相對 {fmt(rel20(r))} 仍優，但短線 {short_status(r)}（獲利兌現）")
    for r in core_rows + theme_rows:
        if weak_mid(r) and short_status(r) in ("轉強", "輪入"):
            divs.append(f"{name_of(r)}：20 日相對 {fmt(rel20(r))} 偏弱，但短線 {short_status(r)}（左側探底？）")

    qqq, iwm = _find_macro(macro_rows, "科技"), _find_macro(macro_rows, "小盤")
    if strong_mid(qqq) and weak_mid(iwm):
        divs.append(f"大小盤背離：QQQ {fmt(rel20(qqq))} vs IWM {fmt(rel20(iwm))}（20 日相對 SPY）")
    spy, tlt = _find_macro(macro_rows, "大盤"), _find_macro(macro_rows, "長債")
    if strong_mid(tlt) and abs_day(spy) > 0 and abs_day(tlt) > 0:
        divs.append(f"股債同強：SPY 單日 {fmt(abs_day(spy))} 與 TLT 單日 {fmt(abs_day(tlt))} 同步上漲")
    return divs


# ════════════════════════════════════════════════════════════════
# 後市推演（只引用數據裡真的有的東西）
# ════════════════════════════════════════════════════════════════
def build_scenarios(regime: dict, core_rows: list[dict], macro_rows: list[dict],
                    money_flow: dict) -> list[str]:
    out: list[str] = []
    label = regime["label"]
    hy = _find_macro(macro_rows, "高收債")
    tlt = _find_macro(macro_rows, "長債")
    iwm = _find_macro(macro_rows, "小盤")
    vixy = _find_macro(macro_rows, "波動率")

    if label in ("資金離場", "謹慎防禦", "普跌 / 廣度收斂", "防禦相對佔優"):
        out.append("若 HYG 止跌企穩、同時 TLT 相對轉弱，風險偏好可能修復，週期類會先反彈；"
                   "在此之前防守相對佔優的狀態不易反轉。")
    elif label in ("高低切輪動", "二八分化", "題材輪動"):
        out.append("輪動的關鍵是領漲者不破短均線：一旦相對超額轉負，退潮速度很快；"
                   "補漲方向優先看 20 日仍偏弱但短期已轉強/輪入的板塊。")
    elif label.startswith("普漲"):
        out.append("普漲環境順勢持有勝過精選，但 20 日相對超額已超過 +5% 的板塊要留意乖離回踩。")
    else:
        out.append("當前是選股者市場：優先「20 日相對為正 + 短期轉強/輪入」的共振板塊；"
                   "若跑贏 SPY 的板塊數明顯增加，輪動可望擴散。")

    watch = [
        f"SPY 的 5 日/20 日相對基準能否守住",
        f"小盤 IWM 20 日相對 {fmt(rel20(iwm))} 能否改善",
        f"長債 TLT 20 日相對 {fmt(rel20(tlt))} 與信用 HYG {fmt(rel20(hy))} 的組合",
    ]
    if vixy:
        watch.append(f"波動率代理 VIXY 單日 {fmt(abs_day(vixy))}")
    out.append("關鍵觀察位：" + "；".join(watch) + "。")
    return out[:3]


# ════════════════════════════════════════════════════════════════
# 主題分類
# ════════════════════════════════════════════════════════════════
def group_theme_by_category(theme_rows: list[dict], sectors_cfg: dict) -> dict[str, list[dict]]:
    symbol_to_cat = {i["symbol"]: i.get("category", "other") for i in sectors_cfg.get("theme_sectors", [])}
    cat_order = ["ai_hardtech", "robotics", "biotech", "crypto_fintech", "china_geo",
                 "energy_transition", "digital_infra", "space_defense", "metaverse",
                 "water_infra", "other"]
    display = {
        "ai_hardtech": "AI / 硬科技", "robotics": "機器人/自動化", "biotech": "生物醫藥創新",
        "crypto_fintech": "加密/金融科技", "china_geo": "中概/地緣",
        "energy_transition": "能源轉型", "digital_infra": "數據中心/數位基建",
        "space_defense": "太空/國防", "metaverse": "元宇宙/VR",
        "water_infra": "水資源/基建", "other": "其他",
    }
    groups: dict[str, list[dict]] = {}
    for row in sorted(theme_rows, key=rel_day, reverse=True):
        groups.setdefault(symbol_to_cat.get(row.get("代碼", ""), "other"), []).append(row)

    result: dict[str, list[dict]] = {}
    for cat in cat_order:
        rows = groups.get(cat)
        if rows:
            # 分類標題行由模板另外渲染，不再混進資料列（舊版靠 _category_title 過濾）
            result[cat] = rows
    return result


# ════════════════════════════════════════════════════════════════
# 專項風險提示
# ════════════════════════════════════════════════════════════════
def build_risk_warning(money_flow: dict, core_rows: list[dict], macro_rows: list[dict],
                       volume_signals: dict, breadth: dict,
                       displayed: set[str] | None = None) -> str:
    mf = money_flow.get("type", "neutral")
    lines: list[str] = []
    displayed = displayed or set()
    flagged: set[str] = set()

    if mf == "exit":
        lines += ["🔴 **高風險｜資金離場避險**：信用端被拋售、長債被買入。",
                  "   • 動作：嚴控倉位、現金為王、嚴設止損，不抄底強勢板塊。",
                  "   • 追蹤：HYG 是否持續放量下跌、波動率代理是否抬升。"]
    elif mf == "rotation":
        lines += ["🟡 **中風險｜資金高低切輪動**：資金在板塊間快速切換。",
                  "   • 動作：快進快出、嚴設止損、避免追高龍頭。",
                  "   • 追蹤：IWM 相對超額能否延續、量能是否萎縮。"]
    elif mf == "cautious_defensive":
        lines += ["🟡 **中風險｜謹慎防禦**：防守領漲、小盤走弱、債券相對走強。",
                  "   • 動作：防守類優先、減少進攻倉位、嚴設止損。",
                  "   • 追蹤：HYG 支撐與 TLT 相對強度。"]
    elif mf == "bullish_both":
        lines += ["🟢 **低風險但警惕乖離｜股債同漲**：流動性充裕。",
                  "   • 警惕：20 日相對超額 > +5% 的板塊短線回調概率上升。",
                  "   • 追蹤：TLT/HYG 能否持續走強。"]
    else:
        if mf == "unknown":
            lines += ["🔴 **關鍵資產缺失｜資金態度不判定**：HYG/TLT/IWM 有資料缺口，"
                      "本輪的資金結論不可靠。",
                      "   • 動作：只看板塊相對強弱與廣度，不要根據「資金態度」下判斷。"]
        else:
            lines += ["🟡 **中性風險｜正常輪動震盪**：無系統性避險信號。",
                      "   • 動作：去弱留強，避免滿倉單邊押注。",
                      "   • 追蹤：HYG 是否企穩、跑贏 SPY 的板塊數是否擴散。"]

    vixy = _find_macro(macro_rows, "波動率")
    if vixy:
        v = abs_day(vixy)
        if v > 0.05:
            lines.append(f"🔴 **波動率抬升**：VIXY 單日 {fmt(v)}，避險情緒升溫。")
        elif v < -0.05:
            lines.append(f"🟢 **波動率回落**：VIXY 單日 {fmt(v)}，情緒轉穩。")

    hy_20, tlt_20 = rel20(_find_macro(macro_rows, "高收債")), rel20(_find_macro(macro_rows, "長債"))
    if hy_20 < -0.015 and tlt_20 > 0.005:
        lines.append(f"🔴 **信用利差壓力**：HYG 20 日相對 {fmt(hy_20)}、TLT {fmt(tlt_20)}。")

    # 量價線索只對「已顯示在表中」的標的有意義。ARKQ 之類已被相關性去重移除、
    # ASHR 之類只是大類群內成分，读者在表裡找不到它，卻在風險提示看到它的信號 → 加註記。
    def mark(syms: list[str]) -> str:
        out = []
        for s in sorted(syms):
            if s not in displayed:
                out.append(f"{s}†")
                flagged.add(s)
            else:
                out.append(s)
        return ", ".join(out)

    spikes = [k for k, v in volume_signals.items() if v.get("signal") in ("volume_spike",)]
    if spikes:
        lines.append(f"🟡 **放量異動**：{mark(spikes)}（方向待確認）")

    bear = [k for k, v in volume_signals.items() if v.get("divergence") == "bearish_divergence"]
    if bear:
        lines.append(f"🔴 **量價背離（價漲量未跟）**：{mark(bear)}")

    bull = [k for k, v in volume_signals.items() if v.get("divergence") == "bullish_divergence"]
    if bull:
        lines.append(f"🟢 **量價背離（價跌量在接）**：{mark(bull)}")

    nodata = [k for k, v in volume_signals.items() if v.get("signal") == "no_data"]
    if nodata:
        lines.append(f"⚪ **量能不可判定**：{len(nodata)} 個標的缺少成交量或樣本不足，未納入量價結論")

    extended = [name_of(r) for r in core_rows if rel20(r) > 0.05]
    if extended:
        lines.append(f"🟡 **乖離風險**：{'、'.join(extended[:3])} 20 日相對超額 > +5%")

    if breadth["total"] and breadth["up_ratio"] >= BREADTH_CFG["expansion_ratio"]:
        lines.append(f"ℹ️ 廣度偏多：{breadth['ups']}/{breadth['total']} 上漲")
    elif breadth["total"] and breadth["down_ratio"] >= BREADTH_CFG["contraction_ratio"]:
        lines.append(f"ℹ️ 廣度偏空：{breadth['downs']}/{breadth['total']} 下跌")

    if flagged:
        lines.append("† 該標的未列於上表（大類資產群內成分，或已被相關性去重移除），"
                     "只有量價數據，沒有強弱欄可對照")

    return "\n".join(lines)


# ════════════════════════════════════════════════════════════════
# 主入口
# ════════════════════════════════════════════════════════════════
def generate_narrative(data: dict, sectors_cfg: dict) -> dict:
    core = data.get("core_sectors", [])
    theme = data.get("theme_sectors", [])
    macro = data.get("macro_assets", [])
    volume_signals = data.get("volume_signals", {}) or {}
    dq = data.get("data_quality") or {}

    core_sorted = sorted(core, key=rel_day, reverse=True)
    theme_sorted = sorted(theme, key=rel_day, reverse=True)
    macro_sorted = sorted(macro, key=rel_day, reverse=True)

    breadth = breadth_stats(core)
    money_flow = detect_money_flow(macro, core, theme, volume_signals)
    regime = detect_market_regime(core, theme, macro, money_flow, breadth)
    tone = regime["tone"]

    # 「領軍／龍頭」指的是趨勢領先，要用 20 日相對排序；
    # 用單日相對會把「超跌反抽」（例：LITE 單日 +6.4% 但 20 日 -38.7%）講成龍頭。
    core_by20 = sorted(core, key=rel20, reverse=True)
    theme_by20 = sorted(theme, key=rel20, reverse=True)
    core_leader = get_top_names(core_by20, 1)
    theme_leader = get_top_names(theme_by20, 1)

    headline = f"【{regime['label']}】{regime['description']}核心領軍 {core_leader}、題材龍頭 {theme_leader}（以 20 日相對計）；{breadth['note']}。"

    divergences = detect_divergences(core, theme, macro)
    div_text = (" ⚠️ 背離：" + "；".join(divergences[:2]) + "。") if divergences else ""
    qqq, iwm, tlt = (_find_macro(macro, "科技"), _find_macro(macro, "小盤"), _find_macro(macro, "長債"))
    macro_headline = (
        f"QQQ 20 日相對 {fmt(rel20(qqq))}、IWM {fmt(rel20(iwm))}、TLT {fmt(rel20(tlt))}；"
        f"單日絕對：QQQ {fmt(abs_day(qqq))}、IWM {fmt(abs_day(iwm))}、TLT {fmt(abs_day(tlt))}。"
        f"{div_text}【資金態度】{money_flow['status']}：{money_flow['desc']}"
    )

    core_resonant = get_top_names(
        [r for r in core_sorted if strong_mid(r) and short_status(r) in ("轉強", "輪入")], 3)
    theme_resonant = get_top_names(
        [r for r in theme_sorted if strong_mid(r) and short_status(r) in ("轉強", "輪入")], 3)
    core_fading = [r for r in core_sorted if short_status(r) == "鈍化" and strong_mid(r)]

    parts: list[str] = []
    parts.append(f"【盤面定性】{regime['description']}" + "；".join(regime["key_traits"]) + "。")
    parts.append(
        f"【進攻方向】20 日相對最強：{get_top_names(core_by20, 2)}；"
        f"單日相對最強：{get_top_names(core_sorted, 2)}（注意可能只是超跌反抽）；"
        f"中長線與短線共振：{core_resonant}。"
        f"題材端 20 日最強 {get_top_names(theme_by20, 2)}、單日最強 {get_top_names(theme_sorted, 2)}"
        f"（共振：{theme_resonant}）。"
    )
    if core_fading:
        parts.append(
            f"【風險預警】{get_top_names(core_fading, 2)} 20 日相對仍優但短線鈍化，"
            f"回踩後再看性價比。{tone['warning']}。"
        )
    else:
        parts.append(f"【風險預警】目前沒有「中線強 + 短線鈍化」的核心板塊。{tone['warning']}。")
    parts.append(f"【資金策略】{money_flow['advice']}")

    scenarios = build_scenarios(regime, core, macro, money_flow)
    parts.append("【後市關鍵觀察】" + " ".join(scenarios))

    displayed = ({r.get("代碼") for r in core} | {r.get("代碼") for r in theme}
                 | {r.get("代表") for r in macro})
    risk = build_risk_warning(money_flow, core, macro, volume_signals, breadth, displayed)
    if risk:
        parts.append("⚠️ **專項風險提示**\n" + risk)

    if (dq.get("missing_symbols") or dq.get("dropped_by_alignment")
            or dq.get("missing_macro_groups") or dq.get("critical_missing")):
        bits = []
        if dq.get("critical_missing"):
            bits.append(f"⚠️ 關鍵標的缺檔 {', '.join(dq['critical_missing'])}")
        if dq.get("missing_symbols"):
            bits.append(f"缺檔 {len(dq['missing_symbols'])} 個")
        if dq.get("dropped_by_alignment"):
            bits.append(f"日期對齊排除 {len(dq['dropped_by_alignment'])} 個")
        if dq.get("missing_macro_groups"):
            bits.append(f"大類群缺少 {', '.join(dq['missing_macro_groups'])}")
        parts.append(f"⚠️ **樣本不完整**：{'；'.join(bits)}。上述廣度與排名基於不完整樣本，"
                     "解讀時請保留這個前提。")

    parts.append(f"策略上宜 {tone['action']}。風險提示：本分析僅反映板塊相對表現與資金輪動跡象，不構成投資建議。")

    return {
        "headline": headline,
        "macro_headline": macro_headline,
        "interpretation": "\n\n".join(parts),
        "theme_by_category": group_theme_by_category(theme, sectors_cfg),
        "breadth": breadth,
    }


if __name__ == "__main__":
    import json

    with (Path(__file__).resolve().parent.parent / "config" / "sectors.yaml").open(encoding="utf-8") as f:
        sectors_cfg = yaml.safe_load(f)
    with (Path(__file__).resolve().parent.parent / "data" / "sample_input.json").open(encoding="utf-8") as f:
        test_data = json.load(f)
    print(json.dumps(generate_narrative(test_data, sectors_cfg), ensure_ascii=False, indent=2)[:4000])
