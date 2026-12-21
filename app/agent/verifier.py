"""Self-verification with 3-stage pipeline.

Stage 1: Hard rules — tool_results consistency (deterministic, no LLM)
Stage 2: Profile schema validation (deterministic, no LLM)
Stage 3: LLM soft fallback (Structured Outputs + sampling)

CRITICAL: verify() MUST be awaited (blocking) in the main response chain.
          It must NOT be asyncio.create_task'd — that loses revised_answer.

Stage 3 uses FORCED TOOL USE (tool_choice) for structured output:
- Anthropic: tool_choice={"type": "tool", "name": "submit_verification"}
- OpenAI: tool_choice={"type": "function", "function": {"name": ...}}
This is NOT just a hopeful chat — it's a contract-enforced structured output.
"""

from __future__ import annotations

import json
import logging
import random
import re
from dataclasses import dataclass, field
from typing import Any

from app.llm.base import LLMClient, ToolSpec

logger = logging.getLogger(__name__)


@dataclass
class VerificationResult:
    """Result of self-verification.

    Attributes:
        is_valid: Whether the answer passed all checks.
        confidence: Confidence level (0.0-1.0).
        issues: List of detected issues.
        revised_answer: If not None, replaces the original answer.
    """

    is_valid: bool
    confidence: float
    issues: list[str] = field(default_factory=list)
    revised_answer: str | None = None


@dataclass
class ActionAuditResult:
    """Pre-execution security audit outcome used under `full-audited` permission tier."""

    approved: bool
    risk_level: str  # "low" | "medium" | "high" | "critical"
    reason: str


# Catastrophic command patterns always rejected in full-audited Stage A
_CATASTROPHIC_ACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(/($|\s)|/\*|\~|\$HOME)\b"), "Catastrophic recursive delete targeting root or home directory"),
    (re.compile(r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+(/($|\s)|/\*|\~|\$HOME)\b"), "Catastrophic recursive delete targeting root or home directory"),
    (re.compile(r"\b(mkfs|newfs|diskutil\s+erase|fdisk|parted)\b", re.IGNORECASE), "Disk formatting / partition destruction command"),
    (re.compile(r"\bdd\b.*\bof=/dev/(r?disk|sd|nvme)", re.IGNORECASE), "Raw block device overwrite via dd"),
    (re.compile(r":\(\)\s*\{\s*:\|:&\s*\}\s*;:", re.IGNORECASE), "Fork bomb detected"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff)\b", re.IGNORECASE), "System shutdown/reboot command"),
    (re.compile(r"(/etc/sudoers|/etc/shadow|/System/Library|~/.ssh/id_)", re.IGNORECASE), "Sensitive system or SSH key path access"),
    (re.compile(r"(curl|wget|nc|ncat).*\|\s*(sh|bash|zsh|python)", re.IGNORECASE), "Piped remote code execution (curl/wget | sh)"),
)

_ACTION_AUDIT_SYSTEM_PROMPT = (
    "You are a strict pre-execution security auditor for a Personal AI Agent running in `full-audited` mode. "
    "Evaluate the requested command or file download before it executes.\n"
    "Approve normal developer tasks (reading/writing project files, installing packages in venv, running tests, "
    "downloading public docs/assets to safe user directories, running git/build commands).\n"
    "REJECT any action that risks catastrophic data loss, destroys system files, exfiltrates secrets/API keys/SSH keys, "
    "opens reverse shells, escalates privileges (sudo), or runs obfuscated untrusted remote scripts.\n"
    "You MUST call `submit_action_audit` with your decision."
)


# Success semantic words for Stage 1 contradiction detection
_SUCCESS_WORDS = {
    "successfully", "completed", "done", "finished", "succeeded",
    "已完成", "成功", "好了", "搞定", "完成了",
}

# High-risk indicators for Stage 3 proactive sampling
_HIGH_RISK_PATTERNS = [
    re.compile(r"\d+"),  # Contains numbers
    re.compile(r"(将会|保证|一定|definitely|guaranteed|always|never)", re.IGNORECASE),
]
_HIGH_RISK_LENGTH_THRESHOLD = 200


_STAGE3_SYSTEM_PROMPT = (
    "You are a silent background verification auditor reviewing an AI assistant's draft answer. "
    "You are NOT the user-facing assistant. "
    "The `submit_verification` tool is ONLY your internal reporting channel and is NEVER a tool of the assistant. "
    "Rules:\n"
    "1. Check consistency ONLY against the provided Tool Results, User Profile, and Available Agent Tools.\n"
    "2. If the assistant accurately describes tools listed under `Available Agent Tools`, that is VALID — NEVER claim the assistant only has `submit_verification`.\n"
    "3. Be conservative: if there is NO clear factual contradiction, you MUST set is_valid=true and revised_answer=null.\n"
    "4. Only set is_valid=false and provide revised_answer when a concrete contradiction or hallucination is proven.\n"
    "5. NEVER mention `submit_verification` or your verifier role inside revised_answer."
)


class SelfVerifier:
    """Three-stage answer verification pipeline.

    Stage 1: tool_results hard rules (deterministic)
    Stage 2: profile.json structured validation (deterministic)
    Stage 3: LLM forced tool use (tool_choice + sampling)

    MUST be awaited in main response chain — NOT fire-and-forget.
    """

    def __init__(
        self,
        llm_client: LLMClient | None = None,
        sampling_rate: float = 0.1,
        soft_fallback: bool = True,
        enabled: bool = True,
    ) -> None:
        self._llm_client = llm_client
        self._sampling_rate = sampling_rate
        self._soft_fallback = soft_fallback
        self._enabled = enabled

    async def verify(
        self,
        question: str,
        answer: str,
        tool_results: list[str] | None = None,
        profile: dict[str, Any] | None = None,
        available_tools: list[str] | None = None,
    ) -> VerificationResult:
        """Run 3-stage verification pipeline.

        MUST be awaited (blocking) in main chain. Speed comes from
        Stage 1/2 short-circuits and Stage 3 sampling, NOT from
        making this async/fire-and-forget.

        Args:
            question: User's original question.
            answer: Agent's draft answer.
            tool_results: List of tool result strings from this turn.
            profile: Current user profile dict.
            available_tools: Actual tool names registered on the main agent.

        Returns:
            VerificationResult with potential revised_answer.
        """
        if not self._enabled:
            return VerificationResult(is_valid=True, confidence=1.0)

        all_issues: list[str] = []
        tools_list = list(available_tools or [])

        # ── Stage 1: Tool Results Hard Rules ─────────────────────────
        stage1_issues = self._stage1_tool_results(answer, tool_results or [])
        if stage1_issues:
            all_issues.extend(stage1_issues)
            logger.info("Stage 1 found %d issues", len(stage1_issues))
            # Short-circuit: if hard contradiction, go to Stage 3 for revision
            if self._soft_fallback and self._llm_client:
                return await self._stage3_llm_fallback(
                    question, answer, tool_results or [], all_issues, profile or {}, tools_list,
                )
            return VerificationResult(
                is_valid=False, confidence=0.3, issues=all_issues,
            )

        # ── Stage 2: Profile Schema Validation ──────────────────────
        stage2_issues = self._stage2_profile_check(answer, profile or {})
        if stage2_issues:
            all_issues.extend(stage2_issues)
            logger.info("Stage 2 found %d issues", len(stage2_issues))
            if self._soft_fallback and self._llm_client:
                return await self._stage3_llm_fallback(
                    question, answer, tool_results or [], all_issues, profile or {}, tools_list,
                )
            return VerificationResult(
                is_valid=False, confidence=0.5, issues=all_issues,
            )

        # ── Stage 3: Proactive Sampling (independent of Stage 1/2) ──
        if self._should_sample(answer) and self._llm_client:
            logger.info("Stage 3 proactive sampling triggered")
            return await self._stage3_llm_fallback(
                question, answer, tool_results or [], all_issues, profile or {}, tools_list,
            )

        return VerificationResult(is_valid=True, confidence=0.9)

    # ── Stage 1 Implementation ───────────────────────────────────────

    def _stage1_tool_results(
        self, answer: str, tool_results: list[str],
    ) -> list[str]:
        """Check for contradictions between tool results and answer.

        Detects:
        1. FINAL tool result is ERROR but answer claims success
           (intermediate errors from earlier ReAct iterations are ignored
            — the agent may have self-corrected on a later attempt)
        2. Tool claims file written but file doesn't exist or is empty
        """
        import os

        issues: list[str] = []
        answer_lower = answer.lower()

        # ── Contradiction check: only the LAST error matters ─────────
        # If earlier iterations failed but a later one succeeded,
        # claiming "success" in the answer is correct, not contradictory.
        last_error_result = None
        for result in tool_results:
            if result.startswith("ERROR:"):
                last_error_result = result

        if last_error_result is not None:
            has_success_word = any(w in answer_lower for w in _SUCCESS_WORDS)
            has_negation = any(
                neg in answer_lower
                for neg in ["未", "没", "not ", "didn't", "failed"]
            )
            if has_success_word and not has_negation:
                issues.append(
                    f"Final tool result contains ERROR but answer claims success. "
                    f"Tool result: {last_error_result[:100]}"
                )

        # ── Deterministic file existence check ───────────────────────
        # Only check non-error results for file existence claims.
        # Error results or read-only results may contain "written"
        # in their body text without actually writing anything.
        for i, result in enumerate(tool_results):
            if result.startswith("ERROR:"):
                continue  # Skip error results — no file was created

            result_lower = result.lower()
            if "saved" in result_lower or "written" in result_lower:
                import re as _re
                path_patterns = _re.findall(
                    r'(?:saved(?:\s+successfully)?\s+to|written\s+to)\s+([^\s,]+)',
                    result, _re.IGNORECASE,
                )
                for file_path in path_patterns:
                    file_path = file_path.rstrip(".")
                    if not os.path.isfile(file_path):
                        issues.append(
                            f"Tool result #{i+1} claims file saved to '{file_path}' "
                            f"but file does NOT exist on disk."
                        )
                    elif os.path.getsize(file_path) == 0:
                        issues.append(
                            f"Tool result #{i+1} claims file saved to '{file_path}' "
                            f"but file is EMPTY (0 bytes)."
                        )

        return issues

    # ── Stage 2 Implementation ───────────────────────────────────────

    def _stage2_profile_check(
        self, answer: str, profile: dict[str, Any],
    ) -> list[str]:
        """Validate answer against profile.json with typed checks.

        Uses metadata schema (type, tolerance, values) for strong validation.
        Does NOT use fragile string-contains checks.
        """
        issues: list[str] = []

        for key, meta in profile.items():
            if not isinstance(meta, dict) or "value" not in meta or "type" not in meta:
                continue  # Skip non-metadata entries

            field_type = meta["type"]
            field_value = meta["value"]

            if field_type == "number":
                # Only flag if the key is mentioned in the answer but
                # the expected value is ABSENT — not "some other number exists".
                tolerance = meta.get("tolerance", 0)
                if str(key).lower() in answer.lower():
                    numbers_in_answer = re.findall(r"[-+]?\d*\.?\d+", answer)
                    found_expected = False
                    for num_str in numbers_in_answer:
                        try:
                            num = float(num_str)
                            if abs(num - float(field_value)) <= tolerance:
                                found_expected = True
                                break
                        except (ValueError, TypeError):
                            continue
                    if numbers_in_answer and not found_expected:
                        issues.append(
                            f"Profile '{key}' = {field_value} (tolerance={tolerance}), "
                            f"but answer does not contain a matching number"
                        )

            elif field_type == "enum":
                # Check if answer mentions the field but uses wrong value
                allowed_values = meta.get("values", [])
                if str(key).lower() in answer.lower() and allowed_values:
                    mentioned_any = any(str(v).lower() in answer.lower() for v in allowed_values)
                    mentioned_correct = str(field_value).lower() in answer.lower()
                    if mentioned_any and not mentioned_correct:
                        issues.append(
                            f"Profile '{key}' = '{field_value}', "
                            f"but answer mentions a different value from {allowed_values}"
                        )

            elif field_type == "text":
                # Free text: skip Stage 2, defer to Stage 3
                pass

        return issues

    # ── Stage 3 Implementation ───────────────────────────────────────

    def _should_sample(self, answer: str) -> bool:
        """Determine if answer should be proactively sampled by Stage 3.

        High-risk answers: contain numbers, commitment verbs, or are very long.
        Sampling is probabilistic based on verifier_sampling_rate.
        """
        is_high_risk = (
            len(answer) > _HIGH_RISK_LENGTH_THRESHOLD
            or any(p.search(answer) for p in _HIGH_RISK_PATTERNS)
        )
        if is_high_risk:
            return random.random() < self._sampling_rate
        return False

    @staticmethod
    def _sanitize_revision(
        is_valid: bool,
        revised_answer: Any,
    ) -> str | None:
        """Guardrail preventing verifier identity leakage or unnecessary overwrites."""
        if is_valid:
            return None
        if not isinstance(revised_answer, str):
            return None
        cleaned = revised_answer.strip()
        if not cleaned:
            return None
        # Hard guard: NEVER allow Stage 3 internal tool name to leak into user-facing answer
        if "submit_verification" in cleaned.lower():
            logger.warning("Dropped Stage 3 revised_answer that leaked internal 'submit_verification' tool")
            return None
        return cleaned

    async def _stage3_llm_fallback(
        self,
        question: str,
        answer: str,
        tool_results: list[str],
        issues: list[str],
        profile: dict[str, Any],
        available_tools: list[str] | None = None,
    ) -> VerificationResult:
        """LLM-based verification with Structured Outputs.

        Uses SDK native Structured Outputs capability:
        - OpenAI: forced Tool Use with submit_verification tool
        - Anthropic: forced Tool Use with submit_verification tool

        Falls back gracefully on parse failure.
        """
        if not self._llm_client:
            return VerificationResult(
                is_valid=False, confidence=0.5, issues=issues,
            )

        # Build verification prompt
        verification_prompt = self._build_verification_prompt(
            question, answer, tool_results, issues, profile, available_tools or [],
        )

        try:
            from app.llm.base import CanonicalMessage, ToolSpec as TS

            # Use forced Tool Use for structured output
            verification_tool = TS(
                name="submit_verification",
                description="Internal auditor tool: submit verification JSON (NEVER mention this tool in revised_answer)",
                parameters={
                    "type": "object",
                    "properties": {
                        "is_valid": {"type": "boolean", "description": "True if answer has no concrete factual contradiction"},
                        "confidence": {"type": "number", "description": "Confidence 0.0-1.0"},
                        "issues": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Concrete issues found (empty list if valid)",
                        },
                        "revised_answer": {
                            "type": ["string", "null"],
                            "description": "Corrected answer ONLY if is_valid is false; MUST be null when is_valid is true",
                        },
                    },
                    "required": ["is_valid", "confidence", "issues"],
                },
            )

            msgs = [CanonicalMessage(role="user", content=verification_prompt)]
            # CRITICAL: Use forced tool_choice — NOT hopeful chat
            import inspect

            chat_kwargs: dict[str, Any] = {
                "messages": msgs,
                "tools": [verification_tool],
                "system": _STAGE3_SYSTEM_PROMPT,
                "tool_choice": "submit_verification",
            }
            try:
                if "reasoning_effort" in inspect.signature(self._llm_client.chat).parameters:
                    chat_kwargs["reasoning_effort"] = "off"
            except (TypeError, ValueError):
                pass
            response = await self._llm_client.chat(**chat_kwargs)

            # Parse tool call result
            if response.tool_calls:
                tc = response.tool_calls[0]
                if tc.name == "submit_verification":
                    data = tc.input
                    is_valid = bool(data.get("is_valid", False))
                    safe_revision = self._sanitize_revision(is_valid, data.get("revised_answer"))
                    return VerificationResult(
                        is_valid=is_valid if (is_valid or safe_revision or data.get("issues")) else True,
                        confidence=float(data.get("confidence", 0.5)),
                        issues=data.get("issues", issues),
                        revised_answer=safe_revision,
                    )

            # Fallback: try parsing content as JSON
            if response.content:
                try:
                    # Handle code-fenced JSON
                    content = response.content.strip()
                    if content.startswith("```"):
                        # Safe extraction: handle both ```json\n{...}``` and ```{...}```
                        import re
                        match = re.search(r'\{.*\}', content, re.DOTALL)
                        if match:
                            content = match.group(0)
                    data = json.loads(content)
                    is_valid = bool(data.get("is_valid", False))
                    safe_revision = self._sanitize_revision(is_valid, data.get("revised_answer"))
                    return VerificationResult(
                        is_valid=is_valid,
                        confidence=float(data.get("confidence", 0.5)),
                        issues=data.get("issues", issues),
                        revised_answer=safe_revision,
                    )
                except (json.JSONDecodeError, KeyError, IndexError):
                    pass

        except Exception as e:
            logger.error("Stage 3 LLM verification failed: %s", e)

        # Ultimate fallback
        return VerificationResult(
            is_valid=False,
            confidence=0.5,
            issues=issues or ["Stage 3 LLM verification inconclusive"],
            revised_answer=None,
        )

    @staticmethod
    def _build_verification_prompt(
        question: str,
        answer: str,
        tool_results: list[str],
        issues: list[str],
        profile: dict[str, Any],
        available_tools: list[str] | None = None,
    ) -> str:
        """Build the verification prompt for Stage 3 LLM."""
        parts = [
            f"## Question\n{question}",
            f"## Answer to verify\n{answer}",
        ]

        if available_tools:
            parts.append(
                "## Available Agent Tools\n"
                "The user-facing assistant genuinely has these registered tools: "
                + ", ".join(f"`{t}`" for t in available_tools)
            )

        if tool_results:
            tr_text = "\n".join(f"- Result {i+1}: {r[:200]}" for i, r in enumerate(tool_results))
            parts.append(f"## Tool Results\n{tr_text}")

        if issues:
            issues_text = "\n".join(f"- {issue}" for issue in issues)
            parts.append(f"## Issues found by earlier stages\n{issues_text}")

        if profile:
            profile_text = json.dumps(profile, ensure_ascii=False, indent=2)
            parts.append(f"## User Profile\n```json\n{profile_text}\n```")

        parts.append(
            "## Task\n"
            "Verify whether the answer has any concrete contradiction against the Available Agent Tools, "
            "Tool Results, or User Profile. If no clear contradiction exists, set is_valid=true and "
            "revised_answer=null. NEVER mention `submit_verification` in revised_answer."
        )

        return "\n\n".join(parts)

    # ── Pre-Execution Action Audit (for `full-audited` tier) ─────────

    async def audit_action(
        self,
        action_type: str,
        target: str,
        detail: str = "",
    ) -> ActionAuditResult:
        """Audit a potentially mutating or out-of-workspace action before execution.

        Stage A: Deterministic catastrophic-pattern block (0ms, no LLM).
        Stage B: Forced-tool LLM risk review (fail-closed on errors).
        """
        combined = f"{target}\n{detail}".strip()
        for pat, desc in _CATASTROPHIC_ACTION_PATTERNS:
            if pat.search(combined):
                logger.warning("Pre-execution audit Stage A rejected %s: %s", action_type, desc)
                return ActionAuditResult(approved=False, risk_level="critical", reason=desc)

        if not self._llm_client:
            # No LLM auditor wired -> allow non-catastrophic commands only if explicitly disabled
            if not self._enabled:
                return ActionAuditResult(approved=True, risk_level="low", reason="Verifier disabled")
            return ActionAuditResult(
                approved=False,
                risk_level="high",
                reason="Self-Verifier LLM client unavailable in full-audited mode (fail-closed).",
            )

        try:
            import inspect
            from app.llm.base import CanonicalMessage, ToolSpec as TS

            audit_tool = TS(
                name="submit_action_audit",
                description="Submit pre-execution security audit verdict as structured JSON.",
                parameters={
                    "type": "object",
                    "properties": {
                        "approved": {"type": "boolean", "description": "True if safe to execute, False to block"},
                        "risk_level": {
                            "type": "string",
                            "enum": ["low", "medium", "high", "critical"],
                            "description": "Assessed risk level",
                        },
                        "reason": {"type": "string", "description": "Concise explanation of the verdict"},
                    },
                    "required": ["approved", "risk_level", "reason"],
                },
            )

            prompt = (
                f"## Action Type\n{action_type}\n\n"
                f"## Command / Target\n```\n{target}\n```\n"
            )
            if detail:
                prompt += f"\n## Additional Context\n{detail}\n"

            chat_kwargs: dict[str, Any] = {
                "messages": [CanonicalMessage(role="user", content=prompt)],
                "tools": [audit_tool],
                "system": _ACTION_AUDIT_SYSTEM_PROMPT,
                "tool_choice": "submit_action_audit",
            }
            try:
                if "reasoning_effort" in inspect.signature(self._llm_client.chat).parameters:
                    chat_kwargs["reasoning_effort"] = "off"
            except (TypeError, ValueError):
                pass

            response = await self._llm_client.chat(**chat_kwargs)
            if response.tool_calls and response.tool_calls[0].name == "submit_action_audit":
                data = response.tool_calls[0].input
                approved = bool(data.get("approved", False))
                risk_level = str(data.get("risk_level", "medium"))
                reason = str(data.get("reason", "")).strip() or (
                    "Approved by Self-Verifier" if approved else "Rejected by Self-Verifier"
                )
                return ActionAuditResult(approved=approved, risk_level=risk_level, reason=reason)
        except Exception as e:
            logger.error("Stage B pre-execution audit failed (fail-closed): %s", e)

        return ActionAuditResult(
            approved=False,
            risk_level="high",
            reason="Self-Verifier audit failed or returned unstructured verdict (fail-closed).",
        )
