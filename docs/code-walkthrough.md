# Where to make a change

| When changing | Start here | Tests |
| --- | --- | --- |
| Decision format, replacement chains, or path matching | [Parser](../src/handoff/infrastructure/documents.py), [models](../src/handoff/domain/models.py), [decision rules](../src/handoff/domain/decisions.py) | [Decision tests](../tests/unit/test_decisions.py), [path tests](../tests/unit/test_paths.py) |
| Which wording enters a brief and how its size is bounded | [Selection](../src/handoff/domain/selection.py) | [Selection and coverage tests](../tests/unit/test_selection.py) |
| Git discovery, snapshots, or private storage | [Git checkout](../src/handoff/infrastructure/git.py), [snapshots](../src/handoff/infrastructure/snapshots.py), [database](../src/handoff/infrastructure/database.py) | [Snapshot tests](../tests/integration/test_snapshots.py), [database tests](../tests/integration/test_database.py) |
| Starting, reviewing, or closing a task | [Application service](../src/handoff/application/service.py), [checkout context](../src/handoff/application/context.py) | [Task workflows](../tests/integration/test_application.py) |
| Trust, verifier execution, or freshness | [Check service](../src/handoff/application/checks.py), [runner](../src/handoff/infrastructure/checks.py), [subprocess helper](../src/handoff/infrastructure/check_helper.py) | [Verifier tests](../tests/integration/test_checks.py) |
| CLI, hooks, or browser | [Command definitions](../src/handoff/cli.py), [native agent hooks](../src/handoff/adapters/native_hooks.py), [local API](../src/handoff/web/app.py) | [Interface contracts](../tests/contracts/), [browser tests](../tests/browser/) |

To trace a change end to end, follow the two-clone demo. One developer shares a
decision through Git. The other produces a brief, changes an input outside the
initial task scope, and checks the result before and after a fix. Each assertion
in the demo corresponds to an observation available through HandOff.
[Demo](../scripts/demo.py) · [Regression test](../tests/evaluation/test_two_clones.py)
