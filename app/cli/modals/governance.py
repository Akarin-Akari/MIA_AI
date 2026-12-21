"""Interactive modals for Permission Tiers (/perm), Rules (/rules), and Output Styles (/style)."""

from __future__ import annotations

from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from app.cli.theme import RAINBOW_CYBER_STOPS, gradient_text
from app.rules.manager import RuleInfo, RuleManager
from app.security.permissions import PERMISSION_TIERS
from app.styles.manager import StyleInfo, StyleManager


# ── 1. Permission Tier Slider Modal (/perm) ──────────────────────


class _PermPill(Static):
    def __init__(self, idx: int, label: str) -> None:
        super().__init__(label, classes="perm-pill")
        self.tier_index = idx

    def on_click(self) -> None:
        screen = self.screen
        if isinstance(screen, PermissionPickerModal):
            screen.select_index(self.tier_index)


class PermissionPickerModal(ModalScreen[str | None]):
    """Four-tier sandbox permission slider modal (readonly -> workspace -> audited -> unrestricted)."""

    BINDINGS = [
        Binding("left", "step_left", "Left", show=False, priority=True),
        Binding("h", "step_left", "Left", show=False, priority=True),
        Binding("right", "step_right", "Right", show=False, priority=True),
        Binding("l", "step_right", "Right", show=False, priority=True),
        Binding("1", "pick_tier(0)", "Readonly", show=False, priority=True),
        Binding("2", "pick_tier(1)", "Workspace", show=False, priority=True),
        Binding("3", "pick_tier(2)", "Audited", show=False, priority=True),
        Binding("4", "pick_tier(3)", "Unrestricted", show=False, priority=True),
        Binding("enter", "confirm", "Confirm", show=False, priority=True),
        Binding("escape", "cancel", "Cancel", show=False, priority=True),
        Binding("ctrl+c", "cancel", "Cancel", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    PermissionPickerModal {
        align: center middle;
        background: rgba(6, 6, 14, 0.74);
    }

    #perm-dialog {
        width: 74;
        max-width: 94%;
        height: auto;
        background: #101020;
        border: round #00ff88;
        padding: 1 2;
        border-title-color: #00ff88;
        border-title-style: bold;
    }

    #perm-subtitle {
        height: 1;
        color: #8b92b8;
        margin-bottom: 1;
    }

    #perm-pills-row {
        height: 3;
        width: 100%;
        align: center middle;
        margin-bottom: 1;
    }

    .perm-pill {
        width: 1fr;
        height: 3;
        content-align: center middle;
        margin: 0 1;
        border: round #262844;
        background: #0b0b16;
        color: #7c84a8;
        text-style: bold;
    }

    #perm-slider {
        height: 1;
        width: 100%;
        content-align: center middle;
        margin-bottom: 1;
    }

    #perm-desc {
        height: auto;
        padding: 1 2;
        background: #0b0d1a;
        border-left: thick #00ff88;
        margin-bottom: 1;
    }

    #perm-footer {
        height: 1;
        content-align: center middle;
    }
    """

    def __init__(self, current_mode: str = "readonly") -> None:
        super().__init__()
        self._index = 0
        for i, tier in enumerate(PERMISSION_TIERS):
            if tier.key == current_mode:
                self._index = i
                break
        self._initial_index = self._index

    @property
    def selected_mode(self) -> str:
        return PERMISSION_TIERS[self._index].key

    def compose(self) -> ComposeResult:
        dialog = Vertical(id="perm-dialog")
        dialog.border_title = "🛡 SANDBOX PERMISSION TIER"
        with dialog:
            yield Static("左右滑动调节工具与文件系统权限（即时生效）", id="perm-subtitle")
            with Horizontal(id="perm-pills-row"):
                for i, tier in enumerate(PERMISSION_TIERS):
                    yield _PermPill(i, f"{i + 1}. {tier.short}")
            yield Static("", id="perm-slider")
            yield Static("", id="perm-desc")
            t = Text()
            for idx, (k, label) in enumerate((("←/→", "左右调节"), ("1-4", "直达档位"), ("Enter", "确认生效"), ("Esc", "取消"))):
                if idx > 0:
                    t.append("  ·  ", style="#2b2b4a")
                t.append(k, style="bold #00f0ff")
                t.append(f" {label}", style="#7c84a8")
            yield Static(t, id="perm-footer")

    def on_mount(self) -> None:
        self._refresh_visuals()

    def select_index(self, idx: int) -> None:
        self._index = max(0, min(len(PERMISSION_TIERS) - 1, idx))
        self._refresh_visuals()

    def _render_slider(self) -> Text:
        width = 56
        stops = [int(round(i * (width - 1) / (len(PERMISSION_TIERS) - 1))) for i in range(len(PERMISSION_TIERS))]
        knob = stops[self._index]
        color = PERMISSION_TIERS[self._index].color
        t = Text()
        for pos in range(width):
            if pos == knob:
                t.append("◉", style=Style(color=color, bold=True))
            elif pos < knob:
                t.append("●" if pos in stops else "━", style=Style(color=color, bold=True))
            else:
                t.append("○" if pos in stops else "─", style="#3e446b" if pos in stops else "#252842")
        return t

    def _refresh_visuals(self) -> None:
        tier = PERMISSION_TIERS[self._index]
        color = tier.color

        dialog = self.query_one("#perm-dialog", Vertical)
        dialog.styles.border = ("round", color)
        dialog.styles.border_title_color = color

        for pill in self.query(_PermPill):
            item = PERMISSION_TIERS[pill.tier_index]
            active = pill.tier_index == self._index
            if active:
                pill.styles.border = ("heavy", item.color)
                pill.styles.background = "#171730"
                pill.update(Text(f"◈ {item.label} ◈", style=Style(color=item.color, bold=True)))
            else:
                pill.styles.border = ("round", "#262844")
                pill.styles.background = "#0b0b16"
                dot = " ·" if pill.tier_index == self._initial_index else ""
                pill.update(Text(f"{pill.tier_index + 1}. {item.short}{dot}", style="#6b7294"))

        self.query_one("#perm-slider", Static).update(self._render_slider())

        desc = self.query_one("#perm-desc", Static)
        desc.styles.border_left = ("thick", color)
        body = Text()
        body.append("🛡 ", style=Style(color=color, bold=True))
        body.append_text(gradient_text(tier.label, RAINBOW_CYBER_STOPS, bold=True))
        body.append(f"  —  {tier.headline}\n", style=Style(color=color, bold=True))
        body.append(tier.desc, style="#c4cae8")
        desc.update(body)

    def action_step_left(self) -> None:
        self.select_index(self._index - 1)

    def action_step_right(self) -> None:
        self.select_index(self._index + 1)

    def action_pick_tier(self, idx: int) -> None:
        self.select_index(idx)

    def action_confirm(self) -> None:
        self.dismiss(self.selected_mode)

    def action_cancel(self) -> None:
        self.dismiss(None)


# ── 2. Rules Manager Modal (/rules) ──────────────────────────────


class _RuleRow(Static):
    def __init__(self, idx: int, rule: RuleInfo, selected: bool) -> None:
        super().__init__("", classes="ext-row")
        self.row_index = idx
        self._rule = rule
        self.render_row(selected)

    def render_row(self, selected: bool) -> None:
        r = self._rule
        t = Text()
        t.append("▸ " if selected else "  ", style="bold #ff00aa" if selected else "#6b7294")
        t.append("[● ON ] " if r.enabled else "[○ OFF] ", style="bold #00ff88" if r.enabled else "bold #6b7294")
        t.append(r.name, style="bold #090910 on #00f0ff" if selected else "bold #e6e8ff")
        desc = (r.description or "").strip()
        if len(desc) > 50:
            desc = desc[:49] + "…"
        if desc:
            t.append(f"  —  {desc}", style="#9ca3c9" if not selected else "#d4dcff")
        self.set_class(selected, "selected")
        self.update(t)

    def on_click(self) -> None:
        screen = self.screen
        if isinstance(screen, RulesManagerModal):
            screen.select_index(self.row_index)


class RulesManagerModal(ModalScreen[bool]):
    """Interactive `/rules` modal: browse, preview, toggle ON/OFF, add, and remove rules."""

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
        Binding("d", "delete_selected", "Delete", show=False),
    ]

    DEFAULT_CSS = """
    RulesManagerModal {
        align: center middle;
        background: rgba(6, 6, 14, 0.76);
    }

    #rules-dialog {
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

    #rules-list {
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

    #rules-preview {
        height: 8;
        background: #0b1120;
        border-left: thick #00f0ff;
        padding: 0 2;
        margin-bottom: 1;
        overflow-y: auto;
    }

    #rules-add-box {
        height: auto;
        margin-bottom: 1;
        display: none;
    }

    #rules-add-box.visible {
        display: block;
    }

    #rules-add-input {
        background: #0a0a14;
        border: round #00ff88;
        color: #f0f4ff;
    }

    #rules-status {
        height: 1;
        color: #00ff88;
    }

    #rules-footer {
        height: 1;
        content-align: center middle;
    }
    """

    def __init__(self, rule_manager: RuleManager) -> None:
        super().__init__()
        self._manager = rule_manager
        self._rules: list[RuleInfo] = []
        self._selected_idx = 0
        self._changed = False

    @property
    def selected_rule(self) -> RuleInfo | None:
        if not self._rules:
            return None
        return self._rules[max(0, min(self._selected_idx, len(self._rules) - 1))]

    def compose(self) -> ComposeResult:
        dialog = Vertical(id="rules-dialog")
        dialog.border_title = "📜 RULES MANAGER  (rules/*.md)"
        with dialog:
            yield VerticalScroll(id="rules-list")
            yield Static("", id="rules-preview")
            with Vertical(id="rules-add-box"):
                yield Input(
                    placeholder="格式: <rule-name>: <规则正文内容...> 后按 Enter 新增并启用",
                    id="rules-add-input",
                )
            yield Static("", id="rules-status")
            t = Text()
            for i, (k, label) in enumerate((("↑/↓", "选择"), ("Space/Enter", "启停 ON/OFF"), ("A", "新增规则"), ("D", "删除"), ("Esc", "关闭"))):
                if i > 0:
                    t.append("  ·  ", style="#2b2b4a")
                t.append(k, style="bold #00f0ff")
                t.append(f" {label}", style="#7c84a8")
            yield Static(t, id="rules-footer")

    async def on_mount(self) -> None:
        await self._reload()

    async def _reload(self) -> None:
        self._rules = self._manager.list_rules()
        self._selected_idx = max(0, min(self._selected_idx, max(0, len(self._rules) - 1)))
        enabled_cnt = sum(1 for r in self._rules if r.enabled)
        self.query_one("#rules-dialog", Vertical).border_title = (
            f"📜 RULES MANAGER  ({enabled_cnt}/{len(self._rules)} enabled)"
        )
        container = self.query_one("#rules-list", VerticalScroll)
        await container.remove_children()
        if not self._rules:
            await container.mount(Static(Text("  暂无规则，按 A 新增自定义规则。", style="#7c84a8")))
            self.query_one("#rules-preview", Static).update(Text("// 无规则可预览", style="#6b7294"))
            return
        for idx, rule in enumerate(self._rules):
            await container.mount(_RuleRow(idx, rule, selected=(idx == self._selected_idx)))
        self._refresh_preview()

    def select_index(self, idx: int) -> None:
        if not self._rules:
            return
        self._selected_idx = idx % len(self._rules)
        for row in self.query(_RuleRow):
            row.render_row(row.row_index == self._selected_idx)
            if row.row_index == self._selected_idx:
                row.scroll_visible(animate=False)
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        rule = self.selected_rule
        preview = self.query_one("#rules-preview", Static)
        if rule is None:
            preview.update(Text("// 无选中规则", style="#6b7294"))
            return
        _, body = self._manager.load_rule_body(rule.name)
        t = Text()
        t.append(f"RULE {rule.name}", style="bold #00f0ff")
        t.append(f"  ·  priority={rule.priority}\n", style="#6b7294")
        t.append((body[:440] + ("\n..." if len(body) > 440 else "")) or "(empty)", style="#c4cae8")
        preview.update(t)

    def action_move_up(self) -> None:
        if not isinstance(self.focused, Input):
            self.select_index(self._selected_idx - 1)

    def action_move_down(self) -> None:
        if not isinstance(self.focused, Input):
            self.select_index(self._selected_idx + 1)

    async def action_toggle_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        rule = self.selected_rule
        if rule is None:
            return
        updated = await self._manager.set_enabled(rule.name, enabled=not rule.enabled)
        self._changed = True
        self.query_one("#rules-status", Static).update(
            Text(f"Rule '{updated.name}' -> {'ON' if updated.enabled else 'OFF'}", style="#00ff88")
        )
        await self._reload()

    def action_open_add(self) -> None:
        if isinstance(self.focused, Input):
            return
        self.query_one("#rules-add-box", Vertical).add_class("visible")
        inp = self.query_one("#rules-add-input", Input)
        inp.value = ""
        inp.focus()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "rules-add-input":
            return
        raw = event.value.strip()
        box = self.query_one("#rules-add-box", Vertical)
        if not raw:
            box.remove_class("visible")
            self.set_focus(None)
            return
        if ":" in raw:
            name, content = raw.split(":", 1)
        elif "：" in raw:
            name, content = raw.split("：", 1)
        else:
            parts = raw.split(None, 1)
            name, content = (parts[0], parts[1]) if len(parts) == 2 else ("custom-rule", raw)
        try:
            info = await self._manager.add_rule(name.strip(), content.strip())
            self._changed = True
            self.query_one("#rules-status", Static).update(
                Text(f"✓ Added rule '{info.name}'", style="#00ff88")
            )
            box.remove_class("visible")
            self.set_focus(None)
            await self._reload()
        except Exception as e:
            self.query_one("#rules-status", Static).update(Text(f"✗ {e}", style="#ff3366"))

    async def action_delete_selected(self) -> None:
        if isinstance(self.focused, Input):
            return
        rule = self.selected_rule
        if rule is None:
            return
        if await self._manager.remove_rule(rule.name):
            self._changed = True
            self.query_one("#rules-status", Static).update(
                Text(f"Removed rule '{rule.name}'", style="#f3e600")
            )
            await self._reload()

    def action_dismiss_or_close_input(self) -> None:
        box = self.query_one("#rules-add-box", Vertical)
        if box.has_class("visible"):
            box.remove_class("visible")
            self.set_focus(None)
            return
        self.dismiss(self._changed)

    def action_close_modal(self) -> None:
        self.dismiss(self._changed)


# ── 3. Output Style Picker Modal (/style) ────────────────────────


class _StyleRow(Static):
    def __init__(self, idx: int, style_info: StyleInfo, selected: bool) -> None:
        super().__init__("", classes="ext-row")
        self.row_index = idx
        self._info = style_info
        self.render_row(selected)

    def render_row(self, selected: bool) -> None:
        s = self._info
        t = Text()
        t.append("▸ " if selected else "  ", style="bold #ff00aa" if selected else "#6b7294")
        t.append("● " if s.active else "  ", style="bold #00ff88")
        t.append(f"{s.key}", style="bold #090910 on #ff00aa" if selected else "bold #ff79c6")
        t.append(f" ({s.name})", style="bold #e6e8ff" if selected else "#b8c2e8")
        if s.active:
            t.append(" [ACTIVE]", style="bold #00ff88")
        t.append(f"\n    {s.description}", style="#8b92b8")
        self.set_class(selected, "selected")
        self.update(t)

    def on_click(self) -> None:
        screen = self.screen
        if isinstance(screen, StylePickerModal):
            screen.select_index(self.row_index)


class StylePickerModal(ModalScreen[str | None]):
    """Interactive `/style` output style & persona selector."""

    BINDINGS = [
        Binding("escape", "cancel", "Close", show=False, priority=True),
        Binding("ctrl+c", "cancel", "Close", show=False, priority=True),
        Binding("up", "move_up", "Up", show=False, priority=True),
        Binding("k", "move_up", "Up", show=False, priority=True),
        Binding("down", "move_down", "Down", show=False, priority=True),
        Binding("j", "move_down", "Down", show=False, priority=True),
        Binding("enter", "confirm", "Apply", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    StylePickerModal {
        align: center middle;
        background: rgba(6, 6, 14, 0.76);
    }

    #style-dialog {
        width: 82;
        max-width: 94%;
        height: 80%;
        max-height: 30;
        background: #101020;
        border: round #ff00aa;
        padding: 1 2;
        border-title-color: #ff79c6;
        border-title-style: bold;
    }

    #style-list {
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
        background: #1a122e;
        border-left: thick #ff00aa;
    }

    #style-preview {
        height: 8;
        background: #0b1120;
        border-left: thick #ff00aa;
        padding: 0 2;
        margin-bottom: 1;
        overflow-y: auto;
    }

    #style-footer {
        height: 1;
        content-align: center middle;
    }
    """

    def __init__(self, style_manager: StyleManager) -> None:
        super().__init__()
        self._manager = style_manager
        self._styles = style_manager.list_styles()
        self._selected_idx = 0
        for i, s in enumerate(self._styles):
            if s.active:
                self._selected_idx = i
                break

    @property
    def selected_style(self) -> StyleInfo | None:
        if not self._styles:
            return None
        return self._styles[max(0, min(self._selected_idx, len(self._styles) - 1))]

    def compose(self) -> ComposeResult:
        dialog = Vertical(id="style-dialog")
        dialog.border_title = f"🎭 OUTPUT STYLE  ({len(self._styles)} presets)"
        with dialog:
            yield VerticalScroll(id="style-list")
            yield Static("", id="style-preview")
            t = Text()
            for i, (k, label) in enumerate((("↑/↓", "选择风格"), ("Enter", "热切换生效"), ("Esc", "取消"))):
                if i > 0:
                    t.append("  ·  ", style="#2b2b4a")
                t.append(k, style="bold #ff79c6")
                t.append(f" {label}", style="#7c84a8")
            yield Static(t, id="style-footer")

    async def on_mount(self) -> None:
        container = self.query_one("#style-list", VerticalScroll)
        for idx, s in enumerate(self._styles):
            await container.mount(_StyleRow(idx, s, selected=(idx == self._selected_idx)))
        self._refresh_preview()

    def select_index(self, idx: int) -> None:
        if not self._styles:
            return
        self._selected_idx = idx % len(self._styles)
        for row in self.query(_StyleRow):
            row.render_row(row.row_index == self._selected_idx)
            if row.row_index == self._selected_idx:
                row.scroll_visible(animate=False)
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        info = self.selected_style
        preview = self.query_one("#style-preview", Static)
        if info is None:
            preview.update(Text("// 无可用输出风格", style="#6b7294"))
            return
        _, body = self._manager.load_style_body(info.key)
        t = Text()
        t.append(f"STYLE {info.key} — {info.name}\n", style="bold #ff79c6")
        t.append((body[:440] + ("\n..." if len(body) > 440 else "")) or "(empty)", style="#c4cae8")
        preview.update(t)

    def action_move_up(self) -> None:
        self.select_index(self._selected_idx - 1)

    def action_move_down(self) -> None:
        self.select_index(self._selected_idx + 1)

    def action_confirm(self) -> None:
        info = self.selected_style
        self.dismiss(info.key if info else None)

    def action_cancel(self) -> None:
        self.dismiss(None)
