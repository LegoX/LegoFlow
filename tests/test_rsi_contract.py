"""RSI-loop contract-surface checks for LegoFlow.

Validates the human/agent contract layer added for the RSI loop:

- loop memory is a local run record: its paths stay ignored (never committed)
  and every block's ``clean.sh`` keeps them in both modes, while ordinary run
  artifacts stay ignored and are removed by ``clean.sh --all``;
- each pipeline block's CLAUDE.md documents its RSI loop steps;
- the four canonical ``:run``/``create-tasks`` SKILL.md files carry the new
  loop steps (repeats + weakness/identity/audit-slice, targeting gate +
  decontam, scaffold disagreement, round receipt).

Uses ``git check-ignore`` / ``git ls-files`` in a subprocess and runs each
block's ``clean.sh`` on an isolated copy of its block directory; no network,
no Docker, nothing in the real tree is touched.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

BLOCK_SKILLS = {
    "curator": REPO_ROOT
    / "blocks/curator/.claude/plugins/curator-plugin/skills/create-tasks/SKILL.md",
    "evaluator": REPO_ROOT
    / "blocks/evaluator/.claude/plugins/evaluator-plugin/skills/run/SKILL.md",
    "tracer": REPO_ROOT
    / "blocks/tracer/.claude/plugins/tracer-plugin/skills/run/SKILL.md",
    "trainer": REPO_ROOT
    / "blocks/trainer/.claude/plugins/trainer-plugin/skills/run/SKILL.md",
}

BLOCK_DOCS = {
    "curator": REPO_ROOT / "blocks/curator/CLAUDE.md",
    "evaluator": REPO_ROOT / "blocks/evaluator/CLAUDE.md",
    "tracer": REPO_ROOT / "blocks/tracer/CLAUDE.md",
    "trainer": REPO_ROOT / "blocks/trainer/CLAUDE.md",
}

# RSI loop memory: a local run record on the machine that runs the loop. It is
# never committed, and clean.sh keeps it in both modes.
LOOP_MEMORY = {
    "curator": ("blocks/curator/scripts/clean.sh", "blocks/curator/artifacts", [
        "targeting/hypothesis_ledger.yaml",
        "targeting/directives_round_001.yaml",
        "targeting/pool_round_001/selection_report.json",
        "decontam/quarantine.yaml",
        "decontam/eval_overlap_pr_ids.txt",
    ]),
    "evaluator": ("blocks/evaluator/scripts/clean.sh", "blocks/evaluator/artifacts", [
        "loop/ledger.yaml",
        "weakness/history/weakness_report_001.json",
        "reserve/audit_slice.meta.json",
        "reserve/audit_slice.txt",
        "response_matrix.jsonl",
        "eval_split/eval_task_ids.txt",
        "bench_identity/swebench-verified.identity.json",
    ]),
}

# Provenance that is part of the repository, unlike loop memory.
PROVENANCE_TRACKED = ["blocks/curator/artifacts/attach/manifest.json"]

# Ordinary run output that must stay ignored.
STILL_IGNORED = [
    "blocks/curator/artifacts/swe_tasks/py-cc/some-task",
    "blocks/curator/artifacts/merged_swe_tasks/some-task",
    "blocks/evaluator/artifacts/weakness/weakness_report.json",
    "blocks/evaluator/artifacts/jobs/job-1/result.json",
    "blocks/evaluator/artifacts/datasets/swebench-verified/task-1",
    "blocks/tracer/artifacts/jobs/job-1/task-1/agent/traj.jsonl",
]

DISPOSABLE = {
    "curator": ["litellm/logs/proxy.log", "collected_prs/part-1.json"],
    "evaluator": ["litellm/logs/proxy.log", "jobs/job-1/result.json", "env"],
}


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _is_ignored(rel_path: str) -> bool:
    return _git("check-ignore", "-q", rel_path).returncode == 0


def _loop_memory_paths():
    return [(block, f"{root}/{path}")
            for block, (_, root, paths) in LOOP_MEMORY.items() for path in paths]


# --- loop memory is local ------------------------------------------------------

@pytest.mark.parametrize("block, rel_path", _loop_memory_paths())
def test_loop_memory_is_never_committed(block: str, rel_path: str):
    assert _is_ignored(rel_path), (
        f"{rel_path} is not ignored: loop memory would be committed by the next "
        "`git add -A`. Remove the negation from the owning .gitignore."
    )
    assert not _git("ls-files", "--", rel_path).stdout.strip(), f"{rel_path} is tracked"


@pytest.mark.parametrize("rel_path", STILL_IGNORED)
def test_run_artifacts_still_ignored(rel_path: str):
    assert _is_ignored(rel_path), f"{rel_path} leaked out of the artifacts ignores"


@pytest.mark.parametrize("rel_path", PROVENANCE_TRACKED + ["blocks/tracer/excluded_tasks.txt"])
def test_provenance_and_retirement_memory_stay_tracked(rel_path: str):
    assert not _is_ignored(rel_path) and _git("ls-files", "--", rel_path).stdout.strip() == rel_path, (
        f"{rel_path} must stay git-tracked"
    )


def test_evaluator_gitignore_has_no_bare_artifacts_dir_rule():
    """A bare `artifacts/` line excludes the parent dir itself and silently
    defeats every child negation (gitignore(5)); guard the artifacts/* form."""
    lines = [
        ln.strip()
        for ln in (REPO_ROOT / "blocks/evaluator/.gitignore").read_text().splitlines()
    ]
    assert "artifacts/" not in lines, (
        "blocks/evaluator/.gitignore must use `artifacts/*` + negations, not a bare "
        "`artifacts/` directory rule"
    )


# --- clean.sh keeps loop memory in both modes -----------------------------------

def clean_isolated(block: str, mode: str, tmp_path: Path) -> set[str]:
    """Run a block's clean.sh on a copy of its block directory that holds loop
    memory and disposable output; return what is left under artifacts/."""
    script = LOOP_MEMORY[block][0]
    home = tmp_path / "blocks" / block
    artifacts = home / "artifacts"
    (home / "scripts").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / script, home / "scripts" / "clean.sh")
    for path in LOOP_MEMORY[block][2] + DISPOSABLE[block]:
        (artifacts / path).parent.mkdir(parents=True, exist_ok=True)
        (artifacts / path).write_text("x")
    args = ["--yes"] if mode == "default" else ["--all", "--yes"]
    result = subprocess.run(["bash", str(home / "scripts" / "clean.sh"), *args],
                            capture_output=True, text=True, env={**os.environ, "EVAL_ARTIFACTS_DIR": str(artifacts)})
    assert result.returncode == 0 and "(no artifacts/" not in result.stdout, result.stdout + result.stderr
    return {str(path.relative_to(artifacts)) for path in artifacts.rglob("*") if path.is_file()}


@pytest.mark.parametrize("mode", ["default", "all"])
@pytest.mark.parametrize("block", sorted(LOOP_MEMORY))
def test_clean_keeps_loop_memory_in_both_modes(block: str, mode: str, tmp_path: Path):
    """Loop memory is not protected by git any more, so clean.sh is the only
    thing standing between `--all` and losing the loop's history."""
    left = clean_isolated(block, mode, tmp_path)

    assert set(LOOP_MEMORY[block][2]) <= left, sorted(set(LOOP_MEMORY[block][2]) - left)
    if mode == "all":
        assert not (set(DISPOSABLE[block]) & left), "`--all` left disposable output behind"


def test_each_script_declares_its_loop_memory_as_kept_in_both_modes():
    """The behavioural test covers the listed paths; this ties the list to the
    script's own KEEP_LOOP_MEMORY so a new kind of loop memory cannot be added
    to one and forgotten in the other."""
    for block, (script, _, paths) in LOOP_MEMORY.items():
        text = (REPO_ROOT / script).read_text()
        kept = re.search(r"KEEP_LOOP_MEMORY=\(([^)]*)\)", text, flags=re.S)
        assert kept, f"{script} lost its KEEP_LOOP_MEMORY list"
        top = {path.split("/")[0] for path in paths}
        assert top <= set(kept.group(1).split()), (script, sorted(top - set(kept.group(1).split())))
        # the loop over it sits outside the default-mode branch
        loop = text[text.index("for entry in"):text.index("if [[ \"$skip\" == \"0\" && \"$MODE\" == \"default\" ]]")]
        assert "KEEP_LOOP_MEMORY" in loop, f"{script} applies KEEP_LOOP_MEMORY only in default mode"


# --- block CLAUDE.md contract surfaces ----------------------------------------


@pytest.mark.parametrize("name", sorted(BLOCK_DOCS))
def test_block_claude_documents_rsi_loop(name: str):
    text = BLOCK_DOCS[name].read_text()
    assert "RSI Loop" in text or "RSI loop" in text, (
        f"{BLOCK_DOCS[name]} lacks its RSI loop section"
    )


@pytest.mark.parametrize(
    "name, expected_fragments",
    [
        ("curator", ["apply_targeting.py", "decontam_check.py", "owner__repo-<PR>"]),
        ("evaluator", ["harbor_job.repeats", "build_weakness_report.py", "audit_slice"]),
        ("tracer", ["scaffold_disagreement.py", "excluded_tasks.txt"]),
        ("trainer", ["round receipt", "mix_manifest_sha"]),
    ],
)
def test_block_claude_rsi_mechanisms(name: str, expected_fragments: list[str]):
    text = BLOCK_DOCS[name].read_text()
    for fragment in expected_fragments:
        assert fragment in text, f"{BLOCK_DOCS[name]} missing '{fragment}'"


# --- canonical SKILL.md workflow steps ----------------------------------------


@pytest.mark.parametrize("name", sorted(BLOCK_SKILLS))
def test_skill_file_exists(name: str):
    assert BLOCK_SKILLS[name].is_file(), f"missing canonical skill {BLOCK_SKILLS[name]}"


@pytest.mark.parametrize(
    "name, expected_fragments",
    [
        (
            "curator",
            [
                "apply_targeting.py",
                "decontam_check.py",
                "semantic-audit",
                "owner__repo-<PR>",
                "hypothesis_ledger.yaml",
            ],
        ),
        (
            "evaluator",
            [
                "harbor_job.repeats",
                "build_weakness_report.py",
                "build_identity_index.py",
                "audit_slice.txt",
                "--placebo",
                "task_name",
            ],
        ),
        (
            "tracer",
            [
                "scaffold_disagreement.py",
                "advice only",
                "excluded_tasks.txt",
            ],
        ),
        ("trainer", ["round receipt", "mix_manifest_sha", "from_trainer_checkpoint"]),
    ],
)
def test_skill_carries_rsi_steps(name: str, expected_fragments: list[str]):
    text = BLOCK_SKILLS[name].read_text()
    for fragment in expected_fragments:
        assert fragment in text, f"{BLOCK_SKILLS[name]} missing '{fragment}'"


def test_evaluator_skill_repeats_conventions():
    text = BLOCK_SKILLS["evaluator"].read_text()
    # Repeats multiply cost; the skill must say so at the confirm step and
    # enforce one proxy per repeat (trajectory root is fixed at fork time).
    assert "per repeat" in text
    assert "directives_blocked" in text


def test_curator_skill_targeting_gate_needs_confirmation():
    text = BLOCK_SKILLS["curator"].read_text()
    m = re.search(r"## Step 2b.*?(?=## Step)", text, flags=re.S)
    assert m, "curator create-tasks skill lacks the Step 2b targeting gate"
    gate = m.group(0)
    assert "wait for explicit user confirmation" in gate, (
        "the targeting gate must mirror the terminal-curator audit pattern: "
        "agent audit + explicit user confirmation before any config edit"
    )
    assert "next run" in gate or "next-run" in gate, (
        "directives apply to the NEXT run's config (one-shot semantics)"
    )


# --- evaluator serve script (Edge 3) -------------------------------------------


def test_serve_script_prefers_trainer_checkpoint():
    """Edge 3 is wired in config and claimed by
    three docs; its runtime consumer must actually read the leaf, so the
    doc/script drift cannot silently regress."""
    text = (REPO_ROOT / "blocks/evaluator/scripts/serve_local_model.sh").read_text()
    assert "from_trainer_checkpoint" in text


@pytest.mark.parametrize("name", sorted(BLOCK_DOCS))
def test_block_claude_rsi_links_resolve(name: str):
    doc = BLOCK_DOCS[name]
    for target in re.findall(r"\]\(([^)#]+?\.md)\)", doc.read_text()):
        assert (doc.parent / target).exists(), f"broken link in {doc}: {target}"
