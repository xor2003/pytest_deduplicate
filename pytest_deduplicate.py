#!/usr/bin/env python
"""Report observed test coverage overlap with optional stability and mutation checks.

PYTEST_DONT_REWRITE
"""
from __future__ import annotations

import argparse
import ast
import inspect
import json
import logging
import os
import sys
import textwrap
import time
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, cast

import pytest
from coverage import Coverage
from coverage.exceptions import ConfigError, CoverageException

from pytest_deduplicate_index import collect_test_lines

Arc = tuple[int, int]
Location = tuple[str, Optional[int], str]


@dataclass
class TestCoverage:
    """
    A class that represents the test coverage of a set of files.

    Attributes:
        tests_locations: A list of Location objects that indicate where the tests are located.
        file_arcs: A dictionary that maps filenames to sets of Arc objects that represent the executed arcs in each file.

    >>> loc1 = Location(("test1.py", 10, "test1")) # A Location object with filename, start line and function name
    >>> loc2 = Location(("test2.py", 20, "test2"))
    >>> arc1 = Arc((1, 2)) # An Arc object with source and destination line numbers
    >>> arc2 = Arc((2, 3))
    >>> arc3 = Arc((3, 4))
    >>> arc4 = Arc((4, 5))
    >>> tc1 = TestCoverage([loc1], {"file1.py": {arc1, arc2}, "file2.py": {arc3}})
    >>> tc2 = TestCoverage([loc2], {"file1.py": {arc2, arc4}, "file3.py": {arc4}})
    >>> len(tc1) # The number of arcs in the test coverage
    3
    >>> TestCoverage.union(tc1, tc2) # The union of two test coverages
    TestCoverage(tests_locations=[], file_arcs={'file1.py': {(2, 3), (4, 5), (1, 2)}, 'file2.py': {(3, 4)}, 'file3.py': {(4, 5)}})
    >>> tc1.issubset(tc2) # Check if one test coverage is a subset of another
    False
    >>> tc1 & tc2 # The intersection of two test coverages
    TestCoverage(tests_locations=[], file_arcs={'file1.py': {(2, 3)}})
    >>> bool(tc1 & tc2)
    True
    >>> tc1 - tc2 # The difference of two test coverages
    TestCoverage(tests_locations=[], file_arcs={'file1.py': {(1, 2)}, 'file2.py': {(3, 4)}})
    >>> bool(tc1 - tc2)
    True
    """

    tests_locations: list[Location]
    file_arcs: dict[str, set[Arc]]

    def __len__(self) -> int:
        """
        Return the number of arcs in the test coverage.

        >>> tc = TestCoverage([], {"file1.py": {Arc((1, 2)), Arc((2, 3))}, "file2.py": {Arc((3, 4))}})
        >>> len(tc)
        3
        """
        return sum(map(len, self.file_arcs.values()))

    @staticmethod
    def union(*obj_list: TestCoverage) -> TestCoverage:
        """
        Return a new TestCoverage object that is the union of the given objects.

        >>> tc1 = TestCoverage([], {"file1.py": {Arc((1, 2)), Arc((2, 3))}, "file2.py": {Arc((3, 4))}})
        >>> tc2 = TestCoverage([], {"file1.py": {Arc((2, 3)), Arc((4, 5))}, "file3.py": {Arc((5, 6))}})
        >>> tc3 = TestCoverage([], {"file4.py": {Arc((6, 7))}})
        >>> tc_union = TestCoverage.union(tc1, tc2, tc3)
        >>> tc_union.file_arcs == {"file1.py": {Arc((1, 2)), Arc((2, 3)), Arc((4, 5))}, "file2.py": {Arc((3, 4))}, "file3.py": {Arc((5, 6))}, "file4.py": {Arc((6, 7))}}
        True
        """
        return TestCoverage([], union_arcs(obj.file_arcs for obj in obj_list))

    def issubset(self, other: TestCoverage) -> bool:
        """
        Check if this test coverage is a subset of another test coverage.

        >>> tc1 = TestCoverage([], {"file1.py": {Arc((1, 2)), Arc((2, 3))}, "file2.py": {Arc((3, 4))}})
        >>> tc2 = TestCoverage([], {"file1.py": {Arc((1, 2)), Arc((2, 3)), Arc((4, 5))}, "file2.py": {Arc((3, 4))}, "file3.py": {Arc((5, 6))}})
        >>> tc1.issubset(tc2)
        True
        >>> tc2.issubset(tc1)
        False
        >>> tc2.issubset(tc2)
        True
        >>> tc3 = TestCoverage([], {"file1.py": {Arc((1, 2)), Arc((2, 3))}, "file2.py": {Arc((3, 4))}, "file5.py": {Arc((6, 7))}})
        >>> tc3.issubset(tc2)
        False
        >>> tc4 = TestCoverage([], {})
        >>> tc4.issubset(tc2)
        True
        >>> tc2.issubset(tc4)
        False
        >>> tc4.issubset(tc4)
        True
        """
        return all(file_set.issubset(other.file_arcs.get(filename, set()))
                   for filename, file_set in self.file_arcs.items())

    def __and__(self, other: TestCoverage) -> TestCoverage:
        """
        Return a new TestCoverage object that is the intersection of this and another test coverage.

        >>> tc1 = TestCoverage([], {"file1.py": {Arc((1, 2)), Arc((2, 3))}, "file2.py": {Arc((3, 4))}, "file4.py": {Arc((3, 4))}})
        >>> tc2 = TestCoverage([], {"file1.py": {Arc((2, 3)), Arc((4, 5))}, "file3.py": {Arc((5, 6))}, "file4.py": {Arc((1, 2))}})
        >>> tc_and = tc1 & tc2
        >>> tc_and.file_arcs
        {'file1.py': {(2, 3)}}
        >>> bool(tc_and)
        True
        >>> bool(TestCoverage([], {}))
        False
        """
        result_dict = {filename: and_
                       for filename, file_set in self.file_arcs.items()
                       if filename in other.file_arcs and (and_ := file_set & other.file_arcs[filename])}
        return TestCoverage([], result_dict)

    def __sub__(self, other: TestCoverage) -> TestCoverage:
        """
        Return a new TestCoverage object that is the difference of this and another test coverage.

        >>> tc1 = TestCoverage([], {"file1.py": {Arc((1, 2)), Arc((2, 3))}, "file2.py": {Arc((3, 4))}})
        >>> tc2 = TestCoverage([], {"file1.py": {Arc((2, 3)), Arc((4, 5))}, "file3.py": {Arc((5, 6))}})
        >>> tc_sub = tc1 - tc2
        >>> tc_sub.file_arcs == {"file1.py": {Arc((1, 2))}, "file2.py": {Arc((3, 4))}}
        True
        """
        result_dict = {filename: sub
                       for filename, file_set in self.file_arcs.items()
                       if (sub := file_set - other.file_arcs.get(filename, set()))}
        return TestCoverage([], result_dict)


def coverage_signature(file_arcs: dict[str, set[tuple[int, int]]]) -> tuple[tuple[str, tuple[tuple[int, int], ...]], ...]:
    """An exact, order-independent key including file identity and executed arcs."""
    return tuple(sorted((filename, tuple(sorted(arcs)))
                        for filename, arcs in file_arcs.items() if arcs))


def function_id(item: pytest.Item) -> str:
    if isinstance(item, pytest.Function) and hasattr(item, "callspec") and item.originalname and item.parent:
        return item.parent.nodeid + "::" + item.originalname
    return item.nodeid


def literal_fixture_marker(owner: object, args: tuple[object, ...]) -> tuple[str, int, ast.Call] | None:
    """Locate a literal decorator before recommending a source edit."""
    obj = getattr(owner, "obj", None)
    if not (inspect.isfunction(obj) or inspect.ismethod(obj) or inspect.isclass(obj)):
        return None
    try:
        lines, start = inspect.getsourcelines(inspect.unwrap(obj))
        definition = ast.parse(textwrap.dedent("".join(lines))).body[0]
    except (OSError, TypeError, SyntaxError, IndexError):
        return None
    for decorator in getattr(definition, "decorator_list", []):
        if (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr == "usefixtures" and not decorator.keywords
                and all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) for arg in decorator.args)
                and tuple(arg.value for arg in decorator.args if isinstance(arg, ast.Constant)) == args):
            return str(inspect.getsourcefile(obj)), start, decorator
    return None


def union_arcs(mappings: Iterable[dict[str, set[tuple[int, int]]]]) -> dict[str, set[tuple[int, int]]]:
    combined: dict[str, set[Arc]] = {}
    for mapping in mappings:
        for path, arcs in mapping.items():
            combined.setdefault(path, set()).update(arcs)
    return combined


class FindDuplicateCoverage:
    def __init__(self, source: Sequence[str]=(), omit: Sequence[str]=(), collector: str="contexts", selected: list[str] | None=None, order: list[str] | None=None, coverage_phase: str="test") -> None:
        self.coverage_phase = coverage_phase
        self.phase_contexts: dict[str, str] = {}
        self.groups: dict[tuple[tuple[str, tuple[Arc, ...]], ...], TestCoverage] = {}
        self.observations: list[dict[str, Any]] = []
        self.test_lines: dict[str, set[int]] = {}
        self.reports: list[pytest.TestReport] = []
        self.errors: list[str] = []
        self.location: Location | None = None
        self.nodeid = ""
        self.source = [Path(path).resolve() for path in source]
        self._source_path_cache: dict[str, Path | None] = {}
        self.collector = collector
        self.selected = selected
        self.order = order
        self.running = False
        self.removable_statements: dict[tuple[str, int], dict[str, Any]] = {}
        self.fixture_consumers: set[pytest.FixtureDef[Any]] = set()
        self.selection: dict[str, Any] = {}
        self.fixture_setups: set[pytest.FixtureDef[Any]] = set()
        self.fixture_findings: list[dict[str, Any]] = []
        self.seen_nodeids: set[str] = set()
        self.coverage = Coverage(branch=True, data_file=None)
        # sysmon (the Python 3.14 default) cannot switch test contexts and
        # does not provide the same complete arcs as the tracing cores.
        try:
            self.coverage.set_option("run:core", "ctrace")
        except ConfigError:
            # coverage < 7.9 has no public core option and defaults to ctrace.
            if os.environ.get("COVERAGE_CORE") == "sysmon":
                raise pytest.UsageError("Remove COVERAGE_CORE=sysmon: full per-test arcs require a tracing core")
        configured_omit = cast(list[str], self.coverage.get_option("run:omit") or [])
        self.coverage.set_option("run:omit", [*configured_omit, *omit,
                                 str(Path(__file__).with_name('pytest_deduplicate*.py'))])
        if self.source:
            self.coverage.set_option("run:source", sorted({str(p if p.is_dir() else p.parent)
                                                          for p in self.source}))
        # Context labels belong to this collector, not application configuration.
        self.coverage.set_option("run:context", "")
        self.coverage.set_option("run:dynamic_context", None)
        self.coverage.set_option("run:relative_files", False)

    def pytest_configure(self, config: pytest.Config) -> None:
        if getattr(config.option, "numprocesses", 0) or getattr(config.option, "dist", "no") != "no":
            raise pytest.UsageError("pytest_deduplicate requires a serial run; distributed workers are not aggregated")
        if getattr(config.option, "cov_source", None) and not getattr(config.option, "no_cov", False):
            raise pytest.UsageError("Use pytest_deduplicate without --cov; simultaneous collectors are unsupported")

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item], config: pytest.Config) -> None:
        # Exclude all collected test bodies, including those deselected by a check.
        self.selection = {"paths": list(config.args), "keyword": config.option.keyword,
                          "marker": config.option.markexpr, "scope": "collected items"}
        seen_marks = set()
        inspected = set()
        for item in items:
            identity = function_id(item)
            if identity not in inspected and isinstance(item, pytest.Function):
                inspected.add(identity)
                try:
                    lines, start = inspect.getsourcelines(inspect.unwrap(item.obj))
                    definition = ast.parse(textwrap.dedent("".join(lines))).body[0]
                except (TypeError, OSError, SyntaxError, IndexError):
                    definition = None
                if isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for previous, statement in zip(definition.body, definition.body[1:]):
                        if isinstance(previous, (ast.Return, ast.Raise)) and isinstance(statement, ast.Pass):
                            self.removable_statements[(identity, statement.lineno)] = {
                                "kind": "unreachable_pass", "nodeid": identity,
                                "file": item.location[0], "line": start + statement.lineno - 1,
                                "delete": "Delete the unreachable pass statement."}
            info = getattr(item, "_fixtureinfo", None)
            if info:
                for name in info.names_closure:
                    definitions = info.name2fixturedefs.get(name)
                    if definitions:
                        self.fixture_consumers.add(definitions[-1])
            for owner, mark in item.iter_markers_with_node("usefixtures"):
                if id(mark) in seen_marks:
                    continue
                seen_marks.add(id(mark))
                names = set()
                for position, name in enumerate(mark.args, 1):
                    if isinstance(name, str) and name in names:
                        entry = dict(kind="duplicate_usefixtures_request", name=name,
                                     nodeid=owner.nodeid or str(config.rootpath), argument=position)
                        source = literal_fixture_marker(owner, mark.args)
                        if source:
                            path, start, decorator = source
                            entry.update(file=report_path(path), line=start + decorator.args[position-1].lineno - 1,
                                         delete=f"Delete argument {position} ({name!r}) from "
                                                f"usefixtures{mark.args!r}. Keep its first occurrence.")
                        self.fixture_findings.append(entry)
                    names.add(name)
            collect_test_lines(item, self.test_lines, os.path.abspath)
        if self.selected is not None:
            wanted = set(self.selected)
            deselected = [item for item in items if function_id(item) not in wanted]
            items[:] = [item for item in items if function_id(item) in wanted]
            config.hook.pytest_deselected(items=deselected)
            missing = wanted - {function_id(item) for item in items}
            if missing:
                raise pytest.UsageError("Check could not collect: " + ", ".join(sorted(missing)))
        if self.order:
            ranks = {nodeid: i for i, nodeid in enumerate(self.order)}
            items.sort(key=lambda item: ranks.get(function_id(item), len(ranks)))

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None, Any, None]:
        if item.nodeid in self.seen_nodeids:
            raise pytest.UsageError("Repeated node IDs/retry plugins are unsupported: " + item.nodeid)
        self.seen_nodeids.add(item.nodeid)
        file, line, _ = item.location
        self.nodeid = item.nodeid
        self.location = (file, line, item.nodeid.split("::", 1)[-1])
        self.reports = []
        self.phase_contexts = {}
        self.active_phase: str | None = None
        started = False
        try:
            if self.collector != "off":
                if self.collector == "restart":
                    self.coverage.erase()
                if not self.running:
                    self.coverage.start()
                    self.running = True
                if self.collector == "contexts":
                    self.coverage.switch_context(item.nodeid)
                started = True
        except Exception as exc:
            self.errors.append(str(exc))
            logging.exception("Unable to start coverage")
        try:
            yield
        finally:
            phases = {r.when: {"outcome": r.outcome, "duration": r.duration,
                              "xfail": hasattr(r, "wasxfail")} for r in self.reports}
            passed = (set(phases) == {"setup", "call", "teardown"}
                      and all(p["outcome"] == "passed" and not p["xfail"] for p in phases.values()))
            observation: dict[str, Any] = {"nodeid": item.nodeid, "function_id": function_id(item),
                           "location": {"file": file, "line": (line + 1) if line is not None else 1},
                           "phases": phases, "eligible": passed,
                           "duration": sum(r.duration for r in self.reports), "file_arcs": {}}
            try:
                if started:
                    if self.collector == "restart":
                        self.coverage.stop()
                        self.running = False
                    observation['phase_file_arcs'] = {
                        phase: self.collect_coverage(False, self.phase_contexts.get(phase, '__unmeasured__'))
                        for phase in ('setup', 'call', 'teardown')}
                    phases = observation['phase_file_arcs']
                    direct = phases['call']
                    fixture_setup = False
                    for phase in ('setup', 'call'):
                        context = self.phase_contexts.get(phase + '_fixture')
                        if context:
                            captured = self.collect_coverage(False, context)
                            fixture_setup |= bool(captured)
                            phases[phase] = union_arcs([phases[phase], captured])
                    teardown = self.collect_coverage(False, self.phase_contexts["fixture_finalizer"]) if "fixture_finalizer" in self.phase_contexts else {}
                    phases["teardown"] = union_arcs([phases["teardown"], teardown])
                    observation['coverage_origin'] = {
                        'fixture_setup': fixture_setup, 'teardown': bool(teardown), 'test_call': bool(direct)}
                    observation['fixture_only'] = passed and (fixture_setup or bool(teardown)) and not direct
                    if self.coverage_phase == 'test':
                        observation['file_arcs'] = direct
                    elif self.coverage_phase == 'call':
                        observation['file_arcs'] = observation['phase_file_arcs']['call']
                    else:
                        observation["file_arcs"] = self.collect_coverage(passed)
            except Exception as exc:
                self.errors.append(str(exc))
                logging.exception("Unable to process coverage")
                observation["eligible"] = False
            finally:
                if started and self.collector == "contexts":
                    self.coverage.switch_context("")
                self.observations.append(observation)
                self.location = None

    def phase_context(self, phase: str) -> None:
        if self.running:
            # JSON encoding avoids collisions with arbitrary parameterized node IDs.
            context = json.dumps([self.nodeid, phase], separators=(',', ':'))
            self.active_phase = phase
            self.phase_contexts[phase] = context
            self.coverage.switch_context(context)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> Generator[None, Any, None]:
        self.phase_context('setup')
        yield
        if self.running:
            self.coverage.switch_context(self.nodeid)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_call(self, item: pytest.Item) -> Generator[None, Any, None]:
        self.phase_context('call')
        yield
        if self.running:
            self.coverage.switch_context(self.nodeid)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None, Any, None]:
        self.phase_context('teardown')
        yield
        if self.running:
            self.coverage.switch_context(self.nodeid)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef: pytest.FixtureDef[Any]) -> Generator[None, Any, None]:
        self.fixture_setups.add(fixturedef)
        previous = getattr(self, "active_phase", None)
        if not self.running or previous not in ("call", "setup", "call_fixture", "setup_fixture"):
            yield
            return
        initial = len(fixturedef._finalizers)
        fixture_phase = previous if previous.endswith("_fixture") else previous + "_fixture"
        self.phase_context(fixture_phase)
        try:
            yield
        finally:
            for index in range(initial, len(fixturedef._finalizers)):
                fixturedef._finalizers[index] = self.tracked_finalizer(fixturedef._finalizers[index])
            self.phase_context(previous)

    def tracked_finalizer(self, callback: Callable[[], object]) -> Callable[[], object]:
        def finalize() -> object:
            previous = self.active_phase
            if not self.running or previous != "teardown":
                return callback()
            self.phase_context("fixture_finalizer")
            try:
                return callback()
            finally:
                self.phase_context(previous)
        return finalize

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        root = session.config.rootpath
        manager = session._fixturemanager
        enumerate_defs = getattr(manager, "_get_all_fixture_defs", None)
        fixtures: Iterable[pytest.FixtureDef[Any]]
        if enumerate_defs is None:
            legacy_defs = getattr(manager, "_arg2fixturedefs")
            fixtures = (fixture for definitions in legacy_defs.values() for fixture in definitions)
        else:
            fixtures = enumerate_defs()
        for fixture in fixtures:
            located = getattr(fixture, "_has_location", None)
            if not (fixture.has_location if located is None else located):
                continue
            func = inspect.unwrap(fixture.func)
            code = getattr(func, "__code__", None)
            if code is None:
                continue
            path = Path(code.co_filename).resolve()
            if root not in path.parents:
                continue
            if fixture not in self.fixture_setups:
                kind = ("unused_in_run" if fixture in self.fixture_consumers
                        else "no_observed_consumer")
            elif fixture.params is None and len(fixture.argnames) == 1:
                try:
                    node = ast.parse(textwrap.dedent(inspect.getsource(func))).body[0]
                except (OSError, SyntaxError, TypeError):
                    continue
                if not isinstance(node, ast.FunctionDef):
                    continue
                body = node.body[1:] if ast.get_docstring(node) is not None else node.body
                if not (len(body) == 1 and isinstance(body[0], ast.Return)
                        and isinstance(body[0].value, ast.Name)
                        and body[0].value.id == fixture.argnames[0]):
                    continue
                kind = "forwarding_fixture"
            else:
                continue
            self.fixture_findings.append(dict(kind=kind, name=fixture.argname,
                                              file=str(path.relative_to(root)),
                                              line=code.co_firstlineno))
        self.close()

    def close(self) -> None:
        if self.running:
            self.coverage.stop()
            self.running = False

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo[Any]) -> Generator[None, Any, None]:
        outcome = yield
        self.reports.append(outcome.get_result())

    def collect_coverage(self, eligible: bool=True, context: str | None=None) -> dict[str, set[tuple[int, int]]]:
        import re
        data = self.coverage.get_data()
        if context is not None:
            data.set_query_context(context)
        elif self.collector == "contexts":
            data.set_query_contexts(['^' + re.escape(c) + '$'
                                    for c in [self.nodeid, *self.phase_contexts.values()]])
        file_arcs = {}
        try:
            for filename in sorted(data.measured_files()):
                if self.source_path(filename) is None:
                    continue
                excluded = self.test_lines.get(os.path.abspath(filename), set())
                arcs = {arc for arc in data.arcs(filename) or []
                        if not any(abs(line) in excluded for line in arc)}
                if arcs:
                    file_arcs[filename] = arcs
        finally:
            data.set_query_contexts(None)
        if eligible and file_arcs and self.location is not None:
            signature = coverage_signature(file_arcs)
            if signature in self.groups:
                self.groups[signature].tests_locations.append(self.location)
            else:
                self.groups[signature] = TestCoverage([self.location], file_arcs)
        return file_arcs

    def source_path(self, filename: str) -> Path | None:
        """Resolve measured filenames once within this fixed-scope collection."""
        if filename not in self._source_path_cache:
            path = Path(filename).resolve()
            self._source_path_cache[filename] = (
                path if not self.source or any(path == root or root in path.parents for root in self.source)
                else None
            )
        return self._source_path_cache[filename]


def find_fully_overlapped_sets(list_of_sets: list[TestCoverage]) -> list[tuple[TestCoverage, list[TestCoverage]]]:
    """Returns a list of sets that are fully overlapped by multiple sets."""
    sorted_sets = sorted((cov for cov in list_of_sets if cov), key=len, reverse=True)
    from pytest_deduplicate_index import ArcIndex
    inverted = ArcIndex(sorted_sets)
    fully_overlapped_sets = []
    for index, big_set in enumerate(sorted_sets):
        # Only genuinely smaller observations belong in this report.
        candidates = [sorted_sets[i] for i in inverted.overlapping_smaller(index)]
        remaining = big_set
        small_sets = []
        for candidate in candidates:
            if not remaining:
                break
            if remaining & candidate:
                remaining = remaining - candidate
                small_sets.append(candidate)
        if not remaining:
            fully_overlapped_sets.append((big_set, small_sets))
    return fully_overlapped_sets


def report_path(path: str | Path) -> str:
    path = Path(path).resolve()
    try:
        return os.path.relpath(path, Path.cwd().resolve())
    except ValueError:
        # Windows has no relative path between different drives.
        return str(path)


def serialize_arcs(file_arcs: dict[str, set[tuple[int, int]]], path_cache: dict[str, str] | None=None) -> dict[str, list[list[int]]]:
    if path_cache is None:
        path_cache = {}
    serialized = {}
    for path, arcs in sorted(file_arcs.items()):
        if arcs:
            if path not in path_cache:
                path_cache[path] = report_path(path)
            serialized[path_cache[path]] = [list(arc) for arc in sorted(arcs)]
    return serialized


def build_report(plugin: FindDuplicateCoverage, exit_code: int, elapsed: float, *, live: bool=False) -> dict[str, Any]:
    path_cache: dict[str, str] = {}
    tests = []
    groups: dict[tuple[tuple[str, tuple[Arc, ...]], ...], list[dict[str, Any]]] = {}
    functions: dict[str, list[dict[str, Any]]] = {}
    for case in plugin.observations:
        functions.setdefault(case.get("function_id", case["nodeid"]), []).append(case)
    for identity, cases in functions.items():
        observation: dict[str, Any] = cases[0]
        parametrized = len(cases) > 1 or identity != observation["nodeid"]
        if parametrized:
            phases = {}
            for phase in ("setup", "call", "teardown"):
                records = [case["phases"][phase] for case in cases if phase in case["phases"]]
                if records:
                    outcomes = {r["outcome"] for r in records}
                    phases[phase] = {"outcome": next((v for v in ("failed", "skipped") if v in outcomes), "passed"),
                                     "duration": sum(r["duration"] for r in records),
                                     "xfail": any(r["xfail"] for r in records)}
            observation = dict(observation, nodeid=identity, phases=phases,
                               eligible=all(c["eligible"] for c in cases),
                               duration=sum(c["duration"] for c in cases),
                               file_arcs=union_arcs(c["file_arcs"] for c in cases),
                               fixture_only=all(c.get("fixture_only") for c in cases))
            observation["comparison_complete"] = observation["eligible"]
            if "coverage_origin" in observation:
                observation["coverage_origin"] = {k: any(c["coverage_origin"][k] for c in cases if "coverage_origin" in c)
                                                  for k in observation["coverage_origin"]}
            observation["cases"] = [dict(c, file_arcs=serialize_arcs(c["file_arcs"], path_cache),
                                         phase_file_arcs={k: serialize_arcs(v, path_cache) if v is not None else None
                                                          for k, v in c.get("phase_file_arcs", {}).items()}) for c in cases]
            observation["phase_file_arcs"] = {
                k: union_arcs(c["phase_file_arcs"][k] for c in cases)
                if all(c.get("phase_file_arcs", {}).get(k) is not None for c in cases) else None
                for k in phases}
        test: dict[str, Any] = dict(observation, file_arcs=serialize_arcs(observation["file_arcs"], path_cache))
        if 'phase_file_arcs' in observation:
            test['phase_file_arcs'] = {phase: serialize_arcs(arcs, path_cache) if arcs is not None else None
                                       for phase, arcs in observation['phase_file_arcs'].items()}
        test["arc_count"] = sum(map(len, test["file_arcs"].values()))
        tests.append(test)
        if observation["eligible"] and observation["file_arcs"]:
            key = coverage_signature(observation["file_arcs"])
            groups.setdefault(key, []).append(observation)
    representatives = [CoverageGroup(members) for members in groups.values()]
    findings = []

    def finding(kind: str, left: TestCoverage, right: TestCoverage, left_tests: list[str], right_tests: list[str]) -> None:
        shared = left & right
        findings.append({"kind": kind, "tests": left_tests, "other_tests": right_tests,
                         "shared": serialize_arcs(shared.file_arcs, path_cache),
                         "unique": serialize_arcs((left - right).file_arcs, path_cache),
                         "other_unique": serialize_arcs((right - left).file_arcs, path_cache),
                         "shared_arc_count": len(shared), "unique_arc_count": len(left - right),
                         "other_unique_arc_count": len(right - left)})

    for group in representatives:
        if len(group.ids) > 1:
            finding("identical", group.coverage, group.coverage, group.ids, [])
    from pytest_deduplicate_index import ArcIndex
    inverted = ArcIndex([group.coverage for group in representatives])
    for left_index, right_index in inverted.containment_pairs():
        left, right = representatives[left_index], representatives[right_index]
        finding("contained", left.coverage, right.coverage, left.ids, right.ids)
    by_identity = {id(group.coverage): group for group in representatives}
    for big, small in find_fully_overlapped_sets([group.coverage for group in representatives]):
        finding("combined", big, TestCoverage.union(*small), by_identity[id(big)].ids,
                [by_identity[id(cov)].ids[0] for cov in small])
    report: dict[str, Any] = {"schema_version": 1, "root": os.getcwd(), "collector": plugin.collector,
            "pytest_exit_code": int(exit_code), "elapsed": elapsed, "errors": plugin.errors,
            "scope": {"coverage_phase": plugin.coverage_phase, "source": [report_path(p) for p in plugin.source],
                      "omit": plugin.coverage.get_option("run:omit")},
            "warning": "Coverage overlap candidates only; matching coverage does not prove equivalent assertions.",
            "tests": tests, "findings": findings}
    if live:
        report.update(fixture_findings=plugin.fixture_findings, fixture_selection=plugin.selection,
                      removable_statements=list(plugin.removable_statements.values()))
    return report


class CoverageGroup:
    def __init__(self, observations: list[dict[str, Any]]) -> None:
        self.ids = [item["nodeid"] for item in observations]
        self.coverage = TestCoverage([], observations[0]["file_arcs"])


def has_proven_removal(report: dict[str, Any]) -> bool:
    return bool(report.get("removable_statements")) or any("delete" in f and f["kind"] == "duplicate_usefixtures_request"
               for f in report.get("fixture_findings", []))


def report_exit_code(report: dict[str, Any]) -> int:
    return report["pytest_exit_code"] or int(bool(report["errors"]) or has_proven_removal(report))


def print_report(report: dict[str, Any]) -> None:
    print(report["warning"])
    for test in report["tests"]:
        if "cases" in test:
            state = "" if test["comparison_complete"] else " (incomplete)"
            print(f"{test['nodeid']}: {len(test['cases'])} cases{state}")
        if test.get("fixture_only"):
            print(f"{test['nodeid']}: fixture-only coverage in measured scope")
    for entry in report.get("removable_statements", []):
        print("{file}:{line}: {nodeid}: {delete}".format(**entry))
    if report.get("fixture_selection"):
        selection = report["fixture_selection"]
        print("Fixture inventory for collected items: " + " ".join(selection["paths"])
              + (f" -k {selection['keyword']}" if selection["keyword"] else "")
              + (f" -m {selection['marker']}" if selection["marker"] else ""))
    for entry in report.get("fixture_findings", []):
        location = entry.get("nodeid") or f"{entry.get('file')}:{entry.get('line')}"
        if "delete" in entry:
            print(f"{entry['file']}:{entry['line']}: {location}: {entry['delete']}")
        else:
            print(f"{location}: {entry['kind']} {entry['name']}")
    tests = {test["nodeid"]: test for test in report["tests"]}
    codes = {"identical": "W001", "combined": "W002", "contained": "W003"}
    for finding in report["findings"]:
        for nodeid in finding["tests"]:
            test = tests[nodeid]
            location = test["location"]
            print(f"{location['file']}:{location['line']}:1: {codes[finding['kind']]} {nodeid}: "
                  f"{finding['kind']} observed coverage; review assertions and inputs "
                  f"({test['duration']:.6f}s, {test['arc_count']} arcs)")
        print("  Assessment: " + finding.get("assessment", {}).get("status", "unchecked"))
        if finding["other_tests"]:
            print("  Compared with: " + ", ".join(finding["other_tests"]))
        print(f"  Shared: {finding['shared_arc_count']} arcs; unique: {finding['unique_arc_count']}; "
              f"other unique: {finding['other_unique_arc_count']}")
        print("  Files: " + ", ".join(sorted(set(finding["shared"]) | set(finding["unique"]) | set(finding["other_unique"]))))
    if "stability" in report:
        for nodeid, result in report["stability"]["tests"].items():
            print(f"Stability: {nodeid}: {result['status']}")
        print(f"Stability: {len(report['stability']['unchecked'])} candidates unchecked (limit)")
    if "mutations" in report:
        result = report["mutations"]
        print(f"Mutation sample: {result.get('status', 'error')}; {len(result['mutants'])} mutants")
        for comparison in result["comparisons"]:
            print("  " + ", ".join(comparison["tests"]) + ": " + comparison["status"])
    if "benchmark" in report:
        result = report["benchmark"]
        print("Collector benchmark medians (seconds): " + json.dumps(result["median_seconds"], sort_keys=True))
        print("Coverage/outcome parity: " + str(result["coverage_and_outcome_parity"]))
    if "checks" in report:
        print("Optional checks: " + report["checks"]["reason"])
    if report["errors"]:
        print("Coverage analysis incomplete: " + "; ".join(report["errors"]), file=sys.stderr)


def parse_args(args: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False,
                                     description="Review observed test coverage overlap")
    parser.add_argument("--deduplicate-help", action="help", help="show analyzer options (pytest retains --help)")
    parser.add_argument("--source", action="append", default=[], metavar="PATH", help="application file/directory; repeatable")
    parser.add_argument("--omit", action="append", default=[], metavar="GLOB", help="exclude measured files; repeatable")
    parser.add_argument("--json", metavar="PATH", help="write JSON report; - writes only JSON to stdout")
    parser.add_argument('--coverage-phase', choices=['test', 'all', 'call'], default=None,
                        help='test excludes fixture setup within calls (live default); call includes it; all includes setup and teardown')
    parser.add_argument("--collector", choices=["restart", "contexts"], default="contexts")
    parser.add_argument("--stability-runs", type=int, default=0, metavar="N")
    parser.add_argument("--mutations", type=int, default=0, metavar="N", help="experimental maximum number of sampled mutants")
    parser.add_argument('--mutation-repeats', type=int, default=2, help='fresh copies per mutant/test (at least 2)')
    parser.add_argument('--mutation-snapshot-mb', type=int, default=256, help='maximum project snapshot size')
    parser.add_argument("--max-candidates", type=int, default=20)
    parser.add_argument("--check-timeout", type=float, default=30)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--benchmark-collectors", type=int, default=0, metavar="N")
    parser.add_argument('--html', metavar='PATH', help='standalone interactive report')
    parser.add_argument('--baseline', metavar='PATH', help='compare with a prior JSON report')
    parser.add_argument('--suppressions', metavar='PATH', help='reviewed findings with reason and evidence hash')
    parser.add_argument('--review-template', metavar='PATH', help='write an unreviewed suppression template')
    parser.add_argument('--import-coverage', metavar='PATH', help='read combined pytest-cov data without running tests')
    parser.add_argument('--outcomes', metavar='PATH', help='coverage-bound companion manifest')
    parser.add_argument("--_request", help=argparse.SUPPRESS)
    options, pytest_args = parser.parse_known_args(args)
    if min(options.stability_runs, options.mutations, options.benchmark_collectors) < 0:
        parser.error("check counts must be nonnegative")
    if options.mutation_repeats < 2 or options.mutation_snapshot_mb < 1:
        parser.error('mutation-repeats must be at least 2; snapshot limit must be positive')
    if options.max_candidates < 1 or not 0 < options.check_timeout < float("inf"):
        parser.error("max-candidates and check-timeout must be positive and finite")
    if bool(options.import_coverage) != bool(options.outcomes):
        parser.error('--import-coverage and --outcomes must be supplied together')
    if options.import_coverage and (options.stability_runs or options.mutations or options.benchmark_collectors or pytest_args):
        parser.error('import accepts analysis options only; rerun checks on a live baseline')
    for path in options.source:
        if not Path(path).exists():
            parser.error("source does not exist: " + path)
    if options.mutations and not options.source:
        parser.error("--mutations requires explicit --source paths")
    if options.mutations and any(not Path(p).resolve().is_relative_to(Path.cwd().resolve()) for p in options.source):
        parser.error("mutation source must be inside the current project directory")
    if options.coverage_phase is None:
        options.coverage_phase = 'all' if options.import_coverage else 'test'
    if options.import_coverage and options.coverage_phase == 'test':
        parser.error("fixture attribution requires a live run")
    return options, pytest_args


def main(args: list[str] | None=None) -> int:
    options, pytest_args = parse_args(sys.argv[1:] if args is None else args)
    selected = order = None
    if options._request:
        request = json.loads(Path(options._request).read_text())
        pytest_args = request["pytest_args"]
        options.source = request["source"]
        options.omit = request["omit"]
        options.collector = request["collector"]
        options.coverage_phase = request.get('coverage_phase', 'all')
        options.json = request["output"]
        selected, order = request.get("selected"), request.get("order")
    started = time.perf_counter()
    plugin = FindDuplicateCoverage(options.source, options.omit, options.collector, selected, order, options.coverage_phase)
    imported = None
    try:
        if options.import_coverage:
            from pytest_deduplicate_import import import_coverage
            try:
                imported = import_coverage(plugin, options.import_coverage, options.outcomes)
                exit_code = 0
            except (OSError, ValueError, KeyError, TypeError, CoverageException) as exc:
                plugin.observations.clear()
                plugin.errors.append('Coverage import failed: ' + str(exc))
                exit_code = 2
        else:
            with redirect_stdout(sys.stderr if options.json == "-" else sys.stdout):
                exit_code = pytest.main(pytest_args, plugins=[plugin])
    finally:
        plugin.close()
    report = build_report(plugin, exit_code, time.perf_counter() - started, live=not options.import_coverage)
    if imported:
        report['import'] = imported
    if not options._request and (options.stability_runs or options.mutations or options.benchmark_collectors):
        from pytest_deduplicate_checks import run_checks
        try:
            run_checks(report, options, pytest_args)
        except (OSError, ValueError) as exc:
            report["errors"].append("Optional check failed: " + str(exc))
    from pytest_deduplicate_review import assess_findings
    assess_findings(report)
    from pytest_deduplicate_artifacts import (
        apply_reviews,
        compare_reports,
        decorate,
        review_template,
        write_html,
    )
    decorate(report)
    try:
        if options.baseline:
            report['comparison'] = compare_reports(report, json.loads(Path(options.baseline).read_text()))
        if options.suppressions:
            apply_reviews(report, json.loads(Path(options.suppressions).read_text()))
        if options.review_template:
            Path(options.review_template).write_text(json.dumps(review_template(report), indent=2) + '\n')
    except (OSError, ValueError, KeyError, TypeError, CoverageException) as exc:
        report['errors'].append('Report review failed: ' + str(exc))
        assess_findings(report)
    report["exit_code"] = report_exit_code(report)
    if options.html:
        write_html(report, options.html)
    if options.json:
        content = json.dumps(report, separators=(',', ':'), sort_keys=True) + "\n"
        if options.json == "-":
            print(content, end="")
        else:
            Path(options.json).write_text(content)
    if options.json != "-" and not options._request:
        print_report(report)
    return int(report["exit_code"])


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--deduplicate-json", metavar="PATH")
    parser.addoption("--deduplicate-html", metavar="PATH")
    parser.addoption("--deduplicate-source", action="append", default=[], metavar="PATH")
    parser.addoption("--deduplicate", action="store_true",
                     help="analyze coverage overlap and fixtures during this pytest run")


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("--deduplicate"):
        config.pluginmanager.register(SessionAnalyzer(config.getoption("--deduplicate-source")), "deduplicate-session")


class SessionAnalyzer(FindDuplicateCoverage):
    def __init__(self, source: Sequence[str]) -> None:
        super().__init__(source=source)
        self.started = time.perf_counter()

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        super().pytest_sessionfinish(session, exitstatus)
        from pytest_deduplicate_review import assess_findings
        report = build_report(self, session.exitstatus, time.perf_counter() - self.started, live=True)
        assess_findings(report)
        session.exitstatus = report["exit_code"] = report_exit_code(report)
        from pytest_deduplicate_artifacts import decorate, write_html
        decorate(report)
        if output := session.config.getoption("--deduplicate-json"):
            Path(output).write_text(json.dumps(report, indent=2) + "\n")
        if output := session.config.getoption("--deduplicate-html"):
            write_html(report, output)
        reporter = session.config.pluginmanager.getplugin("terminalreporter")
        if reporter:
            with redirect_stdout(reporter):
                print_report(report)


if __name__ == "__main__":
    sys.exit(main())
