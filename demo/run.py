"""Send traffic through citewise and agentwatch, stop a provider part way, and show what the
gateway saw: who answered, what each team spent, and one trace from the caller to the model.

    docker compose -f demo/docker-compose.yml up -d --build --wait
    python demo/run.py

Standard library only. Exits 1 if any check fails, so CI runs it as a test.
"""

import argparse
import json
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
GATEWAY, CITEWISE, AGENTWATCH = (
    "http://localhost:8000",
    "http://localhost:8001",
    "http://localhost:8002",
)
JAEGER = "http://localhost:16686"
LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')

CITEWISE_QUESTIONS = [
    "How quickly does the primary on-call engineer need to acknowledge a page?",
    "What share of traffic does a production canary receive and for how long?",
    "What is the daily meal limit when travelling?",
    "How many vacation days do full-time employees accrue per year?",
    "How long does just-in-time production database access last?",
    "How long are application logs kept in hot storage?",
    "What is the API rate limit on the Starter plan?",
    "When is the annual change freeze?",
]
AGENTWATCH_QUESTIONS = [
    "What is the traceparent header used for in distributed tracing?",
    "Why do indexes slow down writes?",
    "Why lower the DNS TTL before a migration?",
]

failures: list[str] = []


def check(ok: bool, message: str) -> None:
    print(f"  {'ok  ' if ok else 'FAIL'} {message}")
    if not ok:
        failures.append(message)


def http(
    method: str, url: str, body: Any = None, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"content-type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            text = response.read().decode()
            status = response.status
    except urllib.error.HTTPError as exc:
        text, status = exc.read().decode(), exc.code
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def compose(*args: str) -> str:
    command = ["docker", "compose", "-f", str(HERE / "docker-compose.yml"), *args]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def metrics(url: str) -> dict[tuple[str, frozenset[tuple[str, str]]], float]:
    """Prometheus text, parsed just enough: (name, labels) to value."""
    out = {}
    for line in http("GET", f"{url}/metrics")[1].splitlines():
        if not line or line.startswith("#"):
            continue
        head, _, value = line.rpartition(" ")
        name = head.split("{", 1)[0]
        out[(name, frozenset(LABEL.findall(head)))] = float(value)
    return out


def total(
    samples: dict[tuple[str, frozenset[tuple[str, str]]], float], name: str, **labels: str
) -> float:
    return sum(
        v
        for (n, ls), v in samples.items()
        if n == name and all((k, want) in ls for k, want in labels.items())
    )


def wait_until_up() -> None:
    for url in (f"{GATEWAY}/healthz", f"{CITEWISE}/health", f"{AGENTWATCH}/healthz"):
        for _ in range(60):
            try:
                if http("GET", url)[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(1)
        else:
            sys.exit(f"{url} isn't answering; is the demo stack up?")


def wait_for_closed_circuits() -> None:
    """A run straight after another can find the stopped provider's circuit still open."""
    for waited in range(45):
        circuits = http("GET", f"{GATEWAY}/healthz")[1]["circuits"]
        if "open" not in circuits.values():
            return
        if waited == 0:
            print("   (a circuit is still open from the last run; waiting for its probe window)")
        time.sleep(1)


def ask_citewise(collection: int, questions: list[str]) -> list[tuple[int, str]]:
    out = []
    for question in questions:
        status, body = http(
            "POST", f"{CITEWISE}/collections/{collection}/ask", {"question": question}
        )
        answer = body.get("answer", "") if isinstance(body, dict) else str(body)
        out.append((status, answer))
        answer = " ".join(answer.split())
        print(f"    {status}  {question[:58]:58}  {answer[:70]}")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    wait_until_up()
    wait_for_closed_circuits()

    print("1. Load citewise's sample handbook (embeddings are local; no model calls)")
    # `exec` skips the container's entrypoint, so read the gateway key the same way it does.
    compose(
        "exec",
        "-T",
        "citewise",
        "sh",
        "-c",
        "CITEWISE_OPENAI_API_KEY=$(cat /keys/citewise) "
        "citewise ingest examples/corpus --collection handbook",
    )
    collection = next(
        c["id"] for c in http("GET", f"{CITEWISE}/collections")[1] if c["name"] == "handbook"
    )

    before, agent_before = metrics(GATEWAY), metrics(AGENTWATCH)

    print("\n2. citewise (team docs-search, alias fast), every provider up")
    up = ask_citewise(collection, CITEWISE_QUESTIONS[:4])
    check(all(s == 200 for s, _ in up), "every citewise question answered")

    print("\n3. agentwatch (team research-agent, alias smart), each question in its own trace")
    trace_ids = []
    for question in AGENTWATCH_QUESTIONS:
        trace_id = secrets.token_hex(16)
        trace_ids.append(trace_id)
        status, body = http(
            "POST",
            f"{AGENTWATCH}/ask",
            {"question": question, "user": "demo"},
            {"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01"},
        )
        answer = " ".join(str(body.get("answer", body)).split())
        print(f"    {status}  {question[:58]:58}  {answer[:70]}")
        check(
            status == 200 and body.get("status") == "ok",
            f"agentwatch answered in {body.get('turns')} model turns",
        )

    print("\n4. Stop the OpenAI stand-in and keep asking citewise")
    compose("stop", "mock-openai")
    try:
        down = ask_citewise(collection, CITEWISE_QUESTIONS[4:])
    finally:
        compose("start", "mock-openai")
    check(all(s == 200 for s, _ in down), "citewise kept answering with its provider down")
    check(
        all("Offline answer from fake-small" in a for _, a in down),
        "the answers came from the fallback",
    )

    after = metrics(GATEWAY)

    def delta(name: str, **labels: str) -> float:
        return total(after, name, **labels) - total(before, name, **labels)

    print("\n5. What the gateway saw")
    for provider in ("openai", "fake", "anthropic"):
        outcomes = {
            dict(ls)["outcome"]: v - before.get((n, ls), 0)
            for (n, ls), v in after.items()
            if n == "switchyard_provider_attempts_total" and dict(ls).get("provider") == provider
        }
        print(
            f"    {provider:10} attempts: "
            + ", ".join(f"{k} {v:g}" for k, v in sorted(outcomes.items()) if v)
        )
    circuit = {0: "closed", 1: "half-open", 2: "open"}[
        int(total(after, "switchyard_circuit_state", provider="openai"))
    ]
    print(f"    openai circuit: {circuit}")
    check(
        delta("switchyard_provider_attempts_total", provider="fake", outcome="ok") == len(down),
        "each question asked during the outage failed over to fake",
    )
    check(
        delta("switchyard_provider_attempts_total", provider="openai", outcome="unreachable") > 0,
        "the stopped provider was seen as unreachable",
    )
    check(
        circuit == "open",
        "after 5 failures in a row the gateway stopped trying the stopped provider",
    )

    print("\n6. Spend per team, from the gateway's own records")
    print(
        "    "
        + compose("exec", "-T", "gateway", "switchyard", "spend", "--days", "1")
        .strip()
        .replace("\n", "\n    ")
    )
    gateway_agent = delta("switchyard_cost_usd_total", team="research-agent")
    own = total(metrics(AGENTWATCH), "agent_cost_usd_total") - total(
        agent_before, "agent_cost_usd_total"
    )
    print(
        f"    research-agent: gateway counted ${gateway_agent:.6f}, agentwatch counted ${own:.6f}"
    )
    check(abs(gateway_agent - own) < 1e-6, "agentwatch's own spend and the gateway's agree")

    print("\n7. One trace from the caller through agentwatch and the gateway")
    time.sleep(6)  # both services batch their spans
    _, found = http("GET", f"{JAEGER}/api/traces/{trace_ids[0]}")
    spans = found["data"][0]["spans"] if isinstance(found, dict) and found.get("data") else []
    processes = found["data"][0]["processes"] if spans else {}
    services = sorted({processes[s["processID"]]["serviceName"] for s in spans})
    names = sorted({s["operationName"] for s in spans})
    print(f"    {len(spans)} spans from {', '.join(services) or 'nothing'}")
    print(f"    {', '.join(names)}")
    print(f"    {JAEGER}/trace/{trace_ids[0]}")
    check(
        services == ["agentwatch", "switchyard"],
        "agentwatch's and the gateway's spans share one trace",
    )

    print("\nGrafana: http://localhost:3000 (switchyard gateway dashboard)")
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        return 1
    print("\nAll checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
