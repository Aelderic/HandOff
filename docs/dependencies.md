# Dependencies and attribution

Exact direct versions are pinned in [`pyproject.toml`](../pyproject.toml), and
[`uv.lock`](../uv.lock) records the development resolution. The core runs locally
without a model, provider account, or Node.js runtime. Installing dependencies may
require network access.

## Runtime components

| Component | Use | Upstream license |
| --- | --- | --- |
| [Python](https://www.python.org/) | Runtime, SQLite, Git subprocesses, and isolated verifier | PSF |
| [Pydantic](https://github.com/pydantic/pydantic) | Boundary schemas | MIT |
| [pywin32](https://github.com/mhammond/pywin32) | Native Windows file locks, directory handles, and process jobs | PSF and included upstream notices |
| [PyYAML](https://github.com/yaml/pyyaml) | Safe, bounded decision metadata parsing | MIT |
| [markdown-it-py](https://github.com/executablebooks/markdown-it-py) | Markdown token maps for original source slices | MIT |
| [PathSpec](https://github.com/cpburnz/python-pathspec) | Positive path patterns | MPL-2.0 |
| [platformdirs](https://github.com/tox-dev/platformdirs) | Per-checkout local storage location | MIT |
| [Typer](https://github.com/fastapi/typer) | Command parsing and help | MIT |
| [FastAPI](https://github.com/fastapi/fastapi) | Optional authenticated local API | MIT |
| [Uvicorn](https://github.com/Kludex/uvicorn) | Optional loopback server | BSD-3-Clause |

Git is an external prerequisite. Python's SQLite module supplies local history;
SQLite itself is public domain. Guidance selection uses deterministic scopes and
literal lexical matching; the GUI filters the loaded decision list locally. The
GUI is an optional package extra, and the CLI and Markdown export remain available
without FastAPI or Uvicorn.

Development dependencies include pytest, Hypothesis, Ruff, mypy, Import Linter,
HTTPX, and build tooling. Their versions are also recorded in the project files.
License names above reflect the pinned distributions' metadata and license files;
consult the installed packages for their complete notices and transitive licenses.
The HandOff wheel does not vendor those packages' source.

## External contracts

The parser relies on markdown-it-py source maps and the pinned PathSpec matching
behavior. The browser packages static assets through FastAPI. The native adapters follow each
host’s command-hook contract. [Claude Code](https://code.claude.com/docs/en/hooks) ·
[Codex CLI](https://learn.chatgpt.com/docs/hooks) ·
[Gemini CLI](https://geminicli.com/docs/hooks/reference/) ·
[GitHub Copilot CLI](https://docs.github.com/en/copilot/reference/hooks-reference)
Representative parser, matcher, browser, and hook contracts live in the
[test suite](../tests/); rerun them when upgrading dependencies or host support.
Live host delivery still requires a separate smoke test with a recorded version.
