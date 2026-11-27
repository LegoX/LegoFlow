"""LiteLLM proxy callback: never hand an agent a response whose stream was cut.

The upstream gateway sits behind a proxy that closes slow streams. LiteLLM turns
such a cut into a *successful* message: the agent receives HTTP 200, the text it
already got, and `stop_reason: end_turn` instead of `tool_use`, so a headless
agent treats a one-line preamble ("I'll start by exploring...") as its final
answer and exits. Nothing raises, so no retry logic ever sees it.

This callback buffers each Anthropic Messages stream, checks its shape, and when
it is malformed re-issues the request through the proxy itself (a loopback, so
logging and routing see a normal call) before yielding anything to the client:

  cut         no terminal `message_stop`, or a `tool_use` block that does not end
              in `stop_reason: tool_use`  -> re-issue the request unchanged
  force_tool  text-only reply on the first turn of a tool-bearing conversation,
              a bare preamble ("Let me ...", "I'll ..."), or reasoning that
              stopped without a text or a tool call -> re-issue with
              `tool_choice: any`. Never when the client constrained the choice
              itself (`tool_choice` none or a named tool), and never for a
              stop the model or a filter chose (output limit, refusal).

Text-only replies later in a conversation are the agent's final answer and are
left alone. Every other endpoint passes through untouched. A re-issue is the
client's own request again, through the proxy, at most `RETRIES` times deep.

A well-formed stream gets one repair first (thinking, default on):

  thinking    the model's reasoning arrives as `thinking_delta` events inside a
              block opened as `text` -> the reasoning is moved into a `thinking`
              block of its own. LiteLLM 1.83 opens the first block of a
              translated chat stream as `text` whatever the first delta is.
              Claude Code throws on a `thinking_delta` in a text block and
              recovers by sending the whole request again without streaming, so
              without this every reasoned step is generated and billed twice.

Knobs (environment, read by the proxy process):
  LEGOFLOW_PROXY_GUARD_RETRIES        re-issues per request (default 3)
  LEGOFLOW_PROXY_GUARD_FORCE_TOOL     first-turn / preamble rescue (default 1)
  LEGOFLOW_PROXY_GUARD_THINKING       reasoning-block repair (default 1)
  LEGOFLOW_PROXY_GUARD_LOG            JSONL event log path (default: no log)

Set by the proxy launcher: LITELLM_PORT (loopback target) and LITELLM_MASTER_KEY
(loopback authentication). The callback is declared in
`litellm_settings.callbacks` as "legoflow_proxy_guard.proxy_guard"; LiteLLM loads
it from the generated config's directory, so copy this file next to that config.
"""

from __future__ import annotations

import json
import os
import re
import time
from urllib.parse import urlparse

try:
    import httpx
    from litellm.integrations.custom_logger import CustomLogger
except ModuleNotFoundError:  # the proxy always has both; tests import the helpers alone
    httpx = None
    CustomLogger = object

DEPTH_HEADER = "x-legoflow-proxy-guard"
# Hop-by-hop and per-connection headers never survive a re-issue.
DROP_HEADERS = {"host", "content-length", "connection", "accept-encoding", "transfer-encoding", DEPTH_HEADER}
# Everything the Messages API accepts that changes generation. The proxy adds
# bookkeeping keys to the request dict; only these travel on the loopback.
FORWARD_FIELDS = (
    "model", "messages", "system", "tools", "tool_choice", "max_tokens", "metadata",
    "stop_sequences", "stream", "temperature", "top_p", "top_k", "thinking",
    "output_config", "context_management", "service_tier",
)
# A single short sentence announcing an action is a preamble to a tool call the
# stream never delivered, not an answer. Anchored at the start and bounded in
# length so real summaries (headings, lists, code blocks) never match.
_PREAMBLE = re.compile(
    r"\A(?:ok(?:ay)?[,.!]?|sure[,.!]?|now[,.!?]?|first[,.!?]?|next[,.!?]?)?\s*"
    r"(?:i(?:'ll| will|'m going to| am going to)|let(?:'s| me)|we(?:'ll| will))\b",
    re.IGNORECASE,
)
PREAMBLE_MAX_CHARS = 240


def parse_anthropic_sse(blob: bytes) -> dict:
    """Summarise an Anthropic Messages SSE stream (the `data:` payloads only)."""
    out = {"events": 0, "tool_use": 0, "stop_reason": None, "text": "", "thinking": "", "message_stop": False}
    for line in blob.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        out["events"] += 1
        kind = event.get("type")
        if kind == "content_block_start":
            if (event.get("content_block") or {}).get("type") == "tool_use":
                out["tool_use"] += 1
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                out["text"] += delta.get("text") or ""
            elif delta.get("type") == "thinking_delta":
                out["thinking"] += delta.get("thinking") or ""
        elif kind == "message_delta":
            out["stop_reason"] = (event.get("delta") or {}).get("stop_reason") or out["stop_reason"]
        elif kind == "message_stop":
            out["message_stop"] = True
    return out


def is_preamble(text: str) -> bool:
    text = text.strip()
    return bool(text) and len(text) <= PREAMBLE_MAX_CHARS and "\n\n" not in text and bool(_PREAMBLE.match(text))


def apply_rescue(body: dict, kind: str) -> dict:
    """The request as it is re-issued for a rescue of this kind (a cut is re-sent unchanged)."""
    if kind == "force_tool" and not (isinstance(body.get("tool_choice"), dict) and body["tool_choice"].get("type") == "any"):
        body["tool_choice"] = {"type": "any"}     # one that already asked for any tool is re-sent as it was
    return body


def is_pinned(tool_choice) -> bool:
    """True when the client constrained the choice itself: no tools, or one named tool.
    "any" asks for some tool call, which is also what the guard's own re-issue sends."""
    if tool_choice is None or tool_choice == "auto":
        return False
    return not (isinstance(tool_choice, dict) and tool_choice.get("type") in ("auto", "any"))


# Stops the model or a filter chose. The bridge reports an output limit as
# max_tokens and collapses every other upstream finish reason (a content
# filter included) into end_turn.
FINAL_STOP_REASONS = ("max_tokens", "stop_sequence", "refusal")


def classify(summary: dict, *, has_tools: bool, first_turn: bool, force_tool: bool = True, tool_choice=None) -> str | None:
    """Rescue kind for a finished stream, or None when it is a well-formed answer."""
    if not summary["message_stop"]:
        return "cut"
    if summary["tool_use"]:
        # A message that contains tool calls always ends in tool_use; any other
        # stop reason means LiteLLM closed a stream the gateway cut.
        return None if summary["stop_reason"] == "tool_use" else "cut"
    # A client that pinned the choice (no tools, or one tool) is never overridden.
    if not force_tool or not has_tools or is_pinned(tool_choice):
        return None
    if not summary["text"].strip():
        # A reply with no text and no tool call ends a headless agent's session
        # (3 of 2,186 kept replies in one campaign; each ended a trial). Nothing
        # at all is never an answer either: the model reasoned and stopped, or
        # the upstream stream was cut before its first content and the proxy's
        # bridge closed it as an empty reply, message_stop included (18 of 25
        # cut requests in one loaded run reached the agent that way). A reply cut
        # at the output limit is a reasoning runaway and is left alone.
        return None if summary["stop_reason"] in FINAL_STOP_REASONS else "force_tool"
    if first_turn:
        return "force_tool"
    return "force_tool" if is_preamble(summary["text"]) else None


THINKING_DELTAS = ("thinking_delta", "signature_delta")
THINKING_START = {"type": "content_block_start", "content_block": {"type": "thinking", "thinking": ""}}


def _sse_records(blob: bytes) -> list[tuple[bytes, dict | None]]:
    """(raw record, decoded `data:` payload) for each SSE record; the payload is None when it is not JSON."""
    records = []
    for record in blob.split(b"\n\n"):
        if not record.strip():
            continue
        payload = None
        for line in record.split(b"\n"):
            if line.startswith(b"data:"):
                try:
                    payload = json.loads(line[5:].strip())
                except ValueError:
                    payload = None
        records.append((record, payload))
    return records


def _sse(event: dict) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n".encode()


def _regroup(start: dict, deltas: list[dict]) -> list[tuple[dict, list[dict]]] | None:
    """(start, delta events) blocks in which no reasoning sits in a block of another kind; None when nothing moves."""
    kind = (start.get("content_block") or {}).get("type")
    is_reasoning = [(event.get("delta") or {}).get("type") in THINKING_DELTAS for event in deltas]
    if kind == "thinking" or not any(is_reasoning):
        return None
    # The same order as the non-streaming reply: reasoning, then the block itself.
    reasoning = [event for event, yes in zip(deltas, is_reasoning) if yes]
    own = [event for event, yes in zip(deltas, is_reasoning) if not yes]
    blocks = []
    if any((event.get("delta") or {}).get(key) for event in reasoning for key in ("thinking", "signature")):
        blocks.append((THINKING_START, reasoning))   # an empty reasoning string is not worth a block
    # The bridge opens a text block for the first chunk even when the model
    # only reasoned; that empty block is not worth keeping.
    text = "".join((event.get("delta") or {}).get("text", "") for event in own)
    if kind != "text" or text:
        blocks.append((start, own))
    return blocks


def repair_thinking_stream(blob: bytes) -> bytes:
    """Move reasoning deltas into `thinking` content blocks; a stream without any comes back as is."""
    if b"thinking_delta" not in blob and b"signature_delta" not in blob:
        return blob
    out: list[bytes] = []
    open_block = None
    index = 0
    changed = False

    def close(start: dict, deltas: list[dict]) -> None:
        nonlocal index, changed
        regrouped = _regroup(start, deltas)
        changed = changed or regrouped is not None
        for block_start, block_deltas in regrouped or [(start, deltas)]:
            out.append(_sse({**block_start, "index": index}))
            out.extend(_sse({**delta, "index": index}) for delta in block_deltas)
            out.append(_sse({"type": "content_block_stop", "index": index}))
            index += 1

    for record, payload in _sse_records(blob):
        kind = payload.get("type") if isinstance(payload, dict) else None
        if kind == "content_block_start":
            open_block = (payload, [])
        elif kind == "content_block_delta" and open_block:
            open_block[1].append(payload)
        elif kind == "content_block_stop" and open_block:
            close(*open_block)
            open_block = None
        else:
            out.append(record + b"\n\n")
    return b"".join(out) if changed else blob


def _int_env(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return max(0, value)


class ProxyGuard(CustomLogger):
    def __init__(self) -> None:
        self.max_retries = _int_env("LEGOFLOW_PROXY_GUARD_RETRIES", 3)
        self.force_tool = os.environ.get("LEGOFLOW_PROXY_GUARD_FORCE_TOOL", "1").strip().lower() not in {"0", "false", "no", "off"}
        self.repair_thinking = os.environ.get("LEGOFLOW_PROXY_GUARD_THINKING", "1").strip().lower() not in {"0", "false", "no", "off"}
        self.log_path = os.environ.get("LEGOFLOW_PROXY_GUARD_LOG", "")

    def _log(self, **event) -> None:
        if not self.log_path:
            return
        event["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass

    @staticmethod
    def _depth(request_data: dict) -> int:
        """Re-issue depth, as told by a request header. A client sends the first
        request, so the value is theirs: clamped at 0 it can only shorten the
        chain, never extend it past max_retries."""
        headers = (request_data.get("proxy_server_request") or {}).get("headers") or {}
        value = next((v for k, v in headers.items() if k.lower() == DEPTH_HEADER), "0")
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _original_body(request_data: dict) -> dict:
        source = request_data.get("proxy_server_request") or {}
        body = source.get("body") if isinstance(source.get("body"), dict) else {}
        merged = {**request_data, **body}
        return {key: merged[key] for key in FORWARD_FIELDS if key in merged}

    @staticmethod
    def _loopback_url(request_data: dict) -> str:
        original = urlparse((request_data.get("proxy_server_request") or {}).get("url") or "")
        port = os.environ.get("LITELLM_PORT") or original.port or (443 if original.scheme == "https" else 80)
        return f"http://127.0.0.1:{port}{original.path}{'?' + original.query if original.query else ''}"

    def _headers(self, request_data: dict, depth: int) -> dict:
        # LiteLLM's header snapshot does not carry usable credentials, so the
        # loopback authenticates with the proxy's own master key instead.
        headers = {
            k: v for k, v in ((request_data.get("proxy_server_request") or {}).get("headers") or {}).items()
            if k.lower() not in DROP_HEADERS and k.lower() not in ("authorization", "x-api-key")
        }
        headers["Authorization"] = "Bearer " + os.environ.get("LITELLM_MASTER_KEY", "")
        headers[DEPTH_HEADER] = str(depth + 1)
        return headers

    async def _reissue(self, request_data: dict, body: dict):
        async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10.0)) as client:
            async with client.stream("POST", self._loopback_url(request_data), json=body,
                                     headers=self._headers(request_data, self._depth(request_data))) as response:
                if response.status_code != 200:
                    raise RuntimeError(f"loopback re-issue returned HTTP {response.status_code}")
                async for chunk in response.aiter_bytes():
                    yield chunk

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
        url = (request_data.get("proxy_server_request") or {}).get("url") or ""
        depth = self._depth(request_data)
        if "/messages" not in urlparse(url).path:
            async for chunk in response:
                yield chunk
            return

        started = time.time()
        buffered: list[bytes] = []
        kind = None
        summary: dict = {}
        try:
            async for chunk in response:
                buffered.append(chunk if isinstance(chunk, bytes) else str(chunk).encode())
        except Exception as exc:  # a hard cut surfaces as an exception mid-stream
            kind = f"cut:{type(exc).__name__}"
        body = self._original_body(request_data)        # what the client asked for
        if kind is None:
            summary = parse_anthropic_sse(b"".join(buffered))
            # A re-issue of a cut stream carries the client's own choice, which still
            # holds; one of a forced request carries "any", which is not a pin, so a
            # reply to it that comes back empty is rescued again.
            kind = classify(summary, has_tools=bool(body.get("tools")), tool_choice=body.get("tool_choice"),
                            first_turn=not any(m.get("role") == "assistant" for m in body.get("messages") or []),
                            force_tool=self.force_tool)
        if kind is None:
            if self.repair_thinking:
                blob = b"".join(buffered)
                repaired = repair_thinking_stream(blob)
                if repaired is not blob:
                    self._log(event="repair", kind="thinking", bytes=len(blob), model=request_data.get("model"))
                    yield repaired
                    return
            for chunk in buffered:
                yield chunk
            return
        if depth >= self.max_retries:  # bounded: hand over the unguarded reply
            for chunk in buffered:
                yield chunk
            return

        self._log(event="rescue", kind=kind, depth=depth, buffered_bytes=sum(len(c) for c in buffered),
                  wait_s=round(time.time() - started, 1), model=request_data.get("model"), stop_reason=summary.get("stop_reason"))
        body = apply_rescue(body, kind)
        try:
            async for chunk in self._reissue(request_data, body):
                yield chunk
            self._log(event="reissued", kind=kind, depth=depth, total_s=round(time.time() - started, 1))
        except Exception as exc:
            # Degrade to the unguarded behaviour rather than fail the call: the
            # job-level repair pass still re-runs trials the agent abandoned.
            self._log(event="reissue-failed", kind=kind, depth=depth, error=repr(exc)[:300],
                      total_s=round(time.time() - started, 1))
            for chunk in buffered:
                yield chunk


proxy_guard = ProxyGuard()
