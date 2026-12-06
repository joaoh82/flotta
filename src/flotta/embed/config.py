"""What an embed may be set to, and the checks that hold it there (FLOTTA-288).

Validated here, once, for the store and both services: the control plane
checks an agency's changes with it and the embed service checks what a host
sends. Nothing in this module reads the store or the network.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

#: Greppable, and says what it is when it turns up in a page's source. The key
#: is an identifier that names an embed, not a secret: anyone can read it off
#: the client's website.
PUBLIC_KEY_PREFIX = "fle_"
#: 128 random bits, as hex.
_PUBLIC_KEY = re.compile(r"^fle_[0-9a-f]{32}$")

#: How many sites one embed may be shown on.
MAX_ORIGINS = 20
#: The starter questions a visitor may tap, at most.
MAX_STARTERS = 4
STARTER_MAX = 140
TITLE_MAX = 60
GREETING_MAX = 600
#: The persona a visitor talks to: as long as an agent's own instructions.
PUBLIC_PROMPT_MAX = 16_000
#: A page address is kept for the agency to see where a conversation began,
#: clipped so a long query string cannot fill the store.
PAGE_URL_MAX = 500
POSITIONS = ("left", "right")
DEFAULT_ACCENT = "#111827"
_ACCENT = re.compile(r"^#[0-9a-fA-F]{6}$")

#: A visitor id is made by the widget, random per browser. Checked only for
#: shape: it names nobody, and a visitor who makes up a new one starts again,
#: which is what clearing storage does anyway.
_VISITOR_ID = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
CONVERSATION_PREFIX = "ec-"
_CONVERSATION_ID = re.compile(r"^ec-[0-9a-f]{24}$")

#: The fields an agency sets, beside `enabled`. `model_override` is stored and
#: not yet settable: nothing reads it until a later ticket.
CONFIG_FIELDS = ("public_prompt", "greeting", "starters", "title", "accent", "position", "badge")

#: What an org's plan caps for its embeds, beside how many it may have
#: (`orgs.max_embeds`). Set by the operator or billing (`PUT
#: /api/orgs/{id}/embed-caps`); a cap not set takes the default below.
CAP_KINDS = (
    "daily_turns",
    "visitor_turns_hour",
    "concurrent_turns",
    "badge_locked",
    "kb_chunks",
    "kb_sources",
    "crawl_pages",
    "kb_file_mb",
    "actions",
    "action_calls_conversation",
    "action_calls_day",
)
DAILY_TURNS_ENV = "FLOTTA_EMBED_DAILY_TURNS"
VISITOR_TURNS_HOUR_ENV = "FLOTTA_EMBED_VISITOR_TURNS_HOUR"
#: A self-hosted fleet's defaults: generous enough to use, small enough that an
#: embed on a busy page cannot run up a bill overnight. The hosted product
#: sets every org's from its plan.
DEFAULT_DAILY_TURNS = 1_000
DEFAULT_VISITOR_TURNS_HOUR = 30
DEFAULT_CONCURRENT_TURNS = 5
#: Actions (FLOTTA-296): how many an embed may have, and how often visitors'
#: turns may call them. The hosted plans set `actions` (Studio 3, Agency 15).
ACTIONS_ENV = "FLOTTA_EMBED_ACTIONS"
ACTION_CALLS_CONVERSATION_ENV = "FLOTTA_EMBED_ACTION_CALLS_CONVERSATION"
ACTION_CALLS_DAY_ENV = "FLOTTA_EMBED_ACTION_CALLS_DAY"
DEFAULT_ACTIONS = 15
DEFAULT_ACTION_CALLS_CONVERSATION = 20
DEFAULT_ACTION_CALLS_DAY = 200
#: The knowledge-base caps are the knowledge base's to default (FLOTTA-290):
#: unset here is "its own default", not "no limit".

RETENTION_ENV = "FLOTTA_EMBED_RETENTION_DAYS"
DEFAULT_RETENTION_DAYS = 90.0

MAX_MESSAGE_CHARS_ENV = "FLOTTA_EMBED_MAX_MESSAGE_CHARS"
DEFAULT_MAX_MESSAGE_CHARS = 2_000

#: So an address hash is never the signature of anything else under the key.
_ADDRESS_DOMAIN = "flotta-embed-address:"


class InvalidEmbed(ValueError):
    """A setting, a site, a visitor id or a cap that cannot be stored. The
    message is for the person who sent it."""


def new_public_key() -> str:
    return PUBLIC_KEY_PREFIX + secrets.token_hex(16)


def is_public_key(raw: Any) -> bool:
    return isinstance(raw, str) and _PUBLIC_KEY.fullmatch(raw) is not None


def new_conversation_id() -> str:
    return CONVERSATION_PREFIX + secrets.token_hex(12)


def is_conversation_id(raw: Any) -> bool:
    return isinstance(raw, str) and _CONVERSATION_ID.fullmatch(raw) is not None


def checked_visitor_id(raw: Any) -> str:
    if not isinstance(raw, str) or _VISITOR_ID.fullmatch(raw) is None:
        raise InvalidEmbed("visitor_id is 16 to 64 letters, digits, '-' or '_'")
    return raw


def clip_page_url(raw: Any) -> str:
    """Where the visitor was, as the host said, clipped. Never trusted for anything."""
    if not isinstance(raw, str):
        return ""
    return raw.strip()[:PAGE_URL_MAX]


# -- sites -----------------------------------------------------------------------

#: The only plain-http sites, for trying an embed on one's own machine.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})
_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$"
)
_DEFAULT_PORTS = {"https": 443, "http": 80}


def normalise_origin(raw: Any) -> str:
    """`raw` as the origin a browser sends: `scheme://host[:port]`, lowercase,
    with the scheme's own port left off. Or `InvalidEmbed`, saying why.

    Exact match only, so a site is its scheme, host and port: no wildcards, no
    path. `https` only, except `http://localhost` and `http://127.0.0.1`,
    which are for development.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidEmbed("a site is an origin like https://www.example.com")
    text = raw.strip()
    if "*" in text:
        raise InvalidEmbed(f"{text!r}: wildcards are not allowed; list each site")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise InvalidEmbed(f"{text!r} is not an origin: {exc}") from exc
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not parts.netloc:
        raise InvalidEmbed(f"{text!r} is not an origin like https://www.example.com")
    if parts.username or parts.password:
        raise InvalidEmbed(f"{text!r}: a site has no user name or password")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise InvalidEmbed(f"{text!r}: a site is scheme, host and port, with no path")
    if scheme == "http" and host not in _LOCAL_HOSTS:
        raise InvalidEmbed(
            f"{text!r}: sites use https; plain http is only for localhost and 127.0.0.1"
        )
    if host not in _LOCAL_HOSTS and (_HOSTNAME.fullmatch(host) is None or "." not in host):
        raise InvalidEmbed(f"{text!r}: {host!r} is not a host name")
    if port is not None and port == _DEFAULT_PORTS[scheme]:
        port = None
    return f"{scheme}://{host}" + (f":{port}" if port is not None else "")


def checked_origins(raw: Any) -> list[str]:
    """A list of sites, each normalised, without repeats, in the order given."""
    if not isinstance(raw, list):
        raise InvalidEmbed("origins is a list of sites")
    seen: list[str] = []
    for item in raw:
        origin = normalise_origin(item)
        if origin not in seen:
            seen.append(origin)
    if len(seen) > MAX_ORIGINS:
        raise InvalidEmbed(f"an embed is shown on at most {MAX_ORIGINS} sites")
    return seen


# -- settings ----------------------------------------------------------------------


def _text(body: Mapping[str, Any], field: str, limit: int) -> str:
    value = body[field]
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidEmbed(f"{field} is text")
    value = value.strip()
    if len(value) > limit:
        raise InvalidEmbed(f"{field} is at most {limit} characters")
    return value


def checked_changes(body: Any) -> dict[str, Any]:
    """The settings in `body` that are to change, checked. A field left out is
    kept; `enabled` turns the embed on or off."""
    if not isinstance(body, Mapping):
        raise InvalidEmbed("send an object of settings")
    unknown = sorted(set(body) - {*CONFIG_FIELDS, "enabled"})
    if unknown:
        raise InvalidEmbed(
            f"unknown setting(s) {', '.join(unknown)}; "
            f"expected {', '.join(('enabled', *CONFIG_FIELDS))}"
        )
    changes: dict[str, Any] = {}
    for flag in ("enabled", "badge"):
        if flag in body:
            if not isinstance(body[flag], bool):
                raise InvalidEmbed(f"{flag} is true or false")
            changes[flag] = body[flag]
    if "public_prompt" in body:
        changes["public_prompt"] = _text(body, "public_prompt", PUBLIC_PROMPT_MAX)
    if "greeting" in body:
        changes["greeting"] = _text(body, "greeting", GREETING_MAX)
    if "title" in body:
        changes["title"] = _text(body, "title", TITLE_MAX)
    if "starters" in body:
        starters = body["starters"]
        if starters is None:
            starters = []
        if not isinstance(starters, list) or not all(isinstance(s, str) for s in starters):
            raise InvalidEmbed("starters is a list of questions")
        kept = [s.strip() for s in starters if s.strip()]
        if len(kept) > MAX_STARTERS:
            raise InvalidEmbed(f"at most {MAX_STARTERS} starters")
        if any(len(s) > STARTER_MAX for s in kept):
            raise InvalidEmbed(f"a starter is at most {STARTER_MAX} characters")
        changes["starters"] = kept
    if "accent" in body:
        accent = body["accent"]
        if not isinstance(accent, str) or _ACCENT.fullmatch(accent.strip()) is None:
            raise InvalidEmbed("accent is a colour like #1f6feb")
        changes["accent"] = accent.strip().lower()
    if "position" in body:
        if body["position"] not in POSITIONS:
            raise InvalidEmbed(f"position is one of {', '.join(POSITIONS)}")
        changes["position"] = body["position"]
    return changes


# -- caps ------------------------------------------------------------------------------


def checked_caps(body: Any) -> dict[str, Any]:
    """The caps in `body` to set: a whole number from 0, or null to take the
    default; `badge_locked` is true, false or null."""
    if not isinstance(body, Mapping):
        raise InvalidEmbed("send an object of caps")
    unknown = sorted(set(body) - set(CAP_KINDS))
    if unknown:
        raise InvalidEmbed(f"unknown cap(s) {', '.join(unknown)}; expected {', '.join(CAP_KINDS)}")
    caps: dict[str, Any] = {}
    for kind, value in body.items():
        if value is None:
            caps[kind] = None
        elif kind == "badge_locked":
            if not isinstance(value, bool):
                raise InvalidEmbed("badge_locked is true, false or null")
            caps[kind] = value
        elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise InvalidEmbed(f"{kind} is a whole number from 0, or null for the default")
        else:
            caps[kind] = value
    return caps


def stored_caps(raw: str | None) -> dict[str, Any]:
    """An org's `embed_caps` column as set: only the caps someone chose."""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if k in CAP_KINDS and v is not None}


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    return int(raw) if raw.isdigit() else default


def effective_caps(raw: str | None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Every cap an org's embeds run under: what was set, else the default.

    The knowledge-base caps stay `None` when unset, which the knowledge base
    reads as its own default.
    """
    env = os.environ if env is None else env
    caps: dict[str, Any] = {
        "daily_turns": _env_int(env, DAILY_TURNS_ENV, DEFAULT_DAILY_TURNS),
        "visitor_turns_hour": _env_int(env, VISITOR_TURNS_HOUR_ENV, DEFAULT_VISITOR_TURNS_HOUR),
        "concurrent_turns": DEFAULT_CONCURRENT_TURNS,
        "badge_locked": False,
        "kb_chunks": None,
        "kb_sources": None,
        "crawl_pages": None,
        "kb_file_mb": None,
        "actions": _env_int(env, ACTIONS_ENV, DEFAULT_ACTIONS),
        "action_calls_conversation": _env_int(
            env, ACTION_CALLS_CONVERSATION_ENV, DEFAULT_ACTION_CALLS_CONVERSATION
        ),
        "action_calls_day": _env_int(env, ACTION_CALLS_DAY_ENV, DEFAULT_ACTION_CALLS_DAY),
    }
    caps.update(stored_caps(raw))
    return caps


def resolve_retention_days(env: Mapping[str, str] | None = None) -> float:
    """`FLOTTA_EMBED_RETENTION_DAYS`, or 90. A value that is not a positive
    number keeps the default: a typo must never delete every conversation."""
    env = os.environ if env is None else env
    raw = (env.get(RETENTION_ENV) or "").strip()
    try:
        days = float(raw) if raw else DEFAULT_RETENTION_DAYS
    except ValueError:
        return DEFAULT_RETENTION_DAYS
    return days if days > 0 and days < float("inf") else DEFAULT_RETENTION_DAYS


def resolve_max_message_chars(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    return _env_int(env, MAX_MESSAGE_CHARS_ENV, DEFAULT_MAX_MESSAGE_CHARS) or (
        DEFAULT_MAX_MESSAGE_CHARS
    )


def address_hash(address: str, key: str) -> str:
    """A visitor's address as the store may keep it: keyed and one-way.

    Keyed with the fleet's signing key, so the hash of a known address cannot
    be computed by someone holding only the database, and short, since it is
    only ever compared for equality.
    """
    digest = hmac.new(key.encode(), (_ADDRESS_DOMAIN + address).encode(), hashlib.sha256)
    return digest.hexdigest()[:32]
