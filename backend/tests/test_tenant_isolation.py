from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.models.tenant import Tenant, User, UserRole


async def test_strict_cross_tenant_isolation(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tenant_a = Tenant(name="Alpha Traders", slug="alpha-traders")
    tenant_b = Tenant(name="Beta Wholesale", slug="beta-wholesale")
    db_session.add_all([tenant_a, tenant_b])
    await db_session.flush()

    admin_a = User(
        tenant_id=tenant_a.id,
        email="admin@alpha.in",
        phone="+919811111111",
        full_name="Alpha Admin",
        password_hash=hash_password("AlphaPass123!"),
        role=UserRole.ADMIN.value,
    )
    admin_b = User(
        tenant_id=tenant_b.id,
        email="admin@beta.in",
        phone="+919822222222",
        full_name="Beta Admin",
        password_hash=hash_password("BetaPass123!"),
        role=UserRole.ADMIN.value,
    )
    db_session.add_all([admin_a, admin_b])
    await db_session.commit()

    # Alpha admin cannot log into Beta tenant
    cross_login = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_slug": "beta-wholesale",
            "email": "admin@alpha.in",
            "password": "AlphaPass123!",
        },
    )
    assert cross_login.status_code == 401

    login_a = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_slug": "alpha-traders",
            "email": "admin@alpha.in",
            "password": "AlphaPass123!",
        },
    )
    assert login_a.status_code == 200
    headers_a = {"Authorization": f"Bearer {login_a.json()['access_token']}"}

    login_b = await client.post(
        "/api/v1/auth/login",
        json={
            "tenant_slug": "beta-wholesale",
            "email": "admin@beta.in",
            "password": "BetaPass123!",
        },
    )
    assert login_b.status_code == 200
    headers_b = {"Authorization": f"Bearer {login_b.json()['access_token']}"}

    # Tenant B provisions a sync agent
    agent_b = await client.post(
        "/api/v1/admin/sync-agents",
        headers=headers_b,
        json={"device_name": "Beta-Tally-PC"},
    )
    assert agent_b.status_code == 201
    agent_b_id = agent_b.json()["agent"]["id"]

    # Tenant A admin listing users sees only Tenant A users
    users_a = await client.get("/api/v1/admin/users", headers=headers_a)
    assert users_a.status_code == 200
    user_ids_a = {u["id"] for u in users_a.json()}
    assert str(admin_a.id) in user_ids_a
    assert str(admin_b.id) not in user_ids_a

    # Tenant A admin probing Tenant B user UUID gets 404
    probe_user = await client.get(f"/api/v1/admin/users/{admin_b.id}", headers=headers_a)
    assert probe_user.status_code == 404

    # Tenant A admin probing Tenant B sync agent revoke gets 404
    probe_revoke = await client.post(
        f"/api/v1/admin/sync-agents/{agent_b_id}/revoke", headers=headers_a
    )
    assert probe_revoke.status_code == 404
