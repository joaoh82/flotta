# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This is the **implementation repo** for **Flotta**, an open-source fleet runtime for self-improving agents: `github.com/joaoh82/flotta`, public, AGPL. It is a separate git repo nested inside the planning workspace (`../`); confirm which repo you're in before any git operation.

> **Keep this file timeless.** No milestone status, test counts, live agent names or
> "next task" here: they go stale by construction. Status lives in `../docs/`, the
> queue in marvinapp, the detail in `docs/ENGINEERING_NOTES.md`.

## Parent project and source of truth

- **`../CLAUDE.md`** — the global working guidelines this file does not repeat: never touch `main`, worktree cleanup, marvinapp tasks and PR registration, the knowledge base, reserved port 3000.
- **`../docs/FLOTTA_PIVOT.md`** — the authority on what is being built (read its §0 revision notes first), with the agency plan in `../docs/flotta-pivot/` and per-feature records beside it. `../docs/development-plan.md` is v0.1, historical; its M0–M7 are **not** the pivot's.
- **This repo:** `docs/DEPLOY.md` (the deployment runbook), `docs/CONTRACT.md` (the box contract for custom agents), feature references (`EMBED.md`, `EMBED_ACTIONS.md`, `KNOWLEDGE.md`, `MCP_SERVERS.md`, `ALERTS.md`, `API_KEYS.md`, `WEBHOOKS.md`), `docs/history.md`, and **`docs/ENGINEERING_NOTES.md`: every sharp edge and subsystem note, by area. Search it for the module, route or table you are about to change.**
- **`vendor/hermes/`** (gitignored) — read-only reference clone at the pinned ref. Never modify it. It may lag the Hermes a box runs; for behaviour, measure a live box.

## What Flotta is

A **box** is an agent: a long-lived machine running `hermes serve` as PID 1 on port 9119, with its memory on a Fly volume at `/data/hermes`, asleep between conversations. A **workspace** (hours, no memory) is the M6 tier, schema only. The laptop is a thin client: `src/flotta/client.py` has a test that it never imports an agent or model client. Since M17 a box may instead run an agency's own image serving the box contract (`boxes.runtime = 'custom'`), translated by the door.

**Data flow:** a client (the web app, `flotta chat`) → the door at `<box>.flotta.dev` (tenant agents at `<box>--<client>--<org>`) → the control plane resolves and wakes → the door proxies to the box → events land in the store → the reconcile loop sweeps stranded work and sleeps idle boxes.

## Architecture

One durable store is the single source of truth for fleet state; everything else reads from or writes to it. Fleet state is written only by code that can reach the substrate, never by a box (D10).

- `src/flotta/store.py` — fleet state, thin SQL, no ORM. Boxes, clients, orgs, people, runs, usage, and polymorphic `events` keyed `(entity_kind, entity_id)`. Separate status vocabularies for boxes and tasks behind one validator (`_check_transition(kind, …)`).
- `src/flotta/db.py` — SQLite by default, Postgres when given a `postgres://` URL (`$FLOTTA_DATABASE_URL`), behind one `Connection` protocol.
- `src/flotta/migrations.py` — numbered, additive schema steps on top of the frozen `CREATE TABLE IF NOT EXISTS` baseline.
- `src/flotta/backend.py`, `backends/` — `create/start/suspend/stop/destroy/exec/state/endpoint`, routed on the endpoint scheme (`fly://`, `local://`). `create` never builds an image.
- `src/flotta/provision.py` — the verbs that change machines (`create_box`, `wake_box`, `stop_box`/`start_box`, `teardown_box`, `reconcile`, the idle sweep), serialised per machine by `machine_change`.
- `src/flotta/control/` — the control plane (`flotta serve`, on Render): the fleet API (`app.py`) and the reconcile loop (`loop.py`). `/health` reports whether the loop is sweeping.
- `src/flotta/door/` — the front door (a separate Fly app): resolve → wake → wait-for-ready → proxy, including the WebSocket; `contract.py` speaks the box contract, `conversation.py` limits what a chat ticket may send.
- `src/flotta/gateway/` — the model gateway: metering, budgets, and the MCP proxy, so no provider or upstream credential sits on a box.
- `src/flotta/auth.py` — scoped, expiring signed-JSON tokens (`SCOPES`, `ROLES`); `box:` subjects are confined to their own box. Revocation is a key rotation.
- `src/flotta/embed/`, `knowledge/` — the website embed service (`flotta embed`) and an agent's knowledge base.
- `src/flotta/box/` — code that runs *on* a box (credential helper, doctor, the `HERMES_REF` pin in `image.py`, boot steps, `hermes_skills/`).
- `src/flotta/cli.py` — Typer CLI; every command takes `--json`; exit `1` is a failure, `2` a refusal. Several commands go through the API when `$FLOTTA_CONTROL_URL` is set.
- `fly/` — the box image (`Dockerfile`, `box_entrypoint.sh`) and `fly/door/`.
- `adapters/`, `examples/` — MIT box-contract adapters and an example custom agent (`just check-adapters`).
- `dashboard/` — Next.js over the control-plane API, never the store: the self-hoster's fleet view. The product's web app is in `flotta-cloud`.

## Rules that apply to any change

Each has a story in `docs/ENGINEERING_NOTES.md`; these are the conclusions.

**Store and schema**
- A column change is a **migration**: additive (Render rolls back by running the old image on the new schema), never edited or renumbered once merged, a tuple of single statements. Never change a baseline table in the template.
- Every read-check-write transaction is **guarded** (`transaction(guard=…)`); an unguarded one silently becomes optimistic on Postgres and the hermetic suite cannot see it. `test_every_read_check_write_is_guarded` enforces it. Postgres has no `lastrowid`: use `execute_returning_id`.
- Check a transition's legality **before** writing its event; events are the audit trail.
- A new table must be in `store.PURGED_BY`, or `test_every_table_is_known_to_the_purge` fails.
- Usage is append-only, money is whole nanos, and a budget check **fails closed**.

**Tenancy and auth**
- Every route that names a box finds it through `_scoped_box`; another org's agent is the same 404 as none. A new `/api/boxes/{box_id}` route goes in `BOX_ROUTES` in `control/test_tenancy.py`; a new way to address an agent belongs in `door/test_two_orgs.py` too.
- Single-purpose scopes (`org:govern`, `report:send`, `embed:ticket`) are held alone and are never the operator.
- A new method on flotta-cloud's conversation page must be added to `door/conversation.py`, or a ticket's socket refuses it.
- Every Hermes-only verb starts with `provision.hermes_only` (or `refuse_custom`); forgetting it re-images or misconfigures a customer's own code.
- A box name is a DNS label (lowercase, no `--`), because the name is the address.

**Boxes, Fly and Hermes**
- Anything under `fly/` ships in the image: it does nothing on an agent until an image is built and the agent moves onto it. Say "needs a build" in the PR. A box's rootfs resets on restart and update, so anything an agent needs at run time is baked into `fly/Dockerfile`.
- Secrets reach a box only as Fly secrets, at boot. A variable in your `.env` does not reach a box unless something puts it there.
- The deployed control plane is pip-installed: never resolve a path from `__file__`.
- Bind `::` on a box (Fly's private network is IPv6-only); the door binds `0.0.0.0`.
- `flyctl machine exec` exits 0 when the command fails: read `--json`'s `exit_code`, where absent means zero. `flyctl ssh console -C` runs no shell. Send multi-line or user text base64.
- Fly's DNS resolves only running machines: address a box through `wake_box`. `started` is not ready (Hermes takes minutes on a small machine).
- Hermes is pinned (`HERMES_REF` in `src/flotta/box/image.py`) and bumped deliberately (`just hermes-check`, `just hermes-bump`). **A bump is a protocol change until a live conversation says otherwise.** Hermes has two session ids (database vs live gateway) that answer the same "session not found" when swapped; `message.complete` carries only the final segment of a turn; an agent's instructions (`SOUL.md`) are frozen per session.

**Testing**
- The suite pins decisions; nearly every real bug was found by running things. Verify a guard by reintroducing the bug, and try a change for real (`just local`, staging) before calling it done.
- A test token minted at import gets the default TTL (`test_import_tokens.py`).

## Conventions

- Python 3.11, type hints everywhere, ruff for lint and format, uv (`pyproject.toml` + `uv.lock`).
- pytest next to the code (`test_*.py`). Every store/provision change needs a test. The suite is **hermetic and $0**: every Fly touchpoint is injected, so `just check` needs no network, credentials or `flyctl`. CI (`.github/workflows/ci.yml`) runs it on every PR, plus the store suite on Postgres; keep the workflow free of secrets and real Fly.
- One commit per completed task, prefixed with the task ID (e.g. `FLOTTA-123: …`).
- Whenever a change lands a runnable command, add a justfile recipe in the same PR.
- Dashboard: TypeScript, no UI library beyond Tailwind; Node pinned in `dashboard/.nvmrc`. Regenerate `package-lock.json` on Linux (a macOS one breaks `npm ci`).
- Secrets only via Fly secrets, Render environment variables and `.env`; never hardcode. Check `.dockerignore` before adding a build context.
- `just` auto-loads only a file named exactly `.env`. Credentials and the Fly app name live in the **main checkout's** `.env`, not a worktree's.

## Commands

Everything runs through the **justfile** (`just` alone lists recipes).

```bash
just check                  # lint + tests: run before committing
just check-dashboard        # tsc + eslint (check does not cover the dashboard)
just ci                     # check + check-dashboard: what GitHub Actions runs
just test-one <keyword>     # a single test (uv run pytest -k <keyword>)
just test-postgres          # the store suite against a throwaway Postgres
just fmt                    # ruff format + --fix
just local                  # the whole fleet on this machine, stand-in agents, $0
just serve                  # the control plane on 127.0.0.1:8080
just door                   # the front door on 127.0.0.1:8081
just embed                  # the embed service on 8190
just dashboard              # the fleet view on :3001 (needs `just serve`)
just deploy-config          # every secret a first deployment needs (docs/DEPLOY.md)
just hermes-check           # Hermes drift: pinned vs latest vs local
just fly-doctor             # what is true about a live box (starts it first)
```

- **Run `just check` in the main checkout too**, not only in a worktree: it loads `.env`, and code under test re-reads it.
- **Run the CLI directly (`uv run flotta …`), never through `just`**: just re-splits variadic arguments. Against the deployed fleet: `just cli-setup` once, then `just fleet` and `just chat <agent>`.
- **Recipes that touch real infrastructure cost money** and never run in CI: `fly-build`, `fly-up`, `fly-cycle`, `fly-proof`, `fly-down`, `fly-auth`, `fly-secrets`, `box-identity`, `door-deploy`, `door-secrets`.
- The dashboard is on port 3001, never 3000.

## Knowledge base

Shared with the parent: `~/Documents/projects-knowledge/Projects/flotta/` (see `../CLAUDE.md`). Do not create a separate folder for this repo.
