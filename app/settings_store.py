"""Unified JSON configuration store (`config/settings.json`) modeled after Claude Code & Antigravity.

Design Principles:
- Single source of truth for non-secret user preferences & runtime state:
  model, permissions, outputStyle, rules, skills, mcp, web, context, memory, verifier, server.
- Secrets stay strictly in `.env` / process environment variables — NEVER persisted to JSON.
- Instance-level `asyncio.Lock` + atomic write (`{path}.tmp` -> `os.replace`) for crash & concurrency safety.
- Precedence (lowest -> highest):
  code defaults < `.env` < `config/settings.json` < OS env vars < explicit `Settings(...)` init args.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
from pathlib import Path
from typing import Any

from app.paths import default_settings_path

logger = logging.getLogger(__name__)

DEFAULT_SETTINGS_PATH = "config/settings.json"

# Mapping between nested JSON dot-paths and flat Pydantic Settings field names.
# Secrets (API keys / tokens) are intentionally excluded and live strictly in `.env`.
JSON_TO_FIELD_MAP: dict[str, str] = {
    # model
    "model.provider": "llm_provider",
    "model.name": "model_name",
    "model.baseUrl": "openai_base_url",
    "model.maxTokens": "llm_max_tokens",
    "model.reasoningEffort": "reasoning_effort",
    # permissions
    "permissions.mode": "permission_mode",
    "permissions.bashEnabled": "bash_enabled",
    "permissions.bashWorkspaceDir": "bash_workspace_dir",
    "permissions.bashTimeoutSeconds": "bash_timeout_seconds",
    "permissions.bashMaxOutputChars": "bash_max_output_chars",
    "permissions.bashAllowedCommands": "bash_allowed_commands",
    # tools (CLI optimizer & hook bus switches)
    "tools.rtkEnabled": "rtk_enabled",
    "tools.hooksEnabled": "hooks_enabled",
    # outputStyle
    "outputStyle.active": "output_style",
    "outputStyle.stylesDir": "styles_dir",
    # rules
    "rules.dir": "rules_dir",
    # skills
    "skills.dir": "skills_dir",
    # mcp
    "mcp.configPath": "mcp_config_path",
    "mcp.toolLoading": "mcp_tool_loading",
    # web
    "web.enabled": "web_tools_enabled",
    "web.timeoutSeconds": "web_timeout_seconds",
    "web.proxyUrl": "web_proxy_url",
    # context
    "context.windowTokens": "context_window_tokens",
    "context.autoCompactThreshold": "auto_compact_threshold",
    "context.keepRecentMessages": "compact_keep_recent_messages",
    "context.maxIterations": "max_iterations",
    "context.autoContinue": "auto_continue",
    "context.maxAutoContinuations": "max_auto_continuations",
    "context.toolOutputSpillChars": "tool_output_spill_chars",
    "context.microcompactEnabled": "microcompact_enabled",
    "context.microcompactStrategy": "microcompact_strategy",
    "context.microcompactWatermarkRatio": "microcompact_watermark_ratio",
    "context.microcompactToolTokensBudget": "microcompact_tool_tokens_budget",
    "context.microcompactKeepRecentTurns": "microcompact_keep_recent_turns",
    # memory
    "memory.dir": "memory_dir",
    "memory.dbPath": "db_path",
    "memory.notesDir": "notes_dir",
    "memory.workingMaxPerConv": "working_max_per_conv",
    "memory.ragEnabled": "rag_enabled",
    "memory.retrieverProvider": "retriever_provider",
    "memory.llmFactExtractionEnabled": "llm_fact_extraction_enabled",
    # verifier
    "verifier.enabled": "verification_enabled",
    "verifier.softFallback": "verifier_soft_fallback",
    "verifier.samplingRate": "verifier_sampling_rate",
    # server
    "server.host": "api_host",
    "server.port": "api_port",
    "server.logLevel": "log_level",
}

_FORBIDDEN_SECRET_SEGMENTS = frozenset({
    "apikey",
    "api_key",
    "secret",
    "token",
    "password",
    "credential",
    "private_key",
})


def _get_nested(data: dict[str, Any], dot_path: str) -> tuple[bool, Any]:
    cur: Any = data
    for part in dot_path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _set_nested(data: dict[str, Any], dot_path: str, value: Any) -> None:
    parts = dot_path.split(".")
    cur = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _deep_merge_defaults(target: dict[str, Any], defaults: dict[str, Any]) -> bool:
    """Fill missing keys in `target` from `defaults` without overwriting user values."""
    changed = False
    for k, v in defaults.items():
        if k not in target:
            target[k] = copy.deepcopy(v)
            changed = True
        elif isinstance(v, dict) and isinstance(target[k], dict):
            if _deep_merge_defaults(target[k], v):
                changed = True
    return changed


def _deep_update(target: dict[str, Any], patch: dict[str, Any]) -> None:
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(target.get(k), dict):
            _deep_update(target[k], v)
        else:
            target[k] = copy.deepcopy(v)


def _assert_not_secret_path(dot_path: str) -> None:
    if dot_path in JSON_TO_FIELD_MAP:
        return
    for seg in dot_path.lower().replace("-", "_").split("."):
        if any(bad in seg for bad in _FORBIDDEN_SECRET_SEGMENTS):
            raise ValueError(
                f"Refusing to persist secret field '{dot_path}' in settings.json; keep credentials in .env."
            )


def flatten_settings_json(data: dict[str, Any]) -> dict[str, Any]:
    """Convert unified nested `config/settings.json` dict into flat Pydantic Settings kwargs."""
    if not isinstance(data, dict):
        return {}
    flat: dict[str, Any] = {}
    for dot_path, field_name in JSON_TO_FIELD_MAP.items():
        found, val = _get_nested(data, dot_path)
        if not found or val is None:
            continue
        if field_name == "bash_allowed_commands" and isinstance(val, list):
            flat[field_name] = ",".join(str(x).strip() for x in val if str(x).strip())
        else:
            flat[field_name] = val
    return flat


def build_unified_dict_from_settings(settings: Any) -> dict[str, Any]:
    """Build a clean, canonical `config/settings.json` payload from a Pydantic Settings object."""
    allowed_cmds = [
        c.strip()
        for c in str(getattr(settings, "bash_allowed_commands", "")).split(",")
        if c.strip()
    ]
    return {
        "schemaVersion": 1,
        "model": {
            "provider": settings.llm_provider,
            "name": settings.resolved_model(),
            "baseUrl": settings.openai_base_url,
            "maxTokens": settings.llm_max_tokens,
            "reasoningEffort": settings.reasoning_effort,
        },
        "permissions": {
            "mode": settings.permission_mode,
            "bashEnabled": settings.bash_enabled,
            "bashWorkspaceDir": settings.bash_workspace_dir,
            "bashTimeoutSeconds": settings.bash_timeout_seconds,
            "bashMaxOutputChars": settings.bash_max_output_chars,
            "bashAllowedCommands": allowed_cmds,
            "trustedDirectories": [],
        },
        "tools": {
            "rtkEnabled": getattr(settings, "rtk_enabled", True),
            "hooksEnabled": getattr(settings, "hooks_enabled", True),
        },
        "hooks": {
            "PreToolUse": [],
            "PostToolUse": [],
            "SessionStart": [],
            "UserPromptSubmit": [],
            "Stop": [],
        },
        "outputStyle": {
            "active": settings.output_style,
            "stylesDir": settings.styles_dir,
        },
        "rules": {
            "dir": settings.rules_dir,
            "enabled": {},
        },
        "skills": {
            "dir": settings.skills_dir,
            "enabled": {},
        },
        "mcp": {
            "configPath": settings.mcp_config_path,
            "toolLoading": settings.mcp_tool_loading,
        },
        "web": {
            "enabled": settings.web_tools_enabled,
            "timeoutSeconds": settings.web_timeout_seconds,
            "proxyUrl": settings.web_proxy_url,
        },
        "context": {
            "windowTokens": settings.context_window_tokens,
            "autoCompactThreshold": settings.auto_compact_threshold,
            "keepRecentMessages": settings.compact_keep_recent_messages,
            "maxIterations": settings.max_iterations,
            "autoContinue": getattr(settings, "auto_continue", True),
            "maxAutoContinuations": getattr(settings, "max_auto_continuations", 3),
            "toolOutputSpillChars": getattr(settings, "tool_output_spill_chars", 8000),
            "microcompactEnabled": getattr(settings, "microcompact_enabled", True),
            "microcompactStrategy": getattr(settings, "microcompact_strategy", "hysteresis"),
            "microcompactWatermarkRatio": getattr(settings, "microcompact_watermark_ratio", 0.65),
            "microcompactToolTokensBudget": getattr(settings, "microcompact_tool_tokens_budget", 12000),
            "microcompactKeepRecentTurns": getattr(settings, "microcompact_keep_recent_turns", 2),
        },
        "memory": {
            "dir": settings.memory_dir,
            "dbPath": settings.db_path,
            "notesDir": settings.notes_dir,
            "workingMaxPerConv": settings.working_max_per_conv,
            "ragEnabled": settings.rag_enabled,
            "retrieverProvider": settings.retriever_provider,
            "llmFactExtractionEnabled": settings.llm_fact_extraction_enabled,
        },
        "verifier": {
            "enabled": settings.verification_enabled,
            "softFallback": settings.verifier_soft_fallback,
            "samplingRate": settings.verifier_sampling_rate,
        },
        "server": {
            "host": settings.api_host,
            "port": settings.api_port,
            "logLevel": settings.log_level,
        },
    }


def _read_legacy_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


class SettingsStore:
    """Thread-safe / async-safe atomic manager for MIA's unified `~/.mia/settings.json`."""

    def __init__(self, path: str | None = None) -> None:
        self._path = Path(path or default_settings_path()).expanduser()
        self._lock = asyncio.Lock()
        self._data: dict[str, Any] = {}
        self._load_sync()

    @property
    def path(self) -> Path:
        return self._path

    def _load_sync(self) -> None:
        if not self._path.is_file():
            self._data = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._data = raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to read unified settings '%s': %s", self._path, e)
            self._data = {}

    def _save_atomic_sync(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self._path)

    def ensure_initialized_sync(self, settings: Any) -> dict[str, Any]:
        """Ensure `config/settings.json` exists with canonical sections and migrate legacy states."""
        defaults = build_unified_dict_from_settings(settings)

        # Migrate any legacy per-directory state files on first creation
        if not self._path.is_file():
            legacy_style = _read_legacy_json(Path(settings.styles_dir) / ".state.json")
            if legacy_style.get("active"):
                defaults["outputStyle"]["active"] = str(legacy_style["active"])

            legacy_rules = _read_legacy_json(Path(settings.rules_dir) / ".registry.json")
            rules_path = Path(settings.rules_dir)
            if rules_path.is_dir():
                for md_file in sorted(rules_path.glob("*.md"), key=lambda p: p.name.lower()):
                    if not md_file.name.startswith("."):
                        defaults["rules"]["enabled"].setdefault(md_file.stem, True)
            for k, v in legacy_rules.items():
                if isinstance(v, dict) and "enabled" in v:
                    defaults["rules"]["enabled"][str(k)] = bool(v["enabled"])

            legacy_skills = _read_legacy_json(Path(settings.skills_dir) / ".registry.json")
            for k, v in legacy_skills.items():
                if isinstance(v, dict) and "enabled" in v:
                    defaults["skills"]["enabled"][str(k)] = bool(v["enabled"])

            self._data = defaults
            self._save_atomic_sync()
            logger.info("Initialized unified settings file at %s", self._path)
            return self.get_data()

        changed = _deep_merge_defaults(self._data, defaults)
        if changed:
            self._save_atomic_sync()
        return self.get_data()

    def get_data(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def get_dot(self, dot_path: str, default: Any = None) -> Any:
        found, val = _get_nested(self._data, dot_path)
        return copy.deepcopy(val) if found else default

    async def set_dot(self, dot_path: str, value: Any) -> dict[str, Any]:
        """Atomically set a single dot-path value and persist to disk."""
        clean_path = (dot_path or "").strip()
        if not clean_path:
            raise ValueError("Setting key cannot be empty.")
        _assert_not_secret_path(clean_path)

        async with self._lock:
            _set_nested(self._data, clean_path, value)
            await asyncio.to_thread(self._save_atomic_sync)
            return copy.deepcopy(self._data)

    def set_dot_nowait(self, dot_path: str, value: Any) -> None:
        """Update in-memory value immediately and persist atomically (safe from sync methods)."""
        clean_path = (dot_path or "").strip()
        if not clean_path:
            raise ValueError("Setting key cannot be empty.")
        _assert_not_secret_path(clean_path)

        _set_nested(self._data, clean_path, value)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._flush_locked())
        except RuntimeError:
            self._save_atomic_sync()

    async def _flush_locked(self) -> None:
        try:
            async with self._lock:
                await asyncio.to_thread(self._save_atomic_sync)
        except Exception as e:
            logger.warning("Failed to persist unified settings '%s': %s", self._path, e)

    async def patch(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Deep-merge a partial dict update into `config/settings.json` atomically."""
        if not isinstance(updates, dict):
            raise ValueError("Settings patch must be a JSON object.")

        def _check_keys(prefix: str, obj: dict[str, Any]) -> None:
            for k, v in obj.items():
                full = f"{prefix}.{k}" if prefix else str(k)
                _assert_not_secret_path(full)
                if isinstance(v, dict):
                    _check_keys(full, v)

        _check_keys("", updates)

        async with self._lock:
            _deep_update(self._data, updates)
            await asyncio.to_thread(self._save_atomic_sync)
            return copy.deepcopy(self._data)

    def get_enabled_map(self, section: str) -> dict[str, bool]:
        """Read `{name: bool}` toggle map from `<section>.enabled` (e.g. `rules`, `skills`)."""
        raw = self.get_dot(f"{section}.enabled", {})
        if not isinstance(raw, dict):
            return {}
        return {str(k): bool(v) for k, v in raw.items()}

    async def set_enabled_entry(self, section: str, name: str, enabled: bool) -> None:
        async with self._lock:
            sec = self._data.setdefault(section, {})
            if not isinstance(sec, dict):
                sec = {}
                self._data[section] = sec
            enabled_map = sec.setdefault("enabled", {})
            if not isinstance(enabled_map, dict):
                enabled_map = {}
                sec["enabled"] = enabled_map
            enabled_map[str(name)] = bool(enabled)
            await asyncio.to_thread(self._save_atomic_sync)

    async def remove_enabled_entry(self, section: str, name: str) -> None:
        async with self._lock:
            sec = self._data.get(section)
            if isinstance(sec, dict) and isinstance(sec.get("enabled"), dict):
                if name in sec["enabled"]:
                    sec["enabled"].pop(name, None)
                    await asyncio.to_thread(self._save_atomic_sync)
