"""Pure union of observed media intervals, shared by observer and archive."""

from __future__ import annotations


def merge_intervals(intervals: list[list[float]], start: float, end: float) -> list[list[float]]:
    """Never bridge a seek gap; only overlapping observed intervals join."""
    return union_intervals(intervals, [[start, end]])


def union_intervals(first: list[list[float]], second: list[list[float]]) -> list[list[float]]:
    """One bounded sort for two observed sets, without mutating either."""
    result: list[list[float]] = []
    for left, right in sorted([*first, *second]):
        if result and left <= result[-1][1] + 0.001:
            result[-1][1] = max(result[-1][1], right)
        else:
            result.append([left, right])
    return result
