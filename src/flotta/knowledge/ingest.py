"""Reading sources into an agent's knowledge (FLOTTA-290).

An upload is read when it arrives (`read_upload`): its text and passages are
kept, the file is not, and its passages wait for embedding. A site is read by
the loop. `run_knowledge_loop` runs beside the reconcile loop on the control
plane, claims one due source at a time under the store's guard, and
`run_source` crawls it (if it is a site), keeps each page's text and passages,
and embeds what waits.

What can stop it, and what a source then says:

- the plan's `kb_chunks`: `error`, "knowledge limit reached", with what was
  kept still searchable;
- the month's embedding allowance, or a provider that does not answer:
  `queued` again with the reason, tried again later; its passages are searched
  by their words meanwhile;
- a fleet with no model key: `ready`, searched by words alone;
- an org that is not active: `queued`, tried again later.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from flotta.knowledge.chunk import passages
from flotta.knowledge.config import (
    LIMIT_REACHED,
    MAX_PAGES_ASKED,
    InvalidKnowledge,
    caps,
)
from flotta.knowledge.crawl import CrawlFailed, CrawlRefused, Fetcher, crawl
from flotta.knowledge.embedder import BATCH, Embedder
from flotta.knowledge.extract import extract_file

_log = logging.getLogger(__name__)

#: A claim older than this is a process that died holding it.
STALE_S = 1_800.0
TICK_S = 10.0
#: How long a source waits after its embeddings were refused.
RETRY_AFTER = timedelta(hours=1)

_PAUSED = {
    "capped": (
        "paused: this month's knowledge allowance is used; its text is searched by "
        "its words until it can be embedded"
    ),
    "inactive": "paused: the account is not active",
}
#: A page's failure that means it is gone, not that it failed for a moment.
GONE = frozenset({"HTTP 404", "HTTP 410"})
NO_KEY = "searched by its words only: this fleet has no model key for embeddings"


def org_caps(store: Any, org_id: str, env: Mapping[str, str] | None = None) -> dict[str, int]:
    """The knowledge caps `org_id` runs under."""
    from flotta.embed.config import effective_caps

    org = store.get_org(org_id)
    return caps(effective_caps(org.embed_caps if org is not None else None, env))


def read_upload(data: bytes, name: str, *, max_mb: int) -> tuple[str, list[tuple[Any, ...]]]:
    """An uploaded file's kind and documents, as `add_kb_file_source` takes
    them: `(title, page, text, passages)`. `InvalidKnowledge` for a file that
    is too large, of a kind not read, or with no text."""
    from flotta.store import KbPassage

    if len(data) > max_mb * 1024 * 1024:
        raise InvalidKnowledge(f"a file is at most {max_mb} MB")
    if not data:
        raise InvalidKnowledge("the file is empty")
    kind, docs = extract_file(data, name)
    out = []
    for doc in docs:
        cut = [KbPassage(p.title, p.text) for p in passages(doc.title, doc.blocks)]
        if cut:
            out.append((doc.title, doc.page, doc.text, cut))
    if not out:
        raise InvalidKnowledge("this file has no text")
    return kind, out


def recut(text: str, title: str) -> list[Any]:
    """A kept document's passages, cut again from its text."""
    from flotta.knowledge.extract import text_blocks
    from flotta.store import KbPassage

    return [KbPassage(p.title, p.text) for p in passages(title, text_blocks(text))]


def _in_store(store_factory: Callable[[], Any], work: Callable[[Any], Any]) -> Any:
    store = store_factory()
    try:
        return work(store)
    finally:
        store.close()


def _set_embeddings(pairs: list[tuple[str, list[float]]], store: Any) -> None:
    store.set_kb_embeddings(pairs)


def _failed(source_id: str, why: str, store: Any) -> None:
    store.finish_kb_source(source_id, status="error", error=why)


async def embed_pending(
    store_factory: Callable[[], Any], source: Any, org_id: str, embedder: Embedder
) -> str:
    """Embed every passage of `source` that waits: `done`, or the word the
    embedder refused with."""
    while True:
        waiting = await asyncio.to_thread(
            _in_store, store_factory, lambda s: s.kb_chunks_to_embed(source.id, limit=BATCH)
        )
        if not waiting:
            return "done"
        texts = [f"{title}\n\n{text}" if title else text for _, title, text in waiting]
        got = await embedder.embed(org_id, texts)
        if isinstance(got, str):
            return got
        pairs = [(chunk_id, vector) for (chunk_id, _, _), vector in zip(waiting, got, strict=True)]
        await asyncio.to_thread(_in_store, store_factory, partial(_set_embeddings, pairs))


async def run_source(
    store_factory: Callable[[], Any],
    source: Any,
    *,
    embedder: Embedder,
    fetcher: Fetcher,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    interval_s: float | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Read one claimed source, and say how it ended: `ready`, `error`,
    `paused` or `gone`."""
    from flotta.store import KbPassage, LimitReachedError

    def look(s: Any) -> tuple[Any, Any]:
        box = s.get_box(source.box_id)
        return box, (s.get_org(box.org) if box else None)

    box, org = await asyncio.to_thread(_in_store, store_factory, look)
    if box is None or box.status == "torn_down" or org is None:
        await asyncio.to_thread(
            _in_store, store_factory, lambda s: s.delete_kb_source(source.box_id, source.id)
        )
        return "gone"

    def finish(**kwargs: Any) -> Any:
        return asyncio.to_thread(
            _in_store,
            store_factory,
            lambda s: s.finish_kb_source(source.id, now=now(), **kwargs),
        )

    if org.status != "active":
        await finish(status="queued", error=_PAUSED["inactive"], next_try_at=now() + RETRY_AFTER)
        return "paused"
    limits = await asyncio.to_thread(_in_store, store_factory, lambda s: org_caps(s, org.id, env))
    limited: str | None = None
    if source.job == "crawl" and source.kind == "url" and source.url:
        asked = source.options.get("max_pages") or MAX_PAGES_ASKED
        max_pages = max(1, min(int(asked), limits["crawl_pages"]))
        kept: list[str] = []
        finished = False
        # A start page that failed for a moment (a timeout, a server error)
        # led to none of the pages it links to: they were not seen, not gone.
        start_failed = False
        try:
            kwargs: dict[str, Any] = {"sleep": sleep}
            if interval_s is not None:
                kwargs["interval_s"] = interval_s
            async for page in crawl(
                fetcher, source.url, options=source.options, max_pages=max_pages, **kwargs
            ):
                if page.url == source.url and page.status == "error" and page.note not in GONE:
                    start_failed = True
                # Cut from the page's own blocks, its headings included: its
                # text is kept for reading, not to be parsed again as Markdown.
                cut = (
                    [KbPassage(p.title, p.text) for p in passages(page.title, page.blocks)]
                    if page.status == "indexed"
                    else []
                )
                text = page.text

                def put(s: Any, page: Any = page, cut: list[Any] = cut, text: str = text) -> str:
                    return s.put_kb_page(
                        source.id,
                        url=page.url,
                        title=page.title,
                        text=text,
                        content_hash=page.content_hash,
                        status=page.status,
                        note=page.note,
                        thin=page.thin,
                        passages=cut,
                        max_chunks=limits["kb_chunks"],
                        # Only a page the site says is gone loses its passages.
                        keep_on_error=page.note not in GONE,
                        now=now(),
                    )

                result = await asyncio.to_thread(_in_store, store_factory, put)
                kept.append(result.split(":", 1)[1])
            finished = True
        except LimitReachedError:
            limited = (
                f"{LIMIT_REACHED}: this agent's plan keeps {limits['kb_chunks']} passages; "
                "what was read before the limit is kept"
            )
        except (CrawlFailed, CrawlRefused) as exc:
            await finish(status="error", error=str(exc))
            return "error"
        if finished and not start_failed:
            # Pages the site no longer has go, with their passages.
            await asyncio.to_thread(
                _in_store, store_factory, lambda s: s.drop_kb_docs(source.id, keep=kept)
            )
    outcome = await embed_pending(store_factory, source, org.id, embedder)
    if outcome == "no_key":
        await finish(status="error" if limited else "ready", error=limited or NO_KEY, indexed=True)
        return "error" if limited else "ready"
    if outcome != "done":
        reason = _PAUSED.get(outcome) or (
            f"paused: its passages could not be embedded ({outcome}); "
            "they are searched by their words until they are"
        )
        await finish(
            status="queued",
            error=reason,
            job="embed",
            next_try_at=now() + RETRY_AFTER,
            indexed=True,
        )
        return "paused"
    if limited:
        await finish(status="error", error=limited, job="embed", indexed=True)
        return "error"
    await finish(status="ready", error=None, job="embed", indexed=True)
    return "ready"


async def run_knowledge_loop(
    store_factory: Callable[[], Any],
    *,
    run: Callable[[Any], Awaitable[str]],
    tick_s: float = TICK_S,
    max_ticks: int | None = None,
) -> None:
    """Read each due source, one after another, for as long as the control
    plane runs. Never raises out of a source: it is claimed again when its
    claim goes stale."""
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        ticks += 1
        try:
            source = await asyncio.to_thread(
                _in_store,
                store_factory,
                lambda s: s.claim_kb_source(now=datetime.now(UTC), stale_s=STALE_S),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("knowledge: could not claim a source: %s: %s", type(exc).__name__, exc)
            source = None
        if source is not None:
            try:
                outcome = await run(source)
                _log.info("knowledge source %s: %s", source.id, outcome)
            except Exception as exc:  # noqa: BLE001 - one source's failure is not the loop's
                _log.warning(
                    "knowledge source %s failed: %s: %s", source.id, type(exc).__name__, exc
                )
                failed = f"it could not be read: {type(exc).__name__}"
                # If even this fails, its claim goes stale and it is tried again.
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        _in_store, store_factory, partial(_failed, source.id, failed)
                    )
            continue
        if max_ticks is None or ticks < max_ticks:
            await asyncio.sleep(tick_s)
