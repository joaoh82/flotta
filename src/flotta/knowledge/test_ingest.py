"""Reading sources in the loop (FLOTTA-290, `flotta.knowledge.ingest`).

On SQLite files with a store factory, as the control plane runs it; what the
store does on Postgres is `test_store.py`'s.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from flotta.knowledge.config import LIMIT_REACHED
from flotta.knowledge.crawl import Fetcher
from flotta.knowledge.ingest import NO_KEY, read_upload, run_knowledge_loop, run_source
from flotta.store import FleetStore

PARAGRAPH = "<p>" + "Our refund policy pays you back within thirty days. " * 8 + "</p>"


@pytest.fixture
def fleet(tmp_path):
    path = tmp_path / "fleet.db"

    def factory():
        return FleetStore(path)

    with factory() as store:
        store.create_org("agency-x", "Agency X")
        store.create_client("agency-x", "acme", "Acme")
        store.create_box("eng-a", org="agency-x", client="acme")
    return factory


def _box(fleet):
    with fleet() as store:
        return store.get_box_by_name("eng-a--acme--agency-x")


def _add_site(fleet, url, **options):
    box = _box(fleet)
    with fleet() as store:
        return store.add_kb_url_source(box.id, url=url, options=options, max_sources=10)


def _run(fleet, embedder, *, now=None):
    async def go():
        with fleet() as store:
            source = store.claim_kb_source(now=datetime.now(UTC), stale_s=60)
        assert source is not None
        fetcher = Fetcher(allow_local=True)

        async def no_sleep(_s):
            return None

        try:
            outcome = await run_source(
                fleet, source, embedder=embedder, fetcher=fetcher, sleep=no_sleep
            )
        finally:
            await fetcher.aclose()
        with fleet() as store:
            return outcome, store.kb_source(source.box_id, source.id)

    return asyncio.run(go())


def _reindex(fleet, source):
    with fleet() as store:
        store.requeue_kb_source(source.box_id, source.id, job="crawl")


def test_a_site_is_crawled_embedded_and_recrawled_without_waste(fleet, site, embedder):
    site.html("/", f'<a href="/a">A</a><a href="/b">B</a>{PARAGRAPH}')
    site.html("/a", f"<h1>A</h1>{PARAGRAPH}")
    site.html("/b", f"<h1>B</h1>{PARAGRAPH}")
    source = _add_site(fleet, site.base + "/")
    outcome, after = _run(fleet, embedder)
    assert outcome == "ready" and after.status == "ready" and after.error is None
    assert after.pages == 3 and after.chunks == 3
    first = embedder.embedded
    assert first == 3

    # Again, with / changed and no longer linking to /b: / is embedded
    # again, /a is not, and /b has left the site, so it goes.
    site.html("/", f'<a href="/a">A</a>{PARAGRAPH}<p>And something new.</p>')
    _reindex(fleet, source)
    outcome, after = _run(fleet, embedder)
    assert outcome == "ready" and after.pages == 2 and after.chunks == 2
    with fleet() as store:
        assert sorted(d.url.removeprefix(site.base) for d in store.kb_docs(source.id)) == [
            "/",
            "/a",
        ]
    assert embedder.embedded == first + 1

    # A page that fails for a moment keeps what it had; one that is gone does not.
    site.html("/a", "down", status=503)
    _reindex(fleet, source)
    _run(fleet, embedder)
    with fleet() as store:
        docs = {d.url.removeprefix(site.base): d for d in store.kb_docs(source.id)}
        assert store.kb_source(source.box_id, source.id).chunks == 2
    assert docs["/a"].status == "indexed" and "HTTP 503" in docs["/a"].note
    del site.pages["/a"]
    _reindex(fleet, source)
    _run(fleet, embedder)
    with fleet() as store:
        statuses = {d.url.removeprefix(site.base): d.status for d in store.kb_docs(source.id)}
        assert store.kb_source(source.box_id, source.id).chunks == 1
    assert statuses == {"/": "indexed", "/a": "error"}


def test_a_used_allowance_pauses_and_words_still_find_it(fleet, site, embedder):
    site.html("/", PARAGRAPH)
    _add_site(fleet, site.base + "/")
    embedder.refuse = "capped"
    outcome, after = _run(fleet, embedder)
    assert outcome == "paused" and after.status == "queued" and after.job == "embed"
    assert "allowance" in after.error and after.next_try_at is not None
    with fleet() as store:
        assert store.kb_text_hits(after.box_id, ["refund"], limit=5)
        assert store.claim_kb_source(now=datetime.now(UTC), stale_s=60) is None
    embedder.refuse = None
    with fleet() as store:
        store.requeue_kb_source(after.box_id, after.id, job="embed")
    outcome, after = _run(fleet, embedder)
    assert outcome == "ready" and after.status == "ready"
    assert embedder.embedded == 1 and site.paths().count("/") == 1  # not crawled again


def test_the_passage_cap_ends_in_an_error_that_keeps_what_was_read(fleet, site, embedder):
    with fleet() as store:
        store.set_org_embed_caps("agency-x", {"kb_chunks": 2})
    site.html("/", "".join(f'<a href="/{n}">{n}</a>' for n in range(5)) + PARAGRAPH)
    for n in range(5):
        site.html(f"/{n}", PARAGRAPH)
    _add_site(fleet, site.base + "/")
    outcome, after = _run(fleet, embedder)
    assert outcome == "error" and after.status == "error"
    assert after.error.startswith(LIMIT_REACHED)
    assert after.chunks == 2 and embedder.embedded == 2


def test_with_no_model_key_a_source_is_ready_for_words_alone(fleet, site, embedder):
    site.html("/", PARAGRAPH)
    _add_site(fleet, site.base + "/")
    embedder.refuse = "no_key"
    outcome, after = _run(fleet, embedder)
    assert outcome == "ready" and after.status == "ready" and after.error == NO_KEY


def test_an_org_that_is_not_active_is_not_read(tmp_path, site, embedder):
    path = tmp_path / "held.db"

    def factory():
        return FleetStore(path)

    with factory() as store:
        store.create_org("held", "Held")
        store.create_client("held", "acme", "Acme")
        box = store.create_box("eng-h", org="held", client="acme")
        store.add_kb_url_source(box.id, url=site.base + "/", options={}, max_sources=10)
        store.suspend_org("held", reason="test")
    site.html("/", PARAGRAPH)
    outcome, after = _run(factory, embedder)
    assert outcome == "paused" and after.status == "queued" and "not active" in after.error
    assert site.hits == []


def test_a_file_is_embedded_by_the_loop(fleet, embedder):
    box = _box(fleet)
    kind, docs = read_upload(b"# Hours\n\nOpen nine to five.", "hours.md", max_mb=1)
    with fleet() as store:
        store.add_kb_file_source(
            box.id, name="hours.md", size=30, docs=docs, max_sources=5, max_chunks=50
        )
    outcome, after = _run(fleet, embedder)
    assert (kind, outcome, after.status, embedder.embedded) == ("text", "ready", "ready", 1)


def test_the_loop_survives_a_source_that_fails(fleet, site):
    site.html("/", PARAGRAPH)
    source = _add_site(fleet, site.base + "/")

    async def explode(_source):
        raise RuntimeError("boom")

    asyncio.run(run_knowledge_loop(fleet, run=explode, tick_s=0, max_ticks=2))
    with fleet() as store:
        after = store.kb_source(source.box_id, source.id)
    assert after.status == "error" and "RuntimeError" in after.error


def test_a_crawled_page_is_cut_under_its_headings(fleet, site, embedder):
    # Its headings name its passages, and a `#` line in its code is text,
    # not a heading: the passages come from the page, not from its text.
    site.html(
        "/",
        "<title>Shop</title><h1>Pricing</h1><h2>Refunds</h2>"
        f"{PARAGRAPH}<pre># install\npip x</pre>",
    )
    source = _add_site(fleet, site.base + "/")
    outcome, _ = _run(fleet, embedder)
    assert outcome == "ready"
    with fleet() as store:
        rows = store._conn.execute(
            "SELECT title, text FROM kb_chunks WHERE source_id = ? ORDER BY ord", (source.id,)
        ).fetchall()
    assert [r["title"] for r in rows] == ["Shop > Pricing > Refunds"]
    assert "# install" in rows[0]["text"]


def test_a_start_page_that_fails_for_a_moment_drops_nothing(fleet, site, embedder):
    site.html("/", f'<a href="/a">A</a>{PARAGRAPH}')
    site.html("/a", f"<h1>A</h1>{PARAGRAPH}")
    source = _add_site(fleet, site.base + "/")
    _run(fleet, embedder)
    # Down for a moment: the pages it links to were not seen this time, which
    # is not the same as gone.
    site.html("/", "down", status=503)
    _reindex(fleet, source)
    _run(fleet, embedder)
    with fleet() as store:
        assert store.kb_source(source.box_id, source.id).pages == 2
        assert sorted(d.url.removeprefix(site.base) for d in store.kb_docs(source.id)) == [
            "/",
            "/a",
        ]
