"""Fleet settings: what may be set, what wins, and what must never be reachable."""

from __future__ import annotations

from decimal import Decimal

import pytest

from flotta.pricing import EurRate
from flotta.settings import (
    BY_KEY,
    SETTINGS,
    UnknownSettingError,
    describe,
    layered,
    validate,
)
from flotta.store import FleetStore


@pytest.fixture
def store(tmp_path):
    with FleetStore(tmp_path / "fleet.db") as fleet:
        yield fleet


# -- the allowlist is the security boundary ---------------------------------
#
# `layered` shadows environment lookups. Without the catalogue bounding what
# may be written, the settings table would be a way to override *any* variable
# the control plane reads — through an authenticated HTTP call.

SECRETS = [
    "FLOTTA_SIGNING_KEY",
    "FLOTTA_GITHUB_TOKEN",
    "FLOTTA_BOX_PASSWORD",
    "FLOTTA_API_KEY",
    "FLY_API_TOKEN",
]


@pytest.mark.parametrize("key", SECRETS)
def test_a_credential_is_not_a_setting(key):
    """Configuration is settable; credentials are not. The app can never read a
    secret back, and this is the other half: it cannot write one either."""
    assert key not in BY_KEY
    with pytest.raises(UnknownSettingError):
        validate(key, "anything")


@pytest.mark.parametrize("key", SECRETS)
def test_a_row_for_a_credential_would_still_not_shadow_the_environment(store, key):
    """Belt and braces. The API refuses to write these, but if a row appeared
    some other way — a hand-edited database, a future bug — the environment
    must still win. `layered` filters on the catalogue, not on trust."""
    store.set_setting(key, "stolen")
    env = layered(store, {key: "the real one"})
    assert env[key] == "the real one"
    assert env.get(key) == "the real one"


def test_every_catalogued_setting_actually_changes_something():
    """A field that decides nothing is a window telling a lie.

    Both settings pulled from this catalogue were pulled for that reason —
    `FLOTTA_MAX_CONCURRENT` gates nothing and `FLOTTA_COST_PER_SECOND` prices
    nothing, because no code path creates a task. This is the reminder to check
    before adding the next one; it cannot be automated, because "is this wired"
    is not a property of the catalogue.
    """
    assert {s.key for s in SETTINGS} == {
        # Read by `releases.auto_update`, through `layered`, on every loop sweep
        # (FLOTTA-320): `test_releases.py` turns it on and sees an agent queued.
        "FLOTTA_AUTO_UPDATE",
        "FLOTTA_IDLE_AFTER_S",
        "FLOTTA_RECONCILE_INTERVAL_S",
        # Read by `settings.starting_cap_eur_nano`, through `layered`, on every
        # approval by billing (`POST /api/orgs/{id}/approve` with `org:govern`)
        # and on `flotta org approve --starting-cap` (FLOTTA-185).
        "FLOTTA_STARTING_CAP_EUR",
        # Read by `settings.spend_ceiling_eur_nano`, through `layered`, when
        # billing gives a paying self-serve org its ceiling
        # (`POST /api/orgs/{id}/spend-ceiling/default`, FLOTTA-241).
        "FLOTTA_SPEND_CEILING_EUR",
        # Read by `flotta.architect`, through `layered`, on the gateway before
        # each of the Architect's model calls and on the control plane where an
        # agency is told how much of its allowance is left (FLOTTA-250).
        "FLOTTA_ARCHITECT_MODEL",
        "FLOTTA_ARCHITECT_MONTHLY_EUR",
        # Read by `settings.topics_monthly_eur_nano`, through `layered`, in
        # `topics.admit` before each call that groups an agency's clients' asks
        # (FLOTTA-283): `control/test_topics_api.py` sets it and sees a run
        # end `capped` with no call sent.
        "FLOTTA_TOPICS_MONTHLY_EUR",
        # Read by `settings.knowledge_monthly_eur_nano`, through `layered`, in
        # `knowledge.embedder.admit` before every embedding call (FLOTTA-290):
        # `knowledge/test_embedder.py` sets it low and sees the call refused.
        "FLOTTA_KNOWLEDGE_MONTHLY_EUR",
        # Read by `provision.resolve_closed_retention_days`, through `layered`,
        # in every loop sweep (`purge_closed_orgs`) and in `/api/orgs`'s
        # `purge_after` (FLOTTA-224): how long a closed org's rows are kept.
        "FLOTTA_CLOSED_RETENTION_DAYS",
        # Both read by `provision.resolve_box_resources` and carried to the
        # machine in `BoxSpec`. The volume one was *not* wired when this test
        # was written — `FlyConfig.volume_gb` was read by nothing but the
        # `fly-whoami` banner — and FLOTTA-42 fixing that is what made it
        # eligible, rather than the other way round.
        "FLOTTA_FLY_VOLUME_GB",
        "FLOTTA_FLY_REGION",
        # Read by `provision.fleet_secrets`, through `layered`, on the create
        # path — so a model set here is what a new agent boots with. Checking
        # that is what this test is for: `fleet_secrets` read `os.environ`
        # directly when the setting was added, which would have made the field
        # change what a *reset* falls back to and not what a create uses.
        "FLOTTA_MODEL",
        # Shown, never stored: `editable=False`, so `layered` has nothing to
        # shadow and the API refuses it. It is in the catalogue to be *read* —
        # "which provider is this fleet on" had no answer in the window.
        "FLOTTA_MODEL_BASE_URL",
        # Read by `provision.allowed_models`, which `_checked_model` refuses
        # every model against before an agent is created with it or moved to
        # it (FLOTTA-85), and which `GET /api/models` serves to the picker.
        "FLOTTA_MODELS",
        # Read by `flotta.mcp.catalogue_of`, through `layered`, on every request
        # of the control plane's MCP routes and of the gateway's `/mcp/<server>`
        # (FLOTTA-125): what an agency may connect, and what an agent may call.
        "FLOTTA_MCP_SERVERS",
        # Read by `provision.create_box` into `BoxSpec.env` as `FLOTTA_WORKDIR`,
        # which the entrypoint already mkdir's. The catalogue test exists to
        # make somebody check that wiring; a setting nobody reads is a field
        # that decides nothing.
        "FLOTTA_WORKDIR",
        # Read by the gateway's `write_row`, through `layered`, for every call it
        # meters (FLOTTA-88). Nothing else reads it.
        "FLOTTA_EUR_PER_USD",
        # Both read by `flotta.metering` through `layered`, on the loop's sweep, and
        # stored on each row of machine time and storage it writes (FLOTTA-92).
        "FLOTTA_MACHINE_PRICES",
        "FLOTTA_VOLUME_USD_GB_MONTH",
    }, (
        "a setting was added or removed — confirm the new one is read by "
        "something that runs, the way idle sleep and the sweep interval are"
    )


def test_every_catalogued_setting_is_configuration_not_a_credential():
    """If a secret were added to the catalogue, `layered` would start shadowing
    it and the API would start accepting it — one edit, nothing else to
    notice."""
    suspicious = ("KEY", "TOKEN", "PASSWORD", "SECRET", "CREDENTIAL")
    for setting in SETTINGS:
        name = setting.key.upper()
        assert not any(word in name for word in suspicious), (
            f"{setting.key} looks like a credential; settings are configuration only"
        )


@pytest.mark.parametrize("key", SECRETS)
def test_the_catalogue_refuses_a_credential_at_construction(key):
    """The same rule as a runtime failure, not only an assertion.

    A test can be skipped, and this one guards a security boundary: raising in
    `__post_init__` means a module that catalogued a secret would not import at
    all, so the mistake cannot reach a running control plane.
    """
    from flotta.settings import Setting

    with pytest.raises(ValueError, match="credential"):
        Setting(key=key, label="x", help="x", kind="text", default="")


# -- precedence -------------------------------------------------------------


def test_a_stored_value_wins_over_the_environment(store):
    """The whole point: a person changed it in the app, and the deployment
    variable stops deciding."""
    store.set_setting("FLOTTA_IDLE_AFTER_S", "300")
    assert layered(store, {"FLOTTA_IDLE_AFTER_S": "1800"})["FLOTTA_IDLE_AFTER_S"] == "300"


def test_the_environment_still_decides_when_nothing_is_stored(store):
    """Every existing deployment keeps working unchanged — that is what makes
    this safe to land on a live fleet."""
    assert layered(store, {"FLOTTA_IDLE_AFTER_S": "1800"})["FLOTTA_IDLE_AFTER_S"] == "1800"


def test_clearing_a_setting_hands_the_decision_back(store):
    store.set_setting("FLOTTA_IDLE_AFTER_S", "300")
    assert store.clear_setting("FLOTTA_IDLE_AFTER_S") is True
    assert layered(store, {"FLOTTA_IDLE_AFTER_S": "1800"})["FLOTTA_IDLE_AFTER_S"] == "1800"
    assert store.clear_setting("FLOTTA_IDLE_AFTER_S") is False


def test_an_empty_stored_value_is_not_an_override(store):
    """An emptied field means "stop overriding", not "override with nothing" —
    otherwise clearing a box in the app would set the fleet to the empty string
    and every consumer would fall to its default with no way back."""
    store.set_setting("FLOTTA_IDLE_AFTER_S", "   ")
    assert layered(store, {"FLOTTA_IDLE_AFTER_S": "1800"})["FLOTTA_IDLE_AFTER_S"] == "1800"


def test_a_key_nobody_catalogued_passes_straight_through(store):
    """`layered` is a lens over the environment, not a replacement for it —
    everything the control plane reads still resolves normally."""
    env = layered(store, {"PATH": "/usr/bin"})
    assert env["PATH"] == "/usr/bin"
    assert env.get("NOT_SET_ANYWHERE") is None
    with pytest.raises(KeyError):
        env["NOT_SET_ANYWHERE"]


# -- what the app renders ---------------------------------------------------


def test_describe_says_where_each_value_came_from(store):
    """ "Why is my fleet not using the number I set" is otherwise unanswerable
    from outside, and the answer is usually a deployment variable still in
    play."""
    store.set_setting("FLOTTA_IDLE_AFTER_S", "300")
    by_key = {row["key"]: row for row in describe(store, {"FLOTTA_RECONCILE_INTERVAL_S": "10"})}

    assert by_key["FLOTTA_IDLE_AFTER_S"]["value"] == "300"
    assert by_key["FLOTTA_IDLE_AFTER_S"]["source"] == "store"
    assert by_key["FLOTTA_RECONCILE_INTERVAL_S"]["value"] == "10"
    assert by_key["FLOTTA_RECONCILE_INTERVAL_S"]["source"] == "env"


def test_describe_carries_the_catalogue_so_the_app_hardcodes_nothing(store):
    """A setting added to `SETTINGS` should appear in the window without the
    app being rebuilt."""
    rows = describe(store, {})
    assert {row["key"] for row in rows} == set(BY_KEY)
    for row in rows:
        assert row["label"] and row["help"] and row["kind"]


# -- validation -------------------------------------------------------------


def test_a_value_that_cannot_be_parsed_is_refused_before_it_is_stored():
    """Stored once, it breaks every read afterwards — and for the sweep
    interval that means at control-plane startup, where it reads as a crash
    loop rather than a bad number."""
    with pytest.raises(ValueError):
        validate("FLOTTA_IDLE_AFTER_S", "half an hour")
    with pytest.raises(ValueError):
        validate("FLOTTA_IDLE_AFTER_S", "-1")


@pytest.mark.parametrize("bad", ["inf", "-inf", "nan", "Infinity", "NaN"])
def test_a_number_that_is_not_a_real_number_is_refused(bad):
    """`float("inf")` parses and is not `< 0`, so it would store.

    As the sweep interval that is `await sleep(inf)` — the loop never ticks
    again, and clearing the field afterwards cannot wake a sleep that never
    ends. As a cost rate it fails `resolve_cost_rate`'s own finiteness check
    and takes down a sweep. `nan` compares false against everything and
    silently becomes whatever floor it meets.
    """
    with pytest.raises(ValueError, match="real number"):
        validate("FLOTTA_IDLE_AFTER_S", bad)
    with pytest.raises(ValueError, match="real number"):
        validate("FLOTTA_RECONCILE_INTERVAL_S", bad)


def test_several_settings_are_applied_together(store):
    """`set_settings` is one transaction, so a database failure partway cannot
    leave the fleet configured with a prefix of what was asked for."""
    store.set_settings({"FLOTTA_IDLE_AFTER_S": "300", "FLOTTA_RECONCILE_INTERVAL_S": "10"})
    assert store.all_settings() == {
        "FLOTTA_IDLE_AFTER_S": "300",
        "FLOTTA_RECONCILE_INTERVAL_S": "10",
    }

    # An empty value in the same batch clears that one and leaves the other.
    store.set_settings({"FLOTTA_IDLE_AFTER_S": "", "FLOTTA_RECONCILE_INTERVAL_S": "20"})
    assert store.all_settings() == {"FLOTTA_RECONCILE_INTERVAL_S": "20"}


def test_a_good_value_comes_back_clean():
    assert validate("FLOTTA_IDLE_AFTER_S", "  300 ") == "300"
    assert validate("FLOTTA_RECONCILE_INTERVAL_S", "0.5") == "0.5"
    assert validate("FLOTTA_IDLE_AFTER_S", "0") == "0"  # disabling is legal


def test_an_empty_value_is_a_clear_not_a_refusal():
    assert validate("FLOTTA_IDLE_AFTER_S", "") == ""
    assert validate("FLOTTA_IDLE_AFTER_S", "   ") == ""


def test_a_setting_that_is_only_shown_cannot_be_written():
    """The endpoint decides where the fleet's API key is sent. Editable, it
    would turn `fleet:write` into a way to have that key delivered elsewhere."""
    with pytest.raises(UnknownSettingError, match="shown but not settable"):
        validate("FLOTTA_MODEL_BASE_URL", "https://attacker.example/v1")


def test_the_model_is_validated_like_every_other_model_id():
    assert validate("FLOTTA_MODEL", "  anthropic/claude-sonnet-4.5 ") == (
        "anthropic/claude-sonnet-4.5"
    )
    with pytest.raises(ValueError, match="not a model id"):
        validate("FLOTTA_MODEL", "claude sonnet")


def test_clearing_the_model_is_allowed_because_empty_means_no_override():
    assert validate("FLOTTA_MODEL", "  ") == ""


def test_the_catalogue_says_which_entries_the_app_may_edit(store):
    entries = {e["key"]: e for e in describe(store)}
    assert entries["FLOTTA_MODEL"]["editable"] is True
    assert entries["FLOTTA_MODEL_BASE_URL"]["editable"] is False


def test_a_model_set_in_the_app_is_what_a_new_agent_is_created_with(store, monkeypatch):
    """The wiring the catalogue test exists to make somebody check."""
    from flotta.provision import fleet_secrets

    monkeypatch.setenv("FLOTTA_MODEL", "z-ai/glm-5.2")
    monkeypatch.setenv("FLOTTA_MODEL_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("FLOTTA_API_KEY", "sk-abc")
    store.set_setting("FLOTTA_MODEL", "anthropic/claude-sonnet-4.5")

    secrets, _ = fleet_secrets(layered(store), box_id="b-1")
    assert secrets["FLOTTA_MODEL"] == "anthropic/claude-sonnet-4.5"


def _rate_setting(store, env=None):
    return next(s for s in describe(store, env or {}) if s["key"] == "FLOTTA_EUR_PER_USD")


def test_the_fetched_rate_is_shown_and_not_put_in_the_field(store):
    """In the field, saving the form would turn it into an override that never moves."""
    store.record_eur_rate(EurRate(Decimal("0.891583"), "2026-11-02", "ecb"))
    setting = _rate_setting(store)
    assert setting["value"] == ""
    assert "0.891583" in setting["help"]
    assert "2026-11-02" in setting["help"]


def test_with_no_rate_fetched_it_says_so(store):
    assert "None has been fetched" in _rate_setting(store)["help"]


def test_only_the_rate_setting_mentions_a_fetched_rate(store):
    store.record_eur_rate(EurRate(Decimal("0.891583"), "2026-11-02", "ecb"))
    others = [s for s in describe(store, {}) if s["key"] != "FLOTTA_EUR_PER_USD"]
    assert not [s["key"] for s in others if "0.891583" in s["help"]]
