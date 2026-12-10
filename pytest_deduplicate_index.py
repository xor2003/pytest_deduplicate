"""Exact interned arc sets with an inverted index; no similarity heuristics.

PYTEST_DONT_REWRITE
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pytest_deduplicate import TestCoverage


import dis
import inspect
from types import CodeType


def collect_test_lines(item: pytest.Item, excluded: dict[str, set[int]], normalize_path: Callable[[str], str]) -> None:
    """Include nested code objects such as comprehensions in test-body exclusions."""
    obj = getattr(item, "obj", None)
    code = getattr(inspect.unwrap(obj), "__code__", None) if callable(obj) else None
    pending = [code] if code else []
    while pending:
        code = pending.pop()
        lines = excluded.setdefault(normalize_path(code.co_filename), set())
        lines.update(line for _, line in dis.findlinestarts(code) if line is not None)
        pending.extend(constant for constant in code.co_consts if isinstance(constant, CodeType))


class ArcIndex:
    def __init__(self, coverages: Iterable[TestCoverage]) -> None:
        identities: dict[tuple[str, int, int], int] = {}
        self.rows: list[frozenset[int]] = []
        self.postings: dict[int, set[int]] = {}
        for index, coverage in enumerate(coverages):
            row = set()
            for file, arcs in coverage.file_arcs.items():
                for arc in arcs:
                    identity = (file, *arc)
                    code = identities.setdefault(identity, len(identities))
                    row.add(code)
                    self.postings.setdefault(code, set()).add(index)
            self.rows.append(frozenset(row))

    def containment_pairs(self) -> Iterator[tuple[int, int]]:
        for left, row in enumerate(self.rows):
            if not row:
                continue
            candidates = min((self.postings[arc] for arc in row), key=len)
            for right in sorted(candidates):
                if left != right and row <= self.rows[right]:
                    yield left, right

    def overlapping_smaller(self, index: int) -> list[int]:
        row = self.rows[index]
        candidates = set()
        for arc in row:
            candidates.update(self.postings[arc])
        return sorted(i for i in candidates if i > index and len(self.rows[i]) < len(row))
