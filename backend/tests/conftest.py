from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.database import get_db
from app.core.rate_limit import rate_limiter
from app.main import create_app
from app.services.queue import get_job_enqueuer


class RecordingJobEnqueuer:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    async def enqueue(self, function_name: str, *args: object, **kwargs: object) -> str:
        self.jobs.append((function_name, args, kwargs))
        return f"test-job-{len(self.jobs)}"


@pytest.fixture(scope="session")
def test_database_url() -> str:
    settings = get_settings()
    if not settings.test_database_url:
        raise RuntimeError("TEST_DATABASE_URL must be configured in .env for running tests")
    return settings.test_database_url


@pytest_asyncio.fixture
async def db_session(test_database_url: str) -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine(test_database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    async with session_factory() as session:
        await session.execute(
            text(
                "TRUNCATE TABLE audit_logs, sync_logs, tasks, order_items, invoices, "
                "orders, conversations, webhook_events, customers, catalog_items, "
                "store_policies, sync_agents, users, tenants RESTART IDENTITY CASCADE"
            )
        )
        await session.commit()
        yield session

    await engine.dispose()


@pytest.fixture
def job_enqueuer() -> RecordingJobEnqueuer:
    return RecordingJobEnqueuer()


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession, job_enqueuer: RecordingJobEnqueuer
) -> AsyncGenerator[AsyncClient, None]:
    rate_limiter.reset()
    app = create_app()

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_job_enqueuer] = lambda: job_enqueuer
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client
