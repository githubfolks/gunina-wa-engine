from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "gunina-wa-engine"
    app_env: str = "development"
    app_debug: bool = False
    api_v1_prefix: str = "/api/v1"
    log_level: str = "INFO"

    # Native PostgreSQL (host OS)
    database_url: str = Field(..., min_length=1)
    test_database_url: str | None = None

    # Redis for ARQ async workers
    redis_url: str = "redis://localhost:6379/0"

    # Security
    jwt_secret_key: str = Field(..., min_length=32)
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 30
    jwt_refresh_token_expire_days: int = 7
    secrets_encryption_key: str = Field(..., min_length=32)

    # Vector & operational defaults
    embedding_dimension: int = 768
    default_stale_sync_threshold_minutes: int = 5
    # Country code prefixed to 10-digit local numbers (Tally ledgers rarely store it)
    default_phone_country_code: str = Field(default="91", pattern=r"^\d{1,3}$")

    # Policy answers are only sent when the best match is at least this close (cosine
    # distance, 0 = identical). Tune per embedding model; looser risks off-topic answers.
    policy_max_cosine_distance: float = Field(default=0.35, gt=0.0, lt=2.0)
    # Below this AI confidence an order is neither drafted nor confirmed.
    ai_min_confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    # An unconfirmed draft older than this is discarded instead of being confirmed.
    draft_expiry_hours: int = Field(default=24, ge=1)
    # Processing runs per inbound message before it is marked failed and the customer told.
    max_event_attempts: int = Field(default=5, ge=1)

    # Webhook events stuck in queued/ready_for_ai longer than this are re-enqueued
    stuck_webhook_event_minutes: int = 5

    # Meta WhatsApp Cloud API (configurable, never hardcoded)
    meta_graph_api_base_url: str = "https://graph.facebook.com"
    meta_graph_api_version: str = "v22.0"
    meta_http_timeout_seconds: float = 15.0

    # Media storage (local adapter for dev; S3/R2 adapter in prod)
    media_storage_backend: str = "local"
    media_local_dir: str = "./storage/media"

    # Layer 2 AI Providers (all configurable; keys from env, never hardcoded)
    sarvam_api_base_url: str = "https://api.sarvam.ai"
    sarvam_api_key: str | None = None
    sarvam_stt_model: str = "saaras:v4"
    sarvam_stt_mode: str = "codemix"

    gemini_api_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_api_key: str | None = None
    gemini_llm_model: str = "gemini-2.5-flash"
    gemini_embedding_model: str = "gemini-embedding-001"
    ai_http_timeout_seconds: float = 30.0

    # Operational Hardening & Telemetry
    stale_agent_alert_minutes: int = 15
    rate_limit_enabled: bool = True
    rate_limit_auth_per_minute: int = 30
    rate_limit_webhook_per_minute: int = 120
    # "redis" shares limits across API processes (use in production); "memory" is per process.
    rate_limit_backend: Literal["memory", "redis"] = "memory"
    # Reverse proxies / load balancers allowed to set X-Forwarded-For (IPs or CIDRs).
    trusted_proxies: list[str] = Field(default_factory=list)

    # Media / push / list limits
    media_max_download_bytes: int = 25 * 1024 * 1024
    expo_push_url: str = "https://exp.host/--/api/v2/push/send"
    # Error tracking (Sentry). Empty = off.
    sentry_dsn: str | None = None
    sentry_traces_sample_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    push_enabled: bool = True
    max_device_tokens_per_user: int = 10


@lru_cache
def get_settings() -> Settings:
    return Settings()
