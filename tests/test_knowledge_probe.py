"""scripts/knowledge_probe.py: general knowledge asked of a served model, every answer written down.

A model trained on coding lessons can lose other knowledge. The probe asks a served model the same fixed
multiple-choice items it asks the model it came from, one letter each, and writes one number an item for the
paired comparison. These tests run it against a stand-in for the endpoint.
"""

from __future__ import annotations

import importlib.util
import json
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("knowledge_probe", ROOT / "scripts" / "knowledge_probe.py")
assert spec is not None and spec.loader is not None
knowledge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(knowledge)

ITEMS = [{"id": "mmlu/a/1", "subject": "a", "question": "What is 2 + 2?", "choices": ["3", "4", "5", "6"], "answer": "B"},
         {"id": "mmlu/b/2", "subject": "b", "question": "Which planet is nearest the Sun?", "choices": ["Venus", "Mars", "Mercury", "Earth"],
          "answer": "C"},
         {"id": "mmlu/c/3", "subject": "c", "question": "Pick one.", "choices": ["a", "b", "c", "d"], "answer": "A"}]


class Reply:
    def __init__(self, content: str) -> None:
        self.body = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]}).encode()

    def read(self) -> bytes:
        return self.body

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *exc) -> None:
        return None


def test_the_letter_is_read_after_the_reasoning_and_no_letter_is_wrong() -> None:
    assert knowledge.letter_of("B") == "B" and knowledge.letter_of(" The answer is c.") == "C"
    assert knowledge.letter_of("<think>a or b?</think>D") == "D" and knowledge.letter_of("<think>maybe A") is None
    assert knowledge.letter_of("I cannot answer.") is None and knowledge.letter_of("") is None
    assert knowledge.question_of(ITEMS[0]) == "What is 2 + 2?\n\nA. 3\nB. 4\nC. 5\nD. 6\n\nAnswer:"
    asked: list[str] = []

    def asker(item: dict) -> str:
        asked.append(item["id"])
        return {"mmlu/a/1": "B", "mmlu/b/2": "<think>hot</think>The answer is (A)", "mmlu/c/3": "no idea"}[item["id"]]

    report = knowledge.probe(ITEMS, asker)
    assert asked == [item["id"] for item in ITEMS] and (report["items"], report["correct"]) == (3, 1)
    assert [row["correct"] for row in report["answers"]] == [True, False, False] and report["answers"][1]["said"] == "A"


def test_a_request_that_fails_is_retried_and_then_counts_as_wrong(tmp_path: Path, monkeypatch, capsys) -> None:
    items = tmp_path / "items.jsonl"
    items.write_text("".join(json.dumps(item) + "\n" for item in ITEMS))
    answers = iter([urllib.error.URLError("the server is starting"), Reply("B"), Reply("C"), Reply("Z")])
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: next(answers))
    monkeypatch.setattr(knowledge.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("SERVING_API_KEY", "a-key-of-the-server")
    out = tmp_path / "student.json"
    assert knowledge.main(["--items", str(items), "--base-url", "http://127.0.0.1:8100/v1/", "--model", "student", "--out", str(out)]) == 0
    assert json.loads(out.read_text()) == [1, 1, 0]                                     # the first was asked again and answered
    written = json.loads((tmp_path / "student.answers.json").read_text())
    assert written["answers"][0] == {"id": "mmlu/a/1", "subject": "a", "answer": "B", "said": "B", "correct": True,
                                     "unavailable": False}
    assert (written["items"], written["asked"], written["correct"], written["unanswered"]) == (3, 3, 2, 0)
    assert "a-key-of-the-server" not in out.read_text() and "RETRIES" not in capsys.readouterr().out
    gone = iter([urllib.error.URLError("down")] * knowledge.RETRIES)
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: next(gone))
    report = knowledge.probe(ITEMS[:1], lambda item: knowledge.ask("http://127.0.0.1:8100/v1", "student", item, None, False))
    assert report["answers"][0]["unavailable"] is True and report["answers"][0]["correct"] is False
    assert (report["asked"], report["unanswered"], report["accuracy"]) == (0, 1, None)        # not a wrong answer: no reading
    assert "could not be asked after" in capsys.readouterr().err


def test_items_that_are_not_items_are_refused_and_the_body_asks_for_no_reasoning(tmp_path: Path, monkeypatch) -> None:
    items = tmp_path / "items.jsonl"
    items.write_text(json.dumps(ITEMS[0]) + "\n" + json.dumps({**ITEMS[1], "answer": "E"}) + "\n")
    with pytest.raises(ValueError, match="line 2"):
        knowledge.load(items)
    items.write_text(json.dumps(ITEMS[0]) + "\n" + json.dumps(ITEMS[0]) + "\n")
    with pytest.raises(ValueError, match="twice"):
        knowledge.load(items)
    items.write_text("\n")
    with pytest.raises(ValueError, match="no item"):
        knowledge.load(items)
    seen: list[dict] = []

    def urlopen(request, timeout):
        seen.append(json.loads(request.data))
        return Reply("B")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    items.write_text(json.dumps(ITEMS[0]) + "\n")
    assert knowledge.main(["--items", str(items), "--base-url", "http://127.0.0.1:8100/v1", "--model", "student"]) == 0
    assert (seen[0]["temperature"], seen[0]["max_tokens"]) == (0.0, 8) and seen[0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert seen[0]["messages"][0]["content"] == knowledge.SYSTEM and "Answer:" in seen[0]["messages"][1]["content"]
    assert knowledge.main(["--items", str(tmp_path / "absent.jsonl"), "--base-url", "http://127.0.0.1:8100/v1", "--model", "s"]) == 2


def test_all_unanswered_items_mark_unavailable_and_exit_three_without_type_error(tmp_path: Path, monkeypatch, capsys) -> None:
    items = tmp_path / "items.jsonl"
    items.write_text("".join(json.dumps(item) + "\n" for item in ITEMS[:2]))
    monkeypatch.setattr(knowledge.time, "sleep", lambda seconds: None)

    def down(request, timeout):
        raise urllib.error.URLError("endpoint down")

    monkeypatch.setattr(urllib.request, "urlopen", down)
    out = tmp_path / "down.json"
    rc = knowledge.main(["--items", str(items), "--base-url", "http://127.0.0.1:8100/v1", "--model", "s", "--out", str(out)])
    assert rc == 3
    captured = capsys.readouterr()
    assert "n/a" in captured.out
    assert "marked unavailable" in captured.err
    assert "counts as wrong" not in captured.err
