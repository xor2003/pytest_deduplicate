"""Regression tests of analyzer results, using isolated real pytest runs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pytest_deduplicate import (
    TestCoverage as CoverageSet,
)
from pytest_deduplicate import (
    coverage_signature,
    find_fully_overlapped_sets,
)

SCRIPT = Path(__file__).resolve().parents[1] / "pytest_deduplicate.py"


def run_suite(tmp_path: Path, files: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "pytest.ini").touch(exist_ok=True)
    for name, source in files.items():
        (tmp_path / name).write_text(source)
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    env.pop("PYTEST_ADDOPTS", None)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *([] if '--import-coverage' in args else ['-q', '-p', 'no:cacheprovider']), *args],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30,
    )


def test_file_identity_and_order() -> None:
    a = {"a.py": {(1, 2)}, "b.py": {(3, 4), (4, 5)}}
    b = dict(reversed(list(a.items())))
    assert coverage_signature(a) == coverage_signature(b)
    assert coverage_signature({"a.py": {(1, 2)}}) != coverage_signature({"b.py": {(1, 2)}})


def test_different_modules_are_not_duplicates(tmp_path: Path) -> None:
    result = run_suite(tmp_path, {
        "a.py": "def value():\n    return 1\n",
        "b.py": "def value():\n    return 2\n",
        "test_example.py": "import a, b\ndef test_a():\n    assert a.value() == 1\ndef test_b():\n    assert b.value() == 2\n",
    })
    assert result.returncode == 0, result.stdout + result.stderr
    assert "W001" not in result.stdout
    assert "W003" not in result.stdout


def test_helpers_in_test_modules_remain_visible(tmp_path: Path) -> None:
    result = run_suite(tmp_path, {
        "test_example.py": "def first():\n    return 1\ndef second():\n    return 2\ndef test_a():\n    assert first() == 1\ndef test_b():\n    assert second() == 2\ndef test_c():\n    assert first() == 1\n",
    })
    assert result.returncode == 0, result.stdout + result.stderr
    warnings = [line for line in result.stdout.splitlines() if "W001" in line]
    assert len(warnings) == 2
    assert any("test_a" in line for line in warnings)
    assert any("test_c" in line for line in warnings)
    assert not any("test_b" in line for line in warnings)
    assert "W003" not in result.stdout


@pytest.mark.parametrize("phase", ["setup", "teardown"])
def test_fixture_work_is_measured(tmp_path: Path, phase: str) -> None:
    body = "    value()\n    yield\n" if phase == "setup" else "    yield\n    value()\n"
    result = run_suite(tmp_path, {
        "product.py": "def value():\n    return 1\n",
        "conftest.py": (
            "import pytest, json\nfrom product import value\n@pytest.fixture\ndef work():\n" + body
            + "\ndef pytest_sessionfinish(session):\n"
            + "    plugin = next(p for p in session.config.pluginmanager.get_plugins() if type(p).__name__ == 'FindDuplicateCoverage')\n"
            + "    with open('observations.json', 'w') as f:\n"
            + "        json.dump([cov.file_arcs and list(cov.file_arcs) for cov in plugin.groups.values()], f)\n"
        ),
        "test_example.py": "def test_a(work):\n    pass\ndef test_b(work):\n    pass\n",
    }, "--coverage-phase", "all", "--source", "product.py")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("W001") == 2
    observations = json.loads((tmp_path / "observations.json").read_text())
    assert observations
    assert all(str(tmp_path / "product.py") in files for files in observations)


def test_different_fixture_calls_are_distinguished(tmp_path: Path) -> None:
    result = run_suite(tmp_path, {
        "product.py": "def first():\n    return 1\ndef second():\n    return 2\n",
        "test_example.py": "import pytest\nfrom product import first, second\n@pytest.fixture\ndef one():\n    return first()\n@pytest.fixture\ndef two():\n    return second()\ndef test_a(one):\n    assert one == 1\ndef test_b(two):\n    assert two == 2\n",
    }, "--source", "product.py", "--coverage-phase", "all")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "W001" not in result.stdout


@pytest.mark.parametrize("source,expected", [
    ("def test_failure():\n    assert False\n", 1),
    ("def test_empty():\n    pass\n", 0),
    ("import pytest\n@pytest.mark.skip\ndef test_skip():\n    pass\n", 0),
    ("", 5),
])
def test_exit_codes_and_empty_observations(tmp_path: Path, source: str, expected: int) -> None:
    result = run_suite(tmp_path, {"test_example.py": source})
    assert result.returncode == expected, result.stdout + result.stderr
    assert "Traceback" not in result.stderr


def test_failed_and_skipped_tests_are_not_candidates(tmp_path: Path) -> None:
    result = run_suite(tmp_path, {
        "product.py": "def value():\n    return 1\n",
        "test_example.py": "import pytest\nfrom product import value\ndef test_pass():\n    assert value() == 1\ndef test_fail():\n    assert value() == 2\ndef test_skip():\n    value()\n    pytest.skip()\n@pytest.mark.xfail\ndef test_xfail():\n    assert value() == 2\n",
    })
    assert result.returncode == 1
    assert "W001" not in result.stdout
    assert "W003" not in result.stdout


def test_parameter_ids_and_cautious_wording(tmp_path: Path) -> None:
    result = run_suite(tmp_path, {
        "product.py": "def double(x):\n    return x * 2\n",
        "test_example.py": "import pytest\nfrom product import double\n@pytest.mark.parametrize(\"x\", [2, -2])\ndef test_double(x):\n    assert double(x) == x * 2\n",
    })
    assert result.returncode == 0, result.stdout + result.stderr
    assert "W001" not in result.stdout
    assert "test_double: 2 cases" in result.stdout
    assert "does not prove equivalent assertions" in result.stdout
    assert "keeping only one" not in result.stdout
    assert "Consider remove" not in result.stdout


def test_overlap_with_redundant_intermediate_candidate() -> None:
    def cov(*values: int) -> CoverageSet:
        return CoverageSet([], {"product.py": {(i, i + 1) for i in values}})
    big, a, redundant, b = cov(1, 2, 3, 4), cov(1, 2, 3), cov(1, 2), cov(4)
    result = find_fully_overlapped_sets([big, a, redundant, b])
    assert result == [(big, [a, b])]
    assert len(big) == 4
    assert find_fully_overlapped_sets([]) == []
    assert find_fully_overlapped_sets([CoverageSet([], {})]) == []
    assert find_fully_overlapped_sets([a]) == []


def test_teardown_failure_excludes_observation(tmp_path: Path) -> None:
    result = run_suite(tmp_path, {
        "product.py": "def value():\n    return 1\n",
        "test_example.py": "import pytest\nfrom product import value\n@pytest.fixture\ndef broken():\n    yield\n    raise RuntimeError('teardown failed')\ndef test_a():\n    assert value() == 1\ndef test_b(broken):\n    assert value() == 1\n",
    })
    assert result.returncode == 1
    assert "W001" not in result.stdout


def test_collection_error_exit_code(tmp_path: Path) -> None:
    result = run_suite(tmp_path, {"test_example.py": "raise RuntimeError('collection failed')\n"})
    assert result.returncode == 2
    assert "IndexError" not in result.stderr


def test_groups_are_per_run() -> None:
    from pytest_deduplicate import FindDuplicateCoverage
    first, second = FindDuplicateCoverage(), FindDuplicateCoverage()
    first.groups[()] = CoverageSet([], {})
    assert second.groups == {}


@pytest.mark.parametrize("requests,expected_code", [('"alias"', 0), ('"alias", "alias"', 1)])
def test_fixture_review_and_exit_code(tmp_path: Path, requests: str, expected_code: int) -> None:
    result = run_suite(tmp_path, {"pytest.ini": "", "test_example.py": f"""
import pytest

@pytest.fixture
def unused():
    return 10

@pytest.fixture
def alias(tmp_path):
    return tmp_path

@pytest.mark.usefixtures({requests})
def test_example():
    pass
"""}, "--json", "-")
    report = json.loads(result.stdout)
    assert result.returncode == report["exit_code"] == expected_code
    findings = {(row["kind"], row["name"]) for row in report["fixture_findings"]}
    expected = {("no_observed_consumer", "unused"), ("forwarding_fixture", "alias")}
    if expected_code:
        expected.add(("duplicate_usefixtures_request", "alias"))
    assert findings == expected

@pytest.mark.parametrize("collector", ["contexts", "restart"])
def test_live_comparison_excludes_fixture_execution(tmp_path: Path, collector: str) -> None:
    result = run_suite(tmp_path, {
        "pytest.ini": "",
        "product.py": "def work(): return 2",
        "test_sample.py": """
import pytest
from product import work

@pytest.fixture
def val(): return work()

@pytest.fixture
def unused(): return work()

def test_only(request): assert request.getfixturevalue("val") == 2
def test_direct(val): assert work() == val
""",
    }, "--source", "product.py", "--collector", collector, "--json", "-")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    only, direct = report["tests"]
    assert only["fixture_only"] and only["arc_count"] == 0
    assert not direct["fixture_only"] and direct["arc_count"] > 0
    assert not report["findings"]
    assert [f["name"] for f in report["fixture_findings"]] == ["unused"]

def test_reports_exact_safe_source_edits(tmp_path: Path) -> None:
    files = {"test_edit.py": """import pytest

@pytest.mark.usefixtures("tmp_path", "tmp_path")
def test_one():
    return
    pass
"""}
    result = run_suite(tmp_path, files)
    assert result.returncode == 1
    assert "test_edit.py:3:" in result.stdout
    assert "Delete argument 2 ('tmp_path')" in result.stdout
    assert "test_edit.py:6:" in result.stdout
    assert "Delete the unreachable pass statement." in result.stdout
    fixed = files["test_edit.py"].replace(', "tmp_path"', '').replace("    pass", "")
    assert run_suite(tmp_path, {"test_edit.py": fixed}).returncode == 0


@pytest.mark.parametrize("outcome", ["passed", "skipped", "failed"])
def test_parameter_union_requires_every_case(tmp_path: Path, outcome: str) -> None:
    result = run_suite(tmp_path, {
        "product.py": "def choose(x):\n    if x:\n        return 1\n    return 0\n",
        "test_choices.py": f"""import pytest
from product import choose

@pytest.mark.parametrize("x", [0, 1])
def test_one(x):
    if x and {outcome!r} == "skipped":
        pytest.skip()
    if x and {outcome!r} == "failed":
        pytest.fail("case failed")
    assert choose(x) == x

def test_both():
    assert choose(0) == 0
    assert choose(1) == 1
""",
    }, "--source", "product.py", "--json", "-")
    assert result.returncode == (1 if outcome == "failed" else 0), result.stderr
    report = json.loads(result.stdout)
    group, both = report["tests"]
    assert group["nodeid"] == "test_choices.py::test_one"
    assert [case["nodeid"] for case in group["cases"]] == [
        "test_choices.py::test_one[0]", "test_choices.py::test_one[1]"]
    assert group["comparison_complete"] == (outcome == "passed")
    if outcome != "passed":
        assert group["cases"][1]["phases"]["call"]["outcome"] == outcome
        assert report["findings"] == []
    else:
        assert all(case["file_arcs"] != both["file_arcs"] for case in group["cases"])
        assert group["file_arcs"] == both["file_arcs"]
        finding, = report["findings"]
        assert finding["kind"] == "identical"
        assert set(finding["tests"]) == {group["nodeid"], both["nodeid"]}


def test_filtered_fixture_inventory_and_dynamic_marker_are_advisory(tmp_path: Path) -> None:
    result = run_suite(tmp_path, {"test_inventory.py": """import pytest

def fixture_name():
    return "tmp_path"

@pytest.fixture
def skipped_dependency(): return 1

@pytest.fixture
def filtered_dependency(): return 2

@pytest.mark.skip
def test_selected_skip(skipped_dependency): pass

@pytest.mark.usefixtures("tmp_path", fixture_name())
def test_selected_dynamic():
    if False:
        return
    pass

def test_other(filtered_dependency): pass
"""}, "-k", "selected", "--json", "-")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["fixture_selection"]["keyword"] == "selected"
    findings = {f["name"]: f["kind"] for f in report["fixture_findings"]}
    assert findings == {"skipped_dependency": "unused_in_run",
                        "filtered_dependency": "no_observed_consumer",
                        "tmp_path": "duplicate_usefixtures_request"}
    assert not any("delete" in f for f in report["fixture_findings"])
    assert report["removable_statements"] == []


def test_plugin_and_cli_report_same_teardown_and_exact_edit(tmp_path: Path) -> None:
    files = {"product.py": "def cleanup(): return 1", "test_clean.py": """import pytest
from product import cleanup

@pytest.fixture
def resource():
    yield
    cleanup()

def test_release(resource):
    return
    pass
"""}
    cli = run_suite(tmp_path, files, "--source", "product.py", "--json", "cli.json")
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONPATH=str(SCRIPT.parent))
    env.pop("PYTEST_ADDOPTS", None)
    plugin = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "pytest_deduplicate",
                             "--deduplicate", "--deduplicate-source", "product.py",
                             "--deduplicate-json", "plugin.json", "--deduplicate-html", "plugin.html"],
                            cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30)
    assert cli.returncode == plugin.returncode == 1, (cli.stderr, plugin.stderr)
    for name in ("cli", "plugin"):
        report = json.loads((tmp_path / f"{name}.json").read_text())
        assert report["pytest_exit_code"] == 0
        assert report["exit_code"] == 1
        test, = report["tests"]
        assert test["fixture_only"] and test["file_arcs"] == {}
        assert test["coverage_origin"] == {"fixture_setup": False, "teardown": True, "test_call": False}
        edit, = report["removable_statements"]
        assert (edit["file"], edit["line"], edit["nodeid"]) == ("test_clean.py", 11, "test_clean.py::test_release")
        assert edit["delete"] in plugin.stdout and edit["delete"] in cli.stdout
        assert edit["delete"] in (tmp_path / "plugin.html").read_text()
