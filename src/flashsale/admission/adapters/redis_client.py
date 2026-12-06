"""How Admission connects to Redis.

redis-py's default pool raises `MaxConnectionsError` the moment every connection is busy. Under
a burst of joins that's a 500 for the buyer. A blocking pool instead waits (up to `timeout`) for
a free connection: bounded concurrency at the shared resource, like PgBouncer for Postgres.
Found by M3's join-racing-shuffle test (decision log D-017).
"""

from redis.asyncio import BlockingConnectionPool, Redis


def make_redis(url: str, max_connections: int = 50, timeout_s: float = 2.0) -> Redis:
    pool = BlockingConnectionPool.from_url(
        url, max_connections=max_connections, timeout=timeout_s, decode_responses=True
    )
    return Redis(connection_pool=pool)
