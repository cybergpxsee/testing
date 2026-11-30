# -*- coding: utf-8 -*-
"""NVIDIA nemotron API 客户端（OpenAI 兼容、流式、捕获思考过程）。

配置参考（用户提供）：
    from openai import OpenAI
    client = OpenAI(base_url="https://integrate.api.nvidia.com/v1", api_key="$NVIDIA_API_KEY")
    completion = client.chat.completions.create(
        model="nvidia/nemotron-3-ultra-550b-a55b",
        temperature=1, top_p=0.95, max_tokens=16384,
        extra_body={"chat_template_kwargs": {"enable_thinking": True}},
        stream=True)
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from . import config

log = logging.getLogger("briefing.llm")


class LLMConfigError(RuntimeError):
    """API Key 未配置等致命错误。"""


# 网络类异常可重试；其余（参数/鉴权等）直接失败。
# 注意：isinstance 元组里只能放 type，关键词必须单独拆开判断。
_RETRYABLE_TYPES = (ConnectionError, TimeoutError, OSError)
_RETRYABLE_KEYWORDS = (
    "rate_limit_exceeded", "rate_limit", "insufficient_quota",
    "server_error", "internal_error", "timeout", "overloaded", "try_again",
    "429", "500", "502", "503", "504", "connection", "timed out",
    "unavailable", "too many",
)


def _is_retryable(e: Exception) -> bool:
    if isinstance(e, _RETRYABLE_TYPES):
        return True
    low = f"{type(e).__name__} {e}".lower()
    return any(k in low for k in _RETRYABLE_KEYWORDS)


@dataclass
class LLMResult:
    content: str = ""
    reasoning: str = ""
    finish_reason: str = ""
    messages: list = field(default_factory=list)


def generate_briefing(system_prompt: str, user_prompt: str, model: str | None = None) -> LLMResult:
    """调用 NVIDIA nemotron 生成简报（流式），返回正文 + 思考过程。"""
    if not config.NVIDIA_API_KEY:
        raise LLMConfigError(
            "未配置 NVIDIA_API_KEY：請在 GitHub Secrets 中新增 NVIDIA_API_KEY，"
            "或於本地 .env 設定（參考 .env.example）。"
        )

    from openai import OpenAI

    client = OpenAI(
        base_url=config.NVIDIA_BASE_URL,
        api_key=config.NVIDIA_API_KEY,
        timeout=300,  # 思考链可能较长
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    result = LLMResult(messages=messages)
    last_err: Exception | None = None
    for attempt in range(3):  # 网络抖动/429：指数退避重试（2s → 6s）
        try:
            stream = client.chat.completions.create(
                model=model or config.NVIDIA_MODEL,
                messages=messages,
                temperature=config.NVIDIA_TEMPERATURE,
                top_p=config.NVIDIA_TOP_P,
                max_tokens=config.NVIDIA_MAX_TOKENS,
                extra_body={"chat_template_kwargs": {"enable_thinking": config.NVIDIA_ENABLE_THINKING}},
                stream=True,
            )
            result = LLMResult(messages=messages)
            for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                reasoning = getattr(delta, "reasoning_content", None)
                if reasoning:
                    result.reasoning += reasoning
                if delta.content is not None:
                    result.content += delta.content
                if chunk.choices[0].finish_reason:
                    result.finish_reason = chunk.choices[0].finish_reason
            if not result.content.strip():
                # 空白正文是 API 抖动最常见表现 → 视为可重试
                raise ConnectionError("模型返回空白正文（finish_reason=%s），视为可重试" % result.finish_reason)
            log.info("LLM OK: content=%d chars, reasoning=%d chars", len(result.content), len(result.reasoning))
            return result
        except Exception as e:  # noqa: BLE001
            last_err = e
            if not _is_retryable(e) or attempt >= 2:
                break
            wait = 2 * (2 ** attempt)
            log.warning("LLM call failed (attempt %d), retry in %ds: %s", attempt + 1, wait, e)
            time.sleep(wait)
    log.error("LLM call failed after retries: %s", last_err)
    raise last_err
