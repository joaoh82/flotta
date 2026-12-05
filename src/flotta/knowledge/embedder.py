"""Embeddings: the provider call, paid by the fleet within an allowance (FLOTTA-290).

The control plane embeds passages and questions with the fleet's model key
(`$FLOTTA_ARCHITECT_API_KEY`, at `$FLOTTA_MODEL_BASE_URL`), as the Architect
and "What people ask" call models. Each call is written to `architect_usage`
under the purpose `knowledge`, and each org may use
`FLOTTA_KNOWLEDGE_MONTHLY_EUR` of it a calendar month. It is on no agency's
usage, budget or invoice.

`admit` is the rule every call passes first, the Architect's: no call goes out
that could not be counted. Refused, a call is a word (`capped`, `no_key`, ...)
and nothing else: ingest waits and tries later, search uses words alone.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, Protocol

from flotta.budgets import period_start
from flotta.knowledge.chunk import estimate_tokens
from flotta.knowledge.vectors import DIMENSIONS, BadVector, normalised

_log = logging.getLogger(__name__)

#: What a row in `architect_usage` is for, when it is one of these calls.
PURPOSE = "knowledge"
MODEL_ENV = "FLOTTA_KNOWLEDGE_MODEL"
DEFAULT_MODEL = "openai/text-embedding-3-small"
#: Passages a call carries, and how long one may take.
BATCH = 64
TIMEOUT_S = 30.0

#: Why an embedding was not made, in a word.
REFUSALS = (
    "no_key",
    "no_rate",
    "no_price",
    "unpriced",
    "capped",
    "refused",
    "unreachable",
    "unreadable",
)


class Embedder(Protocol):
    """Embeds texts for an org, or says in a word why not."""

    async def embed(self, org: str, texts: Sequence[str]) -> list[list[float]] | str: ...


@dataclass(frozen=True, slots=True)
class Admitted:
    model: str
    eur_per_usd: Any


def model_for(store: Any, env: Mapping[str, str] | None = None) -> str:
    from flotta.settings import layered

    return (layered(store, env).get(MODEL_ENV) or "").strip() or DEFAULT_MODEL


def admit(
    store: Any,
    org_id: str,
    *,
    now: datetime,
    cost_is_reported: bool,
    env: Mapping[str, str] | None = None,
) -> Admitted | str:
    """Whether `org_id` may have texts embedded now, and with which model: or
    why not, in a word. `architect.admit`'s rules on this purpose's allowance."""
    from flotta.pricing import rate_in_force
    from flotta.settings import knowledge_monthly_eur_nano, layered

    model = model_for(store, env)
    rate = rate_in_force(store, layered(store, env))
    if rate is None:
        return "no_rate"
    if not cost_is_reported and store.price_of(model, at=now) is None:
        return "no_price"
    spent = store.architect_spend(org_id, since=period_start("month", now), purpose=PURPOSE)
    if spent.unpriced:
        return "unpriced"
    if spent.eur_nano >= knowledge_monthly_eur_nano(store, env):
        return "capped"
    return Admitted(model=model, eur_per_usd=rate)


def vectors_in(body: Any, count: int) -> list[list[float]] | None:
    """The embeddings in a provider's answer, in the order asked, normalised;
    or None for an answer that is not `count` of them."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or len(data) != count:
        return None
    ordered: list[Any] = [None] * count
    for item in data:
        if not isinstance(item, dict):
            return None
        index = item.get("index")
        if not isinstance(index, int) or not 0 <= index < count or ordered[index] is not None:
            return None
        ordered[index] = item.get("embedding")
    if not all(isinstance(v, list) for v in ordered):
        return None
    try:
        return [normalised(v) for v in ordered]
    except (BadVector, TypeError, ValueError):
        return None


Post = Callable[[str, bytes, dict[str, str]], Awaitable[tuple[int, bytes]]]


class ProviderEmbedder:
    """Embeds through an OpenAI-compatible `/embeddings` endpoint, each call
    admitted first and written to `architect_usage` after."""

    def __init__(
        self,
        store_factory: Callable[[], Any],
        *,
        base_url: str,
        api_key: str,
        transport: Any = None,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        from flotta.inference import is_openrouter

        self.store_factory = store_factory
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.transport = transport
        self.env = env
        self.clock = clock or (lambda: datetime.now(UTC))
        self.reported = is_openrouter(self.base_url)
        self._client: Any = None

    def _in_store(self, work: Callable[[Any], Any]) -> Any:
        store = self.store_factory()
        try:
            return work(store)
        finally:
            store.close()

    def _admit(self, org: str, moment: datetime, store: Any) -> Admitted | str:
        return admit(store, org, now=moment, cost_is_reported=self.reported, env=self.env)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def embed(self, org: str, texts: Sequence[str]) -> list[list[float]] | str:
        import asyncio

        if not texts:
            return []
        if not self.api_key or not self.base_url:
            return "no_key"
        out: list[list[float]] = []
        for start in range(0, len(texts), BATCH):
            batch = list(texts[start : start + BATCH])
            moment = self.clock()
            verdict = await asyncio.to_thread(self._in_store, partial(self._admit, org, moment))
            if isinstance(verdict, str):
                return verdict
            got = await self._call(org, batch, verdict)
            if isinstance(got, str):
                return got
            out.extend(got)
        return out

    async def _call(
        self, org: str, batch: list[str], admitted: Admitted
    ) -> list[list[float]] | str:
        import asyncio

        import httpx

        from flotta.gateway import app as gateway

        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self.transport, timeout=TIMEOUT_S, trust_env=False
            )
        payload = {"model": admitted.model, "input": batch, "dimensions": DIMENSIONS}
        raw = json.dumps(payload).encode()
        try:
            response = await self._client.post(
                f"{self.base_url}/embeddings",
                content=raw,
                headers={
                    "authorization": f"Bearer {self.api_key}",
                    "content-type": "application/json",
                    "accept-encoding": "identity",
                },
            )
        except httpx.HTTPError as exc:
            _log.warning("knowledge embeddings for %s: %s", org, type(exc).__name__)
            return "unreachable"
        try:
            body = response.json()
        except ValueError:
            body = None
        answered = response.status_code == 200
        usage = body.get("usage") if isinstance(body, dict) else None
        counted = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        if isinstance(counted, int) and not isinstance(counted, bool) and counted >= 0:
            tokens, estimated = counted, False
        elif answered:
            # An answer with no count is priced from what was sent: never free.
            tokens, estimated = sum(estimate_tokens(t) for t in batch), True
        else:
            tokens, estimated = 0, False

        def write(store: Any) -> None:
            store.record_architect_usage(
                org=org,
                user_id="",
                model=admitted.model,
                upstream="openrouter" if self.reported else "custom",
                tokens_in=tokens,
                tokens_out=0,
                idempotency_key=uuid.uuid4().hex,
                eur_per_usd=admitted.eur_per_usd,
                status=response.status_code,
                estimated=estimated,
                reported_cost_nano=gateway._reported_cost(usage) if self.reported else None,
                now=self.clock(),
                purpose=PURPOSE,
            )

        await asyncio.to_thread(self._in_store, write)
        if not answered:
            _log.warning("knowledge embeddings for %s: answered %s", org, response.status_code)
            return "refused"
        vectors = vectors_in(body, len(batch))
        if vectors is None:
            return "unreadable"
        return vectors
