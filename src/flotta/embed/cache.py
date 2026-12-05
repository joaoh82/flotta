"""What a visitor's turn needs to know about its embed, kept for seconds (FLOTTA-289).

Every turn reads its embed's settings, sites, key, skills, the agent's model
and whether it may serve at all. Read from the store for every turn, that is
several queries per message for numbers that change a few times a month. So
the embed service keeps them per agent for `ttl_s` (30 seconds by default),
and no longer: turning an embed off, rotating its key, removing a site, a
suspended org or a budget that stops the agent all reach visitors' turns
within that time. What a visitor said is never cached; the conversation is
read for every turn.

Read off the event loop (`asyncio.to_thread`), one load per agent at a time.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from flotta.embed.admission import Refusal, gate
from flotta.embed.config import effective_caps

TTL_ENV = "FLOTTA_EMBED_CONFIG_TTL_S"
DEFAULT_TTL_S = 30.0
#: Never longer than this, whatever is set: the ticket's bound on how long a
#: disable or a revoked key may go unseen.
MAX_TTL_S = 60.0


def resolve_ttl_s(env: Mapping[str, str] | None = None) -> float:
    source = os.environ if env is None else env
    try:
        value = float((source.get(TTL_ENV) or "").strip() or DEFAULT_TTL_S)
    except ValueError:
        return DEFAULT_TTL_S
    return min(max(value, 0.0), MAX_TTL_S)


@dataclass(frozen=True, slots=True)
class EmbedConfig:
    """One agent's embed as a turn sees it."""

    box: Any
    embed: Any
    origins: frozenset[str]
    #: The active key's id, `None` when there is none.
    key_id: str | None
    skills: tuple[Any, ...]
    model: str | None
    caps: dict[str, Any]
    #: Why it may serve nobody now (`admission.gate`), or `None`.
    refusal: Refusal | None
    #: Its enabled actions (FLOTTA-296), offered to the model as tools. Each
    #: is read again from the store before it runs, so a disable holds at once.
    actions: tuple[Any, ...] = ()
    loaded_at: float = field(default=0.0, compare=False)


def embed_model(store: Any, box_id: str, env: Mapping[str, str] | None = None) -> str | None:
    """The model a visitor's turn calls: the agent's own, as the gateway
    allows it (`provision.models_for_box`) and the control plane names it."""
    from flotta.provision import fleet_model, model_given_by_default

    return (
        store.model_for_box(box_id)
        or store.models_given([box_id]).get(box_id)
        or model_given_by_default(env)
        or fleet_model(store, env)
    )


def load(
    store: Any, box_id: str, *, now: datetime, env: Mapping[str, str] | None
) -> EmbedConfig | None:
    """Read one agent's embed from the store, or `None` when it has none."""
    box = store.get_box(box_id)
    embed = store.embed_for_box(box_id) if box is not None else None
    if box is None or embed is None:
        return None
    org = store.get_org(box.org)
    key = store.embed_key(box.id)
    return EmbedConfig(
        box=box,
        embed=embed,
        origins=frozenset(store.embed_origins(box.id)),
        key_id=key.id if key is not None and key.revoked_at is None else None,
        skills=tuple(store.embed_skills(box.id)),
        model=embed_model(store, box.id, env),
        caps=effective_caps(org.embed_caps if org is not None else None, env),
        refusal=gate(store, box, embed, now=now),
        actions=tuple(store.embed_actions(box.id, enabled_only=True)),
        loaded_at=time.monotonic(),
    )


class ConfigCache:
    """Per agent, for `ttl_s`. `get` answers `None` for an agent with no embed."""

    def __init__(
        self,
        store_factory: Callable[[], Any],
        *,
        ttl_s: float | None = None,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store_factory = store_factory
        self.ttl_s = resolve_ttl_s(env) if ttl_s is None else ttl_s
        self.env = env
        self.clock = clock or (lambda: datetime.now(UTC))
        self._held: dict[str, EmbedConfig | None] = {}
        self._at: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _read(self, box_id: str) -> EmbedConfig | None:
        store = self.store_factory()
        try:
            return load(store, box_id, now=self.clock(), env=self.env)
        finally:
            store.close()

    def forget(self, box_id: str | None = None) -> None:
        if box_id is None:
            self._held.clear()
            self._at.clear()
        else:
            self._held.pop(box_id, None)
            self._at.pop(box_id, None)

    async def get(self, box_id: str) -> EmbedConfig | None:
        fresh = self._at.get(box_id)
        if fresh is not None and time.monotonic() - fresh < self.ttl_s:
            return self._held.get(box_id)
        lock = self._locks.setdefault(box_id, asyncio.Lock())
        async with lock:
            fresh = self._at.get(box_id)
            if fresh is not None and time.monotonic() - fresh < self.ttl_s:
                return self._held.get(box_id)
            found = await asyncio.to_thread(self._read, box_id)
            if len(self._held) > 10_000:
                self.forget()
            self._held[box_id] = found
            self._at[box_id] = time.monotonic()
            return found
