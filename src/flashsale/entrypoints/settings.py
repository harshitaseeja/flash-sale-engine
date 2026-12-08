"""Settings shared by every process role. Imports no bounded context, so the admission-api can
use it without pulling in Postgres code (ADR-0005 rule 3)."""

from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_PLATFORM_SECRET = "dev-only-platform-secret-not-for-production-use-0000"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FLASHSALE_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://flashsale:flashsale@localhost:5432/flashsale"
    db_pool_size: int = 20
    # Ping each pooled connection before use? OFF for the API hot path (decision log D-036):
    # measured, it cut reserve throughput ~30x. A request on a dead connection after a DB
    # restart fails once, answers 503 Retry-After (D-030), and the client retries (idempotent).
    # Background roles keep pinging (low volume, cheap robustness).
    db_pool_pre_ping: bool = False
    # "sharded" (the M2 default, ADR-0012), "guarded" (one row, M1), "units", or a
    # read-decide-write Control: none (M0's naive adapter), row_locks, repeatable_read,
    # serializable. Swappable so experiments can compare them.
    inventory_adapter: str = "sharded"
    # Counter rows per drop (ADR-0012): about target holds/s x lock-hold time x 4.
    inventory_shards: int = 16
    redis_url: str = "redis://localhost:6379/0"
    redis_max_connections: int = 50
    # Signs queue tickets and admission tokens (ADR-0014). Shared by admission-api and
    # checkout-api. Production: from a secret manager, rotated; never this default.
    platform_secret: str = DEV_PLATFORM_SECRET
    # The payment gateway (the mock locally, ADR-0009) and how long we wait before calling an
    # answer UNKNOWN (ADR-0015 consequences: bounds how long a request holds a worker).
    # Abuse controls (ADR-0016): on by default; a kill switch; trust X-Forwarded-For only
    # behind a proxy that sets it; per-process concurrency shedding (0 = off).
    rate_limits_enabled: bool = True
    # How many proxies we run in front of the API (CDN + load balancer = 2); the client IP is
    # read that many entries from the right of X-Forwarded-For (D-039). 0 = no proxy.
    trusted_proxy_hops: int = 0
    # Per worker, sized with Little's Law (in flight = rate x time in system; decision log
    # D-033): admission is CPU-bound (~500 req/s/worker at ~0.1 s -> ~50); checkout mostly waits
    # on the gateway, so requests in flight are cheap.
    admission_max_in_flight: int = 64
    checkout_max_in_flight: int = 256
    payment_gateway_url: str = "http://localhost:8002"
    payment_timeout_s: float = 2.0

    @property
    def platform_secret_bytes(self) -> bytes:
        return self.platform_secret.encode()
