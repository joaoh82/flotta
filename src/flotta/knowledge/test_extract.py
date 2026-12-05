"""Reading files and pages, and cutting them into passages (FLOTTA-290)."""

from __future__ import annotations

import io
import zipfile

import pytest

from flotta.knowledge.chunk import TARGET_CHARS, passages
from flotta.knowledge.config import (
    InvalidKnowledge,
    checked_options,
    checked_start_url,
    path_wanted,
)
from flotta.knowledge.extract import extract_file, read_html, sniff
from flotta.knowledge.ingest import read_upload


def test_a_file_is_told_apart_by_its_bytes_never_its_name(pdf_bytes, docx_bytes):
    assert sniff(pdf_bytes(["Hello"])) == "pdf"
    assert sniff(docx_bytes([("", "Hello")])) == "docx"
    assert sniff(b"# Hello\n\nThere.") == "text"
    # A PDF named .md is a PDF, and text named .pdf is text.
    assert extract_file(pdf_bytes(["Real PDF text"]), "notes.md")[0] == "pdf"
    assert extract_file(b"Plain words here.", "fake.pdf")[0] == "text"


@pytest.mark.parametrize(
    ("data", "words"),
    [
        (b"MZ\x90\x00\x03\x00\x00\x00binary", "not text"),
        (b"\x89PNG\r\n\x1a\n\x00\x00", "not text"),
        (b"\xff\xfe\xfa not utf-8", "UTF-8"),
    ],
)
def test_what_is_not_text_pdf_or_docx_is_refused(data, words):
    with pytest.raises(InvalidKnowledge, match=words):
        extract_file(data, "x.txt")


def test_a_zip_that_is_not_a_docx_is_refused():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("payload.exe", b"MZ")
    with pytest.raises(InvalidKnowledge, match="zip archive"):
        extract_file(out.getvalue(), "report.docx")


def test_a_pdf_is_read_page_by_page_and_a_scanned_one_is_refused(pdf_bytes):
    kind, docs = extract_file(pdf_bytes(["Refunds\nWithin 30 days.", None, "Hours"]), "a.pdf")
    assert kind == "pdf" and [d.page for d in docs] == [1, 3]
    assert "Within 30 days." in docs[0].text
    with pytest.raises(InvalidKnowledge, match="scanned"):
        extract_file(pdf_bytes([None, None]), "scan.pdf")


def test_a_docx_keeps_its_headings(docx_bytes):
    kind, docs = extract_file(
        docx_bytes([("Heading 1", "Returns"), ("", "Send it back."), ("Heading 2", "Fees")]),
        "policy.docx",
    )
    assert kind == "docx" and docs[0].title == "Returns"
    assert [(b.level, b.text) for b in docs[0].blocks][:2] == [(1, "Returns"), (0, "Send it back.")]


def test_an_upload_over_its_size_or_with_no_text_is_refused():
    with pytest.raises(InvalidKnowledge, match="at most 1 MB"):
        read_upload(b"a" * (1024 * 1024 + 1), "big.txt", max_mb=1)
    with pytest.raises(InvalidKnowledge, match="empty"):
        read_upload(b"", "empty.txt", max_mb=1)
    with pytest.raises(InvalidKnowledge):
        read_upload(b"   \n\n  ", "blank.txt", max_mb=1)


def test_markdown_becomes_passages_under_their_headings():
    text = "# Acme\n\nIntro.\n\n## Refunds\n\n" + ("Refunds are paid back. " * 300)
    kind, docs = read_upload(text.encode(), "acme.md", max_mb=1)
    assert kind == "text"
    title, page, kept, cut = docs[0]
    assert title == "Acme" and page is None and "Intro." in kept
    assert [p.title for p in cut][:2] == ["Acme", "Acme > Refunds"]
    assert all(len(p.text) <= TARGET_CHARS + 400 for p in cut)
    assert len(cut) >= 3


def test_a_long_paragraph_is_cut_with_overlap():
    from flotta.knowledge.extract import Block

    sentences = " ".join(f"Sentence number {n} says one thing." for n in range(400))
    cut = passages("Doc", (Block(0, sentences),))
    assert len(cut) > 2
    assert cut[1].text.split(" ")[0] in cut[0].text  # the next starts inside the last


def test_html_drops_chrome_and_reads_headings_and_links():
    page = read_html(
        """<html><head><title>Help</title></head><body>
        <nav><a href="/menu">Menu</a> Navigation words</nav>
        <h1>Refunds</h1><p>Paid in <b>30</b> days.</p>
        <script>var secret = 1;</script>
        <a href="/two">Two</a><a rel="nofollow" href="/hidden">Hidden</a>
        <footer>Footer words</footer></body></html>""",
        "https://a.example/one",
    )
    text = " ".join(b.text for b in page.blocks)
    assert page.title == "Help" and "Paid in 30 days." in text
    assert "Navigation" not in text and "Footer" not in text and "secret" not in text
    assert "https://a.example/two" in page.links and "https://a.example/hidden" not in page.links
    assert "https://a.example/menu" in page.links


def test_html_robots_meta_is_read():
    page = read_html(
        '<meta name="robots" content="noindex, nofollow"><p>Hi</p>', "https://a.example/"
    )
    assert page.noindex and page.nofollow
    page = read_html('<meta name="flottabot" content="noindex"><p>Hi</p>', "https://a.example/")
    assert page.noindex and not page.nofollow


@pytest.mark.parametrize(
    "url",
    [
        "http://a.example/",
        "https://127.0.0.1/",
        "https://10.1.2.3/",
        "https://localhost/",
        "https://[::1]/",
        "https://user:pw@a.example/",
        "ftp://a.example/",
        "",
        None,
    ],
)
def test_a_site_to_crawl_is_https_on_a_public_name(url):
    with pytest.raises(InvalidKnowledge):
        checked_start_url(url, local=False)


def test_a_site_to_crawl_is_normalised():
    assert checked_start_url("https://A.Example/docs#top", local=False) == "https://a.example/docs"


def test_crawl_options_are_checked_and_paths_filtered():
    options = checked_options({"max_pages": 20, "include": ["/docs/*"], "exclude": ["/docs/old*"]})
    assert path_wanted("https://a.example/docs/start", options)
    assert not path_wanted("https://a.example/docs/old-page", options)
    assert not path_wanted("https://a.example/blog", options)
    for bad in ({"max_pages": 0}, {"max_pages": "x"}, {"include": "/docs"}, {"include": [1]}):
        with pytest.raises(InvalidKnowledge):
            checked_options(bad)


def _encrypted(data: bytes, *, user_password: str) -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    writer.encrypt(user_password=user_password, owner_password="owner", algorithm="RC4-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_a_pdf_that_opens_without_a_password_is_read_and_one_that_asks_is_not(pdf_bytes):
    plain = pdf_bytes(["Refunds\nWithin 30 days."])
    # Only printing or copying restricted: anyone can open it, so it is read.
    _, docs = extract_file(_encrypted(plain, user_password=""), "a.pdf")
    assert "Within 30 days." in docs[0].text
    with pytest.raises(InvalidKnowledge, match="password"):
        extract_file(_encrypted(plain, user_password="secret"), "a.pdf")


def test_a_malformed_pdf_is_refused_not_an_error():
    with pytest.raises(InvalidKnowledge, match="could not be read"):
        extract_file(b"%PDF-1.4\n1 0 obj << /Type /Catalog /Pages 9 0 R >> endobj\n", "a.pdf")
