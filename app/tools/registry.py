"""Tool registry with automatic sync/async detection.

Manages tool registration, lookup, and execution. Sync tools are automatically
wrapped with asyncio.to_thread to prevent Event Loop blocking.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import TYPE_CHECKING, Any

from app.llm.base import ToolSpec
from app.tools.base import BaseTool

if TYPE_CHECKING:
    from app.hooks.manager import HookManager
    from app.tools.output_guard import ToolOutputGuard

logger = logging.getLogger(__name__)


class ToolRegistry:
    """Registry for tool management and execution.

    Key behaviors:
    - register(): Adds a tool to the registry
    - execute(): Runs a tool by name, auto-wrapping sync tools with to_thread
    - specs(): Returns all tool specs for LLM consumption
    - Exceptions are caught and returned as "ERROR: ..." strings (never raised)
    """

    def __init__(
        self,
        hook_manager: HookManager | None = None,
        output_guard: ToolOutputGuard | None = None,
    ) -> None:
        self._tools: dict[str, BaseTool] = {}
        self._hooks: HookManager | None = hook_manager
        self._output_guard: ToolOutputGuard | None = output_guard

    @property
    def hook_manager(self) -> HookManager | None:
        return self._hooks

    def set_hook_manager(self, hook_manager: HookManager | None) -> None:
        self._hooks = hook_manager

    @property
    def output_guard(self) -> ToolOutputGuard | None:
        return self._output_guard

    def set_output_guard(self, output_guard: ToolOutputGuard | None) -> None:
        self._output_guard = output_guard

    def register(self, tool: BaseTool) -> None:
        """Register a tool by its name.

        Args:
            tool: BaseTool instance to register.
        """
        self._tools[tool.name] = tool
        logger.info("Registered tool: %s", tool.name)

    def unregister(self, name: str) -> bool:
        """Remove a registered tool by name (used for dynamic MCP unload)."""
        removed = self._tools.pop(name, None) is not None
        if removed:
            logger.info("Unregistered tool: %s", name)
        return removed

    def unregister_prefix(self, prefix: str) -> int:
        """Remove all registered tools whose names start with prefix."""
        targets = [k for k in self._tools if k.startswith(prefix)]
        for name in targets:
            self._tools.pop(name, None)
        if targets:
            logger.info("Unregistered %d tool(s) with prefix '%s'", len(targets), prefix)
        return len(targets)

    def get(self, name: str) -> BaseTool | None:
        """Get a tool by name.

        Args:
            name: Tool name.

        Returns:
            BaseTool instance or None if not found.
        """
        return self._tools.get(name)

    def list_tools(self) -> list[str]:
        """Return all registered tool names."""
        return list(self._tools.keys())

    def specs(self) -> list[ToolSpec]:
        """Return ToolSpec list for all registered tools.

        Used to provide tool definitions to LLM clients.
        """
        return [tool.to_spec() for tool in self._tools.values()]

    async def execute(
        self,
        name: str,
        tool_input: dict[str, Any],
        *,
        conv_id: str = "",
        tool_call_id: str = "",
    ) -> str:
        """Execute a tool by name with given input.

        Automatically detects sync vs async execute methods:
        - Async: awaited directly
        - Sync: wrapped with asyncio.to_thread to prevent Event Loop blocking

        Args:
            name: Tool name.
            tool_input: Arguments dict to pass to tool.execute().

        Returns:
            String result. Errors are returned as "ERROR: ..." strings,
            NEVER raised out of the registry.
        """
        tool = self._tools.get(name)
        if tool is None:
            return f"ERROR: Tool '{name}' not found. Available: {self.list_tools()}"

        effective_input = dict(tool_input) if isinstance(tool_input, dict) else {}

        # Stage 1: PreToolUse Hooks (can deny or transform input; NEVER bypass Stage-2 sandbox)
        if self._hooks is not None:
            try:
                pre = await self._hooks.run_pre_tool_use(name, effective_input)
                if pre.blocked:
                    return f"ERROR: [POLICY_BLOCKED] [PreToolUse hook] {pre.reason}"
                effective_input = pre.updated_input
            except Exception as e:
                logger.warning("PreToolUse hook pipeline error (fail-open): %s", e)

        # Stage 2 + 3: Tool validation/sandbox/audit + execution
        try:
            if inspect.iscoroutinefunction(tool.execute):
                # Async tool — await directly
                result = await tool.execute(**effective_input)
            else:
                # Sync tool — wrap with to_thread to avoid blocking Event Loop
                result = await asyncio.to_thread(tool.execute, **effective_input)

            result_str = str(result)

        except Exception as e:
            error_msg = f"ERROR: Tool '{name}' failed: {type(e).__name__}: {e}"
            logger.error(error_msg, exc_info=True)
            return error_msg

        # Stage 4a: PostToolUse Hooks (output post-processing / compression / quality checks)
        if self._hooks is not None:
            try:
                result_str = await self._hooks.run_post_tool_use(name, effective_input, result_str)
            except Exception as e:
                logger.warning("PostToolUse hook pipeline error (fail-open): %s", e)

        # Stage 4b: Layer-1 ToolOutputGuard (lossless disk spill if still above inline budget)
        if self._output_guard is not None:
            try:
                result_str = await self._output_guard.guard(
                    name,
                    effective_input,
                    result_str,
                    conv_id=conv_id,
                    tool_call_id=tool_call_id,
                )
            except Exception as e:
                logger.warning("ToolOutputGuard error (fail-open): %s", e)

        return result_str
