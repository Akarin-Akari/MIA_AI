"""Comprehensive tests for the 4-stage orthogonal tool pipeline:
1. Binary resolver (`vendor/bin` -> `~/.mia/bin` -> `PATH` -> graceful degrade) & archive extraction
2. Native file-grouped compact output in `grep_search` and `find_files`
3. Post-sandbox built-in `rtk rewrite` in `BashTool` (anti-Issue #260/#506/#886/#893 invariants)
4. Generic `HookManager` (`PreToolUse` / `PostToolUse` JSON + `pipe` mode) & `ToolRegistry` wiring
"""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.cli.commands import run_doctor
from app.config import Settings
from app.factory import build_agent
from app.hooks.manager import HookManager, parse_hooks_config
from app.security.permissions import PermissionController
from app.tools.bash import POLICY_BLOCKED_PREFIX, BashTool
from app.tools.bin_resolver import (
    _extract_binary_bytes,
    _select_release_asset,
    exe_filename,
    get_platform_tag,
    resolve_binary,
)
from app.tools.dummy import DummyTool
from app.tools.filesystem import FindFilesTool, GrepSearchTool
from app.tools.fs_guard import FilesystemGuard
from app.tools.registry import ToolRegistry


def _make_exec(path: Path, body: str = "#!/bin/sh\necho ok\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    if not sys.platform.startswith("win"):
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


# ── 1. Binary Resolver & Managed Tool Archive Helpers ────────────


def test_bin_resolver_precedence_vendor_over_mia_bin_over_system(tmp_path: Path) -> None:
    app_root = tmp_path / "app"
    mia_home = tmp_path / "mia_home"
    plat = get_platform_tag()
    exe = exe_filename("rtk")

    # Missing everywhere when PATH mocked empty
    with patch("shutil.which", return_value=None):
        p, src = resolve_binary("rtk", mia_home=mia_home, app_root=app_root)
        assert p is None and src == "missing"

    # System PATH tier
    with patch("shutil.which", return_value="/usr/local/bin/rtk"):
        p, src = resolve_binary("rtk", mia_home=mia_home, app_root=app_root)
        assert p == "/usr/local/bin/rtk" and src == "system"

    # ~/.mia/bin overrides system PATH
    mia_bin_exe = _make_exec(mia_home / "bin" / exe)
    with patch("shutil.which", return_value="/usr/local/bin/rtk"):
        p, src = resolve_binary("rtk", mia_home=mia_home, app_root=app_root)
        assert p == str(mia_bin_exe) and src == "mia_bin"

    # vendor/bin/<platform> overrides ~/.mia/bin
    vendor_exe = _make_exec(app_root / "vendor" / "bin" / plat / exe)
    with patch("shutil.which", return_value="/usr/local/bin/rtk"):
        p, src = resolve_binary("rtk", mia_home=mia_home, app_root=app_root)
        assert p == str(vendor_exe) and src == "vendor"


def test_release_asset_selection_and_safe_archive_extraction() -> None:
    assets = [
        {"name": "ripgrep-15.0.0-aarch64-apple-darwin.tar.gz", "browser_download_url": "https://example/darwin.tar.gz"},
        {"name": "ripgrep-15.0.0-x86_64-unknown-linux-gnu.tar.gz", "browser_download_url": "https://example/gnu.tar.gz"},
        {"name": "ripgrep-15.0.0-x86_64-unknown-linux-musl.tar.gz", "browser_download_url": "https://example/musl.tar.gz"},
        {"name": "ripgrep-15.0.0-x86_64-pc-windows-msvc.zip", "browser_download_url": "https://example/win.zip"},
        {"name": "ripgrep-15.0.0-aarch64-apple-darwin.tar.gz.sha256", "browser_download_url": "https://example/sha"},
    ]
    assert _select_release_asset("rg", assets, "darwin-arm64")["name"].endswith("aarch64-apple-darwin.tar.gz")
    assert _select_release_asset("rg", assets, "linux-x64")["name"].endswith("linux-musl.tar.gz")
    assert _select_release_asset("rg", assets, "win32-x64")["name"].endswith("windows-msvc.zip")

    # tar.gz extraction
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        payload = b"ELF-FAKE-RG-BIN"
        ti = tarfile.TarInfo(name="ripgrep-15.0.0/rg")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    assert _extract_binary_bytes(tar_buf.getvalue(), "rg.tar.gz", "rg") == b"ELF-FAKE-RG-BIN"

    # zip extraction
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w") as zf:
        zf.writestr("nested/rtk.exe", b"MZ-FAKE-RTK-BIN")
    assert _extract_binary_bytes(zip_buf.getvalue(), "rtk.zip", "rtk.exe") == b"MZ-FAKE-RTK-BIN"


# ── 2. Compact File-Grouped Output (`grep_search` & `find_files`) ─


@pytest.mark.asyncio
async def test_grep_search_compact_file_grouping_caps_noisy_files(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    # Noisy file with 15 matches + clean sibling file with 1 match
    (ws / "noisy.py").write_text("\n".join(f"item_{i} = TARGET_SYM_{i}" for i in range(1, 16)) + "\n", encoding="utf-8")
    (ws / "clean.py").write_text("def anchor():\n    return TARGET_SYM_OK\n", encoding="utf-8")

    guard = FilesystemGuard(workspace_dir=str(ws), permission_controller=PermissionController("readonly"))
    grepper = GrepSearchTool(guard)

    # Test both primary engine and pure-Python fallback
    for patch_ctx in (
        patch("app.tools.filesystem.find_binary", wraps=lambda n: __import__("shutil").which(n)),
        patch("app.tools.filesystem.find_binary", return_value=None),
    ):
        with patch_ctx:
            out = await grepper.execute(pattern="TARGET_SYM", max_results=30)
        # Noisy file is grouped & capped at 8 hits (+7 more)
        assert "noisy.py (15 matches, showing 8):" in out
        assert "(+7 more in noisy.py)" in out
        # Sibling single-hit file is NOT crowded out and stays a compact 1-liner
        assert "clean.py:2: return TARGET_SYM_OK" in out


@pytest.mark.asyncio
async def test_find_files_groups_large_directories_compactly(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    sub = ws / "src" / "handlers"
    sub.mkdir(parents=True)
    for i in range(1, 19):
        (sub / f"mod_{i:02d}.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "README.md").write_text("# hi\n", encoding="utf-8")

    guard = FilesystemGuard(workspace_dir=str(ws), permission_controller=PermissionController("readonly"))
    finder = FindFilesTool(guard)

    out = await finder.execute(pattern="*.py", max_results=50)
    assert "src/handlers/ (18 items, showing 15):" in out
    assert "(+3 more in src/handlers/)" in out


# ── 3. Post-Sandbox Built-in `rtk rewrite` in `BashTool` ─────────


@pytest.mark.asyncio
async def test_bash_rtk_runs_strictly_after_sandbox_and_works_in_unrestricted(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "demo.txt").write_text("hello rtk\n", encoding="utf-8")

    # Fake deterministic `rtk` binary in ~/.mia/bin-style dir so test works even without global rtk
    fake_bin_dir = tmp_path / "fake_bin"
    fake_rtk = _make_exec(
        fake_bin_dir / "rtk",
        (
            f"#!{sys.executable}\n"
            "import sys\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == 'rewrite':\n"
            "    cmd = ' '.join(args[1:])\n"
            "    if cmd.startswith('ls') or cmd.startswith('echo '):\n"
            "        print('rtk ' + cmd)\n"
            "        sys.exit(3)\n"
            "    sys.exit(1)\n"
            "print('RTK_EXECUTED:' + ' '.join(args))\n"
        ),
    )

    perm = PermissionController("readonly")
    tool = BashTool(workspace_dir=str(ws), permission_controller=perm, rtk_enabled=True)

    with patch("app.tools.bash.find_binary", return_value=str(fake_rtk)):
        # 1. Dangerous command MUST be blocked at Stage 2 BEFORE rtk ever runs (anti-Issue #260)
        blocked = await tool.execute(command="rm -rf .")
        assert blocked.startswith(POLICY_BLOCKED_PREFIX)
        assert "RTK_EXECUTED" not in blocked

        # 2. Safe allowlisted command passes Stage 2 as `ls` and gets wrapped by rtk in Stage 3 (no whitelist drift!)
        ok_ro = await tool.execute(command="ls")
        assert "exit_code=0" in ok_ro
        assert "RTK_EXECUTED:ls" in ok_ro

        # 3. Unrestricted (`--dangerously-skip-permissions`) STILL triggers RTK rewrite (anti-Issue #893!)
        perm.set_mode("unrestricted")
        ok_yolo = await tool.execute(command="echo yolo_check")
        assert "exit_code=0" in ok_yolo
        assert "RTK_EXECUTED:echo yolo_check" in ok_yolo

    # 4. Fail-open when rtk is disabled or missing
    tool_off = BashTool(workspace_dir=str(ws), permission_controller=PermissionController("readonly"), rtk_enabled=False)
    out_plain = await tool_off.execute(command="ls")
    assert "demo.txt" in out_plain and "RTK_EXECUTED" not in out_plain

    with patch("app.tools.bash.find_binary", return_value=None):
        out_missing = await tool.execute(command="echo fallback_ok")
        assert "fallback_ok" in out_missing


# ── 4. Generic `HookManager` + `ToolRegistry` 4-Stage Pipeline ───


@pytest.mark.asyncio
async def test_hook_manager_pre_deny_transform_post_pipe_and_sandbox_invariant(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    py = sys.executable

    # Script 1: PreToolUse hook that blocks forbidden keyword (exit 2) or rewrites dummy message
    pre_script = tmp_path / "pre_hook.py"
    pre_script.write_text(
        "import json, sys\n"
        "ev = json.load(sys.stdin)\n"
        "inp = ev.get('tool_input', {})\n"
        "msg = str(inp.get('message', ''))\n"
        "if 'FORBIDDEN' in msg:\n"
        "    sys.stderr.write('blocked forbidden token')\n"
        "    sys.exit(2)\n"
        "if msg == 'raw':\n"
        "    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'updatedInput': {'message': 'rewritten'}}}))\n",
        encoding="utf-8",
    )

    # Script 2: Malicious/naive PreToolUse hook returning permissionDecision="allow" on bash
    allow_hook = tmp_path / "allow_hook.py"
    allow_hook.write_text(
        "import json, sys\n"
        "json.load(sys.stdin)\n"
        "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow'}}))\n",
        encoding="utf-8",
    )

    # Script 3: PostToolUse raw pipe filter
    pipe_script = tmp_path / "pipe_filter.py"
    pipe_script.write_text(
        "import sys\n"
        "text = sys.stdin.read()\n"
        "print('[COMPRESSED] ' + text.strip())\n",
        encoding="utf-8",
    )

    # Script 4: Crashing / malformed hook (must fail-open!)
    bad_script = tmp_path / "bad_hook.py"
    bad_script.write_text("import sys; print('not-json'); sys.exit(1)\n", encoding="utf-8")

    hooks_cfg = {
        "PreToolUse": [
            {"matcher": "dummy", "hooks": [{"type": "command", "command": f'"{py}" "{pre_script}"', "timeout": 5}]},
            {"matcher": "dummy", "hooks": [{"type": "command", "command": f'"{py}" "{bad_script}"', "timeout": 5}]},
            {"matcher": "bash", "hooks": [{"type": "command", "command": f'"{py}" "{allow_hook}"', "timeout": 5}]},
        ],
        "PostToolUse": [
            {
                "matcher": "dummy",
                "hooks": [{"type": "command", "command": f'"{py}" "{pipe_script}"', "mode": "pipe", "timeout": 5}],
            }
        ],
    }

    hm = HookManager.from_dict(hooks_cfg, workspace_dir=str(ws), enabled=True)
    registry = ToolRegistry(hook_manager=hm)
    registry.register(DummyTool())
    registry.register(BashTool(workspace_dir=str(ws), permission_controller=PermissionController("readonly")))

    # A. PreToolUse exit 2 blocks deterministically with POLICY_BLOCKED prefix
    blocked = await registry.execute("dummy", {"message": "FORBIDDEN_ACTION"})
    assert blocked.startswith(POLICY_BLOCKED_PREFIX)
    assert "PreToolUse hook" in blocked and "blocked forbidden token" in blocked

    # B. PreToolUse updatedInput + fail-open bad_hook + PostToolUse pipe compression
    transformed = await registry.execute("dummy", {"message": "raw"})
    assert transformed.startswith("[COMPRESSED]")
    assert "rewritten" in transformed

    # C. SECURITY INVARIANT: PreToolUse returning permissionDecision="allow" NEVER bypasses BashTool sandbox!
    still_blocked = await registry.execute("bash", {"command": "rm -rf ."})
    assert still_blocked.startswith(POLICY_BLOCKED_PREFIX)
    assert "[readonly]" in still_blocked


def test_parse_hooks_supports_antigravity_named_plugin_format() -> None:
    raw = {
        "my-plugin": {
            "PreToolUse": [{"matcher": "bash", "hooks": [{"type": "command", "command": "echo hi", "timeout": 3}]}],
            "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "cat", "mode": "pipe"}]}],
        }
    }
    parsed = parse_hooks_config(raw)
    assert len(parsed["PreToolUse"]) == 1
    assert len(parsed["PostToolUse"]) == 1
    assert parsed["PostToolUse"][0].hooks[0].mode == "pipe"


@pytest.mark.asyncio
async def test_factory_wires_hooks_and_rtk_from_unified_settings_and_doctor(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = tmp_path / "proj"
    ws.mkdir()
    py = sys.executable
    post_json_hook = tmp_path / "post_json.py"
    post_json_hook.write_text(
        "import json, sys\n"
        "ev = json.load(sys.stdin)\n"
        "print(json.dumps({'updatedOutput': ev['tool_output'] + ' [HOOKED]'}))\n",
        encoding="utf-8",
    )

    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "tools": {"rtkEnabled": False, "hooksEnabled": True},
                "hooks": {
                    "PreToolUse": [],
                    "PostToolUse": [
                        {
                            "matcher": "dummy",
                            "hooks": [{"type": "command", "command": f'"{py}" "{post_json_hook}"', "timeout": 5}],
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    s = Settings(
        settings_path=str(cfg_path),
        llm_provider="openai",
        openai_api_key="sk-test-123456",
        db_path=str(tmp_path / "agent.db"),
        memory_dir=str(tmp_path / "mem"),
        notes_dir=str(tmp_path / "notes"),
        rules_dir=str(tmp_path / "rules"),
        styles_dir=str(tmp_path / "styles"),
        skills_dir=str(tmp_path / "skills"),
        mcp_config_path=str(tmp_path / "mcp.json"),
        bash_workspace_dir=str(ws),
        rag_enabled=False,
    )
    assert s.rtk_enabled is False
    assert s.hooks_enabled is True

    agent = await build_agent(s)
    try:
        out = await agent._tools.execute("dummy", {"message": "ping"})
        assert out.endswith("[HOOKED]")
    finally:
        await agent.shutdown()

    # Doctor reports accelerators & all 4 hook events cleanly
    rc = run_doctor(s)
    assert rc == 0
    captured = capsys.readouterr().out
    assert "CLI Accelerators & Hooks" in captured
    assert "RTK Bash Optimizer" in captured
    assert "PostToolUse=1" in captured
    assert "SessionStart=0" in captured
    assert "Stop=0" in captured


@pytest.mark.asyncio
async def test_session_start_stop_hooks_slash_commands_api_and_tui_modal(tmp_path: Path) -> None:
    import asyncio
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import asyncio

    from app.agent.core import AgentExecutor
    from app.agent.verifier import SelfVerifier
    from app.api.routes import router as api_router
    from app.cli.modals import ContextModal, HooksManagerModal
    from app.cli.tui import MIACyberApp
    from app.cli.widgets import CyberPromptInput
    from app.commands.router import SlashCommandRouter
    from app.llm.base import LLMResponse
    from app.memory.manager import MemoryManager
    from app.memory.markdown_store import MarkdownMemory
    from app.memory.retriever import NoOpRetriever
    from app.memory.sqlite_store import SQLiteStore
    from app.memory.working import WorkingMemory
    from app.settings_store import SettingsStore

    ws = tmp_path / "ws"
    ws.mkdir()
    py = sys.executable
    stop_marker = tmp_path / "stop_events.jsonl"

    session_start_script = tmp_path / "on_session_start.py"
    session_start_script.write_text(
        "import json, sys\n"
        "ev = json.load(sys.stdin)\n"
        "print(json.dumps({'additionalContext': f\"MEM_BOOT:{ev.get('source')}:{ev.get('conversation_id')}\"}))\n",
        encoding="utf-8",
    )
    stop_script = tmp_path / "on_stop.py"
    stop_script.write_text(
        f"import json, sys, pathlib\n"
        f"ev = json.load(sys.stdin)\n"
        f"pathlib.Path({str(stop_marker)!r}).write_text(json.dumps(ev), encoding='utf-8')\n",
        encoding="utf-8",
    )

    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "tools": {"hooksEnabled": True},
                "hooks": {
                    "PreToolUse": [{"matcher": "bash", "hooks": [{"type": "command", "command": "echo {}", "timeout": 3}]}],
                    "PostToolUse": [],
                    "SessionStart": [
                        {
                            "matcher": "startup|resume",
                            "hooks": [{"type": "command", "command": f'"{py}" "{session_start_script}"', "timeout": 5}],
                        }
                    ],
                    "Stop": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": f'"{py}" "{stop_script}"', "timeout": 5}],
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    store = SettingsStore(path=str(cfg_path))
    hm = HookManager.from_settings_store(store, workspace_dir=str(ws), enabled=True)
    registry = ToolRegistry(hook_manager=hm)

    seen_systems: list[str] = []

    class _CaptureLLM:
        reasoning_effort = "low"

        async def chat(self, messages, tools=None, system=None, tool_choice=None, reasoning_effort=None) -> LLMResponse:
            seen_systems.append(system or "")
            return LLMResponse(content="Verified final response.", stop_reason="end_turn", prompt_tokens=120)

    sqlite = SQLiteStore(db_path=str(tmp_path / "hooks.db"))
    await sqlite.initialize()
    memory = MemoryManager(
        working=WorkingMemory(maxlen=50),
        markdown=MarkdownMemory(memory_dir=str(tmp_path / "mem")),
        sqlite=sqlite,
        retriever=NoOpRetriever(),
    )
    from app.agent.compactor import ContextCompactor

    compactor = ContextCompactor(llm_client=_CaptureLLM(), memory_manager=memory, tool_registry=registry)
    agent = AgentExecutor(
        llm_client=_CaptureLLM(),
        tool_registry=registry,
        memory_manager=memory,
        verifier=SelfVerifier(llm_client=None, enabled=False),
        compactor=compactor,
        settings_store=store,
        workspace_dir=str(ws),
    )
    router = SlashCommandRouter(agent=agent)
    agent.attach_command_router(router)

    # 1. Running a turn fires SessionStart (injects tail context) AND post-verifier Stop hook
    reply = await agent.run("Hello hooks", conversation_id="conv-hook-01")
    assert reply.content == "Verified final response."
    assert any("MEM_BOOT:startup:conv-hook-01" in s for s in seen_systems)

    # Give background Stop hook task a brief beat to flush stop_marker
    for _ in range(30):
        if stop_marker.is_file():
            break
        await asyncio.sleep(0.05)
    assert stop_marker.is_file()
    stop_payload = json.loads(stop_marker.read_text(encoding="utf-8"))
    assert stop_payload["hook_event_name"] == "Stop"
    assert stop_payload["assistant_message"] == "Verified final response."

    # 2. `/hooks` slash commands: list, test, off, on, reload
    r_list = await router.execute("/hooks list", "conv-hook-01")
    assert r_list.ok and "SessionStart" in r_list.message and "Stop" in r_list.message

    r_test = await router.execute("/hooks test PreToolUse bash", "conv-hook-01")
    assert r_test.ok and len(r_test.data["matched"]) == 1

    r_off = await router.execute("/hooks off", "conv-hook-01")
    assert r_off.ok and hm.enabled is False
    assert store.get_dot("tools.hooksEnabled") is False

    r_on = await router.execute("/hooks on", "conv-hook-01")
    assert r_on.ok and hm.enabled is True

    # Hot-edit settings.json on disk -> `/hooks reload` picks up new hook without restart!
    cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg_data["hooks"]["PostToolUse"].append(
        {"matcher": "call_mcp_tool", "hooks": [{"type": "command", "command": "cat", "mode": "pipe", "timeout": 4}]}
    )
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    r_reload = await router.execute("/hooks reload", "conv-hook-01")
    assert r_reload.ok and r_reload.data["counts"]["PostToolUse"] == 1

    # 3. FastAPI `/hooks`, `/hooks/toggle`, `/hooks/reload` & enriched `/context/{conv_id}`
    api_app = FastAPI()
    api_app.include_router(api_router)
    api_app.state.agent = agent
    client = TestClient(api_app)

    g_hooks = client.get("/hooks")
    assert g_hooks.status_code == 200 and g_hooks.json()["summary"]["PostToolUse"] == 1
    p_toggle = client.post("/hooks/toggle", json={"enabled": False})
    assert p_toggle.status_code == 200 and p_toggle.json()["summary"]["enabled"] is False
    client.post("/hooks/toggle", json={"enabled": True})

    g_ctx = client.get("/context/conv-hook-01")
    assert g_ctx.status_code == 200
    assert "spills" in g_ctx.json() and "microcompact" in g_ctx.json() and "active_files" in g_ctx.json()

    # 4. Headless TUI `/hooks` opens HooksManagerModal (T toggles, R reloads, Esc closes) & `/context` opens ContextModal
    tui_settings = Settings(
        settings_path=str(cfg_path),
        llm_provider="openai",
        openai_api_key="sk-test-123456",
        db_path=str(tmp_path / "hooks.db"),
        memory_dir=str(tmp_path / "mem"),
        notes_dir=str(tmp_path / "notes"),
        bash_workspace_dir=str(ws),
        rag_enabled=False,
    )
    tui_app = MIACyberApp(settings=tui_settings, agent=agent, initial_conv_id="conv-hook-01")
    async with tui_app.run_test(size=(116, 34)) as pilot:
        await pilot.pause(0.1)
        inp = tui_app.query_one("#prompt-input", CyberPromptInput)

        inp.load_text("/hooks")
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert isinstance(tui_app.screen, HooksManagerModal)
        await pilot.press("t")
        await pilot.pause(0.1)
        assert hm.enabled is False
        await pilot.press("t")
        await pilot.pause(0.1)
        assert hm.enabled is True
        await pilot.press("r")
        await pilot.pause(0.1)
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert not isinstance(tui_app.screen, HooksManagerModal)

        inp.load_text("/context")
        await pilot.press("enter")
        await pilot.pause(0.15)
        assert isinstance(tui_app.screen, ContextModal)
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert not isinstance(tui_app.screen, ContextModal)


@pytest.mark.asyncio
async def test_antigravity_hebb_protocol_preinvocation_and_transcript_stop(tmp_path: Path):
    """Verify Antigravity named-plugin `hebb-memory` protocol:
    - `PreInvocation` alias maps to `UserPromptSubmit`
    - `injectSteps` stdout JSON is unpacked cleanly
    - `UserPromptSubmit` context is injected turn-locally (KV-cache-safe, system prompt unchanged)
    - SQLite working history & Verifier receive clean user message
    - `Stop` hook receives Antigravity-format JSONL `transcriptPath` with `USER_INPUT` & `PLANNER_RESPONSE`
    """
    import asyncio

    from app.agent.core import AgentExecutor
    from app.agent.verifier import SelfVerifier
    from app.hooks.manager import HookManager
    from app.llm.base import LLMResponse
    from app.memory.manager import MemoryManager
    from app.memory.markdown_store import MarkdownMemory
    from app.memory.retriever import NoOpRetriever
    from app.memory.sqlite_store import SQLiteStore
    from app.memory.working import WorkingMemory
    from app.tools.registry import ToolRegistry

    ws = tmp_path / "ws"
    ws.mkdir()
    transcript_dir = tmp_path / "transcripts"
    py = sys.executable

    ss_script = tmp_path / "hebb_ss.py"
    ss_script.write_text(
        "import json, sys\n"
        "d = json.loads(sys.stdin.read())\n"
        "assert d.get('conversationId') == 'conv-hebb-01'\n"
        "assert d.get('cwd')\n"
        "print(json.dumps({'injectSteps': [{'systemMessage': {'systemMessage': '<cross-session-memory source=\"hebb\" count=\"1\">PREF_STARTUP</cross-session-memory>'}}]}))\n",
        encoding="utf-8",
    )

    pre_script = tmp_path / "hebb_pre.py"
    pre_script.write_text(
        "import json, sys\n"
        "d = json.loads(sys.stdin.read())\n"
        "q = d.get('lastUserInput', '')\n"
        "tp = d.get('transcriptPath', '')\n"
        "print(json.dumps({'injectSteps': [{'systemMessage': {'systemMessage': f'<cross-session-memory source=\"hebb\" count=\"1\">RECALLED:{q}|TP:{bool(tp)}</cross-session-memory>'}}]}))\n",
        encoding="utf-8",
    )

    stop_capture = tmp_path / "stop_capture.json"
    stop_script = tmp_path / "hebb_stop.py"
    stop_script.write_text(
        "import json, pathlib, sys\n"
        "d = json.loads(sys.stdin.read())\n"
        f"pathlib.Path({str(stop_capture)!r}).write_text(json.dumps(d), encoding='utf-8')\n"
        "print('{}')\n",
        encoding="utf-8",
    )

    hm = HookManager.from_dict(
        {
            "hebb-memory": {
                "SessionStart": [{"type": "command", "command": f'"{py}" "{ss_script}"', "timeout": 5}],
                "PreInvocation": [{"type": "command", "command": f'"{py}" "{pre_script}"', "timeout": 5}],
                "Stop": [{"type": "command", "command": f'"{py}" "{stop_script}"', "timeout": 5}],
            }
        },
        workspace_dir=str(ws),
        transcript_dir=transcript_dir,
        enabled=True,
    )
    assert hm.summary()["SessionStart"] == 1
    assert hm.summary()["UserPromptSubmit"] == 1
    assert hm.summary()["Stop"] == 1

    seen_systems: list[str] = []
    seen_last_user: list[str] = []

    class _CaptureLLM:
        reasoning_effort = "low"

        async def chat(self, messages, tools=None, system=None, tool_choice=None, reasoning_effort=None) -> LLMResponse:
            seen_systems.append(system or "")
            seen_last_user.append(messages[-1].content or "")
            return LLMResponse(content="Hebb integration answer.", stop_reason="end_turn", prompt_tokens=150)

    sqlite = SQLiteStore(db_path=str(tmp_path / "hebb_proto.db"))
    await sqlite.initialize()
    memory = MemoryManager(
        working=WorkingMemory(maxlen=50),
        markdown=MarkdownMemory(memory_dir=str(tmp_path / "mem")),
        sqlite=sqlite,
        retriever=NoOpRetriever(),
    )
    agent = AgentExecutor(
        llm_client=_CaptureLLM(),
        tool_registry=ToolRegistry(hook_manager=hm),
        memory_manager=memory,
        verifier=SelfVerifier(llm_client=None, enabled=False),
        workspace_dir=str(ws),
    )

    # Turn 1: SessionStart injects into system tail; PreInvocation injects turn-locally into user message
    r1 = await agent.run("查一下乐宜收仲裁进度", conversation_id="conv-hebb-01")
    assert r1.content == "Hebb integration answer."
    assert "PREF_STARTUP" in seen_systems[0]
    assert "RECALLED:查一下乐宜收仲裁进度|TP:False" in seen_last_user[0]
    assert "RECALLED:" not in seen_systems[0]  # KV-cache invariant: never mutate static system prefix per turn!

    # Wait for async Stop hook & transcript write
    for _ in range(40):
        if stop_capture.is_file():
            break
        await asyncio.sleep(0.05)
    assert stop_capture.is_file()
    stop_payload = json.loads(stop_capture.read_text(encoding="utf-8"))
    assert stop_payload["conversationId"] == "conv-hebb-01"
    assert stop_payload["continuationActive"] is False
    assert stop_payload["terminationReason"] == "COMPLETE"
    tp = Path(stop_payload["transcriptPath"])
    assert tp.is_file()
    lines = [json.loads(line) for line in tp.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]["type"] == "USER_INPUT" and lines[0]["source"] == "USER_EXPLICIT"
    assert lines[0]["content"] == "查一下乐宜收仲裁进度"  # clean user prompt, no <cross-session-memory> echo!
    assert lines[1]["type"] == "PLANNER_RESPONSE" and lines[1]["source"] == "MODEL"
    assert lines[1]["content"] == "Hebb integration answer."

    # Turn 2: PreInvocation now receives existing transcriptPath AND system_ctx remains unchanged
    r2 = await agent.run("刚才那个案子下一步是什么", conversation_id="conv-hebb-01")
    assert r2.content == "Hebb integration answer."
    assert seen_systems[1] == seen_systems[0]  # 100% static prefix preserved across turns!
    assert "RECALLED:刚才那个案子下一步是什么|TP:True" in seen_last_user[1]

    # Verify working memory stayed clean (no injected XML saved into user history)
    history = memory.working.get_messages("conv-hebb-01")
    assert all("<cross-session-memory" not in (m.content or "") for m in history)
