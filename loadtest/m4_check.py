"""After an M4 run: inventory audit, checkout reconciliation, reservation states, and the money
side from the mock gateway, for one drop. Usage: uv run python loadtest/m4_check.py DROP_ID"""

import asyncio
import collections
import json
import sys
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import create_async_engine

from flashsale.admission.adapters.redis_client import make_redis
from flashsale.entrypoints.settings import Settings
from flashsale.entrypoints.wiring import build_checkout
from flashsale.shared.clock import SystemClock


async def main(drop_id: UUID) -> None:
    s = Settings()
    engine = create_async_engine(s.database_url)
    redis = make_redis(s.redis_url)
    async with httpx.AsyncClient(base_url=s.payment_gateway_url) as gw:
        checkout = build_checkout(engine, s, redis, gw, SystemClock())
        audit = await checkout.inventory.audit(drop_id)
        reservations = await checkout.store.for_drop(drop_id)
        states = collections.Counter(r.state.value for r in reservations)
        reasons = collections.Counter(
            r.release_reason.value for r in reservations if r.release_reason
        )
        confirmed_units = sum(r.qty for r in reservations if r.state.value == "confirmed")
        open_obligations = sum(bool(r.obligations) for r in reservations)
        payments = (await gw.get("/v1/payments")).json()
        by_status = collections.Counter(p["status"] for p in payments)
        print(
            json.dumps(
                {
                    "inventory": {
                        "counters": vars(audit.counters),
                        "oversold_by": audit.oversold_by,
                        "problems": audit.problems,
                    },
                    "reconcile": await checkout.reconcile(drop_id),
                    "reservations": dict(states),
                    "release_reasons": dict(reasons),
                    "confirmed_units": confirmed_units,
                    "open_obligations": open_obligations,
                    "payments": dict(by_status),
                },
                indent=1,
            )
        )
    await redis.aclose()
    await engine.dispose()


asyncio.run(main(UUID(sys.argv[1])))
