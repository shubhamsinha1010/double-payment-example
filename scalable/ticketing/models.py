from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import DateTime, Index, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    return datetime.now(UTC)


class PaymentStatus(StrEnum):
    PENDING = "pending"
    CAPTURED = "captured"
    FAILED = "failed"
    REFUND_PENDING = "refund_pending"
    REFUNDED = "refunded"


class Payment(Base):
    """One row per hold. The primary key is the hold id, so a retried payment can never make a second row."""

    __tablename__ = "payments"
    __table_args__ = (Index("ix_payments_status_updated_at", "status", "updated_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    show_id: Mapped[int]
    seat: Mapped[str] = mapped_column(String(10))
    user_id: Mapped[int]
    amount_cents: Mapped[int]
    partner: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Booking(Base):
    """The source of truth for who owns a seat. Redis is only a fast copy of this table."""

    __tablename__ = "bookings"
    __table_args__ = (UniqueConstraint("show_id", "seat", name="uq_bookings_show_seat"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    show_id: Mapped[int]
    seat: Mapped[str] = mapped_column(String(10))
    user_id: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
