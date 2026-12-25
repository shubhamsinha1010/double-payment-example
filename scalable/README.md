# Ticketing at 100k requests per second

The simple version in the parent folder works, but it puts every request on the database.
This version is built for a big sale: **100k booking requests per second, but only 80k seats**.

Main idea: **most requests should never reach the database.**
Only people who actually pay need a database row. That is at most 80k rows for the whole sale.
Everything else is answered by Redis in about a millisecond.

## The flow

```
POST /holds                     -> Redis only. "Is this seat free? Then it's yours for 10 min."
POST /holds/{hold_id}/payment   -> Database + payment partner. Only seat holders get here.
POST /webhooks/{partner}        -> Partner tells us how a payment ended.
Reconciler (background)         -> Finishes payments that got stuck.
```

### Step 1: hold a seat (the hot path)

Two Lua scripts run in Redis. Each one is **atomic**: Redis runs it from start to end
with no other command in the middle. So two buyers can never both get the same seat.

1. `admit.lua` runs in the user's own slot. It does a rate limit (10 req/s per user) and a seat cap (6 seats per user per show).
2. `hold.lua` runs in the seat's slot. If the seat key is empty, it saves `H|<user>|<hold_id>` with a 10-minute expiry.

No database. No locks. One network trip per script.

If the user doesn't pay, Redis **expires** the key and the seat is free again. No cleanup job is needed.

### Step 2: pay

1. Extend the hold so it doesn't expire while the card is being charged.
2. Insert a `payments` row with status `pending`. **The primary key is the hold id**, so a retry can never make a second row.
3. Charge the partner, **using the hold id as the partner's idempotency key**. If we send it twice, the partner charges once.
4. `finalize`: in one transaction, insert the `bookings` row and mark the payment `captured`.
5. Mark the seat as sold in Redis (`S|<user>|<hold_id>`, no expiry).

### The one id

The hold id looks like `<show_id>:<seat>:<random>`. The same id is:

- the hold in Redis
- the payment's primary key
- the booking's primary key
- the partner's idempotency key

Because the show id is inside it, a webhook or the reconciler can find the right database shard from the id alone.

## Why it holds up at 100k req/s

| Problem | What we do |
| --- | --- |
| 100k req/s hitting the database | Holds live in Redis. The database only sees people who pay (at most 80k rows). |
| One hot show stuck on one Redis node | A show's seats are spread over 64 hash-tag buckets, so they spread across the Redis Cluster nodes. |
| Lua scripts in Redis Cluster | Every script only touches keys with the same hash tag, which Redis Cluster requires. |
| One database is not enough | `ShardRouter` sends each show to one database. There are 1024 logical shards, mapped to however many real databases you have. |
| Bots and refresh spam | Per-user rate limit and seat cap, in the same Redis call. |
| Burst bigger than the connection pool | Requests wait for a free Redis connection instead of crashing. |
| Slow payment partner | At most N charges in flight per partner, with a timeout. A timeout leaves the payment `pending`, not failed. |
| Async/blocking code | Everything is `async`: FastAPI, `redis.asyncio`, SQLAlchemy with `asyncpg`. |

## How we stop double booking and double payment

These are the cases interviewers ask about. Each one has a test.

| What goes wrong | What happens |
| --- | --- |
| User taps "Hold" twice | The seat key is the idempotency key. Same user + same seat gets the same hold back. |
| User taps "Pay" ten times at once | One payment row (primary key), one charge (partner idempotency key), one booking. |
| Partner charges the card, but the reply is lost | Payment stays `pending`. The reconciler asks the partner using the same key, then finishes it. |
| Webhook arrives three times | `finalize` only moves a payment out of `pending` once. The other calls do nothing. |
| The charge succeeds after we already marked the payment `failed` | The seat may belong to someone else by then, so the buyer is **refunded automatically**. If the refund fails, the reconciler tries again. |
| Payment declined | Payment `failed`, and the seat is released so someone else can buy it. |
| Redis loses data while a payment is in flight, and someone else pays for the same seat | The database `UNIQUE(show_id, seat)` rule lets only one booking in. The other buyer is **refunded automatically**. |
| Redis node dies | `rebuild_seat_cache` copies every sold seat from the databases back into Redis. |
| Server crashes between "database saved" and "Redis updated" | `finalize` always syncs Redis from the database, so the next retry, webhook or reconcile fixes it. |

One case is not covered: a late charge whose webhook never arrives. The reconciler only looks at
`pending` and `refund_pending` payments, so nothing would notice it. A real system also compares
its payments with the partner's daily report.

**Redis is fast but not the source of truth. The database is.**
Redis decides who *gets to try* to pay. The database decides who *owns* the seat.

## Rough numbers

| Part | Load at peak | How many |
| --- | --- | --- |
| App (async FastAPI) | 100k req/s, about 2–3k req/s per core | about 40–50 cores, stateless, behind a load balancer |
| Redis Cluster | about 200k Lua calls/s (2 per hold) | about 6–8 primaries plus replicas |
| Postgres | at most 80k bookings in total. Even if they all sell in 1 minute, that's about 1.3k payments/s | a few shards, each with replicas |
| Payment partner | limited by the partner's own rate limit | per-partner concurrency limit |

Not in the code, but you would put these in front at a real sale:
- a **virtual waiting room** (let people in at a rate the system can take)
- a **CDN-cached seat map** (reads are much bigger than writes)
- **real auth** (`X-User-Id` stands in for a user id taken from a checked login token)

## Project layout

```
ticketing/
  main.py         FastAPI app and routes
  holds.py        Redis seat holds, rate limit, seat cap
  lua/            atomic Redis scripts
  checkout.py     pay, finalize, refund
  reconcile.py    fix stuck payments, rebuild Redis from the database
  db.py           shard router
  models.py       payments and bookings tables
  payments/       partner interface (one adapter per partner) + fake partner
  ids.py          the hold id
  config.py       settings from TICKETING_* env vars
tests/            30 tests, including a 1000-buyers-for-800-seats rush
loadtest/         Locust script for 100k buyers vs 80k seats
```

## Run it

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

pytest                                  # uses fakeredis + SQLite, no servers needed
```

With real Redis and two Postgres shards:

```bash
docker compose up -d

TEST_REDIS_URL=redis://localhost:6379/0 \
TEST_DB_URLS=postgresql+asyncpg://postgres:dev@localhost:5432/tickets_0,postgresql+asyncpg://postgres:dev@localhost:5433/tickets_1 \
pytest

TICKETING_DB_URLS=postgresql+asyncpg://postgres:dev@localhost:5432/tickets_0,postgresql+asyncpg://postgres:dev@localhost:5433/tickets_1 \
uvicorn --factory ticketing.main:create_app --workers 4
```

Try it:

```bash
curl -X POST localhost:8000/holds -H 'X-User-Id: 42' -H 'Content-Type: application/json' \
  -d '{"show_id": 1, "seat": "S1-7"}'
curl -X POST localhost:8000/holds/<hold_id>/payment -H 'X-User-Id: 42'
```
