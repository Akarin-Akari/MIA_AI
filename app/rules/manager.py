"""RuleManager — load, toggle, add, remove, and render `rules/*.md` agent rules.

Follows Claude Code / Antigravity rules conventions:
- Markdown files under `rules/*.md` with optional YAML frontmatter (`name`, `description`, `priority`, `enabled`)
- Instance-level asyncio.Lock + atomic registry write for concurrency safety
- Dynamic prompt injection including the active permission tier context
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
    return _SLUG_RE.sub("-", (raw or "").strip().lower()).strip("-")[:64] or "custom-rule"


def parse_rule_markdown(text: str, fallback_name: str) -> tuple[str, str, int, bool, str]:
    """Parse frontmatter into (name, description, priority, default_enabled, body)."""
    content = text.lstrip("\ufeff")
    name = fallback_name
    description = ""
    priority = 50
    default_enabled = True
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
                    name = val
                elif key == "description" and val:
                    description = val
                elif key == "priority" and val.isdigit():
                    priority = int(val)
                elif key in ("enabled", "always_apply"):
                    default_enabled = val.lower() not in ("false", "0", "no", "off")

    if not description:
        for line in body.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                description = s[:140]
                break

    return _slugify(name), description or "Agent behavior rule.", priority, default_enabled, body


@dataclass
class RuleInfo:
    name: str
    description: str
    enabled: bool
    priority: int
    path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "enabled": self.enabled,
            "priority": self.priority,
            "path": self.path,
        }


class RuleManager:
    """Manages Markdown rule files under `rules_dir`."""

    def __init__(self, rules_dir: str = "rules", settings_store: Any = None) -> None:
        self._rules_dir = Path(rules_dir).resolve()
        self._registry_path = self._rules_dir / ".registry.json"
        self._settings_store = settings_store
        self._lock = asyncio.Lock()
        self._overrides: dict[str, dict[str, Any]] = {}
        self._rules_dir.mkdir(parents=True, exist_ok=True)
        self._load_registry_sync()

    @property
    def rules_dir(self) -> Path:
        return self._rules_dir

    def _load_registry_sync(self) -> None:
        if self._settings_store is not None:
            unified = self._settings_store.get_enabled_map("rules")
            self._overrides = {k: {"enabled": bool(v)} for k, v in unified.items()}
            return
        if not self._registry_path.exists():
            self._overrides = {}
            return
        try:
            raw = json.loads(self._registry_path.read_text(encoding="utf-8"))
            self._overrides = raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to read rules registry: %s", e)
            self._overrides = {}

    def _save_registry_atomic_sync(self) -> None:
        self._rules_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._registry_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._overrides, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._registry_path)

    def list_rules(self) -> list[RuleInfo]:
        if not self._rules_dir.exists():
            return []
        items: list[RuleInfo] = []
        for md_file in sorted(self._rules_dir.glob("*.md"), key=lambda p: p.name.lower()):
            if md_file.name.startswith("."):
                continue
            try:
                raw = md_file.read_text(encoding="utf-8")
            except OSError:
                continue
            key = md_file.stem
            parsed_name, desc, prio, default_enabled, _ = parse_rule_markdown(raw, fallback_name=key)
            meta = self._overrides.get(key) or self._overrides.get(parsed_name) or {}
            enabled = bool(meta["enabled"]) if "enabled" in meta else default_enabled
            items.append(RuleInfo(
                name=key,
                description=desc,
                enabled=enabled,
                priority=prio,
                path=str(md_file),
            ))
        items.sort(key=lambda r: (r.priority, r.name))
        return items

    def get_rule(self, name: str) -> RuleInfo | None:
        slug = _slugify(name)
        for r in self.list_rules():
            if r.name == name or r.name == slug:
                return r
        return None

    def load_rule_body(self, name: str) -> tuple[RuleInfo | None, str]:
        info = self.get_rule(name)
        if info is None:
            return None, ""
        try:
            raw = Path(info.path).read_text(encoding="utf-8")
            _, _, _, _, body = parse_rule_markdown(raw, fallback_name=info.name)
            return info, body
        except OSError:
            return info, ""

    def build_prompt_section(self, permission_mode: str = "readonly", workspace_dir: str = "") -> str:
        """Compile enabled rules first, then append dynamic active permission tier & workspace at the tail.

        Placing dynamic runtime state at the very end preserves LLM KV prefix caching
        when the user switches permission modes or workspaces.
        """
        enabled = [r for r in self.list_rules() if r.enabled]
        parts: list[str] = ["## Active Runtime Rules & Permission Tier"]

        for rule in enabled:
            _, body = self.load_rule_body(rule.name)
            if body.strip():
                parts.append(f"### Rule: {rule.name}\n{body.strip()}")

        tier_lines: list[str] = [f"- **Active Permission Tier**: `{permission_mode}`"]
        if workspace_dir:
            tier_lines.append(f"- **Active Workspace Directory**: `{workspace_dir}`")
        if permission_mode == "unrestricted":
            tier_lines.append(
                "- **CRITICAL (UNRESTRICTED MODE)**: Code-level sandbox checks are relaxed. "
                "YOU are the primary safety boundary — NEVER run destructive OS commands, wipe disks, "
                "exfiltrate secrets/keys, or perform irreversible system changes without explicit user confirmation."
            )
        elif permission_mode == "full-audited":
            tier_lines.append(
                "- **AUDITED MODE**: Full paths are allowed, and non-readonly writes/commands are audited by Self-Verifier before execution."
            )
        elif permission_mode == "workspace-write":
            tier_lines.append(
                "- **WORKSPACE-WRITE MODE**: You may read/write/run dev commands strictly inside the workspace; outside paths and `.env`/keys remain blocked."
            )
        else:
            tier_lines.append(
                "- **READONLY MODE**: Only read-only workspace commands are permitted; disk writes and file downloads (`save_to`) are blocked."
            )
        parts.append("\n".join(tier_lines))

        return "\n\n".join(parts)

    async def set_enabled(self, name: str, enabled: bool) -> RuleInfo:
        async with self._lock:
            info = self.get_rule(name)
            if info is None:
                raise FileNotFoundError(f"Rule '{name}' not found.")
            entry = dict(self._overrides.get(info.name, {}))
            entry["enabled"] = bool(enabled)
            self._overrides[info.name] = entry
            if self._settings_store is not None:
                await self._settings_store.set_enabled_entry("rules", info.name, bool(enabled))
            else:
                await asyncio.to_thread(self._save_registry_atomic_sync)
            return RuleInfo(
                name=info.name,
                description=info.description,
                enabled=bool(enabled),
                priority=info.priority,
                path=info.path,
            )

    async def add_rule(self, name: str, content: str, description: str = "") -> RuleInfo:
        """Create or overwrite a rule Markdown file inside rules_dir."""
        slug = _slugify(name)
        if not content.strip():
            raise ValueError("Rule content cannot be empty.")

        async with self._lock:
            target = (self._rules_dir / f"{slug}.md").resolve()
            if target.parent != self._rules_dir:
                raise ValueError("Invalid rule name.")

            if content.lstrip().startswith("---"):
                full_text = content
            else:
                desc = description.strip() or content.strip().splitlines()[0][:120]
                full_text = f"---\nname: {slug}\ndescription: {desc}\npriority: 50\nenabled: true\n---\n\n{content.strip()}\n"

            def _write() -> None:
                self._rules_dir.mkdir(parents=True, exist_ok=True)
                tmp = target.with_suffix(".md.tmp")
                tmp.write_text(full_text, encoding="utf-8")
                os.replace(tmp, target)

            await asyncio.to_thread(_write)
            self._overrides[slug] = {"enabled": True}
            if self._settings_store is not None:
                await self._settings_store.set_enabled_entry("rules", slug, True)
            else:
                await asyncio.to_thread(self._save_registry_atomic_sync)
            return self.get_rule(slug) or RuleInfo(slug, description, True, 50, str(target))

    async def remove_rule(self, name: str) -> bool:
        async with self._lock:
            info = self.get_rule(name)
            if info is None:
                return False
            target = Path(info.path).resolve()
            if target.parent != self._rules_dir:
                raise ValueError("Refusing to remove file outside managed rules directory.")
            await asyncio.to_thread(target.unlink)
            self._overrides.pop(info.name, None)
            if self._settings_store is not None:
                await self._settings_store.remove_enabled_entry("rules", info.name)
            else:
                await asyncio.to_thread(self._save_registry_atomic_sync)
            return True
