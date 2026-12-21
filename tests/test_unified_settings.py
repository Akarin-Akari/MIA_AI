"""Tests for unified JSON configuration (`config/settings.json`), precedence, secret guard, and cross-restart persistence."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import router as api_router
from app.config import Settings
from app.factory import build_agent
from app.settings_store import SettingsStore


@pytest.mark.asyncio
async def test_settings_store_secret_guard_and_atomic_persistence(tmp_path: Path) -> None:
    cfg_file = tmp_path / "settings.json"
    store = SettingsStore(path=str(cfg_file))

    # Secrets must NEVER be written to unified JSON
    with pytest.raises(ValueError, match="secret"):
        await store.set_dot("model.apiKey", "sk-should-be-blocked")
    with pytest.raises(ValueError, match="secret"):
        await store.patch({"auth": {"secret_token": "abc"}})

    await store.set_dot("permissions.mode", "workspace-write")
    await store.set_dot("model.reasoningEffort", "high")

    reloaded = SettingsStore(path=str(cfg_file))
    assert reloaded.get_dot("permissions.mode") == "workspace-write"
    assert reloaded.get_dot("model.reasoningEffort") == "high"


def test_settings_precedence_init_over_env_over_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "settings.json"
    cfg_file.write_text(
        json.dumps({
            "schemaVersion": 1,
            "model": {"provider": "openai", "reasoningEffort": "high"},
            "permissions": {"mode": "workspace-write"},
            "outputStyle": {"active": "concise-geek"},
            "mcp": {"toolLoading": "lazy"},
        }),
        encoding="utf-8",
    )

    # 1. JSON overrides defaults / .env
    s_json = Settings(settings_path=str(cfg_file), openai_api_key="sk-test-123456")
    assert s_json.permission_mode == "workspace-write"
    assert s_json.reasoning_effort == "high"
    assert s_json.output_style == "concise-geek"
    assert s_json.mcp_tool_loading == "lazy"

    # 2. OS env var overrides JSON
    monkeypatch.setenv("PERMISSION_MODE", "full-audited")
    s_env = Settings(settings_path=str(cfg_file), openai_api_key="sk-test-123456")
    assert s_env.permission_mode == "full-audited"

    # 3. Explicit init kwarg overrides OS env & JSON
    s_init = Settings(
        settings_path=str(cfg_file),
        openai_api_key="sk-test-123456",
        permission_mode="readonly",
    )
    assert s_init.permission_mode == "readonly"


@pytest.mark.asyncio
async def test_unified_settings_cross_restart_persistence_and_api(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config" / "settings.json"
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "01-alpha.md").write_text("---\nname: 01-alpha\ndescription: Alpha rule\n---\nAlpha body.\n", encoding="utf-8")

    styles_dir = tmp_path / "styles"
    styles_dir.mkdir(parents=True)
    (styles_dir / "mia-miao.md").write_text("---\nname: 米娅喵\ndescription: 妹妹人设\n---\n米娅酱。\n", encoding="utf-8")
    (styles_dir / "mentor.md").write_text("---\nname: Mentor\ndescription: 导师\n---\nTeach clearly.\n", encoding="utf-8")

    # Boot #1: initializes settings.json automatically
    s1 = Settings(
        settings_path=str(cfg_file),
        llm_provider="openai",
        openai_api_key="sk-test-123456",
        model_name="qwen4-35b-a3b",
        db_path=str(tmp_path / "agent.db"),
        memory_dir=str(tmp_path / "memory"),
        notes_dir=str(tmp_path / "notes"),
        rules_dir=str(rules_dir),
        styles_dir=str(styles_dir),
        skills_dir=str(tmp_path / "skills"),
        mcp_config_path=str(tmp_path / "mcp.json"),
        rag_enabled=False,
    )
    agent1 = await build_agent(s1)
    try:
        assert cfg_file.is_file()

        # Mutate permission, effort, style, and rule toggle via slash commands
        r_perm = await agent1.commands.execute("/perm ws", "conv-1")
        assert r_perm.ok
        r_eff = await agent1.commands.execute("/effort high", "conv-1")
        assert r_eff.ok
        r_style = await agent1.commands.execute("/style mentor", "conv-1")
        assert r_style.ok
        r_rule = await agent1.commands.execute("/rules disable 01-alpha", "conv-1")
        assert r_rule.ok

        # /config show & get & set
        r_cfg = await agent1.commands.execute("/config get permissions.mode", "conv-1")
        assert r_cfg.ok and "workspace-write" in r_cfg.message
        r_set = await agent1.commands.execute("/config set context.maxIterations 12", "conv-1")
        assert r_set.ok

        # FastAPI GET / PATCH /config
        app = FastAPI()
        app.state.agent = agent1
        app.include_router(api_router)
        client = TestClient(app)
        g = client.get("/config").json()
        assert g["settings"]["permissions"]["mode"] == "workspace-write"
        assert g["settings"]["outputStyle"]["active"] == "mentor"
        assert g["settings"]["rules"]["enabled"]["01-alpha"] is False

        p = client.patch("/config", json={"permissions": {"mode": "full-audited"}}).json()
        assert p["settings"]["permissions"]["mode"] == "full-audited"
        assert agent1.get_permission_mode() == "full-audited"

        # Wait briefly for async flush task before simulating restart
        await asyncio.sleep(0.05)

        # Ensure no scattered legacy .state.json / .registry.json files were created
        assert not (styles_dir / ".state.json").exists()
        assert not (rules_dir / ".registry.json").exists()
    finally:
        await agent1.shutdown()

    # Boot #2: reload Settings purely from settings_path (no explicit overrides for mode/effort/style!)
    s2 = Settings(settings_path=str(cfg_file), openai_api_key="sk-test-123456")
    assert s2.permission_mode == "full-audited"
    assert s2.reasoning_effort == "high"
    assert s2.output_style == "mentor"
    assert s2.max_iterations == 12

    agent2 = await build_agent(s2)
    try:
        assert agent2.get_permission_mode() == "full-audited"
        assert agent2.get_reasoning_effort() == "high"
        assert agent2.get_output_style() == "mentor"
        assert agent2.rules.get_rule("01-alpha").enabled is False
    finally:
        await agent2.shutdown()
