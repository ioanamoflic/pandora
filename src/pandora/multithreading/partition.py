"""Cost-balanced partitioning of the high-level op list across all workers.

The work is a sequence of high-level ops; op i consists of k_i *units* (its
direct children, e.g. the n CModAddK inside a CtrlScaleModAdd, or a single
unit for ops that cannot be split). `prefixes[i]` holds the cumulative
estimated cost of op i's units: [0, c_0, c_0+c_1, ...], length k_i + 1.

The whole cluster (n_parts = nodes * workers-per-node) is cut into contiguous
ranges of roughly equal cost. A position (i, j) means "before unit j of op i".
Every node computes the same cuts from the same op list, so no coordination
between nodes is needed.

This module only needs numpy, so it can be tested without cirq/qualtran.
"""
from typing import List, Sequence, Tuple

import numpy as np

Position = Tuple[int, int]
Slice = Tuple[int, int, int, int]  # (op index, first unit, end unit, units in op)


def plan_cuts(prefixes: Sequence[np.ndarray], n_parts: int) -> List[Position]:
    """Return n_parts + 1 non-decreasing cut positions from (0, 0) to (len(ops), 0)."""
    if n_parts < 1:
        raise ValueError("n_parts must be >= 1")
    m = len(prefixes)
    if m == 0:
        return [(0, 0)] * (n_parts + 1)
    op_cost = np.array([float(p[-1]) for p in prefixes])
    if np.any(op_cost <= 0):
        raise ValueError("every op needs a positive estimated cost")
    cum = np.concatenate([[0.0], np.cumsum(op_cost)])
    total = cum[-1]

    cuts: List[Position] = [(0, 0)]
    for k in range(1, n_parts):
        target = total * k / n_parts
        i = int(np.searchsorted(cum, target, side="right")) - 1
        i = min(max(i, 0), m - 1)
        prefix = prefixes[i]
        local = target - cum[i]
        # Round to the nearest unit boundary inside op i.
        j = int(np.searchsorted(prefix, local, side="right")) - 1
        j = min(max(j, 0), len(prefix) - 1)
        if j + 1 < len(prefix) and (prefix[j + 1] - local) < (local - prefix[j]):
            j += 1
        if j == len(prefix) - 1:  # end of op i == start of op i + 1
            i, j = i + 1, 0
        cuts.append(max((i, j), cuts[-1]))
    cuts.append((m, 0))
    return cuts


def worker_slices(cuts: Sequence[Position], part: int, n_units: Sequence[int]) -> List[Slice]:
    """The (op, unit range) slices between cuts[part] and cuts[part + 1]."""
    (i0, j0), (i1, j1) = cuts[part], cuts[part + 1]
    slices: List[Slice] = []
    for i in range(i0, min(i1, len(n_units) - 1) + 1):
        start = j0 if i == i0 else 0
        end = j1 if i == i1 else n_units[i]
        if end > start:
            slices.append((i, start, end, n_units[i]))
    return slices


def slice_cost(prefixes: Sequence[np.ndarray], slices: Sequence[Slice]) -> float:
    return float(sum(prefixes[i][end] - prefixes[i][start] for i, start, end, _ in slices))
