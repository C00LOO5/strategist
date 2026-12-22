# T3 Strategist

T3 Strategist is a local CLI for running coding workflows through T3 Code. It checks which models are eligible for the job against your provider quota, subscription confirmations, and project settings. Start with a dry run to see what the router would choose. If you opt into live execution, Strategist can plan the work, run workers in dependency order, and bring in an independent reviewer when required.

The project is for developers who already use T3 Code and want to inspect a routing decision before spending quota, or understand where a run stopped before deciding how to continue. Strategist keeps that history in a local SQLite database.

## Motivation

I built Strategist because I was using several AI coding subscriptions and spending too much time deciding which model to use, checking remaining quotas, and coordinating work between providers. I wanted to describe a task from my terminal and let the software handle those decisions while keeping control over important actions and logical decisions.
I am planning for a Native Strategist release that won't use T3 code, but it will take time as I need to find time for working on it.

**v0.2.2 · T3 Edition · Windows · Python 3.12+ · MIT**

[Install](#install) · [Quick start](#quick-start) · [Usage examples](#usage-examples) · [Architecture](#architecture) · [Execution limits](#execution-limits) · [Recovery](#recovery) · [Upgrading](#upgrading-from-v021) · [Release notes](RELEASE_NOTES.md)

## Install

### Prerequisites

* **Windows PowerShell** with **Git**, **uv**, and **Python 3.12+** (verified on Python 3.12, uv 0.13.10, and T3 Code 0.1.16)
* **T3 Code desktop app** running and the **`t3` CLI** on `PATH` (required for live execution)
* **Configured provider** (Codex, Antigravity, or OpenCode Go) for quota checks and live runs

### Install from source

```powershell
git clone --branch v0.2.2 https://github.com/C00LOO5/strategist.git
Set-Location strategist
uv sync --locked
uv run --locked strat --version
uv run --locked strat config validate
```

Keep the checkout and its `.venv` in place. Strategist uses the checkout's configuration, quota script, and private `state` directory. Configuration inspection and saved reports work offline after installation.

### Optional PowerShell launcher

Check for an existing command with `Get-Command strat -All -ErrorAction SilentlyContinue`. If the name is free or already belongs to the Strategist launcher, run `uv run --locked strat install` from the checkout. Open a new PowerShell session and verify with `strat --version`.

The examples below use the launcher from the target project. Without it, run `uv run --locked strat` from the checkout and pass the target path with `--project PATH` where supported. To remove the launcher and its user PATH entry, run `uv run --locked strat uninstall`. The checkout, local state, and T3 grants are managed separately.

## Quick start

### 1. Set up T3 and a quota source

Ensure T3 Code is running and `Get-Command t3` succeeds in PowerShell. Register the exact project root in T3; if it is missing, run `t3 project add .` from that root with permission.

| Provider | Quota setup |
| --- | --- |
| Codex | Use the same ChatGPT account in T3 and the Codex CLI. |
| Antigravity | Sign in with the `agy` CLI for the account used in T3. |
| OpenCode Go | Configure the same workspace in OpenCode. From the Strategist checkout, run `uv run --locked python scripts/ai-quota.py --setup-opencode` and enter the key at the hidden prompt. |

OpenCode Free is excluded from automatic routing, and Ollama has no verified automatic admission policy. See the [quota utility guide](scripts/ai-quota-README.md) for credential storage and removal.

### 2. Confirm a model and preview a route

With T3 running, run `strat models refresh --login` and choose **Read only** for **Strategist catalog** (or `strat models refresh` if you already have a valid grant). Then inspect `strat quota --refresh` and `strat models list`. These commands contact providers without starting inference.

All 18 bundled profiles start disabled and billing-unverified. Verify subscription coverage for the exact account and model, review spending controls, and check region requirements (the two DeepSeek Go profiles require the account's Global region permission). Existing local profiles retain their settings and confirmations.

For example, after verifying coverage for `gpt-6.2-sol`, run these commands from the target project. Substitute an eligible model from your own catalog and record a short, non-sensitive confirmation:

```powershell
strat models configure gpt-6.2-sol --project . --confirm-subscription 'Checked subscription coverage and spending controls'
strat models enable gpt-6.2-sol --project .
strat models available --project . --verbose
strat run 'Review the failing unit tests' --dry-run
```

Dry runs are the default. A natural-language preview shows the initial planner route without asking a model to assess the task. For an offline preview, supply both a saved catalog (`--catalog FILE`) and a current quota snapshot (`--quota-json FILE`); offline previews leave project registration unchecked.

### 3. Authorize a live run

Run `strat t3-access auto login` if you need a launch grant, and choose **Auto** for **Strategist Auto** on the T3 consent page. Run Doctor to verify readiness for the exact project before authorizing work:

```powershell
strat doctor --project .
strat run 'Your Prompt' --live
```

Doctor checks project registration and launch grants without inference, reporting routing and trusted live readiness separately. Each stage still needs an eligible route at dispatch time. If the task requires independent review, you also need an eligible reviewer whose identity differs from the implementation and correction models. Spell out authorization flags in full.

## Usage examples

### Preview a harder task or read a prompt from a file

```powershell
strat run 'Your Prompt' --difficulty 3
strat run --prompt-file .\request.txt --project . --dry-run
Get-Content -Raw .\request.txt | strat run --stdin --dry-run
```

Natural-language requests target the caller's directory by default; structured requests use their own `project` unless `--project` overrides it. File and stdin input accept UTF-8. In Windows PowerShell 5.1, prefer a UTF-8 prompt file or set `$OutputEncoding = [System.Text.UTF8Encoding]::new($false)` before piping non-ASCII text.

Difficulty runs from `0` to `5` (default `2`) and selects a preset with preferred planner/reviewer models and effort settings. Risk, approval, and worker count are decided separately. Use `strat config presets` to inspect candidates, `strat config presets edit 3` to edit level 3, or `strat config presets 3 --json` for scripts.

### Supply a task and its acceptance criteria

Save this as `workflow.yaml` in the project directory:

```yaml
task: Update the installation instructions to include the supported Python version.
project: .
mode: direct
difficulty: 0
spec:
  category: documentation
  complexity: simple
  risk: low
  required_capabilities: [code]
  independent_review: true
acceptance_criteria:
  - The installation instructions state the supported Python version.
checks:
  - kind: text_contains
    path: README.md
    text: Python 3.12
```

```powershell
strat run --task .\workflow.yaml
```

| Mode | How the work is planned |
| --- | --- |
| `auto` | A planner chooses a single worker or breaks the task into a bounded sequence. |
| `direct` | One worker. A supplied specification and acceptance criteria let Strategist skip planning. |
| `delegated` | A planner produces a structured plan. Strategist runs the workers in dependency order. |

Use `--plan FILE` with a structured plan to preview worker routes, or put the fields under `spec` in `spec.yaml` and run `strat route --task spec.yaml --role planner --difficulty 3` to preview a single role. For live runs, `--provider` restricts every stage (including planning and review), while `--model` and `--effort` constrain workers and corrections. Check exact selectors with `strat models list` and supported options with `strat models info MODEL`.

### Inspect a run and export a report

```powershell
strat runs --project . --status paused --limit 10
strat status --latest
New-Item -ItemType Directory -Force .\reports | Out-Null
strat report --latest --format markdown --output .\reports\report.md
strat report --latest --format json
```

`--latest` selects a checkpoint for the current project (or the exact path given with `--project`). For recovery, use the run ID from the status output. Reports read saved records without contacting providers, and `--output` creates a new file without overwriting an existing one.

### Reading the results

`strat run` and `strat resume` show which models ran, their reasoning effort when available, and which stages used Full Access. The worker count covers implementation work. Total dispatches also include planning, corrections, and review. Rich renders the original answers, followed by separate checks for worker claims, local verification, and independent review.

* Use `--quiet` for answers and essential notices. Use `--verbose` to see the planner's response and routing details.
* Use `strat status RUN_ID` to check response availability without printing the answers. For wide tables or long diffs, save a Markdown report with `strat report RUN_ID --output report.md`.
* On supported interactive terminals, a spinner shows the active stage and elapsed time for this invocation. Fresh workflows may stay indeterminate. When you resume a saved multi-stage plan, the bar counts completed stages. The total can change as work is scheduled. It doesn't estimate inference progress or time remaining. Quiet, JSON, and redirected output disable animation.

Strategist uses the read-only `t3_thread_read` interface to retrieve the final assistant message for the exact thread and run. It stores the response separately from the structured receipt in the local `workflow_responses` table. If the original is missing, look for the labeled structured summary. Deleting a T3 thread makes unsaved historical responses unrecoverable. Saved responses remain available offline.

Providers can fail to submit a valid structured result even when an answer appears in T3. An **UNVERIFIED** answer cannot replace a validated result or authorize workflow progression. A failed response lookup does not invalidate a valid result or cause another inference.

Treat the database and exports as private. Redaction can miss sensitive content. Markdown and JSON reports can include original answers, project details, and source identifiers. Review them before sharing.

Use `--json` explicitly in scripts. Redirected and piped workflow output defaults to JSON, and progress goes to stderr. Workflow JSON continues to omit raw `dispatches.*.result.{output,reply,delivery,request_id}` and adds non-text `response_availability` metadata. Workflow commands exit with `3` for a pause, `1` for a failure, and `2` for invalid input. See the [JSON compatibility notes](RELEASE_NOTES.md#automation-and-compatibility) before updating automation that reads raw receipt or recovery fields.

## Architecture

LangGraph coordinates the workflow one stage at a time. The router filters candidates by role, model options, subscription confirmation, quota, and current T3 catalog evidence. Before reserving a live dispatch, Strategist rechecks the selection and exact project registration. Planner, worker, correction, and reviewer jobs share this admission path.

```mermaid
flowchart LR
    CLI["strat CLI"] --> Graph["LangGraph workflow"]
    Graph --> Router["Router and admission checks"]
    Evidence["Model registry, catalog, and quota"] --> Router
    Router -->|"Eligible live dispatch"| T3["T3 Code and configured provider"]
    T3 -->|"Structured result"| Graph
    Router -->|"Dry-run preview or pause"| Graph
    Graph --> DB[("SQLite checkpoints and dispatch receipts")]
```

Default limits are four workers, one correction, one review, and eight managed dispatches. High-risk work always requires independent review (a specialist worker audit does not satisfy this requirement). The coordinator can run caller-configured, read-only local checks using `path_exists`, `text_contains`, and `git_diff_check`.

Catalog evidence defaults to a five-minute maximum age, and an omitted or ambiguous model identity cannot authorize dispatch. Inspect exclusions with `strat models available --project . --verbose`.

## Execution limits

> [!IMPORTANT]
> Strict isolation is unavailable in v0.2.2. `--live --strict` pauses before inference. Trusted Auto execution cannot guarantee read-only behavior, and Full access allows filesystem and shell operations outside the project.

Strategist enforces admission, stage approvals, and dispatch limits on calls it manages, and instructs agents to stay in scope and avoid delegation, model substitution, spending, commits, and pushes. However, provider tools and internal operations can act outside those limits, and quota checks cannot guarantee zero spending. Match quota sources to the accounts in T3 and review provider spending controls before authorizing live work.

### T3 grants

Strategist stores separate grants per local T3 port under `state`, protected by Windows DPAPI for the current user. The default local MCP endpoint is `http://localhost:3773/mcp` (set `T3CODE_PORT` if T3 uses another local port).

| Command | Grant |
| --- | --- |
| `strat models refresh --login` | Read only for catalog access and discovery. |
| `strat t3-access auto login` | Auto for ordinary live launches, including all planners and reviewers. |
| `strat t3-access opencode-go login` | Optional Full access for eligible OpenCode Go workers and corrections across projects. |

T3 issues the Full access grant broadly, but Strategist limits its use to admitted Go workers and corrections on the `opencode` instance with an exact `opencode-go/` model. Revoke grants for future launches with `strat t3-access opencode-go revoke` or `strat t3-access auto revoke`.

T3 Code 0.1.16 issues 30-day MCP grants without refresh tokens. If catalog access expires during an unattended run, reauthorize with `strat models refresh --login` before resuming the run by ID.

### Local data and reports

Keep `state\orchestration.sqlite`, registry overrides, grants, and exported reports private. The checkout ignores `reports/`. Review exports before sharing them, especially when reporting from another project. Reports redact recognizable credentials and omit raw transport and recovery data, but task text and agent evidence can still contain sensitive information—keep secrets out of requests, acceptance criteria, and clarification answers.

## Recovery

Start with `strat status RUN_ID` and `strat report RUN_ID` to check reported progress and the next action before continuing.

| State | What to do |
| --- | --- |
| Pending Strategist approval | Inspect the plan and scope, record the decision with `strat approve RUN_ID --stage STAGE`, then continue with `strat resume RUN_ID --live`. Stage approval grants no provider tool permissions. |
| Planner needs clarification or higher difficulty | Inspect the request, then run `strat resume RUN_ID --live --answer "Your answer"` or `strat resume RUN_ID --live --approve difficulty:4` (matching the requested level). One follow-up planner dispatch is allowed per run. |
| Provider is waiting for approval | Respond in the original T3 thread. If the coordinator has exited, run `strat resume RUN_ID --live` to check the original work again. |
| Project registration or access is missing | Restore the missing prerequisite, verify with Doctor, then resume by ID. |
| Launch outcome is uncertain | Keep the original T3 thread and reconcile it; Strategist holds uncertain submissions without retrying. For a missing launch receipt, run `strat resume RUN_ID --live --thread-id THREAD_ID` only with the matching original thread. |
| Completed stage reported an unplanned action | Preserve the run and its evidence (`status: paused`, `progress: blocked`). Ordinary resume returns the saved result; any follow-up requires separate authorization. |

Live observation waits eight hours per dispatched run by default (or 15 minutes with `--interactive`; override with `--wait 12h`). Resume preserves the saved trust mode and window, and older runs without a saved trust mode default to strict mode. Supply `--registry PATH` if you used a separate registry. `strat cancel RUN_ID` prevents new dispatch reservations, though a previously reserved agent may still be active.

Read original checks, accepted corrections, outstanding checks, and independent review as separate records—provisional evidence from a blocked stage cannot clear failures. For scripts, read the structured `reviews` record for the original verdict rather than counting a failed `Independent review` check twice.

## Upgrading from v0.2.1

Stop active coordinators, preserve paused runs, and securely back up the private `state` directory. Check `git status` and preserve local edits before updating:

```powershell
git fetch origin tag v0.2.2
git switch --detach v0.2.2
uv sync --locked
uv run --locked strat --version
uv run --locked strat config validate
uv run --locked strat config presets
```

Reuse the checkout and its private registry, grants, and database—existing checkpoints remain readable without a manual migration or preset reset. Inspect paused runs by ID before continuing.

If upgrading from v0.1.0, finish active runs first and follow the same backup and validation steps. To opt in to all six bundled presets after verifying the referenced model profiles exist, run `strat config presets reset --all` (separate from `strat config reset --all`, which resets resource settings).

## License

Strategist is distributed under the [MIT License](LICENSE).
