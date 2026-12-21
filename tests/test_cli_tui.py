"""Headless Textual TUI tests for MIA's Claude-Code-style cyberpunk cat interface."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Collapsible

from app.agent.compactor import ContextCompactor
from app.agent.core import AgentExecutor
from app.agent.verifier import SelfVerifier
from app.cli.modals import (
    ContextModal,
    EffortPickerModal,
    MCPManagerModal,
    PermissionPickerModal,
    RulesManagerModal,
    SessionPickerModal,
    SkillsManagerModal,
    StylePickerModal,
)
from app.cli.theme import render_cyber_cat
from app.mcp.manager import MCPManager
from app.rules.manager import RuleManager
from app.security.permissions import PermissionController
from app.styles.manager import StyleManager
from app.cli.tui import MIACyberApp
from app.cli.widgets import (
    AgentTurnWidget,
    CyberCatBanner,
    CyberPromptInput,
    SlashHintBar,
    UserTurnWidget,
)
from app.commands.router import SlashCommandRouter
from app.config import Settings
from app.llm.base import LLMChunk, LLMResponse
from app.memory.manager import MemoryManager
from app.memory.markdown_store import MarkdownMemory
from app.memory.retriever import NoOpRetriever
from app.memory.sqlite_store import SQLiteStore
from app.memory.working import WorkingMemory
from app.skills.manager import SkillManager
from app.tools.registry import ToolRegistry


class _TuiFakeLLM:
    def __init__(self) -> None:
        self._effort = "medium"

    @property
    def reasoning_effort(self) -> str:
        return self._effort

    def set_reasoning_effort(self, effort: str) -> str:
        self._effort = effort
        return effort

    async def chat(self, messages, tools=None, system=None, tool_choice=None, reasoning_effort=None) -> LLMResponse:
        return LLMResponse(content="Summary ok", stop_reason="end_turn", prompt_tokens=64)

    async def chat_stream(self, messages, tools=None, system=None, tool_choice=None, reasoning_effort=None):
        if (reasoning_effort or self._effort) != "off":
            yield LLMChunk(type="thinking", delta="Analyzing cyber neko request...")
        yield LLMChunk(type="content", delta="Hello ")
        yield LLMChunk(type="content", delta="from **MIA**!")
        yield LLMChunk(
            type="done",
            response=LLMResponse(
                content="Hello from **MIA**!",
                thinking="Analyzing cyber neko request...",
                stop_reason="end_turn",
                prompt_tokens=96,
            ),
        )


async def _make_tui_agent(tmp_path: Path):
    llm = _TuiFakeLLM()
    working = WorkingMemory(maxlen=50)
    markdown = MarkdownMemory(memory_dir=str(tmp_path / "memory"))
    sqlite = SQLiteStore(db_path=str(tmp_path / "tui.db"))
    await sqlite.initialize()
    skills = SkillManager(skills_dir=str(tmp_path / "skills"))
    registry = ToolRegistry()
    mcp_mgr = MCPManager(config_path=str(tmp_path / "config" / "mcp.json"), tool_registry=registry)
    perm_ctrl = PermissionController("readonly")
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / "01-test-rule.md").write_text(
        "---\nname: 01-test-rule\ndescription: Test engineering rule.\npriority: 10\nenabled: true\n---\nAlways check locks.\n",
        encoding="utf-8",
    )
    rule_mgr = RuleManager(rules_dir=str(rules_dir))
    styles_dir = tmp_path / "styles"
    styles_dir.mkdir(parents=True, exist_ok=True)
    (styles_dir / "mia-miao.md").write_text(
        "---\nname: 米娅喵 (Mia Miao)\ndescription: 稳重内敛微微害羞的猫娘妹妹。\n---\n我是米娅喵。\n",
        encoding="utf-8",
    )
    (styles_dir / "concise-geek.md").write_text(
        "---\nname: 极客精简 (Concise Geek)\ndescription: 极简高信息密度技术风。\n---\nKeep answers crisp.\n",
        encoding="utf-8",
    )
    style_mgr = StyleManager(styles_dir=str(styles_dir), default_style="mia-miao")
    memory = MemoryManager(
        working=working,
        markdown=markdown,
        sqlite=sqlite,
        retriever=NoOpRetriever(),
        skill_index_provider=skills.build_prompt_index,
        rules_provider=lambda: rule_mgr.build_prompt_section(perm_ctrl.mode),
        style_provider=style_mgr.build_prompt_section,
    )
    compactor = ContextCompactor(
        llm_client=llm,
        memory_manager=memory,
        tool_registry=registry,
        context_window_tokens=131072,
        auto_compact_threshold=0.92,
    )
    agent = AgentExecutor(
        llm_client=llm,
        tool_registry=registry,
        memory_manager=memory,
        verifier=SelfVerifier(enabled=False),
        compactor=compactor,
        skill_manager=skills,
        mcp_manager=mcp_mgr,
        permission_controller=perm_ctrl,
        rule_manager=rule_mgr,
        style_manager=style_mgr,
    )
    agent.attach_command_router(
        SlashCommandRouter(
            agent=agent,
            skill_manager=skills,
            mcp_manager=mcp_mgr,
            rule_manager=rule_mgr,
            style_manager=style_mgr,
        )
    )
    settings = Settings(
        llm_provider="openai",
        openai_api_key="sk-test-123456",
        model_name="qwen4-35b-a3b",
        rag_enabled=False,
    )
    return agent, settings


def test_cyber_cat_mascot_all_states() -> None:
    """Cyber-cat art renders cleanly for every agent state with exact 6-line height."""
    for state in ("idle", "thinking", "tooling", "streaming", "compacting", "error"):
        art = render_cyber_cat(state, frame=3)
        lines = art.plain.splitlines()
        assert len(lines) == 6, f"State {state} should have 6 lines, got {len(lines)}"
        assert "/\\" in lines[0]


@pytest.mark.asyncio
async def test_tui_layout_slash_complete_streaming_and_effort_shortcut(tmp_path: Path) -> None:
    agent, settings = await _make_tui_agent(tmp_path)
    app = MIACyberApp(settings=settings, agent=agent, initial_conv_id="conv-tui-001")

    async with app.run_test(size=(112, 34)) as pilot:
        await pilot.pause()

        # 1. Verify vertical Claude-Code geometry: banner (top) -> transcript (middle) -> input (bottom)
        banner = app.query_one("#cyber-banner", CyberCatBanner)
        transcript = app.query_one("#transcript", VerticalScroll)
        composer = app.query_one("#composer-dock")
        assert banner.region.y < transcript.region.y < composer.region.y

        # 2. Slash command live popup: Up/Down arrow navigation + Tab completion + bare '/' handling
        inp = app.query_one("#prompt-input", CyberPromptInput)
        hints = app.query_one("#slash-hints", SlashHintBar)
        inp.load_text("/")
        await pilot.pause()
        assert hints.has_class("visible")
        assert hints.selected_command == "/help"

        await pilot.press("down")
        await pilot.pause()
        assert hints.selected_command == "/effort"

        await pilot.press("down")
        await pilot.pause()
        assert hints.selected_command == "/perm"

        await pilot.press("up")
        await pilot.pause()
        assert hints.selected_command == "/effort"

        await pilot.press("tab")
        await pilot.pause()
        assert inp.text == "/effort "
        assert not hints.is_open

        # Bare '/' submitted directly (e.g. menu dismissed then submitted) routes to /help, NEVER LLM
        inp.load_text("/")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert not hints.is_open
        assert len(list(transcript.query(UserTurnWidget))) == 0  # did NOT send '/' to LLM

        # 3. Clear and send a real streaming turn -> thinking auto-collapses when done
        inp.load_text("hello cyber cat")
        await pilot.press("enter")
        await pilot.pause(0.3)

        user_cards = list(transcript.query(UserTurnWidget))
        agent_cards = list(transcript.query(AgentTurnWidget))
        assert len(user_cards) == 1
        assert len(agent_cards) == 1

        collapsibles = list(agent_cards[0].query(Collapsible))
        assert len(collapsibles) == 1
        assert collapsibles[0].collapsed is True  # auto-collapsed after answer completes

        # Wait for fire-and-forget SQLite persistence
        await asyncio.sleep(0.2)

        # 4. Ctrl+T opens EffortPickerModal -> Right/Left adjusts slider -> Enter applies
        await pilot.press("ctrl+t")
        await pilot.pause(0.1)
        assert isinstance(app.screen, EffortPickerModal)

        # Starts at low (index 1, mapped from initial 'medium'): right -> high, right -> xhigh, left -> high
        await pilot.press("right")
        await pilot.press("right")
        assert app.screen.selected_effort == "xhigh"
        await pilot.press("left")
        assert app.screen.selected_effort == "high"
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert not isinstance(app.screen, EffortPickerModal)
        assert agent.get_reasoning_effort() == "high"

        # Typing bare '/effort' opens modal too; Esc cancels without changing effort
        inp.load_text("/effort")
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert isinstance(app.screen, EffortPickerModal)
        await pilot.press("1")
        assert app.screen.selected_effort == "off"
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert not isinstance(app.screen, EffortPickerModal)
        assert agent.get_reasoning_effort() == "high"

        # 5. /new then /resume last restores previous session into transcript
        inp.load_text("/new")
        await pilot.press("enter")
        await pilot.pause(0.1)
        assert app._conv_id != "conv-tui-001"

        inp.load_text("/resume last")
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert app._conv_id == "conv-tui-001"
        assert len(list(transcript.query(UserTurnWidget))) == 1


@pytest.mark.asyncio
async def test_tui_list_modals_resume_context_skills_and_mcp(tmp_path: Path) -> None:
    agent, settings = await _make_tui_agent(tmp_path)
    await agent._memory.sqlite.save("conv-old-a", "user", "Discuss Kubernetes architecture")
    await agent._memory.sqlite.save("conv-old-a", "assistant", "K8s notes ready")
    await asyncio.sleep(0.02)
    await agent._memory.sqlite.save("conv-old-b", "user", "Debug FastAPI streaming")
    await agent._memory.sqlite.save("conv-old-b", "assistant", "SSE fixed")

    # Install a demo skill for SkillsManagerModal toggle testing
    src_skill = tmp_path / "demo_skill"
    src_skill.mkdir()
    (src_skill / "SKILL.md").write_text(
        "---\nname: test-auditor\ndescription: Checks async safety.\n---\n# Auditor\nCheck locks.\n",
        encoding="utf-8",
    )
    await agent.skills.install_skill(str(src_skill))

    app = MIACyberApp(settings=settings, agent=agent, initial_conv_id="conv-fresh")

    async with app.run_test(size=(116, 34)) as pilot:
        await pilot.pause(0.1)
        inp = app.query_one("#prompt-input", CyberPromptInput)

        # 1. Bare `/resume` opens SessionPickerModal -> Down selects second session -> Enter resumes it
        inp.load_text("/resume")
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert isinstance(app.screen, SessionPickerModal)
        assert app.screen.selected_session["id"] == "conv-old-b"
        await pilot.press("down")
        await pilot.pause(0.1)
        assert app.screen.selected_session["id"] == "conv-old-a"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert not isinstance(app.screen, SessionPickerModal)
        assert app._conv_id == "conv-old-a"
        assert len(list(app.query_one("#transcript", VerticalScroll).query(UserTurnWidget))) == 1

        # 2. `/context` opens ContextModal with real breakdown -> Esc closes cleanly
        inp.load_text("/context")
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert isinstance(app.screen, ContextModal)
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert not isinstance(app.screen, ContextModal)

        # 3. `/skills` opens SkillsManagerModal -> Space toggles skill OFF -> Esc closes
        inp.load_text("/skills")
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert isinstance(app.screen, SkillsManagerModal)
        assert agent.skills.get_skill("test-auditor").enabled is True
        await pilot.press("space")
        await pilot.pause(0.15)
        assert agent.skills.get_skill("test-auditor").enabled is False
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert not isinstance(app.screen, SkillsManagerModal)

        # 4. `/mcp` opens MCPManagerModal -> Esc closes
        inp.load_text("/mcp")
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert isinstance(app.screen, MCPManagerModal)
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert not isinstance(app.screen, MCPManagerModal)


@pytest.mark.asyncio
async def test_tui_governance_modals_perm_rules_and_style(tmp_path: Path) -> None:
    agent, settings = await _make_tui_agent(tmp_path)
    app = MIACyberApp(settings=settings, agent=agent, initial_conv_id="conv-gov-01")

    async with app.run_test(size=(116, 34)) as pilot:
        await pilot.pause(0.1)
        inp = app.query_one("#prompt-input", CyberPromptInput)

        # 1. Ctrl+P opens PermissionPickerModal -> Right switches to workspace-write -> Enter applies
        assert agent.get_permission_mode() == "readonly"
        await pilot.press("ctrl+p")
        await pilot.pause(0.15)
        assert isinstance(app.screen, PermissionPickerModal)
        await pilot.press("right")
        assert app.screen.selected_mode == "workspace-write"
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert not isinstance(app.screen, PermissionPickerModal)
        assert agent.get_permission_mode() == "workspace-write"

        # 2. Bare `/rules` opens RulesManagerModal -> Space toggles rule OFF -> Esc closes
        inp.load_text("/rules")
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert isinstance(app.screen, RulesManagerModal)
        assert agent.rules.get_rule("01-test-rule").enabled is True
        await pilot.press("space")
        await pilot.pause(0.15)
        assert agent.rules.get_rule("01-test-rule").enabled is False
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert not isinstance(app.screen, RulesManagerModal)

        # 3. Bare `/style` opens StylePickerModal -> Up/Down picks concise-geek -> Enter applies
        assert agent.get_output_style() == "mia-miao"
        inp.load_text("/style")
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert isinstance(app.screen, StylePickerModal)
        # Sorted alphabetically: concise-geek (idx 0), mia-miao (idx 1, active)
        await pilot.press("up")
        await pilot.pause(0.1)
        assert app.screen.selected_style is not None
        assert app.screen.selected_style.key == "concise-geek"
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert not isinstance(app.screen, StylePickerModal)
        assert agent.get_output_style() == "concise-geek"


@pytest.mark.asyncio
async def test_tui_multistep_long_thinking_and_parallel_tools_chronological_no_clip(tmp_path: Path) -> None:
    """Verify multi-step thinking + parallel tools render chronologically with height>0 and zero truncation."""
    from textual.containers import Vertical
    from textual.widgets import Static

    from app.llm.base import ToolCall
    from app.tools.dummy import DummyTool

    long_step1_think = "\n".join(f"LONG_THINK_LINE_{i:02d}: analyzing deep step 1 details" for i in range(1, 41))

    class _MultiStepTuiLLM:
        def __init__(self) -> None:
            self._effort = "high"
            self._calls = 0

        @property
        def reasoning_effort(self) -> str:
            return self._effort

        def set_reasoning_effort(self, effort: str) -> str:
            self._effort = effort
            return effort

        async def chat(self, messages, tools=None, system=None, tool_choice=None, reasoning_effort=None) -> LLMResponse:
            return LLMResponse(content="ok", stop_reason="end_turn")

        async def chat_stream(self, messages, tools=None, system=None, tool_choice=None, reasoning_effort=None):
            self._calls += 1
            if self._calls == 1:
                # Step 1: 40-line long thinking + 2 parallel tool calls
                for chunk_line in long_step1_think.splitlines(keepends=True):
                    yield LLMChunk(type="thinking", delta=chunk_line)
                tcs = [
                    ToolCall(id="tc-1a", name="dummy", input={"message": "first_parallel"}),
                    ToolCall(id="tc-1b", name="dummy", input={"message": "second_parallel"}),
                ]
                yield LLMChunk(
                    type="done",
                    response=LLMResponse(content="", thinking=long_step1_think, tool_calls=tcs, stop_reason="tool_use"),
                )
            elif self._calls == 2:
                # Step 2: thinking + 1 tool call
                yield LLMChunk(type="thinking", delta="STEP_2_THINKING_VISIBLE: checking follow-up")
                tc = [ToolCall(id="tc-2a", name="dummy", input={"message": "step_two_tool"})]
                yield LLMChunk(
                    type="done",
                    response=LLMResponse(content="", thinking="STEP_2_THINKING_VISIBLE", tool_calls=tc, stop_reason="tool_use"),
                )
            else:
                # Step 3: thinking + final answer
                yield LLMChunk(type="thinking", delta="STEP_3_THINKING_FINAL: synthesizing answer")
                yield LLMChunk(type="content", delta="All 3 steps completed cleanly!")
                yield LLMChunk(
                    type="done",
                    response=LLMResponse(
                        content="All 3 steps completed cleanly!",
                        thinking="STEP_3_THINKING_FINAL: synthesizing answer",
                        stop_reason="end_turn",
                    ),
                )

    agent, settings = await _make_tui_agent(tmp_path)
    agent._llm = _MultiStepTuiLLM()
    agent._tools.register(DummyTool())

    app = MIACyberApp(settings=settings, agent=agent, initial_conv_id="conv-multi-01")
    async with app.run_test(size=(116, 36)) as pilot:
        await pilot.pause(0.1)
        inp = app.query_one("#prompt-input", CyberPromptInput)
        inp.load_text("run multi-step test")
        await pilot.press("enter")
        await pilot.pause(0.5)

        turn = app.query_one(AgentTurnWidget)
        timeline = turn.query_one("#steps-timeline", Vertical)
        children = list(timeline.children)

        # Exact chronological interleaving: Think1 -> Tool1a -> Tool1b -> Think2 -> Tool2a -> Think3
        kinds = ["think" if isinstance(c, Collapsible) else "tool" for c in children]
        assert kinds == ["think", "tool", "tool", "think", "tool", "think"]

        # Every single timeline child must have positive rendered height (never collapsed/clipped to 0)
        assert timeline.region.height > 0
        for child in children:
            assert child.region.height > 0

        # All 3 tool widgets completed with `.ok` (parallel tools did not clobber each other!)
        tool_widgets = [c for c in children if not isinstance(c, Collapsible)]
        assert len(tool_widgets) == 3
        for tw in tool_widgets:
            assert tw.has_class("ok")

        # All 3 thinking collapsibles auto-collapsed after finish, and expanding Step 1 reveals ALL 40 lines!
        collapsibles = [c for c in children if isinstance(c, Collapsible)]
        assert all(c.collapsed is True for c in collapsibles)
        collapsibles[0].collapsed = False
        await pilot.pause(0.1)
        step1_body = collapsibles[0].query_one(".thinking-text", Static)
        rendered_full = str(step1_body.render())
        assert "LONG_THINK_LINE_01" in rendered_full
        assert "LONG_THINK_LINE_40" in rendered_full
        assert collapsibles[0].region.height >= 40
