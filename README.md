# HandOff

HandOff brings a team’s reviewed decisions into its coding agents when they
work on the affected files.

Alice uses Codex CLI. Bob uses Claude Code. They agree that customer IDs like
`00123` must keep their leading zeros. Alice asks Codex to draft the decision
and includes it in her usual pull request. After review, Bob pulls the accepted
record. The next time Claude edits the importer, HandOff supplies the rule and
its source. Bob can keep working without asking Alice what they decided or
pasting anything into his session.

HandOff runs locally and delivers decisions through hooks for Claude Code,
Codex CLI, Gemini CLI and GitHub Copilot CLI. Each developer connects their
agent in their checkout. Git carries the team’s decision files. HandOff leaves
chat transcripts and private task history out of that exchange.

![HandOff’s decision library with search, a status filter, and the active task alongside three shared rules](docs/images/handoff.jpg)

## When to use HandOff, AGENTS.md or CONTEXT.md

| What your teammate needs | Where to put it |
| --- | --- |
| “Run `pytest` before submitting a change.” | **`AGENTS.md`** for standing project or directory instructions. Codex and Claude Code can both read it. Claude’s *Project instructions* setting controls how it loads alongside `CLAUDE.md`. [Codex instructions](https://learn.chatgpt.com/docs/agent-configuration/agents-md) · [Claude Code instructions](https://code.claude.com/docs/en/memory#agentsmd) |
| “How does the import pipeline work, and what are we still deciding?” | **`CONTEXT.md`** for background and open questions. Link it from your instructions or ask your agent to read it. |
| “Preserve leading zeros whenever the importer changes.” | **HandOff** for a reviewed decision with a file scope. The same record supplies the wording and source to either agent on a matching edit. An accepted replacement takes over once it reaches the checkout. |

For a small project with stable conventions, a shared instruction file may be
all you need. HandOff pays off when a task changes scope. In the bundled demo,
a reporting change reaches the importer. HandOff’s optional task review finds
the rule missing from the original brief, and a trusted check shows that the
edit turned `00123` into `123`. The reviewer can see which decision and check
apply without reconstructing the original conversation. [Runnable demo](#try-it-with-two-teammates-checkouts)

## Install

Install Git and clone HandOff, or download and extract the source ZIP. Run the
installation command from the directory containing `pyproject.toml`.

```sh
git clone https://github.com/Aelderic/handoff.git
cd handoff
```

- **macOS and Linux:** run `sh install.sh`. The script installs uv and Python 3.12 if needed.
- **Windows (PowerShell):** install uv with `winget install --id=astral-sh.uv -e` if needed. In a new terminal in the source directory, run `uv tool install --python 3.12 '.[gui]'`, then `uv tool update-shell`.

Open a new terminal and run `handoff --version`. For a CLI-only install on any
platform, use `uv tool install --python 3.12 .`. To update, pull the current source
and rerun the shell installer or add `--reinstall-package handoff-local` to the uv
install command. To remove the tool, run `uv tool uninstall handoff-local`.

## Try it with two teammates' checkouts

From the HandOff source folder, run the bundled demo. It creates a temporary Git
remote and two clones on your machine.

```sh
uv run --locked --all-extras python scripts/demo.py
```

Look for `missing_initial_guidance`, the failed and corrected check results,
and the paths to both clones. The two-clone tests also exercise a decision
going to Codex and a revision coming back to Claude.
[Reproduce both workflows](docs/evaluation.md) · [Example project](examples/customer-project/)

## Use it in your team

**1. Record one decision.** In the Git project your team works on, run
`handoff init`. It creates shared configuration and a decision directory.
For example, a team with a Python importer might save the following as
`docs/decisions/customer-identifiers.md`. Set `applies_to` to a path or pattern
in your own project.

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

Ask your agent, “Draft a HandOff decision to keep leading zeros in customer IDs,
scoped to the importer.” Review the Markdown, mark it `accepted` when the team
agrees, run `handoff decision validate`, and share the record and
`.handoff/config.toml` through Git. Private drafts and decisions marked
`proposed` stay out of hook guidance. After a teammate pulls, their next
matching edit can pick up the accepted wording in an existing session.

**2. Connect your usual agent.** In the project checkout, install the integration
for your agent, then start a new session there. For example, if you use Claude Code:

```sh
handoff agent install claude
```

Use `codex`, `gemini` or `copilot` for the other CLIs. Keep `handoff` on the agent’s PATH.
For Codex, install from the main worktree, open the trusted project in Codex CLI,
review and trust the HandOff commands in `/hooks`, then start a new session.
Linked worktrees use their own decision files and private capture policy.
[Codex hook settings](https://learn.chatgpt.com/docs/hooks)

Global rules appear at session start. File-specific rules appear when a supported
edit tool touches a matching path. For example, editing the customer importer
surfaces its rule, while editing an unrelated README can proceed quietly. Shell
commands and free-form prompts are outside this file matching.

| Agent | When the agent sees a file rule | With `--guard`, before editing the accepted decision document itself |
| --- | --- | --- |
| Claude Code | With the edit tool’s result, for the model’s next step | Requests confirmation through Claude’s permission flow |
| Codex CLI | At an `apply_patch` call, for the model’s next step | Shows a review reminder |
| Gemini CLI | After a successful edit | Displays the question and rule preview in the terminal |
| GitHub Copilot CLI | After a successful edit | Requests confirmation in an interactive CLI session |

Use `handoff agent install claude --guard` to enable the extra review, substituting
your provider name. Host permission settings govern how a request is handled.
Uninstall with `handoff agent uninstall claude`. Claude uses local settings.
Codex, Gemini and Copilot use project settings that teammates can review and share in Git.
Share the default advisory configuration for unattended Copilot sessions. Copilot
autopilot can deny a guarded decision edit, and guarded installs require `handoff`
on every participating teammate’s PATH.
The hooks read accepted decisions and cache hashes to suppress repeated guidance.
Prompts, transcripts and edited source text stay out of the hook cache.

**Using standard ChatGPT?** In a chat with the GitHub app connected to your team’s
repository, ask “Read the accepted decisions under `docs/decisions/` that apply
to the customer importer and cite the files.” This retrieves committed Markdown
on demand. Publishing a decision uses the coding agent or the team’s Git workflow.
GitHub app availability depends on the workspace and ChatGPT surface.
[Connecting GitHub to ChatGPT](https://help.openai.com/en/articles/11145903-connecting-github-to-chatgpt)

**3. Track a task when you need a handover.** For a baseline, portable brief or
review history, start a task before editing. This is optional for native hooks.

```sh
handoff task start "Update the customer importer" --path customer_app/importer.py
handoff prepare
```

Paste the brief into any agent, or use `handoff prepare --export FILE` to save it
outside the project. Existing task-based Claude installs (`handoff init --claude`)
can switch to native hooks by running `handoff uninstall` first.

Run `handoff review` to compare the
working tree with the task's starting files, including changes already committed
during the task. For the full review record, run `handoff --json review` or pipe
`handoff review` to another tool. Run any configured check you have inspected
and trust, then close the task.

```sh
# The bundled example configures this check.
handoff check inspect preserve-leading-zeros
handoff check trust preserve-leading-zeros
handoff check run preserve-leading-zeros
handoff task close
```

A project can use briefs and reviews with zero checks configured. In a pull
request, share the code and decision changes plus any results you want your
teammates to see. Their next task starts from their own local baseline.
[Example check configuration](examples/customer-project/.handoff/config.toml)

## Browser interface

Run `handoff ui` inside a project. Browse decisions, start a task, then use
**Prepare brief** and **Copy brief** to bring its guidance into your agent.
The server prints a private local link. Keep the terminal open and press Ctrl-C to stop.
If you refresh and lose access, reopen the printed link.

## Storage and verification

- `handoff doctor` shows the checkout, local data directory, active task, and
  capture policy. Default capture includes tracked and nonignored untracked
  regular files up to 2 MiB each, 50 MiB total, and 5,000 files. Built-in
  exclusions cover common sensitive paths. Add project-specific exclusions in
  the local data directory's `capture-policy.json` using an `exclude_patterns`
  array. Captures can contain source code.
- Each brief records the exact decision versions it used. Its UTF-8 budget is
  capped at 8,000 bytes. If required wording exceeds the budget, preparation
  reports the overflow.
- The verifier runs exact Python standard-library `unittest` methods against
  captured copies. Project tests execute with your user's permissions. Review
  the implementation and test changes before running a trusted recipe. Each
  result records its input version so you can see when later edits make it stale.

## Contribute

Development uses Python 3.12 or 3.13 and uv. The project includes a test suite,
architecture checks, and a clean-wheel installation test. [Contributor guide](CONTRIBUTING.md)
· [Architecture](docs/architecture.md) · [Security reporting](SECURITY.md)

HandOff is released under the [MIT License](LICENSE). Its dependencies carry
their own licenses. [Dependency attribution](docs/dependencies.md)
