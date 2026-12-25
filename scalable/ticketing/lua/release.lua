-- Delete the hold only if it is still ours. A plain DEL could free a seat that has
-- since expired and been taken by someone else.
-- KEYS[1] seat key. ARGV: expected value 'H|<user>|<hold_id>'
-- Returns 1 deleted, 0 not ours.

if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
