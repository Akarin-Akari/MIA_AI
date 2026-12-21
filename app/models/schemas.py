"""API request/response schemas.

Pydantic v2 models for FastAPI endpoint validation.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    """POST /chat request body."""

    message: str = Field(..., min_length=1, description="User message")
    conversation_id: str | None = Field(
        default=None,
        description="Conversation ID for context continuity. Auto-generated if omitted.",
    )


class ChatResponse(BaseModel):
    """POST /chat response body."""

    response: str = Field(..., description="Agent's response")
    conversation_id: str = Field(..., description="Conversation ID used")


class HealthResponse(BaseModel):
    """GET /health response body."""

    status: str = "ok"
    provider: str = ""
    model: str = ""
    effort: str = "low"
    permission_mode: str = "readonly"
    output_style: str = "mia-miao"
    workspace_dir: str = ""
    context_window_tokens: int = 131072
    auto_compact_threshold: float = 0.92


class MemoryResponse(BaseModel):
    """GET /memory response body."""

    profile: dict = Field(default_factory=dict)
    recent_facts: list[str] = Field(default_factory=list)


class CommandRequest(BaseModel):
    """POST /command request body."""

    command: str = Field(..., min_length=1)
    conversation_id: str | None = None


class EffortRequest(BaseModel):
    """POST /effort request body."""

    effort: str = Field(..., description="off | low | medium | high")
    conversation_id: str | None = None


class CompactRequest(BaseModel):
    """POST /compact request body."""

    conversation_id: str = Field(..., min_length=1)
    focus: str = ""


class NewSessionRequest(BaseModel):
    """POST /sessions/new request body."""

    title: str = ""


class MCPAddRequest(BaseModel):
    """POST /mcp request body."""

    name: str = Field(..., min_length=1)
    transport: str = "stdio"
    command: str = ""
    args: list[str] = Field(default_factory=list)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str = ""


class MCPToggleRequest(BaseModel):
    """POST /mcp/{name}/toggle request body."""

    enabled: bool


class SkillInstallRequest(BaseModel):
    """POST /skills/install request body."""

    source: str = Field(..., min_length=1)
    name: str = ""


class SkillToggleRequest(BaseModel):
    """POST /skills/{name}/toggle request body."""

    enabled: bool


class PermissionRequest(BaseModel):
    """POST /permission request body."""

    mode: str = Field(..., description="readonly | workspace-write | full-audited | unrestricted")


class RuleAddRequest(BaseModel):
    """POST /rules request body."""

    name: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)
    description: str = ""


class RuleToggleRequest(BaseModel):
    """POST /rules/{name}/toggle request body."""

    enabled: bool


class StyleSelectRequest(BaseModel):
    """POST /styles request body."""

    style: str = Field(..., min_length=1)
