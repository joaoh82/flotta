"""What a ticket opens once the socket is up (FLOTTA-123, FLOTTA-126).

The guard that matters is the first one, and it runs everything real but the
machine: the control plane, its store, the door and a stand-in for Hermes.
**The agency says something private, and a client's person, on the same agent,
can neither read it nor resume it.** The rest is what that rests on: a ticket that
says nothing is the narrow one, and a frame that isn't a conversation's never
reaches the box.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from flotta import client_words, provision
from flotta.auth import SCOPE_BOX_CHAT, SCOPE_FLEET_ROUTE, mint, verify_ticket
from flotta.backends.standin import build_app
from flotta.control.app import create_app
from flotta.door.app import BoxUnavailable, ControlPlane, create_door
from flotta.door.conversation import (
    METHOD_REFUSED,
    SESSION_NOT_FOUND,
    UNAVAILABLE,
    WAITING_EVENT,
    ConversationGate,
    latest_of_the_agency,
)
from flotta.store import FleetStore

KEY = "k" * 64
WEB_APP = "https://app.flotta.dev"
HOST = "support--acme--agency.flotta.dev"
_OPERATOR_SCOPES = {"fleet:read", "fleet:write", "org:admin", "box:chat"}
OPERATOR = {"Authorization": f"Bearer {mint(subject='operator', scopes=_OPERATOR_SCOPES, key=KEY)}"}


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def standin(tmp_path):
    """A stand-in for `hermes serve`, on a real port."""
    from aiohttp import web

    loop = asyncio.new_event_loop()
    runner = web.AppRunner(build_app(name="support", home=tmp_path / "box", credentials=None))
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, "127.0.0.1", 0)
    loop.run_until_complete(site.start())
    port = site._server.sockets[0].getsockname()[1]
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)


@pytest.fixture
def fleet(tmp_path, monkeypatch, standin):
    """An agency with one client and one agent, and its people's tokens."""
    path = tmp_path / "fleet.db"
    monkeypatch.setenv("FLOTTA_DOOR_ORIGINS", WEB_APP)
    monkeypatch.setattr(
        provision,
        "wake_box",
        lambda box_id, *, store, reason: {
            "box_id": box_id,
            "status": "running",
            "was_asleep": False,
        },
    )
    control = create_app(
        store_factory=lambda: FleetStore(path), run_loop=False, background=False, signing_key=KEY
    )
    tokens: dict[str, str] = {}
    with TestClient(control) as api:
        assert api.post(
            "/api/orgs", json={"id": "agency", "name": "Agency"}, headers=OPERATOR
        ).is_success
        assert api.post(
            "/api/orgs/agency/clients", json={"id": "acme", "name": "Acme"}, headers=OPERATOR
        ).is_success
        tokens["owner"] = api.post(
            "/api/orgs/agency/tokens",
            json={"subject": "owner", "role": "owner"},
            headers=OPERATOR,
        ).json()["token"]
        for person, role in (("ana", "client_user"), ("bo", "client_user")):
            tokens[person] = api.post(
                "/api/orgs/agency/tokens",
                json={"subject": person, "role": role, "client": "acme"},
                headers=_bearer(tokens["owner"]),
            ).json()["token"]

    with FleetStore(path) as store:
        box = store.create_box("support", org="agency", client="acme")
        store.update_box_status(box.id, "running", endpoint="fly://flotta-support/m1")

    class InProcess(ControlPlane):
        """The real client; the box it hands back is the stand-in."""

        async def wake(self, name, *, box_id=None, timeout_s=None):
            target = await super().wake(name, box_id=box_id, timeout_s=timeout_s)
            return dataclasses.replace(target, host="127.0.0.1", port=standin)

    plane = InProcess(
        base_url="http://control",
        token=mint(subject="door", scopes={SCOPE_FLEET_ROUTE}, key=KEY),
        transport=httpx.ASGITransport(app=control),
    )
    door = create_door(control=plane, signing_key=KEY, domain="flotta.dev")
    with TestClient(control) as api, TestClient(door) as front:
        yield {"api": api, "door": front, "tokens": tokens, "box": box.id, "path": path}


class Talk:
    """One person's socket through the door, with what they'd have from a ticket."""

    def __init__(self, fleet, person):
        minted = fleet["api"].post(
            f"/api/boxes/{fleet['box']}/ticket", headers=_bearer(fleet["tokens"][person])
        )
        assert minted.is_success, minted.text
        self.fleet, self.protocols, self.ticket = fleet, minted.json()["protocols"], minted.json()
        self.next_id = 0

    def __enter__(self):
        self.manager = self.fleet["door"].websocket_connect(
            "/api/ws", headers={"Host": HOST, "Origin": WEB_APP}, subprotocols=self.protocols
        )
        self.socket = self.manager.__enter__()
        assert "gateway.ready" in self.socket.receive_text()
        return self

    def __exit__(self, *exc):
        return self.manager.__exit__(*exc)

    def rpc(self, method, **params):
        self.next_id += 1
        self.socket.send_text(
            json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        )
        while True:
            frame = json.loads(self.socket.receive_text())
            if frame.get("id") == self.next_id:
                return frame

    def say(self, text):
        """Open the latest conversation, or a new one, and say `text` in it."""
        latest = self.rpc("session.most_recent")["result"]["session_id"]
        opened = self.rpc("session.resume", session_id=latest) if latest else None
        live = (opened or self.rpc("session.create"))["result"]["session_id"]
        assert "result" in self.rpc("prompt.submit", session_id=live, text=text)
        return latest, live


def _said(frame):
    return [line.get("text") for line in frame["result"]["messages"]]


def test_a_client_cannot_read_or_resume_what_the_agency_said(fleet):
    """The review's regression, on one agent, in order."""
    with Talk(fleet, "owner") as owner:
        owner.say("our private plan for this client")
        stored = owner.rpc("session.most_recent")["result"]["session_id"]
        assert stored

    with Talk(fleet, "ana") as ana:
        assert ana.rpc("session.most_recent")["result"]["session_id"] is None
        refused = ana.rpc("session.resume", session_id=stored)
        assert refused["error"]["code"] == SESSION_NOT_FOUND
        assert not ana.rpc("session.create")["result"].get("messages")


def test_a_clients_people_share_their_conversation_and_the_agency_keeps_its_own(fleet):
    """What Josh decided: colleagues at a client share one. The agency's next
    message goes in its own conversation, not the one the client is reading."""
    with Talk(fleet, "owner") as owner:
        owner.say("agency test")
    with Talk(fleet, "ana") as ana:
        ana.say("hello from ana")
    with Talk(fleet, "bo") as bo:
        latest = bo.rpc("session.most_recent")["result"]["session_id"]
        said = _said(bo.rpc("session.resume", session_id=latest))
        assert "hello from ana" in said and "agency test" not in said
    with Talk(fleet, "owner") as owner:
        latest = owner.rpc("session.most_recent")["result"]["session_id"]
        said = _said(owner.rpc("session.resume", session_id=latest))
        assert "agency test" in said and "hello from ana" not in said


def test_starting_over_stays_the_clients(fleet):
    with Talk(fleet, "ana") as ana:
        ana.say("first")
        first = ana.rpc("session.most_recent")["result"]["session_id"]
        live = ana.rpc("session.create")["result"]["session_id"]
        ana.rpc("prompt.submit", session_id=live, text="second")
        latest = ana.rpc("session.most_recent")["result"]["session_id"]
        assert latest != first
        assert "second" in _said(ana.rpc("session.resume", session_id=latest))
        assert "first" in _said(ana.rpc("session.resume", session_id=first))


def test_a_client_can_attach_a_file_in_its_own_conversation(fleet):
    """A conversation still works through the gate, not only the plain sentences."""
    with Talk(fleet, "ana") as ana:
        live = ana.rpc("session.create")["result"]["session_id"]
        attached = ana.rpc(
            "file.attach",
            session_id=live,
            data_url="data:text/plain;base64,aGVsbG8=",
            name="note.txt",
        )
        assert attached["result"]["attached"] is True


def test_a_client_neither_sees_nor_answers_an_approval_and_the_agency_does(fleet):
    """FLOTTA-124, through the door against the stand-in's real `approval` request."""
    with Talk(fleet, "ana") as ana:
        live = ana.rpc("session.create")["result"]["session_id"]
        ana.socket.send_text(_frame("prompt.submit", 90, session_id=live, text="!approve go"))
        # The box answers in order, so what it said about the turn is ahead of this.
        ana.socket.send_text(_frame("image.detach", 91, session_id=live, path="x"))
        seen = []
        while not seen or seen[-1].get("id") != 91:
            seen.append(json.loads(ana.socket.receive_text()))
        assert [f for f in seen if (f.get("params") or {}).get("type") == "message.delta"]
        assert not [f for f in seen if f.get("method") == "approval"]
    with Talk(fleet, "owner") as owner:
        live = owner.rpc("session.create")["result"]["session_id"]
        owner.socket.send_text(_frame("prompt.submit", 90, session_id=live, text="!approve go"))
        while True:
            frame = json.loads(owner.socket.receive_text())
            if frame.get("method") == "approval":
                break
        owner.socket.send_text(
            json.dumps({"jsonrpc": "2.0", "id": frame["id"], "result": {"choice": "once"}})
        )
        while True:
            frame = json.loads(owner.socket.receive_text())
            params = frame.get("params") or {}
            if params.get("type") == "message.complete":
                break
        assert "Approved" in json.dumps(frame)


def test_a_clients_chat_waits_for_the_agency_who_answers_from_outside_it(fleet, monkeypatch):
    """FLOTTA-166, end to end: the client never sees the question, the agency
    finds it in its list and answers it there, and the client's chat goes on."""
    import time

    monkeypatch.setattr("flotta.door.turns.ANSWER_POLL_S", 0.05)
    owner = _bearer(fleet["tokens"]["owner"])
    with Talk(fleet, "ana") as ana:
        made = ana.rpc("session.create")["result"]
        live, stored = made["session_id"], made["stored_session_id"]
        assert live != stored
        ana.socket.send_text(_frame("prompt.submit", 90, session_id=live, text="!approve go"))
        deadline = time.monotonic() + 5
        while not (listed := fleet["api"].get("/api/approvals", headers=owner).json()["approvals"]):
            assert time.monotonic() < deadline, "the approval was never listed"
            time.sleep(0.05)
        (waiting,) = listed
        # The conversation by the id it is listed and opened by, not the live one.
        assert (waiting["kind"], waiting["session_id"]) == ("chat", stored)
        listed_ids = [
            c["id"]
            for c in fleet["api"]
            .get(f"/api/boxes/{waiting['box_id']}/client-conversations", headers=owner)
            .json()["conversations"]
        ]
        assert stored in listed_ids
        assert "flotta-standin-probe" in waiting["command"]
        assert fleet["api"].get(
            "/api/approvals", headers=_bearer(fleet["tokens"]["ana"])
        ).json() == {"approvals": []}

        answered = fleet["api"].post(
            f"/api/runs/{waiting['run_id']}/approval", json={"choice": "once"}, headers=owner
        )

        assert answered.status_code == 200, answered.text
        seen = []
        while True:
            frame = json.loads(ana.socket.receive_text())
            seen.append(frame)
            if (frame.get("params") or {}).get("type") == "message.complete":
                break
        assert "Approved (once)" in json.dumps(frame)
        assert not [f for f in seen if f.get("method") == "approval"]
        # FLOTTA-170: told it waits on the agency, then that it no longer does.
        notices = [
            (f["params"]["session_id"], f["params"]["payload"]["waiting"])
            for f in seen
            if (f.get("params") or {}).get("type") == WAITING_EVENT
        ]
        assert notices == [(live, True), (live, False)]
    assert fleet["api"].get("/api/approvals", headers=owner).json() == {"approvals": []}


def _until(talk, wanted):
    while True:
        frame = json.loads(talk.socket.receive_text())
        if wanted(frame):
            return frame


def _is_approval(frame):
    return frame.get("method") == "approval"


def test_the_agency_can_let_a_clients_people_answer_and_can_stop_them(fleet):
    """FLOTTA-124's setting, from the route to the agent's answer."""
    url = f"/api/boxes/{fleet['box']}/client-approvals"
    owner = _bearer(fleet["tokens"]["owner"])
    assert fleet["api"].put(url, json={"allowed": True}, headers=owner).is_success
    with Talk(fleet, "ana") as ana:
        live = ana.rpc("session.create")["result"]["session_id"]
        ana.socket.send_text(_frame("prompt.submit", 90, session_id=live, text="!approve go"))
        asked = _until(ana, _is_approval)
        for choice in ("always", "nonsense"):
            refused = ana.rpc("request.answer", id=asked["id"], result={"choice": choice})
            assert refused["error"]["code"] == METHOD_REFUSED, choice
        ana.socket.send_text(
            json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": {"choice": "once"}})
        )
        done = _until(ana, lambda f: (f.get("params") or {}).get("type") == "message.complete")
        assert "Approved" in json.dumps(done)

    assert fleet["api"].put(url, json={"allowed": False}, headers=owner).is_success
    with Talk(fleet, "ana") as ana:
        live = ana.rpc("session.create")["result"]["session_id"]
        ana.socket.send_text(_frame("prompt.submit", 90, session_id=live, text="!approve go"))
        ana.socket.send_text(_frame("image.detach", 91, session_id=live, path="x"))
        seen = []
        while not seen or seen[-1].get("id") != 91:
            seen.append(json.loads(ana.socket.receive_text()))
        assert not [f for f in seen if _is_approval(f)]


def test_a_client_cannot_act_on_a_session_it_was_not_given(fleet):
    """A live id it learned some other way, an approval included."""
    with Talk(fleet, "owner") as owner:
        _, live = owner.say("private")
        with Talk(fleet, "ana") as ana:
            for method, params in (
                ("prompt.submit", {"text": "hi"}),
                ("image.detach", {"path": "x"}),
            ):
                frame = ana.rpc(method, session_id=live, **params)
                assert frame["error"]["code"] == SESSION_NOT_FOUND, method


@pytest.mark.parametrize(
    "method",
    [
        "shell.exec",
        "cli.exec",
        "slash.exec",
        "model.save_key",
        "session.list",
        "session.delete",
        "session.active_list",
        "session.branch_stored",
        "approval.pending",
        "approval.respond",
        "vault.list",
    ],
)
def test_what_a_conversation_does_not_use_is_refused_through_the_door(fleet, method):
    with Talk(fleet, "ana") as ana:
        assert ana.rpc(method, session_id="x")["error"]["code"] == METHOD_REFUSED


# -- moving a conversation onto the agent's model (FLOTTA-128) ------------------


def _agent_model(fleet, model):
    with FleetStore(fleet["path"]) as store:
        store.set_box_model(fleet["box"], model)


def _move(talk, live, value, **extra):
    return talk.rpc(
        "config.set",
        session_id=live,
        key="model",
        value=value,
        confirm_expensive_model=True,
        **extra,
    )


def test_a_client_moves_its_conversation_onto_the_agents_model(fleet):
    """The ticket's done-when: the next visit after a change is on the new model."""
    _agent_model(fleet, "agency/pick")
    with Talk(fleet, "ana") as ana:
        live = ana.rpc("session.create")["result"]["session_id"]
        assert _move(ana, live, "agency/pick")["result"]["value"] == "agency/pick"


def test_a_client_asking_for_any_other_model_is_refused(fleet):
    _agent_model(fleet, "agency/pick")
    with Talk(fleet, "ana") as ana:
        live = ana.rpc("session.create")["result"]["session_id"]
        for value in ("pricey/model", "", None, ["agency/pick"], "AGENCY/PICK"):
            refused = _move(ana, live, value)
            assert refused["error"]["code"] == METHOD_REFUSED, value


def test_the_model_is_read_when_asked_not_when_the_socket_opened(fleet):
    """The agency changes it while a client's socket is open: the old one is
    no longer open to the client, and the new one is."""
    _agent_model(fleet, "first/model")
    with Talk(fleet, "ana") as ana:
        live = ana.rpc("session.create")["result"]["session_id"]
        assert _move(ana, live, "first/model")["result"]["value"] == "first/model"
        _agent_model(fleet, "second/model")
        assert _move(ana, live, "first/model")["error"]["code"] == METHOD_REFUSED
        assert _move(ana, live, "second/model")["result"]["value"] == "second/model"


@pytest.mark.parametrize("key", ["yolo", "provider", "approvals.mode", None])
def test_no_other_setting_is_open_to_a_client(fleet, key):
    _agent_model(fleet, "agency/pick")
    with Talk(fleet, "ana") as ana:
        live = ana.rpc("session.create")["result"]["session_id"]
        refused = ana.rpc("config.set", session_id=live, key=key, value="agency/pick")
        assert refused["error"]["code"] == METHOD_REFUSED


def test_a_client_cannot_move_a_session_it_was_not_given(fleet):
    """Without a session Hermes would set the agent's own config for good."""
    _agent_model(fleet, "agency/pick")
    with Talk(fleet, "owner") as owner:
        _, theirs = owner.say("private")
        with Talk(fleet, "ana") as ana:
            assert _move(ana, theirs, "agency/pick")["error"]["code"] == SESSION_NOT_FOUND
            refused = ana.rpc("config.set", key="model", value="agency/pick")
            assert refused["error"]["code"] == SESSION_NOT_FOUND


def _web_apps_model(read):
    """flotta-cloud's `conversationFacts`: a pending change's model, else `model`."""
    change = read.get("model_change") or {}
    return change["model"] if change.get("state") == "pending" else read["model"]


def test_the_door_and_the_web_app_read_the_same_model(fleet):
    """The web app asks to move onto what it reads, so the door's word must
    be that one, whichever source it comes from, a change under way included."""
    from flotta.provision import MODEL_CHANGE_STARTED

    headers = _bearer(fleet["tokens"]["owner"])
    path = f"/api/boxes/{fleet['box']}"
    plane = ControlPlane(
        base_url="http://control",
        token=mint(subject="door", scopes={SCOPE_FLEET_ROUTE}, key=KEY),
        transport=httpx.ASGITransport(app=fleet["api"].app),
    )
    for own in (None, "agency/pick", "pending"):
        if own == "pending":
            with FleetStore(fleet["path"]) as store:
                store.add_event("box", fleet["box"], MODEL_CHANGE_STARTED, {"model": "new/model"})
        else:
            _agent_model(fleet, own)
        read = fleet["api"].get(path, headers=headers).json()
        read = read.get("box", read)
        assert _run(plane.model_of(fleet["box"])) == _web_apps_model(read), own
    assert _web_apps_model(read) == "new/model"


@pytest.mark.parametrize("person", ["owner", "ana"])
def test_only_the_door_reads_the_conversation_model(fleet, person):
    """A person's token learns nothing of how the agency runs the agent here."""
    path = f"/api/boxes/{fleet['box']}/conversation-model"
    assert fleet["api"].get(path, headers=_bearer(fleet["tokens"][person])).status_code == 403
    address = fleet["api"].get(
        f"/api/boxes/{fleet['box']}/address", headers=_bearer(fleet["tokens"]["ana"])
    )
    assert address.is_success and "model" not in address.json()["box"]


def test_a_change_under_way_is_the_model_to_move_onto(fleet):
    """The web app moves a reconnect during the restart onto the change's model."""
    from flotta.provision import MODEL_CHANGE_STARTED

    _agent_model(fleet, "old/model")
    with FleetStore(fleet["path"]) as store:
        store.add_event(
            "box", fleet["box"], MODEL_CHANGE_STARTED, {"model": "new/model", "source": "agent"}
        )
    with Talk(fleet, "ana") as ana:
        live = ana.rpc("session.create")["result"]["session_id"]
        assert _move(ana, live, "old/model")["error"]["code"] == METHOD_REFUSED
        assert _move(ana, live, "new/model")["result"]["value"] == "new/model"


def test_the_agency_still_sets_what_it_likes(fleet):
    """A full-access ticket is forwarded unread, as before."""
    _agent_model(fleet, "agency/pick")
    with Talk(fleet, "owner") as owner:
        live = owner.rpc("session.create")["result"]["session_id"]
        assert "result" in _move(owner, live, "another/model")


def test_a_ticket_is_narrow_unless_its_holder_can_change_the_agent(fleet):
    full = {
        person: verify_ticket(
            fleet["api"]
            .post(f"/api/boxes/{fleet['box']}/ticket", headers=_bearer(token))
            .json()["ticket"],
            key=KEY,
        ).full_access
        for person, token in fleet["tokens"].items()
    }
    assert full == {"owner": True, "ana": False, "bo": False}


def test_a_client_persons_token_does_not_open_the_doors_other_path(fleet):
    """Header and query reach all of Hermes, with no frames to read. HTTP too."""
    token = fleet["tokens"]["ana"]
    assert (
        fleet["door"].get("/api/status", headers={"Host": HOST, **_bearer(token)}).status_code
        == 403
    )


def test_a_relays_token_still_does(fleet):
    """Agents messaging each other hold `box:chat` alone, with no `fleet:read`."""
    token = mint(subject="relay", scopes={SCOPE_BOX_CHAT}, org="agency", client="acme", key=KEY)
    response = fleet["door"].get("/", headers={"Host": HOST, **_bearer(token)})
    assert response.status_code == 200


@pytest.mark.parametrize("person", ["owner", "ana"])
def test_only_the_door_adds_to_the_list(fleet, person):
    headers = _bearer(fleet["tokens"][person])
    path = f"/api/boxes/{fleet['box']}/client-conversations"
    assert fleet["api"].post(path, json={"session_id": "x"}, headers=headers).status_code == 403


def test_the_agency_reads_the_list_and_a_client_doesnt(fleet):
    """FLOTTA-129: the agency opens a client's conversation from it."""
    with FleetStore(fleet["path"]) as store:
        store.add_client_conversation(fleet["box"], "theirs")
    path = f"/api/boxes/{fleet['box']}/client-conversations"
    owner = fleet["api"].get(path, headers=_bearer(fleet["tokens"]["owner"]))
    assert owner.status_code == 200
    assert [c["id"] for c in owner.json()["conversations"]] == ["theirs"]
    assert fleet["api"].get(path, headers=_bearer(fleet["tokens"]["ana"])).status_code == 403


def test_the_list_keeps_one_row_per_session_newest_first(fleet):
    with FleetStore(fleet["path"]) as store:
        store.add_client_conversation(fleet["box"], "a")
        store.add_client_conversation(fleet["box"], "b")
        store.add_client_conversation(fleet["box"], "a")
        ids = [session for session, _ in store.client_conversations(fleet["box"])]
    assert sorted(ids) == ["a", "b"] and len(ids) == 2


# -- the gate, a frame at a time ----------------------------------------------


class Plane:
    def __init__(self, rows=(), *, broken=False, chats=()):
        self.rows, self.broken = [{"id": row, "started_at": 1.0} for row in rows], broken
        self.recorded = []
        #: (stored id, whose) newest first: the people's conversations (FLOTTA-276).
        self.chats = None if chats is None else list(chats)
        self.chats_asked: list[str] = []

    async def client_conversations(self, box_id):
        if self.broken:
            raise BoxUnavailable("down", status=503)
        return self.rows

    async def chat_conversations(self, box_id, by):
        if self.broken:
            raise BoxUnavailable("down", status=503)
        self.chats_asked.append(by)
        if self.chats is None:  # a control plane older than the route
            return None
        return [
            {"id": chat[0], "mine": chat[1] == by, **({"root": chat[2]} if len(chat) > 2 else {})}
            for chat in self.chats
        ]

    async def record_client_conversation(self, box_id, session_id):
        if self.broken:
            raise BoxUnavailable("down", status=503)
        self.recorded.append(session_id)


class ModelPlane(Plane):
    def __init__(self, model="agency/pick", *, down=False):
        super().__init__()
        self.model, self.down, self.asked = model, down, 0

    async def model_of(self, box_id):
        self.asked += 1
        if self.down:
            raise BoxUnavailable("down", status=503)
        return self.model


def _with_live(gate, live="live-1"):
    gate._live.add(live)
    return gate


def test_a_move_is_rebuilt_from_what_it_may_carry():
    gate = _with_live(_gate(ModelPlane()))
    frame = _frame(
        "config.set",
        session_id="live-1",
        key="model",
        value="agency/pick",
        confirm_expensive_model="yes please",
        profile="other",
    )
    forwarded = json.loads(_run(gate.from_client(frame)).to_box)["params"]
    assert forwarded == {"session_id": "live-1", "key": "model", "value": "agency/pick"}


def test_a_move_the_door_cannot_check_never_reaches_the_box():
    gate = _with_live(_gate(ModelPlane(down=True)))
    step = _run(
        gate.from_client(
            _frame("config.set", session_id="live-1", key="model", value="agency/pick")
        )
    )
    assert step.to_box is None
    assert json.loads(step.to_client)["error"]["code"] == UNAVAILABLE


def test_an_agent_with_no_model_on_record_is_moved_nowhere():
    gate = _with_live(_gate(ModelPlane(model=None)))
    step = _run(gate.from_client(_frame("config.set", session_id="live-1", key="model", value="x")))
    assert step.to_box is None


def test_a_move_on_a_session_not_held_does_not_ask_the_control_plane():
    plane = ModelPlane()
    step = _run(
        _gate(plane).from_client(
            _frame("config.set", session_id="nope", key="model", value="agency/pick")
        )
    )
    assert json.loads(step.to_client)["error"]["code"] == SESSION_NOT_FOUND
    assert plane.asked == 0


def _gate(plane=None, *, conversation_only=True):
    return ConversationGate(
        box_id="b-1",
        subject="user:ana",
        plane=plane or Plane(),
        conversation_only=conversation_only,
    )


def _frame(method, rid=1, **params):
    return json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})


def _run(awaitable):
    return asyncio.run(awaitable)


@pytest.mark.parametrize(
    "frame",
    [
        b"\x00binary",
        "not json",
        '[{"id":1,"method":"shell.exec"}]',
        '"shell.exec"',
        '{"id":{"a":1},"method":"gateway.ping"}',
        '{"id":"flotta-door-busy-1","method":"gateway.ping"}',
        _frame("shell.exec"),
    ],
    ids=["binary", "garbage", "batch", "string", "odd-id", "door-id", "method"],
)
def test_a_frame_that_is_not_a_conversations_never_reaches_the_box(frame):
    step = _run(_gate().from_client(frame))
    assert step.to_box is None
    assert json.loads(step.to_client)["error"]["code"] == METHOD_REFUSED


def test_parameters_a_conversation_does_not_send_do_not_reach_the_box():
    gate = _gate(Plane(["mine"]))
    step = _run(gate.from_client(_frame("session.resume", session_id="mine", profile="other")))
    assert json.loads(step.to_box)["params"] == {"session_id": "mine"}
    step = _run(gate.from_client(_frame("session.create", source="x", title="y")))
    assert json.loads(step.to_box)["params"] == {}


def _asked(gate, method, rid="srq-1"):
    return _run(gate.from_box(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method})))


def test_an_answer_to_the_box_cannot_be_read_as_a_request():
    gate = _gate()
    _asked(gate, "clarify")
    frame = '{"id":"srq-1","method":null,"result":{"answers":{}},"params":{"a":1}}'
    forwarded = json.loads(_run(gate.from_client(frame)).to_box)
    assert forwarded == {"jsonrpc": "2.0", "id": "srq-1", "result": {"answers": {}}}


APPROVAL_ANSWER = {"choice": "always"}


@pytest.mark.parametrize(
    "ask",
    [
        {"id": "srq-1", "method": "approval", "params": {"command": "rm -rf /x"}},
        {"method": "event", "params": {"type": "approval.request", "payload": {"command": "x"}}},
        {"method": "event", "params": {"type": "approval.cancelled", "payload": {}}},
        {
            "method": "event",
            "params": {"type": "request.cancel", "payload": {"id": "srq-1", "method": "approval"}},
        },
    ],
    ids=["request", "event", "cancelled", "withdrawn"],
)
def test_an_approval_never_reaches_a_client(ask):
    assert _run(_gate().from_box(json.dumps({"jsonrpc": "2.0", **ask}))) is None


def test_the_agency_still_hears_it():
    frame = json.dumps({"jsonrpc": "2.0", "id": "srq-1", "method": "approval"})
    assert _run(_gate(conversation_only=False).from_box(frame)) == frame


def test_a_resume_doesnt_put_an_approval_back():
    snapshot = {
        "session_id": "live",
        "pending_approval": {"command": "rm -rf /x"},
        "open_requests": [
            {"id": "srq-1", "method": "approval", "params": {"command": "rm -rf /x"}},
            {"id": "srq-2", "method": "clarify", "params": {}},
        ],
    }
    gate = _gate()
    said = json.loads(
        _run(gate.from_box(json.dumps({"jsonrpc": "2.0", "id": 1, "result": snapshot})))
    )
    assert "pending_approval" not in said["result"]
    assert [r["id"] for r in said["result"]["open_requests"]] == ["srq-2"]
    # What it does hand back can be answered, as this socket never saw it asked.
    step = _run(gate.from_client(_frame("request.answer", id="srq-2", result={"answers": {}})))
    assert json.loads(step.to_box)["params"]["id"] == "srq-2"


@pytest.mark.parametrize(
    "answer",
    [
        json.dumps({"jsonrpc": "2.0", "id": "srq-1", "result": APPROVAL_ANSWER}),
        json.dumps({"jsonrpc": "2.0", "id": "srq-1", "error": {"code": -32601}}),
        _frame("request.answer", id="srq-1", result=APPROVAL_ANSWER),
        _frame("approval.respond", session_id="live", choice="always"),
    ],
    ids=["response", "decline", "request.answer", "approval.respond"],
)
def test_no_way_of_answering_an_approval_reaches_the_box(answer):
    gate = _gate()
    gate._live.add("live")
    _asked(gate, "approval")
    assert _run(gate.from_client(answer)).to_box is None


def test_an_answer_to_something_this_socket_wasnt_asked_goes_nowhere():
    frame = json.dumps({"jsonrpc": "2.0", "id": "srq-guessed", "result": {"answers": {}}})
    step = _run(_gate().from_client(frame))
    assert step.to_box is None and step.to_client is None
    step = _run(_gate().from_client(_frame("request.answer", id="srq-guessed", result={})))
    assert json.loads(step.to_client)["error"]["code"] == METHOD_REFUSED


def _approver():
    gate = ConversationGate(
        box_id="b-1",
        subject="user:ana",
        plane=Plane(),
        conversation_only=True,
        answers_approvals=True,
    )
    gate._live.add("live")
    return gate


def test_a_client_allowed_to_answer_hears_it_every_way():
    asked = {"jsonrpc": "2.0", "id": "srq-1", "method": "approval", "params": {}}
    event = {"jsonrpc": "2.0", "method": "event", "params": {"type": "approval.request"}}
    snapshot = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "pending_approval": {"command": "x"},
            "open_requests": [{"id": "srq-2", "method": "approval", "params": {}}],
        },
    }
    gate = _approver()
    for frame in (asked, event, snapshot):
        assert json.loads(_run(gate.from_box(json.dumps(frame)))) == frame
    answer = _frame("request.answer", id="srq-2", result={"choice": "deny"})
    assert json.loads(_run(gate.from_client(answer)).to_box)["params"]["id"] == "srq-2"


@pytest.mark.parametrize(
    "answer",
    [
        json.dumps({"jsonrpc": "2.0", "id": "srq-1", "result": {"choice": "always"}}),
        json.dumps({"jsonrpc": "2.0", "id": "srq-1", "result": {}}),
        json.dumps({"jsonrpc": "2.0", "id": "srq-1", "result": "once"}),
        json.dumps({"jsonrpc": "2.0", "id": "srq-1", "error": {"code": -32601}}),
        _frame("request.answer", id="srq-1", result={"choice": "always"}),
        _frame("approval.respond", session_id="live", choice="always"),
        _frame("approval.respond", session_id="other", choice="once"),
    ],
    ids=["always", "no-choice", "not-an-object", "decline", "answer-always", "rpc-always", "other"],
)
def test_a_client_allowed_to_answer_still_cant_say_always(answer):
    gate = _approver()
    _asked(gate, "approval")
    assert _run(gate.from_client(answer)).to_box is None


def test_only_the_choice_of_an_answer_reaches_the_box():
    """`all` in the answer would settle every approval waiting."""
    gate = _approver()
    _asked(gate, "approval")
    frame = json.dumps({"id": "srq-1", "result": {"choice": "once", "all": True}})
    sent = json.loads(_run(gate.from_client(frame)).to_box)
    assert sent == {"jsonrpc": "2.0", "id": "srq-1", "result": {"choice": "once"}}
    # And approval.respond's `all` is not among its parameters.
    _ask_approval(gate, "req-1")
    frame = _frame(
        "approval.respond", session_id="live", request_id="req-1", choice="once", all=True
    )
    assert "all" not in json.loads(_run(gate.from_client(frame)).to_box)["params"]


def _ask_approval(gate, request_id, *, live="live", srq="srq-9"):
    params = {"session_id": live, "request_id": request_id, "command": "x"}
    frame = {"jsonrpc": "2.0", "id": srq, "method": "approval", "params": params}
    return _run(gate.from_box(json.dumps(frame)))


def _respond(request_id=None, live="live", choice="once"):
    params = {"session_id": live, "choice": choice}
    if request_id is not None:
        params["request_id"] = request_id
    return _frame("approval.respond", **params)


@pytest.mark.parametrize(
    "frame",
    [_respond("req-agency"), _respond(), _respond("req-1", live="older")],
    ids=["unseen", "omitted", "other-session"],
)
def test_approval_respond_only_settles_an_approval_this_socket_was_asked(frame):
    """A stale live id makes Hermes look for the request id in every session."""
    gate = _approver()
    gate._live.add("older")
    _ask_approval(gate, "req-1")
    step = _run(gate.from_client(frame))
    assert step.to_box is None
    assert json.loads(step.to_client)["error"]["code"] == METHOD_REFUSED


def test_approval_respond_settles_one_asked_every_way():
    gate = _approver()
    event = {
        "jsonrpc": "2.0",
        "method": "event",
        "params": {
            "type": "approval.request",
            "session_id": "live",
            "payload": {"request_id": "e"},
        },
    }
    snapshot = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "session_id": "live",
            "pending_approval": {"request_id": "p"},
            "open_requests": [
                {
                    "id": "srq-2",
                    "method": "approval",
                    "params": {"session_id": "live", "request_id": "o"},
                },
            ],
        },
    }
    _ask_approval(gate, "r")
    for frame in (event, snapshot):
        _run(gate.from_box(json.dumps(frame)))
    for request_id in ("r", "e", "p", "o"):
        sent = json.loads(_run(gate.from_client(_respond(request_id))).to_box)
        assert sent["params"] == {"session_id": "live", "choice": "once", "request_id": request_id}


@pytest.mark.parametrize(
    "settle",
    [
        _respond("req-1"),
        json.dumps({"jsonrpc": "2.0", "id": "srq-9", "result": {"choice": "deny"}}),
        _frame("request.answer", id="srq-9", result={"choice": "deny"}),
    ],
    ids=["approval.respond", "response", "request.answer"],
)
def test_an_approval_answered_once_cant_be_answered_again(settle):
    gate = _approver()
    _ask_approval(gate, "req-1")
    assert _run(gate.from_client(settle)).to_box is not None
    assert _run(gate.from_client(_respond("req-1"))).to_box is None


def test_an_approval_withdrawn_cant_be_answered():
    gate = _approver()
    _ask_approval(gate, "req-1")
    cancel = {"type": "request.cancel", "payload": {"id": "srq-9", "method": "approval"}}
    _run(gate.from_box(json.dumps({"jsonrpc": "2.0", "method": "event", "params": cancel})))
    assert _run(gate.from_client(_respond("req-1"))).to_box is None


def test_a_client_may_decline_what_it_cant_answer_but_not_answer_it():
    gate = _gate()
    _asked(gate, "sudo")
    told = json.dumps({"jsonrpc": "2.0", "id": "srq-1", "result": {"value": "hunter2"}})
    assert _run(gate.from_client(told)).to_box is None
    declined = json.dumps({"jsonrpc": "2.0", "id": "srq-1", "error": {"code": -32601}})
    assert json.loads(_run(gate.from_client(declined)).to_box)["error"]["code"] == -32601


def test_with_no_control_plane_a_client_gets_nothing_of_the_agents():
    gate = _gate(Plane(broken=True))
    for frame in (_frame("session.most_recent"), _frame("session.resume", session_id="x")):
        step = _run(gate.from_client(frame))
        assert step.to_box is None and "error" in json.loads(step.to_client)


def test_a_conversation_that_could_not_be_kept_is_not_handed_over():
    """It would be the agency's by default, and lost on the client's next visit."""

    async def go():
        gate = _gate(Plane(broken=True))
        await gate.from_client(_frame("session.create", rid=7))
        answer = await gate.from_box(
            json.dumps({"id": 7, "result": {"session_id": "live", "stored_session_id": "s"}})
        )
        then = await gate.from_client(_frame("prompt.submit", session_id="live", text="hi"))
        return json.loads(answer), then

    answer, then = _run(go())
    assert "error" in answer and then.to_box is None


def test_a_session_with_no_stored_id_is_not_handed_over():
    async def go():
        gate = _gate()
        await gate.from_client(_frame("session.create", rid=7))
        return json.loads(await gate.from_box(json.dumps({"id": 7, "result": {"session_id": "l"}})))

    assert "error" in _run(go())


def test_the_agencys_socket_is_left_alone_but_for_its_latest():
    gate = _gate(conversation_only=False)
    frame = _frame("shell.exec")
    assert _run(gate.from_client(frame)).to_box == frame
    asked = json.loads(_run(gate.from_client(_frame("session.most_recent"))).to_box)
    assert asked["method"] == "session.list"


def test_a_runs_own_socket_gets_hermess_latest():
    """No person is on it: a run, a relay or a box's own token."""
    for subject in ("run:t-1", "relay", "box:eng-a"):
        gate = ConversationGate(
            box_id="b-1", subject=subject, plane=Plane(), conversation_only=False
        )
        frame = _frame("session.most_recent")
        assert _run(gate.from_client(frame)).to_box == frame


def _agency_latest(plane, rows):
    async def go():
        gate = _gate(plane, conversation_only=False)
        asked = json.loads((await gate.from_client(_frame("session.most_recent", rid=9))).to_box)
        assert asked["method"] == "session.list"
        return json.loads(
            await gate.from_box(json.dumps({"id": asked["id"], "result": {"sessions": rows}}))
        )

    answer = _run(go())
    assert answer["id"] == 9
    return answer["result"]["session_id"]


def test_the_agency_cannot_be_told_a_clients_session_is_its_latest():
    rows = [{"id": "hers", "source": "tui"}, {"id": "ours", "source": "tui", "started_at": 2}]
    chats = [("hers", "user:ana"), ("ours", "user:ana")]
    assert _agency_latest(Plane(["hers"], chats=chats), rows) == "ours"


def test_a_runs_session_is_nobodys_conversation():
    """FLOTTA-276: after a run, Hermes's newest is the run's own session, and
    the page showed its prompt as the person's words."""
    rows = [
        {"id": "the-run", "source": "tui", "started_at": 3},
        {"id": "ours", "source": "tui", "started_at": 2},
    ]
    plane = Plane(chats=[("ours", "user:ana")])
    assert _agency_latest(plane, rows) == "ours"
    assert plane.chats_asked == ["user:ana"]


def test_the_persons_own_conversation_before_a_colleagues():
    rows = [
        {"id": "the-run", "source": "tui"},
        {"id": "bens", "source": "tui"},
        {"id": "anas", "source": "tui"},
    ]
    chats = [("bens", "user:ben"), ("anas", "user:ana")]
    assert _agency_latest(Plane(chats=chats), rows) == "anas"
    # Ana never spoke here: the newest anybody did.
    assert _agency_latest(Plane(chats=[("bens", "user:ben")]), rows) == "bens"


def test_an_agent_only_runs_have_used_starts_a_conversation():
    """None, which the web app answers with `session.create`."""
    rows = [
        {"id": "schedule-run", "source": "tui", "title": "Run t-0123456789ab"},
        {"id": "request-run", "source": "tui", "title": "Run t-ba9876543210"},
    ]
    assert _agency_latest(Plane(), rows) is None


def test_a_conversation_from_before_turns_were_recorded_is_still_opened():
    """Nothing recorded names it, and it is no run's: the newest such is the
    conversation, rather than a new one that hides it."""
    rows = [
        {"id": "the-run", "source": "tui", "title": "Run t-0123456789ab"},
        {"id": "from-october", "source": "tui", "title": "Fix the build"},
    ]
    assert _agency_latest(Plane(), rows) == "from-october"


def test_a_control_plane_without_the_route_still_skips_runs():
    """The door and the control plane deploy apart; an older one answers 404."""
    rows = [
        {"id": "the-run", "source": "tui", "title": "Run t-0123456789ab"},
        {"id": "ours", "source": "tui"},
    ]
    assert _agency_latest(Plane(chats=None), rows) == "ours"


def test_a_colleagues_message_is_not_a_persons_conversation_either():
    rows = [
        {"id": "relayed", "source": "tui", "title": "eng-b asked"},
        {"id": "from-october", "source": "tui", "title": "Fix the build"},
    ]
    assert _agency_latest(Plane(), rows) == "from-october"


def test_not_knowing_whose_a_conversation_is_still_opens_one():
    class Half(Plane):
        async def chat_conversations(self, box_id, by):
            raise BoxUnavailable("slow", status=504)

    rows = [{"id": "the-run", "source": "tui", "title": "Run t-0123456789ab"}, {"id": "ours"}]
    assert _agency_latest(Half(), rows) == "ours"


def test_a_conversation_compressed_since_its_turn_is_still_found():
    rows = [{"id": "the-run", "source": "tui"}, {"id": "tip", "_lineage_root_id": "root"}]
    assert _agency_latest(Plane(chats=[("root", "user:ana")]), rows) == "tip"
    # Compressed twice: the turn named the middle id, and said what it began as.
    rows = [{"id": "the-run", "source": "tui"}, {"id": "tip2", "_lineage_root_id": "root"}]
    assert _agency_latest(Plane(chats=[("tip", "user:ana", "root")]), rows) == "tip2"


def test_the_door_tells_the_turns_what_a_picked_conversation_began_as():
    class Turns:
        def __init__(self):
            self.roots = []

        def heard_root(self, stored, root):
            self.roots.append((stored, root))

        def heard_client(self, frame):
            pass

        def heard_box(self, frame):
            pass

    async def go(turns):
        gate = ConversationGate(
            box_id="b-1",
            subject="user:ana",
            plane=Plane(chats=[("root", "user:ana")]),
            conversation_only=False,
            turns=turns,
        )
        asked = json.loads((await gate.from_client(_frame("session.most_recent", rid=9))).to_box)
        rows = [{"id": "tip", "_lineage_root_id": "root", "source": "tui"}]
        await gate.from_box(json.dumps({"id": asked["id"], "result": {"sessions": rows}}))

    turns = Turns()
    _run(go(turns))
    assert turns.roots == [("tip", "root")]


def test_the_agencys_latest_is_refused_when_nobody_can_say_whose():
    async def go():
        gate = _gate(Plane(broken=True), conversation_only=False)
        return await gate.from_client(_frame("session.most_recent"))

    step = _run(go())
    assert step.to_box is None and "error" in json.loads(step.to_client)


def test_a_compressed_conversation_is_still_the_clients():
    """Hermes lists it under its newest id; the list holds the one it began under."""
    rows = [
        {"id": "tip", "_lineage_root_id": "root", "source": "tui"},
        {"id": "placeholder", "source": "unknown"},
        {"id": "ours", "_lineage_root_id": None, "source": "tui"},
    ]
    assert latest_of_the_agency(rows, {"root"})["id"] == "ours"
    assert latest_of_the_agency(rows[:2], {"root"}) is None


# -- FLOTTA-170: a socket that may not answer is told its chat waits on the agency --


def _notices(gate):
    return [
        (n["params"]["session_id"], n["params"]["payload"]) for n in map(json.loads, gate.notices())
    ]


def _box(gate, **frame):
    return _run(gate.from_box(json.dumps({"jsonrpc": "2.0", **frame})))


def _approval_request(srq="srq-1", request_id="r-1", live="live"):
    return {
        "id": srq,
        "method": "approval",
        "params": {"request_id": request_id, "session_id": live, "command": "rm -rf /x"},
    }


def _event(kind, live="live", **payload):
    return {"method": "event", "params": {"type": kind, "session_id": live, "payload": payload}}


@pytest.mark.parametrize(
    "ask",
    [
        _approval_request(),
        _event("approval.request", request_id="r-1", command="rm -rf /x"),
    ],
    ids=["request", "event"],
)
def test_a_client_is_told_its_chat_waits_and_nothing_of_the_question(ask):
    gate = _gate()
    assert _box(gate, **ask) is None
    sent = gate.notices()
    assert len(sent) == 1
    notice = json.loads(sent[0])
    assert notice == {
        "jsonrpc": "2.0",
        "method": "event",
        "params": {"type": WAITING_EVENT, "session_id": "live", "payload": {"waiting": True}},
    }
    assert "rm -rf" not in sent[0] and "r-1" not in sent[0] and "srq" not in sent[0]


def test_told_once_while_it_waits_however_often_it_is_asked():
    gate = _gate()
    _box(gate, **_approval_request())
    _box(gate, **_event("approval.request", request_id="r-1"))
    _box(gate, **_approval_request(srq="srq-2", request_id="r-2"))
    assert _notices(gate) == [("live", {"waiting": True})]


@pytest.mark.parametrize(
    "settle",
    [
        _event("request.cancel", id="srq-1", method="approval"),
        _event("approval.resolved", request_id="r-1"),
        _event("message.complete", text="done"),
    ],
    ids=["withdrawn", "resolved", "turn-ended"],
)
def test_told_when_it_no_longer_waits(settle):
    gate = _gate()
    _box(gate, **_approval_request())
    gate.notices()
    _box(gate, **settle)
    assert _notices(gate) == [("live", {"waiting": False})]


def test_answered_from_outside_the_chat_takes_the_waiting_line_down():
    gate = _gate()
    _box(gate, **_approval_request())
    gate.notices()
    done = gate.answered_elsewhere("srq-1", "live")
    assert json.loads(done)["params"] == {
        "type": WAITING_EVENT,
        "session_id": "live",
        "payload": {"waiting": False},
    }


def test_another_tool_finishing_while_it_waits_leaves_it_waiting():
    """Hermes can ask a command's approval while an earlier tool is still running."""
    gate = _gate()
    _box(gate, **_event("tool.start", tool_id="call_1", name="terminal"))
    _box(gate, **_approval_request())
    gate.notices()
    _box(gate, **_event("tool.complete", tool_id="call_1", name="terminal"))
    _box(gate, **_event("tool.complete", tool_id="call_2", name="terminal"))
    assert _notices(gate) == []
    _box(gate, **_event("request.cancel", id="srq-1", method="approval", reason="answered"))
    assert _notices(gate) == [("live", {"waiting": False})]


def test_another_sessions_turn_ending_doesnt_clear_it():
    gate = _gate()
    _box(gate, **_approval_request())
    gate.notices()
    _box(gate, **_event("message.complete", live="other"))
    assert _notices(gate) == []


def test_a_resume_while_it_waits_says_so_after_the_snapshot():
    snapshot = {
        "session_id": "live",
        "pending_approval": {"request_id": "r-1", "command": "rm -rf /x"},
        "open_requests": [{"id": "srq-1", "method": "approval", "params": {"request_id": "r-1"}}],
    }
    gate = _gate()
    said = json.loads(_box(gate, id=1, result=snapshot))
    assert "pending_approval" not in said["result"]
    assert _notices(gate) == [("live", {"waiting": True})]


def test_the_waiting_line_is_no_way_to_answer():
    gate = _gate()
    gate._live.add("live")
    _box(gate, **_approval_request())
    gate.notices()
    for answer in (
        json.dumps({"jsonrpc": "2.0", "id": "srq-1", "result": {"choice": "once"}}),
        _frame("request.answer", id="srq-1", result={"choice": "once"}),
        _frame("approval.respond", session_id="live", request_id="r-1", choice="once"),
    ):
        assert _run(gate.from_client(answer)).to_box is None


def test_a_socket_that_may_answer_gets_the_card_and_no_waiting_line():
    for gate in (_approver(), _gate(conversation_only=False)):
        frame = _approval_request()
        assert json.loads(_box(gate, **frame)) == {"jsonrpc": "2.0", **frame}
        _box(gate, **_event("message.complete"))
        assert gate.notices() == []


# -- a client's people never read an error (FLOTTA-332) ------------------------------

#: What a client's person was shown on 28 December 2026, as Hermes sent it.
LEAKED = (
    "Billing or credits exhausted: HTTP 402: The budget could not be checked, because the cost "
    "of an earlier call has not been recorded yet, so this call was refused.\n\nCustom reported "
    "that billing, credits, or account entitlement is exhausted for z-ai/glm-5.3-flash.\nAdd "
    "credits or update billing with that provider, then retry."
)
_TELLTALE = ("402", "budget", "credits", "glm", "Custom")


def _ended(text, status="error", **more):
    payload = {"text": text, "status": status, **more}
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "event",
            "params": {"type": "message.complete", "session_id": "s-1", "payload": payload},
        }
    )


def test_a_client_is_never_sent_an_agents_error():
    frame = _ended(
        LEAKED,
        error=LEAKED,
        billing={"model": "z-ai/glm-5.3-flash"},
        error_surface={"layer": "billing", "code": "billing", "message": LEAKED},
    )
    sent = _run(_gate().from_box(frame))
    assert not [word for word in _TELLTALE if word in sent]
    params = json.loads(sent)["params"]
    assert params["session_id"] == "s-1"
    assert params["payload"] == {"text": client_words.NOT_FINISHED, "status": "error"}
    # The agency reads it whole.
    assert _run(_gate(conversation_only=False).from_box(frame)) == frame


def test_a_client_is_told_an_allowance_was_reached_and_not_its_size():
    said = "HTTP 402: This agent's budget of EUR 10 a month is used up: EUR 10.02 spent."
    payload = json.loads(_run(_gate().from_box(_ended(said))))["params"]["payload"]
    assert payload["error_surface"] == {"code": client_words.ALLOWANCE_CODE}
    assert payload["text"] == client_words.ALLOWANCE_REACHED
    assert "EUR" not in json.dumps(payload)


def test_a_client_keeps_the_one_code_that_helps():
    surface = {"code": "upstream_blocked", "message": LEAKED}
    sent = _run(_gate().from_box(_ended(LEAKED, error_surface=surface)))
    assert json.loads(sent)["params"]["payload"]["error_surface"] == {"code": "upstream_blocked"}


def test_an_answer_reaches_a_client_as_it_was_said():
    frame = _ended("The error is on line 402 of your budget.", status="complete")
    assert _run(_gate().from_box(frame)) == frame


@pytest.mark.parametrize("kind", ["error", "status.update", "notification.show"])
def test_an_agents_troubles_mid_turn_do_not_reach_a_client(kind):
    frame = json.dumps(
        {"jsonrpc": "2.0", "method": "event", "params": {"type": kind, "payload": {"text": LEAKED}}}
    )
    assert _run(_gate().from_box(frame)) is None
    assert _run(_gate(conversation_only=False).from_box(frame)) == frame


def test_a_refused_request_keeps_its_code_and_loses_its_words():
    frame = json.dumps({"jsonrpc": "2.0", "id": 7, "error": {"code": 5031, "message": LEAKED}})
    assert json.loads(_run(_gate().from_box(frame))) == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {"code": 5031, "message": client_words.NOT_FINISHED},
    }


def test_an_old_failure_is_not_in_a_reopened_conversation():
    about = {"error": LEAKED, "error_surface": {"message": LEAKED}, "kept": 1}
    messages = [{"role": "assistant", "text": "It didn't finish.", "display_metadata": about}]
    frame = json.dumps({"jsonrpc": "2.0", "id": 7, "result": {"messages": messages}})
    kept = json.loads(_run(_gate().from_box(frame)))["result"]["messages"][0]
    assert kept["display_metadata"] == {"kept": 1}
    assert kept["text"] == "It didn't finish."


@pytest.mark.parametrize(
    ("about", "code"),
    [
        ({"error": LEAKED, "error_surface": {"code": "upstream_blocked"}}, "upstream_blocked"),
        ({"error": LEAKED, "error_surface": {"code": "server_error", "message": LEAKED}}, None),
        ({"error": "HTTP 402: EUR 10 a month is used up: EUR 10.02"}, client_words.ALLOWANCE_CODE),
    ],
)
def test_a_reopened_conversation_says_as_much_of_a_failure_as_the_live_one(about, code):
    """FLOTTA-337: or it offers to carry on where that cannot help."""
    messages = [{"role": "assistant", "text": "It didn't finish.", "display_metadata": about}]
    result = {"messages": messages, "inflight": {"status": "error", **about}}
    frame = json.dumps({"jsonrpc": "2.0", "id": 7, "result": result})
    kept = json.loads(_run(_gate().from_box(frame)))["result"]
    said = {"error_surface": {"code": code}} if code else {}
    assert kept["messages"][0]["display_metadata"] == said
    assert kept["inflight"] == {"status": "error", **said}


@pytest.mark.parametrize(
    ("said", "read"),
    [
        (f"[the run failed] {LEAKED}", client_words.NOT_FINISHED),
        (
            "[the run failed] Error code: 402 - This agent's budget of EUR 10 a month is used up: "
            "EUR 10.02 spent.",
            client_words.ALLOWANCE_REACHED,
        ),
    ],
)
def test_a_custom_agents_failed_run_is_reworded_when_its_conversation_is_reopened(said, read):
    """Seen on staging: `flotta-agent` keeps the error in the thread itself."""
    asked = {"role": "user", "text": "[the run failed] what does this mean?"}
    messages = [asked, {"role": "assistant", "text": said}, {"role": "assistant", "text": "ok"}]
    frame = json.dumps({"jsonrpc": "2.0", "id": 7, "result": {"messages": messages}})
    kept = json.loads(_run(_gate().from_box(frame)))["result"]["messages"]
    assert [m["text"] for m in kept] == [asked["text"], read, "ok"]
    assert _run(_gate(conversation_only=False).from_box(frame)) == frame


def test_the_mark_is_the_one_the_python_adapter_writes():
    server = Path(__file__).parents[3] / "adapters/flotta-python/src/flotta_agent/server.py"
    assert f'FAILED = "{client_words.FAILED_RUN_MARK}"' in server.read_text()


def test_a_turn_that_failed_while_nobody_was_connected_keeps_its_error_back():
    inflight = {"user": "hi", "assistant": "", "status": "error", "error": LEAKED}
    inflight["error_surface"] = {"message": LEAKED}
    result = {"messages": [], "inflight": inflight}
    frame = json.dumps({"jsonrpc": "2.0", "id": 7, "result": result})
    kept = json.loads(_run(_gate().from_box(frame)))["result"]["inflight"]
    assert kept == {"user": "hi", "assistant": "", "status": "error"}


@pytest.mark.parametrize("person", ["ana", "owner"])
def test_a_paused_agent_tells_only_the_agency_about_the_budget(fleet, monkeypatch, person):
    async def paused(self, name, *, box_id=None, timeout_s=None):
        raise BoxUnavailable("support is paused by budget. EUR 10 a month is used up", status=402)

    monkeypatch.setattr(ControlPlane, "wake", paused)
    protocols = Talk(fleet, person).protocols
    headers = {"Host": HOST, "Origin": WEB_APP}
    opening = fleet["door"].websocket_connect("/api/ws", headers=headers, subprotocols=protocols)
    with opening as ws, pytest.raises(WebSocketDisconnect) as closed:
        ws.receive_text()
    assert closed.value.code == 4402
    assert ("budget" in closed.value.reason) is (person == "owner")
