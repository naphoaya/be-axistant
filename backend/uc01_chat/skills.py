"""Skill registry and glossary loaded from backend/uc01_chat/config/skills.json."""

from __future__ import annotations

import json
from pathlib import Path

from backend.shared.models import AgentKind, SkillDefinition


class SkillRegistry:
    def __init__(self, skills: list[SkillDefinition], glossary: list[str] | None = None):
        if not skills:
            raise ValueError("At least one skill must be configured")
        ids = [s.id for s in skills]
        if len(ids) != len(set(ids)):
            raise ValueError("Skill ids must be unique")
        self._skills = {s.id: s for s in skills}
        # Words users write for terms the documents name differently; the composer reads questions with it
        self.glossary = [line.strip() for line in glossary or [] if line.strip()]

    @classmethod
    def from_file(cls, path: str | Path) -> SkillRegistry:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls([SkillDefinition(**s) for s in data["skills"]], data.get("glossary", []))

    def get(self, skill_id: str) -> SkillDefinition | None:
        return self._skills.get(skill_id)

    def all(self) -> list[SkillDefinition]:
        return list(self._skills.values())

    def by_agent(self, agent: AgentKind) -> list[SkillDefinition]:
        return [s for s in self._skills.values() if s.agent == agent]

    def guidelines(self, skill_ids: list[str]) -> list[str]:
        """Answer guidelines of these skills, once each, in the given order."""
        found = []
        for skill_id in dict.fromkeys(skill_ids):
            skill = self._skills.get(skill_id)
            if skill is not None and skill.answer_guidelines.strip():
                found.append(skill.answer_guidelines.strip())
        return found

    @property
    def fallback(self) -> SkillDefinition | None:
        return next((s for s in self._skills.values() if s.is_fallback), None)

    def describe(self, available_agents: set[AgentKind]) -> str:
        """Skill list for the router prompt, limited to agents that are configured."""
        lines = []
        for s in self._skills.values():
            if s.agent not in available_agents:
                continue
            lines.append(f"- {s.id} ({s.agent}): {s.name}. {s.description}")
        return "\n".join(lines)
