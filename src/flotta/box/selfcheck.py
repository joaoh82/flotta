"""Is this agent whole on the image it just booted? Run on the box after an upgrade.

FLOTTA-319. The control plane re-images a sleeping agent, boots it, and runs
this on it before putting it back to sleep. Anything that fails here moves the
agent back to the image it ran before, so a client's agent is never left on an
image that cannot read what it already had.

It checks what a person would notice, in order:

1. **Hermes serves** on 9119, on either address family (Fly's private network
   is IPv6-only, so an IPv4-only probe calls a healthy box down).
2. **Its conversations load**: `state.db` opens, has the session tables, and
   the newest session and its messages read back.
3. **Its memory is there**: the memories folder lists.
4. **The gateway takes it back**: it signs in with the box's own credentials,
   opens the agent socket and resumes the newest conversation over JSON-RPC,
   which is what the door does for a person. This exercises the new Hermes
   against the agent's own data, which no fresh agent can.

**No model is called**, so nothing is billed and nothing appears in any
conversation. Shipped with the command, like `mcp_reload`, and stdlib only but
for step 4, which uses aiohttp from Hermes's own environment and says
"not checked" when that is missing.

Prints one JSON object and exits 0 when every check that ran passed.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path

HERMES_HOME = os.environ.get("HERMES_HOME", "/data/hermes")
PORT = 9119
#: Fly ends a command on a machine after about 30 seconds, so this whole check
#: fits inside that. The control plane has already waited for Hermes to listen
#: (`_wait_for_hermes_at`, in short asks) before it runs this.
LISTEN_WAIT_S = 8.0
RPC_TIMEOUT_S = 15.0
MARK = "flotta-selfcheck"


def _listening(port: int) -> str | None:
    """The address Hermes answers on, as a URL host, or None."""
    for family, host, url_host in (
        (socket.AF_INET6, "::1", "[::1]"),
        (socket.AF_INET, "127.0.0.1", "127.0.0.1"),
    ):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(1.0)
                if sock.connect_ex((host, port)) == 0:
                    return url_host
        except OSError:
            continue
    return None


def check_serves(wait_s: float = LISTEN_WAIT_S) -> dict:
    deadline = time.monotonic() + wait_s
    while True:
        host = _listening(PORT)
        if host:
            return {"name": "serves", "ok": True, "detail": f"listening on {PORT}", "host": host}
        if time.monotonic() >= deadline:
            return {"name": "serves", "ok": False, "detail": f"nothing listening on {PORT}"}
        time.sleep(1.0)


def check_conversations(home: Path) -> tuple[dict, str | None]:
    """`(the check, the newest session's id or None)`."""
    db = home / "state.db"
    if not db.is_file():
        return {"name": "conversations", "ok": True, "detail": "no conversations yet"}, None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            names = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            if "sessions" not in names or "messages" not in names:
                return {
                    "name": "conversations",
                    "ok": False,
                    "detail": f"state.db has no session tables ({len(names)} tables)",
                }, None
            sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            newest = conn.execute("SELECT id FROM sessions ORDER BY rowid DESC LIMIT 1").fetchone()
            if newest is None:
                return {"name": "conversations", "ok": True, "detail": "no conversations yet"}, None
            messages = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE session_id = ?", (newest[0],)
            ).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"name": "conversations", "ok": False, "detail": f"state.db: {exc}"}, None
    return {
        "name": "conversations",
        "ok": True,
        "detail": f"{sessions} conversations; the newest has {messages} messages",
    }, str(newest[0])


def check_memory(home: Path) -> dict:
    folder = home / "memories"
    if not folder.exists():
        return {"name": "memory", "ok": True, "detail": "no memories yet"}
    try:
        count = sum(1 for _ in folder.iterdir())
    except OSError as exc:
        return {"name": "memory", "ok": False, "detail": f"memories: {exc}"}
    return {"name": "memory", "ok": True, "detail": f"{count} entries"}


async def _resume(session_id: str | None, host: str) -> dict:
    try:
        import aiohttp  # type: ignore[import-not-found]
    except ImportError:
        return {"name": "gateway", "ok": True, "detail": "not checked: no aiohttp here"}
    username = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_USERNAME", "")
    password = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", "")
    if not password:
        return {"name": "gateway", "ok": True, "detail": "not checked: no credentials here"}
    # The address the port answered on: a box binds `::`, and whether that also
    # takes IPv4 is the kernel's to say, not this check's to guess.
    base = f"http://{host}:{PORT}"
    timeout = aiohttp.ClientTimeout(total=RPC_TIMEOUT_S)
    jar = aiohttp.CookieJar(unsafe=True)
    async with aiohttp.ClientSession(timeout=timeout, cookie_jar=jar) as http:
        login = await http.post(
            f"{base}/auth/password-login",
            json={"provider": "basic", "username": username, "password": password, "next": ""},
        )
        if login.status != 200:
            return {"name": "gateway", "ok": False, "detail": f"sign-in answered {login.status}"}
        ticket_reply = await http.post(f"{base}/api/auth/ws-ticket")
        if ticket_reply.status != 200:
            return {
                "name": "gateway",
                "ok": False,
                "detail": f"ws-ticket answered {ticket_reply.status}",
            }
        ticket = (await ticket_reply.json()).get("ticket")
        async with http.ws_connect(f"{base}/api/ws?ticket={ticket}") as ws:
            ready = False
            deadline = time.monotonic() + RPC_TIMEOUT_S
            if session_id is not None:
                await ws.send_str(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "session.resume",
                            "params": {"session_id": session_id, "inline_images": False},
                        }
                    )
                )
            while time.monotonic() < deadline:
                message = await ws.receive(timeout=max(0.1, deadline - time.monotonic()))
                if message.type != aiohttp.WSMsgType.TEXT:
                    break
                frame = json.loads(message.data)
                if frame.get("method") == "event":
                    if (frame.get("params") or {}).get("type") == "gateway.ready":
                        ready = True
                        if session_id is None:
                            return {"name": "gateway", "ok": True, "detail": "the gateway is ready"}
                    continue
                if frame.get("id") == 1:
                    if frame.get("error"):
                        return {
                            "name": "gateway",
                            "ok": False,
                            "detail": f"session.resume failed: {frame['error']}"[:400],
                        }
                    return {
                        "name": "gateway",
                        "ok": True,
                        "detail": "resumed the newest conversation",
                    }
            what = "session.resume" if session_id is not None else "gateway.ready"
            return {
                "name": "gateway",
                "ok": ready and session_id is None,
                "detail": f"no answer to {what} within {RPC_TIMEOUT_S:.0f}s",
            }


def check_gateway(session_id: str | None, host: str = "127.0.0.1") -> dict:
    try:
        return asyncio.run(_resume(session_id, host))
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        return {"name": "gateway", "ok": False, "detail": f"{type(exc).__name__}: {exc}"[:400]}


def run(home: str = HERMES_HOME, *, wait_s: float = LISTEN_WAIT_S) -> dict:
    root = Path(home)
    checks = [check_serves(wait_s)]
    conversations, newest = check_conversations(root)
    checks.append(conversations)
    checks.append(check_memory(root))
    if checks[0]["ok"]:
        checks.append(check_gateway(newest, checks[0].pop("host")))
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def main(argv: list[str] | None = None) -> int:
    report = run()
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
