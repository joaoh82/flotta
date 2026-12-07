"""The agency's routes for an embed's actions (FLOTTA-296).

The tenant 404 for another org's agent is swept with every box route in
`test_tenancy.py`. Here: the secret shown once and kept sealed, the plan's
cap, a client's people kept out, a connector's checks, and the test call.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from flotta import alerts
from flotta.control.app import create_app
from flotta.control.test_app import _uncatalogued, _unchecked
from flotta.control.test_embeds_api import BOX, CLIENT_MEMBER, KEY, OWNER, fleet  # noqa: F401
from flotta.embed import actions as act
from flotta.embed.test_actions import PUBLIC, Hook, _public
from flotta.store import FleetStore

HOOK = "https://hooks.agency.example/flotta"
ACTION = {
    "name": "handoff_candidate",
    "title": "Hand off the candidate",
    "description": "When a screening interview is over, send the result to the ATS.",
    "schema": {
        "type": "object",
        "properties": {
            "passed": {"type": "boolean"},
            "summary": {"type": "string"},
            "score": {"type": "integer", "minimum": 0, "maximum": 10},
        },
        "required": ["passed", "summary"],
    },
    "target": {"kind": "webhook", "url": HOOK},
}
ROUTE = f"/api/boxes/{BOX}/embed/actions"


@pytest.fixture
def hook():
    return Hook(200)


@pytest.fixture
def api(fleet, hook, monkeypatch):  # noqa: F811
    # Secrets are sealed with the process's key, as `mcp` connections are.
    monkeypatch.setenv("FLOTTA_SIGNING_KEY", KEY)
    monkeypatch.delenv("FLOTTA_SECRETS_KEY", raising=False)
    app = create_app(
        store_factory=lambda: FleetStore(fleet),
        run_loop=False,
        background=False,
        signing_key=KEY,
        reachable=_unchecked,
        known_model=_uncatalogued,
        embed_action_transport=hook.transport(),
        embed_action_resolve=_public,
    )
    with TestClient(app) as client:
        yield client


def _create(api, body=None):
    answer = api.post(ROUTE, json=body or ACTION, headers=OWNER)
    assert answer.status_code == 201, answer.text
    return answer.json()


def test_a_webhook_actions_secret_is_shown_once_and_kept_sealed(api, fleet):  # noqa: F811
    made = _create(api)
    secret = made.pop("secret")
    assert secret.startswith("whsec_")
    assert made["target"] == {"kind": "webhook", "url": HOOK, "has_secret": True}
    assert made["schema"]["additionalProperties"] is False
    for answer in (
        api.get(ROUTE, headers=OWNER),
        api.get(f"{ROUTE}/handoff_candidate", headers=OWNER),
    ):
        assert answer.status_code == 200
        assert secret not in answer.text and 'secret"' not in answer.text.replace('has_secret"', "")
    assert api.get(ROUTE, headers=OWNER).json()["max"] == 15
    with FleetStore(fleet) as store:
        stored = store.embed_action(store.get_box_by_name(BOX).id, "handoff_candidate")
    assert stored.secret and secret not in stored.secret

    rotated = api.post(f"{ROUTE}/handoff_candidate/rotate-secret", headers=OWNER)
    assert rotated.status_code == 200
    assert rotated.json()["secret"].startswith("whsec_") and rotated.json()["secret"] != secret


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"name": "search_knowledge"}, 422),
        ({"name": "Has Spaces"}, 422),
        ({"description": ""}, 422),
        ({"schema": {"type": "object", "properties": {"x": {"$ref": "#/x"}}}}, 422),
        ({"target": {"kind": "webhook", "url": "http://hooks.agency.example/x"}}, 422),
        ({"target": {"kind": "webhook", "url": "https://10.0.0.7/x"}}, 422),
        ({"target": {"kind": "email", "to": "a@b.example"}}, 422),
    ],
)
def test_an_action_that_cannot_be_kept_is_refused(api, change, status):
    answer = api.post(ROUTE, json={**ACTION, **change}, headers=OWNER)
    assert answer.status_code == status, answer.text


def test_changing_disabling_and_removing_an_action(api):
    _create(api)
    assert api.post(ROUTE, json=ACTION, headers=OWNER).status_code == 409
    changed = api.put(
        f"{ROUTE}/handoff_candidate",
        json={"enabled": False, "title": "Send to the ATS"},
        headers=OWNER,
    )
    assert changed.status_code == 200, changed.text
    assert (changed.json()["enabled"], changed.json()["title"]) == (False, "Send to the ATS")
    renamed = api.put(f"{ROUTE}/handoff_candidate", json={"name": "other"}, headers=OWNER)
    assert renamed.status_code == 422
    assert api.delete(f"{ROUTE}/handoff_candidate", headers=OWNER).status_code == 200
    assert api.get(f"{ROUTE}/handoff_candidate", headers=OWNER).status_code == 404


def test_the_plans_cap_holds_on_create(api, fleet):  # noqa: F811
    with FleetStore(fleet) as store:
        store.set_org_embed_caps("agency-x", {"actions": 1})
    _create(api)
    answer = api.post(ROUTE, json={**ACTION, "name": "second_one"}, headers=OWNER)
    assert answer.status_code == 409
    assert "1 actions" in answer.json()["detail"]


def test_a_clients_people_manage_no_action(api):
    assert api.post(ROUTE, json=ACTION, headers=CLIENT_MEMBER).status_code == 403
    assert api.get(ROUTE, headers=CLIENT_MEMBER).status_code == 403


def test_a_test_call_is_signed_marked_and_recorded_with_no_conversation(api, hook):
    secret = _create(api)["secret"]
    answer = api.post(f"{ROUTE}/handoff_candidate/test", headers=OWNER)
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "succeeded"
    (request,) = hook.requests
    assert request.url.host == PUBLIC
    assert alerts.verify_signature(secret, request.headers[act.SIGNATURE_HEADER], request.content)
    body = json.loads(request.content)
    assert body["test"] is True and body["conversation_id"] is None
    assert body["fields"] == {"passed": True, "summary": "sample summary", "score": 0}

    given = api.post(
        f"{ROUTE}/handoff_candidate/test",
        json={"fields": {"passed": False, "summary": "Not yet."}},
        headers=OWNER,
    )
    assert given.json()["status"] == "succeeded"
    bad = api.post(
        f"{ROUTE}/handoff_candidate/test", json={"fields": {"passed": "no"}}, headers=OWNER
    )
    assert bad.status_code == 422

    runs = api.get(f"/api/boxes/{BOX}/embed/action-runs", headers=OWNER).json()["runs"]
    assert [(r["test"], r["status"], r["conversation_id"]) for r in runs] == [
        (True, "succeeded", None),
        (True, "succeeded", None),
    ]
    assert secret not in json.dumps(runs)


def test_a_connector_action_is_checked_when_it_is_made(api, monkeypatch):
    from flotta.mcp_library import catalogue_entry, entry

    item = entry("airtable")
    assert item is not None
    monkeypatch.setenv("FLOTTA_MCP_SERVERS", json.dumps([catalogue_entry(item, {})]))
    target = {"kind": "connector", "server": "airtable", "tool": "list_records_for_table"}
    answer = api.post(ROUTE, json={**ACTION, "target": target}, headers=OWNER)
    assert answer.status_code == 422 and "only reads" in answer.json()["detail"]
    target["tool"] = "create_records_for_table"
    answer = api.post(ROUTE, json={**ACTION, "target": target}, headers=OWNER)
    assert answer.status_code == 422 and "isn't granted" in answer.json()["detail"]
    target["server"] = "nowhere"
    answer = api.post(ROUTE, json={**ACTION, "target": target}, headers=OWNER)
    assert answer.status_code == 422 and "no connector" in answer.json()["detail"]


def test_a_webhook_action_is_stored_with_its_secret_in_one_step(api, monkeypatch):
    """Never an enabled action without a secret, for a visitor's turn to find."""
    stored: list[object] = []
    create = FleetStore.create_embed_action

    def spy(self, box_id, **kwargs):
        stored.append(kwargs.get("secret"))
        return create(self, box_id, **kwargs)

    monkeypatch.setattr(FleetStore, "create_embed_action", spy)
    _create(api)
    assert len(stored) == 1 and isinstance(stored[0], str) and stored[0]


def test_an_action_whose_secret_cannot_be_sealed_is_not_made(api, fleet, monkeypatch):  # noqa: F811
    monkeypatch.delenv("FLOTTA_SIGNING_KEY")
    answer = api.post(ROUTE, json=ACTION, headers=OWNER)
    assert answer.status_code == 503
    with FleetStore(fleet) as store:
        assert store.embed_actions(store.get_box_by_name(BOX).id) == []


# -- what the Actions list and the conversation history read (FLOTTA-297) ----------


def _ran(store, action, conversation, status, *, at, test=False, error=None):
    """One run of `action` in `conversation` (or a test), ended as `status`."""
    import uuid

    run, started = store.begin_embed_action_run(
        action,
        idempotency_key=f"eak-{uuid.uuid4().hex}",
        request={"fields": {"passed": True, "summary": "ok"}, "test": test, "url": HOOK},
        conversation_id=conversation.id if conversation is not None else None,
        turn_id=None,
        test=test,
        now=at,
    )
    assert started == "new"
    if status != "running":
        store.finish_embed_action_run(
            run.id,
            status,
            attempts=1,
            result="HTTP 200" if status == "succeeded" else None,
            error=error or ("HTTP 500" if status == "failed" else None),
            now=at,
        )
    return run


def test_the_actions_list_says_each_ones_last_run_and_its_day(api, fleet):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    _create(api)
    _create(api, {**ACTION, "name": "send_quote", "title": "Send a quote"})
    _create(api, {**ACTION, "name": "never_used", "title": "Never used"})
    now = datetime.now(UTC)
    with FleetStore(fleet) as store:
        box = store.get_box_by_name(BOX)
        handoff = store.embed_action(box.id, "handoff_candidate")
        quote = store.embed_action(box.id, "send_quote")
        c = store.open_embed_conversation(
            box.id, visitor_id="visitor-0000000000000001", origin="https://shop.example"
        )
        _ran(store, handoff, c, "succeeded", at=now - timedelta(days=2))
        _ran(store, handoff, c, "succeeded", at=now - timedelta(minutes=5))
        _ran(store, handoff, None, "succeeded", at=now - timedelta(minutes=4), test=True)
        _ran(store, quote, c, "failed", at=now - timedelta(minutes=3))
        # A refusal at a cap sent nothing: it is no call the day cap counts.
        _ran(store, quote, c, "failed", at=now - timedelta(minutes=2), error="capped: at most 1")

    listed = api.get(ROUTE, headers=OWNER).json()
    by_name = {a["name"]: a for a in listed["actions"]}
    assert listed["calls_24h"] == 2
    assert listed["calls_day"] == 200 and listed["calls_conversation"] == 20
    assert by_name["handoff_candidate"]["calls_24h"] == 1
    # The newest run, a test included.
    assert by_name["handoff_candidate"]["last_run"]["test"] is True
    assert by_name["send_quote"]["calls_24h"] == 1
    assert by_name["send_quote"]["last_run"]["error"] == "capped: at most 1"
    assert by_name["never_used"] == {**by_name["never_used"], "calls_24h": 0, "last_run": None}
    assert "whsec_" not in json.dumps(listed)

    # One action's own runs, tests included, newest first.
    runs = api.get(
        f"/api/boxes/{BOX}/embed/action-runs?action=handoff_candidate", headers=OWNER
    ).json()["runs"]
    assert [r["test"] for r in runs] == [True, False, False]
    assert {r["action"] for r in runs} == {"handoff_candidate"}
    gone = api.get(f"/api/boxes/{BOX}/embed/action-runs?action=nothing_here", headers=OWNER)
    assert gone.status_code == 404


def test_conversations_filter_count_and_say_their_actions(api, fleet):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from flotta.control.test_embeds_api import _limit, _turn

    _limit(api, 1)
    api.put(f"/api/boxes/{BOX}/embed", json={"enabled": True}, headers=OWNER)
    _create(api)
    now = datetime.now(UTC)
    with FleetStore(fleet) as store:
        box = store.get_box_by_name(BOX)
        handoff = store.embed_action(box.id, "handoff_candidate")

        def conversation(i):
            return store.open_embed_conversation(
                box.id, visitor_id=f"visitor-{i:016d}", origin="https://shop.example"
            )

        acted = conversation(1)
        _turn(store, acted, "Can I book?", "done")
        # A second apart: at the same instant their order would fall to their
        # random ids, and the detail below reads them oldest first.
        _ran(store, handoff, acted, "succeeded", at=now - timedelta(seconds=1))
        _ran(store, handoff, acted, "failed", at=now)
        quiet = conversation(2)
        _turn(store, quiet, "Hours?", "done")
        cut = conversation(3)
        _turn(store, cut, "Parking?", "interrupted")
        live = conversation(4)
        _turn(store, live, "Hello?", "running")
        # Last active long ago.
        old = conversation(5)
        _turn(store, old, "Old?", "done")
        store._conn.execute(
            "UPDATE embed_conversations SET last_at = ? WHERE id = ?",
            ((now - timedelta(days=40)).isoformat(), old.id),
        )

    def listed(query=""):
        answer = api.get(f"/api/boxes/{BOX}/embed/conversations{query}", headers=OWNER)
        assert answer.status_code == 200, answer.text
        return answer.json()

    every = listed()
    assert every["total"] == 5
    rows = {c["id"]: c for c in every["conversations"]}
    assert rows[acted.id]["actions"] == {"succeeded": 1, "failed": 1, "running": 0}
    assert rows[quiet.id]["actions"] == {"succeeded": 0, "failed": 0, "running": 0}

    with_actions = listed("?actions=true")
    assert with_actions["total"] == 1
    assert [c["id"] for c in with_actions["conversations"]] == [acted.id]
    since = (now - timedelta(days=30)).isoformat().replace("+00:00", "Z")
    recent = listed(f"?since={since}")
    assert recent["total"] == 4 and old.id not in {c["id"] for c in recent["conversations"]}
    assert listed(f"?until={since}")["total"] == 1
    assert {c["id"] for c in listed("?status=answered")["conversations"]} == {
        acted.id,
        quiet.id,
        old.id,
    }
    assert [c["id"] for c in listed("?status=cut_short")["conversations"]] == [cut.id]
    assert [c["id"] for c in listed("?status=in_progress")["conversations"]] == [live.id]
    # Pages hold the filter, and so does the total.
    first = listed("?status=answered&limit=2")
    assert first["total"] == 3 and len(first["conversations"]) == 2
    rest = listed(f"?status=answered&limit=2&before={first['next']}")
    assert len(rest["conversations"]) == 1 and rest["total"] == 3
    # A `+` sent unencoded arrives as a space, and is read as the `+` it was.
    bare = (now - timedelta(days=30)).isoformat()
    assert "+00:00" in bare and listed(f"?since={bare}")["total"] == 4
    # Past the first or last instant once its offset is applied: refused, not a 500.
    for bad in (
        "status=lost",
        "since=yesterday",
        "since=0001-01-01T00:00:00%2B05:00",
        "until=9999-12-31T23:59:59-05:00",
    ):
        refused = api.get(f"/api/boxes/{BOX}/embed/conversations?{bad}", headers=OWNER)
        assert refused.status_code == 422

    # The conversation itself carries its action runs, oldest first, no secret.
    one = api.get(f"/api/boxes/{BOX}/embed/conversations/{acted.id}", headers=OWNER).json()
    assert [r["status"] for r in one["action_runs"]] == ["succeeded", "failed"]
    assert one["action_runs"][0]["request"]["fields"] == {"passed": True, "summary": "ok"}
    assert (
        api.get(f"/api/boxes/{BOX}/embed/conversations/{quiet.id}", headers=OWNER).json()[
            "action_runs"
        ]
        == []
    )
    # Deleting a conversation takes its runs with it.
    api.delete(f"/api/boxes/{BOX}/embed/conversations/{acted.id}", headers=OWNER)
    left = api.get(f"/api/boxes/{BOX}/embed/action-runs", headers=OWNER).json()["runs"]
    assert acted.id not in {r["conversation_id"] for r in left}
