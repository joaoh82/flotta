"""The routes the embed host calls for a visitor (FLOTTA-288).

Mounted on the embed service (`flotta.embed.app`), never on the control
plane: a spike on a client's website must not share a process with the
console. Every request carries the embed host's `embed:ticket` token, held
alone, and a token without it is refused. A visitor's own requests also carry
the session this module minted for them, in `X-Flotta-Embed-Session`.

- `POST /api/embed/session` opens a visitor's session with one embed.
- `GET /api/embed/conversations/{cid}/messages` reads that session's
  conversation back, so a reload resumes it.
- `GET /api/embed/keys/{key}` tells the host, before any visitor has a
  session, which sites may show an embed and how it looks (FLOTTA-292).

What a host sends about a visitor (the site, the page, the address) is the
host's word: see `docs/EMBED.md` for what that does and does not protect.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from flotta.auth import (
    EMBED_SESSION_TTL_S,
    SCOPE_EMBED_TICKET,
    AuthError,
    EmbedSession,
    mint_embed_session,
    verify,
    verify_embed_session,
)
from flotta.caller import caller_address
from flotta.embed import admission
from flotta.embed.admission import Refusal
from flotta.embed.config import (
    InvalidEmbed,
    address_hash,
    checked_visitor_id,
    clip_page_url,
    effective_caps,
    is_conversation_id,
    is_public_key,
    normalise_origin,
)

_log = logging.getLogger("flotta.embed")

SESSION_HEADER = "X-Flotta-Embed-Session"

#: Sessions a minute: from one address, for one key, and for one visitor of a
#: key. Counted in the store (`FleetStore.embed_rate_hit`), so every instance
#: of the embed service shares them. A page load opens one session, and a
#: session lasts 15 minutes, so these are far above an honest visitor's need.
SESSIONS_PER_ADDRESS = 30
SESSIONS_PER_KEY = 600
SESSIONS_PER_VISITOR = 10
SESSION_WINDOW_S = 60


class EmbedRefused(Exception):
    """A `Refusal`, raised: the router's handler turns it into JSON."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.detail)
        self.refusal = refusal


def refusal_response(refusal: Refusal) -> JSONResponse:
    return JSONResponse(
        status_code=refusal.status, content=refusal.body(), headers=refusal.headers()
    )


def public_config(embed: Any, caps: Mapping[str, Any]) -> dict[str, Any]:
    """What a visitor's widget is told about the embed, and nothing more.

    `badge` is decided here, on the server, as the plan's lock or the
    agency's choice: neither a visitor nor the host page can turn it off.
    """
    return {
        "title": embed.title,
        "greeting": embed.greeting,
        "starters": list(embed.starters),
        "accent": embed.accent,
        "position": embed.position,
        "badge": bool(caps.get("badge_locked")) or embed.badge,
    }


def open_session(raw: str | None, *, key: str, now: datetime | None = None) -> EmbedSession:
    """The verified session a visitor's request carries, or `EmbedRefused`.

    For the embed service's own routes (FLOTTA-289) as well as this module's.
    """
    try:
        return verify_embed_session(
            (raw or "").strip(),
            key=key,
            now=int((now or datetime.now(UTC)).timestamp()),
        )
    except AuthError as exc:
        raise EmbedRefused(
            Refusal(admission.SESSION_EXPIRED, f"the session is not valid: {exc}")
        ) from exc


def host_check(signing_key: str) -> Callable[..., None]:
    """The dependency every public embed route takes: the embed host's token."""

    def host(authorization: str | None = Header(default=None)) -> None:
        """The embed host's token, holding `embed:ticket`, or a refusal.

        401 for no token or a bad one, 403 for a valid token without the
        scope: a person's token, an operator's or billing's is refused here
        as `embed:ticket` is refused on the control plane.
        """
        scheme, _, credential = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not credential.strip():
            raise HTTPException(
                status_code=401,
                detail="missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            token = verify(credential.strip(), key=signing_key)
        except AuthError as exc:
            raise HTTPException(
                status_code=401, detail=str(exc), headers={"WWW-Authenticate": "Bearer"}
            ) from exc
        if not token.allows(SCOPE_EMBED_TICKET):
            raise HTTPException(
                status_code=403,
                detail=f"token for {token.subject!r} lacks scope(s): {SCOPE_EMBED_TICKET}",
            )

    return host


def public_router(
    *,
    store_factory: Callable[[], Any],
    signing_key: str,
    trusted_proxy_hops: int = 0,
    env: Mapping[str, str] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> APIRouter:
    """The public embed routes, for the embed service to mount.

    `signing_key` is required: a session is a signature, and an embed service
    with no key could neither mint nor check one. `clock` is for tests.
    """
    if not signing_key:
        raise ValueError("the embed service needs the fleet's signing key")
    now = clock or (lambda: datetime.now(UTC))
    router = APIRouter()
    needs_host = Depends(host_check(signing_key))

    @router.post("/api/embed/session")
    def open_embed_session(request: Request, body: dict[str, Any], _host: None = needs_host) -> Any:
        """Open a visitor's session: `{key, origin, visitor_id, conversation_id?, page_url?}`.

        Answers `{session, conversation_id, expires_in, config}`, or a refusal
        `{code, detail}` with its status. A `conversation_id` the visitor began
        on this site resumes that conversation; any other starts a new one.
        """
        moment = now()
        address = caller_address(
            request.client.host if request.client else None,
            request.headers.getlist("x-forwarded-for"),
            trusted_proxy_hops,
        )
        # Hashed before anything else touches it: the raw address is never
        # stored, logged or put in a rate bucket's name.
        hashed = address_hash(address, signing_key)
        del address
        public_key = body.get("key")
        try:
            visitor_id = checked_visitor_id(body.get("visitor_id"))
        except InvalidEmbed as exc:
            return refusal_response(Refusal(admission.BAD_REQUEST, str(exc)))
        if not is_public_key(public_key):
            return refusal_response(Refusal(admission.UNKNOWN_KEY, "no embed has this key"))
        wanted = body.get("conversation_id")
        if wanted is not None and not is_conversation_id(wanted):
            wanted = None

        store = store_factory()
        try:
            retry = store.embed_rate_hit(
                [
                    (f"addr:{hashed}", SESSIONS_PER_ADDRESS),
                    (f"key:{public_key}", SESSIONS_PER_KEY),
                    (f"visitor:{public_key}:{visitor_id}", SESSIONS_PER_VISITOR),
                ],
                window_s=SESSION_WINDOW_S,
                now=moment,
            )
            if retry:
                return refusal_response(
                    Refusal(
                        admission.RATE_LIMITED,
                        "too many sessions opened; try again shortly",
                        retry_after=retry,
                    )
                )
            found = store.embed_key_by_public(public_key)
            if found is None or found.revoked_at is not None:
                return refusal_response(Refusal(admission.UNKNOWN_KEY, "no embed has this key"))
            box = store.get_box(found.box_id)
            embed = store.embed_for_box(found.box_id)
            if box is None or embed is None or not embed.enabled:
                # `gate` says which: no embed, or one turned off.
                refused = admission.gate(store, box, embed, now=moment) if box else None
                return refusal_response(
                    refused or Refusal(admission.UNKNOWN_KEY, "no embed has this key")
                )
            # The site before anything about the org: a page that may not show
            # this embed learns nothing about its plan or its budget.
            try:
                origin = normalise_origin(body.get("origin"))
            except InvalidEmbed:
                origin = None
            if origin is None or origin not in store.embed_origins(box.id):
                return refusal_response(
                    Refusal(admission.ORIGIN_NOT_ALLOWED, "this site may not show this embed")
                )
            refused = admission.gate(store, box, embed, now=moment)
            if refused is not None:
                return refusal_response(refused)
            conversation = store.open_embed_conversation(
                box.id,
                visitor_id=visitor_id,
                origin=origin,
                conversation_id=wanted,
                page_url=clip_page_url(body.get("page_url")),
                address_hash=hashed,
            )
            org = store.get_org(box.org)
            caps = effective_caps(org.embed_caps if org is not None else None, env)
            session = mint_embed_session(
                box_id=box.id,
                conversation_id=conversation.id,
                visitor_id=visitor_id,
                origin=origin,
                org=box.org,
                client=box.client,
                key=signing_key,
                now=int(moment.timestamp()),
                embed_key=found.id,
            )
            return {
                "session": session,
                "conversation_id": conversation.id,
                "expires_in": EMBED_SESSION_TTL_S,
                "config": public_config(embed, caps),
            }
        finally:
            store.close()

    @router.get("/api/embed/conversations/{conversation_id}/messages")
    def embed_conversation_messages(
        conversation_id: str,
        _host: None = needs_host,
        x_flotta_embed_session: str | None = Header(default=None),
    ) -> Any:
        """The session's own conversation, oldest message first, so a reload
        resumes it. Another conversation, even the same visitor's, is a 404."""
        try:
            session = open_session(x_flotta_embed_session, key=signing_key, now=now())
        except EmbedRefused as exc:
            return refusal_response(exc.refusal)
        if session.conversation != conversation_id:
            raise HTTPException(status_code=404, detail=f"no conversation {conversation_id!r}")
        store = store_factory()
        try:
            conversation = store.embed_conversation(session.box, conversation_id)
            if conversation is None or conversation.visitor_id != session.visitor:
                raise HTTPException(status_code=404, detail=f"no conversation {conversation_id!r}")
            return {
                "conversation_id": conversation.id,
                "messages": [
                    {
                        "id": m.id,
                        "role": m.role,
                        "text": m.text,
                        "citations": m.citations,
                        "created_at": m.created_at,
                    }
                    for m in store.embed_messages(session.box, conversation.id)
                ],
            }
        finally:
            store.close()

    return router


def key_router(
    *,
    store_factory: Callable[[], Any],
    cache: Any,
    host: Callable[..., None],
) -> APIRouter:
    """What the embed host needs about an embed before any visitor has a
    session (FLOTTA-292), for the embed service to mount.

    The host frames the chat page with `frame-ancestors` set to the embed's
    sites, so a browser shows it on those sites and no other, and its loader
    draws the launcher in the embed's accent and corner. Opening a session for
    that would start a conversation for every page view, and needs the
    visitor's id, which only the chat page has.

    Read through the turns' config cache, so a disable, a rotated key or a
    removed site reaches it within the same seconds as it reaches a turn.
    """
    router = APIRouter()
    needs_host = Depends(host)
    unknown = Refusal(admission.UNKNOWN_KEY, "no embed has this key")

    def found_key(public_key: str) -> Any:
        store = store_factory()
        try:
            return store.embed_key_by_public(public_key)
        finally:
            store.close()

    @router.get("/api/embed/keys/{public_key}")
    async def embed_key(public_key: str, _host: None = needs_host) -> Any:
        """`{origins, config, refusal}` for a live key, or `unknown_key`.

        `origins` are the sites that may show it, `config` is what a session
        would be told, and `refusal` is why it serves nobody now (`disabled`,
        `plan_limit`, `unavailable`), or `null`. These go to the host alone,
        which holds `embed:ticket`: the sites are public in the frame's own
        header anyway, and the host tells a browser the rest only for a site
        on the list, as the session route does.
        """
        if not is_public_key(public_key):
            return refusal_response(unknown)
        key = await asyncio.to_thread(found_key, public_key)
        if key is None or key.revoked_at is not None:
            return refusal_response(unknown)
        config = await cache.get(key.box_id)
        if config is None or config.key_id != key.id:
            # The store says this key is live, so the cache is behind it: a
            # key rotated or an embed made since it was read. Read it again
            # once, rather than call the new key unknown for the cache's TTL.
            cache.forget(key.box_id)
            config = await cache.get(key.box_id)
        if config is None or config.key_id != key.id:
            return refusal_response(unknown)
        refused = config.refusal
        if refused is not None and refused.code == admission.UNKNOWN_KEY:
            return refusal_response(unknown)
        return {
            "origins": sorted(config.origins),
            "config": public_config(config.embed, config.caps),
            "refusal": refused.body() if refused is not None else None,
        }

    return router
