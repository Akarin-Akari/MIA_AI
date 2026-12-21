"""OpenAI Chat Completions API client with complete bidirectional translation.

Inbound:  CanonicalMessage + ToolSpec → OpenAI Chat Completions format
Outbound: OpenAI SDK response → LLMResponse

CRITICAL: Uses Chat Completions API ONLY (messages + tools + message.tool_calls).
          Responses API is STRICTLY FORBIDDEN (different tool_call protocol).
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import openai

from app.llm.base import (
    VALID_REASONING_EFFORTS,
    CanonicalMessage,
    LLMChunk,
    LLMResponse,
    ToolCall,
    ToolSpec,
)

logger = logging.getLogger(__name__)


class _ThinkTagSplitter:
    """Incremental parser splitting inline <think>...</think> tags from content stream.

    Used as a fallback for OpenAI-compatible servers that embed thinking tokens
    inside delta.content rather than emitting delta.reasoning_content.
    """

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""

    @staticmethod
    def _partial_tag_suffix_len(text: str, tag: str) -> int:
        """Return length of longest suffix of `text` that is a proper prefix of `tag`."""
        max_len = min(len(text), len(tag) - 1)
        for length in range(max_len, 0, -1):
            if text.endswith(tag[:length]):
                return length
        return 0

    def feed(self, text: str) -> list[tuple[str, str]]:
        """Feed an incremental text fragment and return emitted (kind, delta) pairs."""
        if not text:
            return []

        self._buf += text
        out: list[tuple[str, str]] = []

        while self._buf:
            if not self._in_think:
                idx = self._buf.find(self._OPEN_TAG)
                if idx != -1:
                    if idx > 0:
                        out.append(("content", self._buf[:idx]))
                    self._buf = self._buf[idx + len(self._OPEN_TAG):]
                    self._in_think = True
                    continue

                hold = self._partial_tag_suffix_len(self._buf, self._OPEN_TAG)
                emit_len = len(self._buf) - hold
                if emit_len > 0:
                    out.append(("content", self._buf[:emit_len]))
                    self._buf = self._buf[emit_len:]
                break
            else:
                idx = self._buf.find(self._CLOSE_TAG)
                if idx != -1:
                    if idx > 0:
                        out.append(("thinking", self._buf[:idx]))
                    self._buf = self._buf[idx + len(self._CLOSE_TAG):]
                    self._in_think = False
                    continue

                hold = self._partial_tag_suffix_len(self._buf, self._CLOSE_TAG)
                emit_len = len(self._buf) - hold
                if emit_len > 0:
                    out.append(("thinking", self._buf[:emit_len]))
                    self._buf = self._buf[emit_len:]
                break

        return out

    def flush(self) -> list[tuple[str, str]]:
        """Flush any buffered tail at end of stream without dropping characters."""
        if not self._buf:
            return []
        kind = "thinking" if self._in_think else "content"
        tail = self._buf
        self._buf = ""
        return [(kind, tail)]


class OpenAIClient:
    """OpenAI Chat Completions API client with full marshal/unmarshal.

    MUST use `client.chat.completions.create()` — NEVER `responses.create()`.
    """

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "",
        reasoning_effort: str = "low",
        max_tokens: int | None = None,
    ) -> None:
        kwargs: dict[str, Any] = {
            "api_key": api_key,
            "timeout": 120.0,
            "max_retries": 1,
        }
        if base_url:
            kwargs["base_url"] = base_url
        self._client = openai.AsyncOpenAI(**kwargs)
        self._model = model
        self._max_tokens = max_tokens
        self._reasoning_effort = "low"
        self._effort_fallbacks: dict[str, str | None] = {}
        self.set_reasoning_effort(reasoning_effort)

    @property
    def reasoning_effort(self) -> str:
        """Current reasoning effort level: off | low | medium | high | xhigh."""
        return self._reasoning_effort

    def set_reasoning_effort(self, effort: str) -> str:
        """Update reasoning effort at runtime after validating against allowed levels."""
        norm = effort.strip().lower()
        if norm not in VALID_REASONING_EFFORTS:
            raise ValueError(
                f"Invalid reasoning_effort '{effort}'. Choose one of: {', '.join(VALID_REASONING_EFFORTS)}"
            )
        self._reasoning_effort = norm
        return norm

    @staticmethod
    def _resolve_unsupported_effort_fallback(requested: str, error_text: str) -> str | None:
        """Parse server 'supported levels: ...' hint or choose safe fallback when a level is rejected."""
        import re

        lower = error_text.lower()
        if "reasoning_effort" not in lower:
            return "__NOT_EFFORT_ERROR__"

        match = re.search(r"supported levels:\s*([a-z0-9_,\s-]+)", lower)
        if match:
            supported = [item.strip() for item in match.group(1).split(",") if item.strip()]
            preference_order = {
                "off": ["none", "low"],
                "medium": ["low", "high"],
                "low": ["medium", "high"],
                "high": ["xhigh", "medium", "low"],
                "xhigh": ["high", "medium", "low"],
            }.get(requested, ["low", "high"])
            for cand in preference_order:
                if cand in supported:
                    return cand
            return supported[0] if supported else None

        # Server does not recognize reasoning_effort at all -> omit parameter
        return None

    # ── Inbound Translation ──────────────────────────────────────────

    @staticmethod
    def _to_openai_tool(spec: ToolSpec) -> dict[str, Any]:
        """Convert ToolSpec to OpenAI function tool schema.

        OpenAI shape: {"type": "function", "function": {"name", "description", "parameters"}}
        """
        return {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            },
        }

    @staticmethod
    def _to_openai_messages(
        messages: list[CanonicalMessage],
        system: str | None = None,
    ) -> list[dict[str, Any]]:
        """Convert CanonicalMessage list to OpenAI message format.

        Key translations:
        - system prompt → messages[0] with role="system"
        - assistant with tool_calls → message.tool_calls array
        - tool_result → role="tool" + tool_call_id
        """
        openai_msgs: list[dict[str, Any]] = []

        # OpenAI: system prompt goes as first message
        if system:
            openai_msgs.append({"role": "system", "content": system})

        for msg in messages:
            if msg.role == "user":
                openai_msgs.append({"role": "user", "content": msg.content or ""})

            elif msg.role == "assistant":
                assistant_msg: dict[str, Any] = {"role": "assistant"}

                if msg.content:
                    assistant_msg["content"] = msg.content
                else:
                    assistant_msg["content"] = None

                # Convert tool_calls to OpenAI format
                if msg.tool_calls:
                    assistant_msg["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.input),
                            },
                        }
                        for tc in msg.tool_calls
                    ]

                openai_msgs.append(assistant_msg)

            elif msg.role == "tool_result":
                # OpenAI: each tool_result is a separate message with role="tool"
                openai_msgs.append({
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id,
                    "content": msg.content or "",
                })

            else:
                logger.warning("Unknown message role: %s, skipping", msg.role)

        return openai_msgs

    # ── Outbound Translation ─────────────────────────────────────────

    @staticmethod
    def _extract_reasoning(obj: Any) -> str:
        """Extract provider-extended reasoning text from a message or stream delta."""
        if obj is None:
            return ""
        for attr in ("reasoning_content", "reasoning"):
            val = getattr(obj, attr, None)
            if isinstance(val, str) and val:
                return val
        extra = getattr(obj, "model_extra", None)
        if isinstance(extra, dict):
            for key in ("reasoning_content", "reasoning"):
                val = extra.get(key)
                if isinstance(val, str) and val:
                    return val
        return ""

    @staticmethod
    def _parse_tool_arguments(raw_arguments: Any) -> dict[str, Any]:
        """Parse JSON tool arguments with raw fallback on malformed JSON."""
        try:
            parsed = json.loads(raw_arguments)
            return parsed if isinstance(parsed, dict) else {"_raw_arguments": raw_arguments}
        except (json.JSONDecodeError, TypeError):
            return {"_raw_arguments": raw_arguments}

    @classmethod
    def _parse_response(cls, response: Any) -> LLMResponse:
        """Convert OpenAI response to LLMResponse.

        Extracts:
        - Text content from message.content
        - Thinking content from message.reasoning_content (if present)
        - ALL ToolCalls from message.tool_calls (not just first)
        - Unified stop_reason mapping
        """
        choice = response.choices[0]
        message = choice.message

        text = message.content or ""
        thinking = cls._extract_reasoning(message)
        tool_calls: list[ToolCall] = []

        # Extract ALL tool_calls — NEVER take only the first one
        if message.tool_calls:
            for tc in message.tool_calls:
                tool_calls.append(ToolCall(
                    id=tc.id,
                    name=tc.function.name,
                    input=cls._parse_tool_arguments(tc.function.arguments),
                ))

        # Map OpenAI finish_reason to unified format
        stop_reason = "end_turn"
        if choice.finish_reason == "tool_calls" or tool_calls:
            stop_reason = "tool_use"

        usage = getattr(response, "usage", None)
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0

        return LLMResponse(
            content=text,
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            raw=response,
            thinking=thinking,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

    def _build_chat_kwargs(
        self,
        messages: list[CanonicalMessage],
        tools: list[ToolSpec] | None = None,
        system: str | None = None,
        tool_choice: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """Build OpenAI Chat Completions request kwargs (shared by chat and chat_stream)."""
        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": self._to_openai_messages(messages, system=system),
        }
        if self._max_tokens:
            kwargs["max_tokens"] = self._max_tokens

        effective_effort = (reasoning_effort or self._reasoning_effort or "").strip().lower()
        if effective_effort in self._effort_fallbacks:
            mapped = self._effort_fallbacks[effective_effort]
            if mapped == "none":
                kwargs["reasoning_effort"] = "none"
                kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
            elif mapped:
                kwargs["reasoning_effort"] = mapped
        elif effective_effort == "off":
            kwargs["reasoning_effort"] = "none"
            kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
        elif effective_effort in ("low", "medium", "high", "xhigh"):
            kwargs["reasoning_effort"] = effective_effort

        if tools:
            kwargs["tools"] = [self._to_openai_tool(t) for t in tools]

            # OpenAI tool_choice translation
            if tool_choice:
                if tool_choice in ("auto", "none"):
                    kwargs["tool_choice"] = tool_choice
                else:
                    # Forced tool use
                    kwargs["tool_choice"] = {
                        "type": "function",
                        "function": {"name": tool_choice},
                    }

        return kwargs

    async def _create_completion_with_effort_fallback(
        self,
        kwargs: dict[str, Any],
        requested_effort: str,
    ) -> Any:
        """Call chat.completions.create and auto-fallback if provider rejects a reasoning_effort level."""
        try:
            return await self._client.chat.completions.create(**kwargs)
        except openai.BadRequestError as e:
            fallback = self._resolve_unsupported_effort_fallback(requested_effort, str(e))
            if fallback == "__NOT_EFFORT_ERROR__":
                raise
            logger.warning(
                "Model '%s' rejected reasoning_effort='%s'; falling back to %r (%s)",
                self._model,
                requested_effort,
                fallback,
                e,
            )
            self._effort_fallbacks[requested_effort] = fallback
            retry_kwargs = dict(kwargs)
            if fallback is None:
                retry_kwargs.pop("reasoning_effort", None)
            else:
                retry_kwargs["reasoning_effort"] = fallback
            return await self._client.chat.completions.create(**retry_kwargs)

    # ── Public API ───────────────────────────────────────────────────

    async def chat(
        self,
        messages: list[CanonicalMessage],
        tools: list[ToolSpec] | None = None,
        system: str | None = None,
        tool_choice: str | None = None,
        reasoning_effort: str | None = None,
    ) -> LLMResponse:
        """Send messages to OpenAI Chat Completions API.

        CRITICAL: Uses `chat.completions.create()` — NEVER `responses.create()`.
        """
        effective_effort = (reasoning_effort or self._reasoning_effort or "").strip().lower()
        kwargs = self._build_chat_kwargs(
            messages=messages,
            tools=tools,
            system=system,
            tool_choice=tool_choice,
            reasoning_effort=reasoning_effort,
        )
        logger.debug("OpenAI request: model=%s, msgs=%d", self._model, len(messages))

        # CRITICAL: chat.completions.create — NOT responses.create
        response = await self._create_completion_with_effort_fallback(kwargs, effective_effort)
        return self._parse_response(response)

    async def chat_stream(
        self,
        messages: list[CanonicalMessage],
        tools: list[ToolSpec] | None = None,
        system: str | None = None,
        tool_choice: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[LLMChunk]:
        """Stream OpenAI Chat Completions with explicit thinking and tool_calls assembly.

        Yields:
            LLMChunk(type="thinking", delta=...) for reasoning_content or <think> blocks
            LLMChunk(type="content", delta=...) for answer text
            LLMChunk(type="done", response=LLMResponse(...)) as the final event
        """
        effective_effort = (reasoning_effort or self._reasoning_effort or "").strip().lower()
        kwargs = self._build_chat_kwargs(
            messages=messages,
            tools=tools,
            system=system,
            tool_choice=tool_choice,
            reasoning_effort=reasoning_effort,
        )
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}
        logger.debug("OpenAI stream request: model=%s, msgs=%d", self._model, len(messages))

        stream = await self._create_completion_with_effort_fallback(kwargs, effective_effort)

        thinking_parts: list[str] = []
        content_parts: list[str] = []
        tool_acc: dict[int, dict[str, str]] = {}
        finish_reason: str | None = None
        prompt_tokens = 0
        completion_tokens = 0
        splitter = _ThinkTagSplitter()
        saw_native_reasoning = False

        async for chunk in stream:
            usage = getattr(chunk, "usage", None)
            if usage is not None:
                p_tok = getattr(usage, "prompt_tokens", None)
                c_tok = getattr(usage, "completion_tokens", None)
                if p_tok:
                    prompt_tokens = int(p_tok)
                if c_tok:
                    completion_tokens = int(c_tok)

            choices = getattr(chunk, "choices", None)
            if not choices:
                continue

            choice = choices[0]
            if getattr(choice, "finish_reason", None):
                finish_reason = choice.finish_reason

            delta = getattr(choice, "delta", None)
            if delta is None:
                continue

            # 1. Native reasoning_content / reasoning field (llama.cpp, DeepSeek, Qwen4)
            reasoning_delta = self._extract_reasoning(delta)
            if reasoning_delta:
                saw_native_reasoning = True
                thinking_parts.append(reasoning_delta)
                yield LLMChunk(type="thinking", delta=reasoning_delta)

            # 2. Content text delta (with <think> tag fallback when native reasoning absent)
            text_delta = getattr(delta, "content", None)
            if text_delta:
                if saw_native_reasoning:
                    content_parts.append(text_delta)
                    yield LLMChunk(type="content", delta=text_delta)
                else:
                    for kind, piece in splitter.feed(text_delta):
                        if kind == "thinking":
                            thinking_parts.append(piece)
                            yield LLMChunk(type="thinking", delta=piece)
                        else:
                            content_parts.append(piece)
                            yield LLMChunk(type="content", delta=piece)

            # 3. Incremental tool_calls deltas (reassembled by index)
            delta_tool_calls = getattr(delta, "tool_calls", None)
            if delta_tool_calls:
                for tc_delta in delta_tool_calls:
                    idx = getattr(tc_delta, "index", 0)
                    if idx is None:
                        idx = 0
                    slot = tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    tc_id = getattr(tc_delta, "id", None)
                    if tc_id:
                        slot["id"] = tc_id
                    fn = getattr(tc_delta, "function", None)
                    if fn is not None:
                        fn_name = getattr(fn, "name", None)
                        if fn_name:
                            slot["name"] += fn_name
                        fn_args = getattr(fn, "arguments", None)
                        if fn_args:
                            slot["arguments"] += fn_args

        # Flush any buffered tail from the <think> tag splitter
        if not saw_native_reasoning:
            for kind, piece in splitter.flush():
                if kind == "thinking":
                    thinking_parts.append(piece)
                    yield LLMChunk(type="thinking", delta=piece)
                else:
                    content_parts.append(piece)
                    yield LLMChunk(type="content", delta=piece)

        tool_calls: list[ToolCall] = []
        for idx in sorted(tool_acc.keys()):
            slot = tool_acc[idx]
            if not slot["name"]:
                continue
            tool_calls.append(ToolCall(
                id=slot["id"] or f"call_{idx}",
                name=slot["name"],
                input=self._parse_tool_arguments(slot["arguments"]),
            ))

        stop_reason = "tool_use" if (finish_reason == "tool_calls" or tool_calls) else "end_turn"
        assembled_content = "".join(content_parts)
        assembled_thinking = "".join(thinking_parts)
        if finish_reason == "length":
            logger.warning(
                "LLM output truncated at max_tokens=%d (thinking=%d chars, content=%d chars, tools=%d)",
                self._max_tokens,
                len(assembled_thinking),
                len(assembled_content),
                len(tool_calls),
            )
            if not assembled_content and not tool_calls:
                trunc_notice = (
                    f"\n*(思考过程达到当前 `max_tokens={self._max_tokens}` 上限导致正文被截断；"
                    "可执行 `/config set model.maxTokens 16384` 或用 `/effort low` 调低思考强度。)*"
                )
                assembled_content = trunc_notice.strip()
                yield LLMChunk(type="content", delta=assembled_content)

        final_response = LLMResponse(
            content=assembled_content,
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            raw=None,
            thinking=assembled_thinking,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        yield LLMChunk(type="done", response=final_response)
