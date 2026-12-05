"""Hybrid retrieval with citations (FLOTTA-290, `flotta.knowledge.search`)."""

from __future__ import annotations

import asyncio

from flotta.gateway.fake import fake_vector
from flotta.knowledge.ingest import read_upload
from flotta.knowledge.search import MAX_TERMS, SNIPPET_CHARS, fuse, search, search_store, terms
from flotta.store import FleetStore, KbPassage

HELP = (
    "# Acme help\n\n## Refunds\n\nRefunds are paid back within thirty days of purchase.\n\n"
    "## Opening hours\n\nThe shop is open from nine to five, Monday to Friday.\n\n"
    "## Delivery\n\nParcels arrive in two to four working days.\n"
)


def _fleet(tmp_path):
    path = tmp_path / "fleet.db"

    def factory():
        return FleetStore(path)

    with factory() as store:
        for org in ("agency-x", "agency-y"):
            store.create_org(org, org)
            store.create_client(org, "acme", "Acme")
        mine = store.create_box("eng-a", org="agency-x", client="acme")
        theirs = store.create_box("eng-b", org="agency-y", client="acme")
        for box in (mine, theirs):
            _, docs = read_upload(HELP.encode(), "help.md", max_mb=1)
            source = store.add_kb_file_source(
                box.id, name="help.md", size=len(HELP), docs=docs, max_sources=5, max_chunks=50
            )
            waiting = store.kb_chunks_to_embed(source.id, limit=50)
            store.set_kb_embeddings([(c, fake_vector(f"{t}\n\n{x}")) for c, t, x in waiting])
        site = store.add_kb_url_source(
            mine.id, url="https://acme.example/", options={}, max_sources=5
        )
        store.put_kb_page(
            site.id,
            url="https://acme.example/returns",
            title="Returns",
            text="Returns are free within thirty days.",
            content_hash="h",
            status="indexed",
            note="",
            thin=False,
            passages=[KbPassage("Returns", "Returns are free within thirty days.")],
            max_chunks=50,
        )
    return factory, mine, theirs


def test_terms_are_words_only_so_no_query_syntax_gets_through():
    found = terms('Refund* OR "x" NEAR(ab cd) col:umn ^boost')
    assert all(t.isalnum() for t in found)
    assert "refund" in found and "near" in found and "col" in found
    assert len(terms(" ".join(f"w{n}" for n in range(100)))) == MAX_TERMS
    assert terms("a I x") == []


def test_reciprocal_rank_fusion_favours_what_both_lists_found():
    fused = [item for item, _ in fuse(["a", "b", "c"], ["c", "d"])]
    assert fused[0] == "c" and set(fused) == {"a", "b", "c", "d"}


def test_a_question_finds_the_passage_with_a_citation(tmp_path):
    factory, mine, _ = _fleet(tmp_path)
    with factory() as store:
        results = search_store(
            store, mine.id, "When is the shop open?", fake_vector("When is the shop open?")
        )
    top = results[0]
    assert set(top) == {"n", "source_id", "title", "url", "file_name", "page", "snippet", "score"}
    assert top["n"] == 1 and "nine to five" in top["snippet"]
    assert top["file_name"] == "help.md" and top["url"] is None
    assert top["title"] == "Acme help > Opening hours"
    assert [r["n"] for r in results] == list(range(1, len(results) + 1))


def test_a_page_is_cited_by_its_stored_address(tmp_path):
    factory, mine, _ = _fleet(tmp_path)
    with factory() as store:
        results = search_store(store, mine.id, "are returns free", None)
    top = results[0]
    assert top["url"] == "https://acme.example/returns" and top["file_name"] is None


def test_words_alone_answer_when_there_is_no_vector(tmp_path):
    factory, mine, _ = _fleet(tmp_path)
    with factory() as store:
        results = search_store(store, mine.id, "parcels delivery", None, k=1)
    assert len(results) == 1 and "Parcels arrive" in results[0]["snippet"]


def test_another_agents_knowledge_is_never_returned(tmp_path):
    factory, mine, theirs = _fleet(tmp_path)
    with factory() as store:
        ours = search_store(store, mine.id, "returns", fake_vector("returns"), k=20)
        others = search_store(store, theirs.id, "returns", fake_vector("returns"), k=20)
        mine_sources = {s.id for s in store.kb_sources(mine.id)}
        their_sources = {s.id for s in store.kb_sources(theirs.id)}
    assert {r["source_id"] for r in ours} <= mine_sources
    assert {r["source_id"] for r in others} <= their_sources
    assert not any(r["url"] for r in others)


def test_search_embeds_the_question_and_survives_a_failed_embedding(tmp_path):
    factory, mine, _ = _fleet(tmp_path)
    asked: list[str] = []

    async def embed(query):
        asked.append(query)
        return fake_vector(query)

    async def broken(_query):
        raise RuntimeError("down")

    results = asyncio.run(search(factory, mine.id, "  refunds  ", embed_query=embed))
    assert asked == ["refunds"] and "Refunds are paid" in results[0]["snippet"]
    assert asyncio.run(search(factory, mine.id, "refunds", embed_query=broken))
    assert asyncio.run(search(factory, mine.id, "   ")) == []


def test_snippets_are_cut(tmp_path):
    factory, mine, _ = _fleet(tmp_path)
    long = "word " * 2000
    with factory() as store:
        _, docs = read_upload(f"# Long\n\nzebra {long}".encode(), "long.md", max_mb=1)
        store.add_kb_file_source(
            mine.id, name="long.md", size=1, docs=docs, max_sources=5, max_chunks=50
        )
        results = search_store(store, mine.id, "zebra", None)
    assert results and len(results[0]["snippet"]) <= SNIPPET_CHARS
