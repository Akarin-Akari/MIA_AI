"""Cyber-Prism Neon theme, 24-bit RGB gradients, and animated Cyber-Cat mascot art."""

from __future__ import annotations

from rich.style import Style
from rich.text import Text

# ── Cyber-Prism Neon Color Stops ─────────────────────────────────

RAINBOW_CYBER_STOPS: tuple[tuple[int, int, int], ...] = (
    (0, 240, 255),    # Neon Cyan   #00f0ff
    (123, 97, 255),   # Electric Violet #7b61ff
    (255, 0, 170),    # Hot Magenta #ff00aa
    (255, 110, 40),   # Laser Orange #ff6e28
    (243, 230, 0),    # Acid Yellow #f3e600
    (0, 255, 136),    # Matrix Mint #00ff88
)

STATE_PALETTES: dict[str, tuple[tuple[int, int, int], ...]] = {
    "idle": (
        (0, 240, 255),
        (139, 92, 246),
        (255, 0, 170),
        (0, 255, 136),
    ),
    "thinking": (
        (168, 85, 247),
        (255, 0, 170),
        (0, 240, 255),
        (168, 85, 247),
    ),
    "tooling": (
        (0, 255, 136),
        (243, 230, 0),
        (0, 240, 255),
        (0, 255, 136),
    ),
    "streaming": RAINBOW_CYBER_STOPS,
    "compacting": (
        (245, 158, 11),
        (255, 0, 170),
        (243, 230, 0),
        (245, 158, 11),
    ),
    "error": (
        (255, 51, 102),
        (255, 0, 170),
        (255, 110, 40),
        (255, 51, 102),
    ),
}

EFFORT_STYLES: dict[str, tuple[str, str]] = {
    "off": ("OFF", "#6b7280"),
    "low": ("LOW", "#00ff88"),
    "medium": ("MED", "#00f0ff"),
    "high": ("HIGH", "#ff00aa"),
    "xhigh": ("XHIGH", "#f3e600"),
}


def _interpolate_rgb(
    stops: tuple[tuple[int, int, int], ...],
    t: float,
) -> str:
    """Linearly interpolate a hex color string along RGB stops for t in [0, 1]."""
    if len(stops) == 1:
        r, g, b = stops[0]
        return f"#{r:02x}{g:02x}{b:02x}"

    pos = (t % 1.0) * (len(stops) - 1)
    idx = int(pos)
    frac = pos - idx
    if idx >= len(stops) - 1:
        r, g, b = stops[-1]
        return f"#{r:02x}{g:02x}{b:02x}"

    r1, g1, b1 = stops[idx]
    r2, g2, b2 = stops[idx + 1]
    r = int(r1 + (r2 - r1) * frac)
    g = int(g1 + (g2 - g1) * frac)
    b = int(b1 + (b2 - b1) * frac)
    return f"#{r:02x}{g:02x}{b:02x}"


def gradient_text(
    content: str,
    stops: tuple[tuple[int, int, int], ...] = RAINBOW_CYBER_STOPS,
    *,
    bold: bool = False,
    phase: float = 0.0,
) -> Text:
    """Apply smooth horizontal 24-bit RGB gradient across a string."""
    txt = Text()
    n = max(1, len(content) - 1)
    for i, ch in enumerate(content):
        if ch.isspace():
            txt.append(ch)
            continue
        color = _interpolate_rgb(stops, (i / n) + phase)
        txt.append(ch, style=Style(color=color, bold=bold))
    return txt


def rainbow_divider(width: int = 72, phase: float = 0.0) -> Text:
    """Render a neon gradient horizontal rule."""
    safe_w = max(20, min(width, 200))
    line = "━" * safe_w
    return gradient_text(line, RAINBOW_CYBER_STOPS, phase=phase)


def render_cyber_cat(state: str = "idle", frame: int = 0) -> Text:
    """Render the 6-line cyberpunk visor cat mascot with dynamic eyes & neon gradient.

    Fixed monospace width (18 cols) so banner layout stays rock-solid.
    """
    palette = STATE_PALETTES.get(state, STATE_PALETTES["idle"])
    phase = (frame * 0.08) % 1.0

    # Dynamic eyes & visor glow per agent state (strictly 1-cell Unicode for exact symmetry)
    if state == "idle":
        eyes = "─     ─" if (frame % 18 == 17) else "◈     ◈"
        eye_color = "#00f0ff"
        collar = "✦MIA✦"
    elif state == "thinking":
        eyes = "◉     ◉" if (frame % 2 == 0) else "◎     ◎"
        eye_color = "#ff00aa"
        collar = "◈THK◈"
    elif state == "tooling":
        eyes = "▓▒   ▒▓" if (frame % 2 == 0) else "▒▓   ▓▒"
        eye_color = "#00ff88"
        collar = "▸RUN◂"
    elif state == "streaming":
        eyes = "^     ^" if (frame % 3 != 2) else "★     ★"
        eye_color = "#00ff88"
        collar = "▶OUT◀"
    elif state == "compacting":
        eyes = "◆     ◆"
        eye_color = "#f3e600"
        collar = "≡CMP≡"
    else:
        eyes = "×     ×"
        eye_color = "#ff3366"
        collar = "!ERR!"

    lines = [
        "   /\\       /\\   ",
        "  /▓▓\\_____/▓▓\\  ",
        " ▐▌┌─────────┐▐▌ ",
        f" ═╣│ {eyes} │╠═ ",
        "  ╲└────ω────┘╱  ",
        f"    ▀▄{collar}▄▀    ",
    ]

    result = Text()
    for row_idx, raw_line in enumerate(lines):
        if row_idx > 0:
            result.append("\n")

        if row_idx == 3:
            # Highlight visor frame and glowing eyes separately for razor-sharp contrast
            prefix = " ═╣│ "
            suffix = " │╠═ "
            result.append_text(gradient_text(prefix, palette, bold=True, phase=phase + 0.1))
            result.append(eyes, style=Style(color=eye_color, bold=True))
            result.append_text(gradient_text(suffix, palette, bold=True, phase=phase + 0.55))
        elif row_idx == 5:
            result.append("    ▀▄", style=Style(color="#7b61ff", bold=True))
            result.append(collar, style=Style(color="#f3e600", bold=True))
            result.append("▄▀    ", style=Style(color="#ff00aa", bold=True))
        else:
            row_phase = phase + row_idx * 0.09
            result.append_text(gradient_text(raw_line, palette, bold=(row_idx in (0, 1)), phase=row_phase))

    return result


# ── Slash Command Catalog (for live `/` completion popup) ────────

SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/help", "查看全部斜杠命令与快捷键"),
    ("/effort", "调节思考强度: /effort [off|low|high|xhigh]"),
    ("/perm", "调节 4 级权限沙盒: /perm [readonly|workspace-write|full-audited|unrestricted]"),
    ("/style", "切换输出风格/人设（默认 mia-miao 米娅喵）"),
    ("/rules", "管理 Rules 规则层: /rules [list|enable|disable|add|remove]"),
    ("/context", "查看上下文窗口占用与 92% 自动压缩阈值"),
    ("/compact", "主动压缩当前会话上下文: /compact [重点提示]"),
    ("/sessions", "列出历史会话记录"),
    ("/resume", "恢复历史会话: /resume [last|<序号>|<ID前缀>]"),
    ("/new", "开启新会话: /new [标题]"),
    ("/rename", "重命名当前会话: /rename <新标题>"),
    ("/skills", "管理 Skills: /skills [list|install|enable|disable|show|remove]"),
    ("/mcp", "管理 MCP 服务器: /mcp [list|add|enable|disable|remove|reload]"),
    ("/hooks", "管理生命周期 Hooks: /hooks [list|on|off|reload|test <事件> <目标>]"),
    ("/config", "查看或修改统一 JSON 配置 (config/settings.json)"),
    ("/clear", "清空当前屏幕显示（不删除历史记录）"),
    ("/quit", "退出 MIA 终端"),
)


# ── Textual CSS (Cyber-Prism Geek TUI) ───────────────────────────

TUI_CSS = """
Screen {
    background: #090910;
    color: #e6e8ff;
    layout: vertical;
}

/* ── Top Cyber-Cat Header Banner ─────────────────────────────── */
#cyber-banner {
    height: auto;
    min-height: 7;
    background: #0d0d1a;
    padding: 0 2;
    border-bottom: none;
    dock: top;
}

#banner-row {
    height: auto;
    width: 100%;
    padding: 1 0 0 0;
}

#cat-art {
    width: 21;
    height: 6;
    content-align: center middle;
    margin-right: 2;
}

#banner-info {
    width: 1fr;
    height: auto;
    padding-top: 0;
}

#banner-title {
    height: 1;
}

#banner-meta {
    height: auto;
    margin-top: 1;
    color: #b4b9e6;
}

#banner-hints {
    height: 1;
    margin-top: 1;
    color: #6b7294;
}

#banner-divider {
    height: 1;
    width: 100%;
    margin-top: 0;
}

/* ── Scrollable Conversation Transcript (Top Area) ───────────── */
#transcript {
    height: 1fr;
    background: #090910;
    padding: 1 2;
    scrollbar-size: 1 1;
    scrollbar-color: #363663 #0d0d1a;
    scrollbar-color-hover: #00f0ff #0d0d1a;
    scrollbar-color-active: #ff00aa #0d0d1a;
}

.msg-card {
    height: auto;
    margin-bottom: 1;
    padding: 1 2;
    background: #10101e;
}

.msg-user {
    border-left: thick #00ff88;
    background: #0d181a;
}

.msg-agent {
    border-left: thick #ff00aa;
    background: #121022;
}

.msg-command {
    border-left: thick #7b61ff;
    background: #121126;
}

.msg-system {
    border-left: outer #00f0ff;
    background: #0c1320;
    padding: 0 2;
    color: #8be9fd;
}

.msg-header {
    height: 1;
    margin-bottom: 0;
}

.msg-body {
    height: auto;
    margin-top: 1;
    color: #e6e8ff;
}

.msg-body Markdown {
    margin: 0;
    padding: 0;
    background: transparent;
}

/* ── Chronological Multi-Step Timeline (Thinking + Tools) ────── */
#steps-timeline {
    height: auto;
    width: 100%;
    margin: 0;
    padding: 0;
}

/* ── Collapsible Explicit Thinking Block ─────────────────────── */
.thinking-box {
    height: auto;
    width: 100%;
    margin: 1 0 0 0;
    padding: 0;
    background: #0b1624;
    border: round #00a8cc;
}

.thinking-box > CollapsibleTitle {
    height: auto;
    width: 100%;
    color: #00f0ff;
    background: #0d1c2e;
    padding: 0 1;
    text-style: bold;
}

.thinking-box > Contents {
    height: auto;
    width: 100%;
    padding: 0 1 1 1;
}

.thinking-text {
    height: auto;
    width: 100%;
    color: #7fd8ff;
    text-style: italic;
}

/* ── Tool Activity Chips inside Agent Turn ───────────────────── */
.tool-log {
    height: auto;
    width: 100%;
    margin: 1 0 0 0;
    padding: 0 1;
    border-left: solid #00f0ff;
    background: #0c1422;
    color: #b8e8ff;
}

.tool-log.ok {
    border-left: solid #00ff88;
}

.tool-log.err {
    border-left: solid #ff3366;
    color: #ff99b3;
}

.revised-banner {
    margin-top: 1;
    padding: 0 1;
    background: #28102b;
    border-left: solid #f3e600;
    color: #f3e600;
    text-style: bold;
}

.turn-footer {
    height: 1;
    margin-top: 1;
    color: #6b7294;
}

/* ── Slash Command Live Hint Bar ─────────────────────────────── */
#slash-hints {
    height: auto;
    max-height: 7;
    background: #121226;
    border-top: solid #7b61ff;
    border-left: solid #7b61ff;
    border-right: solid #7b61ff;
    padding: 0 2;
    margin: 0 2;
    display: none;
}

#slash-hints.visible {
    display: block;
}

/* ── Bottom Input Composer (Claude Code Style) ───────────────── */
#composer-dock {
    height: auto;
    dock: bottom;
    background: #090910;
    padding: 0;
}

#input-frame {
    height: auto;
    min-height: 3;
    margin: 0 2;
    border: round #00f0ff;
    background: #0f0f1e;
    padding: 0 1;
    border-title-color: #00f0ff;
    border-title-style: bold;
    border-subtitle-color: #6b7294;
}

#input-frame.streaming {
    border: round #ff00aa;
    border-title-color: #ff00aa;
    border-subtitle-color: #ff00aa;
}

#prompt-row {
    height: auto;
    width: 100%;
}

#prompt-glyph {
    width: 3;
    height: 1;
    padding-top: 0;
    color: #00ff88;
    text-style: bold;
}

#prompt-input {
    width: 1fr;
    min-height: 1;
    max-height: 6;
    height: auto;
    border: none;
    background: transparent;
    color: #f0f4ff;
    padding: 0;
}

#prompt-input:focus {
    border: none;
}

/* ── Bottom Geek HUD Status Bar ──────────────────────────────── */
#geek-hud {
    height: 1;
    width: 100%;
    background: #0d0d1c;
    color: #9ba3d4;
    padding: 0 2;
}
"""
