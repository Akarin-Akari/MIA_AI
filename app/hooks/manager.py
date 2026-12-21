"""Generic, Claude-Code & Antigravity-compatible Lifecycle Hook Bus.

Supported events:
- `PreToolUse` / `PostToolUse` (tool execution guards & output pipes)
- `SessionStart` (once per session / resume startup context)
- `UserPromptSubmit` (alias: `PreInvocation`, per-turn memory recall)
- `Stop` (post-verifier turn completion persistence)

Architectural Invariants (Four-Stage Orthogonal Pipeline):
1. Security SSOT: A `PreToolUse` hook can ONLY tighten security (`deny`) or transform tool
   arguments (`updatedInput`). Returning `"permissionDecision": "allow"` NEVER bypasses
   MIA's Stage-2 4-tier sandbox (`BashTool`, `FilesystemGuard`) or `SelfVerifier` audit.
2. Fail-Open Reliability: Hook timeouts, non-zero errors (other than exit code 2), crashes,
   or malformed JSON are logged and ignored so a faulty user hook never bricks the agent.
3. Non-Blocking Async: All hooks execute via `asyncio.create_subprocess_shell` with strict
   timeouts and clean process termination; transcript writes run off-loop via `asyncio.to_thread`.
4. Pipe Ergonomics: `PostToolUse` supports both standard JSON protocol (`mode="json"`) and
   direct Unix stdin->stdout piping (`mode="pipe"`, e.g. `rtk pipe -f grep`).
5. KV-Cache Safety: `UserPromptSubmit` context is injected turn-locally into the outbound
   user message (never mutating the static system prefix).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.tools.bin_resolver import get_mia_bin_dir

logger = logging.getLogger(__name__)

EVENT_PRE_TOOL_USE = "PreToolUse"
EVENT_POST_TOOL_USE = "PostToolUse"
EVENT_SESSION_START = "SessionStart"
EVENT_USER_PROMPT_SUBMIT = "UserPromptSubmit"
EVENT_STOP = "Stop"
ALL_HOOK_EVENTS: tuple[str, ...] = (
    EVENT_PRE_TOOL_USE,
    EVENT_POST_TOOL_USE,
    EVENT_SESSION_START,
    EVENT_USER_PROMPT_SUBMIT,
    EVENT_STOP,
)
_SUPPORTED_EVENTS = frozenset(ALL_HOOK_EVENTS)
_EVENT_CANONICAL_LOWER: dict[str, str] = {
    **{ev.lower(): ev for ev in ALL_HOOK_EVENTS},
    # Antigravity & snake_case aliases
    "preinvocation": EVENT_USER_PROMPT_SUBMIT,
    "pre_invocation": EVENT_USER_PROMPT_SUBMIT,
    "pre-invocation": EVENT_USER_PROMPT_SUBMIT,
    "user_prompt_submit": EVENT_USER_PROMPT_SUBMIT,
    "user-prompt-submit": EVENT_USER_PROMPT_SUBMIT,
    "session_start": EVENT_SESSION_START,
    "session-start": EVENT_SESSION_START,
    "pre_tool_use": EVENT_PRE_TOOL_USE,
    "post_tool_use": EVENT_POST_TOOL_USE,
}
_MAX_SESSION_HOOK_CONTEXT_CHARS = 6000
_MAX_PROMPT_HOOK_CONTEXT_CHARS = 6000
_MAX_PER_HOOK_CONTEXT_CHARS = 5500
_SAFE_CONV_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class HookSpec:
    """Single executable hook command definition."""

    command: str
    timeout: float = 5.0
    mode: str = "json"  # "json" (Claude Code stdin/stdout JSON) | "pipe" (raw stdout filter for PostToolUse)
    enabled: bool = True


@dataclass(frozen=True)
class HookMatcherGroup:
    """Matcher pattern bound to one or more HookSpecs."""

    matcher: str
    hooks: tuple[HookSpec, ...]
    _compiled: re.Pattern[str] | None = field(default=None, repr=False, compare=False)

    def matches(self, tool_name: str) -> bool:
        pat = (self.matcher or "*").strip()
        if not pat or pat == "*":
            return True
        if self._compiled is not None:
            return self._compiled.fullmatch(tool_name) is not None
        return pat == tool_name


@dataclass
class PreToolUseResult:
    """Aggregated outcome of running all matching `PreToolUse` hooks."""

    blocked: bool = False
    reason: str = ""
    updated_input: dict[str, Any] = field(default_factory=dict)


@dataclass
class SessionStartResult:
    """Outcome of running matching `SessionStart` hooks."""

    contexts: list[str] = field(default_factory=list)
    executed: int = 0

    @property
    def combined_context(self) -> str:
        joined = "\n\n".join(c.strip() for c in self.contexts if c and c.strip())
        return joined[:_MAX_SESSION_HOOK_CONTEXT_CHARS]


@dataclass
class UserPromptSubmitResult:
    """Outcome of running matching `UserPromptSubmit` / `PreInvocation` hooks."""

    contexts: list[str] = field(default_factory=list)
    executed: int = 0

    @property
    def combined_context(self) -> str:
        joined = "\n\n".join(c.strip() for c in self.contexts if c and c.strip())
        return joined[:_MAX_PROMPT_HOOK_CONTEXT_CHARS]


@dataclass
class StopHookResult:
    """Outcome of running matching `Stop` hooks (post-verifier, end of turn)."""

    executed: int = 0
    messages: list[str] = field(default_factory=list)
    failed: int = 0


def _extract_hook_context_text(raw_out: str) -> str:
    """Extract injected context text from Claude Code, Antigravity `injectSteps`, or plain stdout."""
    stripped = (raw_out or "").strip()
    if not stripped:
        return ""
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        # Claude Code convention: plain stdout text is treated as context
        return stripped

    if not isinstance(parsed, dict):
        return ""

    pieces: list[str] = []

    # 1. Claude Code format: hookSpecificOutput.additionalContext / top-level additionalContext / systemMessage
    specific = parsed.get("hookSpecificOutput")
    data = specific if isinstance(specific, dict) else parsed
    for cand in (
        data.get("additionalContext"),
        parsed.get("additionalContext"),
        data.get("systemMessage"),
        parsed.get("systemMessage"),
    ):
        if isinstance(cand, str) and cand.strip():
            pieces.append(cand.strip())
            break

    # 2. Antigravity format: {"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}
    inject_steps = parsed.get("injectSteps")
    if isinstance(inject_steps, list):
        for step in inject_steps:
            if not isinstance(step, dict):
                continue
            sm = step.get("systemMessage")
            if isinstance(sm, str) and sm.strip():
                pieces.append(sm.strip())
            elif isinstance(sm, dict):
                nested = sm.get("systemMessage") or sm.get("content") or sm.get("text")
                if isinstance(nested, str) and nested.strip():
                    pieces.append(nested.strip())

    # Deduplicate while preserving order
    deduped = list(dict.fromkeys(pieces))
    return "\n\n".join(deduped).strip()


def _compile_matcher(pattern: str) -> re.Pattern[str] | None:
    clean = (pattern or "*").strip()
    if not clean or clean == "*":
        return None
    try:
        return re.compile(f"^(?:{clean})$")
    except re.error:
        logger.warning("Invalid hook matcher regex %r; falling back to exact match.", clean)
        return None


def _parse_hook_groups(raw_list: Any) -> list[HookMatcherGroup]:
    if not isinstance(raw_list, list):
        return []
    groups: list[HookMatcherGroup] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        matcher = str(entry.get("matcher") or "*").strip()
        raw_hooks = entry.get("hooks")
        if not isinstance(raw_hooks, list):
            # Tolerate shorthand single-hook entry without nested "hooks" list
            if entry.get("command"):
                raw_hooks = [entry]
            else:
                continue
        specs: list[HookSpec] = []
        for h in raw_hooks:
            if not isinstance(h, dict):
                continue
            h_type = str(h.get("type") or "command").strip().lower()
            if h_type != "command":
                logger.debug("Skipping unsupported hook type '%s'", h_type)
                continue
            cmd = str(h.get("command") or "").strip()
            if not cmd:
                continue
            if h.get("enabled") is False:
                continue
            try:
                timeout = float(h.get("timeout", 5.0))
            except (TypeError, ValueError):
                timeout = 5.0
            timeout = max(0.5, min(30.0, timeout))
            mode = str(h.get("mode") or "json").strip().lower()
            if mode not in ("json", "pipe"):
                mode = "json"
            specs.append(HookSpec(command=cmd, timeout=timeout, mode=mode, enabled=True))
        if specs:
            groups.append(
                HookMatcherGroup(
                    matcher=matcher,
                    hooks=tuple(specs),
                    _compiled=_compile_matcher(matcher),
                )
            )
    return groups


def parse_hooks_config(raw: Any) -> dict[str, list[HookMatcherGroup]]:
    """Parse `hooks` dict in either Claude Code format or Antigravity named-plugin format."""
    result: dict[str, list[HookMatcherGroup]] = {ev: [] for ev in ALL_HOOK_EVENTS}
    if not isinstance(raw, dict):
        return result

    for key, val in raw.items():
        canonical = _EVENT_CANONICAL_LOWER.get(str(key).strip().lower())
        if canonical in _SUPPORTED_EVENTS:
            result[canonical].extend(_parse_hook_groups(val))
        elif isinstance(val, dict):
            # Support Antigravity named-plugin shape: {"plugin-name": {"SessionStart": [...], "PreInvocation": [...]}}
            for ev_name, ev_list in val.items():
                ev_canonical = _EVENT_CANONICAL_LOWER.get(str(ev_name).strip().lower())
                if ev_canonical in _SUPPORTED_EVENTS:
                    result[ev_canonical].extend(_parse_hook_groups(ev_list))
    return result


class HookManager:
    """Async lifecycle hook runner covering tool calls, session start, prompt recall, and turn stop."""

    def __init__(
        self,
        hooks_by_event: dict[str, list[HookMatcherGroup]] | None = None,
        *,
        workspace_dir: str = ".",
        transcript_dir: str | Path | None = None,
        enabled: bool = True,
    ) -> None:
        self._hooks: dict[str, list[HookMatcherGroup]] = {
            ev: list((hooks_by_event or {}).get(ev, []))
            for ev in ALL_HOOK_EVENTS
        }
        self._workspace_dir = str(Path(workspace_dir).expanduser().resolve())
        self._transcript_dir: Path | None = (
            Path(transcript_dir).expanduser().resolve() if transcript_dir is not None else None
        )
        self._transcript_lock = asyncio.Lock()
        self._enabled = bool(enabled)

    @classmethod
    def from_dict(
        cls,
        raw_hooks: Any,
        *,
        workspace_dir: str = ".",
        transcript_dir: str | Path | None = None,
        enabled: bool = True,
    ) -> "HookManager":
        return cls(
            hooks_by_event=parse_hooks_config(raw_hooks),
            workspace_dir=workspace_dir,
            transcript_dir=transcript_dir,
            enabled=enabled,
        )

    @classmethod
    def from_settings_store(
        cls,
        settings_store: Any,
        *,
        workspace_dir: str = ".",
        transcript_dir: str | Path | None = None,
        enabled: bool = True,
    ) -> "HookManager":
        raw_hooks = settings_store.get_dot("hooks", {}) if settings_store is not None else {}
        return cls.from_dict(
            raw_hooks,
            workspace_dir=workspace_dir,
            transcript_dir=transcript_dir,
            enabled=enabled,
        )

    def get_transcript_path(self, conversation_id: str) -> Path | None:
        """Return per-conversation JSONL transcript path (Antigravity-compatible) if enabled."""
        if self._transcript_dir is None or not conversation_id:
            return None
        safe_id = _SAFE_CONV_RE.sub("_", str(conversation_id).strip()).strip("._") or "default"
        return self._transcript_dir / f"{safe_id[:96]}.jsonl"

    async def append_turn_transcript(
        self,
        conversation_id: str,
        *,
        user_message: str,
        assistant_message: str,
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> str:
        """Append one completed turn to the conversation JSONL transcript (off-loop, lock-safe)."""
        path = self.get_transcript_path(conversation_id)
        if path is None:
            return ""
        ts = datetime.now(timezone.utc).isoformat()
        user_entry = {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "content": user_message,
            "timestamp": ts,
        }
        model_entry: dict[str, Any] = {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "content": assistant_message,
            "timestamp": ts,
        }
        if tool_calls:
            model_entry["tool_calls"] = tool_calls
        block = (
            json.dumps(user_entry, ensure_ascii=False)
            + "\n"
            + json.dumps(model_entry, ensure_ascii=False)
            + "\n"
        )

        def _append_sync() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(block)

        try:
            async with self._transcript_lock:
                await asyncio.to_thread(_append_sync)
            return str(path)
        except OSError as e:
            logger.warning("Failed to append turn transcript (%s): %s", path, e)
            return ""

    def has_hooks(self, event_name: str) -> bool:
        """Return True if hook bus is enabled and at least one enabled hook is registered for event."""
        if not self._enabled:
            return False
        canonical = self.normalize_event_name(event_name)
        if canonical is None:
            return False
        return any(h.enabled for g in self._hooks.get(canonical, []) for h in g.hooks)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def summary(self) -> dict[str, Any]:
        counts = {ev: sum(len(g.hooks) for g in self._hooks[ev]) for ev in ALL_HOOK_EVENTS}
        return {
            "enabled": self._enabled,
            "total": sum(counts.values()),
            **counts,
        }

    def list_hooks(self) -> dict[str, list[dict[str, Any]]]:
        """Return structured hook entries per lifecycle event for `/hooks`, TUI, and Web API."""
        out: dict[str, list[dict[str, Any]]] = {}
        for ev in ALL_HOOK_EVENTS:
            items: list[dict[str, Any]] = []
            for group in self._hooks[ev]:
                for spec in group.hooks:
                    items.append({
                        "event": ev,
                        "matcher": group.matcher or "*",
                        "command": spec.command,
                        "timeout": spec.timeout,
                        "mode": spec.mode,
                        "enabled": spec.enabled,
                    })
            out[ev] = items
        return out

    def reload_from_dict(self, raw_hooks: Any) -> dict[str, int]:
        """Hot-replace loaded hooks from a parsed `hooks` configuration dict."""
        parsed = parse_hooks_config(raw_hooks)
        self._hooks = {ev: list(parsed.get(ev, [])) for ev in ALL_HOOK_EVENTS}
        return {ev: sum(len(g.hooks) for g in self._hooks[ev]) for ev in ALL_HOOK_EVENTS}

    def reload_from_settings_store(self, settings_store: Any) -> dict[str, int]:
        """Re-read `~/.mia/settings.json` from disk and hot-reload hook definitions."""
        if settings_store is None:
            return {ev: sum(len(g.hooks) for g in self._hooks[ev]) for ev in ALL_HOOK_EVENTS}
        if hasattr(settings_store, "_load_sync"):
            settings_store._load_sync()
        raw_hooks = settings_store.get_dot("hooks", {})
        enabled_val = settings_store.get_dot("tools.hooksEnabled", None)
        if isinstance(enabled_val, bool):
            self._enabled = enabled_val
        return self.reload_from_dict(raw_hooks)

    @staticmethod
    def normalize_event_name(raw: str) -> str | None:
        return _EVENT_CANONICAL_LOWER.get((raw or "").strip().lower())

    def dry_run_match(self, event_name: str, target: str) -> list[dict[str, Any]]:
        """Return matching hook definitions for `(event_name, target)` without executing them."""
        canonical = self.normalize_event_name(event_name)
        if canonical is None:
            return []
        matched: list[dict[str, Any]] = []
        for group in self._hooks.get(canonical, []):
            if group.matches(target):
                for spec in group.hooks:
                    matched.append({
                        "event": canonical,
                        "matcher": group.matcher or "*",
                        "command": spec.command,
                        "timeout": spec.timeout,
                        "mode": spec.mode,
                        "enabled": spec.enabled and self._enabled,
                    })
        return matched

    def _matching_specs(self, event_name: str, tool_name: str) -> list[HookSpec]:
        if not self._enabled:
            return []
        out: list[HookSpec] = []
        for group in self._hooks.get(event_name, []):
            if group.matches(tool_name):
                out.extend(h for h in group.hooks if h.enabled)
        return out

    def _build_hook_env(self) -> dict[str, str]:
        env = dict(os.environ)
        mia_bin = str(get_mia_bin_dir())
        cur_path = env.get("PATH") or "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin"
        if mia_bin not in cur_path.split(os.pathsep):
            env["PATH"] = f"{mia_bin}{os.pathsep}{cur_path}"
        env["MIA_WORKSPACE"] = self._workspace_dir
        return env

    async def _exec_hook(
        self,
        spec: HookSpec,
        stdin_bytes: bytes,
    ) -> tuple[int, str, str] | None:
        try:
            proc = await asyncio.create_subprocess_shell(
                spec.command,
                cwd=self._workspace_dir,
                env=self._build_hook_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            logger.warning("Hook failed to start (%s): %s", spec.command, e)
            return None

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes),
                timeout=spec.timeout,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("Hook timed out after %.1fs (fail-open): %s", spec.timeout, spec.command)
            return None

        rc = proc.returncode if proc.returncode is not None else -1
        return (
            rc,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def run_pre_tool_use(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
    ) -> PreToolUseResult:
        """Execute matching `PreToolUse` hooks in sequence.

        Security invariant:
        - Any `deny` decision or exit code 2 immediately blocks tool execution.
        - `updatedInput` dicts are merged onto `current_input` (preserving untouched fields).
        - `"permissionDecision": "allow"` NEVER bypasses Stage-2 sandbox or audit checks.
        """
        current_input = copy.deepcopy(tool_input) if isinstance(tool_input, dict) else {}
        specs = self._matching_specs(EVENT_PRE_TOOL_USE, tool_name)
        if not specs:
            return PreToolUseResult(blocked=False, updated_input=current_input)

        for spec in specs:
            payload = {
                "hook_event_name": EVENT_PRE_TOOL_USE,
                "tool_name": tool_name,
                "tool_input": current_input,
                "workspace_dir": self._workspace_dir,
            }
            res = await self._exec_hook(spec, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if res is None:
                continue  # fail-open
            rc, stdout, stderr = res

            # Exit code 2 = Claude Code deterministic hard block
            if rc == 2:
                reason = stderr.strip() or stdout.strip() or f"Blocked by hook: {spec.command}"
                return PreToolUseResult(blocked=True, reason=reason, updated_input=current_input)

            if rc != 0:
                logger.warning(
                    "PreToolUse hook exited with code %d (fail-open): %s | stderr=%s",
                    rc, spec.command, stderr.strip()[:200],
                )
                continue

            raw_out = stdout.strip()
            if not raw_out:
                continue

            try:
                parsed = json.loads(raw_out)
            except json.JSONDecodeError:
                logger.warning("PreToolUse hook returned non-JSON stdout (fail-open): %s", spec.command)
                continue

            if not isinstance(parsed, dict):
                continue

            specific = parsed.get("hookSpecificOutput")
            data = specific if isinstance(specific, dict) else parsed

            decision = str(
                data.get("permissionDecision")
                or data.get("decision")
                or parsed.get("decision")
                or ""
            ).strip().lower()
            if decision == "deny" or parsed.get("block") is True or data.get("block") is True:
                reason = str(
                    data.get("permissionDecisionReason")
                    or data.get("reason")
                    or parsed.get("reason")
                    or f"Denied by hook: {spec.command}"
                ).strip()
                return PreToolUseResult(blocked=True, reason=reason, updated_input=current_input)

            updated = data.get("updatedInput")
            if updated is None:
                updated = parsed.get("updatedInput")
            if isinstance(updated, dict):
                # Merge cleanly so partial updates never drop untouched tool fields
                current_input = {**current_input, **updated}

        return PreToolUseResult(blocked=False, updated_input=current_input)

    async def run_post_tool_use(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        tool_output: str,
    ) -> str:
        """Execute matching `PostToolUse` hooks (JSON transform or raw `pipe` filter, fail-open)."""
        current_output = str(tool_output)
        specs = self._matching_specs(EVENT_POST_TOOL_USE, tool_name)
        if not specs:
            return current_output

        for spec in specs:
            if spec.mode == "pipe":
                res = await self._exec_hook(spec, current_output.encode("utf-8"))
                if res is None:
                    continue
                rc, stdout, stderr = res
                if rc == 0 and stdout.strip():
                    current_output = stdout.rstrip("\r\n")
                elif rc != 0:
                    logger.warning(
                        "PostToolUse pipe hook exited with code %d (fail-open): %s | stderr=%s",
                        rc, spec.command, stderr.strip()[:200],
                    )
                continue

            payload = {
                "hook_event_name": EVENT_POST_TOOL_USE,
                "tool_name": tool_name,
                "tool_input": tool_input,
                "tool_output": current_output,
                "workspace_dir": self._workspace_dir,
            }
            res = await self._exec_hook(spec, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if res is None:
                continue
            rc, stdout, stderr = res
            if rc != 0:
                logger.warning(
                    "PostToolUse hook exited with code %d (fail-open): %s | stderr=%s",
                    rc, spec.command, stderr.strip()[:200],
                )
                continue

            raw_out = stdout.strip()
            if not raw_out:
                continue
            try:
                parsed = json.loads(raw_out)
            except json.JSONDecodeError:
                logger.warning("PostToolUse hook returned non-JSON stdout (fail-open): %s", spec.command)
                continue
            if not isinstance(parsed, dict):
                continue

            specific = parsed.get("hookSpecificOutput")
            data = specific if isinstance(specific, dict) else parsed
            updated_out = data.get("updatedOutput")
            if updated_out is None:
                updated_out = parsed.get("updatedOutput")
            if isinstance(updated_out, str):
                current_output = updated_out

        return current_output

    async def run_session_start(
        self,
        conversation_id: str,
        *,
        source: str = "startup",
    ) -> SessionStartResult:
        """Execute matching `SessionStart` hooks and collect optional context notes (fail-open)."""
        clean_source = (source or "startup").strip().lower()
        specs = self._matching_specs(EVENT_SESSION_START, clean_source)
        if not specs:
            return SessionStartResult()

        contexts: list[str] = []
        executed = 0
        for spec in specs:
            payload = {
                "hook_event_name": EVENT_SESSION_START,
                "conversation_id": conversation_id,
                "conversationId": conversation_id,
                "session_id": conversation_id,
                "source": clean_source,
                "cwd": self._workspace_dir,
                "workspace_dir": self._workspace_dir,
                "workspacePaths": [self._workspace_dir],
            }
            res = await self._exec_hook(spec, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if res is None:
                continue
            executed += 1
            rc, stdout, stderr = res
            if rc != 0:
                logger.warning(
                    "SessionStart hook exited with code %d (fail-open): %s | stderr=%s",
                    rc, spec.command, stderr.strip()[:200],
                )
                continue
            snippet = _extract_hook_context_text(stdout)
            if snippet:
                contexts.append(snippet[:_MAX_PER_HOOK_CONTEXT_CHARS])

        return SessionStartResult(contexts=contexts, executed=executed)

    async def run_user_prompt_submit(
        self,
        conversation_id: str,
        *,
        user_message: str,
        transcript_path: str = "",
    ) -> UserPromptSubmitResult:
        """Execute matching `UserPromptSubmit` / `PreInvocation` hooks before LLM invocation (fail-open)."""
        specs = self._matching_specs(EVENT_USER_PROMPT_SUBMIT, "prompt")
        if not specs:
            return UserPromptSubmitResult()

        resolved_transcript = transcript_path
        if not resolved_transcript:
            tp = self.get_transcript_path(conversation_id)
            if tp is not None and tp.is_file():
                resolved_transcript = str(tp)

        contexts: list[str] = []
        executed = 0
        for spec in specs:
            payload = {
                "hook_event_name": EVENT_USER_PROMPT_SUBMIT,
                "conversation_id": conversation_id,
                "conversationId": conversation_id,
                "session_id": conversation_id,
                "prompt": user_message,
                "user_prompt": user_message,
                "lastUserInput": user_message,
                "transcript_path": resolved_transcript,
                "transcriptPath": resolved_transcript,
                "cwd": self._workspace_dir,
                "workspace_dir": self._workspace_dir,
                "workspacePaths": [self._workspace_dir],
            }
            res = await self._exec_hook(spec, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if res is None:
                continue
            executed += 1
            rc, stdout, stderr = res
            if rc != 0:
                logger.warning(
                    "UserPromptSubmit hook exited with code %d (fail-open): %s | stderr=%s",
                    rc, spec.command, stderr.strip()[:200],
                )
                continue
            snippet = _extract_hook_context_text(stdout)
            if snippet:
                contexts.append(snippet[:_MAX_PER_HOOK_CONTEXT_CHARS])

        return UserPromptSubmitResult(contexts=contexts, executed=executed)

    async def run_stop(
        self,
        conversation_id: str,
        *,
        user_message: str,
        final_answer: str,
        tool_count: int = 0,
        transcript_path: str = "",
    ) -> StopHookResult:
        """Execute matching `Stop` hooks after verifier completes (non-blocking / fail-open)."""
        specs = self._matching_specs(EVENT_STOP, "stop")
        if not specs:
            return StopHookResult()

        resolved_transcript = transcript_path
        if not resolved_transcript:
            tp = self.get_transcript_path(conversation_id)
            if tp is not None and tp.is_file():
                resolved_transcript = str(tp)

        executed = 0
        failed = 0
        messages: list[str] = []
        for spec in specs:
            payload = {
                "hook_event_name": EVENT_STOP,
                "conversation_id": conversation_id,
                "conversationId": conversation_id,
                "session_id": conversation_id,
                "user_message": user_message,
                "assistant_message": final_answer,
                "tool_count": int(tool_count),
                "transcript_path": resolved_transcript,
                "transcriptPath": resolved_transcript,
                "continuationActive": False,
                "terminationReason": "COMPLETE",
                "cwd": self._workspace_dir,
                "workspace_dir": self._workspace_dir,
                "workspacePaths": [self._workspace_dir],
            }
            res = await self._exec_hook(spec, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if res is None:
                failed += 1
                continue
            executed += 1
            rc, stdout, stderr = res
            if rc != 0:
                failed += 1
                logger.warning(
                    "Stop hook exited with code %d (fail-open): %s | stderr=%s",
                    rc, spec.command, stderr.strip()[:200],
                )
                continue
            out = stdout.strip()
            if out:
                messages.append(out[:500])

        return StopHookResult(executed=executed, messages=messages, failed=failed)
