"""Observability for every process role (ADR-0018): JSON logs, Prometheus metrics, loop lag.

API roles (multi-worker uvicorn) use prometheus_client's multiprocess mode when
PROMETHEUS_MULTIPROC_DIR is set, so one scrape of /metrics sees every worker. Background roles
(sweeper, relay, ticker) are single processes and serve metrics on their own port.
"""

import asyncio
import logging
import os
import sys
import time
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

import structlog
from fastapi import FastAPI, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)

REQUEST_SECONDS = Histogram(
    "flashsale_http_request_seconds",
    "HTTP request latency by route",
    ["process", "method", "route", "status"],
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.5, 1, 2.5, 5, 10),
)
LOOP_LAG = Gauge(
    "flashsale_event_loop_lag_seconds",
    "How late a 100 ms timer fired",
    ["process"],
    multiprocess_mode="max",
)
BLOCKED = Counter(
    "flashsale_event_loop_blocked_total", "Timer fired over 100 ms late (loop blocked)", ["process"]
)


def setup_logging(process: str, level: int = logging.INFO) -> None:
    """One JSON object per line; ids go in fields, not in the message (ADR-0018 section 2)."""
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
    )
    structlog.contextvars.bind_contextvars(process=process)
    # Route stdlib loggers (ours, uvicorn's) through the same JSON renderer.
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            processor=structlog.processors.JSONRenderer(),
            foreign_pre_chain=[
                structlog.processors.add_log_level,
                structlog.processors.TimeStamper(fmt="iso", utc=True),
            ],
        )
    )
    root = logging.getLogger()
    root.handlers = [handler]


async def watch_loop_lag(process: str, interval_s: float = 0.1) -> None:
    """Runs forever: the gap between when a timer should fire and when it does."""
    while True:
        start = time.perf_counter()
        await asyncio.sleep(interval_s)
        lag = time.perf_counter() - start - interval_s
        LOOP_LAG.labels(process).set(max(0.0, lag))
        if lag > 0.1:
            BLOCKED.labels(process).inc()


type Scope = MutableMapping[str, Any]
type Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
type Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


class MetricsMiddleware:
    """Latency histogram per route template (not raw path: bounded label cardinality)."""

    def __init__(
        self, app: Callable[[Scope, Receive, Send], Awaitable[None]], process: str
    ) -> None:
        self.app = app
        self.process = process

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") == "/metrics":
            await self.app(scope, receive, send)
            return
        status = {"code": 500}
        start = time.perf_counter()

        async def capture(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            route = scope.get("route")
            template = getattr(route, "path", None) or "unmatched"
            REQUEST_SECONDS.labels(
                self.process, scope.get("method", "?"), template, str(status["code"])
            ).observe(time.perf_counter() - start)


def metrics_response() -> Response:
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
        data = generate_latest(registry)
    else:
        data = generate_latest()
    return Response(data, media_type=CONTENT_TYPE_LATEST)


def instrument(app: FastAPI, process: str) -> None:
    """Metrics middleware and /metrics for an API process. Start `watch_loop_lag` from the
    app's lifespan (FastAPI ignores on_event handlers when a lifespan is given)."""
    app.add_middleware(MetricsMiddleware, process=process)
    app.add_api_route("/metrics", metrics_response, include_in_schema=False)
