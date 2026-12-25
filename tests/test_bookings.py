import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from app import main
from app.idempotency import hash_request
from app.main import create_app
from app.models import IN_PROGRESS, Booking, IdempotencyRecord, Payment
from app.schemas import BookingRequest

BODY = {"show_id": 1, "seat": "A1", "user_id": 7, "amount_cents": 1500}


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(f"sqlite:///{tmp_path / 'test.db'}"))


def count(client: TestClient, model: type) -> int:
    with client.app.state.sessions() as db:
        return db.scalar(select(func.count()).select_from(model))


def post(client: TestClient, key: str, body: dict = BODY):
    return client.post("/bookings", json=body, headers={"Idempotency-Key": key})


def test_same_key_twice_gives_one_payment(client: TestClient) -> None:
    first = post(client, "key-1")
    second = post(client, "key-1")

    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert count(client, Payment) == 1


def test_same_key_different_body_is_rejected(client: TestClient) -> None:
    post(client, "key-1")
    response = post(client, "key-1", {**BODY, "amount_cents": 9999})

    assert response.status_code == 422
    assert count(client, Payment) == 1


def test_same_key_in_progress_returns_409(client: TestClient) -> None:
    with client.app.state.sessions() as db:
        request_hash = hash_request(BookingRequest(**BODY))
        db.add(IdempotencyRecord(key="key-1", request_hash=request_hash, status=IN_PROGRESS))
        db.commit()

    response = post(client, "key-1")

    assert response.status_code == 409
    assert count(client, Payment) == 0


def test_parallel_requests_for_same_seat_give_one_booking(client: TestClient) -> None:
    keys = [f"key-{i}" for i in range(10)]
    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(lambda k: post(client, k), keys))

    codes = sorted(r.status_code for r in responses)
    assert codes == [201] + [409] * 9
    assert count(client, Booking) == 1
    assert count(client, Payment) == 1


def make_key_old(client: TestClient) -> None:
    """Pretend the first request started long ago."""
    with client.app.state.sessions() as db:
        db.execute(update(IdempotencyRecord).values(started_at=0))
        db.commit()


# Runs in its own process and dies like a killed server: no except, no finally.
KILLED_SERVER = """
import os, signal, sys
from fastapi.testclient import TestClient
from app import main
main.book_and_pay = lambda *args: os.kill(os.getpid(), signal.SIGKILL)
client = TestClient(main.create_app(sys.argv[1]))
client.post("/bookings", json={"show_id": 1, "seat": "A1", "user_id": 7, "amount_cents": 1500},
            headers={"Idempotency-Key": "key-1"})
"""


def test_key_left_by_a_killed_server_can_be_retried(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'test.db'}"
    repo = Path(main.__file__).parents[1]
    killed = subprocess.run([sys.executable, "-c", KILLED_SERVER, url], cwd=repo, check=False)
    assert killed.returncode == -signal.SIGKILL
    client = TestClient(create_app(url))

    assert post(client, "key-1").status_code == 409  # may still be running
    make_key_old(client)

    assert post(client, "key-1", {**BODY, "amount_cents": 9999}).status_code == 422
    assert post(client, "key-1").status_code == 201
    assert post(client, "key-1").headers["Idempotent-Replayed"] == "true"
    assert count(client, Payment) == 1


def test_only_one_retry_takes_over_an_old_key(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with client.app.state.sessions() as db:
        request_hash = hash_request(BookingRequest(**BODY))
        db.add(IdempotencyRecord(key="key-1", request_hash=request_hash, status=IN_PROGRESS))
        db.commit()
    make_key_old(client)
    runs = []
    book = main.book_and_pay
    monkeypatch.setattr(main, "book_and_pay", lambda *args: runs.append(1) or book(*args))

    with ThreadPoolExecutor(max_workers=10) as pool:
        codes = {r.status_code for r in pool.map(lambda _: post(client, "key-1"), range(10))}

    assert codes <= {201, 409}
    assert len(runs) == 1
    assert count(client, Payment) == 1


@pytest.mark.parametrize("first_request_then_crashes", [False, True])
def test_slow_first_request_cannot_spoil_the_retry(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, first_request_then_crashes: bool
) -> None:
    """The first request was slow, not dead. A retry took over and booked the seat."""
    book = main.book_and_pay

    def slow_book(*args):
        monkeypatch.setattr(main, "book_and_pay", book)
        make_key_old(client)
        assert post(client, "key-1").status_code == 201
        if first_request_then_crashes:
            raise RuntimeError("late crash")
        return book(*args)

    monkeypatch.setattr(main, "book_and_pay", slow_book)
    if first_request_then_crashes:
        with pytest.raises(RuntimeError):
            post(client, "key-1")
    else:
        assert post(client, "key-1").status_code == 201

    retry = post(client, "key-1")
    assert retry.status_code == 201
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert count(client, Payment) == 1
