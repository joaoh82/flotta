"""Hybrid retrieval over one agent's knowledge, with citations (FLOTTA-290).

`search` is what the embed service (FLOTTA-289) gives its model as the one
tool, and what the agency's test route calls. The agent is the caller's to
name, taken from a visitor's session on the server: never from a request's
body or from the model. It reads, and nothing here writes.

Two lists of candidates, `CANDIDATES` each: the passages nearest the question
by cosine (those under `MIN_SIMILARITY` dropped), and the passages that hold
its words, ranked by the engine's full-text score. They are merged by
reciprocal rank fusion (each list adds `1 / (RRF_K + rank)`), and the best `k`
are returned, each with what a citation needs. The link is the page's stored
address, never anything a model wrote.

With no embedding of the question (no key, the allowance used, the provider
down), the words alone answer: a slower month is not a broken search.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

CANDIDATES = 20
RRF_K = 60
MIN_SIMILARITY = 0.2
SNIPPET_CHARS = 800
QUERY_CHARS = 2_000
MAX_TERMS = 24
DEFAULT_K = 5
MAX_K = 20

_TERM = re.compile(r"[^\W_]+")

#: What a search embeds its question with: a vector, or None to use words only.
EmbedQuery = Callable[[str], Awaitable[Sequence[float] | None]]


def terms(query: str) -> list[str]:
    """The words of a question the full-text index is asked for, lowercase,
    each once, at most `MAX_TERMS`. Letters and digits only: nothing of the
    engines' query syntax can get through."""
    found: list[str] = []
    for match in _TERM.finditer(query.lower()):
        word = match.group(0)
        if len(word) >= 2 and word not in found:
            found.append(word)
        if len(found) == MAX_TERMS:
            break
    return found


def fuse(*ranked: Sequence[str]) -> list[tuple[str, float]]:
    """Reciprocal rank fusion of ranked id lists: best first."""
    scores: dict[str, float] = {}
    for listed in ranked:
        for rank, item in enumerate(listed, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (RRF_K + rank)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


def snippet(text: str) -> str:
    if len(text) <= SNIPPET_CHARS:
        return text
    head = text[: SNIPPET_CHARS - 1]
    space = head.rfind(" ")
    if space > SNIPPET_CHARS // 2:
        head = head[:space]
    return head.rstrip() + "…"


def search_store(
    store: Any,
    box_id: str,
    query: str,
    vector: Sequence[float] | None,
    *,
    k: int = DEFAULT_K,
) -> list[dict[str, Any]]:
    """The best `k` passages of `box_id`'s knowledge for `query`, as citations:
    `{n, source_id, title, url, file_name, page, snippet, score}`."""
    k = max(1, min(int(k), MAX_K))
    text_ids = store.kb_text_hits(box_id, terms(query[:QUERY_CHARS]), limit=CANDIDATES)
    vector_ids = (
        [
            chunk_id
            for chunk_id, _ in store.kb_vector_hits(
                box_id, vector, limit=CANDIDATES, minimum=MIN_SIMILARITY
            )
        ]
        if vector is not None
        else []
    )
    best = fuse(vector_ids, text_ids)[:k]
    passages = store.kb_passages(box_id, [chunk_id for chunk_id, _ in best])
    results: list[dict[str, Any]] = []
    for chunk_id, score in best:
        found = passages.get(chunk_id)
        if found is None:
            continue
        is_file = found["kind"] == "file"
        results.append(
            {
                "n": len(results) + 1,
                "source_id": found["source_id"],
                "title": found["title"],
                "url": None if is_file else found["url"],
                "file_name": found["name"] if is_file else None,
                "page": found["page"],
                "snippet": snippet(found["text"]),
                "score": round(score, 6),
            }
        )
    return results


async def search(
    store_factory: Callable[[], Any],
    box_id: str,
    query: str,
    k: int = DEFAULT_K,
    *,
    embed_query: EmbedQuery | None = None,
) -> list[dict[str, Any]]:
    """`search_store`, embedding the question first when it can. A refused or
    failed embedding leaves the words to answer."""
    query = (query or "").strip()[:QUERY_CHARS]
    if not query:
        return []
    vector = None
    if embed_query is not None:
        try:
            vector = await embed_query(query)
        except Exception:  # noqa: BLE001 - the words still answer
            vector = None

    def run() -> list[dict[str, Any]]:
        store = store_factory()
        try:
            return search_store(store, box_id, query, vector, k=k)
        finally:
            store.close()

    return await asyncio.to_thread(run)
