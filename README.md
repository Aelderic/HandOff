# HandOff

HandOff shares file-specific engineering decisions across Claude Code, Codex CLI, Gemini CLI,
and GitHub Copilot CLI. Write a rule in Markdown, review it in a pull request, and the next
developer's agent can pick it up when it edits the affected file.

Suppose `00123` and `123` identify different customers. You fix the importer with Claude and
commit a rule to preserve leading zeros. A teammate pulls your change and refactors the importer
with Codex. Their hook supplies the exact rule and its source during the edit.

[Install](#install) · [Quickstart](#quickstart) · [Agent support](#agent-support) · [Context and privacy](#context-and-privacy) · [Try the demo](#try-the-demo)

![HandOff’s local decision library with a reviewed rule and the active task](docs/images/handoff.jpg)

## Install

Install the CLI and browser interface with Git and uv on macOS, Linux, or Windows (PowerShell).
[Install uv](https://docs.astral.sh/uv/getting-started/installation/)

```sh
uv tool install --python 3.12 'handoff-local[gui] @ git+https://github.com/Aelderic/handoff'
uv tool update-shell
```

Open a fresh terminal and run `handoff --version`.

<details>
<summary>Source installs, updates, and removal</summary>

For a source install, run from the directory containing `pyproject.toml`.

- **macOS and Linux** — Run `sh install.sh`. The installer can obtain uv and Python 3.12.
- **Windows (PowerShell)** — With uv installed, run `uv tool install --python 3.12 '.[gui]'` and
  `uv tool update-shell`.
- **CLI only** — Run `uv tool install --python 3.12 .` on any supported platform.

Update a GitHub install with `uv tool upgrade handoff-local`. For a source install, get the
latest source and rerun `sh install.sh` or add `--reinstall-package handoff-local` to the uv
install command. Remove either install with `uv tool uninstall handoff-local`.

</details>

## Quickstart

**1. Connect your agent.** In your team's Git repository, choose `claude`, `codex`, `gemini`,
or `copilot`.

```sh
handoff init
handoff agent install claude
```

Keep `handoff` on your agent's PATH and start a new session. For Codex, install from the main
worktree, review and trust the commands in `/hooks` in the trusted project, then start the
session. [Codex hook settings](https://learn.chatgpt.com/docs/hooks)

**2. Write one decision.** Save this as `docs/decisions/customer-identifiers.md` and adapt
`applies_to` to your project. Put the rule under `## Decision` and any rationale in a later section.

```markdown
---
schema_version: 1
id: customer-identifiers
status: accepted
applies_to: ["customer_app/importer.py"]
---

# Preserve customer identifiers

## Decision

Keep customer identifiers as strings. Preserve leading zeros.
```

**3. Preview and share it.** Check which decision a fresh hook would send for the importer.

```sh
handoff decision validate
handoff agent preview --provider claude --path customer_app/importer.py
```

With this record saved using LF line endings, the terminal shows the rule and its cost.

```text
Fresh hook context · 157 of 2,048 UTF-8 bytes
  customer-identifiers  [full]
    docs/decisions/customer-identifiers.md · 139 bytes for the full rule
```

Commit the reviewed Markdown and `.handoff/config.toml`. A teammate with the hook enabled can
pull the change and receive the rule on their next matching edit, even in an existing session.

## Agent support

Project-wide rules are eligible at session start. File matching uses paths reported by native
edit tools. Shell commands and chat prompts fall outside this matching.

| Agent | When file guidance reaches the model | Optional guard for edits to a decision document |
| --- | --- | --- |
| Claude Code | With the native edit result, for the next step | Requests confirmation through Claude’s permission flow |
| Codex CLI | After a native `apply_patch`, for the next step | Displays a review reminder |
| Gemini CLI | After a successful native file edit | Displays a question and a preview |
| GitHub Copilot CLI | After a successful native file edit | Requests confirmation in interactive sessions |

Enable the guard with `handoff agent install claude --guard` or remove the hook with
`handoff agent uninstall claude`, substituting your provider. Use advisory mode for unattended
Copilot sessions. Claude uses local settings. The other agents use shareable project settings.
Migrating from `handoff init --claude`? Run `handoff uninstall` before installing the native hook.

A connected ChatGPT workspace can read committed decisions through GitHub. For other agents,
export a task brief as text. [GitHub in ChatGPT](https://help.openai.com/en/articles/11145903-connecting-github-to-chatgpt)

## Context and privacy

HandOff selects decisions locally without calling a model. Your coding agent sends the delivered
text in its own model requests. Native hooks default to **2,048 UTF-8 bytes per response**.
They send complete rules that fit, reference others as space allows, and skip wording already
delivered in the same context. After compaction, matching rules can arrive again.

```sh
handoff agent preview --provider claude --path customer_app/importer.py --show-context
handoff decision show customer-identifiers --provider claude
```

Use `--show-context` to pipe the exact preview to a tokenizer. Use `decision show` to read one
approved section. In a ten-event replay, HandOff added **191 tokens across five events** with
`o200k_base`. Configure `[brief].max_hook_utf8_bytes` within the overall `max_utf8_bytes` limit
in `.handoff/config.toml`. [Measurements and limits](docs/evaluation.md#native-hook-context)

Git shares decisions and project configuration. Hooks read the configured decision directories.
Starting a task can also capture source files in private, per-checkout storage alongside task
history, drafts, and check approvals. Use `handoff doctor` to locate that storage. Add sensitive
paths to `exclude_patterns` in its `capture-policy.json` before starting a task.

## Where HandOff fits

Keep standing instructions in `AGENTS.md` or `CLAUDE.md` and background material in `CONTEXT.md`.
Use a HandOff decision for a reviewed rule that should reach the agent editing a particular
file. You can also attach a regression check to the rule.

## Try the demo

Follow the customer identifier rule through two temporary Git clones on your machine. The demo
shows the rule missing from a task's initial brief, the regression check catching the lost
leading zeros, and the passing result after the fix. It runs without an AI account.

```sh
git clone https://github.com/Aelderic/handoff.git
cd handoff
uv run --locked --all-extras python scripts/demo.py
```

[Example project](examples/customer-project/) · [Two-clone walkthrough](docs/evaluation.md#two-clone-demo)

<details>
<summary>Use a task brief, review changes, or run a check</summary>

Start an optional task for a portable brief or a review against the files before editing.

```sh
handoff task start "Update the customer importer" --path customer_app/importer.py
handoff prepare
# Make the change in your editor or coding agent.
handoff review
handoff task close
```

Use `handoff ui` to browse decisions and copy a brief via a private local link.
`handoff prepare --export FILE` saves the brief outside the project.

Checks run Python `unittest` methods with your user permissions. Use `handoff check inspect ID`
to inspect the recipe and read the test before granting trust. During a task, use
`handoff check trust ID` and `handoff check run ID`. [Example configuration](examples/customer-project/.handoff/config.toml)

</details>

## Contributing

HandOff is MIT-licensed and developed with Python 3.12 or 3.13 and uv.
[Contributor guide](CONTRIBUTING.md) · [Architecture](docs/architecture.md) ·
[Security reporting](SECURITY.md) · [License](LICENSE) · [Dependency notices](docs/dependencies.md)
