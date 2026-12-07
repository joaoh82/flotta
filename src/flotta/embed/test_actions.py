"""An embed's actions (FLOTTA-296): the fields, the delivery, a visitor's turn.

No network: the agency's webhook and the connector's vendor are httpx mock
transports, a webhook's host resolves to a made-up public address, and the
model is scripted through the stand-in gateway of `test_runtime`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
import pytest

from flotta import alerts
from flotta.embed import actions as act
from flotta.embed.runtime import GUARDRAIL_WITH_ACTIONS, rules_said, run_action
from flotta.embed.test_runtime import ENV, SITE, Harness, Search, _fleet, _go, _key
from flotta.gateway.fake import FakeUpstream
from flotta.sealed import seal
from flotta.store import FleetStore

PUBLIC = "93.184.216.34"
HOOK = "https://hooks.agency.example/flotta"
SECRET = "whsec_a-secret-for-these-tests"
SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean", "description": "Whether the candidate passed."},
        "summary": {"type": "string", "maxLength": 500},
        "score": {"type": "integer", "minimum": 0, "maximum": 10},
    },
    "required": ["passed", "summary", "score"],
}


async def _public(host: str, port: int) -> list[str]:
    return [PUBLIC]


async def _private(host: str, port: int) -> list[str]:
    return ["10.0.0.7"]


async def _no_wait(seconds: float) -> None:
    return None


class Hook:
    """The agency's endpoint: answers each POST with the next status given."""

    def __init__(self, *statuses: int | type[Exception], headers: dict[str, str] | None = None):
        self.statuses = list(statuses) or [200]
        self.headers = headers or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(status, type):
            raise status("no answer")
        headers = dict(self.headers)
        if 300 <= status < 400:
            headers["location"] = "http://10.0.0.7/internal"
        return httpx.Response(status, headers=headers, text="ok" if status < 300 else "no")

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def _webhook_action(path, box_id: str, *, name: str = "handoff_candidate", enabled: bool = True):
    with FleetStore(path) as store:
        action = store.create_embed_action(
            box_id,
            name=name,
            title="Hand off the candidate",
            description="When a screening interview is over, send the result to the ATS.",
            schema=act.checked_schema(SCHEMA),
            target_kind="webhook",
            url=HOOK,
            enabled=enabled,
            limit=15,
        )
        sealed = seal(SECRET, context=act.secret_context(box_id, action.id), env=ENV)
        store.set_embed_action_secret(box_id, name, sealed)
        found = store.embed_action(box_id, name)
    assert found is not None
    return found


# -- the fields -----------------------------------------------------------------------


def test_an_action_collects_plain_fields_and_nothing_it_would_fetch():
    kept = act.checked_schema(SCHEMA)
    assert kept["additionalProperties"] is False
    assert kept["required"] == ["passed", "summary", "score"]
    for bad in (
        {"type": "object", "properties": {"x": {"$ref": "https://evil.example/schema"}}},
        {"type": "object", "properties": {"x": {"type": "object"}}},
        {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["y"]},
        {"type": "object", "additionalProperties": True},
        {"type": "array"},
        {"type": "object", "$defs": {}},
        {"type": "object", "properties": {"bad name": {"type": "string"}}},
    ):
        with pytest.raises(act.InvalidAction):
            act.checked_schema(bad)


def test_the_models_arguments_are_checked_against_the_fields():
    schema = act.checked_schema(SCHEMA)
    good = {"passed": True, "summary": "Strong.", "score": 8}
    assert act.checked_arguments(schema, good) == good
    for bad, why in (
        ({"passed": True, "summary": "x"}, "score is needed"),
        ({**good, "salary": 1}, "salary isn't one of"),
        ({**good, "score": "8"}, "score should be a integer"),
        ({**good, "score": 11}, "at most 10"),
        ({**good, "passed": "yes"}, "passed should be a boolean"),
    ):
        with pytest.raises(act.InvalidArguments, match=why):
            act.checked_arguments(schema, bad)


def test_an_action_name_is_a_tool_name_and_never_the_searchs():
    assert act.checked_name("handoff_candidate") == "handoff_candidate"
    for bad in ("search_knowledge", "Handoff", "x", "has-dash", "1st"):
        with pytest.raises(act.InvalidAction):
            act.checked_name(bad)


# -- delivering a webhook ----------------------------------------------------------------


def _deliver(hook: Hook, *, resolve=_public, url: str = HOOK, key: str = "eak-1"):
    return asyncio.run(
        act.deliver_webhook(
            url,
            b'{"hello": "world"}',
            secret=SECRET,
            key=key,
            action_name="handoff_candidate",
            transport=hook.transport(),
            resolve=resolve,
            sleep=_no_wait,
        )
    )


def test_a_delivery_is_signed_as_alerts_are_and_goes_to_the_checked_address():
    hook = Hook(200)
    outcome = _deliver(hook)
    assert outcome.ok and outcome.attempts == 1
    sent = hook.requests[0]
    assert sent.url.host == PUBLIC
    assert sent.headers["host"] == "hooks.agency.example"
    assert alerts.verify_signature(SECRET, sent.headers[act.SIGNATURE_HEADER], sent.content)
    assert sent.headers[act.IDEMPOTENCY_HEADER] == "eak-1"
    assert sent.headers[act.ACTION_HEADER] == "handoff_candidate"


def test_a_host_that_resolves_to_a_private_address_is_never_called():
    hook = Hook(200)
    outcome = _deliver(hook, resolve=_private)
    assert not outcome.ok and "isn't public" in (outcome.error or "")
    assert hook.requests == []
    with pytest.raises(act.InvalidAction):
        act.checked_url("https://10.0.0.7/hook", allow_local=False)
    with pytest.raises(act.InvalidAction):
        act.checked_url("http://hooks.agency.example/hook", allow_local=False)


def test_a_redirect_is_not_followed_anywhere():
    hook = Hook(302)
    outcome = _deliver(hook)
    assert not outcome.ok and "redirect" in (outcome.error or "")
    assert len(hook.requests) == 1


def test_a_timeout_or_5xx_is_tried_again_with_the_same_key():
    hook = Hook(httpx.ReadTimeout, 503, 200)
    outcome = _deliver(hook)
    assert outcome.ok and outcome.attempts == 3
    keys = {r.headers[act.IDEMPOTENCY_HEADER] for r in hook.requests}
    assert keys == {"eak-1"} and len(hook.requests) == 3


def test_a_4xx_is_final_and_a_429_is_tried_once_more():
    hook = Hook(400)
    outcome = _deliver(hook)
    assert not outcome.ok and outcome.attempts == 1 and len(hook.requests) == 1
    hook = Hook(429, 429, 200, headers={"retry-after": "1"})
    outcome = _deliver(hook)
    assert not outcome.ok and len(hook.requests) == 2
    hook = Hook(429, 200, headers={"retry-after": "1"})
    assert _deliver(hook).ok


def test_attempts_stop_at_three():
    hook = Hook(500)
    outcome = _deliver(hook)
    assert not outcome.ok and outcome.attempts == act.MAX_ATTEMPTS
    assert len(hook.requests) == act.MAX_ATTEMPTS


# -- a visitor's turn ------------------------------------------------------------------


def _chunk(delta: dict[str, Any]) -> str:
    return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}) + "\n\n"


def _model(sent: list[dict[str, Any]], *, call: str = "handoff_candidate", args: Any = None):
    """A model that calls `call` once, then answers with what the tool said."""
    args = {"passed": True, "summary": "Strong on SQL.", "score": 8} if args is None else args

    def gateway(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        said_by_tools = [m for m in body["messages"] if m.get("role") == "tool"]
        if said_by_tools or body.get("tool_choice") == "none":
            text = _chunk({"content": "Thanks, all done here."})
        else:
            text = _chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "c1",
                            "type": "function",
                            "function": {"name": call, "arguments": json.dumps(args)},
                        }
                    ]
                }
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(text + "data: [DONE]\n\n").encode(),
        )

    return httpx.MockTransport(gateway)


def _turns(path, box_id, messages, *, sent, hook, **model):
    async def go():
        harness = Harness(
            path,
            FakeUpstream(),
            Search({}),
            transport=_model(sent, **model),
            action_transport=hook.transport(),
            resolve=_public,
        )
        async with harness.running() as h:
            h.runtime._sleep = _no_wait
            session = await h.open(_key(path, box_id))
            answers = []
            for message in messages:
                answers.append(await h.turn(session, message))
            return session, answers

    return _go(go())


def test_a_screened_candidate_is_handed_off_once_with_the_conversation(tmp_path, caplog):
    """The recruitment example: a passing interview ends in one webhook that
    carries the conversation and the fields; the same handoff asked for again
    is not delivered twice; the secret is nowhere but the signature."""
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "fleet.db"
    ids = _fleet(path)
    _webhook_action(path, ids["support"])
    hook = Hook(200)
    sent: list[dict[str, Any]] = []
    session, answers = _turns(
        path,
        ids["support"],
        ["I have five years of SQL.", "Did you send it?"],
        sent=sent,
        hook=hook,
    )
    (first, events), (second, again) = answers
    assert first.status_code == 200 and second.status_code == 200

    # One delivery, signed, with the fields and what was said.
    assert len(hook.requests) == 1
    request = hook.requests[0]
    assert alerts.verify_signature(SECRET, request.headers[act.SIGNATURE_HEADER], request.content)
    body = json.loads(request.content)
    assert body["action"] == "handoff_candidate" and body["test"] is False
    assert body["fields"] == {"passed": True, "summary": "Strong on SQL.", "score": 8}
    assert body["conversation_id"] == session["conversation_id"]
    assert body["transcript"][0] == {
        "role": "visitor",
        "text": "I have five years of SQL.",
        "at": body["transcript"][0]["at"],
    }
    assert body["idempotency_key"] == request.headers[act.IDEMPOTENCY_HEADER]

    # The model offered the action, with Flotta's rules for actions, and read the result.
    assert [t["function"]["name"] for t in sent[0]["tools"]] == [
        "search_knowledge",
        "handoff_candidate",
    ]
    assert sent[0]["messages"][0]["content"].endswith(GUARDRAIL_WITH_ACTIONS)
    told = [m["content"] for m in sent[1]["messages"] if m["role"] == "tool"]
    assert told == [act.told(_action(path, ids["support"]), "succeeded")]
    assert {
        "event": "action",
        "name": "handoff_candidate",
        "title": "Hand off the candidate",
        "status": "succeeded",
    } in events

    # The second turn's same handoff was not sent again, and the model heard why.
    told_again = [m["content"] for m in sent[3]["messages"] if m["role"] == "tool"]
    assert told_again[-1].startswith("Already done")

    # The audit log: one delivery, no secret anywhere.
    with FleetStore(path) as store:
        runs = store.embed_action_runs(ids["support"])
    assert [(r.status, r.attempts, r.test) for r in runs] == [("succeeded", 1, False)]
    assert runs[0].conversation_id == session["conversation_id"]
    assert runs[0].request["fields"]["score"] == 8
    everything = json.dumps([r.request for r in runs]) + json.dumps(sent) + caplog.text
    everything += json.dumps(events) + json.dumps(again)
    assert SECRET not in everything


def test_a_later_turn_reads_what_an_earlier_turn_did(tmp_path):
    """Found live: the agent booked a visit, and on the visitor's "yes,
    please" a turn later it read only its own words, trusted nothing but a
    tool's answer, and booked it again. Each past turn's reply now ends with
    Flotta's record of the actions it ran."""
    path = tmp_path / "fleet.db"
    ids = _fleet(path)
    _webhook_action(path, ids["support"])
    hook = Hook(200)
    sent: list[dict[str, Any]] = []
    _turns(
        path, ids["support"], ["I have five years of SQL.", "Yes, please."], sent=sent, hook=hook
    )
    # The second turn's first model call: the first turn's reply, with its record.
    replies = [m["content"] for m in sent[2]["messages"] if m["role"] == "assistant"]
    assert replies == [
        "Thanks, all done here.\n\n"
        "[Flotta's record of this turn's actions: handoff_candidate went through.]"
    ]
    assert sent[2]["messages"][-1] == {"role": "user", "content": "Yes, please."}
    assert "Never repeat an action" in " ".join(rules_said(actions=True))


def _action(path, box_id, name="handoff_candidate"):
    with FleetStore(path) as store:
        return store.embed_action(box_id, name)


def test_a_disabled_action_is_not_offered_and_one_not_on_this_embed_never_runs(tmp_path):
    path = tmp_path / "fleet.db"
    ids = _fleet(path)
    _webhook_action(path, ids["support"], enabled=False)
    _webhook_action(path, ids["sales"])  # another embed's: never this one's
    hook = Hook(200)
    sent: list[dict[str, Any]] = []
    _turns(path, ids["support"], ["Hello"], sent=sent, hook=hook)
    assert [t["function"]["name"] for t in sent[0]["tools"]] == ["search_knowledge"]
    told = [m["content"] for m in sent[1]["messages"] if m["role"] == "tool"]
    assert told == ["handoff_candidate is not a tool you have. Answer without it."]
    assert hook.requests == []
    with FleetStore(path) as store:
        assert store.embed_action_runs(ids["support"]) == []


def test_bad_arguments_go_back_to_the_model_and_nothing_is_sent(tmp_path):
    path = tmp_path / "fleet.db"
    ids = _fleet(path)
    _webhook_action(path, ids["support"])
    hook = Hook(200)
    sent: list[dict[str, Any]] = []
    _turns(path, ids["support"], ["Hi"], sent=sent, hook=hook, args={"passed": True})
    told = [m["content"] for m in sent[1]["messages"] if m["role"] == "tool"]
    assert told[0].startswith("Not done: summary is needed")
    assert hook.requests == []


def test_a_failed_delivery_is_never_reported_as_done(tmp_path):
    path = tmp_path / "fleet.db"
    ids = _fleet(path)
    _webhook_action(path, ids["support"])
    hook = Hook(500)
    sent: list[dict[str, Any]] = []
    _turns(path, ids["support"], ["Hi"], sent=sent, hook=hook)
    told = [m["content"] for m in sent[1]["messages"] if m["role"] == "tool"]
    assert told[0].startswith("Not done") and "HTTP" not in told[0] and HOOK not in told[0]
    with FleetStore(path) as store:
        (run,) = store.embed_action_runs(ids["support"])
    assert (run.status, run.attempts, run.error) == ("failed", 3, "HTTP 500")


# -- the caps --------------------------------------------------------------------------


def test_the_caps_hold_across_two_instances_and_a_capped_call_sends_nothing(tmp_path):
    path = tmp_path / "fleet.db"
    ids = _fleet(path)
    action = _webhook_action(path, ids["support"])
    one, two = FleetStore(path), FleetStore(path)
    try:
        conversation = one.open_embed_conversation(
            ids["support"], visitor_id="visitor-0123456789ab", origin=SITE
        )
        outcomes = []
        for n, store in enumerate((one, two, one)):
            _, outcome = store.begin_embed_action_run(
                action,
                idempotency_key=f"k{n}",
                request={},
                conversation_id=conversation.id,
                per_conversation=2,
                per_day=200,
            )
            outcomes.append(outcome)
        assert outcomes == ["new", "new", "capped"]
        # The day's cap counts every conversation of the embed: the two that
        # went out, not the refusal.
        other = two.open_embed_conversation(
            ids["support"], visitor_id="visitor-another-one", origin=SITE
        )
        _, outcome = two.begin_embed_action_run(
            action, idempotency_key="k9", request={}, conversation_id=other.id, per_day=2
        )
        assert outcome == "capped"
        # A test counts against neither.
        _, outcome = one.begin_embed_action_run(
            action, idempotency_key="t", request={}, test=True, per_conversation=0, per_day=0
        )
        assert outcome == "new"
    finally:
        one.close()
        two.close()

    hook = Hook(200)
    outcome, run = asyncio.run(
        run_action(
            _in_store(path),
            action,
            {"passed": True, "summary": "x", "score": 1},
            key="k-capped",
            conversation_id=conversation.id,
            turn_id=None,
            messages=[],
            test=False,
            per_conversation=2,
            per_day=200,
            signing_key="unused",
            env=ENV,
            transport=hook.transport(),
            resolve=_public,
            sleep=_no_wait,
        )
    )
    assert outcome == "capped" and hook.requests == []
    assert run.status == "failed" and run.error.startswith("capped")


def _in_store(path):
    async def in_store(work):
        def run():
            with FleetStore(path) as store:
                return work(store)

        return await asyncio.to_thread(run)

    return in_store


# -- a connector's write tool, through the gateway ------------------------------------------


VENDOR_TOKEN = "vendor-access-token-never-shown"


class Vendor:
    """A library connector's MCP server: answers the handshake and one tool."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.auth: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.auth.append(request.headers.get("authorization", ""))
        message = json.loads(request.content)
        method = message.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "s-1"},
                json={"jsonrpc": "2.0", "id": message["id"], "result": {"capabilities": {}}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/call":
            self.calls.append(message["params"])
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"content": [{"type": "text", "text": "record rec123 created"}]},
                },
            )
        return httpx.Response(400)


def _connector_fleet(
    path, *, grant_tools=("create_records_for_table",), ask_first=False, connect=True
):
    from flotta.mcp import connection_context
    from flotta.mcp_library import catalogue_entry, entry

    item = entry("airtable")
    assert item is not None
    spec = catalogue_entry(item, {})
    env = {**ENV, "FLOTTA_MCP_SERVERS": json.dumps([spec])}
    ids = _fleet(path)
    with FleetStore(path) as store:
        if connect:
            sealed = seal(
                json.dumps({"kind": "oauth", "access_token": VENDOR_TOKEN}),
                context=connection_context("agency-x", "airtable"),
                env=env,
            )
            store.set_mcp_connection(
                "agency-x",
                "airtable",
                kind="oauth",
                credential=sealed,
                by="test",
                server_url=spec["url"],
            )
        if grant_tools is not None:
            store.set_box_mcp_grants(
                ids["support"], [("airtable", json.dumps(list(grant_tools)), ask_first)]
            )
    return ids, env


def test_a_granted_write_tool_runs_through_the_gateway_and_its_token_stays_there(tmp_path, caplog):
    from flotta.gateway.app import create_gateway

    caplog.set_level(logging.DEBUG)
    path = tmp_path / "fleet.db"
    ids, env = _connector_fleet(path)
    vendor = Vendor()
    with FleetStore(path) as store:
        action = store.create_embed_action(
            ids["support"],
            name="add_lead",
            title="Add the lead",
            description="Add a qualified lead to the CRM base.",
            schema=act.checked_schema(
                {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
            ),
            target_kind="connector",
            server="airtable",
            tool="create_records_for_table",
            limit=15,
        )
        assert (
            act.connector_problem(
                store, store.get_box(ids["support"]), "airtable", "create_records_for_table", env
            )
            is None
        )
    gateway = create_gateway(
        store_factory=lambda: FleetStore(path), env=env, mcp_transport=httpx.MockTransport(vendor)
    )

    async def go():
        async with gateway.router.lifespan_context(gateway):
            return await run_action(
                _in_store(path),
                action,
                {"name": "Ada"},
                key="eak-c1",
                conversation_id=None,
                turn_id=None,
                messages=[],
                test=True,
                per_conversation=None,
                per_day=None,
                signing_key=ENV["FLOTTA_SIGNING_KEY"],
                env=env,
                transport=httpx.ASGITransport(app=gateway),
            )

    outcome, run = asyncio.run(go())
    assert outcome == "succeeded", run.error
    assert vendor.calls == [{"name": "create_records_for_table", "arguments": {"name": "Ada"}}]
    assert set(vendor.auth) == {f"Bearer {VENDOR_TOKEN}"}
    assert run.result == "record rec123 created"
    with FleetStore(path) as store:
        recorded = [(c.tool, c.status) for c in store.mcp_calls(ids["support"])]
    assert recorded == [("create_records_for_table", "ok")]
    shown = json.dumps(act.run_json(run)) + act.told(action, outcome) + caplog.text
    assert VENDOR_TOKEN not in shown


@pytest.mark.parametrize(
    ("setup", "tool", "why"),
    [
        ({}, "list_records_for_table", "only reads"),
        ({"grant_tools": None}, "create_records_for_table", "isn't granted"),
        ({"grant_tools": ("list_records_for_table",)}, "create_records_for_table", "isn't one of"),
        ({"ask_first": True}, "create_records_for_table", "nobody to ask"),
        ({"connect": False}, "create_records_for_table", "isn't connected"),
    ],
)
def test_a_connector_action_needs_a_granted_write_tool_on_a_working_connection(
    tmp_path, setup, tool, why
):
    path = tmp_path / "fleet.db"
    ids, env = _connector_fleet(path, **setup)
    with FleetStore(path) as store:
        box = store.get_box(ids["support"])
        problem = act.connector_problem(store, box, "airtable", tool, env)
    assert problem is not None and why in problem


# -- review fixes ------------------------------------------------------------------------


def test_a_sample_for_a_test_call_fits_the_schema():
    schema = act.checked_schema(
        {
            "type": "object",
            "properties": {
                "country_code": {"type": "string", "maxLength": 2},
                "summary": {"type": "string", "minLength": 20},
                "tags": {"type": "array", "items": {"type": "string"}, "minItems": 2},
                "rating": {"type": "integer", "minimum": 0.5, "maximum": 3},
                "debt": {"type": "number", "maximum": -3},
                "level": {"type": "integer", "maximum": -2},
            },
        }
    )
    fields = act.sample_fields(schema)
    assert act.checked_arguments(schema, fields) == fields
    assert fields["rating"] == 1 and fields["debt"] == -3 and fields["level"] == -2


def test_a_429_waits_its_retry_after_and_no_backoff_besides():
    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    hook = Hook(429, 200, headers={"retry-after": "1"})
    outcome = asyncio.run(
        act.deliver_webhook(
            HOOK,
            b"{}",
            secret=SECRET,
            key="eak-1",
            action_name="a",
            transport=hook.transport(),
            resolve=_public,
            sleep=record,
        )
    )
    assert outcome.ok and waits == [1.0]


def test_only_the_start_of_an_endpoints_answer_is_read():
    sent = {"bytes": 0}

    async def endless():
        while sent["bytes"] < 50_000_000:
            sent["bytes"] += 65_536
            yield b"x" * 65_536

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=endless())

    outcome = asyncio.run(
        act.deliver_webhook(
            HOOK,
            b"{}",
            secret=SECRET,
            key="eak-1",
            action_name="a",
            transport=httpx.MockTransport(handler),
            resolve=_public,
            sleep=_no_wait,
        )
    )
    assert outcome.ok and len(outcome.result or "") <= act.RESULT_CHARS + 20
    assert sent["bytes"] < 1_000_000


def test_a_connector_answer_that_never_ends_is_given_up_on():
    async def trickle():
        while True:
            await asyncio.sleep(0.05)
            yield b": still working\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if message.get("method") == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})
        if message.get("method") == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=trickle())

    async def go():
        async with asyncio.timeout(5):
            return await act.call_connector(
                "http://gateway",
                "airtable",
                "create_records_for_table",
                {},
                token="t",
                transport=httpx.MockTransport(handler),
                sleep=_no_wait,
                timeout_s=0.3,
            )

    outcome = asyncio.run(go())
    assert not outcome.ok and "no answer within" in (outcome.error or "")


def test_a_run_its_turn_could_not_finish_is_ended_not_left_running(tmp_path):
    """A visitor who hangs up mid-delivery: the run is `failed`, so the same
    handoff is not blocked for the rest of the conversation."""
    path = tmp_path / "fleet.db"
    ids = _fleet(path)
    action = _webhook_action(path, ids["support"])
    with FleetStore(path) as store:
        conversation = store.open_embed_conversation(
            ids["support"], visitor_id="visitor-0123456789ab", origin=SITE
        )
    fields = {"passed": True, "summary": "x", "score": 1}

    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3600)
        raise AssertionError("never answered")

    async def go():
        task = asyncio.create_task(
            run_action(
                _in_store(path),
                action,
                fields,
                key="eak-hang",
                conversation_id=conversation.id,
                turn_id=None,
                messages=[],
                test=False,
                per_conversation=20,
                per_day=200,
                signing_key="k",
                env=ENV,
                transport=httpx.MockTransport(hang),
                resolve=_public,
                sleep=_no_wait,
            )
        )
        for _ in range(200):
            await asyncio.sleep(0.01)
            with FleetStore(path) as store:
                if store.embed_action_runs(ids["support"]):
                    break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    with FleetStore(path) as store:
        (run,) = store.embed_action_runs(ids["support"])
        assert (run.status, run.error.startswith("interrupted")) == ("failed", True)
        _, outcome = store.begin_embed_action_run(
            action, idempotency_key="eak-hang", request={}, conversation_id=conversation.id
        )
    assert outcome == "new"


def test_delivery_allows_a_local_target_where_making_the_action_did(tmp_path):
    """A keyless laptop accepts a local URL when the action is made; its
    delivery must not then refuse it."""
    path = tmp_path / "fleet.db"
    ids = _fleet(path)
    with FleetStore(path) as store:
        action = store.create_embed_action(
            ids["support"],
            name="local_hook",
            title="Local",
            description="A laptop's hook.",
            schema=act.checked_schema({"type": "object", "properties": {}}),
            target_kind="webhook",
            url="http://127.0.0.1:9000/hook",
            limit=15,
        )
    assert "FLOTTA_ALLOW_LOCAL_WEBHOOKS" not in ENV
    sealed = seal(SECRET, context=act.secret_context(ids["support"], action.id), env=ENV)
    with FleetStore(path) as store:
        store.set_embed_action_secret(ids["support"], "local_hook", sealed)
        action = store.embed_action(ids["support"], "local_hook")

    async def local(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    hook = Hook(200)
    outcome, run = asyncio.run(
        run_action(
            _in_store(path),
            action,
            {},
            key="eak-local",
            conversation_id=None,
            turn_id=None,
            messages=[],
            test=True,
            per_conversation=None,
            per_day=None,
            signing_key="",
            env=ENV,
            transport=hook.transport(),
            resolve=local,
            sleep=_no_wait,
        )
    )
    assert outcome == "succeeded", run.error
