"""Layer 1 Context Engineering: Unified Tool Output Budget & Lossless Disk Spill.

Prevents single oversized tool outputs (e.g. 40KB MCP JSON, giant bash logs, large web fetches)
from flooding small edge-model context windows WITHOUT losing data or breaking KV prefix cache:
- Outputs <= `max_inline_chars` pass straight through untouched (0ms overhead).
- Oversized outputs are atomically spilled to `~/.mia/memory/tool_outputs/<conv>/<tool>_<id>.txt`
  via `{tmp} -> os.replace`, returning a compact head + tail preview and disk path pointer.
- Immune to Claude Code's cascading-spill bug: `read_file`/`grep_search` calls targeting
  `spill_dir` are automatically exempted from re-spilling.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any

from app.tools.bash import POLICY_BLOCKED_PREFIX

logger = logging.getLogger(__name__)

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _sanitize_segment(raw: str, fallback: str, max_len: int = 32) -> str:
    clean = _SAFE_SEGMENT_RE.sub("_", (raw or "").strip()).strip("._-")
    if not clean:
        return fallback
    return clean[:max_len]


class ToolOutputGuard:
    """Lossless disk-spill budget guard executed at Stage 4b of `ToolRegistry.execute()`."""

    def __init__(
        self,
        spill_dir: str | Path,
        *,
        max_inline_chars: int = 8000,
        head_preview_chars: int = 1600,
        tail_preview_chars: int = 500,
        enabled: bool = True,
    ) -> None:
        self._spill_dir = Path(spill_dir).expanduser().resolve()
        self._max_inline_chars = max(1000, int(max_inline_chars))
        self._head_preview_chars = max(200, int(head_preview_chars))
        self._tail_preview_chars = max(100, int(tail_preview_chars))
        self._enabled = bool(enabled)

    @property
    def spill_dir(self) -> Path:
        return self._spill_dir

    @property
    def max_inline_chars(self) -> int:
        return self._max_inline_chars

    @property
    def enabled(self) -> bool:
        return self._enabled

    def is_reading_spill_dir(self, tool_name: str, tool_input: dict[str, Any]) -> bool:
        """Prevent cascading disk spills when the model inspects an already-spilled file."""
        if tool_name not in ("read_file", "grep_search", "find_files"):
            return False
        raw_path = str(tool_input.get("path") or "").strip()
        if not raw_path:
            return False
        try:
            cand = Path(raw_path).expanduser().resolve()
            return cand == self._spill_dir or self._spill_dir in cand.parents
        except OSError:
            return False

    def _write_spill_sync(self, conv_id: str, tool_name: str, tool_call_id: str, content: str) -> Path:
        conv_seg = _sanitize_segment(conv_id[:16] if conv_id else "default", "default", max_len=24)
        tool_seg = _sanitize_segment(tool_name, "tool", max_len=24)
        call_seg = _sanitize_segment(tool_call_id, uuid.uuid4().hex[:10], max_len=24)

        target_dir = self._spill_dir / conv_seg
        target_dir.mkdir(parents=True, exist_ok=True)
        dst = target_dir / f"{tool_seg}_{call_seg}.txt"
        tmp = dst.with_name(dst.name + ".mia.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, dst)
        return dst

    def list_spills(self, conv_id: str = "", *, limit: int = 8) -> list[dict[str, Any]]:
        """List disk-spilled tool output artifacts for `conv_id` (newest first, 0ms safe scan)."""
        if not self._spill_dir.is_dir():
            return []
        if conv_id:
            conv_seg = _sanitize_segment(conv_id[:16], "default", max_len=24)
            target_dir = self._spill_dir / conv_seg
            if not target_dir.is_dir():
                return []
            candidates = [p for p in target_dir.glob("*.txt") if p.is_file()]
        else:
            candidates = [p for p in self._spill_dir.rglob("*.txt") if p.is_file()]

        rows: list[tuple[float, dict[str, Any]]] = []
        for p in candidates:
            try:
                st = p.stat()
            except OSError:
                continue
            tool_prefix = p.stem.split("_", 1)[0] if "_" in p.stem else p.stem
            rows.append((
                st.st_mtime,
                {
                    "name": p.name,
                    "tool": tool_prefix,
                    "path": str(p),
                    "size_bytes": int(st.st_size),
                },
            ))
        rows.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in rows[: max(1, int(limit))]]

    async def guard(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        output: str,
        *,
        conv_id: str = "",
        tool_call_id: str = "",
    ) -> str:
        """Return `output` inline if within budget, else atomically spill to disk with preview."""
        if not self._enabled or not output:
            return output
        if len(output) <= self._max_inline_chars:
            return output
        if output.startswith(POLICY_BLOCKED_PREFIX):
            return output
        if self.is_reading_spill_dir(tool_name, tool_input):
            return output

        total_chars = len(output)
        total_lines = output.count("\n") + 1
        head = output[: self._head_preview_chars].rstrip()
        tail = output[-self._tail_preview_chars :].lstrip() if total_chars > (self._head_preview_chars + self._tail_preview_chars + 120) else ""
        omitted = max(0, total_chars - len(head) - len(tail))

        try:
            spilled_path = await asyncio.to_thread(
                self._write_spill_sync,
                conv_id,
                tool_name,
                tool_call_id,
                output,
            )
        except OSError as e:
            logger.warning("Failed to spill oversized '%s' output to disk (falling back to head+tail): %s", tool_name, e)
            parts = [
                f"[Tool output truncated inline: {total_chars:,} chars ({total_lines:,} lines); disk spill unavailable]",
                head,
            ]
            if tail:
                parts.append(f"... [{omitted:,} chars omitted] ...")
                parts.append(tail)
            return "\n".join(parts)

        lines = [
            f"[Tool output spilled to disk: {total_chars:,} chars ({total_lines:,} lines) -> {spilled_path}]",
            f'Use `read_file(path="{spilled_path}", offset=1, limit=120)` or `grep_search(pattern="...", path="{spilled_path}")` to inspect details.',
            "--- Preview (head) ---",
            head,
        ]
        if tail:
            lines.append(f"... [{omitted:,} chars omitted — full output saved on disk] ...")
            lines.append("--- Preview (tail) ---")
            lines.append(tail)
        return "\n".join(lines)
