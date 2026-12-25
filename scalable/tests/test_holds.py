import asyncio
import dataclasses

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from tests.conftest import hold
from ticketing.config import Settings
from ticketing.holds import SeatHolds


async def test_first_hold_wins_and_retry_gets_the_same_hold(client: AsyncClient) -> None:
    first = await hold(client, user=1)
    retry = await hold(client, user=1)
    other = await hold(client, user=2)

    assert first.status_code == 201
    assert retry.status_code == 200
    assert retry.json()["hold_id"] == first.json()["hold_id"]
    assert other.status_code == 409


async def test_hold_expires_and_seat_becomes_free(
    app: FastAPI, client: AsyncClient, settings: Settings, redis
) -> None:
    app.state.holds._settings = dataclasses.replace(settings, hold_ttl_ms=50)

    assert (await hold(client, user=1)).status_code == 201
    await asyncio.sleep(0.1)

    assert (await hold(client, user=2)).status_code == 201


async def test_rate_limit(app: FastAPI, client: AsyncClient, settings: Settings) -> None:
    app.state.holds._settings = dataclasses.replace(settings, rate_limit_requests=3)

    codes = [(await hold(client, user=1, seat=f"A{i}")).status_code for i in range(5)]

    assert codes == [201, 201, 201, 429, 429]


async def test_seat_cap_per_user(app: FastAPI, client: AsyncClient, settings: Settings) -> None:
    app.state.holds._settings = dataclasses.replace(settings, max_seats_per_user=2)

    codes = [(await hold(client, user=1, seat=f"A{i}")).status_code for i in range(3)]
    retry_existing = await hold(client, user=1, seat="A0")

    assert codes == [201, 201, 403]
    assert retry_existing.status_code == 200


async def test_losing_a_race_does_not_use_up_the_seat_cap(
    app: FastAPI, client: AsyncClient, settings: Settings
) -> None:
    app.state.holds._settings = dataclasses.replace(settings, max_seats_per_user=1)
    await hold(client, user=2, seat="A1")

    assert (await hold(client, user=1, seat="A1")).status_code == 409
    assert (await hold(client, user=1, seat="A2")).status_code == 201


async def test_cancel_frees_the_seat(client: AsyncClient) -> None:
    hold_id = (await hold(client, user=1)).json()["hold_id"]

    response = await client.delete(f"/holds/{hold_id}", headers={"X-User-Id": "1"})

    assert response.status_code == 204
    assert (await hold(client, user=2)).status_code == 201


async def test_someone_else_cannot_cancel_my_hold(client: AsyncClient) -> None:
    hold_id = (await hold(client, user=1)).json()["hold_id"]

    await client.delete(f"/holds/{hold_id}", headers={"X-User-Id": "2"})

    assert (await hold(client, user=2)).status_code == 409


@pytest.mark.parametrize("seat", ["a1", "A 1", "TOO-LONG-SEAT", ""])
async def test_bad_seat_is_rejected(client: AsyncClient, seat: str) -> None:
    assert (await hold(client, user=1, seat=seat)).status_code == 422


def test_one_show_is_spread_over_many_cluster_slots(settings: Settings) -> None:
    holds = SeatHolds.__new__(SeatHolds)
    holds._settings = settings
    tags = {holds.seat_key(1, f"S{i}-{j}").split("}")[0] for i in range(200) for j in range(400)}

    assert len(tags) == settings.buckets_per_show
