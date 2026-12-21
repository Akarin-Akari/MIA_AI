"""Generic tool & session lifecycle Hook bus (`PreToolUse`, `PostToolUse`, `SessionStart`, `UserPromptSubmit`, `Stop`)."""

from app.hooks.manager import (
    ALL_HOOK_EVENTS,
    EVENT_POST_TOOL_USE,
    EVENT_PRE_TOOL_USE,
    EVENT_SESSION_START,
    EVENT_STOP,
    EVENT_USER_PROMPT_SUBMIT,
    HookManager,
    HookMatcherGroup,
    HookSpec,
    PreToolUseResult,
    SessionStartResult,
    StopHookResult,
    UserPromptSubmitResult,
)

__all__ = [
    "ALL_HOOK_EVENTS",
    "EVENT_PRE_TOOL_USE",
    "EVENT_POST_TOOL_USE",
    "EVENT_SESSION_START",
    "EVENT_USER_PROMPT_SUBMIT",
    "EVENT_STOP",
    "HookManager",
    "HookMatcherGroup",
    "HookSpec",
    "PreToolUseResult",
    "SessionStartResult",
    "UserPromptSubmitResult",
    "StopHookResult",
]
