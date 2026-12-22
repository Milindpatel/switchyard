"""How exactly the rate limit and the budget hold when hundreds of requests arrive at once,
through a real gateway process, real Redis and a real database.

    SWITCHYARD_BENCH_REDIS_URL=redis://localhost:6379/0 python bench/accuracy.py
    (SWITCHYARD_BENCH_DATABASE_URL=postgresql+psycopg://... to use PostgreSQL)

Writes bench/results/accuracy.json. Exits 1 if a limit or the budget was overrun.
"""

import argparse
import asyncio
import json
import os
import secrets
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path

import httpx
from harness import flush_redis, gateway, mock, scratch_database, switchyard

RESULTS = Path(__file__).resolve().parent / "results"


async def burst(url: str, key: str, n: int, workers: int, body: dict[str, object]) -> list[int]:
    limits = httpx.Limits(max_connections=workers, max_keepalive_connections=workers)
    headers = {"authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(headers=headers, timeout=60, limits=limits) as client:
        sem = asyncio.Semaphore(workers)

        async def one() -> int:
            async with sem:
                return (await client.post(f"{url}/v1/chat/completions", json=body)).status_code

        return list(await asyncio.gather(*(one() for _ in range(n))))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="smaller bursts, for CI")
    args = parser.parse_args()
    redis_url = os.environ.get("SWITCHYARD_BENCH_REDIS_URL")
    if not redis_url:
        print("set SWITCHYARD_BENCH_REDIS_URL: limits and budgets live in Redis")
        return 2
    n, workers = (300, 32) if args.quick else (2000, 64)
    flush_redis(redis_url)
    failed = []

    with (
        mock("openai") as upstream,
        tempfile.TemporaryDirectory() as tmp,
        scratch_database(os.environ.get("SWITCHYARD_BENCH_DATABASE_URL")) as database,
    ):
        # $1 per million input tokens and $1,000 per million output tokens, so a call's cost is
        # mostly its output and easy to follow.
        prices = Path(tmp) / "prices.toml"
        prices.write_text("[models.mock-chat]\ninput = 1\noutput = 1000\n")
        env = {
            "SWITCHYARD_FAKE_MODELS": "[]",
            "SWITCHYARD_OPENAI_MODELS": '["mock-chat"]',
            "SWITCHYARD_OPENAI_BASE_URL": f"{upstream}/v1",
            "SWITCHYARD_OPENAI_API_KEY": "bench",
            "SWITCHYARD_PRICES_FILE": str(prices),
            "SWITCHYARD_DATABASE_URL": database,
            "SWITCHYARD_REDIS_URL": redis_url,
        }
        run = secrets.token_hex(3)
        limited, capped = f"limited-{run}", f"capped-{run}"
        rpm = 100
        switchyard(env, "teams", "create", limited, "--rpm", str(rpm))
        switchyard(env, "teams", "create", capped)
        cap = Decimal("0.50")
        switchyard(env, "teams", "set-budget", capped, "--daily", str(cap))
        limited_key = switchyard(env, "keys", "create", limited, "--quiet")
        capped_key = switchyard(env, "keys", "create", capped, "--quiet")
        body = {
            "model": "mock-chat",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 20,
        }

        with gateway(env) as gw:
            print(
                f"Rate limit: {n} requests, {workers} at a time, at a team allowed {rpm} a minute"
            )
            start = time.monotonic()
            codes = asyncio.run(burst(gw, limited_key, n, workers, body))
            elapsed = time.monotonic() - start
            allowed = codes.count(200)
            # The bucket refills one request every 0.6 s, so a burst that lasts a few seconds can
            # fairly admit that many more.
            refills = int(elapsed * rpm / 60)
            rate = {
                "requests": n,
                "limit_per_minute": rpm,
                "seconds": round(elapsed, 2),
                "answered": allowed,
                "refused_429": codes.count(429),
                "refills_during_burst": refills,
                "other": sorted(set(codes) - {200, 429}),
            }
            print(
                f"  {allowed} answered, {codes.count(429)} refused in {elapsed:.1f} s "
                f"(limit {rpm}, plus {refills} refilled during the burst)"
            )
            if not rpm <= allowed <= rpm + refills or rate["other"]:
                failed.append("rate limit")

            print(f"\nBudget: {n} requests, {workers} at a time, at a team with a ${cap} daily cap")
            codes = asyncio.run(burst(gw, capped_key, n, workers, body))
            answered = codes.count(200)
            spend = switchyard(env, "spend", "--team", capped, "--days", "1").splitlines()
            spent = Decimal(spend[-1].split("\t")[-1]) if len(spend) > 1 else Decimal(0)
            per_call = spent / answered if answered else Decimal(0)
            # What one call reserves: its prompt estimate plus max_tokens of output.
            budget = {
                "requests": n,
                "cap_usd": str(cap),
                "answered": answered,
                "refused_402": codes.count(402),
                "spent_usd": str(spent),
                "cost_per_call_usd": str(round(per_call, 6)),
                "left_unspent_usd": str(cap - spent),
                "overspend_usd": str(max(Decimal(0), spent - cap)),
                "other": sorted(set(codes) - {200, 402}),
            }
            print(
                f"  {answered} answered, {codes.count(402)} refused; spent ${spent} of ${cap} "
                f"(${per_call:.6f} a call, ${cap - spent:.6f} left unspent)"
            )
            if spent > cap or budget["other"]:
                failed.append("budget")

    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / ("accuracy-quick.json" if args.quick else "accuracy.json")
    out.write_text(json.dumps({"rate_limit": rate, "budget": budget}, indent=2) + "\n")
    print(f"\nwrote {out}")
    if failed:
        print(f"overrun: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
