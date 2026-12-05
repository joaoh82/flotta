"""The embed service: the public embed routes, and nothing else (FLOTTA-288).

Its own process, built from this repo, so visitors on client websites never
share CPU, connections or an event loop with the console. It serves
`flotta.embed.public`'s routes and a health check. It does not serve one
console, agency or operator route, and the control plane does not serve
these. Both read and write the same store.

FLOTTA-289 adds the turn stream, the queue, the config cache and the
deployment; this is the part of it the session routes need to run.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from flotta.auth import resolve_signing_key
from flotta.caller import resolve_trusted_proxy_hops
from flotta.embed.admission import BAD_REQUEST
from flotta.embed.public import EmbedRefused, public_router, refusal_response
from flotta.store import FleetStore, postgres_target

_log = logging.getLogger("flotta.embed")

PORT_ENV = "FLOTTA_EMBED_PORT"
DEFAULT_PORT = 8190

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
) -> FastAPI:
    """The embed service's app. Refuses to start without a signing key."""
    key = signing_key if signing_key is not None else resolve_signing_key()
    if not key:
        raise RuntimeError(
            "the embed service needs $FLOTTA_SIGNING_KEY, the same as the control plane's: "
            "a visitor's session is signed with it"
        )
    app = FastAPI(title="Flotta embed service", docs_url=None, redoc_url=None, openapi_url=None)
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


def app_from_env() -> FastAPI:  # pragma: no cover - entrypoint
    """For `uvicorn --factory flotta.embed.app:app_from_env`."""
    return create_embed_app()


def serve(host: str = "127.0.0.1", port: int | None = None) -> None:  # pragma: no cover
    """Run the embed service on its own port (`just embed`)."""
    import uvicorn

    from flotta.server_logs import log_config

    chosen = port if port is not None else int(os.environ.get(PORT_ENV) or DEFAULT_PORT)
    _log.info("embed service on %s:%s", host, chosen)
    # proxy_headers off: `caller_address` is the one reader of X-Forwarded-For.
    # No access log: a request's peer can be a visitor's own address, and a
    # visitor's address is never written down (`docs/EMBED.md`).
    uvicorn.run(
        create_embed_app(),
        host=host,
        port=chosen,
        proxy_headers=False,
        access_log=False,
        log_config=log_config(),
    )


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO)
    serve()
