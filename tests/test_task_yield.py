"""scripts/task_yield.py: how likely a task is to give a usable training record, and where that guess comes from."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("task_yield", ROOT / "scripts" / "task_yield.py")
yield_ = importlib.util.module_from_spec(spec)
sys.modules.setdefault(spec.name, yield_)
spec.loader.exec_module(yield_)


def row(repo: str, usable: bool, *, language: str = "go", scaffold: str = "claude_code", platform: str = "native") -> dict:
    return {"repo": repo, "task": f"{repo}-1", "language": language, "scaffold": scaffold, "platform": platform, "usable": usable}


def test_a_cell_with_enough_repositories_behind_it_gets_its_own_rate():
    rows = [row("a", True), row("b", True), row("c", True), row("d", False), row("e", False)]
    table = yield_.fit(rows, min_repos=5)
    assert yield_.predict(row("new", False), table) == (pytest.approx((1 + 3) / (2 + 5)), ("language", "scaffold", "platform"))


def test_a_cell_with_few_repositories_backs_off_to_the_wider_cell_and_then_to_the_overall_rate():
    rows = [row("a", True, language="rust")]                                  # one rust repository: not enough to say anything
    rows += [row(f"go{i}", i % 2 == 0) for i in range(6)]                     # go: 3 of 6 usable, six repositories
    rows += [row(f"py{i}", False, language="python", platform="emulated") for i in range(6)]   # another platform
    table = yield_.fit(rows, min_repos=5)
    rust, level = yield_.predict(row("new", False, language="rust"), table)
    go = yield_.predict(row("new2", False), table)[0]
    # too few rust repositories for a cell of its own: the scaffold-and-platform cell, which holds the
    # six go rows and the rust row itself (4 usable of 7)
    assert level == ("scaffold", "platform") and rust == pytest.approx((1 + 4) / (2 + 7))
    assert go == pytest.approx((1 + 3) / (2 + 6))
    alone, level = yield_.predict(row("new3", False, language="c", scaffold="open_code"), table)
    assert level == () and alone == pytest.approx((1 + 4) / (2 + 13))         # a scaffold never seen: the overall rate (4 usable of 13)


def test_a_task_counts_once_per_scaffold_and_platform_however_many_trials_harbor_needed():
    trials = [{"task": "owner__repo-1", "scaffold": "claude_code", "usable": False, "platform": "native"},
              {"task": "owner__repo-1", "scaffold": "claude_code", "usable": True, "platform": "native"},      # Harbor's retry solved it
              {"task": "owner__repo-1", "scaffold": "open_code", "usable": False, "platform": "native"},
              {"task": "owner__repo-1", "scaffold": "claude_code", "usable": False, "platform": "emulated", "measured": False}]   # its amd64 follow-up
    rows = yield_.assignments(trials)
    assert sorted((r["task"], r["scaffold"], r["platform"], r["usable"]) for r in rows) == [
        ("owner__repo-1", "claude_code", "emulated", False), ("owner__repo-1", "claude_code", "native", True),
        ("owner__repo-1", "open_code", "native", False)]
    assert all(r["repo"] == "owner__repo" for r in rows if r["task"].startswith("owner__repo"))


def test_an_assignment_is_solved_and_measured_when_any_of_its_trials_was():
    """Harbor retries a trial: the first attempt can die before the verifier runs and a later one solve the task."""
    trials = [{"task": "o__a-1", "scaffold": "claude_code", "platform": "native", "solved": False, "measured": False, "usable": False},
              {"task": "o__a-1", "scaffold": "claude_code", "platform": "native", "solved": True, "measured": True, "usable": True},
              {"task": "o__b-2", "scaffold": "claude_code", "platform": "native", "solved": True, "measured": True, "usable": False}]
    assert [(r["task"], r["solved"], r["measured"], r["usable"]) for r in yield_.assignments(trials)] == [
        ("o__a-1", True, True, True), ("o__b-2", True, True, False)]


def test_leaving_one_repository_out_scores_the_cells_against_the_overall_rate():
    # go is always usable, python never: a predictor that may use the language should beat the overall rate
    rows = [row(f"go{i}", True, language="go") for i in range(8)] + [row(f"py{i}", False, language="python") for i in range(8)]
    score = yield_.leave_one_repository_out(rows, min_repos=5)
    assert score["model_brier"] < score["overall_rate_brier"] and score["repositories"] == 16 and score["predictions"] == 16
    # a language only three repositories share cannot be used to predict, even when it looks decisive in sample
    noisy = [row(f"r{i}", i % 2 == 0, language="go" if i % 2 else "python") for i in range(8)]
    score = yield_.leave_one_repository_out(noisy, min_repos=5)
    assert score["levels"] == {"scaffold,platform": 8} and score["model_brier"] > 0.2
