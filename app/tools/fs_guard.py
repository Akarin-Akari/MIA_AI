"""Shared 4-tier filesystem permission guard, sensitive-file barrier, and atomic I/O helpers.

DRY security layer shared by `read_file`, `write_file`, `edit_file`, `find_files`, and `grep_search`:
- Enforces MIA's 4-tier PermissionController (`readonly` / `workspace-write` / `full-audited` / `unrestricted`)
- Integrates `SelfVerifier.audit_action()` for `full-audited` writes & out-of-workspace reads
- Reuses `BashTool._is_sensitive_path` rules to protect `.env`, private keys, `.ssh`, `.git/config`
- Protects macOS users from unsolicited TCC popups when searching from `~`
- Provides crash-safe atomic writes (`{path}.tmp` -> `os.replace`)
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any, Iterable

from app.security.macos_permissions import format_macos_tcc_guidance, is_macos
from app.security.permissions import PermissionController
from app.tools.bash import POLICY_BLOCKED_PREFIX, BashTool

# Always skipped during recursive find/grep to keep output fast & clean
DEFAULT_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    "dist",
    "build",
    ".tox",
    ".idea",
    ".vscode",
    "target",
})

# Skipped ONLY when scanning directly from user home root (~) to avoid macOS TCC popup storms
HOME_ROOT_SKIP_DIRS: frozenset[str] = frozenset({
    "Desktop",
    "Documents",
    "Downloads",
    "Library",
    "Pictures",
    "Movies",
    "Music",
    "Applications",
    "Public",
    ".Trash",
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
})

_CATASTROPHIC_WRITE_PREFIXES: tuple[str, ...] = (
    "/System",
    "/usr/bin",
    "/usr/sbin",
    "/bin",
    "/sbin",
    "/etc",
    "/private/etc",
    "/var/db",
)


class FilesystemGuard:
    """Unified path resolver and 4-tier sandbox policy enforcer for native filesystem tools."""

    def __init__(
        self,
        *,
        workspace_dir: str = ".",
        permission_controller: PermissionController | None = None,
        verifier: Any = None,
        redact_values: Iterable[str] = (),
        extra_readable_dirs: Iterable[str | Path] = (),
    ) -> None:
        self._workspace_root = Path(workspace_dir).expanduser().resolve()
        self._permissions = permission_controller or PermissionController("readonly")
        self._verifier = verifier
        self._redact_values = tuple(
            v for v in redact_values if isinstance(v, str) and len(v) >= 6
        )
        self._extra_readable_dirs: tuple[Path, ...] = tuple(
            Path(d).expanduser().resolve() for d in extra_readable_dirs if str(d).strip()
        )

    @property
    def workspace_root(self) -> Path:
        return self._workspace_root

    @property
    def mode(self) -> str:
        return self._permissions.mode

    def is_in_workspace(self, resolved: Path) -> bool:
        return resolved == self._workspace_root or self._workspace_root in resolved.parents

    def is_in_extra_readable(self, resolved: Path) -> bool:
        return any(
            resolved == allowed or allowed in resolved.parents
            for allowed in self._extra_readable_dirs
        )

    def is_sensitive(self, raw_arg: str, resolved: Path) -> bool:
        """Check whether a path points to `.env`, private keys, `.ssh`, or `.git/config`."""
        raw_parts = Path(raw_arg).parts
        if ".ssh" in raw_parts or ".ssh" in resolved.parts:
            return True
        # Check filename rules regardless of whether inside workspace
        fname_set = {Path(raw_arg).name.lower(), resolved.name.lower()}
        for fname in fname_set:
            if fname in {".env.example", ".env.sample", ".env.template"}:
                continue
            if fname == ".env" or fname.startswith(".env."):
                return True
            if fname in {"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".netrc", ".npmrc", ".pypirc", "credentials.json", "secrets.json"}:
                return True
            if fname.endswith((".pem", ".key", ".p12", ".pfx", ".keystore")):
                return True
            if fname.startswith(("id_rsa", "id_ed25519")):
                return True
        if self.is_in_workspace(resolved):
            return BashTool._is_sensitive_path(raw_arg, resolved, self._workspace_root)
        return False

    def is_git_internal(self, resolved: Path) -> bool:
        parts = resolved.parts
        return ".git" in parts

    def resolve_path(self, raw_path: str) -> Path:
        raw = (raw_path or ".").strip()
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = self._workspace_root / p
        return p.resolve()

    def redact(self, text: str) -> str:
        for secret in self._redact_values:
            if secret in text:
                text = text.replace(secret, "[REDACTED]")
        return text

    def format_os_error(self, target: Path, exc: OSError) -> str:
        if isinstance(exc, PermissionError) and is_macos() and exc.errno in (errno.EPERM, errno.EACCES):
            return f"ERROR: Permission denied on '{target}'.\n\n[macOS TCC Hint]\n{format_macos_tcc_guidance(target)}"
        return f"ERROR: Filesystem error on '{target}': {type(exc).__name__}: {exc}"

    async def check_read(self, raw_path: str, *, action_label: str = "read_file") -> tuple[Path | None, str | None]:
        """Validate a read/search path against the active 4-tier permission mode."""
        raw = (raw_path or "").strip()
        if not raw:
            return None, "ERROR: 'path' must be a non-empty string."

        mode = self._permissions.mode
        if mode in ("readonly", "workspace-write") and raw.startswith("~"):
            expanded = Path(raw).expanduser().resolve()
            if not self.is_in_workspace(expanded) and not self.is_in_extra_readable(expanded):
                return None, (
                    f"{POLICY_BLOCKED_PREFIX} [{mode}] Path '{raw}' resolves outside workspace "
                    f"'{self._workspace_root}'. Switch to full-audited via `/perm` if needed."
                )

        try:
            resolved = self.resolve_path(raw)
        except OSError as e:
            return None, f"ERROR: Invalid path '{raw}': {e}"

        in_ws = self.is_in_workspace(resolved)
        in_extra_readable = self.is_in_extra_readable(resolved)
        sensitive = self.is_sensitive(raw, resolved)

        if mode in ("readonly", "workspace-write"):
            if not in_ws and not in_extra_readable:
                return None, (
                    f"{POLICY_BLOCKED_PREFIX} [{mode}] Path '{raw}' resolves outside workspace "
                    f"'{self._workspace_root}'."
                )
            if sensitive:
                return None, f"{POLICY_BLOCKED_PREFIX} [{mode}] Reading sensitive file '{raw}' is forbidden."
            return resolved, None

        if mode == "full-audited":
            # Fast-path: non-sensitive reads inside workspace or tool spill dir skip LLM audit
            if (in_ws or in_extra_readable) and not sensitive:
                return resolved, None
            if sensitive:
                return None, f"{POLICY_BLOCKED_PREFIX} [full-audited] Reading sensitive credential file '{raw}' is forbidden."
            if self._verifier is None:
                return None, (
                    f"{POLICY_BLOCKED_PREFIX} [full-audited] Self-Verifier is required to audit "
                    f"out-of-workspace read '{resolved}'."
                )
            audit = await self._verifier.audit_action(
                action_type=action_label,
                target=str(resolved),
                detail=f"out-of-workspace read; workspace={self._workspace_root}",
            )
            if not audit.approved:
                return None, (
                    f"{POLICY_BLOCKED_PREFIX} [full-audited] Self-Verifier rejected {action_label} "
                    f"(risk={audit.risk_level}): {audit.reason}"
                )
            return resolved, None

        # unrestricted (YOLO): governed by system prompt & rules
        return resolved, None

    async def check_write(
        self,
        raw_path: str,
        *,
        action_label: str = "write_file",
        detail: str = "",
    ) -> tuple[Path | None, str | None]:
        """Validate a write/edit path against the active 4-tier permission mode."""
        raw = (raw_path or "").strip()
        if not raw:
            return None, "ERROR: 'path' must be a non-empty string."

        mode = self._permissions.mode
        if mode == "readonly":
            return None, (
                f"{POLICY_BLOCKED_PREFIX} [readonly] '{action_label}' is disabled in readonly mode. "
                "Switch to workspace-write or higher via `/perm`."
            )

        try:
            resolved = self.resolve_path(raw)
        except OSError as e:
            return None, f"ERROR: Invalid path '{raw}': {e}"

        in_ws = self.is_in_workspace(resolved)
        sensitive = self.is_sensitive(raw, resolved)

        if mode == "workspace-write":
            if not in_ws:
                return None, (
                    f"{POLICY_BLOCKED_PREFIX} [workspace-write] Target '{raw}' resolves outside "
                    f"workspace '{self._workspace_root}'."
                )
            if sensitive:
                return None, f"{POLICY_BLOCKED_PREFIX} [workspace-write] Writing sensitive file '{raw}' is forbidden."
            if self.is_git_internal(resolved):
                return None, f"{POLICY_BLOCKED_PREFIX} [workspace-write] Modifying internal '.git' metadata is forbidden."
            return resolved, None

        if mode == "full-audited":
            resolved_str = str(resolved)
            for prefix in _CATASTROPHIC_WRITE_PREFIXES:
                if resolved_str == prefix or resolved_str.startswith(prefix + "/"):
                    return None, (
                        f"{POLICY_BLOCKED_PREFIX} [full-audited] Writing to protected OS directory "
                        f"'{resolved}' is forbidden."
                    )
            if sensitive:
                return None, f"{POLICY_BLOCKED_PREFIX} [full-audited] Modifying sensitive file '{raw}' is forbidden."
            if self._verifier is None:
                return None, (
                    f"{POLICY_BLOCKED_PREFIX} [full-audited] Self-Verifier is required to audit "
                    f"{action_label} on '{resolved}'."
                )
            audit = await self._verifier.audit_action(
                action_type=action_label,
                target=f"{action_label} -> {resolved}",
                detail=detail or f"workspace={self._workspace_root}",
            )
            if not audit.approved:
                return None, (
                    f"{POLICY_BLOCKED_PREFIX} [full-audited] Self-Verifier rejected {action_label} "
                    f"(risk={audit.risk_level}): {audit.reason}"
                )
            return resolved, None

        # unrestricted (YOLO)
        return resolved, None

    @staticmethod
    def atomic_write_text_sync(path: Path, content: str) -> None:
        """Crash-safe atomic text write using `{path}.tmp` -> `os.replace`."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".mia.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
