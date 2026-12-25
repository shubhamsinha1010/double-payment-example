import asyncio
import hashlib
import hmac
import json
from typing import Literal

from ticketing.errors import InvalidSignature
from ticketing.payments.base import ChargeResult, ChargeStatus


class FakePartner:
    """In-memory partner for tests and local runs.

    Like a real partner, it remembers each idempotency key and returns the first result for repeats.
    `next_outcome = "lost_reply"` takes the money and then hangs: the worst case for double charging.
    """

    def __init__(self, name: str = "fake", secret: bytes = b"dev-secret") -> None:
        self.name = name
        self._secret = secret
        self.next_outcome: ChargeStatus | Literal["lost_reply"] = ChargeStatus.SUCCEEDED
        self.charges: dict[str, ChargeResult] = {}
        self.refunds: set[str] = set()
        self.charge_calls = 0

    async def charge(
        self, *, idempotency_key: str, amount_cents: int, user_id: int
    ) -> ChargeResult:
        self.charge_calls += 1
        if idempotency_key not in self.charges:
            if self.next_outcome == "lost_reply":
                self.charges[idempotency_key] = self._result(ChargeStatus.SUCCEEDED, idempotency_key)
                await asyncio.sleep(3600)
            self.charges[idempotency_key] = self._result(self.next_outcome, idempotency_key)
        return self.charges[idempotency_key]

    async def refund(self, *, idempotency_key: str, amount_cents: int) -> None:
        self.refunds.add(idempotency_key)

    async def lookup(self, idempotency_key: str) -> ChargeResult:
        return self.charges.get(idempotency_key, ChargeResult(ChargeStatus.DECLINED))

    def sign(self, body: bytes) -> str:
        return hmac.new(self._secret, body, hashlib.sha256).hexdigest()

    def parse_webhook(self, body: bytes, signature: str) -> tuple[str, ChargeResult]:
        if not hmac.compare_digest(self.sign(body), signature):
            raise InvalidSignature()
        event = json.loads(body)
        return event["payment_id"], ChargeResult(ChargeStatus(event["status"]), event.get("ref"))

    @staticmethod
    def _result(status: ChargeStatus, key: str) -> ChargeResult:
        return ChargeResult(status, f"ch_{key}")
