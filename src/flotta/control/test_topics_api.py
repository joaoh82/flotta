"""What people ask (FLOTTA-283): the daily run and the agency's routes.

The run is the control plane's own (`app.state.group_asks`, what its loop
calls), over the stand-in upstream: so "it is the fleet's to pay", "an agency
past its allowance keeps what it has" and "a turn an agency's own person said
is no ask" are the real code's answers.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from flotta import architect, topics
from flotta.auth import scopes_for_role
from flotta.control import test_tenancy
from flotta.control.app import create_app
from flotta.control.test_tenancy import KEY, X, Y, _bearer, _ids, _uncatalogued, _unchecked
from flotta.gateway.fake import FAKE_MODEL, FAKE_PRICE, FAKE_UPSTREAM_URL, FakeUpstream
from flotta.store import FleetStore

ORG, OTHER = "agency-x", "agency-y"
DESK = "desk--globex--agency-x"
EARLIER = datetime(2026, 1, 1, tzinfo=UTC)


def _person(subject, role="client_user", org=ORG):
    client = "acme" if role.startswith("client") else None
    claims = {"org": org, "subject": subject, **({"client": client} if client else {})}
    return _bearer(*scopes_for_role(role, client=client), **claims)


OWNER = _person("olivia", "owner")
MEMBER = _person("max", "member")
ANA = _person("ana")
VIEWER = _person("vera", "client_viewer")
THEIR_OWNER = _person("otto", "owner", org=OTHER)


@pytest.fixture
def fleet(tmp_path):
    path = test_tenancy.fleet.__wrapped__(tmp_path)
    with FleetStore(path) as store:
        store.refresh_prices([FAKE_PRICE], now=EARLIER)
        store.create_client(ORG, "globex", "Globex")
        box = store.create_box("desk", org=ORG, client="globex")
        store.update_box_status(box.id, "running", endpoint="fly://flotta-desk/m1")
    return path


@pytest.fixture
def upstream():
    return FakeUpstream()


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setenv(architect.KEY_ENV, "the-fleets-own-key")
    monkeypatch.setenv("FLOTTA_MODEL_BASE_URL", FAKE_UPSTREAM_URL)
    monkeypatch.setenv("FLOTTA_ARCHITECT_MODEL", FAKE_MODEL)
    monkeypatch.setenv("FLOTTA_EUR_PER_USD", "0.5")


@pytest.fixture
def api(fleet, upstream, keyed):
    with _app(fleet, upstream) as client:
        yield client


def _app(fleet, transport):
    app = create_app(
        store_factory=lambda: FleetStore(fleet),
        run_loop=False,
        background=False,
        signing_key=KEY,
        reachable=_unchecked,
        known_model=_uncatalogued,
        architect_transport=transport,
    )
    return TestClient(app)


def _said(fleet, said, *, by="ana", box=X, client=True, ago=timedelta(hours=1)):
    """A turn the door recorded, some while ago: a client's person's unless `client` is off."""
    with FleetStore(fleet) as store:
        run = store.open_chat_run(
            _ids(fleet)[box],
            said,
            input={"session_id": "c-1", "by": by, "client": client},
            started_at=datetime.now(UTC) - ago,
        )
        store.finish_chat_run(run.id, run.box_id, "done", output="Done.")
        return run


def _group(api, org=ORG):
    return api.portal.call(api.app.state.group_asks, org)


def _topics(api, headers=OWNER, org=ORG, **params):
    return api.get(f"/api/orgs/{org}/topics", params=params, headers=headers)


def _calls(fleet, purpose=topics.PURPOSE):
    with FleetStore(fleet) as store:
        rows = store._conn.execute(
            "SELECT * FROM architect_usage WHERE purpose = ?", (purpose,)
        ).fetchall()
    return [dict(r) for r in rows]


def _asked(fleet):
    """A week of asks: two topics, a greeting, and a turn the agency's own person said."""
    _said(fleet, "Move a visit for Mrs Alvarez to Tuesday")
    _said(fleet, "Move a visit to Friday please", by="ben")
    _said(fleet, "move a visit, the 3pm one")
    _said(fleet, "Who is booked tomorrow?")
    _said(fleet, "Who is in on Monday", by="ben", box=DESK)
    _said(fleet, "Hello there")
    _said(fleet, "Move a visit as a test", by="olivia", client=False)


# -- the daily run -----------------------------------------------------------------


def test_asks_are_grouped_into_topics_most_asked_first(api, fleet, upstream):
    _asked(fleet)

    assert _group(api) == "done"

    answer = _topics(api)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    ids = _ids(fleet)
    assert (body["on"], body["days"], body["outcome"]) == (True, 30, "done")
    # The owner's own turn is no ask: six were said by the client's people.
    assert (body["asks"], body["unmatched"], body["people"]) == (6, 1, 2)
    assert body["enough"] is False
    assert [(t["name"], t["asked"], t["asked_before"], t["people"]) for t in body["topics"]] == [
        ("Move a", 3, 0, 2),
        ("Who is", 2, 0, 2),
    ]
    # The stand-in's example is the first ask it was shown, which is the newest.
    assert body["topics"][0]["example"] == "move a visit, the 3pm one"
    boxes = [
        [(b["box_id"], b["box_name"], b["client"], b["asked"]) for b in t["boxes"]]
        for t in body["topics"]
    ]
    assert boxes[0] == [(ids[X], X, "acme", 3)]
    # Asked once each: which comes first is not promised, only that both are there.
    assert sorted(boxes[1]) == sorted([(ids[DESK], DESK, "globex", 1), (ids[X], X, "acme", 1)])
    assert body["read_at"]


def test_the_model_is_sent_the_asks_and_never_who_said_them(api, fleet, upstream):
    _asked(fleet)

    _group(api)

    (request,) = upstream.requests
    assert request.headers["authorization"] == "Bearer the-fleets-own-key"
    sent = request.content.decode()
    assert "Move a visit for Mrs Alvarez" in sent
    assert "as a test" not in sent  # the owner's turn
    for name in ("ana", "ben", "acme", "agency-x"):
        assert name not in sent


def test_the_call_is_the_fleets_to_pay_and_on_no_agencys_usage(api, fleet):
    _asked(fleet)

    _group(api)

    (row,) = _calls(fleet)
    assert (row["org_id"], row["user_id"], row["model"]) == (ORG, "", FAKE_MODEL)
    assert row["cost_eur_nano"] > 0
    with FleetStore(fleet) as store:
        since = datetime.now(UTC) - timedelta(days=1)
        assert store.architect_spend(ORG, since=since).eur_nano == 0  # the Architect's own
        assert store.architect_spend(ORG, since=since, purpose=topics.PURPOSE).eur_nano > 0
        assert store._conn.execute("SELECT COUNT(*) AS n FROM usage").fetchone()["n"] == 0


def test_an_ask_just_said_waits_for_the_door_to_have_recorded_it(api, fleet, upstream):
    _said(fleet, "Move a visit now", ago=timedelta(seconds=5))
    _said(fleet, "Move a visit then", ago=timedelta(seconds=5))

    assert _group(api) == "nothing"

    assert upstream.requests == []
    assert _topics(api).json()["asks"] == 0


def test_with_nothing_new_no_call_is_made(api, fleet, upstream):
    _asked(fleet)
    _group(api)

    assert _group(api) == "nothing"

    assert len(upstream.requests) == 1


def test_a_later_ask_joins_the_topic_that_exists(api, fleet, upstream):
    _asked(fleet)
    _group(api)
    _said(fleet, "Move a visit once more", by="cleo")

    assert _group(api) == "done"

    body = _topics(api).json()
    assert [(t["name"], t["asked"], t["people"]) for t in body["topics"]][0] == ("Move a", 4, 3)
    assert len({t["id"] for t in body["topics"]}) == 2
    # The greeting nothing fitted was shown again beside the new ask, and still fits nothing.
    assert body["unmatched"] == 1
    assert "Hello there" in upstream.requests[-1].content.decode()


def test_an_ask_that_fits_nothing_is_shown_a_few_times_and_then_left(api, fleet, upstream):
    _said(fleet, "Hello there")
    for n in range(topics.MAX_TRIES + 2):
        _said(fleet, f"Question number {n} about nothing")
        _group(api)

    shown = [r.content.decode().count("Hello there") for r in upstream.requests]
    assert shown == [1] * topics.MAX_TRIES + [0, 0]


def test_the_period_before_is_counted_for_a_trend(api, fleet):
    for _ in range(2):
        _said(fleet, "Move a visit please", ago=timedelta(days=40))
    for _ in range(3):
        _said(fleet, "Move a visit please")
    _group(api)

    month = _topics(api, days=30).json()
    quarter = _topics(api, days=90).json()
    week = _topics(api, days=7).json()

    assert [(t["asked"], t["asked_before"]) for t in month["topics"]] == [(3, 2)]
    assert [(t["asked"], t["asked_before"]) for t in quarter["topics"]] == [(5, 0)]
    assert [(t["asked"], t["asked_before"]) for t in week["topics"]] == [(3, 0)]
    assert month["asks"] == 3 and quarter["asks"] == 5


def test_only_one_clients_or_one_agents_asks(api, fleet):
    _asked(fleet)
    _group(api)
    ids = _ids(fleet)

    globex = _topics(api, client="globex").json()
    desk = _topics(api, box=ids[DESK]).json()
    nobody = _topics(api, client="initech").json()

    assert (globex["asks"], [(t["name"], t["asked"]) for t in globex["topics"]]) == (
        1,
        [("Who is", 1)],
    )
    assert desk["topics"] == globex["topics"]
    assert (nobody["asks"], nobody["topics"]) == (0, [])


def test_ten_asks_are_enough_to_say_what_is_asked_most(api, fleet):
    for n in range(topics.ENOUGH_ASKS):
        _said(fleet, f"Move a visit number {n}")
    _group(api)

    assert _topics(api).json()["enough"] is True


def test_a_period_nobody_offers_is_refused(api):
    assert _topics(api, days=14).status_code == 422


# -- when it cannot run --------------------------------------------------------------


def test_past_its_allowance_an_agency_keeps_its_topics_and_no_call_goes_out(
    api, fleet, upstream, monkeypatch
):
    _asked(fleet)
    _group(api)
    monkeypatch.setenv("FLOTTA_TOPICS_MONTHLY_EUR", "0.000001")
    _said(fleet, "Move a visit again")
    _said(fleet, "Move a visit again and again")

    assert _group(api) == "capped"

    body = _topics(api).json()
    assert len(upstream.requests) == 1
    assert body["outcome"] == "capped"
    # Still counted, and under no topic until a month with allowance left.
    assert (body["asks"], body["unmatched"]) == (8, 3)
    assert [t["asked"] for t in body["topics"]] == [3, 2]
    monkeypatch.delenv("FLOTTA_TOPICS_MONTHLY_EUR")
    assert _group(api) == "done"
    assert _topics(api).json()["topics"][0]["asked"] == 5


def test_the_architects_spend_does_not_use_this_allowance(api, fleet, upstream, monkeypatch):
    with FleetStore(fleet) as store:
        store.record_architect_usage(
            org=ORG,
            user_id="u-1",
            model=FAKE_MODEL,
            upstream="custom",
            tokens_in=10_000_000,
            tokens_out=10_000_000,
            idempotency_key="a-big-one",
            eur_per_usd=Decimal("1"),
        )
    _asked(fleet)

    assert _group(api) == "done"


def test_a_fleet_with_no_key_for_it_groups_nothing(fleet, upstream, monkeypatch):
    monkeypatch.delenv(architect.KEY_ENV, raising=False)
    _asked(fleet)
    with _app(fleet, upstream) as api:
        assert _group(api) == "no_key"

        body = _topics(api).json()
    assert upstream.requests == []
    assert (body["asks"], body["unmatched"], body["topics"], body["outcome"]) == (
        6,
        6,
        [],
        "no_key",
    )


class _Says(httpx.AsyncBaseTransport):
    def __init__(self, status=200, content="I would rather not."):
        self.status, self.content, self.requests = status, content, []

    async def handle_async_request(self, request):
        await request.aread()
        self.requests.append(request)
        message = {"role": "assistant", "content": self.content}
        return httpx.Response(self.status, json={"choices": [{"message": message}]})


@pytest.mark.parametrize(
    ("status", "outcome"), [(200, "unreadable"), (500, "refused"), (402, "refused")]
)
def test_a_reply_that_is_no_grouping_leaves_the_asks_waiting(fleet, keyed, status, outcome):
    _asked(fleet)
    model = _Says(status)
    with _app(fleet, model) as api:
        assert _group(api) == outcome

        body = _topics(api).json()
        assert (body["unmatched"], body["topics"], body["outcome"]) == (6, [], outcome)
        # Nothing was learnt about them, so they are no nearer being left alone.
        model.content = '{"topics": []}'
        model.status = 200
        _said(fleet, "One more thing")
        assert _group(api) == "done"
    with FleetStore(fleet) as store:
        tries = [r["tries"] for r in store._conn.execute("SELECT tries FROM topic_asks")]
    assert sorted(tries) == [1] * 7


def test_an_answer_with_no_count_is_priced_from_its_size_and_never_free(fleet, keyed):
    _asked(fleet)
    with _app(fleet, _Says(200, '{"topics": []}')) as api:
        _group(api)

    (row,) = _calls(fleet)
    assert row["estimated"] == 1
    assert row["tokens_in"] > 0 and row["cost_eur_nano"] > 0


def test_an_endpoint_that_cannot_be_reached_leaves_the_asks_waiting(fleet, keyed):
    _asked(fleet)
    with _app(fleet, FakeUpstream(unreachable=True)) as api:
        assert _group(api) == "unreachable"

        assert _topics(api).json()["unmatched"] == 6
    assert _calls(fleet) == []


# -- whose it is ---------------------------------------------------------------------


def test_an_agencys_own_people_read_it(api, fleet):
    _asked(fleet)
    _group(api)

    for headers in (OWNER, MEMBER):
        assert _topics(api, headers).status_code == 200


@pytest.mark.parametrize("headers", [ANA, VIEWER, THEIR_OWNER], ids=["user", "viewer", "other"])
def test_a_clients_person_and_another_agency_are_told_there_is_no_such_org(api, fleet, headers):
    _asked(fleet)
    _group(api)
    topic = _topics(api).json()["topics"][0]["id"]

    assert _topics(api, headers).status_code == 404
    assert api.get(f"/api/orgs/{ORG}/topics/{topic}/asks", headers=headers).status_code == 404
    assert api.put(f"/api/orgs/{ORG}/topics", json={"on": False}, headers=headers).status_code in (
        403,
        404,
    )
    assert _topics(api).json()["on"] is True


def test_one_agencys_asks_are_never_in_anothers_topics(api, fleet):
    _asked(fleet)
    _said(fleet, "Move a visit for our client", box=Y)
    _said(fleet, "Move a visit for our other client", box=Y)
    _group(api)
    _group(api, OTHER)

    ours = _topics(api).json()
    theirs = _topics(api, THEIR_OWNER, org=OTHER).json()

    assert (ours["asks"], theirs["asks"]) == (6, 2)
    assert [(t["name"], t["asked"]) for t in theirs["topics"]] == [("Move a", 2)]
    assert {t["id"] for t in ours["topics"]}.isdisjoint(t["id"] for t in theirs["topics"])
    topic = theirs["topics"][0]["id"]
    assert api.get(f"/api/orgs/{ORG}/topics/{topic}/asks", headers=OWNER).status_code == 404


def test_the_asks_under_a_topic_newest_first_in_the_persons_own_words(api, fleet):
    note = "⟦flotta: requests⟧\nFrom Flotta.\n- “Fix”: done\n⟦/flotta⟧\n\n"
    _said(fleet, "Move a visit for Mrs Alvarez", ago=timedelta(hours=3))
    _said(fleet, f"{note}Move a visit to Friday", by="ben", ago=timedelta(hours=2))
    _group(api)
    topic = _topics(api).json()["topics"][0]["id"]

    answer = api.get(f"/api/orgs/{ORG}/topics/{topic}/asks", headers=MEMBER)

    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["topic"] == {"id": topic, "name": "Move a"}
    assert [a["said"] for a in body["asks"]] == [
        "Move a visit to Friday",
        "Move a visit for Mrs Alvarez",
    ]
    assert {a["box_id"] for a in body["asks"]} == {_ids(fleet)[X]}
    assert {a["client"] for a in body["asks"]} == {"acme"}
    assert api.get(f"/api/orgs/{ORG}/topics/tp-nope/asks", headers=OWNER).status_code == 404


# -- the switch ----------------------------------------------------------------------


def test_only_its_owner_turns_it_off(api):
    assert api.put(f"/api/orgs/{ORG}/topics", json={"on": False}, headers=MEMBER).status_code == 403
    assert api.put(f"/api/orgs/{ORG}/topics", json={"on": "no"}, headers=OWNER).status_code == 422
    assert _topics(api).json()["on"] is True


def test_off_deletes_what_was_kept_and_stops_the_run(api, fleet, upstream):
    _asked(fleet)
    _group(api)

    answer = api.put(f"/api/orgs/{ORG}/topics", json={"on": False}, headers=OWNER)

    assert answer.json() == {"org": ORG, "on": False}
    body = _topics(api).json()
    assert (body["on"], body["asks"], body["topics"], body["read_at"]) == (False, 0, [], None)
    with FleetStore(fleet) as store:
        for table in ("topics", "topic_asks", "org_topic_runs"):
            left = store._conn.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE org_id = ?", (ORG,)
            ).fetchone()
            assert left["n"] == 0, table
        assert ORG not in topics.due(store, now=datetime.now(UTC), every_s=60)
        assert OTHER in topics.due(store, now=datetime.now(UTC), every_s=60)
    # Even run by hand, an agency that is off has nothing read and nothing sent.
    assert _group(api) == "nothing"
    assert len(upstream.requests) == 1
    assert _topics(api).json()["asks"] == 0


def test_on_again_starts_from_the_runs_there_are(api, fleet):
    _asked(fleet)
    _group(api)
    api.put(f"/api/orgs/{ORG}/topics", json={"on": False}, headers=OWNER)

    api.put(f"/api/orgs/{ORG}/topics", json={"on": True}, headers=OWNER)
    _group(api)

    assert [t["asked"] for t in _topics(api).json()["topics"]] == [3, 2]


# -- who is due ----------------------------------------------------------------------


def test_an_org_is_due_once_a_day_and_only_while_it_is_active(api, fleet):
    now = datetime.now(UTC)
    with FleetStore(fleet) as store:
        store.create_org("waiting", "Waiting", status="pending")
        assert set(topics.due(store, now=now, every_s=86_400)) == {"default", ORG, OTHER}
    _group(api)
    with FleetStore(fleet) as store:
        assert ORG not in topics.due(store, now=now + timedelta(hours=23), every_s=86_400)
        assert ORG in topics.due(store, now=now + timedelta(hours=25), every_s=86_400)


def test_the_loop_runs_each_org_that_is_due_and_outlives_one_that_fails(fleet):
    import asyncio

    ran = []

    async def run(org_id):
        ran.append(org_id)
        if org_id == ORG:
            raise RuntimeError("the model fell over")
        return "done"

    asyncio.run(topics.run_topics_loop(lambda: FleetStore(fleet), run=run, tick_s=0, max_ticks=2))

    assert ran == ["default", ORG, OTHER] * 2
