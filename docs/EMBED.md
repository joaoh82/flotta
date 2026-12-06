# Embeds: an agent on a client's website

An agency can put one of its agents on a client's website with a snippet. A visitor chats with it with no Flotta sign-in. This page is the API and the rules behind it (FLOTTA-288). The widget and the embed host are flotta-cloud's (FLOTTA-292), the turn runtime and its service are FLOTTA-289, and the knowledge base is FLOTTA-290 (`docs/KNOWLEDGE.md`).

## Where it runs

Three parts, and visitors only ever reach the last two:

- **The control plane** holds the agency's routes: turning an embed on, its settings, its key, its sites, and reading or deleting what visitors said. It never serves a visitor.
- **The embed service** (`flotta.embed.app`) is its own process, built from this repo and deployed on its own, so a busy client site never shares CPU, connections or an event loop with the console. It serves the public embed routes below and `/health`, and nothing else. It reads and writes the same store as the control plane.
- **The embed host** (flotta-cloud, `embed.<apex>`) serves the snippet and the chat page, and calls the embed service for the visitor with its `embed:ticket` token. The visitor's browser never calls the embed service or the control plane.

Locally, `just local` starts the embed service on port 8190 beside the control plane, the door and the gateway, with the stand-in model, so a turn costs nothing. `just embed` runs it alone (`flotta embed --port 8190`), with the same `FLOTTA_SIGNING_KEY` and store as the control plane and `FLOTTA_GATEWAY_URL` naming the gateway. flotta-cloud's embed host reaches it at `FLOTTA_EMBED_URL` (`http://127.0.0.1:8190` locally).

## Turning one on

All routes take an agency token or session for the agent's org. Reads need `fleet:read`, changes `fleet:write`. Another org's agent is the 404 of no agent at all. A client's people (a client user or viewer, or a member confined to a client) manage no embed: a 403.

| Route | What it does |
| --- | --- |
| `GET /api/boxes/<agent>/embed` | The embed: settings, key, sites, `serving`, `paused_by_plan`, the caps it runs under, and the badge (`badge` the agency's choice, `badge_locked` the plan's, `badge_shown` what visitors see). Before it exists, what it would start with. Also, for the agency's Embed tab: `today` since midnight UTC (`turns` as the daily cap counts them and `conversations` in which a visitor wrote, both by when the visitor wrote; `cost_eur_nano`, `cut_short` and `busy` turns by when they were queued, `busy` leaving out queued turns the reaper gave up on; and `resets_at`), `retention_days`, and `rules`, Flotta's rules a sentence each (see [Skills and memory](#skills-and-memory)). |
| `PUT /api/boxes/<agent>/embed` | Change it. Fields: `enabled`, `public_prompt`, `greeting`, `starters` (up to 4), `title`, `accent` (`#rrggbb`), `position` (`left` or `right`), `badge`. A field left out is kept. |
| `POST /api/boxes/<agent>/embed/keys` | A new public key. The old one names nothing from that moment: every snippet still carrying it is refused. |
| `PUT /api/boxes/<agent>/embed/origins` | Replace the list of sites: `{"origins": ["https://www.example.com"]}`. With `"expected"`, the list the caller read, nothing changes if the sites are no longer those: 409 with `code` `origins_changed` and `origins` as they are now, so two people changing the list at once never write back what the other removed. |
| `GET /api/boxes/<agent>/embed/conversations` | Visitor conversations, most recently active first. `?limit=` 1 to 100 (25), `?before=<id>` for the next page; `next` names it. Each says its visitor's `first_question` and `last_question` (200 characters, `null` for one question), its `status` (`in_progress` while a turn is queued or running, else how its latest turn ended: `answered`, `failed`, `cut_short` or `busy`; `null` before any turn), `cost_eur_nano`, and `actions`, its action runs counted as `succeeded`, `failed` and `running`. A turn turned away never ran, so it wrote no question. Filters (FLOTTA-297): `?since=` and `?until=` (ISO 8601, on when it was last active; `since` inclusive, `until` not), `?status=` one of those statuses, and `?actions=true` for only those that called an action. `total` is how many the filters hold, across every page. |
| `GET /api/boxes/<agent>/embed/conversations/<id>` | One conversation and its messages, with citations and `interrupted` on an answer cut short. `turns` lists each turn with its status, `error_code`, `calls`, tokens and `cost_eur_nano`, and `cost_eur_nano` is the conversation's total (`null` when a call had no price). `action_runs` is what its actions did, oldest first, as the audit log keeps it ([EMBED_ACTIONS.md](EMBED_ACTIONS.md#the-audit-log)). |
| `GET /api/boxes/<agent>/embed/skills` | The skills visitors' turns are given (see [Skills and memory](#skills-and-memory)). |
| `POST /api/boxes/<agent>/embed/skills/import` | Read the agent's skills off its machine (this wakes it) and keep the instruction-only ones. Answers `{skills, imported, excluded}`, each excluded skill with why. |
| `PUT /api/boxes/<agent>/embed/skills/<name>` | Write one: `{"instructions", "description"?}`. Text only: a code block to run is a 422. |
| `DELETE /api/boxes/<agent>/embed/skills/<name>` | Stop giving visitors this skill. The agent's own copy is untouched. |
| `DELETE /api/boxes/<agent>/embed/conversations/<id>` | Delete it and its messages. |

The first change makes the embed. Its `public_prompt` starts as the agent's instructions as Flotta last wrote them (not the live file on the machine), for the agency to edit: visitors talk to this persona, not to the agent's machine, tools or memory. Turning it on gives it its first key; turning it off keeps the key, the sites and the conversations.

**Sites** are exact: scheme, host and port, with no path and no wildcards. `https` only, except `http://localhost` and `http://127.0.0.1` (any port) for trying it out. At most 20. They are stored lowercase, with the scheme's own port left off, so `https://Shop.Example:443/` is `https://shop.example`.

## The plan's limits

`embeds` is one of an org's limits (`PUT /api/orgs/<org>/limits`, the operator or billing's `org:govern`), counted as its agents with an embed turned on. **Unlike the other limits, an unset `embeds` limit is not "no limit"**: an org with none set may turn on no embed. The default org, the operator's own, has no limit.

When an org holds more embeds turned on than its limit (a plan changed downwards), the oldest by when they were turned on keep serving and the rest are refused with `plan_limit`. None is turned off or deleted: the agency sees `paused_by_plan` and keeps its settings until the plan has room.

What the plan caps for each embed is set with `PUT /api/orgs/<org>/embed-caps` (the operator or `org:govern`), and read back in the limits view as `embed_caps` (as set) and `embed_caps_effective` (with defaults):

| Cap | Meaning | Default on a self-hosted fleet |
| --- | --- | --- |
| `daily_turns` | Visitor turns per embed per UTC day | `FLOTTA_EMBED_DAILY_TURNS`, else 1,000 |
| `visitor_turns_hour` | Turns per visitor per embed in any hour | `FLOTTA_EMBED_VISITOR_TURNS_HOUR`, else 30 |
| `concurrent_turns` | Turns running at once per embed (FLOTTA-289) | 5 |
| `badge_locked` | The badge is shown whatever the agency chose | false |
| `kb_chunks`, `kb_sources`, `crawl_pages`, `kb_file_mb` | The knowledge base's caps (FLOTTA-290) | the knowledge base's own |

A cap left out of a `PUT` is kept; `null` takes the default.

## The public routes (embed service)

Every request carries the embed host's token: `Authorization: Bearer <embed:ticket token>`. That scope is held alone (a token with it holds nothing else and names no org), and minted with `just embed-token` for the web app's `FLOTTA_EMBED_TOKEN`. The control plane refuses it on every route, `/api/me` included; the embed service refuses every other token. The host forwards the visitor's address in `X-Forwarded-For`, read past `FLOTTA_TRUSTED_PROXY_HOPS` as the control plane does.

**`POST /api/embed/session`** with `{"key", "origin", "visitor_id", "conversation_id"?, "page_url"?}` opens a visitor's session:

```json
{
  "session": "flotta_embed_...",
  "conversation_id": "ec-...",
  "expires_in": 900,
  "config": {"title": "...", "greeting": "...", "starters": [], "accent": "#111827", "position": "right", "badge": true}
}
```

`config` holds only what the widget draws. `badge` is decided here, as the plan's lock or the agency's choice, so neither a visitor nor the host page can turn it off. A `conversation_id` resumes that conversation only for the visitor who began it, on the same site; anything else starts a new one. `visitor_id` is the widget's random id for the browser (16 to 64 letters, digits, `-` or `_`). `page_url` is kept, clipped to 500 characters, for the agency to see where a conversation began.

The session is signed, lasts 15 minutes, and is bound to one agent, conversation, visitor and site. It is not a token: no route on the control plane accepts it.

**`GET /api/embed/conversations/<id>/messages`**, with the session in `X-Flotta-Embed-Session`, reads that session's conversation back, so a reload resumes it. Any other conversation is a 404. It is the current conversation only, never a memory of the visitor across conversations.

**`GET /api/embed/keys/<key>`** tells the host what it needs before any visitor has a session (FLOTTA-292): the sites that may show the embed, for the chat page's `frame-ancestors`, the same `config` a session gets, for the launcher's accent and corner, and why it serves nobody now, if it does not:

```json
{"origins": ["https://shop.example"], "config": {"title": "...", "accent": "#111827", "position": "right", "badge": true, "greeting": "...", "starters": []}, "refusal": null}
```

`refusal` is `null` or `{"code", "detail"}` (`disabled`, `plan_limit`, `unavailable`). A key that is unknown, rotated away or malformed is `unknown_key` (404). It is read through the turns' config cache, so a change reaches it within the same 30 seconds as it reaches a turn. Only the host's `embed:ticket` token may ask, and the host tells a browser the config or the refusal only for a site on the list, as the session route would.

### Refusals

A refusal is `{"code", "detail"}` with its status, and `Retry-After` (and `retry_after`) where waiting helps. The codes are the contract with the widget; the widget shows its own words for each.

| Code | Status | When |
| --- | --- | --- |
| `unknown_key` | 404 | No embed has this key: never made, rotated away, or its agent destroyed |
| `disabled` | 403 | The embed is turned off |
| `origin_not_allowed` | 403 | The site is not on the embed's list (checked before anything about the org) |
| `unavailable` | 503 | The org is not active, or a budget has stopped the agent's model calls |
| `plan_limit` | 402 | The embed is past its org's `embeds` limit |
| `rate_limited` | 429 | Too many sessions: 30 a minute from an address, 600 for a key, 10 for one visitor of a key |
| `visitor_cap` | 429 | The visitor's `visitor_turns_hour` is used; waits for their oldest turn in the hour |
| `daily_cap` | 429 | The embed's `daily_turns` is used; waits until midnight UTC |
| `message_too_long` | 413 | Longer than `FLOTTA_EMBED_MAX_MESSAGE_CHARS` (2,000) |
| `session_expired` | 401 | No session, a bad one, or one past its 15 minutes |
| `bad_request` | 422 | A malformed body, or a malformed `visitor_id` |

| `turn_in_progress` | 409 | A reply to this conversation is still on its way. The body carries its `turn_id` |

`visitor_cap`, `daily_cap` and `message_too_long` are asked before each turn by `flotta.embed.admission.embed_admission`. `flotta.embed.admission.gate` is the per-session check, which the turn route repeats from its cache.

**Kill switches.** Turning an embed off, rotating its key, an org leaving `active`, a plan lowered below it and a budget that stops its agent all refuse the next session at once. They refuse the next **turn** within the embed service's config cache (`FLOTTA_EMBED_CONFIG_TTL_S`, 30 seconds, at most 60), so a visitor already talking is stopped within half a minute rather than when their session expires. A key rotation is checked on every turn the same way: a session names the key it was opened with.

## Visitor turns

**`POST /api/embed/turn`**, with the session in `X-Flotta-Embed-Session` and `{"message": "..."}`, answers `text/event-stream`. The turn's id is in the `X-Flotta-Embed-Turn` header and on its events. The response carries `Cache-Control: no-cache, no-transform` and `X-Accel-Buffering: no`, so no proxy on the way buffers it, and a comment line every 15 seconds of quiet keeps idle connections open. A refusal before the stream starts is the JSON of [Refusals](#refusals), with `turn_in_progress` and `rate_limited` (600 turns a minute for an embed, 12 for one visitor) added.

The events, in order:

| Event | Data | Meaning |
| --- | --- | --- |
| `queued` | `{position, turn_id}` | Waiting for a place; `position` turns are ahead. Sent every 2 seconds while it waits |
| `started` | `{turn_id}` | It has a place and is running |
| `searching` | `{query}` | The model is searching the knowledge base |
| `delta` | `{text}` | More of the answer |
| `citations` | `{items: [{n, source_id, title, url}]}` | The passages the answer cites, by the numbers it used. Only ones this turn retrieved |
| `done` | `{message_id, turn_id}` | The answer is stored |
| `error` | `{code, turn_id}` | The turn ended without an answer: `busy`, `unavailable`, `timeout`, `cancelled` or `failed` |

| Code | When |
| --- | --- |
| `busy` | It waited 30 seconds without a place |
| `unavailable` | The agent's model calls are stopped (a budget, the org, no gateway or no model) |
| `timeout` | It ran past `FLOTTA_EMBED_TURN_TIMEOUT_S` (90). What was said so far is kept, marked interrupted |
| `cancelled` | The visitor stopped it, or hung up |
| `failed` | Anything else; the turn is recorded as failed |

**`POST /api/embed/turn/<turn_id>/cancel`**, with the session, stops a turn of that session's conversation, queued or running. Another conversation's turn is a 404. A visitor who closes the connection cancels it too. Either way, the part of the answer already streamed is stored, marked `interrupted`, and every model call made so far stays on the turn's bill.

**What a turn is given.** The system prompt is the embed's `public_prompt`, then its skills (fenced, as the agency's text), then a fixed set of rules from Flotta that win over both. History is the conversation's earlier messages, newest kept, within `FLOTTA_EMBED_HISTORY_TOKENS` (6,000, counted roughly). The model may call `search_knowledge` and the embed's enabled actions ([EMBED_ACTIONS.md](EMBED_ACTIONS.md)), in at most two steps; the third call lists the tools with `tool_choice: none`, so the model must answer (some providers refuse a history of tool calls sent with no tools). Text the model writes before a search and its answer after are kept as two paragraphs. What a search returns is fenced as data, and a citation is kept only for a number the turn retrieved. Answers stop at `FLOTTA_EMBED_MAX_OUTPUT_TOKENS` (600).

**Who pays.** Every model call goes through the gateway, as the agent, on its model (its own, else the fleet's `FLOTTA_MODEL`), with a token that lasts a minute and names the turn. So a visitor's turns count against the agent's budgets and the org's spend ceiling like the agent's own work, and a stopped budget answers `unavailable`. Each call's usage row names its turn (`usage.embed_turn_id`) and no run: the gateway honours the turn header only when the token was minted for that same turn, so an agent's own token cannot bill a visitor's turn, nor the other way round. The conversation view adds them up from the ledger as they land. 30 seconds after a turn ends its totals are also written onto the turn, and once more an hour after, for a row the gateway was still retrying.

## The queue

Every turn is a row in `embed_turns` from the moment it is asked, so every instance of the embed service shares one queue. A conversation has at most one turn in flight (`turn_in_progress`). An embed runs at most its `concurrent_turns` at once, first come first served: a turn starts when the turns running and the turns queued before it leave room. Each instance also runs at most `FLOTTA_EMBED_MAX_CONCURRENT` (40) turns at once, across every embed. A turn takes its place under a per-embed lock (`pg_advisory_xact_lock` on Postgres, the write lock on SQLite), which is what makes "count, then start" safe across instances.

A reaper on every instance, every 15 seconds, ends turns that an instance which died left behind: `failed` (`timeout`) for one running 15 seconds past the turn timeout (the margin lets a live turn's own timeout end it first, as `interrupted`), `busy` for one queued more than 45 seconds. A new turn on a conversation whose turn is stuck that long ends the stuck one first, so no conversation is held for good. A second message while a turn is in flight is refused `turn_in_progress` before it counts against any rate limit.

A turn writes what was said and how it ended in one step, under its embed's queue lock, and only while the turn still exists. So deleting a conversation while one of its turns runs is final: the turn writes nothing afterwards. An answer is stored once, however its turn ends.

## Running it

The embed service is `flotta embed`, or the same image as the control plane with `FLOTTA_EMBED_SERVICE=1`, which makes `flotta serve` run it instead of the control plane. It mounts only the public embed routes and `/health`; the control plane mounts none of them. On Render it is `flotta-embed` (following `production`) and `flotta-embed-staging` (following `main`), described in `render.yaml`. Both start it with `flotta embed` explicitly, not through the flag, so an image without the embed service fails to start instead of running a second control plane. It needs:

| Variable | |
| --- | --- |
| `FLOTTA_EMBED_SERVICE` | `1` on the shared image |
| `FLOTTA_DATABASE_URL` | The fleet's store, the control plane's |
| `FLOTTA_SIGNING_KEY` | The control plane's. Sessions are signed with it, and it mints the model call tokens |
| `FLOTTA_GATEWAY_URL` | The gateway. Without it every turn is `unavailable` |
| `FLOTTA_MODEL` | The fleet's model, for an agent with none of its own |
| `FLOTTA_TRUSTED_PROXY_HOPS` | As on the control plane |
| `FLOTTA_SECRETS_KEY` | The control plane's, if it has one: an action's webhook secret is sealed with it (`flotta.sealed`). Without it on either side, both derive one from the signing key |
| `FLOTTA_EMBED_ACTIONS`, `FLOTTA_EMBED_ACTION_CALLS_CONVERSATION`, `FLOTTA_EMBED_ACTION_CALLS_DAY` | Actions' caps for a self-hosted fleet (15, 20, 200; [EMBED_ACTIONS.md](EMBED_ACTIONS.md)) |
| `FLOTTA_MODEL_BASE_URL`, `FLOTTA_ARCHITECT_API_KEY` | Optional: embed visitors' questions for the knowledge base's vector search. Without them, search matches words only |
| `FLOTTA_EMBED_MAX_CONCURRENT`, `FLOTTA_EMBED_TURN_TIMEOUT_S`, `FLOTTA_EMBED_MAX_OUTPUT_TOKENS`, `FLOTTA_EMBED_HISTORY_TOKENS`, `FLOTTA_EMBED_CONFIG_TTL_S` | Tuning, with the defaults above |

flotta-cloud's embed host calls it at `FLOTTA_EMBED_URL`.

**Sizing.** One instance runs 40 turns at once. A turn spends nearly all its time waiting on the model, so an instance is bound by connections, not CPU. Start with **one instance**. Add instances when visitors queue for long (`queued` events with a position, or `busy` errors); the queue is in the store, so instances need nothing else to cooperate. Render's autoscaling needs a Pro workspace; the comment in `render.yaml` has the block to use there.

`just embed-load` sends 50 visitors to one embed at once (`scripts/embed_load.py`): a throwaway store, the real gateway with the stand-in model at 0.1 seconds a word, and the embed service, over real sockets. On a laptop, with the embed's `concurrent_turns` at 40:

| | |
| --- | --- |
| First word, p50 | 746 ms |
| First word, p95 | 1,121 ms |
| Longest queue | 15 |
| `BoxBusyError` | 0 |
| Turns recorded / model calls attributed | 50 / 50 |

It exits non-zero if a turn was refused as busy, a turn or message is missing, or a model call is not on its turn. The numbers measure Flotta's own overhead and queue, not a real model's speed.

**Streaming through proxies.** The stream was checked over real sockets by the load script: first words arrive in well under the time a whole answer takes, so nothing between buffers it. The headers above are what tell Render's proxy, nginx and Cloudflare not to buffer; it has not yet been checked through Render's own proxy, which is the first thing to look at on staging.

## Skills and memory

A visitor's turn never reaches the agent's machine, so it never sees its live skills or its memory. An embed has its **own copy** of the skills it may use, in the store:

- **Import** (`POST .../embed/skills/import`) wakes the agent once and reads its `SKILL.md` files. Only **instruction-only** skills are kept: no file beside `SKILL.md` but text, no tool or toolset it requires (`allowed-tools`, or `requires_tools` and the like in `metadata.hermes`), and no shell or program in a code block. Every other skill is listed in `excluded` with why. An import replaces the skills it imported last time and keeps any the agency wrote or edited.
- **The agency** can write, edit or remove a skill. It is held to the same rule.
- At most 20 skills, each at most 8,000 characters.

A skill is text in the system prompt, fenced as the agency's and below Flotta's rules. It is never a tool and never run. **A turn has no tool that writes to the agent**: not to its memory, its skills, its files or the knowledge base. What a visitor says is kept only as the conversation, for the agency to read. The one thing a turn can send out is one of the agency's own actions, to the agency's own webhook or connector ([EMBED_ACTIONS.md](EMBED_ACTIONS.md)).

## What is stored

- `box_embeds`: the settings above. `embed_keys`: every key an embed has had, and when each was revoked. `embed_origins`: its sites.
- `embed_conversations`: each visitor conversation: the visitor's random id, the site, the page, when it started and was last active, how many turns, and a keyed hash of the visitor's address for rate limits. **The address itself is never stored or logged**: it is hashed with the fleet's signing key as soon as a request arrives, and the embed service runs with no access log.
- `embed_messages`: what visitors said and what they were told, with citations, the turn each belongs to, and whether an answer was cut short.
- `embed_turns`: each visitor turn: its conversation, status, when it was asked, started and ended, why it failed, and its tokens and cost once settled. A model call's usage row names its turn (`usage.embed_turn_id`).
- `embed_skills`: an embed's skills, as text, and whether each was imported or written by the agency.
- `embed_rate`: per-minute counters for the session rate limits, keyed by a hash or a public key, and deleted after a day.
- On `orgs`: `max_embeds` and `embed_caps`.

**Retention.** The reconcile loop deletes conversations nobody has spoken in for `FLOTTA_EMBED_RETENTION_DAYS` (an environment variable on the control plane, 90 by default; a value that is not a positive number keeps 90). Destroying an agent deletes its embed, its keys, its sites and every conversation at once. Closing an org deletes everything with the org's other rows when it is purged. An agency can delete one conversation at any time.

The terms an agency gives its clients about visitor data (who is the controller, retention, a DPA) are not settled here.

## Threat model

What this does and does not protect, honestly:

- **The public key is not a secret.** It is in the client's page source. Anyone can copy it and ask for a session.
- **The list of sites is enforced by the browser, and checked on the server only on the host's word.** The embed host sends `frame-ancestors` with the embed's sites (FLOTTA-292), so a browser will not show the chat on another site. The `origin` the host sends to the embed service is what the host could tell (the frame request's `Referer`, or what the loader passed), and a script outside a browser can claim any origin. The server's check stops honest mistakes and casual copying, not a determined caller.
- **What really bounds abuse is the caps, the rate limits and the budgets.** Every session and turn is counted in the store, so every instance of the embed service shares one count. Each turn is metered against the agent's budgets and the org's spend ceiling, and a stopped budget refuses new sessions.
- **The embed host's token** can open sessions on every agency's embeds, which are public anyway, under their caps. It can read an embed's sites and look, and whether it serves now, by its public key (`GET /api/embed/keys/<key>`). It can read nothing else about any agent, org or conversation beyond the sessions it opened, and it changes nothing. Like every token, it is revoked by rotating the fleet's signing key.
- **A visitor never reaches the agent's machine.** Turns run on the embed service with the embed's public prompt, instruction-only skills and the knowledge base (FLOTTA-289, FLOTTA-290). A visitor cannot run code, use the agent's tools, or write to its memory.
- **An action is the agency's, and only runs through the model.** No route runs one, and a visitor can neither add nor change one. Prompt injection can still ask the model to call an action the agency set up, which is why each call's fields must fit the agency's schema, every call is capped and recorded, and a webhook URL is checked for SSRF on every attempt. See [EMBED_ACTIONS.md](EMBED_ACTIONS.md#threat-model).
- **Visitor traffic is served by the embed service, not the control plane.** A spike on a client's site cannot slow the console.
