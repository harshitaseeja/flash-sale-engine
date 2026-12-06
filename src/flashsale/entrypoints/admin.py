"""Operator commands (local CLI, no HTTP admin surface: smaller attack surface; whoever runs it
already has Redis credentials).

  uv run python -m flashsale.entrypoints.admin abort      # pause admission for every drop
  uv run python -m flashsale.entrypoints.admin resume
  uv run python -m flashsale.entrypoints.admin status
"""

import asyncio
import sys

from flashsale.admission.adapters.redis_client import make_redis
from flashsale.admission.adapters.redis_store import RedisQueueStore
from flashsale.admission.application.facade import AdmissionFacade
from flashsale.entrypoints.settings import Settings
from flashsale.shared.clock import SystemClock


async def main(command: str) -> int:
    settings = Settings()
    redis = make_redis(settings.redis_url, 2)
    admission = AdmissionFacade(
        RedisQueueStore(redis), SystemClock(), settings.platform_secret_bytes
    )
    try:
        if command == "abort":
            await admission.abort_all(True)
        elif command == "resume":
            await admission.abort_all(False)
        elif command != "status":
            print(__doc__)
            return 2
        print(
            "ABORTED: admission paused for every drop" if await admission.aborted() else "running"
        )
        return 0
    finally:
        await redis.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "status")))
