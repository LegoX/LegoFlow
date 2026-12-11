#!/usr/bin/env python3
"""Check a served model before an evaluation trusts it.

An evaluation is a measurement of the weights it meant to measure, and a served endpoint can be something else:
another revision, a base without the adapter, a thinking model behind a non-thinking profile, a tool-call parser
that lets no call through. This asks the endpoint four things and writes the answers down
(`legoflow.serving_check.v1`):

- `identity`: `/v1/models` lists every name the profile serves, the base's and the adapter's;
- `non_thinking`: a reply comes with no reasoning in it and with its token usage;
- `edit`: a tool call is parsed, and when carried out it writes to the file it names what it said;
- `adapter` (when the profile has one): the adapter's probabilities for a fixed prompt differ from its base's,
  which is what says the adapter is active under its own name.

Usage, from blocks/evaluator:
  LF_LLM_API_KEY=<key> python3 scripts/verify_local_model.py --base-url http://127.0.0.1:8100/v1 \
      --profile student.profile.json --out student.check.json [--workdir DIR]

The key is read from the environment and never written. A reply that cannot be read fails the check that asked
for it, and the report says why. Exit status: 0 when every check passes, 1 when one fails, 2 when an input is
missing or the endpoint cannot be reached.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

SCHEMA = "legoflow.serving_check.v1"
SUMMARY = "Check a served model before an evaluation trusts it."
FROZEN_PROMPT = "Complete the function in one line.\n\ndef add(a, b):\n    return"
EDIT_TEXT = "x = 3\n"
EDIT_TOOL = {"type": "function", "function": {
    "name": "write_file", "description": "Write the given text to the file at the given path.",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                   "required": ["path", "content"]}}}
TOLERANCE = 1e-3          # two replies whose logprobs differ by less than this are the same model's


class Unreachable(ValueError):
    """The endpoint could not be reached or refused the request: a fault of the run, not a reading of the model."""


def call(base_url: str, path: str, body: dict | None = None, key: str | None = None, timeout: float = 600.0) -> dict:
    """One request to an OpenAI-compatible endpoint."""
    request = urllib.request.Request(f"{base_url}{path}", data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as failure:
        raise Unreachable(f"{path} answered {failure.code}: {failure.read()[:300]!r}") from failure
    except (urllib.error.URLError, TimeoutError, ValueError) as failure:
        raise Unreachable(f"{path} could not be reached: {failure}") from failure


def chat(base_url: str, model: str, messages: list[dict], key: str | None, **extra) -> dict:
    """The first choice's message of one chat completion."""
    body = {"model": model, "messages": messages, "temperature": 0.0, "max_tokens": 64, **extra}
    reply = call(base_url, "/chat/completions", body, key)
    try:
        return reply["choices"][0]["message"] | {"_usage": reply.get("usage")}
    except (KeyError, IndexError, TypeError) as failure:
        raise ValueError(f"the reply to {model!r} has no message: {str(reply)[:200]}") from failure


def outcome(ok: bool, detail: str) -> dict:
    return {"ok": bool(ok), "detail": detail}


def identity(base_url: str, profile: dict, key: str | None) -> dict:
    """Every name the profile serves is listed."""
    expected = set(profile["served_names"].values())
    data = call(base_url, "/models", None, key).get("data")
    served = {str(model.get("id")) for model in (data if isinstance(data, list) else []) if isinstance(model, dict)}
    return outcome(expected <= served, f"expected {sorted(expected)}; served {sorted(served)}")


def non_thinking(base_url: str, model: str, key: str | None, thinking: bool) -> dict:
    """A reply carries no reasoning and reports its usage."""
    message = chat(base_url, model, [{"role": "user", "content": "Reply with the single word: ready"}], key,
                   **({} if thinking else {"chat_template_kwargs": {"enable_thinking": False}}))
    text = str(message.get("content") or "")
    leaked = any(tag in text.lower() for tag in ("<think>", "</think>")) or bool(message.get("reasoning_content"))
    usage = message.get("_usage") or {}
    counted = all(isinstance(usage.get(field), int) and usage[field] > 0 for field in ("prompt_tokens", "completion_tokens"))
    return outcome(not leaked and counted,
                   f"reasoning {'in' if leaked else 'absent from'} the reply; usage {usage or 'missing'}; text {text[:60]!r}")


def edit(base_url: str, model: str, key: str | None, workdir: Path, thinking: bool) -> dict:
    """A tool call is parsed; carried out where it said, it writes what it said."""
    target = (workdir / "edit_target.py").resolve()
    message = chat(base_url, model, [{"role": "user", "content": f"Write exactly this text to the file {target}: {EDIT_TEXT}"}],
                   key, max_tokens=256, tools=[EDIT_TOOL], tool_choice="auto",
                   **({} if thinking else {"chat_template_kwargs": {"enable_thinking": False}}))
    calls = [call for call in (message.get("tool_calls") or []) if isinstance(call, dict)]
    if not calls:
        return outcome(False, f"no tool call was parsed; text {str(message.get('content'))[:80]!r}")
    function = calls[0].get("function")
    if not isinstance(function, dict):
        return outcome(False, f"the call names no function: {str(calls[0])[:80]!r}")
    try:
        arguments = json.loads(function["arguments"]) if isinstance(function.get("arguments"), str) else {}
    except (ValueError, TypeError):
        return outcome(False, f"the call's arguments are not JSON: {function.get('arguments')!r}")
    path, content = Path(str(arguments.get("path", ""))).resolve(), str(arguments.get("content", ""))
    if function.get("name") != EDIT_TOOL["function"]["name"] or workdir.resolve() not in path.parents or path != target:
        return outcome(False, f"the call names {function.get('name')!r} and the path {path}, outside the one asked for")
    path.write_text(content, encoding="utf-8")
    return outcome(EDIT_TEXT.rstrip("\n") in content and path.read_text(encoding="utf-8") == content,
                   f"written {content!r} to {path.name}")


def top_logprobs(base_url: str, model: str, key: str | None, thinking: bool) -> dict[str, float]:
    """The first next token's probabilities for the fixed prompt, asked for as an evaluation asks."""
    body = {"model": model, "messages": [{"role": "user", "content": FROZEN_PROMPT}],
            "temperature": 0.0, "max_tokens": 1, "logprobs": True, "top_logprobs": 8,
            **({} if thinking else {"chat_template_kwargs": {"enable_thinking": False}})}
    reply = call(base_url, "/chat/completions", body, key)
    try:
        entry = reply["choices"][0]["logprobs"]["content"][0]["top_logprobs"]
        return {str(item["token"]): float(item["logprob"]) for item in entry}
    except (KeyError, IndexError, TypeError, ValueError) as failure:
        raise ValueError(f"{model!r} returned no readable logprobs: {str(reply)[:200]}") from failure


def adapter(base_url: str, profile: dict, key: str | None) -> dict:
    """The adapter answers the fixed prompt differently from its base."""
    names = profile["served_names"]
    thinking = bool(profile.get("thinking"))
    student, base = (top_logprobs(base_url, name, key, thinking) for name in (names["student"], names["base"]))
    moved = student.keys() != base.keys() or any(abs(student[token] - base[token]) > TOLERANCE for token in student.keys() & base.keys())
    return outcome(moved, f"the adapter's next-token probabilities {'differ' if moved else 'do not differ'} from the base's: "
                          f"student {student}; base {base}")


def guarded(run_check) -> dict:
    """One check's verdict. A reply that cannot be read fails its check and says why, so that the report is written
    whatever the server answered; an endpoint that could not be reached is still an error of the run."""
    try:
        return run_check()
    except Unreachable:
        raise
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as failure:
        return outcome(False, f"the reply could not be read: {type(failure).__name__}: {str(failure)[:300]}")


def check(base_url: str, profile: dict, key: str | None, workdir: Path) -> dict:
    """The four checks and their verdict."""
    thinking = bool(profile.get("thinking"))
    student = profile["served_names"].get("student") or profile["served_names"]["base"]
    checks = {"identity": guarded(lambda: identity(base_url, profile, key)),
              "non_thinking": guarded(lambda: non_thinking(base_url, student, key, thinking)),
              "edit": guarded(lambda: edit(base_url, student, key, workdir, thinking)),
              "adapter": guarded(lambda: adapter(base_url, profile, key)) if profile.get("adapter") else None}
    return {"schema": SCHEMA, "profile_sha256": profile.get("profile_sha256"), "base_url": base_url,
            "checks": checks, "ok": all(passed["ok"] for passed in checks.values() if passed)}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--base-url", required=True, help="the endpoint, up to and including /v1")
    parser.add_argument("--profile", type=Path, required=True, help="the serving profile (serving_profile.py)")
    parser.add_argument("--out", type=Path, help="where the report is written as JSON")
    parser.add_argument("--workdir", type=Path, default=Path("."), help="where the edit check's file is written")
    parser.add_argument("--key-env", default="LF_LLM_API_KEY", help="the environment variable that holds the key")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    import os

    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        profile = json.loads(args.profile.read_text(encoding="utf-8"))
        if not isinstance(profile, dict) or "served_names" not in profile:
            raise ValueError(f"{args.profile} is not a serving profile")
        args.workdir.mkdir(parents=True, exist_ok=True)
        report = check(args.base_url.rstrip("/"), profile, os.environ.get(args.key_env), args.workdir)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    for name, passed in report["checks"].items():
        print(f"[{'PASS' if passed is None or passed['ok'] else 'FAIL'}] {name}: "
              f"{passed['detail'] if passed else 'no adapter to compare'}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
