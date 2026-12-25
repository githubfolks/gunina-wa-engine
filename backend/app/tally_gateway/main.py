"""The gateway's web app: ``uvicorn app.tally_gateway.main:app``.

Each route is one client's TallyPrime: the agent posts to ``/tally/<route>`` with
``Authorization: Bearer <token>``; the gateway checks the token (only its SHA-256 is
configured), checks the request against the policy and forwards it to that client's tunnel.

Configure with ``TALLY_GATEWAY_ROUTES``, a JSON object::

    {"sharma-traders": {"upstream": "https://tally-sharma.example-tunnel.net",
                        "token_sha256": "<sha256 hex of the agent's TALLY_GATEWAY_TOKEN>",
                        "upstream_headers": {"CF-Access-Client-Id": "..."}}}

``upstream_headers`` (optional) are added to forwarded requests, for tunnels that
authenticate their callers. Run it behind TLS (Caddy); it never logs request bodies.
"""

import hashlib
import hmac
import logging
import re
from functools import lru_cache

import httpx
from fastapi import FastAPI, Request, Response
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.tally_gateway.policy import MAX_REQUEST_BYTES, Refused, check_request

logger = logging.getLogger("tally_gateway")
_ROUTE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_SHA256_HEX = r"^[0-9a-f]{64}$"


class GatewayRoute(BaseModel):
    upstream: str = Field(..., pattern=r"^https?://")
    token_sha256: str = Field(..., pattern=_SHA256_HEX)
    upstream_headers: dict[str, str] = Field(default_factory=dict)


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TALLY_GATEWAY_", extra="ignore")

    routes: dict[str, GatewayRoute] = Field(default_factory=dict)
    timeout_seconds: float = 60.0


@lru_cache
def get_gateway_settings() -> GatewaySettings:
    settings = GatewaySettings()
    for name in settings.routes:
        if not _ROUTE.match(name):
            raise ValueError(f"Invalid gateway route name: {name!r}")
    return settings


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _authorized(request: Request, route: GatewayRoute) -> bool:
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return False
    return hmac.compare_digest(hash_token(token.strip()), route.token_sha256)


def create_app(
    settings: GatewaySettings | None = None, http_client: httpx.AsyncClient | None = None
) -> FastAPI:
    if not logger.handlers:  # uvicorn configures only its own loggers
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    app = FastAPI(title="Gunina Tally gateway", docs_url=None, redoc_url=None,
                  openapi_url=None)

    def current() -> GatewaySettings:
        return settings or get_gateway_settings()

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/tally/{route_name}")
    async def forward(route_name: str, request: Request) -> Response:
        route = current().routes.get(route_name)
        # Same answer for an unknown route and a wrong token: nothing to probe.
        if route is None or not _authorized(request, route):
            logger.warning("Refused unauthenticated request for route %r", route_name[:64])
            return Response("Unauthorized", status_code=401, media_type="text/plain")
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > MAX_REQUEST_BYTES:
            return Response("Request too large", status_code=413, media_type="text/plain")
        body = await request.body()
        try:
            kind = check_request(body)
        except Refused as exc:
            logger.warning("Refused request on route %s: %s", route_name, exc)
            return Response(f"Refused by the Tally gateway: {exc}", status_code=403,
                            media_type="text/plain")

        headers = {"Content-Type": "application/xml", **route.upstream_headers}
        try:
            if http_client is not None:
                upstream = await http_client.post(route.upstream, content=body, headers=headers,
                                                  timeout=current().timeout_seconds)
            else:
                async with httpx.AsyncClient(timeout=current().timeout_seconds) as client:
                    upstream = await client.post(route.upstream, content=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Tally unreachable on route %s: %s", route_name, type(exc).__name__)
            return Response("TallyPrime unreachable through the tunnel", status_code=502,
                            media_type="text/plain")
        logger.info("Forwarded %s on route %s: HTTP %s", kind, route_name, upstream.status_code)
        return Response(upstream.content, status_code=upstream.status_code,
                        media_type=upstream.headers.get("content-type", "text/xml"))

    return app


app = create_app()
