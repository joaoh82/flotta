"""Which of an agent's skills an embed may keep: text, never code (FLOTTA-289)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from flotta.backend import ExecResult
from flotta.box import skill_list
from flotta.embed.skills import InvalidSkill, checked_skill, classify

TEXT_ONLY = """---
name: refunds
description: How to answer refund questions
---

# Refunds

Refunds take five working days. Point people to the refunds page.
"""

RUNS_A_SCRIPT = """---
name: export-report
description: Make the weekly report
---

Run `scripts/export.py` and attach what it prints.
"""

NEEDS_TOOLS = """---
name: deploy
description: Deploy the site
metadata:
  hermes:
    requires_toolsets: [terminal]
---

Deploy when asked.
"""

SHELL_BLOCK = """---
name: restart
---

To restart the service:

```bash
systemctl restart shop
```
"""


def _skill(root: Path, folder: str, text: str, **files: str) -> None:
    where = root / "skills" / "support" / folder
    where.mkdir(parents=True)
    (where / "SKILL.md").write_text(text)
    for name, body in files.items():
        path = where / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)


@pytest.fixture
def home(tmp_path):
    """An agent's HERMES_HOME with one skill of each kind."""
    _skill(tmp_path, "refunds", TEXT_ONLY, **{"references__policy.md": "The policy."})
    _skill(tmp_path, "export-report", RUNS_A_SCRIPT, **{"scripts__export.py": "print(1)"})
    _skill(tmp_path, "deploy", NEEDS_TOOLS)
    _skill(tmp_path, "restart", SHELL_BLOCK)
    return tmp_path


def _listed(home: Path) -> list[dict]:
    """`flotta.box.skill_list` as the box runs it: a script, with its own Python."""
    out = subprocess.run(
        [sys.executable, skill_list.__file__],
        env={"HERMES_HOME": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout)["skills"]


def test_only_a_skill_that_is_text_alone_is_kept(home):
    kept, excluded = classify(_listed(home))
    assert [(k.name, k.description) for k in kept] == [
        ("refunds", "How to answer refund questions")
    ]
    assert kept[0].instructions.startswith("# Refunds")
    assert "---" not in kept[0].instructions
    reasons = {e["name"]: e["reason"] for e in excluded}
    assert set(reasons) == {"export-report", "deploy", "restart"}
    assert "scripts/export.py" in reasons["export-report"]
    assert "requires_toolsets" in reasons["deploy"]
    assert "run commands" in reasons["restart"]


def test_the_lister_runs_with_nothing_but_the_standard_library(home):
    source = Path(skill_list.__file__).read_text()
    imports = {
        line.split()[1].split(".")[0]
        for line in source.splitlines()
        if line.startswith(("import ", "from "))
    }
    assert imports <= {"__future__", "json", "os", "sys", "pathlib"}


def test_an_agent_with_no_skills_lists_none(tmp_path):
    assert _listed(tmp_path) == []


@pytest.mark.parametrize(
    ("item", "reason"),
    [
        ({"folder": "x", "text": "---\nname: [\n---\nbody"}, "header"),
        ({"folder": "x", "text": "---\nname: x\nallowed-tools: [Bash]\n---\nbody"}, "tools"),
        ({"folder": "x", "text": "body", "files": ["tool.bin"]}, "files"),
        ({"folder": "x", "text": "body", "more_files": True}, "files"),
        ({"folder": "x", "text": "x" * 9000}, "longer"),
        ({"folder": "x", "text": "---\nname: x\n---\n   "}, "no instructions"),
        ({"folder": "x", "text": "```python\nimport os\n```"}, "run commands"),
        ({"folder": "!!!", "text": "body"}, "name"),
    ],
)
def test_a_skill_is_excluded_with_why(item, reason):
    kept, excluded = classify([item])
    assert kept == []
    assert reason in excluded[0]["reason"]


def test_a_plain_code_block_of_text_is_kept():
    kept, _ = classify([{"folder": "replies", "text": "Say:\n```\nThanks for asking!\n```"}])
    assert [k.name for k in kept] == ["replies"]


def test_two_skills_of_one_name_keep_the_first():
    kept, excluded = classify(
        [
            {"folder": "a", "text": "---\nname: tone\n---\nOne."},
            {"folder": "b", "text": "---\nname: tone\n---\nTwo."},
        ]
    )
    assert [k.instructions for k in kept] == ["One."]
    assert excluded == [{"name": "tone", "reason": "another skill has the same name"}]


def test_an_agency_skill_is_held_to_the_same_rule():
    assert checked_skill("refunds", {"instructions": " Be kind. "}).instructions == "Be kind."
    for name, body in [
        ("Refunds", {"instructions": "x"}),
        ("refunds", {"instructions": ""}),
        ("refunds", {"instructions": "```sh\nrm -rf /\n```"}),
        ("refunds", {"instructions": "x", "run": "y"}),
        ("refunds", {"instructions": "x" * 9000}),
    ]:
        with pytest.raises(InvalidSkill):
            checked_skill(name, body)


def test_reading_an_agents_skills_runs_the_lister_on_its_machine(tmp_path, home):
    from flotta.provision import read_agent_skills
    from flotta.store import FleetStore

    class Machine:
        def __init__(self) -> None:
            self.commands: list[str] = []

        def exec(self, endpoint: str, command: str, *, timeout_s: int = 300) -> ExecResult:
            self.commands.append(command)
            listed = json.dumps({"skills": _listed(home)})
            return ExecResult(exit_code=0, stdout=listed, stderr="")

    machine = Machine()
    with FleetStore(tmp_path / "fleet.db") as store:
        box = store.create_box("support")
        store.update_box_status(box.id, "running", endpoint="fly://flotta-support/m1")
        listed = read_agent_skills(box.id, store=store, backend=machine)
    assert len(listed) == 4
    # The script travels with the command, base64, and nothing is written.
    assert machine.commands[0].startswith("printf %s ")
    assert machine.commands[0].endswith("| base64 -d | /opt/hermes-venv/bin/python3 -")
    assert ">" not in machine.commands[0].replace("| base64", "")
