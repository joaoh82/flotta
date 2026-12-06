"""What an embedded agent may do for a visitor (FLOTTA-296).

An agency gives its embed **actions**: jobs the agent can do during a visitor's
turn, such as handing a screened candidate to an ATS. Each one is a tool the
model is offered (its `name`, its `description` and a JSON Schema of the fields
to collect), and each runs server side, in the embed service, with nothing
secret ever reaching the model, the visitor or the audit log.

## Two kinds of target

- **`webhook`**: a signed `POST` to the agency's own https URL. Signed exactly
  as Flotta's alerts are (`Flotta-Signature: t=<unix>,v1=<hex HMAC-SHA256 of
  "<t>.<body>">`, `flotta.alerts.sign`), with a secret Flotta makes, keeps
  sealed (`flotta.sealed`) and shows once. Every attempt resolves the host and
  checks that every address is public, then connects to the address it
  checked (`alerts.check_addresses`, `alerts.pinned_request`). A redirect is
  never followed, so it can't lead anywhere private.
- **`connector`**: a write tool of a connector the agency connected (the
  library of FLOTTA-225). The call goes through the gateway's MCP proxy
  (`flotta.gateway.mcp`) as the agent, with a one-minute `mcp:call` token:
  the gateway checks the agent's grant, puts the connection's credential on
  and records the call, so the vendor's token never leaves the gateway and no
  agent machine is woken.

## Once, and within the caps

A run's idempotency key is the action, the conversation and the fields, so
the same handoff made twice in a conversation is delivered once
(`FleetStore.begin_embed_action_run`). Each webhook attempt carries it as
`Flotta-Idempotency-Key`. A timeout or a 5xx is tried again, up to
`MAX_ATTEMPTS` in all; a 429 once more after its `Retry-After`; any other 4xx
or a redirect is final. A connector's `tools/call` is not sent twice, since a
vendor's write has no idempotency key of its own; only the handshake before it
is retried. Visitors' runs count against the embed's caps
(`action_calls_conversation`, `action_calls_day`), in the store, so instances
can't both take the last one.

## What the model hears

Only whether it went through: `Done`, `Not done` and why in a sentence, never
the URL, the secret, the vendor's answer or an error's detail. The guardrail
(`flotta.embed.runtime`) lets it tell the visitor something was done only when
a tool said so in this turn.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from flotta import alerts

_log = logging.getLogger("flotta.embed.actions")

#: A tool name the providers all take, and never the knowledge search's.
_NAME = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
RESERVED_NAMES = frozenset({"search_knowledge"})
MAX_TITLE = 80
MAX_DESCRIPTION = 1_000
MAX_FIELDS = 20
MAX_STRING = 4_000
MAX_ENUM = 50

#: One attempt: a name, a connection and the answer.
TIMEOUT_S = 10.0
MAX_ATTEMPTS = 3
#: Before the second and third attempts.
BACKOFF_S = (0.5, 1.5)
#: The longest a 429's `Retry-After` is waited for, inside a visitor's turn.
MAX_RETRY_AFTER_S = 5.0
#: What is kept of an answer, in the audit log only.
RESULT_CHARS = 2_000
#: The transcript sent with a webhook: the newest messages, each clipped.
TRANSCRIPT_MESSAGES = 50
TRANSCRIPT_CHARS = 4_000
#: The most of an endpoint's answer read: enough for RESULT_CHARS in any encoding.
RESULT_BYTES = RESULT_CHARS * 4

SIGNATURE_HEADER = alerts.SIGNATURE_HEADER
IDEMPOTENCY_HEADER = "Flotta-Idempotency-Key"
ACTION_HEADER = "Flotta-Action"
EVENT_TYPE = "embed.action"
SECRET_PREFIX = "whsec_"
#: The MCP version the handshake asks for: what the gateway's tests speak.
MCP_PROTOCOL = "2025-06-18"

_TYPES = ("string", "number", "integer", "boolean", "array")
_KEYWORDS = {
    "string": {"type", "description", "enum", "minLength", "maxLength", "format", "title"},
    "number": {"type", "description", "enum", "minimum", "maximum", "title"},
    "integer": {"type", "description", "enum", "minimum", "maximum", "title"},
    "boolean": {"type", "description", "title"},
    "array": {"type", "description", "items", "minItems", "maxItems", "title"},
}


class InvalidAction(ValueError):
    """An action as written can't be kept: the message says why."""


class InvalidArguments(ValueError):
    """What the model sent doesn't fit the action's fields."""


# -- the fields an action collects ----------------------------------------------


def _check_property(name: str, raw: Any, *, item: bool = False) -> dict[str, Any]:
    where = f"{name}'s items" if item else name
    if not isinstance(raw, dict):
        raise InvalidAction(f"field {where} is an object with a type")
    kind = raw.get("type")
    if kind not in _TYPES or (item and kind == "array"):
        allowed = ", ".join(t for t in _TYPES if not (item and t == "array"))
        raise InvalidAction(f"field {where} has a type of {allowed}")
    unknown = set(raw) - _KEYWORDS[kind]
    if unknown:
        raise InvalidAction(f"field {where} can't use {sorted(unknown)[0]!r} here")
    out: dict[str, Any] = {"type": kind}
    for text in ("description", "title", "format"):
        if text in raw:
            if not isinstance(raw[text], str) or len(raw[text]) > MAX_DESCRIPTION:
                raise InvalidAction(f"field {where}'s {text} is text")
            out[text] = raw[text]
    if "enum" in raw:
        values = raw["enum"]
        if not isinstance(values, list) or not values or len(values) > MAX_ENUM:
            raise InvalidAction(f"field {where}'s enum is a list of 1 to {MAX_ENUM} values")
        for value in values:
            if not _fits_type(kind, value):
                raise InvalidAction(f"field {where}'s enum holds a value that isn't a {kind}")
        out["enum"] = values
    for bound in ("minLength", "maxLength", "minItems", "maxItems"):
        if bound in raw:
            if not isinstance(raw[bound], int) or isinstance(raw[bound], bool) or raw[bound] < 0:
                raise InvalidAction(f"field {where}'s {bound} is a whole number from 0")
            out[bound] = raw[bound]
    for bound in ("minimum", "maximum"):
        if bound in raw:
            if isinstance(raw[bound], bool) or not isinstance(raw[bound], (int, float)):
                raise InvalidAction(f"field {where}'s {bound} is a number")
            out[bound] = raw[bound]
    if kind == "array":
        if "items" not in raw:
            raise InvalidAction(f"field {where} says what its items are")
        out["items"] = _check_property(name, raw["items"], item=True)
    return out


def checked_schema(raw: Any) -> dict[str, Any]:
    """The fields an action collects, as a JSON Schema kept deliberately small:
    an object of named fields of plain types (text, numbers, true or false, a
    list of those), with `required`. No `$ref`, nothing nested further, and
    nothing a model or a validator would have to fetch."""
    if not isinstance(raw, dict):
        raise InvalidAction("schema is a JSON Schema object")
    unknown = set(raw) - {"type", "properties", "required", "additionalProperties", "description"}
    if unknown:
        raise InvalidAction(f"schema can't use {sorted(unknown)[0]!r}: keep it to fields")
    if raw.get("type", "object") != "object":
        raise InvalidAction("schema is of type object")
    if raw.get("additionalProperties", False) is not False:
        raise InvalidAction("an action collects only the fields it names")
    properties = raw.get("properties", {})
    if not isinstance(properties, dict):
        raise InvalidAction("schema's properties is an object of fields")
    if len(properties) > MAX_FIELDS:
        raise InvalidAction(f"an action collects at most {MAX_FIELDS} fields")
    fields: dict[str, Any] = {}
    for name, prop in properties.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name):
            raise InvalidAction(f"{name!r} isn't a field name: letters, digits and _")
        fields[name] = _check_property(name, prop)
    required = raw.get("required", [])
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        raise InvalidAction("schema's required is a list of field names")
    missing = [r for r in required if r not in fields]
    if missing:
        raise InvalidAction(f"{missing[0]!r} is required but isn't a field")
    out: dict[str, Any] = {
        "type": "object",
        "properties": fields,
        "required": list(dict.fromkeys(required)),
        "additionalProperties": False,
    }
    if isinstance(raw.get("description"), str):
        out["description"] = raw["description"][:MAX_DESCRIPTION]
    return out


def _fits_type(kind: str, value: Any) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, list)


def _check_value(name: str, prop: Mapping[str, Any], value: Any) -> Any:
    kind = prop["type"]
    if not _fits_type(kind, value):
        raise InvalidArguments(f"{name} should be {'a list' if kind == 'array' else 'a ' + kind}")
    if "enum" in prop and value not in prop["enum"]:
        raise InvalidArguments(f"{name} should be one of {', '.join(map(str, prop['enum']))}")
    if kind == "string":
        if len(value) > min(prop.get("maxLength", MAX_STRING), MAX_STRING):
            raise InvalidArguments(f"{name} is too long")
        if len(value.strip()) < prop.get("minLength", 0):
            raise InvalidArguments(f"{name} is too short")
    if kind in ("number", "integer"):
        if "minimum" in prop and value < prop["minimum"]:
            raise InvalidArguments(f"{name} should be at least {prop['minimum']}")
        if "maximum" in prop and value > prop["maximum"]:
            raise InvalidArguments(f"{name} should be at most {prop['maximum']}")
    if kind == "array":
        if len(value) < prop.get("minItems", 0) or len(value) > prop.get("maxItems", MAX_ENUM):
            raise InvalidArguments(f"{name} has the wrong number of items")
        return [_check_value(name, prop["items"], v) for v in value]
    return value


def checked_arguments(schema: Mapping[str, Any], args: Any) -> dict[str, Any]:
    """`args` if they fit the action's fields: every required one, nothing
    else. Raises `InvalidArguments` with a sentence the model can act on."""
    if not isinstance(args, dict):
        raise InvalidArguments("the fields are an object")
    properties: Mapping[str, Any] = schema.get("properties", {})
    extra = [k for k in args if k not in properties]
    if extra:
        raise InvalidArguments(f"{extra[0]} isn't one of this action's fields")
    out: dict[str, Any] = {}
    for name in schema.get("required", []):
        value = args.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise InvalidArguments(f"{name} is needed")
    for name, value in args.items():
        if value is None:
            continue
        out[name] = _check_value(name, properties[name], value)
    return out


def sample_fields(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Made-up fields that fit `schema`, for an agency's test call."""
    out: dict[str, Any] = {}
    for name, prop in schema.get("properties", {}).items():
        out[name] = _sample(prop, name)
    return out


def _sample(prop: Mapping[str, Any], name: str) -> Any:
    if "enum" in prop:
        return prop["enum"][0]
    kind = prop["type"]
    if kind == "boolean":
        return True
    if kind in ("number", "integer"):
        low, high = prop.get("minimum"), prop.get("maximum")
        value: float = 0 if low is None else low
        if high is not None and value > high:
            value = high
        if kind == "integer":
            whole = math.ceil(value)
            return math.floor(high) if high is not None and whole > high else whole
        return float(value)
    if kind == "array":
        count = max(prop.get("minItems", 1), 1)
        if prop.get("maxItems") is not None:
            count = min(count, prop["maxItems"])
        return [_sample(prop["items"], name) for _ in range(count)]
    text = f"sample {name}"
    shortest = prop.get("minLength", 0)
    if len(text) < shortest:
        text += "x" * (shortest - len(text))
    return text[: prop.get("maxLength", MAX_STRING)]


# -- an action as the agency writes it ------------------------------------------


@dataclass(frozen=True, slots=True)
class ActionInput:
    """An action's fields as checked, before the store has it."""

    name: str
    title: str
    description: str
    schema: dict[str, Any]
    target_kind: str
    url: str | None
    server: str | None
    tool: str | None
    enabled: bool


def checked_name(raw: Any) -> str:
    if not isinstance(raw, str) or not _NAME.fullmatch(raw):
        raise InvalidAction(
            "name is 2 to 48 lowercase letters, digits and _, starting with a letter"
        )
    if raw in RESERVED_NAMES:
        raise InvalidAction(f"{raw} is the knowledge search's name")
    return raw


def _text(body: Mapping[str, Any], key: str, limit: int, *, required: bool) -> str | None:
    value = body.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise InvalidAction(f"{key} is needed")
    if len(value) > limit:
        raise InvalidAction(f"{key} is at most {limit} characters")
    return value.strip()


def checked_action(body: Any, *, allow_local: bool) -> ActionInput:
    """A new action from the agency's request. Raises `InvalidAction`."""
    if not isinstance(body, dict):
        raise InvalidAction("an action is a JSON object")
    name = checked_name(body.get("name"))
    title = _text(body, "title", MAX_TITLE, required=False) or name.replace("_", " ").capitalize()
    description = _text(body, "description", MAX_DESCRIPTION, required=True)
    assert description is not None
    schema = checked_schema(body.get("schema", {"type": "object", "properties": {}}))
    target = body.get("target")
    if not isinstance(target, dict):
        raise InvalidAction("target is {kind: webhook, url} or {kind: connector, server, tool}")
    kind = target.get("kind")
    url = server = tool = None
    if kind == "webhook":
        url = checked_url(target.get("url"), allow_local=allow_local)
    elif kind == "connector":
        server = _text(target, "server", 64, required=True)
        tool = _text(target, "tool", 128, required=True)
    else:
        raise InvalidAction("target's kind is webhook or connector")
    enabled = body.get("enabled", True)
    if not isinstance(enabled, bool):
        raise InvalidAction("enabled is true or false")
    return ActionInput(name, title, description, schema, kind, url, server, tool, enabled)


def checked_changes(body: Any, current: Any, *, allow_local: bool) -> dict[str, Any]:
    """The fields a `PUT` changes on `current`. Its name and kind stay."""
    if not isinstance(body, dict):
        raise InvalidAction("an action is a JSON object")
    if "name" in body and body["name"] != current.name:
        raise InvalidAction("an action's name stays: make a new one instead")
    changes: dict[str, Any] = {}
    if "title" in body:
        changes["title"] = _text(body, "title", MAX_TITLE, required=True)
    if "description" in body:
        changes["description"] = _text(body, "description", MAX_DESCRIPTION, required=True)
    if "schema" in body:
        changes["schema"] = checked_schema(body["schema"])
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            raise InvalidAction("enabled is true or false")
        changes["enabled"] = body["enabled"]
    if "target" in body:
        target = body["target"]
        if not isinstance(target, dict):
            raise InvalidAction("target is an object")
        if target.get("kind", current.target_kind) != current.target_kind:
            raise InvalidAction("an action's kind stays: make a new one instead")
        if current.target_kind == "webhook" and "url" in target:
            changes["url"] = checked_url(target["url"], allow_local=allow_local)
        if current.target_kind == "connector":
            if "server" in target:
                changes["server"] = _text(target, "server", 64, required=True)
            if "tool" in target:
                changes["tool"] = _text(target, "tool", 128, required=True)
    return changes


def checked_url(raw: Any, *, allow_local: bool) -> str:
    if not isinstance(raw, str) or len(raw) > 2_000:
        raise InvalidAction("a webhook action needs a url")
    try:
        return alerts.check_webhook_url(raw, allow_local=allow_local)
    except alerts.WebhookRefused as exc:
        raise InvalidAction(str(exc)) from exc


def connector_problem(store: Any, box: Any, server_name: str, tool: str, env: Any) -> str | None:
    """Why `tool` of `server_name` can't be an action of `box`'s embed, or `None`.

    A write tool of a server in the fleet's catalogue, granted to the agent
    without asking first (an embed has nobody to ask), whose connection (the
    agent's client's, else the agency's, as the gateway picks) is in use.
    """
    from flotta.mcp import catalogue_of, connection_usable, grant_from_row
    from flotta.mcp_library import classify_tool, for_server

    servers, _ = catalogue_of(store, env)
    server = servers.get(server_name)
    if server is None:
        return f"there is no connector {server_name!r} in this Flotta"
    item = for_server(server)
    known_read = frozenset(item.read_tools) if item is not None else frozenset()
    if classify_tool(tool, known_read=known_read) == "read":
        return f"{tool} only reads: an action is a tool that does something"
    if item is not None and not item.dynamic_tools and tool not in item.write_tools:
        return f"{server.title} has no write tool {tool!r}"
    row = store.box_mcp_grant(box.id, server_name)
    if row is None:
        return f"{server.title} isn't granted to this agent: grant it first"
    grant = grant_from_row(row.server, row.tools, row.ask_first)
    if not grant.allows(server, tool):
        return f"{tool} isn't one of the {server.title} tools granted to this agent"
    if grant.ask_first:
        return (
            f"{server.title} is granted to ask first, and a website visitor's turn "
            "has nobody to ask"
        )
    connection = store.mcp_connection(box.org, server_name, client=box.client)
    if connection is None:
        connection = store.mcp_connection(box.org, server_name)
    if connection is None:
        return f"{server.title} isn't connected"
    why = connection_usable(connection, server, env)
    if why is not None:
        return f"{server.title}'s connection can't be used: {why}"
    return None


def action_json(action: Any) -> dict[str, Any]:
    """An action as the agency reads it: never its secret."""
    target: dict[str, Any] = {"kind": action.target_kind}
    if action.target_kind == "webhook":
        target["url"] = action.url
        target["has_secret"] = bool(action.secret)
    else:
        target["server"] = action.server
        target["tool"] = action.tool
    return {
        "name": action.name,
        "title": action.title,
        "description": action.description,
        "schema": action.schema,
        "target": target,
        "enabled": action.enabled,
        "created_at": action.created_at,
        "updated_at": action.updated_at,
    }


def run_json(run: Any) -> dict[str, Any]:
    return {
        "id": run.id,
        "action": run.action_name,
        "conversation_id": run.conversation_id,
        "turn_id": run.turn_id,
        "test": run.test,
        "idempotency_key": run.idempotency_key,
        "status": run.status,
        "request": run.request,
        "result": run.result,
        "error": run.error,
        "attempts": run.attempts,
        "created_at": run.created_at,
        "finished_at": run.finished_at,
    }


# -- secrets ------------------------------------------------------------------------


def new_secret() -> str:
    return SECRET_PREFIX + secrets.token_urlsafe(32)


def secret_context(box_id: str, action_id: str) -> str:
    """What an action's sealed secret is bound to, so it opens for no other."""
    return f"embed-action:{box_id}:{action_id}"


def idempotency_key(action_id: str, conversation_id: str, fields: Mapping[str, Any]) -> str:
    """The same handoff in the same conversation has the same key."""
    canonical = json.dumps(
        {"action": action_id, "conversation": conversation_id, "fields": fields},
        sort_keys=True,
        separators=(",", ":"),
    )
    return "eak-" + hashlib.sha256(canonical.encode()).hexdigest()[:40]


# -- running one ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Outcome:
    """How a delivery went: what the audit log keeps of it."""

    ok: bool
    attempts: int
    result: str | None = None
    error: str | None = None


Resolve = Callable[[str, int], Awaitable[list[str]]]
Sleep = Callable[[float], Awaitable[None]]


def transcript(messages: Sequence[Any]) -> tuple[list[dict[str, Any]], bool]:
    """The newest `TRANSCRIPT_MESSAGES`, each clipped; and whether any were left out."""
    kept = list(messages)[-TRANSCRIPT_MESSAGES:]
    return (
        [{"role": m.role, "text": m.text[:TRANSCRIPT_CHARS], "at": m.created_at} for m in kept],
        len(messages) > len(kept),
    )


def webhook_body(
    *,
    run_id: str,
    action: Any,
    fields: Mapping[str, Any],
    key: str,
    conversation_id: str | None,
    turn_id: str | None,
    messages: Sequence[Any],
    test: bool,
    now: datetime,
) -> bytes:
    said, truncated = transcript(messages)
    return json.dumps(
        {
            "type": EVENT_TYPE,
            "id": run_id,
            "action": action.name,
            "test": test,
            "idempotency_key": key,
            "occurred_at": now.astimezone(UTC).isoformat(),
            "agent": action.box_id,
            "conversation_id": conversation_id,
            "turn_id": turn_id,
            "fields": dict(fields),
            "transcript": said,
            "transcript_truncated": truncated,
        },
        sort_keys=True,
    ).encode()


def _retry_after(headers: Mapping[str, str]) -> float:
    raw = (headers.get("retry-after") or "").strip()
    try:
        return max(0.0, min(float(raw), MAX_RETRY_AFTER_S))
    except ValueError:
        return 1.0


async def deliver_webhook(
    url: str,
    body: bytes,
    *,
    secret: str,
    key: str,
    action_name: str,
    allow_local: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    resolve: Resolve | None = None,
    sleep: Sleep = asyncio.sleep,
    timeout_s: float = TIMEOUT_S,
    max_attempts: int = MAX_ATTEMPTS,
) -> Outcome:
    """POST `body` to `url`, signed, trying again as the module says. The
    address is checked on every attempt."""
    attempts = 0
    tried_429 = False
    error = "not sent"
    async with httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(timeout_s),
        limits=httpx.Limits(max_keepalive_connections=0),
    ) as client:
        waited = False
        while attempts < max_attempts:
            if attempts and not waited:
                await sleep(BACKOFF_S[min(attempts - 1, len(BACKOFF_S) - 1)])
            waited = False
            attempts += 1
            try:
                if resolve is None:
                    address = await alerts.check_addresses(url, allow_local=allow_local)
                else:
                    address = await alerts.check_addresses(
                        url, allow_local=allow_local, resolve=resolve
                    )
            except alerts.WebhookRefused as exc:
                return Outcome(False, attempts, error=f"refused: {exc}")
            except ConnectionError as exc:
                error = str(exc)
                continue
            pinned, host_header, sni = alerts.pinned_request(url, address)
            timestamp = int(time.time())
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "Flotta-Embed-Actions",
                "Host": host_header,
                SIGNATURE_HEADER: alerts.sign(secret, timestamp, body),
                IDEMPOTENCY_HEADER: key,
                ACTION_HEADER: action_name,
            }
            try:
                async with asyncio.timeout(timeout_s):
                    # Streamed, and read only as far as what is kept: an
                    # endpoint's answer can't fill the shared service's memory.
                    async with client.stream(
                        "POST",
                        pinned,
                        content=body,
                        headers=headers,
                        extensions={"sni_hostname": sni},
                    ) as response:
                        status = response.status_code
                        status_headers = response.headers
                        raw = bytearray()
                        async for chunk in response.aiter_bytes():
                            raw += chunk
                            if len(raw) >= RESULT_BYTES:
                                break
                        encoding = response.encoding or "utf-8"
            except (TimeoutError, httpx.TimeoutException):
                error = f"no answer within {timeout_s:g} s"
                continue
            except httpx.HTTPError as exc:
                error = f"could not be reached: {type(exc).__name__}"
                continue
            answer = bytes(raw[:RESULT_BYTES]).decode(encoding, errors="replace")[:RESULT_CHARS]
            if 200 <= status < 300:
                return Outcome(True, attempts, result=f"HTTP {status}: {answer}".rstrip(": "))
            if 300 <= status < 400:
                return Outcome(
                    False, attempts, error=f"HTTP {status}: a redirect, which is not followed"
                )
            if status == 429 and not tried_429:
                tried_429 = True
                error = "HTTP 429"
                await sleep(_retry_after(status_headers))
                waited = True
                # A 429 is tried once more, after its wait and no backoff besides.
                if attempts >= max_attempts:
                    max_attempts += 1
                continue
            if status >= 500:
                error = f"HTTP {status}"
                continue
            return Outcome(False, attempts, error=f"HTTP {status}: {answer}"[:500])
    return Outcome(False, attempts, error=error)


def _rpc(method: str, params: Mapping[str, Any] | None = None, *, id_: int | None) -> bytes:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if id_ is not None:
        message["id"] = id_
    if params is not None:
        message["params"] = dict(params)
    return json.dumps(message).encode()


def _rpc_answer(response: httpx.Response, id_: int) -> dict[str, Any] | None:
    """The JSON-RPC answer to `id_`, from a JSON body or a stream of events."""
    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
    candidates: list[Any] = []
    if kind == "text/event-stream":
        for line in response.text.splitlines():
            if line.startswith("data:"):
                try:
                    candidates.append(json.loads(line[5:].strip()))
                except ValueError:
                    continue
    else:
        try:
            candidates.append(response.json())
        except ValueError:
            return None
    for item in candidates:
        if (
            isinstance(item, dict)
            and item.get("id") == id_
            and ("result" in item or "error" in item)
        ):
            return item
    return None


def _content_text(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    parts = []
    for item in result.get("content") or []:
        if (
            isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ):
            parts.append(item["text"])
    return "\n".join(parts)


async def call_connector(
    base: str,
    server: str,
    tool: str,
    arguments: Mapping[str, Any],
    *,
    token: str,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
    timeout_s: float = TIMEOUT_S,
    max_attempts: int = MAX_ATTEMPTS,
) -> Outcome:
    """`tool` of `server`, through the gateway's `/mcp/<server>`, as the agent
    `token` names. The handshake is tried again; the call itself is sent once."""
    url = f"{base.rstrip('/')}/mcp/{server}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MCP_PROTOCOL,
    }
    attempts = 0
    async with httpx.AsyncClient(
        transport=transport, trust_env=False, follow_redirects=False, timeout=timeout_s
    ) as client:
        session: str | None = None
        while True:
            attempts += 1
            try:
                async with asyncio.timeout(timeout_s):
                    opened = await client.post(
                        url,
                        content=_rpc(
                            "initialize",
                            {
                                "protocolVersion": MCP_PROTOCOL,
                                "capabilities": {},
                                "clientInfo": {"name": "flotta-embed-actions", "version": "1"},
                            },
                            id_=1,
                        ),
                        headers=headers,
                    )
            except (TimeoutError, httpx.HTTPError) as exc:
                if attempts >= max_attempts:
                    return Outcome(False, attempts, error=f"the gateway: {type(exc).__name__}")
                await sleep(BACKOFF_S[min(attempts - 1, len(BACKOFF_S) - 1)])
                continue
            if opened.status_code >= 500 and attempts < max_attempts:
                await sleep(BACKOFF_S[min(attempts - 1, len(BACKOFF_S) - 1)])
                continue
            answer = _rpc_answer(opened, 1)
            if opened.status_code >= 400 or answer is None or "error" in answer:
                return Outcome(False, attempts, error=_refusal(opened, answer))
            session = opened.headers.get("mcp-session-id")
            break
        if session:
            headers["Mcp-Session-Id"] = session
        try:
            # Each with a deadline of its own: httpx's timeout is per read, and
            # an answer that keeps trickling in would never trip it.
            async with asyncio.timeout(timeout_s):
                await client.post(
                    url, content=_rpc("notifications/initialized", id_=None), headers=headers
                )
            async with asyncio.timeout(timeout_s):
                called = await client.post(
                    url,
                    content=_rpc("tools/call", {"name": tool, "arguments": dict(arguments)}, id_=2),
                    headers=headers,
                )
        except TimeoutError:
            # Not sent again: the vendor may have done it.
            return Outcome(False, attempts, error=f"no answer within {timeout_s:g} s")
        except httpx.HTTPError as exc:
            # Not sent again: the vendor may have done it.
            return Outcome(False, attempts, error=f"the gateway: {type(exc).__name__}")
    answer = _rpc_answer(called, 2)
    if called.status_code >= 400 or answer is None or "error" in answer:
        return Outcome(False, attempts, error=_refusal(called, answer))
    result = answer.get("result")
    text = _content_text(result)[:RESULT_CHARS]
    if isinstance(result, dict) and result.get("isError"):
        return Outcome(False, attempts, error=("the tool failed: " + text)[:500])
    return Outcome(True, attempts, result=text or "done")


def _refusal(response: httpx.Response, answer: Mapping[str, Any] | None) -> str:
    if answer is not None and isinstance(answer.get("error"), dict):
        message = answer["error"].get("message")
        if isinstance(message, str):
            return message[:500]
    return f"the gateway answered HTTP {response.status_code}"


# -- what the model is told ----------------------------------------------------------


def told(action: Any, outcome: str) -> str:
    """The tool result the model reads: whether it went through, never why in detail."""
    title = action.title
    return {
        "succeeded": f"Done: {title} went through. You may tell the visitor it was done.",
        "duplicate_succeeded": (
            f"Already done: {title} went through earlier in this conversation with these "
            "same details, so it was not sent again."
        ),
        "duplicate_running": (
            f"{title} with these details is already being sent. Do not call it again."
        ),
        "failed": (
            f"Not done: {title} did not go through. Tell the visitor it was not done, "
            "and do not say it was. Suggest they contact the business directly."
        ),
        "capped": (
            f"Not done: this assistant has made as many requests as it may for now, so "
            f"{title} was not sent. Tell the visitor it was not done."
        ),
        "unavailable": (
            f"Not done: {title} is not available right now. Tell the visitor it was not done."
        ),
    }[outcome]
