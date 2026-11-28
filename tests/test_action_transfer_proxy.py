"""scripts/action_transfer_proxy.py: the laptop stand-in for the training signal.

Nothing can be trained here, so the question "does this data mix teach better?" gets a stand-in
that needs no training: which mix makes the order of a held-out trajectory's actions more predictable.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_lf_supervised_view import CharTokenizer, a_record  # noqa: E402,F401  (the Trainer's view on a tokenizer of one token per character)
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


def test_the_proxy_reaches_both_the_trainer_s_view_and_the_provenance_checks():
    """It scores the Trainer's view of each record (the tail window) and reads the record's calls with the
    provenance module's parser; the two live in different files since the checks moved beside the view."""
    assert Path(proxy.VIEW.__file__).name == "lf_supervised_view.py"
    assert all(callable(getattr(proxy.VIEW, name)) for name in ("admission_table", "kept_messages", "tail_window", "split_sharegpt", "load_tokenizer"))
    assert Path(proxy.PROVENANCE.__file__).name == "sft_record_provenance.py"
    assert proxy.action_sequence.__globals__["PROVENANCE"].parse_tool_calls is proxy.PROVENANCE.parse_tool_calls


def sequence(*families: str) -> list[str]:
    return ["start", *families]


def test_each_repository_is_held_out_once_and_scored_with_and_without_the_order_of_actions():
    rows = [{"repo": "a", "full": sequence("inspect", "edit", "finish"), "head": sequence("inspect", "finish"), "tail": sequence("edit", "finish")},
            {"repo": "a", "full": sequence("inspect", "inspect", "edit"), "head": sequence("inspect", "inspect"), "tail": sequence("edit")},
            {"repo": "b", "full": sequence("inspect", "edit", "test", "finish"), "head": sequence("inspect", "inspect", "finish"), "tail": sequence("edit", "test", "finish")},
            {"repo": "c", "full": sequence("search", "edit", "test", "finish"), "head": sequence("search", "search", "finish"), "tail": sequence("edit", "finish")}]
    out = proxy.leave_one_repository_out(rows)
    assert sorted(out["per_repository"]) == ["a", "b", "c"]                 # two records of one repository: one held-out score
    model = proxy.fit([rows[2]["tail"], rows[3]["tail"]])                     # fitted to the other repositories' records only
    # every mix is judged on the same thing: the whole trajectory of the held-out repository
    assert out["per_repository"]["a"]["tail"]["bigram"] == pytest.approx(
        (proxy.log_loss(model, rows[0]["full"]) + proxy.log_loss(model, rows[1]["full"])) / 2)
    head_model = proxy.fit([rows[2]["head"], rows[3]["head"]])
    assert out["per_repository"]["a"]["head"]["bigram"] == pytest.approx(
        (proxy.log_loss(head_model, rows[0]["full"]) + proxy.log_loss(head_model, rows[1]["full"])) / 2)
    for mix in ("full", "head", "tail"):
        assert out["mean"][mix]["bigram"] == pytest.approx(sum(out["per_repository"][repo][mix]["bigram"] for repo in "abc") / 3)
    assert out["tail_mix_better_repositories"] == {
        "bigram": sum(out["per_repository"][repo]["tail"]["bigram"] < out["per_repository"][repo]["head"]["bigram"] for repo in "abc"),
        "unigram": sum(out["per_repository"][repo]["tail"]["unigram"] < out["per_repository"][repo]["head"]["unigram"] for repo in "abc")}


def test_a_control_that_ignores_order_scores_the_same_actions_the_same_whatever_their_order():
    fitted = proxy.fit_unigram([sequence("inspect", "inspect", "finish"), sequence("edit", "test", "finish")])
    one_order, other_order = sequence("inspect", "inspect", "finish"), sequence("finish", "inspect", "inspect")
    assert proxy.unigram_log_loss(fitted, one_order) == pytest.approx(proxy.unigram_log_loss(fitted, other_order))
    assert proxy.unigram_log_loss(fitted, sequence("edit", "test", "finish")) < proxy.unigram_log_loss(fitted, sequence("other", "other", "other"))


def test_the_tail_of_a_record_is_what_the_admission_let_through(tmp_path):
    """The admitted file holds the record as the merge would take it: after the tail window and after a
    re-conversion. Scoring a window built here instead would be scoring a different record."""
    record = {"_instance_id": "owner__repo-1", "_agent_type": "claudecode", "messages": a_record(units=6, answer="EDIT", size=200)}
    messages = record["messages"]
    tokenizer = CharTokenizer()
    admitted = {"_instance_id": "owner__repo-1", "_agent_type": "claudecode", "messages": messages[:6] + [{"role": "assistant", "content": "kept"}],
                "_admission": {"repair": "tail_window", "parent_sha256": proxy.digest(json.dumps(messages, sort_keys=True))}}
    (tmp_path / "lf.json").write_text(json.dumps([record]))
    (tmp_path / "lf.admitted.json").write_text(json.dumps([admitted]))
    assert proxy.admitted_records(tmp_path / "lf.json") == {("owner__repo-1", "claudecode"): admitted}
    got = proxy.representations(record, admitted, tokenizer, cutoff_len=900)
    assert got["tail"] == proxy.action_sequence(admitted["messages"]) and got["head"] == proxy.action_sequence(VIEW.kept_messages(tokenizer, messages, 900))
    assert got["full"] == proxy.action_sequence(messages)
    # a sidecar is used only when it derives from the record beside it: a repaired one carries its parent's hash
    other = {**record, "messages": [dict(message) for message in messages]}
    other["messages"][2]["content"] += " but another record was converted"
    (tmp_path / "lf.json").write_text(json.dumps([other]))
    assert proxy.admitted_records(tmp_path / "lf.json") == {}
    (tmp_path / "lf.json").write_text(json.dumps([record]))
    (tmp_path / "lf.admitted.json").write_text(json.dumps([{**admitted, "_admission": {}, "messages": messages[:6] + [{"role": "assistant", "content": "another record"}]}]))
    assert proxy.admitted_records(tmp_path / "lf.json") == {}                              # said to be used as it is, and is not the same record
    (tmp_path / "lf.admitted.json").write_text(json.dumps([{**record, "_instance_id": "owner__repo-1"}]))
    assert list(proxy.admitted_records(tmp_path / "lf.json")) == [("owner__repo-1", "claudecode")]    # used as it is: the same messages
    again = {**admitted, "_admission": {"repair": "tail_window", "reconverted": True, "parent_sha256": "0" * 12,
                                        "original_sha256": proxy.digest(json.dumps(messages, sort_keys=True))}}
    (tmp_path / "lf.admitted.json").write_text(json.dumps([again]))
    assert list(proxy.admitted_records(tmp_path / "lf.json")) == [("owner__repo-1", "claudecode")]    # converted again from this record, then repaired
    assert proxy.admitted_records(tmp_path / "elsewhere" / "lf.json") == {}                  # no admission ran for that file


VIEW = proxy.VIEW


def test_the_verdicts_are_the_admission_s_own_where_it_has_run(tmp_path):
    """A record converted again is rejected by a table built here, which cannot see the re-conversion, and
    admitted by the real admission. Where that has written its table the proxy follows it."""
    row = {"instance": "owner__repo-1", "agent_type": "claudecode", "action": "repair"}
    (tmp_path / "admission.json").write_text(json.dumps({"records": [row]}))
    assert proxy.admission_rows(tmp_path / "lf.json") == {("owner__repo-1", "claudecode"): row}
    assert proxy.admission_rows(tmp_path / "elsewhere" / "lf.json") == {}
