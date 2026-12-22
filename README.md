# switchyard

[![CI](https://github.com/Milindpatel/switchyard/actions/workflows/ci.yml/badge.svg)](https://github.com/Milindpatel/switchyard/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**switchyard** is a self-hosted LLM gateway: one OpenAI-compatible endpoint that every app calls,
which checks the caller's team, enforces rate limits and budgets, picks a provider, fails over
when that provider breaks, and records tokens, cost and latency for every call.

It was built in nine milestones, **all done:** any OpenAI SDK client, and the
Anthropic SDK, get answers through it by changing only their base URL and key, from OpenAI,
Anthropic, Ollama or a built-in offline provider, streamed or not. Each caller holds a gateway
key that belongs to a team, never a provider key. The team and key decide which models it may
use and how many requests and tokens a minute it may send. Each team can have daily and monthly
dollar budgets, and every call is recorded with its cost for chargeback. Limits and budgets are
enforced in Redis across any number of gateway replicas. Callers can ask for an alias such as
`smart`, which tries an ordered list of providers, retries what is safe to retry, and skips a
provider whose circuit breaker is open. Every request is traced with OpenTelemetry, one span per
provider attempt, and counted in Prometheus metrics that feed a generated Grafana dashboard and
six alert rules, each with a promtool test and a runbook. Two existing apps,
[citewise](https://github.com/Milindpatel/citewise) and
[agentwatch](https://github.com/Milindpatel/agentwatch), run behind it in one Compose file with
no code changes, each as its own team. Everything, tests and that demo included, runs without a
provider API key.

## Status

| # | Milestone | State |
|---|---|---|
| 1 | Proxy skeleton: `/v1/chat/completions`, `/v1/models`, `/healthz`, offline provider, Docker, CI | **done** |
| 2 | Real providers (OpenAI, Anthropic, Ollama) and streaming; `/v1/messages` pass-through | **done** |
| 3 | Teams and gateway keys, model limits per team and key, `switchyard teams` and `keys` commands | **done** |
| 4 | Rate limits: Redis token buckets per key and team, Alembic migrations, Compose stack | **done** |
| 5 | Budgets: daily and monthly USD caps per team, reserve then settle; spend record and report | **done** |
| 6 | Routing and failover: aliases with ordered fallbacks, retries, timeouts, circuit breakers | **done** |
| 7 | Observability: OpenTelemetry traces, Prometheus metrics, generated Grafana dashboard, tested alerts, runbooks | **done** |
| 8 | Integration demo: citewise and agentwatch behind the gateway, one trace, spend per team, a provider outage they don't see | **done** |
| 9 | Overhead, chaos and accuracy benchmarks; results and design decisions below | **done** |

## Results

Measured in December 2026 on one 4-vCPU cloud VM (Intel Xeon at 2.3 GHz, 15 GB), with the load
generator, the gateway, PostgreSQL 17, Redis 7 and the provider stand-ins all on it, so the
absolute numbers are this machine's and the comparisons between rows are what matters. Every
number comes from a script in `bench/` and its JSON in `bench/results/`; CI runs a short version
of each on every push so they keep working.

### Overhead: what the gateway adds to a call

`bench/overhead.py` sends the same request 2,000 times straight to a provider stand-in that
answers in about a millisecond, then through the gateway to it, adding one feature at a time:

| Setup | p50 | p95 | p99 | Added at p50 | 32 at a time, req/s |
|---|---|---|---|---|---|
| Direct to the provider stand-in | 1.06 ms | 1.52 ms | 1.96 ms | | 537 |
| Gateway, no keys, limits or budgets | 2.86 ms | 3.91 ms | 4.83 ms | 1.8 ms | 403 |
| + gateway key and the usage record (PostgreSQL) | 4.78 ms | 6.03 ms | 6.99 ms | 3.7 ms | 191 |
| + rate limits and a budget in Redis | 6.26 ms | 7.86 ms | 9.12 ms | 5.2 ms | 175 |
| + tracing, exported over OTLP | 6.57 ms | 8.68 ms | 10.38 ms | 5.5 ms | 163 |

With everything on, the gateway adds **5.5 ms at p50 and 7.2 ms at p95** to a call. Against a
model call that takes half a second or more, that is around 1%. One gateway process with
everything on serves about 160 requests a second here; it scales out, since replicas share
only Redis and PostgreSQL.

The first run measured 6.9 ms at p50 for the key row and 107 requests a second with everything
on. A profile under load showed a third of the database time going to looking up the same key
on every request, and requests queueing for SQLAlchemy's default pool of five connections. The
gateway now remembers a valid key for 5 seconds (`SWITCHYARD_KEY_CACHE_S`; revoking a key takes
up to that long to apply) and keeps a pool of 20, which gave the numbers above: 52% more
throughput with everything on. The next cost is the usage record, one `INSERT` per call;
writing those in batches is the obvious next step.

### Chaos: one provider breaking, phase by phase

`bench/chaos.py` keeps 16 callers on the alias `fast` (a primary provider, then a backup) and
changes what the primary does every 20 seconds. Each fault phase starts from a closed circuit;
the last follows the outage straight on. Attempts time out after 1 s, and an open circuit
probes after 5 s rather than the default 30, so a phase is long enough to see it close.

| Phase | Requests | Answered | By the backup | p50 | p95 | Slowest | Circuit at the end |
|---|---|---|---|---|---|---|---|
| Baseline | 8,035 | 100% | 0% | 34 ms | 76 ms | 681 ms | closed |
| Primary 300 ms slower | 1,040 | 100% | 0% | 308 ms | 328 ms | 393 ms | closed |
| Primary fails 50% of calls | 6,102 | 100% | 99.0% | 35 ms | 146 ms | 935 ms | open |
| Primary hangs | 6,212 | 100% | 100% | 38 ms | 102 ms | 1,137 ms | open |
| Primary down (every call 503) | 8,030 | 100% | 100% | 34 ms | 78 ms | 287 ms | open |
| Primary recovers | 7,449 | 100% | 0.2% | 39 ms | 77 ms | 245 ms | closed |

**Every one of the 36,868 requests was answered**, through a slow, flaky, hung and dead primary.
A hang costs the few requests already in flight one timeout each (the slowest, 1.1 s); after
five failures in a row the circuit opens and the rest go straight to the backup. When the
primary recovers, the first probe closes the circuit within 5 s and only 0.2% of that phase
needed the backup. Being slow is not failing: the 300 ms phase stays on the primary, by design.

The 50% phase shows the cost of a breaker that counts failures in a row. At hundreds of
attempts a second, five failures in a row come within milliseconds, so a provider failing half
its calls is treated as down and 99% of traffic moves to the backup. That is the safe choice for
callers, but it gives up the half of the primary's answers that would have worked; a breaker
over a failure rate in a time window would keep sending it some traffic. See Design decisions.

### Accuracy: limits and budgets under a burst

`bench/accuracy.py` fires 2,000 requests, 64 at a time, at a real gateway process with Redis and
PostgreSQL:

- **Rate limit**: a team allowed 100 requests a minute got **111 answered and 1,889 refused**
  with `429` during a 7.6 s burst. The bucket refills one request every 0.6 s, so 12 more were
  fairly earned while the burst ran: none got through beyond the limit.
- **Budget**: a team with a **$0.50** daily cap had 160 calls answered and 1,840 refused with
  `402`, and spent **$0.481280. It never went over.** Each call reserves its worst case ($0.020004:
  its prompt plus all 20 tokens of `max_tokens`) before it runs and settles at its real cost
  ($0.003008) after, so the cap stopped $0.018720 short: less than one call's reservation.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
switchyard teams create search                     # a team, allowed every model
switchyard keys create search --name citewise      # prints a key once: sy-...
switchyard serve                                   # http://127.0.0.1:8000
```

Then use any OpenAI client:

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="sy-...")
reply = client.chat.completions.create(
    model="fake-small",
    messages=[{"role": "user", "content": "How long does a canary run?"}],
)
print(reply.choices[0].message.content, reply.usage)
```

For Anthropic models (see Providers below), the Anthropic SDK works the same way through the pass-through:

```python
import anthropic

client = anthropic.Anthropic(base_url="http://127.0.0.1:8000", api_key="sy-...")
# or leave the code alone and set ANTHROPIC_BASE_URL=http://127.0.0.1:8000
```

With Docker Compose (gateway, PostgreSQL for teams and keys, Redis for rate limits):

```bash
docker compose up -d --wait
docker compose exec gateway switchyard teams create search --rpm 60 --tpm 100000
docker compose exec gateway switchyard keys create search
```

The gateway image on its own:

```bash
docker build -t switchyard:local .
docker run -p 8000:8000 switchyard:local
docker exec <container> switchyard teams create search
docker exec <container> switchyard keys create search --quiet
python scripts/smoke.py --url http://localhost:8000 --key sy-...
```

In the image, teams and keys live in SQLite under `/data`; mount a volume there to keep them, or
set `SWITCHYARD_DATABASE_URL` to PostgreSQL.

With Prometheus, Grafana and Jaeger as well (see Observability below):

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d --wait
# Grafana http://localhost:3000, Prometheus http://localhost:9090, Jaeger http://localhost:16686
```

## Teams and gateway keys

Callers never see a provider key. Each caller gets a gateway key, which belongs to a team:

```bash
switchyard teams create search --models fake-small,fake-large      # leave --models out for all
switchyard keys create search --name citewise                        # shown once
switchyard keys create search --name nightly-eval --models fake-small --expires-days 30
switchyard keys list --team search
switchyard keys revoke sy-AbCd1234                                   # by the prefix in the list
switchyard teams set-models search --all
```

- **Either header works.** OpenAI SDKs send the key as `Authorization: Bearer`, the Anthropic
  SDK as `x-api-key`. On `/v1/messages` the gateway swaps it for its own Anthropic key, so a
  gateway key never reaches a provider.
- **Model limits narrow, never widen.** A team can be limited to some models, and a key to a
  subset of its team's. `/v1/models` lists only what the key may use, and any other model is a
  `403`, even one the gateway doesn't serve, so a restricted key learns nothing about the rest.
- **Only a hash is stored.** A key is `sy-` plus 256 random bits, printed once at creation. The
  database keeps its SHA-256 and the first 11 characters, which `keys list` shows so people can
  tell keys apart. A fast hash is the right choice for a random key: there is no weak password
  for a slow hash to protect, and every request pays for the lookup.
- **Revocation is immediate.** Each request checks the database, so a revoked or expired key
  fails on its next call. Unknown, revoked and expired keys get the same `401`, so nobody can
  probe which keys exist. `last_used_at` is written at most once a minute per key.
- **Teams carry the limits.** Rate limits and budgets (both below) attach to the same team and
  key records.

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHYARD_DATABASE_URL` | `sqlite:///./switchyard.db` | SQLite, or `postgresql+psycopg://user:pass@host/db` |
| `SWITCHYARD_REQUIRE_KEYS` | `true` | Set `false` only for local experiments: every caller is then unrestricted |
| `SWITCHYARD_DATABASE_POOL_SIZE` | `20` | Database connections per gateway process |
| `SWITCHYARD_KEY_CACHE_S` | `5` | How long a valid key is remembered; revoking a key or changing its team takes up to this long to apply. `0` looks every key up on every request |

The gateway runs its Alembic migrations at start-up, so upgrading is deploying the new image. A
database made by milestone 3, before migrations existed, is recognised and upgraded in place with
its teams and keys; a test builds exactly that database and checks it.

## Rate limits

Teams and keys can each have a limit on requests a minute (`rpm`) and tokens a minute (`tpm`).
Every limit that applies must have room: a key at 10 a minute in a team at 100 a minute stops at
10, and the team stops at 100 across all its keys.

```bash
switchyard teams set-limits search --rpm 600 --tpm 2000000
switchyard keys set-limits sy-AbCd1234 --rpm 60          # one noisy app, tighter than its team
switchyard teams set-limits search --rpm 0               # 0 removes a limit
```

- **Token buckets in Redis.** Each limit is a bucket holding a minute's allowance that refills
  continuously, so traffic is smoothed rather than reset on the minute. The check and the take
  for every bucket happen in one Lua script, so they are atomic across any number of gateway
  replicas: either every bucket has room and all are charged, or none is. Time comes from Redis,
  so replicas with drifting clocks agree.
- **Tokens are estimated, then settled.** A request reserves its estimated prompt size from each
  token bucket. When the answer is done, the gateway settles with the provider's real count,
  including streamed answers and the Anthropic pass-through, where it reads usage from the
  events as they are relayed. A failed call gives its tokens back. A long answer can leave a
  bucket in debt, so the next request waits; the debt never exceeds one minute's allowance.
- **Callers know where they stand.** A refused request gets `429` with `retry-after` in seconds,
  which both SDKs honour. Allowed requests carry OpenAI-style `x-ratelimit-limit-requests`,
  `x-ratelimit-remaining-requests` and the same for tokens, for the tightest bucket.
- **No limit, no Redis.** Teams and keys without limits never touch Redis.
- **When Redis is down,** the gateway lets requests through and logs it, by default: an outage
  in the limiter shouldn't become an outage for every app. Set
  `SWITCHYARD_RATE_LIMIT_FAIL_OPEN=false` to refuse with `503` instead.

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHYARD_REDIS_URL` | `redis://localhost:6379/0` | Where the buckets live |
| `SWITCHYARD_RATE_LIMIT_FAIL_OPEN` | `true` | Let requests through when Redis is unreachable |
| `SWITCHYARD_REDIS_MAX_CONNECTIONS` | `100` | Pool size per gateway process; a burst waits for a free connection |
| `SWITCHYARD_REDIS_TIMEOUT_S` | `1.0` | Connect and socket timeouts, so an outage is noticed fast |
| `SWITCHYARD_REDIS_POOL_TIMEOUT_S` | `10.0` | How long a request waits for a free pooled connection under load |

## Budgets and spend

Each team can have a daily and a monthly cap in US dollars (UTC days and calendar months), and
every call is recorded with what it cost, budget or not.

```bash
switchyard teams set-budget search --daily 50 --monthly 1000 --alert-percent 80
switchyard spend --days 30                 # per day, team and model: calls, tokens, dollars
switchyard spend --team search --days 1
switchyard prices                          # the price table in use
```

- **Prices are configuration.** A TOML file gives each model's price per million tokens for
  input, output, cache reads and cache writes. The bundled file prices only the offline models;
  for real providers, copy it, add the models you serve at their current list prices, and set
  `SWITCHYARD_PRICES_FILE`. Money is `Decimal` throughout, never a float.
- **Priced by the model that answered.** A provider may answer with a dated version of the
  model asked for, so the gateway prices the model in the response first and the requested one
  if only that is listed. Cache reads and writes are priced apart, from OpenAI's
  `cached_tokens` and Anthropic's `cache_read_input_tokens` and `cache_creation_input_tokens`.
- **Reserve, then settle.** Before calling the provider, a call reserves its worst case (its
  estimated prompt plus its `max_tokens` of output, or 1,024 if it sets none) against each budget,
  in one Lua script in Redis. If any budget can't take it, the call gets `402 budget_exceeded`
  with when the budget resets. When the answer is done, the reservation is settled to the real
  cost. Concurrent calls on any number of replicas can't all spend the same last dollar.
- **Overspend is bounded.** A reservation never takes a budget past its cap. The real cost can
  beat the reservation only if the prompt is longer than its estimate (about four characters a
  token) or a provider writes past `max_tokens`. So spend can pass a cap by at most that
  difference on the calls in flight when it is reached; with honest estimates it stays under,
  which the burst test checks with 200 parallel calls.
- **The database is the record, Redis is the counter.** Every completed call is a row in
  `usage_events` (team, key, model that answered, tokens by kind, cost), which `switchyard spend`
  reports from. If Redis loses a counter, from a restart or eviction, the gateway rebuilds it from
  that table before using it, so a restart doesn't reset anyone's budget.
- **Without Redis, the database still enforces.** If Redis is down, a team already at its cap is
  refused from the database alone, and other calls go through; calls in flight during the
  outage are counted once they are recorded.
- **A model with no price can't be used under a budget.** The gateway can't count what it can't
  price, so such a call gets `400 model_not_priced`. Teams without a budget can use it, and the
  call is recorded with its tokens and no cost.
- **An alert, once.** With `--alert-percent`, the gateway logs a warning the first time a team
  crosses that share of a budget in a period, once across all replicas. Milestone 7 turns this
  into a Prometheus alert.

Successful calls under a budget carry `x-switchyard-budget-remaining-daily` and `-monthly`.

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHYARD_PRICES_FILE` | bundled | TOML price table |
| `SWITCHYARD_BUDGET_DEFAULT_OUTPUT_TOKENS` | `1024` | Output reserved for a call that sets no `max_tokens` |

## Observability

### Traces

With `SWITCHYARD_OTLP_ENDPOINT` set (the observability Compose file points it at Jaeger), every
`/v1` request becomes a server span, and every provider attempt a client span under it, so a
trace shows each retry and failover in order:

```
POST /v1/chat/completions        switchyard.route=smart  gen_ai.provider.name=backup  switchyard.attempts=3
├─ chat p-small   ERROR          switchyard.attempt=1  error.type=provider_unavailable
├─ chat p-small   ERROR          switchyard.attempt=2  error.type=timeout
└─ chat b-small                  switchyard.attempt=3
```

A caller that sends `traceparent` (agentwatch does, through the Anthropic SDK) gets these spans
in its own trace, and the Anthropic pass-through sends the attempt's context on to Anthropic.
Spans use the OpenTelemetry GenAI attributes (`gen_ai.operation.name`, `gen_ai.provider.name`,
`gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens` and
`output_tokens`) plus the gateway's own: team, route, whether it was an alias, attempts and each
attempt's outcome. A server span ends with the last byte of a stream, not with its headers.

### Metrics

`GET /metrics` serves Prometheus text. Like `/healthz` it needs no key, so keep it on the
network your scraper uses.

| Metric | Labels | What it counts |
|---|---|---|
| `switchyard_requests_total` | route, team, status, code | Every `/v1` answer; `code` is the error code, `none` on success, `broken_stream` for a stream that failed part way |
| `switchyard_request_duration_seconds` | route, provider | To the last byte, streams included |
| `switchyard_time_to_first_token_seconds` | route, provider | Streams: request to the provider's first event |
| `switchyard_provider_attempts_total` | provider, outcome | Each call to a provider: `ok`, `rejected`, `rate_limited`, `timeout`, `server_error`, `unreachable`, `broken_stream` |
| `switchyard_request_attempts` | route | Attempts each answered request needed; above 1 is a retry or failover |
| `switchyard_circuit_state` | provider | 0 closed, 1 half-open, 2 open, read from the router at scrape time |
| `switchyard_circuit_opens_total` | provider | Times each circuit opened |
| `switchyard_tokens_total` | team, model, kind | Input, output, cache read and cache write tokens, by the model that answered |
| `switchyard_cost_usd_total` | team, model | Dollars, priced from the model that answered |
| `switchyard_budget_used_ratio` | team, period | Spent plus reserved, as a share of the budget, as of the team's last call |
| `switchyard_limiter_unavailable_total` | component | Calls where Redis was unreachable, so rate limits or budgets weren't fully enforced |
| `switchyard_requests_in_flight` | | Requests being answered now |

Teams are a label, capped at 200 distinct names (`SWITCHYARD_METRICS_MAX_TEAMS`); later ones
count as `other`, so a script creating teams can't flood Prometheus. Each process keeps its own
counters: run Prometheus against every replica and sum.

### Dashboard

`deploy/grafana/dashboards/switchyard.json` is written by `scripts/build_dashboards.py`, never by
hand: traffic, errors by code, latency, time to first token, provider attempts by outcome, the
share of requests that needed a retry or failover, circuit state, spend per team over 24 hours
and per hour by model, tokens, budget used, rate-limited share and Redis outages, filterable by
team. CI runs the script with `--check` and fails if the committed JSON has drifted, and a test
checks that every metric a panel queries is one the gateway exports.

### Alerts

`deploy/prometheus/alerts.yml` holds six alerts, each with a runbook in `docs/runbooks/`, and
`alerts.test.yml` tests each one firing and not firing with `promtool test rules`, in CI.

| Alert | Fires when | Severity |
|---|---|---|
| `SwitchyardProviderFailing` | Over half of a provider's calls fail for 5 min (rejected requests don't count) | warning |
| `SwitchyardCircuitOpen` | A circuit is open or probing for 2 min | warning |
| `SwitchyardNoHealthyProvider` | A route answered `503 no_healthy_provider` | critical |
| `SwitchyardBudgetBurn` | A team has used over 90% of a budget | warning |
| `SwitchyardLimiterSaturated` | Over a quarter of a team's requests are rate limited for 10 min | warning |
| `SwitchyardLimiterUnavailable` | Redis was unreachable, so limits weren't fully enforced | critical |

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHYARD_OTLP_ENDPOINT` | unset | OTLP/HTTP endpoint for traces, e.g. `http://jaeger:4318`; unset turns tracing off |
| `SWITCHYARD_METRICS_MAX_TEAMS` | `200` | Distinct team names kept as a metrics label |

## Integration demo

```bash
docker compose -f demo/docker-compose.yml up -d --build --wait
python demo/run.py
```

`demo/docker-compose.yml` starts the gateway with PostgreSQL, Redis, Prometheus, Grafana and
Jaeger, and two apps built straight from their own repositories:

| App | Team | Asks for | What changes in the app |
|---|---|---|---|
| [citewise](https://github.com/Milindpatel/citewise), a RAG question-answering API | `docs-search` | `fast` through `/v1/chat/completions` | `CITEWISE_OPENAI_BASE_URL`, `CITEWISE_OPENAI_API_KEY`, `CITEWISE_OPENAI_MODEL=fast` |
| [agentwatch](https://github.com/Milindpatel/agentwatch), a traced research agent | `research-agent` | `smart` through `/v1/messages` | `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`, `AGENT_MODEL=smart` |

Neither app's code changes: both already read their model endpoint and key from settings. A
one-shot `bootstrap` container creates the two teams with daily budgets and writes each app a
fresh gateway key on a shared volume, which the app reads at start-up. Two small stand-ins in
`demo/mock_providers.py` play OpenAI and Anthropic, so no key is needed: the OpenAI one answers
from the first passage citewise sends, and the Anthropic one walks agentwatch's tool loop
(search the notes, read the top hit, answer from it with a citation), with usage numbers sized
from each request. The routes are `fast = openai/mock-chat, then the built-in fake-small` and
`smart = anthropic/claude-opus-5-5`.

`demo/run.py` then:

1. Loads citewise's sample handbook.
2. Asks citewise four questions and agentwatch three, each agentwatch question under a
   `traceparent` of its own.
3. Stops the OpenAI stand-in and asks citewise four more. All four are answered: the gateway
   fails over to `fake-small`, and after five failures in a row it opens the circuit and stops
   trying the stopped provider. citewise sees `200` every time.
4. Prints what the gateway saw, per provider and outcome, and `switchyard spend` per team.
5. Checks that agentwatch's own spend, from its metrics, and the gateway's spend for
   `research-agent` agree, which they do because the demo prices file uses agentwatch's figures
   for `claude-opus-5-5`.
6. Fetches one trace from Jaeger and checks it holds spans from both services: agentwatch's
   `agent.run`, its tool calls and model calls, and under each model call the gateway's
   `POST /v1/messages` and its `chat claude-opus-5-5` attempt. It prints the link.

It exits non-zero if any of that fails, and CI runs it on every push. A run looks like this:

```
4. Stop the OpenAI stand-in and keep asking citewise
    200  How long does just-in-time production database access last  Offline answer from fake-small. ...
  ok   citewise kept answering with its provider down
5. What the gateway saw
    openai     attempts: ok 4, unreachable 5
    fake       attempts: ok 4
    anthropic  attempts: ok 9
    openai circuit: open
6. Spend per team, from the gateway's own records
    day         team            model            calls  tokens  cost_usd
    2026-12-22  docs-search     fake-small       4      1943    0.002814
    2026-12-22  docs-search     mock-chat        4      1294    0.000610
    2026-12-22  research-agent  claude-opus-5-5  9      5756    0.016691
    research-agent: gateway counted $0.016691, agentwatch counted $0.016691
7. One trace from the caller through agentwatch and the gateway
    15 spans from agentwatch, switchyard
    http://localhost:16686/trace/02e96b8ff71368d4c89fe34bffcc28bc
```

The answers after the outage come from the offline fallback, so they are placeholders rather
than real answers; what the demo shows is that citewise never sees the outage. In Grafana
(`http://localhost:3000`) the same run shows both teams' spend and the failover, and Prometheus
has `SwitchyardProviderFailing` and `SwitchyardCircuitOpen` pending.

citewise and agentwatch are built from `main`; set `CITEWISE_REF` and `AGENTWATCH_REF` to pin a
branch or tag. Ports: gateway 8000, citewise 8001, agentwatch 8002.

## Providers

A provider is turned on by listing the models it should serve. Lists are JSON.

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHYARD_OPENAI_API_KEY` | unset | Required when OpenAI models are listed |
| `SWITCHYARD_OPENAI_MODELS` | `[]` | Models to send to OpenAI |
| `SWITCHYARD_OPENAI_BASE_URL` | `https://api.openai.com/v1` | Any OpenAI-compatible server (vLLM, LM Studio) |
| `SWITCHYARD_ANTHROPIC_API_KEY` | unset | Required when Anthropic models are listed |
| `SWITCHYARD_ANTHROPIC_MODELS` | `[]` | Models to send to Anthropic |
| `SWITCHYARD_ANTHROPIC_DEFAULT_MAX_TOKENS` | `4096` | Used when an OpenAI-format caller sends no `max_tokens` |
| `SWITCHYARD_OLLAMA_MODELS` | `[]` | Models to send to Ollama (no key) |
| `SWITCHYARD_OLLAMA_BASE_URL` | `http://localhost:11434/v1` | Ollama's OpenAI-compatible endpoint |
| `SWITCHYARD_REQUEST_TIMEOUT_S` | `120` | Longest a non-streamed attempt may take before it is tried elsewhere |

Listing models without the key stops start-up, so a missing secret shows at deploy time rather
than on every request. Each model name belongs to one provider; to send the same work to
several, give them an alias.

## Routing and failover

An alias is a name callers use instead of a model. It maps to an ordered list of
`provider/model` targets in a TOML file:

```toml
# examples/routes.toml, which the Compose stack mounts
[aliases]
fast = ["fake/fake-small"]
smart = ["fake/fake-large", "fake/fake-small"]
# with real providers: smart = ["anthropic/claude-sonnet-4-5", "openai/gpt-4.1"]
```

```bash
SWITCHYARD_ROUTES_FILE=examples/routes.toml switchyard routes
# fast    fake/fake-small
# smart   fake/fake-large -> fake/fake-small
```

The file is checked at start-up: an alias that shares a model's name, or a target whose provider
isn't configured or doesn't serve that model, stops the gateway, and `switchyard routes` exits
non-zero for the same mistakes, so a route change can be checked in CI before it ships. A team
granted an alias (`--models smart`) may use every target behind it without being granted each.
A plain model name still works and is a route of one.

The router tries each target in order:

| The attempt | What the router does |
|---|---|
| Answers | Returns it, with `x-switchyard-provider`, `-model` and `-attempts` saying who answered and after how many tries |
| Times out, `5xx`, unreachable | Retries once on the same target after a short backoff (100 ms, doubled, with jitter), then moves on |
| `429` from the provider | Moves to the next target at once: retrying a throttling provider only adds to its load |
| `4xx` the provider blames on the request | Returns it at once. Every other provider would refuse it too |
| Fails after a stream has started | Never retried: the caller already has half an answer. An `error` event ends the stream |

At most four attempts are made per request. A stream's attempt ends at the provider's first
event, so a stream that hasn't started within 30 s is abandoned and tried on the next target;
that is the last moment a retry is invisible to the caller. Retries never count against the
caller's rate limit: one request takes one permit however many attempts it needs.

**Circuit breakers.** After five failures in a row, a provider's circuit opens and the router
skips it, so callers stop paying a timeout each to learn it is down. After 30 s one request is
let through as a probe: success closes the circuit, failure opens it for another 30 s. A
provider that answers with a bad-request error counts as healthy, since it did answer. When
every target's circuit is open the gateway answers `503 no_healthy_provider` with `retry-after`
set to when the first probe is due. `/healthz` shows each circuit's state. Breakers live in each
gateway process rather than in Redis: every replica learns a provider is down from its own
traffic within a few requests, and a Redis outage can't take routing down with it.

**Budgets follow the route.** Any target might answer, so a call is reserved at the price of the
dearest model on its route, then settled at the price of the model that actually answered, and
recorded under that model and provider.

**The Anthropic pass-through** fails over between the Anthropic targets of an alias only, since
other providers don't speak its API. For a target other than the requested model, only the
`model` field of the body is rewritten. If every target refuses, the caller gets the last
provider's own error body.

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHYARD_ROUTES_FILE` | unset | TOML file of aliases; unset means no aliases |
| `SWITCHYARD_RETRY_ATTEMPTS_PER_TARGET` | `2` | Tries on one target before the next (2 is one retry) |
| `SWITCHYARD_RETRY_MAX_ATTEMPTS` | `4` | Tries in all for one request |
| `SWITCHYARD_RETRY_BACKOFF_MS` | `100` | First backoff on a target, doubled each retry, capped at 2 s |
| `SWITCHYARD_FIRST_BYTE_TIMEOUT_S` | `30` | How long a stream may take to start before it is tried elsewhere |
| `SWITCHYARD_BREAKER_FAILURE_THRESHOLD` | `5` | Failures in a row that open a provider's circuit |
| `SWITCHYARD_BREAKER_OPEN_S` | `30` | How long the circuit stays open before a probe |

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/chat/completions` | OpenAI Chat Completions, plain or streamed, to any provider |
| `POST` | `/v1/messages` | Anthropic Messages API, forwarded byte for byte to Anthropic models |
| `GET` | `/v1/models` | Every model and alias the caller may use, and which provider owns each |
| `GET` | `/healthz` | Liveness, version, providers, aliases and each provider's circuit |
| `GET` | `/metrics` | Prometheus metrics, no key needed |

Every `/v1` call needs a gateway key; `/healthz` does not. Every response carries
`x-request-id` (the caller's, if it sent one) and answers carry `x-switchyard-provider`,
`x-switchyard-model` and `x-switchyard-attempts`. `/v1/messages` answers errors in the Anthropic shape and everything else
in the OpenAI shape, so both SDKs raise their usual exception types.

### How requests reach each provider

- **OpenAI and Ollama** get the request nearly as sent: extra fields such as `tools`, `seed` and
  `response_format` pass through, and tool calls in the answer come back untouched. The
  gateway's key replaces the caller's.
- **Anthropic through `/v1/chat/completions`** is translated: system and developer messages
  become the system prompt, turns from the same role are merged, `stop` becomes
  `stop_sequences`, `max_tokens` gets a default, and stop reasons map back (`max_tokens` to
  `length`, `refusal` to `content_filter`). Tools, tool messages, images and a temperature above
  1 are refused with a clear `400`; use `/v1/messages` for those.
- **Anthropic through `/v1/messages`** is a pass-through: the body is forwarded byte for byte,
  so thinking, prompt caching, tools and betas all work. `anthropic-version`, `anthropic-beta`,
  `traceparent` and `tracestate` are forwarded; the caller's `x-api-key`, `authorization` and
  any other header are not.

Usage is the provider's own count. For Anthropic, prompt tokens include cache writes and cache
reads, since all three are billed as input.

### Streaming

`stream: true` returns OpenAI-style server-sent events from every provider, ending in
`data: [DONE]`. The gateway always asks OpenAI-compatible providers for the usage chunk, because
budgets (milestone 5) need it, and passes it on only when the caller asked with
`stream_options.include_usage`.

The gateway waits for the provider's first event before it answers. A provider that fails before
sending anything is retried or failed over like any other call, because that is the last point
where trying another provider is safe. A provider that fails after the stream has started gets an `error` event in the
stream, as OpenAI sends it, and the SDK raises it; the gateway never retries a half-sent answer.

### Errors

| What happened | Status | `code` |
|---|---|---|
| No gateway key | `401` | `missing_api_key` |
| Unknown, revoked or expired gateway key | `401` | `invalid_api_key` |
| Key may not use the model | `403` | `model_not_allowed` |
| Team or key over its per-minute limit | `429` + `retry-after` | `rate_limit_exceeded` |
| One request bigger than a whole minute's token allowance | `413` | `request_exceeds_limit` |
| Team at its daily or monthly budget | `402` | `budget_exceeded` |
| Model has no price, and the team has a budget | `400` | `model_not_priced` |
| Redis down, and the gateway set to refuse | `503` | `rate_limiter_unavailable` |
| Unknown model or alias | `404` | `model_not_found` |
| Every provider on the route has an open circuit | `503` + `retry-after` | `no_healthy_provider` |
| Invalid request | `400` | none |
| Provider rejects the request | `400` | `provider_rejected`, with the provider's message |
| Request can't be translated for the provider | `400` | `unsupported_for_provider` |
| Provider rate limit | `429` | `rate_limited` |
| Provider overloaded or down | `503` | `provider_unavailable` |
| Provider 5xx | `502` | `provider_error` |
| Provider rejects the gateway's own key | `502` | `provider_auth_failed`, never shown as the caller's `401` |
| Provider timed out or unreachable | `504` / `502` | `timeout` / `provider_unreachable` |

The provider errors are what the caller gets once every target on the route has failed: the
last one's.

On `/v1/messages`, Anthropic's own error body and `retry-after` pass through unchanged, except a
rejected gateway key, which becomes a `502`.

## The offline provider

`FakeProvider` answers deterministically, reports usage the way OpenAI counts it (about four
characters a token plus three tokens per message), honours `max_tokens` and
`max_completion_tokens` with `finish_reason: "length"`, and injects faults from a script, so
each failure test says exactly which attempt fails and how, and never flakes. Each call takes
the next fault from `SWITCHYARD_FAKE_FAULTS` (or `faults=` in tests), then answers normally once
the script runs out: `timeout` (hangs until the gateway gives up), `429`, `500`, `503`, `400`,
and `midstream` (the stream breaks after its first chunk).

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHYARD_FAKE_MODELS` | `["fake-small","fake-large"]` | Models it serves (JSON list) |
| `SWITCHYARD_FAKE_LATENCY_MS` | `0` | Added delay per call |
| `SWITCHYARD_FAKE_FAIL_EVERY` | `0` | `N` makes every Nth call fail with `503`; `0` never fails |
| `SWITCHYARD_FAKE_FAIL_AFTER_CHUNKS` | `0` | `N` breaks every streamed answer after N chunks |
| `SWITCHYARD_FAKE_FAULTS` | `[]` | A script of faults for the next calls, e.g. `["503","500","ok","midstream"]` |

## Design decisions

- **Why not LiteLLM?** Open-source gateways such as LiteLLM, Portkey and Envoy AI Gateway already
  do this, with far more providers, and a team that needs a gateway should start with one of
  them. This repository exists to show the internals and the trade-offs: what an atomic limit
  looks like, why a retry is only safe before the first byte, and what a budget can promise.
- **Python and FastAPI**, like the other repositories it sits in front of. The overhead
  benchmark is the test of that choice: 1.8 ms as a plain proxy and 5.5 ms with every check on,
  most of it database and Redis round trips rather than Python. A Go rewrite of the hot path
  would not move those.
- **Reserve, then settle**, for both token limits and budgets. A call's cost isn't known until
  it finishes, so it takes its worst case first in one atomic Redis script and gives back the
  difference after. Parallel calls therefore never overspend, and the price is stopping up to
  one reservation short of a cap.
- **Retry before the first byte, never after.** Once a stream has started, the caller has half
  an answer; a retry would send a second one after it. The gateway waits for the provider's
  first event before it answers, which is the last moment a retry is invisible.
- **Circuit breakers in each process**, not in Redis. Each replica learns that a provider is down
  from its own traffic within five requests, and a Redis outage can't take routing down with
  it. The breaker counts failures in a row, which is simple to reason about but, as the chaos
  run shows, treats a provider failing half its calls as down at high traffic; a failure-rate
  window would be the next refinement.
- **Fail open when Redis is down**, by default, and say so: requests go through with a logged
  warning, a metric and a critical alert, and budgets fall back to the database. A team that
  would rather refuse calls than overspend sets `SWITCHYARD_RATE_LIMIT_FAIL_OPEN=false`.
- **Price from the model that answered**, not the one asked for, because aliases and dated model
  versions mean they differ. An alias reserves at its dearest target.
- **The alias is the grant.** A team allowed `smart` may use every target behind it, so a route
  change is one reviewed edit to the routes file, not a change to every team.
- **TOML for routes and prices**, where the plan said YAML: Python reads TOML with the standard
  library, so the gateway needs no YAML parser, and a bad file stops start-up with the line
  that's wrong.
- **Keys remembered for 5 seconds.** The benchmark showed the per-request key lookup was the
  biggest single cost; caching valid keys briefly cut it, at the price of a revoked key working
  for up to 5 more seconds. `SWITCHYARD_KEY_CACHE_S=0` turns it off.

## Testing

```bash
ruff check . && ruff format --check .
mypy                     # strict
pytest                   # 195 tests (one needs real Redis); 297 with both variables below set
python scripts/build_dashboards.py --check
python bench/overhead.py && python bench/chaos.py   # add --quick for short runs
SWITCHYARD_BENCH_REDIS_URL=redis://localhost:6379/0 python bench/accuracy.py
promtool test rules deploy/prometheus/alerts.test.yml   # or through the prom/prometheus image
```

Two variables add real services to the run: `SWITCHYARD_TEST_DATABASE_URL` (PostgreSQL) and
`SWITCHYARD_TEST_REDIS_URL` (Redis). Without them the key tests use SQLite and the limiter tests
use fakeredis, which runs the same Lua scripts.

Provider adapters are tested through `httpx.MockTransport` with responses in each API's
documented shape, so no test needs a key or the network. The tests check what the gateway sends
(body, key, and the headers it must and must not forward), how it maps answers, usage, stop
reasons and every error class, and how streams behave when the provider fails before and after
the first byte. Both real SDKs drive the gateway: `openai` for plain and streamed completions
against OpenAI-style, Anthropic and offline providers, and `anthropic` for `messages.create` and
`messages.stream` through the pass-through, including their own exception types for a missing,
wrong or restricted key.

The limiter tests cover each bucket, team and key limits together, a refused request taking
nothing, settling up and down, the debt floor, refill, the `413`, and Redis outages both ways.
The burst test fires 300 requests at once at a key limited to 50 a minute and checks that 50 get
through, plus at most the one or two the bucket refills while the burst runs. On real Redis it
found a bug: redis-py's default async pool raises "Too many connections" when a burst exceeds
it, and with the limiter failing open, that let the whole burst through. The gateway now uses a
blocking pool, so a burst waits for a connection instead. A slower CI runner then found the
same failure one step on: the wait for a free connection shared the 1 s socket timeout, and
requests that gave up were let through. That wait is now its own setting
(`SWITCHYARD_REDIS_POOL_TIMEOUT_S`, 10 s), and a test sends 200 requests through a pool of two.

The budget tests pin down the arithmetic they rely on, then cover the cap with reservation and
settle, the remaining-budget headers, failed calls costing nothing, streams and the Anthropic
pass-through priced with cache reads and writes apart, a budget surviving `FLUSHDB`, the
database enforcing the cap with Redis down, the alert firing once, and a burst of 200 parallel
calls whose real spend never passes the cap.

The failover tests inject one fault at a time and check where each request lands and after how
many attempts: a `5xx` retried on the same provider, two failing over, a `429` moving on at
once, a `400` going nowhere else, a hung provider cut off by the timeout, a stream failing over
before its first byte or after a slow start, a stream that breaks mid-way never retried (and the
OpenAI SDK raising it), every target failing, a circuit opening, being skipped, probed and
closing on a fake clock, `503 no_healthy_provider` with the right `retry-after`, alias grants,
budgets reserved at the dearest target and charged at the one that answered, and the
pass-through failing over between two Anthropic accounts with only the model rewritten.

The observability tests read `/metrics` the way Prometheus does and check each counter after a
call, a failover, an open circuit, an error, a stream and a broken stream; budgets and Redis
outages showing up; the team label cap; and traces from an in-memory exporter: the server span
joining the caller's `traceparent`, one client span per attempt with the failures marked, and
the pass-through sending Anthropic the attempt's own span as parent.

CI runs all of that on Python 3.12 and 3.13 with PostgreSQL 17 and Redis 7 services. Then it
checks the dashboard against its script, runs `promtool check rules` and `promtool test rules`,
builds the image, fails if its files grow past 210 MB, starts the Compose stack, creates a team and
a key inside it with the `switchyard` command, runs `scripts/smoke.py` with the stock OpenAI SDK,
checks that a team limited to 3 requests a minute gets `200 200 200 429`, and that a team with a
$0.01 daily budget gets `200` for a call that can fit and `402` for one that can't, then prints
`switchyard spend` into the job summary. Last it prints `switchyard routes` and checks that a
team granted only `smart` is answered by `fake-large`, the alias's first target, and that
`/metrics` counted that request. A separate `demo` job builds citewise and agentwatch from their
repositories, starts the integration demo and runs `demo/run.py`.

## What was and wasn't run

Run in December 2026 (Python 3.13, Docker 29.10, PostgreSQL 17, Redis 7):

- Lint, strict type-check and the 297 tests on PostgreSQL and real Redis, more than once to
  check the timing-sensitive ones for flakiness.
- The Docker build. The image holds 200 MB of files. Milestone 7's OpenTelemetry SDK and OTLP
  exporter (with protobuf and requests) added 9 MB; dropping uvicorn's `[standard]` extras that
  the gateway never used (websockets, file watching, `.env` and YAML loading) took 4 MB back,
  and the CI budget went from 200 to 210 MB. The database, migration and Redis libraries account
  for most of the growth since milestone 1's 152 MB. It runs as a non-root user and reports healthy a few
  seconds after start.
- The Compose stack: the smoke test with a key made by `switchyard keys create`; a team at 3
  requests a minute getting `200 200 200 429` with `retry-after: 20`; a $0.01 daily budget
  giving `200 402` and a `switchyard spend` row of $0.000320; and, with Redis stopped, requests
  let through with a logged warning, as the rate limiter's fail-open default says.
- Routing in the same stack: `switchyard routes` listing the example aliases, a team granted only
  `smart` answered by `fake-large` and refused `fake-small` with `403`, and, with
  `SWITCHYARD_FAKE_FAULTS='["503","503"]'`, `smart` answered by `fake-small` with
  `x-switchyard-attempts: 3` after one retry and one failover.
- The observability stack (Prometheus 3.5, Grafana 12.2, Jaeger 2.11): after 30 requests,
  Prometheus scraping the gateway with all ten rules loaded and healthy, Grafana serving the
  generated dashboard with its Prometheus data source answering, and Jaeger holding the traces,
  one of them under a `traceparent` sent with the requests. `promtool test rules` passes.
- The integration demo, twice in a row: every check passing, citewise answering all eight
  questions with its provider stopped for the last four, agentwatch's and the gateway's spend
  for `research-agent` identical on each run (for example $0.016691), one 15-span trace across both services,
  both Prometheus targets up, and the provider and circuit alerts pending during the outage.
- The three benchmarks in full, with the results in Results above and `bench/results/`: the
  overhead run before and after the key cache, the chaos run, and the accuracy run on PostgreSQL
  and Redis.
- GitHub Actions on every push, including short runs of the three benchmarks and the whole
  integration demo.

Not run:

- **No real OpenAI, Anthropic or Ollama call has gone through the gateway.** The adapters are
  tested against mocked responses in each API's documented shape, the benchmarks and the demo
  use stand-ins, and costs come from the demo and test price tables, not a live bill. A short
  run with real keys would confirm the adapters and the prices against real answers.
- **Several gateway replicas behind a load balancer.** The design keeps all shared state in
  Redis and PostgreSQL and the tests cover the atomic scripts, but the benchmarks ran one
  process.
- **A long soak test.** The longest run was the two-minute chaos run; memory and connection
  use over hours weren't measured.

## License

MIT
