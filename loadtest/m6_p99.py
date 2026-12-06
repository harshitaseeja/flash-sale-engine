"""Server-side p50/p99 per route from a process's Prometheus histogram (ADR-0018).
Usage: uv run python loadtest/m6_p99.py http://localhost:8000/metrics [route-substring...]

Percentiles come from cumulative buckets, so each is reported as the bucket's upper bound:
"p99 <= 25 ms" means 99% of requests finished within 25 ms.
"""

import json
import re
import sys
from collections import defaultdict

import httpx

# Label values can contain braces (route templates like /a/drops/{drop_id}/join), so match the
# label set as a run of quoted values, not "up to the first }". The first version did the latter
# and silently dropped every route with a path parameter.
LINE = re.compile(
    r'flashsale_http_request_seconds_bucket\{(?P<labels>(?:[^"}]|"[^"]*")*)\} (?P<v>[0-9.e+]+)'
)


def main(url: str, filters: list[str]) -> None:
    buckets: dict[tuple[str, str], dict[float, float]] = defaultdict(lambda: defaultdict(float))
    for m in LINE.finditer(httpx.get(url).text):
        labels = dict(re.findall(r'(\w+)="([^"]*)"', m["labels"]))
        route, method, le = labels["route"], labels["method"], labels["le"]
        if filters and not any(f in route for f in filters):
            continue
        bound = float("inf") if le == "+Inf" else float(le)
        buckets[(method, route)][bound] += float(m["v"])  # summed over status and processes
    out = {}
    for (method, route), b in sorted(buckets.items()):
        bounds = sorted(b)
        total = b[float("inf")]
        if total == 0:
            continue

        def pct(
            q: float, bounds: list[float] = bounds, b: dict[float, float] = b, n: float = total
        ) -> float:
            return next(x for x in bounds if b[x] >= q * n)

        out[f"{method} {route}"] = {
            "count": int(total),
            "p50_le_ms": pct(0.5) * 1000,
            "p99_le_ms": pct(0.99) * 1000,
        }
    print(json.dumps(out, indent=1))


main(sys.argv[1], sys.argv[2:])
