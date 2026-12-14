"""The preview origin: agent-made files, served where they can do nothing (FLOTTA-316).

An agent's HTML is untrusted: a page it fetched, or a person who talked it into
something, can put a script in it. So nothing an agent published is ever served
by the control plane's own address or the web app's. `$FLOTTA_PREVIEW_URL` is
an origin of its own (`https://preview.flotta.dev`), a second name for this same
service, and `PreviewHost` answers every request that arrives under that name:
`/<signed link>/<file>`, and nothing else of the API. Under any other name
there is no such path.

**What a page can do.** It runs, so it is a real preview, and it is sandboxed
twice: by the `<iframe sandbox="allow-scripts">` it is shown in and by the
`sandbox` in its own policy, which holds even opened on its own. Without
`allow-same-origin` its origin is opaque: no cookies, no storage, nothing shared
with another preview. Its policy lets it load its own files and nothing else,
and `connect-src 'none'` is why a script in it cannot call the Flotta API or
send what it shows anywhere.

**The link** (`auth.mint_preview_link`) lasts minutes, names one artifact, and
was minted for someone the control plane had just checked. It is in the path,
not a query, so a page's relative addresses (`css/site.css`) carry it.

A PDF is the exception to the sandbox: browsers' own viewers refuse to run in
one. It is never HTML (`nosniff`, and its type comes from its bytes), so the
policy that frames it only says who may.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from flotta.artifact_storage import ArtifactStorage, StorageError, holding
from flotta.artifacts import BINARY, TEXT

_log = logging.getLogger(__name__)

PREVIEW_URL_ENV = "FLOTTA_PREVIEW_URL"

#: Files being sent at once. Each is held in memory, up to 25 MB.
_MAX_SERVING = 6


def preview_origin(env: Mapping[str, str] | None = None) -> str | None:
    """`$FLOTTA_PREVIEW_URL`'s origin, or None when previews are not set up.

    Anything but an origin raises, so a typo stops the control plane at start
    rather than sending every preview somewhere else.
    """
    env = os.environ if env is None else env
    raw = (env.get(PREVIEW_URL_ENV) or "").strip().rstrip("/")
    if not raw:
        return None
    parts = urlsplit(raw)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.path
        or parts.query
        or parts.fragment
        or parts.username is not None
    ):
        raise ValueError(
            f"${PREVIEW_URL_ENV} is an origin of its own, such as https://preview.example.com"
        )
    return f"{parts.scheme}://{parts.netloc.lower()}"


def check_apart(preview: str | None, others: Mapping[str, str]) -> None:
    """Refuse a preview origin that is the app's or the control plane's own.

    It is the one thing the whole arrangement rests on: previews on the app's
    origin would be agent-made pages beside a person's session.
    """
    if preview is None:
        return
    host = urlsplit(preview).hostname
    for name, url in others.items():
        if url and urlsplit(url).hostname == host:
            raise ValueError(f"${PREVIEW_URL_ENV} must not be the same host as {name}")


def link_url(origin: str, link: str, path: str, *, download: bool = False) -> str:
    return f"{origin}/{link}/{quote(path)}" + ("?download=1" if download else "")


def policy(content_type: str, *, base: str, app: str) -> str:
    """The Content-Security-Policy for one file. `base` is its own link's address."""
    frame = f"frame-ancestors {app}"
    if content_type == "application/pdf":
        return frame
    if not content_type.startswith("text/html"):
        return f"default-src 'none'; style-src 'unsafe-inline'; img-src data:; {frame}; sandbox"
    return "; ".join(
        [
            "default-src 'none'",
            f"script-src 'unsafe-inline' {base}",
            f"style-src 'unsafe-inline' {base}",
            f"img-src {base} data: blob:",
            f"font-src {base} data:",
            f"media-src {base} data: blob:",
            "connect-src 'none'",
            "form-action 'none'",
            "base-uri 'none'",
            frame,
            "sandbox allow-scripts",
        ]
    )


def _disposition(name: str) -> str:
    plain = "".join(c if c.isascii() and c.isprintable() and c not in '"\\' else "_" for c in name)
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


_REFUSED = {
    404: "There is nothing here. A preview's address works for a few minutes: "
    "open it again from Flotta.",
    405: "A preview is only ever read.",
    503: "This preview could not be read. Try again.",
}


class PreviewHost:
    """Answers the preview origin, and passes everything else to the app.

    Around the whole app rather than a route in it: a route is reachable under
    every name the service has, and the point is that this is not.
    """

    def __init__(
        self,
        app: Any,
        *,
        origin: str,
        app_url: str,
        store_factory: Callable[[], Any],
        storage: ArtifactStorage,
        signing_key: str | None,
    ) -> None:
        self._app = app
        self._origin = origin
        self._host = urlsplit(origin).netloc
        parts = urlsplit(app_url)
        self._framed_by = f"{parts.scheme}://{parts.netloc}"
        self._store_factory = store_factory
        self._storage = storage
        self._key = signing_key
        self._serving = asyncio.Semaphore(_MAX_SERVING)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        host = dict(scope.get("headers") or []).get(b"host", b"").decode("latin-1").lower()
        # Render asks `/health` under whichever name it likes, and a 404 there
        # would fail every deploy.
        if host != self._host or scope.get("path") == "/health":
            await self._app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        from starlette.requests import Request

        async with self._serving:
            response = await self._answer(Request(scope))
            await response(scope, receive, send)

    def _refuse(self, status: int) -> Any:
        from starlette.responses import Response

        return Response(
            _REFUSED[status],
            status_code=status,
            media_type="text/plain",
            headers={
                **self._headers(),
                "Content-Security-Policy": policy(TEXT, base="", app=self._framed_by),
            },
        )

    def _headers(self) -> dict[str, str]:
        return {
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "private, no-store",
            "X-Robots-Tag": "noindex",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            # The frame's origin is opaque, so its own module scripts and fonts
            # are cross-origin to it. The link is what says who may read.
            "Access-Control-Allow-Origin": "*",
            "Cross-Origin-Resource-Policy": "cross-origin",
        }

    async def _answer(self, request: Any) -> Any:
        from starlette.responses import Response

        from flotta.auth import AuthError, verify_preview_link

        if request.method not in ("GET", "HEAD"):
            return self._refuse(405)
        # The scope's path is decoded already, once, which is how it was recorded.
        link, _, path = request.scope["path"].lstrip("/").partition("/")
        try:
            artifact_id = verify_preview_link(link, key=self._key)
        except AuthError:
            return self._refuse(404)
        try:
            found = await asyncio.to_thread(self._read, artifact_id, path)
        except StorageError as exc:
            _log.warning("artifact %s could not be read: %s", artifact_id, exc)
            return self._refuse(503)
        if found is None:
            return self._refuse(404)
        artifact, file, data = found
        headers = self._headers()
        headers["Content-Security-Policy"] = policy(
            file.content_type, base=f"{self._origin}/{link}/", app=self._framed_by
        )
        # A type no browser shows safely is only ever downloaded.
        if request.query_params.get("download") == "1" or (
            file.content_type == BINARY and file.path == artifact.entry
        ):
            headers["Content-Disposition"] = _disposition(file.path.rsplit("/", 1)[-1])
        headers["Content-Length"] = str(len(data))
        return Response(
            b"" if request.method == "HEAD" else data,
            headers={**headers, "Content-Type": file.content_type},
        )

    def _read(self, artifact_id: str, path: str) -> Any:
        """The artifact, the file and its bytes, or None: by its recorded path, never a disk's."""
        store = self._store_factory()
        try:
            artifact = store.get_artifact(artifact_id)
            if artifact is None or artifact.bytes_gone_at or artifact.status == "uploading":
                return None
            file = store.artifact_file(artifact_id, path or artifact.entry)
            if file is None:
                return None
            data = holding(file.storage, self._storage).get(store, artifact, file.path)
            return artifact, file, data
        finally:
            store.close()
