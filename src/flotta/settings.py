"""Fleet settings a person can change, and where they win over the environment.

**Flotta is used through an app, not a terminal** (the desktop app then, the
web app since D17). How long an agent stays awake, how
often the loop sweeps, what a container-second costs — all of it was a process
environment variable, which means it could only be changed by whoever deploys
the control plane, with a restart. That is the wrong owner and the wrong place
for anything the product is meant to be configured with.

So: a stored value wins over the environment, the environment remains the
fallback, and nothing that already works stops working.

## Why the keys are environment-variable names

Because it makes the precedence *mechanical*. Every consumer already reads
`env.get("FLOTTA_IDLE_AFTER_S")` and takes an injectable mapping; handing them
`layered(store)` makes them store-aware without changing a line of their logic
or reimplementing a fallback chain six times. What a person sees in the app is
`Setting.label`; this name never reaches a screen.

## Why there is an allowlist

`layered` shadows environment lookups. Without `SETTINGS` bounding what may be
written, this table would be a way to override **any** variable the control
plane reads — `FLOTTA_SIGNING_KEY`, `FLOTTA_GITHUB_TOKEN`, `FLOTTA_BOX_PASSWORD`
— through an authenticated HTTP call. That is not a hypothetical; it is the
obvious consequence of a generic key/value settings endpoint, and the allowlist
is the whole defence.

The rule the catalogue encodes: **configuration is settable, credentials are
not.** A credential reaches the control plane the way it always has, and the
app can never read one back — which is the property that made this a desktop
app rather than a web page.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

Kind = Literal["seconds", "int", "money", "text"]

#: Names that must never appear in the catalogue. See `Setting.__post_init__`.
_CREDENTIAL_WORDS = ("KEY", "TOKEN", "PASSWORD", "SECRET", "CREDENTIAL")


@dataclass(frozen=True)
class Setting:
    """One thing a person may change, and enough to render it without guessing."""

    #: The environment variable this overrides, and its key in the store.
    key: str
    #: What the app calls it. The key is an implementation detail; this is not.
    label: str
    #: One sentence of why you would touch it, shown under the field.
    help: str
    kind: Kind
    #: What happens with nothing stored and nothing in the environment. Rendered
    #: as the placeholder, so an empty field is never a mystery.
    default: str
    #: Whether the app may change it. `False` is shown and refused on write —
    #: for a value a person needs to *see* but that cannot safely be set over
    #: the API. The endpoint is the case: it decides where the fleet's key is
    #: sent, so an editable one would turn `fleet:write` into a way to have
    #: that key delivered to a host of the caller's choosing.
    editable: bool = True

    def __post_init__(self) -> None:
        """Refuse to catalogue anything that looks like a credential.

        There is a test that asserts this too, and a test is the wrong place
        for it on its own: `layered` shadows environment lookups and the API
        writes whatever the catalogue admits, so one careless entry arms both
        at once. Raising here means the module will not import — the failure
        cannot be skipped, and it happens at the point of the mistake.
        """
        if any(word in self.key.upper() for word in _CREDENTIAL_WORDS):
            raise ValueError(
                f"{self.key!r} looks like a credential. Fleet settings are "
                "configuration only: `layered` shadows the environment for "
                "anything catalogued here, so admitting a secret would let it "
                "be overridden over HTTP."
            )


#: What a self-serve approval's starting cap is when nothing says otherwise
#: (FLOTTA-185), in euros. Also what a value that is not more than zero falls
#: back to: a billing approval is never uncapped.
STARTING_CAP_EUR_DEFAULT = "50"

#: What a self-serve org may owe in model spend between invoices when nothing
#: says otherwise (FLOTTA-241), in euros. Also what a value that is not more
#: than zero falls back to: the default is never "no ceiling".
SPEND_CEILING_EUR_DEFAULT = "500"
#: Euros of the Architect's model calls an agency may use in a calendar month
#: (FLOTTA-250). The fleet pays for them, so this is what one agency's
#: Architect can cost its operator at most, give or take a call in flight.
ARCHITECT_MONTHLY_EUR_DEFAULT = "10"
#: What grouping one org's clients' asks into topics may cost in a month (FLOTTA-283).
TOPICS_MONTHLY_EUR_DEFAULT = "2"
KNOWLEDGE_MONTHLY_EUR_DEFAULT = "2"

#: The platform's switch for automatic updates (FLOTTA-320): `on` or `off`.
AUTO_UPDATE_KEY = "FLOTTA_AUTO_UPDATE"


def auto_update_on(values: Mapping[str, str]) -> bool:
    """Whether the platform keeps agents up to date by itself."""
    return (values.get(AUTO_UPDATE_KEY) or "").strip().lower() in ("on", "true", "1", "yes")


#: Every setting the fleet exposes. Adding one here is what makes it settable —
#: there is deliberately no way to write a key that is not in this list.
SETTINGS: tuple[Setting, ...] = (
    Setting(
        key="FLOTTA_AUTO_UPDATE",
        label="Automatic updates",
        help=(
            "on keeps every agent up to date by itself: Flotta's updates and new Hermes "
            "releases, each tried on staging first, applied only while the agent sleeps, "
            "checked, and moved back if the check fails. An agent's own setting wins over "
            "this one. off (the default) leaves updates to the Update buttons."
        ),
        kind="text",
        default="off",
    ),
    Setting(
        key="FLOTTA_IDLE_AFTER_S",
        label="Sleep agents after",
        help=(
            "Seconds of quiet before an agent suspends itself. It keeps its "
            "disk and its memory and wakes when addressed. 0 disables sleeping, "
            "which means paying for CPU nobody is using."
        ),
        kind="seconds",
        default="1800",
    ),
    Setting(
        key="FLOTTA_RECONCILE_INTERVAL_S",
        label="Sweep every",
        help=(
            "How often the control plane reconciles the fleet: closing stranded "
            "provisions, correcting rows that disagree with the substrate, and "
            "sleeping idle agents."
        ),
        kind="seconds",
        default="60",
    ),
    Setting(
        key="FLOTTA_MACHINE_PRICES",
        label="Machine prices",
        help=(
            "US dollars for 30 days of a machine, for sizes Fly's published prices "
            "here don't cover or that you pay differently for, as "
            "shared-1x-1024=6.96, shared-1x-512=3.83. Used for machine time from "
            "now on. A size with no price stops any budget covering it."
        ),
        kind="text",
        default="",
    ),
    Setting(
        key="FLOTTA_VOLUME_USD_GB_MONTH",
        label="Storage price",
        help="US dollars per GB for 30 days of a volume. Used for storage from now on.",
        kind="money",
        default="0.15",
    ),
    Setting(
        key="FLOTTA_MODEL",
        label="Model for new agents",
        help=(
            "The model an agent is created with, unless it is given its own. "
            "Changing this does not move agents that already exist, including "
            "those on the old default: each one runs what it was given until "
            "its model is changed on its agent page."
        ),
        kind="text",
        default="",
    ),
    Setting(
        key="FLOTTA_MODELS",
        label="Models agents may use",
        help=(
            "The models anyone may give an agent, separated by commas; the "
            "model for new agents is always one of them. Every agent calls its "
            "model with the fleet's key, so this is the fleet's bill: an agency "
            "picks from here, and nothing else is accepted. Empty means only "
            "the model for new agents."
        ),
        kind="text",
        default="",
    ),
    Setting(
        key="FLOTTA_MCP_SERVERS",
        label="MCP servers agencies may use",
        help=(
            "The MCP servers an agency may connect and give its agents, as a JSON "
            "list (`flotta.mcp`). An agency's credential is only ever sent to the "
            "address it was connected for, and an OAuth client secret is set on its "
            "own, never here. Empty means none."
        ),
        kind="text",
        default="",
    ),
    Setting(
        key="FLOTTA_MODEL_BASE_URL",
        label="Provider endpoint",
        help=(
            "Where models are called, and what the fleet's API key is sent to. "
            "Set on the control plane and shown here rather than edited: the "
            "key travels with it, so changing the endpoint from the app would "
            "be a way to have that key delivered somewhere else."
        ),
        kind="text",
        default="",
        editable=False,
    ),
    Setting(
        key="FLOTTA_EUR_PER_USD",
        label="Euros per dollar",
        help=(
            "Set this only to override the rate. Otherwise the gateway fetches the "
            "European Central Bank's rate every day. The rate is stored with each "
            "call, so changing it never changes a call already recorded. Only "
            "reaches agents that call models through the gateway."
        ),
        kind="money",
        default="",
    ),
    Setting(
        key="FLOTTA_STARTING_CAP_EUR",
        label="Starting cap",
        help=(
            "Euros of model spend a month an agency approved by billing may use "
            "until its first renewal is paid, after which billing lifts it. It "
            "bounds what a card that pays once and is then disputed can spend on "
            "the fleet's own model key. Applies to approvals from now on."
        ),
        kind="money",
        default=STARTING_CAP_EUR_DEFAULT,
    ),
    Setting(
        key="FLOTTA_SPEND_CEILING_EUR",
        label="Spend ceiling",
        help=(
            "Euros of model spend on the fleet's own keys a self-serve agency may "
            "run up in one billing period, before its agents pause until the "
            "period renews. It bounds what an invoice that is never paid costs. "
            "Given once to each paying agency that has none; raise or remove it "
            "per agency in HQ."
        ),
        kind="money",
        default=SPEND_CEILING_EUR_DEFAULT,
    ),
    Setting(
        key="FLOTTA_ARCHITECT_MODEL",
        label="The Architect's model",
        help=(
            "The model the Architect answers with: the assistant an agency's "
            "people ask about their account. It needs one that calls tools well. "
            "Empty uses the model for new agents. The fleet pays for these calls, "
            "not the agency."
        ),
        kind="text",
        default="",
    ),
    Setting(
        key="FLOTTA_ARCHITECT_MONTHLY_EUR",
        label="The Architect's monthly allowance",
        help=(
            "Euros of the Architect's model calls each agency may use in a "
            "calendar month, on the fleet's own model key. An agency that has "
            "used it is told so and the Architect answers again next month. It "
            "is not billed to the agency and counts against none of its budgets."
        ),
        kind="money",
        default=ARCHITECT_MONTHLY_EUR_DEFAULT,
    ),
    Setting(
        key="FLOTTA_TOPICS_MONTHLY_EUR",
        label='"What people ask": monthly allowance',
        help=(
            'Euros of model calls each agency\'s "What people ask" may use in a '
            "calendar month: once a day its clients' asks are grouped into topics, "
            "on the fleet's own model key and the Architect's model. An agency "
            "that has used it keeps the topics it has, and its asks are grouped "
            "again next month. It is not billed to the agency."
        ),
        kind="money",
        default=TOPICS_MONTHLY_EUR_DEFAULT,
    ),
    Setting(
        key="FLOTTA_KNOWLEDGE_MONTHLY_EUR",
        label="Knowledge base: monthly allowance",
        help=(
            "Euros of embedding calls each agency's knowledge bases may use in a "
            "calendar month, on the fleet's own model key: reading what it "
            "uploads and the sites it adds, and every search. Past it, new "
            "knowledge waits for next month and search uses words alone. It is "
            "not billed to the agency."
        ),
        kind="money",
        default=KNOWLEDGE_MONTHLY_EUR_DEFAULT,
    ),
    Setting(
        key="FLOTTA_CLOSED_RETENTION_DAYS",
        label="Keep closed accounts for",
        help=(
            "Days a closed agency's records are kept before they are deleted for "
            "good: its people, clients, usage, runs and events. Its agents are "
            "destroyed when it closes. Until then the operator can reopen it."
        ),
        kind="int",
        default="30",
    ),
    Setting(
        key="FLOTTA_FLY_VOLUME_GB",
        label="Disk per agent",
        help=(
            "Gigabytes of durable disk a new agent gets for its memory. Applies "
            "to agents created from now on — a volume cannot be resized after "
            "the fact, so this never changes an agent that already exists."
        ),
        kind="int",
        default="1",
    ),
    Setting(
        key="FLOTTA_FLY_REGION",
        label="Region for new agents",
        help=(
            "Where new agents are created, as a Fly region code — ams, iad, lhr. "
            "Left blank one is detected at provision time. Existing agents stay "
            "where they are."
        ),
        kind="text",
        default="",
    ),
    Setting(
        key="FLOTTA_WORKDIR",
        label="Projects folder",
        help=(
            "Where a new agent clones repositories. On the machine's disk, not "
            "its memory volume — a node_modules on /data would fill the volume "
            "and take the agent's memory with it. Lost when the agent is "
            "updated (the image replaces that disk); the agent is told to "
            "re-clone if the folder is empty. Applies to agents created from "
            "now on."
        ),
        kind="text",
        default="/workspace",
    ),
)

# Deliberately **not** catalogued yet, and both for the same reason:
# `FLOTTA_MAX_CONCURRENT` and `FLOTTA_COST_PER_SECOND`.
#
# **Nothing in production creates a task.** The only `create_task(` calls in
# this package are `asyncio.create_task`; the producer arrives with the
# workspace tier (M6). So the concurrency cap gates nothing and the cost rate
# prices nothing — verified against the live fleet, which holds five agents and
# zero tasks.
#
# A field that changes nothing is the same class of lie FLOTTA-29 spent a
# milestone removing from this app, and it would be a strange one to reintroduce
# in the change whose whole premise is that the window tells the truth.
#
# `FLOTTA_FLY_VOLUME_GB` was in the same category until FLOTTA-42, and is the
# sharper version of the lesson: it was not merely unread,
# it was *printed back* by `just fly-whoami` as though it were in effect, while
# every agent got `BoxSpec`'s default of 1 GB. Config that reports itself as
# working is worse than config nobody reads. It is catalogued now because the
# fix made it real, not the other way round.
#
# The two are not equally far away, which is worth knowing when they come back:
# `resolve_cost_rate` is already called by `watch_task` and `reconcile`, so the
# rate starts working the moment tasks exist. `resolve_max_concurrent` has no
# caller at all and needs the gate built. Add each here in the change that gives
# it something to do.
#
BY_KEY: dict[str, Setting] = {s.key: s for s in SETTINGS}


class UnknownSettingError(ValueError):
    """Raised for a key that is not in the catalogue.

    Its own type because the API answers it with a 422 rather than a 500, and
    because "you may not set that" is a different sentence from "that value is
    not a number".
    """


def validate(key: str, value: str) -> str:
    """A setting's value, cleaned, or a refusal explaining why it cannot be one.

    Checked here rather than only where it is consumed, because a value that
    cannot be parsed is stored *once* and then breaks the fleet on every read
    afterwards — including, for the sweep interval, at control-plane startup,
    where the failure looks like a crash loop rather than a bad number.
    """
    setting = BY_KEY.get(key)
    if setting is None:
        raise UnknownSettingError(
            f"{key!r} is not a fleet setting. Settable: {', '.join(sorted(BY_KEY))}"
        )

    if not setting.editable:
        # Refused here rather than only in the route, for the reason the
        # credential guard is in `__post_init__`: the store and the API are two
        # doors to the same table, and a check on one of them is a check.
        raise UnknownSettingError(
            f"{setting.label} is shown but not settable here. It is configured "
            f"where the control plane runs ({key})."
        )

    text = (value or "").strip()
    if not text:
        # Empty means "no override" everywhere, which is how a field is
        # cleared. `clear_setting` is what the caller should reach for, but a
        # blank submitted from a form has to mean the same thing.
        return ""

    if setting.kind in ("seconds", "money"):
        try:
            number = float(text)
        except ValueError as exc:
            raise ValueError(f"{setting.label} must be a number, got {text!r}") from exc
        # `float("inf")` and `float("nan")` parse, and neither is `< 0`.
        # Stored as the sweep interval, `inf` becomes `await sleep(inf)` and the
        # reconcile loop never ticks again — and clearing the field afterwards
        # cannot wake a sleep that never ends, so the fleet stops reconciling
        # until someone restarts the process. `nan` compares false against
        # everything and silently becomes the floor, i.e. a busy loop.
        if not math.isfinite(number):
            raise ValueError(f"{setting.label} must be a real number, got {text!r}")
        if number < 0:
            raise ValueError(f"{setting.label} cannot be negative, got {text!r}")
        if key == "FLOTTA_EUR_PER_USD" and number == 0:
            raise ValueError(f"{setting.label} must be greater than zero, got {text!r}")
    elif key in ("FLOTTA_MODEL", "FLOTTA_ARCHITECT_MODEL"):
        from flotta.inference import InvalidModel, validate_model

        try:
            return validate_model(text)
        except InvalidModel as exc:
            raise ValueError(str(exc)) from exc
    elif key == "FLOTTA_MODELS":
        from flotta.inference import InvalidModel, validate_model

        models: list[str] = []
        for part in text.replace("\n", ",").split(","):
            if not part.strip():
                continue
            try:
                model = validate_model(part)
            except InvalidModel as exc:
                raise ValueError(f"{setting.label}: {exc}") from exc
            if model not in models:
                models.append(model)
        return ", ".join(models)
    elif key == "FLOTTA_MCP_SERVERS":
        from flotta.mcp import McpError, normalized

        try:
            return normalized(text)
        except McpError as exc:
            raise ValueError(f"{setting.label}: {exc}") from exc
    elif key == "FLOTTA_WORKDIR":
        from flotta.workdir import validate_workdir

        try:
            return validate_workdir(text)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
    elif key == AUTO_UPDATE_KEY:
        lowered = text.lower()
        if lowered in ("on", "true", "1", "yes"):
            return "on"
        if lowered in ("off", "false", "0", "no"):
            return "off"
        raise ValueError(f"{setting.label} is on or off, got {text!r}")
    elif setting.kind == "int":
        try:
            number = int(text)
        except ValueError as exc:
            raise ValueError(f"{setting.label} must be a whole number, got {text!r}") from exc
        if number < 0:
            raise ValueError(f"{setting.label} cannot be negative, got {text!r}")
    return text


class _Layered(Mapping[str, str]):
    """The environment, with stored settings in front of it.

    A `Mapping` rather than a merged `dict` so the environment is read at
    lookup time: the control plane is long-running, and a snapshot taken at
    startup would go stale in exactly the situation this exists to serve.

    Only catalogue keys are shadowed. A lookup for anything else — a signing
    key, a provider credential, a Fly token — goes straight to the environment,
    whatever the table happens to contain. That is belt *and* braces: the API
    already refuses to write those keys, and this refuses to read them back
    even if a row appeared some other way.
    """

    def __init__(self, stored: Mapping[str, str], env: Mapping[str, str]) -> None:
        self._stored = {k: v for k, v in stored.items() if k in BY_KEY and v.strip()}
        self._env = env

    def __getitem__(self, key: str) -> str:
        if key in self._stored:
            return self._stored[key]
        return self._env[key]

    def __iter__(self) -> Any:
        seen = set(self._stored)
        yield from self._stored
        for key in self._env:
            if key not in seen:
                yield key

    def __len__(self) -> int:
        return len({*self._stored, *self._env})

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<layered settings: {sorted(self._stored)} over environment>"


def layered(store: Any, env: Mapping[str, str] | None = None) -> Mapping[str, str]:
    """What every consumer should read instead of `os.environ`.

    Pass it as the `env` argument that `resolve_idle_after`, `resolve_cost_rate`
    and `resolve_max_concurrent` already accept, or to `FlyConfig.from_env`.
    """
    return _Layered(store.all_settings(), os.environ if env is None else env)


def _help_now(setting: Setting, store: Any) -> str:
    """A setting's help, plus the fetched rate: in the help rather than the field,
    because a value in the field would be saved back as an override (FLOTTA-111)."""
    if setting.key != "FLOTTA_EUR_PER_USD":
        return setting.help
    fetched = store.fetched_eur_rate()
    if fetched is None:
        return f"{setting.help} None has been fetched yet."
    return f"{setting.help} Latest fetched: {fetched.eur_per_usd}, for {fetched.as_of}."


def describe(store: Any, env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """The catalogue with current values, for the app to render.

    Each entry says where its value came from — `store`, `env` or `default` —
    because "why is my fleet not using the number I set" is otherwise
    unanswerable from the outside, and the answer is usually that a deployment
    variable is still in play.
    """
    source_env = os.environ if env is None else env
    stored = store.all_settings()
    out: list[dict[str, Any]] = []
    for setting in SETTINGS:
        stored_value = (stored.get(setting.key) or "").strip()
        env_value = (source_env.get(setting.key) or "").strip()
        if stored_value:
            value, source = stored_value, "store"
        elif env_value:
            value, source = env_value, "env"
        else:
            value, source = setting.default, "default"
        out.append(
            {
                "key": setting.key,
                "label": setting.label,
                "help": _help_now(setting, store),
                "kind": setting.kind,
                "default": setting.default,
                "value": value,
                "source": source,
                "editable": setting.editable,
            }
        )
    return out


def architect_monthly_eur_nano(store: Any, env: Mapping[str, str] | None = None) -> int:
    """What each org's Architect may cost in a calendar month, in euro nanos
    (FLOTTA-250). Never zero and never missing, like the spend ceiling: an
    allowance of nothing is said by not offering the Architect, not by a zero
    here that reads as "unlimited" to the next person."""
    return _positive_eur_nano(
        layered(store, env).get("FLOTTA_ARCHITECT_MONTHLY_EUR"),
        "FLOTTA_ARCHITECT_MONTHLY_EUR",
        ARCHITECT_MONTHLY_EUR_DEFAULT,
    )


def knowledge_monthly_eur_nano(store: Any, env: Mapping[str, str] | None = None) -> int:
    """What each org's knowledge bases may cost in embeddings in a calendar
    month, in euro nanos (FLOTTA-290). Never zero and never missing."""
    return _positive_eur_nano(
        layered(store, env).get("FLOTTA_KNOWLEDGE_MONTHLY_EUR"),
        "FLOTTA_KNOWLEDGE_MONTHLY_EUR",
        KNOWLEDGE_MONTHLY_EUR_DEFAULT,
    )


def topics_monthly_eur_nano(store: Any, env: Mapping[str, str] | None = None) -> int:
    """What grouping each org's clients' asks into topics may cost in a calendar
    month, in euro nanos (FLOTTA-283). Never zero and never missing, like the
    Architect's: an agency turns "What people ask" off with its own switch."""
    return _positive_eur_nano(
        layered(store, env).get("FLOTTA_TOPICS_MONTHLY_EUR"),
        "FLOTTA_TOPICS_MONTHLY_EUR",
        TOPICS_MONTHLY_EUR_DEFAULT,
    )


def spend_ceiling_eur_nano(store: Any, env: Mapping[str, str] | None = None) -> int:
    """The spend ceiling billing gives a self-serve org, in euro nanos (FLOTTA-241).

    Never zero and never missing, like the starting cap: a value that is unset,
    unreadable or not more than zero is the default, with a warning.
    """
    return _positive_eur_nano(
        layered(store, env).get("FLOTTA_SPEND_CEILING_EUR"),
        "FLOTTA_SPEND_CEILING_EUR",
        SPEND_CEILING_EUR_DEFAULT,
    )


def _positive_eur_nano(raw: Any, key: str, default: str) -> int:
    import logging
    from decimal import Decimal, InvalidOperation

    try:
        euros = Decimal(str(raw or default).strip())
    except InvalidOperation:
        euros = Decimal(0)
    if not euros.is_finite() or euros <= 0:
        logging.getLogger("flotta.settings").warning(
            "%s is %r, which is no limit; using €%s", key, raw, default
        )
        euros = Decimal(default)
    return int(euros * 10**9)


def starting_cap_eur_nano(store: Any, env: Mapping[str, str] | None = None) -> int:
    """The starting cap a self-serve approval gives an org, in euro nanos.

    Never zero and never missing: a value that is unset, unreadable or not more
    than zero is the default, with a warning, because the cap exists so that
    no approval by billing goes out without one (FLOTTA-185).
    """
    import logging
    from decimal import Decimal, InvalidOperation

    raw = layered(store, env).get("FLOTTA_STARTING_CAP_EUR") or STARTING_CAP_EUR_DEFAULT
    try:
        euros = Decimal(str(raw).strip())
    except InvalidOperation:
        euros = Decimal(0)
    if not euros.is_finite() or euros <= 0:
        logging.getLogger("flotta.settings").warning(
            "FLOTTA_STARTING_CAP_EUR is %r, which is no cap; using €%s",
            raw,
            STARTING_CAP_EUR_DEFAULT,
        )
        euros = Decimal(STARTING_CAP_EUR_DEFAULT)
    return int(euros * 10**9)
