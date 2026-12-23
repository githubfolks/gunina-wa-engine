from pathlib import Path
from typing import Protocol

from app.core.config import get_settings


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


def get_media_storage() -> MediaStorage:
    settings = get_settings()
    if settings.media_storage_backend == "local":
        return LocalMediaStorage(settings.media_local_dir)
    raise ValueError(f"Unsupported media_storage_backend: {settings.media_storage_backend}")
