"""What a newer Hermes needs to run the way Flotta runs it (FLOTTA-320).

Runs on the box, from `box_entrypoint.sh`, before `hermes serve` starts.

Every Hermes after v0.22.5 failed to become an agent, and two of the reasons
were not in the image build. Both were found by booting Hermes v1.0.5 and
running the upgrade self-check against it:

## Conversations run in `hermes serve`

From v1.0, `hermes serve` hands every `/api/ws` socket to a separate gateway
process, `dashboard.sessions: gateway`, its default. A box runs no such process,
so every socket closed with 4513 ("gateway unavailable"). The door, the web
app's conversations and the upgrade self-check all speak through that socket,
so a v1 agent could be reached by nothing. `legacy` keeps the dispatcher in
`hermes serve`, which is how every agent has always run.

## The browser's flags are config now

From v0.23, agent-browser left Hermes and its launcher reads `browser.*` keys
instead of `AGENT_BROWSER_*` variables. Hermes moves the variables into the
config once, when it migrates an older agent's config. An agent created on a
newer Hermes never migrates, so the image's `AGENT_BROWSER_ARGS` (no sandbox as
root, and Chromium's cache off the 1 GB volume) would reach nothing. It is
copied into `browser.chromium_args` when nothing is there.

## Interrupted work waits for a person

When a machine stops in the middle of a turn, Hermes runs that turn again by
itself for whoever opens the conversation within 15 minutes
(`desktop.auto_continue`, on by default). It could repeat what was done, and
spend, with nobody having asked. A page says the agent stopped and offers to
carry on instead (FLOTTA-337), so it is off unless somebody set it.

## Only where this Hermes has the key

Each key is written only when the Hermes in the image is one that reads it,
told by the file that reads it being in `$HERMES_SRC`. An older Hermes's
config is not touched, and a value somebody set is left alone: a key is set
only when it is absent or empty.

Never raises: a box that cannot write this must still boot.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

#: Where the image keeps the Hermes source it runs (`fly/Dockerfile`).
HERMES_SRC_ENV = "HERMES_SRC"
DEFAULT_HERMES_SRC = "/opt/hermes"

#: The file of a Hermes whose `hermes serve` relays sockets to a gateway.
RELAY_FILE = "hermes_cli/web_server_session_relay.py"
#: The file of a Hermes whose browser launcher reads `browser.chromium_args`.
LAUNCHER_FILE = "browser/launcher.py"

#: The file of a Hermes that runs an interrupted turn again by itself.
AUTO_CONTINUE_FILE = "tui_gateway/session_auto_continue.py"

SESSIONS_LEGACY = "legacy"
BROWSER_ARGS_ENV = "AGENT_BROWSER_ARGS"


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def settle(
    config: dict[str, Any] | None,
    *,
    relays: bool,
    launcher: bool,
    browser_args: str | None,
    continues: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """The config with what this Hermes needs, and a note for each change.

    Pure, so it is tested against dictionaries. A section that is there and is
    not a mapping is left alone: it is malformed, and Hermes says so better.
    """
    config = dict(config or {})
    notes: list[str] = []
    if relays:
        section = config.get("dashboard")
        if section is None:
            section = {}
        if isinstance(section, dict) and _empty(section.get("sessions")):
            config["dashboard"] = {**section, "sessions": SESSIONS_LEGACY}
            notes.append("dashboard.sessions: legacy")
    if launcher and browser_args:
        wanted = [arg.strip() for arg in browser_args.replace("\n", ",").split(",") if arg.strip()]
        section = config.get("browser")
        if section is None:
            section = {}
        if wanted and isinstance(section, dict) and _empty(section.get("chromium_args")):
            config["browser"] = {**section, "chromium_args": wanted}
            notes.append(f"browser.chromium_args: {wanted}")
    if continues:
        section = config.get("desktop")
        section = {} if section is None else section
        auto = section.get("auto_continue") if isinstance(section, dict) else section
        auto = {} if auto is None else auto
        if isinstance(section, dict) and isinstance(auto, dict) and _empty(auto.get("enabled")):
            config["desktop"] = {**section, "auto_continue": {**auto, "enabled": False}}
            notes.append("desktop.auto_continue.enabled: false")
    return config, notes


def apply(home: Path, *, src: Path | None = None, env: dict[str, str] | None = None) -> str:
    """Write what this Hermes needs into `<home>/config.yaml`. One log line back."""
    from flotta.box import config_file

    try:
        with config_file.locked(home):
            return _apply(home, src=src, env=env)
    except Exception as exc:  # noqa: BLE001 - the box must still boot
        return f"hermes compat left alone: {type(exc).__name__}: {exc}"


def _apply(home: Path, *, src: Path | None, env: dict[str, str] | None) -> str:
    import yaml

    from flotta.box import config_file

    environ = os.environ if env is None else env
    source = src or Path(environ.get(HERMES_SRC_ENV) or DEFAULT_HERMES_SRC)
    relays = (source / RELAY_FILE).is_file()
    launcher = (source / LAUNCHER_FILE).is_file()
    continues = (source / AUTO_CONTINUE_FILE).is_file()
    if not relays and not launcher and not continues:
        return "hermes compat: nothing to do for this Hermes"

    path = home / "config.yaml"
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, yaml.YAMLError) as exc:
        return f"hermes compat left alone: could not read {path}: {exc}"
    if loaded is not None and not isinstance(loaded, dict):
        return f"hermes compat left alone: {path} is not a mapping"

    settled, notes = settle(
        loaded,
        relays=relays,
        launcher=launcher,
        browser_args=environ.get(BROWSER_ARGS_ENV),
        continues=continues,
    )
    if not notes:
        return "hermes compat: already set"
    try:
        config_file.save(path, settled)
    except OSError as exc:
        return f"hermes compat left alone: could not write {path}: {exc}"
    return f"hermes compat: {'; '.join(notes)} in {path}"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    home = Path(args[0]) if args else Path("/data/hermes")
    print(f"[flotta-box] {apply(home)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
