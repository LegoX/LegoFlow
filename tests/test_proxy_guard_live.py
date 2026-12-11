"""End-to-end check of the proxy guard on the real LiteLLM proxy build.

Runs only where a block's LiteLLM venv exists (a developer checkout); CI has no
LiteLLM and skips. A mock upstream reproduces the gateway failure shapes and an
Anthropic-format streaming client observes what the agent would receive.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LITELLM = ROOT / "blocks" / "tracer" / "artifacts" / "env" / "litellm-venv" / "bin" / "litellm"
MASTER_KEY = "legoflow-local-proxy-key"

pytestmark = pytest.mark.skipif(not LITELLM.is_file(), reason="needs a block LiteLLM venv")

BASE = {"id": "chatcmpl-mock", "object": "chat.completion.chunk", "created": 1, "model": "mock-model"}
STATE = {"left": 0, "mode": "ok", "calls": []}


def sse(payload) -> bytes:
    return ("data: " + json.dumps(payload) + "\n\n").encode()


def content_pieces():
    yield sse({**BASE, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
    for part in ["I'll start by ", "exploring the repository ", "structure to understand the codebase."]:
        yield sse({**BASE, "choices": [{"index": 0, "delta": {"content": part}, "finish_reason": None}]})
    yield sse({**BASE, "choices": [{"index": 0, "delta": {"tool_calls": [
        {"index": 0, "id": "call_mock1", "type": "function", "function": {"name": "Bash", "arguments": ""}}]},
        "finish_reason": None}]})
    for argument in ['{"com', 'mand":', ' "ls ', '-la &&', ' git st', 'atus"}']:
        yield sse({**BASE, "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": argument}}]}, "finish_reason": None}]})


def reasoning_pieces():
    """A thinking model's stream: reasoning first, then a normal answer (what the gateway sends)."""
    for part in ["The test fails because ", "the index is off by one."]:
        yield sse({**BASE, "choices": [{"index": 0, "delta": {"reasoning_content": part}, "finish_reason": None}]})


def finish(reason):
    yield sse({**BASE, "choices": [{"index": 0, "delta": {}, "finish_reason": reason}]})
    yield b"data: [DONE]\n\n"


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        STATE["calls"].append(body.get("tool_choice"))
        mode = "ok"
        if STATE["left"]:       # a queue of modes when a test needs the failures to differ
            queue = STATE.setdefault("modes", [])
            mode, STATE["left"] = (queue.pop(0) if queue else STATE["mode"]), STATE["left"] - 1

        if mode == "gone":  # closed before any content: the proxy's bridge hands this on as an empty reply
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True
            return

        if mode == "abort":  # chunked body closed before its terminating chunk
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for piece in list(content_pieces())[:6]:
                self.wfile.write(("%x\r\n" % len(piece)).encode() + piece + b"\r\n")
                self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        if mode == "silent":  # nothing at all: may be a filtered reply, which the bridge reports as end_turn
            self.wfile.write(sse({**BASE, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]}))
            self.wfile.write(sse({**BASE, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}))
            self.wfile.write(b"data: [DONE]\n\n")
        elif mode == "empty":  # the model reasons, then stops without a tool call
            self.wfile.write(sse({**BASE, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]}))
            for piece in reasoning_pieces():
                self.wfile.write(piece)
            self.wfile.write(sse({**BASE, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}))
            self.wfile.write(b"data: [DONE]\n\n")
        elif mode == "reasoning":
            for piece in reasoning_pieces():
                self.wfile.write(piece)
            for piece in content_pieces():
                self.wfile.write(piece)
            self.wfile.flush()
            for piece in finish("tool_calls"):
                self.wfile.write(piece)
        elif mode == "text":  # a bare preamble offered as the whole answer
            self.wfile.write(sse({**BASE, "choices": [{"index": 0, "delta": {"content": "I'll start by exploring the repository."}, "finish_reason": None}]}))
            self.wfile.write(sse({**BASE, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}))
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            for piece in content_pieces():
                self.wfile.write(piece)
            self.wfile.flush()
            if mode != "trunc":  # trunc: close without the finish chunk
                for piece in finish("tool_calls"):
                    self.wfile.write(piece)
        self.wfile.flush()
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.close_connection = True


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_port(port: int, process: subprocess.Popen, seconds: int = 180) -> None:
    for _ in range(seconds):
        if process.poll() is not None:
            raise AssertionError("proxy exited early")
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(1)
    raise AssertionError("proxy never listened")


def agent_view(port: int, payload_extra: dict | None = None, headers_extra: dict | None = None) -> dict:
    """Send a Claude-Code-style Messages request and summarise the SSE reply."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/messages?beta=true",
        data=json.dumps({
            "model": "mock-model", "max_tokens": 1024, "system": "You are a coding agent. Use tools.",
            "tools": [{"name": "Bash", "description": "run a shell command",
                       "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}],
            "messages": [{"role": "user", "content": "Fix the failing test."}],
            "stream": True, "temperature": 0.7,
            # Claude Code with a reasoning-effort setting; without it the proxy drops reasoning from the reply
            "reasoning_effort": "high", "output_config": {"effort": "high"}, **(payload_extra or {}),
        }).encode(),
        headers={"Content-Type": "application/json", "x-api-key": MASTER_KEY, "anthropic-version": "2023-06-01", **(headers_extra or {})})
    with urllib.request.urlopen(request, timeout=300) as response:
        raw = response.read()
    view = {"stop_reason": None, "tool_use": 0, "arg_deltas": 0, "message_stop": False, "blocks": [], "raw": raw}
    open_block = None
    for line in raw.decode().splitlines():
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "content_block_start":
            open_block = event["content_block"]["type"]
            if open_block == "tool_use":
                view["tool_use"] += 1
        elif kind == "content_block_delta":
            # Claude Code's rule: a delta must belong to the kind of block that is open
            delta = event["delta"]["type"]
            owner = {"thinking_delta": "thinking", "signature_delta": "thinking", "text_delta": "text",
                     "input_json_delta": "tool_use"}[delta]
            view["blocks"].append((open_block, delta))
            assert open_block == owner, f"{delta} arrived in a {open_block} block"
            if delta == "input_json_delta":
                view["arg_deltas"] += 1
        elif kind == "message_delta":
            view["stop_reason"] = event["delta"].get("stop_reason")
        elif kind == "message_stop":
            view["message_stop"] = True
    return view


def launch_stack(work: Path, extra_env: dict | None = None):
    """A mock upstream behind the real proxy build; returns the proxy port and a stop function."""
    upstream_port, proxy_port = free_port(), free_port()
    config = work / "litellm_guard.yaml"
    config.write_text(
        "model_list:\n"
        "  - model_name: mock-model\n"
        "    litellm_params:\n"
        "      model: openai/mock-model\n"
        f"      api_base: http://127.0.0.1:{upstream_port}/v1\n"
        "      api_key: mock-key\n"
        "general_settings:\n"
        f"  master_key: {MASTER_KEY}\n"
        "  disable_spend_logs: true\n"
        "litellm_settings:\n"
        "  drop_params: true\n"
        "  use_chat_completions_url_for_anthropic_messages: true\n"
        '  callbacks: ["trajectory_logger.trajectory_logger", "legoflow_proxy_guard.proxy_guard"]\n')
    (work / "legoflow_proxy_guard.py").write_text((ROOT / "scripts" / "legoflow_proxy_guard.py").read_text())
    # LiteLLM loads callbacks by file path, so the stand-in imports only LiteLLM.
    (work / "trajectory_logger.py").write_text(
        "from litellm.integrations.custom_logger import CustomLogger\n\n\n"
        "class TrajectoryLogger(CustomLogger):\n    pass\n\n\ntrajectory_logger = TrajectoryLogger()\n")

    server = ThreadingHTTPServer(("127.0.0.1", upstream_port), Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proxy = subprocess.Popen(
        [str(LITELLM), "--config", str(config), "--host", "127.0.0.1", "--port", str(proxy_port), "--num_workers", "1"],
        stdout=subprocess.DEVNULL, stderr=(work / "proxy.log").open("wb"),
        env={**os.environ, "LITELLM_MASTER_KEY": MASTER_KEY, "LITELLM_PORT": str(proxy_port),
             "LITELLM_CONFIG": str(config), **(extra_env or {})})

    def stop():
        proxy.terminate()
        try:
            proxy.wait(15)
        except subprocess.TimeoutExpired:
            proxy.kill()
        server.shutdown()

    try:
        wait_port(proxy_port, proxy)
    except BaseException:
        stop()
        raise
    return proxy_port, stop


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    port, stop = launch_stack(tmp_path_factory.mktemp("proxy_guard"))
    yield port
    stop()


def run(stack, mode: str, failures: int):
    STATE.update(left=failures, mode=mode, calls=[], modes=[])
    return agent_view(stack), len(STATE["calls"]), STATE["calls"]


def test_healthy_stream_is_untouched(stack):
    view, calls, _ = run(stack, "ok", 0)
    assert (calls, view["stop_reason"], view["tool_use"], view["arg_deltas"]) == (1, "tool_use", 1, 6)


def test_cut_before_the_finish_chunk_is_reissued(stack):
    view, calls, choices = run(stack, "trunc", 1)
    assert calls == 2 and "required" not in choices          # same request, sent again
    assert (view["stop_reason"], view["tool_use"], view["arg_deltas"]) == ("tool_use", 1, 6)


def test_hard_cut_inside_the_body_is_reissued(stack):
    view, calls, _ = run(stack, "abort", 2)
    assert calls == 3
    assert (view["stop_reason"], view["tool_use"], view["arg_deltas"]) == ("tool_use", 1, 6)


def test_bare_preamble_is_reissued_forcing_a_tool_call(stack):
    view, calls, choices = run(stack, "text", 1)
    assert calls == 2 and choices == [None, "required"]
    assert (view["stop_reason"], view["tool_use"]) == ("tool_use", 1)


def test_reasoning_arrives_in_a_thinking_block(stack):
    view, calls, _ = run(stack, "reasoning", 1)                  # the mock applies a mode only while failures are queued

    assert calls == 1                                            # repaired in place, not re-issued
    assert (view["stop_reason"], view["tool_use"], view["arg_deltas"]) == ("tool_use", 1, 6)
    kinds = [owner for owner, _ in view["blocks"]]
    assert kinds[0] == "thinking" and "text" in kinds and kinds[-1] == "tool_use"


def test_thinking_repair_switch_leaves_the_proxy_builds_stream_alone(tmp_path_factory):
    """The ablation switch off: LiteLLM 1.83 itself files the reasoning inside the text block."""
    bare, stop = launch_stack(tmp_path_factory.mktemp("proxy_guard_bare"), {"LEGOFLOW_PROXY_GUARD_THINKING": "0"})
    try:
        STATE.update(left=1, mode="reasoning", calls=[])
        with pytest.raises(AssertionError, match="thinking_delta arrived in a text block"):
            agent_view(bare)
    finally:
        stop()


def test_reply_without_text_or_tool_call_is_reissued_forcing_a_tool_call(stack):
    view, calls, choices = run(stack, "empty", 1)

    assert calls == 2 and choices == [None, "required"]
    assert (view["stop_reason"], view["tool_use"]) == ("tool_use", 1)


def test_reply_with_nothing_at_all_is_reissued_too(stack):
    """Whatever produces it (a model that returns nothing, a filtered reply), it ends the agent's session."""
    view, calls, choices = run(stack, "silent", 1)

    assert calls == 2 and choices == [None, "required"]
    assert (view["stop_reason"], view["tool_use"]) == ("tool_use", 1)


def test_a_stream_cut_before_its_first_content_is_reissued(stack):
    """The proxy's bridge closes such a stream as a reply with nothing in it, message_stop
    included, so it does not look like a cut: in one loaded run 18 of 25 cut requests
    reached the agent this way while the guard logged nothing."""
    view, calls, choices = run(stack, "gone", 1)

    assert calls == 2 and choices == [None, "required"]
    assert (view["stop_reason"], view["tool_use"], view["arg_deltas"]) == ("tool_use", 1, 6)


def test_a_forced_request_that_comes_back_empty_is_reissued_again(stack):
    """The re-issue carries the forced tool call this guard asked for; that is not the client's pin,
    so a second cut is rescued too (under load every second attempt of the hard-cut test ended here)."""
    view, calls, choices = run(stack, "gone", 2)

    assert calls == 3 and choices == [None, "required", "required"]     # "any" reaches the upstream as "required"
    assert (view["stop_reason"], view["tool_use"], view["arg_deltas"]) == ("tool_use", 1, 6)


def test_a_client_pin_survives_the_re_issue_of_a_cut_stream(stack):
    """The re-issue of a cut stream carries the client's own choice. What answers it is the
    client's to deal with: the guard must not force a tool call the client ruled out."""
    STATE.update(left=2, mode="trunc", modes=["trunc", "text"], calls=[])
    view = agent_view(stack, payload_extra={"tool_choice": {"type": "none"}})

    assert STATE["calls"] == ["none", "none"]                      # cut once, sent again unchanged, then left alone
    assert (view["stop_reason"], view["tool_use"]) == ("end_turn", 0)


def test_a_client_that_pinned_the_tool_choice_is_not_overridden(stack):
    view, calls, choices = run(stack, "text", 1)

    # the same bare preamble that is re-issued with a forced tool call when the choice is auto
    STATE.update(left=1, mode="text", calls=[])
    agent_view(stack, payload_extra={"tool_choice": {"type": "none"}})
    assert STATE["calls"] == ["none"]                          # one request, the client's own choice forwarded


def test_a_client_cannot_extend_the_reissue_chain_with_its_own_depth_header(stack):
    view, calls, _ = run(stack, "trunc", 9)
    assert calls == 4                                          # 1 + 3 re-issues, then the unguarded reply

    STATE.update(left=9, mode="trunc", calls=[])
    agent_view(stack, headers_extra={"x-legoflow-proxy-guard": "-999999"})
    assert len(STATE["calls"]) == 4


def test_reissue_is_bounded(stack):
    view, calls, _ = run(stack, "trunc", 9)                    # 1 + 3 re-issues, then the unguarded reply
    assert calls == 4 and view["stop_reason"] == "end_turn"
