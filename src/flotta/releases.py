"""Keeping agents up to date: one pipeline behind every update (FLOTTA-320).

Up to date means **the newest Hermes release, built at the flotta commit this
control plane runs**. Every way an agent gets there is the same path:

1. **Tested safely.** A Hermes this fleet has not run before is tried on
   staging first, by staging: production asks it (`FLOTTA_STAGING_URL`,
   `POST /api/hermes/tests`), staging builds that Hermes, moves its test agents
   onto it while they sleep, and each checks itself and answers a real message.
   Only a pass lets production build it. Nobody touches staging by hand.
2. **Built** for this fleet at its own commit (`images.build_box_image`).
3. **Moved**: every agent (a rollout, the operator's own agents first), the
   agents somebody asked for, or the ones kept up to date automatically. Each
   is moved only while it sleeps, snapshotted, checked, and moved back on
   failure (`flotta.upgrades`).

A build row (`builds`) is the pipeline's state, so the web app reads one place
for "what is happening" and a control plane that restarts says what it lost.

**Automatic updates** (`auto_update`, a loop job): an agent whose own setting
is on, or which follows a platform switched on (`FLOTTA_AUTO_UPDATE`), is
queued onto the newest image by itself, the operator's own first. A Hermes or
a build that failed is not tried again until there is a newer one.

**The fleet's Hermes** (`fleet_hermes_ref`) is what every agent was last
updated to. `/health` reports it, so the image each deploy builds carries it
and a new agent starts there.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from flotta.store import (
    DEFAULT_ORG,
    UPGRADE_FINISHED,
    UPGRADE_OPEN,
    Box,
    Build,
    BuildInProgressError,
    FleetStore,
    is_terminal,
)

_log = logging.getLogger(__name__)

#: Where this control plane's staging is, and the token both share for the
#: Hermes tests (`/api/hermes/tests`). Unset on staging itself and for a
#: self-hoster with no staging: then a Hermes is not tested first.
STAGING_URL_ENV = "FLOTTA_STAGING_URL"
TEST_TOKEN_ENV = "FLOTTA_RELEASE_TEST_TOKEN"
#: On staging: the agents a Hermes test moves, by id or by address
#: (`name--client--org`), comma separated.
TEST_AGENTS_ENV = "FLOTTA_RELEASE_TEST_AGENTS"
#: The fleet's Hermes, stored beside the settings but not one of them: it moves
#: when agents move, not when somebody types it.
FLEET_REF_KEY = "fleet.hermes_ref"

#: How often production asks staging how a test is going, and for how long.
TEST_POLL_S = 30.0
TEST_TIMEOUT_S = 3 * 3600.0
#: On staging: how long the test agents may take to move, and to answer.
TEST_UPGRADE_TIMEOUT_S = 45 * 60.0
TEST_REPLY_TIMEOUT_S = 10 * 60.0
TEST_STEP_S = 15.0
TEST_PROMPT = "Reply with exactly: release-ok"
TEST_WORD = "release-ok"

#: What a test or build a restart cut short says, and how often production
#: starts a staging test again after one.
RESTARTED = "the control plane restarted"
TEST_RESTARTS = 3
#: What staging says when it could not run a test at all: busy with another
#: update, its test agent busy, or none configured. Not a verdict on the
#: Hermes, so production asks again, and a build ended this way is tried again.
NO_VERDICT = "staging could not run the test"
#: How long staging waits for its own other work before it says so, and how
#: often production tries to reach staging before it gives up for this time.
TEST_BUSY_WAIT_S = 45 * 60.0
START_TRIES = 5
#: Who a staging test's build is requested by. Nobody joins it: it moves no
#: agent when it ends, so an update joined to it would never happen.
HERMES_TEST_BY = "hermes-test"

#: How often automatic updates look for work.
AUTO_EVERY_S = 300.0
#: How long the list of released images is reused.
RELEASES_CACHE_S = 120.0

_lock = threading.Lock()
_last_auto = 0.0
_releases_cache: dict[str, tuple[float, list[str]]] = {}
#: Pipelines and tests at work in this process; tests join them.
_threads: set[threading.Thread] = set()
#: Updates of every agent whose rollout is being started on a thread, by
#: Hermes ref, with when (FLOTTA-326). The rollout row appears only once the
#: thread has looked at every machine, and a page that asked in between saw
#: nothing under way: no progress, and a second press that was then refused.
_starting: dict[str, str] = {}
_starting_lock = threading.Lock()


#: A Hermes release tag: `v0.22.5`, `v1.0.5`, `v2026.4.1`. It reaches a build
#: argument on another machine, so nothing else is accepted.
_REF = re.compile(r"^v\d+(\.\d+){0,3}$")


def valid_ref(ref: str) -> bool:
    return bool(_REF.match(ref or ""))


class UpdateRefused(Exception):
    """An update that cannot start, with a sentence a person can act on."""


class StagingUnavailable(Exception):
    """Staging gave no verdict: unreachable, busy, or not set up. Ask again later."""


# --- what up to date is ----------------------------------------------------------


#: The fleet's Hermes as last read, for `/health`, which reads no store.
_known_fleet_ref: str | None = None


def fleet_hermes_ref(store: FleetStore) -> str:
    """The Hermes every agent was last updated to, else the one this flotta pins."""
    from flotta.box.image import HERMES_REF

    global _known_fleet_ref
    found = (store.all_settings().get(FLEET_REF_KEY) or "").strip() or HERMES_REF
    _known_fleet_ref = found
    return found


def known_fleet_hermes_ref() -> str | None:
    """The fleet's Hermes as this process last read it; `None` before the first sweep."""
    return _known_fleet_ref


def set_fleet_hermes_ref(store: FleetStore, ref: str) -> None:
    global _known_fleet_ref
    store.set_setting(FLEET_REF_KEY, ref)
    _known_fleet_ref = ref


def current_commit() -> str | None:
    from flotta.box.image import build_commit

    return build_commit()


def latest_hermes() -> tuple[str | None, str | None]:
    """`(newest Hermes release, why it is unknown)`, from GitHub, cached."""
    from flotta.hermes import latest_release

    return latest_release()


def target_ref(store: FleetStore) -> str:
    """The Hermes an update moves to: the newest release, else the fleet's."""
    latest, _ = latest_hermes()
    return latest or fleet_hermes_ref(store)


def auto_on(store: FleetStore) -> bool:
    """Whether the platform's switch keeps agents up to date by itself."""
    from flotta.settings import auto_update_on, layered

    return auto_update_on(layered(store))


def follows_auto(box: Box, platform: bool) -> bool:
    return platform if box.auto_update is None else box.auto_update


def _release_images(app: str, lookup: Callable[[str], list[str]] | None = None) -> list[str]:
    now = time.monotonic()
    cached = _releases_cache.get(app)
    if lookup is None and cached and now - cached[0] < RELEASES_CACHE_S:
        return cached[1]
    if lookup is None:
        from flotta.provision import _backend_for

        reader = getattr(_backend_for("fly://"), "release_images", None)
        try:
            found = list(reader(app)) if callable(reader) else []
        except Exception:  # noqa: BLE001 - "we do not know" is an answer here
            found = []
        _releases_cache[app] = (now, found)
        return found
    return list(lookup(app))


def image_for(
    store: FleetStore,
    ref: str,
    commit: str | None,
    *,
    releases: Callable[[str], list[str]] | None = None,
) -> str | None:
    """The image built at this Hermes and this commit, if one exists."""
    from flotta.box.image import image_origin, same_hermes

    if not commit:
        return None
    built = store.done_build_for(ref, commit)
    if built is not None and built.image:
        return built.image
    app = (os.environ.get("FLOTTA_FLY_APP") or "").strip()
    if not app:
        return None
    short = commit.strip()[:12].lower()
    for image in _release_images(app, releases):
        origin = image_origin(image)
        if origin and origin.commit == short and same_hermes(origin.hermes_ref, ref):
            return image
    return None


# --- the pipeline ----------------------------------------------------------------


def _staging() -> tuple[str, str] | None:
    url = (os.environ.get(STAGING_URL_ENV) or "").strip().rstrip("/")
    token = (os.environ.get(TEST_TOKEN_ENV) or "").strip()
    return (url, token) if url and token else None


def _spawn(work: Callable[[], None], name: str) -> None:
    thread = threading.Thread(target=work, name=name, daemon=True)
    _threads.add(thread)
    thread.start()


def join(timeout_s: float = 60.0) -> None:
    """Wait for this process's pipelines: for tests."""
    for thread in list(_threads):
        thread.join(timeout=timeout_s)
        if not thread.is_alive():
            _threads.discard(thread)


@dataclass
class Hooks:
    """What a pipeline calls outside this process; tests replace them."""

    test: Callable[[str], tuple[bool, str]] | None = None
    build: Callable[[str], str] | None = None
    spawn: Callable[[Callable[[], None], str], None] | None = None


def ensure(
    store: FleetStore,
    *,
    after: dict,
    store_factory: Callable[[], FleetStore],
    requested_by: str | None = None,
    ref: str | None = None,
    hooks: Hooks | None = None,
) -> dict[str, Any]:
    """Get the newest Hermes to whoever `after` names, starting what is missing.

    Answers at once: `{"state": "ready", ...}` when the image already exists
    and the agents were queued onto it, else the build now under way. A second
    ask for the same Hermes while one is under way joins it.
    """
    hooks = hooks or Hooks()
    ref = ref or target_ref(store)
    if not valid_ref(ref):
        raise UpdateRefused(f"{ref!r} is not a Hermes release tag")
    if after.get("all"):
        rolling = store.active_rollout()
        if rolling is not None:
            # One image moving through every agent at a time: a second rollout
            # would queue them onto another image behind the first's back.
            raise UpdateRefused(
                f"An update to Hermes {rolling.hermes_ref or ref} is already under way. "
                "Its progress is on the Platform page; stop it there to start another."
            )
        with _starting_lock:
            if _starting:
                raise UpdateRefused(
                    f"An update to Hermes {next(iter(_starting))} is starting. "
                    "Its progress is on the Platform page in a moment."
                )

    commit = current_commit()
    image = image_for(store, ref, commit)
    if image and after.get("all"):
        # Every agent: a look at each machine, which on a large fleet is longer
        # than the proxy in front of this waits. What could refuse it at once is
        # asked here; the rest runs on a thread, as a build does.
        _can_roll_out(store, image)

        def roll() -> None:
            own = store_factory()
            try:
                apply_after(own, after, image, ref, requested_by=requested_by)
            except Exception as exc:  # noqa: BLE001 - a thread reports in the log
                _log.warning("update of every agent onto %s failed: %s", image, exc)
            finally:
                own.close()
                with _starting_lock:
                    _starting.pop(ref, None)

        # Said before the thread starts, so the page the answer revalidates
        # already shows the update as under way.
        with _starting_lock:
            _starting[ref] = _now_iso()
        try:
            (hooks.spawn or _spawn)(roll, f"rollout-{ref}")
        except Exception:
            with _starting_lock:
                _starting.pop(ref, None)
            raise
        return {"state": "ready", "hermes_ref": ref, "image": image, "queued": []}
    if image:
        refused: list[str] = []
        queued = apply_after(store, after, image, ref, requested_by=requested_by, refused=refused)
        if not queued and refused:
            # Nothing moved, and something said why: a 202 here would be a
            # button that reports success and does nothing.
            raise UpdateRefused(refused[0])
        return {"state": "ready", "hermes_ref": ref, "image": image, "queued": queued}

    active = store.active_build()
    if active is not None:
        if (
            active.hermes_ref == ref
            and active.status in ("testing", "building")
            and active.requested_by != HERMES_TEST_BY
        ):
            joined = store.add_build_after(active.id, after)
            return {"state": joined.status, "hermes_ref": ref, "build": joined}
        raise UpdateRefused(
            f"an update to Hermes {active.hermes_ref} is already running; this one can start "
            "when it ends"
        )

    test = _needs_test(store, ref)
    try:
        build = store.start_build(
            ref,
            status="testing" if test else "building",
            after=after,
            commit=commit,
            requested_by=requested_by,
        )
    except BuildInProgressError as exc:
        raise UpdateRefused(str(exc)) from exc
    if not test:
        store.set_build_stage(
            build.id, "building", test_state="skipped", tested=_why_no_test(store, ref)
        )
        build = store.get_build(build.id) or build

    def work() -> None:
        run_pipeline(build.id, store_factory=store_factory, hooks=hooks)

    (hooks.spawn or _spawn)(work, f"update-{ref}")
    return {"state": build.status, "hermes_ref": ref, "build": build}


def _needs_test(store: FleetStore, ref: str) -> bool:
    return (
        _staging() is not None
        and ref != fleet_hermes_ref(store)
        and not store.hermes_passed_staging(ref)
    )


def _why_no_test(store: FleetStore, ref: str) -> str:
    if _staging() is None:
        return "no staging is configured to try it on"
    if ref == fleet_hermes_ref(store):
        return f"every agent already runs Hermes {ref}"
    return f"staging passed Hermes {ref} before"


def run_pipeline(
    build_id: str, *, store_factory: Callable[[], FleetStore], hooks: Hooks | None = None
) -> None:
    """Test, build, then move: one build row from start to end. Never raises."""
    hooks = hooks or Hooks()
    store = store_factory()
    try:
        build = store.get_build(build_id)
        if build is None:
            return
        ref = build.hermes_ref
        if build.status == "testing":
            try:
                passed, detail = (hooks.test or staging_test)(ref)
            except StagingUnavailable as exc:
                # Not the Hermes's fault: the build ends saying so, and it is
                # tried again (`ended_build_for` passes over it).
                store.finish_build(build_id, error=f"{NO_VERDICT}, so no agent was changed: {exc}")
                return
            except Exception as exc:  # noqa: BLE001 - a test that broke did not pass
                passed, detail = False, f"{type(exc).__name__}: {exc}"
            if _canceled(store, build_id):
                return
            if not passed:
                store.set_build_stage(build_id, "testing", test_state="failed", tested=detail)
                store.finish_build(
                    build_id,
                    error=f"Hermes {ref} failed its safety test, so no agent was changed: {detail}",
                )
                return
            if not store.set_build_stage(build_id, "building", test_state="passed", tested=detail):
                return  # closed meanwhile: stopped, or a newer process took over
        try:
            image = (hooks.build or _build_image)(ref)
        except Exception as exc:  # noqa: BLE001
            if not _canceled(store, build_id):
                store.finish_build(build_id, error=f"building Hermes {ref} failed: {exc}")
            return
        if _canceled(store, build_id):
            return
        if not store.finish_build(build_id, image=image):
            return  # closed meanwhile: whoever closed it decides what moves
        done = store.get_build(build_id)
        apply_after(
            store,
            (done.after if done else build.after) or {},
            image,
            ref,
            requested_by=build.requested_by,
            build_id=build_id,
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning("update %s failed: %s: %s", build_id, type(exc).__name__, exc)
        try:
            if not _canceled(store, build_id):
                store.finish_build(build_id, error=f"{type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass
    finally:
        store.close()


def _canceled(store: FleetStore, build_id: str) -> bool:
    found = store.get_build(build_id)
    return found is not None and found.status == "canceled"


def _build_image(ref: str) -> str:
    from flotta.fly import FlyConfig
    from flotta.images import BuildError, build_box_image

    app = (os.environ.get("FLOTTA_FLY_APP") or "").strip()
    if not app:
        raise BuildError(
            "no build app configured. Set FLOTTA_FLY_APP on the control plane to the app "
            "the box image is released into."
        )
    return build_box_image(ref, app=app, region=FlyConfig.from_env().resolved_region())


def apply_after(
    store: FleetStore,
    after: Mapping[str, Any],
    image: str,
    ref: str,
    *,
    requested_by: str | None = None,
    build_id: str | None = None,
    refused: list[str] | None = None,
) -> list[str]:
    """Queue whoever `after` names onto `image`. Returns the upgrade ids queued.

    Why an agent or a rollout was not queued goes into `refused` when given:
    the caller who can still answer someone says it.
    """
    refused = [] if refused is None else refused
    from flotta.upgrades import ImageNotStaged, UpgradeRefused, request, start_rollout

    queued: list[str] = []
    # The fleet's Hermes is not moved here: it moves when the rollout ends
    # with every agent through (`upgrades._advance_rollout`), or when every
    # automatic agent is on it (`auto_update`), never on a promise.
    if after.get("all") and store.active_rollout() is None:
        try:
            _, report = start_rollout(
                store,
                image=image,
                hermes_ref=ref,
                build_id=build_id,
                requested_by=requested_by,
            )
            queued += [r["upgrade_id"] for r in report if r.get("upgrade_id")]
        except (UpgradeRefused, ImageNotStaged, BuildInProgressError) as exc:
            _log.warning("no rollout of %s: %s", image, exc)
            refused.append(str(exc))
    for box_id in after.get("boxes") or []:
        try:
            upgrade, _ = request(
                store, str(box_id), image=image, requested_by=requested_by, reason="update"
            )
            queued.append(upgrade.id)
        except Exception as exc:  # noqa: BLE001 - one agent's refusal is not the others'
            _log.warning("could not queue %s onto %s: %s", box_id, image, exc)
            refused.append(str(exc))
    return queued


def _can_roll_out(store: FleetStore, image: str) -> None:
    """What would refuse a rollout of `image` before it starts: asked at once."""
    from flotta.upgrades import ImageNotStaged, UpgradeRefused, check_staged

    try:
        check_staged(image)
    except (UpgradeRefused, ImageNotStaged) as exc:
        raise UpdateRefused(str(exc)) from exc
    live = [
        b
        for b in store.list_boxes()
        if not is_terminal("box", b.status) and b.status != "provisioning" and b.runtime == "hermes"
    ]
    if any(b.org != DEFAULT_ORG for b in live) and not any(b.org == DEFAULT_ORG for b in live):
        raise UpdateRefused(
            "there is no agent of your own to try this on first. Create one in your own "
            "agency, then update every agent."
        )


def stop(store: FleetStore, *, by: str | None = None) -> dict[str, Any]:
    """Stop what is under way: the build, and every agent not yet being moved."""
    stopped: dict[str, Any] = {"build": None, "rollout": None, "upgrades": 0}
    active = store.active_build()
    if active is not None:
        store.cancel_build(active.id, f"stopped by {by or 'the operator'}")
        stopped["build"] = active.id
    rollout = store.active_rollout()
    if rollout is not None:
        store.set_rollout_state(rollout.id, "canceled", error=f"stopped by {by or 'the operator'}")
        stopped["rollout"] = rollout.id
    # Every update still waiting, the rollout's and those a button or the
    # automatic updates queued alone; a staging test's own are left to it.
    for upgrade in store.list_upgrades(states=("queued",), limit=10_000):
        ours = (rollout is not None and upgrade.rollout_id == rollout.id) or upgrade.reason in (
            "update",
            "automatic",
        )
        if ours and store.claim_upgrade(upgrade.id, from_states=("queued",), to_state="canceled"):
            stopped["upgrades"] += 1
    return stopped


# --- staging's test, from production ----------------------------------------------


def staging_test(
    ref: str,
    *,
    post: Callable[..., Any] | None = None,
    get: Callable[..., Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    timeout_s: float = TEST_TIMEOUT_S,
) -> tuple[bool, str]:
    """Ask staging to try `ref`, and wait for its verdict: `(passed, what it saw)`."""
    import httpx

    found = _staging()
    if found is None:
        return True, "no staging is configured to try it on"
    url, token = found
    headers = {"Authorization": f"Bearer {token}"}
    post = post or (lambda u, **kw: httpx.post(u, timeout=30.0, **kw))
    get = get or (lambda u, **kw: httpx.get(u, timeout=30.0, **kw))

    def start() -> str:
        """A test id from staging, asking a few times: it deploys and sleeps."""
        why = "no answer"
        for attempt in range(START_TRIES):
            if attempt:
                sleep(TEST_POLL_S)
            try:
                answer = post(f"{url}/api/hermes/tests", json={"hermes_ref": ref}, headers=headers)
            except Exception as exc:  # noqa: BLE001 - unreachable is not a verdict
                why = f"{type(exc).__name__}: {exc}"
                continue
            if answer.status_code in (200, 202):
                found = (answer.json().get("test") or {}).get("id")
                if found:
                    return str(found)
                why = "it started no test"
                continue
            why = f"it answered {answer.status_code} {answer.text[:300]}"
        raise StagingUnavailable(f"staging could not be asked to test it: {why}")

    test_id = start()
    deadline = time.monotonic() + timeout_s
    misses = 0
    restarts = 0
    while time.monotonic() < deadline:
        sleep(TEST_POLL_S)
        try:
            answer = get(f"{url}/api/hermes/tests/{test_id}", headers=headers)
        except Exception as exc:  # noqa: BLE001 - staging deploys; keep asking a while
            misses += 1
            if misses > 20:
                raise StagingUnavailable(f"staging stopped answering: {exc}") from exc
            continue
        if answer.status_code != 200:
            misses += 1
            if misses > 20:
                raise StagingUnavailable(f"staging answered {answer.status_code}")
            continue
        misses = 0
        test = answer.json().get("test") or {}
        if test.get("state") == "passed":
            return True, test.get("detail") or "passed on staging"
        if test.get("state") == "failed":
            why = str(test.get("error") or test.get("detail") or "failed on staging")
            # Staging deploys on every merge, and a deploy ends the test it was
            # running; or it was busy. Neither is a verdict on the Hermes.
            if why.startswith((RESTARTED, NO_VERDICT)):
                if restarts < TEST_RESTARTS:
                    restarts += 1
                    test_id = start()
                    continue
                raise StagingUnavailable(why)
            return False, why
    raise StagingUnavailable(f"staging had no verdict after {timeout_s / 60:.0f} minutes")


def test_token_matches(authorization: str | None) -> bool:
    """Whether a request carries the shared Hermes-test token."""
    expected = (os.environ.get(TEST_TOKEN_ENV) or "").strip()
    scheme, _, given = (authorization or "").partition(" ")
    if not expected or scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(given.strip().encode(), expected.encode())


# --- staging's side ----------------------------------------------------------------


def test_agents(store: FleetStore, env: Mapping[str, str] | None = None) -> list[Box]:
    """The agents a Hermes test moves, from `FLOTTA_RELEASE_TEST_AGENTS`."""
    source = os.environ if env is None else env
    wanted = [p.strip() for p in (source.get(TEST_AGENTS_ENV) or "").split(",") if p.strip()]
    boxes = [b for b in store.list_boxes() if not is_terminal("box", b.status)]
    found: list[Box] = []
    for name in wanted:
        for box in boxes:
            # A client's agent is stored under its address already; the
            # operator's own under its bare name, `eng-a--default--default`.
            hit = name in (box.id, box.name, f"{box.name}--{box.client}--{box.org}")
            if hit and box.runtime == "hermes" and box not in found:
                found.append(box)
    return found


def start_hermes_test(
    store: FleetStore,
    ref: str,
    *,
    store_factory: Callable[[], FleetStore],
    hooks: Hooks | None = None,
) -> Any:
    """Start trying `ref` here, or join the test of it already running."""
    running = store.active_hermes_test(ref)
    if running is not None:
        return running
    test = store.start_hermes_test(ref)
    hooks = hooks or Hooks()

    def work() -> None:
        run_hermes_test(test.id, store_factory=store_factory, hooks=hooks)

    (hooks.spawn or _spawn)(work, f"hermes-test-{ref}")
    return test


def run_hermes_test(
    test_id: str,
    *,
    store_factory: Callable[[], FleetStore],
    hooks: Hooks | None = None,
    sleep: Callable[[float], None] = time.sleep,
    put_to_sleep: Callable[[FleetStore, Box], None] | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Build `ref`, move the test agents onto it, and have each answer. Never raises."""
    hooks = hooks or Hooks()
    store = store_factory()
    try:
        test = store.get_hermes_test(test_id)
        if test is None:
            return
        try:
            _hermes_test(store, test, hooks=hooks, sleep=sleep, put_to_sleep=put_to_sleep, env=env)
        except Exception as exc:  # noqa: BLE001 - a test that broke did not pass
            _log.warning("hermes test %s broke: %s: %s", test_id, type(exc).__name__, exc)
            store.update_hermes_test(test_id, state="failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        store.close()


def _hermes_test(
    store: FleetStore,
    test: Any,
    *,
    hooks: Hooks,
    sleep: Callable[[float], None],
    put_to_sleep: Callable[[FleetStore, Box], None] | None,
    env: Mapping[str, str] | None,
) -> None:
    from flotta.store import UpgradeBusyError
    from flotta.upgrades import ImageNotStaged, UpgradeRefused, request

    ref = test.hermes_ref
    agents = test_agents(store, env)
    if not agents:
        store.update_hermes_test(
            test.id,
            state="failed",
            error=f"{NO_VERDICT}: no test agents here. Set {TEST_AGENTS_ENV} to the agents a "
            "test may move",
        )
        return

    def wait_for(busy: Callable[[], bool], what: str) -> bool:
        """Wait while staging's own work holds what the test needs. Whether it let go."""
        deadline = time.monotonic() + TEST_BUSY_WAIT_S
        while busy():
            if time.monotonic() > deadline:
                store.update_hermes_test(
                    test.id,
                    state="failed",
                    error=f"{NO_VERDICT}: {what} for {TEST_BUSY_WAIT_S / 60:.0f} minutes",
                )
                return False
            sleep(TEST_STEP_S)
        return True

    commit = current_commit()
    image = image_for(store, ref, commit)
    if image is None:
        if not wait_for(
            lambda: store.active_build() is not None, "another update was building here"
        ):
            return
        try:
            build = store.start_build(ref, commit=commit, requested_by=HERMES_TEST_BY)
        except BuildInProgressError as exc:
            store.update_hermes_test(test.id, state="failed", error=f"{NO_VERDICT}: {exc}")
            return
        try:
            image = (hooks.build or _build_image)(ref)
        except Exception as exc:  # noqa: BLE001
            store.finish_build(build.id, error=f"building Hermes {ref} failed: {exc}")
            store.update_hermes_test(
                test.id, state="failed", error=f"Hermes {ref} did not build here: {exc}"
            )
            return
        store.finish_build(build.id, image=image)

    store.update_hermes_test(
        test.id, state="upgrading", image=image, detail=f"moving {_names(agents)} onto it"
    )
    lull = put_to_sleep or _put_to_sleep
    ids: list[str] = []
    for box in agents:
        # Staging's own check upgrades the same agent on every merge: wait for
        # that to end rather than count it against this Hermes.
        if not wait_for(
            lambda b=box: (o := store.open_upgrade(b.id)) is not None and o.image != image,
            f"{box.name} was being moved onto another image",
        ):
            return
        try:
            upgrade, _ = request(
                store, box.id, image=image, requested_by=HERMES_TEST_BY, reason="test"
            )
        except (UpgradeBusyError, UpgradeRefused, ImageNotStaged) as exc:
            store.update_hermes_test(test.id, state="failed", error=f"{NO_VERDICT}: {exc}")
            return
        ids.append(upgrade.id)
        lull(store, box)
    store.update_hermes_test(test.id, upgrade_ids=ids)

    deadline = time.monotonic() + TEST_UPGRADE_TIMEOUT_S
    while True:
        upgrades = [store.get_upgrade(i) for i in ids]
        if all(u is not None and u.state in UPGRADE_FINISHED for u in upgrades):
            break
        if time.monotonic() > deadline:
            store.update_hermes_test(
                test.id,
                state="failed",
                error=f"the test agents were not moved within {TEST_UPGRADE_TIMEOUT_S / 60:.0f} "
                "minutes",
            )
            return
        for box, upgrade in zip(agents, upgrades, strict=True):
            # A test agent woken by somebody else goes back to sleep: it is staging's.
            if upgrade is not None and upgrade.state == "queued" and upgrade.waiting == "awake":
                current = store.get_box(box.id)
                if current is not None:
                    lull(store, current)
        sleep(TEST_STEP_S)

    bad = [u for u in upgrades if u is not None and u.state != "done"]
    if bad:
        why = "; ".join(f"{u.state}: {u.error or u.detail or 'no reason given'}" for u in bad)
        store.update_hermes_test(test.id, state="failed", error=f"Hermes {ref} on staging: {why}")
        return

    store.update_hermes_test(test.id, state="replying", detail="asking each test agent a question")
    for box in agents:
        run = store.create_run(box.id, TEST_PROMPT, trigger_kind="api")
        deadline = time.monotonic() + TEST_REPLY_TIMEOUT_S
        while True:
            found = store.get_run(run.id)
            if found is not None and found.status not in ("pending", "running"):
                break
            if time.monotonic() > deadline:
                store.update_hermes_test(
                    test.id, state="failed", error=f"{box.name} did not answer on Hermes {ref}"
                )
                return
            sleep(TEST_STEP_S)
        if found.status != "done" or TEST_WORD not in (found.output or ""):
            store.update_hermes_test(
                test.id,
                state="failed",
                error=(
                    f"{box.name} on Hermes {ref} ended its question {found.status}: "
                    f"{(found.output or found.error_class or '')[:200]}"
                ),
            )
            return

    # Staging runs the newest Hermes first: its next deploy builds and checks it.
    set_fleet_hermes_ref(store, ref)
    store.update_hermes_test(
        test.id,
        state="passed",
        detail=(
            f"{_names(agents)} moved onto Hermes {ref} while asleep, checked themselves and "
            "answered a question"
        ),
    )


def fleet_image(store: FleetStore) -> str | None:
    """The image new agents start from: the fleet's Hermes at this commit.

    Not merely the newest release: one agent's update, or a staging test,
    releases an image no rollout has passed yet, and a new agent should start
    where the fleet is, not where one agent is being tried.
    """
    try:
        return image_for(store, fleet_hermes_ref(store), current_commit())
    except Exception:  # noqa: BLE001 - the newest release is the answer then
        return None


def _names(boxes: list[Box]) -> str:
    return ", ".join(b.name for b in boxes)


def _put_to_sleep(store: FleetStore, box: Box) -> None:
    from flotta.provision import stop_box

    if box.status != "running":
        return
    try:
        stop_box(box.id, store=store, reason="asked")
    except Exception as exc:  # noqa: BLE001 - it waits, and the next look tries again
        _log.warning("could not put test agent %s to sleep: %s", box.name, exc)


# --- automatic updates ---------------------------------------------------------------


def auto_update(
    store: FleetStore,
    *,
    store_factory: Callable[[], FleetStore],
    now: float | None = None,
    hooks: Hooks | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Keep agents whose automatic updates are on up to date. A loop job."""
    from flotta.provision import _same_image
    from flotta.upgrades import request

    global _last_auto
    moment = time.monotonic() if now is None else now
    with _lock:
        if not force and moment - _last_auto < AUTO_EVERY_S:
            return []
        _last_auto = moment

    platform = auto_on(store)
    boxes = [
        b
        for b in store.list_boxes()
        if not is_terminal("box", b.status) and b.status != "provisioning" and b.runtime == "hermes"
    ]
    auto = [b for b in boxes if follows_auto(b, platform)]
    if not auto:
        return []

    ref = target_ref(store)
    commit = current_commit()
    image = image_for(store, ref, commit)
    if image is None:
        # One that failed, or that the operator stopped, is not started again
        # by itself: Stop has to stick.
        if store.active_build() is None and store.ended_build_for(ref, commit) is None:
            try:
                ensure(
                    store,
                    after={"auto": True},
                    store_factory=store_factory,
                    requested_by="automatic",
                    ref=ref,
                    hooks=hooks,
                )
                return [{"started": ref}]
            except UpdateRefused as exc:
                _log.info("automatic update waits: %s", exc)
        return []

    # One that failed on this image stops the rest: the canary rule.
    ended = store.list_upgrades(states=tuple(UPGRADE_FINISHED), limit=10_000)
    if any(u.image == image and u.state in ("rolled_back", "failed") for u in ended):
        return []

    def wants(box: Box) -> bool:
        if store.open_upgrade(box.id) is not None:
            return False
        last = store.last_finished_upgrade(box.id)
        if last is not None and last.image == image:
            return False
        return not (box.seen_image and _same_image(box.seen_image, image))

    def queue(box: Box, canary: bool) -> None:
        # One agent that cannot be queued now (busy, or the image not yet
        # staged) is asked again next time, and does not stop the others.
        try:
            upgrade, _ = request(
                store, box.id, image=image, requested_by="automatic", reason="automatic"
            )
        except Exception as exc:  # noqa: BLE001
            _log.info("automatic update of %s waits: %s", box.name, exc)
            return
        queued.append({"box_id": box.id, "upgrade_id": upgrade.id, "canary": canary})

    own = [b for b in auto if b.org == DEFAULT_ORG]
    clients = [b for b in auto if b.org != DEFAULT_ORG]
    queued: list[dict[str, Any]] = []
    for box in own:
        if wants(box):
            queue(box, True)
    # A client's agent moves only onto an image one of the operator's own has
    # run: moved onto it and passed its check, or running it already. No own
    # agent on it yet, and the clients wait: the canary rule `start_rollout`
    # holds the whole-fleet button to.
    every_own = [b for b in boxes if b.org == DEFAULT_ORG]
    passed = {u.box_id for u in ended if u.image == image and u.state == "done"}
    proven = any(
        b.id in passed or (b.seen_image and _same_image(b.seen_image, image)) for b in every_own
    )
    own_moving = any((u := store.open_upgrade(b.id)) is not None and u.image == image for b in own)
    if proven and not own_moving:
        for box in clients:
            if wants(box):
                queue(box, False)
    # Every automatic agent through: this Hermes is the fleet's now, and the
    # next deploy builds new agents' image at it.
    through = all(
        not wants(b)
        and store.open_upgrade(b.id) is None
        and b.seen_image
        and _same_image(b.seen_image, image)
        for b in auto
    )
    if not queued and through:
        set_fleet_hermes_ref(store, ref)
    return queued


#: How long what an agent was seen running is trusted, and how many are looked
#: at per sweep: one flyctl call each.
SEEN_FRESH_S = 6 * 3600.0
SEEN_PER_SWEEP = 3


def note_unseen(
    store: FleetStore, *, peek: Callable[[Box], str | None] | None = None, now: float | None = None
) -> list[str]:
    """Learn what a few agents run, those never seen first (a loop job).

    The update card counts agents up to date from what each was last seen
    running; an agent nobody opened and nothing upgraded would otherwise be
    counted as behind for good.
    """
    from datetime import UTC, datetime

    if peek is None and not (os.environ.get("FLOTTA_FLY_APP") or "").strip():
        # No fleet configured to ask (a test, or a laptop): nothing is called.
        return []
    moment = datetime.now(UTC).timestamp() if now is None else now

    def age(box: Box) -> float:
        if not box.seen_image or not box.seen_image_at:
            return float("inf")
        try:
            return moment - datetime.fromisoformat(box.seen_image_at).timestamp()
        except ValueError:
            return float("inf")

    boxes = [
        b
        for b in store.list_boxes()
        if not is_terminal("box", b.status)
        and b.status != "provisioning"
        and b.runtime == "hermes"
        and b.endpoint
        and age(b) > SEEN_FRESH_S
    ]
    boxes.sort(key=age, reverse=True)
    seen: list[str] = []
    for box in boxes[:SEEN_PER_SWEEP]:
        image = (peek or _peek)(box)
        if image:
            store.note_box_image(box.id, image)
            seen.append(box.id)
    return seen


def _peek(box: Box) -> str | None:
    from flotta.backend import backend_for
    from flotta.provision import _peek_image

    try:
        return _peek_image(backend_for(box.endpoint), box.endpoint)
    except Exception:  # noqa: BLE001 - not known is an answer
        return None


def interrupt(store: FleetStore) -> None:
    """A control plane starting: close what the last one was doing on its threads."""
    reason = f"{RESTARTED} while this ran; start it again"
    store.interrupt_builds(reason)
    store.interrupt_hermes_tests(reason)


# --- what the web app reads ------------------------------------------------------------


def _scope(after: Mapping[str, Any] | None) -> str:
    after = after or {}
    if after.get("all"):
        return "all"
    if after.get("boxes"):
        return "agents"
    if after.get("auto"):
        return "automatic"
    return "build"


def build_view(store: FleetStore, build: Build | None) -> dict[str, Any] | None:
    if build is None:
        return None
    names = {b.id: b.name for b in store.list_boxes()}
    boxes = [str(b) for b in (build.after or {}).get("boxes") or []]
    return {
        "id": build.id,
        "hermes_ref": build.hermes_ref,
        "stage": build.status,
        "scope": _scope(build.after),
        "agents": [{"box_id": b, "name": names.get(b)} for b in boxes],
        "test_state": build.test_state,
        "tested": build.tested,
        "image": build.image,
        "error": build.error,
        "started_at": build.started_at,
        "finished_at": build.finished_at,
    }


def _counts(upgrades: list[Any]) -> dict[str, int]:
    return {
        "total": len(upgrades),
        "done": sum(1 for u in upgrades if u.state == "done"),
        "moving": sum(1 for u in upgrades if u.state in UPGRADE_OPEN and u.state != "queued"),
        "waiting": sum(1 for u in upgrades if u.state == "queued"),
        "failed": sum(1 for u in upgrades if u.state in ("rolled_back", "failed")),
    }


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def starting() -> dict[str, str] | None:
    """An update of every agent this process is starting, if any (FLOTTA-326)."""
    with _starting_lock:
        for ref, since in _starting.items():
            return {"hermes_ref": ref, "since": since}
    return None


def automatic_view(store: FleetStore, ref: str, commit: str | None) -> dict[str, Any] | None:
    """Automatic updates onto the newest image, while any is still open.

    They are one request per agent, not a rollout, so without this the card
    said nothing while they ran (FLOTTA-326). Each agent counts once: its
    newest automatic request onto that image.
    """
    image = image_for(store, ref, commit)
    if image is None:
        return None
    newest: dict[str, Any] = {}
    for upgrade in store.list_upgrades(limit=10_000):
        if upgrade.reason == "automatic" and upgrade.image == image:
            newest[upgrade.box_id] = upgrade
    upgrades = list(newest.values())
    if not any(u.state in UPGRADE_OPEN for u in upgrades):
        return None
    return {"hermes_ref": ref, "image": image, **_counts(upgrades)}


def rollout_view(store: FleetStore, rollout: Any) -> dict[str, Any] | None:
    if rollout is None:
        return None
    upgrades = store.list_upgrades(rollout_id=rollout.id, limit=10_000)
    return {
        "id": rollout.id,
        "hermes_ref": rollout.hermes_ref,
        "image": rollout.image,
        "state": rollout.state,
        "error": rollout.error,
        "created_at": rollout.created_at,
        "finished_at": rollout.finished_at,
        "own": _counts([u for u in upgrades if u.canary]),
        "clients": _counts([u for u in upgrades if not u.canary]),
    }


def is_current(image: str | None, ref: str, commit: str | None) -> bool | None:
    """Whether `image` is up to date; `None` when it cannot say."""
    from flotta.box.image import image_origin, same_hermes

    origin = image_origin(image) if image else None
    if origin is None or not commit:
        return None
    return same_hermes(origin.hermes_ref, ref) and origin.commit == commit.strip()[:12].lower()


def summary(store: FleetStore) -> dict[str, Any]:
    """Everything HQ's update card says, in one read."""
    from flotta.box.image import image_origin

    latest, unavailable = latest_hermes()
    fleet = fleet_hermes_ref(store)
    ref = latest or fleet
    commit = current_commit()
    platform = auto_on(store)
    boxes = [
        b
        for b in store.list_boxes()
        if not is_terminal("box", b.status) and b.status != "provisioning" and b.runtime == "hermes"
    ]
    current = sum(1 for b in boxes if is_current(b.seen_image, ref, commit))
    runs: dict[str, int] = {}
    for box in boxes:
        origin = image_origin(box.seen_image) if box.seen_image else None
        key = origin.hermes_ref if origin else "unknown"
        runs[key] = runs.get(key, 0) + 1
    active = store.active_build()
    builds = store.list_builds(limit=10)
    rollout = store.active_rollout()
    if rollout is None:
        recent = store.list_rollouts(limit=1)
        rollout = recent[0] if recent else None
    return {
        "fleet_hermes": fleet,
        "latest": latest,
        "latest_unavailable": unavailable,
        "target": ref,
        "commit": (commit or "")[:12] or None,
        "auto": platform,
        # Whether a new Hermes is tried on a staging agent before any agent
        # here moves: HQ promises that only when it is so.
        "staging": _staging() is not None,
        "agents": {
            "total": len(boxes),
            "up_to_date": current,
            "automatic": sum(1 for b in boxes if follows_auto(b, platform)),
            "hermes": runs,
        },
        "current": build_view(store, active),
        "starting": starting(),
        "automatic": automatic_view(store, ref, commit),
        "rollout": rollout_view(store, rollout),
        "history": [build_view(store, b) for b in builds],
    }


def agent_view(store: FleetStore, box: Box, running: str | None) -> dict[str, Any]:
    """One agent's update line: what it runs, the newest, and what is happening."""
    from flotta.box.image import image_origin
    from flotta.upgrades import upgrade_dict

    latest, _ = latest_hermes()
    ref = latest or fleet_hermes_ref(store)
    commit = current_commit()
    origin = image_origin(running) if running else None
    platform = auto_on(store)
    active = store.active_build()
    building = None
    if active is not None:
        after = active.after or {}
        if after.get("all") or box.id in (after.get("boxes") or []):
            building = build_view(store, active)
    last = store.last_finished_upgrade(box.id)
    stopped = _stopped_before(store, box, after=last.finished_at if last else None)
    current = is_current(running, ref, commit)
    behind = None
    if current is False and origin is not None:
        from flotta.box.image import same_hermes

        behind = "flotta" if same_hermes(origin.hermes_ref, ref) else "hermes"
    return {
        "hermes": origin.hermes_ref if origin else None,
        "latest": ref,
        "up_to_date": current,
        "behind": behind,
        "auto": box.auto_update,
        "auto_platform": platform,
        "auto_effective": follows_auto(box, platform),
        "building": building,
        "stopped": build_view(store, stopped),
        "pending": upgrade_dict(store.open_upgrade(box.id)),
        "last": upgrade_dict(last),
    }


def _stopped_before(store: FleetStore, box: Box, *, after: str | None) -> Build | None:
    """The newest update meant for `box` that failed before reaching it.

    A build that fails (a staging test, the image) never queues an upgrade, so
    the agent's own history says nothing; without this its page would show the
    same button again with no word about the click. Only one newer than the
    agent's last finished upgrade, which is the more recent news otherwise.
    """
    for build in store.list_builds(limit=10):
        if build.status not in ("failed", "canceled") or not build.finished_at:
            continue
        aimed = build.after or {}
        if not (aimed.get("all") or box.id in (aimed.get("boxes") or [])):
            continue
        if after is not None and build.finished_at <= after:
            return None
        return build
    return None
