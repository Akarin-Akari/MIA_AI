"""Dual entry point: CLI (default) + FastAPI (--api flag).

Usage:
    python -m app.main          # CLI interactive mode
    python -m app.main --api    # FastAPI server mode

DI STRATEGY:
- API mode: Agent is stored on app.state.agent via lifespan context manager.
  Routes access it through request.app.state — NO module-level globals.
- CLI mode: Agent is created and used within cli_main() scope — no globals needed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager

from app.config import Settings


# ── CLI Mode ─────────────────────────────────────────────────────


async def _stream_cli_turn(console, agent, user_input: str, conv_id: str) -> None:
    """Render one streaming agent turn with explicit thinking, tool activity, and answer."""
    from rich.markdown import Markdown
    from rich.panel import Panel

    turn_start = time.perf_counter()
    in_thinking = False
    in_content = False
    think_started_at: float | None = None
    think_chars = 0
    streamed_content_parts: list[str] = []

    def close_thinking() -> None:
        nonlocal in_thinking, think_started_at, think_chars
        if not in_thinking:
            return
        elapsed = time.perf_counter() - (think_started_at or turn_start)
        console.print(f"\n[dim cyan]╰─ Thought for {elapsed:.1f}s ({think_chars} chars)[/dim cyan]")
        in_thinking = False
        think_started_at = None
        think_chars = 0

    def close_content() -> None:
        nonlocal in_content
        if in_content:
            console.print()
            in_content = False

    status = console.status("[bold cyan]Connecting to model...[/bold cyan]", spinner="dots")
    status.start()
    status_active = True

    def stop_status() -> None:
        nonlocal status_active
        if status_active:
            status.stop()
            status_active = False

    try:
        async for event in agent.run_stream(
            user_message=user_input,
            conversation_id=conv_id,
        ):
            if event.type == "thinking":
                stop_status()
                close_content()
                if not in_thinking:
                    step = event.data.get("iteration", 1)
                    label = f"Thinking (step {step})..." if step > 1 else "Thinking..."
                    console.print(f"\n[dim cyan]╭─ 💭 {label}[/dim cyan]")
                    in_thinking = True
                    think_started_at = time.perf_counter()
                    think_chars = 0
                think_chars += len(event.delta)
                console.print(event.delta, style="dim italic", end="", markup=False, highlight=False)
                console.file.flush()

            elif event.type == "tool_call":
                stop_status()
                close_thinking()
                close_content()
                tool_name = event.data.get("name", "unknown")
                tool_input = event.data.get("input", {})
                args_str = json.dumps(tool_input, ensure_ascii=False)
                if len(args_str) > 100:
                    args_str = args_str[:97] + "..."
                console.print(f"[cyan]⚙ Tool[/cyan] [bold]{tool_name}[/bold][dim]({args_str})[/dim]")

            elif event.type == "tool_result":
                ok = event.data.get("ok", True)
                preview = str(event.data.get("preview", "")).replace("\n", " ")
                if len(preview) > 120:
                    preview = preview[:117] + "..."
                mark = "[green]✓[/green]" if ok else "[red]✗[/red]"
                console.print(f"  {mark} [dim]{preview}[/dim]")

            elif event.type == "content":
                stop_status()
                close_thinking()
                if not in_content:
                    console.print("\n[bold purple]MIA[/bold purple] ❯ ", end="")
                    in_content = True
                streamed_content_parts.append(event.delta)
                console.print(event.delta, end="", markup=False, highlight=False)
                console.file.flush()

            elif event.type == "status":
                phase = event.data.get("phase")
                if phase == "verifying":
                    close_thinking()
                elif phase == "compacting":
                    stop_status()
                    close_thinking()
                    pct = event.data.get("percent", 92.0)
                    console.print(f"[bold yellow]⚡ Auto-compacting context ({pct:.1f}% >= 92%)...[/bold yellow]")

            elif event.type == "compact":
                stop_status()
                if event.data.get("compacted"):
                    bt = event.data.get("before_tokens", 0)
                    at = event.data.get("after_tokens", 0)
                    console.print(
                        f"[green]✓ Context compacted:[/green] [dim]{bt:,} → {at:,} tokens[/dim]"
                    )

            elif event.type == "revised":
                stop_status()
                close_thinking()
                close_content()
                revised_text = event.data.get("content", "")
                console.print(
                    Panel(
                        Markdown(revised_text),
                        title="[bold yellow]Self-Verifier Revised Answer[/bold yellow]",
                        border_style="yellow",
                    )
                )

            elif event.type == "error":
                stop_status()
                close_thinking()
                close_content()
                console.print(f"\n[bold red]Error:[/bold red] {event.data.get('message', 'Unknown error')}")

            elif event.type == "done":
                stop_status()
                close_thinking()
                close_content()
                final_content = event.data.get("content", "")
                if not streamed_content_parts and final_content and not event.data.get("revised"):
                    console.print("\n[bold purple]MIA[/bold purple] ❯")
                    console.print(Markdown(final_content))
                total_elapsed = time.perf_counter() - turn_start
                console.print(f"[dim]── Done in {total_elapsed:.1f}s ──[/dim]\n")
    finally:
        stop_status()


async def cli_main(
    settings: Settings,
    resume_last: bool = False,
    resume_target: str = "",
    initial_prompt: str = "",
) -> None:
    """Interactive CLI loop with streaming thinking, slash commands, and session resume."""
    from app.factory import build_agent
    from app.paths import display_short_path
    from app.security.macos_permissions import check_workspace_access
    from rich.console import Console
    from rich.markdown import Markdown
    from rich.panel import Panel

    console = Console()
    agent = await build_agent(settings)
    conv_id = str(uuid.uuid4())
    resumed_note = ""

    try:
        if resume_last or resume_target:
            selector = resume_target or "last"
            resolved = await agent._memory.sqlite.resolve_conversation(selector)
            if resolved:
                restored = await agent._memory.restore_conversation(resolved["id"])
                if restored:
                    conv_id = restored["id"]
                    resumed_note = (
                        f"\n**Resumed**: `{conv_id[:8]}` — {restored.get('title') or '(untitled)'} "
                        f"(`{restored.get('restored_messages', 0)}` msgs)"
                    )

        tools = [sp.name for sp in agent._tools.specs()]
        skills_count = len(agent.skills.list_skills()) if agent.skills else 0
        mcp_count = len(agent.mcp.list_servers()) if agent.mcp else 0
        ws_path = settings.resolved_workspace_dir()

        # Welcome banner
        welcome_text = (
            f"**Provider**: `{settings.llm_provider}` | **Model**: `{settings.resolved_model()}` | "
            f"**Effort**: `{agent.get_reasoning_effort()}` | **Perm**: `{agent.get_permission_mode()}`\n"
            f"**Workspace**: `{display_short_path(ws_path)}` | **Style**: `{agent.get_output_style()}`\n"
            f"**Tools**: `{', '.join(tools)}`\n"
            f"**Extensions**: `{skills_count}` skills, `{mcp_count}` MCP servers ({settings.mcp_tool_loading}) | "
            f"**Auto-Compact**: `{int(settings.auto_compact_threshold * 100)}%` of `{settings.context_window_tokens:,}`\n"
            f"**Session**: `{conv_id[:8]}...`{resumed_note}"
        )
        console.print(Panel(Markdown(welcome_text), title="[bold cyan]MIA Personal AI Agent[/bold cyan]", border_style="cyan"))

        perm_check = check_workspace_access(ws_path)
        if not perm_check.readable:
            console.print(Panel(perm_check.guidance, title="[bold red]macOS / Workspace Permission[/bold red]", border_style="red"))

        console.print("[dim]Type `/help` for slash commands (/effort, /perm, /config, /compact, /sessions, /resume, /mcp, /skills) or `quit` to exit.[/dim]\n")

        if initial_prompt:
            await _stream_cli_turn(console, agent, initial_prompt, conv_id)

        while True:
            effort_now = agent.get_reasoning_effort()
            prompt_str = f"[dim]{conv_id[:8]}|{effort_now}[/dim] [bold green]You[/bold green] ❯ "
            try:
                user_input = console.input(prompt_str).strip()
            except (EOFError, KeyboardInterrupt):
                console.print("\n[bold yellow]Goodbye![/bold yellow]")
                break

            if not user_input:
                continue
            if user_input.lower() in ("quit", "exit"):
                console.print("[bold yellow]Goodbye![/bold yellow]")
                break

            # Intercept unified /commands
            if agent.commands and agent.commands.is_command(user_input):
                cmd_result = await agent.commands.execute(user_input, conv_id)
                conv_id = cmd_result.conversation_id
                border = "cyan" if cmd_result.ok else "red"
                title = f"[bold {border}]{cmd_result.command or 'Command'}[/bold {border}]"
                console.print(Panel(Markdown(cmd_result.message), title=title, border_style=border))
                console.print()
                continue

            try:
                await _stream_cli_turn(console, agent, user_input, conv_id)
            except KeyboardInterrupt:
                console.print("\n[yellow]Generation interrupted.[/yellow]\n")
    finally:
        await agent.shutdown()


# ── API Mode ─────────────────────────────────────────────────────


def api_main(settings: Settings) -> None:
    """Start FastAPI server with uvicorn.

    Agent is injected via app.state.agent using lifespan context manager —
    NOT module-level globals. Routes access via request.app.state.
    """
    import uvicorn
    from fastapi import FastAPI

    from app.api.routes import router

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Lifespan handler: build agent on startup, cleanup on shutdown."""
        from app.factory import build_agent

        agent = await build_agent(settings)
        app.state.agent = agent
        logger = logging.getLogger(__name__)
        logger.info("Agent initialized and stored on app.state")
        yield
        # Cleanly close MCP child processes and resources
        logger.info("Shutting down agent")
        await agent.shutdown()

    app = FastAPI(
        title="Personal AI Agent",
        description="AI Agent with Tool Use, Memory & Self-Verification",
        version="0.1.0",
        lifespan=lifespan,
    )

    # CORS for local development
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Serve frontend — register root route BEFORE API router
    from pathlib import Path
    static_dir = Path(__file__).parent.parent / "static"
    if static_dir.exists():
        from fastapi.responses import FileResponse

        @app.get("/", include_in_schema=False)
        async def root():
            """Serve chat frontend."""
            return FileResponse(static_dir / "index.html")

    app.include_router(router)

    uvicorn.run(app, host=settings.api_host, port=settings.api_port, log_level=settings.log_level.lower())


# ── Entrypoint ───────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> None:
    """Main entrypoint (`mia` / `python agent.py`) supporting Claude-Code-style flags & subcommands."""
    from app.cli.commands import (
        MIA_VERSION,
        SUBCOMMANDS,
        build_cli_parser,
        build_settings_from_args,
        run_config_subcommand,
        run_doctor,
        run_mcp_subcommand,
        run_print_mode,
        run_sessions_subcommand,
    )
    from app.paths import display_short_path, get_mia_home

    parser = build_cli_parser()
    ns = parser.parse_args(argv)

    if ns.version:
        settings = build_settings_from_args(ns)
        ws = settings.resolved_workspace_dir()
        print(f"mia v{MIA_VERSION}")
        print(f"  home     : {get_mia_home()}")
        print(f"  settings : {settings.settings_path}")
        print(f"  workspace: {ws} ({display_short_path(ws)})")
        return

    settings = build_settings_from_args(ns)

    # Dispatch explicit management subcommands (when NOT in `-p/--print` mode)
    pos = list(ns.args or [])
    if not ns.print_mode and pos and pos[0].lower() in SUBCOMMANDS:
        sub = pos[0].lower()
        sub_args = pos[1:]
        if sub == "doctor":
            sys.exit(run_doctor(settings, install_tools=bool(ns.install_tools)))
        if sub == "config":
            sys.exit(run_config_subcommand(settings, sub_args))
        if sub == "mcp":
            sys.exit(run_mcp_subcommand(settings, sub_args))
        if sub == "sessions":
            sys.exit(run_sessions_subcommand(settings, sub_args))

    # API server mode (`mia --api`)
    if ns.api:
        logging.basicConfig(
            level=getattr(logging, settings.log_level.upper(), logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
        api_main(settings)
        return

    resume_selector = ns.resume or ("last" if ns.continue_last else "")
    prompt_text = " ".join(pos).strip()

    # Non-interactive headless mode (`mia -p "..."` or piped stdin)
    if ns.print_mode:
        if not prompt_text and not sys.stdin.isatty():
            prompt_text = sys.stdin.read().strip()
        if not prompt_text:
            print("Error: `-p/--print` requires a prompt argument or piped stdin.", file=sys.stderr)
            sys.exit(2)
        code = asyncio.run(
            run_print_mode(
                settings,
                prompt_text,
                resume_selector=resume_selector,
                output_format=ns.output_format,
            )
        )
        sys.exit(code)

    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    if is_tty and not ns.plain:
        from app.cli.tui import run_tui

        run_tui(
            settings,
            resume_last=bool(resume_selector),
            resume_target=resume_selector,
            initial_prompt=prompt_text,
        )
        return

    # Fallback / --plain mode: lightweight Rich streaming CLI
    from rich.logging import RichHandler

    cli_level = getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=cli_level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(rich_tracebacks=True, markup=True)],
    )
    if cli_level > logging.DEBUG:
        for noisy in (
            "httpx",
            "httpx2",
            "httpcore",
            "httpcore2",
            "openai",
            "anthropic",
            "app.agent.core",
        ):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    asyncio.run(
        cli_main(
            settings,
            resume_last=bool(resume_selector),
            resume_target=resume_selector,
            initial_prompt=prompt_text,
        )
    )


if __name__ == "__main__":
    main()
