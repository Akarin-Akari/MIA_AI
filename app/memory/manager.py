"""Memory manager — orchestrates all three memory tiers.

Provides unified interface for the Agent to interact with memory:
- get_context(): Assembles system context + working messages for LLM
- after_turn(): Persists messages and extracts facts (fire-and-forget)

CRITICAL ORDERING:
- after_turn() persists the FINAL answer (post-verifier), NOT the initial draft
- Fact extraction uses asyncio.create_task (fire-and-forget, non-blocking)

Context Assembly Strategy (priority-based budget allocation):
- P0: System prompt — fixed cost, never trimmed
- P1: User profile — compact, rarely trimmed
- P2: RAG results — 60% of variable budget, trimmed by score
- P3: Known facts — 40% of variable budget, trimmed oldest-first
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.llm.base import CanonicalMessage, LLMClient
from app.memory.markdown_store import MarkdownMemory
from app.memory.retriever import Retriever
from app.memory.sqlite_store import SQLiteStore
from app.memory.working import WorkingMemory
from app.paths import resolve_prompt_file

logger = logging.getLogger(__name__)

# Safety buffer to prevent off-by-one overflow in context assembly
_BUDGET_SAFETY_BUFFER = 200


class MemoryManager:
    """Orchestrates Working + Markdown + SQLite + Retriever memory tiers.

    Attributes:
        working: Tier 1 in-memory conversation buffer.
        markdown: Tier 2 file-based profile and facts.
        sqlite: Tier 3 persistent message and fact storage.
        retriever: RAG retriever (FTS5 by default, NoOp fallback).
    """

    def __init__(
        self,
        working: WorkingMemory,
        markdown: MarkdownMemory,
        sqlite: SQLiteStore,
        retriever: Retriever,
        llm_client: LLMClient | None = None,
        skill_index_provider: Callable[[], str] | None = None,
        mcp_catalog_provider: Callable[[], str] | None = None,
        rules_provider: Callable[[], str] | None = None,
        style_provider: Callable[[], str] | None = None,
    ) -> None:
        self.working = working
        self.markdown = markdown
        self.sqlite = sqlite
        self.retriever = retriever
        self._llm_client = llm_client  # For LLM-based fact extraction
        self._skill_index_provider = skill_index_provider
        self._mcp_catalog_provider = mcp_catalog_provider
        self._rules_provider = rules_provider
        self._style_provider = style_provider
        # Per-conversation runtime state for compacted summary, measured prompt tokens & active files
        self._summaries: dict[str, str] = {}
        self._last_prompt_tokens: dict[str, int] = {}
        self._active_files: dict[str, list[dict[str, str]]] = {}
        self._recent_tool_actions: dict[str, str] = {}
        # Session-pinned immutable system prefix (messages[0]) + baseline section snapshots.
        # Keeps messages[0] byte-identical across turns so prefix KV caches over the full
        # conversation history survive permission/style/rules/RAG/facts updates mid-session.
        self._pinned_system_prefix: dict[str, str] = {}
        self._pinned_sections: dict[str, dict[str, str]] = {}

    def invalidate_pinned_prefix(self, conv_id: str | None = None) -> None:
        """Clear cached immutable system prefix for one or all conversations."""
        if conv_id is None:
            self._pinned_system_prefix.clear()
            self._pinned_sections.clear()
        else:
            self._pinned_system_prefix.pop(conv_id, None)
            self._pinned_sections.pop(conv_id, None)

    def set_skill_index_provider(self, provider: Callable[[], str] | None) -> None:
        """Attach or replace the optional skill index prompt provider."""
        self._skill_index_provider = provider

    def set_mcp_catalog_provider(self, provider: Callable[[], str] | None) -> None:
        """Attach or replace the optional lazy MCP catalog prompt provider."""
        self._mcp_catalog_provider = provider

    def set_rules_provider(self, provider: Callable[[], str] | None) -> None:
        """Attach or replace the optional rules layer prompt provider."""
        self._rules_provider = provider

    def set_style_provider(self, provider: Callable[[], str] | None) -> None:
        """Attach or replace the optional output style prompt provider."""
        self._style_provider = provider

    def get_summary(self, conv_id: str) -> str:
        """Return cached compacted summary for a conversation."""
        return self._summaries.get(conv_id, "")

    def get_last_prompt_tokens(self, conv_id: str) -> int:
        """Return last real prompt_tokens reported by the LLM for conv_id."""
        return self._last_prompt_tokens.get(conv_id, 0)

    def record_file_activity(
        self,
        conv_id: str,
        path: str,
        action: str,
        detail: str = "",
        *,
        max_files: int = 5,
    ) -> None:
        """Track the Top-N most recently read/edited/written files for Post-Compact recovery (Layer 4)."""
        clean_path = (path or "").strip()
        if not clean_path or "tool_outputs/" in clean_path.replace("\\", "/"):
            return
        entries = self._active_files.setdefault(conv_id, [])
        norm = clean_path.replace("\\", "/")
        entries[:] = [e for e in entries if e.get("path") != norm]
        entries.insert(0, {"path": norm, "action": action.strip(), "detail": detail.strip()[:80]})
        if len(entries) > max_files:
            del entries[max_files:]

    def get_active_files(self, conv_id: str) -> list[dict[str, str]]:
        """Return recent active working files for conv_id (newest first)."""
        return [dict(e) for e in self._active_files.get(conv_id, [])]

    def format_active_files_roster(self, conv_id: str, *, max_chars: int = 1200) -> str:
        """Format a compact Post-Compact active-files roster (paths + actions only, never raw dumps)."""
        entries = self._active_files.get(conv_id, [])
        if not entries:
            return ""
        lines = ["## Active Working Files (Recently Touched)"]
        for item in entries:
            detail = f", {item['detail']}" if item.get("detail") else ""
            lines.append(f"- `{item['path']}` ({item['action']}{detail})")
        text = "\n".join(lines)
        return text[:max_chars]

    def record_turn_tool_summary(self, conv_id: str, summary: str) -> None:
        """Store compact summary of tool actions from the most recent turn for cross-turn continuity."""
        clean = (summary or "").strip()
        if clean:
            self._recent_tool_actions[conv_id] = clean

    def get_turn_tool_summary(self, conv_id: str) -> str:
        """Return compact summary of recent tool actions for conv_id."""
        return self._recent_tool_actions.get(conv_id, "")

    def record_prompt_tokens(self, conv_id: str, prompt_tokens: int) -> None:
        """Record measured prompt tokens in memory and persist asynchronously."""
        if prompt_tokens <= 0:
            return
        self._last_prompt_tokens[conv_id] = int(prompt_tokens)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                self._persist_prompt_tokens_safe(conv_id, int(prompt_tokens))
            )
        except RuntimeError:
            pass

    async def _persist_prompt_tokens_safe(self, conv_id: str, prompt_tokens: int) -> None:
        try:
            await self.sqlite.update_conversation_meta(conv_id, last_prompt_tokens=prompt_tokens)
        except Exception as e:
            logger.debug("Failed to persist prompt_tokens for conv=%s: %s", conv_id, e)

    async def ensure_loaded(self, conv_id: str) -> None:
        """Hydrate WorkingMemory and compacted summary from SQLite if not yet in memory."""
        if self.working.has_conversation(conv_id) or conv_id in self._summaries:
            return
        try:
            conv = await self.sqlite.get_conversation(conv_id)
            if not conv:
                return
            await self.restore_conversation(conv_id)
        except Exception as e:
            logger.warning("Lazy restore failed for conv=%s (non-fatal): %s", conv_id, e)

    async def restore_conversation(self, conv_id: str) -> dict[str, Any] | None:
        """Hydrate a conversation from SQLite into WorkingMemory and summary cache."""
        conv = await self.sqlite.get_conversation(conv_id)
        if conv is None:
            return None

        after_id = int(conv.get("compacted_before_id") or 0)
        rows = await self.sqlite.get_active_history(conv_id, after_id=after_id, limit=200)
        restored_msgs = [
            CanonicalMessage(role=row["role"], content=row["content"])
            for row in rows
            if row.get("role") in ("user", "assistant")
        ]
        self.working.replace(conv_id, restored_msgs)

        summary = conv.get("summary") or ""
        if summary:
            self._summaries[conv_id] = summary
        else:
            self._summaries.pop(conv_id, None)

        last_tokens = int(conv.get("last_prompt_tokens") or 0)
        if last_tokens > 0:
            self._last_prompt_tokens[conv_id] = last_tokens

        # Restore most recent tool-action summary persisted in message metadata
        restored_tool_summary = ""
        for row in reversed(rows):
            meta = row.get("metadata")
            if isinstance(meta, dict) and meta.get("tool_summary"):
                restored_tool_summary = str(meta["tool_summary"]).strip()
                break
        if restored_tool_summary:
            self._recent_tool_actions[conv_id] = restored_tool_summary
        else:
            self._recent_tool_actions.pop(conv_id, None)

        self.invalidate_pinned_prefix(conv_id)

        conv_out = dict(conv)
        conv_out["restored_messages"] = len(restored_msgs)
        return conv_out

    async def set_compaction_state(
        self,
        conv_id: str,
        summary: str,
        recent_messages: list[CanonicalMessage],
        compacted_before_id: int,
    ) -> None:
        """Atomically update WorkingMemory, summary cache, and SQLite compaction checkpoint."""
        self._summaries[conv_id] = summary
        self._last_prompt_tokens.pop(conv_id, None)
        self.invalidate_pinned_prefix(conv_id)
        self.working.replace(conv_id, recent_messages)
        await self.sqlite.save_compaction(
            conv_id=conv_id,
            summary=summary,
            compacted_before_id=compacted_before_id,
            last_prompt_tokens=0,
        )

    # ── Context Assembly (Priority-Based Budget & KV-Stable Prefix) ──

    async def _collect_context_sections(
        self,
        conv_id: str,
        query: str = "",
        max_chars: int = 4000,
        top_k_facts: int = 5,
    ) -> dict[str, str]:
        """Collect all system and dynamic context sections under priority budget."""
        # ── P0: System Prompt (fixed, never trimmed) ─────────────────
        system_prompt = ""
        system_prompt_path = resolve_prompt_file("system.md", memory_dir=self.markdown._memory_dir)
        if system_prompt_path is not None and system_prompt_path.exists():
            system_prompt = system_prompt_path.read_text(encoding="utf-8")

        # ── P1: Profile (compact, rarely needs trimming) ─────────────
        profile_section = self._build_profile_section(
            await self.markdown.get_profile()
        )

        # ── Budget calculation ───────────────────────────────────────
        fixed_cost = len(system_prompt) + len(profile_section)
        variable_budget = max(0, max_chars - fixed_cost - _BUDGET_SAFETY_BUFFER)

        # ── P2: RAG Results (60% of variable budget) ─────────────────
        rag_budget = int(variable_budget * 0.6)
        rag_section = ""
        if query:
            rag_section = await self._build_rag_section(query, rag_budget)

        # ── P3: Facts (40% of variable budget, newest kept first) ────
        facts_budget = int(variable_budget * 0.4)
        facts_section = await self._build_facts_section(top_k_facts, facts_budget)

        # ── Output Style & Persona Layer ─────────────────────────────
        style_section = ""
        if self._style_provider is not None:
            try:
                style_section = self._style_provider() or ""
            except Exception as e:
                logger.warning("Style provider failed (non-fatal): %s", e)

        # ── Rules & Permission Guardrails Layer ──────────────────────
        rules_section = ""
        if self._rules_provider is not None:
            try:
                rules_section = self._rules_provider() or ""
            except Exception as e:
                logger.warning("Rules provider failed (non-fatal): %s", e)

        # ── Installed Skills Index (lightweight progressive disclosure)
        skills_section = ""
        if self._skill_index_provider is not None:
            try:
                skills_section = self._skill_index_provider() or ""
            except Exception as e:
                logger.warning("Skill index provider failed (non-fatal): %s", e)

        # ── Deferred MCP Tools L1 Catalog (static prefix for KV cache reuse)
        mcp_catalog_section = ""
        if self._mcp_catalog_provider is not None:
            try:
                mcp_catalog_section = self._mcp_catalog_provider() or ""
            except Exception as e:
                logger.warning("MCP catalog provider failed (non-fatal): %s", e)

        # ── Compacted Summary Checkpoint (if conversation was compacted)
        summary_section = ""
        summary_text = self._summaries.get(conv_id, "").strip()
        if summary_text:
            summary_section = f"## Compacted Conversation Summary\n{summary_text}"

        # ── Recent Turn Tool Actions (cross-turn continuity without polluting assistant text)
        tool_actions_section = ""
        tool_actions_text = self._recent_tool_actions.get(conv_id, "").strip()
        if tool_actions_text:
            tool_actions_section = f"## Recent Turn Tool Actions\n{tool_actions_text}"

        return {
            "system_prompt": system_prompt,
            "style": style_section,
            "skills": skills_section,
            "mcp_catalog": mcp_catalog_section,
            "profile": profile_section,
            "rag": rag_section,
            "facts": facts_section,
            "summary": summary_section,
            "tool_actions": tool_actions_section,
            "rules": rules_section,
        }

    async def get_context(
        self,
        conv_id: str,
        query: str = "",
        max_chars: int = 4000,
        top_k_facts: int = 5,
        history_limit: int = 50,
    ) -> tuple[str, list[CanonicalMessage]]:
        """Assemble full context snapshot (used for inspection, compaction, and diagnostics)."""
        await self.ensure_loaded(conv_id)
        sec = await self._collect_context_sections(
            conv_id, query=query, max_chars=max_chars, top_k_facts=top_k_facts,
        )
        sections = [
            s
            for s in [
                sec["system_prompt"],
                sec["style"],
                sec["skills"],
                sec["mcp_catalog"],
                sec["profile"],
                sec["rag"],
                sec["facts"],
                sec["summary"],
                sec["tool_actions"],
                sec["rules"],
            ]
            if s
        ]
        system_ctx = "\n\n".join(sections)

        working_msgs = self.working.get_messages(conv_id)
        if len(working_msgs) > history_limit:
            working_msgs = working_msgs[-history_limit:]

        return system_ctx, working_msgs

    async def get_context_for_turn(
        self,
        conv_id: str,
        query: str = "",
        max_chars: int = 4000,
        top_k_facts: int = 5,
        history_limit: int = 50,
        session_hook_ctx: str = "",
    ) -> tuple[str, list[CanonicalMessage], str]:
        """Assemble KV-cache-safe context for an active LLM turn.

        Returns `(pinned_system_ctx, working_msgs, turn_dynamic_ctx)`:
        - `pinned_system_ctx` (`messages[0]`) is frozen on the first turn of a
          conversation (and refreshed only on compaction or restore) so prefix
          KV caches across `messages[0..k-1]` are NEVER invalidated by mid-session
          permission switches, style/rule edits, background fact updates, or RAG.
        - `turn_dynamic_ctx` carries per-turn RAG, recent tool actions, and any
          runtime config deltas (e.g. permission tier change) as a turn-local
          `<system-reminder>` block appended to the latest user message only.
        """
        await self.ensure_loaded(conv_id)
        sec = await self._collect_context_sections(
            conv_id, query=query, max_chars=max_chars, top_k_facts=top_k_facts,
        )
        session_hook_section = (
            f"## SessionStart Hook Context\n{session_hook_ctx.strip()}"
            if session_hook_ctx and session_hook_ctx.strip()
            else ""
        )

        # Static baseline keys pinned into messages[0] on first turn
        baseline_keys = (
            "system_prompt",
            "style",
            "skills",
            "mcp_catalog",
            "profile",
            "facts",
            "summary",
            "rules",
        )
        current_baseline = {k: sec[k] for k in baseline_keys}
        current_baseline["session_hook"] = session_hook_section

        if conv_id not in self._pinned_system_prefix:
            pinned_parts = [
                current_baseline[k]
                for k in (*baseline_keys, "session_hook")
                if current_baseline[k]
            ]
            self._pinned_system_prefix[conv_id] = "\n\n".join(pinned_parts)
            self._pinned_sections[conv_id] = dict(current_baseline)

        pinned_system_ctx = self._pinned_system_prefix[conv_id]
        pinned_baseline = self._pinned_sections[conv_id]

        # Build turn-local dynamic reminder (never mutates messages[0])
        dynamic_parts: list[str] = []
        delta_labels = (
            ("rules", "Runtime Permission/Rules Update — supersedes earlier system prompt"),
            ("style", "Runtime Output Style Update — supersedes earlier system prompt"),
            ("skills", "Runtime Installed Skills Update"),
            ("mcp_catalog", "Runtime MCP Catalog Update"),
            ("profile", "Updated User Profile"),
            ("facts", "Updated Known Facts"),
        )
        for key, label in delta_labels:
            cur_val = current_baseline.get(key, "")
            pin_val = pinned_baseline.get(key, "")
            if cur_val != pin_val:
                if cur_val:
                    dynamic_parts.append(f"[{label}]\n{cur_val}")
                else:
                    dynamic_parts.append(f"[{label}]\n(cleared)")

        # Naturally per-turn sections always stay turn-local
        if sec["rag"]:
            dynamic_parts.append(sec["rag"])
        if sec["tool_actions"]:
            dynamic_parts.append(sec["tool_actions"])

        turn_dynamic_ctx = ""
        if dynamic_parts:
            body = "\n\n".join(dynamic_parts)
            turn_dynamic_ctx = f"<system-reminder>\n{body}\n</system-reminder>"

        working_msgs = self.working.get_messages(conv_id)
        if len(working_msgs) > history_limit:
            working_msgs = working_msgs[-history_limit:]

        return pinned_system_ctx, working_msgs, turn_dynamic_ctx

    @staticmethod
    def _build_profile_section(profile: dict[str, Any]) -> str:
        """Build profile context string from profile dict."""
        if not profile:
            return ""
        lines = ["## User Profile"]
        for key, meta in profile.items():
            if isinstance(meta, dict) and "value" in meta:
                lines.append(f"- {key}: {meta['value']}")
            else:
                lines.append(f"- {key}: {meta}")
        return "\n".join(lines)

    async def _build_rag_section(self, query: str, budget: int) -> str:
        """Build RAG results section within budget, trimmed by score."""
        rag_results = await self.retriever.search(query, limit=3)
        if not rag_results:
            return ""

        header = "## Relevant Past Context"
        used = len(header)
        lines = [header]

        for r in rag_results:
            snippet = r.get("text", "")[:300]
            line = f"- {snippet}"
            if used + len(line) + 1 > budget:
                lines.append("- _(more results available)_")
                break
            lines.append(line)
            used += len(line) + 1

        return "\n".join(lines) if len(lines) > 1 else ""

    async def _build_facts_section(self, top_k: int, budget: int) -> str:
        """Build facts section within budget, trimming oldest first."""
        facts = await self.markdown.get_top_k_facts(k=top_k)
        if not facts or budget <= 0:
            return ""

        header = "## Known Facts"
        used = len(header)
        kept_lines: list[str] = []

        # facts are newest-last from get_top_k_facts, iterate newest-first
        for fact in reversed(facts):
            line = f"- {fact}"
            if used + len(line) + 1 > budget:
                break
            kept_lines.insert(0, line)  # preserve chronological order
            used += len(line) + 1

        if not kept_lines:
            return ""
        return header + "\n" + "\n".join(kept_lines)

    # ── Post-Turn Processing ─────────────────────────────────────────

    async def after_turn(
        self,
        conv_id: str,
        user_msg: str,
        agent_response: str,
        *,
        tool_summary: str = "",
    ) -> None:
        """Post-turn processing: persist messages, index for retrieval, extract facts.

        CRITICAL: This method receives the FINAL answer (post-verifier),
        NOT the initial draft. The caller (AgentExecutor) must pass
        `verifier.revised_answer or original_response`.

        This method has a total catch-all — SQLite/file errors MUST NOT
        propagate as unhandled background exceptions.

        Args:
            conv_id: Conversation identifier.
            user_msg: User's message text.
            agent_response: FINAL agent response (post-verification).
            tool_summary: Optional compact summary of tool actions executed during this turn.
        """
        try:
            clean_tool_summary = (tool_summary or "").strip()
            if clean_tool_summary:
                self._recent_tool_actions[conv_id] = clean_tool_summary

            # Persist to working memory
            self.working.append(conv_id, CanonicalMessage(role="user", content=user_msg))
            self.working.append(conv_id, CanonicalMessage(role="assistant", content=agent_response))

            # Persist to SQLite
            await self.sqlite.save(conv_id, "user", user_msg)
            assistant_meta = {"tool_summary": clean_tool_summary} if clean_tool_summary else None
            await self.sqlite.save(conv_id, "assistant", agent_response, metadata=assistant_meta)

            # Index for retrieval (FTS5 or NoOp)
            try:
                doc_text = f"User: {user_msg}\nAssistant: {agent_response[:500]}"
                await self.retriever.add(conv_id, doc_text)
            except Exception as e:
                logger.warning("Retriever indexing failed (non-fatal): %s", e)

            # Fire-and-forget fact extraction (non-blocking)
            asyncio.create_task(self._extract_facts(conv_id, user_msg, agent_response))

        except Exception as e:
            # Total catch-all: after_turn runs in create_task from AgentExecutor.
            # Unhandled exceptions here become silent background failures.
            logger.error("after_turn failed for conv=%s: %s", conv_id, e, exc_info=True)

    # ── Fact Extraction ──────────────────────────────────────────────

    async def _extract_facts(
        self,
        conv_id: str,
        user_msg: str,
        agent_response: str,
    ) -> None:
        """Extract and persist facts from conversation turn.

        Primary: LLM-based extraction using prompts/memory_extract.md
        Fallback: Heuristic pattern matching (when LLM unavailable)

        This runs as a fire-and-forget task — errors are logged, not raised.
        """
        try:
            facts: list[str] = []

            # Primary: LLM-based extraction
            if self._llm_client:
                facts = await self._extract_facts_llm(user_msg, agent_response)

            # Fallback: heuristic extraction
            if not facts:
                facts = self._extract_facts_heuristic(user_msg)

            # Persist extracted facts
            for fact in facts:
                await self.markdown.append_fact(fact)
                await self.sqlite.save_fact(conv_id, fact)

            if facts:
                logger.info("Extracted %d fact(s) for conv=%s", len(facts), conv_id)
            else:
                logger.debug("No facts extracted for conv=%s", conv_id)

        except Exception as e:
            # Fire-and-forget: log but never crash
            logger.error("Fact extraction failed for conv=%s: %s", conv_id, e)

    async def _extract_facts_llm(
        self,
        user_msg: str,
        agent_response: str,
    ) -> list[str]:
        """Extract facts using LLM with prompts/memory_extract.md.

        Returns:
            List of fact strings, or empty list on failure.
        """
        prompt_path = resolve_prompt_file("memory_extract.md", memory_dir=self.markdown._memory_dir)
        if prompt_path is None or not prompt_path.exists():
            logger.debug("memory_extract.md not found, skipping LLM extraction")
            return []

        try:
            system = prompt_path.read_text(encoding="utf-8")
            msgs = [CanonicalMessage(
                role="user",
                content=(
                    f"## Conversation Turn\n\n"
                    f"**User**: {user_msg}\n\n"
                    f"**Assistant**: {agent_response[:500]}"
                ),
            )]

            chat_fn = self._llm_client.chat  # type: ignore[union-attr]
            chat_kwargs: dict[str, Any] = {"messages": msgs, "system": system}
            try:
                if "reasoning_effort" in inspect.signature(chat_fn).parameters:
                    chat_kwargs["reasoning_effort"] = "off"
            except (TypeError, ValueError):
                pass
            response = await chat_fn(**chat_kwargs)

            facts = []
            if response.content:
                for line in response.content.strip().split("\n"):
                    line = line.strip()
                    if line.startswith("- "):
                        fact = line[2:].strip()
                        if fact and 3 < len(fact) < 200:
                            facts.append(fact)
            return facts

        except Exception as e:
            logger.warning("LLM fact extraction failed, falling back to heuristic: %s", e)
            return []

    @staticmethod
    def _extract_facts_heuristic(user_msg: str) -> list[str]:
        """Heuristic fact extraction — fallback when LLM is unavailable.

        Detects patterns for: name, location, occupation, preferences.
        """
        facts: list[str] = []
        lower = user_msg.lower()

        # Name patterns
        for pattern in ["my name is ", "i'm ", "call me "]:
            if pattern in lower:
                idx = lower.index(pattern) + len(pattern)
                name = user_msg[idx:].split(".")[0].split(",")[0].strip()
                if name and len(name) < 50:
                    facts.append(f"User's name might be: {name}")
                    break

        # Location patterns
        for pattern in ["i live in ", "i'm from ", "i am from ", "i'm based in "]:
            if pattern in lower:
                idx = lower.index(pattern) + len(pattern)
                location = user_msg[idx:].split(".")[0].split(",")[0].strip()
                if location and len(location) < 100:
                    facts.append(f"User might live in: {location}")
                    break

        # Occupation patterns
        for pattern in ["i work as ", "i am a ", "my job is "]:
            if pattern in lower:
                idx = lower.index(pattern) + len(pattern)
                occupation = user_msg[idx:].split(".")[0].split(",")[0].strip()
                if occupation and len(occupation) < 100:
                    facts.append(f"User might work as: {occupation}")
                    break

        # Preference patterns
        for pattern in ["i prefer ", "i like ", "i love "]:
            if pattern in lower:
                idx = lower.index(pattern) + len(pattern)
                preference = user_msg[idx:].split(".")[0].split(",")[0].strip()
                if preference and len(preference) < 100:
                    facts.append(f"User preference: {preference}")
                    break

        return facts
