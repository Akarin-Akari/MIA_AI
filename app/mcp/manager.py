"""MCPManager — manage external MCP servers (stdio / streamable_http / sse) and bridge tools.

Architecture & Runtime Safety:
- Dedicated Owner-Task per server connection: the same asyncio.Task enters and exits
  the `mcp` / `anyio` transport context manager, completely preventing cross-task
  CancelScope RuntimeErrors during dynamic `/mcp remove`, `/mcp reload`, or shutdown.
- Graceful degradation: failing servers record status="error" without crashing startup.
- Atomic config persistence ({path}.tmp -> os.replace) guarded by an instance asyncio.Lock.
- Security boundary: server installation/removal is ONLY exposed to explicit user slash
  commands and management APIs — NEVER exposed as an LLM-callable tool.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.tools.base import BaseTool
from app.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

_NAME_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_MAX_TOOL_RESULT_CHARS = 16000


def _sanitize_ident(raw: str, max_len: int = 28) -> str:
    cleaned = _NAME_SAFE_RE.sub("_", raw.strip()).strip("_")
    return cleaned[:max_len] or "mcp"


def _format_mcp_call_result(result: Any) -> str:
    """Convert an MCP CallToolResult object into a clean string for LLM consumption."""
    is_error = bool(getattr(result, "isError", False))
    content_blocks = getattr(result, "content", None) or []
    parts: list[str] = []

    for block in content_blocks:
        btype = getattr(block, "type", "")
        if btype == "text":
            text = getattr(block, "text", "")
            if text:
                parts.append(text)
        elif btype == "resource":
            res = getattr(block, "resource", None)
            text = getattr(res, "text", "") if res else ""
            if text:
                parts.append(text)
        else:
            try:
                parts.append(json.dumps(block.model_dump(), ensure_ascii=False))
            except Exception:
                parts.append(str(block))

    structured = getattr(result, "structuredContent", None)
    if structured and not parts:
        parts.append(json.dumps(structured, ensure_ascii=False))

    text_out = "\n".join(parts).strip() or "(empty MCP tool output)"
    if len(text_out) > _MAX_TOOL_RESULT_CHARS:
        text_out = text_out[:_MAX_TOOL_RESULT_CHARS] + "\n... [MCP output truncated]"

    if is_error:
        return f"ERROR: MCP tool returned error: {text_out}"
    return text_out


class MCPProxyTool(BaseTool):
    """Bridges one remote MCP tool into MIA's ToolRegistry."""

    def __init__(
        self,
        server_name: str,
        remote_name: str,
        description: str,
        input_schema: dict[str, Any],
        connection: _ManagedMCPConnection,
        call_timeout: float = 30.0,
    ) -> None:
        self._server_name = server_name
        self._remote_name = remote_name
        self._registered_name = f"mcp__{_sanitize_ident(server_name, 20)}__{_sanitize_ident(remote_name, 36)}"
        self._description = f"[MCP:{server_name}] {description or remote_name}"
        self._schema = (
            input_schema
            if isinstance(input_schema, dict) and input_schema.get("type") == "object"
            else {"type": "object", "properties": {}}
        )
        self._connection = connection
        self._call_timeout = call_timeout

    @property
    def name(self) -> str:
        return self._registered_name

    @property
    def description(self) -> str:
        return self._description

    def parameters(self) -> dict[str, Any]:
        return self._schema

    async def execute(self, **kwargs: Any) -> str:
        return await self._connection.call_tool(
            self._remote_name,
            arguments=kwargs,
            timeout=self._call_timeout,
        )


@dataclass
class MCPServerConfig:
    """Persisted configuration for a single MCP server."""

    name: str
    transport: str = "stdio"  # "stdio" | "streamable_http" | "sse"
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True

    def to_storage_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "transport": self.transport,
            "enabled": self.enabled,
        }
        if self.transport == "stdio":
            data["command"] = self.command
            data["args"] = list(self.args)
            if self.cwd:
                data["cwd"] = self.cwd
            if self.env:
                data["env"] = dict(self.env)
        else:
            data["url"] = self.url
            if self.headers:
                data["headers"] = dict(self.headers)
        return data

    @classmethod
    def from_storage_dict(cls, name: str, raw: dict[str, Any]) -> MCPServerConfig:
        transport = str(raw.get("transport") or raw.get("type") or "").strip().lower()
        url_val = str(raw.get("url") or raw.get("serverUrl") or "")
        if not transport:
            transport = "stdio" if raw.get("command") else "streamable_http"
        if transport in ("http", "streamable-http", "streamablehttp"):
            transport = "streamable_http"
        if "disabled" in raw and "enabled" not in raw:
            enabled = not bool(raw["disabled"])
        else:
            enabled = bool(raw.get("enabled", True))
        return cls(
            name=name,
            transport=transport,
            command=str(raw.get("command") or ""),
            args=[str(a) for a in (raw.get("args") or [])],
            env={str(k): str(v) for k, v in (raw.get("env") or {}).items()},
            cwd=str(raw.get("cwd") or ""),
            url=url_val,
            headers={str(k): str(v) for k, v in (raw.get("headers") or {}).items()},
            enabled=enabled,
        )


class _ManagedMCPConnection:
    """Owns a single MCP ClientSession inside a dedicated lifecycle task."""

    def __init__(self, config: MCPServerConfig, connect_timeout: float = 15.0) -> None:
        self.config = config
        self._connect_timeout = connect_timeout
        self._task: asyncio.Task[None] | None = None
        self._ready_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._session: Any = None
        self._tools: list[Any] = []
        self._error: str | None = None

    @property
    def connected(self) -> bool:
        return self._session is not None and self._error is None and self._task is not None and not self._task.done()

    @property
    def tools(self) -> list[Any]:
        return list(self._tools)

    @property
    def error(self) -> str | None:
        return self._error

    async def start(self) -> list[Any]:
        """Spawn the owner task and wait for MCP initialize + list_tools."""
        self._ready_event.clear()
        self._stop_event.clear()
        self._error = None
        self._task = asyncio.create_task(self._lifecycle_runner(), name=f"mcp:{self.config.name}")

        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=self._connect_timeout)
        except asyncio.TimeoutError:
            self._error = f"Connection timed out after {self._connect_timeout:.0f}s"
            await self.close()
            raise TimeoutError(self._error)

        if self._error:
            err = self._error
            await self.close()
            raise RuntimeError(err)

        return list(self._tools)

    async def _lifecycle_runner(self) -> None:
        """Runs entirely inside ONE task so anyio cancel scopes enter & exit cleanly."""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        try:
            if self.config.transport == "stdio":
                if not self.config.command:
                    raise ValueError("stdio MCP server requires 'command'.")
                merged_env = dict(os.environ)
                merged_env.update(self.config.env)
                params = StdioServerParameters(
                    command=self.config.command,
                    args=self.config.args,
                    env=merged_env,
                    cwd=self.config.cwd or None,
                )
                # Redirect child stderr to os.devnull so MCP startup banners never corrupt TUI frames
                errlog_file = open(os.devnull, "w", encoding="utf-8")
                try:
                    async with stdio_client(params, errlog=errlog_file) as (read_stream, write_stream):
                        async with ClientSession(read_stream, write_stream) as session:
                            await session.initialize()
                            tools_resp = await session.list_tools()
                            self._session = session
                            self._tools = list(getattr(tools_resp, "tools", []) or [])
                            self._ready_event.set()
                            await self._stop_event.wait()
                finally:
                    errlog_file.close()

            elif self.config.transport == "sse":
                from mcp.client.sse import sse_client

                if not self.config.url:
                    raise ValueError("SSE MCP server requires 'url'.")
                async with sse_client(
                    self.config.url,
                    headers=self.config.headers or None,
                ) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        tools_resp = await session.list_tools()
                        self._session = session
                        self._tools = list(getattr(tools_resp, "tools", []) or [])
                        self._ready_event.set()
                        await self._stop_event.wait()

            elif self.config.transport == "streamable_http":
                from mcp.client.streamable_http import streamable_http_client

                if not self.config.url:
                    raise ValueError("Streamable HTTP MCP server requires 'url'.")
                http_client = None
                if self.config.headers:
                    try:
                        import httpx

                        http_client = httpx.AsyncClient(headers=self.config.headers)
                    except ImportError:
                        http_client = None
                try:
                    async with streamable_http_client(
                        self.config.url,
                        http_client=http_client,
                    ) as streams:
                        read_stream, write_stream = streams[0], streams[1]
                        async with ClientSession(read_stream, write_stream) as session:
                            await session.initialize()
                            tools_resp = await session.list_tools()
                            self._session = session
                            self._tools = list(getattr(tools_resp, "tools", []) or [])
                            self._ready_event.set()
                            await self._stop_event.wait()
                finally:
                    if http_client is not None:
                        await http_client.aclose()
            else:
                raise ValueError(f"Unsupported MCP transport: '{self.config.transport}'")

        except asyncio.CancelledError:
            raise
        except Exception as e:
            if isinstance(e, BaseExceptionGroup) and e.exceptions:
                sub = e.exceptions[0]
                self._error = f"{type(sub).__name__}: {sub}"
            else:
                self._error = f"{type(e).__name__}: {e}"
            logger.warning("MCP server '%s' failed: %s", self.config.name, self._error)
        finally:
            self._session = None
            self._ready_event.set()

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float = 30.0,
    ) -> str:
        if not self.connected or self._session is None:
            return f"ERROR: MCP server '{self.config.name}' is not connected."
        try:
            result = await asyncio.wait_for(
                self._session.call_tool(tool_name, arguments=arguments),
                timeout=timeout,
            )
            return _format_mcp_call_result(result)
        except asyncio.TimeoutError:
            return f"ERROR: MCP tool '{tool_name}' on '{self.config.name}' timed out after {timeout:.0f}s."
        except Exception as e:
            return f"ERROR: MCP tool '{tool_name}' failed: {type(e).__name__}: {e}"

    async def close(self) -> None:
        """Signal owner task to tear down cleanly in its own cancel scope."""
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except (asyncio.CancelledError, Exception):
                    pass
            except Exception:
                pass
        self._task = None
        self._session = None


@dataclass
class MCPToolMetadata:
    """Cached metadata & schema for one remote MCP tool (used in lazy progressive disclosure)."""

    server_name: str
    tool_name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})

    @property
    def qualified_name(self) -> str:
        return f"{self.server_name}:{self.tool_name}"

    def compact_schema(self) -> dict[str, Any]:
        """Return a token-efficient parameter schema preserving types, enums, and required flags."""
        raw = self.input_schema if isinstance(self.input_schema, dict) else {}
        props = raw.get("properties")
        required = list(raw.get("required") or [])
        if not isinstance(props, dict) or not props:
            return {"required": required, "properties": {}}
        compact_props: dict[str, Any] = {}
        for k, v in props.items():
            if not isinstance(v, dict):
                continue
            entry: dict[str, Any] = {}
            if "type" in v:
                entry["type"] = v["type"]
            if "enum" in v and isinstance(v["enum"], list):
                entry["enum"] = v["enum"][:12]
            if "default" in v:
                entry["default"] = v["default"]
            if "items" in v and isinstance(v["items"], dict) and "type" in v["items"]:
                entry["items"] = {"type": v["items"]["type"]}
            desc = str(v.get("description") or "").strip()
            if desc:
                entry["desc"] = desc[:140] + ("…" if len(desc) > 140 else "")
            compact_props[k] = entry
        return {"required": required, "properties": compact_props}

    def format_for_llm(self) -> str:
        """Render concise, high-signal tool specification for `tool_search` output."""
        desc = " ".join((self.description or self.tool_name).split())
        if len(desc) > 220:
            desc = desc[:217] + "..."
        schema_json = json.dumps(self.compact_schema(), ensure_ascii=False)
        return (
            f"### {self.server_name} :: `{self.tool_name}`\n"
            f"- Description: {desc}\n"
            f"- Parameters: `{schema_json}`\n"
            f"- Call via: `call_mcp_tool(server=\"{self.server_name}\", tool_name=\"{self.tool_name}\", arguments={{...}})`"
        )


def _tokenize_search(text: str) -> list[str]:
    return [tok for tok in re.split(r"[^a-z0-9\u4e00-\u9fff]+", (text or "").lower()) if tok]


class MCPManager:
    """Manages persistent MCP server configs, active sessions, and ToolRegistry bridging."""

    def __init__(
        self,
        config_path: str = "config/mcp_servers.json",
        tool_registry: ToolRegistry | None = None,
        lazy_tools: bool = False,
    ) -> None:
        self._config_path = Path(config_path)
        self._registry = tool_registry
        self._lazy_tools = bool(lazy_tools)
        self._lock = asyncio.Lock()
        self._configs: dict[str, MCPServerConfig] = {}
        self._connections: dict[str, _ManagedMCPConnection] = {}
        self._tool_catalog: dict[str, list[MCPToolMetadata]] = {}
        self._status: dict[str, dict[str, Any]] = {}
        self._load_config_sync()

    @property
    def lazy_tools(self) -> bool:
        return self._lazy_tools

    def attach_registry(self, registry: ToolRegistry) -> None:
        self._registry = registry

    def _load_config_sync(self) -> None:
        if not self._config_path.exists():
            self._configs = {}
            return
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            servers = raw.get("mcpServers", {}) if isinstance(raw, dict) else {}
            self._configs = {
                str(name): MCPServerConfig.from_storage_dict(str(name), cfg)
                for name, cfg in servers.items()
                if isinstance(cfg, dict)
            }
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to load MCP config '%s': %s", self._config_path, e)
            self._configs = {}

    def _save_config_atomic_sync(self) -> None:
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "mcpServers": {
                name: cfg.to_storage_dict()
                for name, cfg in sorted(self._configs.items())
            }
        }
        tmp_path = self._config_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, self._config_path)

    async def connect_all(self, concurrency: int = 8) -> dict[str, dict[str, Any]]:
        """Connect all enabled MCP servers concurrently with bounded concurrency & isolated errors."""
        enabled_names: list[str] = []
        for name, cfg in list(self._configs.items()):
            if not cfg.enabled:
                self._status[name] = {"status": "disabled", "tools": [], "error": None}
            else:
                enabled_names.append(name)

        if enabled_names:
            sem = asyncio.Semaphore(max(1, int(concurrency)))

            async def _connect_one(srv_name: str) -> None:
                async with sem:
                    try:
                        await self.connect_server(srv_name)
                    except Exception as e:
                        logger.warning("Unexpected error connecting MCP '%s': %s", srv_name, e)

            await asyncio.gather(*(_connect_one(n) for n in enabled_names))
        return self.list_servers()

    async def connect_server(self, name: str, *, connect_timeout: float = 15.0) -> dict[str, Any]:
        """Connect (or reconnect) a single configured MCP server and register its tools.

        Releases self._lock during the slow subprocess/network handshake so multiple
        servers can initialize concurrently without serializing startup.
        """
        async with self._lock:
            cfg = self._configs.get(name)
            if cfg is None:
                raise KeyError(f"MCP server '{name}' is not configured.")
            await self._disconnect_server_locked(name)
            conn = _ManagedMCPConnection(cfg, connect_timeout=connect_timeout)

        try:
            remote_tools = await conn.start()
        except Exception as e:
            async with self._lock:
                self._status[name] = {
                    "status": "error",
                    "tools": [],
                    "error": str(e),
                }
                return self._server_summary(name)

        async with self._lock:
            # Handle race where server was removed/disabled while handshake was in flight
            cur_cfg = self._configs.get(name)
            if cur_cfg is None or not cur_cfg.enabled:
                await conn.close()
                if cur_cfg is not None:
                    self._status[name] = {"status": "disabled", "tools": [], "error": None}
                    return self._server_summary(name)
                return {"name": name, "status": "removed", "tools": [], "tool_count": 0, "error": None}

            self._connections[name] = conn
            registered_names: list[str] = []
            metas: list[MCPToolMetadata] = []
            for rt in remote_tools:
                rname = str(getattr(rt, "name", "tool") or "tool")
                rdesc = str(getattr(rt, "description", "") or "")
                # mcp 2.x uses snake_case `input_schema`; mcp 1.x used camelCase `inputSchema`
                rschema = getattr(rt, "input_schema", None) or getattr(rt, "inputSchema", None) or {}
                if not isinstance(rschema, dict):
                    rschema = {"type": "object", "properties": {}}
                metas.append(MCPToolMetadata(
                    server_name=name,
                    tool_name=rname,
                    description=rdesc,
                    input_schema=rschema,
                ))
                if self._lazy_tools:
                    registered_names.append(rname)
                elif self._registry is not None:
                    proxy = MCPProxyTool(
                        server_name=name,
                        remote_name=rname,
                        description=rdesc,
                        input_schema=rschema,
                        connection=conn,
                    )
                    self._registry.register(proxy)
                    registered_names.append(proxy.name)

            self._tool_catalog[name] = metas
            self._status[name] = {
                "status": "connected",
                "tools": registered_names,
                "error": None,
            }
            logger.info(
                "Connected MCP server '%s' with %d tool(s) (mode=%s)",
                name,
                len(metas),
                "lazy" if self._lazy_tools else "eager",
            )
            return self._server_summary(name)

    async def _disconnect_server_locked(self, name: str) -> None:
        conn = self._connections.pop(name, None)
        self._tool_catalog.pop(name, None)
        if conn is not None:
            await conn.close()
        if self._registry is not None and not self._lazy_tools:
            prefix = f"mcp__{_sanitize_ident(name, 20)}__"
            self._registry.unregister_prefix(prefix)

    # ── Lazy Progressive Disclosure Helpers (L1 Catalog / L2 Search / L3 Dispatch)

    def total_catalog_tools(self) -> int:
        """Total number of remote MCP tools available across all connected servers."""
        return sum(len(items) for items in self._tool_catalog.values())

    def resolve_server_name(self, raw_server: str) -> str | None:
        """Resolve server name case-insensitively (e.g. 'github' -> 'GitHub')."""
        target = (raw_server or "").strip()
        if not target:
            return None
        if target in self._configs or target in self._tool_catalog:
            return target
        lower = target.lower()
        for name in self._configs:
            if name.lower() == lower or _sanitize_ident(name, 20).lower() == lower:
                return name
        for name in self._tool_catalog:
            if name.lower() == lower:
                return name
        return None

    def resolve_tool_ref(self, server: str, tool_name: str) -> tuple[str | None, str]:
        """Normalize (server, tool_name), accepting 'server:tool' or 'mcp__server__tool' forms."""
        srv = (server or "").strip()
        tname = (tool_name or "").strip()
        if tname.startswith("mcp__") and "__" in tname[5:]:
            parts = tname.split("__", 2)
            if len(parts) == 3:
                srv = srv or parts[1]
                tname = parts[2]
        elif ":" in tname and not srv:
            left, right = tname.split(":", 1)
            srv, tname = left.strip(), right.strip()
        elif "/" in tname and not srv:
            left, right = tname.split("/", 1)
            srv, tname = left.strip(), right.strip()

        resolved_srv = self.resolve_server_name(srv) if srv else None
        if resolved_srv is None and tname:
            # Unique tool name match across connected servers
            matches = [
                (s_name, m.tool_name)
                for s_name, items in self._tool_catalog.items()
                for m in items
                if m.tool_name == tname or m.tool_name.lower() == tname.lower()
            ]
            if len(matches) == 1:
                return matches[0]
        return resolved_srv, tname

    def get_tool_metadata(self, server: str, tool_name: str) -> MCPToolMetadata | None:
        """Find cached MCPToolMetadata for a connected server + tool name."""
        resolved_srv, clean_tool = self.resolve_tool_ref(server, tool_name)
        if not resolved_srv:
            return None
        items = self._tool_catalog.get(resolved_srv, [])
        lower_t = clean_tool.lower()
        for meta in items:
            if meta.tool_name == clean_tool or meta.tool_name.lower() == lower_t:
                return meta
        return None

    def search_tools(
        self,
        query: str = "",
        server: str = "",
        max_results: int = 6,
    ) -> list[MCPToolMetadata]:
        """Search cached MCP tools by keyword, server filter, or `select:srv:tool,...` syntax."""
        limit = max(1, min(15, int(max_results or 6)))
        q = (query or "").strip()
        srv_filter = self.resolve_server_name(server) if server.strip() else None

        # 1. Claude-Code-style direct select syntax: `select:GitHub:search_code,akari-mem:get_stats`
        if q.lower().startswith("select:"):
            raw_refs = [r.strip() for r in q[7:].split(",") if r.strip()]
            picked: list[MCPToolMetadata] = []
            seen: set[tuple[str, str]] = set()
            for ref in raw_refs:
                meta = self.get_tool_metadata(srv_filter or "", ref)
                if meta and (meta.server_name, meta.tool_name) not in seen:
                    picked.append(meta)
                    seen.add((meta.server_name, meta.tool_name))
            return picked[:limit]

        # Collect candidate pool (optionally filtered by server)
        candidates: list[MCPToolMetadata] = []
        for s_name in sorted(self._tool_catalog.keys(), key=str.lower):
            if srv_filter and s_name != srv_filter:
                continue
            candidates.extend(self._tool_catalog[s_name])

        if not candidates:
            return []

        if not q:
            return candidates[:limit]

        # 2. Check exact match first (e.g. query="akari-mem:get_stats" or exact tool name)
        exact = self.get_tool_metadata(srv_filter or "", q)
        if exact is not None:
            return [exact]

        # 3. Weighted lexical + token scoring (server name + tool name + description + arg keys)
        q_lower = q.lower()
        q_tokens = _tokenize_search(q)
        scored: list[tuple[float, MCPToolMetadata]] = []

        for meta in candidates:
            s_low = meta.server_name.lower()
            t_low = meta.tool_name.lower()
            d_low = (meta.description or "").lower()
            props = meta.input_schema.get("properties") if isinstance(meta.input_schema, dict) else {}
            p_low = " ".join(str(k).lower() for k in (props.keys() if isinstance(props, dict) else ()))

            score = 0.0
            if q_lower == t_low or q_lower == f"{s_low}:{t_low}":
                score += 100.0
            elif q_lower in t_low:
                score += 24.0
            if q_lower in s_low:
                score += 16.0
            if q_lower in d_low:
                score += 10.0

            s_toks = set(_tokenize_search(s_low))
            t_toks = set(_tokenize_search(t_low))
            d_toks = set(_tokenize_search(d_low))
            p_toks = set(_tokenize_search(p_low))

            for tok in q_tokens:
                if tok in t_toks:
                    score += 12.0
                elif tok in t_low:
                    score += 8.0
                if tok in s_toks:
                    score += 9.0
                elif tok in s_low:
                    score += 5.0
                if tok in d_toks or tok in d_low:
                    score += 3.5
                if tok in p_toks:
                    score += 2.0

            if score > 0:
                scored.append((score, meta))

        scored.sort(key=lambda pair: (-pair[0], pair[1].server_name.lower(), pair[1].tool_name.lower()))
        return [m for _, m in scored[:limit]]

    def build_prompt_catalog(self) -> str:
        """Render ultra-compact L1 MCP tool name index for system prompt (~5 tokens per tool).

        Deterministic alphabetical ordering guarantees stable prefix bytes for KV caching.
        """
        if not self._lazy_tools or not self._tool_catalog:
            return ""

        total = self.total_catalog_tools()
        if total == 0:
            return ""

        lines: list[str] = [
            f"## Available MCP Servers (Lazy Progressive Disclosure — {len(self._tool_catalog)} servers, {total} tools)",
            "To avoid bloating context with full JSON schemas, only tool names are listed below.",
            "Workflow: 1) Call `tool_search(query=..., server=...)` to inspect exact parameter schemas -> 2) Call `call_mcp_tool(server=..., tool_name=..., arguments={...})` to execute.",
        ]
        for s_name in sorted(self._tool_catalog.keys(), key=str.lower):
            metas = self._tool_catalog[s_name]
            if not metas:
                continue
            names_csv = ", ".join(m.tool_name for m in metas)
            lines.append(f"- **{s_name}** ({len(metas)}): {names_csv}")
        return "\n".join(lines)

    async def call_tool(
        self,
        server: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> str:
        """Dispatch a tool call to a connected MCP server with helpful schema hints on error."""
        resolved_srv, clean_tool = self.resolve_tool_ref(server, tool_name)
        if not resolved_srv:
            available = ", ".join(sorted(self._tool_catalog.keys(), key=str.lower)) or "(none)"
            return (
                f"ERROR: MCP server '{server}' not found or ambiguous for tool '{tool_name}'. "
                f"Connected servers: [{available}]. Use `tool_search` first."
            )

        cfg = self._configs.get(resolved_srv)
        if cfg is not None and not cfg.enabled:
            return (
                f"ERROR: MCP server '{resolved_srv}' is currently disabled. "
                f"Ask the user to enable it via `/mcp enable {resolved_srv}`."
            )

        conn = self._connections.get(resolved_srv)
        if conn is None or not conn.connected:
            return (
                f"ERROR: MCP server '{resolved_srv}' is not connected. "
                f"Ask the user to check `/mcp` or run `/mcp reload {resolved_srv}`."
            )

        meta = self.get_tool_metadata(resolved_srv, clean_tool)
        if meta is None:
            avail_tools = [m.tool_name for m in self._tool_catalog.get(resolved_srv, [])][:20]
            return (
                f"ERROR: Tool '{clean_tool}' not found on MCP server '{resolved_srv}'. "
                f"Available tools: {avail_tools}. Use `tool_search(server=\"{resolved_srv}\")`."
            )

        args = arguments if isinstance(arguments, dict) else {}
        # Lightweight pre-flight required-parameter check so edge models get instant self-correction
        required = list((meta.input_schema or {}).get("required") or [])
        missing = [req for req in required if req not in args]
        if missing:
            return (
                f"ERROR: Missing required argument(s) {missing} for `{resolved_srv}:{meta.tool_name}`.\n"
                f"Expected schema:\n{meta.format_for_llm()}"
            )

        if timeout is None:
            timeout = 120.0 if resolved_srv == "fast-context" else 45.0
        result = await conn.call_tool(meta.tool_name, arguments=args, timeout=timeout)
        if result.startswith("ERROR:"):
            # Attach compact schema hint on error to help the LLM self-correct in 1 step
            return f"{result}\n\nTool schema hint:\n{meta.format_for_llm()}"
        return result

    async def add_server(
        self,
        name: str,
        transport: str = "stdio",
        command: str = "",
        args: list[str] | None = None,
        url: str = "",
        headers: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str = "",
        enabled: bool = True,
        connect: bool = True,
    ) -> dict[str, Any]:
        """Persist a new MCP server config and optionally connect it immediately."""
        clean_name = _sanitize_ident(name, 32)
        if not clean_name:
            raise ValueError("MCP server name is required.")

        norm_transport = transport.strip().lower()
        if norm_transport in ("http", "streamable-http"):
            norm_transport = "streamable_http"
        if norm_transport not in ("stdio", "streamable_http", "sse"):
            raise ValueError(f"Unsupported transport '{transport}'. Use stdio, streamable_http, or sse.")

        if norm_transport == "stdio" and not command.strip():
            raise ValueError("stdio MCP server requires a command (e.g. npx, uvx, python3).")
        if norm_transport in ("streamable_http", "sse") and not url.strip():
            raise ValueError(f"{norm_transport} MCP server requires a URL.")

        cfg = MCPServerConfig(
            name=clean_name,
            transport=norm_transport,
            command=command.strip(),
            args=list(args or []),
            env=dict(env or {}),
            cwd=cwd.strip(),
            url=url.strip(),
            headers=dict(headers or {}),
            enabled=bool(enabled),
        )

        async with self._lock:
            self._configs[clean_name] = cfg
            await asyncio.to_thread(self._save_config_atomic_sync)
            self._status[clean_name] = {
                "status": "configured" if cfg.enabled else "disabled",
                "tools": [],
                "error": None,
            }

        if connect and cfg.enabled:
            return await self.connect_server(clean_name)
        return self._server_summary(clean_name)

    async def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        """Hot-toggle an MCP server ON (connect + register tools) or OFF (disconnect + unregister)."""
        async with self._lock:
            cfg = self._configs.get(name)
            if cfg is None:
                raise KeyError(f"MCP server '{name}' is not configured.")
            cfg.enabled = bool(enabled)
            await asyncio.to_thread(self._save_config_atomic_sync)
            if not cfg.enabled:
                await self._disconnect_server_locked(name)
                self._status[name] = {"status": "disabled", "tools": [], "error": None}
                return self._server_summary(name)

        return await self.connect_server(name)

    async def import_from_file(
        self,
        source_path: str,
        *,
        default_enabled: bool = True,
        overwrite: bool = False,
        connect: bool = False,
    ) -> list[str]:
        """Import MCP server definitions from an Antigravity / Claude mcp_config.json file."""
        src = Path(source_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"MCP config file not found: {src}")
        raw = json.loads(await asyncio.to_thread(src.read_text, "utf-8"))
        servers = raw.get("mcpServers", {}) if isinstance(raw, dict) else {}
        if not isinstance(servers, dict):
            raise ValueError("Source JSON does not contain a valid 'mcpServers' object.")

        imported: list[str] = []
        async with self._lock:
            for raw_name, raw_cfg in servers.items():
                if not isinstance(raw_cfg, dict):
                    continue
                name = _sanitize_ident(str(raw_name), 32)
                if not name:
                    continue
                if name in self._configs and not overwrite:
                    continue
                cfg = MCPServerConfig.from_storage_dict(name, raw_cfg)
                if "enabled" not in raw_cfg and "disabled" not in raw_cfg:
                    cfg.enabled = bool(default_enabled)
                self._configs[name] = cfg
                self._status[name] = {
                    "status": "configured" if cfg.enabled else "disabled",
                    "tools": [],
                    "error": None,
                }
                imported.append(name)
            await asyncio.to_thread(self._save_config_atomic_sync)

        if connect and imported:
            await self.connect_all()
        return imported

    async def remove_server(self, name: str) -> bool:
        """Disconnect, unregister tools, and delete MCP server config."""
        async with self._lock:
            if name not in self._configs:
                return False
            await self._disconnect_server_locked(name)
            self._configs.pop(name, None)
            self._status.pop(name, None)
            await asyncio.to_thread(self._save_config_atomic_sync)
            return True

    async def reload(self, name: str | None = None) -> dict[str, dict[str, Any]]:
        """Reload config from disk and reconnect one or all servers."""
        async with self._lock:
            self._load_config_sync()
        if name:
            await self.connect_server(name)
        else:
            await self.close_all()
            await self.connect_all()
        return self.list_servers()

    async def close_all(self) -> None:
        """Cleanly close all active MCP sessions (call during app shutdown)."""
        async with self._lock:
            for name in list(self._connections.keys()):
                await self._disconnect_server_locked(name)
                if name in self._status:
                    self._status[name]["status"] = "disconnected"
                    self._status[name]["tools"] = []

    def _server_summary(self, name: str) -> dict[str, Any]:
        cfg = self._configs[name]
        st = self._status.get(name, {"status": "configured", "tools": [], "error": None})
        return {
            "name": name,
            "transport": cfg.transport,
            "command": cfg.command,
            "args": cfg.args,
            "url": cfg.url,
            "enabled": cfg.enabled,
            "status": st.get("status", "configured"),
            "tools": list(st.get("tools", [])),
            "tool_count": len(st.get("tools", [])),
            "error": st.get("error"),
        }

    def list_servers(self) -> dict[str, dict[str, Any]]:
        """Return status summary dict for all configured MCP servers."""
        return {name: self._server_summary(name) for name in sorted(self._configs.keys())}
