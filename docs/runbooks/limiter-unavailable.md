# SwitchyardLimiterUnavailable

The gateway couldn't reach Redis, which holds the rate-limit buckets and the budget counters.

## What callers see

With the default `SWITCHYARD_RATE_LIMIT_FAIL_OPEN=true`, nothing: requests go through without a
rate limit, and budgets are checked against the database alone, which doesn't count calls still
in flight. With `false`, callers get `503 rate_limiter_unavailable`.

## Check

1. `redis-cli -u $SWITCHYARD_REDIS_URL ping` from the gateway's network.
2. The gateway's logs: `rate limiter unavailable` or `budget counters unavailable`.
3. A pool that is too small for the traffic looks the same: if Redis answers `PONG` but the logs
   say `No connection available`, raise `SWITCHYARD_REDIS_MAX_CONNECTIONS` or
   `SWITCHYARD_REDIS_POOL_TIMEOUT_S`.

## Fix

- Bring Redis back. The budget counters rebuild themselves from the database on the next call,
  so no spend is lost; rate-limit buckets start full.
- For a long outage where overspend matters more than availability, set
  `SWITCHYARD_RATE_LIMIT_FAIL_OPEN=false` and restart the gateway.
