"""`flotta-share` and the reply guard, on the box (FLOTTA-316)."""

from __future__ import annotations

import io
import subprocess
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from flotta import artifacts
from flotta.auth import SCOPE_BOX_PEER, box_subject, mint
from flotta.box import path_guard, share
from flotta.box.git_credential import BOX_TOKEN_ENV, CONTROL_URL_ENV
from flotta.box.pulls import PrError

TOKEN = mint(
    subject=box_subject("b-1"),
    scopes={SCOPE_BOX_PEER},
    key="k" * 32,
    org="o",
    client="c",
    box="b-1",
)
ENV = {CONTROL_URL_ENV: "https://control.example", BOX_TOKEN_ENV: TOKEN}
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 8


class Plane:
    """The control plane's end of an upload."""

    def __init__(self):
        self.calls = []

    def __call__(self, url, body, size, *, token, timeout):
        data = body.read()
        assert len(data) == size
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        self.calls.append((urlsplit(url).path, query, data))
        return {
            "artifact": {
                "id": "art-1",
                "url": "https://app.example/artifacts/art-1",
                "title": query.get("title") or query["name"],
                "name": query["name"],
                "kind": "html" if query.get("bundle") else "image",
                "status": "waiting" if query.get("approve") else "shared",
            },
            "new": True,
        }


def _run(*argv, env=None, send=None):
    out, err = io.StringIO(), io.StringIO()
    code = share.main(
        list(argv), stdout=out, stderr=err, env=ENV if env is None else env, send=send or Plane()
    )
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def site(tmp_path):
    folder = tmp_path / "preview-tema"
    (folder / "css").mkdir(parents=True)
    (folder / "index.html").write_text(
        '<link href="css/site.css" rel="stylesheet"><img src="logo.png"><a href="/buy">buy</a>'
    )
    (folder / "css" / "site.css").write_text("body{background:url('../bg.png')}")
    for picture in ("logo.png", "bg.png", "unused.png"):
        (folder / picture).write_bytes(PNG)
    (folder / ".env").write_text("SECRET=1")
    return folder


def test_the_limits_are_the_control_planes():
    assert share.MAX_FILE_BYTES == artifacts.MAX_FILE_BYTES
    assert share.MAX_BUNDLE_BYTES == artifacts.MAX_BUNDLE_BYTES
    assert share.MAX_FILES == artifacts.MAX_FILES


def test_a_file_is_published_and_the_agent_told_what_to_reply_with(site):
    plane = Plane()
    code, out, _ = _run(
        str(site / "logo.png"), "--title", "The logo", "--approve",
        env={**ENV, "HERMES_SESSION_ID": "s-1"}, send=plane,
    )  # fmt: skip
    assert code == 0
    ((path, query, data),) = plane.calls
    assert path == "/api/boxes/b-1/artifacts" and data == PNG
    assert query == {"name": "logo.png", "title": "The logo", "approve": "1", "session": "s-1"}
    assert "https://app.example/artifacts/art-1" in out.splitlines()
    assert "end your turn" in out and str(site) not in out


def test_a_folder_goes_whole_without_what_is_hidden_or_linked(site):
    (site / "node_modules").mkdir()
    (site / "node_modules" / "x.js").write_text("1")
    (site / "passwd").symlink_to("/etc/passwd")
    plane = Plane()
    assert _run(str(site), send=plane)[0] == 0
    ((_, query, data),) = plane.calls
    assert query["bundle"] == "1" and query["name"] == "preview-tema"
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
    assert names == {"index.html", "css/site.css", "logo.png", "bg.png", "unused.png"}
    # What the box packs is what the control plane reads.
    assert artifacts.read_bundle(io.BytesIO(data), "preview-tema").entry == "index.html"


def test_a_page_alone_brings_what_it_loads_and_nothing_else(site):
    (site.parent / "outside.png").write_bytes(PNG)
    (site / "index.html").write_text(
        (site / "index.html").read_text() + '<img src="../outside.png"><img src=".env">'
    )
    files = share.package(site / "index.html").files
    assert set(files) == {"index.html", "css/site.css", "logo.png", "bg.png"}
    (site / "index.html").rename(site / "home.html")
    renamed = share.package(site / "home.html")
    assert {"index.html", "home.html"} < set(renamed.files) and renamed.name == "home.html"


def test_what_a_preview_will_not_load_is_said(site):
    (site / "index.html").write_text(
        '<script src="https://cdn.example/x.js"></script><img src="/img/a.png"><a href="/ok">x</a>'
    )
    _, out, _ = _run(str(site))
    assert "Warning: the page loads https://cdn.example/x.js" in out
    assert "/img/a.png by an address from the site's root" in out and "/ok" not in out


def test_what_cannot_be_published_says_why_and_never_to_fall_back(site, monkeypatch):
    monkeypatch.setattr(share, "MAX_FILE_BYTES", 4)
    for path, said in (
        (site / "logo.png", "may be at most"),
        (site / "gone.png", "there is no"),
        (site / "css", "no index.html"),
    ):
        code, out, err = _run(str(path))
        assert code == 2 and not out and said in err and "Never give a person a path" in err


def test_a_refusal_reaches_the_agent_and_the_token_does_not(site):
    def refuse(*args, **kwargs):
        raise PrError("it was refused (413): a file is at most 25 MB")

    code, _, err = _run(str(site / "logo.png"), send=refuse)
    assert code == 2 and "a file is at most 25 MB" in err and TOKEN not in err


def test_usage():
    for argv in ([], ["a", "b"], ["--nope", "a"], ["a", "--title"]):
        assert _run(*argv)[0] == 2


# -- the guard -------------------------------------------------------------------


@pytest.fixture
def guard(site, tmp_path):
    """`rewrite` with publishing recorded, and the agent's memory elsewhere."""
    published = []

    def publish(path, session, timeout):
        published.append(Path(path).name)
        name = Path(path).name
        return {"name": name, "url": f"https://app.example/artifacts/art-{name}"}

    def run(text, **kwargs):
        env = {"HERMES_HOME": str(tmp_path / "hermes")}
        return path_guard.rewrite(text, session="s", env=env, **{"publish": publish, **kwargs})

    run.published = published
    return run


def test_the_reply_that_started_this(guard, site):
    """The agent's own words on 2026-12-14, near enough."""
    said = (
        f"A prévia está pronta. Abra `{site}/logo.png` para ver a imagem, "
        f"ou {site}/index.html no navegador."
    )
    new = guard(said)
    assert str(site) not in new and "/preview-tema" not in new
    assert new.startswith(
        "A prévia está pronta. Abra `logo.png` para ver a imagem, ou index.html no navegador."
    )
    assert new.splitlines()[-3::2] == [
        "https://app.example/artifacts/art-logo.png",
        "https://app.example/artifacts/art-index.html",
    ]


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        ("[The logo]({site}/logo.png)", "[The logo](https://app.example/artifacts/art-logo.png)"),
        ("Here (see {site}/logo.png).", "Here (see logo.png)."),
        ("It is in ({site}/logo.png).", "It is in (logo.png)."),
        ("file://{site}/logo.png", "logo.png"),
        ("Open:\n```\n{site}/logo.png\n```", "Open:\n```\nlogo.png\n```"),
        ("The folder {site} has it", "The folder preview-tema has it"),
    ],
)  # fmt: skip
def test_the_ways_a_path_is_written(guard, site, said, shown):
    assert guard(said.format(site=site)).startswith(shown)


def test_once_however_often_it_is_named(guard, site):
    new = guard(f"{site}/logo.png and again `{site}/logo.png`")
    assert guard.published == ["logo.png"] and new.count("https://") == 1


def test_what_is_left_as_it_was_written(guard, site, tmp_path):
    (site / "app.py").write_text("1")
    memory = tmp_path / "hermes"
    memory.mkdir()
    (memory / "note.png").write_bytes(PNG)
    (site / ".hidden.png").write_bytes(PNG)
    (site / "secret.png").symlink_to(memory / "note.png")
    for said in (
        "Nothing here.",
        f"I changed {site}/app.py",
        f"{site}/nope.png",
        f"{memory}/note.png",
        f"{site}/.hidden.png",
        f"{site}/secret.png",
        "https://example.com/workspace/logo.png",
        f"```\nconvert {site}/logo.png out.png\n```",
    ):
        assert guard(said) is None, said
    assert guard.published == []


def test_a_page_git_tracks_is_the_projects_source(guard, site):
    git = ["git", "-C", str(site), "-c", "user.name=x", "-c", "user.email=x@x.example"]
    subprocess.run([*git, "init", "-q"], check=True)
    assert guard(f"{site}/index.html") is not None, "untracked: something it made to show"
    subprocess.run([*git, "add", "index.html"], check=True)
    assert guard(f"I edited {site}/index.html") is None


def test_one_that_cannot_be_published_keeps_its_path_and_the_reply(guard, site):
    def refuse(path, session, timeout):
        raise PrError("no room")

    assert guard(f"{site}/logo.png", publish=refuse) is None


def test_it_stops_inside_hermes_own_limit(guard, site):
    ticks = iter([0.0, 1.0, 19.5, 19.6, 19.7])
    new = guard(f"{site}/logo.png {site}/bg.png {site}/unused.png", clock=lambda: next(ticks))
    assert guard.published == ["logo.png"] and f"{site}/bg.png" in new
    assert path_guard.BUDGET_S < 30


def test_a_folder_and_its_index_are_one_thing_to_look_at(guard, site):
    said = guard(f"A pasta `{site}` tem tudo: abra `{site}/index.html`.")
    assert said.count("/artifacts/") == 1
    assert f"`{site.name}`" in said and "`index.html`" in said and str(site) not in said


def test_the_agent_is_told_once_until_the_conversation_forgets():
    """On staging a real model named its paths mid-turn, then asked with a tool."""
    told = path_guard.before_turn(session_id="s", user_message="oi", conversation_history=[])
    assert told == {"context": path_guard.TOLD}
    assert "flotta-share" in path_guard.TOLD and "--approve" in path_guard.TOLD
    kept = {"role": "user", "content": "oi", "api_content": f"oi\n\n{path_guard.TOLD}"}
    assert path_guard.before_turn(conversation_history=[kept, {"role": "assistant"}]) is None
    parts = [{"type": "text", "text": "oi"}, {"type": "text", "text": path_guard.TOLD}]
    assert path_guard.before_turn(conversation_history=[{"content": parts}]) is None
    assert path_guard.before_turn(conversation_history=[{"content": "a summary"}]) is not None
    assert path_guard.before_turn(conversation_history=["not a message"]) is not None


def test_both_hooks_are_registered():
    hooks = {}
    path_guard.register(type("Ctx", (), {"register_hook": lambda _, n, f: hooks.update({n: f})})())
    assert hooks == {
        "pre_llm_call": path_guard.before_turn,
        "transform_llm_output": path_guard.on_reply,
    }


def test_the_hook_never_raises(monkeypatch):
    monkeypatch.setattr(path_guard, "rewrite", lambda *a, **k: 1 / 0)
    assert path_guard.on_reply(response_text="x", session_id="s", model="m", turn_id="t") is None


def test_boot_turns_it_on_and_leaves_a_choice_alone(tmp_path):
    config = tmp_path / "config.yaml"
    assert "turned on" in path_guard.apply(tmp_path)
    assert yaml.safe_load(config.read_text())["plugins"]["enabled"] == ["flotta-previews"]
    assert "nothing to change" in path_guard.apply(tmp_path)
    for plugins in ({"disabled": ["flotta-previews"]}, "odd", {"enabled": "odd"}):
        config.write_text(yaml.safe_dump({"plugins": plugins}))
        path_guard.apply(tmp_path)
        assert yaml.safe_load(config.read_text()) == {"plugins": plugins}
    config.write_text(yaml.safe_dump({"plugins": {"enabled": ["mine"]}, "model": "m"}))
    path_guard.apply(tmp_path)
    assert yaml.safe_load(config.read_text()) == {
        "plugins": {"enabled": ["mine", "flotta-previews"]},
        "model": "m",
    }


def test_hermes_finds_it_and_the_image_turns_it_on():
    """The entry point's name is what `plugins.enabled` names: one without the
    other is a guard that is never loaded, and nothing would say so."""
    from importlib.metadata import entry_points

    (found,) = [
        e for e in entry_points(group="hermes_agent.plugins") if e.name == path_guard.PLUGIN
    ]
    assert found.load() is path_guard
    root = Path(__file__).resolve().parents[3]
    assert "-m flotta.box.path_guard" in (root / "fly" / "box_entrypoint.sh").read_text()


@pytest.mark.parametrize(
    ("status", "word"),
    [("approved", "approved"), ("changes_requested", "nothing in it has changed")],
)
def test_one_already_answered_says_nobody_is_asked_again(status, word):
    found = share.Package(name="a.png", files={"a.png": Path("a.png")}, bundle=False, size=1)
    artifact = {"title": "A", "kind": "image", "url": "http://app/artifacts/x", "status": status}
    said = share.told(found, {"artifact": artifact, "new": False})
    assert word in said and "nobody is asked again" in said
    assert "nobody" not in share.told(found, {"artifact": artifact, "new": True})
