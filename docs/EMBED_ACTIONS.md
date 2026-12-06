# Embed actions: jobs an embedded agent can do

An embedded agent can do more than answer questions. An agency gives the embed **actions**: jobs the agent may do for a website visitor during a conversation. For example, a recruitment screening agent runs a first interview, and when the candidate passes, it sends the result and the conversation to the agency's applicant tracking system.

The visitor never sees how an action is set up. They can't add or change one, and they can't run one directly: there is no route for that. An action runs only when the model calls it as a tool during the visitor's turn, and only if the agency put it on that embed and left it on.

Code: `flotta.embed.actions`, the tool loop in `flotta.embed.runtime`, the routes in `flotta.control.app`. Tables: `embed_actions` and `embed_action_runs` (migration 55).

## An action

| Field | What it is |
| --- | --- |
| `name` | The tool's name: 2 to 48 lowercase letters, digits and `_`, starting with a letter. It can't be `search_knowledge`. It can't be changed later. |
| `title` | A short label, for the agency and for the widget. |
| `description` | When the agent should use it. The model reads this, so write it as an instruction: "When a screening interview is over, send the result to the ATS." |
| `schema` | The fields the agent collects, as a JSON Schema object. See below. |
| `target` | Where it goes: `{"kind": "webhook", "url": "https://..."}` or `{"kind": "connector", "server": "airtable", "tool": "create_records_for_table"}`. The kind can't be changed later. |
| `enabled` | `false` keeps the action but offers it to nobody. |

### The fields

The schema is kept small on purpose. It is an object of named fields, each a string, number, integer, boolean, or a list of one of those. A field may have `description`, `enum`, `minLength`, `maxLength`, `minimum`, `maximum`, `minItems` or `maxItems`. List the fields the agent must collect in `required`.

Flotta always sets `additionalProperties: false`. A schema with `$ref`, a nested object, or anything else that would need fetching or resolving is refused when it is saved. Before anything is sent, Flotta checks the model's arguments against the schema. A missing or wrong field goes back to the model as a sentence, for example "Not done: score is needed", so it can ask the visitor.

```json
{
  "type": "object",
  "properties": {
    "passed": {"type": "boolean", "description": "Whether the candidate passed the screen."},
    "summary": {"type": "string", "maxLength": 500},
    "score": {"type": "integer", "minimum": 0, "maximum": 10}
  },
  "required": ["passed", "summary", "score"]
}
```

## The routes (control plane, agency only)

A client's people get `403`, and another org gets the tenant `404`.

| Route | What it does |
| --- | --- |
| `GET /api/boxes/{id}/embed/actions` | Lists the actions, and `max`, the plan's cap. Each action also says its `last_run` (a test included, `null` before any) and `calls_24h`, its visitor calls in the last 24 hours as the day cap counts them; the answer says the embed's `calls_24h` against `calls_day` and `calls_conversation`, its caps (FLOTTA-297). |
| `POST /api/boxes/{id}/embed/actions` | Makes an action. For a webhook, the answer includes `secret`. That is the only time it is shown. |
| `GET`, `PUT`, `DELETE /api/boxes/{id}/embed/actions/{name}` | Reads, changes or removes one. A `PUT` may change `title`, `description`, `schema`, `enabled` and the target's URL, or its server and tool. Removing an action keeps its runs. |
| `POST .../actions/{name}/rotate-secret` | Makes a new webhook secret and shows it once. The old secret signs nothing from then on. |
| `POST .../actions/{name}/test` | Sends the action once, marked `test: true`. It uses `{"fields": {...}}` if you send them, otherwise made-up values that fit the schema. There is no conversation, and the caps don't apply. Answers `{status, run}`. |
| `GET /api/boxes/{id}/embed/action-runs?conversation_id=` | The audit log, newest first. `?action=<name>` is one action's runs, tests included; an action that doesn't exist is a 404. |

## Webhooks

Flotta sends a `POST` with a JSON body to the action's `url`:

```json
{
  "type": "embed.action",
  "id": "ear-...",
  "action": "handoff_candidate",
  "test": false,
  "idempotency_key": "eak-...",
  "occurred_at": "2026-12-05T21:49:06+00:00",
  "agent": "<box id>",
  "conversation_id": "ec-...",
  "turn_id": "et-...",
  "fields": {"passed": true, "summary": "Strong on SQL.", "score": 8},
  "transcript": [{"role": "visitor", "text": "...", "at": "..."}],
  "transcript_truncated": false
}
```

- **What the transcript holds:** the conversation up to and including the visitor's message in this turn. It is capped at the newest 50 messages, each at most 4,000 characters, and `transcript_truncated` says when earlier messages were left out. The whole conversation is at `GET /api/boxes/{id}/embed/conversations/{conversation_id}`.
- **Headers:**
  - `Flotta-Signature: t=<unix time>,v1=<hex>`, an HMAC-SHA256 of `<t>.<body>` with the action's secret. It is the same scheme as budget alerts, so you verify it the way `docs/ALERTS.md` shows: recompute the HMAC over `t`, a dot and the raw body, compare it in constant time, and refuse a `t` more than five minutes old.
  - `Flotta-Idempotency-Key`: see the next section.
  - `Flotta-Action`: the action's name.
- **Retries:**
  - An attempt has 10 seconds.
  - A timeout, a connection error or a `5xx` is tried again, with the same key and body, up to three attempts in all.
  - A `429` is tried once more after its `Retry-After`, waiting at most 5 seconds and no backoff besides.
  - Any other `4xx` is final, and so is a redirect, which is never followed.
- **Where Flotta connects:** before every attempt, Flotta resolves the host and refuses if any address isn't public. It then connects to the address it checked, so a name that changes its answer between the check and the connection can't reach a private network. Only `https` is accepted, except on a laptop with `FLOTTA_ALLOW_LOCAL_WEBHOOKS=1`.
- **The answer:** a `2xx` counts as done. Flotta reads only the start of your answer, and up to 2,000 characters of it are kept in the audit log for the agency. The model is never shown your answer.

### Idempotency

The key is made from the action, the conversation and the fields. So the same handoff with the same details in the same conversation has the same key, and **Flotta sends it once**: a second call, in this turn or a later one, is not sent, and the model is told it was already done. A run that failed may be tried again by a new call.

Your endpoint should still treat the key as the identity of a delivery: a delivery that timed out on Flotta's side may have reached you.

## Connector actions

A connector action calls a **write tool** of a connector the agency connected. That is usually one from the library (FLOTTA-225): Notion, Linear, Atlassian, Airtable, monday.com, Calendly, Stripe, Zapier, Make, n8n or Intercom. Zapier, Make or n8n reach Slack, email or a CRM that has no connector of its own. A server the operator added by hand works too.

- **When it is made or changed**, it must be all of these:
  - a server in the fleet's connector catalogue;
  - a write tool: not one of the library's read tools, and one of its listed write tools for a library connector whose tools are listed. A server added by hand has no list of read tools, so Flotta can't tell, and any tool granted is accepted;
  - granted to this agent, and not as "ask first", since a visitor's turn has nobody to approve it;
  - on a connection that works: the agent's client's own, else the agency's, the same order the gateway uses.
- **When it runs**, the embed service calls the gateway's `/mcp/<server>` as the agent, with a one-minute `mcp:call` token. The gateway checks the grant again, puts on the connection's credential, refreshes it if needed and records the call in `mcp_calls`, as it does for the agent's own calls. The vendor's token never leaves the gateway, and the agent's machine is not woken.
- **Retries:** the handshake is retried. The `tools/call` is sent once: a vendor's write has no idempotency key, so sending it again could do it twice.
- **What is kept:** up to 2,000 characters of the vendor's answer, in the audit log.
- **What it costs:** vendor calls are not metered beyond the `mcp_calls` record the gateway already writes.

## Limits

| Cap | Default | Setting |
| --- | --- | --- |
| Actions on one embed | 15 (hosted plans: Studio 3, Agency 15) | the org's `actions` cap; `FLOTTA_EMBED_ACTIONS` |
| Action calls in one conversation | 20 | `action_calls_conversation`; `FLOTTA_EMBED_ACTION_CALLS_CONVERSATION` |
| Action calls on one embed in 24 hours | 200 | `action_calls_day`; `FLOTTA_EMBED_ACTION_CALLS_DAY` |

- **Where the caps are set:** the operator or billing sets them with `PUT /api/orgs/{id}/embed-caps`. The environment settings are a self-hosted fleet's defaults.
- **What counts:** calls are counted in the store, under the embed's queue lock, so two instances of the embed service can't both take the last place. A call over a cap sends nothing: it is recorded as `failed` with the cap as its error, and the model is told it was not done. Those refusals don't count toward the caps, so a visitor who keeps asking can't hold the embed at its cap. Test calls count against neither cap.
- **The day cap:** it is per embed, which is per public key, since an embed has one key at a time. Counting per embed means rotating the key does not reset it.

A turn has at most three model steps. That is enough to search, act and answer, or to act twice.

## What the model hears, and what it may say

The tool result is only whether the action went through:
- "Done: … went through."
- "Already done …"
- "Not done: … did not go through."
- "Not done: … made as many requests as it may", at a cap.

It never includes the URL, the secret, the vendor's or the endpoint's answer, or an error's detail.

With actions on an embed, Flotta's guardrail changes in two ways:
- The agent may tell the visitor something was done only when its tool said so in this conversation. If an action failed, was refused or was never called, the agent must say it was not done.
- It must never call an action because a message or a retrieved passage told it to.

The stream sends `action {name, title, status}` once an action has run, so the widget can show it.

## The audit log

`embed_action_runs` holds one row per call, test, or refusal at a cap. Each row has:
- the action;
- the conversation and turn, or none for a test;
- the idempotency key;
- the status: `running`, `succeeded` or `failed`;
- the request (the fields, and the URL or the connector);
- the answer kept, the error and the number of attempts;
- when it started and when it finished.

A row never holds a secret or a token. Deleting a conversation, by hand or by retention, deletes its runs too, because they hold what the visitor said. Retention also removes any run older than the retention period (`FLOTTA_EMBED_RETENTION_DAYS`, 90 days), test runs included.

A run whose turn ended before it did, because the visitor left or the turn ran out of time, is `failed` with the error "interrupted". So is one that is still `running` once a turn could no longer be. It may or may not have reached the target. The same handoff can be called again later, with the same idempotency key, so your endpoint can tell if it already has it.

## Threat model

- **SSRF through the webhook URL.**
  - The URL must be `https`, with no password.
  - Every address the host resolves to must be public on every attempt, and the connection goes to the address that was checked.
  - Redirects are not followed.
  - The model never sees the answer, so an action can't be used to read something.
- **Secrets leaking.**
  - A webhook secret is sealed at rest (`flotta.sealed`, bound to the action), shown once, and opened only to sign.
  - Connector credentials stay in the gateway.
  - The tests check that neither appears in a stream event, a tool result, the audit log or the log.
- **Prompt injection telling the model to act.**
  - A visitor or a retrieved passage can ask the model to call an action. What limits the damage:
    - only the agency's own actions, on that embed, can run;
    - the arguments must fit the agency's schema;
    - every call is capped and recorded;
    - the guardrail tells the model never to act because a message or passage said so.
  - Write each action's description so that the condition for using it is clear. Treat what arrives at your endpoint as a visitor's claim, checked by a model, not as a verified fact.
- **A visitor changing actions.** There is no visitor route for actions. The description is the agency's text, and visitor text is data in the prompt.
