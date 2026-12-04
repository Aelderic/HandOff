"""Run the supported verifier on disposable copies of saved project inputs.

The application owns trust, queueing and persistence. This module owns recipe
validation, execution fingerprints, and the setup/test child processes. Copies
are writable, so inputs are checked again afterward. Trusted tests retain the
permissions of the current user; a virtual environment is not a sandbox.

subprocess owns execution and process groups. A reader thread and bounded queue
drain output while the control loop remains responsive to deadlines and cancellation.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import queue
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from handoff.domain.errors import HandOffError, UnsupportedInput
from handoff.infrastructure.common import is_link
from handoff.infrastructure.git import safe_path

# Independent 256 KiB ceilings bound retained logs and accepted JSON results.
# Keep draining process output after its log allowance is exhausted to avoid stalls.
_MAX_LOG_BYTES = 256 * 1024
_MAX_RESULT_BYTES = 256 * 1024
# Fingerprint this tool-owned file, then copy those exact bytes into each run.
_HELPER = Path(__file__).with_name("check_helper.py")
# Exact dotted Python names only; recipes do not contain shell command strings.
_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z", re.ASCII)
# Include these environment choices in trust/freshness fingerprints. execute()
# builds the actual paths per run rather than inheriting the caller's environment.
_ENVIRONMENT: dict[str, Any] = {
    "profile": "stdlib-unittest-v1",
    "venv": "stdlib-cli-without-pip",
    "locale": "C",
    "path": os.defpath,
    "home": "private-run-directory",
    "temporary_directory": "private-run-directory",
    "timezone": "UTC",
    "inherited_credentials": False,
}


if sys.platform == "win32":
    _ENVIRONMENT.update(process_tree="windows-job-v1", path="Windows system directory")


class ObjectReader(Protocol):
    """Require only object reads, keeping execution independent of SQLite/history storage."""

    def get(self, digest: str) -> bytes: ...


def _canonical(value: Any) -> bytes:
    """Encode structured execution settings consistently before hashing or saving."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _utc() -> str:
    """Timestamp execution events in UTC without depending on the project's code."""
    return datetime.now(UTC).isoformat()


def normalise_recipe(recipe: Mapping[str, Any]) -> dict[str, Any]:
    """Return the supported recipe shape or raise ValueError for invalid fields.

    Package ordering is normalized for fingerprints; explicit test ordering is
    retained. Selectors identify individual methods, never discovery or shell commands.
    """
    allowed = {"runner", "source_packages", "test_ids", "timeout_seconds"}
    if set(recipe) - allowed:
        raise ValueError(f"Unknown check fields: {sorted(set(recipe) - allowed)}")
    if recipe.get("runner") != "stdlib-unittest":
        raise ValueError("Only the stdlib-unittest recipe is supported")
    packages = recipe.get("source_packages")
    selectors = recipe.get("test_ids")
    if (
        not isinstance(packages, list)
        or not packages
        or not all(isinstance(name, str) and _MODULE.fullmatch(name) for name in packages)
    ):
        raise ValueError("source_packages must contain explicit Python package names")
    if len(packages) != len(set(packages)):
        raise ValueError("Duplicate source_packages are not supported")
    if (
        not isinstance(selectors, list)
        or not selectors
        or not all(
            isinstance(name, str)
            and _MODULE.fullmatch(name)
            and name.startswith("tests.")
            and len(name.split(".")) >= 4
            for name in selectors
        )
    ):
        raise ValueError("test_ids must contain exact tests.module.Class.method identifiers")
    if len(selectors) != len(set(selectors)):
        raise ValueError("Duplicate test selectors are not supported")
    # Default to a 30-second test phase and reject unbounded/over-5-minute requests.
    # These are supported operational limits, not measured performance guarantees.
    timeout = recipe.get("timeout_seconds", 30)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 300:
        raise ValueError("timeout_seconds must be greater than zero and at most 300")
    return {
        "runner": "stdlib-unittest",
        "source_packages": sorted(packages),
        "test_ids": list(selectors),
        "timeout_seconds": float(timeout),
    }


def _system_env() -> dict[str, str]:
    if sys.platform == "win32":
        import win32api

        return {"SystemRoot": win32api.GetWindowsDirectory(), "PATH": win32api.GetSystemDirectory()}
    return {"PATH": os.defpath}


def _probe_runtime(interpreter: str) -> dict[str, str]:
    """Ask the selected isolated Python for version, implementation and executable identity."""
    # A metadata probe should finish promptly; cap it separately from the test phase.
    probe = subprocess.run(
        [
            interpreter,
            "-I",
            "-B",
            "-c",
            "import json,platform,sys;print(json.dumps({'version':platform.python_version(),'implementation':platform.python_implementation(),'executable':sys.executable}))",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=5,
        env={**_system_env(), "LC_ALL": "C", "TZ": "UTC"},
    )
    return json.loads(probe.stdout)


def execution_definition(
    recipe: Mapping[str, Any], interpreter: str | None = None
) -> dict[str, Any]:
    """Combine a shared recipe with local runtime/helper/environment identities.

    Return the pinned definition and its fingerprint for trust and freshness.
    This describes execution; it neither approves nor launches a check.
    """
    selected = str(Path(interpreter or sys.executable).absolute())
    try:
        runtime = _probe_runtime(selected)
        helper_digest = hashlib.sha256(_HELPER.read_bytes()).hexdigest()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise UnsupportedInput(
            "The selected verifier runtime or helper is unavailable.", {"interpreter": selected}
        ) from exc
    definition: dict[str, Any] = {
        "schema_version": 1,
        "recipe": normalise_recipe(recipe),
        "interpreter": selected,
        "runtime": runtime,
        "helper_sha256": helper_digest,
        "environment": _ENVIRONMENT.copy(),
    }
    definition["fingerprint"] = hashlib.sha256(_canonical(definition)).hexdigest()
    return definition


def strict_verdict(counts: Mapping[str, int], missing_selectors: list[str] | None = None) -> str:
    """Classify recorded test counts; do not run tests here.

    Return "failed" for explicit failures/errors or unexpected successes.
    Otherwise, return "not_verified" unless every requested test was found,
    executed and successful, with no skips or expected failures. Only complete
    success returns "passed". unittest.wasSuccessful() allows skips and expected
    failures, but those outcomes do not verify the requested behavior for HandOff.

    missing_selectors lists requested test identifiers that could not be found.
    Missing count fields default to zero, preventing an empty result from passing.
    """
    # Explicit failures take priority, even if the run also has missing/skipped tests.
    # An unexpected success is a pass from a test marked as expected to fail;
    # that mismatch in test expectations also needs attention.
    if any(counts.get(name, 0) for name in ("failures", "errors", "unexpected_successes")):
        return "failed"
    # How many individual tests the check intended to run.
    requested = counts.get("requested", 0)
    if (
        # No requested tests means no verification took place.
        not requested
        # A nonempty list means at least one requested test could not be found.
        or missing_selectors
        # Skipped tests and expected failures do not establish successful behavior.
        or counts.get("skipped", 0)
        or counts.get("expected_failures", 0)
        # Require exactly the requested number to be found, run and successful.
        # Reject larger counts too: extra executions are not the exact requested run.
        or counts.get("resolved", 0) != requested
        or counts.get("tests_run", 0) != requested
        or counts.get("succeeded", 0) != requested
    ):
        # No explicit failure above, but the evidence is incomplete or mismatched.
        return "not_verified"
    # Every requested test was found, ran and succeeded without excluded outcomes.
    return "passed"


def _materialise(snapshot: dict[str, Any], objects: ObjectReader, project: Path) -> None:
    """Copy verified manifest objects into a new private project directory."""
    project.mkdir(mode=0o700)
    for entry in snapshot["files"]:
        destination = safe_path(project, entry["path"])
        data = objects.get(entry["sha256"])
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError(f"Captured object failed digest verification: {entry['path']}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # A new file copies object bytes. No writable hardlink ever references the store.
        with destination.open("xb") as stream:
            stream.write(data)
        destination.chmod(0o700 if entry["executable"] else 0o600)
        if hashlib.sha256(destination.read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError("Materialised input failed digest verification")


def _input_changes(snapshot: dict[str, Any], project: Path, objects: ObjectReader) -> list[str]:
    """Recheck all copied inputs and detect new eligible files after trusted tests run."""
    from handoff.domain.paths import compile_patterns
    from handoff.infrastructure.snapshots import DEFAULT_POLICY

    policy = snapshot.get("capture_policy", DEFAULT_POLICY)
    exclusions = compile_patterns(policy["exclude_patterns"])
    expected = {entry["path"]: entry for entry in snapshot["files"]}
    # Use captured ignore rules, not rules the test may have changed in its copy.
    # Apply parent rules first so deeper .gitignore files can override matches.
    ignore_specs: list[tuple[PurePosixPath, Any]] = []
    for relative, entry in sorted(expected.items(), key=lambda pair: (pair[0].count("/"), pair[0])):
        if PurePosixPath(relative).name == ".gitignore":
            try:
                lines = objects.get(entry["sha256"]).decode("utf-8").splitlines()
            except UnicodeDecodeError:
                # Unknown ignore bytes cannot justify omitting a new input.
                continue
            ignore_specs.append((PurePosixPath(relative).parent, compile_patterns(lines)))

    def excluded(relative: str) -> bool:
        """Apply captured exclusions and ignore rules to a new file in the run copy."""
        if exclusions.match_file(relative):
            return True
        ignored = False
        path = PurePosixPath(relative)
        for base, spec in ignore_specs:
            if path.is_relative_to(base):
                match = spec.check_file(path.relative_to(base).as_posix()).include
                # None is no match; False is an explicit re-inclusion rule.
                if match is not None:
                    ignored = match
        return ignored

    changed: set[str] = set()
    if is_link(project) or not project.is_dir():
        return sorted([*expected, "<captured project directory replaced>"])
    for relative, entry in expected.items():
        file = project.joinpath(*PurePosixPath(relative).parts)
        try:
            # A test may replace an ancestor directory with a link, not just replace a file.
            parents = [
                project,
                *[
                    project.joinpath(*PurePosixPath(relative).parts[:i])
                    for i in range(1, len(PurePosixPath(relative).parts))
                ],
            ]
            if any(
                is_link(parent) or not stat.S_ISDIR(parent.lstat().st_mode) for parent in parents
            ):
                changed.add(relative)
                continue
            info = file.lstat()
            if (
                is_link(file)
                or not stat.S_ISREG(info.st_mode)
                or file.stat().st_size != entry["size"]
                or bool(info.st_mode & 0o111) != entry["executable"]
                or hashlib.sha256(file.read_bytes()).hexdigest() != entry["sha256"]
            ):
                changed.add(relative)
        except OSError:
            changed.add(relative)
    observed = 0
    for folder, dirs, names in os.walk(project, followlinks=False):
        retained_dirs = []
        # A synthetic child applies directory-only exclusions before descending.
        for name in dirs:
            path = Path(folder, name)
            relative = path.relative_to(project).as_posix()
            if is_link(path):
                if not excluded(relative):
                    changed.add(relative)
            elif not excluded(relative + "/_handoff_eligibility_probe"):
                retained_dirs.append(name)
        dirs[:] = retained_dirs
        for name in names:
            path = Path(folder, name)
            relative = path.relative_to(project).as_posix()
            if relative not in expected and excluded(relative):
                continue
            observed += 1
            if observed > policy["max_files"]:
                changed.add("<post-run capture file limit exceeded>")
                return sorted(changed)
            if relative not in expected:
                changed.add(relative)
    return sorted(changed)


def _terminate(process: subprocess.Popen[bytes]) -> None:
    """Stop this invocation's process group, then wait for its direct child."""
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
    elif process.poll() is None:
        process.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=0.5)
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.poll() is None:
        process.kill()
    process.wait(timeout=5)


def _run_process(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    log: Any,
    remaining_log: list[int],
    cancel_event: threading.Event | None,
) -> tuple[int, str | None, bool]:
    """Return (exit code, timeout/cancel override, log truncated) for one child.

    remaining_log is a shared mutable byte budget across setup and test execution.
    Queue capacity bounds output in memory independently of the on-disk log cap.
    """
    if sys.platform == "win32":
        from handoff.infrastructure.windows_job import start_job

        with start_job(args, cwd, env) as (process, terminate):
            return _collect_output(process, terminate, timeout, log, remaining_log, cancel_event)
    process = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        shell=False,
        start_new_session=os.name == "posix",
    )
    return _collect_output(
        process, lambda: _terminate(process), timeout, log, remaining_log, cancel_event
    )


def _collect_output(
    process: subprocess.Popen[bytes],
    terminate: Callable[[], None],
    timeout: float,
    log: Any,
    remaining_log: list[int],
    cancel_event: threading.Event | None,
) -> tuple[int, str | None, bool]:
    # At most 16 queued 8 KiB reads limit buffered output while the main loop polls.
    chunks: queue.Queue[bytes | None] = queue.Queue(maxsize=16)

    def read_output() -> None:
        """Drain child output on a thread so the main loop can enforce cancellation."""
        assert process.stdout is not None
        try:
            while chunk := process.stdout.read(8192):
                chunks.put(chunk)
        finally:
            # This sentinel ends the output stream, not necessarily the process.
            chunks.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    terminal: str | None = None
    truncated = False
    eof = False
    try:
        # Closing stdout does not end execution: continue enforcing the deadline
        # and cancellation until the process itself has exited too.
        while not eof or process.poll() is None:
            if terminal is None:
                if cancel_event is not None and cancel_event.is_set():
                    terminal = "cancelled"
                    terminate()
                elif time.monotonic() >= deadline:
                    terminal = "timed_out"
                    terminate()
            try:
                chunk = chunks.get(timeout=0.05)
            except queue.Empty:
                continue
            if chunk is None:
                eof = True
            else:
                allowed = max(0, remaining_log[0])
                # Keep draining after the log cap so verbose tests cannot block on stdout.
                log.write(chunk[:allowed])
                remaining_log[0] -= min(len(chunk), allowed)
                if len(chunk) > allowed:
                    truncated = True
        process.wait(timeout=5)
        # A child may exit while leaving group members behind. Terminate the group
        # after every invocation as well as on timeout/cancellation.
        terminate()
        return process.returncode, terminal, truncated
    finally:
        if process.poll() is None:
            terminate()
        reader.join(timeout=1)
        if process.stdout is not None:
            process.stdout.close()


def execute(
    snapshot: dict[str, Any],
    objects: ObjectReader,
    run_dir: Path,
    definition: dict[str, Any],
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute a project snapshot and return verdict, counts, origins and log reference.

    Callers supply the retained objects, pinned definition and unique run directory.
    The result describes these tested inputs; the application calculates current
    freshness separately against a later capture.
    """
    started = _utc()
    run_dir = Path(run_dir).absolute()
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    project = run_dir / "project"
    log_path = run_dir / "output.log"
    result: dict[str, Any] = {
        "verdict": "execution_error",
        "counts": {},
        "test_ids": [],
        "module_origins": {},
        "started_at": started,
        "bounded_log_ref": str(log_path),
        "log_truncated": False,
        "eligibility_profile": "captured-gitignore-plus-capture-policy-v1",
    }
    try:
        # Verify the queued definition still describes the local helper/runtime.
        # A change after queueing must not silently execute a different verifier.
        if snapshot.get("kind") != "project":
            raise ValueError("Verification requires a full project snapshot")
        expected_definition = {
            key: value for key, value in definition.items() if key != "fingerprint"
        }
        if hashlib.sha256(_canonical(expected_definition)).hexdigest() != definition["fingerprint"]:
            raise ValueError("Pinned execution definition fingerprint is invalid")
        helper_bytes = _HELPER.read_bytes()
        if hashlib.sha256(helper_bytes).hexdigest() != definition["helper_sha256"]:
            raise ValueError("Verifier helper changed after this check was queued")
        if _probe_runtime(definition["interpreter"]) != definition["runtime"]:
            raise ValueError("Selected Python runtime changed after this check was queued")
        if definition["environment"] != _ENVIRONMENT:
            raise ValueError("Allowed environment profile changed after this check was queued")
        recipe = normalise_recipe(definition["recipe"])
        # Execution consumes retained bytes and a pinned definition, never the live checkout.
        _materialise(snapshot, objects, project)
        private_home = run_dir / "home"
        private_tmp = run_dir / "tmp"
        private_home.mkdir(mode=0o700)
        private_tmp.mkdir(mode=0o700)
        # Supply a small explicit environment instead of inheriting user credentials
        # and Python import settings. Trusted project code still has user permissions.
        env = {
            **_system_env(),
            "HOME": str(private_home),
            "TMPDIR": str(private_tmp),
            "TEMP": str(private_tmp),
            "TMP": str(private_tmp),
            "LC_ALL": "C",
            "TZ": "UTC",
        }
        if sys.platform == "win32":
            env["USERPROFILE"] = str(private_home)
        helper_copy = run_dir / "check_helper.py"
        helper_copy.write_bytes(helper_bytes)
        recipe_path = run_dir / "recipe.json"
        recipe_path.write_bytes(_canonical(recipe))
        output_path = run_dir / "result.json"
        venv_dir = run_dir / "venv"
        # The standard-library recipe needs neither pip bootstrapping nor dependency downloads.
        remaining = [_MAX_LOG_BYTES]
        with log_path.open("wb") as log:
            # First create a clean interpreter environment, then run the copied helper
            # with the reserved project copy and recipe. Both phases share a log cap.
            code, terminal, truncated = _run_process(
                # Let venv choose the platform's standard interpreter layout.
                # Copying a relocatable Python can break its shared-library lookup.
                [
                    definition["interpreter"],
                    "-I",
                    "-B",
                    "-m",
                    "venv",
                    "--without-pip",
                    str(venv_dir),
                ],
                cwd=run_dir,
                env=env,
                # Setup gets its own deadline, capped at 30 seconds. The test
                # phase below receives the full recipe timeout separately.
                timeout=min(30.0, recipe["timeout_seconds"]),
                log=log,
                remaining_log=remaining,
                cancel_event=cancel_event,
            )
            result["log_truncated"] = truncated
            if terminal or code:
                result.update(
                    verdict=terminal or "execution_error",
                    reason="Fresh interpreter setup did not complete",
                )
            else:
                executable = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
                # -I isolates Python's import environment; -B avoids bytecode writes in the copy.
                code, terminal, truncated = _run_process(
                    [
                        str(executable),
                        "-I",
                        "-B",
                        str(helper_copy),
                        str(project),
                        str(recipe_path),
                        str(output_path),
                    ],
                    cwd=project,
                    env=env,
                    timeout=recipe["timeout_seconds"],
                    log=log,
                    remaining_log=remaining,
                    cancel_event=cancel_event,
                )
                result["log_truncated"] |= truncated
                if terminal:
                    result.update(
                        verdict=terminal,
                        reason="Verifier interrupted"
                        if terminal == "cancelled"
                        else "Verifier deadline exceeded",
                    )
                elif code:
                    result.update(
                        verdict="execution_error", reason=f"Verifier exited with code {code}"
                    )
                elif not output_path.is_file() or output_path.stat().st_size > _MAX_RESULT_BYTES:
                    result.update(
                        verdict="execution_error",
                        reason="Missing or oversized structured verifier result",
                    )
                else:
                    # Process exit alone is insufficient: require the helper's bounded
                    # structured result, then classify all requested test outcomes.
                    structured = json.loads(output_path.read_bytes())
                    if structured.get("execution_error"):
                        result.update(
                            verdict="execution_error", reason=structured["execution_error"]
                        )
                    else:
                        result.update(structured)
                        result["verdict"] = strict_verdict(
                            result["counts"], result.get("missing_selectors")
                        )
        # A successful test result is provisional until its copied inputs remain intact.
        changes = _input_changes(snapshot, project, objects)
        result["changed_inputs"] = changes
        if changes:
            result.update(
                verdict="inputs_changed", reason="Verifier changed declared project inputs"
            )
    except (HandOffError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        result.update(verdict="execution_error", reason=f"{type(exc).__name__}: {exc}"[:2000])
    result["finished_at"] = _utc()
    return result
