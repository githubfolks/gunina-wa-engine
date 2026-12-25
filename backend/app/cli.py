"""Operator commands. Run inside the backend environment, e.g.

    uv run python -m app.cli create-tenant --slug sharma-traders --name "Sharma Traders" \\
        --admin-email owner@sharma.in --admin-phone +919800000001 --admin-name "R. Sharma"

    docker compose run --rm -it api python -m app.cli create-tenant ...

    docker compose exec api python -m app.cli preflight [--tenant sharma-traders]

The admin password is prompted for (or generated and printed once when there is no terminal),
so it never appears in shell history or process lists.
"""

import argparse
import asyncio
import getpass
import secrets
import sys
from dataclasses import dataclass

from pydantic import BaseModel, EmailStr, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.models.audit import AuditLog
from app.models.tenant import Tenant, User, UserRole

SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,98}[a-z0-9]$"


class TenantOnboardRequest(BaseModel):
    slug: str = Field(..., pattern=SLUG_PATTERN)
    name: str = Field(..., min_length=2, max_length=200)
    admin_email: EmailStr
    admin_phone: str = Field(..., min_length=8, max_length=32)
    admin_name: str = Field(..., min_length=2, max_length=200)
    admin_password: str = Field(..., min_length=8, max_length=128)


class OnboardingError(Exception):
    pass


@dataclass
class OnboardResult:
    tenant: Tenant
    admin: User


async def onboard_tenant(db: AsyncSession, req: TenantOnboardRequest) -> OnboardResult:
    """Create a tenant and its first admin in one transaction."""
    exists = (
        await db.execute(select(Tenant.id).where(Tenant.slug == req.slug))
    ).scalar_one_or_none()
    if exists is not None:
        raise OnboardingError(f"Tenant slug '{req.slug}' is already taken")

    tenant = Tenant(name=req.name.strip(), slug=req.slug)
    db.add(tenant)
    await db.flush()
    admin = User(
        tenant_id=tenant.id,
        email=req.admin_email.lower(),
        phone=req.admin_phone.strip(),
        full_name=req.admin_name.strip(),
        password_hash=hash_password(req.admin_password),
        role=UserRole.ADMIN.value,
        is_active=True,
    )
    db.add(admin)
    await db.flush()
    db.add(
        AuditLog(
            tenant_id=tenant.id,
            actor_type="system",
            actor_id="cli",
            action="tenant.created",
            entity_type="tenant",
            entity_id=str(tenant.id),
            after_state={"slug": tenant.slug, "name": tenant.name, "admin": admin.email},
        )
    )
    await db.commit()
    return OnboardResult(tenant=tenant, admin=admin)


NEXT_STEPS = """
Next steps (in the admin web app, signed in as this admin):
  1. WhatsApp: save the phone number ID, access token, app secret and verify token,
     then point the Meta webhook at https://<api-domain>/api/v1/webhooks/whatsapp/{slug}
  2. Templates: set the approved order-update template
  3. Sync agent: create an agent token and install the agent on the Tally PC
     (docs/TALLY_SYNC_AGENT_SETUP.md)
  4. Users: add managers and sales reps
"""


def _read_password() -> tuple[str, bool]:
    """Return (password, generated)."""
    if sys.stdin.isatty():
        while True:
            first = getpass.getpass("Admin password (min 8 chars): ")
            if len(first) < 8:
                print("Too short.")
                continue
            if getpass.getpass("Repeat: ") == first:
                return first, False
            print("Passwords don't match.")
    return secrets.token_urlsafe(12), True


async def _create_tenant(args: argparse.Namespace) -> int:
    from app.core.database import AsyncSessionLocal

    password, generated = _read_password()
    try:
        req = TenantOnboardRequest(
            slug=args.slug, name=args.name, admin_email=args.admin_email,
            admin_phone=args.admin_phone, admin_name=args.admin_name, admin_password=password,
        )
    except ValidationError as exc:
        for err in exc.errors():
            print(f"error: {'.'.join(map(str, err['loc']))}: {err['msg']}", file=sys.stderr)
        return 2
    async with AsyncSessionLocal() as db:
        try:
            result = await onboard_tenant(db, req)
        except OnboardingError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    print(f"Created tenant '{result.tenant.slug}' ({result.tenant.id})")
    print(f"Admin: {result.admin.email}")
    if generated:
        print(f"Temporary admin password (shown once): {password}")
    print(NEXT_STEPS.format(slug=result.tenant.slug))
    return 0


async def _preflight(args: argparse.Namespace) -> int:
    from app.core.config import get_settings
    from app.core.database import AsyncSessionLocal
    from app.preflight import Status, render, run_preflight

    async with AsyncSessionLocal() as db:
        checks = await run_preflight(db, get_settings(), tenant_slug=args.tenant)
    print(render(checks))
    return 1 if any(c.status is Status.FAIL for c in checks) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-tenant", help="Create a tenant and its first admin")
    create.add_argument("--slug", required=True, help="URL-safe id, e.g. sharma-traders")
    create.add_argument("--name", required=True)
    create.add_argument("--admin-email", required=True)
    create.add_argument("--admin-phone", required=True)
    create.add_argument("--admin-name", required=True)
    preflight = sub.add_parser(
        "preflight", help="Check settings, services and tenants before go-live"
    )
    preflight.add_argument("--tenant", help="check only this tenant slug")
    args = parser.parse_args(argv)
    if args.command == "create-tenant":
        return asyncio.run(_create_tenant(args))
    if args.command == "preflight":
        return asyncio.run(_preflight(args))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
