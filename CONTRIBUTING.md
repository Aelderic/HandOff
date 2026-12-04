# Contributing to HandOff

Open an issue for a bug or feature idea. For bugs, include the HandOff version,
Python version, operating system, commands, and a small project that demonstrates
the problem. Use fictional data in examples. For a security issue, use the
[private reporting process](SECURITY.md).

## Set up a development checkout

Fork and clone the repository. From the repository root on macOS, Linux or Windows, use
Git, Python 3.12 or 3.13, and uv to install the locked development dependencies.

```sh
uv sync --locked --all-extras --python 3.12
uv run --locked --all-extras handoff --version
uv run --locked --all-extras pytest
```

The CLI entry point in the development environment uses the checked-out code.
Changes to package dependencies belong in both `pyproject.toml` and `uv.lock`.

## Before opening a pull request

Keep each commit focused on one behavior or maintenance change. Describe the
problem, the expected outcome, and the checks you ran in the pull request. Add a
regression test for a bug and update the public guide when a workflow changes.

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run lint-imports
uv run --locked --all-extras pytest
uv build
uv run python scripts/smoke_wheel.py dist/*.whl --gui
```

Run the wheel check with one wheel in `dist/`. It installs into a fresh
environment outside the checkout and verifies the console command and bundled
resources. For changes to the browser interface, run the rendered tests too.

```sh
uv sync --locked --all-extras --group browser
uv run --locked --all-extras --group browser playwright install chromium
uv run --locked --all-extras --group browser pytest tests/browser
```

On Linux, Playwright can install system dependencies with
`playwright install --with-deps chromium`. CI runs the full suite, lint, types and Chromium on Linux with Python 3.12.
macOS exercises Python 3.13. Windows tests the Python 3.12 runtime used by the
PowerShell install instructions. Both cover native filesystem, process and CLI
behavior. Each platform installs the wheel in a clean environment.

## Code and compatibility

Keep decision selection and coverage rules independent of storage and interface
code. Route CLI, browser, and hook actions through the same application service.
Preserve stored task history when changing the schema. Scope trust to an
explicit local action and exercise retry or failure paths for mutations that
cross storage boundaries. [Architecture](docs/architecture.md) · [Code walkthrough](docs/code-walkthrough.md)

Contributions are distributed under the project's [MIT license](LICENSE).
