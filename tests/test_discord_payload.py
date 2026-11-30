#!/usr/bin/env python3
"""
Discord 發送層。守著兩件事：
1. 內容不被靜默丟棄（舊版 MAX_EMBEDS=10 之後全部不見）。
2. 每則訊息都必須落在 Discord 的三條限制內，否則 HTTP 400：
   單則 embed 總字元 ≤ 6000、embed 數 ≤ 10、description ≤ 4096。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import post_to_discord as ptd  # noqa: E402

BODY = "x" * 60
SAMPLE = """📊 美股板塊輪動簡報｜2026-11-27
🗂 數據來源：test

🧭 一句話總結：
【普漲】測試。

🪙 大類資產
```text
資產   代表    漲幅
長債 TLT    +1.2%
```

🎯 主題板塊
```text
主題   代碼  漲幅
太空   ARKX  +1.0%
```

🔁 連續性
```text
板塊   天數
生科 7
```

📝 交易解讀：
""" + "\n".join(BODY for _ in range(200)) + "\n\n⚠️ 風險提示：\n結尾。"


def test_no_section_is_dropped():
    embeds = ptd.build_embeds(SAMPLE)
    batches = ptd.batch_embeds(embeds)
    flat = [e for b in batches for e in b]
    assert len(flat) == len(embeds), "分批不該丟 embed"
    joined = "\n".join(f"{e['title']}\n{e['description']}" for e in flat)
    for probe in ("太空", "連續性", "風險提示", "生科 7", "結尾。", BODY[:20]):
        assert probe in joined, f"{probe} 被丟掉了"


def test_each_message_within_discord_limits():
    for i, batch in enumerate(ptd.batch_embeds(ptd.build_embeds(SAMPLE)), 1):
        chars = sum(len(e["title"]) + len(e["description"]) for e in batch)
        assert len(batch) <= ptd.MAX_EMBEDS_PER_MESSAGE, f"msg{i} embed 數超標"
        assert chars <= ptd.EMBED_CHARS_PER_MESSAGE, f"msg{i} 字元 {chars} 超過 6000"
        for e in batch:
            assert len(e["description"]) <= ptd.EMBED_DESC_LIMIT
            assert len(e["title"]) <= ptd.EMBED_TITLE_LIMIT


def test_oversized_embed_is_split_not_truncated():
    huge = "🧱 核心板塊\n" + "\n".join("行" * 500 for _ in range(30))
    embeds = ptd.build_embeds(huge)
    assert len(embeds) > 1
    total = sum(len(e["description"]) for e in embeds)
    assert total >= 30 * 500 - 50          # 只允許换行损耗
    assert all(len(e["description"]) <= ptd.EMBED_DESC_LIMIT for e in embeds)


def test_code_fence_preserved_for_alignment():
    body = ptd.wrap_body("```\n資產  代表\n長債  TLT\n```")
    assert body.startswith("```text") and body.endswith("```")


def test_plain_mode_covers_everything():
    chunks = ptd.chunk_text(SAMPLE, ptd.DISCORD_LIMIT)
    assert "".join(chunks).replace("\n", "") == SAMPLE.replace("\n", "")
