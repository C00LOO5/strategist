"""Terminal summaries and offline reports derived from workflow records."""

import json
from collections import Counter

from strategist.graph.models import WorkerResult, WorkflowState
from strategist.graph.planning import criterion_origins, review_requested
from strategist.graph.workflow import TRUSTED_LIMITATION, blocked_result, review_failure
from strategist.redaction import sanitize


def next_action(state: WorkflowState) -> str:
    if blocked_result(state):
        return (
            "Leave this run paused. No stage approval is pending. Resume cannot advance "
            "a completed result. Inspect the report and obtain separate permission for "
            "any follow-up work."
        )
    if state.status not in {"paused", "running"}:
        return (
            "Review the failure before starting another run."
            if state.status == "failed"
            else ""
        )
    resume = f"strat resume {state.run_id}" + ("" if state.dry_run else " --live")
    if state.approval_id and state.approval_id.startswith("difficulty:"):
        return f"Review the recommendation. If authorized, {resume} --approve {state.approval_id}"
    if (
        state.advice
        and state.advice.mode == "clarify"
        and not state.answer
        and state.phase == "route"
    ):
        return f'Provide the missing information with {resume} --answer "..."'
    if state.approval_id:
        return f"Review {state.approval_id}. If authorized, strat approve {state.run_id} --stage {state.approval_id} then {resume}"
    if state.status == "running":
        return f"Check T3. If the coordinator stopped, use {resume}"
    if state.phase == "reconcile":
        return f"Check the original thread in T3 before {resume}"
    return resume


def selections(state: WorkflowState) -> dict:
    stages = {}
    for key in dict.fromkeys([*state.routes, *state.dispatches]):
        record = state.dispatches.get(key)
        route = state.routes.get(key)
        candidates = (
            [route.selected, *route.fallbacks] if route and route.selected else []
        )
        selection = (
            record.selection
            if record
            else candidates[0].selection
            if candidates
            else None
        )
        if not selection:
            continue
        provider = next(
            (c.provider for c in candidates if c.selection == selection), None
        )
        stages[key] = {
            "provider": provider,
            "instance": selection.provider_instance_id,
            "model": selection.model,
            "options": {o.id: o.value for o in selection.options},
            "runtime": record.runtime_mode if record else None,
        }
    return stages


def approval_summary(
    state: WorkflowState, stage: str, reason: str | None, *, pending=False
) -> str:
    job = state.job
    risk = {}
    if state.request.spec:
        risk["caller"] = state.request.spec.risk
    if state.advice:
        risk["planner advice"] = state.advice.assessment.risk
    scope = state.request.task
    if state.plan:
        risk["inherited plan"] = state.plan.assessment.risk
        for item in state.plan.workers:
            if stage == f"worker:{item.id}":
                risk["worker"] = item.assessment.risk
                scope = item.instruction
            elif job and job.kind == "correction":
                risk["highest worker"] = max(
                    risk.get("highest worker", "low"),
                    item.assessment.risk,
                    key=("low", "medium", "high").index,
                )
                scope = "Only recorded verification failures within the original task."
    if stage.startswith("difficulty:"):
        scope = "Change difficulty and authorize one new planning dispatch."
    elif job:
        risk["effective"] = job.spec.risk
        if job.kind == "planner":
            scope = "Planning only within the original task."

    def short(value):
        text = " ".join(sanitize(value).split())
        return text if len(text) <= 180 else text[:177] + "..."

    lines = [
        f"Strategist stage {'PENDING' if pending else 'APPROVED'}  {state.run_id}  {stage}",
        "Reason: "
        + (
            sanitize(reason)
            if pending and reason
            else short(
                (reason or "Stage decision").removeprefix(
                    f"Approval is required for {stage}. "
                )
            )
        ),
        "Scope (excerpt): " + short(scope),
        "Risk: "
        + (", ".join(f"{key}={value}" for key, value in risk.items()) or "unassessed"),
        "T3 runtime and tool permissions remain separate.",
    ]
    if not pending:
        lines.extend(["Execution has not resumed.", "Next: " + next_action(state)])
    return "\n".join(lines)


def _tally(criteria) -> str:
    if not criteria:
        return "no countable criteria"
    return f"{sum(item.passed for item in criteria)}/{len(criteria)} passed"


def _provisional(state: WorkflowState) -> dict | None:
    blocked = blocked_result(state)
    provisional = None
    if blocked:
        job = state.job
        record = state.dispatches[job.key]
        provisional = {
            "job": job.key,
            "execution": "completed",
            "recovered": record.recovered,
            "reason": blocked.approval_reason,
            "summary": blocked.summary,
        }
        if isinstance(blocked, WorkerResult):
            # Scope stops may return fewer criteria. Never count unrelated or
            # repeated claims, even in the provisional tally.
            counts = Counter(item.criterion for item in blocked.criteria)
            assigned = set(job.criteria)
            valid = [
                item
                for item in blocked.criteria
                if item.criterion in assigned and counts[item.criterion] == 1
            ]
            provisional.update(
                tally=_tally(valid),
                criteria=[item.model_dump() for item in valid],
                missing=[c for c in job.criteria if counts[c] != 1],
                excluded_claims=len(blocked.criteria) - len(valid),
            )
            if job.kind == "correction":
                previous = state.corrections[-1:] or state.workers.values()
                passed = {
                    c.criterion
                    for report in previous
                    for c in report.criteria
                    if c.passed
                }
                provisional["previously_passed"] = [
                    c.criterion for c in valid if not c.passed and c.criterion in passed
                ]
        else:
            provisional["findings"] = blocked.findings
    return provisional


def _reporting_state(state: WorkflowState) -> WorkflowState:
    """Older terminal rejections stored the review without its failed check."""
    if (
        state.status == "failed"
        and state.reviews
        and not state.reviews[-1].passed
        and len(state.reviews) >= state.request.limits.reviews
        and not any(v.source == "reviewer" and not v.passed for v in state.verification)
    ):
        return state.model_copy(
            update={
                "verification": [*state.verification, review_failure(state.reviews[-1])]
            }
        )
    return state


def _diagnostics(state: WorkflowState) -> dict:
    provisional = _provisional(state)
    original = [c for worker in state.workers.values() for c in worker.criteria]
    review = "not required" if state.plan else "undetermined"
    if review_requested(state):
        review = "outstanding"
    if state.reviews and state.reviews[-1].passed:
        review = "passed"
    elif state.reviews and state.status == "failed":
        review = "failed"
    origins = criterion_origins(state)
    repeated = sum(row["duplicate"] for row in origins)
    conflicts = sum(row["conflicting_verdicts"] for row in origins)
    return {
        "progress": "blocked" if provisional else state.status,
        "preview": "Routing preview only. Catalog offline. Quota may be queried unless supplied. T3 registration unchecked. Live readiness unverified. Run strat doctor --project PATH for the target."
        if state.dry_run
        else None,
        "next_action": next_action(state),
        "provisional": provisional,
        "verification_summary": {
            "original_workers": _tally(original) if original else None,
            "accepted_corrections": {
                f"correction:{i}": _tally(item.criteria)
                for i, item in enumerate(state.corrections, 1)
            },
            "outstanding": [
                item.check for item in state.verification if not item.passed
            ],
            "formal_review": review,
        },
        "criterion_origins": origins,
        "criterion_notice": (
            f"{repeated} repeated criteria, {conflicts} with conflicting worker verdicts. "
            "Check stage requirements for conflicts or possible supersession. "
            "No requirements were waived."
            if repeated
            or (
                state.plan
                and len(state.plan.workers) > 1
                and (
                    state.corrections or (state.job and state.job.kind == "correction")
                )
            )
            else None
        ),
    }


def summary(state: WorkflowState, *, verbose: bool = False, quiet: bool = False) -> str:
    state = _reporting_state(state)
    diagnostics = _diagnostics(state)
    verification = diagnostics["verification_summary"]
    provisional = diagnostics["provisional"]
    lines = [
        f"{state.status.upper()}  {state.run_id}  {state.request.project}",
        f"Managed dispatches: {len(state.dispatches)}",
    ]
    if diagnostics["preview"]:
        lines.append(diagnostics["preview"])
    if state.approval_id:
        lines.append(
            approval_summary(state, state.approval_id, state.reason, pending=True)
        )
    if not quiet:
        if state.difficulty is not None:
            lines.append(
                f"Difficulty {state.difficulty} {state.preset.name if state.preset else '(ordinary role priorities)'}"
            )
        for key, item in selections(state).items():
            runtime = item["runtime"] or (
                "preview" if state.dry_run else "runtime unrecorded"
            )
            if (
                state.dry_run
                and state.routes[key].selected.availability == "unverified"
            ):
                runtime += ", availability unverified"
            lines.append(
                f"{key}  {item['provider'] or item['instance']} / {item['model']}  ({runtime})"
            )
            if verbose:
                lines.append(f"  Options: {item['options']}")
        if verbose:
            lines.append(
                f"Observation window: {state.approval_wait_seconds}s per dispatch"
            )
            for key, route in state.routes.items():
                lines.append(f"{key}  {route.explanation}")
                for rejected in route.rejected:
                    lines.append(
                        f"  Excluded {rejected.model}: {rejected.admission.reason}"
                    )
            for key, record in state.dispatches.items():
                result = record.result
                lines.append(f"{key}  {result.state if result else 'intent only'}")
            lines.extend(
                f"{v.source}  {v.check}  {v.detail}" for v in state.verification
            )
        if state.summary:
            lines.append(state.summary if verbose else state.summary[:500])
    if verification["original_workers"]:
        lines.append(f"Worker-reported (original): {verification['original_workers']}")
    for key, tally in verification["accepted_corrections"].items():
        lines.append(f"Accepted {key}: {tally}")
    for source, label in (("local", "Local checks"), ("reviewer", "Reviewer findings")):
        checks = [v for v in state.verification if v.source == source]
        if checks:
            lines.append(f"{label}: {_tally(checks)}")
    if not state.verification:
        lines.append("Verification: no results recorded")
    elif verification["outstanding"]:
        lines.append(
            f"Outstanding verification checks: {len(verification['outstanding'])}"
        )
    if verification["formal_review"] in ("outstanding", "passed", "failed"):
        lines.append(f"Formal independent review: {verification['formal_review']}")
    if verification["formal_review"] == "failed" and (not verbose or quiet):
        lines.extend(
            v.detail
            for v in state.verification
            if v.source == "reviewer" and not v.passed
        )
    if diagnostics["criterion_notice"]:
        lines.append(diagnostics["criterion_notice"])
    if provisional:
        origin = "Recovered" if provisional["recovered"] else "Completed"
        lines.append(
            f"Further progress blocked. {origin} {provisional['job']} (provisional)"
        )
        if "tally" in provisional:
            lines.append(
                f"Provisional evidence: {provisional['tally']}, "
                f"{len(provisional['missing'])} missing or disputed, "
                f"{provisional['excluded_claims']} excluded claims"
            )
        if changed := provisional.get("previously_passed"):
            lines.append(
                f"Check {len(changed)} previously passing criteria now reported as failed. "
                "The provisional verdicts do not replace earlier checks."
            )
        lines.append(provisional["reason"])
        if verbose:
            lines.extend(_details(provisional))
    elif state.reason and not state.approval_id:
        lines.append(state.reason)
    if action := diagnostics["next_action"]:
        lines.append(f"Next: {action}")
    return sanitize("\n".join(lines))


def _details(value, indent="    "):
    """Indent recorded text so project content cannot add Markdown links or HTML."""
    if isinstance(value, dict):
        for key, item in value.items():
            if item is None or item == [] or item == {}:
                continue
            label = " ".join(key.splitlines())
            if isinstance(item, (dict, list)) or len(str(item).splitlines()) != 1:
                yield f"{indent}{label}"
                yield from _details(item, indent + "  ")
            else:
                yield f"{indent}{label}  {item}"
    elif isinstance(value, list):
        for index, item in enumerate(value, 1):
            if isinstance(item, dict):
                yield f"{indent}{index}."
                yield from _details(item, indent + "  ")
            else:
                yield from _details(item, indent)
    else:
        for line in str(value).splitlines():
            yield indent + line


def machine(state: WorkflowState) -> str:
    """Keep workflow fields while withholding raw receipt and recovery inputs."""
    state = _reporting_state(state)
    data = state.model_dump(
        mode="json",
        exclude={
            "answer": True,
            "recovery_output": True,
            "recovery_thread_id": True,
            "dispatches": {
                "__all__": {"result": {"output", "reply", "delivery", "request_id"}}
            },
        },
    )
    data.update(_diagnostics(state))
    return json.dumps(sanitize(data), indent=2, ensure_ascii=True)


def report(state: WorkflowState, fmt: str) -> str:
    state = _reporting_state(state)
    data = state.model_dump(
        mode="json",
        include={
            "run_id",
            "status",
            "phase",
            "dry_run",
            "trust_mode",
            "approval_wait_seconds",
            "difficulty",
            "advice",
            "unattended",
            "overrides",
            "plan",
            "workers",
            "reviews",
            "corrections",
            "verification",
            "summary",
            "reason",
            "approval_id",
        },
    )
    dispatches = {}
    for key, record in state.dispatches.items():
        result = record.result
        dispatches[key] = {
            "outcome": result.state if result else "intent only",
            "status": result.status if result else None,
            "recovered": record.recovered,
            "error": result.error.detail if result and result.error else None,
        }
    data.update(
        initial_difficulty=state.request.difficulty,
        difficulty_name=state.preset.name if state.preset else None,
        review_policy=state.preset.review if state.preset else None,
        dispatch_count=len(dispatches),
        task=state.request.task,
        project=state.request.project,
        selections=selections(state),
        dispatches=dispatches,
        limitations=TRUSTED_LIMITATION
        + (
            " Full access permits filesystem and shell operations outside the project."
            if any(d.runtime_mode == "full-access" for d in state.dispatches.values())
            else ""
        ),
        **_diagnostics(state),
        warning="Reports may contain project-specific information. Review before public sharing.",
    )
    data = sanitize(data)
    if fmt == "json":
        return json.dumps(data, indent=2, ensure_ascii=True)
    lines = [
        f"# Strategist workflow {state.run_id}",
        "",
        f"**{state.status.upper()}** · {state.phase} · Managed dispatches {len(dispatches)}",
        "",
        data["warning"],
    ]
    data["overrides"] = {
        key: value for key, value in data["overrides"].items() if value is not None
    }
    for key in (
        "task",
        "project",
        "initial_difficulty",
        "difficulty",
        "difficulty_name",
        "review_policy",
        "advice",
        "trust_mode",
        "overrides",
        "approval_wait_seconds",
        "progress",
        "preview",
        "reason",
        "next_action",
        "verification_summary",
        "provisional",
        "criterion_notice",
        "criterion_origins",
        "summary",
        "plan",
        "selections",
        "dispatches",
        "workers",
        "corrections",
        "reviews",
        "verification",
        "limitations",
    ):
        value = data[key]
        if value is None or (
            not value
            and key not in ("approval_wait_seconds", "difficulty", "initial_difficulty")
        ):
            continue
        lines.extend(
            ["", "## " + key.replace("_", " ").capitalize(), "", *_details(value)]
        )
    return "\n".join(lines)
