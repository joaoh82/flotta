"""A file's or a page's text, with its headings (FLOTTA-290).

A file's type is told from its first bytes, never from its name: a `.pdf`
that is a zip is refused as what it is. Text comes out as `Block`s, a heading
or a paragraph, which `flotta.knowledge.chunk` cuts into passages.

HTML is read with the standard library's parser, not a dependency: the
crawler needs the title, the headings, the paragraphs, the links and a
`noindex`, and nothing else of a page. Navigation, footers, scripts and forms
are dropped.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin

from flotta.knowledge.config import MAX_PDF_PAGES, InvalidKnowledge

KINDS = ("pdf", "docx", "text")


@dataclass(frozen=True, slots=True)
class Block:
    """A heading (`level` 1 to 6) or a paragraph (`level` 0)."""

    level: int
    text: str


@dataclass(frozen=True, slots=True)
class Doc:
    """One document's text: a whole file, or one page of a PDF."""

    title: str
    blocks: tuple[Block, ...]
    page: int | None = None

    @property
    def text(self) -> str:
        return "\n\n".join(("#" * b.level + " " if b.level else "") + b.text for b in self.blocks)


def sniff(data: bytes) -> str:
    """`pdf`, `docx` or `text`, from the bytes alone, or `InvalidKnowledge`."""
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if "word/document.xml" in archive.namelist():
                    return "docx"
        except zipfile.BadZipFile:
            pass
        raise InvalidKnowledge("this is a zip archive, not a DOCX document")
    head = data[:8192]
    if b"\x00" in head:
        raise InvalidKnowledge("this file is not text, PDF or DOCX")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidKnowledge("a text file must be UTF-8") from exc
    return "text"


_SPACE = re.compile(r"[ \t\r\f\v ]+")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def _clean(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


def text_blocks(text: str) -> tuple[Block, ...]:
    """Markdown or plain text as blocks: `#` lines are headings, blank lines
    end a paragraph. Plain text simply has no headings."""
    blocks: list[Block] = []
    paragraph: list[str] = []

    def flush() -> None:
        joined = _clean(" ".join(paragraph))
        if joined:
            blocks.append(Block(0, joined))
        paragraph.clear()

    fenced = False
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.strip().startswith("```"):
            fenced = not fenced
            continue
        heading = None if fenced else _HEADING.match(line.strip())
        if heading:
            flush()
            title = _clean(heading.group(2))
            if title:
                blocks.append(Block(len(heading.group(1)), title))
        elif not line.strip():
            flush()
        else:
            paragraph.append(line)
    flush()
    return tuple(blocks)


def _title_of(blocks: tuple[Block, ...], fallback: str) -> str:
    first = next((b.text for b in blocks if b.level), "")
    return first[:200] or fallback


def _pdf(data: bytes, name: str) -> list[Doc]:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            # Encrypted with an empty password is a PDF that only restricts
            # printing or copying, and opens for anyone: it is read. One that
            # asks for a password to open is not.
            try:
                opened = bool(reader.decrypt(""))
            except Exception:  # noqa: BLE001 - an unsupported cipher is a refusal too
                opened = False
            if not opened:
                raise InvalidKnowledge("this PDF is protected by a password")
        pages = reader.pages
        count = len(pages)
    except InvalidKnowledge:
        raise
    except PdfReadError as exc:
        raise InvalidKnowledge(f"this PDF could not be read: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - a malformed file fails in many ways
        raise InvalidKnowledge(f"this PDF could not be read: {type(exc).__name__}") from exc
    if count > MAX_PDF_PAGES:
        raise InvalidKnowledge(f"this PDF has {count} pages; at most {MAX_PDF_PAGES} are read")
    title = name
    try:
        meta = reader.metadata
        if meta and isinstance(meta.title, str) and meta.title.strip():
            title = _clean(meta.title)[:200]
    except Exception:  # noqa: BLE001 - a broken info dictionary is no reason to refuse
        pass
    docs = []
    for number, page in enumerate(pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - one unreadable page is skipped, not the file
            text = ""
        blocks = text_blocks(_pdf_paragraphs(text))
        if blocks:
            docs.append(Doc(title=title, blocks=blocks, page=number))
    if not docs:
        raise InvalidKnowledge(
            "this PDF has no text to read: it is probably scanned pages, "
            "and text in images is not read"
        )
    return docs


def _pdf_paragraphs(text: str) -> str:
    """A PDF page's lines as paragraphs: a line ending a sentence, or a short
    one, ends a paragraph; the others run on. Never a heading: `#` in a PDF
    is text."""
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip().lstrip("#")
        if not stripped:
            out.append("")
            continue
        out.append(stripped)
        if stripped.endswith((".", "!", "?", ":")) or len(stripped) < 40:
            out.append("")
    return "\n".join(out)


def _docx(data: bytes, name: str) -> list[Doc]:
    import docx

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001 - python-docx raises many kinds for a bad file
        raise InvalidKnowledge(f"this DOCX could not be read: {type(exc).__name__}") from exc
    blocks: list[Block] = []
    for paragraph in document.paragraphs:
        text = _clean(paragraph.text)
        if not text:
            continue
        style = (paragraph.style.name if paragraph.style is not None else "") or ""
        level = 0
        if style.lower().startswith("heading"):
            digits = "".join(ch for ch in style if ch.isdigit())
            level = min(max(int(digits) if digits else 1, 1), 6)
        elif style.lower() == "title":
            level = 1
        blocks.append(Block(level, text))
    for table in document.tables:
        for row in table.rows:
            cells = [_clean(c.text) for c in row.cells]
            line = " | ".join(c for c in dict.fromkeys(cells) if c)
            if line:
                blocks.append(Block(0, line))
    found = tuple(blocks)
    if not found:
        raise InvalidKnowledge("this DOCX has no text")
    title = _clean(document.core_properties.title or "") or _title_of(found, name)
    return [Doc(title=title[:200], blocks=found)]


def extract_file(data: bytes, name: str) -> tuple[str, list[Doc]]:
    """`(kind, docs)` of an uploaded file, or `InvalidKnowledge`."""
    kind = sniff(data)
    if kind == "pdf":
        return kind, _pdf(data, name)
    if kind == "docx":
        return kind, _docx(data, name)
    blocks = text_blocks(data.decode("utf-8"))
    if not blocks:
        raise InvalidKnowledge("this file has no text")
    return kind, [Doc(title=_title_of(blocks, name), blocks=blocks)]


# -- HTML -----------------------------------------------------------------------------

#: Elements whose content is never a page's text.
_DROPPED = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "canvas",
        "nav",
        "footer",
        "aside",
        "form",
        "button",
        "select",
        "textarea",
        "iframe",
        "object",
        "dialog",
    }
)
#: Elements that end a paragraph.
_BLOCKS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "main",
        "header",
        "li",
        "ul",
        "ol",
        "dl",
        "dt",
        "dd",
        "tr",
        "table",
        "blockquote",
        "pre",
        "br",
        "hr",
        "figure",
        "figcaption",
        "details",
        "summary",
        "address",
    }
)
#: Dropped elements whose contents are not markup of the page at all.
_UNREAD = frozenset({"script", "style", "template", "noscript", "svg", "iframe", "object"})
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)


@dataclass
class Page:
    """What the crawler keeps of an HTML page."""

    title: str = ""
    blocks: list[Block] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    noindex: bool = False
    nofollow: bool = False

    @property
    def chars(self) -> int:
        return sum(len(b.text) for b in self.blocks if b.level == 0)


class _Reader(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = base
        self.page = Page()
        self._dropped: list[str] = []
        self._heading: int = 0
        self._in_title = False
        self._title: list[str] = []
        self._text: list[str] = []

    def _unreadable(self) -> bool:
        """Inside a script, style or template: markup there is not the page's."""
        return any(t in _UNREAD for t in self._dropped)

    def _flush(self) -> None:
        text = _clean(" ".join(self._text))
        self._text.clear()
        if text:
            self.page.blocks.append(Block(self._heading, text[:2000] if self._heading else text))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k: (v or "") for k, v in attrs}
        if tag == "base" and values.get("href"):
            self.base = urljoin(self.base, values["href"])
        if tag == "meta":
            name = values.get("name", "").lower()
            if name in ("robots", "flottabot"):
                content = values.get("content", "").lower()
                self.page.noindex |= "noindex" in content or "none" in content
                self.page.nofollow |= "nofollow" in content or "none" in content
            return
        if tag == "a" and values.get("href") and not self._unreadable():
            # Links count wherever they are, a site's menu above all: what is
            # dropped from navigation is its words, not where it leads.
            rel = values.get("rel", "").lower()
            if "nofollow" not in rel:
                self.page.links.append(urljoin(self.base, values["href"]))
        if self._dropped:
            if tag in _DROPPED and tag not in _VOID:
                self._dropped.append(tag)
            return
        if tag in _DROPPED:
            self._flush()
            self._dropped.append(tag)
            return
        if tag == "title":
            self._in_title = True
            return
        if len(tag) == 2 and tag[0] == "h" and tag[1] in "123456":
            self._flush()
            self._heading = int(tag[1])
        elif tag in _BLOCKS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if self._dropped:
            if tag in self._dropped:
                while self._dropped and self._dropped.pop() != tag:
                    pass
            return
        if tag == "title":
            self._in_title = False
            return
        if len(tag) == 2 and tag[0] == "h" and tag[1] in "123456":
            self._flush()
            self._heading = 0
        elif tag in _BLOCKS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
        elif not self._dropped:
            self._text.append(data)

    def close(self) -> None:
        super().close()
        self._flush()
        self.page.title = _clean(" ".join(self._title))[:200]


def read_html(html: str, url: str) -> Page:
    """A page's title, text, links and robots directives."""
    reader = _Reader(url)
    reader.feed(html)
    reader.close()
    page = reader.page
    if not page.title:
        page.title = _title_of(tuple(page.blocks), url)
    return page
