"""A site's pages, fetched the way webhooks are sent (FLOTTA-290).

Every request, `robots.txt` and sitemaps included, goes through the webhook
rules (`flotta.alerts`): `https` to a name whose every address is public,
connected to the address that was checked (`pinned_request`), no proxy from
the environment, and redirects followed here, one at a time, each checked
again and kept on the same site. A redirect to another site, or to an address
that is not public, is refused.

The crawl reads the start page's site only: its sitemap first, then links,
`MAX_DEPTH` deep, as `FlottaBot`, with what `robots.txt` disallows left alone,
a page marked `noindex` recorded but not read, one request a second (or the
site's `Crawl-delay`, up to ten), ten seconds a request, 2 MB a page, and
HTML only. No JavaScript is run: a page that draws itself comes back with
little text and is flagged `thin`.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import re
import urllib.robotparser
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from flotta.knowledge.config import (
    MAX_CRAWL_DELAY_S,
    MAX_DEPTH,
    MAX_PAGE_BYTES,
    MAX_REDIRECTS,
    REQUEST_INTERVAL_S,
    REQUEST_TIMEOUT_S,
    ROBOTS_AGENT,
    THIN_CHARS,
    USER_AGENT,
    normalise_url,
    path_wanted,
)
from flotta.knowledge.extract import Block, read_html

#: Sitemaps read for one crawl, an index's children included.
MAX_SITEMAPS = 5
#: Requests one crawl may make for each page it may keep: pages that are not
#: HTML, are missing or are refused cost a request and keep nothing.
FETCHES_PER_PAGE = 3

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_LOC = re.compile(r"<loc>\s*(<!\[CDATA\[[^\]]*\]\]>|[^<\s]+)\s*</loc>", re.IGNORECASE)
_CDATA = re.compile(r"^<!\[CDATA\[\s*(.*?)\s*\]\]>$", re.DOTALL)


class CrawlRefused(Exception):
    """A request the rules do not allow: an address that is not public, a
    redirect off the site, too many redirects."""


class CrawlFailed(Exception):
    """The site could not be crawled at all; the words say why."""


@dataclass(frozen=True, slots=True)
class Fetched:
    url: str
    status: int
    content_type: str
    body: bytes
    too_large: bool


def _on_site(start: str, url: str) -> str:
    """`url` as the crawl keeps it: normalised, and on an `https` site, a
    same-site `http` link taken as the `https` page it is. Every request is
    `https` (the webhook rules), so the `http` address could only fail."""
    target = normalise_url(url)
    parts = urlsplit(target)
    if parts.scheme == "http" and urlsplit(start).scheme == "https" and same_site(start, target):
        netloc = parts.netloc[:-3] if parts.port == 80 else parts.netloc
        target = urlunsplit(("https", netloc, parts.path, parts.query, ""))
    return target


def same_site(a: str, b: str) -> bool:
    """Same host and port, `http` and `https` alike (a site that moves to TLS
    is the same site)."""
    first, second = urlsplit(a), urlsplit(b)

    def port(parts: Any) -> int:
        return parts.port or (443 if parts.scheme == "https" else 80)

    if (first.hostname or "").lower() != (second.hostname or "").lower():
        return False
    return port(first) == port(second) or {first.port, second.port} <= {None, 80, 443}


Resolve = Callable[[str, int], Awaitable[list[str]]]


class Fetcher:
    """GETs a URL under the webhook rules. `transport` and `resolve` are for tests."""

    def __init__(
        self,
        *,
        allow_local: bool = False,
        resolve: Resolve | None = None,
        transport: Any = None,
        timeout_s: float = REQUEST_TIMEOUT_S,
        max_bytes: int = MAX_PAGE_BYTES,
    ) -> None:
        self.allow_local = allow_local
        self.resolve = resolve
        self.transport = transport
        self.timeout_s = timeout_s
        self.max_bytes = max_bytes
        self._client: Any = None

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _address(self, url: str) -> str:
        from flotta.alerts import WebhookRefused, check_addresses

        try:
            if self.resolve is not None:
                return await check_addresses(
                    url, allow_local=self.allow_local, resolve=self.resolve
                )
            return await check_addresses(url, allow_local=self.allow_local)
        except WebhookRefused as exc:
            raise CrawlRefused(str(exc).replace("a webhook URL", "a page")) from exc

    async def get(self, url: str, *, accept: str = "text/html") -> Fetched:
        import httpx

        from flotta.alerts import pinned_request

        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self.transport,
                timeout=self.timeout_s,
                trust_env=False,
                follow_redirects=False,
            )
        start = url
        for _ in range(MAX_REDIRECTS + 1):
            address = await self._address(url)
            pinned, host_header, sni = pinned_request(url, address)
            async with self._client.stream(
                "GET",
                pinned,
                headers={
                    "Host": host_header,
                    "User-Agent": USER_AGENT,
                    "Accept": accept,
                    "Accept-Encoding": "identity",
                },
                extensions={"sni_hostname": sni},
            ) as response:
                location = response.headers.get("location")
                if response.status_code in _REDIRECTS and location:
                    target = normalise_url(urljoin(url, location))
                    if urlsplit(target).scheme not in ("http", "https") or not same_site(
                        start, target
                    ):
                        raise CrawlRefused(f"{url} redirects to another site")
                    url = target
                    continue
                body = bytearray()
                too_large = False
                async for piece in response.aiter_bytes():
                    body.extend(piece)
                    if len(body) > self.max_bytes:
                        too_large = True
                        break
                return Fetched(
                    url=url,
                    status=response.status_code,
                    content_type=response.headers.get("content-type", "").lower(),
                    body=bytes(body[: self.max_bytes]),
                    too_large=too_large,
                )
        raise CrawlRefused(f"{start} redirects more than {MAX_REDIRECTS} times")


@dataclass(frozen=True, slots=True)
class CrawledPage:
    """A page as the crawl found it. `status` is `indexed`, `skipped` (a
    `noindex`) or `error`, with `note` saying why."""

    url: str
    title: str
    blocks: tuple[Block, ...]
    status: str
    note: str = ""
    thin: bool = False

    @property
    def text(self) -> str:
        """The page's text as kept: headings marked as Markdown's, as a file's
        are (`extract.Doc.text`), so what is kept still says where they were."""
        return "\n\n".join(("#" * b.level + " " if b.level else "") + b.text for b in self.blocks)

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(f"{self.title}\n{self.text}".encode()).hexdigest()


def _decoded(fetched: Fetched) -> str:
    charset = "utf-8"
    match = re.search(r"charset=([\w-]+)", fetched.content_type)
    if match:
        charset = match.group(1)
    try:
        return fetched.body.decode(charset, errors="replace")
    except LookupError:
        return fetched.body.decode("utf-8", errors="replace")


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


async def _robots(fetcher: Fetcher, start: str) -> urllib.robotparser.RobotFileParser:
    """The site's rules. Missing (4xx) allows everything; a server error or no
    answer is `CrawlFailed`: a site that cannot say what it allows is not read."""
    parser = urllib.robotparser.RobotFileParser()
    url = f"{_origin(start)}/robots.txt"
    try:
        fetched = await fetcher.get(url, accept="text/plain")
    except CrawlRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - the network's many ways of saying no
        raise CrawlFailed(f"robots.txt could not be read: {type(exc).__name__}") from exc
    if fetched.status >= 500:
        raise CrawlFailed(f"robots.txt answered HTTP {fetched.status}; the site was not crawled")
    if fetched.status >= 400:
        parser.parse([])
    else:
        parser.parse(_decoded(fetched).splitlines())
    return parser


async def _sitemap_pages(
    fetcher: Fetcher,
    start: str,
    robots: urllib.robotparser.RobotFileParser,
    *,
    limit: int,
    pause: Callable[[], Awaitable[None]],
) -> list[str]:
    """Pages a site's sitemaps list, on the site, at most `limit`."""
    queue = deque(robots.site_maps() or [f"{_origin(start)}/sitemap.xml"])
    read = 0
    pages: list[str] = []
    while queue and read < MAX_SITEMAPS and len(pages) < limit:
        url = queue.popleft()
        if not same_site(start, url):
            continue
        read += 1
        await pause()
        try:
            fetched = await fetcher.get(url, accept="application/xml, text/xml")
        except Exception:  # noqa: BLE001 - a missing sitemap is common; links still work
            continue
        if fetched.status != 200 or fetched.too_large:
            continue
        text = _decoded(fetched)
        # A sitemap is XML: `&amp;` in an address is `&`, and an address may
        # be wrapped in CDATA.
        found = [
            _on_site(start, urljoin(url, html.unescape(_CDATA.sub(r"\1", loc))))
            for loc in _LOC.findall(text)
        ]
        if "<sitemapindex" in text.lower():
            queue.extend(found)
            continue
        pages.extend(p for p in found if same_site(start, p) and p not in pages)
    return pages[:limit]


async def crawl(
    fetcher: Fetcher,
    start: str,
    *,
    options: Mapping[str, Any],
    max_pages: int,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    interval_s: float = REQUEST_INTERVAL_S,
) -> AsyncIterator[CrawledPage]:
    """The pages of `start`'s site, one at a time, until `max_pages` are kept.

    `CrawlFailed` or `CrawlRefused` if the site cannot be read at all; a page
    that fails is yielded with `status` `error`.
    """
    robots = await _robots(fetcher, start)
    delay = interval_s
    asked = robots.crawl_delay(ROBOTS_AGENT)
    if isinstance(asked, int | float) and asked > delay:
        delay = min(float(asked), MAX_CRAWL_DELAY_S)
    first = True

    async def pause() -> None:
        nonlocal first
        if not first:
            await sleep(delay)
        first = False

    seen: set[str] = {start}
    queue: deque[tuple[str, int]] = deque([(start, 0)])
    for listed in await _sitemap_pages(
        fetcher, start, robots, limit=max_pages * FETCHES_PER_PAGE, pause=pause
    ):
        if listed not in seen:
            seen.add(listed)
            queue.append((listed, 1))
    kept = fetches = 0
    while queue and kept < max_pages and fetches < max_pages * FETCHES_PER_PAGE:
        url, depth = queue.popleft()
        wanted = path_wanted(url, options)
        if not wanted and depth > 0:
            continue
        if not robots.can_fetch(ROBOTS_AGENT, url):
            continue
        fetches += 1
        await pause()
        try:
            fetched = await fetcher.get(url)
        except CrawlRefused as exc:
            yield CrawledPage(url, "", (), "error", str(exc))
            continue
        except Exception as exc:  # noqa: BLE001 - one page's failure is not the crawl's
            yield CrawledPage(url, "", (), "error", f"could not be fetched: {type(exc).__name__}")
            continue
        if fetched.status != 200:
            yield CrawledPage(url, "", (), "error", f"HTTP {fetched.status}")
            continue
        if not fetched.content_type.startswith(("text/html", "application/xhtml")):
            continue
        if fetched.too_large:
            yield CrawledPage(url, "", (), "error", "larger than 2 MB")
            continue
        page = read_html(_decoded(fetched), fetched.url)
        if not page.nofollow and depth < MAX_DEPTH:
            for link in page.links:
                if urlsplit(link).scheme not in ("http", "https"):
                    continue
                target = _on_site(start, link)
                if target not in seen and same_site(start, target):
                    seen.add(target)
                    queue.append((target, depth + 1))
        if not wanted:
            continue
        if page.noindex:
            yield CrawledPage(url, page.title, (), "skipped", "the page asks not to be indexed")
            continue
        blocks = tuple(page.blocks)
        kept += 1
        yield CrawledPage(
            url,
            page.title,
            blocks,
            "indexed",
            thin=page.chars < THIN_CHARS,
        )
