import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select

from ticketing.checkout import Checkout
from ticketing.config import Settings
from ticketing.db import ShardRouter
from ticketing.holds import SeatHolds
from ticketing.ids import HoldId
from ticketing.models import Booking, Payment, PaymentStatus, utcnow
from ticketing.payments import PartnerRegistry

log = logging.getLogger(__name__)


class Reconciler:
    """Finishes payments that got stuck: lost replies, missed webhooks, failed refunds.

    Asks the partner what really happened, using the same idempotency key, and feeds the answer
    to `Checkout.finalize`. Safe to run on many instances at once because finalize is idempotent.
    """

    def __init__(
        self,
        checkout: Checkout,
        shards: ShardRouter,
        partners: PartnerRegistry,
        settings: Settings,
    ) -> None:
        self._checkout = checkout
        self._shards = shards
        self._partners = partners
        self._settings = settings

    async def run_once(self) -> int:
        cutoff = utcnow() - timedelta(seconds=self._settings.reconcile_after_s)
        query = (
            select(Payment)
            .where(
                Payment.status.in_([PaymentStatus.PENDING, PaymentStatus.REFUND_PENDING]),
                Payment.updated_at <= cutoff,
            )
            .order_by(Payment.updated_at)
            .limit(self._settings.reconcile_batch)
        )
        fixed = 0
        for sessions in self._shards.all:
            async with sessions() as db:
                stuck = (await db.scalars(query)).all()
            for payment in stuck:
                try:
                    await self._fix(payment)
                    fixed += 1
                except Exception:
                    log.exception("could not reconcile payment %s", payment.id)
        return fixed

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("reconcile pass failed")
            await asyncio.sleep(self._settings.reconcile_interval_s)

    async def _fix(self, payment: Payment) -> None:
        if payment.status == PaymentStatus.REFUND_PENDING:
            await self._checkout.refund(payment)
            return
        partner = self._partners.get(payment.partner)
        async with asyncio.timeout(self._settings.partner_timeout_s):
            result = await partner.lookup(payment.id)
        await self._checkout.finalize(payment.id, result)


async def rebuild_seat_cache(shards: ShardRouter, holds: SeatHolds, batch: int = 5000) -> int:
    """Copy every sold seat from the databases back into Redis, e.g. after losing a Redis node."""
    restored = 0
    for sessions in shards.all:
        async with sessions() as db:
            result = await db.stream(
                select(Booking.id, Booking.user_id).execution_options(yield_per=batch)
            )
            async for rows in result.partitions():
                await holds.restore_sold((HoldId.parse(id_), user_id) for id_, user_id in rows)
                restored += len(rows)
    return restored
