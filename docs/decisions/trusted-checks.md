---
schema_version: 1
id: trusted-checks
status: accepted
applies_to:
  - "src/handoff/infrastructure/checks.py"
  - "src/handoff/infrastructure/check_helper.py"
  - "src/handoff/application/**"
checks: []
supersedes: []
---

# Start with one explicit trusted verification recipe

## Decision

Run configured exact standard-library `unittest` methods in the initial verifier.
Require local trust for the pinned execution fingerprint. Use captured project
copies and a fresh isolated Python environment. A full pass requires every
selected method to succeed without skips or expected failures. Keep timeout,
cancellation, incomplete execution, and input mutation as distinct outcomes.

## Rationale

A narrow recipe makes import locations, selected methods, and evidence inspectable.
Project tests execute developer code; a virtual environment controls imports but
does not sandbox filesystem or network access.

## Downside

Projects needing third-party dependencies or another runner cannot yet obtain a
verified result through HandOff. An unchanged trusted recipe still permits edited
test code, so the verifier is intended for trusted projects.

## Rejected alternative

Allow arbitrary shell commands immediately. Their dependencies, environments,
working directories, and process behavior need additional contracts.

## Revisit when

A real project needs another runner and its adapter can pin inputs, check origins,
and represent incomplete results without weakening the initial profile.
