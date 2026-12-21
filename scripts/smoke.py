"""Point a stock OpenAI SDK client at a running gateway and check the answers.

python scripts/smoke.py --url http://localhost:8000 --key sy-...
"""

import argparse
import os
import sys

import openai


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--key", default=os.environ.get("SWITCHYARD_KEY", ""))
    args = parser.parse_args()

    try:
        openai.OpenAI(base_url=f"{args.url}/v1", api_key="sy-wrong", max_retries=0).models.list()
    except openai.AuthenticationError:
        print("wrong key: 401 as expected")
    else:
        print("a wrong key was accepted", file=sys.stderr)
        return 1

    sdk = openai.OpenAI(base_url=f"{args.url}/v1", api_key=args.key)
    models = sorted(m.id for m in sdk.models.list())
    print(f"models: {', '.join(models)}")
    for model in models:
        reply = sdk.chat.completions.create(
            model=model, messages=[{"role": "user", "content": "How long does a canary run?"}]
        )
        text = reply.choices[0].message.content or ""
        usage = reply.usage
        print(f"{model}: {usage.total_tokens if usage else '?'} tokens, {text!r}")
        if "How long does a canary run?" not in text:
            print("unexpected answer", file=sys.stderr)
            return 1
    streamed = "".join(
        chunk.choices[0].delta.content or ""
        for chunk in sdk.chat.completions.create(
            model=models[0],
            messages=[{"role": "user", "content": "How long does a canary run?"}],
            stream=True,
        )
        if chunk.choices
    )
    print(f"{models[0]} streamed: {streamed!r}")
    if "How long does a canary run?" not in streamed:
        print("unexpected streamed answer", file=sys.stderr)
        return 1
    try:
        sdk.chat.completions.create(model="missing", messages=[{"role": "user", "content": "x"}])
    except openai.NotFoundError:
        print("unknown model: 404 as expected")
    else:
        print("unknown model was accepted", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
