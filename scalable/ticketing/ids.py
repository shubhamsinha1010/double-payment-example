import re
import uuid
from dataclasses import dataclass

from ticketing.errors import HoldNotFound

SEAT_PATTERN = r"^[A-Z0-9-]{1,10}$"
_HOLD_ID = re.compile(r"(\d{1,18}):([A-Z0-9-]{1,10}):([0-9a-f]{32})")


@dataclass(frozen=True)
class HoldId:
    """`<show_id>:<seat>:<nonce>`.

    The same id is used for the hold, the payment, the booking and the partner's idempotency key.
    It carries the show id, so a webhook or the reconciler can find the right shard from the id alone.
    """

    show_id: int
    seat: str
    nonce: str

    @classmethod
    def new(cls, show_id: int, seat: str) -> "HoldId":
        return cls(show_id, seat, uuid.uuid4().hex)

    @classmethod
    def parse(cls, raw: str) -> "HoldId":
        match = _HOLD_ID.fullmatch(raw)
        if match is None:
            raise HoldNotFound()
        return cls(int(match[1]), match[2], match[3])

    def __str__(self) -> str:
        return f"{self.show_id}:{self.seat}:{self.nonce}"
