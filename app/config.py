"""Application configuration using pydantic-settings.

Loads from .env file with fallback defaults. All settings are centralized here
to maintain a single source of truth for runtime configuration.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, DotEnvSettingsSource, PydanticBaseSettingsSource, SettingsConfigDict

from app.paths import (
    default_db_path,
    default_mcp_config_path,
    default_memory_dir,
    default_notes_dir,
    default_rules_dir,
    default_settings_path,
    default_skills_dir,
    default_styles_dir,
    resolve_dotenv_files,
    resolve_workspace_dir,
)
from app.settings_store import flatten_settings_json


class _UnifiedJsonSettingsSource(PydanticBaseSettingsSource):
    """Pydantic settings source loading non-secret user preferences from `config/settings.json`."""

    def __init__(self, settings_cls: type[BaseSettings], json_path: str) -> None:
        super().__init__(settings_cls)
        self._json_path = Path(json_path)
        self._flat: dict[str, Any] = self._load_flat()

    def _load_flat(self) -> dict[str, Any]:
        if not self._json_path.is_file():
            return {}
        try:
            raw = json.loads(self._json_path.read_text(encoding="utf-8"))
            return flatten_settings_json(raw)
        except (OSError, json.JSONDecodeError):
            return {}

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        if field_name in self._flat:
            return self._flat[field_name], field_name, False
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._flat)


DEFAULT_MODELS: dict[str, str] = {
    "anthropic": "claude-sonnet-4-20250514",
    "openai": "gpt-4o-mini",
}


class Settings(BaseSettings):
    """Application settings loaded from environment variables.

    Attributes:
        llm_provider: "anthropic" or "openai"
        anthropic_api_key: Anthropic API key
        openai_api_key: OpenAI API key
        model_name: Override model name (empty = use DEFAULT_MODELS)
        max_iterations: Max ReAct loop iterations
        db_path: SQLite database file path
        memory_dir: Directory for markdown memory files
        working_max_per_conv: Max messages per conversation in working memory
        rag_enabled: Enable RAG retriever
        retriever_provider: Retriever backend name
        verification_enabled: Enable self-verification
        verifier_soft_fallback: Allow Stage 3 LLM fallback
        verifier_sampling_rate: Stage 3 proactive sampling rate (0.0-1.0)
        log_level: Logging level
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Unified JSON configuration file path (defaults to ~/.mia/settings.json)
    settings_path: str = Field(default_factory=default_settings_path)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Precedence (high -> low): init args > OS env > ~/.mia/settings.json > dotenv (.env) > secrets
        init_kwargs = getattr(init_settings, "init_kwargs", {}) or {}
        resolved_path = (
            init_kwargs.get("settings_path")
            or os.environ.get("SETTINGS_PATH")
            or default_settings_path()
        )
        json_source = _UnifiedJsonSettingsSource(settings_cls, str(resolved_path))
        multi_dotenv = DotEnvSettingsSource(
            settings_cls,
            env_file=resolve_dotenv_files(),
            env_file_encoding="utf-8",
        )
        return (
            init_settings,
            env_settings,
            json_source,
            multi_dotenv,
            file_secret_settings,
        )

    # LLM
    llm_provider: str = "anthropic"
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    openai_base_url: str = ""  # Custom base URL for OpenAI-compatible APIs (e.g. ZhiPu)
    model_name: str = ""
    llm_max_tokens: int = 8192
    reasoning_effort: str = "low"  # "off" | "low" | "medium" | "high" | "xhigh"
    max_iterations: int = 20
    auto_continue: bool = True
    max_auto_continuations: int = 3

    # Context & Auto-Compact (4-layer KV-cache-friendly context engineering)
    context_window_tokens: int = 131072
    auto_compact_threshold: float = 0.92
    compact_keep_recent_messages: int = 6
    tool_output_spill_chars: int = 8000
    microcompact_enabled: bool = True
    microcompact_strategy: str = "hysteresis"  # "hysteresis" | "server_managed"
    microcompact_watermark_ratio: float = 0.65
    microcompact_tool_tokens_budget: int = 12000
    microcompact_keep_recent_turns: int = 2

    # Extensions (Skills, MCP, Rules, Output Styles — stored under ~/.mia by default)
    skills_dir: str = Field(default_factory=default_skills_dir)
    mcp_config_path: str = Field(default_factory=default_mcp_config_path)
    # "lazy" = progressive disclosure (L1 catalog + tool_search + call_mcp_tool, KV-cache friendly)
    # "eager" = register every remote MCP tool directly into LLM tools[] schema
    mcp_tool_loading: str = "lazy"
    rules_dir: str = Field(default_factory=default_rules_dir)
    styles_dir: str = Field(default_factory=default_styles_dir)
    output_style: str = "mia-miao"

    # Permission Sandbox Tier: "readonly" | "workspace-write" | "full-audited" | "unrestricted"
    permission_mode: str = "readonly"

    # Built-in Web Tools (web_search & web_fetch)
    web_tools_enabled: bool = True
    web_proxy_url: str = ""
    web_timeout_seconds: int = 15
    tavily_api_key: str = ""
    brave_api_key: str = ""

    # Memory (stored under ~/.mia/memory by default)
    db_path: str = Field(default_factory=default_db_path)
    memory_dir: str = Field(default_factory=default_memory_dir)
    working_max_per_conv: int = 50
    # Disabled by default to avoid single-slot local LLM KV-cache eviction & queue contention;
    # falls back to fast 0ms heuristic fact extraction. Set true for multi-slot/cloud LLM APIs.
    llm_fact_extraction_enabled: bool = False

    # RAG
    rag_enabled: bool = True
    retriever_provider: str = "hybrid"  # "hybrid" | "fts5" | "noop"

    # Embedding (for hybrid retriever)
    embedding_mode: str = "local"  # "local" | "api"
    embedding_model: str = ""  # auto-detect from mode if empty
    embedding_api_url: str = ""  # OpenAI-compatible endpoint
    embedding_api_key: str = ""  # can reuse openai_api_key
    embedding_dimension: int = 1536  # api mode only
    embedding_cache_dir: str = "F:/models"

    # Reranker (for hybrid retriever)
    rerank_mode: str = "local"  # "local" | "api" | "none"
    rerank_model: str = ""  # auto-detect from mode if empty
    rerank_api_url: str = ""  # Jina/Cohere endpoint
    rerank_api_key: str = ""

    # Verifier
    verification_enabled: bool = True
    verifier_soft_fallback: bool = True
    verifier_sampling_rate: float = 0.1

    # Fault Injection (evaluation)
    inject_failure: str = ""  # Tool name to inject failure into (e.g. "write_note")

    # Notes
    notes_dir: str = Field(default_factory=default_notes_dir)

    # Sandboxed Bash Tool (empty workspace_dir => current cwd, or ~ when run from MIA source root)
    bash_enabled: bool = True
    bash_allowed_commands: str = (
        "ls,pwd,cat,head,tail,wc,grep,rg,find,git,date,uname,whoami,echo,which,du,df"
    )
    bash_workspace_dir: str = ""
    bash_timeout_seconds: int = 10
    bash_max_output_chars: int = 8000

    # Built-in CLI Optimizer (RTK) & Generic Tool Hook Bus
    rtk_enabled: bool = True
    hooks_enabled: bool = True

    # General
    log_level: str = "INFO"
    api_host: str = "0.0.0.0"
    api_port: int = 8000

    @field_validator("llm_provider")
    @classmethod
    def validate_provider(cls, v: str) -> str:
        allowed = {"anthropic", "openai"}
        if v not in allowed:
            raise ValueError(f"llm_provider must be one of {allowed}, got '{v}'")
        return v

    @field_validator("max_iterations")
    @classmethod
    def validate_max_iterations(cls, v: int) -> int:
        if v < 1:
            raise ValueError(f"max_iterations must be >= 1, got {v}")
        return v

    @field_validator("max_auto_continuations")
    @classmethod
    def validate_max_auto_continuations(cls, v: int) -> int:
        if v < 0:
            raise ValueError(f"max_auto_continuations must be >= 0, got {v}")
        return v

    @field_validator("verifier_sampling_rate")
    @classmethod
    def validate_sampling_rate(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError(f"verifier_sampling_rate must be 0.0-1.0, got {v}")
        return v

    @field_validator("bash_timeout_seconds")
    @classmethod
    def validate_bash_timeout(cls, v: int) -> int:
        if not 1 <= v <= 60:
            raise ValueError(f"bash_timeout_seconds must be 1-60, got {v}")
        return v

    @field_validator("bash_max_output_chars")
    @classmethod
    def validate_bash_max_output(cls, v: int) -> int:
        if not 256 <= v <= 100000:
            raise ValueError(f"bash_max_output_chars must be 256-100000, got {v}")
        return v

    @field_validator("reasoning_effort")
    @classmethod
    def validate_reasoning_effort(cls, v: str) -> str:
        allowed = {"off", "low", "medium", "high", "xhigh"}
        norm = v.strip().lower()
        if norm not in allowed:
            raise ValueError(f"reasoning_effort must be one of {sorted(allowed)}, got '{v}'")
        return norm

    @field_validator("context_window_tokens")
    @classmethod
    def validate_context_window(cls, v: int) -> int:
        if v < 1024:
            raise ValueError(f"context_window_tokens must be >= 1024, got {v}")
        return v

    @field_validator("auto_compact_threshold")
    @classmethod
    def validate_auto_compact_threshold(cls, v: float) -> float:
        if not 0.1 <= v <= 0.99:
            raise ValueError(f"auto_compact_threshold must be 0.1-0.99, got {v}")
        return v

    @field_validator("compact_keep_recent_messages")
    @classmethod
    def validate_compact_keep_recent(cls, v: int) -> int:
        if v < 2:
            raise ValueError(f"compact_keep_recent_messages must be >= 2, got {v}")
        return v

    @field_validator("mcp_tool_loading")
    @classmethod
    def validate_mcp_tool_loading(cls, v: str) -> str:
        norm = v.strip().lower()
        if norm not in ("lazy", "eager"):
            raise ValueError("mcp_tool_loading must be 'lazy' or 'eager'")
        return norm

    @field_validator("permission_mode")
    @classmethod
    def validate_permission_mode(cls, v: str) -> str:
        from app.security.permissions import normalize_permission_mode

        return normalize_permission_mode(v)

    def resolved_workspace_dir(self, explicit_cwd: str = "") -> Path:
        """Resolve active workspace directory (CLI --cwd > configured path > cwd / ~)."""
        return resolve_workspace_dir(
            explicit_cwd=explicit_cwd,
            configured_dir=self.bash_workspace_dir,
        )

    def resolved_model(self) -> str:
        """Return configured model or provider default.

        Returns:
            Model name string, never empty.
        """
        if self.model_name:
            return self.model_name
        return DEFAULT_MODELS.get(self.llm_provider, DEFAULT_MODELS["openai"])
