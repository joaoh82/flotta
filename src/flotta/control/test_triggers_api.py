"""The schedules API (FLOTTA-148, M14.3): an agent's triggers, for its agency.

The 404 for another org's agent is the tenancy sweep's (`BOX_ROUTES` in
`test_tenancy.py`, `test_route_scope.py`); these are the answers particular to
triggers: a schedule is checked as the store checks it, it says when it fires
next, and a client's people neither see nor change one.
"""

from __future__ import annotations

import pytest

from flotta.auth import SCOPE_BOX_CHAT, SCOPE_FLEET_READ, SCOPE_FLEET_WRITE
from flotta.control import test_tenancy
from flotta.control.test_tenancy import X, Y, _bearer, _ids

AGENCY = {"org": "agency-x"}
WRITER = _bearer(SCOPE_FLEET_WRITE, SCOPE_FLEET_READ, **AGENCY)

fleet = test_tenancy.fleet
api = test_tenancy.api


def _add(api, box=X, headers=None, **body):
    body = {"cron": "0 8 * * 1-5", "tz": "Europe/Lisbon", "prompt": "Morning summary.", **body}
    return api.post(f"/api/boxes/{box}/triggers", json=body, headers=headers or WRITER)


def test_a_schedule_is_added_and_says_when_it_fires_next(api, fleet):
    added = _add(api)

    assert added.status_code == 201, added.text
    trigger = added.json()
    assert (trigger["kind"], trigger["cron"], trigger["tz"], trigger["enabled"]) == (
        "schedule",
        "0 8 * * 1-5",
        "Europe/Lisbon",
        True,
    )
    assert trigger["box_id"] == _ids(fleet)[X]
    assert trigger["created_by"] == "test"
    assert len(trigger["next"]) == 3
    assert trigger["next"] == sorted(trigger["next"])


def test_an_agents_schedules_are_listed(api):
    trigger = _add(api).json()

    listed = api.get(f"/api/boxes/{X}/triggers", headers=WRITER).json()["triggers"]

    assert [t["id"] for t in listed] == [trigger["id"]]
    assert len(listed[0]["next"]) == 3


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"cron": "*/2 * * * *"}, "5 minutes"),
        ({"cron": "0 8 * *"}, "five fields"),
        ({"tz": "Lisbon"}, "time zone"),
        ({"prompt": ""}, "prompt"),
        ({"kind": "email"}, "schedule or a webhook"),
    ],
)
def test_a_schedule_that_cannot_be_kept_is_a_422(api, body, message):
    answer = _add(api, **body)

    assert answer.status_code == 422
    assert message in answer.json()["detail"]


def test_a_schedule_is_changed_and_turned_off(api):
    trigger = _add(api).json()

    edited = api.patch(
        f"/api/triggers/{trigger['id']}",
        json={"cron": "30 7 * * *", "enabled": False},
        headers=WRITER,
    )

    assert edited.status_code == 200, edited.text
    assert (edited.json()["cron"], edited.json()["enabled"], edited.json()["next"]) == (
        "30 7 * * *",
        False,
        [],
    )
    assert (
        api.patch(
            f"/api/triggers/{trigger['id']}", json={"cron": "* * * * *"}, headers=WRITER
        ).status_code
        == 422
    )


def test_a_schedule_is_removed(api):
    trigger = _add(api).json()

    assert api.delete(f"/api/triggers/{trigger['id']}", headers=WRITER).status_code == 204
    assert api.get(f"/api/boxes/{X}/triggers", headers=WRITER).json()["triggers"] == []
    assert api.delete(f"/api/triggers/{trigger['id']}", headers=WRITER).status_code == 404


def test_another_orgs_schedule_is_not_there(api):
    trigger = _add(api).json()
    stranger = _bearer(SCOPE_FLEET_WRITE, SCOPE_FLEET_READ, org="agency-y")

    for method in ("patch", "delete"):
        answer = getattr(api, method)(
            f"/api/triggers/{trigger['id']}",
            **({"json": {"enabled": False}} if method == "patch" else {}),
            headers=stranger,
        )
        assert answer.status_code == 404, method
    assert _add(api, box=Y, headers=stranger).status_code == 201, "its own agent is fine"


def test_a_sibling_clients_token_does_not_reach_the_schedule(api, fleet):
    from flotta.store import FleetStore

    with FleetStore(fleet) as store:
        store.create_client("agency-x", "globex", "Globex")
    trigger = _add(api).json()
    sibling = _bearer(SCOPE_FLEET_WRITE, SCOPE_FLEET_READ, org="agency-x", client="globex")

    answer = api.patch(f"/api/triggers/{trigger['id']}", json={"enabled": False}, headers=sibling)

    assert answer.status_code == 404


@pytest.mark.parametrize(
    "scopes",
    [{SCOPE_FLEET_READ, SCOPE_BOX_CHAT}, {SCOPE_FLEET_READ}],
    ids=["client_user", "client_viewer"],
)
def test_a_clients_people_neither_see_nor_change_schedules(api, scopes):
    _add(api)
    person = _bearer(*scopes, org="agency-x", client="acme")

    assert _add(api, headers=person).status_code == 403
    assert api.get(f"/api/boxes/{X}/triggers", headers=person).status_code == 403


def test_one_trigger_is_read_by_its_id_and_by_no_one_elses_org(api, fleet):
    """FLOTTA-17: the CLI asks this in each org to learn which has the id, so
    that the act itself goes only to that one."""
    from flotta.store import FleetStore

    trigger = _add(api).json()
    path = f"/api/triggers/{trigger['id']}"
    with FleetStore(fleet) as store:
        store.create_client("agency-x", "globex", "Globex")

    own = api.get(path, headers=WRITER)
    assert own.status_code == 200
    assert own.json()["trigger"]["id"] == trigger["id"]
    assert own.json()["trigger"]["next"], "as the agent's list shows it"

    stranger = _bearer(SCOPE_FLEET_READ, org="agency-y")
    sibling = _bearer(SCOPE_FLEET_READ, org="agency-x", client="globex")
    assert api.get(path, headers=stranger).status_code == 404
    assert api.get(path, headers=sibling).status_code == 404
    assert api.get("/api/triggers/tr-nope", headers=WRITER).status_code == 404

    viewer = _bearer(SCOPE_FLEET_READ, org="agency-x", client="acme")
    assert api.get(path, headers=viewer).status_code == 403, "a client's people see none"


# -- a trigger's name (FLOTTA-286) ----------------------------------------------


def test_a_schedule_and_a_webhook_are_given_a_name(api):
    schedule = _add(api, name="  Morning order summary ")
    hook = _add(api, kind="webhook", cron=None, tz=None, prompt="Qualify.", name="New leads")

    assert schedule.status_code == hook.status_code == 201, (schedule.text, hook.text)
    assert schedule.json()["name"] == "Morning order summary"
    assert hook.json()["name"] == "New leads"
    plain = _add(api).json()
    assert plain["name"] is None, "and one may have none"
    listed = api.get(f"/api/boxes/{X}/triggers", headers=WRITER).json()["triggers"]
    # By id: three made in one instant are listed in the order of their random ids.
    assert {t["id"]: t["name"] for t in listed} == {
        schedule.json()["id"]: "Morning order summary",
        hook.json()["id"]: "New leads",
        plain["id"]: None,
    }


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("Summary\nAnd more", "one line"),
        ("Summary\u2029And more", "one line"),
        # A 422 on every engine: Postgres would otherwise answer a NUL with a 500.
        ("Morning\x00summary", "no control characters"),
        ("x" * 81, "at most 80"),
        (7, "is text"),
    ],
)
def test_a_name_that_cannot_be_kept_is_a_422(api, name, message):
    answer = _add(api, name=name)

    assert answer.status_code == 422
    assert message in answer.json()["detail"]
    trigger = _add(api).json()
    edit = api.patch(f"/api/triggers/{trigger['id']}", json={"name": name}, headers=WRITER)
    assert edit.status_code == 422
    assert message in edit.json()["detail"]


def test_a_name_is_changed_kept_and_taken_away(api):
    trigger = _add(api, name="Morning order summary").json()
    path = f"/api/triggers/{trigger['id']}"

    kept = api.patch(path, json={"enabled": False}, headers=WRITER).json()
    renamed = api.patch(path, json={"name": "Orders at eight"}, headers=WRITER).json()
    cleared = api.patch(path, json={"name": ""}, headers=WRITER).json()
    again = api.patch(path, json={"name": "Orders at eight"}, headers=WRITER).json()
    nulled = api.patch(path, json={"name": None}, headers=WRITER).json()

    assert kept["name"] == "Morning order summary", "an edit that does not mention it"
    assert (renamed["name"], cleared["name"]) == ("Orders at eight", None)
    assert (again["name"], nulled["name"]) == ("Orders at eight", None)


@pytest.mark.parametrize(
    "scopes",
    [{SCOPE_FLEET_READ, SCOPE_BOX_CHAT}, {SCOPE_FLEET_READ}],
    ids=["client_user", "client_viewer"],
)
def test_a_clients_people_cannot_name_a_schedule(api, scopes):
    trigger = _add(api, name="Morning order summary").json()
    person = _bearer(*scopes, org="agency-x", client="acme")

    answer = api.patch(f"/api/triggers/{trigger['id']}", json={"name": "Mine"}, headers=person)

    assert answer.status_code == 403
    assert api.get(f"/api/triggers/{trigger['id']}", headers=WRITER).json()["trigger"]["name"] == (
        "Morning order summary"
    )
