"""Built-in native atomic filesystem & code search tools for MIA Agent.

Orthogonal Claude-Code-grade toolset (all governed by FilesystemGuard & 4-tier PermissionController):
1. `read_file`   — Line-numbered paginated file reader (binary-safe, token-capped)
2. `write_file`  — Atomic file creator / full writer (`{path}.tmp -> os.replace`)
3. `edit_file`   — Exact `old_string -> new_string` surgical patcher with uniqueness check & diff preview
4. `find_files`  — Fast workspace/directory glob finder (auto-ignores `.git`/`.venv`/`node_modules` & macOS TCC traps)
5. `grep_search` — High-speed regex/literal search (3-tier fallback: ripgrep -> system grep -> Python regex, secret-safe)
"""

from __future__ import annotations

import asyncio
import difflib
import fnmatch
import os
import re
import shutil
from pathlib import Path
from typing import Any

from app.security.macos_permissions import (
    dir_contains_icloud_dataless,
    format_icloud_dataless_hint,
    is_icloud_dataless,
    is_icloud_dataless_stat,
    is_macos,
)
from app.tools.base import BaseTool
from app.tools.bin_resolver import find_binary
from app.tools.fs_guard import DEFAULT_SKIP_DIRS, HOME_ROOT_SKIP_DIRS, FilesystemGuard

_MAX_READ_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB safety ceiling for single text read
_MAX_READ_OUTPUT_CHARS = 12000
_MAX_GREP_FILE_BYTES = 512 * 1024       # 512 KiB per file in Python fallback grep
_MAX_GREP_LINE_CHARS = 240              # Prevent single minified lines from blowing up context
_MAX_GREP_MATCHES_PER_FILE = 8          # Cap per-file hits so one noisy file cannot flood context
_MAX_FIND_PER_DIR = 15                  # Cap per-directory entries in grouped find_files output
_MAX_DIFF_LINES = 45
_IO_TIMEOUT_SECONDS = 15.0              # Protect against stalled iCloud FileProvider / network mounts


async def _trigger_icloud_download(target: Path) -> None:
    """Best-effort non-blocking kick to macOS `brctl download` for a single iCloud dataless file."""
    if not is_macos():
        return
    brctl = shutil.which("brctl") or ("/usr/bin/brctl" if Path("/usr/bin/brctl").is_file() else None)
    if not brctl:
        return
    try:
        proc = await asyncio.create_subprocess_exec(
            brctl,
            "download",
            str(target),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
    except OSError:
        return


def _looks_binary(sample: bytes) -> bool:
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    non_text = sum(1 for b in sample if b < 9 or (13 < b < 32))
    return (non_text / len(sample)) > 0.30


class ReadFileTool(BaseTool):
    """Read a text file with 1-based line numbers and pagination (`offset` / `limit`)."""

    def __init__(self, guard: FilesystemGuard) -> None:
        self._guard = guard

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return (
            "Read a text file with 1-based line numbers. Supports `offset` and `limit` for large files. "
            "Always prefer `read_file` over `bash cat/head/tail`."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path (relative to workspace or absolute).",
                },
                "offset": {
                    "type": "integer",
                    "description": "1-based starting line number (default 1).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of lines to return (default 200, max 500).",
                },
            },
            "required": ["path"],
        }

    def _read_sync(self, target: Path, offset: int, limit: int) -> str:
        if not target.exists():
            return f"ERROR: File not found: {target}"
        if target.is_dir():
            return f"ERROR: '{target}' is a directory, not a file. Use `find_files` to inspect directories."

        size = target.stat().st_size
        if size > _MAX_READ_FILE_BYTES:
            return (
                f"ERROR: File '{target}' is too large ({size:,} bytes > {_MAX_READ_FILE_BYTES:,} bytes). "
                "Use `grep_search` to locate specific sections."
            )

        raw_bytes = target.read_bytes()
        if _looks_binary(raw_bytes[:4096]):
            return f"ERROR: '{target}' appears to be a binary file ({size:,} bytes) and cannot be read as text."

        text = raw_bytes.decode("utf-8", errors="replace")
        all_lines = text.splitlines()
        total_lines = len(all_lines)

        if total_lines == 0:
            return f"File: {target} (0 lines, empty file)"

        start_idx = max(0, offset - 1)
        if start_idx >= total_lines:
            return f"ERROR: offset={offset} is past end of file '{target}' ({total_lines} total lines)."

        end_idx = min(total_lines, start_idx + limit)
        width = max(3, len(str(end_idx)))

        out_lines = [f"File: {target} (lines {start_idx + 1}-{end_idx} of {total_lines})"]
        char_budget = _MAX_READ_OUTPUT_CHARS
        used_chars = len(out_lines[0])
        actual_end = start_idx

        for idx in range(start_idx, end_idx):
            formatted = f"{idx + 1:>{width}} | {all_lines[idx]}"
            if used_chars + len(formatted) + 1 > char_budget and actual_end > start_idx:
                out_lines.append(
                    f"... [output capped at {_MAX_READ_OUTPUT_CHARS} chars; continue with offset={idx + 1}]"
                )
                break
            out_lines.append(formatted)
            used_chars += len(formatted) + 1
            actual_end = idx + 1
        else:
            if end_idx < total_lines:
                out_lines.append(
                    f"... [{total_lines - end_idx} more lines remaining; use offset={end_idx + 1} to continue]"
                )

        return self._guard.redact("\n".join(out_lines))

    async def execute(self, path: str = "", offset: int = 1, limit: int = 200) -> str:
        target, err = await self._guard.check_read(path, action_label="read_file")
        if err or target is None:
            return err or "ERROR: Invalid file path."

        if target.name.endswith(".icloud"):
            await _trigger_icloud_download(target)
            return f"ERROR: {format_icloud_dataless_hint(target)}"

        was_dataless = is_icloud_dataless(target)
        if was_dataless:
            await _trigger_icloud_download(target)

        safe_offset = max(1, int(offset or 1))
        safe_limit = max(1, min(500, int(limit or 200)))
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._read_sync, target, safe_offset, safe_limit),
                timeout=_IO_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            if was_dataless or is_icloud_dataless(target):
                return f"ERROR: Timed out after {_IO_TIMEOUT_SECONDS:.0f}s downloading iCloud file.\n{format_icloud_dataless_hint(target)}"
            return f"ERROR: read_file timed out after {_IO_TIMEOUT_SECONDS:.0f}s reading '{target}'."
        except OSError as e:
            return self._guard.format_os_error(target, e)


class WriteFileTool(BaseTool):
    """Create a new file or overwrite an existing file atomically."""

    def __init__(self, guard: FilesystemGuard) -> None:
        self._guard = guard

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return (
            "Create a new file or completely overwrite an existing file atomically (auto-creates parent directories). "
            "Prefer `edit_file` for targeted modifications to existing files. Obeys the active 4-tier permission mode."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Target file path to create or overwrite.",
                },
                "content": {
                    "type": "string",
                    "description": "Complete UTF-8 text content to write to the file.",
                },
            },
            "required": ["path", "content"],
        }

    async def execute(self, path: str = "", content: str = "") -> str:
        if not isinstance(content, str):
            return "ERROR: 'content' must be a string."

        target, err = await self._guard.check_write(
            path,
            action_label="write_file",
            detail=f"write {len(content)} chars to {path}; workspace={self._guard.workspace_root}",
        )
        if err or target is None:
            return err or "ERROR: Write rejected."

        try:
            existed = target.exists()
            if existed and target.is_dir():
                return f"ERROR: Target '{target}' is a directory."
            await asyncio.to_thread(self._guard.atomic_write_text_sync, target, content)
            line_count = len(content.splitlines())
            byte_count = len(content.encode("utf-8"))
            verb = "overwritten" if existed else "created"
            return f"File {verb} and written to {target} ({line_count} lines, {byte_count:,} bytes)."
        except OSError as e:
            return self._guard.format_os_error(target, e)


class EditFileTool(BaseTool):
    """Surgical exact-match string replacement (`old_string -> new_string`) with unified diff output."""

    def __init__(self, guard: FilesystemGuard) -> None:
        self._guard = guard

    @property
    def name(self) -> str:
        return "edit_file"

    @property
    def description(self) -> str:
        return (
            "Make a targeted edit to an existing file by replacing an exact `old_string` match with `new_string`. "
            "By default requires `old_string` to match uniquely once (set `replace_all=true` to replace all occurrences). "
            "Always read the file with `read_file` first and prefer `edit_file` over `bash sed`."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Existing file path to edit.",
                },
                "old_string": {
                    "type": "string",
                    "description": "Exact existing text block to replace (include surrounding lines for uniqueness).",
                },
                "new_string": {
                    "type": "string",
                    "description": "Replacement text block (may be empty string to delete `old_string`).",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "If true, replace every occurrence of `old_string` (default false).",
                },
            },
            "required": ["path", "old_string", "new_string"],
        }

    def _apply_edit_sync(self, target: Path, old_string: str, new_string: str, replace_all: bool) -> str:
        if not target.exists():
            return f"ERROR: File not found: {target}"
        if target.is_dir():
            return f"ERROR: '{target}' is a directory, not a file."

        raw_bytes = target.read_bytes()
        if _looks_binary(raw_bytes[:4096]):
            return f"ERROR: '{target}' is a binary file and cannot be edited with edit_file."

        original = raw_bytes.decode("utf-8", errors="replace")
        count = original.count(old_string)
        if count == 0:
            return (
                f"ERROR: `old_string` was not found in '{target}'. "
                "Call `read_file` to verify exact text, indentation, and line endings."
            )
        if count > 1 and not replace_all:
            return (
                f"ERROR: `old_string` matched {count} times in '{target}'. "
                "Include more surrounding context lines to make it unique, or set `replace_all=true`."
            )

        updated = original.replace(old_string, new_string) if replace_all else original.replace(old_string, new_string, 1)
        replaced_n = count if replace_all else 1
        self._guard.atomic_write_text_sync(target, updated)

        diff_lines = list(
            difflib.unified_diff(
                original.splitlines(),
                updated.splitlines(),
                fromfile=f"a/{target.name}",
                tofile=f"b/{target.name}",
                lineterm="",
                n=2,
            )
        )
        if len(diff_lines) > _MAX_DIFF_LINES:
            diff_preview = "\n".join(diff_lines[:_MAX_DIFF_LINES]) + f"\n... [{len(diff_lines) - _MAX_DIFF_LINES} more diff lines]"
        else:
            diff_preview = "\n".join(diff_lines)

        summary = f"Applied {replaced_n} replacement(s) and written to {target}."
        if diff_preview:
            summary += f"\n```diff\n{diff_preview}\n```"
        return summary

    async def execute(
        self,
        path: str = "",
        old_string: str = "",
        new_string: str = "",
        replace_all: bool = False,
    ) -> str:
        if not old_string:
            return "ERROR: 'old_string' must be a non-empty string."
        if old_string == new_string:
            return "ERROR: 'new_string' is identical to 'old_string'; no change needed."

        target, err = await self._guard.check_write(
            path,
            action_label="edit_file",
            detail=f"replace {len(old_string)} chars -> {len(new_string)} chars in {path}",
        )
        if err or target is None:
            return err or "ERROR: Edit rejected."

        try:
            return await asyncio.to_thread(
                self._apply_edit_sync, target, old_string, new_string, bool(replace_all),
            )
        except OSError as e:
            return self._guard.format_os_error(target, e)


class FindFilesTool(BaseTool):
    """Find files and directories matching a glob pattern (skips `.git`, `.venv`, `node_modules`)."""

    def __init__(self, guard: FilesystemGuard) -> None:
        self._guard = guard

    @property
    def name(self) -> str:
        return "find_files"

    @property
    def description(self) -> str:
        return (
            "List files/directories or search filenames by glob pattern (e.g. '*.py', '**/*.md'). "
            "Automatically skips .git, .venv, node_modules, and sensitive files. "
            "Prefer `find_files` over `bash find/ls`."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Glob pattern matched against filename or relative path (default '*').",
                },
                "path": {
                    "type": "string",
                    "description": "Base directory to search (default '.' = active workspace).",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "Maximum recursion depth (1-8, default 4; use 1 for direct directory listing).",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum entries to return (1-200, default 80).",
                },
            },
            "required": [],
        }

    def _walk_sync(self, root: Path, pattern: str, max_depth: int, max_results: int) -> str:
        if not root.exists():
            return f"ERROR: Directory not found: {root}"
        if not root.is_dir():
            return f"ERROR: '{root}' is not a directory."

        is_home_root = root.resolve() == Path.home().resolve()
        # Normalize recursive glob patterns like '**/*.py' so fnmatch checks cleanly
        pat_norm = (pattern or "*").strip()
        match_full_rel = "/" in pat_norm
        pat_tail = pat_norm.lstrip("*").lstrip("/") if pat_norm.startswith("**/") else pat_norm

        results: list[str] = []
        truncated = False
        skipped_protected = False
        icloud_dataless_seen = 0

        def _visit(cur: Path, depth: int) -> None:
            nonlocal truncated, skipped_protected, icloud_dataless_seen
            if depth > max_depth or truncated:
                return
            try:
                entries = sorted(os.scandir(cur), key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
            except PermissionError:
                # NEVER swallow PermissionError on the exact target root directory — surface macOS TCC guidance!
                if depth == 1 and cur == root:
                    raise
                skipped_protected = True
                return
            except OSError:
                if depth == 1 and cur == root:
                    raise
                return

            for entry in entries:
                if truncated:
                    return
                name = entry.name
                entry_path = Path(entry.path)
                is_dir = entry.is_dir(follow_symlinks=False)

                if is_dir:
                    if name in DEFAULT_SKIP_DIRS:
                        continue
                    if is_home_root and depth == 1 and name in HOME_ROOT_SKIP_DIRS:
                        skipped_protected = True
                        continue
                else:
                    if self._guard.is_sensitive(name, entry_path):
                        continue

                rel = entry_path.relative_to(root).as_posix()
                matched = (
                    fnmatch.fnmatch(rel, pat_norm)
                    or fnmatch.fnmatch(name, pat_tail)
                    or (not match_full_rel and fnmatch.fnmatch(name, pat_norm))
                )
                if matched:
                    if is_dir:
                        results.append(f"{rel}/")
                    else:
                        try:
                            st = entry.stat(follow_symlinks=False)
                            is_dl = name.endswith(".icloud") or is_icloud_dataless_stat(st)
                            if is_dl:
                                icloud_dataless_seen += 1
                                results.append(f"{rel} ({st.st_size:,} B, iCloud)")
                            else:
                                results.append(f"{rel} ({st.st_size:,} B)")
                        except OSError:
                            results.append(rel)
                    if len(results) >= max_results:
                        truncated = True
                        return

                if is_dir and depth < max_depth:
                    _visit(entry_path, depth + 1)

        _visit(root, 1)

        header = f"Files under {root} matching '{pat_norm}' (depth<={max_depth}, count={len(results)}):"
        if not results:
            note = " (some protected folders skipped)" if skipped_protected else ""
            return f"{header}\n(no matches{note})"

        body_lines = self._format_find_entries(results)
        lines = [header, *body_lines]
        if truncated:
            lines.append(f"... [capped at {max_results} entries; narrow `path` or `pattern`]")
        if icloud_dataless_seen > 0:
            lines.append(
                f"(Note: {icloud_dataless_seen} file(s) tagged 'iCloud' are cloud-only [dataless]; "
                "read_file will auto-download a specific file on demand, while grep_search skips undownloaded files.)"
            )
        if is_home_root and skipped_protected:
            lines.append(
                "(Note: macOS protected home folders like Desktop/Documents/Downloads/Library were skipped by default; "
                "pass an explicit `path` to inspect them.)"
            )
        return "\n".join(lines)

    @staticmethod
    def _format_find_entries(results: list[str]) -> list[str]:
        """Group directory listings compactly when large to avoid repeating long path prefixes."""
        if len(results) <= 12:
            return results

        grouped: dict[str, list[str]] = {}
        order: list[str] = []
        for entry in results:
            # Entries look like "sub/dir/file.py (1,234 B)" or "sub/dir/"
            clean_path = entry.split(" (", 1)[0]
            if clean_path.endswith("/"):
                parent = clean_path.rstrip("/").rsplit("/", 1)[0] if "/" in clean_path.rstrip("/") else "."
                leaf = entry[len(parent) + 1 :] if parent != "." else entry
            elif "/" in clean_path:
                parent, _ = clean_path.rsplit("/", 1)
                leaf = entry[len(parent) + 1 :]
            else:
                parent = "."
                leaf = entry
            if parent not in grouped:
                grouped[parent] = []
                order.append(parent)
            grouped[parent].append(leaf)

        out: list[str] = []
        for parent in order:
            items = grouped[parent]
            if parent == ".":
                shown = items[:_MAX_FIND_PER_DIR]
                out.extend(shown)
                if len(items) > _MAX_FIND_PER_DIR:
                    out.append(f"  (+{len(items) - _MAX_FIND_PER_DIR} more in .)")
                continue
            if len(items) == 1:
                out.append(f"{parent}/{items[0]}")
                continue
            shown = items[:_MAX_FIND_PER_DIR]
            cap_note = f", showing {len(shown)}" if len(items) > _MAX_FIND_PER_DIR else ""
            out.append(f"{parent}/ ({len(items)} items{cap_note}):")
            # Pack 3 entries per line to save vertical & token budget while staying clear
            for i in range(0, len(shown), 3):
                out.append("  " + ", ".join(shown[i : i + 3]))
            if len(items) > _MAX_FIND_PER_DIR:
                out.append(f"  (+{len(items) - _MAX_FIND_PER_DIR} more in {parent}/)")
        return out

    async def execute(
        self,
        pattern: str = "*",
        path: str = ".",
        max_depth: int = 4,
        max_results: int = 80,
    ) -> str:
        target, err = await self._guard.check_read(path or ".", action_label="find_files")
        if err or target is None:
            return err or "ERROR: Invalid directory path."

        safe_depth = max(1, min(8, int(max_depth or 4)))
        safe_limit = max(1, min(200, int(max_results or 80)))
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._walk_sync, target, pattern or "*", safe_depth, safe_limit),
                timeout=12.0,
            )
        except asyncio.TimeoutError:
            return (
                f"ERROR: find_files timed out after 12s scanning '{target}' "
                "(macOS iCloud FileProvider mount may be unresponsive; try targeting a narrower subfolder like `~/Documents`)."
            )
        except OSError as e:
            return self._guard.format_os_error(target, e)


class GrepSearchTool(BaseTool):
    """Search file contents by regex or plain text (3-tier fallback: rg -> grep -> Python regex)."""

    _SENSITIVE_EXCLUDES: tuple[str, ...] = (
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        "id_rsa",
        "id_ed25519",
    )
    _SENSITIVE_EXCLUDE_DIRS: tuple[str, ...] = (".ssh", ".gnupg", ".aws", ".kube")

    def __init__(self, guard: FilesystemGuard) -> None:
        self._guard = guard

    @property
    def name(self) -> str:
        return "grep_search"

    @property
    def description(self) -> str:
        return (
            "Search text or regex patterns across files in a directory or single file, returning `path:line: content`. "
            "Uses ripgrep (rg) -> system grep -> Python regex fallback. "
            "Auto-excludes .env, private keys, .git, .venv, and node_modules. "
            "Prefer `grep_search` over `bash grep/rg`."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Regex or literal text pattern to search for.",
                },
                "path": {
                    "type": "string",
                    "description": "File or directory path to search (default '.' = active workspace).",
                },
                "glob": {
                    "type": "string",
                    "description": "Optional filename filter glob (e.g. '*.py', '*.ts').",
                },
                "case_insensitive": {
                    "type": "boolean",
                    "description": "Case-insensitive search (default false).",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum matching lines to return (1-100, default 50).",
                },
            },
            "required": ["pattern"],
        }

    def _filter_and_format_lines(
        self,
        raw_lines: list[str],
        *,
        root: Path,
        pattern: str,
        max_results: int,
        engine: str,
        path_glob_filter: str = "",
        truncated_hint: bool = False,
        max_per_file: int = _MAX_GREP_MATCHES_PER_FILE,
    ) -> str:
        """Normalize matches into token-compact file-grouped output with secret barrier & caps.

        Formatting strategy (optimized for small-context models):
        - Single match in a file -> compact one-liner `path:line: content` (no wasted header line)
        - 2+ matches in a file   -> grouped under `path (N matches):` with indented `line: content`
                                    and per-file cap (`+K more`) so one noisy file cannot flood context
        """
        grouped: dict[str, list[tuple[str, str]]] = {}
        file_order: list[str] = []
        ungrouped: list[str] = []
        base_dir = root if root.is_dir() else root.parent
        total_matches = 0

        for raw in raw_lines:
            ln = raw[2:] if raw.startswith("./") else raw
            parts = ln.split(":", 2)
            if len(parts) == 3:
                rel_path, lineno, content = parts
                cand = (base_dir / rel_path) if not Path(rel_path).is_absolute() else Path(rel_path)
                if self._guard.is_sensitive(rel_path, cand):
                    continue
                if path_glob_filter and not fnmatch.fnmatch(rel_path, path_glob_filter):
                    continue
                compact_content = content.strip()
                if len(compact_content) > _MAX_GREP_LINE_CHARS:
                    compact_content = compact_content[:_MAX_GREP_LINE_CHARS] + "..."
                if rel_path not in grouped:
                    grouped[rel_path] = []
                    file_order.append(rel_path)
                grouped[rel_path].append((lineno.strip(), compact_content))
                total_matches += 1
            else:
                compact_ln = ln.strip()
                if len(compact_ln) > _MAX_GREP_LINE_CHARS:
                    compact_ln = compact_ln[:_MAX_GREP_LINE_CHARS] + "..."
                if compact_ln:
                    ungrouped.append(compact_ln)
                    total_matches += 1

        if total_matches == 0:
            return f"No matches found for pattern '{pattern}' under {root}."

        body_blocks: list[str] = []
        shown_lines = 0
        truncated_global = truncated_hint
        remaining_files = 0

        for idx, rel_path in enumerate(file_order):
            hits = grouped[rel_path]
            if shown_lines >= max_results:
                truncated_global = True
                remaining_files = len(file_order) - idx
                break

            budget_left = max_results - shown_lines
            per_file_limit = min(max_per_file, budget_left)
            kept_hits = hits[:per_file_limit]
            elided_in_file = len(hits) - len(kept_hits)

            if len(hits) == 1:
                lineno, text = kept_hits[0]
                body_blocks.append(f"{rel_path}:{lineno}: {text}")
            else:
                cap_label = f", showing {len(kept_hits)}" if elided_in_file > 0 else ""
                file_lines = [f"{rel_path} ({len(hits)} matches{cap_label}):"]
                for lineno, text in kept_hits:
                    file_lines.append(f"  {lineno}: {text}")
                if elided_in_file > 0:
                    file_lines.append(f"  (+{elided_in_file} more in {rel_path})")
                body_blocks.append("\n".join(file_lines))
            shown_lines += len(kept_hits)

        if ungrouped and shown_lines < max_results:
            take = ungrouped[: max_results - shown_lines]
            body_blocks.extend(take)
            shown_lines += len(take)
            if len(ungrouped) > len(take):
                truncated_global = True

        file_count = len(file_order)
        if file_count > 0:
            shown_note = f", showing {shown_lines}" if shown_lines < total_matches else ""
            header = (
                f"Matches for '{pattern}' under {root} "
                f"({total_matches} matches in {file_count} files{shown_note}, engine={engine}):"
            )
        else:
            header = f"Matches for '{pattern}' under {root} ({shown_lines} shown, engine={engine}):"

        out = header + "\n" + "\n".join(body_blocks)
        if truncated_global:
            extra_files = f" ({remaining_files} more file(s) omitted)" if remaining_files > 0 else ""
            out += f"\n... [capped at {max_results} shown matches{extra_files}; refine `pattern` or `path`]"
        return self._guard.redact(out[:_MAX_READ_OUTPUT_CHARS])

    async def _run_search_proc(self, argv: list[str], cwd: str) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=12.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )

    async def _search_with_rg(
        self,
        rg_bin: str,
        root: Path,
        pattern: str,
        glob_filter: str,
        case_insensitive: bool,
        max_results: int,
    ) -> str | None:
        is_dir = root.is_dir()
        run_cwd = str(root if is_dir else root.parent)
        target_arg = "." if is_dir else root.name

        argv = [
            rg_bin,
            "--no-heading",
            "--line-number",
            "--with-filename",
            "--color=never",
            "--max-count",
            str(max_results),
        ]
        for pat in self._SENSITIVE_EXCLUDES:
            argv.extend(["--glob", f"!**/{pat}"])
        for d in sorted(DEFAULT_SKIP_DIRS | set(self._SENSITIVE_EXCLUDE_DIRS)):
            argv.extend(["--glob", f"!**/{d}/**"])
        if is_dir and root.resolve() == Path.home().resolve():
            for skip in sorted(HOME_ROOT_SKIP_DIRS):
                argv.extend(["--glob", f"!{skip}/**"])
        if case_insensitive:
            argv.append("-i")
        if glob_filter:
            argv.extend(["--glob", glob_filter])
        argv.extend(["--", pattern, target_arg])

        try:
            rc, stdout, stderr = await self._run_search_proc(argv, run_cwd)
        except asyncio.TimeoutError:
            return f"ERROR: grep_search timed out after 12s searching '{root}'."
        except OSError:
            return None  # Fallback to next tier

        if rc == 1 and not stdout:
            return f"No matches found for pattern '{pattern}' under {root}."
        if rc not in (0, 1):
            if stdout:
                return self._filter_and_format_lines(
                    stdout.splitlines(), root=root, pattern=pattern, max_results=max_results, engine="rg",
                )
            return f"ERROR: grep_search failed (exit {rc}): {stderr or stdout}"

        return self._filter_and_format_lines(
            stdout.splitlines(), root=root, pattern=pattern, max_results=max_results, engine="rg",
        )

    async def _search_with_grep(
        self,
        grep_bin: str,
        root: Path,
        pattern: str,
        glob_filter: str,
        case_insensitive: bool,
        max_results: int,
    ) -> str | None:
        """Tier-2 fallback using system `grep` (BSD & GNU compatible)."""
        is_dir = root.is_dir()
        run_cwd = str(root if is_dir else root.parent)
        target_arg = "." if is_dir else root.name

        argv = [
            grep_bin,
            "-E",  # Extended regex (matches rg / Python re semantics)
            "-n",  # Line numbers
            "-H",  # Always print filename
            "-I",  # Ignore binary files
            "-m",
            str(max_results),
        ]
        if is_dir:
            argv.append("-r")
            for pat in self._SENSITIVE_EXCLUDES:
                argv.append(f"--exclude={pat}")
            skip_dirs = set(DEFAULT_SKIP_DIRS) | set(self._SENSITIVE_EXCLUDE_DIRS)
            if root.resolve() == Path.home().resolve():
                skip_dirs |= set(HOME_ROOT_SKIP_DIRS)
            for d in sorted(skip_dirs):
                argv.append(f"--exclude-dir={d}")
        if case_insensitive:
            argv.append("-i")

        path_glob_post_filter = ""
        if glob_filter:
            if "/" in glob_filter:
                # BSD/GNU grep --include matches basename only; post-filter full relative path.
                base_glob = Path(glob_filter).name
                if base_glob:
                    argv.append(f"--include={base_glob}")
                path_glob_post_filter = glob_filter
            else:
                argv.append(f"--include={glob_filter}")

        argv.extend(["--", pattern, target_arg])

        try:
            rc, stdout, stderr = await self._run_search_proc(argv, run_cwd)
        except asyncio.TimeoutError:
            return f"ERROR: grep_search timed out after 12s searching '{root}'."
        except OSError:
            return None  # Fallback to Python regex tier

        if rc == 1 and not stdout:
            return f"No matches found for pattern '{pattern}' under {root}."
        if rc not in (0, 1):
            if stdout:
                # Partial directory warnings (e.g., broken symlink / unreadable subdir) with valid matches
                return self._filter_and_format_lines(
                    stdout.splitlines(),
                    root=root,
                    pattern=pattern,
                    max_results=max_results,
                    engine="grep",
                    path_glob_filter=path_glob_post_filter,
                )
            lower_err = stderr.lower()
            if any(tok in lower_err for tok in ("unrecognized option", "invalid option", "illegal option")):
                return None  # Minimal/BusyBox grep missing GNU/BSD flags -> fallback to Python regex
            return f"ERROR: grep_search failed (exit {rc}): {stderr or stdout}"

        return self._filter_and_format_lines(
            stdout.splitlines(),
            root=root,
            pattern=pattern,
            max_results=max_results,
            engine="grep",
            path_glob_filter=path_glob_post_filter,
        )

    def _search_python_sync(
        self,
        root: Path,
        pattern: str,
        glob_filter: str,
        case_insensitive: bool,
        max_results: int,
        *,
        skip_icloud_dataless: bool = True,
    ) -> str:
        """Tier-3 fallback (and iCloud-safe local scanner) using pure Python `re`."""
        flags = re.IGNORECASE if case_insensitive else 0
        try:
            rx = re.compile(pattern, flags)
        except re.error as e:
            return f"ERROR: Invalid regex pattern '{pattern}': {e}"

        matches: list[str] = []
        truncated = False
        skipped_icloud = 0
        is_home_root = root.resolve() == Path.home().resolve()
        raw_scan_cap = max(max_results * 3, _MAX_GREP_MATCHES_PER_FILE * 8)

        def _scan_file(fpath: Path) -> None:
            nonlocal truncated, skipped_icloud
            if len(matches) >= raw_scan_cap:
                truncated = True
                return
            if self._guard.is_sensitive(fpath.name, fpath):
                return
            rel = fpath.name if fpath == root else fpath.relative_to(root).as_posix()
            if glob_filter:
                match_target = rel if "/" in glob_filter else fpath.name
                if not fnmatch.fnmatch(match_target, glob_filter):
                    return
            try:
                st = fpath.lstat()
                if skip_icloud_dataless and (fpath.name.endswith(".icloud") or is_icloud_dataless_stat(st)):
                    skipped_icloud += 1
                    return
                if st.st_size > _MAX_GREP_FILE_BYTES:
                    return
                raw = fpath.read_bytes()
            except OSError:
                return
            if _looks_binary(raw[:2048]):
                return
            file_hits = 0
            for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    if len(matches) >= raw_scan_cap:
                        truncated = True
                        return
                    snippet = line[:_MAX_GREP_LINE_CHARS] + ("..." if len(line) > _MAX_GREP_LINE_CHARS else "")
                    matches.append(f"{rel}:{lineno}:{snippet}")
                    file_hits += 1
                    if file_hits >= max_results:
                        break

        if root.is_file():
            _scan_file(root)
        else:
            for dirpath, dirnames, filenames in os.walk(root):
                cur = Path(dirpath)
                skip_set = set(DEFAULT_SKIP_DIRS) | set(self._SENSITIVE_EXCLUDE_DIRS)
                if is_home_root and cur == root:
                    skip_set |= set(HOME_ROOT_SKIP_DIRS)
                dirnames[:] = sorted(d for d in dirnames if d not in skip_set)
                for fname in sorted(filenames):
                    _scan_file(cur / fname)
                    if truncated:
                        break
                if truncated:
                    break

        out = self._filter_and_format_lines(
            matches,
            root=root,
            pattern=pattern,
            max_results=max_results,
            engine="regex",
            truncated_hint=truncated,
        )
        if skipped_icloud > 0:
            out += (
                f"\n(Note: skipped {skipped_icloud} iCloud cloud-only [dataless] file(s) to avoid stalling; "
                f'use `read_file` on a specific file to download it on demand, or run `brctl download "{root}"`.)'
            )
        return out

    async def execute(
        self,
        pattern: str = "",
        path: str = ".",
        glob: str = "",
        case_insensitive: bool = False,
        max_results: int = 50,
    ) -> str:
        clean_pat = (pattern or "").strip()
        if not clean_pat:
            return "ERROR: 'pattern' is required for grep_search."

        target, err = await self._guard.check_read(path or ".", action_label="grep_search")
        if err or target is None:
            return err or "ERROR: Invalid search path."
        if not target.exists():
            return f"ERROR: Path not found: {target}"

        safe_limit = max(1, min(100, int(max_results or 50)))
        clean_glob = (glob or "").strip()
        ci = bool(case_insensitive)

        # Single iCloud cloud-only file: kick on-demand download so rg/grep/read can inspect it
        if target.is_file() and is_icloud_dataless(target):
            await _trigger_icloud_download(target)
        # Directory containing iCloud dataless files: avoid rg/grep triggering mass cloud download stalls
        elif target.is_dir() and dir_contains_icloud_dataless(target):
            return await asyncio.to_thread(
                self._search_python_sync,
                target,
                clean_pat,
                clean_glob,
                ci,
                safe_limit,
                skip_icloud_dataless=True,
            )

        # Tier 1: ripgrep (`rg` via vendor/bin -> ~/.mia/bin -> PATH)
        rg_bin = find_binary("rg")
        if rg_bin:
            res = await self._search_with_rg(rg_bin, target, clean_pat, clean_glob, ci, safe_limit)
            if res is not None:
                return res

        # Tier 2: system `grep` (BSD / GNU)
        grep_bin = find_binary("grep")
        if grep_bin:
            res = await self._search_with_grep(grep_bin, target, clean_pat, clean_glob, ci, safe_limit)
            if res is not None:
                return res

        # Tier 3: pure Python `re` regex
        return await asyncio.to_thread(
            self._search_python_sync, target, clean_pat, clean_glob, ci, safe_limit,
        )
