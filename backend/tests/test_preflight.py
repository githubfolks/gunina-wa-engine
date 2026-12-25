"""Go-live preflight: settings, services and per-tenant readiness (python -m app.cli preflight)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession

from app.cli import main as cli_main
from app.core.config import Settings, get_settings
from app.core.security import encrypt_secret
from app.models.catalog import CatalogItem, Customer
from app.models.tenant import SyncAgent, Tenant, User, UserRole
from app.preflight import (
    SIMULATOR_PHONE_NUMBER_ID,
    Check,
    Status,
    check_services,
    check_settings,
    check_tenant,
    render,
    run_preflight,
)
from app.services.media_storage import LocalMediaStorage

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _production(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_env": "production", "app_debug": False,
        "jwt_secret_key": "j" * 64, "secrets_encryption_key": Fernet.generate_key().decode(),
        "meta_graph_api_base_url": "https://graph.facebook.com",
        "gemini_api_key": "g-key", "sarvam_api_key": "s-key",
        "rate_limit_backend": "redis", "sentry_dsn": "https://k@sentry.example/1",
    }
    values.update(overrides)
    return get_settings().model_copy(update=values)


def _by_status(checks: list[Check], status: Status) -> list[str]:
    return [c.message for c in checks if c.status is status]


def test_a_production_configuration_passes() -> None:
    checks = check_settings(_production(), env={"POSTGRES_PASSWORD": "s3cret-long"})
    assert _by_status(checks, Status.FAIL) == []
    assert _by_status(checks, Status.WARN) == []


def test_simulator_url_placeholders_and_missing_ai_keys_fail() -> None:
    settings = _production(
        meta_graph_api_base_url="http://wa-sim:9200",
        jwt_secret_key="CHANGE_ME_GENERATE_64_CHAR_HEX",
        secrets_encryption_key="CHANGE_ME_GENERATE_FERNET_KEY_xxxxxxx",
        gemini_api_key=None, sarvam_api_key="", app_debug=True,
    )
    failed = " | ".join(_by_status(check_settings(settings, env={"POSTGRES_PASSWORD": "CHANGE_ME"}),
                                   Status.FAIL))
    for expected in ("http://wa-sim:9200", "JWT_SECRET_KEY", "SECRETS_ENCRYPTION_KEY is still",
                     "not a valid Fernet key", "POSTGRES_PASSWORD", "GEMINI_API_KEY",
                     "SARVAM_API_KEY", "APP_DEBUG"):
        assert expected in failed


def test_development_settings_only_warn() -> None:
    warned = _by_status(
        check_settings(_production(app_env="development", rate_limit_backend="memory",
                                   sentry_dsn=None), env={}),
        Status.WARN,
    )
    assert len(warned) == 3


async def _tenant(db: AsyncSession, **fields: object) -> Tenant:
    tenant = Tenant(name="Ready Traders", slug="ready-traders", **fields)
    db.add(tenant)
    await db.flush()
    return tenant


async def _make_ready(db: AsyncSession, tenant: Tenant, *, heartbeat: datetime | None) -> None:
    tenant.wa_phone_number_id = "998877"
    tenant.wa_access_token_enc = encrypt_secret("EAAG")
    tenant.wa_app_secret_enc = encrypt_secret("app-secret")
    tenant.wa_verify_token_enc = encrypt_secret("verify")
    tenant.wa_order_update_template = "order_update"
    db.add_all([
        SyncAgent(tenant_id=tenant.id, device_name="accounts-pc", token_hash="a" * 64,
                  last_heartbeat_at=heartbeat),
        CatalogItem(tenant_id=tenant.id, sku="GHEE", tally_item_name="Ghee", unit="TIN",
                    base_price=Decimal("600"), stock_qty=Decimal("5")),
        Customer(tenant_id=tenant.id, whatsapp_phone="919800000001", name="Sharma",
                 credit_limit=Decimal("0"), ledger_balance=Decimal("0")),
        User(tenant_id=tenant.id, email="rep@ready.in", phone="+919700000001",
             full_name="Rep", password_hash="x", role=UserRole.SALES_REP.value),
    ])
    await db.commit()


async def test_a_ready_tenant_passes(db_session: AsyncSession) -> None:
    tenant = await _tenant(db_session)
    await _make_ready(db_session, tenant, heartbeat=NOW - timedelta(minutes=2))
    checks = await check_tenant(db_session, tenant, get_settings(), now=NOW)
    assert _by_status(checks, Status.FAIL) == [] and _by_status(checks, Status.WARN) == []


async def test_an_unready_tenant_lists_what_is_missing(db_session: AsyncSession) -> None:
    tenant = await _tenant(db_session, wa_phone_number_id=SIMULATOR_PHONE_NUMBER_ID,
                           wa_access_token_enc="not-a-fernet-token")
    await db_session.commit()
    checks = await check_tenant(db_session, tenant, get_settings(), now=NOW)
    failed = " | ".join(_by_status(checks, Status.FAIL))
    for expected in ("simulator's", "access token, app secret, verify token",
                     "no sync agent token", "catalog is empty", "no customers"):
        assert expected in failed
    warned = " | ".join(_by_status(checks, Status.WARN))
    assert "order-update template" in warned and "manager or sales rep" in warned


async def test_agent_that_never_connected_fails_and_a_stale_one_warns(
    db_session: AsyncSession,
) -> None:
    tenant = await _tenant(db_session)
    await _make_ready(db_session, tenant, heartbeat=None)
    never = await check_tenant(db_session, tenant, get_settings(), now=NOW)
    assert "sync agent has never connected" in _by_status(never, Status.FAIL)

    tenant2 = Tenant(name="Old", slug="old-agent")
    db_session.add(tenant2)
    await db_session.flush()
    db_session.add(SyncAgent(tenant_id=tenant2.id, device_name="pc", token_hash="b" * 64,
                             last_heartbeat_at=NOW - timedelta(hours=3)))
    await db_session.commit()
    stale = await check_tenant(db_session, tenant2, get_settings(), now=NOW)
    assert any("last seen" in m for m in _by_status(stale, Status.WARN))


async def test_services_and_the_full_run(db_session: AsyncSession, tmp_path: Path) -> None:
    media = LocalMediaStorage(tmp_path)
    services = await check_services(db_session, get_settings())
    assert [c.message for c in services][:2] == ["reachable", "pgvector installed"]

    none = await run_preflight(db_session, get_settings(), media=media)
    assert any(m.startswith("stored on local disk") for m in _by_status(none, Status.PASS))
    assert "no active tenants: run create-tenant" in _by_status(none, Status.FAIL)

    await _tenant(db_session)
    await db_session.commit()
    only = await run_preflight(db_session, get_settings(), tenant_slug="ready-traders",
                               media=media)
    assert any(c.area == "tenant ready-traders" for c in only)
    assert render(only).splitlines()[-1].endswith("failed")


def test_cli_lists_the_preflight_command(capsys: object) -> None:
    try:
        cli_main(["preflight", "--help"])
    except SystemExit as exc:
        assert exc.code == 0
