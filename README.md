# switchyard

[![CI](https://github.com/Milindpatel/switchyard/actions/workflows/ci.yml/badge.svg)](https://github.com/Milindpatel/switchyard/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**switchyard** is a self-hosted LLM gateway: one OpenAI-compatible endpoint that every app calls,
which will check the caller's team, enforce rate limits and budgets, pick a provider, fail over
when that provider breaks, and record tokens, cost and latency for every call.

It is being built in milestones. **Milestone 1 is done:** a working proxy in front of an offline
provider, so any OpenAI SDK client gets an answer by changing only its base URL, with no API key
and no network.

## Status

| # | Milestone | State |
|---|---|---|
| 1 | Proxy skeleton: `/v1/chat/completions`, `/v1/models`, `/healthz`, offline provider, Docker, CI | **done** |
| 2 | Real providers (OpenAI, Anthropic, Ollama) and streaming; `/v1/messages` pass-through | next |
| 3 | Teams and virtual keys | planned |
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

With Docker:

```bash
docker build -t switchyard:local .
docker run -p 8000:8000 switchyard:local
python scripts/smoke.py --url http://localhost:8000
```

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/chat/completions` | OpenAI Chat Completions, non-streaming for now |
| `GET` | `/v1/models` | Every model the gateway serves, and which provider owns it |
| `GET` | `/healthz` | Liveness, version and configured providers |

Every response carries `x-request-id` (the caller's, if it sent one) and successful completions
carry `x-switchyard-provider`. Errors use the OpenAI error shape (`{"error": {"message", "type",
"param", "code"}}`), so SDKs raise their usual exceptions: an unknown model is a `404`
`model_not_found`, an invalid request a `400`, and a provider failure a `503`
`provider_unavailable`. `stream=true` returns `400 stream_unsupported` until milestone 2.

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

## Testing

```bash
ruff check . && ruff format --check .
mypy                     # strict
pytest                   # 24 tests
```

The tests cover the response and error shapes, validation, request ids, token limits, the fault
schedule and the model registry, and they drive the gateway with the real `openai` SDK twice:
once through the ASGI app and once against a running uvicorn server.

CI runs all of that on Python 3.12 and 3.13, then builds the image, fails if its files grow past
200 MB, starts the container, waits for its health check and runs `scripts/smoke.py` with the
stock OpenAI SDK.

## What was and wasn't run

Run while building milestone 1 (December 2026, Python 3.13, Docker 29.10):

- Lint, strict type-check and the 24 tests.
- The Docker build. The image holds 152 MB of files (234 MB per `docker image ls`), runs as a
  non-root user, reports healthy 1.6 s after `docker run` and used 43 MiB of memory at idle.
- `scripts/smoke.py` with the stock OpenAI SDK against the running container.

- GitHub Actions: both test jobs and the Docker job passed on the first push.

Not run yet: any real provider, which arrives in milestone 2.

## License

MIT
