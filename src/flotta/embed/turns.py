"""The visitor's turn routes, on the embed service (FLOTTA-289).

- `POST /api/embed/turn` with `{"message"}` runs one turn and answers it as
  Server-Sent Events (`flotta.embed.runtime`). A refusal before the turn is
  queued (the session, the embed, the caps, a turn already in progress) is a
  JSON `{code, detail}` with its status, as the session route's are.
- `POST /api/embed/turn/{id}/cancel` stops a turn of the session's own
  conversation, from any instance of the embed service.

Both carry the embed host's `embed:ticket` token and the visitor's session
(`X-Flotta-Embed-Session`), as the routes of `flotta.embed.public` do. The
agent is the session's, never the request's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from flotta.embed import admission
from flotta.embed.admission import Refusal, embed_admission
from flotta.embed.cache import ConfigCache
from flotta.embed.public import EmbedRefused, open_session, refusal_response
from flotta.embed.runtime import SSE_HEADERS, Runtime, sse
from flotta.store import EmbedTurnInProgress

#: Turns a minute, for an embed and for one visitor of it. Counted in the
#: store, so every instance shares them, beside the hourly and daily caps.
TURNS_PER_EMBED = 600
TURNS_PER_VISITOR = 12
TURN_WINDOW_S = 60


def turn_router(
    *,
    store_factory: Callable[[], Any],
    signing_key: str,
    runtime: Runtime,
    cache: ConfigCache,
    host: Callable[..., None],
    env: Mapping[str, str] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> APIRouter:
    now = clock or (lambda: datetime.now(UTC))
    router = APIRouter()
    needs_host = Depends(host)

    def in_store(work: Callable[[Any], Any]) -> Any:
        store = store_factory()
        try:
            return work(store)
        finally:
            store.close()

    async def admitted(session_header: str | None) -> tuple[Any, Any]:
        """The session and its embed's config, or `EmbedRefused`."""
        session = open_session(session_header, key=signing_key, now=now())
        config = await cache.get(session.box)
        if config is None:
            raise EmbedRefused(Refusal(admission.UNKNOWN_KEY, "no embed has this key"))
        if config.refusal is not None:
            raise EmbedRefused(config.refusal)
        # A rotated key, or a site taken off the list, ends turns for sessions
        # opened before it, within the cache's few seconds.
        if config.key_id is None or (
            session.embed_key is not None and session.embed_key != config.key_id
        ):
            raise EmbedRefused(Refusal(admission.UNKNOWN_KEY, "no embed has this key"))
        if session.origin not in config.origins:
            raise EmbedRefused(
                Refusal(admission.ORIGIN_NOT_ALLOWED, "this site may not show this embed")
            )
        return session, config

    @router.post("/api/embed/turn")
    async def embed_turn(
        body: dict[str, Any],
        _host: None = needs_host,
        x_flotta_embed_session: str | None = Header(default=None),
    ) -> Any:
        """One visitor turn: `{"message"}`, answered as `text/event-stream`."""
        try:
            session, config = await admitted(x_flotta_embed_session)
        except EmbedRefused as exc:
            return refusal_response(exc.refusal)
        message = body.get("message")
        if not isinstance(message, str) or not message.strip():
            return refusal_response(Refusal(admission.BAD_REQUEST, "send {message}"))
        message = message.strip()
        moment = now()
        # Refusals that use up nothing come first: a widget retrying while an
        # answer streams, or an assistant with no model, never spends the
        # visitor's rate limit.
        if runtime.gateway_url() is None or config.model is None:
            return refusal_response(
                Refusal(admission.UNAVAILABLE, "this assistant is not available right now")
            )

        def admit(store: Any) -> tuple[Refusal | None, Any]:
            conversation = store.embed_conversation(session.box, session.conversation)
            if conversation is None or conversation.visitor_id != session.visitor:
                raise HTTPException(
                    status_code=404, detail=f"no conversation {session.conversation!r}"
                )
            refused = embed_admission(store, conversation, message, now=moment, env=env)
            if refused is not None:
                return refused, conversation
            busy = store.embed_turn_in_flight(
                conversation, stale_after_s=runtime.stale_after_s, now=moment
            )
            if busy is not None:
                raise EmbedTurnInProgress(busy)
            retry = store.embed_rate_hit(
                [
                    (f"turns:{session.box}", TURNS_PER_EMBED),
                    (f"turns:{session.box}:{session.visitor}", TURNS_PER_VISITOR),
                ],
                window_s=TURN_WINDOW_S,
                now=moment,
            )
            if retry:
                return (
                    Refusal(
                        admission.RATE_LIMITED,
                        "too many messages; try again shortly",
                        retry_after=retry,
                    ),
                    conversation,
                )
            return None, conversation

        def enqueue(store: Any) -> Any:
            return store.enqueue_embed_turn(
                conversation, stale_after_s=runtime.stale_after_s, now=moment
            )

        try:
            refused, conversation = await asyncio.to_thread(in_store, admit)
            if refused is not None:
                return refusal_response(refused)
            turn = await asyncio.to_thread(in_store, enqueue)
        except EmbedTurnInProgress as exc:
            refusal = Refusal(
                admission.TURN_IN_PROGRESS, "a reply to this conversation is still on its way"
            )
            return JSONResponse(
                status_code=refusal.status, content={**refusal.body(), "turn_id": exc.turn_id}
            )
        return StreamingResponse(
            sse(runtime.run_turn(conversation, message, turn_id=turn.id, config=config)),
            media_type="text/event-stream",
            headers={**SSE_HEADERS, "X-Flotta-Embed-Turn": turn.id},
        )

    @router.post("/api/embed/turn/{turn_id}/cancel")
    async def cancel_embed_turn(
        turn_id: str,
        _host: None = needs_host,
        x_flotta_embed_session: str | None = Header(default=None),
    ) -> Any:
        """Stop a turn of the session's conversation, queued or running.
        Another conversation's turn is a 404."""
        try:
            session = open_session(x_flotta_embed_session, key=signing_key, now=now())
        except EmbedRefused as exc:
            return refusal_response(exc.refusal)
        moment = now()

        def cancel(store: Any) -> Any:
            conversation = store.embed_conversation(session.box, session.conversation)
            if conversation is None or conversation.visitor_id != session.visitor:
                return None
            return store.cancel_embed_turn(session.box, session.conversation, turn_id, now=moment)

        turn = await asyncio.to_thread(in_store, cancel)
        if turn is None:
            raise HTTPException(status_code=404, detail=f"no turn {turn_id!r}")
        return {"turn_id": turn.id, "status": turn.status}

    return router
