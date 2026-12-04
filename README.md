# HandOff

HandOff brings a team’s accepted project decisions into its coding agents. Record
“keep leading zeros in customer IDs” once in Git. When another teammate’s agent
edits the importer, it can see the rule and its source in the conversation.

Use native hooks with Claude Code, Codex CLI, Gemini CLI or GitHub Copilot CLI.
Any agent that accepts text can also use an explicit brief. HandOff runs locally. The team
shares Markdown decisions and TOML configuration through Git. Tasks, check
approvals and captured files stay in each developer’s checkout-specific storage.

![HandOff’s decision library with search, a status filter, and the active task alongside three shared rules](docs/images/handoff.jpg)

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

The first developer commits a rule about customer IDs. The second pulls it, starts
a reporting task, and edits the importer. Look for `missing_initial_guidance` in
the output. The check then fails when `00123` becomes `123`, passes after the fix,
and becomes historical after another edit. The output includes the locations of
both clones so you can inspect them. [Example project](examples/customer-project/)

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

You can ask your coding agent, “Draft a HandOff decision to keep leading zeros
in customer IDs, scoped to the importer.” Review its proposed Markdown, mark it
`accepted` when the team agrees, run `handoff decision validate`, and share the
record and `.handoff/config.toml` through your usual Git review. Once a teammate
pulls the accepted version into their checkout, their next matching hook can
surface the rule, even in an existing session. Each developer’s conversation
and private task history stay separate.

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
| Claude Code | Before the edit | Requests confirmation through Claude’s permission flow |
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
