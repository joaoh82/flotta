"""The knowledge base's rows (FLOTTA-290, `FleetStore.*kb*`), on every engine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from flotta.gateway.fake import fake_vector
from flotta.store import KbPassage, KbSourceExists, LimitReachedError, UnknownEntityError

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _box(store, name="eng-a", org="agency-x"):
    if store.get_org(org) is None:
        store.create_org(org, org)
        store.create_client(org, "acme", "Acme")
    return store.create_box(name, org=org, client="acme")


def _file(store, box, passages, *, name="help.md", max_chunks=100, max_sources=10):
    cut = [KbPassage(f"Help > {t}", body) for t, body in passages]
    return store.add_kb_file_source(
        box.id,
        name=name,
        size=123,
        docs=[("Help", None, "\n\n".join(b for _, b in passages), cut)],
        max_sources=max_sources,
        max_chunks=max_chunks,
        now=NOW,
    )


def _embed_all(store, source):
    waiting = store.kb_chunks_to_embed(source.id, limit=100)
    store.set_kb_embeddings([(cid, fake_vector(f"{t}\n\n{x}")) for cid, t, x in waiting])


def test_a_file_is_kept_whole_and_its_passages_wait_for_embedding(store):
    box = _box(store)
    source = _file(store, box, [("Refunds", "Refunds within 30 days."), ("Hours", "Nine to five.")])
    assert (source.kind, source.status, source.job, source.chunks, source.pages) == (
        "file",
        "queued",
        "embed",
        2,
        1,
    )
    assert store.kb_usage(box.id) == {
        "sources": 1,
        "pages": 1,
        "chunks": 2,
        "embedded": 0,
        "bytes": 123,
    }
    assert len(store.kb_chunks_to_embed(source.id, limit=10)) == 2
    _embed_all(store, source)
    assert store.kb_chunks_to_embed(source.id, limit=10) == []
    assert store.kb_usage(box.id)["embedded"] == 2


def test_a_file_past_the_passage_cap_is_refused_whole(store):
    box = _box(store)
    _file(store, box, [("A", "one"), ("B", "two")], max_chunks=3)
    with pytest.raises(LimitReachedError) as caught:
        _file(store, box, [("C", "three"), ("D", "four")], name="more.md", max_chunks=3)
    assert caught.value.kind == "kb_chunks"
    assert store.kb_usage(box.id)["sources"] == 1 and store.kb_usage(box.id)["chunks"] == 2


def test_sources_are_capped_and_a_site_is_added_once(store):
    box = _box(store)
    store.add_kb_url_source(box.id, url="https://a.example/", options={}, max_sources=2, now=NOW)
    with pytest.raises(KbSourceExists):
        store.add_kb_url_source(
            box.id, url="https://a.example/", options={}, max_sources=2, now=NOW
        )
    store.add_kb_url_source(box.id, url="https://b.example/", options={}, max_sources=2, now=NOW)
    with pytest.raises(LimitReachedError) as caught:
        store.add_kb_url_source(
            box.id, url="https://c.example/", options={}, max_sources=2, now=NOW
        )
    assert caught.value.kind == "kb_sources"


def test_a_claim_is_one_process_and_a_stale_claim_is_taken_again(store):
    box = _box(store)
    source = store.add_kb_url_source(
        box.id, url="https://a.example/", options={}, max_sources=5, now=NOW
    )
    claimed = store.claim_kb_source(now=NOW, stale_s=60)
    assert claimed is not None and claimed.id == source.id and claimed.status == "crawling"
    assert store.claim_kb_source(now=NOW + timedelta(seconds=30), stale_s=60) is None
    again = store.claim_kb_source(now=NOW + timedelta(seconds=120), stale_s=60)
    assert again is not None and again.id == source.id


def test_a_paused_source_waits_until_its_time(store):
    box = _box(store)
    source = store.add_kb_url_source(
        box.id, url="https://a.example/", options={}, max_sources=5, now=NOW
    )
    store.claim_kb_source(now=NOW, stale_s=60)
    store.finish_kb_source(
        source.id,
        status="queued",
        error="paused",
        job="embed",
        next_try_at=NOW + timedelta(hours=1),
    )
    assert store.claim_kb_source(now=NOW + timedelta(minutes=30), stale_s=60) is None
    assert store.claim_kb_source(now=NOW + timedelta(hours=2), stale_s=60) is not None


def test_an_unchanged_page_keeps_its_passages_and_a_vanished_one_goes(store):
    box = _box(store)
    source = store.add_kb_url_source(
        box.id, url="https://a.example/", options={}, max_sources=5, now=NOW
    )

    def put(url, text):
        return store.put_kb_page(
            source.id,
            url=url,
            title=url,
            text=text,
            content_hash=f"h-{text}",
            status="indexed",
            note="",
            thin=False,
            passages=[KbPassage(url, text)],
            max_chunks=100,
            now=NOW,
        )

    first = put("https://a.example/one", "one")
    put("https://a.example/two", "two")
    _embed_all(store, store.kb_source(box.id, source.id))
    again = put("https://a.example/one", "one")
    assert first.startswith("kept:") and again == "unchanged:" + first.split(":", 1)[1]
    assert store.kb_usage(box.id)["embedded"] == 2
    assert store.drop_kb_docs(source.id, keep=[first.split(":", 1)[1]]) == 1
    assert [d.url for d in store.kb_docs(source.id)] == ["https://a.example/one"]
    assert store.kb_usage(box.id)["chunks"] == 1


def test_words_and_vectors_find_only_this_agents_passages(store):
    mine, theirs = _box(store, "eng-a"), _box(store, "eng-b", org="agency-y")
    passages = [
        ("Refunds", "Refunds are paid within thirty days."),
        ("Hours", "Open nine to five."),
    ]
    for box in (mine, theirs):
        _embed_all(store, _file(store, box, passages))
    hits = store.kb_text_hits(mine.id, ["refunds"], limit=5)
    assert len(hits) == 1
    found = store.kb_passages(mine.id, hits)
    assert found[hits[0]]["text"].startswith("Refunds are paid")
    assert store.kb_passages(theirs.id, hits) == {}
    near = store.kb_vector_hits(
        mine.id, fake_vector("refunds paid thirty days"), limit=5, minimum=0.2
    )
    assert near and near[0][0] == hits[0]
    assert all(store.kb_passages(mine.id, [cid]) for cid, _ in near)


def test_deleting_a_source_and_tearing_down_an_agent_forget_it(store):
    box = _box(store)
    source = _file(store, box, [("A", "alpha words"), ("B", "beta words")])
    other = _file(store, box, [("C", "gamma words")], name="b.md")
    assert store.delete_kb_source(box.id, source.id)
    assert not store.delete_kb_source(box.id, source.id)
    assert store.kb_text_hits(box.id, ["alpha"], limit=5) == []
    assert store.kb_text_hits(box.id, ["gamma"], limit=5)
    store.update_box_status(box.id, "torn_down")
    assert store.kb_sources(box.id) == [] and store.kb_source(box.id, other.id) is None
    assert store.kb_text_hits(box.id, ["gamma"], limit=5) == []


def test_vectors_are_compared_in_postgres_wherever_pgvector_is_offered(store):
    """The migration turns pgvector on when the server has it, and only then;
    without it, embeddings are bytes compared in Python. Either way the same
    search finds the same passage (the test above)."""
    if not store.is_postgres:
        assert store.kb_vectors_in_sql() is False
        return
    offered = store._conn.execute(
        "SELECT COUNT(*) AS n FROM pg_available_extensions WHERE name = 'vector'"
    ).fetchone()["n"]
    assert store.kb_vectors_in_sql() is bool(offered)


def test_purging_a_closed_org_removes_every_row_of_its_knowledge(store):
    box = _box(store)
    _embed_all(store, _file(store, box, [("A", "alpha words"), ("B", "beta words")]))
    store.add_kb_url_source(box.id, url="https://a.example/", options={}, max_sources=10)
    other = _box(store, "eng-b", org="agency-y")
    _file(store, other, [("C", "alpha words")])
    # A teardown forgets an agent's knowledge itself; the purge is the
    # backstop for rows that outlived one, so the box is marked gone by hand.
    store._conn.execute("UPDATE boxes SET status = 'torn_down' WHERE id = ?", (box.id,))
    store.close_org("agency-x", by="operator")
    store.purge_org("agency-x")
    for table in ("kb_sources", "kb_docs", "kb_chunks"):
        left = store._conn.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE box_id = ?", (box.id,)
        ).fetchone()["n"]
        assert left == 0, table
    assert store.kb_text_hits(other.id, ["alpha"], limit=5)
    if not store.is_postgres:
        held = store._conn.execute("SELECT COUNT(*) AS n FROM kb_fts").fetchone()["n"]
        assert held == store._conn.execute("SELECT COUNT(*) AS n FROM kb_chunks").fetchone()["n"]


def test_a_file_is_not_cut_again_while_the_loop_holds_it(store):
    box = _box(store)
    source = _file(store, box, [("One", "First words.")])
    assert store.claim_kb_source(now=NOW, stale_s=60).id == source.id
    again = {source.id: [KbPassage("Help", "Other words.")]}
    assert store.replace_kb_chunks(box.id, source.id, again, max_chunks=100) is False
    assert [t for _, _, t in store.kb_chunks_to_embed(source.id, limit=10)] == ["First words."]


def test_a_page_for_a_source_deleted_meanwhile_is_not_kept(store):
    box = _box(store)
    source = store.add_kb_url_source(
        box.id, url="https://a.example/", options={}, max_sources=5, now=NOW
    )
    store.delete_kb_source(box.id, source.id)
    with pytest.raises(UnknownEntityError):
        store.put_kb_page(
            source.id,
            url="https://a.example/",
            title="A",
            text="Words.",
            content_hash="h",
            status="indexed",
            note="",
            thin=False,
            passages=[KbPassage("A", "Words.")],
            max_chunks=100,
        )
    assert store.kb_usage(box.id)["chunks"] == 0


def test_a_long_crawl_keeps_its_claim_with_each_page(store):
    box = _box(store)
    source = store.add_kb_url_source(
        box.id, url="https://a.example/", options={}, max_sources=5, now=NOW
    )
    store.claim_kb_source(now=NOW, stale_s=60)
    store.put_kb_page(
        source.id,
        url="https://a.example/",
        title="A",
        text="Words.",
        content_hash="h",
        status="indexed",
        note="",
        thin=False,
        passages=[KbPassage("A", "Words.")],
        max_chunks=100,
        now=NOW + timedelta(seconds=100),
    )
    assert store.claim_kb_source(now=NOW + timedelta(seconds=120), stale_s=60) is None
