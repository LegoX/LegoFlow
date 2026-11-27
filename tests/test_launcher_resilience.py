"""Launch-time resilience shared by Tracer and Evaluator: the proxy guard, the
agent-only timeout, the concurrency cap, and the Docker network-pool capacity."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest
import yaml

from test_evaluator_repeats import make_stub_tree, run_start_sh, state_lines

ROOT = Path(__file__).resolve().parents[1]
_BASH = shutil.which("bash") or "/bin/bash"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace(".py", ""), ROOT / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load("legoflow_proxy_guard.py")


def sse(*events) -> bytes:
    return b"".join(b"event: x\ndata: " + json.dumps(e).encode() + b"\n\n" for e in events)


def start(kind):
    return {"type": "content_block_start", "content_block": {"type": kind}}


TEXT = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "I'll start by exploring the repo."}}
TOOL = {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": "{"}}
STOP = {"type": "message_stop"}


@pytest.mark.parametrize("header, expected", [(None, 0), ("0", 0), ("2", 2), ("-9", 0), ("-999999", 0), ("abc", 0), ("", 0)])
def test_reissue_depth_from_a_client_header_is_clamped(header, expected):
    headers = {} if header is None else {"X-LegoFlow-Proxy-Guard": header}
    assert guard.ProxyGuard._depth({"proxy_server_request": {"headers": headers}}) == expected


@pytest.mark.parametrize("blob, expected", [
    (sse(start("text"), TEXT, {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, STOP),
     {"events": 4, "tool_use": 0, "stop_reason": "end_turn", "text": "I'll start by exploring the repo.", "thinking": "", "message_stop": True}),
    (sse(start("tool_use"), TOOL), {"events": 2, "tool_use": 1, "stop_reason": None, "text": "", "thinking": "", "message_stop": False}),
    (b"data: not-json\n\ndata: [DONE]\n\n", {"events": 0, "tool_use": 0, "stop_reason": None, "text": "", "thinking": "", "message_stop": False}),
    (b"", {"events": 0, "tool_use": 0, "stop_reason": None, "text": "", "thinking": "", "message_stop": False}),
    # reasoning is kept apart from text: an empty reply is only rescued when it carried some
    (sse(start("text"), {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Let me look. "}},
         {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "At the tests."}}),
     {"events": 3, "tool_use": 0, "stop_reason": None, "text": "", "thinking": "Let me look. At the tests.", "message_stop": False}),
])
def test_parse_anthropic_sse(blob, expected):
    assert guard.parse_anthropic_sse(blob) == expected


def summary(**overrides):
    base = {"events": 4, "tool_use": 0, "stop_reason": "end_turn", "text": "Done. All tests pass.", "message_stop": True}
    return {**base, **overrides}


@pytest.mark.parametrize("summary_kwargs, classify_kwargs, expected", [
    # a tool call that does not end in tool_use is a stream the gateway cut
    ({"tool_use": 1, "stop_reason": "end_turn"}, {}, "cut"),
    ({"tool_use": 1, "stop_reason": None}, {}, "cut"),
    ({"tool_use": 2, "stop_reason": "tool_use"}, {}, None),
    # no terminal event at all
    ({"message_stop": False}, {}, "cut"),
    # text-only on the first turn of a tool-bearing conversation
    ({"text": "I'll start by exploring the repository."}, {"first_turn": True}, "force_tool"),
    # text-only final answers later in the conversation are left alone
    ({"text": "Done. All tests pass."}, {"first_turn": False}, None),
    ({"text": "## Summary\nLet me explain the fix:\n- a\n- b"}, {"first_turn": False}, None),
    # a bare preamble at any turn announces a tool call the stream never delivered
    ({"text": "Let me check the parser before editing."}, {"first_turn": False}, "force_tool"),
    ({"text": "Now I'll run the test suite to confirm."}, {"first_turn": False}, "force_tool"),
    # reasoning that stops without a text or a tool call ends a headless agent's session with an empty result
    ({"text": "", "thinking": "Let me look at the tests.", "stop_reason": "end_turn"}, {"first_turn": False}, "force_tool"),
    ({"text": "  \n", "thinking": "Let me look at the tests.", "stop_reason": None}, {"first_turn": False}, "force_tool"),
    # a reply cut at the output limit is a reasoning runaway: re-issuing would only pay for another
    ({"text": "", "thinking": "Let me look" * 5000, "stop_reason": "max_tokens"}, {"first_turn": False}, None),
    # nothing at all is also what a stream cut before its first content looks like once the
    # proxy's bridge has closed it (message_stop included), so it is re-issued too
    ({"text": "", "thinking": "", "stop_reason": "end_turn"}, {"first_turn": False}, "force_tool"),
    ({"text": "", "thinking": "", "stop_reason": None}, {"first_turn": False}, "force_tool"),
    ({"text": "", "thinking": "Let me look.", "stop_reason": "stop_sequence"}, {"first_turn": False}, None),
    ({"text": "", "thinking": "Let me look.", "stop_reason": "refusal"}, {"first_turn": False}, None),
    ({"text": "", "thinking": "Let me look.", "stop_reason": "end_turn"}, {"first_turn": False, "has_tools": False}, None),
    # a client that constrained the choice itself is never overridden; auto or unset is left as before
    ({"text": "", "thinking": "Let me look.", "stop_reason": "end_turn"}, {"tool_choice": {"type": "none"}}, None),
    ({"text": "", "thinking": "Let me look.", "stop_reason": "end_turn"}, {"tool_choice": {"type": "tool", "name": "Bash"}}, None),
    ({"text": "I'll start by exploring."}, {"first_turn": True, "tool_choice": {"type": "none"}}, None),
    ({"text": "I'll start by exploring."}, {"first_turn": True, "tool_choice": "none"}, None),
    # "any" asks for a tool call: a bare preamble in answer to it is re-issued with one
    ({"text": "I'll start by exploring."}, {"first_turn": False, "tool_choice": {"type": "any"}}, "force_tool"),
    ({"text": "", "thinking": "", "stop_reason": "end_turn"}, {"tool_choice": {"type": "any"}}, "force_tool"),
    ({"text": "", "thinking": "Let me look.", "stop_reason": "end_turn"}, {"tool_choice": "auto"}, "force_tool"),
    ({"text": "", "thinking": "Let me look.", "stop_reason": "end_turn"}, {"tool_choice": {"type": "auto"}}, "force_tool"),
    # a cut stream is re-issued unchanged, so a pinned choice does not protect a broken reply
    ({"tool_use": 1, "stop_reason": "end_turn"}, {"tool_choice": {"type": "none"}}, "cut"),
    # no tools in the request, or the rescue switched off: nothing to enforce
    ({"text": "I'll start by exploring."}, {"first_turn": True, "has_tools": False}, None),
    ({"text": "I'll start by exploring."}, {"first_turn": True, "force_tool": False}, None),
])
def test_classify(summary_kwargs, classify_kwargs, expected):
    kwargs = {"has_tools": True, "first_turn": True, "force_tool": True, **classify_kwargs}
    assert guard.classify(summary(**summary_kwargs), **kwargs) == expected


def test_a_request_that_already_asked_for_any_tool_is_resent_as_it_was():
    """The forced re-issue used to replace the client's choice with a bare "any", dropping keys it carried."""
    body = {"tool_choice": {"type": "any", "disable_parallel_tool_use": True}, "temperature": 0.7}
    assert guard.apply_rescue(body, "force_tool") == body
    assert guard.apply_rescue({"tool_choice": "auto", "temperature": 0.7}, "force_tool") == {"tool_choice": {"type": "any"}, "temperature": 0.7}
    pinned = {"tool_choice": {"type": "none"}, "temperature": 0.7}
    assert guard.apply_rescue(pinned, "cut") == pinned


@pytest.mark.parametrize("text, expected", [
    ("I'll start by exploring the repository structure to understand the codebase.", True),
    ("Let me look at the failing test first.", True),
    ("Okay, I'll begin by reading the relevant files.", True),
    ("Done. Per-language field type overrides are implemented:\n\n**Implementation**\n- a", False),
    ("The fix is complete: the parser now handles the new decorator.", False),
    ("I'll explain the approach. " * 20, False),  # too long to be a bare preamble
    ("", False),
])
def test_is_preamble(text, expected):
    assert guard.is_preamble(text) is expected


def raw_sse(*events) -> bytes:
    """The wire form the proxy emits: `event: <type>` then the JSON payload."""
    return b"".join(b"event: " + e["type"].encode() + b"\ndata: " + json.dumps(e).encode() + b"\n\n" for e in events)


def cbs(index, kind, **block):
    return {"type": "content_block_start", "index": index, "content_block": {"type": kind, **block}}


def cbd(index, **delta):
    return {"type": "content_block_delta", "index": index, "delta": delta}


def cbstop(index):
    return {"type": "content_block_stop", "index": index}


THINK = cbd(0, type="thinking_delta", thinking="The test fails because ")
TEXT0 = cbd(0, type="text_delta", text="")
# What LiteLLM 1.83 sends when the upstream model reasons before it writes:
# the first block is opened as `text` whatever the first delta is.
REASONING_FIRST = [
    {"type": "message_start", "message": {"id": "msg_1", "content": []}},
    cbs(0, "text", text=""), TEXT0, THINK, cbd(0, type="thinking_delta", thinking="the index is off."),
    cbd(0, type="text_delta", text="I'll look at the test."), cbstop(0),
    cbs(1, "tool_use", id="call_1", name="Bash", input={}), cbd(1, type="input_json_delta", partial_json='{"command":'),
    cbd(1, type="input_json_delta", partial_json=' "ls"}'), cbstop(1),
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 30}},
    {"type": "message_stop"},
]


def read_like_an_agent(blob: bytes) -> list[dict]:
    """Claude Code's rule for a Messages stream: a delta must match its open block, or it throws."""
    # delta type -> (block type it belongs to, block field it extends)
    rules = {"thinking_delta": ("thinking", "thinking"), "signature_delta": ("thinking", "signature"),
             "text_delta": ("text", "text"), "input_json_delta": ("tool_use", "input")}
    blocks, open_block = [], None
    for record in blob.split(b"\n\n"):
        for line in record.split(b"\n"):
            if not line.startswith(b"data:"):
                continue
            event = json.loads(line[5:])
            kind = event["type"]
            if kind == "content_block_start":
                open_block = {**event["content_block"]}
            elif kind == "content_block_delta":
                delta = {k: v for k, v in event["delta"].items() if k != "type"}
                block_type, field = rules[event["delta"]["type"]]
                assert open_block["type"] == block_type, f"{event['delta']['type']} in a {open_block['type']} block"
                open_block[field] = (open_block.get(field) or "") + next(iter(delta.values()))
                assert event["index"] == len(blocks)
            elif kind == "content_block_stop":
                blocks.append(open_block)
    return blocks


def test_reasoning_is_moved_into_a_thinking_block():
    fixed = guard.repair_thinking_stream(raw_sse(*REASONING_FIRST))

    blocks = read_like_an_agent(fixed)
    assert [(b["type"], b.get("thinking") or b.get("text") or b.get("input")) for b in blocks] == [
        ("thinking", "The test fails because the index is off."),
        ("text", "I'll look at the test."),
        ("tool_use", '{"command": "ls"}'),
    ]
    # everything outside the content blocks is kept as sent
    assert fixed.endswith(b'"type": "message_stop"}\n\n') and b'"stop_reason": "tool_use"' in fixed
    assert guard.parse_anthropic_sse(fixed)["tool_use"] == 1


def test_reasoning_without_text_drops_the_placeholder_text_block():
    only_reasoning = [e for e in REASONING_FIRST if e is not THINK and not (e.get("delta") or {}).get("text")]
    fixed = guard.repair_thinking_stream(raw_sse(*only_reasoning))

    assert [b["type"] for b in read_like_an_agent(fixed)] == ["thinking", "tool_use"]


def is_reasoning(event) -> bool:
    return (event.get("delta") or {}).get("type") in ("thinking_delta", "signature_delta")


@pytest.mark.parametrize("events", [
    [e for e in REASONING_FIRST if not is_reasoning(e)],                              # no reasoning at all
    [cbs(0, "thinking", thinking=""), THINK, cbstop(0)] + REASONING_FIRST[6:],        # already in a thinking block
])
def test_stream_that_needs_no_repair_is_returned_untouched(events):
    blob = raw_sse(*events)

    assert guard.repair_thinking_stream(blob) is blob


def test_empty_reasoning_leaves_no_empty_thinking_block():
    empty = cbd(0, type="thinking_delta", thinking="")
    events = [REASONING_FIRST[0], REASONING_FIRST[1], TEXT0, empty, cbd(0, type="text_delta", text="I'll look at the test."), cbstop(0)] + REASONING_FIRST[7:]
    blob = raw_sse(*events)

    fixed = guard.repair_thinking_stream(blob)

    assert fixed is not blob
    assert [b["type"] for b in read_like_an_agent(fixed)] == ["text", "tool_use"]


def test_unparseable_records_survive_a_repair():
    blob = raw_sse(*REASONING_FIRST[:2]) + b"event: ping\ndata: {\"type\": \"ping\"}\n\n" + raw_sse(*REASONING_FIRST[2:])

    fixed = guard.repair_thinking_stream(blob)

    assert b"event: ping\ndata: {\"type\": \"ping\"}\n\n" in fixed and len(read_like_an_agent(fixed)) == 3


def edit_config(block: Path, **leaves) -> None:
    config = yaml.safe_load((block / "config.yaml").read_text())
    inputs = config["runtime_info"]["input"]
    inputs["harbor_job"].update(leaves.get("harbor_job", {}))
    inputs["agent"].update(leaves.get("agent", {}))
    inputs["litellm_proxy"].update(leaves.get("litellm_proxy", {}))
    (block / "config.yaml").write_text(yaml.safe_dump(config))


def generated_proxy_configs(block: Path) -> list[tuple[Path, dict]]:
    found = []
    for path in sorted((block / "artifacts" / "litellm").glob("*/*.yaml")):
        found.append((path, yaml.safe_load(path.read_text())))
    return found


def test_evaluator_launch_stretches_only_the_agent_timeout_and_caps_concurrency(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    edit_config(block, harbor_job={"agent_timeout_multiplier": 50, "max_concurrent": 1},
                agent={"env": {"CLAUDE_CODE_MAX_RETRIES": 12, "CLAUDE_CODE_EFFORT_LEVEL": "low"}})

    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    command = " ".join(state_lines(state, "uv_calls.txt"))
    assert "--agent-timeout-multiplier 50" in command
    assert " --timeout-multiplier 1 " in command          # build/verifier waits unchanged
    assert "--n-concurrent 1" in command                  # operator cap wins over n_concurrent: 2
    assert "--ae CLAUDE_CODE_MAX_RETRIES=12" in command and "--ae CLAUDE_CODE_EFFORT_LEVEL=low" in command
    [(path, proxy_config)] = generated_proxy_configs(block)
    assert proxy_config["litellm_settings"]["callbacks"] == [
        "trajectory_logger.trajectory_logger", "legoflow_proxy_guard.proxy_guard"]
    assert (path.parent / "legoflow_proxy_guard.py").read_text() == (ROOT / "scripts" / "legoflow_proxy_guard.py").read_text()


def test_evaluator_defaults_keep_the_command_unchanged_and_guard_on(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")

    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    command = " ".join(state_lines(state, "uv_calls.txt"))
    assert "--agent-timeout-multiplier" not in command and "--n-concurrent 2" in command
    [(path, proxy_config)] = generated_proxy_configs(block)
    assert proxy_config["litellm_settings"]["callbacks"][-1] == "legoflow_proxy_guard.proxy_guard"
    assert (path.parent / "legoflow_proxy_guard.py").is_file()
    # An unset switch reaches the proxy empty; the callback treats that as on.
    assert state_lines(state, "proxy_guard_env.txt") == [""]


def test_evaluator_passes_the_thinking_repair_switch_to_the_proxy(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    edit_config(block, litellm_proxy={"guard": {"repair_thinking": False}})

    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert state_lines(state, "proxy_guard_env.txt") == ["false"]


def test_upstream_silence_limit_reaches_the_generated_proxy_config(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    edit_config(block, litellm_proxy={"request_timeout": 1800})

    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    [(_, proxy_config)] = generated_proxy_configs(block)
    assert proxy_config["model_list"][0]["litellm_params"]["request_timeout"] == 1800


def test_upstream_silence_limit_is_omitted_when_unset(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")

    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    [(_, proxy_config)] = generated_proxy_configs(block)
    assert "request_timeout" not in proxy_config["model_list"][0]["litellm_params"]


@pytest.mark.parametrize("value, expected", [("", True), ("1", True), ("0", False), ("false", False)])
def test_guard_reads_the_thinking_switch_from_its_environment(monkeypatch, value, expected):
    monkeypatch.setenv("LEGOFLOW_PROXY_GUARD_THINKING", value)

    assert guard.ProxyGuard().repair_thinking is expected


def test_evaluator_guard_ablation_switch_removes_the_callback(tmp_path):
    block, state = make_stub_tree(tmp_path, repeats=1, command_override="")
    edit_config(block, litellm_proxy={"guard": {"enabled": False}})

    proc = run_start_sh(block, state)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    [(path, proxy_config)] = generated_proxy_configs(block)
    assert proxy_config["litellm_settings"]["callbacks"] == ["trajectory_logger.trajectory_logger"]
    assert not (path.parent / "legoflow_proxy_guard.py").exists()


def test_tracer_launcher_wires_the_same_knobs():
    start = (ROOT / "blocks" / "tracer" / "scripts" / "start.sh").read_text()
    # the command string spans several lines (an inline heredoc builds --mounts-json)
    assert '--timeout-multiplier $(printf \'%q\' "$TIMEOUT_MULTIPLIER")${AGENT_TIMEOUT_ARG}' in start
    assert "${EXTRA_AGENT_ENV_ARGS} --ae CUSTOM_AGENT_RUNTIME_ROOT" in start
    assert 'cp "$BLOCK_DIR/../../scripts/legoflow_proxy_guard.py" "$LITELLM_ARTIFACT_DIR/legoflow_proxy_guard.py"' in start
    assert 'LEGOFLOW_PROXY_GUARD_LOG="$3/logs/proxy_guard.jsonl"' in start
    assert 'LEGOFLOW_PROXY_GUARD_THINKING="$6" \\'
    assert '"$(cfg runtime_info.input.litellm_proxy.guard.repair_thinking)"' in start
    assert "MAX_CONCURRENT=\"$(cfg runtime_info.input.harbor_job.max_concurrent)\"" in start
    # the repair pass can run under another image platform for the tasks whose environment never came up
    assert '${repair_platform:+--platform "$repair_platform"}' in start and 'TRAJGEN_REPAIR_PLATFORM:-$(cfg runtime_info.input.harbor_job.platform)' in start
    assert '[[ -z "${TRAJGEN_REPAIR_PLATFORM:-}" ]] || RUNTIME_HOST_PATH_RAW=""' in start
    # the attribution header defeats the gateway's prompt cache; a profile that sets it itself is left alone
    assert 'EXTRA_AGENT_ENV_ARGS+=" --ae CLAUDE_CODE_ATTRIBUTION_HEADER=0"' in start
    assert '"$EXTRA_AGENT_ENV_ARGS" != *CLAUDE_CODE_ATTRIBUTION_HEADER=*' in start
    assert 'data["model_list"][0]["litellm_params"]["request_timeout"] = int(proxy["request_timeout"])' in start


@pytest.mark.parametrize("block", ["tracer", "evaluator"])
def test_both_blocks_repair_reasoning_blocks_by_default(block):
    config = yaml.safe_load((ROOT / "blocks" / block / "config.yaml").read_text())

    assert config["runtime_info"]["input"]["litellm_proxy"]["guard"]["repair_thinking"] is True
    assert config["runtime_info"]["input"]["litellm_proxy"]["request_timeout"] == 1800
    launcher = (ROOT / "blocks" / block / "scripts" / "start.sh").read_text()
    assert "cfg runtime_info.input.litellm_proxy.guard.repair_thinking" in launcher


def fake_docker(tmp_path: Path, pools="31", networks=()) -> Path:
    """A `docker` stand-in: a fixed pool count and scripted network list/inspect.

    ``networks`` is a list of (name, container_count, created) triples.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (tmp_path / "docker_state.json").write_text(json.dumps(
        {"pools": pools, "networks": [dict(name=n, containers=c, created=t) for n, c, t in networks]}))
    script = bin_dir / "docker"
    script.write_text(f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
root = Path({str(tmp_path)!r})
state = json.loads((root / "docker_state.json").read_text())
args = sys.argv[1:]
if args[:2] == ["info", "--format"]:
    print(state["pools"])
elif args[:2] == ["network", "ls"]:
    print(chr(10).join(n["name"] for n in state["networks"]))
elif args[:2] == ["network", "inspect"]:
    network = next(n for n in state["networks"] if n["name"] in args)
    print(network["containers"] if "{{{{len .Containers}}}}" in args[-1] else network["created"])
elif args[:2] == ["network", "rm"]:
    (root / "removed.log").open("a").write(args[-1] + chr(10))
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def run_capacity(bin_dir: Path | None, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
    # Only coreutils stay reachable: a real `docker` on the host must not answer.
    env["PATH"] = f"{Path(sys.executable).parent}:{bin_dir or ''}:/usr/bin:/bin"
    return subprocess.run([_BASH, str(ROOT / "scripts" / "docker_capacity.sh"), *args], env=env, text=True,
                          capture_output=True, timeout=30).stdout.strip()


def test_capacity_fails_open_without_docker(tmp_path):
    assert run_capacity(None) == ""


def test_capacity_leaves_two_pools_for_sidecars(tmp_path):
    bin_dir = fake_docker(tmp_path, pools="31", networks=[(f"n{i}", 1, "") for i in range(4)])
    assert run_capacity(bin_dir) == "25"                      # 31 pools - 4 networks - 2


def test_capacity_unknown_pool_count_prints_nothing(tmp_path):
    assert run_capacity(fake_docker(tmp_path, pools="", networks=[("n1", 1, "")])) == ""


def test_prune_drops_only_old_empty_trial_networks(tmp_path):
    old = "2026-01-01T00:00:00Z"
    bin_dir = fake_docker(tmp_path, networks=[
        ("owner__repo-12__abcde12_default", 1, old),      # still in use
        ("other__proj-3__zzzzzzz_default", 0, old),       # leaked
        ("third__app-7__q1w2e3r_default", 0, "not-a-date"),
        ("fourth__app-8__a9b8c7d_default", 0, ""),        # not a trial network? it is, but undated
        ("bridge", 0, old),                               # not a trial network
        ("sidecar_default", 0, old),
    ])
    run_capacity(bin_dir, "--prune")
    removed = (tmp_path / "removed.log").read_text().splitlines() if (tmp_path / "removed.log").exists() else []
    assert removed == ["other__proj-3__zzzzzzz_default"]


def test_prune_keeps_networks_younger_than_ten_minutes(tmp_path):
    now = subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], text=True, capture_output=True).stdout.strip()
    bin_dir = fake_docker(tmp_path, networks=[("owner__repo-12__abcde12_default", 0, now)])
    run_capacity(bin_dir, "--prune")
    assert not (tmp_path / "removed.log").exists()



def _gateway(answer: int, body: bytes):
    """A stand-in gateway on a free port that answers every request with `answer` and `body`."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(answer)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/v1"


def test_the_launch_probe_names_a_used_up_quota():
    """A gateway answers a used-up quota and a bad key with the same 403; at night the message
    "credentials are invalid" sent the operator looking in the wrong place."""
    server, base = _gateway(403, json.dumps({"error": {"message": "用户额度不足, 剩余额度: $-32.49 (request id: 1)",
                                                        "type": "new_api_error", "code": "insufficient_user_quota"}}).encode())
    try:
        proc = subprocess.run(["bash", str(ROOT / "blocks/evaluator/scripts/probe_llm_completion.sh"), base, "mock-model", "mock-key"],
                              capture_output=True, text=True, timeout=120, env={**os.environ, "PROBE_TIMEOUT": "60"})
    finally:
        server.shutdown()
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "the account's quota is used up" in proc.stdout and "insufficient_user_quota" in proc.stdout


def test_the_launch_probe_tells_a_rate_limit_from_a_used_up_quota():
    server, base = _gateway(429, json.dumps({"error": {"message": "Rate limit reached for requests", "code": "rate_limit_exceeded"}}).encode())
    try:
        proc = subprocess.run(["bash", str(ROOT / "blocks/evaluator/scripts/probe_llm_completion.sh"), base, "mock-model", "mock-key"],
                              capture_output=True, text=True, timeout=120, env={**os.environ, "PROBE_TIMEOUT": "60"})
    finally:
        server.shutdown()
    assert proc.returncode == 1 and "rate limited" in proc.stdout and "quota is used up" not in proc.stdout
    server, base = _gateway(429, json.dumps({"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}}).encode())
    try:
        proc = subprocess.run(["bash", str(ROOT / "blocks/evaluator/scripts/probe_llm_completion.sh"), base, "mock-model", "mock-key"],
                              capture_output=True, text=True, timeout=120, env={**os.environ, "PROBE_TIMEOUT": "60"})
    finally:
        server.shutdown()
    assert proc.returncode == 1 and "quota is used up" in proc.stdout


def test_the_launch_probe_still_reports_a_rejected_key_as_one():
    server, base = _gateway(403, b"<html>Forbidden</html>")
    try:
        proc = subprocess.run(["bash", str(ROOT / "blocks/evaluator/scripts/probe_llm_completion.sh"), base, "mock-model", "mock-key"],
                              capture_output=True, text=True, timeout=120, env={**os.environ, "PROBE_TIMEOUT": "60"})
    finally:
        server.shutdown()
    assert proc.returncode == 1 and "credentials/API key are invalid" in proc.stdout
