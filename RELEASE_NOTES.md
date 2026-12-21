# T3 Strategist v0.2.1

T3 Edition maintenance release for Windows. The dependency versions, model profiles, difficulty presets, billing rules, quota thresholds and stage approval policy are unchanged.

## Recovery and verification

- A completed worker, correction or reviewer reporting an unplanned action stays paused with blocked progress. Ordinary resume returns the saved result without recollection or inference. Preserve the run and separately authorize any follow-up. Pending approvals, interrupted work and uncertain submissions still use their existing recovery paths.
- Status and reports separate original checks, provisional evidence, accepted corrections, outstanding checks and formal review. Provisional evidence cannot clear a failure. Compare each tally against its own assignments.
- Corrections receive previous evidence and the origins of exact criteria. Repeated criteria and conflicting verdicts are flagged. Reviewers receive structured worker verdicts and evidence by assignment, local observations, accepted corrections and prior review findings. Evidence is untrusted. Oversized records are explicitly counted as omitted. Reviewers must verify current facts independently and identify limitations on historical claims. Operators must decide whether differently worded or stage-specific requirements conflict. No criterion is automatically waived.

- Terminal review rejection now adds a failed `Independent review` entry to `verification` and its label to `verification_summary.outstanding`. Historical terminal rejections receive the entry at display time. Scripts should read the structured `reviews` record for the original decision and avoid counting the same rejection twice.

## Discovery and readiness

- An abbreviated T3 listing can trigger up to twelve exact searches per live capture. Enabled profiles come first in registry order. Results, including failures, share the original expiry. Unsearched identities remain omitted. Supply fresh exact evidence if a repeated capture would exhaust the same budget.
- Instance, driver, model and requested options must match. Ambiguity and stale or unavailable evidence block admission. Discovery alone cannot confirm provider access, subscription coverage, quota or launch eligibility.
- Offline routing previews leave registration unchecked. Use `strat doctor --project PATH` for the intended root. Register a missing project only with permission. A registration pause can continue by run ID once the root is verified.

## Planning and authorization

Strategist owns qualified independent review and excludes the actual implementation and correction identities. A worker audit cannot replace it. In new plans, review-category workers must avoid `independent_reviewer`, `formal_reviewer`, `formal_independent_review` and `formal_independent_reviewer`, including case and hyphen variants. Give specialist workers distinct IDs. Use the plan's `independent_review` flag to request formal review.

Prompts distinguish mandatory requirements, conditional goals, intermediate checks and final deliverables. They tell agents to respect file restrictions, disclose additional scratch paths, test environmental access in context, retain successes and stop repeated equivalent failures. Dependency and correction prompts carry earlier evidence. Strategist enforces declared approvals, admission, receipt handling, review and managed dispatch limits. Provider-internal retries and writes depend on agent behavior. Auto cannot guarantee read-only execution, Full Access lacks project confinement and strict isolation remains unavailable. Connectivity, unattended completion, cost and quota savings are not guaranteed.

## Evidence redaction

STR-14 separates structured credential names from credential-bearing free text. Reviewer evidence and reports retain ordinary technical terms such as *tokenization* and numeric input and output token counts. Earlier reports may now display previously hidden technical prose. Secret fields, recognizable credentials and private transport and recovery data remain protected. Review exports before sharing.

## Automation and compatibility

- Interactive `approve` shows the stage, reason, scope excerpt, risk and next action. It records a decision without resuming execution or granting provider permissions. Use `--verbose` for detail. Select `--json` explicitly in scripts. Redirected workflow output continues to default to JSON.
- Workflow JSON from `run`, `resume`, `status` and `approve` omits `answer`, `recovery_thread_id`, `recovery_output` and `dispatches.*.result.{output,reply,delivery,request_id}`. Stop reading raw results from these fields. Use structured worker, correction, review and verification records. Sensitive keys and recognizable credentials can be omitted or redacted, including option values. History and reports also sanitize text. The separate cancellation response is unchanged. Review project content before sharing.
- Workflow and report JSON add `progress`, `preview`, `next_action`, `provisional`, `verification_summary`, `criterion_origins` and `criterion_notice`. Check `progress` and `approval_id` before automating recovery. A stored `status` of `paused` with `progress` of `blocked` cannot advance through approval or resume.
- Model JSON adds `catalog_status`. Doctor adds `project_registration` and `next_action` and resolves the target path. Routing previews include a readiness warning. Catalog caches accept older records without `searches`. Fresh explicit files receive no supplemental lookups. Live admission can refresh expired evidence. The full model refresh command also checks native providers and quota.
- Existing checkpoints and receipts remain readable in place. No schema migration, account reconfiguration or preset reset is required. Back up private state and follow the [upgrade instructions](README.md#upgrading-from-v020). The public registry keeps every profile disabled and billing unverified.
