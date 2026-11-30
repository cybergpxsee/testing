# -*- coding: utf-8 -*-
"""把叠加图渲成 PNG（v4.0）：供 Discord 消息的图片附件用。

背景：用户问「发送到 Discord 的文字讯息可以加上这张恒指连牛熊线的图吗」。Discord 文字消息
不能内嵌 HTML/JS，也不预览 SVG，图片只能作为**附件**（PNG/JPG）发出去才会在消息里显示，
所以需要在本机/runner 上真产出一张 PNG（不是人工截图）。

分工：
- briefing/render.py 的 write_overlay_spec() 把网页里**同一份** option 落成 chart_overlay.json；
- scripts/render_chart_png.cjs 用 echarts SSR 出 SVG + @resvg/resvg-js 转 PNG（不需要浏览器）；
- 本模块只做「调用 + 失败降级」：任何一步失败都返回 None，主流程照常发文字与 md/html 附件。

输出日志写到 output/<日期>/chart_png.log（用文件而不是管道，避免某些沙箱不允许捕获子进程管道）。
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from . import config

log = logging.getLogger(__name__)

SCRIPT = "scripts/render_chart_png.cjs"


def render_overlay_png(spec_fp: Optional[Path], out_fp: Path) -> Optional[Path]:
    """渲染 chart_overlay.json → PNG。成功返回 PNG 路径，任何失败返回 None（不抛异常）。"""
    if not config.CHART_PNG_ENABLED:
        log.info("CHART_PNG_ENABLED=0，跳过图片附件")
        return None
    if not spec_fp or not Path(spec_fp).exists():
        log.warning("没有 chart_overlay.json，跳过图片附件（街货或恒指数据不足）")
        return None
    node = config.CHART_PNG_NODE or "node"
    if not shutil.which(node):
        log.warning("环境里没有 node（%s），跳过图片附件；runner 上需 setup-node 或系统自带 node", node)
        return None
    root = Path(__file__).resolve().parent.parent   # 仓库根：scripts/ 与 node_modules/ 都在这一层
    out_fp = Path(out_fp)
    log_fp = out_fp.with_suffix(".log")
    cmd = [node, SCRIPT, str(spec_fp), str(out_fp)]
    try:
        with log_fp.open("w", encoding="utf-8") as lf:
            p = subprocess.run(cmd, cwd=str(root), timeout=config.CHART_PNG_TIMEOUT,
                               stdout=lf, stderr=subprocess.STDOUT)
        rc = p.returncode
        tail = ""
        try:
            tail = " | ".join(log_fp.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-3:])
        except Exception:  # noqa: BLE001
            pass
    except subprocess.TimeoutExpired:
        log.warning("chart PNG 超過 %ds 未完成，跳過圖片附件", config.CHART_PNG_TIMEOUT)
        return None
    except Exception as e:  # noqa: BLE001
        log.warning("chart PNG 調用異常：%s: %s", type(e).__name__, e)
        return None
    if rc != 0 or not out_fp.exists():
        log.warning("chart PNG 失敗 exit=%s：%s", rc, tail or "（无输出）")
        return None
    if not config.CHART_PNG_MIN_BYTES or out_fp.stat().st_size < config.CHART_PNG_MIN_BYTES:
        log.warning("chart PNG 只有 %d bytes，疑似空白图，跳过附件：%s",
                    out_fp.stat().st_size, tail or "（无输出）")
        return None
    log.info("chart PNG ok：%s（%d bytes）｜ %s", out_fp.name, out_fp.stat().st_size, tail)
    return out_fp
