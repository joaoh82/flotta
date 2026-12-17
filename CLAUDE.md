# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This is the **implementation repo** for **Flotta** — an open-source fleet runtime for self-improving agents. This repo is `github.com/joaoh82/flotta`, a separate git repo nested inside the planning-workspace parent (see below).

> **The project has pivoted. `../docs/FLOTTA_PIVOT.md` supersedes the v0.1 architecture** described
> in `../docs/development-plan.md`. Where they conflict, the pivot doc wins — treat the older
> documents as historical rather than reconciling them. Read **both** of its §0 revision notes.
>
> **The one-sentence diagnosis:** v0.1 put the disposable thing in the cloud and kept the persistent
> thing (the agent's memory) on the laptop. The goal requires the opposite — your Hermes lives in
> the cloud permanently, with its memory intact, and you talk to it from a thin client.
>
> **Two tiers, two lifetimes** (this vocabulary is load-bearing; use it):
>
> | | Lifetime | Memory | Substrate |
> |---|---|---|---|
> | **Box** — an agent | Months | Durable `/data/hermes` | Machine + volume |
> | **Workspace** — where code runs | Hours | **None** — the box remembers | Machine, no volume |
>
> There was a third — stateless Modal **shards** — **cut 2026-08-26**. Modal has left the codebase
> entirely; `src/flotta/worker/` and `flotta spawn` are gone with it. Fan-out belongs to M7, between
> persistent agents. Anything below still describing three tiers is stale, not subtle.
>
> **The pivot is delivered.** A box runs `hermes serve` as PID 1 with `HERMES_HOME` on a Fly volume,
> the control plane owns fleet state, and `flotta chat <box>` reaches an agent through
> `<box>.flotta.dev` from an empty directory — no `flyctl`, no tunnel, no fleet database. Boxes hold
> a real toolchain and clone private repositories while holding **no GitHub credential**.
>
> **This file does not track milestone status** — see *Where things stand*. The parent
> `CLAUDE.md` carries the current state and what is next.

## Parent project

**Parent project:** [flotta](/Users/joaoh82/projects/flotta_parent/CLAUDE.md) — read for shared dev commands, cross-service context, **and the global working guidelines** (never-touch-`main`, task management via marvinapp, reserved ports, engineering defaults). Those guideline sections live only in the parent `CLAUDE.md` — this file does not duplicate them.

### How I fit in

The parent (`/Users/joaoh82/projects/flotta_parent`) is a **planning-only workspace** holding the product and execution docs; it has no build/test tooling. This nested `flotta/` directory is the actual code. The two are **independent git repos** — confirm which one you're in before any git operation (the parent gitignores this directory). The authoritative planning docs live in the parent's `docs/` (see *Source of truth* below); this repo holds the implementation those docs describe.

*(No sibling table was auto-generated: the parent has a single implementation child and no sibling table or dedicated architecture section in its `CLAUDE.md`.)*

## Where things stand

**This file does not track milestone status, deliberately.** It described the
repo as of M4 while three milestones had landed, and had to be rewritten twice
in one session — because duplicating a status that lives elsewhere goes stale
by construction, and a confidently wrong file is worse than no file. Reading
the stale version already caused one wrong turn (see the `vendor/` caveat
below).

So: **`../docs/FLOTTA_PIVOT.md` is the authority on what is being built, and the
parent `CLAUDE.md` on what is done and what is next.** Read both at session
start. `../docs/development-plan.md` is v0.1's plan — historical, and its M0–M7
are *not* the pivot's M0–M7, which is the single easiest thing to confuse here.
It remains the home of the decision log.

This file covers what does not change between milestones — architecture,
conventions, and the sharp edges below.

### Sharp edges that outlive any milestone

- **`just` only auto-loads a file named exactly `.env`.** A `.env.local` is
  silently ignored — it looks configured and does nothing.
- **Secrets reach a box only through `flyctl secrets`, and only at boot.** Four
  channels could carry something to a machine and three of them do not: the
  `[env]` block in `fly/fly.toml` names three variables, `BoxSpec.env` is empty
  (`provision.create_box` builds `BoxSpec(name=name)`), and the image bakes in
  nothing. So a variable set in your `.env` does **not** reach a box unless
  something puts it there — `$FLOTTA_DOMAIN` was documented as reaching one for
  a whole PR and never did. `just fly-secrets` carries the provider vars, `just
  fly-auth` the dashboard credentials. Setting a secret restarts the machine,
  which is how a new value takes effect: the entrypoint reads them at boot.
- **A box's own identity is injected at creation**, not afterwards.
  `create_box` mints `box:<id>` and hands it to the backend in `BoxSpec` —
  `env` for what may be read off the machine (`FLOTTA_BOX_ID`,
  `FLOTTA_BOX_NAME`, the control URL, the commit domain) and `secrets` for what
  may not (`FLOTTA_BOX_TOKEN` alone). On Fly the secrets must be written
  **before** `machine run`, because a machine takes the app's secrets when it
  is created — which is why they travel in the spec rather than through a
  `set_secrets()` verb the caller would have to sequence. Rotation is
  `provision.rotate_identity` (`POST /api/boxes/{id}/identity`, `flotta token
  rotate`, Info → Identity → Renew), which writes **only the token** to the
  app **the box's endpoint names**. `just box-identity` is a caller of it; it
  used to import into `FlyConfig.from_env().app`, which on a per-agent fleet
  is the image-build app. `apply_secrets` deploys unstaged, and flyctl leaves
  a stopped machine stopped (`shouldSkipLaunch`, v0.4.102).
- **`--wait` or the row strands.** The *local* process records a task's
  outcome, not the container. Without `--wait` (and without a later `flotta
  watch`), the container finishes and the row sits at `running` forever.
  `flotta reconcile` sweeps those up.
- **A box is not a task, and the store enforces it.** Three status vocabularies
  with three transition tables: a box cannot be `done`, a task cannot be
  `stopped` or `torn_down`. One shared set would wave through exactly the
  transitions the table exists to reject. The *code* is shared
  (`_check_transition(kind, ...)`); the *words* are not.
- **`stopped` is not terminal, and that distinction is the product.** A stopped
  box costs disk and no CPU, still exists, and is expected to come back. v0.1's
  single `LIVE` set could not express it, so the store now separates "can still
  transition" from "burning CPU" (`BOX_ACTIVE`). Anything that filters the fleet
  must keep showing stopped boxes — hiding an idle fleet hides the point of it.
- **The concurrency cap is on tasks, not boxes.** v0.1 capped worker creation at
  1; carrying that to boxes would cap the fleet at one machine when the whole
  arithmetic assumes tens. A live task is what burns CPU, so that is what is
  rationed. `create_workspace(max_live=...)` is the same guard, wired and tested
  ahead of the tier that will use it.
- **The fleet store runs on SQLite or Postgres**, chosen by the value it is
  given: a `postgres://` URL selects Postgres, anything else is a SQLite path.
  `$FLOTTA_DATABASE_URL` is the switch (the same variable §8.3's Railway
  template wires). SQLite stays the default so `just check` needs no server.
- **Every transaction in the store is a read-check-write and must be guarded.**
  `transaction(guard="tasks")` is `BEGIN IMMEDIATE` on SQLite and
  `LOCK TABLE … IN SHARE ROW EXCLUSIVE MODE` on Postgres. An unguarded
  transaction silently drops to an optimistic `BEGIN` and the concurrency caps
  become racy — and **the hermetic suite cannot see it**: three transactions
  lost their guard during the migration and all 453 tests still passed.
  `test_every_read_check_write_is_guarded` reads the source and insists.
  **One exception:** the embed turn queue (`FleetStore._embed_queue`,
  FLOTTA-289) opens `guard=None` on Postgres and takes
  `pg_advisory_xact_lock` on `embed_turns:<box_id>` instead, so one embed's
  turns are serialized without locking the table for every embed; the
  ratchet allows `guard=None` only where that lock follows. On SQLite it is
  `BEGIN IMMEDIATE` like the rest;
  `test_concurrent_creates_cannot_both_win` (Postgres only) is the one that
  actually races two connections.
- **Postgres has no `lastrowid`.** Inserts that need the generated id go
  through `execute_returning_id` (`RETURNING id`), not `cursor.lastrowid`.
- **§M4/D3 says "the connection factory is already isolated". It was not** —
  the store called `sqlite3.connect` directly with inline PRAGMAs. M4 built
  that seam rather than swapping something behind one.
- **No store migration; delete the old file.** The schema is created with
  `CREATE TABLE IF NOT EXISTS`, so a pre-M0 `fleet.db` is not rejected — it
  quietly gains empty new tables beside the stale `workers` one and renders as
  an empty fleet. The same property has a useful half: a new **table** appears
  on an existing store by itself (this is how `box_repos` shipped with no
  migration), while a new **column** does not — verified, not assumed.
  `rm -f fleet.db fleet.db-wal fleet.db-shm`. Old rows are dropped rather than migrated
  on purpose: they describe one-shot task runs and there is no box for them to
  become.
- **A column change is a migration now (M11).** `flotta.migrations` holds
  numbered steps that run *on top of* the `CREATE TABLE IF NOT EXISTS`
  baseline, at every store open, each in its own transaction under the
  `schema_migrations` guard and recorded there. So the baseline is **frozen**
  for the tables it has: change one of them in the template and a fresh store
  and an upgraded one disagree. Migrations must be additive (Render rolls back
  by running the old image on the new schema), are never edited or renumbered
  once merged — a recorded version whose name differs is refused at open —
  and are a tuple of single statements, because `sqlite3.executescript`
  commits the open transaction. `flotta db status` reads the ledger without
  applying anything; `flotta db migrate` applies on purpose. **The baseline
  itself runs under `Connection.schema_lock()`** — a Postgres advisory lock —
  because `CREATE TABLE IF NOT EXISTS` is not safe against another session
  creating the same missing table there: the first deploy of the runner had
  every worker racing to create `schema_migrations`, and all but one failed on
  `pg_type`'s unique index.
- **Every box belongs to one client of one org (M11.4).** Migration 1 adds
  `orgs`, `clients` (keyed `(org_id, id)`) and `boxes.org_id` / `client_id`,
  both defaulting to `'default'`, and creates the default org and client in
  the same transaction, so every box made before it is the operator's. **Org
  and client ids are immutable DNS labels of at most 16 characters with no
  `--`** (`validate_tenant_id`): from M11.5 a box is reached at
  `<box>--<client>--<org>`, one label of at most 63, so the id length is the
  box name's budget. For the same reason **a box name may no longer contain
  `--`**. The box columns have no foreign key — SQLite refuses `ADD COLUMN …
  REFERENCES` with a non-NULL default while foreign keys are on — so the store
  is what writes them.
- **People are in the store from M12.1, and no secret is (migration 2).**
  `users` (one per email, trimmed and lowercased by `normalize_email`),
  `memberships` (a role in one org, and one client for a client viewer —
  validated by `auth.scopes_for_role`, so the store cannot hold a membership
  the auth layer would refuse to mint; a person may be in several orgs),
  `login_links` (sign-in links and invites) and `sessions`. **The store
  generates a link's or session's secret, returns it once and keys the row on
  `secret_hash()`**; `test_accounts.py` reads every table and fails if a
  secret appears in any of them. A link redeems once, under a guarded
  transaction (race test in `test_store_postgres.py`); unknown, used and
  expired all answer `None`. A session is revoked by deleting its row, and
  `disable_user` deletes them all. `create_session` takes the same `users`
  guard as `disable_user`, so a disable cannot land between its check and its
  insert (two-connection test in `test_accounts.py`).
- **A session is a credential from M12.2: `Authorization: Session <secret>`.**
  `require` turns it into **exactly the token its membership would mint**
  (`auth.person_token`: subject `user:<id>`, `scopes_for_role`, no `org` claim
  for the default org, the membership's client), so every scope and tenant
  check M11 wrote applies unchanged. `control/test_sessions.py` holds that
  equal to a token minted through `POST /api/orgs/{org}/tokens`, role by role,
  and `test_tenancy.py` runs its cross-org tests with sessions as well as
  tokens (the `credential` fixture). **The account, the membership and the
  session are re-read on every request**, so revoking, disabling or removing
  a membership is effective on the next one. **A session is honoured with or
  without a signing key**: it is a row, not a signature, and a keyless local
  control plane must still show a signed-in person their own org. A `user:`
  subject cannot be minted through the API; people get sessions.
  `GET /api/me` (anyone; for a session also the user, every membership and the
  session), `POST /api/auth/sign-out`, `GET /api/sessions` and
  `DELETE /api/sessions/{id}` (a session's own; another's is a 404). A session's
  public id is its hash, which is not a way in. A `user:` subject is refused by
  `auth.mint` itself, so no path mints one.
- **Sign-in is an emailed link from M12.3.** `POST /api/auth/link {email}` is
  an open route that **always answers `202 {"sent": true}`** and is limited
  per address and per caller (`control/ratelimit.py`, in memory, counting
  addresses with no account too — a limit only real accounts hit would answer
  "is there an account?" with a 429). The lookup, the link and the email run
  after the response. `POST /api/auth/redeem {secret, org?}` (open) trades a
  link for a session once, within 15 minutes, in the person's first org or the
  one named; every failure is the same 401. `POST /api/auth/switch {org}` (a
  session) is the org switcher: a new session there, this one ended.
  `POST /api/users` (operator only) and `flotta user add` put the first people
  on a fleet (`store.add_person`). **Links print to the log only on a keyless
  control plane or with `$FLOTTA_PRINT_SIGN_IN_LINKS=1`** (`mail.resolve_mailer`);
  a keyed one with no `$FLOTTA_RESEND_API_KEY` makes no link, because a printed
  link signs its address in for whoever reads the log. The link is
  `$FLOTTA_APP_URL/sign-in#<secret>`: a fragment, so no server or mail scanner
  ever receives the secret. `control/test_sign_in.py` opens with the guard
  (once, 15 minutes, never another address).
  **The per-caller limit's caller is the browser the web app names**
  (`X-Flotta-Caller-IP`, believed only on an operator token holding
  `auth:relay`), else the peer, seen past `$FLOTTA_TRUSTED_PROXY_HOPS` proxies
  (`caller_address`; `flotta serve` turns uvicorn's own proxy-header reading
  off so there is one reader). Without that, Render's proxy and the web app
  were each one caller for everybody, and thirty requests stopped all sign-in.
  `ratelimit.hit_all` checks every limit before counting any, so a refused
  request spends nobody's budget. Redeem checks against `store.login_link`
  (a look) before spending the link, so a wrong `org` is a 403 with the link
  still good.
- **A pending org cannot create an agent, through any route (M12.4).**
  `orgs.status` is `pending` | `active` | `declined` | `suspended` (migration 3, and 30 for `suspended`; every older
  org is `active`, as is one the operator makes). `FleetStore.create_box` calls
  `require_active_org` before the insert, and `test_pending_orgs.py` reads the
  source and fails if a second place writes a box row or calls
  `Backend.create`. `POST /api/boxes` and `provision.create_box` refuse earlier,
  before the occupancy probe, because on Fly that is a `flyctl` call.
  **Sign-up** is `POST /api/auth/sign-up {email, org, org_name}`: open, always
  `202`, sharing the sign-in limits; the org is made when the link is redeemed
  (`store.sign_up`), never when it is asked for, and someone who already has an
  org gets a sign-in link instead. **The sign-up email carries nothing the
  stranger typed** (`mail.sign_up_message`): anyone can sign up any address. The
  operator decides once: `POST /api/orgs/{id}/approve|decline`, `flotta org
  approve|decline`, `flotta org list --pending`. **Invites**:
  `POST /api/orgs/{id}/invites {email, role, client?}` (the org's admins), sent
  before the answer so a failure is a 502, a week long (`INVITE_TTL_S`); a
  pending org sends 3 per 15 minutes, an active one 20, a declined one none.
  `GET /api/orgs/{id}/members`, and `DELETE …/members/{user}` ends that person's
  sessions in that org only, withdraws their invites to it (opened or not, or a
  spare one undoes the removal), and refuses an org's last owner. Redeem answers
  with `purpose` (`sign_in` | `invite` | `sign_up`), and `/api/me` with
  `org_status`.
- **A browser opens a conversation with a chat ticket (M12.5).**
  `POST /api/boxes/{id}/ticket` (`box:chat`, scoped, and `admits`, so a box's
  token gets none for a colleague) answers `{ticket, ttl_s, url, protocols}`:
  `box:chat` on that box only, for `TICKET_TTL_S` (120 s), nothing woken. The
  page opens `new WebSocket(url, protocols)`, i.e. `flotta.chat.v1` plus
  `flotta.ticket.<ticket>`, and the door (`admit_ticket`) takes a ticket there
  and nowhere else: only from an `Origin` in `$FLOTTA_DOOR_ORIGINS` (unset means
  no browser), only for `/api/ws`, only to the box it names; it answers
  `flotta.chat.v1` alone, then does Hermes's login and Hermes's own ticket on the
  server side (`hermes_ticket`), because a browser can do neither. **A ticket is
  signed under its own name** (`_TICKET_DOMAIN`), so `verify` refuses every
  ticket and `verify_ticket` every token: a ticket cannot call the fleet API or
  ride the door's `Authorization`/`?access_token=` path, where no origin is
  checked, and a door built before tickets refuses them on the signature.
- **An agent can be a process on this machine (M12.6).** `$FLOTTA_BACKEND`
  picks where a *new* box goes (`fly` unless set; a typo is refused, not read
  as Fly), and `local` is `LocalBackend`: each agent is a stand-in for Hermes
  (`backends/standin.py`) on a loopback port, with `$FLOTTA_LOCAL_HOME/<name>/`
  as its volume. The stand-in speaks the handshake and the session methods
  the clients use, **Hermes's two session ids included**, and replies from a
  script, so no model is called. The endpoint is
  `local://127.0.0.1:<port>/<name>`, and `parse_endpoint` refuses any host
  but loopback. **Only a local door routes one** (`$FLOTTA_DOOR_LOCAL=1`, which
  `flotta door` refuses on a non-loopback bind): on Fly, loopback is the door's
  own machine. A mistyped `$FLOTTA_BACKEND` stops the control plane starting. Every connection the door
  and the backend make to a box ignores `$http_proxy`, which would otherwise
  carry a loopback request off the machine. Only the login is written to a
  stand-in's disk, never the model key. `just local` runs the whole
  fleet (control plane, door, agents) with its own key and password in
  `~/.flotta/local`, and never `.env`'s database, key or Resend. **The guard
  is `backends/test_local_offline.py`:** sign in, create, ticket, talk through
  the door, sleep, wake, destroy, with every socket and process recorded and
  anything off loopback, or anything but the stand-in, a failure.
- **The web app holds a conversation through the door (M12.10).** A ticket's
  `url` is `client.ticket_url`: `wss://<box>.$FLOTTA_DOMAIN/api/ws`, or the
  scheme, host and port in `$FLOTTA_DOOR_URL` (`browser_door` refuses at
  start anything that is not one; `just local` sets `ws://localhost:<door>`).
  **The local stand-in behaves as a stopped machine does**: it closes its open
  sockets (1001) when it stops, and `LocalBackend.stop` waits for the process
  to exit (reaping it: the control plane makes a backend per request, so the
  one stopping an agent holds no `Popen` and `kill(pid, 0)` called a zombie
  alive) and finds a hung one by the process it started. Before, a page
  talking to an agent that was put to sleep said "thinking…" for a minute.
  Scripted turns try a client against what a model does, for $0: `!tool`
  (a terminal command), `!approve` (a v2026.9.14 `approval` request,
  answered by id, then run or not), `!share` (a reply naming two files by their
  box paths, which the real guard publishes) and `!share approve`.
- **The operator can look at an agency as its owner, and change nothing (M12.9).**
  `POST /api/orgs/{id}/view-as`, from the operator's own session (a person in
  the default org who is not one client's: `store.is_operator`), answers a
  second session in that org for an hour (`VIEW_SESSION_TTL_S`), with
  `sessions.read_only = 1` (migration 4). It is no membership: `_session_token`
  honours it only while its holder is still the operator, turns it into an
  owner's token narrowed to `fleet:read` + `org:admin`, and **refuses every
  request made with it that is not a GET, HEAD or OPTIONS, before any route
  runs**, except signing itself out. `control/test_view_as.py` sends one to
  every changing route in the app's own route table and checks the store is
  untouched. Not for the default org, and not from a token. `/api/me` says
  `viewing_as`. Two operator reads came with it: `GET /api/users` (everyone,
  with their memberships) and `GET /api/fleet/boxes` (every org's agents;
  `GET /api/boxes` stays the caller's own org's).
- **A box's name is its address, and the address names its tenant (M11.5).**
  `store.create_box(name, org=, client=)` stores `support--acme--agency-x` in
  `boxes.name` (`flotta.address`); the default org's default client keeps
  bare names, so every live address is unchanged, and the long spelling of a
  default box is refused rather than accepted as an alias. The whole label
  being the name is load-bearing: **the Fly app is named after it and
  `FlyBackend.create` adopts whatever machine is already in that app**, so
  per-client name uniqueness would have let one org's `support` take over
  another's. `provision.create_box` therefore names everything after the
  label — the probe, the spec (even a caller's), the identity — and a tenant
  box's own token carries its `org`/`client` claims (a default box's token is
  byte-identical to before). `POST /api/boxes` takes `org`/`client`,
  defaulting to the token's claims, and answers creating where the token may
  not act with the same 404 as a client that does not exist. **The door reads
  the tenant off the hostname and refuses a mismatched token before calling
  the control plane at all**; the check against the resolved row still runs,
  because the control plane resolves ids too and an id carries no tenant.
- **A headless `run_conversation` does NOT populate `state.db`.** SEAM_NOTES Q3
  describes a rich schema (sessions, messages, FTS); measured on a live box,
  after a completed turn `state.db` holds exactly one table
  (`async_delegations`, zero rows). Those tables are written by the
  gateway/CLI path, not by `AIAgent.run_conversation`. So conversation
  *history* does not survive that path — **memories and skills do**, and that is
  the surface the pivot's claim actually rests on. **M3 changed this for boxes:**
  `hermes serve` brings up the whole schema, so a box's conversation history
  now survives a restart. The note is kept because the distinction still bites
  — the headless path writes one table, the serving path writes the schema.
  **The table count is a Hermes version detail, not a constant:** v2026.8.19
  brought up 22, v2026.9.7 brings up 38, and an existing box's `state.db`
  created by the older one was **migrated in place** by the newer — measured on
  `eng-b` after a real upgrade, on its own durable volume. That migration
  happening is what makes a Hermes bump safe for agents that already have
  history; it is worth re-checking on the next bump rather than assumed.
- **Anything under `fly/` ships in the box image, so it needs a build before
  it can be observed.** `box_entrypoint.sh` is `COPY`'d into the image; a
  change to it merged and deployed to the control plane changes *nothing* on
  any agent until `just fly-build` or "Update agents" makes a new image and
  agents move onto it. FLOTTA-40's seeding landed on the control plane, was
  tested against an image built the day before, and did nothing — the env
  reached the machine and no entrypoint read it. Say "needs a build" in the
  PR, and build before asking anyone to test.
- **Flotta boxes deny an unanswered approval after 60s, not Hermes's 300s.**
  `box_entrypoint.sh` runs `python -m flotta.box.approvals` before `hermes
  serve`, which writes `approvals.timeout` into `$HERMES_HOME/config.yaml`
  only where nobody has set one — absent, or still at Hermes's default of 300
  — so a value somebody chose survives every boot. A partial `approvals:` block
  is safe: measured on a box, Hermes deep-merges `config.yaml` over its
  defaults and `mode` stays `smart`. **The `${HERMES_VENV:-…}` default on that
  line is load-bearing**: the entrypoint runs `set -u`, and an unbound variable
  exits the shell before `|| true` is ever reached — a missing venv would have
  stopped the agent booting. `test_recipes.py` runs the line under `set -euo
  pipefail` with no venv to prove it (FLOTTA-60).
- **A screen is per agent, and a screen agent is never below 4096 MB
  (FLOTTA-208).** `boxes.screen` is the switch; `SCREEN_MIN_MEMORY_MB` in
  `flotta.backend` is the floor, and every box payload carries it
  (`screen_min_memory_mb`). Creating with `screen: true` and no size gives the
  floor (a member may; naming a size is still an owner's), a named size below
  it is a 422, and `_size_plan` refuses any resize below it, so the API, the
  CLI and any later caller meet one check. `PUT /api/boxes/{id}/screen`
  (`flotta screen on|off`) turns it on with the resize in the **same** `machine
  update`: `FLOTTA_SCREEN` is plain env, not a secret, which is what lets
  `Backend.resize(..., env=)` carry it. Off keeps the size. **On the box, unset
  is off**, and off is not a no-op: the image carries Chromium and cua-driver
  for everyone, so `flotta.box.screen` puts `computer_use` and `browser` in
  `agent.disabled_toolsets` on every agent without a screen. It records what it
  wrote in `$HERMES_HOME/.flotta-screen.json` and takes back only that.
- **Nothing sleeps, stops, restarts or re-images an agent under a person on its
  screen (FLOTTA-211).** A takeover runs no turn, so the door holds the agent
  awake two other ways. An open `/api/display/ws` touches only for a person's
  RFB input since the last beat (key, QEMU extended key, pointer, clipboard;
  `is_presence`, framed as Hermes's `rfb_filter.py` frames them), never
  for noVNC's endless FramebufferUpdateRequests, so a forgotten tab sleeps. And
  the door reads Hermes's lease off every `/api/ws` it relays (`LeaseWatch`;
  plus a `display.status` of its own after a page closes its screen, which can
  hand the lease back with nobody left to hear it) and posts it to
  `POST /api/boxes/{id}/screen-lease` with `fleet:route`. The control plane
  writes `screen_lease` only when it is news (each event is activity). A human
  lease keeps a running agent out of the sweep **until `SCREEN_HOLD_CAP_S` (4 h)
  of no activity at all**, then it sleeps and `screen_hold_lapsed` is written,
  which disarms that lease until the screen changes hands again. While held,
  sleep, model, size, screen, connection, gateway and identity answer
  409 naming who and since when. `?force=true` is the operator's or the org
  owner's (the agent can write `lease.json` itself, an accepted residual risk);
  `screen_hold_forced` is written only once the verb went ahead, and ends the
  hold. An upgrade is not refused: it is a request applied only while the agent
  sleeps (FLOTTA-319), and a held screen keeps it awake, so the request waits.
  Forces and lapses are `NOT_ACTIVITY`: they move neither the idle clock nor
  the cap.
- **An upgrade is a request, applied only while the agent sleeps (FLOTTA-319,
  migration 59, `src/flotta/upgrades.py`).** `POST /api/boxes/{id}/upgrade`
  answers 202 with the agent's open request (`upgrades`); asking again is the
  same request, another image replaces one still queued, and one being applied
  is a 409. The reconcile loop starts a queued request only for a `stopped`
  row whose machine is stopped or suspended, on a thread, at most two at once:
  snapshot the volume, re-image, boot and run `box/selfcheck.py` over exec
  (Hermes serves, `state.db` and memories read back, the gateway resumes the
  newest conversation; no model call), put it back to sleep; a failed check
  moves it back onto `previous_image` (`rolled_back`), and if that fails too it
  is `failed`, naming the snapshot. The outcome is read from the machine after
  a substrate error, never from flyctl's exit code (FLOTTA-177). **One change to
  a machine at a time:** `provision.machine_change` is a lease (`box_leases`)
  taken by every verb that changes a machine; a second answers `MachineBusy`
  (409; 503 on `/wake`, which waits up to `WAKE_LEASE_WAIT_S` first). A request
  stranded by a restart is retried up to `MAX_ATTEMPTS`. A **rollout**
  (`/api/rollouts`, and what `/api/hermes/update` ends in) queues every agent,
  the default org's first; the others wait (`waiting = "canary"`) until those
  pass, and one that does not pass stops it. **Staging first:**
  `$FLOTTA_IMAGES_STAGED_IN` (production only) accepts only an image whose tag
  names its commit and Hermes (`box/image.image_label`, set by `fly-up` and
  `images.build_box_image`) and whose commit has a green `staging` status.
- **Every update is one pipeline, and a new Hermes is tried on staging by
  itself (FLOTTA-320, migration 60, `src/flotta/releases.py`).** Up to date
  means the newest Hermes release built at the commit this control plane runs.
  `POST /api/updates` (every agent), `POST /api/boxes/{id}/update` (one) and the
  automatic job all call `releases.ensure`, which uses an image that exists or
  starts a `builds` row: `testing` (production asks staging,
  `POST $FLOTTA_STAGING_URL/api/hermes/tests` with `$FLOTTA_RELEASE_TEST_TOKEN`;
  staging builds that Hermes, upgrades its `$FLOTTA_RELEASE_TEST_AGENTS` while
  they sleep and has each answer a real question) → `building` → `done`, then
  `after_json` says who moves: a rollout, some agents, or the automatic ones. A
  Hermes that fails on staging is never built here; nobody edits a pin. A second
  ask for the same Hermes joins the build under way. **Automatic updates:** the
  `FLOTTA_AUTO_UPDATE` setting (off by default) and `boxes.auto_update` (NULL
  follows it) — the loop queues the operator's own agents first, then the
  clients', and stops on one that failed on that image. **The fleet's Hermes**
  (`fleet.hermes_ref`, on `/health`) moves when every agent is updated, and
  `production.yml`/`staging.yml` build the deploy's image at it. From Hermes
  v0.23 the image finds Chromium through PM's store (`fly/screen_tools.py`),
  and from v1.0 `box/hermes_compat.py` keeps `hermes serve`'s socket in the
  process (`dashboard.sessions: legacy`), or the door's socket closes 4513.
- **"Needs you on the screen" is a handoff, and a run waits for one parked (FLOTTA-213,
  migration 36).** Hermes has no pause-for-a-person tool, so an agent with a
  screen runs `flotta-handoff "<why>" [--url]` (the `flotta-screen` skill, offered
  only where the `browser` toolset is on, and the command refuses with no
  `FLOTTA_SCREEN`) and ends its turn. `POST /api/boxes/{id}/handoffs` (`box:peer`,
  409 without a screen) keeps one open per agent; `GET /api/handoffs` lists them
  for whoever may drive (a client's people only with `client_screen_control`, a
  client viewer never); `POST /api/handoffs/{id}/dismiss` is the agency's.
  **A hand-back counts only from a person**: FLOTTA-211's `LeaseWatch` reports
  one (`handed_back_at` on `/screen-lease`) when a socket whose ticket may drive
  the screen sends `display.lease.release` and Hermes's answer to that request
  gives the lease back to the agent, timed by the door's clock. The box's own
  lease frames prove nothing: the agent has root and can move its lease. **A run's turn ending with a handoff open parks
  the run** (`RunLoop._park`): it stays `running`, so its agent stays awake, but
  holds none of `MAX_CONCURRENT`; each sweep looks at parked runs first, carries
  a handed-back one on in the same stored session (`through_door(resume=)`),
  ends a dismissed one `cancelled` and one past `RUN_TIMEOUT_S` `failed`.
  Emailed after 60 s like approvals, **at most once per agent in 20 minutes**,
  and again when a reused handoff names a different run (`notice_for`).
- **An agent shows people files by publishing them, never by a path (FLOTTA-316,
  migration 58, `docs/DEPLOY.md` step 13).** `flotta-share` (`flotta.box.share`, the
  `flotta-previews` skill) sends a file, or a page with its folder, to `POST
  /api/boxes/{id}/artifacts` as the box. `flotta.artifacts` holds the caps and what
  a kind is (decided from the bytes, not the name); `flotta.artifact_storage` is
  the one way to the bytes, the database or a bucket, and each artifact records
  which. **Nothing published is served by the control plane's own name**:
  `preview.PreviewHost` wraps the whole app and answers signed links under
  `$FLOTTA_PREVIEW_URL`'s host alone, sandboxed, with `connect-src 'none'`.
  A link is minted per read, after the tenancy check, for 15 minutes.
  **The path guard is on the box, not in the door or the gateway**
  (`flotta.box.path_guard`, a Hermes `transform_llm_output` plugin): only the box
  can tell whether a path is a file, and there the text stored is the text shown.
  It publishes rather than telling the agent off, which would cost a turn, and it
  leaves source code alone. **It sees only a turn's last message**, and an agent
  asking for approval names its paths before a tool call, so `before_turn`
  (`pre_llm_call`) tells the agent first: a skill's description alone did not,
  with a real model. What is published in the agency's own conversation is
  not shown to the client (`client_sees`). An answer goes back as a `notice` run.
- **The projects folder is on the rootfs and is lost on every image update.**
  `$FLOTTA_WORKDIR` (default `/workspace`) is created by the entrypoint on the
  machine's disk, not on `/data`, because a `node_modules` on the 1 GB memory
  volume would take the agent with it. `machine update --image` — which is
  what "Update agents" does — swaps that disk. FLOTTA-56 / D15 accepts the
  loss: the agent is told to clone if absent (standing instructions at
  create, and the `flotta-projects` skill after the next image build). The
  Info panel and the Update confirmation say so. A second volume is M6's
  workspace tier, not this. The setting is a fleet default for **new**
  agents; existing ones keep the path they were created with. **Needs a
  build** for the skill to be on a box — the env var and the seed do not.
- **An agent learns what Flotta gives it from a skill in the image, not from
  its volume or its working directory.** `flotta-repos` (FLOTTA-61) lists the
  repositories a box may use, via `GET /api/boxes/{id}/git-credential/repos`,
  under the `git:credential` scope the box already holds and confined to its
  own box like minting is. The agent finds it through the
  `flotta-github-access` skill in `src/flotta/box/hermes_skills/`, which
  `python -m flotta.box.skills` registers as `skills.external_dirs` in
  `config.yaml` at boot: read-only, indexed in every session's prompt, moving
  with the image. **Not `AGENTS.md`**: Hermes reads it from the session cwd,
  resolved from three settings, and on `eng-g` the process ran in
  `/workspace` while its sessions reported `/root`. Hermes truncates a skill
  description in the index at **60 characters**, and demotes some categories
  to names-only in coding sessions — `test_skills.py` pins both. The directory
  is `hermes_skills`, not `skills`, because `.dockerignore` excludes `skills/`.
- **The deployed control plane is `pip install`ed, not run from `src/`.** A
  path resolved relative to a module (`Path(__file__).parents[n]`) is the
  repo root in a checkout and somewhere under site-packages on Railway.
  `flotta.images` guessed and the first "Update agents" failed on it, safely;
  it now reads `$FLOTTA_BUILD_CONTEXT`, which the Dockerfile sets to `/app`.
  A test that "this checkout is valid" cannot see this class of bug.
- **Standing instructions are `$HERMES_HOME/SOUL.md`, seeded once — and read
  once per *session*, not per turn.** The earlier version of this note said
  "per turn, not per boot, so an agent that edits its own persona sees the
  change on the next message". **That is wrong**, and believing it cost a
  whole debugging session. `load_soul_md` does run while building a prompt,
  but `build_system_prompt_parts` is rendered once when a session starts and
  is documented "Never re-rendered mid-session"; the result is persisted in
  `state.db` (`system_prompts(hash, prompt)` + `sessions.system_prompt_hash`)
  and the upsert that stores it is
  `system_prompt_hash = COALESCE(sessions.system_prompt_hash, excluded…)`, so
  **the first hash a session gets is the one it keeps, forever.** The freeze is
  deliberate: the prompt is assembled in `stable`/`context`/`volatile` cache
  tiers so a provider can reuse the longest prefix, and re-rendering the
  identity slot mid-conversation would re-bill every turn.
  So **changing an agent's instructions requires a session boundary.** Two
  exist: `session.create` (what the app's "Start over" and every `flotta chat`
  do) and compaction, which forks a *child* session with a freshly rendered
  prompt (`publish_compression_child`). There is **no `session.reset` RPC** —
  the name appears in `tui_gateway/host_supervisor.py` as an idle-gating
  policy entry only, and `_reset_session_agent` is reachable from the terminal's
  `/new`, not over the app's socket. Measured on `eng-r` at v2026.9.11: a
  session started before the file existed kept the stock Hermes identity across
  a re-image and every "Update agents", because the frozen prompt lives on the
  volume, which is exactly what a roll preserves. The control plane hands the seed over as `FLOTTA_INSTRUCTIONS`
  in the machine's env, and `box_entrypoint.sh` writes the file **only when
  it is absent** — the volume copy is the agent's from then on, and a re-image
  keeps it. The store's `box_meta.instructions` is the *record* of what Flotta
  last wrote, not the live prompt — the agent may have edited its own copy
  since. `box_meta` is a side table because a new column on `boxes` would not
  appear on an existing store (FLOTTA-40).
- **Changing instructions is `PUT /api/boxes/{id}/instructions`, never
  `/meta`.** `/meta` is a label the fleet keeps; this reaches a machine.
  `provision.set_instructions` wakes the box (`exec` starts it), writes
  `/data/hermes/SOUL.md`, records the value and appends an
  `instructions_changed` event. **The content travels base64** — `exec` runs
  through `flyctl ssh`, where multi-line input is mangled and every shell
  metacharacter in a person's prose is a way to run something else on a
  machine whose agent has root. Clearing removes the file rather than writing
  an empty one, because Hermes seeds its own default when it is absent and an
  empty file is an agent with no identity at all.
- **"When did the instructions change" is read from the events table, not a
  column.** `box_meta.updated_at` also moves on a *rename*, and the app starts
  a fresh conversation when instructions are newer than the session it was
  about to resume — so conflating the two would throw away a transcript over a
  typo fix. `store.instructions_changed_at` reads the newest
  `instructions_changed` event, ordered by `id` rather than `ts` because two
  events in the same second tie on the timestamp. The single-box API exposes it
  as **epoch seconds** (the fleet list does not — it is a query per box on the
  path that redraws the sidebar on a timer), so the window compares it against
  a Hermes session's `started_at` with a subtraction instead of a date parser.
- **The memory tool must be named in the prompt.** "Remember X" is treated as
  conversational and writes nothing; the box then honestly reports an empty
  memory store on recall, which looks exactly like a durability failure and is
  not one. "Use your memory tool to save this fact permanently: X" writes
  `$HERMES_HOME/memories/MEMORY.md`.
- **Memory accumulates across runs, so test questions must be run-scoped.** The
  M2 proof once passed by answering with a passphrase from a *previous* cycle.
  That is the product working correctly and the test being wrong — the fix is a
  question only this run can answer, never wiping the store between runs.
- **A box's memory outlives its machine.** Verified: the machine was destroyed
  outright, `create_box` provisioned a new one, and `/data/hermes` came back
  byte-identical (same SHA-256 on `memories/MEMORY.md`). The volume is the box;
  the machine is replaceable. That is also the "fork a box" primitive §M2
  gestures at, already working.
- **`fly image show` returns `null` when an app has no machines.** It derives
  the image *from a machine*, which is exactly the moment `create` needs one.
  Read `flyctl releases` (`ImageRef`, newest complete release) instead — an
  image belongs to the app's release history, not to any machine.
- **`create` never builds an image.** Building is a fleet operation — build
  once, create many boxes — so `BoxSpec.image` names an existing one and
  `just fly-up` owns producing it. The same split will hold for a Firecracker
  rootfs.
- **aiohttp will not store cookies for an IP host** unless the jar is built
  with `unsafe=True`. A tunnel is always `127.0.0.1`, so without it the login
  returns 200, the cookie is dropped, and the next call is anonymous — which
  surfaces as a bare 401 from `/api/auth/ws-ticket` and reads as bad
  credentials rather than a cookie-jar policy.
- **The box's agent protocol is JSON-RPC 2.0 over `/api/ws`.** The server
  speaks first (`gateway.ready`), then `session.create` -> `{session_id, info}`
  and `prompt.submit` `{session_id, text}`. **The reply is an *event*
  (`message.complete`), not the RPC result** — the `prompt.submit` response only
  acknowledges the submit. `message.complete` carries the whole text, so
  reassembling `message.delta` is a rendering choice, not a requirement.
- **`hermes serve` does not read the `FLOTTA_*` provider vars.** The Tier 3
  one-shot path passes base_url/api_key straight to `AIAgent`; the gateway
  resolves a provider through Hermes's own config instead, so a box with only
  `FLOTTA_*` set answers every turn with "No inference provider configured".
  `just fly-secrets` sets both vocabularies — `OPENROUTER_API_KEY` for
  OpenRouter, `OPENAI_*` otherwise. Found by sending a real turn; no test
  could have caught it.
- **A turn can stop and wait for a person: `approval.request`.** Hermes gates
  terminal commands it considers risky. The box runs `approvals.mode = smart`
  (the default with no `config.yaml`): a second model judges the command, and
  when it escalates the gateway emits an `approval.request` **event** mid-turn
  — payload `request_id`, `command` (already redacted), `description`,
  `pattern_key`, `choices` from `once` / `session` / `always` / `deny` — and
  blocks until the client sends the **RPC** `approval.respond`
  `{session_id, request_id, choice}`. Unanswered, it denies after
  `approvals.timeout` (default **300s**, fail-closed — "silence is not
  consent"). Until FLOTTA-60 the app ignored the event, so a turn sat on
  "thinking…" for five minutes blocked on a question nobody was shown. An
  unrecognised `choice` is silently treated as `deny`, which is why the app
  validates it. The resume payload carries `pending_approval` when one is
  outstanding.
- **A turn reports its steps as events, and their payloads are measured, not
  read from `vendor/`.** Captured on `eng-g` at v2026.9.11: `tool.generating`
  `{name}`, `tool.start` `{tool_id, name, context, args}`, `tool.complete`
  `{tool_id, name, duration_s, result: {error, exit_code, output}, args}`,
  `reasoning.delta` / `message.delta` `{text}` (empty deltas arrive between
  phases). **`thinking.delta` is Hermes's terminal spinner** (`"◉_◉
  processing..."`), not the agent — never show it. A terminal command that
  fails has `error: null` and a non-zero `exit_code`, so reading only `error`
  calls it a success. **`message.complete`'s text is only the final segment**:
  whatever the agent said before a tool is *not* repeated, so the desktop
  app turned that narration into its own line (`Step::Said`) when the tool
  started, and the web app's conversation (flotta-cloud
  `src/conversation/hermes.ts`) has to do the same.
  The desktop app's `a_turn_shows_its_steps_as_they_happen` (`just app-live`)
  re-checked both on a Hermes bump until the app was removed (FLOTTA-80); now
  check them by hand in a live web-app conversation (FLOTTA-61).
- **Hermes v2026.9.14 asks for approvals instead of announcing them.** The
  question used to be an `approval.request` *event* answered by the
  `approval.respond` RPC. From v2026.9.14 it is a **server→client JSON-RPC
  request** (`tui_gateway/server_requests.py`):
  `{"id":"srq-…","method":"approval","params":{request_id, command,
  description, pattern_key, choices, …}}`, answered by a **response frame**
  `{"jsonrpc":"2.0","id":"srq-…","result":{"choice":"once"}}`. A request that
  times out or is interrupted is withdrawn with a `request.cancel`
  `{id, method, reason}` event. The same mechanism carries clarify, sudo and
  secret prompts. Rolled onto it, the desktop app ignored the frame: no card,
  and every approval denied by the 60s timeout, with the live test reporting
  "the model never reached the gate" while each turn took 65s (FLOTTA-64). It
  then read both forms and answered each on its own path (`answer_for`), as the
  web app's conversation and the door's gate (`door/conversation.py`) do. **A
  Hermes bump is a protocol change until a live conversation says otherwise** —
  hold one with an agent in the web app before calling it done. The live test
  that did this, `just app-live`, left with the desktop app (FLOTTA-80).
- **Approvals are granted by pattern, not by command — so nothing offers
  `always`.** Hermes records `session` and `always` against the command's
  `pattern_key` (e.g. `delete in root path`), not the command itself. Measured
  on `eng-g`: answering `session` for `rm -rf /tmp/…-a` let `rm -rf /tmp/…-b`
  run with **no approval asked**. `always` does the same **permanently**,
  writing the pattern to `command_allowlist` in `$HERMES_HOME/config.yaml` on
  the volume — surviving restarts, re-images and updates, invisible in the app.
  A button beside one command must not grant a category forever, so the web
  app's `APPROVAL_CHOICES` (flotta-cloud `src/conversation/hermes.ts`) omits
  `always`: `validChoice` drops it from the card, and `approvalAnswers` offers
  only once and deny. For a client's ticket the door enforces it too, rebuilding
  every answer from `CLIENT_APPROVAL_CHOICES` (`flotta.approval_choices`). The
  desktop app did the same in `agent.rs` until it was removed (FLOTTA-80). The card names the pattern
  that "Allow for this conversation" would cover (FLOTTA-62). `session` is not
  persisted — `config.yaml` is unchanged after one.
- **To trigger an approval on purpose, ask for a routine command, not a scary
  one.** A model asked to `curl … | sh` refuses on its own before the tool is
  ever called, so the gate never fires — three fresh sessions in a row did
  exactly that. `rm -rf /tmp/flotta-approval-probe` reads as ordinary cleanup
  to the model and is still flagged ("delete in root path"), escalating on
  three runs out of three. The path does not exist, so a wrong answer removes
  nothing. It ran through the desktop app's turn loop as
  `FLOTTA_BOX=eng-g just app-live` until that app was removed (FLOTTA-80).
- **A provider failure arrives as a normal `message.complete`** whose text is
  an error string, with `status != "complete"`. Returning it as the reply would
  print "No inference provider configured" as though the agent had said it.
- **The box's auth flow** is `POST /auth/password-login` ({provider, username,
  password}) for session cookies, then `POST /api/auth/ws-ticket` for a
  single-use 30s ticket, then `WS /api/ws?ticket=...`. The ticket exists
  because a browser cannot set headers on a WebSocket — mint one per
  connection rather than caching it.
- **Fly's internal DNS only resolves *running* machines.** Addressing a
  stopped box fails with "host was not found in DNS", which reads as a bad
  address rather than a sleeping agent. Anything that addresses a box must wake
  it first — `provision.wake_box`, which `flotta chat` calls.
- **`wake_box` is not `start_box`.** `start_box` is the operator's verb and
  refuses anything that is not `stopped`, because asking to start a
  mid-provision box is a mistake worth reporting. `wake_box` is the
  *addressing* path: it does not care what state the box was in, and it
  reconciles a row that disagrees with the substrate (Fly can stop a machine on
  its own during a host drain). §M7: "delegation wakes a stopped box; it does
  not create one".
- **Credentials and the app name live in the MAIN checkout's `.env`.** It is
  gitignored, so a worktree copy dies with the branch — the Fly app name was
  lost that way once, and `FLOTTA_BOX_PASSWORD` a second time. `just fly-auth`
  re-mints.
- **Fly's private network is IPv6-only — bind `::`, never `0.0.0.0`.** An
  IPv4-only bind is invisible to `flyctl proxy`, which dials the machine's
  `fdaa:` address: the connection resets and nothing in the logs explains it.
  Diagnosed by reading `/proc/net/tcp6` on the box, where the only IPv6
  listener was port 22. `::` binds IPv6 and, with Linux dual-stack, accepts
  IPv4 too. The same trap catches health checks: probe **both** address
  families or a perfectly healthy box reports as down.
- **Do not build shell incantations for `fly ssh` — ship a command.** Checking
  a box's state through `flyctl ssh console -C "..."` wrapping `/bin/sh -c
  '...'` wrapping `python3 -c "..."` is three layers of quoting, and one
  attempt ended up spelling a path as `chr(47)+chr(100)+...` to escape them.
  `python3 -m flotta.box.doctor` (`just fly-doctor`) has no quoting problem and
  reports the things worth asking: HERMES_HOME on the volume, the session
  schema, memories, skills, whether Hermes is listening.
- **`flyctl machines start` needs an id.** A bare `--app X` fails with "a
  machine ID must be specified when not running interactively". Swallowing that
  with `|| true` is worse than not trying: the failure resurfaces as `fly ssh`'s
  "app has no started VMs. It may be unhealthy or not have been deployed yet",
  which sends you to check deploys and health for a box that is merely asleep.
- **`started` is not `ready`.** A machine reaching `started` says nothing about
  Hermes, which imports the agent first (~6s). Any check run straight after a
  start needs a bounded wait — `flotta.box.doctor --wait-s`.
- **`fly ssh` needs a running machine.** A stopped box gives a connection
  error, not "the box is stopped" — `just fly-doctor` starts it first.
- **`flyctl ssh console -C` does not run a shell.** It execs the string as
  argv, so `echo a; cat b` runs `echo` with the literal arguments `a;`, `cat`,
  `b` — no error, just quietly wrong output. `FlyBackend.exec` wraps commands
  in `/bin/sh -c` for this reason. Heredocs are still mangled in transit
  (base64 them), and a backgrounded process does not survive the session.
- **`exec` goes through `flyctl machine exec`, not `ssh`, because ssh does not
  work from the control plane.** `ssh console` needs a WireGuard tunnel and an
  org SSH certificate, set up per invocation. FLOTTA-58's instruction write was
  the **first caller of `exec` from Railway** — every other control-plane verb
  uses the Fly API — and it spent 90 seconds and returned 500. The same probe
  through `machine exec` takes **0.4s**. A capability nothing had exercised is
  not a capability you have; the hermetic suite could not see this because the
  fake backend answers either way.
- **`flyctl machine exec` exits 0 when the command fails.** It prints
  `Exit code: 3` on stdout and returns success to the shell. Reading
  `returncode` calls every failure a success — the same fail-open shape as the
  `|| true` listing bug, now caught three separate times in this repo. Use
  `--json` and read `exit_code`.
- **In that JSON, an absent `exit_code` means zero.** flyctl omits every empty
  field, so a command that succeeds silently answers `{}` — and writing a file
  is exactly that, because a redirect produces no stdout. Measured on `eng-r`:
  `echo hi` gives `{"stdout": "hi\n"}` with no `exit_code`, `echo hi > /tmp/x`
  gives `{}` **and the file is written**, `exit 3` gives `{"exit_code": 3}`.
  Defaulting the absent field to a failure looks like prudence and is not: it
  reported every successful instruction write as a refusal while the file was
  on the volume. The guards that keep this honest are elsewhere — flyctl
  exiting non-zero, and a body that will not parse, are both refusals before
  the exit code is ever read.
- **Suspend is not faster than stop — it keeps memory.** Measured, 3 runs
  each: cold stop reaches `started` in ~0.31s, suspend in ~0.43s. What suspend
  buys is the VM's RAM (uptime 44.4s -> 53.5s, versus 72.1s -> 6.7s cold).
  §8.4 argues for suspend on latency grounds and that part is wrong; the
  state-preservation reason is right and is why `prefer_suspend` is the
  default. It is worth nothing while PID 1 is `sleep infinity`, and everything
  once a box runs Hermes as a service.
- **The Fly app name belongs in the main checkout's `.env`, not a worktree's.**
  It is gitignored, so a worktree copy dies with the branch — and the fleet's
  address goes with it. `just fly-whoami` shows what is resolved.
- **`stop` is refused while a box has live tasks.** Until a backend can really
  suspend, stopping changes a row and nothing else — the container keeps
  running and keeps billing while `count_active_boxes()` reports zero. A
  `stop` that does not stop spend is a money footgun with a reassuring name.
  When M2 lands real suspend this becomes a decision (snapshot mid-task)
  rather than a refusal.
- **Only `running` can stop; only `stopped` can start.** `provisioning ->
  running` is legal in the store (it is how `spawn_box` records a launch), so
  an unguarded `start_box` would wake a box mid-spawn into `running` with no
  endpoint — the wake/create collapse the pivot doc warns about — and then make
  `spawn_box`'s own transition illegal, stranding a billed container. Both
  functions refuse with `ProvisionError` (CLI exit 2).
- **Check transition legality *before* writing the event.** `add_event` then
  `update_*_status` looks harmless and is not: an illegal transition leaves a
  committed event describing something that never happened, then raises. Events
  are the audit trail; a lie in them outlives the traceback.
- **Tasks have two clocks.** `created_at` (insert, NOT NULL) is when the work
  was asked for; `started_at` (nullable, stamped on `pending -> running`) is
  when something began doing it. Anything measuring runtime or deadlines —
  `billable_seconds`, `overdue_tasks`, the CLI's duration column — must use
  `started_at`, and must treat NULL as "never ran". Using the insert clock
  bills a task for waiting on a sleeping box and reconciles it to `failed` for
  having waited, which is the opposite of what a sleeping fleet is for.
- **Hermes is pinned and bumped deliberately** (D13). `just hermes-check`
  reports pinned vs. latest vs. your local install; `just hermes-bump REF`
  moves it and re-verifies live. Tracking `@main` does not work: a builder caches
  layers by the build definition, so a floating ref silently serves whatever
  Hermes was current on the first build. `HERMES_REF` lives in
  `src/flotta/box/image.py` and is the single bump point — it moved there when
  the shard tier was cut, and three justfile recipes kept importing the old
  path while 419 tests passed, which is why `test_recipes.py` exists.
- **Port 3000 is reserved** for another local service; the dashboard is 3001,
  baked into `dashboard/package.json` rather than passed as a flag.
- **The recipes that cost money are the Fly ones**, and they are never run in
  CI: `fly-up` / `fly-cycle` / `fly-proof` / `fly-down`, `door-deploy`,
  `door-secrets`, `fly-auth`, `fly-secrets`, `box-identity`. A cold image build
  is the largest single cost in the repo.
- **Run `just check` in the main checkout, not only in a worktree.** It loads
  `.env`, and code under test may re-read that file at run time — the CLI does,
  in its root callback. A suite that is green in a fresh worktree and red for
  anyone who has deployed has now happened twice: fifteen control-plane tests
  returning 401, and later the `token box` tests.
- **The front door checks whose token it is, between resolve and wake (M11).**
  It used to check only the scope — `authorize` returned a `Token` both call
  sites discarded, so any `box:chat` token reached every box. Now the door asks
  the control plane `GET /api/boxes/{name}/address` (never wakes), runs
  `auth.admits` (a `box:` subject reaches only its box; the token's `org` must
  be the box's, **an absent `org` meaning the default org, never "any org"**;
  a `client` claim confines to that client), and only then wakes. A refusal is
  the same 404 as a box that does not exist — no existence oracle. A box's own
  token still carries `git:credential` and `box:peer`, not `box:chat`: those
  ask the *control plane* to act, where hop limits and events live. **Deploy
  the door and control plane before minting any token with an `org` claim** —
  an older door ignores claims it does not know.
- **The fleet API is scoped by tenant, and a test reads the source to keep it
  so (M11.6a).** Every route that names a box finds it through `_scoped_box`
  (or the list through `_scoped_boxes`), which applies `auth.admits_tenant`:
  a token reaches its own org's boxes, or its own client's, and **another
  org's box is the same 404 as no box**. An absent `org` is the default org
  here too, so the operator's token does not see tenants' agents. The five
  fleet-wide routes (settings, Hermes versions, builds, the Hermes roll) are
  `OPERATOR_ROUTES` and open with `_require_operator` — the default org's,
  with no client claim and not a box — answering 403 to anyone else. No
  signing key means no tokens and the caller is the operator over the whole
  store, as the CLI is. `control/test_route_scope.py` fails a route that
  discards its token, reaches a fleet-wide read outside a `SCOPE_FUNCTIONS`
  helper, or is an operator route that does anything before refusing;
  `UNSCOPED_ROUTES` is empty since M11.6b and may stay that way. **Colleagues
  keep to one client**: `peers_for_box` and `blocked_peers_for_box` answer
  only for the box's own org and client; every route finds the box through
  `_scoped_box` and a colleague through `_colleague`, which looks only in
  that client, so another client's agent is the 404 of no agent. A tenant
  box's own token carries its org and client (M11.5), which is why
  `/peer/roster` and `/peer/ask` admit it. **The relay token carries the
  peer's tenancy**, read from the peer's address exactly as the door reads
  it: without the claims the door would refuse every message between two
  tenant agents. **The door's token is `fleet:route`**, the one scope that resolves
  and wakes any org's box (it then checks the caller itself), honoured only
  on an operator token and only by `address` and `wake`. An old door token
  (`fleet:read box:chat`) still reaches the default org; re-run
  `just door-secrets` before tenant agents need the door.
- **Orgs, clients and people's tokens come through the fleet API (M11.7).**
  `POST /api/orgs` is the operator's alone (an `OPERATOR_ROUTES` entry);
  `POST /api/orgs/{org}/clients` and `POST /api/orgs/{org}/tokens` need
  `org:admin` on that org — the operator, or the org's own owner — and
  another org is the 404 of no org. **People get tokens by role** (`ROLES`
  in `auth.py`: `owner` = `member` + `org:admin`, `member` = read, write,
  chat, destroy, `client_viewer` = `fleet:read` and `portal:read` in one
  client, `client_user` = `fleet:read` and `box:chat` in one client), mapped at
  mint time so a token is still a flat scope list. No role holds a machine's
  scope (`git:credential`, `box:peer`, `fleet:route`), and `mint` refuses
  `org:admin` on a client-confined token. `flotta token mint --role` goes
  through the control plane when `$FLOTTA_CONTROL_URL` is set — that is how an
  owner without the signing key mints for its people — while `--scope` always
  mints locally, which `just door-secrets` relies on. The default org's
  tokens still carry no `org` claim.
- **A client viewer reads the work done for its client (M16.1, D29).**
  `portal:read` lets it read its own client's runs (`_run_reader(portal=True)`),
  never a conversation (`VIEWER_HIDDEN_KINDS`) and never the agency's words
  (`RUN_FIELDS_WITHHELD`: prompt, input, the note on a settled failure); its
  usage and limits only while an owner shows that client its spend
  (`PUT /api/orgs/{org}/clients/{client}/spend-shown`, off by default, because
  Flotta's numbers are the agency's cost); and a run's approvals where the agent
  lets its client answer. Triggers and alerts stay the agency's.
- **A trigger has a name, and it is the one thing of a trigger a client's
  people read (FLOTTA-286).** `triggers.name` (migration 57) is optional, one
  line of at most 80 characters (`store._trigger_name` refuses a line break
  rather than folding it), set with `name` on `POST /api/boxes/{id}/triggers`
  and `PATCH /api/triggers/{id}` (`""` or null takes it away, leaving it out
  keeps it), `flotta trigger add --name`, and the Architect's `add_schedule`.
  Every run view carries `trigger_name` (`store.trigger_names`, one read for a
  list), null for a run no named schedule or webhook started; a client's trail
  (`client_audit.audit`) puts it on a named run's entries. No control or format
  character is kept in one, as in a client's name: a NUL is a 500 on Postgres. It is read from
  the trigger when the run is shown, not kept on the run: renaming a schedule
  renames what it already did, and removing it unnames it. The agency writes it
  for the client, which is why it may go where the prompt may not.
- **A client user reads those runs too, and nothing else of the portal's
  (FLOTTA-285, which changes D21).** `_client_user` is a token for one client
  with `box:chat`, no `fleet:write` and no `box` claim (so not an agent's own
  token, a run's or a chat ticket's). On the routes that pass
  `_run_reader(portal=True)` it reads as a viewer does: the same kinds hidden,
  the same fields withheld. Never a cost (`_cost_shown`: the spend switch is
  about what a client's viewers see), and no trail, usage, budgets or triggers,
  which ask `_portal_reader` or `_run_reader()` without `portal`.
- **An agency's branding is kept here and worn by the hosted product (M16.2).**
  `GET /api/orgs/{org}/branding` (anyone in the org, a client's people
  included: it is what they are shown) and `/branding/logo` (the bytes, with
  `nosniff` and `default-src 'none'`); `PUT` changes name, accent and logo,
  owner only. **A logo is an image by its first bytes** (`flotta.branding`:
  PNG, JPEG, WebP, at most 256 KB), never SVG, which is a document that can
  carry script. An org or client name is one line with no control characters
  (`_tenant_name`), because a name becomes a report email's sender.
- **A client's history is one read, by window (M16.3).** `FleetStore.client_window`
  reads what touched a client in `[since, until)` (its runs, approvals answered,
  requests, pull requests, its agents' own events), and `flotta.client_audit`
  turns it into the trail (`GET /api/clients/{client}/audit`, at most 92 days,
  the agency's and a client viewer's: without payloads, prompts or
  conversations) and the monthly report's numbers (`/report-data?period=YYYY-MM`,
  the agency's only; the hosted product decides what a client is shown).
- **A report is sent once, and the send is recorded before the email goes
  (M16.4).** `client_report_settings` (where it goes, at most five people, and
  whether it sends itself N days after its month, owner only),
  `client_reports` (one client's month: the agency's note, written against the
  `version` read, 409 if stale or sent) and `report_notices` (owners told once a
  month, owner only, and taken back when its email failed). `POST
  …/reports/{period}/sent {version}` is the lock: it goes to the settings'
  recipients, never a list the sender brings, only as the version read (409 if
  it changed), a second is 409, and only its sender takes a failed send back,
  within 15 minutes. An email address has no comma, semicolon, bracket or
  quote (`_EMAIL`): a To line is built of them. All of it is the
  agency's; a client's people read none of it here.
- **The hosted product's report schedule holds `report:send`, alone (M16.8).**
  Like `org:govern`: never beside another scope, never one org's, never the
  operator (`is_report_sender`, checked in `_is_operator`). It reaches
  `GET /api/report-runs?period=` (every agency with clients: owners' emails,
  each client's report and where it goes), `report-data?org=`, branding and
  logo, a report's `GET` and `/sent`, and the owners' `/notice`, and no other
  route. `just report-token` mints it for the web app's `FLOTTA_REPORT_TOKEN`.
- **The hosted product's embed host holds `embed:ticket`, alone (FLOTTA-288).**
  Like `report:send`: never beside another scope, never one org's, never the
  operator (`is_embed_host`, checked in `_is_operator`). Unlike it, the control
  plane's `require` refuses it on **every** route, `/api/me` included
  (`control/test_embeds_api.py` sweeps them): it is for the embed service's
  public routes (`flotta.embed.public`), which refuse every other token.
  `just embed-token` mints it for the web app's `FLOTTA_EMBED_TOKEN`.
- **`door/test_two_orgs.py` is M11's proof, and the place to extend it.** The
  real control plane and the real door in one process — the door's
  `ControlPlane` takes an `httpx.ASGITransport` as its `transport` — over a
  real store, with orgs, clients and tokens made through the API the way an
  agency gets them. Only the machines are faked (`wake_box`, and a stub
  `hermes serve`). Each M11 guard has its own tests; this one asks whether
  either agency can reach the other's agent by any address it can type, and
  a new way to address an agent belongs here as well as in its own tests.
- **The door also strips the caller's `Authorization` before proxying** and
  substitutes the fleet's basic auth, so the answering box learns nothing about
  who is calling it. "Who is asking" has to travel in the message body —
  `relay.envelope` is the only reason a delegated question names its sender.
- **The pivot doc is wrong about M7's transport, and the decision log is
  right.** §M7 says "Hermes's messaging gateway is the transport"; `hermes
  gateway` is the chat-platform dispatcher (Telegram, Discord, Slack) and our
  boxes run `hermes serve`. Its `a2a` and `api_server` adapters *are* real
  agent-to-agent transports — which is where the doc's intuition came from —
  but both serve their inbound half from the gateway process, so using them
  would mean a second Hermes process and a second config surface per box, and
  delegation traffic Flotta cannot see, bill or show in the app. FLOTTA-54
  relays through the control plane instead.
- **Hermes never read `FLOTTA_MODEL`.** `hermes serve` takes its model from a
  per-session override, then `HERMES_MODEL`, then `config.yaml`'s
  `model.default`, then a built-in silent default — `z-ai/glm-5.2`, which was
  also the fleet's configured model, so every agent ran "the configured model"
  by coincidence. Since FLOTTA-39 the boot step `flotta.box.inference` writes
  the `model:` block from the `FLOTTA_*` values every boot. Verified by reading
  v2026.9.14, not the local checkout (which was three weeks older).
- **`OPENAI_BASE_URL` is ignored on Hermes's auto path**, and either
  `OPENAI_API_KEY` or `OPENROUTER_API_KEY` resolves to OpenRouter — so the old
  "non-OpenRouter gets `OPENAI_*`" derivation would have sent a self-hosted
  proxy's key to openrouter.ai. For a non-OpenRouter host Hermes also refuses
  `OPENAI_API_KEY` outright (a leak guard matched on host). The working
  arrangement is `provider: custom` + `base_url` + `api_key` in `config.yaml`.
  `flotta.inference` is the one derivation; do not add a second.
- **The suite pins decisions; running things finds bugs.** Nearly every real
  defect in M5b and after was found by executing something, not by a test: the
  door bracketing hostnames as IPv6 (every proxied request would have failed),
  a control-plane image with no `flyctl`, `just box-identity` reading a local
  store a deployed fleet does not use, and a box committing under an address
  that belonged to a real stranger's GitHub account. Write the guard *and*
  verify it by reintroducing the bug.
- **A box's commits are authored as a person and committed by the box
  (FLOTTA-105, migration 9).** Vercel checks the commit *author* against the
  team before it deploys, with no setting to turn that off, and
  `<box>@flotta.dev` is nobody: every PR an agent opened on a Vercel-connected
  repository was refused. So `create_box` names an author in the box env
  (`FLOTTA_GIT_AUTHOR_NAME` / `_EMAIL`) and the entrypoint sets `author.*`
  from it while `user.*` stays the box. The person is whoever connected the
  GitHub account the repositories come from — kept on `github_installations`
  from the `/user` call that proved ownership — or, for the operator's agents,
  the owner of `$FLOTTA_GITHUB_TOKEN`, asked of GitHub once per token. The
  address is `<id>+<login>@users.noreply.github.com`, which GitHub issues and
  attributes unconditionally: the opposite of the guessed noreply address above,
  because it is GitHub's own answer for that person's token. Proven live on PR
  #118 of a client's repository: refused as the box, built with the author
  changed and the committer untouched. **Set at creation, and the nearest
  connection decides:** the client's own account if it connected one, else the
  org's, else the fleet token, one person for every repository the box works
  on. A connection from before migration 9 names nobody and is not passed over
  for somebody further out, so an upgraded fleet has to reconnect its
  accounts: `POST /api/orgs/{org}/github/{installation}/reconnect` (FLOTTA-110)
  goes straight to GitHub's authorize step, because for an account the App is
  already on GitHub answers the install screen with its settings page and
  drops the state. **A connect, a reconnect or a disconnect then refreshes
  every settled box of its scope** (`refresh_author`, FLOTTA task 108): the
  same rule run against the box as it is now, the two env keys rewritten only
  when the machine says otherwise, an awake box restarted and an asleep one
  left asleep. Nobody is written as an empty value, because `flyctl machine
  update --env` cannot remove a key and the entrypoint reads an empty address
  as none. `POST /api/boxes/{id}/author` and `flotta author refresh` do one
  box by hand, for a PAT that changed hands or a box from before FLOTTA-105.

- **The meter's ledger is appended to, and money in it is whole nanos (FLOTTA-87,
  migration 6).** `record_usage` works a call's cost out once, from the price in
  force at that moment, and stores the upstream's currency and amount, the rate,
  and the euros (D19); a source-reading test refuses any `UPDATE` or `DELETE` of
  `usage`. **A call with no price or no rate is still written**, because the money
  is spent: its euro cost is NULL and `spend()` reports it as `unpriced`, so its
  sum can be short and **a budget check must read `unpriced`**. No transaction
  there, on purpose: a guard is a Postgres table lock and this runs after every
  model call. The euro rate is fetched from the ECB by the gateway when it starts and
  daily (FLOTTA-111); `FLOTTA_EUR_PER_USD` overrides it and has no default. `flotta prices refresh` goes
  through `POST /api/prices/refresh` when `$FLOTTA_CONTROL_URL` is set; the
  gateway also refreshes them when it starts and daily.
- **The model gateway only has the routes Hermes calls (FLOTTA-88).** Hermes's
  source says `POST /chat/completions` and `GET /models` on `provider: custom`;
  anything else is a 404, so it cannot be an unmetered way to spend. Headers to the
  upstream are an **allowlist**, because a blocklist would have to know every header
  a provider ever took a key in. A person's token is refused even with `model:call`.
  **A stream cut part-way is priced from an estimate and says `estimated`**, because
  an unpriced row would stop a fail-closed budget whenever someone interrupts a turn.
  The row is written on a thread and never awaited: a client that disconnects cancels
  the request's task, and any `await` with it, which only a real socket shows
  (`just gateway-smoke`). **Moving a box onto it moves Hermes off OpenRouter's URL**,
  and Hermes gates some behaviour on that URL (FLOTTA-90 has the list).

- **A budget check that fails open is the bug M13.3 exists not to have (FLOTTA-89).**
  The gateway turns any exception from `flotta.budgets.check_budgets`, and any store
  it cannot read, into a 402; nothing forwards on an error. **It is not cached,** so
  one agent in a loop overruns by one call, and overall by at most one call per call
  in flight when the limit is crossed. An unpriced row in the period stops that
  budget until the period rolls over, since its sum is short by an unknown amount.
  **So does a finished call whose row has not reached the store:** a store that can be
  read and not written would otherwise show a sum that never moves. The gateway keeps
  such rows and retries them with their original moment; every budget they count
  against refuses until they land. That is in one process's memory, so a restart
  loses them (logged) and a second gateway instance would not see them.
  The limit is whole nanos and periods are UTC. Until M13.5 every action refuses.

- **`FLOTTA_GATEWAY_URL` is the switch that moves agents onto the gateway (FLOTTA-90).**
  Unset, nothing changes. Set, a new box gets `FLOTTA_MODEL_BASE_URL` = the gateway and
  `FLOTTA_API_KEY` = a token carrying only `model:call`, and no provider key. The names
  are the old ones on purpose, so an old image works; only the `providers:` entry needs
  a new one. **That token lasts five years** because nothing renews it and an expired one
  stops an agent thinking; the gateway refuses a destroyed agent, so a long life does not
  reach far. **`inference.gateway_provider` copies a rule from Hermes** (prompt caching for
  Claude and Kimi, reasoning for Claude, both gated on OpenRouter's URL), so re-check it at
  a Hermes bump. Existing agents move one at a time: `join_gateway` writes before it
  removes, because the other order strands an agent with no key.
- **MCP servers go through the gateway, and no upstream credential is on a box
  (FLOTTA-125).** `flotta.mcp` (catalogue, grants, the `flotta-<server>` entries written
  to `config.yaml` through the FLOTTA-124 writer), `flotta.gateway.mcp` (`/mcp/<server>`:
  the grant every request, `tools/list` filtered, an ungranted `tools/call` refused before
  it goes out, the credential swapped in, a row in `mcp_calls`; a `tools/call` to a
  catalogue server the agent isn't granted, which is what the next call after a revoke
  is, is a `refused` row too, while the handshake, `tools/list` and an unknown name leave
  none), `flotta.mcp_oauth` (Flotta
  as the OAuth client: discovery, registration, PKCE, refresh under a per-connection lock)
  and `flotta.sealed` (AES-GCM under `$FLOTTA_SECRETS_KEY`, else a key HKDF-derived from
  the signing key, bound to its row, failing closed; FLOTTA-102 is meant to reuse it).
  **The catalogue is the fleet setting `FLOTTA_MCP_SERVERS`**, edited in the console like
  `FLOTTA_MODELS` (stored wins, environment the fallback) and read on every request by the
  control plane and the gateway (`mcp.catalogue_of`); an operator's OAuth client secret
  is not in it but sealed in `mcp_server_secrets` (migration 24). **A connection is
  used only for the URL it was made for, and only if it opens under this key**
  (`mcp.connection_usable`, the gateway's rule and every read's). A grant write, or a
  catalogue change, asks a running agent's Hermes to `reload.mcp` over exec
  (`box/mcp_reload.py`), best effort. **A catalogue change never writes grants**: each
  agent's config is made from its grants read under `_rules_lock` (`rewrite_mcp_config`),
  so a revoke meanwhile stands. **Nothing MCP wakes a sleeping agent**: `exec` starts a
  stopped Fly machine, so its config is marked pending (`box_mcp_config_pending`) and
  `wake_box` writes it. When that wake started the machine, the reload goes with
  `--wait` and waits (up to 120 s) for Hermes to listen: sent at once, it found Hermes
  still booting and recorded `mcp_reload_failed` for nothing (#193, seen live on `eng-r`).
  Only a refused connection is waited out. Connections from before migration 24 are bound to the
  catalogue's address when that migration is applied; an unbound one is refused.
  The box's token is its own `mcp:call`, written
  literally into the entry: the agent reading it learns nothing it can't already use.
  **A sign-in's code is traded only in the claim, by whoever started it**: the callback
  keeps nothing and hands the code to the browser that signed in, so a starter who sends
  the link to a stranger holds a state and no code. **Only tools pass the gateway**
  (`gateway.mcp.PASSED`), refused before the credential is read. **OAuth URLs from a
  server's metadata are held to the webhook rule** (public https, resolved address
  pinned); only origins the operator wrote may be loopback. **Refresh on 401 only**: a
  403 is the upstream's refusal and never breaks the connection. **Grants are recorded before the machine is
  written**, the opposite of the rules, because the record is what the gateway enforces.
  **An upstream 401 is never passed to the agent**: its `WWW-Authenticate` would start
  Hermes's own OAuth on the box.
  **A client's own connection wins over the agency's** (slice 3, migration 21: the
  connection's key is `(org, client, server)`, `''` for the agency's), read off the box's
  row, so no agent reaches another client's account. **A broken client connection is
  not passed over for the agency's**: the client's work would quietly move to an account
  nobody chose for it. A client's credential is sealed to that client as well
  (`mcp.connection_context`), and each call's row says which served it (`account`).
- **A custom agent is not Hermes, and every Hermes-only path must say so (M17,
  `docs/CONTRACT.md`).** `boxes.runtime = 'custom'` runs the agency's own image,
  which serves the box contract on 9119. `provision.hermes_only(store, box_id, what)` is the
  first statement of every Hermes-only verb (`refuse_custom(box, what)` where a
  route already holds the box) (instructions, rules, MCP, the gateway
  switch, the model, the screen), and the routes refuse before answering 202. A new
  Hermes-only feature that forgets it re-images or misconfigures a customer's code.
  The door translates in one place, `door/contract.py`, so the relay, the run loop
  and the recorder see Hermes frames either way. **A test that opens the socket
  directly is not a test of the run loop**: #260's did, and missed that
  `runner.door_socket` logs in over HTTP first, which the door refused for every
  custom agent (#261). Drive `door_socket` itself.

## Source of truth

The living planning docs live in the **parent** repo (`../docs/`):

- **`FLOTTA_PIVOT.md`** — **the authority.** The architecture, the two tiers, milestones M0–M10, the infra milestones in §8.6. **Read both §0 revision notes first** (2026-08-26: shard tier cut, app as M8, shared memory as M9; 2026-09-01: M5b shipped, boxes do engineering work, FLOTTA-21/22 named).
- **`../CLAUDE.md`** (the parent) — current state, what is next, and the global working guidelines this file does not duplicate.
- **`development-plan.md`** — v0.1's execution plan. Historical, **and its milestone numbers are not the pivot's**. Still the home of the decision log (D1–D14); still worth a changelog line.
- **`fleet-runtime-product.md`** — the product doc. Its scope section describes v0.1 and is superseded.
- **`SEAM_NOTES.md`** — seam findings with file:line refs into the Hermes clone. The storage-layout and headless-boot notes still hold; the `mcp_serve` material is superseded twice over (by D7/D9, then by the move to `hermes serve`). **Caveat:** `vendor/` is a snapshot at the *pinned* ref and your installed Hermes is usually newer, so it is not a reliable guide to the local agent's behaviour — that already caused one wrong turn. For the agent you are running, read `~/.hermes/hermes-agent/`; `just hermes-check` shows the drift.

In **this** repo:

- **`docs/DEPLOY.md`** — the deployment runbook: Postgres, control plane, box image, front door, DNS, and §7 giving an agent a GitHub identity.
- **`vendor/hermes/`** (gitignored) — read-only reference clone at the pinned ref. **Never modify it**, and see the caveat above.

## Architecture

One durable store is the single source of truth for fleet state; everything else reads from or writes to it. The laptop is a client — `src/flotta/client.py` has a test asserting it never imports an agent or a model client, because if it does, the laptop has started thinking again and the pivot has reversed.

- **`src/flotta/store.py`** — fleet state, thin SQL and no ORM (D8). **Four tables plus events:**
  - `boxes` (id, **name** — unique, it is the address — status `provisioning|running|stopped|paused|torn_down`, endpoint, created_at, destroyed_at). No `failed`: machines get destroyed, they do not fail, so a dead provision goes straight to `torn_down` with the reason in its event.
  - `workspaces` (id, box_id, status, endpoint, repo, …) — schema only until the workspace tier (M6) is built.
  - `tasks` (id, box_id, **nullable** workspace_id, prompt, status `pending|running|done|failed`, started_at, finished_at, result_json, cost_estimate). `done`/`failed` live here, on the work, not the machine. No `torn_down`: interrupted work did not happen, and `failed` says so.
  - `box_repos` (box_id, repo) — which repositories a box may use, normalised to lowercase `owner/name` by `normalise_repo` so a slug, an https URL and an ssh URL are one grant rather than three.
  - `events` (id, **entity_kind + entity_id**, ts, type, payload_json) — polymorphic, so one query serves every tier. SQLite cannot foreign-key a polymorphic column, so `add_event` checks existence itself.
  - **Three status vocabularies, one shared validator** (`_check_transition(kind, …)`). A single status set would permit `stopped → done` on a task.
  - `cost_estimate` is on **tasks**, not boxes: `billable_seconds` measures start-to-verdict, which is meaningless across a machine that spans months.
- **`src/flotta/db.py`** — the engine seam: SQLite or Postgres behind one `Connection` protocol, chosen by the value given (`postgres://…` selects Postgres, anything else is a file path). The load-bearing difference is the transaction — see the sharp edge on guards above.
- **`src/flotta/backend.py`** + **`src/flotta/backends/`** — `create/start/suspend/stop/destroy/exec/state/endpoint`, routed on the endpoint scheme (`fly://app/machine`). `FlyBackend` is the only implementation; Hetzner + Firecracker is the intended second. **`create` never builds an image** — building is a fleet operation (build once, create many), so `BoxSpec.image` names an existing one and `just fly-up` owns producing it.
- **`src/flotta/provision.py`** — split by *where code runs* (D10). `create_box`, `spawn_box`, `watch_task`, `stop_box` / `start_box` (operator verbs, state-guarded), `wake_box` (the *addressing* path — Fly's DNS resolves only running machines), `teardown_box`, `reconcile`, and the idle sweep (`idle_boxes`, `sleep_idle_boxes`). Fleet state is written only by code that can reach the substrate, never by the box itself: a machine that dies mid-task writes nothing, so something that outlives it owns the verdict.
- **`src/flotta/control/`** — the control plane (M4.5), which runs on Render (`render.yaml`; Railway until its project was lost on 2026-10-13). `app.py` serves the fleet API (`/api/boxes`, its events, repo grants, `git-credential`, `wake`); `loop.py` runs `reconcile` on a timer. `/health` reports whether the loop is **sweeping**, not whether the process is up. Refuses a non-loopback bind while there is no auth.
- **An org's limits live in the store** (FLOTTA-183): `max_clients`, `max_seats`, `max_agents` on `orgs`, checked by `FleetStore._check_room` inside the write that creates one (`create_box` and `create_client` under their table's guard, `add_membership` under the users guard its callers hold). `require_room` is only the early answer a route gives before spending a `flyctl` probe. `LimitReachedError` is a 402 from one exception handler in `control/app.py`, so a new route that creates one cannot forget the status.
- **A suspended org runs nothing and creates nothing** (FLOTTA-184): how a final failed payment ends. `FleetStore.suspend_org`/`resume_org` (`active ↔ suspended` only, never the default org, under the orgs guard; a repeat is `changed: false` and emails nobody, because billing's webhooks are redelivered). `POST /api/orgs/{id}/suspend|resume` for the operator or `org:govern`. What holds it: `provision._refuse_held` (every path that starts a machine, `start_box` included), the wake route's 402 before it records activity (the door closes 4402; the web app reads `org_status` on `/api/me`), `runner._blocked` (`budget_blocked` with `error_class="suspended"`), `budgets.check_budgets` (the gateway's 402), and `provision.sleep_suspended_orgs` (after the suspend, and every loop sweep). Clients, people and invites are refused in the store; `OrgNotActiveError` is a 403 from one handler. Sign-in and reads still work. `control/test_suspended.py` sends every route at a suspended org's sleeping agent and fails if its machine starts. Events go on its agents' timelines (`org_suspended`/`org_resumed`): `events` has no org kind.
- **Billing never approves an org without a starting cap** (FLOTTA-185). `POST /api/orgs/{id}/approve` takes the operator or `org:govern`; for `org:govern` it always passes `starting_cap_eur_nano` (`settings.starting_cap_eur_nano`, from `FLOTTA_STARTING_CAP_EUR`, never zero) and `decide_org` writes the cap in the approval's transaction. The cap is its **own row** (`_starting_cap_id`, `budgets.starting_cap = 1`): the org-wide monthly budget, `pause`, under an id no scope and period addresses, so an owner's `PUT`/`DELETE` never reach it and `budgets_covering` applies it beside the org's own. `DELETE /api/orgs/{id}/starting-cap` (operator or billing) lifts it, idempotently, with `starting_cap_set`/`starting_cap_lifted` in `budget_events`. `control/test_starting_cap.py` sends every route with `org:govern` at a pending org and fails if it comes out active without its cap.
- **An org's spend ceiling** (FLOTTA-241) bounds what it may owe in model spend on the fleet's keys between invoices. Three columns on `orgs` (migration 40): `spend_ceiling_eur_nano` (NULL is none), `spend_ceiling_set_at` (NULL is never decided) and `billing_period_from`. `store.ceiling_budget(org)` makes it an org-wide `pause` budget with id `ceiling:<org>`, period `billing` and `soft_pct` 0.8, **never stored in `budgets`**; `budgets.covering` adds it beside `budgets_covering`, and `enforce_budgets` adds `orgs_with_ceiling()`, so the gateway, the sweep, the 80% event and the unpause guard all treat it as a budget. It sums `key_scope = 'fleet'` only, over `budgets.billing_window` (from `billing_period_from` a month at a time, else the calendar month). Routes: `GET/PUT /api/orgs/{id}/spend-ceiling` (read by the org's agency people, set by the operator or `org:govern`), `POST …/spend-ceiling/default` (billing, from `FLOTTA_SPEND_CEILING_EUR`, only while undecided) and `PUT …/billing-period`. CLI `flotta org ceiling <org> [--eur N | --none]`. `test_spend_ceiling.py` and `control/test_spend_ceiling_api.py`.
- **Closing an org, and deleting it later** (FLOTTA-224). `closed` is an org status, with `closed_at`/`closed_by` (migration 41; `closed_by` is `operator` or `owner`, never a person). `FleetStore.close_org` (never the default org, under the `orgs` and `users` guards, so a sign-in can't slip in) ends the org's sessions, deletes its links and disables its triggers in one transaction; `provision.close_org_agents` then tears down every agent (after the route answers, and again each sweep for any the substrate refused). A closed org is `Org.held`, as a suspended one is, so everything that refuses a suspended org refuses it, and `create_session` and the sign-in paths refuse it outright. `POST /api/orgs/{id}/close` with `{"confirm": "<id>"}` is the operator's or the org's owner's (`org:admin` **and** `fleet:write` in that org, so not the operator viewing as owner), never `org:govern`; `POST …/reopen` is the operator's and brings it back `suspended` by the operator, agents gone. `provision.purge_closed_orgs` runs last in every loop sweep: expired sessions and links go, and a closed org past `FLOTTA_CLOSED_RETENTION_DAYS` (a fleet setting, 30) with every box torn down has **every row deleted** by `FleetStore.purge_org`, people with no other org included; it logs counts, never names. **Every table must be in `store.PURGED_BY`**: `control/test_close_org.py::test_every_table_is_known_to_the_purge` fails for a new table until you decide how a closed org's rows in it are deleted, and add that to `purge_org`. `/api/orgs` shows `purge_after`. CLI `flotta org close <org> --confirm <org>` and `flotta org reopen <org>`.
- **How an agent opens a conversation** (FLOTTA-279): a welcome in its voice and up to three one-line starters, in `box_greetings` (migration 48), beside `box_meta` and not in it because that row is replaced whole by a rename. `PUT /api/boxes/{id}/greeting` is a full replace (`fleet:write`); nothing kept is no row. Every read of a box carries `welcome` and `starters`, for every reader, a client's people included: a front end draws them, and **the agent is never sent them**, so it is the same for Hermes and a custom image. A template's changes may carry both (`agent_templates.FIELDS`), held to the same limits (`store.validate_greeting`), and never in the public view.
- **What a person might say next is proposed by the control plane, not the agent** (FLOTTA-282, `flotta.next_steps`). `POST /api/boxes/{id}/next-steps` with `{"said": "<the message just answered>"}` answers `{"steps": [...]}`, up to three lines of at most 140 characters. It reads the `chat` runs the door recorded **with the caller's own ticket** (`FleetStore.chat_turns_by`, on `input.by`), so nobody is proposed anything from someone else's conversation, and `said` only picks the turn: the door records off the conversation, so the route waits `WAIT_S` for it and never answers from the turn before. **The model call is the agent's**: through the gateway with a one-minute `model:call` token naming it (`provision.gateway_token`), on its own model, so it is on its usage and under its budgets; a 402 is no suggestions. Every runtime gets them, a custom image included, because nothing is asked of the agent. **None is an answer, not an error**: `steps` is empty and `why` is one word (`off`, `paused`, `no_gateway`, `no_turn`, `no_answer`, `budget`, `refused`, `unreachable`, `nothing`). An agency turns them off per agent with `PUT /api/boxes/{id}/next-steps` (`box_next_steps_off`, migration 49, where a row means off; `suggests_next_steps` on every read of a box), which stops the call. What was proposed for a turn is kept in memory by its run, so asking again costs nothing. The stand-in upstream answers a call whose system message opens with `next_steps.MARK`, so a local fleet shows them for $0.
- **What people ask: an agency's clients' asks, grouped into topics once a day** (FLOTTA-283, `flotta.topics`). An **ask** is a `chat` run a client's person said (`input.client`); a turn the agency's own person said is none. `FleetStore.collect_asks` gives each a row in `topic_asks` (who, which agent, when, **no words**: those stay in `tasks.prompt`), reading on from where it stopped (`org_topic_runs.read_through`). `topics.run_for_org` then shows a model the asks under no topic, beside the topics there are, and files its answer (`file_asks`): a new topic needs two asks, and an ask that fits nothing is shown again with the next new ones, `MAX_TRIES` times. **The fleet pays, on its own allowance**: the control plane calls the provider with the Architect's key and model, writes the call to `architect_usage` with `purpose = 'topics'` (migration 50), and `topics.admit` refuses past `FLOTTA_TOPICS_MONTHLY_EUR` (`capped`), where the asks are still counted and wait for next month. It is on no agency's usage, budget or invoice. `GET /api/orgs/{org}/topics?days=7|30|90&client=&box=` is the agency's own people's (`_agency_of`: a client's person and another org get 404), every figure a count over `topic_asks`, with the period before beside each topic for a trend; `…/topics/{id}/asks` lists the newest asks under one, in the person's words without the note a front end put above them (`own_words`). **An owner turns it off** (`PUT …/topics {"on": false}`, `org_topics_off`, a row means off), which stops the calls and deletes the topics, the asks' rows and where the reading stood. It runs as its own task beside the reconcile loop (`run_topics_loop`), so a slow model never holds up a sweep; `$FLOTTA_TOPICS_INTERVAL_S` shortens the day for a local fleet, where the stand-in upstream groups asks by their first two words (`topics.MARK`). The Architect reads it as `list_asked_topics`.
- **A tool is a prepared task an agency gives an agent, kept here and sent by nobody** (FLOTTA-284, `flotta.agent_tools`). A name, a few words, an icon (a front end's own word for a picture, never a URL), what the agent is told, and up to eight fields a person fills in first (`text`, `long_text`, `choice`, `date`, `number`), where `{Label}` in the wording stands for a field's answer. `box_tools` (migration 51), at most twelve an agent. `POST`/`PUT`/`DELETE /api/boxes/{id}/tools[/{tool}]` are the agency's own people's (`fleet:write`), and a tool is reached only through its own agent. `GET /api/boxes/{id}/tools` and `GET /api/tools` (every tool of the agents a caller may see, for a front end's home) answer whoever may talk to the agent; **a client's viewer is answered none**, because a tool is a way to ask. `topic_id` (the topic it was made from, `flotta.topics`) is shown only to someone who can change the agent. **Using a tool is an ordinary message**: the front end builds it from the wording and the answers and the person presses send, so it works on every runtime and nothing here can make an agent do what its conversation could not. Not the tools an agent *calls*, which are MCP connections.
- **An agent on a client's website is an embed, served by its own process** (FLOTTA-288, `flotta.embed`, `docs/EMBED.md`). `box_embeds`, `embed_keys`, `embed_origins`, `embed_conversations`, `embed_messages` and `embed_rate` (migration 52), every row keyed by `box_id`. The agency's routes are the control plane's (`/api/boxes/{id}/embed[...]`, agency only: a client-scoped token is a 403); the visitor's are the **embed service's** (`flotta.embed.app`, `just embed`, port 8190), which mounts `flotta.embed.public` and nothing else, and the control plane mounts none of them. A session is `auth.mint_embed_session`: 15 minutes, bound to box, conversation, visitor and site, never a token. `embeds` joins `LIMIT_KINDS`, but **`None` is "not set" for it, and serves nothing** outside the default org (`_check_room`, `FleetStore.embed_serving`); over the limit, the oldest by `enabled_at` keep serving and the rest answer `plan_limit`. Caps are `orgs.embed_caps` (`PUT /api/orgs/{id}/embed-caps`, operator or `org:govern`), read through `embed.config.effective_caps`. Session rate limits are counted in the store (`embed_rate_hit`, a fixed window under its guard) so instances share them; turn caps are counted from `embed_messages` (`embed.admission.embed_admission`). A visitor's address is hashed with the signing key on arrival (`embed.config.address_hash`) and never stored or logged; the embed service runs with no access log. A teardown deletes the agent's embed rows (`_forget_embed`); `purge_closed_orgs` sweeps conversations past `FLOTTA_EMBED_RETENTION_DAYS` (90). `caller_address` moved to `flotta/caller.py` so the embed service never imports the control plane.
- **An agent's knowledge base is three tables and a loop** (FLOTTA-290, `flotta.knowledge`, `docs/KNOWLEDGE.md`). `kb_sources` (a site or a file, with `status` and the `job` the loop owes it), `kb_docs` (each page or PDF page, its text kept) and `kb_chunks` (passages, `embedded` and their vector), migration 53, every row keyed by `box_id`. **Full text differs by engine:** SQLite has an FTS5 table `kb_fts` linked by `kb_chunks.fts_rowid` (never the implicit rowid, which VACUUM may change), so every chunk delete goes through `_delete_kb_chunks` and `purge_org` deletes `kb_fts` rows first; Postgres has a generated `tsv` column. **Vectors differ too:** with pgvector (offered and creatable) the migration adds `embedding_vec vector(512)` and `kb_vectors_in_sql()` says so; otherwise they are packed float32 in `embedding` and compared in Python. Search is exact per agent either way, with **no HNSW index**, because an approximate index filters by agent after finding the nearest and comes back short. The readers (pypdf, python-docx, python-multipart) are the `knowledge` extra, imported lazily; without it the routes answer 501. Crawling reuses the webhook rules (`alerts.check_addresses`, `pinned_request`, redirects re-checked by hand); `FLOTTA_ALLOW_LOCAL_CRAWL` (set by `just local`) turns them off and nothing else may. Embeddings are paid on the fleet's key as `architect_usage` rows with `purpose='knowledge'`, within `FLOTTA_KNOWLEDGE_MONTHLY_EUR`; a refusal pauses a source (`queued`, `job='embed'`, an hour) and search falls back to words. CI's Postgres is `pgvector/pgvector:pg16`; `just test-postgres postgres:16-alpine` runs the suite without pgvector.
- **A visitor's turn runs on the embed service, never on the agent's machine** (FLOTTA-289, `flotta.embed.runtime`, `flotta.embed.turns`, `docs/EMBED.md`). `POST /api/embed/turn` streams SSE; the runtime runs in its own task (`_WORKERS`) so a hang-up cancels it and still records the partial answer `interrupted`. **The queue is `embed_turns` in the store** (migration 54), so instances share it: a partial unique index holds one in-flight turn per conversation, and `try_start_embed_turn` counts running plus queued-ahead under a per-embed lock (`pg_advisory_xact_lock` on Postgres, `BEGIN IMMEDIATE` on SQLite) because "count, then start" is the cap. The reaper takes the table guard instead, so the claim's and finish's UPDATEs re-check `status`. Model calls go through the gateway with a one-minute `model:call` token carrying a `turn` claim; the gateway honours `X-Flotta-Embed-Turn` only when it equals that claim, and `record_usage` then sets `run_id` None. Usage is written asynchronously, so the conversation view sums the ledger live (`embed_turn_usage`) and `settle_embed_turns` copies totals onto the turn 30 s after. Config is cached 30 s (`embed.cache.ConfigCache`, store calls in `to_thread`), which is also how fast a kill switch or key rotation (`EmbedSession.embed_key`) reaches a running conversation. Skills are the store's copy (`embed_skills`), imported through `flotta.box.skill_list` run on the box (`provision.read_agent_skills`) and kept only when instruction-only (`embed.skills.classify`); a turn offers `search_knowledge` and the embed's enabled actions (FLOTTA-296, below), and nothing that writes to the agent. One image, two services: `FLOTTA_EMBED_SERVICE=1` makes `flotta serve` run `flotta embed`; `just local` starts it on 8190, `just embed-load` is the 50-visitor check.
- **An embed's actions run from the visitor's turn, never from a route** (FLOTTA-296, `flotta.embed.actions`, `docs/EMBED_ACTIONS.md`). Each enabled action is a tool (`runtime.tools_for`), re-read from the store before it runs, its arguments checked against a deliberately small JSON Schema subset (`checked_schema`, no `$ref`, nothing nested). A webhook is signed with alerts' `Flotta-Signature`, its secret sealed per action (`secret_context`) and shown once, and every attempt goes through `alerts.check_addresses` + `pinned_request` with no redirects. **A connector action goes through the gateway's `/mcp/<server>` as the agent** with a one-minute token (`provision.mcp_call_token`), so the grant, the credential, its refresh and `mcp_calls` are the gateway's as for the agent's own calls; only write tools, granted without ask-first, on a usable connection (`connector_problem`), and `tools/call` is never retried. `begin_embed_action_run` dedupes on the idempotency key (action, conversation, fields; a partial unique index over runs that went or are going out) and counts the per-conversation and per-day caps under `_embed_queue`, the turn queue's lock, leaving refusals at a cap out of the count (`_WENT_OUT`). A run its turn could not finish (cancelled, timed out) is ended `failed` under `asyncio.shield`, and the embed reaper ends any still `running` past a turn's longest (`reap_embed_action_runs`), since a stuck `running` row would block the same handoff for good. The model hears only done or not done (`actions.told`), and the guardrail swaps its "you cannot take actions" rule for "say done only when the tool said so" (`GUARDRAIL_WITH_ACTIONS`).
- **`src/flotta/auth.py`** — scoped, expiring signed-JSON tokens (M5a). Scopes are listed in `SCOPES` and pinned by `test_auth.py::test_the_known_scopes_are_exactly_these`, which says why each exists. `org:govern` (FLOTTA-183) is the hosted product's billing: an org's limits, its suspension (FLOTTA-184) and its approval with a starting cap (FLOTTA-185), nothing else, held alone, and `_is_operator` is False for it although it looks like the operator's token (`control/test_govern.py` sweeps every route with one). Revocation is a **key rotation**, so mint short ones. Subjects beginning `box:` are confined to their own box — that check is what makes it safe to put a token on a machine whose agent has root.
- **`src/flotta/door/contract.py`** — the box contract behind a Hermes-shaped socket (M17): `ContractSocket` stands in for `websockets.connect` for a custom agent, answering `session.*` and `prompt.submit` and turning `/run`'s NDJSON into Hermes events. **`adapters/`** (MIT, their own projects and lockfiles, `just check-adapters`) serve the contract: `flotta-python` and `flotta-langgraph`. **`examples/langgraph-support`** is published to GHCR on merge.
- **`src/flotta/door/conversation.py`** — what a chat ticket may say once the socket is open (FLOTTA-123, FLOTTA-126). A ticket opens a conversation unless it says `"access": "full"`, which the control plane adds only for a caller holding `fleet:write`: named methods with named parameters, and live ids this socket was given. The control plane lists a box's client conversations; anything not listed is the agency's. **The method list is what flotta-cloud's conversation page sends, so a new method on that page needs adding here**, or it is refused. It doesn't stop an agent telling a client what it knows: its memory and session search span every conversation. Not Hermes's `source`, which also sets the agent's platform and so its tools.
- **`src/flotta/door/`** — the front door (M5b). It **cannot** be a reverse proxy: a request normally arrives while the box is asleep, so it must resolve → wake → wait-for-ready → proxy, including the WS upgrade. A separate Fly app, because reaching a box needs 6PN and pinning the control plane to Fly would tie the self-host recipe to one provider.
- **`src/flotta/github_app.py`** — an agency's own GitHub, as a GitHub App (FLOTTA-22): a 1-hour token per repository, so GitHub enforces what a box reaches. An installation id proves nothing, so `claim` needs GitHub to confirm the person owns the account, and a state naming who started it. `store.github_installation_for` picks by the repository's owner, among the client's and the org's; connecting an account again replaces that org's older row for it, since GitHub keeps one installation per account. `$FLOTTA_GITHUB_TOKEN` stays the operator's own, for the default org only, and **a grant records which it may spend** (`box_repos.source`), so disconnecting an account ends the grants made on it rather than moving them to that token.
- **`src/flotta/box/`** — code that runs *on* a box: `git_credential.py` (the credential helper git invokes), `doctor.py` (`just fly-doctor`), `image.py` (the `HERMES_REF` pin), `run.py`.
- **`src/flotta/cli.py`** — Typer CLI wired as a console entry point, so `uv tool install .` puts a bare `flotta` on PATH. `ps`, `create`, `chat`, `logs`, `watch`, `stop`, `start`, `kill`, `serve`, `door`, `reconcile`, plus the `repo` and `token` groups. Every command takes `--json`; tables are hand-rolled so the tested surface is a pure `str`-in/`str`-out layer. **Store resolution:** `--store` → `$FLOTTA_STORE` → `./fleet.db`. **`ps`, `create`, `logs`, `repo` and `token box` go through the control-plane API when `$FLOTTA_CONTROL_URL` is set** (`--store` and `ps --tasks` stay local) — a store-first command cannot see a deployed fleet, and the alternative is putting the production database URL on a laptop. **A token the CLI mints acts in the agent's own org** (`_in_box_org`, FLOTTA-16): an address names its org, and an id that 404s for the operator is looked up at `/api/boxes/{ref}/address` and asked again; a supplied `$FLOTTA_CONTROL_TOKEN` is used as it is. A list has no agent to read an org from, so `ps` lists the default org's and names the other orgs, and `ps --org <org> [--client <client>]` mints in that org (FLOTTA-18). A trigger's or a key's id names no org either, so `trigger rm`, `trigger secret` and `key rm` take `--org`, and without it search the other orgs after the default org's 404 (`_in_any_org`, FLOTTA-17) with `GET /api/triggers/{id}` or `GET /api/keys/{id}`, so the act itself goes to one org only. `flotta chat` dials `$FLOTTA_DOOR_URL` when set (`client.door_url`), resolves `*.localhost` itself, and refuses the default domain beside a loopback control plane. Exit codes carry meaning: `1` a failure, `2` a refusal.
- **`src/flotta/client.py`** — the thin client half of the inversion. Speaks Hermes's JSON-RPC over `/api/ws`; see the sharp edges on the auth flow and on `message.complete`.
- **`fly/`** — the box image (`Dockerfile`, `box_entrypoint.sh`, `gh_shim.sh`, `fly.toml`) and `fly/door/`. The box binds `::`; the **door** binds `0.0.0.0`, because Fly's proxy reaches it over IPv4.
- **`dashboard/`** — Next.js over the **control-plane API**, never the store directly. Its route and component names still say "worker"; cosmetic, queued.
- **`skills/orchestrator/` — deleted (M3).** A cloud box's Hermes *is* the orchestrator; a skill teaching it to delegate to itself is dead weight.

**Data flow:** `flotta chat <box>` → the door at `<box>.flotta.dev` → asks the control plane to resolve and wake → proxies to `hermes serve` on the box → the agent thinks, with its memory on `/data` and its work in `/workspace` → events land in the store against the box → the reconcile loop sweeps stranded tasks and sleeps idle boxes.

**GitHub identity:** a box holds no GitHub credential. `git`'s `credential.helper=flotta` runs `git-credential-flotta`, which posts the repository to the control plane with the box's `git:credential` token and gets a credential back — per repository, per invocation, never written down. Grants live in `box_repos`, so revoking one takes effect on the next fetch with no restart. **Flotta enforces the grant; GitHub does not** — the source is one fleet token, so this is policy, not enforcement, until installation tokens scoped to `repository_ids` replace it (FLOTTA-22).

## Conventions

- **Python 3.11**, type hints everywhere, **ruff** for lint + format.
- Tests with **pytest** next to the code (`test_*.py`). Every `store`/`provision` change needs a test; validate status transitions and listing filters explicitly. **Keep the suite hermetic and $0** — every Fly touchpoint is injected, never called for real, so `just check` needs no network, no credentials and no `flyctl`. It is the gate and must be green before committing; `.github/workflows/ci.yml` runs it on every PR and every push to `main`, so a green suite is verified on the commit rather than asserted in the PR description. Keep the workflow free of secrets and of any recipe that touches real Fly.
- **One commit per completed task**, message prefixed with the task ID — e.g. `M3.2: spawn_box writes lifecycle events`.
- Dashboard: TypeScript, **no UI library beyond Tailwind**, keep it boring. Node version is pinned in `dashboard/.nvmrc` (24) so nvm/fnm and CI agree. **Regenerate `package-lock.json` on Linux**, not on the Mac: npm writes a lockfile for the platform it ran on, and a macOS-generated one omits `@emnapi/core`/`@emnapi/runtime` (optional peers reached through `@tailwindcss/oxide-wasm32-wasi`), which makes `npm ci` fail on CI with "Missing ... from lock file". `docker run --rm -v "$PWD:/w" -w /w node:24-bookworm npm install --package-lock-only` produces one that installs on both.
- Secrets only via Fly secrets, Render environment variables and `.env` (gitignored) — never hardcode. **Check `.dockerignore` before adding a build context**: `.env` once shipped to Fly's builder because none existed.
- Use **plan mode first** for anything non-trivial; keep session scopes small (≈ one milestone task cluster).

## Commands

Common commands live in the **`justfile`** (`just` alone lists them). Python tooling runs through **uv** (`pyproject.toml` + `uv.lock`). **Convention: whenever a milestone lands a runnable command, add a recipe in the same PR.**

```bash
just check                  # lint + tests — run before committing
just check-dashboard        # tsc + eslint (the Python `check` does not cover the dashboard)
just ci                     # check + check-dashboard — what GitHub Actions checks
just test-one <keyword>     # a single test (uv run pytest -k <keyword>)
just test-postgres          # the store suite against a real Postgres (throwaway container)
just fmt                    # ruff format + --fix
just serve                  # the control plane — fleet API + reconcile loop, 127.0.0.1:8080
just door                   # the front door, 127.0.0.1:8081
just dashboard              # the fleet view on http://localhost:3001 (needs `just serve`)
just deploy-config          # every secret a first deployment needs — see docs/DEPLOY.md
just hermes-check           # Hermes version drift: pinned vs. latest vs. your local install
just fly-build              # COSTS MONEY: build + release the fleet image, leaving nothing running
just fly-doctor             # what is true about a live box (starts it first)
just org-create <id> <name> # M11.7: an agency (operator); `just client-create <org> <id> <name>` for its customers
just token-role <who> <role> <org> [client]  # a person's token: owner | member | client_viewer | client_user
```

**Run `just check` in the main checkout, not only in a worktree** — it loads `.env`, and code under test may re-read that file at run time.

**Recipes that touch real infrastructure cost money** and are never run in CI: `fly-build`, `fly-up`, `fly-cycle`, `fly-proof`, `fly-down`, `fly-auth`, `fly-secrets`, `box-identity`, `door-deploy`, `door-secrets`.

The dashboard reads the control-plane API, not the store — `just dashboard` alone answers 503 on every page. Run both. It is on **port 3001**, never 3000 (reserved; see parent `CLAUDE.md`), baked into `dashboard/package.json` rather than passed as a flag, because a flag is too easy to forget.

**Against the deployed fleet: `just cli-setup` once, then `just fleet` and `just chat <agent>`** — each takes at most one argument. Otherwise **run the CLI directly, never through `just`** — there is deliberately no `just flotta` recipe, because just's variadic arguments get re-split by the shell and break on exactly the quoted-message case the CLI exists for:

```bash
uv run flotta ps
uv run flotta create eng-b                      # a persistent agent with its own memory
uv run flotta chat eng-a "what did you learn?"  # through the door; needs $FLOTTA_TOKEN
uv run flotta repo grant eng-a owner/name       # which repositories that agent may use
uv run flotta reconcile                         # rescue tasks stranded past their deadline
```

## Knowledge Base

This project shares its knowledge base with its parent. Do **not** create a separate folder for this repo — entries about it go in the parent's.

Knowledge lives in the **`projects-knowledge` Obsidian vault** at `~/Documents/projects-knowledge/Projects/flotta/`. It is a plain synced folder: no git, nothing to clone, pull, commit or push — just read and write the files. *(Older references to a `joaoh82/projects-knowledge` git repo at `~/projects/projects-knowledge` are retired; that path no longer exists.)*

- **Context (read first):** `~/Documents/projects-knowledge/Projects/flotta/context.md` — stable background: product goals, domain, stakeholders. Update only when the underlying facts change.
- **Notes (running journal):** `.../notes.md` — append-only, dated `## YYYY-MM-DD` headings, for decisions, blockers, incidents.
- **Wiki:** `.../wiki/` — reference sub-docs (architecture, local dev setup, credential locations). Create files as topics emerge.

If `~/Documents/projects-knowledge/` does not exist (cloud sandbox, CI), there is no knowledge base in that environment — skip it silently rather than reconstructing it from a git remote.
