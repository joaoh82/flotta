"""Proposing what a person might say next (FLOTTA-282): the route.

`POST /api/boxes/{box}/next-steps` reads the turn the door recorded for the
caller, makes one model call through the gateway as the agent, and answers up
to three follow-ups. These run the real gateway over the stand-in upstream, so
"it is on the agent's usage" and "an agent over its budget gets none" are the
gateway's own answers and not a mock's.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from flotta import next_steps
from flotta.auth import (
    ROLES,
    SCOPE_BOX_CHAT,
    SCOPE_FLEET_READ,
    box_subject,
    mint,
    scopes_for_role,
)
from flotta.control import test_tenancy
from flotta.control.app import create_app
from flotta.control.test_tenancy import KEY, X, Y, _bearer, _ids, _uncatalogued, _unchecked
from flotta.gateway.app import create_gateway
from flotta.gateway.fake import FAKE_MODEL, FAKE_PRICE, FAKE_UPSTREAM_URL, FakeUpstream
from flotta.store import FleetStore

GATEWAY = "http://gateway.test"
EARLIER = datetime(2026, 1, 1, tzinfo=UTC)
ANA, BEN = "ana", "ben"


def _person(subject, role="client_user"):
    client = "acme" if role.startswith("client") else None
    claims = {"org": "agency-x", "subject": subject, **({"client": client} if client else {})}
    scopes = scopes_for_role(role, client=client)
    return _bearer(*scopes, **claims)


AS_ANA = _person(ANA)
AS_BEN = _person(BEN)
OWNER = _person("olivia", "owner")
VIEWER = _person("vera", "client_viewer")
SAID = "How do I reset my password?"
ANSWER = "Open Settings, then Security, and choose Reset."


class _Through(httpx.AsyncBaseTransport):
    """The control plane's calls, carried to the gateway app under test."""

    def __init__(self, gateway: TestClient) -> None:
        self.gateway = gateway
        self.sent: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        self.sent.append(request)
        assert str(request.url).startswith(f"{GATEWAY}/v1/")
        reply = await asyncio.to_thread(
            self.gateway.request,
            request.method,
            request.url.path,
            content=request.content,
            headers={k: v for k, v in request.headers.items() if k != "host"},
        )
        return httpx.Response(reply.status_code, content=reply.content)


@pytest.fixture(autouse=True)
def short_wait(monkeypatch):
    """A turn that is not there is waited for; here, not for three seconds a test."""
    monkeypatch.setattr(next_steps, "WAIT_S", 0.3)


@pytest.fixture
def fleet(tmp_path):
    path = test_tenancy.fleet.__wrapped__(tmp_path)
    with FleetStore(path) as store:
        store.refresh_prices([FAKE_PRICE], now=EARLIER)
        store.set_box_meta(
            _ids(path)[X],
            display_name="Front desk",
            description="Answers the shop's customers",
            instructions="Never mention the warehouse fire.",
        )
    return path


@pytest.fixture
def upstream():
    return FakeUpstream()


@pytest.fixture
def through(fleet, upstream, monkeypatch):
    monkeypatch.setenv("FLOTTA_GATEWAY_URL", GATEWAY)
    monkeypatch.setenv("FLOTTA_MODEL", FAKE_MODEL)
    env = {
        "FLOTTA_SIGNING_KEY": KEY,
        "FLOTTA_API_KEY": "fleet-provider-key",
        "FLOTTA_MODEL_BASE_URL": FAKE_UPSTREAM_URL,
        "FLOTTA_EUR_PER_USD": "0.5",
        "FLOTTA_MODELS": FAKE_MODEL,
    }
    gateway = create_gateway(store_factory=lambda: FleetStore(fleet), transport=upstream, env=env)
    with TestClient(gateway) as client:
        yield _Through(client)


@pytest.fixture
def api(fleet, through):
    app = create_app(
        store_factory=lambda: FleetStore(fleet),
        run_loop=False,
        background=False,
        signing_key=KEY,
        reachable=_unchecked,
        known_model=_uncatalogued,
        next_steps_transport=through,
    )
    with TestClient(app) as client:
        yield client


def _turn(fleet, said=SAID, answer=ANSWER, *, by=ANA, box=X, session="c-1", status="done"):
    """A turn the door recorded: opened with whose ticket said it, then ended."""
    with FleetStore(fleet) as store:
        run = store.open_chat_run(
            _ids(fleet)[box],
            said,
            input={"session_id": session, "by": by, "client": True, "stored_session_id": session},
        )
        if status != "running":
            store.finish_chat_run(run.id, run.box_id, status, output=answer)
        return run


def _ask(api, said=SAID, headers=AS_ANA, box=X):
    return api.post(f"/api/boxes/{box}/next-steps", json={"said": said}, headers=headers)


def _usage(fleet, box=X):
    """The agent's ledger rows; the gateway writes one after the reply."""
    deadline = time.monotonic() + 2
    while True:
        with FleetStore(fleet) as store:
            rows = store._conn.execute(
                "SELECT * FROM usage WHERE box_id = ?", (_ids(fleet)[box],)
            ).fetchall()
        if rows or time.monotonic() > deadline:
            return [dict(r) for r in rows]
        time.sleep(0.05)


# -- what is proposed ------------------------------------------------------------


def test_three_follow_ups_for_the_turn_the_person_just_had(api, fleet, upstream):
    _turn(fleet)

    answer = _ask(api)

    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "steps": ["Tell me more about that", "What should I do first?", "Can you give an example?"]
    }
    (call,) = upstream.requests
    sent = json.loads(call.content)
    assert sent["model"] == FAKE_MODEL and sent["stream"] is False
    assert sent["messages"][0]["content"].startswith(next_steps.MARK)
    told = sent["messages"][1]["content"]
    assert SAID in told and ANSWER in told
    assert "Front desk" in told and "Answers the shop's customers" in told


def test_the_agencys_instructions_are_never_part_of_the_call(api, fleet, upstream):
    _turn(fleet)

    _ask(api)

    assert "warehouse" not in upstream.requests[0].content.decode()


def test_the_call_is_the_agents_own_on_its_usage(api, fleet, through):
    _turn(fleet)

    _ask(api)

    (row,) = _usage(fleet)
    assert (row["org_id"], row["client_id"], row["model"]) == ("agency-x", "acme", FAKE_MODEL)
    assert row["tokens_in"] > 0 and row["cost_eur_nano"] > 0
    # As the agent, with a token that is good for a minute and names it alone.
    (call,) = through.sent
    assert call.headers["authorization"].startswith("Bearer flotta_")
    assert _usage(fleet, box=Y) == []


def test_earlier_turns_of_the_same_conversation_are_read_and_no_other(api, fleet, upstream):
    _turn(fleet, "What are your opening hours?", "Nine to five on weekdays.")
    _turn(fleet, "Do you deliver to Lund?", "Yes, twice a week.", session="c-other")
    _turn(fleet, "And Saturdays?", "Closed, I'm afraid.", by=BEN)
    _turn(fleet)

    assert _ask(api).json()["steps"]

    told = json.loads(upstream.requests[0].content)["messages"][1]["content"]
    assert told.index("opening hours") < told.index(SAID)
    assert "Lund" not in told, "another conversation of theirs"
    assert "Saturdays" not in told, "somebody else's turn"


def test_asking_again_for_the_same_turn_costs_nothing_more(api, fleet, upstream):
    _turn(fleet)

    first, second = _ask(api).json(), _ask(api).json()

    assert first == second and first["steps"]
    assert len(upstream.requests) == 1


def test_a_custom_agent_gets_them_too(api, fleet, upstream):
    with FleetStore(fleet) as store:
        store.set_org_custom_images("agency-x", True)
        box = store.create_box(
            "own", org="agency-x", client="acme", runtime="custom", image="ghcr.io/acme/agent:1"
        )
        store.update_box_status(box.id, "running", endpoint="fly://flotta-own/m1")
    _turn(fleet, box=box.name)

    assert len(_ask(api, box=box.name).json()["steps"]) == 3


# -- whose it is -----------------------------------------------------------------


def test_nobody_is_proposed_anything_from_another_persons_turn(api, fleet, upstream):
    _turn(fleet, by=BEN)

    for person in (AS_ANA, OWNER):
        answer = _ask(api, headers=person)
        assert answer.status_code == 200
        assert answer.json() == {"steps": [], "why": "no_turn"}
    assert upstream.requests == []


def test_another_agencys_agent_is_not_there(api, fleet, upstream):
    _turn(fleet, box=Y)

    assert _ask(api, box=Y).status_code == 404
    assert upstream.requests == []


def test_it_takes_someone_who_can_talk_to_the_agent(api, fleet, upstream):
    _turn(fleet)
    reader = _bearer(SCOPE_FLEET_READ, org="agency-x", client="acme", subject=ANA)

    assert _ask(api, headers=VIEWER).status_code == 403
    assert _ask(api, headers=reader).status_code == 403
    assert _ask(api, headers={}).status_code == 401
    assert upstream.requests == []


def test_an_agents_own_token_is_proposed_nothing_for_a_colleague(api, fleet, upstream):
    with FleetStore(fleet) as store:
        other = store.create_box("intake", org="agency-x", client="acme")
    _turn(fleet)
    token = mint(
        subject=box_subject(other.id),
        scopes={SCOPE_FLEET_READ, SCOPE_BOX_CHAT},
        key=KEY,
        org="agency-x",
        client="acme",
    )

    answer = _ask(api, headers={"Authorization": f"Bearer {token}"})

    assert answer.status_code == 404
    assert upstream.requests == []


def test_what_was_said_has_to_be_said(api):
    for body in ({}, {"said": ""}, {"said": "   "}, {"said": ["hello"]}):
        answer = api.post(f"/api/boxes/{X}/next-steps", json=body, headers=AS_ANA)
        assert answer.status_code == 422, body


# -- which turn ------------------------------------------------------------------


def test_a_turn_the_door_has_not_finished_recording_is_waited_for(
    api, fleet, upstream, monkeypatch
):
    monkeypatch.setattr(next_steps, "WAIT_S", 3.0)
    run = _turn(fleet, status="running")

    def finish():
        time.sleep(0.4)
        with FleetStore(fleet) as store:
            store.finish_chat_run(run.id, run.box_id, "done", output=ANSWER)

    late = threading.Thread(target=finish)
    late.start()
    try:
        answer = _ask(api)
    finally:
        late.join()

    assert len(answer.json()["steps"]) == 3


def test_a_turn_that_never_arrives_is_none_and_never_the_one_before(api, fleet, upstream):
    _turn(fleet, "What are your opening hours?", "Nine to five.")

    answer = _ask(api)  # the page's turn was never recorded: the agent was busy

    assert answer.json() == {"steps": [], "why": "no_turn"}
    assert upstream.requests == []


def test_a_turn_still_going_when_the_wait_ends_is_none(api, fleet, upstream):
    _turn(fleet, status="running")

    assert _ask(api).json() == {"steps": [], "why": "no_turn"}
    assert upstream.requests == []


@pytest.mark.parametrize(("status", "answer"), [("failed", None), ("done", "  ")])
def test_a_turn_with_no_answer_is_none(api, fleet, upstream, status, answer):
    _turn(fleet, status=status, answer=answer)

    assert _ask(api).json() == {"steps": [], "why": "no_answer"}
    assert upstream.requests == []


# -- the switch, the budget and the gateway ---------------------------------------


def _set(api, on, headers=OWNER, box=X):
    return api.put(f"/api/boxes/{box}/next-steps", json={"on": on}, headers=headers)


def test_an_agent_proposes_them_until_its_agency_turns_them_off(api, fleet, upstream):
    _turn(fleet)

    assert api.get(f"/api/boxes/{X}", headers=OWNER).json()["box"]["suggests_next_steps"] is True
    off = _set(api, False)
    quiet = _ask(api)

    assert off.status_code == 200 and off.json()["box"]["suggests_next_steps"] is False
    assert quiet.json() == {"steps": [], "why": "off"}
    assert upstream.requests == [], "off stops the cost, not only the suggestions"
    listed = api.get("/api/boxes", headers=OWNER).json()["boxes"]
    assert {b["name"]: b["suggests_next_steps"] for b in listed} == {X: False}

    assert _set(api, True).json()["box"]["suggests_next_steps"] is True
    assert len(_ask(api).json()["steps"]) == 3


def test_only_someone_who_can_change_the_agent_sets_the_switch(api, fleet):
    assert _set(api, False, headers=AS_ANA).status_code == 403
    assert _set(api, False, headers=VIEWER).status_code == 403
    assert _set(api, False, box=Y).status_code == 404
    for body in ({}, {"on": "no"}, {"on": 0}):
        answer = api.put(f"/api/boxes/{X}/next-steps", json=body, headers=OWNER)
        assert answer.status_code == 422, body
    with FleetStore(fleet) as store:
        assert store.suggests_next_steps(_ids(fleet)[X])


def test_turning_them_off_is_on_the_agents_timeline(api, fleet):
    _set(api, False)

    with FleetStore(fleet) as store:
        (event,) = [
            e for e in store.get_events("box", _ids(fleet)[X]) if e.type == "next_steps_set"
        ]
    assert event.payload == {"on": False, "by": "olivia"}


def test_an_agent_over_its_budget_gets_none(api, fleet, upstream):
    _turn(fleet)
    with FleetStore(fleet) as store:
        store.record_usage(
            _ids(fleet)[X],
            model=FAKE_MODEL,
            upstream="custom",
            tokens_in=1_000_000,
            tokens_out=0,
            idempotency_key="spent-already",
            eur_per_usd=Decimal("0.5"),
        )
        store.set_budget("agency-x", client="acme", period="day", limit_eur_nano=1, action="pause")

    assert _ask(api).json() == {"steps": [], "why": "budget"}
    assert upstream.requests == [], "refused by the gateway before anything went out"


def test_a_paused_agent_gets_none(api, fleet, upstream):
    _turn(fleet)
    with FleetStore(fleet) as store:
        store.update_box_status(_ids(fleet)[X], "stopped")
        store.update_box_status(_ids(fleet)[X], "paused")

    assert _ask(api).json() == {"steps": [], "why": "paused"}
    assert upstream.requests == []


def test_a_fleet_with_no_gateway_proposes_nothing(api, fleet, upstream, monkeypatch):
    monkeypatch.delenv("FLOTTA_GATEWAY_URL")
    _turn(fleet)

    assert _ask(api).json() == {"steps": [], "why": "no_gateway"}
    assert upstream.requests == []


@pytest.mark.parametrize(
    ("broken", "why"),
    [
        ({"status": 500}, "refused"),
        ({"unreachable": True}, "refused"),
    ],
)
def test_a_provider_that_fails_is_none_and_not_an_error(fleet, monkeypatch, broken, why):
    monkeypatch.setenv("FLOTTA_GATEWAY_URL", GATEWAY)
    monkeypatch.setenv("FLOTTA_MODEL", FAKE_MODEL)
    env = {
        "FLOTTA_SIGNING_KEY": KEY,
        "FLOTTA_API_KEY": "fleet-provider-key",
        "FLOTTA_MODEL_BASE_URL": FAKE_UPSTREAM_URL,
        "FLOTTA_EUR_PER_USD": "0.5",
        "FLOTTA_MODELS": FAKE_MODEL,
    }
    gateway = create_gateway(
        store_factory=lambda: FleetStore(fleet), transport=FakeUpstream(**broken), env=env
    )
    _turn(fleet)
    with TestClient(gateway) as carried:
        app = create_app(
            store_factory=lambda: FleetStore(fleet),
            run_loop=False,
            background=False,
            signing_key=KEY,
            reachable=_unchecked,
            known_model=_uncatalogued,
            next_steps_transport=_Through(carried),
        )
        with TestClient(app) as api:
            answer = _ask(api)

    assert answer.status_code == 200
    assert answer.json() == {"steps": [], "why": why}


def test_a_gateway_nobody_can_reach_is_none_and_not_an_error(fleet, monkeypatch):
    class Down(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ConnectError("no route to the gateway")

    monkeypatch.setenv("FLOTTA_GATEWAY_URL", GATEWAY)
    monkeypatch.setenv("FLOTTA_MODEL", FAKE_MODEL)
    _turn(fleet)
    app = create_app(
        store_factory=lambda: FleetStore(fleet),
        run_loop=False,
        background=False,
        signing_key=KEY,
        reachable=_unchecked,
        known_model=_uncatalogued,
        next_steps_transport=Down(),
    )
    with TestClient(app) as api:
        answer = _ask(api)

    assert answer.status_code == 200
    assert answer.json() == {"steps": [], "why": "unreachable"}


def test_an_owner_is_proposed_them_for_their_own_turn(api, fleet):
    """The agency's people talk to its agents too."""
    assert SCOPE_BOX_CHAT in ROLES["owner"]
    _turn(fleet, by="olivia")

    assert len(_ask(api, headers=OWNER).json()["steps"]) == 3
