-- Take a seat if it is free. The seat key is the idempotency key: the same user asking again
-- gets their existing hold back instead of a second one.
-- KEYS[1] seat key. Value is 'H|<user>|<hold_id>' (held, has TTL) or 'S|<user>|<hold_id>' (sold, no TTL).
-- ARGV: user_id, new_hold_id, ttl_ms
-- Returns {code, hold_id, ttl_ms}: 1 new hold, 2 caller already holds it, 3 caller already bought it, 0 taken.

local current = redis.call('GET', KEYS[1])
if not current then
  redis.call('SET', KEYS[1], 'H|' .. ARGV[1] .. '|' .. ARGV[2], 'PX', ARGV[3])
  return {1, ARGV[2], tonumber(ARGV[3])}
end

local state, owner, id = string.match(current, '^(%u)|([^|]+)|(.+)$')
if owner ~= ARGV[1] then
  return {0, '', 0}
end
if state == 'S' then
  return {3, id, -1}
end
return {2, id, redis.call('PTTL', KEYS[1])}
