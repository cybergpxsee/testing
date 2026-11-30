# -*- coding: utf-8 -*-
"""渲染层单元测试：_md_to_html（手写 Markdown→HTML）与 _strip_reasoning（推理链截断）。

这两个纯函数改动最频繁、最易回归（尤其 code block 内 ** 不应被转成 <strong>）。
运行：python tests/test_render.py（无第三方依赖）
"""
import sys
from pathlib import Path

try:  # Windows 控制台默认 GBK，✓/中文会抛 UnicodeEncodeError
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from briefing import notify, render  # noqa: E402

FAILED = 0


def check(name, cond):
    global FAILED
    if cond:
        print(f"  ✓ {name}")
    else:
        FAILED += 1
        print(f"  ✗ {name}")


print("== _strip_reasoning（附件去推理链）==")
md = "# 每日港股盤前簡報（2026-10-22）\n\n正文第一段\n\n## 1. 隔夜美股盤後分析\n內容\n\n---\n\n<details><summary>模型思考過程（推理鏈，可展開）</summary>\n\n```\n推理鏈內容\n```\n\n</details>\n"
out = notify._strip_reasoning(md)
check("不含 <details>", "<details>" not in out)
check("不含推理链正文", "推理鏈內容" not in out)
check("正文完整保留", "正文第一段" in out and "隔夜美股盤後分析" in out)
check("无 details 的输入原样返回", notify._strip_reasoning("純正文無推理鏈") == "純正文無推理鏈")

print("== _md_to_html（表格+列表+加粗+code block 内 ** 不转换）==")
md2 = """## 1. 隔夜美股盤後分析

| 指數 | 收盤 | 漲跌 |
| --- | --- | --- |
| 道瓊斯 | 42,100 | +0.05% |
| 納斯達克 | 18,500 | +1.11% |

- 科技板塊領漲
- 金融板塊平穩

重點股：**蘋果** +0.8%、**輝達** +2.3%。

程式碼示例：

```
if x ** 2 > 10:   # ** 不應變成 <strong>
    print("ok")
```

結尾段落。"""
html = render._md_to_html(md2)
check("h2 正确闭合", "<h2>1. 隔夜美股盤後分析</h2>" in html)
check("表格生成", "<table>" in html and "<th>指數</th>" in html and "</tbody></table>" in html)
check("表格行数（1 表头 + 2 数据）", html.count("<tr>") == 3)

print("== _md_to_html（表格单元格内行内语法转换）==")
md3 = """| 股票 | 折溢價 | 數據來源 |
| --- | --- | --- |
| **騰訊 (0700)** | **+0.28% (溢價)** | `adr.rows[0].discount_pct` |
| 阿里 (9988) | -1.29% | 普通文本 |"""
html3 = render._md_to_html(md3)
check("td 内加粗转换", "<td><strong>騰訊 (0700)</strong></td>" in html3)
check("td 内加粗+括号转换", "<td><strong>+0.28% (溢價)</strong></td>" in html3)
check("td 内行内代码转换", "<td><code>adr.rows[0].discount_pct</code></td>" in html3)
check("td 内无裸 ** 残留", "**" not in html3)
check("td 内无裸反引号残留", "`" not in html3)

check("列表生成", "<ul>" in html and "<li>科技板塊領漲</li>" in html and "</ul>" in html)
check("加粗转换", "<strong>蘋果</strong>" in html and "<strong>輝達</strong>" in html)
check("code block 生成", "<pre><code>" in html and "</code></pre>" in html)
check("code block 内 ** 未被转换", "if x ** 2 &gt; 10" in html or "if x ** 2 > 10" in html)
check("code block 内无 <strong>", "<strong>2</strong>" not in html)
check("正文段落", "<p>重點股：<strong>蘋果</strong>" in html)
check("html 标签数量平衡（粗略）", html.count("<table>") == html.count("</table>")
      and html.count("<ul>") == html.count("</ul>")
      and html.count("<pre><code>") == html.count("</code></pre>"))

print("== v3.9.1：非盘前窗「今日」定向替换（模型不遵守也纠正）==")
_c91 = ("## 11. 開盤預測總結\n今日開盤方向為低開；港股今日焦點在熊證重貨帶；今日重點觀察清單如下。"
        "今日已收市，恒指跌 1.3%。\n")
_o91 = render._relabel_today(_c91, {"is_pre_open": False, "hk_phase": "post_close",
                                    "target_date": "2026-11-10"})
check("今日開盤 → 下一交易日開盤", "下一交易日開盤方向" in _o91)
check("今日焦點 → 下一交易日焦點", "下一交易日焦點" in _o91)
check("今日重點觀察 → 下一交易日重點觀察", "下一交易日重點觀察清單" in _o91)
check("「今日已收市」这类指采集日的正确说法保留", "今日已收市" in _o91)
check("盘前窗不改（今日就是目标交易日）",
      render._relabel_today(_c91, {"is_pre_open": True, "hk_phase": "pre_open"}) == _c91)

print()
if FAILED:
    print(f"✗ {FAILED} 项失败")
    sys.exit(1)
print("全部渲染测试通过")
