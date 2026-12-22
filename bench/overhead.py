"""What the gateway adds to a call: the same request sent straight to a provider stand-in and
through the gateway to it, one at a time and 32 at a time.

    python bench/overhead.py                       # SQLite, no Redis: proxy and keys only
    SWITCHYARD_BENCH_REDIS_URL=redis://localhost:6379/0 \\
    SWITCHYARD_BENCH_DATABASE_URL=postgresql+psycopg://... python bench/overhead.py

The stand-in answers in about a millisecond and adds no latency of its own, so the difference is
the gateway's own cost: parsing, the key lookup, the Redis round trips for limits and budgets,
writing the usage record, spans, and a second HTTP hop. Writes bench/results/overhead.json.
"""

import argparse
import asyncio
import http.server
import json
import os
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
from harness import PRICES, flush_redis, gateway, mock, scratch_database, summary_ms, switchyard

BODY = {
    "model": "mock-chat",
    "messages": [{"role": "user", "content": "How long does a canary run?"}],
}
RESULTS = Path(__file__).resolve().parent / "results"


@contextmanager
def trace_sink() -> Iterator[str]:
    """Accepts OTLP/HTTP exports and drops them, so tracing costs what it costs to export."""

    class Sink(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("content-length", 0)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_: object) -> None:
            return None

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sink)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


def sequential(url: str, headers: dict[str, str], n: int, warmup: int) -> list[float]:
    with httpx.Client(headers=headers, timeout=30) as client:
        for _ in range(warmup):
            client.post(url, json=BODY).raise_for_status()
        out = []
        for _ in range(n):
            start = time.perf_counter()
            client.post(url, json=BODY).raise_for_status()
            out.append(time.perf_counter() - start)
    return out


async def concurrent(
    url: str, headers: dict[str, str], n: int, workers: int
) -> tuple[list[float], float]:
    latencies: list[float] = []
    limits = httpx.Limits(max_connections=workers, max_keepalive_connections=workers)
    async with httpx.AsyncClient(headers=headers, timeout=30, limits=limits) as client:
        queue = iter(range(n))

        async def worker() -> None:
            for _ in queue:
                start = time.perf_counter()
                r = await client.post(url, json=BODY)
                r.raise_for_status()
                latencies.append(time.perf_counter() - start)

        start = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(workers)))
        elapsed = time.perf_counter() - start
    return latencies, n / elapsed


def measure(
    name: str, url: str, headers: dict[str, str], n: int, workers: int
) -> dict[str, object]:
    one = summary_ms(sequential(url, headers, n, warmup=max(50, n // 10)))
    latencies, throughput = asyncio.run(concurrent(url, headers, n, workers))
    many = summary_ms(latencies)
    row = {
        "setup": name,
        "one_at_a_time_ms": one,
        f"{workers}_at_a_time_ms": many,
        "requests_per_second": round(throughput),
    }
    print(
        f"  {name:44} 1 at a time p50 {one['p50']:6.2f} ms  p95 {one['p95']:6.2f}   "
        f"{workers} at a time p95 {many['p95']:7.2f} ms  {throughput:6.0f} req/s"
    )
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=2000)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--quick", action="store_true", help="200 requests, for CI")
    args = parser.parse_args()
    n = 200 if args.quick else args.requests
    redis_url = os.environ.get("SWITCHYARD_BENCH_REDIS_URL")
    rows = []

    with (
        mock("openai") as upstream,
        trace_sink() as sink,
        scratch_database(os.environ.get("SWITCHYARD_BENCH_DATABASE_URL")) as database,
    ):
        base = {
            "SWITCHYARD_FAKE_MODELS": "[]",
            "SWITCHYARD_OPENAI_MODELS": '["mock-chat"]',
            "SWITCHYARD_OPENAI_BASE_URL": f"{upstream}/v1",
            "SWITCHYARD_OPENAI_API_KEY": "bench",
            "SWITCHYARD_PRICES_FILE": str(PRICES),
            "SWITCHYARD_DATABASE_URL": database,
            "SWITCHYARD_REDIS_URL": "",
        }
        print(f"{n} requests each; the stand-in answers in about a millisecond")
        rows.append(
            measure(
                "direct to the provider stand-in",
                f"{upstream}/v1/chat/completions",
                {},
                n,
                args.workers,
            )
        )

        with gateway({**base, "SWITCHYARD_REQUIRE_KEYS": "false"}) as gw:
            rows.append(
                measure(
                    "gateway, no keys, limits or budgets",
                    f"{gw}/v1/chat/completions",
                    {},
                    n,
                    args.workers,
                )
            )

        team = f"bench-{secrets.token_hex(3)}"  # a fresh team, even in a database used before
        switchyard(base, "teams", "create", team)
        key = switchyard(base, "keys", "create", team, "--quiet")
        auth = {"authorization": f"Bearer {key}"}
        with gateway(base) as gw:
            rows.append(
                measure(
                    "gateway with a key and the usage record",
                    f"{gw}/v1/chat/completions",
                    auth,
                    n,
                    args.workers,
                )
            )

        if redis_url:
            flush_redis(redis_url)
            limited = {**base, "SWITCHYARD_REDIS_URL": redis_url}
            switchyard(
                base, "teams", "set-limits", team, "--rpm", "10000000", "--tpm", "1000000000"
            )
            switchyard(base, "teams", "set-budget", team, "--daily", "100000")
            with gateway(limited) as gw:
                rows.append(
                    measure(
                        "+ rate limits and a budget in Redis",
                        f"{gw}/v1/chat/completions",
                        auth,
                        n,
                        args.workers,
                    )
                )
            flush_redis(redis_url)
            with gateway({**limited, "SWITCHYARD_OTLP_ENDPOINT": sink}) as gw:
                rows.append(
                    measure(
                        "+ tracing, exported over OTLP",
                        f"{gw}/v1/chat/completions",
                        auth,
                        n,
                        args.workers,
                    )
                )
        else:
            print("  (set SWITCHYARD_BENCH_REDIS_URL to measure limits, budgets and tracing too)")

    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / ("overhead-quick.json" if args.quick else "overhead.json")
    out.write_text(
        json.dumps({"requests": n, "workers": args.workers, "rows": rows}, indent=2) + "\n"
    )
    print(f"wrote {out.relative_to(Path.cwd()) if out.is_relative_to(Path.cwd()) else out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
