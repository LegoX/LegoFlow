"""blocks/evaluator/scripts/verify_local_model.py: checking a served model before an evaluation trusts it.

An evaluation is only a measurement of the weights it meant to measure. Before a job starts, the verifier asks the
served endpoint four things and writes the answers down: that it serves the names the profile names; that a reply
comes without reasoning and with its token usage; that a tool call is parsed and, when executed, writes what it
said; and that the adapter's answer to a fixed prompt differs from its base's. These tests run it against a
stand-in for the endpoint.
"""

from __future__ import annotations

import importlib.util
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "blocks" / "evaluator" / "scripts" / "verify_local_model.py"
spec = importlib.util.spec_from_file_location("verify_local_model", SCRIPT)
assert spec is not None and spec.loader is not None
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)

STATE: dict = {}
HISTORY: list[dict] = []


class StandIn(BaseHTTPRequestHandler):
    """Answers like vLLM's OpenAI endpoint, as `STATE` tells it to."""

    def log_message(self, format: str, *args: object) -> None:
        return None

    def _send(self, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if "models" in STATE:
            self._send({"data": STATE["models"]})                       # a reply of the wrong shape
            return
        served = ["qwen35-4b"] if STATE.get("adapter_listed") is False else ["qwen35-4b", "student"]
        self._send({"object": "list", "data": [{"id": name, "object": "model"} for name in served]})

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        HISTORY.append(request)
        message: dict = {"role": "assistant", "content": "Done."}
        if "message" in STATE:
            message = STATE["message"]                                        # a reply of the wrong shape
        logprobs = None
        if request.get("tools"):
            if "tool_calls" in STATE:
                message = {"role": "assistant", "content": "x", "tool_calls": STATE["tool_calls"]}   # a call of the wrong shape
            elif STATE.get("tool_call", True):
                last = request["messages"][-1]["content"]
                found = re.search(r"file (\S+): (.*)$", last, re.DOTALL)
                assert found is not None
                path, text = found.groups()
                message = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {
                    "name": "write_file", "arguments": json.dumps({"path": path, "content": text})}}]}
            else:
                message = {"role": "assistant", "content": "I would edit the file."}
        elif request.get("logprobs") and STATE.get("logprobs") == "none":
            message = {"role": "assistant", "content": " a"}
            logprobs = {"content": []}                                          # asked for, and not there
        elif request.get("logprobs"):
            shift = 0.5 if STATE.get("adapter_differs", True) and request["model"] == "student" else 0.0
            top = [{"token": token, "logprob": logprob - shift} for token, logprob in ((" a", -0.7), (" the", -1.4))]
            message = {"role": "assistant", "content": " a"}
            logprobs = {"content": [{"token": " a", "logprob": -0.7 - shift, "top_logprobs": top}]}
        elif STATE.get("thinks"):
            message = {"role": "assistant", "content": "<think>which token?</think>Done."}
        usage = {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15} if STATE.get("usage", True) else None
        if isinstance(STATE.get("usage"), str):
            usage = STATE["usage"]
        self._send({"id": "chatcmpl-1", "object": "chat.completion", "model": request["model"], "created": 0,
                    "choices": [{"index": 0, "message": message,
                                 "finish_reason": "tool_calls" if isinstance(message, dict) and message.get("tool_calls") else "stop",
                                 **({"logprobs": logprobs} if logprobs else {})}],
                    **({"usage": usage} if usage else {})})


def profile(adapter: bool = True) -> dict:
    return {"schema": "legoflow.serving_profile.v1", "profile_sha256": "f" * 64,
            "served_names": {"base": "qwen35-4b", "student": "student"} if adapter else {"base": "qwen35-4b"},
            "adapter": {"name": "student"} if adapter else None, "thinking": False}


def serve() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/v1"


def test_a_served_student_passes_all_four_checks_and_the_edit_is_executed(tmp_path: Path) -> None:
    STATE.clear()
    STATE["adapter_differs"] = True
    server, url = serve()
    try:
        report = verify.check(url, profile(), key="not-a-key", workdir=tmp_path)
    finally:
        server.shutdown()
    assert report["ok"] and set(report["checks"]) == {"identity", "non_thinking", "edit", "adapter"}
    assert all(check["ok"] for check in report["checks"].values())
    written = [path for path in tmp_path.iterdir() if path.is_file()]
    assert len(written) == 1 and written[0].read_text() == "x = 3\n"          # the tool call was carried out
    assert " probabilities differ from " in report["checks"]["adapter"]["detail"]
    asked = [request for request in HISTORY if request.get("logprobs")]
    assert {request["model"] for request in asked} == {"student", "qwen35-4b"}
    assert all(request["messages"] == asked[0]["messages"] and request["max_tokens"] == 1 for request in asked)


def test_each_fault_fails_its_check_and_the_run(tmp_path: Path) -> None:
    server, url = serve()
    try:
        for fault, check in (("adapter_differs", "adapter"), ("thinks", "non_thinking"), ("usage", "non_thinking"),
                             ("tool_call", "edit")):
            STATE.clear()
            STATE[fault] = fault == "thinks"                 # thinking must leak; the others must go missing
            report = verify.check(url, profile(), key="not-a-key", workdir=tmp_path)
            assert not report["ok"] and not report["checks"][check]["ok"], fault
            assert sum(not passed["ok"] for passed in report["checks"].values()) == 1, fault
        STATE.clear()
        STATE["adapter_listed"] = False
        report = verify.check(url, profile(), key="not-a-key", workdir=tmp_path)
        assert not report["checks"]["identity"]["ok"]
        STATE.clear()
        plain = verify.check(url, profile(adapter=False), key="not-a-key", workdir=tmp_path)
        assert plain["ok"] and plain["checks"]["adapter"] is None                  # no adapter: nothing to compare
    finally:
        server.shutdown()


def test_a_base_without_an_adapter_passes_main_and_malformed_replies_are_reported_not_raised(tmp_path: Path, monkeypatch,
                                                                                            capsys) -> None:
    STATE.clear()
    monkeypatch.setenv("LF_LLM_API_KEY", "not-a-key")
    server, url = serve()
    path, out = tmp_path / "base.json", tmp_path / "check.json"
    path.write_text(json.dumps(profile(adapter=False)))
    try:
        assert verify.main(["--base-url", url, "--profile", str(path), "--out", str(out), "--workdir", str(tmp_path / "w")]) == 0
        assert json.loads(out.read_text())["ok"] and "[PASS] adapter: no adapter to compare" in capsys.readouterr().out
        for shape in ({"models": []}, {"models": "ok"}, {"tool_calls": [None]}, {"tool_calls": ["x"]},     # a reply of the wrong shape
                      {"message": "Done."}, {"message": None}, {"usage": "none"}):
            STATE.clear()
            STATE.update(shape)
            assert verify.main(["--base-url", url, "--profile", str(path), "--out", str(out), "--workdir", str(tmp_path / "w")]) == 1, shape
            assert "Traceback" not in capsys.readouterr().err and "not-a-key" not in out.read_text()
            assert json.loads(out.read_text())["ok"] is False                   # the report is written whatever was answered
        # Only the check that was answered wrongly fails: nothing is lost to the others.
        for shape, failing in (({"message": "Done."}, ("non_thinking",)), ({"message": None}, ("non_thinking",)),
                               ({"logprobs": "none"}, ("adapter",)), ({"usage": "none"}, ("non_thinking",))):
            STATE.clear()
            STATE.update(shape)
            report = verify.check(url, profile(), key="not-a-key", workdir=tmp_path / "w")
            assert set(report["checks"]) == {"identity", "non_thinking", "edit", "adapter"}
            assert [name for name, passed in report["checks"].items() if not passed["ok"]] == list(failing), shape
            assert all("could not be read" in report["checks"][name]["detail"] for name in failing)
        dead = verify.main(["--base-url", "http://127.0.0.1:9/v1", "--profile", str(path), "--out", str(tmp_path / "dead.json")])
        assert dead == 2 and not (tmp_path / "dead.json").exists()             # an endpoint that cannot be reached is an error
    finally:
        server.shutdown()


def test_main_writes_the_report_and_fails_when_a_check_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    STATE.clear()
    STATE["adapter_differs"] = False
    server, url = serve()
    monkeypatch.setenv("LF_LLM_API_KEY", "not-a-key")
    try:
        out = tmp_path / "check.json"
        path = tmp_path / "profile.json"
        path.write_text(json.dumps(profile()))
        assert verify.main(["--base-url", url, "--profile", str(path), "--out", str(out), "--workdir", str(tmp_path / "w")]) == 1
        saved = json.loads(out.read_text())
        assert not saved["ok"] and saved["schema"] == verify.SCHEMA and "not-a-key" not in out.read_text()
        assert "adapter" in capsys.readouterr().out
        STATE["adapter_differs"] = True
        assert verify.main(["--base-url", url, "--profile", str(path), "--out", str(out), "--workdir", str(tmp_path / "w")]) == 0
    finally:
        server.shutdown()
    assert verify.main(["--base-url", url, "--profile", str(tmp_path / "absent.json")]) == 2


def test_edit_check_allocates_enough_tokens_for_deep_paths(tmp_path: Path) -> None:
    STATE.clear()
    STATE["adapter_differs"] = True
    HISTORY.clear()
    deep_dir = tmp_path / ("very_long_segment_" * 4)
    deep_dir.mkdir(parents=True)
    server, url = serve()
    try:
        report = verify.check(url, profile(), key="not-a-key", workdir=deep_dir)
    finally:
        server.shutdown()
    assert report["checks"]["edit"]["ok"]
    tool_requests = [request for request in HISTORY if request.get("tools")]
    logprob_requests = [request for request in HISTORY if request.get("logprobs")]
    assert len(tool_requests) == 1 and tool_requests[0]["max_tokens"] >= 256
    assert logprob_requests and all(request["max_tokens"] == 1 for request in logprob_requests)


def test_edit_check_accepts_xml_stripped_trailing_newline_and_rejects_empty(tmp_path: Path) -> None:
    server, url = serve()
    try:
        target = (tmp_path / "edit_target.py").resolve()
        STATE.clear()
        STATE["adapter_differs"] = True
        STATE["tool_calls"] = [{"id": "call_1", "type": "function", "function": {
            "name": "write_file", "arguments": json.dumps({"path": str(target), "content": "x = 3"})}}]
        stripped = verify.check(url, profile(), key="not-a-key", workdir=tmp_path)
        assert stripped["checks"]["edit"]["ok"]
        STATE["tool_calls"] = [{"id": "call_2", "type": "function", "function": {
            "name": "write_file", "arguments": json.dumps({"path": str(target), "content": ""})}}]
        empty = verify.check(url, profile(), key="not-a-key", workdir=tmp_path)
        assert not empty["checks"]["edit"]["ok"]
    finally:
        server.shutdown()
