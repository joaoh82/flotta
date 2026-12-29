"""Fleet-state store — the single source of truth for fleet state.

Thin SQL, no ORM, over **either SQLite or Postgres** — `flotta.db` is the seam
(M4). A ``postgres://`` URL selects Postgres, anything else is a SQLite path,
and ``$FLOTTA_DATABASE_URL`` is the switch. SQLite stays the default so local
work and the whole test suite need no server.

Every statement here is portable SQL with ``?`` placeholders; the seam rewrites
them per dialect. What is *not* portable — generated ids and the transaction
guard — goes through `execute_returning_id` and `transaction(guard=...)` rather
than being written twice.

D3 planned Turso for this. §8.3's Railway recipe names Postgres, so landing
Turso would have meant migrating the same schema twice.

**Three tables, three tiers** (the pivot expressed as schema):

- ``boxes`` — persistent agents. Months. A box outlives every task that
  visits it. Its status covers *machine* liveness, including ``stopped``:
  disk retained, no CPU, and it is expected to come back.
- ``workspaces`` — disposable execution surfaces owned by one box. Hours.
  No memory of their own; the box remembers and drives them remotely.
- ``tasks`` — the unit of work. ``done``/``failed`` live **here**, not on
  the machine. A task points at its box and, when it needed somewhere to
  run code, at a workspace. It carries two clocks: ``created_at`` (when the
  work was asked for) and a nullable ``started_at`` (when something began
  doing it). They differ whenever a task waits on a stopped box, which is
  exactly what ``pending`` exists to name.

**Tenancy** (M11): a box belongs to one client of one org — ``orgs``,
``clients`` and ``boxes.org_id`` / ``client_id``, laid by migration 1 rather
than the baseline. Every box made before it belongs to the default org's
default client, which is the operator's own fleet.

Shards deliberately get no table. They are Modal function calls owned by a
workspace; the aggregate lands on ``tasks.result_json`` and Modal owns the
individuals.

**Three status vocabularies, one validator.** A box cannot be ``done`` and a
task cannot be ``stopped``; collapsing them into one set would let the
transition table wave through exactly the nonsense it exists to catch. So the
*data* is three tables (`BOX_TRANSITIONS`, `WORKSPACE_TRANSITIONS`,
`TASK_TRANSITIONS`) and the *code* is one `_check_transition` parameterized by
entity kind.

Writers: the provisioning functions and (v0.1, OQ2) nothing else.
Readers: the CLI and the dashboard API routes.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import os
import re
import secrets
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Any, Literal

from flotta import address, db, migrations
from flotta.auth import DEFAULT_CLIENT, DEFAULT_ORG, AuthError, scopes_for_role
from flotta.github import Person
from flotta.inference import InvalidModel, validate_model
from flotta.pricing import EurRate, Price, cost_nano, to_eur_nano
from flotta.runs import (
    MAX_CHAT_PROMPT,
    MAX_OUTPUT,
    cap_steps,
    chat_conversation,
    check_input_size,
    check_trigger_kind,
    clip_text,
)

_log = logging.getLogger(__name__)

#: The migration that gave connections an address; applying it binds the ones already there.
MCP_BIND_MIGRATION = 24

EntityKind = Literal["box", "workspace", "task"]

DEFAULT_DB_PATH = "fleet.db"

#: Where the fleet lives when nobody says. Read by `FleetStore()` itself rather
#: than by each caller: this rule was written out twice — once in the CLI, once
#: in the control plane — and the copies disagreed. The service honoured
#: `$FLOTTA_DATABASE_URL` but not `$FLOTTA_STORE`, so `flotta serve` beside a
#: `flotta ps` that listed a fleet served an empty one from a different file.
#: One rule, in the constructor, so a third caller cannot get it wrong.
STORE_ENV_VAR = "FLOTTA_STORE"

# -- box: a machine that is an agent ----------------------------------------
#
# No `failed`. A box is a machine; machines get destroyed, they do not fail —
# a provision that dies goes straight to `torn_down` with the reason in its
# event. `stopped` is the pivot: non-terminal, expected to come back.
BOX_STATUSES: frozenset[str] = frozenset(
    {"provisioning", "running", "stopped", "paused", "torn_down"}
)
BOX_TERMINAL: frozenset[str] = frozenset({"torn_down"})
BOX_TRANSITIONS: dict[str, frozenset[str]] = {
    # `provisioning -> stopped` exists because `create` can legitimately return
    # a machine that is not running yet: the protocol says so, and a
    # Firecracker pool will make that the common case. Without it a box whose
    # create succeeded but whose start failed had nowhere honest to sit —
    # `running` would be a lie and `torn_down` would throw away a machine that
    # exists. `stopped` is exactly true, and `start_box` can recover from it.
    "provisioning": frozenset({"running", "stopped", "torn_down"}),
    "running": frozenset({"stopped", "paused", "torn_down"}),
    "stopped": frozenset({"running", "paused", "torn_down"}),
    # `paused` is a budget's (FLOTTA-91), and it leaves by `stopped`: never straight
    # to `running`, so nothing can wake a paused box by moving its row.
    "paused": frozenset({"stopped", "torn_down"}),
    "torn_down": frozenset(),
}

# Boxes that are burning CPU. Distinct from "non-terminal" on purpose: a
# `stopped` box still exists and can still transition, but it costs disk only.
# v0.1 conflated these two questions in a single `LIVE` set, which was correct
# only while no status meant "alive but not running".
BOX_ACTIVE: frozenset[str] = frozenset({"provisioning", "running"})

# -- workspace: where untrusted code runs -----------------------------------
WORKSPACE_STATUSES: frozenset[str] = frozenset({"provisioning", "running", "torn_down"})
WORKSPACE_TERMINAL: frozenset[str] = frozenset({"torn_down"})
WORKSPACE_TRANSITIONS: dict[str, frozenset[str]] = {
    "provisioning": frozenset({"running", "torn_down"}),
    "running": frozenset({"torn_down"}),
    "torn_down": frozenset(),
}

# -- task: the unit of work -------------------------------------------------
#
# No `torn_down`. Killing a box mid-task resolves its task as `failed` — the
# work did not happen, and saying so is the whole point of the watcher design.
# `pending` is real: a task handed to a stopped box waits for it to wake.
#
# A task is a run (M14, D23). `budget_blocked` is a run that was never
# delivered because its box was paused or a budget held it: usually seen while
# it was `pending`, and sometimes only from the door's 402 once its delivery
# had begun (`flotta.runner`). `cancelled` is one somebody stopped, before or
# during.
TASK_STATUSES: frozenset[str] = frozenset(
    {"pending", "running", "done", "failed", "cancelled", "budget_blocked"}
)
TASK_TERMINAL: frozenset[str] = frozenset({"done", "failed", "cancelled", "budget_blocked"})
TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"running", "failed", "cancelled", "budget_blocked"}),
    "running": frozenset({"done", "failed", "cancelled", "budget_blocked"}),
    "done": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
    "budget_blocked": frozenset(),
}

_STATUSES: dict[str, frozenset[str]] = {
    "box": BOX_STATUSES,
    "workspace": WORKSPACE_STATUSES,
    "task": TASK_STATUSES,
}
_TRANSITIONS: dict[str, dict[str, frozenset[str]]] = {
    "box": BOX_TRANSITIONS,
    "workspace": WORKSPACE_TRANSITIONS,
    "task": TASK_TRANSITIONS,
}
_TERMINAL: dict[str, frozenset[str]] = {
    "box": BOX_TERMINAL,
    "workspace": WORKSPACE_TERMINAL,
    "task": TASK_TERMINAL,
}

# One schema, two dialects. Only the generated-id column differs, so it is a
# substitution rather than two copies that drift — every other type here
# (TEXT, REAL) means the same thing on both engines.
_EVENTS_ID = {
    "sqlite": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "postgres": "BIGSERIAL PRIMARY KEY",
}

_SCHEMA_TEMPLATE = """
CREATE TABLE IF NOT EXISTS boxes (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    status        TEXT NOT NULL,
    endpoint      TEXT,
    created_at    TEXT NOT NULL,
    destroyed_at  TEXT
);

CREATE TABLE IF NOT EXISTS workspaces (
    id            TEXT PRIMARY KEY,
    box_id        TEXT NOT NULL REFERENCES boxes(id),
    status        TEXT NOT NULL,
    endpoint      TEXT,
    repo          TEXT,
    created_at    TEXT NOT NULL,
    destroyed_at  TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id            TEXT PRIMARY KEY,
    box_id        TEXT NOT NULL REFERENCES boxes(id),
    workspace_id  TEXT REFERENCES workspaces(id),
    prompt        TEXT NOT NULL,
    status        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    started_at    TEXT,
    finished_at   TEXT,
    result_json   TEXT,
    cost_estimate REAL
);

-- Which repositories a box may use. A *set* per box, because a task can
-- legitimately span several — fixing a bug in one repo and updating the client
-- in another is one task, not two.
--
-- A new TABLE rather than a column on `boxes`, and that was load-bearing: the
-- schema is re-executed with CREATE TABLE IF NOT EXISTS on every open, so a
-- new table appears on an existing fleet by itself. A new *column* would not,
-- and until M11 there was no migration machinery — the problem that pushed
-- idle-sleep's activity signal into the event log. There is now
-- (`flotta.migrations`); this script is the baseline it builds on.
CREATE TABLE IF NOT EXISTS box_repos (
    box_id      TEXT NOT NULL REFERENCES boxes(id),
    repo        TEXT NOT NULL,
    granted_at  TEXT NOT NULL,
    PRIMARY KEY (box_id, repo)
);

-- Which agents an agent may NOT ask (M7, FLOTTA-65).
--
-- **Every agent may ask every other agent unless a person says otherwise.**
-- FLOTTA-54 shipped the opposite — an allowlist, `box_peers` — and using it
-- showed the cost: a new agent was nobody's colleague until someone granted it
-- to each of the others by hand. So the table records the exceptions, and a
-- newly created agent is everyone's colleague with nothing written anywhere.
--
-- `box_peers` may still exist on a fleet that ran FLOTTA-54. Nothing reads it,
-- and an unused table is harmless; dropping it would now be a migration.
--
-- **Directed on purpose.** "eng-r may not ask eng-g" says nothing about
-- whether eng-g may ask eng-r.
--
-- The peer is stored as an **id**, not a name: a name is an address, and an
-- address can be released and reused once its box is destroyed (FLOTTA-30),
-- so a block recorded by name could silently come to apply to a stranger.
CREATE TABLE IF NOT EXISTS box_peer_blocks (
    box_id      TEXT NOT NULL REFERENCES boxes(id),
    peer_id     TEXT NOT NULL REFERENCES boxes(id),
    blocked_at  TEXT NOT NULL,
    PRIMARY KEY (box_id, peer_id)
);

-- Fleet configuration a person set, as opposed to what the process was
-- started with. Flotta is used through an app (the desktop app then, the web
-- app since D17), so the app has to be able to change how the fleet behaves —
-- and an environment variable on the deployer's service is not reachable from it.
--
-- A new TABLE, for the same load-bearing reason as `box_repos` above: it
-- appears on an existing fleet by itself, where a new column would not.
--
-- Keyed by the environment variable name it overrides, which looks odd and is
-- deliberate. It makes "a stored value wins over the environment" one
-- mechanical rule in one place (`settings.layered`) rather than a precedence
-- chain reimplemented per setting — and every consumer already reads
-- `env.get(NAME)`, so they inherit it without changing. What a person sees in
-- the app is a label from the catalogue, never this key.
--
-- **Only keys in that catalogue may be written.** Without an allowlist this
-- table would be a way to shadow *any* environment variable the control plane
-- reads, `FLOTTA_SIGNING_KEY` included, through an authenticated HTTP call.
CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- What the fleet has built, and what happened while it was building.
--
-- A build is not a box, a task or a workspace, so it cannot live in `events`
-- — that table's `entity_kind` is checked against the three tiers, and
-- `add_event` refuses an entity that does not exist. It needs its own row
-- because it outlives the request that started it: the app asks for an image
-- and comes back later to find out how it went, exactly as it does for a
-- create.
--
-- A **new table** is the one schema change this store can absorb. `CREATE
-- TABLE IF NOT EXISTS` gives an existing database a new table on the next
-- open, while a new *column* on an old table would silently not appear. That
-- is why this is a table and not two columns on `settings`.
-- `rolling` is not decoration. `done` used to be set the moment the image
-- existed, which made "one update at a time" true for the build minutes and
-- false for the roll that follows — a second update could start while agents
-- were still moving, and the app re-offered its button mid-roll. The operation
-- is not over until the last agent is.
--
-- This CHECK can only be got right now: `CREATE TABLE IF NOT EXISTS` leaves an
-- existing table alone, so a vocabulary change after this table exists
-- anywhere would silently not apply there.
CREATE TABLE IF NOT EXISTS builds (
    id           TEXT PRIMARY KEY,
    hermes_ref   TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('building', 'rolling', 'done', 'failed')),
    image        TEXT,
    error        TEXT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT
);

-- An agency's own GitHub (FLOTTA-22): the App installed on a GitHub account, and
-- whose agents may use it. A client's, or with no client the whole org's.
--
-- Nothing here is a secret: an installation id is a number GitHub puts in a URL,
-- and the tokens made from it are never kept. `account` is the login, lowercase,
-- because a repository is matched to its installation by its owner. The id is
-- the primary key so that one installation can only ever belong to one tenant.
CREATE TABLE IF NOT EXISTS github_installations (
    installation_id  TEXT PRIMARY KEY,
    org              TEXT NOT NULL,
    client           TEXT,
    account          TEXT NOT NULL,
    account_type     TEXT NOT NULL,
    connected_by     TEXT NOT NULL,
    connected_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_github_installations_org ON github_installations(org);

-- Who an agent is, as opposed to where it lives.
--
-- `boxes.name` is the ADDRESS — a DNS label, immutable, part of a Fly app
-- name. It cannot carry "Reviewer — backend PRs". A person-facing name and a
-- description are fleet metadata, and they are a **side table** rather than
-- columns on `boxes` for the reason the file keeps stating: the schema is
-- `CREATE TABLE IF NOT EXISTS`, so a new table appears on every existing
-- store and a new column on `boxes` silently does not. `box_repos` and
-- `builds` got in the same way. Building a migration framework to add two
-- columns would have been machinery for one feature; tenancy (M11) was the
-- column change that could not be avoided, and `flotta.migrations` is it.
--
-- `instructions` is here as the RECORD of what the agent was seeded with —
-- the app shows it, and a re-created machine can be seeded again. The copy
-- the agent actually reads is `$HERMES_HOME/SOUL.md` on its volume, which is
-- the agent's to evolve. The two diverge on purpose once the agent edits its
-- own; this row is the seed, not the live prompt.
CREATE TABLE IF NOT EXISTS box_meta (
    box_id        TEXT PRIMARY KEY,
    display_name  TEXT,
    description   TEXT,
    instructions  TEXT,
    updated_at    TEXT NOT NULL
);

-- Which model an agent runs, when it is not the fleet's (FLOTTA-39).
--
-- A side table rather than a column, for the reason `box_meta` gives; and a
-- table rather than an event at creation, because a model is *changed* — the
-- current value has to be answerable without replaying history. An agent with
-- no row runs the fleet default. Only the model: the endpoint and key stay
-- fleet-wide, since a per-agent endpoint with the fleet's key would send that
-- key to a host it was never issued for.
CREATE TABLE IF NOT EXISTS box_models (
    box_id      TEXT PRIMARY KEY REFERENCES boxes(id),
    model       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id           {events_id},
    entity_kind  TEXT NOT NULL CHECK (entity_kind IN ('box', 'workspace', 'task')),
    entity_id    TEXT NOT NULL,
    ts           TEXT NOT NULL,
    type         TEXT NOT NULL,
    payload_json TEXT
);

-- Which numbered migrations (`flotta.migrations`) this store has applied.
-- Part of the baseline so that every store, however old, has it before the
-- runner asks.
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    applied_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_boxes_status ON boxes(status);
CREATE INDEX IF NOT EXISTS idx_workspaces_box_id ON workspaces(box_id);
CREATE INDEX IF NOT EXISTS idx_tasks_box_id ON tasks(box_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_events_entity ON events(entity_kind, entity_id);
CREATE INDEX IF NOT EXISTS idx_builds_started ON builds(started_at);
"""


class StoreError(Exception):
    """Base error for the fleet-state store."""


class UnknownEntityError(StoreError):
    """Raised when an operation references an id that does not exist."""


class EmbedOriginsChanged(StoreError):
    """An embed's sites were not what the caller read before changing them
    (FLOTTA-293): another change came first. `origins` is the list now."""

    def __init__(self, origins: list[str]) -> None:
        super().__init__("the sites changed since they were read")
        self.origins = origins


class InvalidTransitionError(StoreError):
    """Raised when a status change violates the transition table."""


class InvalidStatusError(StoreError):
    """Raised when a status value is not legal for that entity kind."""


class LegacyStoreError(StoreError):
    """Raised when opening a pre-M0 store that has a ``workers`` table."""


class DuplicateBoxError(StoreError):
    """Raised when creating a box whose name is already taken.

    Names are the address — `lead`, `eng-a` — so a collision is a real
    conflict, not a detail to paper over with a suffix.
    """


class DuplicateTenantError(StoreError):
    """Raised when creating an org or client whose id is already taken."""


class FoundingClosedError(StoreError):
    """Raised when a founding sign-up or approval would be past the five.

    Five approved founding orgs. A pending or declined one does not hold a
    place, so a sign-up can still be created, and a link is not spent when the
    five are already approved: the person can sign up on another plan.
    Approving a sixth leaves that org pending.
    """


class InvalidTenantError(StoreError):
    """Raised when an org or client id could not be part of an address, or a
    name is missing."""


class DuplicateUserError(StoreError):
    """Raised when creating an account for an email address that has one."""


class DuplicateMembershipError(StoreError):
    """Raised when a user is added to an org they already belong to."""


class InvalidAccountError(StoreError):
    """Raised for an email address, role, membership or link that cannot be
    stored as asked."""


class OrgNotActiveError(StoreError):
    """Raised when an org that is not `active` is asked to do what costs money.

    A signed-up agency is `pending` until the operator approves it, and may
    sign in, add clients and invite its team meanwhile. It may not create an
    agent, which is a machine and a volume someone pays for (M12.4).
    """


#: What a suspended org is told it cannot do, and where to go (FLOTTA-184).
SUSPENDED_HINT = "an owner can settle its payment in billing to resume it"


CLOSED_HINT = "its account was closed"


def suspended_refusal(org: Org, doing: str) -> str:
    """Why a suspended or closed org may not do `doing`, in words a person can act on."""
    if org.status == "closed":
        return f"org {org.id!r} is closed, so it cannot {doing}; {CLOSED_HINT}"
    return f"org {org.id!r} is suspended, so it cannot {doing}; {SUSPENDED_HINT}"


class LimitReachedError(StoreError):
    """Raised when creating a client, a seat or an agent would pass the org's limit.

    The org keeps everything it has: a limit lowered below what an org already
    holds refuses the next one and removes nothing (FLOTTA-183).
    """

    def __init__(self, org_id: str, kind: str, limit: int, count: int) -> None:
        self.org_id = org_id
        self.kind = kind
        self.limit = limit
        self.count = count
        super().__init__(
            f"org {org_id!r} has {count} of its {limit} {kind}; raise the limit to add another"
        )


class NotOperatorError(StoreError):
    """Raised when someone who is not the fleet's operator asks for what only they may do.

    The operator is a person in the default org who is not confined to a
    client: the same rule `_is_operator` applies to a token.
    """


class InvalidBudgetError(StoreError):
    """A budget that cannot be one."""


class LastOwnerError(StoreError):
    """Raised when removing an org's last owner would leave nobody to run it."""


class CustomImagesOffError(StoreError):
    """Raised when an org whose operator has not turned custom images on asks for one."""


class InvalidImageError(StoreError):
    """Raised when an image reference is not one Fly can pull without credentials."""


#: What may run in an agent (M17): Hermes on the fleet's image, or the agency's own.
RUNTIMES = ("hermes", "custom")
#: The longest image reference taken, which is far past any real one.
IMAGE_REF_MAX = 255
# `[registry[:port]/]path[:tag][@sha256:digest]`, lower case as registries
# require, with no scheme and no `user:password@`: only a public image is
# taken in M17, and a credential in a reference would be logged everywhere
# the reference is.
_IMAGE_REF = re.compile(
    r"^(?:[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
    r"(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?"
    r"(?:@sha256:[a-f0-9]{64})?$"
)


def validate_image_ref(image: object) -> str:
    """A custom agent's image reference, cleaned, or `InvalidImageError`.

    In the store, where every caller meets it, for the reason a box name is:
    a reference Fly cannot pull is an agent that never boots, and one carrying
    a credential is a secret in every event and log line that names it.
    """
    if not isinstance(image, str) or not image.strip():
        raise InvalidImageError("name the image, like ghcr.io/your-org/your-agent:1.0")
    ref = image.strip()
    if ref.startswith(LOCAL_IMAGE_PREFIX):
        return _local_image(ref)
    if len(ref) > IMAGE_REF_MAX:
        raise InvalidImageError(f"an image reference is at most {IMAGE_REF_MAX} characters")
    if "://" in ref:
        raise InvalidImageError(
            "an image reference has no scheme: ghcr.io/org/agent:tag, not https://"
        )
    if "@" in ref.split("/", 1)[0] or ref.count("@") > 1 or ("@" in ref and "@sha256:" not in ref):
        raise InvalidImageError(
            "an image reference carries no credentials; only public images can be used for now"
        )
    if not _IMAGE_REF.match(ref):
        raise InvalidImageError(
            f"{ref!r} is not an image reference; it looks like ghcr.io/your-org/your-agent:1.0"
        )
    host = ref.split("/", 1)[0] if "/" in ref else ""
    if _private_registry(host.split(":", 1)[0]):
        # Fly pulls its own registry with the fleet's credentials, so an image
        # there is not public: it is the fleet's Hermes, or another app's.
        raise InvalidImageError(
            f"{host} is not a public registry; push the image to ghcr.io or Docker Hub"
        )
    return ref


#: An agent run from a directory on this machine, not an image (M17.3): only on
#: a local fleet (`just local`), where every agent is a process here anyway.
LOCAL_IMAGE_PREFIX = "local:"
#: What a local agent's directory holds: a uv project, and the script it runs.
LOCAL_IMAGE_ENTRY = "agent.py"


def _local_image(ref: str) -> str:
    """`local:<dir>`, with the directory made absolute, or `InvalidImageError`.

    Refused on any fleet but a local one: on Fly it would name a path on the
    control plane's disk, which no machine can boot from.
    """
    from flotta.backend import DEFAULT_BACKEND_ENV

    if (os.environ.get(DEFAULT_BACKEND_ENV) or "").strip().lower() != "local":
        raise InvalidImageError(
            "a local: image runs only on a local fleet (`just local`); "
            "push the image to ghcr.io or Docker Hub"
        )
    given = ref[len(LOCAL_IMAGE_PREFIX) :].strip()
    if not given:
        raise InvalidImageError("name the agent's directory, like local:examples/langgraph-support")
    directory = Path(given).expanduser().resolve()
    if (
        not (directory / LOCAL_IMAGE_ENTRY).is_file()
        or not (directory / "pyproject.toml").is_file()
    ):
        raise InvalidImageError(
            f"{directory} is not a local agent: "
            f"it needs a pyproject.toml and an {LOCAL_IMAGE_ENTRY}"
        )
    return f"{LOCAL_IMAGE_PREFIX}{directory}"


#: Registries an agency's image may not come from (M17.1): pulled with the
#: fleet's own credentials, or on the fleet's own network.
_PRIVATE_REGISTRIES = ("registry.fly.io", "localhost")
_PRIVATE_SUFFIXES = (".fly.io", ".fly.dev", ".internal", ".flycast", ".localhost")


def _private_registry(host: str) -> bool:
    host = host.lower()
    if host in _PRIVATE_REGISTRIES or host.endswith(_PRIVATE_SUFFIXES):
        return True
    # An address rather than a name: nobody publishes a public image at one,
    # and it is the shape of reaching the fleet's own network.
    return bool(re.fullmatch(r"[0-9.]+|\[[0-9a-f:]+\]", host))


class InvalidBoxNameError(StoreError):
    """Raised when a box name could not be an address.

    Separate from `DuplicateBoxError` because the fixes are opposite: a
    duplicate means "pick another name", this means "spell that one properly".
    """


#: How long a run's approval stays answerable after its delivery last said it
#: was listening (`hold_approvals`). Past it, nobody holds the run's socket,
#: so an answer would reach no one: after a restart, say.
APPROVAL_HELD_S = 30


#: How a run ends that someone may have to deal with: what Home asks about.
RESOLVABLE_RUN_STATUSES = frozenset({"failed", "budget_blocked", "cancelled"})
#: Characters a resolution's note may be.
RESOLUTION_NOTE_MAX = 500


def _resolution_note(note: str | None) -> str | None:
    if note is not None and not isinstance(note, str):
        raise ValueError("a note is text")
    note = (note or "").strip() or None
    if note is not None and len(note) > RESOLUTION_NOTE_MAX:
        raise ValueError(f"a note is at most {RESOLUTION_NOTE_MAX} characters")
    return note


class ApprovalClosedError(StoreError):
    """An approval that was already answered, or that expired, takes no answer."""


class BoxBusyError(StoreError):
    """A box already has a run going. Runs on one box go one at a time, so a
    model call that names no run has exactly one it can belong to."""

    def __init__(self, box_id: str, running: str) -> None:
        super().__init__(f"box {box_id!r} is already doing run {running!r}")
        self.box_id = box_id
        self.running = running


class ConcurrencyLimitError(StoreError):
    """Raised when a create would exceed the live cap for that entity.

    Carries the ids that are already live so the caller can name them — a bare
    "limit reached" leaves the user with nothing to act on.

    The cap moved off boxes in the pivot. Capping boxes was right when a box
    *was* a task run; now you are meant to have forty of them, and what is
    worth rationing is the things that burn CPU — live tasks today, and
    concurrent workspaces once M6 lands them.
    """

    def __init__(self, limit: int, live_ids: list[str], *, noun: str = "task") -> None:
        self.limit = limit
        self.live_ids = live_ids
        self.noun = noun
        super().__init__(
            f"refusing to create: {len(live_ids)} {noun}(s) already live "
            f"and the limit is {limit} ({', '.join(live_ids)})"
        )


@dataclass(frozen=True, slots=True)
class Box:
    id: str
    name: str
    status: str
    endpoint: str | None
    created_at: str
    destroyed_at: str | None
    #: Whose agent this is (M11). Defaulted so the store is the only place
    #: that has to know: every row it reads sets both.
    org: str = DEFAULT_ORG
    client: str = DEFAULT_CLIENT
    #: Whether this agent has a screen a person can watch and take over
    #: (FLOTTA-208/209). Off unless chosen: no screen means no ticket grants one.
    screen: bool = False
    #: What runs in it (M17): `hermes`, the fleet's own image, or `custom`, the
    #: agency's own image speaking the box contract. One of `RUNTIMES`.
    runtime: str = "hermes"
    #: A custom agent's image, as the agency named it. `None` for Hermes, whose
    #: image is the fleet's and moves with its upgrades.
    image: str | None = None
    #: The template it was made from, as whoever made it named it (FLOTTA-249).
    #: A label and nothing more: nothing here knows what a template sets.
    template: str | None = None
    #: Its own say on automatic updates (FLOTTA-320): `None` follows the
    #: platform's switch, `True` keeps it up to date by itself, `False` never.
    auto_update: bool | None = None
    #: The image the control plane last saw it run, and when. A note, not a
    #: verdict: the machine's own answer wins wherever one is asked for.
    seen_image: str | None = None
    seen_image_at: str | None = None


@dataclass(frozen=True, slots=True)
class Org:
    """An agency: the customer that owns clients (M11).

    `status` is one of `ORG_STATUSES`; only an `active` org creates agents.
    """

    id: str
    name: str
    created_at: str
    status: str = "active"
    #: What the operator said when declining it, if anything (FLOTTA-143).
    decline_reason: str | None = None
    #: How many clients, seats and agents it may have (FLOTTA-183): `None` is
    #: unlimited. Set by the operator, or by the hosted product's billing
    #: (`org:govern`) from the org's plan; enforced here, in the store, so no
    #: path that creates one can skip it. See `LIMIT_KINDS`.
    max_clients: int | None = None
    max_seats: int | None = None
    max_agents: int | None = None
    #: How many of its agents may have an embed turned on (FLOTTA-288). Unlike
    #: the other limits, `None` is "not set", and an org with none set may
    #: turn on no embed, unless it is the default org (see `_check_room`).
    max_embeds: int | None = None
    #: What its plan caps for its embeds, as set: JSON, `None` for nothing set.
    #: Read through `flotta.embed.config.effective_caps`.
    embed_caps: str | None = None
    #: When it was suspended and why (FLOTTA-184), while `status` is
    #: `suspended`; `None` otherwise. See `FleetStore.suspend_org`.
    suspended_at: str | None = None
    suspend_reason: str | None = None
    #: Who suspended it (FLOTTA-190): `BILLING` for the hosted product's
    #: billing, `OPERATOR` otherwise. Billing resumes only its own.
    suspended_by: str | None = None
    #: What it may owe in model spend on Flotta's keys between invoices
    #: (FLOTTA-241), in euro nanos: `None` is no ceiling. `spend_ceiling_set_at`
    #: is when billing or the operator decided it, `None` if nobody has, which
    #: is what lets billing apply the fleet's default once and never over the
    #: operator's choice. See `ceiling_budget`.
    spend_ceiling_eur_nano: int | None = None
    spend_ceiling_set_at: str | None = None
    #: When its current billing period began, as billing last said (FLOTTA-241):
    #: the ceiling's window. `None` is the calendar month.
    billing_period_from: str | None = None
    #: When it was closed and by whom (FLOTTA-224), while `status` is `closed`:
    #: `closed_by` is one of `CLOSED_BY`. Its rows are deleted
    #: `FLOTTA_CLOSED_RETENTION_DAYS` after `closed_at`. See `FleetStore.close_org`.
    closed_at: str | None = None
    closed_by: str | None = None
    #: Whether its people may create agents from their own image (M17.1): the
    #: operator's switch, off unless they turn it on.
    custom_images: bool = False
    #: The plan the sign-up asked for (`founding`, `studio`, `agency`), and the
    #: campaign the website passed with it. `None` is a sign-up that named none.
    #: Founding Studio sets the Studio limits here; the other two wait for
    #: billing. See `flotta.founding`.
    plan: str | None = None
    plan_interval: str | None = None
    utm_source: str | None = None
    utm_medium: str | None = None
    utm_campaign: str | None = None
    visitor_id: str | None = None
    #: The founding trial, if this org has started one: model use on Flotta's
    #: keys in `[trial_from, trial_until)` is capped and left off the invoice.
    trial_from: str | None = None
    trial_until: str | None = None
    #: When the founding price ends, 12 months after the first paid invoice,
    #: and when the owner was told it was ending. Both `None` until then.
    price_until: str | None = None
    price_notice_at: str | None = None

    @property
    def held(self) -> bool:
        """Whether nothing of it may run or be created: suspended, or closed."""
        return self.status in ("suspended", "closed")

    def limit(self, kind: str) -> int | None:
        """The limit on `kind` (one of `LIMIT_KINDS`), or `None` for none."""
        return getattr(self, f"max_{kind}")


#: What an org's plan limits (FLOTTA-183), in the order they are shown.
LIMIT_KINDS: tuple[str, ...] = ("clients", "seats", "agents", "embeds")

#: The roles that take a seat: the agency's own people. A client's people
#: (`client_viewer`, `client_user`) are free, so an agency never has to choose
#: between its team and letting a client look.
SEAT_ROLES: frozenset[str] = frozenset({"owner", "member"})


@dataclass(frozen=True, slots=True)
class Client:
    """One of an org's customers. Owns boxes."""

    org: str
    id: str
    name: str
    created_at: str


@dataclass(frozen=True, slots=True)
class GitHubInstallation:
    """A GitHub account connected to an org, or to one of its clients (FLOTTA-22)."""

    installation_id: str
    org: str
    #: `None` is every client in the org.
    client: str | None
    account: str
    account_type: str
    connected_by: str
    connected_at: str
    #: Who connected it, as GitHub knows them (FLOTTA-105): the person its
    #: agents author commits as. All None on a row from before migration 9.
    connected_login: str | None = None
    connected_user_id: str | None = None
    connected_name: str | None = None

    @property
    def person(self) -> Person | None:
        """Who connected this account, or None when nobody is recorded."""
        if not self.connected_login or not self.connected_user_id:
            return None
        return Person(self.connected_login, self.connected_user_id, self.connected_name)

    @property
    def author(self) -> tuple[str, str] | None:
        """`(name, email)` for a commit, or None when nobody is recorded.

        The address is the one GitHub issues for the account (`Person` spells
        it), so GitHub links the commit to the person and a deploy that checks
        the author passes.
        """
        person = self.person
        if person is None:
            return None
        return person.commit_name, person.commit_email


@dataclass(frozen=True, slots=True)
class User:
    """A person who can sign in: one email address (M12)."""

    id: str
    email: str
    name: str | None
    created_at: str
    disabled_at: str | None


@dataclass(frozen=True, slots=True)
class Membership:
    """A user's role in one org, and in one client for a client viewer or user.

    The role is one of `auth.ROLES`, and a session acting as this membership
    becomes the token that role would mint (M12.2).
    """

    user_id: str
    org: str
    client: str | None
    role: str
    created_at: str


@dataclass(frozen=True, slots=True)
class LoginLink:
    """A sign-in link or invite that has just been redeemed.

    There is no field for its secret, because the store never has it: the
    secret is in the email, and the row is keyed on its hash.
    """

    email: str
    purpose: str
    org: str | None
    client: str | None
    role: str | None
    created_at: str
    expires_at: str
    #: For a sign-up: what to call the org `org` it creates.
    org_name: str | None = None
    #: The row's key, the hash of the secret: how an invite is found again.
    token_hash: str = ""
    #: What the sign-up page asked for, copied onto the org when the link is
    #: redeemed. Empty on a sign-in or an invite.
    plan: str | None = None
    plan_interval: str | None = None
    utm_source: str | None = None
    utm_medium: str | None = None
    utm_campaign: str | None = None
    visitor_id: str | None = None


@dataclass(frozen=True, slots=True)
class Invite:
    """An invite nobody has opened yet, as an owner sees it (FLOTTA-144).

    Nothing derived from its secret, not even the hash: the list goes to a
    browser, and a hash is how a link is found. `expired` is listed rather
    than hidden, since resending is how an owner revives one.
    """

    email: str
    role: str
    client: str | None
    created_at: str
    expires_at: str
    expired: bool = False


@dataclass(frozen=True, slots=True)
class Session:
    """A signed-in user, acting as their membership of one org.

    `id_hash` names it for listing and revoking; the secret that proves it is
    only in the web app's cookie.
    """

    id_hash: str
    user_id: str
    org: str
    created_at: str
    expires_at: str
    #: The operator viewing an org as its owner (M12.9): it may look, and
    #: nothing else. Not a membership of `org`; see `create_view_session`.
    read_only: bool = False


#: What a link is for: proving an address, that plus joining an org, or that
#: plus creating one.
LINK_PURPOSES = frozenset({"sign_in", "invite", "sign_up"})

#: An org's lifecycle (M12.4). `pending` is a sign-up waiting to be approved.
#: On a self-hosted fleet the operator approves it. The managed product's
#: billing does, once the agency starts a plan. `active` and `declined` are
#: final. `closed` is an org that was shut (FLOTTA-224); the operator can
#: reopen it as `suspended`. An org made by the operator starts `active`.
ORG_STATUSES = ("pending", "active", "declined", "suspended", "closed")

#: Who closed an org (FLOTTA-224): the operator, or the org's own owner.
CLOSED_BY = ("operator", "owner")

#: The tables whose rows belong to an org only through one of its boxes, which
#: `purge_org` deletes by box (FLOTTA-224).
PURGED_BY_BOX = (
    "box_greetings",
    "box_mcp_config_pending",
    "box_mcp_grants",
    "box_meta",
    "box_models",
    "box_next_steps_off",
    "box_peer_blocks",
    "box_pr_policy",
    "box_repos",
    "box_request_policy",
    "box_rules",
    "box_tools",
    "box_embeds",
    "embed_keys",
    "embed_origins",
    "embed_conversations",
    "embed_messages",
    "embed_turns",
    "embed_skills",
    "embed_actions",
    "embed_action_runs",
    "kb_chunks",
    "kb_docs",
    "kb_sources",
    # A machine's lease and its upgrade requests (FLOTTA-319): an agent's own.
    "box_leases",
    "upgrades",
    "client_approvers",
    "client_conversations",
    "client_screen_control",
    "machine_meter_marks",
)

#: Every table, and how `purge_org` reaches its rows (FLOTTA-224): `org` by the
#: org's id, `box` through its boxes, `entity` through its boxes, tasks and
#: workspaces, `user` for people left in no org, and `global` for the fleet's
#: own (no org's data). A test fails for a table not listed here, so a new
#: table is purged on purpose, never by accident.
PURGED_BY: dict[str, str] = {
    **{table: "box" for table in PURGED_BY_BOX},
    "events": "entity",
    "trigger_fires": "trigger",
    "tasks": "org",
    "workspaces": "box",
    **{
        table: "org"
        for table in (
            "alert_deliveries",
            "api_keys",
            "architect_chats",
            "architect_messages",
            "architect_usage",
            "artifact_blobs",
            "artifact_files",
            "artifacts",
            "boxes",
            "budget_events",
            "budgets",
            "client_report_settings",
            "client_reports",
            "client_spend_shown",
            "clients",
            "github_installations",
            "handoffs",
            "login_links",
            "mcp_calls",
            "mcp_connections",
            "mcp_oauth_flows",
            "memberships",
            "notification_settings",
            "org_alerts",
            "org_branding",
            "org_topic_runs",
            "org_topics_off",
            "orgs",
            "pull_requests",
            "report_notices",
            "requests",
            "run_approvals",
            "sessions",
            "topic_asks",
            "topics",
            "triggers",
            "usage",
        )
    },
    "users": "user",
    # SQLite's full-text index of `kb_chunks` and FTS5's own tables behind it
    # (FLOTTA-290): emptied with the passages, by `fts_rowid`. Postgres has none.
    **{
        table: "fts"
        for table in (
            "kb_fts",
            "kb_fts_config",
            "kb_fts_content",
            "kb_fts_data",
            "kb_fts_docsize",
            "kb_fts_idx",
        )
    },
    **{
        table: "global"
        for table in (
            "agent_templates",
            "builds",
            # Staging trying a Hermes for production (FLOTTA-320): the fleet's.
            "hermes_tests",
            # Every agent onto one image (FLOTTA-319): the fleet's, not an org's.
            # Its agents' requests go with their boxes.
            "rollouts",
            "eur_rates",
            # Counters keyed on a hash, not on an org: each row lasts a minute or
            # an hour, and `sweep_embed_retention` clears the old ones.
            "embed_rate",
            "mcp_server_secrets",
            "model_prices",
            "schema_migrations",
            "settings",
        )
    },
}

#: Which level's key paid for a model call (D19).
KEY_SCOPES = frozenset({"fleet", "org", "client"})

BUDGET_PERIODS = frozenset({"day", "month"})
BUDGET_ACTIONS = frozenset({"notify", "downgrade", "pause", "kill"})

#: An invite waits for someone who is not expecting it, so it lives for a
#: week, not the quarter-hour a sign-in link does.
INVITE_TTL_S = 7 * 24 * 3600

#: Long enough to switch to a mail client and back, short enough that a link
#: found in an old inbox opens nothing.
LINK_TTL_S = 15 * 60

#: A fixed lifetime from sign-in. Revocation is a row delete, so this bounds
#: how long a cookie nobody revoked keeps working, not how long a stolen one
#: does.
SESSION_TTL_S = 30 * 24 * 3600

#: How long the operator may look at an agency as its owner before asking
#: again: a visit, not a second sign-in.
VIEW_SESSION_TTL_S = 3600

#: The longest address SMTP carries.
EMAIL_MAX = 254

USER_NAME_MAX = 100

#: Something, an @, and a domain with a dot. Deliverability is the email's
#: problem; this only refuses what could not be an address at all, and what
#: would be more than one in a header: no comma, semicolon, angle bracket,
#: quote, parenthesis or backslash (M16.4: a report's To line is built of these).
_EMAIL = re.compile(r'^[^@\s,;<>"()\[\]\\]+@[^@\s,;<>"()\[\]\\]+\.[^@\s,;<>"()\[\]\\]+$')


@dataclass(frozen=True, slots=True)
class Workspace:
    id: str
    box_id: str
    status: str
    endpoint: str | None
    repo: str | None
    created_at: str
    destroyed_at: str | None


@dataclass(frozen=True, slots=True)
class Task:
    id: str
    box_id: str
    workspace_id: str | None
    prompt: str
    status: str
    created_at: str
    # None until the task actually starts running. `created_at` is when the
    # work was asked for; `started_at` is when something began doing it. Those
    # are the same instant only when the box is already awake — the whole point
    # of `pending` is that they need not be, and anything measuring runtime or
    # deadlines must use this one, not `created_at`.
    started_at: str | None
    finished_at: str | None
    result: dict[str, Any] | None
    cost_estimate: float | None


@dataclass(frozen=True, slots=True)
class Run:
    """A row of `tasks` with a trigger (M14, `flotta.runs`): what started it,
    what it was given, what it did. Its cost is `FleetStore.run_cost`, read
    from `usage`. A row with no trigger is a task, from `create_task`, and is
    not a run."""

    id: str
    box_id: str
    org: str
    client: str
    trigger_kind: str
    trigger_id: str | None
    prompt: str
    input: Any
    status: str
    created_at: str
    started_at: str | None
    finished_at: str | None
    output: str | None
    #: `{"steps": [...], "omitted": n}`, as `flotta.runs.cap_steps` keeps them.
    steps: dict[str, Any] | None
    approval_count: int
    error_class: str | None
    #: Someone dealt with a run that failed or was held (FLOTTA-202): who,
    #: when, and what they said. Home stops asking about a resolved run.
    resolved_at: str | None = None
    resolved_by: str | None = None
    resolved_note: str | None = None


@dataclass(frozen=True, slots=True)
class RunApproval:
    """Permission a run's agent asked for, waiting for a person (FLOTTA-147)."""

    id: str
    run_id: str
    box_id: str
    org: str
    client: str
    #: The box's JSON-RPC id for the question, which the answer goes back to.
    request_id: str
    command: str | None
    description: str | None
    #: What the box offered, such as `["once", "session", "always", "deny"]`.
    choices: list[str]
    asked_at: str
    expires_at: str
    #: `waiting`, `answered` or `expired`.
    status: str
    choice: str | None
    answered_by: str | None
    answered_at: str | None


#: The longest reason an agent may give for needing a person on its screen.
HANDOFF_WHY_MAX = 500
#: The longest page address it may name with one.
HANDOFF_URL_MAX = 2000
#: How a handoff stands: `open` until a person hands the screen back after it
#: (`handed_back`), the agency dismisses it, or its run ends first (`expired`).
HANDOFF_STATUSES = frozenset({"open", "handed_back", "dismissed", "expired"})


@dataclass(frozen=True, slots=True)
class Handoff:
    """An agent saying it needs a person on its screen, and why (FLOTTA-213)."""

    id: str
    box_id: str
    org: str
    client: str
    why: str
    #: The page it was on, as the agent named it. Shown, never followed.
    url: str | None
    #: The run it was filed in. One that is not a conversation's turn waits for it.
    run_id: str | None
    status: str
    created_at: str
    closed_at: str | None
    closed_by: str | None
    #: A run waiting on it, parked: what the run needs to carry on (`runner`).
    parked_at: str | None = None
    resumed_at: str | None = None
    run_session: str | None = None
    run_reply: str | None = None
    run_steps: dict[str, Any] | None = None


#: How an artifact stands (FLOTTA-316): `uploading` until its bytes are kept;
#: then `shared`, or `waiting` for a person's decision, which makes it
#: `approved` or `changes_requested`. `superseded` is a waiting one the agent
#: published again, and `expired` one nobody decided in time.
ARTIFACT_STATUSES = frozenset(
    {"uploading", "shared", "waiting", "approved", "changes_requested", "superseded", "expired"}
)


@dataclass(frozen=True, slots=True)
class Artifact:
    """Something an agent published from its box for people to see (FLOTTA-316)."""

    id: str
    box_id: str
    org: str
    client: str
    #: The run it was published in, when the agent was doing one.
    run_id: str | None
    #: The conversation it was published in, as Hermes names it.
    session_id: str | None
    #: Whether its client's people may see it. Not what an agent published in
    #: the agency's own conversation with it (`flotta.artifacts.seen_by_client`).
    client_sees: bool
    title: str
    #: The file's or folder's own name on the box, never its path.
    name: str
    #: `image`, `html`, `pdf` or `file`.
    kind: str
    #: The file a preview opens: a page's `index.html`, or the one file.
    entry: str
    size: int
    sha256: str
    status: str
    note: str | None
    decided_by: str | None
    decided_at: str | None
    created_at: str
    expires_at: str
    #: When its bytes were deleted, its row kept as history.
    bytes_gone_at: str | None


@dataclass(frozen=True, slots=True)
class ArtifactFile:
    """One file of an artifact, and where its bytes are (`flotta.artifact_storage`)."""

    artifact_id: str
    org: str
    path: str
    size: int
    content_type: str
    storage: str


@dataclass(frozen=True, slots=True)
class Trigger:
    """What starts an agent's run on its own: a schedule (FLOTTA-148) or a
    webhook (FLOTTA-149). A webhook's secret is not here: it is derived from
    a nonce the store keeps and never returns with the trigger."""

    id: str
    org: str
    client: str
    box_id: str
    #: `schedule` or `webhook`.
    kind: str
    #: Five cron fields, read in `tz` (`flotta.schedules`). None on a webhook.
    cron: str | None
    tz: str | None
    prompt: str
    enabled: bool
    created_by: str | None
    created_at: str
    #: The last time it fired or was skipped; due times are after this.
    last_fired_at: str | None
    #: What the agency calls it (FLOTTA-286): one line, written for the
    #: client's people, who are shown it on the work it starts and are shown
    #: nothing else of the trigger. None when it was never named.
    name: str | None = None


#: What a pull request can be, as `pull_requests.state` keeps it (FLOTTA-171).
PULL_STATES: frozenset[str] = frozenset({"open", "closed", "merged"})

#: The reviewers' standing verdict on a pull request, when they have given one.
REVIEW_STATES: frozenset[str] = frozenset({"approved", "changes_requested", "commented"})

#: What `update_pull_request` may change. Who opened it, where, and when it was
#: reported are fixed when the row is made.
_PULL_FIELDS: frozenset[str] = frozenset(
    {
        "title",
        "head_ref",
        "base_ref",
        "state",
        "draft",
        "review_state",
        "merged_at",
        "merged_by",
        "merged_by_person",
        "closed_at",
        "checked_at",
        "check_error",
        "feedback_seen_at",
        "followups",
        "followup_run_id",
        "merge_sha",
        "deploy_state",
        "deploy_environment",
        "deploy_url",
        "deployed_at",
        "deploy_production",
    }
)

#: GitHub's deployment states (`/deployments/{id}/statuses`), as a PR keeps its own.
DEPLOY_STATES: frozenset[str] = frozenset(
    {"queued", "pending", "in_progress", "success", "failure", "error", "inactive"}
)


@dataclass(frozen=True, slots=True)
class PullRequest:
    """A pull request an agent opened, as GitHub last said it was (FLOTTA-171)."""

    id: str
    box_id: str
    org: str
    client: str
    #: `owner/name`, as `normalise_repo` writes it.
    repo: str
    number: int
    url: str
    title: str
    #: Who GitHub says opened it: the App's bot, or the fleet token's owner.
    author_login: str | None
    head_ref: str | None
    base_ref: str | None
    #: `open`, `closed` or `merged`.
    state: str
    draft: bool
    #: `approved`, `changes_requested`, `commented`, or None for no review yet.
    review_state: str | None
    opened_at: str
    merged_at: str | None
    #: The GitHub login that merged it.
    merged_by: str | None
    #: Who merged it from Flotta, by name or email; None when it was GitHub.
    merged_by_person: str | None
    closed_at: str | None
    reported_at: str
    checked_at: str | None
    #: Why the last look at GitHub failed, in words; None when it worked.
    check_error: str | None
    #: The newest feedback already answered, or there when it was reported.
    feedback_seen_at: str
    followups: int
    followup_run_id: str | None
    #: The commit GitHub made on the base branch when it merged (FLOTTA-174).
    merge_sha: str | None = None
    #: The run its agent was doing when it reported it, if any.
    run_id: str | None = None
    #: GitHub's deployment of `merge_sha`, production first: its latest state
    #: (`DEPLOY_STATES`), the environment's name, where it can be seen, and
    #: when it first succeeded. All None while nothing deployed it that we saw.
    deploy_state: str | None = None
    deploy_environment: str | None = None
    deploy_url: str | None = None
    deployed_at: str | None = None
    #: Whether that deployment is to production. A preview's success is said,
    #: and the PR goes on being read until production's is, or the watch ends.
    deploy_production: bool = False


@dataclass(frozen=True, slots=True)
class PrPolicy:
    """What the agency lets one agent do with its own pull requests."""

    #: Merge them itself. Off unless the agency turns it on.
    may_merge: bool = False
    #: Be sent their reviews to address, until they are merged or closed.
    follow_reviews: bool = True


#: Where a request stands (FLOTTA-173). More steps will come between these.
REQUEST_STATES: frozenset[str] = frozenset({"waiting", "approved", "declined"})

#: The longest a request's title and details may be, and a decision's note.
REQUEST_TITLE_MAX = 200
REQUEST_DETAILS_MAX = 8_000
REQUEST_NOTE_MAX = 2_000


@dataclass(frozen=True, slots=True)
class WorkRequest:
    """Work a client asked an agent for, as filed, judged and decided (FLOTTA-173)."""

    id: str
    box_id: str
    org: str
    client: str
    title: str
    details: str
    #: The conversation's turn it was filed in, its conversation, and who asked.
    run_id: str | None
    session_id: str | None
    asked_by: str | None
    #: Jev's verdict: a `flotta.judge.KINDS` key and level indexes. None unjudged.
    kind: str | None
    complexity: int | None
    priority: int | None
    #: How likely Jev thought it was within the agent's level when it was filed.
    within: float | None
    verdict: dict[str, Any] | None
    judge_error: str | None
    #: `waiting`, `approved` or `declined`.
    status: str
    #: Approved by the agent's level and Jev's verdict, not by a person.
    auto: bool
    #: Why it was started or held, in words.
    why: str
    decided_by: str | None
    decided_at: str | None
    note: str | None
    work_run_id: str | None
    created_at: str
    #: Its work failed and someone settled it another way (FLOTTA-201).
    resolved_at: str | None = None
    resolved_by: str | None = None
    resolved_note: str | None = None


@dataclass(frozen=True, slots=True)
class RequestPolicy:
    """The most complex work one agent may start without asking (`flotta.judge`)."""

    auto_level: int
    min_confidence: float


#: The longest an API key's name may be: a label in a list, like "crm".
API_KEY_NAME_MAX = 64

#: How often a key's `last_used_at` is written. Every request would be a write
#: on every request; to the minute is enough to tell a key in use from a dead one.
API_KEY_USE_RESOLUTION_S = 60


@dataclass(frozen=True, slots=True)
class ApiKey:
    """A key a client's own systems hold to start one agent's runs (M14.5).

    The key itself is not here and not in the store: only its hash, and
    `prefix`, enough of it to tell two keys apart in a list.
    """

    id: str
    org: str
    client: str
    box_id: str
    name: str
    prefix: str
    created_by: str | None
    created_at: str
    last_used_at: str | None
    revoked_at: str | None


@dataclass(frozen=True, slots=True)
class RunCost:
    """What a run's model calls cost: `Spend`'s two numbers, plus its tokens."""

    eur_nano: int
    unpriced: int
    calls: int
    tokens_in: int
    tokens_out: int


_NO_COST = RunCost(eur_nano=0, unpriced=0, calls=0, tokens_in=0, tokens_out=0)

#: How many ids one `IN (...)` lists. SQLite's limit on bound values is 32,766
#: since 3.32 and 999 before it; a page of runs is far under either.
_IN_CHUNK = 500


@dataclass(frozen=True, slots=True)
class Event:
    id: int
    entity_kind: str
    entity_id: str
    ts: str
    type: str
    payload: dict[str, Any] | None


#: How long a build may sit unfinished before it stops blocking new ones.
#:
#: Generous: a cold image build is minutes and a roll across a fleet is more,
#: so a timeout that fires early would let two updates run at once — the thing
#: the lock exists to prevent. It only needs to be shorter than "forever".
BUILD_STALE_S = 3600
#: How long a build may wait on staging's test before it stops blocking others.
BUILD_TESTING_STALE_S = 4 * 3600


@dataclass(frozen=True, slots=True)
class Usage:
    """One row of the meter's ledger. See `migrations._usage`."""

    id: str
    org: str
    client: str
    box: str
    kind: str
    model: str | None
    upstream: str | None
    key_scope: str
    tokens_in: int
    tokens_out: int
    tokens_cached: int
    latency_ms: int | None
    currency: str | None
    upstream_cost_nano: int | None
    eur_per_usd: str | None
    cost_eur_nano: int | None
    run_id: str | None
    at: str
    idempotency_key: str
    status: int | None = None
    estimated: bool = False
    cost_reported: bool = False
    requested_model: str | None = None
    #: The embed turn the call was part of (FLOTTA-289), never a run as well.
    embed_turn_id: str | None = None


@dataclass(frozen=True, slots=True)
class MachineMark:
    """How far a box's machine time is metered, and what it was. `flotta.metering`."""

    box_id: str
    metered_to: str
    machine_label: str
    region: str | None
    volume_gb: int | None


@dataclass(frozen=True, slots=True)
class BudgetEvent:
    """Something a budget did, on its client's timeline. See `flotta.budgets`."""

    id: str
    org: str
    client: str | None
    box: str | None
    budget: str
    type: str
    period_start: str
    payload: dict[str, Any]
    ts: str


#: The budget events an org is told about (`flotta.alerts`).
ALERT_THRESHOLDS = ("budget_soft_limit", "budget_limit")


#: The most rows of each kind `client_window` reads (M16.3).
WINDOW_ROWS = 5000


@dataclass(frozen=True, slots=True)
class ClientWindow:
    """What touched one client in a window: see `FleetStore.client_window`."""

    org: str
    client: str
    #: The window's bounds, as the store writes a moment.
    since: str
    until: str
    boxes: list[Box]
    runs: list[Run]
    approvals: list[RunApproval]
    requests: list[WorkRequest]
    pulls: list[PullRequest]
    events: list[Event]
    #: A kind of row reached `WINDOW_ROWS`: there was more than was read.
    capped: bool = False


#: The most people one client's report goes to (M16.4).
REPORT_RECIPIENTS_MAX = 5
#: The longest "what we changed this month" note.
REPORT_NOTE_MAX = 2000
#: How long the sender of a report has to take back a send whose email failed.
REPORT_UNDO_S = 15 * 60
#: The latest a report may send itself after its month ends, in days.
REPORT_AUTO_SEND_MAX_DAYS = 28


class ReportConflictError(StoreError):
    """A report was changed since it was read, or was sent already."""


@dataclass(frozen=True, slots=True)
class ReportSettings:
    """Where one client's monthly report goes (M16.4)."""

    org: str
    client: str
    recipients: list[str]
    #: Send it this many days after the month ends unless someone has; None never.
    auto_send_after_days: int | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class ClientReport:
    """One client's report for one month: the agency's note and its send (M16.4)."""

    org: str
    client: str
    period: str
    note: str
    #: 0 for a report nobody has written to; each change adds one.
    version: int
    #: `draft` or `sent`.
    status: str
    sent_at: str | None
    sent_by: str | None
    recipients_sent: list[str] | None
    updated_at: str | None


@dataclass(frozen=True, slots=True)
class OrgBranding:
    """How an agency looks to its clients (M16.2). See `flotta.branding`."""

    org: str
    accent: str | None
    logo_type: str | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class OrgAlerts:
    """Where an org's alerts go, besides its owners. See `flotta.alerts`."""

    org: str
    alert_email: str | None
    webhook_url: str | None
    webhook_nonce: str | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class NotificationSetting:
    """An owner's choice for one event on one channel. See `flotta.notifications`."""

    org: str
    event: str
    channel: str
    enabled: bool
    #: `agency` (owners and members) or `owners`.
    audience: str
    updated_at: str
    updated_by: str | None


@dataclass(frozen=True, slots=True)
class AlertDelivery:
    """One alert to one place, and how it went. See `flotta.alerts`."""

    id: str
    org: str
    event_id: str
    channel: str
    target: str
    status: str
    attempts: int
    next_attempt_at: int
    last_error: str | None
    created_at: str
    finished_at: str | None


@dataclass(frozen=True, slots=True)
class Budget:
    """A limit on spend. See `migrations._budgets` and `flotta.budgets`."""

    id: str
    org: str
    client: str | None
    box: str | None
    period: str
    limit_eur_nano: int
    soft_pct: float
    action: str
    fallback_model: str | None
    updated_at: str
    #: The starting cap a self-serve approval gives an org (FLOTTA-185): its own
    #: row, which its owners cannot change, until billing or the operator lifts
    #: it. See `FleetStore.decide_org` and `lift_starting_cap`.
    starting_cap: bool = False
    #: The org's spend ceiling (FLOTTA-241), made from its row by
    #: `ceiling_budget` and never stored here: period `billing`.
    ceiling: bool = False
    #: The founding trial's model cap (see `flotta.founding`). Its own row,
    #: which owners cannot change. `period` stays `month` so the table's check
    #: still holds; the window is the trial, and it stops nothing once the
    #: trial has ended.
    trial_cap: bool = False


@dataclass(frozen=True, slots=True)
class ArchitectChat:
    """One person's conversation with the Architect, in one org (FLOTTA-250)."""

    id: str
    org: str
    user_id: str
    title: str
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class ArchitectMessage:
    """One message of a chat. `content` is JSON the front end wrote, kept as text."""

    id: str
    chat_id: str
    seq: int
    role: str
    content: str
    created_at: str


def _architect_chat(row: Any) -> ArchitectChat:
    return ArchitectChat(
        row["id"], row["org_id"], row["user_id"], row["title"], row["created_at"], row["updated_at"]
    )


class ArchitectChatFullError(RuntimeError):
    """A person has as many chats, or a chat as many messages, as are kept."""


@dataclass(frozen=True, slots=True)
class AgentTool:
    """A prepared task an agency gave an agent (FLOTTA-284, `flotta.agent_tools`)."""

    id: str
    box_id: str
    name: str
    description: str
    icon: str
    #: What the agent is told, with `{Label}` for each field's answer.
    prompt: str
    fields: list[dict[str, Any]]
    #: The topic it was made from, if any (`flotta.topics`).
    topic_id: str | None
    created_at: str
    updated_at: str


class ToolLimitError(RuntimeError):
    """An agent has as many tools as are kept."""


@dataclass(frozen=True, slots=True)
class Embed:
    """An agent's embed on a client's website (FLOTTA-288, `flotta.embed`).

    `badge` is the agency's choice; whether a visitor sees the badge is
    `badge or caps["badge_locked"]`, decided where the caps are known.
    """

    box_id: str
    enabled: bool
    #: When it was last turned on: the order of "the oldest keep serving".
    enabled_at: str | None
    public_prompt: str
    greeting: str
    starters: tuple[str, ...]
    title: str
    accent: str
    position: str
    badge: bool
    model_override: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class EmbedKey:
    """A public key a snippet names. Not a secret: an identifier."""

    id: str
    box_id: str
    public_key: str
    created_at: str
    revoked_at: str | None


@dataclass(frozen=True, slots=True)
class EmbedConversation:
    """One visitor's conversation with an embedded agent.

    `address_hash` is the store's own, for rate limits: never shown, and never
    the address it was made from (`flotta.embed.config.address_hash`).
    """

    id: str
    box_id: str
    visitor_id: str
    origin: str
    page_url: str
    started_at: str
    last_at: str
    turn_count: int
    address_hash: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class EmbedMessage:
    """What a visitor said, or what they were told."""

    id: str
    box_id: str
    conversation_id: str
    role: str
    text: str
    citations: list[dict[str, Any]]
    created_at: str
    #: The turn that answered, once the embed service records turns (FLOTTA-289).
    turn_id: str | None = None
    #: An answer the visitor stopped, or lost, part-way: what had arrived.
    interrupted: bool = False


#: Who speaks in an embed conversation.
EMBED_ROLES = ("visitor", "assistant")

#: Where a visitor turn is (FLOTTA-289). `queued` and `running` are in flight;
#: the rest are where a turn ended: answered, stopped part-way, cancelled,
#: given up on in the queue (`busy`) or failed (`error_code` says why).
EMBED_TURN_IN_FLIGHT = ("queued", "running")
EMBED_TURN_ENDS = ("done", "interrupted", "cancelled", "busy", "failed")

#: How much of a visitor's question a list of conversations shows (FLOTTA-293).
QUESTION_SAID_MAX = 200


#: A conversation's status in a list, which a list may be filtered by (FLOTTA-297).
EMBED_CONVERSATION_STATUSES = ("in_progress", "answered", "failed", "cut_short", "busy")

_STATUS_OF_TURN = {
    "done": "answered",
    "failed": "failed",
    "interrupted": "cut_short",
    "cancelled": "cut_short",
    "busy": "busy",
}


def _conversation_status(statuses: Sequence[str]) -> str | None:
    """A conversation's status in a list (FLOTTA-293), from its turns'
    statuses oldest first: `in_progress` while one is queued or running,
    else how its latest turn ended. A turn that failed and was followed by
    answers is history, not the conversation's state."""
    if any(st in EMBED_TURN_IN_FLIGHT for st in statuses):
        return "in_progress"
    return _STATUS_OF_TURN.get(statuses[-1]) if statuses else None


@dataclass(frozen=True, slots=True)
class EmbedTurn:
    """One visitor turn, from the moment it was queued (`flotta.embed.runtime`)."""

    id: str
    box_id: str
    conversation_id: str
    status: str
    enqueued_at: str
    started_at: str | None
    finished_at: str | None
    error_code: str | None
    #: Its model calls summed, once their rows have settled; `None` until then.
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_eur_nano: int | None = None


class EmbedTurnInProgress(RuntimeError):
    """A conversation already has a turn queued or running."""

    def __init__(self, turn_id: str) -> None:
        super().__init__(f"turn {turn_id} is still in progress")
        self.turn_id = turn_id


#: Where an embed's skill came from: read off the agent, or written by the agency.
EMBED_SKILL_SOURCES = ("agent", "agency")


@dataclass(frozen=True, slots=True)
class EmbedSkill:
    """An instruction-only skill a visitor's turn is given: text, never code."""

    box_id: str
    name: str
    description: str
    instructions: str
    source: str
    created_at: str
    updated_at: str


EMBED_ACTION_TARGETS = ("webhook", "connector")
EMBED_ACTION_RUN_STATUSES = ("queued", "running", "succeeded", "failed")

#: A run that counts toward the caps: anything but a refusal at a cap, which
#: sent nothing. Counting refusals would let one visitor who keeps asking hold
#: the whole embed at its day's cap.
#: (`substr`, not `LIKE '...%'`: a literal `%` is a placeholder to psycopg.)
_WENT_OUT = "(error IS NULL OR substr(error, 1, 7) <> 'capped:')"
#: Why a build ended that is not a verdict on its Hermes: a restart cut it
#: short, or staging could not run the test. Passed as parameters, never
#: written into the SQL, for the same reason as above: psycopg read the `%`
#: of `LIKE '...%'` as a placeholder, and automatic updates failed on
#: production (FLOTTA-328).
_NOT_A_VERDICT = ("the control plane restarted%", "staging could not run the test%")
_A_VERDICT = "(error IS NULL OR (error NOT LIKE ? AND error NOT LIKE ?))"


def _same_commit(commit: str | None) -> str:
    """This commit, or none: chosen here, because Postgres cannot type a bare
    `? IS NULL` and refused the query (FLOTTA-328)."""
    return "commit_sha IS NULL" if commit is None else "commit_sha = ?"


def _commit_params(commit: str | None) -> tuple[str, ...]:
    return () if commit is None else (commit,)


#: Why a run ended that its turn did not finish.
INTERRUPTED_ACTION = "interrupted: it may or may not have reached the target"


def new_embed_action_id() -> str:
    return f"ea-{uuid.uuid4().hex[:24]}"


@dataclass(frozen=True, slots=True)
class EmbedAction:
    """A job an embed may do for a visitor (FLOTTA-296, `flotta.embed.actions`).

    `secret` is sealed (`flotta.sealed`) and never leaves the store but to
    the code that signs a delivery with it."""

    id: str
    box_id: str
    name: str
    title: str
    description: str
    schema: dict[str, Any]
    target_kind: str
    url: str | None
    secret: str | None
    server: str | None
    tool: str | None
    enabled: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class EmbedActionRun:
    """One call of an action, a test, or a refusal at a cap: the audit log."""

    id: str
    action_id: str
    action_name: str
    box_id: str
    conversation_id: str | None
    turn_id: str | None
    test: bool
    idempotency_key: str
    status: str
    request: dict[str, Any]
    result: str | None
    error: str | None
    attempts: int
    created_at: str
    finished_at: str | None


class EmbedActionExists(StoreError):
    """An embed already has an action of this name."""


class KbSourceExists(StoreError):
    """An agent's knowledge already has a source for this site."""


@dataclass(frozen=True, slots=True)
class KbSource:
    """A site to crawl or a file uploaded, in an agent's knowledge (FLOTTA-290)."""

    id: str
    box_id: str
    kind: str
    name: str
    url: str | None
    status: str
    error: str | None
    options: dict[str, Any]
    pages: int
    chunks: int
    bytes: int
    job: str
    claimed_at: str | None
    next_try_at: str | None
    last_indexed_at: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class KbDoc:
    """A page, a file or one page of a PDF, as its source was last read."""

    id: str
    source_id: str
    url: str | None
    title: str
    page: int | None
    status: str
    note: str
    thin: bool
    chars: int
    content_hash: str
    fetched_at: str


@dataclass(frozen=True, slots=True)
class KbPassage:
    """A passage to keep: its citation title and its text."""

    title: str
    text: str


def _kb_source_from_row(row: Any) -> KbSource:
    try:
        options = json.loads(row["options_json"] or "{}")
    except ValueError:
        options = {}
    return KbSource(
        id=row["id"],
        box_id=row["box_id"],
        kind=row["kind"],
        name=row["name"],
        url=row["url"],
        status=row["status"],
        error=row["error"],
        options=options if isinstance(options, dict) else {},
        pages=int(row["pages"]),
        chunks=int(row["chunks"]),
        bytes=int(row["bytes"]),
        job=row["job"],
        claimed_at=row["claimed_at"],
        next_try_at=row["next_try_at"],
        last_indexed_at=row["last_indexed_at"],
        created_at=row["created_at"],
    )


def _kb_doc_from_row(row: Any) -> KbDoc:
    return KbDoc(
        id=row["id"],
        source_id=row["source_id"],
        url=row["url"],
        title=row["title"],
        page=row["page"],
        status=row["status"],
        note=row["note"],
        thin=bool(row["thin"]),
        chars=int(row["chars"]),
        content_hash=row["content_hash"],
        fetched_at=row["fetched_at"],
    )


@dataclass(frozen=True, slots=True)
class Topic:
    """Something an org's clients' people ask its agents about (FLOTTA-283)."""

    id: str
    org: str
    name: str
    #: One ask that says it, short: a client's person's own words.
    example: str
    created_at: str


@dataclass(frozen=True, slots=True)
class Ask:
    """One ask waiting to be grouped: the run it is, what was said, and how
    often a model has read it and put it under nothing."""

    run_id: str
    prompt: str
    tries: int


@dataclass(frozen=True, slots=True)
class TopicCount:
    """How often one topic (or none) was asked of one agent of one client, in a
    period and in the one before it."""

    topic_id: str | None
    box_id: str
    client_id: str
    asked: int
    asked_before: int


@dataclass(frozen=True, slots=True)
class TopicRun:
    """Where the grouping of an org's asks stands: when it last ran and how."""

    org: str
    ran_at: str
    outcome: str


@dataclass(frozen=True, slots=True)
class Spend:
    """A sum over the ledger. `unpriced` counts rows with no euro cost, which
    `eur_nano` is short by: a budget check has to treat that as unknown."""

    eur_nano: int
    unpriced: int


#: What usage can be summed by, as the SQL for each. Only ever these strings reach a query.
USAGE_GROUPS: dict[str, str] = {
    "day": "substr(at, 1, 10)",
    "client": "client_id",
    "box": "box_id",
    "kind": "kind",
    "model": "model",
    "requested_model": "requested_model",
    # Whose provider key paid (FLOTTA-102): billing resells only the fleet's.
    "key_scope": "key_scope",
}


@dataclass(frozen=True, slots=True)
class UsageSum:
    """The ledger added up, for one value of whatever it was grouped by. `flotta.usage_report`."""

    group: dict[str, str | None]
    eur_nano: int
    machine_eur_nano: int
    unpriced: int
    calls: int
    tokens_in: int
    tokens_out: int
    tokens_cached: int
    machine_seconds: int


#: `Org.suspended_by`: the hosted product's billing made the suspension, or
#: the operator did (FLOTTA-190). Who exactly is on the agents' timelines.
BILLING = "billing"
OPERATOR = "operator"


class HeldByOperatorError(InvalidTransitionError):
    """Billing asked to lift a suspension the operator made, which only the operator lifts."""


class BuildInProgressError(RuntimeError):
    """Another update is already running."""


class UpgradeBusyError(RuntimeError):
    """An upgrade of this agent is being applied now, so another cannot replace it."""

    def __init__(self, message: str, upgrade: Upgrade) -> None:
        super().__init__(message)
        self.upgrade = upgrade


#: Standing instructions are carried to the box as an environment value at
#: creation, and Fly machine config is JSON with practical limits. A system
#: prompt is a few KB; this is a ceiling, not a target.
INSTRUCTIONS_MAX = 16_000
DISPLAY_NAME_MAX = 80
DESCRIPTION_MAX = 500


#: The event that says an agent's standing instructions were rewritten on its
#: volume. Named once because the writer and the reader must agree, and a typo
#: in either is a silent "never changed" rather than an error.
INSTRUCTIONS_CHANGED = "instructions_changed"


class InvalidBoxMetaError(ValueError):
    """A display name, description or instructions that cannot be stored."""


_TEMPLATE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


def validate_template(raw: Any) -> str | None:
    """The name of the template an agent was made from, or `None` for none.

    A short slug, because it is shown and filtered on. The templates
    themselves are the caller's (the web app's): the control plane keeps the
    name it is given and does not know what a template sets.
    """
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not _TEMPLATE_ID.fullmatch(raw):
        raise InvalidBoxMetaError(
            "template is a short name in lower case letters, digits and hyphens"
        )
    return raw


def validate_box_meta(
    display_name: str | None, description: str | None, instructions: str | None
) -> tuple[str | None, str | None, str | None]:
    """Normalise the three, or raise. Empty becomes None — "no description"
    is a real state and must not be stored as an empty string that renders as
    a blank line."""
    out: list[str | None] = []
    for value, limit, what in (
        (display_name, DISPLAY_NAME_MAX, "display name"),
        (description, DESCRIPTION_MAX, "description"),
        (instructions, INSTRUCTIONS_MAX, "instructions"),
    ):
        cleaned = (value or "").strip() or None
        if cleaned is not None and len(cleaned) > limit:
            raise InvalidBoxMetaError(f"{what} is too long ({len(cleaned)} > {limit} characters)")
        if cleaned is not None and "\x00" in cleaned:
            raise InvalidBoxMetaError(f"{what} contains a NUL byte")
        out.append(cleaned)
    return out[0], out[1], out[2]


@dataclass(frozen=True, slots=True)
class BoxMeta:
    """Who an agent is. See the `box_meta` table for why it is not on `boxes`."""

    box_id: str
    display_name: str | None
    description: str | None
    instructions: str | None
    updated_at: str


#: What an agent's page shows before anyone has said anything (FLOTTA-279): a
#: welcome in the agent's voice, and a few prompts to start from. A front end
#: draws them; they are never sent to the agent. A starter is a button's
#: label, so it is one line.
WELCOME_MAX = 600
STARTERS_MAX = 3
STARTER_MAX = 140


def validate_greeting(welcome: Any, starters: Any) -> tuple[str | None, tuple[str, ...]]:
    """A welcome and its starters, tidied, or `InvalidBoxMetaError`.

    Empty becomes nothing, as `validate_box_meta` has it: a blank welcome is
    no welcome, and a blank starter is dropped, not kept as an empty button.
    """
    if welcome is not None and not isinstance(welcome, str):
        raise InvalidBoxMetaError("welcome is text")
    cleaned = (welcome or "").strip() or None
    if cleaned is not None and len(cleaned) > WELCOME_MAX:
        raise InvalidBoxMetaError(
            f"welcome is too long ({len(cleaned)} > {WELCOME_MAX} characters)"
        )
    if cleaned is not None and "\x00" in cleaned:
        raise InvalidBoxMetaError("welcome contains a NUL byte")
    if starters is None:
        starters = ()
    if isinstance(starters, str) or not isinstance(starters, (list, tuple)):
        raise InvalidBoxMetaError("starters is a list of short prompts")
    kept: list[str] = []
    for item in starters:
        if not isinstance(item, str):
            raise InvalidBoxMetaError("a starter is text")
        # One line: a starter is a button's label and the message it sends.
        line = " ".join(item.split())
        if not line:
            continue
        if len(line) > STARTER_MAX:
            raise InvalidBoxMetaError(
                f"a starter is too long ({len(line)} > {STARTER_MAX} characters)"
            )
        if "\x00" in line:
            raise InvalidBoxMetaError("a starter contains a NUL byte")
        if line not in kept:
            kept.append(line)
    if len(kept) > STARTERS_MAX:
        raise InvalidBoxMetaError(f"at most {STARTERS_MAX} starters, got {len(kept)}")
    return cleaned, tuple(kept)


@dataclass(frozen=True, slots=True)
class BoxGreeting:
    """How an agent opens a new conversation. See `validate_greeting`."""

    box_id: str
    welcome: str | None
    starters: tuple[str, ...]
    updated_at: str


#: An upgrade request that has not finished: waiting its turn, or being applied.
UPGRADE_OPEN = ("queued", "snapshotting", "applying", "verifying", "rolling_back")
#: Being applied right now. A control plane holds the agent's lease for these.
UPGRADE_IN_FLIGHT = ("snapshotting", "applying", "verifying", "rolling_back")
#: Finished, one way or another.
UPGRADE_FINISHED = ("done", "rolled_back", "failed", "canceled", "superseded")


@dataclass(frozen=True, slots=True)
class Upgrade:
    """One request to move one agent onto one image (FLOTTA-319, `flotta.upgrades`)."""

    id: str
    box_id: str
    org_id: str
    image: str
    previous_image: str | None
    reason: str
    requested_by: str | None
    rollout_id: str | None
    canary: bool
    state: str
    waiting: str | None
    waiting_since: str | None
    attempts: int
    snapshot_id: str | None
    detail: str | None
    error: str | None
    created_at: str
    updated_at: str
    started_at: str | None
    finished_at: str | None

    @property
    def open(self) -> bool:
        return self.state in UPGRADE_OPEN


@dataclass(frozen=True, slots=True)
class Rollout:
    """Every agent onto one image, the operator's own first (FLOTTA-319)."""

    id: str
    image: str
    hermes_ref: str | None
    build_id: str | None
    state: str
    requested_by: str | None
    error: str | None
    created_at: str
    finished_at: str | None


@dataclass(frozen=True, slots=True)
class Lease:
    """Who is changing an agent's machine right now, and until when."""

    box_id: str
    holder: str
    what: str
    acquired_at: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class Build:
    """One attempt to build the fleet's box image."""

    id: str
    hermes_ref: str
    status: str
    image: str | None
    error: str | None
    started_at: str
    finished_at: str | None
    #: What to do once the image exists (FLOTTA-320): `{"all": true}`,
    #: `{"boxes": [...]}`, `{"auto": true}`, or any of them together.
    after: dict | None = None
    #: The flotta commit the image is built at.
    commit: str | None = None
    requested_by: str | None = None
    #: How staging's test of this Hermes went: `passed`, `failed`, `skipped`,
    #: or `None` before it ran; `tested` says what it saw.
    test_state: str | None = None
    tested: str | None = None


@dataclass(frozen=True, slots=True)
class HermesTest:
    """A staging control plane trying a Hermes for a production that asked (FLOTTA-320)."""

    id: str
    hermes_ref: str
    #: `building`, `upgrading`, `replying`, then `passed` or `failed`.
    state: str
    image: str | None
    detail: str | None
    error: str | None
    upgrade_ids: list[str]
    created_at: str
    updated_at: str
    finished_at: str | None


#: A build still at work: one at a time (`start_build`).
BUILD_ACTIVE = ("testing", "building", "rolling")
#: Hermes tests still at work.
HERMES_TEST_ACTIVE = ("building", "upgrading", "replying")


def merge_after(first: dict | None, second: dict | None) -> dict:
    """Two builds' follow-ups as one: every agent wins, agent lists join."""
    merged: dict = {}
    boxes: list[str] = []
    for part in (first or {}, second or {}):
        if part.get("all"):
            merged["all"] = True
        if part.get("auto"):
            merged["auto"] = True
        for box_id in part.get("boxes") or []:
            if box_id not in boxes:
                boxes.append(str(box_id))
    if boxes:
        merged["boxes"] = boxes
    return merged


@dataclass(frozen=True, slots=True)
class McpConnection:
    """An org's credential for one MCP server, or one client's, still sealed (FLOTTA-125)."""

    org_id: str
    #: The client whose own connection this is, or `''` for the agency's.
    client_id: str
    server: str
    #: `bearer`, `api_key` or `oauth`: the catalogue's auth when it was connected.
    kind: str
    credential: str
    #: `ok`, or `broken` once the provider refused a refresh.
    status: str
    detail: str | None
    connected_by: str | None
    created_at: str
    updated_at: str
    #: The server's URL when it was connected; `None` for one made before that was kept.
    server_url: str | None = None


@dataclass(frozen=True, slots=True)
class McpFlow:
    """An OAuth sign-in between its start and its claim (`flotta.mcp_oauth`)."""

    id: str
    org_id: str
    server: str
    subject: str
    sealed: str
    return_to: str | None
    created_at: str
    #: The client the sign-in connects, or `None` for the org itself.
    client_id: str | None = None


@dataclass(frozen=True, slots=True)
class McpGrant:
    box_id: str
    server: str
    #: JSON list of tool names, or `None` for every tool the catalogue allows.
    tools: str | None
    ask_first: bool
    updated_at: str


@dataclass(frozen=True, slots=True)
class McpCall:
    id: str
    box_id: str
    org_id: str
    client_id: str
    server: str
    tool: str
    status: str
    at: str
    #: Whose connection served it, `org` or `client`; `None` if none was read.
    account: str | None = None


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _instant(moment: datetime) -> str:
    """`moment` the way `_utcnow` writes one, so timestamps compare as text."""
    if moment.tzinfo is None:
        raise ValueError(f"{moment!r} has no timezone, so it is no particular moment")
    return moment.astimezone(UTC).isoformat()


def _check_status(kind: EntityKind, status: str) -> None:
    """Validate a status against the vocabulary for `kind`.

    One function, three vocabularies — share the code, not the words.
    """
    allowed = _STATUSES[kind]
    if status not in allowed:
        raise InvalidStatusError(
            f"unknown {kind} status {status!r}; expected one of {sorted(allowed)}"
        )


def _check_transition(kind: EntityKind, entity_id: str, current: str, target: str) -> None:
    if target not in _TRANSITIONS[kind][current]:
        raise InvalidTransitionError(
            f"{kind} {entity_id}: illegal transition {current!r} -> {target!r}"
        )


def is_terminal(kind: EntityKind, status: str) -> bool:
    """Whether `status` is terminal for that entity kind."""
    return status in _TERMINAL[kind]


def _resolve_target(db_path: str | Path | None) -> tuple[str | Path | None, str | None]:
    """What `FleetStore(db_path)` opens: the path it was given or `$FLOTTA_STORE`,
    and `$FLOTTA_DATABASE_URL` (or the path itself) when that is a URL."""
    if db_path is None:
        db_path = os.environ.get(STORE_ENV_VAR, "").strip() or None
    return db_path, db.resolve_url(str(db_path) if db_path is not None else None)


def postgres_target(db_path: str | Path | None = None) -> str | None:
    """The Postgres URL `FleetStore(db_path)` would open, or None for SQLite.

    The same resolution the constructor uses, so a caller that remembers which
    stores it has prepared (`control.app._store_factory`) keys on exactly what
    gets opened.
    """
    _, url = _resolve_target(db_path)
    return url if db.is_postgres_url(url) else None


class FleetStore:
    """Fleet-state store bound to one SQLite database file (or ':memory:')."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        prepare: bool = True,
        reuse: bool = False,
        connect_timeout: float | None = None,
        statement_timeout_ms: int | None = None,
    ) -> None:
        """Open the fleet store.

        Takes a SQLite path or a `postgres://` URL — the same value
        `$FLOTTA_DATABASE_URL` carries, so one variable configures the store and
        there is no way to say two contradictory things. SQLite stays the
        default so local work and the whole test suite need no server.

        `prepare=False` only connects: it neither lays the schema nor applies
        migrations, so it is for a caller that has already opened this same
        store once with `prepare=True` in this process. That caller is the
        control plane (`control.app._store_factory`), which opens a store per
        request. **On Postgres preparing is not free:** it takes a fleet-wide
        advisory lock and runs the whole schema script under it, so every
        request queued behind every other one, and a page asking ten things at
        once got its answers one at a time, about a second apart on Render.

        `reuse=True` takes an idle Postgres connection this process kept, and
        `close()` keeps this one for the next store (`db.connect`). Also the
        control plane's: connecting was most of a request's CPU (FLOTTA-178).
        SQLite ignores it.

        `connect_timeout` and `statement_timeout_ms` bound this connection
        alone. The public founding count passes them and does not reuse the
        pool. Left unset, a connection waits as it always has.
        """
        db_path, url = _resolve_target(db_path)
        self.is_postgres = db.is_postgres_url(url)
        #: What this store was opened with, so a caller can open a *second*
        #: connection to the same place — which is the only way to test that
        #: the concurrency guard actually serialises anything.
        self._url = url or str(db_path or DEFAULT_DB_PATH)
        self._release_statement_timeout = False
        self._statement_timeout_s = (
            None if statement_timeout_ms is None else statement_timeout_ms / 1000
        )
        self._conn = db.connect(
            url or db_path or DEFAULT_DB_PATH, reuse=reuse, connect_timeout=connect_timeout
        )
        if not prepare:
            self.migrations_applied: list[int] = []
            self._arm_statement_timeout()
            return
        if not self.is_postgres:
            # A pre-M0 file is refused rather than rendered as an empty fleet.
            # Postgres cannot be in that state: there is no legacy deployment.
            self._check_not_legacy(db_path if db_path is not None else DEFAULT_DB_PATH)
        dialect = "postgres" if self.is_postgres else "sqlite"
        # The statement limit is applied after the schema, so a migration is
        # not cut off by the public count's couple of seconds.
        # The baseline, then the numbered steps on top of it. The baseline is
        # frozen for the tables it has: a column change to one of them is a
        # migration, or a fresh store and an upgraded one would disagree.
        with self._conn.schema_lock():
            self._conn.executescript(_SCHEMA_TEMPLATE.format(events_id=_EVENTS_ID[dialect]))
        try:
            #: What opening this store applied — `flotta db migrate` reports it.
            self.migrations_applied = migrations.apply(self._conn, dialect=dialect)
            if MCP_BIND_MIGRATION in self.migrations_applied:
                self._bind_mcp_connections()
        except BaseException:
            self._conn.close()
            raise
        self._arm_statement_timeout()

    def _arm_statement_timeout(self) -> None:
        if self._statement_timeout_s is None:
            return
        try:
            self.bound_public_read(self._statement_timeout_s)
        except BaseException:
            self._conn.close()
            raise

    def _bind_mcp_connections(self) -> int:
        """Give every connection made before migration 24 the address it was made for.

        Run once, by whichever process applies that migration, from the catalogue
        in force then: the environment's, since nothing could store one before.
        A connection for a server not offered then stays unbound, and an unbound
        connection is never used (`flotta.mcp.connection_usable`), so a server
        removed and added back later with another address can't inherit it.
        """
        from flotta.mcp import catalogue_of

        servers, error = catalogue_of(self)
        if error:
            _log.error("MCP connections left unbound: the catalogue could not be read: %s", error)
            return 0
        bound = 0
        for server in servers.values():
            cursor = self._conn.execute(
                "UPDATE mcp_connections SET server_url = ? WHERE server = ? AND server_url IS NULL "
                "RETURNING server",
                (server.url, server.name),
            )
            bound += len(cursor.fetchall())
        return bound

    def _check_not_legacy(self, db_path: str | Path) -> None:
        """Refuse a pre-M0 store instead of rendering it as an empty fleet.

        The schema is created with ``CREATE TABLE IF NOT EXISTS``, so an old
        file is not rejected by SQLite — it quietly gains empty ``boxes`` /
        ``tasks`` tables beside the stale ``workers`` one and every surface
        reports "no boxes". "Wrong file" and "empty fleet" looking identical is
        the exact failure `_open_store` already exists to prevent; this closes
        the same hole one level down. A check is cheaper than the surprise.
        """
        row = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'workers'"
        ).fetchone()
        if row is None:
            return
        self._conn.close()
        raise LegacyStoreError(
            f"{db_path} is a pre-M0 fleet store (it has a `workers` table).\n"
            "There is no migration: v0.1 rows describe one-shot task runs and there is "
            "no box for them to become.\n"
            "Delete it and start fresh:\n"
            f"  rm -f {db_path} {db_path}-wal {db_path}-shm"
        )

    def bound_public_read(self, timeout_s: float) -> None:
        """Bound later statements on this connection to `timeout_s` seconds.

        `GET /public/founding` is the caller. Postgres sets `statement_timeout`
        and `close` clears it, so a connection handed back to the pool does
        not keep the limit. SQLite sets this connection's busy timeout, which
        ends with the connection.
        """
        ms = int(timeout_s * 1000)
        if self.is_postgres:
            self._conn.execute(
                "SELECT set_config('statement_timeout', ?, false)",
                (str(ms),),
            )
            self._release_statement_timeout = True
            return
        self._conn.execute(f"PRAGMA busy_timeout = {ms}")

    def close(self) -> None:
        if self._release_statement_timeout:
            self._release_statement_timeout = False
            try:
                self._conn.execute("SELECT set_config('statement_timeout', '0', false)")
            except Exception:
                # The count timed out, or the server stopped answering. Drop
                # the connection rather than return it to the pool still limited.
                if getattr(self._conn, "_reuse", False):
                    self._conn._reuse = False
        self._conn.close()

    def __enter__(self) -> FleetStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # -- boxes -------------------------------------------------------------

    def release_name(self, box_id: str) -> str | None:
        """Free a torn-down box's name for reuse. Returns the new name.

        `name` is UNIQUE across **every** row, torn-down ones included, because
        a name is the address: `flotta chat eng-a`, `eng-a.flotta.dev`. That is
        worth keeping — but it meant a name was spent the moment it was used,
        so destroying `eng-a` and wanting a fresh `eng-a` was impossible, and
        the attempt surfaced as a bare 500.

        The constraint stays and the tombstone moves out of the way: the row is
        renamed `<name>@<id>`, which is unique by construction because the id
        is. Its history is untouched — events are keyed by box id, so
        `flotta logs <id>` still shows everything the agent ever did.

        Idempotent: a row already carrying its own id is left alone, so tearing
        a box down twice does not stack suffixes.
        """
        box = self.get_box(box_id)
        if box is None or box.name.endswith(f"@{box.id}"):
            return None
        released = f"{box.name}@{box.id}"
        with self._conn.transaction(guard="boxes"):
            self._conn.execute("UPDATE boxes SET name = ? WHERE id = ?", (released, box.id))
        return released

    def create_box(
        self,
        name: str,
        *,
        org: str = DEFAULT_ORG,
        client: str = DEFAULT_CLIENT,
        box_id: str | None = None,
        runtime: str = "hermes",
        image: str | None = None,
    ) -> Box:
        """Insert a new box in status ``provisioning`` and return it.

        **What runs in it is written with it** (M17.1): `runtime="custom"`
        needs an `image` and an org whose operator turned custom images on,
        checked before the insert and under the same guard, so a refusal
        leaves no row holding the name and no box is ever re-labelled after
        it exists.

        **Capped by the org's agents limit** (FLOTTA-183): the count and the
        insert share `boxes`' guard, so two creates cannot both take the last
        slot, and `LimitReachedError` leaves no row. That is a plan's limit,
        and an org with none set (every org from before M15) has no cap. The
        fleet itself sets no cap: v0.1 capped worker creation at one because a
        worker was a running container, but a box is a machine you *have*,
        and the fleet arithmetic in the pivot doc assumes tens of them. What
        the fleet caps is concurrent execution — see `create_workspace`.

        The name is validated **here**, before the insert, so every caller
        inherits it — the CLI, ``POST /api/boxes`` and the app — rather than
        three checks that drift. Before the insert matters as much as where:
        a name that cannot work must not leave a row behind, and a row that
        goes terminal keeps its name forever (`release_name` runs only in
        `teardown_box`), so a refusal that wrote first would cost the caller
        the name they were about to correct.

        **`name` is what the agent is called in its client; the row stores its
        address** (`flotta.address`): `support` in the default org, and
        `support--acme--agency-x` in agency-x's client acme. So two orgs may
        both have a `support`, and neither row nor Fly app collides. The
        tenancy is written in the same statement as the name — there is no
        moment at which a box exists without an owner.

        No transaction around the client check: a client is deleted only with
        its org, by `purge_org`, long after the org closed, and a closed org
        creates nothing (FLOTTA-224); the insert cannot make one disappear.
        """
        org = validate_tenant_id(org, kind="org")
        client = validate_tenant_id(client, kind="client")
        label = box_label(name, org=org, client=client)
        if runtime not in RUNTIMES:
            raise InvalidBoxMetaError(f"runtime is one of {', '.join(RUNTIMES)}, not {runtime!r}")
        if runtime == "hermes":
            if image is not None:
                raise InvalidImageError("a Hermes agent runs the fleet's image; name none")
        else:
            image = validate_image_ref(image)
        if self.get_client(org, client) is None:
            raise UnknownEntityError(f"org {org!r} has no client {client!r}")
        bid = box_id or f"b-{uuid.uuid4().hex[:12]}"
        try:
            # Under the boxes guard, so the count and the insert are one step:
            # two creates racing for an org's last agent cannot both see it
            # free (FLOTTA-183).
            with self._conn.transaction(guard="boxes"):
                # The guard M12.4 rests on, here because every way to make an
                # agent writes this row first: a pending org's agent never gets
                # one, so it never gets a machine either. The org's limit on
                # agents is held the same way, for the same reason.
                self.require_active_org(org)
                self._check_room(org, "agents")
                if runtime == "custom":
                    self.require_custom_images(org)
                # A Hermes row names no runtime: the column's default is
                # Hermes, and a store part-way through its migrations, before
                # 42, has no such column (the migration tests write one). One
                # statement either way, which the pending-org ratchet counts.
                extra = "" if runtime == "hermes" else ", runtime, image"
                values = () if runtime == "hermes" else (runtime, image)
                self._conn.execute(
                    f"INSERT INTO boxes (id, name, status, created_at, org_id, client_id{extra}) "
                    f"VALUES ({', '.join('?' for _ in range(6 + len(values)))})",
                    (bid, label, "provisioning", _utcnow(), org, client, *values),
                )
        except db.UniqueViolation as exc:
            # Two different collisions land here. Reporting a duplicate *id* as
            # a duplicate *name* sends the caller looking for the wrong thing —
            # they would rename and hit the same wall.
            if self.get_box(bid) is not None:
                raise DuplicateBoxError(f"a box with id {bid!r} already exists") from exc
            holder = self.get_box_by_name(label)
            if holder is not None and holder.status in BOX_TERMINAL:
                # Not in the fleet list, so "already exists" names something
                # nobody can see (FLOTTA-30). It is a torn-down agent whose name
                # was kept because its machine may still be there.
                raise DuplicateBoxError(
                    f"the name {label!r} is still held by agent {holder.id}, which is torn "
                    "down but may have left its machine behind (its provision failed, or "
                    f"destroying it did). `flotta kill {holder.id}` removes what is left and "
                    "frees the name; until then, use another name."
                ) from exc
            raise DuplicateBoxError(f"a box named {label!r} already exists") from exc
        return self._get_box_or_raise(bid)

    def update_box_status(self, box_id: str, status: str, *, endpoint: str | None = None) -> Box:
        """Move a box to ``status``, validating the transition.

        ``destroyed_at`` is stamped on entering ``torn_down`` and nowhere else.
        A box that stops has not finished — that is the whole point of
        ``stopped``, and stamping it would be the old task-shaped thinking
        leaking into the machine's row.
        """
        _check_status("box", status)
        # `guard` serialises this read-check-write against concurrent writers:
        # BEGIN IMMEDIATE on SQLite, an explicit table lock on Postgres. Without
        # it two callers can both read the current status and both act on it.
        with self._conn.transaction(guard="boxes"):
            current = self._get_box_or_raise(box_id)
            _check_transition("box", box_id, current.status, status)
            destroyed_at = current.destroyed_at
            if destroyed_at is None and status == "torn_down":
                destroyed_at = _utcnow()
            self._conn.execute(
                """
                UPDATE boxes
                SET status = ?,
                    endpoint = COALESCE(?, endpoint),
                    destroyed_at = ?
                WHERE id = ?
                """,
                (status, endpoint, destroyed_at, box_id),
            )
            if status == "torn_down":
                # A destroyed agent's embed goes with it (FLOTTA-288): its key
                # stops naming anything, and what its visitors said is deleted
                # now, not at the org's purge, since nobody can reach it again.
                self._forget_embed(box_id)
                self._forget_knowledge(box_id)
        return self._get_box_or_raise(box_id)

    def get_box(self, box_id: str) -> Box | None:
        row = self._conn.execute("SELECT * FROM boxes WHERE id = ?", (box_id,)).fetchone()
        return _box_from_row(row) if row else None

    def get_box_by_name(self, name: str) -> Box | None:
        """Look a box up the way a human addresses it."""
        row = self._conn.execute("SELECT * FROM boxes WHERE name = ?", (name,)).fetchone()
        return _box_from_row(row) if row else None

    def list_boxes(self, status: str | None = None) -> list[Box]:
        """All boxes, newest first; optionally filtered by status."""
        if status is not None:
            _check_status("box", status)
            rows = self._conn.execute(
                "SELECT * FROM boxes WHERE status = ? ORDER BY created_at DESC, id DESC",
                (status,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM boxes ORDER BY created_at DESC, id DESC"
            ).fetchall()
        return [_box_from_row(r) for r in rows]

    def list_boxes_in(self, org: str, client: str | None = None) -> list[Box]:
        """One org's boxes, or one client's, newest first (M11.6a).

        What the control plane lists for a token; `list_boxes` is the whole
        store, which only the operator's CLI and the fleet-wide sweeps see.
        """
        if client is None:
            rows = self._conn.execute(
                "SELECT * FROM boxes WHERE org_id = ? ORDER BY created_at DESC, id DESC", (org,)
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM boxes WHERE org_id = ? AND client_id = ? "
                "ORDER BY created_at DESC, id DESC",
                (org, client),
            ).fetchall()
        return [_box_from_row(r) for r in rows]

    def count_active_boxes(self) -> int:
        """How many boxes are burning CPU (excludes ``stopped``)."""
        placeholders = ",".join("?" * len(BOX_ACTIVE))
        row = self._conn.execute(
            f"SELECT COUNT(*) AS n FROM boxes WHERE status IN ({placeholders})",
            tuple(sorted(BOX_ACTIVE)),
        ).fetchone()
        return int(row["n"])

    # -- tenancy (M11) -----------------------------------------------------

    def create_org(self, org_id: str, name: str, *, status: str = "active") -> Org:
        """Insert an org. Its id is part of every address in it, so it never changes.

        `active` unless said otherwise: the operator making an org is the
        approval. A sign-up makes a `pending` one (`sign_up`).
        """
        org_id = validate_tenant_id(org_id, kind="org")
        name = _tenant_name(name, kind="org")
        if status not in ORG_STATUSES:
            raise InvalidTenantError(
                f"unknown org status {status!r}; expected one of {ORG_STATUSES}"
            )
        try:
            self._conn.execute(
                "INSERT INTO orgs (id, name, created_at, status) VALUES (?, ?, ?, ?)",
                (org_id, name, _utcnow(), status),
            )
        except db.UniqueViolation as exc:
            raise DuplicateTenantError(f"an org {org_id!r} already exists") from exc
        org = self.get_org(org_id)
        assert org is not None
        return org

    def get_org(self, org_id: str) -> Org | None:
        row = self._conn.execute("SELECT * FROM orgs WHERE id = ?", (org_id,)).fetchone()
        return _org_from_row(row) if row else None

    def list_orgs(self, *, status: str | None = None) -> list[Org]:
        """Every org, oldest first — so the default one leads. Or those in `status`."""
        if status is None:
            rows = self._conn.execute("SELECT * FROM orgs ORDER BY created_at, id").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM orgs WHERE status = ? ORDER BY created_at, id", (status,)
            ).fetchall()
        return [_org_from_row(r) for r in rows]

    def require_active_org(self, org_id: str) -> Org:
        """`org_id`, if it may create agents; `OrgNotActiveError` if not."""
        org = self.get_org(org_id)
        if org is None:
            raise UnknownEntityError(f"no org with id {org_id!r}")
        if org.status != "active":
            raise OrgNotActiveError(
                f"org {org_id!r} is {org.status}: "
                + (
                    "it can create agents once the operator approves it"
                    if org.status == "pending"
                    else f"it cannot create agents; {SUSPENDED_HINT}"
                    if org.status == "suspended"
                    else f"it cannot create agents; {CLOSED_HINT}"
                    if org.status == "closed"
                    else "it cannot create agents"
                )
            )
        return org

    # -- limits (FLOTTA-183) -------------------------------------------------

    def org_counts(self, org_id: str) -> dict[str, int]:
        """What `org_id` holds of each of `LIMIT_KINDS`, as its limits count it.

        Clients are every client it has (deleted only with the org), seats its
        owners and members, agents its boxes that are not torn down, embeds
        those agents with an embed turned on.
        """
        clients = self._conn.execute(
            "SELECT COUNT(*) AS n FROM clients WHERE org_id = ?", (org_id,)
        ).fetchone()["n"]
        seats = self._conn.execute(
            "SELECT COUNT(*) AS n FROM memberships WHERE org_id = ? AND role IN ("
            + ", ".join("?" for _ in SEAT_ROLES)
            + ")",
            (org_id, *sorted(SEAT_ROLES)),
        ).fetchone()["n"]
        agents = self._conn.execute(
            "SELECT COUNT(*) AS n FROM boxes WHERE org_id = ? AND status NOT IN ("
            + ", ".join("?" for _ in BOX_TERMINAL)
            + ")",
            (org_id, *sorted(BOX_TERMINAL)),
        ).fetchone()["n"]
        embeds = self._conn.execute(
            "SELECT COUNT(*) AS n FROM box_embeds e JOIN boxes b ON b.id = e.box_id "
            "WHERE b.org_id = ? AND e.enabled = 1 AND b.status NOT IN ("
            + ", ".join("?" for _ in BOX_TERMINAL)
            + ")",
            (org_id, *sorted(BOX_TERMINAL)),
        ).fetchone()["n"]
        return {
            "clients": int(clients),
            "seats": int(seats),
            "agents": int(agents),
            "embeds": int(embeds),
        }

    def set_org_limits(self, org_id: str, limits: dict[str, int | None]) -> Org:
        """Set the limits named in `limits` (`clients`, `seats`, `agents`, `embeds`).

        A kind left out keeps its limit; `None` makes it unlimited. A limit
        below what the org holds is allowed: it refuses the next one and takes
        nothing away, which is what a plan changed downwards must do.
        """
        unknown = sorted(set(limits) - set(LIMIT_KINDS))
        if unknown:
            raise InvalidTenantError(
                f"unknown limit(s) {', '.join(unknown)}; expected {', '.join(LIMIT_KINDS)}"
            )
        for kind, value in limits.items():
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool) or value < 0
            ):
                raise InvalidTenantError(
                    f"a limit on {kind} is a whole number from 0, or null for none"
                )
        with self._conn.transaction(guard="orgs"):
            if self.get_org(org_id) is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            for kind, value in limits.items():
                # `kind` is one of LIMIT_KINDS, checked above: never caller text.
                self._conn.execute(f"UPDATE orgs SET max_{kind} = ? WHERE id = ?", (value, org_id))
        org = self.get_org(org_id)
        assert org is not None
        return org

    # -- spend ceilings (FLOTTA-241) -------------------------------------------

    def set_spend_ceiling(
        self, org_id: str, limit_eur_nano: int | None, *, by: str | None = None
    ) -> Org:
        """Decide the org's spend ceiling: an amount in euro nanos, or `None` for none.

        The operator's, or billing's. Deciding is final for the default: once
        set, `default_spend_ceiling` leaves it alone, whatever it is.
        """
        if limit_eur_nano is not None and limit_eur_nano <= 0:
            raise InvalidBudgetError("a spend ceiling must be more than zero, or none")
        with self._conn.transaction(guard="orgs"):
            org = self._ceiling_write(org_id, limit_eur_nano, by=by)
        return org

    def default_spend_ceiling(self, org_id: str, limit_eur_nano: int, *, by: str | None) -> bool:
        """Give the org `limit_eur_nano` as its ceiling if nobody has decided one.

        Returns whether it did. Billing calls this on every event for a paying
        self-serve org, so it must never change a ceiling already decided.
        """
        if limit_eur_nano <= 0:
            raise InvalidBudgetError("a spend ceiling must be more than zero")
        with self._conn.transaction(guard="orgs"):
            org = self.get_org(org_id)
            if org is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            if org.spend_ceiling_set_at is not None:
                return False
            self._ceiling_write(org_id, limit_eur_nano, by=by, default=True)
        return True

    def _ceiling_write(
        self, org_id: str, limit_eur_nano: int | None, *, by: str | None, default: bool = False
    ) -> Org:
        """The write and its event. The caller holds the transaction."""
        if self.get_org(org_id) is None:
            raise UnknownEntityError(f"no org with id {org_id!r}")
        self._conn.execute(
            "UPDATE orgs SET spend_ceiling_eur_nano = ?, spend_ceiling_set_at = ? WHERE id = ?",
            (limit_eur_nano, _utcnow(), org_id),
        )
        org = self.get_org(org_id)
        assert org is not None
        # On the budget timeline, beside the starting cap's events. `None` is
        # no ceiling, which has no budget to describe: the event says so.
        self.record_budget_event(
            ceiling_budget(org) or _no_ceiling(org_id),
            "spend_ceiling_set",
            period_start=datetime.now(UTC),
            payload={"limit_eur_nano": limit_eur_nano, "by": by, "default": default},
        )
        return org

    def set_billing_period(self, org_id: str, start: datetime) -> Org:
        """Record when the org's current billing period began (the ceiling's window)."""
        moment = _instant(start)
        with self._conn.transaction(guard="orgs"):
            if self.get_org(org_id) is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            self._conn.execute(
                "UPDATE orgs SET billing_period_from = ? WHERE id = ?", (moment, org_id)
            )
        org = self.get_org(org_id)
        assert org is not None
        return org

    def orgs_with_ceiling(self) -> list[Org]:
        """Every org with a spend ceiling, for the budget sweep."""
        rows = self._conn.execute(
            "SELECT * FROM orgs WHERE spend_ceiling_eur_nano IS NOT NULL ORDER BY id"
        ).fetchall()
        return [_org_from_row(r) for r in rows]

    def require_room(self, org_id: str, kind: str) -> None:
        """`LimitReachedError` unless `org_id` may have one more of `kind`.

        The early answer, for a caller about to spend something first (a
        `flyctl` probe, a link): the store's own writes check again under
        their guard, which is the check that holds (`_check_room`).
        """
        self._check_room(org_id, kind)

    def _check_room(self, org_id: str, kind: str, *, invited_except: str | None = None) -> None:
        """`LimitReachedError` unless `org_id` may have one more of `kind`.

        Where it is the check that holds, its caller holds the write guard that
        serialises the insert after it (`create_box`, `create_client`, and
        `add_membership` and `change_membership` under the users guard), so
        two creates cannot both see the last slot free. An invite is checked
        when it is sent without one, and again, under the guard, when it is
        redeemed: two invites sent at once can both go out, and only as many
        people as there are seats can join. For seats,
        `invited_except` counts the org's other open invites to a seat as well,
        leaving out that address's own: sending an invite is promising a seat.
        """
        org = self.get_org(org_id)
        if org is None:
            raise UnknownEntityError(f"no org with id {org_id!r}")
        limit = org.limit(kind)
        if limit is None and kind == "embeds" and org.id != DEFAULT_ORG:
            # Embeds are on a plan or not at all (FLOTTA-288): an org nobody set
            # a number for has none, where for the other kinds none is no limit.
            raise LimitReachedError(org_id, kind, 0, self.org_counts(org_id)[kind])
        if limit is None:
            return
        count = self.org_counts(org_id)[kind]
        if kind == "seats" and invited_except is not None:
            count += sum(
                1
                for invite in self.open_invites(org_id)
                if not invite.expired
                and invite.role in SEAT_ROLES
                and invite.email != invited_except
            )
        if count >= limit:
            raise LimitReachedError(org_id, kind, limit, count)

    def decide_org(
        self,
        org_id: str,
        *,
        approve: bool,
        reason: str | None = None,
        starting_cap_eur_nano: int | None = None,
        by: str | None = None,
        now: datetime | None = None,
    ) -> Org:
        """Approve or decline a pending org. Once: both answers are final.

        A decline keeps `reason`, the operator's words, on the org.

        `starting_cap_eur_nano` approves it with a starting cap (FLOTTA-185): an
        org-wide monthly model budget that pauses at that many euros, written in
        the same transaction, so an org approved this way is never active
        without it. What a self-serve approval (`org:govern`) always passes:
        every model call is on the fleet's key, and a card that pays one month
        and is then disputed would otherwise spend it without bound.

        Under the same locks a sign-up redeem takes, in that order (`orgs`,
        then `users`, then `login_links`), so an approval cannot deadlock a
        redeem or a close, and two approvals cannot both read four founding
        orgs and both become the fifth.

        Approving a founding org opens its trial in the same transaction: 30
        days, and a pause at EUR 20 of model use. It does not open one twice.
        It is also when the founding place is taken. Five approved founding
        orgs is the cap; a sixth stays pending and raises `FoundingClosedError`.
        Pending and declined orgs are not in that count.
        """
        from flotta.founding import FOUNDING_CAP, FOUNDING_PLAN

        moment = now or datetime.now(UTC)
        # `orgs`, then `users`, then `login_links`, as `sign_up_from_link`.
        # `close_org` locks the first two of those. Any other order deadlocks
        # one of them against this decision on Postgres.
        with self._conn.transaction(guard=("orgs", "users", "login_links")):
            org = self.get_org(org_id)
            if org is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            if org.status != "pending":
                raise InvalidTransitionError(
                    f"org {org_id!r} is {org.status}, not pending; there is nothing to decide"
                )
            # Before the update, so this org is still pending and not in the
            # count, and a replay of one already approved stays "not pending"
            # rather than "full".
            if approve and org.plan == FOUNDING_PLAN and self._founding_count() >= FOUNDING_CAP:
                raise FoundingClosedError("Founding Studio is full")
            self._conn.execute(
                "UPDATE orgs SET status = ?, decline_reason = ? WHERE id = ?",
                ("active" if approve else "declined", None if approve else reason, org_id),
            )
            if approve and starting_cap_eur_nano is not None:
                self._set_starting_cap(org_id, starting_cap_eur_nano, by=by)
            if approve:
                self._open_founding_trial(org_id, moment)
        decided = self.get_org(org_id)
        assert decided is not None
        return decided

    def _open_founding_trial(self, org_id: str, moment: datetime) -> None:
        """Start `org_id`'s founding trial, if it is a founding org and has none.

        The caller holds the orgs guard, inside the approval. The budget is a
        month row with `trial_cap` set: the period check only allows day and
        month, and the window the gateway uses is the trial itself.
        """
        from flotta.founding import FOUNDING_PLAN, TRIAL_DAYS, TRIAL_LIMIT_EUR_NANO, trial_id

        org = self.get_org(org_id)
        if org is None or org.plan != FOUNDING_PLAN or org.trial_from:
            return
        end = moment + timedelta(days=TRIAL_DAYS)
        self._conn.execute(
            "UPDATE orgs SET trial_from = ?, trial_until = ? WHERE id = ? AND trial_from IS NULL",
            (_stamp(moment), _stamp(end), org_id),
        )
        self._conn.execute(
            "INSERT INTO budgets (id, org_id, client_id, box_id, period, limit_eur_nano, "
            "soft_pct, action, fallback_model, updated_at, starting_cap, trial_cap) "
            "VALUES (?, ?, NULL, NULL, 'month', ?, 0.8, 'pause', NULL, ?, 0, 1)",
            (trial_id(org_id), org_id, TRIAL_LIMIT_EUR_NANO, _stamp(moment)),
        )

    def suspend_org(
        self,
        org_id: str,
        *,
        reason: str | None = None,
        by: str | None = None,
        as_billing: bool = False,
    ) -> tuple[Org, bool]:
        """Suspend an active org (FLOTTA-184): `(org, changed)`.

        How a final failed payment ends. The org keeps its data and sign-in,
        and nothing of it runs or is created until `resume_org`: its agents are
        not woken (`provision._refuse_held`), its runs end `budget_blocked`,
        its model calls are refused, and its running machines are put to sleep
        (`provision.sleep_suspended_orgs`).

        Suspending a suspended org changes nothing and answers `changed=False`,
        so a billing webhook delivered twice tells nobody twice. Anything but
        `active` or `suspended` is `InvalidTransitionError`, and so is the
        default org, which is the operator's own fleet.
        """
        return self._set_suspended(org_id, True, reason=reason, by=by, as_billing=as_billing)

    def resume_org(
        self, org_id: str, *, by: str | None = None, as_billing: bool = False
    ) -> tuple[Org, bool]:
        """Resume a suspended org: `(org, changed)`, as `suspend_org`.

        Wakes nothing. Its agents wake when they are next addressed, as any
        sleeping agent does.

        `as_billing`: the hosted product's billing, which may lift only a
        suspension of its own (FLOTTA-190). One the operator made raises
        `HeldByOperatorError`, and nothing changes.
        """
        return self._set_suspended(org_id, False, by=by, as_billing=as_billing)

    # -- closing an org (FLOTTA-224) -----------------------------------------

    def close_org(self, org_id: str, *, by: str) -> tuple[Org, bool]:
        """Close an org: `(org, changed)`. Its data is deleted later, by `purge_org`.

        In one transaction: the status becomes `closed`, every session of the
        org ends, its sign-in and invite links are deleted, and its triggers stop
        firing. Destroying its agents' machines is the caller's next step
        (`provision.close_org_agents`), outside the transaction, because it
        reaches the substrate; the purge sweep retries any that failed.

        `by` is one of `CLOSED_BY`. Closing a closed org changes nothing and
        answers `changed=False`. The default org is the operator's own fleet
        and is never closed.
        """
        if by not in CLOSED_BY:
            raise ValueError(f"an org is closed by one of {CLOSED_BY}, not {by!r}")
        # `users` too: `create_session` checks the org under it, so a sign-in
        # either lands before this and its session is deleted here, or after
        # and is refused.
        with self._conn.transaction(guard=("orgs", "users")):
            org = self.get_org(org_id)
            if org is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            if org.id == DEFAULT_ORG:
                raise InvalidTransitionError(
                    "the default org is the operator's own fleet; it is never closed"
                )
            if org.status == "closed":
                return org, False
            self._conn.execute(
                "UPDATE orgs SET status = 'closed', closed_at = ?, closed_by = ? WHERE id = ?",
                (_utcnow(), by, org_id),
            )
            self._conn.execute("DELETE FROM sessions WHERE org_id = ?", (org_id,))
            self._conn.execute("DELETE FROM login_links WHERE org_id = ?", (org_id,))
            self._conn.execute("UPDATE triggers SET enabled = 0 WHERE org_id = ?", (org_id,))
            for box in self.list_boxes_in(org_id):
                if box.status not in BOX_TERMINAL:
                    self.add_event("box", box.id, "org_closed", {"by": by})
        closed = self.get_org(org_id)
        assert closed is not None
        return closed, True

    def reopen_org(self, org_id: str) -> Org:
        """Undo a close before the purge: the org is suspended by the operator.

        Its agents are gone, destroyed when it closed; its people, clients and
        records are back. An owner signs in and chooses a plan, or the operator
        resumes it. Anything but a closed org is `InvalidTransitionError`.
        """
        with self._conn.transaction(guard="orgs"):
            org = self.get_org(org_id)
            if org is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            if org.status != "closed":
                raise InvalidTransitionError(
                    f"org {org_id!r} is {org.status}; only a closed org can be reopened"
                )
            self._conn.execute(
                "UPDATE orgs SET status = 'suspended', suspended_at = ?, suspend_reason = ?, "
                "suspended_by = ?, closed_at = NULL, closed_by = NULL WHERE id = ?",
                (_utcnow(), "reopened after it was closed", OPERATOR, org_id),
            )
        reopened = self.get_org(org_id)
        assert reopened is not None
        return reopened

    def orgs_to_purge(self, *, days: float, now: datetime | None = None) -> list[Org]:
        """The closed orgs whose `closed_at` is at least `days` ago."""
        moment = now or datetime.now(UTC)
        due = moment - timedelta(days=days)
        return [
            org
            for org in self.list_orgs(status="closed")
            if org.id != DEFAULT_ORG
            and org.closed_at is not None
            and datetime.fromisoformat(org.closed_at) <= due
        ]

    def purge_org(self, org_id: str) -> dict[str, int]:
        """Delete every row of a closed org, and the people who belong to nothing else.

        What closing promised: nothing of it is kept. Its invoices are Stripe's,
        not ours. Refuses an org that isn't closed, the default org, and one
        with an agent that isn't torn down, since a row is the only handle on a
        machine that may still be billing. Returns how many rows went from
        each table, which is what the caller logs: counts, never names.

        Every table is in `PURGED_BY` (a test fails for one that isn't), and
        foreign keys don't cascade, so children go before their parents.
        """
        counts: dict[str, int] = {}

        def gone(table: str, where: str, args: tuple[Any, ...]) -> None:
            # Counted first: `execute` returns rows, not a row count, on both engines.
            n = self._conn.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", args
            ).fetchone()["n"]
            if n:
                self._conn.execute(f"DELETE FROM {table} WHERE {where}", args)
                counts[table] = counts.get(table, 0) + int(n)

        with self._conn.transaction(guard="orgs"):
            org = self.get_org(org_id)
            if org is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            if org.id == DEFAULT_ORG:
                raise InvalidTransitionError("the default org is never purged")
            if org.status != "closed":
                raise InvalidTransitionError(
                    f"org {org_id!r} is {org.status}; only a closed org is purged"
                )
            live = [b.id for b in self.list_boxes_in(org_id) if b.status != "torn_down"]
            if live:
                raise InvalidTransitionError(
                    f"org {org_id!r} still has {len(live)} agent(s) not torn down; "
                    "they are destroyed before anything of it is deleted"
                )
            # Bytes kept outside this database go first, by the sweep
            # (`flotta.artifacts.delete_org_bytes`): their rows are the only
            # record of where they are.
            if self._conn.execute(
                "SELECT 1 FROM artifact_files WHERE org_id = ? AND storage <> 'db' LIMIT 1",
                (org_id,),
            ).fetchone():
                raise InvalidTransitionError(
                    f"org {org_id!r} still has artifacts in object storage; "
                    "they are deleted before their rows"
                )
            boxes = "SELECT id FROM boxes WHERE org_id = ?"
            tasks = f"SELECT id FROM tasks WHERE org_id = ? OR box_id IN ({boxes})"
            workspaces = f"SELECT id FROM workspaces WHERE box_id IN ({boxes})"
            o: tuple[Any, ...] = (org_id,)
            if not self.is_postgres:
                gone(
                    "kb_fts",
                    "rowid IN (SELECT fts_rowid FROM kb_chunks "
                    f"WHERE box_id IN ({boxes}) AND fts_rowid IS NOT NULL)",
                    o,
                )
            for table in PURGED_BY_BOX:
                if table == "box_peer_blocks":
                    gone(table, f"box_id IN ({boxes}) OR peer_id IN ({boxes})", o + o)
                else:
                    gone(table, f"box_id IN ({boxes})", o)
            gone("events", f"entity_kind = 'box' AND entity_id IN ({boxes})", o)
            gone("events", f"entity_kind = 'task' AND entity_id IN ({tasks})", o + o)
            gone("events", f"entity_kind = 'workspace' AND entity_id IN ({workspaces})", o)
            gone("alert_deliveries", "org_id = ?", o)
            gone("budget_events", "org_id = ?", o)
            gone("trigger_fires", "trigger_id IN (SELECT id FROM triggers WHERE org_id = ?)", o)
            for table in ("run_approvals", "requests", "handoffs", "pull_requests", "mcp_calls"):
                gone(table, "org_id = ?", o)
            for table in ("artifact_blobs", "artifact_files", "artifacts"):
                gone(table, "org_id = ?", o)
            gone("usage", "org_id = ?", o)
            gone("architect_usage", "org_id = ?", o)
            gone("architect_messages", "org_id = ?", o)
            gone("architect_chats", "org_id = ?", o)
            for table in ("topic_asks", "topics", "org_topic_runs", "org_topics_off"):
                gone(table, "org_id = ?", o)
            gone("api_keys", "org_id = ?", o)
            gone("triggers", "org_id = ?", o)
            gone("budgets", "org_id = ?", o)
            gone("tasks", f"org_id = ? OR box_id IN ({boxes})", o + o)
            gone("workspaces", f"box_id IN ({boxes})", o)
            for table in (
                "mcp_oauth_flows",
                "mcp_connections",
                "client_spend_shown",
                "client_report_settings",
                "client_reports",
                "report_notices",
                "org_alerts",
                "org_branding",
                "login_links",
                "sessions",
            ):
                gone(table, "org_id = ?", o)
            gone("github_installations", "org = ?", o)
            members = [
                r["user_id"]
                for r in self._conn.execute(
                    "SELECT user_id FROM memberships WHERE org_id = ?", o
                ).fetchall()
            ]
            gone("memberships", "org_id = ?", o)
            gone("boxes", "org_id = ?", o)
            gone("clients", "org_id = ?", o)
            for user_id in members:
                left = self._conn.execute(
                    "SELECT 1 FROM memberships WHERE user_id = ?", (user_id,)
                ).fetchone()
                if left is None:
                    row = self._conn.execute(
                        "SELECT email FROM users WHERE id = ?", (user_id,)
                    ).fetchone()
                    gone("sessions", "user_id = ?", (user_id,))
                    # Their sign-in links only: an invite from another org, or a
                    # sign-up for a new one, is that org's or their own next step,
                    # not this org's to delete (the review of #258).
                    if row is not None:
                        gone(
                            "login_links",
                            "email = ? AND purpose = 'sign_in'",
                            (row["email"],),
                        )
                    gone("users", "id = ?", (user_id,))
            gone("orgs", "id = ?", o)
        return {table: n for table, n in counts.items() if n}

    def purge_expired_access(self, *, now: datetime | None = None) -> dict[str, int]:
        """Delete expired sessions and sign-in and sign-up links: `{table: count}`.

        Nothing reads them once they expire (`session` and `redeem` refuse
        them), so keeping them only keeps who signed in, and when. **Not
        invites**: an org's people list its expired ones to send again
        (`open_invites`, the resend route), and they go with the org.
        """
        moment = now or datetime.now(UTC)
        counts: dict[str, int] = {}
        for table, key, where in (
            ("sessions", "id_hash", ""),
            ("login_links", "token_hash", " WHERE purpose IN ('sign_in', 'sign_up')"),
        ):
            rows = self._conn.execute(f"SELECT {key}, expires_at FROM {table}{where}").fetchall()
            expired = [r[key] for r in rows if datetime.fromisoformat(r["expires_at"]) <= moment]
            # Guarded like every other write here: two sweeps (two control
            # planes during a deploy) deleting the same rows serialise.
            with self._conn.transaction(guard=table):
                for value in expired:
                    self._conn.execute(f"DELETE FROM {table} WHERE {key} = ?", (value,))
            if expired:
                counts[table] = len(expired)
        return counts

    def _set_suspended(
        self,
        org_id: str,
        suspend: bool,
        *,
        reason: str | None = None,
        by: str | None = None,
        as_billing: bool = False,
    ) -> tuple[Org, bool]:
        wanted = "suspended" if suspend else "active"
        with self._conn.transaction(guard="orgs"):
            org = self.get_org(org_id)
            if org is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            if org.id == DEFAULT_ORG:
                raise InvalidTransitionError(
                    "the default org is the operator's own fleet; it is never suspended"
                )
            if org.status == "closed":
                # FLOTTA-224: neither billing nor the operator suspends or resumes
                # a closed org; the operator reopens it.
                raise InvalidTransitionError(
                    f"org {org_id!r} is closed; it is neither suspended nor resumed"
                )
            if org.status == wanted:
                # The operator holding an org billing already suspended makes the
                # hold theirs, so its next payment doesn't lift it. Nobody is
                # told twice: it was suspended already (the review of #233).
                if suspend and not as_billing and org.suspended_by == BILLING:
                    self._conn.execute(
                        "UPDATE orgs SET suspended_by = ?, suspend_reason = ? WHERE id = ?",
                        (OPERATOR, reason or org.suspend_reason, org_id),
                    )
                    held = self.get_org(org_id)
                    assert held is not None
                    return held, False
                return org, False
            # Billing lifts only its own. A suspension with no `suspended_by` is
            # from before migration 35, when only the operator suspended an org
            # by hand (billing wasn't deployed): the operator's.
            if not suspend and as_billing and org.suspended_by != BILLING:
                raise HeldByOperatorError(
                    f"org {org_id!r} was suspended by the operator; only the operator can resume it"
                )
            if org.status != ("active" if suspend else "suspended"):
                verb = "suspended" if suspend else "resumed"
                raise InvalidTransitionError(
                    f"org {org_id!r} is {org.status}; only "
                    + ("an active" if suspend else "a suspended")
                    + f" org can be {verb}"
                )
            self._conn.execute(
                "UPDATE orgs SET status = ?, suspended_at = ?, suspend_reason = ?, "
                "suspended_by = ? WHERE id = ?",
                (
                    wanted,
                    _utcnow() if suspend else None,
                    reason if suspend else None,
                    # A fixed kind, never the caller's subject, which could be named `billing`.
                    (BILLING if as_billing else OPERATOR) if suspend else None,
                    org_id,
                ),
            )
            # On each of its agents' timelines, which is where the agency looks:
            # `events` takes boxes, workspaces and tasks, not orgs. The org row
            # keeps when and why, and the control plane logs who.
            payload: dict[str, Any] = {"by": by}
            if suspend:
                payload["reason"] = reason
            kind = "org_suspended" if suspend else "org_resumed"
            for box in self.list_boxes_in(org_id):
                if box.status not in BOX_TERMINAL:
                    self.add_event("box", box.id, kind, payload)
        changed = self.get_org(org_id)
        assert changed is not None
        return changed, True

    def _refuse_suspended(self, org_id: str, doing: str) -> None:
        """`OrgNotActiveError` if `org_id` is suspended or closed. For the creates
        that a pending org may still do (clients, invites, seats), which a held
        one may not."""
        org = self.get_org(org_id)
        if org is not None and org.held:
            raise OrgNotActiveError(suspended_refusal(org, doing))

    def create_client(self, org_id: str, client_id: str, name: str) -> Client:
        """Insert a client of `org_id`. Its id is unique within the org only.

        Under the clients guard, for the org's limit on clients (FLOTTA-183):
        two adds racing for the last one cannot both see it free. An org is
        deleted only by `purge_org`, after it closed, and a closed org adds no
        client (FLOTTA-224), so it cannot disappear between the read and the
        insert; the foreign key refuses the insert on both engines if it did.
        """
        client_id = validate_tenant_id(client_id, kind="client")
        name = _tenant_name(name, kind="client")
        if self.get_org(org_id) is None:
            raise UnknownEntityError(f"no org with id {org_id!r}")
        try:
            with self._conn.transaction(guard="clients"):
                self._refuse_suspended(org_id, "add a client")
                self._check_room(org_id, "clients")
                self._conn.execute(
                    "INSERT INTO clients (org_id, id, name, created_at) VALUES (?, ?, ?, ?)",
                    (org_id, client_id, name, _utcnow()),
                )
        except db.UniqueViolation as exc:
            raise DuplicateTenantError(
                f"org {org_id!r} already has a client {client_id!r}"
            ) from exc
        client = self.get_client(org_id, client_id)
        assert client is not None
        return client

    def get_client(self, org_id: str, client_id: str) -> Client | None:
        row = self._conn.execute(
            "SELECT * FROM clients WHERE org_id = ? AND id = ?", (org_id, client_id)
        ).fetchone()
        return _client_from_row(row) if row else None

    def list_clients(self, org_id: str) -> list[Client]:
        """One org's clients, oldest first. Empty for an org that does not exist."""
        rows = self._conn.execute(
            "SELECT * FROM clients WHERE org_id = ? ORDER BY created_at, id", (org_id,)
        ).fetchall()
        return [_client_from_row(r) for r in rows]

    # -- people (M12) ------------------------------------------------------
    #
    # Users, their memberships, and the two secrets that sign one in: a link
    # (emailed, once, minutes) and a session (the web app's cookie, revocable).
    # Both secrets are generated here, returned once, and stored only as their
    # SHA-256, so nothing read from this database signs anybody in.

    def create_user(self, email: str, *, name: str | None = None) -> User:
        """Insert a user. One account per address, whatever its case."""
        email = normalize_email(email)
        name = (name or "").strip() or None
        if name is not None and len(name) > USER_NAME_MAX:
            raise InvalidAccountError(f"a name has at most {USER_NAME_MAX} characters")
        user_id = f"u-{uuid.uuid4().hex[:12]}"
        try:
            self._conn.execute(
                "INSERT INTO users (id, email, name, created_at) VALUES (?, ?, ?, ?)",
                (user_id, email, name, _utcnow()),
            )
        except db.UniqueViolation as exc:
            raise DuplicateUserError(f"there is already an account for {email}") from exc
        user = self.get_user(user_id)
        assert user is not None
        return user

    def get_user(self, user_id: str) -> User | None:
        row = self._conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _user_from_row(row) if row else None

    def list_users(self) -> list[User]:
        """Everyone with an account, oldest first: the operator's list of people."""
        rows = self._conn.execute("SELECT * FROM users ORDER BY created_at, id").fetchall()
        return [_user_from_row(r) for r in rows]

    def get_user_by_email(self, email: str) -> User | None:
        """The account for `email`, matched however it was typed."""
        try:
            email = normalize_email(email)
        except InvalidAccountError:
            return None
        row = self._conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        return _user_from_row(row) if row else None

    def disable_user(self, user_id: str) -> User:
        """Stop `user_id` signing in, and end every session they hold now.

        Ending the sessions is the point: a disabled account whose browser
        stayed signed in for another month would be disabled in name only.
        """
        with self._conn.transaction(guard="users"):
            user = self.get_user(user_id)
            if user is None:
                raise UnknownEntityError(f"no user with id {user_id!r}")
            if user.disabled_at is None:
                self._conn.execute(
                    "UPDATE users SET disabled_at = ? WHERE id = ?", (_utcnow(), user_id)
                )
            self._conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        user = self.get_user(user_id)
        assert user is not None
        return user

    def add_membership(
        self, user_id: str, org_id: str, role: str, *, client_id: str | None = None
    ) -> Membership:
        """Give `user_id` a role in `org_id`, confined to `client_id` if named.

        The rules for which role may name a client are `auth.scopes_for_role`'s,
        applied here too so a membership the auth layer would refuse to mint a
        token for can never be stored.
        """
        try:
            scopes_for_role(role, client=client_id)
        except AuthError as exc:
            raise InvalidAccountError(str(exc)) from exc
        if self.get_user(user_id) is None:
            raise UnknownEntityError(f"no user with id {user_id!r}")
        if self.get_org(org_id) is None:
            raise UnknownEntityError(f"no org with id {org_id!r}")
        if client_id is not None and self.get_client(org_id, client_id) is None:
            raise UnknownEntityError(f"org {org_id!r} has no client {client_id!r}")
        self._refuse_suspended(org_id, "add anyone")
        # The org's limit on seats (FLOTTA-183). No transaction of its own:
        # every caller (`add_person`, `sign_up`, `redeem_invite`) already holds
        # the users guard, which serialises this count with the insert below.
        if role in SEAT_ROLES:
            self._check_room(org_id, "seats")
        try:
            self._conn.execute(
                "INSERT INTO memberships (user_id, org_id, client_id, role, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, org_id, client_id, role, _utcnow()),
            )
        except db.UniqueViolation as exc:
            raise DuplicateMembershipError(
                f"user {user_id!r} already belongs to org {org_id!r}"
            ) from exc
        membership = self.membership(user_id, org_id)
        assert membership is not None
        return membership

    def add_person(
        self,
        email: str,
        org_id: str,
        role: str,
        *,
        client_id: str | None = None,
        name: str | None = None,
    ) -> tuple[User, Membership, bool]:
        """`email` in `org_id` as `role`, with an account made if there is none.

        Returns the user, the membership, and whether the account is new.
        Everything that could refuse is asked before anything is written, so a
        refusal never leaves an account behind that belongs to no org; and
        under `users`' guard, so two adds of one address make one account.
        """
        email = normalize_email(email)
        try:
            scopes_for_role(role, client=client_id)
        except AuthError as exc:
            raise InvalidAccountError(str(exc)) from exc
        with self._conn.transaction(guard="users"):
            if self.get_org(org_id) is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            if client_id is not None and self.get_client(org_id, client_id) is None:
                raise UnknownEntityError(f"org {org_id!r} has no client {client_id!r}")
            user = self.get_user_by_email(email)
            if user is not None and self.membership(user.id, org_id) is not None:
                raise DuplicateMembershipError(f"{email} already belongs to org {org_id!r}")
            created = user is None
            if user is None:
                user = self.create_user(email, name=name)
            membership = self.add_membership(user.id, org_id, role, client_id=client_id)
        return user, membership, created

    def membership(self, user_id: str, org_id: str) -> Membership | None:
        row = self._conn.execute(
            "SELECT * FROM memberships WHERE user_id = ? AND org_id = ?", (user_id, org_id)
        ).fetchone()
        return _membership_from_row(row) if row else None

    def memberships_for(self, user_id: str) -> list[Membership]:
        """Every org `user_id` belongs to, oldest membership first."""
        rows = self._conn.execute(
            "SELECT * FROM memberships WHERE user_id = ? ORDER BY created_at, org_id",
            (user_id,),
        ).fetchall()
        return [_membership_from_row(r) for r in rows]

    def members_of(self, org_id: str) -> list[Membership]:
        """Everyone in `org_id`, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM memberships WHERE org_id = ? ORDER BY created_at, user_id",
            (org_id,),
        ).fetchall()
        return [_membership_from_row(r) for r in rows]

    def change_membership(
        self, user_id: str, org_id: str, role: str, *, client_id: str | None = None
    ) -> Membership:
        """Make `user_id` a `role` in `org_id`, confined to `client_id` if named.

        The membership is the whole grant, so this is the whole change: M12.2
        re-reads it on every request, and a session already open acts as the
        new role from its next request, with nobody signed out. That holds for
        a demotion too, which is the case that has to.

        The same rules as `add_membership`, and the same one as
        `remove_membership`: an org's last owner stays an owner, under `users`'
        guard so two owners demoting each other at once cannot both succeed.
        """
        try:
            scopes_for_role(role, client=client_id)
        except AuthError as exc:
            raise InvalidAccountError(str(exc)) from exc
        with self._conn.transaction(guard="users"):
            membership = self.membership(user_id, org_id)
            if membership is None:
                raise UnknownEntityError(f"user {user_id!r} is not in org {org_id!r}")
            if client_id is not None and self.get_client(org_id, client_id) is None:
                raise UnknownEntityError(f"org {org_id!r} has no client {client_id!r}")
            # Into a seat from a free role: the org's limit on seats applies,
            # as it does to a new member (FLOTTA-183).
            if role in SEAT_ROLES and membership.role not in SEAT_ROLES:
                # A seat is made here as much as in `add_membership`, so a
                # suspended org is refused here too (FLOTTA-184).
                self._refuse_suspended(org_id, "move anyone into a seat")
                self._check_room(org_id, "seats")
            if membership.role == "owner" and role != "owner":
                owners = [m for m in self.members_of(org_id) if m.role == "owner"]
                if len(owners) == 1:
                    raise LastOwnerError(
                        f"{user_id!r} is org {org_id!r}'s only owner; make someone else "
                        "an owner first"
                    )
            self._conn.execute(
                "UPDATE memberships SET role = ?, client_id = ? WHERE user_id = ? AND org_id = ?",
                (role, client_id, user_id, org_id),
            )
            changed = self.membership(user_id, org_id)
        assert changed is not None
        return changed

    def remove_membership(self, user_id: str, org_id: str) -> Membership:
        """Take `user_id` out of `org_id`, and end their sessions there now.

        M12.2 re-reads the membership on every request, so a session in this
        org would stop working anyway; deleting it as well means it is gone
        from the person's list of sessions too, not just refused. Their
        sessions in other orgs are theirs and untouched.

        Their invites to this org go too, opened or not. An owner can send two
        before either is clicked, and a removal that left the spare would be
        undone by it; `accept_invite` asks for its link under the same guard,
        so one opened just before the removal cannot be accepted just after.

        An org's last owner stays: an org nobody can administer is one only
        the operator can fix. Under `users`' guard, so two owners removing
        each other at once cannot both succeed.
        """
        with self._conn.transaction(guard="users"):
            membership = self.membership(user_id, org_id)
            if membership is None:
                raise UnknownEntityError(f"user {user_id!r} is not in org {org_id!r}")
            if membership.role == "owner":
                owners = [m for m in self.members_of(org_id) if m.role == "owner"]
                if len(owners) == 1:
                    raise LastOwnerError(
                        f"{user_id!r} is org {org_id!r}'s only owner; make someone else "
                        "an owner first"
                    )
            self._conn.execute(
                "DELETE FROM memberships WHERE user_id = ? AND org_id = ?", (user_id, org_id)
            )
            self._conn.execute(
                "DELETE FROM sessions WHERE user_id = ? AND org_id = ?", (user_id, org_id)
            )
            # Their conversations with the Architect in this org (FLOTTA-250):
            # theirs alone, about an account they no longer have.
            self._conn.execute(
                "DELETE FROM architect_messages WHERE chat_id IN "
                "(SELECT id FROM architect_chats WHERE user_id = ? AND org_id = ?)",
                (user_id, org_id),
            )
            self._conn.execute(
                "DELETE FROM architect_chats WHERE user_id = ? AND org_id = ?", (user_id, org_id)
            )
            user = self.get_user(user_id)
            if user is not None:
                self._conn.execute(
                    "DELETE FROM login_links WHERE purpose = 'invite' AND org_id = ? AND email = ?",
                    (org_id, user.email),
                )
        return membership

    def sign_up(
        self,
        email: str,
        org_id: str,
        org_name: str,
        *,
        attribution: Any = None,
    ) -> tuple[User, Org, Membership]:
        """A `pending` org with `email` as its owner, and the account if need be.

        For a redeemed sign-up link, which proved the address. All or nothing,
        under the users and orgs guards: a taken org id, a disabled account or
        a Founding Studio that is already full leaves no account, org or
        membership behind. `attribution` is the plan and campaign the sign-up
        page passed; a founding one records the plan and the Studio limits.
        The founding place is taken when the org is approved, not here.
        """
        email = normalize_email(email)
        # `orgs` before `users`: `close_org` locks them in that order, and the
        # other way round deadlocks a sign-up against a close on Postgres.
        with self._conn.transaction(guard=("orgs", "users")):
            created = self._sign_up_body(email, org_id, org_name, attribution)
        self._emit_signup(created)
        return created

    def sign_up_from_link(
        self, secret: str, *, now: datetime | None = None
    ) -> tuple[User, Org, Membership] | None:
        """Redeem the sign-up `secret` opens and create its org, as one write.

        `None` as `redeem_login_link`: unknown, used, expired, or not a
        sign-up. Five founding orgs already approved, or an org id taken since
        the link was sent, raises and leaves the link unused, so the person
        can be sent another. The cap and the insert share the orgs lock, so
        two redeems cannot both pass once the fifth approval has landed.
        """
        if not secret:
            return None
        moment = now or datetime.now(UTC)
        created: tuple[User, Org, Membership] | None = None
        # `orgs`, then `users`, then `login_links`. `close_org` locks orgs
        # before users, and an invite locks users before login_links; any
        # other order deadlocks one of those against this redeem.
        with self._conn.transaction(guard=("orgs", "users", "login_links")):
            row = self._live_link_row(secret, moment)
            if row is None or row["purpose"] != "sign_up":
                return None
            link = _link_from_row(row)
            self._conn.execute(
                "UPDATE login_links SET used_at = ? WHERE token_hash = ?",
                (_stamp(moment), row["token_hash"]),
            )
            created = self._sign_up_body(
                link.email,
                link.org or "",
                link.org_name or "",
                _attribution_from_link(link),
            )
        assert created is not None
        self._emit_signup(created)
        return created

    def _sign_up_body(
        self, email: str, org_id: str, org_name: str, attribution: Any
    ) -> tuple[User, Org, Membership]:
        """The sign-up writes. The caller holds the users and orgs guards."""
        user = self.get_user_by_email(email)
        if user is not None and user.disabled_at is not None:
            raise InvalidAccountError(f"the account for {email} is disabled")
        if self.get_org(validate_tenant_id(org_id, kind="org")) is not None:
            raise DuplicateTenantError(f"an org {org_id!r} already exists")
        if user is None:
            user = self.create_user(email)
        org = self.create_org(org_id, org_name, status="pending")
        self._apply_sign_up_plan(org.id, attribution)
        membership = self.add_membership(user.id, org.id, "owner")
        stored = self.get_org(org.id)
        assert stored is not None
        return user, stored, membership

    def _apply_sign_up_plan(self, org_id: str, attribution: Any) -> None:
        """Copy `attribution` onto the org, and refuse a founding one past the five.

        The count is of founding orgs already approved. This org is not one
        yet, and the caller holds the orgs lock, so a sign-up cannot pass a
        check that an approval has since filled. Pending and declined orgs
        are not in the count: the place is taken in `decide_org`.
        """
        if attribution is None:
            return
        from flotta.founding import FOUNDING_CAP, FOUNDING_LIMITS, FOUNDING_PLAN

        if attribution.plan == FOUNDING_PLAN and self._founding_count() >= FOUNDING_CAP:
            raise FoundingClosedError("Founding Studio is full")
        limits = FOUNDING_LIMITS if attribution.plan == FOUNDING_PLAN else {}
        self._conn.execute(
            "UPDATE orgs SET plan = ?, plan_interval = ?, utm_source = ?, utm_medium = ?, "
            "utm_campaign = ?, visitor_id = ?, max_clients = ?, max_seats = ?, max_agents = ? "
            "WHERE id = ?",
            (
                attribution.plan,
                attribution.interval,
                attribution.utm_source,
                attribution.utm_medium,
                attribution.utm_campaign,
                attribution.visitor_id,
                limits.get("clients"),
                limits.get("seats"),
                limits.get("agents"),
                org_id,
            ),
        )

    def _founding_count(self) -> int:
        """Approved founding orgs: the ones that hold a place.

        Pending and declined do not. The caller that decides from this holds
        the orgs lock (`decide_org`, and a sign-up's `_apply_sign_up_plan`).
        """
        from flotta.founding import FOUNDING_PLAN, HELD_STATUSES

        held = ", ".join("?" for _ in HELD_STATUSES)
        row = self._conn.execute(
            f"SELECT COUNT(*) AS n FROM orgs WHERE plan = ? AND status IN ({held})",
            (FOUNDING_PLAN, *HELD_STATUSES),
        ).fetchone()
        return int(row["n"])

    def founding_available(self) -> bool:
        """Whether another founding org can still be approved, within the five.

        The redeem checks again under the orgs lock, and so does the approval.
        This is the early answer the sign-up route gives, before it emails a
        link that cannot be used, and the one `GET /api/orgs/{id}` shows a
        checkout before it takes a card.
        """
        from flotta.founding import FOUNDING_CAP

        return self._founding_count() < FOUNDING_CAP

    def founding_taken(self) -> int:
        """How many founding places are taken.

        The same count the cap enforces (`_founding_count`): approved founding
        orgs, including ones later suspended or closed. Pending and declined
        orgs are not in it. `GET /public/founding` reports this number.
        """
        return self._founding_count()

    def _emit_signup(self, created: tuple[User, Org, Membership]) -> None:
        """`signup_completed`, after the org is committed. Never fails the sign-up."""
        user, org, _membership = created
        try:
            from flotta.analytics import signup_completed

            signup_completed(org, user.email)
        except Exception:
            _log.exception("could not record signup_completed for %s", org.id)

    def owner_email(self, org_id: str) -> str | None:
        """The oldest owner's address, which is who a funnel event is attributed to."""
        for membership in self.members_of(org_id):
            if membership.role != "owner":
                continue
            user = self.get_user(membership.user_id)
            if user is not None:
                return user.email
        return None

    def note_founding_paid(self, org_id: str, *, now: datetime | None = None) -> tuple[Org, bool]:
        """The first paid founding invoice landed: the EUR 149 price lasts 12 months.

        Returns the org and whether this call was the one that started those
        12 months. A webhook delivered twice does not move the date, and the
        second answer is False so the funnel is recorded once. Any other plan
        is left as it is and answers False; the caller still records its event.
        """
        from flotta.budgets import _plus_months
        from flotta.founding import FOUNDING_PLAN, LOCK_MONTHS

        moment = now or datetime.now(UTC)
        started = False
        with self._conn.transaction(guard="orgs"):
            org = self.get_org(org_id)
            if org is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            if org.plan == FOUNDING_PLAN and not org.price_until:
                until = _plus_months(moment, LOCK_MONTHS)
                self._conn.execute(
                    "UPDATE orgs SET price_until = ? WHERE id = ? AND price_until IS NULL",
                    (_stamp(until), org_id),
                )
                started = True
        stored = self.get_org(org_id)
        assert stored is not None
        return stored, started

    def founding_notices_due(self, now: datetime) -> list[Org]:
        """Founding orgs whose price ends within 14 days and whose owner has not been told.

        Also those whose date has passed untold: a sweep that was down still
        sends the note.
        """
        from flotta.founding import NOTICE_DAYS, parse_instant

        rows = self._conn.execute(
            "SELECT * FROM orgs WHERE plan = 'founding' AND price_until IS NOT NULL "
            "AND price_notice_at IS NULL"
        ).fetchall()
        moment = now.astimezone(UTC)
        due = []
        for row in rows:
            org = _org_from_row(row)
            if org.price_until and moment >= parse_instant(org.price_until) - timedelta(
                days=NOTICE_DAYS
            ):
                due.append(org)
        return due

    def mark_price_notice(self, org_id: str, now: datetime) -> bool:
        """Record that `org_id`'s owner was told. False if they already were."""
        with self._conn.transaction(guard="orgs"):
            org = self.get_org(org_id)
            if org is None or org.price_notice_at is not None:
                return False
            self._conn.execute(
                "UPDATE orgs SET price_notice_at = ? WHERE id = ?",
                (_stamp(now), org_id),
            )
        return True

    def accept_invite(self, link: LoginLink) -> tuple[User, Membership]:
        """The membership a redeemed invite grants, and the account if need be.

        If the person joined the org some other way since, they keep what they
        have: an invite adds someone, it does not change their role. If they
        were removed since it was redeemed, the removal took the link with it
        (`remove_membership`), and the invite grants nothing.
        """
        with self._conn.transaction(guard="users"):
            return self._grant_invite(link)

    def join_by_invite(
        self, secret: str, *, now: datetime | None = None
    ) -> tuple[LoginLink, User, Membership] | None:
        """Redeem the invite `secret` opens and grant its membership, as one write.

        `None` as `redeem_login_link`: unknown, used, expired, or not an
        invite. **The link is spent only if the seat is taken** (FLOTTA-183).
        Redeeming and then accepting were two transactions, so a seat that
        went to someone else in between left this person out with their link
        used, and raising the limit could not bring it back. Now a full org
        raises `LimitReachedError` and rolls the redeem back with it.

        Under both guards, `users` first: `accept_invite` and
        `remove_membership` hold it and then write `login_links`, and taking
        them the other way round could deadlock against either on Postgres.
        """
        if not secret:
            return None
        moment = now or datetime.now(UTC)
        with self._conn.transaction(guard=("users", "login_links")):
            row = self._live_link_row(secret, moment)
            if row is None or row["purpose"] != "invite":
                return None
            self._conn.execute(
                "UPDATE login_links SET used_at = ? WHERE token_hash = ?",
                (_stamp(moment), row["token_hash"]),
            )
            link = _link_from_row(row)
            user, membership = self._grant_invite(link)
        return link, user, membership

    def _grant_invite(self, link: LoginLink) -> tuple[User, Membership]:
        """`accept_invite`'s body. The caller holds `users`' guard."""
        if link.purpose != "invite" or link.org is None or link.role is None:
            raise InvalidAccountError("only an invite grants a membership")
        kept = self._conn.execute(
            "SELECT 1 FROM login_links WHERE token_hash = ?", (link.token_hash,)
        ).fetchone()
        if kept is None:
            raise InvalidAccountError("this invite was withdrawn")
        # Closing deletes an org's invites under this same guard, so this holds
        # already; said here too, where every join meets it (FLOTTA-224).
        org = self.get_org(link.org)
        if org is not None and org.status == "closed":
            raise InvalidAccountError(f"org {link.org!r} is closed")
        user = self.get_user_by_email(link.email)
        if user is not None and user.disabled_at is not None:
            raise InvalidAccountError(f"the account for {link.email} is disabled")
        if user is None:
            user = self.create_user(link.email)
        membership = self.membership(user.id, link.org)
        if membership is None:
            membership = self.add_membership(user.id, link.org, link.role, client_id=link.client)
        # They are in now: any other invite to this org is not still open.
        self._conn.execute(
            "DELETE FROM login_links WHERE purpose = 'invite' AND org_id = ? AND email = ? "
            "AND used_at IS NULL",
            (link.org, link.email),
        )
        return user, membership

    def open_invites(self, org_id: str, *, now: datetime | None = None) -> list[Invite]:
        """The invites to `org_id` never opened, newest first, expired ones flagged.

        One per address. Sending a new invite or resending withdraws the older
        ones once the new link is delivered, so the newest is what joining
        grants. Someone already in the org has nothing open, whatever rows from
        before this rule are left.
        """
        moment = now or datetime.now(UTC)
        rows = self._conn.execute(
            "SELECT email, role, client_id, created_at, expires_at FROM login_links "
            "WHERE purpose = 'invite' AND org_id = ? AND used_at IS NULL "
            "AND email NOT IN (SELECT u.email FROM users u JOIN memberships m "
            "ON m.user_id = u.id WHERE m.org_id = ?) "
            "ORDER BY created_at DESC, email",
            (org_id, org_id),
        ).fetchall()
        seen: set[str] = set()
        found: list[Invite] = []
        for row in rows:
            if row["email"] in seen:
                continue
            seen.add(row["email"])
            found.append(
                Invite(
                    email=row["email"],
                    role=row["role"],
                    client=row["client_id"],
                    created_at=row["created_at"],
                    expires_at=row["expires_at"],
                    expired=datetime.fromisoformat(row["expires_at"]) <= moment,
                )
            )
        return found

    def open_invite(self, org_id: str, email: str, *, now: datetime | None = None) -> Invite | None:
        """`open_invites`' entry for `email`, or `None`: what resend would send again."""
        email = normalize_email(email)
        return next((i for i in self.open_invites(org_id, now=now) if i.email == email), None)

    def withdraw_invites(self, org_id: str, email: str) -> int:
        """Take back every invite to `org_id` for `email`; how many were still open.

        Opened or not, as `remove_membership` does, and under the same guard:
        `_join` redeems a link and accepts it in two steps, and `accept_invite`
        re-checks the row under `users`' guard. Deleting the opened row too is
        what makes a revoke landing between those steps refuse the accept.
        Counted as open: links never opened, and opened ones whose person has
        not joined yet. Someone already in the org has nothing to take back.
        """
        email = normalize_email(email)
        with self._conn.transaction(guard="users"):
            user = self.get_user_by_email(email)
            joined = user is not None and self.membership(user.id, org_id) is not None
            rows = self._conn.execute(
                "SELECT used_at FROM login_links WHERE purpose = 'invite' AND org_id = ? "
                "AND email = ?",
                (org_id, email),
            ).fetchall()
            gone = sum(1 for r in rows if r["used_at"] is None or not joined)
            self._conn.execute(
                "DELETE FROM login_links WHERE purpose = 'invite' AND org_id = ? AND email = ?",
                (org_id, email),
            )
        return gone

    def drop_other_invites(self, org_id: str, email: str, *, keep: str) -> int:
        """Withdraw the unopened invites to `org_id` for `email` but the one `keep` opens.

        Called once a new link has been delivered: until then the old one is
        the person's only way in, so it stays. Returns how many went.
        """
        email = normalize_email(email)
        where = (
            "FROM login_links WHERE purpose = 'invite' AND org_id = ? AND email = ? "
            "AND used_at IS NULL AND token_hash <> ?"
        )
        params = (org_id, email, secret_hash(keep))
        with self._conn.transaction(guard="login_links"):
            gone = self._conn.execute(f"SELECT COUNT(*) AS n {where}", params).fetchone()["n"]
            self._conn.execute(f"DELETE {where}", params)
        return int(gone)

    def drop_login_link(self, secret: str) -> None:
        """Delete the link `secret` opens: one that was made but never delivered."""
        self._conn.execute("DELETE FROM login_links WHERE token_hash = ?", (secret_hash(secret),))

    def reissue_invite(
        self,
        org_id: str,
        email: str,
        *,
        ttl_s: int = INVITE_TTL_S,
        now: datetime | None = None,
    ) -> tuple[str, Invite]:
        """A fresh link for the open invite to `org_id` for `email`.

        For an invite that expired unopened, went to spam, or was lost: the
        same role and client as `open_invite`'s, a new secret and a new
        expiry. The old links are left working: the caller withdraws them with
        `drop_other_invites` once the new one is delivered, and drops the new
        one with `drop_login_link` if it is not. `UnknownEntityError` if
        `open_invite` has nothing for that address; a role or client that is
        no longer valid is refused as a new invite would be.
        """
        email = normalize_email(email)
        moment = now or datetime.now(UTC)
        with self._conn.transaction(guard="login_links"):
            found = self.open_invite(org_id, email, now=moment)
            if found is None:
                raise UnknownEntityError(f"no open invite to {org_id!r} for {email}")
            secret = self.create_login_link(
                email,
                purpose="invite",
                org_id=org_id,
                client_id=found.client,
                role=found.role,
                ttl_s=ttl_s,
                now=moment,
                new_seat=False,
            )
        return secret, Invite(
            email=email,
            role=found.role,
            client=found.client,
            created_at=_stamp(moment),
            expires_at=_stamp(moment + timedelta(seconds=ttl_s)),
        )

    def create_login_link(
        self,
        email: str,
        *,
        purpose: str = "sign_in",
        org_id: str | None = None,
        client_id: str | None = None,
        role: str | None = None,
        org_name: str | None = None,
        ttl_s: int = LINK_TTL_S,
        now: datetime | None = None,
        new_seat: bool = True,
        attribution: Any = None,
    ) -> str:
        """A new link for `email`. Returns its secret, which is not stored.

        An invite to a seat (`SEAT_ROLES`) is refused when the org's seats,
        with its other open invites to one, are at its limit (FLOTTA-183).
        `new_seat=False` is for resending an invite already open, which
        promises no seat it had not already.

        A sign-in link grants nothing beyond proving the address. An invite
        also names the membership redeeming it creates, checked now so a bad
        invite is refused when it is sent rather than when it is clicked; a
        declined org sends none. A sign-up names the org redeeming it creates
        (`org_id`, `org_name`), which must not exist yet.
        """
        email = normalize_email(email)
        if purpose not in LINK_PURPOSES:
            raise InvalidAccountError(
                f"unknown link purpose {purpose!r}; expected one of {sorted(LINK_PURPOSES)}"
            )
        if purpose == "invite":
            if org_id is None or role is None:
                raise InvalidAccountError("an invite names the org and the role it grants")
            try:
                scopes_for_role(role, client=client_id)
            except AuthError as exc:
                raise InvalidAccountError(str(exc)) from exc
            org = self.get_org(org_id)
            if org is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            if org.status == "declined":
                raise OrgNotActiveError(f"org {org_id!r} was declined; it cannot invite anyone")
            if org.held:
                raise OrgNotActiveError(suspended_refusal(org, "invite anyone"))
            if client_id is not None and self.get_client(org_id, client_id) is None:
                raise UnknownEntityError(f"org {org_id!r} has no client {client_id!r}")
            if new_seat and role in SEAT_ROLES:
                self._check_room(org_id, "seats", invited_except=email)
        elif purpose == "sign_up":
            if org_id is None or org_name is None:
                raise InvalidAccountError("a sign-up names the org it creates: an id and a name")
            if client_id is not None or role is not None:
                raise InvalidAccountError(
                    "a sign-up makes its person the org's owner, nothing else"
                )
            org_id = validate_tenant_id(org_id, kind="org")
            org_name = _tenant_name(org_name, kind="org")
            if self.get_org(org_id) is not None:
                raise DuplicateTenantError(f"an org {org_id!r} already exists")
        elif org_id is not None or client_id is not None or role is not None:
            raise InvalidAccountError("a sign-in link grants nothing; send an invite instead")
        if purpose != "sign_up" and org_name is not None:
            raise InvalidAccountError("only a sign-up names an org to create")
        if ttl_s <= 0:
            raise InvalidAccountError("a link must be valid for some time")
        moment = now or datetime.now(UTC)
        secret = _new_secret()
        # Only a sign-up carries a plan. A sign-in or an invite stores none,
        # whatever a caller passed.
        carried = attribution if purpose == "sign_up" and attribution is not None else None
        self._conn.execute(
            "INSERT INTO login_links (token_hash, email, purpose, org_id, client_id, role, "
            "org_name, created_at, expires_at, plan, plan_interval, utm_source, utm_medium, "
            "utm_campaign, visitor_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                secret_hash(secret),
                email,
                purpose,
                org_id,
                client_id,
                role,
                org_name,
                _stamp(moment),
                _stamp(moment + timedelta(seconds=ttl_s)),
                None if carried is None else carried.plan,
                None if carried is None else carried.interval,
                None if carried is None else carried.utm_source,
                None if carried is None else carried.utm_medium,
                None if carried is None else carried.utm_campaign,
                None if carried is None else carried.visitor_id,
            ),
        )
        return secret

    def redeem_login_link(self, secret: str, *, now: datetime | None = None) -> LoginLink | None:
        """The link `secret` opens, now used up; `None` if it opens nothing.

        Unknown, already used and expired all answer `None`, so a caller cannot
        tell a guess from a stale link. Once means once: the read and the write
        share a guarded transaction, so two clicks at the same moment cannot
        both sign in.
        """
        if not secret:
            return None
        moment = now or datetime.now(UTC)
        with self._conn.transaction(guard="login_links"):
            row = self._live_link_row(secret, moment)
            if row is None:
                return None
            self._conn.execute(
                "UPDATE login_links SET used_at = ? WHERE token_hash = ?",
                (_stamp(moment), row["token_hash"]),
            )
        return _link_from_row(row)

    def login_link(self, secret: str, *, now: datetime | None = None) -> LoginLink | None:
        """The link `secret` would open, left unused; `None` as `redeem_login_link`.

        For checking what redeeming would do before spending the link on it.
        Only a redeem signs anyone in, so a link this says is live may still be
        gone by then, and the redeem's answer is the one that counts.
        """
        if not secret:
            return None
        row = self._live_link_row(secret, now or datetime.now(UTC))
        return _link_from_row(row) if row else None

    def _live_link_row(self, secret: str, moment: datetime) -> Any:
        row = self._conn.execute(
            "SELECT * FROM login_links WHERE token_hash = ?", (secret_hash(secret),)
        ).fetchone()
        if row is None or row["used_at"] is not None:
            return None
        if datetime.fromisoformat(row["expires_at"]) <= moment:
            return None
        return row

    def create_session(
        self,
        user_id: str,
        org_id: str,
        *,
        ttl_s: int = SESSION_TTL_S,
        now: datetime | None = None,
    ) -> str:
        """A session for `user_id` acting in `org_id`. Returns its secret.

        Only for a member of that org, and only for an account that is not
        disabled. Whether the membership still exists when the session is used
        is M12.2's question, asked on every request.

        The check and the insert share `disable_user`'s guard. Without it, a
        disable landing between them deletes every session but the one about
        to be written, and that one lives for a month on a disabled account.
        """
        if ttl_s <= 0:
            raise InvalidAccountError("a session must last some time")
        moment = now or datetime.now(UTC)
        secret = _new_secret()
        with self._conn.transaction(guard="users"):
            user = self.get_user(user_id)
            if user is None:
                raise UnknownEntityError(f"no user with id {user_id!r}")
            if user.disabled_at is not None:
                raise InvalidAccountError(f"user {user_id!r} is disabled")
            if self.membership(user_id, org_id) is None:
                raise UnknownEntityError(f"user {user_id!r} is not a member of org {org_id!r}")
            # Closed (FLOTTA-224): nobody signs in to it again. Under the same
            # guard `close_org` takes, so a session can't slip in as it closes.
            org = self.get_org(org_id)
            if org is not None and org.status == "closed":
                raise InvalidAccountError(f"org {org_id!r} is closed")
            self._conn.execute(
                "INSERT INTO sessions (id_hash, user_id, org_id, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    secret_hash(secret),
                    user_id,
                    org_id,
                    _stamp(moment),
                    _stamp(moment + timedelta(seconds=ttl_s)),
                ),
            )
        return secret

    def create_view_session(
        self,
        user_id: str,
        org_id: str,
        *,
        ttl_s: int = VIEW_SESSION_TTL_S,
        now: datetime | None = None,
    ) -> str:
        """A read-only session for the operator, acting in `org_id` as its owner.

        Not a membership: the operator is not in the agency they are looking
        at, and nothing about the agency changes because they looked. Only for
        the operator (`is_operator`), and not in the default org, which is
        already theirs. The control plane asks `is_operator` again on every
        request made with it, and refuses any that would change something.
        """
        if ttl_s <= 0:
            raise InvalidAccountError("a session must last some time")
        if org_id == DEFAULT_ORG:
            raise InvalidAccountError("the default org is the operator's own; sign in to it")
        moment = now or datetime.now(UTC)
        secret = _new_secret()
        with self._conn.transaction(guard="users"):
            user = self.get_user(user_id)
            if user is None:
                raise UnknownEntityError(f"no user with id {user_id!r}")
            if user.disabled_at is not None:
                raise InvalidAccountError(f"user {user_id!r} is disabled")
            if not self.is_operator(user_id):
                raise NotOperatorError(f"user {user_id!r} is not the fleet's operator")
            if self.get_org(org_id) is None:
                raise UnknownEntityError(f"no org {org_id!r}")
            self._conn.execute(
                "INSERT INTO sessions (id_hash, user_id, org_id, created_at, expires_at, "
                "read_only) VALUES (?, ?, ?, ?, ?, 1)",
                (
                    secret_hash(secret),
                    user_id,
                    org_id,
                    _stamp(moment),
                    _stamp(moment + timedelta(seconds=ttl_s)),
                ),
            )
        return secret

    def is_operator(self, user_id: str) -> bool:
        """Whether `user_id` runs the fleet: in the default org, and not one client's."""
        own = self.membership(user_id, DEFAULT_ORG)
        return own is not None and own.client is None

    def session(self, secret: str, *, now: datetime | None = None) -> Session | None:
        """The live session `secret` proves, or `None`."""
        if not secret:
            return None
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE id_hash = ?", (secret_hash(secret),)
        ).fetchone()
        if row is None or datetime.fromisoformat(row["expires_at"]) <= (now or datetime.now(UTC)):
            return None
        return _session_from_row(row)

    def sessions_for(self, user_id: str, *, now: datetime | None = None) -> list[Session]:
        """`user_id`'s live sessions, newest first."""
        moment = now or datetime.now(UTC)
        rows = self._conn.execute(
            "SELECT * FROM sessions WHERE user_id = ? ORDER BY created_at DESC", (user_id,)
        ).fetchall()
        return [
            _session_from_row(r) for r in rows if datetime.fromisoformat(r["expires_at"]) > moment
        ]

    def revoke_session(self, id_hash: str) -> bool:
        """End one session. Whether there was one to end."""
        with self._conn.transaction(guard="sessions"):
            row = self._conn.execute(
                "SELECT id_hash FROM sessions WHERE id_hash = ?", (id_hash,)
            ).fetchone()
            if row is None:
                return False
            self._conn.execute("DELETE FROM sessions WHERE id_hash = ?", (id_hash,))
        return True

    # -- workspaces --------------------------------------------------------

    def create_workspace(
        self,
        box_id: str,
        *,
        repo: str | None = None,
        workspace_id: str | None = None,
        max_live: int | None = None,
    ) -> Workspace:
        """Insert a workspace owned by ``box_id`` in status ``provisioning``.

        When ``max_live`` is given, the insert is refused if that many
        workspaces are already in a non-terminal state, raising
        `ConcurrencyLimitError`.

        The count and the insert share one **guarded** transaction on purpose.
        Counting first and inserting after would race: two creates starting
        together would both see room and both proceed, which is exactly the
        runaway the cap exists to prevent. The guard is `BEGIN IMMEDIATE` on
        SQLite and a table lock on Postgres — the mechanisms differ, the
        guarantee does not.
        """
        wsid = workspace_id or f"ws-{uuid.uuid4().hex[:12]}"
        insert = (
            "INSERT INTO workspaces (id, box_id, status, repo, created_at) VALUES (?, ?, ?, ?, ?)"
        )
        row = (wsid, box_id, "provisioning", repo, _utcnow())

        with self._conn.transaction(guard="workspaces"):
            self._get_box_or_raise(box_id)
            if max_live is not None:
                live = self._live_workspace_ids()
                if len(live) >= max_live:
                    raise ConcurrencyLimitError(max_live, live, noun="workspace")
            self._conn.execute(insert, row)
        return self._get_workspace_or_raise(wsid)

    def update_workspace_status(
        self, workspace_id: str, status: str, *, endpoint: str | None = None
    ) -> Workspace:
        """Move a workspace to ``status``, validating the transition."""
        _check_status("workspace", status)
        with self._conn.transaction(guard="workspaces"):
            current = self._get_workspace_or_raise(workspace_id)
            _check_transition("workspace", workspace_id, current.status, status)
            destroyed_at = current.destroyed_at
            if destroyed_at is None and status == "torn_down":
                destroyed_at = _utcnow()
            self._conn.execute(
                """
                UPDATE workspaces
                SET status = ?,
                    endpoint = COALESCE(?, endpoint),
                    destroyed_at = ?
                WHERE id = ?
                """,
                (status, endpoint, destroyed_at, workspace_id),
            )
        return self._get_workspace_or_raise(workspace_id)

    def get_workspace(self, workspace_id: str) -> Workspace | None:
        row = self._conn.execute(
            "SELECT * FROM workspaces WHERE id = ?", (workspace_id,)
        ).fetchone()
        return _workspace_from_row(row) if row else None

    def list_workspaces(self, *, box_id: str | None = None) -> list[Workspace]:
        """Workspaces, newest first; optionally scoped to one box."""
        if box_id is not None:
            rows = self._conn.execute(
                "SELECT * FROM workspaces WHERE box_id = ? ORDER BY created_at DESC, id DESC",
                (box_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM workspaces ORDER BY created_at DESC, id DESC"
            ).fetchall()
        return [_workspace_from_row(r) for r in rows]

    # -- repository grants --------------------------------------------

    def grant_repo(self, box_id: str, repo: str, *, fleet_token: bool = False) -> str:
        """Let a box use a repository. Idempotent.

        `repo` is normalised to `owner/name`: a grant recorded as a URL and a
        grant recorded as a slug would look like two different grants for the
        same repository, and the credential path compares them for equality.

        Refused unless a GitHub account its org has connected owns the
        repository, here so that every caller meets it: the control plane, and
        the CLI writing the store directly.

        `fleet_token=True` is the operator saying this grant may spend
        `$FLOTTA_GITHUB_TOKEN`, for the operator's own agents only. It is recorded
        because the account a grant was made on can later be disconnected, and
        that must end the grant rather than move it to a credential nobody
        authorised it to use. Nothing but an operator's own act sets it, and a
        later grant through a connected account does not take it back.
        """
        box = self._get_box_or_raise(box_id)
        normalised = normalise_repo(repo)
        allowed = (
            reaches_fleet_github(box.org)
            if fleet_token
            else self.github_installation_for(box.org, box.client, normalised) is not None
        )
        if not allowed:
            raise ValueError(AGENCY_GITHUB_UNAVAILABLE)
        self._conn.execute(
            "INSERT INTO box_repos (box_id, repo, granted_at, source) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (box_id, repo) DO UPDATE SET granted_at = EXCLUDED.granted_at, "
            "source = CASE WHEN box_repos.source = 'fleet_token' THEN 'fleet_token' "
            "ELSE EXCLUDED.source END",
            (box_id, normalised, _utcnow(), "fleet_token" if fleet_token else "github_app"),
        )
        return normalised

    # -- fleet settings ----------------------------------------------------

    def all_settings(self) -> dict[str, str]:
        """Every stored override, as `{key: value}`.

        Read whole rather than per key: there are a handful of them, they are
        read together on every create and every sweep, and a query per setting
        would turn one round trip into six.
        """
        rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def set_setting(self, key: str, value: str) -> None:
        """Store an override. Idempotent.

        Validation of *which* keys are allowed lives in `flotta.settings`, not
        here: the store's job is to hold what it is given, and the catalogue is
        a fleet concern that a second caller (the API) has to enforce anyway.
        """
        self._conn.execute(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
            if not self.is_postgres
            else "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
            "updated_at = EXCLUDED.updated_at",
            (key, value, _utcnow()),
        )

    # -- identity -----------------------------------------------------------

    def set_box_meta(
        self,
        box_id: str,
        *,
        display_name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
    ) -> BoxMeta:
        """Record who a box is. Idempotent; replaces the row.

        Validated here as well as at the API, because the store is the
        guarantee — it is what makes the limits true for the CLI too.
        """
        if self.get_box(box_id) is None:
            raise UnknownEntityError(f"no box {box_id!r}")
        display_name, description, instructions = validate_box_meta(
            display_name, description, instructions
        )
        now = _utcnow()
        self._conn.execute(
            "INSERT OR REPLACE INTO box_meta "
            "(box_id, display_name, description, instructions, updated_at) VALUES (?, ?, ?, ?, ?)"
            if not self.is_postgres
            else "INSERT INTO box_meta "
            "(box_id, display_name, description, instructions, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (box_id) DO UPDATE SET display_name = EXCLUDED.display_name, "
            "description = EXCLUDED.description, instructions = EXCLUDED.instructions, "
            "updated_at = EXCLUDED.updated_at",
            (box_id, display_name, description, instructions, now),
        )
        return BoxMeta(box_id, display_name, description, instructions, now)

    def meta_for_box(self, box_id: str) -> BoxMeta | None:
        row = self._conn.execute(
            "SELECT box_id, display_name, description, instructions, updated_at "
            "FROM box_meta WHERE box_id = ?",
            (box_id,),
        ).fetchone()
        return _meta_from_row(row) if row else None

    def instructions_changed_at(self, box_id: str) -> str | None:
        """When this box's standing instructions were last written to its
        volume, or None if Flotta has never written them after creation.

        **Read from the events table rather than a column**, for two reasons.
        `box_meta.updated_at` moves when an agent is *renamed*, and a rename
        must not look like an instruction change — the app starts a fresh
        conversation on one and not the other, so conflating them would throw
        away a transcript for a typo fix. And changing what an agent *is* is
        exactly the kind of thing the timeline exists to record, so the fact
        has to be an event regardless; storing it twice would be the copy that
        goes stale.

        Ordered by `id`, not `ts`: the id is monotonic per insert, while two
        events written inside the same second are tied on the timestamp.
        """
        self._require("box", box_id)
        row = self._conn.execute(
            "SELECT ts FROM events WHERE entity_kind = 'box' AND entity_id = ? "
            "AND type = ? ORDER BY id DESC LIMIT 1",
            (box_id, INSTRUCTIONS_CHANGED),
        ).fetchone()
        return str(row["ts"]) if row else None

    def meta_for_boxes(self, box_ids: list[str]) -> dict[str, BoxMeta]:
        """One query for the fleet list, not one per row."""
        if not box_ids:
            return {}
        marks = ", ".join("?" for _ in box_ids)
        rows = self._conn.execute(
            "SELECT box_id, display_name, description, instructions, updated_at "
            f"FROM box_meta WHERE box_id IN ({marks})",
            tuple(box_ids),
        ).fetchall()
        return {str(r["box_id"]): _meta_from_row(r) for r in rows}

    # -- how an agent opens a conversation (FLOTTA-279) ---------------------

    def set_box_greeting(
        self, box_id: str, *, welcome: Any = None, starters: Any = ()
    ) -> BoxGreeting | None:
        """Keep an agent's welcome and starters; both replaced, as its name and
        description are. With neither, the row goes: "none" is no row, so a
        reader never has to tell an empty greeting from a missing one.

        Its own table and not two columns on `box_meta`: that row is replaced
        whole by a rename, and on SQLite by `INSERT OR REPLACE`, which would
        take a welcome with it.
        """
        if self.get_box(box_id) is None:
            raise UnknownEntityError(f"no box {box_id!r}")
        welcome, starters = validate_greeting(welcome, starters)
        if welcome is None and not starters:
            self._conn.execute("DELETE FROM box_greetings WHERE box_id = ?", (box_id,))
            return None
        now = _utcnow()
        self._conn.execute(
            "INSERT INTO box_greetings (box_id, welcome, starters_json, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT (box_id) DO UPDATE SET welcome = EXCLUDED.welcome, "
            "starters_json = EXCLUDED.starters_json, updated_at = EXCLUDED.updated_at",
            (box_id, welcome, json.dumps(list(starters)), now),
        )
        return BoxGreeting(box_id, welcome, starters, now)

    def greeting_for_box(self, box_id: str) -> BoxGreeting | None:
        return self.greetings_for_boxes([box_id]).get(box_id)

    def greetings_for_boxes(self, box_ids: list[str]) -> dict[str, BoxGreeting]:
        """One query for the fleet list, as `meta_for_boxes` is."""
        if not box_ids:
            return {}
        marks = ", ".join("?" for _ in box_ids)
        rows = self._conn.execute(
            "SELECT box_id, welcome, starters_json, updated_at "
            f"FROM box_greetings WHERE box_id IN ({marks})",
            tuple(box_ids),
        ).fetchall()
        return {
            str(r["box_id"]): BoxGreeting(
                box_id=str(r["box_id"]),
                welcome=r["welcome"],
                starters=tuple(json.loads(r["starters_json"] or "[]")),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        }

    # -- per-agent model ---------------------------------------------------

    def set_box_model(self, box_id: str, model: str | None) -> None:
        """Record the model an agent runs; None goes back to the fleet default.

        Validated here as well as at the edge, so no caller can store a value
        that is not a model id — the same rule as a box name.
        """
        from flotta.inference import validate_model

        self._require("box", box_id)
        if model is None:
            self._conn.execute("DELETE FROM box_models WHERE box_id = ?", (box_id,))
            return
        value = validate_model(model)
        self._conn.execute(
            "INSERT OR REPLACE INTO box_models (box_id, model, updated_at) VALUES (?, ?, ?)"
            if not self.is_postgres
            else "INSERT INTO box_models (box_id, model, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (box_id) DO UPDATE SET model = EXCLUDED.model, "
            "updated_at = EXCLUDED.updated_at",
            (box_id, value, _utcnow()),
        )

    def model_for_box(self, box_id: str) -> str | None:
        """This agent's own model, or None when it runs the fleet default."""
        row = self._conn.execute(
            "SELECT model FROM box_models WHERE box_id = ?", (box_id,)
        ).fetchone()
        return str(row["model"]) if row else None

    def models_for_boxes(self, box_ids: list[str]) -> dict[str, str]:
        """One query for the fleet list, not one per row."""
        if not box_ids:
            return {}
        marks = ", ".join("?" for _ in box_ids)
        rows = self._conn.execute(
            f"SELECT box_id, model FROM box_models WHERE box_id IN ({marks})",
            tuple(box_ids),
        ).fetchall()
        return {str(r["box_id"]): str(r["model"]) for r in rows}

    def models_given(self, box_ids: list[str]) -> dict[str, str]:
        """The model each agent's machine was last given, from its timeline.

        Not the same as `models_for_boxes` plus the fleet default (FLOTTA-86).
        An agent that follows the default was given it when it was created or
        reset, and changing the default afterwards writes nothing to its
        machine, so only this says what it runs now. Absent for an agent with
        no `model_set` event, which predates FLOTTA-39.
        """
        if not box_ids:
            return {}
        marks = ", ".join("?" for _ in box_ids)
        rows = self._conn.execute(
            "SELECT entity_id, payload_json FROM events "
            f"WHERE entity_kind = 'box' AND type = 'model_set' AND entity_id IN ({marks}) "
            "ORDER BY id",
            tuple(box_ids),
        ).fetchall()
        given: dict[str, str] = {}
        for row in rows:
            model = json.loads(row["payload_json"] or "{}").get("model")
            if isinstance(model, str) and model:
                given[str(row["entity_id"])] = model
        return given

    def latest_box_events(self, box_ids: list[str], types: Iterable[str]) -> dict[str, Event]:
        """Each box's most recent event of any of `types`, keyed by box id.

        For a question about where something *stands* — whether a model
        change is still under way, say (FLOTTA-99) — which is the last of
        several event types and not a count of any one. Boxes with none are
        absent.
        """
        wanted = list(types)
        if not box_ids or not wanted:
            return {}
        ids = ", ".join("?" for _ in box_ids)
        kinds = ", ".join("?" for _ in wanted)
        rows = self._conn.execute(
            "SELECT * FROM events "
            f"WHERE entity_kind = 'box' AND entity_id IN ({ids}) AND type IN ({kinds}) "
            "ORDER BY id",
            (*box_ids, *wanted),
        ).fetchall()
        latest: dict[str, Event] = {}
        for row in rows:
            latest[str(row["entity_id"])] = _event_from_row(row)
        return latest

    def box_events_of_type(self, type: str, *, limit: int = 500) -> list[Event]:
        """The newest `limit` box events of one type, fleet-wide, newest first.

        For a record kept on each agent's timeline and read across the fleet:
        the agents an update passed by (FLOTTA-211), listed on its build.
        """
        rows = self._conn.execute(
            "SELECT * FROM events WHERE entity_kind = 'box' AND type = ? ORDER BY id DESC LIMIT ?",
            (type, limit),
        ).fetchall()
        return [_event_from_row(row) for row in rows]

    # -- builds -------------------------------------------------------------

    def start_build(
        self,
        hermes_ref: str,
        *,
        now: datetime | None = None,
        status: str = "building",
        after: dict | None = None,
        commit: str | None = None,
        requested_by: str | None = None,
    ) -> Build:
        """Claim the fleet for an update, or raise `BuildInProgressError`.

        The check and the insert are **one guarded transaction**. Read first
        and insert after — which is what this did — leaves two POSTs able to
        pass the same check and both start, because `guard="builds"` serialises
        the write and not the decision that led to it. That is the same
        read-check-write the concurrency caps are guarded for.

        Written before the builder is called, for the reason `reserve_box`
        reserves a row before provisioning: a control plane that dies mid-build
        should leave something that says so rather than silence.
        """
        build_id = f"bld-{uuid.uuid4().hex[:12]}"
        moment = now or datetime.now(UTC)
        with self._conn.transaction(guard="builds"):
            active = self._active_build(moment)
            if active is not None:
                raise BuildInProgressError(
                    f"an update is already running ({active.id}, {active.hermes_ref}, "
                    f"{active.status})"
                )
            self._conn.execute(
                "INSERT INTO builds (id, hermes_ref, status, started_at, after_json, commit_sha, "
                "requested_by, stage_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    build_id,
                    hermes_ref,
                    status,
                    moment.isoformat(),
                    json.dumps(after) if after else None,
                    commit,
                    requested_by,
                    moment.isoformat(),
                ),
            )
        now_s = moment.isoformat()
        return Build(
            id=build_id,
            hermes_ref=hermes_ref,
            status=status,
            image=None,
            error=None,
            started_at=now_s,
            finished_at=None,
            after=after,
            commit=commit,
            requested_by=requested_by,
        )

    def active_build(self, *, now: datetime | None = None) -> Build | None:
        """The update still at work, if any (FLOTTA-320)."""
        return self._active_build(now or datetime.now(UTC))

    def add_build_after(self, build_id: str, after: dict) -> Build:
        """Add to what a running build does once its image exists.

        A second click for the same Hermes while one is under way joins it,
        rather than being refused: "update this agent too" is not a conflict.
        """
        with self._conn.transaction(guard="builds"):
            build = self.get_build(build_id)
            if build is None:
                raise UnknownEntityError(f"no build {build_id!r}")
            merged = merge_after(build.after, after)
            self._conn.execute(
                "UPDATE builds SET after_json = ? WHERE id = ?", (json.dumps(merged), build_id)
            )
        found = self.get_build(build_id)
        assert found is not None
        return found

    def set_build_stage(
        self,
        build_id: str,
        status: str,
        *,
        test_state: str | None = None,
        tested: str | None = None,
    ) -> bool:
        """Move a build on (`testing` → `building` → `rolling`), noting staging's test.

        Only a build still at work moves: one a newer process closed, or the
        operator stopped, stays closed. Whether it moved.
        """
        stamp = _utcnow()
        sets, args = ["status = ?", "stage_at = ?"], [status, stamp]
        if test_state is not None:
            sets.append("test_state = ?")
            args.append(test_state)
        if tested is not None:
            sets.append("tested = ?")
            args.append(tested)
        self._conn.execute(
            f"UPDATE builds SET {', '.join(sets)} "
            "WHERE id = ? AND status IN ('testing', 'building', 'rolling')",
            (*args, build_id),
        )
        row = self._conn.execute("SELECT stage_at FROM builds WHERE id = ?", (build_id,)).fetchone()
        return row is not None and row["stage_at"] == stamp

    def cancel_build(self, build_id: str, reason: str) -> None:
        """Stop a build from doing anything once its image exists."""
        self._conn.execute(
            "UPDATE builds SET status = 'canceled', error = ?, finished_at = ? "
            "WHERE id = ? AND status IN ('testing', 'building', 'rolling')",
            (reason, _utcnow(), build_id),
        )

    def interrupt_builds(self, reason: str) -> int:
        """Close every build still at work: its thread died with the process before."""
        rows = self._conn.execute(
            "SELECT id FROM builds WHERE status IN ('testing', 'building')"
        ).fetchall()
        self._conn.execute(
            "UPDATE builds SET status = 'failed', error = ?, finished_at = ? "
            "WHERE status IN ('testing', 'building')",
            (reason, _utcnow()),
        )
        return len(rows)

    def done_build_for(self, hermes_ref: str, commit: str | None) -> Build | None:
        """The newest image built at this Hermes and this commit."""
        if not commit:
            return None
        row = self._conn.execute(
            "SELECT * FROM builds WHERE status IN ('done', 'rolling') AND hermes_ref = ? "
            "AND commit_sha = ? AND image IS NOT NULL ORDER BY started_at DESC, id DESC LIMIT 1",
            (hermes_ref, commit),
        ).fetchone()
        return _build_from_row(row) if row else None

    def failed_build_for(self, hermes_ref: str, commit: str | None) -> Build | None:
        """The newest failed attempt at this Hermes and this commit, if any."""
        row = self._conn.execute(
            # One a restart cut short is not a verdict: try it again.
            "SELECT * FROM builds WHERE status = 'failed' AND hermes_ref = ? "
            f"AND {_same_commit(commit)} AND {_A_VERDICT} "
            "ORDER BY started_at DESC, id DESC LIMIT 1",
            (hermes_ref, *_commit_params(commit), *_NOT_A_VERDICT),
        ).fetchone()
        return _build_from_row(row) if row else None

    def ended_build_for(self, hermes_ref: str, commit: str | None) -> Build | None:
        """The newest attempt at this Hermes and commit that failed or was stopped.

        What automatic updates ask before starting one: neither is tried again
        by itself. A restart cutting one short is not a verdict.
        """
        row = self._conn.execute(
            "SELECT * FROM builds WHERE status IN ('failed', 'canceled') AND hermes_ref = ? "
            f"AND {_same_commit(commit)} AND {_A_VERDICT} "
            "ORDER BY started_at DESC, id DESC LIMIT 1",
            (hermes_ref, *_commit_params(commit), *_NOT_A_VERDICT),
        ).fetchone()
        return _build_from_row(row) if row else None

    def hermes_passed_staging(self, hermes_ref: str) -> bool:
        """Whether staging has passed this Hermes for any build of ours."""
        row = self._conn.execute(
            "SELECT 1 FROM builds WHERE hermes_ref = ? AND test_state = 'passed' LIMIT 1",
            (hermes_ref,),
        ).fetchone()
        return row is not None

    # -- staging's Hermes tests (FLOTTA-320) ---------------------------------

    def start_hermes_test(self, hermes_ref: str) -> HermesTest:
        test_id = f"ht-{uuid.uuid4().hex[:12]}"
        now = _utcnow()
        self._conn.execute(
            "INSERT INTO hermes_tests (id, hermes_ref, state, upgrade_ids, created_at, "
            "updated_at) VALUES (?, ?, 'building', '[]', ?, ?)",
            (test_id, hermes_ref, now, now),
        )
        found = self.get_hermes_test(test_id)
        assert found is not None
        return found

    def get_hermes_test(self, test_id: str) -> HermesTest | None:
        row = self._conn.execute("SELECT * FROM hermes_tests WHERE id = ?", (test_id,)).fetchone()
        return _hermes_test_from_row(row) if row else None

    def active_hermes_test(self, hermes_ref: str) -> HermesTest | None:
        row = self._conn.execute(
            "SELECT * FROM hermes_tests WHERE hermes_ref = ? AND state IN "
            "('building', 'upgrading', 'replying') ORDER BY created_at DESC, id DESC LIMIT 1",
            (hermes_ref,),
        ).fetchone()
        return _hermes_test_from_row(row) if row else None

    def update_hermes_test(
        self,
        test_id: str,
        *,
        state: str | None = None,
        image: str | None = None,
        detail: str | None = None,
        error: str | None = None,
        upgrade_ids: list[str] | None = None,
    ) -> HermesTest:
        sets, args = ["updated_at = ?"], [_utcnow()]
        for column, value in (("state", state), ("image", image), ("detail", detail)):
            if value is not None:
                sets.append(f"{column} = ?")
                args.append(value)
        if error is not None:
            sets.append("error = ?")
            args.append(error)
        if upgrade_ids is not None:
            sets.append("upgrade_ids = ?")
            args.append(json.dumps(upgrade_ids))
        if state in ("passed", "failed"):
            sets.append("finished_at = ?")
            args.append(_utcnow())
        # A test a newer process closed stays closed (see `finish_build`).
        self._conn.execute(
            f"UPDATE hermes_tests SET {', '.join(sets)} "
            "WHERE id = ? AND state NOT IN ('passed', 'failed')",
            (*args, test_id),
        )
        found = self.get_hermes_test(test_id)
        assert found is not None
        return found

    def interrupt_hermes_tests(self, reason: str) -> int:
        rows = self._conn.execute(
            "SELECT id FROM hermes_tests WHERE state IN ('building', 'upgrading', 'replying')"
        ).fetchall()
        self._conn.execute(
            "UPDATE hermes_tests SET state = 'failed', error = ?, updated_at = ?, "
            "finished_at = ? WHERE state IN ('building', 'upgrading', 'replying')",
            (reason, _utcnow(), _utcnow()),
        )
        return len(rows)

    # -- automatic updates and what an agent runs (FLOTTA-320) ----------------

    def set_box_auto_update(self, box_id: str, auto: bool | None) -> Box:
        """An agent's own say on automatic updates; `None` follows the platform."""
        if self.get_box(box_id) is None:
            raise UnknownEntityError(f"no box {box_id!r}")
        self._conn.execute(
            "UPDATE boxes SET auto_update = ? WHERE id = ?",
            (None if auto is None else int(auto), box_id),
        )
        found = self.get_box(box_id)
        assert found is not None
        return found

    def note_box_image(self, box_id: str, image: str | None) -> None:
        """Remember the image an agent was last seen running."""
        if not image:
            return
        self._conn.execute(
            "UPDATE boxes SET seen_image = ?, seen_image_at = ? WHERE id = ?",
            (image, _utcnow(), box_id),
        )

    def _active_build(self, now: datetime) -> Build | None:
        """An update that is still running, ignoring ones that never ended.

        A control plane killed mid-build leaves `building` behind forever, and
        without this every later update would be refused by a job that stopped
        existing when the process did. A stale row is not marked finished — it
        is unknown, not failed, and saying otherwise would be inventing an
        outcome nothing observed.
        """
        row = self._conn.execute(
            "SELECT * FROM builds WHERE status IN ('testing', 'building', 'rolling') "
            "ORDER BY started_at DESC, id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        build = _build_from_row(row)
        try:
            started = datetime.fromisoformat(row.get("stage_at") or build.started_at)
        except ValueError:
            # An unparseable timestamp is not evidence of abandonment; leaving
            # the lock in place is the safe reading.
            return build
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        # A build waiting on staging's test (FLOTTA-320) is waiting on agents
        # that move only while asleep: hours, not minutes. A restart closes it
        # (`interrupt_builds`), so the longer allowance hides nothing.
        stale = BUILD_TESTING_STALE_S if build.status == "testing" else BUILD_STALE_S
        return None if (now - started).total_seconds() > stale else build

    def mark_rolling(self, build_id: str) -> None:
        """The image exists; agents are moving. Still not finished."""
        self._conn.execute("UPDATE builds SET status = ? WHERE id = ?", ("rolling", build_id))

    def finish_build(
        self, build_id: str, *, image: str | None = None, error: str | None = None
    ) -> bool:
        """Close a build. `image` on success, `error` on failure — never both."""
        if (image is None) == (error is None):
            raise ValueError("a finished build has exactly one of an image or an error")
        stamp = _utcnow()
        # Only one still at work: a build a newer process already closed (a
        # deploy's new instance, `interrupt_builds`) is not reopened by the old
        # instance's thread finishing late.
        self._conn.execute(
            "UPDATE builds SET status = ?, image = ?, error = ?, finished_at = ? "
            "WHERE id = ? AND status IN ('testing', 'building', 'rolling')",
            ("done" if image else "failed", image, error, stamp, build_id),
        )
        row = self._conn.execute(
            "SELECT finished_at FROM builds WHERE id = ?", (build_id,)
        ).fetchone()
        return row is not None and row["finished_at"] == stamp

    def latest_build(self) -> Build | None:
        row = self._conn.execute(
            "SELECT * FROM builds ORDER BY started_at DESC, id DESC LIMIT 1"
        ).fetchone()
        return _build_from_row(row) if row else None

    def last_successful_build(self) -> Build | None:
        """The newest build that produced an image.

        This is **what the fleet actually runs**, as opposed to the source pin,
        which is only what the next build would use if nobody said otherwise.
        The two diverge permanently the moment an update is started from the
        app: it builds at the ref it was given and never edits source, so a
        comparison against the pin would report the fleet as behind forever,
        offering an update that had already been applied.
        """
        row = self._conn.execute(
            "SELECT * FROM builds WHERE status = 'done' ORDER BY finished_at DESC, id DESC LIMIT 1"
        ).fetchone()
        return _build_from_row(row) if row else None

    def get_build(self, build_id: str) -> Build | None:
        row = self._conn.execute(
            "SELECT * FROM builds WHERE id = ?",
            (build_id,),
        ).fetchone()
        return _build_from_row(row) if row else None

    def list_builds(self, limit: int = 10) -> list[Build]:
        rows = self._conn.execute(
            "SELECT * FROM builds ORDER BY started_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_build_from_row(r) for r in rows]

    # -- upgrades (FLOTTA-319) ------------------------------------------------

    _UPGRADE_COLUMNS = (
        "id, box_id, org_id, image, previous_image, reason, requested_by, rollout_id, "
        "canary, state, waiting, waiting_since, attempts, snapshot_id, detail, error, "
        "created_at, updated_at, started_at, finished_at"
    )

    def request_upgrade(
        self,
        box_id: str,
        *,
        org_id: str,
        image: str,
        reason: str = "requested",
        requested_by: str | None = None,
        rollout_id: str | None = None,
        canary: bool = False,
        waiting: str | None = None,
        now: datetime | None = None,
    ) -> tuple[Upgrade, bool]:
        """Ask for `box_id` to move onto `image`: `(the request, whether it is new)`.

        **One open request per agent**, decided in one guarded transaction, so
        a second click cannot start a second upgrade (FLOTTA-319: two clicks
        thirty seconds apart, and Fly refused one of them):

        - one already open for the same image is the answer, unchanged;
        - one still queued for another image is `superseded` by this one;
        - one being applied raises `UpgradeBusyError`: it cannot be called back
          halfway, and the caller can ask again once it has finished.
        """
        moment = (now or datetime.now(UTC)).isoformat()
        with self._conn.transaction(guard="upgrades"):
            return self._put_upgrade(
                box_id,
                org_id=org_id,
                image=image,
                reason=reason,
                requested_by=requested_by,
                rollout_id=rollout_id,
                canary=canary,
                waiting=waiting,
                moment=moment,
            )

    def _put_upgrade(
        self,
        box_id: str,
        *,
        org_id: str,
        image: str,
        reason: str,
        requested_by: str | None,
        rollout_id: str | None,
        canary: bool,
        waiting: str | None,
        moment: str,
    ) -> tuple[Upgrade, bool]:
        """`request_upgrade`, inside a transaction the caller holds on `upgrades`."""
        current = self._open_upgrade(box_id)
        if current is not None:
            if _same_image_ref(current.image, image):
                return current, False
            if current.state in UPGRADE_IN_FLIGHT:
                raise UpgradeBusyError(
                    f"an upgrade of this agent to {current.image} is being applied "
                    f"({current.state}); ask again once it has finished",
                    current,
                )
            self._conn.execute(
                "UPDATE upgrades SET state = 'superseded', detail = ?, updated_at = ?, "
                "finished_at = ? WHERE id = ?",
                (f"replaced by a request for {image}", moment, moment, current.id),
            )
        upgrade_id = f"upg-{uuid.uuid4().hex[:12]}"
        self._conn.execute(
            "INSERT INTO upgrades (id, box_id, org_id, image, reason, requested_by, "
            "rollout_id, canary, state, waiting, waiting_since, attempts, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, 0, ?, ?)",
            (
                upgrade_id,
                box_id,
                org_id,
                image,
                reason,
                requested_by,
                rollout_id,
                1 if canary else 0,
                waiting,
                moment if waiting else None,
                moment,
                moment,
            ),
        )
        made = self.get_upgrade(upgrade_id)
        assert made is not None
        return made, True

    def _open_upgrade(self, box_id: str) -> Upgrade | None:
        marks = ", ".join("?" for _ in UPGRADE_OPEN)
        row = self._conn.execute(
            f"SELECT {self._UPGRADE_COLUMNS} FROM upgrades WHERE box_id = ? "
            f"AND state IN ({marks}) ORDER BY created_at DESC, id DESC LIMIT 1",
            (box_id, *UPGRADE_OPEN),
        ).fetchone()
        return _upgrade_from_row(row) if row else None

    def open_upgrade(self, box_id: str) -> Upgrade | None:
        """The agent's request that has not finished, if it has one."""
        return self._open_upgrade(box_id)

    def last_finished_upgrade(self, box_id: str) -> Upgrade | None:
        """The agent's newest request that ended, `superseded` ones aside."""
        row = self._conn.execute(
            f"SELECT {self._UPGRADE_COLUMNS} FROM upgrades WHERE box_id = ? "
            "AND state IN ('done', 'rolled_back', 'failed', 'canceled') "
            "ORDER BY finished_at DESC, id DESC LIMIT 1",
            (box_id,),
        ).fetchone()
        return _upgrade_from_row(row) if row else None

    def get_upgrade(self, upgrade_id: str) -> Upgrade | None:
        row = self._conn.execute(
            f"SELECT {self._UPGRADE_COLUMNS} FROM upgrades WHERE id = ?", (upgrade_id,)
        ).fetchone()
        return _upgrade_from_row(row) if row else None

    def list_upgrades(
        self,
        *,
        box_id: str | None = None,
        rollout_id: str | None = None,
        states: tuple[str, ...] | None = None,
        limit: int = 200,
    ) -> list[Upgrade]:
        """Requests, oldest first: the order the loop takes them in."""
        where: list[str] = []
        params: list[Any] = []
        if box_id is not None:
            where.append("box_id = ?")
            params.append(box_id)
        if rollout_id is not None:
            where.append("rollout_id = ?")
            params.append(rollout_id)
        if states:
            where.append(f"state IN ({', '.join('?' for _ in states)})")
            params.extend(states)
        clause = f"WHERE {' AND '.join(where)} " if where else ""
        rows = self._conn.execute(
            f"SELECT {self._UPGRADE_COLUMNS} FROM upgrades {clause}"
            "ORDER BY canary DESC, created_at, id LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [_upgrade_from_row(r) for r in rows]

    def claim_upgrade(
        self, upgrade_id: str, *, from_states: tuple[str, ...], to_state: str
    ) -> bool:
        """Move a request on only if it is still where the caller saw it.

        Two control planes overlap for a minute on every deploy, and each runs
        the loop: this is what stops both applying the same request.
        """
        moment = _utcnow()
        marks = ", ".join("?" for _ in from_states)
        with self._conn.transaction(guard="upgrades"):
            row = self._conn.execute(
                f"SELECT state FROM upgrades WHERE id = ? AND state IN ({marks})",
                (upgrade_id, *from_states),
            ).fetchone()
            if row is None:
                return False
            started = ", started_at = ?" if to_state == "snapshotting" else ""
            values: tuple[Any, ...] = (to_state, moment)
            if started:
                values += (moment,)
            self._conn.execute(
                f"UPDATE upgrades SET state = ?, waiting = NULL, waiting_since = NULL, "
                f"updated_at = ?{started} WHERE id = ?",
                (*values, upgrade_id),
            )
        return True

    def update_upgrade(self, upgrade_id: str, **fields: Any) -> Upgrade:
        """Set some of a request's fields. A finishing state stamps `finished_at`.

        `waiting` keeps the `waiting_since` it already had when the reason is the
        same, so "waiting since" means since the agent first had to wait for it.
        """
        allowed = {
            "state",
            "waiting",
            "attempts",
            "previous_image",
            "snapshot_id",
            "detail",
            "error",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"not an upgrade field: {', '.join(sorted(unknown))}")
        current = self.get_upgrade(upgrade_id)
        if current is None:
            raise KeyError(upgrade_id)
        moment = _utcnow()
        sets = [f"{key} = ?" for key in fields]
        values = list(fields.values())
        if "waiting" in fields:
            if fields["waiting"] is None:
                sets.append("waiting_since = NULL")
            elif fields["waiting"] != current.waiting or current.waiting_since is None:
                sets.append("waiting_since = ?")
                values.append(moment)
        if fields.get("state") in UPGRADE_FINISHED:
            sets.append("finished_at = ?")
            values.append(moment)
            if "waiting" not in fields:
                sets.append("waiting = NULL, waiting_since = NULL")
        sets.append("updated_at = ?")
        values.append(moment)
        self._conn.execute(
            f"UPDATE upgrades SET {', '.join(sets)} WHERE id = ?", (*values, upgrade_id)
        )
        updated = self.get_upgrade(upgrade_id)
        assert updated is not None
        return updated

    # -- rollouts -------------------------------------------------------------

    _ROLLOUT_COLUMNS = (
        "id, image, hermes_ref, build_id, state, requested_by, error, created_at, finished_at"
    )

    def start_rollout(
        self,
        image: str,
        *,
        canaries: Sequence[Box] = (),
        others: Sequence[Box] = (),
        hermes_ref: str | None = None,
        build_id: str | None = None,
        requested_by: str | None = None,
    ) -> tuple[Rollout, dict[str, tuple[Upgrade, bool] | UpgradeBusyError]]:
        """A rollout of `image` and a request for each agent; raises if one is under way.

        **All in one transaction.** The loop may sweep at any moment, and a
        rollout it met before its agents looked like one whose canaries had all
        passed (FLOTTA-333). `others` wait for `canaries`; with none to wait
        for, the rollout starts `rolling`. Answers what became of each agent's
        request, by its id: `request_upgrade`'s answer, or why it was refused.
        """
        rollout_id = f"rol-{uuid.uuid4().hex[:12]}"
        moment = _utcnow()
        asked: dict[str, tuple[Upgrade, bool] | UpgradeBusyError] = {}
        with self._conn.transaction(guard=("rollouts", "upgrades")):
            active = self.active_rollout()
            if active is not None:
                raise BuildInProgressError(
                    f"a rollout of {active.image} is under way ({active.id}, {active.state})"
                )
            self._conn.execute(
                "INSERT INTO rollouts (id, image, hermes_ref, build_id, state, requested_by, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    rollout_id,
                    image,
                    hermes_ref,
                    build_id,
                    "canary" if canaries else "rolling",
                    requested_by,
                    moment,
                ),
            )
            for box, canary in [(b, True) for b in canaries] + [(b, False) for b in others]:
                try:
                    asked[box.id] = self._put_upgrade(
                        box.id,
                        org_id=box.org,
                        image=image,
                        reason="rollout",
                        requested_by=requested_by,
                        rollout_id=rollout_id,
                        canary=canary,
                        waiting="canary" if canaries and not canary else None,
                        moment=_utcnow(),  # Its own: the queue is read in this order.
                    )
                except UpgradeBusyError as exc:  # Raised before it writes anything.
                    asked[box.id] = exc
        made = self.get_rollout(rollout_id)
        assert made is not None
        return made, asked

    def active_rollout(self) -> Rollout | None:
        row = self._conn.execute(
            f"SELECT {self._ROLLOUT_COLUMNS} FROM rollouts WHERE state IN ('canary', 'rolling') "
            "ORDER BY created_at DESC, id DESC LIMIT 1"
        ).fetchone()
        return _rollout_from_row(row) if row else None

    def get_rollout(self, rollout_id: str) -> Rollout | None:
        row = self._conn.execute(
            f"SELECT {self._ROLLOUT_COLUMNS} FROM rollouts WHERE id = ?", (rollout_id,)
        ).fetchone()
        return _rollout_from_row(row) if row else None

    def list_rollouts(self, limit: int = 10) -> list[Rollout]:
        rows = self._conn.execute(
            f"SELECT {self._ROLLOUT_COLUMNS} FROM rollouts ORDER BY created_at DESC, id DESC "
            "LIMIT ?",
            (limit,),
        ).fetchall()
        return [_rollout_from_row(r) for r in rows]

    def set_rollout_state(self, rollout_id: str, state: str, *, error: str | None = None) -> None:
        finished = state in ("done", "failed", "canceled")
        # Decided here, not in SQL: `CASE WHEN ?` with 1 or 0 is fine on SQLite
        # and refused by Postgres (integer is not boolean), which failed every
        # upgrade sweep on production once a rollout moved on (FLOTTA-327).
        self._conn.execute(
            "UPDATE rollouts SET state = ?, error = COALESCE(?, error), "
            "finished_at = COALESCE(?, finished_at) WHERE id = ?",
            (state, error, _utcnow() if finished else None, rollout_id),
        )

    # -- machine leases -------------------------------------------------------

    def acquire_lease(
        self,
        box_id: str,
        *,
        holder: str,
        what: str,
        ttl_s: float,
        now: datetime | None = None,
    ) -> Lease | None:
        """Take the agent's machine for `ttl_s`, or answer the lease in the way.

        `None` means it is ours (taken, or renewed when `holder` already held
        it). A lease past `expires_at` is anybody's: its holder died.
        """
        moment = now or datetime.now(UTC)
        with self._conn.transaction(guard="box_leases"):
            row = self._conn.execute(
                "SELECT box_id, holder, what, acquired_at, expires_at FROM box_leases "
                "WHERE box_id = ?",
                (box_id,),
            ).fetchone()
            if row is not None:
                held = _lease_from_row(row)
                if held.holder != holder and _parse_utc(held.expires_at) > moment:
                    return held
                self._conn.execute("DELETE FROM box_leases WHERE box_id = ?", (box_id,))
            self._conn.execute(
                "INSERT INTO box_leases (box_id, holder, what, acquired_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    box_id,
                    holder,
                    what,
                    moment.isoformat(),
                    (moment + timedelta(seconds=ttl_s)).isoformat(),
                ),
            )
        return None

    def release_lease(self, box_id: str, *, holder: str) -> None:
        self._conn.execute(
            "DELETE FROM box_leases WHERE box_id = ? AND holder = ?", (box_id, holder)
        )

    def current_lease(self, box_id: str, *, now: datetime | None = None) -> Lease | None:
        """The live lease on the agent's machine, if any: an expired one is none."""
        row = self._conn.execute(
            "SELECT box_id, holder, what, acquired_at, expires_at FROM box_leases WHERE box_id = ?",
            (box_id,),
        ).fetchone()
        if row is None:
            return None
        held = _lease_from_row(row)
        moment = now or datetime.now(UTC)
        return held if _parse_utc(held.expires_at) > moment else None

    def set_settings(self, values: dict[str, str]) -> None:
        """Apply several overrides at once, all or nothing.

        An empty value clears that override rather than storing a blank, which
        is what an emptied field in the app means.

        One transaction because the API validates the whole request and refuses
        it whole: writing key by key on autocommit would let a database failure
        halfway through apply a prefix of the change, leaving the fleet
        configured with part of what was asked for and the form showing the
        rest.

        Guarded, even though this is not a read-check-write against a cap.
        `test_every_read_check_write_is_guarded` reads this file and insists
        every transaction names a table, and that rule is worth keeping
        absolute: it exists because three transactions once lost their guard
        during the Postgres migration and all 453 tests still passed. Carving
        out an exception is how that scanner stops being able to see anything.
        The lock costs nothing here — settings are written by a person, rarely.
        """
        with self._conn.transaction(guard="settings"):
            for key, value in values.items():
                if value:
                    self.set_setting(key, value)
                else:
                    self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    # -- agent templates (FLOTTA-269) ----------------------------------------

    def agent_templates(self) -> dict[str, tuple[dict[str, Any], str]]:
        """Every template the operator changed: `{id: (changes, updated_at)}`.

        Read whole, like the settings: there are a dozen templates, and a front
        end shows them together. What a change may hold is `flotta.agent_templates`'s
        to say; the store keeps what it is given.
        """
        rows = self._conn.execute(
            "SELECT id, changes, updated_at FROM agent_templates ORDER BY id"
        ).fetchall()
        return {r["id"]: (json.loads(r["changes"]), r["updated_at"]) for r in rows}

    def set_agent_template(self, template_id: str, changes: dict[str, Any]) -> str:
        """Keep the operator's changes to one template, replacing any before.

        Returns when. Nothing to keep is refused: that is `clear_agent_template`,
        and a row holding no change would say "changed" about a template that
        is exactly the front end's.
        """
        name = validate_template(template_id)
        if name is None:
            raise InvalidBoxMetaError("a template has a name")
        if not changes:
            raise ValueError("no changes to keep: clear the template instead")
        now = _utcnow()
        self._conn.execute(
            "INSERT INTO agent_templates (id, changes, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET changes = EXCLUDED.changes, "
            "updated_at = EXCLUDED.updated_at",
            (name, json.dumps(changes, sort_keys=True), now),
        )
        return now

    def clear_agent_template(self, template_id: str) -> bool:
        """Forget the operator's changes to one template. Returns whether there were any."""
        had = template_id in self.agent_templates()
        self._conn.execute("DELETE FROM agent_templates WHERE id = ?", (template_id,))
        return had

    def clear_setting(self, key: str) -> bool:
        """Forget an override, so the environment decides again. Returns whether
        there was one — the difference between "reset to the default" and "there
        was nothing to reset"."""
        had = key in self.all_settings()
        self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        return had

    def revoke_repo(self, box_id: str, repo: str) -> bool:
        """Withdraw a grant. Returns whether there was one."""
        normalised = normalise_repo(repo)
        had = normalised in self.repos_for_box(box_id)
        self._conn.execute(
            "DELETE FROM box_repos WHERE box_id = ? AND repo = ?", (box_id, normalised)
        )
        return had

    def repos_for_box(self, box_id: str) -> list[str]:
        """Every repository this box may use, sorted."""
        rows = self._conn.execute(
            "SELECT repo FROM box_repos WHERE box_id = ? ORDER BY repo", (box_id,)
        )
        return [str(r["repo"]) for r in rows]

    def add_client_conversation(self, box_id: str, session_id: str) -> None:
        """A session on this box is its client's (FLOTTA-126). Idempotent.

        Hermes's stored id, the one it began under: a compressed conversation
        keeps answering to it. Anything not listed here is the agency's, so a
        session from before this table is never shown to a client.
        """
        self._get_box_or_raise(box_id)
        self._conn.execute(
            "INSERT INTO client_conversations (box_id, session_id, created_at) "
            "VALUES (?, ?, ?) ON CONFLICT (box_id, session_id) DO NOTHING",
            (box_id, session_id, _utcnow()),
        )

    def set_clients_answer_approvals(self, box_id: str, allowed: bool) -> None:
        """Whether this agent's client's people may answer its approvals (FLOTTA-124).

        A row means yes, so an agent nobody has decided about is a no.
        """
        self._get_box_or_raise(box_id)
        if not allowed:
            self._conn.execute("DELETE FROM client_approvers WHERE box_id = ?", (box_id,))
            return
        self._conn.execute(
            "INSERT INTO client_approvers (box_id, updated_at) VALUES (?, ?) "
            "ON CONFLICT (box_id) DO NOTHING",
            (box_id, _utcnow()),
        )

    def clients_answer_approvals(self, box_id: str) -> bool:
        row = self._conn.execute(
            "SELECT box_id FROM client_approvers WHERE box_id = ?", (box_id,)
        ).fetchone()
        return row is not None

    def set_suggests_next_steps(self, box_id: str, on: bool) -> None:
        """Whether follow-ups are proposed after this agent's answers (FLOTTA-282).

        A row means off, so an agent nobody has decided about proposes them.
        """
        self._get_box_or_raise(box_id)
        if on:
            self._conn.execute("DELETE FROM box_next_steps_off WHERE box_id = ?", (box_id,))
            return
        self._conn.execute(
            "INSERT INTO box_next_steps_off (box_id, updated_at) VALUES (?, ?) "
            "ON CONFLICT (box_id) DO NOTHING",
            (box_id, _utcnow()),
        )

    def suggests_next_steps(self, box_id: str) -> bool:
        row = self._conn.execute(
            "SELECT box_id FROM box_next_steps_off WHERE box_id = ?", (box_id,)
        ).fetchone()
        return row is None

    def next_steps_off(self, box_ids: list[str]) -> set[str]:
        """Which of these propose none. One query for the fleet list, not one per row."""
        if not box_ids:
            return set()
        marks = ", ".join("?" for _ in box_ids)
        rows = self._conn.execute(
            f"SELECT box_id FROM box_next_steps_off WHERE box_id IN ({marks})",
            tuple(box_ids),
        ).fetchall()
        return {str(r["box_id"]) for r in rows}

    def chat_turns_by(self, box_id: str, by: str, *, limit: int = 3, scan: int = 200) -> list[Run]:
        """`by`'s latest turns with this agent, newest first, in the conversation
        of the newest (FLOTTA-282): the `chat` runs the door recorded with that
        person's ticket. At most `limit`, out of the agent's newest `scan` turns,
        so a busy agent's other people cost a bounded read.

        Whatever their status: the newest may still be `running`, which a
        caller waiting for its answer wants to know.
        """
        rows = self._conn.execute(
            "SELECT * FROM tasks WHERE box_id = ? AND trigger_kind = 'chat' "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (box_id, scan),
        ).fetchall()
        turns: list[Run] = []
        conversation: str | None = None
        for row in rows:
            run = _run_from_row(row)
            given = run.input if isinstance(run.input, dict) else {}
            if given.get("by") != by:
                continue
            session = chat_conversation(given)
            if not turns:
                conversation = session
            elif session != conversation:
                continue
            turns.append(run)
            if len(turns) == limit:
                break
        return turns

    def set_client_spend_shown(self, org_id: str, client_id: str, shown: bool) -> None:
        """Whether this client's viewers see what its agents cost (M16.1, D29).

        A row means yes, so a client nobody has decided about sees nothing.
        """
        if self.get_client(org_id, client_id) is None:
            raise UnknownEntityError(f"no client {client_id!r} in org {org_id!r}")
        if not shown:
            self._conn.execute(
                "DELETE FROM client_spend_shown WHERE org_id = ? AND client_id = ?",
                (org_id, client_id),
            )
            return
        self._conn.execute(
            "INSERT INTO client_spend_shown (org_id, client_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (org_id, client_id) DO NOTHING",
            (org_id, client_id, _utcnow()),
        )

    def client_spend_shown(self, org_id: str, client_id: str) -> bool:
        row = self._conn.execute(
            "SELECT client_id FROM client_spend_shown WHERE org_id = ? AND client_id = ?",
            (org_id, client_id),
        ).fetchone()
        return row is not None

    def client_approvers(self, box_ids: list[str]) -> set[str]:
        """Which of these do. One query for the fleet list, not one per row."""
        if not box_ids:
            return set()
        marks = ", ".join("?" for _ in box_ids)
        rows = self._conn.execute(
            f"SELECT box_id FROM client_approvers WHERE box_id IN ({marks})",
            tuple(box_ids),
        ).fetchall()
        return {str(r["box_id"]) for r in rows}

    def require_custom_images(self, org_id: str) -> None:
        """Refuse unless `org_id`'s operator turned custom images on (M17.1).

        The one place the refusal is worded, for every caller that meets it.
        """
        org = self.get_org(org_id)
        if org is None or not org.custom_images:
            raise CustomImagesOffError(
                f"{org_id} cannot run its own images yet; the operator turns that on"
            )

    def set_box_image(self, box_id: str, image: str) -> Box:
        """A custom agent's new image, once its machine runs it (M17.1).

        Only a custom agent's: a Hermes agent's image is the fleet's, and is
        never written here.
        """
        box = self._get_box_or_raise(box_id)
        if box.runtime != "custom":
            raise InvalidImageError(f"{box.name} runs Hermes on the fleet's image")
        self._conn.execute(
            "UPDATE boxes SET image = ? WHERE id = ?", (validate_image_ref(image), box_id)
        )
        return self._get_box_or_raise(box_id)

    def set_org_custom_images(self, org_id: str, on: bool) -> Org:
        """Whether `org_id`'s people may create agents from their own image (M17.1).

        Turning it off creates nothing and destroys nothing: agents it already
        has keep running their images, and the next one is refused.
        """
        with self._conn.transaction(guard="orgs"):
            if self.get_org(org_id) is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            self._conn.execute(
                "UPDATE orgs SET custom_images = ? WHERE id = ?", (int(bool(on)), org_id)
            )
        org = self.get_org(org_id)
        assert org is not None
        return org

    def set_box_template(self, box_id: str, template: str | None) -> None:
        """Which template this agent was made from (FLOTTA-249). Said once, when it is made."""
        self._get_box_or_raise(box_id)
        self._conn.execute(
            "UPDATE boxes SET template = ? WHERE id = ?", (validate_template(template), box_id)
        )

    def set_box_screen(self, box_id: str, screen: bool) -> None:
        """Whether this agent has a screen (FLOTTA-208). Only the switch: the
        machine's image and size are provisioning's to change."""
        self._get_box_or_raise(box_id)
        self._conn.execute("UPDATE boxes SET screen = ? WHERE id = ?", (int(screen), box_id))

    def set_clients_control_screen(self, box_id: str, allowed: bool) -> None:
        """Whether this agent's client's people may drive its screen (FLOTTA-209).

        Watching is theirs anyway; this is taking over, which the agency
        decides per agent because whatever they sign in to there, the agent
        keeps. A row means yes, as `client_approvers` does, so an agent nobody
        has decided about is a no.
        """
        self._get_box_or_raise(box_id)
        if not allowed:
            self._conn.execute("DELETE FROM client_screen_control WHERE box_id = ?", (box_id,))
            return
        self._conn.execute(
            "INSERT INTO client_screen_control (box_id, updated_at) VALUES (?, ?) "
            "ON CONFLICT (box_id) DO NOTHING",
            (box_id, _utcnow()),
        )

    def clients_control_screen(self, box_id: str) -> bool:
        row = self._conn.execute(
            "SELECT box_id FROM client_screen_control WHERE box_id = ?", (box_id,)
        ).fetchone()
        return row is not None

    def client_screen_controllers(self, box_ids: list[str]) -> set[str]:
        """Which of these do. One query for the fleet list, not one per row."""
        if not box_ids:
            return set()
        marks = ", ".join("?" for _ in box_ids)
        rows = self._conn.execute(
            f"SELECT box_id FROM client_screen_control WHERE box_id IN ({marks})",
            tuple(box_ids),
        ).fetchall()
        return {str(r["box_id"]) for r in rows}

    def set_box_rules(self, box_id: str, rules: str | None) -> None:
        """An agent's rules as `flotta.rules` keeps them in JSON (FLOTTA-124); `None` clears.

        A record of what was written to the agent's `config.yaml`, which is the
        copy Hermes reads. `provision.set_rules` writes there first.
        """
        self._get_box_or_raise(box_id)
        if rules is None:
            self._conn.execute("DELETE FROM box_rules WHERE box_id = ?", (box_id,))
            return
        self._conn.execute(
            "INSERT INTO box_rules (box_id, rules, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (box_id) DO UPDATE SET rules = EXCLUDED.rules, "
            "updated_at = EXCLUDED.updated_at",
            (box_id, rules, _utcnow()),
        )

    def box_rules(self, box_id: str) -> tuple[str, str] | None:
        """The rules JSON and when it was written, or `None` for none."""
        row = self._conn.execute(
            "SELECT rules, updated_at FROM box_rules WHERE box_id = ?", (box_id,)
        ).fetchone()
        return (str(row["rules"]), str(row["updated_at"])) if row else None

    def rules_for_boxes(self, box_ids: list[str]) -> dict[str, str]:
        """The rules JSON of each of these that has any, in one query."""
        if not box_ids:
            return {}
        marks = ", ".join("?" for _ in box_ids)
        rows = self._conn.execute(
            f"SELECT box_id, rules FROM box_rules WHERE box_id IN ({marks})", tuple(box_ids)
        ).fetchall()
        return {str(r["box_id"]): str(r["rules"]) for r in rows}

    # -- MCP servers (FLOTTA-125) ------------------------------------------------

    def set_mcp_connection(
        self,
        org_id: str,
        server: str,
        *,
        kind: str,
        credential: str,
        by: str | None,
        client: str | None = None,
        server_url: str | None = None,
    ) -> McpConnection:
        """Connect, or connect again: a new credential, and `ok` whatever it was before.

        `client` makes it that client's own, ahead of the org's for its agents.
        `server_url` is the address it is for; it is never used for another.
        """
        now = _utcnow()
        self._conn.execute(
            "INSERT INTO mcp_connections (org_id, client_id, server, kind, credential, status, "
            "detail, connected_by, created_at, updated_at, server_url) "
            "VALUES (?, ?, ?, ?, ?, 'ok', NULL, ?, ?, ?, ?) "
            "ON CONFLICT (org_id, client_id, server) DO UPDATE SET kind = EXCLUDED.kind, "
            "credential = EXCLUDED.credential, status = 'ok', detail = NULL, "
            "connected_by = EXCLUDED.connected_by, updated_at = EXCLUDED.updated_at, "
            "server_url = EXCLUDED.server_url",
            (org_id, client or "", server, kind, credential, by, now, now, server_url),
        )
        found = self.mcp_connection(org_id, server, client=client)
        assert found is not None
        return found

    def mcp_connection(
        self, org_id: str, server: str, *, client: str | None = None
    ) -> McpConnection | None:
        """The org's own connection, or with `client`, that client's: never one for the other."""
        row = self._conn.execute(
            "SELECT * FROM mcp_connections WHERE org_id = ? AND client_id = ? AND server = ?",
            (org_id, client or "", server),
        ).fetchone()
        return McpConnection(**dict(row)) if row else None

    def mcp_connections(self, org_id: str, *, client: str | None = None) -> list[McpConnection]:
        """One level's connections: the org's own, or with `client`, that client's."""
        rows = self._conn.execute(
            "SELECT * FROM mcp_connections WHERE org_id = ? AND client_id = ? ORDER BY server",
            (org_id, client or ""),
        )
        return [McpConnection(**dict(r)) for r in rows]

    def mcp_client_connections(self, org_id: str) -> list[McpConnection]:
        """Every client connection in an org, by client then server."""
        rows = self._conn.execute(
            "SELECT * FROM mcp_connections WHERE org_id = ? AND client_id <> '' "
            "ORDER BY client_id, server",
            (org_id,),
        )
        return [McpConnection(**dict(r)) for r in rows]

    def refresh_mcp_connection(
        self,
        org_id: str,
        server: str,
        *,
        credential: str,
        was: str,
        client: str | None = None,
    ) -> bool:
        """Swap in a refreshed credential, if nobody else changed it since `was`.

        A compare-and-set on `updated_at`, so a refresh racing a reconnect (or
        another gateway's refresh) doesn't put an older token back.
        """
        cursor = self._conn.execute(
            "UPDATE mcp_connections SET credential = ?, updated_at = ? "
            "WHERE org_id = ? AND client_id = ? AND server = ? AND updated_at = ? "
            "AND status = 'ok' RETURNING server",
            (credential, _utcnow(), org_id, client or "", server, was),
        )
        return cursor.fetchone() is not None

    def break_mcp_connection(
        self,
        org_id: str,
        server: str,
        detail: str,
        *,
        client: str | None = None,
        credential: str | None = None,
    ) -> None:
        """Mark a connection broken. `detail` is what a person reads.

        `credential`, when given, replaces the sealed value in the same write.
        The gateway uses that to record `failure` inside an OAuth credential
        that can no longer be refreshed, which is structured and not `detail`.
        """
        now = _utcnow()
        if credential is None:
            self._conn.execute(
                "UPDATE mcp_connections SET status = 'broken', detail = ?, updated_at = ? "
                "WHERE org_id = ? AND client_id = ? AND server = ?",
                (detail[:500], now, org_id, client or "", server),
            )
            return
        self._conn.execute(
            "UPDATE mcp_connections SET status = 'broken', detail = ?, credential = ?, "
            "updated_at = ? WHERE org_id = ? AND client_id = ? AND server = ?",
            (detail[:500], credential, now, org_id, client or "", server),
        )

    def delete_mcp_connection(
        self, org_id: str, server: str, *, client: str | None = None
    ) -> McpConnection | None:
        """Forget a connection, and say what it was, for revoking it."""
        found = self.mcp_connection(org_id, server, client=client)
        if found is not None:
            self._conn.execute(
                "DELETE FROM mcp_connections WHERE org_id = ? AND client_id = ? AND server = ?",
                (org_id, client or "", server),
            )
        return found

    def create_mcp_flow(
        self,
        flow_id: str,
        *,
        org_id: str,
        server: str,
        subject: str,
        sealed: str,
        return_to: str | None,
        client: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO mcp_oauth_flows (id, org_id, client_id, server, subject, sealed, "
            "return_to, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (flow_id, org_id, client, server, subject, sealed, return_to, _utcnow()),
        )

    def mcp_flow(self, flow_id: str) -> McpFlow | None:
        row = self._conn.execute(
            "SELECT * FROM mcp_oauth_flows WHERE id = ?", (flow_id,)
        ).fetchone()
        return McpFlow(**dict(row)) if row else None

    def delete_mcp_flow(self, flow_id: str) -> bool:
        cursor = self._conn.execute(
            "DELETE FROM mcp_oauth_flows WHERE id = ? RETURNING id", (flow_id,)
        )
        return cursor.fetchone() is not None

    def delete_mcp_flows_before(self, moment: datetime) -> int:
        cursor = self._conn.execute(
            "DELETE FROM mcp_oauth_flows WHERE created_at < ? RETURNING id", (_instant(moment),)
        )
        return len(cursor.fetchall())

    def set_box_mcp_grants(
        self, box_id: str, grants: Sequence[tuple[str, str | None, bool]]
    ) -> None:
        """Replace an agent's grants with `(server, tools JSON or None, ask_first)`."""
        self._get_box_or_raise(box_id)
        now = _utcnow()
        with self._conn.transaction(guard="box_mcp_grants"):
            self._conn.execute("DELETE FROM box_mcp_grants WHERE box_id = ?", (box_id,))
            for server, tools, ask_first in grants:
                self._conn.execute(
                    "INSERT INTO box_mcp_grants (box_id, server, tools, ask_first, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (box_id, server, tools, 1 if ask_first else 0, now),
                )

    def boxes_granted_mcp(self, servers: Sequence[str]) -> list[str]:
        """Every box granted any of `servers`: whose config a catalogue change rewrites."""
        if not servers:
            return []
        marks = ", ".join("?" for _ in servers)
        rows = self._conn.execute(
            f"SELECT DISTINCT box_id FROM box_mcp_grants WHERE server IN ({marks}) ORDER BY box_id",
            tuple(servers),
        ).fetchall()
        return [str(r["box_id"]) for r in rows]

    def mark_mcp_config_pending(self, box_id: str) -> None:
        """`box_id`'s MCP config is behind its grants: write it when it next wakes."""
        self._conn.execute(
            "INSERT INTO box_mcp_config_pending (box_id, since) VALUES (?, ?) "
            "ON CONFLICT (box_id) DO NOTHING",
            (box_id, _utcnow()),
        )

    def clear_mcp_config_pending(self, box_id: str) -> None:
        self._conn.execute("DELETE FROM box_mcp_config_pending WHERE box_id = ?", (box_id,))

    def mcp_config_pending(self, box_id: str) -> bool:
        row = self._conn.execute(
            "SELECT box_id FROM box_mcp_config_pending WHERE box_id = ?", (box_id,)
        ).fetchone()
        return row is not None

    def set_mcp_server_secret(self, server: str, sealed: str, *, by: str | None) -> None:
        """An operator's OAuth client secret for `server`, already sealed."""
        self._conn.execute(
            "INSERT INTO mcp_server_secrets (server, client_secret, updated_by, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (server) DO UPDATE SET "
            "client_secret = EXCLUDED.client_secret, updated_by = EXCLUDED.updated_by, "
            "updated_at = EXCLUDED.updated_at",
            (server, sealed, by, _utcnow()),
        )

    def delete_mcp_server_secret(self, server: str) -> bool:
        row = self._conn.execute(
            "DELETE FROM mcp_server_secrets WHERE server = ? RETURNING server", (server,)
        ).fetchone()
        return row is not None

    def mcp_server_secrets(self) -> dict[str, str]:
        """Every server's sealed client secret, by server: read with the catalogue."""
        rows = self._conn.execute("SELECT server, client_secret FROM mcp_server_secrets")
        return {str(r["server"]): str(r["client_secret"]) for r in rows}

    def box_mcp_grants(self, box_id: str) -> list[McpGrant]:
        rows = self._conn.execute(
            "SELECT * FROM box_mcp_grants WHERE box_id = ? ORDER BY server", (box_id,)
        )
        return [McpGrant(**{**dict(r), "ask_first": bool(r["ask_first"])}) for r in rows]

    def box_mcp_grant(self, box_id: str, server: str) -> McpGrant | None:
        """The question the gateway asks on every request."""
        row = self._conn.execute(
            "SELECT * FROM box_mcp_grants WHERE box_id = ? AND server = ?", (box_id, server)
        ).fetchone()
        return McpGrant(**{**dict(row), "ask_first": bool(row["ask_first"])}) if row else None

    def record_mcp_call(
        self, box_id: str, *, server: str, tool: str, status: str, account: str | None = None
    ) -> McpCall:
        """One tool call, by name. Tenancy read off the box's row, as `record_usage` does."""
        box = self._get_box_or_raise(box_id)
        call = McpCall(
            id=f"mc-{uuid.uuid4().hex[:16]}",
            box_id=box.id,
            org_id=box.org,
            client_id=box.client,
            server=server,
            tool=tool[:200],
            status=status,
            at=_utcnow(),
            account=account,
        )
        self._conn.execute(
            "INSERT INTO mcp_calls (id, box_id, org_id, client_id, server, tool, status, at, "
            "account) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                call.id,
                call.box_id,
                call.org_id,
                call.client_id,
                call.server,
                call.tool,
                call.status,
                call.at,
                call.account,
            ),
        )
        return call

    def mcp_calls(self, box_id: str, *, limit: int = 100) -> list[McpCall]:
        rows = self._conn.execute(
            "SELECT * FROM mcp_calls WHERE box_id = ? ORDER BY at DESC, id LIMIT ?",
            (box_id, limit),
        )
        return [McpCall(**dict(r)) for r in rows]

    def chat_conversations(
        self, box_id: str, *, limit: int = 5_000
    ) -> list[tuple[str, str | None, frozenset[str]]]:
        """This box's people's conversations, newest first (FLOTTA-276): each as
        (stored session id, the id it began under if the door heard it, who spoke).

        Read off its `chat` runs: the door records each person's turn with the
        conversation it was in and whose ticket said it. Only the stored id,
        which is the one a conversation is listed and resumed by; a turn whose
        stored id the door did not hear names none. A run's own session never
        has a `chat` run, which is the point: what a schedule, a request or a
        notice opened is not anybody's conversation. The newest `limit` turns
        are read, which on the busiest agent so far is weeks of them.
        """
        rows = self._conn.execute(
            "SELECT input_json FROM tasks WHERE box_id = ? AND trigger_kind = 'chat' "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (box_id, limit),
        )
        order: list[str] = []
        roots: dict[str, str | None] = {}
        spoke: dict[str, set[str]] = {}
        for row in rows:
            try:
                given = json.loads(row["input_json"]) if row["input_json"] else None
            except ValueError:
                continue
            if not isinstance(given, dict):
                continue
            stored = given.get("stored_session_id")
            if not isinstance(stored, str) or not stored:
                continue
            if stored not in spoke:
                order.append(stored)
                spoke[stored] = set()
            root = given.get("conversation_root")
            if roots.get(stored) is None and isinstance(root, str) and root:
                roots[stored] = root
            by = given.get("by")
            if isinstance(by, str) and by:
                spoke[stored].add(by)
        return [(sid, roots.get(sid), frozenset(spoke[sid])) for sid in order]

    def client_conversations(self, box_id: str) -> list[tuple[str, str]]:
        """This box's client conversations as (session id, when), newest first."""
        rows = self._conn.execute(
            "SELECT session_id, created_at FROM client_conversations WHERE box_id = ? "
            "ORDER BY created_at DESC, session_id",
            (box_id,),
        )
        return [(str(r["session_id"]), str(r["created_at"])) for r in rows]

    def may_use_repo(self, box_id: str, repo: str) -> bool:
        """Whether a box has been granted a repository.

        The question the credential path asks. Compares normalised slugs, so
        `https://github.com/o/n.git` and `o/n` are the same grant.
        """
        return normalise_repo(repo) in self.repos_for_box(box_id)

    def may_spend_fleet_token(self, box_id: str, repo: str) -> bool:
        """Whether the operator authorised this grant to use `$FLOTTA_GITHUB_TOKEN`."""
        if not reaches_fleet_github(self._get_box_or_raise(box_id).org):
            return False
        row = self._conn.execute(
            "SELECT source FROM box_repos WHERE box_id = ? AND repo = ?",
            (box_id, normalise_repo(repo)),
        ).fetchone()
        return row is not None and row["source"] == "fleet_token"

    def usable_repos(self, box_id: str) -> list[str]:
        """This box's grants that something can give it a credential for."""
        box = self._get_box_or_raise(box_id)
        return [
            repo
            for repo in self.repos_for_box(box_id)
            if self.github_installation_for(box.org, box.client, repo) is not None
            or self.may_spend_fleet_token(box_id, repo)
        ]

    # -- connected GitHub accounts (FLOTTA-22) --------------------------------

    # -- the meter (FLOTTA-87, M13.1) -----------------------------------------

    def refresh_prices(self, prices: Iterable[Price], *, now: datetime | None = None) -> int:
        """Record the prices that differ from the ones in force. Returns how many.

        One row per change, so an unchanged catalogue writes nothing. A model
        the catalogue no longer lists keeps its last price: it may still be
        running, and no price would leave its calls unpriced.
        """
        moment = now or datetime.now(UTC)
        changed = 0
        with self._conn.transaction(guard="model_prices"):
            for price in prices:
                current = self.price_of(price.model, at=moment)
                if current is not None and replace(current, valid_from="", source="") == replace(
                    price, valid_from="", source=""
                ):
                    continue
                self._conn.execute(
                    "INSERT INTO model_prices (model, valid_from, input_nano_per_m, "
                    "output_nano_per_m, cached_nano_per_m, currency, source) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        price.model,
                        _instant(moment),
                        price.input_nano_per_m,
                        price.output_nano_per_m,
                        price.cached_nano_per_m,
                        price.currency,
                        price.source,
                    ),
                )
                changed += 1
        return changed

    def record_eur_rate(self, rate: EurRate, *, now: datetime | None = None) -> bool:
        """Record a fetched rate if it differs from the latest. Returns whether it did."""
        with self._conn.transaction(guard="eur_rates"):
            current = self.fetched_eur_rate()
            if current is not None and (current.eur_per_usd, current.as_of) == (
                rate.eur_per_usd,
                rate.as_of,
            ):
                return False
            self._conn.execute(
                "INSERT INTO eur_rates (valid_from, eur_per_usd, as_of, source) "
                "VALUES (?, ?, ?, ?)",
                (
                    _instant(now or datetime.now(UTC)),
                    str(rate.eur_per_usd),
                    rate.as_of,
                    rate.source,
                ),
            )
        return True

    def fetched_eur_rate(self) -> EurRate | None:
        """The latest rate fetched, however old: a failed fetch keeps it in force."""
        row = self._conn.execute(
            "SELECT * FROM eur_rates ORDER BY valid_from DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return EurRate(Decimal(row["eur_per_usd"]), row["as_of"], row["source"])

    def price_of(self, model: str, *, at: datetime) -> Price | None:
        """The price of `model` in force at `at`, if it had one yet."""
        row = self._conn.execute(
            "SELECT * FROM model_prices WHERE model = ? AND valid_from <= ? "
            "ORDER BY valid_from DESC LIMIT 1",
            (model, _instant(at)),
        ).fetchone()
        if row is None:
            return None
        return Price(
            model=row["model"],
            input_nano_per_m=row["input_nano_per_m"],
            output_nano_per_m=row["output_nano_per_m"],
            cached_nano_per_m=row["cached_nano_per_m"],
            currency=row["currency"],
            source=row["source"],
            valid_from=row["valid_from"],
        )

    def _embed_turn_for_call(self, box_id: str, named: str | None) -> str | None:
        """`named` if it is one of `box_id`'s embed turns, else `None`."""
        if not named:
            return None
        row = self._conn.execute(
            "SELECT id FROM embed_turns WHERE id = ? AND box_id = ?", (named, box_id)
        ).fetchone()
        return str(row["id"]) if row else None

    def record_usage(
        self,
        box_id: str,
        *,
        model: str,
        upstream: str,
        tokens_in: int,
        tokens_out: int,
        idempotency_key: str,
        eur_per_usd: Decimal | None,
        tokens_cached: int = 0,
        key_scope: str = "fleet",
        latency_ms: int | None = None,
        run_id: str | None = None,
        status: int | None = None,
        estimated: bool = False,
        reported_cost_nano: int | None = None,
        requested_model: str | None = None,
        embed_turn_id: str | None = None,
        now: datetime | None = None,
    ) -> Usage:
        """Write one model call to the ledger, with its cost settled now.

        `reported_cost_nano` is what the upstream's reply said the call cost, in
        US dollars, and it wins. A listed price is what's left when it said
        nothing, because a call may land on a dearer provider than the one
        listed. A reported zero isn't believed, since a free model's listed price
        says zero by itself and one on a paid model would pass a budget for
        nothing (FLOTTA-115).

        The cost comes from the price in force at this moment and is never
        worked out again. Whose call it was comes from the box's row, so no
        caller can say it wrongly, and which run it was part of from
        `_run_for_call`, so `run_id` is only ever one of the box's own. A call
        with no price or no rate is still written, because the money is spent:
        its costs are NULL and `spend` counts it. A call that used no tokens
        cost nothing whatever its model, so a refused call is never unpriced. A
        retry with the same key returns the row already there.

        No transaction, on purpose: a guard is a table lock on Postgres, this
        runs after every model call, and one `INSERT … ON CONFLICT` is atomic.
        """
        for name, count in (
            ("tokens_in", tokens_in),
            ("tokens_out", tokens_out),
            ("tokens_cached", tokens_cached),
        ):
            if count < 0:
                raise ValueError(f"{name} cannot be negative, got {count}")
        if reported_cost_nano is not None and reported_cost_nano < 0:
            raise ValueError(f"reported_cost_nano cannot be negative, got {reported_cost_nano}")
        if key_scope not in KEY_SCOPES:
            raise ValueError(f"key_scope must be one of {sorted(KEY_SCOPES)}, got {key_scope!r}")
        box = self._get_box_or_raise(box_id)
        moment = now or datetime.now(UTC)
        # A visitor's turn on the embed service is the call's own, never an
        # agent's live run (FLOTTA-289): only one of this box's turns counts.
        embed_turn_id = self._embed_turn_for_call(box.id, embed_turn_id)
        if embed_turn_id is not None:
            run_id = None
        else:
            run_id = self._run_for_call(
                box.id, run_id, moment - timedelta(milliseconds=max(0, latency_ms or 0))
            )
        price = self.price_of(model, at=moment)
        currency = None if price is None else price.currency
        upstream_cost: int | None
        cost_eur: int | None
        if reported_cost_nano:
            currency = "USD"
            upstream_cost = reported_cost_nano
            cost_eur = to_eur_nano(reported_cost_nano, currency, eur_per_usd)
        elif tokens_in == 0 and tokens_out == 0:
            upstream_cost, cost_eur = 0, 0
        elif price is None:
            upstream_cost, cost_eur = None, None
        else:
            upstream_cost = cost_nano(
                price, tokens_in=tokens_in, tokens_out=tokens_out, tokens_cached=tokens_cached
            )
            cost_eur = to_eur_nano(upstream_cost, price.currency, eur_per_usd)
        # The rate only if it was the one used: a price in euros used none.
        rate = (
            str(eur_per_usd)
            if upstream_cost and cost_eur is not None and currency == "USD"
            else None
        )
        # A founding trial's model use is metered and capped, and left off the
        # invoice. `billed = 0` is how the invoice's read skips it. The row is
        # never updated later: the trial window at this moment is the answer.
        from flotta.founding import in_trial

        billed = 0 if in_trial(self.get_org(box.org), moment) else 1
        self._conn.execute(
            "INSERT INTO usage (id, org_id, client_id, box_id, kind, model, upstream, key_scope, "
            "tokens_in, tokens_out, tokens_cached, latency_ms, currency, upstream_cost_nano, "
            "eur_per_usd, cost_eur_nano, run_id, at, idempotency_key, status, estimated, "
            "cost_reported, requested_model, billed, embed_turn_id) "
            "VALUES (?, ?, ?, ?, 'model', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?) "
            "ON CONFLICT (box_id, idempotency_key) DO NOTHING",
            (
                f"u-{uuid.uuid4().hex}",
                box.org,
                box.client,
                box.id,
                model,
                upstream,
                key_scope,
                tokens_in,
                tokens_out,
                tokens_cached,
                latency_ms,
                currency,
                upstream_cost,
                rate,
                cost_eur,
                run_id,
                _instant(moment),
                idempotency_key,
                status,
                1 if estimated else 0,
                1 if reported_cost_nano else 0,
                requested_model,
                billed,
                embed_turn_id,
            ),
        )
        row = self._conn.execute(
            "SELECT * FROM usage WHERE box_id = ? AND idempotency_key = ?",
            (box.id, idempotency_key),
        ).fetchone()
        return Usage(
            id=row["id"],
            org=row["org_id"],
            client=row["client_id"],
            box=row["box_id"],
            kind=row["kind"],
            model=row["model"],
            upstream=row["upstream"],
            key_scope=row["key_scope"],
            tokens_in=row["tokens_in"],
            tokens_out=row["tokens_out"],
            tokens_cached=row["tokens_cached"],
            latency_ms=row["latency_ms"],
            currency=row["currency"],
            upstream_cost_nano=row["upstream_cost_nano"],
            eur_per_usd=row["eur_per_usd"],
            cost_eur_nano=row["cost_eur_nano"],
            run_id=row["run_id"],
            at=row["at"],
            idempotency_key=row["idempotency_key"],
            status=row["status"],
            estimated=bool(row["estimated"]),
            cost_reported=bool(row["cost_reported"]),
            requested_model=row["requested_model"],
            embed_turn_id=row["embed_turn_id"],
        )

    def record_machine_usage(
        self,
        box_id: str,
        *,
        label: str,
        seconds: int,
        cost_nano: int | None,
        eur_per_usd: Decimal | None,
        upstream: str | None,
        idempotency_key: str,
        at: datetime,
    ) -> None:
        """Write one slice of machine time or storage. See `flotta.metering`.

        Settled now and never worked out again, like a model call. `cost_nano` `None`
        is a size with no price: kept, and counted by `spend` as unpriced. A key
        already written does nothing, which is what makes a sweep safe to repeat.
        """
        if seconds < 0:
            raise ValueError(f"seconds cannot be negative, got {seconds}")
        box = self._get_box_or_raise(box_id)
        cost_eur = 0 if cost_nano == 0 else None
        if cost_nano:
            cost_eur = to_eur_nano(cost_nano, "USD", eur_per_usd)
        self._conn.execute(
            "INSERT INTO usage (id, org_id, client_id, box_id, kind, model, upstream, seconds, "
            "currency, upstream_cost_nano, eur_per_usd, cost_eur_nano, at, idempotency_key) "
            "VALUES (?, ?, ?, ?, 'machine', ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (box_id, idempotency_key) DO NOTHING",
            (
                f"u-{uuid.uuid4().hex}",
                box.org,
                box.client,
                box.id,
                label,
                upstream,
                seconds,
                None if cost_nano is None else "USD",
                cost_nano,
                str(eur_per_usd) if cost_nano and cost_eur is not None else None,
                cost_eur,
                _instant(at),
                idempotency_key,
            ),
        )

    def machine_mark(self, box_id: str) -> MachineMark | None:
        row = self._conn.execute(
            "SELECT * FROM machine_meter_marks WHERE box_id = ?", (box_id,)
        ).fetchone()
        if row is None:
            return None
        return MachineMark(
            box_id=row["box_id"],
            metered_to=row["metered_to"],
            machine_label=row["machine_label"],
            region=row["region"],
            volume_gb=row["volume_gb"],
        )

    def machine_labels(self, box_ids: list[str]) -> dict[str, tuple[str, str]]:
        """Each box's metered machine label (`machine:shared-1x-2048`) and the
        hour it was read at, one query.

        What the hourly sweep last read off the substrate, so it is the size an
        agent had before anything here recorded one, and the size it has after
        a resize nothing here made (FLOTTA-157).
        """
        if not box_ids:
            return {}
        marks = ", ".join("?" for _ in box_ids)
        rows = self._conn.execute(
            "SELECT box_id, machine_label, metered_to FROM machine_meter_marks "
            f"WHERE box_id IN ({marks})",
            tuple(box_ids),
        ).fetchall()
        return {str(r["box_id"]): (str(r["machine_label"]), str(r["metered_to"])) for r in rows}

    def set_machine_mark(self, mark: MachineMark) -> None:
        self._conn.execute(
            "INSERT INTO machine_meter_marks (box_id, metered_to, machine_label, region, "
            "volume_gb) VALUES (?, ?, ?, ?, ?) ON CONFLICT (box_id) DO UPDATE SET "
            "metered_to = excluded.metered_to, machine_label = excluded.machine_label, "
            "region = excluded.region, volume_gb = excluded.volume_gb",
            (mark.box_id, mark.metered_to, mark.machine_label, mark.region, mark.volume_gb),
        )

    def drop_machine_mark(self, box_id: str) -> None:
        self._conn.execute("DELETE FROM machine_meter_marks WHERE box_id = ?", (box_id,))

    def lifecycle_events(
        self, box_id: str, kinds: Iterable[str], *, since: datetime
    ) -> list[Event]:
        """`kinds` of event on a box since `since`, oldest first, with the last before it.

        That last one is what says whether the machine was up when `since` began.
        """
        names = sorted(kinds)
        marks = ",".join("?" * len(names))
        where = f"entity_kind = 'box' AND entity_id = ? AND type IN ({marks})"
        moment = _instant(since)
        before = self._conn.execute(
            f"SELECT * FROM events WHERE {where} AND ts <= ? ORDER BY ts DESC, id DESC LIMIT 1",
            (box_id, *names, moment),
        ).fetchall()
        after = self._conn.execute(
            f"SELECT * FROM events WHERE {where} AND ts > ? ORDER BY ts, id",
            (box_id, *names, moment),
        ).fetchall()
        return [_event_from_row(r) for r in [*before, *after]]

    def spend(
        self,
        *,
        org: str,
        since: datetime,
        client: str | None = None,
        box: str | None = None,
        key_scope: str | None = None,
        billed_only: bool = False,
        kind: str | None = None,
    ) -> Spend:
        """What an org, or a client or box within it, has spent since `since`.

        One indexed sum, because a budget check runs it before every model call.
        `org` is always required: a client's id is only unique within its org,
        and asking for a box must not reach another org's. `key_scope` counts
        only the calls whose key was that level's (`fleet` is what is billed).
        `billed_only` leaves out a founding trial's model use, which is capped
        and not invoiced. `kind` is `model` for that cap, which is not machine time.
        """
        where = ["org_id = ?"]
        params: list[Any] = [org]
        if key_scope is not None:
            where.append("key_scope = ?")
            params.append(key_scope)
        if billed_only:
            where.append("billed = 1")
        if kind is not None:
            where.append("kind = ?")
            params.append(kind)
        if client is not None:
            where.append("client_id = ?")
            params.append(client)
        if box is not None:
            where.append("box_id = ?")
            params.append(box)
        params.append(_instant(since))
        row = self._conn.execute(
            "SELECT COALESCE(SUM(cost_eur_nano), 0) AS eur_nano, "
            "COUNT(*) - COUNT(cost_eur_nano) AS unpriced "
            f"FROM usage WHERE {' AND '.join(where)} AND at >= ?",
            params,
        ).fetchone()
        # Postgres sums a BIGINT into a NUMERIC, which arrives as a Decimal.
        return Spend(eur_nano=int(row["eur_nano"]), unpriced=int(row["unpriced"]))

    # -- the Architect's own model calls (FLOTTA-250) ---------------------------

    def record_architect_usage(
        self,
        *,
        org: str,
        user_id: str,
        model: str,
        upstream: str,
        tokens_in: int,
        tokens_out: int,
        idempotency_key: str,
        eur_per_usd: Decimal | None,
        tokens_cached: int = 0,
        status: int | None = None,
        estimated: bool = False,
        reported_cost_nano: int | None = None,
        now: datetime | None = None,
        purpose: str = "architect",
    ) -> int | None:
        """One of the Architect's model calls, for `org`, asked for by `user_id`.

        `purpose` is what the fleet paid for: the Architect's own calls, or
        another use on the same key with its own allowance (`topics`,
        FLOTTA-283, which names no person).

        Priced as an agent's call is (`record_usage`): the upstream's own
        figure when it reports one, else the catalogue's price, else nothing,
        which is unknown and never free. Returns its cost in euro nanos, or
        `None` for a call nobody could price.

        Its own table, on purpose: `usage` is what an agency's budgets and
        invoice add up, and this is the fleet's to pay. Written once however
        often it is tried, by `idempotency_key`.
        """
        if self.get_org(org) is None:
            raise UnknownEntityError(f"no org {org!r}")
        moment = now or datetime.now(UTC)
        price = self.price_of(model, at=moment)
        currency = None if price is None else price.currency
        upstream_cost: int | None
        cost_eur: int | None
        if reported_cost_nano:
            currency = "USD"
            upstream_cost = reported_cost_nano
            cost_eur = to_eur_nano(reported_cost_nano, currency, eur_per_usd)
        elif tokens_in == 0 and tokens_out == 0:
            upstream_cost, cost_eur = 0, 0
        elif price is None:
            upstream_cost, cost_eur = None, None
        else:
            upstream_cost = cost_nano(
                price, tokens_in=tokens_in, tokens_out=tokens_out, tokens_cached=tokens_cached
            )
            cost_eur = to_eur_nano(upstream_cost, price.currency, eur_per_usd)
        rate = (
            str(eur_per_usd)
            if upstream_cost and cost_eur is not None and currency == "USD"
            else None
        )
        self._conn.execute(
            "INSERT INTO architect_usage (id, org_id, user_id, model, upstream, tokens_in, "
            "tokens_out, tokens_cached, currency, upstream_cost_nano, eur_per_usd, cost_eur_nano, "
            "status, estimated, cost_reported, at, idempotency_key, purpose) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (idempotency_key) DO NOTHING",
            (
                f"au-{uuid.uuid4().hex}",
                org,
                user_id,
                model,
                upstream,
                tokens_in,
                tokens_out,
                tokens_cached,
                currency,
                upstream_cost,
                rate,
                cost_eur,
                status,
                1 if estimated else 0,
                1 if reported_cost_nano else 0,
                _instant(moment),
                idempotency_key,
                purpose,
            ),
        )
        row = self._conn.execute(
            "SELECT cost_eur_nano FROM architect_usage WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return None if row["cost_eur_nano"] is None else int(row["cost_eur_nano"])

    def architect_spend(self, org: str, *, since: datetime, purpose: str = "architect") -> Spend:
        """What `org`'s Architect has cost since `since`, or another `purpose`
        on the fleet's key: each has its own allowance. `unpriced` counts the
        calls with no euro cost, which the sum is short by."""
        row = self._conn.execute(
            "SELECT COALESCE(SUM(cost_eur_nano), 0) AS eur_nano, "
            "COUNT(*) - COUNT(cost_eur_nano) AS unpriced "
            "FROM architect_usage WHERE org_id = ? AND at >= ? AND purpose = ?",
            (org, _instant(since), purpose),
        ).fetchone()
        return Spend(eur_nano=int(row["eur_nano"]), unpriced=int(row["unpriced"]))

    def architect_spend_by_org(self, *, since: datetime) -> dict[str, tuple[Spend, int]]:
        """Every org whose Architect made a call since `since`: `{org: (spend, calls)}`.
        For the operator, who pays for them."""
        rows = self._conn.execute(
            "SELECT org_id, COALESCE(SUM(cost_eur_nano), 0) AS eur_nano, "
            "COUNT(*) - COUNT(cost_eur_nano) AS unpriced, COUNT(*) AS calls "
            "FROM architect_usage WHERE at >= ? AND purpose = 'architect' "
            "GROUP BY org_id ORDER BY org_id",
            (_instant(since),),
        ).fetchall()
        return {
            r["org_id"]: (
                Spend(eur_nano=int(r["eur_nano"]), unpriced=int(r["unpriced"])),
                int(r["calls"]),
            )
            for r in rows
        }

    # -- an agent's tools (FLOTTA-284, `flotta.agent_tools`) ----------------------

    @staticmethod
    def _tool(row: Any) -> AgentTool:
        try:
            fields = json.loads(row["fields_json"] or "[]")
        except ValueError:
            fields = []
        return AgentTool(
            id=row["id"],
            box_id=row["box_id"],
            name=row["name"],
            description=row["description"],
            icon=row["icon"],
            prompt=row["prompt"],
            fields=fields if isinstance(fields, list) else [],
            topic_id=row["topic_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def add_tool(self, box_id: str, spec: dict[str, Any], *, limit: int) -> AgentTool:
        """Give `box_id` a tool, as `agent_tools.checked` left it. Refused with
        `ToolLimitError` once it has `limit`: counted and added under one lock."""
        box = self._get_box_or_raise(box_id)
        if box.status in BOX_TERMINAL:
            raise UnknownEntityError(f"box {box_id!r} has been destroyed")
        tool_id = f"tl-{uuid.uuid4().hex[:12]}"
        now = _utcnow()
        with self._conn.transaction(guard="box_tools"):
            held = self._conn.execute(
                "SELECT COUNT(*) AS n FROM box_tools WHERE box_id = ?", (box.id,)
            ).fetchone()
            if int(held["n"]) >= limit:
                raise ToolLimitError(f"an agent has at most {limit} tools")
            self._conn.execute(
                "INSERT INTO box_tools (id, box_id, name, description, icon, prompt, fields_json, "
                "topic_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    tool_id,
                    box.id,
                    spec["name"],
                    spec["description"],
                    spec["icon"],
                    spec["prompt"],
                    json.dumps(spec["fields"]),
                    spec.get("topic_id"),
                    now,
                    now,
                ),
            )
        tool = self.get_tool(box.id, tool_id)
        assert tool is not None
        return tool

    def get_tool(self, box_id: str, tool_id: str) -> AgentTool | None:
        """One of `box_id`'s tools: a tool of another agent is none, whatever its id."""
        row = self._conn.execute(
            "SELECT * FROM box_tools WHERE id = ? AND box_id = ?", (tool_id, box_id)
        ).fetchone()
        return self._tool(row) if row else None

    def update_tool(self, box_id: str, tool_id: str, spec: dict[str, Any]) -> AgentTool | None:
        """Replace one of `box_id`'s tools whole. `None` if it has no such tool.
        The topic it was made from stays unless `spec` names one."""
        current = self.get_tool(box_id, tool_id)
        if current is None:
            return None
        self._conn.execute(
            "UPDATE box_tools SET name = ?, description = ?, icon = ?, prompt = ?, "
            "fields_json = ?, topic_id = ?, updated_at = ? WHERE id = ? AND box_id = ?",
            (
                spec["name"],
                spec["description"],
                spec["icon"],
                spec["prompt"],
                json.dumps(spec["fields"]),
                spec.get("topic_id") or current.topic_id,
                _utcnow(),
                tool_id,
                box_id,
            ),
        )
        return self.get_tool(box_id, tool_id)

    def remove_tool(self, box_id: str, tool_id: str) -> bool:
        if self.get_tool(box_id, tool_id) is None:
            return False
        self._conn.execute("DELETE FROM box_tools WHERE id = ? AND box_id = ?", (tool_id, box_id))
        return True

    def tools_of(self, box_ids: Sequence[str]) -> list[AgentTool]:
        """The tools of these agents, each agent's in the order they were made."""
        tools: list[AgentTool] = []
        ids = list(box_ids)
        for i in range(0, len(ids), _IN_CHUNK):
            chunk = ids[i : i + _IN_CHUNK]
            rows = self._conn.execute(
                f"SELECT * FROM box_tools WHERE box_id IN ({','.join('?' * len(chunk))}) "
                "ORDER BY box_id, created_at, id",
                chunk,
            ).fetchall()
            tools.extend(self._tool(r) for r in rows)
        return tools

    # -- embeds (FLOTTA-288, `flotta.embed`) ----------------------------------

    @staticmethod
    def _embed(row: Any) -> Embed:
        try:
            starters = json.loads(row["starters_json"] or "[]")
        except ValueError:
            starters = []
        return Embed(
            box_id=row["box_id"],
            enabled=bool(row["enabled"]),
            enabled_at=row["enabled_at"],
            public_prompt=row["public_prompt"],
            greeting=row["greeting"],
            starters=tuple(s for s in starters if isinstance(s, str)),
            title=row["title"],
            accent=row["accent"],
            position=row["position"],
            badge=bool(row["badge"]),
            model_override=row["model_override"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def embed_for_box(self, box_id: str) -> Embed | None:
        row = self._conn.execute("SELECT * FROM box_embeds WHERE box_id = ?", (box_id,)).fetchone()
        return self._embed(row) if row else None

    def put_embed(self, box_id: str, changes: dict[str, Any], *, default_prompt: str = "") -> Embed:
        """Change an agent's embed, made with `default_prompt` the first time.

        `changes` is `flotta.embed.config.checked_changes`'s. Turning it on is
        counted against the org's `embeds` limit under `box_embeds`' guard, so
        two agents cannot both take the last place, and gives it a key if it
        has none. Turning it off keeps its key, sites and conversations.
        """
        box = self._get_box_or_raise(box_id)
        if box.status in BOX_TERMINAL:
            raise UnknownEntityError(f"box {box_id!r} has been destroyed")
        now = _utcnow()
        with self._conn.transaction(guard="box_embeds"):
            current = self.embed_for_box(box.id)
            if current is None:
                self._conn.execute(
                    "INSERT INTO box_embeds (box_id, enabled, public_prompt, created_at, "
                    "updated_at) VALUES (?, 0, ?, ?, ?)",
                    (box.id, default_prompt, now, now),
                )
                current = self.embed_for_box(box.id)
                assert current is not None
            turning_on = changes.get("enabled") is True and not current.enabled
            if turning_on:
                self._check_room(box.org, "embeds")
            sets: list[str] = []
            args: list[Any] = []
            for name in ("public_prompt", "greeting", "title", "accent", "position"):
                if name in changes:
                    sets.append(f"{name} = ?")
                    args.append(changes[name])
            if "starters" in changes:
                sets.append("starters_json = ?")
                args.append(json.dumps(list(changes["starters"])))
            if "badge" in changes:
                sets.append("badge = ?")
                args.append(1 if changes["badge"] else 0)
            if "enabled" in changes:
                sets.append("enabled = ?")
                args.append(1 if changes["enabled"] else 0)
            if turning_on:
                sets.append("enabled_at = ?")
                args.append(now)
            sets.append("updated_at = ?")
            args.append(now)
            # Every column named here is one of the literals above: never caller text.
            self._conn.execute(
                f"UPDATE box_embeds SET {', '.join(sets)} WHERE box_id = ?", (*args, box.id)
            )
            if turning_on and self._active_embed_key(box.id) is None:
                self._insert_embed_key(box.id, now)
        embed = self.embed_for_box(box.id)
        assert embed is not None
        return embed

    def _active_embed_key(self, box_id: str) -> EmbedKey | None:
        row = self._conn.execute(
            "SELECT * FROM embed_keys WHERE box_id = ? AND revoked_at IS NULL "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (box_id,),
        ).fetchone()
        return _embed_key_from_row(row) if row else None

    def _insert_embed_key(self, box_id: str, now: str) -> None:
        from flotta.embed.config import new_public_key

        self._conn.execute(
            "INSERT INTO embed_keys (id, box_id, public_key, created_at) VALUES (?, ?, ?, ?)",
            (f"ek-{uuid.uuid4().hex[:12]}", box_id, new_public_key(), now),
        )

    def embed_key(self, box_id: str) -> EmbedKey | None:
        """The key an agent's snippet names now, or `None` before it has one."""
        return self._active_embed_key(box_id)

    def rotate_embed_key(self, box_id: str) -> EmbedKey:
        """A new key for an agent's embed; the old one names nothing from now.

        `UnknownEntityError` if the agent has never had an embed: there is no
        snippet to break, and turning it on makes the first key.
        """
        now = _utcnow()
        with self._conn.transaction(guard="box_embeds"):
            if self.embed_for_box(box_id) is None:
                raise UnknownEntityError(f"box {box_id!r} has no embed")
            self._conn.execute(
                "UPDATE embed_keys SET revoked_at = ? WHERE box_id = ? AND revoked_at IS NULL",
                (now, box_id),
            )
            self._insert_embed_key(box_id, now)
        key = self._active_embed_key(box_id)
        assert key is not None
        return key

    def embed_key_by_public(self, public_key: str) -> EmbedKey | None:
        """The key a snippet names, revoked or not, whichever agent it is."""
        row = self._conn.execute(
            "SELECT * FROM embed_keys WHERE public_key = ?", (public_key,)
        ).fetchone()
        return _embed_key_from_row(row) if row else None

    def set_embed_origins(
        self, box_id: str, origins: Sequence[str], *, expected: Sequence[str] | None = None
    ) -> list[str]:
        """Replace the sites an agent's embed may be shown on, as
        `flotta.embed.config.checked_origins` left them.

        With `expected`, the sites the caller read before changing them, only
        if they are still those (FLOTTA-293): two people removing a site each
        at once would otherwise each write back the other's. Else
        `EmbedOriginsChanged`, with the list as it is now."""
        now = _utcnow()
        with self._conn.transaction(guard="embed_origins"):
            if self.embed_for_box(box_id) is None:
                raise UnknownEntityError(f"box {box_id!r} has no embed")
            if expected is not None:
                current = self.embed_origins(box_id)
                if set(current) != set(expected):
                    raise EmbedOriginsChanged(current)
            self._conn.execute("DELETE FROM embed_origins WHERE box_id = ?", (box_id,))
            for origin in origins:
                self._conn.execute(
                    "INSERT INTO embed_origins (box_id, origin, created_at) VALUES (?, ?, ?)",
                    (box_id, origin, now),
                )
        return self.embed_origins(box_id)

    def embed_origins(self, box_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT origin FROM embed_origins WHERE box_id = ? ORDER BY origin",
            (box_id,),
        ).fetchall()
        return [str(r["origin"]) for r in rows]

    def embed_serving(self, box: Box) -> bool:
        """Whether `box`'s embed is within its org's plan (FLOTTA-288).

        Its embed must be on. Then, when the org holds more embeds than its
        limit (a plan changed downwards), the oldest `max_embeds` by when they
        were turned on keep serving and the rest are refused; none is deleted
        or turned off. An org with no limit set serves none, except the
        default org, which serves all.
        """
        org = self.get_org(box.org)
        if org is None:
            return False
        limit = org.max_embeds
        if limit is None:
            return org.id == DEFAULT_ORG
        rows = self._conn.execute(
            "SELECT e.box_id FROM box_embeds e JOIN boxes b ON b.id = e.box_id "
            "WHERE b.org_id = ? AND e.enabled = 1 AND b.status NOT IN ("
            + ", ".join("?" for _ in BOX_TERMINAL)
            + ") ORDER BY e.enabled_at, e.box_id LIMIT ?",
            (org.id, *sorted(BOX_TERMINAL), limit),
        ).fetchall()
        return box.id in {str(r["box_id"]) for r in rows}

    def set_org_embed_caps(self, org_id: str, caps: dict[str, Any]) -> Org:
        """Set the caps named in `caps` (`flotta.embed.config.checked_caps`'s);
        a cap left out is kept, `None` takes the default."""
        with self._conn.transaction(guard="orgs"):
            org = self.get_org(org_id)
            if org is None:
                raise UnknownEntityError(f"no org with id {org_id!r}")
            from flotta.embed.config import stored_caps

            merged = stored_caps(org.embed_caps)
            for kind, value in caps.items():
                if value is None:
                    merged.pop(kind, None)
                else:
                    merged[kind] = value
            self._conn.execute(
                "UPDATE orgs SET embed_caps = ? WHERE id = ?",
                (json.dumps(merged, sort_keys=True) if merged else None, org_id),
            )
        org = self.get_org(org_id)
        assert org is not None
        return org

    def open_embed_conversation(
        self,
        box_id: str,
        *,
        visitor_id: str,
        origin: str,
        conversation_id: str | None = None,
        page_url: str = "",
        address_hash: str = "",
    ) -> EmbedConversation:
        """The visitor's conversation `conversation_id`, or a new one.

        A conversation is resumed only by the visitor who began it, on the site
        it began on, with the same agent: anything else, and an id the
        retention sweep has deleted, starts a new one rather than failing, so a
        stale id in a browser costs the visitor nothing.
        """
        if conversation_id is not None:
            found = self.embed_conversation(box_id, conversation_id)
            if found is not None and found.visitor_id == visitor_id and found.origin == origin:
                return found
        from flotta.embed.config import new_conversation_id

        cid = new_conversation_id()
        now = _utcnow()
        self._conn.execute(
            "INSERT INTO embed_conversations (id, box_id, visitor_id, origin, page_url, "
            "started_at, last_at, turn_count, address_hash) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (cid, box_id, visitor_id, origin, page_url, now, now, address_hash),
        )
        found = self.embed_conversation(box_id, cid)
        assert found is not None
        return found

    def embed_conversation(self, box_id: str, conversation_id: str) -> EmbedConversation | None:
        """One of `box_id`'s conversations: another agent's is none, whatever its id."""
        row = self._conn.execute(
            "SELECT * FROM embed_conversations WHERE id = ? AND box_id = ?",
            (conversation_id, box_id),
        ).fetchone()
        return _embed_conversation_from_row(row) if row else None

    def _embed_conversation_filter(
        self,
        box_id: str,
        *,
        since: datetime | None,
        until: datetime | None,
        status: str | None,
        with_actions: bool,
    ) -> tuple[str, list[Any]]:
        """The `WHERE` of a filtered list of conversations (FLOTTA-297), on
        `embed_conversations c`: last active in `[since, until)`, with a
        `status` as `embed_conversation_summaries` says it, and with at least
        one action run."""
        where = "c.box_id = ?"
        args: list[Any] = [box_id]
        if since is not None:
            where += " AND c.last_at >= ?"
            args.append(_instant(since.astimezone(UTC)))
        if until is not None:
            where += " AND c.last_at < ?"
            args.append(_instant(until.astimezone(UTC)))
        if with_actions:
            where += (
                " AND EXISTS (SELECT 1 FROM embed_action_runs r "
                "WHERE r.box_id = c.box_id AND r.conversation_id = c.id)"
            )
        if status is not None:
            if status not in EMBED_CONVERSATION_STATUSES:
                raise ValueError(f"a status is one of {', '.join(EMBED_CONVERSATION_STATUSES)}")
            flying = (
                "EXISTS (SELECT 1 FROM embed_turns t WHERE t.box_id = c.box_id "
                "AND t.conversation_id = c.id AND t.status IN ('queued', 'running'))"
            )
            if status == "in_progress":
                where += f" AND {flying}"
            else:
                ends = [k for k, v in _STATUS_OF_TURN.items() if v == status]
                marks = ",".join("?" * len(ends))
                where += (
                    f" AND NOT {flying} AND (SELECT t.status FROM embed_turns t "
                    "WHERE t.box_id = c.box_id AND t.conversation_id = c.id "
                    f"ORDER BY t.enqueued_at DESC, t.id DESC LIMIT 1) IN ({marks})"
                )
                args += ends
        return where, args

    def count_embed_conversations(
        self,
        box_id: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        status: str | None = None,
        with_actions: bool = False,
    ) -> int:
        """How many of `box_id`'s conversations a filtered list holds (FLOTTA-297)."""
        where, args = self._embed_conversation_filter(
            box_id, since=since, until=until, status=status, with_actions=with_actions
        )
        return self._count_of(
            f"SELECT COUNT(*) AS n FROM embed_conversations c WHERE {where}", tuple(args)
        )

    def embed_conversations(
        self,
        box_id: str,
        *,
        limit: int = 50,
        before: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        status: str | None = None,
        with_actions: bool = False,
    ) -> list[EmbedConversation]:
        """`box_id`'s conversations, most recently active first. `before` is the
        id of the last one a page showed: the next page starts after it. The
        filters are `count_embed_conversations`'s (FLOTTA-297)."""
        where, args = self._embed_conversation_filter(
            box_id, since=since, until=until, status=status, with_actions=with_actions
        )
        if before is not None:
            anchor = self.embed_conversation(box_id, before)
            if anchor is None:
                return []
            where += " AND (c.last_at < ? OR (c.last_at = ? AND c.id < ?))"
            args += [anchor.last_at, anchor.last_at, anchor.id]
        rows = self._conn.execute(
            f"SELECT c.* FROM embed_conversations c WHERE {where} "
            "ORDER BY c.last_at DESC, c.id DESC LIMIT ?",
            (*args, limit),
        ).fetchall()
        return [_embed_conversation_from_row(r) for r in rows]

    def add_embed_message(
        self,
        conversation: EmbedConversation,
        role: str,
        text: str,
        *,
        citations: Sequence[dict[str, Any]] = (),
        turn_id: str | None = None,
        interrupted: bool = False,
        now: datetime | None = None,
    ) -> EmbedMessage:
        """Record one message of `conversation`. A visitor's counts as a turn.

        No transaction, so no table lock: two statements, each atomic, and the
        message first. Messages are written on every turn by every instance of
        the embed service, and the conversation's `last_at` and `turn_count`
        are a summary a crash between the two would leave one turn behind.
        """
        if role not in EMBED_ROLES:
            raise ValueError(f"role is one of {', '.join(EMBED_ROLES)}")
        at = _instant(now) if now is not None else _utcnow()
        mid = f"em-{uuid.uuid4().hex[:16]}"
        self._conn.execute(
            "INSERT INTO embed_messages (id, box_id, conversation_id, visitor_id, role, "
            "text, citations_json, created_at, turn_id, interrupted) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mid,
                conversation.box_id,
                conversation.id,
                conversation.visitor_id,
                role,
                text,
                json.dumps(list(citations)),
                at,
                turn_id,
                1 if interrupted else 0,
            ),
        )
        self._conn.execute(
            "UPDATE embed_conversations SET last_at = ?, turn_count = turn_count + ? "
            "WHERE id = ? AND box_id = ?",
            (at, 1 if role == "visitor" else 0, conversation.id, conversation.box_id),
        )
        return EmbedMessage(
            mid,
            conversation.box_id,
            conversation.id,
            role,
            text,
            list(citations),
            at,
            turn_id,
            interrupted,
        )

    def embed_messages(self, box_id: str, conversation_id: str) -> list[EmbedMessage]:
        """A conversation's messages, oldest first. Another agent's are none."""
        rows = self._conn.execute(
            "SELECT * FROM embed_messages WHERE box_id = ? AND conversation_id = ? "
            "ORDER BY created_at, id",
            (box_id, conversation_id),
        ).fetchall()
        return [_embed_message_from_row(r) for r in rows]

    def delete_embed_conversation(self, box_id: str, conversation_id: str) -> bool:
        if self.embed_conversation(box_id, conversation_id) is None:
            return False
        # The embed's queue lock, which a turn holds while it writes what was
        # said (`end_embed_turn`): a deleted conversation is never written to
        # again by a turn that was running when it was deleted.
        with self._embed_queue(box_id):
            # Its action runs too: what they sent is what the visitor said.
            for table in ("embed_turns", "embed_messages", "embed_action_runs"):
                self._conn.execute(
                    f"DELETE FROM {table} WHERE box_id = ? AND conversation_id = ?",
                    (box_id, conversation_id),
                )
            self._conn.execute(
                "DELETE FROM embed_conversations WHERE box_id = ? AND id = ?",
                (box_id, conversation_id),
            )
        return True

    def embed_visitor_turns(
        self, box_id: str, since: datetime, *, visitor_id: str | None = None
    ) -> tuple[int, str | None]:
        """How many turns visitors began on `box_id`'s embed since `since`, one
        visitor's if named, and when the oldest of them was."""
        where = "box_id = ? AND role = 'visitor' AND created_at >= ?"
        args: list[Any] = [box_id, _instant(since)]
        if visitor_id is not None:
            where += " AND visitor_id = ?"
            args.append(visitor_id)
        row = self._conn.execute(
            f"SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM embed_messages WHERE {where}",
            tuple(args),
        ).fetchone()
        return int(row["n"]), (str(row["oldest"]) if row["oldest"] else None)

    def embed_rate_hit(
        self, buckets: Sequence[tuple[str, int]], *, window_s: int, now: datetime | None = None
    ) -> int:
        """One hit in each `(bucket, limit)` for this window, or in none of them.

        Seconds until the window ends when a bucket is full, else 0. A fixed
        window counted in the store, under its guard, so every embed-service
        instance shares one count: a second instance is no way round a limit.
        Every bucket is checked before any is counted, as `hit_all` does, so a
        caller over one limit cannot spend another's.
        """
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        epoch = int(moment.timestamp())
        start = epoch - epoch % window_s
        window_start = _instant(datetime.fromtimestamp(start, UTC))
        retry = start + window_s - epoch
        with self._conn.transaction(guard="embed_rate"):
            for bucket, limit in buckets:
                row = self._conn.execute(
                    "SELECT hits FROM embed_rate WHERE bucket = ? AND window_start = ?",
                    (bucket, window_start),
                ).fetchone()
                if (int(row["hits"]) if row else 0) >= limit:
                    return max(retry, 1)
            for bucket, _limit in buckets:
                self._conn.execute(
                    "INSERT INTO embed_rate (bucket, window_start, hits) VALUES (?, ?, 1) "
                    "ON CONFLICT (bucket, window_start) DO UPDATE SET hits = embed_rate.hits + 1",
                    (bucket, window_start),
                )
        return 0

    def sweep_embed_retention(self, *, days: float, now: datetime | None = None) -> dict[str, int]:
        """Delete conversations nobody has spoken in for `days`, with their
        messages, and rate counters older than a day. Returns counts."""
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = _instant(moment - timedelta(days=days))
        old_rates = _instant(moment - timedelta(days=1))
        counts: dict[str, int] = {}
        stale = "SELECT id FROM embed_conversations WHERE last_at < ?"
        with self._conn.transaction(guard="embed_conversations"):
            for table, where, args in (
                # Older than the cutoff by themselves too: a message written to
                # a conversation as it was deleted is swept with the rest.
                (
                    "embed_messages",
                    f"conversation_id IN ({stale}) OR created_at < ?",
                    (cutoff, cutoff),
                ),
                (
                    "embed_turns",
                    f"conversation_id IN ({stale}) OR enqueued_at < ?",
                    (cutoff, cutoff),
                ),
                (
                    "embed_action_runs",
                    f"conversation_id IN ({stale}) OR created_at < ?",
                    (cutoff, cutoff),
                ),
                ("embed_conversations", "last_at < ?", (cutoff,)),
                ("embed_rate", "window_start < ?", (old_rates,)),
            ):
                n = self._conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", args
                ).fetchone()["n"]
                if n:
                    self._conn.execute(f"DELETE FROM {table} WHERE {where}", args)
                    counts[table] = int(n)
        return counts

    # -- embed turns (FLOTTA-289, `flotta.embed.runtime`) -------------------------
    #
    # The queue every embed-service instance shares. A turn is queued, waits
    # until it is the oldest of its embed's and the embed has a free place,
    # runs, and ends. Each move reads and writes under one lock per embed: a
    # Postgres advisory lock on the agent, so two embeds never wait on each
    # other, and SQLite's write lock, which is the whole file's anyway.

    @contextmanager
    def _embed_queue(self, box_id: str) -> Iterator[None]:
        """A transaction holding `box_id`'s queue until it ends."""
        with self._conn.transaction(guard=None if self.is_postgres else "embed_turns"):
            if self.is_postgres:
                self._conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(?))", (f"embed_turns:{box_id}",)
                )
            yield

    @staticmethod
    def _embed_turn(row: Any) -> EmbedTurn:
        return EmbedTurn(
            id=row["id"],
            box_id=row["box_id"],
            conversation_id=row["conversation_id"],
            status=row["status"],
            enqueued_at=row["enqueued_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            error_code=row["error_code"],
            tokens_in=row["tokens_in"],
            tokens_out=row["tokens_out"],
            cost_eur_nano=row["cost_eur_nano"],
        )

    def embed_turn(self, turn_id: str) -> EmbedTurn | None:
        row = self._conn.execute("SELECT * FROM embed_turns WHERE id = ?", (turn_id,)).fetchone()
        return self._embed_turn(row) if row else None

    def embed_turns_of(self, box_id: str, conversation_id: str) -> list[EmbedTurn]:
        """A conversation's turns, oldest first. Another agent's are none."""
        rows = self._conn.execute(
            "SELECT * FROM embed_turns WHERE box_id = ? AND conversation_id = ? "
            "ORDER BY enqueued_at, id",
            (box_id, conversation_id),
        ).fetchall()
        return [self._embed_turn(r) for r in rows]

    def enqueue_embed_turn(
        self,
        conversation: EmbedConversation,
        *,
        stale_after_s: float,
        now: datetime | None = None,
    ) -> EmbedTurn:
        """Queue a turn in `conversation`, or `EmbedTurnInProgress` if one is
        queued or running. One left over from an instance that died, older than
        `stale_after_s`, is ended first (`failed` or `busy`, `timeout`), so a
        crash never holds a conversation shut for longer than that."""
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        at = _instant(moment)
        stale = _instant(moment - timedelta(seconds=stale_after_s))
        turn_id = f"et-{uuid.uuid4().hex[:24]}"
        with self._embed_queue(conversation.box_id):
            rows = self._conn.execute(
                "SELECT id, status, enqueued_at, started_at FROM embed_turns "
                "WHERE box_id = ? AND conversation_id = ? AND status IN ('queued', 'running')",
                (conversation.box_id, conversation.id),
            ).fetchall()
            for row in rows:
                if (row["started_at"] or row["enqueued_at"]) >= stale:
                    raise EmbedTurnInProgress(row["id"])
                self._conn.execute(
                    "UPDATE embed_turns SET status = ?, error_code = 'timeout', finished_at = ? "
                    "WHERE id = ?",
                    ("failed" if row["status"] == "running" else "busy", at, row["id"]),
                )
            self._conn.execute(
                "INSERT INTO embed_turns (id, box_id, conversation_id, status, enqueued_at) "
                "VALUES (?, ?, ?, 'queued', ?)",
                (turn_id, conversation.box_id, conversation.id, at),
            )
        return EmbedTurn(
            turn_id, conversation.box_id, conversation.id, "queued", at, None, None, None
        )

    def embed_turn_in_flight(
        self,
        conversation: EmbedConversation,
        *,
        stale_after_s: float,
        now: datetime | None = None,
    ) -> str | None:
        """The turn of `conversation` still queued or running, if one is and it
        is not one `enqueue_embed_turn` would end as abandoned. A read, for
        refusing a second message before anything is counted against it."""
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        stale = _instant(moment - timedelta(seconds=stale_after_s))
        for row in self._conn.execute(
            "SELECT id, enqueued_at, started_at FROM embed_turns "
            "WHERE box_id = ? AND conversation_id = ? AND status IN ('queued', 'running')",
            (conversation.box_id, conversation.id),
        ).fetchall():
            if (row["started_at"] or row["enqueued_at"]) >= stale:
                return str(row["id"])
        return None

    def try_start_embed_turn(
        self, turn_id: str, *, cap: int, now: datetime | None = None
    ) -> tuple[str, int]:
        """Start `turn_id` if it may run now: `(status, position)`.

        It may when the turns running and the turns of its embed queued before
        it are fewer than `cap`: there is room for it and for each of them.
        Any instance may ask for any turn, since all of it is in the store.
        `position` is how many of the embed's turns are queued
        ahead of it; `status` is `running` when it started, `queued` when it
        waits, and where it ended otherwise (`cancelled`, say), or `gone`.
        """
        row = self._conn.execute(
            "SELECT box_id FROM embed_turns WHERE id = ?", (turn_id,)
        ).fetchone()
        if row is None:
            return "gone", 0
        box_id = row["box_id"]
        at = _instant((now or datetime.now(UTC)).astimezone(UTC))
        with self._embed_queue(box_id):
            mine = self._conn.execute(
                "SELECT status, enqueued_at FROM embed_turns WHERE id = ?", (turn_id,)
            ).fetchone()
            if mine is None:
                return "gone", 0
            if mine["status"] != "queued":
                return mine["status"], 0
            ahead = self._count_of(
                "SELECT COUNT(*) AS n FROM embed_turns WHERE box_id = ? AND status = 'queued' "
                "AND (enqueued_at < ? OR (enqueued_at = ? AND id < ?))",
                (box_id, mine["enqueued_at"], mine["enqueued_at"], turn_id),
            )
            running = self._count_of(
                "SELECT COUNT(*) AS n FROM embed_turns WHERE box_id = ? AND status = 'running'",
                (box_id,),
            )
            # Room for it and for every turn queued before it: those keep
            # their places, and none has to have started first, so a burst
            # starts together rather than one poll after another.
            if running + ahead >= cap:
                return "queued", ahead
            # Again in the update, so the reaper, which does not take this lock,
            # cannot have its `busy` turned back into `running`.
            self._conn.execute(
                "UPDATE embed_turns SET status = 'running', started_at = ? "
                "WHERE id = ? AND status = 'queued'",
                (at, turn_id),
            )
            after = self._conn.execute(
                "SELECT status FROM embed_turns WHERE id = ?", (turn_id,)
            ).fetchone()
        return (str(after["status"]) if after is not None else "gone"), 0

    def _count_of(self, sql: str, params: tuple[Any, ...]) -> int:
        """`SELECT COUNT(*) AS n ...` as an int."""
        row = self._conn.execute(sql, params).fetchone()
        return int(row["n"]) if row is not None else 0

    def finish_embed_turn(
        self,
        turn_id: str,
        status: str,
        *,
        error_code: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """End a turn that is still in flight. False if it had already ended,
        say because the visitor cancelled it or the reaper gave up on it."""
        if status not in EMBED_TURN_ENDS:
            raise ValueError(f"a turn ends as one of {', '.join(EMBED_TURN_ENDS)}")
        at = _instant((now or datetime.now(UTC)).astimezone(UTC))
        row = self._conn.execute(
            "SELECT box_id FROM embed_turns WHERE id = ?", (turn_id,)
        ).fetchone()
        if row is None:
            return False
        with self._embed_queue(row["box_id"]):
            current = self._conn.execute(
                "SELECT status FROM embed_turns WHERE id = ?", (turn_id,)
            ).fetchone()
            if current is None or current["status"] not in EMBED_TURN_IN_FLIGHT:
                return False
            self._conn.execute(
                "UPDATE embed_turns SET status = ?, error_code = ?, finished_at = ? "
                "WHERE id = ? AND status IN ('queued', 'running')",
                (status, error_code, at, turn_id),
            )
            after = self._conn.execute(
                "SELECT status FROM embed_turns WHERE id = ?", (turn_id,)
            ).fetchone()
        return after is not None and after["status"] == status

    def add_embed_turn_message(
        self,
        conversation: EmbedConversation,
        turn_id: str,
        text: str,
        *,
        now: datetime | None = None,
    ) -> EmbedMessage | None:
        """The visitor's message of a turn still running. `None`, and nothing
        written, if the turn is gone or over: its conversation was deleted, or
        it was cancelled or reaped before it got this far."""
        with self._embed_queue(conversation.box_id):
            row = self._conn.execute(
                "SELECT status FROM embed_turns WHERE id = ? AND box_id = ? "
                "AND conversation_id = ?",
                (turn_id, conversation.box_id, conversation.id),
            ).fetchone()
            if row is None or row["status"] != "running":
                return None
            return self.add_embed_message(conversation, "visitor", text, turn_id=turn_id, now=now)

    def end_embed_turn(
        self,
        conversation: EmbedConversation,
        turn_id: str,
        status: str,
        *,
        text: str = "",
        citations: Sequence[dict[str, Any]] = (),
        error_code: str | None = None,
        now: datetime | None = None,
    ) -> tuple[str | None, bool]:
        """End a turn and keep its answer, together: `(message id, ended)`.

        One write per turn, under the embed's queue lock: the answer is stored
        once however many paths try to end the turn (a hang-up as it was being
        recorded tries twice), and **nothing is written when the turn is gone**,
        because its conversation was deleted while it ran. `ended` is False when
        the turn had already ended (cancelled or reaped); its answer is then
        kept marked interrupted, as is any answer of a turn that did not end
        `done`. An empty answer is stored only for a turn that ended `done`.
        """
        if status not in EMBED_TURN_ENDS:
            raise ValueError(f"a turn ends as one of {', '.join(EMBED_TURN_ENDS)}")
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        at = _instant(moment)
        with self._embed_queue(conversation.box_id):
            row = self._conn.execute(
                "SELECT status FROM embed_turns WHERE id = ? AND box_id = ? "
                "AND conversation_id = ?",
                (turn_id, conversation.box_id, conversation.id),
            ).fetchone()
            if row is None:
                return None, False
            ended = False
            if row["status"] in EMBED_TURN_IN_FLIGHT:
                # Again in the update, as the reaper does not take this lock.
                self._conn.execute(
                    "UPDATE embed_turns SET status = ?, error_code = ?, finished_at = ? "
                    "WHERE id = ? AND status IN ('queued', 'running')",
                    (status, error_code, at, turn_id),
                )
                after = self._conn.execute(
                    "SELECT status FROM embed_turns WHERE id = ?", (turn_id,)
                ).fetchone()
                ended = after is not None and after["status"] == status
            existing = self._conn.execute(
                "SELECT id FROM embed_messages WHERE turn_id = ? AND role = 'assistant'",
                (turn_id,),
            ).fetchone()
            if existing is not None:
                return str(existing["id"]), ended
            if not text.strip() and status != "done":
                return None, ended
            saved = self.add_embed_message(
                conversation,
                "assistant",
                text,
                citations=citations,
                turn_id=turn_id,
                interrupted=status != "done" or not ended,
                now=moment,
            )
            return saved.id, ended

    def cancel_embed_turn(
        self,
        box_id: str,
        conversation_id: str,
        turn_id: str,
        *,
        now: datetime | None = None,
    ) -> EmbedTurn | None:
        """Cancel a turn of this conversation, if it is in flight. The instance
        running it sees it at its next check and stops. `None` for a turn that
        is not this conversation's."""
        row = self._conn.execute(
            "SELECT * FROM embed_turns WHERE id = ? AND box_id = ? AND conversation_id = ?",
            (turn_id, box_id, conversation_id),
        ).fetchone()
        if row is None:
            return None
        self.finish_embed_turn(turn_id, "cancelled", now=now)
        return self.embed_turn(turn_id)

    def embed_turn_status(self, turn_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM embed_turns WHERE id = ?", (turn_id,)
        ).fetchone()
        return str(row["status"]) if row else None

    def reap_embed_turns(
        self, *, running_s: float, queued_s: float, now: datetime | None = None
    ) -> dict[str, int]:
        """End turns nobody is serving any more: running longer than
        `running_s` (`failed`, `timeout`), or queued longer than `queued_s`
        (`busy`). An instance that dies mid-turn leaves both behind."""
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        at = _instant(moment)
        counts: dict[str, int] = {}
        with self._conn.transaction(guard="embed_turns"):
            for status, ended, column, after in (
                ("running", "failed", "started_at", running_s),
                ("queued", "busy", "enqueued_at", queued_s),
            ):
                cutoff = _instant(moment - timedelta(seconds=after))
                n = self._count_of(
                    f"SELECT COUNT(*) AS n FROM embed_turns WHERE status = ? AND {column} < ?",
                    (status, cutoff),
                )
                if n:
                    self._conn.execute(
                        "UPDATE embed_turns SET status = ?, error_code = 'timeout', "
                        f"finished_at = ? WHERE status = ? AND {column} < ?",
                        (ended, at, status, cutoff),
                    )
                    counts[ended] = int(n)
        return counts

    def embed_turn_usage(self, turn_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """What each turn's model calls used, from the ledger: `calls`,
        `tokens_in`, `tokens_out`, and `cost_eur_nano` (`None` if a call had no
        price). A turn with no calls yet is not in the answer."""
        out: dict[str, dict[str, Any]] = {}
        ids = list(dict.fromkeys(turn_ids))
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            rows = self._conn.execute(
                "SELECT embed_turn_id, COUNT(*) AS calls, SUM(tokens_in) AS tin, "
                "SUM(tokens_out) AS tout, SUM(cost_eur_nano) AS cost, "
                "COUNT(cost_eur_nano) AS priced FROM usage "
                f"WHERE embed_turn_id IN ({','.join('?' * len(chunk))}) GROUP BY embed_turn_id",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                calls = int(row["calls"])
                out[row["embed_turn_id"]] = {
                    "calls": calls,
                    "tokens_in": int(row["tin"] or 0),
                    "tokens_out": int(row["tout"] or 0),
                    "cost_eur_nano": (
                        int(row["cost"] or 0) if int(row["priced"]) == calls else None
                    ),
                }
        return out

    def embed_day(self, box_id: str, since: datetime) -> dict[str, Any]:
        """What `box_id`'s embed did since `since`, for the agency's Embed tab
        (FLOTTA-293): `turns`, visitors' turns as the daily cap counts them;
        `conversations` in which a visitor wrote; `cost_eur_nano` of its
        turns' model calls (`None` if a call had no price); `cut_short`
        (interrupted or cancelled) and `busy` (turned away, the queue full)
        turns.

        Two clocks, on purpose: `turns` and `conversations` count visitors'
        messages by when they were written, as the daily cap does; the rest
        count turns by when they were queued, since a turn turned away never
        has a message. A turn queued just before midnight is in one day's
        cost and the next day's turns. A queued turn the reaper gave up on
        (`error_code` `timeout`) is not `busy`: no visitor was turned away."""
        at = _instant(since)
        turns, _ = self.embed_visitor_turns(box_id, since)
        row = self._conn.execute(
            "SELECT COUNT(DISTINCT conversation_id) AS n FROM embed_messages "
            "WHERE box_id = ? AND role = 'visitor' AND created_at >= ?",
            (box_id, at),
        ).fetchone()
        ends: dict[str, int] = {}
        for r in self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM embed_turns "
            "WHERE box_id = ? AND enqueued_at >= ? "
            "AND NOT (status = 'busy' AND COALESCE(error_code, '') = 'timeout') GROUP BY status",
            (box_id, at),
        ).fetchall():
            ends[str(r["status"])] = int(r["n"])
        used = self._conn.execute(
            "SELECT COUNT(*) AS calls, SUM(u.cost_eur_nano) AS cost, "
            "COUNT(u.cost_eur_nano) AS priced FROM usage u "
            "JOIN embed_turns t ON t.id = u.embed_turn_id "
            "WHERE t.box_id = ? AND t.enqueued_at >= ?",
            (box_id, at),
        ).fetchone()
        calls = int(used["calls"])
        return {
            "turns": turns,
            "conversations": int(row["n"]),
            "cost_eur_nano": int(used["cost"] or 0) if int(used["priced"]) == calls else None,
            "cut_short": ends.get("interrupted", 0) + ends.get("cancelled", 0),
            "busy": ends.get("busy", 0),
        }

    def embed_conversation_summaries(
        self, box_id: str, conversation_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """For each of `box_id`'s conversations named, what a list of them
        shows (FLOTTA-293): its visitor's `first_question` and `last_question`,
        a `status` from its turns, and `cost_eur_nano` (`None` if a call had
        no price). Another agent's conversation is not in the answer.

        The status is `in_progress` while a turn is queued or running, else
        how the latest turn ended (`answered`, `failed`, `cut_short`,
        `busy`); `None` before any turn. Any number of ids, read 500 at a time.
        """
        ids = list(dict.fromkeys(conversation_ids))
        out: dict[str, dict[str, Any]] = {}
        for at in range(0, len(ids), 500):
            out.update(self._embed_conversation_summaries(box_id, ids[at : at + 500]))
        return out

    def _embed_conversation_summaries(
        self, box_id: str, ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {
            cid: {
                "first_question": None,
                "last_question": None,
                "status": None,
                "cost_eur_nano": 0,
                "actions": {"succeeded": 0, "failed": 0, "running": 0},
            }
            for cid in ids
        }
        if not ids:
            return out
        marks = ",".join("?" * len(ids))
        asked: dict[str, list[tuple[str, str, str]]] = {}
        for r in self._conn.execute(
            "SELECT m.conversation_id, m.text, m.created_at, m.id FROM embed_messages m "
            "JOIN (SELECT conversation_id, MIN(created_at) AS a, MAX(created_at) AS b "
            "FROM embed_messages WHERE box_id = ? AND role = 'visitor' "
            f"AND conversation_id IN ({marks}) GROUP BY conversation_id) e "
            "ON m.conversation_id = e.conversation_id "
            "AND (m.created_at = e.a OR m.created_at = e.b) "
            "WHERE m.box_id = ? AND m.role = 'visitor'",
            (box_id, *ids, box_id),
        ).fetchall():
            asked.setdefault(str(r["conversation_id"]), []).append(
                (str(r["created_at"]), str(r["id"]), str(r["text"]))
            )
        for cid, found in asked.items():
            found.sort()
            out[cid]["first_question"] = found[0][2][:QUESTION_SAID_MAX]
            if len(found) > 1:
                out[cid]["last_question"] = found[-1][2][:QUESTION_SAID_MAX]
        statuses: dict[str, list[str]] = {}
        for r in self._conn.execute(
            "SELECT conversation_id, status FROM embed_turns "
            f"WHERE box_id = ? AND conversation_id IN ({marks}) ORDER BY enqueued_at, id",
            (box_id, *ids),
        ).fetchall():
            statuses.setdefault(str(r["conversation_id"]), []).append(str(r["status"]))
        for cid, seen in statuses.items():
            out[cid]["status"] = _conversation_status(seen)
        for r in self._conn.execute(
            "SELECT t.conversation_id, COUNT(*) AS calls, SUM(u.cost_eur_nano) AS cost, "
            "COUNT(u.cost_eur_nano) AS priced FROM usage u "
            "JOIN embed_turns t ON t.id = u.embed_turn_id "
            f"WHERE t.box_id = ? AND t.conversation_id IN ({marks}) GROUP BY t.conversation_id",
            (box_id, *ids),
        ).fetchall():
            calls = int(r["calls"])
            out[str(r["conversation_id"])]["cost_eur_nano"] = (
                int(r["cost"] or 0) if int(r["priced"]) == calls else None
            )
        # Its action runs, by how they went (FLOTTA-297). A refusal at a cap
        # sent nothing and is `failed`, as the audit log says.
        for r in self._conn.execute(
            "SELECT conversation_id, status, COUNT(*) AS n FROM embed_action_runs "
            f"WHERE box_id = ? AND conversation_id IN ({marks}) GROUP BY conversation_id, status",
            (box_id, *ids),
        ).fetchall():
            kind = str(r["status"])
            key = kind if kind in ("succeeded", "failed") else "running"
            out[str(r["conversation_id"])]["actions"][key] += int(r["n"])
        return out

    def settle_embed_turns(
        self,
        *,
        after_s: float,
        final_after_s: float | None = None,
        now: datetime | None = None,
    ) -> int:
        """Write their calls' totals on turns that ended more than `after_s`
        ago, by when the rows the gateway owed them are normally written; and,
        with `final_after_s`, once more that long after they ended, for a row
        the gateway's ledger was still retrying. `settled` counts the passes
        (0, 1, 2). The conversation view reads the ledger itself, so these are
        a summary, never the only record."""
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = _instant(moment - timedelta(seconds=after_s))
        rows = list(
            self._conn.execute(
                "SELECT id, settled FROM embed_turns WHERE settled = 0 "
                "AND finished_at IS NOT NULL AND finished_at < ? ORDER BY finished_at LIMIT 500",
                (cutoff,),
            ).fetchall()
        )
        if final_after_s is not None:
            final = _instant(moment - timedelta(seconds=final_after_s))
            rows += self._conn.execute(
                "SELECT id, settled FROM embed_turns WHERE settled = 1 "
                "AND finished_at IS NOT NULL AND finished_at < ? ORDER BY finished_at LIMIT 500",
                (final,),
            ).fetchall()
        if not rows:
            return 0
        used = self.embed_turn_usage([r["id"] for r in rows])
        for row in rows:
            found = used.get(row["id"], {"tokens_in": 0, "tokens_out": 0, "cost_eur_nano": 0})
            self._conn.execute(
                "UPDATE embed_turns SET tokens_in = ?, tokens_out = ?, cost_eur_nano = ?, "
                "settled = ? WHERE id = ?",
                (
                    found["tokens_in"],
                    found["tokens_out"],
                    found["cost_eur_nano"],
                    int(row["settled"]) + 1,
                    row["id"],
                ),
            )
        return len(rows)

    # -- an embed's skills -----------------------------------------------------------

    @staticmethod
    def _embed_skill(row: Any) -> EmbedSkill:
        return EmbedSkill(
            box_id=row["box_id"],
            name=row["name"],
            description=row["description"],
            instructions=row["instructions"],
            source=row["source"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def embed_skills(self, box_id: str) -> list[EmbedSkill]:
        rows = self._conn.execute(
            "SELECT * FROM embed_skills WHERE box_id = ? ORDER BY name", (box_id,)
        ).fetchall()
        return [self._embed_skill(r) for r in rows]

    def put_embed_skill(
        self,
        box_id: str,
        name: str,
        *,
        description: str,
        instructions: str,
        source: str,
        limit: int,
        now: datetime | None = None,
    ) -> EmbedSkill:
        """Write one skill, replacing one of the same name. Refuses
        (`ToolLimitError`) a new one past `limit`."""
        if source not in EMBED_SKILL_SOURCES:
            raise ValueError(f"source is one of {', '.join(EMBED_SKILL_SOURCES)}")
        at = _instant(now) if now is not None else _utcnow()
        with self._conn.transaction(guard="embed_skills"):
            existing = self._conn.execute(
                "SELECT created_at FROM embed_skills WHERE box_id = ? AND name = ?",
                (box_id, name),
            ).fetchone()
            if existing is None:
                count = self._count_of(
                    "SELECT COUNT(*) AS n FROM embed_skills WHERE box_id = ?", (box_id,)
                )
                if count >= limit:
                    raise ToolLimitError(f"an embed keeps at most {limit} skills")
                self._conn.execute(
                    "INSERT INTO embed_skills (box_id, name, description, instructions, source, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (box_id, name, description, instructions, source, at, at),
                )
                created = at
            else:
                self._conn.execute(
                    "UPDATE embed_skills SET description = ?, instructions = ?, source = ?, "
                    "updated_at = ? WHERE box_id = ? AND name = ?",
                    (description, instructions, source, at, box_id, name),
                )
                created = existing["created_at"]
        return EmbedSkill(box_id, name, description, instructions, source, created, at)

    def remove_embed_skill(self, box_id: str, name: str) -> bool:
        with self._conn.transaction(guard="embed_skills"):
            found = self._conn.execute(
                "SELECT 1 FROM embed_skills WHERE box_id = ? AND name = ?", (box_id, name)
            ).fetchone()
            if found is None:
                return False
            self._conn.execute(
                "DELETE FROM embed_skills WHERE box_id = ? AND name = ?", (box_id, name)
            )
        return True

    # -- an embed's actions (FLOTTA-296, `flotta.embed.actions`) ---------------

    @staticmethod
    def _embed_action(row: Any) -> EmbedAction:
        try:
            schema = json.loads(row["schema"])
        except ValueError:
            schema = {}
        return EmbedAction(
            id=row["id"],
            box_id=row["box_id"],
            name=row["name"],
            title=row["title"],
            description=row["description"],
            schema=schema if isinstance(schema, dict) else {},
            target_kind=row["target_kind"],
            url=row["url"],
            secret=row["secret"],
            server=row["server"],
            tool=row["tool"],
            enabled=bool(row["enabled"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def embed_actions(self, box_id: str, *, enabled_only: bool = False) -> list[EmbedAction]:
        sql = "SELECT * FROM embed_actions WHERE box_id = ?"
        if enabled_only:
            sql += " AND enabled = 1"
        rows = self._conn.execute(sql + " ORDER BY name", (box_id,)).fetchall()
        return [self._embed_action(r) for r in rows]

    def embed_action(self, box_id: str, name: str) -> EmbedAction | None:
        row = self._conn.execute(
            "SELECT * FROM embed_actions WHERE box_id = ? AND name = ?", (box_id, name)
        ).fetchone()
        return self._embed_action(row) if row is not None else None

    def create_embed_action(
        self,
        box_id: str,
        *,
        name: str,
        title: str,
        description: str,
        schema: dict[str, Any],
        target_kind: str,
        url: str | None = None,
        secret: str | None = None,
        server: str | None = None,
        tool: str | None = None,
        enabled: bool = True,
        limit: int,
        action_id: str | None = None,
        now: datetime | None = None,
    ) -> EmbedAction:
        """A new action. `EmbedActionExists` for a name the embed has, and
        `ToolLimitError` past `limit`, the org's `actions` cap.

        `action_id` is for a caller that seals the webhook's `secret` under the
        id first (`new_embed_action_id`), so the action is never stored, and
        never offered to a visitor's turn, without one."""
        if target_kind not in EMBED_ACTION_TARGETS:
            raise ValueError(f"target_kind is one of {', '.join(EMBED_ACTION_TARGETS)}")
        at = _instant(now) if now is not None else _utcnow()
        action_id = action_id or new_embed_action_id()
        with self._conn.transaction(guard="embed_actions"):
            if self._conn.execute(
                "SELECT 1 FROM embed_actions WHERE box_id = ? AND name = ?", (box_id, name)
            ).fetchone():
                raise EmbedActionExists(f"this embed already has an action called {name!r}")
            count = self._count_of(
                "SELECT COUNT(*) AS n FROM embed_actions WHERE box_id = ?", (box_id,)
            )
            if count >= limit:
                raise ToolLimitError(f"this plan allows {limit} actions on an embed")
            self._conn.execute(
                "INSERT INTO embed_actions (id, box_id, name, title, description, schema, "
                "target_kind, url, secret, server, tool, enabled, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    action_id,
                    box_id,
                    name,
                    title,
                    description,
                    json.dumps(schema, sort_keys=True),
                    target_kind,
                    url,
                    secret,
                    server,
                    tool,
                    int(enabled),
                    at,
                    at,
                ),
            )
        found = self.embed_action(box_id, name)
        assert found is not None
        return found

    def update_embed_action(
        self, box_id: str, name: str, changes: Mapping[str, Any], *, now: datetime | None = None
    ) -> EmbedAction | None:
        """Change an action's `title`, `description`, `schema`, `url`, `server`,
        `tool` or `enabled`. Its name, kind and secret stay (the secret has
        its own route). `None` for an action the embed doesn't have."""
        allowed = {"title", "description", "schema", "url", "server", "tool", "enabled"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(f"an action has no field {sorted(unknown)[0]!r} to change")
        at = _instant(now) if now is not None else _utcnow()
        sets: list[str] = []
        args: list[Any] = []
        for key, value in changes.items():
            sets.append(f"{key} = ?")
            if key == "schema":
                value = json.dumps(value, sort_keys=True)
            elif key == "enabled":
                value = int(bool(value))
            args.append(value)
        with self._conn.transaction(guard="embed_actions"):
            if self.embed_action(box_id, name) is None:
                return None
            self._conn.execute(
                f"UPDATE embed_actions SET {', '.join([*sets, 'updated_at = ?'])} "
                "WHERE box_id = ? AND name = ?",
                (*args, at, box_id, name),
            )
        return self.embed_action(box_id, name)

    def set_embed_action_secret(
        self, box_id: str, name: str, sealed: str, *, now: datetime | None = None
    ) -> bool:
        """A webhook action's new secret, sealed. The old one is gone at once."""
        at = _instant(now) if now is not None else _utcnow()
        with self._conn.transaction(guard="embed_actions"):
            found = self.embed_action(box_id, name)
            if found is None or found.target_kind != "webhook":
                return False
            self._conn.execute(
                "UPDATE embed_actions SET secret = ?, updated_at = ? WHERE box_id = ? AND name = ?",
                (sealed, at, box_id, name),
            )
        return True

    def delete_embed_action(self, box_id: str, name: str) -> bool:
        """Remove an action. Its runs stay, as the record of what it did."""
        with self._conn.transaction(guard="embed_actions"):
            if self.embed_action(box_id, name) is None:
                return False
            self._conn.execute(
                "DELETE FROM embed_actions WHERE box_id = ? AND name = ?", (box_id, name)
            )
        return True

    @staticmethod
    def _embed_action_run(row: Any) -> EmbedActionRun:
        try:
            request = json.loads(row["request"])
        except ValueError:
            request = {}
        return EmbedActionRun(
            id=row["id"],
            action_id=row["action_id"],
            action_name=row["action_name"],
            box_id=row["box_id"],
            conversation_id=row["conversation_id"],
            turn_id=row["turn_id"],
            test=bool(row["test"]),
            idempotency_key=row["idempotency_key"],
            status=row["status"],
            request=request if isinstance(request, dict) else {},
            result=row["result"],
            error=row["error"],
            attempts=int(row["attempts"]),
            created_at=row["created_at"],
            finished_at=row["finished_at"],
        )

    def embed_action_run(self, run_id: str) -> EmbedActionRun | None:
        row = self._conn.execute(
            "SELECT * FROM embed_action_runs WHERE id = ?", (run_id,)
        ).fetchone()
        return self._embed_action_run(row) if row is not None else None

    def embed_action_runs(
        self,
        box_id: str,
        *,
        conversation_id: str | None = None,
        action_id: str | None = None,
        limit: int = 100,
    ) -> list[EmbedActionRun]:
        """Newest first: an embed's, one conversation's, or one action's."""
        sql = "SELECT * FROM embed_action_runs WHERE box_id = ?"
        args: list[Any] = [box_id]
        if conversation_id is not None:
            sql += " AND conversation_id = ?"
            args.append(conversation_id)
        if action_id is not None:
            sql += " AND action_id = ?"
            args.append(action_id)
        rows = self._conn.execute(
            sql + " ORDER BY created_at DESC, id DESC LIMIT ?", (*args, limit)
        ).fetchall()
        return [self._embed_action_run(r) for r in rows]

    def embed_action_activity(
        self, box_id: str, *, now: datetime | None = None
    ) -> tuple[int, dict[str, dict[str, Any]]]:
        """What the Actions list says of an embed (FLOTTA-297): its visitors'
        action calls in the last 24 hours as the day cap counts them, and for
        each action by id, its own such `calls_24h` and its `last_run` (a test
        or not, `None` before any)."""
        since = _instant((now or datetime.now(UTC)).astimezone(UTC) - timedelta(days=1))
        each: dict[str, dict[str, Any]] = {}
        total = 0
        for r in self._conn.execute(
            "SELECT action_id, COUNT(*) AS n FROM embed_action_runs WHERE box_id = ? "
            f"AND test = 0 AND created_at > ? AND {_WENT_OUT} GROUP BY action_id",
            (box_id, since),
        ).fetchall():
            each.setdefault(str(r["action_id"]), {"calls_24h": 0, "last_run": None})
            each[str(r["action_id"])]["calls_24h"] = int(r["n"])
            total += int(r["n"])
        for r in self._conn.execute(
            "SELECT r.* FROM embed_action_runs r JOIN (SELECT action_id, MAX(created_at) AS at "
            "FROM embed_action_runs WHERE box_id = ? GROUP BY action_id) m "
            "ON r.action_id = m.action_id AND r.created_at = m.at WHERE r.box_id = ? "
            "ORDER BY r.created_at, r.id",
            (box_id, box_id),
        ).fetchall():
            run = self._embed_action_run(r)
            each.setdefault(run.action_id, {"calls_24h": 0, "last_run": None})
            each[run.action_id]["last_run"] = run
        return total, each

    def begin_embed_action_run(
        self,
        action: EmbedAction,
        *,
        idempotency_key: str,
        request: Mapping[str, Any],
        conversation_id: str | None = None,
        turn_id: str | None = None,
        test: bool = False,
        per_conversation: int | None = None,
        per_day: int | None = None,
        now: datetime | None = None,
    ) -> tuple[EmbedActionRun, str]:
        """Start a run of `action`: `(run, outcome)`.

        `outcome` is `new` (a `running` row: go and deliver it), `duplicate`
        (a run with this key went out or is going out: that run, and nothing
        is sent again) or `capped` (a `failed` row saying which cap; nothing
        is sent). The caps count this embed's visitor runs, under its queue
        lock (`_embed_queue`), so two instances cannot both take the last
        place. A test counts against neither.
        """
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        at = _instant(moment)
        run_id = f"ear-{uuid.uuid4().hex[:24]}"
        stored = json.dumps(dict(request), sort_keys=True)
        with self._embed_queue(action.box_id):
            existing = self._conn.execute(
                "SELECT * FROM embed_action_runs WHERE box_id = ? AND idempotency_key = ? "
                "AND status IN ('queued', 'running', 'succeeded')",
                (action.box_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                return self._embed_action_run(existing), "duplicate"
            capped: str | None = None
            if not test:
                if per_conversation is not None and conversation_id is not None:
                    n = self._count_of(
                        "SELECT COUNT(*) AS n FROM embed_action_runs WHERE box_id = ? "
                        f"AND conversation_id = ? AND test = 0 AND {_WENT_OUT}",
                        (action.box_id, conversation_id),
                    )
                    if n >= per_conversation:
                        capped = f"capped: at most {per_conversation} action calls a conversation"
                if capped is None and per_day is not None:
                    since = _instant(moment - timedelta(days=1))
                    n = self._count_of(
                        "SELECT COUNT(*) AS n FROM embed_action_runs WHERE box_id = ? "
                        f"AND test = 0 AND created_at > ? AND {_WENT_OUT}",
                        (action.box_id, since),
                    )
                    if n >= per_day:
                        capped = f"capped: at most {per_day} action calls a day on this embed"
            self._conn.execute(
                "INSERT INTO embed_action_runs (id, action_id, action_name, box_id, "
                "conversation_id, turn_id, test, idempotency_key, status, request, error, "
                "attempts, created_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    run_id,
                    action.id,
                    action.name,
                    action.box_id,
                    conversation_id,
                    turn_id,
                    int(test),
                    idempotency_key,
                    "failed" if capped else "running",
                    stored,
                    capped,
                    at,
                    at if capped else None,
                ),
            )
        run = self.embed_action_run(run_id)
        assert run is not None
        return run, "capped" if capped else "new"

    def finish_embed_action_run(
        self,
        run_id: str,
        status: str,
        *,
        attempts: int,
        result: str | None = None,
        error: str | None = None,
        now: datetime | None = None,
    ) -> None:
        """How a running run ended: `succeeded` or `failed`, with what came back."""
        if status not in ("succeeded", "failed"):
            raise ValueError("a run ends succeeded or failed")
        at = _instant(now) if now is not None else _utcnow()
        self._conn.execute(
            "UPDATE embed_action_runs SET status = ?, attempts = ?, result = ?, error = ?, "
            "finished_at = ? WHERE id = ? AND status = 'running'",
            (
                status,
                attempts,
                (result or "")[:2000] or None,
                (error or "")[:500] or None,
                at,
                run_id,
            ),
        )

    def reap_embed_action_runs(self, *, after_s: float, now: datetime | None = None) -> int:
        """End runs still `running` after `after_s`: their instance died, or
        a store error kept it from writing the end. They are `failed`, so the
        same handoff may be called again, with the same idempotency key, which
        is how the agency's endpoint can tell if the first one reached it."""
        moment = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = _instant(moment - timedelta(seconds=after_s))
        # One conditional UPDATE and no transaction, as `finish_embed_action_run`
        # does: it only ends a run still `running`, so whichever comes second
        # changes nothing, and no lock is needed.
        stuck = [
            row["id"]
            for row in self._conn.execute(
                "SELECT id FROM embed_action_runs WHERE status = 'running' AND created_at < ?",
                (cutoff,),
            ).fetchall()
        ]
        if stuck:
            self._conn.execute(
                "UPDATE embed_action_runs SET status = 'failed', finished_at = ?, "
                "error = ? WHERE status = 'running' AND created_at < ?",
                (_instant(moment), INTERRUPTED_ACTION, cutoff),
            )
        return len(stuck)

    def _forget_embed(self, box_id: str) -> None:
        """Every row of an agent's embed. The caller holds the transaction."""
        for table in (
            "embed_messages",
            "embed_turns",
            "embed_skills",
            "embed_action_runs",
            "embed_actions",
            "embed_conversations",
            "embed_origins",
            "embed_keys",
            "box_embeds",
        ):
            self._conn.execute(f"DELETE FROM {table} WHERE box_id = ?", (box_id,))

    # -- the knowledge base (FLOTTA-290, `flotta.knowledge`) ---------------------
    #
    # An agent's sources, the text read from each (`kb_docs`) and its passages
    # (`kb_chunks`). Every read and write names the agent, so a search can
    # only ever see the knowledge of the agent it was asked for. On SQLite a
    # passage's text is also in `kb_fts` (by `fts_rowid`), which every write
    # here keeps in step; on Postgres the `tsv` column does that by itself.

    _KB_SOURCE_COLUMNS = (
        "id, box_id, kind, name, url, status, error, options_json, pages, chunks, bytes, "
        "job, claimed_at, next_try_at, last_indexed_at, created_at"
    )

    def kb_vectors_in_sql(self) -> bool:
        """Whether this store compares embeddings itself: Postgres with
        pgvector, where `kb_chunks.embedding_vec` exists. Else Flotta does."""
        cached = getattr(self, "_kb_vector", None)
        if cached is None:
            cached = bool(
                self.is_postgres
                and self._conn.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = 'kb_chunks' "
                    "AND column_name = 'embedding_vec' AND to_regtype('vector') IS NOT NULL"
                ).fetchone()
            )
            self._kb_vector = cached
        return cached

    def kb_sources(self, box_id: str) -> list[KbSource]:
        rows = self._conn.execute(
            f"SELECT {self._KB_SOURCE_COLUMNS} FROM kb_sources WHERE box_id = ? "
            "ORDER BY created_at, id",
            (box_id,),
        ).fetchall()
        return [_kb_source_from_row(r) for r in rows]

    def kb_source(self, box_id: str, source_id: str) -> KbSource | None:
        row = self._conn.execute(
            f"SELECT {self._KB_SOURCE_COLUMNS} FROM kb_sources WHERE box_id = ? AND id = ?",
            (box_id, source_id),
        ).fetchone()
        return _kb_source_from_row(row) if row else None

    def _kb_source_by_id(self, source_id: str) -> KbSource | None:
        row = self._conn.execute(
            f"SELECT {self._KB_SOURCE_COLUMNS} FROM kb_sources WHERE id = ?", (source_id,)
        ).fetchone()
        return _kb_source_from_row(row) if row else None

    def kb_usage(self, box_id: str) -> dict[str, int]:
        """An agent's knowledge, counted: sources, pages, passages and bytes."""
        sources = self._conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(bytes), 0) AS b FROM kb_sources WHERE box_id = ?",
            (box_id,),
        ).fetchone()
        pages = self._conn.execute(
            "SELECT COUNT(*) AS n FROM kb_docs WHERE box_id = ? AND status = 'indexed'",
            (box_id,),
        ).fetchone()
        chunks = self._conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(embedded), 0) AS e FROM kb_chunks WHERE box_id = ?",
            (box_id,),
        ).fetchone()
        return {
            "sources": int(sources["n"]),
            "pages": int(pages["n"]),
            "chunks": int(chunks["n"]),
            "embedded": int(chunks["e"]),
            "bytes": int(sources["b"]),
        }

    def _kb_room_for_source(self, box_id: str, max_sources: int) -> None:
        held = self._conn.execute(
            "SELECT COUNT(*) AS n FROM kb_sources WHERE box_id = ?", (box_id,)
        ).fetchone()["n"]
        if held >= max_sources:
            box = self.get_box(box_id)
            raise LimitReachedError(box.org if box else "", "kb_sources", max_sources, held)

    def add_kb_url_source(
        self,
        box_id: str,
        *,
        url: str,
        options: Mapping[str, Any],
        max_sources: int,
        now: datetime | None = None,
    ) -> KbSource:
        """A site for the loop to crawl, `queued`. One source per site: the
        same address again is `KbSourceExists`, since reindexing it is what
        reads it again. Past `max_sources` it is `LimitReachedError`."""
        moment = _instant(now or datetime.now(UTC))
        source_id = f"ks-{uuid.uuid4().hex[:24]}"
        with self._conn.transaction(guard="kb_sources"):
            if self.get_box(box_id) is None:
                raise UnknownEntityError(f"no box {box_id!r}")
            taken = self._conn.execute(
                "SELECT id FROM kb_sources WHERE box_id = ? AND kind = 'url' AND url = ?",
                (box_id, url),
            ).fetchone()
            if taken:
                raise KbSourceExists(f"this agent already has {url} as source {taken['id']}")
            self._kb_room_for_source(box_id, max_sources)
            self._conn.execute(
                "INSERT INTO kb_sources (id, box_id, kind, name, url, status, options_json, "
                "job, created_at) VALUES (?, ?, 'url', ?, ?, 'queued', ?, 'crawl', ?)",
                (source_id, box_id, url, url, json.dumps(dict(options), sort_keys=True), moment),
            )
        found = self._kb_source_by_id(source_id)
        assert found is not None
        return found

    def add_kb_file_source(
        self,
        box_id: str,
        *,
        name: str,
        size: int,
        docs: Sequence[tuple[str, int | None, str, Sequence[KbPassage]]],
        max_sources: int,
        max_chunks: int,
        now: datetime | None = None,
    ) -> KbSource:
        """An uploaded file, read already: `docs` is `(title, page, text,
        passages)` for each document in it. Kept whole or not at all: a file
        that would pass `max_chunks` is `LimitReachedError`, with nothing kept.
        Its passages wait for embedding (`job` 'embed')."""
        moment = _instant(now or datetime.now(UTC))
        source_id = f"ks-{uuid.uuid4().hex[:24]}"
        adding = sum(len(d[3]) for d in docs)
        with self._conn.transaction(guard=("kb_sources", "kb_chunks")):
            box = self.get_box(box_id)
            if box is None:
                raise UnknownEntityError(f"no box {box_id!r}")
            self._kb_room_for_source(box_id, max_sources)
            held = self._kb_chunk_count(box_id)
            if held + adding > max_chunks:
                raise LimitReachedError(box.org, "kb_chunks", max_chunks, held)
            self._conn.execute(
                "INSERT INTO kb_sources (id, box_id, kind, name, status, bytes, job, created_at) "
                "VALUES (?, ?, 'file', ?, 'queued', ?, 'embed', ?)",
                (source_id, box_id, name, size, moment),
            )
            for title, page, text, passages in docs:
                doc_id = self._insert_kb_doc(
                    source_id,
                    box_id,
                    url=None,
                    title=title,
                    page=page,
                    text=text,
                    content_hash=hashlib.sha256(text.encode()).hexdigest(),
                    status="indexed",
                    note="",
                    thin=False,
                    now=moment,
                )
                self._insert_kb_chunks(doc_id, source_id, box_id, passages, now=moment)
            self._recount_kb_source(source_id)
        found = self._kb_source_by_id(source_id)
        assert found is not None
        return found

    def _kb_chunk_count(self, box_id: str) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) AS n FROM kb_chunks WHERE box_id = ?", (box_id,)
            ).fetchone()["n"]
        )

    def _insert_kb_doc(
        self,
        source_id: str,
        box_id: str,
        *,
        url: str | None,
        title: str,
        page: int | None,
        text: str,
        content_hash: str,
        status: str,
        note: str,
        thin: bool,
        now: str,
    ) -> str:
        doc_id = f"kd-{uuid.uuid4().hex[:24]}"
        self._conn.execute(
            "INSERT INTO kb_docs (id, source_id, box_id, url, title, page, content_hash, text, "
            "status, note, thin, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                doc_id,
                source_id,
                box_id,
                url,
                title,
                page,
                content_hash,
                text,
                status,
                note,
                1 if thin else 0,
                now,
            ),
        )
        return doc_id

    def _insert_kb_chunks(
        self,
        doc_id: str,
        source_id: str,
        box_id: str,
        passages: Sequence[KbPassage],
        *,
        now: str,
    ) -> None:
        for ord_, passage in enumerate(passages):
            fts_rowid = None
            if not self.is_postgres:
                fts_rowid = self._conn.execute_returning_id(
                    "INSERT INTO kb_fts (body) VALUES (?)", (f"{passage.title}\n{passage.text}",)
                )
            self._conn.execute(
                "INSERT INTO kb_chunks (id, doc_id, source_id, box_id, ord, title, text, "
                "fts_rowid, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"kc-{uuid.uuid4().hex[:24]}",
                    doc_id,
                    source_id,
                    box_id,
                    ord_,
                    passage.title,
                    passage.text,
                    fts_rowid,
                    now,
                ),
            )

    def _delete_kb_chunks(self, where: str, args: tuple[Any, ...]) -> None:
        """Passages matching `where` on `kb_chunks`, with their full-text rows."""
        if not self.is_postgres:
            self._conn.execute(
                "DELETE FROM kb_fts WHERE rowid IN "
                f"(SELECT fts_rowid FROM kb_chunks WHERE {where})",
                args,
            )
        self._conn.execute(f"DELETE FROM kb_chunks WHERE {where}", args)

    def _recount_kb_source(self, source_id: str) -> None:
        self._conn.execute(
            "UPDATE kb_sources SET "
            "pages = (SELECT COUNT(*) FROM kb_docs WHERE source_id = ? AND status = 'indexed'), "
            "chunks = (SELECT COUNT(*) FROM kb_chunks WHERE source_id = ?) WHERE id = ?",
            (source_id, source_id, source_id),
        )

    def claim_kb_source(self, *, now: datetime, stale_s: float) -> KbSource | None:
        """The next source the loop should read, marked `crawling`, or None.

        Due: `queued` and not waiting (`next_try_at`), or `crawling` under a
        claim older than `stale_s` (the process that claimed it is gone).
        Only one process gets a source: the claim is made under its guard.
        """
        at = _instant(now)
        stale = _instant(now - timedelta(seconds=stale_s))
        with self._conn.transaction(guard="kb_sources"):
            row = self._conn.execute(
                f"SELECT {self._KB_SOURCE_COLUMNS} FROM kb_sources "
                "WHERE (status = 'queued' AND (next_try_at IS NULL OR next_try_at <= ?)) "
                "OR (status = 'crawling' AND claimed_at < ?) "
                "ORDER BY created_at, id LIMIT 1",
                (at, stale),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE kb_sources SET status = 'crawling', claimed_at = ? WHERE id = ?",
                (at, row["id"]),
            )
        return self._kb_source_by_id(row["id"])

    def finish_kb_source(
        self,
        source_id: str,
        *,
        status: str,
        error: str | None = None,
        job: str | None = None,
        next_try_at: datetime | None = None,
        indexed: bool = False,
        now: datetime | None = None,
    ) -> None:
        """Where a claimed source ended: `ready`, `error` with its words, or
        `queued` again with a `job` and when to try (an allowance used up)."""
        moment = now or datetime.now(UTC)
        self._recount_kb_source(source_id)
        self._conn.execute(
            "UPDATE kb_sources SET status = ?, error = ?, job = COALESCE(?, job), "
            "next_try_at = ?, claimed_at = NULL, "
            "last_indexed_at = CASE WHEN ? = 1 THEN ? ELSE last_indexed_at END WHERE id = ?",
            (
                status,
                error,
                job,
                _instant(next_try_at) if next_try_at else None,
                1 if indexed else 0,
                _instant(moment),
                source_id,
            ),
        )

    def requeue_kb_source(self, box_id: str, source_id: str, *, job: str) -> KbSource | None:
        """Read a source again (`crawl`) or embed what it has (`embed`), unless
        the loop holds it now."""
        with self._conn.transaction(guard="kb_sources"):
            source = self.kb_source(box_id, source_id)
            if source is None or source.status == "crawling":
                return source
            self._conn.execute(
                "UPDATE kb_sources SET status = 'queued', job = ?, error = NULL, "
                "next_try_at = NULL WHERE id = ?",
                (job, source_id),
            )
        return self.kb_source(box_id, source_id)

    def kb_docs(self, source_id: str) -> list[KbDoc]:
        """A source's pages, without their text."""
        rows = self._conn.execute(
            "SELECT id, source_id, url, title, page, status, note, thin, content_hash, "
            "fetched_at, LENGTH(text) AS chars FROM kb_docs WHERE source_id = ? "
            "ORDER BY COALESCE(url, ''), COALESCE(page, 0), id",
            (source_id,),
        ).fetchall()
        return [_kb_doc_from_row(r) for r in rows]

    def kb_doc_texts(self, source_id: str) -> list[tuple[str, str, int | None, str]]:
        """`(doc id, title, page, text)` of a source's indexed documents."""
        rows = self._conn.execute(
            "SELECT id, title, page, text FROM kb_docs WHERE source_id = ? AND status = 'indexed' "
            "ORDER BY COALESCE(page, 0), id",
            (source_id,),
        ).fetchall()
        return [(r["id"], r["title"], r["page"], r["text"]) for r in rows]

    def put_kb_page(
        self,
        source_id: str,
        *,
        url: str,
        title: str,
        text: str,
        content_hash: str,
        status: str,
        note: str,
        thin: bool,
        passages: Sequence[KbPassage],
        max_chunks: int,
        keep_on_error: bool = False,
        now: datetime | None = None,
    ) -> str:
        """A crawled page, kept: `unchanged` (same text as before, nothing
        re-embedded), `kept`, or `LimitReachedError` past `max_chunks` with
        the page not kept. Returns the page's doc id after a colon:
        `"unchanged:kd-..."` or `"kept:kd-..."`.

        `keep_on_error`: a page that failed for a moment (a timeout, a server
        error) keeps what was read of it before, with the failure as its note.
        """
        moment = _instant(now or datetime.now(UTC))
        source = self._kb_source_by_id(source_id)
        if source is None:
            raise UnknownEntityError(f"no knowledge source {source_id!r}")
        # The loop is still at it: a crawl longer than the stale window is not
        # a process that died holding it (`claim_kb_source`). Its own write,
        # before the guard, so no lock on `kb_sources` is held under it.
        self._conn.execute(
            "UPDATE kb_sources SET claimed_at = ? WHERE id = ? AND status = 'crawling'",
            (moment, source_id),
        )
        with self._conn.transaction(guard="kb_chunks"):
            # Again under the guard: a source deleted since the read above
            # would otherwise be given rows nothing can reach or delete.
            if self._kb_source_by_id(source_id) is None:
                raise UnknownEntityError(f"no knowledge source {source_id!r}")
            old = self._conn.execute(
                "SELECT id, content_hash, status FROM kb_docs WHERE source_id = ? AND url = ?",
                (source_id, url),
            ).fetchone()
            if old and old["content_hash"] == content_hash and old["status"] == status:
                self._conn.execute(
                    "UPDATE kb_docs SET fetched_at = ?, title = ? WHERE id = ?",
                    (moment, title, old["id"]),
                )
                return f"unchanged:{old['id']}"
            if old and status == "error" and keep_on_error and old["status"] == "indexed":
                self._conn.execute(
                    "UPDATE kb_docs SET note = ? WHERE id = ?",
                    (f"kept from before; this time: {note}"[:500], old["id"]),
                )
                return f"unchanged:{old['id']}"
            held = self._kb_chunk_count(source.box_id)
            if old:
                held -= int(
                    self._conn.execute(
                        "SELECT COUNT(*) AS n FROM kb_chunks WHERE doc_id = ?", (old["id"],)
                    ).fetchone()["n"]
                )
            if passages and held + len(passages) > max_chunks:
                box = self.get_box(source.box_id)
                raise LimitReachedError(box.org if box else "", "kb_chunks", max_chunks, held)
            if old:
                self._delete_kb_chunks("doc_id = ?", (old["id"],))
                self._conn.execute("DELETE FROM kb_docs WHERE id = ?", (old["id"],))
            doc_id = self._insert_kb_doc(
                source_id,
                source.box_id,
                url=url,
                title=title,
                page=None,
                text=text,
                content_hash=content_hash,
                status=status,
                note=note,
                thin=thin,
                now=moment,
            )
            self._insert_kb_chunks(doc_id, source_id, source.box_id, passages, now=moment)
        return f"kept:{doc_id}"

    def drop_kb_docs(self, source_id: str, *, keep: Sequence[str]) -> int:
        """Delete a source's pages not in `keep` (vanished from the site), with
        their passages. Returns how many went."""
        kept = set(keep)
        gone = [
            r["id"]
            for r in self._conn.execute(
                "SELECT id FROM kb_docs WHERE source_id = ?", (source_id,)
            ).fetchall()
            if r["id"] not in kept
        ]
        with self._conn.transaction(guard="kb_chunks"):
            for doc_id in gone:
                self._delete_kb_chunks("doc_id = ?", (doc_id,))
                self._conn.execute("DELETE FROM kb_docs WHERE id = ?", (doc_id,))
        return len(gone)

    def replace_kb_chunks(
        self,
        box_id: str,
        source_id: str,
        passages_by_doc: Mapping[str, Sequence[KbPassage]],
        *,
        max_chunks: int,
        now: datetime | None = None,
    ) -> bool:
        """A source's passages, cut again from its kept text (a file indexed
        again). All of them wait for embedding. False, with nothing changed,
        while the loop holds the source (`crawling`).

        Both tables are guarded, in `add_kb_file_source`'s order: this writes
        `kb_sources` (the recount) after `kb_chunks`, and a guard on
        `kb_chunks` alone deadlocks on Postgres against a delete or an upload
        that holds `kb_sources` and waits for `kb_chunks`."""
        moment = _instant(now or datetime.now(UTC))
        adding = sum(len(p) for p in passages_by_doc.values())
        with self._conn.transaction(guard=("kb_sources", "kb_chunks")):
            current = self.kb_source(box_id, source_id)
            if current is None or current.status == "crawling":
                return False
            held = self._kb_chunk_count(box_id) - int(
                self._conn.execute(
                    "SELECT COUNT(*) AS n FROM kb_chunks WHERE source_id = ?", (source_id,)
                ).fetchone()["n"]
            )
            if held + adding > max_chunks:
                box = self.get_box(box_id)
                raise LimitReachedError(box.org if box else "", "kb_chunks", max_chunks, held)
            self._delete_kb_chunks("source_id = ?", (source_id,))
            for doc_id, passages in passages_by_doc.items():
                self._insert_kb_chunks(doc_id, source_id, box_id, passages, now=moment)
            self._recount_kb_source(source_id)
        return True

    def kb_chunks_to_embed(self, source_id: str, *, limit: int) -> list[tuple[str, str, str]]:
        """`(chunk id, title, text)` of a source's passages with no embedding yet."""
        rows = self._conn.execute(
            "SELECT id, title, text FROM kb_chunks WHERE source_id = ? AND embedded = 0 "
            "ORDER BY doc_id, ord LIMIT ?",
            (source_id, limit),
        ).fetchall()
        return [(r["id"], r["title"], r["text"]) for r in rows]

    def set_kb_embeddings(self, vectors: Sequence[tuple[str, Sequence[float]]]) -> None:
        """Keep each passage's embedding (normalised, `vectors.DIMENSIONS` long)."""
        from flotta.knowledge.vectors import as_pgvector, pack

        in_sql = self.kb_vectors_in_sql()
        for chunk_id, vector in vectors:
            if in_sql:
                self._conn.execute(
                    "UPDATE kb_chunks SET embedding_vec = ?::vector, embedded = 1 WHERE id = ?",
                    (as_pgvector(vector), chunk_id),
                )
            else:
                self._conn.execute(
                    "UPDATE kb_chunks SET embedding = ?, embedded = 1 WHERE id = ?",
                    (pack(vector), chunk_id),
                )

    def delete_kb_source(self, box_id: str, source_id: str) -> bool:
        """A source, its pages and its passages. False if there was none."""
        with self._conn.transaction(guard="kb_sources"):
            if self.kb_source(box_id, source_id) is None:
                return False
            self._delete_kb_chunks("source_id = ?", (source_id,))
            self._conn.execute("DELETE FROM kb_docs WHERE source_id = ?", (source_id,))
            self._conn.execute("DELETE FROM kb_sources WHERE id = ?", (source_id,))
        return True

    def kb_text_hits(self, box_id: str, terms: Sequence[str], *, limit: int) -> list[str]:
        """An agent's passages that hold any of `terms`, best first."""
        if not terms:
            return []
        if self.is_postgres:
            rows = self._conn.execute(
                "SELECT c.id FROM kb_chunks c, to_tsquery('simple', ?) q "
                "WHERE c.box_id = ? AND c.tsv @@ q "
                "ORDER BY ts_rank_cd(c.tsv, q) DESC, c.id LIMIT ?",
                (" | ".join(terms), box_id, limit),
            ).fetchall()
        else:
            match = " OR ".join(f'"{t}"' for t in terms)
            rows = self._conn.execute(
                "SELECT c.id FROM kb_fts JOIN kb_chunks c ON c.fts_rowid = kb_fts.rowid "
                "WHERE kb_fts MATCH ? AND c.box_id = ? ORDER BY bm25(kb_fts), c.id LIMIT ?",
                (match, box_id, limit),
            ).fetchall()
        return [r["id"] for r in rows]

    def kb_vector_hits(
        self, box_id: str, vector: Sequence[float], *, limit: int, minimum: float
    ) -> list[tuple[str, float]]:
        """An agent's passages nearest `vector` by cosine, at least `minimum`.

        Exact, over that agent's passages only (bounded by its plan): an
        approximate index over every agent's would filter by agent after
        finding the nearest, and could come back short.
        """
        if self.kb_vectors_in_sql():
            from flotta.knowledge.vectors import as_pgvector

            rows = self._conn.execute(
                "WITH c AS MATERIALIZED (SELECT id, embedding_vec FROM kb_chunks "
                "WHERE box_id = ? AND embedded = 1 AND embedding_vec IS NOT NULL) "
                "SELECT id, 1 - (embedding_vec <=> ?::vector) AS sim FROM c "
                "ORDER BY sim DESC, id LIMIT ?",
                (box_id, as_pgvector(vector), limit),
            ).fetchall()
            return [(r["id"], float(r["sim"])) for r in rows if float(r["sim"]) >= minimum]
        from flotta.knowledge.vectors import dot, unpack

        scored = []
        for row in self._conn.execute(
            "SELECT id, embedding FROM kb_chunks "
            "WHERE box_id = ? AND embedded = 1 AND embedding IS NOT NULL",
            (box_id,),
        ).fetchall():
            sim = dot(vector, unpack(row["embedding"]))
            if sim >= minimum:
                scored.append((row["id"], sim))
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        return scored[:limit]

    def kb_passages(self, box_id: str, chunk_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Each passage with what a citation needs, by id: of this agent only."""
        if not chunk_ids:
            return {}
        marks = ", ".join("?" for _ in chunk_ids)
        rows = self._conn.execute(
            "SELECT c.id, c.source_id, c.title, c.text, d.url, d.page, s.kind, s.name "
            "FROM kb_chunks c JOIN kb_docs d ON d.id = c.doc_id "
            "JOIN kb_sources s ON s.id = c.source_id "
            f"WHERE c.box_id = ? AND c.id IN ({marks})",
            (box_id, *chunk_ids),
        ).fetchall()
        return {r["id"]: dict(r) for r in rows}

    def _forget_knowledge(self, box_id: str) -> None:
        """Every row of an agent's knowledge. The caller holds the transaction."""
        self._delete_kb_chunks("box_id = ?", (box_id,))
        self._conn.execute("DELETE FROM kb_docs WHERE box_id = ?", (box_id,))
        self._conn.execute("DELETE FROM kb_sources WHERE box_id = ?", (box_id,))

    # -- what people ask (FLOTTA-283, `flotta.topics`) ---------------------------

    def set_topics_on(self, org_id: str, on: bool) -> None:
        """Whether `org_id`'s clients' asks are grouped into topics.

        A row means off, so an org nobody has decided about has them. Turning
        it off deletes what was kept: the topics, each ask's row and where the
        reading stood. Turning it on again starts from the runs there are.
        """
        if self.get_org(org_id) is None:
            raise UnknownEntityError(f"no org {org_id!r}")
        if on:
            self._conn.execute("DELETE FROM org_topics_off WHERE org_id = ?", (org_id,))
            return
        with self._conn.transaction(guard="topic_asks"):
            self._conn.execute(
                "INSERT INTO org_topics_off (org_id, updated_at) VALUES (?, ?) "
                "ON CONFLICT (org_id) DO NOTHING",
                (org_id, _utcnow()),
            )
            for table in ("topic_asks", "topics", "org_topic_runs"):
                self._conn.execute(f"DELETE FROM {table} WHERE org_id = ?", (org_id,))

    def topics_on(self, org_id: str) -> bool:
        row = self._conn.execute(
            "SELECT org_id FROM org_topics_off WHERE org_id = ?", (org_id,)
        ).fetchone()
        return row is None

    def topics_off(self) -> set[str]:
        """Every org that turned it off. One query for the loop, not one per org."""
        rows = self._conn.execute("SELECT org_id FROM org_topics_off").fetchall()
        return {str(r["org_id"]) for r in rows}

    def topic_run(self, org_id: str) -> TopicRun | None:
        row = self._conn.execute(
            "SELECT org_id, ran_at, outcome FROM org_topic_runs WHERE org_id = ?", (org_id,)
        ).fetchone()
        return TopicRun(row["org_id"], row["ran_at"], row["outcome"]) if row else None

    def topic_runs(self) -> dict[str, datetime]:
        """When each org's asks were last grouped, for the loop to find who is due."""
        rows = self._conn.execute("SELECT org_id, ran_at FROM org_topic_runs").fetchall()
        return {str(r["org_id"]): datetime.fromisoformat(r["ran_at"]) for r in rows}

    def note_topic_run(self, org_id: str, *, outcome: str, now: datetime | None = None) -> None:
        """A run of `org_id`'s grouping ended, with how it went. Never for an
        org that turned it off meanwhile: that would bring its row back."""
        moment = _instant(now or datetime.now(UTC))
        with self._conn.transaction(guard="topic_asks"):
            if not self.topics_on(org_id):
                return
            self._conn.execute(
                "INSERT INTO org_topic_runs (org_id, ran_at, outcome) VALUES (?, ?, ?) "
                "ON CONFLICT (org_id) DO UPDATE SET ran_at = excluded.ran_at, "
                "outcome = excluded.outcome",
                (org_id, moment, outcome),
            )

    def collect_asks(
        self,
        org_id: str,
        *,
        since: datetime,
        before: datetime,
        now: datetime | None = None,
        limit: int = 5_000,
    ) -> int:
        """Give a row to each ask of `org_id`'s not read yet: the `chat` runs a
        client's person said (`input.client`), from `since` up to `before`,
        oldest first. Returns how many were new.

        It reads on from where it stopped (`org_topic_runs.read_through`), so
        the turns an agency's own people said are passed once and not again.
        At most `limit` runs a time; the rest are read by the next.
        """
        moment = _instant(now or datetime.now(UTC))
        with self._conn.transaction(guard="topic_asks"):
            if not self.topics_on(org_id):
                return 0
            mark = self._conn.execute(
                "SELECT read_through, read_through_id FROM org_topic_runs WHERE org_id = ?",
                (org_id,),
            ).fetchone()
            after = mark["read_through"] if mark and mark["read_through"] else _instant(since)
            after_id = (mark["read_through_id"] if mark else None) or ""
            after = max(after, _instant(since))
            rows = self._conn.execute(
                "SELECT id, box_id, client_id, created_at, input_json FROM tasks "
                "WHERE org_id = ? AND trigger_kind = 'chat' AND created_at < ? "
                "AND (created_at > ? OR (created_at = ? AND id > ?)) "
                "ORDER BY created_at, id LIMIT ?",
                (org_id, _instant(before), after, after, after_id, max(0, limit)),
            ).fetchall()
            added = 0
            for row in rows:
                try:
                    given = json.loads(row["input_json"]) if row["input_json"] else None
                except ValueError:
                    given = None
                if not isinstance(given, dict) or given.get("client") is not True:
                    continue
                by = given.get("by")
                seen = self._conn.execute(
                    "SELECT run_id FROM topic_asks WHERE run_id = ?", (row["id"],)
                ).fetchone()
                if seen is not None:
                    continue
                self._conn.execute(
                    "INSERT INTO topic_asks (run_id, org_id, client_id, box_id, by_person, "
                    "asked_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        row["id"],
                        org_id,
                        row["client_id"],
                        row["box_id"],
                        by if isinstance(by, str) else "",
                        row["created_at"],
                    ),
                )
                added += 1
            if rows:
                last = rows[-1]
                self._conn.execute(
                    "INSERT INTO org_topic_runs (org_id, ran_at, outcome, read_through, "
                    "read_through_id) VALUES (?, ?, 'reading', ?, ?) "
                    "ON CONFLICT (org_id) DO UPDATE SET read_through = excluded.read_through, "
                    "read_through_id = excluded.read_through_id",
                    (org_id, moment, last["created_at"], last["id"]),
                )
        return added

    def asks_to_group(
        self, org_id: str, *, since: datetime, limit: int, max_tries: int
    ) -> list[Ask]:
        """`org_id`'s asks under no topic yet, with what was said: the ones no
        model has read first, then the newest. Not the ones read `max_tries`
        times, and not one whose run is gone."""
        rows = self._conn.execute(
            "SELECT a.run_id, a.tries, t.prompt FROM topic_asks a "
            "JOIN tasks t ON t.id = a.run_id "
            "WHERE a.org_id = ? AND a.topic_id IS NULL AND a.asked_at >= ? AND a.tries < ? "
            "ORDER BY a.tries, a.asked_at DESC, a.run_id LIMIT ?",
            (org_id, _instant(since), max_tries, max(0, limit)),
        ).fetchall()
        return [Ask(r["run_id"], r["prompt"] or "", int(r["tries"])) for r in rows]

    def org_topics(self, org_id: str) -> list[Topic]:
        rows = self._conn.execute(
            "SELECT id, org_id, name, example, created_at FROM topics WHERE org_id = ? "
            "ORDER BY created_at, id",
            (org_id,),
        ).fetchall()
        return [Topic(r["id"], r["org_id"], r["name"], r["example"], r["created_at"]) for r in rows]

    def topics_most_asked(self, org_id: str, *, since: datetime, limit: int) -> list[Topic]:
        """`org_id`'s topics, the most asked since `since` first: the ones a
        model is told exist."""
        counts = {
            r["topic_id"]: int(r["n"])
            for r in self._conn.execute(
                "SELECT topic_id, COUNT(*) AS n FROM topic_asks WHERE org_id = ? "
                "AND topic_id IS NOT NULL AND asked_at >= ? GROUP BY topic_id",
                (org_id, _instant(since)),
            ).fetchall()
        }
        topics = self.org_topics(org_id)
        topics.sort(key=lambda t: (-counts.get(t.id, 0), t.created_at, t.id))
        return topics[: max(0, limit)]

    def file_asks(
        self,
        org_id: str,
        groups: Sequence[tuple[str | None, str, str, Sequence[str]]],
        *,
        shown: Sequence[str],
        now: datetime | None = None,
    ) -> None:
        """Put asks under their topics, and count a try for each ask a model
        read (`shown`) and put under none.

        Each group is `(topic id or None, name, example, run ids)`. With no
        id the topic is made, or the org's topic of that name is used: two
        runs must not make one topic twice. Only this org's asks and topics
        are touched, whatever the ids say.
        """
        moment = _instant(now or datetime.now(UTC))
        with self._conn.transaction(guard="topic_asks"):
            if not self.topics_on(org_id):
                return
            known = {t.name.casefold(): t.id for t in self.org_topics(org_id)}
            ids = set(known.values())
            filed: set[str] = set()
            for topic_id, name, example, run_ids in groups:
                if topic_id is None or topic_id not in ids:
                    topic_id = known.get(name.casefold())
                if topic_id is None:
                    topic_id = f"tp-{uuid.uuid4().hex[:12]}"
                    self._conn.execute(
                        "INSERT INTO topics (id, org_id, name, example, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (topic_id, org_id, name, example, moment),
                    )
                    known[name.casefold()] = topic_id
                    ids.add(topic_id)
                for run_id in run_ids:
                    self._conn.execute(
                        "UPDATE topic_asks SET topic_id = ? WHERE run_id = ? AND org_id = ? "
                        "AND topic_id IS NULL",
                        (topic_id, run_id, org_id),
                    )
                    filed.add(run_id)
            for run_id in shown:
                if run_id not in filed:
                    self._conn.execute(
                        "UPDATE topic_asks SET tries = tries + 1 WHERE run_id = ? AND org_id = ? "
                        "AND topic_id IS NULL",
                        (run_id, org_id),
                    )

    def _asks_where(
        self, org_id: str, client: str | None, box: str | None, *, of: str = ""
    ) -> tuple[str, list[Any]]:
        """The filter every read of `topic_asks` shares; `of` is its alias and a dot."""
        where, params = f"{of}org_id = ?", [org_id]
        if client is not None:
            where += f" AND {of}client_id = ?"
            params.append(client)
        if box is not None:
            where += f" AND {of}box_id = ?"
            params.append(box)
        return where, params

    def topic_counts(
        self,
        org_id: str,
        *,
        since: datetime,
        before: datetime,
        client: str | None = None,
        box: str | None = None,
    ) -> list[TopicCount]:
        """How often each topic was asked of each agent since `since`, and from
        `before` up to it: a period and the one before. Asks under no topic
        are the rows with no `topic_id`."""
        where, params = self._asks_where(org_id, client, box)
        cut = _instant(since)
        rows = self._conn.execute(
            "SELECT topic_id, box_id, client_id, "
            "SUM(CASE WHEN asked_at >= ? THEN 1 ELSE 0 END) AS asked, "
            "SUM(CASE WHEN asked_at < ? THEN 1 ELSE 0 END) AS asked_before "
            f"FROM topic_asks WHERE {where} AND asked_at >= ? "
            "GROUP BY topic_id, box_id, client_id",
            (cut, cut, *params, _instant(before)),
        ).fetchall()
        return [
            TopicCount(
                r["topic_id"], r["box_id"], r["client_id"], int(r["asked"]), int(r["asked_before"])
            )
            for r in rows
        ]

    def topic_people(
        self,
        org_id: str,
        *,
        since: datetime,
        client: str | None = None,
        box: str | None = None,
    ) -> tuple[int, dict[str, int]]:
        """How many different people asked since `since`: in all, and by topic."""
        where, params = self._asks_where(org_id, client, box)
        params.append(_instant(since))
        everyone = self._conn.execute(
            f"SELECT COUNT(DISTINCT by_person) AS n FROM topic_asks WHERE {where} "
            "AND asked_at >= ?",
            params,
        ).fetchone()
        rows = self._conn.execute(
            "SELECT topic_id, COUNT(DISTINCT by_person) AS n FROM topic_asks "
            f"WHERE {where} AND asked_at >= ? AND topic_id IS NOT NULL GROUP BY topic_id",
            params,
        ).fetchall()
        return int(everyone["n"]), {str(r["topic_id"]): int(r["n"]) for r in rows}

    def asks_of_topic(
        self,
        org_id: str,
        topic_id: str,
        *,
        since: datetime,
        client: str | None = None,
        box: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """The newest asks under one of `org_id`'s topics, with what was said:
        `{run_id, box_id, client, asked_at, said}`. A run that is gone is not listed."""
        where, params = self._asks_where(org_id, client, box, of="a.")
        rows = self._conn.execute(
            "SELECT a.run_id, a.box_id, a.client_id, a.asked_at, t.prompt FROM topic_asks a "
            f"JOIN tasks t ON t.id = a.run_id WHERE {where} AND a.topic_id = ? "
            "AND a.asked_at >= ? ORDER BY a.asked_at DESC, a.run_id LIMIT ?",
            (*params, topic_id, _instant(since), max(0, limit)),
        ).fetchall()
        return [
            {
                "run_id": r["run_id"],
                "box_id": r["box_id"],
                "client": r["client_id"],
                "asked_at": r["asked_at"],
                "said": r["prompt"] or "",
            }
            for r in rows
        ]

    # -- a person's conversations with the Architect (FLOTTA-250) ---------------

    def create_architect_chat(
        self, org: str, user_id: str, title: str = "", *, limit: int | None = None
    ) -> ArchitectChat:
        """A new, empty chat of `user_id`'s in `org`. With `limit`, refused once
        they have that many: the count and the insert share one guarded
        transaction, so two at once cannot both be the last."""
        if self.get_org(org) is None:
            raise UnknownEntityError(f"no org {org!r}")
        now = _utcnow()
        chat = ArchitectChat(f"ac-{uuid.uuid4().hex}", org, user_id, title, now, now)
        with self._conn.transaction(guard="architect_chats"):
            if limit is not None:
                held = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM architect_chats WHERE org_id = ? AND user_id = ?",
                    (org, user_id),
                ).fetchone()["n"]
                if int(held) >= limit:
                    raise ArchitectChatFullError(
                        f"you have {limit} chats with the Architect, which is the most kept: "
                        "delete one to start another"
                    )
            self._conn.execute(
                "INSERT INTO architect_chats (id, org_id, user_id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (chat.id, org, user_id, title, now, now),
            )
        return chat

    def architect_chats(
        self, org: str, user_id: str, *, q: str | None = None, limit: int = 50
    ) -> list[ArchitectChat]:
        """`user_id`'s chats in `org`, the one last added to first. `q` keeps
        those whose title holds it, whatever its letter case."""
        where = ["org_id = ?", "user_id = ?"]
        params: list[Any] = [org, user_id]
        if q:
            # LIKE's own wildcards are escaped: a search for "50%" is for those characters.
            wanted = q.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")
            where.append("LOWER(title) LIKE ? ESCAPE '!'")
            params.append(f"%{wanted}%")
        params.append(max(0, limit))
        rows = self._conn.execute(
            "SELECT id, org_id, user_id, title, created_at, updated_at FROM architect_chats "
            f"WHERE {' AND '.join(where)} ORDER BY updated_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
        return [_architect_chat(r) for r in rows]

    def architect_chat(self, org: str, user_id: str, chat_id: str) -> ArchitectChat | None:
        """One chat, if it is `user_id`'s in `org`. Anyone else's is not there."""
        row = self._conn.execute(
            "SELECT id, org_id, user_id, title, created_at, updated_at FROM architect_chats "
            "WHERE id = ? AND org_id = ? AND user_id = ?",
            (chat_id, org, user_id),
        ).fetchone()
        return _architect_chat(row) if row else None

    def architect_messages(self, chat_id: str) -> list[ArchitectMessage]:
        """A chat's messages, in the order they were added."""
        rows = self._conn.execute(
            "SELECT id, chat_id, seq, role, content, created_at FROM architect_messages "
            "WHERE chat_id = ? ORDER BY seq",
            (chat_id,),
        ).fetchall()
        return [
            ArchitectMessage(
                r["id"], r["chat_id"], int(r["seq"]), r["role"], r["content"], r["created_at"]
            )
            for r in rows
        ]

    def append_architect_messages(
        self,
        org: str,
        user_id: str,
        chat_id: str,
        messages: Sequence[tuple[str, str]],
        *,
        limit: int | None = None,
    ) -> list[ArchitectMessage]:
        """Add `(role, content as JSON)` messages to the end of a chat, all or none.

        The chat must be `user_id`'s in `org`. With `limit`, refused if the chat
        would then hold more than that many. Numbering and the count are read
        and written under one guard, so two turns added at once do not take the
        same place.
        """
        with self._conn.transaction(guard="architect_messages"):
            if self.architect_chat(org, user_id, chat_id) is None:
                raise UnknownEntityError(f"no chat {chat_id!r}")
            row = self._conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(MAX(seq), 0) AS last FROM architect_messages "
                "WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            if limit is not None and int(row["n"]) + len(messages) > limit:
                raise ArchitectChatFullError(
                    f"a chat with the Architect holds at most {limit} messages: start a new one"
                )
            now = _utcnow()
            added: list[ArchitectMessage] = []
            for offset, (role, content) in enumerate(messages, start=1):
                message = ArchitectMessage(
                    f"am-{uuid.uuid4().hex}", chat_id, int(row["last"]) + offset, role, content, now
                )
                self._conn.execute(
                    "INSERT INTO architect_messages (id, chat_id, org_id, seq, role, content, "
                    "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (message.id, chat_id, org, message.seq, role, content, now),
                )
                added.append(message)
            if added:
                self._conn.execute(
                    "UPDATE architect_chats SET updated_at = ? WHERE id = ?", (now, chat_id)
                )
        return added

    def rename_architect_chat(self, org: str, user_id: str, chat_id: str, title: str) -> bool:
        """Give a chat of `user_id`'s a title. Whether there was such a chat."""
        if self.architect_chat(org, user_id, chat_id) is None:
            return False
        self._conn.execute("UPDATE architect_chats SET title = ? WHERE id = ?", (title, chat_id))
        return True

    def delete_architect_chat(self, org: str, user_id: str, chat_id: str) -> bool:
        """Delete a chat of `user_id`'s, and everything said in it. Whether there was one."""
        with self._conn.transaction(guard="architect_messages"):
            if self.architect_chat(org, user_id, chat_id) is None:
                return False
            self._conn.execute("DELETE FROM architect_messages WHERE chat_id = ?", (chat_id,))
            self._conn.execute("DELETE FROM architect_chats WHERE id = ?", (chat_id,))
        return True

    def usage_summary(
        self,
        org: str,
        *,
        since: datetime,
        until: datetime,
        group: Sequence[str] = (),
        client: str | None = None,
        box: str | None = None,
        billed_only: bool = False,
    ) -> list[UsageSum]:
        """`org`'s usage from `since` up to `until`, summed by `group`.

        One row with zeroes for no group and nothing spent, and no row for a group
        with nothing in it. Machine seconds leave out a volume's, whose row is for
        the same hours as the machine's. `org` is always required, as in `spend`.
        `billed_only` is the invoice's read: a founding trial's model use is not
        on it.
        """
        columns = [f"{USAGE_GROUPS[name]} AS {name}" for name in group]
        where = ["org_id = ?", "at >= ?", "at < ?"]
        params: list[Any] = [org, _instant(since), _instant(until)]
        if billed_only:
            where.append("billed = 1")
        if client is not None:
            where.append("client_id = ?")
            params.append(client)
        if box is not None:
            where.append("box_id = ?")
            params.append(box)
        positions = ", ".join(str(n + 1) for n in range(len(group)))
        rows = self._conn.execute(
            f"SELECT {''.join(c + ', ' for c in columns)}"
            "COALESCE(SUM(cost_eur_nano), 0) AS eur_nano, "
            "COALESCE(SUM(CASE WHEN kind = 'machine' THEN cost_eur_nano END), 0) AS machine_nano, "
            "COUNT(*) - COUNT(cost_eur_nano) AS unpriced, "
            "COALESCE(SUM(CASE WHEN kind = 'model' THEN 1 ELSE 0 END), 0) AS calls, "
            "COALESCE(SUM(tokens_in), 0) AS tokens_in, "
            "COALESCE(SUM(tokens_out), 0) AS tokens_out, "
            "COALESCE(SUM(tokens_cached), 0) AS tokens_cached, "
            "COALESCE(SUM(CASE WHEN kind = 'machine' AND substr(model, 1, 7) <> 'volume:' "
            "THEN seconds END), 0) AS machine_seconds "
            f"FROM usage WHERE {' AND '.join(where)}"
            + (f" GROUP BY {positions} ORDER BY {positions}" if group else ""),
            params,
        ).fetchall()
        # Postgres sums a BIGINT into a NUMERIC, which arrives as a Decimal.
        return [
            UsageSum(
                group={name: row[name] for name in group},
                eur_nano=int(row["eur_nano"]),
                machine_eur_nano=int(row["machine_nano"]),
                unpriced=int(row["unpriced"]),
                calls=int(row["calls"]),
                tokens_in=int(row["tokens_in"]),
                tokens_out=int(row["tokens_out"]),
                tokens_cached=int(row["tokens_cached"]),
                machine_seconds=int(row["machine_seconds"]),
            )
            for row in rows
        ]

    def client_names(self, org: str) -> dict[str, str]:
        """`org`'s clients by id, named: what a usage report grouped by client says."""
        return {c.id: c.name for c in self.list_clients(org)}

    def box_names(self, org: str) -> dict[str, tuple[str, str | None]]:
        """`org`'s boxes by id: the name, as it was before any destroying, and the display name."""
        rows = self._conn.execute(
            "SELECT b.id, b.name, m.display_name FROM boxes b "
            "LEFT JOIN box_meta m ON m.box_id = b.id WHERE b.org_id = ?",
            (org,),
        ).fetchall()
        return {r["id"]: (r["name"].removesuffix(f"@{r['id']}"), r["display_name"]) for r in rows}

    # -- budgets (FLOTTA-89, M13.3) --------------------------------------------

    @staticmethod
    def _budget_id(org: str, client: str | None, box: str | None, period: str) -> str:
        key = "\0".join((org, client or "", box or "", period))
        return f"bgt-{hashlib.sha256(key.encode()).hexdigest()[:24]}"

    @staticmethod
    def _budget_from(row: Any) -> Budget:
        return Budget(
            id=row["id"],
            org=row["org_id"],
            client=row["client_id"],
            box=row["box_id"],
            period=row["period"],
            limit_eur_nano=row["limit_eur_nano"],
            soft_pct=row["soft_pct"],
            action=row["action"],
            fallback_model=row["fallback_model"],
            updated_at=row["updated_at"],
            # `get`: a store part-way through its migrations, before 31, has none.
            starting_cap=bool(row.get("starting_cap") or 0),
            # Before 47, no founding trial.
            trial_cap=bool(row.get("trial_cap") or 0),
        )

    def _budget_scope(
        self, org: str, client: str | None, box: str | None
    ) -> tuple[str | None, str | None]:
        """The client and box id a budget names, once they are known to be `org`'s.

        Another org's agent reads the same as no agent. A box brings its client.
        """
        if self.get_org(org) is None:
            raise UnknownEntityError(f"no org {org!r}")
        if box is not None:
            found = self.get_box(box) or self.get_box_by_name(box)
            if found is None or found.org != org:
                raise UnknownEntityError(f"org {org!r} has no agent {box!r}")
            if client is not None and client != found.client:
                raise InvalidBudgetError(f"agent {box!r} is not client {client!r}'s")
            return found.client, found.id
        if client is not None and self.get_client(org, client) is None:
            raise UnknownEntityError(f"org {org!r} has no client {client!r}")
        return client, None

    def set_budget(
        self,
        org: str,
        *,
        period: str,
        limit_eur_nano: int,
        action: str,
        client: str | None = None,
        box: str | None = None,
        soft_pct: float = 0.8,
        fallback_model: str | None = None,
    ) -> Budget:
        """Set the budget for this scope and period, replacing any that is there.

        `client` and `box` both `None` is the whole org; `client` alone is that
        client; `box`, by id or name, is that agent.
        """
        if period not in BUDGET_PERIODS:
            raise InvalidBudgetError(f"a budget's period is one of {sorted(BUDGET_PERIODS)}")
        if action not in BUDGET_ACTIONS:
            raise InvalidBudgetError(f"a budget's action is one of {sorted(BUDGET_ACTIONS)}")
        if limit_eur_nano <= 0:
            raise InvalidBudgetError("a budget's limit must be more than zero")
        if not 0 < soft_pct <= 1:
            raise InvalidBudgetError("a budget's soft limit is a fraction of it, above 0, up to 1")
        if action == "downgrade" and not fallback_model:
            raise InvalidBudgetError("a budget that downgrades has to name a model to fall back to")
        if fallback_model is not None:
            try:
                fallback_model = validate_model(fallback_model)
            except InvalidModel as exc:
                raise InvalidBudgetError(str(exc)) from exc
            if self.price_of(fallback_model, at=datetime.now(UTC)) is None:
                raise InvalidBudgetError(
                    f"{fallback_model} is not in the catalogue, so a call on it could not be priced"
                )
        client, box = self._budget_scope(org, client, box)
        budget_id = self._budget_id(org, client, box, period)
        self._conn.execute(
            "INSERT INTO budgets (id, org_id, client_id, box_id, period, limit_eur_nano, "
            "soft_pct, action, fallback_model, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET limit_eur_nano = excluded.limit_eur_nano, "
            "soft_pct = excluded.soft_pct, action = excluded.action, "
            "fallback_model = excluded.fallback_model, updated_at = excluded.updated_at",
            (
                budget_id,
                org,
                client,
                box,
                period,
                limit_eur_nano,
                soft_pct,
                action,
                fallback_model,
                _utcnow(),
            ),
        )
        row = self._conn.execute("SELECT * FROM budgets WHERE id = ?", (budget_id,)).fetchone()
        return self._budget_from(row)

    @classmethod
    def _starting_cap_id(cls, org: str) -> str:
        """Beside the org's own monthly budget, never in its place: no scope and
        period an owner can name reaches this id."""
        return cls._budget_id(org, None, None, "month") + "-cap"

    def _set_starting_cap(self, org: str, limit_eur_nano: int, *, by: str | None) -> Budget:
        """The cap row and its event. The caller holds the transaction."""
        if limit_eur_nano <= 0:
            raise InvalidBudgetError("a starting cap must be more than zero")
        budget_id = self._starting_cap_id(org)
        self._conn.execute(
            "INSERT INTO budgets (id, org_id, client_id, box_id, period, limit_eur_nano, "
            "soft_pct, action, fallback_model, updated_at, starting_cap) "
            "VALUES (?, ?, NULL, NULL, 'month', ?, 0.8, 'pause', NULL, ?, 1) "
            "ON CONFLICT (id) DO UPDATE SET limit_eur_nano = excluded.limit_eur_nano, "
            "updated_at = excluded.updated_at",
            (budget_id, org, limit_eur_nano, _utcnow()),
        )
        cap = self.starting_cap(org)
        assert cap is not None
        self.record_budget_event(
            cap,
            "starting_cap_set",
            period_start=datetime.now(UTC),
            payload={"limit_eur_nano": limit_eur_nano, "by": by},
        )
        return cap

    def starting_cap(self, org: str) -> Budget | None:
        """The org's starting cap, while it has one."""
        row = self._conn.execute(
            "SELECT * FROM budgets WHERE id = ?", (self._starting_cap_id(org),)
        ).fetchone()
        return self._budget_from(row) if row else None

    def lift_starting_cap(self, org: str, *, by: str | None = None) -> bool:
        """Remove the org's starting cap (FLOTTA-185). Returns whether it had one.

        Billing's, once a renewal invoice is paid, or the operator's. Every
        budget the org set itself stays; a box the cap paused is released by
        the next budget sweep, as for any budget removed. Lifting a cap that is
        not there writes nothing, so a renewal webhook delivered twice is
        harmless.
        """
        with self._conn.transaction(guard="budgets"):
            cap = self.starting_cap(org)
            if cap is None:
                return False
            self._conn.execute("DELETE FROM budgets WHERE id = ?", (cap.id,))
            self.record_budget_event(
                cap,
                "starting_cap_lifted",
                period_start=datetime.now(UTC),
                payload={"limit_eur_nano": cap.limit_eur_nano, "by": by},
            )
        return True

    def delete_budget(
        self, org: str, *, period: str, client: str | None = None, box: str | None = None
    ) -> bool:
        """Remove the budget for this scope and period. Returns whether there was one."""
        try:
            client, box = self._budget_scope(org, client, box)
        except (UnknownEntityError, InvalidBudgetError):
            return False
        budget_id = self._budget_id(org, client, box, period)
        found = self._conn.execute("SELECT id FROM budgets WHERE id = ?", (budget_id,)).fetchone()
        self._conn.execute("DELETE FROM budgets WHERE id = ?", (budget_id,))
        return found is not None

    def budgets_for_org(self, org: str) -> list[Budget]:
        rows = self._conn.execute(
            "SELECT * FROM budgets WHERE org_id = ? ORDER BY client_id, box_id, period", (org,)
        ).fetchall()
        return [self._budget_from(row) for row in rows]

    def all_budgets(self) -> list[Budget]:
        """Every org's, for the sweep that acts on them."""
        rows = self._conn.execute("SELECT * FROM budgets ORDER BY id").fetchall()
        return [self._budget_from(row) for row in rows]

    def record_budget_event(
        self,
        budget: Budget,
        kind: str,
        *,
        period_start: datetime,
        payload: dict[str, Any],
    ) -> bool:
        """Note what `budget` did this period. Returns whether this is the first time."""
        moment = _instant(period_start)
        found = self._conn.execute(
            "SELECT id FROM budget_events WHERE budget_id = ? AND type = ? AND period_start = ?",
            (budget.id, kind, moment),
        ).fetchone()
        if found is not None:
            return False
        self._conn.execute(
            "INSERT INTO budget_events (id, org_id, client_id, box_id, budget_id, type, "
            "period_start, payload, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (budget_id, type, period_start) DO NOTHING",
            (
                f"be-{uuid.uuid4().hex}",
                budget.org,
                budget.client,
                budget.box,
                budget.id,
                kind,
                moment,
                json.dumps(payload),
                _utcnow(),
            ),
        )
        return True

    def budget_events(self, org: str, *, client: str | None = None) -> list[BudgetEvent]:
        """What `org`'s budgets did, oldest first. For a client, an org-wide budget's too."""
        query = "SELECT * FROM budget_events WHERE org_id = ?"
        params: tuple[str, ...] = (org,)
        if client is not None:
            query += " AND (client_id = ? OR client_id IS NULL)"
            params = (org, client)
        rows = self._conn.execute(f"{query} ORDER BY ts, id", params).fetchall()
        return [_budget_event_from_row(row) for row in rows]

    def get_budget_event(self, event_id: str) -> BudgetEvent | None:
        row = self._conn.execute("SELECT * FROM budget_events WHERE id = ?", (event_id,)).fetchone()
        return _budget_event_from_row(row) if row is not None else None

    def record_alert_failure(
        self, event: BudgetEvent, channel: str, payload: dict[str, Any]
    ) -> None:
        """On the timeline, that an alert about `event` never arrived. Once per channel."""
        self._conn.execute(
            "INSERT INTO budget_events (id, org_id, client_id, box_id, budget_id, type, "
            "period_start, payload, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (budget_id, type, period_start) DO NOTHING",
            (
                f"be-{uuid.uuid4().hex}",
                event.org,
                event.client,
                event.box,
                event.budget,
                f"alert_failed:{event.type}:{channel}",
                event.period_start,
                json.dumps(payload),
                _utcnow(),
            ),
        )

    # -- client reports (M16.4) ---------------------------------------------

    def report_settings(self, org: str, client: str) -> ReportSettings | None:
        row = self._conn.execute(
            "SELECT * FROM client_report_settings WHERE org_id = ? AND client_id = ?",
            (org, client),
        ).fetchone()
        if row is None:
            return None
        return ReportSettings(
            org=row["org_id"],
            client=row["client_id"],
            recipients=list(json.loads(row["recipients_json"])),
            auto_send_after_days=row["auto_send_after_days"],
            updated_at=row["updated_at"],
        )

    def set_report_settings(
        self,
        org: str,
        client: str,
        *,
        recipients: Sequence[str],
        auto_send_after_days: int | None,
    ) -> ReportSettings:
        """Replace where a client's report goes. Each address is checked here."""
        if self.get_client(org, client) is None:
            raise UnknownEntityError(f"no client {client!r} in org {org!r}")
        cleaned: list[str] = []
        for raw in recipients:
            email = normalize_email(str(raw))
            if email not in cleaned:
                cleaned.append(email)
        if len(cleaned) > REPORT_RECIPIENTS_MAX:
            raise ValueError(f"a report goes to at most {REPORT_RECIPIENTS_MAX} people")
        if auto_send_after_days is not None and not (
            isinstance(auto_send_after_days, int)
            and not isinstance(auto_send_after_days, bool)
            and 0 <= auto_send_after_days <= REPORT_AUTO_SEND_MAX_DAYS
        ):
            raise ValueError(
                f"a report sends itself 0 to {REPORT_AUTO_SEND_MAX_DAYS} days after its month, "
                "or never (null)"
            )
        self._conn.execute(
            "INSERT INTO client_report_settings "
            "(org_id, client_id, recipients_json, auto_send_after_days, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (org_id, client_id) DO UPDATE SET "
            "recipients_json = excluded.recipients_json, "
            "auto_send_after_days = excluded.auto_send_after_days, "
            "updated_at = excluded.updated_at",
            (org, client, json.dumps(cleaned), auto_send_after_days, _utcnow()),
        )
        found = self.report_settings(org, client)
        assert found is not None
        return found

    def client_report(self, org: str, client: str, period: str) -> ClientReport:
        """A client's report for `period`; a blank draft, version 0, if none is kept."""
        row = self._conn.execute(
            "SELECT * FROM client_reports WHERE org_id = ? AND client_id = ? AND period = ?",
            (org, client, period),
        ).fetchone()
        if row is None:
            return ClientReport(org, client, period, "", 0, "draft", None, None, None, None)
        return _client_report_from_row(row)

    def client_reports(self, org: str, period: str) -> list[ClientReport]:
        """Every client's report for `period` in `org`, blank drafts included."""
        return [self.client_report(org, c.id, period) for c in self.list_clients(org)]

    def write_report_note(
        self, org: str, client: str, period: str, *, note: str, version: int
    ) -> ClientReport:
        """Keep the agency's note, if nobody changed the report since `version`."""
        if self.get_client(org, client) is None:
            raise UnknownEntityError(f"no client {client!r} in org {org!r}")
        note = note.strip()
        if len(note) > REPORT_NOTE_MAX:
            raise ValueError(f"a note is at most {REPORT_NOTE_MAX} characters")
        if "\x00" in note:
            raise ValueError("a note contains a NUL byte")
        with self._conn.transaction(guard="client_reports"):
            current = self.client_report(org, client, period)
            if current.status == "sent":
                raise ReportConflictError(f"the {period} report was sent already")
            if current.version != version:
                raise ReportConflictError(
                    f"the {period} report changed since version {version}: "
                    f"it is at {current.version}"
                )
            now = _utcnow()
            self._conn.execute(
                "INSERT INTO client_reports "
                "(org_id, client_id, period, note, version, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'draft', ?) "
                "ON CONFLICT (org_id, client_id, period) DO UPDATE SET "
                "note = excluded.note, version = excluded.version, "
                "updated_at = excluded.updated_at",
                (org, client, period, note, version + 1, now),
            )
        return self.client_report(org, client, period)

    def mark_report_sent(
        self, org: str, client: str, period: str, *, by: str, version: int
    ) -> ClientReport:
        """Record a report's send, once: a second is a `ReportConflictError`.

        Recorded before the email goes, so two senders can't both send it. It
        goes to the people the client's settings name, which an owner set, and
        never to a list the sender brings; and only the `version` the sender
        read, so what is recorded as sent is what was rendered.
        """
        if self.get_client(org, client) is None:
            raise UnknownEntityError(f"no client {client!r} in org {org!r}")
        settings = self.report_settings(org, client)
        sent_to = list(settings.recipients) if settings is not None else []
        if not sent_to:
            raise ValueError("this client's report goes to nobody yet: an owner names who")
        with self._conn.transaction(guard="client_reports"):
            current = self.client_report(org, client, period)
            if current.status == "sent":
                raise ReportConflictError(f"the {period} report was sent already")
            if current.version != version:
                raise ReportConflictError(
                    f"the {period} report changed since version {version}: "
                    f"it is at {current.version}; read it again before sending"
                )
            now = _utcnow()
            self._conn.execute(
                "INSERT INTO client_reports "
                "(org_id, client_id, period, note, version, status, sent_at, sent_by, "
                "recipients_sent_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'sent', ?, ?, ?, ?) "
                "ON CONFLICT (org_id, client_id, period) DO UPDATE SET "
                "status = 'sent', sent_at = excluded.sent_at, sent_by = excluded.sent_by, "
                "recipients_sent_json = excluded.recipients_sent_json, "
                "updated_at = excluded.updated_at",
                (
                    org,
                    client,
                    period,
                    current.note,
                    current.version,
                    now,
                    by,
                    json.dumps(sent_to),
                    now,
                ),
            )
        return self.client_report(org, client, period)

    def unmark_report_sent(
        self, org: str, client: str, period: str, *, by: str, now: datetime | None = None
    ) -> ClientReport:
        """Back to a draft: the email a send recorded could not be handed over.

        Only by whoever recorded it, and only within `REPORT_UNDO_S` of that:
        the sender undoing its own failed attempt, never anyone reopening a
        report that went.
        """
        with self._conn.transaction(guard="client_reports"):
            current = self.client_report(org, client, period)
            if current.status != "sent" or current.sent_at is None:
                raise ReportConflictError(f"the {period} report was not sent")
            moment = now or datetime.now(UTC)
            age = (moment - datetime.fromisoformat(current.sent_at)).total_seconds()
            if current.sent_by != by or age > REPORT_UNDO_S:
                raise ReportConflictError(
                    f"the {period} report went: only its sender takes a failed send back, "
                    "within minutes"
                )
            self._conn.execute(
                "UPDATE client_reports SET status = 'draft', sent_at = NULL, sent_by = NULL, "
                "recipients_sent_json = NULL, updated_at = ? "
                "WHERE org_id = ? AND client_id = ? AND period = ?",
                (_utcnow(), org, client, period),
            )
        return self.client_report(org, client, period)

    def forget_reports_ready(self, org: str, period: str) -> None:
        """Take back `note_reports_ready`: the telling it recorded did not go."""
        self._conn.execute(
            "DELETE FROM report_notices WHERE org_id = ? AND period = ?", (org, period)
        )

    def note_reports_ready(self, org: str, period: str) -> bool:
        """Record that `org`'s owners were told `period`'s reports are ready.
        True the first time, False after: the telling happens once."""
        try:
            self._conn.execute(
                "INSERT INTO report_notices (org_id, period, sent_at) VALUES (?, ?, ?)",
                (org, period, _utcnow()),
            )
        except db.UniqueViolation:
            return False
        return True

    def org_branding(self, org: str) -> OrgBranding | None:
        """An org's accent and whether it has a logo; never the logo itself."""
        row = self._conn.execute(
            "SELECT org_id, accent, logo_type, updated_at FROM org_branding WHERE org_id = ?",
            (org,),
        ).fetchone()
        if row is None:
            return None
        return OrgBranding(
            org=row["org_id"],
            accent=row["accent"],
            logo_type=row["logo_type"],
            updated_at=row["updated_at"],
        )

    def org_logo(self, org: str) -> tuple[bytes, str] | None:
        """An org's logo and its type, or None."""
        import base64

        row = self._conn.execute(
            "SELECT logo_type, logo_b64 FROM org_branding WHERE org_id = ?", (org,)
        ).fetchone()
        if row is None or not row["logo_b64"] or not row["logo_type"]:
            return None
        return base64.b64decode(row["logo_b64"]), str(row["logo_type"])

    def set_org_branding(
        self,
        org: str,
        *,
        accent: str | None,
        logo: tuple[bytes, str] | None,
        keep_logo: bool = False,
    ) -> OrgBranding:
        """Replace an org's accent, and its logo unless `keep_logo`.

        Checked already (`flotta.branding`): this keeps what it is given.
        """
        import base64

        now = _utcnow()
        if keep_logo:
            self._conn.execute(
                "INSERT INTO org_branding (org_id, accent, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT (org_id) DO UPDATE SET accent = excluded.accent, "
                "updated_at = excluded.updated_at",
                (org, accent, now),
            )
        else:
            data, kind = logo if logo is not None else (None, None)
            encoded = base64.b64encode(data).decode("ascii") if data is not None else None
            self._conn.execute(
                "INSERT INTO org_branding (org_id, accent, logo_type, logo_b64, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (org_id) DO UPDATE SET "
                "accent = excluded.accent, logo_type = excluded.logo_type, "
                "logo_b64 = excluded.logo_b64, updated_at = excluded.updated_at",
                (org, accent, kind, encoded, now),
            )
        found = self.org_branding(org)
        assert found is not None
        return found

    def rename_org(self, org_id: str, name: str) -> Org:
        """An org's name, as its people and its clients read it. Its id never changes."""
        name = _tenant_name(name, kind="org")
        if self.get_org(org_id) is None:
            raise UnknownEntityError(f"no org {org_id!r}")
        self._conn.execute("UPDATE orgs SET name = ? WHERE id = ?", (name, org_id))
        org = self.get_org(org_id)
        assert org is not None
        return org

    # -- notification settings (FLOTTA-300) ----------------------------------

    def notification_settings(self, org: str) -> list[NotificationSetting]:
        """Every choice an owner of `org` made; an event with none keeps its default."""
        rows = self._conn.execute(
            "SELECT * FROM notification_settings WHERE org_id = ? ORDER BY event, channel",
            (org,),
        ).fetchall()
        return [_notification_setting_from_row(r) for r in rows]

    def notification_setting(
        self, org: str, event: str, channel: str
    ) -> NotificationSetting | None:
        row = self._conn.execute(
            "SELECT * FROM notification_settings WHERE org_id = ? AND event = ? AND channel = ?",
            (org, event, channel),
        ).fetchone()
        return _notification_setting_from_row(row) if row is not None else None

    def set_notification_settings(
        self, org: str, changes: list[tuple[str, str, bool, str]], *, by: str | None
    ) -> None:
        """Record several `(event, channel, enabled, audience)` choices, all or none."""
        now = _utcnow()
        with self._conn.transaction(guard="notification_settings"):
            for event, channel, enabled, audience in changes:
                self._conn.execute(
                    "INSERT INTO notification_settings "
                    "(org_id, event, channel, enabled, audience, updated_at, updated_by) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (org_id, event, channel) "
                    "DO UPDATE SET enabled = excluded.enabled, audience = excluded.audience, "
                    "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
                    (org, event, channel, 1 if enabled else 0, audience, now, by),
                )

    def pulls_to_notify(self, *, older_than: datetime) -> list[PullRequest]:
        """Agents' pull requests open, ready (not drafts) and unreviewed since
        before `older_than`, whose agency has not been emailed, oldest first, in
        every org (FLOTTA-300)."""
        rows = self._conn.execute(
            "SELECT * FROM pull_requests WHERE state = 'open' AND draft = 0 "
            "AND review_state IS NULL AND notified_at IS NULL AND reported_at <= ? "
            "ORDER BY reported_at, id",
            (_instant(older_than),),
        ).fetchall()
        return [_pull_from_row(r) for r in rows]

    def claim_pull_notice(self, pull_id: str, *, now: datetime) -> bool:
        """Mark `pull_id` as emailed, if nobody has: True for the one caller who sends."""
        taken = self._conn.execute(
            "UPDATE pull_requests SET notified_at = ? WHERE id = ? AND notified_at IS NULL "
            "RETURNING id",
            (_instant(now), pull_id),
        ).fetchone()
        return taken is not None

    def release_pull_notice(self, pull_id: str) -> None:
        """The email could not be sent: the next sweep may try again."""
        self._conn.execute("UPDATE pull_requests SET notified_at = NULL WHERE id = ?", (pull_id,))

    def requests_to_notify(self, *, older_than: datetime) -> list[WorkRequest]:
        """Requests waiting for the agency's decision since before `older_than`,
        whose agency has not been emailed, oldest first, in every org (FLOTTA-300)."""
        rows = self._conn.execute(
            "SELECT * FROM requests WHERE status = 'waiting' AND notified_at IS NULL "
            "AND created_at <= ? ORDER BY created_at, id",
            (_instant(older_than),),
        ).fetchall()
        return [_request_from_row(r) for r in rows]

    def claim_request_notice(self, request_id: str, *, now: datetime) -> bool:
        """Mark `request_id` as emailed, if nobody has: True for the one caller who sends."""
        taken = self._conn.execute(
            "UPDATE requests SET notified_at = ? WHERE id = ? AND notified_at IS NULL RETURNING id",
            (_instant(now), request_id),
        ).fetchone()
        return taken is not None

    def release_request_notice(self, request_id: str) -> None:
        """The email could not be sent: the next sweep may try again."""
        self._conn.execute("UPDATE requests SET notified_at = NULL WHERE id = ?", (request_id,))

    def org_alerts(self, org: str) -> OrgAlerts | None:
        row = self._conn.execute("SELECT * FROM org_alerts WHERE org_id = ?", (org,)).fetchone()
        return _org_alerts_from_row(row) if row is not None else None

    def set_org_alerts(
        self, org: str, *, alert_email: str | None, webhook_url: str | None, nonce: str | None
    ) -> OrgAlerts:
        """Replace where `org`'s alerts go, and move what a webhook is still trying to send.

        In the transaction `queue_budget_alerts` takes, so neither can miss the other.
        """
        now = _utcnow()
        with self._conn.transaction(guard="alert_deliveries"):
            self._conn.execute(
                "INSERT INTO org_alerts "
                "(org_id, alert_email, webhook_url, webhook_nonce, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (org_id) DO UPDATE SET "
                "alert_email = excluded.alert_email, webhook_url = excluded.webhook_url, "
                "webhook_nonce = excluded.webhook_nonce, updated_at = excluded.updated_at",
                (org, alert_email, webhook_url, nonce, now),
            )
            if webhook_url:
                self._move_queued_webhooks(org, webhook_url, now)
        found = self.org_alerts(org)
        assert found is not None
        return found

    def _move_queued_webhooks(self, org: str, url: str, now: str) -> None:
        """A row for `url` with all its tries, for each alert still being tried elsewhere.

        Fixing a wrong URL is what the retries wait for. A row of its own, since the old
        one says truly where it was going, and `url` may have one from being set before.
        """
        rows = self._conn.execute(
            "SELECT id, event_id FROM alert_deliveries WHERE org_id = ? AND channel = 'webhook' "
            "AND status = 'pending' AND target <> ?",
            (org, url),
        ).fetchall()
        for row in rows:
            self._conn.execute(
                "UPDATE alert_deliveries SET status = 'replaced', finished_at = ? WHERE id = ?",
                (now, row["id"]),
            )
            self._conn.execute(
                "INSERT INTO alert_deliveries (id, org_id, event_id, channel, target, status, "
                "next_attempt_at, created_at) VALUES (?, ?, ?, 'webhook', ?, 'pending', 0, ?) "
                "ON CONFLICT (event_id, channel, target) DO UPDATE SET status = 'pending', "
                "attempts = 0, next_attempt_at = 0, last_error = NULL, finished_at = NULL "
                "WHERE alert_deliveries.status = 'replaced'",
                (f"ad-{uuid.uuid4().hex}", org, row["event_id"], url, now),
            )

    def _alert_targets(self, org: str) -> list[tuple[str, str]]:
        settings = self.org_alerts(org)
        emails = []
        for member in self.members_of(org):
            user = self.get_user(member.user_id) if member.role == "owner" else None
            if user is not None:
                emails.append(user.email)
        if settings is not None and settings.alert_email:
            emails.append(settings.alert_email)
        targets = [("email", email) for email in dict.fromkeys(emails)]
        if settings is not None and settings.webhook_url:
            targets.append(("webhook", settings.webhook_url))
        return targets

    def queue_budget_alerts(self) -> int:
        """A delivery per place for each threshold not yet queued, with the mark that says so.

        In one transaction: a restart can't lose them, and two sweeps can't queue twice.
        """
        marks = ", ".join("?" for _ in ALERT_THRESHOLDS)
        now = _utcnow()
        queued = 0
        with self._conn.transaction(guard="alert_deliveries"):
            rows = self._conn.execute(
                f"SELECT id, org_id FROM budget_events WHERE alerts_queued_at IS NULL "
                f"AND type IN ({marks}) ORDER BY ts, id",
                ALERT_THRESHOLDS,
            ).fetchall()
            for row in rows:
                for channel, target in self._alert_targets(row["org_id"]):
                    self._conn.execute(
                        "INSERT INTO alert_deliveries (id, org_id, event_id, channel, target, "
                        "status, next_attempt_at, created_at) VALUES (?, ?, ?, ?, ?, 'pending', "
                        "0, ?) ON CONFLICT (event_id, channel, target) DO NOTHING",
                        (f"ad-{uuid.uuid4().hex}", row["org_id"], row["id"], channel, target, now),
                    )
                    queued += 1
                self._conn.execute(
                    "UPDATE budget_events SET alerts_queued_at = ? WHERE id = ?", (now, row["id"])
                )
        return queued

    def due_alert_deliveries(self, now: int, *, limit: int) -> list[AlertDelivery]:
        rows = self._conn.execute(
            "SELECT * FROM alert_deliveries WHERE status = 'pending' AND next_attempt_at <= ? "
            "ORDER BY next_attempt_at, id LIMIT ?",
            (now, limit),
        ).fetchall()
        return [_alert_delivery_from_row(row) for row in rows]

    def claim_alert_delivery(self, delivery: AlertDelivery, *, next_attempt_at: int) -> bool:
        """Take it for this try. False if someone else already has it."""
        taken = self._conn.execute(
            "UPDATE alert_deliveries SET next_attempt_at = ? WHERE id = ? AND status = 'pending' "
            "AND attempts = ? AND next_attempt_at = ? RETURNING id",
            (next_attempt_at, delivery.id, delivery.attempts, delivery.next_attempt_at),
        ).fetchone()
        return taken is not None

    def note_alert_failure(self, delivery_id: str, error: str) -> None:
        """A try that failed, with another to come at the time its claim set."""
        self._conn.execute(
            "UPDATE alert_deliveries SET attempts = attempts + 1, last_error = ? "
            "WHERE id = ? AND status = 'pending'",
            (error, delivery_id),
        )

    def finish_alert_delivery(self, delivery_id: str, *, status: str, error: str | None) -> bool:
        """False if it was replaced while this try was under way, which then says nothing."""
        finished = self._conn.execute(
            "UPDATE alert_deliveries SET status = ?, attempts = attempts + 1, last_error = ?, "
            "finished_at = ? WHERE id = ? AND status = 'pending' RETURNING id",
            (status, error, _utcnow(), delivery_id),
        ).fetchone()
        return finished is not None

    def alert_deliveries(self, org: str, *, limit: int = 50) -> list[AlertDelivery]:
        """`org`'s newest first."""
        rows = self._conn.execute(
            "SELECT * FROM alert_deliveries WHERE org_id = ? ORDER BY created_at DESC, id LIMIT ?",
            (org, limit),
        ).fetchall()
        return [_alert_delivery_from_row(row) for row in rows]

    def budgets_covering(self, box: Box) -> list[Budget]:
        """Every budget a call by `box` counts against: its org's, client's and own.

        A box budget always names its client, so "this client, no box" and "this
        client, this box" are the only client-level rows that match.
        """
        rows = self._conn.execute(
            "SELECT * FROM budgets WHERE org_id = ? AND (client_id IS NULL OR "
            "(client_id = ? AND (box_id IS NULL OR box_id = ?))) ORDER BY id",
            (box.org, box.client, box.id),
        ).fetchall()
        return [self._budget_from(row) for row in rows]

    def connect_github(
        self,
        installation_id: str,
        *,
        org: str,
        client: str | None,
        account: str,
        account_type: str,
        connected_by: str,
        connected_login: str | None = None,
        connected_user_id: str | None = None,
        connected_name: str | None = None,
    ) -> GitHubInstallation:
        """Record whose an installation is. Idempotent for the same scope.

        `GitHubAlreadyConnectedError` for any other: an installation belongs to
        one tenant at a time. Which one is not said, since the caller may be
        someone trying ids.

        The caller has already had GitHub confirm this person owns the account;
        see `flotta.github_app`. Who they are on GitHub (`connected_login`,
        `connected_user_id`, `connected_name`) is kept so the account's agents
        can commit as them (FLOTTA-105), and **the latest proof wins**: a scope
        connected again by somebody else names that person, the one GitHub has
        most recently vouched for, as the author for every box created from
        then on. A box that already exists keeps the name in its machine env.

        It also replaces any other installation this org recorded for that
        account. GitHub keeps one installation of an App per account, so with this
        one confirmed the older id is gone, and left here it would keep being
        chosen for the account's repositories. Another org's row is left alone:
        it is theirs, and their agents are refused by GitHub either way.
        """
        with self._conn.transaction(guard="github_installations"):
            self._conn.execute(
                "INSERT INTO github_installations "
                "(installation_id, org, client, account, account_type, connected_by, "
                "connected_at, connected_login, connected_user_id, connected_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (installation_id) DO NOTHING",
                (
                    installation_id,
                    org,
                    client,
                    account.lower(),
                    account_type,
                    connected_by,
                    _utcnow(),
                    connected_login,
                    connected_user_id,
                    connected_name,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM github_installations WHERE installation_id = ?", (installation_id,)
            ).fetchone()
            assert row is not None
            held = _installation_from_row(row)
            if (held.org, held.client) != (org, client):
                raise GitHubAlreadyConnectedError(
                    f"that GitHub account's installation is already connected elsewhere "
                    f"(installation {installation_id})"
                )
            if (
                connected_login
                and connected_user_id
                and (
                    held.connected_login != connected_login
                    or held.connected_user_id != connected_user_id
                    or held.connected_name != connected_name
                )
            ):
                self._conn.execute(
                    "UPDATE github_installations SET connected_by = ?, connected_login = ?, "
                    "connected_user_id = ?, connected_name = ? WHERE installation_id = ?",
                    (
                        connected_by,
                        connected_login,
                        connected_user_id,
                        connected_name,
                        installation_id,
                    ),
                )
                held = replace(
                    held,
                    connected_by=connected_by,
                    connected_login=connected_login,
                    connected_user_id=connected_user_id,
                    connected_name=connected_name,
                )
            self._conn.execute(
                "DELETE FROM github_installations "
                "WHERE org = ? AND account = ? AND installation_id <> ?",
                (org, held.account, installation_id),
            )
        return held

    def disconnect_github(self, org: str, installation_id: str) -> bool:
        """Forget an org's installation. Returns whether it was theirs to forget."""
        had = self.github_installation(org, installation_id) is not None
        self._conn.execute(
            "DELETE FROM github_installations WHERE org = ? AND installation_id = ?",
            (org, installation_id),
        )
        return had

    def github_installation(self, org: str, installation_id: str) -> GitHubInstallation | None:
        """One of `org`'s installations. Another org's is the `None` of no such one."""
        row = self._conn.execute(
            "SELECT * FROM github_installations WHERE org = ? AND installation_id = ?",
            (org, installation_id),
        ).fetchone()
        return _installation_from_row(row) if row else None

    def github_installations(self, org: str) -> list[GitHubInstallation]:
        """Everything `org` has connected, whichever client it is for."""
        rows = self._conn.execute(
            "SELECT * FROM github_installations WHERE org = ? "
            "ORDER BY connected_at, installation_id",
            (org,),
        ).fetchall()
        return [_installation_from_row(r) for r in rows]

    def github_installations_for(self, org: str, client: str) -> list[GitHubInstallation]:
        """What a client's agents may use: its own first, then the org's.

        Never another client's. That is the whole of a client's own GitHub: a
        client's repositories are reachable only by that client's agents.
        """
        rows = self._conn.execute(
            "SELECT * FROM github_installations WHERE org = ? AND (client = ? OR client IS NULL) "
            "ORDER BY client IS NULL, connected_at, installation_id",
            (org, client),
        ).fetchall()
        return [_installation_from_row(r) for r in rows]

    def github_installation_for(
        self, org: str, client: str, repo: str
    ) -> GitHubInstallation | None:
        """The installation to ask for a token for `repo`: the one on its owner's account."""
        owner = normalise_repo(repo).split("/")[0]
        for installation in self.github_installations_for(org, client):
            if installation.account == owner:
                return installation
        return None

    # -- colleagues ------------------------------------------------------

    def block_peer(self, box_id: str, peer_id: str) -> bool:
        """Stop a box asking one agent. Idempotent, directed.

        Returns whether this changed anything. Both ids are checked to exist:
        a block naming a box that was never created is a typo that would sit
        in the table looking authoritative.
        """
        self._require("box", box_id)
        self._require("box", peer_id)
        if box_id == peer_id:
            raise ValueError("an agent never asks itself, so there is nothing to block")
        had = peer_id in self.blocked_peers_for_box(box_id)
        self._conn.execute(
            "INSERT OR REPLACE INTO box_peer_blocks (box_id, peer_id, blocked_at) VALUES (?, ?, ?)"
            if not self.is_postgres
            else "INSERT INTO box_peer_blocks (box_id, peer_id, blocked_at) VALUES (?, ?, ?) "
            "ON CONFLICT (box_id, peer_id) DO UPDATE SET blocked_at = EXCLUDED.blocked_at",
            (box_id, peer_id, _utcnow()),
        )
        return not had

    def allow_peer(self, box_id: str, peer_id: str) -> bool:
        """Lift a block. Returns whether there was one."""
        had = peer_id in self.blocked_peers_for_box(box_id)
        self._conn.execute(
            "DELETE FROM box_peer_blocks WHERE box_id = ? AND peer_id = ?", (box_id, peer_id)
        )
        return had

    def blocked_peers_for_box(self, box_id: str) -> list[str]:
        """The agents this box may not ask, as ids, by name.

        Destroyed agents are left out. The block outlives the machine, but an
        agent that no longer exists is not somebody to list. So is an agent in
        another client, for the reason `peers_for_box` gives.
        """
        rows = self._conn.execute(
            "SELECT k.peer_id FROM box_peer_blocks k "
            "JOIN boxes me ON me.id = k.box_id JOIN boxes b ON b.id = k.peer_id "
            "WHERE k.box_id = ? AND b.destroyed_at IS NULL "
            "AND b.org_id = me.org_id AND b.client_id = me.client_id ORDER BY b.name",
            (box_id,),
        )
        return [str(r["peer_id"]) for r in rows]

    def peers_for_box(self, box_id: str) -> list[str]:
        """Every agent this box may ask, as ids, by name.

        Everyone who can be reached, minus itself and minus the blocks. "Can be
        reached" is `running` or `stopped` — the door wakes a sleeping agent,
        which is most of them most of the time. An agent still being built has
        no machine to answer, and a destroyed one has nothing at all.

        **Everyone in the same client, and nobody outside it** (M11): an
        agency's agents for one customer do not know another customer's exist,
        and no block is needed to keep them apart.
        """
        rows = self._conn.execute(
            "SELECT b.id FROM boxes b JOIN boxes me ON me.id = ? "
            "WHERE b.id <> me.id AND b.status IN ('running', 'stopped') "
            "AND b.org_id = me.org_id AND b.client_id = me.client_id "
            "AND b.id NOT IN (SELECT peer_id FROM box_peer_blocks WHERE box_id = me.id) "
            "ORDER BY b.name",
            (box_id,),
        )
        return [str(r["id"]) for r in rows]

    def may_message(self, box_id: str, peer_id: str) -> bool:
        """Whether a box may ask an agent. The question the relay asks."""
        return peer_id in self.peers_for_box(box_id)

    def count_live_workspaces(self) -> int:
        """How many workspaces are in a non-terminal state."""
        return len(self._live_workspace_ids())

    def _live_workspace_ids(self) -> list[str]:
        live = WORKSPACE_STATUSES - WORKSPACE_TERMINAL
        placeholders = ",".join("?" * len(live))
        return [
            r["id"]
            for r in self._conn.execute(
                f"SELECT id FROM workspaces WHERE status IN ({placeholders}) ORDER BY created_at",
                tuple(sorted(live)),
            ).fetchall()
        ]

    # -- tasks -------------------------------------------------------------

    def create_task(
        self,
        box_id: str,
        prompt: str,
        *,
        workspace_id: str | None = None,
        task_id: str | None = None,
        max_live: int | None = None,
    ) -> Task:
        """Insert a task against ``box_id`` in status ``pending``.

        ``pending`` rather than ``running`` because the box may be stopped: the
        gap between "this work exists" and "something is doing it" is real once
        boxes sleep, and naming it is cheaper than inferring it later.

        ``max_live`` refuses the insert when that many tasks are already
        non-terminal. v0.1 capped worker *creation*; boxes are uncapped now, so
        the guard lands here — a live task is a machine actually doing
        something, which is what costs money. The count and the insert share
        one transaction for the same reason as `create_workspace`: checking
        first and inserting after races.
        """
        tid = task_id or f"t-{uuid.uuid4().hex[:12]}"
        with self._conn.transaction(guard="tasks"):
            if workspace_id is not None:
                self._require_workspace_of(box_id, workspace_id)
            if max_live is not None:
                live = self._live_task_ids()
                if len(live) >= max_live:
                    raise ConcurrencyLimitError(max_live, live, noun="task")
            box = self._get_box_or_raise(box_id)
            self._conn.execute(
                """
                INSERT INTO tasks
                    (id, box_id, workspace_id, prompt, status, created_at, org_id, client_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tid, box_id, workspace_id, prompt, "pending", _utcnow(), box.org, box.client),
            )
        return self._get_task_or_raise(tid)

    def update_task_status(
        self,
        task_id: str,
        status: str,
        *,
        result: dict[str, Any] | None = None,
        cost_estimate: float | None = None,
        workspace_id: str | None = None,
    ) -> Task:
        """Move a task to ``status``, validating the transition.

        ``result`` and ``cost_estimate`` are set when provided (they arrive
        with a status change in practice). ``finished_at`` is stamped on
        entering a terminal result. ``result`` carries the shard aggregate
        when there was fan-out — the reason shards need no table of their own.

        Not a run's: those move by `start_run`, which checks the box is free,
        and `finish_run`, which records what the run did.
        """
        _check_status("task", status)
        with self._conn.transaction(guard="tasks"):
            current = self._get_task_or_raise(task_id)
            if self.get_run(task_id) is not None:
                raise ValueError(f"{task_id!r} is a run; it moves by start_run and finish_run")
            _check_transition("task", task_id, current.status, status)
            if workspace_id is not None:
                self._require_workspace_of(current.box_id, workspace_id)
            finished_at = current.finished_at
            if finished_at is None and status in TASK_TERMINAL:
                finished_at = _utcnow()
            # Stamped when the work actually begins, not when it was asked for.
            # A task that fails straight out of `pending` never started, and
            # leaving this NULL is what tells the cost and deadline code that
            # nothing ran and nothing is stranded.
            started_at = current.started_at
            if started_at is None and status == "running":
                started_at = _utcnow()
            self._conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    result_json = COALESCE(?, result_json),
                    cost_estimate = COALESCE(?, cost_estimate),
                    workspace_id = COALESCE(?, workspace_id),
                    started_at = ?,
                    finished_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    json.dumps(result) if result is not None else None,
                    cost_estimate,
                    workspace_id,
                    started_at,
                    finished_at,
                    task_id,
                ),
            )
        return self._get_task_or_raise(task_id)

    def get_task(self, task_id: str) -> Task | None:
        row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task_from_row(row) if row else None

    def list_tasks(self, *, box_id: str | None = None, status: str | None = None) -> list[Task]:
        """Tasks, newest first; optionally scoped to a box and/or a status."""
        clauses: list[str] = []
        params: list[Any] = []
        if box_id is not None:
            clauses.append("box_id = ?")
            params.append(box_id)
        if status is not None:
            _check_status("task", status)
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM tasks {where} ORDER BY created_at DESC, id DESC", tuple(params)
        ).fetchall()
        return [_task_from_row(r) for r in rows]

    def count_live_tasks(self) -> int:
        """How many tasks are in a non-terminal state."""
        return len(self._live_task_ids())

    def _live_task_ids(self) -> list[str]:
        live = TASK_STATUSES - TASK_TERMINAL
        placeholders = ",".join("?" * len(live))
        return [
            r["id"]
            for r in self._conn.execute(
                f"SELECT id FROM tasks WHERE status IN ({placeholders}) ORDER BY created_at",
                tuple(sorted(live)),
            ).fetchall()
        ]

    # -- runs (M14, D23: a run is a row of `tasks`) ---------------------------

    def create_run(
        self,
        box_id: str,
        prompt: str,
        *,
        trigger_kind: str,
        trigger_id: str | None = None,
        input: Any = None,
        run_id: str | None = None,
        now: datetime | None = None,
    ) -> Run:
        """Ask `box_id` for a piece of work. It waits in `pending` until
        `start_run`: the box may be asleep, or doing another run.

        `prompt` is what the agent is told and `input` what it was told about,
        such as a webhook's body, at most `flotta.runs.MAX_INPUT` characters of
        JSON. Whose run it is comes from the box's row.
        """
        check_trigger_kind(trigger_kind)
        encoded = None if input is None else json.dumps(input)
        if encoded is not None:
            check_input_size(encoded)
        rid = run_id or f"t-{uuid.uuid4().hex[:12]}"
        with self._conn.transaction(guard="tasks"):
            box = self._get_box_or_raise(box_id)
            if box.status in BOX_TERMINAL:
                raise UnknownEntityError(f"box {box_id!r} has been destroyed")
            self._conn.execute(
                "INSERT INTO tasks (id, box_id, prompt, status, created_at, org_id, client_id, "
                "trigger_kind, trigger_id, input_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rid,
                    box.id,
                    prompt,
                    "pending",
                    _instant(now) if now else _utcnow(),
                    box.org,
                    box.client,
                    trigger_kind,
                    trigger_id,
                    encoded,
                ),
            )
        return self._get_run_or_raise(rid)

    def start_run(self, run_id: str, *, now: datetime | None = None) -> Run:
        """`pending` → `running`, unless its box is already doing another run.

        The check and the move share one guarded transaction, because two
        deliverers reading "nothing running" and both starting is the race the
        guard exists for (`test_store_postgres.py`).
        """
        with self._conn.transaction(guard="tasks"):
            current = self._get_run_or_raise(run_id)
            _check_transition("task", run_id, current.status, "running")
            busy = self._conn.execute(
                "SELECT id FROM tasks WHERE box_id = ? AND status = 'running' AND id <> ?",
                (current.box_id, run_id),
            ).fetchone()
            if busy is not None:
                raise BoxBusyError(current.box_id, busy["id"])
            self._conn.execute(
                "UPDATE tasks SET status = 'running', started_at = ? WHERE id = ?",
                (_instant(now) if now else _utcnow(), run_id),
            )
        return self._get_run_or_raise(run_id)

    def finish_run(
        self,
        run_id: str,
        status: str,
        *,
        output: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        approval_count: int | None = None,
        error_class: str | None = None,
        now: datetime | None = None,
    ) -> Run:
        """End a run with `status`, one of the terminal ones, and what it did.

        Steps are capped (`flotta.runs.cap_steps`) and the output clipped, so a
        loop that runs a thousand tools makes a row someone can still read.

        What the run was still asking a person is closed with it (FLOTTA-200),
        however it ended: by its door, its delivery, its agent's sleep, a
        reap or a teardown. A question its run can no longer hear an answer
        to must not go on waiting on the agency's Requests and Home.
        """
        if status not in TASK_TERMINAL:
            raise ValueError(f"a run's ending is one of {sorted(TASK_TERMINAL)}, got {status!r}")
        with self._conn.transaction(guard="tasks"):
            current = self._get_run_or_raise(run_id)
            _check_transition("task", run_id, current.status, status)
            self._conn.execute(
                "UPDATE tasks SET status = ?, finished_at = ?, "
                "output_json = COALESCE(?, output_json), steps_json = COALESCE(?, steps_json), "
                "approval_count = COALESCE(?, approval_count), "
                "error_class = COALESCE(?, error_class) WHERE id = ?",
                (
                    status,
                    _instant(now) if now else _utcnow(),
                    None if output is None else json.dumps(clip_text(output, MAX_OUTPUT)),
                    None if steps is None else json.dumps(cap_steps(steps)),
                    approval_count,
                    error_class,
                    run_id,
                ),
            )
        self.expire_approvals(run_id, now=now)
        if current.trigger_kind != "chat":
            # A run waits for its handoff (FLOTTA-213), so one still open when
            # it ends was never answered and has nothing left to continue. A
            # conversation's turn ends as the agent hands over: its handoff is
            # for whoever reads the conversation, and stays.
            self.expire_handoffs(run_id, now=now)
        ended = self._get_run_or_raise(run_id)
        if ended.trigger_kind == "request":
            # Its request was asked in a conversation: say how the work went
            # there (FLOTTA-275). Here, because every way a run ends comes here.
            from flotta import notices

            notices.request_work_ended(self, ended)
        return ended

    def open_chat_run(
        self,
        box_id: str,
        prompt: str,
        *,
        input: Any = None,
        started_at: datetime | None = None,
        now: datetime | None = None,
    ) -> Run:
        """A person's turn in a conversation, as a run already `running` (M14.6).

        Made and started in one guarded transaction: a `chat` run is never
        `pending`, so the run loop never sees one to deliver, and a box doing
        another run refuses it with `BoxBusyError`, as `start_run` would. That
        keeps a model call to one run (`_run_for_call`), and is why the door
        records a turn only when nothing else is going on that agent.

        **It starts when the door heard it start** (`started_at`), not when
        this is called: the door sends it off the conversation, so it lands
        after the agent's first model call may have. What a turn cost is read
        from its times, not from the run a call was given when it was written
        (`run_cost`), so that call still counts.
        """
        encoded = None if input is None else json.dumps(input)
        if encoded is not None:
            check_input_size(encoded)
        rid = f"t-{uuid.uuid4().hex[:12]}"
        began = started_at or now or datetime.now(UTC)
        moment = _instant(began)
        with self._conn.transaction(guard="tasks"):
            box = self._get_box_or_raise(box_id)
            if box.status in BOX_TERMINAL:
                raise UnknownEntityError(f"box {box_id!r} has been destroyed")
            busy = self._conn.execute(
                "SELECT id FROM tasks WHERE box_id = ? AND status = 'running'", (box.id,)
            ).fetchone()
            if busy is not None:
                raise BoxBusyError(box.id, busy["id"])
            self._conn.execute(
                "INSERT INTO tasks (id, box_id, prompt, status, created_at, started_at, org_id, "
                "client_id, trigger_kind, input_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rid,
                    box.id,
                    clip_text(prompt, MAX_CHAT_PROMPT),
                    "running",
                    moment,
                    moment,
                    box.org,
                    box.client,
                    "chat",
                    encoded,
                ),
            )
        return self._get_run_or_raise(rid)

    def finish_chat_run(
        self,
        run_id: str,
        box_id: str,
        status: str,
        *,
        output: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        approval_count: int | None = None,
        error_class: str | None = None,
        now: datetime | None = None,
    ) -> Run:
        """End `box_id`'s chat run `run_id` with its steps (M14.6).

        Only a `chat` run of that box, still `running`: the door names the box
        whose socket it heard, and a run of any other box, or one the control
        plane delivers, is `UnknownEntityError` to it.
        """
        self.chat_run_of(run_id, box_id)
        # The turn is over, and the box denied on its way out whatever it was
        # still asking: the rows say the same (FLOTTA-166).
        self.expire_approvals(run_id, now=now)
        return self.finish_run(
            run_id,
            status,
            output=output,
            steps=steps,
            approval_count=approval_count,
            error_class=error_class,
            now=now,
        )

    def get_run(self, run_id: str) -> Run | None:
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND trigger_kind IS NOT NULL", (run_id,)
        ).fetchone()
        return _run_from_row(row) if row else None

    def live_run(self, box_id: str) -> Run | None:
        """The run `box_id` is doing now, if any. There is at most one."""
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE box_id = ? AND status = 'running' "
            "AND trigger_kind IS NOT NULL ORDER BY started_at DESC, id DESC LIMIT 1",
            (box_id,),
        ).fetchone()
        return _run_from_row(row) if row else None

    def queued_runs(
        self, *, limit: int = 200, skip_boxes: list[str] | tuple[str, ...] = ()
    ) -> list[Run]:
        """The delivery queue: each agent's oldest waiting run, oldest first.

        One per agent, because an agent does its runs in turn: a flat window
        over every pending run would be filled by one agent with a long queue,
        and no other agent would ever be offered work. `skip_boxes` are the
        agents already busy.
        """
        skip = ""
        params: list[Any] = []
        if skip_boxes:
            skip = f"AND t.box_id NOT IN ({','.join('?' * len(skip_boxes))}) "
            params.extend(skip_boxes)
        params.append(max(0, limit))
        rows = self._conn.execute(
            "SELECT * FROM tasks t WHERE t.status = 'pending' AND t.trigger_kind IS NOT NULL "
            + skip
            + "AND t.id = (SELECT h.id FROM tasks h WHERE h.box_id = t.box_id "
            "AND h.status = 'pending' AND h.trigger_kind IS NOT NULL "
            "ORDER BY h.created_at, h.id LIMIT 1) "
            "ORDER BY t.created_at, t.id LIMIT ?",
            params,
        ).fetchall()
        return [_run_from_row(r) for r in rows]

    def list_runs(
        self,
        *,
        org: str,
        client: str | None = None,
        box: str | None = None,
        since: datetime | None = None,
        statuses: Sequence[str] | None = None,
        limit: int = 50,
        exclude_kinds: Sequence[str] = (),
    ) -> list[Run]:
        """`org`'s runs, newest first. `org` is always required, as in `spend`:
        a client's id is only unique within its org, and a box filter must not
        reach past it. `statuses` keeps only the runs in one of them, so a
        reader counting failures is not capped by the runs that went well."""
        where = ["org_id = ?", "trigger_kind IS NOT NULL"]
        params: list[Any] = [org]
        if exclude_kinds:
            # `exclude_kinds`: a client's viewer reads no one's conversations (D29).
            where.append(f"trigger_kind NOT IN ({','.join('?' * len(exclude_kinds))})")
            params.extend(exclude_kinds)
        if statuses is not None:
            unknown = sorted(set(statuses) - TASK_STATUSES)
            if unknown:
                raise ValueError(f"no run status {unknown[0]!r}")
            if not statuses:
                return []
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            params.extend(statuses)
        if client is not None:
            where.append("client_id = ?")
            params.append(client)
        if box is not None:
            where.append("box_id = ?")
            params.append(box)
        if since is not None:
            where.append("created_at >= ?")
            params.append(_instant(since))
        params.append(max(0, limit))
        rows = self._conn.execute(
            f"SELECT * FROM tasks WHERE {' AND '.join(where)} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
        return [_run_from_row(r) for r in rows]

    def run_cost(self, run_id: str) -> RunCost:
        """What `run_id`'s model calls cost, summed from `usage` (`run_costs`)."""
        run = self._get_run_or_raise(run_id)
        return self.run_costs([run])[run.id]

    def run_costs(self, runs: Sequence[Run]) -> dict[str, RunCost]:
        """What each of `runs` cost, by run id, in a few reads however many.

        Only each run's own box's rows: `record_usage` already refuses a run id
        from another box, and this holds even for a row written before it did.

        A delivered run's calls are the rows given its id, summed together for
        every such run in one query. **A conversation's turn is read by its
        times** (M14.6): the calls of its box that began while the turn went
        on, as the door heard it, and that no delivered run was given. The door
        records a turn off the conversation, so a call can be written before
        the turn's run exists, or given the turn before while that one's end
        was still on its way. The ledger is never rewritten for it
        (`test_usage.py`); this reads it, once per box from its earliest turn
        here, rather than once per turn (flotta #196's review: a page of turns
        reread the same later history for each one).
        """
        costs: dict[str, RunCost] = {}
        delivered = [r for r in runs if r.trigger_kind != "chat"]
        turns: dict[str, list[Run]] = {}
        for r in runs:
            if r.trigger_kind == "chat":
                turns.setdefault(r.box_id, []).append(r)
        for i in range(0, len(delivered), _IN_CHUNK):
            chunk = delivered[i : i + _IN_CHUNK]
            rows = self._conn.execute(
                "SELECT run_id, box_id, COALESCE(SUM(cost_eur_nano), 0) AS eur_nano, "
                "COUNT(*) - COUNT(cost_eur_nano) AS unpriced, COUNT(*) AS calls, "
                "COALESCE(SUM(tokens_in), 0) AS tokens_in, "
                "COALESCE(SUM(tokens_out), 0) AS tokens_out FROM usage "
                f"WHERE kind = 'model' AND run_id IN ({','.join('?' * len(chunk))}) "
                "GROUP BY run_id, box_id",
                [r.id for r in chunk],
            ).fetchall()
            summed = {(row["run_id"], row["box_id"]): row for row in rows}
            for r in chunk:
                row = summed.get((r.id, r.box_id))
                costs[r.id] = (
                    RunCost(
                        eur_nano=int(row["eur_nano"]),
                        unpriced=int(row["unpriced"]),
                        calls=int(row["calls"]),
                        tokens_in=int(row["tokens_in"]),
                        tokens_out=int(row["tokens_out"]),
                    )
                    if row
                    else _NO_COST
                )
        for box_id, box_turns in turns.items():
            costs.update(self._turn_costs(box_id, box_turns))
        return costs

    def _turn_costs(self, box_id: str, turns: list[Run]) -> dict[str, RunCost]:
        """`turns` of `box_id`, each with the calls that began inside it.

        One read of the box's calls from its earliest turn's start. Each call
        then finds its turns by bisecting the turns' starts and walking back
        while some earlier turn could still have been going: `reach[j]` is the
        latest end among the first j + 1 turns, so once it is before the call's
        start, no earlier turn holds it. Turns of two conversations can
        overlap, and a call inside both counts in both, as one turn read alone
        would count it.
        """
        costs = {t.id: _NO_COST for t in turns}
        timed = sorted(
            (
                (
                    datetime.fromisoformat(t.started_at),
                    datetime.fromisoformat(t.finished_at) if t.finished_at else None,
                    t.id,
                )
                for t in turns
                if t.started_at is not None
            ),
            key=lambda w: w[0],
        )
        if not timed:
            return costs
        starts = [w[0] for w in timed]
        reach: list[datetime | None] = []
        for _, end, _ in timed:
            prev = reach[-1] if reach else end
            reach.append(None if end is None or prev is None else max(prev, end))
        rows = self._conn.execute(
            "SELECT u.at, u.latency_ms, u.cost_eur_nano, u.tokens_in, u.tokens_out "
            "FROM usage u LEFT JOIN tasks t ON t.id = u.run_id "
            "WHERE u.box_id = ? AND u.kind = 'model' AND u.at >= ? "
            "AND (t.id IS NULL OR t.trigger_kind IS NULL OR t.trigger_kind = 'chat')",
            (box_id, _instant(starts[0])),
        ).fetchall()
        sums: dict[str, list[int]] = {}
        for r in rows:
            start = datetime.fromisoformat(r["at"]) - timedelta(
                milliseconds=max(0, r["latency_ms"] or 0)
            )
            j = bisect.bisect_right(starts, start) - 1
            while j >= 0 and (reach[j] is None or reach[j] >= start):
                _, end, run_id = timed[j]
                if end is None or start <= end:
                    s = sums.setdefault(run_id, [0, 0, 0, 0, 0])
                    s[0] += int(r["cost_eur_nano"] or 0)
                    s[1] += 1 if r["cost_eur_nano"] is None else 0
                    s[2] += 1
                    s[3] += int(r["tokens_in"] or 0)
                    s[4] += int(r["tokens_out"] or 0)
                j -= 1
        for run_id, (eur, unpriced, calls, t_in, t_out) in sums.items():
            costs[run_id] = RunCost(
                eur_nano=eur, unpriced=unpriced, calls=calls, tokens_in=t_in, tokens_out=t_out
            )
        return costs

    def _run_for_call(self, box_id: str, named: str | None, started: datetime) -> str | None:
        """Which run a model call from `box_id` that began at `started` was part of.

        A run the box named (`X-Flotta-Run`) counts only if it is the box's own:
        the box's agent has root and can send any header. Otherwise it is the
        run the box was doing when the call began, which may have finished by
        the time the call's row is written. A conversation's call while a run
        is going counts against the run: one live run per box keeps this to one
        answer, and a box that talks and runs at once is rare enough to say so
        here rather than to split.
        """
        if named is not None:
            own = self._conn.execute(
                "SELECT id FROM tasks WHERE id = ? AND box_id = ? AND trigger_kind IS NOT NULL",
                (named, box_id),
            ).fetchone()
            if own is not None:
                return named
        moment = _instant(started)
        row = self._conn.execute(
            "SELECT id FROM tasks WHERE box_id = ? AND trigger_kind IS NOT NULL "
            "AND started_at IS NOT NULL AND started_at <= ? "
            "AND (finished_at IS NULL OR finished_at >= ?) "
            "ORDER BY started_at DESC LIMIT 1",
            (box_id, moment, moment),
        ).fetchone()
        return row["id"] if row else None

    def was_working(self, box_id: str, at: datetime) -> bool:
        """Whether `box_id` was doing a run, a conversation's turn included, at `at`."""
        return self._run_for_call(box_id, None, at) is not None

    # -- pull requests (FLOTTA-171) -------------------------------------------

    def record_pull_request(
        self,
        box_id: str,
        *,
        repo: str,
        number: int,
        url: str,
        title: str,
        author_login: str | None,
        head_ref: str | None,
        base_ref: str | None,
        state: str,
        draft: bool,
        opened_at: str,
        merged_at: str | None = None,
        merged_by: str | None = None,
        closed_at: str | None = None,
        merge_sha: str | None = None,
        now: datetime | None = None,
    ) -> tuple[PullRequest, bool]:
        """The pull request `box_id` opened, made if it is new; and whether it was.

        Reported twice by its own agent is the same row, not an error: `gh` runs
        the report after every `gh pr create`, and a retry is the same PR. One
        reported by a *different* agent is refused, since a PR is one agent's.
        Whose it is comes from the box's row. Feedback already on the PR when
        it is reported counts as seen: the agent is answering a review, not
        being sent the history of one. The run the box was doing as it reported
        (a conversation's turn counts) is kept, so a request finds its PRs.
        """
        if state not in PULL_STATES:
            raise ValueError(f"a pull request is {sorted(PULL_STATES)}, not {state!r}")
        repo = normalise_repo(repo)
        reported = _instant(now) if now else _utcnow()
        with self._conn.transaction(guard="pull_requests"):
            box = self._get_box_or_raise(box_id)
            row = self._conn.execute(
                "SELECT * FROM pull_requests WHERE repo = ? AND number = ?", (repo, number)
            ).fetchone()
            if row is not None:
                existing = _pull_from_row(row)
                if existing.box_id != box.id:
                    raise ValueError(
                        f"{repo}#{number} was reported by another agent; a pull request is one "
                        "agent's"
                    )
                return existing, False
            if box.status in BOX_TERMINAL:
                raise UnknownEntityError(f"box {box_id!r} has been destroyed")
            pull_id = f"pr-{uuid.uuid4().hex[:12]}"
            run_id = self._run_for_call(box.id, None, datetime.fromisoformat(reported))
            self._conn.execute(
                "INSERT INTO pull_requests (id, box_id, org_id, client_id, repo, number, url, "
                "title, author_login, head_ref, base_ref, state, draft, opened_at, merged_at, "
                "merged_by, closed_at, reported_at, feedback_seen_at, merge_sha, run_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pull_id,
                    box.id,
                    box.org,
                    box.client,
                    repo,
                    number,
                    url,
                    title,
                    author_login,
                    head_ref,
                    base_ref,
                    state,
                    1 if draft else 0,
                    opened_at,
                    merged_at,
                    merged_by,
                    closed_at,
                    reported,
                    reported,
                    merge_sha,
                    run_id,
                ),
            )
        found = self.get_pull_request(pull_id)
        assert found is not None
        return found, True

    def get_pull_request(self, pull_id: str) -> PullRequest | None:
        row = self._conn.execute("SELECT * FROM pull_requests WHERE id = ?", (pull_id,)).fetchone()
        return _pull_from_row(row) if row else None

    def update_pull_request(self, pull_id: str, **fields: Any) -> PullRequest:
        """Change what GitHub, or a follow-up, says has changed. Unknown fields refused."""
        unknown = set(fields) - _PULL_FIELDS
        if unknown:
            raise ValueError(f"a pull request has no field {sorted(unknown)[0]!r} to change")
        if "state" in fields and fields["state"] not in PULL_STATES:
            raise ValueError(f"a pull request is {sorted(PULL_STATES)}, not {fields['state']!r}")
        deploy = fields.get("deploy_state")
        if deploy is not None and deploy not in DEPLOY_STATES:
            raise ValueError(f"a deployment is {sorted(DEPLOY_STATES)} or none, not {deploy!r}")
        review = fields.get("review_state")
        if review is not None and review not in REVIEW_STATES:
            raise ValueError(f"a review is {sorted(REVIEW_STATES)} or none, not {review!r}")
        if "draft" in fields:
            fields["draft"] = 1 if fields["draft"] else 0
        if "deploy_production" in fields:
            fields["deploy_production"] = 1 if fields["deploy_production"] else 0
        if fields:
            names = sorted(fields)
            assignments = ", ".join(f"{name} = ?" for name in names)
            self._conn.execute(
                f"UPDATE pull_requests SET {assignments} WHERE id = ?",
                (*(fields[name] for name in names), pull_id),
            )
        found = self.get_pull_request(pull_id)
        if found is None:
            raise UnknownEntityError(f"no pull request {pull_id!r}")
        return found

    def pull_requests(
        self,
        *,
        org: str,
        client: str | None = None,
        box: str | None = None,
        limit: int = 200,
    ) -> list[PullRequest]:
        """An org's pull requests, or one client's or one agent's: every open one,
        newest first, then the closed and merged ones up to `limit` in all."""
        where, args = ["org_id = ?"], [org]
        if client is not None:
            where.append("client_id = ?")
            args.append(client)
        if box is not None:
            where.append("box_id = ?")
            args.append(box)
        clause = " AND ".join(where)
        rows = self._conn.execute(
            f"SELECT * FROM pull_requests WHERE {clause} AND state = 'open' "
            "ORDER BY opened_at DESC",
            tuple(args),
        ).fetchall()
        room = max(0, limit - len(rows))
        if room:
            rows += self._conn.execute(
                f"SELECT * FROM pull_requests WHERE {clause} AND state <> 'open' "
                "ORDER BY COALESCE(merged_at, closed_at, opened_at) DESC LIMIT ?",
                (*args, room),
            ).fetchall()
        return [_pull_from_row(r) for r in rows]

    def pulls_to_check(
        self,
        *,
        before: datetime,
        limit: int = 50,
        deploys: tuple[tuple[datetime, datetime], ...] = (),
    ) -> list[PullRequest]:
        """Open pull requests last looked at before `before`, or never, the
        longest-unchecked first. A closed one is never looked at again.

        A merged one is looked at for its deployment (FLOTTA-174) while one of
        `deploys`, `(merged after, last looked at before)`, covers it and no
        production deployment of it has succeeded (a preview's success does not
        end it): so soon after a merge it is read as often as an open one, and
        later less often, until it stops.
        """
        clauses = ["(state = 'open' AND (checked_at IS NULL OR checked_at < ?))"]
        args: list[Any] = [_instant(before)]
        for merged_after, checked_before in deploys:
            clauses.append(
                "(state = 'merged' AND NOT (COALESCE(deploy_state, '') = 'success' "
                "AND COALESCE(deploy_production, 0) = 1) "
                "AND merged_at >= ? AND (checked_at IS NULL OR checked_at < ?))"
            )
            args += [_instant(merged_after), _instant(checked_before)]
        rows = self._conn.execute(
            f"SELECT * FROM pull_requests WHERE {' OR '.join(clauses)} "
            "ORDER BY COALESCE(checked_at, '') ASC LIMIT ?",
            (*args, limit),
        ).fetchall()
        return [_pull_from_row(r) for r in rows]

    def request_attempts(self, request_ids: list[str]) -> dict[str, list[str]]:
        """Every run each request's work has had, retries too, oldest first."""
        wanted = sorted(set(request_ids))
        if not wanted:
            return {}
        marks = ", ".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT id, trigger_id FROM tasks WHERE trigger_kind = 'request' "
            f"AND trigger_id IN ({marks}) ORDER BY created_at ASC",
            tuple(wanted),
        ).fetchall()
        out: dict[str, list[str]] = {}
        for row in rows:
            out.setdefault(row["trigger_id"], []).append(row["id"])
        return out

    def runs_by_id(self, run_ids: list[str]) -> dict[str, Run]:
        """The runs named, by id; one that does not exist is left out."""
        wanted = sorted({r for r in run_ids if r})
        if not wanted:
            return {}
        marks = ", ".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT * FROM tasks WHERE id IN ({marks})", tuple(wanted)
        ).fetchall()
        return {run.id: run for run in (_run_from_row(r) for r in rows)}

    def requests_of_runs(self, run_ids: list[str]) -> list[WorkRequest]:
        """The requests filed during any of `run_ids`, oldest first."""
        wanted = sorted({r for r in run_ids if r})
        if not wanted:
            return []
        marks = ", ".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT * FROM requests WHERE run_id IN ({marks}) ORDER BY created_at ASC",
            tuple(wanted),
        ).fetchall()
        return [_request_from_row(r) for r in rows]

    def pull_requests_of_runs(self, run_ids: list[str]) -> list[PullRequest]:
        """The pull requests reported during any of `run_ids`, oldest first."""
        wanted = sorted({r for r in run_ids if r})
        if not wanted:
            return []
        marks = ", ".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT * FROM pull_requests WHERE run_id IN ({marks}) ORDER BY opened_at ASC",
            tuple(wanted),
        ).fetchall()
        return [_pull_from_row(r) for r in rows]

    def pr_policy(self, box_id: str) -> PrPolicy:
        row = self._conn.execute(
            "SELECT may_merge, follow_reviews FROM box_pr_policy WHERE box_id = ?", (box_id,)
        ).fetchone()
        if row is None:
            return PrPolicy()
        return PrPolicy(
            may_merge=bool(row["may_merge"]), follow_reviews=bool(row["follow_reviews"])
        )

    def set_pr_policy(self, box_id: str, policy: PrPolicy) -> PrPolicy:
        self._get_box_or_raise(box_id)
        self._conn.execute(
            "INSERT INTO box_pr_policy (box_id, may_merge, follow_reviews, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (box_id) DO UPDATE SET "
            "may_merge = EXCLUDED.may_merge, follow_reviews = EXCLUDED.follow_reviews, "
            "updated_at = EXCLUDED.updated_at",
            (box_id, 1 if policy.may_merge else 0, 1 if policy.follow_reviews else 0, _utcnow()),
        )
        return self.pr_policy(box_id)

    # -- requests (FLOTTA-173) -------------------------------------------------

    def file_request(
        self,
        box_id: str,
        *,
        title: str,
        details: str,
        verdict: Any,
        judge_error: str | None,
        within: float | None,
        approved: bool,
        why: str,
        now: datetime | None = None,
    ) -> WorkRequest:
        """A request `box_id` filed, judged (`verdict` is a `judge.Verdict` or
        None) and decided already: `approved` by the agent's level, or waiting.

        Filed during a conversation's turn, it names that turn, its
        conversation and its person, from the run the box is doing.
        """
        title, details = title.strip(), details.strip()
        if not title:
            raise ValueError("a request needs a title: what is being asked for, in a line")
        if len(title) > REQUEST_TITLE_MAX:
            raise ValueError(f"a request's title is at most {REQUEST_TITLE_MAX} characters")
        if len(details) > REQUEST_DETAILS_MAX:
            raise ValueError(f"a request's details are at most {REQUEST_DETAILS_MAX} characters")
        box = self._get_box_or_raise(box_id)
        if box.status in BOX_TERMINAL:
            raise UnknownEntityError(f"box {box_id!r} has been destroyed")
        live = self.live_run(box.id)
        given = live.input if live is not None and isinstance(live.input, dict) else {}
        session = chat_conversation(given) if live and live.trigger_kind == "chat" else None
        by = given.get("by") if live and live.trigger_kind == "chat" else None
        moment = _instant(now) if now else _utcnow()
        request_id = f"rq-{uuid.uuid4().hex[:12]}"
        self._conn.execute(
            "INSERT INTO requests (id, box_id, org_id, client_id, title, details, run_id, "
            "session_id, asked_by, kind, complexity, priority, within, verdict_json, "
            "judge_error, status, auto, why, decided_by, decided_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                box.id,
                box.org,
                box.client,
                title,
                details,
                live.id if live else None,
                session if isinstance(session, str) else None,
                by if isinstance(by, str) else None,
                verdict.kind if verdict else None,
                verdict.complexity if verdict else None,
                verdict.priority if verdict else None,
                within,
                json.dumps(verdict.as_dict()) if verdict else None,
                judge_error,
                "approved" if approved else "waiting",
                1 if approved else 0,
                why,
                "flotta" if approved else None,
                moment if approved else None,
                moment,
            ),
        )
        found = self.get_request(request_id)
        assert found is not None
        return found

    def box_request(self, box_id: str, request_id: str) -> WorkRequest | None:
        """`box_id`'s request `request_id`, or None: bounded by the box, so a
        route that has scoped the box can read it (FLOTTA-197)."""
        row = self._conn.execute(
            "SELECT * FROM requests WHERE id = ? AND box_id = ?", (request_id, box_id)
        ).fetchone()
        return _request_from_row(row) if row else None

    def get_request(self, request_id: str) -> WorkRequest | None:
        row = self._conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        return _request_from_row(row) if row else None

    def decide_request(
        self,
        request_id: str,
        *,
        approve: bool,
        by: str,
        note: str | None = None,
        now: datetime | None = None,
    ) -> WorkRequest:
        """A person's answer to a waiting request. Answered once: a second is refused."""
        if note is not None and len(note) > REQUEST_NOTE_MAX:
            raise ValueError(f"a note is at most {REQUEST_NOTE_MAX} characters")
        with self._conn.transaction(guard="requests"):
            current = self.get_request(request_id)
            if current is None:
                raise UnknownEntityError(f"no request {request_id!r}")
            if current.status != "waiting":
                raise ValueError(f"this request is already {current.status}")
            self._conn.execute(
                "UPDATE requests SET status = ?, decided_by = ?, decided_at = ?, note = ? "
                "WHERE id = ?",
                (
                    "approved" if approve else "declined",
                    by,
                    _instant(now) if now else _utcnow(),
                    (note or "").strip() or None,
                    request_id,
                ),
            )
        found = self.get_request(request_id)
        assert found is not None
        return found

    def set_request_work(self, request_id: str, run_id: str) -> WorkRequest:
        self._conn.execute("UPDATE requests SET work_run_id = ? WHERE id = ?", (run_id, request_id))
        found = self.get_request(request_id)
        if found is None:
            raise UnknownEntityError(f"no request {request_id!r}")
        return found

    # -- settling what failed (FLOTTA-201/202) ---------------------------------

    def resolve_run(
        self, run_id: str, *, by: str, note: str | None = None, now: datetime | None = None
    ) -> Run:
        """Say a run that failed or was held has been dealt with. Once: the first
        resolution stands, and a second returns the run as it is.

        A request's work run settles its request with it, so the conversation's
        card and Home stop asking about the same thing in two places.
        """
        note = _resolution_note(note)
        moment = _instant(now) if now else _utcnow()
        with self._conn.transaction(guard="tasks"):
            run = self._get_run_or_raise(run_id)
            if run.status not in RESOLVABLE_RUN_STATUSES:
                raise ValueError(f"a run that is {run.status} has nothing to resolve")
            if run.resolved_at is None:
                self._conn.execute(
                    "UPDATE tasks SET resolved_at = ?, resolved_by = ?, resolved_note = ? "
                    "WHERE id = ?",
                    (moment, by, note, run_id),
                )
        resolved = self._get_run_or_raise(run_id)
        if resolved.trigger_kind == "request" and resolved.trigger_id:
            request = self.get_request(resolved.trigger_id)
            if request is not None and request.work_run_id == run_id:
                self._mark_request_resolved(request.id, by=by, note=note, moment=moment)
        return resolved

    def resolve_request(
        self, request_id: str, *, by: str, note: str | None = None, now: datetime | None = None
    ) -> WorkRequest:
        """Say an approved request whose work failed was settled some other way:
        done by hand, no longer wanted. Its failed work run is resolved too."""
        note = _resolution_note(note)
        request = self.get_request(request_id)
        if request is None:
            raise UnknownEntityError(f"no request {request_id!r}")
        work = self.get_run(request.work_run_id) if request.work_run_id else None
        if request.status != "approved" or work is None:
            raise ValueError("only an approved request whose work was started can be resolved")
        if work.status not in RESOLVABLE_RUN_STATUSES:
            raise ValueError(f"its work is {work.status}: there is nothing to resolve")
        if request.resolved_at is None and work.resolved_at is not None:
            # Resolved without its request: a Run again took it, and the new
            # attempt is the request's work now (or about to be).
            raise ValueError("it is being run again: resolve the new attempt if it fails")
        moment = _instant(now) if now else _utcnow()
        if work.resolved_at is None:
            self.resolve_run(work.id, by=by, note=note, now=now)
        self._mark_request_resolved(request.id, by=by, note=note, moment=moment)
        found = self.get_request(request.id)
        assert found is not None
        return found

    def _mark_request_resolved(
        self, request_id: str, *, by: str, note: str | None, moment: str
    ) -> None:
        self._conn.execute(
            "UPDATE requests SET resolved_at = ?, resolved_by = ?, resolved_note = ? "
            "WHERE id = ? AND resolved_at IS NULL",
            (moment, by, note, request_id),
        )

    def retry_request(self, request_id: str, *, prompt: str, input: Any, by: str) -> WorkRequest:
        """Run an approved request's work again, as the same request (FLOTTA-201).

        Only once its last attempt has ended without being done, and while it is
        not resolved: the new run becomes its work, so the request, its card and
        Home follow the new attempt. The attempt it replaces is resolved, saying
        so, and asks nobody any more.
        """
        request = self.get_request(request_id)
        if request is None:
            raise UnknownEntityError(f"no request {request_id!r}")
        work = self.get_run(request.work_run_id) if request.work_run_id else None
        if request.status != "approved" or work is None:
            raise ValueError("only an approved request whose work was started can be run again")
        if request.resolved_at is not None:
            raise ValueError("this request was resolved")
        if work.status not in RESOLVABLE_RUN_STATUSES:
            raise ValueError(f"its work is {work.status}: wait for it to end")
        # Claim the attempt being replaced before starting another: one write
        # that only an unresolved attempt takes, read back by its token. Two
        # clicks, or two people, would otherwise both pass the checks above and
        # start the work twice, which is the incident this exists for (#228).
        claim = f"run again ({uuid.uuid4().hex[:12]})"
        self._conn.execute(
            "UPDATE tasks SET resolved_at = ?, resolved_by = ?, resolved_note = ? "
            "WHERE id = ? AND resolved_at IS NULL",
            (_utcnow(), by, claim, work.id),
        )
        if self._get_run_or_raise(work.id).resolved_note != claim:
            raise ValueError("it is already being run again, or was resolved")
        run = self.create_run(
            request.box_id, prompt, trigger_kind="request", trigger_id=request.id, input=input
        )
        self.set_request_work(request.id, run.id)
        self._conn.execute(
            "UPDATE tasks SET resolved_note = ? WHERE id = ? AND resolved_note = ?",
            (f"run again as {run.id}", work.id, claim),
        )
        found = self.get_request(request.id)
        assert found is not None
        return found

    def list_requests(
        self,
        *,
        org: str,
        client: str | None = None,
        box: str | None = None,
        limit: int = 200,
    ) -> list[WorkRequest]:
        """An org's requests, or one client's or one agent's: every waiting one,
        oldest first, then the decided ones, newest first, up to `limit` in all."""
        where, args = ["org_id = ?"], [org]
        if client is not None:
            where.append("client_id = ?")
            args.append(client)
        if box is not None:
            where.append("box_id = ?")
            args.append(box)
        clause = " AND ".join(where)
        rows = self._conn.execute(
            f"SELECT * FROM requests WHERE {clause} AND status = 'waiting' "
            "ORDER BY created_at ASC LIMIT ?",
            (*args, limit),
        ).fetchall()
        room = max(0, limit - len(rows))
        if room:
            rows += self._conn.execute(
                f"SELECT * FROM requests WHERE {clause} AND status <> 'waiting' "
                "ORDER BY created_at DESC LIMIT ?",
                (*args, room),
            ).fetchall()
        return [_request_from_row(r) for r in rows]

    def request_policy(self, box_id: str) -> RequestPolicy:
        from flotta.judge import DEFAULT_AUTO_LEVEL, DEFAULT_MIN_CONFIDENCE

        row = self._conn.execute(
            "SELECT auto_level, min_confidence FROM box_request_policy WHERE box_id = ?",
            (box_id,),
        ).fetchone()
        if row is None:
            return RequestPolicy(DEFAULT_AUTO_LEVEL, DEFAULT_MIN_CONFIDENCE)
        return RequestPolicy(int(row["auto_level"]), float(row["min_confidence"]))

    def set_request_policy(self, box_id: str, policy: RequestPolicy) -> RequestPolicy:
        from flotta.judge import COMPLEXITY, NEVER

        if not NEVER <= policy.auto_level < len(COMPLEXITY):
            raise ValueError(f"a level is {NEVER} (none) to {len(COMPLEXITY) - 1}")
        if not 0.5 <= policy.min_confidence <= 0.99:
            raise ValueError("how sure Jev must be is between 0.5 and 0.99")
        self._get_box_or_raise(box_id)
        self._conn.execute(
            "INSERT INTO box_request_policy (box_id, auto_level, min_confidence, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (box_id) DO UPDATE SET "
            "auto_level = EXCLUDED.auto_level, min_confidence = EXCLUDED.min_confidence, "
            "updated_at = EXCLUDED.updated_at",
            (box_id, policy.auto_level, policy.min_confidence, _utcnow()),
        )
        return self.request_policy(box_id)

    # -- triggers (FLOTTA-148) ----------------------------------------------

    def create_trigger(
        self,
        box_id: str,
        *,
        prompt: str,
        created_by: str | None,
        kind: str = "schedule",
        cron: str | None = None,
        tz: str | None = None,
        enabled: bool = True,
        name: str | None = None,
        now: datetime | None = None,
    ) -> Trigger:
        """A trigger on `box_id` that delivers `prompt`: a schedule, `cron`
        read in `tz`, or a webhook, which has neither. `name` is what the
        agency calls it, for people to read (`_trigger_name`).

        A schedule is checked here, where every caller meets it
        (`flotta.schedules.check`): five fields, a real zone, and not more
        often than every five minutes. A webhook gets the nonce its secret is
        derived from (`auth.trigger_secret`, `trigger_nonce`).
        """
        from flotta.schedules import check

        nonce = None
        if kind == "schedule":
            cron = check(cron or "", tz or "").expr
        elif kind == "webhook":
            if cron or tz:
                raise ValueError("a webhook has no cron or time zone: it runs when it is called")
            cron, tz, nonce = None, None, secrets.token_hex(16)
        else:
            raise ValueError(f"a trigger is a schedule or a webhook, not {kind!r}")
        prompt = _trigger_prompt(prompt)
        name = _trigger_name(name)
        trigger_id = f"tr-{uuid.uuid4().hex[:12]}"
        with self._conn.transaction(guard="triggers"):
            box = self._get_box_or_raise(box_id)
            if box.status in BOX_TERMINAL:
                raise UnknownEntityError(f"box {box_id!r} has been destroyed")
            self._conn.execute(
                "INSERT INTO triggers (id, org_id, client_id, box_id, kind, cron, tz, prompt, "
                "secret_nonce, enabled, created_by, created_at, name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    trigger_id,
                    box.org,
                    box.client,
                    box.id,
                    kind,
                    cron,
                    tz,
                    prompt,
                    nonce,
                    1 if enabled else 0,
                    created_by,
                    _instant(now) if now else _utcnow(),
                    name,
                ),
            )
        return self._get_trigger_or_raise(trigger_id)

    def update_trigger(
        self,
        trigger_id: str,
        *,
        cron: str | None = None,
        tz: str | None = None,
        prompt: str | None = None,
        enabled: bool | None = None,
        name: str | None = None,
        now: datetime | None = None,
    ) -> Trigger:
        """Change a trigger. A schedule turned back on fires from now: what it
        missed while off is not owed. A webhook has only its name, its prompt
        and whether it is on; its secret changes with `rotate_trigger_secret`.

        `name` left out (None) keeps the name it has; an empty one takes it
        away, and the work it starts is told to people without one again."""
        from flotta.schedules import check

        with self._conn.transaction(guard="triggers"):
            current = self._get_trigger_or_raise(trigger_id)
            if current.kind == "webhook":
                if cron or tz:
                    raise ValueError("a webhook has no cron or time zone to change")
                new_cron, new_tz = None, None
            else:
                new_cron = check(cron or current.cron or "", tz or current.tz or "").expr
                new_tz = tz or current.tz
            new_prompt = _trigger_prompt(prompt) if prompt is not None else current.prompt
            new_enabled = current.enabled if enabled is None else enabled
            new_name = current.name if name is None else _trigger_name(name)
            last = current.last_fired_at
            if new_enabled and not current.enabled:
                last = _instant(now) if now else _utcnow()
            self._conn.execute(
                "UPDATE triggers SET cron = ?, tz = ?, prompt = ?, enabled = ?, last_fired_at = ?, "
                "name = ? WHERE id = ?",
                (new_cron, new_tz, new_prompt, 1 if new_enabled else 0, last, new_name, trigger_id),
            )
        return self._get_trigger_or_raise(trigger_id)

    def delete_trigger(self, trigger_id: str) -> None:
        """Remove a trigger and its record of fires. Its runs stay, naming it."""
        with self._conn.transaction(guard="triggers"):
            self._get_trigger_or_raise(trigger_id)
            self._conn.execute("DELETE FROM trigger_fires WHERE trigger_id = ?", (trigger_id,))
            self._conn.execute("DELETE FROM triggers WHERE id = ?", (trigger_id,))

    def trigger_nonce(self, trigger_id: str) -> str | None:
        """What a webhook's secret is derived from (`auth.trigger_secret`).

        Not on `Trigger`, so no view of one can carry it by accident. Alone it
        is not the secret: that also takes the signing key, which the store
        does not hold.
        """
        row = self._conn.execute(
            "SELECT secret_nonce FROM triggers WHERE id = ?", (trigger_id,)
        ).fetchone()
        return row["secret_nonce"] if row else None

    def rotate_trigger_secret(self, trigger_id: str) -> str:
        """A new nonce for a webhook, so a new secret. The old one stops at once."""
        nonce = secrets.token_hex(16)
        with self._conn.transaction(guard="triggers"):
            trigger = self._get_trigger_or_raise(trigger_id)
            if trigger.kind != "webhook":
                raise ValueError("only a webhook has a secret")
            self._conn.execute(
                "UPDATE triggers SET secret_nonce = ? WHERE id = ?", (nonce, trigger_id)
            )
        return nonce

    def disable_triggers(self, box_id: str) -> None:
        """A destroyed agent's triggers stop.

        Under the lock `fire_trigger` takes, so a fire either commits first,
        and its run is there for teardown to close, or waits and finds the
        trigger off (`provision.teardown_box` disables before it scans tasks).
        """
        with self._conn.transaction(guard="triggers"):
            self._conn.execute("UPDATE triggers SET enabled = 0 WHERE box_id = ?", (box_id,))

    def get_trigger(self, trigger_id: str) -> Trigger | None:
        row = self._conn.execute("SELECT * FROM triggers WHERE id = ?", (trigger_id,)).fetchone()
        return _trigger_from_row(row) if row else None

    def trigger_names(self, runs: Iterable[Run]) -> dict[str, str]:
        """What each of `runs` was started by is called, by run id (FLOTTA-286):
        only the runs a schedule or a webhook started, and of those only the
        ones whose trigger is still there and has a name.

        Read from the trigger and not kept on the run, so renaming a schedule
        renames what it already did, and one entry on a client's list stays
        one entry. A removed trigger's runs go back to having no name.

        A request's run has a `trigger_id` too, and it is the request's id:
        the kind is checked, so one is never read as the other.
        """
        wanted = {
            r.id: r.trigger_id
            for r in runs
            if r.trigger_kind in ("schedule", "webhook") and r.trigger_id
        }
        ids = sorted(set(wanted.values()))
        names: dict[str, str] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ", ".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT id, name FROM triggers WHERE id IN ({marks}) AND name IS NOT NULL",
                tuple(chunk),
            ).fetchall()
            names.update({row["id"]: row["name"] for row in rows})
        return {run_id: names[tid] for run_id, tid in wanted.items() if tid in names}

    def list_triggers(self, box_id: str) -> list[Trigger]:
        """`box_id`'s triggers, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM triggers WHERE box_id = ? ORDER BY created_at, id", (box_id,)
        ).fetchall()
        return [_trigger_from_row(r) for r in rows]

    def enabled_schedules(self) -> list[Trigger]:
        """Every org's schedules that are on, for the sweep (`runner.fire_schedules`)."""
        rows = self._conn.execute(
            "SELECT t.* FROM triggers t JOIN boxes b ON b.id = t.box_id "
            "WHERE t.kind = 'schedule' AND t.enabled = 1 AND b.status <> 'torn_down' "
            "ORDER BY t.created_at, t.id"
        ).fetchall()
        return [_trigger_from_row(r) for r in rows]

    def fire_trigger(
        self, trigger_id: str, fire_at: datetime, *, now: datetime | None = None
    ) -> Run | None:
        """Fire `trigger_id` for `fire_at`: its run, or None if that time already fired.

        The fire and the run are one transaction, keyed by the trigger and the
        time, so two sweeps that both see the time due make one run between
        them (`test_store_postgres.py`). An agent with `TRIGGER_QUEUE_CAP` runs
        already waiting gets this one `cancelled` as `queue_full`, with an
        event, rather than a pile it will never get through.

        The lock is `triggers`, the one every change to a trigger takes, not
        `trigger_fires`: a fire must not overlap the disable of a destroyed
        agent's schedules. On Postgres a sweep that read the trigger as on
        could otherwise insert a `pending` run after teardown closed the box's
        tasks, and nothing would ever close it. So it reads the trigger under
        that lock, and a trigger that is off fires nothing.
        """
        moment = _instant(now) if now else _utcnow()
        at = _instant(fire_at)
        with self._conn.transaction(guard="triggers"):
            trigger = self._get_trigger_or_raise(trigger_id)
            if trigger.kind != "schedule" or not trigger.enabled or self._fired(trigger_id, at):
                return None
            made = self._queue_triggered_run(
                trigger,
                prompt=trigger.prompt,
                input={"scheduled_for": at, "cron": trigger.cron, "tz": trigger.tz},
                moment=moment,
            )
            if made is None:
                return None
            self._conn.execute(
                "INSERT INTO trigger_fires (trigger_id, fire_at, run_id, created_at) "
                "VALUES (?, ?, ?, ?)",
                (trigger_id, at, made, moment),
            )
            self._conn.execute(
                "UPDATE triggers SET last_fired_at = ? WHERE id = ?", (at, trigger_id)
            )
        return self._dropped_or_run(made, trigger)

    def fire_webhook(
        self, trigger_id: str, *, prompt: str, input: Any, now: datetime | None = None
    ) -> Run | None:
        """A webhook was called: its run, or None if the trigger is off or its
        agent destroyed (the caller answers that as an unknown trigger).

        Under the lock every change to a trigger takes, like `fire_trigger`,
        so a webhook called while its agent is torn down either makes a run
        teardown then closes, or finds the trigger off. The same queue cap: an
        agent with `TRIGGER_QUEUE_CAP` runs waiting gets this one `cancelled`
        as `queue_full`, with an event. `prompt` is the trigger's, rendered with
        the body (`hooks.render`), and `input` what `hooks.run_input` kept of
        it; delivery fences the body after the prompt (`hooks.message`).
        """
        encoded = json.dumps(input)
        check_input_size(encoded)
        moment = _instant(now) if now else _utcnow()
        with self._conn.transaction(guard="triggers"):
            trigger = self._get_trigger_or_raise(trigger_id)
            if trigger.kind != "webhook" or not trigger.enabled:
                return None
            made = self._queue_triggered_run(trigger, prompt=prompt, input=input, moment=moment)
            if made is None:
                return None
            self._conn.execute(
                "UPDATE triggers SET last_fired_at = ? WHERE id = ?", (moment, trigger_id)
            )
        return self._dropped_or_run(made, trigger)

    def trigger_run(self, trigger_id: str, run_id: str) -> Run | None:
        """`run_id`, if `trigger_id` made it: a webhook's caller reads back the
        run its own call made (`?wait=`), and no other."""
        run = self.get_run(run_id)
        return run if run is not None and run.trigger_id == trigger_id else None

    def _queue_triggered_run(
        self, trigger: Trigger, *, prompt: str, input: Any, moment: str
    ) -> str | None:
        """Insert `trigger`'s run: `pending`, or `cancelled` as `queue_full`
        when its agent has `TRIGGER_QUEUE_CAP` waiting. None if the agent is
        destroyed. In the caller's transaction, under the `triggers` lock."""
        box = self._get_box_or_raise(trigger.box_id)
        if box.status in BOX_TERMINAL:
            return None
        waiting = self._conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE box_id = ? AND status = 'pending' "
            "AND trigger_kind IS NOT NULL",
            (box.id,),
        ).fetchone()["n"]
        run_id = f"t-{uuid.uuid4().hex[:12]}"
        full = waiting >= TRIGGER_QUEUE_CAP
        self._conn.execute(
            "INSERT INTO tasks (id, box_id, prompt, status, created_at, finished_at, org_id, "
            "client_id, trigger_kind, trigger_id, input_json, error_class) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                box.id,
                prompt,
                "cancelled" if full else "pending",
                moment,
                moment if full else None,
                box.org,
                box.client,
                trigger.kind,
                trigger.id,
                json.dumps(input),
                "queue_full" if full else None,
            ),
        )
        return run_id

    def _dropped_or_run(self, run_id: str, trigger: Trigger) -> Run:
        """The run `_queue_triggered_run` made, with an event if it was dropped."""
        run = self._get_run_or_raise(run_id)
        if run.error_class == "queue_full":
            self.add_event(
                "box",
                trigger.box_id,
                "schedule_dropped" if trigger.kind == "schedule" else "webhook_dropped",
                {
                    "trigger": trigger.id,
                    "run": run_id,
                    **(
                        {"fire_at": run.input.get("scheduled_for")}
                        if trigger.kind == "schedule"
                        else {}
                    ),
                },
            )
        return run

    def skip_fire(self, trigger_id: str, fire_at: datetime, *, now: datetime | None = None) -> None:
        """Record `fire_at` as missed, too late to run (`schedules.MISSED_WINDOW`)."""
        moment = _instant(now) if now else _utcnow()
        at = _instant(fire_at)
        with self._conn.transaction(guard="triggers"):
            trigger = self._get_trigger_or_raise(trigger_id)
            if not trigger.enabled or self._fired(trigger_id, at):
                return
            self._conn.execute(
                "INSERT INTO trigger_fires (trigger_id, fire_at, run_id, created_at) "
                "VALUES (?, ?, NULL, ?)",
                (trigger_id, at, moment),
            )
            self._conn.execute(
                "UPDATE triggers SET last_fired_at = ? WHERE id = ?", (at, trigger_id)
            )
        self.add_event(
            "box",
            trigger.box_id,
            "schedule_skipped",
            {"trigger": trigger_id, "fire_at": at, "reason": "missed by more than an hour"},
        )

    def _fired(self, trigger_id: str, at: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM trigger_fires WHERE trigger_id = ? AND fire_at = ?",
                (trigger_id, at),
            ).fetchone()
            is not None
        )

    def _get_trigger_or_raise(self, trigger_id: str) -> Trigger:
        trigger = self.get_trigger(trigger_id)
        if trigger is None:
            raise UnknownEntityError(f"no trigger with id {trigger_id!r}")
        return trigger

    # -- API keys (FLOTTA-150) ---------------------------------------------

    def create_api_key(
        self,
        box_id: str,
        *,
        name: str,
        created_by: str | None = None,
        now: datetime | None = None,
    ) -> tuple[ApiKey, str]:
        """A new key for `box_id`, and the key itself, which is returned this
        once and kept nowhere: the store holds its hash (`secret_hash`).

        The key is the box's org's and client's, read under the guard, so a
        key cannot be made for an agent that is being destroyed.
        """
        from flotta.auth import API_KEY_PREFIX, generate_api_key

        label = (name or "").strip()
        if not label:
            raise ValueError("name the key for what will hold it, e.g. crm")
        if len(label) > API_KEY_NAME_MAX:
            raise ValueError(f"a key's name is at most {API_KEY_NAME_MAX} characters")
        secret = generate_api_key()
        key_id = f"key-{uuid.uuid4().hex[:12]}"
        with self._conn.transaction(guard="api_keys"):
            box = self._get_box_or_raise(box_id)
            if box.status in BOX_TERMINAL:
                raise UnknownEntityError(f"box {box_id!r} has been destroyed")
            self._conn.execute(
                "INSERT INTO api_keys (id, org_id, client_id, box_id, name, secret_hash, prefix, "
                "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    key_id,
                    box.org,
                    box.client,
                    box.id,
                    label,
                    secret_hash(secret),
                    secret[: len(API_KEY_PREFIX) + 6],
                    created_by,
                    _instant(now) if now else _utcnow(),
                ),
            )
        found = self.get_api_key(key_id)
        assert found is not None
        return found, secret

    def api_key(self, secret: str, *, now: datetime | None = None) -> ApiKey | None:
        """The live key `secret` is, or None: unknown, revoked, or its agent destroyed.

        Asked on every request, so revoking a key or destroying its agent takes
        effect on the next one. Notes when it was used, to the minute.
        """
        if not secret:
            return None
        row = self._conn.execute(
            "SELECT k.*, b.status AS box_status FROM api_keys k JOIN boxes b ON b.id = k.box_id "
            "WHERE k.secret_hash = ?",
            (secret_hash(secret),),
        ).fetchone()
        if row is None or row["revoked_at"] is not None or row["box_status"] in BOX_TERMINAL:
            return None
        moment = now or datetime.now(UTC)
        last = row["last_used_at"]
        if (
            last is None
            or (moment - datetime.fromisoformat(last)).total_seconds() >= API_KEY_USE_RESOLUTION_S
        ):
            self._conn.execute(
                "UPDATE api_keys SET last_used_at = ? WHERE id = ?", (_instant(moment), row["id"])
            )
        return self.get_api_key(row["id"])

    def get_api_key(self, key_id: str) -> ApiKey | None:
        row = self._conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        return _api_key_from_row(row) if row else None

    def list_api_keys(self, box_id: str) -> list[ApiKey]:
        """`box_id`'s keys, newest first, revoked ones too: a list that hides a
        revoked key cannot answer "which key was that"."""
        rows = self._conn.execute(
            "SELECT * FROM api_keys WHERE box_id = ? ORDER BY created_at DESC, id", (box_id,)
        ).fetchall()
        return [_api_key_from_row(r) for r in rows]

    def revoke_api_key(self, key_id: str, *, now: datetime | None = None) -> ApiKey:
        """Stop a key. Its next request is refused. Revoking it again changes nothing."""
        with self._conn.transaction(guard="api_keys"):
            key = self.get_api_key(key_id)
            if key is None:
                raise UnknownEntityError(f"no API key with id {key_id!r}")
            if key.revoked_at is None:
                self._conn.execute(
                    "UPDATE api_keys SET revoked_at = ? WHERE id = ?",
                    (_instant(now) if now else _utcnow(), key_id),
                )
        found = self.get_api_key(key_id)
        assert found is not None
        return found

    # -- artifacts: what an agent shows people (FLOTTA-316) -----------------

    def begin_artifact(
        self,
        box_id: str,
        *,
        title: str,
        name: str,
        kind: str,
        entry: str,
        sha256: str,
        files: list[tuple[str, int, str]],
        storage: str,
        run_id: str | None,
        session_id: str | None,
        client_sees: bool,
        expires_at: datetime,
        max_org_bytes: int,
        now: datetime | None = None,
    ) -> Artifact:
        """Record an artifact whose bytes are about to be kept, and hold its
        place under the org's allowance: `files` is each `(path, size, type)`.

        Its rows go in first, as `uploading`, so bytes are never anywhere a row
        doesn't say: a control plane that dies part-way leaves something the
        sweep can find (`artifacts_to_clear`). Raises `ValueError` when the
        org's artifacts would pass `max_org_bytes`.
        """
        size = sum(f[1] for f in files)
        artifact_id = f"art-{uuid.uuid4().hex}"
        with self._conn.transaction(guard="artifacts"):
            box = self._get_box_or_raise(box_id)
            if box.status in BOX_TERMINAL:
                raise UnknownEntityError(f"box {box_id!r} has been destroyed")
            held = self._conn.execute(
                "SELECT COALESCE(SUM(size), 0) AS n FROM artifacts "
                "WHERE org_id = ? AND bytes_gone_at IS NULL",
                (box.org,),
            ).fetchone()["n"]
            if int(held) + size > max_org_bytes:
                mb = 1024 * 1024
                raise ValueError(
                    f"this agency's published files would pass its {max_org_bytes // mb} MB "
                    f"({int(held) // mb} MB are kept now); one that is no longer needed has to "
                    "be deleted from the agent's Artifacts tab first"
                )
            self._conn.execute(
                "INSERT INTO artifacts (id, box_id, org_id, client_id, run_id, session_id, "
                "client_sees, title, name, kind, entry, size, sha256, status, created_at, "
                "expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'uploading', ?, ?)",
                (
                    artifact_id,
                    box.id,
                    box.org,
                    box.client,
                    run_id,
                    session_id,
                    int(client_sees),
                    title,
                    name,
                    kind,
                    entry,
                    size,
                    sha256,
                    _instant(now) if now else _utcnow(),
                    _instant(expires_at),
                ),
            )
            for path, length, content_type in files:
                self._conn.execute(
                    "INSERT INTO artifact_files (artifact_id, org_id, path, size, content_type, "
                    "storage) VALUES (?, ?, ?, ?, ?, ?)",
                    (artifact_id, box.org, path, length, content_type, storage),
                )
        return self._get_artifact_or_raise(artifact_id)

    def put_artifact_blob(self, artifact_id: str, org: str, path: str, data: bytes) -> None:
        self._conn.execute(
            "INSERT INTO artifact_blobs (artifact_id, org_id, path, data) VALUES (?, ?, ?, ?)",
            (artifact_id, org, path, data),
        )

    def get_artifact_blob(self, artifact_id: str, path: str) -> bytes | None:
        row = self._conn.execute(
            "SELECT data FROM artifact_blobs WHERE artifact_id = ? AND path = ?",
            (artifact_id, path),
        ).fetchone()
        return bytes(row["data"]) if row else None

    def delete_artifact_blobs(self, artifact_id: str) -> None:
        self._conn.execute("DELETE FROM artifact_blobs WHERE artifact_id = ?", (artifact_id,))

    def publish_artifact(self, artifact_id: str, *, approval: bool) -> Artifact:
        """Its bytes are kept: people can see it, and with `approval` it waits
        for one of them. An earlier one of the same name from the same
        conversation still waiting is `superseded`: there is one thing to decide."""
        with self._conn.transaction(guard="artifacts"):
            current = self._get_artifact_or_raise(artifact_id)
            if current.status != "uploading":
                raise ValueError(f"this artifact is already {current.status}")
            self._supersede(current)
            self._conn.execute(
                "UPDATE artifacts SET status = ? WHERE id = ?",
                ("waiting" if approval else "shared", artifact_id),
            )
        return self._get_artifact_or_raise(artifact_id)

    def _supersede(self, by: Artifact) -> None:
        """Take down what `by` replaces. The caller holds the transaction."""
        self._conn.execute(
            "UPDATE artifacts SET status = 'superseded' WHERE box_id = ? AND name = ? "
            "AND COALESCE(session_id, '') = ? AND status = 'waiting' AND id <> ?",
            (by.box_id, by.name, by.session_id or "", by.id),
        )

    def same_artifact(
        self, box_id: str, *, name: str, sha256: str, session_id: str | None, client_sees: bool
    ) -> Artifact | None:
        """What this agent already published that is this very thing, in the same
        conversation and for the same people, while its bytes are still kept."""
        row = self._conn.execute(
            "SELECT * FROM artifacts WHERE box_id = ? AND name = ? AND sha256 = ? "
            "AND COALESCE(session_id, '') = ? AND client_sees = ? AND bytes_gone_at IS NULL "
            "AND status IN ('shared', 'waiting', 'approved', 'changes_requested') "
            "ORDER BY created_at DESC, id LIMIT 1",
            (box_id, name, sha256, session_id or "", int(client_sees)),
        ).fetchone()
        return _artifact_from_row(row) if row else None

    def ask_artifact_approval(self, artifact_id: str) -> Artifact:
        """A `shared` artifact now waits for a person. Any other is left as it stands."""
        with self._conn.transaction(guard="artifacts"):
            current = self._get_artifact_or_raise(artifact_id)
            if current.status == "shared":
                self._supersede(current)
                self._conn.execute(
                    "UPDATE artifacts SET status = 'waiting' WHERE id = ?", (artifact_id,)
                )
        return self._get_artifact_or_raise(artifact_id)

    def get_artifact(self, artifact_id: str) -> Artifact | None:
        row = self._conn.execute("SELECT * FROM artifacts WHERE id = ?", (artifact_id,)).fetchone()
        return _artifact_from_row(row) if row else None

    def _get_artifact_or_raise(self, artifact_id: str) -> Artifact:
        found = self.get_artifact(artifact_id)
        if found is None:
            raise UnknownEntityError(f"no artifact {artifact_id!r}")
        return found

    def artifact_files(self, artifact_id: str) -> list[ArtifactFile]:
        rows = self._conn.execute(
            "SELECT * FROM artifact_files WHERE artifact_id = ? ORDER BY path", (artifact_id,)
        ).fetchall()
        return [_artifact_file_from_row(r) for r in rows]

    def artifact_file(self, artifact_id: str, path: str) -> ArtifactFile | None:
        row = self._conn.execute(
            "SELECT * FROM artifact_files WHERE artifact_id = ? AND path = ?", (artifact_id, path)
        ).fetchone()
        return _artifact_file_from_row(row) if row else None

    def list_artifacts(
        self,
        *,
        org: str,
        client: str | None = None,
        box: str | None = None,
        waiting_only: bool = False,
        for_client: bool = False,
        limit: int = 200,
    ) -> list[Artifact]:
        """`org`'s artifacts, or one client's or one agent's, newest first; those
        waiting for a decision, on agents that still exist, oldest first.
        `for_client` leaves out what its client's people may not see."""
        where, args = ["a.org_id = ?", "a.status <> 'uploading'"], [org]
        if client is not None:
            where.append("a.client_id = ?")
            args.append(client)
        if box is not None:
            where.append("a.box_id = ?")
            args.append(box)
        if for_client:
            where.append("a.client_sees = 1")
        order = "a.created_at DESC, a.id"
        if waiting_only:
            where += ["a.status = 'waiting'", "b.status <> 'torn_down'"]
            order = "a.created_at, a.id"
        rows = self._conn.execute(
            "SELECT a.* FROM artifacts a JOIN boxes b ON b.id = a.box_id "
            f"WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?",
            (*args, max(0, limit)),
        ).fetchall()
        return [_artifact_from_row(r) for r in rows]

    def decide_artifact(
        self,
        artifact_id: str,
        *,
        approve: bool,
        by: str,
        note: str | None = None,
        now: datetime | None = None,
    ) -> Artifact:
        """A person's answer to a waiting artifact. Answered once: a second is refused."""
        if note is not None and len(note) > REQUEST_NOTE_MAX:
            raise ValueError(f"a note is at most {REQUEST_NOTE_MAX} characters")
        with self._conn.transaction(guard="artifacts"):
            current = self._get_artifact_or_raise(artifact_id)
            if current.status != "waiting":
                said = {
                    "shared": "was shared to look at, not to approve",
                    "changes_requested": "already had changes requested",
                    "superseded": "was replaced by a newer one",
                }.get(current.status, f"is already {current.status}")
                raise ValueError(f"this {said}")
            self._conn.execute(
                "UPDATE artifacts SET status = ?, decided_by = ?, decided_at = ?, note = ? "
                "WHERE id = ?",
                (
                    "approved" if approve else "changes_requested",
                    by,
                    _instant(now) if now else _utcnow(),
                    (note or "").strip() or None,
                    artifact_id,
                ),
            )
        return self._get_artifact_or_raise(artifact_id)

    def artifacts_to_clear(
        self, *, now: datetime, unfinished_before: datetime, limit: int = 100
    ) -> list[Artifact]:
        """Artifacts whose bytes are due to go: past `expires_at`, or an upload
        that never finished, begun before `unfinished_before`."""
        rows = self._conn.execute(
            "SELECT * FROM artifacts WHERE bytes_gone_at IS NULL AND (expires_at <= ? "
            "OR (status = 'uploading' AND created_at <= ?)) ORDER BY created_at, id LIMIT ?",
            (_instant(now), _instant(unfinished_before), max(0, limit)),
        ).fetchall()
        return [_artifact_from_row(r) for r in rows]

    def artifacts_in_storage(self, org: str) -> list[Artifact]:
        """`org`'s artifacts with bytes somewhere other than this database."""
        rows = self._conn.execute(
            "SELECT * FROM artifacts WHERE id IN (SELECT artifact_id FROM artifact_files "
            "WHERE org_id = ? AND storage <> 'db') ORDER BY id",
            (org,),
        ).fetchall()
        return [_artifact_from_row(r) for r in rows]

    def artifact_bytes_gone(self, artifact_id: str, *, now: datetime | None = None) -> None:
        """Its bytes are deleted: keep its row as history, and forget its files.
        One nobody decided is `expired`; an unfinished upload leaves nothing."""
        with self._conn.transaction(guard="artifacts"):
            for table in ("artifact_blobs", "artifact_files"):
                self._conn.execute(f"DELETE FROM {table} WHERE artifact_id = ?", (artifact_id,))
            self._conn.execute(
                "DELETE FROM artifacts WHERE id = ? AND status = 'uploading'", (artifact_id,)
            )
            self._conn.execute(
                "UPDATE artifacts SET bytes_gone_at = ?, "
                "status = CASE WHEN status = 'waiting' THEN 'expired' ELSE status END "
                "WHERE id = ?",
                (_instant(now) if now else _utcnow(), artifact_id),
            )

    def delete_artifact(self, artifact_id: str) -> None:
        """Every row of it, for good. Its bytes outside this database go first."""
        with self._conn.transaction(guard="artifacts"):
            for table in ("artifact_blobs", "artifact_files"):
                self._conn.execute(f"DELETE FROM {table} WHERE artifact_id = ?", (artifact_id,))
            self._conn.execute("DELETE FROM artifacts WHERE id = ?", (artifact_id,))

    def artifacts_to_notify(self, *, older_than: datetime) -> list[Artifact]:
        """Artifacts waiting for a decision since before `older_than`, on agents
        that still exist, whose agency has not been emailed, oldest first."""
        rows = self._conn.execute(
            "SELECT a.* FROM artifacts a JOIN boxes b ON b.id = a.box_id "
            "WHERE a.status = 'waiting' AND a.notified_at IS NULL AND a.created_at <= ? "
            "AND b.status <> 'torn_down' ORDER BY a.created_at, a.id",
            (_instant(older_than),),
        ).fetchall()
        return [_artifact_from_row(r) for r in rows]

    def claim_artifact_notice(self, artifact_id: str, *, now: datetime) -> bool:
        """Mark `artifact_id` as emailed, if nobody has: True for the one caller who sends."""
        taken = self._conn.execute(
            "UPDATE artifacts SET notified_at = ? WHERE id = ? AND notified_at IS NULL "
            "AND status = 'waiting' RETURNING id",
            (_instant(now), artifact_id),
        ).fetchone()
        return taken is not None

    def release_artifact_notice(self, artifact_id: str) -> None:
        """The email could not be sent: the next sweep may try again."""
        self._conn.execute("UPDATE artifacts SET notified_at = NULL WHERE id = ?", (artifact_id,))

    # -- handoffs: a person on the agent's screen (FLOTTA-213) -------------

    def file_handoff(
        self, box_id: str, *, why: str, url: str | None = None, now: datetime | None = None
    ) -> tuple[Handoff, bool]:
        """`box_id` needs a person on its screen. Whether it was news, with it.

        One open per agent: filed again while one is open, that one takes the
        newer reason, page and run, and keeps when it was first filed, so a
        hand-back after the first still clears it. Filed during a run, it names
        the run; one reused for a different run is due an email again
        (`notice_for`), so a stale conversation's handoff can't swallow a run's.
        """
        why = why.strip()
        url = url.strip() if isinstance(url, str) and url.strip() else None
        if not why:
            raise ValueError("say why: what the person is to do on the screen, in a line")
        if len(why) > HANDOFF_WHY_MAX:
            raise ValueError(f"the reason is at most {HANDOFF_WHY_MAX} characters")
        if url is not None and (
            len(url) > HANDOFF_URL_MAX
            or not url.startswith(("https://", "http://"))
            or any(c.isspace() for c in url)
        ):
            raise ValueError(
                f"the page is an http(s) address of at most {HANDOFF_URL_MAX} characters"
            )
        with self._conn.transaction(guard="handoffs"):
            box = self._get_box_or_raise(box_id)
            if box.status in BOX_TERMINAL:
                raise UnknownEntityError(f"box {box_id!r} has been destroyed")
            live = self.live_run(box.id)
            row = self._conn.execute(
                "SELECT id FROM handoffs WHERE box_id = ? AND status = 'open' "
                "ORDER BY created_at LIMIT 1",
                (box.id,),
            ).fetchone()
            if row is not None:
                self._conn.execute(
                    "UPDATE handoffs SET why = ?, url = ?, run_id = COALESCE(?, run_id) "
                    "WHERE id = ?",
                    (why, url, live.id if live else None, row["id"]),
                )
                handoff_id, new = row["id"], False
            else:
                handoff_id, new = f"ho-{uuid.uuid4().hex[:12]}", True
                self._conn.execute(
                    "INSERT INTO handoffs (id, box_id, org_id, client_id, why, url, run_id, "
                    "status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)",
                    (
                        handoff_id,
                        box.id,
                        box.org,
                        box.client,
                        why,
                        url,
                        live.id if live else None,
                        _instant(now) if now else _utcnow(),
                    ),
                )
        return self._get_handoff_or_raise(handoff_id), new

    def get_handoff(self, handoff_id: str) -> Handoff | None:
        row = self._conn.execute("SELECT * FROM handoffs WHERE id = ?", (handoff_id,)).fetchone()
        return _handoff_from_row(row) if row else None

    def list_handoffs(
        self,
        *,
        org: str,
        client: str | None = None,
        box: str | None = None,
        open_only: bool = True,
        limit: int = 200,
    ) -> list[Handoff]:
        """`org`'s handoffs, or one client's or one agent's, oldest first: the
        open ones, or with `open_only=False` the latest of every kind."""
        where, args = ["org_id = ?"], [org]
        if client is not None:
            where.append("client_id = ?")
            args.append(client)
        if box is not None:
            where.append("box_id = ?")
            args.append(box)
        if open_only:
            where.append("status = 'open'")
            order = "created_at ASC, id"
        else:
            order = "created_at DESC, id"
        rows = self._conn.execute(
            f"SELECT * FROM handoffs WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?",
            (*args, limit),
        ).fetchall()
        return [_handoff_from_row(r) for r in rows]

    def open_handoff_of_run(self, run_id: str) -> Handoff | None:
        """The handoff `run_id` is waiting on, if it filed one still open."""
        row = self._conn.execute(
            "SELECT * FROM handoffs WHERE run_id = ? AND status = 'open' "
            "ORDER BY created_at LIMIT 1",
            (run_id,),
        ).fetchone()
        return _handoff_from_row(row) if row else None

    def hand_back_handoffs(
        self, box_id: str, *, since: datetime, by: str | None = None, now: datetime | None = None
    ) -> list[Handoff]:
        """A person handed `box_id`'s screen back at `since`: what that answered.

        Only handoffs filed before it: a hand-back from before the agent asked
        did nothing about what it asked. Saying it again changes nothing.
        """
        with self._conn.transaction(guard="handoffs"):
            ids = [
                r["id"]
                for r in self._conn.execute(
                    "SELECT id FROM handoffs WHERE box_id = ? AND status = 'open' "
                    "AND created_at < ?",
                    (box_id, _instant(since)),
                ).fetchall()
            ]
            for handoff_id in ids:
                self._conn.execute(
                    "UPDATE handoffs SET status = 'handed_back', closed_at = ?, closed_by = ? "
                    "WHERE id = ?",
                    (_instant(now) if now else _utcnow(), by, handoff_id),
                )
        return [self._get_handoff_or_raise(i) for i in ids]

    def dismiss_handoff(self, handoff_id: str, *, by: str, now: datetime | None = None) -> Handoff:
        """The agency won't be going on the screen for this. Open ones only."""
        with self._conn.transaction(guard="handoffs"):
            current = self._get_handoff_or_raise(handoff_id)
            if current.status != "open":
                raise ValueError(f"handoff {handoff_id!r} is {current.status.replace('_', ' ')}")
            self._conn.execute(
                "UPDATE handoffs SET status = 'dismissed', closed_at = ?, closed_by = ? "
                "WHERE id = ?",
                (_instant(now) if now else _utcnow(), by, handoff_id),
            )
        return self._get_handoff_or_raise(handoff_id)

    def expire_handoffs(self, run_id: str, *, now: datetime | None = None) -> list[Handoff]:
        """`run_id` ended with its handoff still open: nobody is left to continue."""
        with self._conn.transaction(guard="handoffs"):
            ids = [
                r["id"]
                for r in self._conn.execute(
                    "SELECT id FROM handoffs WHERE run_id = ? AND status = 'open'", (run_id,)
                ).fetchall()
            ]
            if ids:
                self._conn.execute(
                    "UPDATE handoffs SET status = 'expired', closed_at = ? "
                    "WHERE run_id = ? AND status = 'open'",
                    (_instant(now) if now else _utcnow(), run_id),
                )
        return [self._get_handoff_or_raise(i) for i in ids]

    #: An email is due on a row never emailed, or emailed about another run.
    _NOTICE_DUE = "(notified_at IS NULL OR COALESCE(notice_for, '') <> COALESCE(run_id, ''))"
    #: Nothing about this agent was emailed since the cutoff (the rate limit).
    _NOTICE_QUIET = (
        "NOT EXISTS (SELECT 1 FROM handoffs AS sent WHERE sent.box_id = handoffs.box_id "
        "AND sent.notified_at > ?)"
    )

    def handoffs_to_notify(self, *, older_than: datetime, quiet_since: datetime) -> list[Handoff]:
        """Open handoffs filed before `older_than` that are due an email, on
        agents nobody was emailed about since `quiet_since`, oldest first, in
        every org. An agent's next one waits for the quiet, rather than mailing
        an agency every time the agent asks."""
        rows = self._conn.execute(
            f"SELECT * FROM handoffs WHERE status = 'open' AND {self._NOTICE_DUE} "
            f"AND created_at <= ? AND {self._NOTICE_QUIET} ORDER BY created_at, id",
            (_instant(older_than), _instant(quiet_since)),
        ).fetchall()
        return [_handoff_from_row(r) for r in rows]

    def claim_handoff_notice(
        self, handoff_id: str, *, now: datetime, quiet_since: datetime
    ) -> tuple[str | None, str | None] | None:
        """Mark `handoff_id` as emailed about its run, if it is due and its agent
        has been quiet: what it said before, for `release_handoff_notice`, to the
        one caller who gets to send it; None to anyone else."""
        with self._conn.transaction(guard="handoffs"):
            row = self._conn.execute(
                f"SELECT notified_at, notice_for FROM handoffs WHERE id = ? AND status = 'open' "
                f"AND {self._NOTICE_DUE} AND {self._NOTICE_QUIET}",
                (handoff_id, _instant(quiet_since)),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE handoffs SET notified_at = ?, notice_for = COALESCE(run_id, '') "
                "WHERE id = ?",
                (_instant(now), handoff_id),
            )
        return row["notified_at"], row["notice_for"]

    def release_handoff_notice(
        self, handoff_id: str, before: tuple[str | None, str | None] = (None, None)
    ) -> None:
        """The email could not be sent: put back what the claim replaced."""
        self._conn.execute(
            "UPDATE handoffs SET notified_at = ?, notice_for = ? WHERE id = ?",
            (*before, handoff_id),
        )

    def park_run(
        self,
        handoff_id: str,
        *,
        session: str | None,
        reply: str,
        steps: dict[str, Any],
        now: datetime | None = None,
    ) -> Handoff:
        """The run `handoff_id` was filed in waits for it, holding no delivery:
        what it needs to carry on is kept with the handoff (`runner`)."""
        with self._conn.transaction(guard="handoffs"):
            self._get_handoff_or_raise(handoff_id)
            self._conn.execute(
                "UPDATE handoffs SET parked_at = ?, resumed_at = NULL, run_session = ?, "
                "run_reply = ?, run_steps_json = ? WHERE id = ?",
                (
                    _instant(now) if now else _utcnow(),
                    session,
                    reply,
                    json.dumps(steps),
                    handoff_id,
                ),
            )
        return self._get_handoff_or_raise(handoff_id)

    def parked_handoffs(self) -> list[Handoff]:
        """Handoffs a run is parked on and nobody has picked up, oldest first,
        whose run is still running, in every org."""
        rows = self._conn.execute(
            "SELECT handoffs.* FROM handoffs JOIN tasks ON tasks.id = handoffs.run_id "
            "WHERE handoffs.parked_at IS NOT NULL AND handoffs.resumed_at IS NULL "
            "AND tasks.status = 'running' ORDER BY handoffs.parked_at, handoffs.id"
        ).fetchall()
        return [_handoff_from_row(r) for r in rows]

    def claim_parked(self, handoff_id: str, *, now: datetime | None = None) -> bool:
        """Pick a parked run up again, if nobody has: True for the one caller who may."""
        taken = self._conn.execute(
            "UPDATE handoffs SET resumed_at = ? WHERE id = ? AND parked_at IS NOT NULL "
            "AND resumed_at IS NULL RETURNING id",
            (_instant(now) if now else _utcnow(), handoff_id),
        ).fetchone()
        return taken is not None

    def _get_handoff_or_raise(self, handoff_id: str) -> Handoff:
        found = self.get_handoff(handoff_id)
        if found is None:
            raise UnknownEntityError(f"no handoff with id {handoff_id!r}")
        return found

    # -- a run's approvals (FLOTTA-147) ------------------------------------

    def ask_approval(
        self,
        run_id: str,
        *,
        request_id: str,
        command: str | None,
        description: str | None,
        choices: list[str],
        expires_at: datetime,
        now: datetime | None = None,
    ) -> RunApproval:
        """Record that `run_id`'s agent is waiting for a person's answer.

        Asked twice, by the same request, the first stands: Hermes can repeat
        an open question, and it is still one question.
        """
        with self._conn.transaction(guard="run_approvals"):
            run = self._get_run_or_raise(run_id)
            row = self._conn.execute(
                "SELECT id FROM run_approvals WHERE run_id = ? AND request_id = ?",
                (run_id, request_id),
            ).fetchone()
            if row is not None:
                approval_id = row["id"]
            else:
                approval_id = f"a-{uuid.uuid4().hex[:12]}"
                self._conn.execute(
                    "INSERT INTO run_approvals (id, run_id, box_id, org_id, client_id, "
                    "request_id, command, description, choices_json, asked_at, expires_at, "
                    "held_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting')",
                    (
                        approval_id,
                        run.id,
                        run.box_id,
                        run.org,
                        run.client,
                        request_id,
                        command,
                        description,
                        json.dumps(list(choices)),
                        _instant(now) if now else _utcnow(),
                        _instant(expires_at),
                        _instant(now) if now else _utcnow(),
                    ),
                )
        return self._get_approval_or_raise(approval_id)

    def answer_approval(
        self, approval_id: str, choice: str, *, by: str, now: datetime | None = None
    ) -> RunApproval:
        """A person's answer. Once only, while it waits, has time left, and its
        delivery is still listening for the answer."""
        moment = now or datetime.now(UTC)
        with self._conn.transaction(guard="run_approvals"):
            current = self._get_approval_or_raise(approval_id)
            # Instants are stored in one format (`_instant`), so they compare as text.
            if current.status != "waiting" or current.expires_at <= _instant(moment):
                raise ApprovalClosedError(f"approval {approval_id!r} is {current.status}")
            held = self._conn.execute(
                "SELECT held_at FROM run_approvals WHERE id = ?", (approval_id,)
            ).fetchone()["held_at"]
            if held < _instant(moment - timedelta(seconds=APPROVAL_HELD_S)):
                raise ApprovalClosedError(
                    f"nothing is listening for approval {approval_id!r}'s answer: "
                    "the run that asked has lost its conversation"
                )
            self._conn.execute(
                "UPDATE run_approvals SET status = 'answered', choice = ?, answered_by = ?, "
                "answered_at = ? WHERE id = ?",
                (choice, by, _instant(moment), approval_id),
            )
        return self._get_approval_or_raise(approval_id)

    def hold_approvals(self, run_id: str, *, now: datetime | None = None) -> None:
        """`run_id`'s delivery still holds its socket: its approvals can be answered."""
        with self._conn.transaction(guard="run_approvals"):
            self._conn.execute(
                "UPDATE run_approvals SET held_at = ? WHERE run_id = ? AND status = 'waiting'",
                (_instant(now) if now else _utcnow(), run_id),
            )

    def mark_delivered(self, approval_id: str, *, now: datetime | None = None) -> None:
        """The answer reached the box."""
        with self._conn.transaction(guard="run_approvals"):
            self._conn.execute(
                "UPDATE run_approvals SET delivered_at = ? WHERE id = ?",
                (_instant(now) if now else _utcnow(), approval_id),
            )

    def expire_approvals(self, run_id: str, *, now: datetime | None = None) -> list[RunApproval]:
        """Close `run_id`'s approvals the box never heard an answer to: its
        conversation has ended, and the box was told no on the way out.

        That includes one answered too late to be carried, so the row says
        what the box was actually told.
        """
        unheard = (
            "run_id = ? AND (status = 'waiting' OR (status = 'answered' AND delivered_at IS NULL))"
        )
        with self._conn.transaction(guard="run_approvals"):
            ids = [
                r["id"]
                for r in self._conn.execute(
                    f"SELECT id FROM run_approvals WHERE {unheard}", (run_id,)
                ).fetchall()
            ]
            if ids:
                self._conn.execute(
                    f"UPDATE run_approvals SET status = 'expired', answered_at = ? WHERE {unheard}",
                    (_instant(now) if now else _utcnow(), run_id),
                )
        return [self._get_approval_or_raise(i) for i in ids]

    def settle_approval(
        self,
        run_id: str,
        request_id: str,
        *,
        choice: str | None,
        by: str | None,
        now: datetime | None = None,
    ) -> RunApproval | None:
        """A conversation's approval settled on its own socket (FLOTTA-166).

        `choice` is what the person there answered, which the box has already
        heard, so it is answered and delivered at once. None is the box
        withdrawing it (`request.cancel`), as it does when its own timeout
        denies it. Only a waiting one changes: an answer from outside that got
        there first stands. None when the run never recorded `request_id`.
        """
        moment = _instant(now) if now else _utcnow()
        with self._conn.transaction(guard="run_approvals"):
            row = self._conn.execute(
                "SELECT id, status FROM run_approvals WHERE run_id = ? AND request_id = ?",
                (run_id, request_id),
            ).fetchone()
            if row is None:
                return None
            if row["status"] == "waiting":
                if choice is None:
                    self._conn.execute(
                        "UPDATE run_approvals SET status = 'expired', answered_at = ? WHERE id = ?",
                        (moment, row["id"]),
                    )
                else:
                    self._conn.execute(
                        "UPDATE run_approvals SET status = 'answered', choice = ?, "
                        "answered_by = ?, answered_at = ?, delivered_at = ? WHERE id = ?",
                        (choice, by, moment, moment, row["id"]),
                    )
        return self._get_approval_or_raise(row["id"])

    def asked_in(self, approval: RunApproval) -> tuple[str, dict[str, Any]]:
        """Where `approval` was asked: its run's trigger and input (FLOTTA-166).

        Read within the approval's own org, so it says nothing of anyone else's.
        """
        row = self._conn.execute(
            "SELECT trigger_kind, input_json FROM tasks WHERE id = ? AND org_id = ?",
            (approval.run_id, approval.org),
        ).fetchone()
        if row is None:
            return "run", {}
        given = json.loads(row["input_json"]) if row["input_json"] is not None else None
        return row["trigger_kind"] or "run", given if isinstance(given, dict) else {}

    def chat_run_of(self, run_id: str, box_id: str) -> Run:
        """`box_id`'s chat run `run_id`, or `UnknownEntityError`: the door names
        the box whose socket it heard, and nothing else is its to touch."""
        run = self.get_run(run_id)
        if run is None or run.box_id != box_id or run.trigger_kind != "chat":
            raise UnknownEntityError(f"no chat run {run_id!r} on box {box_id!r}")
        return run

    def get_approval(self, approval_id: str) -> RunApproval | None:
        row = self._conn.execute(
            "SELECT * FROM run_approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        return _approval_from_row(row) if row else None

    def client_window(
        self,
        org: str,
        client: str,
        since: datetime,
        until: datetime,
        *,
        exclude_kinds: Sequence[str] = (),
    ) -> ClientWindow:
        """What touched one client in `[since, until)` (M16.3, `flotta.client_audit`).

        Each kind of row is read once, by when it started or ended inside the
        window, so a run made before it and finished in it is there. Capped at
        `WINDOW_ROWS` a kind: a window is at most a quarter (`MAX_WINDOW`).
        """
        lo, hi = _instant(since), _instant(until)
        boxes = self.list_boxes_in(org, client)
        cap = WINDOW_ROWS
        where = (
            "org_id = ? AND client_id = ? AND trigger_kind IS NOT NULL AND "
            "((created_at >= ? AND created_at < ?) OR (finished_at >= ? AND finished_at < ?))"
        )
        params: list[Any] = [org, client, lo, hi, lo, hi]
        if exclude_kinds:
            where += f" AND trigger_kind NOT IN ({','.join('?' * len(exclude_kinds))})"
            params.extend(exclude_kinds)
        runs = [
            _run_from_row(r)
            for r in self._conn.execute(
                f"SELECT * FROM tasks WHERE {where} ORDER BY created_at LIMIT ?", (*params, cap)
            ).fetchall()
        ]
        hidden = set()
        if exclude_kinds:
            # An approval asked in a conversation goes with it. A request does
            # not: its client's people see their requests (FLOTTA-174), with
            # who asked left out by the reader (`flotta.client_audit`).
            hidden = {
                str(r["id"])
                for r in self._conn.execute(
                    f"SELECT id FROM tasks WHERE org_id = ? AND client_id = ? "
                    f"AND trigger_kind IN ({','.join('?' * len(exclude_kinds))})",
                    (org, client, *exclude_kinds),
                ).fetchall()
            }
        approvals = [
            a
            for a in (
                _approval_from_row(r)
                for r in self._conn.execute(
                    "SELECT * FROM run_approvals WHERE org_id = ? AND client_id = ? "
                    "AND answered_at >= ? AND answered_at < ? ORDER BY answered_at LIMIT ?",
                    (org, client, lo, hi, cap),
                ).fetchall()
            )
            if a.run_id not in hidden
        ]
        requests = [
            _request_from_row(r)
            for r in self._conn.execute(
                "SELECT * FROM requests WHERE org_id = ? AND client_id = ? AND "
                "((created_at >= ? AND created_at < ?) OR (decided_at >= ? AND decided_at < ?)) "
                "ORDER BY created_at LIMIT ?",
                (org, client, lo, hi, lo, hi, cap),
            ).fetchall()
        ]
        pulls = [
            _pull_from_row(r)
            for r in self._conn.execute(
                "SELECT * FROM pull_requests WHERE org_id = ? AND client_id = ? AND "
                "((opened_at >= ? AND opened_at < ?) OR (merged_at >= ? AND merged_at < ?)) "
                "ORDER BY opened_at LIMIT ?",
                (org, client, lo, hi, lo, hi, cap),
            ).fetchall()
        ]
        events: list[Event] = []
        if boxes:
            marks = ",".join("?" * len(boxes))
            events = [
                _event_from_row(r)
                for r in self._conn.execute(
                    f"SELECT * FROM events WHERE entity_kind = 'box' AND entity_id IN ({marks}) "
                    "AND ts >= ? AND ts < ? ORDER BY ts, id LIMIT ?",
                    (*[b.id for b in boxes], lo, hi, cap),
                ).fetchall()
            ]
        return ClientWindow(
            org=org,
            client=client,
            since=lo,
            until=hi,
            boxes=boxes,
            runs=runs,
            approvals=approvals,
            requests=requests,
            pulls=pulls,
            events=events,
            capped=any(len(rows) >= cap for rows in (runs, approvals, requests, pulls, events)),
        )

    def client_month_counts(
        self, org: str, client: str, since: datetime, until: datetime
    ) -> dict[str, Any]:
        """What a client's report adds up for `[since, until)`, counted here, not
        from capped rows: a busy month's numbers are its own (M16.3).

        Runs by agent, kind and status, made in the window; approvals answered,
        requests made and decided, pull requests merged in it.
        """
        lo, hi = _instant(since), _instant(until)
        runs = [
            {
                "box": str(r["box_id"]),
                "kind": str(r["trigger_kind"]),
                "status": str(r["status"]),
                "n": int(r["n"]),
            }
            for r in self._conn.execute(
                "SELECT box_id, trigger_kind, status, COUNT(*) AS n FROM tasks "
                "WHERE org_id = ? AND client_id = ? AND trigger_kind IS NOT NULL "
                "AND created_at >= ? AND created_at < ? "
                "GROUP BY box_id, trigger_kind, status",
                (org, client, lo, hi),
            ).fetchall()
        ]

        def count(sql: str, *args: Any) -> int:
            row = self._conn.execute(sql, (org, client, *args)).fetchone()
            return int(row["n"]) if row is not None else 0

        return {
            "runs": runs,
            "approvals_answered": count(
                "SELECT COUNT(*) AS n FROM run_approvals WHERE org_id = ? AND client_id = ? "
                "AND answered_at >= ? AND answered_at < ?",
                lo,
                hi,
            ),
            "requests_made": count(
                "SELECT COUNT(*) AS n FROM requests WHERE org_id = ? AND client_id = ? "
                "AND created_at >= ? AND created_at < ?",
                lo,
                hi,
            ),
            "requests_approved": count(
                "SELECT COUNT(*) AS n FROM requests WHERE org_id = ? AND client_id = ? "
                "AND status = 'approved' AND decided_at >= ? AND decided_at < ?",
                lo,
                hi,
            ),
            "requests_declined": count(
                "SELECT COUNT(*) AS n FROM requests WHERE org_id = ? AND client_id = ? "
                "AND status = 'declined' AND decided_at >= ? AND decided_at < ?",
                lo,
                hi,
            ),
            "pulls_merged": count(
                "SELECT COUNT(*) AS n FROM pull_requests WHERE org_id = ? AND client_id = ? "
                "AND merged_at >= ? AND merged_at < ?",
                lo,
                hi,
            ),
        }

    def run_approvals(self, run_id: str) -> list[RunApproval]:
        """`run_id`'s approvals, in the order they were asked."""
        rows = self._conn.execute(
            "SELECT * FROM run_approvals WHERE run_id = ? ORDER BY asked_at, id", (run_id,)
        ).fetchall()
        return [_approval_from_row(r) for r in rows]

    def waiting_approvals(
        self,
        *,
        org: str,
        client: str | None = None,
        boxes: list[str] | None = None,
        now: datetime | None = None,
    ) -> list[RunApproval]:
        """`org`'s approvals still waiting for an answer, oldest first: only
        those a delivery is listening for, since nothing else can be answered.

        `org` is always required, as in `list_runs`. `boxes`, when given, keeps
        only those agents' approvals.
        """
        moment = now or datetime.now(UTC)
        where = ["org_id = ?", "status = 'waiting'", "expires_at > ?", "held_at >= ?"]
        params: list[Any] = [
            org,
            _instant(moment),
            _instant(moment - timedelta(seconds=APPROVAL_HELD_S)),
        ]
        if client is not None:
            where.append("client_id = ?")
            params.append(client)
        if boxes is not None:
            if not boxes:
                return []
            where.append(f"box_id IN ({','.join('?' * len(boxes))})")
            params.extend(boxes)
        rows = self._conn.execute(
            f"SELECT * FROM run_approvals WHERE {' AND '.join(where)} ORDER BY asked_at, id",
            params,
        ).fetchall()
        return [_approval_from_row(r) for r in rows]

    def boxes_awaiting_answers(self, *, now: datetime | None = None) -> set[str]:
        """Agents with a question to a person still open (FLOTTA-200): an
        approval waiting, not yet expired, whose run's socket is still held.

        Across every org, since idle sleep is: an agent waiting on a person is
        not idle, whoever the person is. Held, as `waiting_approvals` reads it,
        so a turn whose door died stops counting within `APPROVAL_HELD_S`
        rather than keeping its agent billing until the approval expires.
        """
        moment = now or datetime.now(UTC)
        rows = self._conn.execute(
            "SELECT DISTINCT box_id FROM run_approvals "
            "WHERE status = 'waiting' AND expires_at > ? AND held_at >= ?",
            (_instant(moment), _instant(moment - timedelta(seconds=APPROVAL_HELD_S))),
        ).fetchall()
        return {r["box_id"] for r in rows}

    def approvals_to_notify(self, *, older_than: datetime, now: datetime) -> list[RunApproval]:
        """Approvals still waiting and answerable, asked before `older_than`, whose
        people have not been emailed yet (FLOTTA-167), oldest first, in every org.

        Answerable as `waiting_approvals` means it: not past its time, and held,
        so an email never points at something Home won't list.
        """
        rows = self._conn.execute(
            "SELECT * FROM run_approvals WHERE status = 'waiting' AND notified_at IS NULL "
            "AND asked_at <= ? AND expires_at > ? AND held_at >= ? ORDER BY asked_at, id",
            (
                _instant(older_than),
                _instant(now),
                _instant(now - timedelta(seconds=APPROVAL_HELD_S)),
            ),
        ).fetchall()
        return [_approval_from_row(r) for r in rows]

    def claim_approval_notice(self, approval_id: str, *, now: datetime) -> bool:
        """Mark `approval_id` as emailed, if nobody has: True for the one caller
        who gets to send it. Two control planes overlapping on a deploy can't
        both send."""
        taken = self._conn.execute(
            "UPDATE run_approvals SET notified_at = ? WHERE id = ? AND notified_at IS NULL "
            "RETURNING id",
            (_instant(now), approval_id),
        ).fetchone()
        return taken is not None

    def release_approval_notice(self, approval_id: str) -> None:
        """The email could not be sent: the next sweep may try again."""
        self._conn.execute(
            "UPDATE run_approvals SET notified_at = NULL WHERE id = ?", (approval_id,)
        )

    def _get_approval_or_raise(self, approval_id: str) -> RunApproval:
        approval = self.get_approval(approval_id)
        if approval is None:
            raise UnknownEntityError(f"no approval with id {approval_id!r}")
        return approval

    def _get_run_or_raise(self, run_id: str) -> Run:
        run = self.get_run(run_id)
        if run is None:
            raise UnknownEntityError(f"no run with id {run_id!r}")
        return run

    # -- events ------------------------------------------------------------

    def add_event(
        self,
        entity_kind: EntityKind,
        entity_id: str,
        type: str,
        payload: dict[str, Any] | None = None,
    ) -> Event:
        """Record an event against a box, a workspace or a task.

        Polymorphic ``(entity_kind, entity_id)`` rather than three nullable
        foreign keys, so one timeline query serves all three tiers. SQLite
        cannot enforce a foreign key on a polymorphic column, so existence is
        checked here instead — the `UnknownEntityError` a caller sees is the
        same either way, it is just raised by us rather than by the driver.
        """
        if entity_kind not in _STATUSES:
            raise InvalidStatusError(
                f"unknown entity kind {entity_kind!r}; expected one of {sorted(_STATUSES)}"
            )
        self._require(entity_kind, entity_id)
        payload_json = json.dumps(payload) if payload is not None else None
        # `execute_returning_id`, not `lastrowid`: Postgres has no lastrowid,
        # and `currval` is per-session state waiting to be wrong. The seam uses
        # the cheapest correct thing on each engine — SQLite's cursor id, and
        # `RETURNING id` on Postgres.
        event_id = self._conn.execute_returning_id(
            "INSERT INTO events (entity_kind, entity_id, ts, type, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (entity_kind, entity_id, _utcnow(), type, payload_json),
        )
        row = self._conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if row is None:  # pragma: no cover - would mean the insert vanished
            raise StoreError(f"event {event_id} disappeared immediately after insert")
        return _event_from_row(row)

    def get_events(self, entity_kind: EntityKind, entity_id: str) -> list[Event]:
        """Events for one entity in insertion order. Raises on unknown ids."""
        self._require(entity_kind, entity_id)
        rows = self._conn.execute(
            "SELECT * FROM events WHERE entity_kind = ? AND entity_id = ? ORDER BY id",
            (entity_kind, entity_id),
        ).fetchall()
        return [_event_from_row(r) for r in rows]

    def get_box_timeline(self, box_id: str) -> list[Event]:
        """Everything that happened to a box, its workspaces and its tasks.

        The box-scoped view a human actually wants: "what has this agent been
        doing?" spans all three tiers, and per-tier queries would make the
        caller reassemble an ordering the store can produce directly.
        """
        self._require("box", box_id)
        rows = self._conn.execute(
            """
            SELECT * FROM events
             WHERE (entity_kind = 'box' AND entity_id = ?)
                OR (entity_kind = 'task'
                    AND entity_id IN (SELECT id FROM tasks WHERE box_id = ?))
                OR (entity_kind = 'workspace'
                    AND entity_id IN (SELECT id FROM workspaces WHERE box_id = ?))
             ORDER BY id
            """,
            (box_id, box_id, box_id),
        ).fetchall()
        return [_event_from_row(r) for r in rows]

    # -- internal ----------------------------------------------------------

    def _require(self, kind: EntityKind, entity_id: str) -> None:
        getter = {
            "box": self._get_box_or_raise,
            "workspace": self._get_workspace_or_raise,
            "task": self._get_task_or_raise,
        }[kind]
        getter(entity_id)

    def _require_workspace_of(self, box_id: str, workspace_id: str) -> Workspace:
        """The workspace must exist *and* belong to this box.

        Checking only existence would let a task attach to another box's
        workspace — harmless while nothing creates workspaces, and a
        cross-box credential leak the moment the tier is real: a workspace
        carries a scoped token issued for *its* box.
        """
        workspace = self._get_workspace_or_raise(workspace_id)
        if workspace.box_id != box_id:
            raise UnknownEntityError(
                f"workspace {workspace_id!r} belongs to box {workspace.box_id!r}, not {box_id!r}"
            )
        return workspace

    def _get_box_or_raise(self, box_id: str) -> Box:
        box = self.get_box(box_id)
        if box is None:
            raise UnknownEntityError(f"no box with id {box_id!r}")
        return box

    def _get_workspace_or_raise(self, workspace_id: str) -> Workspace:
        workspace = self.get_workspace(workspace_id)
        if workspace is None:
            raise UnknownEntityError(f"no workspace with id {workspace_id!r}")
        return workspace

    def _get_task_or_raise(self, task_id: str) -> Task:
        task = self.get_task(task_id)
        if task is None:
            raise UnknownEntityError(f"no task with id {task_id!r}")
        return task


def _box_from_row(row: db.Row) -> Box:
    return Box(
        id=row["id"],
        name=row["name"],
        status=row["status"],
        endpoint=row["endpoint"],
        created_at=row["created_at"],
        destroyed_at=row["destroyed_at"],
        org=row["org_id"],
        client=row["client_id"],
        # `get`: a store read part-way through its migrations, before 34, has
        # no screens yet, which is no screen.
        screen=bool(row.get("screen") or 0),
        # Before 42, every agent is Hermes on the fleet's image.
        runtime=row.get("runtime") or "hermes",
        image=row.get("image"),
        # Before 43, no agent says what it was made from.
        template=row.get("template"),
        # Before 60, every agent follows the platform and nobody has looked.
        auto_update=None if row.get("auto_update") is None else bool(row.get("auto_update")),
        seen_image=row.get("seen_image"),
        seen_image_at=row.get("seen_image_at"),
    )


def _org_from_row(row: db.Row) -> Org:
    return Org(
        id=row["id"],
        name=row["name"],
        created_at=row["created_at"],
        status=row["status"],
        decline_reason=row["decline_reason"],
        # `get`: a store read part-way through its migrations, before 29 (the
        # migration tests do), has no limits yet, which is no limit.
        max_clients=row.get("max_clients"),
        max_seats=row.get("max_seats"),
        max_agents=row.get("max_agents"),
        # Before 52, no embeds and no caps.
        max_embeds=row.get("max_embeds"),
        embed_caps=row.get("embed_caps"),
        suspended_at=row.get("suspended_at"),
        suspend_reason=row.get("suspend_reason"),
        suspended_by=row.get("suspended_by"),
        spend_ceiling_eur_nano=_maybe_int(row.get("spend_ceiling_eur_nano")),
        spend_ceiling_set_at=row.get("spend_ceiling_set_at"),
        billing_period_from=row.get("billing_period_from"),
        # `get`: a store read part-way through its migrations. Before 41 it has
        # not been closed, before 42 custom images are off, and before 47 it
        # has no plan, which is no plan.
        closed_at=row.get("closed_at"),
        closed_by=row.get("closed_by"),
        custom_images=bool(row.get("custom_images") or 0),
        plan=row.get("plan"),
        plan_interval=row.get("plan_interval"),
        utm_source=row.get("utm_source"),
        utm_medium=row.get("utm_medium"),
        utm_campaign=row.get("utm_campaign"),
        visitor_id=row.get("visitor_id"),
        trial_from=row.get("trial_from"),
        trial_until=row.get("trial_until"),
        price_until=row.get("price_until"),
        price_notice_at=row.get("price_notice_at"),
    )


def _embed_key_from_row(row: db.Row) -> EmbedKey:
    return EmbedKey(
        id=row["id"],
        box_id=row["box_id"],
        public_key=row["public_key"],
        created_at=row["created_at"],
        revoked_at=row["revoked_at"],
    )


def _embed_conversation_from_row(row: db.Row) -> EmbedConversation:
    return EmbedConversation(
        id=row["id"],
        box_id=row["box_id"],
        visitor_id=row["visitor_id"],
        origin=row["origin"],
        page_url=row["page_url"],
        started_at=row["started_at"],
        last_at=row["last_at"],
        turn_count=int(row["turn_count"]),
        address_hash=row["address_hash"],
    )


def _embed_message_from_row(row: db.Row) -> EmbedMessage:
    try:
        citations = json.loads(row["citations_json"] or "[]")
    except ValueError:
        citations = []
    if not isinstance(citations, list):
        citations = []
    return EmbedMessage(
        id=row["id"],
        box_id=row["box_id"],
        conversation_id=row["conversation_id"],
        role=row["role"],
        text=row["text"],
        citations=[c for c in citations if isinstance(c, dict)],
        created_at=row["created_at"],
        turn_id=row["turn_id"],
        interrupted=bool(row["interrupted"]),
    )


#: The soft threshold of a spend ceiling: the owner is told at 80%, as for a budget.
CEILING_SOFT_PCT = 0.8


def ceiling_id(org_id: str) -> str:
    """The id a spend ceiling's events and refusals go by. No budget row has it."""
    return f"ceiling:{org_id}"


def ceiling_budget(org: Org) -> Budget | None:
    """The org's spend ceiling as an org-wide budget that pauses, or `None` for none.

    Never stored in `budgets`, so no owner's budget route can reach it: it is
    the org row's, set by billing or the operator (FLOTTA-241).
    """
    if org.spend_ceiling_eur_nano is None:
        return None
    return Budget(
        id=ceiling_id(org.id),
        org=org.id,
        client=None,
        box=None,
        period="billing",
        limit_eur_nano=org.spend_ceiling_eur_nano,
        soft_pct=CEILING_SOFT_PCT,
        action="pause",
        fallback_model=None,
        updated_at=org.spend_ceiling_set_at or "",
        ceiling=True,
    )


def _no_ceiling(org_id: str) -> Budget:
    """What the event for a ceiling removed is recorded against."""
    return Budget(
        id=ceiling_id(org_id),
        org=org_id,
        client=None,
        box=None,
        period="billing",
        limit_eur_nano=0,
        soft_pct=CEILING_SOFT_PCT,
        action="pause",
        fallback_model=None,
        updated_at="",
        ceiling=True,
    )


def _maybe_int(value: Any) -> int | None:
    """A BIGINT that Postgres may hand back as a Decimal."""
    return None if value is None else int(value)


def _client_from_row(row: db.Row) -> Client:
    return Client(org=row["org_id"], id=row["id"], name=row["name"], created_at=row["created_at"])


def _user_from_row(row: db.Row) -> User:
    return User(
        id=row["id"],
        email=row["email"],
        name=row["name"],
        created_at=row["created_at"],
        disabled_at=row["disabled_at"],
    )


def _budget_event_from_row(row: db.Row) -> BudgetEvent:
    return BudgetEvent(
        id=row["id"],
        org=row["org_id"],
        client=row["client_id"],
        box=row["box_id"],
        budget=row["budget_id"],
        type=row["type"],
        period_start=row["period_start"],
        payload=json.loads(row["payload"]),
        ts=row["ts"],
    )


def _client_report_from_row(row: db.Row) -> ClientReport:
    sent = row["recipients_sent_json"]
    return ClientReport(
        org=row["org_id"],
        client=row["client_id"],
        period=row["period"],
        note=row["note"],
        version=row["version"],
        status=row["status"],
        sent_at=row["sent_at"],
        sent_by=row["sent_by"],
        recipients_sent=list(json.loads(sent)) if sent else None,
        updated_at=row["updated_at"],
    )


def _org_alerts_from_row(row: db.Row) -> OrgAlerts:
    return OrgAlerts(
        org=row["org_id"],
        alert_email=row["alert_email"],
        webhook_url=row["webhook_url"],
        webhook_nonce=row["webhook_nonce"],
        updated_at=row["updated_at"],
    )


def _alert_delivery_from_row(row: db.Row) -> AlertDelivery:
    return AlertDelivery(
        id=row["id"],
        org=row["org_id"],
        event_id=row["event_id"],
        channel=row["channel"],
        target=row["target"],
        status=row["status"],
        attempts=row["attempts"],
        next_attempt_at=row["next_attempt_at"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        finished_at=row["finished_at"],
    )


def _membership_from_row(row: db.Row) -> Membership:
    return Membership(
        user_id=row["user_id"],
        org=row["org_id"],
        client=row["client_id"],
        role=row["role"],
        created_at=row["created_at"],
    )


def _link_from_row(row: db.Row) -> LoginLink:
    return LoginLink(
        email=row["email"],
        purpose=row["purpose"],
        org=row["org_id"],
        client=row["client_id"],
        role=row["role"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        org_name=row["org_name"],
        token_hash=row["token_hash"],
        plan=row.get("plan"),
        plan_interval=row.get("plan_interval"),
        utm_source=row.get("utm_source"),
        utm_medium=row.get("utm_medium"),
        utm_campaign=row.get("utm_campaign"),
        visitor_id=row.get("visitor_id"),
    )


def _attribution_from_link(link: LoginLink) -> Any:
    """The plan and campaign a sign-up link carried, if it carried any."""
    from flotta.founding import Attribution

    if not any(
        (
            link.plan,
            link.plan_interval,
            link.utm_source,
            link.utm_medium,
            link.utm_campaign,
            link.visitor_id,
        )
    ):
        return None
    return Attribution(
        plan=link.plan,
        interval=link.plan_interval,
        utm_source=link.utm_source,
        utm_medium=link.utm_medium,
        utm_campaign=link.utm_campaign,
        visitor_id=link.visitor_id,
    )


def _session_from_row(row: db.Row) -> Session:
    return Session(
        id_hash=row["id_hash"],
        user_id=row["user_id"],
        org=row["org_id"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        read_only=bool(row["read_only"]),
    )


def normalize_email(value: str) -> str:
    """An email address as the store keeps it: trimmed and lowercased.

    Lowercasing the local part is not what the RFC says, and is what every
    mail provider people actually use does. Two accounts for `Ana@x.com` and
    `ana@x.com` would be one person locked out of the other.
    """
    v = (value or "").strip().lower()
    if len(v) > EMAIL_MAX or not _EMAIL.match(v):
        raise InvalidAccountError(f"{value!r} is not an email address")
    return v


def secret_hash(secret: str) -> str:
    """What the store keys a link or session on in place of its secret.

    SHA-256, unsalted: the secret is 256 random bits, so there is nothing for
    a salt or a slow hash to protect against, and the lookup must be exact.
    """
    return hashlib.sha256(secret.encode()).hexdigest()


def _new_secret() -> str:
    return secrets.token_urlsafe(32)


def _stamp(moment: datetime) -> str:
    """A UTC timestamp at a fixed precision, so two of them sort as times."""
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


#: A box name is a DNS label, and 63 is that standard's limit for one.
BOX_NAME_MAX = 63

#: Lowercase letters, digits and hyphens; a hyphen may not start or end it.
_BOX_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


#: An org or client id is a DNS label too — and it shares the box's: from
#: M11.5 a box is reached at `<box>--<client>--<org>`, which has to fit in one
#: 63-character label, and on Fly in an app name after this fleet's prefix.
#: Sixteen each leaves a box about twenty. Ids are immutable, so this is the
#: one moment the budget can be set.
TENANT_ID_MAX = 16

#: What a person calls an org or a client. Not an address, so any text.
TENANT_NAME_MAX = 100


def validate_tenant_id(value: str, *, kind: Literal["org", "client"]) -> str:
    """An org or client id, or a refusal explaining why it could not be one.

    The same label rule as a box name, minus `--`, which joins the parts of an
    address, and with a tighter length for the same reason.
    """
    a_kind = "an org" if kind == "org" else "a client"
    v = (value or "").strip()
    if not v:
        raise InvalidTenantError(f"{a_kind} needs an id")
    if len(v) > TENANT_ID_MAX:
        raise InvalidTenantError(
            f"{v!r} is {len(v)} characters; {a_kind} id is part of every address "
            f"under it, so it has at most {TENANT_ID_MAX}"
        )
    if not _BOX_NAME.match(v):
        raise InvalidTenantError(
            f"{v!r} cannot be {a_kind} id: it is part of an address, so lowercase "
            "letters, digits and dashes, not starting or ending with a dash"
        )
    if "--" in v:
        raise InvalidTenantError(
            f"{v!r} cannot be {a_kind} id: `--` separates the parts of an address"
        )
    return v


def _tenant_name(value: str, *, kind: Literal["org", "client"]) -> str:
    a_kind = "an org" if kind == "org" else "a client"
    v = (value or "").strip()
    if not v:
        raise InvalidTenantError(f"{a_kind} needs a name")
    if len(v) > TENANT_NAME_MAX:
        raise InvalidTenantError(f"{a_kind} name has at most {TENANT_NAME_MAX} characters")
    import unicodedata

    # A name is put in front of people: a page's header, a report email's
    # sender (M16.8). A line break there could start a header of its own.
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in v):
        raise InvalidTenantError(f"{a_kind} name is one line of text, with no control characters")
    return v


def box_label(name: str, *, org: str, client: str) -> str:
    """The address a box called `name` in `org`'s `client` would have.

    Validated whole: the name as a box name, the ids as tenant ids, and the
    joined label against the one-label limit — the parts can each be legal and
    the sum too long. Before any row or substrate call, like the name check.
    """
    name = validate_box_name(name)
    # The cleaned values, not the arguments: an id is stripped of surrounding
    # whitespace, and a label composed from the raw one would name a Fly app
    # `support--acme-- agency-x ` while the row says `support--acme--agency-x`.
    org = validate_tenant_id(org, kind="org")
    client = validate_tenant_id(client, kind="client")
    label = address.compose(name, org=org, client=client)
    if len(label) > address.LABEL_MAX:
        raise InvalidBoxNameError(
            f"{name!r} is too long for client {client!r} of org {org!r}: its address "
            f"would be {label!r} ({len(label)} characters, max {address.LABEL_MAX}), "
            f"which leaves {address.LABEL_MAX - len(label) + len(name)} for the name"
        )
    return label


def validate_box_name(name: str) -> str:
    """A box name, or a refusal explaining why it could not be one.

    **The name is the address**, and in two independent senses — which is what
    makes this a domain rule rather than a substrate detail:

    - a box is reached at ``<name>.<domain>``, so the name is a DNS label; and
      the door lowercases the host it receives, so a box recorded as ``Eng-f``
      is unreachable at ``Eng-f.flotta.dev`` *and* at ``eng-f.flotta.dev`` —
      the lookup finds no such box either way;
    - on Fly the name becomes part of an app name, which admits the same
      characters for the same reason.

    Two substrates and a hostname agreeing is not a coincidence to abstract
    over; it is one constraint, and the store is where every caller meets it.

    Surrounding whitespace is stripped rather than refused — it is invisible,
    almost never meant, and ``POST /api/boxes`` already strips it. Everything
    else is refused rather than corrected: silently lowercasing ``Eng-f``
    would mean the name the caller typed is not the name they got, and the
    address they were told about is not the one that answers.
    """
    value = (name or "").strip()
    if not value:
        raise InvalidBoxNameError("an agent needs a name")

    if len(value) > BOX_NAME_MAX:
        raise InvalidBoxNameError(
            f"{value!r} is {len(value)} characters; a name is an address, "
            f"so it has to fit in a DNS label ({BOX_NAME_MAX})"
        )

    if _BOX_NAME.match(value):
        if "--" in value:
            # `--` joins an address's parts (`flotta.address`): a box called
            # `support--acme--agency` in the default org would hold the address
            # of `support` in another org's client.
            raise InvalidBoxNameError(
                f"{value!r} cannot be an address: `--` separates an agent from "
                "its client and org in an address (`support--acme--agency`), so "
                f"a name cannot contain it — try {re.sub('-{2,}', '-', value)!r}"
            )
        return value

    # The overwhelmingly common miss is case, and it is worth naming the fix
    # rather than restating the rule — the first person to hit this typed
    # `Eng-f`, spent a provision on it and lost the name.
    suggestion = value.strip().lower().replace("_", "-").replace(" ", "-")
    hint = f" — try {suggestion!r}" if _BOX_NAME.match(suggestion) else ""
    raise InvalidBoxNameError(
        f"{value!r} cannot be an address: an agent name is lowercase letters, "
        f"digits and dashes, and cannot start or end with a dash" + hint
    )


#: Why a tenant's agent gets no repository (FLOTTA-83). `$FLOTTA_GITHUB_TOKEN`
#: is the operator's own token, and the credential a box is handed *is* that
#: token whatever repository it asked for, so a grant to another org's agent
#: would put the operator's GitHub on that agency's machine. An org connecting
#: its own GitHub (FLOTTA-22) is what lifts it, for that account's repositories.
AGENCY_GITHUB_UNAVAILABLE = (
    "GitHub access for this repository is not available yet: connect the GitHub "
    "account that owns it first. The fleet's GitHub token is the operator's own."
)


class GitHubAlreadyConnectedError(ValueError):
    """An installation that already belongs to someone else (FLOTTA-22)."""


def reaches_fleet_github(org: str) -> bool:
    """Whether an org's agents may use the fleet's GitHub token: the operator's only."""
    return org == DEFAULT_ORG


def normalise_repo(repo: str) -> str:
    """Anything that names a GitHub repository → `owner/name`.

    Accepts what a person or an agent would actually type: a slug, an https
    URL, an ssh URL, with or without `.git`. They all mean one repository, and
    a grant table that treated them as different entries would hand out access
    or refuse it depending on how the caller happened to spell it.
    """
    value = (repo or "").strip()
    if not value:
        raise ValueError("a repository grant needs a repository")

    for prefix in ("git@github.com:", "ssh://git@github.com/"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    else:
        for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
            if value.startswith(prefix):
                value = value[len(prefix) :]
                break

    value = value.removesuffix(".git").strip("/")
    parts = [p for p in value.split("/") if p]
    if len(parts) != 2:
        raise ValueError(
            f"{repo!r} does not name a repository as owner/name (got {len(parts)} path segment(s))"
        )
    return "/".join(parts).lower()


def _installation_from_row(row: db.Row) -> GitHubInstallation:
    return GitHubInstallation(
        installation_id=row["installation_id"],
        org=row["org"],
        client=row["client"],
        account=row["account"],
        account_type=row["account_type"],
        connected_by=row["connected_by"],
        connected_at=row["connected_at"],
        connected_login=row["connected_login"],
        connected_user_id=row["connected_user_id"],
        connected_name=row["connected_name"],
    )


def _workspace_from_row(row: db.Row) -> Workspace:
    return Workspace(
        id=row["id"],
        box_id=row["box_id"],
        status=row["status"],
        endpoint=row["endpoint"],
        repo=row["repo"],
        created_at=row["created_at"],
        destroyed_at=row["destroyed_at"],
    )


def _task_from_row(row: db.Row) -> Task:
    return Task(
        id=row["id"],
        box_id=row["box_id"],
        workspace_id=row["workspace_id"],
        prompt=row["prompt"],
        status=row["status"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        result=json.loads(row["result_json"]) if row["result_json"] is not None else None,
        cost_estimate=row["cost_estimate"],
    )


def _run_from_row(row: db.Row) -> Run:
    return Run(
        id=row["id"],
        box_id=row["box_id"],
        org=row["org_id"],
        client=row["client_id"],
        trigger_kind=row["trigger_kind"],
        trigger_id=row["trigger_id"],
        prompt=row["prompt"],
        input=json.loads(row["input_json"]) if row["input_json"] is not None else None,
        status=row["status"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        output=json.loads(row["output_json"]) if row["output_json"] is not None else None,
        steps=json.loads(row["steps_json"]) if row["steps_json"] is not None else None,
        approval_count=int(row["approval_count"]),
        error_class=row["error_class"],
        resolved_at=row["resolved_at"],
        resolved_by=row["resolved_by"],
        resolved_note=row["resolved_note"],
    )


#: Runs an agent may have waiting before its triggers' next ones are dropped.
TRIGGER_QUEUE_CAP = 3

#: Characters a trigger's prompt may be: what the agent is told, each time.
MAX_TRIGGER_PROMPT = 8000


#: Characters a trigger's name may be: a title on a client's list of work.
MAX_TRIGGER_NAME = 80


def _trigger_name(name: str | None) -> str | None:
    """A trigger's name as it is kept: one line, its spaces run together, or
    None for none given. It is shown to a client's people, so it is a title
    and not a place for instructions: a line break is refused, not folded,
    since whoever sent one meant more than a name.

    So is every other control or format character, as in a client's name
    (`_tenant_name`): a line or paragraph separator is a line break by another
    name, a direction override shows a name backwards, and Postgres refuses a
    NUL with an error that is no `ValueError`. Said of "a name", since a
    webhook has one too.
    """
    if name is None:
        return None
    if not isinstance(name, str):
        raise ValueError("a name is text: what people will see it called")
    import unicodedata

    if any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in name):
        raise ValueError("a name is one line of text, with no control characters")
    name = " ".join(name.split())
    if len(name) > MAX_TRIGGER_NAME:
        raise ValueError(f"a name is at most {MAX_TRIGGER_NAME} characters")
    return name or None


def _trigger_prompt(prompt: str) -> str:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("a schedule needs a prompt: what the agent is to do each time")
    if len(prompt) > MAX_TRIGGER_PROMPT:
        raise ValueError(f"a schedule's prompt is at most {MAX_TRIGGER_PROMPT} characters")
    return prompt.strip()


def _api_key_from_row(row: db.Row) -> ApiKey:
    return ApiKey(
        id=row["id"],
        org=row["org_id"],
        client=row["client_id"],
        box_id=row["box_id"],
        name=row["name"],
        prefix=row["prefix"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        revoked_at=row["revoked_at"],
    )


def _notification_setting_from_row(row: db.Row) -> NotificationSetting:
    return NotificationSetting(
        org=row["org_id"],
        event=row["event"],
        channel=row["channel"],
        enabled=bool(row["enabled"]),
        audience=row["audience"],
        updated_at=row["updated_at"],
        updated_by=row["updated_by"],
    )


def _request_from_row(row: db.Row) -> WorkRequest:
    raw = row["verdict_json"]
    return WorkRequest(
        id=row["id"],
        box_id=row["box_id"],
        org=row["org_id"],
        client=row["client_id"],
        title=row["title"],
        details=row["details"],
        run_id=row["run_id"],
        session_id=row["session_id"],
        asked_by=row["asked_by"],
        kind=row["kind"],
        complexity=row["complexity"],
        priority=row["priority"],
        within=row["within"],
        verdict=json.loads(raw) if raw else None,
        judge_error=row["judge_error"],
        status=row["status"],
        auto=bool(row["auto"]),
        why=row["why"],
        decided_by=row["decided_by"],
        decided_at=row["decided_at"],
        note=row["note"],
        work_run_id=row["work_run_id"],
        created_at=row["created_at"],
        resolved_at=row["resolved_at"],
        resolved_by=row["resolved_by"],
        resolved_note=row["resolved_note"],
    )


def _pull_from_row(row: db.Row) -> PullRequest:
    return PullRequest(
        id=row["id"],
        box_id=row["box_id"],
        org=row["org_id"],
        client=row["client_id"],
        repo=row["repo"],
        number=int(row["number"]),
        url=row["url"],
        title=row["title"],
        author_login=row["author_login"],
        head_ref=row["head_ref"],
        base_ref=row["base_ref"],
        state=row["state"],
        draft=bool(row["draft"]),
        review_state=row["review_state"],
        opened_at=row["opened_at"],
        merged_at=row["merged_at"],
        merged_by=row["merged_by"],
        merged_by_person=row["merged_by_person"],
        closed_at=row["closed_at"],
        reported_at=row["reported_at"],
        checked_at=row["checked_at"],
        check_error=row["check_error"],
        feedback_seen_at=row["feedback_seen_at"],
        followups=int(row["followups"] or 0),
        followup_run_id=row["followup_run_id"],
        merge_sha=row["merge_sha"],
        run_id=row["run_id"],
        deploy_state=row["deploy_state"],
        deploy_environment=row["deploy_environment"],
        deploy_url=row["deploy_url"],
        deployed_at=row["deployed_at"],
        deploy_production=bool(row["deploy_production"]),
    )


def _trigger_from_row(row: db.Row) -> Trigger:
    return Trigger(
        id=row["id"],
        org=row["org_id"],
        client=row["client_id"],
        box_id=row["box_id"],
        kind=row["kind"],
        cron=row["cron"],
        tz=row["tz"],
        prompt=row["prompt"],
        enabled=bool(row["enabled"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        last_fired_at=row["last_fired_at"],
        name=row["name"],
    )


def _approval_from_row(row: db.Row) -> RunApproval:
    return RunApproval(
        id=row["id"],
        run_id=row["run_id"],
        box_id=row["box_id"],
        org=row["org_id"],
        client=row["client_id"],
        request_id=row["request_id"],
        command=row["command"],
        description=row["description"],
        choices=json.loads(row["choices_json"]),
        asked_at=row["asked_at"],
        expires_at=row["expires_at"],
        status=row["status"],
        choice=row["choice"],
        answered_by=row["answered_by"],
        answered_at=row["answered_at"],
    )


def _artifact_from_row(row: db.Row) -> Artifact:
    return Artifact(
        id=row["id"],
        box_id=row["box_id"],
        org=row["org_id"],
        client=row["client_id"],
        run_id=row["run_id"],
        session_id=row["session_id"],
        client_sees=bool(row["client_sees"]),
        title=row["title"],
        name=row["name"],
        kind=row["kind"],
        entry=row["entry"],
        size=int(row["size"]),
        sha256=row["sha256"],
        status=row["status"],
        note=row["note"],
        decided_by=row["decided_by"],
        decided_at=row["decided_at"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        bytes_gone_at=row["bytes_gone_at"],
    )


def _artifact_file_from_row(row: db.Row) -> ArtifactFile:
    return ArtifactFile(
        artifact_id=row["artifact_id"],
        org=row["org_id"],
        path=row["path"],
        size=int(row["size"]),
        content_type=row["content_type"],
        storage=row["storage"],
    )


def _handoff_from_row(row: db.Row) -> Handoff:
    return Handoff(
        id=row["id"],
        box_id=row["box_id"],
        org=row["org_id"],
        client=row["client_id"],
        why=row["why"],
        url=row["url"],
        run_id=row["run_id"],
        status=row["status"],
        created_at=row["created_at"],
        closed_at=row["closed_at"],
        closed_by=row["closed_by"],
        parked_at=row["parked_at"],
        resumed_at=row["resumed_at"],
        run_session=row["run_session"],
        run_reply=row["run_reply"],
        run_steps=json.loads(row["run_steps_json"]) if row["run_steps_json"] else None,
    )


def _meta_from_row(row: db.Row) -> BoxMeta:
    return BoxMeta(
        box_id=row["box_id"],
        display_name=row["display_name"],
        description=row["description"],
        instructions=row["instructions"],
        updated_at=row["updated_at"],
    )


def _upgrade_from_row(row: db.Row) -> Upgrade:
    return Upgrade(
        id=row["id"],
        box_id=row["box_id"],
        org_id=row["org_id"],
        image=row["image"],
        previous_image=row["previous_image"],
        reason=row["reason"],
        requested_by=row["requested_by"],
        rollout_id=row["rollout_id"],
        canary=bool(row["canary"]),
        state=row["state"],
        waiting=row["waiting"],
        waiting_since=row["waiting_since"],
        attempts=int(row["attempts"] or 0),
        snapshot_id=row["snapshot_id"],
        detail=row["detail"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
    )


def _rollout_from_row(row: db.Row) -> Rollout:
    return Rollout(
        id=row["id"],
        image=row["image"],
        hermes_ref=row["hermes_ref"],
        build_id=row["build_id"],
        state=row["state"],
        requested_by=row["requested_by"],
        error=row["error"],
        created_at=row["created_at"],
        finished_at=row["finished_at"],
    )


def _lease_from_row(row: db.Row) -> Lease:
    return Lease(
        box_id=row["box_id"],
        holder=row["holder"],
        what=row["what"],
        acquired_at=row["acquired_at"],
        expires_at=row["expires_at"],
    )


def _parse_utc(value: str) -> datetime:
    """An ISO timestamp as an aware UTC moment; an unreadable one is the far past."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=UTC)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _same_image_ref(a: str, b: str) -> bool:
    """Two image references name the same image: digests if both have one, else the tag.

    The store's copy of `provision._same_image`, which the store cannot import.
    Fly reports `repo:tag@sha256:...` where a request may say `repo:tag`.
    """
    a, b = a.strip(), b.strip()
    if "@" in a and "@" in b:
        return a.split("@", 1)[1] == b.split("@", 1)[1]
    return a.split("@", 1)[0] == b.split("@", 1)[0]


def _build_from_row(row: db.Row) -> Build:
    raw_after = row.get("after_json")
    try:
        after = json.loads(raw_after) if raw_after else None
    except ValueError:
        after = None
    return Build(
        id=row["id"],
        hermes_ref=row["hermes_ref"],
        status=row["status"],
        image=row["image"],
        error=row["error"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        # Before 60, a build was every agent onto it, and nobody tested it.
        after=after if isinstance(after, dict) else None,
        commit=row.get("commit_sha"),
        requested_by=row.get("requested_by"),
        test_state=row.get("test_state"),
        tested=row.get("tested"),
    )


def _hermes_test_from_row(row: db.Row) -> HermesTest:
    try:
        ids = json.loads(row["upgrade_ids"] or "[]")
    except ValueError:
        ids = []
    return HermesTest(
        id=row["id"],
        hermes_ref=row["hermes_ref"],
        state=row["state"],
        image=row["image"],
        detail=row["detail"],
        error=row["error"],
        upgrade_ids=[str(i) for i in ids] if isinstance(ids, list) else [],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        finished_at=row["finished_at"],
    )


def _event_from_row(row: db.Row) -> Event:
    payload = json.loads(row["payload_json"]) if row["payload_json"] is not None else None
    return Event(
        id=row["id"],
        entity_kind=row["entity_kind"],
        entity_id=row["entity_id"],
        ts=row["ts"],
        type=row["type"],
        payload=payload,
    )
