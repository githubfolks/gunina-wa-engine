import json
from collections.abc import AsyncGenerator
from typing import Any

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.database import get_db
from app.core.rate_limit import rate_limiter
from app.integrations.whatsapp_client import MetaWhatsAppClient, get_whatsapp_client
from app.main import create_app
from app.services.push_service import PushResult, get_push_provider
from app.services.queue import get_job_enqueuer


class RecordingJobEnqueuer:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    async def enqueue(self, function_name: str, *args: object, **kwargs: object) -> str:
        self.jobs.append((function_name, args, kwargs))
        return f"test-job-{len(self.jobs)}"


class RecordingPushProvider:
    """Captures pushes instead of calling Expo; tokens in ``dead_tokens`` are reported
    unregistered like Expo's DeviceNotRegistered."""

    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.dead_tokens: set[str] = set()

    async def send_notification(
        self, *, tokens: list[str], title: str, body: str, data: dict[str, str] | None = None
    ) -> PushResult:
        self.sent.append({"tokens": sorted(tokens), "title": title, "body": body, "data": data})
        dead = [t for t in tokens if t in self.dead_tokens]
        return PushResult(sent=len(tokens) - len(dead), invalid_tokens=dead)


class FakeMetaAPI:
    """Stands in for Meta's Cloud API: records every message the app sends."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.uploads: list[bytes] = []  # raw multipart bodies of media uploads

    def handler(self, req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path.endswith("/media"):
            self.uploads.append(req.read())
            return httpx.Response(200, json={"id": f"media.{len(self.uploads)}"})
        if req.method == "POST" and req.url.path.endswith("/messages"):
            self.sent.append(json.loads(req.content))
            return httpx.Response(200, json={"messages": [{"id": f"wamid.OUT{len(self.sent)}"}]})
        return httpx.Response(404)

    @property
    def texts(self) -> list[str]:
        """Bodies of every reply sent, plain text or interactive (buttons / menu)."""
        out: list[str] = []
        for m in self.sent:
            if m.get("type") == "text":
                out.append(m["text"]["body"])
            elif m.get("type") == "interactive":
                out.append(m["interactive"]["body"]["text"])
        return out

    @property
    def interactive(self) -> list[dict[str, Any]]:
        return [m["interactive"] for m in self.sent if m.get("type") == "interactive"]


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
                "TRUNCATE TABLE push_tickets, registration_requests, audit_logs, sync_logs, "
                "tasks, order_items, invoices, "
                "orders, conversations, webhook_events, customers, catalog_items, "
                "store_policies, sync_agents, refresh_tokens, users, tenants "
                "RESTART IDENTITY CASCADE"
            )
        )
        await session.commit()
        yield session

    await engine.dispose()


@pytest.fixture
def job_enqueuer() -> RecordingJobEnqueuer:
    return RecordingJobEnqueuer()


@pytest.fixture
def push_provider() -> RecordingPushProvider:
    return RecordingPushProvider()


@pytest.fixture
def meta_api() -> FakeMetaAPI:
    return FakeMetaAPI()


@pytest_asyncio.fixture
async def wa_client(meta_api: FakeMetaAPI) -> AsyncGenerator[MetaWhatsAppClient, None]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(meta_api.handler)) as http:
        yield MetaWhatsAppClient(base_url="https://graph.test", http_client=http)


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession,
    job_enqueuer: RecordingJobEnqueuer,
    push_provider: RecordingPushProvider,
    wa_client: MetaWhatsAppClient,
) -> AsyncGenerator[AsyncClient, None]:
    rate_limiter.reset()
    app = create_app()

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_job_enqueuer] = lambda: job_enqueuer
    app.dependency_overrides[get_push_provider] = lambda: push_provider
    app.dependency_overrides[get_whatsapp_client] = lambda: wa_client
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client
