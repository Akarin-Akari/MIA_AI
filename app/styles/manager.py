"""StyleManager — hot-switchable Output Style layer (`styles/*.md`).

Inspired by Claude Code's `/output-style`:
- Each persona/style is a standalone Markdown file under `styles/*.md`
- Active style is persisted atomically in `styles/.state.json`
- Injected cleanly into MemoryManager.get_context() without coupling to core logic
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _slugify(raw: str) -> str:
    return _SLUG_RE.sub("-", (raw or "").strip().lower()).strip("-")[:64] or "default"


def parse_style_markdown(text: str, fallback_name: str) -> tuple[str, str, str]:
    """Parse style frontmatter into (display_name, description, body)."""
    content = text.lstrip("\ufeff")
    display_name = fallback_name
    description = ""
    body = content

    if content.startswith("---"):
        lines = content.splitlines()
        end_idx = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end_idx = i
                break
        if end_idx is not None:
            body = "\n".join(lines[end_idx + 1 :]).strip()
            for raw_line in lines[1:end_idx]:
                if ":" not in raw_line:
                    continue
                k, v = raw_line.split(":", 1)
                key = k.strip().lower()
                val = v.strip().strip('"').strip("'")
                if key == "name" and val:
                    display_name = val
                elif key == "description" and val:
                    description = val

    if not description:
        for line in body.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                description = s[:140]
                break

    return display_name, description or "Output style preset.", body


@dataclass
class StyleInfo:
    key: str
    name: str
    description: str
    active: bool
    path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "description": self.description,
            "active": self.active,
            "path": self.path,
        }


class StyleManager:
    """Manages output styles under `styles_dir` with unified JSON or local atomic persistence."""

    def __init__(
        self,
        styles_dir: str = "styles",
        default_style: str = "mia-miao",
        settings_store: Any = None,
    ) -> None:
        self._styles_dir = Path(styles_dir).resolve()
        self._state_path = self._styles_dir / ".state.json"
        self._default_style = _slugify(default_style)
        self._settings_store = settings_store
        self._lock = asyncio.Lock()
        self._active_key: str = self._default_style
        self._styles_dir.mkdir(parents=True, exist_ok=True)
        self._load_state_sync()

    @property
    def active_style_key(self) -> str:
        return self._active_key

    def _load_state_sync(self) -> None:
        if self._settings_store is not None:
            saved = self._settings_store.get_dot("outputStyle.active")
            if saved:
                self._active_key = _slugify(str(saved))
                return
        if not self._state_path.exists():
            self._active_key = self._default_style
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("active"):
                self._active_key = _slugify(str(data["active"]))
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to read styles state: %s", e)
            self._active_key = self._default_style

    def _save_state_atomic_sync(self) -> None:
        self._styles_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"active": self._active_key}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self._state_path)

    def list_styles(self) -> list[StyleInfo]:
        if not self._styles_dir.exists():
            return []
        styles: list[StyleInfo] = []
        for md_file in sorted(self._styles_dir.glob("*.md"), key=lambda p: p.name.lower()):
            if md_file.name.startswith("."):
                continue
            try:
                raw = md_file.read_text(encoding="utf-8")
            except OSError:
                continue
            key = md_file.stem
            disp_name, desc, _ = parse_style_markdown(raw, fallback_name=key)
            styles.append(StyleInfo(
                key=key,
                name=disp_name,
                description=desc,
                active=(key == self._active_key),
                path=str(md_file),
            ))
        return styles

    def get_style(self, name_or_key: str) -> StyleInfo | None:
        slug = _slugify(name_or_key)
        for s in self.list_styles():
            if s.key == name_or_key or s.key == slug or s.name.lower() == name_or_key.strip().lower():
                return s
        return None

    def load_style_body(self, name_or_key: str) -> tuple[StyleInfo | None, str]:
        info = self.get_style(name_or_key)
        if info is None:
            return None, ""
        try:
            raw = Path(info.path).read_text(encoding="utf-8")
            _, _, body = parse_style_markdown(raw, fallback_name=info.key)
            return info, body
        except OSError:
            return info, ""

    async def set_active_style(self, name_or_key: str) -> StyleInfo:
        async with self._lock:
            info = self.get_style(name_or_key)
            if info is None:
                available = [s.key for s in self.list_styles()]
                raise FileNotFoundError(
                    f"Output style '{name_or_key}' not found. Available: {available}"
                )
            self._active_key = info.key
            if self._settings_store is not None:
                await self._settings_store.set_dot("outputStyle.active", info.key)
            else:
                await asyncio.to_thread(self._save_state_atomic_sync)
            return StyleInfo(
                key=info.key,
                name=info.name,
                description=info.description,
                active=True,
                path=info.path,
            )

    def build_prompt_section(self) -> str:
        """Render the active output style into a system prompt section."""
        info, body = self.load_style_body(self._active_key)
        if info is None or not body.strip():
            # Fallback to first available style if active key missing
            styles = self.list_styles()
            if not styles:
                return ""
            info, body = self.load_style_body(styles[0].key)
            if info is None or not body.strip():
                return ""
        return f"## Output Style & Persona ({info.name})\n{body.strip()}"
