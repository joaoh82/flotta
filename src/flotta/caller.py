"""Where a request came from, seen past the proxies a deployment trusts.

Shared by the control plane and the embed service (FLOTTA-288), which both sit
behind a proxy and both rate-limit by caller, and which must agree on which
`X-Forwarded-For` entry is believable. Here rather than in `flotta.control`
so the embed service never imports the control plane.
"""

from __future__ import annotations

import os

#: How many proxies in front of the control plane append to `X-Forwarded-For`.
#: Unset is none, and the caller is whoever connected: on Render, that is
#: Render's proxy, for everybody.
TRUSTED_PROXY_HOPS_ENV = "FLOTTA_TRUSTED_PROXY_HOPS"


def resolve_trusted_proxy_hops(env: dict[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    raw = (env.get(TRUSTED_PROXY_HOPS_ENV) or "").strip()
    if not raw:
        return 0
    if not raw.isdigit():
        raise ValueError(f"${TRUSTED_PROXY_HOPS_ENV} is a count of proxies, not {raw!r}")
    return int(raw)


def caller_address(peer: str | None, forwarded_for: list[str], hops: int) -> str:
    """Where a request came from, seen past `hops` proxies that are trusted.

    Each proxy appends the address it was reached from, so the entry `hops`
    from the right is what the outermost trusted proxy saw. Everything left of
    it the caller wrote, and could have made up: reading the leftmost entry
    would hand every request a fresh bucket for the price of a header. Fewer
    entries than hops means the request did not come through those proxies,
    and the peer is all there is.
    """
    entries = [e.strip() for line in forwarded_for for e in line.split(",") if e.strip()]
    if hops == 0 or len(entries) < hops:
        return peer or "unknown"
    return entries[-hops]
