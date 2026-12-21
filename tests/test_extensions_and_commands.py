"""End-to-end tests for effort control, session resume, manual & 92% auto-compact, Skills, MCP, and slash commands."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.agent.compactor import ContextCompactor
from app.agent.core import AgentExecutor
from app.agent.verifier import SelfVerifier
from app.commands.router import SlashCommandRouter
from app.llm.base import CanonicalMessage, LLMChunk, LLMResponse
from app.llm.openai_client import OpenAIClient
from app.mcp.manager import MCPManager
from app.memory.manager import MemoryManager
from app.memory.markdown_store import MarkdownMemory
from app.memory.retriever import NoOpRetriever
from app.memory.sqlite_store import SQLiteStore
from app.memory.working import WorkingMemory
from app.skills.manager import SkillManager
from app.tools.load_skill import LoadSkillTool
from app.tools.registry import ToolRegistry


class _ControllableFakeLLM:
    """Fake streaming LLM with runtime effort support and canned summary/chat replies."""

    def __init__(self, reply: str = "OK reply", summary_reply: str = "Compact summary checkpoint.") -> None:
        self._effort = "medium"
        self.reply = reply
        self.summary_reply = summary_reply
        self.seen_efforts: list[str] = []

    @property
    def reasoning_effort(self) -> str:
        return self._effort

    def set_reasoning_effort(self, effort: str) -> str:
        if effort not in ("off", "low", "medium", "high", "xhigh"):
            raise ValueError(f"bad effort: {effort}")
        self._effort = effort
        return effort

    async def chat(
        self,
        messages,
        tools=None,
        system=None,
        tool_choice=None,
        reasoning_effort=None,
    ) -> LLMResponse:
        eff = reasoning_effort or self._effort
        self.seen_efforts.append(eff)
        if system and "context compactor" in system.lower():
            return LLMResponse(content=self.summary_reply, stop_reason="end_turn", prompt_tokens=120)
        return LLMResponse(content=self.reply, stop_reason="end_turn", prompt_tokens=80)

    async def chat_stream(
        self,
        messages,
        tools=None,
        system=None,
        tool_choice=None,
        reasoning_effort=None,
    ):
        eff = reasoning_effort or self._effort
        self.seen_efforts.append(eff)
        if eff != "off":
            yield LLMChunk(type="thinking", delta=f"thinking at {eff}")
        yield LLMChunk(type="content", delta=self.reply)
        yield LLMChunk(
            type="done",
            response=LLMResponse(
                content=self.reply,
                thinking="" if eff == "off" else f"thinking at {eff}",
                stop_reason="end_turn",
                prompt_tokens=100,
            ),
        )


async def _build_test_stack(
    tmp_path: Path,
    context_window_tokens: int = 131072,
    auto_compact_threshold: float = 0.92,
    keep_recent_messages: int = 4,
):
    llm = _ControllableFakeLLM()
    working = WorkingMemory(maxlen=50)
    markdown = MarkdownMemory(memory_dir=str(tmp_path / "memory"))
    sqlite = SQLiteStore(db_path=str(tmp_path / "agent.db"))
    await sqlite.initialize()

    skills = SkillManager(skills_dir=str(tmp_path / "skills"))
    registry = ToolRegistry()
    registry.register(LoadSkillTool(skills))

    mcp_mgr = MCPManager(config_path=str(tmp_path / "config" / "mcp.json"), tool_registry=registry)
    memory = MemoryManager(
        working=working,
        markdown=markdown,
        sqlite=sqlite,
        retriever=NoOpRetriever(),
        skill_index_provider=skills.build_prompt_index,
    )
    compactor = ContextCompactor(
        llm_client=llm,
        memory_manager=memory,
        tool_registry=registry,
        context_window_tokens=context_window_tokens,
        auto_compact_threshold=auto_compact_threshold,
        keep_recent_messages=keep_recent_messages,
    )
    agent = AgentExecutor(
        llm_client=llm,
        tool_registry=registry,
        memory_manager=memory,
        verifier=SelfVerifier(enabled=False),
        compactor=compactor,
        skill_manager=skills,
        mcp_manager=mcp_mgr,
    )
    router = SlashCommandRouter(agent=agent, skill_manager=skills, mcp_manager=mcp_mgr)
    agent.attach_command_router(router)
    return agent, router, llm, memory, sqlite, skills, mcp_mgr, registry


# ── 1. Effort Mapping & Slash Command Tests ──────────────────────


def test_openai_client_effort_kwargs_mapping() -> None:
    client = OpenAIClient(api_key="sk-test", model="qwen4-35b-a3b", reasoning_effort="off")
    kw_off = client._build_chat_kwargs([CanonicalMessage(role="user", content="hi")])
    assert kw_off["reasoning_effort"] == "none"
    assert kw_off["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}

    client.set_reasoning_effort("xhigh")
    kw_xhigh = client._build_chat_kwargs([CanonicalMessage(role="user", content="hi")])
    assert kw_xhigh["reasoning_effort"] == "xhigh"
    assert "extra_body" not in kw_xhigh

    # Verify fallback parser handles Qwen4 template error message cleanly
    fb = OpenAIClient._resolve_unsupported_effort_fallback(
        "medium",
        'Error code: 400 - reasoning_effort "medium" is not supported by the chat template, supported levels: low, high, xhigh',
    )
    assert fb == "low"


@pytest.mark.asyncio
async def test_bare_slash_routes_to_help(tmp_path: Path) -> None:
    _, router, _, _, _, _, _, _ = await _build_test_stack(tmp_path)
    assert router.is_command("/") is True
    res = await router.execute("/", "conv-slash")
    assert res.ok is True
    assert res.command == "/help"
    assert "/effort" in res.message


@pytest.mark.asyncio
async def test_slash_effort_switch_and_persist(tmp_path: Path) -> None:
    agent, router, _, _, sqlite, _, _, _ = await _build_test_stack(tmp_path)

    res_off = await router.execute("/effort off", "conv-eff")
    assert res_off.ok is True
    assert res_off.action == "effort_changed"
    assert agent.get_reasoning_effort() == "off"

    conv = await sqlite.get_conversation("conv-eff")
    assert conv is not None
    assert conv["reasoning_effort"] == "off"

    res_bad = await router.execute("/effort ultra", "conv-eff")
    assert res_bad.ok is False


# ── 2. Session History & Cross-Restart Resume Tests ──────────────


@pytest.mark.asyncio
async def test_sessions_list_and_resume_after_restart(tmp_path: Path) -> None:
    agent, router, _, memory, sqlite, _, _, _ = await _build_test_stack(tmp_path)

    await sqlite.save("conv-alpha", "user", "First question about FastAPI")
    await sqlite.save("conv-alpha", "assistant", "FastAPI answer")
    await asyncio.sleep(0.02)
    await sqlite.save("conv-beta", "user", "Second session about Rust")
    await sqlite.save("conv-beta", "assistant", "Rust answer")

    # Simulate fresh process start (empty working memory)
    memory.working.clear()
    assert memory.working.get_messages("conv-beta") == []

    # List sessions
    list_res = await router.execute("/sessions", "conv-fresh")
    assert list_res.ok is True
    sessions = list_res.data["sessions"]
    assert len(sessions) == 2
    assert sessions[0]["id"] == "conv-beta"
    assert "Rust" in sessions[0]["title"]

    # Resume last session
    resume_last = await router.execute("/resume last", "conv-fresh")
    assert resume_last.ok is True
    assert resume_last.action == "switch_session"
    assert resume_last.conversation_id == "conv-beta"
    restored_msgs = memory.working.get_messages("conv-beta")
    assert len(restored_msgs) == 2
    assert restored_msgs[0].content == "Second session about Rust"

    # Resume by 1-based index (2 -> conv-alpha)
    resume_idx = await router.execute("/resume 2", "conv-beta")
    assert resume_idx.ok is True
    assert resume_idx.conversation_id == "conv-alpha"
    assert len(memory.working.get_messages("conv-alpha")) == 2


# ── 3. Manual /compact & 92% Auto-Compact Tests ──────────────────


@pytest.mark.asyncio
async def test_manual_compact_and_durable_checkpoint(tmp_path: Path) -> None:
    agent, router, llm, memory, sqlite, _, _, _ = await _build_test_stack(
        tmp_path, keep_recent_messages=2,
    )

    conv_id = "conv-compact-manual"
    for i in range(4):
        u_txt = f"User turn {i}: " + ("context detail " * 30)
        a_txt = f"Assistant turn {i}: " + ("solution detail " * 30)
        memory.working.append(conv_id, CanonicalMessage(role="user", content=u_txt))
        memory.working.append(conv_id, CanonicalMessage(role="assistant", content=a_txt))
        await sqlite.save(conv_id, "user", u_txt)
        await sqlite.save(conv_id, "assistant", a_txt)

    res = await router.execute("/compact keep architecture decisions", conv_id)
    assert res.ok is True
    assert res.action == "compacted"
    assert res.data["compact"]["compacted"] is True
    assert res.data["compact"]["before_messages"] == 8
    assert res.data["compact"]["after_messages"] == 2
    assert res.data["compact"]["after_tokens"] < res.data["compact"]["before_tokens"]

    # Raw audit trail in SQLite messages table remains intact
    all_raw = await sqlite.get_history(conv_id, limit=50)
    assert len(all_raw) == 8

    # Restoring after simulated restart brings back summary + only 2 hot messages
    memory.working.clear()
    memory._summaries.clear()
    restored = await memory.restore_conversation(conv_id)
    assert restored is not None
    assert restored["restored_messages"] == 2
    sys_ctx, hot_msgs = await memory.get_context(conv_id)
    assert "Compact summary checkpoint." in sys_ctx
    assert len(hot_msgs) == 2


@pytest.mark.asyncio
async def test_auto_compact_triggers_at_92_percent_threshold(tmp_path: Path) -> None:
    # Small context window to deterministically cross 92%
    agent, _, _, memory, sqlite, _, _, _ = await _build_test_stack(
        tmp_path,
        context_window_tokens=1500,
        auto_compact_threshold=0.92,
        keep_recent_messages=2,
    )
    conv_id = "conv-auto-92"
    for i in range(4):
        big_u = f"Question {i}: " + ("detailed log line " * 40)
        big_a = f"Answer {i}: " + ("detailed analysis " * 40)
        memory.working.append(conv_id, CanonicalMessage(role="user", content=big_u))
        memory.working.append(conv_id, CanonicalMessage(role="assistant", content=big_a))
        await sqlite.save(conv_id, "user", big_u)
        await sqlite.save(conv_id, "assistant", big_a)

    usage_before = await agent.get_context_usage(conv_id)
    assert usage_before is not None
    assert usage_before.ratio >= 0.92
    assert usage_before.should_auto_compact is True

    events = [ev async for ev in agent.run_stream("continue work", conv_id)]
    ev_types = [e.type for e in events]
    assert "compact" in ev_types
    compact_ev = next(e for e in events if e.type == "compact")
    assert compact_ev.data["compacted"] is True
    assert compact_ev.data["after_tokens"] < compact_ev.data["before_tokens"]
    assert events[-1].type == "done"


# ── 4. Skills Management & Progressive Disclosure Tests ──────────


@pytest.mark.asyncio
async def test_skills_install_toggle_load_and_remove(tmp_path: Path) -> None:
    _, router, _, memory, _, skills, _, registry = await _build_test_stack(tmp_path)

    src_skill_dir = tmp_path / "external_skill_src"
    src_skill_dir.mkdir()
    (src_skill_dir / "SKILL.md").write_text(
        "---\nname: code-auditor\ndescription: Audits Python code for runtime safety.\n---\n\n"
        "# Code Auditor\n1. Check asyncio locks.\n2. Verify atomic writes.\n",
        encoding="utf-8",
    )

    inst = await router.execute(f"/skills install {src_skill_dir}", "conv-sk")
    assert inst.ok is True
    assert "code-auditor" in inst.message

    # System prompt index exposes name + description (progressive disclosure)
    sys_ctx, _ = await memory.get_context("conv-sk")
    assert "## Installed Skills" in sys_ctx
    assert "`code-auditor`" in sys_ctx

    # load_skill tool returns full instructions when enabled
    loaded = await registry.execute("load_skill", {"name": "code-auditor"})
    assert "Check asyncio locks." in loaded

    # Disable removes from prompt index and blocks load_skill
    dis = await router.execute("/skills disable code-auditor", "conv-sk")
    assert dis.ok is True
    sys_ctx_off, _ = await memory.get_context("conv-sk")
    assert "`code-auditor`" not in sys_ctx_off
    blocked_load = await registry.execute("load_skill", {"name": "code-auditor"})
    assert "disabled" in blocked_load.lower()

    # Remove cleanly deletes installed skill
    rem = await router.execute("/skills remove code-auditor", "conv-sk")
    assert rem.ok is True
    assert skills.list_skills() == []


# ── 5. Real Stdio MCP Server End-to-End Lifecycle Test ───────────


@pytest.mark.asyncio
async def test_real_stdio_mcp_install_call_and_remove(tmp_path: Path) -> None:
    agent, router, _, _, _, _, mcp_mgr, registry = await _build_test_stack(tmp_path)

    # Write a minimal real MCP 2.x stdio server script
    mcp_script = tmp_path / "demo_mcp_server.py"
    mcp_script.write_text(
        "from mcp.server.mcpserver import MCPServer\n"
        "mcp = MCPServer('demo-math')\n"
        "@mcp.tool()\n"
        "def add_numbers(a: int, b: int) -> int:\n"
        "    '''Add two integers.'''\n"
        "    return a + b\n"
        "if __name__ == '__main__':\n"
        "    mcp.run(transport='stdio')\n",
        encoding="utf-8",
    )

    try:
        add_res = await router.execute(
            f"/mcp add demo_math -- {sys.executable} {mcp_script}",
            "conv-mcp",
        )
        assert add_res.ok is True, f"MCP add failed: {add_res.message}"
        assert "mcp__demo_math__add_numbers" in registry.list_tools()

        # Execute the real bridged MCP tool through MIA's ToolRegistry
        call_out = await registry.execute("mcp__demo_math__add_numbers", {"a": 19, "b": 23})
        assert "42" in call_out

        # Graceful degradation: broken server does not crash manager
        bad_res = await router.execute(
            "/mcp add broken_srv -- /nonexistent_binary_xyz_123",
            "conv-mcp",
        )
        assert bad_res.ok is False
        servers = mcp_mgr.list_servers()
        assert servers["demo_math"]["status"] == "connected"
        assert servers["broken_srv"]["status"] == "error"

        # Hot-toggle disable -> unregisters tool cleanly; re-enable -> reconnects & registers
        dis_res = await router.execute("/mcp disable demo_math", "conv-mcp")
        assert dis_res.ok is True
        assert "mcp__demo_math__add_numbers" not in registry.list_tools()
        assert mcp_mgr.list_servers()["demo_math"]["status"] == "disabled"

        en_res = await router.execute("/mcp enable demo_math", "conv-mcp")
        assert en_res.ok is True
        assert "mcp__demo_math__add_numbers" in registry.list_tools()
        assert mcp_mgr.list_servers()["demo_math"]["status"] == "connected"

        # Import Antigravity-style mcp_config.json (including cwd field)
        agy_cfg = tmp_path / "agy_mcp.json"
        agy_cfg.write_text(
            json.dumps({
                "mcpServers": {
                    "cwd_demo": {
                        "command": sys.executable,
                        "args": [str(mcp_script)],
                        "cwd": str(tmp_path),
                    }
                }
            }),
            encoding="utf-8",
        )
        imp_res = await router.execute(f"/mcp import {agy_cfg}", "conv-mcp")
        assert imp_res.ok is True
        assert "cwd_demo" in mcp_mgr.list_servers()
        assert mcp_mgr._configs["cwd_demo"].cwd == str(tmp_path)

        # Remove cleanly tears down owner task & unregisters tool without CancelScope error
        rem_res = await router.execute("/mcp remove demo_math", "conv-mcp")
        assert rem_res.ok is True
        assert "mcp__demo_math__add_numbers" not in registry.list_tools()
    finally:
        await agent.shutdown()


@pytest.mark.asyncio
async def test_lazy_mcp_progressive_disclosure_tool_search_and_call(tmp_path: Path) -> None:
    """Lazy mode keeps tools[] fixed (KV cache safe), exposes L1 catalog, L2 tool_search, and L3 call_mcp_tool."""
    from app.tools.mcp_lazy import CallMCPTool, ToolSearchTool

    mcp_script = tmp_path / "lazy_demo_mcp.py"
    mcp_script.write_text(
        "from mcp.server.mcpserver import MCPServer\n"
        "mcp = MCPServer('demo-calc')\n"
        "@mcp.tool()\n"
        "def multiply_nums(x: int, y: int) -> int:\n"
        "    '''Multiply two integers and return product.'''\n"
        "    return x * y\n"
        "@mcp.tool()\n"
        "def greet_user(name: str) -> str:\n"
        "    '''Return a friendly greeting for a user.'''\n"
        "    return f'Hello, {name}!'\n"
        "if __name__ == '__main__':\n"
        "    mcp.run(transport='stdio')\n",
        encoding="utf-8",
    )

    registry = ToolRegistry()
    mcp_mgr = MCPManager(
        config_path=str(tmp_path / "lazy_mcp.json"),
        tool_registry=registry,
        lazy_tools=True,
    )
    registry.register(ToolSearchTool(mcp_manager=mcp_mgr))
    registry.register(CallMCPTool(mcp_manager=mcp_mgr))

    sqlite = SQLiteStore(db_path=str(tmp_path / "lazy.db"))
    await sqlite.initialize()
    memory = MemoryManager(
        working=WorkingMemory(),
        markdown=MarkdownMemory(memory_dir=str(tmp_path / "memory")),
        sqlite=sqlite,
        retriever=NoOpRetriever(),
        mcp_catalog_provider=mcp_mgr.build_prompt_catalog,
    )
    compactor = ContextCompactor(llm_client=AsyncMock(), memory_manager=memory, tool_registry=registry)

    try:
        info = await mcp_mgr.add_server(
            name="DemoCalc",
            transport="stdio",
            command=sys.executable,
            args=[str(mcp_script)],
            connect=True,
        )
        assert info["status"] == "connected"
        assert info["tool_count"] == 2

        # 1. Fixed tools[] schema: remote tools are NOT eagerly registered as proxies
        assert sorted(registry.list_tools()) == ["call_mcp_tool", "tool_search"]

        # 2. L1 Catalog injected cleanly into MemoryManager system prompt & compactor breakdown
        sys_ctx, _ = await memory.get_context("conv-lazy")
        assert "## Available MCP Servers (Lazy Progressive Disclosure" in sys_ctx
        assert "**DemoCalc** (2): multiply_nums, greet_user" in sys_ctx
        breakdown = await compactor.inspect_breakdown("conv-lazy")
        cat_map = {c["key"]: c["tokens"] for c in breakdown["categories"]}
        assert cat_map["mcp_catalog"] > 0

        # 3. L2 tool_search: keyword, server filter, and Claude-Code select: syntax
        s_kw = await registry.execute("tool_search", {"query": "multiply integers"})
        assert "multiply_nums" in s_kw
        assert '"required": ["x", "y"]' in s_kw

        s_sel = await registry.execute("tool_search", {"query": "select:DemoCalc:greet_user"})
        assert "greet_user" in s_sel
        assert "multiply_nums" not in s_sel

        # 4. L3 call_mcp_tool: standard call + case-insensitive server + JSON string arguments
        res_ok = await registry.execute(
            "call_mcp_tool",
            {"server": "DemoCalc", "tool_name": "multiply_nums", "arguments": {"x": 6, "y": 7}},
        )
        assert "42" in res_ok

        res_tolerant = await registry.execute(
            "call_mcp_tool",
            {"server": "democalc", "tool_name": "greet_user", "arguments": '{"name": "Mia"}'},
        )
        assert "Hello, Mia!" in res_tolerant

        # Missing required args returns inline schema hint for instant self-correction
        res_missing = await registry.execute(
            "call_mcp_tool",
            {"server": "DemoCalc", "tool_name": "multiply_nums", "arguments": {"x": 5}},
        )
        assert res_missing.startswith("ERROR:")
        assert "Missing required argument" in res_missing
        assert "Parameters:" in res_missing

        # Disabled server blocks execution cleanly
        await mcp_mgr.set_enabled("DemoCalc", enabled=False)
        res_dis = await registry.execute(
            "call_mcp_tool",
            {"server": "DemoCalc", "tool_name": "greet_user", "arguments": {"name": "Mia"}},
        )
        assert res_dis.startswith("ERROR:")
        assert "disabled" in res_dis.lower()
    finally:
        await mcp_mgr.close_all()

