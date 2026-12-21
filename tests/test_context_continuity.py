"""Regression tests for cross-turn context continuity in AgentExecutor.

Covers the three root causes of context loss across turns:
1. Stream cancellation (`CancelledError`) previously dropped the entire turn.
2. `after_turn` previously discarded tool call history, causing cross-turn amnesia.
3. Hitting `max_iterations` previously persisted a generic placeholder without progress handoff.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from app.agent.core import AgentExecutor
from app.agent.verifier import SelfVerifier
from app.llm.base import CanonicalMessage, LLMChunk, LLMResponse, ToolCall
from app.memory.manager import MemoryManager
from app.memory.markdown_store import MarkdownMemory
from app.memory.retriever import NoOpRetriever
from app.memory.sqlite_store import SQLiteStore
from app.memory.working import WorkingMemory
from app.tools.base import BaseTool
from app.tools.registry import ToolRegistry


class _StubWriteTool(BaseTool):
    name = "write_file"
    description = "Stub write_file tool"

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        }

    async def execute(self, path: str = "", **_: Any) -> str:
        return f"Wrote {path}"


async def _build_memory(tmp_path: Path) -> tuple[MemoryManager, WorkingMemory, SQLiteStore]:
    working = WorkingMemory(maxlen=50)
    markdown = MarkdownMemory(memory_dir=str(tmp_path / "mem"))
    sqlite = SQLiteStore(db_path=str(tmp_path / "agent.db"))
    await sqlite.initialize()
    manager = MemoryManager(
        working=working,
        markdown=markdown,
        sqlite=sqlite,
        retriever=NoOpRetriever(),
    )
    return manager, working, sqlite


@pytest.mark.asyncio
async def test_stream_cancel_preserves_context_in_working_and_sqlite(tmp_path: Path) -> None:
    """Mid-turn stream cancellation must retain user intent + completed tool actions."""
    manager, working, sqlite = await _build_memory(tmp_path)
    registry = ToolRegistry()
    registry.register(_StubWriteTool())

    class _CancellingLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def chat(self, messages, tools=None, system="", **kwargs) -> LLMResponse:
            return LLMResponse(content="ok", stop_reason="end_turn")

        async def chat_stream(
            self,
            messages: list[CanonicalMessage],
            tools=None,
            system: str = "",
            **kwargs: Any,
        ) -> AsyncIterator[LLMChunk]:
            self.calls += 1
            if self.calls == 1:
                yield LLMChunk(type="content", delta="正在创建后端项目骨架...")
                yield LLMChunk(
                    type="done",
                    response=LLMResponse(
                        content="正在创建后端项目骨架...",
                        tool_calls=[
                            ToolCall(id="tc-1", name="write_file", input={"path": "backend/pom.xml"})
                        ],
                        stop_reason="tool_use",
                    ),
                )
            else:
                # Simulate user cancelling while the 2nd iteration is streaming
                yield LLMChunk(type="content", delta="继续写入控制器...")
                await asyncio.sleep(5)

    agent = AgentExecutor(
        llm_client=_CancellingLLM(),
        tool_registry=registry,
        memory_manager=manager,
        verifier=SelfVerifier(llm_client=None, enabled=False),
        max_iterations=5,
    )

    conv_id = "conv-cancel-continuity"
    seen_tool_result = asyncio.Event()

    async def _consume() -> None:
        async for ev in agent.run_stream("从零开始写一个 SpringBoot + React 博客系统", conv_id):
            if ev.type == "tool_result":
                seen_tool_result.set()

    task = asyncio.create_task(_consume())
    await asyncio.wait_for(seen_tool_result.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # WorkingMemory must be updated immediately (synchronously on cancel)
    wm_msgs = working.get_messages(conv_id)
    assert len(wm_msgs) == 2
    assert wm_msgs[0].role == "user"
    assert "SpringBoot + React" in wm_msgs[0].content
    assert wm_msgs[1].role == "assistant"
    assert "[Turn interrupted before completion]" in wm_msgs[1].content
    assert "backend/pom.xml" in wm_msgs[1].content

    # Detached SQLite persistence task must also land cleanly
    await asyncio.sleep(0.15)
    db_msgs = await sqlite.get_history(conv_id)
    assert len(db_msgs) == 2
    assert "SpringBoot + React" in db_msgs[0]["content"]
    assert "backend/pom.xml" in db_msgs[1]["content"]



@pytest.mark.asyncio
async def test_tool_actions_summary_persisted_for_cross_turn_continuity(tmp_path: Path) -> None:
    """Tool calls in a completed turn should be summarized into persisted assistant history."""
    manager, working, sqlite = await _build_memory(tmp_path)
    registry = ToolRegistry()
    registry.register(_StubWriteTool())

    class _TwoStepLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def chat(self, messages, tools=None, system="", **kwargs) -> LLMResponse:
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(
                    content="先写前端入口",
                    tool_calls=[
                        ToolCall(id="tc-1", name="write_file", input={"path": "frontend/src/App.tsx"}),
                        ToolCall(id="tc-2", name="write_file", input={"path": "frontend/src/main.tsx"}),
                    ],
                    stop_reason="tool_use",
                )
            return LLMResponse(content="前端基础文件已写好。", stop_reason="end_turn")

    agent = AgentExecutor(
        llm_client=_TwoStepLLM(),
        tool_registry=registry,
        memory_manager=manager,
        verifier=SelfVerifier(llm_client=None, enabled=False),
        max_iterations=5,
    )

    conv_id = "conv-tool-summary"
    res = await agent.run("写前端代码", conv_id)
    # User-facing answer stays clean
    assert res.content == "前端基础文件已写好。"

    await asyncio.sleep(0.15)
    # Assistant message content stays clean (preserves H5 contract & UI bubble cleanliness)
    wm_msgs = working.get_messages(conv_id)
    assert len(wm_msgs) == 2
    assert wm_msgs[1].content == "前端基础文件已写好。"

    # Next turn's assembled context receives the compact tool actions summary
    next_sys_ctx, _ = await manager.get_context(conv_id, query="继续")
    assert "## Recent Turn Tool Actions" in next_sys_ctx
    assert "frontend/src/App.tsx" in next_sys_ctx
    assert "frontend/src/main.tsx" in next_sys_ctx

    # SQLite metadata also persists tool_summary for restart/session restore
    db_msgs = await sqlite.get_history(conv_id)
    assert len(db_msgs) == 2
    assert db_msgs[1]["content"] == "前端基础文件已写好。"
    assert "frontend/src/App.tsx" in db_msgs[1]["metadata"].get("tool_summary", "")

    # Verify session restore after clearing in-memory caches
    working.clear(conv_id)
    manager._recent_tool_actions.clear()
    await manager.restore_conversation(conv_id)
    restored_sys_ctx, _ = await manager.get_context(conv_id, query="继续")
    assert "frontend/src/App.tsx" in restored_sys_ctx



@pytest.mark.asyncio
async def test_max_iterations_synthesizes_wrap_up_summary(tmp_path: Path) -> None:
    """Reaching max_iterations must trigger a tools=None handoff summary instead of a generic stub."""
    manager, working, sqlite = await _build_memory(tmp_path)
    registry = ToolRegistry()
    registry.register(_StubWriteTool())

    class _LoopingLLM:
        def __init__(self) -> None:
            self.wrap_called_without_tools = False

        async def chat(self, messages, tools=None, system="", **kwargs) -> LLMResponse:
            if tools is None:
                self.wrap_called_without_tools = True
                return LLMResponse(
                    content="本轮已创建 Post.java 与 App.tsx，下一步可继续编写 PostController.java。",
                    stop_reason="end_turn",
                )
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(id="tc-loop", name="write_file", input={"path": "backend/Post.java"})
                ],
                stop_reason="tool_use",
            )

    llm = _LoopingLLM()
    agent = AgentExecutor(
        llm_client=llm,
        tool_registry=registry,
        memory_manager=manager,
        verifier=SelfVerifier(llm_client=None, enabled=False),
        max_iterations=2,
        auto_continue=False,
    )

    conv_id = "conv-max-iter"
    events = [ev async for ev in agent.run_stream("写博客系统", conv_id)]
    done_events = [ev for ev in events if ev.type == "done"]
    assert len(done_events) == 1
    assert llm.wrap_called_without_tools is True
    assert "Post.java" in done_events[0].data["content"]
    assert "maximum number of steps" not in done_events[0].data["content"]

    await asyncio.sleep(0.15)
    wm_msgs = working.get_messages(conv_id)
    assert len(wm_msgs) == 2
    assert "Post.java" in wm_msgs[1].content
    next_sys_ctx, _ = await manager.get_context(conv_id, query="继续")
    assert "backend/Post.java" in next_sys_ctx


@pytest.mark.asyncio
async def test_auto_continue_spans_multiple_segments_until_completion(tmp_path: Path) -> None:
    """When auto_continue is enabled, hitting max_iterations seamlessly continues to completion."""
    manager, working, sqlite = await _build_memory(tmp_path)
    registry = ToolRegistry()
    registry.register(_StubWriteTool())

    class _MultiSegmentLLM:
        def __init__(self) -> None:
            self.step = 0

        async def chat(self, messages, tools=None, system="", **kwargs) -> LLMResponse:
            self.step += 1
            if self.step <= 4:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=f"tc-{self.step}",
                            name="write_file",
                            input={"path": f"src/file_{self.step}.ts"},
                        )
                    ],
                    stop_reason="tool_use",
                )
            return LLMResponse(content="全部 4 个文件已写入完成。", stop_reason="end_turn")

    agent = AgentExecutor(
        llm_client=_MultiSegmentLLM(),
        tool_registry=registry,
        memory_manager=manager,
        verifier=SelfVerifier(llm_client=None, enabled=False),
        max_iterations=2,
        auto_continue=True,
        max_auto_continuations=2,
    )

    conv_id = "conv-auto-continue"
    events = [ev async for ev in agent.run_stream("完成全部模块", conv_id)]
    continuing_events = [
        ev for ev in events if ev.type == "status" and ev.data.get("phase") == "continuing"
    ]
    done_events = [ev for ev in events if ev.type == "done"]

    assert len(continuing_events) == 2
    assert len(done_events) == 1
    assert done_events[0].data["content"] == "全部 4 个文件已写入完成。"

    await asyncio.sleep(0.15)
    next_sys_ctx, _ = await manager.get_context(conv_id, query="检查")
    assert "src/file_4.ts" in next_sys_ctx


@pytest.mark.asyncio
async def test_circuit_breaker_stops_consecutive_tool_errors_early(tmp_path: Path) -> None:
    """Consecutive unrecovered tool errors must trip the circuit breaker instead of spinning."""
    manager, working, sqlite = await _build_memory(tmp_path)

    class _AlwaysFailTool(BaseTool):
        name = "write_file"
        description = "Always failing tool"

        def parameters(self) -> dict[str, Any]:
            return {"type": "object", "properties": {"path": {"type": "string"}}}

        async def execute(self, path: str = "", **_: Any) -> str:
            return f"ERROR: permission denied for {path}"

    registry = ToolRegistry()
    registry.register(_AlwaysFailTool())

    class _SpinningLLM:
        def __init__(self) -> None:
            self.tool_turns = 0
            self.wrap_called = False

        async def chat(self, messages, tools=None, system="", **kwargs) -> LLMResponse:
            if tools is None:
                self.wrap_called = True
                return LLMResponse(content="连续写入失败已熔断，请检查目录权限。", stop_reason="end_turn")
            self.tool_turns += 1
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id=f"tc-err-{self.tool_turns}",
                        name="write_file",
                        input={"path": f"protected/file_{self.tool_turns}.txt"},
                    )
                ],
                stop_reason="tool_use",
            )

    llm = _SpinningLLM()
    agent = AgentExecutor(
        llm_client=llm,
        tool_registry=registry,
        memory_manager=manager,
        verifier=SelfVerifier(llm_client=None, enabled=False),
        max_iterations=20,
        auto_continue=True,
        max_auto_continuations=3,
    )

    res = await agent.run("写受保护文件", "conv-circuit-breaker")
    assert llm.wrap_called is True
    # Tripped at 6 consecutive errors, well below the 80-step ceiling
    assert llm.tool_turns == 6
    assert "熔断" in res.content


@pytest.mark.asyncio
async def test_permission_switch_preserves_conversation_context_and_kv_prefix(
    tmp_path: Path,
) -> None:
    """Switching workspace permissions mid-session must NOT lose context or mutate messages[0]/tools[]."""
    from app.rules.manager import RuleManager
    from app.security.permissions import PermissionController
    from app.tools.bash import BashTool

    perm = PermissionController("readonly")
    rules = RuleManager(rules_dir=str(tmp_path / "rules"))
    await rules.add_rule("01-core", "Always verify before editing.")

    sqlite = SQLiteStore(db_path=str(tmp_path / "agent.db"))
    await sqlite.initialize()
    manager = MemoryManager(
        working=WorkingMemory(maxlen=50),
        markdown=MarkdownMemory(memory_dir=str(tmp_path / "mem")),
        sqlite=sqlite,
        retriever=NoOpRetriever(),
        rules_provider=lambda: rules.build_prompt_section(perm.mode, workspace_dir=str(tmp_path)),
    )

    registry = ToolRegistry()
    registry.register(BashTool(workspace_dir=str(tmp_path), permission_controller=perm))

    captured: list[dict[str, Any]] = []

    class _CapturingLLM:
        async def chat(self, messages, tools=None, system="", **kwargs) -> LLMResponse:
            captured.append({
                "system": system,
                "tools": tools,
                "messages": [(m.role, m.content) for m in messages],
            })
            return LLMResponse(content=f"ack-{len(captured)}", stop_reason="end_turn")

    agent = AgentExecutor(
        llm_client=_CapturingLLM(),
        tool_registry=registry,
        memory_manager=manager,
        verifier=SelfVerifier(llm_client=None, enabled=False),
        permission_controller=perm,
        rule_manager=rules,
    )

    conv_id = "conv-perm-kv"

    # Turn 1: readonly baseline
    await agent.run("第一轮问题", conv_id)
    await asyncio.sleep(0.05)
    # Switch to workspace-write mid-session
    agent.set_permission_mode("workspace-write")
    await agent.run("第二轮修改文件", conv_id)
    await asyncio.sleep(0.05)
    # Switch to unrestricted mid-session
    agent.set_permission_mode("unrestricted")
    await agent.run("第三轮执行命令", conv_id)
    await asyncio.sleep(0.05)
    # Switch back to readonly (matches pinned baseline)
    agent.set_permission_mode("readonly")
    await agent.run("第四轮只读检查", conv_id)
    await asyncio.sleep(0.05)

    assert len(captured) == 4

    # 1. messages[0] (system prompt) is 100% byte-identical across all 4 turns
    systems = [c["system"] for c in captured]
    assert len(set(systems)) == 1
    assert "READONLY MODE" in systems[0]

    # 2. tools[] schema is 100% identical across all 4 turns
    first_tools = captured[0]["tools"]
    assert all(c["tools"] == first_tools for c in captured)

    # 3. Full conversation history is preserved in order across permission switches
    assert len(manager.working.get_messages(conv_id)) == 8
    # Turn 4 received turns 1..3 as clean historical prefix (6 msgs) + current user msg
    assert len(captured[3]["messages"]) == 7
    assert captured[3]["messages"][:6] == [
        ("user", "第一轮问题"),
        ("assistant", "ack-1"),
        ("user", "第二轮修改文件"),
        ("assistant", "ack-2"),
        ("user", "第三轮执行命令"),
        ("assistant", "ack-3"),
    ]

    # 4. Mid-session permission changes are delivered via turn-local <system-reminder>
    assert "<system-reminder>" not in captured[0]["messages"][-1][1]
    assert "WORKSPACE-WRITE MODE" in captured[1]["messages"][-1][1]
    assert "<system-reminder>" in captured[1]["messages"][-1][1]
    assert "UNRESTRICTED MODE" in captured[2]["messages"][-1][1]
    # Back to baseline readonly -> no redundant reminder
    assert "<system-reminder>" not in captured[3]["messages"][-1][1]


@pytest.mark.asyncio
async def test_dynamic_style_rag_facts_and_tool_actions_keep_system_prefix_immutable(
    tmp_path: Path,
) -> None:
    """Changing style, profile, facts, RAG, or recent tool actions must NOT mutate pinned system prefix."""
    from app.styles.manager import StyleManager

    class _DynamicRetriever:
        async def search(self, query: str, limit: int = 3) -> list[dict[str, Any]]:
            return [{"text": f"retrieved-for-{query}", "score": 0.9}]

        async def index(self, doc_id: str, text: str, metadata: dict | None = None) -> None:
            return None

    style_dir = tmp_path / "styles"
    style_dir.mkdir()
    (style_dir / "alpha.md").write_text("# Alpha\nStyle alpha body.\n", encoding="utf-8")
    (style_dir / "beta.md").write_text("# Beta\nStyle beta body.\n", encoding="utf-8")
    sm = StyleManager(styles_dir=str(style_dir), default_style="alpha")

    sqlite = SQLiteStore(db_path=str(tmp_path / "agent.db"))
    await sqlite.initialize()
    md = MarkdownMemory(memory_dir=str(tmp_path / "mem"))
    manager = MemoryManager(
        working=WorkingMemory(maxlen=50),
        markdown=md,
        sqlite=sqlite,
        retriever=_DynamicRetriever(),
        style_provider=sm.build_prompt_section,
    )

    conv_id = "conv-dynamic-kv"
    sys1, _, dyn1 = await manager.get_context_for_turn(conv_id, query="q1", max_chars=16000)
    assert "retrieved-for-q1" not in sys1
    assert "retrieved-for-q1" in dyn1

    # Mutate style, profile, facts, and recent tool actions mid-session
    await sm.set_active_style("beta")
    await md.update_profile("editor", "neovim")
    await md.append_fact("User prefers strict TypeScript.")
    manager.record_turn_tool_summary(conv_id, "[Turn Tool Actions]\n- write_file: src/index.ts")

    sys2, _, dyn2 = await manager.get_context_for_turn(conv_id, query="q2", max_chars=16000)
    # Pinned system prefix stays 100% byte-identical
    assert sys2 == sys1
    # All mid-session updates & per-turn data appear in turn-local dynamic reminder
    assert "Style beta body" in dyn2
    assert "neovim" in dyn2
    assert "strict TypeScript" in dyn2
    assert "retrieved-for-q2" in dyn2
    assert "src/index.ts" in dyn2

    # Compaction refreshes the pinned prefix cleanly with the latest state + summary
    await manager.set_compaction_state(
        conv_id=conv_id,
        summary="Compacted summary after style switch.",
        recent_messages=[],
        compacted_before_id=0,
    )
    sys3, _, dyn3 = await manager.get_context_for_turn(conv_id, query="q3", max_chars=16000)
    assert sys3 != sys1
    assert "Compacted summary after style switch." in sys3
    assert "Style beta body" in sys3
    assert "Style beta body" not in dyn3
    assert "retrieved-for-q3" in dyn3


