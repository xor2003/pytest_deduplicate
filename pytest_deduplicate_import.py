"""pytest-cov companion outcomes and strict import of a single combined data file.

Load with pytest -p pytest_deduplicate_import --cov=... --cov-branch
--cov-context=test --deduplicate-outcomes outcomes.json. xdist is supported by
collecting worker inventories and validating the final combined coverage file.

PYTEST_DONT_REWRITE
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Generator
from pathlib import Path
from typing import Any, cast

import pytest
from coverage import CoverageData
from coverage.exceptions import CoverageException

from pytest_deduplicate import FindDuplicateCoverage
from pytest_deduplicate_index import collect_test_lines


def digest(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup('deduplicate evidence')
    group.addoption('--deduplicate-outcomes', help='write coverage-bound outcome manifest')
    group.addoption('--deduplicate-coverage-file', default='.coverage', help='final combined pytest-cov data file')


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config, parser: pytest.Parser, args: list[str]) -> Generator[None, Any, None]:
    # Wrap pytest-cov's startup, before it constructs Coverage on master/workers.
    # Explicit contexts need the tracing core on Python 3.14 as well.
    if getattr(early_config.known_args_namespace, 'deduplicate_outcomes', None):
        previous = os.environ.get('COVERAGE_CORE')
        os.environ['COVERAGE_CORE'] = 'ctrace'
        def restore_core() -> None:
            if previous is None:
                os.environ.pop('COVERAGE_CORE', None)
            else:
                os.environ['COVERAGE_CORE'] = previous
        early_config.add_cleanup(restore_core)
    yield


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption('deduplicate_outcomes'):
        config.pluginmanager.register(OutcomeManifest(config), 'deduplicate-outcomes-recorder')


class OutcomeManifest:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.expected: set[str] = set()
        self.excluded: dict[str, set[int]] = {}
        self.tests: dict[str, dict[str, Any]] = {}
        self.errors: list[str] = []
        self.core: str | None = None
        self.worker_cores: list[str | None] = []

    @pytest.hookimpl(trylast=True)
    def pytest_sessionstart(self, session: pytest.Session) -> None:
        plugin = self.config.pluginmanager.get_plugin('_cov')
        try:
            if plugin is None:
                return
            self.core = dict(plugin.cov_controller.cov.sys_info()).get('core')
        except AttributeError:
            pass

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        for item in items:
            self.expected.add(item.nodeid)
            collect_test_lines(item, self.excluded, lambda path: str(Path(path).resolve()))

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node: Any, ids: list[str]) -> None:
        current = set(ids)
        if self.expected and self.expected != current:
            self.errors.append('workers collected different test inventories')
        self.expected = current

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: object) -> None:
        if error:
            self.errors.append('worker did not finish normally')
        self.worker_cores.append(node.workeroutput.get('deduplicate_core'))
        if 'deduplicate_excluded' not in node.workeroutput:
            self.errors.append('worker did not provide test-body exclusions')
        for path, lines in node.workeroutput.get('deduplicate_excluded', {}).items():
            self.excluded.setdefault(path, set()).update(lines)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo[Any]) -> Generator[None, Any, None]:
        outcome = yield
        if isinstance(item, pytest.Function) and hasattr(item, "callspec") and item.originalname and item.parent:
            outcome.get_result().deduplicate_function_id = item.parent.nodeid + "::" + item.originalname

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        file, line, _ = cast("tuple[str, int | None, str]", report.location)
        test = self.tests.setdefault(report.nodeid, {'nodeid': report.nodeid,
            'location': {'file': file, 'line': (line or 0) + 1}, 'phases': {}})
        if hasattr(report, "deduplicate_function_id"):
            test["function_id"] = report.deduplicate_function_id
        if report.when in test['phases']:
            self.errors.append('repeated test phase: ' + report.nodeid)
        test['phases'][report.when] = {'outcome': report.outcome, 'duration': report.duration,
                                     'xfail': hasattr(report, 'wasxfail')}

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        excluded = {p: sorted(lines) for p, lines in self.excluded.items()}
        if hasattr(self.config, 'workerinput'):
            getattr(self.config, 'workeroutput')['deduplicate_excluded'] = excluded
            getattr(self.config, 'workeroutput')['deduplicate_core'] = self.core
            return
        target = Path(self.config.getoption('deduplicate_coverage_file')).resolve()
        result: dict[str, Any] = {'schema_version': 1, 'root': str(Path.cwd().resolve()),
                  'pytest_exit_code': int(exitstatus), 'expected': sorted(self.expected),
                  'tests': list(self.tests.values()), 'excluded_test_lines': excluded,
                  'coverage_file': str(target), 'errors': self.errors,
                  'coverage_cores': [self.core, *self.worker_cores]}
        try:
            if (not self.config.getoption('cov_source', default=None)
                    or self.config.getoption('no_cov', default=False)
                    or self.config.getoption('cov_append', default=False)):
                raise ValueError('an active fresh non-append pytest-cov run is required')
            if any(core not in ('CTracer', 'PyTracer') for core in result['coverage_cores']):
                raise ValueError('full context arcs require a tracing core on every worker')
            cov_plugin = self.config.pluginmanager.get_plugin('_cov')
            if cov_plugin is None:
                raise ValueError("missing pytest-cov plugin")
            live_data_file = cov_plugin.cov_controller.cov.get_option('run:data_file')
            if Path(live_data_file).resolve() != target:
                raise ValueError('manifest must reference the active combined coverage data file')
            if self.config.getoption('cov_context', default=None) != 'test':
                raise ValueError('pytest-cov --cov-context=test is required')
            if not target.is_file():
                raise ValueError('combined coverage file is missing')
            data = CoverageData(basename=str(target))
            data.read()
            if not data.has_arcs():
                raise ValueError('--cov-branch is required')
            result['coverage_sha256'] = digest(target)
            paths = set(data.measured_files()) | set(excluded)
            result['source_sha256'] = {str(Path(p).resolve()): digest(p) for p in sorted(paths)}
        except (OSError, ValueError, AttributeError, CoverageException) as exc:
            self.errors.append(str(exc))
        Path(self.config.getoption('deduplicate_outcomes')).write_text(json.dumps(result, indent=2) + '\n')


def import_coverage(plugin: FindDuplicateCoverage, coverage_file: str | Path, manifest_file: str | Path) -> dict[str, Any]:
    """Reject stale, unbound, failing, partial, repeated, or line-only input."""
    from coverage.files import GlobMatcher, prep_patterns
    manifest = json.loads(Path(manifest_file).read_text())
    if manifest.get('schema_version') != 1 or manifest.get('errors') or manifest.get('pytest_exit_code') != 0:
        raise ValueError('outcome manifest is incomplete or unsuccessful')
    cores = manifest.get('coverage_cores', [])
    if not cores or any(core not in ('CTracer', 'PyTracer') for core in cores):
        raise ValueError('manifest does not verify tracing cores; regenerate coverage with the companion plugin')
    if manifest.get('root') != str(Path.cwd().resolve()):
        raise ValueError('import must use the recorded project root')
    if digest(coverage_file) != manifest.get('coverage_sha256'):
        raise ValueError('coverage data does not match outcome manifest')
    for path, expected in manifest['source_sha256'].items():
        if digest(path) != expected:
            raise ValueError('source changed since coverage measurement: ' + path)
    expected = set(manifest['expected'])
    observations = manifest['tests']
    if not expected or len(observations) != len(expected) or {t['nodeid'] for t in observations} != expected:
        raise ValueError('outcomes do not match complete collected inventory')
    data = CoverageData(basename=str(Path(coverage_file).resolve()))
    data.read()
    if not data.has_arcs():
        raise ValueError('branch coverage is required')
    contexts = data.measured_contexts()
    supported = {n + '|' + p for n in expected for p in ('setup', 'run', 'teardown')}
    if contexts - supported - {''}:
        raise ValueError('unknown/stale coverage contexts; use a fresh non-append run')
    measured = data.measured_files()
    if not {str(Path(p).resolve()) for p in measured} <= set(manifest['source_sha256']):
        raise ValueError('manifest does not fingerprint every measured file')
    # Use coverage.py's own matcher so ** and directory globs retain live semantics.
    omit = GlobMatcher(prep_patterns(cast(list[str], plugin.coverage.get_option('run:omit'))))
    scoped_files = []
    for filename in sorted(measured):
        path = plugin.source_path(filename)
        if path is None or omit.match(str(path)):
            continue
        excluded = set(manifest['excluded_test_lines'].get(str(path), []))
        scoped_files.append((filename, str(path), excluded))
    files_by_context: dict[str, list[tuple[str, str, set[int]]]] = {}
    for file_info in scoped_files:
        filename, _, _ = file_info
        # Line contexts omit arcs with no positive endpoint (for example, an
        # empty code object). Keep those files eligible in every context.
        if any(start <= 0 and end <= 0 for start, end in data.arcs(filename) or []):
            file_contexts = contexts
        else:
            file_contexts = {context for values in data.contexts_by_lineno(filename).values()
                             for context in values}
        for context in file_contexts:
            files_by_context.setdefault(context, []).append(file_info)
    for test in observations:
        phases = test['phases']
        if set(phases) != {'setup', 'call', 'teardown'}:
            raise ValueError('missing phase outcome: ' + test['nodeid'])
        test['eligible'] = all(p['outcome'] == 'passed' and not p['xfail'] for p in phases.values())
        test['duration'] = sum(p['duration'] for p in phases.values())
        test['file_arcs'], test['phase_file_arcs'] = {}, {}
        for phase, suffix in [('setup', 'setup'), ('call', 'run'), ('teardown', 'teardown')]:
            context = test['nodeid'] + '|' + suffix
            # pytest-cov versions may only attribute call. Missing context is
            # unmeasured, never proof of an empty phase.
            if context not in contexts:
                test['phase_file_arcs'][phase] = None
                continue
            data.set_query_context(context)
            arcs_by_file = {}
            for filename, path, excluded in files_by_context.get(context, ()):
                arcs = {arc for arc in data.arcs(filename) or [] if not any(abs(n) in excluded for n in arc)}
                if arcs:
                    arcs_by_file[path] = arcs
                    test['file_arcs'].setdefault(path, set()).update(arcs)
            test['phase_file_arcs'][phase] = arcs_by_file
        if plugin.coverage_phase == 'call':
            test['file_arcs'] = test['phase_file_arcs']['call'] or {}
        plugin.observations.append(test)
    data.set_query_contexts(None)
    plugin.collector = 'pytest-cov-import'
    return {'coverage_sha256': manifest['coverage_sha256'], 'phase_scope': 'available explicit pytest-cov contexts',
            'unattributed_context_ignored': '' in contexts, 'inventory_validated': True}
