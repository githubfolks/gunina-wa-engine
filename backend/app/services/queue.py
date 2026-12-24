import asyncio
from typing import Any, Protocol

from arq import ArqRedis, create_pool
from arq.connections import RedisSettings

from app.core.config import get_settings


class JobEnqueuer(Protocol):
    async def enqueue(self, function_name: str, *args: Any, **kwargs: Any) -> str | None: ...


_pool: ArqRedis | None = None
_pool_lock = asyncio.Lock()


async def _get_pool() -> ArqRedis:
    """One Redis pool per process, created on first use (not one connection per request)."""
    global _pool
    if _pool is None:
        async with _pool_lock:
            if _pool is None:
                _pool = await create_pool(RedisSettings.from_dsn(get_settings().redis_url))
    return _pool


async def close_job_pool() -> None:
    global _pool
    pool, _pool = _pool, None
    if pool is not None:
        await pool.aclose()


class ArqJobEnqueuer:
    async def enqueue(self, function_name: str, *args: Any, **kwargs: Any) -> str | None:
        pool = await _get_pool()
        job = await pool.enqueue_job(function_name, *args, **kwargs)
        return job.job_id if job else None


def get_job_enqueuer() -> JobEnqueuer:
    return ArqJobEnqueuer()
