"""Upgrades that a client never notices (FLOTTA-319).

An upgrade used to be a thread that re-imaged the agent at once. That restarted
an agent in the middle of a client's conversation, a second click raced the
first, a repair raced both, a Fly timeout was recorded as a failure although
the update landed (FLOTTA-177), and a control-plane deploy lost whatever was
in flight. Now an upgrade is a **request** (`upgrades`), and this module is
what the reconcile loop does with requests each sweep:

1. **Only while the agent sleeps.** A request for an agent that is awake waits
   (`waiting = "awake"`) and is applied within a sweep of it going to sleep.
   One that never sleeps waits, and HQ says since when. Nothing is forced.
2. **One change to a machine at a time.** The worker holds the agent's lease
   (`provision.machine_change`) from before it looks until the agent is asleep
   again, so a repair, a resize or a wake waits for it, or is told why not.
3. **A snapshot first**, of the volume that is the agent's memory.
4. **Then it checks.** The agent is booted on the new image and runs
   `flotta.box.selfcheck`: Hermes serves, its conversations and memory read
   back, and the gateway resumes its newest conversation. No model is called.
5. **Or it goes back.** A failed check moves the agent back onto the image it
   ran before and checks that Hermes serves there; the request ends
   `rolled_back`, with the reason. If even that fails it ends `failed`, naming
   the snapshot to restore from.
6. **The outcome is the machine's.** After an error the worker waits for the
   machine to settle and reads what it runs.

A **rollout** is every agent onto one image. The operator's own agents (the
default org) are its canary: client agents wait until every one of those has
passed, and an agent that does not pass stops it.

**Staging first.** Where `$FLOTTA_IMAGES_STAGED_IN` names a repository (set on
production), an image is accepted only if its tag says which commit it was
built from (`flotta.box.image.image_label`), that commit's `staging` status on
GitHub is `success`, and it carries the Hermes this control plane pins.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from flotta.auth import DEFAULT_ORG
from flotta.backend import Backend, BackendError, NotSupported
from flotta.backend import pause as _pause
from flotta.store import (
    UPGRADE_FINISHED,
    UPGRADE_IN_FLIGHT,
    BuildInProgressError,
    FleetStore,
    Rollout,
    Upgrade,
    UpgradeBusyError,
    is_terminal,
)

_log = logging.getLogger(__name__)

#: How many times a request is tried before it ends `failed`: Fly has bad minutes.
MAX_ATTEMPTS = 3
#: Upgrades one control plane applies at once.
MAX_WORKERS = 2
#: Where the staging gate is switched on: the repository whose commits carry a
#: `staging` status. Set on production only.
STAGED_IN_ENV = "FLOTTA_IMAGES_STAGED_IN"
#: How long a commit's staging status is remembered.
STAGED_CACHE_S = 600.0

EVENT_REQUESTED = "upgrade_requested"
EVENT_DONE = "reimaged"
EVENT_ROLLED_BACK = "upgrade_rolled_back"
EVENT_FAILED = "upgrade_failed"
EVENT_CANCELED = "upgrade_canceled"

#: Upgrade ids a worker in this process is applying.
_running: set[str] = set()
_running_lock = threading.Lock()


class ImageNotStaged(Exception):
    """Production was asked for an image staging has not run and passed."""


class UpgradeRefused(Exception):
    """This agent cannot be upgraded at all: gone, still being made, or its own image."""


# --- asking ------------------------------------------------------------------


def request(
    store: FleetStore,
    box_id: str,
    *,
    image: str | None = None,
    requested_by: str | None = None,
    reason: str = "requested",
    rollout_id: str | None = None,
    canary: bool = False,
    held: bool = False,
) -> tuple[Upgrade, bool]:
    """Ask for an agent to move onto `image` (the fleet's, when None).

    Raises `UpgradeRefused` for an agent that can never be upgraded,
    `ImageNotStaged` for an image production may not use, and the store's
    `UpgradeBusyError` while another image is being applied to it.
    """
    from flotta.provision import _fleet_image

    box = store.get_box(box_id)
    if box is None:
        raise UpgradeRefused(f"no agent with id {box_id!r}")
    if is_terminal("box", box.status):
        raise UpgradeRefused(f"{box.name} is {box.status}; there is no machine left to re-image")
    if box.runtime != "hermes":
        raise UpgradeRefused(
            f"{box.name} runs its own image; change it with PUT /api/boxes/{{id}}/image"
        )
    if box.status == "provisioning":
        raise UpgradeRefused(f"{box.name} is still being created; wait for it to settle")
    target = (image or "").strip() or _fleet_image()
    if not target:
        raise UpgradeRefused(
            "no image to upgrade to. Pass one explicitly or set $FLOTTA_FLY_IMAGE on the "
            "control plane."
        )
    check_staged(target)
    upgrade, created = store.request_upgrade(
        box.id,
        org_id=box.org,
        image=target,
        reason=reason,
        requested_by=requested_by,
        rollout_id=rollout_id,
        canary=canary,
        waiting="canary" if held else None,
    )
    if created:
        store.add_event(
            "box",
            box.id,
            EVENT_REQUESTED,
            {"upgrade_id": upgrade.id, "to": target, "reason": reason, "rollout_id": rollout_id},
        )
    return upgrade, created


def cancel(store: FleetStore, box_id: str, *, by: str | None = None) -> Upgrade | None:
    """Call back the agent's queued request. One being applied cannot be."""
    current = store.open_upgrade(box_id)
    if current is None:
        return None
    if current.state in UPGRADE_IN_FLIGHT:
        raise UpgradeBusyError(
            f"the upgrade to {current.image} is being applied ({current.state}) and cannot be "
            "called back halfway",
            current,
        )
    if not store.claim_upgrade(current.id, from_states=("queued",), to_state="canceled"):
        return store.get_upgrade(current.id)
    done = store.update_upgrade(
        current.id, state="canceled", detail=f"canceled by {by or 'someone'}"
    )
    store.add_event("box", box_id, EVENT_CANCELED, {"upgrade_id": current.id, "by": by})
    return done


# --- the staging gate ----------------------------------------------------------

_staged_cache: dict[str, tuple[float, str]] = {}


def check_staged(
    image: str,
    *,
    env: dict[str, str] | None = None,
    status_of: Callable[[str, str], str] | None = None,
) -> None:
    """Refuse an image staging has not passed, where the gate is on."""
    from flotta.box.image import image_origin

    source = env if env is not None else os.environ
    repo = (source.get(STAGED_IN_ENV) or "").strip()
    if not repo:
        return
    origin = image_origin(image)
    if origin is None:
        raise ImageNotStaged(
            f"{image} does not say which commit it was built from, so nothing shows staging "
            "ran it. Images released by production.yml and by HQ's Hermes update do."
        )
    # Which Hermes is not asked here (FLOTTA-320): a Hermes this fleet has not
    # run is tried on staging by `flotta.releases` before it is built at all,
    # so nobody changes a pin in a pull request to update an agent.
    state = (status_of or _staging_status)(repo, origin.commit)
    if state != "success":
        raise ImageNotStaged(
            f"{image} was built from {origin.commit}, whose staging check is "
            f"{state or 'missing'}; production takes only an image staging has passed"
        )


def _staging_status(repo: str, commit: str) -> str:
    """The newest `staging` status of `commit` on GitHub: success, failure, pending or ''."""
    from flotta.github import GITHUB_TOKEN_ENV, _httpx_get_json

    now = time.monotonic()
    cached = _staged_cache.get(f"{repo}@{commit}")
    if cached and now - cached[0] < STAGED_CACHE_S and cached[1] == "success":
        return cached[1]
    headers = {"Accept": "application/vnd.github+json"}
    token = (os.environ.get(GITHUB_TOKEN_ENV) or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        code, body = _httpx_get_json(
            f"https://api.github.com/repos/{repo}/commits/{commit}/status",
            headers=headers,
            timeout_s=10.0,
        )
    except Exception as exc:  # noqa: BLE001 - closed, not open, when GitHub cannot say
        raise ImageNotStaged(
            f"could not ask GitHub whether staging passed {commit}: {exc}"
        ) from exc
    if code != 200 or not isinstance(body, dict):
        raise ImageNotStaged(f"GitHub answered {code} for {commit}'s staging status")
    state = ""
    for status in body.get("statuses") or []:
        if isinstance(status, dict) and status.get("context") == "staging":
            state = str(status.get("state") or "")
            break
    _staged_cache[f"{repo}@{commit}"] = (now, state)
    return state


# --- every agent ---------------------------------------------------------------


def start_rollout(
    store: FleetStore,
    *,
    image: str,
    hermes_ref: str | None = None,
    build_id: str | None = None,
    requested_by: str | None = None,
    backend: Backend | None = None,
) -> tuple[Rollout, list[dict[str, Any]]]:
    """Queue every agent onto `image`, the operator's own first.

    Agents already on it are left alone. Returns the rollout and what happened
    to each agent. Raises `UpgradeRefused` when there is no agent of the
    operator's own to try the image on first.
    """
    from flotta.provision import _peek_image, _resolve_backend, _same_image

    check_staged(image)
    canaries: list[Any] = []
    clients: list[Any] = []
    report: list[dict[str, Any]] = []
    for box in store.list_boxes():
        if is_terminal("box", box.status) or box.status == "provisioning":
            continue
        if box.runtime != "hermes":
            report.append({"box_id": box.id, "box": box.name, "skipped": "own_image"})
            continue
        runs = None
        if box.endpoint:
            try:
                runs = _peek_image(_resolve_backend(box, backend), box.endpoint)
            except Exception:  # noqa: BLE001 - unknown is queued, and the worker looks again
                runs = None
        if runs and _same_image(runs, image):
            report.append({"box_id": box.id, "box": box.name, "skipped": "already_current"})
            continue
        (canaries if box.org == DEFAULT_ORG else clients).append(box)

    own = [b for b in store.list_boxes() if b.org == DEFAULT_ORG and b.runtime == "hermes"]
    live_own = [b for b in own if not is_terminal("box", b.status)]
    if not live_own and clients:
        raise UpgradeRefused(
            "there is no agent of your own to try this image on first. Create one in your own "
            "agency, then update every agent."
        )
    rollout = store.start_rollout(
        image, hermes_ref=hermes_ref, build_id=build_id, requested_by=requested_by
    )
    for box, canary in [(b, True) for b in canaries] + [(b, False) for b in clients]:
        try:
            upgrade, _ = request(
                store,
                box.id,
                image=image,
                requested_by=requested_by,
                reason="rollout",
                rollout_id=rollout.id,
                canary=canary,
                held=not canary,
            )
            report.append(
                {"box_id": box.id, "box": box.name, "upgrade_id": upgrade.id, "canary": canary}
            )
        except (UpgradeBusyError, UpgradeRefused) as exc:
            report.append({"box_id": box.id, "box": box.name, "skipped": str(exc)})
    if not canaries:
        _release_clients(store, rollout)
    return rollout, report


def _release_clients(store: FleetStore, rollout: Rollout) -> None:
    store.set_rollout_state(rollout.id, "rolling")
    for upgrade in store.list_upgrades(rollout_id=rollout.id, states=("queued",)):
        if upgrade.waiting == "canary":
            store.update_upgrade(upgrade.id, waiting=None)


def _advance_rollout(store: FleetStore) -> None:
    rollout = store.active_rollout()
    if rollout is None:
        return
    upgrades = store.list_upgrades(rollout_id=rollout.id, limit=10_000)
    bad = [u for u in upgrades if u.state in ("rolled_back", "failed")]
    if bad:
        first = bad[0]
        box = store.get_box(first.box_id)
        why = f"{box.name if box else first.box_id} did not pass: {first.error or first.state}"
        for upgrade in upgrades:
            if upgrade.state == "queued":
                store.update_upgrade(
                    upgrade.id, state="canceled", detail=f"the rollout stopped: {why}"
                )
        store.set_rollout_state(rollout.id, "failed", error=why[:500])
        return
    if rollout.state == "canary":
        canary = [u for u in upgrades if u.canary]
        if all(u.state in UPGRADE_FINISHED for u in canary):
            _release_clients(store, rollout)
        return
    if all(u.state in UPGRADE_FINISHED for u in upgrades):
        store.set_rollout_state(rollout.id, "done")
        # Every agent through: the fleet's Hermes is this one now (FLOTTA-320),
        # and the next deploy builds new agents' image at it.
        if rollout.hermes_ref:
            from flotta.releases import set_fleet_hermes_ref

            set_fleet_hermes_ref(store, rollout.hermes_ref)


# --- the loop's part -------------------------------------------------------------


def advance(
    store: FleetStore,
    *,
    backend: Backend | None = None,
    store_factory: Callable[[], FleetStore] | None = None,
    start: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """One sweep: take back stranded requests, move the rollout on, start what may start.

    `start` runs a request (a worker thread by default, with a fresh store from
    `store_factory`); tests pass one that applies it there and then.
    """
    _recover(store)
    _advance_rollout(store)
    outcomes: list[dict[str, Any]] = []
    for upgrade in store.list_upgrades(states=("queued",), limit=500):
        if upgrade.waiting == "canary":
            continue
        box = store.get_box(upgrade.box_id)
        if box is None or is_terminal("box", box.status):
            store.update_upgrade(upgrade.id, state="canceled", detail="the agent is gone")
            continue
        why = _why_not_now(store, box)
        if why is not None:
            if upgrade.waiting != why:
                store.update_upgrade(upgrade.id, waiting=why)
            outcomes.append({"upgrade_id": upgrade.id, "box": box.name, "waiting": why})
            continue
        with _running_lock:
            if upgrade.id in _running or len(_running) >= MAX_WORKERS:
                continue
            _running.add(upgrade.id)
        try:
            (start or _thread_starter(store_factory, backend))(upgrade.id)
        except Exception:  # noqa: BLE001
            with _running_lock:
                _running.discard(upgrade.id)
            raise
        outcomes.append({"upgrade_id": upgrade.id, "box": box.name, "started": True})
    return outcomes


def _why_not_now(store: FleetStore, box: Any) -> str | None:
    """Why this agent's upgrade cannot start this sweep, or None if it can."""
    if box.status == "running":
        return "awake"
    if box.status == "paused":
        return "paused"
    if box.status != "stopped":
        return box.status
    if store.current_lease(box.id) is not None:
        return "busy"
    return None


def _thread_starter(
    store_factory: Callable[[], FleetStore] | None, backend: Backend | None
) -> Callable[[str], None]:
    def start(upgrade_id: str) -> None:
        def work() -> None:
            inner = store_factory() if store_factory else None
            try:
                if inner is None:
                    raise RuntimeError("no store to apply an upgrade with")
                apply(upgrade_id, store=inner, backend=backend)
            except Exception as exc:  # noqa: BLE001
                _log.warning("upgrade %s stopped: %s: %s", upgrade_id, type(exc).__name__, exc)
            finally:
                with _running_lock:
                    _running.discard(upgrade_id)
                if inner is not None:
                    inner.close()

        threading.Thread(target=work, name=f"upgrade-{upgrade_id}", daemon=True).start()

    return start


def _recover(store: FleetStore) -> None:
    """A request left mid-way by a control plane that died is tried again.

    Its lease has expired by then (`MACHINE_LEASE_TTL_S`), so nothing else is
    changing that machine. The next attempt starts by reading what it runs.
    """
    for upgrade in store.list_upgrades(states=UPGRADE_IN_FLIGHT, limit=500):
        with _running_lock:
            if upgrade.id in _running:
                continue
        lease = store.current_lease(upgrade.box_id)
        if lease is not None and lease.holder == _holder(upgrade.id):
            continue
        _retry(store, upgrade, f"interrupted while {upgrade.state}; the control plane restarted")


def _holder(upgrade_id: str) -> str:
    return f"upgrade:{upgrade_id}"


def _retry(store: FleetStore, upgrade: Upgrade, why: str) -> Upgrade:
    attempts = upgrade.attempts + 1
    if attempts >= MAX_ATTEMPTS:
        return _fail(store, upgrade, f"{why} (tried {attempts} times)", attempts=attempts)
    return store.update_upgrade(
        upgrade.id, state="queued", waiting="retry", attempts=attempts, detail=why[:1000]
    )


def _fail(store: FleetStore, upgrade: Upgrade, why: str, *, attempts: int | None = None) -> Upgrade:
    fields: dict[str, Any] = {"state": "failed", "error": why[:1000]}
    if attempts is not None:
        fields["attempts"] = attempts
    done = store.update_upgrade(upgrade.id, **fields)
    store.add_event(
        "box",
        upgrade.box_id,
        EVENT_FAILED,
        {
            "upgrade_id": upgrade.id,
            "reason": upgrade.reason,
            "from": upgrade.previous_image,
            "to": upgrade.image,
            "error": why[:1000],
            "snapshot_id": upgrade.snapshot_id,
        },
    )
    return done


# --- applying one ------------------------------------------------------------------


def apply(upgrade_id: str, *, store: FleetStore, backend: Backend | None = None) -> Upgrade | None:
    """Apply one queued request, start to finish, if its agent is still asleep."""
    from flotta.provision import MachineBusy, machine_change

    upgrade = store.get_upgrade(upgrade_id)
    if upgrade is None or upgrade.state != "queued":
        return upgrade
    box = store.get_box(upgrade.box_id)
    if box is None:
        return upgrade
    try:
        with machine_change(store, box.id, "upgrade", holder=_holder(upgrade.id)):
            if not store.claim_upgrade(
                upgrade.id, from_states=("queued",), to_state="snapshotting"
            ):
                return store.get_upgrade(upgrade.id)
            return _apply_held(store, store.get_upgrade(upgrade.id) or upgrade, backend)
    except MachineBusy as exc:
        current = store.get_upgrade(upgrade.id)
        if current is not None and current.state == "queued":
            return store.update_upgrade(upgrade.id, waiting="busy", detail=str(exc))
        return current
    except Exception as exc:  # noqa: BLE001 - recorded rather than lost on a thread
        current = store.get_upgrade(upgrade.id) or upgrade
        if current.state in UPGRADE_FINISHED:
            return current
        return _fail(store, current, f"{type(exc).__name__}: {exc}")


def _apply_held(store: FleetStore, upgrade: Upgrade, backend: Backend | None) -> Upgrade:
    from flotta.provision import (
        _image_after_error,
        _observed_state,
        _peek_image,
        _resolve_backend,
        _same_image,
        renew_machine_change,
    )

    box = store.get_box(upgrade.box_id)
    assert box is not None
    if box.status != "stopped" or not box.endpoint:
        return store.update_upgrade(upgrade.id, state="queued", waiting="awake")
    impl = _resolve_backend(box, backend)
    target = box.endpoint
    state = _observed_state(impl, target, assume="unknown")
    if state not in ("stopped", "suspended"):
        return store.update_upgrade(
            upgrade.id, state="queued", waiting="awake", detail=f"its machine is {state}"
        )

    previous = _peek_image(impl, target)
    store.note_box_image(box.id, previous)
    if previous and _same_image(previous, upgrade.image):
        return store.update_upgrade(
            upgrade.id, state="done", previous_image=previous, detail="it already ran this image"
        )
    upgrade = store.update_upgrade(upgrade.id, previous_image=previous)

    # 1. A snapshot of its memory, before anything changes.
    snapshot = getattr(impl, "snapshot_volume", None)
    snapshot_id = None
    if snapshot is not None:
        try:
            snapshot_id = snapshot(target)
        except NotSupported:
            snapshot_id = None
        except BackendError as exc:
            return _retry(store, upgrade, f"could not snapshot its volume: {exc}")
    upgrade = store.update_upgrade(upgrade.id, state="applying", snapshot_id=snapshot_id)
    renew_machine_change(store, box.id, "upgrade")

    # 2. The new image, read back from the machine whatever flyctl said.
    try:
        impl.reimage(target, upgrade.image)
        note = None
    except NotSupported as exc:
        return _fail(store, upgrade, f"this substrate cannot re-image an agent: {exc}")
    except BackendError as exc:
        landed = _image_after_error(impl, target)
        if landed and _same_image(landed, upgrade.image):
            note = f"the substrate answered an error, and the update landed: {exc}"
        elif landed is None or (previous and _same_image(landed, previous)):
            return _retry(store, upgrade, f"the update did not land, nothing changed: {exc}")
        else:
            return _roll_back(
                store, upgrade, impl, target, f"it ended on {landed}, which nobody asked for: {exc}"
            )
    renew_machine_change(store, box.id, "upgrade")

    # 3. Booted and checked on the new image, then asleep again.
    upgrade = store.update_upgrade(upgrade.id, state="verifying")
    ok, detail = verify(impl, target, full=True)
    _back_to_sleep(impl, target)
    if not ok:
        return _roll_back(store, upgrade, impl, target, detail)
    done = store.update_upgrade(
        upgrade.id, state="done", detail="; ".join(x for x in (detail, note) if x)[:1000] or None
    )
    store.note_box_image(box.id, upgrade.image)
    store.add_event(
        "box",
        box.id,
        EVENT_DONE,
        {
            "upgrade_id": upgrade.id,
            "reason": upgrade.reason,
            "from": previous,
            "to": _peek_image(impl, target) or upgrade.image,
            "checks": detail,
            **({"note": note[:500]} if note else {}),
        },
    )
    return done


def _roll_back(
    store: FleetStore, upgrade: Upgrade, impl: Backend, target: str, why: str
) -> Upgrade:
    from flotta.provision import _image_after_error, _same_image, renew_machine_change

    previous = upgrade.previous_image
    if not previous:
        return _fail(
            store,
            upgrade,
            f"the new image failed its check ({why}) and what it ran before is not known, so it "
            f"cannot be moved back. Snapshot: {upgrade.snapshot_id or 'none'}",
        )
    upgrade = store.update_upgrade(upgrade.id, state="rolling_back", error=why[:1000])
    renew_machine_change(store, upgrade.box_id, "upgrade")
    try:
        impl.reimage(target, previous)
    except BackendError as exc:
        landed = _image_after_error(impl, target)
        if not (landed and _same_image(landed, previous)):
            return _fail(
                store,
                upgrade,
                f"the new image failed its check ({why}), and moving back to {previous} failed "
                f"too: {exc}. Restore its memory from snapshot {upgrade.snapshot_id or 'none'}.",
            )
    renew_machine_change(store, upgrade.box_id, "upgrade")
    ok, detail = verify(impl, target, full=False)
    _back_to_sleep(impl, target)
    if not ok:
        return _fail(
            store,
            upgrade,
            f"the new image failed its check ({why}); it is back on {previous}, which does not "
            f"serve either ({detail}). Restore its memory from snapshot "
            f"{upgrade.snapshot_id or 'none'}.",
        )
    done = store.update_upgrade(upgrade.id, state="rolled_back", error=why[:1000])
    store.note_box_image(upgrade.box_id, previous)
    store.add_event(
        "box",
        upgrade.box_id,
        EVENT_ROLLED_BACK,
        {
            "upgrade_id": upgrade.id,
            "reason": upgrade.reason,
            "from": upgrade.image,
            "to": previous,
            "error": why[:1000],
            "snapshot_id": upgrade.snapshot_id,
        },
    )
    return done


def verify(impl: Backend, target: str, *, full: bool) -> tuple[bool, str]:
    """Boot the agent and check it: `(passed, what was seen)`.

    `full` runs the agent's own check (`flotta.box.selfcheck`); without it only
    "Hermes serves" is asked, which is all an older image can be asked.
    """
    from flotta.provision import _wait_for_hermes_at

    serving, why = _wait_for_hermes_at(impl, target)
    if serving is None:
        return True, "this substrate has no shell; not checked"
    if not serving:
        return False, f"Hermes did not start: {why}"
    if not full:
        return True, "Hermes serves"
    try:
        result = impl.exec(target, selfcheck_command())
    except NotSupported:
        return True, "Hermes serves; this substrate cannot run the agent's own check"
    except BackendError as exc:
        return False, f"the agent's own check could not run: {exc}"
    report = _parse_report(result.stdout or "")
    if report is None:
        detail = (result.stderr or result.stdout or "").strip()[:400] or "no output"
        return False, f"the agent's own check said nothing readable: {detail}"
    seen = "; ".join(f"{c.get('name')}: {c.get('detail')}" for c in report.get("checks") or [])
    if result.exit_code != 0 or not report.get("ok"):
        failed = [c for c in report.get("checks") or [] if not c.get("ok")]
        named = "; ".join(f"{c.get('name')}: {c.get('detail')}" for c in failed) or seen
        return False, f"the agent's own check failed: {named}"[:1000]
    return True, seen[:1000]


def selfcheck_command() -> str:
    """`flotta.box.selfcheck`, carried with the command like `mcp_reload`."""
    import base64
    from pathlib import Path

    from flotta.box import selfcheck
    from flotta.provision import BOX_PYTHON

    script = base64.b64encode(Path(selfcheck.__file__).read_bytes()).decode("ascii")
    return f"printf %s {script} | base64 -d | {BOX_PYTHON} - {selfcheck.MARK}"


def _parse_report(stdout: str) -> dict[str, Any] | None:
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                found = json.loads(line)
            except ValueError:
                continue
            if isinstance(found, dict):
                return found
    return None


def _back_to_sleep(impl: Backend, target: str) -> None:
    """Asleep again, as it was found. Logged, not raised: the outcome stands."""
    try:
        _pause(impl, target, prefer_suspend=False)
    except Exception as exc:  # noqa: BLE001
        _log.warning("could not put %s back to sleep after its upgrade: %s", target, exc)


# --- what HQ reads ---------------------------------------------------------------------


def upgrade_dict(upgrade: Upgrade | None) -> dict[str, Any] | None:
    if upgrade is None:
        return None
    return {
        "id": upgrade.id,
        "box_id": upgrade.box_id,
        "image": upgrade.image,
        "previous_image": upgrade.previous_image,
        "reason": upgrade.reason,
        "requested_by": upgrade.requested_by,
        "rollout_id": upgrade.rollout_id,
        "canary": upgrade.canary,
        "state": upgrade.state,
        "open": upgrade.open,
        "waiting": upgrade.waiting,
        "waiting_since": upgrade.waiting_since,
        "attempts": upgrade.attempts,
        "snapshot_id": upgrade.snapshot_id,
        "detail": upgrade.detail,
        "error": upgrade.error,
        "created_at": upgrade.created_at,
        "updated_at": upgrade.updated_at,
        "started_at": upgrade.started_at,
        "finished_at": upgrade.finished_at,
    }


def rollout_dict(store: FleetStore, rollout: Rollout) -> dict[str, Any]:
    upgrades = store.list_upgrades(rollout_id=rollout.id, limit=10_000)
    boxes = {b.id: b for b in store.list_boxes()}
    counts: dict[str, int] = {}
    agents = []
    for upgrade in upgrades:
        key = upgrade.state if upgrade.state != "queued" else f"queued:{upgrade.waiting or 'next'}"
        counts[key] = counts.get(key, 0) + 1
        box = boxes.get(upgrade.box_id)
        agents.append(
            {
                "box_id": upgrade.box_id,
                "box": box.name if box else upgrade.box_id,
                "org": upgrade.org_id,
                **(upgrade_dict(upgrade) or {}),
            }
        )
    return {
        "id": rollout.id,
        "image": rollout.image,
        "hermes_ref": rollout.hermes_ref,
        "build_id": rollout.build_id,
        "state": rollout.state,
        "requested_by": rollout.requested_by,
        "error": rollout.error,
        "created_at": rollout.created_at,
        "finished_at": rollout.finished_at,
        "counts": counts,
        "agents": agents,
    }


__all__ = [
    "BuildInProgressError",
    "ImageNotStaged",
    "UpgradeBusyError",
    "UpgradeRefused",
    "advance",
    "apply",
    "cancel",
    "check_staged",
    "request",
    "start_rollout",
    "verify",
]
