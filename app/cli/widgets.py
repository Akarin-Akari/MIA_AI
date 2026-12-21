"""Modular Textual widgets for MIA's Claude-Code-style cyberpunk geek TUI."""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Collapsible, Markdown, Static, TextArea

from app.cli.theme import (
    EFFORT_STYLES,
    RAINBOW_CYBER_STOPS,
    SLASH_COMMANDS,
    gradient_text,
    rainbow_divider,
    render_cyber_cat,
)
from app.security.permissions import PERMISSION_META_BY_KEY


def _now_hhmmss() -> str:
    return datetime.now().strftime("%H:%M:%S")


class CyberCatBanner(Vertical):
    """Top cyberpunk mascot banner with live-animated RGB cat & telemetry."""

    def __init__(
        self,
        model: str,
        provider: str,
        session_id: str,
        effort: str = "low",
        permission_mode: str = "readonly",
        output_style: str = "mia-miao",
        workspace_label: str = "~",
        tools_count: int = 0,
        skills_count: int = 0,
        mcp_count: int = 0,
        auto_compact_pct: int = 92,
    ) -> None:
        super().__init__(id="cyber-banner")
        self._model = model
        self._provider = provider
        self._session_id = session_id
        self._effort = effort
        self._permission_mode = permission_mode
        self._output_style = output_style
        self._workspace_label = workspace_label
        self._tools_count = tools_count
        self._skills_count = skills_count
        self._mcp_count = mcp_count
        self._auto_compact_pct = auto_compact_pct
        self._state = "idle"
        self._status_detail = "READY"
        self._frame = 0

    def compose(self) -> ComposeResult:
        with Horizontal(id="banner-row"):
            yield Static(render_cyber_cat("idle", 0), id="cat-art")
            with Vertical(id="banner-info"):
                yield Static(self._render_title(), id="banner-title")
                yield Static(self._render_meta(), id="banner-meta")
                yield Static(self._render_hints(), id="banner-hints")
        yield Static(rainbow_divider(88, 0.0), id="banner-divider")

    def _render_title(self) -> Text:
        t = Text()
        t.append_text(gradient_text("⚡ MIA  //  CYBER-NEON PERSONAL AGENT", RAINBOW_CYBER_STOPS, bold=True, phase=self._frame * 0.03))
        t.append("   ")
        badge_colors = {
            "idle": "#00ff88",
            "thinking": "#ff00aa",
            "tooling": "#f3e600",
            "streaming": "#00f0ff",
            "compacting": "#f59e0b",
            "error": "#ff3366",
        }
        c = badge_colors.get(self._state, "#00f0ff")
        t.append(f"[ {self._status_detail} ]", style=Style(color=c, bold=True))
        return t

    def _render_meta(self) -> Text:
        eff_label, eff_color = EFFORT_STYLES.get(self._effort, ("LOW", "#00ff88"))
        perm_meta = PERMISSION_META_BY_KEY.get(self._permission_mode)
        perm_short = perm_meta.short if perm_meta else self._permission_mode.upper()
        perm_color = perm_meta.color if perm_meta else "#00ff88"

        t = Text()
        t.append("MODEL ", style="bold #6b7294")
        t.append(self._model, style="bold #00f0ff")
        t.append("  ·  ", style="#363663")
        t.append("EFFORT ", style="bold #6b7294")
        t.append(f"[{eff_label}]", style=Style(color=eff_color, bold=True))
        t.append("  ·  ", style="#363663")
        t.append("PERM ", style="bold #6b7294")
        t.append(f"[{perm_short}]", style=Style(color=perm_color, bold=True))
        t.append("  ·  ", style="#363663")
        t.append("STYLE ", style="bold #6b7294")
        t.append(self._output_style, style="bold #ff79c6")
        t.append("\n")
        t.append("SESSION ", style="bold #6b7294")
        t.append(self._session_id[:8], style="bold #00ff88")
        t.append("  ·  ", style="#363663")
        t.append("WD ", style="bold #6b7294")
        t.append(self._workspace_label, style="bold #38bdf8")
        t.append("  ·  ", style="#363663")
        t.append(f"TOOLS:{self._tools_count}", style="#8be9fd")
        t.append("  ", style="#363663")
        t.append(f"SKILLS:{self._skills_count}", style="#c084fc")
        t.append("  ", style="#363663")
        t.append(f"MCP:{self._mcp_count}", style="#f3e600")
        t.append("  ·  ", style="#363663")
        t.append(f"AUTO-COMPACT:{self._auto_compact_pct}%", style="#ff79c6")
        return t

    @staticmethod
    def _render_hints() -> Text:
        t = Text()
        hints = [
            ("Enter", "发送"),
            ("Ctrl+J", "换行"),
            ("Ctrl+T", "Effort"),
            ("Ctrl+P", "权限"),
            ("Ctrl+S", "会话"),
            ("Esc", "中断"),
            ("/help", "命令"),
        ]
        for idx, (k, desc) in enumerate(hints):
            if idx > 0:
                t.append("  ·  ", style="#2b2b4a")
            t.append(k, style="bold #00f0ff")
            t.append(f" {desc}", style="#6b7294")
        return t

    def tick_animation(self) -> None:
        """Advance cyber-cat animation frame."""
        self._frame += 1
        try:
            self.query_one("#cat-art", Static).update(render_cyber_cat(self._state, self._frame))
            if self._state != "idle":
                self.query_one("#banner-title", Static).update(self._render_title())
                width = max(40, self.size.width - 4)
                self.query_one("#banner-divider", Static).update(
                    rainbow_divider(width, phase=(self._frame * 0.04) % 1.0)
                )
        except Exception:
            pass

    def on_resize(self, event: events.Resize) -> None:
        try:
            width = max(30, event.size.width - 4)
            self.query_one("#banner-divider", Static).update(
                rainbow_divider(width, phase=(self._frame * 0.04) % 1.0)
            )
        except Exception:
            pass

    def set_state(self, state: str, detail: str = "") -> None:
        self._state = state
        self._status_detail = detail or state.upper()
        try:
            self.query_one("#cat-art", Static).update(render_cyber_cat(self._state, self._frame))
            self.query_one("#banner-title", Static).update(self._render_title())
        except Exception:
            pass

    def update_telemetry(
        self,
        *,
        session_id: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        output_style: str | None = None,
        workspace_label: str | None = None,
        tools_count: int | None = None,
        skills_count: int | None = None,
        mcp_count: int | None = None,
    ) -> None:
        if session_id is not None:
            self._session_id = session_id
        if effort is not None:
            self._effort = effort
        if permission_mode is not None:
            self._permission_mode = permission_mode
        if output_style is not None:
            self._output_style = output_style
        if workspace_label is not None:
            self._workspace_label = workspace_label
        if tools_count is not None:
            self._tools_count = tools_count
        if skills_count is not None:
            self._skills_count = skills_count
        if mcp_count is not None:
            self._mcp_count = mcp_count
        try:
            self.query_one("#banner-meta", Static).update(self._render_meta())
        except Exception:
            pass


class UserTurnWidget(Vertical):
    """Rendered user prompt card in the conversation transcript."""

    def __init__(self, text: str, timestamp: str = "") -> None:
        super().__init__(classes="msg-card msg-user")
        self._text = text
        self._ts = timestamp or _now_hhmmss()

    def compose(self) -> ComposeResult:
        hdr = Text()
        hdr.append("❯ YOU", style="bold #00ff88")
        hdr.append(f"  {self._ts}", style="#56637a")
        yield Static(hdr, classes="msg-header")
        yield Static(self._text, classes="msg-body", markup=False)


class CommandTurnWidget(Vertical):
    """Rendered `/command` execution result card."""

    def __init__(self, command: str, body_markdown: str, ok: bool = True) -> None:
        super().__init__(classes="msg-card msg-command")
        self._command = command or "/command"
        self._body = body_markdown
        self._ok = ok

    def compose(self) -> ComposeResult:
        hdr = Text()
        badge_style = "bold #00f0ff" if self._ok else "bold #ff3366"
        hdr.append(f"⌘ {self._command}", style=badge_style)
        hdr.append(f"  {_now_hhmmss()}", style="#56637a")
        yield Static(hdr, classes="msg-header")
        with Vertical(classes="msg-body"):
            yield Markdown(self._body)


class SystemNoticeWidget(Static):
    """Compact cyber status notification banner inside the transcript."""

    def __init__(self, text: str) -> None:
        rendered = Text()
        rendered.append("// ", style="bold #00f0ff")
        rendered.append(text, style="#8be9fd")
        super().__init__(rendered, classes="msg-card msg-system")


class _ThinkingStepState:
    """Per-step state for chronological thinking blocks inside `AgentTurnWidget`."""

    __slots__ = ("step", "box", "body", "buf", "started_at", "elapsed", "active")

    def __init__(self, step: int, box: Collapsible, body: Static) -> None:
        self.step = step
        self.box = box
        self.body = body
        self.buf = ""
        self.started_at: float | None = time.perf_counter()
        self.elapsed = 0.0
        self.active = True


class AgentTurnWidget(Vertical):
    """Live-streaming agent response card with chronological multi-step thinking, tools, and markdown."""

    _LIVE_THINKING_TAIL_LINES = 14

    def __init__(self, model: str, initial_content: str = "", streaming: bool = True) -> None:
        super().__init__(classes="msg-card msg-agent")
        self._model = model
        self._streaming = streaming
        self._started_at = time.perf_counter()
        self._thinking_steps: list[_ThinkingStepState] = []
        self._active_thinking: _ThinkingStepState | None = None
        self._running_tools: list[tuple[str, str, Static]] = []  # (tool_call_id, name, widget)
        self._tool_count = 0
        self._content_buf = initial_content
        self._stream_static: Static | None = None
        self._final_md: Markdown | None = None
        self._footer: Static | None = None

    @property
    def total_thinking_elapsed(self) -> float:
        total = 0.0
        for st in self._thinking_steps:
            total += st.elapsed
            if st.active and st.started_at is not None:
                total += time.perf_counter() - st.started_at
        return total

    def compose(self) -> ComposeResult:
        hdr = Text()
        hdr.append_text(gradient_text("⚡ MIA", RAINBOW_CYBER_STOPS, bold=True))
        hdr.append(f"  [{self._model}]  {_now_hhmmss()}", style="#6b7294")
        yield Static(hdr, classes="msg-header")

        # Chronological container: Step 1 Thinking -> Step 1 Tools -> Step 2 Thinking -> Step 2 Tools -> ...
        yield Vertical(id="steps-timeline")

        if self._streaming:
            self._stream_static = Static(
                Text("▊", style="bold #00ff88"),
                classes="msg-body",
            )
            yield self._stream_static
        else:
            self._final_md = Markdown(self._content_buf or "")
            with Vertical(classes="msg-body"):
                yield self._final_md

        self._footer = Static("", classes="turn-footer")
        self._footer.display = False
        yield self._footer

    def _format_live_thinking_preview(self, buf: str) -> str:
        """Keep active streaming thinking responsive while preserving 100% full text in `buf`."""
        lines = buf.splitlines()
        if len(lines) <= self._LIVE_THINKING_TAIL_LINES:
            return buf
        hidden = len(lines) - self._LIVE_THINKING_TAIL_LINES
        tail = "\n".join(lines[-self._LIVE_THINKING_TAIL_LINES :])
        return f"… [{hidden} earlier line(s) · {len(buf):,} chars total · click after finish to view all]\n{tail}"

    async def append_thinking(self, delta: str, step: int = 1) -> None:
        """Append incremental thinking tokens into the chronological Collapsible block for `step`."""
        # If an earlier step's thinking block is still active, finalize & collapse it before starting `step`
        if self._active_thinking is not None and self._active_thinking.step != step:
            self.finalize_thinking(auto_collapse=True)

        if self._active_thinking is None:
            body = Static("", classes="thinking-text", markup=False)
            step_prefix = f"STEP {step} " if (step > 1 or len(self._thinking_steps) > 0) else ""
            box = Collapsible(
                body,
                title=f"💭 {step_prefix}THINKING // 0.0s",
                collapsed=False,
                collapsed_symbol="▸",
                expanded_symbol="▾",
                classes="thinking-box",
            )
            timeline = self.query_one("#steps-timeline", Vertical)
            await timeline.mount(box)
            state = _ThinkingStepState(step=step, box=box, body=body)
            self._thinking_steps.append(state)
            self._active_thinking = state

        self._active_thinking.buf += delta
        self._active_thinking.body.update(self._format_live_thinking_preview(self._active_thinking.buf))
        self.refresh_thinking_timer()

    def refresh_thinking_timer(self) -> None:
        if self._active_thinking is not None and self._active_thinking.active and self._active_thinking.started_at is not None:
            st = self._active_thinking
            elapsed = st.elapsed + (time.perf_counter() - st.started_at)
            step_prefix = f"STEP {st.step} " if (st.step > 1 or len(self._thinking_steps) > 1) else ""
            st.box.title = f"💭 {step_prefix}THINKING // {elapsed:.1f}s ({len(st.buf):,} chars)"
            return
        # Show live elapsed wait indicator while waiting for first streamed token / tool call
        if self._streaming and self._stream_static is not None and not self._content_buf:
            wait_s = time.perf_counter() - self._started_at
            if self._running_tools:
                names = ", ".join(name for _, name, _ in self._running_tools[-2:])
                status_text = f"⚙ 工具执行中 ({names})… {wait_s:.1f}s "
            elif self._thinking_steps or self._tool_count > 0:
                status_text = f"⚡ 推理整理中… {wait_s:.1f}s "
            else:
                status_text = f"⏳ 等待模型响应中… {wait_s:.1f}s "
            t = Text(status_text, style="#7c84a8")
            t.append("▊", style="bold #00ff88")
            self._stream_static.update(t)

    def finalize_thinking(self, *, auto_collapse: bool = True) -> None:
        """Finalize active thinking step, restore 100% untruncated text, and optionally collapse."""
        st = self._active_thinking
        if st is None:
            return
        if st.active and st.started_at is not None:
            st.elapsed += time.perf_counter() - st.started_at
            st.started_at = None
            st.active = False

        # Restore FULL untruncated text so expanding the collapsible never loses a single character
        st.body.update(st.buf)
        step_prefix = f"STEP {st.step} " if (st.step > 1 or len(self._thinking_steps) > 1) else ""
        st.box.title = (
            f"💭 {step_prefix}THOUGHT // {st.elapsed:.1f}s ({len(st.buf):,} chars · click to expand)"
        )
        if auto_collapse:
            st.box.collapsed = True
        self._active_thinking = None

    async def add_tool_call(
        self,
        name: str,
        tool_input: dict[str, Any] | None = None,
        *,
        tool_call_id: str = "",
    ) -> None:
        # Collapse the preceding step's thinking cleanly so tool execution & next step stay visible
        self.finalize_thinking(auto_collapse=True)
        args_str = json.dumps(tool_input or {}, ensure_ascii=False)
        if len(args_str) > 160:
            args_str = args_str[:157] + "..."

        t = Text()
        t.append("⚙ ", style="bold #00f0ff")
        t.append(name, style="bold #f3e600")
        t.append(f"({args_str})", style="#8b92b8")
        t.append("  [RUNNING]", style="bold #00f0ff")

        widget = Static(t, classes="tool-log")
        self._tool_count += 1
        self._running_tools.append((tool_call_id, name, widget))
        timeline = self.query_one("#steps-timeline", Vertical)
        await timeline.mount(widget)

    def finish_tool_result(
        self,
        name: str,
        ok: bool,
        preview: str,
        *,
        tool_call_id: str = "",
    ) -> None:
        if not self._running_tools:
            return
        match_idx = -1
        if tool_call_id:
            for idx, (tc_id, _, _) in enumerate(self._running_tools):
                if tc_id == tool_call_id:
                    match_idx = idx
                    break
        if match_idx < 0:
            for idx, (_, t_name, _) in enumerate(self._running_tools):
                if t_name == name:
                    match_idx = idx
                    break
        if match_idx < 0:
            match_idx = 0

        _, _, widget = self._running_tools.pop(match_idx)
        clean_prev = " ".join((preview or "").split())
        if len(clean_prev) > 220:
            clean_prev = clean_prev[:217] + "..."

        t = Text()
        t.append("✓ " if ok else "✗ ", style="bold #00ff88" if ok else "bold #ff3366")
        t.append(name, style="bold #f3e600")
        t.append("  ")
        t.append(clean_prev, style="#9ca3c9" if ok else "#ff99b3")

        widget.update(t)
        widget.add_class("ok" if ok else "err")

    def append_content(self, delta: str) -> None:
        self.finalize_thinking(auto_collapse=True)
        self._content_buf += delta
        if self._stream_static is not None:
            t = Text(self._content_buf, style="#e6e8ff")
            t.append("▊", style="bold #00ff88")
            self._stream_static.update(t)

    async def set_revised(self, revised_text: str) -> None:
        self.finalize_thinking(auto_collapse=True)
        self._content_buf = revised_text
        if self._stream_static is not None:
            self._stream_static.update(Text(self._content_buf, style="#e6e8ff"))
        await self.mount(Static("⚡ SELF-VERIFIER // REVISED ANSWER", classes="revised-banner"))

    async def finish(self, final_content: str = "", effort: str = "", interrupted: bool = False) -> None:
        """Render final polished Markdown and show turn timing summary."""
        self.finalize_thinking(auto_collapse=True)
        text = final_content or self._content_buf
        if interrupted and text:
            text += "\n\n*(generation interrupted)*"
        elif interrupted and not text:
            text = "*(generation interrupted)*"
        self._content_buf = text

        if self._stream_static is not None:
            await self._stream_static.remove()
            self._stream_static = None

        if self._final_md is None:
            md_wrap = Vertical(classes="msg-body")
            self._final_md = Markdown(self._content_buf)
            await self.mount(md_wrap, before=self._footer)
            await md_wrap.mount(self._final_md)
        else:
            await self._final_md.update(self._content_buf)

        total_s = time.perf_counter() - self._started_at
        if self._footer is not None:
            parts = [f"Done in {total_s:.1f}s"]
            think_s = self.total_thinking_elapsed
            if think_s > 0.05:
                step_tag = f" ({len(self._thinking_steps)} steps)" if len(self._thinking_steps) > 1 else ""
                parts.append(f"thought {think_s:.1f}s{step_tag}")
            if self._tool_count > 0:
                parts.append(f"{self._tool_count} tool{'s' if self._tool_count > 1 else ''}")
            if effort:
                parts.append(f"effort:{effort}")
            self._footer.update(Text("── " + " · ".join(parts) + " ──", style="#5d658a"))
            self._footer.display = True


class SlashHintBar(Static):
    """Interactive `/` command autocomplete menu with Up/Down arrow selection."""

    _MAX_VISIBLE = 6

    def __init__(self) -> None:
        super().__init__("", id="slash-hints")
        self._matches: list[tuple[str, str]] = []
        self._selected_idx: int = 0
        self._last_prefix: str = ""

    @property
    def is_open(self) -> bool:
        return bool(self._matches) and self.has_class("visible")

    @property
    def selected_command(self) -> str | None:
        if not self._matches:
            return None
        idx = max(0, min(self._selected_idx, len(self._matches) - 1))
        return self._matches[idx][0]

    @property
    def top_match(self) -> str | None:
        return self.selected_command

    def close(self) -> None:
        self._matches = []
        self._selected_idx = 0
        self._last_prefix = ""
        self.remove_class("visible")
        self.update("")

    def move_selection(self, delta: int) -> str | None:
        """Move highlighted command index up or down with wrap-around."""
        if not self._matches:
            return None
        self._selected_idx = (self._selected_idx + delta) % len(self._matches)
        self._render_menu()
        return self.selected_command

    def update_query(self, raw_text: str) -> None:
        s = (raw_text or "").lstrip()
        if not s.startswith("/") or "\n" in s or " " in s:
            self.close()
            return

        prefix = s.lower()
        new_matches = [(cmd, desc) for cmd, desc in SLASH_COMMANDS if cmd.startswith(prefix)]
        if not new_matches:
            self.close()
            return

        if prefix != self._last_prefix:
            self._selected_idx = 0
            self._last_prefix = prefix
        else:
            self._selected_idx = max(0, min(self._selected_idx, len(new_matches) - 1))

        self._matches = new_matches
        self._render_menu()
        self.add_class("visible")

    def _render_menu(self) -> None:
        total = len(self._matches)
        if total == 0:
            self.update("")
            return

        # Sliding viewport so all 12 commands are reachable via arrow keys
        if total <= self._MAX_VISIBLE:
            start, end = 0, total
        else:
            half = self._MAX_VISIBLE // 2
            start = max(0, min(self._selected_idx - half, total - self._MAX_VISIBLE))
            end = start + self._MAX_VISIBLE

        t = Text()
        t.append("SLASH COMMANDS ", style="bold #7b61ff")
        t.append(f"({self._selected_idx + 1}/{total} · ↑↓ 选择 · Tab 补全 · Enter 确认)\n", style="#6b7294")
        for idx in range(start, end):
            cmd, desc = self._matches[idx]
            if idx > start:
                t.append("\n")
            is_sel = idx == self._selected_idx
            if is_sel:
                t.append("▸ ", style="bold #ff00aa")
                t.append(f"{cmd:<11}", style="bold #090910 on #00ff88")
                t.append(f" {desc}", style="bold #f0f4ff")
            else:
                t.append("  ", style="#6b7294")
                t.append(f"{cmd:<11}", style="bold #00f0ff")
                t.append(f" {desc}", style="#9ca3c9")

        self.update(t)


class CyberPromptInput(TextArea):
    """Multi-line prompt box: Enter submits, Ctrl+J inserts newline, Up/Down selects /commands or cycles history."""

    class Submitted(Message):
        def __init__(self, value: str) -> None:
            self.value = value
            super().__init__()

    class SlashNavigate(Message):
        def __init__(self, delta: int) -> None:
            self.delta = delta
            super().__init__()

    class SlashAccept(Message):
        def __init__(self, submit: bool = False) -> None:
            self.submit = submit
            super().__init__()

    def __init__(self) -> None:
        super().__init__(
            "",
            theme="css",
            soft_wrap=True,
            show_line_numbers=False,
            tab_behavior="focus",
            id="prompt-input",
        )
        self._history: list[str] = []
        self._history_idx: int = -1
        self._draft_before_history: str = ""

    def _is_slash_menu_open(self) -> bool:
        try:
            return self.app.query_one("#slash-hints", SlashHintBar).is_open
        except Exception:
            return False

    def record_history(self, text: str) -> None:
        cleaned = text.strip()
        if cleaned and (not self._history or self._history[-1] != cleaned):
            self._history.append(cleaned)
        self._history_idx = -1
        self._draft_before_history = ""

    def _adjust_height(self) -> None:
        line_count = max(1, min(6, self.text.count("\n") + 1))
        self.styles.height = line_count

    def _on_key(self, event: events.Key) -> None:
        menu_open = self._is_slash_menu_open()

        # When slash menu is open, Up/Down navigate commands and Tab/Enter accept selection
        if menu_open and event.key == "down":
            event.prevent_default()
            event.stop()
            self.post_message(self.SlashNavigate(1))
            return

        if menu_open and event.key == "up":
            event.prevent_default()
            event.stop()
            self.post_message(self.SlashNavigate(-1))
            return

        if menu_open and event.key == "tab":
            event.prevent_default()
            event.stop()
            self.post_message(self.SlashAccept(submit=False))
            return

        if event.key == "enter":
            event.prevent_default()
            event.stop()
            if menu_open:
                self.post_message(self.SlashAccept(submit=True))
                return
            val = self.text.strip()
            if val:
                self.record_history(val)
                self.load_text("")
                self._adjust_height()
                self.post_message(self.Submitted(val))
            return

        if event.key in ("ctrl+j", "shift+enter"):
            event.prevent_default()
            event.stop()
            self.insert("\n")
            self._adjust_height()
            return

        if event.key == "up" and self._history:
            row, _ = self.cursor_location
            if row == 0:
                event.prevent_default()
                event.stop()
                if self._history_idx == -1:
                    self._draft_before_history = self.text
                    self._history_idx = len(self._history) - 1
                elif self._history_idx > 0:
                    self._history_idx -= 1
                self.load_text(self._history[self._history_idx])
                self._adjust_height()
                return

        if event.key == "down" and self._history_idx != -1:
            row, _ = self.cursor_location
            last_row = max(0, self.text.count("\n"))
            if row >= last_row:
                event.prevent_default()
                event.stop()
                if self._history_idx < len(self._history) - 1:
                    self._history_idx += 1
                    self.load_text(self._history[self._history_idx])
                else:
                    self._history_idx = -1
                    self.load_text(self._draft_before_history)
                self._adjust_height()
                return

        super()._on_key(event)
        self.call_after_refresh(self._adjust_height)


class GeekStatusBar(Static):
    """Single-line bottom cyber telemetry HUD."""

    def __init__(
        self,
        model: str,
        session_id: str,
        effort: str = "low",
        permission_mode: str = "readonly",
    ) -> None:
        super().__init__("", id="geek-hud")
        self._model = model
        self._session_id = session_id
        self._effort = effort
        self._permission_mode = permission_mode
        self._ctx_pct = 0.0
        self._ctx_used = 0
        self._ctx_max = 131072
        self._threshold_pct = 92
        self._streaming = False

    def on_mount(self) -> None:
        self._redraw()

    def update_hud(
        self,
        *,
        session_id: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        ctx_usage: dict[str, Any] | None = None,
        streaming: bool | None = None,
    ) -> None:
        if session_id is not None:
            self._session_id = session_id
        if effort is not None:
            self._effort = effort
        if permission_mode is not None:
            self._permission_mode = permission_mode
        if ctx_usage is not None:
            self._ctx_pct = float(ctx_usage.get("percent", 0.0))
            self._ctx_used = int(ctx_usage.get("used_tokens", 0))
            self._ctx_max = int(ctx_usage.get("max_tokens", 131072))
            self._threshold_pct = int(round(float(ctx_usage.get("threshold_percent", 92))))
        if streaming is not None:
            self._streaming = streaming
        self._redraw()

    def _redraw(self) -> None:
        eff_label, eff_color = EFFORT_STYLES.get(self._effort, ("LOW", "#00ff88"))
        perm_meta = PERMISSION_META_BY_KEY.get(self._permission_mode)
        perm_short = perm_meta.short if perm_meta else self._permission_mode.upper()
        perm_color = perm_meta.color if perm_meta else "#00ff88"
        filled = max(0, min(8, int(round((self._ctx_pct / 100.0) * 8))))
        bar = "█" * filled + "░" * (8 - filled)
        bar_color = "#ff3366" if self._ctx_pct >= 90 else ("#f59e0b" if self._ctx_pct >= 75 else "#00ff88")

        t = Text()
        t.append("⚡ ", style="bold #f3e600")
        t.append(self._model, style="bold #00f0ff")
        t.append(" │ ", style="#2b2b4a")
        t.append("◈ ", style="#6b7294")
        t.append(eff_label, style=Style(color=eff_color, bold=True))
        t.append(" │ ", style="#2b2b4a")
        t.append("🛡 ", style="#6b7294")
        t.append(perm_short, style=Style(color=perm_color, bold=True))
        t.append(" │ ", style="#2b2b4a")
        t.append("CTX ", style="#6b7294")
        t.append(f"{self._ctx_pct:.1f}% ", style=Style(color=bar_color, bold=True))
        t.append(f"[{bar}]", style=bar_color)
        t.append(f"/{self._threshold_pct}%", style="#6b7294")
        t.append(" │ ", style="#2b2b4a")
        t.append(f"⌘ {self._session_id[:8]}", style="#c084fc")
        t.append(" │ ", style="#2b2b4a")
        if self._streaming:
            t.append("STREAMING · Esc 中断", style="bold #ff00aa")
        else:
            t.append("^T effort · ^P perm · ^S sessions · ^Q quit", style="#5d658a")
        self.update(t)
