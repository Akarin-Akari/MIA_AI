"""DI factory — explicit dependency injection wiring.

build_agent() assembles all components based on Settings and returns
a fully wired AgentExecutor. NO module-level mutable globals.

This is the ONLY place where concrete implementations are selected.
"""

from __future__ import annotations

import logging
from pathlib import Path

from app.agent.compactor import ContextCompactor
from app.agent.core import AgentExecutor
from app.agent.microcompact import create_microcompact_engine
from app.agent.verifier import SelfVerifier
from app.commands.router import SlashCommandRouter
from app.config import Settings
from app.hooks.manager import HookManager
from app.mcp.manager import MCPManager
from app.memory.manager import MemoryManager
from app.memory.markdown_store import MarkdownMemory
from app.memory.retriever import NoOpRetriever
from app.memory.providers.fts5_retriever import FTS5Retriever
from app.memory.sqlite_store import SQLiteStore
from app.memory.working import WorkingMemory
from app.paths import bootstrap_mia_home, default_settings_path
from app.rules.manager import RuleManager
from app.security.permissions import PermissionController
from app.settings_store import SettingsStore
from app.skills.manager import SkillManager
from app.styles.manager import StyleManager
from app.tools.bash import BashTool
from app.tools.dummy import DummyTool
from app.tools.filesystem import (
    EditFileTool,
    FindFilesTool,
    GrepSearchTool,
    ReadFileTool,
    WriteFileTool,
)
from app.tools.fs_guard import FilesystemGuard
from app.tools.load_skill import LoadSkillTool
from app.tools.mcp_lazy import CallMCPTool, ToolSearchTool
from app.tools.mock_search import MockSearchTool
from app.tools.output_guard import ToolOutputGuard
from app.tools.read_notes import ReadNotesTool
from app.tools.registry import ToolRegistry
from app.tools.web_fetch import WebFetchTool
from app.tools.web_search import WebSearchTool
from app.tools.write_note import WriteNoteTool

logger = logging.getLogger(__name__)


async def build_agent(settings: Settings) -> AgentExecutor:
    """Build and wire a complete AgentExecutor from settings.

    This function is the single assembly point for all components.
    All dependencies are explicitly injected — no hidden globals.

    Args:
        settings: Application settings.

    Returns:
        Fully wired AgentExecutor ready for use.
    """
    # ── LLM Client ───────────────────────────────────────────────
    model = settings.resolved_model()

    if settings.llm_provider == "anthropic":
        from app.llm.anthropic_client import AnthropicClient
        llm_client = AnthropicClient(
            api_key=settings.anthropic_api_key,
            model=model,
            max_tokens=settings.llm_max_tokens,
            reasoning_effort=settings.reasoning_effort,
        )
    elif settings.llm_provider == "openai":
        from app.llm.openai_client import OpenAIClient
        llm_client = OpenAIClient(
            api_key=settings.openai_api_key,
            model=model,
            base_url=settings.openai_base_url,
            reasoning_effort=settings.reasoning_effort,
            max_tokens=settings.llm_max_tokens,
        )
    else:
        supported = ", ".join(sorted(["anthropic", "openai"]))
        raise ValueError(
            f"Unsupported LLM provider: '{settings.llm_provider}'. "
            f"Supported providers: [{supported}]. "
            f"Set LLM_PROVIDER env var or llm_provider in .env."
        )

    logger.info("LLM Client: %s (model=%s)", settings.llm_provider, model)

    # ── Bootstrap ~/.mia on default home path & Unified Settings Store
    if Path(settings.settings_path).expanduser().resolve() == Path(default_settings_path()).resolve():
        bootstrap_mia_home()
    settings_store = SettingsStore(path=settings.settings_path)
    settings_store.ensure_initialized_sync(settings)

    workspace_path = settings.resolved_workspace_dir()
    workspace_dir = str(workspace_path)

    # ── Permission Controller & Self-Verifier ───────────────────
    permission_controller = PermissionController(initial_mode=settings.permission_mode)
    verifier = SelfVerifier(
        llm_client=llm_client if settings.verification_enabled else None,
        sampling_rate=settings.verifier_sampling_rate,
        soft_fallback=settings.verifier_soft_fallback,
        enabled=settings.verification_enabled,
    )

    # ── Tool Registry & Generic Hook Bus ─────────────────────────
    # Determine which tool (if any) should have fault injection
    inject_target = settings.inject_failure.strip().lower()

    transcript_dir = Path(settings.memory_dir).expanduser().resolve() / "transcripts"
    hook_manager = HookManager.from_settings_store(
        settings_store,
        workspace_dir=workspace_dir,
        transcript_dir=transcript_dir,
        enabled=settings.hooks_enabled,
    )
    spill_dir = Path(settings.memory_dir).expanduser().resolve() / "tool_outputs"
    output_guard = ToolOutputGuard(
        spill_dir=spill_dir,
        max_inline_chars=settings.tool_output_spill_chars,
        enabled=True,
    )
    tool_registry = ToolRegistry(hook_manager=hook_manager, output_guard=output_guard)
    tool_registry.register(DummyTool())
    tool_registry.register(MockSearchTool(
        inject_failure=(inject_target == "mock_search"),
    ))
    tool_registry.register(WriteNoteTool(
        notes_dir=settings.notes_dir,
        inject_failure=(inject_target == "write_note"),
    ))
    tool_registry.register(ReadNotesTool(
        notes_dir=settings.notes_dir,
    ))
    redact_secrets = [
        settings.openai_api_key,
        settings.anthropic_api_key,
        settings.embedding_api_key,
        settings.rerank_api_key,
        settings.tavily_api_key,
        settings.brave_api_key,
    ]
    fs_guard = FilesystemGuard(
        workspace_dir=workspace_dir,
        permission_controller=permission_controller,
        verifier=verifier,
        redact_values=redact_secrets,
        extra_readable_dirs=[spill_dir],
    )
    tool_registry.register(ReadFileTool(guard=fs_guard))
    tool_registry.register(WriteFileTool(guard=fs_guard))
    tool_registry.register(EditFileTool(guard=fs_guard))
    tool_registry.register(FindFilesTool(guard=fs_guard))
    tool_registry.register(GrepSearchTool(guard=fs_guard))

    if settings.web_tools_enabled:
        tool_registry.register(WebSearchTool(
            timeout_seconds=settings.web_timeout_seconds,
            proxy_url=settings.web_proxy_url,
            tavily_api_key=settings.tavily_api_key,
            brave_api_key=settings.brave_api_key,
        ))
        tool_registry.register(WebFetchTool(
            workspace_dir=workspace_dir,
            timeout_seconds=settings.web_timeout_seconds,
            proxy_url=settings.web_proxy_url,
            permission_controller=permission_controller,
            verifier=verifier,
        ))
    if settings.bash_enabled:
        tool_registry.register(BashTool(
            allowed_commands=settings.bash_allowed_commands,
            workspace_dir=workspace_dir,
            timeout_seconds=settings.bash_timeout_seconds,
            max_output_chars=settings.bash_max_output_chars,
            redact_values=redact_secrets,
            permission_controller=permission_controller,
            verifier=verifier,
            rtk_enabled=settings.rtk_enabled,
        ))

    if inject_target:
        valid_targets = {"mock_search", "write_note"}
        if inject_target in valid_targets:
            logger.warning(
                "INJECT_FAILURE='%s' -- tool '%s' will raise on execute",
                inject_target, inject_target,
            )
        else:
            logger.warning(
                "INJECT_FAILURE='%s' does NOT match any injectable tool (%s). "
                "Fault injection is INACTIVE.",
                inject_target, ", ".join(sorted(valid_targets)),
            )

    # ── Memory Stack ─────────────────────────────────────────────
    # Ensure memory directory exists
    memory_dir = Path(settings.memory_dir)
    memory_dir.mkdir(parents=True, exist_ok=True)

    # Ensure DB directory exists
    db_dir = Path(settings.db_path).parent
    db_dir.mkdir(parents=True, exist_ok=True)

    # Ensure notes directory exists
    notes_dir = Path(settings.notes_dir)
    notes_dir.mkdir(parents=True, exist_ok=True)

    working = WorkingMemory(maxlen=settings.working_max_per_conv)
    markdown = MarkdownMemory(memory_dir=settings.memory_dir)
    sqlite = SQLiteStore(db_path=settings.db_path)
    await sqlite.initialize()

    # Retriever: hybrid (default) > fts5 > noop
    if settings.rag_enabled and settings.retriever_provider == "hybrid":
        from app.memory.providers.embeddings import create_embedding_provider
        from app.memory.providers.hybrid_retriever import HybridRetriever
        from app.memory.providers.reranker import create_reranker

        embedding_provider = create_embedding_provider(
            mode=settings.embedding_mode,
            model=settings.embedding_model,
            api_url=settings.embedding_api_url,
            api_key=settings.embedding_api_key or settings.openai_api_key,
            dimension=settings.embedding_dimension,
            cache_dir=settings.embedding_cache_dir,
        )
        reranker = create_reranker(
            mode=settings.rerank_mode,
            model=settings.rerank_model,
            api_url=settings.rerank_api_url,
            api_key=settings.rerank_api_key,
        )
        retriever = HybridRetriever(
            db_path=settings.db_path,
            embedding_provider=embedding_provider,
            reranker=reranker,
        )
        await retriever.initialize()
        logger.info("Hybrid retriever enabled (vector+fts5+rrf+rerank)")
    elif settings.rag_enabled and settings.retriever_provider == "fts5":
        retriever = FTS5Retriever(db_path=settings.db_path)
        await retriever.initialize()
        logger.info("FTS5 retriever enabled")
    else:
        retriever = NoOpRetriever()

    # ── Skills, Rules, Output Styles & MCP Subsystems ────────────
    skill_manager = SkillManager(skills_dir=settings.skills_dir, settings_store=settings_store)
    tool_registry.register(LoadSkillTool(skill_manager=skill_manager))

    rule_manager = RuleManager(rules_dir=settings.rules_dir, settings_store=settings_store)
    style_manager = StyleManager(
        styles_dir=settings.styles_dir,
        default_style=settings.output_style,
        settings_store=settings_store,
    )

    is_lazy_mcp = settings.mcp_tool_loading == "lazy"
    mcp_manager = MCPManager(
        config_path=settings.mcp_config_path,
        tool_registry=tool_registry,
        lazy_tools=is_lazy_mcp,
    )
    if is_lazy_mcp:
        tool_registry.register(ToolSearchTool(mcp_manager=mcp_manager))
        tool_registry.register(CallMCPTool(mcp_manager=mcp_manager))
    await mcp_manager.connect_all()

    memory_manager = MemoryManager(
        working=working,
        markdown=markdown,
        sqlite=sqlite,
        retriever=retriever,
        llm_client=llm_client if settings.llm_fact_extraction_enabled else None,
        skill_index_provider=skill_manager.build_prompt_index,
        mcp_catalog_provider=mcp_manager.build_prompt_catalog if is_lazy_mcp else None,
        rules_provider=lambda: rule_manager.build_prompt_section(
            permission_controller.mode,
            workspace_dir=workspace_dir,
        ),
        style_provider=style_manager.build_prompt_section,
    )

    # ── Context Compactor & Layer-2 KV-Aware Microcompact ────────
    microcompactor = create_microcompact_engine(
        strategy_name=settings.microcompact_strategy,
        enabled=settings.microcompact_enabled,
        watermark_ratio=settings.microcompact_watermark_ratio,
        tool_tokens_budget=settings.microcompact_tool_tokens_budget,
        keep_recent_tool_turns=settings.microcompact_keep_recent_turns,
        server_cache_edits_supported=False,
    )
    compactor = ContextCompactor(
        llm_client=llm_client,
        memory_manager=memory_manager,
        tool_registry=tool_registry,
        context_window_tokens=settings.context_window_tokens,
        auto_compact_threshold=settings.auto_compact_threshold,
        keep_recent_messages=settings.compact_keep_recent_messages,
        microcompactor=microcompactor,
    )

    # ── Agent Executor ───────────────────────────────────────────
    agent = AgentExecutor(
        llm_client=llm_client,
        tool_registry=tool_registry,
        memory_manager=memory_manager,
        verifier=verifier,
        max_iterations=settings.max_iterations,
        auto_continue=settings.auto_continue,
        max_auto_continuations=settings.max_auto_continuations,
        compactor=compactor,
        microcompactor=microcompactor,
        skill_manager=skill_manager,
        mcp_manager=mcp_manager,
        permission_controller=permission_controller,
        rule_manager=rule_manager,
        style_manager=style_manager,
        settings_store=settings_store,
        workspace_dir=workspace_dir,
    )
    agent.attach_command_router(
        SlashCommandRouter(
            agent=agent,
            skill_manager=skill_manager,
            mcp_manager=mcp_manager,
            rule_manager=rule_manager,
            style_manager=style_manager,
        )
    )

    logger.info(
        "Agent built successfully (provider=%s, model=%s, effort=%s, perm=%s, style=%s, rules=%d, skills=%d, mcp=%d[%s,%d tools])",
        settings.llm_provider,
        model,
        settings.reasoning_effort,
        permission_controller.mode,
        style_manager.active_style_key,
        len(rule_manager.list_rules()),
        len(skill_manager.list_skills()),
        len(mcp_manager.list_servers()),
        settings.mcp_tool_loading,
        mcp_manager.total_catalog_tools(),
    )
    return agent
