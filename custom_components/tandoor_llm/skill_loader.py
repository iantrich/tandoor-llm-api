"""Skills: written guidance served to LLM clients through the get_skill tool.

Home Assistant's MCP server sends clients no instructions, and an integration
cannot add MCP prompts or resources to it. Tools are the one thing every client
reads, so the guidance is served by a tool.

Each skill is a Markdown file in `skills/` with `name` and `description` front
matter. Rules that belong to one household are not kept here: they are the
integration's house rules option.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

SKILLS_DIR = Path(__file__).parent / "skills"


@dataclass(frozen=True, slots=True)
class Skill:
    """One piece of guidance."""

    name: str
    description: str
    content: str


def parse_skill(text: str) -> Skill:
    """Split a skill file into its front matter and body."""
    _, header, body = text.split("---\n", 2)
    fields = dict(line.split(": ", 1) for line in header.strip().splitlines())
    return Skill(fields["name"], fields["description"], body.strip())


def load_skills() -> dict[str, Skill]:
    """Read every bundled skill. Blocking: run it in the executor."""
    skills = [
        parse_skill(path.read_text(encoding="utf-8"))
        for path in sorted(SKILLS_DIR.glob("*.md"))
    ]
    return {skill.name: skill for skill in skills}
