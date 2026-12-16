"""The justfile is code the test suite could not see.

`HERMES_REF` moved from `flotta.worker.image` to `flotta.box.image` when the
shard tier was cut, and three recipes kept importing the old path —
`hermes-check`, `hermes-bump` and **`fly-up`, which is the README's create
path**. Every one would have died with `ModuleNotFoundError` on a fresh
checkout. 419 Python tests passed throughout, because none of them reads a
recipe.

This closes that specific hole: a recipe that reaches into `flotta.*` must
name something that exists. It is hermetic — the imports are resolved, nothing
is executed and no recipe is run, so it needs no network, no credentials and
no `flyctl`.
"""

from __future__ import annotations

import importlib
import os
import pathlib
import re

import pytest

from flotta.box.approvals import FLOTTA_APPROVAL_TIMEOUT_S

_JUSTFILE = pathlib.Path(__file__).resolve().parents[2] / "justfile"

#: `from flotta.a.b import C, D` inside an inline `python -c` in a recipe.
_IMPORT = re.compile(r"from\s+(flotta(?:\.\w+)*)\s+import\s+([\w,\s]+)")


def _imports() -> list[tuple[str, str]]:
    if not _JUSTFILE.is_file():  # pragma: no cover - only if run outside the repo
        pytest.skip(f"no justfile at {_JUSTFILE}")
    found: list[tuple[str, str]] = []
    for module, names in _IMPORT.findall(_JUSTFILE.read_text(encoding="utf-8")):
        for name in (n.strip() for n in names.split(",")):
            if name:
                found.append((module, name))
    return sorted(set(found))


def test_the_justfile_imports_something():
    """Guard the guard: a regex that silently matches nothing proves nothing."""
    assert _imports(), "no `from flotta… import …` found — has the pattern rotted?"


@pytest.mark.parametrize("module,name", _imports(), ids=lambda v: str(v))
def test_every_recipe_import_resolves(module, name):
    """Named per import so a failure says which recipe to fix, not just 'a recipe'."""
    try:
        mod = importlib.import_module(module)
    except ImportError as exc:  # pragma: no cover - the failure this exists for
        pytest.fail(f"the justfile imports `{module}`, which does not exist: {exc}")
    assert hasattr(mod, name), (
        f"the justfile imports `{name}` from `{module}`, which has no such name"
    )


#: `--scope box:chat` anywhere in a recipe.
_SCOPE = re.compile(r"--scope\s+([\w:]+)")


def _scopes() -> list[str]:
    if not _JUSTFILE.is_file():  # pragma: no cover - only if run outside the repo
        pytest.skip(f"no justfile at {_JUSTFILE}")
    return sorted(set(_SCOPE.findall(_JUSTFILE.read_text(encoding="utf-8"))))


def test_the_justfile_mints_something():
    """Guard the guard, as above."""
    assert _scopes(), "no `--scope …` found — has the pattern rotted?"


@pytest.mark.parametrize("scope", _scopes())
def test_every_scope_a_recipe_mints_is_a_real_scope(scope):
    """A typo mints a token that is refused at the first request.

    `flotta token mint` does not validate what it is handed, so the failure
    surfaces as a 403 from the control plane — which reads as "my token is
    wrong" rather than "the recipe asked for a scope that does not exist".
    Every recipe that mints is a chance to misspell one in a file nothing else
    checks.
    """
    from flotta.auth import SCOPES

    assert scope in SCOPES, f"a recipe mints `{scope}`, which is not a scope: {sorted(SCOPES)}"


def test_the_suite_is_hermetic_against_a_developers_env():
    """`FLOTTA_*` must not reach a test from the ambient environment.

    This broke for real: deploying requires `FLOTTA_SIGNING_KEY` in `.env`, the
    justfile loads `.env`, and fifteen control-plane tests started returning
    401 — locally only, because CI has no `.env`. A suite that disagrees with
    itself depending on who runs it is worse than one that simply fails.
    """
    import os

    leaked = sorted(k for k in os.environ if k.startswith("FLOTTA_"))
    assert leaked == [], f"the autouse fixture in conftest.py did not strip: {leaked}"


# -- the Dockerfile is code the suite could not see either -------------------

_DOCKERFILE = _JUSTFILE.parent / "fly" / "Dockerfile"


def test_the_image_records_which_hermes_it_carries():
    """The label is the only place a running agent's Hermes version exists.

    `HERMES_REF` is a build arg: it decides what gets cloned and then
    evaporates. Before this label, nothing on a machine — and nothing anyone
    could ask a machine — said which Hermes was inside it, and the app showed
    the deployment tag in its place, which is a different fact entirely.

    Hermetic, so it does not prove Docker's substitution works; it proves the
    line has not been dropped, which is the failure that would be invisible
    until somebody opened the panel and found a blank where a version was.
    """
    from flotta.backends.fly_backend import HERMES_REF_LABEL

    if not _DOCKERFILE.is_file():  # pragma: no cover - only outside the repo
        pytest.skip(f"no Dockerfile at {_DOCKERFILE}")
    body = _DOCKERFILE.read_text(encoding="utf-8")

    label = next(
        (line for line in body.splitlines() if line.startswith(f"LABEL {HERMES_REF_LABEL}")),
        None,
    )
    assert label, f"fly/Dockerfile no longer labels the image with {HERMES_REF_LABEL}"
    assert "$HERMES_REF" in label, (
        f"{HERMES_REF_LABEL} must carry the build arg, not a literal — "
        f"a hardcoded version is worse than none: {label!r}"
    )
    assert "ARG HERMES_REF" in body, "the label would substitute to empty with no ARG in scope"


def test_the_build_recipe_only_destroys_machines_it_created():
    """A guard on a destructive line, read from the file it lives in.

    `fly-build` destroys machines after deploying, and against an app with no
    prefix the deployed machine **is** the fleet's box. The diff against the
    ids present beforehand is the only thing standing between "clean up the
    orphan" and "destroy the agent", and it is three lines of shell that no
    test would otherwise see.
    """
    recipe = _recipe("fly-build")

    assert "machine destroy" in recipe, "fly-build no longer cleans up"
    assert "BEFORE" in recipe and "existed before this build" in recipe, (
        "fly-build destroys machines without diffing against the ones that "
        "existed first — against a single-app deployment that is the agent"
    )

    # The two listings must have **opposite** failure policies, which is the
    # bug both reviewers caught: one `ids()` ending in `|| true` meant a failed
    # *before* listing produced an empty list, and every machine afterwards
    # then looked new — including the agent the diff exists to protect.
    #
    # Before is fail-closed (no `|| true`), after is fail-open. Asserted as a
    # difference rather than by reading each, because "they are not the same
    # function" is the property that was violated.
    before = recipe.split("ids_after()", 1)[0]
    after = recipe.split("ids_after()", 1)[1] if "ids_after()" in recipe else ""

    assert "ids_before()" in recipe and "ids_after()" in recipe, (
        "the two listings share one implementation again — a single `ids()` "
        "with `|| true` makes a failed pre-build listing widen what is destroyed"
    )
    assert "|| true" not in before.split("ids_before()", 1)[-1], (
        "the pre-build listing swallows failures; an empty BEFORE makes every "
        "machine look new, and on a single-app fleet that is your agent"
    )
    assert "|| true" in after, (
        "the post-build listing is fail-closed, so a flyctl blip aborts after a "
        "successful release for the sake of a tidying step"
    )

    # A full host is handled inside fly-up, which replaces a machine that was
    # in BEFORE. That replacement must survive this loop: destroying it leaves
    # the next deploy to choose between two unattached volumes of the same
    # name, one of them still on the full host. A machine that is in BEFORE is
    # still never destroyed here — the replacement is an id this loop did not
    # see beforehand, named in a file fly-up writes.
    assert recipe.index("export FLOTTA_KEEP_MACHINES") < recipe.index("just fly-up")
    kept = recipe.index("existed before this build")
    replaced = recipe.index("replaced a machine pinned to a full host")
    destroyed = recipe.index("machine destroy")
    assert kept < destroyed and replaced < destroyed
    assert "volumes destroy" not in recipe
    assert "apps destroy" not in recipe


def test_fly_up_moves_a_full_host_without_destroying_a_volume():
    """The deploy recipe recovers a pinned host, and it cannot delete a disk.

    `fly-up` provisions production boxes as well as the image app. The
    recovery may fork and recreate; it must not learn `volumes destroy` or
    `apps destroy`, and it retries the deploy once rather than looping.
    """
    recipe = _recipe("fly-up")
    assert recipe.count("python -m flotta.fly_host") == 2
    assert recipe.index("python -m flotta.fly_host") < recipe.index(
        "retrying deploy once on the forked volume"
    )
    assert "volumes destroy" not in recipe
    assert "apps destroy" not in recipe
    # The guest the fork is placed for is the fly.toml this deploy uses, not
    # a size remembered somewhere else. fly-up rewrites that file and does
    # not rewrite [[vm]].
    assert '--fly-toml "$TMP/fly.toml"' in recipe


def test_a_full_host_retries_the_deploy_once(tmp_path):
    """Run the deploy tail of `fly-up` against stubs.

    `set -e` is what stops a second recovery. Exit 0 retries once; exit 2 (not
    a full host) and any other failure do not. Checked by executing the lines,
    because reading them cannot see that a failing command in an `if` body
    never reaches the retry.
    """
    import os
    import subprocess

    body = _recipe("fly-up")
    snippet = body[body.index("deploy() {") :]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"
    deploys = tmp_path / "deploys"
    deploys.write_text("0", encoding="utf-8")
    (bindir / "flyctl").write_text(
        "#!/bin/sh\n"
        f'echo "flyctl $*" >> "{calls}"\n'
        'if [ "$1" = deploy ]; then\n'
        f'  n=$(cat "{deploys}")\n'
        f'  echo $((n + 1)) > "{deploys}"\n'
        '  echo "deploy output"\n'
        '  [ "$n" = 0 ] && exit 1\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (bindir / "uv").write_text(
        "#!/bin/sh\n"
        f'echo "uv $*" >> "{calls}"\n'
        'case "$*" in\n'
        "  *flotta.fly_host*) exit \"${RECOVER_CODE}\" ;;\n"
        "esac\n"
        "echo unexpected >&2\n"
        "exit 99\n",
        encoding="utf-8",
    )
    os.chmod(bindir / "flyctl", 0o755)
    os.chmod(bindir / "uv", 0o755)

    def run(recover_code: str, keep: str | None):
        calls.write_text("", encoding="utf-8")
        deploys.write_text("0", encoding="utf-8")
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "TMP": str(tmp_path),
            "APP": "flotta-staging-images",
            "REF": "v0.22.5",
            "REGION": "ams",
            "LABEL": "f0000000-hv0.22.5-20261216000000",
            "RECOVER_CODE": recover_code,
        }
        if keep is not None:
            env["FLOTTA_KEEP_MACHINES"] = keep
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", snippet],
            env=env,
            capture_output=True,
            text=True,
        )

    moved = run("0", str(tmp_path / "keep"))
    assert moved.returncode == 0, moved.stderr
    log = calls.read_text(encoding="utf-8")
    assert log.count("flyctl deploy") == 2
    assert log.count("flotta.fly_host") == 1
    assert "--keep-file" in log
    assert "retrying deploy once" in moved.stdout

    untouched = run("2", None)
    assert untouched.returncode == 2
    assert calls.read_text(encoding="utf-8").count("flyctl deploy") == 1
    assert "retrying deploy once" not in untouched.stdout

    failed = run("1", None)
    assert failed.returncode == 1
    assert calls.read_text(encoding="utf-8").count("flyctl deploy") == 1
    assert "--keep-file" not in calls.read_text(encoding="utf-8")



# -- the entrypoint seeds the persona, and only once ---------------------------

_ENTRYPOINT = _JUSTFILE.parent / "fly" / "box_entrypoint.sh"


def test_the_entrypoint_seeds_soul_md_only_when_absent(tmp_path):
    """Run the seeding lines for real, against a temp HERMES_HOME.

    The property that matters is *only once*: an agent that has evolved its
    own SOUL.md must not have it overwritten on every boot by the seed it
    started from. So: seeded when absent, untouched when present, nothing
    written when there is no seed.
    """
    import subprocess

    body = _ENTRYPOINT.read_text(encoding="utf-8")
    start = body.index('if [ -n "${FLOTTA_INSTRUCTIONS:-}" ]')
    end = body.index("fi\n", start) + 3
    snippet = body[start:end]

    home = tmp_path / "hermes"
    home.mkdir()
    soul = home / "SOUL.md"

    def run(env):
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", snippet],
            env={"HERMES_HOME": str(home), "PATH": "/usr/bin:/bin", **env},
            capture_output=True,
            text=True,
            check=True,
        )

    run({})
    assert not soul.exists(), "wrote a SOUL.md with nothing to seed it from"

    run({"FLOTTA_INSTRUCTIONS": "You review backend PRs."})
    assert soul.read_text() == "You review backend PRs.\n"

    soul.write_text("I have evolved.\n")
    run({"FLOTTA_INSTRUCTIONS": "You review backend PRs."})
    assert soul.read_text() == "I have evolved.\n", "the seed overwrote the agent's own persona"


def _approvals_line() -> str:
    body = _ENTRYPOINT.read_text(encoding="utf-8")
    return next(
        line
        for line in body.splitlines()
        if "flotta.box.approvals" in line and not line.lstrip().startswith("#")
    )


def test_the_entrypoint_sets_the_approval_timeout_for_real(tmp_path):
    """Run the entrypoint's approvals line itself, under the same `set -euo
    pipefail` the box uses, against a temp HERMES_HOME (FLOTTA-60).

    Not the module in isolation — `test_approvals.py` covers that. This is
    the seam: the right interpreter, the right module path, the right argument,
    as the line is actually written in the script."""
    import subprocess
    import sys

    import yaml

    home = tmp_path / "hermes"
    home.mkdir()
    venv = pathlib.Path(sys.executable).parent.parent

    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _approvals_line()],
        env={"HERMES_HOME": str(home), "HERMES_VENV": str(venv), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )

    assert "approvals.timeout set to" in result.stdout, result.stdout + result.stderr
    written = yaml.safe_load((home / "config.yaml").read_text())
    assert written["approvals"]["timeout"] == FLOTTA_APPROVAL_TIMEOUT_S


def test_a_box_without_the_venv_still_boots_past_the_approvals_line(tmp_path):
    """`set -u` is on in the entrypoint, so an unset `$HERMES_VENV` would
    abort the boot outright — and `|| true` does not catch that, because an
    unbound variable exits the shell before the command runs. A default is
    what makes the line safe; this proves it, with no venv anywhere."""
    import subprocess

    home = tmp_path / "hermes"
    home.mkdir()

    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _approvals_line() + "\necho still-booting"],
        env={"HERMES_HOME": str(home), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "still-booting" in result.stdout, "a missing venv stopped the box booting"


def test_the_entrypoint_registers_flottas_skills_for_real(tmp_path):
    """The skills line as written in the entrypoint, under `set -euo pipefail`,
    after the approvals line — both write config.yaml (FLOTTA-61)."""
    import subprocess
    import sys

    import yaml

    body = _ENTRYPOINT.read_text(encoding="utf-8")
    lines = [
        line
        for line in body.splitlines()
        if ("flotta.box.approvals" in line or "flotta.box.skills" in line)
        and not line.lstrip().startswith("#")
    ]
    assert len(lines) == 2, lines

    home = tmp_path / "hermes"
    home.mkdir()
    venv = pathlib.Path(sys.executable).parent.parent
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", "\n".join(lines) + "\necho still-booting"],
        env={"HERMES_HOME": str(home), "HERMES_VENV": str(venv), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "still-booting" in result.stdout
    written = yaml.safe_load((home / "config.yaml").read_text())
    assert written["approvals"]["timeout"] == FLOTTA_APPROVAL_TIMEOUT_S
    (registered,) = written["skills"]["external_dirs"]
    assert pathlib.Path(registered, "flotta", "flotta-github-access", "SKILL.md").is_file()

    # And with no venv at all, the box still boots past both lines.
    bare = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", "\n".join(lines) + "\necho still-booting"],
        env={"HERMES_HOME": str(home), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert bare.returncode == 0 and "still-booting" in bare.stdout, bare.stderr


def test_the_entrypoint_tells_hermes_its_model_for_real(tmp_path):
    """FLOTTA-39. Hermes never read FLOTTA_MODEL; this line is what makes the
    model an agent was given the model it runs. Run as written, after the other
    two config.yaml writers, none of which may undo another."""
    import subprocess
    import sys

    import yaml

    body = _ENTRYPOINT.read_text(encoding="utf-8")
    lines = [
        line
        for line in body.splitlines()
        if any(f"flotta.box.{m}" in line for m in ("approvals", "skills", "inference"))
        and not line.lstrip().startswith("#")
    ]
    assert len(lines) == 3, lines
    assert "flotta.box.inference" in lines[-1]

    home = tmp_path / "hermes"
    home.mkdir()
    venv = pathlib.Path(sys.executable).parent.parent
    env = {
        "HERMES_HOME": str(home),
        "HERMES_VENV": str(venv),
        "PATH": "/usr/bin:/bin",
        "FLOTTA_MODEL": "anthropic/claude-sonnet-4.5",
        "FLOTTA_MODEL_BASE_URL": "https://openrouter.ai/api/v1",
        "FLOTTA_API_KEY": "sk-test",
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", "\n".join(lines) + "\necho still-booting"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "still-booting" in result.stdout
    assert "sk-test" not in result.stdout + result.stderr
    written = yaml.safe_load((home / "config.yaml").read_text())
    assert written["model"]["default"] == "anthropic/claude-sonnet-4.5"
    assert written["model"]["provider"] == "openrouter"
    assert written["approvals"]["timeout"] == FLOTTA_APPROVAL_TIMEOUT_S
    assert written["skills"]["external_dirs"]

    # With no venv at all, the box still boots past all three.
    bare = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", "\n".join(lines) + "\necho still-booting"],
        env={"HERMES_HOME": str(home), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert bare.returncode == 0 and "still-booting" in bare.stdout, bare.stderr


# -- the fleet's password never reaches an agent (FLOTTA-96) ------------------


def _recipe(name: str) -> str:
    if not _JUSTFILE.is_file():  # pragma: no cover - only if run outside the repo
        pytest.skip(f"no justfile at {_JUSTFILE}")
    text = _JUSTFILE.read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(name)}\b[^\n]*:[^\n]*\n((?:[ \t]+[^\n]*\n|\n)*)", text, re.M)
    assert match, f"no `{name}` recipe in the justfile"
    return match.group(1)


def test_fly_auth_sends_the_first_machine_its_own_login_and_nothing_else():
    """`fly-auth` used to import the fleet's password as the machine's login,
    and root on that machine could then derive every agent's password. What it
    sends Fly now comes only from `fleet_key bootstrap`, which never reads it."""
    body = _recipe("fly-auth")
    sends = [ln.strip() for ln in body.splitlines() if "flyctl secrets" in ln]
    assert sends, "fly-auth no longer sets anything — has the pattern rotted?"
    for line in sends:
        assert line.startswith("uv run python -m flotta.fleet_key bootstrap |"), line
    assert "FLOTTA_BOX_PASSWORD" not in body


def _author_block() -> str:
    body = _ENTRYPOINT.read_text(encoding="utf-8")
    start = body.index('if [ -n "${FLOTTA_GIT_AUTHOR_EMAIL:-}" ]; then')
    return body[start : body.index("fi\n", start) + 3]


def test_the_entrypoint_sets_the_author_and_leaves_the_committer_the_box(tmp_path):
    """The author block as written, under `set -euo pipefail`, against a temp
    HOME: a person named by the control plane becomes `author.*`, `user.*` is
    untouched, and with nobody named `author.*` is unset rather than left over
    (FLOTTA-105)."""
    import shutil
    import subprocess

    if shutil.which("git") is None:
        pytest.skip("no git on this host")
    home = tmp_path / "home"
    home.mkdir()
    base = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}

    def run(env):
        subprocess.run(
            ["bash", "-euo", "pipefail", "-c", _author_block()],
            env={**base, **env},
            capture_output=True,
            text=True,
            check=True,
        )

    def configured(key):
        out = subprocess.run(
            ["git", "config", "--global", "--get", key], env=base, capture_output=True, text=True
        )
        return out.stdout.strip() if out.returncode == 0 else None

    subprocess.run(
        ["git", "config", "--global", "user.email", "eng-a@flotta.dev"], env=base, check=True
    )

    run(
        {
            "FLOTTA_GIT_AUTHOR_NAME": "João Henrique",
            "FLOTTA_GIT_AUTHOR_EMAIL": "208517+joaoh82@users.noreply.github.com",
        }
    )
    assert configured("author.name") == "João Henrique"
    assert configured("author.email") == "208517+joaoh82@users.noreply.github.com"
    assert configured("user.email") == "eng-a@flotta.dev", "the committer must stay the box"

    run({"FLOTTA_GIT_AUTHOR_EMAIL": "7+josh@users.noreply.github.com"})
    assert configured("author.name") == "7+josh@users.noreply.github.com", (
        "a missing name is the address"
    )

    run({})
    assert configured("author.name") is None
    assert configured("author.email") is None
    assert configured("user.email") == "eng-a@flotta.dev"


def test_git_honours_a_configured_author_over_the_committer(tmp_path):
    """The property the whole arrangement rests on: with `author.*` and
    `user.*` set, a commit's author is the person and its committer the box."""
    import shutil
    import subprocess

    if shutil.which("git") is None:
        pytest.skip("no git on this host")
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True
        ).stdout

    for key, value in {
        "user.name": "eng-a",
        "user.email": "eng-a@flotta.dev",
        "author.name": "João Henrique",
        "author.email": "208517+joaoh82@users.noreply.github.com",
    }.items():
        subprocess.run(["git", "config", "--global", key, value], env=env, check=True)
    git("init", "-q")
    (repo / "README").write_text("hi\n")
    git("add", "README")
    git("commit", "-q", "-m", "test")
    assert git("log", "-1", "--format=%an <%ae>|%cn <%ce>").strip() == (
        "João Henrique <208517+joaoh82@users.noreply.github.com>|eng-a <eng-a@flotta.dev>"
    )


def test_the_entrypoint_switches_the_screen_for_real(tmp_path):
    """FLOTTA-208. The screen line as written, last of the config.yaml writers:
    unset is no screen (every agent that exists), and `|| true` holds with no venv."""
    import subprocess
    import sys

    import yaml

    body = _ENTRYPOINT.read_text(encoding="utf-8")
    writers = [
        line
        for line in body.splitlines()
        if any(f"flotta.box.{m} " in line for m in ("approvals", "skills", "inference", "screen"))
        and not line.lstrip().startswith("#")
    ]
    assert len(writers) == 4, writers
    assert "flotta.box.screen" in writers[-1]
    assert writers[-1].rstrip().endswith("|| true")

    venv = pathlib.Path(sys.executable).parent.parent
    for value, headed in ((None, False), ("1", True)):
        home = tmp_path / f"hermes-{value}"
        home.mkdir()
        env = {"HERMES_HOME": str(home), "HERMES_VENV": str(venv), "PATH": "/usr/bin:/bin"}
        if value is not None:
            env["FLOTTA_SCREEN"] = value
        subprocess.run(
            ["bash", "-euo", "pipefail", "-c", writers[-1]],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        written = yaml.safe_load((home / "config.yaml").read_text())
        assert written["browser"]["headed"] is headed
        disabled = written.get("agent", {}).get("disabled_toolsets") or []
        assert ("browser" in disabled) is (not headed)

    bare = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", writers[-1] + "\necho still-booting"],
        env={"HERMES_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert bare.returncode == 0 and "still-booting" in bare.stdout, bare.stderr


def test_the_screen_has_a_recipe():
    assert "agent-screen BOX STATE:" in _JUSTFILE.read_text(encoding="utf-8")
    assert "uv run flotta screen {{STATE}} {{BOX}}" in _JUSTFILE.read_text(encoding="utf-8")


def test_the_image_imports_every_boot_module_the_entrypoint_forgives():
    """Each `python -m flotta.box.<m> … || true` line hides an import failure
    at boot, so the image build imports them all. For `flotta.box.screen` that
    failure would be every agent offered the browser and the desktop with no
    screen behind them."""
    import re

    called = set(re.findall(r"-m (flotta\.box\.\w+) .*\|\| true", _ENTRYPOINT.read_text()))
    assert "flotta.box.screen" in called
    dockerfile = (_ENTRYPOINT.parent / "Dockerfile").read_text(encoding="utf-8")
    (check,) = [c for c in re.findall(r'-c "(import [^"]+)"', dockerfile) if "flotta" in c]
    imported = {m.strip() for m in check.removeprefix("import ").split(",")}
    assert called <= imported, called - imported
