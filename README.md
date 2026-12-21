# switchyard

[![CI](https://github.com/Milindpatel/switchyard/actions/workflows/ci.yml/badge.svg)](https://github.com/Milindpatel/switchyard/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**switchyard** is a self-hosted LLM gateway: one OpenAI-compatible endpoint that every app calls,
which will check the caller's team, enforce rate limits and budgets, pick a provider, fail over
when that provider breaks, and record tokens, cost and latency for every call.

It is being built in milestones. **Milestones 1 and 2 are done:** any OpenAI SDK client, and the
Anthropic SDK, get answers through it by changing only their base URL, from OpenAI, Anthropic,
Ollama or a built-in offline provider, streamed or not. Everything, tests included, runs without
an API key.

## Status

| # | Milestone | State |
|---|---|---|
| 1 | Proxy skeleton: `/v1/chat/completions`, `/v1/models`, `/healthz`, offline provider, Docker, CI | **done** |
| 2 | Real providers (OpenAI, Anthropic, Ollama) and streaming; `/v1/messages` pass-through | **done** |
| 3 | Teams and virtual keys | next |
| 4 | Rate limits: Redis token buckets per key and team | planned |
| 5 | Budgets: daily and monthly USD caps per team, reserve then settle | planned |
| 6 | Routing and failover: aliases, retries, circuit breakers | planned |
| 7 | Observability: OpenTelemetry, Prometheus, Grafana, alerts | planned |
| 8 | Integration demo with citewise and agentwatch behind the gateway | planned |
| 9 | Load, chaos and overhead benchmarks | planned |

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
switchyard serve                      # http://127.0.0.1:8000
```

Then use any OpenAI client:

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="unused-until-milestone-3")
reply = client.chat.completions.create(
    model="fake-small",
    messages=[{"role": "user", "content": "How long does a canary run?"}],
)
print(reply.choices[0].message.content, reply.usage)
```

For Anthropic models (see Providers below), the Anthropic SDK works the same way through the pass-through:

```python
import anthropic

client = anthropic.Anthropic(base_url="http://127.0.0.1:8000", api_key="unused-until-milestone-3")
# or leave the code alone and set ANTHROPIC_BASE_URL=http://127.0.0.1:8000
```

With Docker:

```bash
docker build -t switchyard:local .
docker run -p 8000:8000 switchyard:local
python scripts/smoke.py --url http://localhost:8000
```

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
| `SWITCHYARD_REQUEST_TIMEOUT_S` | `120` | Read timeout per provider call |

Listing models without the key stops start-up, so a missing secret shows at deploy time rather
than on every request. Each model belongs to one provider for now; aliases with ordered
fallbacks arrive in milestone 6.

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/chat/completions` | OpenAI Chat Completions, plain or streamed, to any provider |
| `POST` | `/v1/messages` | Anthropic Messages API, forwarded byte for byte to Anthropic models |
| `GET` | `/v1/models` | Every model the gateway serves, and which provider owns it |
| `GET` | `/healthz` | Liveness, version and configured providers |

Every response carries `x-request-id` (the caller's, if it sent one) and answers carry
`x-switchyard-provider`. `/v1/messages` answers errors in the Anthropic shape and everything else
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
sending anything returns a normal HTTP error, which is the last point where trying another
provider is safe. A provider that fails after the stream has started gets an `error` event in the
stream, as OpenAI sends it, and the SDK raises it; the gateway never retries a half-sent answer.

### Errors

| What happened | Status | `code` |
|---|---|---|
| Unknown model | `404` | `model_not_found` |
| Invalid request | `400` | none |
| Provider rejects the request | `400` | `provider_rejected`, with the provider's message |
| Request can't be translated for the provider | `400` | `unsupported_for_provider` |
| Provider rate limit | `429` | `rate_limited` |
| Provider overloaded or down | `503` | `provider_unavailable` |
| Provider 5xx | `502` | `provider_error` |
| Provider rejects the gateway's own key | `502` | `provider_auth_failed`, never shown as the caller's `401` |
| Provider timed out or unreachable | `504` / `502` | `timeout` / `provider_unreachable` |

On `/v1/messages`, Anthropic's own error body and `retry-after` pass through unchanged, except a
rejected gateway key, which becomes a `502`.

## The offline provider

`FakeProvider` answers deterministically, reports usage the way OpenAI counts it (about four
characters a token plus three tokens per message), honours `max_tokens` and
`max_completion_tokens` with `finish_reason: "length"`, and can inject faults on a fixed
schedule, so failure tests never flake.

| Variable | Default | Meaning |
|---|---|---|
| `SWITCHYARD_FAKE_MODELS` | `["fake-small","fake-large"]` | Models it serves (JSON list) |
| `SWITCHYARD_FAKE_LATENCY_MS` | `0` | Added delay per call |
| `SWITCHYARD_FAKE_FAIL_EVERY` | `0` | `N` makes every Nth call fail with `503`; `0` never fails |
| `SWITCHYARD_FAKE_FAIL_AFTER_CHUNKS` | `0` | `N` breaks every streamed answer after N chunks |

## Testing

```bash
ruff check . && ruff format --check .
mypy                     # strict
pytest                   # 68 tests
```

Provider adapters are tested through `httpx.MockTransport` with responses in each API's
documented shape, so no test needs a key or the network. The tests check what the gateway sends
(body, key, and the headers it must and must not forward), how it maps answers, usage, stop
reasons and every error class, and how streams behave when the provider fails before and after
the first byte. Both real SDKs drive the gateway: `openai` for plain and streamed completions
against OpenAI-style, Anthropic and offline providers, and `anthropic` for `messages.create` and
`messages.stream` through the pass-through.

CI runs all of that on Python 3.12 and 3.13, then builds the image, fails if its files grow past
200 MB, starts the container, waits for its health check and runs `scripts/smoke.py` with the
stock OpenAI SDK.

## What was and wasn't run

Run in December 2026 (Python 3.13, Docker 29.10):

- Lint, strict type-check and the 68 tests.
- The Docker build. The image holds 152 MB of files (234 MB per `docker image ls`), runs as a
  non-root user, reports healthy 1.6 to 3.3 s after `docker run` and used 43 to 61 MiB of
  memory at idle.
- `scripts/smoke.py` with the stock OpenAI SDK against the running container, plain and
  streamed.
- GitHub Actions on every push.

Not run: **no real OpenAI, Anthropic or Ollama call has gone through the gateway yet.** The
adapters are tested against mocked responses in each API's documented shape. A short live run
with real keys is planned for the benchmarks in milestone 9.

## License

MIT
