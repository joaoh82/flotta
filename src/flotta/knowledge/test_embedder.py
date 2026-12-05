"""Embedding on the fleet's key, within an allowance (FLOTTA-290)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from flotta.gateway.fake import FAKE_EMBED_MODEL, FAKE_EMBED_PRICE, fake_embeddings
from flotta.knowledge.embedder import PURPOSE, ProviderEmbedder, admit, vectors_in
from flotta.store import FleetStore

ENV = {"FLOTTA_EUR_PER_USD": "1", "FLOTTA_KNOWLEDGE_MODEL": FAKE_EMBED_MODEL}


@pytest.fixture
def fleet(tmp_path):
    path = tmp_path / "fleet.db"

    def factory():
        return FleetStore(path)

    with factory() as store:
        store.create_org("agency-x", "Agency X")
        store.refresh_prices([FAKE_EMBED_PRICE])
    return factory


def _embedder(fleet, handler, env=ENV, base="https://models.example/v1"):
    return ProviderEmbedder(
        fleet, base_url=base, api_key="k", transport=httpx.MockTransport(handler), env=env
    )


def _upstream(sent):
    def handler(request):
        body = json.loads(request.content)
        sent.append((str(request.url), request.headers["authorization"], body))
        return httpx.Response(200, json=fake_embeddings(body))

    return handler


def _embed(embedder, texts):
    async def go():
        try:
            return await embedder.embed("agency-x", texts)
        finally:
            await embedder.aclose()

    return asyncio.run(go())


def test_texts_are_embedded_in_batches_and_each_call_is_counted(fleet):
    sent: list = []
    vectors = _embed(_embedder(fleet, _upstream(sent)), [f"text {n}" for n in range(70)])
    assert len(vectors) == 70 and all(len(v) == 512 for v in vectors)
    assert [len(b["input"]) for _, _, b in sent] == [64, 6]
    assert all(u == "https://models.example/v1/embeddings" for u, _, _ in sent)
    assert all(b["dimensions"] == 512 and b["model"] == FAKE_EMBED_MODEL for _, _, b in sent)
    with fleet() as store:
        spend = store.architect_spend(
            "agency-x", since=datetime(2000, 1, 1, tzinfo=UTC), purpose=PURPOSE
        )
        architect = store.architect_spend("agency-x", since=datetime(2000, 1, 1, tzinfo=UTC))
    assert spend.eur_nano > 0 and spend.unpriced == 0
    assert architect.eur_nano == 0  # its own allowance, not the Architect's


def test_past_the_monthly_allowance_nothing_is_sent(fleet):
    sent: list = []
    env = {**ENV, "FLOTTA_KNOWLEDGE_MONTHLY_EUR": "0.0000001"}
    assert len(_embed(_embedder(fleet, _upstream(sent), env), ["one text " * 50])) == 1
    assert _embed(_embedder(fleet, _upstream(sent), env), ["two"]) == "capped"
    assert len(sent) == 1


def test_no_key_no_rate_or_no_price_sends_nothing(fleet):
    sent: list = []
    keyless = ProviderEmbedder(fleet, base_url="https://models.example/v1", api_key="", env=ENV)
    assert _embed(keyless, ["x"]) == "no_key"
    assert _embed(_embedder(fleet, _upstream(sent), {"FLOTTA_KNOWLEDGE_MODEL": "m"}), ["x"]) in (
        "no_rate",
        "no_price",
    )
    assert (
        _embed(_embedder(fleet, _upstream(sent), {**ENV, "FLOTTA_KNOWLEDGE_MODEL": "x/y"}), ["x"])
        == "no_price"
    )
    assert sent == []


def test_a_refusal_or_an_unreadable_answer_is_a_word_and_is_still_counted(fleet):
    def refused(_request):
        return httpx.Response(429, json={"error": "slow down"})

    def short(_request):
        return httpx.Response(200, json={"data": [], "usage": {"prompt_tokens": 3}})

    assert _embed(_embedder(fleet, refused), ["x"]) == "refused"
    assert _embed(_embedder(fleet, short), ["x"]) == "unreadable"
    with fleet() as store:
        rows = store._conn.execute(
            "SELECT status, tokens_in FROM architect_usage WHERE purpose = ?",
            (PURPOSE,),
        ).fetchall()
    assert sorted((r["status"], r["tokens_in"]) for r in rows) == [(200, 3), (429, 0)]


def test_vectors_are_read_in_order_and_cut_to_512():
    body = {
        "data": [
            {"index": 1, "embedding": [0.0, 2.0] + [0.0] * 1534},
            {"index": 0, "embedding": [3.0] + [0.0] * 1535},
        ]
    }
    first, second = vectors_in(body, 2)
    assert len(first) == 512 and first[0] == pytest.approx(1.0)
    assert second[1] == pytest.approx(1.0)
    assert vectors_in(body, 3) is None
    assert vectors_in({"data": [{"index": 0, "embedding": [float("nan")] * 512}]}, 1) is None
    assert vectors_in({"data": [{"index": 0, "embedding": [0.0] * 512}]}, 1) is None


def test_admit_says_why_not_in_a_word(fleet):
    with fleet() as store:
        assert admit(store, "agency-x", now=datetime.now(UTC), cost_is_reported=False, env={}) in (
            "no_rate",
            "no_price",
        )
        admitted = admit(store, "agency-x", now=datetime.now(UTC), cost_is_reported=False, env=ENV)
    assert not isinstance(admitted, str) and admitted.model == FAKE_EMBED_MODEL
