"""Build jobs from a validated plan and keep user routing constraints intact."""

import json

from strategist.graph.models import (
    Assessment,
    ExecutionPlan,
    Job,
    WorkflowState,
    WorkItem,
)
from strategist.routing.registry import RoutingConfig
from strategist.schemas import TaskSpec

_RISKS = ("low", "medium", "high")
_COMPLEXITIES = ("simple", "moderate", "complex")


def direct_plan(state: WorkflowState) -> ExecutionPlan:
    request = state.request
    spec = request.spec
    assert spec is not None
    assessment = Assessment.model_validate(
        spec.model_dump(include=set(Assessment.model_fields))
    )
    return ExecutionPlan(
        assessment=assessment,
        mode="direct",
        rationale="The caller supplied task requirements and acceptance criteria.",
        workers=[
            WorkItem(
                id="direct",
                instruction=request.task,
                assessment=assessment,
                depends_on=[],
                acceptance_criteria=request.acceptance_criteria,
            )
        ],
    )


def planner_vocabulary(registry: RoutingConfig) -> tuple[list[str], list[str]]:
    categories = sorted(
        {task for model in registry.models for task in model.preferred_tasks}
    )
    capabilities = sorted(
        {cap for model in registry.models for cap in model.capabilities}
    )
    return categories, capabilities


def parse_planner_output(state: WorkflowState, output: object) -> ExecutionPlan:
    # Correct only the label, never the work or the persisted receipt.
    if (
        state.request.mode == "auto"
        and isinstance(output, dict)
        and output.get("mode") == "delegated"
        and isinstance(output.get("workers"), list)
        and len(output["workers"]) == 1
    ):
        output = {**output, "mode": "direct"}
    return ExecutionPlan.model_validate(output)


def validate_plan(
    state: WorkflowState, plan: ExecutionPlan, registry: RoutingConfig | None = None
) -> None:
    if state.request.mode != "auto" and plan.mode != state.request.mode:
        raise ValueError(f"The caller requires {state.request.mode} mode.")
    if len(plan.workers) > state.request.limits.workers:
        raise ValueError(
            f"The plan exceeds the {state.request.limits.workers}-worker limit."
        )
    criteria = {
        criterion for item in plan.workers for criterion in item.acceptance_criteria
    }
    if not set(state.request.acceptance_criteria) <= criteria:
        raise ValueError(
            "The plan must retain the caller's acceptance criteria verbatim."
        )
    if registry is not None:
        categories, capabilities = planner_vocabulary(registry)
        assessments = [plan.assessment, *(item.assessment for item in plan.workers)]
        unknown = {
            cap for item in assessments for cap in item.required_capabilities
        }.difference(capabilities)
        unmatched = {item.category for item in assessments}.difference(categories)
        errors = []
        if unknown:
            errors.append(
                f"Unsupported capabilities: {', '.join(sorted(unknown))}. Configured: {', '.join(capabilities)}."
            )
        if categories and unmatched:
            errors.append(
                f"Unknown planner categories: {', '.join(sorted(unmatched))}. Configured: {', '.join(categories)}."
            )
        if errors:
            raise ValueError(" ".join(errors))


def review_requested(state: WorkflowState) -> bool:
    return bool(
        (state.request.spec and state.request.spec.independent_review)
        or (
            state.plan
            and (
                state.plan.assessment.independent_review
                or any(
                    item.assessment.independent_review for item in state.plan.workers
                )
            )
        )
    )


def _execution_spec(state: WorkflowState, assessment: Assessment) -> TaskSpec:
    assert state.plan is not None
    given = state.request.spec
    floor = (
        (state.plan.assessment, given)
        if given is not None
        else (state.plan.assessment,)
    )
    spec = given.model_dump() if given else {}
    spec.update(
        category=assessment.category,
        complexity=max(
            [assessment.complexity, *([given.complexity] if given else [])],
            key=_COMPLEXITIES.index,
        ),
        risk=max([assessment.risk, *(item.risk for item in floor)], key=_RISKS.index),
        required_capabilities=sorted(
            {
                *assessment.required_capabilities,
                *(
                    capability
                    for item in floor
                    for capability in item.required_capabilities
                ),
            }
        ),
        independent_review=review_requested(state),
    )
    return TaskSpec.model_validate(spec)


def planner_job(state: WorkflowState) -> Job:
    given = state.request.spec
    return Job(
        key="planner",
        kind="planner",
        spec=TaskSpec(
            category="planning",
            required_capabilities=["reasoning"],
            essential=bool(given and given.essential),
        ),
        approval_reason=state.request.approval_reason
        or (
            "The caller marked the task high risk."
            if given and given.risk == "high"
            else None
        ),
    )


def worker_job(state: WorkflowState, item: WorkItem) -> Job:
    assert state.plan is not None
    return Job(
        key=f"worker:{item.id}",
        kind="worker",
        spec=_execution_spec(state, item.assessment),
        criteria=item.acceptance_criteria,
        approval_reason=item.approval_reason
        or state.plan.approval_reason
        or state.request.approval_reason,
    )


def correction_job(state: WorkflowState) -> Job:
    assert state.plan is not None
    return Job(
        key=f"correction:{len(state.corrections) + 1}",
        kind="correction",
        spec=_execution_spec(state, state.plan.assessment),
        criteria=list(
            dict.fromkeys(
                criterion
                for worker in state.plan.workers
                for criterion in worker.acceptance_criteria
            )
        ),
        approval_reason=state.plan.approval_reason or state.request.approval_reason,
    )


def reviewer_job(state: WorkflowState) -> Job:
    assert state.plan is not None
    return Job(
        key="reviewer" if not state.reviews else f"reviewer:{len(state.reviews) + 1}",
        kind="reviewer",
        spec=TaskSpec(
            category="review",
            complexity=state.plan.assessment.complexity,
            risk=state.plan.assessment.risk,
            required_capabilities=["review"],
            essential=bool(state.request.spec and state.request.spec.essential),
        ),
    )


def job_prompt(state: WorkflowState, job: Job, registry: RoutingConfig) -> str:
    request = state.request
    controls = (
        "Work only within the stated task and target project. Do not independently delegate work, "
        "invoke subagents or other AI models, launch external AI agent CLIs, or substitute the assigned model. "
        "Return work to Strategist for further routing. Do not purchase credits, use paid overage, commit, or push. "
        "Do not perform destructive or out-of-scope actions. Stop and report an approval_reason if they are needed. "
        "Return the requested structured output and identify evidence accurately. "
        "Prefer the directly exposed t3_submit_output tool or its provider-namespaced "
        "equivalent (e.g. mcp__t3_code__t3_submit_output) over generic MCP wrappers."
    )
    prompt = [controls, "Original task:\n" + request.task]
    if job.kind == "planner":
        categories, capabilities = planner_vocabulary(registry)
        mode_rule = (
            "Choose direct when decomposition would not help. Never return auto."
            if request.mode == "auto"
            else f"The caller requires {request.mode} mode."
        )
        prompt.extend(
            (
                (
                    "Assess and plan without editing project files. Valid modes: direct requires exactly one worker; "
                    "delegated requires at least two workers. Independent review does not count as a worker. "
                    f"Maximum workers: {request.limits.workers}. {mode_rule} "
                    "Describe each subtask and its dependencies. "
                    "Retain all caller criteria verbatim. Identify critical actions that need prior approval. "
                    "Propose work requirements only and leave model selection to the orchestrator."
                ),
                "For the overall assessment and every worker, use only these exact registry labels: "
                + json.dumps(
                    {
                        "category": categories
                        or "No preferences configured; use a concise task label",
                        "required_capabilities": capabilities,
                    }
                )
                + ". Choose one category and list only necessary capabilities. "
                "Keep concrete operations, read-only restrictions and verification steps in instructions and criteria. "
                "Never invent labels or omit a requirement. Flag any unmet requirement in approval_reason.",
                "Caller input:\n"
                + json.dumps(
                    {
                        "spec": request.spec.model_dump(mode="json")
                        if request.spec
                        else None,
                        "acceptance_criteria": request.acceptance_criteria,
                    },
                    ensure_ascii=False,
                ),
            )
        )
    elif job.kind == "worker":
        assert state.plan is not None
        item = next(
            item for item in state.plan.workers if f"worker:{item.id}" == job.key
        )
        prompt.append("Assigned work:\n" + item.instruction)
        if item.depends_on:
            dependencies = {
                key: state.workers[f"worker:{key}"].summary for key in item.depends_on
            }
            prompt.append(
                "Dependency results:\n" + json.dumps(dependencies, ensure_ascii=False)
            )
    elif job.kind == "correction":
        failed = [
            item.model_dump(mode="json")
            for item in state.verification
            if not item.passed
        ]
        prompt.append(
            "Correct only these verification failures within the existing task scope:\n"
            + json.dumps(failed, ensure_ascii=False)
        )
    else:
        prompt.append(
            "Independently review the project result against the acceptance criteria. Do not edit the project."
        )
        prompt.append(
            "Worker summaries:\n"
            + json.dumps(
                {key: value.summary for key, value in state.workers.items()},
                ensure_ascii=False,
            )
        )
        assert state.plan is not None
        criteria = [
            criterion
            for item in state.plan.workers
            for criterion in item.acceptance_criteria
        ]
        prompt.append("Review criteria:\n" + json.dumps(criteria, ensure_ascii=False))
    if job.criteria:
        prompt.append(
            "Report each criterion exactly once, with its exact text, pass/fail, and evidence:\n"
            + json.dumps(job.criteria, ensure_ascii=False)
        )
    if job.key in state.approved_jobs:
        prompt.append(
            "The operator approved this job's stated scope only. Report any further critical action for separate approval."
        )
    return "\n\n".join(prompt)
