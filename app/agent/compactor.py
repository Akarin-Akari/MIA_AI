"""Context window usage tracking & automatic/manual conversation compaction.

Supports:
- Token estimation calibrated with real provider-reported prompt_tokens
- Manual `/compact [focus]` triggered on demand
- Automatic compaction when context occupancy reaches >= 92% (configurable)
- Lossless audit trail: raw messages remain in SQLite while active WorkingMemory
  is shrunk to [Compacted Summary Checkpoint] + [Recent Hot Messages].
"""

from __future__ import annotations

import inspect
import json
import logging
from dataclasses import dataclass
from typing import Any

from app.llm.base import CanonicalMessage, LLMClient
from app.memory.manager import MemoryManager
from app.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


def estimate_tokens(text: str) -> int:
    """Estimate token count for mixed CJK + ASCII/code text without external tokenizers."""
    if not text:
        return 0
    cjk_chars = 0
    other_chars = 0
    for ch in text:
        code = ord(ch)
        if (
            0x4E00 <= code <= 0x9FFF
            or 0x3400 <= code <= 0x4DBF
            or 0x3040 <= code <= 0x30FF
            or 0xAC00 <= code <= 0xD7AF
        ):
            cjk_chars += 1
        else:
            other_chars += 1
    return max(1, int(cjk_chars * 0.75 + other_chars * 0.25))


@dataclass
class ContextUsage:
    """Snapshot of current context window consumption for a conversation."""

    used_tokens: int
    max_tokens: int
    ratio: float
    threshold: float
    should_auto_compact: bool
    message_count: int
    has_summary: bool
    measured_prompt_tokens: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "used_tokens": self.used_tokens,
            "max_tokens": self.max_tokens,
            "ratio": round(self.ratio, 4),
            "percent": round(self.ratio * 100, 1),
            "threshold": self.threshold,
            "threshold_percent": round(self.threshold * 100, 1),
            "should_auto_compact": self.should_auto_compact,
            "message_count": self.message_count,
            "has_summary": self.has_summary,
            "measured_prompt_tokens": self.measured_prompt_tokens,
        }


@dataclass
class CompactResult:
    """Outcome of a compaction pass."""

    compacted: bool
    reason: str
    before_tokens: int
    after_tokens: int
    before_messages: int
    after_messages: int
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "compacted": self.compacted,
            "reason": self.reason,
            "before_tokens": self.before_tokens,
            "after_tokens": self.after_tokens,
            "before_messages": self.before_messages,
            "after_messages": self.after_messages,
            "saved_tokens": max(0, self.before_tokens - self.after_tokens),
            "summary_preview": self.summary[:240],
        }


_COMPACT_SYSTEM_PROMPT = """You are a precise conversation context compactor for an AI coding & personal assistant.
Produce a compact, high-signal structured summary so the assistant can seamlessly continue without losing state.

Use these 5 concrete sections:
1. **Primary Request & Intent**: What the user is trying to achieve right now.
2. **Decisions & Constraints**: Confirmed preferences, architecture choices, permissions, rules.
3. **Files & Code Sections**: Exact file paths, functions/classes, line ranges, and edits made.
4. **Errors & Fixes**: Root causes discovered, commands run, and how failures were resolved.
5. **Pending Tasks / Next Steps**: Exact remaining steps or open questions.

Rules:
- Be concise and factual (target <= 1,800 words). NEVER invent details not present in the history.
- Merge with any previous summary cleanly without duplication.
- Write in the primary language used by the user (keep code identifiers & paths verbatim).
"""


class ContextCompactor:
    """Tracks context occupancy and compacts older turns into a durable checkpoint."""

    def __init__(
        self,
        llm_client: LLMClient,
        memory_manager: MemoryManager,
        tool_registry: ToolRegistry,
        context_window_tokens: int = 131072,
        auto_compact_threshold: float = 0.92,
        keep_recent_messages: int = 6,
        microcompactor: Any = None,
    ) -> None:
        self._llm = llm_client
        self._memory = memory_manager
        self._tools = tool_registry
        self._context_window_tokens = max(1024, int(context_window_tokens))
        self._auto_compact_threshold = float(auto_compact_threshold)
        self._keep_recent = max(2, int(keep_recent_messages))
        self._microcompactor = microcompactor

    def set_microcompactor(self, microcompactor: Any) -> None:
        self._microcompactor = microcompactor

    @property
    def context_window_tokens(self) -> int:
        return self._context_window_tokens

    @property
    def auto_compact_threshold(self) -> float:
        return self._auto_compact_threshold

    def _estimate_tools_tokens(self) -> int:
        specs = self._tools.specs()
        if not specs:
            return 0
        raw = json.dumps(
            [{"name": s.name, "description": s.description, "parameters": s.parameters} for s in specs],
            ensure_ascii=False,
        )
        return estimate_tokens(raw)

    async def inspect_usage(
        self,
        conv_id: str,
        pending_user_message: str = "",
    ) -> ContextUsage:
        """Compute current token occupancy and whether auto-compact (>= 92%) should fire."""
        system_ctx, working_msgs = await self._memory.get_context(conv_id, history_limit=200)

        estimated = estimate_tokens(system_ctx) + self._estimate_tools_tokens()
        for msg in working_msgs:
            estimated += 6 + estimate_tokens(msg.content or "")

        pending_tokens = (6 + estimate_tokens(pending_user_message)) if pending_user_message else 0
        estimated += pending_tokens

        measured = self._memory.get_last_prompt_tokens(conv_id)
        used = max(estimated, measured + pending_tokens) if measured > 0 else estimated

        ratio = used / self._context_window_tokens if self._context_window_tokens > 0 else 0.0
        return ContextUsage(
            used_tokens=used,
            max_tokens=self._context_window_tokens,
            ratio=ratio,
            threshold=self._auto_compact_threshold,
            should_auto_compact=ratio >= self._auto_compact_threshold,
            message_count=len(working_msgs),
            has_summary=bool(self._memory.get_summary(conv_id).strip()),
            measured_prompt_tokens=measured,
        )

    async def inspect_breakdown(self, conv_id: str) -> dict[str, Any]:
        """Return real per-category token breakdown for visual `/context` diagnostics."""
        await self._memory.ensure_loaded(conv_id)
        usage = await self.inspect_usage(conv_id)

        system_ctx, working_msgs = await self._memory.get_context(conv_id, history_limit=200)
        summary_text = self._memory.get_summary(conv_id).strip()
        skills_text = ""
        if self._memory._skill_index_provider is not None:
            try:
                skills_text = self._memory._skill_index_provider() or ""
            except Exception:
                skills_text = ""

        rules_text = ""
        if getattr(self._memory, "_rules_provider", None) is not None:
            try:
                rules_text = self._memory._rules_provider() or ""
            except Exception:
                rules_text = ""

        style_text = ""
        if getattr(self._memory, "_style_provider", None) is not None:
            try:
                style_text = self._memory._style_provider() or ""
            except Exception:
                style_text = ""

        mcp_catalog_text = ""
        if getattr(self._memory, "_mcp_catalog_provider", None) is not None:
            try:
                mcp_catalog_text = self._memory._mcp_catalog_provider() or ""
            except Exception:
                mcp_catalog_text = ""

        summary_tokens = estimate_tokens(summary_text) if summary_text else 0
        skills_tokens = estimate_tokens(skills_text) if skills_text else 0
        mcp_catalog_tokens = estimate_tokens(mcp_catalog_text) if mcp_catalog_text else 0
        rules_style_tokens = (
            (estimate_tokens(rules_text) if rules_text else 0)
            + (estimate_tokens(style_text) if style_text else 0)
        )
        tools_tokens = self._estimate_tools_tokens()
        messages_tokens = sum(6 + estimate_tokens(m.content or "") for m in working_msgs)
        system_base_tokens = max(
            0,
            estimate_tokens(system_ctx)
            - summary_tokens
            - skills_tokens
            - mcp_catalog_tokens
            - rules_style_tokens,
        )

        spills: list[dict[str, Any]] = []
        spill_threshold_chars = 0
        output_guard = getattr(self._tools, "output_guard", None)
        if output_guard is not None:
            try:
                spills = output_guard.list_spills(conv_id, limit=8)
                spill_threshold_chars = int(getattr(output_guard, "max_inline_chars", 0))
            except Exception:
                spills = []

        microcompact_stats: dict[str, Any] = {
            "enabled": False,
            "strategy": "disabled",
            "runs": 0,
            "collapsed_count": 0,
            "cleared_count": 0,
            "saved_tokens": 0,
        }
        if self._microcompactor is not None and hasattr(self._microcompactor, "get_stats"):
            try:
                microcompact_stats = self._microcompactor.get_stats(conv_id)
            except Exception:
                pass

        active_files: list[dict[str, str]] = []
        if hasattr(self._memory, "get_active_files"):
            try:
                active_files = self._memory.get_active_files(conv_id)
            except Exception:
                active_files = []

        return {
            "usage": usage.to_dict(),
            "categories": [
                {"key": "system", "label": "System & Memory", "tokens": system_base_tokens, "color": "#00f0ff"},
                {"key": "rules_style", "label": "Rules & Style", "tokens": rules_style_tokens, "color": "#ff9e2c"},
                {"key": "mcp_catalog", "label": "MCP Catalog (L1)", "tokens": mcp_catalog_tokens, "color": "#38bdf8"},
                {"key": "skills", "label": "Skills Index", "tokens": skills_tokens, "color": "#7b61ff"},
                {"key": "tools", "label": "Tool Schemas", "tokens": tools_tokens, "color": "#f3e600"},
                {"key": "summary", "label": "Compacted Summary", "tokens": summary_tokens, "color": "#ff00aa"},
                {"key": "messages", "label": "Hot Messages", "tokens": messages_tokens, "color": "#00ff88"},
            ],
            "keep_recent": self._keep_recent,
            "summary_preview": summary_text[:280],
            "spills": spills,
            "spill_threshold_chars": spill_threshold_chars,
            "microcompact": microcompact_stats,
            "active_files": active_files,
        }

    async def compact(
        self,
        conv_id: str,
        focus: str = "",
        force: bool = False,
    ) -> CompactResult:
        """Summarize older conversation turns into a durable checkpoint while keeping recent turns hot."""
        before_usage = await self.inspect_usage(conv_id)
        await self._memory.ensure_loaded(conv_id)

        working_msgs = self._memory.working.get_messages(conv_id)
        before_msg_count = len(working_msgs)
        previous_summary = self._memory.get_summary(conv_id).strip()

        if before_msg_count == 0 and not previous_summary:
            return CompactResult(
                compacted=False,
                reason="Conversation has no messages to compact yet.",
                before_tokens=before_usage.used_tokens,
                after_tokens=before_usage.used_tokens,
                before_messages=0,
                after_messages=0,
            )

        # Decide how many recent messages to keep hot
        if before_msg_count > self._keep_recent:
            keep_count = self._keep_recent
        elif before_msg_count > 2:
            keep_count = 2
        elif before_msg_count >= 1 and (force or before_usage.should_auto_compact):
            # Even 1-2 giant messages pushing >=92% must be summarized down cleanly
            keep_count = 0
        else:
            return CompactResult(
                compacted=False,
                reason=f"Only {before_msg_count} active message(s); nothing old enough to compact.",
                before_tokens=before_usage.used_tokens,
                after_tokens=before_usage.used_tokens,
                before_messages=before_msg_count,
                after_messages=before_msg_count,
                summary=previous_summary,
            )

        older_msgs = working_msgs[:-keep_count] if keep_count > 0 else list(working_msgs)
        recent_msgs = working_msgs[-keep_count:] if keep_count > 0 else []

        if not older_msgs:
            return CompactResult(
                compacted=False,
                reason="No older messages to compact.",
                before_tokens=before_usage.used_tokens,
                after_tokens=before_usage.used_tokens,
                before_messages=before_msg_count,
                after_messages=before_msg_count,
                summary=previous_summary,
            )

        new_summary = await self._summarize_with_fallback(
            previous_summary=previous_summary,
            older_msgs=older_msgs,
            focus=focus,
        )

        # Layer 4: Post-Compact active working files recovery (concise paths + actions only)
        if hasattr(self._memory, "format_active_files_roster"):
            roster = self._memory.format_active_files_roster(conv_id)
            if roster and "## Active Working Files" not in new_summary:
                new_summary = f"{new_summary.rstrip()}\n\n{roster}"

        # Determine durable SQLite watermark ID for compacted messages
        conv = await self._memory.sqlite.get_conversation(conv_id)
        prev_watermark = int((conv or {}).get("compacted_before_id") or 0)
        active_rows = await self._memory.sqlite.get_active_history(
            conv_id, after_id=prev_watermark, limit=500,
        )
        if active_rows:
            compacted_row_count = max(0, len(active_rows) - len(recent_msgs))
            if compacted_row_count > 0:
                new_watermark = int(active_rows[compacted_row_count - 1]["id"])
            else:
                new_watermark = prev_watermark
        else:
            new_watermark = prev_watermark

        await self._memory.set_compaction_state(
            conv_id=conv_id,
            summary=new_summary,
            recent_messages=recent_msgs,
            compacted_before_id=new_watermark,
        )

        after_usage = await self.inspect_usage(conv_id)
        return CompactResult(
            compacted=True,
            reason="auto (92% threshold)" if not force and before_usage.should_auto_compact else "manual",
            before_tokens=before_usage.used_tokens,
            after_tokens=after_usage.used_tokens,
            before_messages=before_msg_count,
            after_messages=len(recent_msgs),
            summary=new_summary,
        )

    async def _summarize_with_fallback(
        self,
        previous_summary: str,
        older_msgs: list[CanonicalMessage],
        focus: str = "",
    ) -> str:
        """Ask the LLM to produce a compact summary, falling back to deterministic truncation."""
        transcript_lines: list[str] = []
        for idx, msg in enumerate(older_msgs, 1):
            role = msg.role.upper()
            content = (msg.content or "").strip()
            if len(content) > 2000:
                content = content[:1400] + "\n...[trimmed]...\n" + content[-400:]
            transcript_lines.append(f"[{idx}] {role}: {content}")

        prompt_parts: list[str] = []
        if previous_summary:
            prompt_parts.append(f"## Previous Summary\n{previous_summary}")
        prompt_parts.append("## Messages to Compact\n" + "\n\n".join(transcript_lines))
        if focus.strip():
            prompt_parts.append(f"## Special Focus Requested by User\n{focus.strip()}")
        prompt_parts.append("## Output\nWrite the updated compact summary now.")

        user_payload = "\n\n".join(prompt_parts)
        try:
            chat_kwargs: dict[str, Any] = {
                "messages": [CanonicalMessage(role="user", content=user_payload)],
                "system": _COMPACT_SYSTEM_PROMPT,
            }
            try:
                if "reasoning_effort" in inspect.signature(self._llm.chat).parameters:
                    chat_kwargs["reasoning_effort"] = "off"
            except (TypeError, ValueError):
                pass
            resp = await self._llm.chat(**chat_kwargs)
            text = (resp.content or "").strip()
            if text:
                return text
        except Exception as e:
            logger.warning("LLM compaction failed, using deterministic fallback: %s", e)

        return self._deterministic_fallback_summary(previous_summary, older_msgs)

    @staticmethod
    def _deterministic_fallback_summary(
        previous_summary: str,
        older_msgs: list[CanonicalMessage],
    ) -> str:
        """Deterministic summary fallback if LLM call fails."""
        lines: list[str] = []
        if previous_summary:
            lines.append(previous_summary[:1000])
        for msg in older_msgs[-10:]:
            snippet = " ".join((msg.content or "").split())[:200]
            if snippet:
                lines.append(f"- {msg.role}: {snippet}")
        return "\n".join(lines)[:3000]
