"""FLOTTA-319: upgrades as requests, applied only while an agent sleeps, checked, rolled back.

The case that started it, on 16 Dec 2026: two clicks on Upgrade and one on
Repair within thirty seconds on eng-r, Fly refused one update, and the panel
said "Failed" about an agent that had been upgraded. These tests pin the
pieces that stop each part of that: one open request per agent, one machine
change at a time, the outcome read from the machine, and nothing done to an
agent that is awake.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time

import pytest

from flotta import provision, upgrades
from flotta.auth import DEFAULT_ORG
from flotta.backend import BackendError, ExecResult, NotSupported
from flotta.box import image as box_image
from flotta.box import selfcheck
from flotta.store import FleetStore, UpgradeBusyError

OLD = "registry.fly.io/imgs:fabc123456789-hv0.22.5-20261201000000"
NEW = "registry.fly.io/imgs:fdef987654321-hv0.22.5-20261216000000"


class Box:
    """A substrate for one agent: asleep unless told, and honest about its image."""

    scheme = "fake"

    def __init__(self, *, image=OLD, state="stopped", check_ok=True):
        self.image = image
        self.machine_state = state
        self.check_ok = check_ok
        self.calls: list[str] = []
        self.reimage_error: str | None = None
        self.land_anyway = False
        self.snapshots = 0
        self.serves = True

    def state(self, endpoint):
        return self.machine_state

    def image_of(self, endpoint):
        return self.image

    def snapshot_volume(self, endpoint):
        self.snapshots += 1
        return f"vs_{self.snapshots}"

    def reimage(self, endpoint, image):
        self.calls.append(f"reimage {image}")
        if self.reimage_error:
            if self.land_anyway:
                self.image = image
            raise BackendError(self.reimage_error)
        self.image = image

    def start(self, endpoint):
        self.calls.append("start")
        self.machine_state = "started"

    def stop(self, endpoint):
        self.calls.append("stop")
        self.machine_state = "stopped"

    def suspend(self, endpoint):
        raise NotSupported("not here")

    def exec(self, endpoint, command, *, timeout_s=300):
        self.machine_state = "started"
        if selfcheck.MARK in command:
            self.calls.append("selfcheck")
            ok = self.check_ok and self.image == NEW
            report = {
                "ok": ok,
                "checks": [
                    {"name": "serves", "ok": True, "detail": "listening on 9119"},
                    {
                        "name": "conversations",
                        "ok": ok,
                        "detail": "3 conversations" if ok else "state.db: malformed",
                    },
                ],
            }
            return ExecResult(0 if ok else 1, json.dumps(report), "")
        self.calls.append("wait_for_hermes")
        return ExecResult(0 if self.serves else 1, "", "" if self.serves else "not listening")


@pytest.fixture
def store(tmp_path):
    with FleetStore(tmp_path / "fleet.db") as s:
        yield s


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(provision, "SETTLE_AFTER_ERROR_S", 0.0)
    monkeypatch.setattr(provision, "MACHINE_LEASE_POLL_S", 0.01)
    monkeypatch.setattr(provision, "HERMES_BOOT_S", 0.0)
    upgrades._running.clear()


def agent(store, name="eng-a", *, org=DEFAULT_ORG, status="stopped"):
    if org != DEFAULT_ORG and store.get_org(org) is None:
        store.create_org(org, org.title())
        with contextlib.suppress(Exception):  # some orgs come with one
            store.create_client(org, "default", "Default")
    box = store.create_box(name, org=org)
    store.update_box_status(box.id, "running", endpoint=f"fake://{name}")
    if status != "running":
        store.update_box_status(box.id, status)
    return store.get_box(box.id)


def run_now(store, sub):
    """`advance`, applying what it starts there and then instead of on a thread."""

    def start(upgrade_id):
        try:
            upgrades.apply(upgrade_id, store=store, backend=sub)
        finally:
            upgrades._running.discard(upgrade_id)

    return upgrades.advance(store, backend=sub, start=start)


def events(store, box_id):
    return [e.type for e in store.get_events("box", box_id)]


# --- one open request per agent -------------------------------------------------


def test_asking_twice_is_one_request(store):
    """The second click on 16 Dec started a second upgrade. Now it is the same one."""
    box = agent(store)
    first, made = upgrades.request(store, box.id, image=NEW)
    again, made_again = upgrades.request(store, box.id, image=NEW)
    assert made and not made_again
    assert again.id == first.id
    assert events(store, box.id).count("upgrade_requested") == 1


def test_a_newer_image_replaces_one_still_waiting(store):
    box = agent(store, status="running")
    first, _ = upgrades.request(store, box.id, image=OLD)
    second, made = upgrades.request(store, box.id, image=NEW)
    assert made and second.id != first.id
    assert store.get_upgrade(first.id).state == "superseded"
    assert store.open_upgrade(box.id).id == second.id


def test_another_image_is_refused_while_one_is_being_applied(store):
    box = agent(store)
    first, _ = upgrades.request(store, box.id, image=OLD)
    assert store.claim_upgrade(first.id, from_states=("queued",), to_state="applying")
    with pytest.raises(UpgradeBusyError) as caught:
        upgrades.request(store, box.id, image=NEW)
    assert caught.value.upgrade.id == first.id


def test_an_agent_that_runs_its_own_image_is_refused(store):
    store.set_org_custom_images(DEFAULT_ORG, True)
    box = store.create_box("own", runtime="custom", image="ghcr.io/agency/agent:1")
    with pytest.raises(upgrades.UpgradeRefused, match="its own image"):
        upgrades.request(store, box.id, image=NEW)


# --- only while it sleeps ------------------------------------------------------------


def test_an_awake_agent_waits_and_is_not_touched(store):
    box = agent(store, status="running")
    sub = Box(state="started")
    upgrade, _ = upgrades.request(store, box.id, image=NEW)

    outcomes = run_now(store, sub)

    assert outcomes == [{"upgrade_id": upgrade.id, "box": "eng-a", "waiting": "awake"}]
    assert sub.calls == [], "nothing may happen to an agent someone may be using"
    waiting = store.get_upgrade(upgrade.id)
    assert waiting.state == "queued" and waiting.waiting == "awake"
    assert waiting.waiting_since is not None


def test_it_is_applied_once_the_agent_sleeps(store):
    box = agent(store, status="running")
    sub = Box(state="started")
    upgrade, _ = upgrades.request(store, box.id, image=NEW)
    run_now(store, sub)
    since = store.get_upgrade(upgrade.id).waiting_since

    run_now(store, sub)
    assert store.get_upgrade(upgrade.id).waiting_since == since, "since it first had to wait"

    store.update_box_status(box.id, "stopped")
    sub.machine_state = "stopped"
    run_now(store, sub)

    done = store.get_upgrade(upgrade.id)
    assert done.state == "done", done
    assert done.previous_image == OLD
    assert done.snapshot_id == "vs_1"
    assert sub.image == NEW
    assert sub.machine_state == "stopped", "asleep again, as it was found"
    assert sub.calls == [f"reimage {NEW}", "wait_for_hermes", "selfcheck", "stop"]
    assert "reimaged" in events(store, box.id)
    assert store.get_box(box.id).status == "stopped"
    assert store.current_lease(box.id) is None, "the lease ends with the upgrade"


def test_an_agent_already_on_the_image_is_done_without_a_restart(store):
    box = agent(store)
    sub = Box(image=NEW)
    upgrade, _ = upgrades.request(store, box.id, image=NEW)
    run_now(store, sub)
    assert store.get_upgrade(upgrade.id).state == "done"
    assert sub.calls == []


# --- checked, and moved back if the check fails ---------------------------------------


def test_a_failed_check_moves_the_agent_back(store):
    box = agent(store)
    sub = Box(check_ok=False)
    upgrade, _ = upgrades.request(store, box.id, image=NEW)

    run_now(store, sub)

    back = store.get_upgrade(upgrade.id)
    assert back.state == "rolled_back"
    assert "state.db: malformed" in back.error
    assert sub.image == OLD, "back on what it ran before"
    assert sub.machine_state == "stopped"
    assert f"reimage {OLD}" in sub.calls
    assert "upgrade_rolled_back" in events(store, box.id)


def test_when_even_the_old_image_does_not_serve_it_says_which_snapshot(store):
    box = agent(store)
    sub = Box(check_ok=False)
    upgrade, _ = upgrades.request(store, box.id, image=NEW)
    real = sub.reimage

    def reimage(endpoint, image):
        real(endpoint, image)
        sub.serves = image == NEW

    sub.reimage = reimage
    run_now(store, sub)

    failed = store.get_upgrade(upgrade.id)
    assert failed.state == "failed"
    assert "snapshot vs_1" in failed.error
    assert "upgrade_failed" in events(store, box.id)


# --- the outcome is the machine's (FLOTTA-177) -----------------------------------------


def test_an_error_from_fly_with_the_update_landed_is_done(store):
    """Fly answered 408 and finished the update on its own. That is an upgrade."""
    box = agent(store)
    sub = Box()
    sub.reimage_error = "failed to update VM: request returned non-2xx status: 408"
    sub.land_anyway = True
    upgrade, _ = upgrades.request(store, box.id, image=NEW)

    run_now(store, sub)

    done = store.get_upgrade(upgrade.id)
    assert done.state == "done"
    assert "408" in done.detail
    assert "upgrade_failed" not in events(store, box.id)


def test_an_update_that_did_not_land_is_tried_again_then_fails(store):
    box = agent(store)
    sub = Box()
    sub.reimage_error = "aborted: machine is replacing: concurrent update in progress"
    upgrade, _ = upgrades.request(store, box.id, image=NEW)

    run_now(store, sub)
    retried = store.get_upgrade(upgrade.id)
    assert retried.state == "queued" and retried.waiting == "retry"
    assert retried.attempts == 1
    assert sub.image == OLD

    run_now(store, sub)
    run_now(store, sub)
    assert store.get_upgrade(upgrade.id).state == "failed"


def test_upgrade_box_reads_the_machine_after_an_error(store):
    """The direct path, `flotta upgrade` on a local store, has the same fix."""
    box = agent(store)
    sub = Box()
    sub.reimage_error = "408"
    sub.land_anyway = True
    result = provision.upgrade_box(box.id, store=store, image=NEW, backend=sub)
    assert result["image"] == NEW
    assert events(store, box.id)[-1] == "reimaged"


# --- one change to a machine at a time ---------------------------------------------------


def test_a_second_change_meets_the_first(store, tmp_path):
    """Another thread, with its own connection, as a request on the control plane would be."""
    box = agent(store)
    errors: list[Exception] = []

    def second():
        with FleetStore(tmp_path / "fleet.db") as other:
            try:
                with provision.machine_change(other, box.id, "upgrade"):
                    pass
            except provision.MachineBusy as exc:
                errors.append(exc)

    with provision.machine_change(store, box.id, "repairing its connection"):
        worker = threading.Thread(target=second)
        worker.start()
        worker.join()
    assert errors and "repairing its connection" in str(errors[0])


def test_the_lease_is_re_entrant_in_one_thread(store):
    box = agent(store)
    with (
        provision.machine_change(store, box.id, "repairing its connection"),
        provision.machine_change(store, box.id, "a new identity"),
    ):
        assert store.current_lease(box.id).what == "repairing its connection"
    assert store.current_lease(box.id) is None


def test_an_upgrade_waits_for_a_change_under_way(store):
    box = agent(store)
    sub = Box()
    upgrade, _ = upgrades.request(store, box.id, image=NEW)
    store.acquire_lease(box.id, holder="someone", what="a size change", ttl_s=60)

    run_now(store, sub)

    assert store.get_upgrade(upgrade.id).waiting == "busy"
    assert sub.calls == []


def test_putting_an_agent_to_sleep_waits_its_turn_too(store):
    box = agent(store, status="running")
    store.acquire_lease(box.id, holder="upgrade:x", what="upgrade", ttl_s=60)
    with pytest.raises(provision.MachineBusy):
        provision.stop_box(box.id, store=store, backend=Box(state="started"))


def test_a_wake_waits_for_the_change_then_goes_ahead(store, monkeypatch):
    """The door holds a visitor rather than failing them while an upgrade finishes."""
    box = agent(store)
    store.acquire_lease(box.id, holder="upgrade:x", what="upgrade", ttl_s=0.3)
    sub = Box()
    started = time.monotonic()
    result = provision.wake_box(box.id, store=store, backend=sub)
    assert result["status"] == "running"
    assert time.monotonic() - started >= 0.2


def test_a_wake_that_waits_too_long_is_told_why(store, monkeypatch):
    monkeypatch.setattr(provision, "WAKE_LEASE_WAIT_S", 0.05)
    box = agent(store)
    store.acquire_lease(box.id, holder="upgrade:x", what="upgrade", ttl_s=60)
    # The decorator read the constant when it was applied; ask as it does.
    wait = provision.WAKE_LEASE_WAIT_S
    with (
        pytest.raises(provision.MachineBusy, match="upgrade"),
        provision.machine_change(store, box.id, "waking it", wait_s=wait),
    ):
        pass


def test_an_upgrade_left_halfway_by_a_restart_is_tried_again(store):
    box = agent(store)
    upgrade, _ = upgrades.request(store, box.id, image=NEW)
    assert store.claim_upgrade(upgrade.id, from_states=("queued",), to_state="applying")

    upgrades._recover(store)

    again = store.get_upgrade(upgrade.id)
    assert again.state == "queued" and again.attempts == 1
    assert "restarted" in again.detail


# --- every agent, the operator's own first ----------------------------------------------------


def test_client_agents_wait_for_the_canary(store):
    own = agent(store, "mine")
    theirs = agent(store, "theirs", org="acme")
    sub = Box()

    rollout, _ = upgrades.start_rollout(store, image=NEW, backend=sub)
    by_box = {u.box_id: u for u in store.list_upgrades(rollout_id=rollout.id)}
    assert by_box[own.id].canary
    assert by_box[theirs.id].waiting == "canary"

    applied: list[str] = []

    def start(upgrade_id):
        applied.append(store.get_upgrade(upgrade_id).box_id)
        upgrades.apply(upgrade_id, store=store, backend=Box())
        upgrades._running.discard(upgrade_id)

    upgrades.advance(store, start=start)
    assert applied == [own.id], "only the operator's own agent goes first"

    upgrades.advance(store, start=start)
    assert applied == [own.id, theirs.id]
    upgrades.advance(store, start=start)
    assert store.get_rollout(rollout.id).state == "done"


@pytest.mark.parametrize("sweeps", [1, 2])
def test_a_sweep_never_sees_half_a_rollout(store, tmp_path, monkeypatch, sweeps):
    """FLOTTA-333. A sweep that met the rollout before its agents took "none of
    yours" for "all of yours passed": the clients' agents then waited for good,
    and a second sweep ended the rollout and moved the fleet's Hermes."""
    from flotta.releases import fleet_hermes_ref

    own = agent(store, "mine")
    theirs = agent(store, "theirs", org="acme")
    before = fleet_hermes_ref(store)
    real, swept = store._conn.transaction, []

    @contextlib.contextmanager
    def transaction(**kwargs):
        with real(**kwargs):
            yield
        swept.append("commit")
        with FleetStore(tmp_path / "fleet.db") as other:
            for _ in range(sweeps):
                upgrades.advance(other, start=lambda _id: None)

    monkeypatch.setattr(store._conn, "transaction", transaction)
    rollout, _ = upgrades.start_rollout(store, image=NEW, hermes_ref="v9.9.9", backend=Box())
    monkeypatch.undo()
    upgrades._running.clear()

    assert swept, "no sweep ran, so this showed nothing"
    assert store.get_rollout(rollout.id).state == "canary"
    assert fleet_hermes_ref(store) == before
    by_box = {u.box_id: u for u in store.list_upgrades(rollout_id=rollout.id)}
    assert by_box[own.id].canary and by_box[theirs.id].waiting == "canary"

    store.update_upgrade(by_box[own.id].id, state="done")
    upgrades.advance(store, start=lambda _id: None)
    upgrades._running.clear()
    assert store.get_upgrade(by_box[theirs.id].id).waiting is None, "yours passed: theirs may go"


def test_a_rollout_that_dies_while_queueing_leaves_nothing_behind(store, monkeypatch):
    agent(store, "mine")
    agent(store, "theirs", org="acme")
    real, queued = store._conn.execute, []

    def execute(sql, *args):
        if "INSERT INTO upgrades" in sql:
            queued.append(sql)
            if len(queued) == 2:
                raise sqlite3.OperationalError("the control plane went away")
        return real(sql, *args)

    monkeypatch.setattr(store._conn, "execute", execute)
    with pytest.raises(sqlite3.OperationalError):
        upgrades.start_rollout(store, image=NEW, backend=Box())
    monkeypatch.undo()

    assert store.active_rollout() is None, "a half-queued rollout would refuse every other"
    assert store.list_upgrades() == []


def test_with_your_own_already_on_it_the_clients_do_not_wait(store):
    mine = agent(store, "mine")
    theirs = agent(store, "theirs", org="acme")

    class Mixed(Box):
        def image_of(self, endpoint):
            return NEW if endpoint == mine.endpoint else OLD

    rollout, _ = upgrades.start_rollout(store, image=NEW, backend=Mixed())
    assert rollout.state == "rolling"
    (only,) = store.list_upgrades(rollout_id=rollout.id)
    assert only.box_id == theirs.id and only.waiting is None


def test_an_agent_being_upgraded_is_passed_by_and_the_rest_are_queued(store):
    busy = agent(store, "mine")
    also = agent(store, "also-mine")
    other, _ = upgrades.request(store, busy.id, image=OLD)
    store.claim_upgrade(other.id, from_states=("queued",), to_state="snapshotting")

    rollout, report = upgrades.start_rollout(store, image=NEW, backend=Box())
    by_box = {r["box_id"]: r for r in report}
    assert "is being applied" in by_box[busy.id]["skipped"]
    assert [u.box_id for u in store.list_upgrades(rollout_id=rollout.id)] == [also.id]
    assert upgrades.EVENT_REQUESTED in [e.type for e in store.get_events("box", also.id)]


def test_a_canary_that_does_not_pass_stops_the_rollout(store):
    agent(store, "mine")
    theirs = agent(store, "theirs", org="acme")
    rollout, _ = upgrades.start_rollout(store, image=NEW, backend=Box())

    def start(upgrade_id):
        upgrades.apply(upgrade_id, store=store, backend=Box(check_ok=False))
        upgrades._running.discard(upgrade_id)

    upgrades.advance(store, start=start)
    upgrades.advance(store, start=start)

    stopped = store.get_rollout(rollout.id)
    assert stopped.state == "failed"
    assert "mine did not pass" in stopped.error
    client = store.list_upgrades(box_id=theirs.id)[0]
    assert client.state == "canceled", "a client's agent never met the image"


def test_no_agent_of_your_own_means_no_rollout(store):
    agent(store, "theirs", org="acme")
    with pytest.raises(upgrades.UpgradeRefused, match="no agent of your own"):
        upgrades.start_rollout(store, image=NEW, backend=Box())


def test_agents_already_on_the_image_are_left_out(store):
    agent(store, "mine")
    rollout, report = upgrades.start_rollout(store, image=NEW, backend=Box(image=NEW))
    mine = store.list_boxes()[0].id
    assert report == [{"box_id": mine, "box": "mine", "skipped": "already_current"}]
    upgrades.advance(store, start=lambda _id: None)
    assert store.get_rollout(rollout.id).state == "done"


# --- staging first ----------------------------------------------------------------------------


GATE = {upgrades.STAGED_IN_ENV: "joaoh82/flotta"}


def test_without_the_gate_any_image_goes():
    upgrades.check_staged("registry/x:deployment-01ABC", env={})


def test_an_image_that_does_not_say_where_it_came_from_is_refused():
    with pytest.raises(upgrades.ImageNotStaged, match="which commit"):
        upgrades.check_staged("registry/x:deployment-01ABC", env=GATE)


def test_another_hermes_than_the_pin_goes_when_its_commit_passed_staging():
    """FLOTTA-320: a newer Hermes is tried on staging by `flotta.releases`
    before it is built; nobody changes a pin in a pull request to update."""
    image = f"registry/x:{box_image.image_label('abc1234def56', 'v9.9.9')}"
    upgrades.check_staged(image, env=GATE, status_of=lambda repo, sha: "success")


def test_a_commit_staging_has_not_passed_is_refused():
    image = f"registry/x:{box_image.image_label('abc1234def56', box_image.HERMES_REF)}"
    with pytest.raises(upgrades.ImageNotStaged, match="pending"):
        upgrades.check_staged(image, env=GATE, status_of=lambda repo, sha: "pending")


def test_a_commit_staging_passed_is_accepted():
    image = f"registry/x:{box_image.image_label('abc1234def56', box_image.HERMES_REF)}@sha256:1"
    seen = []
    upgrades.check_staged(
        image, env=GATE, status_of=lambda repo, sha: seen.append((repo, sha)) or "success"
    )
    assert seen == [("joaoh82/flotta", "abc1234def56")]


def test_an_image_label_reads_back():
    label = box_image.image_label("6557398a7af3d2027c62", "v0.22.5")
    assert label.startswith("f6557398a7af3-hv0.22.5-")
    origin = box_image.image_origin(f"registry.fly.io/app:{label}@sha256:abc")
    assert origin == box_image.ImageOrigin(commit="6557398a7af3", hermes_ref="v0.22.5")
    assert box_image.image_origin("registry.fly.io/app:deployment-01M9VGNQC1") is None


# --- the agent's own check ---------------------------------------------------------------------


def test_the_check_reads_the_newest_conversation(tmp_path):
    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)")
    db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT)")
    db.execute("INSERT INTO sessions VALUES ('s1', 'web'), ('s2', 'web')")
    db.executemany("INSERT INTO messages (session_id, role) VALUES (?, ?)", [("s2", "user")] * 3)
    db.commit()
    db.close()

    check, newest = selfcheck.check_conversations(tmp_path)
    assert check["ok"] and newest == "s2"
    assert "the newest has 3 messages" in check["detail"]


def test_the_check_fails_on_a_database_it_cannot_read(tmp_path):
    (tmp_path / "state.db").write_bytes(b"not a database at all, not even close" * 10)
    check, _ = selfcheck.check_conversations(tmp_path)
    assert not check["ok"]


def test_an_agent_with_no_conversations_yet_passes(tmp_path):
    check, newest = selfcheck.check_conversations(tmp_path)
    assert check["ok"] and newest is None
    assert selfcheck.check_memory(tmp_path)["ok"]


def test_the_check_ships_with_its_command():
    command = upgrades.selfcheck_command()
    assert command.endswith(selfcheck.MARK)
    assert provision.BOX_PYTHON in command


def test_the_check_runs_whole_and_says_what_it_did_not_check(tmp_path, monkeypatch):
    monkeypatch.setattr(selfcheck, "_listening", lambda port: "[::1]")
    monkeypatch.delenv("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", raising=False)
    report = selfcheck.run(str(tmp_path), wait_s=0)
    assert report["ok"]
    assert [c["name"] for c in report["checks"]] == ["serves", "conversations", "memory", "gateway"]
    assert "host" not in report["checks"][0], "the address is the check's own, not reported"
    assert report["checks"][-1]["detail"].startswith("not checked")


def test_nothing_listening_fails_and_skips_the_gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(selfcheck, "_listening", lambda port: None)
    report = selfcheck.run(str(tmp_path), wait_s=0)
    assert not report["ok"]
    assert [c["name"] for c in report["checks"]] == ["serves", "conversations", "memory"]
