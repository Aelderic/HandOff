# Reproducing the example and benchmarks

## Two-clone demo

Run from the HandOff source repository. The demo creates a local remote and two
working copies under a new temporary directory, then prints a JSON record.

```sh
uv run --locked --all-extras python scripts/demo.py
```

Inspect `missing_initial_guidance`, the failed and corrected check verdicts, and
the corrected run's freshness before and after a later edit. To choose where
the demo saves the repositories and observations, pass `--output DIRECTORY`.
[Demo source](../scripts/demo.py)

Run the two-clone tests to check the native handoff in both directions.

```sh
uv run --locked pytest -q tests/evaluation/test_two_clones.py
```

The round-trip test sends representative Codex and Claude hook events against
two real Git clones. It checks that a proposal stays quiet, Codex receives the
accepted rule after a pull, and an existing Claude session receives the revised
wording and source after the return pull. It runs locally without model accounts.
[Two-clone tests](../tests/evaluation/test_two_clones.py)

## Local benchmarks

```sh
uv run --locked --all-extras python scripts/benchmark.py \
  --counts 100 1000 --repeats 3 --output benchmark-results.json
```

The benchmark generates controlled workloads and records timings, environment,
failures, and storage growth. Compare runs using the same interpreter, workload
and revision. Inspect the output before sharing machine details. These measures
cover local program overhead. Measuring agent completion quality or team time
savings requires a separate trial. [Benchmark source](../scripts/benchmark.py)

### Native hook context

The report’s `native_hook_context` field contains the exact text HandOff added
at each of ten simulated Claude events. The session starts with one global
rule, alternates six edits between two files with different rules, compacts,
then edits the first file twice. Both revisions used the same fixture.

| Implementation | Events adding context | UTF-8 bytes added | Tokens added (`o200k_base`) |
| --- | ---: | ---: | ---: |
| [Previous whole-message cache](https://github.com/Aelderic/handoff/commit/24049d449bf5f380519cea5fcb196442410dc83b) | 9 of 10 | 2,145 | 525 |
| Per-decision cache, including each rule’s scope | 5 of 10 | 723 | 191 |

After compaction, the global rule and the first file’s rule each arrived once
again. We counted tokens for each event with tiktoken 0.12.0, calling
`encode_ordinary` with the `o200k_base` encoding. The byte measurement uses
HandOff’s existing development environment. Its saved text lets you repeat
the count with another tokenizer.
Host prompts, tool results, conversation replay, and provider caching all
affect billed tokens and fall outside this measurement.

We also exercised the installed Codex CLI 0.173.0 with a scripted localhost
model. Five alternating patches added the global and two file rules once each.
After manual compaction, the first model request included the global rule.
Each scoped rule returned on its next matching patch.

### When three matching decisions exceed the budget

An edit to `src/handoff/application/context.py` in this repository matches three
real decisions. We set `max_hook_utf8_bytes = 650` under `[brief]` in a disposable
checkout and replayed one fresh Claude edit. We then retrieved enough text to
recover all three approved sections byte for byte. Each hook or read result was
counted separately with `o200k_base`. A read is one file or decision result.
An agent can batch multiple reads into one tool call.

| How the agent obtained all three rules | Hook tokens | Follow-up reads | Tokens in reads | Total text tokens |
| --- | ---: | ---: | ---: | ---: |
| Previous hook, open each referenced Markdown file | 35 | 3 | 794 | 829 |
| Previous hook, extract only the exact sections with a custom reader | 35 | 3 | 187 | 222 |
| Mixed hook, use `decision show` for the remaining IDs | 121 | 2 | 130 | 251 |

The mixed hook delivered `markdown-authority` immediately. The other two reads
returned only their approved wording. A repeated identical edit added zero bytes.
Reading whole documents is the expensive case here. A reader that already extracts
individual sections used fewer text tokens, with one more read. Tool-call arguments,
host framing, model output and billing are outside these totals.
[Previous hook implementation](https://github.com/Aelderic/handoff/commit/6a74edab83cc75c7f1652ffcc02217002b2ca5d5)

To reproduce the three outputs with the 650-byte configuration, run these commands
from the source checkout. Use the preview without `--show-context` to inspect the
byte budget and delivery status for each match.

```sh
handoff agent preview --provider claude --path src/handoff/application/context.py --show-context
handoff decision show immutable-inputs --provider claude
handoff decision show trusted-checks --provider claude
```

## Live Claude Code integration

Use a disposable Git checkout of the customer example. Run `handoff init --claude`,
start a task scoped to `customer_app/reports.py`, then use Claude Code to edit
`customer_app/importer.py`. Check that the adapter supplies the identifier rule
and that the review records its absence from the initial brief. Record the host
version and HandOff revision alongside the result. The automated hook contracts
exercise representative events independently of the live host.
