"""Lifecycle Hooks dashboard & live toggle/reload modal (/hooks)."""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

from app.hooks.manager import ALL_HOOK_EVENTS


class HooksManagerModal(ModalScreen[bool | None]):
    """Interactive `/hooks` viewer with live ON/OFF toggle (`T`) and hot-reload (`R`)."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False, priority=True),
        Binding("ctrl+c", "close", "Close", show=False, priority=True),
        Binding("enter", "close", "Close", show=False, priority=True),
        Binding("t", "toggle_enabled", "Toggle", show=False, priority=True),
        Binding("space", "toggle_enabled", "Toggle", show=False, priority=True),
        Binding("r", "reload_hooks", "Reload", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    HooksManagerModal {
        align: center middle;
        background: rgba(6, 6, 14, 0.74);
    }

    #hooks-dialog {
        width: 80;
        max-width: 94%;
        height: auto;
        max-height: 88%;
        background: #101020;
        border: round #7b61ff;
        padding: 1 2;
        border-title-color: #00f0ff;
        border-title-style: bold;
    }

    #hooks-scroll {
        height: auto;
        max-height: 22;
        margin: 0 0 1 0;
        padding: 1 2;
        background: #0b0d1a;
        border: solid #242442;
    }

    #hooks-status {
        margin-bottom: 1;
    }

    #hooks-footer {
        height: 1;
        content-align: center middle;
    }
    """

    def __init__(self, hook_manager: Any, settings_store: Any = None) -> None:
        super().__init__()
        self._hooks = hook_manager
        self._store = settings_store
        self._changed = False
        self._notice = ""

    def _render_body(self) -> Text:
        summary = self._hooks.summary()
        grouped = self._hooks.list_hooks()
        enabled = bool(summary.get("enabled", True))
        total = int(summary.get("total", 0))

        t = Text()
        t.append("Bus Status: ", style="#9ca3c9")
        t.append("ENABLED" if enabled else "DISABLED", style="bold #00ff88" if enabled else "bold #ff3366")
        t.append(f"   ·   Total Hooks: {total}", style="#00f0ff")
        if self._store is not None:
            t.append(f"\nConfig: {self._store.path}", style="#7c84a8")
        if self._notice:
            t.append(f"\n⚡ {self._notice}", style="bold #f3e600")

        for ev in ALL_HOOK_EVENTS:
            items = grouped.get(ev) or []
            t.append(f"\n\n▸ {ev} ", style="bold #00f0ff")
            t.append(f"({len(items)})", style="#9ca3c9")
            if not items:
                t.append("\n   (none configured)", style="#5a6080")
                continue
            for item in items:
                matcher = str(item.get("matcher") or "*")
                cmd = str(item.get("command") or "")
                mode = str(item.get("mode") or "json")
                timeout = item.get("timeout", 5.0)
                t.append(f"\n   • [{matcher}] ", style="bold #ff9e2c")
                t.append(f"({mode}, {timeout:g}s) ", style="#7c84a8")
                t.append(cmd[:90] + ("..." if len(cmd) > 90 else ""), style="#e6e8ff")

        return t

    def compose(self) -> ComposeResult:
        dialog = Vertical(id="hooks-dialog")
        dialog.border_title = "⚡ LIFECYCLE HOOKS  (PreToolUse / PostToolUse / SessionStart / UserPromptSubmit / Stop)"
        with dialog:
            with VerticalScroll(id="hooks-scroll"):
                yield Static(self._render_body(), id="hooks-body")
            footer = Text()
            footer.append("T / Space", style="bold #00ff88")
            footer.append(" 开关总闸  ·  ", style="#7c84a8")
            footer.append("R", style="bold #f3e600")
            footer.append(" 热重载 settings.json  ·  ", style="#7c84a8")
            footer.append("Enter / Esc", style="bold #00f0ff")
            footer.append(" 关闭", style="#7c84a8")
            yield Static(footer, id="hooks-footer")

    def _refresh_body(self) -> None:
        self.query_one("#hooks-body", Static).update(self._render_body())

    async def action_toggle_enabled(self) -> None:
        new_state = not bool(self._hooks.enabled)
        self._hooks.set_enabled(new_state)
        self._changed = True
        if self._store is not None:
            try:
                await self._store.set_dot("tools.hooksEnabled", new_state)
            except Exception:
                pass
        self._notice = f"Hooks bus {'ENABLED' if new_state else 'DISABLED'} (saved)"
        self._refresh_body()

    def action_reload_hooks(self) -> None:
        counts = self._hooks.reload_from_settings_store(self._store)
        self._changed = True
        total = sum(counts.values())
        self._notice = f"Hot-reloaded {total} hook(s) from settings.json"
        self._refresh_body()

    def action_close(self) -> None:
        self.dismiss(self._changed)
