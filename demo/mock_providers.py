"""Stand-ins for the OpenAI and Anthropic APIs, so the demo runs with no API key.

    python mock_providers.py --api openai --port 9000
    python mock_providers.py --api anthropic --port 9000

They speak just enough of each API for citewise and agentwatch to work unchanged behind the
gateway: OpenAI chat completions that answer from the first passage citewise sends, and an
Anthropic Messages API that walks agentwatch's tool loop (search the notes, read the top hit,
answer from it with a citation). Usage numbers are estimated from the request size, about four
characters a token, so both apps and the gateway have real counts to price. Nothing here is a
model; it exists so the gateway's routing, limits, spend and traces can be shown end to end.
"""

import argparse
import asyncio
import itertools
import json
import random
import re
from dataclasses import asdict, dataclass
from typing import Any

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

PASSAGE = re.compile(r"\[(\d+)\] \([^)]*\)\n(.+?)(?:\n\n\[\d+\] |\Z)", re.S)
SENTENCE = re.compile(r"(?<=[.!?])\s+")
ids = itertools.count(1)


@dataclass
class Faults:
    """What the benchmarks' chaos run turns on, through POST /admin/faults."""

    error_rate: float = 0.0  # share of calls answered with a 503
    latency_ms: int = 0  # added to every call
    hang: bool = False  # never answer: the gateway's timeout has to cut it off


def with_faults(app: FastAPI) -> Faults:
    faults = Faults()
    rng = random.Random(7)

    @app.post("/admin/faults")
    def set_faults(body: dict[str, Any]) -> dict[str, Any]:
        for key, value in body.items():
            setattr(faults, key, type(getattr(faults, key))(value))
        return asdict(faults)

    @app.middleware("http")
    async def inject(request: Request, call_next: Any) -> Response:
        if request.url.path.startswith("/v1/"):
            if faults.hang:
                await asyncio.sleep(3600)
            if faults.latency_ms:
                await asyncio.sleep(faults.latency_ms / 1000)
            if faults.error_rate and rng.random() < faults.error_rate:
                error = {"error": {"message": "injected overload", "type": "server_error"}}
                return JSONResponse(error, status_code=503)
        response: Response = await call_next(request)
        return response

    return faults


def tokens(value: Any) -> int:
    return max(1, len(json.dumps(value, default=str)) // 4)


def first_sentence(text: str) -> str:
    return SENTENCE.split(text.strip(), maxsplit=1)[0]


def openai_app() -> FastAPI:
    app = FastAPI(title="mock OpenAI")
    with_faults(app)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/chat/completions")
    def chat(body: dict[str, Any]) -> dict[str, Any]:
        prompt = "\n".join(str(m.get("content", "")) for m in body.get("messages", []))
        match = PASSAGE.search(prompt)
        text = f"{first_sentence(match.group(2))} [{match.group(1)}]" if match else "I don't know."
        prompt_tokens, completion_tokens = tokens(body.get("messages")), tokens(text)
        return {
            "id": f"chatcmpl-mock-{next(ids)}",
            "object": "chat.completion",
            "created": 0,
            "model": body.get("model", "mock-chat"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }

    return app


def last_tool_call(messages: list[dict[str, Any]]) -> tuple[str | None, str]:
    """The tool the model last asked for, and the result it got back."""
    if not messages or not isinstance(messages[-1].get("content"), list):
        return None, ""
    result = next(
        (
            b
            for b in messages[-1]["content"]
            if isinstance(b, dict) and b.get("type") == "tool_result"
        ),
        None,
    )
    if result is None or len(messages) < 2:
        return None, ""
    asked = next(
        (
            b
            for b in messages[-2].get("content") or []
            if isinstance(b, dict)
            and b.get("type") == "tool_use"
            and b.get("id") == result.get("tool_use_id")
        ),
        None,
    )
    content = result.get("content")
    if isinstance(content, list):
        content = "".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return (asked or {}).get("name"), str(content or "")


def anthropic_app() -> FastAPI:
    app = FastAPI(title="mock Anthropic")
    with_faults(app)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/messages")
    def messages(body: dict[str, Any]) -> dict[str, Any]:
        history = body.get("messages") or []
        question = next((m["content"] for m in history if isinstance(m.get("content"), str)), "")
        tool, result = last_tool_call(history)
        block: dict[str, Any]
        if tool is None:
            block = {
                "type": "tool_use",
                "name": "search_notes",
                "input": {"query": question, "limit": 3},
            }
        elif tool == "search_notes":
            hits = json.loads(result or "[]")
            if hits:
                block = {
                    "type": "tool_use",
                    "name": "read_note",
                    "input": {"note_id": hits[0]["id"]},
                }
            else:
                block = {"type": "text", "text": "I couldn't find a note about that."}
        else:
            note_id, _, rest = result.partition(":")
            body_text = rest.split("\n\n", 1)[-1]
            block = {"type": "text", "text": f"{first_sentence(body_text)} [{note_id.strip()}]"}
        if block["type"] == "tool_use":
            block["id"] = f"toolu_mock_{next(ids)}"
        # The first turn writes the prompt cache; later turns read most of the prompt from it.
        total = tokens(history) + tokens(body.get("tools")) + tokens(body.get("system"))
        first_turn = len(history) == 1
        cached = total * 7 // 10
        return {
            "id": f"msg_mock_{next(ids)}",
            "type": "message",
            "role": "assistant",
            "model": body.get("model"),
            "content": [block],
            "stop_reason": "tool_use" if block["type"] == "tool_use" else "end_turn",
            "stop_sequence": None,
            "usage": {
                "input_tokens": total - cached,
                "output_tokens": tokens(block),
                "cache_creation_input_tokens": cached if first_turn else 0,
                "cache_read_input_tokens": 0 if first_turn else cached,
            },
        }

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", choices=["openai", "anthropic"], required=True)
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--host", default="0.0.0.0")
    args = parser.parse_args()
    app = openai_app() if args.api == "openai" else anthropic_app()
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, log_level="warning")
