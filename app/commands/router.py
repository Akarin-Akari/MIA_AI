"""SlashCommandRouter — unified `/command` handler shared by CLI and Web API.

Supported commands:
- /help
- /effort [off|low|medium|high]
- /context
- /compact [focus]
- /sessions [limit]
- /resume [last|<index>|<id_prefix>]
- /new [title]
- /rename <title>
- /skills [list|install|enable|disable|show|remove ...]
- /mcp [list|add|remove|reload ...]
"""

from __future__ import annotations

import json
import shlex
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.llm.base import VALID_REASONING_EFFORTS
from app.security.permissions import VALID_PERMISSION_MODES, normalize_permission_mode

if TYPE_CHECKING:
    from app.agent.core import AgentExecutor
    from app.mcp.manager import MCPManager
    from app.rules.manager import RuleManager
    from app.skills.manager import SkillManager
    from app.styles.manager import StyleManager


@dataclass
class CommandResult:
    """Structured output returned by SlashCommandRouter.execute()."""

    ok: bool
    command: str
    message: str
    conversation_id: str
    action: str = "none"  # "none" | "switch_session" | "effort_changed" | "compacted" | "tools_changed"
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "command": self.command,
            "message": self.message,
            "conversation_id": self.conversation_id,
            "action": self.action,
            "data": self.data,
        }


def _render_bar(ratio: float, width: int = 20) -> str:
    clamped = max(0.0, min(1.0, ratio))
    filled = int(round(clamped * width))
    return "█" * filled + "░" * (width - filled)


class SlashCommandRouter:
    """Executes `/commands` consistently across CLI and Web interfaces."""

    def __init__(
        self,
        agent: AgentExecutor,
        skill_manager: SkillManager | None = None,
        mcp_manager: MCPManager | None = None,
        rule_manager: RuleManager | None = None,
        style_manager: StyleManager | None = None,
    ) -> None:
        self._agent = agent
        self._skills = skill_manager
        self._mcp = mcp_manager
        self._rules = rule_manager
        self._styles = style_manager

    @staticmethod
    def is_command(text: str) -> bool:
        stripped = (text or "").strip()
        return stripped.startswith("/")

    async def execute(self, raw_input: str, conversation_id: str) -> CommandResult:
        """Parse and execute a slash command."""
        text = (raw_input or "").strip()
        if not self.is_command(text):
            return CommandResult(
                ok=False,
                command="",
                message="Not a slash command.",
                conversation_id=conversation_id,
            )

        if text == "/":
            return self._cmd_help(conversation_id)

        try:
            tokens = shlex.split(text, posix=True)
        except ValueError as e:
            return CommandResult(
                ok=False,
                command=text.split()[0],
                message=f"Invalid command syntax: {e}",
                conversation_id=conversation_id,
            )

        cmd = tokens[0].lower()
        args = tokens[1:]
        raw_rest = text[len(tokens[0]) :].strip()

        try:
            if cmd in ("/help", "/h", "/?"):
                return self._cmd_help(conversation_id)
            if cmd == "/effort":
                return await self._cmd_effort(args, conversation_id)
            if cmd in ("/context", "/ctx"):
                return await self._cmd_context(conversation_id)
            if cmd == "/compact":
                return await self._cmd_compact(raw_rest, conversation_id)
            if cmd in ("/sessions", "/history"):
                return await self._cmd_sessions(args, conversation_id)
            if cmd == "/resume":
                return await self._cmd_resume(args, conversation_id)
            if cmd == "/new":
                return await self._cmd_new(raw_rest, conversation_id)
            if cmd == "/rename":
                return await self._cmd_rename(raw_rest, conversation_id)
            if cmd in ("/skills", "/skill"):
                return await self._cmd_skills(args, conversation_id)
            if cmd == "/mcp":
                return await self._cmd_mcp(args, conversation_id)
            if cmd in ("/permission", "/perm", "/mode"):
                return self._cmd_permission(args, conversation_id)
            if cmd in ("/rules", "/rule"):
                return await self._cmd_rules(args, raw_rest, conversation_id)
            if cmd in ("/style", "/styles", "/output-style"):
                return await self._cmd_style(args, conversation_id)
            if cmd in ("/hooks", "/hook"):
                return await self._cmd_hooks(args, conversation_id)
            if cmd in ("/config", "/settings"):
                return await self._cmd_config(args, conversation_id)
        except Exception as e:
            return CommandResult(
                ok=False,
                command=cmd,
                message=f"Command `{cmd}` failed: {e}",
                conversation_id=conversation_id,
            )

        return CommandResult(
            ok=False,
            command=cmd,
            message=f"Unknown command `{cmd}`. Type `/help` to view available commands.",
            conversation_id=conversation_id,
        )

    # ── Command Handlers ─────────────────────────────────────────────

    def _cmd_help(self, conv_id: str) -> CommandResult:
        msg = "\n".join([
            "### MIA Slash Commands",
            "- `/effort [off|low|medium|high|xhigh]` — 查看或调节思考强度（`off` 零思考秒答，`xhigh` 极限思考）",
            "- `/context` — 查看当前上下文窗口占用与 92% 自动压缩阈值状态",
            "- `/compact [重点提示]` — 主动压缩当前会话上下文（保留近期热消息，旧消息归档为摘要）",
            "- `/sessions [数量]` — 查看历史会话列表（带序号、标题、消息数与更新时间）",
            "- `/resume [last|<序号>|<ID前缀>]` — 恢复上次或指定的历史会话",
            "- `/new [标题]` — 开启一个全新会话",
            "- `/rename <新标题>` — 重命名当前会话",
            "- `/skills [list|install <路径/URL>|enable <名>|disable <名>|show <名>|remove <名>]` — 管理 Skills (`SKILL.md`)",
            "- `/mcp [list|add <名> -- <cmd args...>|add <名> --url <url> [--transport sse|http]|remove <名>|reload [名]]` — 管理 MCP 服务器",
            "- `/perm [readonly|workspace-write|full-audited|unrestricted]` — 切换 4 级权限沙盒档位",
            "- `/rules [list|enable <名>|disable <名>|add <名> <内容>|show <名>|remove <名>]` — 管理 Rules 规则层",
            "- `/style [list|<风格名>|show <名>]` — 切换输出风格 / 人设（默认 `mia-miao` 米娅喵）",
            "- `/hooks [list|on|off|reload|test <事件> <目标>]` — 管理生命周期 Hooks (`PreToolUse`/`PostToolUse`/`SessionStart`/`Stop`)",
            "- `/config [show|path|get <键>|set <键> <值>]` — 查看或修改统一配置 (`config/settings.json`)",
            "- `/help` — 显示本帮助",
        ])
        return CommandResult(ok=True, command="/help", message=msg, conversation_id=conv_id)

    async def _cmd_effort(self, args: list[str], conv_id: str) -> CommandResult:
        current = self._agent.get_reasoning_effort()
        if not args:
            return CommandResult(
                ok=True,
                command="/effort",
                message=(
                    f"Current thinking effort: **`{current}`**\n"
                    f"Usage: `/effort <{'|'.join(VALID_REASONING_EFFORTS)}>`"
                ),
                conversation_id=conv_id,
                data={"effort": current},
            )

        target = args[0].strip().lower()
        if target in ("none", "0", "false"):
            target = "off"
        if target not in VALID_REASONING_EFFORTS:
            return CommandResult(
                ok=False,
                command="/effort",
                message=f"Invalid effort `{args[0]}`. Valid options: `{', '.join(VALID_REASONING_EFFORTS)}`.",
                conversation_id=conv_id,
            )

        updated = await self._agent.set_reasoning_effort(target, conv_id=conv_id)
        return CommandResult(
            ok=True,
            command="/effort",
            message=f"Thinking effort switched: `{current}` → **`{updated}`**",
            conversation_id=conv_id,
            action="effort_changed",
            data={"effort": updated, "previous": current},
        )

    async def _cmd_context(self, conv_id: str) -> CommandResult:
        usage = await self._agent.get_context_usage(conv_id)
        if usage is None:
            return CommandResult(
                ok=False,
                command="/context",
                message="Context tracker is not enabled.",
                conversation_id=conv_id,
            )

        breakdown: dict[str, Any] = {}
        if self._agent.compactor is not None and hasattr(self._agent.compactor, "inspect_breakdown"):
            try:
                breakdown = await self._agent.compactor.inspect_breakdown(conv_id)
            except Exception:
                breakdown = {}

        bar = _render_bar(usage.ratio)
        pct = usage.ratio * 100
        thr_pct = usage.threshold * 100
        remaining = max(0, int(usage.max_tokens * usage.threshold) - usage.used_tokens)
        summary_flag = "yes" if usage.has_summary else "no"
        lines = [
            "### Context Window Usage",
            f"`[{bar}]` **{pct:.1f}%** ({usage.used_tokens:,} / {usage.max_tokens:,} tokens)",
            f"- Auto-compact threshold: **{thr_pct:.0f}%** ({remaining:,} tokens until auto-compact)",
            f"- Active hot messages: `{usage.message_count}` | Compacted checkpoint: `{summary_flag}`",
            f"- Thinking effort: `{self._agent.get_reasoning_effort()}`",
        ]

        mc = breakdown.get("microcompact") or {}
        if mc:
            mc_state = "ON" if mc.get("enabled") else "OFF"
            lines.append(
                f"- **L2 Microcompact** (`{mc_state}`, `{mc.get('strategy', 'hysteresis')}`): "
                f"runs=`{mc.get('runs', 0)}`, cleared=`{mc.get('cleared_count', 0)}`, "
                f"collapsed=`{mc.get('collapsed_count', 0)}`, saved=`{int(mc.get('saved_tokens', 0)):,}` tok"
            )

        spills = breakdown.get("spills") or []
        spill_thr = int(breakdown.get("spill_threshold_chars") or 0)
        if spills:
            total_kb = sum(int(sp.get("size_bytes", 0)) for sp in spills) / 1024.0
            lines.append(f"- **L1 Disk Spills** (`{len(spills)}` files, `{total_kb:.1f} KB`, threshold `>{spill_thr:,}` chars):")
            for sp in spills[:5]:
                kb = int(sp.get("size_bytes", 0)) / 1024.0
                lines.append(f"  - `{sp.get('name', '')}` ({kb:.1f} KB) — `{sp.get('path', '')}`")
        elif spill_thr > 0:
            lines.append(f"- **L1 Disk Spills**: `0` files (threshold `>{spill_thr:,}` chars)")

        active_files = breakdown.get("active_files") or []
        if active_files:
            lines.append("- **L4 Active Working Files (Top 5)**:")
            for af in active_files[:5]:
                detail = f", {af['detail']}" if af.get("detail") else ""
                lines.append(f"  - `{af.get('path', '')}` ({af.get('action', 'read')}{detail})")

        return CommandResult(
            ok=True,
            command="/context",
            message="\n".join(lines),
            conversation_id=conv_id,
            data={"context": usage.to_dict(), "breakdown": breakdown},
        )

    async def _cmd_compact(self, focus: str, conv_id: str) -> CommandResult:
        res = await self._agent.compact_context(conv_id, focus=focus, force=True)
        usage = await self._agent.get_context_usage(conv_id)
        if not res.compacted:
            return CommandResult(
                ok=True,
                command="/compact",
                message=f"Skip compact: {res.reason}",
                conversation_id=conv_id,
                data={"compact": res.to_dict(), "context": usage.to_dict() if usage else None},
            )

        saved = max(0, res.before_tokens - res.after_tokens)
        pct_after = (usage.ratio * 100) if usage else 0.0
        msg = (
            f"### Context Compacted\n"
            f"- Tokens: `{res.before_tokens:,}` → **`{res.after_tokens:,}`** (saved `{saved:,}`, now `{pct_after:.1f}%`)\n"
            f"- Active messages: `{res.before_messages}` → `{res.after_messages}` (raw history preserved in SQLite)\n"
            f"- Summary preview:\n> {res.summary[:300].replace(chr(10), ' ')}"
        )
        return CommandResult(
            ok=True,
            command="/compact",
            message=msg,
            conversation_id=conv_id,
            action="compacted",
            data={"compact": res.to_dict(), "context": usage.to_dict() if usage else None},
        )

    async def _cmd_sessions(self, args: list[str], conv_id: str) -> CommandResult:
        limit = 15
        if args and args[0].isdigit():
            limit = max(1, min(50, int(args[0])))

        sessions = await self._agent._memory.sqlite.list_conversations(limit=limit)
        if not sessions:
            return CommandResult(
                ok=True,
                command="/sessions",
                message="No saved sessions yet. Start chatting to create one!",
                conversation_id=conv_id,
                data={"sessions": []},
            )

        lines = ["### Saved Sessions (use `/resume <index|id|last>`)"]
        for idx, s in enumerate(sessions, 1):
            marker = " **(current)**" if s["id"] == conv_id else ""
            title = s.get("title") or "(untitled)"
            short_id = s["id"][:8]
            msgs = s.get("message_count", 0)
            updated = str(s.get("updated_at") or "")[:19].replace("T", " ")
            compacted_tag = " [compacted]" if s.get("summary") else ""
            lines.append(f"{idx}. `{short_id}` — **{title}** ({msgs} msgs{compacted_tag}, {updated}){marker}")

        return CommandResult(
            ok=True,
            command="/sessions",
            message="\n".join(lines),
            conversation_id=conv_id,
            data={"sessions": sessions},
        )

    async def _cmd_resume(self, args: list[str], conv_id: str) -> CommandResult:
        selector = args[0] if args else "last"
        target = await self._agent._memory.sqlite.resolve_conversation(
            selector,
            current_conv_id=conv_id if selector.lower() == "last" else None,
        )
        if target is None:
            return CommandResult(
                ok=False,
                command="/resume",
                message=f"No matching session found for `{selector}`. Run `/sessions` to inspect saved sessions.",
                conversation_id=conv_id,
            )

        restored = await self._agent._memory.restore_conversation(target["id"])
        if restored is None:
            return CommandResult(
                ok=False,
                command="/resume",
                message=f"Failed to restore session `{target['id']}`.",
                conversation_id=conv_id,
            )

        saved_effort = restored.get("reasoning_effort") or ""
        if saved_effort in VALID_REASONING_EFFORTS:
            try:
                await self._agent.set_reasoning_effort(saved_effort, conv_id=None)
            except Exception:
                pass

        if hasattr(self._agent, "trigger_session_start"):
            await self._agent.trigger_session_start(restored["id"], source="resume")

        usage = await self._agent.get_context_usage(restored["id"])
        msgs = self._agent._memory.working.get_messages(restored["id"])
        recent_preview = [
            {"role": m.role, "content": (m.content or "")[:200]}
            for m in msgs[-4:]
        ]

        title = restored.get("title") or "(untitled)"
        summary_note = " + compacted summary" if restored.get("summary") else ""
        lines = [
            f"### Resumed Session `{restored['id'][:8]}` — {title}",
            f"- Restored `{restored.get('restored_messages', 0)}` active message(s){summary_note} (total `{restored.get('message_count', 0)}` in SQLite)",
        ]
        if recent_preview:
            lines.append("- Recent messages:")
            for item in recent_preview:
                snippet = item["content"].replace("\n", " ")[:100]
                lines.append(f"  - **{item['role']}**: {snippet}")

        return CommandResult(
            ok=True,
            command="/resume",
            message="\n".join(lines),
            conversation_id=restored["id"],
            action="switch_session",
            data={
                "session": restored,
                "messages": [{"role": m.role, "content": m.content or ""} for m in msgs],
                "context": usage.to_dict() if usage else None,
                "effort": self._agent.get_reasoning_effort(),
            },
        )

    async def _cmd_new(self, title: str, conv_id: str) -> CommandResult:
        new_id = str(uuid.uuid4())
        created = await self._agent._memory.sqlite.create_conversation(
            new_id,
            title=title,
            reasoning_effort=self._agent.get_reasoning_effort(),
        )
        usage = await self._agent.get_context_usage(new_id)
        label = f" — **{created['title']}**" if created.get("title") else ""
        return CommandResult(
            ok=True,
            command="/new",
            message=f"Started new session `{new_id[:8]}`{label}",
            conversation_id=new_id,
            action="switch_session",
            data={
                "session": created,
                "messages": [],
                "context": usage.to_dict() if usage else None,
                "effort": self._agent.get_reasoning_effort(),
            },
        )

    async def _cmd_rename(self, title: str, conv_id: str) -> CommandResult:
        if not title.strip():
            return CommandResult(
                ok=False,
                command="/rename",
                message="Usage: `/rename <new session title>`",
                conversation_id=conv_id,
            )
        await self._agent._memory.sqlite.rename_conversation(conv_id, title.strip())
        return CommandResult(
            ok=True,
            command="/rename",
            message=f"Session `{conv_id[:8]}` renamed to **{title.strip()}**",
            conversation_id=conv_id,
            data={"title": title.strip()},
        )

    async def _cmd_skills(self, args: list[str], conv_id: str) -> CommandResult:
        if self._skills is None:
            return CommandResult(
                ok=False,
                command="/skills",
                message="SkillManager is not configured.",
                conversation_id=conv_id,
            )

        sub = args[0].lower() if args else "list"

        if sub == "list":
            skills = self._skills.list_skills()
            if not skills:
                return CommandResult(
                    ok=True,
                    command="/skills",
                    message=(
                        "No skills installed yet.\n"
                        "Install one with: `/skills install <local_dir|SKILL.md|github_owner/repo|url>`"
                    ),
                    conversation_id=conv_id,
                    data={"skills": []},
                )
            lines = ["### Installed Skills"]
            for s in skills:
                badge = "ON" if s.enabled else "OFF"
                lines.append(f"- `[{badge}]` **{s.name}** — {s.description}")
            return CommandResult(
                ok=True,
                command="/skills",
                message="\n".join(lines),
                conversation_id=conv_id,
                data={"skills": [s.to_dict() for s in skills]},
            )

        if sub == "install":
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/skills",
                    message="Usage: `/skills install <local_dir|SKILL.md|owner/repo|url> [--name <slug>]`",
                    conversation_id=conv_id,
                )
            source = args[1]
            name_override = ""
            if "--name" in args:
                idx = args.index("--name")
                if idx + 1 < len(args):
                    name_override = args[idx + 1]
            info = await self._skills.install_skill(source, name_override=name_override)
            return CommandResult(
                ok=True,
                command="/skills",
                message=f"Installed skill **`{info.name}`** (`{info.description}`)\nPath: `{info.path}`",
                conversation_id=conv_id,
                action="tools_changed",
                data={"skill": info.to_dict()},
            )

        if sub in ("enable", "disable"):
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/skills",
                    message=f"Usage: `/skills {sub} <skill_name>`",
                    conversation_id=conv_id,
                )
            info = await self._skills.set_enabled(args[1], enabled=(sub == "enable"))
            return CommandResult(
                ok=True,
                command="/skills",
                message=f"Skill **`{info.name}`** is now **{'enabled' if info.enabled else 'disabled'}**.",
                conversation_id=conv_id,
                action="tools_changed",
                data={"skill": info.to_dict()},
            )

        if sub == "show":
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/skills",
                    message="Usage: `/skills show <skill_name>`",
                    conversation_id=conv_id,
                )
            info, body = self._skills.load_skill_content(args[1], allow_disabled=True)
            if info is None:
                return CommandResult(
                    ok=False,
                    command="/skills",
                    message=f"Skill `{args[1]}` not found.",
                    conversation_id=conv_id,
                )
            preview = body[:2000] + ("\n... [truncated]" if len(body) > 2000 else "")
            return CommandResult(
                ok=True,
                command="/skills",
                message=f"### Skill `{info.name}` ({'ON' if info.enabled else 'OFF'})\n\n{preview}",
                conversation_id=conv_id,
                data={"skill": info.to_dict(), "content": body},
            )

        if sub in ("remove", "uninstall", "rm"):
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/skills",
                    message="Usage: `/skills remove <skill_name>`",
                    conversation_id=conv_id,
                )
            removed = await self._skills.remove_skill(args[1])
            if not removed:
                return CommandResult(
                    ok=False,
                    command="/skills",
                    message=f"Skill `{args[1]}` not found.",
                    conversation_id=conv_id,
                )
            return CommandResult(
                ok=True,
                command="/skills",
                message=f"Removed skill **`{args[1]}`**.",
                conversation_id=conv_id,
                action="tools_changed",
            )

        return CommandResult(
            ok=False,
            command="/skills",
            message="Unknown `/skills` action. Use: `list`, `install`, `enable`, `disable`, `show`, `remove`.",
            conversation_id=conv_id,
        )

    async def _cmd_mcp(self, args: list[str], conv_id: str) -> CommandResult:
        if self._mcp is None:
            return CommandResult(
                ok=False,
                command="/mcp",
                message="MCPManager is not configured.",
                conversation_id=conv_id,
            )

        sub = args[0].lower() if args else "list"

        if sub == "list":
            servers = self._mcp.list_servers()
            if not servers:
                return CommandResult(
                    ok=True,
                    command="/mcp",
                    message=(
                        "No MCP servers installed yet.\n"
                        "- Stdio: `/mcp add <name> -- <command> [args...]`\n"
                        "- HTTP/SSE: `/mcp add <name> --url <http_url> [--transport sse|http]`"
                    ),
                    conversation_id=conv_id,
                    data={"servers": {}},
                )
            lines = ["### Installed MCP Servers"]
            for name, info in servers.items():
                st = info["status"].upper()
                tools_count = info["tool_count"]
                endpoint = f"`{info['command']} {' '.join(info['args'])}`".strip() if info["transport"] == "stdio" else f"`{info['url']}`"
                err_part = f" — err: `{info['error']}`" if info.get("error") else ""
                lines.append(f"- `[{st}]` **{name}** ({info['transport']}, {tools_count} tools) {endpoint}{err_part}")
                if info["tools"]:
                    lines.append(f"  - Tools: `{', '.join(info['tools'])}`")
            return CommandResult(
                ok=True,
                command="/mcp",
                message="\n".join(lines),
                conversation_id=conv_id,
                data={"servers": servers},
            )

        if sub == "add":
            if len(args) < 3:
                return CommandResult(
                    ok=False,
                    command="/mcp",
                    message=(
                        "Usage:\n"
                        "- `/mcp add <name> -- <command> [args...]`\n"
                        "- `/mcp add <name> --url <url> [--transport sse|http]`"
                    ),
                    conversation_id=conv_id,
                )
            name = args[1]
            rest = args[2:]

            if "--url" in rest:
                url_idx = rest.index("--url")
                if url_idx + 1 >= len(rest):
                    return CommandResult(
                        ok=False,
                        command="/mcp",
                        message="Missing URL after `--url`.",
                        conversation_id=conv_id,
                    )
                url = rest[url_idx + 1]
                transport = "streamable_http"
                if "--transport" in rest:
                    t_idx = rest.index("--transport")
                    if t_idx + 1 < len(rest):
                        transport = rest[t_idx + 1]
                info = await self._mcp.add_server(name=name, transport=transport, url=url, connect=True)
            else:
                if rest and rest[0] == "--":
                    rest = rest[1:]
                if not rest:
                    return CommandResult(
                        ok=False,
                        command="/mcp",
                        message="Missing stdio command after `--`.",
                        conversation_id=conv_id,
                    )
                info = await self._mcp.add_server(
                    name=name,
                    transport="stdio",
                    command=rest[0],
                    args=rest[1:],
                    connect=True,
                )

            ok = info["status"] == "connected"
            if ok:
                msg = (
                    f"Installed & connected MCP server **`{info['name']}`** "
                    f"({info['tool_count']} tools registered: `{', '.join(info['tools'])}`)."
                )
            else:
                msg = (
                    f"Saved MCP server **`{info['name']}`**, but connection failed: `{info.get('error')}`.\n"
                    f"Fix the config or server and run `/mcp reload {info['name']}`."
                )
            return CommandResult(
                ok=ok,
                command="/mcp",
                message=msg,
                conversation_id=conv_id,
                action="tools_changed",
                data={"server": info},
            )

        if sub in ("remove", "uninstall", "rm"):
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/mcp",
                    message="Usage: `/mcp remove <server_name>`",
                    conversation_id=conv_id,
                )
            removed = await self._mcp.remove_server(args[1])
            if not removed:
                return CommandResult(
                    ok=False,
                    command="/mcp",
                    message=f"MCP server `{args[1]}` not found.",
                    conversation_id=conv_id,
                )
            return CommandResult(
                ok=True,
                command="/mcp",
                message=f"Removed MCP server **`{args[1]}`** and unregistered its tools.",
                conversation_id=conv_id,
                action="tools_changed",
            )

        if sub in ("enable", "disable"):
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/mcp",
                    message=f"Usage: `/mcp {sub} <server_name>`",
                    conversation_id=conv_id,
                )
            try:
                info = await self._mcp.set_enabled(args[1], enabled=(sub == "enable"))
            except KeyError:
                return CommandResult(
                    ok=False,
                    command="/mcp",
                    message=f"MCP server `{args[1]}` not found.",
                    conversation_id=conv_id,
                )
            ok = (info["status"] == "connected") if sub == "enable" else True
            err_note = f" (`{info['error']}`)" if info.get("error") else ""
            return CommandResult(
                ok=ok,
                command="/mcp",
                message=f"MCP server **`{info['name']}`** → `{info['status'].upper()}` ({info['tool_count']} tools){err_note}.",
                conversation_id=conv_id,
                action="tools_changed",
                data={"server": info},
            )

        if sub == "import":
            src_path = args[1] if len(args) >= 2 else "~/.gemini/config/mcp_config.json"
            imported = await self._mcp.import_from_file(src_path, default_enabled=False, overwrite=False, connect=False)
            return CommandResult(
                ok=True,
                command="/mcp",
                message=f"Imported **{len(imported)}** MCP server(s) from `{src_path}` (disabled by default; enable via `/mcp` modal or `/mcp enable <name>`).",
                conversation_id=conv_id,
                action="tools_changed",
                data={"imported": imported},
            )

        if sub == "reload":
            target = args[1] if len(args) >= 2 else None
            servers = await self._mcp.reload(name=target)
            connected = sum(1 for s in servers.values() if s["status"] == "connected")
            return CommandResult(
                ok=True,
                command="/mcp",
                message=f"Reloaded MCP servers: **{connected}/{len(servers)}** connected.",
                conversation_id=conv_id,
                action="tools_changed",
                data={"servers": servers},
            )

        return CommandResult(
            ok=False,
            command="/mcp",
            message="Unknown `/mcp` action. Use: `list`, `add`, `enable`, `disable`, `import`, `remove`, `reload`.",
            conversation_id=conv_id,
        )

    def _cmd_permission(self, args: list[str], conv_id: str) -> CommandResult:
        current = self._agent.get_permission_mode()
        if not args:
            return CommandResult(
                ok=True,
                command="/perm",
                message=(
                    f"Current permission tier: **`{current}`**\n"
                    f"Usage: `/perm <{'|'.join(VALID_PERMISSION_MODES)}>` (aliases: `ro`, `ws`, `audited`, `yolo`)"
                ),
                conversation_id=conv_id,
                data={"permission_mode": current},
            )

        try:
            target = normalize_permission_mode(args[0])
            updated = self._agent.set_permission_mode(target)
        except Exception as e:
            return CommandResult(
                ok=False,
                command="/perm",
                message=str(e),
                conversation_id=conv_id,
            )

        return CommandResult(
            ok=True,
            command="/perm",
            message=f"Permission tier switched: `{current}` → **`{updated}`**",
            conversation_id=conv_id,
            action="permission_changed",
            data={"permission_mode": updated, "previous": current},
        )

    async def _cmd_rules(self, args: list[str], raw_rest: str, conv_id: str) -> CommandResult:
        if self._rules is None:
            return CommandResult(
                ok=False,
                command="/rules",
                message="RuleManager is not configured.",
                conversation_id=conv_id,
            )

        sub = args[0].lower() if args else "list"
        if sub == "list":
            rules = self._rules.list_rules()
            if not rules:
                return CommandResult(
                    ok=True,
                    command="/rules",
                    message="No rules defined. Add one with: `/rules add <name> <rule text>`",
                    conversation_id=conv_id,
                    data={"rules": []},
                )
            lines = [f"### Active Rules (Permission tier: `{self._agent.get_permission_mode()}`)"]
            for r in rules:
                badge = "ON" if r.enabled else "OFF"
                lines.append(f"- `[{badge}]` **{r.name}** (p={r.priority}) — {r.description}")
            return CommandResult(
                ok=True,
                command="/rules",
                message="\n".join(lines),
                conversation_id=conv_id,
                data={"rules": [r.to_dict() for r in rules]},
            )

        if sub in ("enable", "disable"):
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/rules",
                    message=f"Usage: `/rules {sub} <rule_name>`",
                    conversation_id=conv_id,
                )
            info = await self._rules.set_enabled(args[1], enabled=(sub == "enable"))
            return CommandResult(
                ok=True,
                command="/rules",
                message=f"Rule **`{info.name}`** is now **{'enabled' if info.enabled else 'disabled'}**.",
                conversation_id=conv_id,
                action="rules_changed",
                data={"rule": info.to_dict()},
            )

        if sub == "add":
            if len(args) < 3:
                return CommandResult(
                    ok=False,
                    command="/rules",
                    message="Usage: `/rules add <name> <rule content...>`",
                    conversation_id=conv_id,
                )
            rule_name = args[1]
            # Extract content after `add <name>`
            content = " ".join(args[2:]).strip()
            info = await self._rules.add_rule(rule_name, content)
            return CommandResult(
                ok=True,
                command="/rules",
                message=f"Added & enabled rule **`{info.name}`** (`{info.path}`).",
                conversation_id=conv_id,
                action="rules_changed",
                data={"rule": info.to_dict()},
            )

        if sub == "show":
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/rules",
                    message="Usage: `/rules show <rule_name>`",
                    conversation_id=conv_id,
                )
            info, body = self._rules.load_rule_body(args[1])
            if info is None:
                return CommandResult(
                    ok=False,
                    command="/rules",
                    message=f"Rule `{args[1]}` not found.",
                    conversation_id=conv_id,
                )
            return CommandResult(
                ok=True,
                command="/rules",
                message=f"### Rule `{info.name}` ({'ON' if info.enabled else 'OFF'})\n\n{body[:2000]}",
                conversation_id=conv_id,
                data={"rule": info.to_dict(), "content": body},
            )

        if sub in ("remove", "rm", "delete"):
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/rules",
                    message="Usage: `/rules remove <rule_name>`",
                    conversation_id=conv_id,
                )
            removed = await self._rules.remove_rule(args[1])
            if not removed:
                return CommandResult(
                    ok=False,
                    command="/rules",
                    message=f"Rule `{args[1]}` not found.",
                    conversation_id=conv_id,
                )
            return CommandResult(
                ok=True,
                command="/rules",
                message=f"Removed rule **`{args[1]}`**.",
                conversation_id=conv_id,
                action="rules_changed",
            )

        return CommandResult(
            ok=False,
            command="/rules",
            message="Unknown `/rules` action. Use: `list`, `enable`, `disable`, `add`, `show`, `remove`.",
            conversation_id=conv_id,
        )

    async def _cmd_style(self, args: list[str], conv_id: str) -> CommandResult:
        if self._styles is None:
            return CommandResult(
                ok=False,
                command="/style",
                message="StyleManager is not configured.",
                conversation_id=conv_id,
            )

        if not args or args[0].lower() == "list":
            styles = self._styles.list_styles()
            if not styles:
                return CommandResult(
                    ok=True,
                    command="/style",
                    message="No output styles found in `styles/`.",
                    conversation_id=conv_id,
                    data={"styles": []},
                )
            lines = ["### Output Styles (use `/style <key>`)"]
            for s in styles:
                marker = " **(active)**" if s.active else ""
                lines.append(f"- `{s.key}` — **{s.name}**: {s.description}{marker}")
            return CommandResult(
                ok=True,
                command="/style",
                message="\n".join(lines),
                conversation_id=conv_id,
                data={"styles": [s.to_dict() for s in styles], "active": self._styles.active_style_key},
            )

        if args[0].lower() == "show" and len(args) >= 2:
            info, body = self._styles.load_style_body(args[1])
            if info is None:
                return CommandResult(
                    ok=False,
                    command="/style",
                    message=f"Output style `{args[1]}` not found.",
                    conversation_id=conv_id,
                )
            return CommandResult(
                ok=True,
                command="/style",
                message=f"### Style `{info.key}` ({info.name})\n\n{body[:2000]}",
                conversation_id=conv_id,
                data={"style": info.to_dict(), "content": body},
            )

        info = await self._agent.set_output_style(args[0])
        return CommandResult(
            ok=True,
            command="/style",
            message=f"Output style switched to **`{info.key}`** ({info.name}) — {info.description}",
            conversation_id=conv_id,
            action="style_changed",
            data={"style": info.to_dict()},
        )

    @staticmethod
    def _parse_config_value(raw: str) -> Any:
        s = raw.strip()
        lower = s.lower()
        if lower == "true":
            return True
        if lower == "false":
            return False
        if lower == "null":
            return None
        try:
            if s.startswith(("[", "{", '"')):
                return json.loads(s)
            if "." in s:
                return float(s)
            return int(s)
        except (ValueError, json.JSONDecodeError):
            return s

    async def _cmd_config(self, args: list[str], conv_id: str) -> CommandResult:
        store = getattr(self._agent, "settings_store", None)
        if store is None:
            return CommandResult(
                ok=False,
                command="/config",
                message="Unified SettingsStore is not configured on this agent.",
                conversation_id=conv_id,
            )

        sub = args[0].lower() if args else "show"

        if sub in ("show", "list"):
            data = store.get_data()
            pretty = json.dumps(data, ensure_ascii=False, indent=2)
            return CommandResult(
                ok=True,
                command="/config",
                message=(
                    f"### Unified Settings (`{store.path}`)\n"
                    f"*(API keys & secrets remain strictly in `.env`; MCP servers in `{data.get('mcp', {}).get('configPath', 'config/mcp_servers.json')}`)*\n\n"
                    f"```json\n{pretty}\n```"
                ),
                conversation_id=conv_id,
                data={"path": str(store.path), "settings": data},
            )

        if sub == "path":
            return CommandResult(
                ok=True,
                command="/config",
                message=f"Unified settings file: `{store.path.resolve()}`",
                conversation_id=conv_id,
                data={"path": str(store.path.resolve())},
            )

        if sub == "get":
            if len(args) < 2:
                return CommandResult(
                    ok=False,
                    command="/config",
                    message="Usage: `/config get <dot.key>` (e.g. `/config get permissions.mode`)",
                    conversation_id=conv_id,
                )
            key = args[1]
            val = store.get_dot(key, "__MISSING__")
            if val == "__MISSING__":
                return CommandResult(
                    ok=False,
                    command="/config",
                    message=f"Config key `{key}` not found in `{store.path}`.",
                    conversation_id=conv_id,
                )
            return CommandResult(
                ok=True,
                command="/config",
                message=f"`{key}` = `{json.dumps(val, ensure_ascii=False)}`",
                conversation_id=conv_id,
                data={"key": key, "value": val},
            )

        if sub == "set":
            if len(args) < 3:
                return CommandResult(
                    ok=False,
                    command="/config",
                    message="Usage: `/config set <dot.key> <value>` (e.g. `/config set permissions.mode workspace-write`)",
                    conversation_id=conv_id,
                )
            key = args[1]
            raw_val = " ".join(args[2:])
            val = self._parse_config_value(raw_val)

            # Apply live to runtime controllers for hot-switchable settings
            if key == "permissions.mode":
                updated = self._agent.set_permission_mode(str(val))
                return CommandResult(
                    ok=True,
                    command="/config",
                    message=f"Updated & persisted `permissions.mode` = **`{updated}`** (applied live).",
                    conversation_id=conv_id,
                    action="permission_changed",
                    data={"key": key, "value": updated, "permission_mode": updated},
                )
            if key == "model.reasoningEffort":
                updated = await self._agent.set_reasoning_effort(str(val), conv_id=conv_id)
                return CommandResult(
                    ok=True,
                    command="/config",
                    message=f"Updated & persisted `model.reasoningEffort` = **`{updated}`** (applied live).",
                    conversation_id=conv_id,
                    action="effort_changed",
                    data={"key": key, "value": updated, "effort": updated},
                )
            if key == "outputStyle.active":
                info = await self._agent.set_output_style(str(val))
                return CommandResult(
                    ok=True,
                    command="/config",
                    message=f"Updated & persisted `outputStyle.active` = **`{info.key}`** (applied live).",
                    conversation_id=conv_id,
                    action="style_changed",
                    data={"key": key, "value": info.key, "style": info.to_dict()},
                )

            await store.set_dot(key, val)
            return CommandResult(
                ok=True,
                command="/config",
                message=f"Saved `{key}` = `{json.dumps(val, ensure_ascii=False)}` to `{store.path}` (restart may be required for startup-only fields).",
                conversation_id=conv_id,
                data={"key": key, "value": val},
            )

        return CommandResult(
            ok=False,
            command="/config",
            message="Unknown `/config` action. Use: `show`, `path`, `get <key>`, `set <key> <value>`.",
            conversation_id=conv_id,
        )

    async def _cmd_hooks(self, args: list[str], conv_id: str) -> CommandResult:
        """Manage lifecycle hooks (`/hooks [list|on|off|reload|test <event> <target>]`)."""
        from app.hooks.manager import ALL_HOOK_EVENTS

        hm = getattr(self._agent, "hooks", None)
        if hm is None:
            return CommandResult(
                ok=False,
                command="/hooks",
                message="HookManager is not configured on this agent.",
                conversation_id=conv_id,
            )

        store = getattr(self._agent, "settings_store", None)
        sub = args[0].lower() if args else "list"

        if sub in ("list", "show", "status"):
            summary = hm.summary()
            grouped = hm.list_hooks()
            state_badge = "**ON**" if summary.get("enabled") else "**OFF**"
            lines = [
                f"### Lifecycle Hooks ({state_badge}, total={summary.get('total', 0)})",
            ]
            if store is not None:
                lines.append(f"- Config: `{store.path}` (`hooks` section)")
            for ev in ALL_HOOK_EVENTS:
                items = grouped.get(ev) or []
                lines.append(f"- **{ev}** (`{len(items)}`):")
                if not items:
                    lines.append("  - *(none)*")
                    continue
                for item in items:
                    lines.append(
                        f"  - `[{item['matcher']}]` ({item['mode']}, {item['timeout']:g}s) `{item['command']}`"
                    )
            lines.append("\nUsage: `/hooks [list|on|off|reload|test <event> <target>]`")
            return CommandResult(
                ok=True,
                command="/hooks",
                message="\n".join(lines),
                conversation_id=conv_id,
                data={"summary": summary, "hooks": grouped},
            )

        if sub in ("on", "enable", "off", "disable"):
            new_enabled = sub in ("on", "enable")
            hm.set_enabled(new_enabled)
            if store is not None:
                await store.set_dot("tools.hooksEnabled", new_enabled)
            return CommandResult(
                ok=True,
                command="/hooks",
                message=f"Lifecycle Hooks bus switched **{'ON' if new_enabled else 'OFF'}**.",
                conversation_id=conv_id,
                data={"summary": hm.summary()},
            )

        if sub == "reload":
            counts = hm.reload_from_settings_store(store)
            total = sum(counts.values())
            parts = ", ".join(f"{ev}={counts.get(ev, 0)}" for ev in ALL_HOOK_EVENTS)
            return CommandResult(
                ok=True,
                command="/hooks",
                message=f"Hot-reloaded **`{total}`** hook(s) from settings.json ({parts}).",
                conversation_id=conv_id,
                data={"summary": hm.summary(), "counts": counts},
            )

        if sub == "test":
            if len(args) < 3:
                return CommandResult(
                    ok=False,
                    command="/hooks",
                    message=(
                        "Usage: `/hooks test <PreToolUse|PostToolUse|SessionStart|UserPromptSubmit|Stop> <target>`\n"
                        "Example: `/hooks test PreToolUse bash` or `/hooks test PreInvocation prompt`"
                    ),
                    conversation_id=conv_id,
                )
            ev_raw, target = args[1], args[2]
            canonical = hm.normalize_event_name(ev_raw)
            if canonical is None:
                return CommandResult(
                    ok=False,
                    command="/hooks",
                    message=f"Unknown hook event `{ev_raw}`. Valid: `{', '.join(ALL_HOOK_EVENTS)}`.",
                    conversation_id=conv_id,
                )
            matched = hm.dry_run_match(canonical, target)
            if not matched:
                return CommandResult(
                    ok=True,
                    command="/hooks",
                    message=f"Dry-run `{canonical}` for `{target}`: **0** hook(s) matched.",
                    conversation_id=conv_id,
                    data={"event": canonical, "target": target, "matched": []},
                )
            lines = [f"### Dry-run `{canonical}` for `{target}` ({len(matched)} matched)"]
            for item in matched:
                state = "active" if item["enabled"] else "paused"
                lines.append(
                    f"- `[{item['matcher']}]` ({item['mode']}, {item['timeout']:g}s, {state}) `{item['command']}`"
                )
            return CommandResult(
                ok=True,
                command="/hooks",
                message="\n".join(lines),
                conversation_id=conv_id,
                data={"event": canonical, "target": target, "matched": matched},
            )

        return CommandResult(
            ok=False,
            command="/hooks",
            message="Unknown `/hooks` action. Use: `list`, `on`, `off`, `reload`, `test <event> <target>`.",
            conversation_id=conv_id,
        )
