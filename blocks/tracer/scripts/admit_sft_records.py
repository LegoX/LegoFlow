#!/usr/bin/env python3
"""Judge every converted SFT record against what the Trainer will make of it, before the merge.

A solved trajectory is not yet usable training data. Three things can be wrong with it, and
none of them shows in the verifier's reward or in the converter's rule score:

  the Trainer cuts it off   LLaMA-Factory encodes a conversation from its first turn and stops
                            at cutoff_len, so a long record loses its ending: the repair. A
                            record that does not fit gets its earliest turns dropped (the tail
                            window) so that every edit in what remains is supervised.
  it solved nothing         the task passed with no file changed (noop_solve), or files were
                            edited but the final patch is empty (patch_missing).
  the fix was not written   the agent took it out of the repository's history and applied it,
                            read it from a task image that keeps it at HEAD, fetched the task's own
                            repository from the internet, or its final patch reproduces the reference
                            solution without any action that wrote file content (leaked_solution).

A record that lost edits (lost_edits) is converted again from its trial's last logged request
by scripts/reconvert_record.py before it is judged, so that the calls that succeeded alongside a
refused one are back in it.

Modes: shadow (the default) writes admission.json next to each job's lf.json and changes
nothing; apply also writes lf.admitted.json, the records that passed with the repaired ones
in place of their originals, for merge_sft_data.py --admitted.

    python3 scripts/admit_sft_records.py --jobs <job>[,<job>...] [--mode shadow|apply]
        [--cutoff-len 131072] [--template qwen3_5] [--train-yaml <generated YAML>] [--tasks-dir <pool>]

The cutoff and template are the Trainer's own; --train-yaml reads them from the YAML its
launcher generated. Both this script's needs live in this block's legoflow-trace-crafter uv env
(the Trainer's tokenizer, and the converter package for converting a record again), so it starts
itself there whenever that env exists.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

BLOCK_DIR = Path(__file__).resolve().parents[1]              # blocks/tracer
ROOT_DIR = BLOCK_DIR.parents[1]                                 # the repository
DEFAULT_TEMPLATE = "qwen3_5"
DEFAULT_CUTOFF = 131072
DEFAULT_SFT_ROOT = BLOCK_DIR / "artifacts" / "sft_data"
DEFAULT_JOBS_ROOT = BLOCK_DIR / "artifacts" / "jobs"
CRAFTER_PYTHON = BLOCK_DIR / "artifacts" / "env" / "legoflow-trace-crafter-uv" / "bin" / "python"


def load_view():
    spec = importlib.util.spec_from_file_location("sft_admission_view", ROOT_DIR / "scripts" / "lf_supervised_view.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


view = load_view()


def run(jobs: list[str], *, mode: str, cutoff_len: int, tokenizer, sft_root: Path, jobs_root: Path,
        template: str = DEFAULT_TEMPLATE, tasks_dir: Path | None = None) -> dict:
    """Write admission.json for each job (and lf.admitted.json in apply mode); return the totals."""
    if mode not in ("shadow", "apply"):
        raise SystemExit(f"ERROR: --mode must be shadow or apply (got {mode!r})")
    if template != DEFAULT_TEMPLATE:
        raise SystemExit(f"ERROR: only the {DEFAULT_TEMPLATE} template is ported (got {template!r})")
    totals = {"input": 0, "use": 0, "repair": 0, "reject": 0, "regenerate": 0}
    for job in jobs:
        lf_path = sft_root / job / "lf.json"
        if not lf_path.is_file():
            raise SystemExit(f"ERROR: job '{job}' has no lf.json under {sft_root}")
        records = json.loads(lf_path.read_text())
        table = view.admission_table(tokenizer, records, cutoff_len, job_dir=jobs_root / job, tasks_dir=tasks_dir)
        converted_again: dict[int, dict] = {}       # record position -> what its fidelity was; an instance id is not unique
        if mode == "apply":
            for index, row in enumerate(table):
                if (row.get("fidelity") or {}).get("verdict") != "lost_edits":
                    continue
                rebuilt = _convert_again(Path(row["trial"]), records[index])
                if rebuilt is not None:
                    converted_again[index] = row["fidelity"]
                    rebuilt["_converted_again"] = {"fidelity_before": row["fidelity"],
                                                  "original_sha256": view.digest(json.dumps(records[index].get("messages"), sort_keys=True))}
                    records[index] = rebuilt
            if converted_again:                          # judged again on what the records are now
                table = view.admission_table(tokenizer, records, cutoff_len, job_dir=jobs_root / job, tasks_dir=tasks_dir)
                for index, before in converted_again.items():
                    table[index]["converted_again"], table[index]["fidelity_before"] = True, before
        (sft_root / job / "admission.json").write_text(json.dumps({
            "schema": "legoflow.sft_admission.v1", "job": job, "mode": mode, "template": template, "cutoff_len": cutoff_len,
            "lf_sha256": view.digest(lf_path.read_text()), "records": table}, indent=1) + "\n")
        if mode == "apply":
            admitted, _ = view.admit(records, table, tokenizer, cutoff_len)
            for record in admitted:
                if "_converted_again" in record:
                    note = record.setdefault("_admission", {})
                    note.update(repair=note.get("repair", "reconverted"), reconverted=True, **record.pop("_converted_again"))
            (sft_root / job / "lf.admitted.json").write_text(json.dumps(admitted, ensure_ascii=False, indent=2) + "\n")
        totals["input"] += len(table)
        for row in table:
            totals[row["action"]] += 1
        counts = {key: sum(1 for row in table if row["action"] == key) for key in ("use", "repair", "reject", "regenerate")}
        print(f"{job}: {len(table)} record(s) -> {json.dumps(counts, sort_keys=True)}"
              + "".join(f"; {row['instance']}: {row['reason']}" for row in table if row["action"] in ("reject", "regenerate")))
    return totals


def _convert_again(trial: Path, record: dict) -> dict | None:
    """The record converted again from the trial's last logged request; None when that cannot be done here."""
    try:
        spec = importlib.util.spec_from_file_location("sft_reconvert_record", BLOCK_DIR / "scripts" / "reconvert_record.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.rebuild_record(trial, record)
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:   # no converter package here, or nothing to convert from
        print(f"WARNING: {record.get('_instance_id')}: could not convert the record again ({type(exc).__name__}: {exc})", file=sys.stderr)
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Judge converted SFT records before the merge.")
    parser.add_argument("--jobs", required=True, help="comma-separated job names under sft_data")
    parser.add_argument("--mode", default="shadow", choices=("shadow", "apply"))
    parser.add_argument("--cutoff-len", type=int, default=DEFAULT_CUTOFF)
    parser.add_argument("--template", default=DEFAULT_TEMPLATE)
    parser.add_argument("--train-yaml", type=Path, help="the Trainer's generated YAML: its template and cutoff_len are used")
    parser.add_argument("--tokenizer", default="Qwen/Qwen3.5-35B-A3B-Base")
    parser.add_argument("--tasks-dir", type=Path, help="the task pool, for each task's reference solution")
    args = parser.parse_args()
    cutoff_len, template = args.cutoff_len, args.template
    if args.train_yaml:
        contract = view.contract_from_train_yaml(args.train_yaml)
        cutoff_len, template = contract["cutoff_len"] or cutoff_len, contract["template"] or template
        problem = view.unsupported_settings(contract)
        if problem:
            print(f"ERROR: {problem}", file=sys.stderr)
            return 2
    totals = run(args.jobs.split(","), mode=args.mode, cutoff_len=cutoff_len, tokenizer=view.load_tokenizer(args.tokenizer),
                 sft_root=DEFAULT_SFT_ROOT, jobs_root=DEFAULT_JOBS_ROOT,
                 template=template, tasks_dir=args.tasks_dir)
    print(f"{args.mode}: {json.dumps(totals, sort_keys=True)}")
    return 0


def _start_under_the_crafter_env() -> None:
    """Everything this script needs is in this block's converter env: the Trainer's tokenizer and
    the converter package, for converting a record again. Start there whenever that env exists,
    whichever interpreter was asked for (the system one may have transformers but not the package)."""
    if not CRAFTER_PYTHON.is_file() or Path(sys.executable).resolve() == CRAFTER_PYTHON.resolve():
        return
    os.execv(str(CRAFTER_PYTHON), [str(CRAFTER_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]])


if __name__ == "__main__":
    _start_under_the_crafter_env()
    sys.exit(main())
