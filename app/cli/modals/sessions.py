"""Interactive session picker (/resume, /sessions) and rename (/rename) modals."""

from __future__ import annotations

from typing import Any

from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Static


class _SessionRow(Static):
    """Clickable session entry inside SessionPickerModal."""

    def __init__(self, idx: int, session: dict[str, Any], is_current: bool, is_selected: bool) -> None:
        super().__init__("", classes="session-row")
        self.row_index = idx
        self._session = session
        self._is_current = is_current
        self._is_selected = is_selected
        self.render_row(is_selected)

    def render_row(self, selected: bool) -> None:
        self._is_selected = selected
        s = self._session
        title = (s.get("title") or "(untitled session)").strip()
        if len(title) > 46:
            title = title[:45] + "…"
        short_id = str(s.get("id", ""))[:8]
        msgs = int(s.get("message_count") or 0)
        ts = str(s.get("updated_at") or "")[:16].replace("T", " ")
        compacted = bool(s.get("summary"))

        t = Text()
        if selected:
            t.append("▸ ", style="bold #ff00aa")
            t.append(title, style="bold #090910 on #00ff88")
        else:
            t.append("  ", style="#6b7294")
            t.append(title, style="#e6e8ff")

        if self._is_current:
            t.append(" [CURRENT]", style="bold #00f0ff")
        if compacted:
            t.append(" [COMPACTED]", style="bold #f3e600")
        t.append("\n")
        t.append(f"  {short_id}  ·  {msgs} msgs  ·  {ts}", style="#7c84a8" if not selected else "#8be9fd")

        self.set_class(selected, "selected")
        self.update(t)

    def on_click(self) -> None:
        screen = self.screen
        if isinstance(screen, SessionPickerModal):
            screen.select_and_maybe_open(self.row_index)


class SessionPickerModal(ModalScreen[dict[str, Any] | None]):
    """Claude-Code-style `/resume` modal: search, browse, preview history, and resume."""

    BINDINGS = [
        Binding("escape", "cancel", "Close", show=False, priority=True),
        Binding("ctrl+c", "cancel", "Close", show=False, priority=True),
        Binding("up", "move_up", "Up", show=False, priority=True),
        Binding("down", "move_down", "Down", show=False, priority=True),
        Binding("enter", "confirm", "Resume", show=False, priority=True),
        Binding("ctrl+n", "new_session", "New", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    SessionPickerModal {
        align: center middle;
        background: rgba(6, 6, 14, 0.76);
    }

    #session-dialog {
        width: 84;
        max-width: 94%;
        height: 82%;
        max-height: 32;
        background: #101020;
        border: round #00f0ff;
        padding: 1 2;
        border-title-color: #00f0ff;
        border-title-style: bold;
    }

    #session-search {
        margin-bottom: 1;
        background: #0a0a14;
        border: round #2b2b4a;
        color: #f0f4ff;
    }

    #session-search:focus {
        border: round #00ff88;
    }

    #session-list {
        height: 1fr;
        background: #0b0b16;
        border: solid #242442;
        padding: 0 1;
        margin-bottom: 1;
    }

    .session-row {
        height: auto;
        padding: 0 1;
        margin-bottom: 1;
    }

    .session-row.selected {
        background: #171734;
        border-left: thick #ff00aa;
    }

    #session-preview {
        height: 7;
        background: #0b1120;
        border-left: thick #00f0ff;
        padding: 0 2;
        margin-bottom: 1;
        color: #b8c2e8;
        overflow-y: auto;
    }

    #session-footer {
        height: 1;
        width: 100%;
        content-align: center middle;
    }
    """

    def __init__(
        self,
        sessions: list[dict[str, Any]],
        current_conv_id: str,
        sqlite_store: Any = None,
    ) -> None:
        super().__init__()
        self._all_sessions = list(sessions)
        self._filtered: list[dict[str, Any]] = list(sessions)
        self._current_conv_id = current_conv_id
        self._sqlite = sqlite_store
        self._selected_idx = 0
        self._last_clicked_idx: int | None = None

    @property
    def selected_session(self) -> dict[str, Any] | None:
        if not self._filtered:
            return None
        idx = max(0, min(self._selected_idx, len(self._filtered) - 1))
        return self._filtered[idx]

    def compose(self) -> ComposeResult:
        dialog = Vertical(id="session-dialog")
        dialog.border_title = f"⌘ RESUME SESSION  ({len(self._all_sessions)} saved)"
        with dialog:
            yield Input(
                placeholder="输入关键词按标题或 ID 实时过滤，↑↓ 选择，Enter 恢复...",
                id="session-search",
            )
            yield VerticalScroll(id="session-list")
            yield Static("选择一条会话查看最近记录预览...", id="session-preview")
            yield Static(self._render_footer(), id="session-footer")

    @staticmethod
    def _render_footer() -> Text:
        t = Text()
        hints = [
            ("↑/↓", "选择会话"),
            ("Enter", "恢复并回放"),
            ("Ctrl+N", "新建会话"),
            ("Esc", "关闭"),
        ]
        for i, (k, label) in enumerate(hints):
            if i > 0:
                t.append("  ·  ", style="#2b2b4a")
            t.append(k, style="bold #00f0ff")
            t.append(f" {label}", style="#7c84a8")
        return t

    async def on_mount(self) -> None:
        self.query_one("#session-search", Input).focus()
        await self._rebuild_list()

    async def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "session-search":
            return
        q = event.value.strip().lower()
        if not q:
            self._filtered = list(self._all_sessions)
        else:
            self._filtered = [
                s
                for s in self._all_sessions
                if q in str(s.get("title", "")).lower() or q in str(s.get("id", "")).lower()
            ]
        self._selected_idx = 0
        await self._rebuild_list()

    async def _rebuild_list(self) -> None:
        container = self.query_one("#session-list", VerticalScroll)
        await container.remove_children()

        if not self._filtered:
            await container.mount(
                Static(Text("  没有匹配的历史会话（按 Ctrl+N 开启全新会话）", style="#6b7294"))
            )
            self.query_one("#session-preview", Static).update(
                Text("// 无匹配会话可预览", style="#6b7294")
            )
            return

        for idx, sess in enumerate(self._filtered):
            row = _SessionRow(
                idx=idx,
                session=sess,
                is_current=(sess["id"] == self._current_conv_id),
                is_selected=(idx == self._selected_idx),
            )
            await container.mount(row)

        await self._refresh_preview()

    async def _update_selection(self, new_idx: int) -> None:
        if not self._filtered:
            return
        self._selected_idx = new_idx % len(self._filtered)
        rows = list(self.query(_SessionRow))
        for row in rows:
            row.render_row(row.row_index == self._selected_idx)
            if row.row_index == self._selected_idx:
                row.scroll_visible(animate=False)
        await self._refresh_preview()

    async def _refresh_preview(self) -> None:
        preview = self.query_one("#session-preview", Static)
        sess = self.selected_session
        if sess is None:
            preview.update(Text("// 无会话", style="#6b7294"))
            return

        t = Text()
        t.append("PREVIEW ", style="bold #00f0ff")
        t.append(f"{sess['id'][:8]}", style="bold #00ff88")
        if sess.get("reasoning_effort"):
            t.append(f"  ·  effort:{sess['reasoning_effort']}", style="#ff79c6")
        t.append("\n")

        summary = (sess.get("summary") or "").strip()
        if summary:
            snippet = " ".join(summary.split())[:140]
            t.append("🗜 摘要: ", style="bold #f3e600")
            t.append(snippet + "\n", style="#d4dcff")

        if self._sqlite is not None:
            try:
                rows = await self._sqlite.get_history(sess["id"], limit=50)
                recent = rows[-3:]
                if recent:
                    for r in recent:
                        role = r.get("role", "")
                        role_style = "bold #00ff88" if role == "user" else "bold #ff00aa"
                        content = " ".join(str(r.get("content") or "").split())[:96]
                        t.append(f"  {role}: ", style=role_style)
                        t.append(content + "\n", style="#b8c2e8")
                elif not summary:
                    t.append("  (空会话，暂无消息记录)", style="#6b7294")
            except Exception:
                t.append("  (预览加载失败)", style="#6b7294")
        preview.update(t)

    def select_and_maybe_open(self, idx: int) -> None:
        if self._last_clicked_idx == idx:
            self.action_confirm()
            return
        self._last_clicked_idx = idx
        self.run_worker(self._update_selection(idx))

    async def action_move_up(self) -> None:
        await self._update_selection(self._selected_idx - 1)

    async def action_move_down(self) -> None:
        await self._update_selection(self._selected_idx + 1)

    def action_confirm(self) -> None:
        sess = self.selected_session
        if sess is None:
            self.dismiss(None)
        else:
            self.dismiss({"action": "resume", "conv_id": sess["id"]})

    def action_new_session(self) -> None:
        self.dismiss({"action": "new"})

    def action_cancel(self) -> None:
        self.dismiss(None)
