"""blocks/evaluator/scripts/seal_subsets.py: sealing the audit's tasks before anything is trained.

The loop scores a fine-tuned model on tasks it must never train on, and the list of those tasks has to be fixed
before anyone has seen a result. The tool draws nested audit sets from the tasks a qualification found sound on the
evaluating host, stratified by repository, keeps an ordered reserve for each repository, and records what it drew
with the hashes of everything it read. A training task that is one of those tasks under another name, or comes from
a repository that has one, is refused.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "blocks" / "evaluator" / "scripts" / "seal_subsets.py"
spec = importlib.util.spec_from_file_location("seal_subsets", SCRIPT)
assert spec is not None and spec.loader is not None
seal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seal)


def source(tmp_path: Path, name: str, dataset: str, counts: dict[str, int],
           states: dict[str, str] | None = None) -> tuple[Path, Path]:
    """A registry with one dataset over task directories, each with build inputs of its own, and the qualification
    manifest of that dataset: every task is sound unless `states` says otherwise."""
    tasks, verdicts = tmp_path / name / "tasks", {}
    for repo, count in counts.items():
        for n in range(1, count + 1):
            task = f"o__{repo}-{n}"
            folder = tasks / task
            (folder / "environment").mkdir(parents=True)
            (folder / "environment" / "Dockerfile").write_text(f"FROM python:3.12\nRUN echo {task}\n")
            (folder / "tests").mkdir()
            (folder / "tests" / "test.sh").write_text("#!/bin/bash\nexit 0\n")
            verdicts[task] = (states or {}).get(task, "sound")
    registry = tmp_path / name / "registry.json"
    registry.write_text(json.dumps([{"name": dataset, "version": "1.0",
                                     "tasks": [{"name": t, "path": str(tasks / t)} for t in sorted(verdicts)]}]))
    qualification = tmp_path / name / "qualification.json"
    qualification.write_text(json.dumps({"schema": "legoflow.qualification.v1", "dataset": dataset, "version": "1.0",
                                         "tasks": verdicts}))
    return registry, qualification


def test_the_seal_is_deterministic_and_nested_and_refuses_training_on_its_tasks_or_their_repositories(tmp_path: Path,
                                                                                                     capsys) -> None:
    registry, qualification = source(tmp_path, "a", "bench", {"alpha": 6, "beta": 4, "gamma": 3},
                                     states={"o__gamma-3": "unpassable", "o__beta-4": "unresolved"})
    aliases, panel = tmp_path / "aliases.txt", tmp_path / "panel.txt"
    aliases.write_text("# an issue under another name\no__alpha-1-alt = o__alpha-1\n")
    panel.write_text("o__beta-1\n")
    args = ["seal", "--source", f"{registry}:bench@1.0:{qualification}", "--sizes", "6,3,2", "--seed", "3",
            "--aliases", str(aliases), "--exclude", str(panel)]
    first, second = tmp_path / "seal-a", tmp_path / "seal-b"
    assert seal.main([*args, "--out", str(first)]) == 0
    assert seal.main([*args, "--out", str(second)]) == 0
    a, b = (json.loads((path / "seal.json").read_text()) for path in (first, second))
    assert a == b and len(a["seal_sha256"]) == 64
    nested = a["subsets"]
    assert nested == {"6": ["o__alpha-1", "o__alpha-3", "o__alpha-4", "o__alpha-5", "o__beta-2", "o__gamma-2"],   # seed 3's draw
                     "3": ["o__alpha-1", "o__alpha-4", "o__beta-2"], "2": ["o__alpha-4", "o__beta-2"]}
    assert a["reserves"] == {"o__alpha": ["o__alpha-2"], "o__beta": ["o__beta-3"], "o__gamma": ["o__gamma-1"]}
    assert [len(nested[size]) for size in ("6", "3", "2")] == [6, 3, 2]
    assert set(nested["2"]) <= set(nested["3"]) <= set(nested["6"])
    reserves = {task for rest in a["reserves"].values() for task in rest}
    drawn = set(nested["6"]) | reserves
    sound = {f"o__alpha-{n}" for n in range(1, 7)} | {"o__beta-2", "o__beta-3", "o__gamma-1", "o__gamma-2"}
    assert drawn <= sound and len(drawn) == 9                # never a task unsound here, or one already looked at
    assert len(reserves) == 3 and not reserves & set(nested["6"])       # one reserve for each audited repository
    assert a["images"]["o__alpha-1"].startswith("build:")                # each task's environment is pinned
    assert a["inputs"]["sources"][0]["eligible"] == 10                 # sound here, and not on the panel
    for size in ("6", "3", "2"):
        (entry,) = json.loads((first / f"registry_{size}.json").read_text())
        assert entry["name"] == f"legoflow-audit-{size}"
        assert [task["name"] for task in entry["tasks"]] == nested[size] and entry["tasks"][0]["path"].endswith(
            nested[size][0])
    assert (first / "audit_slice.txt").read_text().split() == nested["6"]
    assert (first / "protected_ids.txt").read_text().split() == a["protected"]["ids"]
    refused = seal.check_training(a, ["o__alpha-1-alt", "o__alpha-99", "o__delta-1"])      # an alias; the same repository
    assert [name for name, _ in refused] == ["o__alpha-1-alt", "o__alpha-99"]
    assert "alias" in refused[0][1] and "repository" in refused[1][1]
    candidates = tmp_path / "candidates.txt"
    candidates.write_text("o__delta-1\no__alpha-99\n")
    capsys.readouterr()
    assert seal.main(["check-training", "--seal", str(first), "--candidates", str(candidates)]) == 3
    assert "o__alpha-99" in capsys.readouterr().out


def test_a_rerun_that_would_change_the_seal_is_refused(tmp_path: Path, capsys) -> None:
    registry, qualification = source(tmp_path, "a", "bench", {"alpha": 4, "beta": 4})
    out = tmp_path / "seal"
    args = ["seal", "--source", f"{registry}:bench@1.0:{qualification}", "--sizes", "4,2", "--seed", "1",
            "--out", str(out)]
    assert seal.main(args) == 0
    before = (out / "seal.json").read_text()
    assert seal.main(args) == 0 and (out / "seal.json").read_text() == before        # the same inputs move nothing
    manifest = json.loads(qualification.read_text())
    manifest["tasks"]["o__alpha-1"] = "unpassable"
    qualification.write_text(json.dumps(manifest))
    assert seal.main(args) == 3
    assert (out / "seal.json").read_text() == before
    shown = capsys.readouterr().err
    assert "refusing" in shown and "sources" in shown
    assert seal.main([*args, "--refreeze"]) == 0 and (out / "seal.json").read_text() != before


def test_a_reserve_takes_the_place_of_an_audit_task_only_on_a_qualification_failure(tmp_path: Path, capsys) -> None:
    registry, qualification = source(tmp_path, "a", "bench", {"alpha": 5, "beta": 3})
    out = tmp_path / "seal"
    assert seal.main(["seal", "--source", f"{registry}:bench@1.0:{qualification}", "--sizes", "4,2", "--seed", "2",
                      "--out", str(out)]) == 0
    sealed = json.loads((out / "seal.json").read_text())
    task = sealed["subsets"]["2"][0]
    reserve = sealed["reserves"][seal.repository_of(task)][0]
    swap = ["substitute", "--seal", str(out), "--task", task]
    assert seal.main([*swap, "--qualification", str(qualification)]) == 3              # still sound on the host
    assert "ERROR" in capsys.readouterr().err
    failed = tmp_path / "failed.json"
    manifest = json.loads(qualification.read_text())
    manifest["tasks"][task] = "unpassable"
    failed.write_text(json.dumps(manifest))
    assert seal.main([*swap, "--qualification", str(failed)]) == 0
    after = json.loads((out / "seal.json").read_text())
    members = [member for tasks in after["subsets"].values() for member in tasks]
    assert reserve in after["subsets"]["2"] and reserve in after["subsets"]["4"] and task not in members
    assert (len(after["subsets"]["2"]), len(after["subsets"]["4"])) == (2, 4)
    assert reserve not in {task for rest in after["reserves"].values() for task in rest}
    assert after["withdrawn"] == [{"task": task, "replaced_by": reserve, "state": "unpassable"}]
    assert task in after["protected"]["ids"] and after["seal_sha256"] != sealed["seal_sha256"]
    assert after["draw_sha256"] == sealed["draw_sha256"]                                  # the original draw is on record
    (entry,) = json.loads((out / "registry_2.json").read_text())
    assert [t["name"] for t in entry["tasks"]] == after["subsets"]["2"]
    same = ["seal", "--source", f"{registry}:bench@1.0:{qualification}", "--sizes", "4,2", "--seed", "2",
            "--out", str(out)]
    assert seal.main(same) == 0                                           # the inputs did not change: the swap stands
    assert json.loads((out / "seal.json").read_text())["seal_sha256"] == after["seal_sha256"]


def test_the_sizes_are_shared_between_benchmarks_and_each_task_keeps_its_own_registry_fields(tmp_path: Path) -> None:
    one = source(tmp_path, "one", "verified", {"alpha": 4})
    two = source(tmp_path, "two", "multilingual", {"delta": 4})
    out = tmp_path / "seal"
    assert seal.main(["seal", "--source", f"{one[0]}:verified@1.0:{one[1]}", "--source",
                      f"{two[0]}:multilingual@1.0:{two[1]}", "--sizes", "4,2", "--seed", "5", "--out", str(out)]) == 0
    sealed = json.loads((out / "seal.json").read_text())
    assert sum(task.startswith("o__alpha") for task in sealed["subsets"]["4"]) == 2
    assert sum(task.startswith("o__alpha") for task in sealed["subsets"]["2"]) == 1
    (entry,) = json.loads((out / "registry_4.json").read_text())
    assert entry["name"] == "legoflow-audit-4" and len(entry["tasks"]) == 4
    assert all(task["path"].startswith(str(tmp_path / ("one" if "alpha" in task["name"] else "two"))) for task in entry["tasks"])


def test_an_alias_of_an_alias_a_pro_instance_and_a_seal_changed_by_hand(tmp_path: Path, capsys) -> None:
    """An issue reached through two names is still refused; SWE-bench Pro's instance names share a repository; a
    reserve steps in only on a manifest that names the task as failing; a seal edited by hand is not trusted."""
    assert (seal.repository_of("instance_acme__my-repo-" + "a" * 40),                        # with and without a base commit
            seal.repository_of("instance_flipt-io__flipt-" + "b" * 40),
            seal.repository_of("instance_element-hq__element-web-" + "c" * 40 + "-vnan"),
            seal.repository_of("o__r-12"), seal.repository_of("terminal-task")) == (
        "acme__my-repo", "flipt-io__flipt", "element-hq__element-web", "o__r", "terminal-task")
    chained = {"tasks": {"o__r-7": {}, "a1": {}}, "aliases": {"a2": "a1", "a1": "o__r-7"}, "inputs": {},
                              "seed": 1, "sizes": [1], "reserve_ratio": 0.25, "draw": {}}
    assert set(seal.finish(chained)["protected"]["ids"]) == {"o__r-7", "a1", "a2"}         # an alias of an alias too
    sealed = {"aliases": {"a2": "a1", "a1": "o__r-7"}, "protected": {"ids": ["o__r-7"], "repositories": ["o__r"]}}
    assert [name for name, _ in seal.check_training(sealed, ["a2", "a1", "o__r-9"])] == ["a2", "a1", "o__r-9"]
    registry, qualification = source(tmp_path, "a", "bench", {"alpha": 4})
    out = tmp_path / "seal"
    args = ["seal", "--source", f"{registry}:bench@1.0:{qualification}", "--sizes", "4,2", "--out", str(out)]
    assert seal.main([*args, "--reserve-ratio", "-1"]) == 2 and not out.exists()
    assert seal.main([*args, "--reserve-ratio", "inf"]) == 2 and not out.exists()
    assert seal.main([*args, "--seed", "2"]) == 0
    task = json.loads((out / "seal.json").read_text())["subsets"]["2"][0]
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(json.dumps({"tasks": {"some-other-task": "unpassable"}}))
    assert seal.main(["substitute", "--seal", str(out), "--task", task, "--qualification", str(elsewhere)]) == 3
    sealed = json.loads((out / "seal.json").read_text())
    assert set(sealed["files"]) == {"audit_4.txt", "audit_2.txt", "registry_4.json", "registry_2.json",
                                    "audit_slice.txt", "protected_ids.txt"}          # what Harbor runs is part of the seal
    candidates = tmp_path / "candidates.txt"
    candidates.write_text("o__delta-1\n")
    registry = out / "registry_2.json"
    kept = registry.read_text()
    registry.write_text(kept.replace(task, "o__alpha-9"))                            # pointed at another task by hand
    assert seal.main(["check-training", "--seal", str(out), "--candidates", str(candidates)]) == 2
    registry.write_text(kept)
    assert seal.main(["check-training", "--seal", str(out), "--candidates", str(candidates)]) == 0
    sealed["subsets"]["2"].remove(task)
    (out / "seal.json").write_text(json.dumps(sealed))
    assert seal.main(["check-training", "--seal", str(out), "--candidates", str(candidates)]) == 2
    shown = capsys.readouterr().err
    assert "is not the file the seal wrote" in shown and "changed after it was written" in shown


def test_a_source_that_cannot_fill_its_share_refuses_to_seal_a_smaller_audit(tmp_path: Path, capsys) -> None:
    small = source(tmp_path, "small", "bench", {"alpha": 3}, states={"o__alpha-3": "unpassable"})
    big = source(tmp_path, "big", "other", {"delta": 8})
    assert seal.main(["seal", "--source", f"{small[0]}:bench@1.0:{small[1]}", "--source",
                      f"{big[0]}:other@1.0:{big[1]}", "--sizes", "8", "--out", str(tmp_path / "seal")]) == 2
    assert "ERROR" in capsys.readouterr().err and not (tmp_path / "seal" / "seal.json").exists()


def test_weighted_draw_75_25_and_historical_round4_seal_intact(tmp_path: Path) -> None:
    one = source(tmp_path, "one", "verified", {"alpha": 16})
    two = source(tmp_path, "two", "multilingual", {"delta": 8})
    out = tmp_path / "seal-weighted"
    rc = seal.main([
        "seal",
        "--source", f"{one[0]}:verified@1.0:{one[1]}",
        "--source", f"{two[0]}:multilingual@1.0:{two[1]}",
        "--sizes", "16,8,4",
        "--weights", "3,1",
        "--seed", "9",
        "--out", str(out),
    ])
    assert rc == 0
    sealed = json.loads((out / "seal.json").read_text())
    assert sealed["weights"] == [3, 1]
    assert sum(t.startswith("o__alpha") for t in sealed["subsets"]["16"]) == 12
    assert sum(t.startswith("o__alpha") for t in sealed["subsets"]["8"]) == 6
    assert sum(t.startswith("o__alpha") for t in sealed["subsets"]["4"]) == 3
    assert set(sealed["subsets"]["4"]) <= set(sealed["subsets"]["8"]) <= set(sealed["subsets"]["16"])
    assert seal.intact(sealed, out)["seal_sha256"] == sealed["seal_sha256"]

    # Invalid weights must fail cleanly without creating output.
    bad_out = tmp_path / "bad-weights"
    assert seal.main([
        "seal", "--source", f"{one[0]}:verified@1.0:{one[1]}", "--source", f"{two[0]}:multilingual@1.0:{two[1]}",
        "--sizes", "8", "--weights", "0,1", "--out", str(bad_out),
    ]) == 2
    assert not bad_out.exists()

    # Historical Round-4 seal must verify unchanged when present.
    r4 = Path(__file__).resolve().parents[1] / "blocks" / "evaluator" / "artifacts" / "sealed" / "round4"
    if (r4 / "seal.json").is_file():
        assert seal.intact(json.loads((r4 / "seal.json").read_text()), r4)["seal_sha256"]

