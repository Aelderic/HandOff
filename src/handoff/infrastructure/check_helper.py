"""Tool-owned entry point for the isolated, standard-library unittest recipe.

Executed as a file by the fresh interpreter, never imported from a project. This
is an import-location check for trusted code, not a security sandbox.
"""

from __future__ import annotations

import importlib
import json
import sys
import traceback
import unittest
from pathlib import Path
from typing import Any


class RecordedResult(unittest.TextTestResult):
    """Record per-test identities/outcomes alongside unittest's normal reporting.

    unittest calls these methods as tests run. Each override records structured
    evidence, then delegates to the base class to preserve its counters and logs.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize evidence lists and an explicit successful-test counter."""
        super().__init__(*args, **kwargs)
        self.identities: list[str] = []
        self.outcomes: list[dict[str, str]] = []
        self.successes = 0

    def startTest(self, test: unittest.TestCase) -> None:
        """Record which exact test started, including tests that do not succeed."""
        self.identities.append(test.id())
        super().startTest(test)

    def addSuccess(self, test: unittest.TestCase) -> None:
        self.successes += 1
        self.outcomes.append({"test_id": test.id(), "outcome": "passed"})
        super().addSuccess(test)

    def addFailure(self, test: unittest.TestCase, err: Any) -> None:
        self.outcomes.append({"test_id": test.id(), "outcome": "failed"})
        super().addFailure(test, err)

    def addError(self, test: unittest.TestCase, err: Any) -> None:
        self.outcomes.append({"test_id": test.id(), "outcome": "error"})
        super().addError(test, err)

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        self.outcomes.append({"test_id": test.id(), "outcome": "skipped"})
        super().addSkip(test, reason)

    def addExpectedFailure(self, test: unittest.TestCase, err: Any) -> None:
        self.outcomes.append({"test_id": test.id(), "outcome": "expected_failure"})
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        self.outcomes.append({"test_id": test.id(), "outcome": "unexpected_success"})
        super().addUnexpectedSuccess(test)


def _flatten(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    """Unpack nested suites so each requested selector can be checked for one method."""
    result: list[unittest.TestCase] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            result.extend(_flatten(item))
        else:
            result.append(item)
    return result


def _origins(root: Path, package_names: list[str]) -> dict[str, list[str]]:
    """Refuse to label imports from an original checkout or environment as captured code."""
    origins: dict[str, list[str]] = {}
    for name, module in sorted(sys.modules.copy().items()):
        if not any(name == prefix or name.startswith(prefix + ".") for prefix in package_names):
            continue
        paths: list[str] = []
        file = getattr(module, "__file__", None)
        if file:
            paths.append(str(Path(file).resolve()))
        else:
            paths.extend(str(Path(p).resolve()) for p in getattr(module, "__path__", []))
        if not paths or any(not Path(path).is_relative_to(root) for path in paths):
            raise RuntimeError(f"Module {name!r} did not resolve within captured project")
        origins[name] = [Path(path).relative_to(root).as_posix() for path in paths]
    return origins


def run(root: Path, recipe: dict[str, Any]) -> dict[str, Any]:
    """Execute exact methods and expose every unittest outcome category to strict policy."""
    # Put the copied project first, then verify that relevant imports actually came
    # from it rather than the original checkout or interpreter environment.
    sys.path.insert(0, str(root))
    package_names = list(recipe["source_packages"]) + ["tests"]
    for name in recipe["source_packages"]:
        importlib.import_module(name)
    origins = _origins(root, package_names)
    loader = unittest.TestLoader()
    tests: list[unittest.TestCase] = []
    missing: list[str] = []
    for selector in recipe["test_ids"]:
        # Name-based loading can silently create _FailedTest placeholders or expand
        # suites. Only one method with the exact requested identity is supported.
        selected = _flatten(loader.loadTestsFromName(selector))
        if len(selected) != 1 or selected[0].id() != selector:
            missing.append(selector)
        else:
            tests.extend(selected)
    origins.update(_origins(root, package_names))
    runner = unittest.TextTestRunner(stream=sys.stdout, verbosity=2, resultclass=RecordedResult)
    result = runner.run(unittest.TestSuite(tests))
    assert isinstance(result, RecordedResult)
    # Test execution can import more modules; validate their locations as well.
    origins.update(_origins(root, package_names))
    return {
        "counts": {
            "requested": len(recipe["test_ids"]),
            "resolved": len(tests),
            "tests_run": result.testsRun,
            "succeeded": result.successes,
            "failures": len(result.failures),
            "errors": len(result.errors),
            "skipped": len(result.skipped),
            "expected_failures": len(result.expectedFailures),
            "unexpected_successes": len(result.unexpectedSuccesses),
        },
        "test_ids": result.identities,
        "outcomes": result.outcomes,
        "missing_selectors": missing,
        "module_origins": origins,
        "loader_errors": loader.errors,
    }


def main() -> None:
    """Read the pinned recipe and write structured results for the parent executor."""
    root, recipe_path, output_path = map(Path, sys.argv[1:])
    result: dict[str, Any]
    try:
        recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
        result = run(root.resolve(), recipe)
    except BaseException as exc:
        # Preserve a machine-readable execution error even when loading tests fails.
        traceback.print_exc()
        result = {"execution_error": f"{type(exc).__name__}: {exc}"[:2000]}
    output_path.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")


if __name__ == "__main__":
    main()
