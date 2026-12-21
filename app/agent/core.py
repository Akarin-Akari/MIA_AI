"""Agent core — ReAct loop with failure detection.

AgentExecutor orchestrates:
1. LLM chat with tool specs
2. Tool execution via registry
3. RepeatedFailureDetector per conv_id
4. SelfVerifier (await-blocked in main chain)
5. MemoryManager.after_turn (fire-and-forget)

CRITICAL ORDERING:
- await verifier.verify() → get revised_answer → THEN create_task(after_turn)
- NEVER reverse this order
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import deque
from collections.abc import AsyncIterator
from typing import Any

from app.agent.compactor import CompactResult, ContextCompactor, ContextUsage, estimate_tokens
from app.agent.microcompact import MicrocompactEngine, MicrocompactResult
from app.agent.verifier import SelfVerifier
from app.llm.base import AgentEvent, CanonicalMessage, LLMClient, LLMResponse, ToolCall
from app.memory.manager import MemoryManager
from app.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


class RepeatedFailureDetector:
    """Detects repeated identical tool calls per conversation.

    Tracks (tool_name, input_hash) per conv_id. When the same signature
    appears N consecutive times, should_intervene() returns True.

    CRITICAL: Must be per-conv_id — NEVER shared across conversations.
    This class uses dict[conv_id, list] for isolation.
    """

    def __init__(
        self,
        max_repeats: int = 3,
        max_interventions: int = 3,
        max_consecutive_errors: int = 6,
    ) -> None:
        self._max_repeats = max_repeats
        self._max_interventions = max_interventions
        self._max_consecutive_errors = max_consecutive_errors
        # Per conv_id tracking — bounded deque prevents memory leak
        self._history: dict[str, deque[str]] = {}
        self._interventions: dict[str, int] = {}
        self._consecutive_errors: dict[str, int] = {}

    @staticmethod
    def _signature(tool_name: str, tool_input: dict[str, Any]) -> str:
        """Create a fingerprint for a tool call."""
        raw = f"{tool_name}:{json.dumps(tool_input, sort_keys=True)}"
        return hashlib.md5(raw.encode()).hexdigest()

    def record(self, conv_id: str, tool_name: str, tool_input: dict[str, Any]) -> None:
        """Record a tool call for a conversation.

        Args:
            conv_id: Conversation identifier.
            tool_name: Name of the tool called.
            tool_input: Arguments passed to the tool.
        """
        sig = self._signature(tool_name, tool_input)
        if conv_id not in self._history:
            self._history[conv_id] = deque(maxlen=self._max_repeats)
        self._history[conv_id].append(sig)

    def should_intervene(self, conv_id: str) -> bool:
        """Check if the same tool call has been repeated too many times.

        Args:
            conv_id: Conversation identifier.

        Returns:
            True if last N calls have the same signature.
        """
        history = self._history.get(conv_id)
        if not history or len(history) < self._max_repeats:
            return False
        # deque is bounded to max_repeats — check if all entries are identical
        return len(set(history)) == 1

    def record_intervention(self, conv_id: str) -> int:
        """Record a repeated-call intervention and return total interventions for this turn."""
        count = self._interventions.get(conv_id, 0) + 1
        self._interventions[conv_id] = count
        return count

    def record_tool_outcome(self, conv_id: str, ok: bool) -> None:
        """Track consecutive tool failures to trip circuit breaker on unrecoverable spin."""
        if ok:
            self._consecutive_errors[conv_id] = 0
        else:
            self._consecutive_errors[conv_id] = self._consecutive_errors.get(conv_id, 0) + 1

    def should_trip_circuit(self, conv_id: str) -> str | None:
        """Return a non-empty reason if the turn is spinning and must stop early."""
        if self._interventions.get(conv_id, 0) >= self._max_interventions:
            return (
                f"Repeated identical tool calls persisted across "
                f"{self._max_interventions} interventions."
            )
        if self._consecutive_errors.get(conv_id, 0) >= self._max_consecutive_errors:
            return (
                f"{self._max_consecutive_errors} consecutive tool errors without recovery."
            )
        return None

    def reset(self, conv_id: str) -> None:
        """Reset repeated-signature window for a conversation."""
        self._history.pop(conv_id, None)

    def reset_all(self, conv_id: str) -> None:
        """Reset all per-turn failure & circuit-breaker state for a conversation."""
        self._history.pop(conv_id, None)
        self._interventions.pop(conv_id, None)
        self._consecutive_errors.pop(conv_id, None)

    def get_intervention_message(self, conv_id: str) -> str:
        """Generate intervention message for the LLM."""
        return (
            f"[SYSTEM] You have called the same tool with the same input "
            f"{self._max_repeats} times consecutively. "
            f"Try a DIFFERENT approach or tool."
        )


class AgentExecutor:
    """Main agent execution engine with ReAct loop.

    Orchestrates LLM → Tool → Verify → Memory pipeline.

    CRITICAL ORDERING (main response chain):
    1. ReAct loop produces draft answer
    2. await verifier.verify() — BLOCKING (gets revised_answer)
    3. final_answer = revised_answer or draft
    4. asyncio.create_task(memory.after_turn()) — FIRE-AND-FORGET
    5. Return final_answer

    NEVER reverse steps 2 and 4.
    """

    def __init__(
        self,
        llm_client: LLMClient,
        tool_registry: ToolRegistry,
        memory_manager: MemoryManager,
        verifier: SelfVerifier,
        max_iterations: int = 20,
        auto_continue: bool = True,
        max_auto_continuations: int = 3,
        compactor: ContextCompactor | None = None,
        microcompactor: MicrocompactEngine | None = None,
        skill_manager: Any = None,
        mcp_manager: Any = None,
        permission_controller: Any = None,
        rule_manager: Any = None,
        style_manager: Any = None,
        settings_store: Any = None,
        workspace_dir: str = "",
    ) -> None:
        self._llm = llm_client
        self._tools = tool_registry
        self._memory = memory_manager
        self._verifier = verifier
        self._max_iterations = max_iterations
        self._auto_continue = bool(auto_continue)
        self._max_auto_continuations = max(int(max_auto_continuations), 0)
        self._compactor = compactor
        self._microcompactor = microcompactor
        self._skills = skill_manager
        self._mcp = mcp_manager
        self._permissions = permission_controller
        self._rules = rule_manager
        self._styles = style_manager
        self._settings_store = settings_store
        self._workspace_dir = workspace_dir
        self._commands: Any = None
        # Per-conv_id failure detector — dict[conv_id, Detector] pattern
        self._detector = RepeatedFailureDetector()
        self._started_sessions: set[str] = set()
        self._session_hook_contexts: dict[str, str] = {}

    @property
    def compactor(self) -> ContextCompactor | None:
        return self._compactor

    @property
    def skills(self) -> Any:
        return self._skills

    @property
    def mcp(self) -> Any:
        return self._mcp

    @property
    def permissions(self) -> Any:
        return self._permissions

    @property
    def rules(self) -> Any:
        return self._rules

    @property
    def styles(self) -> Any:
        return self._styles

    @property
    def settings_store(self) -> Any:
        return self._settings_store

    @property
    def workspace_dir(self) -> str:
        return self._workspace_dir

    @property
    def commands(self) -> Any:
        return self._commands

    def get_permission_mode(self) -> str:
        if self._permissions is None:
            return "readonly"
        return str(self._permissions.mode)

    def set_permission_mode(self, mode: str) -> str:
        if self._permissions is None:
            raise RuntimeError("Permission controller is not configured on this agent.")
        updated = str(self._permissions.set_mode(mode))
        if self._settings_store is not None:
            self._settings_store.set_dot_nowait("permissions.mode", updated)
        return updated

    def get_output_style(self) -> str:
        if self._styles is None:
            return "default"
        return str(self._styles.active_style_key)

    async def set_output_style(self, style_name: str) -> Any:
        if self._styles is None:
            raise RuntimeError("StyleManager is not configured on this agent.")
        return await self._styles.set_active_style(style_name)

    def attach_command_router(self, router: Any) -> None:
        self._commands = router

    async def shutdown(self) -> None:
        """Gracefully tear down background resources such as MCP child processes."""
        if self._mcp is not None:
            await self._mcp.close_all()

    @property
    def hooks(self) -> Any:
        return self._tools.hook_manager

    async def trigger_session_start(self, conv_id: str, *, source: str = "startup") -> str:
        """Fire `SessionStart` hooks once per session/transition and cache optional tail context."""
        hm = self._tools.hook_manager
        if hm is None or not hm.enabled:
            self._started_sessions.add(conv_id)
            return ""
        try:
            res = await hm.run_session_start(conv_id, source=source)
            self._started_sessions.add(conv_id)
            ctx = res.combined_context
            if ctx:
                self._session_hook_contexts[conv_id] = ctx
            return ctx
        except Exception as e:
            logger.warning("SessionStart hook error (fail-open): %s", e)
            self._started_sessions.add(conv_id)
            return ""

    async def _ensure_session_started(self, conv_id: str) -> str:
        if conv_id not in self._started_sessions:
            await self.trigger_session_start(conv_id, source="startup")
        return self._session_hook_contexts.get(conv_id, "")

    async def _run_user_prompt_hooks_safe(
        self,
        conv_id: str,
        user_message: str,
    ) -> str:
        """Fire `UserPromptSubmit` / `PreInvocation` hooks and return turn-local context (fail-open)."""
        hm = self._tools.hook_manager
        if hm is None or not hm.enabled:
            return ""
        try:
            res = await hm.run_user_prompt_submit(conv_id, user_message=user_message)
            ctx = res.combined_context
            if ctx:
                logger.info(
                    "UserPromptSubmit hooks injected %d chars for conv=%s",
                    len(ctx), conv_id,
                )
            return ctx
        except Exception as e:
            logger.warning("UserPromptSubmit hook error (fail-open): %s", e)
            return ""

    async def _assemble_turn_context(
        self,
        conv_id: str,
        user_message: str,
        *,
        session_hook_ctx: str = "",
    ) -> tuple[str, list[CanonicalMessage], str]:
        """Assemble KV-prefix-stable `(system_ctx, working_msgs, turn_dynamic_ctx)`.

        Uses `MemoryManager.get_context_for_turn()` when available so `messages[0]`
        stays byte-identical across turns even when permissions, output style,
        rules, facts, or RAG results change mid-session. Falls back gracefully to
        `get_context()` for lightweight mock/stub memory managers.
        """
        get_for_turn = getattr(self._memory, "get_context_for_turn", None)
        if callable(get_for_turn):
            return await get_for_turn(
                conv_id,
                query=user_message,
                session_hook_ctx=session_hook_ctx,
            )

        system_ctx, working_msgs = await self._memory.get_context(
            conv_id, query=user_message,
        )
        if session_hook_ctx:
            system_ctx = f"{system_ctx}\n\n## SessionStart Hook Context\n{session_hook_ctx}"
        return system_ctx, working_msgs, ""

    @staticmethod
    def _compose_outbound_user_message(
        user_message: str,
        *,
        turn_dynamic_ctx: str = "",
        prompt_hook_ctx: str = "",
    ) -> str:
        """Attach turn-local dynamic context / hook context to the current user message only."""
        parts = [p for p in (turn_dynamic_ctx, prompt_hook_ctx, user_message) if p]
        return "\n\n".join(parts) if parts else user_message

    @staticmethod
    def _format_tool_call_for_transcript(tc: ToolCall) -> dict[str, Any]:
        args: dict[str, Any] = {}
        if isinstance(tc.input, dict):
            if tc.name == "call_mcp_tool":
                srv = tc.input.get("server") or tc.input.get("ServerName")
                if srv:
                    args["ServerName"] = str(srv)
                tool = tc.input.get("tool") or tc.input.get("ToolName")
                if tool:
                    args["ToolName"] = str(tool)
            else:
                for key in ("path", "pattern", "command", "query", "url"):
                    if key in tc.input and tc.input[key] is not None:
                        args[key] = str(tc.input[key])[:200]
        return {"name": tc.name, "args": args}

    @staticmethod
    def _format_tool_actions_summary(
        tool_calls_transcript: list[dict[str, Any]],
        *,
        max_chars: int = 1200,
    ) -> str:
        """Build a compact, deduplicated summary of tool actions for cross-turn continuity."""
        if not tool_calls_transcript:
            return ""

        grouped: dict[str, list[str]] = {}
        for item in tool_calls_transcript:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            args = item.get("args") or {}
            if name == "call_mcp_tool":
                srv = str(args.get("ServerName") or "").strip()
                tool = str(args.get("ToolName") or "").strip()
                desc = f"{srv}.{tool}" if srv and tool else (tool or srv or "mcp")
            elif "path" in args:
                desc = str(args["path"]).strip()
            elif "command" in args:
                cmd = " ".join(str(args["command"]).split())
                desc = cmd[:100] + ("..." if len(cmd) > 100 else "")
            elif "query" in args:
                desc = str(args["query"]).strip()[:80]
            elif "url" in args:
                desc = str(args["url"]).strip()[:100]
            elif "pattern" in args:
                desc = str(args["pattern"]).strip()[:80]
            else:
                desc = ""

            bucket = grouped.setdefault(name, [])
            if desc and desc not in bucket:
                bucket.append(desc)
            elif not desc and not bucket:
                bucket.append("(called)")

        if not grouped:
            return ""

        lines = ["[Turn Tool Actions]"]
        for name, items in grouped.items():
            # Prioritize full visibility for mutating file operations; bound read/command noise
            limit = 12 if name in ("write_file", "edit_file") else (5 if name == "bash" else 6)
            shown = items[:limit]
            extra = len(items) - len(shown)
            joined = ", ".join(shown)
            if extra > 0:
                joined += f" (+{extra} more)"
            lines.append(f"- {name}: {joined}")

        summary = "\n".join(lines)
        if len(summary) > max_chars:
            summary = summary[: max_chars - 3].rstrip() + "..."
        return summary

    async def _persist_interrupted_sqlite_safe(
        self,
        conv_id: str,
        user_msg: str,
        interrupted_answer: str,
    ) -> None:
        try:
            await self._memory.sqlite.save(conv_id, "user", user_msg)
            await self._memory.sqlite.save(conv_id, "assistant", interrupted_answer)
        except Exception as e:
            logger.warning("Failed to persist interrupted turn to SQLite for conv=%s: %s", conv_id, e)

    def _persist_interrupted_turn(
        self,
        conv_id: str,
        user_message: str,
        partial_text: str,
        tool_calls_transcript: list[dict[str, Any]],
    ) -> None:
        """Preserve user prompt and partial progress when a stream is cancelled mid-turn."""
        parts = ["[Turn interrupted before completion]"]
        clean_partial = (partial_text or "").strip()
        if clean_partial:
            parts.append(clean_partial[-1200:])
        summary = self._format_tool_actions_summary(tool_calls_transcript)
        if summary:
            parts.append(summary)
        interrupted_answer = "\n\n".join(parts)

        # Synchronously update Tier-1 WorkingMemory & recent tool summary so next turn sees it immediately
        if summary and hasattr(self._memory, "record_turn_tool_summary"):
            self._memory.record_turn_tool_summary(conv_id, summary)
        self._memory.working.append(conv_id, CanonicalMessage(role="user", content=user_message))
        self._memory.working.append(conv_id, CanonicalMessage(role="assistant", content=interrupted_answer))

        # Persist to SQLite in a detached task so cancellation of the current task does not abort DB write
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                self._persist_interrupted_sqlite_safe(conv_id, user_message, interrupted_answer)
            )
        except RuntimeError:
            pass

    async def _summarize_on_max_iterations(
        self,
        conversation_id: str,
        system_ctx: str,
        messages: list[CanonicalMessage],
        tool_calls_transcript: list[dict[str, Any]],
        fallback_content: str = "",
        stop_reason: str = "",
    ) -> str:
        """Produce a clean handoff summary when the ReAct loop hits step ceiling or circuit breaker."""
        reason_line = (
            f"Execution stopped early due to safety circuit breaker: {stop_reason} "
            if stop_reason
            else "You have reached the maximum tool-call step limit for this turn. "
        )
        wrap_messages = list(messages)
        wrap_messages.append(
            CanonicalMessage(
                role="user",
                content=(
                    f"[SYSTEM] {reason_line}"
                    "Do NOT call any tools. Briefly summarize: "
                    "(1) what you have completed and which files were created/modified, and "
                    "(2) what remains to be done (or what blocker was hit) so the user can continue seamlessly."
                ),
            )
        )
        try:
            wrap_resp = await self._llm.chat(
                messages=wrap_messages,
                tools=None,
                system=system_ctx,
            )
            if wrap_resp and (wrap_resp.content or "").strip():
                return wrap_resp.content.strip()
        except Exception as e:
            logger.warning(
                "Max-iterations wrap-up summary call failed for conv=%s (falling back): %s",
                conversation_id,
                e,
            )

        clean_fallback = (fallback_content or "").strip()
        summary = self._format_tool_actions_summary(tool_calls_transcript)
        if clean_fallback:
            return clean_fallback
        if summary:
            header = (
                f"已触发防死循环熔断（{stop_reason}），以下是本轮已完成的操作记录：\n\n"
                if stop_reason
                else "已达到本轮最大工具调用步数上限，以下是本轮已完成的操作记录，你可以直接回复「继续」接着完成剩余部分：\n\n"
            )
            return f"{header}{summary}"
        return "I've reached my maximum number of steps. Let me provide what I have so far."

    async def _run_stop_hooks_safe(
        self,
        conv_id: str,
        user_message: str,
        final_answer: str,
        tool_count: int,
        tool_calls_summary: list[dict[str, Any]] | None = None,
    ) -> None:
        hm = self._tools.hook_manager
        if hm is None or not hm.enabled:
            return
        try:
            transcript_path = ""
            if hm.has_hooks("Stop") or hm.has_hooks("UserPromptSubmit"):
                transcript_path = await hm.append_turn_transcript(
                    conv_id,
                    user_message=user_message,
                    assistant_message=final_answer,
                    tool_calls=tool_calls_summary,
                )
            await hm.run_stop(
                conv_id,
                user_message=user_message,
                final_answer=final_answer,
                tool_count=tool_count,
                transcript_path=transcript_path,
            )
        except Exception as e:
            logger.warning("Stop hook error (fail-open): %s", e)

    def get_reasoning_effort(self) -> str:
        """Return active reasoning effort level (defaults to 'medium' if unsupported)."""
        return str(getattr(self._llm, "reasoning_effort", "medium"))

    async def set_reasoning_effort(self, effort: str, conv_id: str | None = None) -> str:
        """Change reasoning effort at runtime and persist to current conversation metadata."""
        setter = getattr(self._llm, "set_reasoning_effort", None)
        if not callable(setter):
            raise RuntimeError("Active LLM client does not support reasoning effort adjustment.")
        new_level = str(setter(effort))
        if self._settings_store is not None:
            try:
                await self._settings_store.set_dot("model.reasoningEffort", new_level)
            except Exception as e:
                logger.debug("Failed to persist reasoning_effort to settings.json: %s", e)
        if conv_id:
            try:
                await self._memory.sqlite.update_conversation_meta(conv_id, reasoning_effort=new_level)
            except Exception as e:
                logger.debug("Failed to persist reasoning_effort for conv=%s: %s", conv_id, e)
        return new_level

    async def get_context_usage(self, conv_id: str) -> ContextUsage | None:
        """Inspect current context window occupancy for conv_id."""
        if self._compactor is None:
            return None
        return await self._compactor.inspect_usage(conv_id)

    async def compact_context(self, conv_id: str, focus: str = "", force: bool = True) -> CompactResult:
        """Trigger context compaction for conv_id."""
        if self._compactor is None:
            raise RuntimeError("Context compactor is not configured on this agent.")
        return await self._compactor.compact(conv_id=conv_id, focus=focus, force=force)

    async def run(
        self,
        user_message: str,
        conversation_id: str,
    ) -> CanonicalMessage:
        """Execute a full agent turn with ReAct loop.

        Args:
            user_message: User's input message.
            conversation_id: Conversation identifier for isolation.

        Returns:
            Final CanonicalMessage with verified response.
        """
        try:
            return await self._run_inner(user_message, conversation_id)
        except Exception as e:
            # NEVER crash the agent — degrade gracefully
            logger.error("Agent run failed: %s", e, exc_info=True)
            error_response = f"I'm sorry, I encountered an error: {type(e).__name__}. Please try again."
            return CanonicalMessage(role="assistant", content=error_response)
        finally:
            # Always clean up per-turn tracking to prevent memory leak
            self._detector.reset_all(conversation_id)

    async def _execute_single_tool(
        self,
        conversation_id: str,
        tc: ToolCall,
    ) -> str:
        """Execute a single tool call with loop-detection and retry policy."""
        self._detector.record(conversation_id, tc.name, tc.input)
        if self._detector.should_intervene(conversation_id):
            self._detector.record_intervention(conversation_id)
            intervention = self._detector.get_intervention_message(conversation_id)
            self._detector.reset(conversation_id)
            return intervention

        # Deterministic filesystem errors & slow network/shell errors should not retry blindly
        slow_tools = {"web_search", "web_fetch", "bash"}
        fs_tools = {"read_file", "write_file", "edit_file", "find_files", "grep_search"}
        max_tool_retries = 0 if tc.name in fs_tools else (1 if tc.name in slow_tools else 2)
        result = ""
        for attempt in range(max_tool_retries + 1):
            result = await self._tools.execute(
                tc.name,
                tc.input,
                conv_id=conversation_id,
                tool_call_id=tc.id,
            )
            if (
                not result.startswith("ERROR:")
                or result.startswith("ERROR: [POLICY_BLOCKED]")
                or "timed out" in result.lower()
                or "HTTP 4" in result
            ):
                break
            logger.warning(
                "Tool '%s' failed (attempt %d/%d): %s",
                tc.name, attempt + 1, max_tool_retries + 1, result[:200],
            )
            if attempt < max_tool_retries:
                logger.info("Retrying tool '%s'...", tc.name)

        ok = not result.startswith("ERROR:")
        self._detector.record_tool_outcome(conversation_id, ok=ok)
        if ok:
            self._record_tool_file_activity(conversation_id, tc)
        return result

    def _record_tool_file_activity(self, conv_id: str, tc: ToolCall) -> None:
        """Feed Layer 4 active-files roster whenever read_file / edit_file / write_file succeeds."""
        if tc.name not in ("read_file", "edit_file", "write_file"):
            return
        if not hasattr(self._memory, "record_file_activity"):
            return
        inp = tc.input or {}
        path = str(inp.get("path") or "").strip()
        if not path:
            return
        action = tc.name.replace("_file", "")
        detail = ""
        if tc.name == "read_file":
            offset = inp.get("offset")
            limit = inp.get("limit")
            if offset is not None or limit is not None:
                start = int(offset or 1)
                span = int(limit or 200)
                detail = f"lines {start}-{start + span - 1}"
        self._memory.record_file_activity(conv_id, path, action, detail)

    def _run_in_loop_microcompact(
        self,
        conversation_id: str,
        system_ctx: str,
        messages: list[CanonicalMessage],
    ) -> MicrocompactResult | None:
        """Layer 2 + Layer 3 in-loop watermark guard before subsequent ReAct LLM calls."""
        if self._microcompactor is None:
            return None
        ctx_window = (
            self._compactor.context_window_tokens
            if self._compactor is not None
            else 131072
        )
        tools_tokens = (
            self._compactor._estimate_tools_tokens()
            if self._compactor is not None
            else 0
        )
        base_overhead = estimate_tokens(system_ctx) + tools_tokens
        measured = self._memory.get_last_prompt_tokens(conversation_id)
        return self._microcompactor.maybe_compact(
            messages,
            context_window_tokens=ctx_window,
            base_overhead_tokens=base_overhead,
            measured_prompt_tokens=measured,
            conv_id=conversation_id,
        )

    async def _run_inner(
        self,
        user_message: str,
        conversation_id: str,
    ) -> CanonicalMessage:
        """Inner ReAct loop implementation."""
        # Auto-compact check (>= 92% threshold)
        if self._compactor is not None:
            usage = await self._compactor.inspect_usage(conversation_id, pending_user_message=user_message)
            if usage.should_auto_compact:
                logger.info(
                    "Auto-compact triggered for conv=%s (%.1f%% >= %.1f%%)",
                    conversation_id,
                    usage.ratio * 100,
                    usage.threshold * 100,
                )
                await self._compactor.compact(conversation_id, force=False)

        # Assemble KV-cache-safe context (pinned static system prefix + turn-local dynamic tail)
        session_hook_ctx = await self._ensure_session_started(conversation_id)
        system_ctx, working_msgs, turn_dynamic_ctx = await self._assemble_turn_context(
            conversation_id, user_message, session_hook_ctx=session_hook_ctx,
        )

        # Per-turn UserPromptSubmit / PreInvocation hooks (turn-local injection preserves KV prefix cache)
        prompt_hook_ctx = await self._run_user_prompt_hooks_safe(conversation_id, user_message)
        outbound_user_message = self._compose_outbound_user_message(
            user_message,
            turn_dynamic_ctx=turn_dynamic_ctx,
            prompt_hook_ctx=prompt_hook_ctx,
        )

        # Build initial messages
        messages: list[CanonicalMessage] = list(working_msgs)
        messages.append(CanonicalMessage(role="user", content=outbound_user_message))

        tool_results_collected: list[str] = []
        tool_calls_transcript: list[dict[str, Any]] = []
        tool_specs = self._tools.specs()

        # Defensive guard — config validates this, but defense in depth
        effective_max = max(self._max_iterations, 1)
        total_segments = 1 + (self._max_auto_continuations if self._auto_continue else 0)
        draft_answer = ""
        response: LLMResponse | None = None
        completed = False
        circuit_reason: str | None = None
        total_step = 0

        # ── Segmented Auto-Continue ReAct Loop ───────────────────────
        for segment in range(total_segments):
            if segment > 0:
                self._run_in_loop_microcompact(conversation_id, system_ctx, messages)
                messages.append(
                    CanonicalMessage(
                        role="user",
                        content=(
                            f"[SYSTEM] Auto-continuation checkpoint {segment}/{total_segments - 1} "
                            f"(step {total_step}). Keep working autonomously until the task is complete; "
                            "do not stop prematurely."
                        ),
                    )
                )
                logger.info(
                    "Auto-continuing ReAct loop segment %d/%d for conv=%s (step=%d)",
                    segment + 1,
                    total_segments,
                    conversation_id,
                    total_step,
                )

            for iteration in range(effective_max):
                total_step += 1
                logger.info(
                    "ReAct iteration %d/%d (seg %d/%d) for conv=%s",
                    iteration + 1,
                    effective_max,
                    segment + 1,
                    total_segments,
                    conversation_id,
                )

                # Layer 2 in-loop KV-aware microcompact (only mutates past hysteresis watermark)
                if total_step > 1:
                    self._run_in_loop_microcompact(conversation_id, system_ctx, messages)

                # Call LLM
                response = await self._llm.chat(
                    messages=messages,
                    tools=tool_specs if tool_specs else None,
                    system=system_ctx,
                )
                if getattr(response, "prompt_tokens", 0) > 0:
                    self._memory.record_prompt_tokens(conversation_id, response.prompt_tokens)

                if response.stop_reason == "end_turn" or not response.tool_calls:
                    # LLM decided to respond — exit loop
                    draft_answer = response.content or ""

                    # Append assistant message to history
                    messages.append(CanonicalMessage(
                        role="assistant",
                        content=draft_answer,
                        tool_calls=response.tool_calls or None,
                    ))
                    completed = True
                    break
                else:
                    # LLM wants to use tools
                    messages.append(CanonicalMessage(
                        role="assistant",
                        content=response.content or None,
                        tool_calls=response.tool_calls,
                    ))

                    # Execute each tool call and collect results
                    for tc in response.tool_calls:
                        tool_calls_transcript.append(self._format_tool_call_for_transcript(tc))
                        result = await self._execute_single_tool(conversation_id, tc)
                        tool_results_collected.append(result)

                        # Add tool_result matched by ID (NOT position)
                        messages.append(CanonicalMessage(
                            role="tool_result",
                            content=result,
                            tool_call_id=tc.id,
                        ))

                    circuit_reason = self._detector.should_trip_circuit(conversation_id)
                    if circuit_reason:
                        logger.warning(
                            "Circuit breaker tripped for conv=%s at step %d: %s",
                            conversation_id,
                            total_step,
                            circuit_reason,
                        )
                        break

            if completed or circuit_reason:
                break

        if not completed:
            # Step ceiling or circuit breaker reached — synthesize a structured handoff summary
            draft_answer = await self._summarize_on_max_iterations(
                conversation_id=conversation_id,
                system_ctx=system_ctx,
                messages=messages,
                tool_calls_transcript=tool_calls_transcript,
                fallback_content=(response.content or "") if response else "",
                stop_reason=circuit_reason or "",
            )

        # ── Verification (MUST await — blocking) ─────────────────────
        profile = await self._memory.markdown.get_profile()
        verification = await self._verifier.verify(
            question=user_message,
            answer=draft_answer,
            tool_results=tool_results_collected,
            profile=profile,
            available_tools=self._tools.list_tools(),
        )

        # Use revised answer ONLY when verifier marks draft invalid with a clean revision
        revised = verification.revised_answer if not verification.is_valid else None
        final_answer = revised or draft_answer
        if revised:
            logger.info("Verifier revised answer for conv=%s", conversation_id)

        tool_summary = self._format_tool_actions_summary(tool_calls_transcript)
        if tool_summary and hasattr(self._memory, "record_turn_tool_summary"):
            self._memory.record_turn_tool_summary(conversation_id, tool_summary)

        # ── Memory Persistence & Stop Hooks (fire-and-forget AFTER verify) ──
        asyncio.create_task(
            self._memory.after_turn(
                conversation_id,
                user_message,
                final_answer,
                tool_summary=tool_summary,
            )
        )
        asyncio.create_task(
            self._run_stop_hooks_safe(
                conversation_id,
                user_message,
                final_answer,
                len(tool_results_collected),
                tool_calls_transcript,
            )
        )

        return CanonicalMessage(role="assistant", content=final_answer)

    async def run_stream(
        self,
        user_message: str,
        conversation_id: str,
    ) -> AsyncIterator[AgentEvent]:
        """Execute a full agent turn while streaming thinking, tools, and content.

        Preserves the exact H5 main-chain ordering:
        1. ReAct loop streams thinking/content/tool events -> produces draft_answer
        2. await verifier.verify() — BLOCKING (emits 'revised' if corrected)
        3. asyncio.create_task(memory.after_turn()) — FIRE-AND-FORGET with final_answer
        4. Emit final 'done' event
        """
        try:
            async for event in self._run_stream_inner(user_message, conversation_id):
                yield event
        except asyncio.CancelledError:
            logger.info("Agent stream cancelled for conv=%s", conversation_id)
            raise
        except Exception as e:
            logger.error("Agent stream failed: %s", e, exc_info=True)
            error_response = f"I'm sorry, I encountered an error: {type(e).__name__}. Please try again."
            yield AgentEvent(type="error", data={"message": error_response})
            yield AgentEvent(
                type="done",
                data={"conversation_id": conversation_id, "content": error_response, "revised": False},
            )
        finally:
            self._detector.reset_all(conversation_id)

    async def _run_stream_inner(
        self,
        user_message: str,
        conversation_id: str,
    ) -> AsyncIterator[AgentEvent]:
        """Inner streaming ReAct loop implementation."""
        # Auto-compact check (>= 92% threshold)
        if self._compactor is not None:
            usage = await self._compactor.inspect_usage(conversation_id, pending_user_message=user_message)
            if usage.should_auto_compact:
                logger.info(
                    "Auto-compact triggered for conv=%s (%.1f%% >= %.1f%%)",
                    conversation_id,
                    usage.ratio * 100,
                    usage.threshold * 100,
                )
                yield AgentEvent(
                    type="status",
                    data={
                        "phase": "compacting",
                        "percent": round(usage.ratio * 100, 1),
                        "threshold_percent": round(usage.threshold * 100, 1),
                    },
                )
                compact_res = await self._compactor.compact(conversation_id, force=False)
                yield AgentEvent(type="compact", data=compact_res.to_dict())

        tool_results_collected: list[str] = []
        tool_calls_transcript: list[dict[str, Any]] = []
        partial_content_parts: list[str] = []
        turn_persisted = False

        try:
            session_hook_ctx = await self._ensure_session_started(conversation_id)
            system_ctx, working_msgs, turn_dynamic_ctx = await self._assemble_turn_context(
                conversation_id, user_message, session_hook_ctx=session_hook_ctx,
            )

            # Per-turn UserPromptSubmit / PreInvocation hooks (turn-local injection preserves KV prefix cache)
            hm = self._tools.hook_manager
            if hm is not None and hm.has_hooks("UserPromptSubmit"):
                yield AgentEvent(type="status", data={"phase": "recalling_memory"})
            prompt_hook_ctx = await self._run_user_prompt_hooks_safe(conversation_id, user_message)
            outbound_user_message = self._compose_outbound_user_message(
                user_message,
                turn_dynamic_ctx=turn_dynamic_ctx,
                prompt_hook_ctx=prompt_hook_ctx,
            )

            messages: list[CanonicalMessage] = list(working_msgs)
            messages.append(CanonicalMessage(role="user", content=outbound_user_message))

            tool_specs = self._tools.specs()

            effective_max = max(self._max_iterations, 1)
            total_segments = 1 + (self._max_auto_continuations if self._auto_continue else 0)
            draft_answer = ""
            response: LLMResponse | None = None
            supports_stream = callable(getattr(self._llm, "chat_stream", None))
            completed = False
            circuit_reason: str | None = None
            total_step = 0

            # ── Segmented Auto-Continue Streaming ReAct Loop ─────────────
            for segment in range(total_segments):
                if segment > 0:
                    mc_res = self._run_in_loop_microcompact(conversation_id, system_ctx, messages)
                    if mc_res is not None and mc_res.applied:
                        yield AgentEvent(type="compact", data=mc_res.to_dict())
                    yield AgentEvent(
                        type="status",
                        data={
                            "phase": "continuing",
                            "continuation": segment,
                            "max_continuations": total_segments - 1,
                            "step": total_step,
                        },
                    )
                    messages.append(
                        CanonicalMessage(
                            role="user",
                            content=(
                                f"[SYSTEM] Auto-continuation checkpoint {segment}/{total_segments - 1} "
                                f"(step {total_step}). Keep working autonomously until the task is complete; "
                                "do not stop prematurely."
                            ),
                        )
                    )
                    logger.info(
                        "Auto-continuing stream ReAct segment %d/%d for conv=%s (step=%d)",
                        segment + 1,
                        total_segments,
                        conversation_id,
                        total_step,
                    )

                for iteration in range(effective_max):
                    total_step += 1
                    step_num = total_step
                    logger.info(
                        "ReAct stream iteration %d/%d (seg %d/%d) for conv=%s",
                        iteration + 1,
                        effective_max,
                        segment + 1,
                        total_segments,
                        conversation_id,
                    )

                    # Layer 2 in-loop KV-aware microcompact (only mutates past hysteresis watermark)
                    if total_step > 1:
                        mc_res = self._run_in_loop_microcompact(conversation_id, system_ctx, messages)
                        if mc_res is not None and mc_res.applied:
                            yield AgentEvent(type="compact", data=mc_res.to_dict())

                    response = None
                    if supports_stream:
                        async for chunk in self._llm.chat_stream(
                            messages=messages,
                            tools=tool_specs if tool_specs else None,
                            system=system_ctx,
                        ):
                            if chunk.type == "thinking" and chunk.delta:
                                yield AgentEvent(type="thinking", delta=chunk.delta, data={"iteration": step_num})
                            elif chunk.type == "content" and chunk.delta:
                                partial_content_parts.append(chunk.delta)
                                yield AgentEvent(type="content", delta=chunk.delta, data={"iteration": step_num})
                            elif chunk.type == "done":
                                response = chunk.response
                    else:
                        # Graceful fallback for non-streaming / mock LLMClient implementations
                        response = await self._llm.chat(
                            messages=messages,
                            tools=tool_specs if tool_specs else None,
                            system=system_ctx,
                        )
                        if getattr(response, "thinking", ""):
                            yield AgentEvent(type="thinking", delta=response.thinking, data={"iteration": step_num})
                        if (response.stop_reason == "end_turn" or not response.tool_calls) and response.content:
                            partial_content_parts.append(response.content)
                            yield AgentEvent(type="content", delta=response.content, data={"iteration": step_num})

                    if response is None:
                        response = LLMResponse(content="", stop_reason="end_turn")
                    if getattr(response, "prompt_tokens", 0) > 0:
                        self._memory.record_prompt_tokens(conversation_id, response.prompt_tokens)

                    if response.stop_reason == "end_turn" or not response.tool_calls:
                        draft_answer = response.content or ""
                        messages.append(CanonicalMessage(
                            role="assistant",
                            content=draft_answer,
                            tool_calls=response.tool_calls or None,
                        ))
                        completed = True
                        break
                    else:
                        messages.append(CanonicalMessage(
                            role="assistant",
                            content=response.content or None,
                            tool_calls=response.tool_calls,
                        ))

                        for tc in response.tool_calls:
                            tool_calls_transcript.append(self._format_tool_call_for_transcript(tc))
                            yield AgentEvent(
                                type="tool_call",
                                data={"name": tc.name, "input": tc.input, "tool_call_id": tc.id, "iteration": step_num},
                            )
                            result = await self._execute_single_tool(conversation_id, tc)
                            tool_results_collected.append(result)
                            yield AgentEvent(
                                type="tool_result",
                                data={
                                    "name": tc.name,
                                    "tool_call_id": tc.id,
                                    "ok": not result.startswith("ERROR:"),
                                    "preview": result[:240],
                                    "iteration": step_num,
                                },
                            )
                            messages.append(CanonicalMessage(
                                role="tool_result",
                                content=result,
                                tool_call_id=tc.id,
                            ))

                        circuit_reason = self._detector.should_trip_circuit(conversation_id)
                        if circuit_reason:
                            logger.warning(
                                "Circuit breaker tripped in stream for conv=%s at step %d: %s",
                                conversation_id,
                                total_step,
                                circuit_reason,
                            )
                            break

                if completed or circuit_reason:
                    break

            if not completed:
                prev_content = (response.content or "").strip() if response else ""
                draft_answer = await self._summarize_on_max_iterations(
                    conversation_id=conversation_id,
                    system_ctx=system_ctx,
                    messages=messages,
                    tool_calls_transcript=tool_calls_transcript,
                    fallback_content=prev_content,
                    stop_reason=circuit_reason or "",
                )
                if draft_answer and draft_answer != prev_content:
                    prefix = "\n\n" if partial_content_parts else ""
                    partial_content_parts.append(f"{prefix}{draft_answer}")
                    yield AgentEvent(
                        type="content",
                        delta=f"{prefix}{draft_answer}",
                        data={"iteration": total_step},
                    )

            # ── Verification (MUST await — blocking, H5 invariant) ───────
            yield AgentEvent(type="status", data={"phase": "verifying"})
            profile = await self._memory.markdown.get_profile()
            verification = await self._verifier.verify(
                question=user_message,
                answer=draft_answer,
                tool_results=tool_results_collected,
                profile=profile,
                available_tools=self._tools.list_tools(),
            )

            revised = verification.revised_answer if not verification.is_valid else None
            final_answer = revised or draft_answer
            if revised:
                logger.info("Verifier revised streamed answer for conv=%s", conversation_id)
                yield AgentEvent(
                    type="revised",
                    data={"content": final_answer, "issues": verification.issues},
                )

            tool_summary = self._format_tool_actions_summary(tool_calls_transcript)
            if tool_summary and hasattr(self._memory, "record_turn_tool_summary"):
                self._memory.record_turn_tool_summary(conversation_id, tool_summary)

            # ── Memory Persistence & Stop Hooks (fire-and-forget AFTER verify) ──
            turn_persisted = True
            asyncio.create_task(
                self._memory.after_turn(
                    conversation_id,
                    user_message,
                    final_answer,
                    tool_summary=tool_summary,
                )
            )
            asyncio.create_task(
                self._run_stop_hooks_safe(
                    conversation_id,
                    user_message,
                    final_answer,
                    len(tool_results_collected),
                    tool_calls_transcript,
                )
            )
        except asyncio.CancelledError:
            if not turn_persisted:
                self._persist_interrupted_turn(
                    conversation_id,
                    user_message,
                    "".join(partial_content_parts),
                    tool_calls_transcript,
                )
            raise

        done_data: dict[str, Any] = {
            "conversation_id": conversation_id,
            "content": final_answer,
            "revised": bool(revised),
            "effort": self.get_reasoning_effort(),
        }
        if self._compactor is not None:
            try:
                post_usage = await self._compactor.inspect_usage(
                    conversation_id, pending_user_message=f"{user_message}\n{final_answer}",
                )
                done_data["context"] = post_usage.to_dict()
            except Exception:
                pass

        yield AgentEvent(type="done", data=done_data)
