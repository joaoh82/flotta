"""The knowledge base: what an agency gives an agent to answer from (FLOTTA-290).

An agency uploads files (PDF, DOCX, Markdown, text) or names a website Flotta
crawls. Their text is kept, cut into chunks, embedded and indexed for full-text
search. `flotta.knowledge.search.search` answers a question with cited
passages, read only, for one agent at a time: the embed service (FLOTTA-289)
calls it as its one tool, with the agent taken from the visitor's session.

- `config`: limits, defaults and the checks on what an agency sends.
- `extract`: a file's or a page's text, by what its bytes are, not its name.
- `chunk`: text cut into passages, each with its heading path.
- `vectors`: an embedding as bytes, and the comparison of two.
- `embedder`: the provider call, paid by the fleet within a monthly allowance.
- `crawl`: a site's pages, fetched as the webhook rules fetch (public, pinned).
- `ingest`: the loop that crawls and embeds, one source at a time.
- `search`: hybrid retrieval, vector and full text, fused by rank.

The PDF and DOCX readers and the multipart parser are the `knowledge` extra
(`pip install 'flotta[knowledge]'`), imported only when used. Without them the
rest of Flotta runs and the knowledge routes answer 501 (`available`).
"""

from __future__ import annotations

import importlib.util

#: The modules the `knowledge` extra installs, by import name.
EXTRA_MODULES = ("pypdf", "docx", "multipart")


def available() -> bool:
    """Whether the `knowledge` extra is installed."""
    return all(importlib.util.find_spec(name) is not None for name in EXTRA_MODULES)


UNAVAILABLE = (
    "the knowledge base needs the `knowledge` extra on the control plane: "
    "pip install 'flotta[knowledge]'"
)
