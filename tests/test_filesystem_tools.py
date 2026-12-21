"""Tests for built-in native atomic filesystem tools: read_file, write_file, edit_file, find_files, grep_search."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from app.agent.verifier import SelfVerifier
from app.config import Settings
from app.factory import build_agent
from app.llm.base import LLMResponse, ToolCall
from app.security.permissions import PermissionController
from app.tools.bash import POLICY_BLOCKED_PREFIX
from app.tools.filesystem import (
    EditFileTool,
    FindFilesTool,
    GrepSearchTool,
    ReadFileTool,
    WriteFileTool,
)
from app.tools.fs_guard import FilesystemGuard


class _FakeAuditLLM:
    def __init__(self, *, approved: bool = True, reason: str = "safe") -> None:
        self._approved = approved
        self._reason = reason
        self.calls = 0

    async def chat(self, messages, tools=None, system=None, tool_choice=None, reasoning_effort=None) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            content="",
            tool_calls=[
                ToolCall(
                    id="audit-fs",
                    name="submit_action_audit",
                    input={"approved": self._approved, "risk_level": "low" if self._approved else "high", "reason": self._reason},
                )
            ],
            stop_reason="tool_use",
        )


@pytest.mark.asyncio
async def test_read_file_pagination_binary_and_security(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "sample.py").write_text("\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n", encoding="utf-8")
    (ws / "bin.dat").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00IHDR")
    (ws / ".env").write_text("OPENAI_API_KEY=sk-top-secret-value\n", encoding="utf-8")
    (ws / "leaked.txt").write_text("token=sk-secret-redact-me\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret\n", encoding="utf-8")

    perm = PermissionController("readonly")
    guard = FilesystemGuard(workspace_dir=str(ws), permission_controller=perm, redact_values=["sk-secret-redact-me"])
    reader = ReadFileTool(guard)

    # Paginated line-numbered read
    out = await reader.execute(path="sample.py", offset=5, limit=4)
    assert "lines 5-8 of 20" in out
    assert "5 | line_5 = 5" in out
    assert "8 | line_8 = 8" in out
    assert "offset=9" in out

    # Binary detection
    bin_out = await reader.execute(path="bin.dat")
    assert bin_out.startswith("ERROR:") and "binary" in bin_out.lower()

    # Secret redaction inside allowed file
    red_out = await reader.execute(path="leaked.txt")
    assert "[REDACTED]" in red_out and "sk-secret-redact-me" not in red_out

    # Sensitive .env & outside path blocked in readonly
    env_out = await reader.execute(path=".env")
    assert env_out.startswith(POLICY_BLOCKED_PREFIX)

    ext_out = await reader.execute(path=str(outside))
    assert ext_out.startswith(POLICY_BLOCKED_PREFIX)


@pytest.mark.asyncio
async def test_write_file_and_edit_file_four_permission_tiers(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"

    perm = PermissionController("readonly")
    approve_v = SelfVerifier(llm_client=_FakeAuditLLM(approved=True), enabled=True)
    reject_v = SelfVerifier(llm_client=_FakeAuditLLM(approved=False, reason="denied by policy"), enabled=True)

    guard = FilesystemGuard(workspace_dir=str(ws), permission_controller=perm, verifier=approve_v)
    writer = WriteFileTool(guard)
    editor = EditFileTool(guard)

    # 1. readonly blocks writes
    assert (await writer.execute(path="app.py", content="x = 1\n")).startswith(POLICY_BLOCKED_PREFIX)

    # 2. workspace-write allows inside workspace, blocks escape & .env & .git
    perm.set_mode("workspace-write")
    w_ok = await writer.execute(path="src/app.py", content="alpha = 1\nbeta = 2\nalpha = 3\n")
    assert "written to" in w_ok
    assert (ws / "src" / "app.py").exists()

    assert (await writer.execute(path=str(outside), content="nope")).startswith(POLICY_BLOCKED_PREFIX)
    assert (await writer.execute(path=".env", content="A=1")).startswith(POLICY_BLOCKED_PREFIX)
    assert (await writer.execute(path=".git/config", content="x")).startswith(POLICY_BLOCKED_PREFIX)

    # edit_file: non-unique match fails cleanly unless replace_all=True
    e_dup = await editor.execute(path="src/app.py", old_string="alpha", new_string="gamma")
    assert e_dup.startswith("ERROR:") and "matched 2 times" in e_dup

    # Unique match succeeds with unified diff preview
    e_ok = await editor.execute(path="src/app.py", old_string="beta = 2", new_string="beta = 20")
    assert "Applied 1 replacement(s)" in e_ok
    assert "-beta = 2" in e_ok and "+beta = 20" in e_ok
    assert "beta = 20" in (ws / "src" / "app.py").read_text(encoding="utf-8")

    # replace_all=True replaces both occurrences
    e_all = await editor.execute(path="src/app.py", old_string="alpha", new_string="omega", replace_all=True)
    assert "Applied 2 replacement(s)" in e_all
    assert (ws / "src" / "app.py").read_text(encoding="utf-8").count("omega") == 2

    # 3. full-audited consults Self-Verifier and blocks /etc unconditionally
    perm.set_mode("full-audited")
    assert (await writer.execute(path="/etc/hosts", content="hack")).startswith(POLICY_BLOCKED_PREFIX)

    guard._verifier = reject_v
    assert (await writer.execute(path=str(outside), content="blocked")).startswith(POLICY_BLOCKED_PREFIX)
    assert not outside.exists()

    guard._verifier = approve_v
    w_aud = await writer.execute(path=str(outside), content="audited ok\n")
    assert "written to" in w_aud
    assert outside.read_text(encoding="utf-8") == "audited ok\n"

    # 4. unrestricted writes anywhere without verifier
    outside2 = tmp_path / "yolo.txt"
    perm.set_mode("unrestricted")
    guard._verifier = None
    w_yolo = await writer.execute(path=str(outside2), content="yolo\n")
    assert "written to" in w_yolo
    assert outside2.read_text(encoding="utf-8") == "yolo\n"


@pytest.mark.asyncio
async def test_find_files_and_grep_search_three_tier_fallback(tmp_path: Path) -> None:
    import shutil as _shutil

    ws = tmp_path / "repo"
    (ws / "pkg").mkdir(parents=True)
    (ws / ".git").mkdir()
    (ws / "node_modules").mkdir()
    (ws / "pkg" / "core.py").write_text("def compute_magic():\n    return 42  # MAGIC_TOKEN\n", encoding="utf-8")
    (ws / "README.md").write_text("# Demo Repo\nMagic docs.\n", encoding="utf-8")
    (ws / ".env").write_text("MAGIC_TOKEN=super-secret-env\n", encoding="utf-8")
    (ws / ".git" / "HEAD").write_text("MAGIC_TOKEN\n", encoding="utf-8")
    (ws / "node_modules" / "dep.js").write_text("MAGIC_TOKEN\n", encoding="utf-8")

    guard = FilesystemGuard(workspace_dir=str(ws), permission_controller=PermissionController("readonly"))
    finder = FindFilesTool(guard)
    grepper = GrepSearchTool(guard)

    found_py = await finder.execute(pattern="*.py")
    assert "pkg/core.py" in found_py
    assert ".env" not in found_py
    assert "node_modules" not in found_py

    # Tier 1: ripgrep (`rg`) when installed
    g_rg = await grepper.execute(pattern="MAGIC_TOKEN")
    assert "pkg/core.py:2:" in g_rg
    if _shutil.which("rg"):
        assert "engine=rg" in g_rg
    assert "super-secret-env" not in g_rg
    assert ".git" not in g_rg
    assert "node_modules" not in g_rg

    # Tier 2: no `rg`, fallback to system `grep`
    real_grep = _shutil.which("grep")
    assert real_grep is not None, "system grep expected on macOS/Linux test host"
    with patch("shutil.which", side_effect=lambda cmd: None if cmd == "rg" else real_grep if cmd == "grep" else None):
        g_grep = await grepper.execute(pattern="MAGIC_TOKEN")
        assert "engine=grep" in g_grep
        assert "pkg/core.py:2:" in g_grep
        assert "super-secret-env" not in g_grep
        assert ".git" not in g_grep
        assert "node_modules" not in g_grep

        # Tier 2 with case-insensitive + glob filter + single file
        g_grep_md = await grepper.execute(pattern="magic", glob="*.md", case_insensitive=True)
        assert "engine=grep" in g_grep_md
        assert "README.md:2:" in g_grep_md
        assert "pkg/core.py" not in g_grep_md

        g_grep_path_glob = await grepper.execute(pattern="MAGIC_TOKEN", glob="pkg/*.py")
        assert "engine=grep" in g_grep_path_glob
        assert "pkg/core.py:2:" in g_grep_path_glob

        g_grep_single = await grepper.execute(pattern="compute_magic", path="pkg/core.py")
        assert "engine=grep" in g_grep_single
        assert "core.py:1:" in g_grep_single

    # Tier 3: neither `rg` nor `grep` available -> pure Python `re` regex fallback
    with patch("shutil.which", return_value=None):
        g_py = await grepper.execute(pattern="magic", glob="*.md", case_insensitive=True)
        assert "engine=regex" in g_py
        assert "README.md:2:" in g_py
        assert "pkg/core.py" not in g_py
        assert "super-secret-env" not in g_py


@pytest.mark.asyncio
async def test_factory_registers_all_five_native_fs_tools_sharing_permission_controller(tmp_path: Path) -> None:
    ws = tmp_path / "proj"
    ws.mkdir()
    s = Settings(
        settings_path=str(tmp_path / "settings.json"),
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
        permission_mode="readonly",
    )
    agent = await build_agent(s)
    try:
        tools = set(agent._tools.list_tools())
        assert {"read_file", "write_file", "edit_file", "find_files", "grep_search"}.issubset(tools)

        # Blocked in readonly
        r1 = await agent._tools.execute("write_file", {"path": "hello.txt", "content": "hi\n"})
        assert r1.startswith(POLICY_BLOCKED_PREFIX)

        # Hot-switching agent permission immediately unlocks native write_file + read_file
        agent.set_permission_mode("workspace-write")
        r2 = await agent._tools.execute("write_file", {"path": "hello.txt", "content": "hi mia\n"})
        assert "written to" in r2
        r3 = await agent._tools.execute("read_file", {"path": "hello.txt"})
        assert "1 | hi mia" in r3
    finally:
        await agent.shutdown()


@pytest.mark.asyncio
async def test_icloud_dataless_and_root_tcc_permission_handling(tmp_path: Path) -> None:
    import errno
    from types import SimpleNamespace

    ws = tmp_path / "docs"
    ws.mkdir()
    (ws / "local.txt").write_text("hello local world\n", encoding="utf-8")
    (ws / ".cloud.txt.icloud").write_bytes(b"bplist00fakeicloudstub")

    guard = FilesystemGuard(workspace_dir=str(ws), permission_controller=PermissionController("readonly"))
    reader = ReadFileTool(guard)
    finder = FindFilesTool(guard)
    grepper = GrepSearchTool(guard)

    # 1. Legacy .icloud stub returns actionable iCloud hint (NOT "binary file")
    with patch("app.tools.filesystem._trigger_icloud_download", return_value=None):
        stub_out = await reader.execute(path=".cloud.txt.icloud")
    assert stub_out.startswith("ERROR:")
    assert "iCloud" in stub_out and "brctl download" in stub_out

    # 2. FindFilesTool NEVER swallows PermissionError on the target root directory
    with patch("os.scandir", side_effect=PermissionError(errno.EPERM, "Operation not permitted")):
        perm_out = await finder.execute(path=".")
    assert perm_out.startswith("ERROR:")
    assert "Permission denied" in perm_out or "Operation not permitted" in perm_out

    # 3. GrepSearchTool skips iCloud dataless/stub files without stalling and reports skipped count
    with patch("app.tools.filesystem.dir_contains_icloud_dataless", return_value=True):
        grep_out = await grepper.execute(pattern="hello")
    assert "local.txt:1: hello local world" in grep_out
    assert "skipped 1 iCloud cloud-only" in grep_out

    # 4. FindFilesTool marks SF_DATALESS files with `iCloud` tag
    real_stat = (ws / "local.txt").stat()
    fake_dataless_stat = SimpleNamespace(st_size=real_stat.st_size, st_flags=0x40000000)
    assert fake_dataless_stat.st_flags & 0x40000000
    with patch("app.tools.filesystem.is_icloud_dataless_stat", side_effect=lambda st: True):
        find_out = await finder.execute(path=".")
    assert "iCloud" in find_out
    assert "cloud-only [dataless]" in find_out
