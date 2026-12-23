import time
from collections import defaultdict, deque

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from app.core.config import get_settings


class SlidingWindowRateLimiter:
    """In-memory per-IP sliding window rate limiter for auth & webhook endpoints."""

    def __init__(self) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, *, max_requests: int, window_seconds: float = 60.0) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        bucket = self._buckets[key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= max_requests:
            return False
        bucket.append(now)
        return True

    def reset(self) -> None:
        self._buckets.clear()


rate_limiter = SlidingWindowRateLimiter()


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        settings = get_settings()
        if not settings.rate_limit_enabled:
            return await call_next(request)

        path = request.url.path
        client_ip = request.client.host if request.client else "unknown"

        limit: int | None = None
        scope = ""
        if path.endswith("/auth/login") or path.endswith("/auth/refresh"):
            limit = settings.rate_limit_auth_per_minute
            scope = "auth"
        elif "/webhooks/whatsapp/" in path and request.method == "POST":
            limit = settings.rate_limit_webhook_per_minute
            scope = "webhook"

        if limit is not None:
            bucket_key = f"{scope}:{client_ip}:{path}"
            if not rate_limiter.allow(bucket_key, max_requests=limit, window_seconds=60.0):
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Please retry shortly."},
                    headers={"Retry-After": "60"},
                )

        return await call_next(request)
