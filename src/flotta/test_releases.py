"""FLOTTA-320: one pipeline behind every update, tested on staging first by itself.

What started it, on 16 Dec 2026: an agent's Upgrade worked but the page needed
a refresh, and "Update to v1.0.5" answered "change the pin in a pull request".
These tests pin the path that replaced it: a newer Hermes is tried on staging
automatically, built for this fleet, then every agent, one agent, or the ones
kept up to date automatically are moved, each only while it sleeps.
"""

from __future__ import annotations

import re

import pytest

from flotta import releases
from flotta.box import image as box_image
from flotta.store import FleetStore

COMMIT = "abc1234def5678901234"
LATEST = "v1.0.5"
OLD_HERMES = "v0.22.5"


def _image(ref: str, commit: str = COMMIT) -> str:
    """A released image's name, as `image_label` writes it, at a fixed moment."""
    return f"registry.fly.io/imgs:f{commit[:12]}-h{ref}-20261216000000"


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    path = tmp_path / "fleet.db"
    monkeypatch.setattr(releases, "latest_hermes", lambda: (LATEST, None))
    monkeypatch.setattr(releases, "current_commit", lambda: COMMIT)
    monkeypatch.delenv("FLOTTA_FLY_APP", raising=False)
    monkeypatch.delenv(releases.STAGING_URL_ENV, raising=False)
    monkeypatch.delenv(releases.TEST_TOKEN_ENV, raising=False)
    monkeypatch.delenv("FLOTTA_IMAGES_STAGED_IN", raising=False)
    monkeypatch.delenv("FLOTTA_AUTO_UPDATE", raising=False)
    monkeypatch.setattr(releases, "_last_auto", 0.0)
    monkeypatch.setattr(releases, "_starting", {})
    with FleetStore(path) as store:
        own = store.create_box("eng-a")
        store.update_box_status(own.id, "stopped", endpoint="fly://app/m1")
        store.create_org("agency-z", "Agency Z")
        store.create_client("agency-z", "acme", "Acme")
        theirs = store.create_box("theirs", org="agency-z", client="acme")
        store.update_box_status(theirs.id, "stopped", endpoint="fly://app/m2")
    return path


def _factory(path):
    return lambda: FleetStore(path)


def _inline(work, name):
    work()


def _hooks(*, test=None, built=None, builds=None):
    def build(ref):
        if builds is not None:
            builds.append(ref)
        if isinstance(built, Exception):
            raise built
        return built or _image(ref)

    return releases.Hooks(test=test, build=build, spawn=_inline)


def _box(store, name):
    """The operator's agent by name; a client's by its address."""
    return store.get_box_by_name(name) or store.get_box_by_name(f"{name}--acme--agency-z")


# --- one agent, every agent -----------------------------------------------------


def test_updating_one_agent_builds_the_newest_hermes_and_queues_only_it(fleet):
    builds: list[str] = []
    with FleetStore(fleet) as store:
        own = _box(store, "eng-a")
        started = releases.ensure(
            store,
            after={"boxes": [own.id]},
            store_factory=_factory(fleet),
            hooks=_hooks(builds=builds),
        )
        assert started["hermes_ref"] == LATEST
        assert builds == [LATEST]
        build = store.latest_build()
        assert build.status == "done" and build.image == _image(LATEST)
        assert build.test_state == "skipped", "no staging configured: nothing to try it on"
        upgrade = store.open_upgrade(own.id)
        assert upgrade is not None and upgrade.image == _image(LATEST)
        assert store.open_upgrade(_box(store, "theirs").id) is None
        # One agent is not the fleet: every agent still starts on what it did.
        assert releases.fleet_hermes_ref(store) == box_image.HERMES_REF


def test_an_image_that_exists_is_used_at_once_with_no_build(fleet):
    with FleetStore(fleet) as store:
        done = store.start_build(LATEST, commit=COMMIT)
        store.finish_build(done.id, image=_image(LATEST))
        own = _box(store, "eng-a")

        started = releases.ensure(
            store,
            after={"boxes": [own.id]},
            store_factory=_factory(fleet),
            hooks=_hooks(built=AssertionError("must not build")),
        )

        assert started["state"] == "ready"
        assert store.open_upgrade(own.id).image == _image(LATEST)


def test_an_image_released_at_this_commit_and_hermes_is_found_among_releases(fleet, monkeypatch):
    monkeypatch.setenv("FLOTTA_FLY_APP", "imgs")
    wanted = _image(LATEST)
    listed = [_image(LATEST, "f" * 20), wanted, _image(OLD_HERMES)]
    with FleetStore(fleet) as store:
        assert releases.image_for(store, LATEST, COMMIT, releases=lambda app: listed) == wanted
        assert releases.image_for(store, "v9.9.9", COMMIT, releases=lambda app: listed) is None


def test_updating_every_agent_moves_the_fleets_hermes_and_starts_a_rollout(fleet):
    with FleetStore(fleet) as store:
        releases.ensure(store, after={"all": True}, store_factory=_factory(fleet), hooks=_hooks())
        rollout = store.active_rollout()
        assert rollout is not None and rollout.image == _image(LATEST)
        by_box = {u.box_id: u for u in store.list_upgrades(rollout_id=rollout.id)}
        own, theirs = _box(store, "eng-a"), _box(store, "theirs")
        assert by_box[own.id].canary, "your own agents go first"
        assert by_box[theirs.id].waiting == "canary", "a client's agent waits for yours"
        assert releases.fleet_hermes_ref(store) != LATEST, "not before any agent is through"


def test_a_second_click_for_the_same_hermes_joins_the_one_under_way(fleet):
    held: list = []
    with FleetStore(fleet) as store:
        own, theirs = _box(store, "eng-a"), _box(store, "theirs")
        hooks = releases.Hooks(spawn=lambda work, name: held.append(work))
        releases.ensure(
            store, after={"boxes": [own.id]}, store_factory=_factory(fleet), hooks=hooks
        )
        joined = releases.ensure(
            store, after={"boxes": [theirs.id]}, store_factory=_factory(fleet), hooks=hooks
        )

        assert len(held) == 1, "one pipeline, not two"
        assert joined["build"].after == {"boxes": [own.id, theirs.id]}


def test_another_hermes_while_one_is_under_way_is_refused_with_a_reason(fleet):
    with FleetStore(fleet) as store:
        store.start_build("v1.0.4", commit=COMMIT)
        with pytest.raises(releases.UpdateRefused, match="already running"):
            releases.ensure(
                store, after={"all": True}, store_factory=_factory(fleet), hooks=_hooks()
            )


def test_a_ref_that_is_not_a_release_tag_never_reaches_a_build(fleet):
    with FleetStore(fleet) as store, pytest.raises(releases.UpdateRefused, match="release tag"):
        releases.ensure(
            store,
            after={"all": True},
            store_factory=_factory(fleet),
            ref="main; rm -rf /",
            hooks=_hooks(),
        )


def test_a_failed_build_changes_no_agent_and_says_why(fleet):
    with FleetStore(fleet) as store:
        own = _box(store, "eng-a")
        releases.ensure(
            store,
            after={"boxes": [own.id]},
            store_factory=_factory(fleet),
            hooks=_hooks(built=RuntimeError("flyctl said no")),
        )
        build = store.latest_build()
        assert build.status == "failed" and "flyctl said no" in build.error
        assert store.open_upgrade(own.id) is None


# --- staging first, by itself ------------------------------------------------------


@pytest.fixture
def staged(monkeypatch):
    monkeypatch.setenv(releases.STAGING_URL_ENV, "https://staging.example")
    monkeypatch.setenv(releases.TEST_TOKEN_ENV, "shared-test-token")


def test_a_hermes_this_fleet_has_not_run_is_tried_on_staging_before_it_is_built(fleet, staged):
    order: list[str] = []
    with FleetStore(fleet) as store:

        def test(ref):
            order.append(f"test {ref}")
            return True, "probe moved and answered"

        hooks = _hooks(test=test)
        inner = hooks.build
        hooks.build = lambda ref: (order.append(f"build {ref}"), inner(ref))[1]

        releases.ensure(store, after={"all": True}, store_factory=_factory(fleet), hooks=hooks)

        assert order == [f"test {LATEST}", f"build {LATEST}"]
        build = store.latest_build()
        assert build.test_state == "passed" and build.tested == "probe moved and answered"
        assert store.hermes_passed_staging(LATEST)


def test_a_hermes_that_fails_on_staging_is_never_built_and_no_agent_moves(fleet, staged):
    with FleetStore(fleet) as store:
        releases.ensure(
            store,
            after={"all": True},
            store_factory=_factory(fleet),
            hooks=_hooks(
                test=lambda ref: (False, "probe rolled back: hermes did not serve"),
                built=AssertionError("must not build"),
            ),
        )
        build = store.latest_build()
        assert build.status == "failed" and build.test_state == "failed"
        assert "safety test" in build.error and "did not serve" in build.error
        assert store.active_rollout() is None
        assert releases.fleet_hermes_ref(store) == box_image.HERMES_REF


def test_the_hermes_every_agent_runs_is_not_tested_again(fleet, staged):
    with FleetStore(fleet) as store:
        releases.set_fleet_hermes_ref(store, LATEST)
        releases.ensure(
            store,
            after={"all": True},
            store_factory=_factory(fleet),
            hooks=_hooks(test=lambda ref: pytest.fail("tested twice")),
        )
        assert store.latest_build().test_state == "skipped"


def test_production_asks_staging_and_waits_for_its_verdict(monkeypatch, staged):
    monkeypatch.setattr(releases, "TEST_POLL_S", 0)
    posted: list = []

    class Answer:
        def __init__(self, code, body):
            self.status_code, self._body, self.text = code, body, str(body)

        def json(self):
            return self._body

    answers = iter(
        [
            Answer(200, {"test": {"id": "ht-1", "state": "upgrading"}}),
            Answer(503, {}),
            Answer(200, {"test": {"id": "ht-1", "state": "passed", "detail": "all good"}}),
        ]
    )

    def post(url, **kw):
        posted.append((url, kw["json"], kw["headers"]))
        return Answer(202, {"test": {"id": "ht-1"}})

    passed, detail = releases.staging_test(
        LATEST, post=post, get=lambda url, **kw: next(answers), sleep=lambda s: None
    )

    assert passed and detail == "all good"
    url, body, headers = posted[0]
    assert url == "https://staging.example/api/hermes/tests"
    assert body == {"hermes_ref": LATEST}
    assert headers == {"Authorization": "Bearer shared-test-token"}


def test_a_staging_that_will_not_test_gives_no_verdict(staged):
    """Unreachable or refusing is not the Hermes failing: it is tried again later."""

    class Refused:
        status_code, text = 401, "not allowed"

    with pytest.raises(releases.StagingUnavailable, match="401"):
        releases.staging_test(LATEST, post=lambda url, **kw: Refused(), sleep=lambda s: None)


def test_only_the_shared_token_is_accepted(monkeypatch):
    monkeypatch.setenv(releases.TEST_TOKEN_ENV, "shared-test-token")
    assert releases.test_token_matches("Bearer shared-test-token")
    assert not releases.test_token_matches("Bearer shared-test-tokens")
    assert not releases.test_token_matches("shared-test-token")
    assert not releases.test_token_matches(None)
    monkeypatch.delenv(releases.TEST_TOKEN_ENV)
    assert not releases.test_token_matches("Bearer ")


# --- staging's side -------------------------------------------------------------


def test_staging_moves_its_test_agents_while_asleep_and_asks_each_a_question(fleet, monkeypatch):
    env = {releases.TEST_AGENTS_ENV: "eng-a--default--default"}
    slept: list[str] = []

    def lull(store, box):
        slept.append(box.name)
        upgrade = store.open_upgrade(box.id)
        if upgrade is not None:
            store.update_upgrade(upgrade.id, state="done")

    def answer(seconds):
        with FleetStore(fleet) as inner:
            for run in inner.list_runs(org="default", statuses=["pending"]):
                inner.start_run(run.id)
                inner.finish_run(run.id, "done", output="release-ok")

    with FleetStore(fleet) as store:
        own = _box(store, "eng-a")
        assert [b.id for b in releases.test_agents(store, env)] == [own.id]
        test = store.start_hermes_test(LATEST)

    releases.run_hermes_test(
        test.id,
        store_factory=_factory(fleet),
        hooks=_hooks(),
        sleep=answer,
        put_to_sleep=lull,
        env=env,
    )

    with FleetStore(fleet) as store:
        done = store.get_hermes_test(test.id)
        assert done.state == "passed", done.error
        assert slept == ["eng-a"]
        assert releases.fleet_hermes_ref(store) == LATEST, "staging runs what it passed"


def test_a_test_agent_that_moves_back_fails_the_test(fleet):
    env = {releases.TEST_AGENTS_ENV: "eng-a--default--default"}

    def lull(store, box):
        upgrade = store.open_upgrade(box.id)
        store.update_upgrade(upgrade.id, state="rolled_back", error="self-check: gateway closed")

    with FleetStore(fleet) as store:
        test = store.start_hermes_test(LATEST)
    releases.run_hermes_test(
        test.id,
        store_factory=_factory(fleet),
        hooks=_hooks(),
        sleep=lambda s: None,
        put_to_sleep=lull,
        env=env,
    )
    with FleetStore(fleet) as store:
        failed = store.get_hermes_test(test.id)
        assert failed.state == "failed" and "gateway closed" in failed.error
        assert releases.fleet_hermes_ref(store) == box_image.HERMES_REF


def test_no_test_agents_is_a_failed_test_that_says_what_to_set(fleet):
    with FleetStore(fleet) as store:
        test = store.start_hermes_test(LATEST)
    releases.run_hermes_test(test.id, store_factory=_factory(fleet), hooks=_hooks(), env={})
    with FleetStore(fleet) as store:
        assert releases.TEST_AGENTS_ENV in store.get_hermes_test(test.id).error


# --- automatic updates ------------------------------------------------------------


def _ready(store):
    done = store.start_build(LATEST, commit=COMMIT)
    store.finish_build(done.id, image=_image(LATEST))


def test_with_automatic_updates_off_nothing_moves(fleet):
    with FleetStore(fleet) as store:
        _ready(store)
        assert releases.auto_update(store, store_factory=_factory(fleet), force=True) == []


def test_the_platform_switch_queues_your_own_agents_first(fleet):
    with FleetStore(fleet) as store:
        _ready(store)
        store.set_setting("FLOTTA_AUTO_UPDATE", "on")
        queued = releases.auto_update(store, store_factory=_factory(fleet), force=True)

        own, theirs = _box(store, "eng-a"), _box(store, "theirs")
        assert [q["box_id"] for q in queued] == [own.id]
        assert store.open_upgrade(theirs.id) is None, "clients wait until yours have moved"

        store.update_upgrade(store.open_upgrade(own.id).id, state="done")
        queued = releases.auto_update(store, store_factory=_factory(fleet), force=True)
        assert [q["box_id"] for q in queued] == [theirs.id]


def test_one_that_failed_on_the_newest_image_stops_the_rest(fleet):
    with FleetStore(fleet) as store:
        _ready(store)
        store.set_setting("FLOTTA_AUTO_UPDATE", "on")
        releases.auto_update(store, store_factory=_factory(fleet), force=True)
        own = _box(store, "eng-a")
        store.update_upgrade(store.open_upgrade(own.id).id, state="rolled_back", error="no")

        assert releases.auto_update(store, store_factory=_factory(fleet), force=True) == []
        assert store.open_upgrade(_box(store, "theirs").id) is None


def test_an_agents_own_setting_wins_over_the_platform(fleet):
    with FleetStore(fleet) as store:
        _ready(store)
        own, theirs = _box(store, "eng-a"), _box(store, "theirs")
        store.set_box_auto_update(theirs.id, True)
        store.set_box_auto_update(own.id, False)
        # Your own agent runs it already: the canary rule is met.
        store.note_box_image(own.id, _image(LATEST))

        queued = releases.auto_update(store, store_factory=_factory(fleet), force=True)

        assert [q["box_id"] for q in queued] == [theirs.id]


def test_automatic_updates_wait_for_one_of_your_own_before_a_clients(fleet):
    with FleetStore(fleet) as store:
        _ready(store)
        own, theirs = _box(store, "eng-a"), _box(store, "theirs")
        store.set_box_auto_update(theirs.id, True)
        store.set_box_auto_update(own.id, False)

        assert releases.auto_update(store, store_factory=_factory(fleet), force=True) == []


def test_the_fleets_hermes_moves_when_the_rollout_is_through(fleet):
    from flotta.upgrades import _advance_rollout

    with FleetStore(fleet) as store:
        rollout, _ = store.start_rollout(_image(LATEST), hermes_ref=LATEST)
        store.set_rollout_state(rollout.id, "rolling")
        _advance_rollout(store)
        assert releases.fleet_hermes_ref(store) == LATEST


def test_an_agent_already_on_the_newest_image_is_left_alone(fleet):
    with FleetStore(fleet) as store:
        _ready(store)
        store.set_setting("FLOTTA_AUTO_UPDATE", "on")
        for name in ("eng-a", "theirs"):
            store.note_box_image(_box(store, name).id, _image(LATEST) + "@sha256:abc")
        assert releases.auto_update(store, store_factory=_factory(fleet), force=True) == []


def test_with_no_image_yet_automatic_updates_start_the_pipeline_once(fleet):
    held: list = []
    with FleetStore(fleet) as store:
        store.set_setting("FLOTTA_AUTO_UPDATE", "on")
        hooks = releases.Hooks(spawn=lambda work, name: held.append(work))
        releases.auto_update(store, store_factory=_factory(fleet), force=True, hooks=hooks)
        releases.auto_update(store, store_factory=_factory(fleet), force=True, hooks=hooks)
        assert len(held) == 1
        assert store.active_build().after == {"auto": True}


def test_a_hermes_that_failed_is_not_retried_until_a_newer_one(fleet):
    with FleetStore(fleet) as store:
        store.set_setting("FLOTTA_AUTO_UPDATE", "on")
        failed = store.start_build(LATEST, commit=COMMIT)
        store.finish_build(failed.id, error="failed its safety test")
        assert releases.auto_update(store, store_factory=_factory(fleet), force=True) == []
        assert store.active_build() is None


def test_a_restart_closes_what_it_cut_short_and_lets_it_run_again(fleet):
    with FleetStore(fleet) as store:
        store.set_setting("FLOTTA_AUTO_UPDATE", "on")
        cut = store.start_build(LATEST, status="testing", commit=COMMIT)
        test = store.start_hermes_test(LATEST)

        releases.interrupt(store)

        assert store.get_build(cut.id).status == "failed"
        assert store.get_hermes_test(test.id).state == "failed"
        assert store.failed_build_for(LATEST, COMMIT) is None, "not a verdict on the Hermes"


def test_stop_cancels_the_build_and_every_agent_still_waiting(fleet):
    with FleetStore(fleet) as store:
        building = store.start_build(LATEST, commit=COMMIT)
        rollout, _ = store.start_rollout(_image(LATEST), hermes_ref=LATEST)
        from flotta.upgrades import request

        upgrade, _ = request(
            store, _box(store, "theirs").id, image=_image(LATEST), rollout_id=rollout.id
        )

        stopped = releases.stop(store, by="op")

        assert stopped == {"build": building.id, "rollout": rollout.id, "upgrades": 1}
        assert store.get_build(building.id).status == "canceled"
        assert store.get_upgrade(upgrade.id).state == "canceled"


# --- what the web app reads --------------------------------------------------------


def test_the_summary_counts_agents_up_to_date_and_names_whats_under_way(fleet):
    with FleetStore(fleet) as store:
        store.note_box_image(_box(store, "eng-a").id, _image(LATEST))
        store.note_box_image(_box(store, "theirs").id, _image(OLD_HERMES))
        store.start_build(LATEST, status="testing", after={"all": True}, commit=COMMIT)

        found = releases.summary(store)

        assert found["latest"] == LATEST
        assert found["agents"]["total"] == 2 and found["agents"]["up_to_date"] == 1
        assert found["agents"]["hermes"] == {LATEST: 1, OLD_HERMES: 1}
        assert found["current"]["stage"] == "testing" and found["current"]["scope"] == "all"
        assert found["auto"] is False


def test_an_agent_says_whether_it_is_behind_on_hermes_or_on_flotta(fleet):
    with FleetStore(fleet) as store:
        own = _box(store, "eng-a")
        behind = releases.agent_view(store, own, _image(OLD_HERMES))
        assert behind["hermes"] == OLD_HERMES and behind["latest"] == LATEST
        assert behind["up_to_date"] is False and behind["behind"] == "hermes"

        older_flotta = releases.agent_view(store, own, _image(LATEST, "0" * 20))
        assert older_flotta["behind"] == "flotta"

        current = releases.agent_view(store, own, _image(LATEST) + "@sha256:abc")
        assert current["up_to_date"] is True and current["behind"] is None


def test_a_few_agents_never_seen_are_looked_at_each_sweep(fleet):
    asked: list[str] = []

    def peek(box):
        asked.append(box.name)
        return _image(OLD_HERMES)

    with FleetStore(fleet) as store:
        own = _box(store, "eng-a")
        store.note_box_image(own.id, _image(LATEST))
        seen = releases.note_unseen(store, peek=peek)

        theirs = _box(store, "theirs")
        assert seen == [theirs.id], "a fresh sighting is not asked again"
        assert store.get_box(theirs.id).seen_image == _image(OLD_HERMES)
        assert releases.note_unseen(store, peek=peek) == []


def test_with_no_fleet_configured_nothing_is_asked(fleet):
    with FleetStore(fleet) as store:
        assert releases.note_unseen(store) == []


def test_a_staging_deploy_mid_test_starts_the_test_again(monkeypatch, staged):
    monkeypatch.setattr(releases, "TEST_POLL_S", 0)
    posts: list[str] = []

    class Answer:
        def __init__(self, code, body):
            self.status_code, self._body, self.text = code, body, str(body)

        def json(self):
            return self._body

    def post(url, **kw):
        posts.append(url)
        return Answer(202, {"test": {"id": f"ht-{len(posts)}"}})

    answers = iter(
        [
            Answer(
                200, {"test": {"state": "failed", "error": f"{releases.RESTARTED} while this ran"}}
            ),
            Answer(200, {"test": {"state": "passed", "detail": "fine"}}),
        ]
    )
    passed, _ = releases.staging_test(
        LATEST, post=post, get=lambda url, **kw: next(answers), sleep=lambda s: None
    )
    assert passed and len(posts) == 2


def test_update_all_during_a_rollout_is_refused_even_with_the_image_ready(fleet):
    with FleetStore(fleet) as store:
        _ready(store)
        store.start_rollout("registry/x:older", hermes_ref=OLD_HERMES)
        with pytest.raises(releases.UpdateRefused, match="already under way") as refused:
            releases.ensure(
                store, after={"all": True}, store_factory=_factory(fleet), hooks=_hooks()
            )
        # Said to a person: no image address, no timestamp (FLOTTA-326).
        said = str(refused.value)
        assert "registry" not in said and OLD_HERMES in said
        assert not re.search(r"\d{4}-\d{2}-\d{2}T", said)


# --- what the card sees at once (FLOTTA-326) -------------------------------------


def test_an_update_of_every_agent_shows_as_starting_before_its_thread_runs(fleet):
    held: list = []
    with FleetStore(fleet) as store:
        _ready(store)
        hooks = releases.Hooks(spawn=lambda work, name: held.append(work))
        releases.ensure(store, after={"all": True}, store_factory=_factory(fleet), hooks=hooks)

        # The answer revalidates HQ's page now, before the rollout row exists.
        seen = releases.summary(store)
        assert store.active_rollout() is None
        assert seen["starting"]["hermes_ref"] == LATEST
        # A second press in that gap is told what is happening, not queued twice.
        with pytest.raises(releases.UpdateRefused, match="is starting"):
            releases.ensure(store, after={"all": True}, store_factory=_factory(fleet), hooks=hooks)
        assert len(held) == 1

        held[0]()
        after = releases.summary(store)
        assert after["starting"] is None
        assert after["rollout"]["state"] in ("canary", "rolling")


def test_a_start_that_cannot_spawn_does_not_leave_it_starting(fleet):
    def broken(work, name):
        raise RuntimeError("no threads")

    with FleetStore(fleet) as store:
        _ready(store)
        with pytest.raises(RuntimeError):
            releases.ensure(
                store,
                after={"all": True},
                store_factory=_factory(fleet),
                hooks=releases.Hooks(spawn=broken),
            )
        assert releases.summary(store)["starting"] is None


def test_automatic_updates_in_flight_are_counted_for_the_card(fleet):
    with FleetStore(fleet) as store:
        assert releases.summary(store)["automatic"] is None
        _ready(store)
        store.set_setting("FLOTTA_AUTO_UPDATE", "on")
        releases.auto_update(store, store_factory=_factory(fleet), force=True)

        seen = releases.summary(store)["automatic"]
        assert seen["hermes_ref"] == LATEST
        assert seen["total"] == 1 and seen["waiting"] == 1 and seen["done"] == 0

        own = _box(store, "eng-a")
        store.update_upgrade(store.open_upgrade(own.id).id, state="done")
        releases.auto_update(store, store_factory=_factory(fleet), force=True)
        seen = releases.summary(store)["automatic"]
        assert seen["total"] == 2 and seen["done"] == 1 and seen["waiting"] == 1

        theirs = _box(store, "theirs")
        store.update_upgrade(store.open_upgrade(theirs.id).id, state="done")
        assert releases.summary(store)["automatic"] is None, "nothing open: nothing to show"


def test_an_update_that_failed_before_reaching_an_agent_is_on_its_page(fleet):
    with FleetStore(fleet) as store:
        own = _box(store, "eng-a")
        other = _box(store, "theirs")
        build = store.start_build(LATEST, after={"boxes": [own.id]})
        store.finish_build(build.id, error="no build app configured")

        stopped = releases.agent_view(store, own, _image(OLD_HERMES))["stopped"]
        assert stopped["error"] == "no build app configured"
        assert releases.agent_view(store, other, _image(OLD_HERMES))["stopped"] is None, (
            "an update meant for another agent is not this one's news"
        )


def test_a_build_the_operator_stopped_is_not_started_again_by_itself(fleet):
    with FleetStore(fleet) as store:
        store.set_setting("FLOTTA_AUTO_UPDATE", "on")
        stopped = store.start_build(LATEST, status="testing", commit=COMMIT)
        store.cancel_build(stopped.id, "stopped by op")
        assert releases.auto_update(store, store_factory=_factory(fleet), force=True) == []
        assert store.active_build() is None


def test_a_ready_update_that_queues_nobody_says_why(fleet):
    with FleetStore(fleet) as store:
        _ready(store)
        with pytest.raises(releases.UpdateRefused):
            releases.ensure(
                store,
                after={"boxes": ["b-nosuchagent"]},
                store_factory=_factory(fleet),
                hooks=_hooks(),
            )


# --- what the review of #312 found ----------------------------------------------


def test_staging_giving_no_verdict_changes_no_agent_and_is_tried_again(fleet, staged):
    def unreachable(ref):
        raise releases.StagingUnavailable("staging answered 503")

    with FleetStore(fleet) as store:
        own = _box(store, "eng-a")
        releases.ensure(
            store,
            after={"boxes": [own.id]},
            store_factory=_factory(fleet),
            hooks=_hooks(test=unreachable),
        )
        build = store.latest_build()
        assert build.status == "failed" and build.error.startswith(releases.NO_VERDICT)
        assert store.open_upgrade(own.id) is None
        assert store.ended_build_for(LATEST, COMMIT) is None, "not a verdict on the Hermes"


def test_a_build_a_newer_process_closed_is_not_reopened(fleet):
    with FleetStore(fleet) as store:
        build = store.start_build(LATEST, status="testing", commit=COMMIT)
        releases.interrupt(store)
        assert not store.set_build_stage(build.id, "building", test_state="passed")
        assert not store.finish_build(build.id, image=_image(LATEST))
        assert store.get_build(build.id).status == "failed"


def test_a_long_staging_test_does_not_make_its_build_look_abandoned(fleet):
    from datetime import UTC, datetime, timedelta

    with FleetStore(fleet) as store:
        build = store.start_build(LATEST, status="testing", commit=COMMIT)
        long_ago = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        store._conn.execute(
            "UPDATE builds SET started_at = ?, stage_at = ? WHERE id = ?",
            (long_ago, long_ago, build.id),
        )
        store.set_build_stage(build.id, "building", test_state="passed")
        assert store.active_build() is not None, "it moved on just now"


def test_stop_also_calls_back_updates_queued_by_a_button_or_automatically(fleet):
    from flotta.upgrades import request

    with FleetStore(fleet) as store:
        own, theirs = _box(store, "eng-a"), _box(store, "theirs")
        by_hand, _ = request(store, own.id, image=_image(LATEST), reason="update")
        automatic, _ = request(store, theirs.id, image=_image(LATEST), reason="automatic")

        assert releases.stop(store)["upgrades"] == 2
        assert store.get_upgrade(by_hand.id).state == "canceled"
        assert store.get_upgrade(automatic.id).state == "canceled"


def test_an_update_does_not_join_a_staging_tests_build(fleet):
    with FleetStore(fleet) as store:
        store.start_build(LATEST, commit=COMMIT, requested_by=releases.HERMES_TEST_BY)
        with pytest.raises(releases.UpdateRefused, match="already running"):
            releases.ensure(
                store,
                after={"boxes": [_box(store, "eng-a").id]},
                store_factory=_factory(fleet),
                hooks=_hooks(),
            )


def test_staging_says_it_was_busy_rather_than_failing_the_hermes(fleet, monkeypatch):
    monkeypatch.setattr(releases, "TEST_BUSY_WAIT_S", 0)
    monkeypatch.setenv(releases.TEST_AGENTS_ENV, "eng-a")
    with FleetStore(fleet) as store:
        store.start_build("v0.30.0", commit=COMMIT)  # somebody else's update
        test = store.start_hermes_test(LATEST)
        releases.run_hermes_test(
            test.id, store_factory=_factory(fleet), hooks=_hooks(), sleep=lambda s: None
        )
        found = store.get_hermes_test(test.id)
        assert found.state == "failed" and found.error.startswith(releases.NO_VERDICT)


def test_production_asks_again_when_staging_was_busy(monkeypatch, staged):
    monkeypatch.setattr(releases, "TEST_POLL_S", 0)
    posts: list[str] = []

    class Answer:
        def __init__(self, code, body):
            self.status_code, self._body, self.text = code, body, str(body)

        def json(self):
            return self._body

    def post(url, **kw):
        posts.append(url)
        return Answer(202, {"test": {"id": f"ht-{len(posts)}"}})

    busy = {"test": {"state": "failed", "error": f"{releases.NO_VERDICT}: busy"}}
    answers = iter([Answer(200, busy), Answer(200, {"test": {"state": "passed"}})])
    passed, _ = releases.staging_test(
        LATEST, post=post, get=lambda url, **kw: next(answers), sleep=lambda s: None
    )
    assert passed and len(posts) == 2


def test_new_agents_start_on_the_fleets_hermes_not_one_agents_trial(fleet):
    with FleetStore(fleet) as store:
        _ready(store)  # LATEST built for one agent's update: not the fleet's yet
        assert releases.fleet_image(store) is None
        releases.set_fleet_hermes_ref(store, LATEST)
        assert releases.fleet_image(store) == _image(LATEST)
