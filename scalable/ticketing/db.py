from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ticketing.models import Base


class ShardRouter:
    """Sends each show to one database, so a booking and its payment never span shards.

    Shows map to a fixed number of logical shards, and logical shards map to physical databases.
    Adding a database means moving some logical shards to it, not rehashing every show.
    """

    def __init__(
        self, urls: Sequence[str], logical_shards: int, pool_size: int, max_overflow: int
    ) -> None:
        self._engines = [
            create_async_engine(url, **_engine_args(url, pool_size, max_overflow)) for url in urls
        ]
        self._sessions = [async_sessionmaker(e, expire_on_commit=False) for e in self._engines]
        self._layout = [i % len(urls) for i in range(logical_shards)]

    def for_show(self, show_id: int) -> async_sessionmaker[AsyncSession]:
        return self._sessions[self._layout[show_id % len(self._layout)]]

    @property
    def all(self) -> list[async_sessionmaker[AsyncSession]]:
        return list(self._sessions)

    async def create_all(self) -> None:
        for engine in self._engines:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

    async def dispose(self) -> None:
        for engine in self._engines:
            await engine.dispose()


def _engine_args(url: str, pool_size: int, max_overflow: int) -> dict[str, Any]:
    if url.startswith("sqlite"):
        return {"connect_args": {"timeout": 30}}
    return {"pool_size": pool_size, "max_overflow": max_overflow, "pool_pre_ping": True}
