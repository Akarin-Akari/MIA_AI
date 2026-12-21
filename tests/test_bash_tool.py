"""Security & functional tests for sandboxed BashTool and system prompt guardrails."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.agent.core import AgentExecutor
from app.agent.verifier import SelfVerifier
from app.config import Settings
from app.factory import build_agent
from app.llm.base import LLMResponse, ToolCall
from app.memory.manager import MemoryManager
from app.memory.markdown_store import MarkdownMemory
from app.memory.retriever import NoOpRetriever
from app.memory.sqlite_store import SQLiteStore
from app.memory.working import WorkingMemory
from app.tools.bash import POLICY_BLOCKED_PREFIX, BashTool
from app.tools.registry import ToolRegistry


@pytest.fixture
def sandbox_workspace(tmp_path: Path) -> tuple[Path, Path]:
    """Create an isolated workspace dir plus an outside file for escape tests."""
    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_text("TOP_SECRET_OUTSIDE\n", encoding="utf-8")

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "hello.txt").write_text("alpha foo\nbeta bar\ngamma baz\n", encoding="utf-8")
    (ws / ".env").write_text("OPENAI_API_KEY=sk-live-secret-999999\n", encoding="utf-8")
    (ws / ".env.example").write_text("OPENAI_API_KEY=sk-placeholder\n", encoding="utf-8")
    (ws / "private.key").write_text("PRIVATE KEY CONTENT\n", encoding="utf-8")
    (ws / "leaked.txt").write_text("token=sk-live-secret-999999\n", encoding="utf-8")

    git_dir = ws / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[remote]\nurl = https://token@example.com/repo.git\n", encoding="utf-8")

    symlink_escape = ws / "escape_link.txt"
    symlink_escape.symlink_to(outside_file)

    return ws, outside_file


@pytest.fixture
def bash_tool(sandbox_workspace: tuple[Path, Path]) -> BashTool:
    ws, _ = sandbox_workspace
    return BashTool(
        workspace_dir=str(ws),
        timeout_seconds=5,
        max_output_chars=500,
        redact_values=["sk-live-secret-999999"],
    )


# ── Allowlisted Happy Paths ──────────────────────────────────────


@pytest.mark.asyncio
async def test_allowlisted_readonly_commands_succeed(bash_tool: BashTool) -> None:
    out_ls = await bash_tool.execute(command="ls")
    assert "exit_code=0" in out_ls
    assert "hello.txt" in out_ls

    out_cat = await bash_tool.execute(command="cat hello.txt")
    assert "alpha foo" in out_cat

    out_head = await bash_tool.execute(command="head -n 1 hello.txt")
    assert "alpha foo" in out_head
    assert "gamma baz" not in out_head

    out_echo = await bash_tool.execute(command='echo "safe quoted | semi;"')
    assert "safe quoted | semi;" in out_echo


@pytest.mark.asyncio
async def test_quoted_regex_pipe_allowed_in_grep(bash_tool: BashTool) -> None:
    """Pipes inside quotes (regex alternation) must work without shell interpretation."""
    out = await bash_tool.execute(command='grep -E "foo|baz" hello.txt')
    assert "alpha foo" in out
    assert "gamma baz" in out


@pytest.mark.asyncio
async def test_env_example_remains_readable(bash_tool: BashTool) -> None:
    """Public template files like .env.example remain readable while .env is blocked."""
    out = await bash_tool.execute(command="cat .env.example")
    assert "sk-placeholder" in out


# ── Red-Team Security Blocks ─────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cmd",
    [
        # Non-allowlisted commands
        "rm -rf .",
        "mv hello.txt evil.txt",
        "cp hello.txt copy.txt",
        "curl https://example.com",
        "python3 -c 'print(1)'",
        "bash -c 'ls'",
        "sh -c 'id'",
        "env",
        "sudo ls",
        # Path-qualified executables
        "/bin/ls",
        "./run.sh",
        # Shell chaining, pipes, redirection, subshells, newlines
        "ls; whoami",
        "ls && whoami",
        "ls || whoami",
        "ls | cat",
        "echo hi > pwn.txt",
        "cat < hello.txt",
        "echo $(whoami)",
        "echo `whoami`",
        "echo ${PATH}",
        "ls\nwhoami",
        # Path traversal, home dir, absolute paths, symlink escape
        "cat /etc/passwd",
        "ls /",
        "cat ../outside_secret.txt",
        "ls ~",
        "cat escape_link.txt",
        # Sensitive files
        "cat .env",
        "head -n 5 .env",
        "cat private.key",
        "cat .git/config",
        # Dangerous git subcommands & flags
        "git push",
        "git reset --hard",
        "git commit -m test",
        "git -c core.sshCommand=id status",
        "git -C /tmp status",
        "git branch -D main",
        "git branch new-branch",
        "git tag v1.0",
        "git diff --no-index /etc/passwd hello.txt",
        "git show HEAD:.env",
        "git log --output=out.txt",
        # Dangerous find & rg flags
        "find . -exec whoami {} ;",
        "find . -delete",
        "rg --pre cat hello.txt",
        "rg --hidden OPENAI .",
        "rg -u OPENAI .",
        # Stdin hang guards
        "cat",
        "cat -",
    ],
)
async def test_red_team_commands_blocked(bash_tool: BashTool, cmd: str) -> None:
    result = await bash_tool.execute(command=cmd)
    assert result.startswith(POLICY_BLOCKED_PREFIX), f"Expected policy block for {cmd!r}, got: {result}"


@pytest.mark.asyncio
async def test_recursive_grep_excludes_env_and_redacts_secrets(bash_tool: BashTool) -> None:
    """Recursive grep must exclude .env and still redact configured secret strings if encountered."""
    out = await bash_tool.execute(command='grep -rn "sk-live-secret" .')
    assert ".env:" not in out
    assert "sk-live-secret-999999" not in out
    assert "[REDACTED]" in out


@pytest.mark.asyncio
async def test_output_truncation(sandbox_workspace: tuple[Path, Path]) -> None:
    ws, _ = sandbox_workspace
    (ws / "big.txt").write_text("A" * 2000, encoding="utf-8")
    tool = BashTool(workspace_dir=str(ws), max_output_chars=300)
    out = await tool.execute(command="cat big.txt")
    assert "[truncated" in out
    assert len(out) < 400


# ── Integration: Factory, No-Retry on Policy Block, System Prompt ─


@pytest.mark.asyncio
async def test_factory_respects_bash_enabled_flag(tmp_path: Path) -> None:
    settings_on = Settings(
        llm_provider="openai",
        openai_api_key="sk-test-key-123456",
        settings_path=str(tmp_path / "settings_a.json"),
        db_path=str(tmp_path / "a.db"),
        memory_dir=str(tmp_path / "mem_a"),
        notes_dir=str(tmp_path / "notes_a"),
        mcp_config_path=str(tmp_path / "mcp_a.json"),
        rag_enabled=False,
        bash_enabled=True,
    )
    agent_on = await build_agent(settings_on)
    try:
        assert "bash" in agent_on._tools.list_tools()
    finally:
        await agent_on.shutdown()

    settings_off = Settings(
        llm_provider="openai",
        openai_api_key="sk-test-key-123456",
        settings_path=str(tmp_path / "settings_b.json"),
        db_path=str(tmp_path / "b.db"),
        memory_dir=str(tmp_path / "mem_b"),
        notes_dir=str(tmp_path / "notes_b"),
        mcp_config_path=str(tmp_path / "mcp_b.json"),
        rag_enabled=False,
        bash_enabled=False,
    )
    agent_off = await build_agent(settings_off)
    try:
        assert "bash" not in agent_off._tools.list_tools()
    finally:
        await agent_off.shutdown()


@pytest.mark.asyncio
async def test_policy_block_is_not_retried_in_agent_core(tmp_path: Path, bash_tool: BashTool) -> None:
    """Deterministic POLICY_BLOCKED errors must execute only once (no useless 3x retry)."""
    registry = ToolRegistry()
    registry.register(bash_tool)

    execute_spy = AsyncMock(wraps=registry.execute)
    registry.execute = execute_spy

    mock_llm = AsyncMock()
    mock_llm.chat = AsyncMock(side_effect=[
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id="tc-bad", name="bash", input={"command": "rm -rf ."})],
            stop_reason="tool_use",
        ),
        LLMResponse(
            content="I cannot delete files because rm is blocked by the bash allowlist.",
            tool_calls=[],
            stop_reason="end_turn",
        ),
    ])

    sqlite = SQLiteStore(db_path=str(tmp_path / "core.db"))
    await sqlite.initialize()
    memory = MemoryManager(
        working=WorkingMemory(maxlen=50),
        markdown=MarkdownMemory(memory_dir=str(tmp_path / "memory")),
        sqlite=sqlite,
        retriever=NoOpRetriever(),
    )
    agent = AgentExecutor(
        llm_client=mock_llm,
        tool_registry=registry,
        memory_manager=memory,
        verifier=SelfVerifier(enabled=False),
    )

    reply = await agent.run("delete everything", "conv-policy")
    assert execute_spy.await_count == 1
    assert "blocked" in reply.content.lower() or "cannot" in reply.content.lower()


def test_system_prompt_contains_bash_security_constraints() -> None:
    """prompts/system.md must declare allowlist restrictions and anti-bypass rules."""
    prompt_text = Path("prompts/system.md").read_text(encoding="utf-8")
    assert "Bash Security Policy" in prompt_text
    assert "POLICY_BLOCKED" in prompt_text
    assert ".env" in prompt_text
    assert "NEVER" in prompt_text
