"""Write the Grafana dashboard from code, so it is reviewed like code.

    python scripts/build_dashboards.py          # rewrite deploy/grafana/dashboards/*.json
    python scripts/build_dashboards.py --check  # exit 1 if the committed JSON has drifted (CI)

Every panel queries a metric from src/switchyard/metrics.py; tests/test_observability.py checks
that each name it uses is one the gateway exports.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parent.parent / "deploy/grafana/dashboards/switchyard.json"
DATASOURCE = {"type": "prometheus", "uid": "prometheus"}
TEAM = 'team=~"$team"'


def panel(
    title: str,
    queries: list[tuple[str, str]],
    *,
    x: int,
    y: int,
    w: int = 12,
    h: int = 8,
    unit: str = "short",
    kind: str = "timeseries",
    description: str = "",
    stack: bool = False,
    mappings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    custom: dict[str, Any] = {"fillOpacity": 15 if stack else 0, "showPoints": "never"}
    if stack:
        custom["stacking"] = {"mode": "normal", "group": "A"}
    return {
        "type": kind,
        "title": title,
        "description": description,
        "datasource": DATASOURCE,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "custom": custom if kind == "timeseries" else {},
                "mappings": mappings or [],
            },
            "overrides": [],
        },
        "options": {"legend": {"displayMode": "table", "placement": "bottom", "calcs": ["mean"]}}
        if kind == "timeseries"
        else {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "background"},
        "targets": [
            {"refId": chr(65 + i), "expr": expr, "legendFormat": legend, "datasource": DATASOURCE}
            for i, (expr, legend) in enumerate(queries)
        ],
    }


def row(title: str, y: int) -> dict[str, Any]:
    return {
        "type": "row",
        "title": title,
        "collapsed": False,
        "gridPos": {"x": 0, "y": y, "w": 24, "h": 1},
    }


CIRCUIT_MAPPINGS = [
    {
        "type": "value",
        "options": {
            "0": {"text": "closed", "color": "green"},
            "1": {"text": "half-open", "color": "yellow"},
            "2": {"text": "open", "color": "red"},
        },
    }
]


def dashboard() -> dict[str, Any]:
    panels = [
        row("Traffic", 0),
        panel(
            "Requests per second by route",
            [
                (
                    f"sum by (route) (rate(switchyard_requests_total{{{TEAM}}}[$__rate_interval]))",
                    "{{route}}",
                )
            ],
            x=0,
            y=1,
            unit="reqps",
            stack=True,
        ),
        panel(
            "Errors per second by code",
            [
                (
                    f'sum by (code) (rate(switchyard_requests_total{{{TEAM},code!="none"}}'
                    "[$__rate_interval]))",
                    "{{code}}",
                )
            ],
            x=12,
            y=1,
            unit="reqps",
            stack=True,
            description="Gateway refusals (rate_limit_exceeded, budget_exceeded) and provider "
            "errors the caller saw after every retry. broken_stream is a stream that failed "
            "part way.",
        ),
        panel(
            "Latency by route (p50, p95)",
            [
                (
                    "histogram_quantile(0.5, sum by (le, route) "
                    "(rate(switchyard_request_duration_seconds_bucket[$__rate_interval])))",
                    "p50 {{route}}",
                ),
                (
                    "histogram_quantile(0.95, sum by (le, route) "
                    "(rate(switchyard_request_duration_seconds_bucket[$__rate_interval])))",
                    "p95 {{route}}",
                ),
            ],
            x=0,
            y=9,
            unit="s",
            description="To the last byte, streams included.",
        ),
        panel(
            "Time to first token, streams (p95)",
            [
                (
                    "histogram_quantile(0.95, sum by (le, route, provider) "
                    "(rate(switchyard_time_to_first_token_seconds_bucket[$__rate_interval])))",
                    "{{route}} via {{provider}}",
                )
            ],
            x=12,
            y=9,
            unit="s",
        ),
        row("Providers and failover", 17),
        panel(
            "Provider attempts by outcome",
            [
                (
                    "sum by (provider, outcome) "
                    "(rate(switchyard_provider_attempts_total[$__rate_interval]))",
                    "{{provider}} {{outcome}}",
                )
            ],
            x=0,
            y=18,
            unit="reqps",
            stack=True,
        ),
        panel(
            "Share of requests that needed a retry or failover",
            [
                (
                    '1 - sum by (route) (rate(switchyard_request_attempts_bucket{le="1.0"}'
                    "[$__rate_interval])) / sum by (route) "
                    "(rate(switchyard_request_attempts_count[$__rate_interval]))",
                    "{{route}}",
                )
            ],
            x=12,
            y=18,
            unit="percentunit",
        ),
        panel(
            "Circuit state",
            [("max by (provider) (switchyard_circuit_state)", "{{provider}}")],
            x=0,
            y=26,
            w=24,
            h=4,
            kind="stat",
            mappings=CIRCUIT_MAPPINGS,
        ),
        row("Spend", 30),
        panel(
            "Spend per team, last 24 hours",
            [(f"sum by (team) (increase(switchyard_cost_usd_total{{{TEAM}}}[24h]))", "{{team}}")],
            x=0,
            y=31,
            w=8,
            unit="currencyUSD",
            kind="stat",
        ),
        panel(
            "Spend per hour by team and model",
            [
                (
                    f"sum by (team, model) (increase(switchyard_cost_usd_total{{{TEAM}}}[1h]))",
                    "{{team}} {{model}}",
                )
            ],
            x=8,
            y=31,
            w=16,
            unit="currencyUSD",
            stack=True,
        ),
        panel(
            "Tokens per second by team and kind",
            [
                (
                    f"sum by (team, kind) (rate(switchyard_tokens_total{{{TEAM}}}"
                    "[$__rate_interval]))",
                    "{{team}} {{kind}}",
                )
            ],
            x=0,
            y=39,
            stack=True,
        ),
        panel(
            "Budget used",
            [
                (
                    f"max by (team, period) (switchyard_budget_used_ratio{{{TEAM}}})",
                    "{{team}} {{period}}",
                )
            ],
            x=12,
            y=39,
            unit="percentunit",
            description="Spent plus reserved, as of each team's last call. The alert fires at 90%.",
        ),
        row("Limits", 47),
        panel(
            "Requests refused by the rate limiter, share per team",
            [
                (
                    "sum by (team) (rate(switchyard_requests_total"
                    f'{{{TEAM},code="rate_limit_exceeded"}}[$__rate_interval])) / sum by (team) '
                    f"(rate(switchyard_requests_total{{{TEAM}}}[$__rate_interval]))",
                    "{{team}}",
                )
            ],
            x=0,
            y=48,
            unit="percentunit",
        ),
        panel(
            "Calls with Redis unreachable (limits or budgets not enforced)",
            [
                (
                    "sum by (component) (increase(switchyard_limiter_unavailable_total[5m]))",
                    "{{component}}",
                ),
                ("sum(switchyard_requests_in_flight)", "in flight"),
            ],
            x=12,
            y=48,
        ),
    ]
    return {
        "uid": "switchyard",
        "title": "switchyard gateway",
        "description": "Generated by scripts/build_dashboards.py. Edit the script, not this file.",
        "tags": ["switchyard", "llm"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": False,
        "refresh": "30s",
        "time": {"from": "now-6h", "to": "now"},
        "templating": {
            "list": [
                {
                    "name": "team",
                    "type": "query",
                    "datasource": DATASOURCE,
                    "query": "label_values(switchyard_requests_total, team)",
                    "includeAll": True,
                    "multi": True,
                    "allValue": ".*",
                    "current": {"text": "All", "value": "$__all"},
                    "refresh": 2,
                }
            ]
        },
        "panels": panels,
    }


def render() -> str:
    return json.dumps(dashboard(), indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the JSON on disk differs")
    args = parser.parse_args()
    text = render()
    if args.check:
        if not OUT.exists() or OUT.read_text() != text:
            print(f"{OUT} is out of date: run python scripts/build_dashboards.py", file=sys.stderr)
            return 1
        print(f"{OUT.name} is up to date")
        return 0
    OUT.write_text(text)
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
