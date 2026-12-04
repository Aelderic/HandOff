"""Execute small captured unittest projects and reject incomplete verification.

An in-memory object store supplies exact source bytes; the real verifier runs
copies in temporary directories and checks outcomes, origins and input mutation.
"""

from __future__ import annotations

import hashlib
import sys
import threading
from pathlib import Path

import pytest

from handoff.infrastructure.checks import execute, execution_definition, strict_verdict


class MemoryObjects:
    """Store test source bytes by hash, implementing the verifier's object-reader interface."""

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def add(self, value: bytes) -> str:
        digest = hashlib.sha256(value).hexdigest()
        self.values[digest] = value
        return digest

    def get(self, digest: str) -> bytes:
        return self.values[digest]


def capture(
    test_body: str, importer: str = "def identifier(value):\n    return value\n"
) -> tuple[dict, MemoryObjects]:
    """Build an in-memory project snapshot containing a real unittest module and importer."""
    objects = MemoryObjects()
    source = (
        "import os\nimport pathlib\nimport time\nimport unittest\n"
        "from customer_app.importer import identifier\n\n"
        "class CustomerTests(unittest.TestCase):\n" + test_body
    )
    files = {
        "customer_app/__init__.py": "",
        "customer_app/importer.py": importer,
        "tests/__init__.py": "",
        "tests/test_ids.py": source,
    }
    entries = []
    for name, content in sorted(files.items()):
        raw = content.encode()
        entries.append(
            {"path": name, "sha256": objects.add(raw), "size": len(raw), "executable": False}
        )
    return {"kind": "project", "snapshot_id": "fixture", "files": entries}, objects


def recipe(*selectors: str, timeout: float = 5) -> dict:
    """Select exact unittest methods and a timeout for execution in a captured project copy."""
    return {
        "runner": "stdlib-unittest",
        "source_packages": ["customer_app"],
        "test_ids": list(selectors or ["tests.test_ids.CustomerTests.test_ids"]),
        "timeout_seconds": timeout,
    }


def test_good_and_bad_importer(tmp_path: Path) -> None:
    # The verifier executes copied inputs: prove both pass/fail behavior and that
    # the original object bytes remain unchanged.
    snapshot, objects = capture(
        "    def test_ids(self):\n        self.assertEqual(identifier('00123'), '00123')\n"
    )
    original = objects.values.copy()
    result = execute(snapshot, objects, tmp_path / "good", execution_definition(recipe()))
    assert result["verdict"] == "passed", result
    assert result["counts"]["tests_run"] == 1
    assert result["module_origins"]["customer_app.importer"] == ["customer_app/importer.py"]
    assert objects.values == original

    broken, broken_objects = capture(
        "    def test_ids(self):\n        self.assertEqual(identifier('00123'), '00123')\n",
        "def identifier(value):\n    return str(int(value))\n",
    )
    result = execute(broken, broken_objects, tmp_path / "bad", execution_definition(recipe()))
    assert result["verdict"] == "failed"
    assert result["counts"]["failures"] == 1


@pytest.mark.parametrize(
    ("body", "selectors", "expected"),
    [
        (
            "    def test_ids(self):\n        pass\n",
            ["tests.test_ids.CustomerTests.test_missing"],
            "not_verified",
        ),
        (
            "    def test_ids(self):\n        pass\n    @unittest.skip('not available')\n    def test_skip(self):\n        pass\n",
            ["tests.test_ids.CustomerTests.test_ids", "tests.test_ids.CustomerTests.test_skip"],
            "not_verified",
        ),
        (
            "    def test_ids(self):\n        pass\n    @unittest.expectedFailure\n    def test_xfail(self):\n        self.fail('known')\n",
            ["tests.test_ids.CustomerTests.test_ids", "tests.test_ids.CustomerTests.test_xfail"],
            "not_verified",
        ),
        (
            "    @unittest.expectedFailure\n    def test_ids(self):\n        pass\n",
            ["tests.test_ids.CustomerTests.test_ids"],
            "failed",
        ),
    ],
)
def test_partial_results_never_pass(
    tmp_path: Path, body: str, selectors: list[str], expected: str
) -> None:
    # Ordinary unittest success is insufficient when a requested test is missing,
    # skipped, or expected to fail; an unexpected success is a failure instead.
    snapshot, objects = capture(body)
    result = execute(snapshot, objects, tmp_path / "run", execution_definition(recipe(*selectors)))
    assert result["verdict"] == expected, result


@pytest.mark.parametrize(
    "mutation",
    [
        "pathlib.Path('customer_app/importer.py').write_text('changed')",
        "pathlib.Path('new_input.txt').write_text('new')",
    ],
)
def test_input_mutation_overrides_pass(tmp_path: Path, mutation: str) -> None:
    # A test that changes eligible inputs cannot establish a pass for the reserved
    # snapshot, even when its assertions themselves succeed.
    snapshot, objects = capture(f"    def test_ids(self):\n        {mutation}\n")
    original = objects.values.copy()
    result = execute(snapshot, objects, tmp_path / "run", execution_definition(recipe()))
    assert result["verdict"] == "inputs_changed", result
    assert result["changed_inputs"]
    assert objects.values == original


def test_environment_is_not_inherited_and_output_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HANDOFF_TEST_SECRET", "must-not-reach-test")
    snapshot, objects = capture(
        "    def test_ids(self):\n"
        "        self.assertNotIn('HANDOFF_TEST_SECRET', os.environ)\n"
        "        print('x' * 300000)\n"
    )
    result = execute(snapshot, objects, tmp_path / "run", execution_definition(recipe()))
    assert result["verdict"] == "passed", result
    assert result["log_truncated"]
    assert Path(result["bounded_log_ref"]).stat().st_size <= 256 * 1024


def test_timeout_and_cancellation_are_terminal(tmp_path: Path) -> None:
    snapshot, objects = capture("    def test_ids(self):\n        time.sleep(10)\n")
    result = execute(
        snapshot, objects, tmp_path / "timeout", execution_definition(recipe(timeout=0.3))
    )
    assert result["verdict"] == "timed_out", result
    cancelled = threading.Event()
    cancelled.set()
    result = execute(
        snapshot, objects, tmp_path / "cancelled", execution_definition(recipe()), cancelled
    )
    assert result["verdict"] == "cancelled", result


def test_origin_outside_snapshot_cannot_pass(tmp_path: Path) -> None:
    snapshot, objects = capture("    def test_ids(self):\n        pass\n")
    invalid = recipe()
    invalid["source_packages"] = ["json"]
    result = execute(snapshot, objects, tmp_path / "run", execution_definition(invalid))
    assert result["verdict"] == "execution_error", result
    assert "did not resolve within captured project" in result["reason"]


def test_untrusted_definition_changes_rejected_and_small_capture_cannot_verify(
    tmp_path: Path,
) -> None:
    snapshot, objects = capture("    def test_ids(self):\n        pass\n")
    definition = execution_definition(recipe())
    definition["recipe"]["timeout_seconds"] = 42
    result = execute(snapshot, objects, tmp_path / "tampered", definition)
    assert result["verdict"] == "execution_error"
    snapshot["kind"] = "brief_inputs"
    result = execute(snapshot, objects, tmp_path / "bounded", execution_definition(recipe()))
    assert result["verdict"] == "execution_error"
    assert "full project snapshot" in result["reason"]


def test_strict_verdict_rejects_zero_tests_and_duplicates() -> None:
    assert strict_verdict({}) == "not_verified"
    with pytest.raises(ValueError, match="Duplicate test"):
        execution_definition(
            recipe("tests.test_ids.CustomerTests.test_ids", "tests.test_ids.CustomerTests.test_ids")
        )


def add_input(snapshot: dict, objects: MemoryObjects, path: str, value: str) -> None:
    """Add another file to both the snapshot inventory and its matching byte store."""
    raw = value.encode()
    snapshot["files"].append(
        {"path": path, "sha256": objects.add(raw), "size": len(raw), "executable": False}
    )


def test_post_run_eligibility_uses_captured_gitignore_and_capture_exclusions(
    tmp_path: Path,
) -> None:
    snapshot, objects = capture(
        "    def test_ids(self):\n"
        "        pathlib.Path('reports').mkdir(exist_ok=True)\n"
        "        pathlib.Path('reports/generated.log').write_text('ignored output')\n"
        "        pathlib.Path('.env.private').write_text('outside capture boundary')\n"
    )
    add_input(snapshot, objects, "reports/.gitignore", "*.log\n!kept.log\n")
    result = execute(snapshot, objects, tmp_path / "ignored", execution_definition(recipe()))
    assert result["verdict"] == "passed", result
    snapshot, objects = capture(
        "    def test_ids(self):\n"
        "        pathlib.Path('reports/kept.log').write_text('eligible new input')\n"
    )
    add_input(snapshot, objects, "reports/.gitignore", "*.log\n!kept.log\n")
    result = execute(snapshot, objects, tmp_path / "included", execution_definition(recipe()))
    assert result["verdict"] == "inputs_changed", result
    assert result["changed_inputs"] == ["reports/kept.log"]


def test_new_symlink_directory_cannot_be_hidden_from_input_recheck(tmp_path: Path) -> None:
    snapshot, objects = capture(
        "    def test_ids(self):\n"
        "        pathlib.Path('new-link').symlink_to('customer_app', target_is_directory=True)\n"
    )
    result = execute(snapshot, objects, tmp_path / "symlink", execution_definition(recipe()))
    assert result["verdict"] == "inputs_changed", result
    assert result["changed_inputs"] == ["new-link"]


def test_supported_posix_filenames_and_corrupt_objects(tmp_path: Path) -> None:
    snapshot, objects = capture("    def test_ids(self):\n        pass\n")
    filename = (
        "space and unicode Ω.txt"
        if sys.platform == "win32"
        else "space and\nnewline with \\ backslash.txt"
    )
    add_input(snapshot, objects, filename, "captured bytes")
    result = execute(snapshot, objects, tmp_path / "names", execution_definition(recipe()))
    assert result["verdict"] == "passed", result
    first_digest = snapshot["files"][0]["sha256"]
    objects.values[first_digest] = b"corrupt object"
    result = execute(snapshot, objects, tmp_path / "corrupt", execution_definition(recipe()))
    assert result["verdict"] == "execution_error", result
    assert "digest verification" in result["reason"]


def test_unavailable_interpreter_is_typed_and_queued_runtime_change_cannot_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import handoff.infrastructure.checks as checks
    from handoff.domain.errors import UnsupportedInput

    with pytest.raises(UnsupportedInput, match="runtime or helper is unavailable"):
        execution_definition(recipe(), interpreter=str(tmp_path / "missing-python"))
    snapshot, objects = capture("    def test_ids(self):\n        pass\n")
    definition = execution_definition(recipe())
    monkeypatch.setattr(
        checks, "_probe_runtime", lambda _: {**definition["runtime"], "version": "changed"}
    )
    result = execute(snapshot, objects, tmp_path / "runtime-changed", definition)
    assert result["verdict"] == "execution_error", result
    assert "runtime changed" in result["reason"]


@pytest.mark.parametrize("excluded_directory", ["node_modules", "generated"])
def test_post_run_exclusions_handle_newline_parent_directories(
    tmp_path: Path, excluded_directory: str
) -> None:
    parent = "nested folder" if sys.platform == "win32" else "nested\nfolder"
    directory = f"{parent}/{excluded_directory}"
    filename = directory + "/cache.js"
    snapshot, objects = capture(
        "    def test_ids(self):\n"
        f"        pathlib.Path({directory!r}).mkdir(parents=True)\n"
        f"        pathlib.Path({filename!r}).write_text('ignored output')\n"
    )
    if excluded_directory == "generated":
        add_input(snapshot, objects, ".gitignore", "**/generated/**\n")
    result = execute(snapshot, objects, tmp_path / "run", execution_definition(recipe()))
    assert result["verdict"] == "passed", result
    assert result["changed_inputs"] == []


@pytest.mark.parametrize("cancel_after_output_closes", [False, True])
def test_timeout_and_cancellation_still_apply_after_output_closes(
    tmp_path: Path, cancel_after_output_closes: bool
) -> None:
    # EOF on stdout/stderr does not mean the child exited. Keep timeout and
    # cancellation active while the child sleeps with both output streams closed.
    snapshot, objects = capture(
        "    def test_ids(self):\n"
        "        os.close(1)\n"
        "        os.close(2)\n"
        "        pathlib.Path(os.environ['HOME'], 'output-closed').touch()\n"
        "        time.sleep(10)\n"
    )
    run_dir = tmp_path / "closed-output"
    marker = run_dir / "home/output-closed"
    cancellation = threading.Event()
    stopped = threading.Event()

    def cancel_after_marker() -> None:
        while not stopped.wait(0.01):
            if marker.exists():
                # Give the output reader time to observe EOF before cancelling.
                if not stopped.wait(0.2):
                    cancellation.set()
                return

    monitor = threading.Thread(target=cancel_after_marker)
    if cancel_after_output_closes:
        monitor.start()
    try:
        result = execute(
            snapshot,
            objects,
            run_dir,
            execution_definition(recipe(timeout=10 if cancel_after_output_closes else 1)),
            cancellation if cancel_after_output_closes else None,
        )
    finally:
        stopped.set()
        if monitor.is_alive():
            monitor.join(timeout=1)
    assert marker.exists(), "The test must reach its closed-output state"
    assert result["verdict"] == ("cancelled" if cancel_after_output_closes else "timed_out"), result


@pytest.mark.parametrize(
    ("filename", "verdict"), [("ignored.log", "passed"), ("new.txt", "inputs_changed")]
)
def test_only_eligible_files_consume_the_declared_input_limit(
    tmp_path: Path, filename: str, verdict: str
) -> None:
    from handoff.infrastructure.snapshots import DEFAULT_POLICY

    snapshot, objects = capture(
        "    def test_ids(self):\n"
        f"        pathlib.Path({filename!r}).write_text('generated output')\n"
    )
    add_input(snapshot, objects, ".gitignore", "*.log\n")
    snapshot["capture_policy"] = {**DEFAULT_POLICY, "max_files": len(snapshot["files"])}
    result = execute(snapshot, objects, tmp_path / "run", execution_definition(recipe()))
    assert result["verdict"] == verdict, result
    if verdict == "passed":
        assert result["changed_inputs"] == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process jobs")
def test_verifier_reaps_descendant_after_success(tmp_path: Path) -> None:
    import pywintypes
    import win32api
    import win32con
    import win32event
    import winerror

    snapshot, objects = capture(
        "    def test_ids(self):\n"
        "        import subprocess, sys\n"
        "        child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "        pathlib.Path(os.environ['HOME'], 'child-pid').write_text(str(child.pid))\n"
    )
    run = tmp_path / "run"
    result = execute(snapshot, objects, run, execution_definition(recipe(timeout=10)))
    assert result["verdict"] == "passed", result
    pid = int((run / "home" / "child-pid").read_text())
    try:
        process = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
    except pywintypes.error as exc:
        assert exc.winerror == winerror.ERROR_INVALID_PARAMETER  # PID has already disappeared.
    else:
        try:
            assert win32event.WaitForSingleObject(process, 0) == win32event.WAIT_OBJECT_0
        finally:
            process.Close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process jobs")
def test_unavailable_job_reports_execution_error_before_running_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pywintypes
    import win32job

    def unavailable(*_args):
        raise pywintypes.error(5, "CreateJobObject", "Access denied")

    monkeypatch.setattr(win32job, "CreateJobObject", unavailable)
    snapshot, objects = capture(
        "    def test_ids(self):\n        pathlib.Path(os.environ['HOME'], 'started').touch()\n"
    )
    run = tmp_path / "no-job"
    result = execute(snapshot, objects, run, execution_definition(recipe()))
    assert result["verdict"] == "execution_error"
    assert "Could not contain Windows verifier processes" in result["reason"]
    assert not (run / "home" / "started").exists()
