import ipaddress
import logging
import time
from collections import defaultdict, deque
from functools import lru_cache
from typing import Protocol

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class RateLimiter(Protocol):
    async def hit(self, key: str, *, max_requests: int, window_seconds: int) -> bool:
        """Record one request for ``key``; return False if it exceeds the limit."""
        ...


class SlidingWindowRateLimiter:
    """In-memory per-key sliding window. Per process only: use the Redis limiter when
    running more than one API worker. Idle keys are pruned so memory stays bounded."""

    def __init__(self, *, max_keys: int = 50_000, prune_every: int = 1_000) -> None:
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._max_keys = max_keys
        self._prune_every = prune_every
        self._calls = 0

    def allow(self, key: str, *, max_requests: int, window_seconds: float = 60.0) -> bool:
        now = time.monotonic()
        self._calls += 1
        if self._calls % self._prune_every == 0 or len(self._buckets) > self._max_keys:
            self._prune(now, window_seconds)

        cutoff = now - window_seconds
        bucket = self._buckets[key]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= max_requests:
            return False
        bucket.append(now)
        return True

    async def hit(self, key: str, *, max_requests: int, window_seconds: int) -> bool:
        return self.allow(key, max_requests=max_requests, window_seconds=float(window_seconds))

    def _prune(self, now: float, window_seconds: float) -> None:
        cutoff = now - window_seconds
        for key in [k for k, b in self._buckets.items() if not b or b[-1] <= cutoff]:
            del self._buckets[key]
        # Still over the cap (e.g. a flood of distinct IPs): drop the least recently used.
        overflow = len(self._buckets) - self._max_keys
        if overflow > 0:
            oldest = sorted(self._buckets, key=lambda k: self._buckets[k][-1])[:overflow]
            for key in oldest:
                del self._buckets[key]

    def key_count(self) -> int:
        return len(self._buckets)

    def reset(self) -> None:
        self._buckets.clear()
        self._calls = 0


class RedisRateLimiter:
    """Fixed-window counter in Redis, shared by every API process.

    Fails open: if Redis is unreachable the request is allowed (and logged), so a cache
    outage can't lock everyone out of login.
    """

    def __init__(self, redis: Redis, *, prefix: str = "ratelimit") -> None:
        self._redis = redis
        self._prefix = prefix

    async def hit(self, key: str, *, max_requests: int, window_seconds: int) -> bool:
        window = int(time.time() // window_seconds)
        redis_key = f"{self._prefix}:{key}:{window}"
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(redis_key)
                pipe.expire(redis_key, window_seconds + 1)
                count, _ = await pipe.execute()
        except (RedisError, OSError) as exc:
            logger.warning("Rate limiter unavailable, allowing request: %s", exc)
            return True
        return int(count) <= max_requests


rate_limiter = SlidingWindowRateLimiter()


@lru_cache
def get_rate_limiter() -> RateLimiter:
    settings = get_settings()
    if settings.rate_limit_backend == "redis":
        return RedisRateLimiter(Redis.from_url(settings.redis_url, socket_timeout=0.5))
    return rate_limiter


def _parse_networks(
    entries: list[str],
) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    return [ipaddress.ip_network(e.strip(), strict=False) for e in entries if e.strip()]


def client_ip(request: Request, trusted_proxies: list[str]) -> str:
    """The real client address. ``X-Forwarded-For`` is only honoured when the direct peer
    is a trusted proxy (otherwise any client could spoof it to dodge rate limits); the
    client is the right-most address in the chain that is not itself a trusted proxy."""
    peer = request.client.host if request.client else "unknown"
    networks = _parse_networks(trusted_proxies)

    def _trusted(addr: str) -> bool:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        return any(ip in net for net in networks)

    if not networks or not _trusted(peer):
        return peer
    forwarded = request.headers.get("x-forwarded-for", "")
    for hop in reversed([h.strip() for h in forwarded.split(",") if h.strip()]):
        if not _trusted(hop):
            return hop
    return peer


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        settings = get_settings()
        if not settings.rate_limit_enabled:
            return await call_next(request)

        path = request.url.path
        limit: int | None = None
        scope = ""
        if path.endswith(("/auth/login", "/auth/refresh", "/auth/logout")):
            limit = settings.rate_limit_auth_per_minute
            scope = "auth"
        elif "/webhooks/whatsapp/" in path and request.method == "POST":
            limit = settings.rate_limit_webhook_per_minute
            scope = "webhook"

        if limit is not None:
            ip = client_ip(request, settings.trusted_proxies)
            allowed = await get_rate_limiter().hit(
                f"{scope}:{ip}:{path}", max_requests=limit, window_seconds=60
            )
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded. Please retry shortly."},
                    headers={"Retry-After": "60"},
                )

        return await call_next(request)
