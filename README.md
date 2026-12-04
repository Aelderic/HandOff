# HandOff

HandOff brings a team’s Git-tracked decisions to the coding agent editing the affected files. It
works locally with Claude Code, Codex CLI, Gemini CLI and GitHub Copilot CLI.

Suppose `00123` and `123` belong to different customers. You record that detail in the pull request
that fixes the importer. A week later, a teammate using a different agent pulls your change and
refactors the same file. Their agent receives “Keep customer identifiers as strings” and the path to
the decision, without anyone finding the old PR or pasting a chat transcript.

[Install](#install) · [Quickstart](#quickstart) · [Agent support](#agent-support) · [Context budget](#see-what-your-agent-receives) · [Run the demo](#run-the-demo)

![HandOff’s decision library showing reviewed rules alongside an active task](docs/images/handoff.jpg)

## Install

Use Git and uv on macOS, Linux or Windows. This installs the CLI and browser interface from the
default branch. [Install uv](https://docs.astral.sh/uv/getting-started/installation/)

```sh
uv tool install --python 3.12 'handoff-local[gui] @ git+https://github.com/Aelderic/handoff'
uv tool update-shell
```

Open a fresh terminal and run `handoff --version`.

<details>
<summary>Install from a clone or source ZIP, update, or uninstall</summary>

Choose the command for your platform and run it from the HandOff folder containing `pyproject.toml`.

- **macOS and Linux** — Run `sh install.sh`. The installer obtains uv and Python 3.12 if needed.
- **Windows (PowerShell)** — If needed, run `winget install --id=astral-sh.uv -e` and reopen
  PowerShell. Run `uv tool install --python 3.12 '.[gui]'` and `uv tool update-shell`.
- **CLI only** — Run `uv tool install --python 3.12 .` on any supported platform.

For a GitHub install, update with `uv tool upgrade handoff-local`. For a source install, pull or
download the updated source and rerun the installer or the uv install command with
`--reinstall-package handoff-local`. Remove the tool with `uv tool uninstall handoff-local`.

</details>

## Quickstart

**1. Connect your agent.** In your **team’s Git repository**, initialize HandOff and install your
agent’s hook. Choose `claude`, `codex`, `gemini` or `copilot`.

```sh
handoff init
handoff agent install claude
```

Keep `handoff` on the agent’s PATH and start a new session. For Codex, install from the main
worktree, open the trusted project, review and trust the commands in `/hooks`, then start the new
session. [Codex hook settings](https://learn.chatgpt.com/docs/hooks)

**2. Record one decision.** Ask your agent, “Draft a HandOff decision to preserve leading zeros in
customer IDs. Scope it to the importer.” Save the reviewed record in
`docs/decisions/customer-identifiers.md`, adapting `applies_to` to your project.

```markdown
---
schema_version: 1
id: customer-identifiers
status: accepted
applies_to: ["customer_app/importer.py"]
---

# Preserve customer identifiers

## Decision

Keep customer identifiers as strings, including leading zeros.
```

**3. Share it through Git.** Mark the agreed rule `accepted`, run `handoff decision validate`, and
include the Markdown and `.handoff/config.toml` in your PR. After a teammate enables their hook and
pulls, their next matching edit can pick up the accepted wording in an existing session. Private
drafts and proposed records stay out of hook guidance.

## Agent support

Project-wide rules arrive at session start. File-specific rules match paths reported by native edit
tools. Shell commands and free-form prompts fall outside this matching.

| Agent | When the model receives a file rule | Optional `--guard` on the decision document |
| --- | --- | --- |
| Claude Code | With the edit result, for its next step | Requests confirmation through Claude’s permission flow |
| Codex CLI | Following a native `apply_patch`, for its next step | Shows a review reminder |
| Gemini CLI | After a successful edit | Shows a question and rule preview |
| GitHub Copilot CLI | After a successful edit | Requests confirmation in an interactive session |

Enable the guard with `handoff agent install claude --guard`, substituting your provider. Uninstall
with `handoff agent uninstall claude`. Claude uses local settings. The other providers use shareable
project settings. Use advisory mode for unattended Copilot sessions, which can deny a guarded edit.
To switch from the older `handoff init --claude` integration, run `handoff uninstall` first.

In ChatGPT with GitHub connected, ask for the committed decisions that apply to your change.
Availability depends on your plan and workspace. A prepared brief works with any agent that accepts
text. [GitHub in ChatGPT](https://help.openai.com/en/articles/11145903-connecting-github-to-chatgpt)

### See what your agent receives

HandOff selects rules locally. Your coding agent includes the delivered text in its own model
requests. Each native hook has a 2,048-byte default budget for model context.
When several rules match, the hook sends complete decision wording where it fits and points to
deferred rules as space allows. Revisiting a file skips wording already delivered in the session.
After compaction, matching rules can arrive again.

```sh
handoff agent preview --provider codex --path customer_app/importer.py
handoff decision show customer-identifiers --provider codex
```

The preview shows the fresh context size and how each matching rule would be delivered. Add
`--show-context` to pipe the exact text to your tokenizer. The second command reads just the
current `## Decision` section. To change the hook budget, set `max_hook_utf8_bytes` under
`[brief]` in `.handoff/config.toml`. The overall `max_utf8_bytes` ceiling also applies.
[Token measurements and limits](docs/evaluation.md#native-hook-context)

## Where HandOff fits

| If your team wants to share… | Use |
| --- | --- |
| Build commands, test commands and standing instructions | `AGENTS.md`. Both Codex and Claude Code can read it. [Codex instructions](https://learn.chatgpt.com/docs/agent-configuration/agents-md) · [Claude Code instructions](https://code.claude.com/docs/en/memory#agentsmd) |
| Architecture notes, terminology and open questions | `CONTEXT.md`. Link the document where readers and agents can find it. |
| A reviewed rule about how specific code must behave | A HandOff decision. Give it a file scope, revise or replace it through Git, and optionally connect a regression check. |

## Run the demo

The demo creates two clones and a Git remote on your machine. A reporting task grows to include the
importer. HandOff identifies the rule missing from the initial brief, runs a check that catches
`00123` becoming `123`, and marks the passing result historical when the code changes again.

```sh
git clone https://github.com/Aelderic/handoff.git
cd handoff
uv run --locked --all-extras python scripts/demo.py
```

The output includes both checkout paths and the check results. The two-clone tests also exercise a
decision going to Codex and a revision coming back to Claude.
[Example project](examples/customer-project/) · [Reproduce the results](docs/evaluation.md)

## Task briefs and reviews

Native hooks work without a HandOff task. Start one when you want a portable brief or a review
against the files as they were before editing.

```sh
handoff task start "Update the customer importer" --path customer_app/importer.py
handoff prepare
# Work in your usual editor or agent.
handoff review
handoff task close
```

Use `handoff prepare --export FILE` to save the brief outside the project or `handoff --json review`
for the full record. Run `handoff ui` for the decision library, task review and **Copy brief**. The
browser session uses a private local link printed in your terminal. Stop it with Ctrl-C.

<details>
<summary>Check execution, capture limits and private storage</summary>

- **Checks** run configured Python `unittest` methods against captured files with your user’s
  permissions. Inspect the recipe and tests before trusting them. The bundled example uses
  `handoff check inspect preserve-leading-zeros`, then `handoff check trust preserve-leading-zeros`
  and `handoff check run preserve-leading-zeros` during an active task.
  [Example configuration](examples/customer-project/.handoff/config.toml)
- **Capture** includes tracked and nonignored untracked regular files, up to 2 MiB per file, 50 MiB
  total and 5,000 files by default. Use `handoff doctor` to see the checkout’s storage location,
  capture policy and hook configuration. Add sensitive project paths to `exclude_patterns` in the
  local storage directory’s `capture-policy.json`.
- **Sharing** happens through decision Markdown and project configuration in Git. Local file
  captures may contain source code. Task history and check approvals stay in per-checkout storage.
  Briefs record their decision versions and cap output at 8,000 UTF-8 bytes.

</details>

## Contributing

HandOff is MIT-licensed and developed with Python 3.12 or 3.13 and uv.
[Contributor guide](CONTRIBUTING.md) · [Architecture](docs/architecture.md) ·
[Security reporting](SECURITY.md) · [License](LICENSE) · [Dependency notices](docs/dependencies.md)
