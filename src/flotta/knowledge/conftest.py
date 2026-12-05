"""The knowledge tests' fixtures (FLOTTA-290).

- `store`: the store suite's engine-parametrised store, so these run on
  Postgres too wherever `$PYTEST_POSTGRES_URL` names one (CI).
- `site`: a small website on 127.0.0.1, served by the standard library, for
  the crawler to read. Its pages are a dict a test may change between crawls.
- `FakeEmbedder`: embeddings from `flotta.gateway.fake.fake_vector`, with the
  calls counted and a refusal on demand. No network, $0.
- `pdf_bytes` and `docx_bytes`: real files, made here.
"""

from __future__ import annotations

import io
import threading
from collections.abc import Iterator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from flotta.test_store import store  # noqa: F401 - a fixture, found by name


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.refuse: str | None = None

    async def embed(self, org: str, texts: Sequence[str]) -> list[list[float]] | str:
        from flotta.gateway.fake import fake_vector

        if self.refuse:
            return self.refuse
        self.calls.append((org, list(texts)))
        return [fake_vector(t) for t in texts]

    @property
    def embedded(self) -> int:
        return sum(len(texts) for _, texts in self.calls)


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder()


class Site:
    """`pages[path] = (status, content_type, body, headers)`; `hits` lists the
    paths asked for, in order, with the User-Agent each came with."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[int, str, bytes, dict[str, str]]] = {}
        self.hits: list[tuple[str, str]] = []
        self.base = ""

    def html(self, path: str, body: str, *, status: int = 200, **headers: str) -> None:
        self.pages[path] = (status, "text/html; charset=utf-8", body.encode(), headers)

    def text(self, path: str, body: str, content_type: str = "text/plain") -> None:
        self.pages[path] = (200, content_type, body.encode(), {})

    def paths(self) -> list[str]:
        return [p for p, _ in self.hits]


@pytest.fixture
def site() -> Iterator[Site]:
    served = Site()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - the standard library's name
            served.hits.append((self.path, self.headers.get("User-Agent", "")))
            found = served.pages.get(self.path)
            if found is None:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"not here")
                return
            status, content_type, body, headers = found
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    served.base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield served
    finally:
        server.shutdown()
        server.server_close()


def _pdf(pages: Sequence[str | None]) -> bytes:
    """A real PDF: one page for each item, with that text, or none for None
    (as a scanned page reads)."""
    objects: list[bytes] = []
    kids = []
    for n, text in enumerate(pages):
        page_obj = 3 + 2 * n
        content_obj = page_obj + 1
        kids.append(f"{page_obj} 0 R")
        stream = b""
        if text is not None:
            lines = []
            for i, line in enumerate(text.split("\n")):
                safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                lines.append(f"BT /F1 12 Tf 72 {720 - 16 * i} Td ({safe}) Tj ET")
            stream = "\n".join(lines).encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {3 + 2 * len(pages)} 0 R >> >> "
            f"/Contents {content_obj} 0 R >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    head = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode(),
    ]
    every = head + objects + [font]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(every, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(every) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(every) + 1, xref)
    )
    return out.getvalue()


@pytest.fixture
def pdf_bytes():
    return _pdf


def _docx(paragraphs: Sequence[tuple[str, str]]) -> bytes:
    """A real DOCX: `(style, text)` paragraphs, style '' for body text."""
    import docx

    document = docx.Document()
    for style, text in paragraphs:
        if style.startswith("Heading"):
            document.add_heading(text, level=int(style.split()[-1]))
        else:
            document.add_paragraph(text)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


@pytest.fixture
def docx_bytes():
    return _docx
