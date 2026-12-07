# -*- coding: utf-8 -*-
"""llm_openai_compat · harness 消息 → OpenAI 兼容 chat-completions 请求体。

模板出处：原 ``llm_deepseek/serialize.py``（187 行）——消息序列化**逐字沿用**
（五家 wire 同构），仅把「思考参数」一段改为经 :mod:`dialects` 按供应商分派。

用户文本拼接；assistant 文本进 ``content``、工具调用进 ``tool_calls``、工具结果变成
**独立**的 ``role:'tool'`` 消息；assistant 的 reasoning 只在**带 tool_calls 的轮次**回放
为 ``reasoning_content``（thinking-mode passback 要求）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from ..llm.errors import LlmError
from ..llm.message import Message
from ..llm.types import ContentBlock, GenerateOptions
from .dialects import ThinkingSpec, apply_thinking

__all__ = ["RequestDefaults", "serialize_messages", "serialize_request"]

# 部分端点要求非空的兼容占位。入站过滤与出站填充共享这个值。
REASONING_PLACEHOLDER = "(系统注入的消息，无模型思考记录)"


@dataclass(frozen=True)
class RequestDefaults:
    """适配器级请求默认值。

    模板：原 ``llm_deepseek/serialize.py::RequestDefaults``（``thinking`` /
    ``reasoningEffort``）。新增 ``vendor``（方言分派）与 ``default_effort``
    （models.yaml 的档位声明）。
    """

    vendor: Optional[str] = None
    thinking: Optional[str] = None
    default_effort: Optional[str] = None
    reasoning_effort: Optional[str] = None
    reasoning_fill: Optional[str] = None


def _flatten_text(blocks: tuple[ContentBlock, ...]) -> str:
    """拼接一条消息里的 text 块。模板 serialize.ts:56-61。"""
    return "".join(b.text for b in blocks if getattr(b, "type", None) == "text")


def _assert_text_only(blocks: tuple[ContentBlock, ...]) -> None:
    """在任何「拍平文本」路径**静默抹掉**图片之前显式拒绝。模板 serialize.ts:64-68。"""
    for block in blocks:
        if getattr(block, "type", None) == "image":
            raise LlmError(
                "The OpenAI-compatible adapter does not support image content.",
                "UNSUPPORTED_CONTENT",
            )
        if getattr(block, "type", None) == "tool-result":
            _assert_text_only(block.content)


def _serialize_assistant(message: Message) -> dict[str, Any]:
    """序列化一条 assistant 消息。模板 serialize.ts:71-102。"""
    text = _flatten_text(message.content)
    reasoning = "".join(b.text for b in message.content if getattr(b, "type", None) == "reasoning")
    tool_calls = [
        {"id": b.id, "type": "function", "function": {"name": b.name, "arguments": b.arguments}}
        for b in message.content
        if getattr(b, "type", None) == "tool-call"
    ]
    out: dict[str, Any] = {
        "role": "assistant",
        # ★ 模板 serialize.ts:86-95：无文本轮发 ``""``——**绝不 null**（reasoning-only 轮
        #   发 null 会被 API 400 "content or tool_calls must be set"，且该消息耐久留在会话里）。
        "content": text,
    }
    if tool_calls and reasoning:
        out["reasoning_content"] = reasoning
    if tool_calls:
        out["tool_calls"] = tool_calls
    return out


def serialize_messages(messages: tuple[Any, ...]) -> list[dict[str, Any]]:
    """序列化整段对话。模板 serialize.ts:112-141。"""
    wire: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, dict):
            # 本系统调用层消息本就是 wire dict（既有形态，C3 零改动）——直通。
            wire.append(dict(message))
            continue
        _assert_text_only(message.content)
        if message.role == "system":
            wire.append({"role": "system", "content": _flatten_text(message.content)})
            continue
        if message.role == "assistant":
            wire.append(_serialize_assistant(message))
            continue
        tool_results = [b for b in message.content if getattr(b, "type", None) == "tool-result"]
        text = _flatten_text(message.content)
        if text != "" or not tool_results:
            wire.append({"role": "user", "content": text})
        for result in tool_results:
            wire.append(
                {
                    "role": "tool",
                    "tool_call_id": result.tool_call_id,
                    "content": _flatten_text(result.content) or "(no output)",
                }
            )
    return wire


def _mark_alibaba_cache(messages: list[dict[str, Any]]) -> None:
    """Keep a system checkpoint and advance a second one with the dialogue."""
    eligible = [i for i, msg in enumerate(messages)
                if msg.get("role") in ("system", "user", "assistant", "tool")
                and isinstance(msg.get("content"), str) and msg["content"].strip()]
    if not eligible:
        return
    markers = {eligible[-1]}
    if messages[eligible[0]]["role"] == "system":
        markers.add(eligible[0])
    for idx in markers:
        msg = messages[idx]
        msg["content"] = [{"type": "text", "text": msg["content"],
                           "cache_control": {"type": "ephemeral"}}]


def serialize_request(options: GenerateOptions, defaults: Optional[RequestDefaults] = None) -> dict[str, Any]:
    """构造完整 wire 请求体。模板 serialize.ts:151-187 + dialects 分派。"""
    defaults = defaults if defaults is not None else RequestDefaults()
    messages: list[dict[str, Any]] = []
    if options.system is not None:
        messages.append({"role": "system", "content": options.system})
    messages.extend(serialize_messages(tuple(options.messages)))

    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        # 旧请求可能已经带有宿主占位。只有声明了对应要求的路由才能再补。
        if defaults.reasoning_fill != REASONING_PLACEHOLDER:
            for key in ("reasoning_content", "reasoning"):
                if msg.get(key) == REASONING_PLACEHOLDER:
                    msg.pop(key)
        if (msg.get("tool_calls") and defaults.reasoning_fill is not None
                and not any(str(msg.get(key) or "").strip()
                            for key in ("reasoning_content", "reasoning"))):
            msg["reasoning_content"] = defaults.reasoning_fill

    if defaults.vendor == "aliyun" and options.prompt_cache_format == "alibaba":
        _mark_alibaba_cache(messages)

    body: dict[str, Any] = {
        "model": options.model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }

    if options.tools is not None:
        tools = [
            {
                "type": "function",
                "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
            }
            if not isinstance(t, dict)
            else (t if "type" in t else {"type": "function", "function": t})
            for t in options.tools
        ]
        if tools:
            body["tools"] = tools
            if options.tool_choice is not None:
                body["tool_choice"] = options.tool_choice
    # Fallback 可能携带首选路由的采样设置。Kimi Coding 的采样参数固定。
    # [2026-11-26] OpenAI 官方 GPT-6 系（及 o1/o3/o4/codex 推理族）拒收 temperature
    # （"Only the default (1) value is supported"）——与 llm_siwc/adapter.py 同款判据，
    # 该族不传采样温度，否则 400 重试 3 次白烧额度。
    _wire_model = str(body.get("model") or "").lower()
    _no_temperature = _wire_model.startswith(("gpt-6", "o1", "o3", "o4", "codex"))
    if options.temperature is not None and defaults.vendor != "kimi" and not _no_temperature:
        body["temperature"] = options.temperature
    if options.max_tokens is not None:
        body["max_tokens"] = options.max_tokens
    if options.stop is not None:
        body["stop"] = list(options.stop)

    # 思考参数：按供应商方言写进 body 顶层（模板 serialize.ts:171 的 resolveThinking）
    apply_thinking(
        body,
        ThinkingSpec(
            vendor=defaults.vendor,
            thinking=defaults.thinking,
            default_effort=defaults.default_effort if defaults.default_effort is not None else defaults.reasoning_effort,
        ),
        requested_effort=options.reasoning_effort,
        purpose=options.purpose,
    )
    return body
