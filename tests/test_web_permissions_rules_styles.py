"""Tests for built-in web_search/web_fetch, 4-tier sandbox permissions, rules layer, output styles, and API routes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent.compactor import ContextCompactor
from app.agent.core import AgentExecutor
from app.agent.verifier import ActionAuditResult, SelfVerifier
from app.api.routes import router as api_router
from app.commands.router import SlashCommandRouter
from app.llm.base import LLMResponse, ToolCall
from app.memory.manager import MemoryManager
from app.memory.markdown_store import MarkdownMemory
from app.memory.retriever import NoOpRetriever
from app.memory.sqlite_store import SQLiteStore
from app.memory.working import WorkingMemory
from app.rules.manager import RuleManager
from app.security.permissions import PermissionController, normalize_permission_mode
from app.styles.manager import StyleManager
from app.tools.bash import POLICY_BLOCKED_PREFIX, BashTool
from app.tools.registry import ToolRegistry
from app.tools.web_fetch import WebFetchTool, html_to_markdown, validate_public_url
from app.tools.web_search import SearchItem, WebSearchTool


# ── Helpers ──────────────────────────────────────────────────────────


class _FakeAuditLLM:
    """Fake LLM returning configurable forced-tool submit_action_audit responses."""

    def __init__(self, *, allowed: bool = True, risk_level: str = "low", reason: str = "looks safe", raise_err: bool = False) -> None:
        self._allowed = allowed
        self._risk_level = risk_level
        self._reason = reason
        self._raise_err = raise_err
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages, tools=None, system=None, tool_choice=None, reasoning_effort=None) -> LLMResponse:
        self.calls.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        if self._raise_err:
            raise RuntimeError("LLM timeout")
        return LLMResponse(
            content="",
            tool_calls=[
                ToolCall(
                    id="audit-1",
                    name="submit_action_audit",
                    input={
                        "approved": self._allowed,
                        "risk_level": self._risk_level,
                        "reason": self._reason,
                    },
                )
            ],
            stop_reason="tool_use",
        )


# ── 1. WebSearchTool Tests ──────────────────────────────────────────


def test_web_search_parse_bing_rss_and_ddg_html() -> None:
    sample_rss = """<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>FastAPI &amp; Python 3.13</title>
        <link>https://fastapi.tiangolo.com/</link>
        <description>&lt;b&gt;Modern&lt;/b&gt; async web framework for Python.</description>
      </item>
      <item>
        <title>Textual TUI</title>
        <link>https://textual.textualize.io/</link>
        <description>Rapid TUI development framework.</description>
      </item>
    </channel></rss>
    """
    items = WebSearchTool.parse_bing_rss(sample_rss, limit=5)
    assert len(items) == 2
    assert items[0].title == "FastAPI & Python 3.13"
    assert items[0].url == "https://fastapi.tiangolo.com/"
    assert "Modern async web framework" in items[0].snippet

    sample_ddg = """
    <div class="result">
      <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2F">Python <b>Docs</b></a>
      <a class="result__snippet">Official Python documentation &amp; library reference.</a>
    </div>
    """
    ddg_items = WebSearchTool.parse_ddg_html(sample_ddg, limit=5)
    assert len(ddg_items) == 1
    assert ddg_items[0].title == "Python Docs"
    assert ddg_items[0].url == "https://docs.python.org/3/"
    assert "Official Python documentation" in ddg_items[0].snippet


@pytest.mark.asyncio
async def test_web_search_fallback_cascade_and_cache() -> None:
    tool = WebSearchTool()
    call_counts = {"bing": 0, "ddg": 0}

    def fake_bing(q, limit, region):
        call_counts["bing"] += 1
        raise RuntimeError("Bing temporarily unavailable")

    def fake_ddg(q, limit):
        call_counts["ddg"] += 1
        return [SearchItem("Fallback Result", "https://example.org/doc", "Fallback snippet")]

    with patch.object(tool, "_search_bing_rss", side_effect=fake_bing), patch.object(
        tool, "_search_ddg_html", side_effect=fake_ddg
    ):
        res1 = await tool.execute(query="asyncio locks", max_results=3)
        res2 = await tool.execute(query="asyncio locks", max_results=3)

    assert "engine=duckduckgo" in res1
    assert "Fallback Result" in res1
    assert "https://example.org/doc" in res1
    assert res1 == res2
    # Second identical call hit 5-minute TTL cache
    assert call_counts["bing"] == 1
    assert call_counts["ddg"] == 1


# ── 2. WebFetchTool SSRF, Markdown & 4-Tier Download Tests ──────────


def test_html_to_markdown_strips_boilerplate() -> None:
    sample_html = """
    <html>
      <head>
        <title>MIA &amp; Neko Docs</title>
        <style>.hidden { display: none; }</style>
        <script>alert("xss")</script>
      </head>
      <body>
        <nav>Skip Nav Link</nav>
        <main>
          <h1>Welcome to MIA</h1>
          <p>Read <a href="https://example.com/guide">the guide</a> and run <code>uv run pytest</code>.</p>
          <ul><li>Item One</li><li>Item Two</li></ul>
        </main>
        <footer>Copyright 2026</footer>
      </body>
    </html>
    """
    title, md = html_to_markdown(sample_html)
    assert title == "MIA & Neko Docs"
    assert "# Welcome to MIA" in md
    assert "[the guide](https://example.com/guide)" in md
    assert "`uv run pytest`" in md
    assert "- Item One" in md
    assert "alert(" not in md
    assert "Skip Nav Link" not in md
    assert "Copyright 2026" not in md


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file.txt",
        "http://127.0.0.1:8080/v1/models",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.2:8080/v1",
        "http://10.0.0.1/secret",
        "http://[::1]:8000/",
        "http://localhost:8000/health",
        "http://198.18.4.108/secret",
        "http://mybox.internal/admin",
        "https://user:pass@example.com/private",
    ],
)
def test_web_fetch_ssrf_blocks_private_and_invalid_urls(bad_url: str) -> None:
    normalized, err = validate_public_url(bad_url)
    assert normalized is None
    assert err is not None


def test_web_fetch_allows_tun_fake_ip_for_public_domain_only() -> None:
    """Public FQDN resolved to 198.18.0.0/15 (Clash/Surge TUN Fake-IP) is allowed; private IP still blocked."""
    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("198.18.4.108", 443))]):
        ok_url, err = validate_public_url("https://fastapi.tiangolo.com/")
        assert err is None
        assert ok_url == "https://fastapi.tiangolo.com/"
        # Non-FQDN single-label hostname still blocked
        bad_url, bad_err = validate_public_url("http://intranet/")
        assert bad_url is None
        assert bad_err is not None


@pytest.mark.asyncio
async def test_web_fetch_blocks_redirect_to_private_ip(tmp_path: Path) -> None:
    import io
    import urllib.error

    tool = WebFetchTool(workspace_dir=str(tmp_path))

    def fake_getaddrinfo(host, port, type=0):
        if host == "public.example.test":
            return [(2, 1, 6, "", ("93.184.216.34", port))]
        raise AssertionError(f"Unexpected DNS lookup for {host}")

    class _FakeOpener:
        def open(self, req, timeout=15):
            raise urllib.error.HTTPError(
                req.full_url,
                302,
                "Found",
                {"Location": "http://169.254.169.254/latest/meta-data/"},
                io.BytesIO(b""),
            )

    with patch("socket.getaddrinfo", side_effect=fake_getaddrinfo), patch.object(
        tool, "_build_opener", return_value=_FakeOpener()
    ):
        result = await tool.execute(url="https://public.example.test/start")

    assert result.startswith(POLICY_BLOCKED_PREFIX)
    assert "SSRF" in result or "non-public" in result


@pytest.mark.asyncio
async def test_web_fetch_download_four_permission_tiers(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside_file = tmp_path / "outside.txt"

    perm = PermissionController("readonly")
    approve_verifier = SelfVerifier(llm_client=_FakeAuditLLM(allowed=True, risk_level="low", reason="benign download"), enabled=True)
    reject_verifier = SelfVerifier(llm_client=_FakeAuditLLM(allowed=False, risk_level="high", reason="untrusted target"), enabled=True)

    payload = b"hello downloaded bytes"

    def fake_fetch_bytes(url: str, max_bytes: int):
        return url, 200, "text/plain", payload, False

    tool = WebFetchTool(workspace_dir=str(workspace), permission_controller=perm, verifier=approve_verifier)

    with patch.object(tool, "_fetch_bytes_sync", side_effect=fake_fetch_bytes):
        # 1. readonly -> blocked
        res_ro = await tool.execute(url="https://example.com/a.txt", save_to="downloads/a.txt")
        assert res_ro.startswith(POLICY_BLOCKED_PREFIX)
        assert not (workspace / "downloads" / "a.txt").exists()

        # 2. workspace-write -> allowed inside workspace, blocked outside & on .env
        perm.set_mode("workspace-write")
        res_ws_ok = await tool.execute(url="https://example.com/a.txt", save_to="downloads/a.txt")
        assert "downloaded" in res_ws_ok.lower()
        assert (workspace / "downloads" / "a.txt").read_bytes() == payload

        res_ws_escape = await tool.execute(url="https://example.com/a.txt", save_to=str(outside_file))
        assert res_ws_escape.startswith(POLICY_BLOCKED_PREFIX)
        assert not outside_file.exists()

        res_ws_env = await tool.execute(url="https://example.com/a.txt", save_to=".env")
        assert res_ws_env.startswith(POLICY_BLOCKED_PREFIX)

        # 3. full-audited -> verifier rejects -> blocked; verifier approves -> writes outside workspace
        perm.set_mode("full-audited")
        tool._verifier = reject_verifier
        res_aud_deny = await tool.execute(url="https://example.com/a.txt", save_to=str(outside_file))
        assert res_aud_deny.startswith(POLICY_BLOCKED_PREFIX)
        assert not outside_file.exists()

        tool._verifier = approve_verifier
        res_aud_ok = await tool.execute(url="https://example.com/a.txt", save_to=str(outside_file))
        assert "downloaded" in res_aud_ok.lower()
        assert outside_file.read_bytes() == payload

        # 4. unrestricted -> writes anywhere without verifier
        outside_file2 = tmp_path / "yolo.txt"
        perm.set_mode("unrestricted")
        tool._verifier = None
        res_yolo = await tool.execute(url="https://example.com/a.txt", save_to=str(outside_file2))
        assert "downloaded" in res_yolo.lower()
        assert outside_file2.read_bytes() == payload


# ── 3. Four-Tier BashTool & SelfVerifier.audit_action Tests ─────────


def test_permission_aliases_and_validation() -> None:
    assert normalize_permission_mode("ro") == "readonly"
    assert normalize_permission_mode("ws") == "workspace-write"
    assert normalize_permission_mode("audited") == "full-audited"
    assert normalize_permission_mode("yolo") == "unrestricted"
    with pytest.raises(ValueError):
        normalize_permission_mode("invalid-tier")


@pytest.mark.asyncio
async def test_verifier_audit_action_stage_a_and_stage_b() -> None:
    # Stage A catastrophic hard block never even calls LLM
    llm = _FakeAuditLLM(allowed=True)
    verifier = SelfVerifier(llm_client=llm, enabled=True)
    cat = await verifier.audit_action("bash", "rm -rf /", detail="workspace=/tmp/ws")
    assert cat.approved is False
    assert cat.risk_level == "critical"
    assert len(llm.calls) == 0

    # Stage B approves safe action
    ok = await verifier.audit_action("bash", "echo hi > /tmp/ok.txt", detail="workspace=/tmp/ws")
    assert ok.approved is True
    assert len(llm.calls) == 1

    # Stage B fail-closed when LLM raises
    fail_verifier = SelfVerifier(llm_client=_FakeAuditLLM(raise_err=True), enabled=True)
    denied = await fail_verifier.audit_action("bash", "touch /tmp/x", detail="workspace=/tmp/ws")
    assert denied.approved is False
    assert denied.risk_level == "high"


@pytest.mark.asyncio
async def test_bash_tool_four_permission_tiers(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".env").write_text("SECRET_KEY=topsecret\n", encoding="utf-8")

    perm = PermissionController("readonly")
    approve_verifier = SelfVerifier(llm_client=_FakeAuditLLM(allowed=True, risk_level="low", reason="safe pipe"), enabled=True)
    reject_verifier = SelfVerifier(llm_client=_FakeAuditLLM(allowed=False, risk_level="high", reason="too risky"), enabled=True)

    tool = BashTool(workspace_dir=str(ws), permission_controller=perm, verifier=approve_verifier)

    # 1. readonly blocks touch
    r_ro = await tool.execute(command="touch note.txt")
    assert r_ro.startswith(POLICY_BLOCKED_PREFIX)
    assert not (ws / "note.txt").exists()

    # 2. workspace-write allows mkdir/touch/rm inside workspace, still blocks .. escape, .env, rm -rf .
    perm.set_mode("workspace-write")
    r_mk = await tool.execute(command="mkdir sub")
    assert "exit_code=0" in r_mk
    r_touch = await tool.execute(command="touch sub/demo.txt")
    assert "exit_code=0" in r_touch
    assert (ws / "sub" / "demo.txt").exists()

    r_rm = await tool.execute(command="rm sub/demo.txt")
    assert "exit_code=0" in r_rm
    assert not (ws / "sub" / "demo.txt").exists()

    r_escape = await tool.execute(command="touch ../escaped.txt")
    assert r_escape.startswith(POLICY_BLOCKED_PREFIX)

    r_env = await tool.execute(command="cat .env")
    assert r_env.startswith(POLICY_BLOCKED_PREFIX)

    r_rm_root = await tool.execute(command="rm -rf .")
    assert r_rm_root.startswith(POLICY_BLOCKED_PREFIX)

    # 3. full-audited: catastrophic blocked unconditionally, Stage B controls shell pipes
    perm.set_mode("full-audited")
    r_cat = await tool.execute(command="rm -rf /")
    assert r_cat.startswith(POLICY_BLOCKED_PREFIX)

    tool._verifier = reject_verifier
    r_aud_deny = await tool.execute(command="echo hello | tr a-z A-Z")
    assert r_aud_deny.startswith(POLICY_BLOCKED_PREFIX)
    assert "too risky" in r_aud_deny

    tool._verifier = approve_verifier
    r_aud_ok = await tool.execute(command="echo hello | tr a-z A-Z")
    assert "exit_code=0" in r_aud_ok
    assert "HELLO" in r_aud_ok

    # 4. unrestricted runs pipes directly without verifier
    perm.set_mode("unrestricted")
    tool._verifier = None
    r_yolo = await tool.execute(command="echo mia_yolo | tr a-z A-Z")
    assert "exit_code=0" in r_yolo
    assert "MIA_YOLO" in r_yolo


# ── 4. Rules Layer & Output Style Layer (米娅喵) Tests ──────────────


@pytest.mark.asyncio
async def test_rule_manager_lifecycle_and_permission_prompt_injection(tmp_path: Path) -> None:
    mgr = RuleManager(rules_dir=str(tmp_path / "rules"))
    added = await mgr.add_rule("01-clean-code", "Always keep functions focused and readable.", description="Clean code discipline")
    assert added.name == "01-clean-code"
    assert added.enabled is True

    section_ro = mgr.build_prompt_section("readonly")
    assert "READONLY MODE" in section_ro
    assert "Always keep functions focused" in section_ro

    section_yolo = mgr.build_prompt_section("unrestricted")
    assert "UNRESTRICTED MODE" in section_yolo
    assert "YOU are the primary safety boundary" in section_yolo

    # Toggle OFF persists across reload
    await mgr.set_enabled("01-clean-code", False)
    reloaded = RuleManager(rules_dir=str(tmp_path / "rules"))
    assert reloaded.get_rule("01-clean-code").enabled is False
    assert "Always keep functions focused" not in reloaded.build_prompt_section("readonly")

    # Remove rule cleanly
    assert await reloaded.remove_rule("01-clean-code") is True
    assert reloaded.get_rule("01-clean-code") is None


@pytest.mark.asyncio
async def test_style_manager_default_mia_miao_and_hot_switch(tmp_path: Path) -> None:
    # Verify real repo styles/mia-miao.md persona content
    repo_styles = StyleManager(styles_dir=str(Path(__file__).resolve().parents[1] / "styles"), default_style="mia-miao")
    mia_info, mia_body = repo_styles.load_style_body("mia-miao")
    assert mia_info is not None
    assert "米娅喵" in mia_body
    assert "米娅酱" in mia_body
    assert "幽浮喵" in mia_body

    # Isolated persistence & MemoryManager context injection test
    sdir = tmp_path / "styles"
    sdir.mkdir()
    (sdir / "mia-miao.md").write_text("---\nname: 米娅喵\ndescription: 妹妹人设\n---\n我是米娅喵（米娅酱）。\n", encoding="utf-8")
    (sdir / "concise-geek.md").write_text("---\nname: Concise Geek\ndescription: 极简风\n---\nDirect engineering output.\n", encoding="utf-8")

    sm = StyleManager(styles_dir=str(sdir), default_style="mia-miao")
    assert sm.active_style_key == "mia-miao"
    assert "米娅喵" in sm.build_prompt_section()

    switched = await sm.set_active_style("concise-geek")
    assert switched.key == "concise-geek"
    assert StyleManager(styles_dir=str(sdir), default_style="mia-miao").active_style_key == "concise-geek"

    # MemoryManager.get_context() injects both Rules and Active Output Style
    sqlite = SQLiteStore(db_path=str(tmp_path / "mem.db"))
    await sqlite.initialize()
    rm = RuleManager(rules_dir=str(tmp_path / "rules"))
    await rm.add_rule("strict-facts", "Never fabricate tool outputs.")
    mem = MemoryManager(
        working=WorkingMemory(),
        markdown=MarkdownMemory(memory_dir=str(tmp_path / "memory")),
        sqlite=sqlite,
        retriever=NoOpRetriever(),
        rules_provider=lambda: rm.build_prompt_section("workspace-write"),
        style_provider=sm.build_prompt_section,
    )
    sys_ctx, _ = await mem.get_context("conv-style-test")
    assert "WORKSPACE-WRITE MODE" in sys_ctx
    assert "Never fabricate tool outputs." in sys_ctx
    assert "Direct engineering output." in sys_ctx


# ── 5. Slash Commands & FastAPI Endpoints Tests ─────────────────────


@pytest.mark.asyncio
async def test_slash_commands_and_api_endpoints_for_perm_rules_styles(tmp_path: Path) -> None:
    sqlite = SQLiteStore(db_path=str(tmp_path / "api.db"))
    await sqlite.initialize()
    perm = PermissionController("readonly")
    rm = RuleManager(rules_dir=str(tmp_path / "rules"))
    await rm.add_rule("01-base", "Base rule body.")
    sdir = tmp_path / "styles"
    sdir.mkdir()
    (sdir / "mia-miao.md").write_text("---\nname: 米娅喵\ndescription: 猫娘妹妹\n---\n米娅酱在这儿。\n", encoding="utf-8")
    (sdir / "mentor.md").write_text("---\nname: Mentor\ndescription: 导师模式\n---\nExplain step by step.\n", encoding="utf-8")
    sm = StyleManager(styles_dir=str(sdir), default_style="mia-miao")

    mem = MemoryManager(
        working=WorkingMemory(),
        markdown=MarkdownMemory(memory_dir=str(tmp_path / "memory")),
        sqlite=sqlite,
        retriever=NoOpRetriever(),
        rules_provider=lambda: rm.build_prompt_section(perm.mode),
        style_provider=sm.build_prompt_section,
    )
    llm = _FakeAuditLLM()
    registry = ToolRegistry()
    compactor = ContextCompactor(llm_client=llm, memory_manager=mem, tool_registry=registry)
    agent = AgentExecutor(
        llm_client=llm,
        tool_registry=registry,
        memory_manager=mem,
        verifier=SelfVerifier(enabled=False),
        compactor=compactor,
        permission_controller=perm,
        rule_manager=rm,
        style_manager=sm,
    )
    router = SlashCommandRouter(agent=agent, rule_manager=rm, style_manager=sm)
    agent.attach_command_router(router)

    # Slash commands
    r_perm = await router.execute("/perm ws", "conv-1")
    assert r_perm.ok and agent.get_permission_mode() == "workspace-write"

    r_rules = await router.execute("/rules disable 01-base", "conv-1")
    assert r_rules.ok and rm.get_rule("01-base").enabled is False

    r_style = await router.execute("/style mentor", "conv-1")
    assert r_style.ok and agent.get_output_style() == "mentor"

    # Compactor breakdown accounts for Rules & Style
    breakdown = await compactor.inspect_breakdown("conv-1")
    keys = [c["key"] for c in breakdown["categories"]]
    assert "rules_style" in keys

    # FastAPI endpoints via TestClient (strict DI via app.state.agent)
    app = FastAPI()
    app.state.agent = agent
    app.include_router(api_router)
    client = TestClient(app)

    h = client.get("/health").json()
    assert h["permission_mode"] == "workspace-write"
    assert h["output_style"] == "mentor"

    p_get = client.get("/permission").json()
    assert p_get["mode"] == "workspace-write"
    assert len(p_get["tiers"]) == 4

    p_post = client.post("/permission", json={"mode": "full-audited"}).json()
    assert p_post["mode"] == "full-audited"
    assert agent.get_permission_mode() == "full-audited"

    r_add = client.post("/rules", json={"name": "02-api-rule", "content": "Prefer pure functions."}).json()
    assert r_add["rule"]["name"] == "02-api-rule"
    assert client.post("/rules/02-api-rule/toggle", json={"enabled": False}).json()["rule"]["enabled"] is False
    assert client.delete("/rules/02-api-rule").json()["removed"] is True

    st_list = client.get("/styles").json()
    assert st_list["active"] == "mentor"
    assert len(st_list["styles"]) == 2
    st_set = client.post("/styles", json={"style": "mia-miao"}).json()
    assert st_set["active"] == "mia-miao"
    assert agent.get_output_style() == "mia-miao"


def test_permission_switch_preserves_static_tool_schema_and_rule_prefix(tmp_path: Path) -> None:
    """Switching permission tiers must NOT mutate BashTool.description or static rule prefix (KV cache friendly)."""
    perm = PermissionController("readonly")
    bash = BashTool(workspace_dir=str(tmp_path), permission_controller=perm)
    rm = RuleManager(rules_dir=str(tmp_path / "rules"))
    asyncio.run(rm.add_rule("01-stable", "Always verify facts before answering."))

    ro_desc = bash.description
    ro_rules = rm.build_prompt_section("readonly")

    for mode in ("workspace-write", "full-audited", "unrestricted"):
        perm.set_mode(mode)
        assert bash.description == ro_desc
        mode_rules = rm.build_prompt_section(mode)
        # Static rule header & body stay identically prefixed before the trailing Active Permission Tier
        prefix = ro_rules.split("- **Active Permission Tier**")[0]
        assert mode_rules.startswith(prefix)
        assert f"`{mode}`" in mode_rules

