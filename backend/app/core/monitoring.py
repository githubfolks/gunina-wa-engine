"""Optional error tracking. Off unless SENTRY_DSN is set."""

import logging
from typing import Any

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)
_initialised = False


def sentry_options(settings: Settings, component: str) -> dict[str, Any]:
    return {
        "dsn": settings.sentry_dsn,
        "environment": settings.app_env,
        "server_name": component,
        "traces_sample_rate": settings.sentry_traces_sample_rate,
        # Customer phone numbers, order contents and tokens must not leave our servers:
        # no bodies (orders, webhooks), no query strings (signed invoice links carry
        # ?token=), no headers or cookies (bearer / agent tokens), no local variables.
        "data_collection": {
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "off"}},
            "http_bodies": [],
            "url_query_params": {"mode": "off"},
            "database_query_data": False,
            "queues": False,
            "stack_frame_variables": False,
        },
        "max_request_body_size": "never",
    }


def init_monitoring(component: str) -> bool:
    """Start Sentry for the API or worker. Returns True when enabled."""
    global _initialised
    settings = get_settings()
    if _initialised or not settings.sentry_dsn:
        return _initialised
    import sentry_sdk

    sentry_sdk.init(**sentry_options(settings, component))
    _initialised = True
    logger.info("Error tracking enabled", extra={"extra_data": {"component": component}})
    return True
