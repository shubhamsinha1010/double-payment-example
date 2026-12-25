import asyncio
import logging

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ticketing.config import Settings
from ticketing.db import ShardRouter
from ticketing.errors import HoldExpired, HoldNotFound, PaymentAlreadyStarted
from ticketing.holds import SeatHolds
from ticketing.ids import HoldId
from ticketing.models import Booking, Payment, PaymentStatus
from ticketing.payments import ChargeResult, ChargeStatus, PartnerRegistry, PartnerUnavailable

log = logging.getLogger(__name__)

Sessions = async_sessionmaker[AsyncSession]


class Checkout:
    """Turns a Redis hold into a paid booking.

    Every step is safe to repeat. The hold id is the payment's primary key and the partner's
    idempotency key, and `finalize` only moves a payment out of `pending` once. After that, only a
    late success on a `failed` payment changes anything: it is refunded. So a retried request, a
    duplicate webhook and the reconciler can all run at the same time.
    """

    def __init__(
        self,
        holds: SeatHolds,
        shards: ShardRouter,
        partners: PartnerRegistry,
        settings: Settings,
    ) -> None:
        self._holds = holds
        self._shards = shards
        self._partners = partners
        self._settings = settings
        self._slots = {
            p.name: asyncio.Semaphore(settings.partner_max_concurrency) for p in partners
        }

    async def pay(self, hold_id: str, user_id: int) -> Payment:
        hold = HoldId.parse(hold_id)
        sessions = self._shards.for_show(hold.show_id)

        payment = await _get(sessions, hold_id)
        if payment is None:
            if not await self._holds.extend(hold, user_id):
                raise HoldExpired()
            payment = await self._create_pending(sessions, hold, user_id)
        if payment.user_id != user_id:
            raise HoldNotFound()
        if payment.status != PaymentStatus.PENDING:
            return payment

        return await self.finalize(hold_id, await self._charge(payment))

    async def cancel(self, hold_id: str, user_id: int) -> None:
        hold = HoldId.parse(hold_id)
        if await _get(self._shards.for_show(hold.show_id), hold_id) is not None:
            raise PaymentAlreadyStarted()
        await self._holds.release(hold, user_id)

    async def finalize(self, payment_id: str, result: ChargeResult) -> Payment:
        hold = HoldId.parse(payment_id)
        sessions = self._shards.for_show(hold.show_id)
        if result.status == ChargeStatus.PENDING:
            return await _require(sessions, payment_id)

        try:
            async with sessions() as db, db.begin():
                payment = await db.get(Payment, payment_id, with_for_update=True)
                if payment is None:
                    raise HoldNotFound()
                if payment.status == PaymentStatus.PENDING:
                    if result.status == ChargeStatus.SUCCEEDED:
                        db.add(_booking_for(payment))
                        payment.status = PaymentStatus.CAPTURED
                    else:
                        payment.status = PaymentStatus.FAILED
                elif (
                    payment.status == PaymentStatus.FAILED
                    and result.status == ChargeStatus.SUCCEEDED
                ):
                    # The charge landed after we gave up on it. The seat may already be someone
                    # else's and the user was told it failed, so give the money back.
                    payment.status = PaymentStatus.REFUND_PENDING
        except IntegrityError:
            # The seat is already booked in the database. Redis lost our hold (expiry or failover)
            # and another buyer paid first. The database wins; we give the money back.
            # A "declined" may have slipped in since the rollback, so `failed` counts too.
            payment = await _move(
                sessions,
                payment_id,
                (PaymentStatus.PENDING, PaymentStatus.FAILED),
                PaymentStatus.REFUND_PENDING,
            )

        return await self._sync(hold, payment)

    async def refund(self, payment: Payment) -> Payment:
        partner = self._partners.get(payment.partner)
        try:
            async with asyncio.timeout(self._settings.partner_timeout_s):
                await partner.refund(
                    idempotency_key=f"refund:{payment.id}", amount_cents=payment.amount_cents
                )
        except (TimeoutError, PartnerUnavailable):
            log.warning("refund for %s failed, reconciler will retry", payment.id)
            return payment
        sessions = self._shards.for_show(payment.show_id)
        return await _move(
            sessions, payment.id, (PaymentStatus.REFUND_PENDING,), PaymentStatus.REFUNDED
        )

    async def _create_pending(self, sessions: Sessions, hold: HoldId, user_id: int) -> Payment:
        payment = Payment(
            id=str(hold),
            show_id=hold.show_id,
            seat=hold.seat,
            user_id=user_id,
            amount_cents=self._settings.price_cents,
            partner=self._partners.default.name,
            status=PaymentStatus.PENDING,
        )
        try:
            async with sessions() as db, db.begin():
                db.add(payment)
            return payment
        except IntegrityError:
            return await _require(sessions, str(hold))

    async def _charge(self, payment: Payment) -> ChargeResult:
        partner = self._partners.get(payment.partner)
        try:
            async with self._slots[partner.name], asyncio.timeout(self._settings.partner_timeout_s):
                return await partner.charge(
                    idempotency_key=payment.id,
                    amount_cents=payment.amount_cents,
                    user_id=payment.user_id,
                )
        except (TimeoutError, PartnerUnavailable):
            log.warning("charge for %s has no answer yet, leaving it pending", payment.id)
            return ChargeResult(ChargeStatus.PENDING)

    async def _sync(self, hold: HoldId, payment: Payment) -> Payment:
        """Make Redis match the database. Runs on every finalize, so a crash between the two heals on retry."""
        match payment.status:
            case PaymentStatus.CAPTURED:
                await self._holds.mark_sold(hold, payment.user_id)
            case PaymentStatus.FAILED:
                await self._holds.release(hold, payment.user_id)
            case PaymentStatus.REFUND_PENDING:
                await self._holds.forget(hold, payment.user_id)
                return await self.refund(payment)
        return payment


def _booking_for(payment: Payment) -> Booking:
    return Booking(
        id=payment.id, show_id=payment.show_id, seat=payment.seat, user_id=payment.user_id
    )


async def _get(sessions: Sessions, payment_id: str) -> Payment | None:
    async with sessions() as db:
        return await db.get(Payment, payment_id)


async def _require(sessions: Sessions, payment_id: str) -> Payment:
    payment = await _get(sessions, payment_id)
    if payment is None:
        raise HoldNotFound()
    return payment


async def _move(
    sessions: Sessions,
    payment_id: str,
    from_statuses: tuple[PaymentStatus, ...],
    to_status: PaymentStatus,
) -> Payment:
    async with sessions() as db, db.begin():
        await db.execute(
            update(Payment)
            .where(Payment.id == payment_id, Payment.status.in_(from_statuses))
            .values(status=to_status)
        )
    return await _require(sessions, payment_id)
