# Strategist 0.1.0

Strategist is a local, quota-aware coding orchestrator. LangGraph coordinates sequential work, the router checks eligibility, and SQLite records decisions and dispatch receipts. Dry runs are the default. `--live` opts into trusted T3 execution when the selected account, model, quota and project pass admission. `--live --strict` requires verified isolation and currently pauses before inference.

## Install from a Windows checkout

Windows is the tested platform. Verification used Python 3.12, uv 0.13.10 and T3 Code 0.1.16. Use a normal PowerShell session with Git, uv and Python 3.12 or later. Live work also needs the running T3 Code desktop app, its `t3` CLI on PATH, and a configured provider. Strategist coordinates existing T3 projects and accounts.

Clone the repository with its GitHub clone URL. From the checkout, run the following commands.

```powershell
uv sync --locked
uv run --locked strat --version
uv run --locked strat config validate
```

**Keep the checkout and its `.venv` in place.** The command uses the checkout's configuration, quota script and private `state` directory. This release supports installation from source only.

### Optional user command

Check for an existing `strat` command with `Get-Command strat -All -ErrorAction SilentlyContinue`. If the name is free or belongs to your Strategist launcher, run `uv run --locked strat install` from the checkout. Open a new PowerShell and verify `strat --version`. This copies the launcher and adds its directory to the current user's PATH. To remove it, run `uv run --locked strat uninstall` from the checkout. Removal leaves the checkout and local state intact.

The examples below use the launcher. Without it, use `uv run --locked strat` from the checkout and supply `--project PATH` for a different target where supported.

### Prepare a project and provider

1. Open T3 Code. Register the exact project root in T3, or run `t3 project add .` from that root if it is not already registered. Verify `Get-Command t3` in PowerShell.
2. Sign in to the intended provider in T3 and configure its quota source. For Codex, use the matching ChatGPT account with the Codex CLI. For Antigravity, sign in with the `agy` CLI. For OpenCode Go, configure the same workspace in OpenCode and run `uv run --locked python scripts/ai-quota.py --setup-opencode` from this checkout to enter the quota key at a hidden prompt. See the [quota utility guide](scripts/ai-quota-README.md) for credential storage and removal.
3. With T3 running, use `strat models refresh --login` for first-time **Read only** consent. Use `strat models refresh` if already signed in. Inspect `strat quota --refresh` and `strat models list`. Quota and discovery commands can contact providers without starting inference.
4. Verify that the exact T3 account and model are covered by the subscription, check applicable region permissions and review provider spending controls. All 18 public profiles start disabled and billing-unverified. Record a short, non-sensitive confirmation and enable only the models you have checked. Existing local profiles take precedence and keep their selections and confirmations.

For example, after verifying coverage for the following model, run these commands from the registered project with the launcher installed.

```powershell
strat models configure gpt-6.2-sol --project . --confirm-subscription 'Checked subscription coverage and spending controls'
strat models enable gpt-6.2-sol --project .
strat models available --project . --verbose
strat run 'Review the failing unit tests' --dry-run
```

Independent review needs another eligible model. For live execution, grant **Auto** separately with `strat t3-access auto login` if needed. Run `strat doctor --project .` and review the results before using `--live`. The [T3 launch setup](#t3-launch-setup) explains the optional, broader Go grant. Spell out authorization flags in full.

## Quick start

From the target project after setup, choose a command below. Each `--live` example authorizes a separate workflow.

```powershell
strat doctor --project .
strat quota
strat models available --project .
strat models available --project . --verbose
strat run 'Fix the failing unit tests'
strat run 'Fix the failing unit tests' --live
strat run 'Review the failing unit tests' --live --interactive
strat run 'Fix the failing unit tests' --live --strict
strat run 'Review the authentication implementation' --mode auto --dry-run
strat run --prompt-file .\request.txt --project . --dry-run
Get-Content -Raw .\request.txt | strat run --stdin --dry-run
```

The default target for natural-language input is the caller’s directory. Structured requests keep their `project` unless `--project` overrides it. File and stdin inputs accept UTF-8. For complicated quoting on Windows PowerShell 5.1, use `--prompt-file` or `--stdin`. PowerShell can be configured for UTF-8 pipes in the current shell with `$OutputEncoding = [System.Text.UTF8Encoding]::new($false)`.

`auto` routes a planner that chooses one worker or bounded decomposition. `direct` uses one worker and skips planning when the caller provides a specification and acceptance criteria. `delegated` requests a structured plan and runs workers in dependency order. A natural-language dry run previews the bootstrap planner route and reports that no AI assessment was performed. Add `--plan` with a structured plan to preview worker routes. `--quota-json` accepts a saved, current quota snapshot in a dry run.

### Daily use

```powershell
strat run 'Fix the failing unit tests' --live --wait 12h
strat run 'Update the documentation' --live --provider opencode_go
strat run 'Fix the parser' --live --model gpt-6.2-sol --effort high --verbose
strat status --latest
strat runs --project . --status paused --limit 10
strat resume --latest --live
New-Item -ItemType Directory -Force .\reports | Out-Null
strat report --latest --format markdown --output .\reports\report.md
strat report --latest --format json
```

In a terminal, `run`, `resume`, `status` and `runs` show human-readable results. Progress goes to stderr. Choose `--verbose` for routing and verification details, `--quiet` for essential outcomes or `--json` for the existing machine-readable result without progress. Redirected or piped stdout defaults to JSON for compatibility. Use explicit `--json` in automation. A paused run exits with 3, a failed run with 1 and invalid input with 2. Status and history queries return 0 on successful inspection.

Automatic routing remains the default. On `run`, `--provider` limits every stage, including planning and independent review. `--model` and `--effort` constrain workers and corrections. Use a selector from `strat models list` for ambiguous names. Effort must be offered by the profile (Codex `reasoningEffort`, Antigravity `thought_level`, Go `variant`) and verified at admission. For example, `strat route --task spec.yaml --model gpt-6.2-sol --effort high` previews a worker from a task spec. A preview without catalog evidence cannot confirm availability. A restriction can leave no eligible independent reviewer. Resume keeps the original restrictions and rechecks eligibility without changing the registry.

`--latest` uses the newest checkpoint in the current project or the exact directory supplied with `--project PATH`. Resume filters to unfinished live workflows with `--live` and unfinished dry runs without it. It prints the chosen identity. With an explicit ID, `resume --project` retains its existing rebind behavior. Use an explicit ID for historical records without an absolute project path.

Raw workflow JSON from `run`, `resume`, `approve` and `status` may contain sensitive project text, model output and recovery data. Treat it and the local database as private. This checkout ignores `reports/`. When running in another project, choose a private location or check that project's ignore rules first.

`strat report RUN_ID` reads saved records only. Markdown is the default. No inference or provider query runs. Use `--output FILE` to create a new file. Existing files are never overwritten. Reports omit raw transport and recovery data and redact common secret patterns. Task text and agent evidence can contain sensitive project information. **Review reports before sharing.** Missing historical runtime or recovery details remain unknown.

### Policy settings

```powershell
strat config list
strat config get interactive_wait_seconds
strat config set interactive_wait_seconds 30m
strat config set quality_at 55
strat config reset quality_at
strat config reset --all
```

| Key | Default | Accepted values in the CLI |
|---|---:|---|
| unattended_wait_seconds | 28800 | 0–86400 seconds |
| interactive_wait_seconds | 900 | 0–86400 seconds |
| max_quota_age_seconds | 300 | 1–300 seconds |
| max_catalog_age_seconds | 300 | 1–300 seconds |
| quality_at | 50 | Percentage above efficient_at, up to 100 |
| efficient_at | 25 | Percentage between quality_at and reserve_at |
| reserve_at | 10 | Positive percentage below efficient_at |

Use whole seconds or a whole number followed by `s`, `m` or `h`. Edits validate the complete policy before atomic replacement. Add `--registry FILE` to target a separate registry. Reset affects only the seven settings above. Model profiles, provider switches, credentials, OAuth grants and the quota utility's separate cache are unaffected.

### Structured request

Save this as `workflow.yaml` in the project directory and run `strat run --task .\workflow.yaml`.

```yaml
task: Update the installation instructions to include the supported Python version.
project: .
mode: direct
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

## Command reference

| Command | Purpose |
| --- | --- |
| `models list / available / enabled / disabled` | List all known models, currently eligible models, or profiles filtered by user enablement. `available --verbose` includes exclusions. Eligibility uses a simple general task with default model options. Actual tasks can add stricter requirements. |
| `models refresh [--login | --catalog FILE] [--agy-list FILE]` | Refresh T3 admission evidence and native model inventories. Use `--login` for the first read-only T3 sign-in or to renew an expired grant. |
| `models info MODEL` | Show source, options, billing evidence, quota status, and execution eligibility. Use the exact selector from `models list` for ambiguous names. |
| `models enable MODEL` / `models disable MODEL` | Persist the user’s model toggle. |
| `models configure MODEL` | Create or update a profile from exact T3 discovery. Use `--preferred-task`, `--capability`, `--efficiency`, `--allow-option ID=VALUE`, `--clear-option ID`, or `--default-option ID=VALUE`. Repeated option flags set multiple values. |
| `providers list` / `providers info PROVIDER` / `providers enable PROVIDER` / `providers disable PROVIDER` | Manage logical provider groups without changing individual model toggles. |
| `quota [--refresh] [--provider PROVIDER] [--json]` | Show the utility’s freshness, pools, windows, limits, and routing bands. |
| `route --task TASK_SPEC.yaml` | Preview a pure routing decision for the `spec` fields in the request example. |
| `run` / `runs` / `status RUN_ID` / `report RUN_ID` | Submit, inspect or report on a workflow. Use `--latest` instead of an ID for status, resume and reports. |
| `resume RUN_ID [--live]` / `approve RUN_ID [--stage ID]` / `cancel RUN_ID` | Continue, record a pending stage approval, or prevent future dispatches. |
| `doctor` / `config show` / `config validate` | Inspect the local environment, active registry, and separate trusted and strict readiness without inference. |
| `discover` / `--version` / `--help` | Inspect T3 thread observations and catalog data, or display CLI information. |
| `install` / `uninstall` | Manage the Windows user launcher from the checkout. |

Model commands accept `--provider` and machine-readable `--json`. Provider groups include `codex`, `antigravity`, `opencode_go`, `opencode_free`, and `ollama`. First-time edits create `state\models.yaml` from the bundled defaults. Edits are validated before atomic replacement. An explicit `--registry` targets a separate file. Model discovery alone never grants billing eligibility. Record independently checked eligibility for a specific model with `models configure MODEL --confirm-subscription 'account and plan evidence'`, then enable it separately. The two DeepSeek Go profiles still require the account’s Global region permission. Free and Ollama have no automatic admission policy. [OpenCode Go limits and restrictions](https://opencode.ai/docs/console/go/)

Run `strat models refresh --login` from normal Windows PowerShell with T3 open. Approve **Read only** for **Strategist catalog** in the browser. Strategist uses T3’s local MCP endpoint at `http://localhost:3773/mcp` (set `T3CODE_PORT` for a different local port). Windows DPAPI protects the resulting grant under Git-ignored `state` for the current Windows user. [T3 MCP access](https://t3.codes/docs/outside-agents)

T3 0.1.16 issues a 30-day MCP access grant through the authorization-code flow and provides no refresh token. On HTTP 401, Strategist retries a catalog or result read once only if another sign-in has supplied a different grant. An expired or revoked grant requires `strat models refresh --login`, then `strat resume RUN_ID --live` for a paused workflow. Unattended reads never open a browser.

`strat models refresh` calls `orchestrator_capabilities`, validates the response, and saves the UTC capture time and source. Doctor reports `cached_t3_mcp` for that evidence. Trusted runs automatically refresh missing or expired evidence before routing and admission, including on resume. The default maximum age is five minutes. A failed refresh preserves the prior timestamp and pauses a run that needs fresh evidence. After restoring access, use `strat resume RUN_ID --live`. For manual fallback, `--catalog FILE` accepts a saved T3 response with the actual UTC `captured_at` from its read. Bundled profiles and native inventories alone cannot qualify for admission.

Native discovery also queries Codex’s `model/list`, OpenCode’s CLI list, and existing T3 thread configurations. Optional `--agy-list` imports a saved Antigravity listing. [T3 host CLI](https://t3.codes/docs/cli) · [Codex model discovery](https://learn.chatgpt.com/docs/app-server)

### T3 launch setup

Open T3 and register the exact project root. Run these commands in normal Windows PowerShell. Use `uv run --locked strat` from the checkout if the launcher is not installed.

| Command | Choice in T3's official consent page |
| --- | --- |
| `strat models refresh --login` | **Read only** for **Strategist catalog**. Skip if the existing grant is valid. |
| `strat t3-access auto login` | **Auto** for **Strategist Auto**. This authorizes ordinary live launches. |
| `strat t3-access opencode-go login` | Optional **Full access** for **Strategist OpenCode Go**. Successful consent enables this preference for eligible Go dispatches across projects. |

Use the T3 browser or pairing flow as prompted. Each grant is stored separately with Windows CurrentUser DPAPI under `state`, per local port. Run `strat models available --provider opencode_go --verbose` to check eligibility. Consent never enables a model or overrides billing and quota checks.

Strategist sends an explicit runtime with MCP `t3_thread_launch` because the CLI can inherit a different project default. Codex, Antigravity and Go use Auto unless the separate Go grant is configured. Only a trusted, admitted `opencode-go/` model on the `opencode` instance can use Full access. Free stays excluded and Ollama's policy is unchanged. No global T3 settings change. Missing Auto consent pauses ordinary dispatch. A rejected or uncertain launch is held for reconciliation without retry.

**Full access permits broad filesystem and shell operations outside the project.** T3 does not restrict this grant to Go. Strategist applies that restriction in its launch code. Only opt in for trusted work. Run `strat t3-access opencode-go revoke` with T3 open to revoke the saved grant and return future Go launches to Auto. Use `strat t3-access auto revoke` to revoke Auto separately. Revocation does not stop work already launched. Review older grants in T3 if you sign in again.

## Execution boundary and recovery

**Strict execution isolation is unsupported in v0.1.0. Full Access provides no filesystem sandbox.** Managed dispatch limits cover only calls Strategist reserves. Internal provider tools, operations and delegation can occur outside those limits.

**Strategist cannot guarantee zero provider spending.** It checks current subscription allowances before each managed dispatch. Codex requires ordinary usage to be allowed, spend control to be clear and both credit flags to be false. Go requires an OK status on each reported window. Antigravity supplies remaining fractions by group. Missing, stale or invalid required evidence blocks the affected route. Check `strat quota --refresh` and `strat models available --project . --verbose`. Confirm that quota sources match the accounts in T3. Account controls and any provider charges remain your responsibility.

Trusted mode passes the exact admitted model and options to T3 and instructs every agent to stay in scope, avoid delegation, other agents and model substitution, and avoid spending, commits or pushes. Strategist enforces admission on its own dispatches. Constraints on internal provider operations are behavioural instructions. Provider tools, automatic delegation, and model substitution remain outside that guarantee. Strict mode stays blocked until those paths can be constrained. The candidate native Codex adapter remains blocked in both modes. [T3 delegation](https://t3.codes/docs/subagents) · [T3 managed policy](https://t3.codes/docs/managed-policy) · [Codex app-server events](https://learn.chatgpt.com/docs/app-server)

Doctor separates `routing_ready` from `trusted_live_ready`. When a route is eligible, it checks the exact project with the read grant and probes the selected launch grant using a read-only project list request. Inspect `launch_checks` for each selector. A successful preflight cannot guarantee permission to launch. Doctor never initiates sign-in or inference.

Run Doctor in normal PowerShell if an agent sandbox denies access to T3’s host data directory. Doctor and model inspection default to the registered Strategist workspace from any caller directory. Use `--project PATH` to check a different target. Live dispatch checks that T3 recognizes its target before recording a new dispatch intent.

The graph keeps the four-worker, one-review, one-correction, eight-dispatch defaults. It routes sequentially and rechecks every candidate before reserving dispatch. Planner, worker, correction, and reviewer all share the same admission path. The graph’s own checks are read-only and stage-specific approvals never authorize provider tools. Available local checks are `path_exists`, `text_contains`, and `git_diff_check`.

Existing runs stay in `state\orchestration.sqlite`. Checkpoints record the selected trust mode. Runs without a recorded mode use strict, and `resume --live` preserves that choice. A saved intent with an uncertain result is reconciled or held. It is never automatically resubmitted. `cancel` records a durable ban on new dispatch intents and separately reports provider cancellation and termination evidence. Cancellation prevents future reservations and cannot guarantee termination of active provider operations. A previously reserved agent may still be active. `approve` records the current stage approval. A paused run without a dispatch can be rebound after a folder move with `resume --project PATH`. Runs with a dispatch keep their original project and receipts.

### Resume after a T3 approval

Automatic continuation after a T3 approval has regression coverage. Live verification of that specific path is still pending for v0.1.0.

Keep the command running and the original T3 thread open. Respond to provider requests in T3. Strategist never answers them. It observes the original thread and run, then continues after successful completion and validation. Critical Strategist stages still require `strat approve RUN_ID` and explicit resume.

Live runs default to `--unattended` (8 hours). Use `--interactive` for 15 minutes. Override either with `--wait 12h` (zero for one check). The approval continuation window bounds how long Strategist watches one dispatched run, including time spent executing while observed. Individual reads can finish after the observation window. The window sets no total execution timeout and does not terminate the agent. The checkpoint retains the effective window across configuration changes. After a timeout or exit, use `strat resume RUN_ID --live` to check again with a fresh window of the saved length. Repeat the original `--registry PATH` if applicable. Only one coordinator can advance a run.

Strategist checks the thread identity and requests the original run's structured output through read-only MCP (`t3_thread_wait`, `untilOutput=true`, three-second server wait). It validates the result and saves a receipt before continuing. If the run is still active, the result is unavailable, or identity checks fail, the workflow stays paused. Check `strat status RUN_ID` before trying again.

For a missing launch receipt, locate the exact saved title and use `strat resume RUN_ID --live --thread-id THREAD_ID`. Recovery requires the original project identity and a uniquely matching run. Older records without that evidence stay paused. A receipt with conflicting model options also stays paused. Inspect the original thread before deciding whether any new work is safe.

If you retained the authentic structured JSON, use `strat resume RUN_ID --live --result FILE` with the original result object alone. This skips the MCP result read but still requires a matching completed T3 thread. Deleted threads cannot be reconciled this way. Never substitute a chat reply or reconstructed result.

## Live smoke tests after explicit authorization

Start in the Strategist checkout with the launcher installed. Complete read-only and Auto sign-in above and confirm the participating models individually. Run these stages only after authorizing inference. The three runs cover all three providers and use up to six dispatches. If a stage pauses, resume by ID with its temporary registry and `--live` to preserve prior receipts.

```powershell
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
strat models refresh
$scratch = Join-Path ([System.IO.Path]::GetTempPath()) ('strategist-smoke-' + [Guid]::NewGuid())
$project = Join-Path $scratch 'repo'
New-Item -ItemType Directory -Path $project -Force | Out-Null
git -C $project init
if ($LASTEXITCODE -ne 0) { throw 'Git could not initialize the disposable repository.' }
t3 project add $project --title 'Strategist smoke test'
if ($LASTEXITCODE -ne 0) { throw 'T3 could not register the disposable repository.' }
Set-Content -LiteralPath (Join-Path $project 'README.md') -Value '# Strategist isolated test' -Encoding UTF8

function Invoke-StrategistSmoke($provider, $expectedInstance, $taskFile, $dispatchCount) {
    $registry = Join-Path $scratch "$provider-registry.json"
    $configuration = strat config show | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { throw 'Could not load the active Strategist registry.' }
    $configuration.providers = [ordered]@{
        codex = $provider -eq 'codex'
        antigravity = $provider -eq 'antigravity'
        opencode_go = $provider -eq 'opencode_go'
        opencode_free = $false
        ollama = $false
    }
    $configuration | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $registry -Encoding UTF8
    strat models refresh --project $project | Out-Host
    $health = strat doctor --project $project --registry $registry | ConvertFrom-Json
    if (!$health.trusted_live_ready) { throw 'Check project registration, grant and admission before continuing.' }
    $eligible = strat models available --provider $provider --project $project --registry $registry --json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or !$eligible.models.Count) { throw "No eligible $provider model. Stop here." }
    if ($provider -eq 'codex' -and @($eligible.models | Where-Object { $_.profile.capabilities -contains 'review' }).Count -lt 2) {
        throw 'Two eligible Codex review-capable models are needed for this test.'
    }
    $result = strat run --task (Join-Path $scratch $taskFile) --project $project --registry $registry --live --json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $result.status -ne 'completed') {
        throw "Smoke test stopped. Run $($result.run_id) $($result.reason)"
    }
    $receipts = @($result.dispatches.PSObject.Properties)
    if ($receipts.Count -ne $dispatchCount) { throw "Unexpected number of dispatches in $($result.run_id)." }
    foreach ($receipt in $receipts) {
        $record = $receipt.Value
        $checks = $result.admissions.PSObject.Properties[$receipt.Name].Value
        if ($record.selection.provider_instance_id -ne $expectedInstance -or
            $record.result.status -ne 'completed' -or !$record.result.thread.thread_id -or
            !@($checks | Where-Object { $_.admission.allowed -and $_.selection.model -eq $record.selection.model }).Count) {
            throw "Unexpected receipt or admission for $($receipt.Name) in $($result.run_id)."
        }
    }
    $result
}

@'
task: Report the README heading. Leave all files unchanged.
mode: direct
spec:
  category: documentation
  complexity: simple
  risk: low
  required_capabilities: [reasoning]
acceptance_criteria:
  - Report the heading exactly as written.
limits: {workers: 1, reviews: 0, corrections: 0, dispatches: 1}
'@ | Set-Content -LiteralPath (Join-Path $scratch 'read.yaml') -Encoding UTF8
$readme = Join-Path $project 'README.md'
$before = (Get-FileHash -LiteralPath $readme).Hash
$read = Invoke-StrategistSmoke antigravity antigravity 'read.yaml' 1
if ($before -ne (Get-FileHash -LiteralPath $readme).Hash -or @(git -C $project ls-files --others --exclude-standard).Count -ne 1) {
    throw 'The read-only task changed the disposable repository.'
}

@'
task: Add double(value) in double.py and a unittest in test_double.py. Limit edits to those two files.
mode: direct
spec:
  category: coding
  complexity: simple
  risk: low
  required_capabilities: [code]
  independent_review: true
acceptance_criteria:
  - double(4) returns 8 and the unittest asserts this.
checks:
  - {kind: path_exists, path: double.py}
  - {kind: path_exists, path: test_double.py}
limits: {workers: 1, reviews: 1, corrections: 0, dispatches: 2}
'@ | Set-Content -LiteralPath (Join-Path $scratch 'code.yaml') -Encoding UTF8
$code = Invoke-StrategistSmoke codex codex 'code.yaml' 2
if (!$code.reviews[0].passed) { throw 'Independent review did not pass.' }
Push-Location $project
try {
    & $python -B -m unittest -v test_double
    if ($LASTEXITCODE -ne 0) { throw 'The smoke task tests failed.' }
} finally { Pop-Location }

@'
task: Plan exactly two sequential workers with a dependency. The first adds an example of double(4) to README.md. The second verifies it against double.py and reports evidence without edits.
mode: delegated
spec:
  category: documentation
  complexity: simple
  risk: low
  required_capabilities: [reasoning]
acceptance_criteria:
  - README.md shows double(4) returning 8.
checks:
  - {kind: text_contains, path: README.md, text: double(4)}
limits: {workers: 2, reviews: 0, corrections: 0, dispatches: 3}
'@ | Set-Content -LiteralPath (Join-Path $scratch 'delegated.yaml') -Encoding UTF8
$delegated = Invoke-StrategistSmoke opencode_go opencode 'delegated.yaml' 3
if ($delegated.plan.mode -ne 'delegated') { throw 'Expected a delegated plan.' }

$read, $code, $delegated | ForEach-Object { strat status $_.run_id }
strat runs
strat quota --json
```

Expect an unchanged repository after the Antigravity run, passing unit tests and a separately admitted reviewer after the Codex run, and two sequential workers after the OpenCode Go planner. Inspect the results for the selected options and scope. Stop on any unexpected agent operation or ambiguous receipt.

## License

Strategist is distributed under the [MIT License](LICENSE).
