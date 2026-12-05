"""An embed action's runs in the store (FLOTTA-296): the caps and the dedupe.

Every test runs on each engine the store suite runs on (SQLite, and Postgres
wherever `$PYTEST_POSTGRES_URL` names one): the caps are only as good as the
lock they are counted under. A second `FleetStore` on the same database stands
for a second instance of the embed service.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest

from flotta.store import FleetStore

NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


@pytest.fixture
def action(store):
    store.create_org("agency-x", "Agency X")
    store.create_client("agency-x", "acme", "Acme")
    store.set_org_limits("agency-x", {"embeds": 2})
    box = store.create_box("support", org="agency-x", client="acme")
    store.put_embed(box.id, {"enabled": True}, default_prompt="You help Acme.")
    return store.create_embed_action(
        box.id,
        name="handoff_candidate",
        title="Hand off",
        description="Send the result.",
        schema=SCHEMA,
        target_kind="webhook",
        url="https://hooks.example/x",
        limit=15,
    )


def _conversation(store, action, visitor="visitor-0123456789ab"):
    return store.open_embed_conversation(
        action.box_id, visitor_id=visitor, origin="https://shop.example", address_hash="h"
    )


def _begin(store, action, key, **kwargs):
    return store.begin_embed_action_run(action, idempotency_key=key, request={}, **kwargs)


def test_the_same_key_goes_out_once_and_a_failed_one_may_go_again(store, action):
    run, outcome = _begin(store, action, "k")
    assert (outcome, run.status) == ("new", "running")
    again, outcome = _begin(store, action, "k")
    assert (outcome, again.id) == ("duplicate", run.id)
    store.finish_embed_action_run(run.id, "succeeded", attempts=1, result="ok")
    assert _begin(store, action, "k")[1] == "duplicate"

    other, _ = _begin(store, action, "k2")
    store.finish_embed_action_run(other.id, "failed", attempts=3, error="HTTP 500")
    retried, outcome = _begin(store, action, "k2")
    assert outcome == "new" and retried.id != other.id


def test_the_conversation_cap_holds_across_two_instances(store, action):
    conversation = _conversation(store, action)
    other = FleetStore(store._url)
    try:
        outcomes = [
            _begin(s, action, f"k{n}", conversation_id=conversation.id, per_conversation=2)[1]
            for n, s in enumerate((store, other, store, other))
        ]
    finally:
        other.close()
    assert outcomes == ["new", "new", "capped", "capped"]
    (capped, *_) = [r for r in store.embed_action_runs(action.box_id) if r.status == "failed"]
    assert capped.error.startswith("capped") and capped.finished_at is not None


def test_two_callers_racing_for_the_last_place_get_one(store, action):
    """The count and the insert are one step under the embed's lock: two
    instances asking at once for the day's last call cannot both have it."""
    _begin(store, action, "first", per_day=2, now=NOW)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    errors: list[BaseException] = []

    def call(key):
        # A connection of its own, opened on its own thread: another instance.
        try:
            with FleetStore(store._url) as mine:
                barrier.wait()
                outcomes.append(_begin(mine, action, key, per_day=2, now=NOW)[1])
        except BaseException as exc:  # surfaced below, not lost in the thread
            errors.append(exc)

    threads = [threading.Thread(target=call, args=(f"racer-{n}",)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert sorted(outcomes) == ["capped", "new"]


def test_the_day_cap_is_a_rolling_day_and_tests_count_for_nothing(store, action):
    _begin(store, action, "old", per_day=1, now=NOW - timedelta(hours=25))
    assert _begin(store, action, "now", per_day=1, now=NOW)[1] == "new"
    assert _begin(store, action, "over", per_day=1, now=NOW)[1] == "capped"
    assert _begin(store, action, "test", test=True, per_day=0, now=NOW)[1] == "new"


def test_a_conversations_runs_go_with_it(store, action):
    conversation = _conversation(store, action)
    _begin(store, action, "k", conversation_id=conversation.id)
    _begin(store, action, "t", test=True)
    store.delete_embed_conversation(action.box_id, conversation.id)
    assert [r.test for r in store.embed_action_runs(action.box_id)] == [True]
