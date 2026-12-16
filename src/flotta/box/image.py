"""The Hermes pin the box image is built from.

Moved here from `flotta.worker.image` when the shard tier was cut. The
constant outlived its module for a good reason: it was always the *box's*
Hermes version. `fly/Dockerfile` builds against it and `just fly-up` reads it,
so a box can answer "which Hermes ran this?" — and deleting `worker/` without
rehoming it would have broken the box build rather than the dead tier.

## Why the ref is pinned rather than floating

A floating ref makes the image non-reproducible and makes a box's behaviour
depend on when it happened to be built. Because the clone command embeds
`HERMES_REF`, changing the pin changes the layer key and rebuilds correctly.

Override per-environment with `$FLOTTA_HERMES_REF` — any tag, branch or SHA.
"""

from __future__ import annotations

import os
import re as _re
from dataclasses import dataclass as _dataclass
from datetime import UTC as _UTC
from datetime import datetime as _datetime

# The Hermes release a box runs. Bump with `just hermes-bump`, which also
# re-runs the live checks — the headless boot recipe in SEAM_NOTES was
# validated against a specific version, so a bump is not purely mechanical.
DEFAULT_HERMES_REF = "v0.22.5"
HERMES_REF_ENV = "FLOTTA_HERMES_REF"

HERMES_REF = os.environ.get(HERMES_REF_ENV, "").strip() or DEFAULT_HERMES_REF


# --- what an image says it was built from (FLOTTA-319) ------------------------
#
# Production upgrades an agent only onto an image staging has run and passed.
# The only thing that says what an image is, wherever it is read from, is its
# reference, so the build names it: `f<commit>-h<hermes ref>-<when>`. The commit
# is the flotta commit the image was built at, which carries a `staging` status
# on GitHub once staging has run it; the Hermes ref is what was cloned. `<when>`
# keeps two builds of one commit apart, since a tag that moves would make two
# different images compare as one.


_LABEL = _re.compile(
    r"^f(?P<commit>[0-9a-f]{7,40})-h(?P<hermes>[A-Za-z0-9_.-]+?)(?:-(?P<when>\d{14}))?$"
)


@_dataclass(frozen=True)
class ImageOrigin:
    """The flotta commit and Hermes ref an image was built from."""

    commit: str
    hermes_ref: str


def _tag_safe(ref: str) -> str:
    return _re.sub(r"[^A-Za-z0-9_.-]", "_", ref.strip())


def image_label(commit: str, hermes_ref: str, *, now: _datetime | None = None) -> str:
    """The tag a box image is pushed under: `f<commit>-h<ref>-<yyyymmddhhmmss>`."""
    when = (now or _datetime.now(_UTC)).strftime("%Y%m%d%H%M%S")
    return f"f{commit.strip()[:12].lower()}-h{_tag_safe(hermes_ref)}-{when}"


def image_origin(image: str) -> ImageOrigin | None:
    """What `image` was built from, read from its tag; None for an older image."""
    name = image.strip().split("@", 1)[0]
    if ":" not in name.rsplit("/", 1)[-1]:
        return None
    found = _LABEL.match(name.rsplit(":", 1)[1])
    if found is None:
        return None
    return ImageOrigin(commit=found["commit"], hermes_ref=found["hermes"])


def same_hermes(label_ref: str, ref: str) -> bool:
    """A ref read back from a tag names `ref`: tags cannot hold every character."""
    return label_ref == _tag_safe(ref)


def build_commit() -> str | None:
    """The flotta commit this process was built from, when its host says."""
    for name in ("FLOTTA_BUILD", "RENDER_GIT_COMMIT", "RAILWAY_GIT_COMMIT_SHA", "GITHUB_SHA"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None
