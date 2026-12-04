# HandOff

HandOff helps teammates carry project decisions between coding agents. A teammate
can record “keep leading zeros in customer IDs,” open it for review in Git, and
have that rule appear in another developer's brief when their agent touches the
importer. If work expands beyond the planned files, HandOff shows which decisions
the original brief missed.

The team shares Markdown decisions and a TOML configuration. Tasks, brief history,
check approvals, and captured files stay in each developer's checkout-specific
local storage. Any agent that accepts text can use a brief. Claude Code also has
an optional hook integration. HandOff runs locally without a model or an API key.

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

Run `handoff decision validate`. Review and commit the decision and
`.handoff/config.toml` through your usual Git workflow. Each teammate installs
HandOff, pulls those files, and runs `handoff doctor` in their own checkout.

**2. Give an agent a brief.** Start one task in your checkout. Name the files
you plan to change and run `prepare` to print the relevant decisions.

```sh
handoff task start "Update the customer importer" --path customer_app/importer.py
handoff prepare
```

Paste the output into your coding agent, or use `handoff prepare --export FILE`
to save a new Markdown file outside the project. Add a newly relevant file
with `handoff prepare --path FILE`. For automatic advisory guidance in Claude
Code, run `handoff init --claude` in each checkout. Keep its generated
`.claude/settings.local.json` out of version control. To remove owned hooks, run
`handoff uninstall` before removing the installed tool.

**3. Review and hand over the change.** Run `handoff review` to compare the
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
