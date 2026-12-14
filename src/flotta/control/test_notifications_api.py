"""`/api/orgs/{org}/notifications` (FLOTTA-300): the agency reads, an owner writes."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from flotta.control.app import create_app
from flotta.control.test_alerts_api import SIGNING_KEY, _as
from flotta.control.test_app import _uncatalogued, _unchecked
from flotta.store import FleetStore

PATH = "/api/orgs/studio-nord/notifications"
OFF = {"events": {"pull_request.waiting": {"email": {"enabled": False}}}}


@pytest.fixture
def fleet(tmp_path):
    db = str(tmp_path / "fleet.db")
    with FleetStore(db) as store:
        store.create_org("studio-nord", "Studio Nord")
        store.create_client("studio-nord", "acme", "Acme Dental")
        store.create_org("other", "Other Agency")
    return db


@pytest.fixture
def api(fleet):
    app = create_app(
        store_factory=lambda: FleetStore(fleet),
        run_loop=False,
        background=False,
        reachable=_unchecked,
        known_model=_uncatalogued,
        signing_key=SIGNING_KEY,
    )
    with TestClient(app) as client:
        yield client


def _event(answer, key):
    return next(e for e in answer.json()["events"] if e["event"] == key)


def test_every_event_reads_as_its_default_with_nothing_stored(api):
    answer = api.get(PATH, headers=_as("member"))

    assert answer.status_code == 200
    body = answer.json()
    assert body["channels"] == ["email"]
    assert [e["event"] for e in body["events"]] == [
        "pull_request.waiting",
        "request.waiting",
        "artifact.waiting",
        "approval.waiting",
        "handoff.open",
    ]
    for event in body["events"]:
        assert event["channels"]["email"] == {
            "enabled": True,
            "audience": "agency",
            "default": True,
        }


def test_an_owner_changes_only_what_is_named(api):
    answer = api.put(PATH, json=OFF, headers=_as("owner"))

    assert answer.status_code == 200
    assert _event(answer, "pull_request.waiting")["channels"]["email"] == {
        "enabled": False,
        "audience": "agency",
        "default": False,
    }
    assert _event(answer, "request.waiting")["channels"]["email"]["default"] is True
    assert (
        _event(api.get(PATH, headers=_as("member")), "pull_request.waiting")["channels"]["email"][
            "enabled"
        ]
        is False
    )


def test_a_member_may_not_change_them(api):
    assert api.put(PATH, json=OFF, headers=_as("member")).status_code == 403


@pytest.mark.parametrize("role", ["client_user", "client_viewer"])
def test_a_clients_people_may_not_read_them(api, role):
    answer = api.get(PATH, headers=_as(role, client="acme"))

    assert answer.status_code in (403, 404)
    assert "pull_request" not in answer.text


def test_another_agency_sees_no_such_org(api):
    assert api.get(PATH, headers=_as("owner", org="other")).status_code == 404
    assert api.put(PATH, json=OFF, headers=_as("owner", org="other")).status_code == 404


def test_a_change_naming_nothing_real_is_refused(api):
    answer = api.put(
        PATH, json={"events": {"budget.limit": {"email": {"enabled": False}}}}, headers=_as("owner")
    )

    assert answer.status_code == 422
    assert "no event" in answer.json()["detail"]
