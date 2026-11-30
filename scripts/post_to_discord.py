#!/usr/bin/env python3
"""
US Sector Rotation - Discord Webhook Sender

Discord 的三層限制（缺一個就是 HTTP 400 Invalid Form Body）：
  · 單則訊息所有 embed 的字元總和 ≤ 6000（不是每個 embed 6000！）
  · 單個 embed：title ≤ 256、description ≤ 4096
  · 單則訊息 embed 數 ≤ 10、content ≤ 2000
旧版只控了「每個 embed ≤ 6000」與「最多 10 個 embed」，
結果是：超過 10 個 embed 的內容被靜默丟掉（簡報後半身不見）。
本版改成「按字元預算分批、批次滿了就換一則訊息」，內容永不丟失，
也不會踩到 6000 總量上限。

除錯友善設計：
  · --dry-run：只組 payload 並印出每則訊息的 embed 數與字元數，不發送
  · 4xx 時把 Discord 回傳的 error body 原樣打到 log（含 ::error:: 標記）
  · embed 失敗自動退回 plain，再失敗退回 file 附件
  · 摘要寫進 $GITHUB_STEP_SUMMARY（如果這個環境變數存在）

用法：
  python3 scripts/post_to_discord.py --file output/brief-final.txt --mode embed
  python3 scripts/post_to_discord.py --file output/brief-final.txt --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# ── Discord 限制 ──
DISCORD_LIMIT = 2000              # content 上限
EMBED_DESC_LIMIT = 4096           # 單 embed description 上限
EMBED_TITLE_LIMIT = 256           # 單 embed title 上限
MAX_EMBEDS_PER_MESSAGE = 10       # 單則訊息 embed 上限
EMBED_CHARS_PER_MESSAGE = 6000    # 單則訊息所有 embed（title+description）字元總和上限
MSG_BUDGET_SAFETY = 200           # 預留給 title 前綴、footer 之外的標記與四捨五入誤差
EMBED_BODY_LIMIT = EMBED_DESC_LIMIT - 50
MAX_WAIT_ON_429 = 120             # 429 累計等待預算（秒）
SEND_ATTEMPTS = 3


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def write_summary(block: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(block + "\n")
    except OSError as e:  # 寫摘要失敗不影響發送
        log(f"[WARN] 寫 GITHUB_STEP_SUMMARY 失敗：{e}")


# ──────────────────────────────────────────────
# 切分
# ──────────────────────────────────────────────
def split_sections(text: str) -> list[str]:
    return [s.strip("\n") for s in text.strip().split("\n\n") if s.strip()]


def ensure_code_fence(body: str) -> str:
    """把 ```text 片段正規化成一個完整圍欄（Discord embed 內會等寬渲染）。"""
    cleaned = body.replace("```text", "").replace("```", "").strip("\n")
    if not cleaned:
        return body
    return f"```text\n{cleaned}\n```"


def wrap_body(body: str) -> str:
    if "```" in body:
        return ensure_code_fence(body)
    return body


def chunk_text(text: str, limit: int) -> list[str]:
    """按行組合成不超過 limit 的段；單行過長時硬切。"""
    out: list[str] = []
    cur = ""
    for line in text.split("\n"):
        candidate = line if not cur else cur + "\n" + line
        if len(candidate) <= limit:
            cur = candidate
            continue
        if cur:
            out.append(cur)
        while len(line) > limit:
            out.append(line[:limit])
            line = line[limit:]
        cur = line
    if cur:
        out.append(cur)
    return out or [""]


def build_embeds(text: str) -> list[dict]:
    """把簡報切成 embed 清單，每個 embed 的 description 不超過 EMBED_BODY_LIMIT。"""
    sections = split_sections(text)
    colors = [0x0099FF, 0x2ECC71, 0x3498DB, 0x9B59B6, 0xE67E22, 0xE74C3C, 0xF39C12]
    embeds: list[dict] = []
    for i, section in enumerate(sections):
        lines = section.split("\n")
        base_title = lines[0].replace("```text", "").strip()[:EMBED_TITLE_LIMIT]
        body = wrap_body("\n".join(lines[1:]) if len(lines) > 1 else "")
        had_fence = "```" in body
        pieces = chunk_text(body, EMBED_BODY_LIMIT - (10 if had_fence else 0)) if body else [""]
        if had_fence:
            # 每段自己包一組圍欄，避免一段有開頭、下一段有結尾，渲染時整段錯位
            pieces = [ensure_code_fence(pc) if pc.strip() else pc for pc in pieces]
        for k, piece in enumerate(pieces):
            suffix = f"（{k + 1}/{len(pieces)}）" if len(pieces) > 1 else ""
            embeds.append({
                "title": f"{base_title}{suffix}"[:EMBED_TITLE_LIMIT],
                "description": (piece or "（此段無文字）")[:EMBED_DESC_LIMIT],
                "color": colors[i % len(colors)],
                "footer": {"text": "美股板塊輪動簡報 · 僅供參考 · 不構成投資建議"},
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            })
    return embeds


def batch_embeds(embeds: list[dict]) -> list[list[dict]]:
    """依「embed 數 ≤ 10」且「title+description 總字元 ≤ 6000-安全餘量」兩條一起分批。"""
    budget = EMBED_CHARS_PER_MESSAGE - MSG_BUDGET_SAFETY
    batches: list[list[dict]] = []
    cur: list[dict] = []
    used = 0
    for e in embeds:
        size = len(e["title"]) + len(e["description"])
        # 單一 embed 本身就超過預算時，先把它獨立成一批（不丟棄）
        if cur and (used + size > budget or len(cur) >= MAX_EMBEDS_PER_MESSAGE):
            batches.append(cur)
            cur, used = [], 0
        cur.append(e)
        used += size
    if cur:
        batches.append(cur)
    return batches or [[]]


# ──────────────────────────────────────────────
# 送出
# ──────────────────────────────────────────────
def post(webhook: str, payload: dict, label: str) -> None:
    """發送單則訊息。429 用獨立的等待迴圈，不消耗重試次數。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    waited = 0.0
    last_err: Exception | None = None
    attempt = 0
    while attempt < SEND_ATTEMPTS:
        req = urllib.request.Request(
            webhook, data=data,
            headers={"Content-Type": "application/json",
                     "User-Agent": "SectorBrief/2.0 (+github-actions)"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
                log(f"[OK] Discord {label}: status={resp.status}")
                return
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:  # noqa: BLE001
                body = ""
            last_err = e
            log(f"[WARN] Discord {label}: HTTP {e.code} 回應：{body}")
            if e.code == 429:
                m = re.search(r'"retry_after"\s*:\s*([0-9.]+)', body)
                header = (e.headers or {}).get("Retry-After", "")
                raw = m.group(1) if m else (header or "3")
                try:
                    retry_after = max(0.5, min(float(raw), 60.0))
                except (TypeError, ValueError):
                    log(f"[WARN] 無法解析 retry_after（{raw!r}），改用 3 秒")
                    retry_after = 3.0
                if waited + retry_after > MAX_WAIT_ON_429:
                    log(f"[ERROR] 429 等待預算已用盡（已累計 {waited:.0f}s）")
                    break
                log(f"[WARN] 429 rate limited，等待 {retry_after:.1f}s 後重試（不計入次數）")
                time.sleep(retry_after)
                waited += retry_after
                continue          # 不增加 attempt
            if 400 <= e.code < 500:
                log(f"::error::Discord 拒絕此 payload（HTTP {e.code}）：{body}")
                break             # 4xx 重試通常沒用 → 交给上層退回 other mode
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            log(f"[WARN] Discord {label} 連線錯誤：{e}")
        attempt += 1
        if attempt < SEND_ATTEMPTS:
            time.sleep(2 * attempt)
    raise last_err or RuntimeError("Discord webhook failed")


def send_embed(webhook: str, text: str, thread_id: str | None = None) -> None:
    embeds = build_embeds(text)
    batches = batch_embeds(embeds)
    write_summary(
        "#### 📤 Discord 發送計畫\n"
        "```text\n"
        f"sections={len(split_sections(text))}  embeds={len(embeds)}  messages={len(batches)}\n"
        + "\n".join(
            f"msg{i}: embeds={len(b)}  chars={sum(len(e['title']) + len(e['description']) for e in b)}"
            f"  (上限 {EMBED_CHARS_PER_MESSAGE})"
            for i, b in enumerate(batches, 1)
        )
        + "\n```"
    )
    for i, batch in enumerate(batches, 1):
        payload: dict = {"embeds": batch}
        if len(batches) > 1:
            payload["content"] = f"📄 簡報分段 {i}/{len(batches)}"
        if thread_id:
            payload["thread_id"] = thread_id
        post(webhook, payload, f"embed msg={i}/{len(batches)}")
        if i < len(batches):
            # webhook 限速是「每 2 秒 5 次」；多則訊息之間留一點間隔，避免自己把自己 429
            time.sleep(0.6)


def send_plain(webhook: str, text: str) -> None:
    chunks = chunk_text(text, DISCORD_LIMIT - 30)
    for i, chunk in enumerate(chunks, 1):
        content = f"📄 {i}/{len(chunks)}\n{chunk}" if len(chunks) > 1 else chunk
        post(webhook, {"content": content}, f"plain msg={i}/{len(chunks)}")


def send_file(webhook: str, file_path: Path, note: str) -> None:
    """上傳文字檔附件（最不失真的備援）。"""
    boundary = "----sectorbrief"
    safe = re.sub(rb"[^\x20-\x7e]", b"", file_path.name.encode("utf-8"))
    payload_json = json.dumps({"content": note[:DISCORD_LIMIT]}, ensure_ascii=False)
    body = b"".join([
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload\"\r\n\r\n"
        f"{payload_json}\r\n".encode("utf-8"),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{safe.decode()}\"\r\nContent-Type: text/plain\r\n\r\n".encode("utf-8"),
        file_path.read_bytes() + b"\r\n",
        f"--{boundary}--\r\n".encode("utf-8"),
    ])
    waited = 0.0
    attempt = 0
    last_err: Exception | None = None
    while attempt < SEND_ATTEMPTS:
        req = urllib.request.Request(
            webhook, data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                     "User-Agent": "SectorBrief/2.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
                log(f"[OK] Discord file attach: status={resp.status}")
                return
        except urllib.error.HTTPError as e:
            try:
                txt = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:  # noqa: BLE001
                txt = ""
            last_err = e
            log(f"[WARN] Discord file: HTTP {e.code} 回應：{txt}")
            if e.code == 429:
                m = re.search(r'"retry_after"\s*:\s*([0-9.]+)', txt)
                ra = float(m.group(1)) if m else 5.0
                if waited + ra <= MAX_WAIT_ON_429:
                    time.sleep(ra)
                    waited += ra
                    continue
                break
            if 400 <= e.code < 500:
                break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
        attempt += 1
        if attempt < SEND_ATTEMPTS:
            time.sleep(2 * attempt)
    raise last_err or RuntimeError("Discord file upload failed")


def dry_run(text: str, file_path: Path) -> None:
    embeds = build_embeds(text)
    batches = batch_embeds(embeds)
    problems: list[str] = []
    for i, b in enumerate(batches, 1):
        chars = sum(len(e["title"]) + len(e["description"]) for e in b)
        if chars > EMBED_CHARS_PER_MESSAGE:
            problems.append(f"msg{i} 超過 {EMBED_CHARS_PER_MESSAGE}（{chars}）")
        if len(b) > MAX_EMBEDS_PER_MESSAGE:
            problems.append(f"msg{i} embed 數 {len(b)} > {MAX_EMBEDS_PER_MESSAGE}")
        for e in b:
            if len(e["description"]) > EMBED_DESC_LIMIT:
                problems.append(f"embed「{e['title']}」description {len(e['description'])} > 4096")
    print(f"檔案：{file_path}  字元={len(text)}  sections={len(split_sections(text))}  "
          f"embeds={len(embeds)}  messages={len(batches)}")
    for i, b in enumerate(batches, 1):
        print(f"  msg{i}: embeds={len(b)} "
              f"chars={sum(len(e['title']) + len(e['description']) for e in b)}/{EMBED_CHARS_PER_MESSAGE}")
    print("  內容涵蓋檢查：" + ("OK，無缺段" if all(
        s.split("\n")[0][:40] in json.dumps(batches, ensure_ascii=False) for s in split_sections(text)
    ) else "請人工比對"))
    if problems:
        print("  ⚠️ 會踩限制：" + "；".join(problems))
        raise SystemExit(1)
    print("  ✅ 所有訊息都在 Discord 限制內")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--webhook", default=None,
                    help="不給則讀環境變數 DISCORD_WEBHOOK_URL（建議用環境變數）")
    ap.add_argument("--file", required=True)
    ap.add_argument("--mode", choices=["embed", "plain", "file"], default="embed")
    ap.add_argument("--no-fallback", action="store_true",
                    help="關閉「embed 失敗自動退回 plain / file」")
    ap.add_argument("--dry-run", action="store_true", help="只驗證 payload，不發送")
    ap.add_argument("--thread-id", default=None, help="Discord Thread ID（發到指定執行緒）")
    ap.add_argument("--fail-note", default=None, help="發送失敗提醒（不讀 --file 內容）")
    args = ap.parse_args()

    path = Path(args.file)

    if args.fail_note:
        webhook = args.webhook or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        if not webhook:
            log("[ERROR] 沒有 webhook")
            return 1
        post(webhook, {"embeds": [{
            "title": "⚠️ 板塊輪動簡報生成失敗",
            "description": args.fail_note[:EMBED_DESC_LIMIT],
            "color": 0xE74C3C,
            "footer": {"text": "請查看 GitHub Actions 的失敗步驟"},
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }]}, "fail-note")
        return 0

    if not path.exists():
        log(f"::error::找不到要發送的文件：{path}")
        return 1
    text = path.read_text(encoding="utf-8")

    if args.dry_run:
        dry_run(text, path)
        return 0

    webhook = args.webhook or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook:
        log("[ERROR] 沒有 webhook（--webhook 或 DISCORD_WEBHOOK_URL）")
        return 1

    order = [args.mode] if args.no_fallback else [args.mode] + [m for m in ("embed", "plain", "file")
                                                                if m != args.mode]
    errors: list[str] = []
    for mode in order:
        try:
            log(f"[INFO] 嘗試 mode={mode}")
            if mode == "embed":
                send_embed(webhook, text, args.thread_id)
            elif mode == "plain":
                send_plain(webhook, text)
            else:
                send_file(webhook, path, text.split("\n")[0][:DISCORD_LIMIT])
            if mode != args.mode:
                write_summary(f"⚠️ Discord `--mode {args.mode}` 失敗，已退回 `{mode}` 成功發送")
            return 0
        except Exception as e:  # noqa: BLE001
            errors.append(f"{mode}: {e}")
            log(f"[WARN] mode={mode} 失敗：{e}")
    write_summary("🔴 Discord 全部發送方式都失敗：\n```\n" + "\n".join(errors) + "\n```")
    log("::error::Discord 發送失敗：" + " | ".join(errors))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
