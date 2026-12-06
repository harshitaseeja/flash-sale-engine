"""Create a merchant and a scheduled drop through checkout-api, wait until the outbox relay has
opened it in Inventory and Admission, then print what k6 needs as JSON.

Usage: uv run python loadtest/m3_setup.py UNITS RATE STARTS_IN_S [MAX_PER_ORDER]
"""

import json
import sys
import time
from datetime import UTC, datetime, timedelta

import httpx

C, A = "http://localhost:8000", "http://localhost:8001"


def main() -> None:
    units, rate, starts_in = int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])
    per_order = int(sys.argv[4]) if len(sys.argv) > 4 else 1
    x_min = int(sys.argv[5]) if len(sys.argv) > 5 else 5
    y_min = int(sys.argv[6]) if len(sys.argv) > 6 else 5
    # Load tests turn proof-of-work off: k6 solving puzzles would measure k6 (M5 measured PoW).
    pow_bits = int(sys.argv[7]) if len(sys.argv) > 7 else 0
    m = httpx.post(f"{C}/merchants", json={"name": "loadtest"}).raise_for_status().json()
    key = {"X-Merchant-Key": m["api_key"]}
    starts = datetime.now(UTC) + timedelta(seconds=starts_in)
    d = (
        httpx.post(
            f"{C}/merchant/drops",
            headers=key,
            json={
                "name": "loadtest",
                "total_units": units,
                "starts_at": starts.isoformat(),
                "unit_price_minor": 999_00,
                "release_rate_per_s": rate,
                "max_units_per_order": per_order,
                "details_minutes": x_min,
                "payment_minutes": y_min,
                "pow_bits": pow_bits,
            },
        )
        .raise_for_status()
        .json()["drop_id"]
    )
    httpx.post(f"{C}/merchant/drops/{d}/schedule", headers=key).raise_for_status()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:  # the relay delivers within ~0.2 s
        if (
            httpx.get(f"{C}/drops/{d}/stock").status_code == 200
            and httpx.get(f"{A}/a/drops/{d}/serving").status_code == 200
        ):
            break
        time.sleep(0.1)
    else:
        sys.exit("drop never opened: is the outbox-relay running?")
    print(
        json.dumps(
            {
                "drop_id": d,
                "merchant_id": m["merchant_id"],
                "secret": m["buyer_token_secret"],
                "starts_at_ms": int(starts.timestamp() * 1000),
            }
        )
    )


if __name__ == "__main__":
    main()
