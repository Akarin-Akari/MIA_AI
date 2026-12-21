"""SkillManager — install, toggle, remove, and load SKILL.md agent skills.

Follows the standard SKILL.md format (YAML frontmatter `name` + `description` + markdown body)
with progressive disclosure:
- Only a compact index (name + description) of enabled skills is injected into system prompt
- Full skill instructions are loaded on demand via the `load_skill` tool

Concurrency safety:
- Instance-level asyncio.Lock protects registry writes
- Atomic write ({path}.tmp -> os.replace) prevents corrupted state files
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_MAX_REMOTE_SKILL_BYTES = 512 * 1024  # 512 KiB safety cap
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return slug[:64] or "unnamed-skill"


def parse_skill_markdown(text: str, fallback_name: str = "unnamed-skill") -> tuple[str, str, str]:
    """Parse SKILL.md frontmatter into (name, description, body)."""
    content = text.lstrip("\ufeff")
    name = fallback_name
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
            fm_lines = lines[1:end_idx]
            body = "\n".join(lines[end_idx + 1 :]).strip()
            for raw_line in fm_lines:
                if ":" not in raw_line:
                    continue
                k, v = raw_line.split(":", 1)
                key = k.strip().lower()
                val = v.strip().strip('"').strip("'")
                if key == "name" and val:
                    name = val
                elif key == "description" and val:
                    description = val

    if not description:
        # Derive a short fallback description from first non-heading prose line
        for line in body.splitlines():
            s = line.strip()
            if s and not s.startswith("#") and not s.startswith("```"):
                description = s[:160]
                break

    return _slugify(name), description or "Installed agent skill.", body


@dataclass
class SkillInfo:
    """Metadata snapshot for an installed skill."""

    name: str
    description: str
    enabled: bool
    path: str
    source: str = "local"
    installed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "enabled": self.enabled,
            "path": self.path,
            "source": self.source,
            "installed_at": self.installed_at,
        }


class SkillManager:
    """Manages installed SKILL.md bundles inside `skills_dir`."""

    def __init__(self, skills_dir: str = "skills", settings_store: Any = None) -> None:
        self._skills_dir = Path(skills_dir).resolve()
        self._registry_path = self._skills_dir / ".registry.json"
        self._settings_store = settings_store
        self._lock = asyncio.Lock()
        self._registry_cache: dict[str, dict[str, Any]] = {}
        self._skills_dir.mkdir(parents=True, exist_ok=True)
        self._load_registry_sync()

    @property
    def skills_dir(self) -> Path:
        return self._skills_dir

    def _load_registry_sync(self) -> None:
        if self._settings_store is not None:
            unified = self._settings_store.get_enabled_map("skills")
            self._registry_cache = {k: {"enabled": bool(v)} for k, v in unified.items()}
            return
        if not self._registry_path.exists():
            self._registry_cache = {}
            return
        try:
            data = json.loads(self._registry_path.read_text(encoding="utf-8"))
            self._registry_cache = data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to read skills registry: %s", e)
            self._registry_cache = {}

    def _save_registry_atomic_sync(self) -> None:
        self._skills_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self._registry_path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(self._registry_cache, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self._registry_path)

    def list_skills(self) -> list[SkillInfo]:
        """Discover all valid skill folders under skills_dir and merge registry flags."""
        if not self._skills_dir.exists():
            return []

        skills: list[SkillInfo] = []
        for entry in sorted(self._skills_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                raw = skill_md.read_text(encoding="utf-8")
            except OSError:
                continue
            parsed_name, description, _ = parse_skill_markdown(raw, fallback_name=entry.name)
            skill_key = entry.name
            meta = self._registry_cache.get(skill_key) or self._registry_cache.get(parsed_name) or {}
            skills.append(
                SkillInfo(
                    name=skill_key,
                    description=description,
                    enabled=bool(meta.get("enabled", True)),
                    path=str(skill_md),
                    source=str(meta.get("source", "local")),
                    installed_at=str(meta.get("installed_at", "")),
                )
            )
        return skills

    def get_skill(self, name: str) -> SkillInfo | None:
        slug = _slugify(name)
        for sk in self.list_skills():
            if sk.name == name or sk.name == slug:
                return sk
        return None

    def load_skill_content(self, name: str, allow_disabled: bool = False) -> tuple[SkillInfo | None, str]:
        """Load full SKILL.md text for an installed skill."""
        info = self.get_skill(name)
        if info is None:
            return None, ""
        if not info.enabled and not allow_disabled:
            return info, ""
        try:
            text = Path(info.path).read_text(encoding="utf-8")
            return info, text
        except OSError:
            return info, ""

    def build_prompt_index(self) -> str:
        """Build lightweight progressive-disclosure index for system prompt injection."""
        enabled = [s for s in self.list_skills() if s.enabled]
        if not enabled:
            return ""
        lines = [
            "## Installed Skills",
            "When a user task matches one of the skills below, call `load_skill` with its exact name to load full instructions before proceeding:",
        ]
        for s in enabled:
            lines.append(f"- `{s.name}`: {s.description}")
        return "\n".join(lines)

    async def set_enabled(self, name: str, enabled: bool) -> SkillInfo:
        """Enable or disable an installed skill."""
        async with self._lock:
            info = self.get_skill(name)
            if info is None:
                raise FileNotFoundError(f"Skill '{name}' not found.")
            entry = dict(self._registry_cache.get(info.name, {}))
            entry["enabled"] = bool(enabled)
            entry.setdefault("source", info.source)
            self._registry_cache[info.name] = entry
            if self._settings_store is not None:
                await self._settings_store.set_enabled_entry("skills", info.name, bool(enabled))
            else:
                await asyncio.to_thread(self._save_registry_atomic_sync)
            return SkillInfo(
                name=info.name,
                description=info.description,
                enabled=bool(enabled),
                path=info.path,
                source=info.source,
                installed_at=info.installed_at,
            )

    async def remove_skill(self, name: str) -> bool:
        """Safely remove an installed skill directory strictly inside skills_dir."""
        async with self._lock:
            info = self.get_skill(name)
            if info is None:
                return False
            target_dir = Path(info.path).parent.resolve()
            if target_dir.parent != self._skills_dir:
                raise ValueError("Refusing to remove directory outside managed skills directory.")
            await asyncio.to_thread(shutil.rmtree, target_dir)
            self._registry_cache.pop(info.name, None)
            if self._settings_store is not None:
                await self._settings_store.remove_enabled_entry("skills", info.name)
            else:
                await asyncio.to_thread(self._save_registry_atomic_sync)
            return True

    async def install_skill(self, source: str, name_override: str = "") -> SkillInfo:
        """Install a SKILL.md skill from local directory, local file, URL, or GitHub slug."""
        src = (source or "").strip()
        if not src:
            raise ValueError("Skill source path or URL is required.")

        async with self._lock:
            expanded = Path(src).expanduser()
            if expanded.exists():
                return await self._install_from_local(expanded.resolve(), name_override)

            # Check remote URL or GitHub owner/repo shorthand
            if src.startswith("http://") or src.startswith("https://") or "/" in src:
                return await self._install_from_remote(src, name_override)

            raise FileNotFoundError(
                f"Skill source '{src}' not found locally and is not a valid URL / GitHub repo."
            )

    async def _install_from_local(self, path: Path, name_override: str) -> SkillInfo:
        if path.is_dir():
            skill_md = path / "SKILL.md"
            if not skill_md.is_file():
                raise ValueError(f"Directory '{path}' does not contain a SKILL.md file.")
            raw = skill_md.read_text(encoding="utf-8")
            parsed_name, description, _ = parse_skill_markdown(raw, fallback_name=path.name)
            slug = _slugify(name_override or parsed_name)
            dest_dir = (self._skills_dir / slug).resolve()
            if dest_dir.parent != self._skills_dir:
                raise ValueError("Invalid skill target name.")

            def _copy() -> None:
                if dest_dir.exists() and dest_dir != path:
                    shutil.rmtree(dest_dir)
                if dest_dir != path:
                    shutil.copytree(path, dest_dir)

            await asyncio.to_thread(_copy)
            return await self._record_install(slug, description, dest_dir / "SKILL.md", source=str(path))

        if path.is_file():
            raw = path.read_text(encoding="utf-8")
            fallback = path.parent.name if path.name.lower() == "skill.md" else path.stem
            parsed_name, description, _ = parse_skill_markdown(raw, fallback_name=fallback)
            slug = _slugify(name_override or parsed_name)
            dest_dir = (self._skills_dir / slug).resolve()
            if dest_dir.parent != self._skills_dir:
                raise ValueError("Invalid skill target name.")

            def _write_single() -> None:
                dest_dir.mkdir(parents=True, exist_ok=True)
                (dest_dir / "SKILL.md").write_text(raw, encoding="utf-8")

            await asyncio.to_thread(_write_single)
            return await self._record_install(slug, description, dest_dir / "SKILL.md", source=str(path))

        raise ValueError(f"Unsupported local skill source: {path}")

    @staticmethod
    def _candidate_raw_urls(source: str) -> list[str]:
        """Resolve direct URL, GitHub web URL, or owner/repo[/subpath] to raw SKILL.md URLs."""
        s = source.strip().rstrip("/")
        if s.startswith("https://raw.githubusercontent.com/"):
            return [s if s.endswith(".md") else f"{s}/SKILL.md"]

        gh_blob = re.match(r"^https?://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$", s)
        if gh_blob:
            owner, repo, branch, subpath = gh_blob.groups()
            return [f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{subpath}"]

        gh_tree = re.match(r"^https?://github\.com/([^/]+)/([^/]+)/tree/([^/]+)/(.+)$", s)
        if gh_tree:
            owner, repo, branch, subpath = gh_tree.groups()
            subpath = subpath.rstrip("/")
            return [f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{subpath}/SKILL.md"]

        gh_repo = re.match(r"^https?://github\.com/([^/]+)/([^/]+?)(?:\.git)?$", s)
        if gh_repo:
            owner, repo = gh_repo.groups()
            return [
                f"https://raw.githubusercontent.com/{owner}/{repo}/main/SKILL.md",
                f"https://raw.githubusercontent.com/{owner}/{repo}/master/SKILL.md",
            ]

        if s.startswith("http://") or s.startswith("https://"):
            return [s]

        # Shorthand: owner/repo or owner/repo/path/to/skill
        parts = [p for p in s.split("/") if p]
        if len(parts) >= 2:
            owner, repo = parts[0], parts[1]
            sub = "/".join(parts[2:])
            suffix = f"{sub}/SKILL.md" if sub else "SKILL.md"
            return [
                f"https://raw.githubusercontent.com/{owner}/{repo}/main/{suffix}",
                f"https://raw.githubusercontent.com/{owner}/{repo}/master/{suffix}",
            ]
        return []

    @staticmethod
    def _download_text_sync(url: str) -> str:
        req = urllib.request.Request(url, headers={"User-Agent": "MIA-Agent-SkillInstaller/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read(_MAX_REMOTE_SKILL_BYTES + 1)
            if len(raw) > _MAX_REMOTE_SKILL_BYTES:
                raise ValueError("Remote SKILL.md exceeds 512 KiB size limit.")
            return raw.decode("utf-8", errors="replace")

    async def _install_from_remote(self, source: str, name_override: str) -> SkillInfo:
        urls = self._candidate_raw_urls(source)
        if not urls:
            raise ValueError(f"Could not resolve skill URL from '{source}'.")

        last_err: Exception | None = None
        content = ""
        resolved_url = ""
        for url in urls:
            try:
                content = await asyncio.to_thread(self._download_text_sync, url)
                resolved_url = url
                break
            except Exception as e:
                last_err = e
        if not content:
            raise RuntimeError(f"Failed to download SKILL.md from '{source}': {last_err}")

        fallback = source.rstrip("/").split("/")[-1]
        if fallback.lower() == "skill.md":
            parts = source.rstrip("/").split("/")
            fallback = parts[-2] if len(parts) >= 2 else "remote-skill"
        parsed_name, description, _ = parse_skill_markdown(content, fallback_name=fallback)
        slug = _slugify(name_override or parsed_name)
        dest_dir = (self._skills_dir / slug).resolve()
        if dest_dir.parent != self._skills_dir:
            raise ValueError("Invalid skill target name.")

        def _write() -> None:
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / "SKILL.md").write_text(content, encoding="utf-8")

        await asyncio.to_thread(_write)
        return await self._record_install(slug, description, dest_dir / "SKILL.md", source=resolved_url)

    async def _record_install(
        self,
        slug: str,
        description: str,
        skill_md_path: Path,
        source: str,
    ) -> SkillInfo:
        now = datetime.now(timezone.utc).isoformat()
        self._registry_cache[slug] = {
            "enabled": True,
            "source": source,
            "installed_at": now,
        }
        if self._settings_store is not None:
            await self._settings_store.set_enabled_entry("skills", slug, True)
        else:
            await asyncio.to_thread(self._save_registry_atomic_sync)
        return SkillInfo(
            name=slug,
            description=description,
            enabled=True,
            path=str(skill_md_path),
            source=source,
            installed_at=now,
        )
