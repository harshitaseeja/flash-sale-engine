"""/metrics reports per-route latency with route templates (bounded label cardinality)."""

from datetime import UTC, datetime

import httpx
import pytest

from flashsale.edge.observability import BLOCKED, LOOP_LAG, watch_loop_lag
from flashsale.entrypoints import admission_api
from flashsale.entrypoints.settings import Settings
from flashsale.shared.clock import FakeClock

pytestmark = pytest.mark.integration


async def test_metrics_report_route_templates_not_raw_paths(redis_url: str) -> None:
    app = admission_api.create_app(
        Settings(redis_url=redis_url), clock=FakeClock(datetime.now(UTC))
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://a") as c:
        await c.get("/a/drops/00000000-0000-0000-0000-000000000001/serving")  # 404: unknown drop
        body = (await c.get("/metrics")).text
    assert 'route="/a/drops/{drop_id}/serving"' in body
    assert "00000000-0000-0000-0000-000000000001" not in body  # ids never become labels
    assert 'status="404"' in body


async def test_loop_lag_watcher_notices_a_blocked_loop() -> None:
    import asyncio
    import time

    blocked_before = BLOCKED.labels("test")._value.get()  # type: ignore[attr-defined]
    task = asyncio.create_task(watch_loop_lag("test", interval_s=0.01))
    await asyncio.sleep(0.02)
    time.sleep(0.2)  # noqa: ASYNC251 - deliberately block the loop, like a sync call
    await asyncio.sleep(0.05)
    task.cancel()
    assert BLOCKED.labels("test")._value.get() == blocked_before + 1  # type: ignore[attr-defined]
    assert LOOP_LAG.labels("test")._value.get() < 0.1  # type: ignore[attr-defined]
