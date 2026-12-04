#!/usr/bin/env python3
"""Measure local overhead on reproducible, constructed decision collections.

Run in the installed development environment, for example:
    uv run --locked --all-extras python scripts/benchmark.py --output benchmark-results.json

Each workload uses a temporary Git checkout and separate private history. No
model, account, real agent host, dependency installation or source upload is used.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.metadata
import io
import json
import os
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

# Identical settings keep workload size, rather than configuration, the variable.
CONFIG = """schema_version = 1
decision_dirs = ["docs/decisions"]

[brief]
max_utf8_bytes = 8000
"""


def _command(
    args: list[str], *, cwd: Path, input_text: str | None = None, timeout: float = 60
) -> subprocess.CompletedProcess[str]:
    """Run argument arrays with bounded time and optional stdin; return exit/output.

    check=False lets measurements retain failed attempts instead of abandoning
    the report. Isolated Git configuration keeps fixture creation reproducible.
    """
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME"} and not key.startswith("GIT_")
    }
    environment.update(
        NO_COLOR="1",
        FORCE_COLOR="0",
        COLUMNS="120",
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
    )
    return subprocess.run(
        args,
        cwd=cwd,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=environment,
        check=False,
    )


def generate_workload(root: Path, decision_count: int) -> dict[str, int]:
    """Create a new checkout with decision_count scoped rules and source files.

    Return file/count/byte totals excluding Git metadata. Out-of-range counts
    are refused before creating root, so those requests leave no partial fixture.
    """
    # This script bounds synthetic workload sizes; 2,000 is not a product-wide
    # promise about the maximum number of decisions a user project can support.
    if not 1 <= decision_count <= 2000:
        raise ValueError("decision_count must be between 1 and 2000")
    root.mkdir(parents=True, exist_ok=False)
    (root / ".handoff").mkdir()
    (root / "docs/decisions").mkdir(parents=True)
    (root / "customer_app").mkdir()
    (root / ".handoff/config.toml").write_text(CONFIG, encoding="utf-8", newline="\n")
    (root / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8", newline="\n")
    (root / "customer_app/__init__.py").write_bytes(b"")
    (root / "README.md").write_text(
        "Constructed HandOff overhead benchmark fixture.\n", encoding="utf-8", newline="\n"
    )
    # Give each rule its own source file. A task touching feature 0000 selects one
    # rule while parsing/capture still scales with the whole decision collection.
    for index in range(decision_count):
        label = f"{index:04d}"
        decision = f"""---
schema_version: 1
id: benchmark-rule-{label}
status: accepted
applies_to:
  - "customer_app/feature_{label}.py"
checks: []
supersedes: []
---

# Benchmark rule {label}

## Decision

Keep feature {label} identifiers as strings.
Preserve leading zeros.

## Rationale

"00123" and "123" are distinct labels in this constructed fixture.
"""
        (root / f"docs/decisions/{label}-rule.md").write_text(
            decision, encoding="utf-8", newline="\n"
        )
        (root / f"customer_app/feature_{label}.py").write_text(
            f'"""Constructed feature {label}."""\n\ndef identifier(value: str) -> str:\n    return value\n',
            encoding="utf-8",
            newline="\n",
        )
    # Commit setup before timing; otherwise repository initialization would be
    # mixed into the application-operation measurements.
    for args in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.name", "HandOff benchmark"],
        ["git", "config", "user.email", "benchmark@example.invalid"],
        ["git", "add", "."],
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-m",
            "Constructed benchmark fixture",
        ],
    ):
        result = _command(args, cwd=root)
        if result.returncode:
            raise RuntimeError(f"Benchmark Git setup failed at {args[1]}: {result.stderr[:500]}")
    files = [
        path
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(root).parts
    ]
    return {
        "decision_count": decision_count,
        "source_count": decision_count + 1,
        "file_count": len(files),
        "input_bytes": sum(path.stat().st_size for path in files),
    }


def _series(operation: Callable[[], dict[str, Any]], repeats: int) -> dict[str, Any]:
    """Retain every attempt; summarize latency only for successful samples."""
    samples: list[dict[str, Any]] = []
    for _ in range(repeats):
        started = time.perf_counter_ns()
        try:
            observation = operation()
        except Exception as exc:
            # Record failed attempts too. Avoid copying project text or exception
            # payloads into a performance artifact.
            observation = {
                "outcome": "failed",
                "error_type": type(exc).__name__,
                "error_code": getattr(exc, "code", None),
            }
        samples.append(
            {"elapsed_ms": round((time.perf_counter_ns() - started) / 1_000_000, 3), **observation}
        )
    # Keep failed/degraded samples in the report, but do not mix them into latency
    # summaries for successful operations. No successes means no summary value.
    successful = [sample["elapsed_ms"] for sample in samples if sample["outcome"] == "ok"]
    return {
        "samples": samples,
        "attempts": len(samples),
        "successful": len(successful),
        "median_ms": round(statistics.median(successful), 3) if successful else None,
        "min_ms": min(successful) if successful else None,
        "max_ms": max(successful) if successful else None,
    }


def measure_native_context(directory: Path) -> dict[str, Any]:
    """Replay a Claude session and count only the text HandOff adds to the model."""
    from handoff.adapters import guidance_cache
    from handoff.adapters.native_hooks import run_native_hook

    root = directory / "hook-checkout"
    generate_workload(root, 3)
    global_rule = root / "docs/decisions/0000-rule.md"
    global_rule.write_text(
        global_rule.read_text(encoding="utf-8").replace("customer_app/feature_0000.py", "**"),
        encoding="utf-8",
    )
    # The host starts a fresh context after compaction, keeping the same session ID.
    timeline = [
        "startup",
        "0001",
        "0002",
        "0001",
        "0002",
        "0001",
        "0002",
        "compact",
        "0001",
        "0001",
    ]
    events = []
    with patch.object(guidance_cache, "user_cache_path", return_value=directory / "cache"):
        for step in timeline:
            event: dict[str, Any] = {
                "cwd": str(root),
                "session_id": "benchmark",
                "transcript_path": str(directory / "unused.jsonl"),
            }
            if step in ("startup", "compact"):
                phase = "start"
                event.update(hook_event_name="SessionStart", source=step)
            else:
                phase = "before"
                event.update(
                    hook_event_name="PreToolUse",
                    tool_name="Edit",
                    tool_input={"file_path": str(root / f"customer_app/feature_{step}.py")},
                )
            output = io.StringIO()
            run_native_hook(
                "claude",
                phase,
                root,
                state_dir=directory / "state",
                stdin=io.StringIO(json.dumps(event)),
                stdout=output,
            )
            payload = json.loads(output.getvalue())
            context = payload.get("hookSpecificOutput", {}).get("additionalContext", "")
            events.append({"event": step, "context": context})
    return {
        "events": events,
        "events_with_context": sum(bool(item["context"]) for item in events),
        "additional_context_utf8_bytes": sum(
            len(item["context"].encode("utf-8")) for item in events
        ),
    }


def _directory_bytes(path: Path) -> int:
    """Sum logical file sizes below path; this is not allocated filesystem space."""
    return sum(file.stat().st_size for file in path.rglob("*") if file.is_file())


def _version(name: str) -> str | None:
    """Return an installed distribution version, or None when unavailable."""
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def environment_metadata() -> dict[str, Any]:
    """Return runtime/hardware labels needed to interpret local timing results."""
    git_version = _command(["git", "--version"], cwd=Path.cwd()).stdout.strip()
    memory: int | None = None
    # Hardware fields are best-effort labels; unavailable probes must not abort a run.
    with contextlib.suppress(ValueError, OSError, AttributeError):
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    cpu = platform.processor() or None
    model: str | None = None
    if sys.platform == "darwin":
        for key, field in (("machdep.cpu.brand_string", "cpu"), ("hw.model", "model")):
            observed = _command(["sysctl", "-n", key], cwd=Path.cwd()).stdout.strip()
            if observed:
                if field == "cpu":
                    cpu = observed
                else:
                    model = observed
    return {
        "python": sys.version,
        "handoff_version": _version("handoff-local"),
        "git": git_version,
        "sqlite": sqlite3.sqlite_version,
        "system": platform.system(),
        "system_release": platform.release(),
        "architecture": platform.machine(),
        "cpu": cpu,
        "machine_model": model,
        "logical_cpu_count": os.cpu_count(),
        "physical_memory_bytes": memory,
        "dependencies": {
            name: _version(name)
            for name in ("pydantic", "PyYAML", "markdown-it-py", "pathspec", "typer")
        },
    }


def benchmark_workload(directory: Path, count: int, repeats: int) -> dict[str, Any]:
    """Create a workload below directory; return timings and local-state growth.

    count chooses its decision collection and repeats controls each operation's
    sample count. Fixture setup happens before timing and sources stay unchanged.
    """
    from handoff.application import App
    from handoff.infrastructure.snapshots import capture_snapshot

    root, state = directory / "checkout", directory / "private-state"
    fixture = generate_workload(root, count)
    app = App(root, state_dir=state)
    task = app.start_task(
        "Update feature 0000 report",
        ["customer_app/feature_0000.py"],
        session_id="benchmark-session",
    )
    baseline = app.snapshot(task["baseline_snapshot_id"])
    # Storage growth excludes initial task/setup costs and includes retained briefs.
    initial_bytes = _directory_bytes(state)

    def capture() -> dict[str, Any]:
        """Return full-capture metrics without parsing decisions or saving SQL rows."""
        snapshot = capture_snapshot(
            app.checkout, app.objects, baseline_paths=[entry["path"] for entry in baseline["files"]]
        )
        return {
            "outcome": "ok",
            "snapshot_kind": snapshot["kind"],
            "snapshot_id": snapshot["snapshot_id"],
            "file_count": len(snapshot["files"]),
            "captured_bytes": sum(entry["size"] for entry in snapshot["files"]),
        }

    def prepare() -> dict[str, Any]:
        """Capture and persist a real brief; return only size/version measurements."""
        brief = app.prepare_task(task["task_id"])
        return {
            "outcome": "ok",
            "snapshot_kind": brief["receipt"]["snapshot_kind"],
            "brief_utf8_bytes": len(brief["text"].encode("utf-8")),
            "brief_text_sha256": brief["receipt"]["text_sha256"],
            "decisions_in_brief": len(brief["receipt"]["decision_versions"]),
            "omitted_group_count": len(brief["receipt"]["omitted_groups"]),
        }

    received_context = False

    def hook() -> dict[str, Any]:
        """Spawn the CLI with a host-shaped event and measure its actual response."""
        nonlocal received_context
        event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "benchmark-session",
            "cwd": str(root),
            "prompt": "Continue the recorded feature change.",
        }
        result = _command(
            [
                sys.executable,
                "-m",
                "handoff",
                "--root",
                str(root),
                "--state-dir",
                str(state),
                "hook",
            ],
            cwd=root,
            input_text=json.dumps(event),
            timeout=15,
        )
        if result.returncode:
            return {"outcome": "failed", "returncode": result.returncode}
        response = json.loads(result.stdout)
        context = response.get("hookSpecificOutput", {}).get("additionalContext")
        diagnostic = bool(result.stderr.strip())
        context_bytes = None
        if isinstance(context, str) and context:
            received_context = True
            context_bytes = len(context.encode("utf-8"))
        elif response == {} and received_context and not diagnostic:
            context_bytes = 0
        return {
            "outcome": "ok" if context_bytes is not None else "degraded",
            "context_utf8_bytes": context_bytes,
            "snapshot_kind": "brief_inputs" if context_bytes is not None else None,
            "diagnostic_present": diagnostic,
            "system_message": response.get("systemMessage"),
        }

    # Measure capture, complete preparation and a fresh hook process separately.
    # Repeated captures reuse saved objects and the OS cache; this is not cold I/O.
    measurements = {
        "project_capture_in_process": _series(capture, repeats),
        "project_prepare_in_process": _series(prepare, repeats),
        "unchanged_workspace_hook_fresh_process": _series(hook, repeats),
    }
    # Detect fixture edits that would invalidate the "unchanged workspace" workload.
    final_snapshot = capture_snapshot(
        app.checkout, app.objects, baseline_paths=[entry["path"] for entry in baseline["files"]]
    )
    final_bytes = _directory_bytes(state)
    return {
        "fixture": fixture,
        "measurements": measurements,
        "private_state_bytes_before_measurements": initial_bytes,
        "private_state_bytes_after_measurements": final_bytes,
        "private_state_growth_bytes": final_bytes - initial_bytes,
        "source_changed_during_measurements": final_snapshot["snapshot_id"]
        != baseline["snapshot_id"],
        "snapshot_policy": baseline["capture_policy"],
    }


def run_benchmarks(counts: list[int], repeats: int) -> dict[str, Any]:
    """Validate workload sizes and return a JSON-ready report from temporary checkouts."""
    if (
        not counts
        or len(set(counts)) != len(counts)
        or any(not 1 <= count <= 2000 for count in counts)
    ):
        raise ValueError("Use distinct decision counts between 1 and 2000")
    # Bound benchmark duration rather than allowing an accidental unbounded run.
    if not 1 <= repeats <= 100:
        raise ValueError("repeats must be between 1 and 100")
    with tempfile.TemporaryDirectory(prefix="handoff-benchmark-") as temporary:
        directory = Path(temporary)

        def cli_help() -> dict[str, Any]:
            """Measure process startup and help rendering without project work."""
            result = _command(
                [sys.executable, "-m", "handoff", "--help"], cwd=directory, timeout=15
            )
            return {
                "outcome": "ok"
                if result.returncode == 0 and "Usage" in result.stdout
                else "failed",
                "returncode": result.returncode,
            }

        # Store measurement limits alongside results so numbers cannot be mistaken
        # for model-quality evidence or guaranteed host-level performance.
        report = {
            "schema_version": 1,
            "measured_at_utc": datetime.now(UTC).isoformat(),
            "environment": environment_metadata(),
            "method": {
                "fixture_kind": "constructed, not a user project or model trial",
                "repeats": repeats,
                "timing_clock": "time.perf_counter_ns wall time",
                "cold_start_definition": "fresh Python process; filesystem and OS caches are not purged",
                "system_load_control": "No CPU or machine isolation; other local development processes may be active.",
                "measurement_order": [
                    "fresh_process_cli_help",
                    "project_capture_in_process",
                    "project_prepare_in_process",
                    "unchanged_workspace_hook_fresh_process",
                ],
                "cache_state": "fixtures and initial task exist before measurement; captures reuse the local object store",
                "hook_deadline_seconds": 4,
                "hook_measurement_includes": "Python process startup, CLI/application startup, brief_inputs capture, parse, selection, persistence and protocol output",
                "capture_measurement_excludes": "CLI startup, collection parsing and SQLite persistence",
                "prepare_measurement_includes": "full project capture, collection validation, selection and immutable receipt persistence",
                "history_scope": "state growth for these repetitions only; not long-term retention prediction",
            },
            "unmeasured": {
                "gui_memory_bytes": None,
                "total_host_usage": None,
                "model_quality_or_completion": None,
                "installation_size_bytes": None,
                "reason": "No GUI memory profiler, live host usage collector, model trial or installation-size measurement is part of this benchmark.",
            },
            "fresh_process_cli_help": _series(cli_help, repeats),
            "native_hook_context": measure_native_context(directory),
            "workloads": [],
        }
        for count in counts:
            workload_directory = directory / f"decisions-{count}"
            workload_directory.mkdir()
            report["workloads"].append(benchmark_workload(workload_directory, count, repeats))
        return report


def main() -> None:
    """Parse workload options and write the measured report to the selected file."""
    parser = argparse.ArgumentParser(description=__doc__)
    # Default sizes compare a small and larger constructed collection. Three
    # repetitions provide a quick local summary, not a statistical performance claim.
    parser.add_argument("--counts", nargs="+", type=int, default=[100, 1000])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = run_benchmarks(args.counts, args.repeats)
    except ValueError as exc:
        parser.error(str(exc))
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Measured benchmark report: {output}")


if __name__ == "__main__":
    main()
