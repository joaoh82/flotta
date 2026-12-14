"""Tests for the fleet-state store: three tiers, three state machines, events.

The transition tests are parameterized over entity kind rather than written
three times. The whole point of `_check_transition` taking a kind is that the
*code* is shared while the *vocabularies* are not, and a test suite that
hand-wrote each tier would let one drift without anyone noticing.
"""

import itertools
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from flotta.pricing import EurRate
from flotta.store import (
    BOX_ACTIVE,
    BOX_STATUSES,
    BOX_TRANSITIONS,
    TASK_STATUSES,
    TASK_TRANSITIONS,
    WORKSPACE_STATUSES,
    WORKSPACE_TRANSITIONS,
    ConcurrencyLimitError,
    DuplicateBoxError,
    FleetStore,
    InvalidStatusError,
    InvalidTransitionError,
    ToolLimitError,
    UnknownEntityError,
    is_terminal,
)

#: Engines this suite runs against. Postgres is included only when
#: `$PYTEST_POSTGRES_URL` names a server, so `just check` stays hermetic,
#: offline and $0 — and `just test-postgres` runs the *same* ~90 tests against a
#: real server rather than a separate, smaller file that could drift.
_ENGINES = ["sqlite"]
if os.environ.get("PYTEST_POSTGRES_URL", "").strip():
    _ENGINES.append("postgres")


@pytest.fixture(params=_ENGINES)
def store(request, tmp_path):
    """A FleetStore on each configured engine.

    Parameterised rather than duplicated. M4's claim is that the store behaves
    *identically* on SQLite and Postgres, and the only way to mean that is to
    hold the behaviour fixed and swap what is underneath — a second, smaller
    Postgres-only file would drift from this one and quietly stop proving the
    claim.

    Each Postgres run gets its own schema: the suite asserts on whole-table
    listings (`list_boxes() == []`), so leakage between tests would surface as
    impossible failures far from the cause.
    """
    if request.param == "sqlite":
        with FleetStore(tmp_path / "fleet.db") as s:
            yield s
        return

    import psycopg

    url = os.environ["PYTEST_POSTGRES_URL"].strip()
    schema = f"t{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(url, autocommit=True)
    admin.execute(f'CREATE SCHEMA "{schema}"')
    admin.close()

    sep = "&" if "?" in url else "?"
    fleet = FleetStore(f"{url}{sep}options=-csearch_path%3D{schema}")
    try:
        yield fleet
    finally:
        fleet.close()
        admin = psycopg.connect(url, autocommit=True)
        admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.close()


@pytest.fixture
def box(store):
    return store.create_box("eng-b")


# Per-kind plumbing so the transition tests can be written once. Each entry is
# (statuses, transitions, make an entity, force it into a state, read it back,
# move it legitimately).
KINDS = {
    "box": (BOX_STATUSES, BOX_TRANSITIONS),
    "workspace": (WORKSPACE_STATUSES, WORKSPACE_TRANSITIONS),
    "task": (TASK_STATUSES, TASK_TRANSITIONS),
}


_names = itertools.count()


def _make(store, kind):
    b = store.create_box(f"scratch-{next(_names)}")
    if kind == "box":
        return b.id
    if kind == "workspace":
        return store.create_workspace(b.id).id
    return store.create_task(b.id, "t").id


def _force(store, kind, entity_id, status):
    table = {"box": "boxes", "workspace": "workspaces", "task": "tasks"}[kind]
    store._conn.execute(f"UPDATE {table} SET status = ? WHERE id = ?", (status, entity_id))


def _update(store, kind, entity_id, status):
    return {
        "box": store.update_box_status,
        "workspace": store.update_workspace_status,
        "task": store.update_task_status,
    }[kind](entity_id, status)


def _read(store, kind, entity_id):
    return {"box": store.get_box, "workspace": store.get_workspace, "task": store.get_task}[kind](
        entity_id
    )


# -- creation ---------------------------------------------------------------


def test_create_box_starts_provisioning(store):
    b = store.create_box("lead")
    assert b.status == "provisioning"
    assert b.name == "lead"
    assert b.endpoint is None
    assert b.destroyed_at is None
    assert b.created_at  # stamped
    assert store.get_box(b.id) == b


def test_create_box_explicit_id(store):
    assert store.create_box("lead", box_id="b-fixed").id == "b-fixed"


def test_box_names_are_unique_because_they_are_the_address(store):
    store.create_box("lead")
    with pytest.raises(DuplicateBoxError):
        store.create_box("lead")


def test_get_box_by_name(store):
    b = store.create_box("eng-a")
    assert store.get_box_by_name("eng-a") == b
    assert store.get_box_by_name("nobody") is None


def test_get_box_missing_returns_none(store):
    assert store.get_box("b-nope") is None


def test_create_task_starts_pending(store, box):
    t = store.create_task(box.id, "add OAuth")
    assert t.status == "pending"
    assert t.prompt == "add OAuth"
    assert t.box_id == box.id
    assert t.workspace_id is None
    assert t.finished_at is None
    assert t.cost_estimate is None
    assert t.result is None


def test_create_workspace_starts_provisioning(store, box):
    ws = store.create_workspace(box.id, repo="git@github.com:x/y")
    assert ws.status == "provisioning"
    assert ws.box_id == box.id
    assert ws.repo == "git@github.com:x/y"


def test_a_task_may_point_at_a_workspace(store, box):
    ws = store.create_workspace(box.id)
    t = store.create_task(box.id, "t", workspace_id=ws.id)
    assert t.workspace_id == ws.id


def test_a_task_may_acquire_a_workspace_later(store, box):
    """The FK is nullable because the workspace is created when work needs one."""
    ws = store.create_workspace(box.id)
    t = store.create_task(box.id, "t")
    t = store.update_task_status(t.id, "running", workspace_id=ws.id)
    assert t.workspace_id == ws.id


def test_children_require_a_real_box(store):
    with pytest.raises(UnknownEntityError):
        store.create_task("b-nope", "t")
    with pytest.raises(UnknownEntityError):
        store.create_workspace("b-nope")


def test_a_task_cannot_point_at_an_unknown_workspace(store, box):
    with pytest.raises(UnknownEntityError):
        store.create_task(box.id, "t", workspace_id="ws-nope")


# -- status transitions, per tier -------------------------------------------


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_every_declared_transition_is_accepted(store, kind):
    _, transitions = KINDS[kind]
    for src, dsts in transitions.items():
        for dst in dsts:
            eid = _make(store, kind)
            _force(store, kind, eid, src)
            assert _update(store, kind, eid, dst).status == dst


@pytest.mark.parametrize(
    ("kind", "src", "dst"),
    sorted(
        (kind, src, dst)
        for kind, (statuses, transitions) in KINDS.items()
        for src in statuses
        for dst in statuses
        if dst not in transitions[src]
    ),
)
def test_every_undeclared_transition_is_rejected(store, kind, src, dst):
    eid = _make(store, kind)
    _force(store, kind, eid, src)
    with pytest.raises(InvalidTransitionError):
        _update(store, kind, eid, dst)
    assert _read(store, kind, eid).status == src  # unchanged after rejection


def test_a_box_can_stop_and_start_again(store):
    """The pivot in one test: stopping is not finishing."""
    b = store.create_box("eng-b")
    b = store.update_box_status(b.id, "running")
    b = store.update_box_status(b.id, "stopped")
    assert b.status == "stopped"
    assert b.destroyed_at is None  # a stopped box has not finished
    b = store.update_box_status(b.id, "running")
    assert b.status == "running"


def test_a_box_can_cycle_many_times(store):
    """Forty stop/starts is the normal life of a box, not an edge case."""
    b = store.create_box("eng-b")
    store.update_box_status(b.id, "running")
    for _ in range(20):
        store.update_box_status(b.id, "stopped")
        store.update_box_status(b.id, "running")
    assert store.get_box(b.id).destroyed_at is None


def test_a_stopped_box_can_be_torn_down(store):
    b = store.create_box("eng-b")
    store.update_box_status(b.id, "running")
    store.update_box_status(b.id, "stopped")
    b = store.update_box_status(b.id, "torn_down")
    assert b.status == "torn_down"
    assert b.destroyed_at is not None


def test_a_created_box_may_land_stopped_without_ever_running(store):
    """`provisioning -> stopped` is legal, and only `create_box` should use it.

    `Backend.create` may return a machine that is not running — the protocol
    says so, and on a Firecracker pool that is the normal case. Such a box has
    to sit somewhere true: `running` would be a lie and `torn_down` would
    discard a machine that exists and is costing disk.

    The operator-facing refusal did not go away, it moved to the right layer:
    `provision.stop_box` still rejects stopping a box that never ran, because
    *asking to stop* something mid-provision is a different act from *recording*
    that a freshly created machine is not up. See
    `test_stop_refuses_a_box_that_never_ran_without_writing_an_event`.
    """
    b = store.create_box("eng-b")
    b = store.update_box_status(b.id, "stopped")
    assert b.status == "stopped"
    assert b.destroyed_at is None  # created, idle, recoverable

    # and it can then be woken normally
    assert store.update_box_status(b.id, "running").status == "running"


def test_a_task_cannot_be_stopped(store, box):
    """The bug a single shared STATUSES set would have allowed through."""
    t = store.create_task(box.id, "t")
    with pytest.raises(InvalidStatusError):
        store.update_task_status(t.id, "stopped")


def test_a_box_cannot_be_done(store, box):
    """done/failed describe work, not machines."""
    for status in ("done", "failed", "pending"):
        with pytest.raises(InvalidStatusError):
            store.update_box_status(box.id, status)


def test_a_task_cannot_be_torn_down(store, box):
    """Interrupted work is `failed`; shrugging is not a verdict."""
    t = store.create_task(box.id, "t")
    with pytest.raises(InvalidStatusError):
        store.update_task_status(t.id, "torn_down")


def test_no_resurrection_done_to_running(store, box):
    t = store.create_task(box.id, "t")
    store.update_task_status(t.id, "running")
    store.update_task_status(t.id, "done")
    with pytest.raises(InvalidTransitionError):
        store.update_task_status(t.id, "running")


def test_torn_down_is_terminal_for_a_box(store):
    b = store.create_box("eng-b")
    store.update_box_status(b.id, "torn_down")
    for dst in sorted(BOX_STATUSES):
        with pytest.raises(InvalidTransitionError):
            store.update_box_status(b.id, dst)


def test_a_pending_task_can_fail_without_ever_running(store, box):
    """A task on a box that is killed before it wakes still gets a verdict."""
    t = store.create_task(box.id, "t")
    t = store.update_task_status(t.id, "failed")
    assert t.status == "failed"
    assert t.finished_at is not None


def test_finished_at_stamped_on_terminal_task(store, box):
    t = store.create_task(box.id, "t")
    store.update_task_status(t.id, "running")
    t = store.update_task_status(t.id, "done")
    assert t.finished_at is not None


def test_destroyed_at_is_not_overwritten(store):
    b = store.create_box("eng-b")
    b = store.update_box_status(b.id, "torn_down")
    first = b.destroyed_at
    assert first is not None
    with pytest.raises(InvalidTransitionError):
        store.update_box_status(b.id, "torn_down")
    assert store.get_box(b.id).destroyed_at == first


def test_kill_during_provisioning_stamps_destroyed_at(store):
    b = store.create_box("eng-b")
    b = store.update_box_status(b.id, "torn_down")
    assert b.destroyed_at is not None


def test_update_status_unknown_entity(store):
    with pytest.raises(UnknownEntityError):
        store.update_box_status("b-nope", "running")
    with pytest.raises(UnknownEntityError):
        store.update_task_status("t-nope", "running")
    with pytest.raises(UnknownEntityError):
        store.update_workspace_status("ws-nope", "running")


def test_update_status_invalid_status_value(store, box):
    with pytest.raises(InvalidStatusError):
        store.update_box_status(box.id, "exploded")


def test_endpoint_and_cost_survive_later_updates(store, box):
    store.update_box_status(box.id, "running", endpoint="https://e")
    b = store.update_box_status(box.id, "stopped")
    assert b.endpoint == "https://e"  # COALESCE keeps prior value

    t = store.create_task(box.id, "t")
    store.update_task_status(t.id, "running", cost_estimate=0.04)
    t = store.update_task_status(t.id, "done")
    assert t.cost_estimate == 0.04


def test_task_result_round_trips_as_json(store, box):
    t = store.create_task(box.id, "t")
    store.update_task_status(t.id, "running")
    t = store.update_task_status(t.id, "done", result={"shards": {"passed": 7, "failed": 1}})
    assert t.result == {"shards": {"passed": 7, "failed": 1}}
    # Reread from disk, not from the in-flight object.
    assert store.get_task(t.id).result["shards"]["failed"] == 1


# -- listing filters --------------------------------------------------------


def test_list_boxes_all_and_filtered(store):
    a = store.create_box("a")
    b = store.create_box("b")
    c = store.create_box("c")
    store.update_box_status(b.id, "running")
    store.update_box_status(c.id, "running")
    store.update_box_status(c.id, "stopped")

    assert {x.id for x in store.list_boxes()} == {a.id, b.id, c.id}
    assert [x.id for x in store.list_boxes(status="provisioning")] == [a.id]
    assert [x.id for x in store.list_boxes(status="running")] == [b.id]
    assert [x.id for x in store.list_boxes(status="stopped")] == [c.id]
    assert store.list_boxes(status="torn_down") == []


def test_list_tasks_scoped_by_box_and_status(store):
    b1 = store.create_box("one")
    b2 = store.create_box("two")
    t1 = store.create_task(b1.id, "a")
    t2 = store.create_task(b1.id, "b")
    t3 = store.create_task(b2.id, "c")
    store.update_task_status(t2.id, "running")

    assert {t.id for t in store.list_tasks()} == {t1.id, t2.id, t3.id}
    assert {t.id for t in store.list_tasks(box_id=b1.id)} == {t1.id, t2.id}
    assert [t.id for t in store.list_tasks(status="running")] == [t2.id]
    assert [t.id for t in store.list_tasks(box_id=b1.id, status="running")] == [t2.id]


def test_list_workspaces_scoped_by_box(store):
    b1 = store.create_box("one")
    b2 = store.create_box("two")
    w1 = store.create_workspace(b1.id)
    w2 = store.create_workspace(b2.id)
    assert {w.id for w in store.list_workspaces()} == {w1.id, w2.id}
    assert [w.id for w in store.list_workspaces(box_id=b1.id)] == [w1.id]


def test_listing_rejects_unknown_status(store):
    with pytest.raises(InvalidStatusError):
        store.list_boxes(status="zombie")
    with pytest.raises(InvalidStatusError):
        store.list_tasks(status="zombie")


def test_listing_an_empty_store(store):
    assert store.list_boxes() == []
    assert store.list_tasks() == []
    assert store.list_workspaces() == []


# -- events -----------------------------------------------------------------


def test_add_and_get_events_in_order(store, box):
    e1 = store.add_event("box", box.id, "spawned", {"backend": "modal"})
    e2 = store.add_event("box", box.id, "running")
    e3 = store.add_event("box", box.id, "stopped", {"reason": "idle"})

    events = store.get_events("box", box.id)
    assert [e.id for e in events] == [e1.id, e2.id, e3.id]
    assert [e.type for e in events] == ["spawned", "running", "stopped"]
    assert events[0].payload == {"backend": "modal"}
    assert events[1].payload is None
    assert events[2].payload == {"reason": "idle"}
    assert all(e.entity_id == box.id and e.entity_kind == "box" and e.ts for e in events)


def test_events_are_scoped_per_entity(store):
    b1 = store.create_box("one")
    b2 = store.create_box("two")
    store.add_event("box", b1.id, "spawned")
    store.add_event("box", b2.id, "spawned")
    store.add_event("box", b1.id, "stopped")
    assert [e.type for e in store.get_events("box", b1.id)] == ["spawned", "stopped"]
    assert [e.type for e in store.get_events("box", b2.id)] == ["spawned"]


def test_an_id_collision_across_kinds_does_not_leak_events(store):
    """Polymorphic keys mean the kind is load-bearing, not decorative."""
    b = store.create_box("one", box_id="shared-id")
    store.create_task(b.id, "t", task_id="shared-id")
    store.add_event("box", "shared-id", "box-event")
    store.add_event("task", "shared-id", "task-event")
    assert [e.type for e in store.get_events("box", "shared-id")] == ["box-event"]
    assert [e.type for e in store.get_events("task", "shared-id")] == ["task-event"]


def test_add_event_unknown_entity(store):
    """The FK is gone with the polymorphic key, so the check has to be ours."""
    with pytest.raises(UnknownEntityError):
        store.add_event("box", "b-nope", "spawned")
    with pytest.raises(UnknownEntityError):
        store.add_event("task", "t-nope", "spawned")
    with pytest.raises(UnknownEntityError):
        store.add_event("workspace", "ws-nope", "spawned")


def test_add_event_unknown_kind(store, box):
    with pytest.raises(InvalidStatusError):
        store.add_event("shard", box.id, "spawned")


def test_get_events_unknown_entity(store):
    with pytest.raises(UnknownEntityError):
        store.get_events("box", "b-nope")


def test_get_events_none_yet(store, box):
    assert store.get_events("box", box.id) == []


def test_box_timeline_spans_all_three_tiers(store, box):
    ws = store.create_workspace(box.id)
    t = store.create_task(box.id, "t", workspace_id=ws.id)
    store.add_event("box", box.id, "running")
    store.add_event("task", t.id, "spawned")
    store.add_event("workspace", ws.id, "provisioned")
    store.add_event("task", t.id, "completed")
    store.add_event("box", box.id, "stopped")

    timeline = store.get_box_timeline(box.id)
    assert [e.type for e in timeline] == [
        "running",
        "spawned",
        "provisioned",
        "completed",
        "stopped",
    ]
    assert [e.entity_kind for e in timeline] == ["box", "task", "workspace", "task", "box"]


def test_box_timeline_excludes_other_boxes(store):
    b1 = store.create_box("one")
    b2 = store.create_box("two")
    t2 = store.create_task(b2.id, "t")
    store.add_event("box", b1.id, "mine")
    store.add_event("task", t2.id, "theirs")
    assert [e.type for e in store.get_box_timeline(b1.id)] == ["mine"]


def test_box_timeline_unknown_box(store):
    with pytest.raises(UnknownEntityError):
        store.get_box_timeline("b-nope")


# -- persistence ------------------------------------------------------------


def test_state_survives_reopen(tmp_path):
    db = tmp_path / "fleet.db"
    with FleetStore(db) as s:
        b = s.create_box("eng-b")
        s.update_box_status(b.id, "running", endpoint="https://e")
        s.update_box_status(b.id, "stopped")
        t = s.create_task(b.id, "add OAuth")
        s.add_event("box", b.id, "spawned")
        bid, tid = b.id, t.id
    with FleetStore(db) as s:
        b = s.get_box(bid)
        assert b is not None
        # A stopped box surviving a reopen is the file-level version of the
        # thesis: the machine is still there tomorrow.
        assert (b.status, b.endpoint) == ("stopped", "https://e")
        assert s.get_task(tid).prompt == "add OAuth"
        assert [e.type for e in s.get_events("box", bid)] == ["spawned"]


# -- concurrency cap --------------------------------------------------------


def test_boxes_are_uncapped_without_an_agents_limit(store):
    """Forty agents is the product. Only work gets rationed by the fleet; an
    org's plan may set an agents limit (FLOTTA-183, `test_org_limits.py`)."""
    for i in range(40):
        store.create_box(f"eng-{i}")
    assert len(store.list_boxes()) == 40


def test_create_task_without_a_cap_is_unchanged(store, box):
    """The cap is opt-in; omitting max_live must not start refusing spawns."""
    for i in range(5):
        store.create_task(box.id, f"task {i}")
    assert len(store.list_tasks()) == 5


def test_cap_refuses_once_the_limit_is_reached(store, box):
    store.create_task(box.id, "first", max_live=1)
    with pytest.raises(ConcurrencyLimitError) as excinfo:
        store.create_task(box.id, "second", max_live=1)
    assert excinfo.value.limit == 1
    assert len(excinfo.value.live_ids) == 1


def test_cap_names_the_live_tasks_so_there_is_something_to_act_on(store, box):
    a = store.create_task(box.id, "a", max_live=2)
    b = store.create_task(box.id, "b", max_live=2)
    with pytest.raises(ConcurrencyLimitError) as excinfo:
        store.create_task(box.id, "c", max_live=2)
    assert set(excinfo.value.live_ids) == {a.id, b.id}
    assert a.id in str(excinfo.value)


def test_cap_counts_across_boxes(store):
    """The cap is about total concurrent work, not work per machine."""
    b1 = store.create_box("one")
    b2 = store.create_box("two")
    store.create_task(b1.id, "a", max_live=1)
    with pytest.raises(ConcurrencyLimitError):
        store.create_task(b2.id, "b", max_live=1)


def test_cap_allows_a_spawn_below_the_limit(store, box):
    store.create_task(box.id, "first", max_live=3)
    store.create_task(box.id, "second", max_live=3)
    assert len(store.list_tasks()) == 2


@pytest.mark.parametrize("terminal", ["done", "failed"])
def test_terminal_tasks_do_not_count_toward_the_cap(store, box, terminal):
    """Finished work holds no slot — otherwise the fleet jams after one task."""
    first = store.create_task(box.id, "first", max_live=1)
    store.update_task_status(first.id, "running")
    store.update_task_status(first.id, terminal)

    second = store.create_task(box.id, "second", max_live=1)
    assert second.id != first.id


def test_pending_counts_as_live(store, box):
    """A task mid-launch holds a slot; otherwise two spawns race past the cap."""
    first = store.create_task(box.id, "first", max_live=1)
    assert first.status == "pending"
    with pytest.raises(ConcurrencyLimitError):
        store.create_task(box.id, "second", max_live=1)


def test_a_refused_task_leaves_no_row_behind(store, box):
    """The rollback must be real — a phantom row would hold a slot forever."""
    store.create_task(box.id, "first", max_live=1)
    with pytest.raises(ConcurrencyLimitError):
        store.create_task(box.id, "second", max_live=1)
    assert [t.prompt for t in store.list_tasks()] == ["first"]
    assert store.count_live_tasks() == 1


def test_count_live_tasks_ignores_terminal(store, box):
    a = store.create_task(box.id, "a")
    store.create_task(box.id, "b")
    assert store.count_live_tasks() == 2
    store.update_task_status(a.id, "running")
    store.update_task_status(a.id, "done")
    assert store.count_live_tasks() == 1


def test_workspace_cap_is_the_same_mechanism(store, box):
    """M6 will use this; wiring it now means the guard is tested before it matters."""
    store.create_workspace(box.id, max_live=1)
    with pytest.raises(ConcurrencyLimitError) as excinfo:
        store.create_workspace(box.id, max_live=1)
    assert excinfo.value.noun == "workspace"
    assert store.count_live_workspaces() == 1


def test_a_torn_down_workspace_frees_its_slot(store, box):
    first = store.create_workspace(box.id, max_live=1)
    store.update_workspace_status(first.id, "torn_down")
    assert store.create_workspace(box.id, max_live=1).id != first.id


# -- active vs live ---------------------------------------------------------


def test_a_stopped_box_is_not_active_but_is_not_terminal(store):
    """The distinction v0.1's single LIVE set could not express."""
    b = store.create_box("eng-b")
    store.update_box_status(b.id, "running")
    assert store.count_active_boxes() == 1

    store.update_box_status(b.id, "stopped")
    assert store.count_active_boxes() == 0  # costs disk, not CPU
    assert not is_terminal("box", "stopped")  # still exists, still transitions
    assert "stopped" not in BOX_ACTIVE


def test_is_terminal_is_per_kind(store):
    assert is_terminal("box", "torn_down")
    assert not is_terminal("box", "stopped")
    assert is_terminal("task", "done")
    assert is_terminal("task", "failed")
    assert not is_terminal("task", "pending")
    assert is_terminal("workspace", "torn_down")


# -- the guard that makes the caps correct ----------------------------------


def test_every_read_check_write_is_guarded():
    """`BEGIN IMMEDIATE` (or a Postgres table lock) is what makes the store's
    read-check-write sequences safe, and nothing else in this suite notices if
    it goes away.

    That was demonstrated the hard way during the Postgres migration: an
    editing slip left three transactions unguarded and all 453 tests still
    passed. A concurrency guarantee no test can see is a guarantee waiting to
    be deleted, so this reads the source and insists.
    """
    import inspect
    import re

    from flotta import store as store_module

    source = inspect.getsource(store_module)
    unguarded = re.findall(r"with self\._conn\.transaction\(\s*\)", source)
    assert not unguarded, (
        f"{len(unguarded)} transaction(s) opened without a guard. Every "
        "transaction in the store is a read-check-write; an unguarded one "
        "silently drops to an optimistic BEGIN and the caps become racy."
    )
    # The one transaction allowed no table guard on Postgres is the embed
    # queue's (FLOTTA-289), which serializes one embed's turns with an advisory
    # lock instead of locking `embed_turns` for every embed. Anything else
    # passing `guard=None`, or this one losing its lock, fails here.
    for found in re.finditer(r"transaction\(\s*guard=None", source):
        following = source[found.start() : found.start() + 400]
        assert "pg_advisory_xact_lock" in following, (
            "a transaction with guard=None that takes no advisory lock: "
            + source[found.start() : found.start() + 120]
        )


def test_the_guard_names_a_real_table():
    """Read from the schema, not from a list kept beside it.

    This test used to hardcode the table names, and the list had already gone
    stale — it never learned about `box_repos`, so a guard naming that table
    would have failed for being right. A duplicate of the schema is a thing
    that drifts; the schema is the only copy that cannot.
    """
    import inspect
    import re

    from flotta import migrations as migrations_module
    from flotta import store as store_module

    source = inspect.getsource(store_module)
    tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", source))
    # Tables from M11 on arrive by migration, as a plain CREATE TABLE.
    tables |= set(re.findall(r"CREATE TABLE (?!IF )(\w+)", inspect.getsource(migrations_module)))
    # The migration runner takes a guard too, on a table the baseline creates.
    named = set(re.findall(r'transaction\(guard="(\w+)"\)', source))
    named |= set(re.findall(r'transaction\(guard="(\w+)"\)', inspect.getsource(migrations_module)))

    assert tables, "no tables found — has the schema moved?"
    assert named, "expected guarded transactions"
    assert named <= tables, f"guard names a table that does not exist: {named - tables}"


# -- FLOTTA-28: a destroyed agent's name comes back --------------------------


def test_a_released_name_can_be_used_again(store):
    """`name` is UNIQUE across every row, torn-down ones included — so a name
    was spent the moment it was used, and destroying `eng-a` meant never having
    an `eng-a` again."""
    first = store.create_box("eng-a")
    store.update_box_status(first.id, "torn_down")
    store.release_name(first.id)

    second = store.create_box("eng-a")
    assert second.id != first.id
    assert store.get_box_by_name("eng-a").id == second.id, "the name now points at the live box"


def test_the_tombstone_keeps_its_history(store):
    """Events are keyed by box id, so a renamed row loses nothing — the record
    of what that agent did is the reason not to delete it outright."""
    box = store.create_box("eng-a")
    store.add_event("box", box.id, "running", {"endpoint": "fake://a/1"})
    store.update_box_status(box.id, "torn_down")
    released = store.release_name(box.id)

    assert released == f"eng-a@{box.id}"
    # `update_box_status` does not write events — callers do — so this is the
    # one event the test itself recorded, still there after the rename.
    assert [e.type for e in store.get_events("box", box.id)] == ["running"]
    assert store.get_box(box.id).name == released, "still findable by id"


def test_releasing_twice_does_not_stack_suffixes(store):
    """Teardown is idempotent and may run again on an already-closed box."""
    box = store.create_box("eng-a")
    store.update_box_status(box.id, "torn_down")

    first = store.release_name(box.id)
    assert store.release_name(box.id) is None
    assert store.get_box(box.id).name == first


def test_a_live_box_still_owns_its_name(store):
    """The constraint is not being loosened — it is the address. Only a
    tombstone gets out of the way."""
    store.create_box("eng-a")
    with pytest.raises(DuplicateBoxError):
        store.create_box("eng-a")


# -- a box name is an address -----------------------------------------------
#
# Nothing validated one until a typo in the app's Create box (`Eng-f`) reached
# Fly, which answered "Name under 63 chars using numbers, lowercase letters and
# dashes" — after the row existed. That cost a provision, left a `torn_down`
# row, and took the name with it: `release_name` runs only in `teardown_box`,
# so a failed provision keeps its name forever.


@pytest.mark.parametrize("name", ["eng-a", "lead", "a", "b2", "x" * 63, "  eng-f  "])
def test_a_name_that_can_be_an_address_is_accepted(name):
    from flotta.store import validate_box_name

    assert validate_box_name(name) == name.strip()


@pytest.mark.parametrize(
    "name",
    [
        "Eng-f",  # the one that actually happened
        "ENG",
        "eng_f",  # underscore: legal in a Fly app name, not in a DNS label
        "eng f",
        "-eng",
        "eng-",
        "eng.f",
        "x" * 64,
        "",
        "   ",
    ],
)
def test_a_name_that_cannot_be_an_address_is_refused(name):
    from flotta.store import InvalidBoxNameError, validate_box_name

    with pytest.raises(InvalidBoxNameError):
        validate_box_name(name)


def test_the_refusal_names_the_fix_rather_than_restating_the_rule():
    """Case is the overwhelmingly common miss, and the fix is one keystroke."""
    from flotta.store import InvalidBoxNameError, validate_box_name

    with pytest.raises(InvalidBoxNameError, match="eng-f"):
        validate_box_name("Eng-f")


def test_a_refused_name_is_not_silently_corrected():
    """Lowercasing `Eng-f` behind the caller would mean the name they typed is
    not the name they got — and the address they were told about is not the one
    that answers. Whitespace is the one exception: invisible, never meant."""
    from flotta.store import InvalidBoxNameError, validate_box_name

    with pytest.raises(InvalidBoxNameError):
        validate_box_name("Eng-f")
    assert validate_box_name(" eng-f ") == "eng-f"


def test_a_refused_create_writes_nothing_and_keeps_the_name_free(store):
    """The acceptance criterion. A refusal that inserted first would cost the
    caller the very name they were about to correct."""
    from flotta.store import InvalidBoxNameError

    before = len(store.list_boxes())
    with pytest.raises(InvalidBoxNameError):
        store.create_box("Eng-f")
    assert len(store.list_boxes()) == before

    # And the name it should have been is untouched.
    assert store.create_box("eng-f").name == "eng-f"


def test_every_caller_inherits_the_rule_because_it_lives_in_create_box(store):
    """Not three checks that drift. `provision.create_box` and the API validate
    early to save a round trip; this is what makes them redundant rather than
    load-bearing."""
    from flotta.store import InvalidBoxNameError

    with pytest.raises(InvalidBoxNameError):
        store.create_box("Eng-f", box_id="b-forced")


# -- FLOTTA-40: who an agent is, as opposed to where it lives ---------------


def test_an_agent_can_have_a_name_that_is_not_its_address(store):
    """`name` is a DNS label because it is the address. This is the other
    thing — the label a person uses — and it may contain anything."""
    b = store.create_box("eng-f")
    meta = store.set_box_meta(
        b.id,
        display_name="Reviewer — backend PRs",
        description="Reviews backend pull requests and leaves comments.",
        instructions="You are a careful backend reviewer.",
    )
    assert meta.display_name == "Reviewer — backend PRs"
    assert store.meta_for_box(b.id) == meta
    assert store.get_box(b.id).name == "eng-f"  # the address is untouched


def test_meta_is_absent_until_set_and_empty_becomes_none(store):
    """ "No description" is a state, not an empty string that renders as a
    blank line."""
    b = store.create_box("eng-f")
    assert store.meta_for_box(b.id) is None
    meta = store.set_box_meta(b.id, display_name="   ", description="", instructions=None)
    assert (meta.display_name, meta.description, meta.instructions) == (None, None, None)


def test_meta_is_replaced_not_merged(store):
    b = store.create_box("eng-f")
    store.set_box_meta(b.id, display_name="One", description="first")
    store.set_box_meta(b.id, display_name="Two")
    assert store.meta_for_box(b.id).description is None


def test_meta_for_boxes_is_one_query_for_the_fleet(store):
    a = store.create_box("eng-a")
    b = store.create_box("eng-b")
    store.set_box_meta(a.id, display_name="A")
    found = store.meta_for_boxes([a.id, b.id, "b-nope"])
    assert set(found) == {a.id}
    assert store.meta_for_boxes([]) == {}


def test_meta_needs_a_real_box(store):
    with pytest.raises(UnknownEntityError):
        store.set_box_meta("b-nope", display_name="ghost")


@pytest.mark.parametrize(
    ("field", "limit"),
    [("display_name", 80), ("description", 500), ("instructions", 16_000)],
)
def test_meta_has_a_ceiling_per_field(store, field, limit):
    """Instructions travel to the box as an environment value, and machine
    config has practical limits. A ceiling, not a target."""
    from flotta.store import InvalidBoxMetaError

    b = store.create_box("eng-f")
    store.set_box_meta(b.id, **{field: "x" * limit})  # at the limit is fine
    with pytest.raises(InvalidBoxMetaError, match="too long"):
        store.set_box_meta(b.id, **{field: "x" * (limit + 1)})


def test_the_meta_table_appears_on_a_store_that_predates_it(tmp_path):
    """The reason this is a side table and not two columns on `boxes`.

    A store created before `box_meta` existed gains the table on the next
    open, because `CREATE TABLE IF NOT EXISTS` adds a missing table and
    leaves everything else alone. A new *column* on `boxes` would not appear.
    """
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE boxes (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, status TEXT NOT NULL, "
        "endpoint TEXT, created_at TEXT NOT NULL, destroyed_at TEXT);"
        "INSERT INTO boxes VALUES ('b-old', 'eng-old', 'stopped', 'fly://a/m', '2026-01-01', NULL);"
    )
    old.commit()
    old.close()

    with FleetStore(path) as store:
        assert store.meta_for_box("b-old") is None
        store.set_box_meta("b-old", display_name="Survivor")
        assert store.meta_for_box("b-old").display_name == "Survivor"


# -- how an agent opens a conversation (FLOTTA-279) --------------------------


def test_a_greeting_is_absent_until_set_then_tidied(store):
    b = store.create_box("eng-f")
    assert store.greeting_for_box(b.id) is None
    kept = store.set_box_greeting(
        b.id,
        welcome="  Hi, I am the front desk. ",
        starters=["Book a  visit", "  ", "Opening hours", "Book a visit"],
    )
    assert kept.welcome == "Hi, I am the front desk."
    # One line each, blanks dropped, a repeat kept once.
    assert kept.starters == ("Book a visit", "Opening hours")
    assert store.greeting_for_box(b.id) == kept


def test_a_greeting_is_replaced_whole_and_nothing_is_no_row(store):
    b = store.create_box("eng-f")
    store.set_box_greeting(b.id, welcome="Hello", starters=["One"])
    only = store.set_box_greeting(b.id, starters=["Two"])
    assert (only.welcome, only.starters) == (None, ("Two",))
    assert store.set_box_greeting(b.id, welcome=" ", starters=[]) is None
    assert store.greeting_for_box(b.id) is None


def test_a_rename_leaves_the_greeting_alone(store):
    """Why it is not two columns on `box_meta`: that row is replaced whole."""
    b = store.create_box("eng-f")
    store.set_box_greeting(b.id, welcome="Hello", starters=["One"])
    store.set_box_meta(b.id, display_name="Renamed")
    assert store.greeting_for_box(b.id).welcome == "Hello"


def test_greetings_for_boxes_is_one_query_for_the_fleet(store):
    a = store.create_box("eng-a")
    b = store.create_box("eng-b")
    store.set_box_greeting(a.id, welcome="A")
    assert set(store.greetings_for_boxes([a.id, b.id, "b-nope"])) == {a.id}
    assert store.greetings_for_boxes([]) == {}


@pytest.mark.parametrize(
    ("greeting", "says"),
    [
        ({"welcome": "x" * 601}, "welcome is too long"),
        ({"welcome": 3}, "welcome is text"),
        ({"welcome": "a\x00b"}, "NUL"),
        ({"starters": "Book a visit"}, "starters is a list"),
        ({"starters": [3]}, "a starter is text"),
        ({"starters": ["x" * 141]}, "a starter is too long"),
        ({"starters": ["1", "2", "3", "4"]}, "at most 3 starters"),
    ],
)
def test_a_greeting_that_cannot_be_kept_is_refused(store, greeting, says):
    from flotta.store import InvalidBoxMetaError

    b = store.create_box("eng-f")
    store.set_box_greeting(b.id, welcome="x" * 600, starters=["x" * 140] * 1)  # at the limit
    with pytest.raises(InvalidBoxMetaError, match=says):
        store.set_box_greeting(b.id, **greeting)


def test_a_greeting_needs_a_real_box(store):
    with pytest.raises(UnknownEntityError):
        store.set_box_greeting("b-nope", welcome="ghost")


# -- colleagues (M7: FLOTTA-54, default-allow since FLOTTA-65) ---------------


def _live(store, name):
    box = store.create_box(name)
    store.update_box_status(box.id, "running", endpoint=f"fly://app/{name}")
    return box


def test_every_agent_may_ask_every_other_with_nothing_granted(store):
    """FLOTTA-65: the allowlist made a new agent nobody's colleague until
    someone granted it to each of the others by hand."""
    a, b, c = _live(store, "eng-a"), _live(store, "eng-b"), _live(store, "eng-c")
    assert store.peers_for_box(a.id) == [b.id, c.id]
    assert store.may_message(c.id, a.id)


def test_a_new_agent_is_everyones_colleague_the_moment_it_can_answer(store):
    a = _live(store, "eng-a")
    new = store.create_box("eng-new")
    # Still being built: no machine to answer, so not offered yet.
    assert new.id not in store.peers_for_box(a.id)
    store.update_box_status(new.id, "running", endpoint="fly://app/new")
    assert store.peers_for_box(a.id) == [new.id]


def test_a_sleeping_agent_is_still_a_colleague(store):
    """The door wakes it. Most of the fleet is asleep most of the time."""
    a, b = _live(store, "eng-a"), _live(store, "eng-b")
    store.update_box_status(b.id, "stopped")
    assert store.may_message(a.id, b.id)


def test_an_agent_is_not_its_own_colleague(store):
    a = _live(store, "eng-a")
    assert store.peers_for_box(a.id) == []
    assert not store.may_message(a.id, a.id)
    with pytest.raises(ValueError, match="itself"):
        store.block_peer(a.id, a.id)


def test_a_block_stops_one_direction_only(store):
    a, b = _live(store, "eng-a"), _live(store, "eng-b")
    assert store.block_peer(a.id, b.id) is True
    assert not store.may_message(a.id, b.id)
    assert store.blocked_peers_for_box(a.id) == [b.id]
    assert store.may_message(b.id, a.id)


def test_blocking_twice_is_one_block(store):
    a, b = _live(store, "eng-a"), _live(store, "eng-b")
    store.block_peer(a.id, b.id)
    assert store.block_peer(a.id, b.id) is False
    assert store.blocked_peers_for_box(a.id) == [b.id]


def test_allowing_says_whether_there_was_a_block(store):
    a, b = _live(store, "eng-a"), _live(store, "eng-b")
    store.block_peer(a.id, b.id)
    assert store.allow_peer(a.id, b.id) is True
    assert store.allow_peer(a.id, b.id) is False
    assert store.may_message(a.id, b.id)


def test_a_block_naming_an_agent_that_does_not_exist_is_refused(store):
    a = _live(store, "eng-a")
    with pytest.raises(UnknownEntityError):
        store.block_peer(a.id, "nope")


def test_a_destroyed_agent_is_on_neither_list(store):
    """A block outlives the machine; neither list should name a ghost — and
    the name can be reused (FLOTTA-30), which is why blocks are by id."""
    a, b = _live(store, "eng-a"), _live(store, "eng-b")
    store.block_peer(a.id, b.id)
    store.update_box_status(b.id, "torn_down")
    assert store.peers_for_box(a.id) == []
    assert store.blocked_peers_for_box(a.id) == []


def test_a_reused_name_is_not_blocked_by_its_predecessors_block(store):
    a, old = _live(store, "eng-a"), _live(store, "eng-b")
    store.block_peer(a.id, old.id)
    store.update_box_status(old.id, "torn_down")
    store.release_name(old.id)
    new = _live(store, "eng-b")
    assert store.may_message(a.id, new.id)


def test_both_lists_are_ordered_by_name(store):
    a = _live(store, "eng-a")
    z, m, c = _live(store, "eng-z"), _live(store, "eng-m"), _live(store, "eng-c")
    assert store.peers_for_box(a.id) == [c.id, m.id, z.id]
    store.block_peer(a.id, z.id)
    store.block_peer(a.id, c.id)
    assert store.blocked_peers_for_box(a.id) == [c.id, z.id]


def test_colleagues_are_the_same_client_only(store):
    """M11: another org's agents, and a sibling client's, are on neither list
    — and no block is needed to keep them off."""
    a = _live(store, "eng-a")
    store.create_org("agency-x", "X")
    for client in ("acme", "globex"):
        store.create_client("agency-x", client, client)
    mine, also = (store.create_box(n, org="agency-x", client="acme") for n in ("one", "two"))
    sibling = store.create_box("one", org="agency-x", client="globex")
    for box in (mine, also, sibling):
        store.update_box_status(box.id, "running", endpoint=f"fly://app/{box.name}")

    assert store.peers_for_box(a.id) == []
    assert store.peers_for_box(mine.id) == [also.id]
    assert not store.may_message(mine.id, sibling.id)
    assert not store.may_message(a.id, mine.id)

    # A block the API would refuse, written anyway: still not listed.
    store.block_peer(mine.id, sibling.id)
    assert store.blocked_peers_for_box(mine.id) == []


# -- per-agent model (FLOTTA-39) ---------------------------------------------


def test_an_agent_with_no_model_of_its_own_runs_the_fleets(store, box):
    assert store.model_for_box(box.id) is None


def test_an_agents_model_is_recorded_and_can_be_changed(store, box):
    store.set_box_model(box.id, "z-ai/glm-5.2")
    store.set_box_model(box.id, "anthropic/claude-sonnet-4.5")
    assert store.model_for_box(box.id) == "anthropic/claude-sonnet-4.5"


def test_clearing_an_agents_model_puts_it_back_on_the_fleets(store, box):
    store.set_box_model(box.id, "z-ai/glm-5.2")
    store.set_box_model(box.id, None)
    assert store.model_for_box(box.id) is None
    assert store.models_for_boxes([box.id]) == {}


def test_a_model_that_is_not_one_is_refused_by_the_store(store, box):
    from flotta.inference import InvalidModel

    with pytest.raises(InvalidModel):
        store.set_box_model(box.id, "claude sonnet")


def test_models_are_read_for_the_whole_fleet_at_once(store, box):
    other = store.create_box("eng-c")
    store.set_box_model(other.id, "z-ai/glm-5.2")
    assert store.models_for_boxes([box.id, other.id]) == {other.id: "z-ai/glm-5.2"}
    assert store.models_for_boxes([]) == {}


def test_the_model_table_appears_on_a_store_that_predates_it(tmp_path):
    """A new table, not a column, because only a table arrives by itself."""
    path = tmp_path / "old.db"
    old = FleetStore(path)
    box = old.create_box("eng-a")
    old._conn.execute("DROP TABLE box_models")
    old.close()

    reopened = FleetStore(path)
    reopened.set_box_model(box.id, "z-ai/glm-5.2")
    assert reopened.model_for_box(box.id) == "z-ai/glm-5.2"


def test_models_given_is_the_newest_model_set_per_agent(store, box):
    """FLOTTA-86: what each machine was last given, in one query for the list."""
    other = store.create_box("eng-c")
    store.add_event("box", box.id, "model_set", {"model": "z-ai/glm-5.2", "source": "fleet"})
    store.add_event("box", box.id, "reimaged", {"image": "reg/x:1"})
    store.add_event("box", box.id, "model_set", {"model": "openai/gpt-5", "source": "agent"})
    store.add_event("box", other.id, "running")
    assert store.models_given([box.id, other.id]) == {box.id: "openai/gpt-5"}
    assert store.models_given([]) == {}


# -- whom a connected account's agents commit as (FLOTTA-105) ---------------------


def _connected(store, box, **person):
    return store.connect_github(
        "77",
        org=box.org,
        client=box.client,
        account="acme-gh",
        account_type="Organization",
        connected_by="person-olivia",
        **person,
    )


def test_a_connection_keeps_who_made_it_and_names_the_commit_author(store, box):
    held = _connected(
        store, box, connected_login="olivia", connected_user_id="4242", connected_name="Olivia O"
    )
    assert held.author == ("Olivia O", "4242+olivia@users.noreply.github.com")
    [again] = store.github_installations_for(box.org, box.client)
    assert again == held


def test_a_person_with_no_display_name_is_their_login_on_a_commit(store, box):
    held = _connected(store, box, connected_login="olivia", connected_user_id="4242")
    assert held.author == ("olivia", "4242+olivia@users.noreply.github.com")


def test_a_connection_from_before_the_person_was_kept_names_nobody(store, box):
    """Rows from before migration 9: their agents commit as themselves, as before."""
    held = _connected(store, box)
    assert held.connected_login is None
    assert held.author is None


def test_connecting_again_moves_the_commits_onto_whoever_proved_it_last(store, box):
    _connected(store, box, connected_login="olivia", connected_user_id="4242")
    held = _connected(
        store, box, connected_login="oscar", connected_user_id="5151", connected_name="Oscar"
    )
    assert held.author == ("Oscar", "5151+oscar@users.noreply.github.com")
    [again] = store.github_installations_for(box.org, box.client)
    assert again.connected_login == "oscar"


def test_connecting_again_with_nobody_named_keeps_the_person_already_kept(store, box):
    """An idempotent re-claim that names nobody must not erase whom it has."""
    _connected(store, box, connected_login="olivia", connected_user_id="4242")
    assert _connected(store, box).connected_login == "olivia"


# -- the fetched euro rate (FLOTTA-111) ------------------------------------------


def _rate(value="0.89", day="2026-11-02"):
    return EurRate(Decimal(value), day, "ecb")


def test_no_rate_has_been_fetched_on_a_new_store(store):
    assert store.fetched_eur_rate() is None


def test_the_latest_rate_fetched_is_the_one_in_force(store):
    assert store.record_eur_rate(_rate("0.89", "2026-11-02"), now=datetime(2026, 11, 2, tzinfo=UTC))
    assert store.record_eur_rate(_rate("0.91", "2026-11-03"), now=datetime(2026, 11, 3, tzinfo=UTC))
    assert store.fetched_eur_rate() == _rate("0.91", "2026-11-03")


def test_a_rate_keeps_every_digit(store):
    store.record_eur_rate(_rate("0.891583"))
    assert str(store.fetched_eur_rate().eur_per_usd) == "0.891583"


def test_an_unchanged_rate_writes_nothing(store):
    first = datetime(2026, 11, 2, tzinfo=UTC)
    assert store.record_eur_rate(_rate(), now=first)
    assert not store.record_eur_rate(_rate(), now=datetime(2026, 11, 3, tzinfo=UTC))
    rows = store._conn.execute("SELECT COUNT(*) AS n FROM eur_rates").fetchone()
    assert rows["n"] == 1


def test_the_same_rate_on_a_new_day_is_recorded(store):
    assert store.record_eur_rate(_rate("0.89", "2026-11-02"), now=datetime(2026, 11, 2, tzinfo=UTC))
    assert store.record_eur_rate(_rate("0.89", "2026-11-03"), now=datetime(2026, 11, 3, tzinfo=UTC))
    assert store.fetched_eur_rate().as_of == "2026-11-03"


# -- API keys (FLOTTA-150) ---------------------------------------------------


def test_an_api_key_is_found_by_itself_and_kept_only_as_a_hash(store):
    box = store.create_box("support")
    made, secret = store.create_api_key(box.id, name="crm", created_by="user:u-1")

    found = store.api_key(secret)

    assert found is not None and found.id == made.id and found.box_id == box.id
    assert (found.org, found.client, found.name) == ("default", "default", "crm")
    assert secret.startswith(made.prefix) and len(made.prefix) < len(secret)
    row = store._conn.execute("SELECT * FROM api_keys WHERE id = ?", (made.id,)).fetchone()
    assert secret not in [str(row[k]) for k in row.keys()]  # noqa: SIM118
    assert store.api_key(secret + "x") is None and store.api_key("") is None


def test_a_revoked_api_key_is_found_no_more_and_stays_listed(store):
    box = store.create_box("support")
    made, secret = store.create_api_key(box.id, name="crm")

    revoked = store.revoke_api_key(made.id)

    assert revoked.revoked_at is not None
    assert store.api_key(secret) is None
    assert store.revoke_api_key(made.id).revoked_at == revoked.revoked_at
    assert [k.id for k in store.list_api_keys(box.id)] == [made.id]
    with pytest.raises(UnknownEntityError):
        store.revoke_api_key("key-000000000000")


def test_an_api_key_dies_with_its_agent(store):
    box = store.create_box("support")
    _, secret = store.create_api_key(box.id, name="crm")

    store.update_box_status(box.id, "torn_down")

    assert store.api_key(secret) is None
    with pytest.raises(UnknownEntityError):
        store.create_api_key(box.id, name="late")


def test_an_api_key_notes_its_use_to_the_minute(store):
    box = store.create_box("support")
    made, secret = store.create_api_key(box.id, name="crm")
    first = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)

    assert store.api_key(secret, now=first).last_used_at == first.isoformat()
    assert store.api_key(secret, now=first + timedelta(seconds=30)).last_used_at == (
        first.isoformat()
    )
    later = first + timedelta(minutes=2)
    assert store.api_key(secret, now=later).last_used_at == later.isoformat()


# -- follow-ups after an answer (FLOTTA-282) -----------------------------------


def test_an_agent_proposes_next_steps_until_they_are_turned_off(store, box):
    other = store.create_box("eng-c")

    assert store.suggests_next_steps(box.id)
    store.set_suggests_next_steps(box.id, False)
    store.set_suggests_next_steps(box.id, False)

    assert not store.suggests_next_steps(box.id)
    assert store.suggests_next_steps(other.id)
    assert store.next_steps_off([box.id, other.id]) == {box.id}
    assert store.next_steps_off([]) == set()

    store.set_suggests_next_steps(box.id, True)

    assert store.suggests_next_steps(box.id)
    assert store.next_steps_off([box.id, other.id]) == set()
    with pytest.raises(UnknownEntityError):
        store.set_suggests_next_steps("b-000000000000", False)


def _said(store, box, prompt, by, session, *, answer="Yes.", at):
    run = store.open_chat_run(
        box.id,
        prompt,
        input={"session_id": session, "stored_session_id": session, "by": by, "client": True},
        started_at=at,
    )
    if answer is not None:
        store.finish_chat_run(run.id, box.id, "done", output=answer, now=at + timedelta(seconds=5))
    return run


def test_a_persons_latest_turns_are_theirs_and_one_conversations(store, box):
    start = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
    minute = timedelta(minutes=1)
    first = _said(store, box, "Opening hours?", "ana", "c-1", at=start)
    _said(store, box, "Deliver to Lund?", "ana", "c-2", at=start + minute)
    _said(store, box, "And Saturdays?", "ben", "c-1", at=start + 2 * minute)
    second = _said(store, box, "On holidays too?", "ana", "c-1", at=start + 3 * minute)
    latest = _said(store, box, "Thanks. Parking?", "ana", "c-1", answer=None, at=start + 4 * minute)

    turns = store.chat_turns_by(box.id, "ana")

    assert [t.id for t in turns] == [latest.id, second.id, first.id]
    assert turns[0].status == "running", "a turn still going is told, not skipped"
    assert [t.id for t in store.chat_turns_by(box.id, "ana", limit=2)] == [latest.id, second.id]
    assert [t.prompt for t in store.chat_turns_by(box.id, "ben")] == ["And Saturdays?"]
    assert store.chat_turns_by(box.id, "nobody") == []


def test_a_persons_turns_are_read_out_of_the_agents_newest_only(store, box):
    start = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
    _said(store, box, "Mine, long ago", "ana", "c-1", at=start)
    for n in range(3):
        _said(store, box, f"Theirs {n}", "ben", "c-9", at=start + timedelta(minutes=n + 1))

    assert store.chat_turns_by(box.id, "ana", scan=3) == []
    assert len(store.chat_turns_by(box.id, "ana", scan=4)) == 1


# -- what people ask (FLOTTA-283) ------------------------------------------------


def _ask(store, box, said, *, by="ana", client=True, at):
    run = store.open_chat_run(
        box.id, said, input={"session_id": "c", "by": by, "client": client}, started_at=at
    )
    store.finish_chat_run(run.id, box.id, "done", output="ok")
    return run.id


def test_asks_are_read_once_and_only_a_clients_persons_turns(store, box):
    start = datetime(2026, 3, 1, 12, tzinfo=UTC)
    first = _ask(store, box, "Move a visit", at=start)
    _ask(store, box, "Checking it works", by="olivia", client=False, at=start + timedelta(hours=1))
    second = _ask(store, box, "Move a visit too", by="ben", at=start + timedelta(hours=2))
    late = _ask(store, box, "Just now", at=start + timedelta(hours=5))
    window = {"since": start - timedelta(days=1), "before": start + timedelta(hours=3)}

    assert store.collect_asks(box.org, **window) == 2
    assert store.collect_asks(box.org, **window) == 0

    waiting = store.asks_to_group(box.org, since=window["since"], limit=10, max_tries=3)
    assert [(a.run_id, a.prompt, a.tries) for a in waiting] == [
        (second, "Move a visit too", 0),
        (first, "Move a visit", 0),
    ]
    # The next read goes on from where this one stopped.
    assert store.collect_asks(box.org, since=window["since"], before=start + timedelta(days=1)) == 1
    assert late in {
        a.run_id for a in store.asks_to_group(box.org, since=window["since"], limit=10, max_tries=3)
    }


def test_asks_are_filed_under_topics_counted_and_tried(store, box):
    start = datetime(2026, 3, 1, 12, tzinfo=UTC)
    runs = [
        _ask(store, box, f"Move a visit {n}", by=by, at=start + timedelta(minutes=n))
        for n, by in enumerate(["ana", "ben", "ana"])
    ]
    hello = _ask(store, box, "Hello", at=start + timedelta(minutes=9))
    since = start - timedelta(days=1)
    store.collect_asks(box.org, since=since, before=start + timedelta(days=1))

    store.file_asks(
        box.org, [(None, "Move a visit", "Move a visit 0", runs[:2])], shown=[*runs, hello]
    )
    # The same name again is the same topic, and an id from nowhere is ignored.
    store.file_asks(box.org, [("tp-made-up", "move a VISIT", "x", runs[2:])], shown=runs[2:])

    (topic,) = store.org_topics(box.org)
    assert (topic.name, topic.example) == ("Move a visit", "Move a visit 0")
    assert store.topics_most_asked(box.org, since=since, limit=5) == [topic]
    counts = store.topic_counts(box.org, since=since, before=since - timedelta(days=1))
    assert sorted((c.topic_id or "", c.asked, c.asked_before) for c in counts) == [
        ("", 1, 0),
        (topic.id, 3, 0),
    ]
    assert store.topic_people(box.org, since=since) == (2, {topic.id: 2})
    (left,) = store.asks_to_group(box.org, since=since, limit=10, max_tries=3)
    assert (left.run_id, left.tries) == (hello, 1)
    assert store.asks_to_group(box.org, since=since, limit=10, max_tries=1) == []
    said = store.asks_of_topic(box.org, topic.id, since=since)
    assert [a["said"] for a in said] == ["Move a visit 2", "Move a visit 1", "Move a visit 0"]
    assert store.asks_of_topic(box.org, topic.id, since=since, client="nobody") == []


def test_what_people_ask_is_on_until_an_org_turns_it_off_which_deletes_it(store, box):
    start = datetime(2026, 3, 1, 12, tzinfo=UTC)
    run = _ask(store, box, "Move a visit", at=start)
    since = start - timedelta(days=1)
    store.collect_asks(box.org, since=since, before=start + timedelta(days=1))
    store.file_asks(box.org, [(None, "Move a visit", "Move a visit", [run])], shown=[run])
    store.note_topic_run(box.org, outcome="done", now=start)

    assert store.topics_on(box.org)
    assert store.topic_run(box.org).outcome == "done"
    assert store.topic_runs() == {box.org: start}
    store.set_topics_on(box.org, False)
    store.set_topics_on(box.org, False)

    assert not store.topics_on(box.org)
    assert store.topics_off() == {box.org}
    assert store.org_topics(box.org) == []
    assert store.topic_run(box.org) is None
    # Off, nothing is read or kept, whoever asks.
    assert store.collect_asks(box.org, since=since, before=start + timedelta(days=1)) == 0
    store.note_topic_run(box.org, outcome="done", now=start)
    assert store.topic_run(box.org) is None

    store.set_topics_on(box.org, True)

    assert store.collect_asks(box.org, since=since, before=start + timedelta(days=1)) == 1
    with pytest.raises(UnknownEntityError):
        store.set_topics_on("no-such-org", False)


def test_a_call_on_the_fleets_key_is_summed_by_what_it_was_for(store, box):
    start = datetime(2026, 3, 1, 12, tzinfo=UTC)
    for purpose, key in (("architect", "a"), ("topics", "b"), ("topics", "c")):
        store.record_architect_usage(
            org=box.org,
            user_id="",
            model="m",
            upstream="openrouter",
            tokens_in=1,
            tokens_out=1,
            idempotency_key=key,
            eur_per_usd=Decimal("1"),
            reported_cost_nano=1_000,
            now=start,
            purpose=purpose,
        )

    assert store.architect_spend(box.org, since=start).eur_nano == 1_000
    assert store.architect_spend(box.org, since=start, purpose="topics").eur_nano == 2_000
    assert store.architect_spend_by_org(since=start)[box.org][1] == 1


# -- an agent's tools (FLOTTA-284) -----------------------------------------------


def test_an_agents_tools_are_kept_in_the_order_made_and_are_its_own(store, box):
    other = store.create_box("eng-c")
    spec = {
        "name": "Move a visit",
        "description": "",
        "icon": "calendar",
        "prompt": "Move {Patient}.",
        "fields": [{"label": "Patient", "kind": "text", "required": True}],
        "topic_id": "tp-1",
    }

    first = store.add_tool(box.id, spec, limit=2)
    second = store.add_tool(box.id, {**spec, "name": "Recall list", "topic_id": None}, limit=2)
    theirs = store.add_tool(other.id, {**spec, "name": "Theirs"}, limit=2)

    assert [t.name for t in store.tools_of([box.id])] == ["Move a visit", "Recall list"]
    assert [t.name for t in store.tools_of([other.id, box.id])].count("Theirs") == 1
    assert store.tools_of([]) == []
    assert first.fields == spec["fields"] and first.topic_id == "tp-1"
    with pytest.raises(ToolLimitError):
        store.add_tool(box.id, spec, limit=2)
    # Another agent's tool is no tool of this one's, whatever its id.
    assert store.get_tool(box.id, theirs.id) is None
    assert store.update_tool(box.id, theirs.id, spec) is None
    assert not store.remove_tool(box.id, theirs.id)

    changed = store.update_tool(box.id, first.id, {**spec, "name": "Move it", "topic_id": None})

    assert (changed.name, changed.topic_id) == ("Move it", "tp-1")
    assert store.remove_tool(box.id, second.id)
    assert [t.name for t in store.tools_of([box.id])] == ["Move it"]
    with pytest.raises(UnknownEntityError):
        store.add_tool("b-000000000000", spec, limit=2)


# -- artifacts: what an agent published (FLOTTA-316) ---------------------------------


def _artifact(store, box, *, name="index.html", data=b"\x00\xffpage", most=1_000, session="s-1"):
    made = store.begin_artifact(
        box.id,
        title="A page",
        name=name,
        kind="html",
        entry=name,
        sha256=uuid.uuid4().hex,
        files=[(name, len(data), "text/html")],
        storage="database",
        run_id=None,
        session_id=session,
        client_sees=True,
        expires_at=datetime.now(UTC) + timedelta(days=1),
        max_org_bytes=most,
    )
    store.put_artifact_blob(made.id, box.org, name, data)
    return made


def test_an_artifact_is_kept_answered_once_and_cleared(store, box):
    made = _artifact(store, box)
    assert made.status == "uploading"
    assert store.list_artifacts(org=box.org) == []
    assert store.publish_artifact(made.id, approval=True).status == "waiting"
    # Bytes come back as they went in, whatever the engine calls the column.
    assert store.get_artifact_blob(made.id, "index.html") == b"\x00\xffpage"
    assert [a.id for a in store.list_artifacts(org=box.org, waiting_only=True)] == [made.id]

    now = datetime.now(UTC)
    assert store.claim_artifact_notice(made.id, now=now)
    assert not store.claim_artifact_notice(made.id, now=now)

    answered = store.decide_artifact(made.id, approve=False, by="ana", note="bigger")
    assert (answered.status, answered.note) == ("changes_requested", "bigger")
    with pytest.raises(ValueError):
        store.decide_artifact(made.id, approve=True, by="ana")

    later = now + timedelta(days=2)
    assert [a.id for a in store.artifacts_to_clear(now=later, unfinished_before=now)] == [made.id]
    store.artifact_bytes_gone(made.id, now=later)
    assert store.get_artifact_blob(made.id, "index.html") is None
    assert store.get_artifact(made.id).status == "changes_requested"


def test_one_artifact_of_a_name_waits_and_an_org_has_an_allowance(store, box):
    first = _artifact(store, box)
    store.publish_artifact(first.id, approval=True)
    second = _artifact(store, box)
    store.publish_artifact(second.id, approval=True)
    assert store.get_artifact(first.id).status == "superseded"
    with pytest.raises(ValueError):
        _artifact(store, box, name="big.html", data=b"x" * 2_000)
