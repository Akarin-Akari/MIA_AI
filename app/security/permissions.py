"""Four-tier sandbox permission model inspired by Claude Code & Codex CLI.

Tiers (from strictest to most permissive):
1. `readonly`        — Strict read-only allowlist inside workspace; no writes.
2. `workspace-write` — Allows dev/build/file writes strictly jailed inside workspace.
3. `full-audited`    — Full filesystem & shell access, gated by Self-Verifier pre-audit.
4. `unrestricted`    — Full shell & filesystem access governed only by system prompt & rules.
"""

from __future__ import annotations

from dataclasses import dataclass

VALID_PERMISSION_MODES: tuple[str, ...] = (
    "readonly",
    "workspace-write",
    "full-audited",
    "unrestricted",
)

_MODE_ALIASES: dict[str, str] = {
    "ro": "readonly",
    "read-only": "readonly",
    "read_only": "readonly",
    "readonly": "readonly",
    "plan": "readonly",
    "ws": "workspace-write",
    "workspace": "workspace-write",
    "workspace_write": "workspace-write",
    "workspace-write": "workspace-write",
    "acceptedits": "workspace-write",
    "accept-edits": "workspace-write",
    "accept_edits": "workspace-write",
    "audited": "full-audited",
    "full_audited": "full-audited",
    "full-audited": "full-audited",
    "verifier": "full-audited",
    "auto": "full-audited",
    "yolo": "unrestricted",
    "unrestricted": "unrestricted",
    "full": "unrestricted",
    "bypass": "unrestricted",
    "bypasspermissions": "unrestricted",
    "bypass-permissions": "unrestricted",
    "bypass_permissions": "unrestricted",
}


@dataclass(frozen=True)
class PermissionTierMeta:
    key: str
    short: str
    label: str
    color: str
    headline: str
    desc: str

    def to_dict(self) -> dict[str, str]:
        return {
            "key": self.key,
            "short": self.short,
            "label": self.label,
            "color": self.color,
            "headline": self.headline,
            "desc": self.desc,
        }


PERMISSION_TIERS: tuple[PermissionTierMeta, ...] = (
    PermissionTierMeta(
        key="readonly",
        short="RO",
        label="READONLY",
        color="#00ff88",
        headline="严格只读沙箱（仅工作区只读命令）",
        desc="仅放行白名单只读命令，禁止任何文件写入/删除、禁止网页下载落盘与越出工作区路径。",
    ),
    PermissionTierMeta(
        key="workspace-write",
        short="WS",
        label="WORKSPACE",
        color="#00f0ff",
        headline="仅限工作区写入（开发主力推荐）",
        desc="允许在当前项目工作区内创建/修改/删除文件、下载文件、运行 python/pytest/uv/git 等开发命令，严禁越出工作区或读取 .env。",
    ),
    PermissionTierMeta(
        key="full-audited",
        short="AUD",
        label="AUDITED",
        color="#f59e0b",
        headline="全路径允许写入（Self-Verifier 事前审查）",
        desc="放开全路径读写与完整 Bash 管道，但每次写入或越界操作执行前必须经 Self-Verifier 硬规则 + LLM 安全审查通过才放行。",
    ),
    PermissionTierMeta(
        key="unrestricted",
        short="YOLO",
        label="UNRESTRICTED",
        color="#ff3366",
        headline="完全无限制模式（仅靠系统提示词 & Rules 约束）",
        desc="关闭代码层命令与路径拦截（仅保留防假死超时与输出截断），所有安全边界完全交由系统提示词与 Rules 规则层软约束。",
    ),
)

PERMISSION_META_BY_KEY: dict[str, PermissionTierMeta] = {t.key: t for t in PERMISSION_TIERS}


def normalize_permission_mode(raw: str) -> str:
    """Normalize a mode string or shorthand alias into a canonical PermissionMode."""
    key = (raw or "").strip().lower()
    if key in _MODE_ALIASES:
        return _MODE_ALIASES[key]
    raise ValueError(
        f"Invalid permission mode '{raw}'. Choose one of: {', '.join(VALID_PERMISSION_MODES)}"
    )


class PermissionController:
    """Shared runtime holder for the active permission tier (explicit DI, no module globals)."""

    def __init__(self, initial_mode: str = "readonly") -> None:
        self._mode = normalize_permission_mode(initial_mode)

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def meta(self) -> PermissionTierMeta:
        return PERMISSION_META_BY_KEY[self._mode]

    def set_mode(self, mode: str) -> str:
        self._mode = normalize_permission_mode(mode)
        return self._mode
