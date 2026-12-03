"""blocks/trainer/scripts/anchor_loss.py: the loss term that keeps a fine-tuned model what it was.

Training on coding trajectories alone can push a small model's general knowledge out. Each training batch then
reserves a tenth of its positions for anchors, text the original model produced probabilities for, and adds to the
coding loss a small penalty on how far the model's probabilities there have moved from the original's. Both terms
are means, so padding changes nothing and repeating a coding example changes nothing.
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "blocks" / "trainer" / "scripts" / "anchor_loss.py"
spec = importlib.util.spec_from_file_location("anchor_loss", SCRIPT)
assert spec is not None and spec.loader is not None
anchor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(anchor)

TEACHER = [0.5] + [0.5 / 31] * 31 + [0.0]          # 33 bins: the original model's 32 most likely tokens, and the rest
MOVED = [0.25] + [0.5 / 31] * 31 + [0.25]          # a model that moved a quarter of its mass into "any other token"


def test_identical_distributions_give_no_penalty_and_moved_mass_gives_one() -> None:
    assert anchor.kl(TEACHER, TEACHER) == 0.0
    assert 0.3 < anchor.kl(MOVED, TEACHER) < 0.4                   # half the mass of the first token moved: 0.5 ln 2
    assert anchor.kl(anchor.folded([(7, 0.5), (3, 0.25), (9, 0.25)]), anchor.folded([(7, 0.5), (3, 0.25), (9, 0.25)])) == 0.0


def test_probabilities_are_folded_into_thirty_three_bins_over_the_vocabulary() -> None:
    folded = anchor.folded([(2, 0.5), (0, 0.25), (5, 0.1), (1, 0.05), (9, 0.1)])
    assert len(folded) == 33 and folded[:5] == [0.5, 0.25, 0.1, 0.1, 0.05] and folded[5:32] == [0.0] * 27   # most likely first
    assert math.isclose(sum(folded), 1.0) and folded[32] == 0.0            # five tokens hold all the mass: no rest
    assert anchor.folded([(2, 0.5), (0, 0.25)])[32] == 0.25                # the rest is a bin of its own
    assert math.isclose(sum(anchor.folded([(1, 0.9)])), 1.0)


def test_padding_and_repeated_coding_positions_change_nothing() -> None:
    student, teacher, mask = [MOVED, MOVED], [TEACHER, TEACHER], [True, True]
    coding = [2.0, 4.0]
    loss = anchor.total_loss(coding, student, teacher, mask)
    assert math.isclose(loss, 3.0 + anchor.WEIGHT * anchor.kl(MOVED, TEACHER))
    padded = anchor.total_loss(coding, student + [[1.0] + [0.0] * 32], teacher + [TEACHER], [True, True, False])
    assert padded == loss                                                             # a padded position is in no mean
    repeated = anchor.total_loss(coding * 2, student + student, teacher + teacher, mask * 2)
    assert repeated == loss                                                           # and a mean does not grow with repeats
    assert anchor.total_loss(coding, student, teacher, [False, False]) == 3.0          # no anchor: coding only
    assert anchor.total_loss(coding, [], [], []) == 3.0


def test_a_tenth_of_the_positions_are_reserved_for_anchors() -> None:
    assert anchor.anchor_positions(4096) == 410 and anchor.anchor_positions(8) == 1 and anchor.anchor_positions(0) == 0
