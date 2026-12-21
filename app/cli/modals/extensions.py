"""Interactive list & management modals for `/skills` and `/mcp`."""

from __future__ import annotations

import shlex
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from app.mcp.manager import MCPManager
from app.skills.manager import SkillInfo, SkillManager


# ── Skills Manager Modal (/skills) ───────────────────────────────


class _SkillRow(Static):
    def __init__(self, idx: int, skill: SkillInfo, selected: bool) -> None:
        super().__init__("", classes="ext-row")
        self.row_index = idx
        self._skill = skill
        self.render_row(selected)

    def render_row(self, selected: bool) -> None:
        s = self._skill
        t = Text()
        if selected:
            t.append("▸ ", style="bold #ff00aa")
        else:
            t.append("  ", style="#6b7294")

        if s.enabled:
            t.append("[● ON ] ", style="bold #00ff88")
        else:
            t.append("[○ OFF] ", style="bold #6b7294")

        t.append(s.name, style="bold #090910 on #00f0ff" if selected else "bold #e6e8ff")
        desc = (s.description or "").strip()
        if len(desc) > 54:
            desc = desc[:53] + "…"
        if desc:
            t.append(f"  —  {desc}", style="#9ca3c9" if not selected else "#d4dcff")

        self.set_class(selected, "selected")
        self.update(t)

    def on_click(self) -> None:
        screen = self.screen
        if isinstance(screen, SkillsManagerModal):
            screen.select_index(self.row_index)


class SkillsManagerModal(ModalScreen[bool]):
    """Interactive `/skills` manager: browse, preview SKILL.md, toggle ON/OFF, install, remove."""

    BINDINGS = [
        Binding("escape", "dismiss_or_close_input", "Close", show=False, priority=True),
        Binding("ctrl+c", "close_modal", "Close", show=False, priority=True),
        Binding("up", "move_up", "Up", show=False),
        Binding("k", "move_up", "Up", show=False),
        Binding("down", "move_down", "Down", show=False),
        Binding("j", "move_down", "Down", show=False),
        Binding("space", "toggle_selected", "Toggle", show=False),
        Binding("enter", "toggle_selected", "Toggle", show=False),
        Binding("a", "open_install", "Install", show=False),
        Binding("d", "delete_selected", "Remove", show=False),
    ]

    DEFAULT_CSS = """
    SkillsManagerModal {
        align: center middle;
        background: rgba(6, 6, 14, 0.76);
    }

    #skills-dialog {
        width: 84;
        max-width: 94%;
        height: 82%;
        max-height: 32;
        background: #101020;
        border: round #7b61ff;
        padding: 1 2;
        border-title-color: #c084fc;
        border-title-style: bold;
    }

    #skills-list {
        height: 1fr;
        background: #0b0b16;
        border: solid #242442;
        padding: 1 1;
        margin-bottom: 1;
    }

    .ext-row {
        height: auto;
        padding: 0 1;
        margin-bottom: 1;
    }

    .ext-row.selected {
        background: #171734;
        border-left: thick #ff00aa;
    }

    #skills-preview {
        height: 8;
        background: #0b1120;
        border-left: thick #7b61ff;
        padding: 0 2;
        margin-bottom: 1;
        overflow-y: auto;
    }

    #skills-install-box {
        height: auto;
        margin-bottom: 1;
        display: none;
    }

    #skills-install-box.visible {
        display: block;
    }

    #skills-install-input {
        background: #0a0a14;
        border: round #00ff88;
        color: #f0f4ff;
    }

    #skills-status {
        height: 1;
        color: #00f0ff;
        margin-bottom: 0;
    }

    #skills-footer {
        height: 1;
        content-align: center middle;
    }
    """

    def __init__(self, skill_manager: SkillManager) -> None:
        super().__init__()
        self._manager = skill_manager
        self._skills: list[SkillInfo] = []
        self._selected_idx = 0
        self._changed = False

    @property
    def selected_skill(self) -> SkillInfo | None:
        if not self._skills:
            return None
        return self._skills[max(0, min(self._selected_idx, len(self._skills) - 1))]

    def compose(self) -> ComposeResult:
        dialog = Vertical(id="skills-dialog")
        dialog.border_title = "⚡ SKILLS MANAGER  (SKILL.md)"
        with dialog:
            yield VerticalScroll(id="skills-list")
            yield Static("", id="skills-preview")
            with Vertical(id="skills-install-box"):
                yield Input(
                    placeholder="输入本地技能目录 / SKILL.md 路径 / GitHub owner/repo 或 URL 后按 Enter 安装...",
                    id="skills-install-input",
                )
            yield Static("", id="skills-status")
            yield Static(self._render_footer(), id="skills-footer")

    @staticmethod
    def _render_footer() -> Text:
        t = Text()
        hints = [
            ("↑/↓", "选择"),
            ("Space/Enter", "启停 ON/OFF"),
            ("A", "安装 Skill"),
            ("D", "卸载"),
            ("Esc", "关闭"),
        ]
        for i, (k, label) in enumerate(hints):
            if i > 0:
                t.append("  ·  ", style="#2b2b4a")
            t.append(k, style="bold #c084fc")
            t.append(f" {label}", style="#7c84a8")
        return t

    async def on_mount(self) -> None:
        await self._reload_list()

    async def _reload_list(self) -> None:
        self._skills = self._manager.list_skills()
        self._selected_idx = max(0, min(self._selected_idx, max(0, len(self._skills) - 1)))

        dialog = self.query_one("#skills-dialog", Vertical)
        enabled_cnt = sum(1 for s in self._skills if s.enabled)
        dialog.border_title = f"⚡ SKILLS MANAGER  ({enabled_cnt}/{len(self._skills)} enabled)"

        container = self.query_one("#skills-list", VerticalScroll)
        await container.remove_children()

        if not self._skills:
            await container.mount(
                Static(
                    Text(
                        "  尚未安装任何 Skill。\n  按 A 打开安装栏，可粘贴本机目录（如 ~/.agents/skills/<name>）或 GitHub URL。",
                        style="#7c84a8",
                    )
                )
            )
            self.query_one("#skills-preview", Static).update(
                Text("// 暂无 Skill 可预览", style="#6b7294")
            )
            return

        for idx, sk in enumerate(self._skills):
            await container.mount(_SkillRow(idx, sk, selected=(idx == self._selected_idx)))
        self._refresh_preview()

    def select_index(self, idx: int) -> None:
        if not self._skills:
            return
        self._selected_idx = idx % len(self._skills)
        for row in self.query(_SkillRow):
            row.render_row(row.row_index == self._selected_idx)
            if row.row_index == self._selected_idx:
                row.scroll_visible(animate=False)
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        preview = self.query_one("#skills-preview", Static)
        sk = self.selected_skill
        if sk is None:
            preview.update(Text("// 无选中 Skill", style="#6b7294"))
            return
        _, body = self._manager.load_skill_content(sk.name, allow_disabled=True)
        snippet = body.strip()[:420]
        if len(body.strip()) > 420:
            snippet += "\n..."
        t = Text()
        t.append(f"SKILL {sk.name}", style="bold #c084fc")
        t.append(f"  ·  source: {sk.source}\n", style="#6b7294")
        t.append(snippet or "(empty SKILL.md)", style="#b8c2e8")
        preview.update(t)

    def _set_status(self, msg: str, color: str = "#00ff88") -> None:
        self.query_one("#skills-status", Static).update(Text(msg, style=color))

    def action_move_up(self) -> None:
        if isinstance(self.focused, Input):
            return
        self.select_index(self._selected_idx - 1)

    def action_move_down(self) -> None:
        if isinstance(self.focused, Input):
            return
        self.select_index(self._selected_idx + 1)

    async def action_toggle_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        sk = self.selected_skill
        if sk is None:
            return
        updated = await self._manager.set_enabled(sk.name, enabled=not sk.enabled)
        self._changed = True
        self._set_status(f"Skill '{updated.name}' -> {'ON' if updated.enabled else 'OFF'}")
        await self._reload_list()

    def action_open_install(self) -> None:
        if isinstance(self.focused, Input):
            return
        box = self.query_one("#skills-install-box", Vertical)
        box.add_class("visible")
        inp = self.query_one("#skills-install-input", Input)
        inp.value = ""
        inp.focus()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "skills-install-input":
            return
        source = event.value.strip()
        box = self.query_one("#skills-install-box", Vertical)
        if not source:
            box.remove_class("visible")
            self.set_focus(None)
            return

        self._set_status(f"Installing skill from {source} ...", "#00f0ff")
        try:
            info = await self._manager.install_skill(source)
            self._changed = True
            self._set_status(f"✓ Installed skill '{info.name}'", "#00ff88")
            box.remove_class("visible")
            self.set_focus(None)
            await self._reload_list()
        except Exception as e:
            self._set_status(f"✗ Install failed: {e}", "#ff3366")

    async def action_delete_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        sk = self.selected_skill
        if sk is None:
            return
        removed = await self._manager.remove_skill(sk.name)
        if removed:
            self._changed = True
            self._set_status(f"Removed skill '{sk.name}'", "#f3e600")
            await self._reload_list()

    def action_dismiss_or_close_input(self) -> None:
        box = self.query_one("#skills-install-box", Vertical)
        if box.has_class("visible"):
            box.remove_class("visible")
            self.set_focus(None)
            return
        self.dismiss(self._changed)

    def action_close_modal(self) -> None:
        self.dismiss(self._changed)


# ── MCP Manager Modal (/mcp) ─────────────────────────────────────


class _MCPRow(Static):
    def __init__(self, idx: int, info: dict[str, Any], selected: bool) -> None:
        super().__init__("", classes="ext-row")
        self.row_index = idx
        self._info = info
        self.render_row(selected)

    def render_row(self, selected: bool) -> None:
        s = self._info
        status = str(s.get("status", "configured")).lower()
        t = Text()
        t.append("▸ " if selected else "  ", style="bold #ff00aa" if selected else "#6b7294")

        if status == "connected":
            t.append("[● OK   ] ", style="bold #00ff88")
        elif status == "error":
            t.append("[● ERR  ] ", style="bold #ff3366")
        else:
            t.append(f"[○ {status[:4].upper():<4}] ", style="bold #6b7294")

        t.append(str(s["name"]), style="bold #090910 on #f3e600" if selected else "bold #e6e8ff")
        t.append(f"  ({s.get('transport', 'stdio')}, {s.get('tool_count', 0)} tools)", style="#8be9fd")
        self.set_class(selected, "selected")
        self.update(t)

    def on_click(self) -> None:
        screen = self.screen
        if isinstance(screen, MCPManagerModal):
            screen.select_index(self.row_index)


class MCPManagerModal(ModalScreen[bool]):
    """Interactive `/mcp` server & bridged tools management modal."""

    BINDINGS = [
        Binding("escape", "dismiss_or_close_input", "Close", show=False, priority=True),
        Binding("ctrl+c", "close_modal", "Close", show=False, priority=True),
        Binding("up", "move_up", "Up", show=False),
        Binding("k", "move_up", "Up", show=False),
        Binding("down", "move_down", "Down", show=False),
        Binding("j", "move_down", "Down", show=False),
        Binding("space", "toggle_selected", "Toggle", show=False),
        Binding("enter", "toggle_selected", "Toggle", show=False),
        Binding("a", "open_add", "Add", show=False),
        Binding("r", "reload_selected", "Reload", show=False),
        Binding("d", "delete_selected", "Remove", show=False),
    ]

    DEFAULT_CSS = """
    MCPManagerModal {
        align: center middle;
        background: rgba(6, 6, 14, 0.76);
    }

    #mcp-dialog {
        width: 84;
        max-width: 94%;
        height: 82%;
        max-height: 32;
        background: #101020;
        border: round #f3e600;
        padding: 1 2;
        border-title-color: #f3e600;
        border-title-style: bold;
    }

    #mcp-list {
        height: 1fr;
        background: #0b0b16;
        border: solid #242442;
        padding: 1 1;
        margin-bottom: 1;
    }

    .ext-row {
        height: auto;
        padding: 0 1;
        margin-bottom: 1;
    }

    .ext-row.selected {
        background: #171734;
        border-left: thick #ff00aa;
    }

    #mcp-detail {
        height: 7;
        background: #0b1120;
        border-left: thick #f3e600;
        padding: 0 2;
        margin-bottom: 1;
        overflow-y: auto;
    }

    #mcp-add-box {
        height: auto;
        margin-bottom: 1;
        display: none;
    }

    #mcp-add-box.visible {
        display: block;
    }

    #mcp-add-input {
        background: #0a0a14;
        border: round #00ff88;
        color: #f0f4ff;
    }

    #mcp-status {
        height: 1;
        color: #00f0ff;
    }

    #mcp-footer {
        height: 1;
        content-align: center middle;
    }
    """

    def __init__(self, mcp_manager: MCPManager) -> None:
        super().__init__()
        self._manager = mcp_manager
        self._servers: list[dict[str, Any]] = []
        self._selected_idx = 0
        self._changed = False

    @property
    def selected_server(self) -> dict[str, Any] | None:
        if not self._servers:
            return None
        return self._servers[max(0, min(self._selected_idx, len(self._servers) - 1))]

    def compose(self) -> ComposeResult:
        dialog = Vertical(id="mcp-dialog")
        dialog.border_title = "⚙ MCP SERVERS"
        with dialog:
            yield VerticalScroll(id="mcp-list")
            yield Static("", id="mcp-detail")
            with Vertical(id="mcp-add-box"):
                yield Input(
                    placeholder="格式: <name> -- <cmd args...> 或 <name> --url <http_url> [--transport sse|http]",
                    id="mcp-add-input",
                )
            yield Static("", id="mcp-status")
            yield Static(self._render_footer(), id="mcp-footer")

    @staticmethod
    def _render_footer() -> Text:
        t = Text()
        hints = [
            ("↑/↓", "选择"),
            ("Space", "启停 ON/OFF"),
            ("A", "安装"),
            ("R", "重连"),
            ("D", "卸载"),
            ("Esc", "关闭"),
        ]
        for i, (k, label) in enumerate(hints):
            if i > 0:
                t.append("  ·  ", style="#2b2b4a")
            t.append(k, style="bold #f3e600")
            t.append(f" {label}", style="#7c84a8")
        return t

    async def on_mount(self) -> None:
        await self._reload_list()

    async def _reload_list(self) -> None:
        servers_map = self._manager.list_servers()
        self._servers = list(servers_map.values())
        self._selected_idx = max(0, min(self._selected_idx, max(0, len(self._servers) - 1)))

        connected = sum(1 for s in self._servers if s.get("status") == "connected")
        dialog = self.query_one("#mcp-dialog", Vertical)
        dialog.border_title = f"⚙ MCP SERVERS  ({connected}/{len(self._servers)} connected)"

        container = self.query_one("#mcp-list", VerticalScroll)
        await container.remove_children()

        if not self._servers:
            await container.mount(
                Static(
                    Text(
                        "  尚未安装任何 MCP 服务器。\n  按 A 安装，例如: memory -- npx -y @modelcontextprotocol/server-memory",
                        style="#7c84a8",
                    )
                )
            )
            self.query_one("#mcp-detail", Static).update(Text("// 暂无 MCP 详情", style="#6b7294"))
            return

        for idx, info in enumerate(self._servers):
            await container.mount(_MCPRow(idx, info, selected=(idx == self._selected_idx)))
        self._refresh_detail()

    def select_index(self, idx: int) -> None:
        if not self._servers:
            return
        self._selected_idx = idx % len(self._servers)
        for row in self.query(_MCPRow):
            row.render_row(row.row_index == self._selected_idx)
            if row.row_index == self._selected_idx:
                row.scroll_visible(animate=False)
        self._refresh_detail()

    def _refresh_detail(self) -> None:
        detail = self.query_one("#mcp-detail", Static)
        srv = self.selected_server
        if srv is None:
            detail.update(Text("// 无选中服务器", style="#6b7294"))
            return

        ep = (
            f"{srv.get('command', '')} {' '.join(srv.get('args') or [])}".strip()
            if srv.get("transport") == "stdio"
            else str(srv.get("url", ""))
        )
        t = Text()
        t.append(f"SERVER {srv['name']}", style="bold #f3e600")
        t.append(f"  ·  {srv.get('transport')}  ·  {ep}\n", style="#8be9fd")
        tools = srv.get("tools") or []
        if tools:
            t.append(f"Tools ({len(tools)}): ", style="bold #00ff88")
            t.append(", ".join(tools[:12]), style="#d4dcff")
            if len(tools) > 12:
                t.append(f" (+{len(tools) - 12} more)", style="#6b7294")
        else:
            t.append("Tools: (none registered)", style="#6b7294")
        if srv.get("error"):
            t.append(f"\nERR: {srv['error']}", style="bold #ff3366")
        detail.update(t)

    def _set_status(self, msg: str, color: str = "#00ff88") -> None:
        self.query_one("#mcp-status", Static).update(Text(msg, style=color))

    def action_move_up(self) -> None:
        if isinstance(self.focused, Input):
            return
        self.select_index(self._selected_idx - 1)

    def action_move_down(self) -> None:
        if isinstance(self.focused, Input):
            return
        self.select_index(self._selected_idx + 1)

    def action_open_add(self) -> None:
        if isinstance(self.focused, Input):
            return
        box = self.query_one("#mcp-add-box", Vertical)
        box.add_class("visible")
        inp = self.query_one("#mcp-add-input", Input)
        inp.value = ""
        inp.focus()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "mcp-add-input":
            return
        raw = event.value.strip()
        box = self.query_one("#mcp-add-box", Vertical)
        if not raw:
            box.remove_class("visible")
            self.set_focus(None)
            return

        try:
            tokens = shlex.split(raw, posix=True)
            if len(tokens) < 2:
                raise ValueError("需要格式: <name> -- <cmd args...> 或 <name> --url <url>")
            name = tokens[0]
            rest = tokens[1:]
            self._set_status(f"Connecting MCP '{name}' ...", "#00f0ff")
            if "--url" in rest:
                u_idx = rest.index("--url")
                url = rest[u_idx + 1]
                transport = "streamable_http"
                if "--transport" in rest:
                    t_idx = rest.index("--transport")
                    transport = rest[t_idx + 1]
                info = await self._manager.add_server(name=name, transport=transport, url=url, connect=True)
            else:
                if rest and rest[0] == "--":
                    rest = rest[1:]
                if not rest:
                    raise ValueError("缺少启动命令")
                info = await self._manager.add_server(
                    name=name, transport="stdio", command=rest[0], args=rest[1:], connect=True,
                )
            self._changed = True
            if info.get("status") == "connected":
                self._set_status(f"✓ Connected '{info['name']}' ({info['tool_count']} tools)", "#00ff88")
            else:
                self._set_status(f"Saved '{info['name']}', connect failed: {info.get('error')}", "#ff3366")
            box.remove_class("visible")
            self.set_focus(None)
            await self._reload_list()
        except Exception as e:
            self._set_status(f"✗ Add failed: {e}", "#ff3366")

    async def action_toggle_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        srv = self.selected_server
        if srv is None:
            return
        target_enabled = not bool(srv.get("enabled", True))
        self._set_status(
            f"{'Connecting' if target_enabled else 'Disabling'} MCP '{srv['name']}' ...",
            "#00f0ff",
        )
        info = await self._manager.set_enabled(srv["name"], enabled=target_enabled)
        self._changed = True
        if info.get("status") == "connected":
            self._set_status(f"✓ '{info['name']}' ON ({info['tool_count']} tools)", "#00ff88")
        elif info.get("status") == "disabled":
            self._set_status(f"○ '{info['name']}' OFF (tools unloaded)", "#f3e600")
        else:
            self._set_status(f"✗ '{info['name']}' err: {info.get('error')}", "#ff3366")
        await self._reload_list()

    async def action_reload_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        srv = self.selected_server
        target = srv["name"] if srv else None
        self._set_status(f"Reloading MCP {target or 'all'} ...", "#00f0ff")
        await self._manager.reload(name=target)
        self._changed = True
        self._set_status("✓ Reload complete", "#00ff88")
        await self._reload_list()

    async def action_delete_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        srv = self.selected_server
        if srv is None:
            return
        removed = await self._manager.remove_server(srv["name"])
        if removed:
            self._changed = True
            self._set_status(f"Removed MCP '{srv['name']}'", "#f3e600")
            await self._reload_list()

    def action_dismiss_or_close_input(self) -> None:
        box = self.query_one("#mcp-add-box", Vertical)
        if box.has_class("visible"):
            box.remove_class("visible")
            self.set_focus(None)
            return
        self.dismiss(self._changed)

    def action_close_modal(self) -> None:
        self.dismiss(self._changed)
