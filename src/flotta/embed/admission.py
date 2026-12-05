"""Whether a visitor may open a session, or take one more turn (FLOTTA-288).

Two questions, asked at two moments:

- `gate`: may this embed serve anyone now? Asked when a session is minted,
  and by the embed service (FLOTTA-289) before a turn, from its cache. The
  kill switches are here: an embed turned off, an org that is not active, an
  org over its plan, or a budget that has stopped the agent's model calls.
- `embed_admission`: may this visitor take one more turn in this
  conversation? The caps: the message's length, the visitor's turns this
  hour and the embed's turns today, counted from the store so every instance
  of the embed service sees the same numbers.

A refusal is a `Refusal`: a stable `code` the widget shows its own words for,
an HTTP status, and a `Retry-After` where waiting helps. The codes are part of
the contract with the embed host (FLOTTA-292); do not rename one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from flotta.embed.config import effective_caps, resolve_max_message_chars

#: The codes a visitor's widget may be sent, and the status each goes with.
UNKNOWN_KEY = "unknown_key"
DISABLED = "disabled"
ORIGIN_NOT_ALLOWED = "origin_not_allowed"
PLAN_LIMIT = "plan_limit"
UNAVAILABLE = "unavailable"
RATE_LIMITED = "rate_limited"
VISITOR_CAP = "visitor_cap"
DAILY_CAP = "daily_cap"
MESSAGE_TOO_LONG = "message_too_long"
BAD_REQUEST = "bad_request"
SESSION_EXPIRED = "session_expired"
#: A turn of this conversation is still queued or running (FLOTTA-289).
TURN_IN_PROGRESS = "turn_in_progress"

STATUS: dict[str, int] = {
    UNKNOWN_KEY: 404,
    DISABLED: 403,
    ORIGIN_NOT_ALLOWED: 403,
    PLAN_LIMIT: 402,
    UNAVAILABLE: 503,
    RATE_LIMITED: 429,
    VISITOR_CAP: 429,
    DAILY_CAP: 429,
    MESSAGE_TOO_LONG: 413,
    BAD_REQUEST: 422,
    SESSION_EXPIRED: 401,
    TURN_IN_PROGRESS: 409,
}


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why not, in a word the widget knows, and when to try again if ever."""

    code: str
    detail: str
    retry_after: int | None = None

    @property
    def status(self) -> int:
        return STATUS[self.code]

    def body(self) -> dict[str, Any]:
        found: dict[str, Any] = {"code": self.code, "detail": self.detail}
        if self.retry_after is not None:
            found["retry_after"] = self.retry_after
        return found

    def headers(self) -> dict[str, str]:
        return {"Retry-After": str(self.retry_after)} if self.retry_after is not None else {}


def gate(store: Any, box: Any, embed: Any, *, now: datetime) -> Refusal | None:
    """Why `box`'s embed may serve nobody now, or `None` if it may.

    Each check reads the store, so turning an embed off, an org's suspension
    and a downgraded plan take effect on the next session. A visitor already
    talking keeps their session until it expires (15 minutes).
    """
    from flotta import budgets
    from flotta.store import BOX_TERMINAL

    if embed is None or box.status in BOX_TERMINAL:
        return Refusal(UNKNOWN_KEY, "no embed has this key")
    if not embed.enabled:
        return Refusal(DISABLED, "this embed is turned off")
    org = store.get_org(box.org)
    if org is None or org.status != "active":
        return Refusal(UNAVAILABLE, "this assistant is not available right now")
    if not store.embed_serving(box):
        return Refusal(PLAN_LIMIT, "this embed is paused by its plan")
    if box.status == "paused" or budgets.holding(store, box, now):
        # The agent's budget stops its model calls: a session now would only
        # open a conversation nobody can answer.
        return Refusal(UNAVAILABLE, "this assistant is not available right now")
    return None


def _caps(store: Any, box: Any, env: Mapping[str, str] | None) -> dict[str, Any]:
    org = store.get_org(box.org)
    return effective_caps(org.embed_caps if org is not None else None, env)


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("a moment needs a timezone")
    return moment.astimezone(UTC)


def embed_admission(
    store: Any,
    conversation: Any,
    message: str,
    *,
    now: datetime,
    env: Mapping[str, str] | None = None,
) -> Refusal | None:
    """Why the visitor of `conversation` may not send `message` now, or `None`.

    `visitor_cap` is the org's `visitor_turns_hour`, counted over the last
    hour for this visitor on this embed, across their conversations; waiting
    until the oldest of those turns is an hour old frees one. `daily_cap` is
    `daily_turns` for the embed, counted from midnight UTC, which is when it
    resets. A message longer than `FLOTTA_EMBED_MAX_MESSAGE_CHARS` is refused
    whatever the caps say, and waiting does not help it.
    """
    moment = _utc(now)
    limit = resolve_max_message_chars(env)
    if len(message) > limit:
        return Refusal(MESSAGE_TOO_LONG, f"a message is at most {limit} characters")
    box = store.get_box(conversation.box_id)
    if box is None:
        return Refusal(UNKNOWN_KEY, "no embed has this key")
    caps = _caps(store, box, env)

    hour_ago = moment - timedelta(hours=1)
    used, oldest = store.embed_visitor_turns(box.id, hour_ago, visitor_id=conversation.visitor_id)
    if used >= caps["visitor_turns_hour"]:
        frees = (datetime.fromisoformat(oldest) + timedelta(hours=1) if oldest else moment) - moment
        return Refusal(
            VISITOR_CAP,
            "you have sent as many messages as this assistant takes in an hour",
            retry_after=max(int(frees.total_seconds()) + 1, 1),
        )

    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    used, _ = store.embed_visitor_turns(box.id, midnight)
    if used >= caps["daily_turns"]:
        tomorrow = midnight + timedelta(days=1)
        return Refusal(
            DAILY_CAP,
            "this assistant has answered as many messages as it can today",
            retry_after=max(int((tomorrow - moment).total_seconds()), 1),
        )
    return None
