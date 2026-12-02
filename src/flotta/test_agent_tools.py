"""Tools (FLOTTA-284): what a prepared task may be. No store and no HTTP here."""

from __future__ import annotations

import pytest

from flotta import agent_tools
from flotta.agent_tools import InvalidTool, checked

TOOL = {
    "name": "  Move a  visit ",
    "description": "Move or cancel a visit",
    "icon": "calendar",
    "prompt": "  Move {Patient}'s visit to {New day}.\nReason: {Reason}.  ",
    "fields": [
        {"label": "Patient"},
        {"label": "New day", "kind": "date", "required": True},
        {"label": "Reason", "kind": "long_text", "required": False},
        {"label": "Room", "kind": "choice", "options": [" One ", "Two"]},
    ],
}


def test_a_tool_is_tidied_and_keeps_the_wordings_line_breaks():
    assert checked(TOOL) == {
        "name": "Move a visit",
        "description": "Move or cancel a visit",
        "icon": "calendar",
        "prompt": "Move {Patient}'s visit to {New day}.\nReason: {Reason}.",
        "fields": [
            {"label": "Patient", "kind": "text", "required": True},
            {"label": "New day", "kind": "date", "required": True},
            {"label": "Reason", "kind": "long_text", "required": False},
            {"label": "Room", "kind": "choice", "required": True, "options": ["One", "Two"]},
        ],
        "topic_id": None,
    }


def test_a_tool_needs_only_a_name_and_what_the_agent_is_told():
    assert checked({"name": "Recall list", "prompt": "List who is due a check-up."}) == {
        "name": "Recall list",
        "description": "",
        "icon": agent_tools.DEFAULT_ICON,
        "prompt": "List who is due a check-up.",
        "fields": [],
        "topic_id": None,
    }
    assert checked({**TOOL, "topic_id": "tp-1"})["topic_id"] == "tp-1"


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"name": ""}, "name cannot be empty"),
        ({"name": 7}, "name is text"),
        ({"name": "x" * 61}, "at most 60"),
        ({"description": "x" * 161}, "at most 160"),
        ({"prompt": "  "}, "prompt cannot be empty"),
        ({"prompt": None}, "prompt cannot be empty"),
        ({"prompt": "x" * 4001}, "at most 4000"),
        ({"icon": "https://evil.example/x.svg"}, "short lowercase name"),
        ({"icon": "<svg>"}, "short lowercase name"),
        ({"icon": 3}, "short lowercase name"),
        ({"fields": "none"}, "at most 8 fields"),
        ({"fields": [{"label": f"F{n}"} for n in range(9)]}, "at most 8 fields"),
        ({"fields": ["Patient"]}, "a field is"),
        ({"fields": [{"label": ""}]}, "label cannot be empty"),
        ({"fields": [{"label": "A {b}"}]}, "no braces"),
        ({"fields": [{"label": "Day"}, {"label": "day"}]}, "two fields are called"),
        ({"fields": [{"label": "Day", "kind": "file"}]}, "kind is one of"),
        ({"fields": [{"label": "Day", "required": "yes"}]}, "true or false"),
        ({"fields": [{"label": "Day", "placeholder": "x"}]}, "no 'placeholder'"),
        ({"fields": [{"label": "Room", "kind": "choice"}]}, "2 to 12 options"),
        ({"fields": [{"label": "Room", "kind": "choice", "options": ["One"]}]}, "2 to 12"),
        ({"fields": [{"label": "Room", "kind": "choice", "options": ["A", "a"]}]}, "twice"),
        ({"fields": [{"label": "Room", "kind": "choice", "options": ["A", 2]}]}, "option is text"),
        ({"fields": [{"label": "Day", "kind": "text", "options": ["A", "B"]}]}, "only a choice"),
        ({"topic_id": 9}, "topic's id"),
        ({"topic_id": "x" * 65}, "topic's id"),
        ({"sends": True}, "no 'sends'"),
    ],
)
def test_what_a_tool_may_not_be(change, why):
    with pytest.raises(InvalidTool, match=why):
        checked({**TOOL, **change})


@pytest.mark.parametrize("body", [None, "a tool", ["a", "tool"], 3])
def test_a_tool_is_an_object(body):
    with pytest.raises(InvalidTool, match="JSON object"):
        checked(body)
