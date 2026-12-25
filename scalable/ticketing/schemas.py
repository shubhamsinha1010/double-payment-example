from typing import Literal

from pydantic import BaseModel, Field

from ticketing.ids import SEAT_PATTERN
from ticketing.models import PaymentStatus


class HoldRequest(BaseModel):
    show_id: int = Field(gt=0, lt=10**18)
    seat: str = Field(pattern=SEAT_PATTERN)


class HoldResponse(BaseModel):
    hold_id: str
    show_id: int
    seat: str
    status: Literal["held", "sold"]
    expires_in_ms: int | None


class PaymentResponse(BaseModel):
    payment_id: str
    show_id: int
    seat: str
    amount_cents: int
    status: PaymentStatus
