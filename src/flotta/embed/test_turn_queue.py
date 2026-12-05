"""The embed turn queue in the store (FLOTTA-289).

Every test runs on each engine the store suite runs on (SQLite, and Postgres
wherever `$PYTEST_POSTGRES_URL` names one), since the queue is only as good as
the lock under it. A second `FleetStore` on the same database stands for a
second instance of the embed service.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from flotta.store import EmbedTurnInProgress, FleetStore

NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
VISITOR = "visitor-0123456789ab"


@pytest.fixture
def embed(store):
    store.create_org("agency-x", "Agency X")
    store.create_client("agency-x", "acme", "Acme")
    store.set_org_limits("agency-x", {"embeds": 2})
    box = store.create_box("support", org="agency-x", client="acme")
    store.put_embed(box.id, {"enabled": True}, default_prompt="You help Acme.")
    return box


def _conversation(store, box, visitor=VISITOR):
    return store.open_embed_conversation(
        box.id, visitor_id=visitor, origin="https://shop.example", address_hash="h"
    )


def _second(store):
    """Another connection to the same database: another embed-service instance."""
    return FleetStore(store._url)


def test_a_turn_starts_when_it_is_first_and_there_is_room(store, embed):
    turn = store.enqueue_embed_turn(_conversation(store, embed), stale_after_s=90, now=NOW)
    assert turn.status == "queued"
    assert store.try_start_embed_turn(turn.id, cap=1, now=NOW) == ("running", 0)
    assert store.embed_turn(turn.id).started_at is not None


def test_a_turn_waits_behind_a_full_embed_and_is_told_its_position(store, embed):
    first = store.enqueue_embed_turn(
        _conversation(store, embed, "a" * 16), stale_after_s=90, now=NOW
    )
    second = store.enqueue_embed_turn(
        _conversation(store, embed, "b" * 16), stale_after_s=90, now=NOW + timedelta(seconds=1)
    )
    third = store.enqueue_embed_turn(
        _conversation(store, embed, "c" * 16), stale_after_s=90, now=NOW + timedelta(seconds=2)
    )
    assert store.try_start_embed_turn(first.id, cap=1, now=NOW) == ("running", 0)
    # Next in line, waiting for a place; and one behind it.
    assert store.try_start_embed_turn(second.id, cap=1, now=NOW) == ("queued", 0)
    assert store.try_start_embed_turn(third.id, cap=1, now=NOW) == ("queued", 1)
    # The third may not take the place the second is waiting for.
    assert store.try_start_embed_turn(third.id, cap=2, now=NOW) == ("queued", 1)
    # With room for both, it need not wait for the second to have started.
    assert store.try_start_embed_turn(third.id, cap=3, now=NOW) == ("running", 0)
    assert store.try_start_embed_turn(second.id, cap=3, now=NOW) == ("running", 0)


def test_a_queued_turn_is_started_by_a_second_instance_on_the_same_store(store, embed):
    """The queue is the store's, not a process's: a turn queued through one
    connection is claimed through another once the first turn ends."""
    first = store.enqueue_embed_turn(
        _conversation(store, embed, "a" * 16), stale_after_s=90, now=NOW
    )
    assert store.try_start_embed_turn(first.id, cap=1, now=NOW)[0] == "running"
    waiting = store.enqueue_embed_turn(
        _conversation(store, embed, "b" * 16), stale_after_s=90, now=NOW + timedelta(seconds=1)
    )
    other = _second(store)
    try:
        assert other.try_start_embed_turn(waiting.id, cap=1, now=NOW) == ("queued", 0)
        assert store.finish_embed_turn(first.id, "done", now=NOW)
        assert other.try_start_embed_turn(waiting.id, cap=1, now=NOW) == ("running", 0)
        assert store.embed_turn(waiting.id).status == "running"
    finally:
        other.close()


def test_a_cap_of_zero_only_reads_the_position(store, embed):
    turn = store.enqueue_embed_turn(_conversation(store, embed), stale_after_s=90, now=NOW)
    assert store.try_start_embed_turn(turn.id, cap=0, now=NOW) == ("queued", 0)
    assert store.embed_turn(turn.id).status == "queued"


def test_one_turn_in_flight_per_conversation(store, embed):
    conversation = _conversation(store, embed)
    turn = store.enqueue_embed_turn(conversation, stale_after_s=90, now=NOW)
    with pytest.raises(EmbedTurnInProgress) as refused:
        store.enqueue_embed_turn(conversation, stale_after_s=90, now=NOW + timedelta(seconds=5))
    assert refused.value.turn_id == turn.id
    store.finish_embed_turn(turn.id, "done", now=NOW)
    assert store.enqueue_embed_turn(conversation, stale_after_s=90, now=NOW).status == "queued"


def test_a_turn_left_by_a_dead_instance_does_not_hold_the_conversation(store, embed):
    conversation = _conversation(store, embed)
    stuck = store.enqueue_embed_turn(conversation, stale_after_s=90, now=NOW)
    store.try_start_embed_turn(stuck.id, cap=1, now=NOW)
    later = NOW + timedelta(seconds=91)
    fresh = store.enqueue_embed_turn(conversation, stale_after_s=90, now=later)
    assert fresh.status == "queued"
    ended = store.embed_turn(stuck.id)
    assert (ended.status, ended.error_code) == ("failed", "timeout")


def test_the_reaper_ends_stuck_running_and_abandoned_queued_turns(store, embed):
    running = store.enqueue_embed_turn(
        _conversation(store, embed, "a" * 16), stale_after_s=90, now=NOW
    )
    store.try_start_embed_turn(running.id, cap=5, now=NOW)
    queued = store.enqueue_embed_turn(
        _conversation(store, embed, "b" * 16), stale_after_s=90, now=NOW
    )
    recent = store.enqueue_embed_turn(
        _conversation(store, embed, "c" * 16), stale_after_s=90, now=NOW + timedelta(seconds=80)
    )
    counts = store.reap_embed_turns(running_s=90, queued_s=45, now=NOW + timedelta(seconds=91))
    assert counts == {"failed": 1, "busy": 1}
    assert store.embed_turn(running.id).status == "failed"
    assert store.embed_turn(queued.id).status == "busy"
    assert store.embed_turn(recent.id).status == "queued"
    # Running it again changes nothing.
    assert store.reap_embed_turns(running_s=90, queued_s=45, now=NOW + timedelta(seconds=91)) == {}


def test_a_reaped_turn_is_not_started_after_all(store, embed):
    turn = store.enqueue_embed_turn(_conversation(store, embed), stale_after_s=90, now=NOW)
    store.reap_embed_turns(running_s=90, queued_s=1, now=NOW + timedelta(seconds=5))
    assert store.try_start_embed_turn(turn.id, cap=5, now=NOW) == ("busy", 0)
    assert not store.finish_embed_turn(turn.id, "done", now=NOW)


def test_a_cancelled_turn_is_another_conversations_to_nobody(store, embed):
    mine = _conversation(store, embed, "a" * 16)
    theirs = _conversation(store, embed, "b" * 16)
    turn = store.enqueue_embed_turn(theirs, stale_after_s=90, now=NOW)
    assert store.cancel_embed_turn(embed.id, mine.id, turn.id, now=NOW) is None
    assert store.embed_turn(turn.id).status == "queued"
    assert store.cancel_embed_turn(embed.id, theirs.id, turn.id, now=NOW).status == "cancelled"


def test_a_model_call_is_on_its_turn_and_never_on_a_run(store, embed):
    from decimal import Decimal

    turn = store.enqueue_embed_turn(_conversation(store, embed), stale_after_s=90, now=NOW)
    row = store.record_usage(
        embed.id,
        model="fake/model",
        upstream="custom",
        tokens_in=1000,
        tokens_out=20,
        idempotency_key="k1",
        eur_per_usd=Decimal("1"),
        run_id="r-anything",
        embed_turn_id=turn.id,
        now=NOW,
    )
    assert (row.embed_turn_id, row.run_id) == (turn.id, None)
    # Another agent's turn is not this call's to claim.
    other = store.create_box("other", org="agency-x", client="acme")
    row = store.record_usage(
        other.id,
        model="fake/model",
        upstream="custom",
        tokens_in=1,
        tokens_out=1,
        idempotency_key="k2",
        eur_per_usd=Decimal("1"),
        embed_turn_id=turn.id,
        now=NOW,
    )
    assert row.embed_turn_id is None
    used = store.embed_turn_usage([turn.id])
    assert used[turn.id]["calls"] == 1
    assert used[turn.id]["tokens_in"] == 1000


def test_finished_turns_are_settled_with_their_calls(store, embed):
    from decimal import Decimal

    turn = store.enqueue_embed_turn(_conversation(store, embed), stale_after_s=90, now=NOW)
    store.try_start_embed_turn(turn.id, cap=5, now=NOW)
    for key in ("a", "b"):
        store.record_usage(
            embed.id,
            model="fake/model",
            upstream="custom",
            tokens_in=100,
            tokens_out=10,
            idempotency_key=key,
            eur_per_usd=Decimal("1"),
            embed_turn_id=turn.id,
            now=NOW,
        )
    store.finish_embed_turn(turn.id, "done", now=NOW)
    assert store.settle_embed_turns(after_s=30, now=NOW + timedelta(seconds=10)) == 0
    assert store.settle_embed_turns(after_s=30, now=NOW + timedelta(seconds=31)) == 1
    settled = store.embed_turn(turn.id)
    assert (settled.tokens_in, settled.tokens_out) == (200, 20)

    # A row the gateway's ledger was still retrying lands late; the final pass,
    # an hour on, takes it in, and then the turn is settled for good.
    store.record_usage(
        embed.id,
        model="fake/model",
        upstream="custom",
        tokens_in=50,
        tokens_out=5,
        idempotency_key="late",
        eur_per_usd=Decimal("1"),
        embed_turn_id=turn.id,
        now=NOW + timedelta(seconds=50),
    )
    later = NOW + timedelta(seconds=40)
    assert store.settle_embed_turns(after_s=30, final_after_s=3600, now=later) == 0
    final = NOW + timedelta(seconds=3601)
    assert store.settle_embed_turns(after_s=30, final_after_s=3600, now=final) == 1
    assert store.embed_turn(turn.id).tokens_in == 250
    assert store.settle_embed_turns(after_s=30, final_after_s=3600, now=final) == 0


def test_deleting_a_conversation_deletes_its_turns(store, embed):
    conversation = _conversation(store, embed)
    turn = store.enqueue_embed_turn(conversation, stale_after_s=90, now=NOW)
    assert store.delete_embed_conversation(embed.id, conversation.id)
    assert store.embed_turn(turn.id) is None
