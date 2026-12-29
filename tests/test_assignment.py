"""The survivor planner's solver, held to scipy's answer.

It is a port of scipy's own algorithm, made so that planning a survivor run
does not import scipy into the process that serves the page. "Reaches the
same total" would not be good enough: when two assignments tie, which one
comes back decides which team the app tells somebody to pick, and that must
not change because of where the arithmetic happens to run.
"""

from __future__ import annotations

import math
import random

import numpy as np
import pytest
from scipy.optimize import linear_sum_assignment as scipy_lsa

from nflpicker.picks.assignment import linear_sum_assignment

INFEASIBLE = 1e6


def _matrix(rng: random.Random, kind: str) -> list[list[float]]:
    nr = rng.randint(1, 18)
    nc = rng.randint(nr, 32)
    if kind == "constant":
        return [[1.0] * nc for _ in range(nr)]
    if kind == "small integers":
        return [[float(rng.randint(0, 3)) for _ in range(nc)] for _ in range(nr)]
    if kind == "a real slate":
        # A handful of distinct win probabilities shared between teams, the
        # early-week tie-break the planner applies, and byes as infeasible.
        probs = [rng.choice([0.55, 0.6, 0.62, 0.7, 0.71, 0.8]) for _ in range(nc)]
        return [[-math.log(probs[j]) * (1.0 + 1e-4 * (nr - i))
                 if rng.random() > 0.3 else INFEASIBLE
                 for j in range(nc)] for i in range(nr)]
    if kind == "mostly infeasible":
        return [[rng.random() if rng.random() > 0.6 else INFEASIBLE
                 for _ in range(nc)] for _ in range(nr)]
    return [[rng.random() * 3 for _ in range(nc)] for _ in range(nr)]


@pytest.mark.parametrize("kind", ["constant", "small integers", "a real slate",
                                  "mostly infeasible", "floats"])
def test_the_port_returns_scipys_assignment_not_merely_an_optimal_one(kind):
    rng = random.Random(f"edge:{kind}")
    for _ in range(400):
        cost = _matrix(rng, kind)
        rows, cols = scipy_lsa(np.array(cost))
        mine_rows, mine_cols = linear_sum_assignment(cost)
        assert mine_rows == list(rows)
        assert mine_cols == list(cols), f"{kind}: {len(cost)}x{len(cost[0])}"


def test_a_constant_matrix_is_solved_as_the_identity():
    # The detail scipy calls out by name, and the easiest one to get backwards.
    rows, cols = linear_sum_assignment([[1.0] * 5 for _ in range(4)])
    assert (rows, cols) == ([0, 1, 2, 3], [0, 1, 2, 3])


def test_empty_and_degenerate_inputs():
    assert linear_sum_assignment([]) == ([], [])
    assert linear_sum_assignment([[]]) == ([], [])
    assert linear_sum_assignment([[2.0]]) == ([0], [0])


def test_more_rows_than_columns_is_refused_rather_than_silently_shortened():
    # The planner never sends one: it refuses a horizon longer than the teams
    # left. If that guard ever goes, this should be loud, not a short plan.
    with pytest.raises(ValueError):
        linear_sum_assignment([[1.0], [2.0]])


def test_planning_a_survivor_run_imports_neither_scipy_nor_numpy():
    import subprocess
    import sys

    code = (
        "import sys\n"
        "from nflpicker.picks.survivor import _solve\n"
        "weeks = [1, 2, 3]; teams = ['KC', 'BUF', 'DEN', 'SF']\n"
        "prob = {(w, t): 0.5 + 0.1 * ((w * 7 + i) % 4) for w in weeks"
        " for i, t in enumerate(teams)}\n"
        "out = _solve(weeks, teams, prob)\n"
        "assert out and len(out[0]) == 3, out\n"
        "print(sorted(m for m in ('numpy', 'scipy') if m in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"
