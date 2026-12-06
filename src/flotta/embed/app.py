"""The embed service: the public embed routes, and nothing else (FLOTTA-288).

Its own process, built from this repo, so visitors on client websites never
share CPU, connections or an event loop with the console. It serves
`flotta.embed.public`'s routes and a health check. It does not serve one
console, agency or operator route, and the control plane does not serve
these. Both read and write the same store.

FLOTTA-289 added the turn stream (`flotta.embed.turns`, run by
`flotta.embed.runtime`), the config cache, and a loop that ends turns an
instance left behind (`reap`). Run it with `flotta embed`, or set
`FLOTTA_EMBED_SERVICE=1` on the image (`flotta.embed.app:app_from_env`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from flotta.auth import resolve_signing_key
from flotta.caller import resolve_trusted_proxy_hops
from flotta.embed.admission import BAD_REQUEST
from flotta.embed.cache import ConfigCache
from flotta.embed.public import (
    EmbedRefused,
    host_check,
    key_router,
    public_router,
    refusal_response,
)
from flotta.embed.runtime import POLL_S, QUEUE_WAIT_S, QUEUED_REAP_S, Runtime, Search
from flotta.embed.turns import turn_router
from flotta.store import FleetStore, postgres_target

_log = logging.getLogger("flotta.embed")

PORT_ENV = "FLOTTA_EMBED_PORT"
DEFAULT_PORT = 8190
#: Set on the shared image to serve the embed service instead of the control plane.
SERVICE_ENV = "FLOTTA_EMBED_SERVICE"
#: How often an instance ends turns nobody is serving, and settles costs.
REAP_EVERY_S = 15.0
#: A finished turn's calls are summed onto it once the ledger has had this long.
SETTLE_AFTER_S = 30.0
#: And once more an hour after, for usage rows the gateway's ledger was still
#: retrying (it retries until the store takes them).
SETTLE_FINAL_S = 3600.0

_prepared: set[str] = set()


def _store_factory() -> FleetStore:
    """A store per request, prepared once per process on Postgres, on a reused
    connection: the control plane's `_store_factory`, without its founding read."""
    url = postgres_target()
    if url is None:
        return FleetStore()
    store = FleetStore(prepare=url not in _prepared, reuse=True)
    _prepared.add(url)
    return store


def create_embed_app(
    *,
    store_factory: Callable[[], Any] = _store_factory,
    signing_key: str | None = None,
    trusted_proxy_hops: int | None = None,
    env: Mapping[str, str] | None = None,
    clock: Callable[[], datetime] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    embedder_transport: httpx.AsyncBaseTransport | None = None,
    search: Search | None = None,
    action_transport: httpx.AsyncBaseTransport | None = None,
    resolve: Any = None,
    reap_every_s: float | None = REAP_EVERY_S,
    queue_wait_s: float | None = None,
    poll_s: float | None = None,
) -> FastAPI:
    """The embed service's app. Refuses to start without a signing key.

    `transport` reaches the gateway and `embedder_transport` the model
    endpoint a visitor's question is embedded at; `search` stands in for the
    knowledge base; `action_transport` and `resolve` are where actions go out
    and how a webhook's host resolves (FLOTTA-296). They are for tests and
    `just local`. `reap_every_s=None` runs no reaper.
    """
    key = signing_key if signing_key is not None else resolve_signing_key()
    if not key:
        raise RuntimeError(
            "the embed service needs $FLOTTA_SIGNING_KEY, the same as the control plane's: "
            "a visitor's session is signed with it"
        )
    tuning: dict[str, float] = {}
    if queue_wait_s is not None:
        tuning["queue_wait_s"] = queue_wait_s
    if poll_s is not None:
        tuning["poll_s"] = poll_s
    runtime = Runtime(
        store_factory,
        signing_key=key,
        env=env,
        transport=transport,
        embedder_transport=embedder_transport,
        search=search,
        action_transport=action_transport,
        resolve=resolve,
        clock=clock,
        queue_wait_s=tuning.get("queue_wait_s", QUEUE_WAIT_S),
        poll_s=tuning.get("poll_s", POLL_S),
    )
    cache = ConfigCache(store_factory, env=env, clock=clock)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        reaper = (
            asyncio.create_task(reap_loop(store_factory, runtime, every_s=reap_every_s))
            if reap_every_s
            else None
        )
        try:
            yield
        finally:
            if reaper is not None:
                reaper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reaper
            await runtime.aclose()

    app = FastAPI(
        title="Flotta embed service",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.state.config_cache = cache
    app.include_router(
        public_router(
            store_factory=store_factory,
            signing_key=key,
            trusted_proxy_hops=(
                trusted_proxy_hops
                if trusted_proxy_hops is not None
                else resolve_trusted_proxy_hops()
            ),
            env=env,
            clock=clock,
        )
    )
    app.include_router(
        turn_router(
            store_factory=store_factory,
            signing_key=key,
            runtime=runtime,
            cache=cache,
            host=host_check(key),
            env=env,
            clock=clock,
        )
    )

    app.include_router(
        key_router(store_factory=store_factory, cache=cache, host=host_check(key))
    )

    @app.exception_handler(EmbedRefused)
    def _refused(_request: Any, exc: EmbedRefused) -> Any:
        return refusal_response(exc.refusal)

    @app.exception_handler(RequestValidationError)
    def _malformed(_request: Any, exc: RequestValidationError) -> Any:
        # The widget reads `code`; FastAPI's own shape has none.
        return JSONResponse(
            status_code=422, content={"code": BAD_REQUEST, "detail": "malformed request"}
        )

    @app.get("/health")
    def health() -> Any:
        return {"ok": True, "service": "embed"}

    return app


def reap(store: Any, runtime: Runtime, *, now: datetime | None = None) -> dict[str, int]:
    """End turns no instance is serving any more, and sum finished turns'
    calls onto them. Every instance runs it; running it twice changes nothing."""
    moment = now or datetime.now(UTC)
    counts = store.reap_embed_turns(
        running_s=runtime.stale_after_s, queued_s=QUEUED_REAP_S, now=moment
    )
    settled = store.settle_embed_turns(
        after_s=SETTLE_AFTER_S, final_after_s=SETTLE_FINAL_S, now=moment
    )
    if settled:
        counts["settled"] = settled
    # Past the longest a turn may run, an action run still `running` has nobody
    # to finish it.
    interrupted = store.reap_embed_action_runs(after_s=runtime.stale_after_s, now=moment)
    if interrupted:
        counts["actions_interrupted"] = interrupted
    return counts


async def reap_loop(store_factory: Callable[[], Any], runtime: Runtime, *, every_s: float) -> None:
    def once() -> dict[str, int]:
        store = store_factory()
        try:
            return reap(store, runtime)
        finally:
            store.close()

    while True:
        try:
            counts = await asyncio.to_thread(once)
            if counts.get("failed") or counts.get("busy") or counts.get("actions_interrupted"):
                _log.info("embed turns ended by the reaper: %s", counts)
        except Exception:
            _log.exception("the embed turn reaper failed")
        await asyncio.sleep(every_s)


def app_from_env() -> FastAPI:  # pragma: no cover - entrypoint
    """For `uvicorn --factory flotta.embed.app:app_from_env`."""
    return create_embed_app()


def serve(
    host: str = "127.0.0.1",
    port: int | None = None,
    *,
    embedder_transport: httpx.AsyncBaseTransport | None = None,
) -> None:  # pragma: no cover
    """Run the embed service on its own port (`just embed`)."""
    import uvicorn

    from flotta.server_logs import log_config

    chosen = port if port is not None else int(os.environ.get(PORT_ENV) or DEFAULT_PORT)
    _log.info("embed service on %s:%s", host, chosen)
    # proxy_headers off: `caller_address` is the one reader of X-Forwarded-For.
    # No access log: a request's peer can be a visitor's own address, and a
    # visitor's address is never written down (`docs/EMBED.md`).
    uvicorn.run(
        create_embed_app(embedder_transport=embedder_transport),
        host=host,
        port=chosen,
        proxy_headers=False,
        access_log=False,
        log_config=log_config(),
    )


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO)
    serve()
