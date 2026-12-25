-- Keep a hold alive while the payment runs. If the hold already expired and nobody took
-- the seat, take it back. If someone else has it now, refuse.
-- KEYS[1] seat key. ARGV: expected value 'H|<user>|<hold_id>', ttl_ms
-- Returns 1 ok, 0 seat belongs to someone else.

local current = redis.call('GET', KEYS[1])
if not current or current == ARGV[1] then
  redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
  return 1
end
return 0
