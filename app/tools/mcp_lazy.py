"""Lazy Progressive Disclosure MCP meta-tools (`tool_search` & `call_mcp_tool`).

Hybrid architecture combining the best of Claude Code ToolSearch and Antigravity Lazy MCP:
- Fixed `tools[]` schema (only 2 small meta-tools) -> 100% KV prefix cache preservation
  on single-slot local LLM engines (e.g. llama.cpp), avoiding 50K-token schema bloat.
- L1 (System Prompt): Compact server -> tool name catalog (~5 tokens/tool).
- L2 (`tool_search`): On-demand search/select returning compact parameter JSON schemas
  appended as normal tool_result messages (zero prefix cache invalidation).
- L3 (`call_mcp_tool`): Unified dispatcher with case-insensitive server resolution,
  stringified-JSON argument tolerance, and inline schema self-correction hints on error.
"""

from __future__ import annotations

import json
from typing import Any

from app.mcp.manager import MCPManager
from app.tools.base import BaseTool


class ToolSearchTool(BaseTool):
    """Search deferred MCP tools and return their exact parameter schemas on demand."""

    def __init__(self, mcp_manager: MCPManager) -> None:
        self._mcp = mcp_manager

    @property
    def name(self) -> str:
        return "tool_search"

    @property
    def description(self) -> str:
        return (
            "Search connected MCP servers for deferred tools and fetch their exact parameter schemas "
            "before calling `call_mcp_tool`. Supports keyword search (e.g. query='github search repo'), "
            "server listing (server='akari-mem'), or exact selection (query='select:GitHub:search_code,context7:query-docs')."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Search keywords (e.g. 'memory stats', 'read weixin article') or "
                        "exact 'select:server:tool,...' list. Leave empty with `server` to list tools on that server."
                    ),
                },
                "server": {
                    "type": "string",
                    "description": "Optional MCP server name filter (case-insensitive, e.g. 'GitHub', 'akari-mem').",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of tool schemas to return (1-15, default 6).",
                },
            },
            "required": [],
        }

    async def execute(
        self,
        query: str = "",
        server: str = "",
        max_results: int = 6,
    ) -> str:
        total_tools = self._mcp.total_catalog_tools()
        if total_tools == 0:
            return "No MCP tools are currently connected. Ask the user to enable servers via `/mcp`."

        matches = self._mcp.search_tools(query=query, server=server, max_results=max_results)
        if not matches:
            connected = sorted(
                name for name, info in self._mcp.list_servers().items() if info.get("status") == "connected"
            )
            return (
                f"No deferred MCP tools matched query={query!r} server={server!r}.\n"
                f"Connected MCP servers ({len(connected)}): {', '.join(connected)}.\n"
                "Tip: Try shorter English/keyword terms or pass `server='<name>'` with an empty query."
            )

        header = (
            f"Found {len(matches)} matching MCP tool schema(s) "
            f"(out of {total_tools} deferred MCP tools):"
        )
        blocks = [header] + [m.format_for_llm() for m in matches]
        return "\n\n".join(blocks)


class CallMCPTool(BaseTool):
    """Execute a deferred MCP tool on any connected MCP server."""

    def __init__(self, mcp_manager: MCPManager) -> None:
        self._mcp = mcp_manager

    @property
    def name(self) -> str:
        return "call_mcp_tool"

    @property
    def description(self) -> str:
        return (
            "Invoke a deferred tool on a connected MCP server. "
            "Use `tool_search` first if you are unsure of the exact parameter names or required fields."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "description": "Connected MCP server name (e.g. 'akari-mem', 'context7', 'GitHub').",
                },
                "tool_name": {
                    "type": "string",
                    "description": "Exact tool name on that server (e.g. 'get_stats', 'resolve-library-id').",
                },
                "arguments": {
                    "type": "object",
                    "description": "JSON object of arguments matching the tool's parameter schema (default {}).",
                },
            },
            "required": ["server", "tool_name"],
        }

    async def execute(
        self,
        server: str = "",
        tool_name: str = "",
        arguments: dict[str, Any] | str | None = None,
    ) -> str:
        if not (tool_name or "").strip():
            return "ERROR: 'tool_name' is required for call_mcp_tool."

        parsed_args: dict[str, Any] = {}
        if isinstance(arguments, dict):
            parsed_args = arguments
        elif isinstance(arguments, str) and arguments.strip():
            try:
                loaded = json.loads(arguments)
                if isinstance(loaded, dict):
                    parsed_args = loaded
                else:
                    return "ERROR: 'arguments' must be a JSON object (key-value map)."
            except json.JSONDecodeError as e:
                return f"ERROR: Failed to parse 'arguments' JSON string: {e}"
        elif arguments is not None:
            return "ERROR: 'arguments' must be a JSON object."

        return await self._mcp.call_tool(
            server=server,
            tool_name=tool_name,
            arguments=parsed_args,
        )
