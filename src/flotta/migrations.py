"""Schema migrations — the change the store could not absorb until now (M11).

The schema was `CREATE TABLE IF NOT EXISTS`, re-run on every open, and that
carried the store a long way: a new *table* appears on an existing fleet by
itself. A new *column* does not, and the store's comments said so five times
while routing every feature around it — `box_repos`, `settings`, `builds`,
`box_meta` and `box_models` are all side tables for that reason, and idle sleep
reads the event log rather than a `last_active_at` column.

Tenancy is the change that cannot be routed around: every box gets an org and a
client, and a side table for *ownership* would make every query a join that is
one forgotten clause away from a leak. So this is the machinery `box_meta`'s
comment said to build "if a real column change ever becomes unavoidable".

## How it fits the schema that already exists

**The `CREATE TABLE IF NOT EXISTS` script stays, as the baseline.** Every store
in existence — a fresh file, the live Postgres on Render, a laptop that last ran
months ago with half the tables — converges on it at open, exactly as before.
On Postgres it runs under an advisory lock (`Connection.schema_lock`): `CREATE
TABLE IF NOT EXISTS` is not safe there against a session creating the same
missing table, which is exactly what every worker does on the first open after
a table is added. Migrations are numbered steps *on top of* that baseline, each recorded in
`schema_migrations` when it is applied. So the baseline is frozen for the
tables it has: a column change to one of them is a migration from now on, or a
fresh store and an upgraded one would disagree.

**They run at open, like the baseline does.** The CLI opens a store per
command, and the control plane on its first open in a process, so there is no
"deploy, then remember to migrate" step to forget, and the single-operator path
stays one command. A deploy is a new process, so a new migration runs on its
first request. **The control plane's later Postgres opens only connect**
(FLOTTA-178, `control.app._store_factory`): preparing on every request held the
schema lock each time and queued every request behind every other one. Don't
put that back. SQLite is still prepared on every open.

**One transaction per migration, under a lock.** Two control-plane workers
opening the store at the same moment must not both apply step 3. Each pending
migration takes the `schema_migrations` guard (SQLite's `BEGIN IMMEDIATE`, a
Postgres table lock — the same mechanism as the concurrency caps), re-checks
that it is still pending, runs, and records itself in the same transaction, so
a step is either applied and recorded or neither. DDL is transactional on both
engines. A store with nothing pending takes no lock: one `SELECT` per open.

**Statements, not scripts.** `sqlite3.executescript` commits whatever
transaction is open before it runs, which would silently break the
all-or-nothing above. So a migration is a tuple of single statements.

## Rules for writing one

- **Additive, so the previous build still runs.** Render rolls back by starting
  the old image against the new schema. A new column needs a default or must
  be nullable; nothing is renamed or dropped in the same release that stops
  using it.
- **Never edit or renumber one that has merged.** A store that applied it
  keeps the old version. A recorded version whose name disagrees with this
  build's is refused at open, because it means two branches both took that
  number and one of them will never run.
- **Versions are contiguous from 1.** Checked at import.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

_log = logging.getLogger(__name__)

Dialect = str  # "sqlite" | "postgres"


class MigrationError(Exception):
    """The store's recorded migrations disagree with this build's."""


@dataclass(frozen=True, slots=True)
class Migration:
    """One numbered schema change.

    `steps` run on both engines unless `postgres` is given, in which case that
    runs there instead — for the rare statement the dialects spell differently.
    """

    version: int
    name: str
    steps: tuple[str, ...]
    postgres: tuple[str, ...] | None = None

    def statements(self, dialect: Dialect) -> tuple[str, ...]:
        if dialect == "postgres" and self.postgres is not None:
            return self.postgres
        return self.steps


def _tenancy(now: str) -> tuple[str, ...]:
    """Orgs, the clients inside them, and which client every box belongs to.

    An org is an agency and a client is one of its customers; a box belongs to
    exactly one client. Org and client ids become part of a box's address in
    M11.5 (`<box>--<client>--<org>.flotta.dev`), so they are immutable DNS
    labels, which `store.validate_tenant_id` enforces before any insert.

    Every box that exists already belongs to the default org's default client,
    which is the operator's own fleet. The column default says so for every
    row at once, and the two rows it points at are created here, in the same
    transaction, so no store ever has a box whose client does not exist.

    `boxes` gains plain columns, not a foreign key: SQLite refuses `ADD COLUMN
    … REFERENCES` with a non-NULL default while foreign keys are on, and they
    are. The store writes a box's tenancy, as it already validates the name.

    Deliberately not here: soft deletion, branding, keys, users. Each is a
    later migration when something reads it. A column with nothing at the
    other end is a window telling a lie, and adding one is cheap now.
    """
    return (
        """
        CREATE TABLE orgs (
            id          TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            created_at  TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE clients (
            org_id      TEXT NOT NULL REFERENCES orgs(id),
            id          TEXT NOT NULL,
            name        TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            PRIMARY KEY (org_id, id)
        )
        """,
        f"INSERT INTO orgs (id, name, created_at) VALUES ('default', 'Default', {now})",
        "INSERT INTO clients (org_id, id, name, created_at) "
        f"VALUES ('default', 'default', 'Default', {now})",
        "ALTER TABLE boxes ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default'",
        "ALTER TABLE boxes ADD COLUMN client_id TEXT NOT NULL DEFAULT 'default'",
        "CREATE INDEX idx_boxes_tenant ON boxes(org_id, client_id)",
    )


def _accounts() -> tuple[str, ...]:
    """People (M12): who may sign in, as what, and how they prove it.

    M11 gave every token an org and a client, but a token was still minted by
    hand and pasted. This is the other half of identity: a **user** is one
    email address, a **membership** is that user's role in one org (and in one
    client, for a client viewer), and a person may hold several — a dental
    practice that works with two agencies is a client viewer of both.

    `login_links` carries both sign-in links and invites; an invite is a link
    that also says which membership redeeming it creates. `sessions` are what
    a redeemed link becomes, and are revocable by deleting the row, which no
    signed token ever was.

    **Neither table holds a secret.** A link's secret is only ever in the
    email, a session's only in the web app's cookie; both tables key on the
    SHA-256 of it. A database dump, a backup or a log line of a row signs
    nobody in. `test_accounts.py` reads every table after creating both and
    fails if the secret appears anywhere.

    Deliberately not here, for the reason `_tenancy` gives: `orgs.status`
    (pending sign-ups, M12.4) and a session's last-seen time (M12.2) arrive
    with the code that reads them.
    """
    return (
        """
        CREATE TABLE users (
            id          TEXT PRIMARY KEY,
            email       TEXT NOT NULL UNIQUE,
            name        TEXT,
            created_at  TEXT NOT NULL,
            disabled_at TEXT
        )
        """,
        """
        CREATE TABLE memberships (
            user_id     TEXT NOT NULL REFERENCES users(id),
            org_id      TEXT NOT NULL REFERENCES orgs(id),
            client_id   TEXT,
            role        TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            PRIMARY KEY (user_id, org_id),
            FOREIGN KEY (org_id, client_id) REFERENCES clients(org_id, id)
        )
        """,
        "CREATE INDEX idx_memberships_org ON memberships(org_id)",
        """
        CREATE TABLE login_links (
            token_hash  TEXT PRIMARY KEY,
            email       TEXT NOT NULL,
            purpose     TEXT NOT NULL,
            org_id      TEXT,
            client_id   TEXT,
            role        TEXT,
            created_at  TEXT NOT NULL,
            expires_at  TEXT NOT NULL,
            used_at     TEXT
        )
        """,
        "CREATE INDEX idx_login_links_email ON login_links(email)",
        """
        CREATE TABLE sessions (
            id_hash      TEXT PRIMARY KEY,
            user_id      TEXT NOT NULL REFERENCES users(id),
            org_id       TEXT NOT NULL REFERENCES orgs(id),
            created_at   TEXT NOT NULL,
            expires_at   TEXT NOT NULL
        )
        """,
        "CREATE INDEX idx_sessions_user ON sessions(user_id)",
    )


def _sign_up() -> tuple[str, ...]:
    """Orgs that have not been approved yet (M12.4), and the sign-ups that make them.

    `orgs.status` is `pending` for an agency that signed itself up, `active`
    once the operator approves it, `declined` if not. Every org that exists
    already was made by the operator, so the default makes them all `active`
    and nothing about them changes. Only an `active` org creates an agent
    (`FleetStore.create_box`): a stranger signing up costs nothing until then.

    `login_links.org_name` is what a sign-up link carries besides the org id
    in `org_id`: the agency is created when the link is redeemed, which proves
    the address, not when it is asked for, which proves nothing.

    No `suspended` yet: nothing would set it, so nothing could read it.
    """
    return (
        "ALTER TABLE orgs ADD COLUMN status TEXT NOT NULL DEFAULT 'active'",
        "ALTER TABLE login_links ADD COLUMN org_name TEXT",
    )


def _view_as() -> tuple[str, ...]:
    """A session that only looks (M12.9): the operator viewing an agency as its owner.

    `sessions.read_only` is 1 for one. It acts in an org its holder does not
    belong to, so it is honoured only while they are still the operator, and
    the control plane refuses every request made with it that would change
    anything. Every session that exists already is an ordinary one.
    """
    return ("ALTER TABLE sessions ADD COLUMN read_only INTEGER NOT NULL DEFAULT 0",)


def _grant_source() -> tuple[str, ...]:
    """What a repository grant may spend (FLOTTA-22): `fleet_token` or `github_app`.

    Every grant that exists already was made for `$FLOTTA_GITHUB_TOKEN`, the only
    source there was, so that is the default. The credential path still refuses
    that token to any org but the operator's, whatever a row says.
    """
    return ("ALTER TABLE box_repos ADD COLUMN source TEXT NOT NULL DEFAULT 'fleet_token'",)


def _usage() -> tuple[str, ...]:
    """The meter's ledger and what it prices with (FLOTTA-87, M13.1).

    **`usage` is appended to and never rewritten**, so an invoice does not change
    when a price does. `cost_eur_nano` is NULL when a call could not be priced:
    the money is spent, so the row is kept, and `FleetStore.spend` counts it.
    Money is whole nanos (`flotta.pricing` says why). `currency` and
    `upstream_cost_nano` are what the call really cost, `eur_per_usd` the rate it
    was converted at, as text because a float would not be the rate it was.

    `key_scope` is which level's key paid (D19). `seconds` is for `machine` rows
    (M13.6) and `run_id` for M14. The idempotency key is one box's, so sharing
    one cannot lose another box's call.

    The client's index leads with the org, because a client id is only unique
    within its org. **`model_prices` is one row per change**, so "the price in
    force then" is the newest row no later than then.
    """
    return (
        """
        CREATE TABLE usage (
            id                  TEXT PRIMARY KEY,
            org_id              TEXT NOT NULL,
            client_id           TEXT NOT NULL,
            box_id              TEXT NOT NULL REFERENCES boxes(id),
            kind                TEXT NOT NULL CHECK (kind IN ('model', 'machine')),
            model               TEXT,
            upstream            TEXT,
            key_scope           TEXT NOT NULL DEFAULT 'fleet'
                                CHECK (key_scope IN ('fleet', 'org', 'client')),
            tokens_in           BIGINT NOT NULL DEFAULT 0,
            tokens_out          BIGINT NOT NULL DEFAULT 0,
            tokens_cached       BIGINT NOT NULL DEFAULT 0,
            latency_ms          BIGINT,
            seconds             BIGINT,
            currency            TEXT,
            upstream_cost_nano  BIGINT,
            eur_per_usd         TEXT,
            cost_eur_nano       BIGINT,
            run_id              TEXT,
            at                  TEXT NOT NULL,
            idempotency_key     TEXT NOT NULL,
            UNIQUE (box_id, idempotency_key),
            FOREIGN KEY (org_id, client_id) REFERENCES clients(org_id, id)
        )
        """,
        "CREATE INDEX idx_usage_org ON usage(org_id, at)",
        "CREATE INDEX idx_usage_client ON usage(org_id, client_id, at)",
        "CREATE INDEX idx_usage_box ON usage(box_id, at)",
        """
        CREATE TABLE model_prices (
            model              TEXT NOT NULL,
            valid_from         TEXT NOT NULL,
            input_nano_per_m   BIGINT NOT NULL,
            output_nano_per_m  BIGINT NOT NULL,
            cached_nano_per_m  BIGINT,
            currency           TEXT NOT NULL,
            source             TEXT NOT NULL,
            PRIMARY KEY (model, valid_from)
        )
        """,
    )


def _usage_outcome() -> tuple[str, ...]:
    """How a metered call ended (FLOTTA-88, M13.2).

    `usage.status` is the upstream's HTTP status, or the gateway's 502 if it could
    not be reached. `usage.estimated` is 1 when nothing reported the tokens, as
    when a stream is cut, so the counts are the gateway's estimate.
    """
    return (
        "ALTER TABLE usage ADD COLUMN status BIGINT",
        "ALTER TABLE usage ADD COLUMN estimated BIGINT NOT NULL DEFAULT 0",
    )


def _usage_cost_reported() -> tuple[str, ...]:
    """FLOTTA-115. 1 when the upstream's reply said what the call cost, 0 when the
    cost was worked out from a listed price, which can be too low."""
    return ("ALTER TABLE usage ADD COLUMN cost_reported BIGINT NOT NULL DEFAULT 0",)


def _budget_actions() -> tuple[str, ...]:
    """What a budget did (FLOTTA-91, M13.5).

    `usage.requested_model` is the model a call asked for when a downgrade sent it
    to another, which `usage.model` then names. `budget_events` is the client's
    timeline of it, and its key is what makes a threshold fire once a period. No
    foreign key to `budgets`: a budget can be removed and what it did stays.
    """
    return (
        "ALTER TABLE usage ADD COLUMN requested_model TEXT",
        """
        CREATE TABLE budget_events (
            id            TEXT PRIMARY KEY,
            org_id        TEXT NOT NULL REFERENCES orgs(id),
            client_id     TEXT,
            box_id        TEXT,
            budget_id     TEXT NOT NULL,
            type          TEXT NOT NULL,
            period_start  TEXT NOT NULL,
            payload       TEXT NOT NULL,
            ts            TEXT NOT NULL,
            UNIQUE (budget_id, type, period_start)
        )
        """,
        "CREATE INDEX idx_budget_events_org ON budget_events(org_id, ts)",
    )


def _budget_alerts() -> tuple[str, ...]:
    """Telling an org what its budgets did (FLOTTA-93, M13.7). See `flotta.alerts`.

    What is already on the timeline counts as told, so a deploy sends nothing about
    the past. `next_attempt_at` is whole seconds, so it compares as a number on any
    collation. `webhook_nonce` isn't a secret: the secret is derived from it and the
    signing key.
    """
    return (
        "ALTER TABLE budget_events ADD COLUMN alerts_queued_at TEXT",
        "UPDATE budget_events SET alerts_queued_at = ts",
        """
        CREATE TABLE org_alerts (
            org_id         TEXT PRIMARY KEY REFERENCES orgs(id),
            alert_email    TEXT,
            webhook_url    TEXT,
            webhook_nonce  TEXT,
            updated_at     TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE alert_deliveries (
            id               TEXT PRIMARY KEY,
            org_id           TEXT NOT NULL REFERENCES orgs(id),
            event_id         TEXT NOT NULL REFERENCES budget_events(id),
            channel          TEXT NOT NULL,
            target           TEXT NOT NULL,
            status           TEXT NOT NULL,
            attempts         INTEGER NOT NULL DEFAULT 0,
            next_attempt_at  BIGINT NOT NULL,
            last_error       TEXT,
            created_at       TEXT NOT NULL,
            finished_at      TEXT,
            UNIQUE (event_id, channel, target)
        )
        """,
        "CREATE INDEX idx_alert_deliveries_due ON alert_deliveries(status, next_attempt_at)",
        "CREATE INDEX idx_alert_deliveries_org ON alert_deliveries(org_id, created_at)",
    )


def _machine_meter_marks() -> tuple[str, ...]:
    """How far each box's machine time has been metered (FLOTTA-92, M13.6).

    With what it was, since a destroyed machine can't be asked. `flotta.metering`.
    """
    return (
        """
        CREATE TABLE machine_meter_marks (
            box_id         TEXT PRIMARY KEY REFERENCES boxes(id),
            metered_to     TEXT NOT NULL,
            machine_label  TEXT NOT NULL,
            region         TEXT,
            volume_gb      BIGINT
        )
        """,
    )


def _eur_rates() -> tuple[str, ...]:
    """FLOTTA-111. One row per change. The rate is text, as in `usage`, so it stays exact."""
    return (
        """
        CREATE TABLE eur_rates (
            valid_from   TEXT PRIMARY KEY,
            eur_per_usd  TEXT NOT NULL,
            as_of        TEXT NOT NULL,
            source       TEXT NOT NULL
        )
        """,
    )


def _budgets() -> tuple[str, ...]:
    """Limits on spend, checked before every model call (FLOTTA-89, M13.3).

    `client_id` NULL is org-wide, and `box_id` NULL is the whole client. One
    budget per scope and period: `id` is derived from them by the store, because a
    `UNIQUE` over nullable columns treats every NULL as different. The limit is
    whole nanos, because spend is compared against it exactly.
    """
    return (
        """
        CREATE TABLE budgets (
            id              TEXT PRIMARY KEY,
            org_id          TEXT NOT NULL REFERENCES orgs(id),
            client_id       TEXT,
            box_id          TEXT REFERENCES boxes(id),
            period          TEXT NOT NULL CHECK (period IN ('day', 'month')),
            limit_eur_nano  BIGINT NOT NULL CHECK (limit_eur_nano > 0),
            soft_pct        DOUBLE PRECISION NOT NULL DEFAULT 0.8,
            action          TEXT NOT NULL
                            CHECK (action IN ('notify', 'downgrade', 'pause', 'kill')),
            fallback_model  TEXT,
            updated_at      TEXT NOT NULL,
            FOREIGN KEY (org_id, client_id) REFERENCES clients(org_id, id)
        )
        """,
        "CREATE INDEX idx_budgets_org ON budgets(org_id)",
    )


# The shape `store._utcnow()` writes (`isoformat()` in UTC), spelled in each
# dialect, so a timestamp written here reads like every other one.
_NOW_SQLITE = "strftime('%Y-%m-%dT%H:%M:%f', 'now') || '+00:00'"
_NOW_POSTGRES = "to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US') || '+00:00'"


def _connected_person() -> tuple[str, ...]:
    """Who connected a GitHub account, as GitHub knows them (FLOTTA-105).

    Their agents author commits as `<id>+<login>@users.noreply.github.com`,
    the address GitHub attributes to the account, so a deploy that checks the
    author (Vercel does) sees a member of the team and not a box. All three
    are nullable: a row from before this knows nobody, and its agents commit
    as themselves, exactly as before.
    """
    return (
        "ALTER TABLE github_installations ADD COLUMN connected_login TEXT",
        "ALTER TABLE github_installations ADD COLUMN connected_user_id TEXT",
        "ALTER TABLE github_installations ADD COLUMN connected_name TEXT",
    )


def _mcp() -> tuple[str, ...]:
    """MCP servers through the gateway (FLOTTA-125): connections, grants, calls.

    - `mcp_connections`: an org's credential for one catalogue server, sealed
      (`flotta.sealed`), so a copy of the database is no copy of the key. `status`
      is `broken` once a provider refuses a refresh.
    - `mcp_oauth_flows`: a sign-in between its start and its claim, with the
      PKCE verifier sealed. Never the code or the tokens: those are traded
      inside the claim, by the person who started it (`flotta.mcp_oauth`).
    - `box_mcp_grants`: which servers an agent may call, which tools (JSON, or
      NULL for every tool the catalogue allows), and whether calls ask first.
    - `mcp_calls`: one row per tool call, refused ones too. The tool's name and
      what became of it, never its arguments or its result.

    The catalogue is not here: it is the operator's, a fleet setting (migration 24).
    """
    return (
        """
        CREATE TABLE mcp_connections (
            org_id        TEXT NOT NULL REFERENCES orgs(id),
            server        TEXT NOT NULL,
            kind          TEXT NOT NULL,
            credential    TEXT NOT NULL,
            status        TEXT NOT NULL,
            detail        TEXT,
            connected_by  TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL,
            PRIMARY KEY (org_id, server)
        )
        """,
        """
        CREATE TABLE mcp_oauth_flows (
            id            TEXT PRIMARY KEY,
            org_id        TEXT NOT NULL REFERENCES orgs(id),
            server        TEXT NOT NULL,
            subject       TEXT NOT NULL,
            sealed        TEXT NOT NULL,
            return_to     TEXT,
            created_at    TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE box_mcp_grants (
            box_id      TEXT NOT NULL REFERENCES boxes(id),
            server      TEXT NOT NULL,
            tools       TEXT,
            ask_first   INTEGER NOT NULL,
            updated_at  TEXT NOT NULL,
            PRIMARY KEY (box_id, server)
        )
        """,
        """
        CREATE TABLE mcp_calls (
            id          TEXT PRIMARY KEY,
            box_id      TEXT NOT NULL REFERENCES boxes(id),
            org_id      TEXT NOT NULL,
            client_id   TEXT NOT NULL,
            server      TEXT NOT NULL,
            tool        TEXT NOT NULL,
            status      TEXT NOT NULL,
            at          TEXT NOT NULL
        )
        """,
        "CREATE INDEX idx_mcp_calls_box ON mcp_calls(box_id, at)",
        "CREATE INDEX idx_mcp_calls_org ON mcp_calls(org_id, at)",
    )


def _mcp_clients() -> tuple[str, ...]:
    """A client's own MCP connection, ahead of its agency's (FLOTTA-125, slice 3).

    `mcp_connections` gains `client_id` in its key, with `''` for the agency's
    own: a key column can't be NULL in Postgres, and one table keeps one set of
    queries for both. Neither engine changes a primary key in place, so the
    table is made again and its rows copied, every one the org's. A flow says
    which client it is for (NULL for the org), and a call which connection
    served it (`org` or `client`; NULL for a call refused before one was read).
    """
    return (
        """
        CREATE TABLE mcp_connections_v2 (
            org_id        TEXT NOT NULL REFERENCES orgs(id),
            client_id     TEXT NOT NULL DEFAULT '',
            server        TEXT NOT NULL,
            kind          TEXT NOT NULL,
            credential    TEXT NOT NULL,
            status        TEXT NOT NULL,
            detail        TEXT,
            connected_by  TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL,
            PRIMARY KEY (org_id, client_id, server)
        )
        """,
        "INSERT INTO mcp_connections_v2 (org_id, client_id, server, kind, credential, status, "
        "detail, connected_by, created_at, updated_at) SELECT org_id, '', server, kind, "
        "credential, status, detail, connected_by, created_at, updated_at FROM mcp_connections",
        "DROP TABLE mcp_connections",
        "ALTER TABLE mcp_connections_v2 RENAME TO mcp_connections",
        "ALTER TABLE mcp_oauth_flows ADD COLUMN client_id TEXT",
        "ALTER TABLE mcp_calls ADD COLUMN account TEXT",
    )


def _mcp_catalogue() -> tuple[str, ...]:
    """The MCP catalogue edited in the console (FLOTTA-125).

    The list itself is a fleet setting, `FLOTTA_MCP_SERVERS`, beside the model
    list (`flotta.settings`). What a setting can't hold is here:

    - `mcp_server_secrets`: an operator's OAuth client secret per server, sealed
      (`flotta.sealed`). Set and removed over the API, never read back.
    - `mcp_connections.server_url`: the address a connection was made for, so an
      agency's credential is never sent to another one after the entry changes
      (`flotta.mcp.connection_usable`). The connections already there are bound
      right after this step, from the catalogue in force then
      (`FleetStore._bind_mcp_connections`): SQL can't read the environment it
      was in. One still NULL after that was for a server not offered then, and
      is never used: it has to be connected again.
    - `box_mcp_config_pending`: agents whose MCP config is behind their grants
      because they were asleep, written when they next wake (`provision.wake_box`).
    """
    return (
        """
        CREATE TABLE mcp_server_secrets (
            server        TEXT PRIMARY KEY,
            client_secret TEXT NOT NULL,
            updated_by    TEXT,
            updated_at    TEXT NOT NULL
        )
        """,
        "ALTER TABLE mcp_connections ADD COLUMN server_url TEXT",
        """
        CREATE TABLE box_mcp_config_pending (
            box_id      TEXT PRIMARY KEY REFERENCES boxes(id),
            since       TEXT NOT NULL
        )
        """,
    )


def _runs() -> tuple[str, ...]:
    """A task becomes a run (FLOTTA-146, M14.1; D23, `flotta.runs`).

    Columns on `tasks` rather than a `runs` table: a rename is not additive, and
    the events CHECK names `'task'`. `org_id` and `client_id` are copied from the
    box so a tenant's runs list without a join, and filled in here for rows from
    before. A row with a `trigger_kind` is a run; one without is a task, from
    before or from `create_task`. No cost or token columns: those are `usage`'s,
    summed by `run_id`, which gets its index here. `(box_id, started_at)` is
    for finding the run a model call was part of, which happens on every call.
    """
    return (
        "ALTER TABLE tasks ADD COLUMN org_id TEXT",
        "ALTER TABLE tasks ADD COLUMN client_id TEXT",
        "ALTER TABLE tasks ADD COLUMN trigger_kind TEXT",
        "ALTER TABLE tasks ADD COLUMN trigger_id TEXT",
        "ALTER TABLE tasks ADD COLUMN input_json TEXT",
        "ALTER TABLE tasks ADD COLUMN output_json TEXT",
        "ALTER TABLE tasks ADD COLUMN steps_json TEXT",
        "ALTER TABLE tasks ADD COLUMN approval_count BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE tasks ADD COLUMN error_class TEXT",
        "UPDATE tasks SET "
        "org_id = (SELECT org_id FROM boxes WHERE boxes.id = tasks.box_id), "
        "client_id = (SELECT client_id FROM boxes WHERE boxes.id = tasks.box_id)",
        "CREATE INDEX idx_tasks_tenant ON tasks(org_id, client_id, created_at)",
        "CREATE INDEX idx_usage_run ON usage(run_id)",
        "CREATE INDEX idx_tasks_box_started ON tasks(box_id, started_at)",
    )


def _run_approvals() -> tuple[str, ...]:
    """What a run's agent asked a person, and the answer (FLOTTA-147).

    A run is work nobody is watching, so its approval waits here for someone
    to answer it from outside the conversation. `request_id` is the box's own
    id for the question, which the control plane answers on the run's socket.
    `status` is `waiting`, `answered` or `expired`. `held_at` is the delivery
    saying it still holds the socket, so an answer has somewhere to go, and
    `delivered_at` is when the answer reached the box.
    """
    return (
        """
        CREATE TABLE run_approvals (
            id          TEXT PRIMARY KEY,
            run_id      TEXT NOT NULL REFERENCES tasks(id),
            box_id      TEXT NOT NULL,
            org_id      TEXT NOT NULL,
            client_id   TEXT NOT NULL,
            request_id  TEXT NOT NULL,
            command     TEXT,
            description TEXT,
            choices_json TEXT NOT NULL,
            asked_at    TEXT NOT NULL,
            expires_at  TEXT NOT NULL,
            status      TEXT NOT NULL,
            choice      TEXT,
            answered_by TEXT,
            answered_at TEXT,
            held_at     TEXT NOT NULL,
            delivered_at TEXT,
            UNIQUE (run_id, request_id)
        )
        """,
        "CREATE INDEX idx_run_approvals_waiting ON run_approvals(org_id, status, asked_at)",
    )


def _approval_notices() -> tuple[str, ...]:
    """When the people who can answer an approval were emailed (FLOTTA-167).

    Null until then. Set before the email goes, as a claim, and cleared again if
    it could not be sent, so the next sweep tries and no approval is told twice.
    """
    return ("ALTER TABLE run_approvals ADD COLUMN notified_at TEXT",)


def _pull_requests() -> tuple[str, ...]:
    """The pull requests agents open, and what each agent may do with its own
    (FLOTTA-171, FLOTTA-172).

    A row is made when a box reports a PR it opened (`flotta-pr report`, which
    the box's `gh` runs after `gh pr create`), from what GitHub says rather than
    what the box said, and kept up to date by `flotta.pulls`'s sweep. `state` is
    `open`, `closed` or `merged`; `review_state` the reviewers' standing verdict.

    `feedback_seen_at` is the newest review or comment already answered (or
    already there when the PR was reported), so one comment never starts two
    follow-ups; `followups` counts them and `followup_run_id` is the latest, so
    a second never starts while one is still going. `merged_by_person` is set
    when someone merged it from Flotta rather than GitHub.

    `box_pr_policy` holds the agency's choices for one agent. No row is the
    default: it may not merge its own PRs, and it does follow their reviews.
    """
    return (
        """
        CREATE TABLE pull_requests (
            id               TEXT PRIMARY KEY,
            box_id           TEXT NOT NULL REFERENCES boxes(id),
            org_id           TEXT NOT NULL,
            client_id        TEXT NOT NULL,
            repo             TEXT NOT NULL,
            number           INTEGER NOT NULL,
            url              TEXT NOT NULL,
            title            TEXT NOT NULL,
            author_login     TEXT,
            head_ref         TEXT,
            base_ref         TEXT,
            state            TEXT NOT NULL,
            draft            INTEGER NOT NULL DEFAULT 0,
            review_state     TEXT,
            opened_at        TEXT NOT NULL,
            merged_at        TEXT,
            merged_by        TEXT,
            merged_by_person TEXT,
            closed_at        TEXT,
            reported_at      TEXT NOT NULL,
            checked_at       TEXT,
            check_error      TEXT,
            feedback_seen_at TEXT NOT NULL,
            followups        INTEGER NOT NULL DEFAULT 0,
            followup_run_id  TEXT,
            UNIQUE (repo, number)
        )
        """,
        "CREATE INDEX idx_pull_requests_org ON pull_requests(org_id, state, opened_at)",
        "CREATE INDEX idx_pull_requests_box ON pull_requests(box_id)",
        """
        CREATE TABLE box_pr_policy (
            box_id         TEXT PRIMARY KEY REFERENCES boxes(id),
            may_merge      INTEGER NOT NULL DEFAULT 0,
            follow_reviews INTEGER NOT NULL DEFAULT 1,
            updated_at     TEXT NOT NULL
        )
        """,
    )


def _requests() -> tuple[str, ...]:
    """Work a client asked an agent for, judged before it starts (FLOTTA-173).

    The agent files one from a conversation (`flotta-request`); `run_id` is the
    turn it was filed in, and `session_id` / `asked_by` that turn's
    conversation and person. Jev's verdict is `kind`, `complexity` and
    `priority` (levels in `flotta.judge`), the whole answer in `verdict_json`,
    or `judge_error` when it could not be asked.

    `status` is `waiting` (for the agency), `approved` or `declined`; `auto`
    says an approval was the agent's level and Jev's, not a person's. More
    steps will come between filing and starting, so it is text, not a flag.
    `work_run_id` is the run an approval started, when the agent was not already
    on it in the conversation.

    `box_request_policy.auto_level` is the most complex work the agent may start
    on its own, `-1` for none; no row is `flotta.judge.DEFAULT_AUTO_LEVEL`.
    """
    return (
        """
        CREATE TABLE requests (
            id             TEXT PRIMARY KEY,
            box_id         TEXT NOT NULL REFERENCES boxes(id),
            org_id         TEXT NOT NULL,
            client_id      TEXT NOT NULL,
            title          TEXT NOT NULL,
            details        TEXT NOT NULL,
            run_id         TEXT,
            session_id     TEXT,
            asked_by       TEXT,
            kind           TEXT,
            complexity     INTEGER,
            priority       INTEGER,
            within         REAL,
            verdict_json   TEXT,
            judge_error    TEXT,
            status         TEXT NOT NULL,
            auto           INTEGER NOT NULL DEFAULT 0,
            why            TEXT NOT NULL,
            decided_by     TEXT,
            decided_at     TEXT,
            note           TEXT,
            work_run_id    TEXT,
            created_at     TEXT NOT NULL
        )
        """,
        "CREATE INDEX idx_requests_org ON requests(org_id, status, created_at)",
        "CREATE INDEX idx_requests_box ON requests(box_id, created_at)",
        """
        CREATE TABLE box_request_policy (
            box_id         TEXT PRIMARY KEY REFERENCES boxes(id),
            auto_level     INTEGER NOT NULL,
            min_confidence REAL NOT NULL,
            updated_at     TEXT NOT NULL
        )
        """,
    )


def _handoffs() -> tuple[str, ...]:
    """An agent saying it needs a person on its screen (FLOTTA-213).

    The agent files one (`flotta-handoff "<why>"`) on a sign-in, a 2FA prompt,
    a CAPTCHA or a payment. `run_id` is the run it was filed in, when there was
    one: a run that is not a conversation's turn waits for it rather than
    ending (`flotta.runner`). `url` is the page it was on, as the agent said.

    `status` is `open`, then `handed_back` (a person handed the screen back to
    the agent after it was filed), `dismissed` (the agency, by `closed_by`), or
    `expired` (its run ended first). `notified_at` is the email's claim, as on
    `run_approvals`, and `notice_for` the run that email was about: a row
    reused for another run is due an email again.

    A run that waits on it is **parked** (`parked_at`): it holds no delivery
    slot while it waits, and what it needs to carry on is kept here, the stored
    session (`run_session`), its steps so far (`run_steps_json`) and its reply
    (`run_reply`). `resumed_at` is the claim of whichever control plane picks
    it up again.
    """
    return (
        """
        CREATE TABLE handoffs (
            id           TEXT PRIMARY KEY,
            box_id       TEXT NOT NULL REFERENCES boxes(id),
            org_id       TEXT NOT NULL,
            client_id    TEXT NOT NULL,
            why          TEXT NOT NULL,
            url          TEXT,
            run_id       TEXT,
            status       TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            closed_at    TEXT,
            closed_by    TEXT,
            notified_at  TEXT,
            notice_for   TEXT,
            parked_at    TEXT,
            resumed_at   TEXT,
            run_session  TEXT,
            run_reply    TEXT,
            run_steps_json TEXT
        )
        """,
        "CREATE INDEX idx_handoffs_org ON handoffs(org_id, status, created_at)",
        "CREATE INDEX idx_handoffs_box ON handoffs(box_id, status)",
        "CREATE INDEX idx_handoffs_parked ON handoffs(parked_at, resumed_at)",
    )


def _triggers() -> tuple[str, ...]:
    """What starts a run on its own (FLOTTA-148): schedules now, webhooks next.

    `trigger_fires` holds each time a trigger fired, keyed by the trigger and
    the time, so a time fires once however many sweeps see it due: a retry,
    or a second control plane. `run_id` is NULL for a time that was skipped.
    `secret_nonce` is a webhook's (M14.4), and unused by a schedule.
    """
    return (
        """
        CREATE TABLE triggers (
            id            TEXT PRIMARY KEY,
            org_id        TEXT NOT NULL,
            client_id     TEXT NOT NULL,
            box_id        TEXT NOT NULL REFERENCES boxes(id),
            kind          TEXT NOT NULL,
            cron          TEXT,
            tz            TEXT,
            prompt        TEXT NOT NULL,
            secret_nonce  TEXT,
            enabled       INTEGER NOT NULL DEFAULT 1,
            created_by    TEXT,
            created_at    TEXT NOT NULL,
            last_fired_at TEXT
        )
        """,
        "CREATE INDEX idx_triggers_box ON triggers(box_id)",
        """
        CREATE TABLE trigger_fires (
            trigger_id TEXT NOT NULL REFERENCES triggers(id) ON DELETE CASCADE,
            fire_at    TEXT NOT NULL,
            run_id     TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (trigger_id, fire_at)
        )
        """,
    )


def _api_keys() -> tuple[str, ...]:
    """API keys (FLOTTA-150, M14.5): a client's own systems start one agent's runs.

    `secret_hash` is the key's SHA-256 (`store.secret_hash`), as for sessions
    and sign-in links: the key itself is shown once and kept nowhere. `prefix`
    is its first few characters, for telling keys apart in a list. Revoking
    sets `revoked_at`, and the row stays, so a run it started still says which
    key that was.
    """
    return (
        """
        CREATE TABLE api_keys (
            id           TEXT PRIMARY KEY,
            org_id       TEXT NOT NULL,
            client_id    TEXT NOT NULL,
            box_id       TEXT NOT NULL REFERENCES boxes(id),
            name         TEXT NOT NULL,
            secret_hash  TEXT NOT NULL UNIQUE,
            prefix       TEXT NOT NULL,
            created_by   TEXT,
            created_at   TEXT NOT NULL,
            last_used_at TEXT,
            revoked_at   TEXT
        )
        """,
        "CREATE INDEX idx_api_keys_box ON api_keys(box_id)",
    )


def _artifacts(postgres: bool) -> tuple[str, ...]:
    """Migration 58's statements (FLOTTA-316): the same tables on both engines,
    with each one's own binary type."""
    blob = "BYTEA" if postgres else "BLOB"
    return (
        """
        CREATE TABLE artifacts (
            id             TEXT PRIMARY KEY,
            box_id         TEXT NOT NULL,
            org_id         TEXT NOT NULL,
            client_id      TEXT NOT NULL,
            run_id         TEXT,
            session_id     TEXT,
            client_sees    INTEGER NOT NULL DEFAULT 0,
            title          TEXT NOT NULL,
            name           TEXT NOT NULL,
            kind           TEXT NOT NULL,
            entry          TEXT NOT NULL,
            size           BIGINT NOT NULL,
            sha256         TEXT NOT NULL,
            status         TEXT NOT NULL,
            note           TEXT,
            decided_by     TEXT,
            decided_at     TEXT,
            notified_at    TEXT,
            created_at     TEXT NOT NULL,
            expires_at     TEXT NOT NULL,
            bytes_gone_at  TEXT
        )
        """,
        "CREATE INDEX artifacts_box ON artifacts (box_id, created_at)",
        "CREATE INDEX artifacts_org ON artifacts (org_id, status)",
        "CREATE INDEX artifacts_expiry ON artifacts (bytes_gone_at, expires_at)",
        """
        CREATE TABLE artifact_files (
            artifact_id   TEXT NOT NULL,
            org_id        TEXT NOT NULL,
            path          TEXT NOT NULL,
            size          BIGINT NOT NULL,
            content_type  TEXT NOT NULL,
            storage       TEXT NOT NULL,
            PRIMARY KEY (artifact_id, path)
        )
        """,
        "CREATE INDEX artifact_files_org ON artifact_files (org_id)",
        f"""
        CREATE TABLE artifact_blobs (
            artifact_id  TEXT NOT NULL,
            org_id       TEXT NOT NULL,
            path         TEXT NOT NULL,
            data         {blob} NOT NULL,
            PRIMARY KEY (artifact_id, path)
        )
        """,
        "CREATE INDEX artifact_blobs_org ON artifact_blobs (org_id)",
    )


def _knowledge(postgres: bool) -> tuple[str, ...]:
    """Migration 53's statements (FLOTTA-290): the same tables on both
    engines, with each engine's own full-text index and binary type.

    SQLite indexes text in an FTS5 table, `kb_fts`, kept in step with
    `kb_chunks` by the store through `kb_chunks.fts_rowid`. Postgres keeps a
    generated `tsv` column with a GIN index. An embedding is kept as bytes
    (`embedding`) wherever it has to be compared in Python. On Postgres with
    pgvector it goes in `embedding_vec`, a `vector(512)`, and is compared there. The extension is
    created only where it can be: a Postgres without pgvector still migrates,
    and searches as SQLite does (`docs/KNOWLEDGE.md`).
    """
    blob = "BYTEA" if postgres else "BLOB"
    tables = (
        """
        CREATE TABLE kb_sources (
            id               TEXT PRIMARY KEY,
            box_id           TEXT NOT NULL,
            kind             TEXT NOT NULL,
            name             TEXT NOT NULL DEFAULT '',
            url              TEXT,
            status           TEXT NOT NULL DEFAULT 'queued',
            error            TEXT,
            options_json     TEXT NOT NULL DEFAULT '{}',
            pages            INTEGER NOT NULL DEFAULT 0,
            chunks           INTEGER NOT NULL DEFAULT 0,
            bytes            INTEGER NOT NULL DEFAULT 0,
            job              TEXT NOT NULL DEFAULT 'crawl',
            claimed_at       TEXT,
            next_try_at      TEXT,
            last_indexed_at  TEXT,
            created_at       TEXT NOT NULL
        )
        """,
        "CREATE INDEX kb_sources_box ON kb_sources (box_id, created_at)",
        "CREATE INDEX kb_sources_due ON kb_sources (status, next_try_at)",
        """
        CREATE TABLE kb_docs (
            id            TEXT PRIMARY KEY,
            source_id     TEXT NOT NULL,
            box_id        TEXT NOT NULL,
            url           TEXT,
            title         TEXT NOT NULL DEFAULT '',
            page          INTEGER,
            content_hash  TEXT NOT NULL DEFAULT '',
            text          TEXT NOT NULL DEFAULT '',
            status        TEXT NOT NULL DEFAULT 'indexed',
            note          TEXT NOT NULL DEFAULT '',
            thin          INTEGER NOT NULL DEFAULT 0,
            fetched_at    TEXT NOT NULL
        )
        """,
        "CREATE INDEX kb_docs_source ON kb_docs (source_id, url)",
        "CREATE INDEX kb_docs_box ON kb_docs (box_id)",
        f"""
        CREATE TABLE kb_chunks (
            id          TEXT PRIMARY KEY,
            doc_id      TEXT NOT NULL,
            source_id   TEXT NOT NULL,
            box_id      TEXT NOT NULL,
            ord         INTEGER NOT NULL,
            title       TEXT NOT NULL DEFAULT '',
            text        TEXT NOT NULL,
            embedded    INTEGER NOT NULL DEFAULT 0,
            embedding   {blob},
            fts_rowid   INTEGER,
            created_at  TEXT NOT NULL
        )
        """,
        "CREATE INDEX kb_chunks_box ON kb_chunks (box_id, embedded)",
        "CREATE INDEX kb_chunks_doc ON kb_chunks (doc_id, ord)",
        "CREATE INDEX kb_chunks_source ON kb_chunks (source_id, embedded)",
    )
    if not postgres:
        return (
            *tables,
            # Its own rowid, kept on the chunk: a table's implicit rowid may
            # change on VACUUM, an FTS5 table's does not.
            "CREATE VIRTUAL TABLE kb_fts USING fts5("
            "body, tokenize = 'unicode61 remove_diacritics 2')",
            "CREATE INDEX kb_chunks_fts ON kb_chunks (fts_rowid)",
        )
    return (
        *tables,
        "ALTER TABLE kb_chunks ADD COLUMN tsv tsvector "
        "GENERATED ALWAYS AS (to_tsvector('simple', title || ' ' || text)) STORED",
        "CREATE INDEX kb_chunks_tsv ON kb_chunks USING gin (tsv)",
        # In a block of its own, so a server without pgvector, or a role that
        # may not create it, rolls back only this and migrates the rest.
        """
        DO $$
        BEGIN
            BEGIN
                CREATE EXTENSION IF NOT EXISTS vector;
            EXCEPTION WHEN OTHERS THEN
                RAISE NOTICE 'pgvector is not available: knowledge vectors are compared in Flotta';
            END;
            IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
                EXECUTE 'ALTER TABLE kb_chunks ADD COLUMN embedding_vec vector(512)';
            END IF;
        END
        $$
        """,
    )


def _upgrades() -> tuple[str, ...]:
    """Upgrades as requests the control plane applies, not threads (FLOTTA-319).

    `upgrades` is one request to move one agent onto one image. It is applied
    by the reconcile loop, and only while the agent sleeps (`flotta.upgrades`),
    so a request outlives the control plane that took it. `state` is where it
    is: `queued` (with `waiting` saying why it has not started: `awake`,
    `screen_held`, `canary`, `busy`), then `snapshotting`, `applying`,
    `verifying` and `rolling_back`, and finally `done`, `rolled_back`,
    `failed`, `canceled` or `superseded`. `previous_image` is what the agent ran
    before, which is the way back; `snapshot_id` the volume snapshot taken
    before anything changed.

    `rollouts` is "every agent onto this image": its requests carry its id,
    and the operator's own agents (`canary`) go first. The rest wait until
    those pass, and one that does not pass stops it.

    `box_leases` is who is changing an agent's machine right now. Fly refuses
    a second machine update while one runs, and nothing else stopped two
    (FLOTTA-319: an upgrade and a repair clicked together). A lease ends at
    `expires_at`, so a control plane that died holding one does not hold it
    for ever.
    """
    return (
        """
        CREATE TABLE upgrades (
            id             TEXT PRIMARY KEY,
            box_id         TEXT NOT NULL REFERENCES boxes(id),
            org_id         TEXT NOT NULL,
            image          TEXT NOT NULL,
            previous_image TEXT,
            reason         TEXT NOT NULL,
            requested_by   TEXT,
            rollout_id     TEXT,
            canary         INTEGER NOT NULL DEFAULT 0,
            state          TEXT NOT NULL,
            waiting        TEXT,
            waiting_since  TEXT,
            attempts       INTEGER NOT NULL DEFAULT 0,
            snapshot_id    TEXT,
            detail         TEXT,
            error          TEXT,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            started_at     TEXT,
            finished_at    TEXT
        )
        """,
        "CREATE INDEX upgrades_box ON upgrades (box_id, created_at)",
        "CREATE INDEX upgrades_state ON upgrades (state)",
        "CREATE INDEX upgrades_rollout ON upgrades (rollout_id)",
        """
        CREATE TABLE rollouts (
            id           TEXT PRIMARY KEY,
            image        TEXT NOT NULL,
            hermes_ref   TEXT,
            build_id     TEXT,
            state        TEXT NOT NULL,
            requested_by TEXT,
            error        TEXT,
            created_at   TEXT NOT NULL,
            finished_at  TEXT
        )
        """,
        """
        CREATE TABLE box_leases (
            box_id      TEXT PRIMARY KEY,
            holder      TEXT NOT NULL,
            what        TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            expires_at  TEXT NOT NULL
        )
        """,
    )


#: Every migration, in order. Append only.


def _easy_updates() -> tuple[str, ...]:
    """Updates a person can use (FLOTTA-320).

    `builds` becomes the one pipeline behind every update: `testing` (staging
    tries the Hermes first, when this control plane has a staging to ask),
    then `building`, then `done`, and what to do with the image once it exists
    (`after_json`: every agent, some agents, or the automatic updates). It
    records the commit it was built at and how the staging test went.

    `boxes.auto_update` is one agent's own say on automatic updates: NULL
    follows the platform's switch, 1 is on and 0 is off. `seen_image` is the
    image the control plane last saw the agent run, so a summary of the fleet
    does not have to ask every machine.

    `hermes_tests` is the other side of `testing`: a staging control plane
    building a Hermes and trying it on its test agents for a production that
    asked.
    """
    return (
        # Made again: its status CHECK predates `testing` and `canceled`, and a
        # CHECK cannot be widened in place on SQLite. Every row is kept.
        """
        CREATE TABLE builds_v2 (
            id           TEXT PRIMARY KEY,
            hermes_ref   TEXT NOT NULL,
            status       TEXT NOT NULL CHECK (status IN
                ('testing', 'building', 'rolling', 'done', 'failed', 'canceled')),
            image        TEXT,
            error        TEXT,
            started_at   TEXT NOT NULL,
            finished_at  TEXT,
            after_json   TEXT,
            commit_sha   TEXT,
            requested_by TEXT,
            test_state   TEXT,
            tested       TEXT
        )
        """,
        "INSERT INTO builds_v2 (id, hermes_ref, status, image, error, started_at, finished_at) "
        "SELECT id, hermes_ref, status, image, error, started_at, finished_at FROM builds",
        "DROP TABLE builds",
        "ALTER TABLE builds_v2 RENAME TO builds",
        "ALTER TABLE boxes ADD COLUMN auto_update INTEGER",
        "ALTER TABLE boxes ADD COLUMN seen_image TEXT",
        "ALTER TABLE boxes ADD COLUMN seen_image_at TEXT",
        """
        CREATE TABLE hermes_tests (
            id          TEXT PRIMARY KEY,
            hermes_ref  TEXT NOT NULL,
            state       TEXT NOT NULL,
            image       TEXT,
            detail      TEXT,
            error       TEXT,
            upgrade_ids TEXT,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            finished_at TEXT
        )
        """,
        "CREATE INDEX hermes_tests_state ON hermes_tests (state, created_at)",
    )


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        1,
        "tenancy: orgs, clients, and the client each box belongs to",
        _tenancy(_NOW_SQLITE),
        postgres=_tenancy(_NOW_POSTGRES),
    ),
    Migration(
        2,
        "accounts: users, memberships, sign-in links, sessions",
        _accounts(),
    ),
    Migration(
        3,
        "sign-up: an org's status, and the org a sign-up link names",
        _sign_up(),
    ),
    Migration(
        4,
        "view-as: a read-only session the operator holds in another org",
        _view_as(),
    ),
    Migration(
        5,
        "grant source: which GitHub credential a repository grant may spend",
        _grant_source(),
    ),
    Migration(
        6,
        "usage: the meter's ledger, and model prices",
        _usage(),
    ),
    Migration(
        7,
        "usage outcome: a call's status, and whether its tokens are estimated",
        _usage_outcome(),
    ),
    Migration(
        8,
        "budgets: limits on spend per org, client or agent",
        _budgets(),
    ),
    Migration(
        9,
        "connected person: who connected a GitHub account, whom its agents commit as",
        _connected_person(),
    ),
    Migration(
        10,
        "euro rates: the rate fetched for converting dollar-priced calls",
        _eur_rates(),
    ),
    Migration(
        11,
        "usage: whether a call's cost was reported by the upstream",
        _usage_cost_reported(),
    ),
    Migration(
        12,
        "budget actions: the model a call asked for, and what a budget did",
        _budget_actions(),
    ),
    Migration(
        13,
        "machine time: how far each box has been metered",
        _machine_meter_marks(),
    ),
    Migration(
        14,
        "budget alerts: where they go, and what has been sent",
        _budget_alerts(),
    ),
    Migration(
        15,
        "client conversations: which of an agent's sessions are a client's",
        (
            """
            CREATE TABLE client_conversations (
                box_id      TEXT NOT NULL REFERENCES boxes(id),
                session_id  TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                PRIMARY KEY (box_id, session_id)
            )
            """,
        ),
    ),
    Migration(
        16,
        "client approvers: agents whose client's people may answer an approval",
        (
            """
            CREATE TABLE client_approvers (
                box_id      TEXT PRIMARY KEY REFERENCES boxes(id),
                updated_at  TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        17,
        "box rules: what an agent must always do, never do, and be careful with",
        (
            """
            CREATE TABLE box_rules (
                box_id      TEXT PRIMARY KEY REFERENCES boxes(id),
                rules       TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        18,
        "decline reason: what the operator told a declined org",
        # FLOTTA-143. Kept on the org, so a message that never arrived is not
        # the only copy of the operator's words.
        ("ALTER TABLE orgs ADD COLUMN decline_reason TEXT",),
    ),
    Migration(19, "runs: a task's trigger, input, output and steps", _runs()),
    Migration(
        20,
        "mcp: an org's connections, an agent's grants, and every tool call",
        _mcp(),
    ),
    Migration(
        21, "mcp clients: a client's own connection, and which one served a call", _mcp_clients()
    ),
    Migration(22, "run approvals: what a run's agent asked a person", _run_approvals()),
    Migration(23, "triggers: schedules, and each time one fired", _triggers()),
    Migration(
        24,
        "mcp catalogue: client secrets, a connection's address, and configs held back",
        _mcp_catalogue(),
    ),
    Migration(25, "api keys: a client's own systems start one agent's runs", _api_keys()),
    Migration(26, "approval notices: when a waiting approval was emailed", _approval_notices()),
    Migration(
        27, "pull requests: what agents open, and whether each may merge its own", _pull_requests()
    ),
    Migration(28, "requests: work a client asked for, judged before it starts", _requests()),
    Migration(
        29,
        "org limits: how many clients, seats and agents an org may have",
        # FLOTTA-183 (M15.1). NULL is unlimited, which is what every org that
        # exists already gets: limits arrive with a plan, never by migration.
        (
            "ALTER TABLE orgs ADD COLUMN max_clients INTEGER",
            "ALTER TABLE orgs ADD COLUMN max_seats INTEGER",
            "ALTER TABLE orgs ADD COLUMN max_agents INTEGER",
        ),
    ),
    Migration(
        30,
        "suspended orgs: when an org was suspended, and why",
        # FLOTTA-184 (M15.2). `orgs.status` gains `suspended`, which needs no
        # step: the column has no CHECK. These say when and why, for the web
        # app's billing page; both are NULL while the org is not suspended.
        (
            "ALTER TABLE orgs ADD COLUMN suspended_at TEXT",
            "ALTER TABLE orgs ADD COLUMN suspend_reason TEXT",
        ),
    ),
    Migration(
        31,
        "starting caps: the model budget a self-serve approval arrives with",
        # FLOTTA-185 (M15.3). Its own row beside the org's own budgets, under
        # an id no scope-and-period addresses, so an owner can neither change
        # nor remove it. Every budget that exists already is an org's own: 0.
        ("ALTER TABLE budgets ADD COLUMN starting_cap INTEGER NOT NULL DEFAULT 0",),
    ),
    Migration(
        32,
        "resolved: a failed run or request someone has dealt with, and how",
        # FLOTTA-201/202. A failed run asked for a person on Home for a week
        # whatever anyone did, and a request whose work failed said so in its
        # conversation for good. Who settled it, when, and a note; all NULL on
        # everything that exists, which is unresolved, as it was.
        (
            "ALTER TABLE tasks ADD COLUMN resolved_at TEXT",
            "ALTER TABLE tasks ADD COLUMN resolved_by TEXT",
            "ALTER TABLE tasks ADD COLUMN resolved_note TEXT",
            "ALTER TABLE requests ADD COLUMN resolved_at TEXT",
            "ALTER TABLE requests ADD COLUMN resolved_by TEXT",
            "ALTER TABLE requests ADD COLUMN resolved_note TEXT",
        ),
    ),
    Migration(
        33,
        "deploys: a merged pull request's deployment, and the run it was opened in",
        # FLOTTA-174. A client sees what happened to the work they asked for:
        # approved, merged, then deployed. `merge_sha` is the commit GitHub
        # made on the base branch, which is what a deploy is of; the `deploy_*`
        # columns are GitHub's deployment of it, production first (see
        # `flotta.pulls.read_deployment`). `run_id` is the run its agent was in
        # when it reported the PR, which is how a request finds what its work
        # opened. All NULL on what exists: nothing was deployed that we know of.
        (
            "ALTER TABLE pull_requests ADD COLUMN merge_sha TEXT",
            "ALTER TABLE pull_requests ADD COLUMN run_id TEXT",
            "ALTER TABLE pull_requests ADD COLUMN deploy_state TEXT",
            "ALTER TABLE pull_requests ADD COLUMN deploy_environment TEXT",
            "ALTER TABLE pull_requests ADD COLUMN deploy_url TEXT",
            "ALTER TABLE pull_requests ADD COLUMN deployed_at TEXT",
            "ALTER TABLE pull_requests ADD COLUMN deploy_production INTEGER",
            "CREATE INDEX idx_pull_requests_run ON pull_requests(run_id)",
        ),
    ),
    Migration(
        34,
        "screens: whether an agent has one, and whether its client's people may drive it",
        # FLOTTA-209. `boxes.screen` is the per-agent switch (FLOTTA-208 sets
        # it): 0 on every agent that exists, which is no screen, so no ticket
        # grants one. `client_screen_control` sits beside `client_approvers`
        # and means the same thing by a row: the agency lets this agent's
        # client's people take over its screen, not only watch it.
        (
            "ALTER TABLE boxes ADD COLUMN screen INTEGER NOT NULL DEFAULT 0",
            """
            CREATE TABLE client_screen_control (
                box_id      TEXT PRIMARY KEY REFERENCES boxes(id),
                updated_at  TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        35,
        "suspended by: who suspended an org, so billing lifts only its own",
        # FLOTTA-190 (M15.8). `billing` when the hosted product's billing
        # (`org:govern`) suspended it, for a failed payment or an ended
        # subscription; `operator` otherwise. Billing may resume only its own
        # (Josh, 11 Nov 2026). NULL while the org is not suspended, and for one
        # suspended before this, which counts as the operator's: billing wasn't
        # deployed, so any suspension then was made by hand.
        ("ALTER TABLE orgs ADD COLUMN suspended_by TEXT",),
    ),
    Migration(36, "handoffs: an agent needs a person on its screen", _handoffs()),
    Migration(
        37,
        "spend shown: whether a client's viewers see what its agents cost",
        # M16.1 (D29). A row means yes, as in `client_approvers`, so every
        # client that exists sees nothing about money until its agency says so:
        # Flotta's numbers are the agency's cost, not its price.
        (
            """
            CREATE TABLE client_spend_shown (
                org_id      TEXT NOT NULL,
                client_id   TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                PRIMARY KEY (org_id, client_id),
                FOREIGN KEY (org_id, client_id) REFERENCES clients(org_id, id)
            )
            """,
        ),
    ),
    Migration(
        38,
        "org branding: an agency's accent colour and logo, for its clients",
        # M16.2. One row per org that has set either; no row is Flotta's own
        # look. The logo is kept as base64 text rather than bytes, so the one
        # statement reads the same on SQLite and Postgres; it is at most
        # 256 KB (`flotta.branding`), and read only when a portal asks for it.
        (
            """
            CREATE TABLE org_branding (
                org_id      TEXT PRIMARY KEY REFERENCES orgs(id),
                accent      TEXT,
                logo_type   TEXT,
                logo_b64    TEXT,
                updated_at  TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        39,
        "client reports: who a client's monthly report goes to, its note, and its send",
        # M16.4. Settings are per client: where its report goes and whether it
        # sends itself. A report is one client's one month: the agency's note
        # ("what we changed"), a version so two editors don't overwrite each
        # other, and its send, recorded once. A notice is the owner told, once
        # per org and month, that the month's reports are ready (M16.8).
        (
            """
            CREATE TABLE client_report_settings (
                org_id                TEXT NOT NULL,
                client_id             TEXT NOT NULL,
                recipients_json       TEXT NOT NULL,
                auto_send_after_days  INTEGER,
                updated_at            TEXT NOT NULL,
                PRIMARY KEY (org_id, client_id),
                FOREIGN KEY (org_id, client_id) REFERENCES clients(org_id, id)
            )
            """,
            """
            CREATE TABLE client_reports (
                org_id                TEXT NOT NULL,
                client_id             TEXT NOT NULL,
                period                TEXT NOT NULL,
                note                  TEXT NOT NULL,
                version               INTEGER NOT NULL,
                status                TEXT NOT NULL,
                sent_at               TEXT,
                sent_by               TEXT,
                recipients_sent_json  TEXT,
                updated_at            TEXT NOT NULL,
                PRIMARY KEY (org_id, client_id, period),
                FOREIGN KEY (org_id, client_id) REFERENCES clients(org_id, id)
            )
            """,
            """
            CREATE TABLE report_notices (
                org_id      TEXT NOT NULL REFERENCES orgs(id),
                period      TEXT NOT NULL,
                sent_at     TEXT NOT NULL,
                PRIMARY KEY (org_id, period)
            )
            """,
        ),
    ),
    Migration(
        40,
        "spend ceilings: what an org may owe in model spend between invoices",
        # FLOTTA-241. The ceiling is NULL for none, and `spend_ceiling_set_at`
        # NULL is "never decided", which is what lets billing apply the fleet's
        # default once and never over the operator's choice. The window starts
        # at `billing_period_from`, which billing sets from the subscription;
        # NULL is the calendar month. Every org that exists gets no ceiling
        # until billing or the operator decides one.
        (
            "ALTER TABLE orgs ADD COLUMN spend_ceiling_eur_nano BIGINT",
            "ALTER TABLE orgs ADD COLUMN spend_ceiling_set_at TEXT",
            "ALTER TABLE orgs ADD COLUMN billing_period_from TEXT",
        ),
    ),
    Migration(
        41,
        "closing an org: when it was closed and by whom",
        # FLOTTA-224. A closed org's agents are destroyed at once and its rows
        # deleted `FLOTTA_CLOSED_RETENTION_DAYS` after `closed_at`, by the
        # purge sweep. `closed_by` is a kind (`operator` or `owner`), never a
        # person. The status is `orgs.status`, which has no CHECK to widen.
        (
            "ALTER TABLE orgs ADD COLUMN closed_at TEXT",
            "ALTER TABLE orgs ADD COLUMN closed_by TEXT",
        ),
    ),
    Migration(
        42,
        "custom runtimes: an agent from the agency's own image",
        # M17.1. `boxes.runtime` is `hermes` on every agent that exists, which
        # is what each of them is; `custom` runs the agency's own public image,
        # named in `boxes.image`, and speaks the box contract (M17.2) instead of
        # Hermes's protocol. A Hermes agent's image stays NULL: it is the
        # fleet's, which upgrades move. `orgs.custom_images` is the operator's
        # switch, off for every org until they turn it on.
        (
            "ALTER TABLE boxes ADD COLUMN runtime TEXT NOT NULL DEFAULT 'hermes'",
            "ALTER TABLE boxes ADD COLUMN image TEXT",
            "ALTER TABLE orgs ADD COLUMN custom_images INTEGER NOT NULL DEFAULT 0",
        ),
    ),
    Migration(
        43,
        "templates: which template an agent was made from",
        # FLOTTA-249. A name the caller gives when it makes the agent, kept so
        # the agent can say what kind it is. NULL on every agent that exists,
        # and on any made with no template: nothing here knows the templates.
        ("ALTER TABLE boxes ADD COLUMN template TEXT",),
    ),
    Migration(
        44,
        "agent templates: what the operator changed in each",
        # FLOTTA-269. One row per template the operator changed, keyed by the
        # name agents record in `boxes.template`. `changes` is JSON holding only
        # the parts that were changed (`flotta.agent_templates`), so a template
        # with no row is whatever the front end ships. The fleet's own: no org's.
        (
            """
            CREATE TABLE agent_templates (
                id          TEXT PRIMARY KEY,
                changes     TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        45,
        "architect usage: what the Architect's model calls cost, by org and person",
        # FLOTTA-250. The Architect is an assistant for an agency's people, and
        # the fleet pays for its model calls up to a monthly allowance per org.
        # Its calls are no agent's, so they cannot go in `usage` (a row there
        # needs a box), and must not: a client's budget and an agency's invoice
        # are sums over `usage`, and this is neither's. `user_id` is kept as
        # text with no reference, so what an org spent outlives the person who
        # asked. A NULL `cost_eur_nano` is a call nobody could price, which the
        # allowance check treats as unknown, never as free.
        (
            """
            CREATE TABLE architect_usage (
                id                  TEXT PRIMARY KEY,
                org_id              TEXT NOT NULL REFERENCES orgs(id),
                user_id             TEXT NOT NULL,
                model               TEXT NOT NULL,
                upstream            TEXT NOT NULL,
                tokens_in           INTEGER NOT NULL,
                tokens_out          INTEGER NOT NULL,
                tokens_cached       INTEGER NOT NULL DEFAULT 0,
                currency            TEXT,
                upstream_cost_nano  BIGINT,
                eur_per_usd         TEXT,
                cost_eur_nano       BIGINT,
                status              INTEGER,
                estimated           INTEGER NOT NULL DEFAULT 0,
                cost_reported       INTEGER NOT NULL DEFAULT 0,
                at                  TEXT NOT NULL,
                idempotency_key     TEXT NOT NULL UNIQUE
            )
            """,
            "CREATE INDEX architect_usage_org_at ON architect_usage (org_id, at)",
        ),
    ),
    Migration(
        46,
        "architect chats: each person's conversations with the Architect",
        # FLOTTA-250. A chat is one person's, in one org: nobody else in the
        # agency reads it, the operator included. The control plane keeps what
        # the front end gives it and does not read it: `content` is that
        # message as JSON, whatever a front end needs to show the turn again
        # and to carry the conversation on. `org_id` is on the messages too, so
        # a closed org's are deleted by org like everything else of it. A chat
        # goes with its person's membership of the org, and with the org.
        (
            """
            CREATE TABLE architect_chats (
                id          TEXT PRIMARY KEY,
                org_id      TEXT NOT NULL REFERENCES orgs(id),
                user_id     TEXT NOT NULL,
                title       TEXT NOT NULL DEFAULT '',
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
            """,
            "CREATE INDEX architect_chats_owner ON architect_chats (org_id, user_id, updated_at)",
            """
            CREATE TABLE architect_messages (
                id          TEXT PRIMARY KEY,
                chat_id     TEXT NOT NULL REFERENCES architect_chats(id),
                org_id      TEXT NOT NULL,
                seq         INTEGER NOT NULL,
                role        TEXT NOT NULL,
                content     TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                UNIQUE (chat_id, seq)
            )
            """,
        ),
    ),
    Migration(
        47,
        "founding studio: plan, attribution, trial window and unbilled usage",
        # A founding org is one of five. The plan is a column and not an event,
        # which is what the count reads. Which of those rows hold a place is
        # `FleetStore._founding_count`: approved ones, not pending or declined.
        # The sign-up link carries the plan and the campaign the website
        # passed, because the redeem is a different request, often in another
        # browser, and the email must not carry them. The trial window is when
        # model use on Flotta's keys is capped and left off the invoice: those
        # rows are `billed = 0`. The
        # trial budget is an ordinary month row with `trial_cap`, because the
        # period check only allows day and month and an old image has to be
        # able to read the row. `price_until` is 12 months from the first paid
        # invoice, which is when the note goes out. Numbered after 46: 41 was
        # already closing an org on main.
        (
            "ALTER TABLE login_links ADD COLUMN plan TEXT",
            "ALTER TABLE login_links ADD COLUMN plan_interval TEXT",
            "ALTER TABLE login_links ADD COLUMN utm_source TEXT",
            "ALTER TABLE login_links ADD COLUMN utm_medium TEXT",
            "ALTER TABLE login_links ADD COLUMN utm_campaign TEXT",
            "ALTER TABLE login_links ADD COLUMN visitor_id TEXT",
            "ALTER TABLE orgs ADD COLUMN plan TEXT",
            "ALTER TABLE orgs ADD COLUMN plan_interval TEXT",
            "ALTER TABLE orgs ADD COLUMN utm_source TEXT",
            "ALTER TABLE orgs ADD COLUMN utm_medium TEXT",
            "ALTER TABLE orgs ADD COLUMN utm_campaign TEXT",
            "ALTER TABLE orgs ADD COLUMN visitor_id TEXT",
            "ALTER TABLE orgs ADD COLUMN trial_from TEXT",
            "ALTER TABLE orgs ADD COLUMN trial_until TEXT",
            "ALTER TABLE orgs ADD COLUMN price_until TEXT",
            "ALTER TABLE orgs ADD COLUMN price_notice_at TEXT",
            "ALTER TABLE budgets ADD COLUMN trial_cap INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE usage ADD COLUMN billed INTEGER NOT NULL DEFAULT 1",
        ),
    ),
    Migration(
        48,
        "box greetings: an agent's welcome and the prompts offered under it",
        # FLOTTA-279. What a front end shows in a conversation nobody has
        # spoken in yet. Kept beside `box_meta` and not in it: that row is
        # replaced whole when an agent is renamed. No reference to `boxes`, as
        # `box_meta` has none; `purge_org` removes it by box. `starters_json`
        # is a JSON list of at most three one-line prompts.
        (
            """
            CREATE TABLE box_greetings (
                box_id         TEXT PRIMARY KEY,
                welcome        TEXT,
                starters_json  TEXT NOT NULL DEFAULT '[]',
                updated_at     TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        49,
        "next steps off: the agents that propose no follow-ups after an answer",
        # FLOTTA-282. A row means off, unlike `client_approvers`, where a row
        # means yes: follow-ups are offered unless an agency turns them off, so
        # every agent that exists has them and none needs a row. No reference
        # to `boxes`, as `box_meta` has none; `purge_org` removes it by box.
        (
            """
            CREATE TABLE box_next_steps_off (
                box_id      TEXT PRIMARY KEY,
                updated_at  TEXT NOT NULL
            )
            """,
        ),
    ),
    Migration(
        50,
        "what people ask: each client's person's ask, the topic it fell into, and the switch",
        # FLOTTA-283. `topic_asks` is one row for each turn a client's person
        # said to an agent (a `chat` run the door recorded with a client's
        # ticket): who, to which agent, when, and the topic it was grouped
        # into, or none. It holds no words: those stay in `tasks.prompt`, and
        # a topic keeps one short example. Counted by org, client, agent and
        # time, so a page's figures are sums over this table and not over JSON.
        # `tries` is how often an ask was shown to the model and fitted nothing;
        # past `topics.MAX_TRIES` it is left alone.
        #
        # `org_topic_runs` is where the grouping stands for an org: how far
        # into its runs it has read, and how the last run went. `org_topics_off`
        # is the agency's switch, and a row means off, as `box_next_steps_off`.
        #
        # The grouping's model calls are the fleet's to pay, like the
        # Architect's, so they go in `architect_usage` under their own
        # `purpose` and have their own allowance.
        (
            """
            CREATE TABLE topics (
                id          TEXT PRIMARY KEY,
                org_id      TEXT NOT NULL REFERENCES orgs(id),
                name        TEXT NOT NULL,
                example     TEXT NOT NULL DEFAULT '',
                created_at  TEXT NOT NULL
            )
            """,
            "CREATE INDEX topics_org ON topics (org_id)",
            """
            CREATE TABLE topic_asks (
                run_id      TEXT PRIMARY KEY,
                org_id      TEXT NOT NULL REFERENCES orgs(id),
                client_id   TEXT NOT NULL,
                box_id      TEXT NOT NULL,
                by_person   TEXT NOT NULL DEFAULT '',
                asked_at    TEXT NOT NULL,
                topic_id    TEXT,
                tries       INTEGER NOT NULL DEFAULT 0
            )
            """,
            "CREATE INDEX topic_asks_org_at ON topic_asks (org_id, asked_at)",
            """
            CREATE TABLE org_topic_runs (
                org_id           TEXT PRIMARY KEY,
                ran_at           TEXT NOT NULL,
                outcome          TEXT NOT NULL,
                read_through     TEXT,
                read_through_id  TEXT
            )
            """,
            """
            CREATE TABLE org_topics_off (
                org_id      TEXT PRIMARY KEY,
                updated_at  TEXT NOT NULL
            )
            """,
            "ALTER TABLE architect_usage ADD COLUMN purpose TEXT NOT NULL DEFAULT 'architect'",
        ),
    ),
    Migration(
        51,
        "box tools: the prepared tasks an agency gives an agent",
        # FLOTTA-284. A tool is kept and never sent: a front end lists an
        # agent's tools to whoever may talk to it and writes the message.
        # `fields_json` is the form a person fills in first, as
        # `agent_tools.checked` leaves it. `topic_id` is the topic it was made
        # from, with no reference: turning "what people ask" off deletes the
        # topic and leaves the tool. No reference to `boxes` either, as
        # `box_meta` has none; `purge_org` removes it by box.
        (
            """
            CREATE TABLE box_tools (
                id           TEXT PRIMARY KEY,
                box_id       TEXT NOT NULL,
                name         TEXT NOT NULL,
                description  TEXT NOT NULL DEFAULT '',
                icon         TEXT NOT NULL,
                prompt       TEXT NOT NULL,
                fields_json  TEXT NOT NULL DEFAULT '[]',
                topic_id     TEXT,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL
            )
            """,
            "CREATE INDEX box_tools_box ON box_tools (box_id, created_at)",
        ),
    ),
    Migration(
        52,
        "embeds: an agent on a client's website, its key, sites, visitors and caps",
        # FLOTTA-288 (`flotta.embed`). One `box_embeds` row is an agent's embed:
        # what a visitor sees and the prompt it answers with. `enabled_at` is
        # when it was last turned on, the order the "oldest keep serving" rule
        # reads when an org holds more embeds than its plan. `embed_keys` holds
        # the public key a snippet names (an identifier, not a secret); one is
        # active at a time and a rotation revokes it. `embed_origins` is the
        # allowlist. `embed_conversations` and `embed_messages` are what
        # visitors said and were told; every row carries `box_id`, so every
        # read is scoped by the agent, and `address_hash` is a salted hash,
        # never an address. `embed_rate` is a fixed-window counter shared by
        # every embed-service instance through the store (per key, per visitor).
        # No references to `boxes`, as `box_tools` has none; `purge_org` and a
        # teardown remove them by box.
        (
            """
            CREATE TABLE box_embeds (
                box_id          TEXT PRIMARY KEY,
                enabled         INTEGER NOT NULL DEFAULT 0,
                enabled_at      TEXT,
                public_prompt   TEXT NOT NULL DEFAULT '',
                greeting        TEXT NOT NULL DEFAULT '',
                starters_json   TEXT NOT NULL DEFAULT '[]',
                title           TEXT NOT NULL DEFAULT '',
                accent          TEXT NOT NULL DEFAULT '#111827',
                position        TEXT NOT NULL DEFAULT 'right',
                badge           INTEGER NOT NULL DEFAULT 1,
                model_override  TEXT,
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE embed_keys (
                id          TEXT PRIMARY KEY,
                box_id      TEXT NOT NULL,
                public_key  TEXT NOT NULL UNIQUE,
                created_at  TEXT NOT NULL,
                revoked_at  TEXT
            )
            """,
            "CREATE INDEX embed_keys_box ON embed_keys (box_id)",
            """
            CREATE TABLE embed_origins (
                box_id      TEXT NOT NULL,
                origin      TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                PRIMARY KEY (box_id, origin)
            )
            """,
            """
            CREATE TABLE embed_conversations (
                id            TEXT PRIMARY KEY,
                box_id        TEXT NOT NULL,
                visitor_id    TEXT NOT NULL,
                origin        TEXT NOT NULL,
                page_url      TEXT NOT NULL DEFAULT '',
                started_at    TEXT NOT NULL,
                last_at       TEXT NOT NULL,
                turn_count    INTEGER NOT NULL DEFAULT 0,
                address_hash  TEXT NOT NULL DEFAULT ''
            )
            """,
            "CREATE INDEX embed_conversations_box ON embed_conversations (box_id, last_at)",
            "CREATE INDEX embed_conversations_last ON embed_conversations (last_at)",
            """
            CREATE TABLE embed_messages (
                id               TEXT PRIMARY KEY,
                box_id           TEXT NOT NULL,
                conversation_id  TEXT NOT NULL,
                visitor_id       TEXT NOT NULL,
                role             TEXT NOT NULL,
                text             TEXT NOT NULL,
                citations_json   TEXT NOT NULL DEFAULT '[]',
                created_at       TEXT NOT NULL,
                turn_id          TEXT
            )
            """,
            "CREATE INDEX embed_messages_conversation "
            "ON embed_messages (conversation_id, created_at)",
            "CREATE INDEX embed_messages_box ON embed_messages (box_id, role, created_at)",
            "CREATE INDEX embed_messages_visitor "
            "ON embed_messages (box_id, visitor_id, created_at)",
            """
            CREATE TABLE embed_rate (
                bucket        TEXT NOT NULL,
                window_start  TEXT NOT NULL,
                hits          INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (bucket, window_start)
            )
            """,
            "ALTER TABLE orgs ADD COLUMN max_embeds INTEGER",
            "ALTER TABLE orgs ADD COLUMN embed_caps TEXT",
        ),
    ),
    Migration(
        53,
        "knowledge base: an agent's sources, their text, and its searchable passages",
        # FLOTTA-290 (`flotta.knowledge`). `kb_sources` is a site to crawl or a
        # file that was uploaded, with what the loop does next (`job`) and when
        # it may try again (`next_try_at`, after an allowance ran out).
        # `kb_docs` is a page, a file or a PDF page, with its extracted text,
        # so indexing again never needs the original. `kb_chunks` is a passage
        # with its embedding. Every row carries `box_id`: a search reads one
        # agent's knowledge and nothing else. See `_knowledge` for what differs
        # between the engines.
        _knowledge(postgres=False),
        postgres=_knowledge(postgres=True),
    ),
    Migration(
        54,
        "embed turns: the queue, each turn's model calls, and an embed's skills",
        # FLOTTA-289 (`flotta.embed.runtime`). `embed_turns` is one visitor turn
        # from the moment it is queued: every instance of the embed service
        # reads the same queue, so a turn waits and starts in the store, never
        # in one process's memory. At most one turn of a conversation is queued
        # or running (`embed_turns_in_flight`). `usage.embed_turn_id` is the
        # turn a model call was part of, set by the gateway from the token the
        # embed service minted for it, so a visitor's call is never guessed
        # into an agent's live run. `tokens_*` and `cost_eur_nano` on a turn
        # are its calls summed, once their rows have settled. `interrupted` is
        # an answer the visitor stopped, or lost, part-way. `embed_skills` is
        # the instruction-only skills a visitor's turn is given: text imported
        # from the agent or written by the agency, never code.
        (
            """
            CREATE TABLE embed_turns (
                id               TEXT PRIMARY KEY,
                box_id           TEXT NOT NULL,
                conversation_id  TEXT NOT NULL,
                status           TEXT NOT NULL,
                enqueued_at      TEXT NOT NULL,
                started_at       TEXT,
                finished_at      TEXT,
                error_code       TEXT,
                tokens_in        BIGINT,
                tokens_out       BIGINT,
                cost_eur_nano    BIGINT,
                settled          INTEGER NOT NULL DEFAULT 0
            )
            """,
            "CREATE INDEX embed_turns_queue ON embed_turns (box_id, status, enqueued_at)",
            "CREATE INDEX embed_turns_conversation ON embed_turns (conversation_id)",
            "CREATE UNIQUE INDEX embed_turns_in_flight ON embed_turns (conversation_id) "
            "WHERE status IN ('queued', 'running')",
            "CREATE INDEX embed_turns_unsettled ON embed_turns (settled, finished_at)",
            "ALTER TABLE usage ADD COLUMN embed_turn_id TEXT",
            "CREATE INDEX idx_usage_embed_turn ON usage (embed_turn_id) "
            "WHERE embed_turn_id IS NOT NULL",
            "ALTER TABLE embed_messages ADD COLUMN interrupted INTEGER NOT NULL DEFAULT 0",
            """
            CREATE TABLE embed_skills (
                box_id        TEXT NOT NULL,
                name          TEXT NOT NULL,
                description   TEXT NOT NULL DEFAULT '',
                instructions  TEXT NOT NULL,
                source        TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL,
                PRIMARY KEY (box_id, name)
            )
            """,
        ),
    ),
    Migration(
        55,
        "embed actions: what an embed may do for a visitor, and a record of each time",
        # FLOTTA-296 (`flotta.embed.actions`). `embed_actions` is a job the
        # agency lets its embedded agent do for a visitor: a signed webhook to
        # the agency's URL (`secret` sealed, `flotta.sealed`) or a write tool
        # of a connector the agency connected (`server`, `tool`), with the
        # fields to collect as a JSON Schema. `embed_action_runs` is the audit
        # log: every call, test, refusal at a cap and delivery, with what was
        # sent minus any secret. `idempotency_key` is unique among runs that
        # went or are going out, so the same handoff is never delivered twice;
        # a failed one may be tried again.
        (
            """
            CREATE TABLE embed_actions (
                id           TEXT PRIMARY KEY,
                box_id       TEXT NOT NULL,
                name         TEXT NOT NULL,
                title        TEXT NOT NULL,
                description  TEXT NOT NULL,
                schema       TEXT NOT NULL,
                target_kind  TEXT NOT NULL,
                url          TEXT,
                secret       TEXT,
                server       TEXT,
                tool         TEXT,
                enabled      INTEGER NOT NULL DEFAULT 1,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL
            )
            """,
            "CREATE UNIQUE INDEX embed_actions_name ON embed_actions (box_id, name)",
            """
            CREATE TABLE embed_action_runs (
                id               TEXT PRIMARY KEY,
                action_id        TEXT NOT NULL,
                action_name      TEXT NOT NULL,
                box_id           TEXT NOT NULL,
                conversation_id  TEXT,
                turn_id          TEXT,
                test             INTEGER NOT NULL DEFAULT 0,
                idempotency_key  TEXT NOT NULL,
                status           TEXT NOT NULL,
                request          TEXT NOT NULL,
                result           TEXT,
                error            TEXT,
                attempts         INTEGER NOT NULL DEFAULT 0,
                created_at       TEXT NOT NULL,
                finished_at      TEXT
            )
            """,
            "CREATE INDEX embed_action_runs_conversation "
            "ON embed_action_runs (box_id, conversation_id)",
            "CREATE INDEX embed_action_runs_created ON embed_action_runs (box_id, created_at)",
            "CREATE UNIQUE INDEX embed_action_runs_once ON embed_action_runs "
            "(box_id, idempotency_key) WHERE status IN ('queued', 'running', 'succeeded')",
        ),
    ),
    Migration(
        56,
        "notification settings: what an agency is emailed about, and PRs and requests told",
        # FLOTTA-300 (`flotta.notifications`). A row in
        # `notification_settings` is an owner's choice for one event on one
        # channel; no row is the event's default. `audience` is who of the
        # agency hears it: `agency` (owners and members) or `owners`.
        #
        # `notified_at` on pull requests and requests is the claim of the sweep
        # that emails about one waiting (as `run_approvals.notified_at` is).
        # What is already there counts as told: turning this on must not mail
        # an agency every pull request its agents ever left open. A draft
        # still open is the exception, since it was never ready to tell.
        (
            """
            CREATE TABLE notification_settings (
                org_id      TEXT NOT NULL,
                event       TEXT NOT NULL,
                channel     TEXT NOT NULL,
                enabled     INTEGER NOT NULL,
                audience    TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                updated_by  TEXT,
                PRIMARY KEY (org_id, event, channel)
            )
            """,
            "ALTER TABLE pull_requests ADD COLUMN notified_at TEXT",
            # A draft still open is not counted: it is due once it is made ready.
            "UPDATE pull_requests SET notified_at = reported_at "
            "WHERE NOT (state = 'open' AND draft = 1)",
            "ALTER TABLE requests ADD COLUMN notified_at TEXT",
            "UPDATE requests SET notified_at = created_at",
        ),
    ),
    Migration(
        57,
        "a trigger's name: what a schedule or webhook is called, for people to read",
        # FLOTTA-286. A client's people are told of work an agent did on its
        # own (D29, FLOTTA-285) and may never read the trigger that started it,
        # because a trigger is its prompt. So every schedule's work read the
        # same. The name is the agency's line for them: it goes out on a run
        # (`trigger_name`), and nothing else of the trigger does.
        ("ALTER TABLE triggers ADD COLUMN name TEXT",),
    ),
    Migration(
        58,
        "artifacts: files an agent publishes from its box for people to see and approve",
        # FLOTTA-316 (`flotta.artifacts`). `artifacts` is one thing published:
        # a picture, a page with its assets, a PDF or a file. `artifact_files`
        # is each file of it, with where its bytes are kept (`storage`), and
        # `artifact_blobs` the bytes themselves when that is this database.
        # Every row carries `org_id`, so closing an org deletes all three.
        _artifacts(postgres=False),
        postgres=_artifacts(postgres=True),
    ),
    Migration(
        59,
        "upgrades as requests applied while an agent sleeps, rollouts, and machine leases",
        # FLOTTA-319 (`flotta.upgrades`): an upgrade was a thread that re-imaged
        # at once, awake or not, and nothing stopped two changes to one machine.
        _upgrades(),
    ),
    Migration(
        60,
        "one update pipeline, automatic updates per agent, and staging's Hermes tests",
        # FLOTTA-320 (`flotta.releases`): every update is the same path, tested
        # on staging first, and an agent can be kept up to date by itself.
        _easy_updates(),
    ),
    Migration(
        61,
        "when a build last moved on",
        # FLOTTA-320 review: a staging test can outlast the hour a build may
        # take, so a build's staleness is measured from when it moved on.
        ("ALTER TABLE builds ADD COLUMN stage_at TEXT",),
    ),
)


def check_sequence(migrations: Sequence[Migration]) -> None:
    """Versions 1..n in order, each name unique and non-empty, each with steps.

    A gap or a repeat is what a bad merge looks like, and finding it at import
    beats finding it when a store has applied half of it.
    """
    for expected, migration in enumerate(migrations, start=1):
        if migration.version != expected:
            raise MigrationError(
                f"migration {migration.name!r} is version {migration.version}, "
                f"expected {expected}: versions run 1, 2, 3 with no gaps"
            )
        if not migration.name.strip():
            raise MigrationError(f"migration {migration.version} has no name")
        if not migration.steps or (migration.postgres is not None and not migration.postgres):
            raise MigrationError(f"migration {migration.version} has no steps")
    names = [m.name for m in migrations]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise MigrationError(f"migration name(s) used twice: {duplicates}")


check_sequence(MIGRATIONS)


def recorded(conn: Any) -> dict[int, tuple[str, str]]:
    """What this store has applied: version → (name, applied_at)."""
    rows = conn.execute("SELECT version, name, applied_at FROM schema_migrations").fetchall()
    return {int(r["version"]): (r["name"], r["applied_at"]) for r in rows}


def _check_names(done: dict[int, tuple[str, str]], migrations: Sequence[Migration]) -> None:
    for migration in migrations:
        if migration.version in done and done[migration.version][0] != migration.name:
            raise MigrationError(
                f"this store applied migration {migration.version} as "
                f"{done[migration.version][0]!r}, but this build's migration "
                f"{migration.version} is {migration.name!r}. Two changes took the "
                "same number; renumber the one that has not been released."
            )


def apply(
    conn: Any,
    *,
    dialect: Dialect,
    migrations: Sequence[Migration] | None = None,
    now: str | None = None,
) -> list[int]:
    """Apply every pending migration. Returns the versions this call applied.

    Safe to call from several connections at once: whichever takes the lock
    first applies a step, and the others find it recorded when they get it.

    `migrations` defaults to `MIGRATIONS` read at call time, not bound at
    import, so a test that swaps the module's list is swapping this one's.
    """
    migrations = MIGRATIONS if migrations is None else migrations
    check_sequence(migrations)
    done = recorded(conn)
    _check_names(done, migrations)

    newer = sorted(set(done) - {m.version for m in migrations})
    if newer:
        # Warned, not refused: this is what a rollback looks like, and the
        # rules above keep every migration readable by the build before it.
        # Refusing would turn "roll back a bad deploy" into an outage.
        _log.warning(
            "this store has migration(s) %s that this build does not know; "
            "running against a newer schema",
            newer,
        )

    applied: list[int] = []
    for migration in migrations:
        if migration.version in done:
            continue
        with conn.transaction(guard="schema_migrations"):
            # Re-read under the lock: another connection may have applied it
            # between the read above and here.
            current = recorded(conn)
            _check_names(current, migrations)
            if migration.version in current:
                continue
            for statement in migration.statements(dialect):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, now or datetime.now(UTC).isoformat()),
            )
        _log.info("applied migration %d: %s", migration.version, migration.name)
        applied.append(migration.version)
    return applied


@dataclass(frozen=True, slots=True)
class Status:
    """One line of `flotta db status`."""

    version: int
    name: str
    applied_at: str | None
    known: bool = True
    #: The name the store recorded, when it is not this build's — two changes
    #: took one number, and every ordinary open of this store refuses it.
    recorded_as: str | None = None

    @property
    def conflict(self) -> bool:
        return self.recorded_as is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "name": self.name,
            "applied_at": self.applied_at,
            "known": self.known,
            "recorded_as": self.recorded_as,
        }


def status(conn: Any, migrations: Sequence[Migration] | None = None) -> list[Status]:
    """Every migration this build knows, applied or not, plus any it does not.

    A version recorded under another name is reported as a conflict rather
    than matched on number alone: `apply` refuses that store, and a status
    that called it applied would say "ready" about a store nothing can open.
    """
    migrations = MIGRATIONS if migrations is None else migrations
    done = recorded(conn)
    lines = []
    for m in migrations:
        if m.version not in done:
            lines.append(Status(m.version, m.name, None))
            continue
        name, applied_at = done[m.version]
        lines.append(
            Status(m.version, m.name, applied_at, recorded_as=None if name == m.name else name)
        )
    known = {m.version for m in migrations}
    lines += [
        Status(version, name, applied_at, known=False)
        for version, (name, applied_at) in sorted(done.items())
        if version not in known
    ]
    return lines
