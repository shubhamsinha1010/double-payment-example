"""The 100k buyers for 80k seats rush, scaled down 100x so it runs in a test."""

import asyncio
import random
from collections import Counter

from fastapi import FastAPI
from httpx import AsyncClient

from tests.conftest import hold, pay
from tests.test_checkout import count
from ticketing.models import Booking
from ticketing.payments import FakePartner

SEATS = [f"S{section}-{n}" for section in range(8) for n in range(100)]
BUYERS = 1000


async def test_1000_buyers_for_800_seats_never_double_book(
    app: FastAPI, client: AsyncClient, partner: FakePartner
) -> None:
    rng = random.Random(7)
    wanted = SEATS + [rng.choice(SEATS) for _ in range(BUYERS - len(SEATS))]
    rng.shuffle(wanted)

    holds = await asyncio.gather(
        *(hold(client, user=u + 1, seat=seat) for u, seat in enumerate(wanted))
    )
    codes = Counter(r.status_code for r in holds)

    assert codes == {201: len(SEATS), 409: BUYERS - len(SEATS)}
    assert len({r.json()["seat"] for r in holds if r.status_code == 201}) == len(SEATS)

    winners = [(u + 1, r.json()["hold_id"]) for u, r in enumerate(holds) if r.status_code == 201]
    payments = await asyncio.gather(*(pay(client, u, h) for u, h in winners[:200]))

    assert {r.status_code for r in payments} == {201}
    assert await count(app, Booking) == 200
    assert len(partner.charges) == 200
