"""scripts/select_lessons.py: which lessons a round trains on, and how two siblings are compared fairly.

A round's children are meant to learn from three sources in fixed shares: the collector's own verified successes,
a teacher's continuations out of the collector's states, and lessons inherited from earlier rounds. A source can
be too thin to mean anything (three tasks, however many windows), and two siblings compared on different support
would differ for a reason nobody intended. The selector keeps the shares, refuses what the audit protects, counts
a window once, and matches siblings down to what both have.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "select_lessons.py"
spec = importlib.util.spec_from_file_location("select_lessons", SCRIPT)
assert spec is not None and spec.loader is not None
select = importlib.util.module_from_spec(spec)
spec.loader.exec_module(select)


def lesson(task: str, source: str, sibling: str, content: str = "a", labels: int = 1000, certified: bool = True) -> dict:
    return {"id": f"{task}:{source}:{content}", "task": task, "source": source, "labels": labels,
            "content_sha256": content, "certified": certified, "sibling": sibling}


def pool(sibling: str, collector: int, handoffs: int = 12, inherited: int = 6, repos: int = 3) -> list[dict]:
    """A sibling's supply: `collector` distinct solved tasks spread over `repos` repositories, handoffs and
    inherited lessons."""
    rows = [lesson(f"o__c{index % repos}-{index // repos + 1}", "collector", sibling, content=f"w{index}") for index in range(collector)]
    rows += [lesson(f"o__h-{index}", "handoff", sibling, content=f"h{index}") for index in range(handoffs)]
    rows += [lesson(f"o__i-{index}", "inherited", sibling, content=f"i{index}") for index in range(inherited)]
    return rows


def test_a_sibling_with_three_fresh_tasks_makes_the_comparison_continuation_only() -> None:
    thin = pool("frozen", 3)
    thin += [dict(window) for window in thin[:3]]                       # the same three windows once more
    thick = pool("active", 8)
    shares = select.MIXES["first_fork"]
    report = select.compare({"active": select.select(thick, "active", shares, 24000, set(), set(), 1),
                             "frozen": select.select(thin, "frozen", shares, 24000, set(), set(), 1)})
    assert report["mode"] == "continuation_only" and report["fresh_tasks"] == {"active": 8, "frozen": 3}
    assert all(window["source"] != "collector" for rows in report["selected"].values() for window in rows)
    assert report["unique"]["frozen"]["collector"] == {"tasks": 3, "lessons": 3, "labels": 3000, "duplicates": 3}    # what it really had
    assert report["unique"]["active"]["collector"]["tasks"] == 6 and report["unique"]["active"]["collector"]["duplicates"] == 0
    assert len(report["unused_supply"]["active.collector"]) == 6 and len(report["unused_supply"]["frozen.collector"]) == 3
    assert sum(window["labels"] for window in report["selected"]["frozen"]) == 18000    # the handoffs and the inherited lessons stay


def test_two_siblings_with_enough_are_matched_down_to_what_both_have() -> None:
    shares = select.MIXES["first_fork"]
    active = select.select(pool("active", 8), "active", shares, 24000, set(), set(), 1)
    frozen = select.select(pool("frozen", 5), "frozen", shares, 24000, set(), set(), 1)
    assert active["shares"] == {"collector": 0.25, "handoff": 0.5, "inherited": 0.25}     # its supply fills the shares
    report = select.compare({"active": active, "frozen": frozen})
    assert report["mode"] == "matched"
    assert report["unique"]["active"] == report["unique"]["frozen"]
    assert report["unique"]["active"]["collector"]["tasks"] == 5 and len(report["unused_supply"]["active.collector"]) == 1   # active held 6
    assert len(report["selected"]["active"]) == len(report["selected"]["frozen"]) == 5 + 12 + 6
    again = select.compare({"active": select.select(pool("active", 8), "active", shares, 24000, set(), set(), 1),
                            "frozen": select.select(pool("frozen", 5), "frozen", shares, 24000, set(), set(), 1)})
    assert [window["id"] for window in again["selected"]["active"]] == [window["id"] for window in report["selected"]["active"]]


def test_the_mix_takes_what_the_supply_has_and_refuses_what_is_not_certified_or_is_protected() -> None:
    scarce = select.select(pool("active", 8, handoffs=4), "active", select.MIXES["first_fork"], 24000, set(), set(), 1)
    assert scarce["shares"]["handoff"] < 0.5 and set(scarce["unused_supply"]) == {"collector"}   # too few handoffs: a smaller share; the rest of the solves unused
    lessons = pool("active", 8) + [lesson("o__x-1", "collector", "active", certified=False),
                                   lesson("o__c2-1", "collector", "active", content="w2")]          # a window that is already there
    kept = select.select(lessons, "active", select.MIXES["first_fork"], 24000, {"o__c1-1"}, {"o__h"}, 1)
    chosen = {window["task"] for window in kept["selected"] if window["source"] == "collector"}
    assert len(chosen) == 6 and not {"o__c1-1", "o__x-1"} & chosen       # not the audit's task, nor an uncertified window
    assert not any(window["task"].startswith("o__h-") for window in kept["selected"])   # nor a lesson from a protected repository
    assert kept["duplicates"] == 1 and kept["refused"] == 12 + 2            # the handoffs, the audit's task, the uncertified window


def test_a_copy_that_supervises_more_is_kept_and_the_report_names_its_seed_and_how_far_a_source_fell_short() -> None:
    rows = pool("active", 8, handoffs=4) + [lesson("o__c0-1", "collector", "active", content="w0", labels=3000)]
    report = select.select(rows, "active", select.MIXES["first_fork"], 40000, set(), set(), 7)
    own = {window["task"]: window["labels"] for window in report["selected"] if window["source"] == "collector"}
    assert own["o__c0-1"] == 3000 and sum(own.values()) == 10000 and len(own) == 8    # the lesson once, with its larger copy
    assert (report["duplicates"], report["seed"]) == (1, 7)
    assert report["shortfall"] == {"handoff": 16000, "inherited": 4000}              # the collector filled its share
    assert select.select(pool("active", 8), "active", select.MIXES["first_fork"], 24000, set(), set(), 1)["shortfall"] == {}
    with pytest.raises(ValueError, match="budget"):
        select.select(rows, "active", select.MIXES["first_fork"], 0, set(), set(), 7)
    with pytest.raises(ValueError, match="nothing"):
        select.select(rows, "frozen", select.MIXES["first_fork"], 24000, set(), set(), 7)


def test_inherited_lessons_are_matched_as_lessons_and_a_sibling_s_own_work_by_task_counts() -> None:
    shares = select.MIXES["first_fork"]
    frozen = [window for window in pool("frozen", 8) if window["task"] not in ("o__i-4", "o__i-5")]
    frozen += [lesson(f"o__i-{number}", "inherited", "frozen", content="other") for number in (4, 5)]     # the same tasks, other lessons
    report = select.compare({"active": select.select(pool("active", 8), "active", shares, 24000, set(), set(), 1),
                             "frozen": select.select(frozen, "frozen", shares, 24000, set(), set(), 1)})
    keys = lambda rows: {(window["task"], window["content_sha256"]) for window in rows}  # noqa: E731
    inherited = {name: keys([window for window in rows if window["source"] == "inherited"]) for name, rows in report["selected"].items()}
    assert inherited["active"] == inherited["frozen"] and len(inherited["active"]) == 4     # only what both hold, the same lesson
    assert sorted(report["unused_supply"]["frozen.inherited"]) == ["o__i-4:inherited:other", "o__i-5:inherited:other"]
    assert sorted(report["unused_supply"]["active.inherited"]) == ["o__i-4:inherited:i4", "o__i-5:inherited:i5"]
    assert [len({window["task"] for window in rows if window["source"] == source}) for rows in report["selected"].values()
            for source in ("collector", "handoff")] == [6, 12, 6, 12]                    # each collector's own tasks, as many as the other


def test_the_bootstrap_needs_sixteen_teacher_repairs_over_eight_repositories() -> None:
    repair = lambda task: dict(lesson(task, "inherited", "teacher_only"), lesson="repair", final=True)   # noqa: E731
    teacher = [repair(f"o__r{index % 8}-{index // 8 + 1}") for index in range(20)] + [
        lesson(f"o__r{index % 8}-{index // 8 + 1}", "inherited", "teacher_only") for index in range(20)]   # reads and other slices
    boot = select.bootstrap(teacher, set(), set(), 1)
    assert boot["ok"] and not boot["target_met"] and len({w["task"] for w in boot["selected"]}) == 20
    assert select.bootstrap(teacher + [repair(f"o__r0-{n}") for n in range(2, 16)], set(), set(), 1)["target_met"]
    with pytest.raises(ValueError, match="16"):
        select.bootstrap(teacher[:15], set(), set(), 1)
    with pytest.raises(ValueError, match="8 repositories"):
        select.bootstrap([repair(f"o__r0-{n}") for n in range(20)], set(), set(), 1)
    with pytest.raises(ValueError, match="16"):                                        # a repair that never reached the passing state
        select.bootstrap([lesson(f"o__r{n}-{n}", "inherited", "teacher_only") for n in range(20)], set(), set(), 1)


def test_main_selects_compares_and_bootstraps(tmp_path: Path) -> None:
    lessons = tmp_path / "lessons.jsonl"
    lessons.write_text("".join(json.dumps(row) + "\n" for row in pool("active", 8) + pool("frozen", 5)))
    active, frozen = tmp_path / "active.json", tmp_path / "frozen.json"
    base = ["--lessons", str(lessons), "--mix", "first_fork", "--budget", "24000"]
    assert select.main(["select", *base, "--sibling", "active", "--out", str(active)]) == 0
    assert select.main(["select", *base, "--sibling", "frozen", "--out", str(frozen)]) == 0
    compared = tmp_path / "compare.json"
    assert select.main(["compare", "--active", str(active), "--frozen", str(frozen), "--out", str(compared)]) == 0
    assert json.loads(compared.read_text())["mode"] == "matched"
    assert select.main(["bootstrap", "--lessons", str(lessons), "--out", str(tmp_path / "boot.json")]) == 2   # no teacher lessons
    assert select.main(["select", *base, "--sibling", "nobody", "--out", str(active)]) == 2


def test_bootstrap_keeps_all_distinct_certified_actions_for_selected_tasks() -> None:
    teacher = []
    for index in range(18):
        task = f"o__r{index % 8}-{index // 8 + 1}"
        teacher.append({**lesson(task, "inherited", "teacher_only", content=f"loc-{index}", labels=300),
                        "lesson": "localization", "final": True, "target": 2})
        teacher.append({**lesson(task, "inherited", "teacher_only", content=f"edit-{index}", labels=500),
                        "lesson": "repair", "final": False, "target": 4})
        teacher.append({**lesson(task, "inherited", "teacher_only", content=f"rep-{index}", labels=400),
                        "lesson": "repair", "final": True, "target": 6})
        teacher.append({**lesson(task, "inherited", "teacher_only", content=f"fin-{index}", labels=100),
                        "lesson": "finish", "final": True, "target": 8})
    # Task without a passing repair must not qualify even with localization:
    teacher.append({**lesson("o__no-pass-1", "inherited", "teacher_only", content="only-loc", labels=200),
                    "lesson": "localization", "final": True, "target": 2})
    boot = select.bootstrap(teacher, set(), set(), 1)
    assert boot["unique"]["tasks"] == 18
    assert boot["unique"]["lessons"] == 18 * 4
    assert "o__no-pass-1" not in {w["task"] for w in boot["selected"]}


def test_bootstrap_counts_confirmed_repairs_when_final_step_missed_cutoff() -> None:
    rows = [
        {**lesson(f"o__r{i % 8}-{i // 8 + 1}", "inherited", "teacher_only", content=f"rep-{i}", labels=400),
         "lesson": "repair", "final": i < 8, "target": 4}
        for i in range(16)
    ] + [
        {**lesson("o__loconly-1", "inherited", "teacher_only", content="loc-only", labels=200),
         "lesson": "localization", "final": True, "target": 2}
    ]
    boot = select.bootstrap(rows, set(), set(), 1)
    assert boot["unique"]["tasks"] == 16
    assert "o__loconly-1" not in {w["task"] for w in boot["selected"]}


def test_equal_budget_backfill_and_compare_preserves_unmatched_supply() -> None:
    rows = [
        *[lesson(f"o__a-{i}", "collector", "active", labels=1000) for i in range(6)],
        lesson("o__ah-0", "handoff", "active", labels=800),
        lesson("o__f-0", "collector", "frozen", labels=1000),
        *[lesson(f"o__fh-{i}", "handoff", "frozen", labels=1000) for i in range(2)],
    ]
    a_sel = select.select(rows, "active", select.MIXES["equal_budget"], 10000, set(), set(), 1)
    f_sel = select.select(rows, "frozen", select.MIXES["equal_budget"], 10000, set(), set(), 1)
    # All 6 active collector lessons kept via backfill even though 50% share was 5000 labels.
    assert a_sel["unique"]["collector"]["tasks"] == 6 and a_sel["unique"]["handoff"]["tasks"] == 1
    assert f_sel["unique"]["collector"]["tasks"] == 1 and f_sel["unique"]["handoff"]["tasks"] == 2

    # Under equal_budget, compare keeps every collector and handoff lesson per arm even when frozen < FRESH_MIN.
    compared = select.compare({"active": a_sel, "frozen": f_sel}, mode="equal_budget")
    assert compared["mode"] == "equal_budget"
    assert len(compared["selected"]["active"]) == 7
    assert len(compared["selected"]["frozen"]) == 3
    assert compared["unique"]["active"]["collector"]["tasks"] == 6
    assert compared["unique"]["frozen"]["collector"]["tasks"] == 1

