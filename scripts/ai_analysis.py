#!/usr/bin/env python3
"""
US Sector Rotation - AI Independent Analysis（NVIDIA NIM，OpenAI 相容介面）
基於 live_input.json 的純數據做獨立分析，作為規則引擎的「第二意見」。

設計原則：AI 是增強而非必需，任何失敗都不得中斷工作流
（未設金鑰 / 沒裝 openai / 連線失敗 / 401/402/403 / 限流 / 數據檔壞掉 →
 原樣輸出基礎簡報，exit code 0）。

【本版修正】
1. 送給模型的數據現在含 5日/20日 的「數字」而不只是狀態詞，
   也含 data_quality（缺哪些標的）→ 第二意見不會建立在缺檔的樣本上而不自知。
2. 明確列出「數據裡沒有的東西」（均線、大盤絕對漲跌、美債殖利率、VIX 現值、新聞事件），
   並對模型輸出做離線檢查：引用了這些未提供指標的行會被過濾掉並在 stderr 記錄。
   舊版只靠 prompt 裡一句「不得編造」，實際輸出還是寫了「SPY 5/20 日均線」「殖利率下行」。
3. max_tokens 16384 → 8192：300–500 字的輸出加 thinking 用不到 16k，
   舊設定在 timeout=180s × 2 次的結構下最壞會吃掉約 6 分鐘。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
DEFAULT_BASE_URL = "https://integrate.api.nvidia.com/v1"

ANCHOR_PREFIX = "🪙 大類資產"
SECTION_HEADER = "🤖 AI 獨立分析（第二意見）"

# 送給模型前必須剝離的規則引擎結論欄位（保持「獨立」第二意見）
RULE_CONCLUSION_KEYS = ("headline", "macro_headline", "interpretation")

STATUS_WORDS = "強勢/改善/中性/偏弱/弱勢/鈍化/轉強/輪入/轉弱/整理"

# 數據中不存在的概念：模型若引用，該行會被過濾（並記錄）
UNSUPPORTED_PATTERNS = [
    r"均線", r"移動平均", r"\bMA\d+\b", r"殖利率", r"收益率\s*\d", r"\b4\.2%?\b",
    r"VIX\s*[=≈]? *[0-9]", r"支撐位?\s*[0-9]", r"壓力位?\s*[0-9]",
]


def _row_line(r: dict, cols: list[str]) -> str:
    return " ".join(str(r.get(c, "")).strip() for c in cols)


def build_data_view(data: dict) -> str:
    """構造純數據視圖：剝離規則引擎結論與 _ 開頭的內部欄位。"""
    lines: list[str] = []
    dq = data.get("data_quality") or {}
    lines.append(f"報告日期：{data.get('report_date', '')}")
    lines.append(f"數據來源：{data.get('data_source', '')}")
    lines.append("欄位口徑：漲幅=相對 SPY 的單日超額報酬(%)；絕對=該標的本身單日漲跌(%)；"
                 "5日/20日=相對 SPY 的超額報酬(%)；短期/中期=狀態詞（"
                 f"{STATUS_WORDS}）；動作=規則引擎給的觀察標籤，可直接忽略。")
    if dq:
        bits = []
        if dq.get("missing_symbols"):
            bits.append(f"本次缺檔（無數據、未列入下表）：{', '.join(dq['missing_symbols'])}")
        if dq.get("dropped_by_alignment"):
            bits.append(f"因最後交易日不一致被排除：{', '.join(dq['dropped_by_alignment'])}")
        if dq.get("dropped_by_correlation"):
            bits.append(f"因相關性去重被移除：{', '.join(dq['dropped_by_correlation'])}")
        if bits:
            lines.append("樣本限制：" + "；".join(bits))
    lines.append("")

    def table(title: str, rows: list[dict], cols: list[str]) -> None:
        lines.append(f"【{title}】（{' '.join(cols)}）")
        for r in rows:
            lines.append(_row_line(r, cols))
        lines.append("")

    table("大類資產", data.get("macro_assets", []),
          ["資產", "代表", "漲幅", "絕對", "5日", "20日", "短期", "中期"])
    table("核心板塊", data.get("core_sectors", []),
          ["板塊", "代碼", "漲幅", "絕對", "5日", "20日", "短期", "中期"])
    table("主題板塊", data.get("theme_sectors", []),
          ["主題", "代碼", "漲幅", "絕對", "5日", "20日", "短期", "中期"])

    streaks = data.get("streaks", [])
    if streaks:
        lines.append("【連續性】（連續跑贏 SPY 的天數，不是連續上漲）")
        for r in streaks:
            lines.append(f"{r.get('板塊', '')} {r.get('連續上漲天數', '')}天")
        lines.append("")

    volume_signals = data.get("volume_signals", {})
    if volume_signals:
        lines.append("【量價信號】（price_trend_pct=20日價格變動%；"
                     "obv_delta_vs_avgvol=20日OBV淨變動÷日均量，正值=期間淨吸籌、"
                     "負值=淨派發，單位是「幾天的量」；volume_spike_ratio=当日量÷前20日均量）")
        for sym, s in volume_signals.items():
            if s.get("signal") == "no_data":
                lines.append(f"{sym}：量能資料不足，不判定")
                continue
            lines.append(
                f"{sym}：價 {s.get('price_trend_pct', '')}%，"
                f"OBV {s.get('obv_delta_vs_avgvol', '')} 倍日均量，"
                f"放量 {s.get('volume_spike_ratio', '')} 倍，"
                f"{s.get('divergence', 'none')}｜{s.get('signal_label', '')}"
            )
        lines.append("")

    return "\n".join(lines).strip()


def build_prompt(data_view: str, lang: str = "zh-Hant") -> str:
    lang_instruction = {"zh-Hans": "使用簡體中文"}.get(lang, "使用繁體中文")
    return (
        "你是一名獨立的美股板塊輪動分析師。以下是今日的原始行情與量價數據"
        "（純數據，不含任何既有分析結論）：\n"
        "\n---數據開始---\n"
        f"{data_view}\n"
        "---數據結束---\n"
        "\n請給出**只有結論**的獨立第二意見。下面的表格數據使用者自己會看，"
        "所以不要復述、不要羅列代碼與數字。\n"
        "\n輸出格式硬性要求：\n"
        f"1. {lang_instruction}，語氣客觀；\n"
        "2. **剛好 4 行**，每行以「- 」開頭，依序是：\n"
        "   - 市場定性：用一個詞定性（普漲/普跌/二八分化/防禦相對佔優/題材輪動/有序輪動）＋一句判斷依據；\n"
        "   - 資金態度：離場 / 內部輪動 / 風險偏好升溫 / 中性，＋一句依據；\n"
        "   - 強弱結論：一句話講清誰在領漲、誰在落後（最多提 2 個代碼）；\n"
        "   - 風險與觀察：一句話指出最需要盯的一件事。\n"
        "3. **每行不超過 40 個字**；全部加起來不超過 180 個字；不加小標題、不加第二段、不用巢狀條列。\n"
        "4. 一行裡最多出現 1 個數字（要嘛不寫數字，要嘛只寫最關鍵的那一個），"
        "不得連續列舉多個代碼或百分比；不要把表格內容換句話說。\n"
        "5. 硬性限制：這份數據「沒有」均線/移動平均、大盤絕對點位、美債殖利率數值、"
        "VIX 現值、任何新聞或政策事件，因此不得提及；也不得給出買賣建議、止損百分比或目標價。\n"
        "6. 若某標的出現在缺檔清單中，不得推論它的表現。\n"
        "7. 結論允許與規則引擎不同（這是獨立第二意見）。"
    )


BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)、])\s*")
LABEL_RE = re.compile(r"^\s*(市場定性|資金態度|強弱結構|強弱結論|關鍵觀察位|風險提示|風險與觀察)\s*[:：]\s*")


def condense_ai_content(content: str, *, max_lines: int = 4,
                        max_line_chars: int = 60, max_total_chars: int = 260) -> str:
    """
    只留結論：去掉多餘空行、合併被模型拆開的子條列，
    每行截到 max_line_chars（優先在句讀處斷），總長超過 max_total_chars 就丟棄多出来的行。
    """
    raw = [ln.strip() for ln in content.split("\n") if ln.strip()]
    merged: list[tuple[str, str]] = []
    for ln in raw:
        had_bullet = bool(BULLET_RE.match(ln))
        body = BULLET_RE.sub("", ln)
        label = LABEL_RE.match(body)
        tag = label.group(1) if label else ""
        text = body[label.end():] if label else body
        if not text:
            continue
        if not had_bullet and not tag and not merged:
            # 模型自帶的標題行（「AI 獨立分析總結」之類）→ 丟掉，指令會統一插標題
            continue
        if merged and not tag:
            # 模型把同一點拆成好幾行 → 併回上一行，避免條列爆炸
            prev_tag, prev_text = merged[-1]
            merged[-1] = (prev_tag, f"{prev_text}，{text}")
            continue
        merged.append((tag, text))

    lines: list[str] = []
    used = 0
    overflow = 0
    for item in merged:
        tag, text = item
        text = re.sub(r"\s+", " ", text).strip("。.，,；; ")
        text = re.sub(r"[，,]{2,}", "，", text).strip("。.，,；; ")
        text = text.replace("**", "").replace("__", "").strip("。.，,；; ")
        # 括號內如果列了兩個以上項目，就是「羅列」而不是「結論」→ 整段括號拿掉
        text = re.sub(r"[（(][^（()）]*[、,][^（()）]*[、,][^（()）]*[）)]", "", text).strip("。.，,；; ")
        # 截斷要算進「- 標籤：」的長度，否則整行仍會超過手機寬度
        room = max_line_chars - (len(tag) + 3 if tag else 2)
        if room < 12:
            room = max_line_chars
        if len(text) > room:
            cut = max((text.rfind(c, 0, room + 1) for c in "，、；。"), default=-1)
            text = (text[:cut] if cut >= 16 else text[:room]).rstrip("，、； ")
            # 截斷後若留下沒閉合的括號，把括號那段一起去掉，避免「（當日相對 +6.4%…」這種半截
            open_idx = max(text.rfind("（"), text.rfind("("))
            close_idx = max(text.rfind("）"), text.rfind(")"))
            if open_idx > close_idx:
                text = text[:open_idx].rstrip("，、； ")
            text += "…"
        line = f"- {tag}：{text}" if tag else f"- {text}"
        if len(lines) >= max_lines or used + len(line) > max_total_chars:
            overflow += 1
            continue
        lines.append(line)
        used += len(line)
    if overflow:
        print(f"[WARN] AI 結論過長，已丢棄多出的 {overflow} 行（上限 {max_lines} 行／{max_total_chars} 字）",
              file=sys.stderr)
    return "\n".join(lines).strip()


def filter_unsupported(content: str) -> str:
    """過濾掉引用了未提供指標的行，避免第二意見摻入無法驗證的內容。"""
    kept, dropped = [], []
    for line in content.split("\n"):
        if any(re.search(p, line) for p in UNSUPPORTED_PATTERNS):
            dropped.append(line.strip())
        else:
            kept.append(line)
    if dropped:
        print(f"[WARN] 過濾掉 {len(dropped)} 行引用了數據中沒有的指標："
              + " / ".join(dropped)[:300], file=sys.stderr)
    return "\n".join(kept).strip()


def clean_ai_content(content: str) -> str:
    lines = content.strip().split("\n")
    if lines and any(k in lines[0] for k in (
        "AI 輔助分析總結", "AI 辅助分析总结", "AI 獨立分析", "AI 独立分析",
    )):
        lines = lines[1:]
    lines = [ln.replace("\ufffd", "").replace("\ufe0f", "").strip() for ln in lines]
    return "\n".join(lines).strip()


def merge_ai_section(base_text: str, ai_content: str, *, max_lines: int = 4,
                     max_line_chars: int = 60, max_total_chars: int = 260) -> str:
    cleaned = condense_ai_content(
        filter_unsupported(clean_ai_content(ai_content)),
        max_lines=max_lines, max_line_chars=max_line_chars, max_total_chars=max_total_chars,
    )
    if len(cleaned) < 40:
        raise RuntimeError("AI content too short after condensing")
    section = f"{SECTION_HEADER}：\n{cleaned}"
    sections = [s.strip("\n") for s in base_text.split("\n\n")]
    for i, s in enumerate(sections):
        if s.startswith(ANCHOR_PREFIX):
            sections.insert(i, section)
            return "\n\n".join(sections)
    return base_text.rstrip("\n") + "\n\n" + section + "\n"


def fallback_write(out_path: Path, brief_bytes: bytes, reason: str) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(brief_bytes)
    print(f"[FALLBACK] {reason} → 輸出保留原簡報：{out_path}", file=sys.stderr)


def call_nemotron(prompt: str, api_key: str, model: str, base_url: str,
                  timeout: int, max_tokens: int) -> str:
    from openai import OpenAI

    client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout)
    stream = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        temperature=1,
        top_p=0.95,
        max_tokens=max_tokens,
        extra_body={"chat_template_kwargs": {"enable_thinking": True}},
        stream=True,
    )
    parts: list[str] = []
    for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if delta is None:
            continue
        content = getattr(delta, "content", None)
        if content is not None:
            parts.append(content)
    content = "".join(parts).strip()
    if not content:
        raise RuntimeError("Model returned empty content (only reasoning or no output)")
    return content


def main() -> None:
    ap = argparse.ArgumentParser(
        description="AI 獨立分析：基於原始數據生成第二意見並插入簡報（任何失敗都保留原簡報）"
    )
    ap.add_argument("--data", required=True)
    ap.add_argument("--brief", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--model", default=os.environ.get("NVIDIA_MODEL", DEFAULT_MODEL))
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL)
    ap.add_argument("--lang", choices=["zh-Hant", "zh-Hans"], default="zh-Hant")
    ap.add_argument("--timeout", type=int, default=90)
    ap.add_argument("--max-tokens", type=int, default=4096)
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--max-lines", type=int, default=int(os.environ.get("AI_MAX_LINES", 4)),
                    help="AI 段落最多幾行結論（預設 4）")
    ap.add_argument("--max-line-chars", type=int, default=int(os.environ.get("AI_MAX_LINE_CHARS", 60)),
                    help="每行最多字元（預設 60）")
    ap.add_argument("--max-total-chars", type=int,
                    default=int(os.environ.get("AI_MAX_TOTAL_CHARS", 260)),
                    help="整段最多字元（預設 260，約 6 行以內的手機篇幅）")
    args = ap.parse_args()

    out_path = Path(args.output)
    try:
        brief_bytes = Path(args.brief).read_bytes()
    except Exception as e:  # noqa: BLE001
        fallback_write(out_path, b"", f"讀取基礎簡報失敗：{e}")
        return
    brief_text = brief_bytes.decode("utf-8")

    api_key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not api_key:
        fallback_write(out_path, brief_bytes, "未設定環境變數 NVIDIA_API_KEY")
        return
    try:
        import openai  # noqa: F401
    except ImportError:
        fallback_write(out_path, brief_bytes, "未安裝 openai 套件")
        return

    try:
        data = json.loads(Path(args.data).read_bytes().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        fallback_write(out_path, brief_bytes, f"讀取數據檔失敗：{e}")
        return

    # 只送純數據：結論欄位與 _ 開頭的內部欄位都不在 build_data_view 的選欄清單裡
    for key in RULE_CONCLUSION_KEYS:
        data.pop(key, None)

    data_view = build_data_view(data)
    if not data_view:
        fallback_write(out_path, brief_bytes, "數據視圖為空")
        return

    prompt = build_prompt(data_view, args.lang)
    last_err: Exception | None = None
    for attempt in range(max(1, args.retries)):
        try:
            ai_content = call_nemotron(prompt, api_key, args.model, args.base_url,
                                       args.timeout, args.max_tokens)
            merged = merge_ai_section(
                brief_text, ai_content,
                max_lines=args.max_lines,
                max_line_chars=args.max_line_chars,
                max_total_chars=args.max_total_chars,
            )
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(merged, encoding="utf-8")
            print(f"[OK] AI 獨立分析已生成並寫入 {out_path}")
            return
        except Exception as e:  # noqa: BLE001
            last_err = e
            status = getattr(e, "status_code", None) or getattr(e, "status", None)
            if status in (401, 402, 403, 404) or attempt >= args.retries - 1:
                break
            print(f"[WARN] AI 呼叫失敗（{e}），3 秒後重試...", file=sys.stderr)
            time.sleep(3)

    fallback_write(out_path, brief_bytes, f"AI 呼叫失敗：{last_err}")


if __name__ == "__main__":
    main()
