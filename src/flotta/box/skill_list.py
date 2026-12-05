"""List the agent's own skills, as text, for its embed (FLOTTA-289).

Runs on the box, shipped over `exec` the way `flotta.box.mcp_reload` is, with
the box's Python. It prints one JSON object: every `SKILL.md` under the agent's
own skills directory (`$HERMES_HOME/skills`), its text, and the other files in
its folder. It decides nothing: the control plane keeps only the skills that
are text alone (`flotta.embed.skills.classify`), because what a skill may do is
the control plane's to judge, not the box's.

Only the agent's own skills. The ones Flotta ships with the image
(`flotta.box.skills`) describe commands on the machine, which a visitor's turn
never has. Standard library only: it must run on any image.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HOME = Path(os.environ.get("HERMES_HOME") or "/data/hermes")
#: Hermes's own rules for what is not a skill (`agent/skill_utils.py`, v0.22.5).
EXCLUDED = {".git", ".venv", "venv", "node_modules", "site-packages", "__pycache__"}
SUPPORT = {"references", "templates", "assets", "scripts"}
#: Enough for any skill a person would write; a bigger one is cut and said to be.
MAX_TEXT = 64_000
MAX_SKILLS = 200
MAX_FILES = 50


def _skills(root: Path) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    if not root.is_dir():
        return found
    for path in sorted(root.rglob("SKILL.md")):
        parts = path.relative_to(root).parts
        if any(p in EXCLUDED for p in parts):
            continue
        # A SKILL.md inside another skill's support folder is part of it.
        if any(
            part in SUPPORT and (root.joinpath(*parts[:i]) / "SKILL.md").exists()
            for i, part in enumerate(parts[:-1])
            if i > 0
        ):
            continue
        folder = path.parent
        others = sorted(
            str(p.relative_to(folder))
            for p in folder.rglob("*")
            if p.is_file() and p != path and not any(x in EXCLUDED for x in p.parts)
        )
        raw = path.read_bytes()
        found.append(
            {
                "folder": folder.name,
                "text": raw[:MAX_TEXT].decode("utf-8", errors="replace"),
                "cut": len(raw) > MAX_TEXT,
                "files": others[:MAX_FILES],
                "more_files": len(others) > MAX_FILES,
            }
        )
        if len(found) >= MAX_SKILLS:
            break
    return found


def main() -> int:
    json.dump({"skills": _skills(HOME / "skills")}, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
