"""Traces: one server span per API request, with a client span for each provider attempt.

A caller that sends `traceparent` gets the gateway's spans in its own trace, and the Anthropic
pass-through sends the attempt's context on to Anthropic. The spans follow the OpenTelemetry
GenAI conventions (`gen_ai.*`) plus the gateway's own `switchyard.*` attributes: team, the route
asked for, the provider and model that answered, attempts, tokens and cost.

Tracing is off unless SWITCHYARD_OTLP_ENDPOINT is set; then spans go over OTLP/HTTP to that
endpoint (Jaeger, Tempo, Langfuse, an OpenTelemetry Collector).
"""

import time
from typing import Any

from opentelemetry import context, propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from switchyard import __version__
from switchyard.metrics import Metrics

# What handlers leave on request.state for the middleware to label metrics and the span with.
ROUTE, TEAM, PROVIDER, ERROR_CODE, STARTED = (
    "sy_route",
    "sy_team",
    "sy_provider",
    "sy_error_code",
    "sy_started",
)


def tracer_provider(endpoint: str) -> TracerProvider:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    provider = TracerProvider(
        resource=Resource.create({"service.name": "switchyard", "service.version": __version__})
    )
    exporter = OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces")
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def annotate(request: Request, **attributes: Any) -> None:
    """Add attributes to the request's server span. None values are skipped."""
    span = getattr(request.state, "sy_span", None)
    if span is None:
        return
    for key, value in attributes.items():
        if value is not None:
            span.set_attribute(key, value)


class TelemetryMiddleware:
    """Pure ASGI, so a streamed answer is measured and traced to its last byte, not just to
    its headers."""

    def __init__(self, app: ASGIApp, *, metrics: Metrics, tracer: trace.Tracer) -> None:
        self.app = app
        self.metrics = metrics
        self.tracer = tracer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/v1/"):
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        parent = propagate.extract(headers)
        method, path = scope["method"], scope["path"]
        span = self.tracer.start_span(
            f"{method} {path}",
            context=parent,
            kind=SpanKind.SERVER,
            attributes={"http.request.method": method, "url.path": path},
        )
        state = scope.setdefault("state", {})
        state["sy_span"] = span
        state[STARTED] = time.perf_counter()
        token = context.attach(trace.set_span_in_context(span, parent))
        status = 500
        self.metrics.in_flight.inc()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            context.detach(token)
            self.metrics.in_flight.dec()
            self._finish(state, span, status, path)

    def _finish(self, state: dict[str, Any], span: trace.Span, status: int, path: str) -> None:
        route = state.get(ROUTE) or "unknown"
        provider = state.get(PROVIDER) or "none"
        code = state.get(ERROR_CODE) or ("none" if status < 400 else "error")
        team = self.metrics.team(state.get(TEAM))
        elapsed = time.perf_counter() - state[STARTED]
        self.metrics.requests.labels(route, team, str(status), code).inc()
        if path != "/v1/models":
            self.metrics.duration.labels(route, provider).observe(elapsed)
        span.set_attribute("http.response.status_code", status)
        if status >= 400:
            span.set_attribute("error.type", code if code != "error" else str(status))
            span.set_status(Status(StatusCode.ERROR))
        span.end()
