---
schema_version: 1
id: immutable-inputs
status: accepted
applies_to:
  - "src/handoff/infrastructure/snapshots.py"
  - "src/handoff/application/**"
  - "src/handoff/domain/evidence.py"
checks: []
supersedes: []
---

# Tie evidence to immutable working copy captures

## Decision

Capture supported working-tree bytes, including existing edits, before recording
a task baseline or authoritative preparation. Compare the baseline with later
captures independently of commits and staging. Retain content-addressed objects
and make independent writable copies for a run. Calculate freshness separately
from a check's recorded verdict.

## Rationale

A commit does not describe dirty files received by an agent. Hashing files and
then testing mutable originals can mislabel a result. Content-addressed objects
share identical bytes across captures without sharing writable run files.

## Downside

Captures take disk space and time. Unstable, unsupported, or oversized inputs need
explicit failures. Bounded rescanning does not provide an atomic snapshot against
a hostile racing process.

## Rejected alternative

Treat the current Git commit and a successful command exit as sufficient evidence.
That loses dirty starting state and cannot identify the file bytes tested.

## Revisit when

Measured workloads exceed the capture limits. Extend the supported input profile
and its tests before changing the meaning of an existing snapshot kind.
