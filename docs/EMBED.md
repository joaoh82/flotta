# Embeds: an agent on a client's website

An agency can put one of its agents on a client's website with a snippet. A visitor chats with it with no Flotta sign-in. This page is the API and the rules behind it (FLOTTA-288). The widget and the embed host are flotta-cloud's (FLOTTA-292), the turn runtime is FLOTTA-289, and the knowledge base is FLOTTA-290 (`docs/KNOWLEDGE.md`).

## Where it runs

Three parts, and visitors only ever reach the last two:

- **The control plane** holds the agency's routes: turning an embed on, its settings, its key, its sites, and reading or deleting what visitors said. It never serves a visitor.
- **The embed service** (`flotta.embed.app`) is its own process, built from this repo and deployed on its own, so a busy client site never shares CPU, connections or an event loop with the console. It serves the public embed routes below and `/health`, and nothing else. It reads and writes the same store as the control plane.
- **The embed host** (flotta-cloud, `embed.<apex>`) serves the snippet and the chat page, and calls the embed service for the visitor with its `embed:ticket` token. The visitor's browser never calls the embed service or the control plane.

Locally, `just embed` runs the embed service on port 8190 beside `just serve` or `just local`, with the same `FLOTTA_SIGNING_KEY` and store.

## Turning one on

All routes take an agency token or session for the agent's org. Reads need `fleet:read`, changes `fleet:write`. Another org's agent is the 404 of no agent at all. A client's people (a client user or viewer, or a member confined to a client) manage no embed: a 403.

| Route | What it does |
| --- | --- |
| `GET /api/boxes/<agent>/embed` | The embed: settings, key, sites, `serving`, `paused_by_plan`, the caps it runs under, and the badge (`badge` the agency's choice, `badge_locked` the plan's, `badge_shown` what visitors see). Before it exists, what it would start with. |
| `PUT /api/boxes/<agent>/embed` | Change it. Fields: `enabled`, `public_prompt`, `greeting`, `starters` (up to 4), `title`, `accent` (`#rrggbb`), `position` (`left` or `right`), `badge`. A field left out is kept. |
| `POST /api/boxes/<agent>/embed/keys` | A new public key. The old one names nothing from that moment: every snippet still carrying it is refused. |
| `PUT /api/boxes/<agent>/embed/origins` | Replace the list of sites: `{"origins": ["https://www.example.com"]}`. |
| `GET /api/boxes/<agent>/embed/conversations` | Visitor conversations, most recently active first. `?limit=` 1 to 100 (25), `?before=<id>` for the next page; `next` names it. |
| `GET /api/boxes/<agent>/embed/conversations/<id>` | One conversation and its messages, with citations. |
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

`visitor_cap`, `daily_cap` and `message_too_long` are asked before each turn by `flotta.embed.admission.embed_admission`, which the turn runtime calls (FLOTTA-289). `flotta.embed.admission.gate` is the per-session check, which the runtime can repeat from its cache.

**Kill switches.** Turning an embed off, rotating its key, an org leaving `active`, a plan lowered below it and a budget that stops its agent all refuse the next session at once. A visitor already talking keeps their session until it expires, at most 15 minutes.

## What is stored

- `box_embeds`: the settings above. `embed_keys`: every key an embed has had, and when each was revoked. `embed_origins`: its sites.
- `embed_conversations`: each visitor conversation: the visitor's random id, the site, the page, when it started and was last active, how many turns, and a keyed hash of the visitor's address for rate limits. **The address itself is never stored or logged**: it is hashed with the fleet's signing key as soon as a request arrives, and the embed service runs with no access log.
- `embed_messages`: what visitors said and what they were told, with citations.
- `embed_rate`: per-minute counters for the session rate limits, keyed by a hash or a public key, and deleted after a day.
- On `orgs`: `max_embeds` and `embed_caps`.

**Retention.** The reconcile loop deletes conversations nobody has spoken in for `FLOTTA_EMBED_RETENTION_DAYS` (an environment variable on the control plane, 90 by default; a value that is not a positive number keeps 90). Destroying an agent deletes its embed, its keys, its sites and every conversation at once. Closing an org deletes everything with the org's other rows when it is purged. An agency can delete one conversation at any time.

The terms an agency gives its clients about visitor data (who is the controller, retention, a DPA) are not settled here.

## Threat model

What this does and does not protect, honestly:

- **The public key is not a secret.** It is in the client's page source. Anyone can copy it and ask for a session.
- **The list of sites is enforced by the browser, and checked on the server only on the host's word.** The embed host sends `frame-ancestors` with the embed's sites (FLOTTA-292), so a browser will not show the chat on another site. The `origin` the host sends to the embed service is what the host could tell (the frame request's `Referer`, or what the loader passed), and a script outside a browser can claim any origin. The server's check stops honest mistakes and casual copying, not a determined caller.
- **What really bounds abuse is the caps, the rate limits and the budgets.** Every session and turn is counted in the store, so every instance of the embed service shares one count. Each turn is metered against the agent's budgets and the org's spend ceiling, and a stopped budget refuses new sessions.
- **The embed host's token** can open sessions on every agency's embeds, which are public anyway, under their caps. It can read nothing about any agent, org or conversation beyond the sessions it opened, and it changes nothing. Like every token, it is revoked by rotating the fleet's signing key.
- **A visitor never reaches the agent's machine.** Turns run on the embed service with the embed's public prompt, instruction-only skills and the knowledge base (FLOTTA-289, FLOTTA-290). A visitor cannot run code, use the agent's tools, or write to its memory.
- **Visitor traffic is served by the embed service, not the control plane.** A spike on a client's site cannot slow the console.
