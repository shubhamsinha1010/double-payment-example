import hashlib
import time
from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models import DONE, IN_PROGRESS, IdempotencyRecord

# After this long, an in-progress request is treated as dead and a retry may take over.
# Keep it longer than the slowest real request (SQLite alone may wait 30s for its lock).
TAKE_OVER_AFTER_S = 60


def hash_request(body: BaseModel) -> str:
    return hashlib.sha256(body.model_dump_json().encode()).hexdigest()


def claim_key(
    sessions: sessionmaker[Session], key: str, request_hash: str
) -> JSONResponse | None:
    """Save the key as in progress.

    Returns None if this request now owns the key. That includes taking over a key whose
    first request went quiet, for example because the server was killed.
    Returns the saved response if the key was already used for the same body.
    """
    with sessions() as db:
        db.add(IdempotencyRecord(key=key, request_hash=request_hash, status=IN_PROGRESS))
        try:
            db.commit()
            return None
        except IntegrityError:
            db.rollback()
        now = time.time()
        took_over = db.execute(
            update(IdempotencyRecord)
            .where(
                IdempotencyRecord.key == key,
                IdempotencyRecord.request_hash == request_hash,
                IdempotencyRecord.status == IN_PROGRESS,
                IdempotencyRecord.started_at < now - TAKE_OVER_AFTER_S,
            )
            .values(started_at=now)
        )
        db.commit()
        if took_over.rowcount == 1:
            return None
        record = db.get(IdempotencyRecord, key)

    if record is not None and record.request_hash != request_hash:
        raise HTTPException(422, "Idempotency-Key was already used with a different body")
    return replay(record)


def replay(record: IdempotencyRecord | None) -> JSONResponse:
    if record is None or record.status == IN_PROGRESS:
        raise HTTPException(409, "A request with this Idempotency-Key is still in progress")
    return JSONResponse(
        record.response_body,
        status_code=record.response_code or 200,
        headers={"Idempotent-Replayed": "true"},
    )


def save_response(db: Session, key: str, status_code: int, body: dict[str, Any]) -> bool:
    """Mark the key as done. The caller commits, so this joins its transaction.

    Returns False if a retry took over and finished first. Its reply must not be replaced.
    """
    saved = db.execute(
        update(IdempotencyRecord)
        .where(IdempotencyRecord.key == key, IdempotencyRecord.status == IN_PROGRESS)
        .values(status=DONE, response_code=status_code, response_body=body)
    )
    return saved.rowcount == 1


def release_key(sessions: sessionmaker[Session], key: str) -> None:
    """Drop the key after an unexpected error so the client can retry.

    A finished key stays: the booking is there, and a retry should get its reply.
    """
    with sessions() as db:
        db.execute(
            delete(IdempotencyRecord).where(
                IdempotencyRecord.key == key, IdempotencyRecord.status == IN_PROGRESS
            )
        )
        db.commit()
