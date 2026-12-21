"""API routes for the Personal AI Agent.

POST /chat        — Send a message and get a response
POST /chat/stream — Send a message and stream thinking/tools/answer via SSE
GET  /memory      — View profile and recent facts
GET  /health      — Service health check

CRITICAL: Agent access MUST go through request.app.state.agent — this is
          the ONLY sanctioned DI path. NO module-level imports of get_agent().
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.models.schemas import (
    ChatRequest,
    ChatResponse,
    CommandRequest,
    CompactRequest,
    EffortRequest,
    HealthResponse,
    MCPAddRequest,
    MCPToggleRequest,
    MemoryResponse,
    NewSessionRequest,
    PermissionRequest,
    RuleAddRequest,
    RuleToggleRequest,
    SkillInstallRequest,
    SkillToggleRequest,
    StyleSelectRequest,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _get_agent_from_request(request: Request):
    """Extract agent from app.state — the ONLY sanctioned DI path.

    Raises:
        RuntimeError: If agent not initialized in startup.
    """
    agent = getattr(request.app.state, "agent", None)
    if agent is None:
        raise RuntimeError("Agent not initialized. Ensure startup completed.")
    return agent


@router.get("/health", response_model=HealthResponse)
async def health(request: Request) -> HealthResponse:
    """Health check endpoint."""
    from app.config import Settings
    settings = Settings()

    agent = getattr(request.app.state, "agent", None)
    if agent is None:
        return HealthResponse(status="starting")
    return HealthResponse(
        status="ok",
        provider=settings.llm_provider,
        model=settings.resolved_model(),
        effort=agent.get_reasoning_effort(),
        permission_mode=agent.get_permission_mode(),
        output_style=agent.get_output_style(),
        workspace_dir=getattr(agent, "workspace_dir", "") or str(settings.resolved_workspace_dir()),
        context_window_tokens=settings.context_window_tokens,
        auto_compact_threshold=settings.auto_compact_threshold,
    )


@router.post("/chat", response_model=ChatResponse)
async def chat(request: Request, body: ChatRequest) -> ChatResponse:
    """Chat with the agent (also supports `/commands`)."""
    agent = _get_agent_from_request(request)
    conv_id = body.conversation_id or str(uuid.uuid4())

    if agent.commands and agent.commands.is_command(body.message):
        cmd_res = await agent.commands.execute(body.message, conv_id)
        return ChatResponse(
            response=cmd_res.message,
            conversation_id=cmd_res.conversation_id,
        )

    result = await agent.run(
        user_message=body.message,
        conversation_id=conv_id,
    )

    return ChatResponse(
        response=result.content or "",
        conversation_id=conv_id,
    )


def _format_sse(event_type: str, payload: dict) -> str:
    """Format a single Server-Sent Event frame."""
    return f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/chat/stream")
async def chat_stream(request: Request, body: ChatRequest) -> StreamingResponse:
    """Stream agent thinking, tool activity, answer deltas, verification, or `/commands` via SSE."""
    agent = _get_agent_from_request(request)
    conv_id = body.conversation_id or str(uuid.uuid4())

    async def event_generator() -> AsyncIterator[str]:
        if agent.commands and agent.commands.is_command(body.message):
            cmd_res = await agent.commands.execute(body.message, conv_id)
            yield _format_sse("meta", {"type": "meta", "conversation_id": cmd_res.conversation_id})
            yield _format_sse("command", {"type": "command", **cmd_res.to_dict()})
            done_payload = {
                "type": "done",
                "conversation_id": cmd_res.conversation_id,
                "content": cmd_res.message,
                "revised": False,
                "effort": agent.get_reasoning_effort(),
                "permission_mode": agent.get_permission_mode(),
                "output_style": agent.get_output_style(),
                "is_command": True,
                "action": cmd_res.action,
                "command_data": cmd_res.data,
            }
            if cmd_res.data.get("context"):
                done_payload["context"] = cmd_res.data["context"]
            yield _format_sse("done", done_payload)
            return

        yield _format_sse("meta", {"type": "meta", "conversation_id": conv_id})
        try:
            async for event in agent.run_stream(
                user_message=body.message,
                conversation_id=conv_id,
            ):
                if await request.is_disconnected():
                    logger.info("SSE client disconnected for conv=%s", conv_id)
                    break
                payload = {"type": event.type, **event.data}
                if event.delta:
                    payload["delta"] = event.delta
                yield _format_sse(event.type, payload)
        except asyncio.CancelledError:
            logger.info("SSE stream cancelled for conv=%s", conv_id)
            raise

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/memory", response_model=MemoryResponse)
async def memory(request: Request) -> MemoryResponse:
    """View current memory state."""
    agent = _get_agent_from_request(request)
    memory_mgr = agent._memory

    profile = await memory_mgr.markdown.get_profile()
    facts = await memory_mgr.markdown.get_top_k_facts(k=10)

    return MemoryResponse(profile=profile, recent_facts=facts)


# ── Slash Commands, Effort, Context/Compact, Sessions, MCP & Skills ─


@router.post("/command")
async def run_command_endpoint(request: Request, body: CommandRequest) -> dict:
    """Execute a slash command directly."""
    agent = _get_agent_from_request(request)
    if not agent.commands:
        raise HTTPException(status_code=503, detail="Command router not initialized.")
    conv_id = body.conversation_id or str(uuid.uuid4())
    res = await agent.commands.execute(body.command, conv_id)
    return res.to_dict()


@router.get("/effort")
async def get_effort(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    return {"effort": agent.get_reasoning_effort()}


@router.post("/effort")
async def set_effort(request: Request, body: EffortRequest) -> dict:
    agent = _get_agent_from_request(request)
    try:
        updated = await agent.set_reasoning_effort(body.effort, conv_id=body.conversation_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"effort": updated}


@router.get("/context/{conv_id}")
async def get_context_status(request: Request, conv_id: str) -> dict:
    agent = _get_agent_from_request(request)
    usage = await agent.get_context_usage(conv_id)
    if usage is None:
        raise HTTPException(status_code=503, detail="Context tracker unavailable.")
    payload = usage.to_dict()
    if agent.compactor is not None and hasattr(agent.compactor, "inspect_breakdown"):
        try:
            bd = await agent.compactor.inspect_breakdown(conv_id)
            payload["spills"] = bd.get("spills", [])
            payload["spill_threshold_chars"] = bd.get("spill_threshold_chars", 0)
            payload["microcompact"] = bd.get("microcompact", {})
            payload["active_files"] = bd.get("active_files", [])
        except Exception:
            pass
    return payload


@router.post("/compact")
async def trigger_compact(request: Request, body: CompactRequest) -> dict:
    agent = _get_agent_from_request(request)
    res = await agent.compact_context(body.conversation_id, focus=body.focus, force=True)
    usage = await agent.get_context_usage(body.conversation_id)
    return {
        "compact": res.to_dict(),
        "context": usage.to_dict() if usage else None,
    }


@router.get("/sessions")
async def list_sessions(request: Request, limit: int = 30) -> dict:
    agent = _get_agent_from_request(request)
    sessions = await agent._memory.sqlite.list_conversations(limit=max(1, min(100, limit)))
    return {"sessions": sessions}


@router.post("/sessions/new")
async def create_session(request: Request, body: NewSessionRequest) -> dict:
    agent = _get_agent_from_request(request)
    new_id = str(uuid.uuid4())
    sess = await agent._memory.sqlite.create_conversation(
        new_id,
        title=body.title,
        reasoning_effort=agent.get_reasoning_effort(),
    )
    usage = await agent.get_context_usage(new_id)
    return {"session": sess, "context": usage.to_dict() if usage else None}


@router.post("/sessions/{conv_id}/resume")
async def resume_session(request: Request, conv_id: str) -> dict:
    agent = _get_agent_from_request(request)
    resolved = await agent._memory.sqlite.resolve_conversation(conv_id)
    if resolved is None:
        raise HTTPException(status_code=404, detail=f"Session '{conv_id}' not found.")
    restored = await agent._memory.restore_conversation(resolved["id"])
    if restored is None:
        raise HTTPException(status_code=404, detail=f"Session '{conv_id}' could not be restored.")
    saved_effort = restored.get("reasoning_effort") or ""
    if saved_effort in ("off", "low", "medium", "high", "xhigh"):
        await agent.set_reasoning_effort(saved_effort, conv_id=None)
    msgs = agent._memory.working.get_messages(restored["id"])
    usage = await agent.get_context_usage(restored["id"])
    return {
        "session": restored,
        "messages": [{"role": m.role, "content": m.content or ""} for m in msgs],
        "effort": agent.get_reasoning_effort(),
        "context": usage.to_dict() if usage else None,
    }


@router.get("/mcp")
async def list_mcp_servers(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.mcp:
        return {"servers": {}}
    return {"servers": agent.mcp.list_servers()}


@router.post("/mcp")
async def add_mcp_server(request: Request, body: MCPAddRequest) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.mcp:
        raise HTTPException(status_code=503, detail="MCPManager unavailable.")
    try:
        info = await agent.mcp.add_server(
            name=body.name,
            transport=body.transport,
            command=body.command,
            args=body.args,
            url=body.url,
            headers=body.headers,
            env=body.env,
            cwd=body.cwd,
            connect=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"server": info}


@router.post("/mcp/{name}/toggle")
async def toggle_mcp_server(request: Request, name: str, body: MCPToggleRequest) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.mcp:
        raise HTTPException(status_code=503, detail="MCPManager unavailable.")
    try:
        info = await agent.mcp.set_enabled(name, enabled=body.enabled)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found.")
    return {"server": info}


@router.delete("/mcp/{name}")
async def remove_mcp_server(request: Request, name: str) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.mcp:
        raise HTTPException(status_code=503, detail="MCPManager unavailable.")
    removed = await agent.mcp.remove_server(name)
    if not removed:
        raise HTTPException(status_code=404, detail=f"MCP server '{name}' not found.")
    return {"removed": True, "name": name}


@router.post("/mcp/reload")
async def reload_mcp_servers(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.mcp:
        raise HTTPException(status_code=503, detail="MCPManager unavailable.")
    servers = await agent.mcp.reload()
    return {"servers": servers}


@router.get("/skills")
async def list_skills(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.skills:
        return {"skills": []}
    return {"skills": [s.to_dict() for s in agent.skills.list_skills()]}


@router.post("/skills/install")
async def install_skill(request: Request, body: SkillInstallRequest) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.skills:
        raise HTTPException(status_code=503, detail="SkillManager unavailable.")
    try:
        info = await agent.skills.install_skill(body.source, name_override=body.name)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"skill": info.to_dict()}


@router.post("/skills/{name}/toggle")
async def toggle_skill(request: Request, name: str, body: SkillToggleRequest) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.skills:
        raise HTTPException(status_code=503, detail="SkillManager unavailable.")
    try:
        info = await agent.skills.set_enabled(name, enabled=body.enabled)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"skill": info.to_dict()}


@router.delete("/skills/{name}")
async def remove_skill(request: Request, name: str) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.skills:
        raise HTTPException(status_code=503, detail="SkillManager unavailable.")
    removed = await agent.skills.remove_skill(name)
    if not removed:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found.")
    return {"removed": True, "name": name}


# ── Sandbox Permissions, Rules Layer & Output Styles ───────────────


@router.get("/permission")
async def get_permission(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    from app.security.permissions import PERMISSION_TIERS

    return {
        "mode": agent.get_permission_mode(),
        "tiers": [t.to_dict() for t in PERMISSION_TIERS],
    }


@router.post("/permission")
async def set_permission(request: Request, body: PermissionRequest) -> dict:
    agent = _get_agent_from_request(request)
    try:
        updated = agent.set_permission_mode(body.mode)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return {"mode": updated}


@router.get("/rules")
async def list_rules(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.rules:
        return {"rules": []}
    return {"rules": [r.to_dict() for r in agent.rules.list_rules()]}


@router.post("/rules")
async def add_rule(request: Request, body: RuleAddRequest) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.rules:
        raise HTTPException(status_code=503, detail="RuleManager unavailable.")
    try:
        info = await agent.rules.add_rule(
            name=body.name,
            content=body.content,
            description=body.description,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"rule": info.to_dict()}


@router.post("/rules/{name}/toggle")
async def toggle_rule(request: Request, name: str, body: RuleToggleRequest) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.rules:
        raise HTTPException(status_code=503, detail="RuleManager unavailable.")
    try:
        info = await agent.rules.set_enabled(name, enabled=body.enabled)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"rule": info.to_dict()}


@router.delete("/rules/{name}")
async def remove_rule(request: Request, name: str) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.rules:
        raise HTTPException(status_code=503, detail="RuleManager unavailable.")
    try:
        removed = await agent.rules.remove_rule(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not removed:
        raise HTTPException(status_code=404, detail=f"Rule '{name}' not found.")
    return {"removed": True, "name": name}


@router.get("/styles")
async def list_styles(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.styles:
        return {"active": "default", "styles": []}
    return {
        "active": agent.get_output_style(),
        "styles": [s.to_dict() for s in agent.styles.list_styles()],
    }


@router.post("/styles")
async def select_style(request: Request, body: StyleSelectRequest) -> dict:
    agent = _get_agent_from_request(request)
    if not agent.styles:
        raise HTTPException(status_code=503, detail="StyleManager unavailable.")
    try:
        info = await agent.set_output_style(body.style)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"active": info.key, "style": info.to_dict()}


# ── Unified Settings JSON (`config/settings.json`) ─────────────────


@router.get("/config")
async def get_unified_config(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    store = getattr(agent, "settings_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Unified SettingsStore unavailable.")
    return {"path": str(store.path), "settings": store.get_data()}


@router.patch("/config")
async def patch_unified_config(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    store = getattr(agent, "settings_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Unified SettingsStore unavailable.")
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("Request body must be a JSON object.")
        updated = await store.patch(body)
        # Apply hot-switchable runtime preferences live
        perm_mode = (body.get("permissions") or {}).get("mode") if isinstance(body.get("permissions"), dict) else None
        if perm_mode:
            agent.set_permission_mode(str(perm_mode))
        effort = (body.get("model") or {}).get("reasoningEffort") if isinstance(body.get("model"), dict) else None
        if effort:
            await agent.set_reasoning_effort(str(effort), conv_id=None)
        style_key = (body.get("outputStyle") or {}).get("active") if isinstance(body.get("outputStyle"), dict) else None
        if style_key and agent.styles:
            await agent.set_output_style(str(style_key))
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"path": str(store.path), "settings": store.get_data()}


# ── Lifecycle Hooks (`PreToolUse`/`PostToolUse`/`SessionStart`/`Stop`) ──


@router.get("/hooks")
async def get_hooks_status(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    hm = getattr(agent, "hooks", None)
    if hm is None:
        raise HTTPException(status_code=503, detail="HookManager unavailable.")
    return {"summary": hm.summary(), "hooks": hm.list_hooks()}


@router.post("/hooks/reload")
async def reload_hooks(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    hm = getattr(agent, "hooks", None)
    if hm is None:
        raise HTTPException(status_code=503, detail="HookManager unavailable.")
    counts = hm.reload_from_settings_store(getattr(agent, "settings_store", None))
    return {"summary": hm.summary(), "counts": counts, "hooks": hm.list_hooks()}


@router.post("/hooks/toggle")
async def toggle_hooks(request: Request) -> dict:
    agent = _get_agent_from_request(request)
    hm = getattr(agent, "hooks", None)
    if hm is None:
        raise HTTPException(status_code=503, detail="HookManager unavailable.")
    body = await request.json()
    enabled = bool(body.get("enabled", not hm.enabled)) if isinstance(body, dict) else (not hm.enabled)
    hm.set_enabled(enabled)
    store = getattr(agent, "settings_store", None)
    if store is not None:
        await store.set_dot("tools.hooksEnabled", enabled)
    return {"summary": hm.summary()}
