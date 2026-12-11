"""
baseline.py — Exact pure-Python reference oracle.

This is deliberately the "old interpreted script" shape: for every query
it scans the ENTIRE active crack table and evaluates the squared distance
with Python arbitrary-precision integers (no overflow, no rounding).  It is
the single source of truth that the native engine and every input layout
are checked against.

The aggregation rule is part of the contract:
    count      = number of active points with d2 <= radius^2 (boundary included)
    max_sev    = greatest severity among hits, 0 when the set is empty
    min_id     = smallest crack id among hits whose severity == max_sev,
                 0 when the set is empty
"""

from __future__ import annotations

from typing import Sequence

from .scenario import Crack  # noqa: F401  (type used by callers)


def active_cracks(points: Sequence["Crack"], version: int):
    """Return the cracks active at scan ``version`` (newest-first event law)."""
    return [
        p for p in points
        if p.born <= version and (p.hidden_at == 0 or p.hidden_at > version)
    ]


def baseline_query_one(points: Sequence["Crack"],
                       query: tuple[int, int, int, int]):
    cx, cy, cz, radius = query
    r2 = radius * radius
    count = 0
    best_sev = 0
    best_id = 0
    for p in points:
        dx = p.x - cx
        dy = p.y - cy
        dz = p.z - cz
        if dx * dx + dy * dy + dz * dz <= r2:
            count += 1
            if p.sev > best_sev:
                best_sev = p.sev
                best_id = p.id
            elif p.sev == best_sev and p.id < best_id:
                best_id = p.id
    return count, best_sev, best_id


def baseline_batch(points: Sequence["Crack"],
                   queries: Sequence[tuple[int, int, int, int]]):
    """Full-table-scan batch; returns one result tuple per query, in order."""
    return [baseline_query_one(points, q) for q in queries]


def results_equal(actual: Sequence[tuple[int, int, int]],
                  expected: Sequence[tuple[int, int, int]]) -> bool:
    return list(actual) == list(expected)
