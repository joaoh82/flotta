"""The crawler (FLOTTA-290, `flotta.knowledge.crawl`).

A real site on 127.0.0.1 for what a site does (robots, sitemaps, depth, the
page cap, staying on the site), and `httpx.MockTransport` with a resolver
for what an attacker's site does (private addresses, redirects, rebinding).
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from flotta.knowledge.config import USER_AGENT
from flotta.knowledge.crawl import CrawlFailed, CrawlRefused, Fetcher, crawl

BODY = "<p>" + "Useful words about the product. " * 20 + "</p>"


def _crawl(site_or_fetcher, start, *, max_pages=50, options=None, sleeps=None):
    fetcher = site_or_fetcher if isinstance(site_or_fetcher, Fetcher) else Fetcher(allow_local=True)

    async def sleep(seconds):
        if sleeps is not None:
            sleeps.append(seconds)

    async def run():
        try:
            return [
                page
                async for page in crawl(
                    fetcher, start, options=options or {}, max_pages=max_pages, sleep=sleep
                )
            ]
        finally:
            await fetcher.aclose()

    return asyncio.run(run())


def _links(*paths):
    return "".join(f'<a href="{p}">{p}</a>' for p in paths)


def test_a_site_is_read_by_its_links_as_flottabot(site):
    site.html("/", f"<title>Home</title><nav>{_links('/a', '/b')}</nav>{BODY}")
    site.html("/a", f"<title>A</title>{BODY}")
    site.html("/b", f"<title>B</title>{BODY}{_links('/a', 'https://elsewhere.example/x')}")
    pages = _crawl(site, site.base + "/")
    assert sorted(p.url.removeprefix(site.base) for p in pages) == ["/", "/a", "/b"]
    assert all(p.status == "indexed" and not p.thin for p in pages)
    assert {agent for _, agent in site.hits} == {USER_AGENT}
    assert "/robots.txt" in site.paths()


def test_robots_txt_is_obeyed_and_its_crawl_delay_kept(site):
    site.text("/robots.txt", "User-agent: FlottaBot\nDisallow: /private\nCrawl-delay: 3\n")
    site.html("/", f"{_links('/private/x', '/public')}{BODY}")
    site.html("/private/x", BODY)
    site.html("/public", BODY)
    sleeps: list[float] = []
    pages = _crawl(site, site.base + "/", sleeps=sleeps)
    assert sorted(p.url.removeprefix(site.base) for p in pages) == ["/", "/public"]
    assert "/private/x" not in site.paths()
    assert sleeps and set(sleeps) == {3.0}


def test_a_robots_txt_that_errors_stops_the_crawl(site):
    site.pages["/robots.txt"] = (503, "text/plain", b"down", {})
    site.html("/", BODY)
    with pytest.raises(CrawlFailed, match="503"):
        _crawl(site, site.base + "/")
    assert site.paths() == ["/robots.txt"]


def test_depth_is_three_links_from_the_start(site):
    for n in range(6):
        site.html(f"/{n}", f"{_links(f'/{n + 1}')}{BODY}")
    pages = _crawl(site, site.base + "/0")
    assert sorted(p.url.removeprefix(site.base) for p in pages) == ["/0", "/1", "/2", "/3"]


def test_the_page_cap_stops_the_crawl(site):
    site.html("/", _links(*(f"/p{n}" for n in range(20))) + BODY)
    for n in range(20):
        site.html(f"/p{n}", BODY)
    pages = _crawl(site, site.base + "/", max_pages=5)
    assert len(pages) == 5
    assert len([p for p in site.paths() if p.startswith("/p")]) == 4


def test_a_sitemap_is_read_first_and_include_exclude_filter_it(site):
    locs = "".join(f"<url><loc>{site.base}{p}</loc></url>" for p in ("/docs/a", "/docs/old", "/x"))
    site.text("/sitemap.xml", f"<urlset>{locs}</urlset>", "application/xml")
    site.html("/docs/", BODY)
    for path in ("/docs/a", "/docs/old", "/x"):
        site.html(path, BODY)
    pages = _crawl(
        site,
        site.base + "/docs/",
        options={"include": ["/docs/*"], "exclude": ["/docs/old"]},
    )
    assert sorted(p.url.removeprefix(site.base) for p in pages) == ["/docs/", "/docs/a"]
    assert "/x" not in site.paths() and "/docs/old" not in site.paths()


def test_noindex_is_recorded_not_read_and_thin_pages_are_flagged(site):
    site.html("/", f"{_links('/hidden', '/thin')}{BODY}")
    site.html("/hidden", f'<meta name="robots" content="noindex">{BODY}')
    site.html("/thin", '<div id="root"></div><script src="/app.js"></script>')
    by_path = {p.url.removeprefix(site.base): p for p in _crawl(site, site.base + "/")}
    assert by_path["/hidden"].status == "skipped" and by_path["/hidden"].blocks == ()
    assert by_path["/thin"].status == "indexed" and by_path["/thin"].thin


def test_pages_that_fail_are_reported_and_not_html_is_ignored(site):
    site.html("/", f"{_links('/missing', '/file.pdf')}{BODY}")
    site.pages["/file.pdf"] = (200, "application/pdf", b"%PDF-1.4", {})
    by_path = {p.url.removeprefix(site.base): p for p in _crawl(site, site.base + "/")}
    assert by_path["/missing"].status == "error" and by_path["/missing"].note == "HTTP 404"
    assert "/file.pdf" not in by_path


def test_a_redirect_on_the_site_is_followed_and_one_off_it_refused(site):
    site.html("/", f"{_links('/old', '/away')}{BODY}")
    site.html("/old", "", status=301, Location="/new")
    site.html("/new", BODY)
    site.html("/away", "", status=302, Location="https://elsewhere.example/")
    by_path = {p.url.removeprefix(site.base): p for p in _crawl(site, site.base + "/")}
    assert by_path["/old"].status == "indexed"
    assert by_path["/away"].status == "error" and "another site" in by_path["/away"].note


# -- what an attacker's site does --------------------------------------------------


def _fetcher(handler, addresses):
    """A Fetcher whose names resolve from `addresses` (a name to a list of
    lists: each resolve takes the next), over a mock transport."""
    calls: dict[str, int] = {}

    async def resolve(host, _port):
        n = calls.get(host, 0)
        calls[host] = n + 1
        found = addresses[host]
        return found[min(n, len(found) - 1)]

    return Fetcher(resolve=resolve, transport=httpx.MockTransport(handler))


def test_a_name_that_resolves_to_a_private_address_is_refused():
    seen: list[str] = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, text="secret")

    fetcher = _fetcher(handler, {"evil.example": [["10.0.0.5"]]})
    with pytest.raises(CrawlRefused, match="isn't public"):
        _crawl(fetcher, "https://evil.example/")
    assert seen == []


def test_a_name_that_rebinds_to_a_private_address_is_refused_before_the_request():
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.host)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, html=_links("/inner") + BODY)

    fetcher = _fetcher(
        handler,
        {
            "shop.example": [
                ["93.184.216.34"],
                ["93.184.216.34"],
                ["93.184.216.34"],
                ["169.254.169.254"],
            ]
        },
    )
    pages = _crawl(fetcher, "https://shop.example/")
    inner = [p for p in pages if p.url.endswith("/inner")]
    assert inner and inner[0].status == "error" and "isn't public" in inner[0].note
    assert "169.254.169.254" not in seen
    assert set(seen) == {"93.184.216.34"}


def test_every_request_connects_to_the_checked_address_with_the_sites_name():
    seen: list[tuple[str, str]] = []

    def handler(request):
        seen.append((request.url.host, request.headers["host"]))
        return httpx.Response(404)

    fetcher = _fetcher(handler, {"shop.example": [["93.184.216.34"]]})
    _crawl(fetcher, "https://shop.example/")
    assert seen and all(pair == ("93.184.216.34", "shop.example") for pair in seen)


def test_a_redirect_to_a_private_address_is_refused():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})

    fetcher = _fetcher(handler, {"shop.example": [["93.184.216.34"]]})
    pages = _crawl(fetcher, "https://shop.example/")
    assert pages[0].status == "error" and "another site" in pages[0].note


def test_a_page_past_2_mb_is_not_kept():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, html="<p>" + "x" * (3 * 1024 * 1024) + "</p>")

    fetcher = _fetcher(handler, {"shop.example": [["93.184.216.34"]]})
    pages = _crawl(fetcher, "https://shop.example/")
    assert pages[0].status == "error" and "2 MB" in pages[0].note


def test_a_sitemaps_addresses_are_read_as_xml(site):
    locs = (
        f"<url><loc>{site.base}/p?a=1&amp;b=2</loc></url>"
        f"<url><loc><![CDATA[{site.base}/q]]></loc></url>"
    )
    site.text("/sitemap.xml", f"<urlset>{locs}</urlset>", "application/xml")
    site.html("/", BODY)
    site.html("/q", BODY)
    _crawl(site, site.base + "/")
    assert "/p?a=1&b=2" in site.paths() and "/q" in site.paths()


def test_a_same_site_http_link_is_taken_as_https():
    from flotta.knowledge.crawl import _on_site

    assert _on_site("https://a.example/", "http://a.example/x") == "https://a.example/x"
    assert _on_site("https://a.example/", "http://a.example:80/x") == "https://a.example/x"
    assert _on_site("https://a.example/", "http://b.example/x") == "http://b.example/x"
    assert _on_site("http://127.0.0.1:9/", "http://127.0.0.1:9/x") == "http://127.0.0.1:9/x"
