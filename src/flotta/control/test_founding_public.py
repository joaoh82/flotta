"""`GET /public/founding`: the cap's count, with nothing else in the body.

The place is taken when a founding org is approved, which for a self-serve
agency is when its EUR 0 trial invoice is paid. Pending, declined and any
org that is not founding are ignored. An approved founding org counts during
the trial, before the EUR 149 invoice (`price_until` is empty), and still
counts after it is suspended or closed. That is `_founding_count`, and this
route reports it.
"""

from __future__ import annotations

import inspect
import threading
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from flotta.control.test_sign_in import _app
from flotta.founding import (
    FOUNDING_CAP,
    FOUNDING_SPOTS_CACHE_S,
    FOUNDING_SPOTS_DB_TIMEOUT_S,
    MARKETING_ORIGINS,
    Attribution,
    SpotsCache,
    marketing_origin,
    spots,
)
from flotta.store import FleetStore, FoundingClosedError

T0 = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
LOCAL_ORIGINS = (
    "http://site.localhost:3001",
    "http://localhost:3001",
    "http://127.0.0.1:3001",
    "http://[::1]:3001",
    "http://localhost",
)
REFUSED_ORIGINS = (
    "https://evil.example",
    "https://app.flotta.dev",
    "http://flotta.dev",
    "https://flotta.dev.evil.com",
    "https://notflotta.dev",
    "http://evil.localhost:3001",
    "https://localhost:3001",
    "https://flotta.dev/path",
    "https://flotta.dev:444",
)


@pytest.fixture
def fleet(tmp_path):
    path = tmp_path / "fleet.db"
    with FleetStore(path):
        pass
    return path


@pytest.fixture
def api(fleet):
    with TestClient(_app(fleet)) as client:
        yield client


def _founding(store, email, org_id, name=None):
    store.sign_up(
        email,
        org_id,
        name or org_id,
        attribution=Attribution(plan="founding", interval="month"),
    )


def _read(api):
    """A fresh read. The public cache would hide the row this test just wrote."""
    api.app.state.founding_spots.ttl_s = 0
    answer = api.get("/public/founding")
    assert answer.status_code == 200, answer.text
    return answer


def _absent(text, *secrets):
    for secret in secrets:
        assert secret not in text, secret


def test_the_public_count_is_approved_founding_orgs(api, fleet):
    """Pending, declined, unpaid and non-founding orgs are not places.

    Unpaid here is a founding sign-up that is still pending: the trial invoice
    has not been paid, so the org was never approved. An approved founding org
    counts while `price_until` is still empty.
    """
    empty = _read(api)
    assert empty.json() == {"taken": 0, "remaining": FOUNDING_CAP, "total": FOUNDING_CAP}
    assert empty.headers["cache-control"] == f"public, max-age={FOUNDING_SPOTS_CACHE_S}"
    assert "access-control-allow-origin" not in empty.headers
    _absent(empty.text, "default", "Default", "@")

    with FleetStore(fleet) as store:
        _founding(store, "pending-owner@secret.example", "pendingorg", "Pending Agency")
        assert store.get_org("pendingorg").status == "pending"
    pending = _read(api)
    assert pending.json()["taken"] == 0
    _absent(pending.text, "pending-owner@secret.example", "pendingorg", "Pending Agency")

    with FleetStore(fleet) as store:
        _founding(store, "declined-owner@secret.example", "declinedorg", "Declined Agency")
        assert store.decide_org("declinedorg", approve=False).status == "declined"
        store.create_org("plainorg", "Plain Org")
        store.sign_up(
            "studio-owner@secret.example",
            "studioorg",
            "Studio Org",
            attribution=Attribution(plan="studio", interval="year"),
        )
        store.decide_org("studioorg", approve=True, now=T0)
    assert _read(api).json() == {"taken": 0, "remaining": 5, "total": 5}

    with FleetStore(fleet) as store:
        _founding(store, "ada-owner@secret.example", "adaorg", "Ada Agency")
        approved = store.decide_org("adaorg", approve=True, now=T0)
        assert approved.status == "active"
        assert approved.price_until is None
        _founding(store, "bea-owner@secret.example", "beaorg", "Bea Agency")
        store.decide_org("beaorg", approve=True, now=T0)
    counted = _read(api)
    body = counted.json()
    assert body == {"taken": 2, "remaining": 3, "total": 5}
    assert set(body) == {"taken", "remaining", "total"}
    assert all(isinstance(body[key], int) and not isinstance(body[key], bool) for key in body)
    _absent(
        counted.text,
        "ada-owner@secret.example",
        "bea-owner@secret.example",
        "adaorg",
        "beaorg",
        "Ada Agency",
        "Bea Agency",
        "@",
    )

    # No credential, and a credential that is not one, both read the same three numbers.
    anonymous = api.get("/public/founding")
    assert anonymous.status_code == 200
    assert anonymous.json() == body
    junk = api.get("/public/founding", headers={"Authorization": "Bearer not-a-token"})
    assert junk.status_code == 200
    assert junk.json() == body

    with FleetStore(fleet) as store:
        store.suspend_org("adaorg")
        store.close_org("beaorg", by="operator")
    held = _read(api).json()
    assert held == {"taken": 2, "remaining": 3, "total": 5}


def test_remaining_is_zero_past_the_cap(api, fleet):
    """A count past five, which the approval itself refuses, still answers 0."""
    with FleetStore(fleet) as store:
        for index in range(FOUNDING_CAP):
            _founding(store, f"owner{index}@secret.example", f"org{index}")
        # Signed up while there is still room. The place is taken at approval,
        # so a sixth pending org exists and then cannot be approved.
        _founding(store, "extra-owner@secret.example", "extraorg", "Extra Agency")
        for index in range(FOUNDING_CAP):
            store.decide_org(f"org{index}", approve=True, now=T0)
        with pytest.raises(FoundingClosedError, match="Founding Studio is full"):
            store.decide_org("extraorg", approve=True, now=T0)
        assert store.get_org("extraorg").status == "pending"
        store._conn.execute("UPDATE orgs SET status = 'active' WHERE id = ?", ("extraorg",))
        assert store.founding_taken() == FOUNDING_CAP + 1
    answer = _read(api)
    assert answer.json() == {"taken": FOUNDING_CAP + 1, "remaining": 0, "total": FOUNDING_CAP}
    assert answer.json()["remaining"] == 0
    _absent(answer.text, "extra-owner@secret.example", "extraorg", "Extra Agency")


def test_the_public_count_is_reused_for_five_seconds(api, fleet, monkeypatch):
    """One read serves the next request inside the TTL, and the next one after it."""
    assert FOUNDING_SPOTS_CACHE_S == 5
    clock = {"now": 1_000.0}
    monkeypatch.setattr("flotta.founding._monotonic", lambda: clock["now"])
    calls = {"n": 0}
    real = FleetStore._founding_count

    def counting(self):
        calls["n"] += 1
        return real(self)

    monkeypatch.setattr(FleetStore, "_founding_count", counting)

    first = api.get("/public/founding")
    assert first.status_code == 200
    assert first.json() == {"taken": 0, "remaining": 5, "total": 5}
    assert first.headers["cache-control"] == "public, max-age=5"
    assert calls["n"] == 1

    with FleetStore(fleet) as store:
        _founding(store, "ada-owner@secret.example", "adaorg")
        store.decide_org("adaorg", approve=True, now=T0)
    during = calls["n"]
    clock["now"] = 1_000.0 + FOUNDING_SPOTS_CACHE_S - 0.1
    second = api.get("/public/founding")
    assert second.json() == first.json()
    assert calls["n"] == during

    clock["now"] = 1_000.0 + FOUNDING_SPOTS_CACHE_S
    third = api.get("/public/founding")
    assert third.json() == {"taken": 1, "remaining": 4, "total": 5}
    assert calls["n"] == during + 1


def test_the_cap_does_not_read_the_public_cache(api, fleet, monkeypatch):
    """The last place is refused while the public answer is still the old one."""
    clock = {"now": 50.0}
    monkeypatch.setattr("flotta.founding._monotonic", lambda: clock["now"])
    assert api.get("/public/founding").json()["taken"] == 0

    with FleetStore(fleet) as store:
        for index in range(FOUNDING_CAP):
            _founding(store, f"owner{index}@secret.example", f"org{index}")
        _founding(store, "sixth-owner@secret.example", "sixthorg")
        for index in range(FOUNDING_CAP):
            store.decide_org(f"org{index}", approve=True, now=T0)
        with pytest.raises(FoundingClosedError, match="Founding Studio is full"):
            store.decide_org("sixthorg", approve=True, now=T0)
        assert store.founding_taken() == FOUNDING_CAP

    assert api.get("/public/founding").json() == {"taken": 0, "remaining": 5, "total": 5}
    clock["now"] = 50.0 + FOUNDING_SPOTS_CACHE_S
    assert api.get("/public/founding").json() == {
        "taken": FOUNDING_CAP,
        "remaining": 0,
        "total": FOUNDING_CAP,
    }


@pytest.mark.parametrize("origin", sorted(MARKETING_ORIGINS) + list(LOCAL_ORIGINS))
def test_a_browser_on_the_marketing_site_may_read_the_count(api, origin):
    answer = api.get("/public/founding", headers={"Origin": origin})
    assert answer.status_code == 200
    assert answer.headers["access-control-allow-origin"] == origin
    assert answer.headers["vary"] == "Origin"
    assert answer.headers["cache-control"] == "public, max-age=5"
    assert set(answer.json()) == {"taken", "remaining", "total"}


@pytest.mark.parametrize("origin", REFUSED_ORIGINS)
def test_another_site_is_not_given_the_count(api, origin):
    answer = api.get("/public/founding", headers={"Origin": origin})
    assert answer.status_code == 200
    assert "access-control-allow-origin" not in answer.headers
    assert answer.json()["total"] == FOUNDING_CAP


def test_preflight_allows_get_from_the_marketing_site_only(api):
    ok = api.options(
        "/public/founding",
        headers={"Origin": "https://flotta.dev", "Access-Control-Request-Method": "GET"},
    )
    assert ok.status_code == 204
    assert ok.content == b""
    assert ok.headers["access-control-allow-origin"] == "https://flotta.dev"
    assert ok.headers["access-control-allow-methods"] == "GET"
    assert "POST" not in ok.headers["access-control-allow-methods"]

    blocked = api.options(
        "/public/founding",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert blocked.status_code == 204
    assert "access-control-allow-origin" not in blocked.headers
    assert blocked.headers["access-control-allow-methods"] == "GET"


def test_post_is_not_a_public_founding_route(api):
    answer = api.post("/public/founding", headers={"Origin": "https://flotta.dev"})
    assert answer.status_code == 405
    assert "access-control-allow-origin" not in answer.headers


def test_cors_does_not_open_the_rest_of_the_api(api):
    health = api.get("/health", headers={"Origin": "https://flotta.dev"})
    assert health.status_code == 200
    assert "access-control-allow-origin" not in health.headers
    boxes = api.get("/api/boxes", headers={"Origin": "https://flotta.dev"})
    assert boxes.status_code == 401
    assert "access-control-allow-origin" not in boxes.headers


def test_spots_never_goes_negative_and_total_is_the_cap():
    assert FOUNDING_CAP == 5
    assert spots(0) == {"taken": 0, "remaining": 5, "total": 5}
    assert spots(FOUNDING_CAP) == {"taken": 5, "remaining": 0, "total": 5}
    assert spots(FOUNDING_CAP + 4) == {"taken": 9, "remaining": 0, "total": 5}
    assert set(spots(1)) == {"taken", "remaining", "total"}


def test_founding_taken_is_the_cap_count():
    """The public number is the query the cap already runs, not a second one."""
    body = inspect.getsource(FleetStore.founding_taken)
    assert "return self._founding_count()" in body
    assert "SELECT" not in body.upper()


def test_marketing_origins_are_the_site_and_its_local_stand_in():
    assert (
        frozenset(
            {
                "https://flotta.dev",
                "https://www.flotta.dev",
                "https://staging.flotta.dev",
                "https://www.staging.flotta.dev",
            }
        )
        == MARKETING_ORIGINS
    )
    for origin in MARKETING_ORIGINS:
        assert marketing_origin(origin) == origin
    for origin in LOCAL_ORIGINS:
        assert marketing_origin(origin) == origin
    assert marketing_origin(" https://flotta.dev ") == "https://flotta.dev"
    assert marketing_origin("https://flotta.dev:443") == "https://flotta.dev:443"
    for origin in REFUSED_ORIGINS:
        assert marketing_origin(origin) is None
    assert marketing_origin(None) is None
    assert marketing_origin(5) is None
    assert marketing_origin("") is None
    assert marketing_origin("https://flotta.dev\r\nX-Injected: 1") is None
    assert marketing_origin("https://flotta.dev\nX-Injected: 1") is None
    assert marketing_origin("https://user:pass@flotta.dev") is None
    assert marketing_origin("https://flotta.dev?x=1") is None
    assert marketing_origin("https://flotta.dev#x") is None


def test_the_spots_cache_serves_one_read_and_drops_a_failure(monkeypatch):
    clock = {"now": 10.0}
    monkeypatch.setattr("flotta.founding._monotonic", lambda: clock["now"])
    cache = SpotsCache()
    calls = {"n": 0}

    def load():
        calls["n"] += 1
        return spots(calls["n"])

    assert cache.get(load) == spots(1)
    clock["now"] = 14.9
    again = cache.get(load)
    again["taken"] = 99
    assert cache.get(load) == spots(1)
    assert calls["n"] == 1
    clock["now"] = 15.0
    assert cache.get(load) == spots(2)

    def boom():
        raise RuntimeError("db")

    clock["now"] = 30.0
    with pytest.raises(RuntimeError, match="db"):
        cache.get(boom)
    assert cache.get(load) == spots(3)


def test_a_database_error_is_503_and_a_fresh_count_is_still_served(api, monkeypatch):
    """A stuck read answers 503. A count from the last few seconds is still served.

    The failure is not kept, so the next read tries again. The body of the
    503 is one word and nothing the database might have been holding.
    """
    assert FOUNDING_SPOTS_DB_TIMEOUT_S == 2
    clock = {"now": 2_000.0}
    monkeypatch.setattr("flotta.founding._monotonic", lambda: clock["now"])
    real = FleetStore.founding_taken
    state = {"fail": False}

    def maybe(self):
        if state["fail"]:
            raise RuntimeError("secret-org@example.com")
        return real(self)

    monkeypatch.setattr(FleetStore, "founding_taken", maybe)
    first = api.get("/public/founding")
    assert first.status_code == 200
    assert first.json() == {"taken": 0, "remaining": 5, "total": 5}

    state["fail"] = True
    clock["now"] = 2_000.0 + FOUNDING_SPOTS_CACHE_S - 0.1
    cached = api.get("/public/founding", headers={"Origin": "https://flotta.dev"})
    assert cached.status_code == 200
    assert cached.json() == first.json()
    assert cached.headers["access-control-allow-origin"] == "https://flotta.dev"

    clock["now"] = 2_000.0 + FOUNDING_SPOTS_CACHE_S
    failed = api.get("/public/founding", headers={"Origin": "https://flotta.dev"})
    assert failed.status_code == 503
    assert failed.json() == {"detail": "unavailable"}
    assert failed.headers["cache-control"] == "public, max-age=5"
    assert failed.headers["access-control-allow-origin"] == "https://flotta.dev"
    assert "secret-org@example.com" not in failed.text
    assert "taken" not in failed.json()
    # The failure was not stored, so the same moment tries the database again.
    assert api.get("/public/founding").status_code == 503

    state["fail"] = False
    recovered = api.get("/public/founding")
    assert recovered.status_code == 200
    assert recovered.json() == {"taken": 0, "remaining": 5, "total": 5}


def _busy_timeout(store) -> int:
    row = store._conn.execute("PRAGMA busy_timeout").fetchone()
    return int(row["timeout"])


def test_the_public_bound_is_this_connection_only(tmp_path):
    """A 2s busy wait stays on the connection that asked for it."""
    path = tmp_path / "fleet.db"
    with FleetStore(path) as store:
        assert _busy_timeout(store) == 5000
    with FleetStore(path, connect_timeout=FOUNDING_SPOTS_DB_TIMEOUT_S) as store:
        assert _busy_timeout(store) == 2000
    with FleetStore(path) as plain:
        assert _busy_timeout(plain) == 5000
        plain.bound_public_read(FOUNDING_SPOTS_DB_TIMEOUT_S)
        assert _busy_timeout(plain) == 2000
    with FleetStore(path) as after:
        assert _busy_timeout(after) == 5000


def test_the_public_count_opens_off_the_pool(monkeypatch):
    """The control plane's factory bounds that one open and leaves the pool alone."""
    from flotta.control import app as control_app
    from flotta.db import DatabaseError

    seen: list[tuple[tuple, dict]] = []

    def fake_connect(*args, **kwargs):
        seen.append((args, kwargs))
        raise DatabaseError("down")

    monkeypatch.setattr("flotta.store.db.connect", fake_connect)
    monkeypatch.setattr(control_app, "postgres_target", lambda: "postgres://db.example/flotta")

    with pytest.raises(DatabaseError, match="down"):
        control_app._store_factory()
    assert seen[-1][1]["reuse"] is True
    assert seen[-1][1]["connect_timeout"] is None

    seen.clear()
    token = control_app._public_read_timeout.set(FOUNDING_SPOTS_DB_TIMEOUT_S)
    try:
        with pytest.raises(DatabaseError, match="down"):
            control_app._store_factory()
    finally:
        control_app._public_read_timeout.reset(token)
    assert seen[-1][1]["reuse"] is False
    assert seen[-1][1]["connect_timeout"] == FOUNDING_SPOTS_DB_TIMEOUT_S


def test_a_burst_loads_the_count_once():
    cache = SpotsCache()
    calls = {"n": 0}
    gate = threading.Barrier(8)
    found: list[dict[str, int]] = []

    def load():
        calls["n"] += 1
        threading.Event().wait(0.02)
        return spots(1)

    def once():
        gate.wait(timeout=5)
        found.append(cache.get(load))

    threads = [threading.Thread(target=once) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert calls["n"] == 1
    assert found == [spots(1)] * 8
