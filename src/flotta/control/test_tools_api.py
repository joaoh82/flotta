"""An agent's tools (FLOTTA-284): who makes them, who is shown them, whose they are."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from flotta import agent_tools
from flotta.auth import scopes_for_role
from flotta.control import test_tenancy
from flotta.control.app import create_app
from flotta.control.test_tenancy import KEY, X, Y, _bearer, _ids, _uncatalogued, _unchecked
from flotta.store import FleetStore

ORG, OTHER = "agency-x", "agency-y"
DESK = "desk--globex--agency-x"
TOOL = {
    "name": "Move a visit",
    "description": "Move or cancel a visit",
    "icon": "calendar",
    "prompt": "Move {Patient}'s visit to {New day}.",
    "fields": [{"label": "Patient"}, {"label": "New day", "kind": "date"}],
    "topic_id": "tp-1",
}


def _person(subject, role="client_user", org=ORG, client="acme"):
    confined = client if role.startswith("client") else None
    claims = {"org": org, "subject": subject, **({"client": confined} if confined else {})}
    return _bearer(*scopes_for_role(role, client=confined), **claims)


OWNER = _person("olivia", "owner")
MEMBER = _person("max", "member")
ANA = _person("ana")
GLOBEX = _person("gus", client="globex")
VIEWER = _person("vera", "client_viewer")
THEIR_OWNER = _person("otto", "owner", org=OTHER)


@pytest.fixture
def fleet(tmp_path):
    path = test_tenancy.fleet.__wrapped__(tmp_path)
    with FleetStore(path) as store:
        store.create_client(ORG, "globex", "Globex")
        box = store.create_box("desk", org=ORG, client="globex")
        store.update_box_status(box.id, "running", endpoint="fly://flotta-desk/m1")
    return path


@pytest.fixture
def api(fleet):
    app = create_app(
        store_factory=lambda: FleetStore(fleet),
        run_loop=False,
        background=False,
        signing_key=KEY,
        reachable=_unchecked,
        known_model=_uncatalogued,
    )
    with TestClient(app) as client:
        yield client


def _add(api, box=X, headers=OWNER, **change):
    return api.post(f"/api/boxes/{box}/tools", json={**TOOL, **change}, headers=headers)


def _names(answer):
    assert answer.status_code == 200, answer.text
    return [t["name"] for t in answer.json()["tools"]]


def test_an_agencys_people_give_an_agent_a_tool(api, fleet):
    answer = _add(api, headers=MEMBER)

    assert answer.status_code == 201, answer.text
    tool = answer.json()["tool"]
    assert tool["id"].startswith("tl-")
    assert tool["box_id"] == _ids(fleet)[X]
    assert (tool["name"], tool["icon"], tool["topic_id"]) == ("Move a visit", "calendar", "tp-1")
    assert tool["fields"] == [
        {"label": "Patient", "kind": "text", "required": True},
        {"label": "New day", "kind": "date", "required": True},
    ]
    events = api.get(f"/api/boxes/{X}/events", headers=OWNER).json()["events"]
    assert [e["type"] for e in events if e["type"].startswith("tool_")] == ["tool_added"]


def test_a_tool_that_is_not_one_is_refused_and_nothing_is_kept(api):
    assert _add(api, prompt="").status_code == 422
    assert _add(api, icon="https://evil.example/x.svg").status_code == 422
    assert _names(api.get(f"/api/boxes/{X}/tools", headers=OWNER)) == []


def test_whoever_may_talk_to_an_agent_is_shown_its_tools_and_not_where_they_came_from(api):
    _add(api)

    for headers in (ANA, OWNER, MEMBER):
        assert _names(api.get(f"/api/boxes/{X}/tools", headers=headers)) == ["Move a visit"]
    shown = api.get(f"/api/boxes/{X}/tools", headers=ANA).json()["tools"][0]
    assert shown["prompt"] == TOOL["prompt"]
    assert "topic_id" not in shown and "updated_at" not in shown


def test_a_clients_viewer_cannot_talk_to_an_agent_and_is_shown_no_tools(api):
    _add(api)

    assert _names(api.get(f"/api/boxes/{X}/tools", headers=VIEWER)) == []
    assert _names(api.get("/api/tools", headers=VIEWER)) == []


@pytest.mark.parametrize("headers", [ANA, VIEWER, GLOBEX], ids=["user", "viewer", "other client"])
def test_a_clients_people_make_and_change_no_tools(api, headers):
    made = _add(api).json()["tool"]["id"]

    assert _add(api, headers=headers).status_code in (403, 404)
    path = f"/api/boxes/{X}/tools/{made}"
    assert api.put(path, json={**TOOL, "name": "Mine"}, headers=headers).status_code in (403, 404)
    assert api.delete(path, headers=headers).status_code in (403, 404)
    assert _names(api.get(f"/api/boxes/{X}/tools", headers=OWNER)) == ["Move a visit"]


def test_the_home_read_lists_the_tools_of_the_agents_a_caller_may_see(api, fleet):
    _add(api)
    _add(api, box=DESK, name="Report a problem")
    _add(api, box=Y, headers=THEIR_OWNER, name="Theirs")

    assert sorted(_names(api.get("/api/tools", headers=OWNER))) == [
        "Move a visit",
        "Report a problem",
    ]
    assert _names(api.get("/api/tools", headers=ANA)) == ["Move a visit"]
    assert _names(api.get("/api/tools", headers=GLOBEX)) == ["Report a problem"]
    assert _names(api.get("/api/tools", headers=THEIR_OWNER)) == ["Theirs"]


def test_another_clients_and_another_agencys_agent_is_no_agent(api):
    _add(api)

    for headers in (GLOBEX, THEIR_OWNER):
        assert api.get(f"/api/boxes/{X}/tools", headers=headers).status_code == 404
    assert _add(api, headers=THEIR_OWNER).status_code == 404


def test_a_tool_is_replaced_whole_and_keeps_the_topic_it_came_from(api):
    made = _add(api).json()["tool"]["id"]

    answer = api.put(
        f"/api/boxes/{X}/tools/{made}",
        json={"name": "Move it", "prompt": "Move the visit."},
        headers=OWNER,
    )

    assert answer.status_code == 200, answer.text
    tool = answer.json()["tool"]
    assert (tool["name"], tool["prompt"], tool["fields"], tool["description"]) == (
        "Move it",
        "Move the visit.",
        [],
        "",
    )
    assert tool["topic_id"] == "tp-1"
    bad = api.put(f"/api/boxes/{X}/tools/{made}", json={"name": "x"}, headers=OWNER)
    assert bad.status_code == 422


def test_a_tool_is_changed_and_removed_only_through_its_own_agent(api, fleet):
    made = _add(api).json()["tool"]["id"]

    wrong = f"/api/boxes/{DESK}/tools/{made}"
    assert api.put(wrong, json=TOOL, headers=OWNER).status_code == 404
    assert api.delete(wrong, headers=OWNER).status_code == 404
    assert api.put(f"/api/boxes/{X}/tools/tl-nope", json=TOOL, headers=OWNER).status_code == 404
    assert _names(api.get(f"/api/boxes/{X}/tools", headers=OWNER)) == ["Move a visit"]

    gone = api.delete(f"/api/boxes/{X}/tools/{made}", headers=OWNER)

    assert gone.json() == {"removed": made}
    assert _names(api.get(f"/api/boxes/{X}/tools", headers=OWNER)) == []
    assert api.delete(f"/api/boxes/{X}/tools/{made}", headers=OWNER).status_code == 404


def test_an_agent_has_a_dozen_tools_and_no_more(api):
    for n in range(agent_tools.MAX_TOOLS):
        assert _add(api, name=f"Tool {n}").status_code == 201

    refused = _add(api, name="One more")

    assert refused.status_code == 409
    assert "at most 12" in refused.json()["detail"]
    assert len(_names(api.get(f"/api/boxes/{X}/tools", headers=OWNER))) == agent_tools.MAX_TOOLS
    # The other agent's count is its own.
    assert _add(api, box=DESK).status_code == 201


def test_a_destroyed_agents_tools_are_not_listed_and_it_gets_none(api, fleet):
    _add(api)
    with FleetStore(fleet) as store:
        store.update_box_status(_ids(fleet)[X], "torn_down")

    assert _names(api.get("/api/tools", headers=OWNER)) == []
    assert _add(api).status_code in (404, 409)
