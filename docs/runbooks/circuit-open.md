# SwitchyardCircuitOpen and SwitchyardNoHealthyProvider

**SwitchyardCircuitOpen**: a provider's circuit has been open or half-open for 2 minutes. After
five failures in a row the gateway stops calling it and sends one probe every 30 s.

**SwitchyardNoHealthyProvider** (critical): every target behind a route has an open circuit, so
its callers get `503 no_healthy_provider` with `retry-after`.

## Check

1. `curl -s http://<gateway>:8000/healthz` shows each circuit as `closed`, `half_open` or `open`.
   Each gateway replica keeps its own breakers, so check each replica.
2. The dashboard's **Circuit state** and **Provider attempts by outcome** show when it opened and
   why. A circuit that flips between open and half-open means the probes are still failing.
3. Follow [provider-failing](provider-failing.md) to find the cause.

## Fix

- The circuit closes by itself on the first successful probe, so a provider that recovers needs
  nothing from you.
- For `SwitchyardNoHealthyProvider`, add a target from another provider to the route in the
  routes file and restart the gateway, or tell the teams on that route.
- If a provider is down for a known long time, take it out of the aliases rather than let every
  replica keep probing it.
