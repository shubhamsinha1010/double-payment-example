import dataclasses
import os
from collections.abc import AsyncIterator
from pathlib import Path

import fakeredis
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import delete

from ticketing.config import Settings
from ticketing.main import create_app, make_redis
from ticketing.models import Booking, Payment
from ticketing.payments import FakePartner, PartnerRegistry


TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL")
TEST_DB_URLS = os.environ.get("TEST_DB_URLS")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    sqlite_shards = (
        f"sqlite+aiosqlite:///{tmp_path / 'shard0.db'}",
        f"sqlite+aiosqlite:///{tmp_path / 'shard1.db'}",
    )
    return Settings(
        db_urls=tuple(TEST_DB_URLS.split(",")) if TEST_DB_URLS else sqlite_shards,
        rate_limit_requests=1000,
        partner_timeout_s=0.2,
        run_reconciler=False,
        reconcile_after_s=0,
    )


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    if TEST_REDIS_URL:
        client = make_redis(dataclasses.replace(settings, redis_url=TEST_REDIS_URL))
        await client.flushdb()
    else:
        client = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def partner() -> FakePartner:
    return FakePartner(secret=b"test-secret")


@pytest.fixture
async def app(settings: Settings, redis: Redis, partner: FakePartner) -> AsyncIterator[FastAPI]:
    app = create_app(settings, redis=redis, partners=PartnerRegistry([partner]))
    await app.state.shards.create_all()
    for sessions in app.state.shards.all:
        async with sessions() as db, db.begin():
            await db.execute(delete(Booking))
            await db.execute(delete(Payment))
    yield app
    await app.state.shards.dispose()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def hold(client: AsyncClient, user: int, seat: str = "A1", show: int = 1) -> Response:
    return await client.post(
        "/holds", json={"show_id": show, "seat": seat}, headers={"X-User-Id": str(user)}
    )


async def pay(client: AsyncClient, user: int, hold_id: str) -> Response:
    return await client.post(f"/holds/{hold_id}/payment", headers={"X-User-Id": str(user)})
