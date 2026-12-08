"""M8 Q4 (docs/04-validation-plan.md §3.3): pre-queue joins/s per Redis core, k = 1..3 instances.

Drives RedisQueueStore.join (the production Lua script) directly from several OS processes, so the
measurement is Redis's ceiling, not the API's. Each instance holds its own drop, standing in for
one of TC-2's sub-queues. Usage: uv run python loadtest/m8_redis.py PORTS... (e.g. 6379 6380)
"""

import asyncio
import json
import multiprocessing as mp
import secrets
import sys
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from flashsale.admission.adapters.redis_client import make_redis
from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.ports import DropSettings

SECS, PROCS, CONC = 10.0, 6, 64


async def open_drops(ports: list[int]) -> list[str]:
    drops = []
    for port in ports:
        r = make_redis(f"redis://localhost:{port}/0")
        store = RedisQueueStore(r)
        drop, merchant = uuid4(), uuid4()
        starts = int((datetime.now(UTC) + timedelta(hours=1)).timestamp() * 1000)
        await store.register_merchant(merchant, b"m" * 32)
        await store.open_drop(DropSettings(drop, merchant, starts, 10, 1, 10, False, 0))
        await r.aclose()
        drops.append(str(drop))
    return drops


async def hammer(port: int, drop: str, deadline: float) -> int:
    # One pooled connection per concurrent caller: a smaller pool makes the client, not Redis,
    # the bottleneck (the first version used the default 50 for 64 callers and timed out).
    r = make_redis(f"redis://localhost:{port}/0", max_connections=CONC)
    store, d, done = RedisQueueStore(r), UUID(drop), 0

    async def one() -> None:
        nonlocal done
        while time.perf_counter() < deadline:
            await store.join(d, uuid4(), secrets.randbits(52))
            done += 1

    await asyncio.gather(*(one() for _ in range(CONC)))
    await r.aclose()
    return done


def worker(args: tuple[int, str, float, mp.Queue[int]]) -> None:
    port, drop, deadline, q = args
    q.put(asyncio.run(hammer(port, drop, deadline)))


def main(ports: list[int]) -> None:
    drops = asyncio.run(open_drops(ports))
    q: mp.Queue[int] = mp.Queue()
    start = time.perf_counter()
    deadline = start + SECS
    procs = [
        mp.Process(
            target=worker, args=((ports[i % len(ports)], drops[i % len(ports)], deadline, q),)
        )
        for i in range(PROCS)
    ]
    for p in procs:
        p.start()
    total = sum(q.get(timeout=SECS + 60) for _ in procs)  # never hang on a dead worker
    for p in procs:
        p.join()
    print(json.dumps({"k": len(ports), "joins": total, "joins_per_s": round(total / SECS)}))


if __name__ == "__main__":
    main([int(p) for p in sys.argv[1:]])
