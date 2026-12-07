"""What an agency is emailed about, as its owners chose (FLOTTA-300).

The guards first: an event that is off sends nothing on every path, nothing
stored behaves as before, and a pull request or request waiting on the agency
is emailed once, after its grace, to the audience chosen.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from flotta import notifications
from flotta.approval_mail import GRACE_S as APPROVAL_GRACE_S
from flotta.approval_mail import notify_waiting
from flotta.handoffs import GRACE_S as HANDOFF_GRACE_S
from flotta.handoffs import notify_open
from flotta.notifications import (
    PULL_GRACE_S,
    REQUEST_GRACE_S,
    SettingRefused,
    apply,
    choice,
    notify_pulls,
    notify_requests,
)
from flotta.store import FleetStore
from flotta.test_approval_mail import Outbox, _ask, _hold
from flotta.test_approval_mail import agency as agency  # noqa: F401 - the fixture
from flotta.test_migrations import target  # noqa: F401
from flotta.test_usage import T0

APP = "https://app.flotta.dev"


def _pull(store: FleetStore, *, number=149, draft=False, at=T0):
    pr, _ = store.record_pull_request(
        "b-one",
        repo="acme/site",
        number=number,
        url=f"https://github.com/acme/site/pull/{number}",
        title="Remove the Podcasts button",
        author_login="flottaapp[bot]",
        head_ref="remove-podcasts",
        base_ref="main",
        state="open",
        draft=draft,
        opened_at=at.isoformat(),
        now=at,
    )
    return pr


def _request(store: FleetStore, *, at=T0, approved=False):
    return store.file_request(
        "b-one",
        title="New banners on the columnists' pages",
        details="Billboard top and bottom, half page beside the articles.",
        verdict=None,
        judge_error=None,
        within=None,
        approved=approved,
        why="judged medium, more than this agent may start on its own (small)",
        now=at,
    )


def _pulls(store, outbox, at):
    return notify_pulls(store, mailer=outbox, app_url=APP, now=at)


def _requests(store, outbox, at):
    return notify_requests(store, mailer=outbox, app_url=APP, now=at)


PULL_DUE = T0 + timedelta(seconds=PULL_GRACE_S + 1)
REQUEST_DUE = T0 + timedelta(seconds=REQUEST_GRACE_S + 1)


# -- pull requests -----------------------------------------------------------


def test_a_pull_request_is_not_emailed_within_its_grace(agency):  # noqa: F811
    _pull(agency)
    outbox = Outbox()

    assert _pulls(agency, outbox, T0 + timedelta(seconds=PULL_GRACE_S - 5)) == 0
    assert outbox.sent == []


def test_a_waiting_pull_request_is_emailed_once_to_the_agency(agency):  # noqa: F811
    _pull(agency)
    outbox = Outbox()

    assert _pulls(agency, outbox, PULL_DUE) == 1
    assert _pulls(agency, outbox, PULL_DUE + timedelta(hours=1)) == 0
    # The agency's people only: a client's person is waiting on the agency.
    assert outbox.to == ["member@nord.test", "owner@nord.test"]


def test_a_draft_reviewed_or_closed_pull_request_is_not_emailed(agency):  # noqa: F811
    _pull(agency, number=1, draft=True)
    reviewed = _pull(agency, number=2)
    agency.update_pull_request(reviewed.id, review_state="approved")
    merged = _pull(agency, number=3)
    agency.update_pull_request(merged.id, state="merged")
    outbox = Outbox()

    assert _pulls(agency, outbox, PULL_DUE) == 0


def test_a_draft_made_ready_is_emailed_then(agency):  # noqa: F811
    draft = _pull(agency, draft=True)
    outbox = Outbox()
    _pulls(agency, outbox, PULL_DUE)
    agency.update_pull_request(draft.id, draft=False)

    assert _pulls(agency, outbox, PULL_DUE + timedelta(minutes=1)) == 1


def test_the_pull_request_email_names_the_agent_client_and_where_to_review(agency):  # noqa: F811
    _pull(agency)
    outbox = Outbox()
    _pulls(agency, outbox, PULL_DUE)

    message = outbox.sent[0]
    assert (
        message.subject
        == "Front desk opened a pull request for Acme Dental: Remove the Podcasts button"
    )
    assert "https://github.com/acme/site/pull/149" in message.text
    assert "acme/site#149, remove-podcasts into main" in message.text
    assert message.link == f"{APP}/pull-requests"


def test_a_pull_request_send_that_fails_is_tried_again(agency, caplog):  # noqa: F811
    _pull(agency)
    outbox = Outbox(fail=1)

    assert _pulls(agency, outbox, PULL_DUE) == 0
    assert "secret" not in caplog.text
    assert _pulls(agency, outbox, PULL_DUE + timedelta(seconds=30)) == 1


def test_without_a_mailer_no_pull_request_is_claimed(agency):  # noqa: F811
    _pull(agency)

    assert notify_pulls(agency, mailer=None, app_url=APP, now=PULL_DUE) == 0
    assert len(agency.pulls_to_notify(older_than=PULL_DUE)) == 1


# -- requests ----------------------------------------------------------------


def test_a_waiting_request_is_emailed_once_after_its_grace(agency):  # noqa: F811
    _request(agency)
    outbox = Outbox()

    assert _requests(agency, outbox, T0 + timedelta(seconds=REQUEST_GRACE_S - 5)) == 0
    assert _requests(agency, outbox, REQUEST_DUE) == 1
    assert _requests(agency, outbox, REQUEST_DUE + timedelta(hours=1)) == 0
    assert outbox.to == ["member@nord.test", "owner@nord.test"]
    assert outbox.sent[0].subject == "Acme Dental asked Front desk for work that needs your OK"
    assert outbox.sent[0].link == f"{APP}/requests"


def test_a_request_decided_or_approved_on_its_own_is_not_emailed(agency):  # noqa: F811
    _request(agency, approved=True)
    decided = _request(agency)
    agency.decide_request(decided.id, approve=False, by="Josh")
    outbox = Outbox()

    assert _requests(agency, outbox, REQUEST_DUE) == 0


# -- settings ----------------------------------------------------------------


def test_nothing_stored_is_each_events_default(agency):  # noqa: F811
    for event in notifications.EVENTS:
        got = choice(agency, "studio-nord", event.key)
        assert (got.enabled, got.audience, got.stored) == (True, "agency", False)


def _off(store, event):
    apply(store, "studio-nord", {"events": {event: {"email": {"enabled": False}}}}, by="Josh")


def test_a_pull_request_event_that_is_off_sends_nothing_and_stays_told(agency):  # noqa: F811
    _pull(agency)
    _off(agency, "pull_request.waiting")
    outbox = Outbox()

    assert _pulls(agency, outbox, PULL_DUE) == 0
    # Turned on again, what waited meanwhile is not sent: it was told, to nobody.
    apply(
        agency,
        "studio-nord",
        {"events": {"pull_request.waiting": {"email": {"enabled": True}}}},
        by="Josh",
    )
    assert _pulls(agency, outbox, PULL_DUE + timedelta(minutes=1)) == 0
    assert outbox.sent == []


def test_a_request_event_that_is_off_sends_nothing(agency):  # noqa: F811
    _request(agency)
    _off(agency, "request.waiting")
    outbox = Outbox()

    assert _requests(agency, outbox, REQUEST_DUE) == 0
    assert outbox.sent == []


def test_an_approval_event_that_is_off_sends_nothing(agency):  # noqa: F811
    approval = _ask(agency)
    after = T0 + timedelta(seconds=APPROVAL_GRACE_S + 1)
    _hold(agency, approval, after)
    _off(agency, "approval.waiting")
    outbox = Outbox()

    assert notify_waiting(agency, mailer=outbox, app_url=APP, now=after) == 0
    assert outbox.sent == []


def test_a_handoff_event_that_is_off_sends_nothing(agency):  # noqa: F811
    agency.file_handoff("b-one", why="Sign in to the bank", now=T0)
    after = T0 + timedelta(seconds=HANDOFF_GRACE_S + 1)
    _off(agency, "handoff.open")
    outbox = Outbox()

    assert notify_open(agency, mailer=outbox, app_url=APP, now=after) == 0
    assert outbox.sent == []


def test_owners_only_narrows_every_event_to_the_owners(agency):  # noqa: F811
    apply(
        agency,
        "studio-nord",
        {"events": {e.key: {"email": {"audience": "owners"}} for e in notifications.EVENTS}},
        by="Josh",
    )
    _pull(agency)
    _request(agency)
    approval = _ask(agency)
    after = PULL_DUE
    _hold(agency, approval, after)
    outbox = Outbox()

    _pulls(agency, outbox, after)
    _requests(agency, outbox, after)
    notify_waiting(agency, mailer=outbox, app_url=APP, now=after)

    assert outbox.to == ["owner@nord.test"] * 3


def test_owners_only_still_tells_a_clients_people_who_may_answer(agency):  # noqa: F811
    agency.set_clients_answer_approvals("b-one", True)
    apply(
        agency,
        "studio-nord",
        {"events": {"approval.waiting": {"email": {"audience": "owners"}}}},
        by="Josh",
    )
    approval = _ask(agency)
    after = T0 + timedelta(seconds=APPROVAL_GRACE_S + 1)
    _hold(agency, approval, after)
    outbox = Outbox()

    notify_waiting(agency, mailer=outbox, app_url=APP, now=after)

    assert outbox.to == ["ana@acme.test", "owner@nord.test"]


def test_one_agencys_choice_is_not_anothers(agency):  # noqa: F811
    _off(agency, "pull_request.waiting")

    assert choice(agency, "other", "pull_request.waiting").enabled is True


def test_only_what_is_named_changes(agency):  # noqa: F811
    apply(
        agency,
        "studio-nord",
        {"events": {"request.waiting": {"email": {"audience": "owners"}}}},
        by="Josh",
    )
    _off(agency, "request.waiting")

    got = choice(agency, "studio-nord", "request.waiting")
    assert (got.enabled, got.audience) == (False, "owners")
    assert (
        agency.notification_setting("studio-nord", "request.waiting", "email").updated_by == "Josh"
    )


@pytest.mark.parametrize(
    "body",
    [
        {"events": {"nope": {"email": {"enabled": False}}}},
        {"events": {"request.waiting": {"slack": {"enabled": False}}}},
        {"events": {"request.waiting": {"email": {"audience": "everyone"}}}},
        {"events": {"request.waiting": {"email": {"enabled": "no"}}}},
        {"events": {"request.waiting": {"email": {"colour": "red"}}}},
        {"events": []},
        {"other": {}},
    ],
)
def test_a_change_naming_what_does_not_exist_is_refused_and_writes_nothing(agency, body):  # noqa: F811
    with pytest.raises(SettingRefused):
        apply(agency, "studio-nord", body, by="Josh")
    assert agency.notification_settings("studio-nord") == []


def test_a_refused_change_writes_none_of_its_other_parts(agency):  # noqa: F811
    body = {
        "events": {
            "request.waiting": {"email": {"enabled": False}},
            "nope": {"email": {"enabled": False}},
        }
    }
    with pytest.raises(SettingRefused):
        apply(agency, "studio-nord", body, by="Josh")
    assert agency.notification_settings("studio-nord") == []


# -- what the review found ---------------------------------------------------


def _backfill(store: FleetStore) -> None:
    """Migration 56's marking of what was already there, run again on this store."""
    from flotta.migrations import MIGRATIONS

    (step,) = [m for m in MIGRATIONS if m.version == 56][0].steps[
        2:3
    ]  # the pull requests' backfill
    assert step.startswith("UPDATE pull_requests")
    store._conn.execute("UPDATE pull_requests SET notified_at = NULL")
    store._conn.execute(step)


def test_a_draft_open_at_the_migration_is_still_emailed_once_ready(agency):  # noqa: F811
    draft = _pull(agency, number=1, draft=True)
    _pull(agency, number=2)
    _backfill(agency)
    agency.update_pull_request(draft.id, draft=False)
    outbox = Outbox()

    assert _pulls(agency, outbox, PULL_DUE) == 1
    assert {m.subject for m in outbox.sent} == {
        "Front desk opened a pull request for Acme Dental: Remove the Podcasts button"
    }
    assert len(agency.pulls_to_notify(older_than=PULL_DUE + timedelta(days=1))) == 0


def test_a_name_that_cannot_be_read_is_tried_again_not_lost(agency, monkeypatch):  # noqa: F811
    _pull(agency)
    real = agency.meta_for_box
    calls = {"n": 0}

    def flaky(box_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("blip")
        return real(box_id)

    monkeypatch.setattr(agency, "meta_for_box", flaky)
    outbox = Outbox()

    assert _pulls(agency, outbox, PULL_DUE) == 0
    assert _pulls(agency, outbox, PULL_DUE + timedelta(seconds=30)) == 1


def test_a_setting_that_cannot_be_read_does_not_lose_an_approval(agency, monkeypatch):  # noqa: F811
    approval = _ask(agency)
    after = T0 + timedelta(seconds=APPROVAL_GRACE_S + 1)
    _hold(agency, approval, after)
    real = agency.notification_setting
    calls = {"n": 0}

    def flaky(*args):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("blip")
        return real(*args)

    monkeypatch.setattr(agency, "notification_setting", flaky)
    outbox = Outbox()

    assert notify_waiting(agency, mailer=outbox, app_url=APP, now=after) == 0
    assert notify_waiting(agency, mailer=outbox, app_url=APP, now=after) == 1


def test_only_the_agencys_people_are_pointed_at_the_settings_page(agency):  # noqa: F811
    from flotta.approval_mail import Recipient, approval_message

    approval = _ask(agency)
    say = dict(agent="Front desk", client_name="Acme Dental", app_url=APP)
    theirs = approval_message(Recipient("ana@acme.test", True), approval, **say)
    ours = approval_message(Recipient("owner@nord.test", False), approval, **say)

    assert "Notifications page" in ours.text
    assert "Notifications page" not in theirs.text


def test_the_page_says_the_grace_the_sweep_uses():
    by_key = {e.key: e for e in notifications.EVENTS}
    assert f"after {PULL_GRACE_S // 60} minutes" in by_key["pull_request.waiting"].description
    assert "after a minute" in by_key["request.waiting"].description
