# T3 Strategist v0.2.2

T3 Edition for Windows · MIT · Changes since v0.2.1

## Read the answer in your terminal

- `strat run` and `strat resume` show the original worker, correction, and reviewer responses with Rich Markdown. The summary distinguishes implementation workers from total dispatches and shows model assignments, reasoning effort when available, and Full Access.
- `strat status` shows response availability and verification without printing long answers. Use `--quiet` for answers and essential notices or `--verbose` for planner output and execution diagnostics.
- Interactive progress shows the active stage and elapsed time. Fresh workflows may remain indeterminate. A resumed workflow with a known multi-stage plan can show completed stages as a fraction of that plan. The percentage measures stages, not inference progress or time remaining. Quiet, JSON, and redirected output use no animation.

## Saved responses and verification

Strategist reads the final assistant message for the matching T3 thread and run and stores it separately from the structured receipt in local SQLite. Markdown reports put responses before the verification details. Worker claims, independent local checks, and independent review remain separate.

All providers receive the same structured submission instructions. A provider can still fail to submit a valid result even when a conversational answer is available. An **UNVERIFIED** response is evidence only. It cannot authorize progression, replace a validated result, or grant approval. A missing response does not trigger another inference. Deleted T3 threads cannot supply missing historical answers. Already saved responses remain available offline.

## Automation and compatibility

Workflow JSON adds `response_availability` without including original response bodies. Existing exclusions for private recovery inputs and raw receipt fields remain in place. Explicit JSON reports can contain saved responses and source identifiers. Treat the database and reports as private. Redaction is best effort. Review exports before sharing.

Strict execution isolation remains unsupported. `--live --strict` pauses before inference. Auto cannot guarantee read-only behavior. Full Access permits filesystem and shell operations outside the project. Review provider permissions before authorizing a run.

## Upgrade

Back up private state and follow the [upgrade instructions](https://github.com/C00LOO5/strategist/blob/v0.2.2/README.md#upgrading-from-v021). Existing checkpoints remain readable. The public registry keeps all profiles disabled and billing unverified. Rich is included in the lockfile.
