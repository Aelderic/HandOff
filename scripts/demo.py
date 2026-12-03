#!/usr/bin/env python3
"""Demonstrate shared decisions and checkout-local verification in two Git clones.

Alice shares a decision about customer IDs. Bob starts a reporting task and
later edits the importer, bringing that decision into scope. Use --output
to choose where the script saves both clones and the resulting evidence.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def run_git(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Run fixture Git commands independently of personal configuration or hooks."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0"
    )
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}", *arguments],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
    )


def git(checkout: Path, *arguments: str) -> str:
    """Return the output of a Git command in a fixture checkout."""
    return run_git("-C", str(checkout), *arguments).stdout.strip()


def commit(checkout: Path, message: str) -> None:
    """Commit the fixture changes with a demo author identity."""
    git(checkout, "add", "--all")
    git(
        checkout,
        "-c",
        "user.name=HandOff demonstration",
        "-c",
        "user.email=demo@example.invalid",
        "commit",
        "-m",
        message,
    )


def prepare_two_clones(output: Path) -> tuple[Path, Path]:
    """Create two clones and deliver Alice's reviewed decision to Bob through Git."""
    output.mkdir(parents=True, exist_ok=True)
    remote = output / "remote.git"
    alice = output / "alice"
    bob = output / "bob"
    for path in (remote, alice, bob):
        if path.exists():
            raise ValueError(f"Demo destination already exists: {path}")
    run_git("init", "--bare", "--initial-branch=main", str(remote))
    run_git("clone", str(remote), str(alice))
    shutil.copytree(PROJECT_ROOT / "examples/customer-project", alice, dirs_exist_ok=True)
    # Bob must clone before Alice shares the rule.
    decision = Path("docs/decisions/customer-identifiers.md")
    decision_path = alice / decision
    decision_bytes = decision_path.read_bytes()
    decision_path.unlink()
    commit(alice, "Create standard-library customer fixture")
    git(alice, "push", "-u", "origin", "main")
    run_git("clone", str(remote), str(bob))
    decision_path.write_bytes(decision_bytes)
    commit(alice, "Share the reviewed customer identifier decision")
    git(alice, "push", "origin", "main")
    assert not (bob / decision).exists()
    git(bob, "pull", "--ff-only")
    assert (bob / decision).read_bytes() == decision_bytes
    return alice, bob


def run_journey(output: Path) -> dict[str, Any]:
    """Run the demo, save its evidence to observations.json and return that record."""
    from handoff.application import App

    alice, bob = prepare_two_clones(output)
    app = App(bob, state_dir=output / "local-state")
    patches = PROJECT_ROOT / "examples/patches"
    check_id = "preserve-leading-zeros"

    # This edit predates the task and belongs to its baseline.
    with (bob / "README.md").open("a") as stream:
        stream.write("\nExisting personal notes before task start.\n")
    task = app.start_task(
        "Add a report showing imported customer counts", ["customer_app/reports.py"]
    )
    brief = app.prepare_task()
    assert not brief["receipt"]["decision_versions"], (
        "The importer rule is outside the initial report scope."
    )

    git(bob, "apply", str(patches / "violating.patch"))
    with (bob / "customer_app/reports.py").open("a") as stream:
        stream.write('\n\ndef report_title() -> str:\n    return "Imported customer counts"\n')
    review = app.review_task()
    findings = review["findings"]
    assert findings["missing_initial_guidance"], (
        "The importer expansion must expose the initial gap."
    )
    assert "README.md" not in review["changed_paths"], "Pre-existing edits belong to the baseline."

    app.trust_check(check_id)
    bad = app.create_check_run(check_id)
    bad = app.execute_check_run(bad["run_id"])
    assert bad["verdict"] == "failed", bad
    git(bob, "apply", str(patches / "fix.patch"))
    good = app.create_check_run(check_id)
    good = app.execute_check_run(good["run_id"])
    assert good["verdict"] == "passed", good
    matching = app.check_run(good["run_id"])
    assert matching["freshness"] == "matches_recorded_inputs", matching

    # Even a comment changes the inputs covered by the recorded pass.
    with (bob / "customer_app/importer.py").open("a") as stream:
        stream.write("\n# A later edit makes the previous capture historical.\n")
    historical = app.check_run(good["run_id"])
    assert historical["verdict"] == "passed"
    assert historical["freshness"] == "historical", historical

    # Review still compares against the task baseline after Git is clean.
    commit(bob, "Complete the constructed reporting task")
    final_review = app.review_task()
    assert "customer_app/importer.py" in final_review["changed_paths"]
    assert git(bob, "status", "--porcelain") == ""
    closed = app.close_task()

    result = {
        "schema_version": 1,
        "kind": "constructed deterministic demonstration",
        "checkout_alice": str(alice),
        "checkout_bob": str(bob),
        "task_id": task["task_id"],
        "initial_brief_id": brief["brief_id"],
        "missing_initial_guidance": findings["missing_initial_guidance"],
        "violating_run": {"run_id": bad["run_id"], "verdict": bad["verdict"]},
        "corrected_run": {
            "run_id": good["run_id"],
            "verdict": good["verdict"],
            "freshness_before_later_edit": matching["freshness"],
            "freshness_after_later_edit": historical["freshness"],
        },
        "changed_paths_after_commit": final_review["changed_paths"],
        "closed_state": closed["state"],
        "limits": "Constructed software demonstration; no live agent or human trial.",
    }
    (output / "observations.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def main() -> None:
    """Parse the output location, run the journey and print its JSON observations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, help="Directory for the repositories, private state and observations"
    )
    args = parser.parse_args()
    output = args.output or Path(tempfile.mkdtemp(prefix="handoff-demo-"))
    print(json.dumps(run_journey(output.resolve()), indent=2))


if __name__ == "__main__":
    main()
