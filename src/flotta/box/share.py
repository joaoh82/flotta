"""`flotta-share`: publish a file from this box so a person can see it (FLOTTA-316).

Runs on the box, by the agent. Nobody but the agent can open a path on it, so
anything a person is meant to look at is published: a picture, a page with its
assets, a PDF, a document.

    flotta-share <file or folder> [--title "<what it is>"] [--approve]

It prints an address for the agent to put in its reply, which the conversation
shows as the thing itself. With `--approve` it waits for a person to approve it
or ask for changes, and their answer comes back to this conversation.

A page is published with what it loads: give the folder that holds `index.html`,
or the page itself, and the local files it names are found and sent along. What
is never sent: hidden files, links, and `node_modules`.

With the box's own `box:peer` token, as `flotta-handoff` uses.
`flotta.box.path_guard` calls `share` too, for a path an agent left in a reply.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any
from urllib.parse import unquote, urlencode, urlsplit

from flotta.box.pulls import PrError, _where

USAGE = 'usage: flotta-share <file or folder> [--title "<what it is>"] [--approve]\n'

#: What the control plane takes (`flotta.artifacts`), checked here first so an
#: agent is told before 50 MB has gone anywhere. A test keeps them the same.
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_BUNDLE_BYTES = 50 * 1024 * 1024
MAX_FILES = 500
#: For 50 MB on a slow uplink.
TIMEOUT_S = 180.0

#: Where Hermes says which conversation a command runs in.
SESSION_ENV = "HERMES_SESSION_ID"

_PAGE = (".html", ".htm")
#: What names another file in a page, a stylesheet or a module.
_REFERENCES = (
    re.compile(r"""\b(?:src|href|poster|data-src)\s*=\s*["']([^"'<>]+)["']""", re.I),
    re.compile(r"""url\(\s*["']?([^"')]+)["']?\s*\)""", re.I),
    re.compile(r"""@import\s+["']([^"']+)["']""", re.I),
    re.compile(r"""\b(?:from|import)\s*\(?\s*["'](\.{1,2}/[^"']+)["']"""),
)
_SRCSET = re.compile(r"""\bsrcset\s*=\s*["']([^"']+)["']""", re.I)
#: The elements whose address the page itself loads, unlike a link's.
_LOADED = re.compile(
    r"""<(?:script|img|source|iframe|link|video|audio)\b[^>]*?\b(?:src|href)\s*=\s*["']([^"']+)""",
    re.I,
)


@dataclass(slots=True)
class Package:
    """What is to be sent: one file, or a page's files by their path in its folder."""

    name: str
    files: dict[str, Path]
    bundle: bool
    size: int = 0
    #: What the agent should know about how it will look.
    warnings: list[str] = field(default_factory=list)


Send = Callable[..., dict[str, Any]]


def _mb(size: int) -> str:
    if size < 1024 * 1024:
        return f"{max(1, round(size / 1024))} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _page_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _warnings(page: Path) -> list[str]:
    """What in a page will not work in a preview, for the agent to fix first."""
    loaded = _LOADED.findall(_page_text(page))
    remote = [u for u in loaded if u.startswith(("http://", "https://", "//"))]
    rooted = [u for u in loaded if u.startswith("/") and not u.startswith("//")]
    said = []
    if remote:
        said.append(
            f"the page loads {remote[0]} from the internet, which a preview never does. "
            "Download it next to the page and use the copy"
        )
    if rooted:
        said.append(
            f"the page loads {rooted[0]} by an address from the site's root, which is not found "
            f"in a preview. Make it relative ({rooted[0].lstrip('/')})"
        )
    return said


def _hidden(path: Path) -> bool:
    return any(part.startswith(".") for part in path.parts)


def _folder_files(folder: Path) -> dict[str, Path]:
    """Every file to publish of a page's folder, by its path in it."""
    found: dict[str, Path] = {}
    for root, dirs, names in os.walk(folder, followlinks=False):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".") and d != "node_modules" and not (Path(root) / d).is_symlink()
        )
        for name in sorted(names):
            path = Path(root) / name
            if name.startswith(".") or path.is_symlink() or not path.is_file():
                continue
            found[path.relative_to(folder).as_posix()] = path
            if len(found) > MAX_FILES:
                raise PrError(
                    f"{folder.name} has more than {MAX_FILES} files. Publish the built page's "
                    "folder, not a whole project"
                )
    return found


def _page_files(page: Path) -> dict[str, Path]:
    """A page and the local files it loads, by their path beside it: what a
    preview of `page.html` needs when the rest of its folder is something else."""
    folder = page.parent.resolve()
    found = {page.name: page}
    queue = [page]
    while queue and len(found) <= MAX_FILES:
        current = queue.pop()
        text = _page_text(current)
        names = [n for pattern in _REFERENCES for n in pattern.findall(text)]
        for srcset in _SRCSET.findall(text):
            names += [part.split()[0] for part in srcset.split(",") if part.split()]
        for name in names:
            parts = urlsplit(name.strip())
            if parts.scheme or parts.netloc or not parts.path or parts.path.startswith("/"):
                continue
            target = current.parent / unquote(parts.path)
            try:
                inside = target.resolve().relative_to(folder)
            except (ValueError, OSError):
                continue
            key = inside.as_posix()
            if key in found or _hidden(inside) or target.is_symlink() or not target.is_file():
                continue
            found[key] = target
            if target.suffix.lower() in (*_PAGE, ".css", ".js", ".mjs", ".svg"):
                queue.append(target)
    return found


def package(path: Path) -> Package:
    """What publishing `path` sends. `PrError` says why it cannot be."""
    path = path.expanduser()
    if not path.exists():
        raise PrError(f"there is no {path} on this box")
    if path.is_dir():
        files = _folder_files(path)
        if "index.html" not in files:
            raise PrError(
                f"{path} has no index.html in it. Publish a folder only when it holds a page; "
                "otherwise publish the file itself"
            )
        name = path.resolve().name
        found = Package(name, files, True, warnings=_warnings(files["index.html"]))
    elif not path.is_file():
        raise PrError(f"{path} is not a file or a folder")
    elif path.suffix.lower() in _PAGE:
        files = _page_files(path)
        bundle = len(files) > 1
        if bundle and "index.html" not in files:
            files["index.html"] = path
        found = Package(path.name, files, bundle, warnings=_warnings(path))
    else:
        found = Package(path.name, {path.name: path}, False)
    for file in found.files.values():
        size = file.stat().st_size
        found.size += size
        if size > MAX_FILE_BYTES:
            raise PrError(
                f"{file.name} is {_mb(size)}, and a file may be at most {_mb(MAX_FILE_BYTES)}. "
                "Make it smaller: resize or compress it"
            )
    if found.size > MAX_BUNDLE_BYTES:
        raise PrError(
            f"{path.name} is {_mb(found.size)} with its assets, and a page may be at most "
            f"{_mb(MAX_BUNDLE_BYTES)}. Compress its pictures, or leave out what it doesn't load"
        )
    return found


def _send(url: str, body: IO[bytes], size: int, *, token: str, timeout: float) -> dict[str, Any]:
    """One upload. stdlib, as every box command's call is."""
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            answer = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode()).get("detail", "")
        except Exception:  # noqa: BLE001 - a proxy's page is not ours to read
            detail = ""
        raise PrError(f"it was refused ({exc.code}): {detail or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise PrError(f"cannot reach the control plane: {exc.reason}") from exc
    except (ValueError, TimeoutError, OSError) as exc:
        raise PrError(f"the upload did not finish: {exc}") from exc
    if not isinstance(answer, dict) or not isinstance(answer.get("artifact"), dict):
        raise PrError("bad answer from the control plane")
    return answer


def share(
    found: Package,
    *,
    title: str | None = None,
    approve: bool = False,
    session: str | None = None,
    env: dict[str, str],
    send: Send = _send,
    timeout: float = TIMEOUT_S,
) -> dict[str, Any]:
    """Publish `found`: the control plane's answer, with the artifact and its address."""
    base, token, box = _where(env, "this box has no token of its own, so it cannot publish")
    query = {"name": found.name}
    if title:
        query["title"] = title
    if found.bundle:
        query["bundle"] = "1"
    if approve:
        query["approve"] = "1"
    session = session or (env.get(SESSION_ENV) or "").strip()
    if session:
        query["session"] = session
    url = f"{base}/api/boxes/{box}/artifacts?{urlencode(query)}"
    with tempfile.TemporaryFile() as body:
        if found.bundle:
            with zipfile.ZipFile(body, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, path in sorted(found.files.items()):
                    # Written by name, not `write`: a date before 1980 is a ValueError there.
                    archive.writestr(zipfile.ZipInfo(name), path.read_bytes(), zipfile.ZIP_DEFLATED)
        else:
            body.write(next(iter(found.files.values())).read_bytes())
        size = body.tell()
        body.seek(0)
        return send(url, body, size, token=token, timeout=timeout)


#: Published again unchanged, with its answer given: nobody is asked twice.
_ANSWERED = {
    "approved": "It was approved, so nobody is asked again.",
    "changes_requested": "Changes were asked for and nothing in it has changed, so nobody is "
    "asked again. Make the changes, then publish it again.",
}


def told(found: Package, answer: dict[str, Any]) -> str:
    """What the agent is to do now."""
    artifact = answer["artifact"]
    what = "a page" if artifact.get("kind") == "html" else "a file"
    if len(found.files) > 1:
        what += f" with {len(found.files) - 1} file(s) beside it"
    lines = [
        f'Published "{artifact.get("title")}": {what}, {_mb(found.size)}. Its address:',
        "",
        str(artifact.get("url")),
        "",
        "Put that address in your reply, on a line of its own and exactly as it is: the person "
        "sees the thing itself there. Do not give them the path on this box.",
    ]
    if artifact.get("status") == "waiting":
        lines.append(
            "It waits for someone to approve it or ask for changes. Say in your reply what they "
            "are approving, then end your turn: their answer comes to you in this conversation."
        )
    if not answer.get("new", True):
        lines.append("It was published already; this is the same one.")
        if artifact.get("status") in _ANSWERED:
            lines.append(_ANSWERED[artifact["status"]])
    lines += [f"Warning: {warning}, then publish it again." for warning in found.warnings]
    return "\n".join(lines) + "\n"


def main(
    argv: list[str] | None = None,
    *,
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
    env: dict[str, str] | None = None,
    send: Send | None = None,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    env = dict(os.environ) if env is None else env

    path, title, approve, rest = None, None, False, list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == "--title" and rest:
            title = rest.pop(0)
        elif arg.startswith("--title="):
            title = arg.removeprefix("--title=")
        elif arg == "--approve":
            approve = True
        elif path is None and not arg.startswith("--"):
            path = arg
        else:
            path = None
            break
    if not path or rest:
        stderr.write(USAGE)
        return 2
    try:
        found = package(Path(path))
        answer = share(found, title=title, approve=approve, env=env, send=send or _send)
    except (PrError, OSError) as exc:
        print(
            f"flotta-share: {exc}. Nothing was published. Never give a person a path on this "
            "box instead: they cannot open it. If it cannot be fixed, tell them what went wrong.",
            file=stderr,
        )
        return 2
    stdout.write(told(found, answer))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised as a console script
    raise SystemExit(main())
