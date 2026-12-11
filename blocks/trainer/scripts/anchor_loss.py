#!/usr/bin/env python3
"""The loss term that keeps a fine-tuned model what it was.

Training on coding trajectories alone can push a small model's general knowledge out. Each training batch then
reserves a tenth of its positions for anchors, text the original model produced probabilities for, and the loss
becomes: the mean cross-entropy on the coding positions, plus a tenth of the mean KL divergence, over the anchor
positions, between the original model's probabilities and the model's own.

Probabilities are compared over 33 bins so that the anchor file stays small and the comparison is cheap: the
original model's 32 most likely tokens at that position, each a bin, and one bin for every other token. The same
bins are used for the model being trained, so nothing is compared across different partitions.

    loss = mean(coding cross-entropy) + 0.1 * mean over anchor positions of KL(original bins || model bins)

Both terms are means, so padding (a position outside every sequence) changes nothing, and a coding example that
appears twice changes nothing. This module is the definition, in plain numbers; a Trainer callback computes the
33 numbers a position with its own tensor operations and calls `total_loss`.

Usage as a command: give a JSON file with `{"coding": [..], "model": [[33]..], "original": [[33]..],
"anchor": [..]}` and it prints the loss.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

BINS = 32                 # the most likely tokens kept a position
RESIDUAL = 1              # every other token, as one bin
ANCHOR_SHARE = 0.1        # of a batch's positions reserved for anchors
WEIGHT = 0.1              # of the anchor term against the coding term
EPSILON = 1e-12


def folded(probabilities: list[tuple[int, float]]) -> list[float]:
    """A position's probabilities as 33 numbers: its `BINS` most likely tokens in that order (fewer, padded with
    zeros), then the mass of every other token."""
    top = sorted(probabilities, key=lambda item: -item[1])[:BINS]
    kept = [float(probability) for _, probability in top] + [0.0] * (BINS - len(top))
    return kept + [max(0.0, 1.0 - sum(kept))]


def kl(model: list[float], original: list[float]) -> float:
    """How far the model's 33 numbers have moved from the original's: KL(original || model), with a token of no
    probability contributing nothing."""
    if len(model) != BINS + RESIDUAL or len(original) != BINS + RESIDUAL:
        raise ValueError(f"probabilities come as {BINS + RESIDUAL} numbers a position")
    return sum(teacher * math.log(teacher / max(student, EPSILON))
               for teacher, student in zip(original, model, strict=True) if teacher > 0)


def total_loss(coding: list[float], model: list[list[float]], original: list[list[float]],
               anchor: list[bool]) -> float:
    """The loss of one batch: the mean cross-entropy over the coding positions plus `WEIGHT` times the mean KL
    over the positions marked as anchors. A mean over nothing is zero."""
    coding_term = sum(coding) / len(coding) if coding else 0.0
    anchored = [kl(student, teacher) for student, teacher, keep in zip(model, original, anchor, strict=True) if keep]
    anchor_term = sum(anchored) / len(anchored) if anchored else 0.0
    return coding_term + WEIGHT * anchor_term


def anchor_positions(total: int) -> int:
    """How many of a batch's positions are reserved for anchors."""
    return max(1, math.ceil(total * ANCHOR_SHARE)) if total else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The loss with its anchor term, for one batch given as JSON.")
    parser.add_argument("batch", type=Path, help='{"coding": [..], "model": [[33]..], "original": [[33]..], "anchor": [..]}')
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        batch = json.loads(args.batch.read_text(encoding="utf-8"))
        print(total_loss(batch["coding"], batch["model"], batch["original"], batch["anchor"]))
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
