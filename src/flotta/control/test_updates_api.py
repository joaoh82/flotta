"""FLOTTA-320: the routes HQ's update card and agent page call."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from flotta import releases
from flotta.auth import mint
from flotta.control.app import create_app
from flotta.store import FleetStore

KEY = "a-signing-key-for-tests"
COMMIT = "abc1234def5678901234"
LATEST = "v1.0.5"


def _image(ref: str) -> str:
    return f"registry.fly.io/imgs:f{COMMIT[:12]}-h{ref}-20261216000000"


def _bearer(*scopes, org=None, client=None, subject="op"):
    token = mint(subject=subject, scopes=set(scopes), key=KEY, org=org, client=client)
    return {"Authorization": f"Bearer {token}"}


OPERATOR = _bearer("fleet:read", "fleet:write")


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    path = tmp_path / "fleet.db"
    monkeypatch.setattr(releases, "latest_hermes", lambda: (LATEST, None))
    monkeypatch.setattr(releases, "current_commit", lambda: COMMIT)
    monkeypatch.setattr(releases, "_build_image", lambda ref: _image(ref))
    monkeypatch.setattr(releases, "_spawn", lambda work, name: work())
    for name in (
        "FLOTTA_FLY_APP",
        "FLOTTA_IMAGES_STAGED_IN",
        "FLOTTA_AUTO_UPDATE",
        releases.STAGING_URL_ENV,
        releases.TEST_TOKEN_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    with FleetStore(path) as store:
        box = store.create_box("eng-a")
        store.update_box_status(box.id, "stopped", endpoint="fly://app/m1")
        store.create_org("agency-z", "Agency Z")
        store.create_client("agency-z", "acme", "Acme")
        theirs = store.create_box("theirs", org="agency-z", client="acme")
        store.update_box_status(theirs.id, "stopped", endpoint="fly://app/m2")
    return path


@pytest.fixture
def api(fleet):
    app = create_app(
        store_factory=lambda: FleetStore(fleet), run_loop=False, background=False, signing_key=KEY
    )
    with TestClient(app) as c:
        yield c


def _id(fleet, name):
    with FleetStore(fleet) as store:
        box = store.get_box_by_name(name) or store.get_box_by_name(f"{name}--acme--agency-z")
        return box.id


def test_the_update_card_reads_the_newest_hermes_and_the_fleet(api):
    found = api.get("/api/updates", headers=OPERATOR).json()
    assert found["latest"] == LATEST and found["agents"]["total"] == 2
    assert found["current"] is None and found["auto"] is False


def test_only_the_operator_sees_or_starts_a_fleet_update(api):
    agency = _bearer("fleet:read", "fleet:write", org="agency-z")
    assert api.get("/api/updates", headers=agency).status_code == 403
    assert api.post("/api/updates", headers=agency).status_code == 403
    assert api.delete("/api/updates", headers=agency).status_code == 403


def test_update_all_answers_at_once_and_starts_a_rollout(api, fleet):
    response = api.post("/api/updates", headers=OPERATOR)
    assert response.status_code == 202, response.text
    assert response.json()["hermes_ref"] == LATEST
    with FleetStore(fleet) as store:
        assert store.active_rollout().image == _image(LATEST)


def test_the_old_hermes_button_no_longer_asks_for_a_pull_request(api, fleet, monkeypatch):
    """What Josh saw on 16 Dec: "change the pin in a pull request"."""
    monkeypatch.setenv("FLOTTA_IMAGES_STAGED_IN", "joaoh82/flotta")
    monkeypatch.setattr("flotta.upgrades._staging_status", lambda repo, sha: "success")
    response = api.post("/api/hermes/update", json={"hermes_ref": LATEST}, headers=OPERATOR)
    assert response.status_code == 202, response.text
    assert "pull request" not in response.text


def test_an_agency_updates_its_own_agent_and_nobody_elses(api, fleet):
    agency = _bearer("fleet:read", "fleet:write", org="agency-z")
    assert api.post(f"/api/boxes/{_id(fleet, 'eng-a')}/update", headers=agency).status_code == 404

    response = api.post(f"/api/boxes/{_id(fleet, 'theirs')}/update", headers=agency)

    assert response.status_code == 202, response.text
    with FleetStore(fleet) as store:
        assert store.open_upgrade(_id(fleet, "theirs")).image == _image(LATEST)
        assert store.open_upgrade(_id(fleet, "eng-a")) is None


def test_an_agents_automatic_updates_follow_the_platform_until_set(api, fleet):
    url = f"/api/boxes/{_id(fleet, 'theirs')}/auto-update"
    agency = _bearer("fleet:read", "fleet:write", org="agency-z")

    on = api.put(url, json={"auto": "on"}, headers=agency).json()
    assert on["auto"] is True and on["auto_effective"] is True

    switched = api.put(
        "/api/settings", json={"values": {"FLOTTA_AUTO_UPDATE": "on"}}, headers=OPERATOR
    )
    assert switched.status_code == 200, switched.text
    back = api.put(url, json={"auto": "platform"}, headers=agency).json()
    assert back["auto"] is None and back["auto_platform"] is True and back["auto_effective"]

    assert api.put(url, json={"auto": "sometimes"}, headers=agency).status_code == 422


def test_a_hermes_test_takes_the_shared_token_or_the_operator_and_nobody_else(
    api, fleet, monkeypatch
):
    monkeypatch.setenv(releases.TEST_TOKEN_ENV, "shared-test-token")
    started: list[str] = []
    monkeypatch.setattr(
        releases,
        "start_hermes_test",
        lambda store, ref, **kw: started.append(ref) or store.start_hermes_test(ref),
    )
    body = {"hermes_ref": LATEST}

    assert api.post("/api/hermes/tests", json=body).status_code == 401
    wrong = {"Authorization": "Bearer not-the-token"}
    assert api.post("/api/hermes/tests", json=body, headers=wrong).status_code == 401
    agency = _bearer("fleet:read", "fleet:write", org="agency-z")
    assert api.post("/api/hermes/tests", json=body, headers=agency).status_code == 403

    shared = {"Authorization": "Bearer shared-test-token"}
    response = api.post("/api/hermes/tests", json=body, headers=shared)
    assert response.status_code == 202, response.text
    test_id = response.json()["test"]["id"]
    assert api.get(f"/api/hermes/tests/{test_id}", headers=shared).json()["test"]["state"]
    assert api.post("/api/hermes/tests", json=body, headers=OPERATOR).status_code == 202
    assert started == [LATEST, LATEST]

    bad = api.post("/api/hermes/tests", json={"hermes_ref": "main"}, headers=shared)
    assert bad.status_code == 422


def test_the_shared_token_opens_no_other_route(api, monkeypatch):
    monkeypatch.setenv(releases.TEST_TOKEN_ENV, "shared-test-token")
    shared = {"Authorization": "Bearer shared-test-token"}
    assert api.get("/api/boxes", headers=shared).status_code == 401
    assert api.post("/api/updates", headers=shared).status_code == 401


def test_health_says_which_hermes_a_new_image_is_built_at(fleet):
    with FleetStore(fleet) as store:
        releases.set_fleet_hermes_ref(store, LATEST)
    app = create_app(
        store_factory=lambda: FleetStore(fleet), run_loop=False, background=False, signing_key=KEY
    )
    with TestClient(app) as c:
        assert c.get("/health").json()["fleet_hermes_ref"] == LATEST


def test_an_agents_update_line_is_read_from_the_store_for_polling(api, fleet):
    """`/machine` asks Fly each time; this one is what a page polls while it waits."""
    with FleetStore(fleet) as store:
        store.note_box_image(_id(fleet, "eng-a"), _image(LATEST))

    line = api.get(f"/api/boxes/{_id(fleet, 'eng-a')}/update", headers=OPERATOR)

    assert line.status_code == 200, line.text
    assert line.json()["hermes"] == LATEST and line.json()["up_to_date"] is True
    agency = _bearer("fleet:read", org="agency-z")
    assert api.get(f"/api/boxes/{_id(fleet, 'eng-a')}/update", headers=agency).status_code == 404
