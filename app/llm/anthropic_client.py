"""Anthropic Messages API client with complete bidirectional translation.

Inbound:  CanonicalMessage + ToolSpec → Anthropic SDK format
Outbound: Anthropic SDK response → LLMResponse

Uses standard Messages API with tool_use / tool_result content blocks.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

import anthropic

from app.llm.base import (
    VALID_REASONING_EFFORTS,
    CanonicalMessage,
    LLMChunk,
    LLMResponse,
    ToolCall,
    ToolSpec,
)

logger = logging.getLogger(__name__)


class AnthropicClient:
    """Anthropic Messages API client with full marshal/unmarshal."""

    def __init__(
        self,
        api_key: str,
        model: str,
        max_tokens: int = 4096,
        reasoning_effort: str = "medium",
    ) -> None:
        self._client = anthropic.AsyncAnthropic(api_key=api_key)
        self._model = model
        self._max_tokens = max_tokens
        self._reasoning_effort = "medium"
        self.set_reasoning_effort(reasoning_effort)

    @property
    def reasoning_effort(self) -> str:
        """Current reasoning effort level: off | low | medium | high."""
        return self._reasoning_effort

    def set_reasoning_effort(self, effort: str) -> str:
        """Update reasoning effort at runtime."""
        norm = effort.strip().lower()
        if norm not in VALID_REASONING_EFFORTS:
            raise ValueError(
                f"Invalid reasoning_effort '{effort}'. Choose one of: {', '.join(VALID_REASONING_EFFORTS)}"
            )
        self._reasoning_effort = norm
        return norm

    # ── Inbound Translation ──────────────────────────────────────────

    @staticmethod
    def _to_anthropic_tool(spec: ToolSpec) -> dict[str, Any]:
        """Convert ToolSpec to Anthropic tool schema.

        Anthropic shape: {"name", "description", "input_schema"}
        """
        return {
            "name": spec.name,
            "description": spec.description,
            "input_schema": spec.parameters,
        }

    @staticmethod
    def _to_anthropic_messages(
        messages: list[CanonicalMessage],
    ) -> list[dict[str, Any]]:
        """Convert CanonicalMessage list to Anthropic message format.

        Key translations:
        - assistant with tool_calls → content blocks with type="tool_use"
        - tool_result → content block with type="tool_result" + tool_use_id
        - Consecutive tool_results for same assistant turn are grouped
        """
        anthropic_msgs: list[dict[str, Any]] = []

        i = 0
        while i < len(messages):
            msg = messages[i]

            if msg.role == "user":
                anthropic_msgs.append({"role": "user", "content": msg.content or ""})
                i += 1

            elif msg.role == "assistant":
                content_blocks: list[dict[str, Any]] = []

                # Add text content if present
                if msg.content:
                    content_blocks.append({"type": "text", "text": msg.content})

                # Add tool_use blocks
                if msg.tool_calls:
                    for tc in msg.tool_calls:
                        content_blocks.append({
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name,
                            "input": tc.input,
                        })

                if not content_blocks:
                    content_blocks.append({"type": "text", "text": ""})

                anthropic_msgs.append({"role": "assistant", "content": content_blocks})
                i += 1

            elif msg.role == "tool_result":
                # Collect consecutive tool_results into one user message
                tool_result_blocks: list[dict[str, Any]] = []
                while i < len(messages) and messages[i].role == "tool_result":
                    tr = messages[i]
                    tool_result_blocks.append({
                        "type": "tool_result",
                        "tool_use_id": tr.tool_call_id,  # Anthropic uses tool_use_id
                        "content": tr.content or "",
                    })
                    i += 1

                anthropic_msgs.append({"role": "user", "content": tool_result_blocks})

            else:
                logger.warning("Unknown message role: %s, skipping", msg.role)
                i += 1

        return anthropic_msgs

    # ── Outbound Translation ─────────────────────────────────────────

    @staticmethod
    def _parse_response(response: Any) -> LLMResponse:
        """Convert Anthropic response to LLMResponse.

        Extracts:
        - Text from text content blocks
        - ToolCalls from tool_use content blocks
        - Unified stop_reason mapping
        """
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "thinking":
                thinking_text = getattr(block, "thinking", "")
                if thinking_text:
                    thinking_parts.append(thinking_text)
            elif block.type == "tool_use":
                tool_calls.append(ToolCall(
                    id=block.id,
                    name=block.name,
                    input=block.input,
                ))

        # Map Anthropic stop_reason to unified format
        stop_reason = "end_turn"
        if response.stop_reason == "tool_use":
            stop_reason = "tool_use"

        usage = getattr(response, "usage", None)
        prompt_tokens = int(getattr(usage, "input_tokens", 0) or 0) if usage else 0
        completion_tokens = int(getattr(usage, "output_tokens", 0) or 0) if usage else 0

        return LLMResponse(
            content="\n".join(text_parts),
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            raw=response,
            thinking="\n".join(thinking_parts),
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
        """Build Anthropic Messages API request kwargs (shared by chat and chat_stream)."""
        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "messages": self._to_anthropic_messages(messages),
        }

        effective_effort = (reasoning_effort or self._reasoning_effort or "").strip().lower()
        budget_map = {"low": 1024, "medium": 2048, "high": 4096, "xhigh": 8192}
        if effective_effort in budget_map and tool_choice in (None, "auto", "none"):
            budget = min(budget_map[effective_effort], max(1024, self._max_tokens - 512))
            if self._max_tokens > budget:
                kwargs["thinking"] = {"type": "enabled", "budget_tokens": budget}

        # Anthropic: system prompt is a separate top-level parameter
        if system:
            kwargs["system"] = system

        if tools:
            kwargs["tools"] = [self._to_anthropic_tool(t) for t in tools]

            # Anthropic tool_choice translation
            if tool_choice:
                if tool_choice == "auto":
                    kwargs["tool_choice"] = {"type": "auto"}
                elif tool_choice == "none":
                    # Don't send tools at all for "none"
                    del kwargs["tools"]
                else:
                    # Forced tool use — {"type": "tool", "name": "<name>"}
                    kwargs["tool_choice"] = {"type": "tool", "name": tool_choice}

        return kwargs

    # ── Public API ───────────────────────────────────────────────────

    async def chat(
        self,
        messages: list[CanonicalMessage],
        tools: list[ToolSpec] | None = None,
        system: str | None = None,
        tool_choice: str | None = None,
        reasoning_effort: str | None = None,
    ) -> LLMResponse:
        """Send messages to Anthropic and return standardized response."""
        kwargs = self._build_chat_kwargs(
            messages=messages,
            tools=tools,
            system=system,
            tool_choice=tool_choice,
            reasoning_effort=reasoning_effort,
        )
        logger.debug("Anthropic request: model=%s, msgs=%d", self._model, len(messages))

        response = await self._client.messages.create(**kwargs)
        return self._parse_response(response)

    async def chat_stream(
        self,
        messages: list[CanonicalMessage],
        tools: list[ToolSpec] | None = None,
        system: str | None = None,
        tool_choice: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[LLMChunk]:
        """Stream Anthropic Messages API with thinking/text deltas and final LLMResponse."""
        kwargs = self._build_chat_kwargs(
            messages=messages,
            tools=tools,
            system=system,
            tool_choice=tool_choice,
            reasoning_effort=reasoning_effort,
        )
        logger.debug("Anthropic stream request: model=%s, msgs=%d", self._model, len(messages))

        async with self._client.messages.stream(**kwargs) as stream:
            async for event in stream:
                if getattr(event, "type", None) == "content_block_delta":
                    delta = getattr(event, "delta", None)
                    delta_type = getattr(delta, "type", None)
                    if delta_type == "thinking_delta":
                        thinking_delta = getattr(delta, "thinking", "")
                        if thinking_delta:
                            yield LLMChunk(type="thinking", delta=thinking_delta)
                    elif delta_type == "text_delta":
                        text_delta = getattr(delta, "text", "")
                        if text_delta:
                            yield LLMChunk(type="content", delta=text_delta)

            final_msg = await stream.get_final_message()
            yield LLMChunk(type="done", response=self._parse_response(final_msg))
