"""The shared shape of every background process role: run a pass, wait, repeat, until SIGINT or
SIGTERM. A failing pass is logged and the loop carries on: backstops must not die on one error."""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable

from prometheus_client import Counter, Histogram, start_http_server

from flashsale.edge.observability import watch_loop_lag

log = logging.getLogger("flashsale.loop")


PASSES = Counter("flashsale_role_passes_total", "Background passes run", ["process"])
PASS_FAILURES = Counter("flashsale_role_pass_failures_total", "Passes that raised", ["process"])
PASS_SECONDS = Histogram("flashsale_role_pass_seconds", "Duration of one pass", ["process"])


async def run_forever(
    name: str,
    one_pass: Callable[[], Awaitable[object]],
    interval_s: float,
    metrics_port: int = 0,
) -> None:
    """Also serves /metrics on `metrics_port` (if > 0) and watches event-loop lag (ADR-0018)."""
    if metrics_port:
        start_http_server(metrics_port)
    lag = asyncio.create_task(watch_loop_lag(name))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("%s started (every %.2fs)", name, interval_s)
    while not stop.is_set():
        try:
            with PASS_SECONDS.labels(name).time():
                await one_pass()
            PASSES.labels(name).inc()
        except Exception:
            PASS_FAILURES.labels(name).inc()
            log.exception("%s pass failed", name)
        with contextlib.suppress(TimeoutError):  # the timeout is the wait between passes
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
    lag.cancel()
    log.info("%s stopped", name)
