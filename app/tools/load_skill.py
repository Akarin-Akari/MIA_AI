"""LoadSkillTool — on-demand progressive disclosure for installed SKILL.md skills."""

from __future__ import annotations

from typing import Any

from app.skills.manager import SkillManager
from app.tools.base import BaseTool

_MAX_SKILL_BODY_CHARS = 16000


class LoadSkillTool(BaseTool):
    """Load the full SKILL.md instructions of an enabled installed skill on demand."""

    def __init__(self, skill_manager: SkillManager) -> None:
        self._manager = skill_manager

    @property
    def name(self) -> str:
        return "load_skill"

    @property
    def description(self) -> str:
        return (
            "Load the full instructions (SKILL.md) for an enabled installed skill by name. "
            "Use this when the user's request matches a skill listed under 'Installed Skills'."
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Exact name of the installed skill to load.",
                },
            },
            "required": ["name"],
        }

    def execute(self, name: str = "") -> str:
        if not name.strip():
            available = [s.name for s in self._manager.list_skills() if s.enabled]
            return f"ERROR: 'name' is required. Enabled skills: {available}"

        info, text = self._manager.load_skill_content(name.strip(), allow_disabled=False)
        if info is None:
            available = [s.name for s in self._manager.list_skills() if s.enabled]
            return f"ERROR: Skill '{name}' not found. Enabled skills: {available}"
        if not info.enabled:
            return f"ERROR: Skill '{info.name}' is currently disabled. User can enable it with /skills enable {info.name}."

        if len(text) > _MAX_SKILL_BODY_CHARS:
            text = text[:_MAX_SKILL_BODY_CHARS] + "\n... [skill truncated]"
        return f"# Loaded Skill: {info.name}\n\n{text}"
