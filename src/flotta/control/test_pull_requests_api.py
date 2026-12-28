"""The pull-request routes (FLOTTA-171): an agent reports, the agency reads and merges.

On the fleet token, the operator's own path, so the GitHub App is not needed:
the token rules themselves are `repo_tokens`, which the credential route's
tests already hold. GitHub is `test_pulls.FakeGitHub`.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from flotta.auth import (
    SCOPE_BOX_CHAT,
    SCOPE_FLEET_READ,
    SCOPE_FLEET_WRITE,
    SCOPE_GIT_CREDENTIAL,
    box_subject,
    mint,
)
from flotta.control.app import create_app
from flotta.control.test_app import _uncatalogued, _unchecked
from flotta.store import FleetStore
from flotta.test_pulls import FakeGitHub

KEY = "a-signing-key-for-pull-request-tests"
PR_URL = "https://github.com/acme/app/pull/7"


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOTTA_GITHUB_TOKEN", "tok")
    path = tmp_path / "fleet.db"
    with FleetStore(path) as store:
        for name in ("eng-a", "eng-b"):
            box = store.create_box(name)
            store.update_box_status(box.id, "running", endpoint=f"fly://app/{name}")
        store.grant_repo(store.get_box_by_name("eng-a").id, "acme/app", fleet_token=True)
    return path


@pytest.fixture
def github():
    return FakeGitHub().open(7)


@pytest.fixture
def api(fleet, github):
    app = create_app(
        store_factory=lambda: FleetStore(fleet),
        run_loop=False,
        background=False,
        signing_key=KEY,
        reachable=_unchecked,
        known_model=_uncatalogued,
        github_fetch=github,
    )
    with TestClient(app) as c:
        yield c


def _id(fleet, name):
    with FleetStore(fleet) as store:
        return store.get_box_by_name(name).id


def _as_box(fleet, name):
    token = mint(
        subject=box_subject(_id(fleet, name)), scopes={SCOPE_GIT_CREDENTIAL}, key=KEY, ttl_s=300
    )
    return {"Authorization": f"Bearer {token}"}


def _as(*scopes, **claims):
    token = mint(subject="olivia", scopes=set(scopes), key=KEY, ttl_s=300, **claims)
    return {"Authorization": f"Bearer {token}"}


def _report(api, fleet, name="eng-a", url=PR_URL):
    return api.post(
        f"/api/boxes/{_id(fleet, name)}/pull-requests",
        json={"url": url},
        headers=_as_box(fleet, name),
    )


def test_an_agent_reports_its_pull_request_and_the_agency_sees_it(api, fleet):
    reported = _report(api, fleet)
    assert reported.status_code == 200, reported.text
    body = reported.json()
    assert body["created"] is True
    assert body["pull_request"]["title"] == "Change 7"
    assert body["pull_request"]["box_id"] == _id(fleet, "eng-a")

    listed = api.get("/api/pull-requests", headers=_as(SCOPE_FLEET_READ))
    assert [p["number"] for p in listed.json()["pull_requests"]] == [7]
    assert listed.json()["pull_requests"][0]["following"] is None

    again = _report(api, fleet)
    assert again.json()["created"] is False

    with FleetStore(fleet) as store:
        kinds = [e.type for e in store.get_events("box", _id(fleet, "eng-a"))]
    assert kinds.count("pull_request_opened") == 1


def test_an_agent_cannot_report_a_repository_it_was_not_granted(api, fleet, github):
    refused = _report(api, fleet, name="eng-b")
    assert refused.status_code == 403
    assert "not granted" in refused.json()["detail"]


def test_an_agent_cannot_report_for_another_agent(api, fleet):
    refused = api.post(
        f"/api/boxes/{_id(fleet, 'eng-a')}/pull-requests",
        json={"url": PR_URL},
        headers=_as_box(fleet, "eng-b"),
    )
    assert refused.status_code in (403, 404)


def test_a_pull_request_that_does_not_exist_is_refused(api, fleet):
    refused = _report(api, fleet, url="https://github.com/acme/app/pull/99")
    assert refused.status_code == 422
    assert "no pull request acme/app#99" in refused.json()["detail"]


def test_a_url_that_is_not_a_pull_request_is_refused(api, fleet):
    refused = _report(api, fleet, url="https://github.com/acme/app/issues/7")
    assert refused.status_code == 422


def test_a_person_cannot_report_one(api, fleet):
    refused = api.post(
        f"/api/boxes/{_id(fleet, 'eng-a')}/pull-requests",
        json={"url": PR_URL},
        headers=_as(SCOPE_FLEET_WRITE),
    )
    assert refused.status_code == 403


def test_an_agent_reads_only_its_own(api, fleet):
    _report(api, fleet)
    own = api.get(
        f"/api/boxes/{_id(fleet, 'eng-a')}/pull-requests", headers=_as_box(fleet, "eng-a")
    )
    assert [p["number"] for p in own.json()["pull_requests"]] == [7]
    theirs = api.get(
        f"/api/boxes/{_id(fleet, 'eng-a')}/pull-requests", headers=_as_box(fleet, "eng-b")
    )
    assert theirs.status_code in (403, 404)
    everyone = api.get("/api/pull-requests", headers=_as_box(fleet, "eng-a"))
    assert everyone.status_code == 403


def test_another_org_sees_none_of_them(api, fleet):
    _report(api, fleet)
    listed = api.get("/api/pull-requests", headers=_as(SCOPE_FLEET_READ, org="agency-y"))
    assert listed.json()["pull_requests"] == []


def test_the_agency_merges_from_flotta_and_it_says_who(api, fleet, github):
    pr = _report(api, fleet).json()["pull_request"]
    merged = api.post(
        f"/api/pull-requests/{pr['id']}/merge",
        json={"method": "squash"},
        headers=_as(SCOPE_FLEET_WRITE),
    )
    assert merged.status_code == 200, merged.text
    after = merged.json()["pull_request"]
    assert after["state"] == "merged"
    assert after["merged_by"] == "olivia"
    assert after["merged_by_person"]
    assert github.merged == [(7, "squash")]

    again = api.post(f"/api/pull-requests/{pr['id']}/merge", headers=_as(SCOPE_FLEET_WRITE))
    assert again.status_code == 409


def test_githubs_refusal_to_merge_is_said(api, fleet, github):
    pr = _report(api, fleet).json()["pull_request"]
    github.refuse_merge = (405, "At least 1 approving review is required")
    refused = api.post(f"/api/pull-requests/{pr['id']}/merge", headers=_as(SCOPE_FLEET_WRITE))
    assert refused.status_code == 409
    assert "approving review" in refused.json()["detail"]


def test_merging_needs_write_and_the_right_org(api, fleet):
    pr = _report(api, fleet).json()["pull_request"]
    reader = api.post(f"/api/pull-requests/{pr['id']}/merge", headers=_as(SCOPE_FLEET_READ))
    assert reader.status_code == 403
    chatter = api.post(f"/api/pull-requests/{pr['id']}/merge", headers=_as(SCOPE_BOX_CHAT))
    assert chatter.status_code == 403
    elsewhere = api.post(
        f"/api/pull-requests/{pr['id']}/merge", headers=_as(SCOPE_FLEET_WRITE, org="agency-y")
    )
    assert elsewhere.status_code == 404


def test_the_policy_is_read_by_the_agent_and_changed_by_the_agency(api, fleet):
    box = _id(fleet, "eng-a")
    asked = api.get(f"/api/boxes/{box}/pr-policy", headers=_as_box(fleet, "eng-a"))
    assert asked.json() == {"may_merge": False, "follow_reviews": True}

    changed = api.put(
        f"/api/boxes/{box}/pr-policy", json={"may_merge": True}, headers=_as(SCOPE_FLEET_WRITE)
    )
    assert changed.json() == {"may_merge": True, "follow_reviews": True}

    by_agent = api.put(
        f"/api/boxes/{box}/pr-policy", json={"may_merge": True}, headers=_as_box(fleet, "eng-a")
    )
    assert by_agent.status_code == 403, "an agent must not let itself merge"

    for bad in ({"may_merge": "yes"}, {"merge": True}):
        assert (
            api.put(
                f"/api/boxes/{box}/pr-policy", json=bad, headers=_as(SCOPE_FLEET_WRITE)
            ).status_code
            == 422
        )


def test_a_merge_from_flotta_tells_the_agent_who_merged_it(api, fleet, github):
    """The sweep never sees this one change, so the route says it (FLOTTA-273)."""
    pr = _report(api, fleet).json()["pull_request"]
    api.post(f"/api/pull-requests/{pr['id']}/merge", headers=_as(SCOPE_FLEET_WRITE))
    with FleetStore(fleet) as store:
        box = store.get_box(pr["box_id"])
        found = [r for r in store.list_runs(org=box.org, box=box.id) if r.trigger_kind == "notice"]
        merged_by = store.get_pull_request(pr["id"]).merged_by_person
    assert len(found) == 1
    assert f"was merged by {merged_by}." in found[0].prompt


# -- where an open one came from, and whether it waits for a person (FLOTTA-329) --


def _open(api):
    answer = api.get("/api/pull-requests", headers=_as(SCOPE_FLEET_READ)).json()
    pr = answer["pull_requests"][0]
    return pr["session_id"], pr["waits_for_merge"]


def _running(store, box, kind, **given):
    run = store.create_run(box, "Do it", trigger_kind=kind, **given)
    store.start_run(run.id)
    return run.id


def test_a_turns_pull_request_waits_once_the_turn_has_ended(api, fleet):
    box = _id(fleet, "eng-a")
    ids = {"stored_session_id": "s-42", "session_id": "live-1"}
    with FleetStore(fleet) as store:
        run = _running(store, box, "chat", input=ids)
    pr = _report(api, fleet).json()["pull_request"]
    assert _open(api) == ("s-42", False), "the agent is still at it"

    with FleetStore(fleet) as store:
        store.finish_run(run, "done")
    assert _open(api) == ("s-42", True)

    api.post(f"/api/pull-requests/{pr['id']}/merge", headers=_as(SCOPE_FLEET_WRITE))
    assert _open(api) == (None, False)


def test_a_notices_pull_request_is_the_conversation_it_was_told_in(api, fleet):
    with FleetStore(fleet) as store:
        run = _running(store, _id(fleet, "eng-a"), "notice", input={"session_id": "s-42"})
        _report(api, fleet)
        store.finish_run(run, "done")
    assert _open(api) == ("s-42", True)


def test_a_requests_pull_request_is_where_it_was_asked_and_waits_for_its_retry(api, fleet):
    box = _id(fleet, "eng-a")
    with FleetStore(fleet) as store:
        turn = _running(store, box, "chat", input={"stored_session_id": "s-42"})
        filed = store.file_request(
            box,
            title="New checkout page",
            details="",
            verdict=None,
            judge_error=None,
            within=None,
            approved=False,
            why="it waits",
        )
        store.finish_run(turn, "done")
        first = _running(store, box, "request", trigger_id=filed.id)
        _report(api, fleet)
        store.finish_run(first, "failed", error_class="timeout")
        assert _open(api) == ("s-42", True)

        # Run again: the same pull request is being worked on once more.
        again = _running(store, box, "request", trigger_id=filed.id)
        store.decide_request(filed.id, approve=True, by="olivia")
        store.set_request_work(filed.id, again)
        assert _open(api) == ("s-42", False)
        store.finish_run(again, "done")
    assert _open(api) == ("s-42", True)


def test_a_schedules_pull_request_waits_and_is_in_no_conversation(api, fleet):
    with FleetStore(fleet) as store:
        run = _running(store, _id(fleet, "eng-a"), "schedule")
        _report(api, fleet)
        store.finish_run(run, "done")
    assert _open(api) == (None, True)


@pytest.mark.parametrize(
    "changes", [{"draft": True}, {"review_state": "changes_requested"}], ids=["draft", "changes"]
)
def test_one_that_is_the_agents_to_go_on_with_waits_for_nobody(api, fleet, changes):
    pr = _report(api, fleet).json()["pull_request"]
    assert _open(api)[1] is True
    with FleetStore(fleet) as store:
        store.update_pull_request(pr["id"], **changes)
    assert _open(api)[1] is False


def test_an_agent_that_merges_its_own_waits_for_a_person_only_once_out_of_turns(api, fleet):
    from flotta.pulls import MAX_FOLLOWUPS

    pr = _report(api, fleet).json()["pull_request"]
    box = _id(fleet, "eng-a")
    api.put(f"/api/boxes/{box}/pr-policy", json={"may_merge": True}, headers=_as(SCOPE_FLEET_WRITE))
    assert _open(api)[1] is False
    with FleetStore(fleet) as store:
        store.update_pull_request(pr["id"], followups=MAX_FOLLOWUPS)
    assert _open(api)[1] is True
