"""The skills a visitor's turn is given: text the model reads, never code (FLOTTA-289).

An agent's skills live on its machine (`$HERMES_HOME/skills/<...>/SKILL.md`),
which a visitor's turn never reaches. So an embed keeps its own copy, in the
store (`embed_skills`): imported from the agent when the agency asks
(`flotta.provision.read_agent_skills`, which runs `flotta.box.skill_list` on
the machine), or written by the agency. The embed service reads only that copy,
from its cache, and never wakes a machine for a visitor.

**Instruction-only, decided here.** A skill is kept only when it is text and
nothing else (`classify`):

- no file beside `SKILL.md` but text (`.md`, `.txt`): a script, a binary or any
  other file is code the skill expects to run;
- no tool or toolset it requires (`metadata.hermes.requires_tools` and the
  rest, or an `allowed-tools` list): it is bound to the machine's tools;
- no shell or program in a code block: it tells the agent to run something.

What is kept is the `SKILL.md` body, as text: it goes into the system prompt
fenced and labelled as the agency's (`flotta.embed.runtime`). It is never
offered as a tool and never run. A skill that is excluded is reported with why,
so the agency sees what its embed was not given.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: The most skills an embed keeps, and how long each may be. Together they
#: bound what every visitor turn sends the model before a word is said.
MAX_SKILLS = 20
NAME_MAX = 64
DESCRIPTION_MAX = 300
INSTRUCTIONS_MAX = 8_000

_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
#: A fenced block in a language that is a program to run.
_CODE = re.compile(
    r"^[ \t]*(```|~~~)[ \t]*(bash|sh|shell|zsh|fish|console|terminal|powershell|ps1|cmd|bat|"
    r"python|py|python3|ipython|javascript|js|node|typescript|ts|ruby|rb|perl|php|go|rust|"
    r"sql|applescript)\b",
    re.IGNORECASE | re.MULTILINE,
)
#: Files that are reading matter, not something to run.
_TEXT_FILES = (".md", ".txt", ".markdown")
#: `metadata.hermes` keys that bind a skill to the machine's tools.
_TOOL_KEYS = ("requires_tools", "requires_toolsets", "fallback_for_tools", "fallback_for_toolsets")


class InvalidSkill(ValueError):
    """A skill the agency wrote that cannot be kept. The message is for them."""


@dataclass(frozen=True, slots=True)
class SkillText:
    """A skill as an embed keeps it."""

    name: str
    description: str
    instructions: str


def _frontmatter(text: str) -> tuple[dict[str, Any], str, bool]:
    """The YAML header as a mapping, the body after it, and whether the header
    was unreadable (which is reason enough not to trust the skill)."""
    found = _FRONTMATTER.match(text)
    if found is None:
        return {}, text, False
    import yaml

    try:
        parsed = yaml.safe_load(found.group(1))
    except yaml.YAMLError:
        return {}, text[found.end() :], True
    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        return {}, text[found.end() :], True
    return parsed, text[found.end() :], False


def tidy_name(raw: Any) -> str | None:
    """`raw` as an embed skill's name: lowercase letters, digits and `-`."""
    if not isinstance(raw, str):
        return None
    name = re.sub(r"[^a-z0-9-]+", "-", raw.strip().lower()).strip("-")[:NAME_MAX]
    return name if _NAME.fullmatch(name or "") else None


def _tool_binding(meta: Mapping[str, Any]) -> str | None:
    for key in ("allowed-tools", "allowed_tools", "tools"):
        if meta.get(key):
            return f"it names tools ({key})"
    metadata = meta.get("metadata")
    hermes = metadata.get("hermes") if isinstance(metadata, Mapping) else None
    if isinstance(hermes, Mapping):
        for key in _TOOL_KEYS:
            if hermes.get(key):
                return f"it needs the agent's tools ({key})"
    return None


def classify(listed: Sequence[Mapping[str, Any]]) -> tuple[list[SkillText], list[dict[str, str]]]:
    """What `flotta.box.skill_list` printed, split into the skills an embed
    may keep and the ones it may not, each of those with why."""
    kept: list[SkillText] = []
    excluded: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in listed:
        text = item.get("text") if isinstance(item.get("text"), str) else ""
        meta, body, unreadable = _frontmatter(str(text))
        name = tidy_name(meta.get("name")) or tidy_name(item.get("folder")) or ""
        shown = name or str(item.get("folder") or "unnamed")[:NAME_MAX]

        def drop(reason: str, *, called: str = shown) -> None:
            excluded.append({"name": called, "reason": reason})

        files = [str(f) for f in item.get("files") or [] if isinstance(f, str)]
        others = [f for f in files if not f.lower().endswith(_TEXT_FILES)]
        if not name:
            drop("it has no name that can be kept")
        elif name in seen:
            drop("another skill has the same name")
        elif unreadable:
            drop("its header could not be read")
        elif item.get("more_files") or others:
            drop(f"it carries files to run ({', '.join(others[:3]) or 'too many files'})")
        elif (binding := _tool_binding(meta)) is not None:
            drop(binding)
        elif _CODE.search(body):
            drop("it tells the agent to run commands or code")
        elif not body.strip():
            drop("it has no instructions")
        elif item.get("cut") or len(body.strip()) > INSTRUCTIONS_MAX:
            drop(f"it is longer than {INSTRUCTIONS_MAX} characters")
        else:
            seen.add(name)
            description = meta.get("description")
            kept.append(
                SkillText(
                    name=name,
                    description=(
                        description.strip()[:DESCRIPTION_MAX]
                        if isinstance(description, str)
                        else ""
                    ),
                    instructions=body.strip(),
                )
            )
    return kept, excluded


def checked_skill(name: Any, body: Any) -> SkillText:
    """A skill the agency writes: `{description?, instructions}`. Held to the
    same rule as an imported one: text, and no code block to run."""
    tidy = tidy_name(name)
    if tidy is None or tidy != name:
        raise InvalidSkill("a skill's name is lowercase letters, digits and '-', up to 64")
    if not isinstance(body, Mapping):
        raise InvalidSkill("send {description, instructions}")
    unknown = sorted(set(body) - {"description", "instructions"})
    if unknown:
        raise InvalidSkill(f"unknown field(s) {', '.join(unknown)}")
    instructions = body.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise InvalidSkill("instructions is the text the agent reads")
    if len(instructions.strip()) > INSTRUCTIONS_MAX:
        raise InvalidSkill(f"instructions is at most {INSTRUCTIONS_MAX} characters")
    if _CODE.search(instructions):
        raise InvalidSkill("an embed's skill is instructions only: a code block to run is not kept")
    description = body.get("description") or ""
    if not isinstance(description, str) or len(description.strip()) > DESCRIPTION_MAX:
        raise InvalidSkill(f"description is text, at most {DESCRIPTION_MAX} characters")
    return SkillText(tidy, description.strip(), instructions.strip())


def skill_json(skill: Any) -> dict[str, Any]:
    return {
        "name": skill.name,
        "description": skill.description,
        "instructions": skill.instructions,
        "source": skill.source,
        "updated_at": skill.updated_at,
    }
