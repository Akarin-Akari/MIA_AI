"""Sandboxed Bash tool with strict command allowlist and defense-in-depth guards.

Security controls (Defense in Depth):
1. No shell execution: uses asyncio.create_subprocess_exec(*argv) — NEVER shell=True.
2. Metacharacter guard: blocks command chaining, pipes, redirections, subshells, newlines.
3. Strict allowlist: only explicitly permitted base command names (no path prefixes).
4. Subcommand & flag guards: read-only git subcommands only; blocks find -exec/-delete,
   rg --pre/--hidden/--no-ignore, git -c/--output, etc.
5. Workspace path jail: resolves symlinks & '..' to ensure file targets stay inside workspace.
6. Sensitive file & secret redaction: blocks .env / private keys / .git/config and strips
   sensitive env vars from child processes plus redacts known secrets from output.
7. Resource bounds: hard timeout with process kill and output truncation.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
from pathlib import Path
from typing import Any, Iterable

from app.security.permissions import PermissionController
from app.tools.base import BaseTool
from app.tools.bin_resolver import find_binary

logger = logging.getLogger(__name__)

POLICY_BLOCKED_PREFIX = "ERROR: [POLICY_BLOCKED]"

DEFAULT_ALLOWED_COMMANDS: tuple[str, ...] = (
    "ls",
    "pwd",
    "cat",
    "head",
    "tail",
    "wc",
    "grep",
    "rg",
    "find",
    "git",
    "date",
    "uname",
    "whoami",
    "echo",
    "which",
    "du",
    "df",
)

# Extra developer commands unlocked in `workspace-write` tier (still strictly jailed to workspace)
WORKSPACE_WRITE_EXTRA_COMMANDS: tuple[str, ...] = (
    "mkdir",
    "touch",
    "cp",
    "mv",
    "rm",
    "sed",
    "tee",
    "chmod",
    "python",
    "python3",
    "pytest",
    "uv",
    "pip",
    "node",
    "npm",
    "npx",
    "sort",
    "uniq",
    "cut",
    "tr",
    "awk",
    "diff",
)

# Local workspace git write subcommands allowed in `workspace-write`
_GIT_WORKSPACE_WRITE_SUBCOMMANDS: frozenset[str] = frozenset({
    "add",
    "commit",
    "checkout",
    "switch",
    "stash",
    "restore",
    "merge",
    "init",
    "mv",
})

# Read-only git subcommands permitted when `git` is in the allowlist
_GIT_READONLY_SUBCOMMANDS: frozenset[str] = frozenset({
    "status",
    "log",
    "diff",
    "branch",
    "show",
    "rev-parse",
    "ls-files",
    "tag",
})

_GIT_FORBIDDEN_GLOBAL_FLAGS: frozenset[str] = frozenset({
    "-c",
    "-C",
    "--config-env",
    "--exec-path",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
})

_GIT_ALLOWED_BRANCH_FLAGS: frozenset[str] = frozenset({
    "-a",
    "--all",
    "-r",
    "--remotes",
    "-v",
    "-vv",
    "--verbose",
    "--list",
    "--show-current",
    "--no-color",
    "--color",
})

_GIT_ALLOWED_TAG_FLAGS: frozenset[str] = frozenset({
    "-l",
    "--list",
    "-n",
    "--sort",
})

_FIND_FORBIDDEN_FLAGS: frozenset[str] = frozenset({
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
    "-delete",
    "-fprint",
    "-fprint0",
    "-fprintf",
    "-fls",
})

_RG_FORBIDDEN_FLAGS: frozenset[str] = frozenset({
    "--pre",
    "--pre-glob",
    "--hidden",
    "-.",
    "--no-ignore",
    "--no-ignore-dot",
    "--no-ignore-vcs",
    "--unrestricted",
    "-u",
    "-uu",
    "-uuu",
})

_COMMANDS_REQUIRING_PATH_CHECK: frozenset[str] = frozenset({
    "ls",
    "cat",
    "head",
    "tail",
    "wc",
    "grep",
    "rg",
    "find",
    "du",
    "df",
    "git",
    "mkdir",
    "touch",
    "cp",
    "mv",
    "rm",
    "sed",
    "tee",
    "chmod",
    "diff",
})

_COMMANDS_REQUIRING_EXPLICIT_FILE: frozenset[str] = frozenset({
    "cat",
    "head",
    "tail",
    "wc",
})

# Sensitive filenames blocked from direct access (templates like .env.example remain readable)
_ALLOWED_ENV_TEMPLATES: frozenset[str] = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
})

_SENSITIVE_EXACT_NAMES: frozenset[str] = frozenset({
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    "secrets.json",
})

_SENSITIVE_SUFFIXES: tuple[str, ...] = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".keystore",
)

_SAFE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "USER",
    "TZ",
)


def parse_allowed_commands(raw: str | Iterable[str]) -> frozenset[str]:
    """Parse comma-separated string or iterable into normalized command allowlist."""
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = list(raw)
    return frozenset(item.strip() for item in items if item and item.strip())


class BashTool(BaseTool):
    """Tier-aware Bash execution tool governed by PermissionController & Self-Verifier."""

    def __init__(
        self,
        allowed_commands: str | Iterable[str] = DEFAULT_ALLOWED_COMMANDS,
        workspace_dir: str = ".",
        timeout_seconds: int = 10,
        max_output_chars: int = 8000,
        redact_values: Iterable[str] = (),
        permission_controller: PermissionController | None = None,
        verifier: Any = None,
        rtk_enabled: bool = True,
    ) -> None:
        self._allowed_commands = parse_allowed_commands(allowed_commands)
        self._workspace_write_commands = self._allowed_commands | frozenset(WORKSPACE_WRITE_EXTRA_COMMANDS)
        self._workspace_root = Path(workspace_dir).resolve()
        self._timeout_seconds = max(1, int(timeout_seconds))
        self._max_output_chars = max(256, int(max_output_chars))
        self._redact_values = tuple(
            v for v in redact_values if isinstance(v, str) and len(v) >= 6
        )
        self._permissions = permission_controller or PermissionController("readonly")
        self._verifier = verifier
        self._rtk_enabled = bool(rtk_enabled)

    @property
    def permission_mode(self) -> str:
        return self._permissions.mode

    @property
    def name(self) -> str:
        return "bash"

    @property
    def description(self) -> str:
        # Keep tool schema description strictly static across permission tier switches
        # so single-slot LLM engines (e.g. llama.cpp) preserve their KV prefix cache.
        # The active tier is communicated at the tail of the system prompt.
        allowed_str = ", ".join(sorted(self._allowed_commands))
        return (
            "Run a local shell command governed by the active 4-tier sandbox permission mode "
            "(readonly / workspace-write / full-audited / unrestricted; see Active Permission Tier in system prompt). "
            f"In readonly mode only [{allowed_str}] inside workspace are allowed; "
            "higher tiers progressively unlock workspace writes, Self-Verifier audited full paths, or unrestricted bash. "
            "Prefer dedicated `web_search` and `web_fetch` for internet queries."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": (
                        "Shell command to execute (subject to the active permission tier: "
                        "readonly / workspace-write / full-audited / unrestricted)."
                    ),
                },
            },
            "required": ["command"],
        }

    # ── Security Validation Helpers ──────────────────────────────────

    @staticmethod
    def _check_shell_metacharacters(command: str) -> str | None:
        """Block shell control operators, subshell expansions, and control chars."""
        for bad in ("\x00", "\n", "\r", "`", "$(", "${"):
            if bad in command:
                return f"Shell expansion or control sequence {bad!r} is forbidden."

        in_single = False
        in_double = False
        escaped = False
        for ch in command:
            if escaped:
                escaped = False
                continue
            if ch == "\\" and not in_single:
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
                continue
            if ch == '"' and not in_single:
                in_double = not in_double
                continue
            if not in_single and not in_double and ch in ";|&><":
                return f"Shell operator {ch!r} is forbidden (single command only; no pipes/chaining/redirection)."

        return None

    @staticmethod
    def _is_sensitive_path(raw_arg: str, resolved: Path, workspace_root: Path) -> bool:
        """Return True if path targets .env, private keys, or .git/config."""
        names_to_check = {Path(raw_arg).name.lower(), resolved.name.lower()}
        for fname in names_to_check:
            if fname in _ALLOWED_ENV_TEMPLATES:
                continue
            if fname == ".env" or fname.startswith(".env."):
                return True
            if fname in _SENSITIVE_EXACT_NAMES:
                return True
            if any(fname.endswith(sfx) for sfx in _SENSITIVE_SUFFIXES):
                return True
            if fname.startswith("id_rsa") or fname.startswith("id_ed25519"):
                return True

        # Check relative path for .git/config or .ssh/
        try:
            rel_parts = resolved.relative_to(workspace_root).parts
        except ValueError:
            return True
        if len(rel_parts) >= 2 and rel_parts[0] == ".git" and rel_parts[1] in {"config", "credentials"}:
            return True
        if ".ssh" in rel_parts:
            return True
        return False

    def _check_single_path_arg(self, raw_arg: str) -> str | None:
        """Validate a single candidate path argument against workspace jail and sensitive patterns."""
        if not raw_arg:
            return None

        if raw_arg.startswith("~"):
            return f"Home directory path {raw_arg!r} is forbidden; stay inside workspace."

        # Check raw path component names before resolution as well
        raw_parts = Path(raw_arg).parts
        if ".ssh" in raw_parts:
            return f"Access to sensitive path {raw_arg!r} is forbidden."

        is_explicit_path = (
            raw_arg.startswith("/")
            or raw_arg.startswith("./")
            or raw_arg.startswith("../")
            or ".." in raw_parts
            or "/" in raw_arg
        )

        candidate = Path(raw_arg)
        if not candidate.is_absolute():
            candidate = self._workspace_root / candidate

        try:
            resolved = candidate.resolve()
        except OSError:
            return f"Unable to resolve path {raw_arg!r}."

        in_workspace = resolved == self._workspace_root or self._workspace_root in resolved.parents

        # Absolute paths, traversal paths, or any existing file/symlink must remain in workspace
        if is_explicit_path or candidate.exists() or candidate.is_symlink():
            if not in_workspace:
                return f"Path {raw_arg!r} resolves outside workspace '{self._workspace_root}'."
            if self._is_sensitive_path(raw_arg, resolved, self._workspace_root):
                return f"Access to sensitive file {raw_arg!r} is forbidden."
        else:
            # Even non-existent literal filenames like '.env' must be blocked
            if self._is_sensitive_path(raw_arg, resolved, self._workspace_root):
                return f"Access to sensitive file {raw_arg!r} is forbidden."

        return None

    def _validate_git(self, args: list[str], *, allow_workspace_writes: bool = False) -> str | None:
        """Restrict git subcommands according to permission tier."""
        if not args:
            return "git requires a subcommand (e.g. status, log, diff, branch, show)."

        subcmd_idx: int | None = None
        for i, tok in enumerate(args):
            if tok in _GIT_FORBIDDEN_GLOBAL_FLAGS or any(
                tok.startswith(f"{flag}=") for flag in _GIT_FORBIDDEN_GLOBAL_FLAGS
            ):
                return f"git global option {tok!r} is forbidden."
            if not tok.startswith("-"):
                subcmd_idx = i
                break

        if subcmd_idx is None:
            return "git requires a subcommand (e.g. status, log, diff, branch, show)."

        subcmd = args[subcmd_idx]
        sub_args = args[subcmd_idx + 1:]

        permitted = (
            _GIT_READONLY_SUBCOMMANDS | _GIT_WORKSPACE_WRITE_SUBCOMMANDS
            if allow_workspace_writes
            else _GIT_READONLY_SUBCOMMANDS
        )
        if subcmd not in permitted:
            allowed = ", ".join(sorted(permitted))
            return f"git subcommand {subcmd!r} is not allowed in current tier. Allowed: [{allowed}]."

        # Block file-writing / external-exec / arbitrary-file-read options across read-only subcommands
        for tok in sub_args:
            if tok in {"--ext-diff", "--textconv", "--no-index", "-o"} or tok.startswith("--output"):
                return f"git option {tok!r} is forbidden."
            if not tok.startswith("-") and ":" in tok:
                _, colon_path = tok.split(":", 1)
                if colon_path:
                    err = self._check_single_path_arg(colon_path)
                    if err:
                        return err

        if subcmd == "branch" and not allow_workspace_writes:
            for tok in sub_args:
                if not tok.startswith("-"):
                    return "git branch is restricted to read-only listing (creating/modifying branches is forbidden)."
                if tok not in _GIT_ALLOWED_BRANCH_FLAGS:
                    return f"git branch option {tok!r} is forbidden (read-only listing only)."

        if subcmd == "tag" and not allow_workspace_writes:
            for tok in sub_args:
                if not tok.startswith("-"):
                    return "git tag is restricted to read-only listing (creating/deleting tags is forbidden)."
                flag_name = tok.split("=", 1)[0]
                if flag_name not in _GIT_ALLOWED_TAG_FLAGS:
                    return f"git tag option {tok!r} is forbidden (read-only listing only)."

        return None

    def _validate_rm_workspace(self, args: list[str]) -> str | None:
        """Prevent wiping the workspace root itself or .git directory under workspace-write."""
        targets = [tok for tok in args if not tok.startswith("-")]
        if not targets:
            return "rm requires explicit file/directory path(s) inside workspace."
        for tok in targets:
            candidate = (self._workspace_root / tok).resolve() if not Path(tok).is_absolute() else Path(tok).resolve()
            if candidate == self._workspace_root:
                return "Refusing to remove workspace root directory itself."
            if candidate == (self._workspace_root / ".git") or (self._workspace_root / ".git") in candidate.parents:
                return "Refusing to delete .git metadata inside workspace."
        return None

    @staticmethod
    def _validate_find(args: list[str]) -> str | None:
        """Block destructive or command-executing find predicates."""
        for tok in args:
            if tok in _FIND_FORBIDDEN_FLAGS:
                return f"find option {tok!r} is forbidden (read-only traversal only)."
        return None

    @staticmethod
    def _validate_rg_or_grep(cmd: str, args: list[str]) -> str | None:
        """Block preprocessor execution and hidden-file bypass flags in rg/grep."""
        if cmd == "rg":
            for tok in args:
                flag_name = tok.split("=", 1)[0]
                if flag_name in _RG_FORBIDDEN_FLAGS:
                    return f"rg option {tok!r} is forbidden."
        return None

    def _validate_paths(self, cmd: str, args: list[str]) -> str | None:
        """Validate path-like arguments for commands that touch the filesystem."""
        if cmd not in _COMMANDS_REQUIRING_PATH_CHECK:
            return None

        non_flag_args: list[str] = []
        skip_next = False
        value_flags_non_path = {"-n", "-c", "-A", "-B", "-C", "-m", "-d", "-L", "--max-count", "--max-depth", "-maxdepth", "-mindepth"}
        value_flags_path = {"-f", "--file", "--ignore-file"}

        for i, tok in enumerate(args):
            if skip_next:
                skip_next = False
                continue

            if tok == "-":
                return f"Reading from stdin ('-') is not supported for '{cmd}'."

            if tok.startswith("-"):
                flag_name, sep, flag_val = tok.partition("=")
                if sep and (flag_name in value_flags_path or "/" in flag_val or flag_val.startswith("~")):
                    err = self._check_single_path_arg(flag_val)
                    if err:
                        return err
                elif flag_name in value_flags_path and i + 1 < len(args):
                    err = self._check_single_path_arg(args[i + 1])
                    if err:
                        return err
                    skip_next = True
                elif flag_name in value_flags_non_path:
                    skip_next = True
                continue

            non_flag_args.append(tok)
            # For grep/rg without -e, the first positional argument is the search pattern,
            # unless it explicitly looks like a path traversal / sensitive file.
            err = self._check_single_path_arg(tok)
            if err:
                return err

        if cmd in _COMMANDS_REQUIRING_EXPLICIT_FILE and not non_flag_args:
            return f"Command '{cmd}' requires an explicit file path argument (stdin is closed)."

        return None

    def validate_command(
        self,
        command: str,
        *,
        mode_override: str | None = None,
    ) -> tuple[list[str] | None, str | None]:
        """Parse and validate a raw command string against readonly or workspace-write policies.

        Returns:
            (argv, None) if allowed; (None, reason) if blocked.
        """
        mode = mode_override or self._permissions.mode
        allow_ws_write = mode == "workspace-write"

        if not isinstance(command, str) or not command.strip():
            return None, "Command must be a non-empty string."

        meta_err = self._check_shell_metacharacters(command)
        if meta_err:
            return None, meta_err

        try:
            argv = shlex.split(command, posix=True)
        except ValueError as e:
            return None, f"Invalid shell quoting: {e}"

        if not argv:
            return None, "Command must be a non-empty string."

        cmd = argv[0]
        if "/" in cmd or "\\" in cmd:
            return None, f"Path-qualified executable {cmd!r} is forbidden; use a bare allowlisted command name."

        active_allowlist = self._workspace_write_commands if allow_ws_write else self._allowed_commands
        if cmd not in active_allowlist:
            allowed_str = ", ".join(sorted(active_allowlist))
            return None, f"Command {cmd!r} is not in {mode} allowlist [{allowed_str}]."

        args = argv[1:]

        if cmd == "git":
            err = self._validate_git(args, allow_workspace_writes=allow_ws_write)
            if err:
                return None, err
        elif cmd == "find":
            err = self._validate_find(args)
            if err:
                return None, err
        elif cmd in {"rg", "grep"}:
            err = self._validate_rg_or_grep(cmd, args)
            if err:
                return None, err
        elif cmd == "rm" and allow_ws_write:
            err = self._validate_rm_workspace(args)
            if err:
                return None, err

        path_err = self._validate_paths(cmd, args)
        if path_err:
            return None, path_err

        return argv, None

    @staticmethod
    def _inject_grep_safety_excludes(argv: list[str]) -> list[str]:
        """When running recursive grep, automatically exclude .env and .git/.venv directories."""
        if not argv or argv[0] != "grep":
            return argv
        is_recursive = any(
            tok in {"-r", "-R", "--recursive"}
            or (tok.startswith("-") and not tok.startswith("--") and ("r" in tok[1:] or "R" in tok[1:]))
            for tok in argv[1:]
        )
        if not is_recursive:
            return argv
        safe_excludes = [
            "--exclude=.env",
            "--exclude=.env.*",
            "--exclude=*.pem",
            "--exclude=*.key",
            "--exclude-dir=.git",
            "--exclude-dir=.venv",
        ]
        return [argv[0], *safe_excludes, *argv[1:]]

    def _build_safe_env(self, extra_path_dirs: Iterable[str] = ()) -> dict[str, str]:
        """Build a minimal child process environment stripped of API keys and secrets."""
        env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}
        base_path = env.get("PATH") or "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin"
        extra = [d for d in extra_path_dirs if d]
        if extra:
            existing = base_path.split(os.pathsep)
            prefix = [d for d in extra if d not in existing]
            if prefix:
                base_path = os.pathsep.join([*prefix, base_path])
        env["PATH"] = base_path
        env.setdefault("LC_ALL", "en_US.UTF-8")
        return env

    async def _maybe_rewrite_with_rtk(self, command: str) -> tuple[str | None, str | None]:
        """Post-sandbox transparent RTK command rewrite (Stage 3, fail-open).

        Runs ONLY after Stage 2 sandbox validation / Self-Verifier audit has approved the raw command,
        eliminating whitelist drift and auto-allow security bypasses.

        Returns `(rewritten_command, rtk_binary_path)` or `(None, None)` when passthrough/disabled.
        """
        if not self._rtk_enabled:
            return None, None
        stripped = (command or "").strip()
        if not stripped or stripped == "rtk" or stripped.startswith("rtk "):
            return None, None

        rtk_bin = find_binary("rtk")
        if not rtk_bin:
            return None, None

        try:
            proc = await asyncio.create_subprocess_exec(
                rtk_bin,
                "rewrite",
                stripped,
                cwd=str(self._workspace_root),
                env=self._build_safe_env([str(Path(rtk_bin).parent)]),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,  # Suppress "[rtk] No hook installed" noise
            )
            try:
                stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return None, None
        except OSError as e:
            logger.debug("RTK rewrite skipped (fail-open): %s", e)
            return None, None

        # Exit code contract: 0 (allow rewrite) & 3 (ask rewrite) carry the rewritten command on stdout.
        # Exit 1 = passthrough, exit 2 = rtk deny (MIA Stage-2 sandbox is the sole security SSOT).
        if proc.returncode not in (0, 3):
            return None, None

        rewritten = stdout_b.decode("utf-8", errors="replace").strip()
        if not rewritten or rewritten == stripped:
            return None, None
        return rewritten, rtk_bin

    async def _maybe_wrap_validated_argv(self, exec_argv: list[str]) -> tuple[list[str], list[str]]:
        """Wrap an already sandbox-validated no-shell argv with `rtk` when safe and supported."""
        if not self._rtk_enabled or not exec_argv:
            return exec_argv, []
        safe_cmd = shlex.join(exec_argv)
        rewritten, rtk_bin = await self._maybe_rewrite_with_rtk(safe_cmd)
        if not rewritten or not rtk_bin:
            return exec_argv, []
        if self._check_shell_metacharacters(rewritten) is not None:
            return exec_argv, []
        try:
            rtk_argv = shlex.split(rewritten)
        except ValueError:
            return exec_argv, []
        if not rtk_argv or rtk_argv[0] != "rtk":
            return exec_argv, []
        rtk_argv[0] = rtk_bin
        return rtk_argv, [str(Path(rtk_bin).parent)]

    def _redact_secrets(self, text: str) -> str:
        """Final defense-in-depth redaction of known configured secret values."""
        for secret in self._redact_values:
            if secret in text:
                text = text.replace(secret, "[REDACTED]")
        return text

    # ── Execution ────────────────────────────────────────────────────

    async def _run_process(
        self,
        exec_argv: list[str],
        *,
        raw_command: str,
        redact: bool = True,
        extra_path_dirs: Iterable[str] = (),
    ) -> str:
        try:
            proc = await asyncio.create_subprocess_exec(
                *exec_argv,
                cwd=str(self._workspace_root),
                env=self._build_safe_env(extra_path_dirs),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return f"ERROR: Command '{exec_argv[0]}' is not installed on this system."

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return (
                f"ERROR: Command timed out after {self._timeout_seconds}s "
                f"and was terminated: {raw_command}"
            )

        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        if redact:
            stdout = self._redact_secrets(stdout)
            stderr = self._redact_secrets(stderr)

        parts: list[str] = [f"exit_code={proc.returncode}"]
        if stdout.strip():
            parts.append(stdout.rstrip())
        if stderr.strip():
            parts.append(f"[stderr]\n{stderr.rstrip()}")
        if len(parts) == 1:
            parts.append("(no output)")

        output = "\n".join(parts)
        if len(output) > self._max_output_chars:
            truncated = len(output) - self._max_output_chars
            output = output[: self._max_output_chars] + f"\n... [truncated {truncated} chars]"

        if proc.returncode != 0:
            tcc_hint = ""
            if "operation not permitted" in stderr.lower():
                from app.security.macos_permissions import format_macos_tcc_guidance, is_macos

                if is_macos():
                    tcc_hint = "\n\n[macOS TCC Hint]\n" + format_macos_tcc_guidance(self._workspace_root)
            return f"ERROR: Command exited with code {proc.returncode}.\n{output}{tcc_hint}"
        return output

    async def execute(self, command: str = "") -> str:
        """Validate/audit and execute a command according to the active permission tier."""
        if not isinstance(command, str) or not command.strip():
            return f"{POLICY_BLOCKED_PREFIX} Command must be a non-empty string."

        mode = self._permissions.mode

        # Tier 1 & Tier 2: Strict allowlist + workspace path jail (no shell)
        if mode in ("readonly", "workspace-write"):
            argv, block_reason = self.validate_command(command, mode_override=mode)
            if block_reason or not argv:
                return f"{POLICY_BLOCKED_PREFIX} [{mode}] {block_reason}"
            exec_argv = self._inject_grep_safety_excludes(argv)
            final_argv, extra_dirs = await self._maybe_wrap_validated_argv(exec_argv)
            return await self._run_process(
                final_argv,
                raw_command=command,
                redact=True,
                extra_path_dirs=extra_dirs,
            )

        # Tier 3: Full-path + shell enabled, but gated by Self-Verifier pre-execution audit
        if mode == "full-audited":
            # Fast-path: commands already passing strict readonly check skip LLM audit overhead
            ro_argv, ro_err = self.validate_command(command, mode_override="readonly")
            if ro_err is None and ro_argv:
                exec_argv = self._inject_grep_safety_excludes(ro_argv)
                final_argv, extra_dirs = await self._maybe_wrap_validated_argv(exec_argv)
                return await self._run_process(
                    final_argv,
                    raw_command=command,
                    redact=True,
                    extra_path_dirs=extra_dirs,
                )

            if self._verifier is None:
                return (
                    f"{POLICY_BLOCKED_PREFIX} [full-audited] Self-Verifier is required to audit "
                    "non-readonly commands in full-audited mode."
                )

            audit = await self._verifier.audit_action(
                action_type="bash",
                target=command,
                detail=f"workspace={self._workspace_root}",
            )
            if not audit.approved:
                return (
                    f"{POLICY_BLOCKED_PREFIX} [full-audited] Self-Verifier rejected command "
                    f"(risk={audit.risk_level}): {audit.reason}"
                )

            rewritten, rtk_bin = await self._maybe_rewrite_with_rtk(command)
            extra_dirs = [str(Path(rtk_bin).parent)] if rtk_bin else []
            return await self._run_process(
                ["/bin/bash", "-c", rewritten or command],
                raw_command=command,
                redact=True,
                extra_path_dirs=extra_dirs,
            )

        # Tier 4: Unrestricted (YOLO) — governed by system prompt & rules; keep timeout, output cap & RTK
        rewritten, rtk_bin = await self._maybe_rewrite_with_rtk(command)
        extra_dirs = [str(Path(rtk_bin).parent)] if rtk_bin else []
        return await self._run_process(
            ["/bin/bash", "-c", rewritten or command],
            raw_command=command,
            redact=True,
            extra_path_dirs=extra_dirs,
        )
