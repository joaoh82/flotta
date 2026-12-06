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
