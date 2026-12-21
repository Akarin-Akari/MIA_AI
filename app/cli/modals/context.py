"""Context window breakdown dashboard modal (/context)."""

from __future__ import annotations

from typing import Any

from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static


def _render_segmented_bar(
    categories: list[dict[str, Any]],
    max_tokens: int,
    threshold: float = 0.92,
    width: int = 58,
) -> Text:
    """Render a multi-colored context bar with an explicit 92% auto-compact marker."""
    safe_max = max(1, int(max_tokens))
    threshold_col = min(width - 1, max(1, int(round(threshold * width))))

    cells: list[tuple[str, str]] = []
    for cat in categories:
        tok = int(cat.get("tokens") or 0)
        if tok <= 0:
            continue
        col_count = max(1, int(round((tok / safe_max) * width)))
        color = str(cat.get("color") or "#00f0ff")
        for _ in range(col_count):
            if len(cells) < width:
                cells.append(("█", color))

    while len(cells) < width:
        cells.append(("░", "#252842"))

    t = Text()
    for idx, (ch, color) in enumerate(cells):
        if idx == threshold_col:
            t.append("┃", style="bold #ff3366")
        else:
            t.append(ch, style=color)
    return t


class ContextModal(ModalScreen[str | None]):
    """Claude-Code-style `/context` visual breakdown dialog."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False, priority=True),
        Binding("ctrl+c", "close", "Close", show=False, priority=True),
        Binding("c", "request_compact", "Compact", show=False, priority=True),
        Binding("enter", "close", "Close", show=False, priority=True),
    ]

    DEFAULT_CSS = """
    ContextModal {
        align: center middle;
        background: rgba(6, 6, 14, 0.74);
    }

    #ctx-dialog {
        width: 78;
        max-width: 94%;
        height: auto;
        max-height: 90%;
        background: #101020;
        border: round #00f0ff;
        padding: 1 2;
        border-title-color: #00f0ff;
        border-title-style: bold;
    }

    #ctx-scroll {
        height: auto;
        max-height: 24;
    }

    #ctx-bar {
        margin: 0 0 1 0;
        padding: 1 2;
        background: #0b0d1a;
        border: solid #242442;
    }

    #ctx-breakdown {
        padding: 1 2;
        background: #0b0d1a;
        border-left: thick #7b61ff;
        margin-bottom: 1;
    }

    #ctx-engineering {
        padding: 1 2;
        background: #0b0d1a;
        border-left: thick #00ff88;
        margin-bottom: 1;
    }

    #ctx-footer {
        height: 1;
        content-align: center middle;
    }
    """

    def __init__(self, breakdown: dict[str, Any], effort: str = "low") -> None:
        super().__init__()
        self._breakdown = breakdown
        self._effort = effort

    def compose(self) -> ComposeResult:
        usage = self._breakdown.get("usage", {})
        used = int(usage.get("used_tokens", 0))
        max_tok = int(usage.get("max_tokens", 131072))
        pct = float(usage.get("percent", 0.0))
        thr_pct = float(usage.get("threshold_percent", 92.0))
        cats = self._breakdown.get("categories", [])

        dialog = Vertical(id="ctx-dialog")
        dialog.border_title = f"▓ CONTEXT WINDOW  ({pct:.1f}% / {thr_pct:.0f}% auto-compact)"
        with dialog:
            with VerticalScroll(id="ctx-scroll"):
                bar_block = Text()
                bar_block.append(f"{used:,}", style="bold #00ff88")
                bar_block.append(f" / {max_tok:,} tokens ", style="#9ca3c9")
                bar_block.append(f"({pct:.1f}%)", style="bold #00f0ff")
                remaining = max(0, int(max_tok * (thr_pct / 100.0)) - used)
                bar_block.append(f"   ·   距 92% 自动压缩还剩 {remaining:,} tok\n\n", style="#7c84a8")
                bar_block.append_text(_render_segmented_bar(cats, max_tok, thr_pct / 100.0))
                bar_block.append("\n")
                bar_block.append("┃", style="bold #ff3366")
                bar_block.append(" = 92% 自动 Compact 触发警戒线", style="#7c84a8")
                yield Static(bar_block, id="ctx-bar")

                lines = Text()
                for idx, cat in enumerate(cats):
                    if idx > 0:
                        lines.append("\n")
                    tok = int(cat.get("tokens") or 0)
                    cat_pct = (tok / max(1, max_tok)) * 100
                    c = str(cat.get("color") or "#00f0ff")
                    lines.append("● ", style=Style(color=c, bold=True))
                    lines.append(f"{cat['label']:<20}", style="#e6e8ff")
                    lines.append(f"{tok:>9,} tok", style=Style(color=c, bold=True))
                    lines.append(f"   ({cat_pct:>5.2f}%)", style="#7c84a8")

                lines.append("\n\n")
                lines.append("活跃热消息: ", style="#7c84a8")
                lines.append(str(usage.get("message_count", 0)), style="bold #00ff88")
                lines.append("   ·   压缩保留热消息数: ", style="#7c84a8")
                lines.append(str(self._breakdown.get("keep_recent", 6)), style="bold #00f0ff")
                lines.append("   ·   Effort: ", style="#7c84a8")
                lines.append(self._effort.upper(), style="bold #ff00aa")

                summary_preview = (self._breakdown.get("summary_preview") or "").strip()
                if summary_preview:
                    clean = " ".join(summary_preview.split())[:150]
                    lines.append("\n🗜 已有压缩摘要: ", style="bold #f3e600")
                    lines.append(clean, style="#b8c2e8")

                yield Static(lines, id="ctx-breakdown")

                # L1 Disk Spills + L2 Microcompact Savings + L4 Top-5 Active Working Files
                eng = Text()
                mc = self._breakdown.get("microcompact") or {}
                mc_on = "ON" if mc.get("enabled") else "OFF"
                mc_strat = str(mc.get("strategy") or "hysteresis")
                mc_runs = int(mc.get("runs", 0))
                mc_cleared = int(mc.get("cleared_count", 0))
                mc_collapsed = int(mc.get("collapsed_count", 0))
                mc_saved = int(mc.get("saved_tokens", 0))
                eng.append("⚡ L2 Microcompact ", style="bold #00f0ff")
                eng.append(f"[{mc_on} · {mc_strat}]  ", style="#9ca3c9")
                eng.append(f"runs={mc_runs}  ", style="#e6e8ff")
                eng.append(f"cleared={mc_cleared}  collapsed={mc_collapsed}  ", style="#9ca3c9")
                eng.append(f"saved={mc_saved:,} tok", style="bold #00ff88")

                spills = self._breakdown.get("spills") or []
                spill_thr = int(self._breakdown.get("spill_threshold_chars") or 0)
                eng.append("\n💾 L1 Disk Spills ", style="bold #f3e600")
                thr_note = f"(>{spill_thr:,} chars)" if spill_thr > 0 else ""
                eng.append(f"{thr_note}: ", style="#7c84a8")
                if not spills:
                    eng.append("0 files (all outputs fit inline)", style="#7c84a8")
                else:
                    total_kb = sum(int(sp.get("size_bytes", 0)) for sp in spills) / 1024.0
                    eng.append(f"{len(spills)} file(s), {total_kb:.1f} KB total", style="bold #f3e600")
                    for sp in spills[:4]:
                        kb = int(sp.get("size_bytes", 0)) / 1024.0
                        eng.append(f"\n   • {sp.get('name', '')} ", style="#e6e8ff")
                        eng.append(f"({kb:.1f} KB)", style="#7c84a8")

                active_files = self._breakdown.get("active_files") or []
                eng.append("\n📂 L4 Active Working Files (Top 5): ", style="bold #ff9e2c")
                if not active_files:
                    eng.append("none yet", style="#7c84a8")
                else:
                    for af in active_files[:5]:
                        act = str(af.get("action") or "read")
                        det = f", {af['detail']}" if af.get("detail") else ""
                        eng.append(f"\n   • {af.get('path', '')} ", style="#e6e8ff")
                        eng.append(f"[{act}{det}]", style="#7c84a8")

                yield Static(eng, id="ctx-engineering")

            footer = Text()
            footer.append("C", style="bold #00ff88")
            footer.append(" 立即执行 Compact  ·  ", style="#7c84a8")
            footer.append("Enter / Esc", style="bold #00f0ff")
            footer.append(" 关闭", style="#7c84a8")
            yield Static(footer, id="ctx-footer")

    def action_request_compact(self) -> None:
        self.dismiss("compact")

    def action_close(self) -> None:
        self.dismiss(None)
