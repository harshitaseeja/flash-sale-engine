"""The HTTP edge's abuse controls (ADR-0016): named rate-limit rules, client IP, fail-open, and a
per-process concurrency shedder. Overload is always answered `429 Retry-After`, never a 5xx.

Used by the API process roles' HTTP adapters; imports no bounded context.
"""

import hashlib
import logging
import math
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass, field
from typing import Any

import redis.exceptions
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from flashsale.edge.ratelimit import Limit, RateLimiter

log = logging.getLogger("flashsale.edge")

# ADR-0016 section 2: identity first; the IP rule is a generous floor (shared mobile IPs).
DEFAULT_RULES: dict[str, Limit] = {
    "join_ip": Limit(rate=300, period_s=60, burst=100),
    "join_buyer": Limit(rate=20, period_s=60, burst=10),
    "admit_buyer": Limit(rate=30, period_s=60, burst=10),
    "checkout_ip": Limit(rate=300, period_s=60, burst=100),
    "checkout_buyer": Limit(rate=10, period_s=60, burst=5),
}


# Errors meaning "a dependency is unreachable", not "our code is wrong" (decision log D-030).
# Each app adds its own drivers' errors (checkout-api: SQLAlchemy's), so the edge never imports
# Postgres code into admission-api (ADR-0005 rule 3; the import contract caught this).
DEPENDENCY_ERRORS: tuple[type[Exception], ...] = (
    ConnectionError,
    TimeoutError,
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
)


class RateLimited(Exception):
    def __init__(self, rule: str, retry_after_s: float) -> None:
        super().__init__(f"{rule}: retry after {retry_after_s:.2f}s")
        self.rule, self.retry_after_s = rule, retry_after_s


def fingerprint(secret_ish: str) -> str:
    """Key a limit by a token without storing the token itself."""
    return hashlib.sha256(secret_ish.encode()).hexdigest()[:24]


@dataclass
class Guard:
    limiter: RateLimiter | None
    rules: dict[str, Limit] = field(default_factory=lambda: dict(DEFAULT_RULES))
    trusted_proxy_hops: int = 0
    enabled: bool = True

    def client_ip(self, request: Request) -> str:
        """The address the outermost *trusted* proxy saw (decision log D-039).

        Every proxy appends the address it received the request from to X-Forwarded-For, so
        only the last `trusted_proxy_hops` entries were written by proxies we run; anything to
        their left is whatever the client claimed. The left-most entry is therefore forgeable,
        and reading it let any client choose its own IP. Behind a CDN plus a load balancer,
        hops = 2. With 0, the socket's peer is the client. This holds only if the origin can't
        be reached around the proxies (restrict it to the CDN's addresses).
        """
        socket_ip = request.client.host if request.client else "unknown"
        if self.trusted_proxy_hops <= 0:
            return socket_ip
        chain = [a.strip() for a in request.headers.get("x-forwarded-for", "").split(",")]
        chain = [a for a in chain if a]
        if not chain:
            return socket_ip
        # Fewer entries than trusted hops: the request skipped a proxy; take the furthest seen.
        return (
            chain[-self.trusted_proxy_hops] if len(chain) >= self.trusted_proxy_hops else chain[0]
        )

    async def limit(self, rule: str, subject: str) -> None:
        if not self.enabled or self.limiter is None:
            return
        try:
            decision = await self.limiter.check(f"{rule}:{subject}", self.rules[rule])
        except Exception:  # fail OPEN: a limiter outage must not become an outage (ADR-0016 s4)
            log.warning("rate limiter unavailable; allowing %s", rule, exc_info=True)
            return
        if not decision.allowed:
            raise RateLimited(rule, decision.retry_after_s)


def install(
    app: FastAPI,
    max_in_flight: int = 0,
    dependency_errors: tuple[type[Exception], ...] = DEPENDENCY_ERRORS,
) -> None:
    """429 handler for RateLimited, plus (if max_in_flight > 0) the concurrency shedder."""

    async def limited(_: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, RateLimited)
        retry = max(1, math.ceil(exc.retry_after_s))
        return JSONResponse(
            {"error": "rate_limited", "rule": exc.rule, "retry_after_s": exc.retry_after_s},
            429,
            {"Retry-After": str(retry)},
        )

    app.add_exception_handler(RateLimited, limited)

    async def unavailable(_: Request, exc: Exception) -> JSONResponse:
        # A dependency (Postgres, Redis, PgBouncer) is down or restarting: say so honestly, and
        # tell clients when to retry. Overload is 429; an outage is 503; a bug stays a 500.
        log.warning("dependency unavailable: %r", exc)
        return JSONResponse({"error": "temporarily_unavailable"}, 503, {"Retry-After": "2"})

    for exc_type in dependency_errors:
        app.add_exception_handler(exc_type, unavailable)
    if max_in_flight > 0:
        app.add_middleware(ConcurrencyShedder, max_in_flight=max_in_flight)


type Scope = MutableMapping[str, Any]
type Message = MutableMapping[str, Any]
type Receive = Callable[[], Awaitable[Message]]
type Send = Callable[[Message], Awaitable[None]]
type ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class ConcurrencyShedder:
    """Stripe's concurrent-requests limiter, per process: beyond `max_in_flight` requests in
    progress, answer new ones 429 immediately instead of queueing them behind slow work."""

    def __init__(self, app: ASGIApp, max_in_flight: int) -> None:
        self.app = app
        self.max_in_flight = max_in_flight
        self.in_flight = 0
        self.shed = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self.in_flight >= self.max_in_flight:
            self.shed += 1
            response = JSONResponse({"error": "overloaded"}, 429, {"Retry-After": "1"})
            await response(scope, receive, send)
            return
        self.in_flight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.in_flight -= 1
