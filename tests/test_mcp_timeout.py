from unittest.mock import AsyncMock

import pytest

from app.mcp.manager import MCPManager, MCPToolMetadata


@pytest.mark.asyncio
@pytest.mark.parametrize("server, default", [("fast-context", 120.0), ("other", 45.0)])
async def test_server_timeout_preserves_explicit_override(tmp_path, server, default):
    manager = MCPManager(tmp_path / "mcp.json", lazy_tools=True)
    conn = AsyncMock(connected=True)
    conn.call_tool.return_value = "ok"
    manager._connections[server] = conn
    manager._tool_catalog[server] = [MCPToolMetadata(server, "search", "test")]

    for opts, expected in [({}, default), ({"timeout": 17.0}, 17.0)]:
        assert await manager.call_tool(server, "search", {}, **opts) == "ok"
        assert conn.call_tool.call_args.kwargs["timeout"] == expected
