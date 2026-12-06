"""M5: a bot against the waiting room. In process (the composed admission-api over ASGI), real
Redis, real proof-of-work, real rate limits. Usage: uv run python loadtest/m5_bots.py"""

import asyncio
import json
import statistics
import sys
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx

from flashsale.admission.adapters.redis_client import make_redis
from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.ports import DropSettings
from flashsale.admission.domain.pow import solve, subject_of
from flashsale.entrypoints import admission_api
from flashsale.entrypoints.settings import Settings
from flashsale.shared.signed import sign

REDIS = "redis://localhost:6379/0"
SECRET = b"m" * 32
HUMANS, BOT_WINDOW_S, BOT_IPS = 300, 20.0, 5


async def scenario(name: str, bits: int, limits: bool) -> dict[str, object]:
    redis = make_redis(REDIS)
    await redis.flushdb()
    merchant, drop = uuid4(), uuid4()
    store = RedisQueueStore(redis)
    await store.register_merchant(merchant, SECRET)
    starts = int((datetime.now(UTC) + timedelta(hours=1)).timestamp() * 1000)
    await store.open_drop(DropSettings(drop, merchant, starts, 100, 1, 50, False, bits))
    app = admission_api.create_app(
        Settings(redis_url=REDIS, trust_forwarded_for=True, rate_limits_enabled=limits)
    )
    exp = int(time.time()) + 600  # buyer tokens may live at most 15 min (ADR-0013)

    def token(ref: str) -> str:
        return sign({"m": str(merchant), "b": ref, "exp": exp}, SECRET)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://a") as a:
        seed_at, seed = 0.0, ""

        async def join(ref: str, ip: str) -> int:
            nonlocal seed_at, seed
            if (
                time.perf_counter() - seed_at > 30
            ):  # seeds rotate each minute: refresh, as clients do
                seed = (await a.get(f"/a/drops/{drop}/challenge")).json()["seed"]
                seed_at = time.perf_counter()
            t = token(ref)
            started = time.perf_counter()
            nonce = solve(seed, subject_of(t), bits)
            solve_s.append(time.perf_counter() - started)
            r = await a.post(
                f"/a/drops/{drop}/join",
                json={"buyer_token": t, "pow_nonce": nonce},
                headers={"X-Forwarded-For": ip},
            )
            return r.status_code

        solve_s: list[float] = []
        human_codes = [await join(f"human-{i}", f"198.51.100.{i % 250}-{i}") for i in range(HUMANS)]
        human_solve = list(solve_s)

        bot_codes: list[int] = []
        deadline = time.perf_counter() + BOT_WINDOW_S
        i = 0
        while time.perf_counter() < deadline:
            bot_codes.append(await join(f"bot-{i}", f"203.0.113.{i % BOT_IPS}"))
            i += 1
    await redis.aclose()
    humans_in = human_codes.count(202)
    bots_in = bot_codes.count(202)
    return {
        "scenario": name,
        "pow_bits": bits,
        "rate_limits": limits,
        "humans_joined": humans_in,
        "bot_attempts": len(bot_codes),
        "bot_joined": bots_in,
        "bot_429": bot_codes.count(429),
        "bot_403": bot_codes.count(403),
        "humans_403": human_codes.count(403),
        "bot_share_of_queue": round(bots_in / max(1, bots_in + humans_in), 3),
        "human_solve_ms_mean": round(statistics.mean(human_solve) * 1000, 1),
        "human_solve_ms_p95": round(sorted(human_solve)[int(0.95 * len(human_solve))] * 1000, 1),
    }


async def main() -> None:
    plan = [
        ("S0", 0, False),
        ("S1", 0, True),
        ("S2", 16, True),
        ("S2b", 18, True),
        ("S3", 20, True),
    ]
    only = sys.argv[1:] or [p[0] for p in plan]
    for name, bits, limits in plan:
        if name in only:
            print(json.dumps(await scenario(name, bits, limits)), flush=True)


asyncio.run(main())
