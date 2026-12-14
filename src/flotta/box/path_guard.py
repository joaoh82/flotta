"""A reply that names a file on the box, with the file published instead (FLOTTA-316).

## The gap

The skill tells an agent never to send a person a path on its box. An agent
forgets. On 2026-12-14 one told a client to open
`/workspace/…/preview-tema/previa-tema.png`.

## Publishing it, not telling the agent off

The other choice was a note telling the agent to use `flotta-share`: another
turn, paid for, while the person reads a path they cannot open. Publishing is
what the agent meant, and the person sees the thing at once.

## Here, not in the door or the control plane

Only the box can say whether the path is a file. And Hermes runs this before it
stores the reply (`transform_llm_output`, v0.22), so what the conversation keeps
is what the person read, whichever way they read it. The door would be changing
a frame it only relays, and the history would still hold the path.

Only a turn's last message passes here. One said before a tool call has already
been shown, and an agent asking for approval says the paths there and then asks
(seen on staging, 2026-12-14, the first time a real model was asked). Nothing in
Hermes can change that message, so `before_turn` tells the agent first.

It is a Hermes plugin: this module's `register`, found through flotta's entry
point and turned on at boot by `apply`, which adds it to `plugins.enabled`. An
agency's own image (M17) has no Hermes, so nothing does this there.

## What it publishes

Only what is made to be looked at: pictures, pages, PDFs, office documents. A
path to source code in an engineer's reply is about the code, and is left as it
was written; so is a page git tracks, for the same reason. Never a hidden file,
and never anything in the agent's own memory (`$HERMES_HOME`).

Each is published once, the path becomes the file's name, and its address goes
at the end. A path alone in a code block is one to open; any other line of a
code block is a command, and is never touched. What cannot be published stays as
it was: a reply is never lost, or held for longer than `BUDGET_S`, because of this.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from flotta.box.pulls import PrError
from flotta.box.share import package, share

_log = logging.getLogger(__name__)

#: Flotta's entry point in `hermes_agent.plugins`, which `plugins.enabled` names.
PLUGIN = "flotta-previews"

#: Hermes gives a hook 30 seconds, then shows the reply without it and skips it
#: for a minute. All the uploads of one reply fit inside this.
BUDGET_S = 20.0
#: Files published for one reply.
MAX_SHARED = 5

_PAGES = frozenset({".html", ".htm"})
SHOWN = _PAGES | {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".pdf",
    ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".csv",
}  # fmt: skip

_FENCE = re.compile(r"^\s*(```|~~~)")
#: A path in backticks, as the address of a link, or bare in a sentence.
_PATHS = re.compile(
    r"`(?P<code>(?:file://)?(?:~/|/)[^`\n]+)`"
    r"|\]\((?P<link>(?:file://)?(?:~/|/)[^)\n]+)\)"
    r"|(?<![\w/:.~\-\]`(])(?P<bare>(?:file://)?(?:~/|/)[^\s`\"'<>()\[\]{}*|]+)"
    r"|(?<=\()(?P<paren>(?:file://)?(?:~/|/)[^\s`\"'<>()\[\]{}*|]+)(?=[\s).,;:])"
)

#: What the agent is told with a person's message. The skill says the rest; a
#: model that was never told why to open it did not.
TOLD = (
    "[From Flotta, not from the person: nobody you talk to can open a file on this box. To show "
    "someone a picture, page or document you made, publish it with the `flotta-share` command "
    "and send the address it prints, never a path. When they must approve it first, add "
    "`--approve` and end your turn; do not ask with another tool. The `flotta-previews` skill "
    "has the details.]"
)

Publish = Callable[[Path, str | None, float], dict[str, Any]]


def _publish(path: Path, session: str | None, timeout: float) -> dict[str, Any]:
    return share(package(path), session=session, env=dict(os.environ), timeout=timeout)["artifact"]


def _tracked(path: Path) -> bool:
    """Whether git has this file: then it is the project's source, not a preview."""
    try:
        answer = subprocess.run(
            ["git", "-C", str(path.parent), "ls-files", "--error-unmatch", path.name],
            capture_output=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return answer.returncode == 0


def shown_file(said: str, env: dict[str, str]) -> Path | None:
    """The file `said` names, if it is one to publish."""
    try:
        path = Path(said.removeprefix("file://").strip()).expanduser()
        if any(part.startswith(".") for part in path.parts):
            return None
        resolved = path.resolve()
        memory = Path(env.get("HERMES_HOME") or "/data/hermes").resolve()
        if resolved.is_relative_to(memory) or any(p.startswith(".") for p in resolved.parts):
            return None
        if resolved.is_dir():
            page = resolved / "index.html"
            return path if page.is_file() and not _tracked(page) else None
        if resolved.suffix.lower() not in SHOWN or not resolved.is_file():
            return None
        if resolved.suffix.lower() in _PAGES and _tracked(resolved):
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return path


def rewrite(
    text: str,
    *,
    session: str | None,
    env: dict[str, str],
    publish: Publish = _publish,
    clock: Callable[[], float] = time.monotonic,
) -> str | None:
    """`text` with its paths published, or None when there is nothing to change."""
    deadline = clock() + BUDGET_S
    shared: dict[Path, dict[str, Any] | None] = {}

    def artifact_for(said: str) -> dict[str, Any] | None:
        path = shown_file(said, env)
        if path is None:
            return None
        # A page's folder and its `index.html` are the same thing to look at.
        key = path.resolve()
        key = key / "index.html" if key.is_dir() else key
        if key not in shared:
            left = deadline - clock()
            if left <= 1 or len(shared) >= MAX_SHARED:
                return None
            try:
                shared[key] = publish(path, session, left)
            except (PrError, OSError) as exc:
                _log.warning("a path in a reply was not published: %s", exc)
                shared[key] = None
        return shared[key]

    def replaced(match: re.Match[str]) -> str:
        whole = match.group(0)
        said = next(g for g in match.groups() if g)
        # A sentence's own punctuation is not the path's.
        tail = ""
        if match.group("code") is None and match.group("link") is None:
            said, tail = (said.rstrip(".,;:!?"), said[len(said.rstrip(".,;:!?")) :])
        artifact = artifact_for(said)
        if artifact is None:
            return whole
        if match.group("link") is not None:
            return f"]({artifact['url']})"
        name = Path(said).name
        return f"`{name}`" if match.group("code") is not None else name + tail

    lines, fenced = [], False
    for line in text.split("\n"):
        if _FENCE.match(line):
            fenced = not fenced
        elif fenced:
            artifact = artifact_for(line.strip()) if line.strip()[:1] in ("/", "~", "f") else None
            if artifact is not None:
                line = Path(line.strip()).name
        else:
            line = _PATHS.sub(replaced, line)
        lines.append(line)
    new = "\n".join(lines)
    if new == text:
        return None
    links = [a["url"] for a in shared.values() if a is not None and a["url"] not in new]
    return "\n\n".join([new.rstrip(), *links]) if links else new


def on_reply(response_text: str = "", session_id: str = "", **_: Any) -> str | None:
    """Hermes's `transform_llm_output`: the reply to show and keep, or None for as it is."""
    try:
        return rewrite(response_text, session=session_id or None, env=dict(os.environ))
    except Exception as exc:  # noqa: BLE001 - the reply matters more than its paths
        _log.warning("a reply's paths were left as they were: %s", type(exc).__name__)
        return None


def before_turn(conversation_history: Any = None, **_: Any) -> dict[str, str] | None:
    """Hermes's `pre_llm_call`: `TOLD`, unless the conversation already holds it.

    Hermes sends it with the person's message, keeps it in `api_content` beside
    the row, and shows it to nobody. Once is enough until a compaction drops it.
    """
    try:
        for message in conversation_history or []:
            if TOLD in str(message.get("api_content") or message.get("content") or ""):
                return None
    except Exception as exc:  # noqa: BLE001 - told twice is better than a failed turn
        _log.warning("could not read the conversation: %s", type(exc).__name__)
    return {"context": TOLD}


def register(ctx: Any) -> None:
    """Hermes calls this when it loads the plugin."""
    ctx.register_hook("pre_llm_call", before_turn)
    ctx.register_hook("transform_llm_output", on_reply)


# -- turning it on, at boot ------------------------------------------------------


def settle_enabled(config: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    """The config with `PLUGIN` in `plugins.enabled`, and whether it changed.

    Somebody who listed it under `plugins.disabled` turned it off, and it stays
    off; a block that isn't shaped as Hermes expects is left as found.
    """
    config = dict(config or {})
    plugins = config.get("plugins")
    plugins = {} if plugins is None else plugins
    if not isinstance(plugins, dict):
        return config, False
    enabled, disabled = plugins.get("enabled"), plugins.get("disabled")
    enabled = [] if enabled is None else enabled
    if not isinstance(enabled, list) or PLUGIN in enabled:
        return config, False
    if isinstance(disabled, list) and PLUGIN in disabled:
        return config, False
    config["plugins"] = {**plugins, "enabled": [*enabled, PLUGIN]}
    return config, True


def apply(home: Path) -> str:
    """Turn it on in `<home>/config.yaml`. Never raises: a box must boot."""
    import yaml

    from flotta.box import config_file

    path = home / "config.yaml"
    with config_file.locked(home):
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, yaml.YAMLError) as exc:
            return f"previews left alone: could not read {path}: {exc}"
        if loaded is not None and not isinstance(loaded, dict):
            return f"previews left alone: {path} is not a mapping"
        settled, changed = settle_enabled(loaded)
        if not changed:
            return "previews: nothing to change"
        try:
            config_file.save(path, settled)
        except OSError as exc:
            return f"previews left alone: could not write {path}: {exc}"
    return f"previews: {PLUGIN} turned on in {path}"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    home = Path(args[0]) if args else Path("/data/hermes")
    print(f"[flotta-box] {apply(home)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
