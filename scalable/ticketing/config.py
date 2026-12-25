import os
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class Settings:
    redis_url: str = "redis://localhost:6379/0"
    redis_cluster: bool = False
    redis_max_connections: int = 200

    db_urls: tuple[str, ...] = ("postgresql+asyncpg://localhost/tickets_0",)
    logical_shards: int = 1024
    db_pool_size: int = 20
    db_max_overflow: int = 10

    buckets_per_show: int = 64
    hold_ttl_ms: int = 10 * 60 * 1000
    payment_ttl_ms: int = 15 * 60 * 1000
    quota_ttl_ms: int = 24 * 60 * 60 * 1000

    rate_limit_requests: int = 10
    rate_limit_window_ms: int = 1000
    max_seats_per_user: int = 6

    price_cents: int = 1500
    partner_timeout_s: float = 10.0
    partner_max_concurrency: int = 500

    run_reconciler: bool = True
    reconcile_after_s: int = 120
    reconcile_interval_s: float = 30.0
    reconcile_batch: int = 500

    @classmethod
    def from_env(cls) -> "Settings":
        """Read `TICKETING_<FIELD>` env vars, e.g. `TICKETING_DB_URLS=url1,url2`."""
        values: dict[str, object] = {}
        for f in fields(cls):
            raw = os.environ.get(f"TICKETING_{f.name.upper()}")
            if raw is None:
                continue
            default = f.default
            if isinstance(default, bool):
                values[f.name] = raw.lower() in {"1", "true", "yes"}
            elif isinstance(default, tuple):
                values[f.name] = tuple(raw.split(","))
            else:
                values[f.name] = type(default)(raw)
        return cls(**values)
