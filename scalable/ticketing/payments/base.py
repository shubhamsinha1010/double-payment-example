from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from ticketing.errors import UnknownPartner


class ChargeStatus(StrEnum):
    SUCCEEDED = "succeeded"
    DECLINED = "declined"
    PENDING = "pending"


@dataclass(frozen=True)
class ChargeResult:
    status: ChargeStatus
    partner_ref: str | None = None


class PartnerUnavailable(Exception):
    """Network error or 5xx. We don't know if money moved, so the payment stays pending."""


class PaymentPartner(Protocol):
    """One adapter per partner (Stripe, Razorpay, ...). Checkout only talks to this interface."""

    name: str

    async def charge(
        self, *, idempotency_key: str, amount_cents: int, user_id: int
    ) -> ChargeResult: ...

    async def refund(self, *, idempotency_key: str, amount_cents: int) -> None: ...

    async def lookup(self, idempotency_key: str) -> ChargeResult: ...

    def parse_webhook(self, body: bytes, signature: str) -> tuple[str, ChargeResult]: ...


class PartnerRegistry:
    def __init__(self, partners: Iterable[PaymentPartner], default: str | None = None) -> None:
        self._by_name = {p.name: p for p in partners}
        self.default = self.get(default) if default else next(iter(self._by_name.values()))

    def get(self, name: str) -> PaymentPartner:
        try:
            return self._by_name[name]
        except KeyError:
            raise UnknownPartner() from None

    def __iter__(self) -> Iterator[PaymentPartner]:
        return iter(self._by_name.values())
