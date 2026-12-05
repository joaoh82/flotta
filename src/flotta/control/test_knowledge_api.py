"""The agency's knowledge routes on the control plane (FLOTTA-290).

The tenant 404 for another org's agent is swept with every box route in
`test_tenancy.py`; this file is what is particular to knowledge: a client's
people and the embed host manage none of it, uploads are checked by their
bytes and size, sites by their address, the plan's caps answer 402, and a
search answers citations, by words alone when there is no model key.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from flotta.auth import (
    SCOPE_BOX_CHAT,
    SCOPE_EMBED_TICKET,
    SCOPE_FLEET_READ,
    SCOPE_FLEET_WRITE,
    SCOPE_ORG_ADMIN,
    mint,
)
from flotta.control.app import create_app
from flotta.control.test_app import _uncatalogued, _unchecked
from flotta.gateway.fake import FAKE_EMBED_MODEL, FAKE_EMBED_PRICE, fake_embeddings
from flotta.knowledge.conftest import _pdf, site  # noqa: F401 - `site` is a fixture
from flotta.store import FleetStore

KEY = "a-signing-key-for-knowledge-api-tests"
BOX = "support--acme--agency-x"
HELP = b"# Acme help\n\n## Refunds\n\nRefunds are paid back within thirty days.\n"


def _bearer(scopes, **claims):
    return {"Authorization": f"Bearer {mint(subject='someone', scopes=scopes, key=KEY, **claims)}"}


OWNER = _bearer(
    {SCOPE_FLEET_READ, SCOPE_FLEET_WRITE, SCOPE_BOX_CHAT, SCOPE_ORG_ADMIN}, org="agency-x"
)
CLIENT_USER = _bearer({SCOPE_FLEET_READ, SCOPE_BOX_CHAT}, org="agency-x", client="acme")
CLIENT_MEMBER = _bearer({SCOPE_FLEET_READ, SCOPE_FLEET_WRITE}, org="agency-x", client="acme")
EMBED_HOST = _bearer({SCOPE_EMBED_TICKET})


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    for name in (
        "FLOTTA_ARCHITECT_API_KEY",
        "FLOTTA_MODEL_BASE_URL",
        "FLOTTA_ALLOW_LOCAL_CRAWL",
        "FLOTTA_KNOWLEDGE_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "fleet.db"
    with FleetStore(path) as store:
        store.create_org("agency-x", "Agency X")
        store.create_client("agency-x", "acme", "Acme")
        box = store.create_box("support", org="agency-x", client="acme")
        store.update_box_status(box.id, "running", endpoint="fly://flotta-support/m1")
    return path


def _app(fleet, **kwargs):
    return create_app(
        store_factory=lambda: FleetStore(fleet),
        run_loop=False,
        background=False,
        signing_key=KEY,
        reachable=_unchecked,
        known_model=_uncatalogued,
        **kwargs,
    )


@pytest.fixture
def api(fleet):
    with TestClient(_app(fleet)) as client:
        yield client


def _box_id(fleet):
    with FleetStore(fleet) as store:
        return store.get_box_by_name(BOX).id


def _upload(api, data, name="help.md", headers=OWNER, box=BOX):
    return api.post(
        f"/api/boxes/{box}/knowledge/files", files={"file": (name, data)}, headers=headers
    )


def _read_queued(app, fleet):
    """What the loop does with every queued source, run here."""
    from datetime import UTC, datetime

    async def go():
        outcomes = []
        while True:
            with FleetStore(fleet) as store:
                source = store.claim_kb_source(now=datetime.now(UTC), stale_s=60)
            if source is None:
                return outcomes
            outcomes.append(await app.state.read_knowledge_source(source))

    return asyncio.run(go())


def test_an_empty_knowledge_base_shows_its_caps(api):
    body = api.get(f"/api/boxes/{BOX}/knowledge", headers=OWNER).json()
    assert body["sources"] == []
    assert body["used"] == {"sources": 0, "pages": 0, "chunks": 0, "embedded": 0, "bytes": 0}
    assert body["caps"] == {
        "kb_chunks": 5000,
        "kb_sources": 30,
        "crawl_pages": 500,
        "kb_file_mb": 10,
    }


@pytest.mark.parametrize("who", [CLIENT_USER, CLIENT_MEMBER])
def test_a_clients_people_manage_no_knowledge(api, who):
    assert api.get(f"/api/boxes/{BOX}/knowledge", headers=who).status_code == 403
    assert _upload(api, HELP, headers=who).status_code == 403
    response = api.post(
        f"/api/boxes/{BOX}/knowledge/search", json={"query": "refunds"}, headers=who
    )
    assert response.status_code == 403


def test_the_embed_host_reads_no_knowledge(api):
    for method, path, body in (
        ("GET", "/knowledge", None),
        ("POST", "/knowledge/search", {"query": "refunds"}),
    ):
        response = api.request(method, f"/api/boxes/{BOX}{path}", json=body, headers=EMBED_HOST)
        assert response.status_code == 403


def test_an_upload_is_kept_as_text_and_searched(api, fleet):
    response = _upload(api, HELP)
    assert response.status_code == 202, response.text
    source = response.json()["source"]
    assert response.json()["type"] == "text"
    assert (source["kind"], source["name"], source["status"], source["chunks"]) == (
        "file",
        "help.md",
        "queued",
        1,
    )
    pages = api.get(f"/api/boxes/{BOX}/knowledge/{source['id']}", headers=OWNER).json()["pages"]
    assert [(p["title"], p["status"]) for p in pages] == [("Acme help", "indexed")]
    found = api.post(
        f"/api/boxes/{BOX}/knowledge/search", json={"query": "refunds"}, headers=OWNER
    ).json()
    assert found["words_only"] is True
    assert found["results"][0]["file_name"] == "help.md"
    assert "thirty days" in found["results"][0]["snippet"]


def test_a_pdf_upload_reads_its_pages(api):
    response = _upload(api, _pdf(["Refunds\nWithin 30 days.", "Hours\nNine to five."]), "x.bin")
    assert response.status_code == 202 and response.json()["type"] == "pdf"
    assert response.json()["source"]["pages"] == 2


@pytest.mark.parametrize(
    ("data", "name", "status", "words"),
    [
        (b"MZ\x90\x00\x03binary", "help.pdf", 422, "not text"),
        (_pdf([None]), "scan.pdf", 422, "scanned"),
        (b"", "empty.md", 422, "empty"),
    ],
)
def test_an_upload_that_cannot_be_read_is_refused(api, data, name, status, words):
    response = _upload(api, data, name)
    assert response.status_code == status and words in response.json()["detail"]
    assert api.get(f"/api/boxes/{BOX}/knowledge", headers=OWNER).json()["sources"] == []


def test_an_upload_past_the_plans_file_size_is_refused(api, fleet):
    with FleetStore(fleet) as store:
        store.set_org_embed_caps("agency-x", {"kb_file_mb": 1})
    response = _upload(api, b"a " * (600 * 1024))
    assert response.status_code == 413 and "1 MB" in response.json()["detail"]


def test_an_upload_that_is_not_multipart_is_refused(api):
    response = api.post(f"/api/boxes/{BOX}/knowledge/files", content=HELP, headers=OWNER)
    assert response.status_code == 422


def test_the_plans_caps_answer_402(api, fleet):
    with FleetStore(fleet) as store:
        store.set_org_embed_caps("agency-x", {"kb_sources": 1, "kb_chunks": 1})
    assert _upload(api, HELP).status_code == 202
    response = _upload(api, HELP, "again.md")
    assert response.status_code == 402
    response = api.post(
        f"/api/boxes/{BOX}/knowledge/urls", json={"url": "https://a.example/"}, headers=OWNER
    )
    assert response.status_code == 402


@pytest.mark.parametrize(
    "url",
    ["http://a.example/", "https://127.0.0.1/", "https://10.0.0.1/admin", "https://localhost/"],
)
def test_a_site_must_be_https_on_a_public_address(api, url):
    response = api.post(f"/api/boxes/{BOX}/knowledge/urls", json={"url": url}, headers=OWNER)
    assert response.status_code == 422


def test_a_site_is_added_once_and_its_options_checked(api):
    path = f"/api/boxes/{BOX}/knowledge/urls"
    body = {"url": "https://a.example/docs", "max_pages": 50, "include": ["/docs/*"]}
    response = api.post(path, json=body, headers=OWNER)
    assert response.status_code == 202
    source = response.json()["source"]
    assert source["status"] == "queued" and source["options"]["max_pages"] == 50
    assert api.post(path, json=body, headers=OWNER).status_code == 409
    bad = {"url": "https://b.example/", "max_pages": -1}
    assert api.post(path, json=bad, headers=OWNER).status_code == 422


def test_a_site_is_crawled_by_the_loop_and_searched(fleet, site, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FLOTTA_ALLOW_LOCAL_CRAWL", "1")
    site.html("/", '<h1>Returns</h1><p>Returns are free within thirty days.</p><a href="/x">x</a>')
    site.html("/x", "<p>Another page about delivery.</p>")
    app = _app(fleet)
    with TestClient(app) as api:
        response = api.post(
            f"/api/boxes/{BOX}/knowledge/urls", json={"url": site.base + "/"}, headers=OWNER
        )
        assert response.status_code == 202, response.text
        source_id = response.json()["source"]["id"]
        assert _read_queued(app, fleet) == ["ready"]
        source = api.get(f"/api/boxes/{BOX}/knowledge/{source_id}", headers=OWNER).json()
        assert source["source"]["status"] == "ready" and source["source"]["pages"] == 2
        assert "model key" in source["source"]["error"]
        assert all(p["thin"] for p in source["pages"])
        found = api.post(
            f"/api/boxes/{BOX}/knowledge/search", json={"query": "returns"}, headers=OWNER
        ).json()
        assert found["results"][0]["url"] == site.base + "/"

        # Reindex queues it again; deleting removes it and its passages.
        again = api.post(f"/api/boxes/{BOX}/knowledge/{source_id}/reindex", headers=OWNER)
        assert again.status_code == 202 and again.json()["source"]["status"] == "queued"
        assert api.delete(f"/api/boxes/{BOX}/knowledge/{source_id}", headers=OWNER).json() == {
            "deleted": source_id
        }
        assert (
            api.delete(f"/api/boxes/{BOX}/knowledge/{source_id}", headers=OWNER).status_code == 404
        )
        found = api.post(
            f"/api/boxes/{BOX}/knowledge/search", json={"query": "returns"}, headers=OWNER
        ).json()
        assert found["results"] == []


def test_with_a_model_key_passages_and_questions_are_embedded(fleet, monkeypatch):
    sent: list[dict] = []

    def upstream(request):
        body = json.loads(request.content)
        sent.append(body)
        return httpx.Response(200, json=fake_embeddings(body))

    monkeypatch.setenv("FLOTTA_ARCHITECT_API_KEY", "test-key")
    monkeypatch.setenv("FLOTTA_MODEL_BASE_URL", "https://models.example/v1")
    monkeypatch.setenv("FLOTTA_EUR_PER_USD", "1")
    monkeypatch.setenv("FLOTTA_KNOWLEDGE_MODEL", FAKE_EMBED_MODEL)
    with FleetStore(fleet) as store:
        store.refresh_prices([FAKE_EMBED_PRICE])
    app = _app(fleet, architect_transport=httpx.MockTransport(upstream))
    with TestClient(app) as api:
        assert _upload(api, HELP).status_code == 202
        assert _read_queued(app, fleet) == ["ready"]
        used = api.get(f"/api/boxes/{BOX}/knowledge", headers=OWNER).json()["used"]
        assert used["embedded"] == used["chunks"] == 1
        found = api.post(
            f"/api/boxes/{BOX}/knowledge/search", json={"query": "refunds", "k": 3}, headers=OWNER
        ).json()
    assert found["words_only"] is False and found["results"]
    assert [b["input"] for b in sent][-1] == ["refunds"]


@pytest.mark.parametrize(
    "body", [{}, {"query": "  "}, {"query": "x", "k": 0}, {"query": "x", "k": 99}]
)
def test_a_search_needs_a_question(api, body):
    response = api.post(f"/api/boxes/{BOX}/knowledge/search", json=body, headers=OWNER)
    assert response.status_code == 422


def test_an_unknown_source_is_404(api):
    for method, suffix in (("GET", ""), ("POST", "/reindex"), ("DELETE", "")):
        response = api.request(
            method, f"/api/boxes/{BOX}/knowledge/ks-000000000000000000000000{suffix}", headers=OWNER
        )
        assert response.status_code == 404


def test_without_the_extra_the_routes_answer_501(api, monkeypatch):
    import flotta.knowledge

    monkeypatch.setattr(flotta.knowledge, "available", lambda: False)
    response = api.get(f"/api/boxes/{BOX}/knowledge", headers=OWNER)
    assert response.status_code == 501 and "flotta[knowledge]" in response.json()["detail"]
    assert _upload(api, HELP).status_code == 501


def test_no_visitor_or_unauthenticated_path_writes_knowledge(api, fleet):
    """The embed service serves no knowledge route at all, and every route
    here needs an agency token: no session, ticket or anonymous caller adds,
    changes or removes a source or a passage."""
    from fastapi.routing import APIRoute

    from flotta.embed.app import create_embed_app

    embed = create_embed_app(store_factory=lambda: FleetStore(fleet), signing_key=KEY)
    assert not [r.path for r in embed.routes if isinstance(r, APIRoute) and "knowledge" in r.path]
    routes = [
        (method, r.path)
        for r in api.app.routes
        if isinstance(r, APIRoute) and "/knowledge" in r.path
        for method in r.methods
    ]
    assert len(routes) == 7
    for method, path in routes:
        url = path.replace("{box_id}", BOX).replace("{source_id}", "ks-000000000000000000000000")
        assert api.request(method, url).status_code == 401, (method, path)
