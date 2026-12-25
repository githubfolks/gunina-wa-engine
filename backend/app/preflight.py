"""Go-live checks for a server and its tenants: ``python -m app.cli preflight``.

Each check is PASS, WARN (works, but not how production should run) or FAIL (customers or
staff will notice). The command exits 1 when anything fails, so it can gate a deploy script.
Secrets are never printed: a check says whether a value is set and usable, not what it is.
"""

import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from cryptography.fernet import Fernet
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import decrypt_secret
from app.models.catalog import CatalogItem, Customer
from app.models.tenant import SyncAgent, Tenant, User, UserRole
from app.services.media_storage import MediaStorage, get_media_storage, s3_settings_problems

META_GRAPH_URL = "https://graph.facebook.com"
# The WhatsApp simulator's default phone number ID (backend/devtools/wa_sim.py).
SIMULATOR_PHONE_NUMBER_ID = "100000000000001"
PLACEHOLDER = "CHANGE_ME"
ALEMBIC_DIR = Path(__file__).resolve().parents[1] / "alembic"


class Status(StrEnum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"


@dataclass(frozen=True)
class Check:
    status: Status
    area: str
    message: str


def _ok(area: str, message: str) -> Check:
    return Check(Status.PASS, area, message)


def _warn(area: str, message: str) -> Check:
    return Check(Status.WARN, area, message)


def _fail(area: str, message: str) -> Check:
    return Check(Status.FAIL, area, message)


def check_settings(settings: Settings, env: dict[str, str] | None = None) -> list[Check]:
    """Checks on the server's settings alone (no network). ``env`` defaults to os.environ."""
    env = dict(os.environ) if env is None else env
    out: list[Check] = []

    if settings.app_env == "production":
        out.append(_ok("settings", "APP_ENV is production"))
    else:
        out.append(_warn("settings", f"APP_ENV is '{settings.app_env}', not production "
                                     "(Sentry reports it under that name)"))
    if settings.app_debug:
        out.append(_fail("settings", "APP_DEBUG is on: turn it off in production"))

    for name, value in (
        ("JWT_SECRET_KEY", settings.jwt_secret_key),
        ("SECRETS_ENCRYPTION_KEY", settings.secrets_encryption_key),
        ("POSTGRES_PASSWORD", env.get("POSTGRES_PASSWORD", "")),
    ):
        if PLACEHOLDER in value:
            out.append(_fail("settings", f"{name} is still the .env.example placeholder"))
    try:
        Fernet(settings.secrets_encryption_key.encode("utf-8"))
    except ValueError:
        out.append(_fail("settings", "SECRETS_ENCRYPTION_KEY is not a valid Fernet key: "
                                     "WhatsApp credentials can't be stored"))

    base = settings.meta_graph_api_base_url.rstrip("/")
    if base == META_GRAPH_URL:
        out.append(_ok("whatsapp", f"replies go to {META_GRAPH_URL}"))
    else:
        out.append(_fail("whatsapp", f"META_GRAPH_API_BASE_URL is {base}, so replies never "
                                     "reach customers (simulator setting left in .env?)"))

    for name, value, use in (
        ("GEMINI_API_KEY", settings.gemini_api_key, "orders, edits and questions"),
        ("SARVAM_API_KEY", settings.sarvam_api_key, "voice notes"),
    ):
        if value:
            out.append(_ok("ai", f"{name} is set"))
        else:
            out.append(_fail("ai", f"{name} is not set: {use} get the apology reply"))

    if settings.rate_limit_backend != "redis":
        out.append(_warn("settings", "RATE_LIMIT_BACKEND is memory: limits aren't shared "
                                     "between API processes"))
    if not settings.sentry_dsn:
        out.append(_warn("monitoring", "SENTRY_DSN is not set: errors are only in the logs"))
    return out


MEDIA_CHECK_KEY = "preflight/check.txt"  # overwritten by every run, never left behind twice


async def check_media(settings: Settings, storage: MediaStorage | None = None) -> list[Check]:
    """Media storage is configured and a small file can be written and read back."""
    if settings.media_storage_backend == "s3":
        problems = s3_settings_problems(settings)
        if problems:
            return [_fail("media", f"MEDIA_STORAGE_BACKEND is s3 but {p}") for p in problems]
        where = f"bucket {settings.s3_bucket}"
    else:
        where = "local disk (fine for one server; use s3 with more than one)"
    try:
        storage = storage or get_media_storage()
        stamp = datetime.now(UTC).isoformat().encode()
        await storage.put_bytes(MEDIA_CHECK_KEY, stamp, "text/plain")
        if await storage.get_bytes(MEDIA_CHECK_KEY) != stamp:
            return [_fail("media", f"{where}: read back something else than was written")]
    except Exception as exc:  # noqa: BLE001 - any failure means media can't be stored
        return [_fail("media", f"{where}: can't write and read a file ({type(exc).__name__})")]
    return [_ok("media", f"stored on {where}")]


def _alembic_heads() -> set[str]:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config()
    config.set_main_option("script_location", str(ALEMBIC_DIR))
    return set(ScriptDirectory.from_config(config).get_heads())


async def check_services(db: AsyncSession, settings: Settings) -> list[Check]:
    """Database (reachable, pgvector, migrated) and Redis (reachable)."""
    out: list[Check] = []
    try:
        await db.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - any failure here means "can't reach it"
        return [_fail("database", f"can't connect: {type(exc).__name__}")]
    out.append(_ok("database", "reachable"))

    has_vector = (
        await db.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'"))
    ).scalar_one_or_none()
    out.append(_ok("database", "pgvector installed") if has_vector
               else _fail("database", "pgvector extension missing"))

    migrated = (
        await db.execute(text("SELECT to_regclass('alembic_version') IS NOT NULL"))
    ).scalar_one()
    current = (
        set((await db.execute(text("SELECT version_num FROM alembic_version"))).scalars())
        if migrated
        else set()
    )
    heads = _alembic_heads()
    out.append(_ok("database", "migrations at head") if current == heads
               else _fail("database", "migrations not at head: run alembic upgrade head"))

    from redis.asyncio import Redis

    redis = Redis.from_url(settings.redis_url)
    try:
        await redis.ping()
        out.append(_ok("redis", "reachable"))
    except Exception as exc:  # noqa: BLE001
        out.append(_fail("redis", f"can't connect: {type(exc).__name__}"))
    finally:
        await redis.aclose()
    return out


def _decrypts(ciphertext: str | None) -> bool:
    if not ciphertext:
        return False
    try:
        return bool(decrypt_secret(ciphertext))
    except Exception:  # noqa: BLE001 - wrong key or corrupt value
        return False


async def check_tenant(
    db: AsyncSession, tenant: Tenant, settings: Settings, now: datetime | None = None
) -> list[Check]:
    """Everything one tenant needs before its customers can order on WhatsApp."""
    now = now or datetime.now(UTC)
    area = f"tenant {tenant.slug}"
    out: list[Check] = []

    if not tenant.wa_phone_number_id:
        out.append(_fail(area, "WhatsApp phone number ID not set"))
    elif tenant.wa_phone_number_id == SIMULATOR_PHONE_NUMBER_ID:
        out.append(_fail(area, "WhatsApp phone number ID is the simulator's: save the real "
                               "one on the console's WhatsApp page"))
    secrets = {
        "access token": tenant.wa_access_token_enc,
        "app secret": tenant.wa_app_secret_enc,
        "verify token": tenant.wa_verify_token_enc,
    }
    bad = [name for name, value in secrets.items() if not _decrypts(value)]
    if bad:
        out.append(_fail(area, f"WhatsApp {', '.join(bad)} missing or unreadable with the "
                               "current SECRETS_ENCRYPTION_KEY"))
    elif tenant.wa_phone_number_id and tenant.wa_phone_number_id != SIMULATOR_PHONE_NUMBER_ID:
        out.append(_ok(area, "WhatsApp connection saved"))

    if tenant.wa_order_update_template:
        out.append(_ok(area, f"order-update template '{tenant.wa_order_update_template}'"))
    else:
        out.append(_warn(area, "no order-update template: updates more than 24h after the "
                               "customer's last message are skipped"))

    agents = list((await db.execute(
        select(SyncAgent).where(SyncAgent.tenant_id == tenant.id, SyncAgent.is_revoked.is_(False))
    )).scalars())
    seen = [a.last_heartbeat_at for a in agents if a.last_heartbeat_at is not None]
    if not agents:
        out.append(_fail(area, "no sync agent token: create one on the console's Sync page"))
    elif not seen:
        out.append(_fail(area, "sync agent has never connected"))
    elif now - max(seen) > timedelta(minutes=settings.stale_agent_alert_minutes):
        out.append(_warn(area, f"sync agent last seen {max(seen):%Y-%m-%d %H:%M} UTC"))
    else:
        out.append(_ok(area, "sync agent connected"))

    items = (await db.execute(select(func.count()).select_from(CatalogItem).where(
        CatalogItem.tenant_id == tenant.id, CatalogItem.is_active.is_(True)
    ))).scalar_one()
    customers = (await db.execute(select(func.count()).select_from(Customer).where(
        Customer.tenant_id == tenant.id, Customer.is_active.is_(True)
    ))).scalar_one()
    out.append(_ok(area, f"{items} catalog items") if items
               else _fail(area, "catalog is empty: let the sync agent read Tally first"))
    out.append(_ok(area, f"{customers} customers") if customers
               else _fail(area, "no customers: let the sync agent read Tally's debtors"))

    roles = set((await db.execute(select(User.role).where(
        User.tenant_id == tenant.id, User.is_active.is_(True)
    ))).scalars())
    if UserRole.SALES_REP.value not in roles and UserRole.MANAGER.value not in roles:
        out.append(_warn(area, "no active manager or sales rep: escalations and approvals "
                               "only reach admins"))
    return out


async def run_preflight(
    db: AsyncSession, settings: Settings, *, tenant_slug: str | None = None,
    media: MediaStorage | None = None,
) -> list[Check]:
    checks = check_settings(settings)
    services = await check_services(db, settings)
    checks += services
    checks += await check_media(settings, media)
    if any(c.area == "database" and c.status is Status.FAIL for c in services[:1]):
        return checks  # can't read tenants without a database
    query = select(Tenant).where(Tenant.is_active.is_(True)).order_by(Tenant.slug)
    if tenant_slug:
        query = query.where(Tenant.slug == tenant_slug)
    tenants = list((await db.execute(query)).scalars())
    if not tenants:
        checks.append(_fail("tenants", f"no active tenant '{tenant_slug}'" if tenant_slug
                                       else "no active tenants: run create-tenant"))
    for tenant in tenants:
        checks += await check_tenant(db, tenant, settings)
    return checks


def render(checks: Iterable[Check]) -> str:
    checks = list(checks)
    lines = [f"{c.status:<4}  {c.area:<24} {c.message}" for c in checks]
    counts = {s: sum(c.status is s for c in checks) for s in Status}
    lines.append("")
    lines.append(f"{counts[Status.PASS]} passed, {counts[Status.WARN]} warnings, "
                 f"{counts[Status.FAIL]} failed")
    return "\n".join(lines)
