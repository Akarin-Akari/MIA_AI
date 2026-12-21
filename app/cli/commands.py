"""Claude-Code-style CLI parser, headless `-p/--print` runner, and management subcommands.

Supports:
- Flags: `-p/--print`, `-c/--continue`, `-r/--resume [id]`, `-C/--cwd`,
  `--permission-mode`, `--dangerously-skip-permissions`, `--effort`, `--model`,
  `--style`, `--settings`, `--mcp-config`, `--mcp-loading`, `--output-format`,
  `--api`, `--host`, `--port`, `--plain`, `-v/--version`
- Subcommands: `mia doctor`, `mia config`, `mia mcp`, `mia sessions`
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from app.config import Settings
from app.paths import (
    APP_ROOT,
    bootstrap_mia_home,
    default_settings_path,
    display_short_path,
    get_mia_home,
)
from app.security.macos_permissions import (
    MACOS_PRIVACY_FDA_URL,
    MACOS_PRIVACY_FILES_URL,
    check_workspace_access,
    detect_host_terminal,
    is_macos,
)
from app.security.permissions import normalize_permission_mode
from app.settings_store import SettingsStore

MIA_VERSION = "0.2.0"
SUBCOMMANDS = frozenset({"doctor", "config", "mcp", "sessions"})


def build_cli_parser() -> argparse.ArgumentParser:
    """Create the main Claude-Code-compatible `mia` CLI ArgumentParser."""
    parser = argparse.ArgumentParser(
        prog="mia",
        description=(
            "MIA Personal AI Agent — starts interactive Cyber-Cat TUI in the current workspace "
            "by default (defaults to ~ when launched inside MIA's own source directory)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Subcommands:\n"
            "  mia doctor [--install-tools]       Health, ~/.mia config, rg/rtk & macOS TCC check\n"
            "  mia config [show|path|get|set]     Read or update ~/.mia/settings.json\n"
            "  mia mcp [list|enable|disable|import|remove]  Manage MCP servers\n"
            "  mia sessions [limit]               List saved conversation sessions\n\n"
            "Examples:\n"
            "  mia                                Launch interactive TUI in current folder\n"
            "  mia -c                             Continue the most recent session\n"
            "  mia -p \"Summarize README.md\"       Non-interactive one-shot print mode\n"
            "  mia --cwd ~/Projects/app --permission-mode ws\n"
            "  mia --effort high --style concise-geek -p \"Explain asyncio.Lock\"\n"
            "  mia --api --port 8000              Start Web Console & FastAPI server\n"
        ),
    )

    parser.add_argument(
        "args",
        nargs="*",
        help="Optional subcommand (doctor|config|mcp|sessions) or initial prompt text.",
    )
    parser.add_argument(
        "-p", "--print",
        dest="print_mode",
        action="store_true",
        help="Non-interactive mode: run one prompt (arg or stdin), print answer, and exit.",
    )
    parser.add_argument(
        "--output-format",
        choices=("text", "json"),
        default="text",
        help="Output format for `-p/--print` mode (default: text).",
    )
    parser.add_argument(
        "-c", "--continue",
        dest="continue_last",
        action="store_true",
        help="Continue the most recent conversation session.",
    )
    parser.add_argument(
        "-r", "--resume",
        nargs="?",
        const="last",
        default="",
        metavar="SESSION",
        help="Resume the latest session or a specific session ID prefix / index.",
    )
    parser.add_argument(
        "-C", "--cwd", "--dir",
        dest="cwd",
        default="",
        metavar="DIR",
        help="Override active workspace directory (default: current directory, or ~ from source root).",
    )
    parser.add_argument(
        "--permission-mode", "--perm",
        dest="permission_mode",
        default="",
        metavar="MODE",
        help=(
            "Override sandbox permission tier: readonly (ro/plan), workspace-write (ws/acceptEdits), "
            "full-audited (aud/auto), unrestricted (yolo/bypassPermissions)."
        ),
    )
    parser.add_argument(
        "--dangerously-skip-permissions",
        action="store_true",
        help="Shorthand for `--permission-mode unrestricted` (system prompt & rules only).",
    )
    parser.add_argument(
        "--effort",
        choices=("off", "low", "medium", "high", "xhigh"),
        default="",
        help="Override reasoning effort level for this run.",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Override LLM model name for this run.",
    )
    parser.add_argument(
        "--style",
        default="",
        help="Override output style/persona key (e.g. mia-miao, concise-geek, mentor).",
    )
    parser.add_argument(
        "--settings",
        dest="settings_path",
        default="",
        metavar="PATH",
        help="Path to unified settings JSON (default: ~/.mia/settings.json).",
    )
    parser.add_argument(
        "--mcp-config",
        dest="mcp_config_path",
        default="",
        metavar="PATH",
        help="Path to MCP servers JSON (default: ~/.mia/mcp_servers.json).",
    )
    parser.add_argument(
        "--mcp-loading",
        choices=("lazy", "eager"),
        default="",
        help="Override MCP tool loading mode (lazy progressive disclosure vs eager).",
    )
    parser.add_argument(
        "--api",
        action="store_true",
        help="Start FastAPI server + Cyberpunk Web Console.",
    )
    parser.add_argument(
        "--host",
        default="",
        help="Override API bind host (with `--api`).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Override API bind port (with `--api`).",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="Use lightweight Rich streaming CLI instead of full-screen Textual TUI.",
    )
    parser.add_argument(
        "--install-tools",
        action="store_true",
        help="With `mia doctor`, download missing `rg`/`rtk` binaries into ~/.mia/bin.",
    )
    parser.add_argument(
        "-v", "--version",
        action="store_true",
        help="Show MIA version, ~/.mia home path, and resolved workspace.",
    )
    return parser


def build_settings_from_args(ns: argparse.Namespace) -> Settings:
    """Bootstrap `~/.mia` when using default home and construct Settings with CLI overrides."""
    explicit_settings = (ns.settings_path or "").strip()
    if not explicit_settings:
        bootstrap_mia_home()

    overrides: dict[str, Any] = {}
    if explicit_settings:
        overrides["settings_path"] = str(Path(explicit_settings).expanduser().resolve())
    if ns.mcp_config_path:
        overrides["mcp_config_path"] = str(Path(ns.mcp_config_path).expanduser().resolve())
    if ns.mcp_loading:
        overrides["mcp_tool_loading"] = ns.mcp_loading
    if ns.model:
        overrides["model_name"] = ns.model
    if ns.effort:
        overrides["reasoning_effort"] = ns.effort
    if ns.style:
        overrides["output_style"] = ns.style
    if ns.dangerously_skip_permissions:
        overrides["permission_mode"] = "unrestricted"
    elif ns.permission_mode:
        overrides["permission_mode"] = normalize_permission_mode(ns.permission_mode)
    if ns.host:
        overrides["api_host"] = ns.host
    if ns.port and ns.port > 0:
        overrides["api_port"] = ns.port

    # Build once to read configured workspace, then pin resolved workspace if CLI --cwd passed
    base = Settings(**overrides)
    if ns.cwd:
        overrides["bash_workspace_dir"] = str(Path(ns.cwd).expanduser().resolve())
        base = Settings(**overrides)
    return base


async def run_print_mode(
    settings: Settings,
    prompt_text: str,
    *,
    resume_selector: str = "",
    output_format: str = "text",
) -> int:
    """Headless non-interactive execution (`mia -p "..."`) modeled after `claude -p`."""
    from app.factory import build_agent

    # Silence noisy library logs in print mode so stdout stays clean for piping
    import logging

    logging.basicConfig(level=logging.WARNING, force=True)

    agent = await build_agent(settings)
    conv_id = str(uuid.uuid4())
    try:
        if resume_selector:
            resolved = await agent._memory.sqlite.resolve_conversation(resume_selector)
            if resolved:
                restored = await agent._memory.restore_conversation(resolved["id"])
                if restored:
                    conv_id = restored["id"]

        if agent.commands and agent.commands.is_command(prompt_text):
            cmd_res = await agent.commands.execute(prompt_text, conv_id)
            if output_format == "json":
                print(json.dumps(cmd_res.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(cmd_res.message)
            return 0 if cmd_res.ok else 1

        reply = await agent.run(user_message=prompt_text, conversation_id=conv_id)
        answer = reply.content or ""

        if output_format == "json":
            payload = {
                "response": answer,
                "conversation_id": conv_id,
                "model": settings.resolved_model(),
                "permission_mode": agent.get_permission_mode(),
                "effort": agent.get_reasoning_effort(),
                "output_style": agent.get_output_style(),
                "workspace_dir": agent.workspace_dir,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(answer)
        return 0
    finally:
        # Allow fire-and-forget SQLite persistence a brief beat before tearing down
        await asyncio.sleep(0.05)
        await agent.shutdown()


def run_doctor(settings: Settings, *, install_tools: bool = False) -> int:
    """Diagnostic health check (`mia doctor`): paths, unified JSON, CLI accelerators, MCP, and macOS TCC."""
    from app.tools.bin_resolver import (
        get_mia_bin_dir,
        get_platform_tag,
        install_managed_tool,
        probe_cli_accelerators,
    )

    mia_home = get_mia_home()
    ws = settings.resolved_workspace_dir()
    perm_check = check_workspace_access(ws)

    print(f"MIA Doctor v{MIA_VERSION}")
    print("=" * 56)
    print(f"Install Root (APP_ROOT) : {APP_ROOT}")
    print(f"User Home    (MIA_HOME) : {mia_home}")
    print(f"Managed Bin  (~/.mia/bin): {get_mia_bin_dir(mia_home)} ({get_platform_tag()})")
    print(f"Active Workspace        : {ws} ({display_short_path(ws)})")
    print(f"Unified Settings JSON   : {settings.settings_path} ({'OK' if Path(settings.settings_path).is_file() else 'will auto-init'})")
    print(f"MCP Config JSON         : {settings.mcp_config_path} ({'OK' if Path(settings.mcp_config_path).is_file() else 'none'})")
    print(f"LLM Provider / Model    : {settings.llm_provider} / {settings.resolved_model()}")
    if settings.openai_base_url:
        print(f"OpenAI Base URL         : {settings.openai_base_url}")
    has_key = bool(settings.openai_api_key if settings.llm_provider == "openai" else settings.anthropic_api_key)
    print(f"API Key Configured      : {'YES' if has_key else 'NO (set in ~/.mia/.env)'}")
    print(f"Permission Tier         : {settings.permission_mode}")
    print(f"Output Style            : {settings.output_style}")
    print(f"MCP Loading Mode        : {settings.mcp_tool_loading}")
    print(f"RTK Bash Optimizer      : {'ON' if getattr(settings, 'rtk_enabled', True) else 'OFF'}")
    print(f"Tool Hooks Bus          : {'ON' if getattr(settings, 'hooks_enabled', True) else 'OFF'}")

    if install_tools:
        print("\nInstalling Missing CLI Accelerators -> ~/.mia/bin")
        print("-" * 56)
        for tool_name in ("rg", "rtk"):
            ok, msg = install_managed_tool(tool_name, mia_home=mia_home)
            badge = "OK " if ok else "ERR"
            print(f"  [{badge}] {tool_name:<4} {msg}")

    # CLI Accelerators & Hooks summary
    accel = probe_cli_accelerators(mia_home=mia_home)
    print("\nCLI Accelerators & Hooks")
    print("-" * 56)
    missing_managed: list[str] = []
    for tool_name in ("rg", "rtk", "grep"):
        item = accel[tool_name]
        if item["path"]:
            ver = f"  ({item['version']})" if item["version"] else ""
            print(f"  {tool_name:<5} [{item['source']:<7}] {item['path']}{ver}")
        else:
            fallback = "falls back to grep/Python regex" if tool_name == "rg" else (
                "fail-open (native compact grep still active)" if tool_name == "rtk" else "falls back to Python regex"
            )
            print(f"  {tool_name:<5} [missing] {fallback}")
            if tool_name in ("rg", "rtk"):
                missing_managed.append(tool_name)
    if missing_managed and not install_tools:
        print(f"  Tip: run `mia doctor --install-tools` to install {', '.join(missing_managed)} into ~/.mia/bin.")

    # Configured hooks count from settings.json (0ms static inspect, supports named-plugin & aliases)
    cfg_file = Path(settings.settings_path)
    if cfg_file.is_file():
        try:
            from app.hooks.manager import ALL_HOOK_EVENTS, parse_hooks_config

            raw_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            hooks_cfg = raw_cfg.get("hooks", {}) if isinstance(raw_cfg, dict) else {}
            if isinstance(hooks_cfg, dict):
                parsed_hooks = parse_hooks_config(hooks_cfg)
                summary_parts = [
                    f"{ev}={sum(len(g.hooks) for g in parsed_hooks.get(ev, []))}"
                    for ev in ALL_HOOK_EVENTS
                ]
                print(f"  hooks           {', '.join(summary_parts)}")
        except Exception:
            pass

    # MCP summary without spawning processes (fast 0ms check)
    mcp_file = Path(settings.mcp_config_path)
    if mcp_file.is_file():
        try:
            raw = json.loads(mcp_file.read_text(encoding="utf-8"))
            srvs = raw.get("mcpServers", {}) if isinstance(raw, dict) else {}
            enabled_cnt = sum(
                1 for v in srvs.values()
                if isinstance(v, dict) and v.get("enabled", not bool(v.get("disabled", False)))
            )
            print(f"MCP Servers Configured  : {len(srvs)} total ({enabled_cnt} enabled)")
        except Exception as e:
            print(f"MCP Servers Configured  : ERROR parsing JSON ({e})")

    # macOS TCC & workspace check
    print("\nWorkspace & macOS TCC Check")
    print("-" * 56)
    print(f"Platform                : {'macOS (Darwin)' if is_macos() else sys.platform}")
    if is_macos():
        print(f"Host Terminal (TCC)     : {detect_host_terminal()}")
    print(f"Workspace Readable      : {'YES' if perm_check.readable else 'NO — BLOCKED'}")
    if perm_check.protected_label:
        print(f"Protected Folder Notice : {perm_check.protected_label} (受 macOS TCC 保护)")
    if perm_check.broad_caution:
        print(
            "Trust Scope Notice      : 当前工作区为家目录/下载目录；只读模式完全安全，"
            "切写入模式时建议用 `mia --cwd <项目路径>` 限定范围。"
        )
    if not perm_check.readable:
        print("\n[ACTION REQUIRED]")
        print(perm_check.guidance)
        return 1

    if is_macos():
        print(
            "\nmacOS TCC 提示：CLI 进程自动继承上述宿主终端的文件权限。\n"
            f"若访问 Desktop / Documents / Downloads 时遇到 Operation not permitted，请运行：\n"
            f"  open \"{MACOS_PRIVACY_FILES_URL}\"\n"
            f"或授予宿主终端完全磁盘访问权限：\n"
            f"  open \"{MACOS_PRIVACY_FDA_URL}\""
        )
    return 0


def run_config_subcommand(settings: Settings, sub_args: list[str]) -> int:
    """Direct CLI management of `~/.mia/settings.json` (`mia config show|path|get|set`)."""
    store = SettingsStore(path=settings.settings_path)
    store.ensure_initialized_sync(settings)

    action = sub_args[0].lower() if sub_args else "show"
    if action in ("show", "list"):
        print(f"# {store.path}")
        print(json.dumps(store.get_data(), ensure_ascii=False, indent=2))
        return 0
    if action == "path":
        print(store.path.resolve())
        return 0
    if action == "get":
        if len(sub_args) < 2:
            print("Usage: mia config get <dot.key>", file=sys.stderr)
            return 2
        val = store.get_dot(sub_args[1], "__MISSING__")
        if val == "__MISSING__":
            print(f"Key '{sub_args[1]}' not found in {store.path}", file=sys.stderr)
            return 1
        print(json.dumps(val, ensure_ascii=False, indent=2))
        return 0
    if action == "set":
        if len(sub_args) < 3:
            print("Usage: mia config set <dot.key> <value>", file=sys.stderr)
            return 2
        from app.commands.router import SlashCommandRouter

        key = sub_args[1]
        val = SlashCommandRouter._parse_config_value(" ".join(sub_args[2:]))
        if key == "permissions.mode":
            val = normalize_permission_mode(str(val))
        asyncio.run(store.set_dot(key, val))
        print(f"Saved {key} = {json.dumps(val, ensure_ascii=False)} -> {store.path}")
        return 0

    print("Usage: mia config [show|path|get <key>|set <key> <value>]", file=sys.stderr)
    return 2


def run_mcp_subcommand(settings: Settings, sub_args: list[str]) -> int:
    """Direct CLI management of `~/.mia/mcp_servers.json` (`mia mcp list|enable|disable|import|remove`)."""
    from app.mcp.manager import MCPManager

    mgr = MCPManager(config_path=settings.mcp_config_path, lazy_tools=(settings.mcp_tool_loading == "lazy"))
    action = sub_args[0].lower() if sub_args else "list"

    if action == "list":
        servers = mgr.list_servers()
        if not servers:
            print(f"No MCP servers configured in {settings.mcp_config_path}.")
            return 0
        print(f"MCP Servers ({settings.mcp_config_path}, mode={settings.mcp_tool_loading}):")
        for name, info in servers.items():
            badge = "ON " if info["enabled"] else "OFF"
            ep = f"{info['command']} {' '.join(info['args'])}".strip() if info["transport"] == "stdio" else info["url"]
            print(f"  [{badge}] {name:<22} ({info['transport']})  {ep}")
        return 0

    if action in ("enable", "disable"):
        if len(sub_args) < 2:
            print(f"Usage: mia mcp {action} <server_name>", file=sys.stderr)
            return 2
        target = mgr.resolve_server_name(sub_args[1]) or sub_args[1]
        if target not in mgr._configs:
            print(f"MCP server '{sub_args[1]}' not found.", file=sys.stderr)
            return 1
        mgr._configs[target].enabled = action == "enable"
        mgr._save_config_atomic_sync()
        print(f"MCP server '{target}' -> {'enabled' if action == 'enable' else 'disabled'} ({settings.mcp_config_path})")
        return 0

    if action == "import":
        src = sub_args[1] if len(sub_args) >= 2 else "~/.gemini/config/mcp_config.json"
        imported = asyncio.run(mgr.import_from_file(src, default_enabled=True, overwrite=False, connect=False))
        print(f"Imported {len(imported)} MCP server(s) from {src} -> {settings.mcp_config_path}")
        return 0

    if action in ("remove", "rm"):
        if len(sub_args) < 2:
            print("Usage: mia mcp remove <server_name>", file=sys.stderr)
            return 2
        removed = asyncio.run(mgr.remove_server(sub_args[1]))
        if not removed:
            print(f"MCP server '{sub_args[1]}' not found.", file=sys.stderr)
            return 1
        print(f"Removed MCP server '{sub_args[1]}'.")
        return 0

    print("Usage: mia mcp [list|enable <name>|disable <name>|import [path]|remove <name>]", file=sys.stderr)
    return 2


def run_sessions_subcommand(settings: Settings, sub_args: list[str]) -> int:
    """List saved SQLite conversation sessions (`mia sessions [limit]`)."""
    from app.memory.sqlite_store import SQLiteStore

    limit = int(sub_args[0]) if sub_args and sub_args[0].isdigit() else 15

    async def _fetch() -> list[dict[str, Any]]:
        store = SQLiteStore(db_path=settings.db_path)
        await store.initialize()
        return await store.list_conversations(limit=max(1, min(100, limit)))

    sessions = asyncio.run(_fetch())
    if not sessions:
        print("No saved sessions yet.")
        return 0
    for idx, s in enumerate(sessions, 1):
        title = s.get("title") or "(untitled)"
        ts = str(s.get("updated_at") or "")[:19].replace("T", " ")
        print(f"{idx:>2}. {s['id'][:8]}  {title:<44} ({s.get('message_count', 0)} msgs, {ts})")
    return 0
