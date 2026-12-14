"""Where an artifact's bytes are kept (FLOTTA-316): one interface, two places.

`ArtifactStorage` is four calls on one file of one artifact. `resolve` picks
the place from the environment:

- **The fleet's own database**, the default. Nothing to set up, so `just local`
  and a small self-hosted fleet work as they are. The bytes are in
  `artifact_blobs`, in every backup and every connection's memory, which is why
  a fleet with clients wants the other one.
- **An S3-compatible bucket**, when `$FLOTTA_ARTIFACTS_S3_*` is set: AWS S3,
  Cloudflare R2, MinIO. Private: the control plane holds the only credential,
  and what a browser opens is served by `flotta.preview`, never by the bucket.

**Why not a client library.** Three verbs on one object each, so it is a signed
`httpx` request (AWS Signature Version 4) rather than boto3, which would be the
control plane's largest dependency.

Each file's row says which place holds it (`artifact_files.storage`), so a
fleet that moves to a bucket still opens, and still deletes, what it kept in
its database before. An object is named by the artifact and a hash of the
file's path, so nothing an agent names becomes part of a key.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

S3_ENDPOINT_ENV = "FLOTTA_ARTIFACTS_S3_ENDPOINT"
S3_BUCKET_ENV = "FLOTTA_ARTIFACTS_S3_BUCKET"
S3_REGION_ENV = "FLOTTA_ARTIFACTS_S3_REGION"
S3_KEY_ID_ENV = "FLOTTA_ARTIFACTS_S3_ACCESS_KEY_ID"
S3_SECRET_ENV = "FLOTTA_ARTIFACTS_S3_SECRET_ACCESS_KEY"

#: Long enough for 25 MB on a slow link, short of a request's own patience.
TIMEOUT_S = 60.0


class StorageError(Exception):
    """The bytes could not be kept, read or deleted. Never carries a credential."""


class ArtifactStorage(Protocol):
    #: What a file's row says holds it.
    name: str

    def put(self, store: Any, artifact: Any, path: str, data: bytes) -> None: ...

    def get(self, store: Any, artifact: Any, path: str) -> bytes: ...

    def delete(self, store: Any, artifact: Any, paths: list[str]) -> None: ...


class DatabaseStorage:
    """The bytes beside the rows, in the fleet's own database."""

    name = "db"

    def put(self, store: Any, artifact: Any, path: str, data: bytes) -> None:
        store.put_artifact_blob(artifact.id, artifact.org, path, data)

    def get(self, store: Any, artifact: Any, path: str) -> bytes:
        data = store.get_artifact_blob(artifact.id, path)
        if data is None:
            raise StorageError("these bytes are not in the database")
        return data

    def delete(self, store: Any, artifact: Any, paths: list[str]) -> None:
        store.delete_artifact_blobs(artifact.id)


@dataclass(frozen=True, slots=True)
class S3Config:
    endpoint: str
    bucket: str
    region: str
    key_id: str
    secret: str

    def __repr__(self) -> str:  # a credential never reaches a log through a dataclass
        return f"S3Config({self.endpoint!r}, {self.bucket!r})"


def object_key(artifact_id: str, path: str) -> str:
    return f"artifacts/{artifact_id}/{hashlib.sha256(path.encode()).hexdigest()}"


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def signed_headers(
    config: S3Config, method: str, url: str, payload: bytes, *, now: datetime | None = None
) -> dict[str, str]:
    """AWS Signature Version 4 for one request with no query string."""
    moment = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    day = moment[:8]
    parts = urlsplit(url)
    digest = hashlib.sha256(payload).hexdigest()
    headers = {"host": parts.netloc, "x-amz-content-sha256": digest, "x-amz-date": moment}
    names = ";".join(sorted(headers))
    canonical = "\n".join(
        [
            method,
            parts.path,
            "",
            *(f"{name}:{headers[name]}" for name in sorted(headers)),
            "",
            names,
            digest,
        ]
    )
    scope = f"{day}/{config.region}/s3/aws4_request"
    to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", moment, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    key = _hmac(f"AWS4{config.secret}".encode(), day)
    for part in (config.region, "s3", "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        **headers,
        "authorization": (
            f"AWS4-HMAC-SHA256 Credential={config.key_id}/{scope}, "
            f"SignedHeaders={names}, Signature={signature}"
        ),
    }


class S3Storage:
    """A private bucket behind any S3-compatible endpoint, addressed by path."""

    name = "s3"

    def __init__(self, config: S3Config, *, transport: Any = None) -> None:
        self._config = config
        self._transport = transport

    def _call(self, method: str, artifact_id: str, path: str, data: bytes = b"") -> Any:
        import httpx

        config = self._config
        url = (
            f"{config.endpoint}/{quote(config.bucket, safe='')}/"
            f"{quote(object_key(artifact_id, path), safe='/')}"
        )
        headers = signed_headers(config, method, url, data)
        try:
            with httpx.Client(transport=self._transport, timeout=TIMEOUT_S) as http:
                return http.request(method, url, headers=headers, content=data)
        except httpx.HTTPError as exc:
            raise StorageError(f"object storage: {type(exc).__name__}") from exc

    def put(self, store: Any, artifact: Any, path: str, data: bytes) -> None:
        answer = self._call("PUT", artifact.id, path, data)
        if answer.status_code not in (200, 201, 204):
            raise StorageError(f"object storage refused an upload ({answer.status_code})")

    def get(self, store: Any, artifact: Any, path: str) -> bytes:
        answer = self._call("GET", artifact.id, path)
        if answer.status_code != 200:
            raise StorageError(f"object storage refused a read ({answer.status_code})")
        return answer.content

    def delete(self, store: Any, artifact: Any, paths: list[str]) -> None:
        for path in paths:
            answer = self._call("DELETE", artifact.id, path)
            # Already gone is what was asked for.
            if answer.status_code not in (200, 202, 204, 404):
                raise StorageError(f"object storage refused a delete ({answer.status_code})")


def s3_config(env: Mapping[str, str] | None = None) -> S3Config | None:
    """The bucket `$FLOTTA_ARTIFACTS_S3_*` names, or None when none of it is set.

    Half of it set raises: a typo would otherwise send every client's files to
    the database, and nothing would say so.
    """
    env = os.environ if env is None else env
    needed = (S3_ENDPOINT_ENV, S3_BUCKET_ENV, S3_KEY_ID_ENV, S3_SECRET_ENV)
    values = {name: (env.get(name) or "").strip() for name in needed}
    if not any(values.values()):
        return None
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ValueError(f"artifacts' object storage is half set up: {', '.join(missing)} unset")
    endpoint = values[S3_ENDPOINT_ENV].rstrip("/")
    parts = urlsplit(endpoint)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.path or parts.query:
        raise ValueError(f"${S3_ENDPOINT_ENV} is an origin, such as https://s3.example.com")
    return S3Config(
        endpoint=endpoint,
        bucket=values[S3_BUCKET_ENV],
        region=(env.get(S3_REGION_ENV) or "").strip() or "auto",
        key_id=values[S3_KEY_ID_ENV],
        secret=values[S3_SECRET_ENV],
    )


def resolve(env: Mapping[str, str] | None = None) -> ArtifactStorage:
    """Where a new artifact's bytes go."""
    config = s3_config(env)
    return S3Storage(config) if config is not None else DatabaseStorage()


def holding(name: str, current: ArtifactStorage) -> ArtifactStorage:
    """The place a row says its bytes are, given the one new artifacts use."""
    if name == current.name:
        return current
    if name == DatabaseStorage.name:
        return DatabaseStorage()
    raise StorageError(f"these bytes are in {name!r} storage, which is not set up here")
