"""The embed tables in the store (FLOTTA-288): limits, keys, sites,
conversations, the shared rate counter, retention and the purges.

Run on SQLite, and on Postgres too wherever `$PYTEST_POSTGRES_URL` is set.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from flotta.embed.config import address_hash, is_public_key
from flotta.store import (
    PURGED_BY,
    PURGED_BY_BOX,
    FleetStore,
    LimitReachedError,
    UnknownEntityError,
)

EMBED_TABLES = (
    "box_embeds",
    "embed_keys",
    "embed_origins",
    "embed_conversations",
    "embed_messages",
)


def _agency(store, *, max_embeds=None, agents=3):
    store.create_org("agency-x", "Agency X")
    store.create_client("agency-x", "acme", "Acme")
    if max_embeds is not None:
        store.set_org_limits("agency-x", {"embeds": max_embeds})
    return [store.create_box(f"bot-{i}", org="agency-x", client="acme") for i in range(agents)]


def _on(store, box, **changes):
    return store.put_embed(box.id, {"enabled": True, **changes}, default_prompt="Be kind.")


# -- limits ----------------------------------------------------------------------


def test_an_org_with_no_embeds_limit_set_may_turn_on_none(store):
    """`None` is "not set" for embeds, where it is "no limit" for the rest."""
    [box, *_] = _agency(store)
    with pytest.raises(LimitReachedError) as refused:
        _on(store, box)
    assert refused.value.kind == "embeds"
    # The refusal rolls the whole change back: no row, no key.
    assert store.embed_for_box(box.id) is None
    assert store.embed_key(box.id) is None


def test_the_default_org_has_no_embeds_limit(store):
    boxes = [store.create_box(f"eng-{i}") for i in range(3)]
    for box in boxes:
        assert _on(store, box).enabled
        assert store.embed_serving(box)
    assert store.org_counts("default")["embeds"] == 3


def test_the_limit_counts_embeds_turned_on(store):
    a, b, c = _agency(store, max_embeds=2)
    _on(store, a)
    store.put_embed(c.id, {"title": "Off, so not counted"})
    _on(store, b)
    assert store.org_counts("agency-x")["embeds"] == 2
    with pytest.raises(LimitReachedError):
        _on(store, c)
    # Turning one off makes room.
    store.put_embed(a.id, {"enabled": False})
    assert _on(store, c).enabled


def test_a_lowered_limit_keeps_the_oldest_serving_and_deletes_nothing(store):
    a, b, c = _agency(store, max_embeds=3)
    for box in (a, b, c):
        _on(store, box)
    store.set_org_limits("agency-x", {"embeds": 1})
    assert [store.embed_serving(x) for x in (a, b, c)] == [True, False, False]
    # Kept, on, with their keys: refused, never removed.
    assert all(store.embed_for_box(x.id).enabled for x in (a, b, c))
    assert all(store.embed_key(x.id) is not None for x in (a, b, c))
    # The oldest turned off, the next oldest serves.
    store.put_embed(a.id, {"enabled": False})
    assert [store.embed_serving(x) for x in (b, c)] == [True, False]


def test_turning_on_again_goes_to_the_back_of_the_line(store):
    a, b, _ = _agency(store, max_embeds=2)
    _on(store, a)
    _on(store, b)
    store.put_embed(a.id, {"enabled": False})
    _on(store, a)
    store.set_org_limits("agency-x", {"embeds": 1})
    assert [store.embed_serving(x) for x in (a, b)] == [False, True]


def test_unsetting_the_limit_serves_none_outside_the_default_org(store):
    [a, *_] = _agency(store, max_embeds=1)
    _on(store, a)
    store.set_org_limits("agency-x", {"embeds": None})
    assert store.embed_serving(a) is False


def test_a_torn_down_agent_cannot_have_an_embed(store):
    [a, *_] = _agency(store, max_embeds=1)
    store.update_box_status(a.id, "torn_down")
    with pytest.raises(UnknownEntityError):
        _on(store, a)


# -- settings, keys and sites ------------------------------------------------------------


def test_the_first_change_makes_the_embed_with_the_default_prompt(store):
    box = store.create_box("eng-a")
    embed = store.put_embed(box.id, {"title": "Help"}, default_prompt="You are kind.")
    assert (embed.enabled, embed.public_prompt, embed.title) == (False, "You are kind.", "Help")
    # Kept afterwards: the default only seeds a new embed.
    again = store.put_embed(box.id, {"greeting": "Hi"}, default_prompt="Something else")
    assert (again.public_prompt, again.greeting, again.title) == ("You are kind.", "Hi", "Help")


def test_turning_on_makes_one_key_and_rotating_revokes_it(store):
    box = store.create_box("eng-a")
    _on(store, box)
    first = store.embed_key(box.id)
    assert first is not None and is_public_key(first.public_key)
    # Off and on again keeps the same key: a snippet already pasted still works.
    store.put_embed(box.id, {"enabled": False})
    _on(store, box)
    assert store.embed_key(box.id).public_key == first.public_key

    second = store.rotate_embed_key(box.id)
    assert second.public_key != first.public_key
    assert store.embed_key(box.id) == second
    assert store.embed_key_by_public(first.public_key).revoked_at is not None
    assert store.embed_key_by_public(second.public_key).revoked_at is None


def test_rotating_needs_an_embed(store):
    box = store.create_box("eng-a")
    with pytest.raises(UnknownEntityError):
        store.rotate_embed_key(box.id)


def test_sites_are_replaced_whole(store):
    box = store.create_box("eng-a")
    _on(store, box)
    assert store.set_embed_origins(box.id, ["https://b.example", "https://a.example"]) == [
        "https://a.example",
        "https://b.example",
    ]
    assert store.set_embed_origins(box.id, ["https://c.example"]) == ["https://c.example"]
    # Read, then changed by someone else first: refused, with the list as it is.
    from flotta.store import EmbedOriginsChanged

    with pytest.raises(EmbedOriginsChanged) as refused:
        store.set_embed_origins(box.id, [], expected=["https://a.example"])
    assert refused.value.origins == ["https://c.example"]
    assert store.embed_origins(box.id) == ["https://c.example"]
    assert store.set_embed_origins(
        box.id, ["https://c.example"], expected=["https://c.example"]
    ) == ["https://c.example"]
    assert store.embed_origins(box.id) == ["https://c.example"]


# -- conversations -------------------------------------------------------------------


def _conversation(store, box, visitor="visitor-0123456789ab", origin="https://a.example"):
    return store.open_embed_conversation(box.id, visitor_id=visitor, origin=origin)


def test_a_conversation_resumes_only_for_its_visitor_on_its_site(store):
    box = store.create_box("eng-a")
    first = _conversation(store, box)
    same = store.open_embed_conversation(
        box.id, visitor_id=first.visitor_id, origin=first.origin, conversation_id=first.id
    )
    assert same.id == first.id
    for visitor, origin in (
        ("someone-else-0123456", first.origin),
        (first.visitor_id, "https://b.example"),
    ):
        other = store.open_embed_conversation(
            box.id, visitor_id=visitor, origin=origin, conversation_id=first.id
        )
        assert other.id != first.id
    # Another agent's id starts a new conversation, and reads as none.
    other_box = store.create_box("eng-b")
    assert store.embed_conversation(other_box.id, first.id) is None


def test_messages_count_turns_and_read_back_in_order(store):
    box = store.create_box("eng-a")
    c = _conversation(store, box)
    store.add_embed_message(c, "visitor", "Hello")
    store.add_embed_message(c, "assistant", "Hi", citations=[{"n": 1, "url": "https://a/x"}])
    store.add_embed_message(c, "visitor", "Thanks")
    messages = store.embed_messages(box.id, c.id)
    assert [(m.role, m.text) for m in messages] == [
        ("visitor", "Hello"),
        ("assistant", "Hi"),
        ("visitor", "Thanks"),
    ]
    assert messages[1].citations == [{"n": 1, "url": "https://a/x"}]
    assert store.embed_conversation(box.id, c.id).turn_count == 2
    with pytest.raises(ValueError):
        store.add_embed_message(c, "operator", "no")


def test_conversations_page_newest_first(store):
    box = store.create_box("eng-a")
    now = datetime.now(UTC)
    made = []
    for i in range(5):
        c = _conversation(store, box, visitor=f"visitor-{i:016d}")
        store.add_embed_message(c, "visitor", "hi", now=now + timedelta(seconds=i))
        made.append(c.id)
    first = store.embed_conversations(box.id, limit=2)
    second = store.embed_conversations(box.id, limit=2, before=first[-1].id)
    third = store.embed_conversations(box.id, limit=2, before=second[-1].id)
    assert [c.id for c in first + second + third] == list(reversed(made))


def test_deleting_a_conversation_takes_its_messages(store):
    box = store.create_box("eng-a")
    c = _conversation(store, box)
    store.add_embed_message(c, "visitor", "Hello")
    assert store.delete_embed_conversation(box.id, c.id)
    assert store.embed_conversation(box.id, c.id) is None
    assert store.embed_messages(box.id, c.id) == []
    assert store.delete_embed_conversation(box.id, c.id) is False


def test_turns_are_counted_by_visitor_and_by_embed(store):
    box = store.create_box("eng-a")
    now = datetime.now(UTC)
    mine = _conversation(store, box, visitor="visitor-aaaaaaaaaaaa")
    theirs = _conversation(store, box, visitor="visitor-bbbbbbbbbbbb")
    store.add_embed_message(mine, "visitor", "1", now=now - timedelta(hours=2))
    store.add_embed_message(mine, "visitor", "2", now=now - timedelta(minutes=10))
    store.add_embed_message(mine, "assistant", "not a turn", now=now)
    store.add_embed_message(theirs, "visitor", "3", now=now)
    hour_ago = now - timedelta(hours=1)
    assert store.embed_visitor_turns(box.id, hour_ago, visitor_id=mine.visitor_id)[0] == 1
    assert store.embed_visitor_turns(box.id, hour_ago)[0] == 2
    assert store.embed_visitor_turns(box.id, now - timedelta(days=1))[0] == 3


def _ended(store, c, question, status, *, at, priced=None, error_code=None):
    """A turn of `c` queued at `at` that ended as `status`, with one call if
    `priced`, built as the embed service builds one: the visitor's message is
    written only once the turn runs, so a turn turned away (`busy`) or
    cancelled in the queue, or still `queued`, has none."""
    from decimal import Decimal

    from flotta.gateway.fake import FAKE_MODEL

    turn = store.enqueue_embed_turn(c, stale_after_s=90, now=at)
    if status in ("done", "interrupted", "failed", "running"):
        assert store.try_start_embed_turn(turn.id, cap=100, now=at)[0] == "running"
        assert store.add_embed_turn_message(c, turn.id, question, now=at) is not None
    if priced is not None:
        store.record_usage(
            c.box_id,
            model=FAKE_MODEL if priced else "no-such/model",
            upstream="custom",
            tokens_in=1_000_000,
            tokens_out=0,
            idempotency_key=f"{turn.id}-call",
            eur_per_usd=Decimal("1"),
            embed_turn_id=turn.id,
        )
    if status not in ("queued", "running"):
        assert store.finish_embed_turn(turn.id, status, error_code=error_code, now=at)
    return turn


def test_a_day_counts_turns_conversations_cost_and_endings(store):
    """FLOTTA-293: the Embed tab's "Today", in the same SQL on both engines."""
    from flotta.gateway.fake import FAKE_PRICE

    store.refresh_prices([FAKE_PRICE])
    box = store.create_box("eng-a")
    now = datetime.now(UTC).replace(microsecond=0)
    midnight = now.replace(hour=0, minute=0, second=0)
    early = midnight + timedelta(seconds=1)
    yesterday = midnight - timedelta(hours=1)
    a = _conversation(store, box, visitor="visitor-aaaaaaaaaaaa")
    _ended(store, a, "old", "done", at=yesterday, priced=True)
    _ended(store, a, "one", "done", at=early, priced=True)
    _ended(store, a, "two", "interrupted", at=early)
    b = _conversation(store, box, visitor="visitor-bbbbbbbbbbbb")
    _ended(store, b, "three", "busy", at=early)
    _ended(store, b, "four", "cancelled", at=early)
    # A queued turn the reaper gave up on turned no visitor away.
    _ended(store, b, "five", "busy", at=early, error_code="timeout")
    # A visitor who opened the chat and wrote nothing is not a conversation.
    _conversation(store, box, visitor="visitor-eeeeeeeeeeee")

    day = store.embed_day(box.id, midnight)
    # Only turns that ran wrote a visitor's message: `b`'s three never did.
    assert day["turns"] == 2 and day["conversations"] == 1
    assert day["cut_short"] == 2 and day["busy"] == 1
    assert day["cost_eur_nano"] > 0
    assert day["cost_eur_nano"] < store.embed_day(box.id, yesterday)["cost_eur_nano"]
    # A call with no price makes the sum unknown, never short.
    _ended(store, b, "six", "done", at=early, priced=False)
    day = store.embed_day(box.id, midnight)
    assert day["cost_eur_nano"] is None and day["conversations"] == 2
    assert store.embed_day(store.create_box("eng-b").id, midnight) == {
        "turns": 0,
        "conversations": 0,
        "cost_eur_nano": 0,
        "cut_short": 0,
        "busy": 0,
    }


def test_summaries_give_questions_status_and_cost_of_this_agents_conversations(store):
    from flotta.gateway.fake import FAKE_PRICE

    store.refresh_prices([FAKE_PRICE])
    box = store.create_box("eng-a")
    other = store.create_box("eng-b")
    now = datetime.now(UTC)
    a = _conversation(store, box, visitor="visitor-aaaaaaaaaaaa")
    _ended(store, a, "first?", "done", at=now - timedelta(minutes=3), priced=True)
    _ended(store, a, "middle?", "done", at=now - timedelta(minutes=2))
    _ended(store, a, "last?", "interrupted", at=now - timedelta(minutes=1))
    b = _conversation(store, box, visitor="visitor-bbbbbbbbbbbb")
    _ended(store, b, "only?", "running", at=now)
    # A turn that failed and was then answered: the conversation is fine now.
    recovered = _conversation(store, box, visitor="visitor-ffffffffffff")
    _ended(store, recovered, "first try", "failed", at=now - timedelta(minutes=2))
    _ended(store, recovered, "again", "done", at=now - timedelta(minutes=1))
    # Turned away before it ran: no question was written.
    away = _conversation(store, box, visitor="visitor-gggggggggggg")
    _ended(store, away, "never written", "busy", at=now)
    c = _conversation(store, other, visitor="visitor-cccccccccccc")
    _ended(store, c, "not yours", "done", at=now)
    empty = _conversation(store, box, visitor="visitor-dddddddddddd")

    said = store.embed_conversation_summaries(
        box.id, [a.id, b.id, c.id, empty.id, recovered.id, away.id]
    )
    assert said[a.id]["first_question"] == "first?" and said[a.id]["last_question"] == "last?"
    assert said[a.id]["status"] == "cut_short" and said[a.id]["cost_eur_nano"] > 0
    assert said[b.id] == {
        "first_question": "only?",
        "last_question": None,
        "status": "in_progress",
        "cost_eur_nano": 0,
        "actions": {"succeeded": 0, "failed": 0, "running": 0},
    }
    # Another agent's conversation says nothing, even asked for by id.
    assert said[c.id]["first_question"] is None and said[c.id]["status"] is None
    assert said[empty.id]["status"] is None
    assert said[recovered.id]["status"] == "answered"
    assert said[away.id] == {
        "first_question": None,
        "last_question": None,
        "status": "busy",
        "cost_eur_nano": 0,
        "actions": {"succeeded": 0, "failed": 0, "running": 0},
    }
    assert store.embed_conversation_summaries(box.id, []) == {}


def test_summaries_answer_for_every_id_however_many(store):
    """Read 500 at a time, so the 501st is answered like the first."""
    box = store.create_box("eng-a")
    now = datetime.now(UTC)
    late = _conversation(store, box, visitor="visitor-aaaaaaaaaaaa")
    _ended(store, late, "the last one?", "done", at=now)
    ids = [f"ec-{n:024x}" for n in range(600)] + [late.id]
    said = store.embed_conversation_summaries(box.id, ids)
    assert len(said) == 601
    assert said[late.id]["first_question"] == "the last one?"


# -- the shared rate counter ----------------------------------------------------------------


def test_a_rate_bucket_fills_and_reopens_in_the_next_window(store):
    at = datetime(2026, 12, 5, 12, 0, 10, tzinfo=UTC)
    for _ in range(3):
        assert store.embed_rate_hit([("key:k", 3)], window_s=60, now=at) == 0
    assert store.embed_rate_hit([("key:k", 3)], window_s=60, now=at) == 50
    assert store.embed_rate_hit([("key:k", 3)], window_s=60, now=at + timedelta(seconds=60)) == 0


def test_a_refused_hit_counts_in_no_bucket(store):
    """Like `hit_all`: over one limit, nothing is spent from another."""
    at = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    store.embed_rate_hit([("visitor:v", 1)], window_s=60, now=at)
    for _ in range(5):
        assert store.embed_rate_hit([("key:k", 2), ("visitor:v", 1)], window_s=60, now=at) > 0
    assert store.embed_rate_hit([("key:k", 2)], window_s=60, now=at) == 0
    assert store.embed_rate_hit([("key:k", 2)], window_s=60, now=at) == 0
    assert store.embed_rate_hit([("key:k", 2)], window_s=60, now=at) > 0


def test_two_callers_sharing_the_store_share_one_count(store):
    """A second embed-service instance is no way round a per-key limit: the
    count is in the store, not in either process."""
    at = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    other = FleetStore(store._url)
    try:
        callers = [store, other] * 3
        answers = [c.embed_rate_hit([("key:shared", 4)], window_s=60, now=at) for c in callers]
    finally:
        other.close()
    assert [a == 0 for a in answers] == [True, True, True, True, False, False]


# -- retention and the purges ----------------------------------------------------------------


def test_the_retention_sweep_deletes_old_conversations_only(store):
    box = store.create_box("eng-a")
    now = datetime.now(UTC)
    old = _conversation(store, box, visitor="visitor-oooooooooooo")
    new = _conversation(store, box, visitor="visitor-nnnnnnnnnnnn")
    store.add_embed_message(old, "visitor", "long ago", now=now - timedelta(days=91))
    store.add_embed_message(new, "visitor", "today", now=now)
    store.embed_rate_hit([("key:k", 5)], window_s=60, now=now - timedelta(days=2))

    counts = store.sweep_embed_retention(days=90, now=now)

    assert counts == {"embed_messages": 1, "embed_conversations": 1, "embed_rate": 1}
    assert store.embed_conversation(box.id, old.id) is None
    assert store.embed_conversation(box.id, new.id) is not None
    assert [m.text for m in store.embed_messages(box.id, new.id)] == ["today"]
    assert store.sweep_embed_retention(days=90, now=now) == {}


def _rows(store, table, box_id):
    return store._conn.execute(
        f"SELECT COUNT(*) AS n FROM {table} WHERE box_id = ?", (box_id,)
    ).fetchone()["n"]


def test_destroying_an_agent_deletes_its_embed(store):
    box = store.create_box("eng-a")
    keep = store.create_box("eng-b")
    for b in (box, keep):
        _on(store, b)
        store.set_embed_origins(b.id, ["https://a.example"])
        store.add_embed_message(_conversation(store, b), "visitor", "Hello")
    key = store.embed_key(box.id).public_key

    store.update_box_status(box.id, "torn_down")

    assert {t: _rows(store, t, box.id) for t in EMBED_TABLES} == dict.fromkeys(EMBED_TABLES, 0)
    assert store.embed_key_by_public(key) is None
    assert all(_rows(store, t, keep.id) for t in EMBED_TABLES)


def test_the_embed_tables_are_purged_with_their_org(store):
    assert set(EMBED_TABLES) <= set(PURGED_BY_BOX)
    assert PURGED_BY["embed_rate"] == "global"
    [a, *_] = _agency(store, max_embeds=1)
    _on(store, a)
    store.set_embed_origins(a.id, ["https://a.example"])
    store.add_embed_message(_conversation(store, a), "visitor", "Hello")
    store.close_org("agency-x", by="operator")
    for box in store.list_boxes_in("agency-x"):
        if box.status != "torn_down":
            store.update_box_status(box.id, "torn_down")
    # A teardown already deleted them; a row left behind any other way (a
    # store from before this rule, a hand edit) goes with the org.
    store._conn.execute(
        "INSERT INTO embed_origins (box_id, origin, created_at) VALUES (?, ?, ?)",
        (a.id, "https://left.example", "2026-01-01T00:00:00+00:00"),
    )
    counts = store.purge_org("agency-x")
    assert counts["embed_origins"] == 1
    assert all(_rows(store, t, a.id) == 0 for t in EMBED_TABLES)


def test_no_address_is_stored_raw(store):
    box = store.create_box("eng-a")
    hashed = address_hash("203.0.113.7", "signing-key")
    store.open_embed_conversation(
        box.id, visitor_id="visitor-0123456789ab", origin="https://a.example", address_hash=hashed
    )
    dump = repr(store._conn.execute("SELECT * FROM embed_conversations").fetchall()) + repr(
        store._conn.execute("SELECT * FROM embed_rate").fetchall()
    )
    assert "203.0.113.7" not in dump
    assert hashed != address_hash("203.0.113.7", "another-key")


# -- org caps ------------------------------------------------------------------------------------


def test_caps_are_merged_and_null_takes_the_default(store):
    _agency(store)
    org = store.set_org_embed_caps("agency-x", {"daily_turns": 300, "badge_locked": True})
    from flotta.embed.config import effective_caps, stored_caps

    assert stored_caps(org.embed_caps) == {"daily_turns": 300, "badge_locked": True}
    org = store.set_org_embed_caps("agency-x", {"daily_turns": None, "kb_chunks": 1500})
    assert stored_caps(org.embed_caps) == {"badge_locked": True, "kb_chunks": 1500}
    caps = effective_caps(org.embed_caps, {})
    assert (caps["daily_turns"], caps["badge_locked"], caps["kb_chunks"]) == (1000, True, 1500)
    with pytest.raises(UnknownEntityError):
        store.set_org_embed_caps("nobody", {"daily_turns": 1})


def test_a_list_of_conversations_is_filtered_and_counted_on_both_engines(store):
    """FLOTTA-297: by when last active, by status from the latest turn, and by
    having called an action, in the same SQL on SQLite and Postgres."""
    box = store.create_box("eng-a")
    now = datetime.now(UTC).replace(microsecond=0)
    answered = _conversation(store, box, visitor="visitor-aaaaaaaaaaaa")
    _ended(store, answered, "first", "failed", at=now - timedelta(minutes=3))
    _ended(store, answered, "again", "done", at=now - timedelta(minutes=2))
    cut = _conversation(store, box, visitor="visitor-bbbbbbbbbbbb")
    _ended(store, cut, "cut", "interrupted", at=now)
    live = _conversation(store, box, visitor="visitor-cccccccccccc")
    _ended(store, live, "live", "running", at=now)
    action = store.create_embed_action(
        box.id,
        action_id="ea-000000000000000000000001",
        secret=None,
        name="book_visit",
        title="Book a visit",
        description="When the visitor has picked a time, book it.",
        schema={"type": "object", "properties": {}, "additionalProperties": False},
        target_kind="webhook",
        url="https://hooks.example/book",
        server=None,
        tool=None,
        enabled=True,
        limit=15,
    )
    run, _ = store.begin_embed_action_run(
        action,
        idempotency_key="eak-1",
        request={"fields": {}, "test": False},
        conversation_id=cut.id,
        now=now,
    )
    store.finish_embed_action_run(run.id, "succeeded", attempts=1, now=now)

    def ids(**filters):
        found = {c.id for c in store.embed_conversations(box.id, **filters)}
        assert store.count_embed_conversations(box.id, **filters) == len(found)
        return found

    assert ids() == {answered.id, cut.id, live.id}
    assert ids(status="answered") == {answered.id}
    assert ids(status="cut_short") == {cut.id}
    assert ids(status="in_progress") == {live.id}
    assert ids(status="failed") == set()
    assert ids(with_actions=True) == {cut.id}
    assert ids(since=now + timedelta(minutes=1)) == set()
    assert ids(until=now - timedelta(minutes=1)) == {answered.id}
    assert store.embed_conversation_summaries(box.id, [cut.id])[cut.id]["actions"] == {
        "succeeded": 1,
        "failed": 0,
        "running": 0,
    }
    calls, each = store.embed_action_activity(box.id)
    assert calls == 1 and each[action.id]["calls_24h"] == 1
    assert each[action.id]["last_run"].id == run.id
