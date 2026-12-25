import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster

from ticketing.checkout import Checkout
from ticketing.config import Settings
from ticketing.db import ShardRouter
from ticketing.errors import TicketingError
from ticketing.holds import SeatHolds
from ticketing.models import Payment, PaymentStatus
from ticketing.payments import FakePartner, PartnerRegistry
from ticketing.reconcile import Reconciler
from ticketing.schemas import HoldRequest, HoldResponse, PaymentResponse

UserId = Annotated[int, Header(alias="X-User-Id", gt=0)]

_PAYMENT_STATUS_CODES = {
    PaymentStatus.CAPTURED: 201,
    PaymentStatus.PENDING: 202,
    PaymentStatus.FAILED: 402,
    PaymentStatus.REFUND_PENDING: 409,
    PaymentStatus.REFUNDED: 409,
}


def make_redis(settings: Settings) -> Redis | RedisCluster:
    if settings.redis_cluster:
        return RedisCluster.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=settings.redis_max_connections,
        )
    return Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        max_connections=settings.redis_max_connections,
    )


def create_app(
    settings: Settings | None = None,
    *,
    redis: Redis | RedisCluster | None = None,
    shards: ShardRouter | None = None,
    partners: PartnerRegistry | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    redis = redis or make_redis(settings)
    shards = shards or ShardRouter(
        settings.db_urls, settings.logical_shards, settings.db_pool_size, settings.db_max_overflow
    )
    partners = partners or PartnerRegistry([FakePartner()])
    holds = SeatHolds(redis, settings)
    checkout = Checkout(holds, shards, partners, settings)
    reconciler = Reconciler(checkout, shards, partners, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await shards.create_all()
        task = asyncio.create_task(reconciler.run_forever()) if settings.run_reconciler else None
        yield
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await shards.dispose()
        await redis.aclose()

    app = FastAPI(title="Ticketing at 100k req/s", lifespan=lifespan)
    app.state.settings = settings
    app.state.holds = holds
    app.state.shards = shards
    app.state.partners = partners
    app.state.checkout = checkout
    app.state.reconciler = reconciler

    @app.exception_handler(TicketingError)
    async def ticketing_error(_: Request, exc: TicketingError) -> JSONResponse:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    @app.post("/holds", status_code=201, response_model=HoldResponse)
    async def create_hold(req: HoldRequest, user_id: UserId, response: Response) -> HoldResponse:
        hold = await holds.hold(user_id, req.show_id, req.seat)
        if not hold.created:
            response.status_code = 200
        return HoldResponse(
            hold_id=str(hold.id),
            show_id=hold.id.show_id,
            seat=hold.id.seat,
            status=hold.status,
            expires_in_ms=hold.expires_in_ms,
        )

    @app.delete("/holds/{hold_id}", status_code=204)
    async def cancel_hold(hold_id: str, user_id: UserId) -> None:
        await checkout.cancel(hold_id, user_id)

    @app.post("/holds/{hold_id}/payment", response_model=PaymentResponse)
    async def pay(hold_id: str, user_id: UserId, response: Response) -> PaymentResponse:
        payment = await checkout.pay(hold_id, user_id)
        response.status_code = _PAYMENT_STATUS_CODES[PaymentStatus(payment.status)]
        return _payment_response(payment)

    @app.post("/webhooks/{partner_name}")
    async def webhook(
        partner_name: str, request: Request, x_signature: Annotated[str, Header()]
    ) -> dict[str, str]:
        partner = partners.get(partner_name)
        payment_id, result = partner.parse_webhook(await request.body(), x_signature)
        payment = await checkout.finalize(payment_id, result)
        return {"payment_id": payment.id, "status": payment.status}

    return app


def _payment_response(payment: Payment) -> PaymentResponse:
    return PaymentResponse(
        payment_id=payment.id,
        show_id=payment.show_id,
        seat=payment.seat,
        amount_cents=payment.amount_cents,
        status=PaymentStatus(payment.status),
    )
