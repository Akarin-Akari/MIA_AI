"""MIACyberApp — Claude-Code-style cyberpunk geek TUI powered by Textual."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static, TextArea

from app.agent.core import AgentExecutor
from app.cli.modals import (
    ContextModal,
    EffortPickerModal,
    HooksManagerModal,
    MCPManagerModal,
    PermissionPickerModal,
    RulesManagerModal,
    SessionPickerModal,
    SkillsManagerModal,
    StylePickerModal,
)
from app.cli.theme import TUI_CSS
from app.cli.widgets import (
    AgentTurnWidget,
    CommandTurnWidget,
    CyberCatBanner,
    CyberPromptInput,
    GeekStatusBar,
    SlashHintBar,
    SystemNoticeWidget,
    UserTurnWidget,
)
from app.config import Settings
from app.llm.base import VALID_REASONING_EFFORTS

logger = logging.getLogger(__name__)


class MIACyberApp(App[None]):
    """Full-screen cyberpunk geek TUI: cyber-cat banner + scrollable transcript + bottom composer."""

    TITLE = "MIA // Cyber-Neon Personal Agent"
    CSS = TUI_CSS

    BINDINGS = [
        Binding("ctrl+q", "quit_app", "Quit", show=False, priority=True),
        Binding("ctrl+c", "interrupt_or_hint", "Interrupt", show=False, priority=True),
        Binding("escape", "interrupt_generation", "Stop", show=False, priority=True),
        Binding("ctrl+t", "cycle_effort", "Cycle Effort", show=False, priority=True),
        Binding("ctrl+p", "open_permission", "Permission", show=False, priority=True),
        Binding("ctrl+k", "quick_compact", "Compact", show=False, priority=True),
        Binding("ctrl+s", "quick_sessions", "Sessions", show=False, priority=True),
        Binding("ctrl+n", "quick_new_session", "New Session", show=False, priority=True),
        Binding("ctrl+l", "clear_transcript", "Clear Screen", show=False, priority=True),
    ]

    def __init__(
        self,
        settings: Settings,
        *,
        resume_last: bool = False,
        resume_target: str = "",
        initial_prompt: str = "",
        agent: AgentExecutor | None = None,
        initial_conv_id: str | None = None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._resume_last = resume_last
        self._resume_target = (resume_target or "").strip()
        self._initial_prompt = (initial_prompt or "").strip()
        self._agent: AgentExecutor | None = agent
        self._owns_agent = agent is None
        self._conv_id = initial_conv_id or str(uuid.uuid4())
        self._active_task: asyncio.Task[None] | None = None
        self._active_turn_widget: AgentTurnWidget | None = None
        self._streaming = False

    def compose(self) -> ComposeResult:
        model_name = self._settings.resolved_model()
        init_effort = (
            self._agent.get_reasoning_effort()
            if self._agent is not None
            else self._settings.reasoning_effort
        )
        init_perm = (
            self._agent.get_permission_mode()
            if self._agent is not None
            else self._settings.permission_mode
        )
        init_style = (
            self._agent.get_output_style()
            if self._agent is not None
            else self._settings.output_style
        )
        from app.paths import display_short_path

        ws_label = display_short_path(
            getattr(self._agent, "workspace_dir", "") or self._settings.resolved_workspace_dir()
        )
        yield CyberCatBanner(
            model=model_name,
            provider=self._settings.llm_provider,
            session_id=self._conv_id,
            effort=init_effort,
            permission_mode=init_perm,
            output_style=init_style,
            workspace_label=ws_label,
            auto_compact_pct=int(round(self._settings.auto_compact_threshold * 100)),
        )
        yield VerticalScroll(id="transcript")
        with Vertical(id="composer-dock"):
            yield SlashHintBar()
            frame = Vertical(id="input-frame")
            frame.border_title = "❯ INPUT"
            frame.border_subtitle = "Enter 发送 · Ctrl+J 换行 · /help 命令"
            with frame:
                with Horizontal(id="prompt-row"):
                    yield Static("❯ ", id="prompt-glyph")
                    yield CyberPromptInput()
            yield GeekStatusBar(
                model=model_name,
                session_id=self._conv_id,
                effort=init_effort,
                permission_mode=init_perm,
            )

    async def on_mount(self) -> None:
        self.set_interval(0.35, self._on_animation_tick)
        prompt = self.query_one("#prompt-input", CyberPromptInput)
        prompt.focus()

        banner = self.query_one("#cyber-banner", CyberCatBanner)
        if self._agent is None:
            banner.set_state("thinking", "BOOTING")
            from app.factory import build_agent

            self._agent = await build_agent(self._settings)

        if (self._resume_last or self._resume_target) and self._agent is not None:
            selector = self._resume_target or "last"
            resolved = await self._agent._memory.sqlite.resolve_conversation(selector)
            if resolved:
                restored = await self._agent._memory.restore_conversation(resolved["id"])
                if restored:
                    self._conv_id = restored["id"]
                    msgs = self._agent._memory.working.get_messages(self._conv_id)
                    await self._replay_session_history(restored, msgs)

        await self._sync_telemetry()
        banner.set_state("idle", "ONLINE // READY")

        transcript = self.query_one("#transcript", VerticalScroll)
        if len(transcript.children) == 0:
            from app.paths import display_short_path
            from app.security.macos_permissions import check_workspace_access

            ws_path = self._settings.resolved_workspace_dir()
            ws_short = display_short_path(ws_path)
            await transcript.mount(
                SystemNoticeWidget(
                    f"NEURAL LINK ONLINE · 工作区: {ws_short} — 输入消息开始对话，或输入 `/` 查看命令（/help /perm /config /mcp /resume）"
                )
            )
            perm_check = check_workspace_access(ws_path)
            if not perm_check.readable:
                await transcript.mount(SystemNoticeWidget(f"WARN :: {perm_check.guidance}"))
            elif perm_check.broad_caution and self._agent and self._agent.get_permission_mode() != "readonly":
                await transcript.mount(
                    SystemNoticeWidget(
                        f"TRUST NOTICE :: 当前处于 {self._agent.get_permission_mode().upper()} 写入权限且工作区为 {ws_short}；敏感凭据 (.ssh/.env) 仍受保护，如需限定子项目目录可用 `mia --cwd <项目路径>`。"
                    )
                )

        if self._initial_prompt:
            await self._handle_user_submission(self._initial_prompt)

    async def on_unmount(self) -> None:
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
            try:
                await self._active_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._owns_agent and self._agent is not None:
            await self._agent.shutdown()

    # ── Telemetry & Animation Helpers ────────────────────────────────

    def _on_animation_tick(self) -> None:
        try:
            self.query_one("#cyber-banner", CyberCatBanner).tick_animation()
        except Exception:
            pass
        if self._active_turn_widget is not None:
            self._active_turn_widget.refresh_thinking_timer()

    async def _sync_telemetry(self, ctx_dict: dict[str, Any] | None = None) -> None:
        if self._agent is None:
            return
        effort = self._agent.get_reasoning_effort()
        perm = self._agent.get_permission_mode()
        style_key = self._agent.get_output_style()
        tools_count = len(self._agent._tools.list_tools())
        if self._agent.mcp and getattr(self._agent.mcp, "lazy_tools", False):
            tools_count += self._agent.mcp.total_catalog_tools()
        skills_count = len(self._agent.skills.list_skills()) if self._agent.skills else 0
        mcp_count = len(self._agent.mcp.list_servers()) if self._agent.mcp else 0

        if ctx_dict is None:
            usage = await self._agent.get_context_usage(self._conv_id)
            ctx_dict = usage.to_dict() if usage is not None else None

        from app.paths import display_short_path

        ws_label = display_short_path(
            getattr(self._agent, "workspace_dir", "") or self._settings.resolved_workspace_dir()
        )
        banner = self.query_one("#cyber-banner", CyberCatBanner)
        banner.update_telemetry(
            session_id=self._conv_id,
            effort=effort,
            permission_mode=perm,
            output_style=style_key,
            workspace_label=ws_label,
            tools_count=tools_count,
            skills_count=skills_count,
            mcp_count=mcp_count,
        )
        hud = self.query_one("#geek-hud", GeekStatusBar)
        hud.update_hud(
            session_id=self._conv_id,
            effort=effort,
            permission_mode=perm,
            ctx_usage=ctx_dict,
            streaming=self._streaming,
        )

    def _set_streaming_chrome(self, streaming: bool) -> None:
        self._streaming = streaming
        frame = self.query_one("#input-frame", Vertical)
        if streaming:
            frame.add_class("streaming")
            frame.border_title = "⚡ STREAMING"
            frame.border_subtitle = "按 Esc 或 Ctrl+C 中断当前生成"
        else:
            frame.remove_class("streaming")
            frame.border_title = "❯ INPUT"
            frame.border_subtitle = "Enter 发送 · Ctrl+J 换行 · /help 命令"
        self.query_one("#geek-hud", GeekStatusBar).update_hud(streaming=streaming)

    def _scroll_if_pinned(self, *, force: bool = False) -> None:
        transcript = self.query_one("#transcript", VerticalScroll)
        if force or (transcript.max_scroll_y - transcript.scroll_y <= 4):
            transcript.scroll_end(animate=False)

    async def _replay_session_history(
        self,
        session: dict[str, Any],
        messages: list[Any],
    ) -> None:
        transcript = self.query_one("#transcript", VerticalScroll)
        await transcript.remove_children()

        title = session.get("title") or "(untitled)"
        await transcript.mount(
            SystemNoticeWidget(
                f"SESSION RESTORED :: {self._conv_id[:8]} — {title} ({len(messages)} hot msgs)"
            )
        )
        if session.get("summary"):
            await transcript.mount(
                CommandTurnWidget("Compacted Checkpoint", session["summary"], ok=True)
            )
        model_name = self._settings.resolved_model()
        for msg in messages:
            role = getattr(msg, "role", None) or (msg.get("role") if isinstance(msg, dict) else "assistant")
            content = getattr(msg, "content", None) if not isinstance(msg, dict) else msg.get("content", "")
            if role == "user":
                await transcript.mount(UserTurnWidget(content or ""))
            else:
                await transcript.mount(AgentTurnWidget(model_name, initial_content=content or "", streaming=False))
        self._scroll_if_pinned(force=True)

    # ── Input & Slash Hint Events ────────────────────────────────────

    _COMMANDS_REQUIRING_ARGS = frozenset({"/rename"})

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id == "prompt-input":
            self.query_one("#slash-hints", SlashHintBar).update_query(event.text_area.text)

    def on_cyber_prompt_input_slash_navigate(self, event: CyberPromptInput.SlashNavigate) -> None:
        self.query_one("#slash-hints", SlashHintBar).move_selection(event.delta)

    async def on_cyber_prompt_input_slash_accept(self, event: CyberPromptInput.SlashAccept) -> None:
        hints = self.query_one("#slash-hints", SlashHintBar)
        inp = self.query_one("#prompt-input", CyberPromptInput)
        selected = hints.selected_command
        raw = inp.text.strip()

        if not selected:
            hints.close()
            if event.submit and raw:
                inp.record_history(raw)
                inp.load_text("")
                await self._handle_user_submission(raw)
            return

        # Tab (or Enter on commands requiring arguments like /rename): autocomplete into input
        if not event.submit or (selected in self._COMMANDS_REQUIRING_ARGS and raw != selected):
            completed = selected + " "
            inp.load_text(completed)
            inp.move_cursor((0, len(completed)))
            hints.close()
            return

        # Enter with slash menu open: immediately execute the selected command
        hints.close()
        inp.record_history(selected)
        inp.load_text("")
        await self._handle_user_submission(selected)

    async def on_cyber_prompt_input_submitted(self, event: CyberPromptInput.Submitted) -> None:
        self.query_one("#slash-hints", SlashHintBar).close()
        await self._handle_user_submission(event.value)

    async def _handle_user_submission(self, text: str) -> None:
        if self._agent is None:
            return
        if self._streaming:
            transcript = self.query_one("#transcript", VerticalScroll)
            await transcript.mount(SystemNoticeWidget("当前正在生成中，请先按 Esc 中断或等待完成。"))
            self._scroll_if_pinned(force=True)
            return

        lower = text.strip().lower()
        if lower in ("quit", "exit", "/quit", "/exit"):
            self.exit()
            return
        if lower == "/clear":
            await self.action_clear_transcript()
            return
        if lower == "/effort":
            self._open_effort_picker()
            return
        if lower in ("/resume", "/sessions", "/history"):
            await self._open_session_picker()
            return
        if lower in ("/context", "/ctx"):
            await self._open_context_modal()
            return
        if lower in ("/skills", "/skill", "/skills list"):
            self._open_skills_manager()
            return
        if lower in ("/mcp", "/mcp list"):
            self._open_mcp_manager()
            return
        if lower in ("/perm", "/permission", "/mode"):
            self._open_permission_picker()
            return
        if lower in ("/rules", "/rule", "/rules list"):
            self._open_rules_manager()
            return
        if lower in ("/style", "/styles", "/output-style", "/style list"):
            self._open_style_picker()
            return
        if lower in ("/hooks", "/hook", "/hooks list"):
            self._open_hooks_manager()
            return

        # Unified /command interception (parameterized commands & /help /compact /new /rename)
        if self._agent.commands and self._agent.commands.is_command(text):
            await self._run_slash_command(text)
            return

        # Normal streaming agent conversation turn
        transcript = self.query_one("#transcript", VerticalScroll)
        await transcript.mount(UserTurnWidget(text))
        turn_widget = AgentTurnWidget(self._settings.resolved_model(), streaming=True)
        await transcript.mount(turn_widget)
        self._scroll_if_pinned(force=True)

        self._active_turn_widget = turn_widget
        self._active_task = asyncio.create_task(self._stream_turn(text, turn_widget))

    async def _run_slash_command(self, raw_command: str) -> None:
        if self._agent is None or not self._agent.commands:
            return
        transcript = self.query_one("#transcript", VerticalScroll)
        banner = self.query_one("#cyber-banner", CyberCatBanner)
        banner.set_state("tooling", raw_command.split()[0].upper())

        result = await self._agent.commands.execute(raw_command, self._conv_id)
        self._conv_id = result.conversation_id

        if result.action == "switch_session":
            sess = result.data.get("session") or {"id": self._conv_id, "title": ""}
            msgs = result.data.get("messages") or []
            await self._replay_session_history(sess, msgs)
            if not msgs:
                await transcript.mount(CommandTurnWidget(result.command, result.message, ok=result.ok))
        else:
            await transcript.mount(CommandTurnWidget(result.command, result.message, ok=result.ok))

        await self._sync_telemetry(ctx_dict=result.data.get("context"))
        banner.set_state("idle", "ONLINE // READY")
        self._scroll_if_pinned(force=True)

    async def _stream_turn(self, user_text: str, turn_widget: AgentTurnWidget) -> None:
        assert self._agent is not None
        banner = self.query_one("#cyber-banner", CyberCatBanner)
        transcript = self.query_one("#transcript", VerticalScroll)

        self._set_streaming_chrome(True)
        banner.set_state("thinking", "CONNECTING")
        final_content = ""
        final_ctx: dict[str, Any] | None = None
        interrupted = False
        had_error = False

        try:
            async for event in self._agent.run_stream(
                user_message=user_text,
                conversation_id=self._conv_id,
            ):
                if event.type == "thinking":
                    banner.set_state("thinking", "THINKING")
                    await turn_widget.append_thinking(event.delta, step=int(event.data.get("iteration", 1)))
                    self._scroll_if_pinned()

                elif event.type == "tool_call":
                    tname = str(event.data.get("name", "tool"))
                    banner.set_state("tooling", f"TOOL:{tname}")
                    await turn_widget.add_tool_call(
                        tname,
                        event.data.get("input"),
                        tool_call_id=str(event.data.get("tool_call_id", "")),
                    )
                    self._scroll_if_pinned()

                elif event.type == "tool_result":
                    turn_widget.finish_tool_result(
                        str(event.data.get("name", "tool")),
                        bool(event.data.get("ok", True)),
                        str(event.data.get("preview", "")),
                        tool_call_id=str(event.data.get("tool_call_id", "")),
                    )
                    banner.set_state("thinking", "SYNTHESIZING")
                    self._scroll_if_pinned()

                elif event.type == "content":
                    banner.set_state("streaming", "STREAMING")
                    turn_widget.append_content(event.delta)
                    self._scroll_if_pinned()

                elif event.type == "status":
                    phase = event.data.get("phase")
                    if phase == "recalling_memory":
                        banner.set_state("thinking", "RECALLING MEM")
                    elif phase == "verifying":
                        banner.set_state("thinking", "VERIFYING")
                    elif phase == "compacting":
                        pct = event.data.get("percent", 92.0)
                        banner.set_state("compacting", f"COMPACT {pct:.0f}%")
                        await transcript.mount(
                            SystemNoticeWidget(f"AUTO-COMPACT :: 上下文已达 {pct:.1f}% (>=92%)，正在压缩早期历史...")
                        )
                        self._scroll_if_pinned()
                    elif phase == "continuing":
                        c_idx = event.data.get("continuation", 1)
                        c_max = event.data.get("max_continuations", 3)
                        step = event.data.get("step", 0)
                        banner.set_state("thinking", f"AUTO-CONT {c_idx}/{c_max}")
                        await transcript.mount(
                            SystemNoticeWidget(
                                f"AUTO-CONTINUE :: 已执行 {step} 步，自动续跑第 {c_idx}/{c_max} 段..."
                            )
                        )
                        self._scroll_if_pinned()

                elif event.type == "compact":
                    if event.data.get("compacted"):
                        bt = event.data.get("before_tokens", 0)
                        at = event.data.get("after_tokens", 0)
                        if event.data.get("mode") == "microcompact":
                            c_cnt = int(event.data.get("cleared_count", 0)) + int(event.data.get("collapsed_count", 0))
                            label = f"MICRO-COMPACT :: pruned {c_cnt} old tool output(s) ({bt:,} → {at:,} tokens)"
                        else:
                            label = f"COMPACT COMPLETE :: {bt:,} → {at:,} tokens"
                        await transcript.mount(SystemNoticeWidget(label))
                        self._scroll_if_pinned()

                elif event.type == "revised":
                    final_content = str(event.data.get("content", ""))
                    await turn_widget.set_revised(final_content)
                    self._scroll_if_pinned()

                elif event.type == "error":
                    had_error = True
                    banner.set_state("error", "ERROR")
                    await transcript.mount(SystemNoticeWidget(f"ERR :: {event.data.get('message', 'Unknown error')}"))
                    self._scroll_if_pinned()

                elif event.type == "done":
                    final_content = str(event.data.get("content", final_content))
                    final_ctx = event.data.get("context")

        except asyncio.CancelledError:
            interrupted = True
            banner.set_state("idle", "INTERRUPTED")
        except Exception as e:
            had_error = True
            banner.set_state("error", "ERROR")
            logger.error("TUI stream failed: %s", e, exc_info=True)
            await transcript.mount(SystemNoticeWidget(f"ERR :: {type(e).__name__}: {e}"))
        finally:
            await turn_widget.finish(
                final_content=final_content,
                effort=self._agent.get_reasoning_effort(),
                interrupted=interrupted,
            )
            self._active_turn_widget = None
            self._active_task = None
            self._set_streaming_chrome(False)
            await self._sync_telemetry(ctx_dict=final_ctx)
            if not had_error:
                banner.set_state("idle", "ONLINE // READY")
            self._scroll_if_pinned()
            self.query_one("#prompt-input", CyberPromptInput).focus()

    # ── Keybinding & Interactive Modal Actions ───────────────────────

    def _in_modal(self) -> bool:
        return isinstance(self.screen, ModalScreen)

    def action_quit_app(self) -> None:
        self.exit()

    async def action_interrupt_generation(self) -> None:
        if self._in_modal():
            # Let the active modal decide (e.g. close inner install box first or dismiss)
            action = getattr(self.screen, "action_dismiss_or_close_input", None) or getattr(
                self.screen, "action_cancel", None
            ) or getattr(self.screen, "action_close", None)
            if callable(action):
                action()
            else:
                self.screen.dismiss(None)
            return
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
            return
        hints = self.query_one("#slash-hints", SlashHintBar)
        if hints.is_open:
            hints.close()

    async def action_interrupt_or_hint(self) -> None:
        if self._in_modal():
            self.screen.dismiss(None)
            return
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
        else:
            transcript = self.query_one("#transcript", VerticalScroll)
            await transcript.mount(SystemNoticeWidget("按 Ctrl+Q 或输入 /quit 退出 MIA。"))
            self._scroll_if_pinned(force=True)

    def _open_effort_picker(self) -> None:
        if self._agent is None or self._streaming or self._in_modal():
            return
        cur = self._agent.get_reasoning_effort()

        async def _on_picked(chosen: str | None) -> None:
            if chosen and self._agent is not None:
                prev = self._agent.get_reasoning_effort()
                if chosen != prev:
                    await self._agent.set_reasoning_effort(chosen, conv_id=self._conv_id)
                    await self._sync_telemetry()
                    transcript = self.query_one("#transcript", VerticalScroll)
                    await transcript.mount(
                        SystemNoticeWidget(f"EFFORT :: thinking effort switched {prev.upper()} → {chosen.upper()}")
                    )
                    self._scroll_if_pinned(force=True)
            self.query_one("#prompt-input", CyberPromptInput).focus()

        self.push_screen(EffortPickerModal(cur), callback=_on_picked)

    async def _open_session_picker(self) -> None:
        if self._agent is None or self._streaming or self._in_modal():
            return
        sessions = await self._agent._memory.sqlite.list_conversations(limit=50)

        async def _on_session_action(result: dict[str, Any] | None) -> None:
            if result:
                act = result.get("action")
                if act == "resume" and result.get("conv_id"):
                    await self._run_slash_command(f"/resume {result['conv_id']}")
                elif act == "new":
                    await self._run_slash_command("/new")
            self.query_one("#prompt-input", CyberPromptInput).focus()

        self.push_screen(
            SessionPickerModal(
                sessions=sessions,
                current_conv_id=self._conv_id,
                sqlite_store=self._agent._memory.sqlite,
            ),
            callback=_on_session_action,
        )

    async def _open_context_modal(self) -> None:
        if self._agent is None or self._streaming or self._in_modal():
            return
        if self._agent.compactor is None:
            await self._run_slash_command("/context")
            return
        breakdown = await self._agent.compactor.inspect_breakdown(self._conv_id)

        async def _on_ctx_close(action: str | None) -> None:
            if action == "compact":
                await self._run_slash_command("/compact")
            self.query_one("#prompt-input", CyberPromptInput).focus()

        self.push_screen(
            ContextModal(breakdown=breakdown, effort=self._agent.get_reasoning_effort()),
            callback=_on_ctx_close,
        )

    def _open_skills_manager(self) -> None:
        if self._agent is None or self._streaming or self._in_modal() or not self._agent.skills:
            return

        async def _on_skills_close(changed: bool | None) -> None:
            if changed:
                await self._sync_telemetry()
            self.query_one("#prompt-input", CyberPromptInput).focus()

        self.push_screen(SkillsManagerModal(self._agent.skills), callback=_on_skills_close)

    def _open_mcp_manager(self) -> None:
        if self._agent is None or self._streaming or self._in_modal() or not self._agent.mcp:
            return

        async def _on_mcp_close(changed: bool | None) -> None:
            if changed:
                await self._sync_telemetry()
            self.query_one("#prompt-input", CyberPromptInput).focus()

        self.push_screen(MCPManagerModal(self._agent.mcp), callback=_on_mcp_close)

    def _open_permission_picker(self) -> None:
        if self._agent is None or self._streaming or self._in_modal():
            return
        cur = self._agent.get_permission_mode()

        async def _on_perm_picked(chosen: str | None) -> None:
            if chosen and self._agent is not None:
                prev = self._agent.get_permission_mode()
                if chosen != prev:
                    self._agent.set_permission_mode(chosen)
                    await self._sync_telemetry()
                    transcript = self.query_one("#transcript", VerticalScroll)
                    await transcript.mount(
                        SystemNoticeWidget(f"PERMISSION :: sandbox tier switched {prev.upper()} → {chosen.upper()}")
                    )
                    self._scroll_if_pinned(force=True)
            self.query_one("#prompt-input", CyberPromptInput).focus()

        self.push_screen(PermissionPickerModal(cur), callback=_on_perm_picked)

    def _open_rules_manager(self) -> None:
        if self._agent is None or self._streaming or self._in_modal() or not self._agent.rules:
            return

        async def _on_rules_close(changed: bool | None) -> None:
            if changed:
                await self._sync_telemetry()
            self.query_one("#prompt-input", CyberPromptInput).focus()

        self.push_screen(RulesManagerModal(self._agent.rules), callback=_on_rules_close)

    def _open_style_picker(self) -> None:
        if self._agent is None or self._streaming or self._in_modal() or not self._agent.styles:
            return

        async def _on_style_picked(chosen: str | None) -> None:
            if chosen and self._agent is not None:
                prev = self._agent.get_output_style()
                if chosen != prev:
                    info = await self._agent.set_output_style(chosen)
                    await self._sync_telemetry()
                    transcript = self.query_one("#transcript", VerticalScroll)
                    await transcript.mount(
                        SystemNoticeWidget(f"STYLE :: output style switched to {info.key} ({info.name})")
                    )
                    self._scroll_if_pinned(force=True)
            self.query_one("#prompt-input", CyberPromptInput).focus()

        self.push_screen(StylePickerModal(self._agent.styles), callback=_on_style_picked)

    def _open_hooks_manager(self) -> None:
        if self._agent is None or self._streaming or self._in_modal():
            return
        hm = getattr(self._agent, "hooks", None)
        if hm is None:
            asyncio.create_task(self._run_slash_command("/hooks"))
            return

        async def _on_hooks_close(changed: bool | None) -> None:
            if changed:
                await self._sync_telemetry()
            self.query_one("#prompt-input", CyberPromptInput).focus()

        self.push_screen(
            HooksManagerModal(hm, settings_store=getattr(self._agent, "settings_store", None)),
            callback=_on_hooks_close,
        )

    async def action_cycle_effort(self) -> None:
        self._open_effort_picker()

    async def action_open_permission(self) -> None:
        self._open_permission_picker()

    async def action_quick_compact(self) -> None:
        if not self._streaming and not self._in_modal():
            await self._run_slash_command("/compact")

    async def action_quick_sessions(self) -> None:
        if not self._streaming and not self._in_modal():
            await self._open_session_picker()

    async def action_quick_new_session(self) -> None:
        if not self._streaming and not self._in_modal():
            await self._run_slash_command("/new")

    async def action_clear_transcript(self) -> None:
        if self._in_modal():
            return
        transcript = self.query_one("#transcript", VerticalScroll)
        await transcript.remove_children()
        await transcript.mount(SystemNoticeWidget("SCREEN CLEARED — 会话上下文与历史记录仍完好保留。"))


def run_tui(
    settings: Settings,
    resume_last: bool = False,
    resume_target: str = "",
    initial_prompt: str = "",
) -> None:
    """Launch MIA's full-screen cyberpunk geek TUI."""
    from logging.handlers import RotatingFileHandler
    from pathlib import Path

    # Log to rotating file (~/.mia/memory/mia.log) instead of stderr so full-screen frames stay clean
    # while every ReAct turn, tool call, latency, and traceback remains inspectable.
    log_dir = Path(settings.memory_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "mia.log"
    handler: logging.Handler
    try:
        handler = RotatingFileHandler(
            log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
    except OSError:
        handler = logging.NullHandler()

    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        handlers=[handler],
        force=True,
    )
    app = MIACyberApp(
        settings=settings,
        resume_last=resume_last,
        resume_target=resume_target,
        initial_prompt=initial_prompt,
    )
    app.run()
