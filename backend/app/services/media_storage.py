"""Where media (voice notes, images, bill PDFs) are kept: on local disk for one server, or in
an S3-compatible bucket when there is more than one API or worker server."""

import hashlib
import hmac
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlsplit

import httpx

from app.core.config import Settings, get_settings


class MediaStorage(Protocol):
    async def put_bytes(self, key: str, data: bytes, content_type: str) -> str: ...
    async def get_bytes(self, key: str) -> bytes: ...


class LocalMediaStorage:
    """Local filesystem media adapter for development and testing."""

    def __init__(self, base_dir: str | Path) -> None:
        self.base_dir = Path(base_dir).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _safe_path(self, key: str) -> Path:
        clean_key = key.lstrip("/")
        target = (self.base_dir / clean_key).resolve()
        # A string prefix check would let "media" accept a sibling "media-evil/..." path.
        if not target.is_relative_to(self.base_dir.resolve()):
            raise ValueError("Invalid media object key (path traversal blocked)")
        return target

    async def put_bytes(self, key: str, data: bytes, content_type: str) -> str:
        target = self._safe_path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return key.lstrip("/")

    async def get_bytes(self, key: str) -> bytes:
        target = self._safe_path(key)
        if not target.is_file():
            raise FileNotFoundError(f"Media object not found: {key}")
        return target.read_bytes()


class MediaStorageError(RuntimeError):
    """The object store refused or failed a request (other than a missing object)."""


_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sigv4_headers(
    *,
    method: str,
    host: str,
    path: str,
    region: str,
    access_key_id: str,
    secret_access_key: str,
    payload_sha256: str,
    extra_headers: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """AWS Signature Version 4 headers for an S3 request without a query string. ``path``
    must already be URI-encoded (each segment, keeping "/")."""
    when = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    day = when[:8]
    headers = {
        "host": host,
        "x-amz-content-sha256": payload_sha256,
        "x-amz-date": when,
        **{k.lower(): v.strip() for k, v in (extra_headers or {}).items()},
    }
    names = sorted(headers)
    canonical_request = "\n".join([
        method,
        path,
        "",  # no query string
        "".join(f"{n}:{headers[n]}\n" for n in names),
        ";".join(names),
        payload_sha256,
    ])
    scope = f"{day}/{region}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", when, scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    key = _hmac(_hmac(_hmac(_hmac(f"AWS4{secret_access_key}".encode(), day), region), "s3"),
                "aws4_request")
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return headers


class S3MediaStorage:
    """S3-compatible object storage (AWS S3, Cloudflare R2, MinIO, Google Cloud Storage's XML
    API with HMAC keys). Objects are private: the API reads them and serves them to staff and
    customers itself, so no public bucket or presigned links are needed."""

    def __init__(
        self,
        *,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "us-east-1",
        endpoint_url: str | None = None,
        key_prefix: str = "",
        force_path_style: bool = False,
        timeout_seconds: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        endpoint = (endpoint_url or f"https://s3.{region}.amazonaws.com").rstrip("/")
        parts = urlsplit(endpoint)
        if parts.scheme not in ("https", "http") or not parts.netloc:
            raise ValueError("S3_ENDPOINT_URL must be an http(s) URL")
        self.scheme, self.endpoint_host = parts.scheme, parts.netloc
        self.bucket = bucket
        self.region = region
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.key_prefix = key_prefix.strip("/") + "/" if key_prefix.strip("/") else ""
        self.path_style = force_path_style
        self.timeout_seconds = timeout_seconds
        self._client = http_client

    def _object_key(self, key: str) -> str:
        clean = key.lstrip("/")
        segments = clean.split("/")
        if not clean or any(s in ("", ".", "..") for s in segments):
            raise ValueError("Invalid media object key")
        return clean

    def _target(self, key: str) -> tuple[str, str]:
        """(host, encoded path) for an object."""
        encoded = "/".join(quote(s, safe="-_.~") for s in (self.key_prefix + key).split("/"))
        if self.path_style:
            return self.endpoint_host, f"/{quote(self.bucket, safe='-_.~')}/{encoded}"
        return f"{self.bucket}.{self.endpoint_host}", f"/{encoded}"

    async def _send(self, method: str, key: str, body: bytes = b"",
                    headers: dict[str, str] | None = None) -> httpx.Response:
        host, path = self._target(key)
        signed = sigv4_headers(
            method=method, host=host, path=path, region=self.region,
            access_key_id=self.access_key_id, secret_access_key=self.secret_access_key,
            payload_sha256=hashlib.sha256(body).hexdigest() if body else _EMPTY_SHA256,
            extra_headers=headers,
        )
        url = f"{self.scheme}://{host}{path}"
        try:
            if self._client is not None:
                return await self._client.request(method, url, content=body or None,
                                                  headers=signed, timeout=self.timeout_seconds)
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                return await client.request(method, url, content=body or None, headers=signed)
        except httpx.HTTPError as exc:
            raise MediaStorageError(f"Object store unreachable: {type(exc).__name__}") from exc

    async def put_bytes(self, key: str, data: bytes, content_type: str) -> str:
        clean = self._object_key(key)
        resp = await self._send("PUT", clean, data, {"content-type": content_type})
        if resp.status_code >= 300:
            raise MediaStorageError(f"Object store refused the upload (HTTP {resp.status_code})")
        return clean

    async def get_bytes(self, key: str) -> bytes:
        clean = self._object_key(key)
        resp = await self._send("GET", clean)
        if resp.status_code == 404:
            raise FileNotFoundError(f"Media object not found: {key}")
        if resp.status_code >= 300:
            raise MediaStorageError(f"Object store refused the download (HTTP {resp.status_code})")
        return resp.content


def s3_settings_problems(settings: Settings) -> list[str]:
    """What the s3 backend is missing (empty when it can be used)."""
    missing = [name for name, value in (
        ("S3_BUCKET", settings.s3_bucket),
        ("S3_ACCESS_KEY_ID", settings.s3_access_key_id),
        ("S3_SECRET_ACCESS_KEY", settings.s3_secret_access_key),
    ) if not value]
    return [f"{name} is not set" for name in missing]


def get_media_storage() -> MediaStorage:
    settings = get_settings()
    if settings.media_storage_backend == "local":
        return LocalMediaStorage(settings.media_local_dir)
    if settings.media_storage_backend == "s3":
        problems = s3_settings_problems(settings)
        if problems:
            raise ValueError("MEDIA_STORAGE_BACKEND is s3 but " + "; ".join(problems))
        return S3MediaStorage(
            bucket=settings.s3_bucket or "",
            access_key_id=settings.s3_access_key_id or "",
            secret_access_key=settings.s3_secret_access_key or "",
            region=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url,
            key_prefix=settings.s3_key_prefix,
            force_path_style=settings.s3_force_path_style,
            timeout_seconds=settings.s3_timeout_seconds,
        )
    raise ValueError(f"Unsupported media_storage_backend: {settings.media_storage_backend}")
