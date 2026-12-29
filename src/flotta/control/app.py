"""The control plane — fleet state over HTTP (M4.5).

§8.6 gives this one line: "control plane as a deployable service; Postgres;
Dockerfile." M4 landed the Postgres half. This is the service: a small
always-on process that owns the reconcile loop and serves the fleet to
whatever wants to read it.

It is §8.1's "boring block" — ~256MB and a public HTTPS endpoint, deployable on
anything. The interesting requirements all live below the `Backend` line.

## Authentication (M5)

Every `/api/*` route requires a scoped token signed with `$FLOTTA_SIGNING_KEY`
— see `flotta.auth` for the token design and why revocation is a key rotation.
Routes declare the scope they need; `box:destroy` is separate from
`fleet:write` because `DELETE /api/boxes/{id}` destroys someone's agent *and
its memory*, and a dashboard that shows a fleet should not carry that.

`/health` is deliberately open. It reports whether the reconcile loop is
sweeping and nothing about the fleet's contents, and a liveness probe cannot
hold a credential.

`/public/founding` is open too. It reports how many Founding Studio places
are taken, how many remain, and the total of five. It names no org and no
person. The marketing site reads it with GET. When the database does not
answer within a couple of seconds, the response is 503 and names nothing.

The bind guard survives, with a smaller job. It used to mean "there is no way
to authenticate this, so do not expose it"; it now means "auth is not
configured, so do not expose it". Copying Hermes's own gate was deliberate: M3
hit that gate, tried to work around it with a socat forwarder, and the
workaround was the wrong answer — the gate was right.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import ipaddress
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from flotta import client_words, db
from flotta.address import parse as parse_address
from flotta.alerts import WebhookRefused, allow_local_webhooks, check_webhook_url, run_alert_loop
from flotta.approval_mail import run_approval_mail_loop
from flotta.auth import (
    CHAT_PROTOCOL,
    DEFAULT_CLIENT,
    DEFAULT_ORG,
    SCOPE_AUTH_RELAY,
    SCOPE_BOX_CHAT,
    SCOPE_BOX_DESTROY,
    SCOPE_BOX_PEER,
    SCOPE_FLEET_READ,
    SCOPE_FLEET_ROUTE,
    SCOPE_FLEET_WRITE,
    SCOPE_GIT_CREDENTIAL,
    SCOPE_ORG_ADMIN,
    SCOPE_ORG_GOVERN,
    SCOPE_PORTAL_READ,
    SCOPE_REPORT_SEND,
    SCOPE_RUN_CREATE,
    SIGNING_KEY_ENV,
    TICKET_PROTOCOL_PREFIX,
    TICKET_TTL_S,
    USER_SUBJECT_PREFIX,
    AuthError,
    Token,
    admits,
    admits_tenant,
    is_api_key,
    is_client_person,
    is_embed_host,
    is_governor,
    is_report_sender,
    key_token,
    mint,
    mint_ticket,
    person_token,
    resolve_signing_key,
    scopes_for_role,
    screen_grant,
    subject_box,
    verify,
)
from flotta.caller import (  # noqa: F401 - re-exported: tests and the CLI read them here
    TRUSTED_PROXY_HOPS_ENV,
    caller_address,
    resolve_trusted_proxy_hops,
)
from flotta.control.loop import DEFAULT_INTERVAL_S, LoopState, run_reconcile_loop
from flotta.control.ratelimit import RateLimit, hit_all
from flotta.github import GITHUB_TOKEN_ENV
from flotta.pulls import run_pull_request_loop
from flotta.relay import (
    DEFAULT_TIMEOUT_S as RELAY_TIMEOUT_S,
)
from flotta.relay import (
    EVENT_TEXT_CHARS,
    PEER_ANSWERED,
    PEER_ASKED,
    PEER_ASKED_BY,
    PEER_FAILED,
    PEER_REFUSED,
    PEER_REPLIED,
    Chains,
    RelayRefused,
    deliver_through_door,
    envelope,
)
from flotta.runs import RUN_DEADLINE_S, chat_conversation
from flotta.store import (
    AGENCY_GITHUB_UNAVAILABLE,
    INVITE_TTL_S,
    LIMIT_KINDS,
    LINK_TTL_S,
    SEAT_ROLES,
    TASK_STATUSES,
    BoxBusyError,
    CustomImagesOffError,
    DuplicateMembershipError,
    DuplicateTenantError,
    FleetStore,
    FoundingClosedError,
    InvalidAccountError,
    InvalidImageError,
    InvalidTenantError,
    InvalidTransitionError,
    LastOwnerError,
    LimitReachedError,
    NotOperatorError,
    OrgNotActiveError,
    UnknownEntityError,
    is_terminal,
    normalize_email,
    postgres_target,
    reaches_fleet_github,
)

try:
    # At module level because FastAPI resolves a route's annotations against
    # this module's globals, and these two are only ever annotations. The rest
    # of FastAPI is imported in `create_app`, so the CLI can import this module
    # without the `control` extra.
    from fastapi import BackgroundTasks, Request
except ImportError:  # pragma: no cover - create_app's own import says so
    BackgroundTasks = Request = Any  # type: ignore[assignment,misc]

_log = logging.getLogger("flotta.control")

#: How long `/machine`'s two slow reads took (FLOTTA-182). `server_logs` turns
#: it on at INFO beside the GitHub timing; the rest of flotta's INFO stays off.
MACHINE_TIMING_LOG = "flotta.control.machine"

#: What a read-only session may still be used for (M12.9). Looking, and
#: ending itself: signing out changes nothing about the org being viewed.
_LOOKING = frozenset({"GET", "HEAD", "OPTIONS"})
_ENDS_ITSELF = ("POST", "/api/auth/sign-out")

#: A read-only session's token: what an owner may read, and no scope that
#: writes. The method check in `_session_token` is what refuses a change;
#: this is so a route that forgot to be a GET still meets a 403.
VIEW_AS_SCOPES = frozenset({SCOPE_FLEET_READ, SCOPE_ORG_ADMIN})

#: Live provisioning threads, held so nothing collects them mid-flight.
_provisioning: set[threading.Thread] = set()

#: Agents whose model is being changed by a thread of this process (FLOTTA-99).
#: The timeline says the same thing, but two requests can both read it before
#: either writes; this is the check that holds between them.
_model_changes_running: set[str] = set()
_model_changes_lock = threading.Lock()

#: Agents being resized by a thread of this process (FLOTTA-157), for the
#: reason `_model_changes_running` exists.
_resizes_running: set[str] = set()
_resizes_lock = threading.Lock()


def _record_unfinished_change(
    store_factory: Any, box_id: str, model: str, error: Exception
) -> None:
    """Record that a started model change ended early, on a connection of its own.

    The one it was using may be what failed. Best effort for the same reason:
    if this fails too, `MODEL_CHANGE_STALE_S` ends the change on the timeline.
    """
    from flotta.provision import MODEL_CHANGE_FAILED

    try:
        store = store_factory()
        try:
            store.add_event(
                "box", box_id, MODEL_CHANGE_FAILED, {"model": model, "error": str(error)[:400]}
            )
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001
        _log.warning("could not record %s's unfinished model change: %s", box_id, exc)


def _record_unfinished_resize(
    store_factory: Any, box_id: str, memory_mb: int, error: Exception
) -> None:
    """`_record_unfinished_change`, for a resize: on its own connection, best effort."""
    from flotta.provision import SIZE_CHANGE_FAILED

    try:
        store = store_factory()
        try:
            store.add_event(
                "box",
                box_id,
                SIZE_CHANGE_FAILED,
                {"memory_mb": memory_mb, "error": str(error)[:400]},
            )
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001
        _log.warning("could not record %s's unfinished resize: %s", box_id, exc)


def _record_unfinished_screen(
    store_factory: Any, box_id: str, started: dict[str, Any], error: Exception
) -> None:
    """`_record_unfinished_resize`, for a screen change, and for the resize it
    started with it."""
    from flotta.provision import SCREEN_CHANGE_FAILED, SIZE_CHANGE_FAILED

    try:
        store = store_factory()
        try:
            store.add_event(
                "box",
                box_id,
                SCREEN_CHANGE_FAILED,
                {"screen": started.get("screen"), "error": str(error)[:400]},
            )
            if started.get("resized"):
                store.add_event(
                    "box",
                    box_id,
                    SIZE_CHANGE_FAILED,
                    {"memory_mb": started.get("memory_mb"), "error": str(error)[:400]},
                )
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001
        _log.warning("could not record %s's unfinished screen change: %s", box_id, exc)


def _build() -> str:
    """Which commit is running.

    `/health` said the process was up and nothing about *what* it was. That is
    indistinguishable from the interesting question during a deploy: a restart
    caused by a changed variable looks exactly like a restart caused by new
    code, and reading one as the other cost this project a wasted machine and
    an hour of misdiagnosis — the bug was hunted in Railway's variables, which
    were correct all along.

    Render sets `RENDER_GIT_COMMIT` and Railway `RAILWAY_GIT_COMMIT_SHA`;
    `$FLOTTA_BUILD` is the override for anywhere else. Unknown is reported as
    unknown rather than guessed.
    """
    for name in ("FLOTTA_BUILD", "RENDER_GIT_COMMIT", "RAILWAY_GIT_COMMIT_SHA"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value[:12]
    return "unknown"


def _peek_for(impl: Any, name: str) -> str | None:
    """The endpoint `create` would adopt for a name, or None.

    Best-effort by construction: a probe that fails must not stop a create, or
    a Fly hiccup becomes an outage for the one verb that adds capacity.
    """
    from flotta.provision import _peek_endpoint

    try:
        return _peek_endpoint(impl, name)
    except Exception:  # noqa: BLE001
        return None


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: Sign-in links one address may ask for per link lifetime. Enough for a
#: person who mistyped, deleted the email or switched devices.
LINK_LIMIT_PER_ADDRESS = 5
#: And one caller, across addresses. The web app's server is one caller for
#: every browser, so it names the browser (`CALLER_IP_HEADER`) and the limit
#: applies to that; anyone else is limited by the address they connect from.
LINK_LIMIT_PER_IP = 30
LINK_LIMIT_WINDOW_S = LINK_TTL_S
#: Invites one org may send per window. A pending org is a stranger who signed
#: up, and an invite carries the org's own name to any address it is given, so
#: a pending org sends enough to bring in a small team and no more.
INVITE_LIMIT_PER_ORG = 20
INVITE_LIMIT_PER_PENDING_ORG = 3
#: Calls one webhook trigger may take per minute, counted once a call has
#: proved it holds the secret: a stranger's calls cannot use up a client's
#: allowance. Above the queue cap's three waiting runs on purpose; this is a
#: guard on a caller in a loop, the cap is the guard on cost.
HOOK_LIMIT_PER_TRIGGER = 30
HOOK_LIMIT_WINDOW_S = 60.0
#: A chat run's prompt when the turn began without one the door heard: the
#: agent carrying on by itself, or a prompt sent before the door was listening.
CHAT_NO_PROMPT = "(a turn the door heard begin without a prompt)"
#: The most steps the door may send for one turn; the store keeps `MAX_STEPS`.
CHAT_MAX_STEPS_SENT = 2_000
#: The browser behind a sign-in request, as the web app's server says. Only
#: believed on the operator's token holding `auth:relay`: from anyone else it
#: would be a way to pick a fresh bucket for every request.
CALLER_IP_HEADER = "X-Flotta-Caller-IP"
INTERVAL_ENV = "FLOTTA_RECONCILE_INTERVAL_S"


def _default_reachable(repo: str, *, token: str | None) -> Any:
    """The real GitHub check, behind a function so `create_app` can replace it.

    Imported lazily: `flotta.github` pulls in `httpx` only when it actually
    asks, and the CLI imports this module for `flotta serve`.
    """
    from flotta.github import repo_reachable

    return repo_reachable(repo, token=token)


class InsecureBindError(RuntimeError):
    """Refused to expose the fleet without authentication."""


def check_bind(host: str, *, env: dict[str, str] | None = None) -> None:
    """Refuse a non-loopback bind while there is no auth to put in front of it.

    Three states, and each is defensible on its own:

    - **no key, loopback** — runs unauthenticated. This is local development,
      where the port is already only reachable by whoever is sitting there, and
      demanding a token to run `just serve` would buy nothing.
    - **no key, public** — refused. Fails closed at startup rather than
      warning: a warning in a deploy log is read once, by the person who
      already knew, and the thing being protected is a kill switch for an
      agent's whole memory.
    - **key set, any bind** — every request needs a scoped token.

    `FLOTTA_CONTROL_ALLOW_INSECURE_BIND` is **gone**. It existed because there
    was no way to authenticate a public bind, so the only options were "refuse"
    or "refuse unless you promise you own the network". There is a way now, and
    keeping an override that skips it would mean shipping the hole this
    milestone closed.
    """
    env = os.environ if env is None else env
    if host in LOOPBACK_HOSTS:
        return
    if resolve_signing_key(env):
        return
    raise InsecureBindError(
        f"refusing to bind {host!r} with no authentication: "
        f"DELETE /api/boxes/<id> destroys a box and everything it remembers.\n"
        f"Configure a signing key — `flotta token key` and set ${SIGNING_KEY_ENV} "
        f"— or bind 127.0.0.1 and reach it over a tunnel."
    )


#: The Postgres stores this process has prepared (schema laid, migrations
#: applied), by URL. `_store_factory` prepares each once.
_prepared: set[str] = set()

#: Set only while `GET /public/founding` opens its store. That read passes a
#: short connect timeout and stays off the idle pool, so the limit cannot
#: reach another route. Unset, `_store_factory` is unchanged.
_public_read_timeout: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "flotta_public_read_timeout", default=None
)


def _store_factory() -> FleetStore:
    """A fresh store per request, **prepared once per process**, on a reused
    connection.

    Per-request rather than one long-lived store, for the same reason the
    dashboard opens SQLite per request: a pinned snapshot served to a polling
    UI is stale in the one way a fleet view must never be. Reusing the
    *connection* underneath does not change that; each store still reads the
    database as it is now.

    **Preparing, on Postgres, takes a lock.** Opening a store lays the schema
    and applies migrations under a fleet-wide advisory lock, so doing it per
    request queued every request behind every other. The first open in this
    process prepares, and every later one only connects. A deploy is a new
    process, so new migrations still apply on its first request.

    **And connecting is not cheap either** (FLOTTA-178). Removing the lock
    changed nothing measurable on Render: a signed-in request opens two stores
    (the session, then the route), and opening a Postgres connection was 82%
    of the control plane's CPU, more when a page's dozen requests connect at
    once. On half a CPU that is a second and a half per page. So the stores
    here reuse idle connections (`db.connect`'s `reuse`), which took a page's
    burst from 391 ms to 18 ms on a server held to half a CPU.

    SQLite is prepared on every open, as before: it is a local file, which can
    be deleted under a running server, and preparing it costs nothing. It has
    no connections worth keeping, either.

    Two first requests at once may both prepare, which is what every request
    did before and is safe for the same reason (the lock).

    A public founding read sets `_public_read_timeout` first. That open uses
    its own connection, with a connect timeout, and does not take one from
    the idle pool. Every other call leaves the variable unset and reaches
    the pool as before.
    """
    # No argument on purpose: FleetStore owns the $FLOTTA_DATABASE_URL /
    # $FLOTTA_STORE / ./fleet.db chain. This function used to re-implement it
    # and got it wrong — the service honoured the database URL but not
    # $FLOTTA_STORE, and served an empty fleet from a file nobody meant while
    # `flotta ps` in the same shell listed the real one.
    timeout = _public_read_timeout.get()
    url = postgres_target()
    if url is None:
        if timeout is None:
            return FleetStore()
        return FleetStore(connect_timeout=timeout, statement_timeout_ms=_timeout_ms(timeout))
    if timeout is None:
        store = FleetStore(prepare=url not in _prepared, reuse=True)
    else:
        store = FleetStore(
            prepare=url not in _prepared,
            reuse=False,
            connect_timeout=timeout,
            statement_timeout_ms=_timeout_ms(timeout),
        )
    _prepared.add(url)
    return store


def _timeout_ms(timeout_s: float) -> int:
    """`timeout_s` as whole milliseconds, for `statement_timeout`."""
    return int(timeout_s * 1000)


#: Do not write an `addressed` event more often than this. Without a floor,
#: every HTTP request through the door would append a row — the event log is
#: the fleet's history, not a request log, and one row per request would bury
#: the transitions a human actually reads it for.
ACTIVITY_FLOOR_S = 60.0


def _record_activity(store: Any, box_id: str) -> bool:
    """Note that a box was addressed, at most once a minute.

    This is the activity signal idle-sleep runs on. It lives in the event log
    rather than a `boxes.last_active_at` column because the store has no
    migration machinery — the schema is `CREATE TABLE IF NOT EXISTS` and
    nothing else, so a new column would silently break every existing fleet.

    Rate-limited by reading the newest event first, which costs one query on a
    path that is already making an HTTP round trip.
    """

    from flotta.provision import ADDRESSED_EVENT, last_activity_at

    try:
        seen = last_activity_at(store, box_id)
    except Exception:  # pragma: no cover - a box that vanished mid-request
        return False
    if seen is not None and (datetime.now(UTC) - seen).total_seconds() < ACTIVITY_FLOOR_S:
        return False
    store.add_event("box", box_id, ADDRESSED_EVENT, {"via": "front-door"})
    return True


def _known_fleet_ref() -> str | None:
    from flotta.releases import known_fleet_hermes_ref

    return known_fleet_hermes_ref()


def _build_region() -> str:
    """Where the throwaway build machine is created.

    `fly volumes create` refuses to run without a region off a TTY and a deploy
    wants one too, so "unset" cannot mean "decide later" — `resolved_region`
    turns an unset config into a concrete one, exactly as `fly-up` does.
    """
    from flotta.fly import FlyConfig

    return FlyConfig.from_env().resolved_region()


def _box_dict(
    box: Any,
    meta: Any = None,
    *,
    model: str | None = None,
    fleet_model: str | None = None,
    given: str | None = None,
    model_change: dict[str, Any] | None = None,
    clients_answer_approvals: bool = False,
    client_screen_control: bool = False,
    suggests_next_steps: bool = True,
    language: str | None = None,
    memory_mb: int | None = None,
    size_change: dict[str, Any] | None = None,
    screen_change: dict[str, Any] | None = None,
    greeting: Any = None,
) -> dict[str, Any]:
    """The row, plus who the agent is when the caller has looked that up.

    `display_name` / `description` / `instructions` are always present so the
    app never reads `undefined` — `None` means "not set", which is a real
    state. A read route then removes `instructions` for a caller who may not
    see them (`_for_reader`), so absent means "not yours", never "none".

    `meta` is optional because the identity is a side table: the list
    endpoint fetches it in one query for the fleet, the single-box endpoints
    fetch one row, and a few internal callers have no store handy and get
    Nones — which is honest, since they did not look.
    """
    from dataclasses import asdict

    out = asdict(box)
    out["display_name"] = meta.display_name if meta else None
    out["description"] = meta.description if meta else None
    out["instructions"] = meta.instructions if meta else None
    # How it opens a conversation nobody has spoken in yet (FLOTTA-279): a
    # welcome and up to three prompts to start from. A front end draws them;
    # the agent is never sent them. Always present, as the three above are.
    out["welcome"] = greeting.welcome if greeting else None
    out["starters"] = list(greeting.starters) if greeting else []
    # What model the agent runs (FLOTTA-39), and whose choice that is: its
    # own, or the fleet's. `None` for both means the fleet has no model at
    # all, which the window should say rather than guess.
    #
    # For one that follows the fleet, what its machine was `given` wins over
    # the default (FLOTTA-86): a new default reaches no existing agent, and
    # reporting it as what they run made the window wrong the moment the
    # operator changed it. `fleet_model` is the default now, for comparing.
    out["model"] = model or given or fleet_model
    out["model_source"] = "agent" if model else ("fleet" if out["model"] else None)
    out["fleet_model"] = fleet_model
    # A change under way, or the last one failing (FLOTTA-99): what lets the
    # window say "restarting" and an open conversation expect the drop.
    out["model_change"] = model_change
    out["clients_answer_approvals"] = clients_answer_approvals
    # Whether a client's people may drive the agent's screen, not only watch
    # it (FLOTTA-209). `screen`, from the row, says whether there is one.
    out["client_screen_control"] = client_screen_control
    # Whether follow-ups are proposed after its answers (FLOTTA-282): on unless
    # the agency turned them off, since each is a small call on its usage.
    out["suggests_next_steps"] = suggests_next_steps
    # The language it is set to speak (FLOTTA-329), from its rules, which a
    # client's people may not read: a front end says what it waits for in it.
    # None is "not set", and the front end's own choice.
    out["language"] = language
    # The machine's memory in MB (FLOTTA-157), from the store rather than the
    # substrate (`provision.box_sizes`); None when nothing has said. And a
    # resize under way, which restarts the agent the way a model change does.
    out["memory_mb"] = memory_mb
    out["size_change"] = size_change
    # Whether it has a screen is the row's `screen` (FLOTTA-208). The least a
    # screen agent may have, so the window says why smaller sizes are not on
    # offer rather than copying the number; and a change under way.
    from flotta.backend import SCREEN_MIN_MEMORY_MB

    out["screen_min_memory_mb"] = SCREEN_MIN_MEMORY_MB
    out["screen_change"] = screen_change
    return out


def _model_of(store: Any, box_id: str) -> str | None:
    """The model an agent is to be on: a change under way's, else its own.

    The front door holds a client to it (FLOTTA-128), so it must be what the
    web app asks for: the single-box read's `model_change.model` while that is
    `pending`, else its `model` (flotta-cloud `conversationFacts`). A reconnect
    during the restart reads it before the change has recorded its result
    (FLOTTA-101). A change that then fails leaves a client on the model the
    agency asked for, which the operator's list already allows.
    """
    from flotta.provision import fleet_model, model_changes, model_given_by_default

    change = model_changes(store, [box_id]).get(box_id)
    if change and change.get("state") == "pending" and change.get("model"):
        return str(change["model"])
    return (
        store.model_for_box(box_id)
        or store.models_given([box_id]).get(box_id)
        or model_given_by_default()
        or fleet_model(store)
    )


def _with_meta(store: Any, box: Any) -> dict[str, Any]:
    from flotta.provision import (
        box_sizes,
        fleet_model,
        model_changes,
        model_given_by_default,
        screen_changes,
        size_changes,
    )
    from flotta.rules import language_of

    return _box_dict(
        box,
        store.meta_for_box(box.id),
        model=store.model_for_box(box.id),
        fleet_model=fleet_model(store),
        given=store.models_given([box.id]).get(box.id) or model_given_by_default(),
        model_change=model_changes(store, [box.id]).get(box.id),
        clients_answer_approvals=store.clients_answer_approvals(box.id),
        client_screen_control=store.clients_control_screen(box.id),
        suggests_next_steps=store.suggests_next_steps(box.id),
        language=language_of(store.rules_for_boxes([box.id]).get(box.id)),
        memory_mb=box_sizes(store, [box.id]).get(box.id),
        size_change=size_changes(store, [box.id]).get(box.id),
        screen_change=screen_changes(store, [box.id]).get(box.id),
        greeting=store.greeting_for_box(box.id),
    )


def _reads_instructions(token: Token | None) -> bool:
    """Whether `token` may read an agent's standing instructions (FLOTTA-84).

    Whoever may change them (`fleet:write`), and the operator viewing an agency
    as its owner (`org:admin`, read-only). Not a client viewer: instructions
    are how an agency runs the agent *for* that client, and a client reads its
    description instead. `None` is a loopback control plane with no auth,
    whose caller is the operator.
    """
    return token is None or bool(token.scopes & {SCOPE_FLEET_WRITE, SCOPE_ORG_ADMIN})


def _for_reader(row: dict[str, Any], token: Token | None) -> dict[str, Any]:
    """`row`, without the instructions if `token` may not read them."""
    if not _reads_instructions(token):
        row.pop("instructions", None)
    return row


#: Where a stored diagnostic may carry an agent's instructions: Fly's error
#: quoted a failed `machine run` whole, `--env FLOTTA_INSTRUCTIONS=…` included,
#: and an `exec` as its `/bin/sh -c` command, which for an instruction write is
#: those instructions in base64. `fly_backend._shown` stopped both at the
#: source; events recorded before that are still in the store.
_INSTRUCTION_MARKERS = ("FLOTTA_INSTRUCTIONS=", "/bin/sh -c ")
WITHHELD = "… (withheld: it may contain the agent's standing instructions)"


def _withheld(value: Any, instructions: str | None) -> Any:
    """`value` with the agent's instructions taken out, for a caller who may
    not read them (FLOTTA-84): every string cut where a marker begins, and the
    current instructions replaced wherever they appear whole.

    Cut to the end, because an old diagnostic quoted the command unquoted and
    nothing marks where the instructions in it stop. A marker already followed
    by `…` was redacted where it was written, and the rest of that string,
    Fly's own reason among it, is kept."""
    if isinstance(value, str):
        for marker in _INSTRUCTION_MARKERS:
            at = 0
            while (at := value.find(marker, at)) >= 0:
                at += len(marker)
                if not value.startswith("…", at):
                    value = value[:at] + WITHHELD
                    break
        if instructions and instructions in value:
            value = value.replace(instructions, WITHHELD)
        return value
    if isinstance(value, dict):
        return {k: _withheld(v, instructions) for k, v in value.items()}
    if isinstance(value, list):
        return [_withheld(v, instructions) for v in value]
    return value


def _epoch(iso: str | None) -> float | None:
    """A store timestamp as seconds since the Unix epoch, or None.

    **Epoch rather than the ISO string the store keeps**, because the only
    consumer compares it against a Hermes session's `started_at`, which is a
    float. Handing the app two formats to reconcile would put a date parser in
    the window for a comparison that is a subtraction.

    A timestamp that will not parse returns None rather than raising: this
    decides whether to reuse a conversation, and a malformed row must not take
    down the read of an agent that is otherwise fine.
    """
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


#: How a client's viewer may group its usage (D29): by day and by agent. Never
#: by client, which is the agency's view, or by model, which is how it runs it.
VIEWER_USAGE_GROUPS = frozenset({"day", "box"})

#: The runs a client's viewer never sees (D29): conversations, which are the
#: people's who had them. A viewer has none of its own.
VIEWER_HIDDEN_KINDS = ("chat", "notice")

#: What a client's viewer never reads of a run (D29): the agency's words to the
#: agent, what a trigger fed it, and the agency's note on settling a failure.
RUN_FIELDS_WITHHELD = ("prompt", "input", "resolved_by", "resolved_note")


def _portal_reader(token: Token | None) -> bool:
    """A client's viewer (M16.1, D29): `portal:read`, one client, changes nothing.

    A client's systems hold `fleet:write` (an integration's token) and read as
    the agency's API does; a client user holds `box:chat` and no `portal:read`.
    """
    return (
        token is not None
        and token.client is not None
        and token.allows(SCOPE_PORTAL_READ)
        and not token.allows(SCOPE_FLEET_WRITE)
    )


def _client_user(token: Token | None) -> bool:
    """A client's user (FLOTTA-285): one client's, talks to its agents (`box:chat`).

    Not an agent's own token, a run's or a chat ticket's, which hold `box:chat`
    for one agent (`token.box`); not the agency's people or a client's systems,
    who can change an agent (`fleet:write`).
    """
    return (
        token is not None
        and token.client is not None
        and token.box is None
        and subject_box(token.subject) is None
        and token.allows(SCOPE_BOX_CHAT)
        and not token.allows(SCOPE_FLEET_WRITE)
    )


def create_app(
    *,
    store_factory: Any = _store_factory,
    run_loop: bool = True,
    #: Answer `202` and provision on a background task rather than holding the
    #: request open for minutes. Off in tests, where a synchronous create is
    #: what the assertions are about — and where there is no proxy to time out.
    background: bool = True,
    interval_s: float | None = None,
    loop_runner: Any = None,
    #: Starts the first fleet-image lookup when the server starts, so the first
    #: Settings tab after a deploy does not wait on `flyctl releases`
    #: (FLOTTA-182). `None` warms nothing — the suite's default, because the
    #: real one runs `flyctl` whenever `$FLOTTA_FLY_APP` is in the environment
    #: a test inherited. The servers pass `provision.warm_release_cache`.
    warm_release_cache: Any = None,
    signing_key: str | None = None,
    #: Asks GitHub whether the fleet token can reach a repository, before a
    #: grant is stored. Injected for the same reason every Fly touchpoint is:
    #: the suite must stay hermetic and $0, and the default here would make a
    #: real HTTPS call the moment `$FLOTTA_GITHUB_TOKEN` was set in the
    #: environment a test happened to inherit.
    reachable: Any = None,
    #: The GitHub App agencies connect their own GitHub through (FLOTTA-22).
    #: Injected for the reason `reachable` is. `None` reads the environment,
    #: which may say this deployment has not registered one.
    github_app: Any = None,
    #: Carries one message to another agent and returns its reply. Injected
    #: for the same reason as `reachable`, and with more at stake: the default
    #: opens a WebSocket to a live box through the front door and spends a
    #: model call. An `async (peer_name, text, *, title) -> str`.
    deliver: Any = None,
    #: Whether a model id exists before an agent is pointed at it. Injected
    #: for the reason `reachable` is: the default asks OpenRouter over HTTPS.
    #: A `(model, base_url) -> model_catalog.Known`.
    known_model: Any = None,
    #: Delivers a sign-in link: a `mail.Mailer`. Injected so the suite sends
    #: nothing; `None` resolves it from the environment (`mail.resolve_mailer`),
    #: which may also decide there is no way to deliver one.
    mailer: Any = None,
    #: Where sign-in links point: the web app. `None` reads `$FLOTTA_APP_URL`.
    app_url: str | None = None,
    #: Proxies in front of this process (`caller_address`). `None` reads
    #: `$FLOTTA_TRUSTED_PROXY_HOPS`.
    trusted_proxy_hops: int | None = None,
    #: Reaches MCP servers' OAuth endpoints (FLOTTA-125), injected for the reason
    #: `reachable` is. An `httpx.BaseTransport`; `None` is the network.
    mcp_oauth_transport: Any = None,
    #: The origin agent-made files are served from (FLOTTA-316). `None` reads
    #: `$FLOTTA_PREVIEW_URL`; unset there too, nothing can be published.
    preview_url: str | None = None,
    #: Where published files are kept: an `artifact_storage.ArtifactStorage`.
    #: `None` reads the environment.
    artifact_storage: Any = None,
    #: Holds one run's conversation with its agent (`flotta.runner.Deliver`).
    #: Injected for the reason `deliver` is. `None` goes through the front
    #: door, and needs a signing key to mint the run's token.
    deliver_run: Any = None,
    #: Reads and merges the pull requests agents open (FLOTTA-171), as
    #: `pulls.Fetch`. Injected for the reason `reachable` is; `None` is GitHub.
    github_fetch: Any = None,
    #: Judges a request before its agent starts (FLOTTA-173): `judge.judge`'s
    #: signature. Injected for the reason `reachable` is; `None` asks Jev.
    judge_request: Any = None,
    #: Reaches the model provider for the Architect's calls (FLOTTA-250).
    #: Injected for the reason `reachable` is: an `httpx.AsyncBaseTransport`;
    #: `None` is the network. Nothing is sent without `$FLOTTA_ARCHITECT_API_KEY`.
    architect_transport: Any = None,
    #: Reaches the model gateway for an agent's follow-ups (FLOTTA-282).
    #: Injected for the reason `reachable` is: an `httpx.AsyncBaseTransport`;
    #: `None` is the network. Nothing is sent without `$FLOTTA_GATEWAY_URL`.
    next_steps_transport: Any = None,
    #: Where an embed action's test call goes (FLOTTA-296), and how a webhook's
    #: host resolves: an `httpx.AsyncBaseTransport` and an async resolver.
    #: Injected for the reason `reachable` is; `None` is the network.
    embed_action_transport: Any = None,
    embed_action_resolve: Any = None,
) -> Any:
    """Build the control-plane app.

    `run_loop=False` is for tests and for anyone running a second replica that
    should serve reads without racing the first one's reconciliation — two
    loops reconciling the same fleet is not harmful (the store's transitions
    are validated) but it is wasted backend calls.

    `signing_key` overrides `$FLOTTA_SIGNING_KEY`. **Resolved once, here, at
    construction** rather than per request: an app that picks up a key change
    mid-flight would silently start accepting tokens it was rejecting a moment
    earlier, and "is this thing authenticated?" would have no stable answer.
    Rotating the key means restarting the process, which is also what makes
    rotation a real revocation.
    """
    from fastapi import Depends, FastAPI, Header, HTTPException, Query

    from flotta.founding import FoundingCors, SpotsCache
    from flotta.mail import (
        DECLINE_REASON_MAX,
        Message,
        approved_message,
        declined_message,
        invite_message,
        print_mailer,
        resolve_app_url,
        resolve_mailer,
        resolve_reply_to,
        resumed_message,
        sign_in_message,
        sign_in_url,
        sign_up_message,
        suspended_message,
    )

    resolved_interval = interval_s
    if resolved_interval is None:
        raw = (os.environ.get(INTERVAL_ENV) or "").strip()
        resolved_interval = float(raw) if raw else DEFAULT_INTERVAL_S

    state = LoopState(interval_s=resolved_interval)

    # Where new agents go, checked now: a typo in `$FLOTTA_BACKEND` refuses to
    # start, rather than starting healthy and failing the first create.
    from flotta.backend import default_scheme

    default_scheme()

    key = signing_key if signing_key is not None else resolve_signing_key()
    if key is None:
        _log.warning(
            "no %s configured: the fleet API is UNAUTHENTICATED. Anyone who can "
            "reach this port can destroy any box and everything it remembers. "
            "This is refused on a non-loopback bind; mint a key with "
            "`flotta token key` before exposing it.",
            SIGNING_KEY_ENV,
        )

    deliver_link = mailer if mailer is not None else resolve_mailer(keyless=not key)
    if deliver_link is None:
        _log.warning(
            "no $FLOTTA_RESEND_API_KEY: sign-in links cannot be delivered, so none "
            "will be made. Set it, or $FLOTTA_PRINT_SIGN_IN_LINKS=1 to print them "
            "to this log on a machine whose log only you can read."
        )
    link_base = app_url if app_url is not None else resolve_app_url()
    # Both raise on a typo, so a fleet that would serve previews from the wrong
    # place, or keep clients' files in the wrong one, does not start.
    from flotta import artifact_storage as artifact_stores
    from flotta import preview as previews

    preview_base = previews.preview_origin(
        None if preview_url is None else {previews.PREVIEW_URL_ENV: preview_url}
    )
    previews.check_apart(
        preview_base,
        {
            "$FLOTTA_APP_URL": link_base,
            "$FLOTTA_CONTROL_URL": os.environ.get("FLOTTA_CONTROL_URL", ""),
        },
    )
    artifact_store = artifact_storage if artifact_storage is not None else artifact_stores.resolve()
    reply_to = resolve_reply_to()
    local_webhooks = allow_local_webhooks(keyless=not key)
    # Where tickets send a browser: refused now, not in a ticket nobody can use.
    from flotta.client import browser_door

    browser_door()
    per_address = RateLimit(LINK_LIMIT_PER_ADDRESS, LINK_LIMIT_WINDOW_S)
    per_ip = RateLimit(LINK_LIMIT_PER_IP, LINK_LIMIT_WINDOW_S)
    invites_per_org = RateLimit(INVITE_LIMIT_PER_ORG, LINK_LIMIT_WINDOW_S)
    invites_per_pending_org = RateLimit(INVITE_LIMIT_PER_PENDING_ORG, LINK_LIMIT_WINDOW_S)
    hooks_per_trigger = RateLimit(HOOK_LIMIT_PER_TRIGGER, HOOK_LIMIT_WINDOW_S)
    proxy_hops = (
        trusted_proxy_hops if trusted_proxy_hops is not None else resolve_trusted_proxy_hops()
    )

    def require(*scopes: str, any_of: bool = False):
        """A dependency that admits a request carrying **all** of `scopes`.

        All rather than any: a route that needs two permissions needs two, and
        an "any" default is the kind of thing that reads as fine until someone
        adds a second scope to a route and quietly widens it. `any_of=True` is
        the explicit exception, for the two routes the door shares with a
        person (`needs_route`).

        With no key configured this admits everything, which is the documented
        loopback-development state — `check_bind` is what stops that reaching a
        public interface, and it is enforced at startup rather than here so the
        failure is a refusal to boot rather than a 401 nobody sees.

        **A session is honoured with or without a key** (M12.2): it is a row in
        the store, not a signature, and a web app run locally against a keyless
        control plane must see one agency's view, not the operator's over
        everything. It becomes the token its membership would mint
        (`_session_token`), and from here on nothing can tell the two apart.

        **So is an API key** (M14.5), for the same reason: a row, not a
        signature. It becomes a token for its one agent holding `run:create`
        alone (`_api_key_token`), which only the run routes accept.
        """

        def dependency(
            request: Request, authorization: str | None = Header(default=None)
        ) -> Token | None:
            scheme, _, credential = (authorization or "").partition(" ")
            if scheme.lower() == "session":
                token = _session_token(credential.strip(), request)
            elif scheme.lower() == "bearer" and is_api_key(credential.strip()):
                token = _api_key_token(credential.strip())
            elif key is None:
                return None
            elif scheme.lower() != "bearer":
                # 401 with the challenge, not 403: the caller sent nothing, so
                # the answer is "authenticate", not "you may not".
                raise HTTPException(
                    status_code=401,
                    detail="missing bearer token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            else:
                try:
                    token = verify(credential.strip(), key=key)
                except AuthError as exc:
                    raise HTTPException(
                        status_code=401,
                        detail=str(exc),
                        headers={"WWW-Authenticate": "Bearer"},
                    ) from exc

            # A closed org's people are signed out, and that includes tokens an
            # owner minted (FLOTTA-224): a signature can't be revoked, so it is
            # refused here. Billing's and the operator's carry no org claim.
            if token.org is not None and token.org != DEFAULT_ORG and _org_closed(token.org):
                raise HTTPException(
                    status_code=401,
                    detail=f"org {token.org!r} is closed",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            if is_embed_host(token):
                # The embed host's token (FLOTTA-288) is for the embed service's
                # public routes and no route here, `/api/me` included: it is
                # held alone, so it would only ever pass a route needing no scope.
                raise HTTPException(
                    status_code=403,
                    detail="an embed:ticket token is for the embed service, not the fleet API",
                )

            missing = [s for s in scopes if not token.allows(s)]
            if any_of and len(missing) < len(scopes):
                missing = []
            if missing:
                # 403, not 401: the token is valid and re-authenticating with
                # it will not help. Name the scope so the fix is obvious.
                raise HTTPException(
                    status_code=403,
                    detail=f"token for {token.subject!r} lacks scope(s): {', '.join(missing)}",
                )
            return token

        return dependency

    def _org_closed(org_id: str) -> bool:
        """Whether `org_id` is closed (FLOTTA-224). A store that can't answer is
        not a reason to refuse: the routes still check tenancy as before."""
        try:
            store = store_factory()
        except Exception:  # noqa: BLE001 - a store that can't open refuses nothing
            return False
        try:
            org = store.get_org(org_id)
            return org is not None and org.status == "closed"
        except Exception:  # noqa: BLE001 - a read that failed refuses nothing
            return False
        finally:
            with contextlib.suppress(Exception):
                store.close()

    def _session_token(secret: str, request: Request) -> Token:
        """The token a live session's membership would mint, or 401.

        Asked on every request rather than fixed at sign-in, so ending the
        session, disabling the account or removing the membership takes effect
        on the next request, not when a month-long session would have expired.

        **A read-only session changes nothing** (M12.9, the operator's "view
        as owner"). Every request made with one that is not a read is refused
        here, before any route runs, whatever the route and whatever its
        scope; `control/test_view_as.py` sends one to every route there is.
        It is honoured only while its holder is still the operator, since it
        is no membership of the org it looks at.
        """
        refused = HTTPException(
            status_code=401,
            detail="no such session, or it has ended; sign in again",
            headers={"WWW-Authenticate": "Session"},
        )
        store = store_factory()
        try:
            session = store.session(secret)
            if session is None:
                raise refused
            user = store.get_user(session.user_id)
            if session.read_only:
                looking = store.is_operator(session.user_id) and store.get_org(session.org)
                membership = None
            else:
                membership = store.membership(session.user_id, session.org)
        finally:
            store.close()
        if user is None or user.disabled_at is not None:
            raise refused
        if session.read_only:
            if not looking:
                raise refused
            if request.method not in _LOOKING and (request.method, request.url.path) != (
                _ENDS_ITSELF
            ):
                raise HTTPException(
                    status_code=403,
                    detail=f"you are viewing {session.org!r} as its owner, which is read-only",
                )
            owner = person_token(
                user_id=user.id,
                org=session.org,
                role="owner",
                client=None,
                issued_at=int(datetime.fromisoformat(session.created_at).timestamp()),
                expires_at=int(datetime.fromisoformat(session.expires_at).timestamp()),
            )
            return dataclasses.replace(owner, scopes=VIEW_AS_SCOPES)
        if membership is None:
            raise refused
        try:
            return person_token(
                user_id=user.id,
                org=session.org,
                role=membership.role,
                client=membership.client,
                issued_at=int(datetime.fromisoformat(session.created_at).timestamp()),
                expires_at=int(datetime.fromisoformat(session.expires_at).timestamp()),
            )
        except AuthError as exc:  # a role this build no longer knows
            raise refused from exc

    def _api_key_token(secret: str) -> Token:
        """The token a live API key is, or 401.

        Looked up on every request, so a revoked key, or one whose agent was
        destroyed, is refused on its next one. The tenancy is the box's, read
        now, not what the key was made with.
        """
        store = store_factory()
        try:
            found = store.api_key(secret)
            box = store.get_box(found.box_id) if found is not None else None
        finally:
            store.close()
        if found is None or box is None:
            raise HTTPException(
                status_code=401,
                detail="no such API key, or it has been revoked",
                headers={"WWW-Authenticate": "Bearer"},
            )
        now = int(time.time())
        return key_token(
            key_id=found.id,
            org=box.org,
            client=box.client,
            box_id=box.id,
            issued_at=int(datetime.fromisoformat(found.created_at).timestamp()),
            # The stand-in token's, for this one request: a key does not
            # expire, and revoking it is what stops it (`docs/API_KEYS.md`).
            expires_at=now + 60,
        )

    def _session_of(authorization: str | None) -> Any:
        """The session a request was made with, or 403 if it was not a session.

        For the routes about one's own sessions. A token is not signed out and
        has no sessions to list: it ends when it expires or the key rotates.
        """
        scheme, _, credential = (authorization or "").partition(" ")
        store = store_factory()
        try:
            session = store.session(credential.strip()) if scheme.lower() == "session" else None
        finally:
            store.close()
        if session is None:
            raise HTTPException(
                status_code=403,
                detail="only a signed-in person has sessions; this request carries a token",
            )
        return session

    # Hoisted rather than called inline in each route's default: a call in an
    # argument default is evaluated once at import, which is fine for Depends
    # but is a real footgun in general — so the linter flags it, and naming the
    # three dependencies is clearer than suppressing it five times.
    needs_read = Depends(require(SCOPE_FLEET_READ))
    needs_write = Depends(require(SCOPE_FLEET_WRITE))
    needs_destroy = Depends(require(SCOPE_BOX_DESTROY))
    needs_git = Depends(require(SCOPE_GIT_CREDENTIAL))
    needs_peer = Depends(require(SCOPE_BOX_PEER))
    needs_admin = Depends(require(SCOPE_ORG_ADMIN))
    #: An org's limits (FLOTTA-183): read by its own people, the operator or
    #: the hosted product's billing (`org:govern`); set by the last two.
    #: What the org's own people read, and the hosted product's billing too:
    #: an org's limits (FLOTTA-183) and its usage totals (FLOTTA-188). One rule,
    #: so the two never drift apart. Each route still checks whose org it is.
    needs_read_or_govern = Depends(require(SCOPE_FLEET_READ, SCOPE_ORG_GOVERN, any_of=True))
    needs_limits_write = Depends(require(SCOPE_ORG_ADMIN, SCOPE_ORG_GOVERN, any_of=True))
    #: A client's report: the agency's people, or the hosted product's report
    #: schedule (`report:send`, M16.8), for these routes and no others.
    needs_report_read = Depends(require(SCOPE_FLEET_READ, SCOPE_REPORT_SEND, any_of=True))
    needs_report_write = Depends(require(SCOPE_FLEET_WRITE, SCOPE_REPORT_SEND, any_of=True))
    needs_report_notice = Depends(require(SCOPE_ORG_ADMIN, SCOPE_REPORT_SEND, any_of=True))
    #: The agency's people, or a client's people (one who talks to agents, or
    #: a viewer, D29): who may answer a run's approval, before the rules of
    #: `answer_run_approval`.
    needs_answer = Depends(
        require(SCOPE_FLEET_WRITE, SCOPE_BOX_CHAT, SCOPE_PORTAL_READ, any_of=True)
    )
    needs_chat = Depends(require(SCOPE_BOX_CHAT))
    # Any valid credential at all: for the routes about the caller themselves.
    needs_anyone = Depends(require())
    # The door's `fleet:route`, or a person's `box:chat` — see `_routable_box`.
    needs_route = Depends(require(SCOPE_FLEET_ROUTE, SCOPE_BOX_CHAT, any_of=True))
    needs_fleet_route = Depends(require(SCOPE_FLEET_ROUTE))
    needs_route_or_write = Depends(require(SCOPE_FLEET_ROUTE, SCOPE_FLEET_WRITE, any_of=True))
    # The agency, or an API key (M14.5): the run routes a key may use, and
    # only those. A key's token is confined to its box (`key_token`).
    needs_run_write = Depends(require(SCOPE_FLEET_WRITE, SCOPE_RUN_CREATE, any_of=True))
    needs_run_read = Depends(require(SCOPE_FLEET_READ, SCOPE_RUN_CREATE, any_of=True))
    # Called, not a dependency: only a request naming its caller needs it.
    check_relay = require(SCOPE_AUTH_RELAY)

    # -- whose box: the tenant scope (M11.6a) ------------------------------
    #
    # Every route that names a box finds it through `_scoped_box`, and the
    # list through `_scoped_boxes`; `control/test_route_scope.py` reads this
    # file and fails a route that does not. A token reaches what `admits_tenant`
    # allows — its own org, or its own client — and **no token at all means no
    # signing key**, the loopback development path, where the caller is the
    # operator over the whole store, exactly as the CLI is.

    def _is_operator(token: Token | None) -> bool:
        """The default org's, unconfined: the person who runs the fleet.

        Not a box: a box's token is the default org's too, and lives on a
        machine whose agent has root.
        """
        if token is None:
            return True
        if is_governor(token) or is_report_sender(token) or is_embed_host(token):
            # The hosted product's billing credential is the default org's and
            # unconfined, so it looks like the operator's. It is not one: it
            # may read and set orgs' limits (FLOTTA-183) and suspend and resume
            # them (FLOTTA-184), and nothing else. Nor is its report schedule
            # (`report:send`, M16.8): it sends reports, and nothing else.
            return False
        return (
            (token.org or DEFAULT_ORG) == DEFAULT_ORG
            and token.client is None
            and subject_box(token.subject) is None
        )

    def _require_operator(token: Token | None, action: str) -> None:
        """403 unless the operator: for the routes that act on the whole fleet.

        403, not the 404 a box answers with: the route plainly exists for
        everyone, and what is refused is the act, not knowledge of a box.
        """
        if not _is_operator(token):
            raise HTTPException(
                status_code=403, detail=f"only the fleet's operator (the default org) may {action}"
            )

    def _require_owner(token: Token | None, action: str) -> None:
        """403 unless an org's owner (`org:admin`) or the operator.

        For what changes what an agency pays rather than what its agents do — a
        machine's size (FLOTTA-157). A member may restart, rename and re-model
        an agent, and the bill is still the owner's to choose. The route's own
        dependency asks for `fleet:write` as well, so the operator viewing an
        agency as its owner, which holds `org:admin` and no write, is refused
        there before this.
        """
        if token is None or _is_operator(token) or token.allows(SCOPE_ORG_ADMIN):
            return
        raise HTTPException(status_code=403, detail=f"only the org's owner may {action}")

    def _checked_memory(raw: Any) -> int:
        """A body's `memory_mb`, on the fleet's allowlist, or 422 saying which are."""
        from flotta.backend import check_memory_mb

        try:
            return check_memory_mb(raw)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    def _checked_screen(raw: Any) -> bool:
        """A body's `screen`: true or false, or 422."""
        if not isinstance(raw, bool):
            raise HTTPException(status_code=422, detail="screen must be true or false")
        return raw

    def _scoped_box(store: Any, token: Token | None, ref: str) -> Any:
        """A box by id or name that `token` may act on, or 404.

        Another org's box is the same 404 as no box: "exists, but not yours"
        would make every route a directory of other people's agents.
        """
        box = store.get_box(ref) or store.get_box_by_name(ref)
        if box is None or (
            token is not None
            and (
                admits_tenant(token, org=box.org, client=box.client) is not None
                # A run's token names its own box (`runner.run_token`).
                or (token.box is not None and token.box != box.id)
            )
        ):
            raise HTTPException(status_code=404, detail=f"no box {ref!r}")
        return box

    def _operated_box(store: Any, token: Token | None, ref: str) -> Any:
        """`_scoped_box`, except that the operator reaches any org's box (FLOTTA-86).

        For the console's own acts on one agent: its machine, its timeline, an
        upgrade and its repository grants, done with the operator's session.
        View-as is no way round a 404 there, because it is read-only by design.
        Anyone else gets exactly `_scoped_box`, the same 404 for another org's
        box, and a box's own token is never the operator (`_is_operator`).
        """
        if token is not None and _is_operator(token):
            box = store.get_box(ref) or store.get_box_by_name(ref)
            if box is None:
                raise HTTPException(status_code=404, detail=f"no box {ref!r}")
            return box
        return _scoped_box(store, token, ref)

    def _scoped_boxes(store: Any, token: Token | None) -> list[Any]:
        """The boxes `token` may see: its org's, or its client's."""
        if token is None:
            return store.list_boxes()
        return store.list_boxes_in(token.org or DEFAULT_ORG, token.client)

    def _routable_box(store: Any, token: Token | None, ref: str) -> Any:
        """`_scoped_box`, except for the front door, which finds any org's box.

        The door resolves a hostname *before* it knows whose box it names, and
        then checks the caller's token against the answer itself. So its own
        token holds `fleet:route` and is the operator's; a tenant's token
        carrying the scope gains nothing, which is the point of requiring both.
        """
        if token is not None and token.allows(SCOPE_FLEET_ROUTE) and _is_operator(token):
            box = store.get_box(ref) or store.get_box_by_name(ref)
            if box is None:
                raise HTTPException(status_code=404, detail=f"no box {ref!r}")
            return box
        return _scoped_box(store, token, ref)

    def _refuse_screen_held(
        store: Any, box: Any, token: Token | None, *, force: bool, verb: str
    ) -> Callable[[], None]:
        """409 if a person holds this awake agent's screen (FLOTTA-211), unless forced.

        Before anything is begun or written, so a refusal leaves nothing behind.

        `force` is the operator's, or the agent's own org owner's: a member's is
        a 403. An owner may because the agent can write Hermes's `lease.json`
        itself, and a lease it holds would otherwise refuse its own agency every
        verb until the cap. Returns what the route calls once the verb has gone
        ahead (answered, or handed to its thread): only then is the force
        recorded, as `screen_hold_forced`, which ends the hold
        (`provision.screen_hold`). Unforced, or with nothing held, it does nothing.
        """
        from flotta.provision import (
            SCREEN_HOLD_FORCED_EVENT,
            ScreenHeld,
            held_screen,
            refuse_while_screen_held,
        )

        if not force:
            try:
                refuse_while_screen_held(store, box, verb=verb)
            except ScreenHeld as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return lambda: None
        if not (_is_operator(token) or (token is not None and token.allows(SCOPE_ORG_ADMIN))):
            raise HTTPException(
                status_code=403,
                detail="only the org's owner or the fleet's operator may force this past a "
                "person on its screen",
            )
        hold = held_screen(store, box)
        if hold is None:
            return lambda: None
        payload = {**hold.details(), "verb": verb, "forced_by": token.subject if token else None}
        recorded: list[bool] = []

        def went_ahead() -> None:
            if recorded:
                return
            recorded.append(True)
            # Its own store: a backgrounded route has closed its own by now.
            inner = store_factory()
            try:
                inner.add_event("box", box.id, SCREEN_HOLD_FORCED_EVENT, payload)
            finally:
                inner.close()

        return went_ahead

    def _occupant(store: Any, token: Token | None, endpoint: str) -> str | None:
        """Why a machine is taken, as far as `token` may be told; `None` if free.

        Fleet-wide on purpose: occupancy is a fact about the substrate, and a
        machine held by another org is still held. Only the *name* is scoped.
        Unreachable across orgs in practice — a box's Fly app is named after
        its whole address — but this is the place a misconfiguration would show.
        """
        for existing in store.list_boxes():
            if existing.endpoint == endpoint and not is_terminal("box", existing.status):
                if (
                    token is None
                    or admits_tenant(token, org=existing.org, client=existing.client) is None
                ):
                    return f"box {existing.id} ({existing.name}) already occupies {endpoint}"
                return f"another box already occupies {endpoint}"
        return None

    #: Delegations in flight, so a chain can be recognised as one. Per app
    #: rather than per module: two tests building two apps must not share a
    #: hop counter, and neither must two fleets in one process.
    chains = Chains()

    def _github_fetch(method: str, url: str, **kwargs: Any) -> tuple[int, Any]:
        if github_fetch is not None:
            return github_fetch(method, url, **kwargs)
        from flotta.github_app import _httpx_fetch

        return _httpx_fetch(method, url, **kwargs)

    def _sweep_token(store: Any, box: Any, repo: str) -> str:
        """A repository token for the pull-request sweep, refused as the box would be."""
        from flotta.repo_tokens import repo_token

        return repo_token(
            store,
            box,
            repo,
            github_app=_github_app_or_none(),
            fleet_token=(os.environ.get(GITHUB_TOKEN_ENV) or "").strip(),
        )[0]

    @asynccontextmanager
    async def lifespan(app: Any):
        task: asyncio.Task | None = None
        alerts: asyncio.Task | None = None
        notices: asyncio.Task | None = None
        handoff_notices: asyncio.Task | None = None
        notify_task: asyncio.Task | None = None
        runs: asyncio.Task | None = None
        pulls_task: asyncio.Task | None = None
        asks_task: asyncio.Task | None = None
        knowledge_task: asyncio.Task | None = None
        if warm_release_cache is not None:
            # On its own thread: startup does not wait for it, and a lookup
            # that fails costs the first panel a wait, which is what it cost
            # before.
            with contextlib.suppress(Exception):
                warm_release_cache()
        if run_loop:
            # What the last process was doing on its threads died with it
            # (FLOTTA-320): say so, rather than leave an update "under way".
            with contextlib.suppress(Exception):
                from flotta.releases import fleet_hermes_ref, interrupt

                opened = store_factory()
                try:
                    interrupt(opened)
                    fleet_hermes_ref(opened)
                finally:
                    opened.close()
            # `loop_runner` makes the *interesting* failure testable: a loop
            # that is configured and supposed to be running, but is not
            # sweeping. That is what a slept platform looks like from inside
            # the process, and it is the case `/health` exists to catch — a
            # real loop cannot test it, because a real loop sweeps.
            runner = loop_runner or run_reconcile_loop
            task = asyncio.create_task(runner(state, store_factory=store_factory))
            # Its own task, so that a webhook can never hold up a sweep.
            alerts = asyncio.create_task(
                run_alert_loop(
                    store_factory,
                    mailer=deliver_link,
                    app_url=link_base,
                    signing_key=key,
                    allow_local=local_webhooks,
                )
            )
            # Approvals waiting past a minute, emailed to whoever can answer (FLOTTA-167).
            notices = asyncio.create_task(
                run_approval_mail_loop(store_factory, mailer=deliver_link, app_url=link_base)
            )
            # An agent that needs a person on its screen, emailed the same way (FLOTTA-213).
            from flotta.handoffs import run_handoff_mail_loop

            handoff_notices = asyncio.create_task(
                run_handoff_mail_loop(store_factory, mailer=deliver_link, app_url=link_base)
            )
            # Pull requests and requests waiting on the agency, emailed as its
            # owners chose (FLOTTA-300).
            from flotta.notifications import run_notification_loop

            notify_task = asyncio.create_task(
                run_notification_loop(store_factory, mailer=deliver_link, app_url=link_base)
            )
            # Pull requests agents opened, read again from GitHub (FLOTTA-171/172).
            pulls_task = asyncio.create_task(
                run_pull_request_loop(store_factory, token_for=_sweep_token, fetch=_github_fetch)
            )
            # Each agency's clients' asks, grouped into topics once a day
            # (FLOTTA-283). Its own task: a model's answer never holds up a sweep.
            from flotta.topics import run_topics_loop

            asks_task = asyncio.create_task(run_topics_loop(store_factory, run=_topics_run))
            # Agents' knowledge sources, crawled and embedded one at a time
            # (FLOTTA-290). Its own task: a slow site never holds up a sweep.
            from flotta.knowledge.ingest import run_knowledge_loop

            knowledge_task = asyncio.create_task(
                run_knowledge_loop(store_factory, run=_knowledge_run)
            )
            if carry_run is not None:
                from flotta.runner import run_run_loop

                runs = asyncio.create_task(run_run_loop(store_factory, carry_run))
            else:
                _log.warning("no signing key: runs wait in pending, since none can be delivered")
        try:
            yield
        finally:
            if "client" in next_steps_state:
                await next_steps_state["client"].aclose()
            if "client" in architect_state:
                # The Architect's calls (FLOTTA-250): what is still being written, then the client.
                await architect_state["client"].aclose()
                await architect_state["ledger"].drain()
                architect_state["ledger"].close()
            if runs is not None:
                runs.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await runs
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if alerts is not None:
                alerts.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await alerts
            if notices is not None:
                notices.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await notices
            if handoff_notices is not None:
                handoff_notices.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await handoff_notices
            if notify_task is not None:
                notify_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await notify_task
            if pulls_task is not None:
                pulls_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pulls_task
            if asks_task is not None:
                asks_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await asks_task
            if "client" in topics_state:
                await topics_state["client"].aclose()
            if knowledge_task is not None:
                knowledge_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await knowledge_task
            if "embedder" in knowledge_state:
                await knowledge_state.pop("embedder").aclose()

    app = FastAPI(title="Flotta control plane", lifespan=lifespan)
    app.state.loop_state = state
    app.state.founding_spots = SpotsCache()
    app.add_middleware(FoundingCors)
    if preview_base is not None:
        # Outermost: a request under the preview's name never reaches a route.
        app.add_middleware(
            previews.PreviewHost,
            origin=preview_base,
            app_url=link_base,
            store_factory=store_factory,
            storage=artifact_store,
            signing_key=key,
        )

    @app.exception_handler(LimitReachedError)
    def _limit_reached(_request: Request, exc: LimitReachedError) -> Any:
        """402 wherever an org's limit refuses a create (FLOTTA-183).

        One handler rather than a catch in every route, because the store is
        where the limit is held and any route that reaches it must answer the
        same way: a route added later that creates a client, a seat or an
        agent cannot forget to. 402, like a budget's refusal: what is asked for
        is more than the org's plan has, and raising the limit is the fix.
        """
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=402,
            content={"detail": str(exc), "limit": {"kind": exc.kind, "limit": exc.limit}},
        )

    @app.exception_handler(CustomImagesOffError)
    def _custom_images_off(_request: Request, exc: CustomImagesOffError) -> Any:
        """403 wherever an org without the operator's switch asks for its own image (M17.1)."""
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=403, content={"detail": str(exc), "code": "custom_images_off"}
        )

    @app.exception_handler(InvalidImageError)
    def _invalid_image(_request: Request, exc: InvalidImageError) -> Any:
        """422 for an image reference that could not be pulled, or carries a credential."""
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=422, content={"detail": str(exc)})

    from flotta.provision import CustomRuntimeRefused
    from flotta.provision import refuse_custom as _refuse_custom

    @app.exception_handler(CustomRuntimeRefused)
    def _custom_refused(_request: Request, exc: CustomRuntimeRefused) -> Any:
        """409 wherever a custom agent is asked for what only Hermes has (M17.1).

        One handler, because the refusal is raised in `provision` (`hermes_only`),
        where every route meets it; a route that catches `ProvisionError` itself
        answers 409 for it already.
        """
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=409, content={"detail": str(exc), "code": "custom_runtime"})

    @app.exception_handler(OrgNotActiveError)
    def _org_not_active(_request: Request, exc: OrgNotActiveError) -> Any:
        """403 wherever an org that is not active is refused a create.

        The routes that met it before (agents, invites) caught it themselves.
        A suspended org is refused in more places (FLOTTA-184: clients, people,
        an invite's redeem), and the store is where it is held, so one handler
        answers for every route that reaches it, as for an org's limits.
        """
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.get("/health")
    def health() -> Any:
        """Liveness, and whether the reconcile loop is actually sweeping.

        Returns 503 when the loop has gone stale. "The process is up" is not
        the interesting question — a slept loop looks exactly like a healthy
        one from the outside, right up until a task strands. This is the
        difference between finding that out from a health check and finding it
        out at 138 hours.
        """
        from fastapi.responses import JSONResponse

        loop = state.snapshot()
        # Stale *or* failing. A loop that runs on schedule and errors every
        # time keeps `last_sweep_at` fresh, so staleness alone would call it
        # healthy — which it did, on the first live run, while every sweep was
        # failing on a threading bug.
        healthy = not (loop["stale"] or loop["failing"]) if run_loop else True
        return JSONResponse(
            {
                "status": "ok" if healthy else "degraded",
                "build": _build(),
                # The Hermes every agent was last updated to (FLOTTA-320): the
                # deploy builds its image at this, so a new agent starts there.
                "fleet_hermes_ref": _known_fleet_ref(),
                "reconcile_loop": loop,
            },
            status_code=200 if healthy else 503,
        )

    def _read_founding_spots() -> dict[str, int]:
        """The public count, from the same query the cap uses.

        The open and the count each wait at most a couple of seconds. On the
        control plane's factory that open stays off the idle pool, so the
        limit does not follow the connection to another route.
        """
        from flotta.founding import FOUNDING_SPOTS_DB_TIMEOUT_S, spots

        token = _public_read_timeout.set(FOUNDING_SPOTS_DB_TIMEOUT_S)
        store = None
        try:
            store = store_factory()
            store.bound_public_read(FOUNDING_SPOTS_DB_TIMEOUT_S)
            return spots(store.founding_taken())
        finally:
            _public_read_timeout.reset(token)
            if store is not None:
                try:
                    store.close()
                except Exception:
                    _log.warning("could not close the public founding read", exc_info=True)

    @app.get("/public/founding")
    def public_founding(request: Request) -> Any:
        """How many Founding Studio places are left.

        No credential. The body is taken, remaining and total, and nothing
        else. taken is how many founding orgs are approved, the same count
        the cap enforces. remaining is never negative. A browser on the
        marketing site may read this with GET. The answer is reused for a
        few seconds, and the sign-up still counts under its own lock. When
        the database does not answer, the body is `{"detail": "unavailable"}`
        and the status is 503. A failure is not kept in place of the count.
        """
        from fastapi.responses import JSONResponse

        from flotta.founding import FOUNDING_SPOTS_CACHE_S

        headers = {"Cache-Control": f"public, max-age={FOUNDING_SPOTS_CACHE_S}"}
        try:
            body = request.app.state.founding_spots.get(_read_founding_spots)
        except Exception:
            _log.warning("public founding count could not be read", exc_info=True)
            return JSONResponse({"detail": "unavailable"}, status_code=503, headers=headers)
        return JSONResponse(body, headers=headers)

    # -- orgs and clients (M11.7) ------------------------------------------
    #
    # The operator creates an org and hands its owner one token; the owner adds
    # the org's clients and mints its people's tokens from then on. Another
    # org is the 404 of no org, as another org's box is the 404 of no box.

    def _admin_of(token: Token | None, org_id: str) -> None:
        """404 unless `token` may administer `org_id`: the operator, or the org's own.

        The scope (`org:admin`) is checked by the route's dependency; this is
        the *which org* half. A client-confined token cannot hold the scope —
        `mint` refuses it — so the org's own is always org-wide here.
        """
        if _is_operator(token):
            return
        assert token is not None
        if (token.org or DEFAULT_ORG) != org_id or subject_box(token.subject) is not None:
            raise HTTPException(status_code=404, detail=f"no org {org_id!r}")

    def _org_or_404(store: Any, org_id: str) -> Any:
        org = store.get_org(org_id)
        if org is None:
            raise HTTPException(status_code=404, detail=f"no org {org_id!r}")
        return org

    @app.get("/api/orgs")
    def list_orgs(status: str | None = None, token: Token | None = needs_read) -> Any:
        """Every org, for the operator; for anyone else, their own.

        `?status=pending` is the operator's queue of sign-ups to decide.
        """
        store = store_factory()
        try:
            if _is_operator(token):
                orgs = store.list_orgs(status=status)
            else:
                assert token is not None
                own = store.get_org(token.org or DEFAULT_ORG)
                orgs = [own] if own is not None else []
            return {"orgs": [_org_view(store, o) for o in orgs]}
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}")
    def get_org(org_id: str, token: Token | None = needs_read) -> Any:
        """One org, as the list shows it, plus whether Founding Studio has a place.

        `founding_available` is the fleet's, not this org's: true while fewer
        than five founding orgs are approved (`active`, or later suspended or
        closed). A pending or declined founding org does not take a place. The
        hosted product reads it before opening a founding Checkout, and does
        not when it is false. Another org is the 404 of no org.
        """
        if not _is_operator(token):
            assert token is not None
            if (token.org or DEFAULT_ORG) != org_id:
                raise HTTPException(status_code=404, detail=f"no org {org_id!r}")
        store = store_factory()
        try:
            org = _org_or_404(store, org_id)
            return {**_org_view(store, org), "founding_available": store.founding_available()}
        finally:
            store.close()

    def _org_view(store: Any, org: Any) -> dict[str, Any]:
        """An org as the API shows it: its row, and when a closed one is deleted."""
        from dataclasses import asdict

        from flotta.provision import purge_after

        return {**asdict(org), "purge_after": purge_after(store, org)}

    @app.post("/api/orgs", status_code=201)
    def create_org(body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Add an agency: `{"id": "agency-x", "name": "Agency X"}`. The operator's alone.

        The id is part of every address in the org and never changes, so it is
        refused here, before anything exists, if it could not be one.
        """
        _require_operator(token, "create an org")
        from dataclasses import asdict

        from flotta.store import DuplicateTenantError, InvalidTenantError

        store = store_factory()
        try:
            org = store.create_org(str(body.get("id") or ""), str(body.get("name") or ""))
        except InvalidTenantError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except DuplicateTenantError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        return {"org": asdict(org)}

    # -- limits (FLOTTA-183, M15.1) -------------------------------------------
    #
    # How many clients, seats and agents an org may have. Held in the store, so
    # every path that creates one meets it; set here by the operator, or by the
    # hosted product's billing from the org's plan with an `org:govern` token,
    # which can do this and nothing else (`control/test_govern.py`).

    def _limits_view(store: Any, org: Any) -> dict[str, Any]:
        from flotta.embed.config import effective_caps, stored_caps

        counts = store.org_counts(org.id)
        limits = {kind: org.limit(kind) for kind in LIMIT_KINDS}
        return {
            "org": org.id,
            "limits": limits,
            "counts": counts,
            # What its plan caps for its embeds (FLOTTA-288): as set, and as
            # its embeds run, with the defaults filled in.
            "embed_caps": stored_caps(org.embed_caps),
            "embed_caps_effective": effective_caps(org.embed_caps),
            # Over, not at: a limit lowered below what the org already holds.
            # Nothing is taken away; the next one is refused.
            "over": {
                kind: limits[kind] is not None and counts[kind] > limits[kind]
                for kind in LIMIT_KINDS
            },
        }

    @app.get("/api/orgs/{org_id}/limits")
    def get_org_limits(org_id: str, token: Token | None = needs_read_or_govern) -> Any:
        """An org's limits and what it holds of each: `{limits, counts, over}`.

        For the org's own people (not a client's: a client sees its agents,
        not its agency's plan), the operator, and `org:govern`. Anyone else's
        org is the 404 every tenant route gives.
        """
        if not (_is_operator(token) or (token is not None and is_governor(token))):
            assert token is not None
            if token.client is not None or (token.org or DEFAULT_ORG) != org_id:
                raise HTTPException(status_code=404, detail=f"no org with id {org_id!r}")
        store = store_factory()
        try:
            return _limits_view(store, _org_or_404(store, org_id))
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/limits")
    def put_org_limits(
        org_id: str, body: dict[str, Any], token: Token | None = needs_limits_write
    ) -> Any:
        """Set an org's limits: `{"clients": 5, "seats": 1, "agents": null}`.

        A limit left out is kept and `null` is none. Below what the org holds is
        allowed: it refuses the next one and removes nothing. The operator's,
        or the hosted product's billing (`org:govern`); not an org's own owner,
        whose limits are its plan's.
        """
        if not (_is_operator(token) or (token is not None and is_governor(token))):
            raise HTTPException(
                status_code=403,
                detail="only the fleet's operator, or its billing, may set an org's limits",
            )
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            try:
                org = store.set_org_limits(org_id, dict(body))
            except InvalidTenantError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            _log.info(
                "limits of %s set by %s: %s",
                org_id,
                token.subject if token is not None else "the operator",
                {kind: org.limit(kind) for kind in LIMIT_KINDS},
            )
            return _limits_view(store, org)
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/embed-caps")
    def put_org_embed_caps(
        org_id: str, body: dict[str, Any], token: Token | None = needs_limits_write
    ) -> Any:
        """Set what an org's plan caps for its embeds (FLOTTA-288):
        `{"daily_turns": 300, "badge_locked": true, "kb_chunks": null}`.

        A cap left out is kept and `null` takes the default. Who may: as for
        its limits, the operator or the hosted product's billing. Answers the
        limits view, which carries the caps.
        """
        from flotta.embed.config import InvalidEmbed, checked_caps, stored_caps

        if not (_is_operator(token) or (token is not None and is_governor(token))):
            raise HTTPException(
                status_code=403,
                detail="only the fleet's operator, or its billing, may set an org's embed caps",
            )
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            try:
                org = store.set_org_embed_caps(org_id, checked_caps(dict(body)))
            except InvalidEmbed as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            _log.info(
                "embed caps of %s set by %s: %s",
                org_id,
                token.subject if token is not None else "the operator",
                stored_caps(org.embed_caps),
            )
            return _limits_view(store, org)
        finally:
            store.close()

    # -- spend ceilings (FLOTTA-241) --------------------------------------------
    #
    # What an org may owe in model spend on the fleet's keys between invoices.
    # An org-wide budget that pauses, made from the org row (`flotta.budgets`),
    # so the gateway refuses and the sweep pauses as for any budget. Decided by
    # the operator or billing, never by the org's own owner, like its limits.

    def _ceiling_view(store: Any, org: Any) -> dict[str, Any]:
        from flotta.budgets import billing_window, eur_text, standing
        from flotta.store import ceiling_budget

        now = datetime.now(UTC)
        since, resets = billing_window(org, now)
        view: dict[str, Any] = {
            "org": org.id,
            "limit_eur": None,
            "decided": org.spend_ceiling_set_at is not None,
            "since": since.isoformat(),
            "resets_at": resets.isoformat(),
            "billing_period_from": org.billing_period_from,
            "spent_eur": eur_text(store.spend(org=org.id, since=since, key_scope="fleet").eur_nano),
            "reached": False,
            "soft_reached": False,
        }
        ceiling = ceiling_budget(org)
        if ceiling is not None:
            found = standing(store, ceiling, now)
            view.update(
                limit_eur=eur_text(ceiling.limit_eur_nano),
                spent_eur=eur_text(found.spent_nano),
                reached=found.reached,
                soft_reached=found.soft_reached,
            )
        return view

    def _ceiling_writer(token: Token | None) -> str:
        if not (_is_operator(token) or (token is not None and is_governor(token))):
            raise HTTPException(
                status_code=403,
                detail="only the fleet's operator, or its billing, may set an org's spend ceiling",
            )
        return token.subject if token is not None else "operator"

    @app.get("/api/orgs/{org_id}/spend-ceiling")
    def get_spend_ceiling(org_id: str, token: Token | None = needs_read_or_govern) -> Any:
        """The org's spend ceiling and this billing period's spend against it.

        `{limit_eur, decided, spent_eur, since, resets_at, reached, soft_reached}`;
        `limit_eur` is `null` for none. For the org's own people (not a
        client's), the operator and `org:govern`, as its limits are.
        """
        if not (_is_operator(token) or (token is not None and is_governor(token))):
            assert token is not None
            if token.client is not None or (token.org or DEFAULT_ORG) != org_id:
                raise HTTPException(status_code=404, detail=f"no org with id {org_id!r}")
        store = store_factory()
        try:
            return _ceiling_view(store, _org_or_404(store, org_id))
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/spend-ceiling")
    def put_spend_ceiling(
        org_id: str, body: dict[str, Any], token: Token | None = needs_limits_write
    ) -> Any:
        """Decide the org's ceiling: `{"limit_eur": "750"}`, or `{"limit_eur": null}` for none.

        Raising or removing it lets the next model call through, since the
        gateway checks on every call; the sweep releases paused agents.
        """
        from flotta.budgets import parse_limit
        from flotta.store import InvalidBudgetError

        by = _ceiling_writer(token)
        if "limit_eur" not in (body or {}):
            raise HTTPException(status_code=422, detail="limit_eur is an amount in euros, or null")
        raw = body["limit_eur"]
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            try:
                nano = None if raw is None else parse_limit(raw)
                org = store.set_spend_ceiling(org_id, nano, by=by)
            except InvalidBudgetError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            _log.info("the spend ceiling of %s was set to %s by %s", org_id, raw, by)
            return _ceiling_view(store, org)
        finally:
            store.close()

    @app.post("/api/orgs/{org_id}/spend-ceiling/default")
    def default_spend_ceiling(org_id: str, token: Token | None = needs_limits_write) -> Any:
        """Give the org the fleet's default ceiling, if nobody has decided one.

        Billing's, on every event for a paying self-serve org: `{"set": true}`
        the first time, `false` after, whatever the ceiling was decided to be.
        """
        from flotta.settings import spend_ceiling_eur_nano

        by = _ceiling_writer(token)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            done = store.default_spend_ceiling(org_id, spend_ceiling_eur_nano(store), by=by)
            if done:
                _log.info("%s was given the default spend ceiling by %s", org_id, by)
            return {"set": done, **_ceiling_view(store, _org_or_404(store, org_id))}
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/billing-period")
    def put_billing_period(
        org_id: str, body: dict[str, Any], token: Token | None = needs_limits_write
    ) -> Any:
        """When the org's current billing period began: `{"from": "2026-11-01T00:00:00Z"}`.

        Billing's, from the subscription, on every event: the ceiling's window
        starts here, so a renewal resets what the org has spent against it.
        """
        _ceiling_writer(token)
        raw = (body or {}).get("from")
        try:
            start = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            start = None
        if not isinstance(raw, str) or start is None or start.tzinfo is None:
            raise HTTPException(status_code=422, detail="from is an ISO moment with a timezone")
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            return _ceiling_view(store, store.set_billing_period(org_id, start))
        finally:
            store.close()

    @app.post("/api/orgs/{org_id}/approve")
    def approve_org(
        org_id: str,
        tasks: BackgroundTasks,
        body: dict[str, Any] | None = None,
        token: Token | None = needs_limits_write,
    ) -> Any:
        """Let a signed-up org create agents. Final.

        The operator's, or the hosted product's billing (`org:govern`) once an
        agency's first invoice is paid (FLOTTA-185). **Billing's approval always
        comes with a starting cap**: an org-wide model budget of
        `FLOTTA_STARTING_CAP_EUR` a month that pauses at the limit, until billing
        lifts it at the first renewal (`DELETE …/starting-cap`). The operator's
        comes without one unless asked, with `{"starting_cap": true}`.
        """
        from flotta.settings import starting_cap_eur_nano

        governed = token is not None and is_governor(token)
        if not (governed or _is_operator(token)):
            raise HTTPException(
                status_code=403,
                detail="only the fleet's operator, or its billing, may approve an org",
            )
        asked = (body or {}).get("starting_cap", False)
        if not isinstance(asked, bool):
            raise HTTPException(status_code=422, detail="starting_cap is true or false")
        cap: int | None = None
        if governed or asked:
            store = store_factory()
            try:
                cap = starting_cap_eur_nano(store)
            finally:
                store.close()
        by = token.subject if token is not None else "operator"
        return _decide(org_id, tasks, approve=True, starting_cap_eur_nano=cap, by=by)

    @app.delete("/api/orgs/{org_id}/starting-cap")
    def lift_starting_cap(org_id: str, token: Token | None = needs_limits_write) -> Any:
        """Lift the starting cap a self-serve approval gave an org (FLOTTA-185).

        Billing's, once a renewal invoice is paid, or the operator's; never the
        org's own, whose cap it is. Every budget the org set itself stays.
        `{"lifted": false}` when there is none, so a webhook delivered twice is
        harmless.
        """
        if not (_is_operator(token) or (token is not None and is_governor(token))):
            raise HTTPException(
                status_code=403,
                detail="only the fleet's operator, or its billing, may lift a starting cap",
            )
        by = token.subject if token is not None else "operator"
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            lifted = store.lift_starting_cap(org_id, by=by)
        finally:
            store.close()
        if lifted:
            _log.info("the starting cap of %s was lifted by %s", org_id, by)
        return {"org": org_id, "lifted": lifted}

    @app.post("/api/orgs/{org_id}/decline")
    def decline_org(
        org_id: str,
        tasks: BackgroundTasks,
        body: dict[str, Any] | None = None,
        token: Token | None = needs_admin,
    ) -> Any:
        """Refuse a signed-up org. It keeps its sign-in and creates nothing, ever.

        `{"reason": "..."}` is optional: the operator's words, sent to its owners.
        """
        _require_operator(token, "decline an org")
        reason = str((body or {}).get("reason") or "").strip()
        if len(reason) > DECLINE_REASON_MAX:
            raise HTTPException(
                status_code=422,
                detail=f"a reason has at most {DECLINE_REASON_MAX} characters",
            )
        return _decide(org_id, tasks, approve=False, reason=reason or None)

    def _decide(
        org_id: str,
        tasks: BackgroundTasks,
        *,
        approve: bool,
        reason: str | None = None,
        starting_cap_eur_nano: int | None = None,
        by: str | None = None,
    ) -> Any:
        """Decide, then tell the org's owners (FLOTTA-143).

        The decision is final once written, and the messages go after the
        response, like a sign-in link's: a slow mail provider must not make an
        answer that was saved look like one that failed, whose retry is a 409.
        `told` is how many owners a message was queued for, and `null` when
        messages are printed to the log rather than emailed. The reason is kept
        on the org, so a message that never arrives is not its only copy.
        """
        from dataclasses import asdict

        store = store_factory()
        try:
            org = store.decide_org(
                org_id,
                approve=approve,
                reason=reason,
                starting_cap_eur_nano=starting_cap_eur_nano,
                by=by,
            )
            owners = _owners(store, org_id)
            cap = store.starting_cap(org_id) if approve else None
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FoundingClosedError as exc:
            # The sixth approved founding org. The raise is before the status
            # write, so the org stays pending: no trial, no starting cap, and
            # the mail below never runs.
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        told = _tell_owners(
            tasks,
            org_id,
            [
                approved_message(email, link_base, org.name, reply_to=reply_to)
                if approve
                else declined_message(email, link_base, org.name, reason, reply_to=reply_to)
                for email in owners
            ],
        )
        answer: dict[str, Any] = {"org": asdict(org), "told": told}
        if approve:
            from flotta.budgets import budget_dict

            answer["starting_cap"] = budget_dict(cap) if cap is not None else None
        return answer

    def _owners(store: Any, org_id: str) -> list[str]:
        """The addresses of an org's owners whose accounts are not disabled."""
        return [
            user.email
            for m in store.members_of(org_id)
            if m.role == "owner"
            and (user := store.get_user(m.user_id)) is not None
            and user.disabled_at is None
        ]

    def _tell_owners(tasks: BackgroundTasks, org_id: str, messages: list[Message]) -> int | None:
        """Queue each owner's message for after the response; how many, as `told`.

        `null` when messages are printed to the log rather than emailed, and 0
        when there is no way to send them.
        """
        if deliver_link is None:
            return 0
        for message in messages:
            tasks.add_task(_tell_owner, message, org_id)
        return None if deliver_link is print_mailer else len(messages)

    def _tell_owner(message: Message, org_id: str) -> None:
        """One owner's message, after the response. A failure is logged, never raised."""
        assert deliver_link is not None
        try:
            deliver_link(message)
        except Exception:  # noqa: BLE001 - the change stands; the log says who was not told
            _log.exception("could not tell %s about %s (%s)", message.to, org_id, message.kind)

    # -- suspending an org (FLOTTA-184, M15.2) --------------------------------
    #
    # How a final failed payment ends: the hosted product's billing suspends an
    # org once its payment's retries give up, and resumes it when it pays. The
    # store holds the rule; these say who may, and tell the owners.

    @app.post("/api/orgs/{org_id}/suspend")
    def suspend_org(
        org_id: str,
        tasks: BackgroundTasks,
        body: dict[str, Any] | None = None,
        token: Token | None = needs_limits_write,
    ) -> Any:
        """Suspend an active org: nothing of it runs or is created until resumed.

        `{"reason": "..."}` is optional, kept on the org and sent to its owners.
        Its running agents are put to sleep after the response. Suspending one
        already suspended answers `changed: false` and tells nobody again, so a
        billing webhook delivered twice is harmless. The operator's, or billing's.
        """
        reason = str((body or {}).get("reason") or "").strip()
        if len(reason) > DECLINE_REASON_MAX:
            raise HTTPException(
                status_code=422,
                detail=f"a reason has at most {DECLINE_REASON_MAX} characters",
            )
        return _set_suspended(org_id, tasks, token, suspend=True, reason=reason or None)

    @app.post("/api/orgs/{org_id}/resume")
    def resume_org(
        org_id: str, tasks: BackgroundTasks, token: Token | None = needs_limits_write
    ) -> Any:
        """Resume a suspended org. Wakes nothing: its agents wake when next addressed."""
        return _set_suspended(org_id, tasks, token, suspend=False)

    def _set_suspended(
        org_id: str,
        tasks: BackgroundTasks,
        token: Token | None,
        *,
        suspend: bool,
        reason: str | None = None,
    ) -> Any:
        from dataclasses import asdict

        verb = "suspend" if suspend else "resume"
        if not (_is_operator(token) or (token is not None and is_governor(token))):
            raise HTTPException(
                status_code=403,
                detail=f"only the fleet's operator, or its billing, may {verb} an org",
            )
        by = token.subject if token is not None else "operator"
        store = store_factory()
        try:
            # Billing lifts only a suspension of its own (FLOTTA-190): one the
            # operator made answers 409 to it, and nothing changes.
            as_billing = token is not None and is_governor(token)
            if suspend:
                org, changed = store.suspend_org(
                    org_id, reason=reason, by=by, as_billing=as_billing
                )
            else:
                org, changed = store.resume_org(org_id, by=by, as_billing=as_billing)
            owners = _owners(store, org_id) if changed else []
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        told: int | None = 0
        if changed:
            _log.info("%s %sed by %s%s", org_id, verb, by, f": {reason}" if reason else "")
            if suspend:
                tasks.add_task(_sleep_suspended, org_id)
            told = _tell_owners(
                tasks,
                org_id,
                [
                    suspended_message(email, link_base, org.name, reason, reply_to=reply_to)
                    if suspend
                    else resumed_message(email, link_base, org.name, reply_to=reply_to)
                    for email in owners
                ],
            )
        return {"org": asdict(org), "changed": changed, "told": told}

    @app.post("/api/orgs/{org_id}/close")
    def close_org(
        org_id: str,
        tasks: BackgroundTasks,
        body: dict[str, Any] | None = None,
        token: Token | None = needs_admin,
    ) -> Any:
        """Close an org (FLOTTA-224): `{"confirm": "<org id>"}`.

        Its people are signed out and can't sign in to it again, its links and
        triggers stop, and its agents are destroyed, machine and volume, after
        the response. Everything else is deleted `FLOTTA_CLOSED_RETENTION_DAYS`
        later by the purge sweep; until then the operator can reopen it.

        The operator's, or the org's own owner's: `org:admin` in that org with
        `fleet:write`, which the operator viewing an agency as its owner doesn't
        hold. Not billing's (`org:govern`), which cancels plans, not accounts.
        The hosted product cancels the org's subscription before calling this.
        """
        if not _is_operator(token):
            assert token is not None
            if (
                token.org != org_id
                or token.client is not None
                or not (token.allows(SCOPE_ORG_ADMIN) and token.allows(SCOPE_FLEET_WRITE))
            ):
                raise HTTPException(
                    status_code=403,
                    detail="only the org's owner, or the fleet's operator, may close it",
                )
        if str((body or {}).get("confirm") or "") != org_id:
            raise HTTPException(
                status_code=422,
                detail=f'to close it, confirm with the org\'s id: {{"confirm": "{org_id}"}}',
            )
        by = "operator" if _is_operator(token) else "owner"
        store = store_factory()
        try:
            org, changed = store.close_org(org_id, by=by)
            view = _org_view(store, org)
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        if changed:
            subject = token.subject if token is not None else "operator"
            _log.info("%s closed by its %s (%s)", org_id, by, subject)
            tasks.add_task(_destroy_closed, org_id)
        return {"org": view, "changed": changed}

    @app.put("/api/orgs/{org_id}/custom-images")
    def put_custom_images(
        org_id: str, body: dict[str, Any], token: Token | None = needs_admin
    ) -> Any:
        """Let an agency run agents from its own images, or stop: `{"on": true}` (M17.1).

        The operator's alone: the image is the agency's code, on the fleet's
        substrate beside every other agency's agents. Off creates nothing and
        destroys nothing; it refuses the next one.
        """
        _require_operator(token, "let an org run its own images")
        on = (body or {}).get("on")
        if not isinstance(on, bool):
            raise HTTPException(status_code=422, detail="on is true or false")
        store = store_factory()
        try:
            try:
                org = store.set_org_custom_images(org_id, on)
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            view = _org_view(store, org)
        finally:
            store.close()
        _log.info("custom images for %s turned %s by the operator", org_id, "on" if on else "off")
        return {"org": view}

    @app.post("/api/orgs/{org_id}/reopen")
    def reopen_org(org_id: str, token: Token | None = needs_admin) -> Any:
        """Undo a close before its data is deleted: the org is suspended by the
        operator, with its agents gone. The operator's alone."""
        _require_operator(token, "reopen an org")
        store = store_factory()
        try:
            org = store.reopen_org(org_id)
            view = _org_view(store, org)
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        _log.info("%s reopened by the operator", org_id)
        return {"org": view}

    def _destroy_closed(org_id: str) -> None:
        """After a close's response: its agents destroyed now. The reconcile loop
        does the same each sweep, for any the substrate refused."""
        from flotta.provision import close_org_agents

        store = store_factory()
        try:
            close_org_agents(store, org_id=org_id)
        except Exception:  # noqa: BLE001 - the loop tries again next sweep
            _log.exception("could not destroy %s's agents after closing it", org_id)
        finally:
            store.close()

    def _sleep_suspended(org_id: str) -> None:
        """After a suspend's response: its running agents to sleep now. The
        reconcile loop does the same each sweep, for anything this misses."""
        from flotta.provision import sleep_suspended_orgs

        store = store_factory()
        try:
            sleep_suspended_orgs(store, org_id=org_id)
        except Exception:  # noqa: BLE001 - the loop tries again next sweep
            _log.exception("could not put %s's agents to sleep after suspending it", org_id)
        finally:
            store.close()

    # -- the operator's view (M12.9) ------------------------------------------
    #
    # Everyone, every org's agents, and an agency seen as its owner sees it.
    # Each is the operator's alone, and says so first.

    @app.post("/api/orgs/{org_id}/view-as", status_code=201)
    def view_as(
        org_id: str,
        token: Token | None = needs_read,
        authorization: str | None = Header(default=None),
    ) -> Any:
        """A read-only session in `org_id`: the agency as its owner sees it.

        For the operator's own session: a person is looking, and the session
        says who. It lasts an hour, and nothing made with it changes anything
        (`_session_token`). The operator's own session is untouched.
        """
        _require_operator(token, "view an agency as its owner")
        session = _session_of(authorization)
        store = store_factory()
        try:
            try:
                secret = store.create_view_session(session.user_id, org_id)
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=f"no org {org_id!r}") from exc
            except NotOperatorError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except InvalidAccountError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            viewing = store.session(secret)
        finally:
            store.close()
        assert viewing is not None
        return {"session": secret, "expires_at": viewing.expires_at, "org": org_id}

    @app.get("/api/users")
    def list_users(token: Token | None = needs_read) -> Any:
        """Everyone with an account, and where each of them belongs."""
        _require_operator(token, "list everyone with an account")
        store = store_factory()
        try:
            people = [
                {
                    "id": user.id,
                    "email": user.email,
                    "name": user.name,
                    "created_at": user.created_at,
                    "disabled_at": user.disabled_at,
                    "memberships": [
                        {"org": m.org, "client": m.client, "role": m.role, "since": m.created_at}
                        for m in store.memberships_for(user.id)
                    ],
                }
                for user in store.list_users()
            ]
        finally:
            store.close()
        return {"users": people}

    @app.get("/api/fleet/boxes")
    def list_fleet_boxes(all_: bool = False, token: Token | None = needs_read) -> Any:
        """Every org's agents, which `GET /api/boxes` never is: that one is the caller's org's."""
        _require_operator(token, "list every org's agents")
        store = store_factory()
        try:
            boxes = store.list_boxes()
            if not all_:
                boxes = [b for b in boxes if not is_terminal("box", b.status)]
            return _box_listing(store, boxes, token)
        finally:
            store.close()

    # -- an agency's own GitHub (FLOTTA-22) ----------------------------------
    #
    # Three steps, because GitHub's redirect proves nothing by itself. `connect`
    # sends the person to GitHub's install screen. GitHub sends them back to the
    # web app, whose cookie says who they are, with an installation id anyone
    # could have typed. `authorize` sends them to GitHub again, to say who they
    # are; `claim` checks GitHub's answer, and only then stores anything. See
    # `flotta.github_app`.

    def _github_app_or_none() -> Any:
        if github_app is not None:
            return github_app
        from flotta.github_app import app_from_env

        return app_from_env(os.environ)

    def _configured_github_app() -> Any:
        """The App, or 503 naming the settings this deployment still needs."""
        app_ = _github_app_or_none()
        if app_ is None:
            from flotta.github_app import missing_settings

            raise HTTPException(
                status_code=503,
                detail="this deployment has no GitHub App; it still needs "
                + ", ".join(f"${name}" for name in missing_settings(os.environ)),
            )
        return app_

    def _repo_token(store: Any, box: Any, repo: str) -> tuple[str, str, str]:
        """`repo_tokens.repo_token` for a route: its refusal is the route's answer."""
        from flotta.repo_tokens import RepoTokenError, repo_token

        try:
            return repo_token(
                store,
                box,
                repo,
                github_app=_github_app_or_none(),
                fleet_token=(os.environ.get(GITHUB_TOKEN_ENV) or "").strip(),
            )
        except RepoTokenError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail) from exc

    def _state_key() -> str:
        """Signing a state needs the fleet's key, and an open control plane has none."""
        if not key:
            raise HTTPException(
                status_code=503, detail="connecting GitHub needs $FLOTTA_SIGNING_KEY set"
            )
        return key

    def _started_by_caller(token: Token | None, raw: Any) -> Any:
        """The state of a connection this caller started, for an org they administer.

        **The same person, not just the same org.** A state links an installation
        to a tenant, so a link one person started and another finished is how a
        GitHub admin gets tricked into giving an agency their account.
        """
        from flotta.github_app import BadState, read_state

        try:
            state = read_state(_state_key(), str(raw or ""))
        except BadState as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if token is None or token.subject != state.subject:
            raise HTTPException(
                status_code=403,
                detail="this connection was started by someone else; start again yourself",
            )
        _admin_of(token, state.org)
        return state

    def _connection(installation: Any, app_: Any) -> dict[str, Any]:
        """One connection as the agency sees it, with GitHub's word on its state."""
        from flotta.github_app import GitHubAppError, InstallationGone

        status = "unknown"
        if app_ is not None:
            try:
                suspended = app_.account(installation.installation_id).suspended
                status = "suspended" if suspended else "active"
            except InstallationGone:
                status = "removed"
            except GitHubAppError:
                pass
        where = (
            f"organizations/{installation.account}/"
            if installation.account_type == "Organization"
            else ""
        )
        return {
            "installation_id": installation.installation_id,
            "account": installation.account,
            "client": installation.client,
            "connected_at": installation.connected_at,
            # Whom this account's agents commit as (FLOTTA-105). None for an
            # account connected before migration 9: its agents commit as
            # themselves until somebody connects it again.
            "commits_as": installation.connected_login,
            "status": status,
            "manage_url": (
                f"https://github.com/{where}settings/installations/{installation.installation_id}"
            ),
        }

    @app.get("/api/orgs/{org_id}/github")
    def list_github(org_id: str, token: Token | None = needs_admin) -> Any:
        """The GitHub accounts this org has connected, and whether it can connect one."""
        _admin_of(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            installations = store.github_installations(org_id)
        finally:
            store.close()
        app_ = _github_app_or_none()
        return {
            "available": app_ is not None,
            "connections": [_connection(i, app_) for i in installations],
        }

    @app.post("/api/orgs/{org_id}/github/connect")
    def connect_github(org_id: str, body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Where to send a person to connect GitHub: `{"client": "acme"}`, or the whole org.

        Nothing is stored until `claim`.
        """
        from flotta.github_app import State, sign_state

        _admin_of(token, org_id)
        client = str(body.get("client") or "").strip() or None
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            if client is not None and store.get_client(org_id, client) is None:
                raise HTTPException(status_code=404, detail=f"no client {client!r}")
        finally:
            store.close()
        app_ = _configured_github_app()
        signing = _state_key()
        assert token is not None
        state = State(org=org_id, client=client, subject=token.subject)
        return {"url": app_.install_url(sign_state(signing, state))}

    @app.post("/api/orgs/{org_id}/github/{installation_id}/reconnect")
    def reconnect_github(
        org_id: str, installation_id: str, token: Token | None = needs_admin
    ) -> Any:
        """Where to send a person to prove, again, that they own a connected account.

        An account the App is already installed on never reaches `authorize`
        by way of `connect`: GitHub answers the install screen with the
        installation's own settings page and drops the state, and an update
        made there carries none either. So this starts at the step after it.
        The state names the installation and the scope it is held under, and
        whoever finishes it is the one GitHub then vouches for: the person
        the account's agents commit as (FLOTTA-105), for a connection from
        before that was kept, or for a new person taking it over.

        Nothing changes until `claim`, as with `connect`.
        """
        from flotta.github_app import State, sign_state

        _admin_of(token, org_id)
        store = store_factory()
        try:
            installation = store.github_installation(org_id, installation_id)
        finally:
            store.close()
        if installation is None:
            raise HTTPException(status_code=404, detail="no such GitHub connection")
        app_ = _configured_github_app()
        signing = _state_key()
        assert token is not None
        state = State(
            org=org_id,
            client=installation.client,
            subject=token.subject,
            installation=installation_id,
        )
        return {"url": app_.authorize_url(sign_state(signing, state))}

    @app.post("/api/github/authorize")
    def authorize_github(body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """GitHub came back with an installation: now ask it who this person is."""
        from dataclasses import replace

        from flotta.github_app import sign_state

        state = _started_by_caller(token, body.get("state"))
        installation = str(body.get("installation_id") or "").strip()
        if not installation.isdigit():
            raise HTTPException(status_code=422, detail="GitHub named no installation")
        app_ = _configured_github_app()
        return {
            "url": app_.authorize_url(
                sign_state(_state_key(), replace(state, installation=installation))
            )
        }

    @app.post("/api/github/claim")
    def claim_github(body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Connect the installation, if GitHub says this person owns its account."""
        from flotta.github_app import GitHubAppError, InstallationGone, NotProven
        from flotta.store import GitHubAlreadyConnectedError

        state = _started_by_caller(token, body.get("state"))
        if not state.installation:
            raise HTTPException(status_code=422, detail="this link names no installation")
        app_ = _configured_github_app()
        try:
            account = app_.proven_account(state.installation, str(body.get("code") or ""))
        except InstallationGone as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except NotProven as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except GitHubAppError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        assert token is not None
        store = store_factory()
        try:
            _org_or_404(store, state.org)
            if state.client is not None and store.get_client(state.org, state.client) is None:
                raise HTTPException(status_code=404, detail=f"no client {state.client!r}")
            held = store.connect_github(
                state.installation,
                org=state.org,
                client=state.client,
                account=account.login,
                account_type=account.type,
                connected_by=token.subject,
                connected_login=account.person.login if account.person else None,
                connected_user_id=account.person.id if account.person else None,
                connected_name=account.person.name if account.person else None,
            )
        except GitHubAlreadyConnectedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        # Somebody who just picked repositories on GitHub should see them on the
        # next open, not a minute later (FLOTTA-193).
        app_.forget_repositories(state.installation)
        _refresh_authors(held.org, held.client, "connected")
        return {"org": held.org, "client": held.client, "account": held.account}

    def _refresh_authors(org: str, client: str | None, reason: str) -> None:
        """Rename every settled box a connection could name, after it changed.

        The author is written into a machine when the box is created, so
        without this a reconnect as somebody else or a disconnect reached only
        boxes made afterwards (FLOTTA task 108). On a thread, for the reason
        repairs are: a box that is awake restarts, and the request that
        changed the connection has already been answered by the store. Each
        box's outcome is its own timeline's `commit_author` or
        `commit_author_refresh_failed`.
        """
        from flotta.provision import refresh_authors_in

        def run() -> None:
            inner = store_factory()
            try:
                refresh_authors_in(inner, org, client, reason=reason)
            except Exception as exc:  # noqa: BLE001
                _log.warning("refreshing %s's authors failed: %s: %s", org, type(exc).__name__, exc)
            finally:
                inner.close()

        if not background:
            run()
            return
        worker = threading.Thread(target=run, name=f"authors-{org}", daemon=True)
        _provisioning.add(worker)
        worker.start()

    @app.delete("/api/orgs/{org_id}/github/{installation_id}")
    def disconnect_github(
        org_id: str, installation_id: str, token: Token | None = needs_admin
    ) -> Any:
        """Remove the App from that account on GitHub, and forget it here.

        GitHub first, so a failure there leaves the connection showing rather
        than access Flotta no longer mentions. Grants stay, and mint nothing
        until the account is connected again.
        """
        from flotta.github_app import GitHubAppError

        _admin_of(token, org_id)
        store = store_factory()
        try:
            held = store.github_installation(org_id, installation_id)
            if held is None:
                raise HTTPException(status_code=404, detail="no such GitHub connection")
            app_ = _configured_github_app()
            try:
                app_.uninstall(installation_id)
            except GitHubAppError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            store.disconnect_github(org_id, installation_id)
        finally:
            store.close()
        app_.forget_repositories(installation_id)
        # The grants ended with the row; the name on its boxes ends here.
        _refresh_authors(org_id, held.client, "disconnected")
        return {"disconnected": installation_id}

    @app.get("/api/orgs/{org_id}/members")
    def list_members(org_id: str, token: Token | None = needs_admin) -> Any:
        """Who is in an org, as what: the team page."""
        _admin_of(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            members = []
            for m in store.members_of(org_id):
                user = store.get_user(m.user_id)
                assert user is not None
                members.append(
                    {
                        "user": {"id": user.id, "email": user.email, "name": user.name},
                        "role": m.role,
                        "client": m.client,
                        "since": m.created_at,
                    }
                )
        finally:
            store.close()
        return {"org": org_id, "members": members}

    @app.patch("/api/orgs/{org_id}/members/{user_id}")
    def change_member(
        org_id: str, user_id: str, body: dict[str, Any], token: Token | None = needs_admin
    ) -> Any:
        """Give someone already in an org another role: `{"role", "client"?}`.

        Both fields say what the membership becomes, so a client left out is
        "every client" rather than "as before". It takes effect on the person's
        next request, because a session re-reads its membership on every one.
        Not its last owner, as for a removal.
        """
        _admin_of(token, org_id)
        role = str(body.get("role") or "")
        client = body.get("client")
        client = str(client).strip() or None if client is not None else None
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            changed = store.change_membership(user_id, org_id, role, client_id=client)
        except InvalidAccountError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LastOwnerError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        return {
            "changed": {
                "user": changed.user_id,
                "org": org_id,
                "role": changed.role,
                "client": changed.client,
            }
        }

    @app.delete("/api/orgs/{org_id}/members/{user_id}")
    def remove_member(org_id: str, user_id: str, token: Token | None = needs_admin) -> Any:
        """Take someone out of an org. Their sessions there end with it.

        Not its last owner: an org nobody can administer is one only the
        operator can fix.
        """
        _admin_of(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            removed = store.remove_membership(user_id, org_id)
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LastOwnerError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        return {"removed": {"user": removed.user_id, "org": org_id, "role": removed.role}}

    @app.post("/api/orgs/{org_id}/invites", status_code=202)
    def invite(org_id: str, body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Email someone a link that joins `org_id`: `{"email", "role", "client"?}`.

        A pending org may invite (its team should be there when it is
        approved), a few at a time; a declined one may not. Sent before the
        answer, unlike a sign-in link: the person inviting is told if it did
        not go, rather than waiting on an email that never comes.
        """
        _admin_of(token, org_id)
        if deliver_link is None:
            raise HTTPException(
                status_code=503,
                detail="this control plane cannot send email; set $FLOTTA_RESEND_API_KEY",
            )
        try:
            email = normalize_email(str(body.get("email") or ""))
        except InvalidAccountError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        role = str(body.get("role") or "")
        client = body.get("client")
        client = str(client).strip() if client is not None else None
        store = store_factory()
        try:
            org = _org_or_404(store, org_id)
            invitee = store.get_user_by_email(email)
            if invitee is not None and store.membership(invitee.id, org_id) is not None:
                raise HTTPException(status_code=409, detail=f"{email} is already in {org_id!r}")
            org_limit = invites_per_pending_org if org.status == "pending" else invites_per_org
            if not hit_all((per_address, email), (org_limit, org_id)):
                raise HTTPException(
                    status_code=429,
                    detail="too many invites sent; wait, then send again",
                    headers={"Retry-After": str(int(LINK_LIMIT_WINDOW_S))},
                )
            try:
                secret = store.create_login_link(
                    email,
                    purpose="invite",
                    org_id=org_id,
                    client_id=client,
                    role=role,
                    ttl_s=INVITE_TTL_S,
                )
            except InvalidAccountError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except OrgNotActiveError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
        finally:
            store.close()
        _deliver_invite(
            org_id,
            email,
            secret,
            invite_message(email, sign_in_url(link_base, secret), org.name, role),
        )
        return {"invited": email, "org": org_id, "role": role, "client": client}

    def _deliver_invite(org_id: str, email: str, secret: str, message: Message) -> None:
        """Send a new invite link, then withdraw the address's older ones (FLOTTA-144).

        In that order: until the new link has gone, an older one may be the
        person's only way in. One that cannot be sent is dropped and the older
        ones stay, so a failed send changes nothing. Withdrawing the older ones
        is what makes the newest the one grant: correcting a too-broad invite
        by sending another must not leave the broad link live.
        """
        assert deliver_link is not None
        try:
            deliver_link(message)
        except Exception as exc:  # noqa: BLE001 - said to the inviter, not swallowed
            _log.exception("could not deliver an invite to %s", email)
            store = store_factory()
            try:
                store.drop_login_link(secret)
            finally:
                store.close()
            raise HTTPException(
                status_code=502, detail=f"the invite to {email} could not be sent; try again"
            ) from exc
        store = store_factory()
        try:
            store.drop_other_invites(org_id, email, keep=secret)
        finally:
            store.close()

    # -- invites not yet opened (FLOTTA-144) -----------------------------------
    #
    # Once sent, an invite was invisible: nobody could see who had been asked
    # and not joined, send a lost link again, or take back one sent to the
    # wrong address. Owners only, like sending one; nothing secret-derived
    # ever leaves (`Invite` has no hash).

    @app.get("/api/orgs/{org_id}/invites")
    def list_invites(org_id: str, token: Token | None = needs_admin) -> Any:
        """The invites to `org_id` nobody has opened yet, newest first, one per address.

        Expired ones too, with `expired: true`: those are what resending is for.
        """
        from dataclasses import asdict

        _admin_of(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            invites = [asdict(i) for i in store.open_invites(org_id)]
        finally:
            store.close()
        return {"org": org_id, "invites": invites}

    @app.post("/api/orgs/{org_id}/invites/resend", status_code=202)
    def resend_invite(org_id: str, body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """A fresh link for an invite never opened: `{"email"}`. The old link stops working.

        Counted as a new invite against the same limits, so resending cannot be
        used to send more than inviting could; but only once there is something
        to resend, so a mistyped address spends nothing. Someone already in the
        org is refused as inviting them would be. The old link stops working
        only once the new one is delivered.
        """
        _admin_of(token, org_id)
        if deliver_link is None:
            raise HTTPException(
                status_code=503,
                detail="this control plane cannot send email; set $FLOTTA_RESEND_API_KEY",
            )
        try:
            email = normalize_email(str(body.get("email") or ""))
        except InvalidAccountError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            org = _org_or_404(store, org_id)
            invitee = store.get_user_by_email(email)
            if invitee is not None and store.membership(invitee.id, org_id) is not None:
                raise HTTPException(status_code=409, detail=f"{email} is already in {org_id!r}")
            if store.open_invite(org_id, email) is None:
                raise HTTPException(
                    status_code=404, detail=f"no open invite to {org_id!r} for {email}"
                )
            org_limit = invites_per_pending_org if org.status == "pending" else invites_per_org
            if not hit_all((per_address, email), (org_limit, org_id)):
                raise HTTPException(
                    status_code=429,
                    detail="too many invites sent; wait, then send again",
                    headers={"Retry-After": str(int(LINK_LIMIT_WINDOW_S))},
                )
            try:
                secret, invite = store.reissue_invite(org_id, email)
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except OrgNotActiveError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
        finally:
            store.close()
        _deliver_invite(
            org_id,
            email,
            secret,
            invite_message(email, sign_in_url(link_base, secret), org.name, invite.role),
        )
        return {"invited": email, "org": org_id, "role": invite.role, "client": invite.client}

    @app.post("/api/orgs/{org_id}/invites/revoke")
    def revoke_invite(org_id: str, body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Take back the invites to `org_id` for `{"email"}`: their links stop working now.

        One opened a moment ago whose person has not joined yet is taken back
        too (`withdraw_invites`); 404 when nothing is left to take back.
        """
        _admin_of(token, org_id)
        try:
            email = normalize_email(str(body.get("email") or ""))
        except InvalidAccountError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            gone = store.withdraw_invites(org_id, email)
        finally:
            store.close()
        if gone == 0:
            raise HTTPException(status_code=404, detail=f"no open invite to {org_id!r} for {email}")
        return {"revoked": email, "org": org_id}

    @app.get("/api/orgs/{org_id}/clients")
    def list_org_clients(org_id: str, token: Token | None = needs_read) -> Any:
        """An org's clients — or, for a token confined to one, that one."""
        from dataclasses import asdict

        if token is not None and not _is_operator(token) and (token.org or DEFAULT_ORG) != org_id:
            raise HTTPException(status_code=404, detail=f"no org {org_id!r}")
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            clients = store.list_clients(org_id)
            if token is not None and token.client is not None:
                clients = [c for c in clients if c.id == token.client]
            return {
                "org": org_id,
                "clients": [
                    {**asdict(c), "spend_shown": store.client_spend_shown(org_id, c.id)}
                    for c in clients
                ],
            }
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/clients/{client_id}/spend-shown")
    def set_client_spend_shown(
        org_id: str, client_id: str, body: dict[str, Any], token: Token | None = needs_admin
    ) -> Any:
        """Whether this client's viewers see what its agents cost (M16.1, D29).

        Off unless an owner turns it on: Flotta's numbers are the agency's cost,
        and whether a client sees them is the agency's to decide.
        """
        shown = body.get("shown")
        if not isinstance(shown, bool):
            raise HTTPException(status_code=422, detail='send {"shown": true} or false')
        if token is not None and not _is_operator(token) and (token.org or DEFAULT_ORG) != org_id:
            raise HTTPException(status_code=404, detail=f"no org {org_id!r}")
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            try:
                store.set_client_spend_shown(org_id, client_id, shown)
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=f"no client {client_id!r}") from exc
            return {"org": org_id, "client": client_id, "spend_shown": shown}
        finally:
            store.close()

    @app.post("/api/orgs/{org_id}/clients", status_code=201)
    def create_org_client(
        org_id: str, body: dict[str, Any], token: Token | None = needs_admin
    ) -> Any:
        """Add one of an org's customers: `{"id": "acme", "name": "Acme"}`."""
        _admin_of(token, org_id)
        from dataclasses import asdict

        from flotta.store import DuplicateTenantError, InvalidTenantError

        store = store_factory()
        try:
            _org_or_404(store, org_id)
            client = store.create_client(
                org_id, str(body.get("id") or ""), str(body.get("name") or "")
            )
        except InvalidTenantError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except DuplicateTenantError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        return {"client": asdict(client)}

    def _budget_reader(token: Token | None, org_id: str, *, portal: bool = False) -> bool:
        """The org's own, or the operator: not an agent, and not a client's people.

        What an agency allows a client's agents is the agency's business, but
        for one case (D29): with `portal`, a client's viewer reads its own
        client's, once the agency shows it what its agents cost. True when the
        caller is that viewer, so the route answers for its client only.
        """
        if _is_operator(token):
            return False
        assert token is not None
        if (token.org or DEFAULT_ORG) != org_id or subject_box(token.subject) is not None:
            raise HTTPException(status_code=404, detail=f"no org {org_id!r}")
        if token.client is None:
            return False
        if portal and _portal_reader(token):
            store = store_factory()
            try:
                if store.client_spend_shown(org_id, token.client):
                    return True
            finally:
                store.close()
        raise HTTPException(status_code=403, detail="budgets are the agency's to see")

    @app.get("/api/orgs/{org_id}/budgets")
    def list_budgets(org_id: str, token: Token | None = needs_read) -> Any:
        """An org's budgets, and how far each has got this period. See `flotta.budgets`.

        Owners and members read. Each sums the ledger, as a budget check does.
        """
        viewer = _budget_reader(token, org_id, portal=True)
        from flotta.budgets import standing

        now = datetime.now(UTC)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            budgets = store.budgets_for_org(org_id)
            if viewer:
                # Its own client's limits; never the agency's own, or what an
                # agent falls back to, which is how the agency runs it.
                assert token is not None
                budgets = [b for b in budgets if b.client == token.client]
            standings = [standing(store, b, now) for b in budgets]
            views = [
                {
                    **s.details(),
                    "unpriced": s.unpriced,
                    "reached": s.reached,
                    "soft_reached": s.soft_reached,
                }
                for s in standings
            ]
            if viewer:
                for view in views:
                    view.pop("fallback_model", None)
            return {"org": org_id, "budgets": views}
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}/usage")
    def org_usage(
        org_id: str,
        client: str | None = None,
        box: str | None = None,
        group: str | None = None,
        from_: str | None = Query(default=None, alias="from"),
        to: str | None = None,
        token: Token | None = needs_read_or_govern,
    ) -> Any:
        """What an org has spent, added up, for whoever may read its budgets.

        `?group=day,client,box,kind,model,requested_model`, any of them, and `from` and
        `to` as days or moments, this month so far if not named. Never the ledger's rows:
        see `flotta.usage_report`. Grouped by `client`, each row names it (`client_name`).

        Also the hosted product's billing (`org:govern`), for any org: the totals
        an invoice is built from, and nothing more (FLOTTA-188).
        """
        viewer = False
        if not (token is not None and is_governor(token)):
            viewer = _budget_reader(token, org_id, portal=True)
        from flotta.usage_report import BadReport, parse_group, parse_window, report

        try:
            groups = parse_group(group)
            if viewer:
                assert token is not None
                if client != token.client:
                    raise HTTPException(
                        status_code=403, detail=f"name your own client: ?client={token.client}"
                    )
                if set(groups) - VIEWER_USAGE_GROUPS:
                    raise HTTPException(
                        status_code=403,
                        detail=f"usage is grouped by {', '.join(sorted(VIEWER_USAGE_GROUPS))}",
                    )
            since, until = parse_window(from_, to, datetime.now(UTC))
        except BadReport as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            # Billing's invoice leaves out a founding trial's model use. The
            # agency's own read still shows it.
            return report(
                store,
                org_id,
                since=since,
                until=until,
                group=groups,
                client=client,
                box=box,
                billed_only=token is not None and is_governor(token),
            )
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}/budget-events")
    def list_budget_events(
        org_id: str, client: str | None = None, token: Token | None = needs_read
    ) -> Any:
        """What an org's budgets did, or one client's: its own and the org-wide ones.

        A client's viewer, its own client's only, and never the org-wide ones.
        """
        viewer = _budget_reader(token, org_id, portal=True)
        from dataclasses import asdict

        store = store_factory()
        try:
            if viewer:
                assert token is not None
                events = [
                    e
                    for e in store.budget_events(org_id, client=token.client)
                    if e.client == token.client
                ]
                return {"events": [asdict(e) for e in events]}
            return {"events": [asdict(e) for e in store.budget_events(org_id, client=client)]}
        finally:
            store.close()

    # -- branding (M16.2) ----------------------------------------------------
    #
    # How an agency looks to its clients: its name, an accent colour and a
    # logo, which the hosted product's portal and report wear. Read by anyone
    # in the org, a client's people included, since it is what they are shown;
    # set by an owner. `flotta.branding` says what a logo may be.

    def _org_reader(token: Token | None, org_id: str) -> None:
        """404 unless `token` is someone in `org_id`, or the operator. Not an agent.

        Also the hosted product's report schedule (`report:send`, M16.8): a
        report wears its agency's branding.
        """
        if _is_operator(token):
            return
        assert token is not None
        if is_report_sender(token):
            return
        if (token.org or DEFAULT_ORG) != org_id or subject_box(token.subject) is not None:
            raise HTTPException(status_code=404, detail=f"no org {org_id!r}")

    def _branding_view(org: Any, branding: Any) -> dict[str, Any]:
        return {
            "org": org.id,
            "name": org.name,
            "accent": branding.accent if branding else None,
            "logo": (
                {"type": branding.logo_type, "updated_at": branding.updated_at}
                if branding is not None and branding.logo_type
                else None
            ),
        }

    @app.get("/api/orgs/{org_id}/branding")
    def get_branding(org_id: str, token: Token | None = needs_report_read) -> Any:
        """An org's name, accent and whether it has a logo (not the logo's bytes)."""
        _org_reader(token, org_id)
        store = store_factory()
        try:
            org = _org_or_404(store, org_id)
            return _branding_view(org, store.org_branding(org_id))
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}/branding/logo")
    def get_logo(org_id: str, token: Token | None = needs_report_read) -> Any:
        """The logo itself, as the image type its bytes are, and nothing else."""
        from fastapi.responses import Response

        _org_reader(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            found = store.org_logo(org_id)
        finally:
            store.close()
        if found is None:
            raise HTTPException(status_code=404, detail=f"org {org_id!r} has no logo")
        data, kind = found
        return Response(
            content=data,
            media_type=kind,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
            },
        )

    @app.put("/api/orgs/{org_id}/branding")
    def put_branding(org_id: str, body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Change what the body names: `{name?, accent?, logo?}`.

        `accent` is `#rrggbb`; `logo` is a PNG, JPEG or WebP as base64 (a data
        URL is fine), at most 256 KB. `null` removes either. An owner's, or the
        operator's.
        """
        from flotta.branding import BrandingRefused, check_accent, decode_logo
        from flotta.store import InvalidTenantError

        _admin_of(token, org_id)
        unknown = sorted(set(body) - {"name", "accent", "logo"})
        if unknown:
            raise HTTPException(status_code=422, detail=f"no branding field {unknown[0]!r}")
        store = store_factory()
        try:
            org = _org_or_404(store, org_id)
            current = store.org_branding(org_id)
            accent = current.accent if current else None
            logo = None
            try:
                if "accent" in body:
                    accent = check_accent(body["accent"]) if body["accent"] is not None else None
                if body.get("logo") is not None:
                    logo = decode_logo(body["logo"])
            except BrandingRefused as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if "name" in body:
                try:
                    org = store.rename_org(org_id, str(body["name"] or ""))
                except InvalidTenantError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
            branding = current
            if "accent" in body or "logo" in body:
                branding = store.set_org_branding(
                    org_id, accent=accent, logo=logo, keep_logo="logo" not in body
                )
            return _branding_view(org, branding)
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}/alerts")
    def get_alerts(org_id: str, token: Token | None = needs_read) -> Any:
        """Where an org's alerts go, and how the latest went. Never the webhook's secret."""
        _budget_reader(token, org_id)
        from dataclasses import asdict

        store = store_factory()
        try:
            _org_or_404(store, org_id)
            settings = store.org_alerts(org_id)
            return {
                "alert_email": settings.alert_email if settings else None,
                "webhook_url": settings.webhook_url if settings else None,
                "deliveries": [asdict(d) for d in store.alert_deliveries(org_id)],
            }
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/alerts")
    def put_alerts(org_id: str, body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Where an org's alerts go, besides its owners, and only what the body names.

        `{"alert_email": "ops@example.com", "webhook_url": "https://example.com/hook"}`,
        and `null` removes either. **Setting a webhook answers with `webhook_secret`, this
        once:** setting it again, even to the same URL, makes a new one. A new URL takes
        over any alert still being tried. `docs/ALERTS.md`.
        """
        _admin_of(token, org_id)
        import secrets

        from flotta.auth import webhook_secret

        store = store_factory()
        try:
            _org_or_404(store, org_id)
            current = store.org_alerts(org_id)
            email = current.alert_email if current else None
            url = current.webhook_url if current else None
            nonce = current.webhook_nonce if current else None
            if "alert_email" in body:
                raw = body["alert_email"]
                try:
                    email = normalize_email(str(raw)) if raw else None
                except InvalidAccountError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
            minted = False
            if "webhook_url" in body:
                raw = body["webhook_url"]
                if raw:
                    try:
                        url = check_webhook_url(str(raw), allow_local=local_webhooks)
                    except WebhookRefused as exc:
                        raise HTTPException(status_code=422, detail=str(exc)) from exc
                    nonce, minted = secrets.token_hex(16), True
                else:
                    url, nonce = None, None
            store.set_org_alerts(org_id, alert_email=email, webhook_url=url, nonce=nonce)
            answer: dict[str, Any] = {"alert_email": email, "webhook_url": url}
            if minted:
                answer["webhook_secret"] = webhook_secret(key, org_id, nonce)
            return answer
        finally:
            store.close()

    # -- notification settings (FLOTTA-300) ----------------------------------
    #
    # What the agency is emailed about, and to whom of it (`flotta.notifications`).
    # Read by the agency's people; changed by an owner. A client's people are
    # not shown it: what the agency is told is the agency's business.

    def _agency_reader(token: Token | None, org_id: str) -> None:
        if _is_operator(token):
            return
        assert token is not None
        if (token.org or DEFAULT_ORG) != org_id or subject_box(token.subject) is not None:
            raise HTTPException(status_code=404, detail=f"no org {org_id!r}")
        if token.client is not None:
            raise HTTPException(
                status_code=403, detail="notification settings are the agency's to see"
            )

    @app.get("/api/orgs/{org_id}/notifications")
    def get_notifications(org_id: str, token: Token | None = needs_read) -> Any:
        """Every event the agency can be emailed about, and what its owners chose."""
        from flotta import notifications

        _agency_reader(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            return notifications.view(store, org_id)
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/notifications")
    def put_notifications(
        org_id: str, body: dict[str, Any], token: Token | None = needs_admin
    ) -> Any:
        """Change what the body names, an owner's or the operator's:
        `{"events": {"pull_request.waiting": {"email": {"enabled": false, "audience": "owners"}}}}`.
        Answers with every event, as GET does."""
        from flotta import notifications

        _admin_of(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            try:
                notifications.apply(
                    store,
                    org_id,
                    body,
                    by=_person(store, token.subject if token is not None else None),
                )
            except notifications.SettingRefused as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return notifications.view(store, org_id)
        finally:
            store.close()

    @app.post("/api/orgs/{org_id}/funnel")
    def record_funnel(
        org_id: str, body: dict[str, Any], token: Token | None = needs_limits_write
    ) -> Any:
        """Billing records checkout and the first paid invoice for the funnel.

        `{"event": "checkout_started"|"subscription_started", "plan", "interval"}`,
        and `amount_eur` on the subscription. The owner's email is the distinct
        id, so these join the sign-up. The operator or `org:govern`; an agency
        cannot record its own. A founding subscription's first paid invoice
        also starts the 12 months at EUR 149.
        """
        if not (_is_operator(token) or (token is not None and is_governor(token))):
            raise HTTPException(
                status_code=403,
                detail="only the fleet's operator, or its billing, may record this",
            )
        from flotta.analytics import funnel
        from flotta.founding import (
            FOUNDING_PLAN,
            INTERVALS,
            PLAN_INTENTS,
            AttributionError,
            amount_value,
            parse_amount_eur,
        )

        event = body.get("event")
        plan, interval = body.get("plan"), body.get("interval")
        if event not in ("checkout_started", "subscription_started"):
            raise HTTPException(
                status_code=422, detail="event is checkout_started or subscription_started"
            )
        if not isinstance(plan, str) or plan not in PLAN_INTENTS:
            raise HTTPException(status_code=422, detail="plan is founding, studio or agency")
        if not isinstance(interval, str) or interval not in INTERVALS:
            raise HTTPException(status_code=422, detail="interval is month or year")
        if plan == FOUNDING_PLAN and interval != "month":
            raise HTTPException(status_code=422, detail="Founding Studio is monthly")
        amount = None
        if event == "subscription_started":
            try:
                amount = amount_value(parse_amount_eur(body.get("amount_eur")))
            except AttributionError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            org = _org_or_404(store, org_id)
            email = store.owner_email(org.id)
            if email is None:
                raise HTTPException(
                    status_code=409, detail="this org has no owner to attribute the event to"
                )
            if event == "subscription_started":
                org, started = store.note_founding_paid(org.id)
                # A founding invoice delivered twice must not count twice.
                # Other plans have no price lock here; the caller posts once.
                if org.plan == FOUNDING_PLAN and not started:
                    return {"recorded": False, "event": event, "price_until": org.price_until}
            funnel(
                email,
                event,
                plan=plan,
                interval=interval,
                org_id=org.id,
                amount_eur=amount,
                visitor=org.visitor_id,
            )
            return {"recorded": True, "event": event, "price_until": org.price_until}
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/budgets")
    def put_budget(org_id: str, body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Set the budget for a scope and period, replacing any that is there.

        `{"period": "day", "limit_eur": "20", "action": "pause"}`, for the whole
        org, or with `"client"`, or with `"box"` for one agent. Optional:
        `"soft_pct"`, `"fallback_model"`. What each action does at the limit is in
        `flotta.budgets`.
        """
        _admin_of(token, org_id)
        from flotta.budgets import budget_dict, parse_limit
        from flotta.inference import InvalidModel
        from flotta.provision import allowed_model
        from flotta.store import InvalidBudgetError, UnknownEntityError

        for field in ("client", "box", "fallback_model"):
            if body.get(field) is not None and not isinstance(body[field], str):
                raise HTTPException(status_code=422, detail=f"{field} must be text")
        soft_pct = body.get("soft_pct", 0.8)
        if isinstance(soft_pct, bool) or not isinstance(soft_pct, int | float):
            raise HTTPException(status_code=422, detail="soft_pct must be a fraction, like 0.8")
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            if body.get("fallback_model") is not None:
                # The gateway would refuse it at the limit: say so now, not then.
                allowed_model(body["fallback_model"], store)
            budget = store.set_budget(
                org_id,
                client=body.get("client"),
                box=body.get("box"),
                period=str(body.get("period")),
                limit_eur_nano=parse_limit(body.get("limit_eur")),
                action=str(body.get("action")),
                soft_pct=float(soft_pct),
                fallback_model=body.get("fallback_model"),
            )
            return budget_dict(budget)
        except (InvalidBudgetError, InvalidModel) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.delete("/api/orgs/{org_id}/budgets")
    def delete_budget(
        org_id: str,
        period: str,
        client: str | None = None,
        box: str | None = None,
        token: Token | None = needs_admin,
    ) -> Any:
        """Remove the budget for a scope and period, named as `PUT` names it."""
        _admin_of(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            if not store.delete_budget(org_id, period=period, client=client, box=box):
                raise HTTPException(status_code=404, detail="no such budget")
            return {"deleted": True}
        finally:
            store.close()

    @app.post("/api/orgs/{org_id}/tokens", status_code=201)
    def mint_org_token(org_id: str, body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """A token for one of an org's people: `{"subject", "role", "client"?, "days"?}`.

        By role, never by scope list: an org admin hands out what a person in
        the org may be, and cannot reach for the machine scopes (`box:peer`,
        `git:credential`, `fleet:route`) that only boxes and the door hold.

        Shown once, in this response; nothing is stored, because revocation is
        rotating the key (D-log, M5a) and a stored token would be one more copy.
        """
        _admin_of(token, org_id)
        if not key:
            raise HTTPException(
                status_code=503,
                detail=f"no ${SIGNING_KEY_ENV} configured on the control plane; "
                "it cannot mint tokens without one",
            )
        subject = str(body.get("subject") or "").strip()
        if not subject:
            raise HTTPException(status_code=422, detail="who is this token for? name a subject")
        if subject_box(subject) is not None or subject in ("relay", "billing"):
            raise HTTPException(
                status_code=422,
                detail=f"{subject!r} names a machine; a box's token is minted when it is created",
            )
        # `mint` refuses this too; checked here so it is a 422 and not a 500.
        if subject.startswith(USER_SUBJECT_PREFIX):
            raise HTTPException(
                status_code=422,
                detail=f"{subject!r} names a person who signs in; they get a session, not a token",
            )
        client = body.get("client")
        client = str(client).strip() if client is not None else None
        days = body.get("days", 30)
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
            raise HTTPException(status_code=422, detail="days must be a whole number from 1 to 365")
        try:
            scopes = scopes_for_role(str(body.get("role") or ""), client=client)
        except AuthError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        store = store_factory()
        try:
            _org_or_404(store, org_id)
            if client is not None and store.get_client(org_id, client) is None:
                raise HTTPException(
                    status_code=404, detail=f"org {org_id!r} has no client {client!r}"
                )
        finally:
            store.close()

        value = mint(
            subject=subject,
            scopes=scopes,
            ttl_s=days * 24 * 3600,
            key=key,
            # The default org's tokens carry no org claim, exactly as before.
            org=None if org_id == DEFAULT_ORG else org_id,
            client=client,
        )
        claims = verify(value, key=key)
        return {
            "token": value,
            "subject": claims.subject,
            "org": org_id,
            "client": client,
            "role": body["role"],
            "scopes": sorted(claims.scopes),
            "expires_at": claims.expires_at,
        }

    # -- the caller, and their sessions (M12.2) -----------------------------

    @app.get("/api/me")
    def me(
        token: Token | None = needs_anyone, authorization: str | None = Header(default=None)
    ) -> Any:
        """Who this request is, and what it may do.

        For a session, also the person, every org they belong to (the web app's
        org switcher) and the session itself. For a token, its claims only: a
        token names whoever it was minted for, not an account.
        """
        if token is None:
            return {"authenticated": False, "operator": True, "user": None, "session": None}
        status_store = store_factory()
        try:
            acting = status_store.get_org(token.org or DEFAULT_ORG)
        finally:
            status_store.close()
        payload: dict[str, Any] = {
            "authenticated": True,
            "operator": _is_operator(token),
            "subject": token.subject,
            "org": token.org or DEFAULT_ORG,
            # `pending` until the operator approves a sign-up: the web app's
            # "waiting for approval", and why creating an agent is refused.
            "org_status": acting.status if acting else None,
            "client": token.client,
            "scopes": sorted(token.scopes),
            "expires_at": token.expires_at,
            "user": None,
            "memberships": [],
            "session": None,
            # The operator looking at this org as its owner: nothing may change.
            "viewing_as": False,
        }
        if (authorization or "").partition(" ")[0].lower() != "session":
            return payload
        session = _session_of(authorization)
        store = store_factory()
        try:
            user = store.get_user(session.user_id)
            memberships = store.memberships_for(session.user_id)
            # Each org's name, for the switcher: `GET /api/orgs` answers only
            # the org this session acts in, so without it every other place a
            # person belongs to was listed by its id.
            orgs = {m.org: store.get_org(m.org) for m in memberships}
        finally:
            store.close()
        assert user is not None  # `_session_token` refused this request otherwise
        payload["user"] = {"id": user.id, "email": user.email, "name": user.name}
        payload["memberships"] = [
            {
                "org": m.org,
                "org_name": org.name if (org := orgs.get(m.org)) is not None else m.org,
                "client": m.client,
                "role": m.role,
            }
            for m in memberships
        ]
        payload["session"] = _session_view(session, current=session.id_hash)
        payload["viewing_as"] = session.read_only
        return payload

    def _session_view(session: Any, *, current: str) -> dict[str, Any]:
        """A session as its owner sees it. Its id is the hash, never the secret."""
        return {
            "id": session.id_hash,
            "org": session.org,
            "created_at": session.created_at,
            "expires_at": session.expires_at,
            "current": session.id_hash == current,
            "read_only": session.read_only,
        }

    @app.post("/api/auth/sign-out")
    def sign_out(
        token: Token | None = needs_anyone, authorization: str | None = Header(default=None)
    ) -> Any:
        """End the session this request was made with."""
        session = _session_of(authorization)
        store = store_factory()
        try:
            store.revoke_session(session.id_hash)
        finally:
            store.close()
        return {"signed_out": True, "subject": token.subject if token else None}

    @app.get("/api/sessions")
    def list_sessions(
        token: Token | None = needs_anyone, authorization: str | None = Header(default=None)
    ) -> Any:
        """The caller's live sessions, in every org, newest first."""
        session = _session_of(authorization)
        assert token is not None and token.subject.startswith(USER_SUBJECT_PREFIX)
        store = store_factory()
        try:
            mine = store.sessions_for(session.user_id)
        finally:
            store.close()
        return {"sessions": [_session_view(s, current=session.id_hash) for s in mine]}

    @app.delete("/api/sessions/{session_id}")
    def revoke_session(
        session_id: str,
        token: Token | None = needs_anyone,
        authorization: str | None = Header(default=None),
    ) -> Any:
        """End one of the caller's own sessions: a browser left signed in elsewhere.

        Someone else's session is the 404 of no session, as a box is.
        """
        session = _session_of(authorization)
        assert token is not None and token.subject.startswith(USER_SUBJECT_PREFIX)
        store = store_factory()
        try:
            if session_id not in {s.id_hash for s in store.sessions_for(session.user_id)}:
                raise HTTPException(status_code=404, detail=f"no session {session_id!r}")
            store.revoke_session(session_id)
        finally:
            store.close()
        return {"revoked": session_id}

    # -- signing in by emailed link (M12.3) ---------------------------------
    #
    # Two open routes, called by the web app's server. Asking for a link
    # proves nothing, so it grants nothing and says nothing; redeeming one
    # proves the inbox, and the session it creates is that address's alone.

    @app.post("/api/auth/link", status_code=202)
    def request_link(
        body: dict[str, Any],
        request: Request,
        tasks: BackgroundTasks,
        authorization: str | None = Header(default=None),
    ) -> Any:
        """Email a sign-in link to `email`, if it can sign in. Always `202`.

        The same answer, the same limits and the same timing whether or not
        there is an account: the account lookup, the link and the email all
        happen after the response, so nothing here tells anyone who has one.
        """
        try:
            email = normalize_email(str(body.get("email") or ""))
        except InvalidAccountError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        caller = _link_caller(request, authorization)
        if not hit_all((per_address, email), (per_ip, caller)):
            raise HTTPException(
                status_code=429,
                detail="too many sign-in links asked for; wait, then ask again",
                headers={"Retry-After": str(int(LINK_LIMIT_WINDOW_S))},
            )
        tasks.add_task(_send_link, email)
        return {"sent": True}

    @app.post("/api/auth/sign-up", status_code=202)
    def sign_up(
        body: dict[str, Any],
        request: Request,
        tasks: BackgroundTasks,
        authorization: str | None = Header(default=None),
    ) -> Any:
        """Email a link that creates an agency: `{"email", "org", "org_name"}`.

        Optional, and not in the email: `plan` (`founding`, `studio`, `agency`),
        `interval` (`month` or `year`), `utm_source`, `utm_medium`, `utm_campaign`
        and `visitor` (the website's anonymous id). Founding Studio is monthly,
        hidden, and limited to five approved agencies. A pending sign-up does
        not take a place.

        The org is made when the link is redeemed, which proves the address,
        and made `pending`: it can sign in and invite its team, and creates no
        agent until it is approved. On a self-hosted fleet the operator
        approves it. The managed product's billing does, once the agency
        starts a plan.

        Like asking for a sign-in link, always `202` and the same limits, so
        it says nothing about who has an account; someone who already belongs
        to an org gets a sign-in link instead. What it does say is whether the
        org id is free, which is no secret: org ids are in agents' hostnames.
        A full Founding Studio says so too, which is the plan and not the person.
        """
        try:
            email = normalize_email(str(body.get("email") or ""))
        except InvalidAccountError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        from flotta.founding import AttributionError, parse_attribution
        from flotta.store import _tenant_name, validate_tenant_id

        try:
            org_id = validate_tenant_id(str(body.get("org") or ""), kind="org")
            org_name = _tenant_name(str(body.get("org_name") or ""), kind="org")
            attribution = parse_attribution(body)
        except (InvalidTenantError, AttributionError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            if store.get_org(org_id) is not None:
                raise HTTPException(status_code=409, detail=f"an org {org_id!r} already exists")
            if attribution.founding and not store.founding_available():
                raise HTTPException(status_code=409, detail="Founding Studio is full")
        finally:
            store.close()
        caller = _link_caller(request, authorization)
        if not hit_all((per_address, email), (per_ip, caller)):
            raise HTTPException(
                status_code=429,
                detail="too many sign-in links asked for; wait, then ask again",
                headers={"Retry-After": str(int(LINK_LIMIT_WINDOW_S))},
            )
        tasks.add_task(_send_sign_up, email, org_id, org_name, attribution)
        return {"sent": True}

    def _send_sign_up(email: str, org_id: str, org_name: str, attribution: Any = None) -> None:
        """A sign-up link, or a sign-in link for someone who has an org already."""
        if deliver_link is None:
            return
        store = store_factory()
        try:
            user = store.get_user_by_email(email)
            if user is not None and user.disabled_at is not None:
                return
            if user is not None and store.memberships_for(user.id):
                message = sign_in_message(
                    user.email, sign_in_url(link_base, store.create_login_link(user.email))
                )
            else:
                try:
                    secret = store.create_login_link(
                        email,
                        purpose="sign_up",
                        org_id=org_id,
                        org_name=org_name,
                        attribution=attribution,
                    )
                except DuplicateTenantError:
                    return  # taken since the 202; the redeem would refuse it anyway
                except FoundingClosedError:
                    return  # filled since the 409; the redeem would refuse it anyway
                message = sign_up_message(
                    email,
                    sign_in_url(link_base, secret),
                    trial=attribution is not None and attribution.founding,
                )
        finally:
            store.close()
        try:
            deliver_link(message)
        except Exception:  # noqa: BLE001 - the caller already has its 202
            _log.exception("could not deliver a sign-up link to %s", email)

    def _link_caller(request: Request, authorization: str | None) -> str:
        """Whom the per-caller limit counts: the browser the web app names, or the peer."""
        vouched = request.headers.get(CALLER_IP_HEADER)
        if vouched is None:
            return caller_address(
                request.client.host if request.client else None,
                request.headers.getlist("x-forwarded-for"),
                proxy_hops,
            )
        token = check_relay(request, authorization)
        if not _is_operator(token):
            raise HTTPException(
                status_code=403,
                detail=f"only the operator's token may name the caller in {CALLER_IP_HEADER}",
            )
        try:
            return str(ipaddress.ip_address(vouched.strip()))
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"{CALLER_IP_HEADER} is not an address: {vouched!r}"
            ) from exc

    def _send_link(email: str) -> None:
        """Make and deliver a link, for an account that could use one."""
        if deliver_link is None:
            return
        store = store_factory()
        try:
            user = store.get_user_by_email(email)
            if user is None or user.disabled_at is not None:
                return
            # No membership, no session to sign in to: that is a sign-up.
            if not store.memberships_for(user.id):
                return
            secret = store.create_login_link(user.email)
        finally:
            store.close()
        try:
            deliver_link(sign_in_message(user.email, sign_in_url(link_base, secret)))
        except Exception:  # noqa: BLE001 - the caller already has its 202
            _log.exception("could not deliver a sign-in link to %s", user.email)

    @app.post("/api/auth/redeem")
    def redeem_link(body: dict[str, Any]) -> Any:
        """Trade a link's secret for a session: once, within its lifetime.

        A sign-in link signs in to the person's first org, or `org` if they
        name one of theirs. An invite joins its org and signs in there; a
        sign-up creates its org, `pending`, and signs in there. `purpose` in
        the answer says which happened. Every reason a link opens nothing is
        the same 401, so a guess and a stale link look alike.
        """
        refused = HTTPException(
            status_code=401, detail="this link has expired or was already used; ask for a new one"
        )
        wanted = body.get("org")
        offered = str(body.get("secret") or "")
        store = store_factory()
        try:
            # Everything is checked against a look at the link, and only then
            # is it spent: a refusal that used it up would leave someone who
            # named the wrong org holding a dead link.
            link = store.login_link(offered)
            if link is None:
                raise refused
            if link.purpose == "invite":
                return _join(store, link, offered, refused)
            if link.purpose == "sign_up":
                return _create(store, link, offered, refused)
            if link.purpose != "sign_in":
                raise refused
            user = store.get_user_by_email(link.email)
            if user is None or user.disabled_at is not None:
                raise refused
            # Not a closed org (FLOTTA-224): one closed is as if it were gone.
            orgs = [
                m.org
                for m in store.memberships_for(user.id)
                if (o := store.get_org(m.org)) is None or o.status != "closed"
            ]
            if not orgs:
                raise refused
            org = str(wanted) if wanted is not None else orgs[0]
            if org not in orgs:
                raise HTTPException(
                    status_code=403,
                    detail=f"you are not a member of {org!r}; the link still works for {orgs}",
                )
            # The one that counts: two redeems may both have got this far.
            if store.redeem_login_link(offered) is None:
                raise refused
            try:
                secret = store.create_session(user.id, org)
            except (InvalidAccountError, UnknownEntityError) as exc:
                raise refused from exc
            session = store.session(secret)
        finally:
            store.close()
        assert session is not None
        return _signed_in(user, session, secret, purpose="sign_in")

    def _join(store: Any, link: Any, offered: str, refused: HTTPException) -> Any:
        """An invite: the membership it names, then a session in that org."""
        user = store.get_user_by_email(link.email)
        if user is not None and user.disabled_at is not None:
            raise refused
        org = store.get_org(link.org)
        # Declined or closed since it was sent: the later word wins.
        if org is None or org.status in ("declined", "closed"):
            raise refused
        # An org whose seats filled since the invite was sent answers 402 here,
        # before the link is touched. This is only the early answer: the check
        # that holds is inside `join_by_invite`, which spends the link and
        # takes the seat in one write, so a seat taken after this line still
        # leaves the invite there for when the limit is raised (FLOTTA-183).
        if link.role in SEAT_ROLES and (user is None or store.membership(user.id, org.id) is None):
            store.require_room(org.id, "seats")
        try:
            joined = store.join_by_invite(offered)
            if joined is None:
                raise refused
            _link, user, _membership = joined
            secret = store.create_session(user.id, link.org)
        except (InvalidAccountError, UnknownEntityError) as exc:
            raise refused from exc
        session = store.session(secret)
        assert session is not None
        return _signed_in(user, session, secret, purpose="invite")

    def _create(store: Any, link: Any, offered: str, refused: HTTPException) -> Any:
        """A sign-up: a pending org with this person as its owner, signed in."""
        user = store.get_user_by_email(link.email)
        if user is not None and user.disabled_at is not None:
            raise refused
        if store.get_org(link.org) is not None:
            raise HTTPException(
                status_code=409,
                detail=f"an org {link.org!r} was created since this link was sent; sign up again",
            )
        try:
            # The link is spent in the same transaction as the org. A full
            # Founding Studio or an org id taken since the email leaves the
            # link unused.
            created = store.sign_up_from_link(offered)
            if created is None:
                raise refused
            user, _org, _membership = created
            secret = store.create_session(user.id, link.org)
        except InvalidAccountError as exc:
            raise refused from exc
        except DuplicateTenantError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FoundingClosedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        session = store.session(secret)
        assert session is not None
        return _signed_in(user, session, secret, purpose="sign_up")

    def _signed_in(user: Any, session: Any, secret: str, *, purpose: str) -> dict[str, Any]:
        """A new session, for the web app's server to put in its cookie."""
        return {
            "session": secret,
            "id": session.id_hash,
            "org": session.org,
            "expires_at": session.expires_at,
            "purpose": purpose,
            "user": {"id": user.id, "email": user.email, "name": user.name},
        }

    @app.post("/api/auth/switch")
    def switch_org(
        body: dict[str, Any],
        token: Token | None = needs_anyone,
        authorization: str | None = Header(default=None),
    ) -> Any:
        """A session in another of one's orgs, ending this one: the org switcher.

        An org one is not in is a 404, as another org's box is, and the
        current session is kept.
        """
        session = _session_of(authorization)
        assert token is not None and token.subject.startswith(USER_SUBJECT_PREFIX)
        org = str(body.get("org") or "")
        store = store_factory()
        try:
            user = store.get_user(session.user_id)
            try:
                secret = store.create_session(session.user_id, org)
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=f"no org {org!r}") from exc
            except InvalidAccountError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            store.revoke_session(session.id_hash)
            switched = store.session(secret)
        finally:
            store.close()
        assert user is not None and switched is not None
        return _signed_in(user, switched, secret, purpose="switch")

    @app.post("/api/users", status_code=201)
    def add_user(body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Give a person a role in an org, creating their account if need be.

        The operator's, for the first people on a fleet: the first operator
        (an owner of the default org) and an agency's first owner. An owner
        adding their own team sends an invite (`POST /api/orgs/{id}/invites`),
        which the invited person accepts; this is not that.
        """
        _require_operator(token, "add people directly")
        client = body.get("client")
        store = store_factory()
        try:
            user, membership, created = store.add_person(
                str(body.get("email") or ""),
                str(body.get("org") or ""),
                str(body.get("role") or ""),
                client_id=str(client).strip() if client is not None else None,
                name=body.get("name"),
            )
        except InvalidAccountError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DuplicateMembershipError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        return {
            "user": {"id": user.id, "email": user.email, "name": user.name},
            "membership": {
                "org": membership.org,
                "client": membership.client,
                "role": membership.role,
            },
            "created": created,
        }

    @app.get("/api/settings")
    def get_settings(token: Token | None = needs_read) -> Any:
        """What the fleet is configured with, and where each value came from.

        The catalogue travels with the values so the app renders a form without
        hardcoding one: a setting added here appears in the window without the
        app being rebuilt, which is the point of having a catalogue at all.

        **No secret is reachable through this.** `flotta.settings.SETTINGS` is
        an allowlist of configuration, and the signing key, the GitHub token and
        the box password are not in it — by construction, not by filtering.
        """
        _require_operator(token, "read the fleet's settings")
        from flotta.settings import describe

        store = store_factory()
        try:
            return {"settings": describe(store)}
        finally:
            store.close()

    @app.put("/api/settings")
    def put_settings(body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Change fleet settings. `{"values": {"KEY": "value", ...}}`.

        An empty string clears an override, which is what an emptied field in
        the app means — the value falls back to the environment, or to the
        default. That is the same verb as "reset this", so there is no separate
        delete endpoint to get out of step with it.

        Values are validated *before* anything is written, and the whole
        request is refused if any of them is bad. A partial apply would leave
        the fleet in a state nobody asked for and the form showing something
        else.
        """
        _require_operator(token, "change the fleet's settings")
        from flotta.settings import UnknownSettingError, describe, validate

        values = body.get("values")
        if not isinstance(values, dict):
            raise HTTPException(status_code=422, detail="expected {'values': {key: value}}")

        cleaned: dict[str, str] = {}
        for key, raw in values.items():
            try:
                cleaned[str(key)] = validate(str(key), "" if raw is None else str(raw))
            except UnknownSettingError as exc:
                # A key nobody may set. 422 rather than 403: the caller has the
                # right scope, they named something that is not a setting.
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

        store = store_factory()
        try:
            from flotta.mcp import catalogue_of as mcp_catalogue_of

            before = mcp_catalogue_of(store)[0] if "FLOTTA_MCP_SERVERS" in cleaned else None
            # All or nothing, so "refused as a whole" covers a database failure
            # and not only bad input.
            store.set_settings(cleaned)
            if before is not None:
                _mcp_catalogue_changed(store, before)
            return {"settings": describe(store)}
        finally:
            store.close()

    def _mcp_catalogue_changed(store: Any, before: dict[str, Any]) -> None:
        """What changing the MCP catalogue sets going (FLOTTA-125).

        - **A client secret goes with its server:** one removed from the list, or
          whose `client_id` changed, loses the secret set for it, which belonged
          to that registration and no other.
        - **Every agent granted a server that went, came back or changed** has its
          config written again, in the background: an entry taken out or put back
          and the agent reloaded, or new `tools.include`. Its grants are never
          written (`provision.rewrite_mcp_configs`), and a sleeping agent isn't
          woken: it is written when it next wakes.
        """
        from flotta.mcp import catalogue_of as mcp_catalogue_of
        from flotta.provision import rewrite_mcp_configs

        after = mcp_catalogue_of(store)[0]
        # Gone or changed, and come back: a server removed and added again (or the
        # override cleared back to the environment's) has grantees to write it to.
        names = list(dict.fromkeys([*before, *after]))
        changed = [
            n
            for n in names
            if n not in before or n not in after or after[n].spec() != before[n].spec()
        ]
        for name, server in before.items():
            moved = after.get(name)
            same_client = (
                moved is not None
                and moved.oauth is not None
                and server.oauth is not None
                and moved.oauth.client_id == server.oauth.client_id
            )
            if not same_client:
                store.delete_mcp_server_secret(name)
        if not changed:
            return

        def run() -> None:
            inner = store_factory()
            try:
                rewrite_mcp_configs(changed, store=inner)
            except Exception as exc:  # noqa: BLE001
                _log.warning("rewriting MCP configs failed: %s: %s", type(exc).__name__, exc)
            finally:
                inner.close()

        if not background:
            run()
            return
        worker = threading.Thread(target=run, name="mcp-catalogue", daemon=True)
        _provisioning.add(worker)
        worker.start()

    @app.post("/api/prices/refresh")
    def refresh_prices(token: Token | None = needs_write) -> Any:
        """Bring `model_prices` up to date with OpenRouter's catalogue (FLOTTA-87).

        Here because the prices live in the deployed store, which a laptop has
        no way to reach. A catalogue that cannot be read changes nothing.
        """
        _require_operator(token, "refresh the model prices")
        from flotta.model_catalog import CatalogueUnavailable, fetch_prices

        try:
            prices, skipped = fetch_prices()
        except CatalogueUnavailable as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        store = store_factory()
        try:
            changed = store.refresh_prices(prices)
        finally:
            store.close()
        return {"models": len(prices), "changed": changed, "skipped": skipped}

    @app.get("/api/hermes")
    def hermes_versions(token: Token | None = needs_read) -> Any:
        """Which Hermes the fleet would build next, and whether a newer exists.

        Three different facts have been one sentence until now, and the app
        needs them apart:

        - **`pinned`** — what the *next* image would be built from. It is this
          control plane's own `HERMES_REF`, so it says nothing about any
          running agent.
        - **`latest`** — the newest Hermes there is. `None` when GitHub could
          not be reached, which must read as *unknown*: reporting "up to date"
          on a failed check hides a real upgrade, and "behind" nags people into
          rebuilding for nothing.
        - **`fleet_image`** — the image an upgrade with no argument would move
          an agent onto. Reported rather than assumed correct: it is a
          deployment variable, and a stale one points at an app that may not
          exist any more.

        What an individual agent runs is none of these. That is the label on
        the image it boots, and it comes back from
        `GET /api/boxes/{id}/machine`.
        """
        _require_operator(token, "read the fleet's Hermes versions")
        from flotta.hermes import report
        from flotta.provision import _newest_release_image, resolve_fleet_image

        store = store_factory()
        try:
            built = store.last_successful_build()
        finally:
            store.close()

        found = report(fleet_ref=built.hermes_ref if built else None)
        # A read, so a stale image with a refresh behind it will do (FLOTTA-182).
        fleet_image, source = resolve_fleet_image(stale_ok=True)

        # What the build app last released, reported even when the environment
        # won — because the two disagreeing *is* the trap. A deployment
        # variable naming an image older than the newest build makes the app
        # offer the wrong upgrade with total confidence, and there is nowhere
        # else a person could notice.
        newest = None
        app = (os.environ.get("FLOTTA_FLY_APP") or "").strip() or None
        if app:
            newest = _newest_release_image(app, stale_ok=True)

        return {
            "pinned": found.pinned,
            #: What the fleet's newest image was built at, and where that came
            #: from. `pinned` is an intention; this is what exists. They
            #: diverge permanently after the first update started from the app,
            #: which builds at a given ref and never edits source.
            "fleet_ref": found.fleet_ref,
            "fleet_ref_source": found.fleet_ref_source,
            "latest": found.latest,
            "behind": found.behind,
            "unavailable": found.unavailable,
            "fleet_image": fleet_image,
            #: `env`, `release`, or `none`. "Why is my fleet not using the
            #: image I just built" is otherwise unanswerable from a window.
            "fleet_image_source": source,
            "newest_release": newest,
            #: Which app releases are read from, or `null` when none is
            #: configured. Without this, `source: "none"` has two causes with
            #: two different fixes — no app configured, and an app configured
            #: whose releases cannot be read — and they are indistinguishable
            #: from outside. That ambiguity cost a live debugging round: the
            #: answer was the same either way, so the only way to tell was to
            #: go and look at the deployment's variables.
            "fleet_image_app": app,
        }

    @app.get("/api/hermes/builds")
    def list_builds(token: Token | None = needs_read) -> Any:
        """What the fleet has built, newest first — the app's progress view."""
        _require_operator(token, "read the fleet's image builds")
        store = store_factory()
        try:
            from dataclasses import asdict

            from flotta.provision import UPGRADE_SKIPPED_EVENT

            builds = store.list_builds()
            # The agents each update passed by (FLOTTA-211), from their
            # timelines: a build is a row of its own, and what it skipped is
            # each agent's. Every listed build's, oldest skip first.
            names = {b.id: b.name for b in store.list_boxes()}
            skipped: dict[str, list[dict[str, Any]]] = {}
            for event in reversed(store.box_events_of_type(UPGRADE_SKIPPED_EVENT)):
                payload = event.payload or {}
                skipped.setdefault(str(payload.get("build_id")), []).append(
                    {
                        "box_id": event.entity_id,
                        "name": names.get(event.entity_id),
                        "reason": payload.get("reason"),
                        "since": payload.get("since"),
                        "at": event.ts,
                    }
                )
            return {"builds": [{**asdict(b), "skipped": skipped.get(b.id, [])} for b in builds]}
        finally:
            store.close()

    def _ensure_update(after: dict[str, Any], token: Token | None, ref: str | None = None) -> Any:
        """Start, join or finish an update (FLOTTA-320): one pipeline for every button."""
        from flotta import releases

        store = store_factory()
        try:
            try:
                started = releases.ensure(
                    store,
                    after=after,
                    store_factory=store_factory,
                    requested_by=token.subject if token else None,
                    ref=ref,
                )
            except releases.UpdateRefused as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            build = started.pop("build", None)
            return {**started, "build": releases.build_view(store, build)}
        finally:
            store.close()

    @app.post("/api/hermes/update", status_code=202)
    def update_hermes(body: dict[str, Any] | None = None, token: Token | None = needs_write) -> Any:
        """Every agent onto the newest Hermes: kept for callers of FLOTTA-319's button.

        The same as `POST /api/updates` (FLOTTA-320). A Hermes this fleet has
        not run is tried on staging first, automatically; nobody changes a pin.
        """
        _require_operator(token, "update every agent's Hermes")
        ref = str((body or {}).get("hermes_ref") or "").strip() or None
        return _ensure_update({"all": True}, token, ref)

    # --- keeping agents up to date (FLOTTA-320) ----------------------------------

    @app.get("/api/updates")
    def updates_summary(token: Token | None = needs_read) -> Any:
        """Everything the platform's update card says: the newest Hermes, how
        many agents run it, what is under way, and the automatic switch."""
        _require_operator(token, "see the fleet's updates")
        from flotta import releases

        store = store_factory()
        try:
            return releases.summary(store)
        finally:
            store.close()

    @app.post("/api/updates", status_code=202)
    def update_all(token: Token | None = needs_write) -> Any:
        """Every agent onto the newest Hermes and flotta: tested on staging
        first, the operator's own agents next, then the clients'. Each agent
        only while it sleeps, backed up, checked, moved back if the check fails."""
        _require_operator(token, "update every agent")
        return _ensure_update({"all": True}, token)

    @app.delete("/api/updates")
    def stop_updates(token: Token | None = needs_write) -> Any:
        """Stop what is under way. An agent being moved right now finishes its
        move (or its move back): half an upgrade is worse than either."""
        _require_operator(token, "stop the fleet's update")
        from flotta import releases

        store = store_factory()
        try:
            return releases.stop(store, by=token.subject if token else None)
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/update", status_code=202)
    def update_one(box_id: str, token: Token | None = needs_write) -> Any:
        """This agent onto the newest Hermes and flotta, by the same safe path."""
        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            _refuse_custom(box, "a Hermes update (change its image instead)")
        finally:
            store.close()
        return _ensure_update({"boxes": [box.id]}, token)

    @app.get("/api/boxes/{box_id}/update")
    def read_update(box_id: str, token: Token | None = needs_read) -> Any:
        """This agent's update line from the store alone, for polling (FLOTTA-320).

        `/machine` asks Fly each time and must not be polled; this answers from
        what the agent was last seen running, which every finished upgrade
        records, so a page can watch an update without a call to Fly per look.
        """
        from flotta import releases

        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            _refuse_custom(box, "a Hermes update")
            return releases.agent_view(store, box, box.seen_image)
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/auto-update")
    def set_auto_update(
        box_id: str, body: dict[str, Any] | None = None, token: Token | None = needs_write
    ) -> Any:
        """This agent's own say on automatic updates: `on`, `off`, or `platform`."""
        from flotta import releases

        choice = str((body or {}).get("auto") or "").strip().lower()
        values = {"on": True, "off": False, "platform": None, "": None}
        if choice not in values:
            raise HTTPException(status_code=422, detail="auto is on, off or platform")
        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            _refuse_custom(box, "automatic Hermes updates")
            box = store.set_box_auto_update(box.id, values[choice])
            platform = releases.auto_on(store)
            return {
                "box_id": box.id,
                "auto": box.auto_update,
                "auto_platform": platform,
                "auto_effective": releases.follows_auto(box, platform),
            }
        finally:
            store.close()

    _fleet_writer = require(SCOPE_FLEET_WRITE)

    def _tester(request: Request, authorization: str | None = Header(default=None)) -> str:
        """Production's shared token, or the operator: who may test a Hermes here.

        The shared token (`FLOTTA_RELEASE_TEST_TOKEN`) is checked first and
        admits these two routes alone; it is not a fleet token, so production
        holds nothing that could touch staging's agents another way. Answers
        who asked, for the log.
        """
        from flotta import releases

        if releases.test_token_matches(authorization):
            return "production"
        token = _fleet_writer(request, authorization)
        _require_operator(token, "test a Hermes")
        return token.subject if token else "operator"

    needs_tester = Depends(_tester)

    @app.post("/api/hermes/tests", status_code=202)
    def start_hermes_test_route(
        body: dict[str, Any] | None = None, caller: str = needs_tester
    ) -> Any:
        """Try a Hermes on this fleet's test agents (FLOTTA-320): staging's job,
        asked by production before it builds a Hermes it has not run."""
        from dataclasses import asdict

        from flotta import releases

        ref = str((body or {}).get("hermes_ref") or "").strip()
        if not releases.valid_ref(ref):
            raise HTTPException(status_code=422, detail="hermes_ref must be a Hermes release tag")
        _log.info("hermes test of %s asked by %s", ref, caller)
        store = store_factory()
        try:
            test = releases.start_hermes_test(store, ref, store_factory=store_factory)
            return {"test": asdict(test)}
        finally:
            store.close()

    @app.get("/api/hermes/tests/{test_id}")
    def get_hermes_test_route(test_id: str, caller: str = needs_tester) -> Any:
        """How a Hermes test is going, for whoever may start one."""
        _log.debug("hermes test %s read by %s", test_id, caller)
        from dataclasses import asdict

        store = store_factory()
        try:
            test = store.get_hermes_test(test_id)
            if test is None:
                raise HTTPException(status_code=404, detail="no such test")
            return {"test": asdict(test)}
        finally:
            store.close()

    @app.get("/api/boxes")
    def list_boxes(all_: bool = False, token: Token | None = needs_read) -> Any:
        store = store_factory()
        try:
            boxes = _scoped_boxes(store, token)
            if not all_:
                # A stopped box is idle, not finished — hiding it would hide
                # the point of the fleet.
                boxes = [b for b in boxes if not is_terminal("box", b.status)]
            return _box_listing(store, boxes, token)
        finally:
            store.close()

    def _box_listing(store: Any, boxes: list[Any], token: Token | None) -> Any:
        """`boxes` as a list answers them, each with its newest task and spend."""
        # Each box's newest task and its total spend. Cost lives on tasks
        # (the formula measures start-to-verdict, meaningless across a
        # machine that spans months), so the list view has to sum it. The
        # direct-SQL version this replaces did `SUM(cost_estimate)`, and
        # dropping it silently turned every cost in the UI into a blank.
        summaries: dict[str, dict[str, Any]] = {}
        for box in boxes:
            tasks = store.list_tasks(box_id=box.id)
            costs = [t.cost_estimate for t in tasks if t.cost_estimate is not None]
            summaries[box.id] = {
                "latest_task": tasks[0].prompt if tasks else None,
                "task_count": len(tasks),
                # None rather than 0.0 when nothing is priced: a blank says
                # "no rate configured", a zero claims the box ran for free.
                "cost_estimate": sum(costs) if costs else None,
            }
        from flotta.provision import (
            box_sizes,
            fleet_model,
            model_changes,
            model_given_by_default,
            screen_changes,
            size_changes,
        )
        from flotta.rules import language_of

        ids = [b.id for b in boxes]
        metas = store.meta_for_boxes(ids)
        greetings = store.greetings_for_boxes(ids)
        models = store.models_for_boxes(ids)
        given = store.models_given(ids)
        changes = model_changes(store, ids)
        sizes = box_sizes(store, ids)
        resizes = size_changes(store, ids)
        screens = screen_changes(store, ids)
        default = fleet_model(store)
        default_given = model_given_by_default()
        approvers = store.client_approvers(ids)
        screen_drivers = store.client_screen_controllers(ids)
        quiet = store.next_steps_off(ids)
        rules = store.rules_for_boxes(ids)
        return {
            "boxes": [
                _for_reader(
                    {
                        **_box_dict(
                            b,
                            metas.get(b.id),
                            model=models.get(b.id),
                            fleet_model=default,
                            given=given.get(b.id) or default_given,
                            clients_answer_approvals=b.id in approvers,
                            client_screen_control=b.id in screen_drivers,
                            suggests_next_steps=b.id not in quiet,
                            language=language_of(rules.get(b.id)),
                            model_change=changes.get(b.id),
                            memory_mb=sizes.get(b.id),
                            size_change=resizes.get(b.id),
                            screen_change=screens.get(b.id),
                            greeting=greetings.get(b.id),
                        ),
                        **summaries[b.id],
                    },
                    token,
                )
                for b in boxes
            ]
        }

    @app.post("/api/boxes", status_code=201)
    def create_box_endpoint(body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Create a box. The API half of "create Agent B" being a button.

        Goes through `provision.create_box` rather than writing a row, for the
        same reason `DELETE` goes through `teardown_box`: the store must never
        claim a machine that was not provisioned. `create_box` also refuses to
        mint a second row for a machine another box already occupies — a guard
        that was unreachable until this endpoint existed to reach it.

        **Whose box (M11.5).** `org` and `client` in the body, each defaulting
        to the token's claim and then to the default org's default client — so
        a token minted for a client creates there without saying so, and every
        request that worked before still creates where it did. A token may
        create only where `admits_tenant` lets it act; anywhere else is the
        same 404 as a client that does not exist, so creation is not a way to
        learn another org's clients.
        """
        from fastapi.responses import JSONResponse

        from flotta.provision import (
            BoxNotRunning,
            BoxOccupied,
            ProvisionError,
            create_box,
        )
        from flotta.store import (
            DuplicateBoxError,
            InvalidBoxNameError,
            InvalidTenantError,
            box_label,
            validate_box_name,
        )

        name = str(body.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=422, detail="a box needs a name")
        # What runs in it (M17.1): Hermes unless the agency names its own image.
        runtime = str(body.get("runtime") or "hermes").strip()
        image = body.get("image")
        if image is not None and not isinstance(image, str):
            raise HTTPException(
                status_code=422, detail="image is a reference, like ghcr.io/org/agent:1.0"
            )

        # Here as well as in the store, and deliberately: the store is the
        # guarantee — it is what makes this true for the CLI too — while this
        # is the early exit. Without it a name that cannot work still costs a
        # `flyctl` probe (`_peek_for` runs before the row is reserved) and
        # comes back as a 409 about a duplicate, which is the wrong fix.
        org = str(body.get("org") or "").strip() or (token.org if token else None) or DEFAULT_ORG
        client = (
            str(body.get("client") or "").strip()
            or (token.client if token else None)
            or DEFAULT_CLIENT
        )
        try:
            name = validate_box_name(name)
            # The whole address, so a name too long for its client is a 422
            # here rather than after a probe.
            label = box_label(name, org=org, client=client)
        except (InvalidBoxNameError, InvalidTenantError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        nowhere = HTTPException(status_code=404, detail=f"org {org!r} has no client {client!r}")
        if token is not None and admits_tenant(token, org=org, client=client) is not None:
            raise nowhere
        tenant_store = store_factory()
        try:
            if tenant_store.get_client(org, client) is None:
                raise nowhere
            # Before the occupancy probe, which on Fly is a `flyctl` call: a
            # sign-up that is not approved yet costs nothing. The store refuses
            # the row too (M12.4); this is the early, honest answer.
            try:
                tenant_store.require_active_org(org)
            except OrgNotActiveError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            # The same early answer for an org at its limit on agents: the
            # store refuses the row as well, under its guard (FLOTTA-183).
            tenant_store.require_room(org, "agents")
            # And for an image the org may not run, or a custom agent asked for
            # what only Hermes has: before a name or a probe is spent.
            from flotta.provision import check_custom_request
            from flotta.store import InvalidBoxMetaError as _BadMeta

            try:
                image = check_custom_request(
                    runtime,
                    image,
                    store=tenant_store,
                    org=org,
                    screen=bool(body.get("screen")),
                    instructions=(str(body.get("instructions") or "").strip() or None),
                    model=(str(body.get("model") or "").strip() or None),
                )
            except _BadMeta as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            tenant_store.close()

        # What makes this agent different from the fleet default. Absent means
        # "the fleet decides", which is the common case and stays a one-field
        # request.
        raw_volume = body.get("volume_gb")
        volume_gb: int | None = None
        if raw_volume not in (None, ""):
            try:
                volume_gb = int(raw_volume)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=422, detail=f"volume_gb must be a whole number, got {raw_volume!r}"
                ) from exc
            if volume_gb <= 0:
                raise HTTPException(
                    status_code=422, detail=f"volume_gb must be at least 1, got {volume_gb}"
                )
        region = (str(body.get("region") or "")).strip() or None
        # Its size, which only an owner chooses (FLOTTA-157): absent is the
        # fleet's default, which anyone who may create may have.
        memory_mb: int | None = None
        if body.get("memory_mb") is not None:
            memory_mb = _checked_memory(body.get("memory_mb"))
            _require_owner(token, "choose an agent's size")
        # A screen (FLOTTA-208), which anyone who may create may choose: it
        # makes the agent the screen's minimum when no size is named, so a
        # member gets a working screen without naming a size. A named size
        # below the minimum is refused here, before a name is spent.
        screen = _checked_screen(body["screen"]) if body.get("screen") is not None else False
        if screen and memory_mb is not None:
            from flotta.provision import ScreenTooSmall, check_screen_size

            try:
                check_screen_size(memory_mb)
            except ScreenTooSmall as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

        # Who the agent is. Validated here for the early exit and again in the
        # store for the guarantee; a description that cannot be stored must
        # refuse before a name is spent.
        from flotta.store import InvalidBoxMetaError, validate_box_meta

        try:
            display_name, description, instructions = validate_box_meta(
                body.get("display_name"), body.get("description"), body.get("instructions")
            )
        except InvalidBoxMetaError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        # Which model, if not the fleet's. Checked before a name is spent: a
        # typo here is an agent that answers every turn with "model not found".
        model = _checked_model(body.get("model"))

        # What it was made from, and the rules it starts with (FLOTTA-249,
        # FLOTTA-251). Both refused here, before a name or a provision is spent.
        from flotta.rules import RulesError, parse_rules
        from flotta.store import validate_template

        try:
            template = validate_template(body.get("template"))
        except InvalidBoxMetaError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        rules = None
        if body.get("rules") is not None:
            try:
                rules = parse_rules(body["rules"])
            except RulesError as exc:
                raise HTTPException(status_code=422, detail=f"rules: {exc}") from exc
            if rules.empty:
                rules = None
            elif runtime == "custom":
                raise HTTPException(
                    status_code=422,
                    detail="rules are for Hermes agents only: its own image decides what it may do",
                )
        by = token.subject if token is not None else "operator"

        if background:
            return _create_in_background(
                name,
                token=token,
                template=template,
                rules=rules,
                by=by,
                org=org,
                client=client,
                label=label,
                volume_gb=volume_gb,
                region=region,
                memory_mb=memory_mb,
                display_name=display_name,
                description=description,
                instructions=instructions,
                model=model,
                screen=screen,
                runtime=runtime,
                image=image,
            )

        store = store_factory()
        try:
            try:
                result = create_box(
                    name,
                    store=store,
                    org=org,
                    client=client,
                    volume_gb=volume_gb,
                    region=region,
                    memory_mb=memory_mb,
                    display_name=display_name,
                    description=description,
                    instructions=instructions,
                    model=model,
                    screen=screen,
                    runtime=runtime,
                    image=image,
                    template=template,
                    rules=rules,
                    by=by,
                )
            except DuplicateBoxError as exc:
                # A name still held by an existing box. Since teardown releases
                # a destroyed agent's name, this now means a *live* one — which
                # is a conflict the caller can act on, not the bare 500 an
                # uncaught IntegrityError used to produce.
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except BoxOccupied as exc:
                # The only create failure that is genuinely a *conflict*: the
                # machine is taken, and the caller can act on that.
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except BoxNotRunning as exc:
                # A box **was** created, and the row says `stopped`. Answering
                # with an error would tell the caller nothing was made while a
                # machine sits there costing disk — and they would not even
                # learn its id, so they could neither start it nor destroy it.
                # That is how an orphan machine bills against an account nobody
                # is watching, which this repo has done once already.
                #
                # 201 with the box, plus a warning saying it is not up.
                box = _scoped_box(store, token, exc.box_id)
                return JSONResponse(
                    {
                        "box": _box_dict(box),
                        "box_id": exc.box_id,
                        "endpoint": exc.endpoint,
                        "warning": str(exc),
                    },
                    status_code=201,
                )
            except ProvisionError as exc:
                # Everything else is the substrate failing, not the caller
                # asking for something impossible. 502 matches DELETE, which
                # already reports a failed teardown that way.
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            box = _scoped_box(store, token, result["box_id"])
            return {"box": _with_meta(store, box), **result}
        finally:
            store.close()

    def _create_in_background(
        name: str,
        *,
        token: Token | None,
        org: str,
        client: str,
        label: str,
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
        rules: Any = None,
        by: str | None = None,
    ) -> Any:
        """Reserve the row, answer, and provision afterwards.

        Provisioning is an app, a volume, a machine and a boot — minutes on a
        cold path. Held open as one request it outlives the proxy in front of
        it: Railway answered `502 Application failed to respond` while the work
        carried on, so the caller was told it had failed and a machine appeared
        anyway.

        Worse, the request being cancelled took `create_box` with it, leaving a
        row at `provisioning` with no endpoint and a real machine nothing could
        address. The reconcile loop closes those now, but not creating them is
        better than sweeping them up.

        So: `202`, the box id, and a row to poll. The work runs on the event
        loop's own task, which no client disconnect can cancel.
        """
        from fastapi.responses import JSONResponse

        from flotta.backend import UnknownBackendError
        from flotta.provision import _default_backend, create_box, reserve_box
        from flotta.store import DuplicateBoxError

        store = store_factory()
        try:
            try:
                impl = _default_backend()
            except UnknownBackendError as exc:
                # Checked at start; this is the variable changing underneath.
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            # By address: that is what the Fly app is named after.
            probe = _peek_for(impl, label)
            occupied = _occupant(store, token, probe) if probe else None
            if occupied:
                raise HTTPException(status_code=409, detail=occupied)
            try:
                box = reserve_box(
                    name,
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
            except DuplicateBoxError as exc:
                # A *live* box holds the name — a destroyed one no longer does,
                # because teardown releases it.
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except (LimitReachedError, CustomImagesOffError):
                raise  # 402 or 403, from their handlers: not a conflict over the name
            except Exception as exc:
                raise HTTPException(
                    status_code=409,
                    detail=f"cannot create a box named {name!r}: {exc}",
                ) from exc
            # This row goes straight into the app's sidebar without waiting
            # for a poll, so it has to carry the display name or the agent
            # shows up under its address for five seconds.
            payload = {"box": _with_meta(store, box), "box_id": box.id, "status": box.status}
            if rules is not None:
                # Said so a caller can tell a Flotta that took its rules from an
                # older one that ignored the field. They are written while the
                # agent is being created, and are its rules only once it is up:
                # `GET /api/boxes/{id}/rules` then has them, or its timeline
                # has `rules_write_failed`.
                payload["rules"] = "writing"
        finally:
            store.close()

        def provision() -> None:
            inner = store_factory()
            try:
                create_box(
                    name,
                    store=inner,
                    box=box,
                    volume_gb=volume_gb,
                    region=region,
                    memory_mb=memory_mb,
                    rules=rules,
                    by=by,
                )
            except Exception as exc:  # noqa: BLE001
                # `create_box` already records the failure against the row;
                # this only stops a stray exception ending the thread in
                # silence.
                _log.warning("provisioning %s failed: %s: %s", name, type(exc).__name__, exc)
            finally:
                inner.close()

        # A thread rather than an asyncio task: this endpoint is a sync `def`,
        # so FastAPI runs it in a threadpool where there is no running loop and
        # `create_task` raises. Capturing the loop at startup would work and is
        # more machinery than the job needs — `create_box` is blocking
        # subprocess work from end to end, so it belongs on a thread either
        # way.
        #
        # If the process dies mid-provision the row is left at `provisioning`
        # with a machine possibly created. That is not ignored: `reconcile_boxes`
        # sweeps exactly that, which is why it was built alongside this.
        worker = threading.Thread(target=provision, name=f"provision-{label}", daemon=True)
        _provisioning.add(worker)
        worker.start()

        return JSONResponse(payload, status_code=202)

    @app.get("/api/boxes/{box_id}")
    def get_box(box_id: str, token: Token | None = needs_read) -> Any:
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            # Only on the single-box read, never the list: it is one query per
            # box, and the list is the hot path that renders the sidebar on a
            # timer. The one consumer — deciding whether to resume a
            # conversation or start a fresh one — is opening a single agent.
            return {
                "box": _for_reader(
                    {
                        **_with_meta(store, box),
                        "instructions_changed_at": _epoch(store.instructions_changed_at(box.id)),
                    },
                    token,
                ),
                "tasks": [_task_dict(t) for t in store.list_tasks(box_id=box.id)],
            }
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/meta")
    def set_meta(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Rename or re-describe an agent. The address never changes.

        **Instructions are deliberately not editable here.** The store row is
        the *record* of what the agent was seeded with; the copy it reads is
        `SOUL.md` on its own volume, which the entrypoint writes once and never
        touches again. Editing the record after creation would make it lie
        about what the agent runs. Changing a live agent's instructions means
        reaching the volume, and that is a separate verb with a restart or an
        exec behind it — not a field on this endpoint.

        **A full replace, not a merge.** Omitting `display_name` or
        `description` clears it. The app always sends both; a CLI `flotta
        meta` would have to as well. Chosen because "PUT the whole identity"
        has one meaning and "PATCH some of it" has several — and the store's
        `test_meta_is_replaced_not_merged` pins it.
        """
        from flotta.store import InvalidBoxMetaError

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            current = store.meta_for_box(box.id)
            try:
                store.set_box_meta(
                    box.id,
                    display_name=body.get("display_name"),
                    description=body.get("description"),
                    instructions=current.instructions if current else None,
                )
            except InvalidBoxMetaError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return {"box": _with_meta(store, box)}
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/greeting")
    def set_greeting(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """How an agent opens a conversation nobody has spoken in yet
        (FLOTTA-279): `welcome`, in the agent's voice, and `starters`, up to
        three one-line prompts to begin from.

        **Kept for a front end to draw, never sent to the agent.** So it shows
        before the agent is awake, costs no model call, and is the same for an
        agency's own image as for Flotta's agent. What the agent is told is
        its instructions, which this does not touch.

        **A full replace**, as `PUT …/meta` is: leaving `welcome` out clears
        it, and so does leaving out `starters`.
        """
        from flotta.store import InvalidBoxMetaError

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            try:
                store.set_box_greeting(
                    box.id, welcome=body.get("welcome"), starters=body.get("starters")
                )
            except InvalidBoxMetaError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return {"box": _with_meta(store, box)}
        finally:
            store.close()

    # -- an agent's tools (FLOTTA-284, `flotta.agent_tools`) --------------------
    #
    # Prepared tasks an agency gives an agent. Kept here and sent by nobody: a
    # front end lists them to whoever may talk to the agent and writes the
    # message. Not the tools an agent calls, which are MCP connections.

    def _tool_view(tool: Any, token: Token | None) -> dict[str, Any]:
        """A tool as a caller reads it. Where it came from is the agency's to know."""
        view = {
            "id": tool.id,
            "box_id": tool.box_id,
            "name": tool.name,
            "description": tool.description,
            "icon": tool.icon,
            "prompt": tool.prompt,
            "fields": tool.fields,
        }
        if token is None or token.allows(SCOPE_FLEET_WRITE):
            view["topic_id"] = tool.topic_id
            view["updated_at"] = tool.updated_at
        return view

    def _sees_tools(token: Token | None) -> bool:
        """Anyone but a client's viewer, who cannot talk to an agent: a tool is
        a way to ask one, so a viewer is shown none."""
        return not _portal_reader(token)

    @app.get("/api/tools")
    def list_tools(token: Token | None = needs_read) -> Any:
        """Every tool of the agents the caller may see: its org's, or its
        client's. For a front end's home, in one read. A client's viewer, who
        cannot talk to an agent, is answered none."""
        if not _sees_tools(token):
            return {"tools": []}
        store = store_factory()
        try:
            boxes = [b for b in _scoped_boxes(store, token) if not is_terminal("box", b.status)]
            tools = store.tools_of([b.id for b in boxes])
            return {"tools": [_tool_view(t, token) for t in tools]}
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/tools")
    def list_box_tools(box_id: str, token: Token | None = needs_read) -> Any:
        """One agent's tools, in the order they were made."""
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            if not _sees_tools(token):
                return {"tools": []}
            return {"tools": [_tool_view(t, token) for t in store.tools_of([box.id])]}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/tools", status_code=201)
    def add_box_tool(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Give an agent a tool: `{"name", "description", "icon", "prompt",
        "fields", "topic_id"}` (`flotta.agent_tools.checked`). The agency's own
        people's. At most `agent_tools.MAX_TOOLS` an agent: one more is a 409."""
        from flotta import agent_tools
        from flotta.store import ToolLimitError

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            if is_terminal("box", box.status):
                raise HTTPException(status_code=409, detail=f"box {box.name!r} is {box.status}")
            try:
                tool = store.add_tool(
                    box.id, agent_tools.checked(body), limit=agent_tools.MAX_TOOLS
                )
            except agent_tools.InvalidTool as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except ToolLimitError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event(
                "box",
                box.id,
                "tool_added",
                {"tool": tool.id, "name": tool.name, "by": token.subject if token else "operator"},
            )
            return {"tool": _tool_view(tool, token)}
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/tools/{tool_id}")
    def put_box_tool(
        box_id: str, tool_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Replace one of an agent's tools whole. A tool of another agent is a 404."""
        from flotta import agent_tools

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            try:
                tool = store.update_tool(box.id, tool_id, agent_tools.checked(body))
            except agent_tools.InvalidTool as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if tool is None:
                raise HTTPException(status_code=404, detail=f"no tool {tool_id!r}")
            store.add_event(
                "box",
                box.id,
                "tool_changed",
                {"tool": tool.id, "name": tool.name, "by": token.subject if token else "operator"},
            )
            return {"tool": _tool_view(tool, token)}
        finally:
            store.close()

    @app.delete("/api/boxes/{box_id}/tools/{tool_id}")
    def delete_box_tool(box_id: str, tool_id: str, token: Token | None = needs_write) -> Any:
        """Take a tool away from an agent. A tool of another agent is a 404."""
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            tool = store.get_tool(box.id, tool_id)
            if tool is None or not store.remove_tool(box.id, tool_id):
                raise HTTPException(status_code=404, detail=f"no tool {tool_id!r}")
            store.add_event(
                "box",
                box.id,
                "tool_removed",
                {"tool": tool.id, "name": tool.name, "by": token.subject if token else "operator"},
            )
            return {"removed": tool.id}
        finally:
            store.close()

    # -- embeds (FLOTTA-288, `flotta.embed`) -----------------------------------
    #
    # An agency puts one of its agents on a client's website. These routes are
    # the agency's: its settings, key, sites and what visitors said. The routes
    # a visitor's widget reaches are the embed service's (`flotta.embed.public`),
    # never this process's. A client's people manage no embed: a 403 once the
    # box is theirs to see, the tenant 404 otherwise.

    def _embed_box(store: Any, token: Token | None, box_id: str) -> Any:
        box = _scoped_box(store, token, box_id)
        if token is not None and (token.client is not None or subject_box(token.subject)):
            raise HTTPException(status_code=403, detail="an embed is managed by the agency")
        return box

    def _embed_view(store: Any, box: Any) -> dict[str, Any]:
        from flotta.embed.config import DEFAULT_ACCENT, effective_caps, resolve_retention_days
        from flotta.embed.runtime import rules_said
        from flotta.settings import layered

        embed = store.embed_for_box(box.id)
        org = store.get_org(box.org)
        caps = effective_caps(org.embed_caps if org is not None else None)
        key = store.embed_key(box.id)
        meta = store.meta_for_box(box.id)
        enabled = embed is not None and embed.enabled
        serving = enabled and store.embed_serving(box)
        badge = embed.badge if embed is not None else True
        return {
            "box_id": box.id,
            "exists": embed is not None,
            "enabled": enabled,
            # Before it exists, what it would start with: the agent's
            # instructions as Flotta last wrote them, for the agency to edit.
            "public_prompt": (
                embed.public_prompt
                if embed is not None
                else ((meta.instructions if meta is not None else None) or "")
            ),
            "greeting": embed.greeting if embed is not None else "",
            "starters": list(embed.starters) if embed is not None else [],
            "title": embed.title if embed is not None else _embed_title(box, meta),
            "accent": embed.accent if embed is not None else DEFAULT_ACCENT,
            "position": embed.position if embed is not None else "right",
            "badge": badge,
            "badge_locked": bool(caps["badge_locked"]),
            "badge_shown": bool(caps["badge_locked"]) or badge,
            "key": key.public_key if key is not None else None,
            "key_created_at": key.created_at if key is not None else None,
            "origins": store.embed_origins(box.id) if embed is not None else [],
            "serving": serving,
            # On, and refused by the plan: kept, never deleted, until the plan
            # has room again (FLOTTA-288's "oldest keep serving").
            "paused_by_plan": enabled and not serving,
            "caps": caps,
            "created_at": embed.created_at if embed is not None else None,
            "updated_at": embed.updated_at if embed is not None else None,
            # The Embed tab's (FLOTTA-293): today since midnight UTC, when the
            # daily cap resets; how long conversations are kept; and Flotta's
            # rules as the agency reads them, with actions if it has any on.
            "today": _embed_today(store, box.id),
            "retention_days": resolve_retention_days(layered(store)),
            "rules": rules_said(
                actions=embed is not None and bool(store.embed_actions(box.id, enabled_only=True))
            ),
        }

    def _embed_today(store: Any, box_id: str) -> dict[str, Any]:
        now = datetime.now(UTC)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return {
            **store.embed_day(box_id, midnight),
            "since": midnight.isoformat(),
            "resets_at": (midnight + timedelta(days=1)).isoformat(),
        }

    def _embed_title(box: Any, meta: Any) -> str:
        from flotta.embed.config import TITLE_MAX

        name = (meta.display_name if meta is not None else None) or box.name.split("--")[0]
        return name[:TITLE_MAX]

    def _embed_conversation_view(conversation: Any) -> dict[str, Any]:
        # Never `address_hash`: it is the store's, for rate limits.
        return {
            "id": conversation.id,
            "visitor_id": conversation.visitor_id,
            "origin": conversation.origin,
            "page_url": conversation.page_url,
            "started_at": conversation.started_at,
            "last_at": conversation.last_at,
            "turns": conversation.turn_count,
        }

    @app.get("/api/boxes/{box_id}/embed")
    def get_box_embed(box_id: str, token: Token | None = needs_read) -> Any:
        """An agent's embed: its settings, key, sites, and whether it is serving."""
        store = store_factory()
        try:
            return {"embed": _embed_view(store, _embed_box(store, token, box_id))}
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/embed")
    def put_box_embed(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Change an agent's embed: `{"enabled": true, "title": "...", ...}`.

        A setting left out is kept (`flotta.embed.config.checked_changes`).
        Turning it on is counted against the org's `embeds` limit, a 402 when
        there is no room (or no limit set, except for the default org), and
        gives it its first key.
        """
        from flotta.embed.config import InvalidEmbed, checked_changes

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            if is_terminal("box", box.status):
                raise HTTPException(status_code=409, detail=f"box {box.name!r} is {box.status}")
            try:
                changes = checked_changes(body)
            except InvalidEmbed as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            before = store.embed_for_box(box.id)
            meta = store.meta_for_box(box.id)
            if before is None and "title" not in changes:
                changes["title"] = _embed_title(box, meta)
            embed = store.put_embed(
                box.id,
                changes,
                default_prompt=(meta.instructions if meta is not None else None) or "",
            )
            was = before is not None and before.enabled
            kind = (
                "embed_enabled"
                if embed.enabled and not was
                else "embed_disabled"
                if was and not embed.enabled
                else "embed_changed"
            )
            store.add_event(
                "box",
                box.id,
                kind,
                {"by": token.subject if token else "operator", "fields": sorted(changes)},
            )
            return {"embed": _embed_view(store, box)}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/embed/keys")
    def rotate_box_embed_key(box_id: str, token: Token | None = needs_write) -> Any:
        """A new public key for an agent's embed. The old snippet stops working
        at once: every page still naming the old key is refused."""
        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            if is_terminal("box", box.status):
                raise HTTPException(status_code=409, detail=f"box {box.name!r} is {box.status}")
            try:
                key = store.rotate_embed_key(box.id)
            except UnknownEntityError as exc:
                raise HTTPException(
                    status_code=409, detail="this agent has no embed yet; turn it on first"
                ) from exc
            store.add_event(
                "box", box.id, "embed_key_rotated", {"by": token.subject if token else "operator"}
            )
            return {"key": key.public_key, "key_created_at": key.created_at}
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/embed/origins")
    def put_box_embed_origins(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Replace the sites an agent's embed may be shown on:
        `{"origins": ["https://www.example.com"]}`. Exact scheme, host and
        port; https, except http://localhost and http://127.0.0.1.

        `"expected"`, optional, is the list the caller read: if the sites are
        no longer those, nothing changes and the answer is 409 with
        `origins` as they are now (FLOTTA-293), so two people changing the
        list at once never write back what the other removed."""
        from fastapi.responses import JSONResponse

        from flotta.embed.config import InvalidEmbed, checked_origins
        from flotta.store import EmbedOriginsChanged

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            if is_terminal("box", box.status):
                raise HTTPException(status_code=409, detail=f"box {box.name!r} is {box.status}")
            try:
                origins = checked_origins(body.get("origins"))
            except InvalidEmbed as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            expected = body.get("expected")
            if expected is not None and not (
                isinstance(expected, list) and all(isinstance(o, str) for o in expected)
            ):
                raise HTTPException(status_code=422, detail="expected is a list of sites")
            try:
                kept = store.set_embed_origins(box.id, origins, expected=expected)
            except UnknownEntityError as exc:
                raise HTTPException(
                    status_code=409, detail="this agent has no embed yet; turn it on first"
                ) from exc
            except EmbedOriginsChanged as exc:
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": "the sites changed since they were read",
                        "code": "origins_changed",
                        "origins": exc.origins,
                    },
                )
            store.add_event(
                "box",
                box.id,
                "embed_origins_set",
                {"by": token.subject if token else "operator", "count": len(kept)},
            )
            return {"origins": kept}
        finally:
            store.close()

    def _when(name: str, raw: str | None) -> datetime | None:
        """An ISO 8601 instant from a query, in UTC (UTC if it names no zone).

        A `+` sent unencoded arrives as a space, so a space before an offset
        is read as the `+` it was. A time whose offset carries it past the
        first or last representable instant is refused like any bad time,
        rather than failing later in the store.
        """
        if raw is None or raw == "":
            return None
        text = re.sub(r" (\d{2}:?\d{2})$", r"+\1", raw)
        try:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
        except (ValueError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail=f"{name} is an ISO 8601 time") from exc

    @app.get("/api/boxes/{box_id}/embed/conversations")
    def list_box_embed_conversations(
        box_id: str,
        limit: int = 25,
        before: str | None = None,
        since: str | None = None,
        until: str | None = None,
        status: str | None = None,
        actions: bool = False,
        token: Token | None = needs_read,
    ) -> Any:
        """What visitors said to an agent's embed, most recently active first.
        `before` is the last id of the page shown; `next` is the next page's.

        Filtered (FLOTTA-297) by when it was last active (`since` inclusive,
        `until` exclusive, ISO 8601), its `status`, and `actions=true` for
        only those that called an action; `total` is how many the filters hold."""
        from flotta.store import EMBED_CONVERSATION_STATUSES

        if not 1 <= limit <= 100:
            raise HTTPException(status_code=422, detail="limit is 1 to 100")
        if status is not None and status not in EMBED_CONVERSATION_STATUSES:
            raise HTTPException(
                status_code=422,
                detail=f"status is one of {', '.join(EMBED_CONVERSATION_STATUSES)}",
            )
        start, end = _when("since", since), _when("until", until)
        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            filters = {"since": start, "until": end, "status": status, "with_actions": actions}
            found = store.embed_conversations(box.id, limit=limit, before=before, **filters)
            # What the list shows of each (FLOTTA-293): the visitor's first and
            # latest question, a status from its turns, and what it cost.
            said = store.embed_conversation_summaries(box.id, [c.id for c in found])
            return {
                "conversations": [
                    {**_embed_conversation_view(c), **said.get(c.id, {})} for c in found
                ],
                "next": found[-1].id if len(found) == limit else None,
                "total": store.count_embed_conversations(box.id, **filters),
            }
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/embed/conversations/{conversation_id}")
    def get_box_embed_conversation(
        box_id: str, conversation_id: str, token: Token | None = needs_read
    ) -> Any:
        """One visitor conversation and its messages. Another agent's is a 404."""
        from flotta.embed.actions import run_json

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            conversation = store.embed_conversation(box.id, conversation_id)
            if conversation is None:
                raise HTTPException(status_code=404, detail=f"no conversation {conversation_id!r}")
            turns = store.embed_turns_of(box.id, conversation.id)
            # From the ledger as it stands, so a turn that just ended shows its
            # cost before it is settled onto the turn (FLOTTA-289).
            used = store.embed_turn_usage([t.id for t in turns])
            turn_views = [
                {
                    "id": t.id,
                    "status": t.status,
                    "error_code": t.error_code,
                    "enqueued_at": t.enqueued_at,
                    "started_at": t.started_at,
                    "finished_at": t.finished_at,
                    "calls": used.get(t.id, {}).get("calls", 0),
                    "tokens_in": used.get(t.id, {}).get("tokens_in", 0),
                    "tokens_out": used.get(t.id, {}).get("tokens_out", 0),
                    "cost_eur_nano": used.get(t.id, {}).get("cost_eur_nano", 0),
                }
                for t in turns
            ]
            costs = [v["cost_eur_nano"] for v in turn_views]
            return {
                "conversation": _embed_conversation_view(conversation),
                "messages": [
                    {
                        "id": m.id,
                        "role": m.role,
                        "text": m.text,
                        "citations": m.citations,
                        "created_at": m.created_at,
                        "turn_id": m.turn_id,
                        "interrupted": m.interrupted,
                    }
                    for m in store.embed_messages(box.id, conversation.id)
                ],
                "turns": turn_views,
                # `None` when a call had no price, so a sum is never short.
                "cost_eur_nano": None if None in costs else sum(costs),
                # What its actions did, oldest first, as the audit log keeps
                # it: never a secret (FLOTTA-297).
                "action_runs": [
                    run_json(r)
                    for r in reversed(
                        store.embed_action_runs(box.id, conversation_id=conversation.id, limit=500)
                    )
                ],
            }
        finally:
            store.close()

    # An embed's skills (FLOTTA-289, `flotta.embed.skills`): the text a
    # visitor's turn is given, kept in the store so the embed service never
    # wakes a machine. Imported from the agent, or written by the agency.

    @app.get("/api/boxes/{box_id}/embed/skills")
    def list_box_embed_skills(box_id: str, token: Token | None = needs_read) -> Any:
        """The instruction-only skills an agent's embed answers with."""
        from flotta.embed.skills import MAX_SKILLS, skill_json

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            return {
                "skills": [skill_json(k) for k in store.embed_skills(box.id)],
                "max": MAX_SKILLS,
            }
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/embed/skills/import")
    def import_box_embed_skills(box_id: str, token: Token | None = needs_write) -> Any:
        """Read the agent's own skills off its machine and keep the ones that
        are text alone. Wakes the agent. Answers `{skills, imported, excluded}`:
        `excluded` names each skill that runs code or uses the machine's tools,
        and why; a skill the agency wrote or edited keeps its text."""
        from flotta.embed.skills import MAX_SKILLS, classify, skill_json
        from flotta.provision import OrgSuspended, ProvisionError, read_agent_skills
        from flotta.store import ToolLimitError

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            if is_terminal("box", box.status):
                raise HTTPException(status_code=409, detail=f"box {box.name!r} is {box.status}")
            try:
                listed = read_agent_skills(box.id, store=store)
            except OrgSuspended as exc:
                raise HTTPException(status_code=402, detail=str(exc)) from exc
            except ProvisionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            kept, excluded = classify(listed)
            fresh = {k.name for k in kept}
            existing = {k.name: k for k in store.embed_skills(box.id)}
            for name, skill in existing.items():
                if skill.source == "agent" and name not in fresh:
                    store.remove_embed_skill(box.id, name)
            imported: list[str] = []
            for skill in kept:
                held = existing.get(skill.name)
                if held is not None and held.source == "agency":
                    excluded.append(
                        {"name": skill.name, "reason": "the agency's own version is kept"}
                    )
                    continue
                try:
                    store.put_embed_skill(
                        box.id,
                        skill.name,
                        description=skill.description,
                        instructions=skill.instructions,
                        source="agent",
                        limit=MAX_SKILLS,
                    )
                except ToolLimitError:
                    excluded.append(
                        {"name": skill.name, "reason": f"an embed keeps at most {MAX_SKILLS}"}
                    )
                    continue
                imported.append(skill.name)
            store.add_event(
                "box",
                box.id,
                "embed_skills_imported",
                {
                    "by": token.subject if token else "operator",
                    "imported": len(imported),
                    "excluded": len(excluded),
                },
            )
            return {
                "skills": [skill_json(k) for k in store.embed_skills(box.id)],
                "imported": imported,
                "excluded": excluded,
            }
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/embed/skills/{name}")
    def put_box_embed_skill(
        box_id: str, name: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Write one skill: `{description?, instructions}`. Text only: a code
        block to run is refused. It becomes the agency's, and an import keeps it."""
        from flotta.embed.skills import MAX_SKILLS, InvalidSkill, checked_skill, skill_json
        from flotta.store import ToolLimitError

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            if is_terminal("box", box.status):
                raise HTTPException(status_code=409, detail=f"box {box.name!r} is {box.status}")
            try:
                skill = checked_skill(name, body)
            except InvalidSkill as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            try:
                saved = store.put_embed_skill(
                    box.id,
                    skill.name,
                    description=skill.description,
                    instructions=skill.instructions,
                    source="agency",
                    limit=MAX_SKILLS,
                )
            except ToolLimitError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event(
                "box",
                box.id,
                "embed_skill_set",
                {"by": token.subject if token else "operator", "name": saved.name},
            )
            return skill_json(saved)
        finally:
            store.close()

    @app.delete("/api/boxes/{box_id}/embed/skills/{name}")
    def delete_box_embed_skill(box_id: str, name: str, token: Token | None = needs_write) -> Any:
        """Stop giving visitors' turns this skill. The agent's own is untouched."""
        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            if not store.remove_embed_skill(box.id, name):
                raise HTTPException(status_code=404, detail=f"no skill {name!r}")
            store.add_event(
                "box",
                box.id,
                "embed_skill_removed",
                {"by": token.subject if token else "operator", "name": name},
            )
            return {"deleted": name}
        finally:
            store.close()

    # An embed's actions (FLOTTA-296, `flotta.embed.actions`): what the agent
    # may do for a visitor, a signed webhook or a connector's write tool. Run
    # by the embed service during a turn; here, only set up and tested.

    def _actions_allow_local() -> bool:
        from flotta.alerts import allow_local_webhooks

        return allow_local_webhooks(keyless=not key, env=dict(os.environ))

    def _action(store: Any, box: Any, name: str) -> Any:
        found = store.embed_action(box.id, name)
        if found is None:
            raise HTTPException(status_code=404, detail=f"no action {name!r}")
        return found

    def _check_connector(store: Any, box: Any, server: str | None, tool: str | None) -> None:
        from flotta.embed.actions import connector_problem
        from flotta.settings import layered

        problem = connector_problem(store, box, server or "", tool or "", layered(store))
        if problem is not None:
            raise HTTPException(status_code=422, detail=problem)

    @app.get("/api/boxes/{box_id}/embed/actions")
    def list_box_embed_actions(box_id: str, token: Token | None = needs_read) -> Any:
        """An embed's actions, and how many its plan allows. For the Actions
        list (FLOTTA-297): each one's visitor `calls_24h` and `last_run`, and
        the embed's `calls_24h` against its `calls_day` and `calls_conversation`
        caps."""
        from flotta.embed.actions import action_json, run_json
        from flotta.embed.config import effective_caps

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            org = store.get_org(box.org)
            caps = effective_caps(org.embed_caps if org is not None else None)
            total, each = store.embed_action_activity(box.id)

            def listed(a: Any) -> dict[str, Any]:
                seen = each.get(a.id, {})
                last = seen.get("last_run")
                return {
                    **action_json(a),
                    "calls_24h": seen.get("calls_24h", 0),
                    "last_run": run_json(last) if last is not None else None,
                }

            return {
                "actions": [listed(a) for a in store.embed_actions(box.id)],
                "max": caps["actions"],
                "calls_24h": total,
                "calls_day": caps["action_calls_day"],
                "calls_conversation": caps["action_calls_conversation"],
            }
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/embed/actions", status_code=201)
    def create_box_embed_action(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """A new action: `{name, title?, description, schema, target, enabled?}`,
        `target` being `{kind: webhook, url}` or `{kind: connector, server,
        tool}`. A webhook's signing `secret` is in this answer and no other,
        but `rotate-secret`'s."""
        from flotta.embed.actions import (
            InvalidAction,
            action_json,
            checked_action,
            new_secret,
            secret_context,
        )
        from flotta.embed.config import effective_caps
        from flotta.store import EmbedActionExists, ToolLimitError, new_embed_action_id

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            if is_terminal("box", box.status):
                raise HTTPException(status_code=409, detail=f"box {box.name!r} is {box.status}")
            try:
                given = checked_action(body, allow_local=_actions_allow_local())
            except InvalidAction as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if given.target_kind == "connector":
                _check_connector(store, box, given.server, given.tool)
            org = store.get_org(box.org)
            caps = effective_caps(org.embed_caps if org is not None else None)
            # A webhook's secret is sealed under the action's id before the
            # action is stored, and stored with it: a visitor's turn never
            # finds the action without one.
            action_id = new_embed_action_id()
            secret = sealed = None
            if given.target_kind == "webhook":
                secret = new_secret()
                sealed = _seal(secret, secret_context(box.id, action_id))
            try:
                action = store.create_embed_action(
                    box.id,
                    action_id=action_id,
                    secret=sealed,
                    name=given.name,
                    title=given.title,
                    description=given.description,
                    schema=given.schema,
                    target_kind=given.target_kind,
                    url=given.url,
                    server=given.server,
                    tool=given.tool,
                    enabled=given.enabled,
                    limit=int(caps["actions"]),
                )
            except EmbedActionExists as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ToolLimitError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            answer = action_json(action)
            if secret is not None:
                answer = {**answer, "secret": secret}
            store.add_event(
                "box",
                box.id,
                "embed_action_created",
                {
                    "by": token.subject if token else "operator",
                    "name": action.name,
                    "kind": action.target_kind,
                },
            )
            return answer
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/embed/actions/{name}")
    def get_box_embed_action(box_id: str, name: str, token: Token | None = needs_read) -> Any:
        from flotta.embed.actions import action_json

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            return action_json(_action(store, box, name))
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/embed/actions/{name}")
    def put_box_embed_action(
        box_id: str, name: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Change an action's title, description, fields, target or `enabled`.
        Its name and kind stay; a disabled one is kept and offered to nobody."""
        from flotta.embed.actions import InvalidAction, action_json, checked_changes

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            current = _action(store, box, name)
            try:
                changes = checked_changes(body, current, allow_local=_actions_allow_local())
            except InvalidAction as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if current.target_kind == "connector" and (
                "server" in changes or "tool" in changes or changes.get("enabled")
            ):
                _check_connector(
                    store,
                    box,
                    changes.get("server", current.server),
                    changes.get("tool", current.tool),
                )
            updated = store.update_embed_action(box.id, name, changes) if changes else current
            if updated is None:
                raise HTTPException(status_code=404, detail=f"no action {name!r}")
            store.add_event(
                "box",
                box.id,
                "embed_action_changed",
                {
                    "by": token.subject if token else "operator",
                    "name": name,
                    "fields": sorted(changes),
                },
            )
            return action_json(updated)
        finally:
            store.close()

    @app.delete("/api/boxes/{box_id}/embed/actions/{name}")
    def delete_box_embed_action(box_id: str, name: str, token: Token | None = needs_write) -> Any:
        """Remove an action. What it did stays in the runs."""
        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            if not store.delete_embed_action(box.id, name):
                raise HTTPException(status_code=404, detail=f"no action {name!r}")
            store.add_event(
                "box",
                box.id,
                "embed_action_removed",
                {"by": token.subject if token else "operator", "name": name},
            )
            return {"deleted": name}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/embed/actions/{name}/rotate-secret")
    def rotate_box_embed_action_secret(
        box_id: str, name: str, token: Token | None = needs_write
    ) -> Any:
        """A webhook action's new signing secret, shown this once. The old one
        signs nothing from now on."""
        from flotta.embed.actions import new_secret, secret_context

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            action = _action(store, box, name)
            if action.target_kind != "webhook":
                raise HTTPException(status_code=409, detail="only a webhook action has a secret")
            secret = new_secret()
            store.set_embed_action_secret(
                box.id, name, _seal(secret, secret_context(box.id, action.id))
            )
            store.add_event(
                "box",
                box.id,
                "embed_action_secret_rotated",
                {"by": token.subject if token else "operator", "name": name},
            )
            return {"name": name, "secret": secret}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/embed/actions/{name}/test")
    async def test_box_embed_action(
        box_id: str,
        name: str,
        body: dict[str, Any] | None = None,
        token: Token | None = needs_write,
    ) -> Any:
        """Send the action once, marked `test: true`, with `{fields}` or made-up
        ones that fit. No visitor and no caps; the run is recorded with no
        conversation. Answers `{status, run}`."""
        import uuid

        from flotta.embed.actions import (
            InvalidArguments,
            checked_arguments,
            run_json,
            sample_fields,
        )
        from flotta.embed.runtime import run_action

        def setup() -> Any:
            store = store_factory()
            try:
                box = _embed_box(store, token, box_id)
                return _action(store, box, name)
            finally:
                store.close()

        action = await asyncio.to_thread(setup)
        given = (body or {}).get("fields")
        try:
            fields = checked_arguments(
                action.schema, given if given is not None else sample_fields(action.schema)
            )
        except InvalidArguments as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        async def in_store(work: Any) -> Any:
            def run() -> Any:
                inner = store_factory()
                try:
                    return work(inner)
                finally:
                    inner.close()

            return await asyncio.to_thread(run)

        outcome, run = await run_action(
            in_store,
            action,
            fields,
            key=f"eak-test-{uuid.uuid4().hex[:24]}",
            conversation_id=None,
            turn_id=None,
            messages=[],
            test=True,
            per_conversation=None,
            per_day=None,
            signing_key=key or "",
            env=None,
            transport=embed_action_transport,
            resolve=embed_action_resolve,
        )
        return {"status": outcome, "run": run_json(run)}

    @app.get("/api/boxes/{box_id}/embed/action-runs")
    def list_box_embed_action_runs(
        box_id: str,
        conversation_id: str | None = None,
        action: str | None = None,
        limit: int = 100,
        token: Token | None = needs_read,
    ) -> Any:
        """What an embed's actions did, newest first: the audit log. Never a
        secret: a webhook's URL, the fields, and what came back. `action`, a
        name, is that action's runs, tests included (FLOTTA-297)."""
        from flotta.embed.actions import run_json

        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            action_id = _action(store, box, action).id if action is not None else None
            runs = store.embed_action_runs(
                box.id,
                conversation_id=conversation_id,
                action_id=action_id,
                limit=max(1, min(limit, 500)),
            )
            return {"runs": [run_json(r) for r in runs]}
        finally:
            store.close()

    @app.delete("/api/boxes/{box_id}/embed/conversations/{conversation_id}")
    def delete_box_embed_conversation(
        box_id: str, conversation_id: str, token: Token | None = needs_write
    ) -> Any:
        """Delete a visitor conversation and its messages, for good."""
        store = store_factory()
        try:
            box = _embed_box(store, token, box_id)
            if not store.delete_embed_conversation(box.id, conversation_id):
                raise HTTPException(status_code=404, detail=f"no conversation {conversation_id!r}")
            store.add_event(
                "box",
                box.id,
                "embed_conversation_deleted",
                {"by": token.subject if token else "operator"},
            )
            return {"deleted": conversation_id}
        finally:
            store.close()

    # -- the knowledge base (FLOTTA-290, `flotta.knowledge`) -------------------------
    #
    # What an agent answers its website's visitors from: sites crawled and
    # files uploaded, kept as text and passages, searched with citations. The
    # agency's to manage, as an embed is (`_embed_box`): a client's people and
    # an agent's own token are refused. Nothing here is reachable from the
    # embed service, and no visitor ever writes to it.

    knowledge_state: dict[str, Any] = {}

    def _knowledge_embedder() -> Any:
        """This process's embedder: the fleet's model key and endpoint, the
        Architect's, through the same transport (a stand-in locally)."""
        if "embedder" not in knowledge_state:
            from flotta import architect
            from flotta.knowledge.embedder import ProviderEmbedder

            knowledge_state["embedder"] = ProviderEmbedder(
                store_factory,
                base_url=(os.environ.get("FLOTTA_MODEL_BASE_URL") or "").strip(),
                api_key=(os.environ.get(architect.KEY_ENV) or "").strip(),
                transport=architect_transport,
            )
        return knowledge_state["embedder"]

    async def _knowledge_run(source: Any) -> str:
        """One claimed source, read: what the loop calls, and what a test calls."""
        from flotta.knowledge.config import allow_local
        from flotta.knowledge.crawl import Fetcher
        from flotta.knowledge.ingest import run_source

        fetcher = Fetcher(allow_local=allow_local())
        try:
            return await run_source(
                store_factory, source, embedder=_knowledge_embedder(), fetcher=fetcher
            )
        finally:
            await fetcher.aclose()

    app.state.read_knowledge_source = _knowledge_run

    def _knowledge_ready() -> None:
        from flotta import knowledge

        if not knowledge.available():
            raise HTTPException(status_code=501, detail=knowledge.UNAVAILABLE)

    def _knowledge_box(store: Any, token: Token | None, box_id: str) -> Any:
        box = _scoped_box(store, token, box_id)
        if token is not None and (token.client is not None or subject_box(token.subject)):
            raise HTTPException(
                status_code=403, detail="an agent's knowledge is managed by the agency"
            )
        return box

    def _kb_source_view(source: Any) -> dict[str, Any]:
        return {
            "id": source.id,
            "kind": source.kind,
            "name": source.name,
            "url": source.url,
            "status": source.status,
            "error": source.error,
            "options": source.options if source.kind == "url" else {},
            "pages": source.pages,
            "chunks": source.chunks,
            "bytes": source.bytes,
            "last_indexed_at": source.last_indexed_at,
            "created_at": source.created_at,
        }

    def _kb_caps(store: Any, box: Any) -> dict[str, int]:
        from flotta.knowledge.ingest import org_caps

        return org_caps(store, box.org)

    @app.get("/api/boxes/{box_id}/knowledge")
    def box_knowledge(box_id: str, token: Token | None = needs_read) -> Any:
        """An agent's knowledge: its sources, what they hold, and its plan's caps.

        `used` counts sources, indexed pages, passages (`chunks`), those
        embedded, and the bytes of uploaded files. `caps` is what the plan
        allows: `kb_sources` and `kb_chunks` an agent, `crawl_pages` a site,
        `kb_file_mb` a file.
        """
        _knowledge_ready()
        store = store_factory()
        try:
            box = _knowledge_box(store, token, box_id)
            return {
                "box_id": box.id,
                "sources": [_kb_source_view(s) for s in store.kb_sources(box.id)],
                "used": store.kb_usage(box.id),
                "caps": _kb_caps(store, box),
            }
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/knowledge/urls", status_code=202)
    def add_box_knowledge_url(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Crawl a site into the agent's knowledge: `{url, max_pages?, include?,
        exclude?}`. `202`: it is `queued`, and the loop reads it.

        `https` on a public address only. `include` and `exclude` are path
        patterns (`/docs/*`). `max_pages` is capped by the plan's `crawl_pages`.
        The same site twice is a 409; reindex it instead. Past the plan's
        `kb_sources`, a 402.
        """
        from flotta.knowledge.config import (
            InvalidKnowledge,
            allow_local,
            checked_options,
            checked_start_url,
        )
        from flotta.store import KbSourceExists

        _knowledge_ready()
        store = store_factory()
        try:
            box = _knowledge_box(store, token, box_id)
            try:
                url = checked_start_url(body.get("url"), local=allow_local())
                options = checked_options(body)
            except InvalidKnowledge as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            try:
                source = store.add_kb_url_source(
                    box.id,
                    url=url,
                    options=options,
                    max_sources=_kb_caps(store, box)["kb_sources"],
                )
            except KbSourceExists as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event(
                "box",
                box.id,
                "knowledge_source_added",
                {"source": source.id, "kind": "url", "by": token.subject if token else "operator"},
            )
            return {"source": _kb_source_view(source)}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/knowledge/files", status_code=202)
    async def add_box_knowledge_file(
        box_id: str, request: Request, token: Token | None = needs_write
    ) -> Any:
        """Upload one file into the agent's knowledge, as multipart field `file`.

        PDF, DOCX, Markdown or text, told apart by its bytes, never its name.
        At most the plan's `kb_file_mb`; a PDF at most 300 pages, with text
        (scanned pages are not read). Its text is kept and the file is not.
        `202`: its passages are kept now and embedded by the loop. A file that
        would pass the plan's `kb_chunks` is refused whole, with a 402.
        """
        from flotta.knowledge.config import InvalidKnowledge, checked_file_name
        from flotta.knowledge.ingest import read_upload

        _knowledge_ready()

        def scope() -> tuple[Any, dict[str, int]]:
            store = store_factory()
            try:
                box = _knowledge_box(store, token, box_id)
                return box, _kb_caps(store, box)
            finally:
                store.close()

        box, limits = await asyncio.to_thread(scope)
        cap = limits["kb_file_mb"] * 1024 * 1024
        declared = request.headers.get("content-length", "")
        if not declared.isdigit():
            # The parser spools a file part to disk whatever its size, so a
            # body with no length (chunked) would be read whole before the
            # cap below could refuse it.
            raise HTTPException(status_code=411, detail="an upload says its Content-Length")
        if int(declared) > cap + 64 * 1024:
            raise HTTPException(
                status_code=413, detail=f"a file is at most {limits['kb_file_mb']} MB"
            )
        try:
            form = await request.form(max_files=1, max_fields=4)
        except Exception as exc:  # noqa: BLE001 - Starlette's parser says no in several ways
            raise HTTPException(
                status_code=422, detail="expected multipart/form-data with one file, `file`"
            ) from exc
        try:
            upload = form.get("file")
            if upload is None or isinstance(upload, str):
                raise HTTPException(
                    status_code=422, detail="expected multipart/form-data with one file, `file`"
                )
            data = await upload.read(cap + 1)
            name = checked_file_name(upload.filename)
        finally:
            await form.close()
        if len(data) > cap:
            raise HTTPException(
                status_code=413, detail=f"a file is at most {limits['kb_file_mb']} MB"
            )
        try:
            kind, docs = await asyncio.to_thread(
                read_upload, data, name, max_mb=limits["kb_file_mb"]
            )
        except InvalidKnowledge as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        def keep() -> Any:
            store = store_factory()
            try:
                source = store.add_kb_file_source(
                    box.id,
                    name=name,
                    size=len(data),
                    docs=docs,
                    max_sources=limits["kb_sources"],
                    max_chunks=limits["kb_chunks"],
                )
                store.add_event(
                    "box",
                    box.id,
                    "knowledge_source_added",
                    {
                        "source": source.id,
                        "kind": "file",
                        "type": kind,
                        "by": token.subject if token else "operator",
                    },
                )
                return source
            finally:
                store.close()

        source = await asyncio.to_thread(keep)
        return {"source": _kb_source_view(source), "type": kind}

    @app.get("/api/boxes/{box_id}/knowledge/{source_id}")
    def box_knowledge_source(box_id: str, source_id: str, token: Token | None = needs_read) -> Any:
        """One source and its pages: each with its status (`indexed`,
        `skipped` for a page that asks not to be indexed, `error`), why, and
        `thin` for a page with little text (most often one drawn by JavaScript,
        which the crawler does not run)."""
        _knowledge_ready()
        store = store_factory()
        try:
            box = _knowledge_box(store, token, box_id)
            source = store.kb_source(box.id, source_id)
            if source is None:
                raise HTTPException(status_code=404, detail=f"no knowledge source {source_id!r}")
            return {
                "source": _kb_source_view(source),
                "pages": [
                    {
                        "id": d.id,
                        "url": d.url,
                        "title": d.title,
                        "page": d.page,
                        "status": d.status,
                        "note": d.note,
                        "thin": d.thin,
                        "chars": d.chars,
                        "fetched_at": d.fetched_at,
                    }
                    for d in store.kb_docs(source.id)
                ],
            }
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/knowledge/{source_id}/reindex", status_code=202)
    def reindex_box_knowledge_source(
        box_id: str, source_id: str, token: Token | None = needs_write
    ) -> Any:
        """Read a source again. A site is crawled again: unchanged pages keep
        their passages and are not embedded again, and pages that are gone are
        removed. A file is cut into passages again from its kept text. 409
        while the loop is reading it."""
        from flotta.knowledge.ingest import recut
        from flotta.store import KbPassage

        _knowledge_ready()
        store = store_factory()
        try:
            box = _knowledge_box(store, token, box_id)
            source = store.kb_source(box.id, source_id)
            if source is None:
                raise HTTPException(status_code=404, detail=f"no knowledge source {source_id!r}")
            if source.status == "crawling":
                raise HTTPException(status_code=409, detail="this source is being read now")
            if source.kind == "file":
                cut: dict[str, list[KbPassage]] = {
                    doc_id: recut(text, title)
                    for doc_id, title, _page, text in store.kb_doc_texts(source.id)
                }
                # Checked again where the passages are replaced: the loop may
                # have claimed it since the read above.
                if not store.replace_kb_chunks(
                    box.id, source.id, cut, max_chunks=_kb_caps(store, box)["kb_chunks"]
                ):
                    raise HTTPException(status_code=409, detail="this source is being read now")
            again = store.requeue_kb_source(
                box.id, source.id, job="crawl" if source.kind == "url" else "embed"
            )
            if again is None or again.status == "crawling":
                raise HTTPException(status_code=409, detail="this source is being read now")
            store.add_event(
                "box",
                box.id,
                "knowledge_source_reindexed",
                {"source": source.id, "by": token.subject if token else "operator"},
            )
            return {"source": _kb_source_view(again)}
        finally:
            store.close()

    @app.delete("/api/boxes/{box_id}/knowledge/{source_id}")
    def delete_box_knowledge_source(
        box_id: str, source_id: str, token: Token | None = needs_write
    ) -> Any:
        """Remove a source, its pages and its passages, for good."""
        _knowledge_ready()
        store = store_factory()
        try:
            box = _knowledge_box(store, token, box_id)
            if not store.delete_kb_source(box.id, source_id):
                raise HTTPException(status_code=404, detail=f"no knowledge source {source_id!r}")
            store.add_event(
                "box",
                box.id,
                "knowledge_source_removed",
                {"source": source_id, "by": token.subject if token else "operator"},
            )
            return {"deleted": source_id}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/knowledge/search")
    async def search_box_knowledge(
        box_id: str, body: dict[str, Any], token: Token | None = needs_read
    ) -> Any:
        """Ask the agent's knowledge a question, as a visitor's would be:
        `{query, k?}`. Answers the same items the embed service's model gets,
        `{n, source_id, title, url, file_name, page, snippet, score}`, and
        `words_only` when the question could not be embedded (no key, or the
        month's allowance used), so only its words were searched."""
        from flotta.knowledge.search import DEFAULT_K, MAX_K, QUERY_CHARS, search_store

        _knowledge_ready()

        def scope() -> Any:
            store = store_factory()
            try:
                return _knowledge_box(store, token, box_id)
            finally:
                store.close()

        # Who may ask comes before what was asked: a refused caller learns
        # nothing from how its body would have been read.
        box = await asyncio.to_thread(scope)
        query = body.get("query")
        if not isinstance(query, str) or not query.strip():
            raise HTTPException(status_code=422, detail="query is the question to search for")
        k = body.get("k", DEFAULT_K)
        if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= MAX_K:
            raise HTTPException(status_code=422, detail=f"k is a whole number from 1 to {MAX_K}")
        query = query.strip()[:QUERY_CHARS]
        embedded = await _knowledge_embedder().embed(box.org, [query])
        vector = embedded[0] if isinstance(embedded, list) and embedded else None

        def run() -> list[dict[str, Any]]:
            store = store_factory()
            try:
                return search_store(store, box.id, query, vector, k=k)
            finally:
                store.close()

        return {
            "query": query,
            "results": await asyncio.to_thread(run),
            "words_only": vector is None,
        }

    @app.put("/api/boxes/{box_id}/instructions")
    def set_instructions(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Rewrite what an agent *is*, on the volume it reads.

        Separate from `PUT …/meta` because it is a different kind of act. A
        display name is a label the fleet keeps; standing instructions are a
        file on a machine, so this one wakes a box, writes to its disk, and can
        fail in ways renaming cannot.

        **It does not take effect until the conversation restarts.** Hermes
        renders a system prompt once per session, so the app starts a fresh one
        after saving — `changed_at` is what lets it decide, by comparing
        against the session it was about to resume.
        """
        from flotta.provision import OrgSuspended, ProvisionError
        from flotta.provision import set_instructions as write_soul
        from flotta.store import InvalidBoxMetaError

        store = store_factory()
        try:
            # Resolved here as well as inside, so an unknown agent is a 404
            # rather than the 409 every other refusal uses.
            box = _scoped_box(store, token, box_id)
            try:
                written = write_soul(box.id, body.get("instructions"), store=store)
                # Same shape and the same units as the single-box read, so the
                # window can use the answer without a second fetch.
                return {**written, "changed_at": _epoch(written["changed_at"])}
            except InvalidBoxMetaError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except OrgSuspended as exc:
                # What the wake answers, so the web app reads one status (FLOTTA-184).
                raise HTTPException(status_code=402, detail=str(exc)) from exc
            except ProvisionError as exc:
                # 409, not 500: the fleet is fine and the request was
                # well-formed — this box could not be written to right now.
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/rules")
    def get_rules(box_id: str, token: Token | None = needs_write) -> Any:
        """What an agent must always do, never do, and be careful with (FLOTTA-124).

        The agency's own people only, like the instructions they sit beside. A
        client's people are bound by them and are not shown them here, though
        asking the agent may well read the guidance back: it is in its prompt.
        """
        from flotta.provision import rules_of

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            read = rules_of(box.id, store=store)
            return {**read, "changed_at": _epoch(read["changed_at"])}
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/rules")
    def put_rules(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Replace an agent's rules, on the machine first (`provision.set_rules`).

        A full replace: a list left out is emptied. The enforced half reaches the
        agent's next command, the guidance its next conversation.
        """
        from flotta.provision import OrgSuspended, ProvisionError, set_rules
        from flotta.rules import RulesError, parse_rules, rules_from_json

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            try:
                stored = store.box_rules(box.id)
                current = rules_from_json(stored[0] if stored else None)
                rules = parse_rules(body, kept_tools=current.disabled_tools)
            except RulesError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            by = token.subject if token is not None else "operator"
            try:
                written = set_rules(box.id, rules, store=store, by=by)
            except OrgSuspended as exc:
                raise HTTPException(status_code=402, detail=str(exc)) from exc
            except ProvisionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {**written, "changed_at": _epoch(written["changed_at"])}
        finally:
            store.close()

    # -- MCP servers (FLOTTA-125) -----------------------------------------------
    #
    # The catalogue is the operator's: the fleet setting `FLOTTA_MCP_SERVERS`,
    # stored or from the environment (`flotta.mcp`), read on every request, so a
    # change in the console is in force at once. A connection is an org's, made by its owners;
    # a grant is an agent's, made by the agency's people. A client's people do
    # neither. The gateway enforces all of it on every call (`gateway.mcp`).
    #
    # A connection may also be one client's own (slice 3), made by the same
    # owners, at `/api/orgs/{org}/clients/{client}/mcp/...`. That client's agents
    # use it ahead of the org's; no other agent can.

    from flotta.mcp import (
        McpError,
        ToolsListError,
        catalogue_of,
        connection_status,
        connection_usable,
        fetch_tools,
        library_fields,
    )

    def _mcp_catalogue(store: Any) -> dict[str, Any]:
        """The servers on offer now. A list that can't be read is served empty (`catalogue_of`)."""
        servers, error = catalogue_of(store)
        if error:
            _log.error("the MCP catalogue could not be read: %s", error)
        return servers

    def _mcp_server_or_404(name: str) -> Any:
        store = store_factory()
        try:
            server = _mcp_catalogue(store).get(name)
        finally:
            store.close()
        if server is None:
            raise HTTPException(status_code=404, detail=f"no MCP server {name!r} in this fleet")
        return server

    def _agency_of(token: Token | None, org_id: str) -> None:
        """404 unless `token` is the operator's or one of the org's own people, org-wide."""
        if _is_operator(token):
            return
        assert token is not None
        if (
            (token.org or DEFAULT_ORG) != org_id
            or token.client is not None
            or subject_box(token.subject) is not None
        ):
            raise HTTPException(status_code=404, detail=f"no org {org_id!r}")

    def _client_or_404(store: Any, org_id: str, client_id: str | None) -> None:
        if client_id is not None and store.get_client(org_id, client_id) is None:
            raise HTTPException(status_code=404, detail=f"no client {client_id!r}")

    def _person(store: Any, subject: Any) -> str | None:
        """Who a subject is, as a page names them: a person's name, else their
        email; None for anything else, the operator included (MCP's connection
        says "the operator" itself).

        The one definition: a second, for approvals, once replaced this for
        every route, MCP's included (`test_no_helper_in_the_app_is_defined_twice`).
        """
        from flotta.auth import USER_SUBJECT_PREFIX

        if not isinstance(subject, str) or not subject:
            return None
        if not subject.startswith(USER_SUBJECT_PREFIX):
            return None
        user = store.get_user(subject[len(USER_SUBJECT_PREFIX) :])
        return (user.name or user.email) if user is not None else None

    def _mcp_connection(store: Any, found: Any, server: Any) -> dict[str, Any] | None:
        """A connection as the agency sees it: whether it works, never what it holds.

        `status` is `broken` whenever the gateway wouldn't use it
        (`flotta.mcp.connection_usable`), with why in `detail`, so the page and
        the gateway never disagree.
        """
        if found is None:
            return None
        why = connection_usable(found, server)
        return {
            "kind": found.kind,
            "status": "ok" if why is None else "broken",
            "detail": why,
            "connected_by": found.connected_by,
            "connected_by_name": (
                "the operator"
                if found.connected_by == "operator"
                else _person(store, found.connected_by)
            ),
            "connected_at": _epoch(found.created_at),
            "updated_at": _epoch(found.updated_at),
        }

    def _seal(value: str, context: str) -> str:
        from flotta.sealed import SealError, seal

        try:
            return seal(value, context=context)
        except SealError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    def _unseal(value: str, context: str) -> str:
        from flotta.sealed import SealError, unseal

        try:
            return unseal(value, context=context)
        except SealError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    def _oauth_http() -> Any:
        import httpx

        return httpx.Client(transport=mcp_oauth_transport, trust_env=False)

    def _mcp_redirect_uri() -> str:
        control = (os.environ.get("FLOTTA_CONTROL_URL") or "").strip().rstrip("/")
        if not control:
            raise HTTPException(
                status_code=503,
                detail="signing in to an MCP server needs $FLOTTA_CONTROL_URL, this control "
                "plane's public address, for the provider to send the browser back to",
            )
        return f"{control}/api/mcp/oauth/callback"

    def _return_to(raw: Any) -> str:
        """Where the browser goes after the callback: the web app, and nowhere else."""
        base = link_base.rstrip("/")
        if raw is None or raw == "":
            return base
        if not isinstance(raw, str) or not (raw == base or raw.startswith(f"{base}/")):
            raise HTTPException(status_code=422, detail=f"return_to must be under {base}")
        return raw

    @app.get("/api/mcp/servers")
    def list_mcp_servers(token: Token | None = needs_read) -> Any:
        """The operator's catalogue: what an agency can pick from."""
        store = store_factory()
        try:
            servers, error = catalogue_of(store)
        finally:
            store.close()
        return {"servers": [s.public() for s in servers.values()], "error": error}

    @app.get("/api/mcp/catalogue")
    def mcp_catalogue_for_operator(token: Token | None = needs_read) -> Any:
        """The catalogue as the console edits it: every field, where it came from, and
        whether each OAuth server has a client secret set. Never the secret.

        `source` is the setting's (`store`, `env` or `default`), as `GET /api/settings`
        says for the model list. Saved with `PUT /api/settings`, like every setting.
        """
        _require_operator(token, "read the MCP catalogue")
        from flotta.settings import describe

        store = store_factory()
        try:
            servers, error = catalogue_of(store)
            source = next(
                (d["source"] for d in describe(store) if d["key"] == "FLOTTA_MCP_SERVERS"),
                "default",
            )
        finally:
            store.close()
        return {
            "source": source,
            "servers": [s.for_operator() for s in servers.values()],
            "error": error,
        }

    @app.get("/api/mcp/library")
    def list_mcp_library(token: Token | None = needs_read) -> Any:
        """The connectors HQ can add in one click. The same list for every reader."""
        from flotta.mcp_library import public_entries

        return {"connectors": public_entries()}

    @app.post("/api/mcp/library/{entry_id}")
    def add_mcp_from_library(
        entry_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Add one library connector to the catalogue, through the same write as settings.

        The stored list replaces the environment's, so this writes the catalogue
        as it is now plus the new entry. An entry already there with the same
        spec is left alone. A different one is refused, so a custom server
        (Marvin, a hand-written URL) is not overwritten.
        """
        _require_operator(token, "add a connector from the library")
        import json

        from flotta.mcp import catalogue_of as mcp_catalogue_of
        from flotta.mcp import parse_server
        from flotta.mcp_library import LibraryError, catalogue_entry, entry
        from flotta.settings import describe, validate

        found = entry(entry_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"no library connector {entry_id!r}")
        if not isinstance(body, dict) or set(body) - {"params"}:
            raise HTTPException(status_code=422, detail='expected {"params": {...}}')
        params = body.get("params") or {}
        if not isinstance(params, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in params.items()
        ):
            raise HTTPException(status_code=422, detail="params is an object of strings")
        try:
            built = catalogue_entry(found, params)
        except LibraryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        store = store_factory()
        try:
            current, error = mcp_catalogue_of(store)
            if error:
                raise HTTPException(status_code=422, detail="the MCP catalogue could not be read")
            proposed = parse_server(built)
            existing = current.get(proposed.name)
            if existing is not None and existing.spec() != proposed.spec():
                raise HTTPException(
                    status_code=409,
                    detail=f"{proposed.name} is already in the catalogue with a different entry",
                )
            if existing is None:
                try:
                    cleaned = validate(
                        "FLOTTA_MCP_SERVERS",
                        json.dumps([*(s.spec() for s in current.values()), built]),
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
                store.set_settings({"FLOTTA_MCP_SERVERS": cleaned})
                _mcp_catalogue_changed(store, current)
            return {
                "added": existing is None,
                "server": proposed.for_operator() if existing is None else existing.for_operator(),
                "settings": describe(store),
            }
        finally:
            store.close()

    # -- agent templates (FLOTTA-269) ------------------------------------------

    @app.get("/api/agent-templates")
    def list_agent_templates(token: Token | None = needs_read) -> Any:
        """What the operator changed in the templates agents are made from.

        The templates are the front end's; this is only the parts of each that
        this fleet's operator changed (`flotta.agent_templates`), one entry per
        changed template. A template not here is as the front end ships it.

        For whoever makes agents, or runs an org: they are given what the
        operator set. Not for a client's own people, who make none, and whose
        read of the fleet is of their own agents and not of how an agency's
        are written.
        """
        if token is not None and not (
            token.allows(SCOPE_FLEET_WRITE) or token.allows(SCOPE_ORG_ADMIN)
        ):
            raise HTTPException(
                status_code=403, detail="only people who make agents may read the templates"
            )
        store = store_factory()
        try:
            kept = store.agent_templates()
        finally:
            store.close()
        return {
            "templates": [
                {"id": template_id, "changes": changes, "updated_at": at}
                for template_id, (changes, at) in kept.items()
            ]
        }

    @app.get("/api/agent-templates/public")
    def public_agent_templates() -> Any:
        """The same changes, as someone not signed in may know them.

        For a page that lists the templates before sign-up: whether each is
        offered and what its agent is set up with, so the page cannot offer one
        the operator withdrew. Never the operator's words (`public_view`).
        """
        from flotta.agent_templates import public_view

        store = store_factory()
        try:
            kept = store.agent_templates()
        finally:
            store.close()
        shown = {template_id: public_view(changes) for template_id, (changes, _) in kept.items()}
        return {
            "templates": [
                {"id": template_id, "changes": changes}
                for template_id, changes in shown.items()
                if changes
            ]
        }

    @app.put("/api/agent-templates/{template_id}")
    def put_agent_template(
        template_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Keep the operator's changes to one template: `{"changes": {...}}`.

        The changes given replace the ones kept: a part left out goes back to
        what the front end ships. Each part is checked against the limit of the
        route that later applies it, so a saved template can make an agent.
        Nothing left to keep clears the template, which is `DELETE`.

        Agents already made are not touched: a template is where an agent
        starts, and its instructions and rules are its own from then on.
        """
        _require_operator(token, "change an agent template")
        from flotta.agent_templates import AgentTemplateError, parse_changes
        from flotta.store import InvalidBoxMetaError, validate_template

        if not isinstance(body, dict) or set(body) != {"changes"}:
            raise HTTPException(status_code=422, detail='expected {"changes": {...}}')
        try:
            name = validate_template(template_id)
            changes = parse_changes(body["changes"])
        except (AgentTemplateError, InvalidBoxMetaError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if name is None:
            raise HTTPException(status_code=422, detail="a template has a name")
        store = store_factory()
        try:
            if not changes:
                store.clear_agent_template(name)
                return {"id": name, "changes": {}, "updated_at": None}
            at = store.set_agent_template(name, changes)
        finally:
            store.close()
        return {"id": name, "changes": changes, "updated_at": at}

    @app.delete("/api/agent-templates/{template_id}")
    def delete_agent_template(template_id: str, token: Token | None = needs_write) -> Any:
        """Forget the operator's changes to one template: it is the front end's again."""
        _require_operator(token, "change an agent template")
        store = store_factory()
        try:
            cleared = store.clear_agent_template(template_id)
        finally:
            store.close()
        return {"id": template_id, "cleared": cleared}

    @app.put("/api/mcp/servers/{server}/client-secret")
    def set_mcp_client_secret(
        server: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Set the OAuth client secret the operator registered `server` with.

        Kept out of the setting and sealed here, so the catalogue can be shown,
        copied and saved without carrying a secret. Never read back.
        """
        from flotta.mcp import parse_client_secret, server_secret_context

        _require_operator(token, "set an MCP server's client secret")
        found = _mcp_server_or_404(server)
        try:
            value = parse_client_secret(body, found)
        except McpError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        sealed = _seal(value, server_secret_context(server))
        store = store_factory()
        try:
            store.set_mcp_server_secret(
                server, sealed, by=token.subject if token is not None else "operator"
            )
        finally:
            store.close()
        return {"server": server, "has_client_secret": True}

    @app.delete("/api/mcp/servers/{server}/client-secret")
    def delete_mcp_client_secret(server: str, token: Token | None = needs_write) -> Any:
        _require_operator(token, "remove an MCP server's client secret")
        store = store_factory()
        try:
            gone = store.delete_mcp_server_secret(server)
        finally:
            store.close()
        if not gone:
            raise HTTPException(status_code=404, detail=f"{server} has no client secret set")
        return {"server": server, "has_client_secret": False}

    def _mcp_listed(store: Any, server: Any, connection: Any) -> dict[str, Any]:
        """One catalogue server on an org's MCP list.

        Additive on `Server.public()`: `library` (and `library_id` only when the
        entry carries the library marker), and `status` for the connection
        (`not_connected`, `connected`, `error`, `expired`). `connection.status`
        stays `ok` or `broken`, and `connection.detail` is unchanged.
        """
        return {
            **server.public(),
            **library_fields(server),
            "status": connection_status(connection, server),
            "connection": _mcp_connection(store, connection, server),
        }

    @app.get(
        "/api/orgs/{org_id}/mcp",
        responses={
            200: {
                "content": {
                    "application/json": {
                        "example": {
                            "servers": [
                                {
                                    "name": "linear",
                                    "title": "Linear",
                                    "url": "https://mcp.linear.app/mcp",
                                    "auth": "oauth",
                                    "ask_first": True,
                                    "tools": None,
                                    "library": True,
                                    "library_id": "linear",
                                    "status": "not_connected",
                                    "connection": None,
                                    "clients": {},
                                }
                            ]
                        }
                    }
                }
            }
        },
    )
    def org_mcp(org_id: str, token: Token | None = needs_write) -> Any:
        """Every catalogue server, and whether this org has connected it.

        Each server is `name`, `title`, `url`, `auth`, `ask_first`, `tools`,
        then `library` (`true` only when the catalogue entry has the marker
        `catalogue_entry` writes, with `library_id` the manifest id; a
        hand-written entry is `library: false` and has no `library_id`), and
        `status`: `not_connected`, `connected`, `error` or `expired`.
        `connection` is unchanged: `null`, or `kind`, `status` (`ok` or
        `broken`), `detail`, and who connected it. `clients` is that same
        connection object per client.
        """
        _agency_of(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            servers = _mcp_catalogue(store)
            connected = {c.server: c for c in store.mcp_connections(org_id)}
            by_client: dict[str, dict[str, Any]] = {}
            for c in store.mcp_client_connections(org_id):
                by_client.setdefault(c.server, {})[c.client_id] = _mcp_connection(
                    store, c, servers.get(c.server)
                )
            return {
                "servers": [
                    {
                        **_mcp_listed(store, s, connected.get(s.name)),
                        "clients": by_client.get(s.name, {}),
                    }
                    for s in servers.values()
                ]
            }
        finally:
            store.close()

    _TOOL_HTTP = {
        "not_connected": 409,
        "expired": 424,
        "error": 424,
        "upstream": 502,
        "timeout": 504,
    }

    def _tools_problem(code: str, detail: str) -> Any:
        """A tools/list that did not run.

        `code` is the connection status, or why the call failed.
        """
        from fastapi.responses import JSONResponse

        return JSONResponse({"code": code, "detail": detail}, status_code=_TOOL_HTTP[code])

    def _renew_org_oauth(
        store: Any, org_id: str, server: Any, connection: Any, credential: dict[str, Any]
    ) -> dict[str, Any]:
        """Refresh an org OAuth credential the way the gateway does, or say why it can't."""
        import json

        from flotta import mcp_oauth
        from flotta.mcp import CREDENTIAL_FAILURE_EXPIRED, connection_context
        from flotta.sealed import SealError, seal

        context = connection_context(org_id, server.name)
        token_value = credential.get("refresh_token")
        if not isinstance(token_value, str) or not token_value:
            marked = json.dumps({**credential, "failure": CREDENTIAL_FAILURE_EXPIRED})
            try:
                sealed = seal(marked, context=context)
            except SealError:
                sealed = None
            store.break_mcp_connection(
                org_id,
                server.name,
                "expired, with no way to refresh",
                credential=sealed,
            )
            raise ToolsListError(
                "expired", f"{server.title}'s sign-in has expired: connect it again"
            )
        try:
            with _oauth_http() as http:
                tokens = mcp_oauth.refresh(
                    http,
                    server,
                    mcp_oauth.endpoints_of(credential),
                    mcp_oauth.client_of(credential),
                    token_value,
                )
        except mcp_oauth.Refused as exc:
            store.break_mcp_connection(org_id, server.name, str(exc))
            raise ToolsListError(
                "error", f"{server.title} refused to renew the sign-in: connect it again"
            ) from exc
        except mcp_oauth.OAuthError as exc:
            raise ToolsListError(
                "upstream", f"{server.title} couldn't be reached to renew the sign-in"
            ) from exc
        fresh = mcp_oauth.refreshed(credential, tokens)
        try:
            sealed = seal(json.dumps(fresh), context=context)
        except SealError as exc:
            raise ToolsListError("error", f"{server.title}'s credential won't seal") from exc
        store.refresh_mcp_connection(
            org_id, server.name, credential=sealed, was=connection.updated_at
        )
        return fresh

    @app.get(
        "/api/orgs/{org_id}/mcp/{server}/tools",
        responses={
            200: {
                "content": {
                    "application/json": {
                        "example": {
                            "server": "linear",
                            "tools": [
                                {
                                    "name": "list_issues",
                                    "description": "List issues",
                                    "read_only": True,
                                    "annotations": {"readOnlyHint": True},
                                },
                                {
                                    "name": "create_issue",
                                    "description": "Create an issue",
                                    "read_only": False,
                                    "annotations": {"readOnlyHint": False},
                                },
                            ],
                        }
                    }
                }
            },
            409: {
                "content": {
                    "application/json": {
                        "example": {"code": "not_connected", "detail": "Linear is not connected"}
                    }
                }
            },
            424: {
                "content": {
                    "application/json": {
                        "example": {
                            "code": "expired",
                            "detail": "Linear's sign-in has expired: connect it again",
                        }
                    }
                }
            },
        },
    )
    def org_mcp_tools(org_id: str, server: str, token: Token | None = needs_read) -> Any:
        """The tools a connected server lists, so an agency can choose which an agent gets.

        `fleet:read`. Uses the org's sealed credential and `tools/list`, pinned
        the way the gateway pins a templated host. Each tool is `name`,
        `description`, `read_only` (the server's `readOnlyHint`, or null) and,
        when the server sent them, `annotations`.

        Not connected is 409 `not_connected`. An expired sign-in that cannot be
        refreshed is 424 `expired`. Any other unusable connection is 424
        `error`. The server answering badly is 502 `upstream`; not answering
        in time is 504 `timeout`. `connection.status` on the org list is
        unchanged.
        """
        import json

        from flotta import mcp_oauth
        from flotta.mcp import connection_context
        from flotta.sealed import SealError, unseal

        _agency_of(token, org_id)
        found = _mcp_server_or_404(server)
        store = store_factory()
        try:
            connection = store.mcp_connection(org_id, server)
            status = connection_status(connection, found)
            if status != "connected":
                if status == "not_connected":
                    detail = f"{found.title} is not connected"
                elif status == "expired":
                    detail = f"{found.title}'s sign-in has expired: connect it again"
                else:
                    detail = (
                        connection.detail
                        if connection is not None and connection.detail
                        else f"{found.title}'s connection isn't usable"
                    )
                return _tools_problem(status, detail)
            try:
                credential = json.loads(
                    unseal(
                        connection.credential,
                        context=connection_context(org_id, server),
                    )
                )
            except (SealError, ValueError):
                return _tools_problem(
                    "error", f"{found.title}'s credential won't open: connect it again"
                )
            if not isinstance(credential, dict):
                return _tools_problem(
                    "error", f"{found.title}'s credential won't open: connect it again"
                )
            if found.auth == "oauth" and mcp_oauth.needs_refresh(credential):
                try:
                    credential = _renew_org_oauth(store, org_id, found, connection, credential)
                except ToolsListError as exc:
                    return _tools_problem(exc.code, exc.detail)
            try:
                with _oauth_http() as http:
                    tools = fetch_tools(http, found, credential)
            except ToolsListError as exc:
                return _tools_problem(exc.code, exc.detail)
            return {"server": found.name, "tools": tools}
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}/clients/{client_id}/mcp")
    def client_mcp(org_id: str, client_id: str, token: Token | None = needs_write) -> Any:
        """Every catalogue server, this client's own connection, and the agency's under it."""
        _agency_of(token, org_id)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            _client_or_404(store, org_id, client_id)
            servers = _mcp_catalogue(store)
            own = {c.server: c for c in store.mcp_connections(org_id, client=client_id)}
            agency = {c.server: c for c in store.mcp_connections(org_id)}
            return {
                "client": client_id,
                "servers": [
                    {
                        **_mcp_listed(store, s, own.get(s.name)),
                        "agency": _mcp_connection(store, agency.get(s.name), s),
                    }
                    for s in servers.values()
                ],
            }
        finally:
            store.close()

    def _connect_key(
        org_id: str, client_id: str | None, server: str, body: Any, token: Token | None
    ) -> Any:
        import json

        from flotta.mcp import connection_context, parse_key

        _admin_of(token, org_id)
        found = _mcp_server_or_404(server)
        try:
            key_ = parse_key(body, found)
        except McpError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            _client_or_404(store, org_id, client_id)
            sealed = _seal(
                json.dumps({"kind": found.auth, "value": key_}),
                connection_context(org_id, server, client_id),
            )
            made = store.set_mcp_connection(
                org_id,
                server,
                kind=found.auth,
                credential=sealed,
                by=token.subject if token is not None else "operator",
                client=client_id,
                server_url=found.url,
            )
            answer = {"server": server, "connection": _mcp_connection(store, made, found)}
        finally:
            store.close()
        return {**answer, "client": client_id} if client_id else answer

    @app.put("/api/orgs/{org_id}/mcp/{server}")
    def connect_mcp_key(
        org_id: str, server: str, body: dict[str, Any], token: Token | None = needs_admin
    ) -> Any:
        """Connect a server with a key: `{"key": "..."}`. Sealed; never answered back."""
        return _connect_key(org_id, None, server, body, token)

    @app.put("/api/orgs/{org_id}/clients/{client_id}/mcp/{server}")
    def connect_client_mcp_key(
        org_id: str,
        client_id: str,
        server: str,
        body: dict[str, Any],
        token: Token | None = needs_admin,
    ) -> Any:
        """Connect a server with a client's own key, for that client's agents only."""
        return _connect_key(org_id, client_id, server, body, token)

    @app.post("/api/orgs/{org_id}/mcp/{server}/connect")
    def connect_mcp_oauth(
        org_id: str, server: str, body: dict[str, Any], token: Token | None = needs_admin
    ) -> Any:
        """Where to send an owner to sign in to an OAuth server (`flotta.mcp_oauth`).

        `{"return_to": "<web app URL>"}` is where the browser comes back to, with
        `mcp_state` to claim. Nothing is connected until the claim.
        """
        return _start_sign_in(org_id, None, server, body, token)

    @app.post("/api/orgs/{org_id}/clients/{client_id}/mcp/{server}/connect")
    def connect_client_mcp_oauth(
        org_id: str,
        client_id: str,
        server: str,
        body: dict[str, Any],
        token: Token | None = needs_admin,
    ) -> Any:
        """The same sign-in, ending as one client's own connection."""
        return _start_sign_in(org_id, client_id, server, body, token)

    def _start_sign_in(
        org_id: str, client_id: str | None, server: str, body: Any, token: Token | None
    ) -> Any:
        import json
        import secrets as secrets_
        from datetime import timedelta

        from flotta import mcp_oauth

        _admin_of(token, org_id)
        found = _mcp_server_or_404(server)
        if found.auth != "oauth":
            raise HTTPException(status_code=422, detail=f"{server} is connected with a key")
        if not key:
            raise HTTPException(status_code=503, detail="signing in needs $FLOTTA_SIGNING_KEY set")
        return_to = _return_to(body.get("return_to"))
        redirect_uri = _mcp_redirect_uri()
        try:
            with _oauth_http() as http:
                endpoints = mcp_oauth.discover(http, found)
                client = mcp_oauth.client_for(http, found, endpoints, redirect_uri)
        except mcp_oauth.OAuthError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        verifier, challenge = mcp_oauth.pkce()
        flow_id = f"mf-{secrets_.token_urlsafe(24)}"
        sealed = _seal(
            json.dumps(
                {
                    **json.loads(mcp_oauth.flow_payload(endpoints, client, verifier, redirect_uri)),
                    # What the sign-in is for: a claim after the entry moved stores nothing.
                    "server_url": found.url,
                }
            ),
            mcp_oauth.flow_context(flow_id),
        )
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            _client_or_404(store, org_id, client_id)
            store.delete_mcp_flows_before(
                datetime.now(UTC) - timedelta(seconds=6 * mcp_oauth.STATE_TTL_S)
            )
            store.create_mcp_flow(
                flow_id,
                org_id=org_id,
                server=server,
                subject=token.subject if token is not None else "operator",
                sealed=sealed,
                return_to=return_to,
                client=client_id,
            )
        finally:
            store.close()
        state = mcp_oauth.sign_state(key, flow_id)
        return {
            "url": mcp_oauth.authorize_url(
                found,
                endpoints,
                client,
                redirect_uri=redirect_uri,
                state=state,
                challenge=challenge,
            )
        }

    def _live_flow(store: Any, raw: Any) -> Any:
        from flotta import mcp_oauth

        if not key:
            raise HTTPException(status_code=503, detail="signing in needs $FLOTTA_SIGNING_KEY set")
        try:
            flow_id = mcp_oauth.read_state(key, str(raw or ""))
        except mcp_oauth.BadState as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        flow = store.mcp_flow(flow_id)
        if flow is None:
            raise HTTPException(status_code=422, detail="that sign-in is finished or unknown")
        return flow

    @app.get("/api/mcp/oauth/callback")
    def mcp_oauth_callback(
        state: str = "", code: str = "", error: str = "", error_description: str = ""
    ) -> Any:
        """Where a provider sends the browser back. It changes nothing.

        **The code stays with the browser that signed in.** It is handed on to the
        web app, whose server presents it in a claim with that person's session,
        and only a claim by the person who started the sign-in trades it
        (`flotta.mcp_oauth`). Trading it here would leave tokens anyone holding
        the state could take, and the person who started it holds the state.

        The state is checked so a forged one is refused here, and the flow is
        left alone either way: this route has no caller to answer for.
        """
        from urllib.parse import urlencode

        from fastapi.responses import RedirectResponse

        store = store_factory()
        try:
            flow = _live_flow(store, state)
        finally:
            store.close()
        server = _mcp_server_or_404(flow.server)
        back = flow.return_to
        # Which client it was for, so the page can say so; not a secret.
        whose = {"mcp_client": flow.client_id} if flow.client_id else {}
        if error or not code:
            reason = error or "the provider sent no code"
            if back:
                query = urlencode({"mcp_server": server.name, **whose, "mcp_error": reason})
                return RedirectResponse(f"{back}{'&' if '?' in back else '?'}{query}", 303)
            raise HTTPException(status_code=400, detail=f"{server.title}: {reason}")
        if back:
            query = urlencode(
                {"mcp_server": server.name, **whose, "mcp_state": state, "mcp_code": code}
            )
            return RedirectResponse(f"{back}{'&' if '?' in back else '?'}{query}", 303)
        return {
            "server": server.name,
            "state": state,
            "code": code,
            "next": "POST /api/mcp/oauth/claim with this state and code, as whoever started it",
        }

    @app.post("/api/mcp/oauth/claim")
    def claim_mcp_oauth(body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Trade a sign-in's code and keep it as the connection it was started for.

        `{"state", "code"}`. The flow says whose: the org's own, or one client's
        (`client` in the answer), as `connect_mcp_oauth` or
        `connect_client_mcp_oauth` started it.

        **Only the person who started it, and only then is the code spent**, as
        `claim_github` asks GitHub who someone is only after the same check. The
        flow is taken first, so one sign-in is claimed once.
        """
        import json

        from flotta import mcp_oauth
        from flotta.mcp import connection_context

        code = body.get("code")
        if not isinstance(code, str) or not code.strip():
            raise HTTPException(
                status_code=422, detail="a claim carries the code the provider sent"
            )
        store = store_factory()
        try:
            flow = _live_flow(store, body.get("state"))
            subject = token.subject if token is not None else "operator"
            if subject != flow.subject:
                raise HTTPException(
                    status_code=403,
                    detail="this sign-in was started by someone else; start again yourself",
                )
            _admin_of(token, flow.org_id)
            server = _mcp_server_or_404(flow.server)
            # A client removed since the start has nowhere to keep a connection.
            _client_or_404(store, flow.org_id, flow.client_id)
            payload = json.loads(_unseal(flow.sealed, mcp_oauth.flow_context(flow.id)))
            if not store.delete_mcp_flow(flow.id):
                raise HTTPException(status_code=422, detail="that sign-in is already claimed")
            if payload.get("server_url", server.url) != server.url:
                raise HTTPException(
                    status_code=409,
                    detail=f"{server.title} moved to another address during the sign-in; "
                    "start again",
                )
            endpoints = mcp_oauth.endpoints_from(payload["endpoints"])
            client = mcp_oauth.Client(**payload["client"])
            try:
                with _oauth_http() as http:
                    tokens = mcp_oauth.exchange(
                        http,
                        server,
                        endpoints,
                        client,
                        code=code.strip(),
                        verifier=payload["verifier"],
                        redirect_uri=payload["redirect_uri"],
                    )
            except mcp_oauth.OAuthError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            credential = mcp_oauth.oauth_credential(endpoints, client, tokens)
            sealed = _seal(
                json.dumps(credential),
                connection_context(flow.org_id, server.name, flow.client_id),
            )
            made = store.set_mcp_connection(
                flow.org_id,
                server.name,
                kind="oauth",
                credential=sealed,
                by=subject,
                client=flow.client_id,
                server_url=server.url,
            )
            return {
                "org": made.org_id,
                "client": flow.client_id,
                "server": server.name,
                "connection": _mcp_connection(store, made, server),
            }
        finally:
            store.close()

    @app.delete("/api/orgs/{org_id}/mcp/{server}")
    def disconnect_mcp(org_id: str, server: str, token: Token | None = needs_admin) -> Any:
        """Forget a connection, and ask the provider to revoke it where it can.

        Grants stay: an agent granted a server nobody has connected is told so
        by the gateway, and connecting it again needs no new grant.
        """
        return _disconnect(org_id, None, server, token)

    @app.delete("/api/orgs/{org_id}/clients/{client_id}/mcp/{server}")
    def disconnect_client_mcp(
        org_id: str, client_id: str, server: str, token: Token | None = needs_admin
    ) -> Any:
        """Forget a client's own connection: its agents go back to the agency's."""
        return _disconnect(org_id, client_id, server, token)

    def _disconnect(org_id: str, client_id: str | None, server: str, token: Token | None) -> Any:
        import json

        from flotta import mcp_oauth
        from flotta.mcp import connection_context

        _admin_of(token, org_id)
        found = _mcp_server_or_404(server)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            _client_or_404(store, org_id, client_id)
            gone = store.delete_mcp_connection(org_id, server, client=client_id)
        finally:
            store.close()
        if gone is None:
            raise HTTPException(status_code=404, detail=f"{server} isn't connected")
        revoked = False
        if gone.kind == "oauth":
            try:
                credential = json.loads(
                    _unseal(gone.credential, connection_context(org_id, server, client_id))
                )
                with _oauth_http() as http:
                    for value in (credential.get("refresh_token"), credential.get("access_token")):
                        if value:
                            revoked = (
                                mcp_oauth.revoke(
                                    http,
                                    found,
                                    mcp_oauth.endpoints_of(credential),
                                    mcp_oauth.client_of(credential),
                                    value,
                                )
                                or revoked
                            )
            except HTTPException:
                # Forgotten here either way; the provider's copy expires on its own.
                _log.warning("the %s connection of %s won't open to revoke", server, org_id)
        answer = {"server": server, "disconnected": True, "revoked": revoked}
        return {**answer, "client": client_id} if client_id else answer

    @app.get("/api/boxes/{box_id}/mcp")
    def get_mcp_grants(box_id: str, token: Token | None = needs_write) -> Any:
        """The MCP servers an agent may call, which tools, and whether calls ask first.

        `accounts` says, per granted server, whose connection its calls go out
        on: its client's own, else the agency's, chosen as the gateway chooses
        (`gateway.mcp.Proxy.resolve`), with `status` `ok` only when the gateway
        would use it. A connection of another kind than the catalogue now says
        (or for a server no longer offered) is `broken`, and a client's that
        can't be used is still the client's: the gateway doesn't fall back.
        `null` when neither is connected.
        """
        from flotta.provision import mcp_grants_of

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            read = mcp_grants_of(box.id, store=store)
            servers = _mcp_catalogue(store)
            accounts: dict[str, Any] = {}
            for granted in read["servers"]:
                name = granted["server"]
                own = store.mcp_connection(box.org, name, client=box.client)
                found = own or store.mcp_connection(box.org, name)
                if found is None:
                    accounts[name] = None
                    continue
                why = connection_usable(found, servers.get(name))
                accounts[name] = {
                    "account": "client" if own else "org",
                    "status": "ok" if why is None else "broken",
                    "detail": why,
                }
        finally:
            store.close()
        return {**read, "accounts": accounts, "changed_at": _epoch(read["changed_at"])}

    @app.put("/api/boxes/{box_id}/mcp")
    def put_mcp_grants(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Replace an agent's grants: in force at the gateway at once, then written to it.

        `written: false` says the agent's config is behind (`provision.set_mcp_grants`),
        and `pending: true` that it will be written without another save: `waits_for`
        is `created` for an agent still being created, `woken` for one that is down.
        """
        from flotta.mcp import parse_grants
        from flotta.provision import ProvisionError, set_mcp_grants

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            try:
                grants = parse_grants(body, _mcp_catalogue(store))
            except McpError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            by = token.subject if token is not None else "operator"
            try:
                written = set_mcp_grants(box.id, grants, store=store, by=by)
            except ProvisionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        return {**written, "changed_at": _epoch(written["changed_at"])}

    @app.get("/api/boxes/{box_id}/mcp/calls")
    def get_mcp_calls(box_id: str, limit: int = 100, token: Token | None = needs_write) -> Any:
        """An agent's tool calls, newest first: which tool, and what became of it."""
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            calls = store.mcp_calls(box.id, limit=max(1, min(limit, 500)))
        finally:
            store.close()
        return {
            "calls": [
                {
                    "server": c.server,
                    "tool": c.tool,
                    "status": c.status,
                    "account": c.account,
                    "at": _epoch(c.at),
                }
                for c in calls
            ]
        }

    @app.get("/api/boxes/{box_id}/events")
    def get_events(box_id: str, token: Token | None = needs_read) -> Any:
        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            events = [_event_dict(e) for e in store.get_box_timeline(box.id)]
            if _reads_instructions(token):
                return {"events": events}
            meta = store.meta_for_box(box.id)
            instructions = meta.instructions if meta else None
            return {"events": [_withheld(e, instructions) for e in events]}
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/machine")
    def get_machine(box_id: str, token: Token | None = needs_read) -> Any:
        """What the substrate says about this box's machine, beside the row.

        Every other read the app makes is the store's *belief*. This is the one
        that asks. Both are returned, unmerged and unreconciled, because the
        disagreements are the interesting part — a row saying `running` about a
        machine Fly stopped during a host drain is a real thing that happens,
        and a single blended answer would hide precisely it.

        **Never 500s on the substrate.** A person clicked "Info"; `flyctl`
        being unreachable, slow, or logged out is an answer to render
        (`unavailable`), not a failed request. The row is always returned, so
        the panel has something to show either way.

        Not polled, and it must not become polled: it is a call to Fly each
        time. The list view stays on the store, which is cheap and, for status,
        kept current by every verb that touches a box.

        Timed on `MACHINE_TIMING_LOG` (FLOTTA-182): how long asking the
        substrate took, and how long finding the fleet's image took, which
        without `$FLOTTA_FLY_IMAGE` was a `flyctl releases` of 1.0–1.5 s once
        a minute. It is a read, so it takes a stale image and lets the refresh
        run behind it (`provision._RELEASE_STALE_MAX_S`); an upgrade still
        waits for a fresh one.
        """
        from flotta.backend import BackendError, backend_for
        from flotta.provision import _fleet_image, _same_image

        def timed_fleet_image(inspect_ms: float, outcome: str) -> str | None:
            started = time.perf_counter()
            image = _fleet_image(stale_ok=True)
            logging.getLogger(MACHINE_TIMING_LOG).info(
                "machine read for %s: %s in %.0f ms, fleet image in %.0f ms",
                box.id,
                outcome,
                inspect_ms,
                (time.perf_counter() - started) * 1000,
            )
            return image

        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            from flotta.provision import last_activity_at

            # When anything last happened to it (FLOTTA-85): the timeline idle
            # sleep reads, so "last active" here and "why did it sleep" agree.
            active = last_activity_at(store, box.id)
            row = _for_reader(
                {
                    **_with_meta(store, box),
                    "last_active_at": active.isoformat() if active else None,
                },
                token,
            )
            if not box.endpoint:
                # Not a failure: a box being built has no machine yet, which is
                # the honest thing to say rather than an error about flyctl.
                return {
                    "box": row,
                    "machine": None,
                    "unavailable": "this agent has no machine yet",
                    "fleet_image": _fleet_image(stale_ok=True),
                    "image_current": None,
                    "upgrade": _upgrade_view(store, box.id),
                }
            asked = time.perf_counter()
            try:
                info = backend_for(box.endpoint).inspect(box.endpoint)
            except (BackendError, OSError, NotImplementedError) as exc:
                return {
                    "box": row,
                    "machine": None,
                    "unavailable": str(exc),
                    "fleet_image": timed_fleet_image(
                        (time.perf_counter() - asked) * 1000, "unavailable"
                    ),
                    "image_current": None,
                    "upgrade": _upgrade_view(store, box.id),
                }
            inspect_ms = (time.perf_counter() - asked) * 1000
            from dataclasses import asdict

            # Whether this agent is on the image the fleet builds — computed
            # **here**, with `_same_image`, rather than in the app.
            #
            # Fly reports `repo:tag@sha256:…` while `$FLOTTA_FLY_IMAGE` is
            # written without the digest, so string equality never matches.
            # That comparison has been wrong three times in this repo; a second
            # implementation in TypeScript would be the fourth. `None` means
            # one side is unknown, which is not the same as "behind" and must
            # not put an Upgrade button in front of somebody.
            fleet_image = timed_fleet_image(inspect_ms, info.state)
            current: bool | None = None
            if fleet_image and info.image:
                current = _same_image(info.image, fleet_image)
            # What it runs, remembered (FLOTTA-320): automatic updates and the
            # platform's "n of m up to date" read it without asking Fly.
            with contextlib.suppress(Exception):
                store.note_box_image(box.id, info.image)
            from flotta import releases
            from flotta.provision import connection_of

            return {
                "box": row,
                "machine": asdict(info),
                "unavailable": None,
                "fleet_image": fleet_image,
                "image_current": current,
                # Whether the machine calls this control plane as this box
                # (FLOTTA-98): a stale address fails every box-side call
                # with nothing on screen to say why.
                "connection": connection_of(box, info),
                # The agent's upgrade request, open and last finished
                # (FLOTTA-319): what HQ shows instead of the newest event.
                "upgrade": _upgrade_view(store, box.id),
                # Its update line (FLOTTA-320): the Hermes it runs, the newest,
                # whether it is up to date, and what is under way for it.
                "update": None
                if box.runtime != "hermes"
                else releases.agent_view(store, box, info.image),
            }
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/repos")
    def list_repos(box_id: str, token: Token | None = needs_read) -> Any:
        """Which repositories a box may use."""
        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            # A grant outlives its source: from before FLOTTA-83, or on a GitHub
            # account since disconnected. It mints nothing, so naming it would be
            # a repository the agent is told it has and is refused when it asks.
            return {"box_id": box.id, "name": box.name, "repos": store.usable_repos(box.id)}
        finally:
            store.close()

    def _check_installation_covers(installation: Any, repo: str) -> None:
        """422 if GitHub says this installation does not cover `repo`.

        Allowed when GitHub cannot say, as `grant_repo_endpoint` explains.
        """
        from flotta.github_app import GitHubAppError

        app_ = _configured_github_app()
        try:
            covering = app_.installation_of(repo)
        except GitHubAppError:
            return
        if covering != installation.installation_id:
            raise HTTPException(
                status_code=422,
                detail=f"{repo} is not among the repositories selected for Flotta on "
                f"{installation.account}. Add it there on GitHub, then grant it here.",
            )

    @app.post("/api/boxes/{box_id}/repos")
    def grant_repo_endpoint(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Grant a box a repository. Idempotent.

        `fleet:write` rather than `git:credential`: granting is an operator's
        act, minting is the box's. A box holding its own credential scope must
        not be able to widen its own access.

        **Checked against GitHub before it is stored.** A grant can only narrow
        what the fleet token reaches, never widen it, and a grant naming a
        repository that token cannot see is a booby trap: it looks correct in
        the app and fails later on a machine, as GitHub's
        `Write access to repository not granted` — which reads as a write
        problem during a clone and sends the reader to the wrong page.

        Refused on a definite no, **allowed on an uncertain one**. A GitHub
        outage must not stop somebody configuring their fleet, and the check is
        a point-in-time answer regardless: a token's scope can change after the
        grant, so this removes a surprise rather than a possibility.

        **Whose call depends on whose GitHub it is.** On a GitHub account the
        agency connected (FLOTTA-22), it is the agency's: that is its own code.
        On `$FLOTTA_GITHUB_TOKEN` it is the operator's alone, for the operator's
        agents, because that token is the operator's (FLOTTA-83) and `fleet:write`
        in an agency's org was an agency granting itself the operator's
        repositories. Every refusal comes before GitHub is asked.

        **The grant remembers which it was.** One made on a connected account
        never falls back to the fleet token when that account is disconnected,
        because nobody with the right to spend that token authorised it.
        """
        from flotta.store import normalise_repo

        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            connected = store.github_installations_for(box.org, box.client)
            if not connected and not reaches_fleet_github(box.org):
                raise HTTPException(status_code=403, detail=AGENCY_GITHUB_UNAVAILABLE)
            # Normalised first, because the check asks GitHub about a path: a
            # pasted URL or a `.git` suffix would ask about a repository that
            # does not exist and read as a denial.
            try:
                wanted = normalise_repo(str(body.get("repo") or ""))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

            installation = store.github_installation_for(box.org, box.client, wanted)
            if installation is not None:
                _check_installation_covers(installation, wanted)
            elif not reaches_fleet_github(box.org):
                accounts = ", ".join(i.account for i in connected)
                raise HTTPException(
                    status_code=422,
                    detail=f"{wanted} is not on a GitHub account connected for this agent "
                    f"({accounts}). Connect its owner first.",
                )
            else:
                _require_operator(token, "grant a repository")
                check = reachable or _default_reachable
                reach = check(wanted, token=(os.environ.get(GITHUB_TOKEN_ENV) or "").strip())
                if reach.refuses:
                    raise HTTPException(status_code=422, detail=reach.detail)

            fleet_token = installation is None
            try:
                repo = store.grant_repo(box.id, wanted, fleet_token=fleet_token)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            store.add_event(
                "box",
                box.id,
                "repo_granted",
                {"repo": repo, "source": "fleet_token" if fleet_token else "github_app"},
            )
            return {"box_id": box.id, "repos": store.repos_for_box(box.id)}
        finally:
            store.close()

    @app.delete("/api/boxes/{box_id}/repos/{owner}/{name}")
    def revoke_repo_endpoint(
        box_id: str, owner: str, name: str, token: Token | None = needs_write
    ) -> Any:
        """Withdraw a grant. Takes effect on the box's next credential request.

        No redeploy and no restart: the box holds nothing to invalidate, which
        is the point of it not holding a credential.
        """
        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            had = store.revoke_repo(box.id, f"{owner}/{name}")
            if had:
                store.add_event("box", box.id, "repo_revoked", {"repo": f"{owner}/{name}"})
            return {"box_id": box.id, "revoked": had, "repos": store.repos_for_box(box.id)}
        finally:
            store.close()

    def _described(store: Any, box: Any, ids: list[str]) -> list[dict[str, Any]]:
        """`box`'s colleagues, named the way a person and a model both need.

        The address and the description together: an agent choosing whom to
        ask needs "Reviewer — backend PRs", and the thing it must then type is
        the name. FLOTTA-40 put the first on the fleet; this is where it pays.

        Looked up among `box`'s own client only, so an id from anywhere else
        names nobody here — the queries already keep to one client; this is
        the second lock on the same door.
        """
        meta = store.meta_for_boxes(ids)
        same_client = {b.id: b for b in store.list_boxes_in(box.org, box.client)}
        out = []
        for pid in ids:
            peer = same_client.get(pid)
            if peer is None:  # pragma: no cover - the queries already exclude these
                continue
            info = meta.get(pid)
            out.append(
                {
                    "id": peer.id,
                    "name": peer.name,
                    "display_name": info.display_name if info else None,
                    "description": info.description if info else None,
                }
            )
        return out

    def _colleagues(store: Any, box: Any) -> dict[str, Any]:
        """Everything the Colleagues panel shows, in one answer."""
        return {
            "box_id": box.id,
            "name": box.name,
            "peers": _described(store, box, store.peers_for_box(box.id)),
            "blocked": _described(store, box, store.blocked_peers_for_box(box.id)),
        }

    def _colleague(store: Any, box: Any, ref: str) -> Any:
        """The live agent `ref` names (id or name) in `box`'s client, or None.

        Looked for there and nowhere else, so every way of naming a colleague —
        a block, a message — answers for another client's agent exactly as for
        one that does not exist.
        """
        same_client = store.list_boxes_in(box.org, box.client)
        peer = next((b for b in same_client if b.id == ref), None) or next(
            (b for b in same_client if b.name == ref), None
        )
        return None if peer is None or is_terminal("box", peer.status) else peer

    def _peer_target(store: Any, box: Any, ref: str) -> Any:
        """The agent `ref` names among `box`'s client — or 404.

        Looked for there and nowhere else: an agent in another client is the
        404 of no agent, or a block would be a way to ask whether another org
        has one.
        """
        ref = ref.strip()
        if not ref:
            raise HTTPException(status_code=422, detail="which agent?")
        peer = _colleague(store, box, ref)
        if peer is None:
            raise HTTPException(status_code=404, detail=f"no agent {ref!r}")
        if peer.id == box.id:
            raise HTTPException(
                status_code=422, detail="an agent never asks itself, so there is nothing to change"
            )
        return peer

    @app.get("/api/boxes/{box_id}/peers")
    def list_peers(box_id: str, token: Token | None = needs_read) -> Any:
        """Who this agent may ask, and who it has been stopped from asking.

        **Everyone, by default** (FLOTTA-65). A new agent is on every list the
        moment it can be reached, with nothing written anywhere.
        """
        store = store_factory()
        try:
            return _colleagues(store, _scoped_box(store, token, box_id))
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/peer-blocks")
    def block_peer_endpoint(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Stop this agent asking one other agent. Idempotent, directed.

        **Its own route rather than a changed meaning for `POST /peers`**,
        which under FLOTTA-54 *granted*. A client from before this change
        calling the old route gets an error, not the opposite of what it asked.

        `fleet:write`: changing who an agent may reach is an operator's act in
        both directions. A box carries `box:peer`, which can only use the list.
        """
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            peer = _peer_target(store, box, str(body.get("peer") or ""))
            if store.block_peer(box.id, peer.id):
                store.add_event("box", box.id, "peer_blocked", {"peer": peer.name})
            return _colleagues(store, box)
        finally:
            store.close()

    @app.delete("/api/boxes/{box_id}/peer-blocks/{peer}")
    def allow_peer_endpoint(box_id: str, peer: str, token: Token | None = needs_write) -> Any:
        """Lift a block. Takes effect on the next message, with no restart —
        the box never held a way to reach the other agent, only permission to
        ask the control plane for one."""
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            target = _peer_target(store, box, peer)
            if store.allow_peer(box.id, target.id):
                # The name, whichever was sent: the app sends ids, and a
                # timeline reading `peer=b-e0d6…` is one nobody can read.
                store.add_event("box", box.id, "peer_allowed", {"peer": target.name})
            return _colleagues(store, box)
        finally:
            store.close()

    def _checked_model(raw: Any) -> str | None:
        """A model id from a request, validated and looked up — or None.

        None and "" both mean "the fleet default": the common case, and a
        cleared field in the app. Refused on a malformed id, on a model that is
        not on the fleet's list (FLOTTA-85), and on a definite "no such model";
        allowed when the catalogue cannot be asked.

        **The list is for every caller**, the operator included: it is what
        the fleet's key may be spent on, and the operator changes it in the
        settings rather than going around it.
        """
        from flotta.inference import InvalidModel
        from flotta.provision import allowed_model

        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        store = store_factory()
        try:
            model = allowed_model(str(raw), store)
        except InvalidModel as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()
        # The endpoint is the control plane's own configuration, not a stored
        # setting: it travels with the fleet's key, which never leaves the env.
        base_url = (os.environ.get("FLOTTA_MODEL_BASE_URL") or "").strip()
        if base_url:
            if known_model is not None:
                check = known_model
            else:
                from flotta.model_catalog import known_model as check
            verdict = check(model, base_url)
            if verdict.refuses:
                raise HTTPException(status_code=422, detail=verdict.detail)
        return model

    @app.get("/api/models")
    def list_models(token: Token | None = needs_read) -> Any:
        """The models an agent may be given, and which one is the default.

        What a model picker offers (FLOTTA-85). Readable by anyone who can read
        the fleet: which models exist is the operator's choice, not anyone's
        secret. `default` is what `{"model": null}` means.
        """
        from flotta.provision import allowed_models, fleet_model

        store = store_factory()
        try:
            return {"models": allowed_models(store), "default": fleet_model(store)}
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/client-approvals")
    def set_client_approvals(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Whether this agent's client's people may answer its approvals (FLOTTA-124).

        Off unless the agency turns it on. It is signed into the next ticket, so a
        socket already open keeps what it was given until it reconnects, and "always"
        stays refused either way: `flotta.door.conversation`.
        """
        allowed = body.get("allowed")
        if not isinstance(allowed, bool):
            raise HTTPException(status_code=422, detail='send {"allowed": true} or false')
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            store.set_clients_answer_approvals(box.id, allowed)
            store.add_event(
                "box",
                box.id,
                "client_approvals_set",
                {"allowed": allowed, "by": token.subject if token is not None else "operator"},
            )
            return {"box": _with_meta(store, box)}
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/client-screen-control")
    def set_client_screen_control(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Whether this agent's client's people may drive its screen (FLOTTA-209).

        They may watch it either way; this is taking over, and whatever they sign
        in to there the agent keeps, so it is off unless the agency turns it on.
        Like approvals it is signed into the next ticket: a screen already open
        keeps what it was given until it reconnects. It can be set before the
        agent has a screen, and grants nothing until it does.
        """
        allowed = body.get("allowed")
        if not isinstance(allowed, bool):
            raise HTTPException(status_code=422, detail='send {"allowed": true} or false')
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            _refuse_custom(box, "a screen")
            store.set_clients_control_screen(box.id, allowed)
            store.add_event(
                "box",
                box.id,
                "client_screen_control_set",
                {"allowed": allowed, "by": token.subject if token is not None else "operator"},
            )
            return {"box": _with_meta(store, box)}
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/next-steps")
    def set_next_steps(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Whether follow-ups are proposed after this agent's answers (FLOTTA-282).

        On unless the agency turns it off. Each proposal is one small model
        call on the agent's own usage, so off stops the cost as well as the
        suggestions: `POST /api/boxes/{box}/next-steps` then calls nothing.
        """
        on = body.get("on")
        if not isinstance(on, bool):
            raise HTTPException(status_code=422, detail='send {"on": true} or false')
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            store.set_suggests_next_steps(box.id, on)
            store.add_event(
                "box",
                box.id,
                "next_steps_set",
                {"on": on, "by": token.subject if token is not None else "operator"},
            )
            return {"box": _with_meta(store, box)}
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/model")
    def set_model_endpoint(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write, force: bool = False
    ) -> Any:
        """Change the model an agent runs; `{"model": null}` means the fleet's.

        Like renewing an identity: the value is written to the agent's own
        machine, a running agent restarts to take it, and a sleeping one stays
        asleep and takes it when it wakes. `fleet:write`, for the restart.

        **`202`, then a thread** (FLOTTA-99). Writing the value waits for Fly
        to restart a running agent, and the web app gives a call ten seconds:
        answering afterwards made a change that worked arrive as "the control
        plane did not answer". Refusals are answered first; the box's
        `model_change` says it is under way, and the timeline's `model_set` or
        `model_change_failed` how it ended.
        """
        from fastapi.responses import JSONResponse

        from flotta.provision import (
            ProvisionError,
            UpgradeFailed,
            begin_model_change,
            set_model,
        )

        if "model" not in body:
            raise HTTPException(
                status_code=422, detail='which model? Send {"model": null} for the fleet default.'
            )
        model = _checked_model(body.get("model"))
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            _refuse_custom(box, "choosing its model")
            went_ahead = _refuse_screen_held(
                store, box, token, force=force, verb="change the model of"
            )
            with _model_changes_lock:
                if box.id in _model_changes_running:
                    raise HTTPException(
                        status_code=409,
                        detail=f"{box.name} is already switching model; wait for that to finish.",
                    )
                try:
                    started = begin_model_change(box.id, model, store=store)
                except ProvisionError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                _model_changes_running.add(box.id)

            def change() -> None:
                # The guard is released whatever happens here, opening the
                # store included: only this thread releases it now, and a stuck
                # one refuses every later change until the process restarts.
                try:
                    inner = store_factory()
                    try:
                        set_model(box.id, model, store=inner)
                    except UpgradeFailed as exc:
                        # `set_model` recorded it.
                        _log.warning("changing %s's model failed: %s", box.name, exc)
                    finally:
                        inner.close()
                except Exception as exc:  # noqa: BLE001
                    # The box destroyed meanwhile, the store gone: recorded so
                    # the window does not say "restarting" until it goes stale.
                    _log.warning("changing %s's model failed: %s", box.name, exc)
                    _record_unfinished_change(store_factory, box.id, started["model"], exc)
                finally:
                    _model_changes_running.discard(box.id)

            handed_over = False
            try:
                if not background:
                    try:
                        result = set_model(box.id, model, store=store)
                    except UpgradeFailed as exc:
                        raise HTTPException(status_code=502, detail=str(exc)) from exc
                    except ProvisionError as exc:
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
                    went_ahead()
                    return {**result, "box": _with_meta(store, _scoped_box(store, token, box.id))}
                answer = {**started, "started": True, "box": _with_meta(store, box)}
                worker = threading.Thread(target=change, name=f"model-{box.name}", daemon=True)
                _provisioning.add(worker)
                worker.start()
                handed_over = True
                went_ahead()
                return JSONResponse(answer, status_code=202)
            except HTTPException:
                raise
            except Exception as exc:
                # It will never run: say so, rather than leave a change that
                # nothing is making showing as under way.
                _record_unfinished_change(store_factory, box.id, started["model"], exc)
                raise
            finally:
                if not handed_over:
                    _model_changes_running.discard(box.id)
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/size")
    def set_size_endpoint(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write, force: bool = False
    ) -> Any:
        """Give an agent's machine more or less memory (FLOTTA-157), keeping its disk.

        `{"memory_mb": 2048}`, one of `flotta.backend.MEMORY_SIZES_MB`; the CPUs
        follow from it on the substrate. **An owner's, or the operator's**, not
        a member's: the size is what the agency pays for the machine
        (`_require_owner`), so `fleet:write` alone is a 403.

        The model route's shape, for its reason (FLOTTA-99): a running agent
        restarts, which outlasts the web app's ten seconds, so the refusals
        come first, then `202` and a thread. The box's `size_change` says it is
        under way — the cue for an open conversation to expect the drop and
        reconnect — and the timeline's `size_set` or `size_change_failed` how
        it ended. An agent already that size is a `200` with `already_current`
        and no restart. A substrate that cannot resize (a local stand-in) is a
        `409`, and a size this machine cannot have a `422`, both before the 202.
        """
        from fastapi.responses import JSONResponse

        from flotta.provision import (
            InvalidSize,
            ProvisionError,
            UpgradeFailed,
            begin_resize,
            resize_box,
        )

        if "memory_mb" not in body:
            raise HTTPException(
                status_code=422, detail='how much memory? Send {"memory_mb": 2048}.'
            )
        memory_mb = _checked_memory(body.get("memory_mb"))
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            _require_owner(token, "resize an agent")
            went_ahead = _refuse_screen_held(store, box, token, force=force, verb="resize")
            with _resizes_lock:
                if box.id in _resizes_running:
                    raise HTTPException(
                        status_code=409,
                        detail=f"{box.name} is already being resized; wait for that to finish.",
                    )
                try:
                    started = begin_resize(box.id, memory_mb, store=store)
                except InvalidSize as exc:
                    # On the list, and still not a size this machine can have
                    # (a performance CPU needs 2 GB of its own).
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
                except ProvisionError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                if started.get("already_current"):
                    return {
                        "box_id": box.id,
                        "memory_mb": memory_mb,
                        "already_current": True,
                        "box": _with_meta(store, box),
                    }
                _resizes_running.add(box.id)

            def resize() -> None:
                # Released whatever happens, opening the store included: only
                # this thread releases it now (see `set_model_endpoint`).
                try:
                    inner = store_factory()
                    try:
                        resize_box(box.id, memory_mb, store=inner)
                    except UpgradeFailed as exc:
                        # `resize_box` recorded it.
                        _log.warning("resizing %s failed: %s", box.name, exc)
                    finally:
                        inner.close()
                except Exception as exc:  # noqa: BLE001
                    _log.warning("resizing %s failed: %s", box.name, exc)
                    _record_unfinished_resize(store_factory, box.id, memory_mb, exc)
                finally:
                    _resizes_running.discard(box.id)

            handed_over = False
            try:
                if not background:
                    try:
                        resize_box(box.id, memory_mb, store=store)
                    except UpgradeFailed as exc:
                        raise HTTPException(status_code=502, detail=str(exc)) from exc
                    except ProvisionError as exc:
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
                    went_ahead()
                    return {
                        "box_id": box.id,
                        "memory_mb": memory_mb,
                        "box": _with_meta(store, _scoped_box(store, token, box.id)),
                    }
                answer = {
                    "box_id": box.id,
                    "memory_mb": memory_mb,
                    "started": True,
                    "box": _with_meta(store, box),
                }
                worker = threading.Thread(target=resize, name=f"resize-{box.name}", daemon=True)
                _provisioning.add(worker)
                worker.start()
                handed_over = True
                went_ahead()
                return JSONResponse(answer, status_code=202)
            except HTTPException:
                raise
            except Exception as exc:
                # It will never run: say so, rather than leave "resizing" showing.
                _record_unfinished_resize(store_factory, box.id, memory_mb, exc)
                raise
            finally:
                if not handed_over:
                    _resizes_running.discard(box.id)
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/screen")
    def set_screen_endpoint(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write, force: bool = False
    ) -> Any:
        """Give an agent a screen, or take it away (FLOTTA-208): `{"screen": true}`.

        **On** for an agent below `SCREEN_MIN_MEMORY_MB` resizes it to that in
        the same restart, and the answer says so (`resized`, `memory_mb`).
        **Off** keeps the size; an owner can size it down afterwards. The size
        route refuses a screen agent anything smaller.

        `fleet:write` for turning it off, or on for an agent already big
        enough. **Turning it on when that resizes the agent is an owner's**
        (`_require_owner`, as `PUT /size` is): the size is what the agency pays.
        Creating one with a screen is a member's too, since naming no size is,
        and the screen's minimum is then the size it is made at. The size
        route's shape otherwise: refusals first, then `202` and a thread, with the box's
        `screen_change` (and `size_change`, when it resizes) saying it is under
        way and the timeline's `screen_set` or `screen_change_failed` how it
        ended. Already so is a `200` with `already_current`. Shares the resize
        guard, since both change the machine.
        """
        from fastapi.responses import JSONResponse

        from flotta.provision import (
            InvalidSize,
            ProvisionError,
            ScreenNeedsResize,
            UpgradeFailed,
            begin_screen_change,
            set_screen,
        )

        if "screen" not in body:
            raise HTTPException(
                status_code=422, detail='screen on or off? Send {"screen": true} or false.'
            )
        screen = _checked_screen(body.get("screen"))
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            _refuse_custom(box, "a screen")
            went_ahead = _refuse_screen_held(
                store, box, token, force=force, verb="change the screen of"
            )
            with _resizes_lock:
                if box.id in _resizes_running:
                    raise HTTPException(
                        status_code=409,
                        detail=f"{box.name} is already being changed; wait for that to finish.",
                    )
                owner = token is None or _is_operator(token) or token.allows(SCOPE_ORG_ADMIN)
                try:
                    started = begin_screen_change(box.id, screen, store=store, may_resize=owner)
                except ScreenNeedsResize as exc:
                    raise HTTPException(status_code=403, detail=str(exc)) from exc
                except InvalidSize as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
                except ProvisionError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                if started.get("already_current"):
                    return {**started, "box": _with_meta(store, box)}
                _resizes_running.add(box.id)

            def change() -> None:
                # Released whatever happens (see `set_model_endpoint`).
                try:
                    inner = store_factory()
                    try:
                        set_screen(box.id, screen, store=inner)
                    except UpgradeFailed as exc:
                        # `set_screen` recorded it.
                        _log.warning("changing %s's screen failed: %s", box.name, exc)
                    finally:
                        inner.close()
                except Exception as exc:  # noqa: BLE001
                    _log.warning("changing %s's screen failed: %s", box.name, exc)
                    _record_unfinished_screen(store_factory, box.id, started, exc)
                finally:
                    _resizes_running.discard(box.id)

            handed_over = False
            try:
                if not background:
                    try:
                        result = set_screen(box.id, screen, store=store)
                    except UpgradeFailed as exc:
                        # `set_screen` recorded it.
                        raise HTTPException(status_code=502, detail=str(exc)) from exc
                    except ProvisionError as exc:
                        # Refused after it was begun (the box changed underneath):
                        # ended on the timeline, or it reads as under way and
                        # holds back every resize until it goes stale.
                        _record_unfinished_screen(store_factory, box.id, started, exc)
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
                    went_ahead()
                    return {**result, "box": _with_meta(store, _scoped_box(store, token, box.id))}
                answer = {**started, "started": True, "box": _with_meta(store, box)}
                worker = threading.Thread(target=change, name=f"screen-{box.name}", daemon=True)
                _provisioning.add(worker)
                worker.start()
                handed_over = True
                went_ahead()
                return JSONResponse(answer, status_code=202)
            except HTTPException:
                raise
            except Exception as exc:
                _record_unfinished_screen(store_factory, box.id, started, exc)
                raise
            finally:
                if not handed_over:
                    _resizes_running.discard(box.id)
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/connection")
    def repair_connection_endpoint(
        box_id: str, token: Token | None = needs_write, force: bool = False
    ) -> Any:
        """Point an agent's machine at this control plane, as itself (FLOTTA-98).

        For an agent whose machine still calls an old control plane, or carries
        an old box id — every agent re-registered after the Railway move. See
        `provision.repair_connection`.

        `fleet:write`, like renewing an identity, which this includes: it
        restarts a running agent. The operator reaches any org's agent
        (`_operated_box`), because a broken connection is the fleet's to fix.

        **`202`, then a thread**, for the reason upgrades are: a running agent
        restarts twice, and the web app gives a call ten seconds. The refusals
        a caller can act on are answered first; the outcome is the timeline's
        `connection_repaired` or `connection_repair_failed`.
        """
        from fastapi.responses import JSONResponse

        from flotta.auth import resolve_signing_key
        from flotta.provision import ProvisionError, UpgradeFailed, repair_connection

        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            if is_terminal("box", box.status) or box.status == "provisioning" or not box.endpoint:
                raise HTTPException(
                    status_code=409,
                    detail=f"box {box.name} has no settled machine to repair ({box.status}).",
                )
            went_ahead = _refuse_screen_held(store, box, token, force=force, verb="restart")
            if not (os.environ.get("FLOTTA_CONTROL_URL") or "").strip():
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "this control plane does not know its own address. Set "
                        "$FLOTTA_CONTROL_URL where it runs, then repair again."
                    ),
                )
            if not resolve_signing_key():
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "no signing key is configured, so there is no identity to issue. "
                        "Set $FLOTTA_SIGNING_KEY where the control plane runs."
                    ),
                )
            if not background:
                try:
                    repaired = repair_connection(box.id, store=store)
                    went_ahead()
                    return repaired
                except UpgradeFailed as exc:
                    raise HTTPException(status_code=502, detail=str(exc)) from exc
                except ProvisionError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

        def repair() -> None:
            inner = store_factory()
            try:
                repair_connection(box.id, store=inner)
            except Exception as exc:  # noqa: BLE001
                # `repair_connection` writes the failure event before raising.
                _log.warning("repairing %s failed: %s: %s", box.name, type(exc).__name__, exc)
            finally:
                inner.close()

        worker = threading.Thread(target=repair, name=f"repair-{box.name}", daemon=True)
        _provisioning.add(worker)
        worker.start()
        went_ahead()
        return JSONResponse({"box_id": box.id, "name": box.name, "started": True}, status_code=202)

    def _move_provider(box_id: str, token: Token | None, *, join: bool, force: bool) -> Any:
        """The two routes below. `202`, then a thread: a running agent restarts twice."""
        from fastapi.responses import JSONResponse

        from flotta.provision import (
            OrgSuspended,
            ProvisionError,
            UpgradeFailed,
            gateway_url,
            join_gateway,
            leave_gateway,
            movable_box,
        )

        move = join_gateway if join else leave_gateway
        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            _refuse_custom(box, "moving it on or off the gateway")
            if not _is_operator(token):
                raise HTTPException(
                    status_code=403, detail="only the fleet's operator may move an agent"
                )
            if join and not gateway_url():
                raise HTTPException(
                    status_code=409,
                    detail="there is no gateway. Set $FLOTTA_GATEWAY_URL where this runs.",
                )
            went_ahead = _refuse_screen_held(store, box, token, force=force, verb="restart")
            try:
                movable_box(box.id, store)
            except OrgSuspended as exc:
                raise HTTPException(status_code=402, detail=str(exc)) from exc
            except ProvisionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not background:
                try:
                    moved = move(box.id, store=store)
                    went_ahead()
                    return moved
                except UpgradeFailed as exc:
                    raise HTTPException(status_code=502, detail=str(exc)) from exc
                except ProvisionError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

        def run() -> None:
            inner = store_factory()
            try:
                move(box.id, store=inner)
            except Exception as exc:  # noqa: BLE001
                # A failed write leaves an event first; a refusal is why it was refused.
                _log.warning("moving %s failed: %s: %s", box.name, type(exc).__name__, exc)
            finally:
                inner.close()

        worker = threading.Thread(target=run, name=f"move-{box.name}", daemon=True)
        _provisioning.add(worker)
        worker.start()
        went_ahead()
        return JSONResponse({"box_id": box.id, "name": box.name, "started": True}, status_code=202)

    @app.post("/api/boxes/{box_id}/gateway")
    def join_gateway_endpoint(
        box_id: str, token: Token | None = needs_write, force: bool = False
    ) -> Any:
        """Move an agent onto the model gateway, and take the fleet's key off it.

        The operator's: this is the fleet's bill and the fleet's key. Its outcome is
        the timeline's `gateway_joined` or `gateway_move_failed`. See
        `provision.join_gateway`.
        """
        return _move_provider(box_id, token, join=True, force=force)

    @app.delete("/api/boxes/{box_id}/gateway")
    def leave_gateway_endpoint(
        box_id: str, token: Token | None = needs_write, force: bool = False
    ) -> Any:
        """Put an agent back on the provider directly: the way back."""
        return _move_provider(box_id, token, join=False, force=force)

    @app.post("/api/boxes/{box_id}/identity")
    def rotate_identity_endpoint(
        box_id: str, token: Token | None = needs_write, force: bool = False
    ) -> Any:
        """Give an agent a fresh identity token, written to its own machine.

        Replaces a recipe that wrote the token to whichever Fly app `.env`
        named — the image-build app, on the live fleet — so a rotation run from
        a laptop silently did nothing to the agent it named. The control plane
        knows where each agent lives, which is why the verb belongs here and
        the recipe is now a caller of it.

        `fleet:write`, like upgrading: it restarts a running agent. A sleeping
        one stays asleep. Synchronous, because a sleeping agent — most of them —
        answers in seconds, and a running one in about the time it takes to
        restart, which the app waits for.
        """
        from flotta.provision import ProvisionError, UpgradeFailed, rotate_identity

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            went_ahead = _refuse_screen_held(store, box, token, force=force, verb="restart")
            try:
                rotated = rotate_identity(box.id, store=store)
                went_ahead()
                return rotated
            except UpgradeFailed as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            except ProvisionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/author")
    def refresh_author_endpoint(box_id: str, token: Token | None = needs_write) -> Any:
        """Re-decide whose name goes on an agent's commits, on its machine.

        A connect, a reconnect or a disconnect does this for every box of its
        scope by itself (`_refresh_authors`); this is the verb for the rest —
        a fleet PAT that changed hands, an agent from before FLOTTA-105 — and
        the one an agency owner has, since the runbook's `flyctl machine
        update` is the operator's. See `provision.refresh_author`.

        `fleet:write`, like renewing an identity: a running agent restarts.
        The operator reaches any org's agent (`_operated_box`). Synchronous,
        for the reason renewing an identity is: a sleeping agent, which is
        most of them, answers in seconds, and nothing is rewritten when the
        machine already says what the rule decides. A button in front of this
        should background it first, the way upgrades were.
        """
        from flotta.provision import ProvisionError, UpgradeFailed, refresh_author

        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            try:
                return refresh_author(box.id, store=store)
            except UpgradeFailed as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            except ProvisionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/image")
    def set_image_endpoint(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Move a custom agent onto another of the agency's images: `{"image": "..."}` (M17.1).

        Its disk is kept; the timeline's `reimaged` says what it ran before,
        which is the way back. A Hermes agent is 409: its image is the fleet's.
        Synchronous, like an upgrade, and for the same reason it is a known
        limit: a running agent restarts.
        """
        from flotta.provision import ProvisionError, UpgradeFailed, set_custom_image

        image = (body or {}).get("image")
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            try:
                result = set_custom_image(
                    box.id, image if isinstance(image, str) else "", store=store
                )
            except UpgradeFailed as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            except CustomRuntimeRefused:
                raise
            except ProvisionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"box": _with_meta(store, _scoped_box(store, token, box.id)), **result}
        finally:
            store.close()

    def _upgrade_view(store: Any, box_id: str) -> dict[str, Any]:
        from flotta.upgrades import upgrade_dict

        return {
            "open": upgrade_dict(store.open_upgrade(box_id)),
            "last": upgrade_dict(store.last_finished_upgrade(box_id)),
        }

    @app.post("/api/boxes/{box_id}/upgrade")
    def upgrade_box_endpoint(
        box_id: str,
        body: dict[str, Any] | None = None,
        token: Token | None = needs_write,
        force: bool = False,
    ) -> Any:
        """Ask for an agent to move onto a new image, keeping its disk (FLOTTA-319).

        `fleet:write` rather than `box:destroy`: this is the *opposite* of
        destroying — the volume is what it exists to preserve.

        **A request, not a re-image.** It answers `202` with the agent's upgrade
        request, and the reconcile loop applies it once the agent is asleep:
        snapshot, new image, boot and check, asleep again, or back onto the old
        image if the check fails (`flotta.upgrades`). Asking again returns the
        same request, so a second click is harmless; asking for another image
        replaces one still waiting. An agent that is awake is never restarted
        by this. `force` is accepted and changes nothing: a held screen only
        makes the request wait, like any agent that is awake.

        409 for what the caller can act on: an agent that can never be
        upgraded, an image production may not take (`ImageNotStaged`), or an
        upgrade to another image being applied right now.
        """
        from fastapi.responses import JSONResponse

        from flotta.store import UpgradeBusyError
        from flotta.upgrades import ImageNotStaged, UpgradeRefused, request, upgrade_dict

        image = str((body or {}).get("image") or "").strip() or None
        if image is not None and not _is_operator(token):
            # Before any box is read. An image is code that boots with the
            # fleet's secrets on the operator's account; an agency moves onto
            # the fleet's own image by leaving this out.
            raise HTTPException(
                status_code=403,
                detail=(
                    "only the fleet's operator may choose the image an agent runs. "
                    "Leave `image` out to move onto the fleet's image."
                ),
            )
        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            _refuse_custom(box, "an upgrade onto the fleet's image (change its image instead)")
            try:
                upgrade, created = request(
                    store,
                    box.id,
                    image=image,
                    requested_by=token.subject if token else None,
                )
            except (UpgradeRefused, ImageNotStaged) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except UpgradeBusyError as exc:
                # A string, as every refusal here is: the web app shows `detail`.
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return JSONResponse(
                {
                    "box_id": box.id,
                    "box": _box_dict(box),
                    "image": upgrade.image,
                    "started": False,
                    "queued": True,
                    "created": created,
                    "upgrade": upgrade_dict(upgrade),
                },
                status_code=202,
            )
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/upgrade")
    def get_box_upgrade(box_id: str, token: Token | None = needs_read) -> Any:
        """The agent's upgrade request that is open, and the last that finished."""
        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            return {"box_id": box.id, **_upgrade_view(store, box.id)}
        finally:
            store.close()

    @app.delete("/api/boxes/{box_id}/upgrade")
    def cancel_box_upgrade(box_id: str, token: Token | None = needs_write) -> Any:
        """Call back the agent's queued upgrade. One being applied answers 409."""
        from flotta.store import UpgradeBusyError
        from flotta.upgrades import cancel, upgrade_dict

        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            try:
                canceled = cancel(store, box.id, by=token.subject if token else None)
            except UpgradeBusyError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"box_id": box.id, "canceled": upgrade_dict(canceled)}
        finally:
            store.close()

    @app.get("/api/rollouts")
    def list_rollouts(token: Token | None = needs_read) -> Any:
        """Every-agent upgrades, newest first, each with its agents (operator only)."""
        _require_operator(token, "see the fleet's rollouts")
        from flotta.upgrades import rollout_dict

        store = store_factory()
        try:
            return {"rollouts": [rollout_dict(store, r) for r in store.list_rollouts(limit=5)]}
        finally:
            store.close()

    @app.post("/api/rollouts", status_code=202)
    def create_rollout(
        body: dict[str, Any] | None = None, token: Token | None = needs_write
    ) -> Any:
        """Queue every agent onto the fleet's image, the operator's own first (FLOTTA-319).

        Each agent is upgraded only while it sleeps, and checked. Client agents
        wait until the operator's own have passed, and one that does not pass
        stops the rollout. 409 when one is under way, when there is no agent of
        the operator's own to try it on, or for an image staging has not passed.
        """
        _require_operator(token, "update every agent")
        from flotta.provision import _fleet_image
        from flotta.store import BuildInProgressError
        from flotta.upgrades import ImageNotStaged, UpgradeRefused, rollout_dict, start_rollout

        image = str((body or {}).get("image") or "").strip() or _fleet_image()
        if not image:
            raise HTTPException(status_code=409, detail="no fleet image to move agents onto")
        store = store_factory()
        try:
            try:
                rollout, report = start_rollout(
                    store, image=image, requested_by=token.subject if token else None
                )
            except (UpgradeRefused, ImageNotStaged, BuildInProgressError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"rollout": rollout_dict(store, rollout), "agents": report}
        finally:
            store.close()

    def confine_to_box(token: Token | None, box: Any, action: str) -> None:
        """Refuse a box token acting on any box but its own.

        Scopes say what a token may do, never to which box. A `box:` subject
        lives on a machine whose agent has root, so without this one box's
        token would reach every other box's grants. Any other subject — an
        operator — is unrestricted.
        """
        claimed = subject_box(token.subject) if token else None
        if claimed is not None and claimed not in {box.id, box.name}:
            raise HTTPException(
                status_code=403,
                detail=f"token for box {claimed!r} cannot {action} box {box.name!r}",
            )

    @app.get("/api/boxes/{box_id}/git-credential/repos")
    def git_credential_repos(box_id: str, token: Token | None = needs_git) -> Any:
        """The repositories this box may get a git credential for (FLOTTA-61).

        **For the agent, asked with its own token.** Asked which repositories
        it could reach, eng-r ran seven shell commands and three failed: the
        box has no fleet store and no signing key, correctly, and nothing told
        it the answer. `GET /repos` has it, but behind `fleet:read`, and a box
        holds only `git:credential`.

        So this is the same list under the scope the box already has, confined
        the same way minting is. Not `fleet:read` added to box tokens: that
        would let an agent read every box in the fleet to learn its own grants.
        Read-only, and names nothing the credential endpoint would not already
        refuse or allow — a box that can mint for a repository can learn that
        it can by trying.
        """
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "list the repositories of")
            return {"box_id": box.id, "name": box.name, "repos": store.usable_repos(box.id)}
        finally:
            store.close()

    async def _deliver(peer_name: str, text: str, *, title: str) -> str:
        """The default delivery: through the front door, as the app would.

        Mints its own short-lived `box:chat` token, which exists for seconds
        inside this process — never on a box, which is the entire point of
        relaying rather than handing one out.

        **It carries the peer's tenancy** (M11.6b), read from the same address
        the door will read: the door admits a token to its own org and client
        only, so a relay token without the claims reaches the default org's
        agents and no tenant's. With them, it reaches the one client the two
        agents share and nothing else.
        """
        if not key:
            raise HTTPException(
                status_code=503,
                detail=f"no ${SIGNING_KEY_ENV} configured on the control plane; "
                f"agents cannot message each other without one",
            )
        _, client, org = parse_address(peer_name)
        tenancy = (
            {} if (org, client) == (DEFAULT_ORG, DEFAULT_CLIENT) else {"org": org, "client": client}
        )
        token = mint(
            subject="relay",
            scopes={SCOPE_BOX_CHAT},
            ttl_s=int(RELAY_TIMEOUT_S) + 60,
            key=key,
            **tenancy,
        )
        return await deliver_through_door(
            peer_name, text, token=token, title=title, timeout_s=RELAY_TIMEOUT_S
        )

    carry = deliver if deliver is not None else _deliver

    # -- runs (M14.2) ----------------------------------------------------------
    #
    # Work an agent does on its own: asked for here, delivered by the run loop
    # (`flotta.runner`), read back with its steps and what it cost. The
    # agency's, and a client's own systems' (a token for that client with
    # `fleet:write`). A client's people read their own client's, without the
    # agency's words and never a conversation (D29, and FLOTTA-285 for the
    # people who talk to its agents, which D21 had refused).

    def _run_reader(token: Token | None, *, portal: bool = False) -> bool:
        """Not a client's people: a token confined to a client that can't change it.

        An API key is a client's systems, not its people, and reads its own
        agent's runs only (`_scoped_box`, `_scoped_run`). With `portal`, a
        client's people read their own client's: a viewer (D29) and a user
        (FLOTTA-285) alike, without the agency's words (`_run_view`). True for
        them. Any other token confined to a client that can't change it reads
        none, and without `portal` neither do they.
        """
        if token is not None and token.allows(SCOPE_RUN_CREATE) and token.box is not None:
            return False
        if portal and (_portal_reader(token) or _client_user(token)):
            return True
        if token is not None and token.client is not None and not token.allows(SCOPE_FLEET_WRITE):
            raise HTTPException(status_code=403, detail="runs are the agency's to see")
        return False

    def _cost_shown(store: Any, token: Token | None, org: str, client: str | None) -> bool:
        """Whether a client's person reads what a run cost: a viewer, once the
        agency shows that client its spend (D29). A user never: the switch is
        about what its viewers see."""
        return (
            client is not None and _portal_reader(token) and store.client_spend_shown(org, client)
        )

    def _scoped_run(store: Any, token: Token | None, run_id: str) -> Any:
        """A run `token` may read, or 404, as `_scoped_box` is for a box."""
        run = store.get_run(run_id)
        if run is None or (
            token is not None
            and (
                admits_tenant(token, org=run.org, client=run.client) is not None
                or (token.box is not None and token.box != run.box_id)
            )
        ):
            raise HTTPException(status_code=404, detail=f"no run {run_id!r}")
        return run

    def _run_view(
        run: Any,
        cost: Any = None,
        approvals: Any = None,
        handoff: Any = False,
        *,
        viewer: bool = False,
        spend_shown: bool = False,
        trigger_name: str | None = None,
    ) -> dict[str, Any]:
        """A run as JSON. For a client's people (`viewer`: D29, FLOTTA-285),
        without the agency's words or an error's (`client_words`), and with its
        cost only where the agency shows the client's viewers that (`_cost_shown`).

        `trigger_name` is what the agency called the schedule or webhook that
        started it (FLOTTA-286, `store.trigger_names`), null when it has no
        name. It is the one thing of a trigger a client's people read: the
        agency wrote it for them, where the prompt is the agency's own words."""
        from dataclasses import asdict

        view = asdict(run)
        view["trigger_name"] = trigger_name
        if viewer:
            for field in RUN_FIELDS_WITHHELD:
                view.pop(field, None)
            view["output"] = client_words.run_output(run.status, run.output)
            if not spend_shown:
                cost = None
        if cost is not None:
            view["cost"] = asdict(cost)
        if approvals is not None:
            view["approvals"] = [asdict(a) for a in approvals]
            view["waiting_approval"] = any(a.status == "waiting" for a in approvals)
        if handoff is not False:
            # Waiting for a person on its screen (FLOTTA-213), not failing.
            view["waiting_handoff"] = asdict(handoff) if handoff is not None else None
        return view

    def _run_views(
        store: Any, runs: Any, costs: Any, *, viewer: bool, spend_shown: bool
    ) -> list[dict[str, Any]]:
        """A list of runs as JSON, each with its trigger's name, in one read."""
        names = store.trigger_names(runs)
        return [
            _run_view(
                r, costs[r.id], viewer=viewer, spend_shown=spend_shown, trigger_name=names.get(r.id)
            )
            for r in runs
        ]

    @app.post("/api/boxes/{box_id}/runs", status_code=202)
    def create_run(box_id: str, body: dict[str, Any], token: Token | None = needs_run_write) -> Any:
        """Ask an agent for a piece of work: `{prompt, input?}`. It waits in
        `pending` until its agent is free; read it at `/api/runs/{id}`."""
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise HTTPException(status_code=422, detail="a run needs a prompt: what to do")
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            try:
                run = store.create_run(box.id, prompt, trigger_kind="api", input=body.get("input"))
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=f"no box {box_id!r}") from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            store.add_event(
                "task",
                run.id,
                "created",
                {"trigger": "api", "by": token.subject if token else None},
            )
            return _run_view(run)
        finally:
            store.close()

    def _runs_since(raw: str | None) -> datetime | None:
        """`?since=`: a day (its midnight in UTC) or a moment that says its zone."""
        if raw is None:
            return None
        from flotta.usage_report import BadReport, parse_instant

        try:
            return parse_instant(raw, "since")
        except BadReport as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    def _runs_status(raw: str | None) -> list[str] | None:
        """`?status=`: the run statuses wanted, comma-separated."""
        if raw is None:
            return None
        wanted = [part.strip() for part in raw.split(",") if part.strip()]
        unknown = [s for s in wanted if s not in TASK_STATUSES]
        if unknown or not wanted:
            known = ", ".join(sorted(TASK_STATUSES))
            raise HTTPException(status_code=422, detail=f"status must be some of: {known}")
        return wanted

    @app.get("/api/boxes/{box_id}/runs")
    def list_box_runs(
        box_id: str,
        limit: int = 50,
        since: str | None = None,
        status: str | None = None,
        token: Token | None = needs_run_read,
    ) -> Any:
        """An agent's runs, newest first, each with what it cost; `?since=` the
        ones made from then on, `?status=failed,budget_blocked` those that
        ended so."""
        after = _runs_since(since)
        statuses = _runs_status(status)
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            viewer = _run_reader(token, portal=True)
            runs = store.list_runs(
                org=box.org,
                box=box.id,
                since=after,
                statuses=statuses,
                limit=min(limit, 200),
                exclude_kinds=VIEWER_HIDDEN_KINDS if viewer else (),
            )
            costs = store.run_costs(runs)
            shown = viewer and _cost_shown(store, token, box.org, box.client)
            return {"runs": _run_views(store, runs, costs, viewer=viewer, spend_shown=shown)}
        finally:
            store.close()

    @app.get("/api/clients/{client_id}/runs")
    def list_client_runs(
        client_id: str,
        limit: int = 50,
        since: str | None = None,
        status: str | None = None,
        token: Token | None = needs_read,
    ) -> Any:
        """A client's runs in the caller's org, newest first, each with what it
        cost; `?since=` the ones made from then on, `?status=` those that ended
        one of these ways."""
        org = (token.org if token else None) or DEFAULT_ORG
        if token is not None and token.client is not None and token.client != client_id:
            raise HTTPException(status_code=404, detail=f"no client {client_id!r}")
        viewer = _run_reader(token, portal=True)
        after = _runs_since(since)
        statuses = _runs_status(status)
        store = store_factory()
        try:
            runs = store.list_runs(
                org=org,
                client=client_id,
                since=after,
                statuses=statuses,
                limit=min(limit, 200),
                exclude_kinds=VIEWER_HIDDEN_KINDS if viewer else (),
            )
            costs = store.run_costs(runs)
            shown = viewer and _cost_shown(store, token, org, client_id)
            return {"runs": _run_views(store, runs, costs, viewer=viewer, spend_shown=shown)}
        finally:
            store.close()

    @app.get("/api/runs")
    def list_org_runs(
        limit: int = 50,
        since: str | None = None,
        status: str | None = None,
        token: Token | None = needs_read,
    ) -> Any:
        """The caller's agency's runs, across its clients and agents, newest
        first, each with what it cost (FLOTTA-250); `?since=` and `?status=` as
        an agent's and a client's lists take them, so `?status=pending,running`
        is the work under way and waiting. For someone confined to a client,
        that client's runs and no other's."""
        org = (token.org if token else None) or DEFAULT_ORG
        client = token.client if token is not None else None
        viewer = _run_reader(token, portal=True)
        after = _runs_since(since)
        statuses = _runs_status(status)
        store = store_factory()
        try:
            runs = store.list_runs(
                org=org,
                client=client,
                since=after,
                statuses=statuses,
                limit=min(limit, 200),
                exclude_kinds=VIEWER_HIDDEN_KINDS if viewer else (),
            )
            costs = store.run_costs(runs)
            shown = viewer and _cost_shown(store, token, org, client)
            return {"runs": _run_views(store, runs, costs, viewer=viewer, spend_shown=shown)}
        finally:
            store.close()

    def _run_about(store: Any, run: Any) -> str:
        """A run in a line: its request's title, else the first line it was given."""
        about = ""
        if run.trigger_kind == "request" and run.trigger_id:
            request = store.box_request(run.box_id, run.trigger_id)
            about = request.title if request is not None else ""
        if run.trigger_kind == "notice" and isinstance(run.input, dict):
            notice = run.input.get("notice")
            about = str(notice.get("headline") or "") if isinstance(notice, dict) else ""
        if not about:
            lines = (line.strip() for line in run.prompt.splitlines())
            about = next((line for line in lines if line), "")
        return about[:160]

    @app.get("/api/working")
    def list_working(box: str | None = None, token: Token | None = needs_read) -> Any:
        """What each of the caller's agents is doing now (FLOTTA-250): one entry
        per agent with a run under way, `?box=` for one agent. An agent not
        listed is doing nothing: asleep, or awake and idle.

        A conversation's turn is said to be one and no more: what was said in
        it is on the agent's machine and is not this route's to repeat. A
        client's people (D29, FLOTTA-285) are told of no conversation, and
        never what the agency asked for, as in the runs they read."""
        org = (token.org if token else None) or DEFAULT_ORG
        client = token.client if token is not None else None
        viewer = _run_reader(token, portal=True)
        store = store_factory()
        try:
            one = _scoped_box(store, token, box) if box is not None else None
            names = {b.id: b.name for b in _scoped_boxes(store, token)}
            runs = store.list_runs(
                org=org,
                client=client,
                box=one.id if one is not None else None,
                statuses=("running",),
                limit=500,
                exclude_kinds=VIEWER_HIDDEN_KINDS if viewer else (),
            )
            return {
                "working": [
                    {
                        "box_id": run.box_id,
                        "box": names.get(run.box_id),
                        "client": run.client,
                        "run_id": run.id,
                        "trigger_kind": run.trigger_kind,
                        "about": None
                        if viewer
                        else ("" if run.trigger_kind == "chat" else _run_about(store, run)),
                        "started_at": run.started_at,
                    }
                    for run in runs
                ]
            }
        finally:
            store.close()

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, token: Token | None = needs_run_read) -> Any:
        """One run: what started it, what it was given, its steps, its reply and its cost."""
        store = store_factory()
        try:
            run = _scoped_run(store, token, run_id)
            viewer = _run_reader(token, portal=True)
            if viewer and run.trigger_kind in VIEWER_HIDDEN_KINDS:
                # Someone's conversation: not a viewer's to read, nor to know of.
                raise HTTPException(status_code=404, detail=f"no run {run_id!r}")
            return _run_view(
                run,
                store.run_cost(run.id),
                store.run_approvals(run.id),
                store.open_handoff_of_run(run.id) if run.trigger_kind != "chat" else None,
                viewer=viewer,
                spend_shown=viewer and _cost_shown(store, token, run.org, run.client),
                trigger_name=store.trigger_names([run]).get(run.id),
            )
        finally:
            store.close()

    # -- a client's trail and its report's numbers (M16.3) --------------------

    def _client_reader(token: Token | None, client_id: str, *, people: bool) -> tuple[str, bool]:
        """`(org, viewer)` for a read of one client's history, or a refusal.

        The agency's, or a client's own systems' (`fleet:write` on it). With
        `people`, a client's viewer too (D29); a client user never.
        """
        org = (token.org if token else None) or DEFAULT_ORG
        if token is not None and (token.box is not None or subject_box(token.subject)):
            raise HTTPException(status_code=403, detail="an agent reads no client's history")
        if token is not None and token.client is not None and token.client != client_id:
            raise HTTPException(status_code=404, detail=f"no client {client_id!r}")
        if people and _portal_reader(token):
            return org, True
        if token is not None and token.client is not None and not token.allows(SCOPE_FLEET_WRITE):
            raise HTTPException(
                status_code=403, detail="a client's history is the agency's to read"
            )
        return org, False

    @app.get("/api/clients/{client_id}/audit")
    def client_audit_trail(
        client_id: str,
        from_: str | None = Query(default=None, alias="from"),
        to: str | None = None,
        token: Token | None = needs_read,
    ) -> Any:
        """What happened for a client, oldest first: runs, approvals answered,
        requests, pull requests and its agents' own events. `from` and `to` as
        days or moments, at most 92 days apart; the last 30 days if not named.

        A client's viewer reads its own, without the agency's words and
        without conversations (D29). `flotta.client_audit`.
        """
        from flotta.client_audit import BadWindow, audit
        from flotta.usage_report import BadReport, parse_instant

        org, viewer = _client_reader(token, client_id, people=True)
        now = datetime.now(UTC)
        try:
            until = parse_instant(to, "to") if to else now
            since = parse_instant(from_, "from") if from_ else until - timedelta(days=30)
        except BadReport as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            if store.get_client(org, client_id) is None:
                raise HTTPException(status_code=404, detail=f"no client {client_id!r}")
            try:
                return audit(
                    store, org=org, client=client_id, since=since, until=until, viewer=viewer
                )
            except BadWindow as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/clients/{client_id}/report-data")
    def client_report_data(
        client_id: str,
        period: str,
        org: str | None = None,
        token: Token | None = needs_report_read,
    ) -> Any:
        """The numbers a client's monthly report is made from, for `period`
        (`YYYY-MM`): runs by outcome per agent, conversations, approvals
        answered, requests, pull requests, failures, spend and its limit. The
        agency's; the hosted product decides what of it a client is shown."""
        from flotta.client_audit import BadWindow, report_data

        if (token is not None and is_report_sender(token)) or (_is_operator(token) and org):
            # The report schedule (M16.8) names the org: it is every org's. So
            # may the operator, whose schedule runs against a keyless local
            # control plane under `just dev`.
            if not org:
                raise HTTPException(status_code=422, detail="name the org: ?org=")
            org_id = org
        else:
            org_id, _ = _client_reader(token, client_id, people=False)
        org = org_id
        store = store_factory()
        try:
            if store.get_client(org, client_id) is None:
                raise HTTPException(status_code=404, detail=f"no client {client_id!r}")
            try:
                return report_data(store, org=org, client=client_id, period=period)
            except BadWindow as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    # -- a client's monthly report: where it goes, its note, its send (M16.4) --
    #
    # The agency's, all of it: the hosted product writes the report and sends
    # it; this keeps what has to outlive a request. A send is recorded before
    # the email goes, once (409 after), so two senders never both send it.

    def _report_keeper(token: Token | None, org_id: str, *, sender: bool = False) -> None:
        """404 unless the operator or the org's own agency; a client's people are refused.

        With `sender`, the hosted product's report schedule too (`report:send`,
        M16.8), for any org; on any other route it is refused like a stranger.
        """
        if _is_operator(token):
            return
        assert token is not None
        if sender and is_report_sender(token):
            return
        if (token.org or DEFAULT_ORG) != org_id or subject_box(token.subject) is not None:
            raise HTTPException(status_code=404, detail=f"no org {org_id!r}")
        if token.client is not None:
            raise HTTPException(status_code=403, detail="a client's report is the agency's")

    def _period(raw: str) -> str:
        from flotta.client_audit import BadWindow, month_window

        try:
            month_window(raw)
        except BadWindow as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return raw

    def _settings_view(settings: Any) -> dict[str, Any]:
        """Where a client's report goes; nobody, and never by itself, if unset."""
        if settings is None:
            return {"recipients": [], "auto_send_after_days": None}
        return {
            "recipients": settings.recipients,
            "auto_send_after_days": settings.auto_send_after_days,
        }

    def _report_view(store: Any, report: Any) -> dict[str, Any]:
        from dataclasses import asdict

        return {
            **asdict(report),
            "settings": _settings_view(store.report_settings(report.org, report.client)),
        }

    def _report_client(store: Any, org_id: str, client_id: str) -> Any:
        client = store.get_client(org_id, client_id)
        if client is None:
            raise HTTPException(status_code=404, detail=f"no client {client_id!r}")
        return client

    @app.get("/api/report-runs")
    def report_runs(period: str, token: Token | None = needs_report_read) -> Any:
        """Every report due for `period`, for the hosted product's schedule (M16.8).

        Each active org with clients: its name, its owners' emails (who are told
        the reports are ready, and who a report's replies go to), and each
        client's report as kept (status, version) with where it goes. Only
        `report:send`, or the operator: nothing in it is any one agency's to read.
        """
        if not (_is_operator(token) or (token is not None and is_report_sender(token))):
            raise HTTPException(status_code=403, detail="the report schedule's alone")
        period = _period(period)
        store = store_factory()
        try:
            runs = []
            for org in store.list_orgs(status="active"):
                # The operator's own fleet has no clients to report to.
                clients = [] if org.id == DEFAULT_ORG else store.list_clients(org.id)
                if not clients:
                    continue
                owners = []
                for m in store.members_of(org.id):
                    if m.role != "owner":
                        continue
                    user = store.get_user(m.user_id)
                    if user is not None:
                        owners.append(user.email)
                runs.append(
                    {
                        "org": org.id,
                        "name": org.name,
                        "owners": owners,
                        "clients": [
                            {
                                "id": c.id,
                                "name": c.name,
                                "spend_shown": store.client_spend_shown(org.id, c.id),
                                "report": _report_view(
                                    store, store.client_report(org.id, c.id, period)
                                ),
                            }
                            for c in clients
                        ],
                    }
                )
            return {"period": period, "orgs": runs}
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}/clients/{client_id}/report-settings")
    def get_report_settings(org_id: str, client_id: str, token: Token | None = needs_read) -> Any:
        """Who a client's report goes to, and whether it sends itself."""
        _report_keeper(token, org_id)
        store = store_factory()
        try:
            _report_client(store, org_id, client_id)
            return _settings_view(store.report_settings(org_id, client_id))
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/clients/{client_id}/report-settings")
    def put_report_settings(
        org_id: str, client_id: str, body: dict[str, Any], token: Token | None = needs_admin
    ) -> Any:
        """`{recipients: [email, ...], auto_send_after_days: n | null}`, owner only.

        At most five people. `auto_send_after_days` sends a draft that many days
        after its month ends, if nobody has; null (the default) never does.
        """
        from flotta.store import InvalidAccountError

        _admin_of(token, org_id)
        recipients = body.get("recipients", [])
        if not isinstance(recipients, list):
            raise HTTPException(status_code=422, detail="recipients is a list of emails")
        store = store_factory()
        try:
            _report_client(store, org_id, client_id)
            try:
                settings = store.set_report_settings(
                    org_id,
                    client_id,
                    recipients=recipients,
                    auto_send_after_days=body.get("auto_send_after_days"),
                )
            except (InvalidAccountError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return _settings_view(settings)
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}/reports")
    def list_reports(org_id: str, period: str, token: Token | None = needs_read) -> Any:
        """Every client's report for `period` (`YYYY-MM`), drafts nobody wrote included."""
        _report_keeper(token, org_id)
        period = _period(period)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            return {
                "org": org_id,
                "period": period,
                "reports": [_report_view(store, r) for r in store.client_reports(org_id, period)],
            }
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}/clients/{client_id}/reports/{period}")
    def get_report(
        org_id: str, client_id: str, period: str, token: Token | None = needs_report_read
    ) -> Any:
        """One client's report for one month: its note, version and send."""
        _report_keeper(token, org_id, sender=True)
        period = _period(period)
        store = store_factory()
        try:
            _report_client(store, org_id, client_id)
            return _report_view(store, store.client_report(org_id, client_id, period))
        finally:
            store.close()

    @app.put("/api/orgs/{org_id}/clients/{client_id}/reports/{period}")
    def put_report(
        org_id: str,
        client_id: str,
        period: str,
        body: dict[str, Any],
        token: Token | None = needs_write,
    ) -> Any:
        """`{note, version}`: the agency's "what we changed this month".

        `version` is the one read; a report changed since, or sent, is a 409.
        """
        from flotta.store import ReportConflictError

        _report_keeper(token, org_id)
        period = _period(period)
        note, version = body.get("note"), body.get("version")
        if not isinstance(note, str) or not isinstance(version, int) or isinstance(version, bool):
            raise HTTPException(status_code=422, detail='send {"note": "...", "version": n}')
        store = store_factory()
        try:
            _report_client(store, org_id, client_id)
            try:
                report = store.write_report_note(
                    org_id, client_id, period, note=note, version=version
                )
            except ReportConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return _report_view(store, report)
        finally:
            store.close()

    @app.post("/api/orgs/{org_id}/clients/{client_id}/reports/{period}/sent")
    def mark_report_sent(
        org_id: str,
        client_id: str,
        period: str,
        body: dict[str, Any],
        token: Token | None = needs_report_write,
    ) -> Any:
        """`{version}`: record the report's send, before it goes. Once: a 409 after.

        It goes to the people the client's report settings name (an owner's to
        set), and only as the `version` read: a report changed since is a 409.

        `{"undo": true}` puts a recorded send back to a draft, for an email that
        could not be handed over: by its sender, within 15 minutes.
        """
        from flotta.store import InvalidAccountError, ReportConflictError

        _report_keeper(token, org_id, sender=True)
        period = _period(period)
        store = store_factory()
        try:
            _report_client(store, org_id, client_id)
            if body.get("undo") is True:
                try:
                    undone = store.unmark_report_sent(
                        org_id,
                        client_id,
                        period,
                        by=token.subject if token is not None else "operator",
                    )
                except ReportConflictError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                return _report_view(store, undone)
            version = body.get("version")
            if not isinstance(version, int) or isinstance(version, bool):
                raise HTTPException(status_code=422, detail='send {"version": n}, the one read')
            try:
                report = store.mark_report_sent(
                    org_id,
                    client_id,
                    period,
                    by=token.subject if token is not None else "operator",
                    version=version,
                )
            except ReportConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except (InvalidAccountError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return _report_view(store, report)
        finally:
            store.close()

    @app.post("/api/orgs/{org_id}/reports/{period}/notice")
    def note_reports_ready(
        org_id: str,
        period: str,
        body: dict[str, Any] | None = None,
        token: Token | None = needs_report_notice,
    ) -> Any:
        """Record that `org`'s owners were told `period`'s reports are ready.
        `{"first": true}` the first time, false after: the telling happens once.
        `{"undo": true}` takes it back, for a telling whose email did not go."""
        if not (token is not None and is_report_sender(token)):
            _admin_of(token, org_id)
        period = _period(period)
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            if body and body.get("undo") is True:
                store.forget_reports_ready(org_id, period)
                return {"org": org_id, "period": period, "first": None}
            return {
                "org": org_id,
                "period": period,
                "first": store.note_reports_ready(org_id, period),
            }
        finally:
            store.close()

    # A run's agent asked permission and waits for a person (`flotta.runner`).
    # FLOTTA-124's rules, as the door keeps them for a conversation: the
    # agency answers with any choice the box offered; a client's people only
    # where the agency allowed it for that agent, and never "always".

    @app.post("/api/runs/{run_id}/approval")
    def answer_run_approval(
        run_id: str, body: dict[str, Any], token: Token | None = needs_answer
    ) -> Any:
        """`{choice, approval?}`: answer what the run's agent is waiting on.

        `approval` names one when the agent asked more than one; without it, the
        one waiting. The run's delivery sends the choice to the box.
        """
        from dataclasses import asdict

        from flotta.approval_choices import CLIENT_APPROVAL_CHOICES
        from flotta.store import ApprovalClosedError

        choice = body.get("choice")
        store = store_factory()
        try:
            run = _scoped_run(store, token, run_id)
            box = _scoped_box(store, token, run.box_id)
            if run.status != "running":
                raise HTTPException(
                    status_code=409, detail=f"run {run_id!r} is {run.status}: nobody would hear it"
                )
            allowed: frozenset[str] | None = None
            if token is not None:
                if token.box is not None or subject_box(token.subject) is not None:
                    raise HTTPException(status_code=403, detail="an agent answers no approval")
                if token.client is not None:
                    if not store.clients_answer_approvals(box.id):
                        raise HTTPException(
                            status_code=403,
                            detail="the agency answers this agent's approvals",
                        )
                    if run.trigger_kind == "chat" and _portal_reader(token):
                        # A viewer's are a run's (D29); a conversation's
                        # belong to the person in it.
                        raise HTTPException(
                            status_code=403,
                            detail="a conversation's approvals are answered in it",
                        )
                    allowed = CLIENT_APPROVAL_CHOICES
                elif not token.allows(SCOPE_FLEET_WRITE):
                    raise HTTPException(
                        status_code=403, detail=f"answering needs {SCOPE_FLEET_WRITE}"
                    )
            if run.trigger_kind == "chat":
                # A person's conversation: the door carries only these to the
                # box, so nothing else is taken (FLOTTA-166).
                from flotta.approval_choices import OUTSIDE_CHOICES

                allowed = frozenset(OUTSIDE_CHOICES) & (allowed or frozenset(OUTSIDE_CHOICES))
            waiting = [a for a in store.run_approvals(run.id) if a.status == "waiting"]
            named = body.get("approval")
            if named is not None:
                waiting = [a for a in waiting if a.id == named]
            if len(waiting) != 1:
                detail = (
                    "nothing is waiting for an answer"
                    if not waiting
                    else "more than one approval is waiting: name one with `approval`"
                )
                raise HTTPException(status_code=409, detail=detail)
            approval = waiting[0]
            if choice not in approval.choices or (allowed is not None and choice not in allowed):
                offered = [c for c in approval.choices if allowed is None or c in allowed]
                raise HTTPException(
                    status_code=422, detail=f"choose one of {offered}, got {choice!r}"
                )
            try:
                answered = store.answer_approval(
                    approval.id, choice, by=token.subject if token else "local"
                )
            except ApprovalClosedError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event(
                "task", run.id, "approval_answered", {"choice": choice, "by": answered.answered_by}
            )
            return asdict(answered)
        finally:
            store.close()

    @app.get("/api/approvals")
    def list_waiting_approvals(token: Token | None = needs_answer) -> Any:
        """The approvals waiting for a person that the caller may answer, oldest first.

        The agency's: every one in its org. A client's people: their client's,
        on the agents the agency lets them answer for.
        """

        if token is not None and (token.box is not None or subject_box(token.subject)):
            raise HTTPException(status_code=403, detail="an agent answers no approval")
        org = (token.org if token else None) or DEFAULT_ORG
        store = store_factory()
        try:
            if token is None or token.client is None:
                found = store.waiting_approvals(org=org)
            else:
                boxes = [
                    b.id
                    for b in _scoped_boxes(store, token)
                    if store.clients_answer_approvals(b.id)
                ]
                found = store.waiting_approvals(org=org, client=token.client, boxes=boxes)
            views = [_approval_view(store, a) for a in found]
            if _portal_reader(token):
                # A viewer answers a run's, never a conversation's (D29).
                views = [v for v in views if v["kind"] == "run"]
            return {"approvals": views}
        finally:
            store.close()

    def _approval_view(store: FleetStore, approval: Any) -> dict[str, Any]:
        """An approval, with where it was asked (FLOTTA-166): `kind` is `run`
        or `chat`; a chat's also has `session_id`, the conversation, and
        `whose`, the person in it, by name or email when they are a user."""
        from dataclasses import asdict

        view: dict[str, Any] = {**asdict(approval), "kind": "run"}
        trigger, given = store.asked_in(approval)
        if trigger == "chat":
            view["kind"] = "chat"
            view["session_id"] = chat_conversation(given)
            by = given.get("by")
            view["whose"] = _person(store, by)
        return view

    # -- triggers (M14.3) ------------------------------------------------------
    #
    # What starts an agent's runs on its own: schedules and webhooks. The agency's,
    # like runs, and a client's own systems' (a client's token with
    # `fleet:write`); a client's people see none. Checked in the store, where
    # every caller meets the same rules (`flotta.schedules.check`).

    def _scoped_trigger(store: Any, token: Token | None, trigger_id: str) -> Any:
        """A trigger `token` may act on, or 404, as `_scoped_box` is for a box."""
        trigger = store.get_trigger(trigger_id)
        if trigger is None or (
            token is not None
            and (
                admits_tenant(token, org=trigger.org, client=trigger.client) is not None
                or (token.box is not None and token.box != trigger.box_id)
            )
        ):
            raise HTTPException(status_code=404, detail=f"no trigger {trigger_id!r}")
        return trigger

    def _trigger_view(trigger: Any) -> dict[str, Any]:
        """A trigger, with its next three times so the web app can say "next: Mon 08:00"."""
        from dataclasses import asdict

        from flotta import schedules

        view = asdict(trigger)
        upcoming: list[str] = []
        if trigger.enabled and trigger.kind == "schedule":
            cron = schedules.parse(trigger.cron)
            now = datetime.now(UTC)
            upcoming = [t.isoformat() for t in schedules.next_fires(cron, trigger.tz, now, 3)]
        view["next"] = upcoming
        if trigger.kind == "webhook":
            view["url"] = _hook_url(trigger.id)
        return view

    def _hook_url(trigger_id: str) -> str:
        """Where a webhook is called. `$FLOTTA_HOOKS_URL` once `hooks.flotta.dev`
        points here; until then the control plane's own `$FLOTTA_CONTROL_URL`."""
        base = (
            os.environ.get("FLOTTA_HOOKS_URL") or os.environ.get("FLOTTA_CONTROL_URL") or ""
        ).strip()
        return f"{base.rstrip('/')}/hooks/{trigger_id}"

    def _hook_limits() -> dict[str, int]:
        """What `POST /hooks/{id}` accepts, from the constants that enforce it,
        so a page explaining how to call a webhook states the numbers this
        control plane holds rather than a copy of them (FLOTTA-305)."""
        from flotta import hooks
        from flotta.alerts import TOLERANCE_S

        return {
            "max_body_bytes": hooks.MAX_BODY,
            "max_wait_s": hooks.MAX_WAIT_S,
            "calls_per_window": HOOK_LIMIT_PER_TRIGGER,
            "window_s": int(HOOK_LIMIT_WINDOW_S),
            "signature_tolerance_s": TOLERANCE_S,
        }

    def _with_secret(store: Any, trigger: Any) -> dict[str, Any]:
        """A webhook's view and its secret: answered once, when it is made or changed."""
        from flotta.auth import trigger_secret

        view = _trigger_view(trigger)
        view["secret"] = trigger_secret(key, trigger.id, store.trigger_nonce(trigger.id) or "")
        return view

    @app.post("/api/boxes/{box_id}/triggers", status_code=201)
    def create_trigger(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """A trigger on an agent: a schedule, `{cron, tz, prompt, name?,
        enabled?}`, or a webhook, `{kind: "webhook", prompt, name?, enabled?}`.

        `name` is what the agency calls it, one line (FLOTTA-286). **The
        client's people read it**, on the work it starts, and nothing else of
        the trigger: write it for them.

        **A webhook answers with its `url` and its `secret`, this once.** The
        secret is not stored and cannot be read again; a new one is
        `POST /api/triggers/{id}/secret`. `docs/WEBHOOKS.md` says how to call it.
        """
        kind = body.get("kind", "schedule")
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            try:
                trigger = store.create_trigger(
                    box.id,
                    kind=str(kind),
                    cron=str(body.get("cron") or "") if kind == "schedule" else body.get("cron"),
                    tz=str(body.get("tz") or "UTC") if kind == "schedule" else body.get("tz"),
                    prompt=body.get("prompt") or "",
                    enabled=bool(body.get("enabled", True)),
                    name=body.get("name"),
                    created_by=token.subject if token else None,
                )
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=f"no box {box_id!r}") from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if trigger.kind == "webhook":
                return _with_secret(store, trigger)
            return _trigger_view(trigger)
        finally:
            store.close()

    @app.post("/api/triggers/{trigger_id}/secret")
    def rotate_trigger_secret(trigger_id: str, token: Token | None = needs_write) -> Any:
        """A webhook's new secret, answered this once. The old one stops at once."""
        store = store_factory()
        try:
            trigger = _scoped_trigger(store, token, trigger_id)
            try:
                store.rotate_trigger_secret(trigger.id)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return _with_secret(store, trigger)
        finally:
            store.close()

    @app.get("/api/hooks/limits")
    def public_hook_limits() -> Any:
        """What a call to any webhook may be, for someone not signed in: the
        same `hook_limits` an agent's triggers list answers. For the public
        docs, which explain calling a webhook before anyone has one, so they
        state the numbers this control plane enforces (FLOTTA-306). Limits
        only, nothing about any webhook, so no token is asked for."""
        return {"hook_limits": _hook_limits()}

    @app.get("/api/boxes/{box_id}/triggers")
    def list_box_triggers(box_id: str, token: Token | None = needs_read) -> Any:
        """An agent's triggers, oldest first, each with when it fires next, and
        `hook_limits`: what a call to any of its webhooks may be."""
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            _run_reader(token)
            return {
                "triggers": [_trigger_view(t) for t in store.list_triggers(box.id)],
                "hook_limits": _hook_limits(),
            }
        finally:
            store.close()

    @app.get("/api/triggers/{trigger_id}")
    def get_trigger(trigger_id: str, token: Token | None = needs_read) -> Any:
        """One trigger, as the agent's list shows it, or the same 404 for anyone
        else's. What a caller holding only its id asks to learn whether this
        token's org has it, before acting on it (FLOTTA-17)."""
        store = store_factory()
        try:
            trigger = _scoped_trigger(store, token, trigger_id)
            _run_reader(token)
            return {"trigger": _trigger_view(trigger)}
        finally:
            store.close()

    @app.patch("/api/triggers/{trigger_id}")
    def update_trigger(
        trigger_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Change a trigger: any of `{cron, tz, prompt, name, enabled}`; a
        webhook's `{prompt, name, enabled}`. A `name` of `""` or null takes
        the name away; leaving it out keeps it."""
        store = store_factory()
        try:
            trigger = _scoped_trigger(store, token, trigger_id)
            enabled = body.get("enabled")
            # Null says "no name", as an empty one does; absent says nothing.
            name = (body["name"] if body["name"] is not None else "") if "name" in body else None
            try:
                changed = store.update_trigger(
                    trigger.id,
                    cron=body.get("cron"),
                    tz=body.get("tz"),
                    prompt=body.get("prompt"),
                    enabled=None if enabled is None else bool(enabled),
                    name=name,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            return _trigger_view(changed)
        finally:
            store.close()

    @app.delete("/api/triggers/{trigger_id}", status_code=204)
    def delete_trigger(trigger_id: str, token: Token | None = needs_write) -> None:
        """Remove a trigger. The runs it made stay. A webhook's URL is then
        unknown, like any other."""
        store = store_factory()
        try:
            trigger = _scoped_trigger(store, token, trigger_id)
            store.delete_trigger(trigger.id)
        finally:
            store.close()

    # -- API keys (M14.5) --------------------------------------------------
    #
    # What a client's own systems hold to start one agent's runs and read them
    # back: `Authorization: Bearer flotta_key_…` on the three run routes, and
    # nothing else (`require`, `key_token`). The agency's to make and revoke,
    # with `fleet:write`; a key cannot make another.

    def _scoped_key(store: Any, token: Token | None, key_id: str) -> Any:
        """An API key `token` may act on, or 404, as `_scoped_box` is for a box."""
        found = store.get_api_key(key_id)
        if found is None or (
            token is not None
            and (
                admits_tenant(token, org=found.org, client=found.client) is not None
                or (token.box is not None and token.box != found.box_id)
            )
        ):
            raise HTTPException(status_code=404, detail=f"no API key {key_id!r}")
        return found

    def _key_view(found: Any) -> dict[str, Any]:
        from dataclasses import asdict

        return asdict(found)

    def _runs_url(box_id: str) -> str | None:
        """Where a key starts this agent's runs, as a caller outside reaches it:
        the control plane's own public `$FLOTTA_CONTROL_URL`. The web app can't
        say it, because the address it calls the control plane on is private.
        None while that is unset: a path with no host is no address to give."""
        base = (os.environ.get("FLOTTA_CONTROL_URL") or "").strip().rstrip("/")
        return f"{base}/api/boxes/{box_id}/runs" if base else None

    @app.post("/api/boxes/{box_id}/keys", status_code=201)
    def create_api_key(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """A key for this agent: `{name}`. **The answer's `key` is shown this
        once**; the store keeps only its hash. `runs_url` is where it starts
        runs. `docs/API_KEYS.md` says how to use it."""
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            try:
                found, secret = store.create_api_key(
                    box.id,
                    name=str(body.get("name") or ""),
                    created_by=token.subject if token else None,
                )
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=f"no box {box_id!r}") from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            store.add_event(
                "box",
                box.id,
                "api_key_created",
                {"key": found.id, "name": found.name, "by": token.subject if token else None},
            )
            return {**_key_view(found), "key": secret, "runs_url": _runs_url(box.id)}
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/keys")
    def list_api_keys(box_id: str, token: Token | None = needs_write) -> Any:
        """An agent's keys, newest first, revoked ones too. Never the keys
        themselves. `runs_url` is where a key starts this agent's runs, so a
        page can say how to use one before any key exists."""
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            return {
                "keys": [_key_view(k) for k in store.list_api_keys(box.id)],
                "runs_url": _runs_url(box.id),
            }
        finally:
            store.close()

    @app.get("/api/keys/{key_id}")
    def get_api_key(key_id: str, token: Token | None = needs_write) -> Any:
        """One key, as the agent's list shows it (never the key itself), or the
        same 404 for anyone else's. `fleet:write`, as that list is (FLOTTA-17)."""
        store = store_factory()
        try:
            return {"key": _key_view(_scoped_key(store, token, key_id))}
        finally:
            store.close()

    @app.delete("/api/keys/{key_id}", status_code=204)
    def revoke_api_key(key_id: str, token: Token | None = needs_write) -> None:
        """Revoke a key: its next request is refused. The runs it started stay."""
        store = store_factory()
        try:
            found = _scoped_key(store, token, key_id)
            store.revoke_api_key(found.id)
            store.add_event(
                "box",
                found.box_id,
                "api_key_revoked",
                {"key": found.id, "name": found.name, "by": token.subject if token else None},
            )
        finally:
            store.close()

    # -- webhooks (M14.4) --------------------------------------------------
    #
    # `POST /hooks/{trigger_id}`, called by a client's CRM or form or Zap, which
    # holds the trigger's secret and no token. The trigger id alone is the
    # address, not `/<org>/<client>/<trigger>` as the spec first had it: the id
    # names all three already, and a URL is stored in a client's CRM, pasted
    # into tickets and printed in logs, so it should say nothing about whose
    # agent is behind it. `flotta.hooks` has who may call it and how.

    def _hooked_trigger(store: Any, trigger_id: str, headers: Any, raw: bytes) -> Any:
        """The webhook `trigger_id`, if the request proves it holds its secret
        and it is on; else None, whichever of those it was.

        This is the webhook's tenant check: the secret is the credential, and
        it was given only to whoever the trigger's agency gave it. One answer
        for "no such trigger", "wrong secret" and "turned off", so a caller
        without the secret learns nothing about which ids exist.
        """
        from flotta import hooks
        from flotta.auth import trigger_secret

        trigger = store.get_trigger(trigger_id)
        nonce = store.trigger_nonce(trigger_id)
        # The same reads, and a secret checked, even when there is no trigger,
        # so the answer takes about the same time either way.
        secret = trigger_secret(key, trigger_id, nonce or "no-such-trigger")
        proved = hooks.authenticated(secret, headers, raw, now=time.time())
        if trigger is None or nonce is None or not proved or not trigger.enabled:
            return None
        if trigger.kind != "webhook":
            return None
        return trigger

    @app.post("/hooks/{trigger_id}")
    async def receive_hook(trigger_id: str, request: Request, wait: int = 0) -> Any:
        """A client's system calls an agent: a JSON body starts a run.

        `202 {run_id, status}`, or with `?wait=N` (at most 30) the connection is
        held until the run ends and the answer is `200` with its `output`, or
        `202` if it has not ended by then. 413 for a body over 64 KB and 415
        for one that is not JSON, both before anything about the trigger is
        read. A missing, wrong or stale secret, an unknown trigger and one that
        is off all answer the same 404. 429 past 30 calls a minute.
        """
        import json

        from fastapi.responses import JSONResponse

        from flotta import hooks
        from flotta.store import TASK_TERMINAL

        not_found = HTTPException(status_code=404, detail="no such webhook")
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > hooks.MAX_BODY:
            raise HTTPException(status_code=413, detail="a webhook's body is at most 64 KB")
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > hooks.MAX_BODY:
                raise HTTPException(status_code=413, detail="a webhook's body is at most 64 KB")
        kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if kind != "application/json" and not kind.endswith("+json"):
            raise HTTPException(status_code=415, detail="a webhook's body is JSON")
        try:
            body = json.loads(raw or b"null")
        except ValueError as exc:
            raise HTTPException(status_code=415, detail="a webhook's body is JSON") from exc

        store = store_factory()
        try:
            trigger = _hooked_trigger(store, trigger_id, request.headers, raw)
            if trigger is None:
                raise not_found
            if not hooks_per_trigger.hit(trigger.id):
                raise HTTPException(
                    status_code=429, detail="too many calls to this webhook; try in a minute"
                )
            try:
                run = store.fire_webhook(
                    trigger.id,
                    prompt=hooks.render(trigger.prompt, body),
                    input=hooks.run_input(raw, body),
                )
            except UnknownEntityError as exc:
                raise not_found from exc
            if run is None:
                raise not_found
            store.add_event("task", run.id, "created", {"trigger": "webhook", "by": trigger.id})
        finally:
            store.close()

        deadline = time.monotonic() + max(0, min(wait, hooks.MAX_WAIT_S))
        while run.status not in TASK_TERMINAL and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            store = store_factory()
            try:
                run = store.trigger_run(trigger.id, run.id) or run
            finally:
                store.close()
        answer: dict[str, Any] = {"run_id": run.id, "status": run.status}
        if wait > 0 and run.status in TASK_TERMINAL:
            return JSONResponse({**answer, "output": run.output}, status_code=200)
        return JSONResponse(answer, status_code=202)

    async def _deliver_run(run: Any, box: Any, talk: Any) -> str:
        """The default delivery: through the front door, with a token for this
        run's agent alone (`runner.run_token`), alive for the conversation."""
        from flotta import runner
        from flotta.runs import RUN_TIMEOUT_S

        assert key is not None
        token = runner.run_token(run, box, key=key, ttl_s=int(RUN_TIMEOUT_S) + 60)
        # The run's prompt, or after a handoff "carry on" in the same conversation.
        text, resume = talk.next_message(run)
        return await runner.through_door(
            box,
            text,
            token=token,
            talk=talk,
            timeout_s=RUN_TIMEOUT_S,
            title=f"Run {run.id}",
            resume=resume,
        )

    carry_run = deliver_run if deliver_run is not None else (_deliver_run if key else None)

    @app.get("/api/boxes/{box_id}/peer/roster")
    def peer_roster(box_id: str, token: Token | None = needs_peer) -> Any:
        """Who this agent may message, asked with its own token.

        The twin of `git-credential/repos`, and for the same reason: an agent
        that cannot see the fleet cannot know who its colleagues are, and one
        that guesses a name spends a wake finding out it was wrong. Confined
        the same way — a box may ask about itself and no other.
        """
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "list the colleagues of")
            return {
                "box_id": box.id,
                "name": box.name,
                "peers": _described(store, box, store.peers_for_box(box.id)),
            }
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/peer/ask")
    async def peer_ask(box_id: str, body: dict[str, Any], token: Token | None = needs_peer) -> Any:
        """Carry a message to another agent and bring back its reply (M7).

        The request is held open while the other agent thinks — it wakes,
        answers, and the reply comes back in this response. That is slow by
        nature and honest: the asking agent is blocked on a colleague exactly
        as a person would be, and its own tool deadline is longer than ours.

        **Every refusal names what to do instead.** An agent told only "403"
        will try again, differently, several times; one told "you were not
        granted eng-b, ask the person in the app" stops.
        """
        store = store_factory()
        hop = None
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "send messages as")

            wanted = str(body.get("peer") or "").strip()
            message = str(body.get("message") or "").strip()
            if not wanted:
                raise HTTPException(status_code=422, detail="which agent?")
            if not message:
                raise HTTPException(status_code=422, detail="what should they be told?")

            # Another client's agent is no agent: told "not ready" instead, the
            # asking agent would wait for one it may never reach.
            peer = _colleague(store, box, wanted)
            if peer is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"there is no agent called {wanted!r} on this fleet. "
                    f"Your colleagues are listed by `flotta-ask --list`.",
                )
            if not store.may_message(box.id, peer.id):
                # Three reasons, three different things to do about them — an
                # agent told only "refused" tries again differently.
                if peer.id == box.id:
                    why, detail = (
                        "itself",
                        "that is you. Answer it yourself.",
                    )
                elif peer.id in store.blocked_peers_for_box(box.id):
                    why, detail = (
                        "blocked",
                        f"a person has stopped {box.name} from asking {peer.name!r}. They "
                        f"can allow it again in the Flotta app, under {box.name}'s Info "
                        f"panel, Colleagues. You cannot change it yourself.",
                    )
                else:
                    why, detail = (
                        "not ready",
                        f"{peer.name!r} is still being set up and cannot answer yet. "
                        f"Try again in a few minutes, or answer with what you have.",
                    )
                store.add_event(
                    "box",
                    box.id,
                    PEER_REFUSED,
                    {"peer": peer.name, "message": message[:EVENT_TEXT_CHARS], "reason": why},
                )
                raise HTTPException(status_code=403 if why == "blocked" else 409, detail=detail)

            # Every agent in a chain is a colleague of the last — one client.
            names = {b.id: b.name for b in store.list_boxes_in(box.org, box.client)}
            try:
                hop = chains.begin(box.id, peer.id, name=lambda i: names.get(i, i))
            except RelayRefused as exc:
                store.add_event(
                    "box",
                    box.id,
                    PEER_REFUSED,
                    {
                        "peer": peer.name,
                        "message": message[:EVENT_TEXT_CHARS],
                        "reason": str(exc)[:EVENT_TEXT_CHARS],
                    },
                )
                raise HTTPException(status_code=429, detail=str(exc)) from exc

            store.add_event(
                "box",
                box.id,
                PEER_ASKED,
                {"peer": peer.name, "message": message[:EVENT_TEXT_CHARS], "hop": hop.depth},
            )
            store.add_event(
                "box",
                peer.id,
                PEER_ASKED_BY,
                {"peer": box.name, "message": message[:EVENT_TEXT_CHARS], "hop": hop.depth},
            )

            started = time.monotonic()
            try:
                reply = await carry(
                    peer.name,
                    envelope(box.name, message),
                    title=f"{box.name} asked",
                )
            except HTTPException:
                raise
            except Exception as exc:
                seconds = round(time.monotonic() - started, 1)
                store.add_event(
                    "box",
                    box.id,
                    PEER_FAILED,
                    {"peer": peer.name, "reason": str(exc)[:EVENT_TEXT_CHARS], "seconds": seconds},
                )
                # 502, not 500: the failure is the other agent's or the path
                # to it, and the asking agent should say so rather than
                # reporting that Flotta is broken.
                raise HTTPException(
                    status_code=502,
                    detail=f"could not get an answer from {peer.name!r}: {exc}",
                ) from exc

            seconds = round(time.monotonic() - started, 1)
            store.add_event(
                "box",
                box.id,
                PEER_ANSWERED,
                {"peer": peer.name, "reply": reply[:EVENT_TEXT_CHARS], "seconds": seconds},
            )
            store.add_event(
                "box",
                peer.id,
                PEER_REPLIED,
                {"peer": box.name, "reply": reply[:EVENT_TEXT_CHARS], "seconds": seconds},
            )
            return {"peer": peer.name, "reply": reply, "seconds": seconds, "hop": hop.depth}
        finally:
            if hop is not None:
                chains.end(hop)
            store.close()

    @app.post("/api/boxes/{box_id}/git-credential")
    def git_credential(box_id: str, body: dict[str, Any], token: Token | None = needs_git) -> Any:
        """Mint a git credential for a repository this box is granted.

        Called by the box's git credential helper, which git invokes with the
        repository path (`credential.useHttpPath=true`). The box holds no
        GitHub credential of its own — that is the whole design: a token in the
        agent's environment is a token a prompt-injected agent can print, and
        we have watched this agent act on instructions that came from a
        repository.

        **What this does and does not enforce depends on the source.** Flotta
        refuses a credential for a repository the box was not granted either way.

        - On a GitHub account its agency connected (FLOTTA-22), the credential
          is a 1-hour token for that one repository. GitHub enforces that, so a
          box that extracted it reaches nothing else.
        - On `$FLOTTA_GITHUB_TOKEN`, for the operator's agents only, it is the
          whole fleet token: a box that extracted it could use it beyond its
          grants. That is policy enforced here, not by GitHub. Stated plainly
          because a soft boundary that reads as a hard one is worse than no
          boundary at all.

        **A box token may only ask about its own box.** Scopes say what a token
        may do, never to which box, and that gap became load-bearing the moment
        a `git:credential` token started living on a machine whose agent has
        root. Without this check one box's token would reach every other box's
        grants, which is precisely the containment the grants exist to provide.
        """
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)

            # Before anything else: is this token allowed to speak for this
            # box? A non-box subject (an operator) is unrestricted — see
            # `auth.BOX_SUBJECT_PREFIX`.
            confine_to_box(token, box, "mint credentials for")
            repo = str(body.get("repo") or "").strip()
            if not repo:
                raise HTTPException(status_code=422, detail="which repository?")
            password, source, repo = _repo_token(store, box, repo)

            store.add_event("box", box.id, "git_credential", {"repo": repo, "source": source})
            # The username is ignored by GitHub when the password is a token;
            # `x-access-token` is the convention its own docs use.
            return {"username": "x-access-token", "password": password, "repo": repo}
        finally:
            store.close()

    # -- pull requests (FLOTTA-171, FLOTTA-172) ---------------------------------

    needs_box_or_read = Depends(require(SCOPE_FLEET_READ, SCOPE_GIT_CREDENTIAL, any_of=True))

    def _scoped_pull(store: Any, token: Token | None, pull_id: str) -> Any:
        """A pull request `token` may act on, or 404, as `_scoped_box` is for a box."""
        pr = store.get_pull_request(pull_id)
        if pr is None or (
            token is not None
            and (
                admits_tenant(token, org=pr.org, client=pr.client) is not None
                or (token.box is not None and token.box != pr.box_id)
            )
        ):
            raise HTTPException(status_code=404, detail=f"no pull request {pull_id!r}")
        return pr

    def _policy_view(policy: Any) -> dict[str, Any]:
        return {"may_merge": policy.may_merge, "follow_reviews": policy.follow_reviews}

    @app.post("/api/boxes/{box_id}/pull-requests")
    def report_pull_request(
        box_id: str, body: dict[str, Any], token: Token | None = needs_git
    ) -> Any:
        """A pull request this agent opened (`flotta-pr report`, which its `gh`
        runs after `gh pr create`). `{"url": "https://github.com/o/r/pull/n"}`.

        The box says which PR; GitHub says what it is. It is read with a token
        for a repository this box is granted, so a box can report only a real
        PR, in a repository it was given. Reporting the same PR again answers
        it as it is (`created: false`).
        """
        from flotta import pulls

        try:
            repo, number = pulls.parse_url(str(body.get("url") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "report pull requests for")
            github, _, repo = _repo_token(store, box, repo)
            try:
                fresh = pulls.read_pull(_github_fetch, github, repo, number)
            except pulls.PullError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
            try:
                pr, created = store.record_pull_request(box.id, repo=repo, number=number, **fresh)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except UnknownEntityError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if created:
                store.add_event(
                    "box",
                    box.id,
                    "pull_request_opened",
                    {"repo": repo, "number": number, "title": pr.title},
                )
            return {"pull_request": pulls.view(store, pr), "created": created}
        finally:
            store.close()

    def _clients_person(token: Token | None) -> bool:
        """Whether the caller is one of a client's people or systems, who see a
        request's or PR's outcome and not the agency's notes on it (FLOTTA-174).

        Not an agent: it reads its own requests, reasons and all. And not an
        agency member confined to one client, who decides that client's
        requests: confined or not, a member can change agents (`fleet:write`),
        and no role at a client can.
        """
        return (
            token is not None
            and token.client is not None
            and token.box is None
            and subject_box(token.subject) is None
            and SCOPE_FLEET_WRITE not in token.scopes
        )

    @app.get("/api/boxes/{box_id}/pull-requests")
    def box_pull_requests(box_id: str, token: Token | None = needs_box_or_read) -> Any:
        """This agent's pull requests: every open one, then the latest others."""
        from flotta import pulls

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "read the pull requests of")
            found = store.pull_requests(org=box.org, box=box.id)
            mine = _clients_person(token)
            return {"pull_requests": [pulls.view(store, pr, for_client=mine) for pr in found]}
        finally:
            store.close()

    @app.get("/api/pull-requests")
    def list_pull_requests(token: Token | None = needs_read) -> Any:
        """Every pull request the caller's agents opened: the org's for the
        agency, one client's for its people. Open first, newest first."""
        from flotta import pulls

        if token is not None and (token.box is not None or subject_box(token.subject)):
            raise HTTPException(status_code=403, detail="an agent reads its own, on its own box")
        org = (token.org if token else None) or DEFAULT_ORG
        store = store_factory()
        try:
            found = store.pull_requests(org=org, client=token.client if token else None)
            mine = _clients_person(token)
            return {"pull_requests": [pulls.view(store, pr, for_client=mine) for pr in found]}
        finally:
            store.close()

    @app.post("/api/pull-requests/{pull_id}/merge")
    def merge_pull_request(
        pull_id: str, body: dict[str, Any] | None = None, token: Token | None = needs_write
    ) -> Any:
        """Merge an agent's pull request from Flotta, as the agency.

        With the same token the agent would have had for the repository, so the
        agency can merge only what its agent was granted. `{"method": "squash"}`
        (the default), `"merge"` or `"rebase"`; GitHub's own refusal (a branch
        rule, a conflict) is the 409's words.
        """
        from flotta import pulls

        method = str((body or {}).get("method") or "squash")
        store = store_factory()
        try:
            pr = _scoped_pull(store, token, pull_id)
            if pr.state != "open":
                raise HTTPException(status_code=409, detail=f"{pr.repo}#{pr.number} is {pr.state}")
            box = _scoped_box(store, token, pr.box_id)
            github, _, _ = _repo_token(store, box, pr.repo)
            try:
                pulls.merge(_github_fetch, github, pr.repo, pr.number, method)
            except pulls.PullError as exc:
                raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
            who = (_person(store, token.subject) if token is not None else None) or "the operator"
            # GitHub said it merged. Who it says merged it, and when, is read
            # back when it can be; if not, now is close enough until the sweep.
            changes: dict[str, Any] = {
                "merged_by_person": who,
                "state": "merged",
                "merged_at": datetime.now(UTC).isoformat(),
            }
            with contextlib.suppress(pulls.PullError):
                fresh = pulls.read_pull(_github_fetch, github, pr.repo, pr.number)
                if fresh["state"] == "merged":
                    changes.update(
                        merged_at=fresh["merged_at"],
                        merged_by=fresh["merged_by"],
                        merge_sha=fresh["merge_sha"],
                    )
            pr = store.update_pull_request(pr.id, **changes)
            store.add_event(
                "box",
                pr.box_id,
                "pull_request_merged",
                {"repo": pr.repo, "number": pr.number, "by": who, "method": method, "in": "flotta"},
            )
            # The agency merged it here, so the sweep never sees it change: tell
            # the agent now (FLOTTA-273).
            from flotta import notices

            notices.pull_request_settled(store, pr, by=who)
            return {"pull_request": pulls.view(store, pr)}
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/pr-policy")
    def get_pr_policy(box_id: str, token: Token | None = needs_box_or_read) -> Any:
        """Whether this agent may merge its own pull requests, and follows their
        reviews. Its own box asks before `gh pr merge` (`flotta-pr may-merge`)."""
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "read the pull-request policy of")
            return _policy_view(store.pr_policy(box.id))
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/pr-policy")
    def put_pr_policy(box_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Change either or both: `{"may_merge": bool, "follow_reviews": bool}`.

        "May merge" is enforced by the box's `gh`, which asks before it merges:
        a guard against an agent merging by mistake or because someone asked it
        to, not a wall, since the agent has root and its token may merge.
        """
        from flotta.store import PrPolicy

        unknown = set(body) - {"may_merge", "follow_reviews"}
        if unknown:
            raise HTTPException(status_code=422, detail=f"no setting {sorted(unknown)[0]!r}")
        for key, value in body.items():
            if not isinstance(value, bool):
                raise HTTPException(status_code=422, detail=f"{key} is true or false")
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            current = store.pr_policy(box.id)
            policy = store.set_pr_policy(
                box.id,
                PrPolicy(
                    may_merge=body.get("may_merge", current.may_merge),
                    follow_reviews=body.get("follow_reviews", current.follow_reviews),
                ),
            )
            store.add_event(
                "box",
                box.id,
                "pr_policy_set",
                {
                    **_policy_view(policy),
                    "by": token.subject if token is not None else "operator",
                },
            )
            return _policy_view(policy)
        finally:
            store.close()

    # -- requests (FLOTTA-173) ---------------------------------------------------

    needs_peer_or_read = Depends(require(SCOPE_FLEET_READ, SCOPE_BOX_PEER, any_of=True))

    def _scoped_request(store: Any, token: Token | None, request_id: str) -> Any:
        """A request `token` may act on, or 404, as `_scoped_box` is for a box."""
        found = store.get_request(request_id)
        if found is None or (
            token is not None
            and (
                admits_tenant(token, org=found.org, client=found.client) is not None
                or (token.box is not None and token.box != found.box_id)
            )
        ):
            raise HTTPException(status_code=404, detail=f"no request {request_id!r}")
        return found

    def _request_policy_view(policy: Any) -> dict[str, Any]:
        from flotta.judge import COMPLEXITY_NAMES

        level = policy.auto_level
        return {
            "auto_level": level,
            "auto_level_name": COMPLEXITY_NAMES[level] if level >= 0 else None,
            "min_confidence": policy.min_confidence,
            "levels": list(COMPLEXITY_NAMES),
        }

    @app.post("/api/boxes/{box_id}/requests", status_code=201)
    def file_request(box_id: str, body: dict[str, Any], token: Token | None = needs_peer) -> Any:
        """A piece of work someone in a conversation asked this agent for.
        `{"title": "…", "details": "…"}`. Its own box files it (`flotta-request`).

        Judged by Jev, then decided against the agent's level: `starts` says
        whether the agent may go ahead now, `why` why, in words the agent can
        pass on. Anything that cannot be judged waits for a person.
        """
        from flotta import judge as jev
        from flotta import work_requests

        title, details = body.get("title"), body.get("details", "")
        if not isinstance(title, str) or not isinstance(details, str):
            raise HTTPException(status_code=422, detail="send a title, and details as text")
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "file requests for")
            policy = store.request_policy(box.id)
            verdict, error = None, None
            try:
                verdict = (judge_request or jev.judge)(title, details)
            except jev.JudgeError as exc:
                error = str(exc)
            decision = jev.decide(
                verdict, auto_level=policy.auto_level, min_confidence=policy.min_confidence
            )
            try:
                filed = store.file_request(
                    box.id,
                    title=title,
                    details=details,
                    verdict=verdict,
                    judge_error=error,
                    within=verdict.within(policy.auto_level) if verdict else None,
                    approved=decision.starts,
                    why=decision.why,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except UnknownEntityError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event(
                "box",
                box.id,
                "request_filed",
                {
                    "request": filed.id,
                    "title": filed.title[:EVENT_TEXT_CHARS],
                    "starts": decision.starts,
                },
            )
            from flotta.analytics import request_filed
            from flotta.judge import COMPLEXITY_NAMES

            try:
                request_filed(
                    store,
                    box,
                    size=COMPLEXITY_NAMES[verdict.complexity] if verdict is not None else None,
                    auto_started=decision.starts,
                )
            except Exception:
                _log.exception("could not record request_filed for %s", box.id)
            return {
                "request": work_requests.view(store, filed),
                "starts": decision.starts,
                "why": decision.why,
            }
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/requests")
    def box_requests(box_id: str, token: Token | None = needs_peer_or_read) -> Any:
        """This agent's requests: every waiting one, then the latest decided."""
        from flotta import work_requests

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "read the requests of")
            found = store.list_requests(org=box.org, box=box.id)
            mine = _clients_person(token)
            return {"requests": work_requests.views(store, found, for_client=mine)}
        finally:
            store.close()

    @app.get("/api/requests")
    def list_requests(token: Token | None = needs_read) -> Any:
        """Every request the caller's agents filed: the org's for the agency, one
        client's for its people. Waiting first, oldest first."""
        from flotta import work_requests

        if token is not None and (token.box is not None or subject_box(token.subject)):
            raise HTTPException(status_code=403, detail="an agent reads its own, on its own box")
        org = (token.org if token else None) or DEFAULT_ORG
        store = store_factory()
        try:
            found = store.list_requests(org=org, client=token.client if token else None)
            mine = _clients_person(token)
            return {"requests": work_requests.views(store, found, for_client=mine)}
        finally:
            store.close()

    @app.post("/api/requests/{request_id}/decision")
    def decide_request(
        request_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """The agency's answer to a waiting request: `{"approve": true|false, "note": "…"}`.

        Approved, the work becomes a run on the agent, with the note; declined,
        the note is kept. Either way the agent is told at once, in the
        conversation it was asked in (`flotta.notices`, FLOTTA-273).
        """
        from flotta import work_requests

        approve, note = body.get("approve"), body.get("note")
        if not isinstance(approve, bool):
            raise HTTPException(status_code=422, detail='send {"approve": true} or false')
        if note is not None and not isinstance(note, str):
            raise HTTPException(status_code=422, detail="a note is text")
        store = store_factory()
        try:
            found = _scoped_request(store, token, request_id)
            who = (_person(store, token.subject) if token is not None else None) or (
                token.subject if token is not None else "the operator"
            )
            try:
                decided = store.decide_request(found.id, approve=approve, by=who, note=note)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            # Told in the conversation it was asked in (FLOTTA-273), before its
            # work is queued, so the notice is not left waiting behind the work.
            from flotta import notices

            notices.request_decided(store, decided)
            if approve:
                try:
                    run = store.create_run(
                        decided.box_id,
                        work_requests.work_prompt(decided, note=decided.note),
                        trigger_kind="request",
                        trigger_id=decided.id,
                        input=work_requests.run_input(decided),
                    )
                    decided = store.set_request_work(decided.id, run.id)
                except UnknownEntityError:
                    pass  # its agent is gone: the decision stands, with nothing to run it
            store.add_event(
                "box",
                decided.box_id,
                "request_approved" if approve else "request_declined",
                {"request": decided.id, "by": who, "run": decided.work_run_id},
            )
            return {"request": work_requests.view(store, decided)}
        finally:
            store.close()

    # -- handoffs: a person on the agent's screen (FLOTTA-213) -----------------
    #
    # The agent files one (`flotta-handoff`) and ends its turn; the agency sees it
    # on Home with Open screen, and is emailed (`flotta.handoffs`). Cleared by the
    # next hand-back of the screen, which the door reports on `/screen-lease`
    # (`handed_back_at`), or dismissed.

    def _seen_handoffs(store: Any, token: Token | None, found: list[Any]) -> list[Any]:
        """Of `found`, what `token` may be shown: whoever may drive the screen.

        The agency's people drive every screen. A client's people only an
        agent whose agency lets them (`client_screen_control`), and only the
        client's people who talk to agents (`is_client_person`): a client
        viewer is shown none, whatever the agent allows.
        """
        if not _clients_person(token):
            return found
        assert token is not None
        if not is_client_person(token):
            return []
        drivers = store.client_screen_controllers(sorted({h.box_id for h in found}))
        return [h for h in found if h.box_id in drivers]

    def _scoped_handoff(store: Any, token: Token | None, handoff_id: str) -> Any:
        """A handoff `token` may act on, or 404, as `_scoped_request` is for a request."""
        found = store.get_handoff(handoff_id)
        if found is None or (
            token is not None
            and (
                admits_tenant(token, org=found.org, client=found.client) is not None
                or (token.box is not None and token.box != found.box_id)
            )
        ):
            raise HTTPException(status_code=404, detail=f"no handoff {handoff_id!r}")
        return found

    @app.post("/api/boxes/{box_id}/handoffs", status_code=201)
    def file_handoff(box_id: str, body: dict[str, Any], token: Token | None = needs_peer) -> Any:
        """This agent needs a person on its screen: `{"why": "…", "url": "…"?}`.
        Its own box files it (`flotta-handoff`), then ends its turn.

        `run_waits` says the run it was filed in is not a conversation's turn,
        and so waits for a person to hand the screen back (`flotta.runner`).
        """
        from flotta import handoffs

        why, url = body.get("why"), body.get("url")
        if not isinstance(why, str) or (url is not None and not isinstance(url, str)):
            raise HTTPException(status_code=422, detail="send why, and a url, as text")
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            _refuse_custom(box, "a handoff on its screen")
            confine_to_box(token, box, "hand over the screen of")
            if not box.screen:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{box.name} has no screen, so there is nothing for a person to take over"
                    ),
                )
            try:
                filed, new = store.file_handoff(box.id, why=why, url=url)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except UnknownEntityError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            live = store.live_run(box.id)
            waits = live is not None and live.id == filed.run_id and live.trigger_kind != "chat"
            store.add_event(
                "box",
                box.id,
                "handoff_filed",
                {
                    "handoff": filed.id,
                    "why": filed.why[:EVENT_TEXT_CHARS],
                    "run": filed.run_id,
                    "again": not new,
                },
            )
            return {"handoff": handoffs.view(store, filed), "new": new, "run_waits": waits}
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/handoffs")
    def box_handoffs(box_id: str, token: Token | None = needs_peer_or_read) -> Any:
        """This agent's open handoffs, oldest first."""
        from flotta import handoffs

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "read the handoffs of")
            found = _seen_handoffs(store, token, store.list_handoffs(org=box.org, box=box.id))
            return {"handoffs": handoffs.views(store, found)}
        finally:
            store.close()

    @app.get("/api/handoffs")
    def list_handoffs(token: Token | None = needs_read) -> Any:
        """Every open handoff of the caller's agents: the org's for the agency,
        and for a client's people those on agents they may drive. Oldest first."""
        from flotta import handoffs

        if token is not None and (token.box is not None or subject_box(token.subject)):
            raise HTTPException(status_code=403, detail="an agent reads its own, on its own box")
        org = (token.org if token else None) or DEFAULT_ORG
        store = store_factory()
        try:
            found = store.list_handoffs(org=org, client=token.client if token else None)
            return {"handoffs": handoffs.views(store, _seen_handoffs(store, token, found))}
        finally:
            store.close()

    @app.post("/api/handoffs/{handoff_id}/dismiss")
    def dismiss_handoff(handoff_id: str, token: Token | None = needs_write) -> Any:
        """The agency won't be going on the screen for this one. A run waiting
        on it ends `cancelled`: nobody is coming, and that was decided."""
        from flotta import handoffs

        store = store_factory()
        try:
            found = _scoped_handoff(store, token, handoff_id)
            who = (_person(store, token.subject) if token is not None else None) or (
                token.subject if token is not None else "the operator"
            )
            try:
                dismissed = store.dismiss_handoff(found.id, by=who)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event(
                "box",
                dismissed.box_id,
                "handoff_dismissed",
                {"handoff": dismissed.id, "by": who, "run": dismissed.run_id},
            )
            return {"handoff": handoffs.view(store, dismissed)}
        finally:
            store.close()

    # -- artifacts: what an agent shows people (FLOTTA-316) ---------------------
    #
    # The agent publishes one with its own token (`flotta-share`); people see it
    # in the conversation, on the agent's Artifacts tab and, while it waits for
    # an answer, on Home. These routes say what there is and mint the links that
    # open it. They never serve its bytes: `flotta.preview` does, elsewhere.

    #: Uploads being read at once: each is spooled to disk, and unpacked after.
    uploads = asyncio.Semaphore(3)

    def _sees_artifact(store: Any, token: Token | None, found: Any) -> bool:
        """Whether `token`'s holder may be shown `found`, its tenant aside.

        The agency: all of them. A client's people: not what was published in
        the agency's own conversation. Its viewer: not any conversation's,
        as with runs (`VIEWER_HIDDEN_KINDS`).
        """
        if not _clients_person(token):
            return True
        if not found.client_sees:
            return False
        if _portal_reader(token):
            run = store.get_run(found.run_id) if found.run_id else None
            return run is not None and run.trigger_kind not in VIEWER_HIDDEN_KINDS
        return True

    def _scoped_artifact(store: Any, token: Token | None, artifact_id: str) -> Any:
        """An artifact `token` may see, or 404, as `_scoped_request` is for a request."""
        found = store.get_artifact(artifact_id)
        if (
            found is None
            or found.status == "uploading"
            or (
                token is not None
                and (
                    admits_tenant(token, org=found.org, client=found.client) is not None
                    or (token.box is not None and token.box != found.box_id)
                    or subject_box(token.subject) not in (None, found.box_id)
                )
            )
            or not _sees_artifact(store, token, found)
        ):
            raise HTTPException(status_code=404, detail=f"no artifact {artifact_id!r}")
        return found

    @app.post("/api/boxes/{box_id}/artifacts", status_code=201)
    async def publish_artifact(
        box_id: str,
        request: Request,
        name: str = "",
        title: str | None = None,
        bundle: bool = False,
        approve: bool = False,
        session: str | None = None,
        token: Token | None = needs_peer,
    ) -> Any:
        """Publish a file from this agent's box, for people to see (`flotta-share`).

        The body is the file's bytes or, with `?bundle=1`, a zip of a page's
        folder with `index.html` at its top. `name` is the file's or folder's
        own name, `session` the Hermes session it is shared in, and
        `approve=1` makes it wait for someone's answer. `201` with the artifact,
        whose `url` is what the agent puts in its reply; `new` is false when
        this very thing was already there.

        413 past the caps, 411 without a Content-Length, 422 for what cannot be
        published, each saying why in words for the agent.
        """
        import tempfile

        from flotta import artifacts

        def scope() -> Any:
            store = store_factory()
            try:
                box = _scoped_box(store, token, box_id)
                confine_to_box(token, box, "publish from")
                return box
            finally:
                store.close()

        box = await asyncio.to_thread(scope)
        if preview_base is None or key is None:
            raise HTTPException(
                status_code=503,
                detail="this fleet has no preview address set up, so nothing can be published",
            )
        if session is not None and not 0 < len(session) <= 200:
            raise HTTPException(status_code=422, detail="session is a name of 1 to 200 characters")

        cap = artifacts.MAX_BUNDLE_BYTES if bundle else artifacts.MAX_FILE_BYTES
        too_big = HTTPException(
            status_code=413,
            detail=(
                f"a page and its assets are at most {cap // (1024 * 1024)} MB"
                if bundle
                else f"a file is at most {cap // (1024 * 1024)} MB"
            ),
        )
        declared = request.headers.get("content-length", "")
        if not declared.isdigit():
            raise HTTPException(status_code=411, detail="an upload says its Content-Length")
        if int(declared) > cap:
            raise too_big

        def keep(body: Any) -> dict[str, Any]:
            body.seek(0)
            upload = (artifacts.read_bundle if bundle else artifacts.read_file)(body, name)
            store = store_factory()
            try:
                kept, new = artifacts.publish(
                    store,
                    box,
                    upload,
                    name=name,
                    title=title,
                    approval=approve,
                    session_id=session,
                    storage=artifact_store,
                )
                if new:
                    store.add_event(
                        "box",
                        box.id,
                        "artifact_published",
                        {
                            "artifact": kept.id,
                            "title": kept.title[:EVENT_TEXT_CHARS],
                            "kind": kept.kind,
                            "size": kept.size,
                            "approval": kept.status == "waiting",
                        },
                    )
                return {"artifact": artifacts.view(store, kept, app_url=link_base), "new": new}
            finally:
                store.close()

        async with uploads:
            with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as body:
                received = 0
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > cap:
                        raise too_big
                    await asyncio.to_thread(body.write, chunk)
                try:
                    return await asyncio.to_thread(keep, body)
                except artifacts.ArtifactTooBig as exc:
                    raise HTTPException(status_code=413, detail=str(exc)) from exc
                except artifacts.ArtifactRefused as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
                except UnknownEntityError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except artifact_stores.StorageError as exc:
                    _log.warning("an artifact of %s was not kept: %s", box.id, exc)
                    raise HTTPException(
                        status_code=502, detail="the file could not be kept; try again"
                    ) from exc

    @app.get("/api/boxes/{box_id}/artifacts")
    def box_artifacts(box_id: str, token: Token | None = needs_peer_or_read) -> Any:
        """What this agent has published, newest first, those whose bytes are gone included."""
        from flotta import artifacts

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "read the artifacts of")
            found = store.list_artifacts(org=box.org, box=box.id, for_client=_clients_person(token))
            seen = [a for a in found if _sees_artifact(store, token, a)]
            return {"artifacts": artifacts.views(store, seen, app_url=link_base)}
        finally:
            store.close()

    @app.get("/api/artifacts")
    def list_artifacts(status: str = "waiting", token: Token | None = needs_read) -> Any:
        """The artifacts waiting for an answer that the caller may see, oldest
        first: the org's for the agency, one client's for its people."""
        from flotta import artifacts

        if status != "waiting":
            raise HTTPException(status_code=422, detail="the only status is waiting")
        if token is not None and (token.box is not None or subject_box(token.subject)):
            raise HTTPException(status_code=403, detail="an agent reads its own, on its own box")
        org = (token.org if token else None) or DEFAULT_ORG
        store = store_factory()
        try:
            found = store.list_artifacts(
                org=org,
                client=token.client if token else None,
                waiting_only=True,
                for_client=_clients_person(token),
            )
            seen = [a for a in found if _sees_artifact(store, token, a)]
            return {"artifacts": artifacts.views(store, seen, app_url=link_base)}
        finally:
            store.close()

    @app.get("/api/artifacts/{artifact_id}")
    def get_artifact(artifact_id: str, token: Token | None = needs_read) -> Any:
        """One artifact, and addresses that open and download it for a few minutes.

        `link` is null when its bytes are gone, or this fleet has no preview
        address. Minted on every read, for whoever is reading, because that is
        when who they are is known.
        """
        from flotta import artifacts
        from flotta.auth import mint_preview_link

        store = store_factory()
        try:
            found = _scoped_artifact(store, token, artifact_id)
            view = artifacts.view(store, found, app_url=link_base)
            link = None
            if view["available"] and preview_base is not None and key is not None:
                secret, expires = mint_preview_link(found.id, key=key)
                file = store.artifact_file(found.id, found.entry)
                alone = len(store.artifact_files(found.id)) == 1
                link = {
                    "url": previews.link_url(preview_base, secret, found.entry),
                    # A page of many files has no one file to download.
                    "download_url": (
                        previews.link_url(preview_base, secret, found.entry, download=True)
                        if alone
                        else None
                    ),
                    "content_type": file.content_type if file is not None else None,
                    "expires_at": datetime.fromtimestamp(expires, UTC).isoformat(),
                }
            return {"artifact": view, "link": link}
        finally:
            store.close()

    @app.post("/api/artifacts/{artifact_id}/decision")
    def decide_artifact(
        artifact_id: str, body: dict[str, Any], token: Token | None = needs_answer
    ) -> Any:
        """Answer a waiting artifact: `{"approve": true|false, "note": "…"?}`.

        The agency's, or anyone at its client who talks to the agent and can
        see it; not a viewer, and never an agent. The agent is told at once, in
        the conversation it published it in, and carries on (`flotta.notices`).
        """
        from flotta import artifacts, notices

        approve, note = body.get("approve"), body.get("note")
        if not isinstance(approve, bool):
            raise HTTPException(status_code=422, detail='send {"approve": true} or false')
        if note is not None and not isinstance(note, str):
            raise HTTPException(status_code=422, detail="a note is text")
        if token is not None and (token.box is not None or subject_box(token.subject)):
            raise HTTPException(status_code=403, detail="an agent approves nothing")
        store = store_factory()
        try:
            found = _scoped_artifact(store, token, artifact_id)
            if token is not None and not (token.allows(SCOPE_FLEET_WRITE) or _client_user(token)):
                raise HTTPException(
                    status_code=403, detail="your role reads what is published and does not answer"
                )
            who = (_person(store, token.subject) if token is not None else None) or (
                token.subject if token is not None else "the operator"
            )
            try:
                decided = store.decide_artifact(found.id, approve=approve, by=who, note=note)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event(
                "box",
                decided.box_id,
                "artifact_approved" if approve else "artifact_changes_requested",
                {"artifact": decided.id, "title": decided.title[:EVENT_TEXT_CHARS], "by": who},
            )
            try:
                notices.artifact_decided(store, decided)
            except Exception:
                # The answer stands, and its card says so, whatever the notice did.
                _log.exception("artifact %s: its agent was not told", decided.id)
            return {"artifact": artifacts.view(store, decided, app_url=link_base)}
        finally:
            store.close()

    @app.delete("/api/artifacts/{artifact_id}", status_code=204)
    def delete_artifact(artifact_id: str, token: Token | None = needs_write) -> None:
        """Delete a published thing for good, its bytes first. The agency's."""
        from flotta import artifacts

        store = store_factory()
        try:
            found = _scoped_artifact(store, token, artifact_id)
            try:
                artifacts.delete_bytes(store, found, artifact_store)
            except artifact_stores.StorageError as exc:
                raise HTTPException(
                    status_code=502, detail="the file could not be deleted; try again"
                ) from exc
            store.delete_artifact(found.id)
            store.add_event(
                "box",
                found.box_id,
                "artifact_deleted",
                {
                    "artifact": found.id,
                    "title": found.title[:EVENT_TEXT_CHARS],
                    "by": token.subject if token is not None else "operator",
                },
            )
        finally:
            store.close()

    # -- settling what failed (FLOTTA-201/202) ---------------------------------
    #
    # The agency's: a person who can change its agents. Not a client's people
    # or systems, and not an API key: what a client's people read of a run
    # leaves out how it was settled, and they say nothing has been dealt with.

    def _settler(token: Token | None) -> str:
        """Who is resolving or rerunning, by name, or 403."""
        if token is not None and (token.client is not None or token.box is not None):
            raise HTTPException(status_code=403, detail="that is the agency's to settle")
        return (token.subject if token is not None else None) or "the operator"

    def _note_of(body: dict[str, Any]) -> str | None:
        note = body.get("note")
        if note is not None and not isinstance(note, str):
            raise HTTPException(status_code=422, detail="a note is text")
        return note

    @app.post("/api/requests/{request_id}/retry")
    def retry_request(request_id: str, token: Token | None = needs_write) -> Any:
        """Run an approved request's work again, as the same request: once its
        last attempt failed, was held or was stopped. The request then follows
        the new run, in its conversation and on Home."""
        from flotta import work_requests

        subject = _settler(token)
        store = store_factory()
        try:
            found = _scoped_request(store, token, request_id)
            who = _person(store, subject) or subject
            try:
                retried = store.retry_request(
                    found.id,
                    prompt=work_requests.work_prompt(found, note=found.note),
                    input=work_requests.run_input(found),
                    by=who,
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except UnknownEntityError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event(
                "box",
                retried.box_id,
                "request_retried",
                {"request": retried.id, "by": who, "run": retried.work_run_id},
            )
            return {"request": work_requests.view(store, retried)}
        finally:
            store.close()

    @app.post("/api/requests/{request_id}/resolve")
    def resolve_request(
        request_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """`{"note": "…"}`: an approved request whose work failed was settled
        some other way. Its card in the conversation says so, with the note."""
        from flotta import work_requests

        subject = _settler(token)
        note = _note_of(body)
        store = store_factory()
        try:
            found = _scoped_request(store, token, request_id)
            who = _person(store, subject) or subject
            try:
                resolved = store.resolve_request(found.id, by=who, note=note)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event(
                "box", resolved.box_id, "request_resolved", {"request": resolved.id, "by": who}
            )
            return {"request": work_requests.view(store, resolved)}
        finally:
            store.close()

    @app.post("/api/runs/{run_id}/resolve")
    def resolve_run(run_id: str, body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """`{"note": "…"}`: a run that failed, was held or was stopped has been
        dealt with. Home stops asking about it; a request it was the work of is
        resolved with it."""
        subject = _settler(token)
        note = _note_of(body)
        store = store_factory()
        try:
            run = _scoped_run(store, token, run_id)
            who = _person(store, subject) or subject
            try:
                resolved = store.resolve_run(run.id, by=who, note=note)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event("task", resolved.id, "resolved", {"by": who})
            return _run_view(
                resolved, trigger_name=store.trigger_names([resolved]).get(resolved.id)
            )
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/request-policy")
    def get_request_policy(box_id: str, token: Token | None = needs_peer_or_read) -> Any:
        """The most complex work this agent may start without the agency's OK."""
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            confine_to_box(token, box, "read the request policy of")
            return _request_policy_view(store.request_policy(box.id))
        finally:
            store.close()

    @app.put("/api/boxes/{box_id}/request-policy")
    def put_request_policy(
        box_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """`{"auto_level": -1..4, "min_confidence": 0.5..0.99}`: -1 is "always ask"."""
        from flotta.store import RequestPolicy

        unknown = set(body) - {"auto_level", "min_confidence"}
        if unknown:
            raise HTTPException(status_code=422, detail=f"no setting {sorted(unknown)[0]!r}")
        level, sure = body.get("auto_level"), body.get("min_confidence")
        if level is not None and (isinstance(level, bool) or not isinstance(level, int)):
            raise HTTPException(status_code=422, detail="auto_level is a whole number")
        if sure is not None and (isinstance(sure, bool) or not isinstance(sure, int | float)):
            raise HTTPException(status_code=422, detail="min_confidence is a number")
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            current = store.request_policy(box.id)
            try:
                policy = store.set_request_policy(
                    box.id,
                    RequestPolicy(
                        auto_level=current.auto_level if level is None else level,
                        min_confidence=current.min_confidence if sure is None else float(sure),
                    ),
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            store.add_event(
                "box",
                box.id,
                "request_policy_set",
                {
                    "auto_level": policy.auto_level,
                    "min_confidence": policy.min_confidence,
                    "by": token.subject if token is not None else "operator",
                },
            )
            return _request_policy_view(policy)
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/github/repositories")
    def github_repositories(
        box_id: str, suggest: bool = True, token: Token | None = needs_write
    ) -> Any:
        """What could be granted to this agent, to suggest while granting (FLOTTA-22).

        Asks GitHub, per connected account, so a person picks a name rather than
        remembering one. Only a suggestion: `problems` says which accounts could
        not be asked, and a name missing here can still be typed and checked.
        `suggest=false` skips GitHub, for a page redrawing itself on a timer.

        Each account's list is kept briefly (FLOTTA-193,
        `GitHubApp.suggested_repositories`): a repeat open answers from it, and
        one more than a minute later answers from it while a refresh runs.
        Accounts that do have to wait for GitHub are asked side by side rather
        than one after another.
        """
        from flotta.github_app import TIMING_LOG, GitHubAppError

        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            connected = store.github_installations_for(box.org, box.client)
        finally:
            store.close()
        app_ = _github_app_or_none()
        names: list[str] = []
        truncated = False
        problems: list[str] = []
        asked = connected if suggest else []
        started = time.perf_counter()
        sources: list[str] = []
        if app_ is None:
            problems += [installation.account for installation in asked]
        else:

            def suggest_from(installation: Any) -> Any:
                try:
                    return app_.suggested_repositories(installation.installation_id)
                except GitHubAppError:
                    return None

            if len(asked) > 1:
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=min(len(asked), 4)) as pool:
                    answers = list(pool.map(suggest_from, asked))
            else:
                answers = [suggest_from(installation) for installation in asked]
            for installation, listing in zip(asked, answers, strict=True):
                if listing is None:
                    problems.append(installation.account)
                    continue
                names += listing.names
                truncated = truncated or listing.more
                sources.append(listing.source)
        if asked:
            # One line per page: how many accounts were asked, and whether each
            # answer was kept, stale or GitHub's (FLOTTA-180, FLOTTA-193).
            logging.getLogger(TIMING_LOG).info(
                "github repositories for %s: %d account(s) asked in %.0f ms (%s), %d problem(s)",
                box.id,
                len(asked),
                (time.perf_counter() - started) * 1000,
                ", ".join(sources) or "no answers",
                len(problems),
            )
        return {
            "box_id": box.id,
            "available": app_ is not None,
            "connected": [i.account for i in connected],
            "repositories": sorted(set(names)),
            "truncated": truncated,
            "problems": problems,
        }

    @app.get("/api/boxes/{box_id}/address")
    def box_address(box_id: str, token: Token | None = needs_route) -> Any:
        """Which box this is and whose, without waking it (M11).

        For the front door, which has to know a box's tenant *before* it wakes
        it: the subject check sits between this and `wake`, so a token for
        another org is refused without a machine starting on its account.

        Deliberately the smallest answer that decides: no endpoint (an asleep
        box has none worth having), no tasks, no metadata. `GET /api/boxes/{id}`
        returns all of those and is one query per task.

        Guarded like `wake`, which it is the first half of: `fleet:route` for
        the door, which finds any org's box and then checks the caller's token
        itself, or `box:chat` for a person, who finds only their own tenant's.

        The tenancy is the box's own row (M11.4). Every box made before it
        belongs to the default org's default client, which is what a token
        with no `org` claim may reach.
        """
        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            return {
                "box": {
                    "id": box.id,
                    "name": box.name,
                    "status": box.status,
                    "org": box.org,
                    "client": box.client,
                    # Whether the door speaks Hermes or the box contract (M17.2).
                    "runtime": box.runtime,
                }
            }
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/conversation-model")
    def conversation_model(box_id: str, token: Token | None = needs_fleet_route) -> Any:
        """The one model a client's conversation may move onto (FLOTTA-128).

        The front door's alone, asked only when a client asks to move: not on
        `/address`, which every request resolves through and a person's
        `box:chat` token reads, since the model is how the agency runs it.
        """
        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            return {"box_id": box.id, "model": _model_of(store, box.id)}
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/client-conversations")
    def client_conversations(box_id: str, token: Token | None = needs_route_or_write) -> Any:
        """Which of this agent's sessions are its client's (FLOTTA-126).

        The front door decides with this what a ticket may open. The agency's own
        people read it too, to open a client's conversation (FLOTTA-129): they
        hold the whole agent already. A client's people don't: they would learn
        the ids of sessions they may not open, and the door answers them.
        """
        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            return {
                "conversations": [
                    {"id": session_id, "started_at": datetime.fromisoformat(at).timestamp()}
                    for session_id, at in store.client_conversations(box.id)
                ]
            }
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/chat-conversations")
    def chat_conversations(
        box_id: str, by: str | None = None, token: Token | None = needs_fleet_route
    ) -> Any:
        """The conversations people have had with this agent, newest first (FLOTTA-276).

        The front door's alone: what it answers the agency's `session.most_recent`
        with, so a page opens the person's own conversation and never the session
        a run made. `mine` is whether `by` (the door's ticket subject) spoke in it
        at all, and `root` the id it began under when the door heard it, which
        is what Hermes lists a conversation compressed since under. Who else
        spoke is not said: the door needs only which.
        """
        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            return {
                "conversations": [
                    {
                        "id": session_id,
                        **({"root": root} if root else {}),
                        "mine": bool(by) and by in who,
                    }
                    for session_id, root, who in store.chat_conversations(box.id)
                ]
            }
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/working")
    def box_working(box_id: str, token: Token | None = needs_fleet_route) -> Any:
        """The run this agent is doing now, if it isn't a conversation's turn
        (FLOTTA-197): what the door tells the agent about with each message, so
        a person's turn doesn't start the same work, or a second heavy build,
        beside it. The door's alone, like the conversations it records."""
        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            run = store.live_run(box.id)
            if run is None or run.trigger_kind == "chat":
                return {"working": None}
            return {
                "working": {
                    "run_id": run.id,
                    "trigger_kind": run.trigger_kind,
                    "about": _run_about(store, run),
                }
            }
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/screen-lease")
    def report_screen_lease(
        box_id: str, body: dict[str, Any], token: Token | None = needs_fleet_route
    ) -> Any:
        """`{holder, since, by?, handed_back_at?}`: who holds this agent's screen,
        as the door just saw it on the agent's socket (FLOTTA-211). `holder` is
        Hermes's `human` or `agent`, `since` Hermes's own time of the change in
        epoch seconds, and `by` the subject of the socket that took it, when it
        was that one.

        `handed_back_at` is the door's own time a person handed the screen back
        (FLOTTA-213): a driving ticket's socket sent `display.lease.release` and
        Hermes's answer to it gave the lease to the agent. It clears what the
        agent filed before then (`FleetStore.hand_back_handoffs`), and a run
        parked on it carries on. Saying it again clears nothing more.

        The door's alone, like the turns it records: it reads, and this writes
        (D10). What it decides is in `provision.screen_hold`: a person's hold
        keeps the agent awake, and refuses a stop, restart or re-image of it.
        """
        from flotta.provision import SCREEN_HOLDERS, ProvisionError, record_screen_lease

        holder, since, by = body.get("holder"), body.get("since"), body.get("by")
        if holder not in SCREEN_HOLDERS:
            raise HTTPException(
                status_code=422, detail=f"holder is one of {sorted(SCREEN_HOLDERS)}"
            )
        if (
            isinstance(since, bool)
            or not isinstance(since, int | float)
            or not math.isfinite(since)
            or since <= 0
        ):
            raise HTTPException(status_code=422, detail="since is a time, in epoch seconds")
        try:
            moment = datetime.fromtimestamp(since, UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise HTTPException(
                status_code=422, detail="since is a time, in epoch seconds"
            ) from exc
        if moment > datetime.now(UTC) + timedelta(minutes=5):
            raise HTTPException(status_code=422, detail="since is not a time that has happened")
        if by is not None and (not isinstance(by, str) or not 0 < len(by) <= 200):
            raise HTTPException(status_code=422, detail="by is a subject of 1 to 200 characters")
        back = body.get("handed_back_at")
        handed_back: datetime | None = None
        if back is not None:
            if holder != "agent":
                raise HTTPException(
                    status_code=422, detail="a hand-back gives the screen to the agent"
                )
            if (
                isinstance(back, bool)
                or not isinstance(back, int | float)
                or not (math.isfinite(back) and back > 0)
            ):
                raise HTTPException(
                    status_code=422, detail="handed_back_at is a time, in epoch seconds"
                )
            try:
                handed_back = datetime.fromtimestamp(back, UTC)
            except (OverflowError, OSError, ValueError) as exc:
                raise HTTPException(
                    status_code=422, detail="handed_back_at is a time, in epoch seconds"
                ) from exc
            if handed_back > datetime.now(UTC) + timedelta(minutes=5):
                raise HTTPException(
                    status_code=422, detail="handed_back_at is not a time that has happened"
                )
        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            try:
                recorded = record_screen_lease(store, box.id, holder=holder, since=moment, by=by)
            except ProvisionError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            cleared: list[str] = []
            if handed_back is not None:
                who = (_person(store, by) or by) if by else None
                for handoff in store.hand_back_handoffs(box.id, since=handed_back, by=who):
                    cleared.append(handoff.id)
                    store.add_event(
                        "box",
                        box.id,
                        "handoff_handed_back",
                        {"handoff": handoff.id, "by": who, "run": handoff.run_id},
                    )
            answer: dict[str, Any] = {"box_id": box.id, "recorded": recorded}
            if handed_back is not None:
                answer["handed_back"] = cleared
            return answer
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/client-conversations", status_code=201)
    def add_client_conversation(
        box_id: str, body: dict[str, Any], token: Token | None = needs_fleet_route
    ) -> Any:
        """A session the door just saw a client make."""
        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not 0 < len(session_id) <= 200:
            raise HTTPException(status_code=422, detail="session_id is the session's stored id")
        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            store.add_client_conversation(box.id, session_id)
            return {"id": session_id}
        finally:
            store.close()

    # -- a conversation's turns, as runs (M14.6) ----------------------------
    #
    # The door is the one process that sees every frame of a person's
    # conversation, so it records each turn as a `chat` run: opened when the
    # agent starts answering, ended with its steps when it has answered. Both
    # with the door's `fleet:route` token, and both best effort on the door's
    # side (`flotta.door.turns`), so a slow control plane costs a conversation
    # nothing. A run per turn, not per conversation: see `door/turns.py`.

    def _door_time(value: Any, name: str) -> datetime | None:
        """A time the door heard something at, or None if it sent none.

        The door sends its calls off the conversation, so they land late, and
        the run's times are when the turn happened (`open_chat_run`). Within a
        run's deadline of now and not ahead of it: anything else is a clock or
        a bug, and a 422 says so rather than a run that began last year.
        """
        if value is None:
            return None
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"{name} is an ISO time") from exc
        now = datetime.now(UTC)
        if moment.tzinfo is None or not (
            now - timedelta(seconds=RUN_DEADLINE_S) <= moment <= now + timedelta(seconds=5)
        ):
            raise HTTPException(status_code=422, detail=f"{name} is not a time of this turn")
        return moment

    @app.post("/api/boxes/{box_id}/chat-runs", status_code=201)
    def open_chat_run(
        box_id: str, body: dict[str, Any], token: Token | None = needs_fleet_route
    ) -> Any:
        """`{prompt, session_id, by, client, started_at, stored_session_id?,
        conversation_root?}`: a turn began; `stored_session_id` is the
        conversation it is listed and opened by, when the door heard which
        (FLOTTA-173), and `conversation_root` the id that conversation began
        under, when it was compressed and the door heard that (FLOTTA-276). 409 while the agent
        is doing another run, and the turn is then not recorded: its model
        calls belong to that run (`FleetStore._run_for_call`)."""
        session_id, by = body.get("session_id"), body.get("by")
        for name, value in (("session_id", session_id), ("by", by)):
            if not isinstance(value, str) or not 0 < len(value) <= 200:
                raise HTTPException(
                    status_code=422, detail=f"{name} is a name of 1 to 200 characters"
                )
        stored, root = body.get("stored_session_id"), body.get("conversation_root")
        for name, value in (("stored_session_id", stored), ("conversation_root", root)):
            if value is not None and (not isinstance(value, str) or not 0 < len(value) <= 200):
                raise HTTPException(
                    status_code=422, detail=f"{name} is a name of 1 to 200 characters"
                )
        prompt = body.get("prompt")
        prompt = prompt if isinstance(prompt, str) and prompt.strip() else CHAT_NO_PROMPT
        started_at = _door_time(body.get("started_at"), "started_at")
        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            try:
                run = store.open_chat_run(
                    box.id,
                    prompt,
                    input={
                        "session_id": session_id,
                        "by": by,
                        "client": bool(body.get("client")),
                        **({"stored_session_id": stored} if stored else {}),
                        **({"conversation_root": root} if stored and root else {}),
                    },
                    started_at=started_at,
                )
            except BoxBusyError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=f"no box {box_id!r}") from exc
            store.add_event("task", run.id, "created", {"trigger": "chat", "by": by})
            return {"id": run.id, "status": run.status}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/runs/{run_id}/steps")
    def finish_chat_run(
        box_id: str, run_id: str, body: dict[str, Any], token: Token | None = needs_fleet_route
    ) -> Any:
        """`{steps, status, output?, error_class?, approvals?, ended_at?}`: the turn ended,
        `done` or `failed`. Only a chat run of this box, still running."""
        steps = body.get("steps") or []
        status = body.get("status")
        if not isinstance(steps, list) or not all(isinstance(x, dict) for x in steps):
            raise HTTPException(status_code=422, detail="steps is a list of objects")
        if status not in ("done", "failed"):
            raise HTTPException(status_code=422, detail="a turn ends done or failed")
        output, error_class = body.get("output"), body.get("error_class")
        approvals = body.get("approvals")
        ended_at = _door_time(body.get("ended_at"), "ended_at")
        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            try:
                run = store.finish_chat_run(
                    run_id,
                    box.id,
                    status,
                    output=output if isinstance(output, str) else None,
                    steps=steps[:CHAT_MAX_STEPS_SENT],
                    approval_count=approvals if isinstance(approvals, int) else None,
                    error_class=str(error_class)[:80] if error_class else None,
                    now=ended_at,
                )
            except UnknownEntityError as exc:
                raise HTTPException(status_code=404, detail=f"no chat run {run_id!r}") from exc
            except InvalidTransitionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            store.add_event("task", run.id, status, {"trigger": "chat"})
            return {"id": run.id, "status": run.status}
        finally:
            store.close()

    # -- a conversation's approvals (FLOTTA-166) --------------------------------
    # The door holds a person's conversation, so it records what the agent asks
    # there against the turn's chat run: then `GET /api/approvals` lists it next
    # to a delivered run's, and `POST /api/runs/{id}/approval` answers it, which
    # the door carries to the box on that socket. Only the door, for the box
    # whose socket it heard, and only a chat run of that box.

    def _door_chat_run(store: FleetStore, token: Token | None, box_id: str, run_id: str) -> Any:
        box = _routable_box(store, token, box_id)
        try:
            return store.chat_run_of(run_id, box.id)
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=f"no chat run {run_id!r}") from exc

    @app.post("/api/boxes/{box_id}/runs/{run_id}/approvals", status_code=201)
    def ask_chat_approval(
        box_id: str, run_id: str, body: dict[str, Any], token: Token | None = needs_fleet_route
    ) -> Any:
        """`{request_id, command?, description?, choices?}`: the agent asked a
        person, in this turn, as the box's request `request_id`."""
        from flotta.box.approvals import FLOTTA_APPROVAL_TIMEOUT_S
        from flotta.runner import DEFAULT_CHOICES

        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 200:
            raise HTTPException(status_code=422, detail="request_id is the box's request id")
        choices = body.get("choices")
        if isinstance(choices, list) and choices and all(isinstance(c, str) for c in choices):
            offered = [c[:40] for c in choices[:10]]
        else:
            offered = list(DEFAULT_CHOICES)

        def text(value: Any) -> str | None:
            return value[:2000] if isinstance(value, str) else None

        store = store_factory()
        try:
            run = _door_chat_run(store, token, box_id, run_id)
            if run.status != "running":
                raise HTTPException(status_code=409, detail=f"run {run_id!r} is {run.status}")
            approval = store.ask_approval(
                run.id,
                request_id=request_id,
                command=text(body.get("command")),
                description=text(body.get("description")),
                choices=offered,
                expires_at=datetime.now(UTC) + timedelta(seconds=FLOTTA_APPROVAL_TIMEOUT_S),
            )
            return {"id": approval.id, "status": approval.status}
        finally:
            store.close()

    @app.get("/api/boxes/{box_id}/runs/{run_id}/approvals")
    def held_chat_approvals(
        box_id: str, run_id: str, token: Token | None = needs_fleet_route
    ) -> Any:
        """The turn's approvals, for the door that holds its socket: reading them
        says it is still listening (`hold_approvals`), so they stay answerable."""
        from dataclasses import asdict

        store = store_factory()
        try:
            run = _door_chat_run(store, token, box_id, run_id)
            store.hold_approvals(run.id)
            return {"approvals": [asdict(a) for a in store.run_approvals(run.id)]}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/runs/{run_id}/approvals/settled")
    def settle_chat_approval(
        box_id: str, run_id: str, body: dict[str, Any], token: Token | None = needs_fleet_route
    ) -> Any:
        """`{request_id, choice?, by?}`: settled on the socket itself. With a
        `choice`, the person there answered it; without, the box withdrew it."""
        from dataclasses import asdict

        request_id, choice, by = body.get("request_id"), body.get("choice"), body.get("by")
        if not isinstance(request_id, str) or not request_id:
            raise HTTPException(status_code=422, detail="request_id is the box's request id")
        if choice is not None and not isinstance(choice, str):
            raise HTTPException(status_code=422, detail="choice is a string")
        store = store_factory()
        try:
            run = _door_chat_run(store, token, box_id, run_id)
            settled = store.settle_approval(
                run.id,
                request_id,
                choice=choice[:40] if choice else None,
                by=by[:200] if isinstance(by, str) else None,
            )
            if settled is None:
                raise HTTPException(status_code=404, detail=f"no approval {request_id!r}")
            return asdict(settled)
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/runs/{run_id}/approvals/{approval_id}/delivered")
    def chat_approval_delivered(
        box_id: str, run_id: str, approval_id: str, token: Token | None = needs_fleet_route
    ) -> Any:
        """The door carried a person's answer from outside to the box."""
        store = store_factory()
        try:
            run = _door_chat_run(store, token, box_id, run_id)
            approval = store.get_approval(approval_id)
            if approval is None or approval.run_id != run.id:
                raise HTTPException(status_code=404, detail=f"no approval {approval_id!r}")
            store.mark_delivered(approval.id)
            return {"id": approval.id}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/wake")
    def wake_box_endpoint(box_id: str, token: Token | None = needs_route) -> Any:
        """Ensure a box is up so it can be addressed. Idempotent.

        Exists for the front door (M5b), which cannot reach the substrate
        itself: a request for `<box>.flotta.dev` normally arrives while the box
        is *asleep* — that is the cost argument, not an edge case — so
        something has to start it, and D10 says that something must be code
        that can reach the substrate. The door asks; the control plane acts.

        **Guarded by `box:chat`, not a scope of its own.** A box is asleep most
        of the time, so anything permitted to talk to one must be permitted to
        wake it or the permission means nothing. A separate `box:wake` would be
        a scope nobody could sensibly withhold. The door holds `fleet:route`
        instead, because it wakes any org's box once it has checked the caller
        (`_routable_box`).

        `wake_box`, not `start_box`: the operator's verb refuses anything that
        is not `stopped`, which is right when a human asks and wrong here — the
        addressing path has to accept an already-running box, and reconcile a
        row that disagrees with the substrate. Fly stops machines on its own
        during a host drain.
        """
        from datetime import UTC

        from flotta.budgets import paused_message
        from flotta.provision import (
            BoxPaused,
            MachineBusy,
            ProvisionError,
            suspended_wake_message,
            wake_box,
        )

        store = store_factory()
        try:
            box = _routable_box(store, token, box_id)
            # Before the activity: a tab left open must not hold a paused machine
            # awake, or a suspended org's (FLOTTA-184). 402 for both, which the door
            # closes with as 4402 and the control plane's words; the web app tells
            # them apart by the org's status on `/api/me`.
            owner = store.get_org(box.org)
            if owner is not None and owner.held:
                raise HTTPException(status_code=402, detail=suspended_wake_message(box, owner))
            if box.status == "paused":
                raise HTTPException(
                    status_code=402, detail=paused_message(store, box, datetime.now(UTC))
                )
            _record_activity(store, box.id)
            try:
                result = wake_box(box.id, store=store, reason="front-door")
            except BoxPaused as exc:
                raise HTTPException(status_code=402, detail=str(exc)) from exc
            except MachineBusy as exc:
                # Being upgraded or changed (FLOTTA-319), past the wait `wake_box`
                # already gave it. Not broken: try again in a minute.
                raise HTTPException(
                    status_code=503, detail=str(exc), headers={"Retry-After": "60"}
                ) from exc
            except ProvisionError as exc:
                # 409 for an illegal state (a torn-down box cannot be woken),
                # 502 for the substrate failing to start it. The caller can act
                # on the first and only retry the second.
                status = 409 if "only a running or stopped box" in str(exc) else 502
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            return {"box": _box_dict(_routable_box(store, token, box.id)), **result}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/unpause")
    def unpause_box_endpoint(box_id: str, token: Token | None = needs_admin) -> Any:
        """Let a box a budget paused be woken again, now rather than a sweep later.

        409 while a budget still holds it, naming the budget: the sweep would only
        pause it again, so the answer is to raise the limit. See `flotta.budgets`.
        """
        from flotta.provision import BudgetHolds, ProvisionError, unpause_box

        store = store_factory()
        try:
            box = _operated_box(store, token, box_id)
            try:
                result = unpause_box(box.id, store=store)
            except BudgetHolds as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ProvisionError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            return {"box": _box_dict(_operated_box(store, token, box.id)), **result}
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/sleep")
    def sleep_box_endpoint(
        box_id: str, token: Token | None = needs_write, force: bool = False
    ) -> Any:
        """Put an agent to sleep now, rather than when it has been idle long enough.

        The web app's "sleep" button (M12.8). The reconcile loop already sleeps
        an idle agent (`sleep_idle_boxes`); this is the same `stop_box`, asked
        for by a person, so the row moves only after the substrate released the
        machine. Idempotent: an agent already asleep answers 200.

        **`fleet:write`, not `box:chat`.** Waking takes `box:chat` because
        talking to an agent wakes it anyway. Sleeping is a decision about the
        agent, like changing its model, and a client's read-only view cannot
        make it.

        409 for what the caller can fix (a task still running, an agent that is
        not running, a person using its screen: FLOTTA-211, and `?force=true`
        for the operator), 502 for the substrate failing, as `/wake` answers.
        """
        from flotta.provision import ProvisionError, stop_box

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            went_ahead = _refuse_screen_held(store, box, token, force=force, verb="put to sleep")
            try:
                result = stop_box(box.id, store=store, reason="asked")
            except ProvisionError as exc:
                status = 502 if str(exc).startswith("could not stop") else 409
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            went_ahead()
            return {"box": _box_dict(_scoped_box(store, token, box.id)), **result}
        finally:
            store.close()

    # -- what people ask (FLOTTA-283, `flotta.topics`) -----------------------------
    #
    # An agency's clients' asks, grouped into topics once a day by a model the
    # fleet pays for. These routes are the agency's own: never a client's
    # people, who are told there is no such org.

    topics_state: dict[str, Any] = {}

    async def _topics_run(org_id: str) -> str:
        """One org's daily run, with this process's key and endpoint for the call."""
        import json as jsonlib
        import os
        import uuid

        import httpx

        from flotta import architect, topics
        from flotta.gateway import app as gateway
        from flotta.inference import is_openrouter

        provider_key = (os.environ.get(architect.KEY_ENV) or "").strip()
        base_url = (os.environ.get("FLOTTA_MODEL_BASE_URL") or "").strip().rstrip("/")
        reported = is_openrouter(base_url)

        async def send(payload: dict[str, Any], admitted: topics.Admitted) -> tuple[int, Any]:
            if "client" not in topics_state:
                topics_state["client"] = httpx.AsyncClient(
                    transport=architect_transport, timeout=topics.TIMEOUT_S, trust_env=False
                )
            raw = jsonlib.dumps(payload).encode()
            response = await topics_state["client"].post(
                f"{base_url}/chat/completions",
                content=raw,
                headers={
                    "authorization": f"Bearer {provider_key}",
                    "content-type": "application/json",
                    "accept-encoding": "identity",
                },
            )
            try:
                body = response.json()
            except ValueError:
                body = None
            usage = body.get("usage") if isinstance(body, dict) else None
            counted = gateway._reported(usage)
            answered = response.status_code == 200
            if counted is not None:
                tokens = counted
            elif answered:
                # An answer with no count is priced from its size: never free.
                tokens = (
                    gateway._estimated_tokens(len(raw)),
                    gateway._estimated_tokens(len(response.content)),
                    0,
                )
            else:
                tokens = (0, 0, 0)

            def write() -> None:
                store = store_factory()
                try:
                    store.record_architect_usage(
                        org=org_id,
                        user_id="",
                        model=admitted.model,
                        upstream="openrouter" if reported else "custom",
                        tokens_in=tokens[0],
                        tokens_out=tokens[1],
                        tokens_cached=tokens[2],
                        idempotency_key=uuid.uuid4().hex,
                        eur_per_usd=admitted.eur_per_usd,
                        status=response.status_code,
                        estimated=counted is None and answered,
                        reported_cost_nano=gateway._reported_cost(usage) if reported else None,
                        now=datetime.now(UTC),
                        purpose=topics.PURPOSE,
                    )
                finally:
                    store.close()

            await asyncio.to_thread(write)
            return response.status_code, body

        return await topics.run_for_org(
            store_factory,
            org_id,
            send=send if provider_key and base_url else None,
            cost_is_reported=reported,
        )

    #: One org's run, as the loop calls it: also what a test calls.
    app.state.group_asks = _topics_run

    @app.get("/api/orgs/{org_id}/topics")
    def org_topics(
        org_id: str,
        days: int = 30,
        client: str | None = None,
        box: str | None = None,
        token: Token | None = needs_read,
    ) -> Any:
        """What an org's clients' people asked its agents, grouped by topic,
        over the last `days` (7, 30 or 90), most asked first.

        For the agency's own people: an owner or a member. A client's person is
        told there is no such org, and no token reads another org's.

        - `asks` is every ask in the period, `unmatched` the ones under no
          topic, `people` how many different people asked, and `enough` whether
          that is enough asks to say what is asked most.
        - Each topic has its `name`, an `example` (one ask, short, in the
          person's words), `asked` and `asked_before` (the period before, for a
          trend), `people`, and `boxes`, most first: `{box_id, box_name,
          box_display_name, client, asked}`.
        - `?client=` and `?box=` keep only one client's or one agent's asks.
        - `read_at` is when the asks were last read and grouped, and `outcome`
          how that went (`flotta.topics.run_for_org`): `capped` is an agency
          whose allowance for the month is used, whose topics are from before.
        - `on` is the agency's switch (`PUT`). Off, there is nothing to list.
        """
        _agency_of(token, org_id)
        from flotta import topics

        try:
            period = topics.check_days(days)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            return {
                "org": org_id,
                **topics.report(
                    store, org_id, days=period, now=datetime.now(UTC), client=client, box=box
                ),
            }
        finally:
            store.close()

    @app.get("/api/orgs/{org_id}/topics/{topic_id}/asks")
    def org_topic_asks(
        org_id: str,
        topic_id: str,
        days: int = 30,
        client: str | None = None,
        box: str | None = None,
        token: Token | None = needs_read,
    ) -> Any:
        """The newest asks under one topic, with what each person said: up to
        50 of `{run_id, box_id, client, asked_at, said}`. The agency's own
        people only, as the topics are; `said` is the start of the message, as
        a run's prompt is."""
        _agency_of(token, org_id)
        from flotta import topics

        try:
            period = topics.check_days(days)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            topic = next((t for t in store.org_topics(org_id) if t.id == topic_id), None)
            if topic is None:
                raise HTTPException(status_code=404, detail=f"no topic {topic_id!r}")
            asks = store.asks_of_topic(
                org_id,
                topic.id,
                since=datetime.now(UTC) - timedelta(days=period),
                client=client,
                box=box,
            )
        finally:
            store.close()
        for ask in asks:
            ask["said"] = topics.clipped(topics.own_words(ask["said"]), 400)
        return {"topic": {"id": topic.id, "name": topic.name}, "asks": asks}

    @app.put("/api/orgs/{org_id}/topics")
    def put_org_topics(org_id: str, body: dict[str, Any], token: Token | None = needs_admin) -> Any:
        """Turn "what people ask" on or off for an org: `{"on": false}`. Its owner's.

        Off stops the grouping and its model calls, and deletes what was kept:
        the topics and each ask's row. The conversations themselves are runs,
        and are untouched. On again starts from the runs there are.
        """
        _admin_of(token, org_id)
        on = body.get("on")
        if not isinstance(on, bool):
            raise HTTPException(status_code=422, detail='expected {"on": true} or {"on": false}')
        store = store_factory()
        try:
            _org_or_404(store, org_id)
            store.set_topics_on(org_id, on)
        finally:
            store.close()
        _log.info(
            "what people ask: %s for %s, by %s",
            "on" if on else "off",
            org_id,
            token.subject if token is not None else "operator",
        )
        return {"org": org_id, "on": on}

    # -- the Architect (FLOTTA-250, `flotta.architect`) ---------------------------
    #
    # An assistant for an agency's own people, in a front end: it answers about
    # the account with the fleet API's tools (`POST /mcp`). Its model calls are
    # made at the gateway, on the fleet's key and an allowance per org. These
    # routes hand a signed-in person the ticket for that, and say what it cost.

    def _architect_person(token: Token | None) -> tuple[str, str]:
        """`(user id, org)` of the signed-in person asking, or 403.

        A person, because the allowance is an agency's people's and its spend
        names who asked: a token an owner minted for a script is neither.
        """
        subject = token.subject if token is not None else ""
        if not subject.startswith(USER_SUBJECT_PREFIX):
            raise HTTPException(
                status_code=403, detail="the Architect is for a signed-in person of an agency"
            )
        assert token is not None
        return subject[len(USER_SUBJECT_PREFIX) :], token.org or DEFAULT_ORG

    architect_state: dict[str, Any] = {}

    def _architect_row(**row: Any) -> None:
        store = store_factory()
        try:
            store.record_architect_usage(**row)
        finally:
            store.close()

    @app.post("/api/architect/completions")
    async def architect_completions(request: Request, token: Token | None = needs_write) -> Any:
        """One model call for the Architect: an OpenAI chat completion, streamed
        or whole, with the conversation's `messages` and the `tools` it may call.

        For the web app's server, acting for a signed-in person of an agency who
        can change things: an owner or a builder. Not a client's people, and not
        while viewing an agency as its owner.

        - **The model is the operator's** (`FLOTTA_ARCHITECT_MODEL`, else the
          model for new agents), whatever the body names, and an answer is at
          most `architect.MAX_OUTPUT` tokens.
        - **The fleet pays, on an allowance.** The call is made with
          `$FLOTTA_ARCHITECT_API_KEY`, and the org's month is checked before
          anything is sent: used up is a 402 with `code` and `allowance`, and so
          is anything that would leave the call uncounted.
        - **What it cost is written to `architect_usage`**, never to `usage`,
          which is what the agency's budgets and invoice add up.
        """
        import json as jsonlib
        import os
        import uuid

        import httpx
        from fastapi.responses import JSONResponse

        from flotta import architect
        from flotta.gateway import app as gateway
        from flotta.inference import is_openrouter

        user_id, org_id = _architect_person(token)
        provider_key = (os.environ.get(architect.KEY_ENV) or "").strip()
        base_url = (os.environ.get("FLOTTA_MODEL_BASE_URL") or "").strip().rstrip("/")
        if not provider_key or not base_url:
            raise HTTPException(
                status_code=503,
                detail="the fleet's operator has not set the Architect up: it has no model key",
            )
        started = time.monotonic()
        try:
            payload = jsonlib.loads(await request.body(), object_pairs_hook=gateway._no_repeats)
            architect.shaped(payload, "unchosen")
        except architect.BadCall as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=400, detail="expected a JSON body, with no repeated keys"
            ) from exc
        refused = gateway._refused_field(payload)
        if refused is not None:
            raise HTTPException(
                status_code=400, detail=f"the Architect's route adds nothing to a call: {refused!r}"
            )
        reported = is_openrouter(base_url)

        def verdict_of() -> Any:
            store = store_factory()
            try:
                return architect.admit(
                    store, org_id, now=datetime.now(UTC), cost_is_reported=reported
                )
            finally:
                store.close()

        try:
            verdict = await asyncio.to_thread(verdict_of)
        except Exception:
            _log.exception("the Architect's allowance could not be checked")
            verdict = architect.unchecked()
        if isinstance(verdict, architect.Refusal):
            return JSONResponse(verdict.body(), status_code=verdict.status)

        sent = architect.shaped(payload, verdict.model)
        raw = jsonlib.dumps(sent).encode()
        call = uuid.uuid4().hex
        if "client" not in architect_state:
            architect_state["client"] = httpx.AsyncClient(
                transport=architect_transport, timeout=gateway._TIMEOUT, trust_env=False
            )
            architect_state["ledger"] = gateway._Ledger(_architect_row)

        def write(status: int, *, usage: Any = None, chars: int | None = None) -> None:
            counted = gateway._reported(usage)
            if counted is not None:
                tokens = counted
            elif chars is None:
                tokens = (0, 0, 0)
            else:
                tokens = (
                    gateway._estimated_tokens(len(raw)),
                    gateway._estimated_tokens(chars),
                    0,
                )
            _log.info(
                "architect call for %s: %s, %d in, %d out, %d ms",
                org_id,
                status,
                tokens[0],
                tokens[1],
                int((time.monotonic() - started) * 1000),
            )
            architect_state["ledger"].write(
                org=org_id,
                user_id=user_id,
                model=verdict.model,
                upstream="openrouter" if reported else "custom",
                tokens_in=tokens[0],
                tokens_out=tokens[1],
                tokens_cached=tokens[2],
                idempotency_key=call,
                eur_per_usd=verdict.eur_per_usd,
                status=status,
                estimated=counted is None and chars is not None,
                # Only OpenRouter's: nothing says what another endpoint's field means.
                reported_cost_nano=gateway._reported_cost(usage) if reported else None,
                now=datetime.now(UTC),
            )

        return await gateway.send_metered(
            architect_state["client"],
            url=f"{base_url}/chat/completions",
            headers={
                "authorization": f"Bearer {provider_key}",
                "content-type": "application/json",
                # Usage is read out of the body, so it has to arrive readable.
                "accept-encoding": "identity",
            },
            payload=sent,
            raw=raw,
            key=provider_key,
            write=write,
        )

    @app.get("/api/architect/allowance")
    def architect_allowance(token: Token | None = needs_read) -> Any:
        """Where the caller's agency's Architect allowance stands this month:
        what it may use, what it has, and when the month turns. For the
        agency's own people; a client's people are not told what it costs."""
        if token is not None and not (
            token.allows(SCOPE_FLEET_WRITE) or token.allows(SCOPE_ORG_ADMIN)
        ):
            raise HTTPException(
                status_code=403, detail="the Architect's allowance is the agency's to see"
            )
        from flotta import architect

        org_id = (token.org if token else None) or DEFAULT_ORG
        store = store_factory()
        try:
            return architect.standing(store, org_id, now=datetime.now(UTC)).as_dict()
        finally:
            store.close()

    @app.get("/api/architect/spend")
    def architect_spend(token: Token | None = needs_read) -> Any:
        """What every agency's Architect has cost this month, for whoever pays
        for it: one entry per org that made a call, and the allowance each has.

        And whether it can answer at all (`ready`): it needs a model key of its
        own (`has_key`, never the key), somewhere to send calls, and a model.
        Without them it has cost nothing because it has answered nobody, and a
        page that showed only the nothing would be hiding why."""
        _require_operator(token, "read what the Architect costs across the fleet")
        from flotta import architect
        from flotta.budgets import period_start
        from flotta.settings import architect_monthly_eur_nano

        now = datetime.now(UTC)
        since = period_start("month", now)
        store = store_factory()
        try:
            by_org = store.architect_spend_by_org(since=since)
            allowance = architect_monthly_eur_nano(store)
            model = architect.model_for(store)
        finally:
            store.close()
        has_key = bool((os.environ.get(architect.KEY_ENV) or "").strip())
        has_url = bool((os.environ.get("FLOTTA_MODEL_BASE_URL") or "").strip())
        return {
            "since": since.isoformat(),
            "allowance_eur_nano": allowance,
            "model": model,
            "has_key": has_key,
            "ready": has_key and has_url and model is not None,
            "orgs": [
                {
                    "org": org_id,
                    "spent_eur_nano": spend.eur_nano,
                    "unpriced": spend.unpriced,
                    "calls": calls,
                }
                for org_id, (spend, calls) in by_org.items()
            ],
        }

    # A person's chats with the Architect (FLOTTA-250): theirs alone. Nobody else
    # in the agency reads one, the operator included, and a session viewing an
    # agency keeps none: it holds no `fleet:write`, which every one of these asks.

    def _architect_chat_view(chat: Any, messages: Any = None) -> dict[str, Any]:
        import json as jsonlib

        view: dict[str, Any] = {
            "id": chat.id,
            "title": chat.title,
            "created_at": chat.created_at,
            "updated_at": chat.updated_at,
        }
        if messages is not None:
            view["messages"] = [
                {
                    "id": m.id,
                    "seq": m.seq,
                    "role": m.role,
                    "content": jsonlib.loads(m.content),
                    "created_at": m.created_at,
                }
                for m in messages
            ]
        return view

    @app.get("/api/architect/chats")
    def list_architect_chats(
        q: str | None = None, limit: int = 50, token: Token | None = needs_write
    ) -> Any:
        """The caller's own chats with the Architect in this agency, the one last
        added to first; `?q=` those whose title holds it. Never their messages."""
        user_id, org_id = _architect_person(token)
        store = store_factory()
        try:
            chats = store.architect_chats(
                org_id, user_id, q=(q or "").strip() or None, limit=min(max(limit, 1), 200)
            )
        finally:
            store.close()
        return {"chats": [_architect_chat_view(c) for c in chats]}

    @app.post("/api/architect/chats", status_code=201)
    def create_architect_chat(body: dict[str, Any], token: Token | None = needs_write) -> Any:
        """Start a chat: `{"title"?: "..."}`. Empty until messages are added."""
        from flotta import architect
        from flotta.store import ArchitectChatFullError

        user_id, org_id = _architect_person(token)
        if not isinstance(body, dict) or set(body) - {"title"}:
            raise HTTPException(status_code=422, detail='expected {"title"?: "..."}')
        try:
            title = architect.chat_title(body.get("title"))
        except architect.BadChat as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            chat = store.create_architect_chat(
                org_id, user_id, title, limit=architect.CHATS_PER_PERSON
            )
        except ArchitectChatFullError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        return _architect_chat_view(chat, [])

    @app.get("/api/architect/chats/{chat_id}")
    def get_architect_chat(chat_id: str, token: Token | None = needs_write) -> Any:
        """One of the caller's chats, with everything said in it, in order."""
        user_id, org_id = _architect_person(token)
        store = store_factory()
        try:
            chat = store.architect_chat(org_id, user_id, chat_id)
            if chat is None:
                raise HTTPException(status_code=404, detail=f"no chat {chat_id!r}")
            return _architect_chat_view(chat, store.architect_messages(chat.id))
        finally:
            store.close()

    @app.patch("/api/architect/chats/{chat_id}")
    def rename_architect_chat(
        chat_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Name one of the caller's chats: `{"title": "..."}`."""
        from flotta import architect

        user_id, org_id = _architect_person(token)
        if not isinstance(body, dict) or set(body) != {"title"}:
            raise HTTPException(status_code=422, detail='expected {"title": "..."}')
        try:
            title = architect.chat_title(body["title"])
        except architect.BadChat as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            if not store.rename_architect_chat(org_id, user_id, chat_id, title):
                raise HTTPException(status_code=404, detail=f"no chat {chat_id!r}")
            chat = store.architect_chat(org_id, user_id, chat_id)
        finally:
            store.close()
        return _architect_chat_view(chat)

    @app.post("/api/architect/chats/{chat_id}/messages", status_code=201)
    def add_architect_messages(
        chat_id: str, body: dict[str, Any], token: Token | None = needs_write
    ) -> Any:
        """Add a turn to one of the caller's chats: `{"messages": [{"role",
        "content"}, ...]}`, all or none. `content` is any JSON and is kept as
        given: the control plane does not read what was said."""
        from flotta import architect
        from flotta.store import ArchitectChatFullError

        user_id, org_id = _architect_person(token)
        if not isinstance(body, dict) or set(body) != {"messages"}:
            raise HTTPException(status_code=422, detail='expected {"messages": [...]}')
        try:
            messages = architect.chat_messages(body["messages"])
        except architect.BadChat as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store = store_factory()
        try:
            added = store.append_architect_messages(
                org_id, user_id, chat_id, messages, limit=architect.MESSAGES_PER_CHAT
            )
            chat = store.architect_chat(org_id, user_id, chat_id)
        except UnknownEntityError as exc:
            raise HTTPException(status_code=404, detail=f"no chat {chat_id!r}") from exc
        except ArchitectChatFullError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()
        return _architect_chat_view(chat, added)

    @app.delete("/api/architect/chats/{chat_id}")
    def delete_architect_chat(chat_id: str, token: Token | None = needs_write) -> Any:
        """Delete one of the caller's chats, and everything said in it."""
        user_id, org_id = _architect_person(token)
        store = store_factory()
        try:
            if not store.delete_architect_chat(org_id, user_id, chat_id):
                raise HTTPException(status_code=404, detail=f"no chat {chat_id!r}")
        finally:
            store.close()
        return {"deleted": chat_id}

    @app.post("/api/boxes/{box_id}/ticket")
    def chat_ticket(box_id: str, token: Token | None = needs_chat) -> Any:
        """A chat ticket for this one agent, for a browser to open it with (M12.5).

        For the web app's server, which holds the person's session and hands
        the ticket to the page for one connection: `box:chat` on this box and
        nothing else, for `TICKET_TTL_S`. The door takes it in
        `Sec-WebSocket-Protocol` from an allowed `Origin` (`flotta.door.app`);
        `protocols` is what the page offers and `url` where.

        Scoped like every box route, and by `admits` as well, so a box's own
        token cannot get a ticket for a colleague. Nothing is woken: the door
        does that when the socket opens, which may be never.

        `screen` is what the ticket may do with the agent's screen
        (`flotta.auth.screen_grant`): `control` for the agency, `watch` for a
        client's people unless the agency lets them drive this agent, and `none`
        for an agent without one.
        """
        if key is None:
            raise HTTPException(
                status_code=503,
                detail=f"no {SIGNING_KEY_ENV}: a ticket is signed, and the door checks it",
            )
        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            if token is not None and admits(
                token, box_id=box.id, box_name=box.name, org=box.org, client=box.client
            ):
                raise HTTPException(status_code=404, detail=f"no box {box_id!r}")
            if is_terminal("box", box.status):
                raise HTTPException(status_code=409, detail=f"box {box.name!r} is {box.status}")
            answers_approvals = store.clients_answer_approvals(box.id)
            screen = screen_grant(
                token,
                has_screen=box.screen,
                client_control=box.screen and store.clients_control_screen(box.id),
            )
        finally:
            store.close()
        ticket = mint_ticket(
            subject=token.subject if token is not None else "operator",
            box_id=box.id,
            org=box.org,
            client=box.client,
            key=key,
            # Someone who can change the agent anyway. Anyone else gets a
            # conversation and no more, which is what a ticket says by default.
            full_access=token is None or token.allows(SCOPE_FLEET_WRITE),
            answers_approvals=answers_approvals,
            screen=screen,
        )
        from flotta.client import ticket_url

        return {
            "ticket": ticket,
            "ttl_s": TICKET_TTL_S,
            "box": {"id": box.id, "name": box.name},
            "url": ticket_url(box.name),
            "protocols": [CHAT_PROTOCOL, f"{TICKET_PROTOCOL_PREFIX}{ticket}"],
            # What the ticket says, for the page to offer: the door decides.
            "screen": screen,
        }

    # -- what a person might say next (FLOTTA-282) --------------------------
    #
    # Proposed by the control plane from the turn the door recorded, with one
    # model call through the gateway as the agent: see `flotta.next_steps`.

    next_steps_state: dict[str, Any] = {}
    #: What was proposed for a turn, by its run: asking again costs nothing.
    next_steps_made: dict[str, list[str]] = {}

    def _turns_by(box: str, by: str) -> list[Any]:
        from flotta import next_steps

        store = store_factory()
        try:
            return store.chat_turns_by(box, by, limit=next_steps.TURNS)
        finally:
            store.close()

    @app.post("/api/boxes/{box_id}/next-steps")
    async def propose_next_steps(
        box_id: str, body: dict[str, Any], token: Token | None = needs_chat
    ) -> Any:
        """Up to three things the caller might say next to this agent, after
        the answer to `{"said": "<the message they just sent>"}`: `{"steps": [...]}`.

        For whoever had the turn, and nobody else: it is read from the `chat`
        runs the door recorded with the caller's own ticket, so nobody is
        proposed anything from a conversation that was not theirs. `said` only
        picks which turn, so that a page asking before the door has recorded
        its turn waits for it (`next_steps.WAIT_S`) and is never answered from
        the one before.

        **One model call through the gateway, as the agent**, on its model: on
        its usage, under its budgets. None for an agent whose agency turned
        them off, one that is paused, or a fleet with no gateway.

        **No suggestions is an answer, not an error**: `steps` is empty and
        `why` says which of those it was, for whoever is looking. A front end
        shows nothing.
        """
        import httpx

        from flotta import next_steps
        from flotta.provision import gateway_token, gateway_url

        said = body.get("said")
        if not isinstance(said, str) or not said.strip():
            raise HTTPException(
                status_code=422, detail='send {"said": "<the message that was just answered>"}'
            )
        by = token.subject if token is not None else "operator"

        def none(why: str) -> dict[str, Any]:
            return {"steps": [], "why": why}

        def read() -> tuple[Any, bool, str | None, Any]:
            store = store_factory()
            try:
                box = _scoped_box(store, token, box_id)
                if token is not None and admits(
                    token, box_id=box.id, box_name=box.name, org=box.org, client=box.client
                ):
                    raise HTTPException(status_code=404, detail=f"no box {box_id!r}")
                return (
                    box,
                    store.suggests_next_steps(box.id),
                    _model_of(store, box.id),
                    store.meta_for_box(box.id),
                )
            finally:
                store.close()

        box, on, model, meta = await asyncio.to_thread(read)
        if not on:
            return none("off")
        if box.status == "paused" or is_terminal("box", box.status):
            return none("paused")
        url = gateway_url()
        if url is None or key is None or model is None:
            return none("no_gateway")

        # The door records a turn off the conversation, so its end lands after
        # the page saw the answer. Wait for the turn that was asked about.
        deadline = time.monotonic() + next_steps.WAIT_S
        while True:
            turns = await asyncio.to_thread(_turns_by, box.id, by)
            latest = turns[0] if turns else None
            heard = latest is not None and next_steps.same_message(said, latest.prompt)
            if heard and latest.status != "running":
                break
            if time.monotonic() >= deadline:
                return none("no_turn")
            await asyncio.sleep(0.25)
        if latest.status != "done" or not (latest.output or "").strip():
            return none("no_answer")
        if latest.id in next_steps_made:
            return {"steps": next_steps_made[latest.id]}

        exchanges = [
            next_steps.Turn(said=run.prompt, answered=run.output)
            for run in reversed(turns)
            if run.status == "done" and (run.output or "").strip()
        ]
        name = (meta.display_name if meta is not None else None) or box.name.split("--")[0]
        sent = next_steps.payload(
            model, name, meta.description if meta is not None else None, exchanges
        )
        try:
            bearer = gateway_token(
                box.id,
                org=box.org,
                client=box.client,
                ttl_s=next_steps.TOKEN_TTL_S,
                key=key,
            )
        except AuthError:
            return none("no_gateway")
        if "client" not in next_steps_state:
            next_steps_state["client"] = httpx.AsyncClient(
                transport=next_steps_transport, timeout=next_steps.TIMEOUT_S, trust_env=False
            )
        try:
            reply = await next_steps_state["client"].post(
                f"{url}/chat/completions",
                headers={"authorization": f"Bearer {bearer}"},
                json=sent,
            )
        except httpx.HTTPError as exc:
            _log.warning("no next steps for %s: the gateway was not reached (%s)", box.name, exc)
            return none("unreachable")
        if reply.status_code == 402:
            # Over a budget, or the check could not be made: the gateway said no.
            return none("budget")
        if reply.status_code != 200:
            _log.warning("no next steps for %s: the gateway said %s", box.name, reply.status_code)
            return none("refused")
        try:
            steps = next_steps.parse(next_steps.reply_text(reply.json()), asked=latest.prompt)
        except ValueError:
            return none("unreadable")
        if len(next_steps_made) >= 2_000:
            next_steps_made.clear()
        next_steps_made[latest.id] = steps
        return {"steps": steps} if steps else none("nothing")

    @app.delete("/api/boxes/{box_id}")
    def destroy_box(box_id: str, token: Token | None = needs_destroy) -> Any:
        """Destroy a box and everything it remembers. Idempotent.

        Goes through `teardown_box`, which cancels the backend's machine and
        fails any live tasks — writing `torn_down` straight into the store from
        here would close the row while the machine kept running and billing,
        the bug M0's review caught and M1 encoded a refusal for.
        """
        from flotta.provision import ProvisionError, teardown_box

        store = store_factory()
        try:
            box = _scoped_box(store, token, box_id)
            try:
                return {"result": teardown_box(box.id, store=store, reason="control-plane")}
            except (ProvisionError, UnknownEntityError) as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            store.close()

    # -- the fleet API as MCP tools (FLOTTA-250) --------------------------------
    #
    # What an assistant acting for a signed-in person may ask of an agency's
    # account (`control/fleet_mcp.py`). Each tool is one of the routes above,
    # called in-process with the caller's own `Authorization`, so it can do
    # what that person's click could and nothing else. Nothing here reads the
    # store: the routes do. A `GET` is a 405, which is how an MCP server says
    # it opens no stream.

    @app.post("/mcp")
    async def fleet_mcp(
        request: Request,
        token: Token | None = needs_read,
        authorization: str | None = Header(default=None),
        origin: str | None = Header(default=None),
    ) -> Any:
        """One JSON-RPC message in, one JSON object out: the fleet API's tools.

        A browser has no business here, so a request that names an origin other
        than the web app's is refused, as the MCP transport requires against
        DNS rebinding. The web app's own server sends none.

        For whoever may read the fleet. Every tool is a route called as the
        caller, which would refuse what they may not see; but a credential made
        for one job (an agent's API key, billing's `org:govern`) reaches no
        route but its own, and this is not one of them.
        """
        import httpx
        from fastapi.responses import JSONResponse, Response

        from flotta.control import fleet_mcp as tools

        if origin is not None and origin.rstrip("/") != (link_base or "").rstrip("/"):
            return JSONResponse(
                tools.rpc_error(None, -32600, "not from an origin this server knows"),
                status_code=403,
            )
        try:
            message = await request.json()
        except ValueError:
            return JSONResponse(tools.rpc_error(None, -32700, "not JSON"), status_code=400)

        async def call_route(
            method: str, path: str, query: dict[str, str], body: dict[str, Any] | None
        ) -> tuple[int, Any]:
            # As the caller, and only as the caller: the one header that says who they are.
            headers = {"authorization": authorization} if authorization else {}
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://control") as inner:
                answer = await inner.request(method, path, params=query, headers=headers, json=body)
            try:
                return answer.status_code, answer.json()
            except ValueError:
                return answer.status_code, None

        # Whose account a tool reads is the caller's own agency, from their
        # credential and never from an argument: no tool takes an org.
        org = (token.org if token is not None else None) or DEFAULT_ORG
        status, body = await tools.handle(message, call_route=call_route, org=org)
        if body is None:
            return Response(status_code=status)
        return JSONResponse(body, status_code=status)

    return app


def _task_dict(task: Any) -> dict[str, Any]:
    from dataclasses import asdict

    return asdict(task)


def _event_dict(event: Any) -> dict[str, Any]:
    from dataclasses import asdict

    return asdict(event)


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:  # pragma: no cover - entrypoint
    """Run the control plane. Refuses an unauthenticated public bind."""
    import uvicorn

    from flotta.server_logs import log_config

    check_bind(host)
    described = (
        db.describe_url(os.environ.get(db.DATABASE_URL_ENV, ""))
        if os.environ.get(db.DATABASE_URL_ENV)
        else "a local SQLite file"
    )
    _log.info("control plane on %s:%s, fleet state in %s", host, port, described)
    # proxy_headers off: `caller_address` is the one reader of X-Forwarded-For.
    from flotta.provision import warm_release_cache

    uvicorn.run(
        create_app(warm_release_cache=warm_release_cache),
        host=host,
        port=port,
        proxy_headers=False,
        log_config=log_config(),
    )
