"""The embed service's public routes, and the admission caps (FLOTTA-288).

What the embed host calls for a visitor: opening a session, refused for every
reason the ticket names, and reading the session's conversation back. Driven
through `create_embed_app`, the embed service itself.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from flotta.auth import (
    SCOPE_EMBED_TICKET,
    SCOPE_FLEET_READ,
    SCOPE_FLEET_WRITE,
    mint,
    mint_embed_session,
    verify_embed_session,
)
from flotta.embed import admission
from flotta.embed.admission import embed_admission
from flotta.embed.app import create_embed_app
from flotta.store import FleetStore

KEY = "a-signing-key-for-embed-tests"
SITE = "https://shop.example"
VISITOR = "visitor-0123456789ab"
HOST = {
    "Authorization": f"Bearer {mint(subject='embed-host', scopes={SCOPE_EMBED_TICKET}, key=KEY)}"
}
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def fleet(tmp_path):
    path = tmp_path / "fleet.db"
    with FleetStore(path) as store:
        store.create_org("agency-x", "Agency X")
        store.create_client("agency-x", "acme", "Acme")
        store.set_org_limits("agency-x", {"embeds": 2})
        box = store.create_box("support", org="agency-x", client="acme")
        store.update_box_status(box.id, "running", endpoint="fly://flotta-support/m1")
        store.put_embed(
            box.id,
            {"enabled": True, "title": "Acme help", "greeting": "Hi!", "starters": ["Hours?"]},
            default_prompt="You help Acme's customers.",
        )
        store.set_embed_origins(box.id, [SITE, "http://localhost:3000"])
    return path


@pytest.fixture
def clock():
    return Clock()


def _app(fleet, clock, hops=0):
    return create_embed_app(
        store_factory=lambda: FleetStore(fleet),
        signing_key=KEY,
        trusted_proxy_hops=hops,
        env={},
        clock=clock,
    )


@pytest.fixture
def api(fleet, clock):
    with TestClient(_app(fleet, clock)) as client:
        yield client


def _box(fleet):
    with FleetStore(fleet) as store:
        return store.get_box_by_name("support--acme--agency-x")


def _key(fleet):
    with FleetStore(fleet) as store:
        return store.embed_key(_box(fleet).id).public_key


def _open(api, fleet, *, headers=HOST, forwarded=None, **body):
    sent = {"origin": SITE, "visitor_id": VISITOR, **body}
    if "key" not in sent:
        sent["key"] = _key(fleet)
    extra = dict(headers)
    if forwarded:
        extra["X-Forwarded-For"] = forwarded
    return api.post("/api/embed/session", json=sent, headers=extra)


# -- opening a session -------------------------------------------------------------


def test_a_session_opens_with_only_the_public_config(api, fleet):
    answer = _open(api, fleet, page_url="https://shop.example/pricing")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["expires_in"] == 900
    assert body["config"] == {
        "title": "Acme help",
        "greeting": "Hi!",
        "starters": ["Hours?"],
        "accent": "#111827",
        "position": "right",
        "badge": True,
    }
    session = verify_embed_session(body["session"], key=KEY, now=int(NOW.timestamp()))
    assert (session.box, session.conversation, session.visitor, session.origin) == (
        _box(fleet).id,
        body["conversation_id"],
        VISITOR,
        SITE,
    )
    assert "public_prompt" not in repr(body) and "You help" not in repr(body)


def test_a_conversation_resumes_for_the_same_visitor(api, fleet):
    first = _open(api, fleet).json()
    again = _open(api, fleet, conversation_id=first["conversation_id"]).json()
    assert again["conversation_id"] == first["conversation_id"]
    stranger = _open(
        api, fleet, visitor_id="someone-else-0123456", conversation_id=first["conversation_id"]
    ).json()
    assert stranger["conversation_id"] != first["conversation_id"]


@pytest.mark.parametrize(
    ("badge", "locked", "shown"),
    [(True, False, True), (False, False, False), (False, True, True), (True, True, True)],
)
def test_the_badge_is_decided_on_the_server(api, fleet, badge, locked, shown):
    with FleetStore(fleet) as store:
        store.put_embed(_box(fleet).id, {"badge": badge})
        store.set_org_embed_caps("agency-x", {"badge_locked": locked})
    body = _open(api, fleet).json()
    assert body["config"]["badge"] is shown


def _refused(answer, code, status):
    assert answer.status_code == status, answer.text
    assert answer.json()["code"] == code
    return answer


def test_an_unknown_key_is_refused(api, fleet):
    _refused(_open(api, fleet, key="fle_" + "0" * 32), "unknown_key", 404)
    _refused(_open(api, fleet, key="not-a-key"), "unknown_key", 404)


def test_a_rotated_key_is_refused_at_once(api, fleet):
    old = _key(fleet)
    with FleetStore(fleet) as store:
        store.rotate_embed_key(_box(fleet).id)
    _refused(_open(api, fleet, key=old), "unknown_key", 404)
    assert _open(api, fleet).status_code == 200


def test_an_embed_turned_off_is_refused_at_once(api, fleet):
    with FleetStore(fleet) as store:
        store.put_embed(_box(fleet).id, {"enabled": False})
    _refused(_open(api, fleet), "disabled", 403)


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "http://shop.example",
        "https://shop.example:8443",
        "https://sub.shop.example",
        None,
        "nonsense",
    ],
)
def test_a_site_not_on_the_list_is_refused(api, fleet, origin):
    _refused(_open(api, fleet, origin=origin), "origin_not_allowed", 403)


def test_the_development_site_is_allowed_when_listed(api, fleet):
    assert _open(api, fleet, origin="http://localhost:3000").status_code == 200


def test_a_suspended_org_is_refused_at_once(api, fleet):
    with FleetStore(fleet) as store:
        store.suspend_org("agency-x", reason="unpaid", by="billing")
    _refused(_open(api, fleet), "unavailable", 503)


def test_an_org_over_its_plan_is_refused_with_plan_limit(api, fleet):
    with FleetStore(fleet) as store:
        store.set_org_limits("agency-x", {"embeds": 0})
    _refused(_open(api, fleet), "plan_limit", 402)
    with FleetStore(fleet) as store:
        store.set_org_limits("agency-x", {"embeds": None})
    _refused(_open(api, fleet), "plan_limit", 402)


def test_an_agent_paused_by_its_budget_is_refused(api, fleet):
    with FleetStore(fleet) as store:
        store.update_box_status(_box(fleet).id, "paused")
    _refused(_open(api, fleet), "unavailable", 503)


def test_a_budget_that_stops_calls_is_refused_before_the_box_is_paused(api, fleet, monkeypatch):
    """The sweep pauses the box later; the gateway refuses at once, and so does this."""
    from flotta import budgets

    monkeypatch.setattr(budgets, "holding", lambda store, box, now: ["a stopping budget"])
    _refused(_open(api, fleet), "unavailable", 503)


def test_a_destroyed_agent_is_an_unknown_key(api, fleet):
    key = _key(fleet)
    with FleetStore(fleet) as store:
        store.update_box_status(_box(fleet).id, "torn_down")
    _refused(_open(api, fleet, key=key), "unknown_key", 404)


def test_a_malformed_visitor_is_refused(api, fleet):
    _refused(_open(api, fleet, visitor_id="x"), "bad_request", 422)


# -- rate limits --------------------------------------------------------------------


def test_one_visitor_opens_ten_sessions_a_minute(api, fleet, clock):
    for _ in range(10):
        assert _open(api, fleet).status_code == 200
    refused = _refused(_open(api, fleet), "rate_limited", 429)
    assert int(refused.headers["Retry-After"]) == 60
    clock.now = NOW + timedelta(seconds=60)
    assert _open(api, fleet).status_code == 200


def test_one_address_opens_thirty_sessions_a_minute(fleet, clock):
    with TestClient(_app(fleet, clock, hops=1)) as api:
        for i in range(30):
            answer = _open(api, fleet, visitor_id=f"visitor-{i:016d}", forwarded="203.0.113.7")
            assert answer.status_code == 200, answer.text
        _refused(
            _open(api, fleet, visitor_id="visitor-another-0001", forwarded="203.0.113.7"),
            "rate_limited",
            429,
        )
        # Another address has its own count.
        assert (
            _open(
                api, fleet, visitor_id="visitor-another-0002", forwarded="198.51.100.9"
            ).status_code
            == 200
        )


def test_the_per_key_limit_holds_across_two_embed_services(fleet, clock, monkeypatch):
    """Two instances, one store: the count is the store's, so it is shared."""
    from flotta.embed import public

    monkeypatch.setattr(public, "SESSIONS_PER_KEY", 4)
    with TestClient(_app(fleet, clock)) as one, TestClient(_app(fleet, clock)) as two:
        answers = [
            _open(api, fleet, visitor_id=f"visitor-{i:016d}").status_code
            for i, api in enumerate([one, two] * 3)
        ]
    assert answers == [200, 200, 200, 200, 429, 429]


def test_no_address_is_stored_or_logged(fleet, clock, caplog):
    caplog.set_level(logging.DEBUG)
    with TestClient(_app(fleet, clock, hops=1)) as api:
        assert _open(api, fleet, forwarded="203.0.113.77").status_code == 200
    with FleetStore(fleet) as store:
        dump = "".join(
            repr(store._conn.execute(f"SELECT * FROM {table}").fetchall())
            for table in ("embed_conversations", "embed_messages", "embed_rate", "events")
        )
    assert "203.0.113.77" not in dump
    assert "203.0.113.77" not in caplog.text


# -- who may call ---------------------------------------------------------------------------


def _bearer(scopes, key=KEY):
    return {"Authorization": f"Bearer {mint(subject='p', scopes=scopes, key=key)}"}


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"Authorization": "Bearer nonsense"}, 401),
        (_bearer({SCOPE_FLEET_READ, SCOPE_FLEET_WRITE}), 403),
        (_bearer({SCOPE_FLEET_READ}, key="another-key"), 401),
    ],
)
def test_only_the_embed_host_token_is_answered(api, fleet, headers, status):
    assert _open(api, fleet, headers=headers).status_code == status
    assert (
        api.get(
            "/api/embed/conversations/ec-000000000000000000000000/messages", headers=headers
        ).status_code
        == status
    )


def test_a_session_is_not_a_host_token(api, fleet):
    session = _open(api, fleet).json()["session"]
    assert _open(api, fleet, headers={"Authorization": f"Bearer {session}"}).status_code == 401


def test_the_service_serves_no_console_route(api):
    for path in ("/api/boxes", "/api/orgs", "/api/me", "/api/boxes/x/embed", "/docs"):
        assert api.get(path, headers=HOST).status_code == 404
    assert api.get("/health").json() == {"ok": True, "service": "embed"}


def test_the_service_refuses_to_start_without_a_key(fleet, monkeypatch):
    monkeypatch.delenv("FLOTTA_SIGNING_KEY", raising=False)
    with pytest.raises(RuntimeError, match="FLOTTA_SIGNING_KEY"):
        create_embed_app(store_factory=lambda: FleetStore(fleet), signing_key="")


# -- reading a conversation back ------------------------------------------------------------


def _messages(api, cid, session):
    return api.get(
        f"/api/embed/conversations/{cid}/messages",
        headers={**HOST, "X-Flotta-Embed-Session": session},
    )


def test_a_reload_reads_its_own_conversation_back(api, fleet):
    opened = _open(api, fleet).json()
    cid = opened["conversation_id"]
    with FleetStore(fleet) as store:
        conversation = store.embed_conversation(_box(fleet).id, cid)
        store.add_embed_message(conversation, "visitor", "Are you open?")
        store.add_embed_message(
            conversation, "assistant", "Until six [1]", citations=[{"n": 1, "title": "Hours"}]
        )
    answer = _messages(api, cid, opened["session"])
    assert answer.status_code == 200, answer.text
    assert [(m["role"], m["text"], m["citations"]) for m in answer.json()["messages"]] == [
        ("visitor", "Are you open?", []),
        ("assistant", "Until six [1]", [{"n": 1, "title": "Hours"}]),
    ]


def test_a_session_reads_no_other_conversation(api, fleet):
    mine = _open(api, fleet).json()
    theirs = _open(api, fleet, visitor_id="someone-else-0123456").json()
    assert _messages(api, theirs["conversation_id"], mine["session"]).status_code == 404


def test_a_session_for_another_embed_reads_nothing_here(api, fleet):
    """A session names its own box: one minted for another embed's agent finds
    no conversation of this one, even with this conversation's id."""
    opened = _open(api, fleet).json()
    forged = mint_embed_session(
        box_id="another-box",
        conversation_id=opened["conversation_id"],
        visitor_id=VISITOR,
        origin=SITE,
        org="agency-y",
        client="globex",
        key=KEY,
        now=int(NOW.timestamp()),
    )
    assert _messages(api, opened["conversation_id"], forged).status_code == 404


def test_an_expired_or_missing_session_is_refused(api, fleet, clock):
    opened = _open(api, fleet).json()
    _refused(
        api.get(f"/api/embed/conversations/{opened['conversation_id']}/messages", headers=HOST),
        "session_expired",
        401,
    )
    clock.now = NOW + timedelta(minutes=15)
    _refused(_messages(api, opened["conversation_id"], opened["session"]), "session_expired", 401)


# -- admission: may this visitor take one more turn ------------------------------------------


def _conversation(fleet, visitor=VISITOR):
    with FleetStore(fleet) as store:
        return store.open_embed_conversation(_box(fleet).id, visitor_id=visitor, origin=SITE)


def test_a_turn_within_the_caps_is_admitted(fleet):
    with FleetStore(fleet) as store:
        assert embed_admission(store, _conversation(fleet), "Hello", now=NOW, env={}) is None


def test_a_long_message_is_refused_whatever_the_caps(fleet):
    with FleetStore(fleet) as store:
        refused = embed_admission(store, _conversation(fleet), "x" * 2001, now=NOW, env={})
        assert refused.code == "message_too_long" and refused.retry_after is None
        env = {"FLOTTA_EMBED_MAX_MESSAGE_CHARS": "10"}
        assert embed_admission(store, _conversation(fleet), "x" * 11, now=NOW, env=env)


def test_a_visitor_over_their_hourly_cap_waits_for_the_oldest_turn(fleet):
    conversation = _conversation(fleet)
    with FleetStore(fleet) as store:
        store.set_org_embed_caps("agency-x", {"visitor_turns_hour": 2})
        store.add_embed_message(conversation, "visitor", "1", now=NOW - timedelta(minutes=50))
        store.add_embed_message(conversation, "visitor", "2", now=NOW - timedelta(minutes=5))
        refused = embed_admission(store, conversation, "3", now=NOW, env={})
        assert refused.code == "visitor_cap" and refused.status == 429
        assert 600 <= refused.retry_after <= 601
        # Another visitor of the same embed is not held up.
        assert (
            embed_admission(
                store, _conversation(fleet, "visitor-other-000001"), "hi", now=NOW, env={}
            )
            is None
        )


def test_an_embed_over_its_daily_cap_waits_for_midnight(fleet):
    with FleetStore(fleet) as store:
        store.set_org_embed_caps("agency-x", {"daily_turns": 2})
        for i in range(2):
            c = _conversation(fleet, f"visitor-{i:016d}")
            store.add_embed_message(c, "visitor", "hi", now=NOW - timedelta(minutes=i))
        # A turn yesterday does not count toward today.
        old = _conversation(fleet, "visitor-yesterday-01")
        store.add_embed_message(old, "visitor", "hi", now=NOW - timedelta(hours=13))
        refused = embed_admission(store, _conversation(fleet), "hello", now=NOW, env={})
        assert refused.code == "daily_cap"
        assert refused.retry_after == 12 * 3600
        assert refused.headers() == {"Retry-After": str(12 * 3600)}


def test_the_environment_caps_a_self_hosted_fleet(fleet):
    conversation = _conversation(fleet)
    with FleetStore(fleet) as store:
        store.add_embed_message(conversation, "visitor", "1", now=NOW - timedelta(minutes=1))
        env = {"FLOTTA_EMBED_VISITOR_TURNS_HOUR": "1"}
        assert embed_admission(store, conversation, "2", now=NOW, env=env).code == "visitor_cap"


def test_every_refusal_code_has_a_status():
    codes = {v for k, v in vars(admission).items() if k.isupper() and isinstance(v, str)}
    assert codes == set(admission.STATUS)


# -- what the host needs before a session (FLOTTA-292) --------------------------------


def test_a_key_tells_the_host_its_sites_and_look(api, fleet):
    answer = api.get(f"/api/embed/keys/{_key(fleet)}", headers=HOST)
    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "origins": ["http://localhost:3000", SITE],
        "config": {
            "title": "Acme help",
            "greeting": "Hi!",
            "starters": ["Hours?"],
            "accent": "#111827",
            "position": "right",
            "badge": True,
        },
        "refusal": None,
    }


def test_a_key_that_serves_nobody_says_why(api, fleet):
    with FleetStore(fleet) as store:
        store.put_embed(_box(fleet).id, {"enabled": False})
    body = api.get(f"/api/embed/keys/{_key(fleet)}", headers=HOST).json()
    assert body["refusal"]["code"] == "disabled"
    # The sites still frame its "turned off" page.
    assert SITE in body["origins"]


def test_a_rotated_or_unknown_key_is_no_embed(api, fleet):
    old = _key(fleet)
    with FleetStore(fleet) as store:
        store.rotate_embed_key(_box(fleet).id)
    for key in (old, "fle_" + "0" * 32, "not-a-key"):
        _refused(api.get(f"/api/embed/keys/{key}", headers=HOST), "unknown_key", 404)
    assert api.get(f"/api/embed/keys/{_key(fleet)}", headers=HOST).status_code == 200


def test_only_the_embed_host_may_ask_about_a_key(api, fleet):
    path = f"/api/embed/keys/{_key(fleet)}"
    assert api.get(path).status_code == 401
    person = mint(subject="someone", scopes={SCOPE_FLEET_READ, SCOPE_FLEET_WRITE}, key=KEY)
    assert api.get(path, headers={"Authorization": f"Bearer {person}"}).status_code == 403


def test_a_new_key_answers_at_once_after_a_rotation(api, fleet):
    # The cache holds the old key's config for its whole TTL: a lookup for the
    # new one must not be a 404 until it runs out.
    old = _key(fleet)
    assert api.get(f"/api/embed/keys/{old}", headers=HOST).status_code == 200
    with FleetStore(fleet) as store:
        store.rotate_embed_key(_box(fleet).id)
    assert api.get(f"/api/embed/keys/{_key(fleet)}", headers=HOST).status_code == 200
    _refused(api.get(f"/api/embed/keys/{old}", headers=HOST), "unknown_key", 404)
