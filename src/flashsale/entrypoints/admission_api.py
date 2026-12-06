"""The admission-api process role (ADR-0005, ADR-0014): the waiting room. Redis only.

It may import only `admission` and `shared` (an import-linter contract), so the busiest process
can't be dragged down by Postgres or Checkout code.

Run:  uv run uvicorn flashsale.entrypoints.admission_api:app --workers 4 --port 8001
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from flashsale.admission.adapters import http as admission_http
from flashsale.admission.adapters.redis_client import make_redis
from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.facade import AdmissionFacade
from flashsale.edge import guard as edge
from flashsale.edge.guard import Guard
from flashsale.edge.observability import instrument, watch_loop_lag
from flashsale.edge.ratelimit import RateLimiter
from flashsale.entrypoints.settings import Settings
from flashsale.shared.clock import Clock, SystemClock


def create_app(settings: Settings | None = None, clock: Clock | None = None) -> FastAPI:
    settings = settings or Settings()
    redis = make_redis(settings.redis_url, settings.redis_max_connections)
    facade = AdmissionFacade(
        RedisQueueStore(redis), clock or SystemClock(), settings.platform_secret_bytes
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        lag = asyncio.create_task(watch_loop_lag("admission-api"))
        yield
        lag.cancel()
        await redis.aclose()

    app = FastAPI(title="flashsale admission-api", lifespan=lifespan)
    guard = Guard(
        RateLimiter(redis),
        trust_forwarded_for=settings.trust_forwarded_for,
        enabled=settings.rate_limits_enabled,
    )
    edge.install(app, settings.admission_max_in_flight)
    instrument(app, "admission-api")
    admission_http.install(app, facade, guard)
    return app


def __getattr__(name: str) -> FastAPI:
    if name == "app":
        return create_app()
    raise AttributeError(name)
