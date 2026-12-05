"""Embeddings as bytes, and their comparison (FLOTTA-290).

Every vector is kept at `DIMENSIONS` numbers and of length 1, so cosine
similarity is a dot product. A provider that answers with more numbers (one
that ignored `dimensions`) is cut to the first `DIMENSIONS` and scaled back to
length 1: OpenAI's text-embedding-3 models are trained so that is the same as
asking for fewer, which is what their `dimensions` parameter does.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Sequence

DIMENSIONS = 512
_PACK = struct.Struct(f"<{DIMENSIONS}f")


class BadVector(ValueError):
    """Not an embedding Flotta can keep."""


def normalised(values: Sequence[float]) -> list[float]:
    """`values` cut to `DIMENSIONS` and scaled to length 1, or `BadVector`."""
    if len(values) < DIMENSIONS:
        raise BadVector(f"an embedding of {len(values)} numbers; {DIMENSIONS} are needed")
    head = [float(v) for v in values[:DIMENSIONS]]
    if not all(math.isfinite(v) for v in head):
        raise BadVector("an embedding with a number that is not finite")
    length = math.sqrt(math.fsum(v * v for v in head))
    if length == 0:
        raise BadVector("an embedding of zeros")
    return [v / length for v in head]


def pack(vector: Sequence[float]) -> bytes:
    return _PACK.pack(*vector)


def unpack(raw: bytes) -> tuple[float, ...]:
    return _PACK.unpack(bytes(raw))


def dot(a: Sequence[float], b: Sequence[float]) -> float:
    return math.fsum(x * y for x, y in zip(a, b, strict=True))


def as_pgvector(vector: Sequence[float]) -> str:
    """The text form pgvector reads, `[0.1,0.2,...]`."""
    return "[" + ",".join(repr(float(v)) for v in vector) + "]"
