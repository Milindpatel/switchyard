# SwitchyardLimiterSaturated

More than a quarter of one team's requests have been refused by the rate limiter
(`429 rate_limit_exceeded`) for 10 minutes.

## Check

1. Is it one key or the whole team? `switchyard keys list --team <team>` shows each key's limits,
   and each `429` names the bucket that refused it in its message, for example
   `Rate limit reached for team search, requests per minute (limit 60)`.
2. Requests or tokens? A team under its request limit can still run out of tokens per minute
   with long prompts.
3. Is a client retrying without waiting? Every `429` carries `retry-after`; a client that ignores
   it turns one refusal into many.

## Fix

- Real traffic outgrew the limit: `switchyard teams set-limits <team> --rpm <n> --tpm <n>`.
  Limits apply at once across every replica.
- A misbehaving client: lower that key's limit, or revoke it, and tell its owner to honour
  `retry-after`.
