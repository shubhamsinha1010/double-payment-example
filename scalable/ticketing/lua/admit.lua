-- Per-user gate. Both keys share the user's hash tag, so this runs on one cluster slot.
-- KEYS[1] rate counter, KEYS[2] sorted set of the user's seats for this show (score = expiry ms)
-- ARGV: window_ms, max_requests, now_ms, seat, hold_expiry_ms, max_seats, quota_ttl_ms
-- Returns 1 admitted, -1 rate limited, -2 seat cap reached.

local hits = redis.call('INCR', KEYS[1])
if hits == 1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
if hits > tonumber(ARGV[2]) then
  return -1
end

redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', ARGV[3])
if not redis.call('ZSCORE', KEYS[2], ARGV[4]) and redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[6]) then
  return -2
end
redis.call('ZADD', KEYS[2], 'GT', ARGV[5], ARGV[4])
redis.call('PEXPIRE', KEYS[2], ARGV[7])
return 1
