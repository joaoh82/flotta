"""What an agency is emailed about, as its owners chose it (FLOTTA-300).

## The gap

On 2026-12-02 a client's agent opened a pull request and told the client it was
ready for the agency to approve. Nothing emailed the agency: approvals and
screen handoffs were emailed, each with its own fixed rules, and a pull request
waiting for review was only a row on Home. The client waited five days.

## Events

`EVENTS` is the catalogue. Each one is emailed by a sweep that claims what it
tells before sending, as `flotta.approval_mail` does:

- `approval.waiting`: an agent's run asks for an OK (`flotta.approval_mail`).
- `handoff.open`: an agent needs a person on its screen (`flotta.handoffs`).
- `pull_request.waiting`: an agent's pull request is open, ready and
  unreviewed past `PULL_GRACE_S` (here). Once per pull request.
- `request.waiting`: work a client asked for waits on the agency's decision
  past `REQUEST_GRACE_S` (here). Once per request.
- `artifact.waiting`: something an agent published for approval is undecided
  past `ARTIFACT_GRACE_S` (here). Once per artifact.

Budget alerts are not here: their email address and webhook live on the
budgets page and go through `flotta.alerts`'s own queue. The settings page
points at it.

## Settings

An owner chooses, per event and channel, whether it is sent and to whom of
the agency: `agency` (owners and members) or `owners`. No stored choice is the
event's default, which is what was sent before this existed, and on for the
new events, so an agency that never opens the page still hears about a pull
request. A client's people are told only what they were told before (an
approval, a handoff, where the agency lets them answer or drive): the audience
narrows the agency's side only.

An event that is off is claimed and not sent, so it stays told: turning it on
again covers what happens from then, not everything that waited meanwhile.

## Channels

`CHANNELS` holds `email` alone. A setting is keyed by channel so that a second
one (Slack, a signed webhook, `flotta.alerts`'s signing and address guard) is a
new kind of row and a new sender, not a new shape. Whoever builds it should
move the sweeps onto one delivery queue then, as `alert_deliveries` is for
budgets; with one channel that move is all risk and no gain.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from flotta.mail import Mailer, Message, esc, layout, paragraph, quote
from flotta.store import Artifact, FleetStore, PullRequest, WorkRequest

_log = logging.getLogger(__name__)

#: How long an agent's pull request waits before the agency is emailed: an
#: agency person watching the conversation reviews it well inside this.
PULL_GRACE_S = 10 * 60
#: How long a request waits on the agency's decision before it is emailed.
REQUEST_GRACE_S = 60
#: How long something published for approval waits before the agency is emailed:
#: the client reading the conversation often answers it inside this.
ARTIFACT_GRACE_S = 10 * 60
#: How often to look.
SWEEP_S = 30.0

CHANNELS: tuple[str, ...] = ("email",)
#: Who of the agency is told: owners and members, or owners alone.
AUDIENCES: tuple[str, ...] = ("agency", "owners")
_ROLES = {"agency": frozenset({"owner", "member"}), "owners": frozenset({"owner"})}


def _after(seconds: int) -> str:
    """`600` as `10 minutes`, `60` as `a minute`: a delay as the page says it."""
    minutes = max(1, round(seconds / 60))
    return "a minute" if minutes == 1 else f"{minutes} minutes"


@dataclass(frozen=True, slots=True)
class Event:
    key: str
    title: str
    description: str
    #: Who else hears it, besides the agency's audience, in words for the page.
    also: str | None = None
    enabled: bool = True
    audience: str = "agency"


EVENTS: tuple[Event, ...] = (
    Event(
        "pull_request.waiting",
        "A pull request is waiting for review",
        "An agent opened a pull request and nobody has reviewed it after "
        f"{_after(PULL_GRACE_S)}. Once per pull request.",
    ),
    Event(
        "request.waiting",
        "A request is waiting for your decision",
        "A client asked an agent for work bigger than it may start on its own, "
        f"and nobody has approved or declined it after {_after(REQUEST_GRACE_S)}. "
        "Once per request.",
    ),
    Event(
        "artifact.waiting",
        "Something an agent made is waiting for approval",
        "An agent published a picture, a page or a file and asked for an OK, and nobody has "
        f"approved it or asked for changes after {_after(ARTIFACT_GRACE_S)}. Once for each.",
    ),
    Event(
        "approval.waiting",
        "An agent is waiting for your OK",
        "An agent's run asks before it acts, and nobody has answered after a minute.",
        also="A client's people too, on an agent whose approvals they may answer.",
    ),
    Event(
        "handoff.open",
        "An agent needs a person on its screen",
        "An agent hit a sign-in, a code or a payment it can't do itself. "
        "At most one email per agent in 20 minutes.",
        also="A client's people too, on an agent whose screen they may drive.",
    ),
)
EVENT_KEYS = frozenset(e.key for e in EVENTS)
_BY_KEY = {e.key: e for e in EVENTS}


@dataclass(frozen=True, slots=True)
class Choice:
    enabled: bool
    audience: str
    #: An owner chose it, rather than it being the event's default.
    stored: bool


def choice(store: FleetStore, org: str, event: str, channel: str = "email") -> Choice:
    """What `org` wants done for `event` on `channel`: its owners' choice, else the default."""
    found = store.notification_setting(org, event, channel)
    if found is not None:
        return Choice(found.enabled, found.audience, True)
    default = _BY_KEY[event]
    return Choice(default.enabled, default.audience, False)


def view(store: FleetStore, org: str) -> dict[str, Any]:
    """The settings as the API says them: every event, on every channel."""
    events = []
    for event in EVENTS:
        channels = {}
        for channel in CHANNELS:
            c = choice(store, org, event.key, channel)
            channels[channel] = {
                "enabled": c.enabled,
                "audience": c.audience,
                "default": not c.stored,
            }
        events.append(
            {
                "event": event.key,
                "title": event.title,
                "description": event.description,
                "also": event.also,
                "default": {"enabled": event.enabled, "audience": event.audience},
                "channels": channels,
            }
        )
    return {"channels": list(CHANNELS), "audiences": list(AUDIENCES), "events": events}


class SettingRefused(ValueError):
    """A change names an event, channel or audience that does not exist."""


def apply(store: FleetStore, org: str, body: Any, *, by: str | None) -> None:
    """Record `{"events": {<event>: {<channel>: {"enabled"?, "audience"?}}}}`.

    Only what is named changes. Everything is checked before anything is written.
    """
    if not isinstance(body, dict) or set(body) - {"events"}:
        raise SettingRefused('the body is {"events": {...}}')
    events = body.get("events")
    if not isinstance(events, dict):
        raise SettingRefused("events is an object keyed by event")
    changes: list[tuple[str, str, bool, str]] = []
    for event, channels in events.items():
        if event not in EVENT_KEYS:
            raise SettingRefused(f"no event {event!r}")
        if not isinstance(channels, dict):
            raise SettingRefused(f"{event} is an object keyed by channel")
        for channel, wanted in channels.items():
            if channel not in CHANNELS:
                raise SettingRefused(f"no channel {channel!r}")
            if not isinstance(wanted, dict) or set(wanted) - {"enabled", "audience"}:
                raise SettingRefused(f"{event} on {channel} takes enabled and audience")
            current = choice(store, org, event, channel)
            enabled = wanted.get("enabled", current.enabled)
            audience = wanted.get("audience", current.audience)
            if not isinstance(enabled, bool):
                raise SettingRefused("enabled is true or false")
            if audience not in AUDIENCES:
                raise SettingRefused(f"audience is one of {', '.join(AUDIENCES)}")
            changes.append((event, channel, enabled, audience))
    store.set_notification_settings(org, changes, by=by)


def agency_emails(store: FleetStore, org: str, audience: str) -> list[str]:
    """The addresses of `org`'s people in `audience`, each once, none disabled."""
    roles = _ROLES[audience]
    seen: set[str] = set()
    out: list[str] = []
    for membership in store.members_of(org):
        if membership.role not in roles or membership.client is not None:
            continue
        user = store.get_user(membership.user_id)
        if user is None or user.disabled_at or not user.email:
            continue
        if user.email.lower() not in seen:
            seen.add(user.email.lower())
            out.append(user.email)
    return out


def agency_roles(audience: str) -> frozenset[str]:
    """The agency's roles `audience` names, for the sweeps that pick people themselves."""
    return _ROLES[audience]


# -- the emails --------------------------------------------------------------


def _names(store: FleetStore, box_id: str, org: str, client: str) -> tuple[str, str]:
    meta = store.meta_for_box(box_id)
    box = store.get_box(box_id)
    agent = (meta.display_name if meta else None) or (box.name if box else box_id)
    found = store.get_client(org, client)
    return agent, found.name if found else client


_FOOTER = (
    "Your agency's owners choose what Flotta emails about, and to whom, on the Notifications page."
)


def pull_message(
    to: str, pr: PullRequest, *, agent: str, client_name: str, app_url: str
) -> Message:
    """The email telling `to` that an agent's pull request is waiting for review."""
    link = f"{app_url.rstrip('/')}/pull-requests"
    subject = f"{agent} opened a pull request for {client_name}: {pr.title}"
    first = f"{agent} opened a pull request for {client_name}, and nobody has reviewed it yet."
    where = f"{pr.repo}#{pr.number}"
    if pr.head_ref and pr.base_ref:
        where += f", {pr.head_ref} into {pr.base_ref}"
    text = "\n\n".join(
        [
            first,
            pr.title,
            where,
            f"Review it on GitHub: {pr.url}",
            f"Or merge it from Flotta: {link}",
            _FOOTER,
        ]
    )
    page = layout(
        title=subject,
        eyebrow="Waiting for review",
        heading=f"{agent} is waiting for a review",
        preheader=first,
        body=[
            paragraph(esc(first)),
            quote(f"<strong>{esc(pr.title)}</strong><br>{esc(where)}"),
            paragraph(f'Review it on GitHub: <a href="{esc(pr.url)}">{esc(pr.url)}</a>'),
        ],
        action=("Open pull requests", link),
        note="You can merge it from Flotta, or review it on GitHub.",
        footer=_FOOTER,
    )
    return Message(to=to, subject=subject, text=text, html=page, link=link, kind="pull_request")


def request_message(
    to: str, request: WorkRequest, *, agent: str, client_name: str, app_url: str
) -> Message:
    """The email telling `to` that a client's request waits on the agency's decision."""
    link = f"{app_url.rstrip('/')}/requests"
    subject = f"{client_name} asked {agent} for work that needs your OK"
    first = f"{client_name} asked {agent} for something it may not start on its own."
    lines = [first, f"What they asked: {request.title}"]
    if request.why:
        lines.append(f"Why it waits: {request.why}")
    lines.append(f"Approve or decline it: {link}")
    text = "\n\n".join([*lines, _FOOTER])
    body = [paragraph(esc(first)), quote(esc(request.title))]
    if request.why:
        body.append(paragraph(f"Why it waits: {esc(request.why)}"))
    page = layout(
        title=subject,
        eyebrow="Needs your decision",
        heading=subject,
        preheader=first,
        body=body,
        action=("Approve or decline", link),
        note="It is on the Requests page.",
        footer=_FOOTER,
    )
    return Message(to=to, subject=subject, text=text, html=page, link=link, kind="request")


def artifact_message(
    to: str, artifact: Artifact, *, agent: str, client_name: str, app_url: str
) -> Message:
    """The email telling `to` that something an agent published waits for an OK."""
    from flotta.artifacts import url_of

    link = url_of(artifact.id, app_url)
    subject = f"{agent} is waiting for approval: {artifact.title}"
    first = f"{agent}, {client_name}'s agent, published something and asked for an OK."
    text = "\n\n".join([first, artifact.title, f"Look at it and answer: {link}", _FOOTER])
    page = layout(
        title=subject,
        eyebrow="Waiting for approval",
        heading=f"{agent} is waiting for an approval",
        preheader=first,
        body=[paragraph(esc(first)), quote(esc(artifact.title))],
        action=("Look at it", link),
        note=f"{client_name}'s people may answer it too, if they can see it.",
        footer=_FOOTER,
    )
    return Message(to=to, subject=subject, text=text, html=page, link=link, kind="artifact")


# -- the sweeps --------------------------------------------------------------


def _tell(
    store: FleetStore,
    *,
    what: str,
    thing_id: str,
    org: str,
    event: str,
    mailer: Mailer,
    build: Callable[[str, str, str], Message],
    names: Callable[[], tuple[str, str]],
    release: Callable[[str], None],
) -> bool:
    """Send one claimed notice to `org`'s audience for `event`. True when somebody was told.

    Everything after the claim is in here, so a failure anywhere (the setting,
    the names, the send) with nobody told releases it for the next sweep. An
    event turned off, or nobody to tell, keeps it.
    """
    sent = 0
    try:
        wanted = choice(store, org, event)
        if not wanted.enabled:
            return False
        agent, client_name = names()
        for email in agency_emails(store, org, wanted.audience):
            mailer(build(email, agent, client_name))
            sent += 1
    except Exception as exc:  # noqa: BLE001 - one can't stop the others
        # The type only: a mailer's message can carry a URL or a key.
        _log.warning("%s %s not emailed: %s", what, thing_id, type(exc).__name__)
        if sent == 0:
            release(thing_id)
    return sent > 0


def notify_pulls(
    store: FleetStore,
    *,
    mailer: Mailer | None,
    app_url: str,
    now: datetime | None = None,
    grace_s: int = PULL_GRACE_S,
) -> int:
    """One sweep: email each agent's pull request waiting past the grace. Returns how many."""
    if mailer is None:
        return 0
    moment = now or datetime.now(UTC)
    told = 0
    for pr in store.pulls_to_notify(older_than=moment - timedelta(seconds=grace_s)):
        if not store.claim_pull_notice(pr.id, now=moment):
            continue
        if _tell(
            store,
            what="pull request",
            thing_id=pr.id,
            org=pr.org,
            event="pull_request.waiting",
            mailer=mailer,
            build=lambda to, agent, client, pr=pr: pull_message(
                to, pr, agent=agent, client_name=client, app_url=app_url
            ),
            names=lambda pr=pr: _names(store, pr.box_id, pr.org, pr.client),
            release=store.release_pull_notice,
        ):
            told += 1
    return told


def notify_requests(
    store: FleetStore,
    *,
    mailer: Mailer | None,
    app_url: str,
    now: datetime | None = None,
    grace_s: int = REQUEST_GRACE_S,
) -> int:
    """One sweep: email each request waiting on the agency past the grace. Returns how many."""
    if mailer is None:
        return 0
    moment = now or datetime.now(UTC)
    told = 0
    for request in store.requests_to_notify(older_than=moment - timedelta(seconds=grace_s)):
        if not store.claim_request_notice(request.id, now=moment):
            continue
        if _tell(
            store,
            what="request",
            thing_id=request.id,
            org=request.org,
            event="request.waiting",
            mailer=mailer,
            build=lambda to, agent, client, r=request: request_message(
                to, r, agent=agent, client_name=client, app_url=app_url
            ),
            names=lambda r=request: _names(store, r.box_id, r.org, r.client),
            release=store.release_request_notice,
        ):
            told += 1
    return told


def notify_artifacts(
    store: FleetStore,
    *,
    mailer: Mailer | None,
    app_url: str,
    now: datetime | None = None,
    grace_s: int = ARTIFACT_GRACE_S,
) -> int:
    """One sweep: email each artifact undecided past the grace. Returns how many."""
    if mailer is None:
        return 0
    moment = now or datetime.now(UTC)
    told = 0
    for artifact in store.artifacts_to_notify(older_than=moment - timedelta(seconds=grace_s)):
        if not store.claim_artifact_notice(artifact.id, now=moment):
            continue
        if _tell(
            store,
            what="artifact",
            thing_id=artifact.id,
            org=artifact.org,
            event="artifact.waiting",
            mailer=mailer,
            build=lambda to, agent, client, a=artifact: artifact_message(
                to, a, agent=agent, client_name=client, app_url=app_url
            ),
            names=lambda a=artifact: _names(store, a.box_id, a.org, a.client),
            release=store.release_artifact_notice,
        ):
            told += 1
    return told


async def run_notification_loop(
    store_factory: Callable[[], FleetStore],
    *,
    mailer: Mailer | None,
    app_url: str,
    interval_s: float = SWEEP_S,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> None:
    """Email what waits on the agency until cancelled. A failed sweep is logged."""

    def sweep() -> None:
        with store_factory() as store:
            notify_pulls(store, mailer=mailer, app_url=app_url)
            notify_requests(store, mailer=mailer, app_url=app_url)
            notify_artifacts(store, mailer=mailer, app_url=app_url)

    while True:
        try:
            await asyncio.to_thread(sweep)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad sweep must not end the loop
            _log.warning("notification sweep failed: %s", type(exc).__name__)
        await sleep(interval_s)
