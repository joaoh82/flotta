"""A newer Hermes runs the way a box runs it (FLOTTA-320)."""

from __future__ import annotations

from pathlib import Path

import yaml

from flotta.box import hermes_compat
from flotta.box.hermes_compat import (
    AUTO_CONTINUE_FILE,
    LAUNCHER_FILE,
    RELAY_FILE,
    apply,
    settle,
)

ARGS = "--no-sandbox,--disable-dev-shm-usage,--disk-cache-dir=/var/cache/flotta-chromium"


def _hermes(tmp_path: Path, *files: str) -> Path:
    src = tmp_path / "hermes"
    for name in files:
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text("")
    return src


def _home(tmp_path: Path, config: dict | None = None) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    if config is not None:
        (home / "config.yaml").write_text(yaml.safe_dump(config))
    return home


def _read(home: Path) -> dict:
    return yaml.safe_load((home / "config.yaml").read_text())


def test_v1_conversations_stay_in_hermes_serve(tmp_path):
    """v1.0 relays every socket to a gateway no box runs: 4513, no conversation."""
    home = _home(tmp_path, {"model": {"default": "x"}})
    line = apply(home, src=_hermes(tmp_path, RELAY_FILE), env={})
    assert "dashboard.sessions: legacy" in line
    config = _read(home)
    assert config["dashboard"]["sessions"] == "legacy"
    assert config["model"] == {"default": "x"}


def test_a_fresh_v1_agent_gets_the_images_browser_flags(tmp_path):
    """A new agent never migrates AGENT_BROWSER_ARGS into config itself."""
    home = _home(tmp_path)
    apply(home, src=_hermes(tmp_path, LAUNCHER_FILE), env={"AGENT_BROWSER_ARGS": ARGS})
    assert _read(home)["browser"]["chromium_args"] == ARGS.split(",")


def test_an_older_hermes_config_is_not_touched(tmp_path):
    home = _home(tmp_path, {"model": {"default": "x"}})
    before = (home / "config.yaml").read_text()
    line = apply(home, src=_hermes(tmp_path), env={"AGENT_BROWSER_ARGS": ARGS})
    assert "nothing to do" in line
    assert (home / "config.yaml").read_text() == before


def test_a_value_somebody_set_is_left_alone():
    config = {"dashboard": {"sessions": "gateway"}, "browser": {"chromium_args": ["--x"]}}
    settled, notes = settle(config, relays=True, launcher=True, browser_args=ARGS)
    assert settled == config and notes == []


def test_an_empty_value_counts_as_unset():
    """Hermes writes its config back in full, unset keys included."""
    settled, notes = settle(
        {"dashboard": {"sessions": None}, "browser": {"chromium_args": []}},
        relays=True,
        launcher=True,
        browser_args=ARGS,
    )
    assert settled["dashboard"]["sessions"] == "legacy"
    assert settled["browser"]["chromium_args"][0] == "--no-sandbox"
    assert len(notes) == 2


def test_a_malformed_section_is_left_for_hermes_to_report():
    settled, notes = settle({"dashboard": "on"}, relays=True, launcher=False, browser_args=None)
    assert settled == {"dashboard": "on"} and notes == []


def test_it_never_stops_a_box_booting(tmp_path):
    home = _home(tmp_path)
    (home / "config.yaml").write_text("- not\n- a mapping\n")
    line = apply(home, src=_hermes(tmp_path, RELAY_FILE), env={})
    assert "left alone" in line


def test_the_entrypoint_runs_it_before_hermes_serve():
    entry = (Path(hermes_compat.__file__).parents[3] / "fly" / "box_entrypoint.sh").read_text()
    step = entry.index("-m flotta.box.hermes_compat")
    assert step < entry.index("hermes serve", step)


def test_an_interrupted_turn_is_not_run_again_by_itself(tmp_path):
    """FLOTTA-337: carrying on is a person's to ask for."""
    home = _home(tmp_path, {"desktop": {"ssh_path": "x"}})
    src = _hermes(tmp_path, AUTO_CONTINUE_FILE)
    assert "desktop.auto_continue.enabled: false" in apply(home, src=src, env={})
    assert _read(home)["desktop"] == {"ssh_path": "x", "auto_continue": {"enabled": False}}
    assert "already set" in apply(home, src=src, env={})


def test_running_it_again_is_left_on_where_somebody_turned_it_on():
    for config in ({"desktop": {"auto_continue": {"enabled": True}}}, {"desktop": "odd"}):
        settled, notes = settle(
            config, relays=False, launcher=False, browser_args=None, continues=True
        )
        assert settled == config and notes == []
