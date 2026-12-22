"""Shared plumbing for the benchmarks: start the gateway and the provider stand-ins as real
processes on free ports, wait until they answer, and summarise latencies."""

import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
MOCK = ROOT / "demo" / "mock_providers.py"
PRICES = ROOT / "demo" / "prices.toml"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_for(url: str, process: subprocess.Popen[bytes], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{url}: the process exited with {process.returncode}")
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"{url} did not come up within {timeout} s")


@contextmanager
def process(args: list[str], health: str, env: dict[str, str] | None = None) -> Iterator[None]:
    proc = subprocess.Popen(
        args, env={**os.environ, **(env or {})}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    try:
        wait_for(health, proc)
        yield
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


@contextmanager
def mock(api: str = "openai") -> Iterator[str]:
    """A provider stand-in. Yields its base URL."""
    port = free_port()
    args = [sys.executable, str(MOCK), "--api", api, "--host", "127.0.0.1", "--port", str(port)]
    with process(args, f"http://127.0.0.1:{port}/health"):
        yield f"http://127.0.0.1:{port}"


@contextmanager
def gateway(env: dict[str, str]) -> Iterator[str]:
    """The gateway under uvicorn, one worker, no access log. Yields its base URL."""
    port = free_port()
    args = [
        sys.executable,
        "-m",
        "uvicorn",
        "switchyard.app:create_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--no-access-log",
        "--log-level",
        "warning",
    ]
    with process(args, f"http://127.0.0.1:{port}/healthz", env):
        yield f"http://127.0.0.1:{port}"


@contextmanager
def scratch_database(url: str | None) -> Iterator[str]:
    """The given database URL, or a SQLite file that is removed afterwards."""
    if url:
        yield url
        return
    with ExitStack() as stack:
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        yield f"sqlite:///{folder}/bench.db"


def switchyard(env: dict[str, str], *args: str) -> str:
    """Run the switchyard CLI against the same database as the gateway."""
    result = subprocess.run(
        [sys.executable, "-m", "switchyard", *args],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def percentile(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q / 100 * (len(ordered) - 1))))
    return ordered[index]


def summary_ms(values: list[float]) -> dict[str, float]:
    ms = [v * 1000 for v in values]
    return {
        "p50": round(percentile(ms, 50), 2),
        "p95": round(percentile(ms, 95), 2),
        "p99": round(percentile(ms, 99), 2),
        "max": round(max(ms), 2) if ms else float("nan"),
        "mean": round(statistics.fmean(ms), 2) if ms else float("nan"),
    }


def flush_redis(url: str | None) -> None:
    if not url:
        return
    import redis

    redis.Redis.from_url(url).flushdb()
