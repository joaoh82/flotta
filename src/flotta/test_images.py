"""Building the box image: what is run, and what is destroyed afterwards.

Hermetic — `flyctl` is injected and never called. What is worth pinning is the
*shape* of the command and the safety of the cleanup, because the live version
of this costs a build and destroys machines.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from flotta.images import BuildError, build_box_image, build_context


def _ok(stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["flyctl"], 0, stdout, "")


class Fly:
    """A flyctl that records what it was asked and can be told to fail."""

    def __init__(self, *, before=(), after=None, deploy_fails=False, released="registry/x:new"):
        self.calls: list[list[str]] = []
        self.before = list(before)
        self.after = list(after if after is not None else [*before, "m-new"])
        self.deploy_fails = deploy_fails
        self.released = released
        self.deployed = False
        self.destroyed: list[str] = []
        #: The generated fly.toml, read while it exists — it is a temp file and
        #: is gone by the time the test looks.
        self.config: str | None = None

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if "deploy" in cmd:
            self.config = Path(cmd[cmd.index("--config") + 1]).read_text()
            if self.deploy_fails:
                return subprocess.CompletedProcess(
                    cmd, 1, "", "Warning: metrics\nError: build failed: no space left\n"
                )
            # What flyctl v0.4.94 does when a machine has a mount the config
            # lacks: it asks, even with `--yes`, and with no terminal the
            # question is this error — after the remote build (FLOTTA-324).
            if any(_machine(m).get("config", {}).get("mounts") for m in self.before):
                return subprocess.CompletedProcess(
                    cmd, 1, "", "Error: yes flag must be specified when not running interactively\n"
                )
            self.deployed = True
            return _ok()
        if cmd[1:3] == ["machines", "list"]:
            ids = self.after if self.deployed else self.before
            return _ok(json.dumps([_machine(i) for i in ids]))
        if cmd[1:3] == ["machine", "destroy"]:
            self.destroyed.append(cmd[3])
            self.after = [i for i in self.after if _machine(i)["id"] != cmd[3]]
            return _ok()
        if cmd[1] == "releases":
            return _ok(json.dumps([{"Status": "complete", "ImageRef": self.released}]))
        return _ok("[]")


def _machine(entry) -> dict:
    """A machine as `flyctl machines list --json` gives it, from an id or a dict."""
    return entry if isinstance(entry, dict) else {"id": entry}


def _mounted(machine_id: str, *, box: str | None = None) -> dict:
    """A machine with a volume, shaped like the one FLOTTA-324 found on staging."""
    env = {"FLOTTA_BOX_ID": box} if box else {}
    return {
        "id": machine_id,
        "name": "still-night-1485",
        "config": {
            "env": env,
            "mounts": [{"volume": "vol_vde961d59j0d1p34", "name": "flotta_data", "path": "/data"}],
            "metadata": {"fly_platform_version": "v2", "fly_process_group": "app"},
        },
    }


def _build(fly, **kwargs):
    return build_box_image("v2026.9.8", app="build-app", runner=fly, **kwargs)


def test_a_build_releases_an_image(monkeypatch):
    fly = Fly()
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")
    assert _build(fly) == "registry/x:new"


def test_the_ref_reaches_the_builder_as_a_build_arg(monkeypatch):
    """`HERMES_REF` is an *input* now, not a constant somebody edits and
    commits. If it stopped travelling, every build would silently produce the
    Dockerfile's default and the app's version picker would decide nothing."""
    fly = Fly()
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")
    _build(fly)

    assert 'HERMES_REF = "v2026.9.8"' in fly.config, (
        f"the ref did not reach the builder; the config was:\n{fly.config}"
    )

    deploy = next(c for c in fly.calls if "deploy" in c)
    assert "--remote-only" in deploy, "the control plane has no Docker daemon"
    assert "--ha=false" in deploy and "--yes" in deploy


def test_the_build_config_describes_no_box(monkeypatch):
    """The config is not `fly/fly.toml`, deliberately.

    That one describes a box — a mount, an environment, a service — and each is
    a way the machine this deploy creates could fail to start, on a deploy
    whose only purpose is to put an image in the release history. No mount also
    means no volume created and none left behind.
    """
    fly = Fly()
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")
    _build(fly)

    assert "[mounts]" not in fly.config
    assert "[[services]]" not in fly.config
    assert "[build]" in fly.config


def test_only_machines_this_build_created_are_destroyed(monkeypatch):
    """The safety property. Against an app that hosts a box, destroying "the
    machine" destroys the agent — so anything present beforehand is left."""
    fly = Fly(before=["m-theirs"], after=["m-theirs", "m-ours"])
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")
    _build(fly)

    assert fly.destroyed == ["m-ours"]


def test_a_build_that_creates_nothing_destroys_nothing(monkeypatch):
    fly = Fly(before=["m-theirs"], after=["m-theirs"])
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")
    _build(fly)

    assert fly.destroyed == []


def test_a_mounted_machine_is_refused_before_anything_is_built(monkeypatch):
    """FLOTTA-324. The build config has no `[mounts]`, so a machine with a
    volume in the app makes flyctl ask to detach it — after the remote build
    has run and been paid for — and with no terminal that is always an error.
    The refusal has to come first: no deploy, no destroy, and a way out."""
    fly = Fly(before=[_mounted("853474b42d0748")])
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")

    with pytest.raises(BuildError) as raised:
        _build(fly)

    message = str(raised.value)
    assert "853474b42d0748" in message and "vol_vde961d59j0d1p34" in message
    assert "Nothing was built" in message
    # Not an agent, so the way out is to destroy it, spelled out.
    assert "flyctl machine destroy 853474b42d0748 --app build-app --force" in message
    assert not any("deploy" in c for c in fly.calls), "deployed into a build that could only fail"
    assert fly.destroyed == []


def test_a_mounted_agent_is_named_and_never_offered_for_destruction(monkeypatch):
    """On an app that hosts an agent, a matching `[mounts]` would re-image the
    agent outside the upgrade path, and the destroy line would delete it. Name
    it instead, and point at a build app with no agents."""
    fly = Fly(before=["m-plain", _mounted("m-box", box="box_123")])
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")

    with pytest.raises(BuildError) as raised:
        _build(fly)

    message = str(raised.value)
    assert "the agent box_123" in message
    assert "machine destroy" not in message
    assert "app with no agents" in message
    assert not any("deploy" in c for c in fly.calls)


def test_a_machine_without_a_volume_does_not_stop_a_build(monkeypatch):
    """Only a mount makes the deploy unanswerable. A plain machine left by an
    earlier build is replaced by the deploy, as it always was."""
    fly = Fly(before=[{"id": "m-plain", "config": {"mounts": []}}])
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")

    assert _build(fly) == "registry/x:new"


def test_a_failed_deploy_raises_with_flyctls_own_reason(monkeypatch):
    """And destroys nothing: a build that did not happen has nothing to tidy,
    and no agent has been touched."""
    fly = Fly(deploy_fails=True)
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")

    with pytest.raises(BuildError, match="no space left"):
        _build(fly)
    assert fly.destroyed == []


def test_a_deploy_that_leaves_no_release_is_a_failure(monkeypatch):
    """ "It said success" is not evidence. `create` already refuses an app with
    no completed release; a build that produced none is the same lie earlier."""
    fly = Fly(released="")
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")

    with pytest.raises(BuildError, match="no completed release"):
        _build(fly)


def test_an_empty_ref_is_refused_before_anything_runs():
    fly = Fly()
    with pytest.raises(BuildError, match="needs a Hermes ref"):
        build_box_image("   ", app="build-app", runner=fly)
    assert fly.calls == []


def test_a_context_missing_the_package_is_refused(tmp_path):
    """The silent failure this prevents: `flyctl deploy` against a context with
    no `src/` builds *successfully*, and the first thing to notice is a box
    that will not boot."""
    with pytest.raises(BuildError, match="missing"):
        build_context(tmp_path)


def test_this_checkout_is_a_valid_build_context():
    """Guard the guard — a check that can only fail proves nothing."""
    assert (build_context() / "fly" / "Dockerfile").is_file()


def test_a_failed_listing_before_the_deploy_builds_nothing(monkeypatch):
    """The bug both reviewers caught, in the function whose job is preventing it.

    `_machine_ids` returned an empty set on a failed listing, so `before` was
    empty and every machine afterwards looked new — including the fleet's box
    on an app with no prefix. That is `|| true` by another spelling, and it is
    the same defect review had just closed on `just fly-build`.

    Fail-closed means: no deploy, no destroy, and a reason.
    """

    class NoList(Fly):
        def __call__(self, cmd, **kwargs):
            if cmd[1:3] == ["machines", "list"] and not self.deployed:
                self.calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 1, "", "Error: could not reach Fly")
            return super().__call__(cmd, **kwargs)

    fly = NoList(before=["m-theirs"])
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")

    with pytest.raises(BuildError, match="before building"):
        _build(fly)

    assert not any("deploy" in c for c in fly.calls), "deployed despite an unreadable before-list"
    assert fly.destroyed == []


def test_an_unreadable_listing_before_the_deploy_is_the_same_refusal(monkeypatch):
    """Exit code 0 with a body that is not JSON is the same hazard: an empty
    set that looks like an answer."""

    class Garbage(Fly):
        def __call__(self, cmd, **kwargs):
            if cmd[1:3] == ["machines", "list"] and not self.deployed:
                self.calls.append(cmd)
                return _ok("<html>maintenance</html>")
            return super().__call__(cmd, **kwargs)

    fly = Garbage(before=["m-theirs"])
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")

    with pytest.raises(BuildError, match="could not read the machine list"):
        _build(fly)
    assert not any("deploy" in c for c in fly.calls)


def test_a_failed_listing_after_the_deploy_leaves_an_orphan_rather_than_failing(monkeypatch):
    """The opposite policy, and it has to be opposite.

    The image is already released by then. Raising would report a successful
    build as a failure over a tidying step, and the worst case of not raising
    is a machine left behind — costly and recoverable.
    """

    class NoListAfter(Fly):
        def __call__(self, cmd, **kwargs):
            if cmd[1:3] == ["machines", "list"] and self.deployed:
                self.calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 1, "", "Error: gone")
            return super().__call__(cmd, **kwargs)

    fly = NoListAfter()
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")

    assert _build(fly) == "registry/x:new"
    assert fly.destroyed == [], "nothing could be identified, so nothing was destroyed"


@pytest.mark.parametrize(
    "bad",
    ['v1"\nHERMES_REF = "evil', "; rm -rf /", "../../etc/passwd", "$(whoami)", "a" * 200],
)
def test_a_ref_that_is_not_a_ref_is_refused_before_anything_runs(bad):
    """It is interpolated into a generated TOML file and into a `git clone` on
    the builder. The app only ever sends a release tag; the endpoint takes a
    string from anyone with a write token."""
    fly = Fly()
    with pytest.raises(BuildError, match="not a usable Hermes ref"):
        build_box_image(bad, app="build-app", runner=fly)
    assert fly.calls == []


@pytest.mark.parametrize("good", ["v2026.9.7", "main", "feature/x", "a1b2c3d4", "v1.2.3-rc1"])
def test_the_refs_people_actually_use_are_accepted(good, monkeypatch):
    """Guard the guard: a pattern that rejects everything would pass the tests
    above and break every build."""
    fly = Fly()
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")
    assert build_box_image(good, app="build-app", runner=fly) == "registry/x:new"
    assert f'HERMES_REF = "{good}"' in fly.config


def test_the_deployed_control_plane_names_its_context(tmp_path):
    """The bug the first real press found.

    Installed, this module lives in site-packages and "two directories up" is
    `/usr/local/lib/python3.11` — a directory with none of the files — while
    the Dockerfile copied them to `/app`. The checkout test above could never
    see that; it only ever ran from a checkout. So the deployed image says
    where the context is, and this proves the module listens.
    """
    context = tmp_path / "app"
    for name in ("pyproject.toml", "README.md", "fly/Dockerfile", "fly/box_entrypoint.sh"):
        (context / name).parent.mkdir(parents=True, exist_ok=True)
        (context / name).write_text("x")
    (context / "src").mkdir()

    assert build_context(env={"FLOTTA_BUILD_CONTEXT": str(context)}) == context


def test_a_wrong_context_setting_says_which_path_it_tried(tmp_path):
    """ "Missing pyproject.toml" is only useful with the path that was looked
    in and how it was chosen — that is the difference between fixing an ENV
    line and going to look for a file that exists."""
    with pytest.raises(BuildError, match=r"\$FLOTTA_BUILD_CONTEXT") as err:
        build_context(env={"FLOTTA_BUILD_CONTEXT": str(tmp_path / "nowhere")})
    assert "nowhere" in str(err.value)


def test_the_dockerfile_sets_the_context_where_it_copies_it():
    """The two halves of the fix live in different files; this ties them."""
    dockerfile = build_context().joinpath("Dockerfile").read_text(encoding="utf-8")
    assert "ENV FLOTTA_BUILD_CONTEXT=/app" in dockerfile
    assert "WORKDIR /app" in dockerfile
    for copied in ("COPY pyproject.toml README.md ./", "COPY src/ ./src/", "COPY fly/ ./fly/"):
        assert copied in dockerfile, f"the context is incomplete without {copied!r}"


def test_the_generated_config_never_names_the_dockerfile(monkeypatch):
    """flyctl resolves `[build] dockerfile` relative to the config file, and
    the config is written to a temp dir — so `fly/Dockerfile` in it means
    `/tmp/…/fly/Dockerfile`, which is nothing, and it beats the flag. The
    absolute `--dockerfile` flag is the only path that may name it. The second
    real press of the button failed on this; a hermetic suite could not have
    seen it, but it can stop it coming back."""
    fly = Fly()
    monkeypatch.setenv("FLOTTA_FLY_APP", "build-app")
    _build(fly)

    assert "dockerfile" not in fly.config.lower()
    deploy = next(c for c in fly.calls if "deploy" in c)
    flagged = Path(deploy[deploy.index("--dockerfile") + 1])
    assert flagged.is_absolute() and flagged.name == "Dockerfile"
    assert flagged.parent.name == "fly"
