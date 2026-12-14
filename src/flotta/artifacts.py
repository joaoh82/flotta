"""Artifacts: what an agent publishes from its box so a person can see it (FLOTTA-316).

## The gap

On 2026-12-14 an agent changed a client's website theme and told the client to
open `/workspace/…/previa-tema.png`. The client has no way onto the box. Files
only ever went from a person to an agent (FLOTTA-116).

## What happens

The agent runs `flotta-share <path>` (`flotta.box.share`), or its reply names a
file that exists on its box and the box shares it for it (`flotta.box.path_guard`).
The file, or a page's folder as a zip, comes here with the box's own token. This
module says what may be published and what it is; `flotta.artifact_storage` keeps
the bytes; `flotta.preview` serves them, from an origin of their own, to whoever
holds a link the control plane minted for them a few minutes ago.

## Who sees one

The agency's people see every artifact of their agents. A client's people see
those of their client's agents, **except what was published in the agency's own
conversation with the agent** (`seen_by_client`): it is in the same place as the
words around it. When nothing says which conversation it was, only the agency
sees it.

## An answer

Published with `--approve`, it waits, on the card in the conversation and on
Home, for someone to approve it or ask for changes. The answer is a `notice` run
in the conversation it was published in (`flotta.notices`), so the agent carries
on there. Whoever sees it may answer it, except a client's viewer, who only looks.

## How long

`KEEP_DAYS`, then the bytes are deleted and the row stays as history. Closing an
org deletes both.
"""

from __future__ import annotations

import hashlib
import logging
import stat
import unicodedata
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import IO, Any

from flotta.artifact_storage import ArtifactStorage, StorageError, holding
from flotta.notices import conversation_of, session_of

_log = logging.getLogger(__name__)

_MB = 1024 * 1024
#: The largest one file, alone or in a page's folder.
MAX_FILE_BYTES = 25 * _MB
#: The most a page and its assets come to.
MAX_BUNDLE_BYTES = 50 * _MB
#: The most files a page's folder holds: a page, not a checkout.
MAX_FILES = 500
#: What one org's artifacts come to at any one time.
MAX_ORG_BYTES = 1024 * _MB
#: How long bytes are kept.
KEEP_DAYS = 90
#: An upload not finished by now never will be: its process is gone.
UNFINISHED_S = 60 * 60

MAX_TITLE = 200
MAX_NAME = 200
_MAX_PATH = 400

#: What each file of a page is served as. By extension, because a page's own
#: files are what its author made them; it runs nowhere but its sandbox.
_ASSET_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".map": "application/json",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".pdf": "application/pdf",
}
BINARY = "application/octet-stream"
TEXT = "text/plain; charset=utf-8"


class ArtifactRefused(ValueError):
    """Why something could not be published, for the agent to read."""


class ArtifactTooBig(ArtifactRefused):
    """More than may be published at once."""


# -- what was uploaded ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UploadedFile:
    path: str
    size: int
    content_type: str
    read: Callable[[], bytes]


@dataclass(frozen=True, slots=True)
class Upload:
    kind: str
    entry: str
    files: list[UploadedFile]
    sha256: str


def clean_line(text: str, limit: int) -> str:
    """One printable line, clipped: a title or a file's name, as a page shows it."""
    shown = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text)
    flat = " ".join(shown.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def clean_name(name: str) -> str:
    """A file's own name: no folder, nothing a path or a header could trip on."""
    base = clean_line(name.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1], MAX_NAME)
    base = base.replace('"', "'").strip()
    if not base.strip("."):
        raise ArtifactRefused("a published file needs a name")
    return base


def _is_text(data: bytes) -> bool:
    if b"\0" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def what_is(data: bytes, name: str) -> tuple[str, str]:
    """`(kind, content type)` of one file, from its bytes: an agent's word for
    what a file is would be what a browser runs it as."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image", "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image", "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image", "image/webp"
    if data[4:12] == b"ftypavif":
        return "image", "image/avif"
    if data.startswith(b"%PDF-"):
        return "pdf", "application/pdf"
    if not _is_text(data):
        return "file", BINARY
    suffix = PurePosixPath(name).suffix.lower()
    if suffix in (".html", ".htm"):
        return "html", _ASSET_TYPES[".html"]
    if suffix == ".svg" and b"<svg" in data[:4096].lower():
        return "image", "image/svg+xml"
    return "file", TEXT


def _mb(size: int) -> str:
    return f"{size / _MB:.1f} MB"


def read_file(source: IO[bytes], name: str) -> Upload:
    """One file, as uploaded."""
    name = clean_name(name)
    data = source.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ArtifactTooBig(f"{name} is more than {MAX_FILE_BYTES // _MB} MB, the most for a file")
    if not data:
        raise ArtifactRefused(f"{name} is empty")
    kind, content_type = what_is(data, name)
    digest = hashlib.sha256(data).hexdigest()
    return Upload(kind, name, [UploadedFile(name, len(data), content_type, lambda: data)], digest)


def _bundle_path(info: zipfile.ZipInfo) -> str:
    """Where in the page's folder an entry is, or a refusal.

    Nothing is ever written to a disk by this name, but it is what a browser
    asks for and what a person downloads, so it has to mean one place.
    """
    # `filename` is already cut at a NUL; what was sent is not.
    raw = info.orig_filename
    shown = clean_line(raw, 80)
    parts = raw.split("/")
    if (
        raw != info.filename
        or len(raw) > _MAX_PATH
        or "\\" in raw
        or (len(raw) > 1 and raw[1] == ":")
        or any(unicodedata.category(c) == "Cc" for c in raw)
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise ArtifactRefused(f"{shown!r} is not a path inside the folder")
    if any(part.startswith(".") for part in parts):
        raise ArtifactRefused(f"{shown!r} is a hidden file, and those are never published")
    mode = info.external_attr >> 16
    if mode and not stat.S_ISREG(mode) and stat.S_IFMT(mode):
        raise ArtifactRefused(f"{shown!r} is a link or a special file, not a file")
    return raw


def read_bundle(source: IO[bytes], name: str) -> Upload:
    """A page and its assets, as a zip of the folder they are in."""
    name = clean_name(name)
    try:
        archive = zipfile.ZipFile(source)
        entries = [i for i in archive.infolist() if not i.orig_filename.endswith("/")]
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError) as exc:
        raise ArtifactRefused("the folder did not arrive as a zip") from exc
    if len(entries) > MAX_FILES:
        raise ArtifactTooBig(
            f"{name} has {len(entries)} files; a page and its assets are at most {MAX_FILES}"
        )
    files: list[UploadedFile] = []
    seen: set[str] = set()
    total, digest = 0, hashlib.sha256()
    for info in sorted(entries, key=lambda i: i.orig_filename):
        path = _bundle_path(info)
        if path in seen:
            raise ArtifactRefused(f"{clean_line(path, 80)!r} is in the folder twice")
        seen.add(path)
        if info.flag_bits & 0x1 or info.compress_type not in (
            zipfile.ZIP_STORED,
            zipfile.ZIP_DEFLATED,
        ):
            raise ArtifactRefused("the zip is encrypted, or packed in a way that isn't read here")
        data = _entry(archive, info)
        if len(data) > MAX_FILE_BYTES:
            raise ArtifactTooBig(
                f"{clean_line(path, 80)} is more than {MAX_FILE_BYTES // _MB} MB, the most for a "
                "file"
            )
        total += len(data)
        if total > MAX_BUNDLE_BYTES:
            raise ArtifactTooBig(
                f"{name} is more than {MAX_BUNDLE_BYTES // _MB} MB, the most for a page and its "
                "assets"
            )
        digest.update(f"{path}\0{hashlib.sha256(data).hexdigest()}\n".encode())
        files.append(
            UploadedFile(
                path,
                len(data),
                _ASSET_TYPES.get(PurePosixPath(path).suffix.lower(), BINARY),
                lambda info=info: _entry(archive, info),
            )
        )
    if "index.html" not in seen:
        raise ArtifactRefused(
            f"{name} has no index.html at its top, so there is no page to open; publish the "
            "folder that holds it, or one file"
        )
    return Upload("html", "index.html", files, digest.hexdigest())


def _entry(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    """One entry's bytes, never more than a byte past the cap, whatever its header says."""
    try:
        with archive.open(info) as opened:
            return opened.read(MAX_FILE_BYTES + 1)
    except Exception as exc:  # noqa: BLE001 - zipfile and zlib say "damaged" a dozen ways
        raise ArtifactRefused(f"{clean_line(info.filename, 80)!r} is damaged in the zip") from exc


# -- publishing ----------------------------------------------------------------


def seen_by_client(store: Any, box_id: str, run: Any, session_id: str | None) -> bool:
    """Whether what an agent publishes now is its client's people's to see.

    The conversation decides, when the box says which (Hermes tells every
    command its session): the client's, or the agency's own. Otherwise the run
    it is doing does: a conversation's turn is whoever's it is, and work that
    is nobody's conversation (a schedule, a webhook, a request) is work the
    client is told of anyway (D29). Nothing known is a no.
    """
    sessions = {session for session, _ in store.client_conversations(box_id)}
    if session_id is not None and session_id in sessions:
        return True
    if run is None:
        return False
    given = run.input if isinstance(run.input, dict) else {}
    if run.trigger_kind == "chat":
        # The turn going on may be someone else's conversation with this agent.
        same = session_id is None or session_id in (
            given.get("stored_session_id"),
            given.get("session_id"),
            given.get("conversation_root"),
        )
        return bool(given.get("client")) and same
    if run.trigger_kind == "notice":
        return session_of(run) in sessions
    return True


def publish(
    store: Any,
    box: Any,
    upload: Upload,
    *,
    name: str,
    title: str | None,
    approval: bool,
    session_id: str | None,
    storage: ArtifactStorage,
    now: datetime | None = None,
) -> tuple[Any, bool]:
    """Keep `upload` as `box`'s artifact: it, and whether it is new.

    The same bytes under the same name in the same conversation are the one
    already there, so an agent that shares a file and then names its path does
    not show it twice. Raises `ArtifactRefused` when the org has no room, and
    `StorageError` when the bytes could not be kept, with nothing left behind.
    """
    moment = now or datetime.now(UTC)
    run = store.live_run(box.id)
    client_sees = seen_by_client(store, box.id, run, session_id)
    name = clean_name(name)
    same = store.same_artifact(
        box.id,
        name=name,
        sha256=upload.sha256,
        session_id=session_id,
        client_sees=client_sees,
    )
    if same is not None:
        return (store.ask_artifact_approval(same.id) if approval else same), False
    try:
        artifact = store.begin_artifact(
            box.id,
            title=clean_line(title or "", MAX_TITLE) or name,
            name=name,
            kind=upload.kind,
            entry=upload.entry,
            sha256=upload.sha256,
            files=[(f.path, f.size, f.content_type) for f in upload.files],
            storage=storage.name,
            run_id=run.id if run is not None else None,
            session_id=session_id,
            client_sees=client_sees,
            expires_at=moment + timedelta(days=KEEP_DAYS),
            max_org_bytes=MAX_ORG_BYTES,
            now=now,
        )
    except ValueError as exc:
        raise ArtifactTooBig(str(exc)) from exc
    try:
        for file in upload.files:
            storage.put(store, artifact, file.path, file.read())
    except BaseException:
        _forget(store, artifact, storage)
        raise
    return store.publish_artifact(artifact.id, approval=approval), True


def _forget(store: Any, artifact: Any, storage: ArtifactStorage) -> None:
    """An upload that failed part-way: take it back, or leave it to the sweep."""
    try:
        delete_bytes(store, artifact, storage)
        store.delete_artifact(artifact.id)
    except Exception as exc:  # noqa: BLE001 - the first failure is the one to report
        _log.warning("artifact %s left for the sweep: %s", artifact.id, type(exc).__name__)


# -- deleting ------------------------------------------------------------------


def delete_bytes(store: Any, artifact: Any, storage: ArtifactStorage) -> None:
    """Every file of `artifact`, wherever its row says it is. `StorageError` if not."""
    places: dict[str, list[str]] = {}
    for file in store.artifact_files(artifact.id):
        places.setdefault(file.storage, []).append(file.path)
    for place, paths in places.items():
        holding(place, storage).delete(store, artifact, paths)


def sweep(store: Any, *, storage: ArtifactStorage, now: datetime | None = None) -> int:
    """Delete the bytes of artifacts past their time and of uploads that never
    finished. How many went; one that fails is tried again next time."""
    moment = now or datetime.now(UTC)
    cleared = 0
    for artifact in store.artifacts_to_clear(
        now=moment, unfinished_before=moment - timedelta(seconds=UNFINISHED_S)
    ):
        try:
            delete_bytes(store, artifact, storage)
        except StorageError as exc:
            _log.warning("artifact %s: its bytes were not deleted: %s", artifact.id, exc)
            continue
        store.artifact_bytes_gone(artifact.id, now=now)
        cleared += 1
    return cleared


def delete_org_bytes(store: Any, org: str, *, storage: ArtifactStorage) -> None:
    """Before an org's rows are purged: what it keeps outside the database.
    Raises `StorageError`, and the purge waits: the rows are the only record."""
    for artifact in store.artifacts_in_storage(org):
        delete_bytes(store, artifact, storage)
        store.delete_artifact(artifact.id)


# -- what a page is told -------------------------------------------------------


def url_of(artifact_id: str, app_url: str) -> str:
    """The web app's page for it: what the agent puts in its reply."""
    return f"{app_url.rstrip('/')}/artifacts/{artifact_id}"


def view(store: Any, artifact: Any, *, app_url: str) -> dict[str, Any]:
    return views(store, [artifact], app_url=app_url)[0]


def views(store: Any, artifacts: Iterable[Any], *, app_url: str) -> list[dict[str, Any]]:
    names: dict[str, tuple[str, bool]] = {}
    shown = []
    for a in artifacts:
        if a.box_id not in names:
            box, meta = store.get_box(a.box_id), store.meta_for_box(a.box_id)
            names[a.box_id] = (
                (meta.display_name if meta else None) or (box.name if box else a.box_id),
                box is not None and box.status != "torn_down",
            )
        shown.append(
            {
                "id": a.id,
                "box_id": a.box_id,
                "box_name": names[a.box_id][0],
                "org": a.org,
                "client": a.client,
                "title": a.title,
                "name": a.name,
                "kind": a.kind,
                "size": a.size,
                "status": a.status,
                "note": a.note,
                "decided_by": a.decided_by,
                "decided_at": a.decided_at,
                "created_at": a.created_at,
                "expires_at": a.expires_at,
                # Its bytes are kept: False is a row kept as history.
                "available": a.bytes_gone_at is None and a.status != "uploading",
                "client_sees": a.client_sees,
                "session_id": a.session_id,
                "url": url_of(a.id, app_url),
            }
        )
    return shown


def in_conversation(store: Any, artifact: Any) -> tuple[str | None, bool]:
    """The stored session its answer is said in, and whether a person reads it.

    The conversation the turn was recorded in, else the one a notice was said
    in (a second round is published from the answer to the first), else what
    the box said. A schedule's session is the agent's own: it carries on there,
    and nobody is reading.
    """
    run = store.get_run(artifact.run_id) if artifact.run_id else None
    session = conversation_of(store, artifact.run_id)
    if session is None and run is not None and run.trigger_kind == "notice":
        session = session_of(run)
    if session is not None:
        return session, True
    talked = run is None or run.trigger_kind in ("chat", "notice")
    return artifact.session_id, talked and artifact.session_id is not None
