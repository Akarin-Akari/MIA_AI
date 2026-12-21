"""Tests for global `mia` CLI flags, three-tier path decoupling (~/.mia), and macOS TCC diagnostics."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.cli.commands import (
    build_cli_parser,
    build_settings_from_args,
    run_config_subcommand,
    run_doctor,
    run_mcp_subcommand,
)
from app.paths import (
    APP_ROOT,
    bootstrap_mia_home,
    display_short_path,
    get_mia_home,
    resolve_prompt_file,
    resolve_workspace_dir,
)
from app.security.macos_permissions import (
    check_workspace_access,
    classify_protected_macos_path,
    detect_host_terminal,
    is_broad_home_or_downloads,
)
from app.security.permissions import normalize_permission_mode


def test_workspace_resolution_defaults_to_home_from_source_root_and_cwd_elsewhere(tmp_path: Path) -> None:
    # 1. Launched inside MIA source root without --cwd -> defaults to user home directory (~)
    assert resolve_workspace_dir(current_cwd=APP_ROOT) == Path.home().resolve()

    # 2. Launched in any external project folder -> uses that current working directory
    proj = tmp_path / "my-project"
    proj.mkdir()
    assert resolve_workspace_dir(current_cwd=proj) == proj.resolve()

    # 3. Explicit --cwd always wins (even if pointing to APP_ROOT)
    assert resolve_workspace_dir(explicit_cwd=str(APP_ROOT), current_cwd=proj) == APP_ROOT
    assert resolve_workspace_dir(explicit_cwd=str(proj), current_cwd=APP_ROOT) == proj.resolve()

    # 4. Configured "." does not pin to source root
    assert resolve_workspace_dir(configured_dir=".", current_cwd=APP_ROOT) == Path.home().resolve()


def test_bootstrap_mia_home_and_prompt_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "mia-home"
    monkeypatch.setenv("MIA_HOME", str(fake_home))

    assert get_mia_home() == fake_home.resolve()
    bootstrap_mia_home(fake_home)

    # Default seed rules & styles copied into user home without touching source tree
    assert (fake_home / "rules" / "01-engineering-discipline.md").is_file()
    assert (fake_home / "styles" / "mia-miao.md").is_file()
    assert (fake_home / "memory").is_dir()

    # Prompt resolution falls back cleanly to APP_ROOT/prompts/system.md
    prompt_path = resolve_prompt_file("system.md", memory_dir=fake_home / "memory")
    assert prompt_path is not None
    assert prompt_path.resolve() == (APP_ROOT / "prompts" / "system.md").resolve()

    # User override in ~/.mia/prompts/system.md takes precedence when created
    custom_prompt = fake_home / "prompts" / "system.md"
    custom_prompt.parent.mkdir(parents=True, exist_ok=True)
    custom_prompt.write_text("# Custom User Prompt\n", encoding="utf-8")
    assert resolve_prompt_file("system.md", memory_dir=fake_home / "memory") == custom_prompt.resolve()


def test_claude_code_permission_aliases_and_cli_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home-mia"
    monkeypatch.setenv("MIA_HOME", str(fake_home))
    target_ws = tmp_path / "target-ws"
    target_ws.mkdir()

    assert normalize_permission_mode("plan") == "readonly"
    assert normalize_permission_mode("acceptEdits") == "workspace-write"
    assert normalize_permission_mode("auto") == "full-audited"
    assert normalize_permission_mode("bypassPermissions") == "unrestricted"

    parser = build_cli_parser()
    ns = parser.parse_args([
        "--cwd", str(target_ws),
        "--permission-mode", "acceptEdits",
        "--effort", "high",
        "--style", "concise-geek",
        "--mcp-loading", "lazy",
        "-p", "hello world",
        "--output-format", "json",
    ])
    assert ns.print_mode is True
    assert ns.output_format == "json"
    assert ns.args == ["hello world"]

    s = build_settings_from_args(ns)
    assert s.resolved_workspace_dir() == target_ws.resolve()
    assert s.permission_mode == "workspace-write"
    assert s.reasoning_effort == "high"
    assert s.output_style == "concise-geek"
    assert s.mcp_tool_loading == "lazy"

    # --dangerously-skip-permissions maps to unrestricted
    ns_yolo = parser.parse_args(["--dangerously-skip-permissions"])
    s_yolo = build_settings_from_args(ns_yolo)
    assert s_yolo.permission_mode == "unrestricted"

    # Explicit `--cwd <APP_ROOT>` must be honored (not silently redirected to ~)
    ns_app = parser.parse_args(["--cwd", str(APP_ROOT)])
    s_app = build_settings_from_args(ns_app)
    assert s_app.resolved_workspace_dir() == APP_ROOT


def test_cli_subcommands_doctor_config_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    fake_home = tmp_path / "cli-mia"
    monkeypatch.setenv("MIA_HOME", str(fake_home))
    ws = tmp_path / "proj"
    ws.mkdir()

    parser = build_cli_parser()
    ns = parser.parse_args(["--cwd", str(ws)])
    settings = build_settings_from_args(ns)

    assert run_doctor(settings) == 0
    doc_out = capsys.readouterr().out
    assert "MIA Doctor" in doc_out
    assert str(ws.resolve()) in doc_out

    assert run_config_subcommand(settings, ["set", "permissions.mode", "acceptEdits"]) == 0
    assert run_config_subcommand(settings, ["get", "permissions.mode"]) == 0
    cfg_out = capsys.readouterr().out
    assert "workspace-write" in cfg_out

    # Test MCP subcommand list & toggle without launching real subprocesses
    mcp_file = Path(settings.mcp_config_path)
    mcp_file.write_text(
        json.dumps({"mcpServers": {"DemoSrv": {"command": "echo", "args": ["ok"], "enabled": True}}}),
        encoding="utf-8",
    )
    assert run_mcp_subcommand(settings, ["list"]) == 0
    assert "DemoSrv" in capsys.readouterr().out
    assert run_mcp_subcommand(settings, ["disable", "demosrv"]) == 0
    updated = json.loads(mcp_file.read_text(encoding="utf-8"))
    assert updated["mcpServers"]["DemoSrv"]["enabled"] is False


def test_macos_tcc_permission_diagnostics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    assert detect_host_terminal() == "iTerm2"

    home = Path.home().resolve()
    assert classify_protected_macos_path(home / "Desktop" / "sub") == "桌面 (Desktop)"
    assert classify_protected_macos_path(home / "Documents") == "文稿 (Documents)"
    assert classify_protected_macos_path(home / "Downloads") == "下载 (Downloads)"
    assert is_broad_home_or_downloads(home) is True
    assert is_broad_home_or_downloads(tmp_path) is False
    assert display_short_path(home) == "~"

    # Simulate macOS TCC EPERM error on workspace scandir
    ws = tmp_path / "protected"
    ws.mkdir()
    with patch("app.security.macos_permissions.is_macos", return_value=True), patch(
        "os.scandir", side_effect=PermissionError(errno.EPERM, "Operation not permitted")
    ):
        res = check_workspace_access(ws)
    assert res.readable is False
    assert "隐私与安全性" in res.guidance
    assert "iTerm2" in res.guidance
