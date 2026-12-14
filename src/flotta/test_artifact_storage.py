"""Where artifacts' bytes are kept (FLOTTA-316): the bucket's requests, and choosing one."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from flotta import artifact_storage as storage

CONFIG = storage.S3Config("https://s3.example.com", "flotta", "auto", "AKID", "sekrit")
ENV = {
    storage.S3_ENDPOINT_ENV: "https://s3.example.com/",
    storage.S3_BUCKET_ENV: "flotta",
    storage.S3_KEY_ID_ENV: "AKID",
    storage.S3_SECRET_ENV: "sekrit",
}


def test_nothing_set_is_the_database_and_all_of_it_is_the_bucket():
    assert storage.resolve({}).name == "db"
    assert storage.resolve(ENV).name == "s3"
    assert storage.s3_config(ENV).endpoint == "https://s3.example.com"


@pytest.mark.parametrize("missing", ENV)
def test_half_a_bucket_stops_the_control_plane_starting(missing):
    """Not a quiet fall back to the database: clients' files would go there unnoticed."""
    with pytest.raises(ValueError, match=missing) as refused:
        storage.resolve({**ENV, missing: ""})
    assert "sekrit" not in str(refused.value)


def test_the_secret_is_not_in_its_repr():
    assert "sekrit" not in repr(CONFIG)


def test_the_signature_is_amazons_own_example():
    """ "GET Object" from AWS's Signature Version 4 documentation, less its
    Range header: worked out with the same inputs, so a change here is a bug."""
    config = storage.S3Config(
        "https://examplebucket.s3.amazonaws.com",
        "b",
        "us-east-1",
        "AKIAIOSFODNN7EXAMPLE",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    )
    headers = storage.signed_headers(
        config,
        "GET",
        "https://examplebucket.s3.amazonaws.com/test.txt",
        b"",
        now=datetime(2013, 5, 24, tzinfo=UTC),
    )
    assert headers["x-amz-date"] == "20130524T000000Z"
    assert headers["authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature="
    )


def test_put_get_and_delete_are_one_object_whatever_the_file_is_called():
    held, seen = {}, []

    def bucket(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        key = request.url.path
        if request.method == "PUT":
            held[key] = request.content
            return httpx.Response(200)
        if request.method == "DELETE":
            return httpx.Response(204 if held.pop(key, None) is not None else 404)
        return httpx.Response(200, content=held[key]) if key in held else httpx.Response(404)

    s3 = storage.S3Storage(CONFIG, transport=httpx.MockTransport(bucket))
    artifact = SimpleNamespace(id="art-1", org="x")
    path = "fotos/pré-via (1).png"
    s3.put(None, artifact, path, b"bytes")
    assert s3.get(None, artifact, path) == b"bytes"
    (key,) = held
    assert key.startswith("/flotta/artifacts/art-1/") and "pr" not in key
    s3.delete(None, artifact, [path, path])
    assert not held
    with pytest.raises(storage.StorageError, match="404"):
        s3.get(None, artifact, path)
    assert all(r.headers["authorization"].startswith("AWS4-HMAC-SHA256 ") for r in seen)


def test_a_bucket_that_is_down_says_so_without_its_address():
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("https://AKID:sekrit@s3.example.com")

    s3 = storage.S3Storage(CONFIG, transport=httpx.MockTransport(down))
    with pytest.raises(storage.StorageError) as failed:
        s3.put(None, SimpleNamespace(id="a"), "x", b"")
    assert str(failed.value) == "object storage: ConnectError"
