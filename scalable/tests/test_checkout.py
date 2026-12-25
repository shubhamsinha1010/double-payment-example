import asyncio
import json

from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select

from tests.conftest import hold, pay
from ticketing.ids import HoldId
from ticketing.models import Booking, Payment
from ticketing.payments import ChargeStatus, FakePartner
from ticketing.reconcile import rebuild_seat_cache


async def count(app: FastAPI, model: type) -> int:
    total = 0
    for sessions in app.state.shards.all:
        async with sessions() as db:
            total += await db.scalar(select(func.count()).select_from(model))
    return total


async def test_hold_then_pay_books_the_seat(
    app: FastAPI, client: AsyncClient, partner: FakePartner
) -> None:
    hold_id = (await hold(client, user=1)).json()["hold_id"]

    response = await pay(client, 1, hold_id)

    assert response.status_code == 201
    assert response.json()["status"] == "captured"
    assert response.json()["amount_cents"] == app.state.settings.price_cents
    assert await count(app, Booking) == 1
    assert (await hold(client, user=1)).json()["status"] == "sold"
    assert (await hold(client, user=2)).status_code == 409


async def test_retried_payment_charges_once(
    app: FastAPI, client: AsyncClient, partner: FakePartner
) -> None:
    hold_id = (await hold(client, user=1)).json()["hold_id"]

    responses = await asyncio.gather(*(pay(client, 1, hold_id) for _ in range(10)))

    assert {r.status_code for r in responses} == {201}
    assert len(partner.charges) == 1
    assert await count(app, Payment) == 1
    assert await count(app, Booking) == 1


async def test_declined_payment_frees_the_seat(
    client: AsyncClient, partner: FakePartner
) -> None:
    partner.next_outcome = ChargeStatus.DECLINED
    hold_id = (await hold(client, user=1)).json()["hold_id"]

    response = await pay(client, 1, hold_id)

    assert response.status_code == 402
    assert (await hold(client, user=2)).status_code == 201


async def test_cannot_pay_for_someone_elses_hold(client: AsyncClient) -> None:
    hold_id = (await hold(client, user=1)).json()["hold_id"]

    assert (await pay(client, 2, hold_id)).status_code == 409


async def test_lost_reply_is_finished_by_reconciler_without_double_charge(
    app: FastAPI, client: AsyncClient, partner: FakePartner
) -> None:
    partner.next_outcome = "lost_reply"
    hold_id = (await hold(client, user=1)).json()["hold_id"]

    first = await pay(client, 1, hold_id)
    assert first.status_code == 202

    fixed = await app.state.reconciler.run_once()

    assert fixed == 1
    assert len(partner.charges) == 1
    assert await count(app, Booking) == 1
    retry = await pay(client, 1, hold_id)
    assert retry.status_code == 201


async def test_charge_that_never_reached_partner_is_released_by_reconciler(
    app: FastAPI, client: AsyncClient, partner: FakePartner
) -> None:
    hold_id = (await hold(client, user=1)).json()["hold_id"]
    await app.state.checkout._create_pending(
        app.state.shards.for_show(1), HoldId.parse(hold_id), 1
    )

    await app.state.reconciler.run_once()

    assert (await pay(client, 1, hold_id)).status_code == 402
    assert (await hold(client, user=2)).status_code == 201


async def test_new_buyer_cannot_pay_for_a_seat_someone_else_now_holds(
    client: AsyncClient, redis
) -> None:
    alice = (await hold(client, user=1)).json()["hold_id"]
    await redis.flushall()
    await hold(client, user=2)

    assert (await pay(client, 1, alice)).status_code == 409


async def test_redis_loses_seat_mid_payment_and_database_stops_double_booking(
    app: FastAPI, client: AsyncClient, partner: FakePartner, redis
) -> None:
    partner.next_outcome = "lost_reply"
    alice = (await hold(client, user=1)).json()["hold_id"]
    assert (await pay(client, 1, alice)).status_code == 202

    await redis.flushall()
    partner.next_outcome = ChargeStatus.SUCCEEDED
    bob = (await hold(client, user=2)).json()["hold_id"]
    assert (await pay(client, 2, bob)).status_code == 201

    await app.state.reconciler.run_once()

    alice_retry = await pay(client, 1, alice)
    assert alice_retry.status_code == 409
    assert alice_retry.json()["status"] == "refunded"
    assert partner.refunds == {f"refund:{alice}"}
    assert await count(app, Booking) == 1
    assert (await hold(client, user=2)).json()["status"] == "sold"


async def test_webhook_finishes_pending_payment_and_duplicates_are_harmless(
    app: FastAPI, client: AsyncClient, partner: FakePartner
) -> None:
    partner.next_outcome = "lost_reply"
    hold_id = (await hold(client, user=1)).json()["hold_id"]
    await pay(client, 1, hold_id)
    body = json.dumps({"payment_id": hold_id, "status": "succeeded"}).encode()
    headers = {"X-Signature": partner.sign(body)}

    responses = [
        await client.post("/webhooks/fake", content=body, headers=headers) for _ in range(3)
    ]

    assert [r.json()["status"] for r in responses] == ["captured"] * 3
    assert await count(app, Booking) == 1


async def test_webhook_with_bad_signature_is_rejected(client: AsyncClient) -> None:
    body = b'{"payment_id": "1:A1:' + b"0" * 32 + b'", "status": "succeeded"}'

    response = await client.post("/webhooks/fake", content=body, headers={"X-Signature": "bad"})

    assert response.status_code == 401


async def test_cannot_cancel_after_payment_started(
    client: AsyncClient, partner: FakePartner
) -> None:
    partner.next_outcome = "lost_reply"
    hold_id = (await hold(client, user=1)).json()["hold_id"]
    await pay(client, 1, hold_id)

    response = await client.delete(f"/holds/{hold_id}", headers={"X-User-Id": "1"})

    assert response.status_code == 409


async def test_rebuild_seat_cache_after_redis_loss(
    app: FastAPI, client: AsyncClient, redis
) -> None:
    for i in range(5):
        hold_id = (await hold(client, user=i + 1, seat=f"B{i}", show=i + 1)).json()["hold_id"]
        await pay(client, i + 1, hold_id)
    await redis.flushall()

    restored = await rebuild_seat_cache(app.state.shards, app.state.holds)

    assert restored == 5
    assert (await hold(client, user=99, seat="B0", show=1)).status_code == 409
