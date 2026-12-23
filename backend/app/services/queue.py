from typing import Any, Protocol

from arq import create_pool
from arq.connections import RedisSettings

from app.core.config import get_settings


class JobEnqueuer(Protocol):
    async def enqueue(self, function_name: str, *args: Any, **kwargs: Any) -> str | None: ...


class ArqJobEnqueuer:
    async def enqueue(self, function_name: str, *args: Any, **kwargs: Any) -> str | None:
        settings = get_settings()
        pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
        try:
            job = await pool.enqueue_job(function_name, *args, **kwargs)
            return job.job_id if job else None
        finally:
            await pool.aclose()


def get_job_enqueuer() -> JobEnqueuer:
    return ArqJobEnqueuer()
