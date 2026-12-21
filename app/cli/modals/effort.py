"""Interactive cyber modal pickers for MIA TUI (Claude Code / Codex style)."""

from __future__ import annotations

from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Static

from app.cli.theme import RAINBOW_CYBER_STOPS, gradient_text

EFFORT_LEVELS: tuple[dict[str, str], ...] = (
    {
        "key": "off",
        "label": "OFF",
        "color": "#6b7294",
        "headline": "零思考秒答（enable_thinking=false）",
        "desc": "跳过内部思维链直接输出答案，响应最快，适合闲聊、简单翻译与明确指令。",
    },
    {
        "key": "low",
        "label": "LOW",
        "color": "#00ff88",
        "headline": "轻思考快答（推荐日常默认）",
        "desc": "极简推理后迅速回答，兼顾工具调用准确率与本地 18 tok/s 的流畅体验。",
    },
    {
        "key": "high",
        "label": "HIGH",
        "color": "#ff00aa",
        "headline": "深度思考（复杂研发任务）",
        "desc": "展开充分思维链分析方案与边界条件，适合架构设计、调试与多步 ReAct 编排。",
    },
    {
        "key": "xhigh",
        "label": "XHIGH",
        "color": "#f3e600",
        "headline": "极限满血推理（Qwen4 原生最高档）",
        "desc": "释放最大思考深度，适合攻克高难算法、隐蔽并发 Bug 与深度代码审计。",
    },
)


class _EffortPill(Static):
    """Clickable effort tier pill inside EffortPickerModal."""

    def __init__(self, idx: int, label: str) -> None:
        super().__init__(label, classes="effort-pill")
        self.tier_index = idx

    def on_click(self) -> None:
        screen = self.screen
        if isinstance(screen, EffortPickerModal):
            screen.select_index(self.tier_index)


class EffortPickerModal(ModalScreen[str | None]):
    """Centered slider modal for adjusting thinking effort with Left/Right keys."""

    BINDINGS = [
        Binding("left", "step_left", "Left", show=False, priority=True),
        Binding("h", "step_left", "Left", show=False, priority=True),
        Binding("right", "step_right", "Right", show=False, priority=True),
        Binding("l", "step_right", "Right", show=False, priority=True),
        Binding("home", "jump_first", "First", show=False, priority=True),
        Binding("end", "jump_last", "Last", show=False, priority=True),
        Binding("1", "pick_tier(0)", "Off", show=False, priority=True),
        Binding("2", "pick_tier(1)", "Low", show=False, priority=True),
        Binding("3", "pick_tier(2)", "High", show=False, priority=True),
        Binding("4", "pick_tier(3)", "XHigh", show=False, priority=True),
        Binding("enter", "confirm", "Confirm", show=False, priority=True),
        Binding("escape", "cancel", "Cancel", show=False, priority=True),
        Binding("ctrl+c", "cancel", "Cancel", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    EffortPickerModal {
        align: center middle;
        background: rgba(6, 6, 14, 0.72);
    }

    #effort-dialog {
        width: 68;
        max-width: 92%;
        height: auto;
        background: #101020;
        border: round #00f0ff;
        padding: 1 2;
        border-title-color: #00f0ff;
        border-title-style: bold;
    }

    #effort-subtitle {
        height: 1;
        color: #8b92b8;
        margin-bottom: 1;
    }

    #effort-pills-row {
        height: 3;
        width: 100%;
        align: center middle;
        margin: 0 0 1 0;
    }

    .effort-pill {
        width: 1fr;
        height: 3;
        content-align: center middle;
        margin: 0 1;
        border: round #2b2b4a;
        background: #0b0b16;
        color: #7c84a8;
        text-style: bold;
    }

    .effort-pill:hover {
        border: round #00f0ff;
        color: #e6e8ff;
    }

    #effort-slider-track {
        height: 1;
        width: 100%;
        content-align: center middle;
        margin-bottom: 1;
    }

    #effort-desc-card {
        height: auto;
        padding: 1 2;
        background: #0b0d1a;
        border-left: thick #00ff88;
        margin-bottom: 1;
    }

    #effort-footer {
        height: 1;
        width: 100%;
        content-align: center middle;
        color: #6b7294;
    }
    """

    def __init__(self, current_effort: str = "low") -> None:
        super().__init__()
        norm = (current_effort or "low").strip().lower()
        # Map legacy/fallback 'medium' smoothly to 'low'
        if norm == "medium":
            norm = "low"
        self._index = 1
        for i, item in enumerate(EFFORT_LEVELS):
            if item["key"] == norm:
                self._index = i
                break
        self._initial_index = self._index

    @property
    def selected_effort(self) -> str:
        return EFFORT_LEVELS[self._index]["key"]

    def compose(self) -> ComposeResult:
        dialog = Vertical(id="effort-dialog")
        dialog.border_title = "⚡ THINKING EFFORT"
        with dialog:
            yield Static(
                "左右方向键滑动调节模型思考强度（Qwen4 原生 4 档）",
                id="effort-subtitle",
            )
            with Horizontal(id="effort-pills-row"):
                for i, item in enumerate(EFFORT_LEVELS):
                    yield _EffortPill(i, f"{i + 1}. {item['label']}")
            yield Static("", id="effort-slider-track")
            yield Static("", id="effort-desc-card")
            yield Static(self._render_footer(), id="effort-footer")

    def on_mount(self) -> None:
        self._refresh_visuals()

    @staticmethod
    def _render_footer() -> Text:
        t = Text()
        hints = [
            ("←/→", "左右调节"),
            ("1-4", "直达档位"),
            ("Enter", "确认生效"),
            ("Esc", "取消"),
        ]
        for idx, (k, label) in enumerate(hints):
            if idx > 0:
                t.append("  ·  ", style="#2b2b4a")
            t.append(k, style="bold #00f0ff")
            t.append(f" {label}", style="#7c84a8")
        return t

    def select_index(self, idx: int) -> None:
        self._index = max(0, min(len(EFFORT_LEVELS) - 1, idx))
        self._refresh_visuals()

    def _render_slider(self) -> Text:
        """Render a glowing 4-stop horizontal slider bar with moving knob."""
        track_width = 52
        step_positions = [
            int(round(i * (track_width - 1) / (len(EFFORT_LEVELS) - 1)))
            for i in range(len(EFFORT_LEVELS))
        ]
        knob_pos = step_positions[self._index]
        active_color = EFFORT_LEVELS[self._index]["color"]

        t = Text()
        for pos in range(track_width):
            if pos == knob_pos:
                t.append("◉", style=Style(color=active_color, bold=True))
            elif pos < knob_pos:
                # Filled rainbow-tinted bar up to knob
                if pos in step_positions:
                    t.append("●", style=Style(color=active_color, bold=True))
                else:
                    t.append("━", style=Style(color=active_color, bold=True))
            else:
                if pos in step_positions:
                    t.append("○", style="#3e446b")
                else:
                    t.append("─", style="#252842")
        return t

    def _refresh_visuals(self) -> None:
        tier = EFFORT_LEVELS[self._index]
        color = tier["color"]

        # Update dialog border accent to match active tier
        dialog = self.query_one("#effort-dialog", Vertical)
        dialog.styles.border = ("round", color)
        dialog.styles.border_title_color = color

        # Highlight active pill
        for pill in self.query(_EffortPill):
            is_active = pill.tier_index == self._index
            item = EFFORT_LEVELS[pill.tier_index]
            c = item["color"]
            if is_active:
                pill.styles.border = ("heavy", c)
                pill.styles.background = "#171730"
                pill.styles.color = c
                pill.update(Text(f"◈ {item['label']} ◈", style=Style(color=c, bold=True)))
            else:
                pill.styles.border = ("round", "#262844")
                pill.styles.background = "#0b0b16"
                pill.styles.color = "#6b7294"
                marker = " ·" if pill.tier_index == self._initial_index else ""
                pill.update(Text(f"{pill.tier_index + 1}. {item['label']}{marker}", style="#6b7294"))

        # Update slider bar
        self.query_one("#effort-slider-track", Static).update(self._render_slider())

        # Update description card
        desc_card = self.query_one("#effort-desc-card", Static)
        desc_card.styles.border_left = ("thick", color)
        body = Text()
        body.append("◈ ", style=Style(color=color, bold=True))
        body.append_text(gradient_text(tier["label"], RAINBOW_CYBER_STOPS, bold=True))
        body.append(f"  —  {tier['headline']}\n", style=Style(color=color, bold=True))
        body.append(tier["desc"], style="#c4cae8")
        desc_card.update(body)

    def action_step_left(self) -> None:
        self.select_index(self._index - 1)

    def action_step_right(self) -> None:
        self.select_index(self._index + 1)

    def action_jump_first(self) -> None:
        self.select_index(0)

    def action_jump_last(self) -> None:
        self.select_index(len(EFFORT_LEVELS) - 1)

    def action_pick_tier(self, idx: int) -> None:
        self.select_index(idx)

    def action_confirm(self) -> None:
        self.dismiss(self.selected_effort)

    def action_cancel(self) -> None:
        self.dismiss(None)
