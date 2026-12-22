"""Chaos run: steady load on an alias while its first provider slows down, fails half its calls,
hangs, goes down and recovers, one phase at a time.

    python bench/chaos.py              # 20 s a phase, 16 callers
    python bench/chaos.py --quick      # 4 s a phase, for CI

The alias `fast` tries a primary provider stand-in, then a backup one. Each phase reports what
callers saw (how many got an answer, how fast) and what the gateway did (who answered, how many
attempts it took, and where the primary's circuit ended up). Writes bench/results/chaos.json.
"""

import argparse
import asyncio
import json
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
from harness import gateway, mock, summary_ms

RESULTS = Path(__file__).resolve().parent / "results"
BODY = {"model": "fast", "messages": [{"role": "user", "content": "How long does a canary run?"}]}

HEALTHY = {"error_rate": 0, "latency_ms": 0, "hang": False}
# (name, what the primary stand-in does, whether to start from a closed circuit). The last phase
# follows the outage straight on, to show the circuit probing and closing by itself.
PHASES: list[tuple[str, dict[str, Any], bool]] = [
    ("baseline", HEALTHY, True),
    ("primary slow (+300 ms)", {**HEALTHY, "latency_ms": 300}, True),
    ("primary fails 50%", {**HEALTHY, "error_rate": 0.5}, True),
    ("primary hangs", {**HEALTHY, "hang": True}, True),
    ("primary down (all 503)", {**HEALTHY, "error_rate": 1.0}, True),
    ("primary recovers", HEALTHY, False),
]


async def phase(url: str, seconds: float, callers: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    deadline = time.monotonic() + seconds
    limits = httpx.Limits(max_connections=callers, max_keepalive_connections=callers)
    async with httpx.AsyncClient(timeout=30, limits=limits) as client:

        async def caller() -> None:
            while time.monotonic() < deadline:
                start = time.perf_counter()
                r = await client.post(f"{url}/v1/chat/completions", json=BODY)
                out.append(
                    {
                        "status": r.status_code,
                        "seconds": time.perf_counter() - start,
                        "provider": r.headers.get("x-switchyard-provider"),
                        "attempts": int(r.headers.get("x-switchyard-attempts", 0)),
                    }
                )

        await asyncio.gather(*(caller() for _ in range(callers)))
    return out


def settle(gw: str, primary: str) -> None:
    """Start each fault phase from a healthy primary with a closed circuit, so one phase's
    open circuit doesn't hide the next phase's fault."""
    httpx.post(f"{primary}/admin/faults", json=HEALTHY).raise_for_status()
    deadline = time.monotonic() + 20
    with httpx.Client(timeout=10) as client:
        while client.get(f"{gw}/healthz").json()["circuits"]["openai"] != "closed":
            if time.monotonic() > deadline:
                raise RuntimeError("the primary's circuit did not close")
            client.post(f"{gw}/v1/chat/completions", json=BODY)
            time.sleep(0.2)


def report(name: str, calls: list[dict[str, Any]], circuit: str) -> dict[str, Any]:
    ok = [c for c in calls if c["status"] == 200]
    backup = [c for c in ok if c["provider"] == "ollama"]
    row = {
        "phase": name,
        "requests": len(calls),
        "answered_percent": round(100 * len(ok) / len(calls), 2) if calls else 0,
        "by_backup_percent": round(100 * len(backup) / len(ok), 1) if ok else 0,
        "mean_attempts": round(sum(c["attempts"] for c in ok) / len(ok), 2) if ok else 0,
        "latency_ms": summary_ms([c["seconds"] for c in ok]),
        "errors": sorted({c["status"] for c in calls if c["status"] != 200}),
        "primary_circuit_at_end": circuit,
    }
    print(
        f"  {name:24} {row['requests']:6}  {row['answered_percent']:6.2f}%  "
        f"{row['by_backup_percent']:5.1f}%  {row['mean_attempts']:4.2f}  "
        f"{row['latency_ms']['p50']:7.1f}  {row['latency_ms']['p95']:7.1f}  "
        f"{row['latency_ms']['p99']:7.1f}  {row['latency_ms']['max']:7.1f}  {circuit}"
    )
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--callers", type=int, default=16)
    parser.add_argument("--quick", action="store_true", help="4 s a phase, for CI")
    args = parser.parse_args()
    seconds = 4 if args.quick else args.seconds

    with mock("openai") as primary, mock("openai") as backup, tempfile.TemporaryDirectory() as tmp:
        routes = Path(tmp) / "routes.toml"
        routes.write_text('[aliases]\nfast = ["openai/mock-chat", "ollama/mock-backup"]\n')
        env = {
            "SWITCHYARD_REQUIRE_KEYS": "false",
            "SWITCHYARD_REDIS_URL": "",
            "SWITCHYARD_FAKE_MODELS": "[]",
            "SWITCHYARD_OPENAI_MODELS": '["mock-chat"]',
            "SWITCHYARD_OPENAI_BASE_URL": f"{primary}/v1",
            "SWITCHYARD_OPENAI_API_KEY": "bench",
            # The backup is a second stand-in behind the OpenAI-compatible Ollama adapter.
            "SWITCHYARD_OLLAMA_MODELS": '["mock-backup"]',
            "SWITCHYARD_OLLAMA_BASE_URL": f"{backup}/v1",
            "SWITCHYARD_ROUTES_FILE": str(routes),
            # A hung attempt is cut off after 1 s. The circuit stays open 5 s rather than 30,
            # so a phase is long enough to see it probe and close.
            "SWITCHYARD_REQUEST_TIMEOUT_S": "1",
            "SWITCHYARD_BREAKER_OPEN_S": "5",
        }
        with gateway(env) as gw:
            print(
                f"{args.callers} callers, {seconds:g} s a phase, alias fast = primary, then backup"
            )
            print(
                f"  {'phase':24} {'calls':>6}  answered  backup  tries  p50 ms   p95 ms   "
                "p99 ms   max ms   circuit"
            )
            rows = []
            for name, faults, fresh in PHASES:
                if fresh:
                    settle(gw, primary)
                httpx.post(f"{primary}/admin/faults", json=faults).raise_for_status()
                calls = asyncio.run(phase(gw, seconds, args.callers))
                circuit = httpx.get(f"{gw}/healthz").json()["circuits"]["openai"]
                rows.append(report(name, calls, circuit))

    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / ("chaos-quick.json" if args.quick else "chaos.json")
    settings = {
        "callers": args.callers,
        "seconds_per_phase": seconds,
        "timeout_s": 1,
        "breaker_open_s": 5,
    }
    out.write_text(json.dumps({**settings, "phases": rows}, indent=2) + "\n")
    print(f"wrote {out}")
    lost = [r["phase"] for r in rows if r["answered_percent"] < 100]
    if lost:
        print(f"requests failed in: {', '.join(lost)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
