---
schema_version: 1
id: markdown-authority
status: accepted
applies_to:
  - "src/handoff/**"
checks: []
supersedes: []
---

# Keep shared Markdown authoritative

## Decision

Shared decision documents and `.handoff/config.toml` are authoritative project
inputs. Build the current index from one captured, validated generation. Preserve
historical decision versions, briefs, and task evidence when rebuilding it. Never
substitute cached guidance for an invalid current collection.

## Rationale

Git supplies review, sharing, and history without another collaboration service.
Making a developer's SQLite database authoritative would require reconciliation
and make checkout behavior depend on which database was copied.

## Downside

Every document edit creates a new version, including formatting changes. Malformed
current files block preparation until corrected.

## Rejected alternative

Edit decisions primarily in SQLite and export Markdown later. That creates two
possible authorities and a harder recovery direction.

## Revisit when

A demonstrated collaboration need cannot be represented by shared files and Git
review. Any replacement must define conflict and recovery behavior.
