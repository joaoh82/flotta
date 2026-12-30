"""A stand-in for `hermes serve`, for an agent on `local://` (M12.6).

The whole product path (sign in, create an agent, talk to it) has to run on
one machine for $0, with no Fly and no model call. So a local box runs this
instead of Hermes: it speaks enough of Hermes's protocol for a conversation,
and its replies are scripted.

**What it speaks is what the clients use, and nothing else.**

- The handshake the door does for a browser (`door.app.hermes_ticket`) and
  `flotta chat` does for itself: `POST /auth/password-login` answers with a
  session cookie, `POST /api/auth/ws-ticket` trades it for a one-use ticket,
  and `/api/ws?ticket=` opens the socket. Gated by the same two variables a
  real box reads (`HERMES_DASHBOARD_BASIC_AUTH_*`), so a door holding the
  wrong password is refused here as it would be on Fly.
- On the socket: `gateway.ready` first, then `session.create`,
  `session.most_recent`, `session.resume`, `config.set` for the model, and
  `prompt.submit`. A turn streams
  `message.delta` events and ends with `message.complete`, and the submit's
  own reply is only an acknowledgement, as Hermes's is.

**Hermes's two session ids are kept, on purpose.** The id `session.create`
and `session.resume` answer with is the *live* one, the one `prompt.submit`
takes; `session.most_recent` names the *stored* one, the one `session.resume`
takes. Using either in the other's place is `session not found`. Collapsing
them here would let a client that confuses them pass every local test and
fail on the first real box, and that confusion has shipped once already.

**Standing instructions are fixed when a session starts**, as Hermes renders
its system prompt once per session (FLOTTA-58). `SOUL.md` is seeded from
`$FLOTTA_INSTRUCTIONS` once, as the box's entrypoint does, and rewritten by
`set_instructions` through `LocalBackend.exec`. Each session keeps the copy it
started with and its replies quote it, so a client that resumes a session older
than an edit can be seen doing so, for $0.

**So is the model, until something switches it** (FLOTTA-101). A session keeps
the model it started on across a restart, as Hermes's resume restores it, and
only `config.set` moves it. A client that resumes without switching can be seen
answering on the old model, for $0.

**And `config.set` can answer success without moving it.** A resume answers
before its agent exists, and Hermes's build then restores the stored model. Only
a bare model waits for that build and switches the agent, announcing it in a
`session.info`; `--provider` skips the wait, and what it writes the build ignores.
Here an agent is unbuilt until something needs it, which is the longest that
window can be, so a client that trusts the reply can be seen on the old model.

Conversations are kept under `--home`, so stopping and starting the agent
keeps them, as a real box's volume does. Live ids are not kept: like Hermes's,
they belong to the process.

Run as `python -m flotta.backends.standin`; `LocalBackend` does. It binds
loopback only. It opens no connection of its own but one, when a message asks
it to publish something (`!share`): to the control plane it was given, with its
own token, as `flotta-share` does on a real box.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import re
import secrets
import struct
import tempfile
import time
import weakref
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aiohttp import WSCloseCode, WSMsgType, web

LOGIN_PATH = "/auth/password-login"
TICKET_PATH = "/api/auth/ws-ticket"
SOCKET_PATH = "/api/ws"
SESSION_COOKIE = "hermes_session_at"
USERNAME_ENV = "HERMES_DASHBOARD_BASIC_AUTH_USERNAME"
PASSWORD_ENV = "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD"
#: What `GET /` says it is. `LocalBackend` reads it to tell its own agent from
#: whatever else might hold the port.
KIND = "flotta-standin"
#: Hermes's own socket ticket lasts thirty seconds and opens one socket.
TICKET_TTL_S = 30
#: `JSON-RPC`'s code for a method nobody serves.
METHOD_NOT_FOUND = -32601
#: What Hermes answers a `prompt.submit` naming a session it does not hold.
SESSION_NOT_FOUND = 4001
SESSION_BUSY = 4009
#: What Hermes's `config.set` answers a key it has no setter for.
UNKNOWN_CONFIG_KEY = 4002


def reply_to(
    text: str, *, name: str, turn: int, soul: str | None = None, model: str | None = None
) -> str:
    """The scripted answer: who said it, what it heard, and how far along.

    The turn number is what shows a conversation was kept: ask again after the
    agent has slept and the count carries on. `soul` is the instructions this
    session started with; their first line shows which ones it is following.
    `model` is the one this session is on, which it never calls: it shows
    whether a change of model reached the conversation (FLOTTA-85, FLOTTA-101).
    """
    said = f"This is {name}, a local stand-in with no model"
    if model:
        said += f" (set to run {model})"
    said += f". You said: {text.strip()!r}. That is message {turn} in this conversation."
    first = (soul or "").strip().splitlines()[:1]
    if first:
        said += f" My standing instructions begin: {first[0]!r}."
    return said


#: Where a box's `$FLOTTA_INSTRUCTIONS` arrives, as on a real box.
INSTRUCTIONS_ENV = "FLOTTA_INSTRUCTIONS"
#: The model a box is set to run, read once at boot, as a real box's entrypoint does.
MODEL_ENV = "FLOTTA_MODEL"


def soul_path(home: Path) -> Path:
    """`$HERMES_HOME/SOUL.md`: `--home` holds this agent's `hermes` directory."""
    return home / "hermes" / "SOUL.md"


def seed_soul(home: Path, env: dict[str, str]) -> None:
    """Write `SOUL.md` from the instructions an agent was created with, once.

    What `fly/box_entrypoint.sh` does: only when there is none, because after
    that the file on the volume is the agent's, and rewriting it is
    `set_instructions`'s job.
    """
    instructions = env.get(INSTRUCTIONS_ENV) or ""
    path = soul_path(home)
    if instructions and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(instructions + "\n", encoding="utf-8")


#: Messages that script a turn the way a real agent's goes, so a client can be
#: tried against tools and approvals with no model: `!tool` uses one, `!approve`
#: asks first. The frames are the shapes captured off a live gateway (v2026.9.14).
TOOL_TRIGGER = "!tool"
APPROVE_TRIGGER = "!approve"
#: `!share` makes a picture and a page and replies with their paths, as an agent
#: did to a client on 2026-12-14, and the box's own guard publishes them;
#: `!share approve` publishes the page with `flotta-share --approve` (FLOTTA-316).
SHARE_TRIGGER = "!share"
#: `!work` takes its time (`!work 60` for a minute; 45 seconds unless told), so a
#: page can be seen waiting on an agent at work. `!fail` begins the same way and
#: dies, leaving the row Hermes leaves where a turn failed (FLOTTA-337). A turn is
#: its own socket's here, so a page reloaded during `!work` finds it gone.
WORK_TRIGGER = "!work"
FAIL_TRIGGER = "!fail"
WORK_SECONDS = 45.0
#: Hermes's `PARTIAL_FAILED_TURN_NOTICE` and `FAILED_TURN_DISPLAY_KIND`, word for word.
FAILED_TURN_NOTICE = (
    "This turn did not complete. Some actions may already have run; verify their effects "
    "before resending."
)
FAILED_TURN_KIND = "failed_turn"
FAILED_TURN_ERROR = "HTTP 500: the stand-in was asked to fail."
#: A frame to send, seconds to wait, or work to do first for the frames it answers with.
Step = str | float | Callable[[], list[str]]
#: A reference in a prompt, quoted when the path has a space, as Hermes writes one.
FILE_REF = re.compile(r"""@file:(?:"([^"\n]+)"|(\S+))""")
#: uvicorn's default `ws_max_size`, which is what the door runs with.
DOOR_FRAME_LIMIT = 16 * 1024 * 1024

PROBE_COMMAND = "rm -rf /tmp/flotta-standin-probe"


class Agent:
    """One stand-in's state: stored conversations, plus this process's live ids."""

    def __init__(
        self,
        *,
        name: str,
        home: Path,
        credentials: tuple[str, str] | None,
        model: str | None = None,
    ) -> None:
        self.model = model
        self.name = name
        self.store = home / "hermes" / "sessions.json"
        self.soul = soul_path(home)
        self.credentials = credentials
        self.cookies: set[str] = set()
        self.tickets: dict[str, float] = {}
        #: live id -> stored id. Per process, as Hermes's are.
        self.live: dict[str, str] = {}
        # Resumed, with no agent built yet: see the module docstring.
        self.unbuilt: set[str] = set()
        #: An approval asked and not yet answered: its request id -> (live id, stored id).
        self.asked: dict[str, tuple[str, str]] = {}
        self.attachments = home / "hermes" / "attachments"
        #: The live ids with a turn that is taking its time (`!work`, `!fail`).
        self.working: set[str] = set()
        #: Images waiting for the next `prompt.submit`: live id -> paths.
        self.images: dict[str, list[str]] = {}

    # -- stored conversations -------------------------------------------------

    def load(self) -> dict[str, Any]:
        try:
            return json.loads(self.store.read_text())
        except FileNotFoundError:
            return {}

    def save(self, sessions: dict[str, Any]) -> None:
        self.store.parent.mkdir(parents=True, exist_ok=True)
        partial = self.store.with_suffix(".partial")
        partial.write_text(json.dumps(sessions, indent=1))
        partial.replace(self.store)

    def read_soul(self) -> str | None:
        try:
            return self.soul.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def attach(self, stored_id: str) -> str:
        live_id = f"live-{secrets.token_hex(6)}"
        self.live[live_id] = stored_id
        return live_id

    def resume(self, stored_id: str) -> str:
        live_id = self.attach(stored_id)
        self.unbuilt.add(live_id)
        return live_id

    # -- the handshake ----------------------------------------------------------

    def admits_login(self, body: dict[str, Any]) -> bool:
        if self.credentials is None:
            return True
        username, password = self.credentials
        # Both compared, always: stopping at a wrong username would time it.
        right_user = secrets.compare_digest(str(body.get("username") or ""), username)
        right_password = secrets.compare_digest(str(body.get("password") or ""), password)
        return right_user and right_password

    def take_ticket(self, ticket: str | None) -> bool:
        if self.credentials is None:
            return True
        expires = self.tickets.pop(ticket or "", None)
        return expires is not None and expires > time.time()


AGENT: web.AppKey[Agent] = web.AppKey("agent", Agent)
#: Every socket open on this agent, so stopping it ends them, as a stopped
#: machine does, rather than holding them for the web server's minute of grace.
SOCKETS: web.AppKey[weakref.WeakSet[web.WebSocketResponse]] = web.AppKey("sockets", weakref.WeakSet)


async def _ready(request: web.Request) -> web.Response:
    agent = request.app[AGENT]
    return web.json_response({"agent": KIND, "box": agent.name, "pid": os.getpid()})


async def _login(request: web.Request) -> web.Response:
    agent = request.app[AGENT]
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not agent.admits_login(body if isinstance(body, dict) else {}):
        return web.json_response({"detail": "Invalid credentials"}, status=401)
    cookie = secrets.token_urlsafe(24)
    agent.cookies.add(cookie)
    response = web.json_response({"ok": True})
    response.set_cookie(SESSION_COOKIE, cookie, httponly=True)
    return response


async def _ticket(request: web.Request) -> web.Response:
    agent = request.app[AGENT]
    if agent.credentials is not None and request.cookies.get(SESSION_COOKIE) not in agent.cookies:
        return web.json_response({"detail": "Unauthorized"}, status=401)
    ticket = secrets.token_urlsafe(24)
    agent.tickets[ticket] = time.time() + TICKET_TTL_S
    return web.json_response({"ticket": ticket, "ttl_seconds": TICKET_TTL_S})


def _event(kind: str, payload: dict[str, Any], session_id: str | None = None) -> str:
    params: dict[str, Any] = {"type": kind, "payload": payload}
    if session_id is not None:
        params["session_id"] = session_id
    return json.dumps({"jsonrpc": "2.0", "method": "event", "params": params})


def _session_info(model: str | None, live_id: str) -> str:
    return _event("session.info", {"model": model or ""}, live_id)


def _result(rid: Any, result: dict[str, Any]) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": rid, "result": result})


def _error(rid: Any, code: int, message: str) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})


async def _socket(request: web.Request) -> web.StreamResponse:
    agent = request.app[AGENT]
    if not agent.take_ticket(request.query.get("ticket")):
        return web.json_response({"detail": "Unauthorized"}, status=401)
    # What a browser may send through the door, which is what a real box takes.
    ws = web.WebSocketResponse(max_msg_size=DOOR_FRAME_LIMIT)
    await ws.prepare(request)
    request.app[SOCKETS].add(ws)
    await ws.send_str(_event("gateway.ready", {"skin": {}, "change_events": True, "standin": True}))
    slow: set[asyncio.Task[None]] = set()
    try:
        async for message in ws:
            if message.type is not WSMsgType.TEXT:
                break
            try:
                frame = json.loads(message.data)
            except ValueError:
                continue
            if not isinstance(frame, dict):
                continue
            steps = _answer(agent, frame)
            if any(isinstance(step, float) for step in steps):
                # Beside the loop, which must keep reading: a socket nobody reads
                # answers no ping either, and the door gives it up.
                live_id = str(frame["params"]["session_id"])
                agent.working.add(live_id)
                task = asyncio.create_task(_work(ws, steps))
                slow.add(task)
                task.add_done_callback(slow.discard)
                # Here, not in the task: one cancelled before it began runs nothing of its own.
                task.add_done_callback(lambda _, live_id=live_id: agent.working.discard(live_id))
            else:
                await _send(ws, steps)
    finally:
        for task in slow:
            task.cancel()
    return ws


async def _send(ws: web.WebSocketResponse, steps: list[Step]) -> None:
    for step in steps:
        if isinstance(step, float):
            await asyncio.sleep(step)
            continue
        # Work that takes a moment is off the loop, with what it says next.
        frames = [step] if isinstance(step, str) else await asyncio.to_thread(step)
        for out in frames:
            await ws.send_str(out)
            # A beat between frames, so a client sees a stream rather than one
            # burst: that is the shape it has to handle on a real box.
            await asyncio.sleep(0)


async def _work(ws: web.WebSocketResponse, steps: list[Step]) -> None:
    """A turn that takes its time, until it ends or its socket does."""
    with contextlib.suppress(ConnectionError):  # The page went away; so did its turn.
        await _send(ws, steps)


def _streamed(text: str, live_id: str) -> list[str]:
    """`text` as the deltas a gateway streams it in, a word at a time."""
    words = text.split(" ")
    return [
        _event("message.delta", {"text": word + (" " if i < len(words) - 1 else "")}, live_id)
        for i, word in enumerate(words)
    ]


def _tool(live_id: str, context: str) -> list[str]:
    """One terminal command, as a gateway reports it."""
    tool_id = f"call_{secrets.token_hex(6)}"
    args = {"command": context}
    return [
        _event("tool.generating", {"name": "terminal"}, live_id),
        _event(
            "tool.start",
            {"tool_id": tool_id, "name": "terminal", "context": context, "args": args},
            live_id,
        ),
        _event(
            "tool.complete",
            {
                "tool_id": tool_id,
                "name": "terminal",
                "duration_s": 0.02,
                "result": {"error": None, "exit_code": 0, "output": ""},
                "args": args,
            },
            live_id,
        ),
    ]


def _finish(agent: Agent, stored_id: str, live_id: str, answer: str) -> list[str]:
    """End a turn with `answer`, kept in the conversation."""
    sessions = agent.load()
    if stored_id in sessions:
        sessions[stored_id]["messages"].append(
            {"role": "assistant", "text": answer, "timestamp": time.time()}
        )
        agent.save(sessions)
    return [
        *_streamed(answer, live_id),
        _event("message.complete", {"text": answer, "status": "complete"}, live_id),
    ]


def _step(live_id: str, tool: str, context: str, seconds: float) -> list[str | float]:
    """One tool that takes `seconds`: started now, finished after them."""
    about = {"tool_id": f"call_{secrets.token_hex(6)}", "name": tool, "args": {}}
    result = {"error": None, "exit_code": 0, "output": ""}
    return [
        _event("tool.start", {**about, "context": context}, live_id),
        float(seconds),
        _event("tool.complete", {**about, "duration_s": seconds, "result": result}, live_id),
    ]


def _fail(agent: Agent, stored_id: str, live_id: str) -> list[str]:
    """End a turn as Hermes ends one that failed: its own row kept, and the error said once."""
    surface = {"layer": "provider", "code": "server_error", "retryable": True}
    sessions = agent.load()
    if stored_id in sessions:
        sessions[stored_id]["messages"].append(
            {
                "role": "assistant",
                "text": FAILED_TURN_NOTICE,
                "timestamp": time.time(),
                "display_kind": FAILED_TURN_KIND,
                "display_metadata": {"error": FAILED_TURN_ERROR, "error_surface": surface},
            }
        )
        agent.save(sessions)
    ended = {"text": FAILED_TURN_ERROR, "status": "error", "error_surface": surface}
    return [_event("message.complete", ended, live_id)]


def _work_seconds(text: str) -> float:
    """How long `!work` was asked to take, held to ten minutes."""
    try:
        return min(max(float(text.split()[1]), 0.0), 600.0)
    except (IndexError, ValueError):
        return WORK_SECONDS


def _answered(agent: Agent, rid: str, result: Any) -> list[str]:
    """A person's answer to an approval this agent asked for: run it, or not."""
    live_id, stored_id = agent.asked.pop(rid)
    choice = result.get("choice") if isinstance(result, dict) else None
    if choice in ("once", "session"):
        return [
            *_tool(live_id, PROBE_COMMAND),
            *_finish(agent, stored_id, live_id, f"Approved ({choice}), so I ran it."),
        ]
    return _finish(agent, stored_id, live_id, f"Not approved ({choice}), so I did not run it.")


def _keep_upload(agent: Agent, name: str, data_url: str) -> Path:
    """
    Decode an upload onto this agent's disk, under the name's last part only.
    A name already taken gets a number, as on Hermes: the path is the upload's
    identity, so two `report.txt`s must not be one file.
    """
    agent.attachments.mkdir(parents=True, exist_ok=True)
    wanted = Path(Path(name).name or "attachment")
    path = agent.attachments / wanted
    number = 2
    while True:
        try:
            upload = path.open("xb")
            break
        except FileExistsError:
            path = agent.attachments / f"{wanted.stem}-{number}{wanted.suffix}"
            number += 1
    with upload:
        upload.write(base64.b64decode(data_url.partition("base64,")[2] or data_url))
    return path


def _contents(path: Path) -> str:
    """What Hermes inlines for a reference: the text, or a line about a binary file."""
    try:
        return path.read_text()
    except UnicodeDecodeError:
        return f"{path.name} is a binary file on disk."


def _kept_prompt(agent: Agent, live_id: str, text: str) -> str:
    """
    A prompt as Hermes stores it: a referenced file's contents appended, then a
    line per image. A client reading its history has to cope with this, so a
    stand-in that kept the prompt clean would hide it.
    """
    files = [quoted or plain for quoted, plain in FILE_REF.findall(text)]
    blocks = [_contents(Path(f)) for f in files if Path(f).is_file()]
    kept = f"{text}\n\n--- Attached Context ---\n\n" + "\n\n".join(blocks) if blocks else text
    images = agent.images.pop(live_id, [])
    if images:
        kept = "\n".join([kept, *(f"@image:{path}" for path in images), "[image]"])
    return kept


def _preview_theme(folder: Path) -> None:
    """A picture and a page with its own stylesheet and script, to publish."""
    page = folder / "preview-tema"
    (page / "assets").mkdir(parents=True)
    width, height = 480, 270
    rows = b"".join(
        b"\0" + bytes(c for x in range(width) for c in (35, 70 + x * 120 // width, 224 - y // 3))
        for y in range(height)
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    (page / "previa-tema.png").write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )
    (page / "index.html").write_text(
        '<!doctype html><html lang="pt"><meta charset="utf-8"><title>Prévia do tema</title>\n'
        '<link rel="stylesheet" href="assets/tema.css">\n'
        "<main><h1>Novo tema</h1><p>O botão abaixo funciona.</p>\n"
        '<button id="more">Cliques: <span id="n">0</span></button></main>\n'
        '<script src="assets/tema.js"></script></html>\n',
        encoding="utf-8",
    )
    (page / "assets" / "tema.css").write_text(
        "body{margin:0;font-family:system-ui;background:#0b3b4a;color:#f5f4ef}\n"
        "main{padding:3rem}button{font:inherit;padding:.75rem 1.25rem;border:0;"
        "border-radius:.5rem;background:#ff6a3d;color:#0e1726;cursor:pointer}\n"
    )
    (page / "assets" / "tema.js").write_text(
        "const n = document.getElementById('n');\n"
        "document.getElementById('more').onclick = () => { n.textContent = +n.textContent + 1; };\n"
    )


def _share(agent: Agent, stored_id: str, live_id: str, *, approve: bool) -> list[str]:
    """Publish with the code a real box runs: its command, or its guard on a reply."""
    from flotta.box import path_guard, share
    from flotta.box.pulls import PrError

    # A turn that makes something takes a moment; by then the door has recorded it.
    time.sleep(1)
    folder = Path(tempfile.mkdtemp(prefix="flotta-standin-"))
    _preview_theme(folder)
    page = folder / "preview-tema"
    env = {**os.environ, share.SESSION_ENV: stored_id}
    if approve:
        try:
            answer = share.share(share.package(page), title="Novo tema", approve=True, env=env)
        except PrError as exc:
            return _finish(agent, stored_id, live_id, f"I could not publish it: {exc}.")
        said = f"O novo tema está pronto. Posso publicar no site?\n\n{answer['artifact']['url']}"
        command = f'flotta-share {page} --title "Novo tema" --approve'
        return [*_tool(live_id, command), *_finish(agent, stored_id, live_id, said)]
    said = (
        f"A prévia está pronta. Abra `{page}/previa-tema.png` para ver a imagem, ou "
        f"`{page}/index.html` para ver a página."
    )
    kept = path_guard.rewrite(said, session=stored_id, env=env) or said
    # What streamed is what the model wrote; what ends the turn is what is kept,
    # as with Hermes's `transform_llm_output`.
    *_, complete = _finish(agent, stored_id, live_id, kept)
    return [*_streamed(said, live_id), complete]


def _answer(agent: Agent, frame: dict[str, Any]) -> list[Step]:
    """Every frame one request produces, in the order they are sent; a callable
    is work to do first, for the frames it answers with, and a float a wait in seconds."""
    rid = frame.get("id")
    method = frame.get("method")
    params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
    if method is None and isinstance(rid, str) and rid in agent.asked:
        return _answered(agent, rid, frame.get("result"))
    sessions = agent.load()

    if method == "session.create":
        stored_id = f"stored-{secrets.token_hex(6)}"
        sessions[stored_id] = {
            "title": str(params.get("title") or ""),
            "started_at": time.time(),
            "messages": [],
            # Fixed now, as a real session's system prompt is.
            "soul": agent.read_soul(),
            # Kept with the session, as Hermes keeps it in the session's row.
            "model": agent.model,
        }
        agent.save(sessions)
        return [
            _result(rid, {"session_id": agent.attach(stored_id), "stored_session_id": stored_id})
        ]

    if method == "session.most_recent":
        if not sessions:
            return [_result(rid, {"session_id": None})]
        stored_id, row = max(sessions.items(), key=lambda item: item[1]["started_at"])
        return [
            _result(
                rid,
                {"session_id": stored_id, "title": row["title"], "started_at": row["started_at"]},
            )
        ]

    if method == "session.list":
        # Newest first, and only once something was said, as Hermes's listing is.
        rows = sorted(sessions.items(), key=lambda item: item[1]["started_at"], reverse=True)
        return [
            _result(
                rid,
                {
                    "sessions": [
                        {
                            "id": stored_id,
                            "title": row["title"],
                            "started_at": row["started_at"],
                            "source": "tui",
                            "_lineage_root_id": None,
                        }
                        for stored_id, row in rows
                        if row["messages"]
                    ]
                },
            )
        ]

    if method == "session.resume":
        stored_id = str(params.get("session_id") or "")
        if stored_id not in sessions:
            return [_error(rid, SESSION_NOT_FOUND, f"session not found: {stored_id}")]
        return [
            _result(
                rid,
                {
                    "session_id": agent.resume(stored_id),
                    "resumed": stored_id,
                    "messages": sessions[stored_id]["messages"],
                    "info": {
                        "model": sessions[stored_id].get("model") or "",
                        "provider": "standin" if sessions[stored_id].get("model") else "",
                    },
                },
            )
        ]

    if method == "config.set":
        if params.get("key") != "model":
            return [_error(rid, UNKNOWN_CONFIG_KEY, f"unknown config key: {params.get('key')}")]
        live_id = str(params.get("session_id") or "")
        stored_id = agent.live.get(live_id)
        if stored_id is None or stored_id not in sessions:
            return [_error(rid, SESSION_NOT_FOUND, f"session not found: {live_id}")]
        # `<model> --provider <name>`, as Hermes reads it.
        value = str(params.get("value") or "")
        model = value.split(" --")[0].strip()
        reply = _result(rid, {"key": "model", "value": model, "scope": "session"})
        built = live_id not in agent.unbuilt
        if not built and " --provider " in value:
            return [reply]
        agent.unbuilt.discard(live_id)
        # A build announces the model it restored, and the switch then its own.
        announced = [] if built else [_session_info(sessions[stored_id].get("model"), live_id)]
        sessions[stored_id]["model"] = model
        agent.save(sessions)
        return [*announced, _session_info(model, live_id), reply]

    if method == "prompt.submit":
        live_id = str(params.get("session_id") or "")
        stored_id = agent.live.get(live_id)
        if stored_id is None or stored_id not in sessions:
            return [_error(rid, SESSION_NOT_FOUND, f"session not found: {live_id}")]
        if live_id in agent.working:
            return [_error(rid, SESSION_BUSY, "session busy")]
        agent.unbuilt.discard(live_id)
        text = str(params.get("text") or "")
        messages = sessions[stored_id]["messages"]
        messages.append(
            {"role": "user", "text": _kept_prompt(agent, live_id, text), "timestamp": time.time()}
        )
        turn = sum(1 for m in messages if m["role"] == "user")
        agent.save(sessions)
        started = [_result(rid, {"status": "submitted"}), _event("message.start", {}, live_id)]
        if text.strip().startswith(APPROVE_TRIGGER):
            # Asked as a gateway that asks: its own request, answered by id.
            request_id = f"srq-{secrets.token_hex(6)}"
            agent.asked[request_id] = (live_id, stored_id)
            ask = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "approval",
                "params": {
                    "allow_permanent": True,
                    "allow_session": True,
                    "choices": ["once", "session", "always", "deny"],
                    "command": PROBE_COMMAND,
                    "description": "delete in root path",
                    "pattern_key": "delete in root path",
                    "pattern_keys": ["delete in root path"],
                    "request_id": secrets.token_hex(16),
                    "session_id": live_id,
                },
            }
            return [
                *started,
                *_streamed("I need to delete something first.", live_id),
                json.dumps(ask),
            ]
        if text.strip().startswith(SHARE_TRIGGER):
            approve = text.strip().removeprefix(SHARE_TRIGGER).strip() == "approve"
            return [*started, lambda: _share(agent, stored_id, live_id, approve=approve)]
        if text.strip().startswith(WORK_TRIGGER):
            seconds = _work_seconds(text)
            return [
                *started,
                *_streamed("Let me look at the project first.", live_id),
                *_step(live_id, "read_file", "src/contract.py", seconds * 0.1),
                *_step(live_id, "patch", "src/contract.py", seconds * 0.1),
                *_step(live_id, "terminal", "npm test", seconds * 0.8),
                lambda: _finish(agent, stored_id, live_id, "Done: the change is in and tested."),
            ]
        if text.strip().startswith(FAIL_TRIGGER):
            return [
                *started,
                *_streamed("Let me start on that.", live_id),
                *_step(live_id, "patch", "src/contract.py", 2.0),
                lambda: _fail(agent, stored_id, live_id),
            ]
        if text.strip().startswith(TOOL_TRIGGER):
            return [
                *started,
                *_streamed("Let me look.", live_id),
                *_tool(live_id, "ls /workspace"),
                *_finish(agent, stored_id, live_id, "The workspace is empty."),
            ]
        return [
            *started,
            *_finish(
                agent,
                stored_id,
                live_id,
                reply_to(
                    text,
                    name=agent.name,
                    turn=turn,
                    soul=sessions[stored_id].get("soul"),
                    # None on record: Hermes's resume restores nothing, and the
                    # session runs what the config says.
                    model=sessions[stored_id].get("model") or agent.model,
                ),
            ),
        ]

    if method == "file.attach":
        name = str(params.get("name") or "attachment")
        path = _keep_upload(agent, name, str(params.get("data_url") or ""))
        return [
            _result(
                rid,
                {
                    "attached": True,
                    "name": path.name,
                    "path": str(path),
                    "ref_path": str(path),
                    "ref_text": f'@file:"{path}"' if " " in str(path) else f"@file:{path}",
                    "uploaded": True,
                },
            )
        ]

    if method == "image.attach_bytes":
        name = str(params.get("filename") or "image.png")
        path = _keep_upload(agent, name, str(params.get("content_base64") or ""))
        queued = agent.images.setdefault(str(params.get("session_id") or ""), [])
        queued.append(str(path))
        return [
            _result(
                rid,
                {
                    "attached": True,
                    "path": str(path),
                    "count": len(queued),
                    "text": f"[User attached image: {path.name}]",
                },
            )
        ]

    if method == "image.detach":
        queued = agent.images.get(str(params.get("session_id") or ""), [])
        kept = [path for path in queued if path != params.get("path")]
        detached = len(kept) != len(queued)
        agent.images[str(params.get("session_id") or "")] = kept
        return [_result(rid, {"detached": detached, "count": len(kept)})]

    if method == "session.active_list":
        # A turn ends in the frame that starts it here, unless it asked for an
        # approval or is taking its time.
        status = dict.fromkeys(agent.working, "working")
        status |= {live_id: "waiting" for live_id, _stored_id in agent.asked.values()}
        rows = [{"id": live_id, "status": status.get(live_id, "idle")} for live_id in agent.live]
        return [_result(rid, {"sessions": rows})]

    if rid is None:
        return []
    return [_error(rid, METHOD_NOT_FOUND, f"the local stand-in does not serve {method!r}")]


def build_app(
    *, name: str, home: Path, credentials: tuple[str, str] | None, model: str | None = None
) -> web.Application:
    app = web.Application()
    app[AGENT] = Agent(name=name, home=home, credentials=credentials, model=model)
    app.router.add_get("/", _ready)
    app.router.add_post(LOGIN_PATH, _login)
    app.router.add_post(TICKET_PATH, _ticket)
    app.router.add_get(SOCKET_PATH, _socket)
    app[SOCKETS] = weakref.WeakSet()
    app.on_shutdown.append(_hang_up)
    return app


async def _hang_up(app: web.Application) -> None:
    """Close every open socket, going away: the agent is stopping."""
    for ws in set(app[SOCKETS]):
        await ws.close(code=WSCloseCode.GOING_AWAY, message=b"the agent is going to sleep")


def credentials_from(env: dict[str, str]) -> tuple[str, str] | None:
    """The login this agent demands, or None for an open one, as on a box."""
    password = (env.get(PASSWORD_ENV) or "").strip()
    if not password:
        return None
    return (env.get(USERNAME_ENV) or "").strip(), password


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", required=True)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args(argv)
    seed_soul(args.home, dict(os.environ))
    app = build_app(
        name=args.name,
        home=args.home,
        credentials=credentials_from(dict(os.environ)),
        model=(os.environ.get(MODEL_ENV) or "").strip() or None,
    )
    web.run_app(app, host="127.0.0.1", port=args.port, print=None, handle_signals=True)


if __name__ == "__main__":
    main()
