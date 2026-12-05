"""Many website visitors at once, for $0 (FLOTTA-289). Run by `just embed-load`.

A throwaway SQLite store, the real gateway with the stand-in upstream, and the
embed service, each served by uvicorn on a loopback port, so the visitors'
streams cross real sockets and time to first word is what a browser would see.
Every visitor opens a session on the same embed and sends one message at once.

It prints time to first word (p50, p95), the longest queue, and checks that no
turn was refused as busy, that every turn was recorded with both messages, and
that every model call is on its own turn and on no agent run. Exits 1 if any
check fails. Runs with no `FLOTTA_` settings of its own, so `.env` cannot point
it at a real database or provider.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from flotta.auth import SCOPE_EMBED_TICKET, mint
from flotta.embed.app import create_embed_app
from flotta.gateway.app import create_gateway
from flotta.gateway.fake import FAKE_MODEL, FAKE_PRICE, FAKE_UPSTREAM_URL, FakeUpstream
from flotta.store import FleetStore

KEY = "a-signing-key-for-this-load-test-only"
SITE = "https://shop.example"
GATEWAY_PORT = 8193
EMBED_PORT = 8194


def _percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(share * (len(ordered) - 1))))]


def _serve(app: Any, port: int) -> uvicorn.Server:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError(f"nothing listened on {port}")
        time.sleep(0.05)
    return server


def _fleet(db: str, concurrent: int) -> tuple[str, str]:
    with FleetStore(db) as store:
        store.create_org("agency-x", "Agency X")
        store.create_client("agency-x", "acme", "Acme")
        store.set_org_limits("agency-x", {"embeds": 1})
        store.set_org_embed_caps(
            "agency-x",
            {"concurrent_turns": concurrent, "visitor_turns_hour": 100, "daily_turns": 100_000},
        )
        store.refresh_prices([FAKE_PRICE])
        box = store.create_box("support", org="agency-x", client="acme")
        store.update_box_status(box.id, "running", endpoint="fly://flotta-support/m1")
        store.put_embed(box.id, {"enabled": True}, default_prompt="You help Acme's customers.")
        store.set_embed_origins(box.id, [SITE])
        return box.id, store.rotate_embed_key(box.id).public_key


async def _visitor(
    client: httpx.AsyncClient, host: dict[str, str], key: str, n: int
) -> dict[str, Any]:
    opened = await client.post(
        "/api/embed/session",
        json={"key": key, "origin": SITE, "visitor_id": f"load-visitor-{n:06d}"},
        # Each visitor from their own address, as the embed host forwards it.
        headers={**host, "X-Forwarded-For": f"10.0.{n // 250}.{n % 250 + 1}"},
    )
    opened.raise_for_status()
    session = opened.json()["session"]
    started = time.monotonic()
    first: float | None = None
    events: list[dict[str, Any]] = []
    async with client.stream(
        "POST",
        "/api/embed/turn",
        json={"message": f"Visitor {n}: when are you open?"},
        headers={**host, "X-Flotta-Embed-Session": session},
    ) as reply:
        if reply.status_code != 200:
            body = await reply.aread()
            return {"status": reply.status_code, "body": body.decode(), "events": []}
        name = None
        async for line in reply.aiter_lines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: ") and name:
                event = {"event": name, **json.loads(line[6:])}
                events.append(event)
                if name == "delta" and first is None:
                    first = time.monotonic() - started
        turn = reply.headers.get("x-flotta-embed-turn")
    return {"status": 200, "turn": turn, "first": first, "events": events}


async def _watch_queue(db: str, stop: asyncio.Event) -> int:
    peak = 0

    def count() -> int:
        with FleetStore(db) as store:
            row = store._conn.execute(
                "SELECT COUNT(*) AS n FROM embed_turns WHERE status = 'queued'"
            ).fetchone()
            return int(row["n"]) if row is not None else 0

    while not stop.is_set():
        peak = max(peak, await asyncio.to_thread(count))
        await asyncio.sleep(0.05)
    return peak


async def _run(args: argparse.Namespace, db: str, key: str) -> list[dict[str, Any]]:
    host = {
        "Authorization": "Bearer "
        + mint(subject="embed-host", scopes={SCOPE_EMBED_TICKET}, key=KEY)
    }
    limits = httpx.Limits(max_connections=args.visitors + 10)
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{EMBED_PORT}", timeout=120, limits=limits, trust_env=False
    ) as client:
        stop = asyncio.Event()
        watcher = asyncio.create_task(_watch_queue(db, stop))
        results = await asyncio.gather(
            *(_visitor(client, host, key, n) for n in range(args.visitors))
        )
        stop.set()
        peak = await watcher
    results.append({"peak_queue": peak})
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--visitors", type=int, default=50)
    parser.add_argument(
        "--concurrent",
        type=int,
        default=40,
        help="the embed's concurrent_turns cap (the service's own cap is 40)",
    )
    parser.add_argument(
        "--chunk-delay",
        type=float,
        default=0.1,
        help="seconds between the stand-in model's words, for a model's pace",
    )
    args = parser.parse_args()

    for name in [k for k in os.environ if k.startswith("FLOTTA_")]:
        del os.environ[name]
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "fleet.db")
        box_id, key = _fleet(db, args.concurrent)
        env = {
            "FLOTTA_SIGNING_KEY": KEY,
            "FLOTTA_API_KEY": "load-test-provider-key",
            "FLOTTA_MODEL_BASE_URL": FAKE_UPSTREAM_URL,
            "FLOTTA_EUR_PER_USD": "1",
            "FLOTTA_MODELS": FAKE_MODEL,
            "FLOTTA_MODEL": FAKE_MODEL,
            "FLOTTA_GATEWAY_URL": f"http://127.0.0.1:{GATEWAY_PORT}",
        }
        gateway = create_gateway(
            store_factory=lambda: FleetStore(db),
            transport=FakeUpstream(chunk_delay_s=args.chunk_delay),
            env=env,
        )
        embed = create_embed_app(
            store_factory=lambda: FleetStore(db),
            signing_key=KEY,
            env=env,
            trusted_proxy_hops=1,
            reap_every_s=None,
        )
        servers = [_serve(gateway, GATEWAY_PORT), _serve(embed, EMBED_PORT)]
        began = time.monotonic()
        try:
            results = asyncio.run(_run(args, db, key))
        finally:
            for server in servers:
                server.should_exit = True
            time.sleep(1.0)
        took = time.monotonic() - began
        peak_queue = results.pop()["peak_queue"]

        with FleetStore(db) as store:
            turns = store._conn.execute("SELECT * FROM embed_turns").fetchall()
            usage = store._conn.execute("SELECT * FROM usage").fetchall()
            messages = store._conn.execute("SELECT turn_id, role FROM embed_messages").fetchall()
            counted = store._conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()
            tasks = int(counted["n"]) if counted is not None else 0

    firsts = [r["first"] for r in results if r.get("first") is not None]
    refused = [r for r in results if r["status"] != 200]
    errors = [e for r in results for e in r["events"] if e["event"] == "error"]
    busy = [e for e in errors if e.get("code") == "busy"]
    turn_ids = {t["id"] for t in turns}
    by_turn: dict[str, set[str]] = {}
    for m in messages:
        by_turn.setdefault(m["turn_id"], set()).add(m["role"])
    checks = {
        "every visitor got a stream": not refused,
        "no turn was refused as busy (BoxBusyError: 0)": not busy and tasks == 0,
        "no turn ended in an error": not errors,
        "every turn recorded, done": len(turns) == args.visitors
        and all(t["status"] == "done" for t in turns),
        "every turn has both messages": all(
            by_turn.get(t) == {"visitor", "assistant"} for t in turn_ids
        ),
        "every model call on its own turn, none on a run": len(usage) >= args.visitors
        and all(u["embed_turn_id"] in turn_ids and u["run_id"] is None for u in usage),
        "every turn has its calls": {u["embed_turn_id"] for u in usage} == turn_ids,
    }

    print(f"visitors            {args.visitors} on one embed (concurrent_turns {args.concurrent})")
    print(f"stand-in model      {args.chunk_delay:.2f}s between words, 5 words")
    if firsts:
        print(f"first word p50      {_percentile(firsts, 0.5) * 1000:.0f} ms")
        print(f"first word p95      {_percentile(firsts, 0.95) * 1000:.0f} ms")
        print(f"first word max      {max(firsts) * 1000:.0f} ms")
        print(f"first word mean     {statistics.mean(firsts) * 1000:.0f} ms")
    print(f"peak queue          {peak_queue}")
    print(f"BoxBusyError        {len(busy)}")
    print(f"turns recorded      {len(turns)}")
    print(
        f"model calls         {len(usage)}, "
        f"attributed {sum(1 for u in usage if u['embed_turn_id'])}"
    )
    print(f"wall time           {took:.1f} s")
    for name, ok in checks.items():
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
    if refused:
        print(f"first refusal: {refused[0]}", file=sys.stderr)
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
