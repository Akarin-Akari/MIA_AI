"""Tests for MIA's 4-layer KV-cache-friendly Context Engineering pipeline:
- Layer 1: ToolOutputGuard lossless disk spill + readonly read-back + cascading-spill immunity
- Layer 2: Hysteresis Microcompact + Context Collapse + ServerManaged fallback
- Layer 3: In-loop ReAct watermark patrol & streaming microcompact event
- Layer 4: Post-Compact Top-5 Active Working Files recovery (conv_id isolated)
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from app.agent.compactor import ContextCompactor
from app.agent.core import AgentExecutor
from app.agent.microcompact import create_microcompact_engine
from app.agent.verifier import SelfVerifier
from app.config import Settings
from app.factory import build_agent
from app.llm.base import CanonicalMessage, LLMResponse, ToolCall
from app.memory.manager import MemoryManager
from app.memory.markdown_store import MarkdownMemory
from app.memory.retriever import NoOpRetriever
from app.memory.sqlite_store import SQLiteStore
from app.memory.working import WorkingMemory
from app.security.permissions import PermissionController
from app.tools.base import BaseTool
from app.tools.bash import POLICY_BLOCKED_PREFIX
from app.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from app.tools.fs_guard import FilesystemGuard
from app.tools.output_guard import ToolOutputGuard
from app.tools.registry import ToolRegistry


class _BigPayloadTool(BaseTool):
    """Test helper emitting arbitrarily large outputs (simulates verbose MCP/bash tools)."""

    def __init__(self, tool_name: str = "call_mcp_tool", size_chars: int = 12000) -> None:
        self._name = tool_name
        self._size = size_chars

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "Returns large synthetic text."

    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"tag": {"type": "string"}}}

    async def execute(self, tag: str = "default") -> str:
        body = "\n".join(f"row_{i:04d} [{tag}] " + ("x" * 60) for i in range(1, 220))
        return f"START_MARKER_{tag}\n{body}\nEND_MARKER_{tag}_SUCCESS"


# ── Layer 1: Disk Spill + Readonly Read-Back + Anti-Cascading ────


@pytest.mark.asyncio
async def test_l1_tool_output_guard_spills_atomically_and_allows_readonly_readback(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    spill_dir = tmp_path / "mia_mem" / "tool_outputs"

    guard = ToolOutputGuard(
        spill_dir=spill_dir,
        max_inline_chars=2500,
        head_preview_chars=400,
        tail_preview_chars=200,
    )
    fs_guard = FilesystemGuard(
        workspace_dir=str(ws),
        permission_controller=PermissionController("readonly"),
        extra_readable_dirs=[spill_dir],
    )

    registry = ToolRegistry(output_guard=guard)
    registry.register(_BigPayloadTool("call_mcp_tool"))
    registry.register(ReadFileTool(fs_guard))
    registry.register(WriteFileTool(fs_guard))

    # 1. Oversized tool output spills to disk with head + tail markers preserved
    spilled_msg = await registry.execute(
        "call_mcp_tool", {"tag": "alpha"}, conv_id="conv-1234", tool_call_id="tc_01",
    )
    assert "[Tool output spilled to disk:" in spilled_msg
    assert "START_MARKER_alpha" in spilled_msg
    assert "END_MARKER_alpha_SUCCESS" in spilled_msg
    assert len(spilled_msg) < 2000

    m = re.search(r"->\s*([^\]]+?\.txt)\]", spilled_msg)
    assert m is not None
    disk_file = Path(m.group(1).strip())
    assert disk_file.is_file()
    assert "row_0150 [alpha]" in disk_file.read_text(encoding="utf-8")

    # 2. Model can inspect the spilled file via read_file even in `readonly` mode outside workspace
    #    AND reading spill_dir NEVER causes a nested cascading re-spill!
    read_back = await registry.execute(
        "read_file", {"path": str(disk_file), "offset": 145, "limit": 20}, conv_id="conv-1234", tool_call_id="tc_02",
    )
    assert "[Tool output spilled to disk:" not in read_back
    assert "row_0150 [alpha]" in read_back

    # 3. Writes to spill_dir remain blocked by FilesystemGuard
    write_attempt = await registry.execute(
        "write_file", {"path": str(disk_file), "content": "hacked"}, conv_id="conv-1234",
    )
    assert write_attempt.startswith(POLICY_BLOCKED_PREFIX)


# ── Layer 2: Hysteresis Microcompact, Context Collapse & Fallback ─


def test_l2_microcompact_preserves_kv_below_watermark_and_compacts_above() -> None:
    engine = create_microcompact_engine(
        strategy_name="hysteresis",
        enabled=True,
        watermark_ratio=0.65,
        tool_tokens_budget=1000,
        keep_recent_tool_turns=2,
    )

    big_read_v1 = "LINE_V1\n" + ("a = 1  # old version of app.py\n" * 80)
    big_grep = "[Tool output spilled to disk: 20,000 chars -> /tmp/spill_grep.txt]\n" + ("match line\n" * 120)
    big_read_v2 = "LINE_V2\n" + ("a = 2  # updated app.py\n" * 40)
    recent_bash = "exit_code=0\n" + ("pytest passed\n" * 40)

    messages = [
        CanonicalMessage(role="user", content="Investigate and fix app.py"),
        # Turn 0: read_file app.py (will be superseded by Turn 2 edit_file)
        CanonicalMessage(role="assistant", content=None, tool_calls=[ToolCall(id="t0", name="read_file", input={"path": "app.py"})]),
        CanonicalMessage(role="tool_result", content=big_read_v1, tool_call_id="t0"),
        # Turn 1: old grep_search (outside latest 2 turns -> cleared with disk pointer)
        CanonicalMessage(role="assistant", content=None, tool_calls=[ToolCall(id="t1", name="grep_search", input={"pattern": "foo"})]),
        CanonicalMessage(role="tool_result", content=big_grep, tool_call_id="t1"),
        # Turn 2 (hot turn -2): edit_file app.py + read_file app.py
        CanonicalMessage(
            role="assistant",
            content=None,
            tool_calls=[
                ToolCall(id="t2a", name="edit_file", input={"path": "app.py", "old_string": "1", "new_string": "2"}),
                ToolCall(id="t2b", name="read_file", input={"path": "app.py"}),
            ],
        ),
        CanonicalMessage(role="tool_result", content="Applied 1 replacement(s) to app.py", tool_call_id="t2a"),
        CanonicalMessage(role="tool_result", content=big_read_v2, tool_call_id="t2b"),
        # Turn 3 (latest hot turn -1): bash pytest
        CanonicalMessage(role="assistant", content=None, tool_calls=[ToolCall(id="t3", name="bash", input={"command": "pytest"})]),
        CanonicalMessage(role="tool_result", content=recent_bash, tool_call_id="t3"),
    ]

    # Below budget -> MUST NOT mutate (preserves KV prefix cache)
    high_budget_engine = create_microcompact_engine(tool_tokens_budget=999999, watermark_ratio=0.90)
    noop_res = high_budget_engine.maybe_compact(messages, context_window_tokens=131072, base_overhead_tokens=500)
    assert noop_res.applied is False
    assert messages[2].content == big_read_v1
    assert messages[4].content == big_grep

    # Above tool_tokens_budget -> triggers ONE clean batch compaction
    res = engine.maybe_compact(messages, context_window_tokens=131072, base_overhead_tokens=500)
    assert res.applied is True
    assert res.collapsed_count == 1
    assert res.cleared_count == 1
    assert res.saved_tokens > 400

    # Turn 0 read_file was collapsed as superseded by Turn 2 read/edit
    assert messages[2].content is not None and messages[2].content.startswith("[Superseded: earlier read_file of 'app.py'")
    assert messages[2].tool_call_id == "t0"

    # Turn 1 grep_search was cleared and preserved its disk spill pointer
    assert messages[4].content is not None and messages[4].content.startswith("[Old tool result cleared: grep_search")
    assert "/tmp/spill_grep.txt" in messages[4].content
    assert messages[4].tool_call_id == "t1"

    # Recent hot turns (Turn 2 & Turn 3) remain completely intact!
    assert messages[7].content == big_read_v2
    assert messages[9].content == recent_bash


def test_l2_server_managed_strategy_falls_back_to_hysteresis_when_unsupported() -> None:
    engine = create_microcompact_engine(
        strategy_name="server_managed",
        server_cache_edits_supported=False,
        tool_tokens_budget=1000,
        keep_recent_tool_turns=1,
    )
    assert "fallback(hysteresis)" in engine.strategy_name

    msgs = [
        CanonicalMessage(role="user", content="check"),
        CanonicalMessage(role="assistant", content=None, tool_calls=[ToolCall(id="a1", name="bash", input={"command": "ls"})]),
        CanonicalMessage(role="tool_result", content=("output line\n" * 400), tool_call_id="a1"),
        CanonicalMessage(role="assistant", content=None, tool_calls=[ToolCall(id="a2", name="bash", input={"command": "pwd"})]),
        CanonicalMessage(role="tool_result", content="/ws", tool_call_id="a2"),
    ]
    res = engine.maybe_compact(msgs, context_window_tokens=131072)
    assert res.applied is True
    assert msgs[2].content is not None and msgs[2].content.startswith("[Old tool result cleared: bash")


# ── Layer 3 + Layer 4: In-Loop ReAct Patrol & Active Files Roster ─


class _MultiStepMockLLM:
    """Drives a 4-step ReAct loop and records exact messages seen on the final step."""

    def __init__(self) -> None:
        self.step = 0
        self.seen_messages_per_step: list[list[CanonicalMessage]] = []

    async def chat(self, messages, tools=None, system=None, tool_choice=None, reasoning_effort=None) -> LLMResponse:
        self.seen_messages_per_step.append([CanonicalMessage(role=m.role, content=m.content, tool_call_id=m.tool_call_id) for m in messages])
        self.step += 1
        if self.step == 1:
            return LLMResponse(
                content="",
                tool_calls=[ToolCall(id="s1", name="read_file", input={"path": "src/main.py", "offset": 1, "limit": 50})],
                stop_reason="tool_use",
            )
        if self.step == 2:
            return LLMResponse(
                content="",
                tool_calls=[ToolCall(id="s2", name="call_mcp_tool", input={"tag": "huge"})],
                stop_reason="tool_use",
            )
        if self.step == 3:
            return LLMResponse(
                content="",
                tool_calls=[ToolCall(id="s3", name="edit_file", input={"path": "src/main.py", "old_string": "VAL = 1", "new_string": "VAL = 2"})],
                stop_reason="tool_use",
            )
        return LLMResponse(content="Updated VAL to 2 in src/main.py.", tool_calls=[], stop_reason="end_turn")


@pytest.mark.asyncio
async def test_l3_and_l4_in_loop_microcompact_and_post_compact_active_files_recovery(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    (ws / "src").mkdir(parents=True)
    # Large enough to exceed min_clearable_chars when read
    (ws / "src" / "main.py").write_text("VAL = 1\n" + ("# padding comment line for context\n" * 40), encoding="utf-8")

    spill_dir = tmp_path / "mem" / "tool_outputs"
    perm = PermissionController("workspace-write")
    fs_guard = FilesystemGuard(workspace_dir=str(ws), permission_controller=perm, extra_readable_dirs=[spill_dir])
    output_guard = ToolOutputGuard(spill_dir=spill_dir, max_inline_chars=3000)

    registry = ToolRegistry(output_guard=output_guard)
    registry.register(ReadFileTool(fs_guard))
    registry.register(EditFileTool(fs_guard))
    registry.register(_BigPayloadTool("call_mcp_tool"))

    sqlite = SQLiteStore(db_path=str(tmp_path / "agent.db"))
    await sqlite.initialize()
    memory = MemoryManager(
        working=WorkingMemory(maxlen=50),
        markdown=MarkdownMemory(memory_dir=str(tmp_path / "mem")),
        sqlite=sqlite,
        retriever=NoOpRetriever(),
    )
    llm = _MultiStepMockLLM()
    compactor = ContextCompactor(llm_client=llm, memory_manager=memory, tool_registry=registry, context_window_tokens=131072)
    # Set budget above step-2 total (~1050 tokens) and below step-3 total (~1100+ tokens)
    # so microcompact fires right before step 4 when edit_file has superseded step-1 read_file.
    micro = create_microcompact_engine(tool_tokens_budget=1000, keep_recent_tool_turns=1)

    agent = AgentExecutor(
        llm_client=llm,
        tool_registry=registry,
        memory_manager=memory,
        verifier=SelfVerifier(llm_client=None, enabled=False),
        max_iterations=8,
        compactor=compactor,
        microcompactor=micro,
        permission_controller=perm,
        workspace_dir=str(ws),
    )

    events = [ev async for ev in agent.run_stream("Update src/main.py", conversation_id="conv-ctx")]
    event_types = [e.type for e in events]
    assert "done" in event_types
    # Microcompact event fired mid-loop!
    mc_events = [e for e in events if e.type == "compact" and e.data.get("mode") == "microcompact"]
    assert len(mc_events) >= 1 and mc_events[0].data["compacted"] is True

    # On final step (step 4), earlier read_file of src/main.py was compacted (either cleared or superseded)!
    final_step_msgs = llm.seen_messages_per_step[-1]
    s1_res = next(m for m in final_step_msgs if m.tool_call_id == "s1")
    assert s1_res.content is not None and (
        s1_res.content.startswith("[Superseded: earlier read_file")
        or s1_res.content.startswith("[Old tool result cleared: read_file")
    )

    # Layer 4: Active Working Files recorded for conv-ctx (and NOT leaked to conv-other)
    active = memory.get_active_files("conv-ctx")
    assert active and active[0]["path"] == "src/main.py"
    assert memory.get_active_files("conv-other") == []

    # Trigger manual /compact and confirm Active Working Files roster is preserved in checkpoint!
    memory.working.append("conv-ctx", CanonicalMessage(role="user", content="Update src/main.py"))
    memory.working.append("conv-ctx", CanonicalMessage(role="assistant", content="Done updating VAL=2"))
    memory.working.append("conv-ctx", CanonicalMessage(role="user", content="Next check tests"))
    memory.working.append("conv-ctx", CanonicalMessage(role="assistant", content="Will check tests"))

    # Upgrade 1 telemetry: inspect_breakdown exposes L1 spills, L2 cumulative savings & L4 active files
    compactor.set_microcompactor(micro)
    breakdown = await compactor.inspect_breakdown("conv-ctx")
    assert len(breakdown["spills"]) == 1
    assert breakdown["spill_threshold_chars"] == 3000
    assert breakdown["microcompact"]["runs"] >= 1
    assert breakdown["microcompact"]["saved_tokens"] > 0
    assert breakdown["active_files"][0]["path"] == "src/main.py"

    # `/context` slash command surfaces L1 / L2 / L4 telemetry cleanly
    from app.commands.router import SlashCommandRouter

    router = SlashCommandRouter(agent=agent)
    ctx_cmd = await router.execute("/context", "conv-ctx")
    assert ctx_cmd.ok
    assert "L2 Microcompact" in ctx_cmd.message
    assert "L1 Disk Spills" in ctx_cmd.message
    assert "L4 Active Working Files" in ctx_cmd.message
    assert "src/main.py" in ctx_cmd.message

    compact_res = await compactor.compact("conv-ctx", force=True)
    assert compact_res.compacted is True
    assert "## Active Working Files (Recently Touched)" in compact_res.summary
    assert "`src/main.py`" in compact_res.summary


@pytest.mark.asyncio
async def test_factory_wires_output_guard_and_microcompact_from_settings(tmp_path: Path) -> None:
    ws = tmp_path / "proj"
    ws.mkdir()
    cfg = tmp_path / "settings.json"
    cfg.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "context": {
                    "toolOutputSpillChars": 4096,
                    "microcompactEnabled": True,
                    "microcompactStrategy": "server_managed",
                    "microcompactWatermarkRatio": 0.7,
                    "microcompactToolTokensBudget": 9000,
                    "microcompactKeepRecentTurns": 3,
                },
            }
        ),
        encoding="utf-8",
    )
    s = Settings(
        settings_path=str(cfg),
        llm_provider="openai",
        openai_api_key="sk-test-123456",
        db_path=str(tmp_path / "agent.db"),
        memory_dir=str(tmp_path / "mem"),
        notes_dir=str(tmp_path / "notes"),
        rules_dir=str(tmp_path / "rules"),
        styles_dir=str(tmp_path / "styles"),
        skills_dir=str(tmp_path / "skills"),
        mcp_config_path=str(tmp_path / "mcp.json"),
        bash_workspace_dir=str(ws),
        rag_enabled=False,
    )
    agent = await build_agent(s)
    try:
        assert agent._tools.output_guard is not None
        assert agent._tools.output_guard.max_inline_chars == 4096
        assert agent._microcompactor is not None
        assert "fallback(hysteresis)" in agent._microcompactor.strategy_name
    finally:
        await agent.shutdown()
