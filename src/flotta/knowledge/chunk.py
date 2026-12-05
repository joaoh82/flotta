"""Text cut into passages, each with its heading path (FLOTTA-290).

About `TARGET_TOKENS` tokens a passage, counted as `CHARS_PER_TOKEN`
characters each, with `OVERLAP_TOKENS` carried into the next when a section
runs long. A heading always starts a new passage, so a passage is about one
thing. Each passage keeps its document's title and the headings above it
("Pricing > Refunds"): that is what it is cited as, and it is read with its
text when it is embedded and searched, so a passage that says only "within
30 days" is still found by a question about refunds.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from flotta.knowledge.extract import Block

CHARS_PER_TOKEN = 4
TARGET_TOKENS = 600
OVERLAP_TOKENS = 80
TARGET_CHARS = TARGET_TOKENS * CHARS_PER_TOKEN
OVERLAP_CHARS = OVERLAP_TOKENS * CHARS_PER_TOKEN
TITLE_MAX = 300


@dataclass(frozen=True, slots=True)
class Passage:
    title: str
    text: str

    @property
    def embedded_text(self) -> str:
        """What is embedded: the title, then the text."""
        return f"{self.title}\n\n{self.text}" if self.title else self.text


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // CHARS_PER_TOKEN)


_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def _pieces(text: str) -> list[str]:
    """A paragraph longer than a passage, cut at sentences, then at words."""
    if len(text) <= TARGET_CHARS:
        return [text]
    out: list[str] = []
    for sentence in _SENTENCE.split(text):
        if len(sentence) <= TARGET_CHARS:
            out.append(sentence)
            continue
        words = sentence.split(" ")
        current = ""
        for word in words:
            if current and len(current) + 1 + len(word) > TARGET_CHARS:
                out.append(current)
                current = word[:TARGET_CHARS]
            else:
                current = f"{current} {word}" if current else word[:TARGET_CHARS]
        if current:
            out.append(current)
    return out


def _tail(text: str) -> str:
    """The end of a passage, about `OVERLAP_CHARS` long, from a word start."""
    if len(text) <= OVERLAP_CHARS:
        return text
    tail = text[-OVERLAP_CHARS:]
    space = tail.find(" ")
    return tail[space + 1 :] if 0 <= space < len(tail) // 2 else tail


def _title(doc_title: str, path: Sequence[str]) -> str:
    parts = [p for p in (doc_title, *path) if p]
    # A document whose first heading is its title says it once.
    if len(parts) > 1 and parts[0].casefold() == parts[1].casefold():
        parts = parts[1:]
    return " > ".join(parts)[:TITLE_MAX]


def passages(doc_title: str, blocks: Sequence[Block]) -> list[Passage]:
    """`blocks` as passages, in order."""
    out: list[Passage] = []
    path: list[tuple[int, str]] = []
    current: list[str] = []
    size = 0

    def heading_path() -> list[str]:
        return [text for _, text in path]

    def flush(*, overlap: bool) -> None:
        nonlocal current, size
        text = "\n\n".join(current).strip()
        if text:
            out.append(Passage(_title(doc_title, heading_path()), text))
        current = [_tail(text)] if overlap and text else []
        size = len(current[0]) if current else 0

    for block in blocks:
        if block.level:
            # A heading starts a passage: what came before stays under the
            # heading it was written under.
            flush(overlap=False)
            while path and path[-1][0] >= block.level:
                path.pop()
            path.append((block.level, block.text))
            continue
        for n, piece in enumerate(_pieces(block.text)):
            if size and size + 2 + len(piece) > TARGET_CHARS:
                flush(overlap=True)
            if current and n > 0:
                # The rest of a paragraph cut in two: one paragraph, so a space.
                current[-1] = f"{current[-1]} {piece}"
                size += len(piece) + 1
            else:
                current.append(piece)
                size += len(piece) + (2 if size else 0)
    flush(overlap=False)
    return out
