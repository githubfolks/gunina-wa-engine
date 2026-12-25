"""S3-compatible media storage (AWS S3, R2, MinIO, GCS XML API): request signing, object
URLs, errors, settings and the preflight check."""

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.core.config import Settings, get_settings
from app.preflight import Status, check_media
from app.services.media_storage import (
    MediaStorageError,
    S3MediaStorage,
    get_media_storage,
    sigv4_headers,
)


def test_signature_matches_awss_documented_example() -> None:
    # "GET Object" example from the AWS Signature Version 4 documentation for S3.
    headers = sigv4_headers(
        method="GET", host="examplebucket.s3.amazonaws.com", path="/test.txt",
        region="us-east-1", access_key_id="AKIAIOSFODNN7EXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        payload_sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        extra_headers={"Range": "bytes=0-9"}, now=datetime(2013, 5, 24, tzinfo=UTC),
    )
    assert headers["authorization"].endswith(
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )
    assert "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date" in headers["authorization"]


class FakeBucket:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.requests: list[httpx.Request] = []
        self.status: int | None = None  # force a reply status

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if self.status:
            return httpx.Response(self.status)
        url = str(req.url)
        if req.method == "PUT":
            self.objects[url] = req.content
            return httpx.Response(200)
        if url in self.objects:
            return httpx.Response(200, content=self.objects[url])
        return httpx.Response(404)


def _client(bucket: FakeBucket) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(bucket.handler))


def _store(bucket: FakeBucket, endpoint: str, **kw: object) -> S3MediaStorage:
    return S3MediaStorage(
        bucket="gunina-media", access_key_id="AKID", secret_access_key="secret",
        region="auto", endpoint_url=endpoint, http_client=_client(bucket),
        **kw,  # type: ignore[arg-type]
    )


async def test_put_and_get_with_virtual_host_and_prefix() -> None:
    bucket = FakeBucket()
    store = _store(bucket, "https://acct.r2.cloudflarestorage.com", key_prefix="/prod/")
    key = await store.put_bytes("t1/invoices/S 1+2.pdf", b"%PDF-1", "application/pdf")
    assert key == "t1/invoices/S 1+2.pdf"
    assert await store.get_bytes(key) == b"%PDF-1"
    put = bucket.requests[0]
    assert str(put.url) == (
        "https://gunina-media.acct.r2.cloudflarestorage.com/prod/t1/invoices/S%201%2B2.pdf"
    )
    assert put.headers["content-type"] == "application/pdf"
    auth = put.headers["authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKID/") and "/auto/s3/aws4_request" in auth


async def test_path_style_for_minio_and_aws_default_endpoint() -> None:
    bucket = FakeBucket()
    minio = _store(bucket, "http://minio:9000", force_path_style=True)
    await minio.put_bytes("a/b.ogg", b"x", "audio/ogg")
    assert str(bucket.requests[-1].url) == "http://minio:9000/gunina-media/a/b.ogg"

    aws = S3MediaStorage(bucket="b", access_key_id="k", secret_access_key="s",
                         region="ap-south-1", http_client=_client(bucket))
    await aws.put_bytes("x.jpg", b"x", "image/jpeg")
    assert str(bucket.requests[-1].url) == "https://b.s3.ap-south-1.amazonaws.com/x.jpg"


async def test_missing_objects_errors_and_bad_keys() -> None:
    bucket = FakeBucket()
    store = _store(bucket, "https://storage.googleapis.com")
    with pytest.raises(FileNotFoundError):
        await store.get_bytes("nope.pdf")
    bucket.status = 403
    with pytest.raises(MediaStorageError, match="HTTP 403"):
        await store.put_bytes("a.pdf", b"x", "application/pdf")
    with pytest.raises(MediaStorageError, match="HTTP 403"):
        await store.get_bytes("a.pdf")
    for bad in ("", "/", "a/../b", "a//b", "./a"):
        with pytest.raises(ValueError):
            await store.get_bytes(bad)


def _settings(**kw: object) -> Settings:
    return get_settings().model_copy(update=kw)


async def test_settings_and_preflight(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    incomplete = _settings(media_storage_backend="s3", s3_bucket="b")
    fails = await check_media(incomplete)
    assert [c.status for c in fails] == [Status.FAIL, Status.FAIL]
    assert fails[0].message == "MEDIA_STORAGE_BACKEND is s3 but S3_ACCESS_KEY_ID is not set"
    monkeypatch.setattr("app.services.media_storage.get_settings", lambda: incomplete)
    with pytest.raises(ValueError, match="S3_SECRET_ACCESS_KEY is not set"):
        get_media_storage()

    complete = _settings(media_storage_backend="s3", s3_bucket="b", s3_access_key_id="k",
                         s3_secret_access_key="s")
    monkeypatch.setattr("app.services.media_storage.get_settings", lambda: complete)
    assert isinstance(get_media_storage(), S3MediaStorage)
    bucket = FakeBucket()
    [ok] = await check_media(complete, _store(bucket, "https://s3.test"))
    assert (ok.status, ok.message) == (Status.PASS, "stored on bucket b")
    bucket.status = 403
    [bad] = await check_media(complete, _store(bucket, "https://s3.test"))
    assert bad.status is Status.FAIL and "MediaStorageError" in bad.message
