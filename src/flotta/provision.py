"""Provisioning — create boxes, watch their tasks, tear them down.

**Where each half runs (OQ2 / decision D10).** Two reasons pick a watcher over
self-reporting, and the second is the one that lasts:

1. Under D8 the v0.1 store is a plain local SQLite file, which a container
   cannot reach. This is a consequence of that deferral, *not* of the design —
   D3 still points at Turso, and a Turso Cloud store would be reachable from a
   container, so this reason expires when Turso lands.
2. A machine that dies mid-task — OOM, preemption, container kill — writes
   nothing at all. A task that owned its own status would strand in
   ``running`` forever. The watcher owns the verdict precisely because it
   outlives the machine, and that stays true under Turso.

So the module splits in two:

- ``run_worker`` runs **inside Modal**. It does the work and touches no store.
  This is the only piece `modal deploy` publishes, and it is deliberately
  **not** renamed: it is Tier 3, the stateless one-shot, and calling it a box
  would be wrong in the other direction. Its successor name is `run_shard`,
  which belongs to M8, not here.
- ``spawn_box`` / ``watch_task`` / ``stop_box`` / ``start_box`` /
  ``teardown_box`` run **locally**, next to the store file, and are its only
  writers. The CLI (M4) and the dashboard (M5) call these.

**The pivot, as it lands here.** v0.1's `spawn_worker` created one row that was
simultaneously a machine and a task. It is now two: a **box** that owns the
endpoint and the machine lifecycle, and a **task** that owns the verdict. Under
Modal the box is still disposable — Modal cannot stop and resume a container —
so `stop_box`/`start_box` are store-side only until M1's `Backend` protocol
gives them something real to call. That asymmetry is the point: it documents in
code why Modal cannot be the primary substrate.

**Lifecycle and the events it writes.**

    spawn_box()      box:  provisioning ──running──> running   (+ endpoint)
                     task: pending ──spawned──> running
    watch_task()     task: running ──completed──> done
                     task: running ──failed/timed_out──> failed
    stop_box()       box:  running ──stopped──> stopped        (idempotent)
    start_box()      box:  stopped ──running──> running        (idempotent)
    teardown_box()   box:  any ──torn_down──> torn_down        (idempotent)
                     its live tasks ──> failed

The recorded ``endpoint`` is the Modal function-call handle
(``modal://flotta-provision/run_worker/<fc_id>``), not an HTTP URL: under this
backend a box is one-shot, so the call id *is* the address you can later
re-attach to, cancel, or fetch results from. When M1 lands a persistent
backend, this column becomes a real hostname without changing the schema.

Import discipline matches `worker/server.py`: `modal` is imported lazily inside
the adapter functions, so the pure store-writing logic here is unit-testable
with fakes and the base `flotta` package keeps no hard Modal dependency.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import secrets as secrets_module
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from flotta import budgets as budget_rules
from flotta.auth import DEFAULT_CLIENT, DEFAULT_ORG, box_password
from flotta.backend import (
    SCREEN_MIN_MEMORY_MB,
    Backend,
    BackendError,
    BoxSpec,
    NotSupported,
    SizeRefused,
    UnknownBackendError,
    check_memory_mb,
    default_scheme,
)
from flotta.backend import backend_for as _backend_for
from flotta.backend import pause as _pause
from flotta.github import GITHUB_TOKEN_ENV
from flotta.rules import Rules, config_changes, rules_from_json
from flotta.runs import RUN_DEADLINE_S
from flotta.store import (
    CLOSED_HINT,
    INSTRUCTIONS_CHANGED,
    SUSPENDED_HINT,
    Box,
    FleetStore,
    InvalidTransitionError,
    Org,
    Task,
    UnknownEntityError,
    box_label,
    ceiling_budget,
    is_terminal,
    reaches_fleet_github,
    validate_box_meta,
    validate_box_name,
    validate_template,
    validate_tenant_id,
)

_log = logging.getLogger("flotta.provision")

# How long a task may run before it is considered overdue. Lived in
# `worker/config.py` — a container's watchdog — until the shard tier was cut.
# It is a *task* deadline, so it belongs beside the task machinery.
DEFAULT_TIMEOUT_S = 900

# The ceiling `timeout_s` may be raised to. Was Modal's per-function hard cap;
# kept as a sanity bound on a deadline nobody should set to a week.
MAX_TIMEOUT_S = 3600

# Live-task cap. v0.1 capped *workers*, when a worker was both the machine and
# the work. Box existence is uncapped now — the whole fleet arithmetic assumes
# tens of them — so the guard moved to the thing that actually burns CPU: a
# task in a live state. Default 1 keeps the money behaviour v0.1 had; raising
# it is an explicit opt-in to territory nothing has tested. 0 means unlimited,
# for anyone who means it.
DEFAULT_MAX_CONCURRENT = 1
MAX_CONCURRENT_ENV = "FLOTTA_MAX_CONCURRENT"

# Cost estimation (OQ3, decided in M7.3). Modal's billing API was investigated
# and **cannot** attribute cost to a single task: `Workspace.billing.report()`
# returns line items keyed by *App* id at daily or hourly resolution, every
# task shares the one `flotta-provision` app, and neither `Function.spawn`
# nor `with_options` accepts a per-call tag. A 12-second task is simply not
# separable from that.
#
# So the estimate is `wall-clock seconds × a rate the operator sets themselves`
# (see `billable_seconds` — *not* the task's `duration_s`, which omits image
# pull and container boot and prices a dry run at zero). Unset
# by default, in which case `cost_estimate` stays NULL and every surface renders
# an em dash — a blank is better than a number derived from a rate nobody chose.
# It covers **container time only**; model tokens are a separate bill Flotta
# never sees.
COST_PER_SECOND_ENV = "FLOTTA_COST_PER_SECOND"


def _default_backend() -> Backend:
    """Where a new box goes: `$FLOTTA_BACKEND`, else Fly.

    Through `_backend_for` rather than `flotta.backend.default_backend`, so the
    one seam every test patches to stand in for a substrate is still the one.
    """
    return _backend_for(f"{default_scheme()}://")


def resolve_cost_rate(
    explicit: float | None = None, env: Mapping[str, str] | None = None
) -> float | None:
    """Dollars per container-second, or None when the operator has not set one.

    `env` is a mapping rather than the process environment so a caller with a
    store can pass `settings.layered(store)` — which is how a value set in the
    app wins over one set at deploy time. Every resolver here takes it for the
    same reason.
    """
    import os

    env = os.environ if env is None else env

    if explicit is None:
        raw = (env.get(COST_PER_SECOND_ENV) or "").strip()
        if not raw:
            return None
        try:
            explicit = float(raw)
        except ValueError as exc:
            raise ValueError(f"{COST_PER_SECOND_ENV} must be a number, got {raw!r}") from exc

    if not math.isfinite(explicit):
        raise ValueError(f"{COST_PER_SECOND_ENV} must be a finite number, got {explicit}")
    if explicit < 0:
        raise ValueError(f"{COST_PER_SECOND_ENV} must be >= 0, got {explicit}")
    return explicit or None


def billable_seconds(task: Task, now: datetime | None = None) -> float | None:
    """How long the task ran, as observed from here.

    Measured on the **task**, not the box: a box spans months across many
    tasks, so wall time from its `created_at` would price a machine's whole
    life against one piece of work. This is also why `cost_estimate` lives on
    `tasks` — the formula and the column have to agree about what they mean.

    **Not** the task's `duration_s`. That measures time *inside* `run_worker`
    and excludes image pull and container boot, so it understates what Modal
    bills — a dry run reports `0.0` while its container demonstrably ran. Wall
    time from `started_at` is the better proxy: it spans launch to verdict.

    It errs slightly high, because it also includes the local round-trip, and
    that is the direction to err in for a cost estimate.
    """
    started = _parse_ts(task.started_at)
    if started is None:
        # Never ran — either still `pending`, or failed straight out of it.
        # Time spent waiting on a stopped box is not billable: nothing was
        # running to bill. Returning None keeps the estimate blank rather than
        # charging for the wait.
        return None
    end = _parse_ts(task.finished_at) or now or datetime.now(UTC)
    return max(0.0, (end - started).total_seconds())


def estimate_cost(seconds: Any, rate: float | None) -> float | None:
    """`seconds × rate`, or None when either is missing or unusable.

    Total by design: an unusable duration yields no estimate rather than an
    exception, because failing to price a task must never fail recording it.
    """
    if rate is None or not isinstance(seconds, int | float) or isinstance(seconds, bool):
        return None
    if seconds < 0:
        return None
    return round(float(seconds) * rate, 6)


# Grace beyond a task's own timeout before `reconcile` calls it stranded.
# The container hard-exits at its timeout, so this only has to cover the lag
# between that exit and the local process noticing.
DEFAULT_GRACE_S = 60


def _settings_env(store: FleetStore) -> Mapping[str, str] | None:
    """`settings.layered(store)`, or the plain environment if that fails.

    Deliberately forgiving. These resolvers run inside the reconcile loop and
    on every create, and a settings read that raised — an old store, a database
    hiccup — would take down the sweep that keeps the fleet honest. Falling
    back to the environment is exactly the behaviour before this table existed,
    so the failure mode is "your override is ignored", not "the fleet stops".
    """
    try:
        from flotta.settings import layered

        return layered(store)
    except Exception:  # noqa: BLE001 - see above; never worth ending a sweep
        return None


def resolve_max_concurrent(
    explicit: int | None = None, env: Mapping[str, str] | None = None
) -> int | None:
    """How many tasks may be live at once: explicit -> fleet setting -> env -> default.

    Returns ``None`` for *unlimited*, which is what ``0`` requests. Anyone
    setting that has said so deliberately; the default of 1 is what protects
    everyone who has not thought about it.
    """
    import os

    env = os.environ if env is None else env

    if explicit is None:
        raw = (env.get(MAX_CONCURRENT_ENV) or "").strip()
        if raw:
            try:
                explicit = int(raw)
            except ValueError as exc:
                raise ValueError(f"{MAX_CONCURRENT_ENV} must be an integer, got {raw!r}") from exc
        else:
            explicit = DEFAULT_MAX_CONCURRENT

    if explicit < 0:
        raise ValueError(f"{MAX_CONCURRENT_ENV} must be >= 0, got {explicit}")
    return None if explicit == 0 else explicit


# Provider config reaches the container as a Modal Secret, never as a plain
# function argument (that would land in call logs).
class ProvisionError(Exception):
    """Base error for provisioning operations."""


# --- one change to an agent's machine at a time (FLOTTA-319) ------------------
#
# Fly runs one `machine update` at a time on a machine and refuses a second
# ("concurrent update in progress"). An upgrade, a repair, a resize, a model
# change and a screen switch are each one, and nothing stopped two of them
# meeting: on 16 Dec 2026 two clicks on Upgrade and one on Repair landed within
# thirty seconds on eng-r, and the timeline ended on Fly's refusal although the
# first upgrade had worked. So each of them now holds the agent's lease
# (`box_leases`) while it changes the machine. It is in the store, not the
# process, because two control planes overlap on every deploy.

#: How long a lease lasts unless renewed. Longer than any one step (flyctl's
#: own limit is 300s), so it ends only when its holder has died.
MACHINE_LEASE_TTL_S = 900.0
#: How often a waiting caller asks again.
MACHINE_LEASE_POLL_S = 2.0
#: How long a wake waits for a change to finish before giving up: inside the
#: door's 240s budget for a wake.
WAKE_LEASE_WAIT_S = 180.0

_HELD = threading.local()


class MachineBusy(ProvisionError):
    """Another change to this agent's machine is under way.

    The API answers 409 with this message, which says what is running and since
    when, so the person can try again rather than meet Fly's refusal later.
    """

    def __init__(self, box_id: str, what: str, since: str) -> None:
        super().__init__(
            f"this agent's machine is being changed right now ({what}, since {since}); "
            "try again in a few minutes"
        )
        self.box_id = box_id
        self.what = what
        self.since = since


def _held_here() -> dict[str, str]:
    held = getattr(_HELD, "boxes", None)
    if held is None:
        held = {}
        _HELD.boxes = held
    return held


@contextlib.contextmanager
def machine_change(
    store: FleetStore,
    box_id: str,
    what: str,
    *,
    wait_s: float = 0.0,
    holder: str | None = None,
) -> Any:
    """Hold `box_id`'s machine for one change, or raise `MachineBusy`.

    **Re-entrant within a thread**: `repair_connection` rotates the identity,
    and `set_custom_image` upgrades, and each of those holds it too. `wait_s`
    is how long to wait for another holder to finish first.
    """
    held = _held_here()
    if box_id in held:
        yield held[box_id]
        return
    mine = holder or f"{what}:{secrets_module.token_hex(6)}"
    deadline = time.monotonic() + wait_s
    while True:
        busy = store.acquire_lease(box_id, holder=mine, what=what, ttl_s=MACHINE_LEASE_TTL_S)
        if busy is None:
            break
        if time.monotonic() >= deadline:
            raise MachineBusy(box_id, busy.what, busy.acquired_at)
        time.sleep(MACHINE_LEASE_POLL_S)
    held[box_id] = mine
    try:
        yield mine
    finally:
        held.pop(box_id, None)
        with contextlib.suppress(Exception):
            store.release_lease(box_id, holder=mine)


def renew_machine_change(store: FleetStore, box_id: str, what: str) -> None:
    """Push this thread's lease on `box_id` out by another `MACHINE_LEASE_TTL_S`."""
    mine = _held_here().get(box_id)
    if mine is not None:
        store.acquire_lease(box_id, holder=mine, what=what, ttl_s=MACHINE_LEASE_TTL_S)


def _changes_machine(
    what: str, *, wait_s: float = 0.0
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Run the decorated `f(box_id, *, store, ...)` holding the agent's machine."""
    import functools

    def decorate(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def held(*args: Any, **kwargs: Any) -> Any:
            box_id = args[0] if args else kwargs.get("box_id")
            store = kwargs.get("store")
            if store is None or not isinstance(box_id, str):
                return func(*args, **kwargs)
            with machine_change(store, box_id, what, wait_s=wait_s):
                return func(*args, **kwargs)

        return held

    return decorate


class BoxOccupied(ProvisionError):
    """Another live box already claims the machine this one would adopt.

    A distinct type because it is the one create failure that is a *conflict*
    about fleet state rather than something going wrong — the caller can act on
    it (pick another app, tear the other box down), and an API needs to say 409
    here and something else everywhere else. Branching on an exception type
    rather than parsing a message keeps that from rotting.
    """


class BoxNotRunning(ProvisionError):
    """The machine was created but is not up. **A box exists.**

    Carries the ids because that is the whole point: the row is recorded as
    `stopped` and the machine is sitting there costing disk, so a caller that
    only learns "it failed" cannot start it *or* destroy it. That is how you
    get an orphan machine billing against an account nobody is looking at.
    """

    def __init__(self, message: str, *, box_id: str, endpoint: str | None) -> None:
        super().__init__(message)
        self.box_id = box_id
        self.endpoint = endpoint


class TaskTimeout(ProvisionError):
    """The task did not produce a result before the watch deadline.

    Adapters translate Modal's own timeout errors into this, so `watch_task`
    never has to import or catch a Modal exception type.
    """


def _parse_ts(value: str | None) -> datetime | None:
    """Parse a store timestamp, tolerating anything unexpected."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def classify_result(result: Any) -> tuple[str, str, dict[str, Any]]:
    """Map a task result onto ``(status, event_type, payload)``.

    Pure and total: any shape of input yields a verdict, because leaving a
    task stuck in `running` because its result was malformed is strictly
    worse than recording a failure.
    """
    if not isinstance(result, dict):
        return "failed", "failed", {"error": f"malformed task result: {result!r}"}

    if result.get("completed"):
        payload = {
            "final_response": result.get("final_response"),
            "api_calls": result.get("api_calls"),
            "task_id": result.get("task_id"),
            "duration_s": result.get("duration_s"),
            "dry_run": bool(result.get("dry_run")),
        }
        return "done", "completed", payload

    error = result.get("error") or "task reported failure without an error message"
    if result.get("timed_out"):
        return "failed", "timed_out", {"error": error, "duration_s": result.get("duration_s")}
    return "failed", "failed", {"error": error, "duration_s": result.get("duration_s")}


# -- Modal adapters (lazy; swapped for fakes in tests) ----------------------

Launcher = Callable[..., str]
Waiter = Callable[[str, float | None], Any]
Canceller = Callable[[str], None]


def _resolve_backend(box: Box, backend: Backend | None) -> Backend:
    """The backend that owns this box, from its stored endpoint.

    Routing on the endpoint scheme rather than a `boxes.backend` column keeps
    one fact in one place — see `flotta.backend.backend_for`. An explicit
    `backend` argument overrides it, which is how the tests stay hermetic.
    """
    if backend is not None:
        return backend
    try:
        return _backend_for(box.endpoint)
    except UnknownBackendError as exc:
        if not box.endpoint:
            raise ProvisionError(
                f"box {box.id} has no endpoint, so there is no substrate to act on. "
                "A box that was never launched can only be torn down."
            ) from exc
        raise ProvisionError(
            f"box {box.id} lives on a substrate this build does not know how to "
            f"drive ({box.endpoint!r}): {exc}"
        ) from exc


def _require_box(store: FleetStore, box_id: str) -> Box:
    box = store.get_box(box_id)
    if box is None:
        raise UnknownEntityError(f"no box with id {box_id!r}")
    return box


def _require_task(store: FleetStore, task_id: str) -> Task:
    task = store.get_task(task_id)
    if task is None:
        raise UnknownEntityError(f"no task with id {task_id!r}")
    return task


#: A box token's default lifetime. Longer than a person's (30d) on purpose: a
#: box is unattended, so an expiry is a capability that stops working while
#: nobody is watching, and the failure surfaces days later as a clone that
#: cannot authenticate. The token is also the narrowest in the system —
#: `git:credential` only, confined to one box — so a longer life buys less
#: for an attacker than it costs in silent breakage.
#:
#: Rotation is still the answer, not a longer number: `just box-identity`.
BOX_TOKEN_TTL_S = 90 * 24 * 3600

#: How long the token an agent calls models with lasts: years, unlike its identity.
#: Nothing renews it, and when it expires the agent can no longer think. It carries
#: only `model:call`, and the gateway refuses a destroyed agent, so a long life does
#: not reach far: at worst, spend metered against the agent it names.
MODEL_TOKEN_TTL_S = 5 * 365 * 24 * 3600

GATEWAY_URL_ENV = "FLOTTA_GATEWAY_URL"

#: A move onto the gateway, or back off it (FLOTTA-90).
GATEWAY_JOINED = "gateway_joined"
GATEWAY_LEFT = "gateway_left"
GATEWAY_MOVE_FAILED = "gateway_move_failed"


#: The box's dashboard user. Constant, because the door logs in as it — the
#: username was never the secret, the password is.
BOX_AUTH_USER = "flotta"


def gateway_url(env: Mapping[str, str] | None = None) -> str | None:
    """The base URL Hermes appends `/chat/completions` to, if there is a gateway.

    **This variable is the switch.** With it unset, boxes call the provider directly,
    exactly as before. Environment only, like the endpoint: it decides where a token
    goes, so it is not a setting that can be changed over HTTP.
    """
    source = os.environ if env is None else env
    url = (source.get(GATEWAY_URL_ENV) or "").strip().rstrip("/")
    if not url:
        return None
    return url if url.endswith("/v1") else f"{url}/v1"


def gateway_secrets(
    box_id: str,
    model: str,
    *,
    env: Mapping[str, str],
    org: str | None = None,
    client: str | None = None,
) -> dict[str, str]:
    """What a box needs to call models through the gateway. Raises `AuthError`.

    Its own token where a provider's key would be, and **the fleet's key nowhere**.
    The same three names as ever, so an image from before this works too: only the
    `providers:` entry in `flotta.box.inference` needs a newer one.
    """
    from flotta.inference import is_openrouter, provider_secrets

    url = gateway_url(env)
    assert url is not None
    token = gateway_token(box_id, org=org, client=client, env=env)
    secrets = provider_secrets(model, url, token)
    if is_openrouter((env.get("FLOTTA_MODEL_BASE_URL") or "").strip()):
        secrets["FLOTTA_GATEWAY_UPSTREAM"] = "openrouter"
    return secrets


def gateway_token(
    box_id: str,
    *,
    org: str | None = None,
    client: str | None = None,
    ttl_s: int = MODEL_TOKEN_TTL_S,
    key: str | None = None,
    env: Mapping[str, str] | None = None,
    turn: str | None = None,
) -> str:
    """A `model:call` token that names this agent: what the gateway meters a
    call against. Raises `AuthError`.

    `turn` is the embed claim (FLOTTA-289): the embed service names the
    visitor turn the call is part of, and the gateway puts it on that turn.

    The one a box is given lives as long as the box. The control plane mints a
    short one for a call it makes on an agent's behalf (FLOTTA-282), which the
    gateway takes for the agent's own, so it lands on the agent's usage.
    """
    from flotta.auth import SCOPE_MODEL_CALL, box_subject, mint

    return mint(
        subject=box_subject(box_id),
        scopes={SCOPE_MODEL_CALL},
        ttl_s=ttl_s,
        key=key,
        env=dict(env) if env is not None else None,
        turn=turn,
        **_tenant_claims(org, client),
    )


def mcp_call_token(
    box_id: str,
    *,
    org: str | None = None,
    client: str | None = None,
    ttl_s: int,
    key: str | None = None,
) -> str:
    """A short `mcp:call` token naming this agent, for a connector call made on
    its behalf by code that is not the agent (an embed action, FLOTTA-296):
    the gateway checks its grant and puts its connection on, as for the
    agent's own calls. Raises `AuthError`."""
    from flotta.auth import SCOPE_MCP_CALL, box_subject, mint

    return mint(
        subject=box_subject(box_id),
        scopes={SCOPE_MCP_CALL},
        ttl_s=ttl_s,
        key=key,
        **_tenant_claims(org, client),
    )


def _tenant_claims(org: str | None, client: str | None) -> dict[str, str]:
    """A token's tenancy, absent for the default org's default client (M11.5)."""
    if (org or DEFAULT_ORG, client or DEFAULT_CLIENT) == (DEFAULT_ORG, DEFAULT_CLIENT):
        return {}
    return {"org": org or DEFAULT_ORG, "client": client or DEFAULT_CLIENT}


def fleet_secrets(
    env: dict[str, str] | None = None,
    *,
    box_id: str,
    org: str | None = None,
    client: str | None = None,
    runtime: str = "hermes",
) -> tuple[dict[str, str], list[str]]:
    """What every box in this fleet needs to boot, and what is missing.

    Returns `(secrets, missing)`. Distinct from `build_identity`, which is what
    makes a box *itself*: these come from the fleet's configuration, and until M8.3
    they were never injected at all — one Fly app held the whole fleet and
    `just fly-auth` / `just fly-secrets` had set them on it once, by hand.

    One app per agent removed that accident, and the first box created through
    the API crash-looped:

        box_entrypoint.sh: HERMES_DASHBOARD_BASIC_AUTH_USERNAME: set it with:
        just fly-auth
        Main child exited normally with code: 1

    **The password is the box's own, derived from the fleet's** (FLOTTA-96,
    `flotta.auth.box_password`). The door logs into every box on the caller's
    behalf, so a password generated at random per box would lock it out of the
    agent it just created; the fleet's own on every box let any agent log in to
    any other. Derived is both: the door works it out, and it opens one box.
    `box_id` is required so that no caller can forget it and hand out the
    fleet's. The session *secret* is per-app state and is generated fresh,
    because nothing else needs to know it.
    """
    source = os.environ if env is None else env
    if runtime == "custom":
        return custom_secrets(source, box_id=box_id, org=org, client=client)
    secrets: dict[str, str] = {}
    missing: list[str] = []

    password = (source.get("FLOTTA_BOX_PASSWORD") or "").strip()
    if password:
        secrets["HERMES_DASHBOARD_BASIC_AUTH_USERNAME"] = BOX_AUTH_USER
        secrets["HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"] = box_password(password, box_id)
        secrets["HERMES_DASHBOARD_BASIC_AUTH_SECRET"] = secrets_module.token_urlsafe(48)
    else:
        # Without it the entrypoint refuses to serve and the machine restarts
        # forever, which is a far worse failure than being told now.
        missing.append("FLOTTA_BOX_PASSWORD")

    model = (source.get("FLOTTA_MODEL") or "").strip()
    base_url = (source.get("FLOTTA_MODEL_BASE_URL") or "").strip()
    api_key = (source.get("FLOTTA_API_KEY") or "").strip()
    if gateway_url(source):
        from flotta.auth import AuthError

        if not model:
            missing.append("FLOTTA_MODEL")
            return secrets, missing
        try:
            secrets.update(gateway_secrets(box_id, model, env=source, org=org, client=client))
        except AuthError:
            # Without a token, the agent would boot with no way to call a model.
            missing.append("FLOTTA_SIGNING_KEY (the gateway needs a token for this agent)")
    elif model and base_url and api_key:
        # **Two consumers, two vocabularies.** `flotta.box.run` reads the
        # FLOTTA_* names; `hermes serve` — the surface the app talks to —
        # reads neither them nor, on this path, `OPENAI_BASE_URL`. It reads
        # `config.yaml`, which the box's boot step (`flotta.box.inference`)
        # writes from these values. A box with only FLOTTA_* and no boot step
        # runs Hermes's own default model, which is how every agent ran
        # "the configured model" by coincidence until FLOTTA-39.
        #
        # One derivation for every path — create, a model change, the boot
        # step. See `flotta.inference`, including the key leak the old
        # `OPENAI_*` arrangement allowed.
        from flotta.inference import provider_secrets

        secrets.update(provider_secrets(model, base_url, api_key))
    else:
        missing.append("FLOTTA_MODEL / FLOTTA_MODEL_BASE_URL / FLOTTA_API_KEY")

    return secrets, missing


#: The per-agent secret a custom agent checks on every request (M17): the
#: door sends it as a Bearer, because anything on Fly's private network can
#: reach the agent's port. Derived like a Hermes agent's password, so the door
#: works it out and it opens one agent.
BOX_SECRET_ENV = "FLOTTA_BOX_SECRET"
#: What a custom agent is told it is, so an adapter can tell.
RUNTIME_ENV = "FLOTTA_RUNTIME"


def custom_secrets(
    source: Mapping[str, str],
    *,
    box_id: str,
    org: str | None = None,
    client: str | None = None,
) -> tuple[dict[str, str], list[str]]:
    """What a custom agent needs (M17.1), and what is missing.

    **Its model calls go through the gateway or nowhere.** A Hermes agent off
    the gateway is given the fleet's provider key, which is Flotta's own image
    holding it; a custom image is the agency's code, and the fleet's key in it
    would be the agency's to read. So off the gateway a custom agent is given
    no key at all and the gap is reported.

    The model values come under the names an OpenAI SDK reads as well as
    Flotta's, so a LangGraph agent's `ChatOpenAI()` works with no
    configuration. No Hermes dashboard login: there is no Hermes to log into.
    """
    secrets: dict[str, str] = {}
    missing: list[str] = []
    password = (source.get("FLOTTA_BOX_PASSWORD") or "").strip()
    if password:
        secrets[BOX_SECRET_ENV] = box_password(password, box_id)
    else:
        missing.append("FLOTTA_BOX_PASSWORD (the door's secret for this agent is derived from it)")
    model = (source.get("FLOTTA_MODEL") or "").strip()
    if not gateway_url(source):
        missing.append("FLOTTA_GATEWAY_URL (a custom agent calls models only through the gateway)")
    elif not model:
        missing.append("FLOTTA_MODEL")
    else:
        from flotta.auth import AuthError

        try:
            given = gateway_secrets(box_id, model, env=source, org=org, client=client)
        except AuthError:
            missing.append("FLOTTA_SIGNING_KEY (the gateway needs a token for this agent)")
        else:
            given.pop("OPENROUTER_API_KEY", None)
            given.pop("FLOTTA_GATEWAY_UPSTREAM", None)
            secrets.update(given)
            secrets.update(openai_aliases(given))
    return secrets, missing


def openai_aliases(model_secrets: Mapping[str, str]) -> dict[str, str]:
    """The gateway's values under the names OpenAI's SDKs read (M17.1)."""
    out: dict[str, str] = {}
    for flotta_name, openai_name in (
        ("FLOTTA_MODEL_BASE_URL", "OPENAI_BASE_URL"),
        ("FLOTTA_API_KEY", "OPENAI_API_KEY"),
        ("FLOTTA_MODEL", "OPENAI_MODEL"),
    ):
        if model_secrets.get(flotta_name):
            out[openai_name] = model_secrets[flotta_name]
    return out


def build_identity(
    box_id: str,
    box_name: str,
    *,
    org: str | None = None,
    client: str | None = None,
    instructions: str | None = None,
    ttl_s: int = BOX_TOKEN_TTL_S,
    env: dict[str, str] | None = None,
    author: CommitAuthor | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """A box's own identity, split by what may be read off the machine.

    Returns `(env, secrets)`. The split is the point:

    - **env** — `FLOTTA_BOX_ID`, `FLOTTA_BOX_NAME`, and where to reach the
      control plane and what domain to sign commits under. All of it appears in
      `fly machine status`, and none of it is a secret. With `author`, also
      whom the box's commits are *authored* as (FLOTTA-105): the box stays the
      committer, which the entrypoint sets from the name and domain.
    - **secrets** — `FLOTTA_BOX_TOKEN`, and nothing else. It authenticates as
      the box, so it must never be in the machine's configuration.

    Everything is omitted rather than guessed. A box with no token still boots
    and still commits under its own name; it just cannot fetch a GitHub
    credential, which is the same state every box was in before this existed.

    Shared with `flotta token box` so the block that command prints is exactly
    what creation injects. Two builders would drift, and the drift would be
    invisible until a rotated identity behaved differently from a fresh one.

    The token carries the box's tenancy (M11.5) when it is not the default
    org's default client, so every check that compares a token's org with a
    box's sees this box as its own. A default box's token is unchanged, byte
    for byte: an absent claim already means the default org.
    """
    source = os.environ if env is None else env
    from flotta.auth import SCOPE_BOX_PEER, SCOPE_GIT_CREDENTIAL, AuthError, box_subject, mint
    from flotta.workdir import DEFAULT_WORKDIR
    from flotta.workdir import ENV_KEY as WORKDIR_ENV

    box_env = {"FLOTTA_BOX_ID": box_id, "FLOTTA_BOX_NAME": box_name}

    # Standing instructions ride along as env, not as a secret: the agent is
    # meant to read them, and nothing about "you review backend PRs" needs
    # hiding from `machine status`. The entrypoint writes them to
    # `$HERMES_HOME/SOUL.md` exactly once — the volume copy is the agent's
    # after that — so this is the seed, and the store row is its record.
    if instructions:
        box_env["FLOTTA_INSTRUCTIONS"] = instructions

    # Projects folder. Always set, including the default: the entrypoint
    # already falls back to `/workspace`, but a missing key makes the Info
    # panel guess, and a guessed path is the same class of lie as a field
    # that decides nothing. `create_box` overwrites this with the fleet
    # setting; this default is for callers of `build_identity` that are not
    # that path (`flotta token box`).
    workdir = (source.get(WORKDIR_ENV) or "").strip() or DEFAULT_WORKDIR
    box_env[WORKDIR_ENV] = workdir

    control_url = (source.get("FLOTTA_CONTROL_URL") or "").strip()
    if control_url:
        box_env["FLOTTA_CONTROL_URL"] = control_url

    email_domain = (
        source.get("FLOTTA_GIT_EMAIL_DOMAIN") or source.get("FLOTTA_DOMAIN") or ""
    ).strip()
    if email_domain:
        box_env["FLOTTA_GIT_EMAIL_DOMAIN"] = email_domain

    # Omitted rather than guessed, like the rest: with no author the
    # entrypoint leaves `author.*` unset and the box commits as itself.
    if author is not None:
        box_env[GIT_AUTHOR_NAME_ENV] = author.name
        box_env[GIT_AUTHOR_EMAIL_ENV] = author.email

    try:
        token = mint(
            subject=box_subject(box_id),
            scopes={SCOPE_GIT_CREDENTIAL, SCOPE_BOX_PEER},
            ttl_s=ttl_s,
            env=source,
            **_tenant_claims(org, client),
        )
    except AuthError:
        # No signing key is a legitimate state — it is the whole loopback
        # development path, where `create_app` admits every request. Refusing
        # to create a box because auth is unconfigured would make identity a
        # prerequisite for having a fleet at all.
        return box_env, {}

    return box_env, {"FLOTTA_BOX_TOKEN": token}


# -- whom a box's commits are authored as (FLOTTA-105) ---------------------------
#
# A box commits as itself — `<box>@<domain>`, an address that resolves to no
# GitHub account on purpose — and that is where Vercel stops it: before
# creating a deployment it checks that the commit *author* is a member of the
# team, with no setting to turn that off, and `developer--…@flotta.dev` is
# nobody. Proven live on 2026-11-02: PR #118 on a client's Vercel-connected
# repository was refused, then built the moment the author was the person who
# had connected the account, with the committer still the box.
#
# So the author is a person and the committer is the box. The person is
# whoever connected the GitHub account the box's client uses — GitHub vouched
# for them at connect time, and `<id>+<login>@users.noreply` is the address
# GitHub issues for the account — or, for the operator's own agents on
# `$FLOTTA_GITHUB_TOKEN`, whose token that is.
#
# One author per box, not per repository, and that is a limit worth knowing:
# the credential is picked by the repository's owner (`github_installation_for`),
# the author is not. The nearest connection decides — the client's own account
# if it connected one, else its org's, else the fleet token — and a box with
# repositories from two accounts commits to both as the one person. A
# connection that names nobody (made before migration 9) is not passed over
# for somebody further out: a client's commits do not carry its agency's or
# the operator's name because its own account predates this. It names nobody
# until it is connected again, and the GitHub page says so. (`includeIf
# "hasconfig:remote.*.url:…"` could set an author per owner if it ever has to.)
#
# Set when the machine is made, and rewritten by `refresh_author` when the
# connection it came from changes (FLOTTA task 108).

GIT_AUTHOR_NAME_ENV = "FLOTTA_GIT_AUTHOR_NAME"
GIT_AUTHOR_EMAIL_ENV = "FLOTTA_GIT_AUTHOR_EMAIL"


@dataclass(frozen=True, slots=True)
class CommitAuthor:
    """Who a box's commits are authored as, and where that came from."""

    name: str
    email: str
    #: The GitHub login the address resolves to.
    login: str
    #: `github_app` (a connected account) or `fleet_token` (the operator's PAT).
    source: str


#: `/user` answers for the fleet token, by token, so creating agents does not
#: ask GitHub the same question every time. Only answers are kept: a blip is
#: asked again next time rather than remembered.
_FLEET_TOKEN_OWNERS: dict[str, Any] = {}


def commit_author_for(
    store: FleetStore, org: str, client: str, env: Mapping[str, str]
) -> CommitAuthor | None:
    """Whom a box in `org`'s `client` should author its commits as, or None.

    None means the nearest GitHub connection names nobody, or there is none
    and the fleet token is either not theirs to use or names nobody; the box
    then commits as itself, as every box did before this.
    """
    connections = store.github_installations_for(org, client)
    if connections:
        # The client's own connections if it has any, else the org's: never
        # a wider tenant's name on a narrower one's commits.
        nearest = connections[0].client
        for installation in connections:
            if installation.client != nearest:
                break
            person = installation.person
            if person is not None:
                return CommitAuthor(
                    person.commit_name, person.commit_email, person.login, "github_app"
                )
        return None
    if not reaches_fleet_github(org):
        return None
    token = (env.get(GITHUB_TOKEN_ENV) or "").strip()
    if not token:
        return None
    from flotta.github import token_owner  # at call time, so a test can stand in for it

    person = _FLEET_TOKEN_OWNERS.get(token)
    if person is None:
        person = token_owner(token)
        if person is None:
            return None
        _FLEET_TOKEN_OWNERS[token] = person
    return CommitAuthor(person.commit_name, person.commit_email, person.login, "fleet_token")


#: The events a commit-author refresh writes (FLOTTA task 108). The success
#: event is the one `create_box` writes, so one event type answers "whose
#: name is on this agent's commits" wherever it was decided.
COMMIT_AUTHOR = "commit_author"
COMMIT_AUTHOR_REFRESH_FAILED = "commit_author_refresh_failed"


@_changes_machine("its commit author", wait_s=30.0)
def refresh_author(
    box_id: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
    reason: str = "requested",
) -> dict[str, Any]:
    """Re-decide whom an existing box's commits are authored as, and apply it.

    `create_box` decides the author once and writes it into the machine env,
    so a reconnect as somebody else, a disconnect, or an account from before
    migration 9 being connected again reached only boxes created afterwards
    (FLOTTA task 108). This runs the same rule, `commit_author_for`, against
    the box as it is now, and rewrites the two env keys when they differ from
    what the machine carries.

    **Nobody is an empty value, not an absent key.** `flyctl machine update
    --env` sets keys and has no way to remove one, and the entrypoint reads an
    empty `FLOTTA_GIT_AUTHOR_EMAIL` as none (`${...:-}`), so writing "" takes
    a person's name off a box exactly as a key that was never set leaves it.

    Costs a restart of a running box, which is inherent: the entrypoint reads
    its environment once, at boot. An asleep box stays asleep and boots with
    the new name, which is `apply_env`'s promise. Nothing is rewritten when
    the machine already says what the rule decides, so a reconnect as the
    same person restarts nobody. A machine that cannot be read counts as
    stale, for the reason `repair_connection` gives: a restart it did not
    need costs a minute, a name it should have lost costs every commit after.
    """
    from flotta.settings import layered

    box = _require_box(store, box_id)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box_id} is {box.status!r}; there is no machine to update.")
    if box.status == "provisioning" or not box.endpoint:
        raise ProvisionError(
            f"box {box_id} is still being created and is named as part of that; "
            "wait for it to settle."
        )
    author = commit_author_for(store, box.org, box.client, layered(store))
    wanted = {
        GIT_AUTHOR_NAME_ENV: author.name if author is not None else "",
        GIT_AUTHOR_EMAIL_ENV: author.email if author is not None else "",
    }
    impl = _resolve_backend(box, backend)
    try:
        info = impl.inspect(box.endpoint)
    except (BackendError, NotSupported, NotImplementedError, AttributeError):
        info = None
    current = (
        None
        if info is None
        else {
            GIT_AUTHOR_NAME_ENV: getattr(info, "git_author_name", None) or "",
            GIT_AUTHOR_EMAIL_ENV: getattr(info, "git_author_email", None) or "",
        }
    )
    result = {
        "box_id": box.id,
        "name": box.name,
        "login": author.login if author is not None else None,
        "email": author.email if author is not None else None,
        "source": author.source if author is not None else None,
        "changed": current != wanted,
    }
    if current == wanted:
        return result
    applier = getattr(impl, "apply_env", None)
    try:
        if applier is None:
            raise NotSupported(f"{type(impl).__name__} cannot rewrite a machine's environment")
        applier(box.endpoint, wanted)
    except (BackendError, NotSupported) as exc:
        store.add_event(
            "box",
            box.id,
            COMMIT_AUTHOR_REFRESH_FAILED,
            {"error": str(exc)[:400], "login": result["login"], "reason": reason},
        )
        raise UpgradeFailed(
            f"could not change whose name is on {box.name}'s commits: {exc}. "
            "Its machine is unchanged."
        ) from exc
    store.add_event(
        "box",
        box.id,
        COMMIT_AUTHOR,
        {
            "login": result["login"],
            "email": result["email"],
            "source": result["source"],
            "reason": reason,
            "was": (current or {}).get(GIT_AUTHOR_EMAIL_ENV) or None,
        },
    )
    return result


def refresh_authors_in(
    store: FleetStore,
    org: str,
    client: str | None = None,
    *,
    reason: str,
    backend: Backend | None = None,
) -> list[dict[str, Any]]:
    """`refresh_author` for every settled box a connection could name.

    What a connect, a reconnect or a disconnect runs afterwards: the org's
    boxes for an org-wide account, one client's for its own. Each box decides
    for itself, so a client with its own account is reached by an org-wide
    change and finds nothing to rewrite. One box's failure is its own
    timeline's, and the next box is still refreshed.
    """
    import logging

    done: list[dict[str, Any]] = []
    for box in store.list_boxes_in(org, client):
        if is_terminal("box", box.status) or box.status == "provisioning" or not box.endpoint:
            continue
        try:
            done.append(refresh_author(box.id, store=store, backend=backend, reason=reason))
        except (ProvisionError, UpgradeFailed) as exc:
            # The failure event is already on the box's timeline.
            logging.getLogger(__name__).warning("refreshing %s's author failed: %s", box.name, exc)
            done.append({"box_id": box.id, "name": box.name, "error": str(exc)})
    return done


#: How long a box may sit in `provisioning` before it is presumed abandoned.
#: Generous: a cold app, a volume and a boot is minutes on a bad day, and
#: tearing down a provision that was merely slow would be worse than waiting.
STALE_PROVISION_S = 20 * 60


def reconcile_boxes(
    store: FleetStore,
    *,
    backend_for: Callable[[str], Backend] | None = None,
    now: datetime | None = None,
    stale_after_s: int = STALE_PROVISION_S,
) -> list[dict[str, Any]]:
    """Make box rows agree with the substrate. Returns what it changed.

    `reconcile` owns **tasks**; this owns **boxes**, and it exists because two
    real failures had no owner:

    **A provision that never finished.** The endpoint is written only once
    `create` returns, so a control plane that dies mid-create leaves a row at
    `provisioning` with `endpoint = None` — and a real machine that no Flotta
    verb can reach, because every one of them addresses a box by its endpoint.
    `DELETE` on such a row answered `200 torn_down` and destroyed nothing,
    which is the orphan-machine-billing scenario `FlyBackend.create` already
    warns about, arriving through a door nobody had checked. So: ask the
    backend whether a machine exists under that name, record the endpoint if it
    does, and close the row either way.

    **A row that says `running` about a machine that is not.** `create_box`
    observes `started`, which is true for the second before an entrypoint that
    cannot boot exits. The row then claims a healthy agent while the machine
    crash-loops and stops.

    Nothing here *creates*. A sweeper that could provision would race the
    caller that is already doing it; this only closes and corrects.
    """
    resolve = backend_for or _backend_for
    moment = now or datetime.now(UTC)
    changed: list[dict[str, Any]] = []

    for box in store.list_boxes():
        if box.status == "provisioning":
            created = _parse_ts(box.created_at)
            # An unparseable timestamp is not evidence of abandonment. Leaving
            # the row alone is the safe reading — the alternative is tearing
            # down a live provision over a formatting problem.
            if created is None or (moment - created).total_seconds() < stale_after_s:
                continue
            changed.append(_close_stranded_provision(store, box, resolve))
        elif box.status == "running" and box.endpoint:
            drift = _correct_running(store, box, resolve)
            if drift:
                changed.append(drift)

    return changed


def _name_is_free(impl: Backend | None, box: Box, detail: dict[str, Any]) -> bool:
    """Whether nothing of `box` remains, so its name may go to a new agent (FLOTTA-30).

    `create` adopts whatever it finds under a name (`FlyBackend.create` takes
    `machines[0]`), and the `BoxOccupied` guard only looks at live rows, so a
    name freed while a machine or volume survives hands the next agent the old
    one's machine and memory. So the name is freed only on a definite "nothing
    remains". Anything else keeps it held, and `detail["name_held"]` says why:
    that name is then the only handle on something that may still be billing,
    and `flotta kill` on the row tries again.
    """
    ask = getattr(impl, "leftover", None) if impl is not None else None
    if ask is None:
        detail["name_held"] = "nothing could say whether its machine is gone"
        return False
    try:
        remains = ask(box.name)
    except Exception as exc:  # noqa: BLE001 - not knowing is an answer: keep it held
        detail["name_held"] = (
            f"could not tell whether its machine is gone: {type(exc).__name__}: {exc}"
        )
        return False
    if remains:
        detail["name_held"] = "its machine or volume is still there"
        return False
    return True


def _backend_or_none(box: Box, backend: Backend | None = None) -> Backend | None:
    """The backend for `box`, or the default substrate's when it has no endpoint;
    None when neither can be had."""
    try:
        return _resolve_backend(box, backend)
    except Exception:  # noqa: BLE001
        pass
    try:
        return _backend_for(f"{default_scheme()}://")
    except Exception:  # noqa: BLE001
        return None


def _close_stranded_provision(
    store: FleetStore, box: Box, resolve: Callable[[str], Backend]
) -> dict[str, Any]:
    """Tear down a provision nobody finished, machine included."""
    detail: dict[str, Any] = {"box_id": box.id, "name": box.name, "action": "stranded_provision"}
    endpoint = box.endpoint

    if endpoint is None:
        # The machine may exist under the box's name even though the row never
        # learned its address. Finding it is the difference between a tidy row
        # and a machine billing forever.
        try:
            endpoint = _peek_endpoint(resolve(f"{default_scheme()}://"), box.name)
        except Exception as exc:  # noqa: BLE001 - a probe must never end a sweep
            detail["probe_error"] = f"{type(exc).__name__}: {exc}"

    if endpoint:
        detail["endpoint"] = endpoint
        try:
            resolve(endpoint).destroy(endpoint)
            detail["destroyed"] = True
        except Exception as exc:  # noqa: BLE001
            # Recorded, not raised: the row still has to be closed, and the
            # endpoint is now written down so a human can finish the job.
            detail["destroyed"] = False
            detail["error"] = f"{type(exc).__name__}: {exc}"

    # Its name, only once nothing of it remains (FLOTTA-30). A machine it could
    # not destroy keeps the name held: that name is what finds it again.
    if detail.get("destroyed") is False:
        detail["name_held"] = "its machine could not be destroyed"
        free = False
    else:
        try:
            impl = resolve(endpoint or f"{default_scheme()}://")
        except Exception:  # noqa: BLE001
            impl = None
        free = _name_is_free(impl, box, detail)
    store.add_event(
        "box", box.id, "torn_down", {"reason": "provisioning never completed", **detail}
    )
    store.update_box_status(box.id, "torn_down", endpoint=endpoint)
    if free:
        detail["name_released"] = store.release_name(box.id)
    return detail


def _correct_running(
    store: FleetStore, box: Box, resolve: Callable[[str], Backend]
) -> dict[str, Any] | None:
    """A row claiming `running` about a machine that is not."""
    try:
        observed = resolve(box.endpoint).state(box.endpoint)
    except Exception:  # noqa: BLE001 - an unreadable substrate is not a verdict
        return None

    if observed in ("started", "starting", "replacing", "unknown"):
        return None

    # `gone` means the machine was destroyed outside Flotta; anything else
    # settled means it is simply not up. Neither is `running`.
    status = "torn_down" if observed == "gone" else "stopped"
    detail = {"reason": f"substrate says {observed!r}"}
    # When it really went down, for `flotta.metering`: a control plane that was
    # down corrects this late, and shouldn't bill for the hours it wasn't looking.
    with contextlib.suppress(Exception):
        down_at = resolve(box.endpoint).inspect(box.endpoint).last_down_at
        if down_at:
            detail["machine_down_at"] = down_at
    store.add_event("box", box.id, status, detail)
    store.update_box_status(box.id, status)
    return {"box_id": box.id, "name": box.name, "action": "corrected", "observed": observed}


def reserve_box(
    name: str,
    *,
    store: FleetStore,
    backend: Backend,
    org: str = DEFAULT_ORG,
    client: str = DEFAULT_CLIENT,
    display_name: str | None = None,
    description: str | None = None,
    instructions: str | None = None,
    model: str | None = None,
    screen: bool = False,
    runtime: str = "hermes",
    image: str | None = None,
    template: str | None = None,
) -> Box:
    """Write the row, and nothing else. Returns immediately.

    Split out of `create_box` because provisioning takes *minutes* — an app, a
    volume, a machine, a boot — and was modelled as one synchronous call. Behind
    an HTTP request that means the proxy gives up first:

        POST /api/boxes -> 502 Application failed to respond

    while the work carries on. The caller is told it failed; a machine appears
    anyway. Reserving the row separately lets the API answer at once with
    something real to poll.

    `name` is what the agent is called in its client; the row gets its
    address (`flotta.address`), which is what everything after this uses.
    """
    # The projects convention is part of what the agent is told, not a
    # separate file: a path it does not know about is not a projects folder.
    # Appended here so the store record matches the seed, on both the
    # synchronous create and the 202 path that provisions later.
    from flotta.store import INSTRUCTIONS_MAX
    from flotta.workdir import resolve_workdir, with_projects_convention

    instructions = with_projects_convention(
        instructions, resolve_workdir(store), max_len=INSTRUCTIONS_MAX
    )

    # Validated before the row exists, so a description that cannot be stored
    # refuses without spending the name — the same reason the name itself is
    # checked at the top of `store.create_box`.
    validate_box_meta(display_name, description, instructions)
    template = validate_template(template)
    if model is not None:
        model = allowed_model(model, store)
    # What runs in it is written with the row, and the org's switch checked
    # under the same guard (`store.create_box`): a refusal leaves no row, so
    # no name is spent. Callers ran `check_custom_request` first, which is the
    # early answer for what only Hermes has.
    box = store.create_box(name, org=org, client=client, runtime=runtime, image=image)
    if template is not None:
        store.set_box_template(box.id, template)
        box = store.get_box(box.id) or box
    store.add_event("box", box.id, "provisioning", {"name": box.name, "backend": backend.scheme})
    if display_name or description or instructions:
        store.set_box_meta(
            box.id,
            display_name=display_name,
            description=description,
            instructions=instructions,
        )
    if model is not None:
        # In the store rather than carried in memory: on the 202 path this row
        # is provisioned later, on a thread, and `create_box` reads it back —
        # the same reason instructions live in `box_meta`.
        store.set_box_model(box.id, model)
    if screen:
        # On the row for the same reason: `create_box` on the 202 thread reads
        # it back to size the machine and tell it so (FLOTTA-208).
        store.set_box_screen(box.id, True)
        box = store.get_box(box.id)
    return box


class CustomRuntimeRefused(ProvisionError):
    """A custom agent asked for something only a Hermes agent has (M17.1)."""


def refuse_custom(box: Box, what: str) -> None:
    """Refuse `what` for a custom agent: the one wording, for every caller."""
    if box.runtime == "custom":
        raise CustomRuntimeRefused(
            f"{box.name} runs its own image; {what} is for Hermes agents only"
        )


def hermes_only(store: FleetStore, box_id: str, what: str) -> None:
    """Refuse `what` for a custom agent: it works by rewriting Hermes on the box.

    At the top of every provision verb that does (rules, MCP, model, screen,
    instructions, the gateway move), held there by a ratchet that reads this
    file, so a route added later cannot reach one for a custom agent. The
    gateway move is in the list for a sharper reason than Hermes: off the
    gateway, an agent is given the fleet's provider key, and a custom image is
    the agency's code.
    """
    box = store.get_box(box_id) or store.get_box_by_name(box_id)
    if box is not None:
        refuse_custom(box, what)


def check_custom_request(
    runtime: str,
    image: str | None,
    *,
    store: FleetStore,
    org: str,
    screen: bool = False,
    instructions: str | None = None,
    model: str | None = None,
) -> str | None:
    """Refuse a custom agent before its name is spent. Returns the cleaned image.

    The early answer, for the API and the CLI alike; the store refuses the
    row's runtime too (`store.create_box`), which is the guarantee. A custom
    agent has no screen, no `SOUL.md` and no model of Flotta's choosing: its
    image decides all three, so asking for them is asking for nothing.
    """
    from flotta.store import (
        RUNTIMES,
        InvalidBoxMetaError,
        InvalidImageError,
        validate_image_ref,
    )

    if runtime not in RUNTIMES:
        raise InvalidBoxMetaError(f"runtime is one of {', '.join(RUNTIMES)}, not {runtime!r}")
    if runtime == "hermes":
        if image:
            raise InvalidImageError(
                "a Hermes agent runs the fleet's image; say runtime custom to run your own"
            )
        return None
    cleaned = validate_image_ref(image)
    for asked, what in ((screen, "a screen"), (instructions, "instructions"), (model, "a model")):
        if asked:
            raise CustomRuntimeRefused(
                f"an agent from your own image has no {what.removeprefix('a ')} of Flotta's; "
                "its image decides that"
            )
    if store.get_org(org) is not None:
        store.require_custom_images(org)
    return cleaned


def resolve_box_resources(
    store: FleetStore,
    *,
    volume_gb: int | None = None,
    region: str | None = None,
    memory_mb: int | None = None,
) -> tuple[int | None, str | None, int | None]:
    """What this agent gets: what was asked for, else the fleet's default.

    Returns `(volume_gb, region, memory_mb)`, any of which may be None —
    meaning "the backend decides", which for Fly is `FlyConfig`. Three levels,
    and the last one is deliberately *not* resolved here: `FlyConfig` is the
    substrate's config, and reaching into it from `provision` would put Fly in
    a module that routes across substrates.

    This is the whole per-agent seam, and it turned out not to need one.
    `BoxSpec` already carries `region` and `volume_gb` as portable fields, and
    `FlyBackend.create` already prefers them over its own config — so a value
    reaches a machine by travelling in the spec, exactly as `image` and
    `secrets` do. No registry change, no new protocol verb, and nothing
    provider-specific in the shared shape.

    **The machine's size is memory (FLOTTA-157), and that was the decision
    this used to defer.** Memory is the portable field: every substrate gives a
    VM some megabytes, while `vm_size` is a Fly preset (`shared-cpu-1x`) that
    means nothing to a Firecracker pool. So an agent is sized by `memory_mb`,
    one of `flotta.backend.MEMORY_SIZES_MB`, and the backend derives the CPUs — on Fly a
    shared CPU holds at most 2 GB, so 4 GB is `--vm-cpus 2`. The CPU kind and
    preset stay fleet-wide. Its fleet default has no settings field yet, so it
    is the backend's (`$FLOTTA_FLY_VM_MEMORY_MB`, else `DEFAULT_MEMORY_MB`), and
    an existing agent changes size through `resize_box`, not here.
    """
    from flotta.settings import layered

    env = layered(store)

    if volume_gb is None:
        raw = (env.get("FLOTTA_FLY_VOLUME_GB") or "").strip()
        if raw:
            try:
                volume_gb = int(raw)
            except ValueError:
                # The fleet default being unreadable must not stop a create:
                # the backend still has its own, and refusing here would strand
                # someone with no agent over a typo in a settings field.
                volume_gb = None

    if region is None:
        region = (env.get("FLOTTA_FLY_REGION") or "").strip() or None

    if memory_mb is not None:
        memory_mb = _checked_size(memory_mb)

    return volume_gb, region, memory_mb


def create_box(
    name: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
    spec: BoxSpec | None = None,
    box: Box | None = None,
    org: str = DEFAULT_ORG,
    client: str = DEFAULT_CLIENT,
    volume_gb: int | None = None,
    region: str | None = None,
    memory_mb: int | None = None,
    display_name: str | None = None,
    description: str | None = None,
    instructions: str | None = None,
    model: str | None = None,
    screen: bool = False,
    runtime: str = "hermes",
    image: str | None = None,
    template: str | None = None,
    rules: Rules | None = None,
    by: str | None = None,
) -> dict[str, Any]:
    """Provision a **persistent** box and record it. Returns ``{box_id, endpoint}``.

    `rules` are the agent's rules from its first conversation (FLOTTA-251),
    written before the row says `running`: see `_write_rules_at_creation`.
    `template` is the name of what it was made from, kept and nothing more.

    `runtime="custom"` with an `image` runs the agency's own image (M17.1): no
    Hermes, its model calls through the gateway only, and the door's secret
    for it in `FLOTTA_BOX_SECRET`. A row reserved as one has both already.

    `screen` gives the agent a screen (FLOTTA-208): a 4096 MB machine unless a
    size is named, a named size below that refused, and `FLOTTA_SCREEN=1` in
    its environment. A row reserved with one (`reserve_box`) has it already.

    `name` is what the agent is called in `org`'s `client`. From the moment it
    is validated the box is known by its **address** instead — the row's name,
    the Fly app, the occupancy probe and the identity all use it — because the
    address is what is unique: two orgs' `support` agents are two apps.

    The verb v0.1 had no use for. `spawn_box` creates a machine *for a task* and
    throws it away; this creates a machine you **have**, which tasks then visit.
    Under Modal the distinction was meaningless — every container was disposable
    — which is why `create_box` arrives with the first substrate that can keep a
    disk.

    The row is written before the provision so a failed create still leaves
    something that explains itself, exactly as `spawn_box` does. A box whose
    provision failed is closed rather than left in `provisioning` forever: there
    is no machine behind it, so nothing can ever move it forward.
    """
    # First, before a substrate is even resolved. `_peek_endpoint` shells out,
    # so validating only in the store would spend a `flyctl` round trip on a
    # name that can never work — and would make refusing a typo depend on
    # having a working Fly credential, which is the wrong dependency for
    # "that name has a capital letter in it".
    #
    # The store validates again. That is the guarantee; this is the shortcut.
    # A reserved row already has its address; anything else is composed here,
    # before the probe below names a Fly app after it.
    if box is not None:
        name = box.name
    else:
        short = validate_box_name(name)
        # Cleaned once, here, and passed on cleaned: the store strips the ids
        # too, and everything named before the row exists has to agree with it.
        org = validate_tenant_id(org, kind="org")
        client = validate_tenant_id(client, kind="client")
        name = box_label(short, org=org, client=client)
    if model is not None:
        # Same reasoning as the name: a model id that can never work is refused
        # before a substrate round trip, not after a machine exists. So is one
        # that is not on the fleet's list (FLOTTA-85).
        model = allowed_model(model, store)
    if memory_mb is not None:
        # And a size, for the same reason: a number nothing has priced costs
        # nothing to refuse now and a machine to refuse later.
        memory_mb = _checked_size(memory_mb)
    # A screen agent's size, refused on every path that can name one: the
    # argument, and a caller's own spec, which otherwise wins (FLOTTA-208).
    screen = bool(screen or (box is not None and box.screen))
    if screen:
        check_screen_size(memory_mb)
        check_screen_size(spec.memory_mb if spec else None)
    if box is not None:
        runtime, image = box.runtime, box.image
    else:
        image = check_custom_request(
            runtime,
            image,
            store=store,
            org=org,
            screen=screen,
            instructions=instructions,
            model=model,
        )

    # A pending org's agent is refused before a substrate is resolved, let alone
    # probed. The store refuses the row too (`FleetStore.create_box`), and that
    # is the guarantee; this keeps a sign-up from costing even a `flyctl` call.
    # An org that does not exist is left to the store, which names the client.
    if box is None and store.get_org(org) is not None:
        store.require_active_org(org)

    impl = backend or _default_backend()

    # `create` is idempotent over the *machine* — it adopts `machines[0]` rather
    # than adding a second — but the store is not, so a second `create_box`
    # under a different name would mint a second row pointing at the same
    # endpoint. Two rows, one machine: `stop_box` on either would then lie
    # about the other. Unreachable through today's CLI, which is exactly why it
    # is worth closing before `flotta create` exists to reach it.
    probe = None if box is not None else _peek_endpoint(impl, name)
    if probe:
        for existing in store.list_boxes():
            if existing.endpoint == probe and not is_terminal("box", existing.status):
                raise BoxOccupied(
                    f"box {existing.id} ({existing.name}) already occupies {probe}. "
                    "One machine hosts one box; destroy it with `flotta kill` "
                    "before creating another, or point FLOTTA_FLY_APP elsewhere."
                )

    # A caller that already reserved the row passes it in — that is how the
    # API answers immediately and provisions afterwards, without the row being
    # created twice or the name being taken between the two halves.
    if box is None:
        if rules is not None and not rules.empty and runtime == "custom":
            # Before the name is spent: its own image decides what it may do.
            raise CustomRuntimeRefused(
                f"{short} runs its own image; tool rules are for Hermes agents only"
            )
        box = reserve_box(
            short,
            store=store,
            backend=impl,
            org=org,
            client=client,
            display_name=display_name,
            description=description,
            instructions=instructions,
            model=model,
            screen=screen,
            runtime=runtime,
            image=image,
            template=template,
        )

    # Identity travels with the machine rather than arriving afterwards. The
    # ordering already works: `store.create_box` produced the id above, so
    # `box:<id>` can be signed before anything exists to sign for. Doing it in
    # a second command — which is what `just box-identity` was — is wrong for a
    # caller that has no shell: `POST /api/boxes` is one request, and M8's
    # "create Agent B" is one button.
    # Named by address whatever the caller's spec said: the Fly app is named
    # after it, and a tenant box's spec carrying its short name would put it
    # in another org's app.
    base = replace(spec, name=name) if spec else BoxSpec(name=name)
    if runtime == "custom":
        # Its own image, always: the fleet's is Hermes, and a custom agent on
        # it would be a Hermes agent the rest of Flotta thinks speaks the box
        # contract. Not a caller's spec either, for the same reason.
        base = replace(base, image=image)

    # The image every agent is born on, resolved the same way an upgrade
    # resolves it — `$FLOTTA_FLY_IMAGE`, else the newest release on the build
    # app.
    #
    # Without this, `create` and `upgrade` disagree about what "the fleet
    # image" means. `FlyBackend.create` falls back to `self.config.image` and
    # then to *the box's own app's* release history, which with one app per
    # agent is a brand-new app with no releases — so unsetting the variable
    # would leave upgrades working and creation refusing, which is worse than
    # either behaviour on its own.
    #
    # An explicit `spec.image` still wins: a caller naming an image means it.
    # A backend that boots from no image (`local://`) is not given one, and the
    # lookup is skipped rather than ignored: it asks Fly.
    if not base.image and getattr(impl, "takes_image", True):
        fleet_image, source = resolve_fleet_image()
        if source == "release":
            # The fleet's Hermes at this commit, when it was built: the newest
            # release may be one agent's update not yet passed (FLOTTA-320).
            from flotta.releases import fleet_image as pinned_image

            fleet_image = pinned_image(store) or fleet_image
        if fleet_image:
            base = replace(base, image=fleet_image)

    # From the store, not the argument: on the 202 path the row (and its
    # meta) was reserved by the API before this ran on a thread, and the
    # argument is None. One source, both paths.
    meta = store.meta_for_box(box.id)

    # Through the settings layer, not the raw environment: a projects folder
    # (or a model) set in the app's Fleet settings has to reach the machine
    # being created, or the field decides nothing.
    from flotta.settings import layered
    from flotta.workdir import ENV_KEY as WORKDIR_ENV
    from flotta.workdir import resolve_workdir

    source = layered(store)
    author = commit_author_for(store, box.org, box.client, source)
    identity_env, identity_secrets = build_identity(
        box.id,
        name,
        org=box.org,
        client=box.client,
        instructions=meta.instructions if meta else None,
        env=source,
        author=author,
    )
    if author is not None:
        # On the timeline, so "whose name is on this agent's commits" is
        # answered where the agent is, not by reading a machine's env.
        store.add_event(
            "box",
            box.id,
            "commit_author",
            {"login": author.login, "email": author.email, "source": author.source},
        )
    # Always, including the default. `build_identity` already puts a value
    # in, but it does not validate; this is the cleaned path the setting
    # actually means, and the one the Info panel will read back off the
    # machine.
    identity_env = {**identity_env, WORKDIR_ENV: resolve_workdir(store, source)}
    if screen:
        # Plain environment, not a secret: it is not one, and it lets turning a
        # screen on later ride the same `machine update` as its resize. An agent
        # without a screen gets nothing here, so its spec is today's; the box
        # reads an absent `FLOTTA_SCREEN` as no screen (`flotta.box.screen`).
        identity_env[SCREEN_ENV_KEY] = "1"

    # What this agent gets, as opposed to what every agent gets. Travels in the
    # spec because that is what the portable fields are for — see
    # `resolve_box_resources`.
    resolved_volume, resolved_region, resolved_memory = resolve_box_resources(
        store, volume_gb=volume_gb, region=region, memory_mb=memory_mb
    )
    if screen and resolved_memory is None and base.memory_mb is None:
        # The screen's minimum rather than the fleet's default, which is 2048.
        resolved_memory = SCREEN_MIN_MEMORY_MB

    # What every box needs, as opposed to what makes this one itself. Missing
    # values are recorded rather than raised: a box with no provider key still
    # boots and can be fixed, and refusing to create would strand the operator
    # with no agent and no obvious way to get one.
    fleet, missing_fleet = fleet_secrets(
        source, box_id=box.id, org=box.org, client=box.client, runtime=runtime
    )
    if runtime == "custom":
        identity_env[RUNTIME_ENV] = "custom"
    # This agent's own model, if it has one — from the store for the reason
    # `meta` is. Only the model is overridden: the endpoint and key stay the
    # fleet's (see the `box_models` table).
    own_model = store.model_for_box(box.id)
    if own_model and "FLOTTA_MODEL" in fleet:
        fleet["FLOTTA_MODEL"] = own_model
    if "FLOTTA_MODEL" in fleet:
        store.add_event(
            "box",
            box.id,
            MODEL_SET,
            {
                "model": fleet["FLOTTA_MODEL"],
                "source": "agent" if own_model else "fleet",
                "reason": "created",
            },
        )
    # A caller's own spec wins over both, which is the escape hatch a test or a
    # one-off create needs — and the reason `base` is merged last rather than
    # first.
    spec = replace(
        base,
        # A caller's own spec still wins, the same rule as `env` and `secrets`
        # below: a test or a one-off create that named a size meant it.
        volume_gb=base.volume_gb if base.volume_gb is not None else resolved_volume,
        region=base.region or resolved_region,
        memory_mb=base.memory_mb if base.memory_mb is not None else resolved_memory,
        env={**identity_env, **base.env},
        secrets={**identity_secrets, **fleet, **base.secrets},
    )

    if screen:
        store.add_event("box", box.id, SCREEN_SET, {"screen": True, "reason": "created"})

    if spec.volume_gb is not None or spec.region is not None or spec.memory_mb is not None:
        # What makes this agent different from the fleet default, recorded
        # before the machine exists so it survives a provision that fails.
        # An event rather than a column: this is an immutable fact about one
        # create, which is the case events are actually good at — and the store
        # still has no way to add a column to an existing fleet.
        store.add_event(
            "box",
            box.id,
            "resources",
            {"volume_gb": spec.volume_gb, "region": spec.region, "memory_mb": spec.memory_mb},
        )

    try:
        handle = impl.create(spec)
    except Exception as exc:
        # Deliberately broad. This caught only `BackendError`, which is the
        # failure a backend *means* to raise — but a flyctl timeout, an OSError,
        # or a plain bug in a backend is not that, and any of them left the row
        # at `provisioning` forever with a machine possibly already created and
        # billing. M0's review found the same shape (`subprocess.TimeoutExpired`
        # escaping) and it matters more now: `POST /api/boxes` puts this behind
        # a network call, so an unexpected error would strand a row per request.
        #
        # `Exception`, not `BaseException`: a Ctrl-C should not be recorded as
        # a teardown.
        detail = f"create failed: {type(exc).__name__}: {exc}"
        closed: dict[str, Any] = {"reason": detail}
        # The name goes back only if the failure left nothing behind (FLOTTA-30),
        # so the person can try again with it; otherwise it stays held, and
        # saying so beats a later 409 about an agent nobody can see.
        free = _name_is_free(impl, box, closed)
        store.add_event("box", box.id, "torn_down", closed)
        store.update_box_status(box.id, "torn_down")
        if free:
            store.release_name(box.id)
            detail += f". The name {name!r} is free to use again."
        else:
            detail += (
                f". The name {name!r} stays held ({closed['name_held']}); "
                f"`flotta kill {box.id}` frees it once nothing of it remains."
            )
        raise ProvisionError(detail) from exc

    # The size the machine has, on the timeline, so the box payload can say it
    # without asking the substrate on every read (`box_sizes`). What the backend
    # reports rather than what was asked for: an adopted machine keeps its own.
    given_memory = getattr(handle, "memory_mb", None)
    if given_memory is None and not handle.adopted:
        given_memory = spec.memory_mb
    if given_memory is not None:
        store.add_event("box", box.id, SIZE_SET, {"memory_mb": given_memory, "reason": "created"})
    if handle.adopted and spec.memory_mb is not None and given_memory != spec.memory_mb:
        # `resources` above said what was asked, before the machine existed.
        # Adopting changes nothing about a machine, so say plainly that the
        # size asked for is not the size it has; a resize applies it.
        store.add_event(
            "box",
            box.id,
            "size_not_applied",
            {
                "requested_memory_mb": spec.memory_mb,
                "memory_mb": given_memory,
                "reason": "adopted a machine that already existed; resize it to apply",
            },
        )

    # An adopted machine did not exist when its secrets were written, because
    # it existed before `create` ran at all. On Fly that is the *normal* path,
    # not an edge: the only way to release an image is `fly deploy`, which
    # creates a machine while doing it — so `create` always has one to adopt,
    # and the whole create-time injection above would never have fired in
    # production. Found by comparing timestamps on the fleet's first box: its
    # machine was five days older than its row.
    identity_error: str | None = None

    # **Everything the machine needs, not just what makes it itself.**
    # This applied `identity_secrets` alone, so an adopted machine got its
    # token and none of the credentials it needs to *serve* — and adoption is
    # the normal path on Fly, as the comment below says. A single-app fleet
    # would still have crash-looped on `HERMES_DASHBOARD_BASIC_AUTH_*` with the
    # control plane holding the password all along, and `missing_fleet` would
    # have been empty, so the new diagnostic could not have seen it: a worse
    # failure with less observability than having nothing configured.
    #
    # The condition was also wrong in the same way — `and identity_secrets`
    # skipped the fleet's secrets entirely when there was no signing key.
    adopted_secrets = {**fleet, **identity_secrets}
    if handle.adopted and adopted_secrets:
        try:
            impl.apply_secrets(handle.endpoint, adopted_secrets)
        except BackendError as exc:
            # Not fatal. A box without an identity still boots, still talks,
            # and still commits under its own name — it just cannot fetch a
            # git credential. Tearing down a working machine over that would
            # trade a small missing capability for a destroyed one.
            #
            # Recorded in a variable rather than by clearing `identity_secrets`,
            # which is what this did first: that made the failure indistinguishable
            # from having no signing key, and the box was left carrying an event
            # saying "no signing key configured" when the key was fine. A false
            # diagnosis is worse than none — it sends someone to check the one
            # thing that is not broken.
            identity_error = f"apply_secrets failed: {exc}"

    if handle.adopted and runtime == "custom":
        # An adopted machine kept its own image, which on Fly is whatever the
        # app last released: Hermes, or another agent's. Moved onto the
        # agency's, or stopped and said so, never left running a different
        # image than the row names.
        _custom_onto_adopted(store, impl, box, handle.endpoint, image)

    if handle.adopted and screen:
        # An adopted machine kept its own environment and size, so a screen
        # reaches it the way turning one on later does: one `machine update`.
        _screen_onto_adopted(store, impl, box, handle.endpoint, given_memory)

    # Recorded as an event rather than a column: the store has no migration
    # path, so a new column would not appear on an existing fleet. An event
    # does, it is already polymorphic, and `flotta logs <box>` shows it — which
    # is how an operator sees an identity approaching expiry before a clone
    # fails for a reason nothing on the box can explain.
    # Said plainly, and *before* the identity event, because a box missing
    # these does not merely lack a capability — it will not boot at all, and
    # the only symptom is a machine that restarts until Fly gives up.
    if missing_fleet:
        store.add_event(
            "box",
            box.id,
            "fleet_secrets_missing",
            {
                "missing": missing_fleet,
                "reason": "this box cannot serve without them; set them wherever "
                "the control plane runs and recreate it",
            },
        )

    if identity_error:
        store.add_event("box", box.id, "identity_skipped", {"reason": identity_error})
    elif identity_secrets:
        from flotta.auth import verify

        store.add_event(
            "box",
            box.id,
            "identity_minted",
            {"expires_at": verify(identity_secrets["FLOTTA_BOX_TOKEN"]).expires_at},
        )
    else:
        store.add_event(
            "box",
            box.id,
            "identity_skipped",
            {"reason": "no signing key configured; this box cannot fetch git credentials"},
        )

    # `Backend.create` may return before the box is running — the protocol says
    # so, and on a Firecracker pool that will be the normal case. Writing
    # `running` here without asking would reintroduce exactly the lie this
    # milestone closed for `stop_box`: a row claiming a machine is up while it
    # is asleep. So start it, then believe the substrate rather than the plan.
    started_error: str | None = None
    try:
        impl.start(handle.endpoint)
    except BackendError as exc:
        started_error = f"{type(exc).__name__}: {exc}"

    # If `start` returned cleanly, that is evidence the box is up; an
    # unreadable `state()` must not overturn it.
    observed = _observed_state(
        impl, handle.endpoint, assume="stopped" if started_error else "started"
    )
    if observed == "started":
        # Its rules first, while the row still says `provisioning`: nothing can
        # address an agent in that state, so nobody talks to it without them.
        rules_written = _write_rules_at_creation(
            box, handle.endpoint, rules, store=store, backend=impl, by=by
        )
        # Booting from before the row says `running`, so nothing that sees it
        # running writes its config while its first boot may be editing it.
        _BOOTING.add(box.id)
        try:
            store.update_box_status(box.id, "running", endpoint=handle.endpoint)
            store.add_event(
                "box", box.id, "running", {"endpoint": handle.endpoint, "machine_id": handle.id}
            )
            _write_mcp_config_that_waited(box.id, store=store, backend=impl)
        finally:
            _BOOTING.discard(box.id)
        _note_agent_created(store, box)
        return {
            "box_id": box.id,
            "endpoint": handle.endpoint,
            "machine_id": handle.id,
            "status": "running",
            # Only said when rules were asked for: true when they are on the machine.
            **({} if rules_written is None else {"rules_written": rules_written}),
        }

    # The machine exists but is not up. `stopped` is the true statement, and it
    # is recoverable — `flotta start` retries — where `torn_down` would discard
    # a machine that is sitting there costing disk.
    detail = started_error or f"machine is {observed!r} after create"
    if rules is not None and not rules.empty:
        store.add_event(
            "box",
            box.id,
            "rules_write_failed",
            {"detail": f"its machine did not start, so its rules were not written: {detail}"[:500]},
        )
    store.update_box_status(box.id, "stopped", endpoint=handle.endpoint)
    store.add_event(
        "box",
        box.id,
        "stopped",
        {"endpoint": handle.endpoint, "machine_id": handle.id, "reason": detail},
    )
    _note_agent_created(store, box)
    raise BoxNotRunning(
        f"box {box.id} was created ({handle.endpoint}) but is not running: {detail}. "
        f"It is recorded as stopped; `flotta start {box.id}` will retry.",
        box_id=box.id,
        endpoint=handle.endpoint,
    )


def _note_agent_created(store: FleetStore, box: Box) -> None:
    """`agent_created` for the funnel. Never fails the provision."""
    try:
        from flotta.analytics import agent_created

        agent_created(store, box)
    except Exception:
        _log.exception("could not record agent_created for %s", box.id)


def _write_rules_at_creation(
    box: Box,
    endpoint: str,
    rules: Rules | None,
    *,
    store: FleetStore,
    backend: Backend,
    by: str | None,
) -> bool | None:
    """An agent's rules, on its machine before anyone can reach it (FLOTTA-251).

    `None` when none were asked for; otherwise whether they were written.

    **Before the row says `running`.** `set_rules` needs a machine, so rules
    could not be part of creating an agent: a save straight after `POST
    /api/boxes` met a box with no endpoint and was refused. They are not held
    back and written at the next wake, as MCP grants are, because a rule held
    back is a rule not followed. So creation writes them itself, while the row
    is still `provisioning`: no conversation, run or wake reaches an agent in
    that state.

    **After Hermes listens**, for the reason `_write_mcp_config_that_waited`
    gives: its first boot is editing the same file until then. So an agent
    made with rules is `provisioning` until Hermes is up, about as long as it
    takes to be reachable anyway.

    **A failure makes an agent with no rules, and says so.** Nothing is
    recorded as its rules unless the write landed, so its Rules page shows none
    and its timeline has `rules_write_failed`. It is still made: an agent
    without the template's rules is one a person can give them to, and tearing
    it down would spend a provision to say the same thing.
    """
    if rules is None or rules.empty:
        return None
    import json

    try:
        up, why = _wait_for_hermes_at(backend, endpoint)
        if up is False:
            detail: str | None = f"Hermes did not start: {why}"
        else:
            with _rules_lock(box.id):
                result = backend.exec(endpoint, _config_command(config_changes(rules).to_json()))
                if result.exit_code != 0:
                    detail = (result.stderr or result.stdout or "").strip() or "no output"
                else:
                    detail = None
                    store.set_box_rules(box.id, json.dumps(rules.to_store()))
    except Exception as exc:  # noqa: BLE001 - never fail a creation over its rules
        detail = str(exc) or type(exc).__name__
    if detail is not None:
        store.add_event("box", box.id, "rules_write_failed", {"detail": detail[:500], "by": by})
        return False
    store.add_event(
        "box",
        box.id,
        RULES_CHANGED,
        {
            "always": len(rules.always),
            "never": len(rules.never),
            "careful": len(rules.careful),
            "denied_commands": len(rules.denied_commands),
            "disabled_tools": list(rules.disabled_tools),
            "private_conversations": rules.private_conversations,
            "language": rules.language,
            "by": by,
            "reason": "created",
        },
    )
    return True


def _write_mcp_config_that_waited(box_id: str, *, store: FleetStore, backend: Backend) -> None:
    """Tools chosen for an agent while it was being created, written once it is up (FLOTTA-252).

    `set_mcp_grants` marks an agent still being created as pending, and this is
    what comes back for it. Called with the box in `_BOOTING`.

    **The mark is read under the lock a save holds** from looking at the box to
    leaving its mark, and a box with nothing waiting leaves `_BOOTING` under
    that lock too. So a save either left its mark before this looked, or comes
    after and finds an agent it may write to.

    **Nothing is written until Hermes listens** (`_wait_for_hermes`). The image's
    boot steps edit the same `config.yaml` (`box_entrypoint.sh`: approvals,
    skills, the model, the screen), and on a first boot every one of them
    saves. On an image from before FLOTTA-253 each was a read and a save with
    no lock: a config written meanwhile could be put back without its servers
    by a step that read the file first, or read while a step had it
    half-written and saved over that step's own. Those steps now take the
    writer's lock (`flotta.box.config_file`), but the control plane cannot tell
    which image a machine booted, and Hermes has to be listening to be asked to
    reload anyway. It is started after the steps, so its listening means they
    are done, and it has read the file by then.

    Best effort, like the same step in `wake_box`, which writes the config if
    this does not: the grants are in force at the gateway either way, and a
    failure leaves the mark.
    """
    try:
        with _rules_lock(box_id):
            waited = store.mcp_config_pending(box_id)
            if not waited:
                _BOOTING.discard(box_id)
        if not waited:
            return
        box = store.get_box(box_id)
        if box is None or not box.endpoint:
            return
        up, why = _wait_for_hermes(box, backend)
        _BOOTING.discard(box_id)
        if up is False:
            store.add_event(
                "box",
                box_id,
                "mcp_grants_write_failed",
                {"detail": f"not written yet, because Hermes did not start: {why}"[:500]},
            )
            return
        rewrite_mcp_config(box_id, store=store, backend=backend, reason="created")
    except Exception as exc:  # noqa: BLE001 - never fail a creation over discovery
        _log.warning("the pending MCP config of %s was not written: %s", box_id, exc)


def _custom_onto_adopted(
    store: FleetStore, impl: Backend, box: Box, endpoint: str, image: str | None
) -> None:
    """Put an adopted machine on the custom agent's image, or stop it (M17.1)."""
    running = _peek_image(impl, endpoint)
    if image and running and _same_image(running, image):
        return
    try:
        impl.reimage(endpoint, image)
    except Exception as exc:  # noqa: BLE001 - any failure means the wrong image is there
        detail = f"the machine it adopted runs {running or 'an unknown image'}: {exc}"
        store.add_event("box", box.id, "image_not_applied", {"to": image, "error": detail[:400]})
        with contextlib.suppress(Exception):
            impl.stop(endpoint)
        store.update_box_status(box.id, "stopped", endpoint=endpoint)
        raise BoxNotRunning(
            f"box {box.id} adopted a machine that is not on {image}, and moving it failed: "
            f"{detail}. It is stopped; change its image to retry.",
            box_id=box.id,
            endpoint=endpoint,
        ) from exc
    store.add_event("box", box.id, "reimaged", {"reason": "adopted", "from": running, "to": image})


def _peek_endpoint(impl: Backend, box_name: str | None = None) -> str | None:
    """The endpoint `create` would adopt, without creating anything.

    Best-effort and side-effect-free: used only to notice that a machine is
    already spoken for. A backend that cannot answer simply yields None and the
    duplicate check is skipped, because refusing to create on the strength of a
    failed probe would be worse than the duplicate it guards against.
    """
    peek = getattr(impl, "existing_endpoint", None)
    if peek is None:
        return None
    try:
        # Older backends answer for the fleet, newer ones per box. Try the
        # specific question first and fall back rather than requiring every
        # implementation to change at once.
        try:
            return peek(box_name)
        except TypeError:
            return peek()
    except BackendError:
        return None


def _observed_state(impl: Backend, endpoint: str, *, assume: str) -> str:
    """What the substrate says, falling back to what we already know.

    `assume` is what the caller has independent evidence for — a `start()` that
    returned without raising is real evidence the box is up. An earlier version
    caught bare `Exception` and returned `"unknown"`, which meant a flaky
    `state()` *after a successful start* recorded the box as `stopped` while
    the machine was running: the same row-disagrees-with-reality bug this
    milestone exists to remove, pointing the other way.

    Only `BackendError` is tolerated — a substrate that cannot answer. Anything
    else is a bug here and should surface.
    """
    try:
        return impl.state(endpoint)
    except BackendError:
        return assume


@_changes_machine("putting it to sleep")
def stop_box(
    box_id: str,
    *,
    store: FleetStore,
    reason: str = "idle",
    backend: Backend | None = None,
    prefer_suspend: bool = True,
) -> dict[str, Any]:
    """Put a box to sleep — disk retained, CPU released. Idempotent.

    **Real infrastructure since M1.** Under M0 this only wrote a row; the
    container kept running and kept billing while `count_active_boxes()`
    reported zero. It now asks the backend to actually release the CPU, and
    the row is written *after* that succeeds.

    Prefers `suspend` (a Firecracker memory snapshot) and falls back to a cold
    `stop` where the substrate refuses. Measured on a real box, suspend is not
    the *faster* of the two — cold stop reaches `started` in ~0.31s against
    suspend's ~0.43s. What suspend buys is what the VM's uptime counter shows:
    it keeps its memory (44.4s -> 53.5s) where a cold stop resets it (72.1s ->
    6.7s). That is worth nothing today, when a box runs `sleep infinity`, and
    is worth everything once a box runs Hermes as a service — a cold start
    means re-importing the agent before it can think.

    The store still records only ``stopped``. How the CPU was released is a
    substrate detail and lands in the event payload as ``method``; promoting it
    to a fleet status would leak Fly's vocabulary into a state machine that has
    to describe Hetzner and Modal too.
    """
    box = _require_box(store, box_id)
    if box.status == "stopped":
        return {"box_id": box_id, "status": "stopped", "already_stopped": True}

    # Legality before any side effect — an illegal transition must not leave a
    # `stopped` event describing something that never happened.
    if box.status != "running":
        raise ProvisionError(f"box {box_id} is {box.status!r}; only a running box can be stopped")

    # Refuse while work is in flight. Suspending mid-task is a coherent thing to
    # want and is not this milestone: the task's watcher is a *local* process
    # holding a Modal call handle, and freezing the box underneath it would
    # strand that watcher. M6's workspace tier is where mid-task suspend
    # becomes meaningful.
    live = [t.id for t in store.list_tasks(box_id=box_id) if not is_terminal("task", t.status)]
    # A conversation's turn is not work this would strand: it is the door's
    # record of one (M14.6), and a stopped agent ends the conversation anyway.
    turns = [t for t in live if _a_turn(store, t)]
    live = [t for t in live if t not in turns]
    if live:
        raise ProvisionError(
            f"box {box_id} has {len(live)} task(s) still running ({', '.join(live)}); "
            "stopping would not stop the spend, only the bookkeeping. "
            "Wait for them, or use `flotta kill` to cancel and destroy the box."
        )

    impl = _resolve_backend(box, backend)
    try:
        method = _pause(impl, box.endpoint or box_id, prefer_suspend=prefer_suspend)
    except BackendError as exc:
        raise ProvisionError(f"could not stop box {box_id}: {exc}") from exc

    store.add_event(
        "box",
        box_id,
        "stopped",
        {"reason": reason, "previous_status": box.status, "method": method},
    )
    store.update_box_status(box_id, "stopped")
    for turn in turns:
        with contextlib.suppress(InvalidTransitionError):  # its door ended it meanwhile
            store.finish_run(turn, "failed", error_class="stopped")
            store.add_event("task", turn, "failed", {"error": "its agent was stopped"})
    return {
        "box_id": box_id,
        "status": "stopped",
        "already_stopped": False,
        "method": method,
    }


class UpgradeFailed(ProvisionError):
    """The substrate refused or broke while re-imaging a box.

    Distinct from a plain `ProvisionError` here, which means the caller asked
    for something this box cannot do — terminal, mid-provision, no image named.
    Those are actionable by the caller; this one is not, and conflating them
    would answer a flyctl outage with "you asked for the wrong thing".
    """


#: Where Hermes keeps an agent's identity. Matches `HERMES_HOME` in
#: `fly/Dockerfile`; a box that ever moves it would need this to follow.
SOUL_PATH = "/data/hermes/SOUL.md"


@_changes_machine("writing its instructions", wait_s=30.0)
def set_instructions(
    box_id: str,
    instructions: str | None,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Rewrite an agent's standing instructions on its own volume.

    **Why this cannot be a store write.** The row in `box_meta` is a record;
    the copy an agent reads is `SOUL.md` on its volume, written once by the
    entrypoint and never touched again. Changing the record alone would make
    the app describe a persona the agent is not running — the exact class of
    lie FLOTTA-29 spent a milestone removing.

    **Why the change is not live until a conversation restarts.** Hermes
    renders a system prompt once, when a session starts, and keeps it for that
    session's life (FLOTTA-58). So this writes the file and records *when*; it
    is the app, holding the conversation, that starts the fresh one. Nothing
    here restarts the machine: a restart would not help either, because the
    frozen prompt lives in `state.db` on the same volume.

    The content is **base64 in transit**. `exec` runs through `flyctl ssh`,
    where multi-line input is mangled and every shell metacharacter in a
    person's prose is a way to run something else on a machine whose agent has
    root. Base64 is alphabet-only, so the command is a fixed shape no matter
    what was typed.

    Clearing the instructions removes the file rather than writing an empty
    one: Hermes seeds its own default when `SOUL.md` is absent, and an empty
    file would leave an agent with no identity at all.
    """
    hermes_only(store, box_id, "Flotta's instructions")
    import base64

    box = store.get_box(box_id) or store.get_box_by_name(box_id)
    if box is None:
        raise ProvisionError(f"no box {box_id!r}")
    # `stopped` is allowed on purpose: an agent is asleep most of the time, and
    # `exec` starts the machine itself. Only a torn-down box has no volume to
    # write to — refusing a sleeping one would refuse the normal case. A paused
    # one is another matter, since that start would wake it.
    _refuse_held(store, box)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box.name} is {box.status}, so there is no volume to write to")

    _, _, cleaned = validate_box_meta(None, None, instructions)
    impl = _resolve_backend(box, backend)

    if cleaned is None:
        command = f"rm -f {SOUL_PATH}"
    else:
        blob = base64.b64encode(cleaned.encode("utf-8")).decode("ascii")
        # `-d` on GNU coreutils and busybox alike; the box is Ubuntu.
        command = f"printf %s {blob} | base64 -d > {SOUL_PATH}"

    # **The endpoint, not the box id.** Every backend verb is addressed by
    # endpoint; `FlyBackend._addr` treats anything without a `fly://` scheme as
    # a bare *machine id* in the fleet's default app. Passing `box.id` sent it
    # hunting for a machine called `b-…` in the wrong app, which is not an
    # error — it is ninety seconds of polling for a machine that will never
    # appear, then a 500. The fake backend ignores this argument, so the whole
    # suite was green while the live call could not work.
    if not box.endpoint:
        raise ProvisionError(f"box {box.name} has no endpoint, so there is no machine to write to")
    result = impl.exec(box.endpoint, command)
    if result.exit_code != 0:
        detail = (result.stderr or result.stdout or "").strip() or "no output"
        store.add_event("box", box.id, "instructions_write_failed", {"detail": detail[:500]})
        raise ProvisionError(f"could not write {SOUL_PATH} on {box.name}: {detail}")

    current = store.meta_for_box(box.id)
    meta = store.set_box_meta(
        box.id,
        display_name=current.display_name if current else None,
        description=current.description if current else None,
        instructions=cleaned,
    )
    # Written **after** the file, never before: an event saying the persona
    # changed, on a box where the write failed, is a lie in the audit trail
    # that outlives the traceback.
    store.add_event(
        "box",
        box.id,
        INSTRUCTIONS_CHANGED,
        {"chars": len(cleaned) if cleaned else 0, "cleared": cleaned is None},
    )
    return {
        "box_id": box.id,
        "instructions": meta.instructions,
        "changed_at": store.instructions_changed_at(box.id),
    }


@_changes_machine("reading its skills", wait_s=30.0)
def read_agent_skills(
    box_id: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> list[dict[str, Any]]:
    """The agent's own skills, as `flotta.box.skill_list` reads them off its
    volume, for its embed to keep the text-only ones (FLOTTA-289).

    Wakes the machine as `set_instructions` does, since an agent is asleep
    most of the time, and refuses a held one the same way. Reads and writes
    nothing on the machine: the script travels with the command, base64, and
    prints JSON. Deciding which skills an embed may keep is not done here
    (`flotta.embed.skills.classify`).
    """
    hermes_only(store, box_id, "an embed's skills from the agent")
    import base64
    import json
    from pathlib import Path

    from flotta.box import skill_list

    box = store.get_box(box_id) or store.get_box_by_name(box_id)
    if box is None:
        raise ProvisionError(f"no box {box_id!r}")
    _refuse_held(store, box)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box.name} is {box.status}, so there is no volume to read")
    if not box.endpoint:
        raise ProvisionError(f"box {box.name} has no endpoint, so there is no machine to read")
    impl = _resolve_backend(box, backend)
    script = base64.b64encode(Path(skill_list.__file__).read_bytes()).decode("ascii")
    try:
        result = impl.exec(box.endpoint, f"printf %s {script} | base64 -d | {BOX_PYTHON} -")
    except (NotSupported, BackendError) as exc:
        raise ProvisionError(f"{box.name}'s skills cannot be read here: {exc}") from exc
    if result.exit_code != 0:
        detail = (result.stderr or result.stdout or "").strip()[:500] or "no output"
        raise ProvisionError(f"could not read {box.name}'s skills: {detail}")
    try:
        listed = json.loads(result.stdout)["skills"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ProvisionError(f"{box.name}'s skills came back unreadable") from exc
    if not isinstance(listed, list):
        raise ProvisionError(f"{box.name}'s skills came back unreadable")
    return [item for item in listed if isinstance(item, dict)]


#: The box's Python: Hermes's, which has `yaml`, as `box_entrypoint.sh` uses.
BOX_PYTHON = "/opt/hermes-venv/bin/python3"
HERMES_HOME = "/data/hermes"
#: The event that says an agent's rules were written to its `config.yaml`.
RULES_CHANGED = "rules_changed"
#: One save at a time per box, from the write on the machine to the record of
#: it, so the store can't say one save while the machine holds another. Per
#: process: the control plane is one. The box's own lock keeps the file whole
#: whatever happens here.
_RULES_LOCKS: dict[str, threading.Lock] = {}
_RULES_LOCKS_GUARD = threading.Lock()


def _rules_lock(box_id: str) -> threading.Lock:
    with _RULES_LOCKS_GUARD:
        return _RULES_LOCKS.setdefault(box_id, threading.Lock())


def _writable_box(box_id: str, store: FleetStore) -> Box:
    """A box whose `config.yaml` can be written now, or `ProvisionError` saying why not."""
    box = store.get_box(box_id) or store.get_box_by_name(box_id)
    if box is None:
        raise ProvisionError(f"no box {box_id!r}")
    _refuse_held(store, box)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box.name} is {box.status}, so there is no volume to write to")
    if not box.endpoint:
        raise ProvisionError(f"box {box.name} has no endpoint, so there is no machine to write to")
    return box


def _config_command(changes: list[list[Any]]) -> str:
    """Run `flotta.box.rules` on the box with `changes`: the writer travels with them."""
    import base64
    import json
    from pathlib import Path

    from flotta.box import rules as box_rules

    script = base64.b64encode(Path(box_rules.__file__).read_bytes()).decode("ascii")
    payload = base64.b64encode(json.dumps(changes).encode("utf-8")).decode("ascii")
    return f"printf %s {script} | base64 -d | {BOX_PYTHON} - {HERMES_HOME} {payload}"


@_changes_machine("writing its rules", wait_s=30.0)
def set_rules(
    box_id: str,
    rules: Rules,
    *,
    store: FleetStore,
    backend: Backend | None = None,
    by: str | None = None,
) -> dict[str, Any]:
    """Write an agent's rules into its `config.yaml`, then record them (FLOTTA-124).

    **The writer travels with the rules.** `flotta.box.rules` is sent as source,
    base64 like everything else on this path (`set_instructions` says why), and
    run with the box's own Python. An agent made before this module existed
    gets its rules without a new image.

    **When they apply** is `flotta.rules`'s: the next command for what is
    enforced, the next conversation for the rest. As with instructions, nothing
    restarts. Asleep is fine, since `exec` starts the machine; paused is not.
    """
    hermes_only(store, box_id, "tool rules")
    import json

    box = _writable_box(box_id, store)
    impl = _resolve_backend(box, backend)

    with _rules_lock(box.id):
        result = impl.exec(box.endpoint, _config_command(config_changes(rules).to_json()))
        if result.exit_code != 0:
            detail = (result.stderr or result.stdout or "").strip() or "no output"
            store.add_event("box", box.id, "rules_write_failed", {"detail": detail[:500]})
            raise ProvisionError(f"could not write the rules on {box.name}: {detail}")
        store.set_box_rules(box.id, None if rules.empty else json.dumps(rules.to_store()))
    # After the write, as with instructions: the audit trail says what landed.
    store.add_event(
        "box",
        box.id,
        RULES_CHANGED,
        {
            "always": len(rules.always),
            "never": len(rules.never),
            "careful": len(rules.careful),
            "denied_commands": len(rules.denied_commands),
            "disabled_tools": list(rules.disabled_tools),
            "private_conversations": rules.private_conversations,
            "language": rules.language,
            "by": by,
        },
    )
    return rules_of(box.id, store=store)


def rules_of(box_id: str, *, store: FleetStore) -> dict[str, Any]:
    """An agent's rules as the API answers them, with when they were last written."""
    stored = store.box_rules(box_id)
    rules = rules_from_json(stored[0] if stored else None)
    return {"box_id": box_id, "rules": rules.to_json(), "changed_at": stored[1] if stored else None}


#: The event that says an agent's MCP grants were written to its `config.yaml`.
MCP_GRANTS_CHANGED = "mcp_grants_changed"

#: In the command that asks a box's Hermes to reload its MCP servers, and nowhere else.
MCP_RELOAD_MARK = "--flotta-mcp-reload"


def _mcp_reload_command(*, wait: bool = False, only_wait: bool = False) -> str:
    """Run `flotta.box.mcp_reload` on the box: the script travels with the command.

    `wait` when the machine was just started: the script then waits for Hermes
    to listen rather than failing because it is still booting. `only_wait` to
    wait for Hermes to listen and reload nothing (`_wait_for_hermes`).
    """
    import base64
    from pathlib import Path

    from flotta.box import mcp_reload

    script = base64.b64encode(Path(mcp_reload.__file__).read_bytes()).decode("ascii")
    flag = f" {mcp_reload.WAIT_FLAG}" if wait else ""
    if only_wait:
        flag = f" {mcp_reload.ONLY_WAIT_FLAG}"
    return f"printf %s {script} | base64 -d | {BOX_PYTHON} - {MCP_RELOAD_MARK}{flag}"


#: Agents whose first boot isn't known to be over: `create_box` has started the
#: machine and is still to hear Hermes listen (FLOTTA-252). Nothing writes such
#: an agent's MCP config, since its boot is editing the same file. Per process,
#: as `_RULES_LOCKS` is.
_BOOTING: set[str] = set()


def _wait_for_hermes(box: Box, backend: Backend | None) -> tuple[bool | None, str | None]:
    """Wait for a just-created agent's Hermes to listen: `(is it, why not)`.

    `None` on a substrate with no shell, like `just local`'s stand-in, which
    has no boot steps to wait out. Up to `mcp_reload.WAIT_S` on the box.
    """
    assert box.endpoint is not None
    return _wait_for_hermes_at(_resolve_backend(box, backend), box.endpoint)


#: How long creation waits for a new agent's Hermes to listen, in all. A first
#: boot on Fly took under a minute on staging; this is for a slow one.
HERMES_BOOT_S = 240.0


def _wait_for_hermes_at(impl: Backend, endpoint: str) -> tuple[bool | None, str | None]:
    """`_wait_for_hermes`, for a machine whose row has no endpoint yet.

    **Asked in short steps, until `HERMES_BOOT_S` has passed.** Fly ends a
    command on a machine after about 30 seconds, so one long wait was cut off
    on every real first boot, and the agent was made without its rules (seen
    on staging, 2026-11-20: `deadline_exceeded`). Each ask waits
    `mcp_reload.ONLY_WAIT_S` on the machine. An ask that fails outright, as one
    does while the machine is still coming up, is asked again like one that
    answered "not yet".
    """
    deadline = time.monotonic() + HERMES_BOOT_S
    while True:
        try:
            result = impl.exec(endpoint, _mcp_reload_command(only_wait=True))
        except NotSupported:
            return None, None
        except Exception as exc:  # noqa: BLE001 - asked again until the time is up
            why = str(exc) or type(exc).__name__
        else:
            if result.exit_code == 0:
                return True, None
            why = (result.stderr or result.stdout or "").strip() or "no output"
        if time.monotonic() >= deadline:
            return False, why
        time.sleep(HERMES_ASK_EVERY_S)


#: The pause between two asks. An ask that answered "not yet" has already
#: waited on the machine; this is for one that failed at once.
HERMES_ASK_EVERY_S = 2.0


def _reload_mcp(
    box: Box, store: FleetStore, backend: Backend | None, *, wait: bool = False
) -> bool | None:
    """Ask a running agent's Hermes to drop and rediscover its MCP servers. Best effort.

    `None` when nothing was asked: an agent that isn't running reads its config
    when it boots, so it isn't woken for this, and a substrate with no shell has
    no Hermes to ask. The outcome is an event either
    way, and never fails the grant, which is already in force at the gateway.
    """
    if box.status != "running" or not box.endpoint:
        return None
    try:
        result = _resolve_backend(box, backend).exec(box.endpoint, _mcp_reload_command(wait=wait))
    except NotSupported:
        # A substrate with no shell, like `just local`'s stand-in: it has no Hermes
        # to reload, so nothing was asked, rather than a reload that failed.
        return None
    except Exception as exc:  # noqa: BLE001 - best effort, recorded
        detail: str | None = str(exc) or type(exc).__name__
    else:
        detail = (
            None
            if result.exit_code == 0
            else ((result.stderr or result.stdout or "").strip() or "no output")
        )
    if detail is None:
        store.add_event("box", box.id, "mcp_reloaded", {})
        return True
    store.add_event("box", box.id, "mcp_reload_failed", {"detail": detail[:500]})
    return False


def _mcp_token(box: Box, store: FleetStore) -> tuple[str, str]:
    """The gateway's MCP base and a fresh `mcp:call` token for `box`, or `ProvisionError`."""
    from flotta.auth import SCOPE_MCP_CALL, AuthError, box_subject, mint
    from flotta.mcp import mcp_base
    from flotta.settings import layered

    source = layered(store)
    base = mcp_base(source)
    if base is None:
        raise ProvisionError(
            f"there is no gateway for MCP servers to go through. Set ${GATEWAY_URL_ENV} "
            "where the control plane runs."
        )
    try:
        token = mint(
            subject=box_subject(box.id),
            scopes={SCOPE_MCP_CALL},
            ttl_s=MODEL_TOKEN_TTL_S,
            env=dict(source),
            **_tenant_claims(box.org, box.client),
        )
    except AuthError as exc:
        raise ProvisionError(
            "no signing key is configured, so there is no token to give this agent. Set "
            "$FLOTTA_SIGNING_KEY where the control plane runs."
        ) from exc
    return base, token


def _write_mcp_config(
    box: Box,
    store: FleetStore,
    backend: Backend | None,
    *,
    base: str,
    token: str,
    previous: Iterable[str] = (),
) -> str | None:
    """Write `box`'s `flotta-<server>` entries from its grants as they are now.

    Called with `_rules_lock(box.id)` held, so the grants read here are the ones
    in force: a grant saved or revoked meanwhile is either before this read or
    waits for the lock. Writes no grant. Answers why the config couldn't be
    written, or `None`. Clears the box's pending mark when it is written.
    """
    from flotta.mcp import catalogue_of, config_changes, grant_from_row

    grants = [grant_from_row(r.server, r.tools, r.ask_first) for r in store.box_mcp_grants(box.id)]
    servers, _ = catalogue_of(store)
    changes = config_changes(grants, servers, base=base, token=token, previous=previous)
    assert box.endpoint is not None
    try:
        result = _resolve_backend(box, backend).exec(box.endpoint, _config_command(changes))
    except Exception as exc:  # noqa: BLE001 - the grant stands; the config is behind
        return str(exc) or type(exc).__name__
    if result.exit_code != 0:
        return (result.stderr or result.stdout or "").strip() or "no output"
    store.clear_mcp_config_pending(box.id)
    return None


def _mcp_config_waits(box: Box, store: FleetStore) -> tuple[str, str] | None:
    """Why `box`'s MCP config is written later rather than now, or `None` to write it now.

    For a box that isn't terminal. `(waits_for, detail)`: `"created"` for an
    agent with no machine yet, or one whose first boot `create_box` is still
    waiting out (`_BOOTING`), which `create_box` writes once Hermes listens;
    and `"woken"` for one that is asleep, paused or in a suspended org, which
    `wake_box` writes when it is next addressed. None of them is touched now:
    there is nothing to write to, its boot is editing the same file, or
    writing would start a machine that is meant to be down.
    """
    if not box.endpoint or box.id in _BOOTING:
        return "created", f"{box.name} is still being created: its config is written when it is up"
    try:
        _refuse_held(store, box)
    except ProvisionError as exc:
        return "woken", f"{exc} Its config is written when it next wakes."
    if box.status != "running":
        return "woken", f"{box.name} is asleep: its config is written when it next wakes"
    return None


def set_mcp_grants(
    box_id: str,
    grants: tuple[Any, ...],
    *,
    store: FleetStore,
    backend: Backend | None = None,
    by: str | None = None,
) -> dict[str, Any]:
    """Record an agent's MCP grants, then write them into its `config.yaml` (FLOTTA-125).

    Through the FLOTTA-124 writer, under the same lock as the rules, since it
    is the same file. Each grant is a `flotta-<server>` entry pointing at the
    gateway with a fresh `mcp:call` token for this box (`flotta.mcp` says why
    it is written out rather than referred to).

    **Recorded first, written second: the opposite of the rules.** The record
    is what the gateway enforces, so it is the grant; the config is only how
    the agent finds the server. Recorded first, a grant taken away stops on the
    next call even if the machine can't be written, and the answer says the
    config is behind (`written: false`) rather than pretending nothing changed.

    **A sleeping agent isn't woken for it** (`pending: true`). Writing over
    `exec` starts a stopped Fly machine, and the grant is in force at the
    gateway already, so the config waits: `wake_box` writes it when something
    next addresses the agent, before the agent is reached. Unlike the rules
    (FLOTTA-124), which are the agent's own instructions and are written at
    once, waking it if need be: a rule held back would be a rule not followed,
    while a grant held back is still enforced.

    **Nor is anything lost for an agent that can't be written yet** (FLOTTA-252).
    One still being created has no machine, or a machine in its first boot,
    and one that is paused or in a suspended org must not be started: each is
    `pending` too, and `waits_for` says for what (`_mcp_config_waits`). These
    were once recorded and never written, by anything, until somebody saved
    the same grants a second time. What still answers `written: false` with
    nothing pending is a box that is gone, and a write to a running agent that
    failed: that one is not tried again until the grants are next saved.

    **Decided under the lock, from the box as it is then.** `create_box` looks
    for the pending mark under the same lock, so a save that saw an agent still
    being created has left its mark by the time creation looks, and one that
    comes after creation has finished finds the machine and writes to it.

    A running agent is then asked to reload (`reload.mcp`), so a server taken
    away leaves its open conversations too; see `_reload_mcp`.
    """
    hermes_only(store, box_id, "MCP grants")
    import json

    box = store.get_box(box_id) or store.get_box_by_name(box_id)
    if box is None:
        raise ProvisionError(f"no box {box_id!r}")
    base, token = _mcp_token(box, store)
    detail: str | None = None
    waits_for: str | None = None
    with _rules_lock(box.id):
        previous = [g.server for g in store.box_mcp_grants(box.id)]
        store.set_box_mcp_grants(
            box.id,
            [
                (g.server, json.dumps(list(g.tools)) if g.tools is not None else None, g.ask_first)
                for g in grants
            ],
        )
        store.add_event(
            "box", box.id, MCP_GRANTS_CHANGED, {"servers": [g.to_json() for g in grants], "by": by}
        )
        now = store.get_box(box.id) or box
        waits = None if is_terminal("box", now.status) else _mcp_config_waits(now, store)
        if waits is not None:
            store.mark_mcp_config_pending(box.id)
            waits_for, detail = waits
        else:
            if is_terminal("box", now.status):
                detail = f"box {now.name} is {now.status}, so there is no volume to write to"
            else:
                detail = _write_mcp_config(
                    now, store, backend, base=base, token=token, previous=previous
                )
            if detail is not None:
                store.add_event("box", box.id, "mcp_grants_write_failed", {"detail": detail[:500]})
    reloaded = _reload_mcp(now, store, backend) if detail is None else None
    return {
        **mcp_grants_of(box.id, store=store),
        "written": detail is None,
        "pending": waits_for is not None,
        "waits_for": waits_for,
        "detail": detail,
        "reloaded": reloaded,
    }


@_changes_machine("writing its MCP config", wait_s=30.0)
def rewrite_mcp_config(
    box_id: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
    reason: str,
    just_started: bool = False,
) -> bool | None:
    """Write a running agent's MCP config again from its grants as they are. Writes no grant.

    `None` when it wasn't written now: an agent that isn't running keeps its
    pending mark and is written when it next wakes (`wake_box`). True when
    written (and the agent asked to reload), False when the write failed, which
    leaves it pending. For a catalogue change, a wake, and the end of creation.

    `just_started` when the wake started the machine: Hermes may still be booting,
    so the reload waits for it to listen instead of recording a failure.
    """
    box = store.get_box(box_id)
    if box is None or is_terminal("box", box.status) or box.runtime == "custom":
        # A custom agent has no Hermes config to write (M17.1), and is never
        # granted MCP servers; nothing to do, now or on wake.
        return None
    try:
        base, token = _mcp_token(box, store)
    except ProvisionError as exc:
        _log.warning("the MCP config of %s was not rewritten: %s", box_id, exc)
        return False
    with _rules_lock(box.id):
        now = store.get_box(box.id)
        if now is None or now.status != "running" or not now.endpoint:
            store.mark_mcp_config_pending(box.id)
            return None
        detail = _write_mcp_config(now, store, backend, base=base, token=token)
        if detail is not None:
            store.mark_mcp_config_pending(box.id)
            store.add_event("box", box.id, "mcp_grants_write_failed", {"detail": detail[:500]})
            return False
        store.add_event("box", box.id, "mcp_config_rewritten", {"reason": reason})
    _reload_mcp(now, store, backend, wait=just_started)
    return True


def rewrite_mcp_configs(
    servers: Iterable[str],
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, bool | None]:
    """Write again the config of every agent granted any of `servers`, after the
    catalogue changed (FLOTTA-125). Each `{box: written}`, `None` for deferred.

    **No grant is written**, here or below: each agent's config is made from its
    grants read under the config lock (`rewrite_mcp_config`), so a grant saved
    or revoked while this runs is never undone. A server taken off the catalogue
    is refused at the gateway at once, its grant shows as going away, and the
    entry leaves the config. **Only running agents are written now**; a stopped
    one is marked pending and written by `wake_box` when it next wakes, since
    writing over `exec` would start it.
    """
    out: dict[str, bool | None] = {}
    for box_id in store.boxes_granted_mcp(list(servers)):
        out[box_id] = rewrite_mcp_config(box_id, store=store, backend=backend, reason="catalogue")
    return out


def mcp_grants_of(box_id: str, *, store: FleetStore) -> dict[str, Any]:
    """An agent's grants as the API answers them."""
    from flotta.mcp import grant_from_row

    rows = store.box_mcp_grants(box_id)
    return {
        "box_id": box_id,
        "servers": [grant_from_row(r.server, r.tools, r.ask_first).to_json() for r in rows],
        "changed_at": max((r.updated_at for r in rows), default=None),
    }


@_changes_machine("changing its image")
def set_custom_image(
    box_id: str,
    image: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Move a custom agent onto another image of the agency's, keeping its disk (M17.1).

    The row first, then the machine, because `upgrade_box` refuses any image
    the row does not name; if the machine cannot be moved the row goes back,
    so it never names an image nothing runs. The timeline's `reimaged` event
    says what it ran before, which is the history and the way back.
    """
    from flotta.store import validate_image_ref

    box = _require_box(store, box_id)
    if box.runtime != "custom":
        raise CustomRuntimeRefused(
            f"{box.name} runs Hermes on the fleet's image; its image moves with the fleet's"
        )
    store.require_custom_images(box.org)
    new = validate_image_ref(image)
    # One move at a time per agent: two overlapping would each roll the row
    # back over the other's image.
    with _image_lock(box.id):
        previous = _require_box(store, box.id).image
        store.set_box_image(box.id, new)
        try:
            return upgrade_box(
                box.id, store=store, image=new, backend=backend, reason="image", previous=previous
            )
        except Exception:
            # Back only if the machine is not on the new image after all: a
            # timeout can follow a move the substrate did make.
            impl = _resolve_backend(box, backend)
            running = None
            with contextlib.suppress(Exception):
                running = _peek_image(impl, box.endpoint or box.id)
            if previous and not (running and _same_image(running, new)):
                store.set_box_image(box.id, previous)
            raise


_IMAGE_LOCKS: dict[str, threading.Lock] = {}
_IMAGE_LOCKS_GUARD = threading.Lock()


def _image_lock(box_id: str) -> threading.Lock:
    with _IMAGE_LOCKS_GUARD:
        return _IMAGE_LOCKS.setdefault(box_id, threading.Lock())


@_changes_machine("upgrade")
def upgrade_box(
    box_id: str,
    *,
    store: FleetStore,
    image: str | None = None,
    backend: Backend | None = None,
    reason: str = "requested",
    previous: str | None = None,
) -> dict[str, Any]:
    """Move a live agent onto a new image, keeping everything it remembers.

    `previous` is what it ran before when the substrate cannot say (a local
    custom agent, whose "image" is a directory): the timeline's `from` is the
    way back, so it is never left empty when the row knew it (FLOTTA-254).

    The gap this closes: `HERMES_REF` pins what a box image is built from, and
    `just hermes-bump` moves it — but a machine runs the image it was created
    with, so every existing agent stays on whatever Hermes was pinned the day
    it was made, and the distance grows with every bump.

    Destroy-and-recreate is not the workaround. `teardown_box` removes the
    volume, and the volume is the agent: `/data/hermes` holds its memories, its
    skills and its conversation history. The M2 note that "a box's memory
    outlives its machine" was true when destroy was machine-only; it has not
    described `teardown_box` since.

    **An image must be named.** Explicitly, or by `$FLOTTA_FLY_IMAGE` — never
    inferred from the box's own app. With one app per agent, "the app's last
    release" *is* what this machine already runs, so guessing would re-image a
    box to itself and report an upgrade. Refusing is the honest failure.

    Never automatic. Upgrading an agent with months of memory is strictly
    riskier than building a fresh one — `hermes-bump`'s own comment says
    bumping is not mechanical — so this is a verb somebody calls, like
    destroying.
    """
    box = _require_box(store, box_id)
    if is_terminal("box", box.status):
        raise ProvisionError(
            f"box {box_id} is {box.status!r}; there is no machine left to re-image."
        )
    if box.status == "provisioning":
        raise ProvisionError(
            f"box {box_id} is still provisioning. Upgrading mid-create would race the "
            "thread building it; wait for it to settle."
        )

    if box.runtime == "custom":
        # **Never onto the fleet's image** (M17.1). That is Hermes, and every
        # path that re-images (an upgrade with no image named, the fleet's
        # Hermes update) would otherwise turn the agency's own agent into one
        # the rest of Flotta still treats as speaking the box contract. Its
        # image changes only through `set_custom_image`, which writes the row
        # first; here the target must be what the row says.
        target_image = (image or "").strip() or (box.image or "")
        if not box.image or not _same_image(target_image, box.image):
            raise CustomRuntimeRefused(
                f"{box.name} runs its own image ({box.image}); change it with "
                "PUT /api/boxes/{id}/image, never by an upgrade"
            )
    else:
        target_image = (image or "").strip() or _fleet_image()
    if not target_image:
        raise ProvisionError(
            "no image to upgrade to. Pass one explicitly or set $FLOTTA_FLY_IMAGE — "
            "this deliberately does not fall back to the box's own app, because with "
            "one app per agent that is the image it already runs."
        )

    impl = _resolve_backend(box, backend)
    target = box.endpoint or box_id
    # Only the substrate's answer says it is already there: the row's says what
    # it was last recorded on, which an edited local directory, or a move that
    # landed after the row was rolled back, makes untrue.
    peeked = _peek_image(impl, target)
    before = peeked or previous
    if peeked and _same_image(peeked, target_image):
        return {
            "box_id": box_id,
            "image": target_image,
            "already_current": True,
            "previous_image": before,
        }

    try:
        impl.reimage(target, target_image)
    except NotSupported as exc:
        raise ProvisionError(f"this substrate cannot re-image a box: {exc}") from exc
    except BackendError as exc:
        # **Ask the machine, not flyctl** (FLOTTA-177). Fly answers 408 when it
        # stops waiting, and the update carries on and lands minutes later;
        # "nothing was changed" was then a lie on the timeline for good. So
        # wait for the machine to settle and read what it runs.
        landed = _image_after_error(impl, target)
        if landed and _same_image(landed, target_image):
            store.add_event(
                "box",
                box_id,
                "reimaged",
                {
                    "reason": reason,
                    "from": before,
                    "to": landed,
                    "note": f"the substrate answered an error, and the update landed: {exc}"[:500],
                },
            )
            return {
                "box_id": box_id,
                "image": landed,
                "previous_image": before,
                "already_current": False,
            }
        if landed:
            peeked = landed
        # The row is untouched, so the agent is exactly as it was. That is the
        # acceptance criterion that matters: a failed upgrade must not leave a
        # half-migrated box.
        #
        # `UpgradeFailed`, not a bare `ProvisionError`: the substrate broke,
        # which is not the same as the caller asking for something impossible.
        # The API answers the first with 502 and the second with 409, matching
        # `POST /api/boxes`, and the CLI exits 1 rather than 2.
        #
        # The previous image travels in the message because it is the only way
        # back. Without it an operator who wants to undo this has to go and ask
        # the substrate what the box used to run, which is exactly what they
        # cannot do while it is broken.
        ran = (
            f"It still runs {peeked}"
            if peeked
            else f"It was last recorded on {before}"
            if before
            else "What it runs is not known"
        )
        failure = f"could not upgrade box {box_id}: {exc}. {ran}; nothing was changed."
        # Recorded, not only raised. A caller that is still holding the
        # exception can read it; a caller that is not — the app, which asked
        # for this in the background and went back to polling — has nowhere
        # else to learn the upgrade failed, and an upgrade that silently does
        # nothing is indistinguishable from one that has not finished.
        store.add_event(
            "box",
            box_id,
            "upgrade_failed",
            {"reason": reason, "from": before, "to": target_image, "error": str(exc)},
        )
        raise UpgradeFailed(failure) from exc

    after = _peek_image(impl, target)
    store.add_event(
        "box",
        box_id,
        "reimaged",
        {"reason": reason, "from": before, "to": after or target_image},
    )
    return {
        "box_id": box_id,
        "image": after or target_image,
        "previous_image": before,
        "already_current": False,
    }


#: How long to wait, after the substrate answered an error, for the machine to
#: settle before reading what it runs (FLOTTA-177: Fly finished one 31 minutes
#: after answering 408, but most land within a few).
SETTLE_AFTER_ERROR_S = 300.0
SETTLE_POLL_S = 5.0
_STABLE_STATES = ("started", "stopped", "suspended", "gone")


def _image_after_error(impl: Backend, target: str, *, timeout_s: float | None = None) -> str | None:
    """What the machine runs once it has settled, or None when it cannot be read."""
    deadline = time.monotonic() + (SETTLE_AFTER_ERROR_S if timeout_s is None else timeout_s)
    while True:
        state = _observed_state(impl, target, assume="unknown")
        if state in _STABLE_STATES or state == "unknown" or time.monotonic() >= deadline:
            break
        time.sleep(SETTLE_POLL_S)
    return _peek_image(impl, target)


#: The event a rotation writes. The token is never in it — only when it ends
#: and what it may do.
IDENTITY_ROTATED = "identity_rotated"


@_changes_machine("a new identity")
def rotate_identity(
    box_id: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
    ttl_s: int = BOX_TOKEN_TTL_S,
    reason: str = "requested",
) -> dict[str, Any]:
    """Give an existing agent a fresh identity token, on **its own** machine.

    For an identity that is expiring, a signing key that was rotated, or a
    token that predates a scope the agent now needs — M7's `box:peer` was the
    first, and every agent made before it had to be re-minted by hand.

    **The target is the box's endpoint, never configuration.** The recipe this
    replaces took the app from `$FLOTTA_FLY_APP`, which predates one app per
    agent: on the live fleet that is the image-build app, so it would have put
    eng-g's token on the wrong app and left eng-g unchanged. The endpoint is
    the one place that says where an agent actually lives.

    **Only the token, and the box's own password.** `build_identity` also
    produces the machine's id, name, control-plane URL and commit-email domain,
    which were set when the machine was created — re-writing them from whatever
    this process happens to have would be a way to change them by accident.
    They *can* go stale: re-registering after the Railway move left every
    agent calling the old control plane under its old id. Fixing that is a
    deliberate act with its own check, `repair_connection` (FLOTTA-98), which
    compares the machine with this control plane first. The password cannot change that way: it is
    derived from the box's id (FLOTTA-96), and writing it is how an agent made
    before that stops holding the fleet's. Skipped when the control plane has
    no `$FLOTTA_BOX_PASSWORD`, rather than writing a blank one.

    **A sleeping agent stays asleep.** `apply_secrets` deploys without
    `--stage`, which flyctl runs as a restart-only update; its
    `shouldSkipLaunch` skips starting any machine that was not already
    started (flyctl v0.4.102, `internal/command/deploy/machines_launchinput.go`).
    A running agent restarts, which is inherent: the entrypoint reads its
    environment once, at boot.

    The old token stays valid until it expires. Tokens are revoked only by
    rotating the signing key; this does not pretend otherwise.
    """
    from flotta.auth import AuthError, verify
    from flotta.settings import layered

    box = _require_box(store, box_id)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box_id} is {box.status!r}; there is no machine to update.")
    if box.status == "provisioning" or not box.endpoint:
        raise ProvisionError(
            f"box {box_id} is still being created and receives its identity as part of "
            "that; wait for it to settle."
        )

    _, secrets = build_identity(box.id, box.name, org=box.org, client=box.client, ttl_s=ttl_s)
    token = secrets.get("FLOTTA_BOX_TOKEN")
    if not token:
        raise ProvisionError(
            "no signing key is configured, so there is no identity to issue. Set "
            "$FLOTTA_SIGNING_KEY where the control plane runs."
        )
    try:
        claims = verify(token)
    except AuthError as exc:  # pragma: no cover - we just minted it with this key
        raise ProvisionError(f"the new token does not verify: {exc}") from exc

    rewritten = {"FLOTTA_BOX_TOKEN": token}
    fleet_password = (layered(store).get("FLOTTA_BOX_PASSWORD") or "").strip()
    if fleet_password:
        # The door's secret for this agent, under the name its runtime reads.
        secret_name = (
            BOX_SECRET_ENV if box.runtime == "custom" else "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"
        )
        rewritten[secret_name] = box_password(fleet_password, box.id)

    impl = _resolve_backend(box, backend)
    try:
        impl.apply_secrets(box.endpoint, rewritten)
    except BackendError as exc:
        store.add_event(
            "box",
            box.id,
            "identity_rotation_failed",
            {"reason": reason, "error": str(exc)[:400]},
        )
        raise UpgradeFailed(
            f"could not give box {box.name} a new identity: {exc}. Its current one is unchanged."
        ) from exc

    result = {
        "box_id": box.id,
        "name": box.name,
        "expires_at": claims.expires_at,
        "scopes": sorted(claims.scopes),
        # Whether the box now holds its own password rather than the fleet's:
        # the timeline is how to tell which agents a FLOTTA-96 rollout reached.
        "own_password": bool(
            {"HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", BOX_SECRET_ENV} & set(rewritten)
        ),
    }
    store.add_event(
        "box",
        box.id,
        IDENTITY_ROTATED,
        {
            "reason": reason,
            "expires_at": claims.expires_at,
            "scopes": result["scopes"],
            "own_password": result["own_password"],
        },
    )
    return result


#: The events a connection repair writes (FLOTTA-98).
CONNECTION_REPAIRED = "connection_repaired"
CONNECTION_REPAIR_FAILED = "connection_repair_failed"


def _same_url(a: str | None, b: str | None) -> bool:
    return (a or "").strip().rstrip("/") == (b or "").strip().rstrip("/")


def connection_of(box: Any, info: Any, *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Whether `box`'s machine calls this control plane, as itself (FLOTTA-98).

    Every box-side call — a git credential, `flotta-repos`, `flotta-ask` —
    goes to the `FLOTTA_CONTROL_URL` the machine booted with. After the move
    off Railway every agent kept the old address and its pre-move
    `FLOTTA_BOX_ID`, so each of those calls reached a dead host and was
    answered 404; the agent said, correctly, that it had no access, and
    nothing on any screen said why.

    Pure: `info` is the `MachineInfo` the caller already read. `ok` is
    `None` when there is nothing to compare — no machine reading, or a
    control plane that does not know its own address — which is not the
    same as fine and must not be rendered as fine.
    """
    source = os.environ if env is None else env
    wanted = (source.get("FLOTTA_CONTROL_URL") or "").strip()
    has = getattr(info, "control_url", None) if info is not None else None
    has_id = getattr(info, "env_box_id", None) if info is not None else None
    out: dict[str, Any] = {
        "ok": None,
        "control_url": has,
        "wanted_control_url": wanted or None,
        "box_id": has_id,
        "problems": [],
    }
    if info is None or getattr(info, "state", None) == "gone":
        return out
    if not wanted:
        out["problems"].append(
            "this control plane does not know its own address: set $FLOTTA_CONTROL_URL "
            "where it runs, so agents can be pointed at it"
        )
        return out
    problems: list[str] = out["problems"]
    if not has:
        problems.append(
            "it has no control-plane address, so it cannot fetch a git credential, "
            "list its repositories or ask a colleague"
        )
    elif not _same_url(has, wanted):
        problems.append(
            f"it calls {has}, not this control plane ({wanted}), so its git credentials, "
            "repository list and colleagues all fail"
        )
    if has_id and has_id != box.id:
        problems.append(f"it was told it is {has_id}; this agent is {box.id}")
    out["ok"] = not problems
    return out


@_changes_machine("repairing its connection")
def repair_connection(
    box_id: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Point an agent's machine at this control plane, as itself (FLOTTA-98).

    Rewrites whichever of `FLOTTA_CONTROL_URL`, `FLOTTA_BOX_ID` and
    `FLOTTA_BOX_NAME` disagree with this control plane's record, then issues
    a fresh token with `rotate_identity`, so the token names the box this
    store knows too. `rotate_identity` alone deliberately leaves the
    environment alone, on the reasoning that it "has not changed"; a
    re-registration after a move is exactly when it has.

    The commit-email domain is not touched: changing it changes what the
    agent commits as, and nothing about a move makes the old one wrong.

    **Refuses rather than guesses** when this control plane has no
    `$FLOTTA_CONTROL_URL`: writing a blank, or an address inferred from a
    request, would trade one dead host for another.

    A running agent restarts — twice, when its environment was stale: once
    for the environment and once for the token. An asleep one stays asleep
    and takes both when it next wakes.
    """
    box = _require_box(store, box_id)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box_id} is {box.status!r}; there is no machine to repair.")
    if box.status == "provisioning" or not box.endpoint:
        raise ProvisionError(
            f"box {box_id} is still being created and is connected as part of that; "
            "wait for it to settle."
        )
    wanted = (os.environ.get("FLOTTA_CONTROL_URL") or "").strip()
    if not wanted:
        raise ProvisionError(
            "this control plane does not know its own address. Set $FLOTTA_CONTROL_URL "
            "where it runs, then repair again."
        )
    from flotta.auth import resolve_signing_key

    if not resolve_signing_key():
        # Checked before the machine is touched: the token step would refuse
        # after the environment had already been rewritten and restarted.
        raise ProvisionError(
            "no signing key is configured, so there is no identity to issue. Set "
            "$FLOTTA_SIGNING_KEY where the control plane runs, then repair again."
        )

    impl = _resolve_backend(box, backend)
    try:
        info = impl.inspect(box.endpoint)
    except (BackendError, NotSupported, NotImplementedError, AttributeError):
        info = None
    current = {
        "FLOTTA_CONTROL_URL": getattr(info, "control_url", None),
        "FLOTTA_BOX_ID": getattr(info, "env_box_id", None),
    }
    wanted_env = {
        "FLOTTA_CONTROL_URL": wanted,
        "FLOTTA_BOX_ID": box.id,
        "FLOTTA_BOX_NAME": box.name,
    }
    if info is None:
        # Unreadable counts as stale: rewriting a value that was already right
        # costs a restart, leaving a wrong one costs every box-side call.
        changed = dict(wanted_env)
    else:
        changed = {k: wanted_env[k] for k, v in current.items() if not _same_url(v, wanted_env[k])}
        if changed:
            # Not readable from the machine, and free in the same update.
            changed["FLOTTA_BOX_NAME"] = box.name
    if changed:
        applier = getattr(impl, "apply_env", None)
        try:
            if applier is None:
                raise NotSupported(f"{type(impl).__name__} cannot rewrite a machine's environment")
            applier(box.endpoint, changed)
        except (BackendError, NotSupported) as exc:
            store.add_event(
                "box", box.id, CONNECTION_REPAIR_FAILED, {"error": str(exc)[:400], "step": "env"}
            )
            raise UpgradeFailed(
                f"could not point {box.name} at this control plane: {exc}. "
                "Its machine is unchanged."
            ) from exc

    try:
        identity = rotate_identity(box.id, store=store, backend=impl, reason="connection repair")
    except (UpgradeFailed, ProvisionError) as exc:
        # The environment step has already happened by now, so say what it
        # rewrote: "unchanged" in the token step's error is about the token.
        store.add_event(
            "box",
            box.id,
            CONNECTION_REPAIR_FAILED,
            {"error": str(exc)[:400], "step": "token", "rewrote": sorted(changed)},
        )
        raise

    result = {
        "box_id": box.id,
        "name": box.name,
        "control_url": wanted,
        "rewrote": sorted(changed),
        "expires_at": identity["expires_at"],
    }
    store.add_event(
        "box",
        box.id,
        CONNECTION_REPAIRED,
        {"control_url": wanted, "rewrote": result["rewrote"], "was": current["FLOTTA_CONTROL_URL"]},
    )
    return result


def movable_box(box_id: str, store: FleetStore) -> tuple[Box, str]:
    """A box with a settled machine, and the model that machine already runs.

    Not `fleet_model`: a new default reaches no existing agent (FLOTTA-86), and a
    move changes the provider only. Resolved in the order the fleet API reports it
    (`control.app._box_dict`), so the two agree, except that this never falls back
    to today's default: writing a guess would be the model change it must not make.

    Public because the control plane asks before answering `202`: after that, a
    refusal would reach only a log.
    """
    box = _require_box(store, box_id)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box_id} is {box.status!r}; there is no machine to update.")
    # Removing a secret on Fly seems to start a stopped machine (FLOTTA-112).
    _refuse_held(store, box)
    if box.status == "provisioning" or not box.endpoint:
        raise ProvisionError(f"box {box_id} is still being created; wait for it to settle.")
    # Both write `FLOTTA_MODEL`, so a move landing last would undo the change while
    # the store recorded it.
    under_way = model_changes(store, [box.id]).get(box.id)
    if under_way and under_way["state"] == "pending":
        raise ProvisionError(
            f"{box.name} is switching to {under_way['model']}; wait for that to finish."
        )
    model = (
        store.model_for_box(box.id)
        or store.models_given([box.id]).get(box.id)
        or model_given_by_default()
    )
    if not model:
        raise ProvisionError(
            f"nothing records which model {box.name} runs; set its model, then move it."
        )
    return box, model


def _rewrite_provider(
    box: Box,
    impl: Backend,
    store: FleetStore,
    *,
    write: dict[str, str],
    remove: list[str],
    write_failed: str,
    remove_failed: str,
) -> None:
    """Write, then remove, in that order.

    The other order would leave an agent on OpenRouter with no key to call it with.
    A running agent restarts for each. A sleeping one can wake for it: `eng-d` did on
    2 Nov 2026, and idle sleep put it back. `rotate_identity`'s write alone does not, so
    the removal is the likely cause.
    """
    try:
        impl.apply_secrets(box.endpoint, write)
    except BackendError as exc:
        store.add_event(
            "box", box.id, GATEWAY_MOVE_FAILED, {"step": "write", "error": str(exc)[:400]}
        )
        raise UpgradeFailed(f"{write_failed}: {exc}") from exc
    remover = getattr(impl, "remove_secrets", None)
    try:
        if remover is None:
            raise NotSupported(f"{type(impl).__name__} cannot remove a machine's secrets")
        remover(box.endpoint, remove)
    except (BackendError, NotSupported) as exc:
        store.add_event(
            "box", box.id, GATEWAY_MOVE_FAILED, {"step": "remove", "error": str(exc)[:400]}
        )
        raise UpgradeFailed(f"{remove_failed}: {exc}") from exc


@_changes_machine("moving it onto the gateway")
def join_gateway(
    box_id: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Move an existing agent onto the gateway, and take the fleet's key off it.

    One agent at a time, because Hermes behaves differently off OpenRouter's URL
    (`inference.gateway_provider`), and that has to be measured on one before the
    rest. `leave_gateway` is the way back. Synchronous: the control plane runs it on
    a thread, as `set_model`.
    """
    hermes_only(store, box_id, "moving it on or off the gateway")
    from flotta.auth import AuthError
    from flotta.settings import layered

    source = layered(store)
    if not gateway_url(source):
        raise ProvisionError(
            f"there is no gateway to move to. Set ${GATEWAY_URL_ENV} where the control plane runs."
        )
    box, model = movable_box(box_id, store)
    try:
        secrets = gateway_secrets(box.id, model, env=source, org=box.org, client=box.client)
    except AuthError as exc:
        raise ProvisionError(
            "no signing key is configured, so there is no token to give this agent. Set "
            "$FLOTTA_SIGNING_KEY where the control plane runs."
        ) from exc
    _rewrite_provider(
        box,
        _resolve_backend(box, backend),
        store,
        write=secrets,
        remove=["OPENROUTER_API_KEY"],
        write_failed=f"could not move {box.name}, which still calls its provider directly",
        remove_failed=f"{box.name} now calls the gateway, and still holds the provider's key",
    )
    via = secrets["FLOTTA_MODEL_BASE_URL"]
    store.add_event("box", box.id, GATEWAY_JOINED, {"via": via, "model": model})
    # An agent already on a gateway is joined again when the gateway moves (it left
    # Render for Fly on 7 Nov 2026), and its MCP entries name the gateway too. Left
    # alone they would keep calling the old address. A sleeping agent is marked
    # pending and written when it wakes, as for a catalogue change.
    if store.box_mcp_grants(box.id):
        rewrite_mcp_config(box.id, store=store, backend=backend, reason="gateway")
    return {"box_id": box.id, "name": box.name, "model": model, "via": via}


@_changes_machine("moving it off the gateway")
def leave_gateway(
    box_id: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Put an agent back on the provider directly: the way back from `join_gateway`.

    Needs the control plane to still hold the key, so it has to outlive the last
    agent's move.
    """
    hermes_only(store, box_id, "moving it on or off the gateway")
    from flotta.inference import provider_secrets
    from flotta.settings import layered

    source = layered(store)
    base_url = (source.get("FLOTTA_MODEL_BASE_URL") or "").strip()
    api_key = (source.get("FLOTTA_API_KEY") or "").strip()
    box, model = movable_box(box_id, store)
    if not (base_url and api_key):
        raise ProvisionError(
            "there is no provider to go back to. Set $FLOTTA_MODEL_BASE_URL and "
            "$FLOTTA_API_KEY where the control plane runs."
        )
    _rewrite_provider(
        box,
        _resolve_backend(box, backend),
        store,
        write=provider_secrets(model, base_url, api_key),
        remove=["FLOTTA_GATEWAY_UPSTREAM"],
        write_failed=f"could not move {box.name}, which still calls the gateway",
        remove_failed=f"{box.name} calls its provider directly, with a stale gateway setting",
    )
    store.add_event("box", box.id, GATEWAY_LEFT, {"via": base_url, "model": model})
    return {"box_id": box.id, "name": box.name, "model": model, "via": base_url}


#: The event a model change writes.
MODEL_SET = "model_set"
#: A model change accepted and under way on a thread (FLOTTA-99), and one that
#: could not be written to the machine. `MODEL_SET` is the success.
MODEL_CHANGE_STARTED = "model_change_started"
MODEL_CHANGE_FAILED = "model_change_failed"
#: How long a started change counts as under way with no outcome recorded.
#: A change takes a restart, a minute or two; one older than this was cut off
#: by the control plane itself restarting, and saying "restarting" for ever
#: would be the window lying the other way.
MODEL_CHANGE_STALE_S = 10 * 60


def model_given_by_default(env: Mapping[str, str] | None = None) -> str | None:
    """What an agent with no `model_set` record was given: the environment's
    `FLOTTA_MODEL`, not the stored setting (FLOTTA-99).

    Such an agent predates FLOTTA-39, which first recorded the model at
    creation, and the settings table (FLOTTA-41) came after that, so the
    environment is the only default it can have been made with. Falling back
    to the stored default instead claimed it ran whatever the operator chose
    *later* — which is how "an earlier fleet default" never appeared.
    """
    env = os.environ if env is None else env
    return (env.get("FLOTTA_MODEL") or "").strip() or None


def model_change_of(event: Any, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Where an agent's latest model change stands, from its latest
    `model_change_started` / `model_change_failed` / `model_set` event.

    `{"state": "pending", ...}` while one is under way, `{"state": "failed",
    ...}` when the last one could not be applied, and None when there is
    nothing to say: no change, a finished one, or a start too old to still be
    running (`MODEL_CHANGE_STALE_S`).
    """
    if event is None or event.type == MODEL_SET:
        return None
    payload = event.payload or {}
    out = {"model": payload.get("model"), "at": event.ts}
    if event.type == MODEL_CHANGE_FAILED:
        return {**out, "state": "failed", "detail": payload.get("error")}
    if event.type != MODEL_CHANGE_STARTED:
        return None
    try:
        started = datetime.fromisoformat(event.ts)
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    if ((now or datetime.now(UTC)) - started).total_seconds() > MODEL_CHANGE_STALE_S:
        return None
    return {**out, "state": "pending"}


def model_changes(store: FleetStore, box_ids: list[str]) -> dict[str, dict[str, Any]]:
    """`model_change_of` for each of `box_ids` that has something to say."""
    latest = store.latest_box_events(
        box_ids, (MODEL_SET, MODEL_CHANGE_STARTED, MODEL_CHANGE_FAILED)
    )
    found = {box_id: model_change_of(event) for box_id, event in latest.items()}
    return {box_id: change for box_id, change in found.items() if change}


def fleet_model(
    store: FleetStore | None = None, env: Mapping[str, str] | None = None
) -> str | None:
    """The model an agent without its own runs, or None if the fleet has none."""
    from flotta.settings import layered

    source = layered(store, env) if store is not None else (os.environ if env is None else env)
    return (source.get("FLOTTA_MODEL") or "").strip() or None


def allowed_models(
    store: FleetStore | None = None, env: Mapping[str, str] | None = None
) -> list[str]:
    """The models an agent may be given (FLOTTA-85): the fleet's default first,
    then `FLOTTA_MODELS`, each once.

    The operator's list, because every agent calls its model with the fleet's
    one key: whoever picks the model, the operator pays for it. Empty when the
    fleet has neither, and then no agent can be given a model of its own.
    """
    from flotta.settings import layered

    source = layered(store, env) if store is not None else (os.environ if env is None else env)
    listed = (source.get("FLOTTA_MODELS") or "").replace("\n", ",").split(",")
    models = [m for m in [fleet_model(store, env), *(p.strip() for p in listed)] if m]
    return list(dict.fromkeys(models))


def models_for_box(
    box_id: str, store: FleetStore, env: Mapping[str, str] | None = None
) -> list[str]:
    """The models a call from this agent may name (FLOTTA-106): the fleet's, and
    whatever it already runs, since taking a model off the list changes nobody on it.

    Compared exactly, so `:online` or any other variant has to be listed itself.

    Not `model_given_by_default`: `env` is the gateway's, not the control plane's that
    such an agent was made with, and a `FLOTTA_MODEL` left on it would be a model the
    fleet page can't remove. So an agent with no `model_set` record, on a default
    that has since left the list, is refused until it is given a model.
    """
    runs = [store.model_for_box(box_id), store.models_given([box_id]).get(box_id)]
    return list(dict.fromkeys([*allowed_models(store, env), *(m for m in runs if m)]))


def allowed_model(model: str, store: FleetStore) -> str:
    """`model` validated and on the fleet's list, or `InvalidModel`.

    Here rather than only in the API so that every path meets it: the routes,
    `flotta create --model`, and any later caller of `set_model`. Called before
    a substrate is touched, so a refused model costs nothing.
    """
    from flotta.inference import InvalidModel, validate_model

    model = validate_model(model)
    allowed = allowed_models(store)
    if model not in allowed:
        listed = ", ".join(allowed) or "none: the fleet has no models set"
        raise InvalidModel(
            f"{model} is not one of the fleet's models ({listed}). "
            "The fleet's operator chooses which models agents may use."
        )
    return model


def _model_plan(box_id: str, model: str | None, store: FleetStore) -> tuple[Any, str | None, str]:
    """The box, the model it is to have of its own (None: the fleet's), and
    the model its machine will be given — or the refusal, before anything is
    touched."""
    wanted = None if model is None else allowed_model(model, store)
    box = _require_box(store, box_id)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box_id} is {box.status!r}; there is no machine to change.")
    if box.status == "provisioning" or not box.endpoint:
        raise ProvisionError(
            f"box {box_id} is still being created. Its model is set as part of that; "
            "wait for it to settle."
        )
    effective = wanted or fleet_model(store)
    if not effective:
        raise ProvisionError(
            "this fleet has no model configured (FLOTTA_MODEL on the control plane), "
            "so there is no default to fall back to."
        )
    return box, wanted, effective


def begin_model_change(box_id: str, model: str | None, *, store: FleetStore) -> dict[str, Any]:
    """Accept a model change that `set_model` will then make on a thread
    (FLOTTA-99), or refuse it now.

    The change itself waits for Fly to restart a running agent, which is
    longer than the web app gives a call: answering after it is how a change
    that worked arrived as "the control plane did not answer". So every
    refusal a caller can act on happens here, and `model_change_started`
    tells the window a restart is coming — which is also what lets an open
    conversation reconnect by itself instead of showing an error.

    One change at a time per agent: a second started while the first is
    under way would race it to the machine, and whichever `secrets import`
    landed last would win regardless of which the store recorded.
    """
    box, wanted, effective = _model_plan(box_id, model, store)
    under_way = model_changes(store, [box.id]).get(box.id)
    if under_way and under_way["state"] == "pending":
        raise ProvisionError(
            f"{box.name} is already switching to {under_way['model']}; wait for that to finish."
        )
    source = "agent" if wanted else "fleet"
    store.add_event("box", box.id, MODEL_CHANGE_STARTED, {"model": effective, "source": source})
    return {"box_id": box.id, "name": box.name, "model": effective, "source": source}


@_changes_machine("a model change")
def set_model(
    box_id: str,
    model: str | None,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Change the model an agent runs. None means "the fleet default".

    Writes `FLOTTA_MODEL` to the agent's own machine, the same way
    `rotate_identity` writes its token: a running agent restarts and its boot
    step rewrites Hermes's `config.yaml`; a sleeping one stays asleep and does
    so when it next wakes. The endpoint and key are untouched — they were set
    at creation and stay the fleet's.

    **Substrate first, row second.** If the machine cannot be updated, the
    store still says what the agent really runs, and `model_change_failed`
    says why — which also ends a change `begin_model_change` started.

    Synchronous: the control plane runs it on a thread (FLOTTA-99).
    """
    hermes_only(store, box_id, "choosing its model")
    box, wanted, effective = _model_plan(box_id, model, store)
    default = fleet_model(store)

    impl = _resolve_backend(box, backend)
    try:
        impl.apply_secrets(box.endpoint, {"FLOTTA_MODEL": effective})
    except BackendError as exc:
        store.add_event(
            "box", box.id, MODEL_CHANGE_FAILED, {"model": effective, "error": str(exc)[:400]}
        )
        raise UpgradeFailed(
            f"could not change {box.name}'s model: {exc}. It still runs "
            f"{store.model_for_box(box.id) or default}."
        ) from exc

    store.set_box_model(box.id, wanted)
    source = "agent" if wanted else "fleet"
    store.add_event(
        "box", box.id, MODEL_SET, {"model": effective, "source": source, "reason": "changed"}
    )
    return {"box_id": box.id, "name": box.name, "model": effective, "source": source}


#: An agent's size recorded (FLOTTA-157): what it was created with, or a
#: resize that reached the machine. The payload's `memory_mb` is the latest.
SIZE_SET = "size_set"
#: A resize accepted and under way on a thread, and one the substrate refused.
#: The same three-event shape as a model change, for the same window.
SIZE_CHANGE_STARTED = "size_change_started"
SIZE_CHANGE_FAILED = "size_change_failed"
#: How long a started resize counts as under way with no outcome recorded:
#: `MODEL_CHANGE_STALE_S`'s reasoning, and a resize is the same one restart.
SIZE_CHANGE_STALE_S = MODEL_CHANGE_STALE_S


class InvalidSize(ProvisionError, ValueError):
    """A memory size that is not on `MEMORY_SIZES_MB`."""


def _checked_size(memory_mb: object) -> int:
    try:
        return check_memory_mb(memory_mb)
    except ValueError as exc:
        raise InvalidSize(str(exc)) from exc


def _memory_of_label(label: str | None) -> int | None:
    """2048 from `machine:shared-1x-2048`; None from anything else."""
    tail = (label or "").rpartition("-")[2]
    return int(tail) if tail.isdigit() else None


def _instant_of(text: str | None) -> datetime | None:
    try:
        moment = datetime.fromisoformat(text or "")
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def box_sizes(store: FleetStore, box_ids: list[str]) -> dict[str, int]:
    """Each agent's memory in MB, as far as the store knows, without asking Fly.

    The newer of two records. The latest `size_set`, written at creation and
    by every resize that landed; and what the hourly metering sweep last read
    off the machine, stamped with the hour it closed. The sweep is up to an
    hour behind a resize made here, and the only one to see a resize made
    anywhere else (`fly machine update`) — so trusting the event for ever left
    such an agent showing a size it no longer had, and answering
    `already_current` to the resize that would have put it back.

    Not `inspect` per request: it is a `flyctl` subprocess, and the fleet list
    would be one per agent. Absent when neither says, which the window shows
    as unknown rather than guessed.
    """
    found: dict[str, tuple[datetime | None, int]] = {}
    for box_id, event in store.latest_box_events(box_ids, (SIZE_SET,)).items():
        value = (event.payload or {}).get("memory_mb")
        if isinstance(value, int) and not isinstance(value, bool):
            found[box_id] = (_instant_of(event.ts), value)
    for box_id, (label, read_at) in store.machine_labels(box_ids).items():
        memory = _memory_of_label(label)
        if memory is None:
            continue
        when = _instant_of(read_at)
        recorded = found.get(box_id)
        if recorded is None or (when is not None and (recorded[0] is None or when > recorded[0])):
            found[box_id] = (when, memory)
    return {box_id: memory for box_id, (_, memory) in found.items()}


def size_change_of(event: Any, *, now: datetime | None = None) -> dict[str, Any] | None:
    """`{"memory_mb", "since"}` while a resize is under way, else None.

    Only the pending state, unlike `model_change_of`: a resize that failed
    leaves the machine the size it was, which `memory_mb` already says, and
    the timeline's `size_change_failed` says why.
    """
    if event is None or event.type != SIZE_CHANGE_STARTED:
        return None
    try:
        started = datetime.fromisoformat(event.ts)
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    if ((now or datetime.now(UTC)) - started).total_seconds() > SIZE_CHANGE_STALE_S:
        return None
    return {"memory_mb": (event.payload or {}).get("memory_mb"), "since": event.ts}


def size_changes(store: FleetStore, box_ids: list[str]) -> dict[str, dict[str, Any]]:
    """`size_change_of` for each of `box_ids` with a resize under way."""
    latest = store.latest_box_events(box_ids, (SIZE_SET, SIZE_CHANGE_STARTED, SIZE_CHANGE_FAILED))
    found = {box_id: size_change_of(event) for box_id, event in latest.items()}
    return {box_id: change for box_id, change in found.items() if change}


def _size_plan(box_id: str, memory_mb: object, store: FleetStore) -> tuple[Box, int, int | None]:
    """The box, the size it is to have, and the size it has (None: unknown) —
    or the refusal, before anything is touched."""
    wanted = _checked_size(memory_mb)
    box = _require_box(store, box_id)
    if box.screen:
        # Here, so the API, the CLI and anything else that resizes meet it.
        check_screen_size(wanted, name=box.name)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box_id} is {box.status!r}; there is no machine to resize.")
    if box.status == "provisioning" or not box.endpoint:
        raise ProvisionError(
            f"box {box_id} is still being created; wait for it to settle before resizing it."
        )
    return box, wanted, box_sizes(store, [box.id]).get(box.id)


class ResizeNotSupported(ProvisionError):
    """This agent's substrate cannot change a machine's size (a local stand-in)."""


def begin_resize(
    box_id: str,
    memory_mb: object,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Accept a resize that `resize_box` will then make on a thread, or refuse
    it now (FLOTTA-157).

    `begin_model_change`'s shape, for its reason: Fly restarts a running agent
    to resize it, which outlasts the web app's ten seconds, so every refusal a
    caller can act on happens here and `size_change_started` tells the window
    a restart is coming. An agent already that size answers
    `already_current` and records nothing — there is no restart to warn of.
    """
    box, wanted, current = _size_plan(box_id, memory_mb, store)
    out = {"box_id": box.id, "name": box.name, "memory_mb": wanted}
    # The substrate's own refusals, asked before anything is recorded: one that
    # cannot resize at all, or a machine that cannot have this size (a Fly
    # performance CPU needs 2 GB). Either answered on the thread would show
    # "resizing" for something that was never going to happen.
    try:
        _resolve_backend(box, backend).check_resize(box.endpoint, wanted)
    except NotSupported as exc:
        raise ResizeNotSupported(f"{box.name} cannot be resized: {exc}") from exc
    except SizeRefused as exc:
        raise InvalidSize(f"{box.name} cannot have {wanted} MB: {exc}") from exc
    except BackendError as exc:
        raise ProvisionError(f"could not check whether {box.name} can be resized: {exc}") from exc
    if size_changes(store, [box.id]).get(box.id):
        raise ProvisionError(f"{box.name} is already being resized; wait for that to finish.")
    if screen_changes(store, [box.id]).get(box.id):
        # A screen going on may be resizing it to the minimum already.
        raise ProvisionError(
            f"{box.name}'s screen is being changed; wait for that to finish before resizing it."
        )
    if current == wanted:
        return {**out, "already_current": True}
    store.add_event("box", box.id, SIZE_CHANGE_STARTED, {"memory_mb": wanted, "from": current})
    return out


@_changes_machine("a size change")
def resize_box(
    box_id: str,
    memory_mb: object,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Give an agent's machine `memory_mb` of memory, keeping its volume.

    **Substrate first, row second**, as `set_model` is: a machine Fly refused
    to resize is still the size it was, so `size_set` is written only once
    `Backend.resize` returns, and `size_change_failed` otherwise — which also
    ends a resize `begin_resize` started. A running agent restarts; an asleep
    one stays asleep and wakes at its new size.

    Metering follows by itself: the hourly sweep reads the machine's size from
    the substrate (`flotta.metering`), so hours after the next sweep are priced
    at the new size. Synchronous: the control plane runs it on a thread.
    """
    box, wanted, current = _size_plan(box_id, memory_mb, store)
    impl = _resolve_backend(box, backend)
    try:
        impl.resize(box.endpoint, wanted)
    except BackendError as exc:
        store.add_event(
            "box", box.id, SIZE_CHANGE_FAILED, {"memory_mb": wanted, "error": str(exc)[:400]}
        )
        still = f"{current} MB" if current else "the size it was"
        raise UpgradeFailed(f"could not resize {box.name}: {exc}. It still has {still}.") from exc
    store.add_event(
        "box", box.id, SIZE_SET, {"memory_mb": wanted, "from": current, "reason": "resized"}
    )
    return {"box_id": box.id, "name": box.name, "memory_mb": wanted}


#: The env var that tells a box whether it has a screen (`flotta.box.screen`).
SCREEN_ENV_KEY = "FLOTTA_SCREEN"
#: An agent's screen recorded (FLOTTA-208): chosen at creation, or a change that
#: reached the machine. The payload's `screen` is the latest.
SCREEN_SET = "screen_set"
#: A screen change accepted and under way on a thread, and one the substrate
#: refused: the model change's three events, for the same window.
SCREEN_CHANGE_STARTED = "screen_change_started"
SCREEN_CHANGE_FAILED = "screen_change_failed"
SCREEN_CHANGE_STALE_S = MODEL_CHANGE_STALE_S


class ScreenTooSmall(InvalidSize):
    """A size below `SCREEN_MIN_MEMORY_MB` for an agent with a screen."""


class ScreenNeedsResize(ProvisionError):
    """Turning a screen on would resize the agent, and the caller may not.

    The size is what the agency pays for the machine, which is an owner's
    choice (`PUT /size`). A screen on an agent already big enough, or turning
    one off, changes no size and is anyone's who may change the agent.
    """


def check_screen_size(memory_mb: int | None, *, name: str | None = None) -> None:
    """`ScreenTooSmall` if a screen agent is being given less than the minimum.

    None is "nothing named", which the caller then makes the minimum. One check
    for creation, a caller's spec and every resize, so no path makes a screen
    agent smaller than its screen needs.
    """
    if memory_mb is not None and memory_mb < SCREEN_MIN_MEMORY_MB:
        who = name or "an agent with a screen"
        raise ScreenTooSmall(
            f"{who} needs at least {SCREEN_MIN_MEMORY_MB} MB: its desktop and browser "
            f"take about 1 GB on top of the agent's own, so {memory_mb} MB would leave "
            "it killed for memory. Turn the screen off first to make it smaller."
        )


def screen_change_of(event: Any, *, now: datetime | None = None) -> dict[str, Any] | None:
    """`{"screen", "memory_mb", "since"}` while a screen change is under way, else None.

    `memory_mb` is the size it is being resized to as part of the change, or
    None when the size stays.
    """
    if event is None or event.type != SCREEN_CHANGE_STARTED:
        return None
    started = _instant_of(event.ts)
    if started is None:
        return None
    if ((now or datetime.now(UTC)) - started).total_seconds() > SCREEN_CHANGE_STALE_S:
        return None
    payload = event.payload or {}
    return {
        "screen": payload.get("screen"),
        "memory_mb": payload.get("memory_mb"),
        "since": event.ts,
    }


def screen_changes(store: FleetStore, box_ids: list[str]) -> dict[str, dict[str, Any]]:
    """`screen_change_of` for each of `box_ids` with a screen change under way."""
    latest = store.latest_box_events(
        box_ids, (SCREEN_SET, SCREEN_CHANGE_STARTED, SCREEN_CHANGE_FAILED)
    )
    found = {box_id: screen_change_of(event) for box_id, event in latest.items()}
    return {box_id: change for box_id, change in found.items() if change}


def _screen_plan(
    box_id: str, screen: bool, store: FleetStore, backend: Backend | None
) -> tuple[Box, int | None, int | None]:
    """The box, the size the change resizes it to (None: it keeps its size),
    and the size it has (None: unknown) — or the refusal, before anything is
    touched.

    **On** resizes an agent below the minimum, or of unknown size, to the
    minimum, in the same restart. A substrate with no size to change (a local
    stand-in) gets the screen without a resize: there is no machine for the
    size to be too small. **Off** keeps the size; the owner can size down
    afterwards.
    """
    if not isinstance(screen, bool):
        raise ProvisionError(f"screen must be true or false, got {screen!r}")
    box = _require_box(store, box_id)
    if is_terminal("box", box.status):
        raise ProvisionError(f"box {box_id} is {box.status!r}; there is no machine to change.")
    if box.status == "provisioning" or not box.endpoint:
        raise ProvisionError(
            f"box {box_id} is still being created; wait for it to settle before changing its "
            "screen."
        )
    current = box_sizes(store, [box.id]).get(box.id)
    if not screen or (current is not None and current >= SCREEN_MIN_MEMORY_MB):
        return box, None, current
    try:
        _resolve_backend(box, backend).check_resize(box.endpoint, SCREEN_MIN_MEMORY_MB)
    except NotSupported:
        return box, None, current
    except SizeRefused as exc:
        raise InvalidSize(
            f"{box.name} cannot have a screen: it needs {SCREEN_MIN_MEMORY_MB} MB, and {exc}"
        ) from exc
    except BackendError as exc:
        raise ProvisionError(f"could not check whether {box.name} can be resized: {exc}") from exc
    return box, SCREEN_MIN_MEMORY_MB, current


def begin_screen_change(
    box_id: str,
    screen: bool,
    *,
    store: FleetStore,
    backend: Backend | None = None,
    may_resize: bool = True,
) -> dict[str, Any]:
    """Accept a screen change that `set_screen` will then make on a thread, or
    refuse it now (FLOTTA-208).

    `may_resize=False` refuses, with `ScreenNeedsResize` and nothing recorded,
    a change that would resize the agent: the caller is not its owner.

    `begin_resize`'s shape: the change restarts a running agent, so every
    refusal comes first. `screen_change_started` says it is under way, and
    `size_change_started` too when it resizes, so the window shows both. An
    agent whose screen is already that answers `already_current` and records
    nothing.
    """
    box, resize_to, current = _screen_plan(box_id, screen, store, backend)
    out: dict[str, Any] = {
        "box_id": box.id,
        "name": box.name,
        "screen": screen,
        "memory_mb": resize_to or current,
        "resized": resize_to is not None,
    }
    if screen_changes(store, [box.id]).get(box.id):
        raise ProvisionError(f"{box.name}'s screen is already being changed; wait for that.")
    if size_changes(store, [box.id]).get(box.id):
        raise ProvisionError(f"{box.name} is being resized; wait for that to finish.")
    if box.screen == screen:
        return {**out, "resized": False, "memory_mb": current, "already_current": True}
    if resize_to is not None and not may_resize:
        has = f"{current} MB" if current else "an unknown size"
        raise ScreenNeedsResize(
            f"a screen needs {SCREEN_MIN_MEMORY_MB} MB and {box.name} has {has}, so turning "
            "it on resizes the agent, and only the org's owner may choose an agent's size."
        )
    store.add_event(
        "box", box.id, SCREEN_CHANGE_STARTED, {"screen": screen, "memory_mb": resize_to}
    )
    if resize_to is not None:
        store.add_event(
            "box",
            box.id,
            SIZE_CHANGE_STARTED,
            {"memory_mb": resize_to, "from": current, "reason": "screen"},
        )
    return out


@_changes_machine("switching its screen")
def set_screen(
    box_id: str,
    screen: bool,
    *,
    store: FleetStore,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Give an agent a screen, or take it away (FLOTTA-208).

    Writes `FLOTTA_SCREEN` to the agent's machine as plain environment, and
    the boot step `flotta.box.screen` turns Hermes's Bot Desktop on or the
    desktop and browser toolsets off. Turning it on for an agent below
    `SCREEN_MIN_MEMORY_MB` resizes it in the **same** `machine update`, so it
    is one restart; a sleeping agent stays asleep and wakes with both.

    **Substrate first, row second**, as `resize_box` is: the row says the agent
    has a screen only once its machine has been told.
    """
    hermes_only(store, box_id, "a screen")
    box, resize_to, current = _screen_plan(box_id, screen, store, backend)
    impl = _resolve_backend(box, backend)
    env = {SCREEN_ENV_KEY: "1" if screen else "0"}
    given: int | None = None
    try:
        if resize_to is not None:
            # A floor, not a size: a machine bigger than the store knew (one
            # resized by hand) keeps its memory and still gets the switch.
            given = impl.resize(box.endpoint, resize_to, env=env, at_least=True)
        else:
            impl.apply_env(box.endpoint, env)
    except BackendError as exc:
        error = str(exc)[:400]
        store.add_event("box", box.id, SCREEN_CHANGE_FAILED, {"screen": screen, "error": error})
        if resize_to is not None:
            store.add_event(
                "box", box.id, SIZE_CHANGE_FAILED, {"memory_mb": resize_to, "error": error}
            )
        state = "has a screen" if box.screen else "has no screen"
        raise UpgradeFailed(
            f"could not change {box.name}'s screen: {exc}. It still {state}."
        ) from exc
    store.set_box_screen(box.id, screen)
    store.add_event("box", box.id, SCREEN_SET, {"screen": screen, "reason": "changed"})
    now = given if isinstance(given, int) and not isinstance(given, bool) else resize_to
    if resize_to is not None:
        store.add_event(
            "box",
            box.id,
            SIZE_SET,
            {"memory_mb": now, "from": current, "reason": "screen"},
        )
    return {
        "box_id": box.id,
        "name": box.name,
        "screen": screen,
        "memory_mb": now or current,
        "resized": resize_to is not None and now == resize_to and now != current,
    }


def _screen_onto_adopted(
    store: FleetStore, impl: Backend, box: Box, endpoint: str, given_memory: int | None
) -> None:
    """A screen onto a machine `create` adopted rather than made, which kept its
    own environment and size. A failure takes the screen off the row rather
    than leave it claiming one the machine was never told about."""
    try:
        if given_memory is None or given_memory < SCREEN_MIN_MEMORY_MB:
            try:
                now = impl.resize(
                    endpoint, SCREEN_MIN_MEMORY_MB, env={SCREEN_ENV_KEY: "1"}, at_least=True
                )
            except NotSupported:
                impl.apply_env(endpoint, {SCREEN_ENV_KEY: "1"})
            else:
                if not isinstance(now, int) or isinstance(now, bool):
                    now = SCREEN_MIN_MEMORY_MB
                store.add_event(
                    "box",
                    box.id,
                    SIZE_SET,
                    {"memory_mb": now, "from": given_memory, "reason": "screen"},
                )
        else:
            impl.apply_env(endpoint, {SCREEN_ENV_KEY: "1"})
    except BackendError as exc:
        store.set_box_screen(box.id, False)
        store.add_event(
            "box",
            box.id,
            SCREEN_CHANGE_FAILED,
            {"screen": True, "error": f"adopted machine: {str(exc)[:400]}"},
        )


#: How long a resolved release image is fresh. The lookup is a `flyctl`
#: subprocess and the answer changes only when somebody builds, so a minute of
#: staleness costs nothing and saves a subprocess per Info panel opened.
_RELEASE_CACHE_S = 60.0

#: How long a **read** may be answered from a stale image while a refresh runs
#: behind it (FLOTTA-182). `flyctl releases` took 1.0–1.5 s on the control
#: plane's half CPU, and a Settings tab opened more than a minute after the last
#: one waited for all of it. A read now gets the last answer at once and starts
#: the refresh on a thread, so the panel is at most one open behind a new build.
#: The cap is for a refresh that keeps failing: past it, a read waits for the
#: lookup again rather than vouching for an image nobody has confirmed in a
#: quarter of an hour.
_RELEASE_STALE_MAX_S = 15 * 60.0

_release_cache: tuple[float, str, str | None] | None = None

#: Held for the whole of any lookup, so only one `flyctl releases` runs at a
#: time. Two Settings tabs opened in the same second both found the cache
#: expired and started one each — 1058 ms and 1470 ms on production, the second
#: slower for sharing the CPU with the first. A waiter re-reads the cache once
#: it has the lock, and finds the answer the first lookup just stored.
_release_lookup = threading.Lock()


def _spawn_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="flotta-release-refresh", daemon=True).start()


def resolve_fleet_image(
    env: Mapping[str, str] | None = None,
    *,
    lookup: Callable[[str], str | None] | None = None,
    now: float | None = None,
    stale_ok: bool = False,
    spawn: Callable[[Callable[[], None]], None] | None = None,
) -> tuple[str | None, str]:
    """The image an upgrade moves onto, and **where that answer came from**.

    Two sources, in this order:

    1. `$FLOTTA_FLY_IMAGE`, when it is set. Explicit configuration wins, the
       same way a stored setting wins over the environment — reversing that
       would mean quietly ignoring something a person deliberately wrote down.
    2. Otherwise the newest **complete** release on the fleet's build app,
       which is the app `just fly-up` deploys into. This is the answer that
       cannot go stale: building a new image *is* updating it.

    The source travels with the value because the first option is a standing
    trap. It is a deployment variable naming an image in another Fly app, and
    it has gone stale twice — most recently still naming an app that had been
    deleted, which made the window offer to *downgrade* the one agent that had
    been upgraded. Reporting "this came from the environment, and the newest
    build is something else" is what makes that diagnosable from the app rather
    than from a Railway dashboard.

    **The app must be configured, not defaulted.** `FlyConfig.app` falls back
    to `flotta-box`, which is a name somebody else may own — Fly app names are
    globally unique. Resolving a release from a guessed app would mean reading
    a stranger's registry and handing the fleet whatever they last built. So
    this reads `$FLOTTA_FLY_APP` directly and refuses to guess.

    `stale_ok` is for **reads** — a panel showing which image the fleet builds.
    It may answer from a stale cache while a refresh runs behind it (see
    `_RELEASE_STALE_MAX_S`). Creating or upgrading a box leaves it off, and so
    waits for an answer no older than `_RELEASE_CACHE_S`, as before: the image
    a machine is built from should not be a click behind.
    """
    from flotta.fly import APP_ENV, IMAGE_ENV

    source = os.environ if env is None else env

    configured = (source.get(IMAGE_ENV) or "").strip()
    if configured:
        return configured, "env"

    app = (source.get(APP_ENV) or "").strip()
    if not app:
        return None, "none"

    found = _newest_release_image(app, lookup=lookup, now=now, stale_ok=stale_ok, spawn=spawn)
    return (found, "release") if found else (None, "none")


def warm_release_cache(
    env: Mapping[str, str] | None = None,
    *,
    lookup: Callable[[str], str | None] | None = None,
    spawn: Callable[[Callable[[], None]], None] | None = None,
) -> bool:
    """Start the first release lookup on a thread, so the first Settings tab
    opened after a deploy does not wait for it.

    Whether a lookup was started: not when `$FLOTTA_FLY_IMAGE` answers the
    question, not when there is no build app to ask (`resolve_fleet_image`
    refuses to guess one), and not when a lookup is already running.
    """
    from flotta.fly import APP_ENV, IMAGE_ENV

    source = os.environ if env is None else env
    if (source.get(IMAGE_ENV) or "").strip():
        return False
    app = (source.get(APP_ENV) or "").strip()
    if not app:
        return False
    return _refresh_in_background(app, _release_reader(lookup), time.monotonic(), spawn)


def _release_reader(lookup: Callable[[str], str | None] | None) -> Callable[[str], str | None]:
    if lookup is not None:
        return lookup

    def reader(name: str) -> str | None:
        impl = _backend_for("fly://")
        current = getattr(impl, "current_image", None)
        # A substrate with no notion of "the app's last release" is not a
        # failure; it just has no answer to this question.
        return current(name) if callable(current) else None

    return reader


def _cached_release(app: str, moment: float, within: float) -> tuple[bool, str | None]:
    cached = _release_cache
    if cached is not None and cached[1] == app and moment - cached[0] < within:
        return True, cached[2]
    return False, None


def _look_up_release(app: str, reader: Callable[[str], str | None], moment: float) -> str | None:
    """One lookup, stored. Called with `_release_lookup` held."""
    global _release_cache
    try:
        found = reader(app)
    except Exception:  # noqa: BLE001 - see `_newest_release_image`
        return None
    found = (found or "").strip() or None
    _release_cache = (moment, app, found)
    return found


def _refresh_in_background(
    app: str,
    reader: Callable[[str], str | None],
    moment: float,
    spawn: Callable[[Callable[[], None]], None] | None,
) -> bool:
    """Refresh the cached image on a thread, unless a lookup is already
    running — in which case that one's answer is the refresh."""
    if not _release_lookup.acquire(blocking=False):
        return False

    def work() -> None:
        global _release_cache
        try:
            had = _release_cache
            try:
                found = (reader(app) or "").strip() or None
            except Exception:  # noqa: BLE001 - a background refresh has nobody to tell
                found = None
            # `current_image` answers None when `flyctl` fails, so a refresh
            # that found nothing keeps the image it already had rather than
            # blanking a panel over one bad minute. `_RELEASE_STALE_MAX_S`
            # bounds how long that can go on.
            if found is not None or had is None or had[1] != app:
                _release_cache = (moment, app, found)
        finally:
            _release_lookup.release()

    try:
        (spawn or _spawn_thread)(work)
    except Exception:  # noqa: BLE001 - no thread is no refresh, not a failed read
        _release_lookup.release()
        return False
    return True


def _newest_release_image(
    app: str,
    *,
    lookup: Callable[[str], str | None] | None = None,
    now: float | None = None,
    stale_ok: bool = False,
    spawn: Callable[[Callable[[], None]], None] | None = None,
) -> str | None:
    """The build app's newest complete release, cached briefly.

    Never raises: this feeds a panel and an upgrade's default, and a `flyctl`
    that is having a bad minute should cost "we do not know" rather than an
    exception on a read somebody asked for.

    Fresh within `_RELEASE_CACHE_S`. Past that, a `stale_ok` read gets the
    cached answer and starts a refresh on a thread; anything else waits for a
    lookup — one at a time, sharing the answer (`_release_lookup`).
    """
    moment = time.monotonic() if now is None else now
    reader = _release_reader(lookup)

    hit, found = _cached_release(app, moment, _RELEASE_CACHE_S)
    if hit:
        return found
    if stale_ok:
        hit, found = _cached_release(app, moment, _RELEASE_STALE_MAX_S)
        if hit:
            _refresh_in_background(app, reader, moment, spawn)
            return found

    with _release_lookup:
        # Somebody else may have been looking it up while this waited.
        hit, found = _cached_release(app, moment, _RELEASE_CACHE_S)
        if hit:
            return found
        return _look_up_release(app, reader, moment)


def _fleet_image(env: Mapping[str, str] | None = None, *, stale_ok: bool = False) -> str | None:
    """The image this fleet builds — never from a box's own app.

    Kept as the one-value form because every caller that only needs the image
    should not have to unpack a source it does not use. `stale_ok` is
    `resolve_fleet_image`'s: for showing the image, not for building from it.
    """
    return resolve_fleet_image(env, stale_ok=stale_ok)[0]


def _same_image(a: str, b: str) -> bool:
    """Whether two OCI references name the same image.

    Not string equality, because the two sides are written differently and a
    live machine proved it. Fly reports what a machine runs as

        registry.fly.io/little-stream-574:deployment-01M1HY4…@sha256:715985…

    — tag **and** digest — while `--image` and `$FLOTTA_FLY_IMAGE` are written
    without the digest. Compared as strings those never match, so the
    "already on this image" short-circuit never fires and every no-op upgrade
    restarts the agent. That is the third time this comparison has been wrong
    in the same way, and the first time against a real machine's output rather
    than a fixture.

    Digests win when both sides have one: that is the exact identity, and two
    different digests are two different images whatever their tags say. With
    only one digest there is nothing to compare it to, so the `name:tag` half
    decides — safe here because Fly's deployment tags are unique per release
    and never move. A registry where a tag *is* re-pointed would make this
    read a moved tag as unchanged; passing the digest explicitly is the way to
    be sure, and is why the digest branch exists at all.
    """
    left_a, _, digest_a = a.strip().partition("@")
    left_b, _, digest_b = b.strip().partition("@")
    if digest_a and digest_b:
        return digest_a == digest_b
    return left_a == left_b


def _peek_image(impl: Backend, target: str) -> str | None:
    """What the substrate says this box runs, or None if it will not say.

    Optional capability, read through `getattr` the same way `_peek_endpoint`
    reads `existing_endpoint`: a backend that cannot answer should cost the
    event a field, not fail the upgrade.
    """
    reader = getattr(impl, "image_of", None)
    if reader is None:
        return None
    try:
        return reader(target)
    except Exception:  # noqa: BLE001 - a probe must never fail the operation
        return None


@_changes_machine("starting it")
def start_box(
    box_id: str,
    *,
    store: FleetStore,
    reason: str = "requested",
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Wake a stopped box back to ``running``. Idempotent.

    The other half of the pivot's central transition, and real infrastructure
    since M1. `wake` and `create` stay distinct on purpose (§M7): conflating
    them is how you end up with forty half-remembered agents instead of forty
    agents — which is also why only a `stopped` box may start.

    Resumes from a memory snapshot when `stop_box` took one, so a box that was
    suspended comes back with its working state rather than cold.
    """
    box = _require_box(store, box_id)
    if box.status == "running":
        return {"box_id": box_id, "status": "running", "already_running": True}

    # The operator's verb too: a suspended org's agent is not started by anyone.
    _refuse_held(store, box)
    if box.status != "stopped":
        raise ProvisionError(
            f"box {box_id} is {box.status!r}; only a stopped box can be started. "
            "Starting is waking an existing box, never creating one."
        )

    impl = _resolve_backend(box, backend)
    target = box.endpoint or box_id
    try:
        impl.start(target)
    except BackendError as exc:
        raise ProvisionError(f"could not start box {box_id}: {exc}") from exc

    # Verified, not assumed — `create_box` believes the substrate rather than
    # the plan and this must not be laxer than its sibling. A `start` that
    # returns while the machine is still down would otherwise leave a row
    # claiming `running`, which is the bug this milestone closed for `stop`.
    observed = _observed_state(impl, target, assume="started")
    if observed not in ("started", "unknown"):
        raise ProvisionError(
            f"box {box_id} did not come up: the substrate reports {observed!r}. "
            "The row is unchanged; try again."
        )

    store.add_event("box", box_id, "running", {"reason": reason, "previous_status": box.status})
    store.update_box_status(box_id, "running")
    return {"box_id": box_id, "status": "running", "already_running": False}


class BoxPaused(ProvisionError):
    """A budget has paused this box, and nothing may wake it (FLOTTA-91)."""


class BudgetHolds(ProvisionError):
    """A budget still keeps this box paused, so it can't be unpaused yet."""


class OrgSuspended(BoxPaused):
    """The box's org is suspended, and nothing of it may run (FLOTTA-184).

    A `BoxPaused`, so every caller that refuses a paused box with a 402 refuses
    this one the same way without knowing about it.
    """


def _refuse_held(store: FleetStore, box: Box) -> None:
    """For anything that would start a box's machine, as its point or as a side
    effect: refused while a budget pauses the box or its org is suspended."""
    if box.status == "paused":
        raise BoxPaused(f"{box.name} is paused by budget, so it was not woken.")
    org = store.get_org(box.org)
    if org is not None and org.held:
        raise OrgSuspended(suspended_wake_message(box, org))


def suspended_wake_message(box: Box, org: Org) -> str:
    """What the door says when it closes a suspended or closed org's conversation."""
    if org.status == "closed":
        return f"{box.name} was not woken: org {org.id!r} is closed. {CLOSED_HINT.capitalize()}."
    return f"{box.name} was not woken: org {org.id!r} is suspended. {SUSPENDED_HINT.capitalize()}."


@_changes_machine("waking it", wait_s=WAKE_LEASE_WAIT_S)
def wake_box(
    box_id: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
    reason: str = "addressed",
) -> dict[str, Any]:
    """Ensure a box is up so it can be addressed. Idempotent.

    **A box is meant to be asleep most of the time** — that is the entire cost
    argument (§8.4: an idle fleet costs about what a fleet of disks costs). So
    anything that addresses a box has to be willing to wake it. §M7 says the
    same thing from the other end: "delegation wakes a stopped box; it does not
    create one".

    Distinct from `start_box`, which is the *operator's* verb and refuses
    anything that is not `stopped` — asking to start a mid-provision box is a
    mistake worth reporting. This is the *addressing* path: it accepts a box
    that is already `running` as well as one that is `stopped`, and reconciles a
    row that disagrees with the substrate. That last case happens for real: Fly
    can stop a machine on its own during a host drain, leaving the store saying
    `running` while nothing is listening.

    It is **not** laxer than `start_box` about the two things that matter:

    - Legality is checked **before** any substrate call. Starting a machine and
      *then* refusing the wake would leave it running with the row still saying
      `torn_down` — the exact store/reality disagreement this whole milestone
      exists to remove.
    - A start is **verified** before the row moves. A `start()` that returns
      while the machine is still coming up would otherwise write `running` and
      hand the caller straight into the "host was not found in DNS" failure
      this function was added to prevent.
    """
    box = _require_box(store, box_id)

    # Legality first, before anything can happen to the machine.
    _refuse_held(store, box)
    if box.status not in ("running", "stopped"):
        raise ProvisionError(
            f"box {box_id} is {box.status!r}; only a running or stopped box can be addressed"
        )

    impl = _resolve_backend(box, backend)
    target = box.endpoint or box_id
    observed = _observed_state(impl, target, assume="unknown")

    # Only an *observed* non-started state counts as asleep. When `state()`
    # cannot answer we start anyway (it is idempotent) but do not claim to have
    # woken anything — "woke it" should be a fact, not a guess.
    was_asleep = observed not in ("started", "unknown")

    if observed != "started":
        try:
            impl.start(target)
        except BackendError as exc:
            raise ProvisionError(f"could not wake box {box_id}: {exc}") from exc

        after = _observed_state(impl, target, assume="started")
        if after not in ("started", "unknown"):
            raise ProvisionError(
                f"box {box_id} did not come up: the substrate reports {after!r}. "
                "The row is unchanged; try again."
            )

    if box.status == "stopped":
        store.add_event("box", box_id, "running", {"reason": reason, "previous_status": "stopped"})
        store.update_box_status(box_id, "running")

    # MCP config held back while it slept (FLOTTA-125: `set_mcp_grants`), written
    # now it is up, before whoever addressed it reaches it. Best effort: the
    # grants are in force at the gateway either way, and a failure stays pending.
    # Not for an agent whose creation is still waiting out its first boot:
    # `create_box` writes that one, once the boot has stopped editing the file.
    if box_id not in _BOOTING and store.mcp_config_pending(box_id):
        try:
            rewrite_mcp_config(
                box_id,
                store=store,
                backend=backend,
                reason="woken",
                just_started=observed != "started",
            )
        except Exception as exc:  # noqa: BLE001 - never fail a wake over discovery
            _log.warning("the pending MCP config of %s was not written: %s", box_id, exc)

    return {
        "box_id": box_id,
        "status": "running",
        "was_asleep": was_asleep,
        "observed_before": observed,
    }


def watch_task(
    task_id: str,
    *,
    store: FleetStore,
    timeout_s: float | None = None,
    waiter: Waiter | None = None,
    cost_per_second: float | None = None,
) -> dict[str, Any]:
    """Await a task's result and record the terminal status it implies.

    The watcher, unchanged in spirit from v0.1 and moved down a tier: it now
    resolves a **task**, not a machine. Blocks until the container returns, the
    deadline passes, or Modal reports the call gone; every one of those
    outcomes writes a terminal state, so no task is left stranded in `running`.
    """
    # Resolved up front, deliberately. A bad rate must never surface *after* a
    # result is in hand: raising there would leave a `completed` event recorded
    # against a row still marked `running`, and `reconcile` — which resolves the
    # same way — could not rescue it either. Failing here costs nothing and says
    # exactly what is wrong.
    rate = resolve_cost_rate(cost_per_second, _settings_env(store))

    # No default waiter. Modal's `FunctionCall.get` used to be one, and cutting
    # the shard tier removed the only thing that could hand back a verdict.
    # A task's producer — and therefore its waiter — arrives with the workspace
    # tier (M6). Until then this is dormant infrastructure, and refusing is the
    # honest answer: inventing a verdict for work nothing observed is the exact
    # failure `reconcile` exists to prevent.
    if waiter is None:
        raise ProvisionError(
            "no waiter: nothing produces task results yet. The Modal path was "
            "cut with the shard tier and the workspace tier (M6) has not landed. "
            "Pass `waiter=` explicitly to drive a task you are producing yourself."
        )
    wait = waiter
    task = _require_task(store, task_id)

    if is_terminal("task", task.status):
        return {"task_id": task_id, "status": task.status, "already_terminal": True}

    box = _require_box(store, task.box_id)
    call_id = box.endpoint
    if call_id is None:
        payload = {"error": f"box has no endpoint to watch (endpoint={box.endpoint!r})"}
        store.add_event("task", task_id, "failed", payload)
        # Unpriced on purpose — no endpoint means nothing was ever launched.
        store.update_task_status(task_id, "failed")
        return {"task_id": task_id, "status": "failed", "error": payload["error"]}

    try:
        result: Any = wait(call_id, timeout_s)
    except TaskTimeout as exc:
        payload = {"error": f"watch deadline exceeded: {exc}"}
        store.add_event("task", task_id, "timed_out", payload)
        # The most expensive outcome there is — the container ran to its full
        # deadline — so this is the last branch that should go unpriced.
        store.update_task_status(
            task_id, "failed", cost_estimate=estimate_cost(billable_seconds(task), rate)
        )
        return {"task_id": task_id, "status": "failed", "timed_out": True, **payload}
    except Exception as exc:
        payload = {"error": f"task call failed: {type(exc).__name__}: {exc}"}
        store.add_event("task", task_id, "failed", payload)
        # The call existed, so a container almost certainly ran; price it.
        store.update_task_status(
            task_id, "failed", cost_estimate=estimate_cost(billable_seconds(task), rate)
        )
        return {"task_id": task_id, "status": "failed", **payload}

    status, event_type, payload = classify_result(result)
    store.add_event("task", task_id, event_type, payload)
    # Priced from the row as it stands *before* the write: it has no
    # `finished_at` yet, so `billable_seconds` measures to now — the same
    # instant `update_task_status` is about to stamp. One write, no second
    # transition (and `done -> done` would rightly be rejected anyway).
    cost = estimate_cost(billable_seconds(task), rate)
    store.update_task_status(task_id, status, result=payload, cost_estimate=cost)
    return {
        "task_id": task_id,
        "status": status,
        "event": event_type,
        "result": result,
        "cost_estimate": cost,
    }


def task_deadline_s(store: FleetStore, task_id: str) -> int:
    """The `timeout_s` a task was spawned with, from its `spawned` event.

    Falls back to the default when the event is missing or malformed — an
    unreadable payload should not make a stranded task un-reconcilable.
    """
    for event in store.get_events("task", task_id):
        if event.type == "spawned" and isinstance(event.payload, dict):
            value = event.payload.get("timeout_s")
            if isinstance(value, int) and value > 0:
                return value
    return DEFAULT_TIMEOUT_S


def overdue_tasks(
    store: FleetStore, *, now: datetime | None = None, grace_s: int = DEFAULT_GRACE_S
) -> list[tuple[Task, float]]:
    """Live tasks past their own deadline, with how far past, oldest first.

    "Past its deadline" is the task's own `timeout_s` plus a grace period —
    the container hard-exits at that timeout, so anything still `running` well
    beyond it has stopped without anyone recording the outcome.

    Not runs, which share the table: a run's deadline is `RUN_DEADLINE_S`,
    and `reap_runs` closes those.
    """
    now = now or datetime.now(UTC)
    overdue: list[tuple[Task, float]] = []
    for task in store.list_tasks():
        if is_terminal("task", task.status):
            continue
        # A task with no `started_at` is `pending` — waiting for its box, not
        # stranded. Measuring its age from `created_at` would reconcile it to
        # `failed` after `timeout_s + grace` purely for having waited, which is
        # the opposite of what a sleeping fleet is meant to allow.
        started = _parse_ts(task.started_at)
        if started is None or store.get_run(task.id) is not None:
            continue
        age = (now - started).total_seconds()
        limit = task_deadline_s(store, task.id) + grace_s
        if age > limit:
            overdue.append((task, age - limit))
    return sorted(overdue, key=lambda pair: pair[1], reverse=True)


def reconcile(
    store: FleetStore,
    *,
    waiter: Waiter | None = None,
    now: datetime | None = None,
    grace_s: int = DEFAULT_GRACE_S,
    fetch_timeout_s: float = 10.0,
    cost_per_second: float | None = None,
) -> list[dict[str, Any]]:
    """Resolve tasks stranded in a live state past their deadline.

    Why this exists: under D10 the store is written only by local code, so a
    task spawned without `--wait` and never watched sits at `running` forever
    once its container dies. One was found in the wild at 138 hours.

    Recovery is attempted first, and it is usually possible — a Modal call's
    result outlives the container by a long way (measured: a 9-hour-old result
    was still retrievable). So a stranded task's *answer* is normally
    recoverable, not merely losable, and this records it properly.

    When the result cannot be fetched the task is marked `failed` with an
    explicit reason. It is never marked `completed` — inventing a success for
    work nobody observed is exactly the lie the watcher design exists to avoid.

    Note this reconciles **tasks**, not boxes. A stranded task is a verdict
    nobody recorded; a box outliving its tasks is not a fault, it is the
    product. Box-level reconciliation against real backend state is M4's
    control-plane loop.
    """
    # Same reason as `watch_task`: resolved before any work, so a typo'd rate
    # cannot block the very recovery this function exists to perform.
    rate = resolve_cost_rate(cost_per_second, _settings_env(store))

    # Optional here, unlike `watch_task`. Reconciling is mostly *closing* rows
    # nothing will ever report on, and that works with no waiter at all — which
    # is the state of the world until M6. A waiter, when passed, lets a result
    # still be recovered instead of the row merely being closed.
    wait = waiter
    outcomes: list[dict[str, Any]] = []

    for task, over_by in overdue_tasks(store, now=now, grace_s=grace_s):
        box = store.get_box(task.box_id)
        call_id = box.endpoint if box else None
        if call_id is None or wait is None:
            payload = {
                "error": "stranded with no way to recover a result; never reported one",
                "overdue_by_s": round(over_by, 1),
                "reconciled": True,
            }
            store.add_event("task", task.id, "failed", payload)
            # Unpriced on purpose — no endpoint means no container ran.
            store.update_task_status(task.id, "failed")
            outcomes.append({"task_id": task.id, "status": "failed", "recovered": False})
            continue

        try:
            result: Any = wait(call_id, fetch_timeout_s)
        except Exception as exc:
            payload = {
                "error": (
                    f"stranded past its deadline and the result could not be fetched: "
                    f"{type(exc).__name__}: {exc}"
                ),
                "overdue_by_s": round(over_by, 1),
                "reconciled": True,
            }
            store.add_event("task", task.id, "failed", payload)
            # The call existed and ran past its deadline — the container was
            # billed even though its result is unreachable.
            store.update_task_status(
                task.id, "failed", cost_estimate=estimate_cost(billable_seconds(task), rate)
            )
            outcomes.append({"task_id": task.id, "status": "failed", "recovered": False})
            continue

        status, event_type, payload = classify_result(result)
        payload = {**payload, "reconciled": True, "overdue_by_s": round(over_by, 1)}
        store.add_event("task", task.id, event_type, payload)
        cost = estimate_cost(billable_seconds(task), rate)
        store.update_task_status(task.id, status, result=payload, cost_estimate=cost)
        outcomes.append(
            {
                "task_id": task.id,
                "status": status,
                "event": event_type,
                "recovered": status == "done",
                "result": result,
            }
        )

    outcomes.extend(reap_runs(store, now=now, grace_s=grace_s))
    return outcomes


def reap_runs(
    store: FleetStore, *, now: datetime | None = None, grace_s: int = DEFAULT_GRACE_S
) -> list[dict[str, Any]]:
    """Close runs still `running` past `RUN_DEADLINE_S` as `failed`, `stranded`.

    Whoever delivers a run ends it, and gives up well inside the deadline. A
    run still going after it lost its deliverer, most likely to a restart of
    the control plane mid-delivery, and nothing else will ever end it (D10).
    A queued run is not stranded: it is waiting for its box.
    """
    now = now or datetime.now(UTC)
    outcomes: list[dict[str, Any]] = []
    for task in store.list_tasks(status="running"):
        run = store.get_run(task.id)
        started = _parse_ts(run.started_at) if run else None
        if run is None or started is None:
            continue
        over_by = (now - started).total_seconds() - (RUN_DEADLINE_S + grace_s)
        if over_by <= 0:
            continue
        try:
            store.finish_run(run.id, "failed", error_class="stranded", now=now)
        except InvalidTransitionError:
            continue  # its deliverer ended it between the read and the write
        store.add_event(
            "task",
            run.id,
            "failed",
            {"error": "stranded past its deadline", "overdue_by_s": round(over_by, 1)},
        )
        outcomes.append({"task_id": run.id, "status": "failed", "recovered": False})
    return outcomes


def teardown_box(
    box_id: str,
    *,
    store: FleetStore,
    reason: str = "requested",
    canceller: Canceller | None = None,
    backend: Backend | None = None,
) -> dict[str, Any]:
    """Destroy a box, resolving anything still running on it. Idempotent.

    Calling this on an already torn-down box is a no-op that returns cleanly —
    the store's transition table makes `torn_down` terminal, so a second
    attempt would otherwise raise. Cancellation is best-effort: a container
    that already exited cannot be cancelled, and that must not stop the row
    from closing.

    Its live tasks are marked **failed**, not torn down. Tasks have no
    `torn_down` state by design: work that was interrupted did not happen, and
    a verdict that says so is worth more than one that shrugs.
    """
    box = _require_box(store, box_id)

    if box.status == "torn_down":
        # Idempotent, and *convergent*: a box torn down before names were
        # released still holds one, and returning early left it that way
        # forever — a second teardown could not help, so freeing the name of an
        # already-dead agent needed direct access to the fleet database.
        #
        # Releasing here means the rule applies to rows that predate it, which
        # is the difference between a fix and a fix for new boxes only.
        #
        # But only once nothing of it remains (FLOTTA-30): this is the recovery
        # for a failed provision, whose machine may have survived it. So it
        # removes what is left, by name, then asks. By name even when the row
        # has an endpoint: `remove_leftover` refuses a fleet's shared app, and
        # a raw `destroy` of an old row's `fly://<shared>/m` would take the
        # shared app with every live agent in it. Only a backend that cannot
        # remove by name falls back to destroying the endpoint.
        impl = _backend_or_none(box, backend)
        retried: dict[str, Any] = {}
        if impl is not None and not box.name.endswith(f"@{box.id}"):
            remove = getattr(impl, "remove_leftover", None)
            try:
                if remove is not None:
                    if _name_is_free(impl, box, {}) is False:
                        remove(box.name)
                elif box.endpoint:
                    impl.destroy(box.endpoint)
            except Exception as exc:  # noqa: BLE001 - recorded; the name stays held
                retried["destroy_error"] = f"{type(exc).__name__}: {exc}"
        free = not retried and (
            box.name.endswith(f"@{box.id}") or _name_is_free(impl, box, retried)
        )
        return {
            "box_id": box_id,
            "status": "torn_down",
            "already_torn_down": True,
            "name_released": store.release_name(box_id) if free else None,
            **(
                {"name_held": retried.get("name_held") or retried["destroy_error"]}
                if not free
                else {}
            ),
        }

    # Its schedules stop first (FLOTTA-148), before the task scan below and
    # under the lock `fire_trigger` takes: a fire that won the lock has made
    # its run, and the scan closes it; one that lost finds the schedule off.
    # The other order let a run land after the scan and stay pending forever.
    store.disable_triggers(box_id)

    # Destruction goes through the backend that owns the box: a Fly box loses
    # its machine *and* its volume. `canceller` survives as a pure injection
    # seam — it was the Modal cancel path, and keeping it lets a caller (and
    # the tests) drive destruction without a backend.
    cancelled = False
    cancel_error: str | None = None
    impl: Backend | None = None
    if canceller is not None:
        if box.endpoint is not None:
            try:
                canceller(box.endpoint)
                cancelled = True
            except Exception as exc:
                cancel_error = f"{type(exc).__name__}: {exc}"
    elif box.endpoint:
        try:
            impl = _resolve_backend(box, backend)
            impl.destroy(box.endpoint)
            cancelled = True
        except (BackendError, ProvisionError) as exc:
            # Best effort, same as a Modal cancel: a machine that is already
            # gone must not stop the row from closing.
            cancel_error = f"{type(exc).__name__}: {exc}"

    failed_tasks: list[str] = []
    for task in store.list_tasks(box_id=box_id):
        if is_terminal("task", task.status):
            continue
        store.add_event(
            "task", task.id, "failed", {"error": f"box torn down ({reason})", "reconciled": False}
        )
        if store.get_run(task.id) is None:
            store.update_task_status(task.id, "failed")
        else:
            # A queued run never started, so it was cancelled, not failed.
            ending = "failed" if task.status == "running" else "cancelled"
            store.finish_run(task.id, ending, error_class="torn_down")
        failed_tasks.append(task.id)

    for workspace in store.list_workspaces(box_id=box_id):
        if workspace.status == "torn_down":
            continue
        store.add_event("workspace", workspace.id, "torn_down", {"reason": f"box {reason}"})
        store.update_workspace_status(workspace.id, "torn_down")

    store.add_event(
        "box",
        box_id,
        "torn_down",
        {
            "reason": reason,
            "cancelled": cancelled,
            "cancel_error": cancel_error,
            "previous_status": box.status,
            "failed_tasks": failed_tasks,
        },
    )
    store.update_box_status(box_id, "torn_down")

    # The agent is gone; its *address* should not be held hostage by the row
    # that records it. Renaming frees `eng-a` for a fresh agent while leaving
    # the history intact — events are keyed by id, not by name.
    #
    # Unless destroying it failed (FLOTTA-30): a fresh `eng-a` would adopt the
    # machine left behind, and its volume with the old agent's memory. A box
    # that never had a machine has nothing to leave.
    #
    # And a destroy that returned is not proof: Fly's reads a `flyctl` that
    # could not list apps as "already gone" and returns quietly. So a backend
    # that can say whether anything remains is asked before the name goes.
    held_why = f"its machine could not be destroyed: {cancel_error}"
    held = cancel_error is not None and box.endpoint is not None
    if not held and cancelled and impl is not None and hasattr(impl, "leftover"):
        asked: dict[str, Any] = {}
        if not _name_is_free(impl, box, asked):
            held, held_why = True, asked["name_held"]
    released = None if held else store.release_name(box_id)

    return {
        "box_id": box_id,
        "status": "torn_down",
        "already_torn_down": False,
        "cancelled": cancelled,
        "cancel_error": cancel_error,
        "failed_tasks": failed_tasks,
        "name_released": released,
        **({"name_held": held_why} if held else {}),
    }


# -- idle sleep -------------------------------------------------------------

#: How long a box may sit with nothing happening before it is suspended.
#: Thirty minutes is a guess at the shape of a conversation with an agent —
#: long enough that stepping away for coffee does not cost a cold start, short
#: enough that a box forgotten on a Friday is not billed all weekend.
DEFAULT_IDLE_AFTER_S = 30 * 60
IDLE_AFTER_ENV = "FLOTTA_IDLE_AFTER_S"

#: The event a box's activity is recorded as. Activity lives in the event log
#: rather than a `boxes.last_active_at` column for one blunt reason: the store
#: has no migration machinery — the schema is `CREATE TABLE IF NOT EXISTS` and
#: nothing else — so adding a column would silently break every existing fleet.
#: M0 could sidestep that by refusing pre-M0 files outright; this cannot.
ADDRESSED_EVENT = "addressed"


def resolve_idle_after(
    explicit: float | None = None, env: Mapping[str, str] | None = None
) -> float:
    """`--idle-after` → the fleet setting → `$FLOTTA_IDLE_AFTER_S` → 30 minutes.

    0 disables. The middle step is what `settings.layered` inserts: an explicit
    argument still wins, because a caller who named a number meant it.
    """
    if explicit is not None:
        return float(explicit)
    env = os.environ if env is None else env
    raw = (env.get(IDLE_AFTER_ENV) or "").strip()
    if not raw:
        return float(DEFAULT_IDLE_AFTER_S)
    try:
        return max(0.0, float(raw))
    except ValueError as exc:
        raise ProvisionError(f"{IDLE_AFTER_ENV}={raw!r} is not a number") from exc


def last_activity_at(store: FleetStore, box_id: str) -> datetime | None:
    """When anything last happened to a box, from its timeline.

    The timeline spans the box *and its tasks*, which is what makes this a
    usable idleness signal rather than a box-status one: a box quietly driving
    a task is not idle, and its task's events say so.
    """
    newest: datetime | None = None
    for event in store.get_box_timeline(box_id):
        if event.type in NOT_ACTIVITY:
            continue
        stamped = _parse_ts(event.ts)
        if stamped is not None and (newest is None or stamped > newest):
            newest = stamped
    return newest


# -- a person on the agent's screen (FLOTTA-211) --------------------------------
#
# A takeover is the one time a person needs an agent with no turn running: the
# agent asked for a sign-in and ended its turn. So the sweep, which reads only
# turns and activity, would put the machine to sleep under them, and a stop,
# restart or re-image ends their sign-in halfway. Hermes keeps who holds the
# screen in its lease (`tools/bot_desktop/lease.py`), and **keeps a person's
# lease when their connection drops**, because they may be mid-login. The door
# sees each change of it on the agent's socket and reports it here as
# `screen_lease`: the door is a reader, the control plane writes (D10).

#: The door's report of who holds an agent's screen: `{holder, since, by?}`.
SCREEN_LEASE_EVENT = "screen_lease"
#: Written when a person's hold stopped holding a quiet agent awake.
SCREEN_HOLD_LAPSED_EVENT = "screen_hold_lapsed"
#: Written when the operator stopped, restarted or re-imaged an agent anyway.
SCREEN_HOLD_FORCED_EVENT = "screen_hold_forced"
#: Written when "Update agents" passed an agent by because of one.
UPGRADE_SKIPPED_EVENT = "upgrade_skipped"
#: What the fleet did *about* an agent, not anything happening on it: none of
#: these moves its idle clock or the hold's cap, or every press of "Update
#: agents" would buy a forgotten takeover four more hours.
NOT_ACTIVITY = frozenset(
    {
        UPGRADE_SKIPPED_EVENT,
        SCREEN_HOLD_FORCED_EVENT,
        SCREEN_HOLD_LAPSED_EVENT,
        # FLOTTA-319: an upgrade the fleet applied while the agent slept is not
        # the agent being used, and must not show as its last activity.
        "upgrade_requested",
        "upgrade_canceled",
        "upgrade_rolled_back",
        "upgrade_failed",
        "reimaged",
    }
)
#: Hermes's holders. Anything else the door reports is refused.
SCREEN_HUMAN = "human"
SCREEN_AGENT = "agent"
SCREEN_HOLDERS = frozenset({SCREEN_HUMAN, SCREEN_AGENT})
#: How long a person's hold keeps an agent awake with nothing else happening on
#: it: no one moving on its screen, no conversation, no run. Generous, because a
#: sign-in can wait on a code from someone else, and bounded, because a person
#: who took over and walked away would otherwise keep a 4 GB machine billing
#: for ever. Past it the agent sleeps like any other, the lapse is recorded, and
#: the hold holds nothing more until the screen changes hands again.
SCREEN_HOLD_CAP_S = 4 * 3600


@dataclass(frozen=True, slots=True)
class ScreenHold:
    """A person holding an agent's screen, as the door last reported it."""

    #: When they took it, ISO, from Hermes's clock.
    since: str | None
    #: Who, when the door saw them take it: a token's subject (`user:<id>`).
    by: str | None
    #: How long nothing has happened on the agent. `None` with no timeline.
    quiet_s: float | None
    #: Past `SCREEN_HOLD_CAP_S`: it holds nothing.
    lapsed: bool

    def details(self) -> dict[str, Any]:
        return {"since": self.since, "by": self.by}


def screen_hold(
    store: FleetStore,
    box_id: str,
    *,
    now: datetime | None = None,
    seen: datetime | None = None,
) -> ScreenHold | None:
    """Whether a person holds this agent's screen. `None` when nobody does.

    The newest `screen_lease` decides, unless a lapse or a force was recorded
    after it: either ends that hold, until the screen changes hands again.
    `seen` is `last_activity_at` when the caller has it already.
    """
    latest = store.latest_box_events(
        [box_id], [SCREEN_LEASE_EVENT, SCREEN_HOLD_LAPSED_EVENT, SCREEN_HOLD_FORCED_EVENT]
    )
    event = latest.get(box_id)
    if event is None or event.type != SCREEN_LEASE_EVENT:
        return None
    payload = event.payload or {}
    if payload.get("holder") != SCREEN_HUMAN:
        return None
    current = now or datetime.now(UTC)
    seen = seen or last_activity_at(store, box_id)
    quiet = (current - seen).total_seconds() if seen is not None else None
    since, by = payload.get("since"), payload.get("by")
    return ScreenHold(
        since=since if isinstance(since, str) else None,
        by=by if isinstance(by, str) else None,
        quiet_s=quiet,
        lapsed=quiet is not None and quiet >= SCREEN_HOLD_CAP_S,
    )


def record_screen_lease(
    store: FleetStore, box_id: str, *, holder: str, since: datetime, by: str | None = None
) -> bool:
    """The door saw who holds this agent's screen. Whether it was news.

    Written only when it is: every door socket on the agent hears the same
    change, and each report is activity, which a repeated one would turn into
    an agent that never sleeps. Nothing is written for an agent nobody has
    ever taken over, so a fleet without screens gets no events from this. A
    report that only adds who took it is written, so a refusal can say.
    """
    if holder not in SCREEN_HOLDERS:
        raise ProvisionError(f"a screen is held by one of {sorted(SCREEN_HOLDERS)}, not {holder!r}")
    stamp = since.astimezone(UTC).isoformat()
    by = by if holder == SCREEN_HUMAN and by else None
    latest = store.latest_box_events([box_id], [SCREEN_LEASE_EVENT]).get(box_id)
    before = (latest.payload or {}) if latest is not None else None
    if before is None and holder == SCREEN_AGENT:
        return False
    if (
        before is not None
        and before.get("holder") == holder
        and before.get("since") == stamp
        and (by is None or before.get("by") == by)
    ):
        return False
    payload: dict[str, Any] = {"holder": holder, "since": stamp}
    if by:
        payload["by"] = by
    store.add_event("box", box_id, SCREEN_LEASE_EVENT, payload)
    return True


class ScreenHeld(ProvisionError):
    """A person holds this agent's screen, and the verb would end what they are doing."""


def _holder_named(store: FleetStore, by: str | None) -> str:
    """Who holds a screen, as a refusal says it: a person's email when it is known."""
    from flotta.auth import USER_SUBJECT_PREFIX

    if not by:
        return "A person"
    if by.startswith(USER_SUBJECT_PREFIX):
        with contextlib.suppress(Exception):
            user = store.get_user(by[len(USER_SUBJECT_PREFIX) :])
            if user is not None:
                return user.email
    return by


def held_screen(store: FleetStore, box: Box, *, now: datetime | None = None) -> ScreenHold | None:
    """The hold that refuses a stop, restart or re-image of this agent, if any.

    Only an awake agent's: an asleep one's sign-in has ended already, and
    re-imaging it while it sleeps ends nothing more. A lapsed hold refuses
    nothing, for the reason it no longer keeps the agent awake.
    """
    if box.status != "running":
        return None
    hold = screen_hold(store, box.id, now=now)
    return None if hold is None or hold.lapsed else hold


def refuse_while_screen_held(
    store: FleetStore, box: Box, *, verb: str, now: datetime | None = None
) -> None:
    """Raise `ScreenHeld`, saying who and since when, if `held_screen` finds a hold."""
    hold = held_screen(store, box, now=now)
    if hold is None:
        return
    since = f" (in control since {hold.since})" if hold.since else ""
    raise ScreenHeld(
        f"{_holder_named(store, hold.by)} is using {box.name}'s screen{since}: to {verb} "
        "it now would end what they are doing there, a sign-in perhaps. Wait for them to "
        "hand the screen back, or the fleet's operator can force it."
    )


def idle_boxes(
    store: FleetStore,
    *,
    now: datetime | None = None,
    idle_after_s: float | None = None,
) -> list[tuple[Box, float]]:
    """Boxes that are running, unoccupied, and have been quiet long enough.

    Returns `(box, idle_seconds)` so a caller can log *why* rather than just
    what — an operator asking "why did my agent go to sleep" deserves a number.
    """
    threshold = resolve_idle_after(idle_after_s, _settings_env(store))
    if threshold <= 0:
        return []  # explicitly disabled
    current = now or datetime.now(UTC)

    # One query, not one per box: a live task means occupied, whatever the
    # event log says, and a box mid-task must never be suspended.
    #
    # Not a conversation's turn (M14.6). The door holds a box awake while
    # anyone is talking to it (`door.app.Liveness`), and the turn's run is only
    # its record: one whose end was lost, to a door that died mid-turn, must
    # not keep an agent awake and billing until `reap_runs` closes it.
    occupied = {
        t.box_id
        for t in store.list_tasks()
        if not is_terminal("task", t.status) and not _a_turn(store, t.id)
    }
    # A turn waiting for a person's answer is the exception (FLOTTA-200): while
    # a socket still holds its approval, someone can answer it, so the agent
    # must be there to hear it, however quiet the conversation is. Held only:
    # once the socket is gone nothing can carry an answer (FLOTTA-204), which
    # is what happened on 2026-11-11, and keeping the agent awake would only
    # bill for it.
    occupied |= store.boxes_awaiting_answers(now=current)

    idle: list[tuple[Box, float]] = []
    for box in store.list_boxes():
        if box.status != "running" or box.id in occupied:
            continue
        seen = last_activity_at(store, box.id)
        if seen is None:
            # No timeline at all is not evidence of idleness — it is evidence
            # of a box this code does not understand. Leave it alone.
            continue
        # A person holding its screen (FLOTTA-211), with no turn running and
        # perhaps nobody connected: a dropped link keeps the hold, by Hermes's
        # design. Until `SCREEN_HOLD_CAP_S` of nothing at all.
        hold = screen_hold(store, box.id, now=current, seen=seen)
        if hold is not None and not hold.lapsed:
            continue
        quiet_for = (current - seen).total_seconds()
        if quiet_for >= threshold:
            idle.append((box, quiet_for))
    return idle


def _release_paused(store: FleetStore, box: Box, impl: Backend, reason: str) -> str:
    """Out of `paused`, by `stopped`, and to `running` only if the machine is up."""
    observed = _observed_state(impl, box.endpoint or box.id, assume="stopped")
    store.add_event("box", box.id, "budget_released", {"reason": reason})
    store.update_box_status(box.id, "stopped")
    if observed != "started":
        return "stopped"
    # Or the idle sweep, which only looks at `running`, would never put it to sleep.
    store.add_event("box", box.id, "running", {"reason": reason, "previous_status": "stopped"})
    store.update_box_status(box.id, "running")
    return "running"


def unpause_box(
    box_id: str,
    *,
    store: FleetStore,
    backend: Backend | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """An owner's way out of `paused`. See `flotta.budgets`. Wakes nothing."""
    box = _require_box(store, box_id)
    if box.status != "paused":
        return {"box_id": box.id, "status": box.status, "already_unpaused": True}
    current = now or datetime.now(UTC)
    held = budget_rules.holding(store, box, current)
    if held:
        raise BudgetHolds(
            f"{held[0].sentence()} Raise the limit or remove the budget to unpause {box.name}."
        )
    status = _release_paused(store, box, _resolve_backend(box, backend), "unpaused")
    return {"box_id": box.id, "status": status, "already_unpaused": False}


def _tell_thresholds(store: FleetStore, found: budget_rules.Standing, boxes: list[Box]) -> None:
    """Each threshold once a period, on the client and on every box it covers."""
    crossed = []
    if found.soft_reached:
        crossed.append("budget_soft_limit")
    if found.reached:
        crossed.append("budget_limit")
    for kind in crossed:
        payload = {"budget": found.details()}
        if store.record_budget_event(found.budget, kind, period_start=found.since, payload=payload):
            for box in boxes:
                if budget_rules.counts_against(found.budget, box):
                    store.add_event("box", box.id, kind, payload)


def _settle_paused_machine(
    store: FleetStore,
    box: Box,
    impl: Backend,
    held: list[budget_rules.Standing],
    *,
    current: datetime,
    idle_after: float,
) -> None:
    """A kill stops the machine now. A pause lets it sleep once it is quiet."""
    target = box.endpoint or box.id
    top = held[0]
    if top.budget.action == "kill":
        if _observed_state(impl, target, assume="unknown") in ("stopped", "suspended", "gone"):
            return
        impl.stop(target)
        store.add_event("box", box.id, "budget_killed", {"budget": top.details()})
        return
    seen = last_activity_at(store, box.id)
    if idle_after <= 0 or seen is None or (current - seen).total_seconds() < idle_after:
        return
    # A live task means occupied, as in `idle_boxes`, however quiet the timeline is:
    # suspending under it strands the watcher holding its call. Tried again next sweep.
    if any(not is_terminal("task", t.status) for t in store.list_tasks(box_id=box.id)):
        return
    if _observed_state(impl, target, assume="unknown") != "started":
        return
    method = _pause(impl, target, prefer_suspend=True)
    store.add_event(
        "box", box.id, "budget_machine_slept", {"budget": top.details(), "method": method}
    )


def enforce_budgets(
    store: FleetStore,
    *,
    backend: Backend | None = None,
    now: datetime | None = None,
    idle_after_s: float | None = None,
) -> list[dict[str, Any]]:
    """Act on every budget: the sweep half of `flotta.budgets`.

    The gateway has already been refusing by the time this runs. What this adds is
    what only something that can reach a machine can do, plus the events. One box
    the substrate refuses doesn't stop the rest, and comes round again next sweep.
    The row moves before the machine does, the reverse of `stop_box`, so a
    substrate that is failing can't leave a box anyone may still wake.
    """
    current = now or datetime.now(UTC)
    idle_after = resolve_idle_after(idle_after_s, _settings_env(store))
    # The orgs' spend ceilings too (FLOTTA-241): an org-wide budget that pauses,
    # made from the org row, so it pauses, releases and warns like any other.
    ceilings = [c for c in map(ceiling_budget, store.orgs_with_ceiling()) if c is not None]
    standings = [
        budget_rules.standing(store, b, current) for b in [*store.all_budgets(), *ceilings]
    ]
    boxes = [b for b in store.list_boxes() if b.status in ("running", "stopped", "paused")]
    for found in standings:
        _tell_thresholds(store, found, boxes)

    outcomes: list[dict[str, Any]] = []
    for box in boxes:
        covering = [s for s in standings if budget_rules.counts_against(s.budget, box)]
        held = sorted((s for s in covering if s.stops), key=lambda s: s.budget.action != "kill")
        try:
            if held:
                if box.status != "paused":
                    store.add_event(
                        "box",
                        box.id,
                        "budget_paused",
                        {"budget": held[0].details(), "previous_status": box.status},
                    )
                    store.update_box_status(box.id, "paused")
                    outcomes.append({"box_id": box.id, "paused": True})
                _settle_paused_machine(
                    store,
                    box,
                    _resolve_backend(box, backend),
                    held,
                    current=current,
                    idle_after=idle_after,
                )
            elif box.status == "paused" and not any(
                s.unpriced and s.budget.action in budget_rules.STOPPING_ACTIONS for s in covering
            ):
                _release_paused(store, box, _resolve_backend(box, backend), "budget")
                outcomes.append({"box_id": box.id, "released": True})
        except (ProvisionError, BackendError) as exc:
            _log.warning("budget action on %s failed: %s", box.name, exc)
            outcomes.append({"box_id": box.id, "error": str(exc)})
    return outcomes


def sleep_suspended_orgs(
    store: FleetStore,
    *,
    org_id: str | None = None,
    backend: Backend | None = None,
) -> list[dict[str, Any]]:
    """Put every running agent of a suspended org to sleep now (FLOTTA-184).

    Not when it goes quiet, as the idle sweep would: a suspended org pays for
    nothing. Its live runs end first, `budget_blocked` as `suspended`, because
    `stop_box` refuses under live work and that work would only fail once the
    machine stopped. The gateway already refuses its model calls by then.

    `org_id` for the one org just suspended (the suspend route runs it after
    answering); without it, every suspended org, from the reconcile loop, for
    anything woken in between. One box the substrate refuses doesn't stop the
    rest, and comes round again next sweep.
    """
    if org_id is not None:
        org = store.get_org(org_id)
        orgs = [org] if org is not None and org.status == "suspended" else []
    else:
        orgs = store.list_orgs(status="suspended")
    outcomes: list[dict[str, Any]] = []
    for org in orgs:
        for box in store.list_boxes_in(org.id):
            if box.status not in ("running", "paused"):
                continue
            try:
                if box.status == "running":
                    _end_live_runs(store, box)
                    result = stop_box(box.id, store=store, reason="org_suspended", backend=backend)
                    outcomes.append({"box_id": box.id, "slept": not result["already_stopped"]})
                    continue
                # Paused by a budget, which moves the row at once and leaves the
                # machine up until it is quiet, and never stops it under a live
                # task. `stop_box` takes only a running box, so the machine is
                # stopped here; the row stays `paused`, the budget's to release.
                impl = _resolve_backend(box, backend)
                target = box.endpoint or box.id
                if _observed_state(impl, target, assume="unknown") != "started":
                    continue
                _end_live_runs(store, box)
                method = _pause(impl, target, prefer_suspend=True)
                store.add_event("box", box.id, "org_suspended_machine_slept", {"method": method})
                outcomes.append({"box_id": box.id, "slept": True})
            except (ProvisionError, BackendError) as exc:
                _log.warning("could not put %s of suspended %s to sleep: %s", box.name, org.id, exc)
                outcomes.append({"box_id": box.id, "error": str(exc)})
    return outcomes


def close_org_agents(
    store: FleetStore,
    *,
    org_id: str | None = None,
    backend: Backend | None = None,
) -> list[dict[str, Any]]:
    """Destroy every agent of a closed org, machine and volume (FLOTTA-224).

    `org_id` for the org just closed (the close route runs it after
    answering); without it, every closed org, from the reconcile loop, which is
    how a teardown the substrate refused comes round again. Closing promised
    the agents go at once: their memory is the agency's data too.
    """
    if org_id is not None:
        org = store.get_org(org_id)
        orgs = [org] if org is not None and org.status == "closed" else []
    else:
        orgs = store.list_orgs(status="closed")
    outcomes: list[dict[str, Any]] = []
    for org in orgs:
        for box in store.list_boxes_in(org.id):
            if box.status == "torn_down":
                continue
            if box.status == "provisioning":
                # No machine to name yet. It either gets one, destroyed next
                # sweep, or the stranded-provision sweep finds it by name and
                # destroys it; the purge waits either way.
                outcomes.append({"box_id": box.id, "waiting": "provisioning"})
                continue
            try:
                # The machine first, and only then the row. `teardown_box` is
                # best effort about the machine and closes the row whatever
                # happens, which here would let the purge delete the only
                # record of a machine still holding the agent's memory (the
                # review of #258). `destroy` is idempotent: one already gone
                # answers at once.
                if box.endpoint:
                    _resolve_backend(box, backend).destroy(box.endpoint)
                teardown_box(box.id, store=store, reason="org_closed", backend=backend)
                outcomes.append({"box_id": box.id, "destroyed": True})
            except InvalidTransitionError:
                # The close route's teardown and the loop's reached it together;
                # the other one closed the row, after the same idempotent destroy.
                outcomes.append({"box_id": box.id, "destroyed": True})
            except (ProvisionError, BackendError) as exc:
                _log.warning("could not destroy %s of closed %s: %s", box.name, org.id, exc)
                outcomes.append({"box_id": box.id, "error": str(exc)})
    return outcomes


#: How long a closed org's rows are kept before `purge_closed_orgs` deletes them
#: (FLOTTA-224), unless the fleet setting says otherwise.
DEFAULT_CLOSED_RETENTION_DAYS = 30.0


def resolve_closed_retention_days(env: Mapping[str, str] | None) -> float:
    """`FLOTTA_CLOSED_RETENTION_DAYS`, or 30. Never negative: a typo deletes nothing early."""
    raw = ((env or {}).get("FLOTTA_CLOSED_RETENTION_DAYS") or "").strip()
    try:
        days = float(raw) if raw else DEFAULT_CLOSED_RETENTION_DAYS
    except ValueError:
        return DEFAULT_CLOSED_RETENTION_DAYS
    return days if math.isfinite(days) and days >= 0 else DEFAULT_CLOSED_RETENTION_DAYS


def purge_after(store: FleetStore, org: Org) -> str | None:
    """When a closed org's rows are deleted, as an ISO time; `None` if it isn't closed."""
    if org.status != "closed" or org.closed_at is None:
        return None
    days = resolve_closed_retention_days(_settings_env(store))
    return (datetime.fromisoformat(org.closed_at) + timedelta(days=days)).isoformat()


def purge_closed_orgs(
    store: FleetStore,
    *,
    backend: Backend | None = None,
    now: datetime | None = None,
    days: float | None = None,
) -> list[dict[str, Any]]:
    """The reconcile loop's deletions (FLOTTA-224).

    Every sweep: expired sessions and sign-in links go, and a closed org's
    agents are destroyed if an earlier attempt failed. A closed org past its
    retention period then has every row deleted (`FleetStore.purge_org`), once
    none of its agents is left; until then it waits for the next sweep. What is
    logged is the org's id and row counts, never a name or an address.
    """
    retention = days if days is not None else resolve_closed_retention_days(_settings_env(store))
    outcomes: list[dict[str, Any]] = []
    expired = store.purge_expired_access(now=now)
    if expired:
        outcomes.append({"expired": expired})
    # Visitor conversations past `FLOTTA_EMBED_RETENTION_DAYS` (FLOTTA-288),
    # every sweep, whatever the org's state. Counts only, as above.
    from flotta.embed.config import resolve_retention_days

    swept = store.sweep_embed_retention(days=resolve_retention_days(_settings_env(store)), now=now)
    if swept:
        _log.info("embed retention: %s", swept)
        outcomes.append({"embed_retention": swept})
    outcomes.extend(close_org_agents(store, backend=backend))
    # Published files past their time (FLOTTA-316), and a purged org's bytes
    # before its rows: the rows are the only record of where they are.
    from flotta import artifact_storage, artifacts

    storage = artifact_storage.resolve()
    cleared = artifacts.sweep(store, storage=storage, now=now)
    if cleared:
        outcomes.append({"artifacts_cleared": cleared})
    for org in store.orgs_to_purge(days=retention, now=now):
        try:
            artifacts.delete_org_bytes(store, org.id, storage=storage)
            counts = store.purge_org(org.id)
        except (InvalidTransitionError, artifact_storage.StorageError) as exc:
            _log.warning("not purging closed %s yet: %s", org.id, exc)
            outcomes.append({"org": org.id, "waiting": str(exc)})
            continue
        _log.info("purged closed org %s: %s", org.id, counts)
        outcomes.append({"org": org.id, "purged": counts})
    return outcomes


def _end_live_runs(store: FleetStore, box: Box) -> None:
    """A suspended org's agent's unfinished runs, ended `budget_blocked` as
    `suspended`: they would only fail once its machine stopped."""
    for task in store.list_tasks(box_id=box.id):
        if is_terminal("task", task.status):
            continue
        with contextlib.suppress(InvalidTransitionError):  # its own end got there first
            store.finish_run(task.id, "budget_blocked", error_class="suspended")
            store.add_event("task", task.id, "budget_blocked", {"error": "its org was suspended"})


def _a_turn(store: FleetStore, task_id: str) -> bool:
    """Whether a task is a conversation's turn, recorded by the door (M14.6)."""
    run = store.get_run(task_id)
    return run is not None and run.trigger_kind == "chat"


def sleep_idle_boxes(
    store: FleetStore,
    *,
    backend: Backend | None = None,
    now: datetime | None = None,
    idle_after_s: float | None = None,
    prefer_suspend: bool = True,
) -> list[dict[str, Any]]:
    """Suspend boxes nobody is using. The other half of the cost argument.

    Until this existed, "an idle fleet costs about what a fleet of disks costs"
    was **theoretical**: nothing suspended anything, `flotta stop` was manual,
    and a created box billed CPU until someone remembered it.

    Deliberately *not* folded into `reconcile`. That sweep resolves stranded
    *tasks* and its failure mode is a row that lies; this one spends money and
    its failure mode is an agent that went to sleep mid-thought. Different
    concerns, different blast radius, separate functions — and the loop can run
    one without the other.

    **Suspend, not stop**, where the substrate offers it. M1 measured the
    difference: suspend restores RAM (uptime 44.4s → 53.5s across a cycle)
    where a cold stop does not (72.1s → 6.7s). That was worth nothing when PID
    1 was `sleep infinity`; it is worth a great deal now that it is a Hermes
    that takes seconds to import itself.
    """
    outcomes: list[dict[str, Any]] = []
    for box, quiet_for in idle_boxes(store, now=now, idle_after_s=idle_after_s):
        detail: dict[str, Any] = {"idle_s": round(quiet_for, 1), "reason": "idle"}
        # Idle with a person's hold on its screen: only a lapsed one.
        lapsed = screen_hold(store, box.id, now=now)
        try:
            result = stop_box(box.id, store=store, backend=backend, prefer_suspend=prefer_suspend)
        except (ProvisionError, BackendError) as exc:
            # One box refusing to sleep must not stop the sweep. A machine Fly
            # is having trouble with is exactly the one still costing money.
            outcomes.append({**detail, "box_id": box.id, "slept": False, "error": str(exc)})
            continue
        if lapsed is not None and lapsed.lapsed:
            # After the stop: until the machine is asleep the hold still held.
            # Holds nothing more from here (`screen_hold`), until the screen
            # changes hands again, so the next wake isn't four more hours.
            store.add_event(
                "box",
                box.id,
                SCREEN_HOLD_LAPSED_EVENT,
                {**lapsed.details(), "quiet_s": round(quiet_for, 1)},
            )
            detail["screen_hold_lapsed"] = True
        outcomes.append({**detail, "box_id": box.id, "slept": True, "method": result.get("method")})
    return outcomes
