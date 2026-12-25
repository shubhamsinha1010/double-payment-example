import asyncio
import time
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from redis.asyncio import Redis
from redis.asyncio.cluster import RedisCluster

from ticketing.config import Settings
from ticketing.errors import RateLimited, SeatLimitReached, SeatTaken
from ticketing.ids import HoldId

_LUA = Path(__file__).parent / "lua"

_ADMITTED, _RATE_LIMITED, _OVER_SEAT_CAP = 1, -1, -2
_TAKEN, _NEW, _ALREADY_HELD, _ALREADY_SOLD = 0, 1, 2, 3


@dataclass(frozen=True)
class Hold:
    id: HoldId
    status: Literal["held", "sold"]
    expires_in_ms: int | None
    created: bool


class SeatHolds:
    """Live seat state in Redis. The request stampede ends here and never reaches the database.

    A show's seats are spread over `buckets_per_show` hash tags, so one hot show lands on many
    cluster slots (and nodes) instead of one. A user's rate limit and seat cap share the user's
    own hash tag. Every Lua script touches keys of a single slot, which Redis Cluster requires.
    """

    def __init__(self, redis: Redis | RedisCluster, settings: Settings) -> None:
        self._redis = redis
        self._settings = settings
        # redis-py raises instead of waiting when its pool is empty. At peak, queue here instead.
        self._slots = asyncio.Semaphore(settings.redis_max_connections)
        self._admit = redis.register_script((_LUA / "admit.lua").read_text())
        self._hold = redis.register_script((_LUA / "hold.lua").read_text())
        self._extend = redis.register_script((_LUA / "extend.lua").read_text())
        self._release = redis.register_script((_LUA / "release.lua").read_text())

    def seat_key(self, show_id: int, seat: str) -> str:
        bucket = zlib.crc32(seat.encode()) % self._settings.buckets_per_show
        return f"{{show:{show_id}:{bucket}}}:seat:{seat}"

    async def hold(self, user_id: int, show_id: int, seat: str) -> Hold:
        s = self._settings
        now = int(time.time() * 1000)
        quota = _quota_key(user_id, show_id)

        async with self._slots:
            admitted = await self._admit(
                keys=[_rate_key(user_id), quota],
                args=[
                    s.rate_limit_window_ms,
                    s.rate_limit_requests,
                    now,
                    seat,
                    now + s.hold_ttl_ms,
                    s.max_seats_per_user,
                    s.quota_ttl_ms,
                ],
            )
            if admitted == _RATE_LIMITED:
                raise RateLimited()
            if admitted == _OVER_SEAT_CAP:
                raise SeatLimitReached()

            code, hold_id, ttl = await self._hold(
                keys=[self.seat_key(show_id, seat)],
                args=[user_id, str(HoldId.new(show_id, seat)), s.hold_ttl_ms],
            )
            if code == _TAKEN:
                await self._redis.zrem(quota, seat)
                raise SeatTaken()

        sold = code == _ALREADY_SOLD
        return Hold(
            id=HoldId.parse(hold_id),
            status="sold" if sold else "held",
            expires_in_ms=None if sold else int(ttl),
            created=code == _NEW,
        )

    async def extend(self, hold: HoldId, user_id: int) -> bool:
        async with self._slots:
            result = await self._extend(
                keys=[self.seat_key(hold.show_id, hold.seat)],
                args=[_held(user_id, hold), self._settings.payment_ttl_ms],
            )
        return result == 1

    async def release(self, hold: HoldId, user_id: int) -> None:
        async with self._slots:
            deleted = await self._release(
                keys=[self.seat_key(hold.show_id, hold.seat)], args=[_held(user_id, hold)]
            )
            if deleted:
                await self._redis.zrem(_quota_key(user_id, hold.show_id), hold.seat)

    async def forget(self, hold: HoldId, user_id: int) -> None:
        """Stop counting the seat towards the user's cap, unless they hold or bought it again."""
        async with self._slots:
            seat = await self._redis.get(self.seat_key(hold.show_id, hold.seat))
            if seat is not None and seat.split("|")[1] == str(user_id):
                return
            await self._redis.zrem(_quota_key(user_id, hold.show_id), hold.seat)

    async def mark_sold(self, hold: HoldId, user_id: int) -> None:
        async with self._slots:
            await self._redis.set(self.seat_key(hold.show_id, hold.seat), _sold(user_id, hold))
            await self._redis.zadd(
                _quota_key(user_id, hold.show_id), {hold.seat: float("inf")}
            )

    async def restore_sold(self, bookings: Iterable[tuple[HoldId, int]]) -> None:
        async with self._slots, self._redis.pipeline(transaction=False) as pipe:
            for hold, user_id in bookings:
                pipe.set(self.seat_key(hold.show_id, hold.seat), _sold(user_id, hold))
            await pipe.execute()


def _rate_key(user_id: int) -> str:
    return f"{{user:{user_id}}}:rate"


def _quota_key(user_id: int, show_id: int) -> str:
    return f"{{user:{user_id}}}:seats:{show_id}"


def _held(user_id: int, hold: HoldId) -> str:
    return f"H|{user_id}|{hold}"


def _sold(user_id: int, hold: HoldId) -> str:
    return f"S|{user_id}|{hold}"
