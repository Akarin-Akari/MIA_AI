"""Layer 2 Context Engineering: KV-Cache-Aware Microcompact & Context Collapse.

Designed specifically for local single-slot `llama-server` (including hybrid Gated DeltaNet
models like Qwen4-35B-A3B) AND extensible to cloud server-managed `cache_edits` APIs:

1. **Hysteresis Batching (default for `llama-server` / OpenAI-compatible)**:
   - Below watermark (`< 65%` window AND in-loop tool results `< 12,000` tokens): NO mutation
     to historical messages -> 100% sequential KV prefix cache hit rate.
   - Above watermark: performs ONE clean zero-LLM batch compaction pass (Pass A Context Collapse
     + Pass B Surgical Tool Result Clearing), freeing 50%-80% of tool bloat while letting
     `llama-server --ctx-checkpoints` preserve the expensive system+tools prefix.
2. **Pluggable Strategy (`MicrocompactStrategy` Protocol)**:
   - `HysteresisMicrocompactStrategy` (local / universal default)
   - `ServerManagedMicrocompactStrategy` (capability-gated hook for cloud `cache_edits`;
     automatically degrades to `HysteresisMicrocompactStrategy` when backend lacks support).
3. **Protocol Safety**:
   - NEVER removes `assistant.tool_calls` or `tool_result` nodes; ONLY replaces `tool_result.content`
     in-place so `tool_call_id` pairing stays 100% valid for OpenAI and Anthropic SDKs.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Protocol

from app.agent.compactor import estimate_tokens
from app.llm.base import CanonicalMessage, ToolCall
from app.tools.bash import POLICY_BLOCKED_PREFIX

logger = logging.getLogger(__name__)

# Tools whose raw outputs are large and safe to clear once older than the recent hot window
COMPACTABLE_TOOLS: frozenset[str] = frozenset({
    "read_file",
    "grep_search",
    "find_files",
    "bash",
    "web_search",
    "web_fetch",
    "tool_search",
    "call_mcp_tool",
    "read_notes",
    "mock_search",
})

_ALREADY_COMPACTED_PREFIXES = (
    "[Old tool result cleared:",
    "[Superseded:",
    POLICY_BLOCKED_PREFIX,
)
_SPILL_PATH_RE = re.compile(r"->\s*([^\]]+?\.txt)\]")


@dataclass
class MicrocompactResult:
    """Summary of one L2 microcompact evaluation or execution."""

    applied: bool
    strategy: str
    reason: str
    collapsed_count: int = 0
    cleared_count: int = 0
    before_tokens: int = 0
    after_tokens: int = 0

    @property
    def saved_tokens(self) -> int:
        return max(0, self.before_tokens - self.after_tokens)

    def to_dict(self) -> dict[str, Any]:
        return {
            "compacted": self.applied,
            "mode": "microcompact",
            "strategy": self.strategy,
            "reason": self.reason,
            "collapsed_count": self.collapsed_count,
            "cleared_count": self.cleared_count,
            "before_tokens": self.before_tokens,
            "after_tokens": self.after_tokens,
            "saved_tokens": self.saved_tokens,
        }


class MicrocompactStrategy(Protocol):
    """Strategy interface for L2 historical tool-output compaction."""

    @property
    def name(self) -> str: ...

    def maybe_compact(
        self,
        messages: list[CanonicalMessage],
        *,
        context_window_tokens: int,
        base_overhead_tokens: int = 0,
        measured_prompt_tokens: int = 0,
        force: bool = False,
    ) -> MicrocompactResult: ...


def _estimate_messages_tokens(messages: list[CanonicalMessage]) -> int:
    total = 0
    for msg in messages:
        total += 6 + estimate_tokens(msg.content or "")
        if msg.tool_calls:
            for tc in msg.tool_calls:
                total += 12 + estimate_tokens(tc.name) + estimate_tokens(str(tc.input))
    return total


def _estimate_tool_results_tokens(messages: list[CanonicalMessage]) -> int:
    return sum(
        estimate_tokens(msg.content or "")
        for msg in messages
        if msg.role == "tool_result"
    )


def _extract_head_hint(content: str, max_len: int = 90) -> str:
    for line in content.splitlines():
        clean = " ".join(line.split())
        if clean:
            return clean[:max_len] + ("..." if len(clean) > max_len else "")
    return ""


def _extract_spill_ref(content: str) -> str:
    m = _SPILL_PATH_RE.search(content)
    if not m:
        return ""
    return f" | disk: {m.group(1).strip()}"


def _normalize_file_path_arg(tc: ToolCall) -> str:
    raw = str((tc.input or {}).get("path") or "").strip()
    if not raw:
        return ""
    return raw.replace("\\", "/").lstrip("./")


def _index_tool_calls(messages: list[CanonicalMessage]) -> tuple[dict[str, tuple[int, ToolCall]], list[int]]:
    """Map `tool_call_id -> (tool_turn_index, ToolCall)` and return ordered tool-turn indices."""
    id_to_meta: dict[str, tuple[int, ToolCall]] = {}
    tool_turn_indices: list[int] = []
    turn_idx = 0
    for msg in messages:
        if msg.role == "assistant" and msg.tool_calls:
            tool_turn_indices.append(turn_idx)
            for tc in msg.tool_calls:
                if tc.id:
                    id_to_meta[tc.id] = (turn_idx, tc)
            turn_idx += 1
    return id_to_meta, tool_turn_indices


class HysteresisMicrocompactStrategy:
    """KV-cache-friendly batch microcompactor for local `llama-server` and universal OpenAI APIs.

    Only mutates historical `tool_result` contents when either:
    - total context occupancy reaches `watermark_ratio` (default 65%), OR
    - accumulated in-loop `tool_result` tokens reach `tool_tokens_budget` (default 12,000 tokens).
    """

    def __init__(
        self,
        *,
        watermark_ratio: float = 0.65,
        tool_tokens_budget: int = 12000,
        keep_recent_tool_turns: int = 2,
        min_clearable_chars: int = 320,
    ) -> None:
        self._watermark_ratio = max(0.20, min(0.90, float(watermark_ratio)))
        self._tool_tokens_budget = max(1000, int(tool_tokens_budget))
        self._keep_recent_tool_turns = max(1, int(keep_recent_tool_turns))
        self._min_clearable_chars = max(120, int(min_clearable_chars))

    @property
    def name(self) -> str:
        return "hysteresis"

    def maybe_compact(
        self,
        messages: list[CanonicalMessage],
        *,
        context_window_tokens: int,
        base_overhead_tokens: int = 0,
        measured_prompt_tokens: int = 0,
        force: bool = False,
    ) -> MicrocompactResult:
        id_to_meta, tool_turns = _index_tool_calls(messages)
        if len(tool_turns) <= self._keep_recent_tool_turns and not force:
            return MicrocompactResult(
                applied=False,
                strategy=self.name,
                reason="Within hot tool-turn window; preserving KV prefix cache.",
            )

        msg_tokens_before = _estimate_messages_tokens(messages)
        total_before = max(base_overhead_tokens + msg_tokens_before, measured_prompt_tokens)
        tool_tokens_before = _estimate_tool_results_tokens(messages)
        ratio = total_before / max(1, context_window_tokens)

        trigger_reason = ""
        if force:
            trigger_reason = "forced"
        elif ratio >= self._watermark_ratio:
            trigger_reason = f"context watermark ({ratio * 100:.1f}% >= {self._watermark_ratio * 100:.0f}%)"
        elif tool_tokens_before >= self._tool_tokens_budget:
            trigger_reason = f"tool output budget ({tool_tokens_before:,} >= {self._tool_tokens_budget:,} tokens)"
        else:
            return MicrocompactResult(
                applied=False,
                strategy=self.name,
                reason="Below hysteresis watermark; preserving KV prefix cache.",
                before_tokens=total_before,
                after_tokens=total_before,
            )

        latest_turn = tool_turns[-1] if tool_turns else -1
        hot_cutoff_turn = (
            tool_turns[-self._keep_recent_tool_turns]
            if len(tool_turns) >= self._keep_recent_tool_turns
            else 0
        )

        # Pre-compute latest turn that read or modified each file path for Pass A (Context Collapse)
        latest_file_op: dict[str, tuple[int, str]] = {}
        for _, (t_idx, tc) in id_to_meta.items():
            if tc.name in ("read_file", "edit_file", "write_file"):
                norm_p = _normalize_file_path_arg(tc)
                if norm_p:
                    prev = latest_file_op.get(norm_p)
                    if prev is None or t_idx >= prev[0]:
                        latest_file_op[norm_p] = (t_idx, tc.name)

        collapsed = 0
        cleared = 0

        for msg in messages:
            if msg.role != "tool_result" or not msg.content:
                continue
            content = msg.content
            if content.startswith(_ALREADY_COMPACTED_PREFIXES):
                continue

            meta = id_to_meta.get(msg.tool_call_id or "")
            if meta is None:
                continue
            t_idx, tc = meta

            # Never touch the latest tool turn (model is actively reasoning over it right now)
            if t_idx >= latest_turn and not force:
                continue

            # Pass A: Context Collapse — supersede earlier read_file of same file after a later read/edit/write
            if tc.name == "read_file" and len(content) >= self._min_clearable_chars:
                norm_p = _normalize_file_path_arg(tc)
                latest_op = latest_file_op.get(norm_p) if norm_p else None
                if latest_op is not None and latest_op[0] > t_idx:
                    msg.content = (
                        f"[Superseded: earlier read_file of '{norm_p}' ({len(content):,} chars) "
                        f"replaced by later {latest_op[1]}]"
                    )
                    collapsed += 1
                    continue

            # Pass B: Surgical Microcompact — clear old bulky tool results outside recent hot window
            if t_idx < hot_cutoff_turn and tc.name in COMPACTABLE_TOOLS and len(content) >= self._min_clearable_chars:
                spill_ref = _extract_spill_ref(content)
                head = _extract_head_hint(content)
                head_part = f" | head: {head}" if head else ""
                msg.content = (
                    f"[Old tool result cleared: {tc.name} ({len(content):,} chars){spill_ref}{head_part}]"
                )
                cleared += 1

        if collapsed == 0 and cleared == 0:
            return MicrocompactResult(
                applied=False,
                strategy=self.name,
                reason="No eligible old tool results to compact.",
                before_tokens=total_before,
                after_tokens=total_before,
            )

        msg_tokens_after = _estimate_messages_tokens(messages)
        saved_est = max(0, msg_tokens_before - msg_tokens_after)
        total_after = max(0, total_before - saved_est)

        logger.info(
            "L2 Microcompact (%s, %s): collapsed=%d, cleared=%d, saved~%d tokens",
            self.name,
            trigger_reason,
            collapsed,
            cleared,
            saved_est,
        )
        return MicrocompactResult(
            applied=True,
            strategy=self.name,
            reason=trigger_reason,
            collapsed_count=collapsed,
            cleared_count=cleared,
            before_tokens=total_before,
            after_tokens=total_after,
        )


class ServerManagedMicrocompactStrategy:
    """Capability-gated adapter for server-side `cache_edits` (e.g. Anthropic context_management).

    Automatically degrades to `HysteresisMicrocompactStrategy` when the active provider/endpoint
    does not support server-side KV cache editing (such as local `llama-server` / OpenAI APIs).
    """

    def __init__(
        self,
        fallback: HysteresisMicrocompactStrategy,
        *,
        server_supported: bool = False,
    ) -> None:
        self._fallback = fallback
        self._server_supported = bool(server_supported)

    @property
    def name(self) -> str:
        return "server_managed" if self._server_supported else f"server_managed->fallback({self._fallback.name})"

    def maybe_compact(
        self,
        messages: list[CanonicalMessage],
        *,
        context_window_tokens: int,
        base_overhead_tokens: int = 0,
        measured_prompt_tokens: int = 0,
        force: bool = False,
    ) -> MicrocompactResult:
        if not self._server_supported:
            res = self._fallback.maybe_compact(
                messages,
                context_window_tokens=context_window_tokens,
                base_overhead_tokens=base_overhead_tokens,
                measured_prompt_tokens=measured_prompt_tokens,
                force=force,
            )
            return res

        # Server-managed cache edits defer client-side mutation until server capability hook executes
        return MicrocompactResult(
            applied=False,
            strategy=self.name,
            reason="Delegated to server-managed cache_edits.",
        )


class MicrocompactEngine:
    """Facade wrapping the active `MicrocompactStrategy` with per-conversation savings telemetry."""

    def __init__(
        self,
        strategy: MicrocompactStrategy | None = None,
        *,
        enabled: bool = True,
    ) -> None:
        self._strategy: MicrocompactStrategy = strategy or HysteresisMicrocompactStrategy()
        self._enabled = bool(enabled)
        # Per-conv_id cumulative L2 telemetry (strictly isolated per conversation)
        self._stats: dict[str, dict[str, int]] = {}

    @property
    def strategy_name(self) -> str:
        return self._strategy.name

    @property
    def enabled(self) -> bool:
        return self._enabled

    def get_stats(self, conv_id: str = "") -> dict[str, Any]:
        """Return cumulative L2 microcompact stats for `conv_id`."""
        cur = self._stats.get(conv_id) or {}
        return {
            "enabled": self._enabled,
            "strategy": self._strategy.name,
            "runs": int(cur.get("runs", 0)),
            "collapsed_count": int(cur.get("collapsed_count", 0)),
            "cleared_count": int(cur.get("cleared_count", 0)),
            "saved_tokens": int(cur.get("saved_tokens", 0)),
        }

    def maybe_compact(
        self,
        messages: list[CanonicalMessage],
        *,
        context_window_tokens: int,
        base_overhead_tokens: int = 0,
        measured_prompt_tokens: int = 0,
        force: bool = False,
        conv_id: str = "",
    ) -> MicrocompactResult:
        if not self._enabled:
            return MicrocompactResult(
                applied=False,
                strategy=self._strategy.name,
                reason="Microcompact disabled.",
            )
        res = self._strategy.maybe_compact(
            messages,
            context_window_tokens=context_window_tokens,
            base_overhead_tokens=base_overhead_tokens,
            measured_prompt_tokens=measured_prompt_tokens,
            force=force,
        )
        if res.applied and conv_id:
            bucket = self._stats.setdefault(
                conv_id,
                {"runs": 0, "collapsed_count": 0, "cleared_count": 0, "saved_tokens": 0},
            )
            bucket["runs"] += 1
            bucket["collapsed_count"] += int(res.collapsed_count)
            bucket["cleared_count"] += int(res.cleared_count)
            bucket["saved_tokens"] += int(res.saved_tokens)
        return res


def create_microcompact_engine(
    *,
    strategy_name: str = "hysteresis",
    enabled: bool = True,
    watermark_ratio: float = 0.65,
    tool_tokens_budget: int = 12000,
    keep_recent_tool_turns: int = 2,
    server_cache_edits_supported: bool = False,
) -> MicrocompactEngine:
    """Factory creating the configured L2 microcompact engine with automatic fallback."""
    hysteresis = HysteresisMicrocompactStrategy(
        watermark_ratio=watermark_ratio,
        tool_tokens_budget=tool_tokens_budget,
        keep_recent_tool_turns=keep_recent_tool_turns,
    )
    norm = (strategy_name or "hysteresis").strip().lower()
    if norm == "server_managed":
        strat: MicrocompactStrategy = ServerManagedMicrocompactStrategy(
            fallback=hysteresis,
            server_supported=server_cache_edits_supported,
        )
    else:
        strat = hysteresis
    return MicrocompactEngine(strategy=strat, enabled=enabled)
