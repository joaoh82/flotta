"""The version check: what it says when it cannot say anything.

Every path here is somebody else's network, so the interesting tests are the
failures — and the single most important assertion in the file is that an
unreachable GitHub does **not** read as "up to date".
"""

from __future__ import annotations

import json
import urllib.error

import pytest

from flotta import hermes


@pytest.fixture(autouse=True)
def _no_cache():
    """The module cache is process-global. Left alone, one test's answer would
    leak into the next and the failure tests would pass for the wrong reason."""
    hermes._cache = None
    yield
    hermes._cache = None


def _answering(tag):
    return lambda url, *, timeout: json.dumps({"tag_name": tag})


def _raising(exc):
    def fetch(url, *, timeout):
        raise exc

    return fetch


def test_a_release_tag_comes_back():
    assert hermes.latest_release(fetch=_answering("v2026.9.7")) == ("v2026.9.7", None)


def test_an_unreachable_github_is_unknown_and_never_up_to_date():
    """The assertion this module exists for.

    `behind` is false here, but so is "up to date" — the difference is
    `unavailable`, and any caller that reads only `behind` must be reading a
    third field to know which of the two it is looking at.
    """
    report = hermes.report(fetch=_raising(urllib.error.URLError("no route to host")))

    assert report.latest is None
    assert report.behind is False
    assert "could not reach GitHub" in report.unavailable


def test_the_rate_limit_says_so_rather_than_looking_like_an_outage():
    """403 here is almost always the shared-IP rate limit. "Wait ten minutes"
    and "go look for an outage" are different afternoons."""
    error = urllib.error.HTTPError(hermes.RELEASES_URL, 403, "rate limited", {}, None)
    _, unavailable = hermes.latest_release(fetch=_raising(error))

    assert "rate limit" in unavailable


def test_another_http_status_reports_itself():
    error = urllib.error.HTTPError(hermes.RELEASES_URL, 500, "boom", {}, None)
    _, unavailable = hermes.latest_release(fetch=_raising(error))

    assert "500" in unavailable


def test_a_body_that_is_not_the_expected_shape_is_not_a_crash():
    """GitHub's JSON is not ours. A moved key costs the check, not the panel."""
    _, unavailable = hermes.latest_release(fetch=lambda url, *, timeout: '{"nope": 1}')

    assert "unreadable" in unavailable


def test_an_empty_tag_is_refused_rather_than_reported_as_a_version():
    _, unavailable = hermes.latest_release(fetch=_answering("   "))

    assert "no tag" in unavailable


def test_a_timeout_is_not_an_exception_the_caller_has_to_handle():
    """This feeds a panel. A version check that can raise takes down the part of
    the screen that says what each agent is actually running, which is the half
    that always works."""
    latest, unavailable = hermes.latest_release(fetch=_raising(TimeoutError("slow")))

    assert latest is None and unavailable


def test_the_answer_is_cached_so_a_panel_cannot_spend_the_rate_limit():
    """Unauthenticated GitHub allows 60 requests an hour **per IP**, and on a
    shared host that IP is not only ours. The app asks whenever someone opens
    the panel."""
    calls = []

    def counting(url, *, timeout):
        calls.append(url)
        return json.dumps({"tag_name": "v1"})

    assert hermes.latest_release(fetch=counting, now=1000.0) == ("v1", None)
    assert hermes.latest_release(fetch=counting, now=1000.0 + hermes.CACHE_S - 1) == ("v1", None)
    assert len(calls) == 1, "the second read should have come from the cache"

    # And it does expire — a cache with no upper bound would report a version
    # from process start until the control plane was redeployed.
    assert hermes.latest_release(fetch=counting, now=1000.0 + hermes.CACHE_S + 1) == ("v1", None)
    assert len(calls) == 2


def test_a_failure_is_repeated_briefly_then_asked_again():
    """Not for ten minutes, or one bad minute would silence the check that long;
    not at all, or every page asking would wait out the same timeout."""
    hermes.latest_release(fetch=_raising(TimeoutError("slow")), now=1.0)
    tag, why = hermes.latest_release(fetch=_answering("v2"), now=2.0)
    assert tag is None and "slow" in why
    later = 1.0 + hermes.FAILED_CACHE_S + 1
    assert hermes.latest_release(fetch=_answering("v2"), now=later) == ("v2", None)


def _report(fleet_ref, latest, **kw):
    return hermes.Report(
        pinned="v-whatever-source-says",
        fleet_ref=fleet_ref,
        fleet_ref_source="build",
        latest=latest,
        **kw,
    )


def test_behind_is_only_ever_true_on_evidence():
    assert _report("v1", "v2").behind is True
    assert _report("v1", "v1").behind is False
    assert _report("v1", None, unavailable="down").behind is False


def test_behind_measures_what_the_fleet_runs_not_the_source_pin():
    """The bug this comparison had, and it only appeared after the first update
    started from the app.

    That path builds at the ref it is given and never edits source, so the pin
    stays where it was. Measured against the pin, a fleet that had just been
    updated to the newest Hermes still reported as behind — and the window went
    on offering an update it had already applied, forever.
    """
    updated = hermes.Report(
        pinned="v2026.9.7",  # source, untouched by an app-driven update
        fleet_ref="v2026.9.8",  # what the fleet was actually built at
        fleet_ref_source="build",
        latest="v2026.9.8",
    )
    assert updated.behind is False

    stale = hermes.Report(
        pinned="v2026.9.8",  # a merged pin bump that has not been built yet
        fleet_ref="v2026.9.7",
        fleet_ref_source="build",
        latest="v2026.9.8",
    )
    assert stale.behind is True, (
        "a pin merged but not built must still read as behind — the agents are"
    )


def test_with_nothing_built_the_pin_stands_in():
    """Correct exactly once: before any image has ever been made, the default
    is the only evidence there is."""
    found = hermes.report(fetch=_answering("v2"))
    assert found.fleet_ref == found.pinned
    assert found.fleet_ref_source == "pin"


def test_a_built_ref_wins_over_the_pin():
    found = hermes.report(fleet_ref="v9", fetch=_answering("v9"))
    assert (found.fleet_ref, found.fleet_ref_source, found.behind) == ("v9", "build", False)
