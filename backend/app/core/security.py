import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography.fernet import Fernet, InvalidToken
from pwdlib import PasswordHash

from app.core.config import get_settings

password_hasher = PasswordHash.recommended()


def hash_password(plain_password: str) -> str:
    return password_hasher.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    return password_hasher.verify(plain_password, password_hash)


_dummy_password_hash: str | None = None


def burn_password_check(plain_password: str) -> None:
    """Spend the same time as a real check when the user doesn't exist, so login latency
    doesn't reveal which emails are registered."""
    global _dummy_password_hash
    if _dummy_password_hash is None:
        _dummy_password_hash = hash_password(secrets.token_urlsafe(16))
    password_hasher.verify(plain_password, _dummy_password_hash)


def create_token(
    *,
    subject: str,
    tenant_id: str,
    role: str,
    token_type: str,
    expires_delta: timedelta,
    jti: uuid.UUID | None = None,
) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": subject,
        "tenant_id": tenant_id,
        "role": role,
        "type": token_type,
        "jti": str(jti or uuid.uuid4()),
        "iat": int(now.timestamp()),
        "exp": int((now + expires_delta).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def create_access_token(*, user_id: uuid.UUID, tenant_id: uuid.UUID, role: str) -> str:
    settings = get_settings()
    return create_token(
        subject=str(user_id),
        tenant_id=str(tenant_id),
        role=role,
        token_type="access",
        expires_delta=timedelta(minutes=settings.jwt_access_token_expire_minutes),
    )


def refresh_token_lifetime() -> timedelta:
    return timedelta(days=get_settings().jwt_refresh_token_expire_days)


def create_refresh_token(
    *, user_id: uuid.UUID, tenant_id: uuid.UUID, role: str, jti: uuid.UUID
) -> str:
    """Encode a refresh token. ``jti`` must be the id of its RefreshToken row."""
    return create_token(
        subject=str(user_id),
        tenant_id=str(tenant_id),
        role=role,
        token_type="refresh",
        expires_delta=refresh_token_lifetime(),
        jti=jti,
    )


INVOICE_DOWNLOAD_TOKEN_TYPE = "invoice_download"
INVOICE_DOWNLOAD_TOKEN_TTL = timedelta(minutes=5)


def create_invoice_download_token(
    *, user_id: uuid.UUID, tenant_id: uuid.UUID, role: str, invoice_id: uuid.UUID
) -> str:
    """Short-lived token for opening one invoice PDF in a browser, where the app cannot
    attach an Authorization header. Scoped to a single invoice."""
    settings = get_settings()
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "tenant_id": str(tenant_id),
        "role": role,
        "type": INVOICE_DOWNLOAD_TOKEN_TYPE,
        "invoice_id": str(invoice_id),
        "jti": str(uuid.uuid4()),
        "iat": int(now.timestamp()),
        "exp": int((now + INVOICE_DOWNLOAD_TOKEN_TTL).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    return jwt.decode(
        token,
        settings.jwt_secret_key,
        algorithms=[settings.jwt_algorithm],
    )


def _get_fernet() -> Fernet:
    settings = get_settings()
    return Fernet(settings.secrets_encryption_key.encode("utf-8"))


def encrypt_secret(plaintext: str) -> str:
    return _get_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str) -> str:
    try:
        return _get_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Failed to decrypt stored secret") from exc


def generate_device_token() -> tuple[str, str]:
    """Return (raw_token, sha256_hex_digest). Raw token is shown once at provisioning."""
    raw = f"gwa_agent_{secrets.token_urlsafe(48)}"
    return raw, hash_device_token(raw)


def hash_device_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
