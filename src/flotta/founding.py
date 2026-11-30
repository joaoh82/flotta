"""Founding Studio, the hidden plan for the first agencies.

EUR 149 a month, the same limits as Studio (5 clients, 1 seat, 15 agents), a
30 day trial whose model use on Flotta's keys is capped at EUR 20 and left off
the invoice, and that price for 12 months from the first paid invoice. The
Stripe Price, the Checkout session and the move onto the regular Studio price
live in the hosted product. What lives here is the cap of five, the trial, and
the note sent 14 days before the price ends.

A founding place is taken when the org is approved, which for a self-serve
agency is when its EUR 0 trial invoice is paid. A pending sign-up and a
declined one do not take a place. A later suspension or close keeps it:
five approved founding orgs is the whole offer.

`GET /public/founding` reports that count as taken, remaining and total.
The marketing site reads it. The number is cached for a few seconds in the
process that serves it. An approval does not read that cache. The read waits
a couple of seconds for the database, and a failure answers 503 rather than
an old count.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

_log = logging.getLogger(__name__)

FOUNDING_PLAN = "founding"
PLAN_INTENTS = frozenset({FOUNDING_PLAN, "studio", "agency"})
INTERVALS = frozenset({"month", "year"})
FOUNDING_INTERVAL = "month"
FOUNDING_CAP = 5
#: How long one process may reuse `GET /public/founding`, in seconds.
#: The sign-up and the approval count under the orgs lock and do not read it.
FOUNDING_SPOTS_CACHE_S = 5
#: How long that read waits for a connection, and again for the count, in
#: seconds. Other routes keep the pool's own timeouts. A failure is not stored.
FOUNDING_SPOTS_DB_TIMEOUT_S = 2
#: Browsers on the marketing site. The web app (app.flotta.dev) is not here.
#: `www` is an alias of the site host. Local stand-ins are http only, any port.
MARKETING_ORIGINS = frozenset(
    {
        "https://flotta.dev",
        "https://www.flotta.dev",
        "https://staging.flotta.dev",
        "https://www.staging.flotta.dev",
    }
)
_LOCAL_SITE_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "site.localhost"})
#: Statuses that hold one of the five places. Pending has not been approved
#: and declined was refused, so neither holds one. Suspended and closed were
#: approved — the trial invoice was paid, or the operator approved them — and
#: keep the place. See `FleetStore._founding_count`.
HELD_STATUSES = ("active", "suspended", "closed")
FOUNDING_LIMITS = {"clients": 5, "seats": 1, "agents": 15}
TRIAL_DAYS = 30
TRIAL_LIMIT_EUR_NANO = 20 * 10**9
LOCK_MONTHS = 12
NOTICE_DAYS = 14
MONTHLY_EUR = Decimal("149")
UTM_MAX = 80

_VISITOR = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class AttributionError(ValueError):
    """A sign-up's plan or campaign fields cannot be stored."""


@dataclass(frozen=True, slots=True)
class Attribution:
    """What the sign-up page passed through from flotta.dev, if anything."""

    plan: str | None = None
    interval: str | None = None
    utm_source: str | None = None
    utm_medium: str | None = None
    utm_campaign: str | None = None
    visitor_id: str | None = None

    @property
    def founding(self) -> bool:
        return self.plan == FOUNDING_PLAN


def _utm(value: object, name: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise AttributionError(f"{name} is text")
    text = value.strip()
    if not text:
        return None
    if len(text) > UTM_MAX or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise AttributionError(f"{name} is at most {UTM_MAX} ordinary characters")
    return text


def _visitor(value: object) -> str | None:
    """The website's anonymous id (`?ph=`), and nothing else.

    It is how a visit and this sign-up become one person. Anything that is not
    that id is dropped rather than stored, so a caller cannot put arbitrary
    text on the org.
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str) or _VISITOR.match(value.strip().lower()) is None:
        raise AttributionError("visitor is the id the website passed along")
    return value.strip().lower()


def parse_attribution(body: dict) -> Attribution:
    """The optional plan and campaign fields on `POST /api/auth/sign-up`.

    Absent fields are no plan and no campaign. Founding Studio is monthly.
    """
    plan = body.get("plan")
    interval = body.get("interval")
    if plan is None or plan == "":
        if interval not in (None, ""):
            raise AttributionError("name the plan this interval is for")
        chosen: str | None = None
        every: str | None = None
    else:
        if not isinstance(plan, str) or plan not in PLAN_INTENTS:
            raise AttributionError("plan is founding, studio or agency")
        chosen = plan
        if interval is None or interval == "":
            every = FOUNDING_INTERVAL if chosen == FOUNDING_PLAN else None
        elif not isinstance(interval, str) or interval not in INTERVALS:
            raise AttributionError("interval is month or year")
        elif chosen == FOUNDING_PLAN and interval != FOUNDING_INTERVAL:
            raise AttributionError("Founding Studio is monthly")
        else:
            every = interval
    return Attribution(
        plan=chosen,
        interval=every,
        utm_source=_utm(body.get("utm_source"), "utm_source"),
        utm_medium=_utm(body.get("utm_medium"), "utm_medium"),
        utm_campaign=_utm(body.get("utm_campaign"), "utm_campaign"),
        visitor_id=_visitor(body.get("visitor")),
    )


def parse_amount_eur(value: object) -> str:
    """An invoice amount in euros, as text with no float noise."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise AttributionError("amount_eur is the amount in euros")
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise AttributionError("amount_eur is the amount in euros") from exc
    if not amount.is_finite() or amount < 0:
        raise AttributionError("amount_eur is the amount in euros")
    text = format(amount, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def amount_value(text: str) -> int | str:
    """`text` as a whole number of euros when it is one, so PostHog can sum it."""
    amount = Decimal(text)
    if amount == amount.to_integral_value():
        return int(amount)
    return text


def trial_id(org_id: str) -> str:
    """The id of an org's trial budget. No owner-set budget has this id."""
    return f"trial:{org_id}"


def parse_instant(text: str) -> datetime:
    """A timestamp the store wrote, as an aware UTC datetime."""
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def in_trial(org: object, moment: datetime) -> bool:
    """Whether `moment` falls in `org`'s founding trial, if it has one."""
    plan = getattr(org, "plan", None)
    start_text = getattr(org, "trial_from", None)
    end_text = getattr(org, "trial_until", None)
    if org is None or plan != FOUNDING_PLAN or not start_text or not end_text:
        return False
    return parse_instant(start_text) <= moment.astimezone(UTC) < parse_instant(end_text)


def send_price_notices(
    store: object, *, now: datetime | None = None, mailer: object = None
) -> list[str]:
    """Email each founding owner once, from 14 days before their price ends.

    Returns the org ids told on this call. No mailer tells nobody and leaves
    them due, so the next sweep tries again. A send that fails is not marked.
    """
    from flotta.mail import founding_price_message, resolve_mailer

    moment = now or datetime.now(UTC)
    due = store.founding_notices_due(moment)
    if not due:
        return []
    if mailer is not None:
        sender = mailer
    else:
        keyless = not os.environ.get("FLOTTA_SIGNING_KEY", "").strip()
        sender = resolve_mailer(keyless=keyless)
    if sender is None:
        return []
    told: list[str] = []
    for org in due:
        email = store.owner_email(org.id)
        if not email or not org.price_until:
            continue
        try:
            sender(founding_price_message(email, until=org.price_until, now=moment))
        except Exception:
            _log.warning("could not tell %s their founding price is ending", org.id, exc_info=True)
            continue
        if store.mark_price_notice(org.id, moment):
            told.append(org.id)
    return told


def _monotonic() -> float:
    """The cache clock. Tests replace this, not `time.monotonic`, so a frozen
    clock here does not stall a SQLite lock retry."""
    return time.monotonic()


def spots(taken: int) -> dict[str, int]:
    """The public body. `remaining` is never negative, and `total` is the cap."""
    return {
        "taken": taken,
        "remaining": max(0, FOUNDING_CAP - taken),
        "total": FOUNDING_CAP,
    }


class SpotsCache:
    """One process's copy of the public count, reused for a few seconds.

    The cap does not read this. A load that raises is not stored, so a failed
    read is tried again on the next request, and an expired count is not
    served in its place. Callers get a copy.
    """

    def __init__(self, ttl_s: float = FOUNDING_SPOTS_CACHE_S) -> None:
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._at = 0.0
        self._body: dict[str, int] | None = None

    def get(self, load: Callable[[], dict[str, int]]) -> dict[str, int]:
        now = _monotonic()
        with self._lock:
            if self._body is not None and now - self._at < self.ttl_s:
                return dict(self._body)
            body = dict(load())
            self._body = dict(body)
            self._at = now
            return dict(body)


def marketing_origin(origin: object) -> str | None:
    """The `Origin` to echo, or None when that page may not read the count.

    Production and staging marketing hosts, over https, and the local site
    over http on any port. The value returned is the origin the browser sent,
    with surrounding whitespace removed, so it matches the request. A control
    character, a path, or another host is refused, which is also what keeps a
    crafted origin from injecting a response header.
    """
    if not isinstance(origin, str):
        return None
    text = origin.strip()
    if not text or not text.isascii():
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        return None
    parts = urlsplit(text)
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.path:
        return None
    host = parts.hostname
    if host is None:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if parts.scheme == "https" and port in (None, 443):
        if f"https://{host}" in MARKETING_ORIGINS:
            return text
        return None
    if parts.scheme == "http" and host in _LOCAL_SITE_HOSTS:
        return text
    return None


def _request_header(scope: dict[str, Any], name: bytes) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() != name:
            continue
        try:
            return value.decode("ascii")
        except UnicodeDecodeError:
            return None
    return None


def _founding_path(path: object) -> bool:
    return isinstance(path, str) and path.rstrip("/") == "/public/founding"


def _ensure_vary(headers: list[tuple[bytes, bytes]]) -> None:
    for index, (key, value) in enumerate(headers):
        if key.lower() != b"vary":
            continue
        parts = [part.strip().lower() for part in value.split(b",")]
        if b"origin" not in parts:
            headers[index] = (key, value + b", Origin")
        return
    headers.append((b"vary", b"Origin"))


class FoundingCors:
    """CORS for `GET /public/founding`, and for no other route.

    A browser on the marketing site may read the count. Every other path is
    untouched, and a request that is not GET or HEAD gets no allow-origin
    header. OPTIONS answers here, with GET as the only allowed method.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or not _founding_path(scope.get("path")):
            await self.app(scope, receive, send)
            return
        echoed = marketing_origin(_request_header(scope, b"origin"))
        if scope.get("method") == "OPTIONS":
            await _preflight(send, echoed)
            return
        if scope.get("method") not in {"GET", "HEAD"}:
            await self.app(scope, receive, send)
            return

        async def send_with_cors(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                _ensure_vary(headers)
                if echoed is not None:
                    headers.append((b"access-control-allow-origin", echoed.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_cors)


async def _preflight(send: Any, echoed: str | None) -> None:
    headers = [
        (b"access-control-allow-methods", b"GET"),
        (b"access-control-allow-headers", b"Accept, Content-Type"),
        (b"access-control-max-age", b"600"),
        (b"vary", b"Origin"),
        (b"content-length", b"0"),
    ]
    if echoed is not None:
        headers.append((b"access-control-allow-origin", echoed.encode("ascii")))
    await send({"type": "http.response.start", "status": 204, "headers": headers})
    await send({"type": "http.response.body", "body": b""})
