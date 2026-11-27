"""scripts/action_transfer_proxy.py: the laptop stand-in for the training signal.

Nothing can be trained here, so the question "does this data mix teach better?" gets a stand-in
that needs no training: which mix makes the order of a held-out trajectory's actions more predictable.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("action_transfer_proxy", ROOT / "scripts" / "action_transfer_proxy.py")
proxy = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, proxy)
spec.loader.exec_module(proxy)


def turn(name: str, command: str = "") -> dict:
    parameter = f"\n<parameter=command>\n{command}\n</parameter>" if command else ""
    return {"role": "assistant", "content": "<think>t</think><tool_call>\n<function=" + name + ">" + parameter + "\n</function>\n</tool_call>"}


def user() -> dict:
    return {"role": "user", "content": "<tool_response>\nok\n</tool_response>"}


def test_each_action_is_put_in_a_family_by_what_it_does():
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "TASK"},
                turn("Read"), user(), turn("Bash", "grep -rn foo src | head"), user(), turn("Grep"), user(),
                turn("Edit"), user(), turn("Bash", "cat > f.c <<'EOF'\nint b;\nEOF"), user(),
                turn("Bash", "pytest -q tests"), user(), turn("Bash", "go test ./..."), user(),
                turn("Bash", "sed -i s/a/b/ f.c"), user(), turn("Bash", "git status"), user(),
                {"role": "assistant", "content": "<think>t</think>Done."}]
    assert proxy.action_sequence(messages) == ["start", "inspect", "search", "search", "edit", "edit", "test", "test", "edit", "inspect", "finish"]
    # an answer that only announces the next step is not the end: no finish after the last call
    assert proxy.action_sequence(messages[:-2] + [{"role": "assistant", "content": "<think>t</think>I'll now run the tests."}])[-1] == "inspect"


def test_the_model_counts_transitions_and_never_calls_anything_impossible():
    model = proxy.fit([["start", "inspect", "edit", "test", "finish"]])
    assert model["counts"][("inspect", "edit")] == 1 and model["out_of"]["inspect"] == 1
    seen, unseen = ("inspect", "edit"), ("edit", "search")
    assert proxy.probability(model, *seen) == pytest.approx((1 + 1) / (1 + len(model["families"])))    # one seen, one added, out of one plus every family
    assert 0 < proxy.probability(model, *unseen) < proxy.probability(model, *seen)


def test_a_mix_that_shows_the_repair_predicts_a_held_out_repair_better_than_a_mix_of_searching_only():
    searching = [["start"] + ["inspect"] * 9 for _ in range(3)]
    repairing = [["start", "inspect", "edit", "test", "finish"] for _ in range(3)]
    held_out = [["start", "inspect", "inspect", "edit", "test", "finish"]]
    assert proxy.log_loss(proxy.fit(searching), held_out[0]) > proxy.log_loss(proxy.fit(repairing), held_out[0])
    contrast = proxy.contrast(repairing, searching, held_out)
    assert contrast["candidate"] < contrast["control"] and contrast["difference"] > 0 and contrast["sequences"] == 1


def test_scores_are_averaged_per_repository_not_per_sequence():
    held = [{"repo": "a", "sequence": ["start", "inspect", "finish"]}, {"repo": "a", "sequence": ["start", "inspect", "finish"]},
            {"repo": "b", "sequence": ["start", "edit", "finish"]}]
    model = proxy.fit([["start", "inspect", "finish"]])
    a, b = proxy.log_loss(model, held[0]["sequence"]), proxy.log_loss(model, held[2]["sequence"])
    assert proxy.mean_log_loss(model, held) == pytest.approx((a + b) / 2)     # two of a, one of b: still half each
    assert proxy.mean_log_loss(model, []) is None
