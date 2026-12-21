# T3 Strategist v0.2.1

**T3 Edition** | Windows | Python 3.12+ | MIT | [Release notes](RELEASE_NOTES.md)

Strategist is a local, quota-aware coding orchestrator. LangGraph coordinates sequential work, the router checks eligibility, and SQLite records decisions and dispatch receipts. Dry runs are the default. `--live` opts into trusted T3 execution when the selected account, model, quota and project pass admission. `--live --strict` requires verified isolation and currently pauses before inference.

## Install from a Windows checkout

Windows is the tested platform. Verification used Python 3.12, uv 0.13.10 and T3 Code 0.1.16. Use a normal PowerShell session with Git, uv and Python 3.12 or later. Live work also needs the running T3 Code desktop app, its `t3` CLI on PATH, and a configured provider. Strategist coordinates existing T3 projects and accounts.

**T3 Code is required for live execution.** This edition uses Codex, Antigravity and OpenCode Go through T3. OpenCode Free is excluded and Ollama has no verified automatic admission policy. Native execution backends are a possible future direction. Configuration inspection and saved reports work offline once dependencies are installed.

For a new installation, clone the release and install from the checkout.

```powershell
git clone --branch v0.2.1 https://github.com/C00LOO5/strategist.git
Set-Location strategist
uv sync --locked
uv run --locked strat --version
uv run --locked strat config validate
```

**Keep the checkout and its `.venv` in place.** The command uses the checkout's configuration, quota script and private `state` directory. This release supports installation from source only.

### Upgrading from v0.2.0

Stop active coordinators, preserve paused runs and securely back up the private `state` directory. Check `git status` and preserve local edits before updating. For a clean release checkout, use these commands after publication.

```powershell
git fetch origin tag v0.2.1
git switch --detach v0.2.1
uv sync --locked
uv run --locked strat --version
uv run --locked strat config validate
uv run --locked strat config presets
```

Expect version 0.2.1. Keep the existing checkout, private registry, grants and database in place. No database migration or preset reset is required. Check [JSON compatibility](RELEASE_NOTES.md#automation-and-compatibility) before using existing scripts. Inspect any paused run by ID before deciding whether it can continue.

### Upgrading from v0.1.0

Finish active runs before upgrading. Keep the existing checkout and its private `state` directory together. Back up that directory securely. Update the checkout to the release, then repeat `uv sync --locked`, `uv run --locked strat --version` and `uv run --locked strat config validate`. Check `uv run --locked strat config presets`. If an older local registry has no presets, review the [preset reset instructions](#editing-presets) before opting in. Existing billing confirmations and workflow snapshots stay local.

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
strat run 'Trace an intermittent failure across the parser and cache' --difficulty 3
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
strat run 'Add a regression test for malformed input' --difficulty 1 --live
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

Workflow JSON from `run`, `resume`, `approve` and `status` includes diagnostic fields and redacts common secret patterns. It omits the raw clarification answer, recovery inputs and receipt bodies (output, reply, delivery and request ID). Use the structured worker, correction, review and provisional evidence sections for inspection. Keep project text, results and the local database private. This checkout ignores `reports/`. When running in another project, choose a private location or check that project's ignore rules first.

`strat report RUN_ID` reads saved records only. Markdown is the default. No inference or provider query runs. Use `--output FILE` to create a new file. Existing files are never overwritten. Reports omit raw transport and recovery data and redact common secret patterns. Task text and agent evidence can contain sensitive project information. **Review reports before sharing.** Missing historical runtime or recovery details remain unknown.

### Preview and approval

Dry runs preview routing using saved catalog evidence. The quota utility may contact providers unless you supply a saved snapshot with `--quota-json FILE`. For a strictly offline preview supply both `--catalog FILE` and `--quota-json FILE`. They do not verify registration or grant live access. Check the exact target with `strat doctor --project PATH`. A verified route alone cannot establish launch readiness. If the root is missing, add it in T3 only with permission, check the target again and continue the original registration pause by ID. Authentication, local permission and service errors require their own remedies. Dispatch checks the exact active root before reserving inference.

Interactive `strat approve RUN_ID --stage STAGE` records one decision and shows a scope excerpt, the risk sources and the next step. Inspect the full plan and restrictions before approval. Use `--verbose` for diagnostics or `--json` for automation. Redirected output defaults to sanitized JSON. Approval leaves execution paused and cannot grant T3 tool permissions.

### Planning and evidence boundaries

Strategist routes formal independent review using the plan's `independent_review` flag and mandatory risk and complexity rules. Specialist verification and document preparation are worker tasks. They cannot discharge formal review. New review-category workers cannot use the exact reserved IDs `independent_reviewer`, `formal_reviewer`, `formal_independent_review` or `formal_independent_reviewer` (case and hyphen variants included). Other review and audit names remain available.

Prompts preserve explicit file restrictions, read-only work, conditional goals and stage-specific evidence. They require disclosure of additional scratch locations and a stop for permission before exceeding scope. Dependent workers receive summaries and unmet checks. Corrections receive prior observations. Agents are instructed to probe required capabilities in their own context before bulk work, preserve successes and avoid repeating equivalent failures without changed conditions. These instructions cannot enforce filesystem or network behavior inside a trusted provider. The coordinator enforces declared approval gates, receipt checks, reviewer identity exclusions and admission rules.

### Exact catalog discovery

Live catalog refresh and admission use up to 12 additional read-only searches per abbreviated T3 capture, prioritizing enabled profiles in registry order, then disabled profiles in registry order. When the budget runs out, remaining identities stay omitted. Supply a current catalog containing the exact identity if a repeat refresh would skip it again. Only an exact model under the expected instance and driver can supplement the shortlist. Options still require admission checks. Outcomes share the original capture time, including failed lookups. Refresh after a transient failure or wait for expiry. Offline previews and fresh explicit catalog imports use supplied evidence without supplemental searches. The broader `models refresh --catalog FILE` command still checks native inventories, quota and connectivity. Live admission may refresh expired evidence. An omitted or uncertain identity cannot authorize dispatch. Model JSON separates `catalog_status` from configuration, enablement and admission. No lookup enables a profile or changes preferences.

### Choosing difficulty

Choose how much reasoning you expect the task to need. The default is **2**. The CLI flag overrides the top-level `difficulty` in a workflow request, which overrides `policy.default_difficulty`. Use a single digit from 0 to 5. Difficulty never supplies a risk classification, grants permission, marks work essential or fixes the worker count. An easy change to a sensitive setting can still need high-risk approval and independent review.

| Level | Example | Preferred planner | Preferred reviewer when needed |
|---|---|---|---|
| 0 Easy | Fix a typo or stale comment | GPT-6 Luna low | GPT-6.1 Sol medium |
| 1 Straightforward | Add a unit test or local guard | Gemini 4 Hydrogen medium | GPT-6.1 Sol medium |
| 2 Moderate | Add a feature across a few files with known interfaces | GPT-6.2 Sol medium | Kimi K3.1 Pro high |
| 3 Hard | Investigate a cross-module bug with several plausible causes | GPT-6.2 Sol high | Kimi K3.1 Pro high |
| 4 Complex | Redesign a subsystem with interacting constraints | GPT-6.2 Astra high | GPT-6.3 Astra high |
| 5 Very complex | Migrate several subsystems while preserving invariants | GPT-6.3 Astra xhigh | GPT-6.3 Astra xhigh |

These are editable engineering choices. The bundled definitions use `review: on_request` at 0–3. The caller or planner can require review. At 4–5, `review: complex` also requires review when the caller, planner or a worker assessment says the work is complex. **High risk always requires independent review.** An implementation can share its planner's model. Its reviewer must have a different identity from every implementation and correction.

```powershell
strat config presets
strat config presets 3 --json
strat config get default_difficulty
strat config set default_difficulty 1
strat config reset default_difficulty
strat route --task spec.yaml --role planner --difficulty 3
strat route --task spec.yaml --role reviewer --difficulty 3 --provider codex
strat models available --verbose --project .
```

`config presets [LEVEL]` shows the configured order and efforts without contacting providers. Use `--registry FILE` for another registry. For a routing preview, put just the fields under `spec` from the structured example in `spec.yaml`. Inspect the JSON `selected`, `fallbacks`, `rejected` and `warnings` for the supplied requirements and available evidence. A saved catalog can expire. A preview with no catalog can show an unverified choice. Dispatch always requires current evidence. Standalone previews have no worker history. Use a workflow dry run with `--plan` to preview worker exclusions.

### Editing presets

Run `strat config presets edit 3` in a terminal. The editor shows the current order, exact provider, instance, model and effort. Enter an action such as `primary`, `add` or `effort`, then use the numbered role, model and effort menus as prompted. Candidate position 1 is the primary. Fallbacks start at 2. Use `reset` for a draft of the shipped level. Enter `save` to see the changes, then type `yes` to write them. Any other confirmation returns to editing. Enter `discard` or `q` at any prompt to exit. EOF and Ctrl+C during editing also discard the draft.

For scripts use these commands. Replace `LEVEL` with a digit from 0 to 5 and `ROLE` with `planner` or `reviewer`. All commands support `--registry FILE`. All except `edit` support `--json`, with warnings on stderr.

| After `strat config presets` | Effect |
|---|---|
| (nothing) or `LEVEL` | Inspect all six levels or one level. |
| `primary LEVEL ROLE MODEL EFFORT` | Replace position 1. Remove an existing fallback first to promote it. |
| `add LEVEL ROLE MODEL EFFORT` | Append a fallback. |
| `remove LEVEL ROLE POSITION` | Remove a fallback. |
| `move LEVEL ROLE FROM TO` | Move a fallback to its new final position, shifting the others. |
| `effort LEVEL ROLE POSITION EFFORT` | Change the effort at any position. |
| `review LEVEL on_request` or `review LEVEL complex` | Choose the review preference. Levels 4 and 5 retain the shipped complex-review requirement. High risk and explicit review requests always require review. |
| `reset LEVEL` or `reset --all` | Restore one level or all six from the bundled defaults. |
| `edit LEVEL` | Edit one level in memory before saving. |

For example, starting from the shipped level 3, replace the planner and move the former primary into the first fallback slot. Each scripted command saves immediately.

```powershell
strat config presets primary 3 planner codex:codex:gpt-6.1-sol medium
strat config presets add 3 planner gpt-6.2-sol high
strat config presets move 3 planner 5 2
strat config presets effort 3 reviewer 1 low
strat config presets review 3 complex
strat config presets 3 --json
strat config presets reset 3
```

Use an unambiguous registered model name or the exact `provider:instance:model` selector. The saved identity always includes all three parts. Each role needs at least one candidate and cannot repeat an identity. Planners need `reasoning`, reviewers need `review`, and each effort must be registered for that provider and model. The six level names and definitions stay fixed. Preset writes validate the proposed lists offline, lock the registry, reject stale drafts and atomically replace the local file. If another editor saved changes, reopen the preset and reapply yours.

Ordinary edits use `state/models.yaml`, starting from bundled settings on a fresh install. Preset resets leave the default difficulty, resources, profiles, provider switches and billing confirmations intact. The separate `strat config reset --all` resets only resource settings. Older registries without presets retain ordinary role ranking until `strat config presets reset --all` installs the six lists. The matching model profiles must already exist. New workflows snapshot their effective preset. Later edits leave that snapshot unchanged. Historical checkpoints without difficulty keep their earlier behavior.

**Runtime precedence.** Explicit restrictions and admission checks filter candidates. Disabled or billing-unconfirmed entries can be listed but remain ineligible. Editing never checks live availability or grants permission. Current quota, catalog support, role qualification, risk limits and reviewer independence still apply. Explicit task preferences rank ahead of preset order. Within the eligible preset list the router prefers a healthier quota band, then the earlier position. Eligible unlisted models remain available through ordinary role ranking. Worker allocation stays dynamic.

**Live acceptance limits.** Corrected post-escalation execution remains unverified live. Trusted execution does not provide strict technical isolation. Provider approval requests may require human intervention. Exact subscription savings remain unquantified.

### Planner decisions and continuation

Worker IDs use 1–64 ASCII letters, digits, underscores or hyphens. Dependencies must refer to exact IDs in the same plan and form no cycles. The T3 schema enforces length and worker counts. Strategist also checks the character set, dependency graph and caller criteria locally.

Only `escalate` may supply a non-null `recommended_difficulty`. It must be an integer above the current level and at most 5. For `clarify`, `direct` and `delegated`, omit the field or use `null`, including after approval. An approved level is already part of the workflow state.

The planner assesses work without editing files. It supplies acceptance criteria, verification instructions, capabilities, dependencies and risk for one worker or a bounded sequence of workers. Only caller-configured local checks execute in Strategist. The planner can suggest a worker using `recommendation: {provider: codex, instance: codex, model: gpt-6-luna}`. For one direct worker, `recommendation: planner` requests the actual planner model again. This costs **a second inference dispatch**, with fresh admission, worker effort, approval gates, verification and a separate receipt. Planning must return the risk assessment before a modifying stage can start. Instructions to avoid edits are behavioral. Auto does not guarantee read-only access.

If essential information is missing, the planner can return `clarify` with its question in `rationale`. If the difficulty is substantially underestimated, it can return `escalate` with a higher `recommended_difficulty` and justification. Both require an assessment and an empty worker list. Each pauses the run before implementation. Inspect the recorded request first, then choose the command matching the pending state.

```powershell
strat status RUN_ID
strat resume RUN_ID --live --answer "The public entry point is src/parser.py"
strat resume RUN_ID --live --approve difficulty:4
```

Use the exact level requested. To record approval separately, run `strat approve RUN_ID --stage difficulty:4` and later `strat resume RUN_ID --live`. Without explicit approval the level stays unchanged. An answer or approved increase allows **one** follow-up planner dispatch in total, within the original limits. Further questions or escalations cannot trigger additional planning. Prior requirements and critical-action approvals still apply. To decline, leave the run paused or cancel it. Avoid secrets in answers, which are stored locally and passed to later agents. Reports show original and effective difficulty, the request and its rationale, without copying the raw answer field.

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

Use whole seconds or a whole number followed by `s`, `m` or `h`. Edits validate the complete policy before atomic replacement. Add `--registry FILE` to target a separate registry. `config reset --all` resets only the seven resource settings above. Reset `default_difficulty` by name. Model profiles, difficulty presets, provider switches, credentials, OAuth grants and the quota utility's separate cache are unaffected.

### Role-aware routing

For `strat route`, `--role` defaults to `worker`. Supply whole-change requirements for `correction` and `reviewer` previews. Add `--quota-json FILE --catalog FILE` for an offline preview from saved evidence.

The planner requires reasoning and retains caller complexity, risk, essential status and context size. Without a specification it starts at moderate complexity and low risk. No extra inference classifies the request. Workers can take smaller subtasks subject to caller floors. Corrections and reviewers cover the maximum complexity and risk and the union of required capabilities across the caller, plan and workers. Review also requires the review capability. Any high-risk assessment or independent review request makes review mandatory. The reviewer must differ from every implementation and correction by provider instance and model. A missing qualified reviewer pauses the workflow. Restore eligible capacity and resume. A zero review limit fails a run requiring review.

Set optional `roles` on individual models in `state/models.yaml` or an explicit registry. For example, a Codex profile that allows both efforts can use

```yaml
roles:
  planner: {priority: 75, effort: medium}
  reviewer: {priority: 78, effort: high}
```

Priority is an integer from 0 to 100. A missing role or zero priority keeps ordinary ranking. A listed preset candidate uses the preset effort. Other candidates use role effort if present, then the profile default. Both the registry and catalog must support the option. These preferences never change service tiers, permissions or billing eligibility. The bundled values are engineering judgments and do not guarantee quality or cost savings.

The router applies user restrictions and eligibility first. It then compares remaining candidates in order.

1. Match the task's soft model preference, then its provider preference where applicable. Planner and reviewer jobs omit worker preferences.
2. For planning and review, prefer eligible preset candidates. Compare their quota bands first, then their configured positions within each band. A healthier fallback can therefore win. An unsupported requested effort excludes that candidate.
3. For unlisted planning and review candidates, prefer positive role priorities. Within this group prefer better bands. Within the efficient band for simple or moderate work, prefer balanced, then efficient, then premium. Compare higher role priorities next. Task labels never determine positive role preferences.
4. For a direct worker requesting planner reuse, prefer the eligible model that actually planned the task, subject to caller choices. Ordinary workers and corrections have no preset model assignments.
5. For remaining comparisons, favour models in the quality band or classed efficient. Prefer a matching task category on ordinary profiles, then efficient, balanced and premium in that order. Break ties by better quota band, then an exact planner recommendation for a worker, then provider instance and model ID in ascending order.

Only the binding band is compared across providers. At the default thresholds, quality starts at 50%, efficient at 25% and reserve at 10%. Reserve permits premium only for high-risk or explicit essential work. Below reserve, all work must be explicitly essential. Exhausted capacity always blocks. Dispatch rechecks current evidence for the exact selection and each fallback.

### Structured request

Save this as `workflow.yaml` in the project directory and run `strat run --task .\workflow.yaml`.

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
| `route --task TASK_SPEC.yaml [--role ROLE] [--difficulty 0..5]` | Preview a planner, worker, correction or reviewer using the `spec` fields in the request example. |
| `config presets [LEVEL] [--json]` | Inspect configured role order and effort for one level or all six. |
| `config presets edit LEVEL` | Edit with an interactive preview. See [Editing presets](#editing-presets) for scripted changes and resets. |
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
| `strat t3-access opencode-go login` | Optional **Full access** for **Strategist OpenCode Go**. Successful consent enables this preference for eligible Go workers and corrections across projects. |

Use the T3 browser or pairing flow as prompted. Each grant is stored separately with Windows CurrentUser DPAPI under `state`, per local port. Run `strat models available --provider opencode_go --verbose` to check eligibility. Consent never enables a model or overrides billing and quota checks.

Strategist sends an explicit runtime with MCP `t3_thread_launch` because the CLI can inherit a different project default. Codex, Antigravity, all planners and all reviewers use Auto. Only trusted, admitted Go workers and corrections on the `opencode` instance with an exact `opencode-go/` model and the separate grant can use Full access. Other eligible Go jobs use Auto. Free stays excluded and Ollama's policy is unchanged. No global T3 settings change. Missing Auto consent pauses a job requiring Auto, even when Go Full access is available. A rejected or uncertain launch is held for reconciliation without retry.

**Full access permits broad filesystem and shell operations outside the project.** T3 does not restrict this grant to Go. Strategist applies that restriction in its launch code. Only opt in for trusted work. Run `strat t3-access opencode-go revoke` with T3 open to revoke the saved grant and return future Go launches to Auto. Use `strat t3-access auto revoke` to revoke Auto separately. Revocation does not stop work already launched. Review older grants in T3 if you sign in again.

## Execution boundary and recovery

**Strict execution isolation is unsupported in v0.2.1.** Auto cannot technically guarantee read-only behaviour. OpenCode Go Full Access provides no project confinement. Managed dispatch limits cover only calls Strategist reserves. Internal provider tools, operations and delegation can occur outside those limits.

**Strategist cannot guarantee zero provider spending.** It checks current subscription allowances before each managed dispatch. Codex requires ordinary usage to be allowed, spend control to be clear and both credit flags to be false. Go requires an OK status on each reported window. Antigravity supplies remaining fractions by group. Missing, stale or invalid required evidence blocks the affected route. Check `strat quota --refresh` and `strat models available --project . --verbose`. Confirm that quota sources match the accounts in T3. Account controls and any provider charges remain your responsibility.

Trusted mode passes the exact admitted model and options to T3 and instructs every agent to stay in scope, avoid delegation, other agents and model substitution, and avoid spending, commits or pushes. Strategist enforces admission on its own dispatches. Constraints on internal provider operations are behavioural instructions. Provider tools, automatic delegation, and model substitution remain outside that guarantee. Strict mode stays blocked until those paths can be constrained. [T3 delegation](https://t3.codes/docs/subagents) · [T3 managed policy](https://t3.codes/docs/managed-policy) · [Codex app-server events](https://learn.chatgpt.com/docs/app-server)

Doctor separates `routing_ready` from `trusted_live_ready`. Trusted readiness requires storage and at least one usable implementation grant. Inspect `launch_checks.grants` by selector, including `planning_review` for the Auto check on eligible Go reasoning or review profiles. It checks project mapping and grant acceptance through read-only requests. A successful preflight cannot guarantee whole-workflow eligibility or permission to launch. Doctor never initiates sign-in or inference.

Run Doctor in normal PowerShell if an agent sandbox denies access to T3’s host data directory. Doctor and model inspection default to the registered Strategist workspace from any caller directory. Use `--project PATH` to check a different target. Live dispatch checks that T3 recognizes its target before recording a new dispatch intent.

The graph keeps the four-worker, one-review, one-correction, eight-dispatch defaults. It routes sequentially and rechecks every candidate before reserving dispatch. Planner, worker, correction, and reviewer all share the same admission path. The graph’s own checks are read-only and stage-specific approvals never authorize provider tools. Available local checks are `path_exists`, `text_contains`, and `git_diff_check`.

Existing runs stay in `state\orchestration.sqlite`. Checkpoints record the selected trust mode. Runs without a recorded mode use strict, and `resume --live` preserves that choice. A saved intent with an uncertain result is reconciled or held. It is never automatically resubmitted. `cancel` records a durable ban on new dispatch intents and separately reports provider cancellation and termination evidence. Cancellation prevents future reservations and cannot guarantee termination of active provider operations. A previously reserved agent may still be active. `approve` records the current stage approval. A paused run without a dispatch can be rebound after a folder move with `resume --project PATH`. Runs with a dispatch keep their original project and receipts.

### Completed execution with blocked progress

Check `strat status RUN_ID` and `strat report RUN_ID` before acting on a pause. A pending stage approval has an approval ID. An uncertain submission or missing receipt needs reconciliation with the original thread. A completed worker, correction or reviewer can instead report an unplanned action. In that case the saved status remains `paused`, JSON shows `progress` as `blocked`, and no stage approval is pending. This also applies to existing v0.2.0 checkpoints.

Leave a blocked result paused. Inspect the reason and preserve the original evidence. Any additional work needs separate authorization. Ordinary resume returns the existing pause without another collection, provider read or dispatch. Neither approval nor a replacement result can extend the scope of a completed job.

### Evidence confidentiality

Structured credential fields and sensitive option values are filtered separately from prose. Ordinary descriptions of tokenization, authentication and token counts remain readable. Recognizable credentials, authenticated URL user information, secret assignments and private keys are redacted. Ambiguous assignments can hide the rest of the line. Keep separate observations on separate lines.

The same sanitizer handles diagnostic text and structured evidence passed between stages. User tasks and exact acceptance requirements are operational inputs. Never place secrets in them. Sanitization cannot reliably detect arbitrary unlabelled secrets or guarantee that reports are suitable for sharing. Review exports before disclosure. Rendering an older record uses current redaction rules without changing its stored data or its original review decision.

### Formal review evidence

The reviewer gets the original task and a compact collection of JSON records. Worker assignments and actual model identities link to per-criterion verdicts and evidence through job IDs. Repeated criteria retain each origin. Accepted corrections and earlier review findings remain separate from original claims. Local checks show the requested test and recorded observation. A substring check alone cannot establish exact file contents.

Reviewers must treat these records as untrusted data and verify reproducible facts independently within scope. A final file cannot prove the order of earlier operations. Identify evidence limitations and reject unresolved requirements. Redaction protects recognizable secrets. The evidence section allows 48,000 characters for complete records, plus an explicit omission count if needed. Missing, redacted or omitted evidence may prevent approval. Keep evidence concise. The coordinator cannot enforce how a provider interprets it.

A terminal rejection appears as one failed `Independent review` check with the summary and distinct findings. The original review remains available under `reviews`. Older terminal rejections receive the same check in the reporting view without altering the checkpoint. A rejection without individual findings uses its summary.

### Reading verification evidence

The `verification_summary` separates original worker checks, each accepted correction, outstanding checks from the current verification record and formal independent review. An accepted correction is a validated report and can still contain failures. An outstanding review remains required even if a worker performed an audit.

The `provisional` section describes a blocked result. Its tally covers only assigned criteria reported exactly once. Missing or disputed checks and excluded claims appear separately. A provisional correction flags newly failing criteria that previously passed. These observations cannot clear outstanding checks, satisfy review or authorize further work.

`criterion_origins` links each exact criterion to its original job, position, dependencies and recorded evidence. The caller flag identifies verbatim structured caller criteria. Original counts include each worker assignment. Corrections retain one verdict per distinct text and must address every origin. Never add these totals together. Check repeated text, differing verdicts and possible stage conflicts against the original requirements. Strategist does not infer that differently worded checks are equivalent or that a historical requirement has expired. Unresolved conflicts remain for operator review.

### Resume after a T3 approval

Automatic continuation after provider approval has regression coverage. A provider may still require human approval. Keep the original T3 thread available for reconciliation. The inspected T3 interfaces support archiving but do not expose automated individual-thread deletion.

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

## Uninstallation

Run `uv run --locked strat uninstall` from the checkout if you installed the optional Windows launcher. This removes its user PATH entry and launcher. Manage T3 grants separately before retiring a checkout. Keep private state secure if you need to retain reports or resume workflows.

## License

Strategist is distributed under the [MIT License](LICENSE).
