"""The knowledge base's limits, defaults and checks (FLOTTA-290)."""

from __future__ import annotations

import fnmatch
import os
import re
import secrets
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

#: The org caps (`orgs.embed_caps`, set by billing per plan), and what each is
#: on a fleet where nobody set it: the Agency plan's.
DEFAULT_KB_CHUNKS = 5_000
DEFAULT_KB_SOURCES = 30
DEFAULT_CRAWL_PAGES = 500
DEFAULT_KB_FILE_MB = 10

#: A PDF longer than this is refused: it is a book, not a help page.
MAX_PDF_PAGES = 300
#: What one source may ask to crawl, whatever the plan allows.
MAX_PAGES_ASKED = 5_000
#: Link depth from the start page; sitemap pages are depth 1.
MAX_DEPTH = 3
#: Patterns on a URL's path, each a glob such as `/docs/*`.
MAX_PATTERNS = 20
PATTERN_MAX = 200
NAME_MAX = 200
URL_MAX = 2_000

#: How the crawler names itself (`robots.txt` rules for it apply, and a site's
#: owner can find out who it is from the address).
USER_AGENT = "FlottaBot/1.0 (+https://flotta.dev)"
ROBOTS_AGENT = "FlottaBot"
REQUEST_TIMEOUT_S = 10.0
MAX_PAGE_BYTES = 2 * 1024 * 1024
#: Seconds between two requests to a site, and the most a site's own
#: `Crawl-delay` may ask for.
REQUEST_INTERVAL_S = 1.0
MAX_CRAWL_DELAY_S = 10.0
MAX_REDIRECTS = 5
#: A page with less text than this is kept but flagged `thin`: most often one
#: that draws itself with JavaScript, which the crawler does not run.
THIN_CHARS = 250

#: A crawl on a laptop (`just local`) may reach a site on this machine.
ALLOW_LOCAL_ENV = "FLOTTA_ALLOW_LOCAL_CRAWL"

SOURCE_KINDS = ("url", "file")
SOURCE_STATUSES = ("queued", "crawling", "ready", "error")
#: What the loop does with a claimed source: fetch it again, or only embed
#: the chunks that wait for it.
JOBS = ("crawl", "embed")
DOC_STATUSES = ("indexed", "skipped", "error")

LIMIT_REACHED = "knowledge limit reached"


class InvalidKnowledge(ValueError):
    """Something an agency sent that cannot be a source."""


def allow_local(env: Mapping[str, str] | None = None) -> bool:
    raw = ((os.environ if env is None else env).get(ALLOW_LOCAL_ENV) or "").strip().lower()
    return raw in ("1", "true", "yes")


def new_source_id() -> str:
    return f"ks-{secrets.token_hex(12)}"


def new_doc_id() -> str:
    return f"kd-{secrets.token_hex(12)}"


def new_chunk_id() -> str:
    return f"kc-{secrets.token_hex(12)}"


def caps(raw: Mapping[str, Any] | None) -> dict[str, int]:
    """The knowledge caps an org runs under, from its effective embed caps."""
    raw = raw or {}

    def pick(key: str, default: int) -> int:
        value = raw.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else default

    return {
        "kb_chunks": pick("kb_chunks", DEFAULT_KB_CHUNKS),
        "kb_sources": pick("kb_sources", DEFAULT_KB_SOURCES),
        "crawl_pages": pick("crawl_pages", DEFAULT_CRAWL_PAGES),
        "kb_file_mb": pick("kb_file_mb", DEFAULT_KB_FILE_MB),
    }


def normalise_url(url: str) -> str:
    """A page's address as the crawler keeps it: scheme and host lowercase, the
    scheme's own port left off, no fragment, `/` for an empty path."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        host = f"{host}:{port}"
    return urlunsplit((scheme, host, parts.path or "/", parts.query, ""))


def checked_start_url(raw: Any, *, local: bool) -> str:
    """A site to crawl: `https` on a public name, or `InvalidKnowledge`.

    The address is checked again, resolved, before every request
    (`flotta.knowledge.crawl`); this is what can be told from the text.
    """
    from flotta.alerts import WebhookRefused, check_webhook_url

    if not isinstance(raw, str) or not raw.strip():
        raise InvalidKnowledge("url is the address of a site to crawl")
    if len(raw) > URL_MAX:
        raise InvalidKnowledge(f"url is at most {URL_MAX} characters")
    try:
        url = check_webhook_url(raw.strip(), allow_local=local)
    except WebhookRefused as exc:
        message = str(exc).replace("a webhook URL", "a site to crawl")
        raise InvalidKnowledge(message) from exc
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise InvalidKnowledge("a site to crawl is https")
    return normalise_url(url)


def _patterns(raw: Any, name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_PATTERNS:
        raise InvalidKnowledge(f"{name} is a list of at most {MAX_PATTERNS} path patterns")
    found = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or len(item) > PATTERN_MAX:
            raise InvalidKnowledge(f"each of {name} is a path pattern such as /docs/*")
        pattern = item.strip()
        found.append(pattern if pattern.startswith(("/", "*")) else f"/{pattern}")
    return found


def checked_options(body: Mapping[str, Any]) -> dict[str, Any]:
    """`max_pages`, `include` and `exclude` of a site, checked."""
    max_pages = body.get("max_pages")
    if max_pages is not None and (
        not isinstance(max_pages, int)
        or isinstance(max_pages, bool)
        or not 1 <= max_pages <= MAX_PAGES_ASKED
    ):
        raise InvalidKnowledge(f"max_pages is a whole number from 1 to {MAX_PAGES_ASKED}")
    return {
        "max_pages": max_pages,
        "include": _patterns(body.get("include"), "include"),
        "exclude": _patterns(body.get("exclude"), "exclude"),
    }


def path_wanted(url: str, options: Mapping[str, Any]) -> bool:
    """Whether a page's path passes a source's include and exclude patterns."""
    path = urlsplit(url).path or "/"
    include = options.get("include") or []
    exclude = options.get("exclude") or []
    if include and not any(fnmatch.fnmatchcase(path, p) for p in include):
        return False
    return not any(fnmatch.fnmatchcase(path, p) for p in exclude)


_UNSAFE_NAME = re.compile(r"[\x00-\x1f\x7f/\\]")


def checked_file_name(raw: Any) -> str:
    """A file's name as shown and cited: no path, no control characters."""
    name = raw if isinstance(raw, str) else ""
    name = _UNSAFE_NAME.sub(" ", name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip()
    return name[:NAME_MAX] or "upload"
