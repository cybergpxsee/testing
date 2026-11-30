#!/usr/bin/env python3
"""AI 第二意見必須是「只有結論」的短段落：長度由 condense 硬性守住。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from ai_analysis import condense_ai_content, merge_ai_section  # noqa: E402

VERBOSE = """
AI 獨立分析總結
- 市場定性：呈現**二八分化兼具題材輪動**特徵。核心板塊 11 檔中有 8 檔絕對漲幅為正（XLV、XLU、XLP、XLE、XLI、XLF、XLB、XLRE），
  但相對超額僅 4 檔領先，顯示資金高度集中於特定族群，指數反彈失真風險仍在。
- 資金態度：屬**內部輪動、風險偏好邊際升溫**。VIXY 當日相對大幅回落 -9.4%、絕對 -7.8%，
  同期 HYG 相對 -1.5% 但 20 日相對 +4.1%，表示避險需求退潮、信用端仍受支撐。
- 強弱結構：最強為**光通 LITE（當日相對 +6.4%、絕對 +8.0%）與存儲 MU（+6.0%/+7.6%）**，
  但兩者 20 日相對深跌 -38.7%/-25.4%，屬超跌反抽而非趨勢逆轉。
- 關鍵觀察位：通訊 XLC（20 日相對 +11.5%、OBV +4.4 倍）、非必消 XLY（20 日 +8.6%、看跌背離）。
- 風險提示：大盤 SPY 與 QQQ 當日雖漲但 OBV 分別 -8.56、-6.25 倍日均量，指數層面屬量價背離。
"""


def test_condensed_is_short_and_line_limited():
    out = condense_ai_content(VERBOSE)
    lines = [l for l in out.split("\n") if l.strip()]
    assert len(lines) <= 4, f"應該最多 4 行，实际 {len(lines)}"
    assert len(out) <= 260, f"總長應 ≤260，实际 {len(out)}"
    assert all(len(l) <= 65 for l in lines), [len(l) for l in lines]
    assert all(l.startswith("- ") for l in lines)


def test_wrapped_sub_bullets_are_merged_not_duplicated():
    out = condense_ai_content(VERBOSE)
    # 原文把同一點拆成兩行；压缩後不應出現沒有標籤的孤行
    labels = [l for l in out.split("\n") if l.strip()]
    assert sum(1 for l in labels if not any(k in l for k in ("市場定性", "資金態度", "強弱", "觀察"))) == 0


def test_merge_inserts_before_asset_table():
    base = "標題\n\n🧭 總結\nxxx\n\n🪙 大類資產\n```text\nSPY\n```"
    merged = merge_ai_section(base, VERBOSE)
    assert "🤖 AI 獨立分析（第二意見）" in merged
    assert merged.index("🤖") < merged.index("🪙 大類資產")
    ai_block = [s for s in merged.split("\n\n") if s.startswith("🤖")][0]
    assert len(ai_block) < 300, f"AI 段落太長：{len(ai_block)}"


def test_configurable_limits():
    out = condense_ai_content(VERBOSE, max_lines=2, max_line_chars=30, max_total_chars=90)
    lines = [l for l in out.split("\n") if l.strip()]
    assert len(lines) <= 2 and len(out) <= 90
