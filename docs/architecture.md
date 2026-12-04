# Architecture

HandOff connects reviewed project decisions to an explicit task, its observed
changes, and verification against captured inputs. Markdown and TOML are the
shared project records. Each checkout has separate local history in SQLite and a
content-addressed object store.

## Boundaries

| Layer | Responsibility | Main files |
| --- | --- | --- |
| Domain | Validate records; resolve replacements; select guidance; calculate coverage and freshness | [`domain/`](../src/handoff/domain/) |
| Application | Coordinate captures, tasks, publication, receipts, sessions, and checks | [`application/`](../src/handoff/application/) |
| Infrastructure | Read Git and files; retain objects; persist history; execute the supported verifier | [`infrastructure/`](../src/handoff/infrastructure/) |
| Interfaces | Expose the same application operations through the CLI, local browser, and advisory hooks | [`cli.py`](../src/handoff/cli.py), [`web/`](../src/handoff/web/), [`adapters/`](../src/handoff/adapters/) |

The application package composes small services: `context.py` owns checkout
registration, capture, and history primitives; `checks.py` owns trust, execution,
and freshness; `proposals.py` owns publication; and `service.py` exposes `App`
for tasks, briefs, and reviews. Interfaces keep importing `App` from
`handoff.application`.

The domain imports no application, infrastructure, or interface module. Import
Linter enforces that dependency boundary. File capture and process execution run
outside database write transactions; a checkout lock coordinates compound writes.

```mermaid
flowchart TD
    CLI[CLI] --> App[Application operations]
    Web[Local browser] --> App
    Hook[Agent hooks] --> App
    App --> Domain[Domain policy]
    App --> Capture[Git and file capture]
    App --> History[SQLite history]
    App --> Check[Trusted verifier]
    Shared[Markdown and TOML] --> Capture
    Capture --> Objects[Immutable content objects]
    Objects --> Check
```

## Task and evidence flow

1. **Start:** capture working-tree bytes, including existing edits, and retain the
   baseline decision collection. Validate that the task description and scope fit
   the configured brief envelope before saving the task.
2. **Prepare:** parse one captured generation and include required protected
   guidance intact. Store the exact text and receipt, or return explicit overflow.
3. **Supplement:** record later guidance with its own sequence and context
   generation. It cannot rewrite the initial brief.
4. **Review:** compare baseline and current file bytes independently of commits.
   Match both decision collections to changed paths, preserving initial gaps
   after a decision is removed, narrowed, or replaced.
5. **Verify:** run an explicitly trusted recipe against independent captured
   copies. Record lifecycle, verdict, and current freshness separately.
6. **Close:** retain the final capture and review. Later edits do not change the
   closed task's final review.

Preparation, export, and adapter return are distinct observations. They establish
what HandOff recorded, not model understanding or compliance.

## Persistence and recovery

The current decision index is rebuildable. Briefs, proposals, deliveries, and
check history are personal evidence and survive reindexing. Collection validation
completes before publishing current pointers; invalid current documents cannot
silently fall back to older indexed guidance.

Publishing a proposal writes the authoritative file before refreshing the index.
The operation retains its intended hash and request identity so a retry can
recognize a completed write or report an external edit. SQLite and the filesystem
do not share a transaction.

A snapshot manifest identifies its kind, capture policy, and sorted file entries.
Raw bytes and executable flags determine content identity; timestamps, branch,
and HEAD are descriptive metadata. `project` snapshots support authoritative
review and verification. Bounded `brief_inputs` snapshots support hook guidance
but cannot establish whole-project freshness. Repeated scans detect ordinary
concurrent edits without promising a universally atomic filesystem capture.

Verifier ownership uses a process-held kernel lease. After an owner exits,
abandoned queued or running checks become interrupted; they are not resumed or
terminated based solely on a stored PID.

Integration installation and removal wait at most five seconds for their shared
lock. Contention returns a storage error before changing settings or ownership
metadata, so the user can retry after the other operation completes.

## Supported execution boundary

The initial verifier supports exact standard-library `unittest` methods in trusted
Python projects. It pins the recipe, interpreter, helper, and allowed environment,
checks import origins, and detects input mutation. A fresh virtual environment
controls imports; it does not sandbox project code.

The optional browser binds one checkout to loopback, authenticates API reads and
writes, validates Host and Origin, and renders source as text. See the
[README](../README.md) for capture limits, local storage, and operating commands.
The [design decisions](decisions/) explain the main tradeoffs.

The browser's live workspace endpoint uses one transient in-memory capture to
assess changes and check freshness. Polling does not save source objects,
snapshots, reviews, briefs, or check runs. Explicit capture/verification actions
retain evidence through the existing use cases. Closed tasks expose their saved
final review separately from their runs' current freshness; bounded log reads
resolve only known run IDs inside local storage.

Native hooks read the configured decision directories with the same local exclusions
and version resolution as task preparation. A transient capture provides the rule
text without opening task history or storing source bytes. A bounded local cache
stores hashes of the session, decision ID and delivered rule. Source references
have separate receipts so an agent can still receive the full wording on a
narrower edit. Session resets clear these receipts. Explicit tasks retain their
own preparation and delivery history.

The task-based Claude hook validates JSON and event fields before initializing application storage.
Checking that the event's working directory belongs to the registered checkout
still requires application setup. CLI syntax errors retain Typer's diagnostics
but exit with 1, avoiding the host's blocking exit code 2 even before hook dispatch.
Errors in the shell or Python launcher remain outside this CLI boundary.

The task-based Claude hook starts its four-second application-work budget before constructing
`App`, including checkout lock waits. Deadline cancellation bypasses ordinary
I/O/error recovery and unwinds transaction cleanup. Delivery recording uses the
remaining budget after one JSON response is flushed; a late receipt remains
unconfirmed. Interpreter/import startup and response transport are outside that
timer and remain subject to the installed hook's five-second host timeout. This
is a bounded application-work policy, not a universal real-time guarantee.

## Code walkthrough

Follow the [code walkthrough](code-walkthrough.md) for the reading order, named
functions, test examples, and questions to understand at each stage. It starts
with the customer example and pure domain rules, then traces capture, application
operations, verification, and interfaces.
