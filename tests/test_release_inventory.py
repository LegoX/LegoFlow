"""scripts/release_inventory.py: what the released LegoFlow-SWE trajectories hold, and how they join local tasks.

The public release holds two large JSONL files of teacher trajectories, one for each scaffold. Before any of it is
used as training data, the loop has to know how many rows parse, how many are rewarded, how many distinct issues
those cover, where the two scaffolds cover the same issue, which issues exist locally as tasks (and which of those
had their image changed locally), and which must stay out because an evaluation uses them. These tests feed the
inventory small files in the release's schema.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release_inventory.py"
spec = importlib.util.spec_from_file_location("release_inventory", SCRIPT)
assert spec is not None and spec.loader is not None
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def row(issue: str, reward: int = 1, scaffold: str = "openhands_sdk", turns: int = 5, calls: int = 6,
        tags: list[str] | None = None, prompt: int = 1000, completion: int = 100) -> str:
    """One row in the release's schema: messages, the tool schemas, the reward and the metadata."""
    return json.dumps({
        "version": "2.0.0", "reward": reward, "tools": [{"type": "function", "function": {"name": "terminal"}}],
        "messages": [{"role": "system", "content": "You are an agent."}, {"role": "user", "content": "Fix the bug."},
                     {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
                         "name": "terminal", "arguments": "{\"command\": \"ls\"}"}}]},
                     {"role": "tool", "content": "a.py\n", "tool_call_id": "c1"}],
        "meta_info": {"teacher": "glm-5.2-thinking", "rounds": turns, "unique_info": {
            "_instance_id": issue, "_score": {"scaffold": scaffold, "assistant_turns": turns, "total_tool_calls": calls},
            "_usage": {"prompt_tokens": prompt, "completion_tokens": completion},
            "_instance_metadata": {"difficulty": "hard", "category": "bugfix", "tags": tags or ["python", "backend"]}}}}) + "\n"


def write(path: Path, lines: list) -> Path:
    """A release file from JSON lines (strings, or bytes that are not UTF-8)."""
    path.write_bytes(b"".join(line if isinstance(line, bytes) else line.encode() for line in lines))
    return path


def test_the_inventory_counts_rows_rewards_issues_and_the_join(tmp_path: Path) -> None:
    sdk = write(tmp_path / "sdk.jsonl", [row("owner__repo-1"), row("owner__repo-2"), row("owner__repo-9", reward=0)])
    code = write(tmp_path / "opencode.jsonl", [row("owner__repo-1", scaffold="opencode"), "{not json\n"])
    found = release.inventory([sdk, code], local={"owner__repo-1", "owner__repo-2", "owner__repo-3"},
                              altered={"owner__repo-2"}, protected={"owner__repo-2"})
    assert [f["lines"] for f in found["files"]] == [3, 2]
    assert [f["parse_failures"] for f in found["files"]] == [0, 1]
    assert (found["rows"], found["parse_failures"], found["rewarded_rows"]) == (4, 1, 3)
    assert (found["unique_rewarded_issues"], found["duplicate_rewarded_rows"]) == (2, 1)     # repo-1 in both scaffolds
    assert found["by_scaffold"] == {"openhands_sdk": {"rows": 3, "rewarded": 2}, "opencode": {"rows": 1, "rewarded": 1}}
    assert found["cross_scaffold_rewarded_issues"] == ["owner__repo-1"]
    assert found["join"] == {"local_tasks": 3, "exact": 1, "altered_locally": 1, "missing": 0}   # repo-1 exact, repo-2 altered
    assert found["protected_rewarded_issues"] == ["owner__repo-2"]
    assert found["usage"] == {"rows_with_usage": 4, "prompt_tokens": 4000, "completion_tokens": 400}
    assert found["languages"] == {"python": 3}
    assert found["eligible_issues"] == ["owner__repo-1"]        # rewarded, local, unaltered and not protected


def test_bad_rows_are_counted_in_the_open_and_the_sample_does_not_depend_on_file_order(tmp_path: Path, capsys) -> None:
    """The inventory exists to find bad rows, so none may quietly enlarge a count: a line that is not an object is
    a parse failure, a rewarded row without an issue is counted as such, an issue repeated inside one scaffold is
    no overlap, and a protected issue that is local and unaltered is still never eligible."""
    lines = [row("o__r-1"), row("o__r-1"), row("o__r-2", scaffold="opencode"), row("o__r-3"),
             json.dumps(["not", "an", "object"]) + "\n", json.dumps({"reward": 1, "meta_info": {}}) + "\n"]
    one, two = write(tmp_path / "one.jsonl", lines), write(tmp_path / "two.jsonl", lines[::-1])
    found = release.inventory([one], local={"o__r-1", "o__r-2", "o__r-3"}, protected={"o__r-3"})
    assert (found["rows"], found["parse_failures"], found["rewarded_rows"], found["rewarded_without_issue"]) == (5, 1, 5, 1)
    assert (found["files"][0]["rewarded"], found["files"][0]["unrewarded"]) == (5, 0)
    assert (found["unique_rewarded_issues"], found["cross_scaffold_rewarded_issues"]) == (3, [])
    assert found["join"] == {"local_tasks": 3, "exact": 3, "altered_locally": 0, "missing": 0}
    assert found["protected_rewarded_issues"] == ["o__r-3"] and found["eligible_issues"] == ["o__r-1", "o__r-2"]
    assert release.inventory([one, two], sample=2, seed=3)["sample"] == release.inventory([two, one], sample=2, seed=3)["sample"]
    bad = write(tmp_path / "bad.jsonl", [b'{"reward": 1, "messages": [{"content": "\xff\xfe"}]}\n'])
    assert release.inventory([bad])["parse_failures"] == 1                  # a byte that is not UTF-8
    assert release.main(["--release", str(one), "--local-names", str(tmp_path / "absent.txt")]) == 2
    assert release.main(["--release", str(one), "--out", str(tmp_path / "no-dir" / "x.json")]) == 2
    assert capsys.readouterr().err.count("ERROR") == 2


def test_an_issue_missing_locally_and_a_reward_that_is_not_zero_or_one_are_counted(tmp_path: Path) -> None:
    path = write(tmp_path / "a.jsonl", [row("x__y-1"), row("x__y-2", reward=0), json.dumps({"reward": None, "meta_info": {}}) + "\n"])
    found = release.inventory([path], local=set())
    assert found["files"][0]["other_rewards"] == 1
    assert found["join"]["missing"] == 1 and found["eligible_issues"] == []


def test_the_sample_is_seeded_and_drawn_from_rewarded_issues_per_scaffold(tmp_path: Path) -> None:
    lines = [row(f"o__r-{n}", scaffold=s) for s in ("openhands_sdk", "opencode") for n in range(6)]
    path = write(tmp_path / "a.jsonl", lines)
    first = release.inventory([path], sample=4, seed=7)["sample"]
    again = release.inventory([path], sample=4, seed=7)["sample"]
    other = release.inventory([path], sample=4, seed=8)["sample"]
    assert first == again and first != other
    assert all(len(v) == 4 and set(v) <= {f"o__r-{n}" for n in range(6)} for v in first.values())


def test_main_writes_the_inventory_and_prints_its_headline(tmp_path: Path, capsys) -> None:
    path = write(tmp_path / "a.jsonl", [row("x__y-1")])
    names = tmp_path / "names.txt"
    names.write_text("x__y-1\nx__y-2\n")
    out = tmp_path / "inventory.json"
    assert release.main(["--release", str(path), "--local-names", str(names), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["schema"] == release.SCHEMA
    assert "1 rewarded" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        release.main(["--release"])
