"""`flotta` — see and control the fleet from the terminal (M4).

Commands over the store and the provisioning functions:

    flotta create <name>         create a box — a persistent agent
    flotta chat <box>            talk to the agent on a box
    flotta ps                    boxes in the fleet (--tasks for the work)
    flotta logs <box>            the box's timeline, across both tiers
    flotta stop <box>            stop a box — disk retained, no CPU
    flotta start <box>           wake a stopped box
    flotta kill <box>            destroy it (idempotent)
    flotta serve                 the control plane: fleet API + reconcile loop
    flotta run <box> "<prompt>"  give an agent a piece of work (--wait for its reply)
    flotta runs <box>            an agent's runs, or a client's (--client)
    flotta trigger add <box>     run an agent on a schedule (--cron, --tz, --prompt, --name)
    flotta reconcile             resolve tasks stranded past their deadline

**What `ps` lists changed with the pivot.** v0.1 listed workers, which were
task runs wearing a machine's clothes. The fleet is now the *boxes*, so that is
the default view; `--tasks` lists the work instead.

**`create` replaced `spawn`.** `spawn` meant "make a disposable container, run
one task, tear it down" and routed to Modal; the whole pivot is that a box
outlives its work. **`run` replaced `watch`** (M14.2): the work an agent does
is a run, delivered by the control plane, so `run --wait` asks for one and
waits on the fleet API. `reconcile` still closes stranded tasks and runs.

Every command takes ``--json`` for scripting; the default is a plain aligned
table. Tables are hand-rolled rather than pulled from a rendering library —
the output is small, and a pure `str`-in/`str`-out formatting layer is trivial
to unit-test, which is where this module's tests live.

**Store resolution**, in order: ``--store`` → ``$FLOTTA_STORE`` → ``fleet.db``
in the working directory. The dashboard (M5) reads the same ``FLOTTA_STORE``
variable, so pointing both at one file is the default experience.

Note that `ps` and `logs` are pure store reads — they need no credentials at
all. Everything else reaches a substrate: `create`/`stop`/`start`/`kill` drive
the box's backend (M1). A box on a
substrate that cannot do what was asked refuses rather than pretending — a
Modal box cannot be stopped and resumed, and `flotta stop` says so with exit 2.

`reconcile` is deliberately its own command rather than something `ps` does
automatically, which is what the plan first suggested. Auto-reconciling would
turn the cheapest read in the CLI into a command that writes to the store and
requires Modal credentials — losing a property worth keeping.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from .auth import DEFAULT_CLIENT, DEFAULT_ORG
from .migrations import MigrationError
from .store import (
    Box,
    CustomImagesOffError,
    DuplicateBoxError,
    Event,
    FleetStore,
    FoundingClosedError,
    InvalidBoxMetaError,
    InvalidBoxNameError,
    InvalidImageError,
    InvalidTenantError,
    LegacyStoreError,
    LimitReachedError,
    OrgNotActiveError,
    Task,
    UnknownEntityError,
    is_terminal,
)

DEFAULT_STORE = "fleet.db"
STORE_ENV_VAR = "FLOTTA_STORE"
DEFAULT_DOTENV = ".env"

app = typer.Typer(
    name="flotta",
    help="Fleet runtime for self-improving agents — see and control your boxes.",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def _load_local_config() -> None:
    """Load `.env` before any command runs.

    Every `just` recipe saw `.env` because the justfile sets `dotenv-load`; a
    bare `flotta` command saw none of it. That gap was not merely inconvenient
    — `flotta token mint` reported "no signing key ... Generate one with
    `flotta token key`" while the key sat in `.env`, and following that advice
    mints a **new** key, which invalidates every token already deployed. The
    error led toward breaking a working deployment.

    In a `callback` rather than at import: the test suite imports this module
    to exercise the formatting layer, and loading a developer's `.env` at
    import time would undo the hermeticity `conftest` exists to guarantee.
    Commands are not run under test; importing is.

    An already-set variable always wins — see `dotenv.load_dotenv`.
    """
    from flotta.dotenv import load_dotenv

    load_dotenv()


# -- formatting layer (pure — this is what the tests exercise) ---------------


def truncate(text: str | None, width: int) -> str:
    """Clip `text` to `width`, marking loss with a single ellipsis character."""
    if not text:
        return "-"
    text = " ".join(text.split())  # collapse newlines so rows stay one line tall
    if len(text) <= width:
        return text
    if width <= 1:
        return "…"
    return text[: width - 1] + "…"


def parse_ts(value: str | None) -> datetime | None:
    """Parse a store timestamp, tolerating anything unexpected."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def fmt_duration(seconds: float | None) -> str:
    """Render a span the way a human reads it: 0.8s, 12s, 3m04s, 1h02m."""
    if seconds is None or seconds < 0:
        return "-"
    if seconds < 10:
        return f"{seconds:.1f}s"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def fmt_age(ts: str | None, *, now: datetime | None = None) -> str:
    """Render how long ago `ts` was, e.g. `12s ago`."""
    parsed = parse_ts(ts)
    if parsed is None:
        return "-"
    now = now or datetime.now(UTC)
    return f"{fmt_duration((now - parsed).total_seconds())} ago"


def task_duration(task: Task, *, now: datetime | None = None) -> float | None:
    """How long a task has been *running*: to `finished_at`, or to now if live.

    None while `pending`, because nothing has run yet. Rendering the wait as a
    duration would say a task on a sleeping box had been working for a week.
    """
    start = parse_ts(task.started_at)
    if start is None:
        return None
    end = parse_ts(task.finished_at) or now or datetime.now(UTC)
    return max(0.0, (end - start).total_seconds())


def box_age(box: Box, *, now: datetime | None = None) -> float | None:
    """How long a box has existed: to `destroyed_at`, or to now if still alive.

    Age, not duration. A box that has been stopped for a month is a month old
    and has run for none of it — conflating the two is the task-shaped thinking
    the pivot is getting rid of.
    """
    start = parse_ts(box.created_at)
    if start is None:
        return None
    end = parse_ts(box.destroyed_at) or now or datetime.now(UTC)
    return max(0.0, (end - start).total_seconds())


def render_table(headers: list[str], rows: list[list[str]]) -> str:
    """Left-aligned, space-padded columns sized to their widest cell."""
    if not rows:
        return "(none)"
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = ["  ".join(h.upper().ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def box_row(
    box: Box,
    latest: Task | None = None,
    *,
    label: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    return [
        box.id,
        box.name,
        truncate(label, 28),
        box.status,
        truncate(latest.prompt if latest else None, 40),
        fmt_age(box.created_at, now=now),
    ]


def render_boxes(
    boxes: list[Box],
    latest: dict[str, Task] | None = None,
    *,
    labels: dict[str, str | None] | None = None,
    now: datetime | None = None,
) -> str:
    """`name` is the address and stays in its column; `label` is what a person
    calls the agent (FLOTTA-40), blank until one is set."""
    latest = latest or {}
    labels = labels or {}
    headers = ["id", "name", "label", "status", "latest task", "created"]
    return render_table(
        headers,
        [box_row(b, latest.get(b.id), label=labels.get(b.id), now=now) for b in boxes],
    )


def task_row(task: Task, *, now: datetime | None = None) -> list[str]:
    return [
        task.id,
        task.box_id,
        task.status,
        truncate(task.prompt, 40),
        fmt_duration(task_duration(task, now=now)),
        # `created`, not `started`: a pending task has no start, and the column
        # that is always populated is the one worth showing.
        fmt_age(task.created_at, now=now),
    ]


def render_tasks(tasks: list[Task], *, now: datetime | None = None) -> str:
    headers = ["id", "box", "status", "task", "duration", "created"]
    return render_table(headers, [task_row(t, now=now) for t in tasks])


def event_row(event: Event) -> list[str]:
    return [
        parse_ts(event.ts).strftime("%H:%M:%S") if parse_ts(event.ts) else "-",
        event.entity_kind,
        event.type,
        truncate(json.dumps(event.payload) if event.payload else "", 60),
    ]


def render_events(events: list[Event]) -> str:
    return render_table(["time", "tier", "event", "detail"], [event_row(e) for e in events])


def box_dict(box: Box) -> dict[str, Any]:
    return asdict(box)


def task_dict(task: Task) -> dict[str, Any]:
    return asdict(task)


def event_dict(event: Event) -> dict[str, Any]:
    return asdict(event)


# -- plumbing ---------------------------------------------------------------


def resolve_store_path(explicit: str | None = None) -> Path:
    """--store → $FLOTTA_STORE → ./fleet.db.

    `--store` is the CLI's own layer; the rest of the chain is the store's, and
    is deliberately not re-implemented here.
    """
    return Path(explicit or os.environ.get(STORE_ENV_VAR) or DEFAULT_STORE)


def _provision():
    """Import the provisioning module.

    Still a function rather than a module-level import: `provision` reaches the
    substrate, and keeping it lazy is what makes `ps` and `logs` — pure store
    reads — fast and credential-free offline.

    It used to pin a Modal workspace first, because `modal` read its config at
    import time and pinning afterwards was silently ignored. That went with the
    shard tier.
    """
    from . import provision

    return provision


def emit(payload: Any, table: str, *, as_json: bool) -> None:
    typer.echo(json.dumps(payload, indent=2, default=str) if as_json else table)


def store_target(explicit: str | None = None) -> str:
    """What the CLI will open: a `postgres://` URL, or a SQLite path.

    `$FLOTTA_DATABASE_URL` wins when set — the same variable §8.3's Railway
    template wires by reference — otherwise the historical `--store` /
    `$FLOTTA_STORE` / `./fleet.db` chain applies. One value, so there is no way
    to configure two contradictory stores.
    """
    from flotta import db

    url = db.resolve_url(explicit)
    if db.is_postgres_url(url):
        return url  # type: ignore[return-value]
    return str(resolve_store_path(explicit))


def describe_store(target: str) -> str:
    """How the store is named in errors and footers.

    A Postgres URL carries a password, so it is never echoed — the host and
    database are enough to tell two deployments apart, which is the only
    reason the store is named at all.
    """
    from flotta import db

    if not db.is_postgres_url(target):
        return str(Path(target).resolve())
    return db.describe_url(target)


def _open_store(store: str | None, *, must_exist: bool = True) -> FleetStore:
    """Open the fleet-state store.

    Reads must not conjure an empty store at a mistyped path and then cheerfully
    report "(none)" — that reads as "no boxes" when it means "wrong file". Only
    `spawn`, which legitimately starts a fleet from nothing, passes
    ``must_exist=False``.
    """
    from flotta import db as _db

    target = store_target(store)
    if _db.is_postgres_url(target):
        # A server has no "does the file exist" question — it either connects
        # or it does not, and a connection failure says so far better than a
        # guess about whether someone has spawned yet.
        try:
            return FleetStore(target)
        except (_db.DatabaseError, MigrationError) as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc

    path = resolve_store_path(store)
    if must_exist and not path.exists():
        # Absolute, always. A relative "fleet.db" does not tell you *which*
        # directory was searched, and since `create` makes the store in the
        # working directory, stores genuinely do end up scattered — a stranger
        # can create in one directory and be told "no store" in another.
        typer.secho(f"no fleet-state store at {path.resolve()}", fg=typer.colors.RED, err=True)
        typer.secho(
            "Create a box first (flotta create <name>), or point at an existing "
            "store with --store / $FLOTTA_STORE.",
            err=True,
        )
        raise typer.Exit(code=2)
    try:
        return FleetStore(str(path))
    except LegacyStoreError as exc:
        # A pre-M0 store. Same class of confusion as a missing one — say which
        # file and what to do, rather than raising from the SQLite layer.
        typer.secho(str(exc), fg=typer.colors.YELLOW, err=True)
        raise typer.Exit(code=2) from exc
    except MigrationError as exc:
        # Two changes took one migration number. Say so plainly; a traceback
        # from inside the store reads as corruption.
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc


def _require_box(store: FleetStore, box_id: str) -> Box:
    box = store.get_box(box_id) or store.get_box_by_name(box_id)
    if box is None:
        typer.secho(f"no box with id or name {box_id!r}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    return box


# -- reaching a deployed fleet ----------------------------------------------
#
# `repo` and `token box` were written store-first, and a store-first command
# does not work against a fleet that is deployed: the rows live in the control
# plane's Postgres, and the alternative is putting the production database URL
# on a laptop.
#
# `chat` already solved this — it goes through the door and needs no store at
# all. These need the *fleet API* rather than the door, but the principle is
# the same: the operator has a URL and a key, not a copy of the fleet.

CONTROL_URL_ENV = "FLOTTA_CONTROL_URL"
CONTROL_TOKEN_ENV = "FLOTTA_CONTROL_TOKEN"


class ControlPlaneError(Exception):
    """The control plane refused, or could not be reached.

    `status` is the HTTP status of a refusal, and None when nothing answered.
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def control_url(env: dict[str, str] | None = None) -> str | None:
    """Where the fleet API lives, if this machine knows."""
    env = os.environ if env is None else env
    return (env.get(CONTROL_URL_ENV) or "").strip() or None


def control_token(*scopes: str, env: dict[str, str] | None = None, org: str | None = None) -> str:
    """A token for the fleet API — supplied, or minted from the signing key.

    Minting rather than requiring a pasted `$FLOTTA_CONTROL_TOKEN` is the same
    choice `just door-secrets` makes: a token minted from the key that has to
    verify it cannot drift from it, and a mismatch surfaces as `bad signature`,
    which reads like a broken token rather than two different keys.

    It also means `just box-identity` works with the `.env` an operator already
    has. Requiring one more secret to do a thing the signing key can already
    authorise is a step that exists only to be forgotten.

    `org` mints it in that org rather than the default (FLOTTA-16): the fleet
    API keeps the operator's token to the default org's agents, so acting on
    an agency's agent takes a token of that agency, which the signing key can
    already mint (`flotta token mint --org`). A supplied token is used as it
    is, whatever `org` says: it already decides where it acts.
    """
    env = os.environ if env is None else env
    supplied = (env.get(CONTROL_TOKEN_ENV) or "").strip()
    if supplied:
        return supplied

    from flotta.auth import AuthError, mint

    try:
        # Minutes, not days. This is minted per invocation for one request; a
        # long life would only widen the window if it leaked from a shell.
        return mint(
            subject="cli",
            scopes=set(scopes),
            ttl_s=300,
            env=env,
            org=None if org in (None, DEFAULT_ORG) else org,
        )
    except AuthError as exc:
        raise ControlPlaneError(
            f"cannot authenticate to {control_url(env)}: {exc}\n"
            f"Set ${CONTROL_TOKEN_ENV}, or $FLOTTA_SIGNING_KEY to mint one."
        ) from exc


def control_request(
    method: str,
    path: str,
    *,
    scopes: tuple[str, ...],
    body: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 30.0,
    org: str | None = None,
) -> Any:
    """One call to the fleet API. Returns the decoded body.

    `org`: the org a minted token acts in (`control_token`); `_in_box_org`
    finds an agent's.

    stdlib rather than httpx: the CLI is installed with `uv tool install .` and
    httpx is not a runtime dependency of it. Reaching for one here would make
    `flotta repo list` fail to import on a machine where `flotta chat` works.
    """
    import urllib.error
    import urllib.request

    base = control_url(env)
    if base is None:
        raise ControlPlaneError(f"${CONTROL_URL_ENV} is not set")

    url = f"{base.rstrip('/')}{path}"
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {control_token(*scopes, env=env, org=org)}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = ""
        with contextlib.suppress(Exception):
            detail = json.loads(exc.read().decode()).get("detail", "")
        raise ControlPlaneError(
            f"{method} {path} -> {exc.code}: {detail or exc.reason}", status=exc.code
        ) from exc
    except urllib.error.URLError as exc:
        raise ControlPlaneError(f"cannot reach the control plane at {base}: {exc.reason}") from exc


def _minting(env: dict[str, str] | None = None) -> bool:
    """Whether this CLI mints its own token, rather than using a supplied one."""
    env = os.environ if env is None else env
    return not (env.get(CONTROL_TOKEN_ENV) or "").strip()


def _in_box_org(ref: str, call: Callable[[str | None], Any]) -> tuple[Any, str | None]:
    """`call(org)`, its token minted in the org of the agent `ref` names; and that org.

    The fleet API keeps the operator's own token to the default org's agents,
    so before FLOTTA-16 `flotta run dev--acme--studio` and `flotta run <its
    id>` both answered 404 from the operator's CLI. The signing key it mints
    with can mint in any org (`flotta token mint --org`), so it does, for the
    agent's: an address says its org (`flotta.address`), and an id or a bare
    name that 404s is asked of `/api/boxes/{ref}/address` — which box, whose,
    and nothing more — and the call made once more in that org. A default-org
    agent, the operator's own, costs no extra round trip.

    A supplied `$FLOTTA_CONTROL_TOKEN` is used as it is: it decides where it
    acts, and a 404 from it is the answer.
    """
    from flotta import address

    org = None
    if _minting() and address.SEPARATOR in ref:
        # A bare word parses too, as the default org's, but it may be an id
        # of any org's agent; only a whole address answers without asking.
        with contextlib.suppress(ValueError):
            org = address.parse(ref)[2]
    try:
        return call(org), org
    except ControlPlaneError as exc:
        if exc.status != 404 or org is not None or not _minting():
            raise
        found = _lookup_org(ref)
        if found in (None, DEFAULT_ORG):
            raise
        return call(found), found


def _in_any_org(
    call: Callable[[str | None], Any],
    *,
    find: tuple[str, str],
    org: str | None = None,
) -> Any:
    """`call(org)` for what an id names without saying whose: a trigger, a key (FLOTTA-17).

    `_in_box_org` reads the org off an agent; a trigger's or a key's id says
    nothing of it, so the operator's CLI answered 404 for every one outside the
    default org. With `org` given, the token is minted there. Otherwise `call`
    is made in the default org, the operator's own, and on its 404, while this
    CLI mints, `find` (a read of the same id, and the scope it needs) is asked
    of each other org that can hold agents until one has it; `call` is then
    made there, once. The act itself never goes to an org that lacks the id.

    An id no org has gets the default org's 404, as it did before. A failure
    other than a 404, the org list's included, ends the search as itself. A
    supplied `$FLOTTA_CONTROL_TOKEN` is used as it is, and `--org` cannot move
    it, which a 404 then says.
    """
    if not _minting():
        try:
            return call(org)
        except ControlPlaneError as exc:
            if exc.status == 404 and org is not None:
                # Whose the token is cannot be read without the key, so this
                # says what --org does not do rather than guess.
                typer.secho(
                    "($FLOTTA_CONTROL_TOKEN decides the org, not --org: if it is not "
                    f"{org}'s, ask with a token for {org}, or with $FLOTTA_SIGNING_KEY instead)",
                    fg=typer.colors.BRIGHT_BLACK,
                    err=True,
                )
            raise
    if org is not None:
        try:
            return call(org)
        except ControlPlaneError as exc:
            if exc.status == 404:
                typer.secho(
                    f"(not in {org}; without --org every org is looked in)",
                    fg=typer.colors.BRIGHT_BLACK,
                    err=True,
                )
            raise
    try:
        return call(None)
    except ControlPlaneError as exc:
        if exc.status != 404:
            raise
        first = exc
    path, scope = find
    for other in _other_orgs(strict=True):
        try:
            control_request("GET", path, scopes=(scope,), org=other)
        except ControlPlaneError as exc:
            if exc.status == 404:
                continue
            raise
        return call(other)
    raise first


def _lookup_org(ref: str) -> str | None:
    """The org of the agent `ref` names, from the fleet API, or None if it does not say.

    Asked with the door's scope, `fleet:route`, which alone finds any org's
    agent by name or id; the signing key in hand mints it, as `just local`
    does for its door.
    """
    from flotta.auth import SCOPE_FLEET_ROUTE

    try:
        found = control_request(
            "GET", f"/api/boxes/{_quoted(ref)}/address", scopes=(SCOPE_FLEET_ROUTE,)
        )
    except ControlPlaneError:
        return None
    box = (found or {}).get("box") if isinstance(found, dict) else None
    return (box or {}).get("org") or None


def _remote_box(box_id: str) -> dict[str, Any]:
    """A box's row from the fleet API. `{id, name, org, ...}`, found in its own org."""
    from flotta.auth import SCOPE_FLEET_READ

    box, _org = _in_box_org(
        box_id,
        lambda org: control_request(
            "GET", f"/api/boxes/{_quoted(box_id)}", scopes=(SCOPE_FLEET_READ,), org=org
        ),
    )
    # The endpoint answers with the box itself or wraps it; accept both rather
    # than coupling the CLI to a response shape it does not own.
    if isinstance(box, dict) and "box" in box:
        box = box["box"]
    if not isinstance(box, dict) or not box.get("id"):
        raise ControlPlaneError(f"the control plane returned no box for {box_id!r}")
    return box


def _operated_ref(box_id: str) -> str:
    """A box name or id as a path segment, for a route that finds the box itself.

    The routes the operator may use on any org's agent (`_operated_box` in the
    control plane: moving it onto the gateway, upgrading it, its author, its
    timeline, its repository grants) resolve a name or an id on their own.
    Asking `_remote_box` first asks `GET /api/boxes/{ref}`, which keeps to the
    token's org, so the operator met a 404 for every agency's agent before the
    act was even sent (FLOTTA-162).
    Anyone else meets the same 404 from the route itself.
    """
    from urllib.parse import quote

    return quote(box_id, safe="")


def _newest_event_id(box_id: str) -> int | None:
    """The id of the box's newest event: 0 for an empty timeline, None if unreadable.

    The two must not be the same answer. An outcome is "this attempt's" only
    when it is newer than the real newest id from before the attempt; a read
    that failed and came back as 0 would make every past `reimaged` or
    `upgrade_failed` look newer, and a box whose last upgrade landed would
    report this one as landed too (FLOTTA-176 review).
    """
    from flotta.auth import SCOPE_FLEET_READ

    try:
        body = control_request("GET", f"/api/boxes/{box_id}/events", scopes=(SCOPE_FLEET_READ,))
    except Exception:  # noqa: BLE001 - the caller decides what no marker means
        return None
    events = (body or {}).get("events") or []
    return max((int(e.get("id") or 0) for e in events), default=0)


#: The events `upgrade_box` writes when an upgrade ends, one way or the other.
UPGRADE_OUTCOMES = ("reimaged", "upgrade_failed")
#: How often `flotta upgrade` asks the timeline how a background upgrade went.
UPGRADE_POLL_S = 3.0


def _upgrade_outcome(box_id: str, since: int) -> dict[str, Any] | None:
    """The `reimaged` or `upgrade_failed` event newer than `since`, if any.

    Both are written by `upgrade_box` only once the substrate call returns, so
    an event newer than the marker is this attempt's answer — and the only one
    there is when the control plane re-images on a thread and replies `202`
    before it knows.
    """
    from flotta.auth import SCOPE_FLEET_READ

    try:
        body = control_request("GET", f"/api/boxes/{box_id}/events", scopes=(SCOPE_FLEET_READ,))
    except Exception:  # noqa: BLE001 - an unreadable timeline is "no answer yet"
        return None
    for event in reversed((body or {}).get("events") or []):
        if event.get("type") in UPGRADE_OUTCOMES and int(event.get("id") or 0) > since:
            return event
    return None


def _upgrade_landed(box_id: str, since: int) -> dict[str, Any] | None:
    """The `reimaged` event this attempt produced, if the work happened anyway.

    A request that dies in transit says nothing about whether the work
    completed. `POST /api/boxes` proved that the expensive way: a proxy
    answered `502 Application failed to respond` at 60s while the provision
    carried on, so the caller was told it had failed and a machine appeared.

    The event log settles it. `upgrade_box` writes `reimaged` only after the
    substrate call returns, so an event newer than the marker means the upgrade
    landed and the connection is what broke.
    """
    event = _upgrade_outcome(box_id, since)
    if event is None or event.get("type") != "reimaged":
        return None
    return event.get("payload") or {}


def _machine_image(box_id: str) -> tuple[str | None, str | None]:
    """What the box's machine runs and what the fleet builds, as the substrate says.

    Best-effort: `(None, None)` whenever either cannot be read. Asked before an
    upgrade because the control plane re-images on a thread, and that thread
    finds "already on this image" without writing anything — so a caller
    waiting on the timeline for an agent that is already current would wait
    for an event that never comes.
    """
    from flotta.auth import SCOPE_FLEET_READ

    try:
        body = control_request("GET", f"/api/boxes/{box_id}/machine", scopes=(SCOPE_FLEET_READ,))
    except Exception:  # noqa: BLE001 - the upgrade itself still decides
        return None, None
    body = body or {}
    machine = body.get("machine") or {}
    image = machine.get("image") if isinstance(machine, dict) else None
    fleet = body.get("fleet_image")
    return (
        image if isinstance(image, str) and image else None,
        fleet if isinstance(fleet, str) and fleet else None,
    )


def _await_upgrade(box_id: str, since: int, timeout_s: float) -> dict[str, Any] | None:
    """Poll the timeline until this upgrade's outcome is written, or `None` at the deadline."""
    deadline = time.monotonic() + timeout_s
    while True:
        event = _upgrade_outcome(box_id, since)
        if event is not None:
            return event
        if time.monotonic() >= deadline:
            return None
        time.sleep(UPGRADE_POLL_S)


def _fail(exc: Exception, code: int = 1):
    typer.secho(str(exc), fg=typer.colors.RED, err=True)
    return typer.Exit(code=code)


StoreOpt = typer.Option(None, "--store", help="Path to the fleet-state store [$FLOTTA_STORE]")
JsonOpt = typer.Option(False, "--json", help="Emit JSON instead of a table")
# FLOTTA-40: who an agent is. `--display-name` is what people call it; the
# positional name stays the address and never changes.
DisplayNameOpt = typer.Option(
    None, "--display-name", help="What people call it; the name stays the address"
)
DescriptionOpt = typer.Option(None, "--description", help="What it is for")
InstructionsOpt = typer.Option(
    None, "--instructions", help="Standing instructions — seeded into the agent's SOUL.md"
)
InstructionsFileOpt = typer.Option(
    None, "--instructions-file", help="Read the standing instructions from a file"
)
# Module-level for the same reason as the two above: a `typer.Option(...)` call
# sitting in an argument default is evaluated at import, which the linter flags
# and which this file already avoids by naming them here.
TunnelOpt = typer.Option(
    False,
    "--tunnel",
    help="Bypass the front door and reach the box over Fly's private network "
    "(needs flyctl and org membership; for debugging a broken door)",
)
ScopeOpt = typer.Option(
    None,
    "--scope",
    "-s",
    help="Repeatable. fleet:read | fleet:write | box:destroy | ... | "
    "org:govern (the hosted product's billing: held alone) | "
    "report:send (the hosted product's report schedule: held alone) | "
    "embed:ticket (the hosted product's embed host: held alone)",
)


# -- commands ---------------------------------------------------------------


@app.command()
def ps(
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
    status: str | None = typer.Option(None, "--status", help="Filter by status"),
    all_: bool = typer.Option(
        False, "--all", "-a", help="Include torn-down boxes / finished tasks"
    ),
    tasks: bool = typer.Option(False, "--tasks", help="List tasks instead of boxes"),
    limit: int = typer.Option(20, "--limit", "-n", help="Maximum rows"),
    org: str | None = typer.Option(
        None, "--org", help="An org's agents instead of the default org's"
    ),
    client: str | None = typer.Option(
        None, "--client", help="Only this client's agents (in --org, else the default org)"
    ),
) -> None:
    """List the fleet: boxes by default, tasks with --tasks."""
    org = (org or "").strip() or None
    client = (client or "").strip() or None
    if tasks and (org or client):
        raise _fail(Exception("--org and --client list agents, not --tasks"), code=2)
    # Through the fleet API when there is one, like `repo`: a laptop that only
    # talks to a deployed control plane has no fleet.db, and `ps` said so as
    # "no fleet-state store" on the first command anyone ran. `--store` still
    # wins, so a local store stays reachable on purpose. Tasks have no list
    # endpoint yet, so `--tasks` stays local.
    if control_url() and store is None and not tasks:
        _ps_remote(as_json=as_json, status=status, all_=all_, limit=limit, org=org, client=client)
        return
    with _open_store(store) as fleet:
        try:
            if tasks:
                rows = fleet.list_tasks(status=status)
            elif org or client:
                rows = fleet.list_boxes_in(org or DEFAULT_ORG, client)
                if status is not None:
                    from flotta.store import _check_status

                    _check_status("box", status)
                    rows = [r for r in rows if r.status == status]
            else:
                rows = fleet.list_boxes(status)
        except Exception as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc

        kind = "task" if tasks else "box"
        # Default view is "what is live" — finished work piles up fast and is
        # rarely what you opened `ps` to see. --all restores the full list.
        # Note a *stopped* box survives this filter: it is not terminal, and
        # hiding your idle fleet would hide the point of the fleet.
        if status is None and not all_:
            rows = [r for r in rows if not is_terminal(kind, r.status)]
        rows = rows[:limit]

        if as_json:
            emit(
                [task_dict(r) for r in rows] if tasks else [box_dict(r) for r in rows],
                "",
                as_json=True,
            )
            return

        if tasks:
            typer.echo(render_tasks(rows))
        else:
            metas = fleet.meta_for_boxes([box.id for box in rows])
            labels = {bid: m.display_name for bid, m in metas.items()}
            latest: dict[str, Task] = {}
            for box in rows:
                box_tasks = fleet.list_tasks(box_id=box.id)
                if box_tasks:
                    latest[box.id] = box_tasks[0]
            typer.echo(render_boxes(rows, latest, labels=labels))

        if not rows:
            # Naming the file matters most when there is nothing to show: an
            # empty fleet and the wrong store look identical otherwise.
            typer.secho(
                f"(store: {describe_store(store_target(store))})", fg=typer.colors.BRIGHT_BLACK
            )


def _ps_remote(
    *,
    as_json: bool,
    status: str | None,
    all_: bool,
    limit: int,
    org: str | None = None,
    client: str | None = None,
) -> None:
    """The fleet API's list, which is one org's: the token's.

    A token this CLI mints is in `--org` (the default org without it), the
    way `_in_box_org` reaches one agent. A supplied token lists its own org,
    so the rows are filtered too, and an org it cannot see lists nothing
    rather than some other org's agents.
    """
    from flotta.auth import SCOPE_FLEET_READ

    show_all = all_ or status is not None
    try:
        body = control_request(
            "GET",
            "/api/boxes?all_=true" if show_all else "/api/boxes",
            scopes=(SCOPE_FLEET_READ,),
            org=org,
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    rows = body.get("boxes", []) if isinstance(body, dict) else []
    if org is not None:
        rows = [r for r in rows if (r.get("org") or DEFAULT_ORG) == org]
    if client is not None:
        rows = [r for r in rows if r.get("client") == client]
    if status is not None:
        rows = [r for r in rows if r.get("status") == status]
    rows = rows[:limit]

    if as_json:
        emit(rows, "", as_json=True)
        return
    typer.echo(
        render_table(
            ["id", "name", "label", "status", "latest task", "created"],
            [
                [
                    r.get("id") or "",
                    r.get("name") or "",
                    truncate(r.get("display_name"), 28),
                    r.get("status") or "",
                    truncate(r.get("latest_task"), 40),
                    fmt_age(r.get("created_at")),
                ]
                for r in rows
            ],
        )
    )
    if not rows:
        typer.secho(f"(fleet: {control_url()})", fg=typer.colors.BRIGHT_BLACK)
        if org is not None and not _minting():
            # The supplied token lists its own org, and this CLI cannot mint
            # another: an empty list here is not "that org has no agents".
            typer.secho(
                f"($FLOTTA_CONTROL_TOKEN lists its own org's agents; {org}'s need a token "
                "for that org, or $FLOTTA_SIGNING_KEY in place of the token)",
                fg=typer.colors.BRIGHT_BLACK,
            )
    if org is None and _minting():
        _other_orgs_hint()


#: The org statuses that can hold agents: `suspended` keeps them, stopped.
_LISTED = ("active", "suspended")


def _other_orgs(*, strict: bool = False) -> list[str]:
    """The orgs besides the default one that can hold agents, as the operator's
    `/api/orgs` lists them. A pending or declined sign-up has no agents, so it
    is left out.

    For a hint, an answer it cannot get or read is no orgs. With `strict`,
    for a search whose result is the answer, it is the failure it was: a 503
    must not read as "no such trigger".
    """
    from flotta.auth import SCOPE_FLEET_READ

    try:
        orgs = control_request("GET", "/api/orgs", scopes=(SCOPE_FLEET_READ,)).get("orgs", [])
        return [
            o["id"]
            for o in orgs
            if o.get("id") and o["id"] != DEFAULT_ORG and o.get("status", "active") in _LISTED
        ]
    except ControlPlaneError:
        if strict:
            raise
        return []
    except (AttributeError, KeyError, TypeError) as exc:
        if strict:
            raise ControlPlaneError(
                f"GET /api/orgs: an answer this CLI cannot read ({exc})"
            ) from exc
        return []


def _other_orgs_hint() -> None:
    """Say so when the default org's list is not the whole fleet (FLOTTA-18).

    A minted token sees the default org, and an agency's agents were simply
    absent from `flotta ps`, with nothing saying the list was partial. One
    more request, made only when this CLI holds the signing key; a reply it
    cannot read is no hint, never a failed `ps`, whose table already printed.
    """
    others = _other_orgs()
    if not others:
        return
    named = ", ".join(others[:5]) + (f" and {len(others) - 5} more" if len(others) > 5 else "")
    typer.secho(
        f"(the default org's agents; other orgs: {named}. `flotta ps --org <org>` lists one)",
        fg=typer.colors.BRIGHT_BLACK,
    )


async def _chat_via_door(
    chat_client: Any,
    box_name: str,
    message: str | None,
    *,
    timeout_s: float,
    quiet: bool,
) -> dict[str, Any]:
    """Talk to a box through the front door.

    Needs a hostname and a `box:chat` token. Not the fleet store, not Fly
    credentials, not the box's password — the door holds all three, which is
    what makes this runnable by someone who is not the operator.
    """
    base_url = chat_client.door_url(box_name)
    token = chat_client.flotta_token()

    if not quiet:
        # A cold box is 10-60s while Hermes imports itself. The door holds the
        # connection rather than failing, so without a word this reads as a hang.
        typer.secho(
            f"{base_url} — waking takes 10-60s if the agent is asleep",
            fg=typer.colors.BRIGHT_BLACK,
            err=True,
        )

    session = chat_client.new_session()
    try:
        await chat_client.login(session, base_url, token=token)
        ticket = await chat_client.ws_ticket(session, base_url, token=token)
        socket = await chat_client.open_agent_socket(session, base_url, ticket, token=token)
        try:
            await chat_client.await_ready(socket)
            result: dict[str, Any] = {
                "name": box_name,
                "url": base_url,
                "via": "door",
                "authenticated": True,
                "agent_socket": "open",
            }
            if message is None:
                return result

            created = await chat_client.create_session(socket)
            session_id = created.get("session_id") or ""
            if not session_id:
                raise chat_client.ChatError(
                    f"the box opened no session: {created or '(empty result)'}"
                )
            turn = await chat_client.send_turn(socket, session_id, message, timeout_s=timeout_s)
            return {
                **result,
                "session_id": turn.session_id,
                "model": (created.get("info") or {}).get("model"),
                "response": turn.response,
            }
        finally:
            await socket.close()
    finally:
        await session.close()


@app.command()
def chat(
    box_id: str = typer.Argument(..., help="Box id or name"),
    message: str | None = typer.Argument(None, help="What to say. Omit to just check the box."),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
    timeout_s: float = typer.Option(300.0, "--timeout-s", help="How long to wait for a reply"),
    tunnel: bool = TunnelOpt,
) -> None:
    """Open an authenticated connection to a box's agent.

    The inversion, as a command: this does **not** run an agent. It connects to
    the Hermes running on the box and opens its agent socket. All the thinking
    happens on the box, where the memory is.

    **Goes through the front door** at `https://<box>.$FLOTTA_DOMAIN`, which
    needs only a `box:chat` token — no `flyctl`, no WireGuard, no membership of
    the Fly org that hosts the box, and no copy of the box's password. That is
    the difference between a tool you can run and a tool anyone can run.

    `--tunnel` restores the old path, `flyctl proxy` over Fly's private
    network. Kept for the case the door itself is the thing that is broken:
    debugging a box whose DNS, certificate or door deployment is wrong is
    exactly when you do not want to depend on them.
    """
    import asyncio

    from . import client as chat_client

    if not tunnel:
        # **No store, no Fly credentials, no box password.** The door resolves
        # the name and wakes the machine, so the only things needed here are a
        # hostname and a scoped token. Requiring a local fleet database would
        # mean shipping a copy of the fleet to every user — which is exactly
        # the "you must be the operator" problem the door removes.
        try:
            result = asyncio.run(
                _chat_via_door(chat_client, box_id, message, timeout_s=timeout_s, quiet=as_json)
            )
        except chat_client.ChatError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        if message is None:
            emit(
                result,
                f"{result['name']}\n  {result['url']}\n  authenticated, agent socket open",
                as_json=as_json,
            )
            return
        emit(result, result["response"], as_json=as_json)
        return

    with _open_store(store) as fleet:
        box = _require_box(fleet, box_id)
        if not box.endpoint:
            typer.secho(
                f"box {box.id} has no endpoint — it was never launched",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1)

        # Waking is the *door's* job, and deliberately not done here. A box is
        # asleep most of the time and Fly's DNS resolves only running machines,
        # so something must start it — but if this command did, it would need
        # Fly credentials, which is precisely what the door exists to remove.
        #
        # The tunnel path still wakes, because it addresses the machine
        # directly and there is nothing else in the path to do it.
        was_asleep: bool | None = None
        if tunnel:
            provision = _provision()
            try:
                woken = provision.wake_box(box.id, store=fleet)
            except provision.ProvisionError as exc:
                typer.secho(str(exc), fg=typer.colors.RED, err=True)
                raise typer.Exit(code=1) from exc
            was_asleep = woken["was_asleep"]
            if was_asleep and not as_json:
                typer.secho(
                    f"woke {box.name} (it was asleep)", fg=typer.colors.BRIGHT_BLACK, err=True
                )
        elif not as_json:
            # The door wakes on demand, and a cold box takes 10-60s while
            # Hermes imports itself. Say so, or the wait reads as a hang.
            typer.secho(
                f"connecting to {box.name} — waking it takes 10-60s if it is asleep",
                fg=typer.colors.BRIGHT_BLACK,
                err=True,
            )

        async def _converse(base_url: str, token: str | None) -> dict:
            """Everything after "we can reach the box", door or tunnel alike."""
            if token is None:
                # Tunnel: nothing in the path can supply credentials, so the
                # caller must hold them.
                username, password = chat_client.credentials(box_id=box.id)
            else:
                username = password = None
            session = chat_client.new_session()
            try:
                await chat_client.login(session, base_url, username, password, token=token)
                ticket = await chat_client.ws_ticket(session, base_url, token=token)
                socket = await chat_client.open_agent_socket(session, base_url, ticket, token=token)
                try:
                    await chat_client.await_ready(socket)
                    result = {
                        "box_id": box.id,
                        "name": box.name,
                        "endpoint": box.endpoint,
                        "via": "tunnel" if token is None else "door",
                        "authenticated": True,
                        "agent_socket": "open",
                        "was_asleep": was_asleep,
                    }
                    if message is None:
                        # No message: prove the round trip and stop. Useful as
                        # a health check, and the behaviour before the turn
                        # protocol was decoded.
                        return result

                    created = await chat_client.create_session(socket)
                    session_id = created.get("session_id") or ""
                    if not session_id:
                        # Fail closed. Sending a turn with an empty session id
                        # is rejected by the gateway as a JSON-RPC error, which
                        # used to mean waiting out the whole turn deadline for
                        # a refusal that arrived immediately.
                        raise chat_client.ChatError(
                            f"the box opened no session: {created or '(empty result)'}"
                        )
                    turn = await chat_client.send_turn(
                        socket, session_id, message, timeout_s=timeout_s
                    )
                    return {
                        **result,
                        "session_id": turn.session_id,
                        "model": (created.get("info") or {}).get("model"),
                        "response": turn.response,
                    }
                finally:
                    await socket.close()
            finally:
                await session.close()

        async def run() -> dict:
            if tunnel:
                # The escape hatch: straight at the machine over Fly's private
                # network, bypassing the door entirely. For debugging a box
                # whose DNS, certificate or door deployment is the problem.
                with chat_client.tunnel(box.endpoint) as base_url:
                    chat_client.wait_until_ready(base_url)
                    return await _converse(base_url, None)

            # The door waits for Hermes itself before proxying, so there is no
            # `wait_until_ready` here — the client would be waiting twice, and
            # the second wait would be against a URL the door has already
            # proven answers.
            return await _converse(chat_client.door_url(box.name), chat_client.flotta_token())

        try:
            result = asyncio.run(run())
        except chat_client.ChatError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc

        if message is None:
            emit(
                result,
                f"{box.name} ({box.id})\n  {box.endpoint}\n  authenticated, agent socket open",
                as_json=as_json,
            )
            return
        emit(result, result["response"], as_json=as_json)


@app.command()
def logs(
    box_id: str = typer.Argument(..., help="Box id or name"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Show a box's timeline — its own events plus its tasks' and workspaces'.

    Through the fleet API when `$FLOTTA_CONTROL_URL` is set and `--store` is
    not (FLOTTA-16), as `ps` is: before, it read `./fleet.db` beside a fleet
    whose rows were somewhere else entirely.
    """
    if control_url() and store is None:
        _logs_remote(box_id, as_json=as_json)
        return
    with _open_store(store) as fleet:
        box = _require_box(fleet, box_id)
        events = fleet.get_box_timeline(box.id)
        box_tasks = fleet.list_tasks(box_id=box.id)
        if as_json:
            emit(
                {
                    "box": box_dict(box),
                    "tasks": [task_dict(t) for t in box_tasks],
                    "events": [event_dict(e) for e in events],
                },
                "",
                as_json=True,
            )
            return
        typer.echo(f"{box.id}  {box.name}  {box.status}")
        if box.endpoint:
            typer.echo(f"endpoint: {box.endpoint}")
        typer.echo("")
        typer.echo(render_events(events))


def _logs_remote(ref: str, *, as_json: bool) -> None:
    """`flotta logs` from `GET /api/boxes/{id}` and its `/events`, in the agent's org."""
    from flotta.auth import SCOPE_FLEET_READ

    try:
        found, org = _in_box_org(
            ref,
            lambda org: control_request(
                "GET", f"/api/boxes/{_quoted(ref)}", scopes=(SCOPE_FLEET_READ,), org=org
            ),
        )
        box = found.get("box") or {}
        timeline = control_request(
            "GET", f"/api/boxes/{_quoted(box['id'])}/events", scopes=(SCOPE_FLEET_READ,), org=org
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    events = timeline.get("events") or []
    if as_json:
        emit({"box": box, "tasks": found.get("tasks") or [], "events": events}, "", as_json=True)
        return
    typer.echo(f"{box['id']}  {box.get('name')}  {box.get('status')}")
    if box.get("endpoint"):
        typer.echo(f"endpoint: {box['endpoint']}")
    typer.echo("")
    typer.echo(render_events([Event(**e) for e in events]))


@app.command()
def create(
    name: str = typer.Argument(..., help="Name for the new agent, e.g. eng-a"),
    image: str | None = typer.Option(
        None, "--image", help="Boot from this image instead of the app's last release"
    ),
    volume_gb: int | None = typer.Option(
        None, "--volume-gb", help="Disk for this agent's memory. Default: the fleet's"
    ),
    display_name: str | None = DisplayNameOpt,
    description: str | None = DescriptionOpt,
    instructions: str | None = InstructionsOpt,
    instructions_file: Path | None = InstructionsFileOpt,
    region: str | None = typer.Option(
        None, "--region", help="Where to create it. Default: the fleet's"
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        help="Model id this agent runs, e.g. anthropic/claude-sonnet-4.5. Default: the fleet's",
    ),
    org: str = typer.Option(DEFAULT_ORG, "--org", help="Which org it belongs to"),
    client: str = typer.Option(
        DEFAULT_CLIENT, "--client", help="Which of the org's clients it belongs to"
    ),
    screen: bool = typer.Option(
        False,
        "--screen",
        help="Give it a screen: a desktop and browser a person can watch. Makes it 4096 MB",
    ),
    own_image: str | None = typer.Option(
        None,
        "--own-image",
        help="Run the agency's own public image, which speaks the box contract, instead of "
        "Hermes (M17). The org needs custom images turned on",
    ),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Create a box — a persistent agent with its own durable memory.

    The successor to v0.1's `spawn`, and a different verb on purpose. `spawn`
    meant "make a disposable container, run one task, tear it down"; the whole
    pivot is that a box outlives its work. You create an agent, then talk to it
    with `flotta chat`.

    The machine it lands on keeps `/data/hermes` on a volume, so what the agent
    learns survives a stop/start.

    **With `$FLOTTA_CONTROL_URL` set, the control plane creates it**
    (`POST /api/boxes`), as `ps`, `org create` and `client create` already go
    there; `--store` still means this store. Before FLOTTA-16 this wrote
    `./fleet.db` beside a deployed fleet, which knows none of its orgs.
    """
    from flotta.inference import InvalidModel

    if instructions_file is not None:
        if instructions is not None:
            raise typer.BadParameter("give --instructions or --instructions-file, not both")
        instructions = instructions_file.read_text(encoding="utf-8")

    if control_url() and store is None:
        _create_remote(
            name,
            image=image,
            org=org,
            client=client,
            as_json=as_json,
            body={
                "volume_gb": volume_gb,
                "display_name": display_name,
                "description": description,
                "instructions": instructions,
                "region": region,
                "model": model,
                "screen": screen or None,
                "runtime": "custom" if own_image else None,
                "image": own_image,
            },
        )
        return
    if own_image and image:
        raise typer.BadParameter("--own-image is the agent's image; leave --image out")

    provision = _provision()

    # The one command that may create the store: creating an agent is how a
    # fleet starts.
    #
    # Only a *file* can be created by opening it. On Postgres the server either
    # exists or the connection fails, and announcing "created fleet store at
    # ./fleet.db" there was a plain lie — the file was never written, and the
    # banner printed on every run, not just the first.
    from flotta import db as _db

    target = store_target(store)
    on_postgres = _db.is_postgres_url(target)
    store_path = resolve_store_path(store)
    created_store = not on_postgres and not store_path.exists()
    with _open_store(store, must_exist=False) as fleet:
        if created_store and not as_json:
            typer.secho(
                f"created fleet store at {describe_store(target)}",
                fg=typer.colors.BRIGHT_BLACK,
            )
        try:
            from flotta.backend import BoxSpec

            # `--image` is the only way to create a box on an app that has
            # never been deployed to: `create` refuses without a released
            # image, and the thing that releases one (`fly deploy`) makes a
            # machine while doing it. Without this flag a fresh app cannot be
            # created into at all — which is how the adopt path came to be the
            # only one anybody ever took.
            result = provision.create_box(
                name,
                store=fleet,
                spec=BoxSpec(name=name, image=image) if image else None,
                org=org,
                client=client,
                volume_gb=volume_gb,
                region=region,
                display_name=display_name,
                description=description,
                instructions=instructions,
                model=model,
                screen=screen,
                runtime="custom" if own_image else "hermes",
                image=own_image,
            )
        except (
            InvalidBoxNameError,
            InvalidBoxMetaError,
            InvalidImageError,
            CustomImagesOffError,
            InvalidTenantError,
            UnknownEntityError,
            DuplicateBoxError,
            OrgNotActiveError,
            LimitReachedError,
            InvalidModel,
        ) as exc:
            # Exit 2: the caller asked for something impossible, which is a
            # refusal rather than a failure (see the exit-code convention).
            # `DuplicateBoxError` reached here uncaught before this — a name
            # already taken printed a traceback, which reads as a crash rather
            # than the one-word fix it is.
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
        except provision.CustomRuntimeRefused as exc:
            # Asking a custom agent for a screen, say: a refusal, like the rest.
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
        except (provision.ProvisionError, ValueError) as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc

        box = fleet.get_box(result["box_id"])
        emit(
            {**result, "box": box_dict(box)},
            f"{box.id}  {box.name}  {box.status}\nendpoint: {result['endpoint']}\n\n"
            f"Talk to it with `flotta chat {box.name}`.",
            as_json=as_json,
        )


def _create_remote(
    name: str,
    *,
    image: str | None,
    org: str,
    client: str,
    body: dict[str, Any],
    as_json: bool,
) -> None:
    """`flotta create` through the fleet API: `POST /api/boxes`, in `org`'s `client`.

    The token is minted in `org` (`control_token`), since the operator's own
    may create only in the default org. The answer is a `202`: the row is
    reserved and the machine is provisioned on the control plane's thread, so
    this says so rather than waiting, as the web app does.
    """
    from flotta.auth import SCOPE_FLEET_WRITE

    if image is not None:
        raise _fail(
            Exception(
                "--image boots a machine from this store, and the control plane creates "
                "from its own; pass --store to create here, or leave --image out"
            ),
            code=2,
        )
    request = {"name": name, "org": org, "client": client}
    request.update({k: v for k, v in body.items() if v is not None})
    try:
        found = control_request(
            "POST", "/api/boxes", scopes=(SCOPE_FLEET_WRITE,), body=request, org=org
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    box = found.get("box") or {}
    address = box.get("name") or name
    box_id = box.get("id") or found.get("box_id")
    status = box.get("status") or found.get("status")
    emit(
        found,
        f"{box_id}  {address}  {status}\n\n"
        f"It is being provisioned; `flotta logs {address}` says when it is running. "
        f"Talk to it with `flotta chat {address}`.",
        as_json=as_json,
    )


#: How often `run --wait` asks how the run is going.
RUN_POLL_S = 2.0


def _quoted(part: str | None) -> str:
    """One path segment: a name with a `/` in it must not become two."""
    from urllib.parse import quote

    return quote(part or "", safe="")


def _run_line(run: dict[str, Any]) -> str:
    return f"{run.get('id')}  {run.get('status')}  {truncate(run.get('prompt'), 60)}"


@app.command()
def run(
    box: str = typer.Argument(..., help="The agent, by name or id"),
    prompt: str = typer.Argument(..., help="What to do"),
    input_json: str | None = typer.Option(
        None, "--input", help="What it is about, as JSON (a webhook's body, say)"
    ),
    wait: bool = typer.Option(False, "--wait", help="Wait for the reply and print it"),
    timeout_s: int = typer.Option(3600, "--timeout-s", help="How long --wait waits"),
    as_json: bool = JsonOpt,
) -> None:
    """Give an agent a piece of work. The control plane delivers it (M14.2)."""
    from flotta.auth import SCOPE_FLEET_READ, SCOPE_FLEET_WRITE
    from flotta.store import TASK_TERMINAL

    body: dict[str, Any] = {"prompt": prompt}
    if input_json is not None:
        try:
            body["input"] = json.loads(input_json)
        except json.JSONDecodeError as exc:
            raise _fail(Exception(f"--input is not JSON: {exc}")) from exc
    if not control_url():
        raise _fail(ControlPlaneError(f"runs go through the control plane: set ${CONTROL_URL_ENV}"))
    try:
        # The agent's own org, so the operator's CLI reaches an agency's agent
        # (FLOTTA-16); its run is in the same org, so the poll uses it too.
        found, org = _in_box_org(
            box,
            lambda org: control_request(
                "POST",
                f"/api/boxes/{_quoted(box)}/runs",
                scopes=(SCOPE_FLEET_WRITE,),
                body=body,
                org=org,
            ),
        )
        deadline = time.monotonic() + timeout_s
        while wait and found.get("status") not in TASK_TERMINAL:
            if time.monotonic() > deadline:
                raise ControlPlaneError(f"run {found.get('id')} is still {found.get('status')}")
            time.sleep(RUN_POLL_S)
            found = control_request(
                "GET", f"/api/runs/{found['id']}", scopes=(SCOPE_FLEET_READ,), org=org
            )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    if not wait:
        emit(found, _run_line(found), as_json=as_json)
        return
    emit(found, f"{_run_line(found)}\n\n{found.get('output') or ''}", as_json=as_json)
    if found.get("status") != "done":
        raise typer.Exit(code=1)


@app.command()
def runs(
    box: str | None = typer.Argument(None, help="The agent, by name or id"),
    client: str | None = typer.Option(None, "--client", help="A client's runs instead"),
    org: str | None = typer.Option(
        None, "--org", help="The client's org, with --client [default org]"
    ),
    limit: int = typer.Option(20, "--limit", help="How many, newest first"),
    as_json: bool = JsonOpt,
) -> None:
    """An agent's runs, or a client's, newest first."""
    from flotta.auth import SCOPE_FLEET_READ

    if (box is None) == (client is None):
        raise _fail(Exception("name an agent, or a client with --client"))
    if not control_url():
        raise _fail(ControlPlaneError(f"runs go through the control plane: set ${CONTROL_URL_ENV}"))
    if box and org:
        raise _fail(Exception("--org goes with --client; an agent's own org is found for it"))
    path = f"/api/boxes/{_quoted(box)}/runs" if box else f"/api/clients/{_quoted(client)}/runs"
    try:
        if box:
            found, _org = _in_box_org(
                box,
                lambda org: control_request(
                    "GET", f"{path}?limit={limit}", scopes=(SCOPE_FLEET_READ,), org=org
                ),
            )
        else:
            found = control_request(
                "GET", f"{path}?limit={limit}", scopes=(SCOPE_FLEET_READ,), org=org
            )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    lines = [_run_line(r) for r in found["runs"]] or ["no runs"]
    emit(found, "\n".join(lines), as_json=as_json)


# -- triggers (M14.3) -----------------------------------------------------------
#
# What starts an agent's runs on its own. Through the control plane, like
# `run`: it is the control plane that fires a schedule.

trigger_app = typer.Typer(
    name="trigger",
    help="What starts an agent's runs on its own: schedules and webhooks.",
    no_args_is_help=True,
)
app.add_typer(trigger_app)


def _trigger_line(trigger: dict[str, Any]) -> str:
    # Its name first, when the agency gave it one: that is what people call it.
    named = f"{trigger['name']}: " if trigger.get("name") else ""
    if trigger.get("kind") == "webhook":
        state = "on" if trigger.get("enabled") else "off"
        return (
            f"{trigger.get('id')}  webhook  {state}  {trigger.get('url')}  "
            f"{named}{truncate(trigger.get('prompt'), 50)}"
        )
    upcoming = (trigger.get("next") or ["off"])[0] if trigger.get("enabled") else "off"
    return (
        f"{trigger.get('id')}  {trigger.get('cron')}  {trigger.get('tz')}  next {upcoming}  "
        f"{named}{truncate(trigger.get('prompt'), 50)}"
    )


def _through_control(
    method: str,
    path: str,
    scope: str,
    body: dict | None = None,
    *,
    box: str | None = None,
    find: tuple[str, str] | None = None,
    org: str | None = None,
) -> Any:
    """One call to the fleet API, or exit saying why not; `box` is the agent it
    is about, whose org a minted token acts in (`_in_box_org`). With `find`
    the path names something by an id alone, which is in `org` or is looked
    for with that read (`_in_any_org`)."""
    if not control_url():
        raise _fail(
            ControlPlaneError(f"this goes through the control plane: set ${CONTROL_URL_ENV}")
        )
    try:
        if find is not None:
            return _in_any_org(
                lambda o: control_request(method, path, scopes=(scope,), body=body, org=o),
                find=find,
                org=(org or "").strip() or None,
            )
        if box is None:
            return control_request(method, path, scopes=(scope,), body=body)
        return _in_box_org(
            box,
            lambda org: control_request(method, path, scopes=(scope,), body=body, org=org),
        )[0]
    except ControlPlaneError as exc:
        raise _fail(exc) from exc


@trigger_app.command("add")
def trigger_add(
    box: str = typer.Argument(..., help="The agent, by name or id"),
    cron: str | None = typer.Option(None, "--cron", help='Five cron fields, e.g. "0 8 * * 1-5"'),
    tz: str = typer.Option("UTC", "--tz", help="IANA time zone the times are in"),
    webhook: bool = typer.Option(False, "--webhook", help="Run when a webhook is called instead"),
    prompt: str = typer.Option(
        ..., "--prompt", help="What the agent is to do; a webhook's may use {{body.path}}"
    ),
    name: str | None = typer.Option(
        None, "--name", help="What it is called, one line; the client's people see it"
    ),
    as_json: bool = JsonOpt,
) -> None:
    """Run an agent on a schedule (at most every 5 minutes), or when its webhook
    is called. A webhook's URL and secret are printed this once."""
    from flotta.auth import SCOPE_FLEET_WRITE

    if webhook == bool(cron):
        typer.secho("give --cron for a schedule, or --webhook", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    body: dict[str, Any] = (
        {"kind": "webhook", "prompt": prompt}
        if webhook
        else {"cron": cron, "tz": tz, "prompt": prompt}
    )
    if name is not None:
        body["name"] = name
    found = _through_control(
        "POST", f"/api/boxes/{_quoted(box)}/triggers", SCOPE_FLEET_WRITE, body, box=box
    )
    text = _trigger_line(found)
    if webhook:
        text += (
            f"\n\nurl     {found.get('url')}\nsecret  {found.get('secret')}\n\n"
            "The secret is shown this once: put it in the system that calls the webhook, as\n"
            "`Authorization: Bearer <secret>`, Basic auth's password, or the key that signs\n"
            "`Flotta-Signature`. `flotta trigger secret` makes a new one."
        )
    emit(found, text, as_json=as_json)


@trigger_app.command("secret")
def trigger_secret_cmd(
    trigger_id: str = typer.Argument(..., help="The webhook's id"),
    org: str | None = typer.Option(
        None, "--org", help="The org of its agent [looked for when not given]"
    ),
    as_json: bool = JsonOpt,
) -> None:
    """A webhook's new secret, printed this once. The old one stops at once."""
    from flotta.auth import SCOPE_FLEET_READ, SCOPE_FLEET_WRITE

    found = _through_control(
        "POST",
        f"/api/triggers/{_quoted(trigger_id)}/secret",
        SCOPE_FLEET_WRITE,
        find=(f"/api/triggers/{_quoted(trigger_id)}", SCOPE_FLEET_READ),
        org=org,
    )
    emit(found, f"secret  {found.get('secret')}", as_json=as_json)


@trigger_app.command("ls")
def trigger_ls(
    box: str = typer.Argument(..., help="The agent, by name or id"),
    as_json: bool = JsonOpt,
) -> None:
    """An agent's triggers: schedules with when each fires next, and webhooks."""
    from flotta.auth import SCOPE_FLEET_READ

    found = _through_control(
        "GET", f"/api/boxes/{_quoted(box)}/triggers", SCOPE_FLEET_READ, box=box
    )
    lines = [_trigger_line(t) for t in found["triggers"]] or ["no triggers"]
    emit(found, "\n".join(lines), as_json=as_json)


@trigger_app.command("rm")
def trigger_rm(
    trigger_id: str = typer.Argument(..., help="The trigger's id"),
    org: str | None = typer.Option(
        None, "--org", help="The org of its agent [looked for when not given]"
    ),
    as_json: bool = JsonOpt,
) -> None:
    """Remove a trigger. The runs it made stay."""
    from flotta.auth import SCOPE_FLEET_READ, SCOPE_FLEET_WRITE

    path = f"/api/triggers/{_quoted(trigger_id)}"
    _through_control("DELETE", path, SCOPE_FLEET_WRITE, find=(path, SCOPE_FLEET_READ), org=org)
    emit({"removed": trigger_id}, f"removed {trigger_id}", as_json=as_json)


# -- API keys (M14.5) ------------------------------------------------------------
#
# What a client's own systems hold to start one agent's runs. Made, listed and
# revoked through the control plane, which alone holds their hashes.

key_app = typer.Typer(
    name="key",
    help="API keys: a client's own systems start one agent's runs.",
    no_args_is_help=True,
)
app.add_typer(key_app)


def _key_line(found: dict[str, Any]) -> str:
    state = "revoked" if found.get("revoked_at") else "live"
    used = found.get("last_used_at") or "never used"
    return f"{found.get('id')}  {found.get('prefix')}…  {found.get('name')}  {state}  {used}"


@key_app.command("add")
def key_add(
    box: str = typer.Argument(..., help="The agent, by name or id"),
    name: str = typer.Option(..., "--name", help="What will hold it, e.g. crm"),
    as_json: bool = JsonOpt,
) -> None:
    """A key for one agent, printed this once. It starts that agent's runs and
    reads them, and does nothing else."""
    from flotta.auth import SCOPE_FLEET_WRITE

    found = _through_control(
        "POST", f"/api/boxes/{_quoted(box)}/keys", SCOPE_FLEET_WRITE, {"name": name}, box=box
    )
    text = (
        f"{_key_line(found)}\n\nkey  {found.get('key')}\n\n"
        "The key is shown this once: put it in the system that will call the agent, as\n"
        "`Authorization: Bearer <key>` on POST /api/boxes/<agent>/runs. "
        "`flotta key rm` revokes it."
    )
    emit(found, text, as_json=as_json)


@key_app.command("ls")
def key_ls(
    box: str = typer.Argument(..., help="The agent, by name or id"),
    as_json: bool = JsonOpt,
) -> None:
    """An agent's keys, newest first, revoked ones too. Never the keys themselves."""
    from flotta.auth import SCOPE_FLEET_WRITE

    found = _through_control("GET", f"/api/boxes/{_quoted(box)}/keys", SCOPE_FLEET_WRITE, box=box)
    lines = [_key_line(k) for k in found["keys"]] or ["no keys"]
    emit(found, "\n".join(lines), as_json=as_json)


@key_app.command("rm")
def key_rm(
    key_id: str = typer.Argument(..., help="The key's id, key-…"),
    org: str | None = typer.Option(
        None, "--org", help="The org of its agent [looked for when not given]"
    ),
    as_json: bool = JsonOpt,
) -> None:
    """Revoke a key. Its next request is refused; the runs it started stay."""
    from flotta.auth import SCOPE_FLEET_WRITE

    path = f"/api/keys/{_quoted(key_id)}"
    # Reading a key is `fleet:write`, as its agent's list of keys is.
    _through_control("DELETE", path, SCOPE_FLEET_WRITE, find=(path, SCOPE_FLEET_WRITE), org=org)
    emit({"revoked": key_id}, f"revoked {key_id}", as_json=as_json)


hook_app = typer.Typer(
    name="hook", help="Call a webhook trigger, to try one.", no_args_is_help=True
)
app.add_typer(hook_app)

#: Where `flotta hook send` finds the webhook's secret when `--secret` is not given.
HOOK_SECRET_ENV = "FLOTTA_HOOK_SECRET"


@hook_app.command("send")
def hook_send(
    trigger_id: str = typer.Argument(..., help="The webhook's id"),
    body: str = typer.Argument(..., help='The JSON to send, e.g. \'{"title": "New lead"}\''),
    secret: str | None = typer.Option(
        None, "--secret", help=f"The webhook's secret (default: ${HOOK_SECRET_ENV})"
    ),
    wait: int = typer.Option(0, "--wait", help="Seconds to hold for the run's output, at most 30"),
    as_json: bool = JsonOpt,
) -> None:
    """Call a webhook as a client's system would, signed with `Flotta-Signature`.

    Sent to `$FLOTTA_CONTROL_URL/hooks/<id>`. Prints the run it started.
    """
    import urllib.error
    import urllib.request

    from flotta.alerts import SIGNATURE_HEADER, sign

    key = secret or os.environ.get(HOOK_SECRET_ENV)
    if not key:
        typer.secho(
            f"no secret: pass --secret, or set ${HOOK_SECRET_ENV} to what "
            "`flotta trigger add --webhook` printed",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    try:
        json.loads(body)
    except ValueError as exc:
        typer.secho(f"the body is not JSON: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    base = control_url()
    if not base:
        raise _fail(ControlPlaneError(f"webhooks are on the control plane: set ${CONTROL_URL_ENV}"))
    raw = body.encode()
    query = f"?wait={wait}" if wait else ""
    request = urllib.request.Request(
        f"{base.rstrip('/')}/hooks/{_quoted(trigger_id)}{query}",
        data=raw,
        headers={
            "Content-Type": "application/json",
            SIGNATURE_HEADER: sign(key, int(time.time()), raw),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=wait + 30) as response:
            answer = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = ""
        with contextlib.suppress(Exception):
            detail = json.loads(exc.read().decode()).get("detail", "")
        typer.secho(f"{exc.code}: {detail or exc.reason}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    except urllib.error.URLError as exc:
        raise _fail(ControlPlaneError(f"cannot reach {base}: {exc.reason}")) from exc
    line = f"{answer.get('run_id')}  {answer.get('status')}"
    if answer.get("output"):
        line += f"\n{answer['output']}"
    emit(answer, line, as_json=as_json)


@app.command()
def stop(
    box_id: str = typer.Argument(..., help="Box id or name"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
    reason: str = typer.Option("cli", "--reason", help="Recorded on the stopped event"),
) -> None:
    """Stop a box — disk retained, no CPU. Idempotent.

    Real infrastructure since M1. Prefers `suspend` — a memory snapshot, so the
    box comes back with its working state — and falls back to a cold stop where
    the substrate refuses. Measured, suspend is not the *faster* of the two;
    what it buys is that the VM keeps its RAM, which matters once a box runs
    Hermes rather than sleeping.

    Refused while the box has a live task, and refused outright on a substrate
    that cannot stop-and-resume (Modal): a row saying `stopped` while the
    container keeps billing is worse than an error.
    """
    provision = _provision()

    with _open_store(store) as fleet:
        box = _require_box(fleet, box_id)
        try:
            result = provision.stop_box(box.id, store=fleet, reason=reason)
        except UnknownEntityError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        except provision.ProvisionError as exc:
            # A refusal, not a failure — exit 2, same as a busy fleet.
            typer.secho(str(exc), fg=typer.colors.YELLOW, err=True)
            raise typer.Exit(code=2) from exc
        note = " (already stopped)" if result.get("already_stopped") else ""
        emit(result, f"{box.id}  stopped{note}", as_json=as_json)


@app.command()
def start(
    box_id: str = typer.Argument(..., help="Box id or name"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
    reason: str = typer.Option("cli", "--reason", help="Recorded on the running event"),
) -> None:
    """Wake a stopped box. Idempotent."""
    provision = _provision()

    with _open_store(store) as fleet:
        box = _require_box(fleet, box_id)
        try:
            result = provision.start_box(box.id, store=fleet, reason=reason)
        except UnknownEntityError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        except provision.ProvisionError as exc:
            typer.secho(str(exc), fg=typer.colors.YELLOW, err=True)
            raise typer.Exit(code=2) from exc
        note = " (already running)" if result.get("already_running") else ""
        emit(result, f"{box.id}  running{note}", as_json=as_json)


@app.command()
def resize(
    box_id: str = typer.Argument(..., help="Box id or name"),
    memory: int = typer.Option(..., "--memory", help="Memory in MB: 1024, 2048 or 4096"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Give an agent more or less memory, keeping its disk (FLOTTA-157).

    A running agent restarts at its new size; a sleeping one stays asleep and
    wakes at it. The CPUs follow from the memory (4096 on Fly is two shared
    CPUs). Through the control plane when `$FLOTTA_CONTROL_URL` is set, where
    only an org's owner may do it; otherwise against this machine's store.
    """
    from flotta.backend import check_memory_mb

    try:
        memory = check_memory_mb(memory)
    except ValueError as exc:
        raise _fail(exc, code=2) from exc

    if control_url():
        from flotta.auth import SCOPE_FLEET_WRITE, SCOPE_ORG_ADMIN

        try:
            box = _remote_box(box_id)
            body = control_request(
                "PUT",
                f"/api/boxes/{box['id']}/size",
                scopes=(SCOPE_FLEET_WRITE, SCOPE_ORG_ADMIN),
                body={"memory_mb": memory},
                org=box.get("org"),
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
        name = (body.get("box") or {}).get("name") or box_id
        if body.get("already_current"):
            text = f"{name} already has {memory} MB"
        else:
            # Accepted, not done: the restart is the control plane's thread's.
            text = (
                f"{name} is being resized to {memory} MB. A running agent restarts; "
                "its timeline says how it went."
            )
        emit(body, text, as_json=as_json)
        return

    provision = _provision()
    with _open_store(store) as fleet:
        box = _require_box(fleet, box_id)
        try:
            result = provision.begin_resize(box.id, memory, store=fleet)
            if not result.get("already_current"):
                result = provision.resize_box(box.id, memory, store=fleet)
        except provision.UpgradeFailed as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        except provision.ProvisionError as exc:
            typer.secho(str(exc), fg=typer.colors.YELLOW, err=True)
            raise typer.Exit(code=2) from exc
        note = "already has" if result.get("already_current") else "now has"
        emit(result, f"{box.name}  {note} {memory} MB", as_json=as_json)


@app.command()
def screen(
    state: str = typer.Argument(..., help="on or off"),
    box_id: str = typer.Argument(..., help="Box id or name"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Give an agent a screen, or take it away (FLOTTA-208).

    `on` gives it Hermes's desktop and a browser a person can watch, and makes
    it at least 4096 MB, resizing it in the same restart if it is smaller.
    `off` takes the desktop and browser tools away and keeps the size. A running
    agent restarts; a sleeping one stays asleep and wakes with the change.
    Through the control plane when `$FLOTTA_CONTROL_URL` is set; otherwise
    against this machine's store.
    """
    wanted = state.strip().lower()
    if wanted not in ("on", "off"):
        raise _fail(ValueError(f"say on or off, not {state!r}"), code=2)
    on = wanted == "on"

    def said(result: dict[str, Any], name: str, *, accepted: bool) -> str:
        if result.get("already_current"):
            return f"{name} already has {'a screen' if on else 'no screen'}"
        size = f", resized to {result.get('memory_mb')} MB" if result.get("resized") else ""
        if accepted:
            # Accepted, not done: the restart is the control plane's thread's.
            return (
                f"{name} is getting {'a screen' if on else 'no screen'}{size}. A running "
                "agent restarts; its timeline says how it went."
            )
        return f"{name}  {'has a screen' if on else 'has no screen'}{size}"

    if control_url():
        from flotta.auth import SCOPE_FLEET_WRITE, SCOPE_ORG_ADMIN

        try:
            box = _remote_box(box_id)
            body = control_request(
                "PUT",
                f"/api/boxes/{box['id']}/screen",
                # On may resize, which is an owner's (as `resize` is).
                scopes=(SCOPE_FLEET_WRITE, SCOPE_ORG_ADMIN) if on else (SCOPE_FLEET_WRITE,),
                body={"screen": on},
                org=box.get("org"),
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
        name = (body.get("box") or {}).get("name") or box_id
        emit(body, said(body, name, accepted=bool(body.get("started"))), as_json=as_json)
        return

    provision = _provision()
    with _open_store(store) as fleet:
        box = _require_box(fleet, box_id)
        try:
            result = provision.begin_screen_change(box.id, on, store=fleet)
            if not result.get("already_current"):
                result = provision.set_screen(box.id, on, store=fleet)
        except provision.UpgradeFailed as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        except provision.ProvisionError as exc:
            typer.secho(str(exc), fg=typer.colors.YELLOW, err=True)
            raise typer.Exit(code=2) from exc
        emit(result, said(result, box.name, accepted=False), as_json=as_json)


@app.command()
def upgrade(
    box_id: str = typer.Argument(..., help="Box id or name"),
    image: str | None = typer.Option(
        None, "--image", help="Image to move to. Default: $FLOTTA_FLY_IMAGE"
    ),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
    reason: str = typer.Option("cli", "--reason", help="Recorded on the reimaged event"),
    wait: bool = typer.Option(
        True, "--wait/--no-wait", help="Wait for the upgrade to land or fail (deployed fleet)"
    ),
    timeout_s: int = typer.Option(360, "--timeout-s", help="How long --wait waits for the outcome"),
) -> None:
    """Move an agent onto a new image, keeping everything it remembers.

    `just hermes-bump` moves the pin the *image* is built from; a machine runs
    the image it was created with, so existing agents stay where they are until
    this is run against each of them.

    Not destroy-and-recreate: `flotta kill` takes the volume, and the volume is
    the agent. Costs a restart, like any secret rotation.

    Goes through the control plane when `$FLOTTA_CONTROL_URL` is set, for the
    reason `repo` does: a store-first command cannot see a deployed fleet, and
    the alternative is putting the production database URL on a laptop. Shipped
    without this once — which made the command unusable against every fleet
    that actually exists.

    The control plane re-images on a thread and answers `202` before it knows
    how it went, so this waits on the agent's timeline for `reimaged` or
    `upgrade_failed` and reports that. It once printed `(unknown) -> <image>`
    for the `202` itself, and an upgrade Fly refused with a 408 read exactly
    like one that landed. Exit 1 when it failed or no outcome arrived in
    `--timeout-s`; `--no-wait` says only that it started.
    """
    from flotta.auth import SCOPE_FLEET_WRITE

    if control_url():
        from flotta.provision import _same_image

        # Not `_remote_box`: see `_operated_ref`. The timeline's route finds the
        # box by name or id too.
        ref = _operated_ref(box_id)
        # What the timeline said before the attempt, so a request that dies in
        # transit can still be answered truthfully. See `_upgrade_landed`.
        before_events = _newest_event_id(ref)
        if before_events is None and wait:
            # Without a marker no outcome on the timeline can be told apart
            # from an earlier upgrade's, so a wait could only guess. Refused
            # before anything is sent, so there is nothing half-done to explain.
            typer.secho(
                f"{box_id}  could not read its timeline, so this upgrade's outcome could "
                "not be told apart from an earlier one's. Nothing was sent. Try again, "
                "or pass --no-wait to start it without waiting.",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1)
        current, fleet_image = _machine_image(ref)
        wanted = image or fleet_image
        if current and wanted and _same_image(current, wanted):
            # Answered here because the background thread answers it with
            # silence: no event, so a wait would only ever time out.
            emit(
                {"box_id": box_id, "image": wanted, "already_current": True},
                f"{box_id}  already on {wanted}",
                as_json=as_json,
            )
            return
        try:
            body = control_request(
                "POST",
                f"/api/boxes/{ref}/upgrade",
                scopes=(SCOPE_FLEET_WRITE,),
                body={"image": image} if image else {},
                # `flyctl machine update` waits up to 300s; 30 would report a
                # timeout on an upgrade that was going fine.
                timeout_s=300.0,
            )
        except ControlPlaneError as exc:
            # A proxy in front of the control plane cut `POST /api/boxes` at 60s
            # once already, answering 502 while the work carried on. Rather than
            # repeat that lie, ask the box what happened: the `reimaged` event
            # is written on success, so the timeline is the ground truth and a
            # dropped connection does not have to mean a failed upgrade.
            # No marker, no recovery: the original error is the honest answer.
            landed = None if before_events is None else _upgrade_landed(ref, before_events)
            if landed is None:
                raise _fail(exc) from exc
            emit(
                {"box_id": box_id, "image": landed.get("to"), "recovered": True},
                f"{box_id}  the request did not come back ({exc}), but the "
                f"upgrade landed: now on {landed.get('to')}",
                as_json=as_json,
            )
            return

        if body.get("already_current"):
            emit(body, f"{box_id}  already on {body['image']}", as_json=as_json)
            return
        if not body.get("started"):
            # A control plane that upgraded before answering.
            emit(
                body,
                f"{box_id}  {body.get('previous_image') or '(unknown)'} -> {body['image']}",
                as_json=as_json,
            )
            return
        if not wait:
            emit(
                {**body, "outcome": "started"},
                f"{box_id}  upgrade to {body['image']} started; its timeline will say how it went",
                as_json=as_json,
            )
            return
        if not as_json:
            typer.secho(
                f"{box_id}  upgrading to {body['image']} — waiting for it to land",
                fg=typer.colors.BRIGHT_BLACK,
                err=True,
            )
        # `before_events` is a real marker here: waiting without one was refused above.
        event = _await_upgrade(ref, before_events, timeout_s)
        if event is None:
            typer.secho(
                f"{box_id}  no outcome after {timeout_s}s. The upgrade may still be "
                "under way, and its timeline will record `reimaged` or `upgrade_failed`; "
                "or it was already on that image, which records nothing.",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(code=1)
        payload = event.get("payload") or {}
        if event.get("type") == "upgrade_failed":
            # The payload's `from` is what it still runs: the upgrade changes
            # nothing when it fails, and that is the way back.
            typer.secho(
                f"{box_id}  upgrade failed: {payload.get('error') or 'no reason recorded'}. "
                f"It still runs {payload.get('from') or current or '(unknown)'}.",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1)
        landed = payload.get("to") or body["image"]
        emit(
            {"box_id": box_id, "image": landed, "previous_image": payload.get("from") or current},
            f"{box_id}  {payload.get('from') or current or '(unknown)'} -> {landed}",
            as_json=as_json,
        )
        return

    provision = _provision()

    with _open_store(store) as fleet:
        box = _require_box(fleet, box_id)
        try:
            result = provision.upgrade_box(box.id, store=fleet, image=image, reason=reason)
        except UnknownEntityError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        except provision.UpgradeFailed as exc:
            # Exit 1: the substrate broke. A refusal (exit 2, below) is
            # something the caller can fix by asking differently; this is not.
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        except provision.ProvisionError as exc:
            typer.secho(str(exc), fg=typer.colors.YELLOW, err=True)
            raise typer.Exit(code=2) from exc
        if result.get("already_current"):
            emit(result, f"{box.id}  already on {result['image']}", as_json=as_json)
            return
        emit(
            result,
            f"{box.id}  {result.get('previous_image') or '(unknown)'} -> {result['image']}",
            as_json=as_json,
        )


@app.command()
def embed(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address"),
    port: int = typer.Option(8190, "--port", help="Bind port"),
    fake_upstream: bool = typer.Option(
        False,
        "--fake-upstream",
        help="Embed visitors' questions with the stand-in model, for $0. Loopback only.",
    ),
) -> None:
    """Run the embed service: visitors' sessions and turns, and nothing else.

    Its own process, so a busy client website never slows the console. It
    needs the control plane's `FLOTTA_SIGNING_KEY` and store, and reaches
    models through the gateway at `FLOTTA_GATEWAY_URL` (FLOTTA-289).
    """
    _serve_embed(host, port, fake_upstream=fake_upstream)


def _serve_embed(host: str, port: int, *, fake_upstream: bool) -> None:
    try:
        from flotta.embed.app import serve as serve_embed
    except ImportError as exc:
        typer.secho(
            "the embed service needs the control extra: `uv sync --extra control`",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2) from exc
    transport = _fake_architect(host) if fake_upstream else None
    typer.secho(
        f"embed service on http://{host}:{port}  ·  fleet state in "
        f"{describe_store(store_target(None))}",
        fg=typer.colors.BRIGHT_BLACK,
        err=True,
    )
    serve_embed(host=host, port=port, embedder_transport=transport)


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address"),
    port: int = typer.Option(8080, "--port", help="Bind port"),
    interval_s: float = typer.Option(
        60.0, "--reconcile-interval-s", help="Seconds between reconcile sweeps"
    ),
    fake_upstream: bool = typer.Option(
        False,
        "--fake-upstream",
        help="Answer the Architect's model calls from a stand-in, for $0. Loopback only.",
    ),
) -> None:
    """Run the control plane: the fleet API and the reconcile loop.

    This is the always-on half of the system (§8.1) — the piece that makes
    `--wait` optional instead of load-bearing, because the watcher lives here
    rather than in whichever terminal happened to run the spawn.

    Refuses a non-loopback bind: there is no authentication yet (scoped tokens
    are M5) and `DELETE /api/boxes/<id>` destroys a box and everything it
    remembers. Bind loopback and tunnel in, or set
    `FLOTTA_CONTROL_ALLOW_INSECURE_BIND=1` if the port is only reachable on a
    network you own.

    With `FLOTTA_EMBED_SERVICE=1` it runs the embed service instead (`flotta
    embed`), and none of the control plane: one image, two services (FLOTTA-289).
    """
    if (os.environ.get("FLOTTA_EMBED_SERVICE") or "").strip() == "1":
        _serve_embed(host, port, fake_upstream=fake_upstream)
        return
    try:
        from flotta.control import InsecureBindError, check_bind
    except ImportError as exc:
        typer.secho(
            "the control plane needs its extra: `uv sync --extra control`",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2) from exc

    try:
        check_bind(host)
    except InsecureBindError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    from flotta.backend import UnknownBackendError, default_scheme

    try:
        default_scheme()
    except UnknownBackendError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    import uvicorn

    from flotta.control import create_app
    from flotta.server_logs import log_config

    target = store_target(None)
    typer.secho(
        f"control plane on http://{host}:{port}  ·  fleet state in {describe_store(target)}",
        fg=typer.colors.BRIGHT_BLACK,
        err=True,
    )
    # proxy_headers off: uvicorn would otherwise believe X-Forwarded-For from
    # loopback on its own, and `$FLOTTA_TRUSTED_PROXY_HOPS` is meant to be the
    # one answer to "which proxies are trusted" (`control.app.caller_address`).
    from flotta.provision import warm_release_cache

    architect_transport = _fake_architect(host) if fake_upstream else None
    uvicorn.run(
        create_app(
            interval_s=interval_s,
            warm_release_cache=warm_release_cache,
            architect_transport=architect_transport,
        ),
        host=host,
        port=port,
        log_level="info",
        proxy_headers=False,
        log_config=log_config(),
    )


def _fake_architect(host: str) -> Any:
    """The stand-in model for the Architect's calls on a local fleet (FLOTTA-250).

    The same stand-in the local gateway answers agents with: it calls a tool
    the message names and says what the tool answered, which is enough to try
    the Architect for nothing. It sets this process up as a fleet whose
    operator has given the Architect a key, with the stand-in's model and its
    price, and returns the transport that answers in place of the network.
    Loopback only, and never over a real database: it writes made-up spend.
    """
    from flotta.architect import KEY_ENV
    from flotta.db import DATABASE_URL_ENV
    from flotta.gateway.fake import (
        FAKE_EMBED_MODEL,
        FAKE_EMBED_PRICE,
        FAKE_MODEL,
        FAKE_PRICE,
        FAKE_UPSTREAM_URL,
        FakeUpstream,
    )

    def refuse(message: str) -> typer.Exit:
        typer.secho(message, fg=typer.colors.RED, err=True)
        return typer.Exit(code=2)

    if host not in ("127.0.0.1", "localhost", "::1"):
        raise refuse(f"--fake-upstream answers anyone; bind 127.0.0.1, not {host!r}.")
    if os.environ.get(DATABASE_URL_ENV):
        raise refuse(
            f"--fake-upstream would write made-up spend into ${DATABASE_URL_ENV}. "
            "Unset it, so this uses a local store."
        )
    os.environ[KEY_ENV] = "fake"
    os.environ["FLOTTA_MODEL_BASE_URL"] = FAKE_UPSTREAM_URL
    os.environ["FLOTTA_ARCHITECT_MODEL"] = FAKE_MODEL
    # The knowledge base embeds with the stand-in too (FLOTTA-290).
    os.environ["FLOTTA_KNOWLEDGE_MODEL"] = FAKE_EMBED_MODEL
    # A made-up price needs a rate to become euros; one is as good as another here.
    os.environ.setdefault("FLOTTA_EUR_PER_USD", "1")
    with FleetStore(store_target(None)) as fleet:
        fleet.refresh_prices([FAKE_PRICE, FAKE_EMBED_PRICE])
    return FakeUpstream(chunk_delay_s=0.05)


@app.command()
def reconcile(
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
    grace_s: int = typer.Option(
        60, "--grace-s", help="Seconds past a task's own timeout before it counts as stranded"
    ),
) -> None:
    """Resolve tasks stranded in a live state past their deadline.

    A task spawned without `--wait` and never watched sits at `running`
    forever once its container dies, because only local code writes the store.
    This re-attaches to each overdue call, records the real outcome when the
    result is still available, and marks the rest `failed` with a reason.
    """
    provision = _provision()

    with _open_store(store) as fleet:
        outcomes = provision.reconcile(fleet, grace_s=grace_s)

        if as_json:
            emit(outcomes, "", as_json=True)
            return
        if not outcomes:
            typer.echo("nothing to reconcile — no task is past its deadline")
            return
        recovered = sum(1 for o in outcomes if o.get("recovered"))
        for o in outcomes:
            mark = "recovered" if o.get("recovered") else "closed"
            typer.echo(f"{o['task_id']}  {o['status']:10} {mark}")
        typer.echo("")
        typer.echo(f"{len(outcomes)} reconciled, {recovered} with a recovered result")


@app.command()
def kill(
    box_id: str = typer.Argument(..., help="Box id or name"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
    reason: str = typer.Option("cli", "--reason", help="Recorded on the torn_down event"),
) -> None:
    """Destroy a box, failing anything still running on it. Idempotent."""
    provision = _provision()

    with _open_store(store) as fleet:
        box = _require_box(fleet, box_id)
        try:
            result = provision.teardown_box(box.id, store=fleet, reason=reason)
        except UnknownEntityError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1) from exc
        note = " (already torn down)" if result.get("already_torn_down") else ""
        emit(result, f"{box.id}  torn_down{note}", as_json=as_json)


#: Seconds a stopping door gives its conversations before it lets them go.
DOOR_DRAIN_S = 10


@app.command()
def door(
    host: str = typer.Option("0.0.0.0", "--host", help="Bind address"),
    port: int = typer.Option(8080, "--port", help="Port to listen on"),
) -> None:
    """Run the front door: public, authenticated access to a box (M5b).

    Binds `0.0.0.0` by default, not `127.0.0.1`. The door is *meant* to be
    reachable — that is what it is for — and the control plane's loopback
    default is the opposite case and stays opposite.

    **Not `::`,** which is what a box binds. A box is reached from other
    machines over Fly's 6PN and that network is IPv6-only; the door is reached
    by Fly Proxy, which requires 0.0.0.0. Binding `::` here bound v6-only and
    every health check came back "connection refused" while the door was
    serving perfectly over IPv6.

    Unlike `flotta serve`, this refuses to start without a signing key at all.
    There is no local-development state where an unauthenticated front door
    makes sense: it exists to be exposed.
    """
    from flotta.auth import SIGNING_KEY_ENV, resolve_signing_key

    if not resolve_signing_key():
        typer.secho(
            f"the front door will not start without ${SIGNING_KEY_ENV}.\n"
            f"It is a public entrypoint to every agent in the fleet; there is no "
            f"unauthenticated mode. Generate one with `flotta token key`.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    from flotta.door.app import LOCAL_BOXES_ENV, resolve_local_boxes

    if resolve_local_boxes() and host not in ("127.0.0.1", "localhost", "::1"):
        typer.secho(
            f"${LOCAL_BOXES_ENV}=1 routes local:// boxes to this machine's own "
            f"loopback; a door bound to {host!r} would offer that to anyone who can "
            f"reach it. Bind 127.0.0.1, or unset it.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    import uvicorn

    from flotta.door import create_door
    from flotta.server_logs import log_config

    typer.secho(f"front door on {host}:{port}", fg=typer.colors.BRIGHT_BLACK, err=True)
    # Bounded: a conversation held for an answer after its person left
    # (FLOTTA-204) lasts up to 75 minutes, and a deploy must not wait for it.
    uvicorn.run(
        create_door(),
        host=host,
        port=port,
        log_config=log_config(),
        timeout_graceful_shutdown=DOOR_DRAIN_S,
    )


@app.command()
def gateway(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address"),
    port: int = typer.Option(8083, "--port", help="Port to listen on"),
    fake_upstream: bool = typer.Option(
        False, "--fake-upstream", help="Answer every call from a stand-in, for $0. Loopback only."
    ),
) -> None:
    """Run the model gateway: every model call a box makes, metered (M13.2).

    Takes the box's own token, calls the provider with the fleet's key, and writes
    a priced usage row per call. Refuses to start without a signing key, because
    its whole job is to tell whose call this is.
    """

    def refuse(message: str) -> typer.Exit:
        typer.secho(message, fg=typer.colors.RED, err=True)
        return typer.Exit(code=2)

    try:
        from flotta.gateway import create_gateway
        from flotta.gateway.app import BASE_URL_ENV, FLEET_KEY_ENV
        from flotta.gateway.fake import FAKE_MODEL, FAKE_PRICE, FAKE_UPSTREAM_URL, FakeUpstream
    except ImportError as exc:
        raise refuse("the gateway needs its extra: `uv sync --extra control`") from exc
    from flotta.auth import SIGNING_KEY_ENV, resolve_signing_key
    from flotta.db import DATABASE_URL_ENV
    from flotta.inference import is_openrouter
    from flotta.model_catalog import fetch_prices
    from flotta.pricing import fetch_eur_rate

    if not resolve_signing_key():
        raise refuse(
            f"the gateway will not start without ${SIGNING_KEY_ENV}: it could not tell "
            "whose call is whose. Generate one with `flotta token key`."
        )
    if fake_upstream:
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise refuse(f"--fake-upstream answers anyone; bind 127.0.0.1, not {host!r}.")
        if os.environ.get(DATABASE_URL_ENV):
            raise refuse(
                f"--fake-upstream would write made-up spend into ${DATABASE_URL_ENV}. "
                "Unset it, so this uses a local store."
            )
        env = {
            **os.environ,
            BASE_URL_ENV: FAKE_UPSTREAM_URL,
            FLEET_KEY_ENV: "fake",
            "FLOTTA_MODELS": FAKE_MODEL,
        }
        # A made-up price needs a rate to become euros, as `_fake_architect`
        # says; without one every local call, and a visitor turn's cost, is blank.
        env.setdefault("FLOTTA_EUR_PER_USD", "1")
        app_ = create_gateway(
            transport=FakeUpstream(chunk_delay_s=0.2), env=env, price_source=lambda: [FAKE_PRICE]
        )
    else:
        base_url = (os.environ.get(BASE_URL_ENV) or "").strip()
        if not base_url or not (os.environ.get(FLEET_KEY_ENV) or "").strip():
            raise refuse(
                f"the gateway needs ${BASE_URL_ENV} and ${FLEET_KEY_ENV}, or --fake-upstream."
            )
        # Only OpenRouter has a catalogue to read. Elsewhere a call stays unpriced.
        source = (lambda: fetch_prices()[0]) if is_openrouter(base_url) else None
        app_ = create_gateway(price_source=source, rate_source=fetch_eur_rate)

    try:
        import uvicorn
    except ImportError as exc:
        raise refuse("the gateway needs its extra: `uv sync --extra control`") from exc
    from flotta.server_logs import log_config

    typer.secho(f"model gateway on {host}:{port}", fg=typer.colors.BRIGHT_BLACK, err=True)
    uvicorn.run(app_, host=host, port=port, log_config=log_config())


# -- repository grants ------------------------------------------------------

repo_app = typer.Typer(
    name="repo",
    help="Which repositories a box may use.",
    no_args_is_help=True,
)
app.add_typer(repo_app)


@repo_app.command("grant")
def repo_grant(
    box_id: str = typer.Argument(..., help="Box name or id"),
    repo: str = typer.Argument(..., help="owner/name, or a GitHub URL"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Let a box use a repository.

    A box can hold several: a task that fixes a bug in one repo and updates the
    client in another is one task, not two.

    Grants are what the box's git credential helper is checked against. The box
    holds no GitHub credential itself — see `flotta.control.app.git_credential`
    for what that does and does not enforce.
    """
    from flotta.auth import SCOPE_FLEET_WRITE
    from flotta.store import normalise_repo

    try:
        normalise_repo(repo)
    except ValueError as exc:
        raise _fail(exc, code=2) from exc

    if control_url():
        try:
            # Not `_remote_box`: see `_operated_ref`. An agency's agent then meets
            # the route's own 403 for the operator (FLOTTA-83), not a 404.
            body = control_request(
                "POST",
                f"/api/boxes/{_operated_ref(box_id)}/repos",
                scopes=(SCOPE_FLEET_WRITE,),
                body={"repo": repo},
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
        # The route names no box, so the line says the one that was typed.
        name = body.get("name") or box_id
        emit(
            {"box_id": body["box_id"], "name": name, "repos": body["repos"]},
            f"{name} may now use {normalise_repo(repo)}",
            as_json=as_json,
        )
        return

    with _open_store(store) as fleet:
        box_row = _require_box(fleet, box_id)
        try:
            # Whoever holds the store is the operator, so with no connected
            # account to use, this is them authorising the fleet token.
            owned = fleet.github_installation_for(box_row.org, box_row.client, repo)
            granted = fleet.grant_repo(box_row.id, repo, fleet_token=owned is None)
        except ValueError as exc:
            # Another org's agent (FLOTTA-83): refused by the store, as the
            # control plane refuses it with a 403.
            raise _fail(exc, code=2) from exc
        fleet.add_event("box", box_row.id, "repo_granted", {"repo": granted})
        emit(
            {"box_id": box_row.id, "name": box_row.name, "repos": fleet.repos_for_box(box_row.id)},
            f"{box_row.name} may now use {granted}",
            as_json=as_json,
        )


@repo_app.command("revoke")
def repo_revoke(
    box_id: str = typer.Argument(..., help="Box name or id"),
    repo: str = typer.Argument(..., help="owner/name, or a GitHub URL"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Withdraw a grant.

    Takes effect on the box's next credential request — no redeploy and no
    restart, because the box holds nothing to invalidate.
    """
    from flotta.auth import SCOPE_FLEET_WRITE
    from flotta.store import normalise_repo

    if control_url():
        try:
            slug = normalise_repo(repo)
            body = control_request(
                "DELETE",
                f"/api/boxes/{_operated_ref(box_id)}/repos/{slug}",
                scopes=(SCOPE_FLEET_WRITE,),
            )
        except ValueError as exc:
            raise _fail(exc, code=2) from exc
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
        name = body.get("name") or box_id
        emit(
            {"box_id": body["box_id"], "revoked": body["revoked"], "repos": body["repos"]},
            f"{name} {'no longer uses' if body['revoked'] else 'was not using'} {slug}",
            as_json=as_json,
        )
        return

    with _open_store(store) as fleet:
        box_row = _require_box(fleet, box_id)
        had = fleet.revoke_repo(box_row.id, repo)
        if had:
            fleet.add_event("box", box_row.id, "repo_revoked", {"repo": repo})
        emit(
            {"box_id": box_row.id, "revoked": had, "repos": fleet.repos_for_box(box_row.id)},
            f"{box_row.name} {'no longer uses' if had else 'was not using'} {repo}",
            as_json=as_json,
        )


@repo_app.command("list")
def repo_list(
    box_id: str = typer.Argument(..., help="Box name or id"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Every repository a box may use."""
    from flotta.auth import SCOPE_FLEET_READ

    if control_url():
        try:
            body = control_request(
                "GET", f"/api/boxes/{_operated_ref(box_id)}/repos", scopes=(SCOPE_FLEET_READ,)
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
        repos = body["repos"]
        emit(
            {"box_id": body["box_id"], "name": body.get("name") or box_id, "repos": repos},
            "\n".join(f"  {r}" for r in repos) or "  (none — public repositories only)",
            as_json=as_json,
        )
        return

    with _open_store(store) as fleet:
        box_row = _require_box(fleet, box_id)
        repos = fleet.repos_for_box(box_row.id)
        emit(
            {"box_id": box_row.id, "name": box_row.name, "repos": repos},
            "\n".join(f"  {r}" for r in repos) or "  (none — public repositories only)",
            as_json=as_json,
        )


# -- orgs and clients (M11.7) ----------------------------------------------
#
# Through the fleet API when $FLOTTA_CONTROL_URL is set, as `repo` does: a
# deployed fleet's orgs live in the control plane's Postgres, and a laptop's
# `fleet.db` is not where anyone else will look for them.

org_app = typer.Typer(
    name="org",
    help="Agencies: the orgs on this control plane.",
    no_args_is_help=True,
)
app.add_typer(org_app)

client_app = typer.Typer(
    name="client",
    help="An org's customers. Each owns agents.",
    no_args_is_help=True,
)
app.add_typer(client_app)


def _org_lines(orgs: list[dict[str, Any]]) -> str:
    return (
        "\n".join(f"  {o['id']:<16}  {o.get('status', 'active'):<8}  {o['name']}" for o in orgs)
        or "  (none)"
    )


def _org_view(org: Any) -> dict[str, Any]:
    return {"id": org.id, "name": org.name, "created_at": org.created_at, "status": org.status}


@org_app.command("create")
def org_create(
    org_id: str = typer.Argument(..., help="Its id: part of every address in it, never changed"),
    name: str = typer.Option(..., "--name", help="What people call it"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Add an org. The operator's act; its owner takes it from there.

    Next: `flotta client create <org> <client>`, then hand the owner a token
    with `flotta token mint <who> --org <org> --role owner`.
    """
    from flotta.auth import SCOPE_ORG_ADMIN
    from flotta.store import DuplicateTenantError, InvalidTenantError

    if control_url():
        try:
            org = control_request(
                "POST",
                "/api/orgs",
                scopes=(SCOPE_ORG_ADMIN,),
                body={"id": org_id, "name": name},
            )["org"]
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            try:
                created = fleet.create_org(org_id, name)
            except InvalidTenantError as exc:
                raise _fail(exc, code=2) from exc
            except DuplicateTenantError as exc:
                raise _fail(exc) from exc
            org = _org_view(created)
    emit({"org": org}, f"created org {org['id']} ({org['name']})", as_json=as_json)


@org_app.command("list")
def org_list(
    pending: bool = typer.Option(False, "--pending", help="Only sign-ups waiting for an answer"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Every org — or, with an org's own token, that one."""
    from flotta.auth import SCOPE_FLEET_READ

    status = "pending" if pending else None
    if control_url():
        try:
            path = "/api/orgs?status=pending" if pending else "/api/orgs"
            orgs = control_request("GET", path, scopes=(SCOPE_FLEET_READ,))["orgs"]
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            orgs = [_org_view(o) for o in fleet.list_orgs(status=status)]
    emit({"orgs": orgs}, _org_lines(orgs), as_json=as_json)


def _decide_org(
    org_id: str,
    *,
    approve: bool,
    store: str | None,
    as_json: bool,
    reason: str | None = None,
    starting_cap: bool = False,
) -> None:
    """Decide through the control plane, which tells the org's owners (FLOTTA-143).

    Straight on a store, nobody is told: only the control plane sends mail.
    That path says so rather than leaving the operator to assume otherwise.
    """
    from flotta.auth import SCOPE_ORG_ADMIN
    from flotta.store import InvalidTransitionError

    verb = "approve" if approve else "decline"
    told: int | None
    if control_url():
        try:
            answer = control_request(
                "POST",
                f"/api/orgs/{org_id}/{verb}",
                scopes=(SCOPE_ORG_ADMIN,),
                body=(
                    {"reason": reason}
                    if reason
                    else {"starting_cap": True}
                    if starting_cap
                    else None
                ),
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
        org, told = answer["org"], answer.get("told")
        if told is None:
            note = "its owners' messages went to the control plane's log, not by email"
        else:
            note = f"{told} owner{'' if told == 1 else 's'} told"
    else:
        from flotta.settings import starting_cap_eur_nano

        with _open_store(store) as fleet:
            cap = starting_cap_eur_nano(fleet) if starting_cap else None
            try:
                org = _org_view(
                    fleet.decide_org(
                        org_id, approve=approve, reason=reason, starting_cap_eur_nano=cap, by="cli"
                    )
                )
            except (UnknownEntityError, InvalidTransitionError, FoundingClosedError) as exc:
                raise _fail(exc) from exc
        told = 0
        note = "decided on the store directly, so nobody was emailed; tell its owners yourself"
        typer.echo(f"warning: {note}", err=True)
    emit({"org": org, "told": told}, f"{org['id']} is {org['status']} ({note})", as_json=as_json)


@org_app.command("approve")
def org_approve(
    org_id: str = typer.Argument(..., help="A pending org: `flotta org list --pending`"),
    starting_cap: bool = typer.Option(
        False, "--starting-cap", help="Approve it with the starting cap on model spend"
    ),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Let a signed-up org create agents. The operator's act, and final.

    `--starting-cap` gives it the model budget a self-serve approval by billing
    always comes with (FLOTTA-185): `FLOTTA_STARTING_CAP_EUR` a month, pausing
    at the limit, until `flotta org lift-cap`.
    """
    _decide_org(org_id, approve=True, store=store, as_json=as_json, starting_cap=starting_cap)


@org_app.command("lift-cap")
def org_lift_cap(
    org_id: str = typer.Argument(..., help="The org whose starting cap to lift"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Lift an org's starting cap (FLOTTA-185). Its own budgets stay."""
    from flotta.auth import SCOPE_ORG_ADMIN
    from flotta.store import UnknownEntityError

    if control_url():
        try:
            view = control_request(
                "DELETE", f"/api/orgs/{org_id}/starting-cap", scopes=(SCOPE_ORG_ADMIN,)
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            if fleet.get_org(org_id) is None:
                raise _fail(UnknownEntityError(f"no org with id {org_id!r}"))
            view = {"org": org_id, "lifted": fleet.lift_starting_cap(org_id, by="cli")}
    line = (
        f"the starting cap of {org_id} is lifted"
        if view["lifted"]
        else f"{org_id} has no starting cap; nothing changed"
    )
    emit(view, line, as_json=as_json)


@org_app.command("ceiling")
def org_ceiling(
    org_id: str = typer.Argument(..., help="The org whose spend ceiling to read or set"),
    eur: str | None = typer.Option(
        None, "--eur", help="Set it: euros of model spend per billing period"
    ),
    none: bool = typer.Option(False, "--none", help="Set no ceiling: unlimited"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Read or set an org's spend ceiling (FLOTTA-241).

    What it may owe in model spend on the fleet's keys between invoices; at it,
    its agents pause until the billing period renews or the ceiling is raised.
    """
    from flotta.auth import SCOPE_ORG_ADMIN
    from flotta.budgets import billing_window, eur_text, parse_limit, standing
    from flotta.store import InvalidBudgetError, UnknownEntityError, ceiling_budget

    if eur is not None and none:
        raise _fail(ValueError("--eur and --none are two different ceilings; give one"))
    setting = eur is not None or none
    if control_url():
        try:
            path = f"/api/orgs/{org_id}/spend-ceiling"
            view = (
                control_request(
                    "PUT",
                    path,
                    scopes=(SCOPE_ORG_ADMIN,),
                    body={"limit_eur": None if none else eur},
                )
                if setting
                else control_request("GET", path, scopes=(SCOPE_ORG_ADMIN,))
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            org = fleet.get_org(org_id)
            if org is None:
                raise _fail(UnknownEntityError(f"no org with id {org_id!r}"))
            if setting:
                try:
                    nano = None if none else parse_limit(eur)
                    org = fleet.set_spend_ceiling(org_id, nano, by="cli")
                except InvalidBudgetError as exc:
                    raise _fail(exc) from exc
            now = datetime.now(UTC)
            since, resets = billing_window(org, now)
            ceiling = ceiling_budget(org)
            spent = (
                standing(fleet, ceiling, now).spent_nano
                if ceiling is not None
                else fleet.spend(org=org_id, since=since, key_scope="fleet").eur_nano
            )
            view = {
                "org": org_id,
                "limit_eur": eur_text(ceiling.limit_eur_nano) if ceiling else None,
                "decided": org.spend_ceiling_set_at is not None,
                "spent_eur": eur_text(spent),
                "since": since.isoformat(),
                "resets_at": resets.isoformat(),
            }
    limit = view["limit_eur"]
    line = (
        f"{org_id}: EUR {view['spent_eur']} of a EUR {limit} ceiling this billing period"
        if limit is not None
        else f"{org_id}: no spend ceiling; EUR {view['spent_eur']} this billing period"
    )
    emit(view, line, as_json=as_json)


@org_app.command("close")
def org_close(
    org_id: str = typer.Argument(..., help="The org to close"),
    confirm: str = typer.Option(
        ..., "--confirm", help="The org's id again: closing destroys its agents at once"
    ),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Close an org (FLOTTA-224): its people signed out, its agents destroyed.

    Everything else of it is deleted FLOTTA_CLOSED_RETENTION_DAYS later (30 by
    default) by the control plane's sweep; until then `flotta org reopen` undoes
    it. On the hosted product, cancel its subscription first, or close it from HQ.
    """
    from dataclasses import asdict

    from flotta.auth import SCOPE_FLEET_WRITE, SCOPE_ORG_ADMIN
    from flotta.store import InvalidTransitionError, UnknownEntityError

    if confirm != org_id:
        raise _fail(ValueError(f"--confirm must be the org's id, {org_id!r}"))
    if control_url():
        try:
            answer = control_request(
                "POST",
                f"/api/orgs/{org_id}/close",
                scopes=(SCOPE_ORG_ADMIN, SCOPE_FLEET_WRITE),
                body={"confirm": confirm},
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
        view = answer["org"]
    else:
        from flotta.provision import close_org_agents, purge_after

        with _open_store(store) as fleet:
            try:
                org, _changed = fleet.close_org(org_id, by="operator")
            except (UnknownEntityError, InvalidTransitionError) as exc:
                raise _fail(exc) from exc
            close_org_agents(fleet, org_id=org_id)
            view = {**asdict(org), "purge_after": purge_after(fleet, org)}
    emit(
        view, f"{org_id}: closed; its data is deleted after {view['purge_after']}", as_json=as_json
    )


@org_app.command("reopen")
def org_reopen(
    org_id: str = typer.Argument(..., help="A closed org whose data isn't deleted yet"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Undo a close before the purge (FLOTTA-224): the org comes back suspended,
    with its agents gone. Resume it, or let its owner choose a plan."""
    from dataclasses import asdict

    from flotta.auth import SCOPE_ORG_ADMIN
    from flotta.store import InvalidTransitionError, UnknownEntityError

    if control_url():
        try:
            view = control_request("POST", f"/api/orgs/{org_id}/reopen", scopes=(SCOPE_ORG_ADMIN,))[
                "org"
            ]
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            try:
                view = asdict(fleet.reopen_org(org_id))
            except (UnknownEntityError, InvalidTransitionError) as exc:
                raise _fail(exc) from exc
    emit(view, f"{org_id}: reopened, suspended until resumed", as_json=as_json)


@org_app.command("custom-images")
def org_custom_images(
    org_id: str = typer.Argument(..., help="The org"),
    state: str = typer.Argument(..., help="on or off"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Let an org create agents from its own images, or stop (M17). The operator's.

    Off destroys nothing: agents it has keep their images, and the next is refused.
    """
    from dataclasses import asdict

    from flotta.auth import SCOPE_ORG_ADMIN
    from flotta.store import UnknownEntityError

    if state not in ("on", "off"):
        raise typer.BadParameter("on or off")
    on = state == "on"
    if control_url():
        try:
            view = control_request(
                "PUT",
                f"/api/orgs/{org_id}/custom-images",
                scopes=(SCOPE_ORG_ADMIN,),
                body={"on": on},
            )["org"]
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            try:
                view = asdict(fleet.set_org_custom_images(org_id, on))
            except UnknownEntityError as exc:
                raise _fail(exc) from exc
    emit(view, f"{org_id}: custom images {state}", as_json=as_json)


@org_app.command("decline")
def org_decline(
    org_id: str = typer.Argument(..., help="A pending org: `flotta org list --pending`"),
    reason: str | None = typer.Option(
        None, "--reason", help="Why, in your words: sent to its owners and kept on the org"
    ),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Refuse a signed-up org: it keeps its sign-in and never creates an agent."""
    _decide_org(org_id, approve=False, store=store, as_json=as_json, reason=reason)


def _limit_arg(raw: str | None, kind: str) -> tuple[bool, int | None]:
    """`--clients 5` is five, `--clients none` is unlimited; absent is unchanged."""
    if raw is None:
        return False, None
    if raw.strip().lower() in ("none", "unlimited"):
        return True, None
    if not raw.strip().isdigit():
        typer.secho(f"--{kind} is a whole number from 0, or none", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    return True, int(raw)


def _limits_lines(view: dict[str, Any]) -> str:
    from flotta.auth import DEFAULT_ORG

    lines = []
    org = view.get("org")
    for kind in ("clients", "seats", "agents", "embeds"):
        if kind not in view["limits"]:
            continue
        limit = view["limits"][kind]
        held = view["counts"][kind]
        if limit is None and kind == "embeds" and org != DEFAULT_ORG:
            # Unlike the others, an unset embeds limit allows none (FLOTTA-288).
            shown = f"{held}, none allowed until a limit is set"
        else:
            shown = f"{held}, unlimited" if limit is None else f"{held} of {limit}"
        over = "  (over the limit: nothing is taken away; the next is refused)"
        lines.append(f"  {kind:<8} {shown}{over if view['over'][kind] else ''}")
    return "\n".join(lines)


@org_app.command("limits")
def org_limits(
    org_id: str = typer.Argument(..., help="Whose limits"),
    clients: str | None = typer.Option(None, "--clients", help="How many clients, or none"),
    seats: str | None = typer.Option(
        None, "--seats", help="How many owners and members, or none; a client's people are free"
    ),
    agents: str | None = typer.Option(
        None, "--agents", help="How many agents not torn down, or none"
    ),
    embeds: str | None = typer.Option(
        None,
        "--embeds",
        help="How many website embeds turned on; none (the default) allows no embed",
    ),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Show an org's limits, or set them (FLOTTA-183). Setting is the operator's act.

    A limit below what the org already holds takes nothing away: it refuses the
    next one. On the hosted product its billing sets these from the org's plan.
    """
    from flotta.auth import SCOPE_FLEET_READ, SCOPE_ORG_ADMIN
    from flotta.store import LIMIT_KINDS, InvalidTenantError, UnknownEntityError

    wanted: dict[str, int | None] = {}
    for kind, raw in (
        ("clients", clients),
        ("seats", seats),
        ("agents", agents),
        ("embeds", embeds),
    ):
        given, value = _limit_arg(raw, kind)
        if given:
            wanted[kind] = value
    if control_url():
        try:
            if wanted:
                view = control_request(
                    "PUT", f"/api/orgs/{org_id}/limits", scopes=(SCOPE_ORG_ADMIN,), body=wanted
                )
            else:
                view = control_request(
                    "GET", f"/api/orgs/{org_id}/limits", scopes=(SCOPE_FLEET_READ,)
                )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            try:
                org = fleet.set_org_limits(org_id, wanted) if wanted else fleet.get_org(org_id)
            except InvalidTenantError as exc:
                raise _fail(exc, code=2) from exc
            except UnknownEntityError as exc:
                raise _fail(exc) from exc
            if org is None:
                raise _fail(UnknownEntityError(f"no org with id {org_id!r}"))
            counts = fleet.org_counts(org_id)
        limits = {kind: org.limit(kind) for kind in LIMIT_KINDS}
        view = {
            "org": org_id,
            "limits": limits,
            "counts": counts,
            "over": {k: limits[k] is not None and counts[k] > limits[k] for k in LIMIT_KINDS},
        }
    emit(view, f"limits of org {org_id}:\n{_limits_lines(view)}", as_json=as_json)


@org_app.command("suspend")
def org_suspend(
    org_id: str = typer.Argument(..., help="The org to suspend"),
    reason: str | None = typer.Option(None, "--reason", help="Why, kept and sent to its owners"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Suspend an active org (FLOTTA-184): nothing of it runs or is created.

    Its data and sign-in are kept, and `flotta org resume` restores it. Through
    the control plane, its owners are emailed; against a local store they are
    not, and its running agents are put to sleep from here.
    """
    _org_suspension(org_id, suspend=True, reason=reason, store=store, as_json=as_json)


@org_app.command("resume")
def org_resume(
    org_id: str = typer.Argument(..., help="The org to resume"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Resume a suspended org. Wakes nothing: its agents wake when next addressed."""
    _org_suspension(org_id, suspend=False, reason=None, store=store, as_json=as_json)


def _org_suspension(
    org_id: str, *, suspend: bool, reason: str | None, store: str | None, as_json: bool
) -> None:
    from dataclasses import asdict

    from flotta.auth import SCOPE_ORG_ADMIN
    from flotta.store import InvalidTransitionError, UnknownEntityError

    verb = "suspend" if suspend else "resume"
    if control_url():
        try:
            view = control_request(
                "POST",
                f"/api/orgs/{org_id}/{verb}",
                scopes=(SCOPE_ORG_ADMIN,),
                body={"reason": reason} if suspend and reason else {},
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        from flotta.provision import sleep_suspended_orgs

        with _open_store(store) as fleet:
            try:
                if suspend:
                    org, changed = fleet.suspend_org(org_id, reason=reason, by="cli")
                else:
                    org, changed = fleet.resume_org(org_id, by="cli")
            except (UnknownEntityError, InvalidTransitionError) as exc:
                raise _fail(exc) from exc
            if suspend and changed:
                sleep_suspended_orgs(fleet, org_id=org_id)
        view = {"org": asdict(org), "changed": changed, "told": None}
    state = "suspended" if suspend else "active"
    line = (
        f"org {org_id} is {state}"
        if view["changed"]
        else f"org {org_id} was already {state}; nothing changed"
    )
    emit(view, line, as_json=as_json)


@client_app.command("create")
def client_create(
    org_id: str = typer.Argument(..., help="The org it belongs to"),
    client_id: str = typer.Argument(..., help="Its id: part of its agents' addresses"),
    name: str = typer.Option(..., "--name", help="What people call it"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Add one of an org's customers. The operator, or the org's owner."""
    from flotta.auth import SCOPE_ORG_ADMIN
    from flotta.store import DuplicateTenantError, InvalidTenantError, UnknownEntityError

    if control_url():
        try:
            client = control_request(
                "POST",
                f"/api/orgs/{org_id}/clients",
                scopes=(SCOPE_ORG_ADMIN,),
                body={"id": client_id, "name": name},
            )["client"]
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            try:
                created = fleet.create_client(org_id, client_id, name)
            except InvalidTenantError as exc:
                raise _fail(exc, code=2) from exc
            except (DuplicateTenantError, UnknownEntityError, LimitReachedError) as exc:
                raise _fail(exc) from exc
            client = {
                "org": created.org,
                "id": created.id,
                "name": created.name,
                "created_at": created.created_at,
            }
    emit(
        {"client": client},
        f"created client {client['id']} ({client['name']}) in org {client['org']}",
        as_json=as_json,
    )


@client_app.command("list")
def client_list(
    org_id: str = typer.Argument(..., help="Whose clients"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """An org's clients."""
    from flotta.auth import SCOPE_FLEET_READ

    if control_url():
        try:
            clients = control_request(
                "GET", f"/api/orgs/{org_id}/clients", scopes=(SCOPE_FLEET_READ,)
            )["clients"]
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            if fleet.get_org(org_id) is None:
                raise _fail(Exception(f"no org {org_id!r}"))
            clients = [
                {"org": c.org, "id": c.id, "name": c.name, "created_at": c.created_at}
                for c in fleet.list_clients(org_id)
            ]
    emit({"org": org_id, "clients": clients}, _org_lines(clients), as_json=as_json)


# -- people (M12.3) -----------------------------------------------------------
#
# The operator's way to put the first people on a fleet, starting with
# themselves. After that, people sign in by emailed link (`POST /api/auth/link`)
# and an org's owner invites their own team (M12.4).

user_app = typer.Typer(
    name="user",
    help="People who sign in: an account per address, a role per org.",
    no_args_is_help=True,
)
app.add_typer(user_app)


@user_app.command("add")
def user_add(
    email: str = typer.Argument(..., help="Their address: where sign-in links go"),
    role: str = typer.Option(..., "--role", help="owner | member | client_viewer | client_user"),
    org_id: str = typer.Option("default", "--org", help="Which org; the default is yours"),
    client: str | None = typer.Option(None, "--client", help="The client a viewer sees"),
    name: str | None = typer.Option(None, "--name", help="What to call them"),
    store: str | None = StoreOpt,
    as_json: bool = JsonOpt,
) -> None:
    """Give a person a role in an org, making their account if there is none.

    The first operator is `flotta user add you@example.com --role owner`: an
    owner of the default org. They then sign in with a link sent to that
    address. Through the fleet API when $FLOTTA_CONTROL_URL is set.
    """
    from flotta.auth import SCOPE_ORG_ADMIN
    from flotta.store import DuplicateMembershipError, InvalidAccountError, UnknownEntityError

    if control_url():
        try:
            added = control_request(
                "POST",
                "/api/users",
                scopes=(SCOPE_ORG_ADMIN,),
                body={"email": email, "org": org_id, "role": role, "client": client, "name": name},
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        with _open_store(store) as fleet:
            try:
                user, membership, created = fleet.add_person(
                    email, org_id, role, client_id=client, name=name
                )
            except InvalidAccountError as exc:
                raise _fail(exc, code=2) from exc
            except (UnknownEntityError, DuplicateMembershipError, LimitReachedError) as exc:
                raise _fail(exc) from exc
        added = {
            "user": {"id": user.id, "email": user.email, "name": user.name},
            "membership": {
                "org": membership.org,
                "client": membership.client,
                "role": membership.role,
            },
            "created": created,
        }
    m = added["membership"]
    where = f"org {m['org']}" + (f", client {m['client']}" if m["client"] else "")
    verb = "added" if added["created"] else "gave existing account"
    emit(added, f"{verb} {added['user']['email']} as {m['role']} in {where}", as_json=as_json)


# -- schema migrations (M11) -----------------------------------------------

db_app = typer.Typer(
    name="db",
    help="The fleet store's schema: which migrations it has.",
    no_args_is_help=True,
)
app.add_typer(db_app)


def _store_label(target: str) -> str:
    """Where the store is, for a human — never a Postgres password."""
    from flotta import db as _db

    return _db.describe_url(target) if _db.is_postgres_url(target) else str(Path(target).resolve())


def _warn_if_local(target: str) -> None:
    """Say so when a deployed fleet exists and this is not its store.

    `flotta db` reads the store directly — the fleet API has no migrations
    endpoint, and should not: applying them is the control plane's own open.
    With `$FLOTTA_CONTROL_URL` set, "up to date" about a laptop's `fleet.db`
    reads as a statement about production.
    """
    from flotta import db as _db

    if control_url() and not _db.is_postgres_url(target):
        typer.secho(
            f"note: this is the local store, not the fleet at {control_url()}. "
            "Set FLOTTA_DATABASE_URL to read that one.",
            fg=typer.colors.YELLOW,
            err=True,
        )


def _migration_lines(lines: list[Any]) -> str:
    if not lines:
        return "  (this build has no migrations)"
    out = []
    for line in lines:
        state = line.applied_at or "pending"
        note = "" if line.known else "  (not in this build — a newer one applied it)"
        if line.conflict:
            note = f"  CONFLICT: this store applied {line.version} as {line.recorded_as!r}"
        out.append(f"  {line.version:>3}  {line.name:<44}  {state}{note}")
    return "\n".join(out)


@db_app.command("status")
def db_status(store: str | None = StoreOpt, as_json: bool = JsonOpt) -> None:
    """Which migrations the store has applied and which are pending. Changes nothing.

    Reads the ledger directly rather than opening the store the usual way,
    because opening it *applies* whatever is pending — a status that ran the
    migrations it was asked about could only ever say "none pending".
    """
    from flotta import db as _db
    from flotta import migrations

    target = store_target(store)
    _warn_if_local(target)
    postgres = _db.is_postgres_url(target)
    if not postgres and not Path(target).exists():
        missing = f"no fleet-state store at {Path(target).resolve()}"
        typer.secho(missing, fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    try:
        conn = _db.connect(target)
    except _db.DatabaseError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    try:
        exists = (
            "SELECT to_regclass('schema_migrations') AS name"
            if postgres
            else "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'schema_migrations'"
        )
        row = conn.execute(exists).fetchone()
        ledger = bool(row and row["name"])
        if ledger:
            lines = migrations.status(conn)
        else:
            # A store from before M11: nothing recorded, and every migration
            # this build has is pending.
            lines = [migrations.Status(m.version, m.name, None) for m in migrations.MIGRATIONS]
    finally:
        conn.close()

    pending = [line.version for line in lines if line.applied_at is None]
    conflicts = [line.version for line in lines if line.conflict]
    label = _store_label(target)
    if conflicts:
        # Not "up to date": every ordinary open of this store refuses it.
        summary = (
            f"conflict at {', '.join(map(str, conflicts))}: two changes took the same "
            "migration number, and this build will refuse to open the store. Renumber "
            "the one that has not been released."
        )
    elif pending:
        summary = (
            f"{len(pending)} pending — applied at the next open, or now with `flotta db migrate`"
        )
    else:
        summary = "up to date"
    if not ledger:
        summary += " (no ledger yet: this store predates migrations; the next open adds one)"
    emit(
        {
            "store": label,
            "ledger": ledger,
            "migrations": [line.as_dict() for line in lines],
            "pending": pending,
            "conflicts": conflicts,
        },
        f"store: {label}\n{_migration_lines(lines)}\n{summary}",
        as_json=as_json,
    )
    if conflicts:
        raise typer.Exit(code=2)


@db_app.command("migrate")
def db_migrate(store: str | None = StoreOpt, as_json: bool = JsonOpt) -> None:
    """Apply pending migrations now, and say which.

    Opening the store applies them anyway — every command and every control-
    plane request does — so this is for doing it on purpose: against the
    production database before a deploy, or to see it happen.
    """
    from flotta import migrations

    _warn_if_local(store_target(store))
    with _open_store(store) as fleet:
        applied = fleet.migrations_applied
        lines = migrations.status(fleet._conn)
    label = _store_label(store_target(store))
    summary = f"applied {', '.join(str(v) for v in applied)}" if applied else "nothing to apply"
    emit(
        {
            "store": label,
            "applied": applied,
            "migrations": [line.as_dict() for line in lines],
        },
        f"store: {label}\n{_migration_lines(lines)}\n{summary}",
        as_json=as_json,
    )


# -- colleagues (M7) -------------------------------------------------------

peer_app = typer.Typer(
    name="peer",
    help="Which agents an agent may ask. Everyone, unless you block one.",
    no_args_is_help=True,
)
app.add_typer(peer_app)


def _peer_lines(peers: list[dict[str, Any]]) -> str:
    def one(peer: dict[str, Any]) -> str:
        said = " — ".join(
            part for part in (peer.get("display_name") or "", peer.get("description") or "") if part
        )
        return f"  {peer['name']}" + (f"  ({said})" if said else "")

    return "\n".join(one(p) for p in peers) or "  (none)"


def _needs_control_plane() -> None:
    # No store-first path: the list means nothing without the control plane
    # that carries the messages and enforces it.
    if not control_url():
        raise _fail(
            ControlPlaneError(
                "agents message each other through the control plane, so this needs "
                "$FLOTTA_CONTROL_URL set."
            ),
            code=2,
        )


def _colleagues_text(body: dict[str, Any]) -> str:
    text = "may ask:\n" + _peer_lines(body["peers"])
    if body.get("blocked"):
        text += "\nblocked:\n" + _peer_lines(body["blocked"])
    return text


@peer_app.command("block")
def peer_block(
    box_id: str = typer.Argument(..., help="Box name or id — the one that would ask"),
    peer: str = typer.Argument(..., help="Box name or id it may no longer ask"),
    as_json: bool = JsonOpt,
) -> None:
    """Stop one agent asking another.

    Every agent may ask every other by default. This is the exception, and it
    is **one way**: `block eng-a eng-b` stops eng-a asking eng-b and nothing
    else. Takes effect on the next message, with no restart.
    """
    from flotta.auth import SCOPE_FLEET_WRITE

    _needs_control_plane()
    try:
        box = _remote_box(box_id)
        body = control_request(
            "POST",
            f"/api/boxes/{box['id']}/peer-blocks",
            scopes=(SCOPE_FLEET_WRITE,),
            body={"peer": peer},
            org=box.get("org"),
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    emit(body, f"{box['name']} may no longer ask {peer}", as_json=as_json)


@peer_app.command("allow")
def peer_allow(
    box_id: str = typer.Argument(..., help="Box name or id"),
    peer: str = typer.Argument(..., help="Box name or id it may ask again"),
    as_json: bool = JsonOpt,
) -> None:
    """Lift a block. Takes effect on the next message."""
    from flotta.auth import SCOPE_FLEET_WRITE

    _needs_control_plane()
    try:
        box = _remote_box(box_id)
        body = control_request(
            "DELETE",
            f"/api/boxes/{box['id']}/peer-blocks/{peer}",
            scopes=(SCOPE_FLEET_WRITE,),
            org=box.get("org"),
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    emit(body, f"{box['name']} may ask {peer} again", as_json=as_json)


@peer_app.command("list")
def peer_list(
    box_id: str = typer.Argument(..., help="Box name or id"),
    as_json: bool = JsonOpt,
) -> None:
    """Who this agent may ask, and who it has been stopped from asking."""
    from flotta.auth import SCOPE_FLEET_READ

    _needs_control_plane()
    try:
        box = _remote_box(box_id)
        body = control_request(
            "GET", f"/api/boxes/{box['id']}/peers", scopes=(SCOPE_FLEET_READ,), org=box.get("org")
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    emit(body, _colleagues_text(body), as_json=as_json)


# -- models (FLOTTA-39) -----------------------------------------------------

model_app = typer.Typer(
    name="model",
    help="Which model an agent runs. The fleet's, unless you set its own.",
    no_args_is_help=True,
)
app.add_typer(model_app)


def _set_model(box_id: str, model: str | None, as_json: bool) -> None:
    from flotta.auth import SCOPE_FLEET_WRITE

    if not control_url():
        raise _fail(
            ControlPlaneError(
                "changing a model writes to the agent's own machine, which only the "
                "control plane can reach. Set $FLOTTA_CONTROL_URL."
            ),
            code=2,
        )
    try:
        box = _remote_box(box_id)
        body = control_request(
            "PUT",
            f"/api/boxes/{box['id']}/model",
            scopes=(SCOPE_FLEET_WRITE,),
            body={"model": model},
            # A control plane from before FLOTTA-99 answers after the restart.
            timeout_s=180.0,
            org=box.get("org"),
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    whose = "its own" if body["source"] == "agent" else "the fleet default"
    if body.get("started"):
        # Accepted, not done: the restart happens on the control plane's
        # thread, and saying "now runs" here would be the lie FLOTTA-99 fixed.
        emit(
            body,
            f"{body['name']} is switching to {body['model']} ({whose}). A running agent "
            "restarts to take it; its timeline says how it went.",
            as_json=as_json,
        )
        return
    emit(body, f"{body['name']} now runs {body['model']} ({whose})", as_json=as_json)


def _move_provider(box_id: str, method: str, as_json: bool) -> None:
    from flotta.auth import SCOPE_FLEET_WRITE

    if not control_url():
        raise _fail(
            ControlPlaneError(
                "this writes to the agent's own machine, which only the control plane can "
                "reach. Set $FLOTTA_CONTROL_URL."
            ),
            code=2,
        )
    try:
        body = control_request(
            method,
            f"/api/boxes/{_operated_ref(box_id)}/gateway",
            scopes=(SCOPE_FLEET_WRITE,),
            timeout_s=180.0,
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    emit(
        body,
        f"{body['name']} is moving. A running agent restarts twice; its timeline says how it went.",
        as_json=as_json,
    )


@model_app.command("gateway")
def model_gateway(
    box_id: str = typer.Argument(..., help="Box name or id"),
    as_json: bool = JsonOpt,
) -> None:
    """Move an agent onto the model gateway, and take the fleet's key off it.

    Operator only. Measure one agent before moving the rest: `flotta model direct`
    is the way back.
    """
    _move_provider(box_id, "POST", as_json)


@model_app.command("direct")
def model_direct(
    box_id: str = typer.Argument(..., help="Box name or id"),
    as_json: bool = JsonOpt,
) -> None:
    """Put an agent back on the provider directly, with the fleet's key."""
    _move_provider(box_id, "DELETE", as_json)


@model_app.command("set")
def model_set(
    box_id: str = typer.Argument(..., help="Box name or id"),
    model: str = typer.Argument(..., help="Model id, e.g. anthropic/claude-sonnet-4.5"),
    as_json: bool = JsonOpt,
) -> None:
    """Give an agent its own model.

    A running agent restarts to take it; a sleeping one stays asleep and takes
    it when it next wakes. Its memory is not touched.
    """
    _set_model(box_id, model, as_json)


@model_app.command("reset")
def model_reset(
    box_id: str = typer.Argument(..., help="Box name or id"),
    as_json: bool = JsonOpt,
) -> None:
    """Put an agent back on the fleet's model."""
    _set_model(box_id, None, as_json)


prices_app = typer.Typer(
    name="prices",
    help="What models cost, which the meter prices calls with.",
    no_args_is_help=True,
)
app.add_typer(prices_app)


@prices_app.command("refresh")
def prices_refresh(store: str | None = StoreOpt, as_json: bool = JsonOpt) -> None:
    """Bring the prices up to date with OpenRouter's catalogue.

    Costs already recorded do not change. Through the fleet API when
    $FLOTTA_CONTROL_URL is set, since that is where the deployed prices live.
    """
    from flotta.auth import SCOPE_FLEET_WRITE
    from flotta.model_catalog import CatalogueUnavailable, fetch_prices

    if control_url():
        try:
            body = control_request(
                "POST",
                "/api/prices/refresh",
                scopes=(SCOPE_FLEET_WRITE,),
                timeout_s=60.0,
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
    else:
        try:
            prices, skipped = fetch_prices()
        except CatalogueUnavailable as exc:
            raise _fail(exc) from exc
        with _open_store(store) as fleet:
            changed = fleet.refresh_prices(prices)
        body = {"models": len(prices), "changed": changed, "skipped": skipped}
    line = f"{body['models']} models priced, {body['changed']} changed"
    if body["skipped"]:
        line += f"; no price for {', '.join(body['skipped'])}"
    emit(body, line, as_json=as_json)


# -- commit author (FLOTTA-105, task 108) ------------------------------------

author_app = typer.Typer(
    name="author",
    help="Whose name goes on an agent's commits.",
    no_args_is_help=True,
)
app.add_typer(author_app)


@author_app.command("refresh")
def author_refresh(
    box_id: str = typer.Argument(..., help="Box name or id"),
    as_json: bool = JsonOpt,
) -> None:
    """Re-decide whose name goes on an agent's commits, and write it to its machine.

    The author is chosen when an agent is created: the person who connected
    the GitHub account its client (or its agency) uses, else the owner of the
    fleet's PAT. Connecting, reconnecting or disconnecting an account refreshes
    every agent of that scope by itself; this is for the rest, such as a PAT
    that changed hands or an agent from before FLOTTA-105.

    Asks the control plane, which knows where each agent lives. A sleeping
    agent stays asleep; a running one restarts to pick the name up, and one
    whose machine already says so is left alone.
    """
    from flotta.auth import SCOPE_FLEET_WRITE

    if not control_url():
        raise _fail(
            ControlPlaneError(
                "the author is written to the agent's own machine, which only the "
                "control plane can reach. Set $FLOTTA_CONTROL_URL."
            ),
            code=2,
        )
    try:
        body = control_request(
            "POST",
            f"/api/boxes/{_operated_ref(box_id)}/author",
            scopes=(SCOPE_FLEET_WRITE,),
            # A running agent restarts before this answers.
            timeout_s=300.0,
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    name = body.get("name") or box_id
    login = body.get("login")
    if not body.get("changed"):
        said = (
            f"already authored as {login}"
            if login
            else "already commits as itself: nobody is named"
        )
    elif login:
        said = f"commits are now authored as {login} <{body.get('email')}>"
    else:
        said = "commits as itself again: nobody is named for its repositories"
    emit(body, f"{name}  {said}", as_json=as_json)


# -- tokens (M5) ------------------------------------------------------------

token_app = typer.Typer(
    name="token",
    help="Signing keys and scoped access tokens for the control plane.",
    no_args_is_help=True,
)
app.add_typer(token_app)


@token_app.command("key")
def token_key() -> None:
    """Generate a signing key. Print it once; it is never stored.

    Not written to `.env` automatically, on purpose. Writing a secret into a
    file on the user's behalf makes it ambiguous where the real one lives —
    and the same value has to be set wherever the control plane runs, which is
    usually somewhere else entirely.
    """
    from flotta.auth import SIGNING_KEY_ENV, generate_signing_key

    key = generate_signing_key()
    typer.echo(f"{SIGNING_KEY_ENV}={key}")
    typer.secho(
        "\nPut this in .env, and set the same value wherever the control plane runs.\n"
        "Rotating it revokes every token that was minted with it — which is how\n"
        "revocation works here, so keep token lifetimes short.",
        fg=typer.colors.BRIGHT_BLACK,
        err=True,
    )


@token_app.command("mint")
def token_mint(
    subject: str = typer.Argument(..., help="Who this token is for, e.g. dashboard"),
    scope: list[str] = ScopeOpt,
    role: str | None = typer.Option(
        None,
        "--role",
        help="owner | member | client_viewer | client_user — a person's scopes, by role",
    ),
    org: str | None = typer.Option(None, "--org", help="The org it acts in [default org]"),
    client: str | None = typer.Option(None, "--client", help="Confine it to one client"),
    days: int = typer.Option(30, "--days", help="Lifetime in days"),
    as_json: bool = JsonOpt,
) -> None:
    """Mint a token: by `--scope` for a machine or a tool, by `--role` for a person.

    Scopes are named explicitly rather than defaulted: the point of the split
    is that a dashboard carries `fleet:read` and nothing else, and a default
    that granted more would quietly undo it. A role is the same list, chosen
    for what a person in an org may do (M11.7).

    **By role, with `$FLOTTA_CONTROL_URL` set, the control plane mints it**,
    checking that the org and client exist and that the caller administers the
    org — which is how an agency's owner, holding no signing key, mints for its
    own people. By scope, it is always minted here, from the signing key.
    """
    from flotta.auth import DEFAULT_ORG, SCOPE_ORG_ADMIN, SCOPES, AuthError, mint, scopes_for_role

    if bool(scope) == bool(role):
        typer.secho(
            "name a --role (owner, member, client_viewer, client_user) "
            "or at least one --scope, not both. "
            f"Known scopes: {', '.join(sorted(SCOPES))}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    if role and control_url():
        try:
            minted = control_request(
                "POST",
                f"/api/orgs/{org or DEFAULT_ORG}/tokens",
                scopes=(SCOPE_ORG_ADMIN,),
                body={"subject": subject, "role": role, "client": client, "days": days},
            )
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
        value = minted["token"]
    else:
        try:
            scopes = scopes_for_role(role, client=client) if role else frozenset(scope)
            value = mint(
                subject=subject,
                scopes=scopes,
                ttl_s=days * 24 * 3600,
                # The default org's tokens carry no org claim, as they always have.
                org=None if org in (None, DEFAULT_ORG) else org,
                client=client,
            )
        except AuthError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc

    from flotta.auth import verify

    try:
        claims = verify(value)
    except AuthError:
        # Minted by a control plane whose key this machine does not hold —
        # an owner's laptop. The response is the answer; nothing to check.
        claims = None
    tenancy = {"org": org or DEFAULT_ORG, "client": client}
    if as_json:
        emit(
            {
                "token": value,
                "subject": subject,
                **tenancy,
                "role": role,
                "scopes": sorted(claims.scopes) if claims else minted["scopes"],
                "expires_at": claims.expires_at if claims else minted["expires_at"],
            },
            "",
            as_json=True,
        )
        return
    typer.echo(value)
    what = role or ", ".join(sorted(scope))
    where = f" · org {tenancy['org']}" + (f" · client {client}" if client else "")
    typer.secho(
        f"\n{subject} · {what}{where} · expires in {days}d\n"
        "Shown once. Store it like a password; anyone holding it has these scopes.",
        fg=typer.colors.BRIGHT_BLACK,
        err=True,
    )


@token_app.command("rotate")
def token_rotate(
    box_id: str = typer.Argument(..., help="Box name or id"),
    as_json: bool = JsonOpt,
) -> None:
    """Give an agent a fresh identity token, on its own machine.

    Asks the control plane, which knows where each agent lives. This replaced
    a recipe that wrote the token to whichever Fly app `.env` named — the
    image-build app, on a per-agent fleet — so it silently rotated nothing.

    A sleeping agent stays asleep; a running one restarts to pick the token
    up. The previous token stays valid until it expires.
    """
    from datetime import UTC, datetime

    from flotta.auth import SCOPE_FLEET_WRITE

    if not control_url():
        raise _fail(
            ControlPlaneError(
                "rotating an identity writes to the agent's own machine, which only the "
                "control plane can reach. Set $FLOTTA_CONTROL_URL."
            ),
            code=2,
        )
    try:
        box = _remote_box(box_id)
        body = control_request(
            "POST",
            f"/api/boxes/{box['id']}/identity",
            scopes=(SCOPE_FLEET_WRITE,),
            # A running agent restarts before this answers.
            timeout_s=180.0,
            org=box.get("org"),
        )
    except ControlPlaneError as exc:
        raise _fail(exc) from exc
    expires = datetime.fromtimestamp(body["expires_at"], UTC).strftime("%Y-%m-%d")
    # `own_password` is absent from a control plane older than FLOTTA-96.
    password = " and its own password" if body.get("own_password") else ""
    emit(
        body,
        f"{body['name']} has a new identity ({', '.join(body['scopes'])}){password}, "
        f"valid until {expires}",
        as_json=as_json,
    )


@token_app.command("box")
def token_box(
    box_id: str = typer.Argument(..., help="Box name or id"),
    days: int = typer.Option(90, "--days", help="Lifetime in days"),
    store: str | None = StoreOpt,
) -> None:
    """Mint a box's own identity, as an env block to load onto the machine.

    **Rotation.** A box created by `flotta create` already has an identity —
    `create_box` mints and injects one, so nothing has to be run afterwards.
    This is for renewing an identity that is expiring, moving a box to a new
    control plane, or fixing one that predates all of this.

    90 days by default, matching `provision.BOX_TOKEN_TTL_S`: longer than a
    person's token because a box is unattended, and an expiry there stops a
    capability working while nobody is watching.

    Four values, not one, because a token alone is not an identity: the box has
    to know which box it is (`FLOTTA_BOX_ID` — it is in the credential URL, not
    in the token) and what to sign commits as (`FLOTTA_BOX_NAME`).

    The token carries `git:credential` and `box:peer`, and its subject is
    `box:<id>` — which the control plane checks against the box in the request
    path, so this token cannot mint credentials for anyone else's repositories
    or send messages as another agent. That check is the reason it is safe to
    put a Flotta token on a machine whose agent has root.

    Neither scope reaches anything directly: one asks the control plane to
    trade for a GitHub credential, the other asks it to carry a message to an
    agent this box has been granted. Notably **not** `box:chat`, which the
    front door accepts for any box — see `auth`'s scope table.
    """
    from flotta.auth import AuthError
    from flotta.provision import build_identity

    # Resolved through the fleet API when there is one. A deployed fleet's rows
    # live in the control plane's Postgres, and the store-only version of this
    # command failed with "no fleet-state store at ./fleet.db" on the one
    # machine it was written to be run from — the operator's laptop.
    base = control_url()
    if base:
        try:
            found = _remote_box(box_id)
        except ControlPlaneError as exc:
            raise _fail(exc) from exc
        box_identity, box_name = found["id"], found["name"]
        org, client = found.get("org"), found.get("client")
    else:
        with _open_store(store) as fleet:
            row = _require_box(fleet, box_id)
            box_identity, box_name = row.id, row.name
            org, client = row.org, row.client

    # The same builder `provision.create_box` uses, so this block is exactly
    # what a freshly created box receives. Two builders would drift, and the
    # drift would show up as a rotated identity behaving differently from a new
    # one — which is the hardest kind of difference to notice.
    box_env, box_secrets = build_identity(
        box_identity, box_name, org=org, client=client, ttl_s=days * 24 * 3600
    )
    if not box_secrets:
        raise _fail(
            AuthError(
                "no signing key, so there is no token to mint. "
                "Generate one with `flotta token key` and set it wherever the "
                "control plane runs."
            ),
            code=2,
        )

    for key, value in {**box_env, **box_secrets}.items():
        typer.echo(f"{key}={value}")

    if "FLOTTA_CONTROL_URL" not in box_env:
        typer.secho(
            "\n$FLOTTA_CONTROL_URL is not set here, so it is not in the block above.\n"
            "The box needs it too — without it the helper has nowhere to ask.",
            fg=typer.colors.YELLOW,
            err=True,
        )

    typer.secho(
        f"\n{box_name} · git:credential · expires in {days}d\n"
        "Load it onto the machine with `just box-identity`, which pipes this\n"
        "into `flyctl secrets import` so no value lands in your shell history.",
        fg=typer.colors.BRIGHT_BLACK,
        err=True,
    )


@token_app.command("inspect")
def token_inspect(
    value: str = typer.Argument(..., help="The token to check"),
    as_json: bool = JsonOpt,
) -> None:
    """Verify a token and show what it grants.

    Useful for the question that otherwise takes a support thread: *is this
    thing expired, or is it missing a scope?* — which are a 401 and a 403 and
    look identical from the outside.
    """
    from flotta.auth import AuthError, verify

    try:
        claims = verify(value)
    except AuthError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    from flotta.auth import DEFAULT_ORG

    org = claims.org or DEFAULT_ORG
    emit(
        {
            "subject": claims.subject,
            "org": org,
            "client": claims.client,
            "scopes": sorted(claims.scopes),
            "issued_at": claims.issued_at,
            "expires_at": claims.expires_at,
        },
        f"{claims.subject}\norg:     {org}"
        + (f" · client {claims.client}" if claims.client else "")
        + f"\nscopes:  {', '.join(sorted(claims.scopes)) or '(none)'}\n"
        f"expires: {datetime.fromtimestamp(claims.expires_at, tz=UTC):%Y-%m-%d %H:%M} UTC",
        as_json=as_json,
    )


if __name__ == "__main__":  # pragma: no cover
    app()
