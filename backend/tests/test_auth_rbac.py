import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret, encrypt_secret, hash_password
from app.models.tenant import Tenant, User, UserRole


async def _seed_tenant_and_users(db: AsyncSession) -> dict[str, User]:
    tenant = Tenant(name="Sharma Distributors", slug="sharma-dist")
    db.add(tenant)
    await db.flush()

    users: dict[str, User] = {}
    for role in UserRole:
        user = User(
            tenant_id=tenant.id,
            email=f"{role.value}@sharma.in",
            phone=f"+9198000000{len(users):02d}",
            full_name=f"Test {role.value}",
            password_hash=hash_password("StrongPass123!"),
            role=role.value,
            is_active=True,
        )
        db.add(user)
        users[role.value] = user

    await db.commit()
    return users


async def _login(client: AsyncClient, slug: str, email: str, password: str) -> dict[str, str]:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"tenant_slug": slug, "email": email, "password": password},
    )
    assert resp.status_code == 200
    return resp.json()


async def test_login_refresh_and_me(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed_tenant_and_users(db_session)

    bad = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_slug": "sharma-dist",
            "email": "admin@sharma.in",
            "password": "WrongPassword1!",
        },
    )
    assert bad.status_code == 401

    tokens = await _login(client, "sharma-dist", "admin@sharma.in", "StrongPass123!")
    me_resp = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert me_resp.status_code == 200
    assert me_resp.json()["role"] == "admin"

    # Refresh token must not be accepted as an access token
    wrong_type = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {tokens['refresh_token']}"}
    )
    assert wrong_type.status_code == 401

    refreshed = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["access_token"]


@pytest.mark.parametrize("role", ["manager", "sales_rep", "delivery_rider", "dealer"])
async def test_admin_endpoints_reject_non_admin_roles(
    client: AsyncClient, db_session: AsyncSession, role: str
) -> None:
    await _seed_tenant_and_users(db_session)
    tokens = await _login(client, "sharma-dist", f"{role}@sharma.in", "StrongPass123!")
    resp = await client.get(
        "/api/v1/admin/users",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert resp.status_code == 403


@pytest.mark.parametrize(
    ("role", "expected_status"),
    [
        ("admin", 200),
        ("manager", 200),
        ("sales_rep", 403),
        ("delivery_rider", 403),
        ("dealer", 403),
    ],
)
async def test_credit_approver_guard_enforces_br02_roles(
    client: AsyncClient, db_session: AsyncSession, role: str, expected_status: int
) -> None:
    await _seed_tenant_and_users(db_session)
    tokens = await _login(client, "sharma-dist", f"{role}@sharma.in", "StrongPass123!")
    resp = await client.get(
        "/api/v1/approvals/capabilities",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert resp.status_code == expected_status


async def test_sync_agent_provisioning_heartbeat_and_revocation(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_tenant_and_users(db_session)
    admin_tokens = await _login(client, "sharma-dist", "admin@sharma.in", "StrongPass123!")
    headers = {"Authorization": f"Bearer {admin_tokens['access_token']}"}

    prov = await client.post(
        "/api/v1/admin/sync-agents",
        headers=headers,
        json={"device_name": "HO-Tally-PC-01", "tally_version": "TallyPrime 4.1"},
    )
    assert prov.status_code == 201
    body = prov.json()
    agent_id = body["agent"]["id"]
    device_token = body["device_token"]
    assert device_token.startswith("gwa_agent_")

    # Valid device token succeeds on heartbeat
    hb = await client.post(
        "/api/v1/sync/heartbeat", headers={"X-Sync-Agent-Token": device_token}
    )
    assert hb.status_code == 200
    assert hb.json()["last_heartbeat_at"] is not None

    # Revoke agent token
    rev = await client.post(f"/api/v1/admin/sync-agents/{agent_id}/revoke", headers=headers)
    assert rev.status_code == 200
    assert rev.json()["is_revoked"] is True

    # Revoked token must be rejected immediately
    hb_after = await client.post(
        "/api/v1/sync/heartbeat", headers={"X-Sync-Agent-Token": device_token}
    )
    assert hb_after.status_code == 401


def test_fernet_secret_encryption_roundtrip() -> None:
    secret = "EAAGm0PX4ZCpsBA_test_whatsapp_token"
    encrypted = encrypt_secret(secret)
    assert encrypted != secret
    assert decrypt_secret(encrypted) == secret
