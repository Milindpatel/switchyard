# SwitchyardBudgetBurn

A team has spent or reserved more than 90% of its daily or monthly budget. At 100% the gateway
refuses its calls with `402 budget_exceeded` until the budget resets: midnight UTC for daily,
the 1st of the month for monthly.

## Check

1. What is it spending on? `switchyard spend --team <team> --days 2`, or the dashboard's
   **Spend per hour by team and model**.
2. Is the spend new? A step change usually means a new feature, a model change (an alias now
   landing on a dearer target after a failover) or a client in a retry loop.
3. The figure includes reservations for calls in flight, so it can be a little above what
   `switchyard spend` shows until those calls settle.

## Fix

- Spending as planned: raise the budget with
  `switchyard teams set-budget <team> --daily <usd>` (or `--monthly`). It applies at once.
- A runaway client: revoke its key with `switchyard keys revoke <prefix>`, or lower its key's
  rate limit with `switchyard keys set-limits`.
- Expensive failovers: check [provider-failing](provider-failing.md); if the dearer model is
  answering because the first target is down, the spend falls back once it recovers.
