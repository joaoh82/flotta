"""Tools: prepared tasks an agency gives an agent (FLOTTA-284).

A tool is something an agent is often asked for, made ready by its agency: a
name, a few words about it, an icon, **what the agent is told**, and the fields
a person fills in first, if any. A front end lists an agent's tools to whoever
may talk to it, shows the form, and builds the message from the wording and the
answers. `{Label}` in the wording stands for the field of that label.

**The control plane keeps a tool and sends nothing.** Using one is an ordinary
message in an ordinary conversation, written by the front end and sent when the
person presses send. So a tool works for every runtime, and nothing here can
make an agent do something its conversation could not.

Not the tools an agent *calls* (MCP servers, `flotta.mcp`): those are
connections. The word is the agency's clients', who see "Tools".

This module is what a tool may be, with no I/O.
"""

from __future__ import annotations

import re
from typing import Any

#: How many tools one agent has. A grid a person reads at a glance.
MAX_TOOLS = 12

NAME_MAX = 60
DESCRIPTION_MAX = 160
PROMPT_MAX = 4_000

#: The fields a person fills in, and what each may be.
MAX_FIELDS = 8
LABEL_MAX = 60
KINDS = ("text", "long_text", "choice", "date", "number")
MAX_OPTIONS = 12
OPTION_MAX = 60

#: An icon is a front end's own name for one of its pictures. Kept as a word,
#: so nothing that is not a word (a URL, markup) is ever stored as one.
_ICON = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
DEFAULT_ICON = "tool"


class InvalidTool(ValueError):
    """A tool that will not be kept, with why."""


def _line(raw: Any, what: str, limit: int, *, required: bool = True) -> str:
    if raw is None and not required:
        return ""
    if not isinstance(raw, str):
        raise InvalidTool(f"{what} is text")
    text = " ".join(raw.split())
    if not text and required:
        raise InvalidTool(f"{what} cannot be empty")
    if len(text) > limit:
        raise InvalidTool(f"{what} is at most {limit} characters")
    return text


def _field(raw: Any, seen: set[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise InvalidTool('a field is {"label": ..., "kind": ..., "required": ...}')
    unknown = sorted(set(raw) - {"label", "kind", "required", "options"})
    if unknown:
        raise InvalidTool(f"a field has no {unknown[0]!r}")
    label = _line(raw.get("label"), "a field's label", LABEL_MAX)
    if "{" in label or "}" in label:
        raise InvalidTool("a field's label has no braces: they mark it in the wording")
    if label.casefold() in seen:
        raise InvalidTool(f"two fields are called {label!r}")
    seen.add(label.casefold())
    kind = raw.get("kind", "text")
    if kind not in KINDS:
        raise InvalidTool(f"a field's kind is one of: {', '.join(KINDS)}")
    required = raw.get("required", True)
    if not isinstance(required, bool):
        raise InvalidTool("a field's required is true or false")
    field: dict[str, Any] = {"label": label, "kind": kind, "required": required}
    options = raw.get("options")
    if kind == "choice":
        if not isinstance(options, list) or not 2 <= len(options) <= MAX_OPTIONS:
            raise InvalidTool(f"a choice has 2 to {MAX_OPTIONS} options")
        tidy = [_line(option, "an option", OPTION_MAX) for option in options]
        if len({o.casefold() for o in tidy}) != len(tidy):
            raise InvalidTool(f"{label!r} has the same option twice")
        field["options"] = tidy
    elif options not in (None, []):
        raise InvalidTool("only a choice has options")
    return field


def checked(body: Any) -> dict[str, Any]:
    """A tool as it is kept, from what a caller sent, or `InvalidTool`.

    `{"name", "description", "icon", "prompt", "fields", "topic_id"}`. The
    wording keeps its line breaks; everything else is one line. `topic_id` is
    the topic a tool was made from (`flotta.topics`), kept so a page can say
    "already a tool"; it is not checked against anything.
    """
    if not isinstance(body, dict):
        raise InvalidTool("expected a tool as a JSON object")
    unknown = sorted(set(body) - {"name", "description", "icon", "prompt", "fields", "topic_id"})
    if unknown:
        raise InvalidTool(f"a tool has no {unknown[0]!r}")
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise InvalidTool("a tool says what the agent is told: prompt cannot be empty")
    prompt = prompt.strip()
    if len(prompt) > PROMPT_MAX:
        raise InvalidTool(f"what the agent is told is at most {PROMPT_MAX} characters")
    icon = body.get("icon") or DEFAULT_ICON
    if not isinstance(icon, str) or not _ICON.match(icon):
        raise InvalidTool("an icon is a short lowercase name, like calendar")
    fields = body.get("fields") or []
    if not isinstance(fields, list) or len(fields) > MAX_FIELDS:
        raise InvalidTool(f"a tool has at most {MAX_FIELDS} fields")
    seen: set[str] = set()
    topic = body.get("topic_id")
    if topic is not None and (not isinstance(topic, str) or not 0 < len(topic) <= 64):
        raise InvalidTool("topic_id is a topic's id")
    return {
        "name": _line(body.get("name"), "a tool's name", NAME_MAX),
        "description": _line(
            body.get("description"), "a tool's description", DESCRIPTION_MAX, required=False
        ),
        "icon": icon,
        "prompt": prompt,
        "fields": [_field(field, seen) for field in fields],
        "topic_id": topic,
    }
