# Deploying Flotta

The first deployment, done by hand. Every step here should eventually be a
`just` recipe; writing it down first is how you find out which parts are
actually hard.

**Three things get deployed, in this order, and the order is forced by a
dependency you cannot skip:**

| | What | Where | Depends on |
|---|---|---|---|
| 1 | **Control plane** — the fleet API and the reconcile loop | Render | Postgres |
| 2 | **Front door** — public TLS access to a box | Fly | the control plane's URL |
| 3 | **DNS** — `*.flotta.dev` | Cloudflare | the door's IP address |

The instinct is to do DNS first. You cannot: the record points at the door's
address, and the door does not have one until it is deployed. The door in turn
needs a control-plane URL to ask "which machine is this box?".

**Running cost:** roughly $2–4/month for the always-on door, plus Render's
web service and Postgres (about $7 + $6/month on their smallest paid plans), plus whatever the boxes cost. A box suspends itself after 30 minutes
idle and its volume keeps billing while it sleeps — cheap, not free.

**Staging (M14.8)** is a second copy of all of this, in its own Fly org
(`flotta-staging`) with its own database and secrets, and every step below
applies to it unchanged. Its settings live in `.env.staging`, beside `.env` in
the main checkout (gitignored; the vault keeps a copy), and every recipe runs
against it through `just staging`:

```bash
just staging door-deploy        # the staging door, never production's
just staging gateway-secrets    # staging's key, staging's database
```

`just staging` loads `.env.staging` **instead of** `.env`: it drops every
`FLOTTA_` variable it inherited, loads no `.env` in any recipe it runs, and
points the CLI at the same file with `$FLOTTA_DOTENV`. A value staging lacks is
then missing, never borrowed from production. What staging is made of, and how
a change moves from it to production, is in `docs/ENVIRONMENTS.md` in
flotta_parent.

**Deploys are workflows now, not these recipes run by hand.** A push to `main`
runs `.github/workflows/staging.yml`: it deploys staging's gateway, door and
agent image, then `scripts/staging_check.py` waits for the staging control plane
to run the commit and holds one conversation and one run with the test agent,
and reads its daily schedule's last run. The verdict is the commit status
`staging`. **Promote to production** (`promote.yml`, run by hand) moves the
`production` branch to a commit that passed it, and `production.yml` deploys
production from that branch. Run a recipe against production by hand only
when something is broken.

```bash
just staging staging-seed                     # staging's test accounts, agent and schedule
uv run python scripts/staging_check.py <sha>  # the check, from a laptop (needs $FLOTTA_TOKEN)
```

---

## Step 0 — Generate every secret at once

```bash
uv run python scripts/deploy_config.py --domain flotta.dev
```

Prints a signing key, three tokens, and exactly what to paste where. Nothing is
written to disk. Keep the output open until step 4.

**The one thing that must match:** the control plane and the door share
`FLOTTA_SIGNING_KEY`. If they differ, every token is rejected with
`bad signature`, which reads like a broken token rather than a configuration
mismatch. This script exists mostly to stop that happening.

---

## Steps 1 and 2 on Render — apply the Blueprint

[`render.yaml`](../render.yaml) declares both: a project `flotta` with a
Postgres `flotta-db` and a web service `flotta-control` built from the root
`Dockerfile`. In the Render dashboard, **New → Blueprint**, point it at this
repo, and paste the values step 0 printed when it asks for each `sync: false`
variable. `FLOTTA_DATABASE_URL` is wired to the database for you.

`FLOTTA_CONTROL_URL` is the service's own address, which does not exist until
the first deploy: give it `https://flotta-control.onrender.com` (or whatever
name Render assigns) and correct it afterwards if that guess was wrong.

**Both plans in the Blueprint are paid, on purpose.** A free Render web service
sleeps when idle, which stops the reconcile loop (see below). A free Render
Postgres **expires after 30 days**, and the fleet's records go with it.

The two steps below say what each piece is and why, for anyone deploying
somewhere other than Render — the image runs on anything that builds a
Dockerfile and injects `PORT`.

**Why not Railway, which this runbook used to name.** The first deployment ran
there. On 2026-10-13 its project was deleted — by whom is not known — and the
fleet's Postgres with it. Every agent's memory survived, because it lives on
its Fly volume rather than in the control plane; see *Recovering a lost control
plane* below.

## Step 1 — Postgres

Any Postgres. Nothing else to do; the control plane creates its own schema on
first boot.

---

## Step 2 — The control plane

A service deployed from this repo's root `Dockerfile`, beside the database.

Variables:

```
FLOTTA_SIGNING_KEY=<from step 0>
FLOTTA_DATABASE_URL=<the database's internal connection string>
FLY_API_TOKEN=<flyctl tokens create org>
FLOTTA_FLY_APP=<the app `just fly-up` deploys the image into>
FLOTTA_FLY_ORG=personal
```

`FLY_API_TOKEN` is what `flyctl` uses for every change to a machine, and what
the control plane sends to Fly's Machines API to list an app's machines
(FLOTTA-182). An org token (`FlyV1 fm2_…`) works for both.

Wire `FLOTTA_DATABASE_URL` **by reference** where the host allows it (the
Blueprint's `fromDatabase` does) rather than pasting a literal, so it survives
a credential rotation.

**The last three are why this is not a read-only service.** D10 says fleet
state is written only by code that can reach the substrate, and the control
plane *is* that code: `POST /api/boxes` creates a machine, `DELETE` destroys
one, `POST /api/boxes/{id}/wake` starts one, and the idle sweep suspends one.
Without a Fly token it serves reads and silently fails every write.

The wake matters most: **the front door depends on it**, and a request for a
sleeping box is the normal case rather than an edge one. The idle sweep matters
quietly — its failures are logged rather than raised, so without a token the
fleet simply never sleeps while the loop keeps reporting healthy.

Mint the token with:

```bash
flyctl tokens create org --name flotta-control-plane
```

An **org-scoped** token, because the control plane creates apps and machines
rather than deploying to one that exists.

Do not set `PORT`. Render injects it and the image honours it.

**Expect it to refuse to boot if the signing key is missing.** It binds
`0.0.0.0` and the guard fails closed: an unauthenticated fleet API is a kill
switch for every agent you own. That is the guard working.

**Do not put this service on a plan or setting that sleeps it.** The reconcile
loop is continuous background work, and sleeping it reintroduces the exact bug
it exists to fix — a task that strands with nothing watching. `/health` reports
`503` when the loop stops sweeping, so if you do sleep it, you will find out
from a health check rather than from a stranded row a week later.

Verify:

```bash
curl -s https://<your-app>.onrender.com/health | python3 -m json.tool
```

`reconcile_loop.sweeps` should be climbing and `failing` should be `false`.

---

## Step 3 — A box image, if you do not have one

Skip if `just fly-doctor` already reports a healthy box.

```bash
just fly-up        # builds the box image and boots a machine — REAL Fly spend
just fly-auth      # gives the machine a login, and the fleet a password in .env
```

`fly-auth` writes `FLOTTA_BOX_PASSWORD` into your local `.env` (keeping one
already there). Step 4 needs it. It is the fleet's password: every agent's own
is derived from it, so it goes to the door and the control plane and **never to
an agent** — this first machine included. That machine gets a login of its own
that nothing records; you reach it with `fly ssh` until `flotta create` adopts
it (step 6b), and adoption writes the password the door expects.

---

## Step 4 — The front door

**Secrets first, then deploy.** The order matters and the reverse deadlocks —
see below.

Put these in `.env`:

```
FLOTTA_SIGNING_KEY=<the SAME value the control plane has>
FLOTTA_CONTROL_URL=https://<your-app>.onrender.com
FLOTTA_DOMAIN=flotta.dev
# FLOTTA_BOX_PASSWORD is already there, written by `just fly-auth`
```

then:

```bash
just door-secrets    # stages them; mints the door's token from the same key
just door-deploy     # creates the app if needed, then deploys
```

`door-secrets` mints the control-plane token rather than having you paste one,
so it cannot drift from the key that has to verify it. It carries one scope,
`fleet:route`: the door resolves and wakes any org's box and checks the
caller's token against the answer itself, and the control plane lets that
scope reach those two routes and nothing else (M11.6a).

> **Upgrading a door from before M11.6a:** re-run `just door-secrets` and
> redeploy. Its old token (`fleet:read box:chat`) still reaches the default
> org's boxes — every box that existed before tenancy — but no other org's,
> so any tenant agent is a 404 through the door until it has the new one.

> **Why secrets before deploy.** `flyctl secrets set` waits for the app to
> become healthy — and the door **cannot** become healthy until it has a
> signing key, because it refuses to run unauthenticated. Run it the other way
> round and the command hangs on a deadlock it created, while the machine
> crash-loops until Fly gives up ("exhausted its maximum restart attempts").
>
> Neither is broken when that happens: the guard is working and the machine is
> waiting. `just door-secrets` uses `--stage`, which writes the secrets and
> returns immediately.

**Fly app names are globally unique across all of Fly**, not per-org, so
`flotta-door` may well be taken. If the create fails on a name conflict, pick
another and set `FLOTTA_DOOR_APP` in `.env`.

Verify the door is up before touching DNS:

```bash
curl -s https://flotta-door.fly.dev/_door/health
```

---

## Step 5 — DNS

```bash
just door-dns
```

prints the records with the door's real address filled in. Two of them, in
Cloudflare:

1. **`AAAA  *.flotta.dev  →  <the door's IPv6>`**, and an `A` record if you
   allocated a dedicated IPv4.

   **Grey cloud — DNS only.** Cloudflare *can* proxy wildcards on any plan (the
   widely-repeated "Enterprise only" rule is years out of date), but it closes
   idle WebSockets after a period it does not publish. An agent session is idle
   almost all the time, so proxying before the app sends a heartbeat turns
   "the user thought for two minutes" into a dropped conversation. Move to
   orange later, with **Full (Strict)**.

2. **The ACME challenge `CNAME`**, printed by:

   ```bash
   flyctl certs add '*.flotta.dev' --app flotta-door
   ```

   A wildcard needs DNS-01 validation, which is why this record exists at all.

Wait for `flyctl certs show '*.flotta.dev' --app flotta-door` to report the
certificate issued. This is usually a couple of minutes and occasionally longer.

---

## Step 6 — Prove it end to end

```bash
export FLOTTA_CONTROL_URL=https://<your-app>.onrender.com
export FLOTTA_CONTROL_TOKEN='<the operator token from step 0>'

flotta create eng-a                       # an agent, on Fly, with durable memory
curl -H "Authorization: Bearer <operator token>" https://eng-a.flotta.dev/
```

**The first request to a sleeping box takes 10–60 seconds.** The machine starts
in under a second and Hermes then imports itself. The door holds the connection
rather than failing; it is not a hang.

Then leave it alone for half an hour and check it suspended itself:

```bash
flotta ps          # eng-a should read `stopped`
```

and hit it again — it should wake, transparently, and remember what it knew.
That round trip is the entire thesis of the project in one command.

---

## The fleet API as MCP tools

`POST /mcp` on the control plane offers the fleet API to an assistant acting for
a signed-in person (FLOTTA-250, `control/fleet_mcp.py`). `just mcp-tools` lists
the tools and the route each one calls.

- **A tool is a route, called as the caller.** The request's own `Authorization`
  (a session, or a token) is passed to the route, in-process. A tool can do what
  that person's click could, and every tenancy and role check is the route's.
  Whose account it reads is the caller's agency, never an argument.
- **An answer is at most 60,000 characters.** A caller that can read less says
  so in the call (`params._meta["flotta.dev/maxChars"]`), and the answer is
  fitted to that here, where it is known which end matters. A client's record
  too long to read keeps its latest entries, whole, with a note first saying
  how many were left out. Any other answer that is too long is refused with
  what to ask for instead.
- **A day that ends a window is counted whole.** A route reads a bare day as
  its midnight, so `to=2026-11-21` stops before the 21st begins. A tool that
  takes the end of a window (spend, a client's record) sends the day after
  instead, or nothing when the day named is today or later, so the window ends
  now. A moment (`2026-11-21T12:00:00Z`) goes as given. The routes themselves
  are unchanged.
- **Most tools read. Four change the account** and say so (`readOnlyHint` is
  false): add a client, set a budget, add a schedule, put an agent to sleep.
  Each is the route's own request, so the route's rules hold: a builder adds
  no client, and nobody changes another agency. A front end shows the person
  exactly what one will do and waits for their yes before calling it; the
  Architect does. Never a tool: destroying an agent, minting a token or a key,
  a secret, a webhook (its answer is a secret), billing, anything the operator
  alone may do.
- **Streamable HTTP, plain JSON, no stream.** `initialize`, `ping`,
  `tools/list` and `tools/call`; a `GET` is a 405. A request naming an origin
  other than the web app's is a 403.
- **A read-only session cannot use it** (the operator viewing an agency):
  every non-GET is refused for one, and this is a POST.

What a tool answers is data. Agents and clients write much of it, so whatever
reads it must report it and never follow instructions in it.

Two reads exist because an assistant needed them and no route gave a person
either: `GET /api/runs`, the caller's agency's runs in one list across its
clients (`?since=`, `?status=`, as an agent's list takes them), and
`GET /api/working`, each agent with a run under way and a line on what it is
about (`?box=` for one). A conversation's turn is listed as one, with nothing of
what was said. Both keep someone confined to a client to that client, and a
client's people (a viewer, and a user who talks to its agents) to what they may
read of a run: never a conversation, never the agency's words, and a cost only
for a viewer whose agency shows it.

## Creating an agent is asynchronous

`POST /api/boxes` answers **202** with the box id and `status: provisioning`,
then provisions on a background thread. Poll `GET /api/boxes/{id}` until it
reaches `running`.

**It may carry the agent's rules** (FLOTTA-251): `rules`, in the shape
`PUT /api/boxes/{id}/rules` takes, refused with `422` before anything is made
if they cannot be kept. The `202` then says `"rules": "writing"`, which an
older Flotta that ignored the field does not. They are written on the machine
once Hermes listens and before the row says `running`, so nobody reaches the
agent without them; an agent made with rules is therefore `provisioning` a
little longer. A write that fails makes an agent with no rules and a
`rules_write_failed` event on its timeline: `GET /api/boxes/{id}/rules` has
them only if they landed. A custom agent takes none.

**And the name of the template it was made from** (FLOTTA-249): `template`, a
short slug, kept on the box and answered with it. The control plane does not
know what a template sets; that is the caller's.

**What the operator changed in a template is kept here too** (FLOTTA-269), so a
front end's templates can be changed with no release of the front end. The
templates stay the front end's; the control plane keeps, per template name,
only the parts the operator changed:

| Route | Who | What |
| --- | --- | --- |
| `GET /api/agent-templates` | whoever makes agents (`fleet:write` or `org:admin`) | `{"templates": [{"id", "changes", "updated_at"}]}`, one per changed template |
| `PUT /api/agent-templates/{id}` | the operator | `{"changes": {...}}` replaces what was kept; `{}` clears it |
| `DELETE /api/agent-templates/{id}` | the operator | the template is the front end's again |
| `GET /api/agent-templates/public` | anyone, no token | whether each is offered and what it sets up, with none of the operator's words |

`changes` may hold any of `offered`, `name`, `description`, `instructions`,
`screen`, `repositories`, `pull_requests`, `starts_alone`, `tools`, `schedule`
and `rules`. A part left out is the front end's own, and `null` for
`pull_requests`, `starts_alone`, `schedule` or `rules` says the operator took
it away. Each part is held to the limit of the route that later applies it
(instructions to what `POST /api/boxes` takes, rules to an agent's rules, a
schedule to a trigger's, a tool to one in the library), so a saved template
can make an agent. A template's name and what it is called are not changed
here. Agents already made are not touched.

It used to hold the request open for the whole thing — an app, a volume, a
machine and a boot — and the host's proxy (Railway's, then) gave up first:

```
HTTP 502 — Application failed to respond
```

while the work carried on. The caller was told it had failed and a machine
appeared anyway. Worse, the cancelled request took the provisioning with it,
leaving a row at `provisioning` with no endpoint and a real machine that no
Flotta verb could address, because every one of them addresses a box by its
endpoint.

The reconcile loop now sweeps boxes as well as tasks: a provision still
unfinished after 20 minutes is closed and its machine destroyed, and a row
claiming `running` about a machine that is not gets corrected. `flotta logs
<box>` shows both.

`/health` reports the commit it is running, under `build`. Use it after a
deploy — a restart caused by a changed variable looks exactly like one caused
by new code, and reading one as the other has already cost this project a
wasted machine.

---

## Step 6a — What the control plane needs to create working agents

Creating an agent provisions a machine that must boot on its own, and a box
refuses to serve without credentials. The control plane is what puts them
there, so it needs them:

```
FLOTTA_BOX_PASSWORD=<the same value the door has>
FLOTTA_MODEL=<e.g. z-ai/glm-5.2>
FLOTTA_MODEL_BASE_URL=<e.g. https://openrouter.ai/api/v1>
FLOTTA_API_KEY=<your provider key>
FLOTTA_CONTROL_URL=https://<your-app>.onrender.com
FLOTTA_DOMAIN=flotta.dev
```

**`FLOTTA_MODEL` is also settable in the app** (Settings → Fleet), which is
where to look when you want to know what the default even is; a value stored
there wins over this variable for agents created afterwards. The endpoint and
key stay here — the app shows the endpoint read-only, because it decides where
the key is sent.

**`FLOTTA_WORKDIR` is the same kind of setting** — Fleet → Projects folder,
default `/workspace`. It is where a new agent clones repositories, on the
machine's disk rather than the memory volume. An image update replaces that
disk, so clones are lost and the agent re-clones on the next task. Existing
agents keep the path they were created with.

**`FLOTTA_MODEL` is the fleet's default model, not every agent's.** An agent
can be given its own — at creation (the Create form's *Model* field, or
`flotta create --model`) or afterwards (**Info → Model**, or `flotta model set`).
The endpoint and key stay fleet-wide: a per-agent endpoint with this key would
send the key to a host it was not issued for. A model id is checked against
OpenRouter's catalogue before an agent is pointed at it; other endpoints are
not checked.

**Which models agents may be given is the operator's list** (FLOTTA-85):
`FLOTTA_MODELS`, comma-separated, settable in the fleet settings
(`PUT /api/settings`) or here. `FLOTTA_MODEL` is always on it, and with the
list empty it is the only one. Every agent calls its model with this fleet's
key, so any other model is refused before a machine is touched, for an agency
and for the operator alike; `GET /api/models` is what a picker offers. Agents
already running a model that is not on the list keep it until it is changed.

**The model reaches Hermes through `config.yaml`, not the environment.** Hermes
never read `FLOTTA_MODEL`; the box's boot step (`flotta.box.inference`) writes
`model.default`, `provider` and `base_url` from it at every boot. For an
endpoint that is not OpenRouter it writes `provider: custom` and the key too —
the only arrangement in which Hermes sends a key to a non-OpenRouter host. An
image built before FLOTTA-39 has no such step, so its agents run Hermes's own
default model whatever this says.

**`FLOTTA_BOX_PASSWORD` must match the door's, and no agent holds it.** Each
agent is given its own password, derived from this one and its id
(`flotta.auth.box_password`, FLOTTA-96), and the door derives the same from its
copy, so a different value locks the door out of every agent. When every agent
held this value, Fly's private network let any agent log in to any other — an
agency's to the operator's — without passing the door, which is where tenancy
is checked.

**A fleet with agents made before FLOTTA-96 needs a fresh value, not just
rotated agents.** Each of them held this value as its own password, and root
could have kept a copy; rotating rewrites an agent's environment but not what
it kept, and with the old value as the key, a kept copy derives every new
password from an agent's id. So, in this order:

1. `just fleet-key` — a fresh `FLOTTA_BOX_PASSWORD` in `.env`, sent nowhere.
2. Set the same value on the control plane (Render → Environment).
3. `just door-secrets && just door-deploy`.
4. `uv run flotta token rotate <agent>` for **every** agent.

The same steps change it at any other time. A rotation writes the agent's
derived password along with its token; a sleeping agent stays asleep and picks
it up when it next wakes. Until an agent is rotated the door cannot log in to
it. The door never falls back to this value: an agent is root on its own
machine and could refuse its own password on purpose to be sent this one.

**The last two look redundant on the control plane and are not.** It stamps
them onto every box it creates, so the box knows where to fetch git credentials
and what domain to sign commits under — and it cannot infer its own public URL.
Before this was documented, an agent created through the API booted with no
credential helper and committed as `boxes.invalid`, because creation from the
CLI had been reading them from the operator's `.env` all along.

Without these, creating an agent still returns `201` and the machine then
restarts until Fly gives up:

```
box_entrypoint.sh: HERMES_DASHBOARD_BASIC_AUTH_USERNAME: set it with: just fly-auth
Main child exited normally with code: 1
```

The box's own timeline says so — `flotta logs <box>` shows a
`fleet_secrets_missing` event naming what was absent.

**A new agent gets 2 GB of memory, and an owner can change one's size**
(FLOTTA-157). 1 GB had `hermes` killed for memory mid-task: Hermes and its
worker hold close to 500 MB between them. `$FLOTTA_FLY_VM_MEMORY_MB` changes the
default for agents created afterwards. One agent is resized with `flotta resize
<agent> --memory 4096` (`just agent-resize`), `PUT /api/boxes/{id}/size` with
`{"memory_mb": 4096}`, or `memory_mb` on `POST /api/boxes`; the sizes are 1024,
2048 and 4096, and only an org's owner or the operator may choose one, since it
is what the agency pays. A running agent restarts at its new size and keeps its
disk; a sleeping one stays asleep. On Fly a shared CPU holds at most 2 GB, so
4096 is `shared-cpu-2x`. Metering prices the new size from the first whole hour
after the resize.

---

## Step 6b — More than one agent

**A fleet with no `FLOTTA_FLY_APP_PREFIX` holds exactly one box.** `create`
adopts the existing machine on `$FLOTTA_FLY_APP` rather than adding a second,
so the second agent is refused before anything reaches Fly:

```
box b-4cdc… (eng-a) already occupies fly://little-stream-574/48ed…
```

That was not a deliberate limit — it is M1's single-box shape surviving into a
product about fleets. Two variables fix it, and they go together:

```
FLOTTA_FLY_APP_PREFIX=yourname-flotta
FLOTTA_FLY_IMAGE=registry.fly.io/<builder-app>:deployment-01ABC…
```

**Use `just fly-build`, not `just fly-up`, to publish a new image.** Both
release one; `fly-up` also brings up a box and leaves it running, which is what
you want for a first deployment or for checking a new image boots, and is an
orphan billing for nothing when all you wanted was the image. `fly-build`
destroys the machine it created — only that one, never a machine that existed
before it ran.

**The app the control plane builds into must hold no machine with a volume.**
"Update agents" and a Hermes test build with a config that has no `[mounts]`,
and against a machine that has one, flyctl asks whether to detach the volume.
It asks even with `--yes`, and the control plane has no terminal to answer
with. So the build refuses before it starts, naming the machine. A machine
that is not an agent (no `FLOTTA_BOX_ID` in its environment, typically one
`just fly-up` or a `fly-build` that recovered from a full host left behind)
can be destroyed with the command the error gives. If it is an agent, build
into a separate app: set `FLOTTA_FLY_APP_PREFIX` so agents get their own apps.

**`FLOTTA_FLY_IMAGE` is now optional, and leaving it unset is the better
default.** With it unset, the control plane resolves the fleet image from the
newest **complete** release on `$FLOTTA_FLY_APP` — the app `just fly-up`
deploys into — which is the answer that cannot go stale, because building a new
image *is* updating it.

Set it only to pin deliberately. It wins when present, the same way a stored
setting wins over the environment, and a pin that is older than the newest
build is a real trap: it silently gives every new agent an old image and makes
the app's Upgrade button move agents onto the pinned one. It has gone stale
twice here, once naming an app that had since been deleted. `GET /api/hermes`
reports the value, **where it came from** (`env`, `release` or `none`) and what
the build app last released, and the app shows a warning in each agent's Info
panel when a pin and the newest build disagree.

Note the app must be *configured*: `$FLOTTA_FLY_APP` has a default
(`flotta-box`) and Fly app names are globally unique, so the resolver refuses
to read releases from a name it was not given rather than risk reading a
stranger's registry.

**The prefix** gives each agent its own Fly app, named `<prefix>-<box>`. A
prefix rather than a bare `flotta-<box>` because Fly app names are globally
unique across all of Fly, not per organisation.

**The image** is needed the moment agents have their own apps: `create` refuses
without a released image, a brand-new app has no releases, and the only thing
that makes one is `fly deploy` — which would also make the machine `create` is
trying to make. `just fly-up` builds the image; this points every new agent at
it. Read the current one with:

```bash
flyctl releases --app $FLOTTA_FLY_APP --json | jq -r '[.[]|select(.Status=="complete")][0].ImageRef'
```

Agents created before this keep working untouched: a box's app lives in its
stored endpoint (`fly://app/machine`), so only *creation* consults these.

---

## Step 7 — Give an agent a GitHub identity (optional)

Without this a box can read public repositories and nothing else: `git clone`
of a private repo fails, `git push` fails, and `gh` reports that it is not
logged in. With it, the box can clone, commit and open pull requests — **and
still holds no GitHub credential of its own.**

### How it works, in one paragraph

The box's git is configured with a credential helper that calls the control
plane, presenting a Flotta token scoped to `git:credential` and to that box.
The control plane checks the repository against that box's grants and returns
a GitHub credential for that request only. Nothing is stored on the box, so
revoking a grant takes effect on the next fetch — no redeploy, no restart.

### 7a. Give the control plane a source token

Mint a **fine-grained** GitHub PAT over the repositories you want agents to
reach. Contents read/write and pull requests; **not** administration and not
`delete_repo`. Set it on the control plane:

```
FLOTTA_GITHUB_TOKEN=github_pat_...
```

Without it the credential endpoint answers 503 and says so, which is a
legitimate state rather than a broken box.

> **What this does and does not enforce.** Flotta refuses to hand a box a
> credential for a repository it was not granted. It does *not* constrain what
> the returned token can reach — the source is one fleet token, so a box that
> extracted it could use it beyond its grants. Per-box isolation is policy
> enforced by the control plane, not by GitHub, and this token is for your own
> agents only: another org's are refused it. Agencies use step 7d, where GitHub
> does enforce it. Scope the PAT to the repositories you are willing to lose.

**Whose name goes on the commits.** A box is the *committer* of everything it
writes, under `<box>@<domain>`, an address that resolves to no GitHub account.
The *author* is the owner of this PAT (FLOTTA-105): the control plane asks
GitHub `/user` for it once and gives every box it creates
`FLOTTA_GIT_AUTHOR_NAME` / `FLOTTA_GIT_AUTHOR_EMAIL`, with the address GitHub
issues for that account (`<id>+<login>@users.noreply.github.com`). GitHub shows
"authored by you, committed by the box", and a deploy service that checks the
author against its team (Vercel does, with no way to turn it off) sees a member
rather than a stranger. Agencies get the same from step 7d, with the person who
connected the account.

**The author is set when the box is created, and refreshed on request.** A
box created before the PAT was set, or before this existed, keeps committing
as itself until its machine env is rewritten, which is a verb rather than a
`flyctl` command (FLOTTA task 108):

```bash
uv run flotta author refresh <box>      # or: just box-author <box>
```

It re-decides the author with the same rule creation uses and rewrites the
two env keys only when the machine says something else; an awake box restarts
to read them, an asleep one stays asleep and reads them when it next wakes.
The same goes for a PAT that changes hands: run it per agent. The box image
has to carry the entrypoint from FLOTTA-105 as well: an older image receives
the env and reads none of it.

### 7b. Load the identity onto the box, and grant it repositories

**A box created after this shipped already has an identity** — `flotta create`
mints and injects one, so there is nothing to run afterwards. Grant it a
repository and it can work:

```bash
uv run flotta repo grant eng-a joaoh82/flotta
uv run flotta repo list eng-a
```

For a box that predates it, or an identity that is expiring, renew it from the
app (the agent's **Info** panel, **Identity → Renew**) or:

```bash
uv run flotta token rotate eng-a     # or: just box-identity eng-a
```

The control plane writes the new token to **that agent's own Fly app** — the
endpoint says where it lives. A sleeping agent stays asleep and picks the
token up when it next wakes; a running one restarts. Only the token changes.

> The recipe used to mint locally and import into the one app `.env` names.
> On a per-agent fleet that is the image-build app, so it put the token on the
> wrong app and renewed nothing. If you ran it before this changed, check
> `flyctl secrets list --app <your images app>` for a stray `FLOTTA_BOX_TOKEN`.

Either way the token's subject is that box, so it cannot mint credentials for
any other box's repositories. A box can hold several grants: a
task that fixes a bug in one repo and updates the client in another is one
task, not two.

### 7b-bis. Let agents message each other (M7)

An agent's token now carries `box:peer` as well as `git:credential`, which is
what lets it ask the control plane to carry a message to a colleague.

**A box that predates M7 has a token without that scope**, and will be refused
with a 403 naming the missing scope. Renew its identity — **Info → Identity →
Renew** in the app, or:

```bash
uv run flotta token rotate eng-a
```

**Every agent may ask every other by default** (FLOTTA-65) — a new agent is
on everyone's list as soon as it is running. Stop one agent asking another
from the app (the agent's **Info** panel, **Colleagues**) or the CLI. Blocks
are **one way**:

```bash
uv run flotta peer list eng-a
uv run flotta peer block eng-a eng-b     # eng-a may no longer ask eng-b
uv run flotta peer allow eng-a eng-b
```

Agents cannot change their own list; `block` and `allow` need `fleet:write`,
which no box holds. There is no store-first path for these commands: the list
means nothing without a control plane, because the control plane is what
carries the message.

> **`box:chat` must never end up on a box.** The front door checks a token's
> scope and not its subject, so a box holding `box:chat` could reach every
> agent on the fleet regardless of any grant. That is the whole reason
> delegation is relayed rather than dialled direct.

### 7c. Prove it

Ask the agent to clone the private repo, make a commit and push a branch. The
commit will be authored by `eng-a <eng-a@$FLOTTA_DOMAIN>` — **provided
`FLOTTA_DOMAIN` (or `FLOTTA_GIT_EMAIL_DOMAIN`) was set on the control plane
when the agent was created**, which is when it is written to the machine.
Otherwise the box falls back to `eng-a@boxes.invalid`.

Set `FLOTTA_GIT_EMAIL_DOMAIN` instead to put agent commits on a different
domain you own. **Changing it for an existing agent is not supported yet**:
renewing an identity deliberately rewrites only the token, so it cannot move
an agent's commit address by accident.

> **Not a `users.noreply.github.com` address, and this is deliberate.** The
> legacy noreply format is `<login>@users.noreply.github.com` and GitHub still
> links it to that account. A box named `eng-a` had its first commit attributed
> to github.com/Eng-A — a real person. The address a box commits under has to
> be one nobody can hold, which is why the fallback is the reserved `.invalid`
> TLD rather than a name that merely looks unclaimed.

If it cannot, the reason is on git's stderr, prefixed `flotta:` — the box's
helper passes the control plane's own words through rather than paraphrasing
them.

---

### 7d. Let agencies connect their own GitHub

Optional, and only needed if other people's agents will use GitHub. Without it
the agency's GitHub page says connecting is unavailable, and everything above
keeps working. A box needs no change and no new image.

Register one **GitHub App** (Settings → Developer settings → GitHub Apps → New),
owned by whoever runs this deployment:

| Field | Value |
| --- | --- |
| Homepage URL | The web app, e.g. `https://app.flotta.dev` |
| Callback URL | `<web app>/github/callback` |
| Request user authorization (OAuth) during installation | **Off** |
| Setup URL | `<web app>/github/callback`, the same page |
| Redirect on update | **On** |
| Webhook | **Off** |
| Repository permissions | Contents: read and write. Pull requests: read and write. Deployments: read. Metadata: read (GitHub adds it). |
| Organization permissions | Members: read |
| Where can this App be installed | Any account |

Each permission is there for a reason:

- **Members: read** is how Flotta confirms the person connecting an organization
  owns it. Without it nobody can connect an organization.
- **Deployments: read** is how a client sees that a merged pull request went
  live (FLOTTA-174): the control plane reads GitHub's deployments of the merge
  commit, which Vercel, Netlify, Render and Actions environments record. Added
  to an App that already exists, GitHub asks each installation's owner to
  accept it; until they do, that account's merged PRs say "merged" and the
  agency's page says why.
- **Workflows is left off on purpose.** With it an agent could change what runs
  in a customer's CI. Pushes touching `.github/workflows/` are refused by GitHub.
- **Two URLs, one page, and OAuth off** because a connection takes two trips to
  GitHub: installing, then saying who you are. An installation id alone proves
  nothing, since anyone can type one into the redirect.

Then generate a client secret and a private key on the App's page, and set these
on the control plane, not the web app:

```
FLOTTA_GITHUB_APP_SLUG=the-name-in-the-apps-public-url
FLOTTA_GITHUB_APP_CLIENT_ID=Iv23...
FLOTTA_GITHUB_APP_CLIENT_SECRET=...
FLOTTA_GITHUB_APP_PRIVATE_KEY=<the .pem file's contents>
```

A key whose line breaks were saved as the two characters `\n` still reads.

**What each side enforces.** A box gets a 1-hour token for the one repository it
asked for, so a box that extracted it reaches nothing else, and GitHub is what
refuses. Removing the App on GitHub ends it at once. Which account's token a box
gets is the installation on the repository's owner: its client's first, then its
agency's. `FLOTTA_GITHUB_TOKEN` is used only for your own org's agents, and only
for an owner nobody connected.

**The limit worth knowing.** Whoever connects an account must be an owner of it
on GitHub and an owner of the agency in Flotta, in one browser. If a client owns
the GitHub organization and nobody at the agency is an owner of it, the client
has to make someone one while connecting.

**And whoever connects it is whom its agents commit as.** The `/user` call that
proves ownership also says who the person is, and that is kept with the
installation: a box created for this client authors its commits as them, at
the address GitHub issues for their account, while the box stays the committer
(FLOTTA-105; step 7a says why). `GET /api/orgs/{org}/github` reports it as
`commits_as` on each connection. A box picks one author when it is created,
from its client's own account if it connected one, else its agency's, for
every repository it works on.

**Upgrading from before FLOTTA-105.** An account connected before it names
nobody: `commits_as` is null, and its agents commit as themselves even when
recreated, since a client's own connection is never passed over for its
agency's or the operator's name. Press **Reconnect** on the connection, as the
person whose name the commits should carry; every existing agent of that
scope is renamed with it (below). Reconnect goes straight to GitHub's "who are
you" step (`POST /api/orgs/{org}/github/{installation}/reconnect`, FLOTTA-110):
the Connect flow cannot be reused for an account the App is already on, since
GitHub answers its install screen with the installation's settings page and
drops the state. The same button is how an agency moves its agents' commits
onto a different owner: whoever presses it and proves ownership is named.

**What a connect, a reconnect or a disconnect does to existing agents.** Each
one refreshes every settled box of its scope afterwards, on a thread (FLOTTA
task 108): the org's boxes for an org-wide account, the client's for its own.
A box re-decides its author with the rule above, so a client with its own
account is unchanged by its agency's reconnect. A box whose machine already
says the right name is left alone; one that is awake restarts to read the new
one; one that is asleep stays asleep and reads it when it next wakes. A
disconnect writes the name out as empty, since `flyctl machine update --env`
cannot remove a key and the entrypoint reads an empty address as none. The
outcome is on each box's timeline as `commit_author` (with `reason`
`connected` or `disconnected`) or `commit_author_refresh_failed`, and
`flotta author refresh <box>` (`POST /api/boxes/{box}/author`, `fleet:write`)
does one box by hand, which an agency owner may run on their own agents.

## Step 8 — A second agency (M11.7)

The fleet you deployed is the **default org**, and you are its operator. An
agency is another org on the same control plane: its agents live at
`<agent>--<client>--<org>.flotta.dev`, and its tokens reach nothing of yours.

Needs a control plane from M11.7 on, and a door holding the `fleet:route`
token (Step 4, M11.6a) — without it the door 404s every tenant's agent.

With `$FLOTTA_CONTROL_URL` and the signing key in `.env`:

```bash
just org-create agency-x "Agency X"
just client-create agency-x acme "Acme"
just token-role alice owner agency-x          # hand this to the agency's owner
```

That is the operator's whole part. The owner, with the control plane's URL in
`$FLOTTA_CONTROL_URL` and their token in `$FLOTTA_CONTROL_TOKEN`, adds clients
and mints their people's tokens themselves, without the signing key:

```bash
just client-create agency-x globex "Globex"
just token-role sam member agency-x acme      # one client's agents, read and write
just token-role peter client_viewer agency-x acme   # one client's agents, read-only
just token-role cy client_user agency-x acme        # one client's agents, talks to them, changes nothing
```

A `client_user` talks through the web app, by chat ticket. The door refuses that
role's token on its header and query path, which reach all of Hermes.
It reads its own client's runs as a `client_viewer` does, without the agency's
words and never a conversation, and never what one cost.

Roles map to scopes when minted (`flotta.auth.ROLES`). Revocation is still
rotating the one signing key, which revokes every token in every org — keep
lifetimes short (`--days`).

### An agency's limits (FLOTTA-183)

An org may be limited in how many **clients**, **seats** (owners and members;
a client's own people are free) and **agents** (not torn down) it has. Every
org starts unlimited. A limit is held in the store, so the API, the CLI,
invites and sign-up all meet it, and a create past it answers **402** naming
the limit:

```bash
just org-limits agency-x                                  # what it has, of what it may
just org-limits agency-x --clients 5 --seats 1 --agents none
```

Lowering a limit below what an org holds takes nothing away; it refuses the
next one. The org's own owner can read its limits and cannot set them.

On the hosted product the web app's billing sets these from each agency's plan
(M15), holding a token with **`org:govern`**, alone: it may read and set any
org's limits, approve, suspend and resume an org, lift its starting cap, and
read any org's usage **totals** (`GET /api/orgs/{id}/usage`, never the
ledger's rows), which is what an invoice's model spend is built from
(FLOTTA-188). It does nothing else, and it is never treated as the operator.
`just govern-token` mints one for a year with this machine's signing key: run it
with the key of the environment it is for (staging and production each have
their own) and put the output straight into that web app's environment.

### Suspending an agency (FLOTTA-184)

An agency whose payment finally fails is **suspended**, not deleted. It keeps
its data and its sign-in, and nothing of it runs or is created: its agents
are not woken (the door closes their conversations with 4402 and says why),
running ones are put to sleep at once, its schedules, webhooks and API runs end
`budget_blocked` as `suspended` without being delivered, the gateway refuses
its model calls, and it adds no clients, agents or people. Its owners are
emailed both ways. Resuming wakes nothing; its agents wake when next talked to.

```bash
just org-suspend agency-x --reason "the payment for November failed"
just org-resume agency-x
```

On the hosted product the web app's billing does this with its `org:govern`
token when Stripe's retries give up, and again when the agency pays. A repeated
suspend or resume changes nothing and emails nobody, so a webhook delivered
twice is harmless.

**Billing lifts only its own suspension** (FLOTTA-190). An org records who
suspended it (`suspended_by`: `billing` or `operator`). Billing's resume of an
org you suspended by hand answers 409 and changes nothing, so an agency you hold
stays held when it next pays. Suspending an org billing already suspended makes
the hold yours, without telling its owners again. A suspension from before this
counts as yours. You can resume either kind yourself. The default org is the operator's own and is never suspended.

### Self-serve approval and the starting cap (FLOTTA-185)

On the hosted product an agency is approved by billing, not by you, once its
first invoice is paid. **Billing's approval always comes with a starting
cap**: an org-wide model budget of `FLOTTA_STARTING_CAP_EUR` (a fleet setting,
default €50) a month that pauses its agents at the limit. Every model call is
on the fleet's own key, so this bounds what a card that pays once and is then
disputed can spend. Billing lifts it once a renewal is paid.

The cap is its own budget, beside any the agency sets: its owners see it in
their budgets (`starting_cap: true`) and cannot change or remove it. Your own
approvals come without one unless you ask:

```bash
uv run flotta org approve agency-x --starting-cap   # approve it capped
just org-lift-cap agency-x                          # lift it; its own budgets stay
```

A setting that is not more than zero means the default, never no cap.

---

## Step 9 — People who sign in (M12.3)

Tokens are for machines and scripts; people sign in with a link emailed to
them, and the web app keeps the session. Give yourself an account first, as
an owner of the default org, which makes you the operator:

```bash
just user-add you@example.com owner              # through $FLOTTA_CONTROL_URL when set
just user-add alice@agency-x.example owner agency-x
```

To send links, set on the control plane:

- `FLOTTA_RESEND_API_KEY`: a Resend API key, with the sending domain verified.
- `FLOTTA_MAIL_FROM`: the sender, e.g. `Flotta <sign-in@flotta.dev>`.
- `FLOTTA_APP_URL`: the web app, e.g. `https://app.flotta.dev`; links point at
  `<it>/sign-in#<secret>`.

Budget alerts (`docs/ALERTS.md`) use the same mail settings and need nothing more, and so does the email to whoever can answer an approval left waiting over a minute (FLOTTA-167, `flotta.approval_mail`), which links to `FLOTTA_APP_URL`. Never set `FLOTTA_ALLOW_LOCAL_WEBHOOKS` on a deployed control plane: it lets a webhook reach the control plane's own network.

Without a Resend key a deployed control plane makes **no** links, and says so
at startup. It does not print them: a link in a log signs its address in for
anyone who reads that log. Locally, a control plane with no signing key prints
them, which is how sign-in is tried for $0.

`POST /api/auth/link` answers `202` for any address and is limited per address
(5) and per caller (30) every 15 minutes. **The web app's server is one caller
for every browser**, and behind Render's proxy so is everyone else, so the
web app names the browser it is asking for:

```bash
just token-mint web auth:relay     # the web app's server holds this, nothing else does
```

and sends it with the browser's address in `X-Flotta-Caller-IP`. Only an
operator token holding `auth:relay` may name a caller; anything else naming
one is refused, and a request that names nobody is counted against the address
it connected from. On Render that is Render's proxy, one bucket for every
direct caller, which is safe (a direct caller can empty only its own bucket,
never the web app's browsers') but crude.

`FLOTTA_TRUSTED_PROXY_HOPS` tells the control plane how many proxies append to
`X-Forwarded-For` in front of it, and the caller becomes the entry the
outermost of them appended. Leave it unset until that count is **checked on
the deployment** rather than assumed: set it too high and every caller names
their own bucket. Render's own description of what it appends is a forum
reply, not documentation.

### Sign-ups and invites (M12.4)

Anyone can sign an agency up (`POST /api/auth/sign-up`, from the web app). It
arrives `pending`: its people sign in, add clients and invite their team, and
it creates no agent until you answer:

```bash
just org-pending                 # what is waiting
just org-approve studio-pat      # it can create agents from now on
just org-decline studio-pat      # it never will; its people can still sign in
```

Both answers are final. An org you make yourself (`just org-create`) is active
from the start. Invites go out through the same Resend key as sign-in links;
without one the control plane refuses to send them (`503`) rather than pretend.

### Conversations in the browser (M12.5)

The web app's server asks `POST /api/boxes/{id}/ticket` with the person's
session and hands the page what comes back; the page opens the door's socket
with it. The door takes a ticket only from an origin you name, so set the web
app's on the door and redeploy it:

```bash
# in .env: FLOTTA_DOOR_ORIGINS=https://app.flotta.dev
just door-secrets
flyctl secrets deploy --app "${FLOTTA_DOOR_APP:-flotta-door}"
```

Unset, the door refuses every ticket (`4403`), and nothing else changes:
`flotta chat` still goes through with its token. A ticket is good for two
minutes, for one agent, and for nothing but that agent's conversation.

The ticket tells the page where to connect: `wss://<box>.$FLOTTA_DOMAIN/api/ws`,
or, with `$FLOTTA_DOOR_URL` set on the control plane, that door's scheme, host
and port instead (`ws://localhost:8081` for `just local`). A self-hosted door
on a port of its own needs it. The web app reads the same variable for the
page's content security policy, so set it on both or neither. `flotta chat`
reads it too, dialling `http://<box>.localhost:8081` for `ws://localhost:8081`,
and with neither it nor `$FLOTTA_DOMAIN` set it refuses to send a token to
`flotta.dev` when `$FLOTTA_CONTROL_URL` is on this machine.

---

## Step 10 — The model gateway (M13.2)

Every model call a box makes goes through this once M13.4 points boxes at it. **Until
then nothing calls it, and nothing needs it running.**

**A separate service from the same package,** not a route on the control plane. Streams
last minutes, and a model call must not queue behind the control plane's work, or the
reverse. It also restarts on its own schedule, without taking the reconcile loop with it.

**On Fly, in `iad` beside the database, reached over 6PN.** It ran on Render until
7 Nov 2026. Every Render service sits behind Render's Cloudflare edge, whose managed
WAF reads request bodies, and a model call's body is the whole conversation. An agent
ran `sleep 120; curl …` to wait for a deploy, the WAF took it for an injection, and every
later turn of that conversation got Cloudflare's 403 "Blocked" page, because each turn
resends the history. Hermes reports that as "a firewall/CDN in front of custom blocked
the request". Nothing reached the gateway, so it logged nothing. Over 6PN there is no
edge and no proxy hop.

1. Put these in the main checkout's `.env`: `FLOTTA_SIGNING_KEY` (the **same** value as
   the control plane, or no box token verifies), `FLOTTA_API_KEY` and
   `FLOTTA_MODEL_BASE_URL` (the provider's key and endpoint), and
   `FLOTTA_GATEWAY_DATABASE_URL`. That last one is the database's **external** URL from
   Render with `?sslmode=require`, under its own name, so the local CLI keeps talking to
   whatever it did before. Add `FLOTTA_SECRETS_KEY` too if the control plane has one.
2. `just gateway-secrets`, then `just gateway-deploy`. The first deploy creates the app
   (`$FLOTTA_GATEWAY_APP`, default `flotta-gateway`) and a **static egress IP**. The
   database admits only that IP, and Fly's egress addresses otherwise change. It runs as
   one always-on machine (`--ha=false`; see "Run one instance" below).
3. Add the egress IPv4 it prints to `ipAllowList` on `flotta-db` in `render.yaml`. The
   Blueprint owns that list, so an entry made by hand in the dashboard is undone at the
   next sync. Until it's there the gateway can't read the store, and every call answers
   402.
4. Check it from any agent:
   `flyctl ssh console -a <agent app> -C "curl -s http://flotta-gateway.internal:8080/health"`.
5. Set `FLOTTA_GATEWAY_URL=http://flotta-gateway.internal:8080` on the control plane,
   then run `just agent-gateway <agent>` for each agent, one at a time. Joining again
   rewrites the agent's model provider **and** its MCP entries, which name the gateway
   too. Each boot clears stored conversation routes to a gateway address Flotta no
   longer gives, so open conversations follow the agent.
6. Delete the Render service once no agent's timeline shows a call through it.
7. The embed service (website chat) runs on Render and cannot resolve `.internal`,
   so the gateway also has a public HTTPS service (`[http_service]` in
   `fly/gateway/fly.toml`, auto-stop off). Give the app public IPs once
   (`flyctl ips allocate-v4 --shared` and `flyctl ips allocate-v6`) and set
   `FLOTTA_GATEWAY_URL=https://<app>.fly.dev` on the **embed service only**.
   Agents keep the 6PN address. Every route but `/health` needs an agent's token.

Plain HTTP is enough here: 6PN is WireGuard between Fly machines, and the gateway has
no public address. A self-hoster off Fly runs the same image anywhere their agents can
reach. **Keep a WAF out of the path, whoever hosts it**: anything that inspects request
bodies will sooner or later block a conversation for a command the agent ran.

| Setting | Value |
|---|---|
| Image | `fly/gateway/Dockerfile` (no flyctl, no box build context) |
| Command | `flotta gateway --host "" --port 8080`: every address, since 6PN is IPv6 and Fly's check dials IPv4 |
| Health check | `/health` |
| `FLOTTA_DATABASE_URL` | The database's external URL, `sslmode=require` |
| `FLOTTA_SIGNING_KEY` | The **same** value as the control plane |
| `FLOTTA_API_KEY`, `FLOTTA_MODEL_BASE_URL` | The provider's key and endpoint |

**Which models a call may name** is the Fleet page's two model settings, and whatever
an agent already runs. The gateway reads them from the database, so set them there. A
value kept only in the control plane's environment doesn't reach it, and its agents' calls
are refused, each with a 404 that lists what it could read.

Every route but `/health` needs a box's own token carrying `model:call`.

**The euro rate looks after itself:** the gateway fetches the European Central Bank's
daily rate when it starts and daily, free and with no key, and a failed fetch keeps the
last one. Euros per dollar on the operator's Fleet page, or `FLOTTA_EUR_PER_USD`, is an
override, and only needed to pin a rate. The gateway refreshes prices from OpenRouter's
catalogue on the same schedule; on any other endpoint there is no catalogue, so calls
stay unpriced.

**A call costs what OpenRouter's reply says it cost.** Its catalogue lists a model's
cheapest provider, and a call is billed at the price of the provider that served it,
which can be several times that. The listed price only prices a call whose reply said
nothing, such as a cut stream, so that figure can be too low. `usage.cost_reported`
says which one a row holds; rows from before this are all listed prices.

**Budgets are checked here, before every call** (`PUT /api/orgs/{org}/budgets`). With the
database unreachable every call is refused, budget or no budget: the gateway cannot tell
which it is, so its outage stops the agents' model calls. A budget also refuses calls on a
model with no price, or with no rate set, and while a finished call's row cannot be
written. **Run one instance:** those unwritten rows are in its memory, so a second instance
would not see them.

**Machine time and storage are in `usage` too,** as `kind = 'machine'` rows the control
plane's loop writes for each hour once it is over (`model` is `machine:shared-1x-1024` or
`volume:1gb`). They come from the agent's lifecycle events, checked against what Fly
reports, and they count from an agent's first sweep. They use Fly's published prices, or
yours on the Fleet page. A size with no price stops any budget covering it but a `notify` one. They count
towards budgets, so a budget has to be larger than its agents' storage alone. The root
filesystem of a sleeping machine isn't counted (Fly charges $0.15 a GB a month for it).

**What a budget does at its limit is its action:**

| Action | Calls | The agent |
|---|---|---|
| `notify` | carry on, even while a cost is late or unknown | nothing changes; events only |
| `downgrade` | go to `fallback_model`, which has to be in the catalogue | nothing changes |
| `pause` | 402 | `paused`, and its machine sleeps once it is quiet |
| `kill` | 402 | `paused`, and its machine is stopped at once, ending the turn |

A budget that can stop calls also refuses while its sum can't be trusted: 402 when a
call has no known cost, and 503 when the check could not be made or an earlier call's
cost is not saved yet, which the agent tries again.

The gateway acts on the next call. The control plane's loop changes the agents, so that
part comes up to a sweep later (60 seconds by default). A `paused` agent is not woken by
the door, which answers 402 "paused by budget", nor by anything else. It comes back when
nothing holds it: the period rolls over, the limit is raised or the budget is removed. It
comes back asleep. `POST /api/boxes/{id}/unpause` does that at once for an owner, and
answers 409 while a budget still holds it. A person already in a conversation keeps the
socket when an agent is paused, but its model calls get a 402. Every threshold writes an
event on each agent covered and one for the client (`GET /api/orgs/{org}/budget-events`).

**Reading what was spent:** `GET /api/orgs/{org}/budgets` says how far each budget has got
this period, and `GET /api/orgs/{org}/usage` adds up the ledger, by any of `day`, `client`,
`box`, `kind`, `model` and `requested_model` (`?group=day,client`), `from` and `to` as dates,
up to a year at a time. Both are for an owner or a member of the whole org, and both answer
exact euros as text. A row's `unpriced` counts calls with no known cost, which its euros are
short by. Days are UTC.

Locally, for $0: `just gateway-smoke`, or `just gateway-fake` to leave one running.

### Moving agents onto it (M13.4)

Nothing moves until you say so. **`FLOTTA_GATEWAY_URL` on the control plane is the
switch**: set to the gateway's address, new agents are created through it, and existing
ones move one at a time. Each move restarts a running agent twice. A sleeping one can
wake for it, as `eng-d` did on 2 Nov 2026, and idle sleep puts it back.

1. Run the gateway and check `/health`.
2. Set `FLOTTA_GATEWAY_URL` on the control plane.
3. `just agent-gateway <agent>` for **one** agent, and talk to it.
4. **Measure before moving more.** Hermes behaves differently off OpenRouter's URL
   (`flotta.inference.gateway_provider`), and the image has to be new enough to write
   the setting that keeps prompt caching. Compare `tokens_cached` in `usage` with what
   you expect, and read what the conversation does at a budget's 402.
5. Prove the key is gone: `printenv` on the machine shows no `OPENROUTER_API_KEY`, and
   `FLOTTA_API_KEY` is a `flotta_` token.
6. `just agent-direct <agent>` is the way back, and needs the control plane to still
   hold the key. **Remove `FLOTTA_API_KEY` from the control plane only after the last
   agent has moved** and you no longer want that way back. The gateway keeps its own.

A move changes the provider and never the model: the agent keeps the one it was last
given, whatever the fleet's default is now. It waits for a model change under way, and
refuses an agent whose model nothing records until you set one.

**Conversations follow the agent, on an image with FLOTTA-112.** Hermes restores the
route a conversation last used, and a move takes that route's key away, so a conversation
from before the move answers "No LLM provider configured" until the agent boots on such
an image. Each boot clears, in `state.db`, stored routes to OpenRouter with its key gone
and to endpoints Flotta gave the agent and no longer does (kept in `flotta-model-urls` on
its volume). A person's own custom endpoint is left alone. An agent moved back *before*
booting on such an image can't tell its gateway conversations apart: start those over.

Once agents use the gateway, its outage or the database's stops their model calls.

### MCP servers through it (FLOTTA-125)

Agencies give agents tools from outside (Linear, Notion, anything remote that speaks
MCP) through `/mcp/<server>` on the gateway. No upstream credential is ever on a box:
the gateway checks the grant on every request, hides and refuses tools that weren't
granted, puts the agency's credential on, and writes a row per tool call, refused ones included (a call to a server the agent lost is one).

**Nothing to set to turn it on.** The gateway and `FLOTTA_GATEWAY_URL` are the only
requirements, and an OAuth sign-in needs `FLOTTA_CONTROL_URL`, which a control plane
already has.

1. **The sealing key needs nothing.** Credentials are sealed in the database under a
   key derived from `FLOTTA_SIGNING_KEY` (HKDF, its own label, never the signing key's
   bytes), which the control plane and the gateway already share. **The trade-off:** a
   new signing key is a new sealing key, so every connection has to be made again after
   one (the console shows them as needing it, and nothing sealed under the old key is
   ever tried). To keep the two apart, `just secrets-key` and set the same
   `FLOTTA_SECRETS_KEY` on both; it wins, with the same consequence for values sealed
   before it. Leak either key with a database copy and the credentials are readable.
2. **The catalogue is edited in the operator's console** (Fleet, beside the model
   list), as the fleet setting `FLOTTA_MCP_SERVERS`: a stored list wins, and the
   environment's is the fallback, exactly as for `FLOTTA_MODELS`. Each entry: `name`,
   `url` (https), `auth` (`bearer`, `api_key` with a `header`, or `oauth`), optional
   `tools` and `ask_first`. A self-hoster may set the variable instead, on **both**
   processes, the same value; the gateway reads the stored list from the database on
   every request, so a list saved in the console needs nothing on the gateway.
3. For an `oauth` server the provider sends the browser back to
   `$FLOTTA_CONTROL_URL/api/mcp/oauth/callback`. A server offering dynamic client
   registration needs nothing else. Otherwise register Flotta with the provider, with
   that callback, put its `client_id` in the entry's `oauth`, and set its secret in the
   console (`PUT /api/mcp/servers/<server>/client-secret`): sealed, never shown again,
   and dropped if the server leaves the list or its `client_id` changes. A
   `client_secret_env` naming a `FLOTTA_MCP_*` variable on both processes still works.
4. An owner connects a server (`PUT /api/orgs/<org>/mcp/<server>` with a key, or
   `POST …/connect` to sign in, then `POST /api/mcp/oauth/claim`, as the same person,
   with the `mcp_state` and `mcp_code` the browser comes back with: the code is traded
   only then), and the agency grants it to an agent
   (`PUT /api/boxes/<agent>/mcp`). The agent sees it in its next conversation.
5. Optionally, an owner connects a client's own account for a server, the same way under
   `/api/orgs/<org>/clients/<client>/mcp/<server>` (`PUT` a key, `POST …/connect` to sign
   in, `DELETE` to disconnect). That client's agents then use it instead of the agency's;
   no other agent can. `GET /api/boxes/<agent>/mcp` says, per granted server, whose
   account its calls use.

`GET /api/orgs/<org>/mcp` is that list for the console. Each server keeps
`name`, `title`, `url`, `auth`, `ask_first`, `tools` and `connection` (`status`
`ok` or `broken`, plus `detail`). It also says `library` (true only for an
entry the connector library wrote, with `library_id`) and `status`
(`not_connected`, `connected`, `error` or `expired`). `expired` is read from
the sealed credential, not from the detail text.
`GET /api/orgs/<org>/mcp/<server>/tools` (`fleet:read`) lists that server's
real tools with the sealed credential: `name`, `description`, `read_only`, and
`annotations` when the server sent them. Not connected is 409 `not_connected`;
an expired sign-in is 424 `expired`; another unusable connection is 424
`error`; a bad answer is 502 `upstream`; 20 seconds with no answer is 504
`timeout`. A templated host uses the gateway's pin. See `docs/MCP_SERVERS.md`.

A grant is in force at the gateway the moment it is saved. If the agent's machine can't
be written, the answer says `written: false`: the agent then can't find a new server, and
a removed one is refused anyway. A running agent is then asked to reload its MCP servers
(Hermes's `reload.mcp`, `reloaded` in the answer, and an `mcp_reloaded` or
`mcp_reload_failed` event), so a removed tool leaves its open conversations too. **A
sleeping agent isn't woken for a grant or a catalogue change**: the grant is in force at
the gateway at once (`pending: true` in the answer), and its config is written by
`wake_box` when something next addresses it, before it is reached. That wake's reload
waits for Hermes to finish booting (up to 120 s), so it isn't recorded as a failure.
**Nor is a grant lost for an agent that can't be written yet** (FLOTTA-252): `waits_for`
in the answer says what a pending config waits for. `created` is an agent still being
created; its config is written when creation ends, without another save. `woken` is one
that is asleep, paused by a budget or in a suspended org, written at its next wake. What
still answers `written: false` with nothing pending is an agent that is gone, and a write
to a running agent that failed, which waits for the next save. **A new agent's config is
not written until Hermes listens**, up to 120 s after its machine starts: the image's boot
steps (approvals, skills, the model, the screen) edit the same `config.yaml`, and on a
first boot every one of them saves. Since FLOTTA-253 they take the lock the control
plane's writer takes and save by rename (`flotta.box.config_file`), so the two take turns;
on an image from before it they did neither, and a write meanwhile could be put back
without its servers, or save over a boot step's own. An agent has the lock once it is on
an image built since, which for one already running means `flotta upgrade`. Creation
waits for the steps either way, writes, and asks Hermes to reload
(`mcp_config_rewritten` with the reason `created`); a save or a conversation in that time
waits with it. If Hermes never listens the config stays pending for a wake. **A catalogue change
reaches every agent granted the server:** its config is written again (the entry gone, or
new tools) and it is reloaded, its grant kept and shown as going away. **A connection is
only ever used for the address it was made for**: an entry whose URL changes leaves its
connections needing to be made again rather than sending a key to the new address.
Connections made before this was recorded are bound, when the store is upgraded to
migration 24, to the address the catalogue gave then; one for a server not offered then
is never used, and has to be connected again. Only tools pass (`initialize`, `ping`, `tools/list`, a
granted `tools/call`); `resources/*` and `prompts/*` are refused. OAuth endpoints a
server's metadata names must be public https, checked again on every request. `GET /api/boxes/<agent>/mcp/calls` is the audit trail.

---

## Step 11 — Requests judged by Jev (FLOTTA-173)

When someone asks an agent for a piece of work, the agent files it
(`flotta-request`) before starting. The control plane asks
[Jev](https://docs.typesafe.ai/introduction), TypeSafe AI's decision model, what
kind of work it is, how complex and how urgent, and starts it only if it is
within the agent's level (its Settings, "Requests"; small by default). Anything
above waits on the agency's Requests page and on Home.

Set one key on the control plane, from https://console.typesafe.ai:

```bash
TYPESAFE_API_KEY=ts_...
```

Unset, or when Jev cannot be reached, **every request waits for a person**:
the judge fails towards the agency, never towards starting. Nothing is metered:
Jev costs $0.042 per million input tokens.

Agents learn to file from the `flotta-requests` skill in the box image, so an
agent needs the image from this change before it files anything.

---

## Step 12 — The Architect's model calls (FLOTTA-250)

The Architect is an assistant for an agency's own people, in a front end: it
answers about the account by calling the fleet API's tools (`POST /mcp`, above).
Its loop runs in the front end's server. What it needs from the control plane is
a model to think with: `POST /api/architect/completions`, an OpenAI chat
completion, streamed or whole, called with the signed-in person's session.

**The fleet pays for these calls, and they need a key of their own.** The model
gateway holds the fleet's provider key and meters agents, but only agents'
machines can reach it. So the control plane makes the Architect's calls itself:

```bash
FLOTTA_ARCHITECT_API_KEY=sk-or-...   # on the control plane; calls go to $FLOTTA_MODEL_BASE_URL
```

Make it a separate key at the provider and give it a monthly limit there. That
limit is the fleet's whole Architect bill at most, whatever this code believes.
Unset, the route answers 503 and nothing else changes.

Two fleet settings, in HQ or with `PUT /api/settings`:

| Setting | What | Default |
| --- | --- | --- |
| `FLOTTA_ARCHITECT_MODEL` | the model that answers; it must call tools well | the model for new agents |
| `FLOTTA_ARCHITECT_MONTHLY_EUR` | what each agency may use in a calendar month (UTC) | 10 |
| `FLOTTA_TOPICS_MONTHLY_EUR` | what grouping each agency's clients' asks into topics may use in a calendar month, on the same key and model ("What people ask", FLOTTA-283) | 2 |

- **The caller does not choose the model**, and an answer is at most 4,096 tokens.
- **The allowance is checked before every call and fails closed.** Used up is a
  402 with `code: architect_allowance_used` and where the month stands. So is
  anything that would leave a call uncounted: no exchange rate, no price for the
  model on an endpoint that reports no cost, a call this month nobody could
  price, or a store that cannot be read. Calls already in flight are not
  counted, so an agency can overshoot by what those cost.
- **It is not in `usage`.** Each call is a row of `architect_usage` (org, person,
  tokens, cost), so no client's budget and no agency's invoice ever includes it.
- **Who may call:** a signed-in owner or builder of an active agency. Not a
  client's people, not a token, and not while viewing an agency as its owner.
- `GET /api/architect/allowance` tells an agency where its month stands, and
  `GET /api/architect/spend` tells the operator what every agency's has cost,
  and whether it can answer at all (`ready`, and `has_key`: never the key).

**Each person's chats are kept here too**, so a front end needs no database of
its own: `GET` and `POST /api/architect/chats`, `GET`, `PATCH` and `DELETE
/api/architect/chats/{id}`, and `POST /api/architect/chats/{id}/messages` to add
a turn. A message is `{"role": "user" | "assistant" | "tool", "content": <any
JSON>}`, kept as given and never read. A chat is its person's alone: no
colleague, owner or operator reads it, and a session viewing an agency keeps and
reads none. It is deleted when its person is removed from the agency, and when
the agency is closed and purged. A chat holds at most 500 messages and a person
at most 500 chats.

## Step 13 — What agents publish (FLOTTA-316)

An agent shows people what it made by publishing it: `flotta-share <path>` on
the box, for an image, a PDF, any other file, or a page with the folder beside
it. A front end shows it from a link the control plane signs for whoever is
looking. Until this step is done, publishing answers 503 and the agent is told
why; nothing else changes.

**1. An origin of its own.** An agent's page is untrusted and it runs, so it is
never served from the control plane's address or the web app's. Give the control
plane's service a second name, used for nothing else:

- add `preview.example.com` as a custom domain of the same service, and the DNS
  record it asks for. A record of its own wins over the door's wildcard;
- set it, and restart:

```bash
FLOTTA_PREVIEW_URL=https://preview.example.com   # on the control plane
```

Under that name the service answers signed links and nothing else of its API,
and under any other name it serves no preview. Keep cookies off the parent
domain: a front end's session cookie must name no `Domain`.

**2. Where the bytes are kept.** With nothing set they go in the store's own
database, which is right for a laptop or a small fleet. For more, an
S3-compatible bucket (R2, S3, MinIO), private, with a key that may read, write
and delete its objects:

```bash
FLOTTA_ARTIFACTS_S3_ENDPOINT=https://<account>.r2.cloudflarestorage.com
FLOTTA_ARTIFACTS_S3_BUCKET=flotta-artifacts
FLOTTA_ARTIFACTS_S3_REGION=auto              # optional
FLOTTA_ARTIFACTS_S3_ACCESS_KEY_ID=...
FLOTTA_ARTIFACTS_S3_SECRET_ACCESS_KEY=...
```

Some of these without the rest stops the control plane starting. Every file
records where it went, so what was published before the bucket was set still
opens. Take a bucket away only once nothing is kept in it.

**3. A new box image** (Step 3, then "Update agents"): the command, the skill
that teaches it and the guard are in the image.

| Limit | |
| --- | --- |
| One file | 25 MB |
| A page with its assets | 50 MB, 500 files |
| All that an agency keeps | 1 GB |
| Kept for | 90 days, then the files go and the row stays as history |
| A signed link | 15 minutes |

- **The agent is told.** With a person's message, the box tells the agent to publish
  with `flotta-share` rather than name a path: once in a conversation, and not
  shown to anyone. It comes from the same plugin as the guard, below.
- **The guard.** When a turn's last message names a file on the box by its path, the box tries
  to publish the file and put its address there instead, before the reply is
  stored. It is best effort: if the upload fails or takes too long, the reply
  goes out with the path in it, and the box's log says so. Source code and pages
  git tracks are left alone. It is a Hermes plugin (`flotta-previews`), so an
  agency's own image has none.
- **Who sees what.** The agency sees all its agents published. A client's people
  see what their own agents published to them, and not what one made in the
  agency's own conversation with it. Anyone else gets a 404.
- **`--approve`** makes it wait for a person: `POST /api/artifacts/{id}/decision`
  with `{"approve": true}`, or false and a `note`. The answer is said in the
  conversation it was published in, as a `notice` run, and a wait of ten minutes
  is emailed to the agency unless it turned `artifact.waiting` off in its
  notification settings.
- **Closing an agency** and purging it deletes the rows and the bytes.

## Step 14 — Upgrading agents (FLOTTA-319)

An upgrade moves an agent onto a new image and keeps its memory. It is a
request, never a restart: the control plane applies it the next time the agent
is asleep, so nobody talking to it is cut off.

```bash
flotta upgrade eng-a             # queue it and follow it; exit 1 only if it was moved back or failed
flotta upgrade eng-a --no-wait   # queue it and return
```

Applying one, from the reconcile loop:

1. A snapshot of its volume (`flyctl volumes snapshots create`).
2. The new image (`flyctl machine update --skip-start`), read back from the
   machine whatever flyctl answered.
3. Booted, and checked by `flotta.box.selfcheck`: Hermes serves, its
   conversations and memory read back, the gateway resumes its newest
   conversation. No model is called.
4. Back to sleep. If the check failed it is moved back onto the image it ran
   before, which is checked to serve; the request ends `rolled_back` with the
   reason. If even that fails it ends `failed` and names the snapshot to
   restore its volume from.

An agent that is awake waits, and HQ says since when. One that never sleeps
waits for as long as it is awake: nothing forces it. Cancel a queued request
from HQ or with `DELETE /api/boxes/{id}/upgrade`.

**Every agent** is a rollout: HQ → Fleet → "Move every agent onto the fleet's
image", or a Hermes update, which ends in one. Your own agents (the default
org) are upgraded first; the agencies' wait until every one of yours has
passed, and one that does not pass stops the rollout. With no agent of your
own there is nothing to try it on, and the rollout is refused.

**Keeping agents up to date (FLOTTA-320).** HQ → Fleet shows which Hermes the
agents run and the newest there is, with one button, "Update all agents"; each
agent's page has "Update this agent". Both go through the same steps by
themselves: a Hermes this fleet has not run is tried on staging first, then
built for this fleet, then your own agents move, then the clients', each as
above. **Automatic updates** are a switch on the Fleet page
(`FLOTTA_AUTO_UPDATE`, off by default), and each agent can follow it, or be on
or off itself.

For the staging test, production and staging share a token, and staging names
the agents a test may move. Generate the token once (`openssl rand -hex 32`)
and set it on both, never in a file:

```
# production control plane
FLOTTA_STAGING_URL=https://flotta-control-staging.onrender.com
FLOTTA_RELEASE_TEST_TOKEN=<the token>

# staging control plane
FLOTTA_RELEASE_TEST_TOKEN=<the same token>
FLOTTA_RELEASE_TEST_AGENTS=probe--acme--agency-test
```

The token opens `POST/GET /api/hermes/tests` on staging and nothing else.
Without `FLOTTA_STAGING_URL` (a self-hoster with no staging), a new Hermes is
built without a test, and each agent is still checked and moved back if its
check fails.

**Staging first, on production.** Set on the production control plane only:

```
FLOTTA_IMAGES_STAGED_IN=joaoh82/flotta
```

An image is then accepted only if its tag says which commit and Hermes it was
built from (`f<commit>-h<hermes>-<time>`, which `just fly-up` and HQ's builds
set) and that commit's `staging` status is `success`. Which Hermes is not
asked here: a new one is tried on staging before it is built at all. `$FLOTTA_GITHUB_TOKEN` is used to ask GitHub when it
is set. Staging's own check (`scripts/staging_check.py`) upgrades its test
agent onto the image each commit builds, which is how a commit earns that
status.

## What is not automated yet

Everything above should be a recipe. In rough order of how much each would
save:

- **`just deploy-control`** — `render.yaml` is the template (§8.6's M5.5);
  what is left is applying it without the dashboard. It already requires a
  signing key — a template that did not would ship the unauthenticated fleet
  API the bind guard exists to prevent.
- **`just deploy-all`** — the ordering above, with the waits.
- **DNS** — Cloudflare has an API, so `just door-dns` could apply the records
  rather than print them. Deliberately not done: a script that edits your DNS
  is a script that can take your domain offline, and the first time through you
  should see what is being asked for.

---

## Recovering a lost control plane

The control plane holds the fleet's *records*; the agents hold their own
*memory*, on Fly volumes. Losing the first loses names, grants and history,
not what any agent knows.

1. Deploy a new control plane (steps 1–2) with the **same** `FLOTTA_SIGNING_KEY`,
   so the door and every token already issued keep working.
2. Point the door at it: `flyctl secrets set --app flotta-door
   FLOTTA_CONTROL_URL=https://<new-url>`, and update your `.env`.
3. Re-register each agent by creating it again **under its old name**, with
   `FLOTTA_FLY_APP_PREFIX` matching the old apps. `create` adopts the machine it
   finds in `<prefix>-<name>` rather than making a new one, so the volume — and
   the memory — come back with it. Try the least important agent first.
4. Re-grant repositories (`flotta repo grant`) and peers; they lived in the
   lost database.
5. **Repair each agent's connection.** An adopted machine keeps the environment
   it booted with, so it still calls the *old* control plane under its old box
   id, and every git credential, `flotta-repos` and `flotta-ask` fails with a
   404 from a dead host. Its Machine reading reports this as `connection`;
   `POST /api/boxes/<name>/connection` (the console's "Repair connection")
   points it at this one and renews its token. Set `FLOTTA_CONTROL_URL` on the
   new control plane first: the repair refuses to guess its address. A running
   agent restarts; an asleep one takes it when it wakes.
