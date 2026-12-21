# SwitchyardProviderFailing

More than half of the gateway's calls to one provider have failed for 5 minutes, at a rate above
one call every 20 s. Rejected requests (a `4xx` the provider blames on the request) don't count:
they mean the provider is up.

## What callers see

Callers of an alias with a healthy fallback mostly see slower answers: each failed attempt costs
a timeout or an error, then a retry. Callers who ask for that provider's model by name, or of an
alias with no other target, see the errors.

## Check

1. Which outcome dominates? On the dashboard, **Provider attempts by outcome**:
   - `timeout`: the provider is slow or hanging. Compare its time to first token with other
     providers.
   - `rate_limited`: the gateway's own account is over the provider's limit. That is a quota
     problem, not an outage.
   - `server_error` or `unreachable`: an outage, or a network problem between the gateway and the
     provider.
2. The provider's status page.
3. The gateway's logs: every failed attempt is logged with the provider, route and error code.
   `docker compose logs gateway | grep "attempt"`
4. A trace in Jaeger for a slow request: each attempt is a `chat <model>` span with
   `error.type`.

## Fix

- **Outage**: nothing to change if every alias using the provider has a fallback; the circuit
  breaker will open and skip it (see [circuit-open](circuit-open.md)). If an alias has no other
  target, add one in the routes file and restart the gateway.
- **Rate limited**: ask the provider for more quota, move some traffic to another target by
  reordering the alias, or lower the teams' limits so the gateway refuses the excess itself.
- **Timeouts**: if the provider is up but slow, `SWITCHYARD_REQUEST_TIMEOUT_S` and
  `SWITCHYARD_FIRST_BYTE_TIMEOUT_S` decide how long each attempt waits before the next target.
