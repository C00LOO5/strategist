"""Sequential LangGraph orchestration around the existing routing and T3 adapters."""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from strategist.adapters import t3_mcp
from strategist.adapters.codex import CodexAdapter
from strategist.adapters.t3 import ManagedLaunch, T3Adapter, t3_output_schema
from strategist.adapters.t3_catalog import T3Catalog
from strategist.adapters.t3_mcp import CatalogError
from strategist.graph.models import (
    CandidateCheck,
    DispatchRecord,
    ExecutionPlan,
    Job,
    ReviewResult,
    VerificationResult,
    WorkerResult,
    WorkflowState,
)
from strategist.graph.planning import (
    correction_job,
    direct_plan,
    job_prompt,
    parse_planner_output,
    planner_job,
    planner_output_schema,
    review_requested,
    reviewer_job,
    validate_plan,
    worker_job,
    worker_recommendation,
)
from strategist.graph.storage import DispatchJournal
from strategist.graph.verification import verify_local
from strategist.redaction import sanitize
from strategist.routing.registry import OverrideError, Overrides, RoutingConfig
from strategist.routing.router import check_admission, route
from strategist.schemas import (
    AdapterError,
    AgentResponse,
    ExecutionResult,
    QuotaSnapshot,
    TaskSpec,
    ThreadIdentity,
    ThreadStartRequest,
)

LIVE_BLOCKER = "Strict T3 dispatch is blocked until T3 app-owned and provider-native delegation are enforced."
TRUSTED_LIMITATION = (
    "Strategist controls its own dispatches. Constraints on delegation, tools, and "
    "model substitution are instructions to the agent. Internal provider operations "
    "are outside Strategist's enforcement."
)
_FAILED_RUNS = {"failed", "cancelled", "interrupted", "rolled_back"}


@dataclass(frozen=True)
class WorkflowServices:
    registry: Callable[[], RoutingConfig]
    quota: Callable[[], QuotaSnapshot]
    catalog: Callable[[], T3Catalog | None]
    t3: T3Adapter | CodexAdapter
    delegation_blocker: str | None = LIVE_BLOCKER
    progress: Callable[[str], None] = lambda _: None


class GraphState(TypedDict):
    workflow: dict


def build_graph(saver: SqliteSaver, database: Path, services: WorkflowServices):
    journal = DispatchJournal(database)
    journal.setup()
    nodes = _Nodes(database.parent, services, journal)
    graph = StateGraph(GraphState)
    steps = {
        "assess": nodes.assess,
        "route": nodes.route,
        "dispatch": nodes.dispatch,
        "collect": nodes.collect,
        "verify": nodes.verify,
        "reconcile": nodes.reconcile,
    }
    transitions = {
        "assess": ["route"],
        "route": ["route", "dispatch", "verify"],
        "dispatch": ["collect", "reconcile", "route"],
        "collect": ["route", "reconcile"],
        "verify": ["route"],
        "reconcile": ["collect"],
    }

    def following(state: GraphState) -> str:
        run = state["workflow"]
        return run["phase"] if run["status"] == "running" else END

    def wrap(
        step: Callable[[WorkflowState], None],
    ) -> Callable[[GraphState], GraphState]:
        def execute(state: GraphState) -> GraphState:
            run = WorkflowState.model_validate(state["workflow"])
            if journal.cancelled(run.run_id):
                run.status, run.reason = (
                    "cancelled",
                    "Workflow cancellation requested. No new dispatch may start.",
                )
            else:
                try:
                    step(run)
                except OverrideError as exc:
                    run.phase = "route"
                    _pause(run, str(exc))
                except CatalogError as exc:
                    run.phase = "route"
                    _pause(run, f"T3 catalog refresh failed. {exc}")
            return {"workflow": run.model_dump(mode="json")}

        return execute

    for key, step in steps.items():
        graph.add_node(key, wrap(step))
        graph.add_conditional_edges(key, following, [*transitions[key], END])
    graph.add_conditional_edges(START, following, [*steps, END])
    return graph.compile(checkpointer=saver)


def _pause(state: WorkflowState, reason: str) -> None:
    state.status, state.reason = "paused", reason


def _fail(state: WorkflowState, reason: str) -> None:
    state.status, state.reason = "failed", reason


def _output_type(job: Job) -> type[ExecutionPlan | WorkerResult | ReviewResult]:
    if job.kind == "planner":
        return ExecutionPlan
    if job.kind == "reviewer":
        return ReviewResult
    return WorkerResult


def review_failure(review: ReviewResult) -> VerificationResult:
    return VerificationResult(
        check="Independent review",
        source="reviewer",
        passed=False,
        detail="\n".join(dict.fromkeys([review.summary, *review.findings])),
    )


def blocked_result(state: WorkflowState) -> WorkerResult | ReviewResult | None:
    """Derive a completed scope stop from the receipt, including v0.2.0 pauses."""
    job = state.job
    if (
        state.status != "paused"
        or state.phase not in ("collect", "reconcile")
        or state.approval_id is not None
        or not job
        or job.kind == "planner"
    ):
        return None
    record = state.dispatches.get(job.key)
    result = record.result if record else None
    if not result or result.state != "completed" or result.error:
        return None
    try:
        output = _output_type(job).model_validate(result.output)
    except ValidationError:
        return None
    if isinstance(output, (WorkerResult, ReviewResult)) and output.approval_reason:
        return output
    return None


def _progress_stage(key: str) -> str:
    if key == "planner":
        return "Planner"
    if key.startswith("planner:"):
        return "Planner (follow-up)"
    if key == "worker:direct":
        return "Worker"
    if key.startswith("worker:"):
        return f"Worker ({key.split(':', 1)[1]})"
    if key.startswith("correction:"):
        return f"Correction {key.split(':', 1)[1]}"
    if key == "reviewer":
        return "Reviewer"
    if key.startswith("reviewer:"):
        return f"Reviewer {key.split(':', 1)[1]}"
    return key


def _progress_effort(options) -> str | None:
    by_id = {opt.id: opt.value for opt in options}
    for name in ("thought_level", "reasoningEffort", "variant", "effort"):
        value = by_id.get(name)
        if isinstance(value, str) and value:
            return value
    return None


class _Nodes:
    def __init__(
        self, directory: Path, services: WorkflowServices, journal: DispatchJournal
    ) -> None:
        self.directory = directory
        self.services = services
        self.journal = journal
        self.progress = services.progress

    def assess(self, state: WorkflowState) -> None:
        project_name = Path(state.request.project).name or state.request.project
        if state.difficulty is not None:
            level_name = (
                state.preset.name if state.preset else "ordinary role priorities"
            )
            self.progress(
                f"Strategist · {project_name} · Difficulty {state.difficulty} {level_name}"
            )
        else:
            self.progress(f"Strategist · {project_name}")
        if state.request.mode == "delegated" and state.request.limits.workers < 2:
            _fail(state, "Delegated mode requires a worker limit of at least two.")
            return
        if (
            state.plan is None
            and state.request.mode == "direct"
            and state.request.spec is not None
            and state.request.acceptance_criteria
        ):
            state.plan = direct_plan(state)
        if state.plan is not None:
            try:
                validate_plan(state, state.plan)
            except ValueError as exc:
                _fail(state, f"Invalid execution plan. {exc}")
                return
        state.phase = "route"

    def _next_job(self, state: WorkflowState) -> Job | None:
        if state.plan is None:
            if state.advice:
                target = state.advice.recommended_difficulty
                if target is None:
                    if not state.answer:
                        _pause(
                            state,
                            "Planner needs clarification. " + state.advice.rationale,
                        )
                        return None
                else:
                    stage = f"difficulty:{target}"
                    if stage not in state.approved_jobs:
                        state.approval_id = stage
                        _pause(
                            state,
                            f"Approve difficulty {target} and one new planning dispatch to continue. "
                            + state.advice.rationale,
                        )
                        return None
                    if state.difficulty != target:
                        upgraded = self.services.registry().preset(target)
                        if state.preset and not upgraded:
                            _pause(
                                state,
                                "Restore the difficulty registry before resuming the approved change.",
                            )
                            return None
                        state.difficulty = target
                        state.preset = upgraded
            return planner_job(state)
        # A blocked restricted preview must retry the same stage on resume.
        done = (
            {
                key
                for key, decision in state.routes.items()
                if decision.selected or state.overrides == Overrides()
            }
            if state.dry_run
            else state.workers
        )
        for item in state.plan.ordered_workers():
            job = worker_job(state, item)
            if job.key not in done:
                return job
        if not state.dry_run:
            if not state.verification:
                state.phase = "verify"
                return None
            if any(not item.passed for item in state.verification):
                if len(state.corrections) >= state.request.limits.corrections:
                    _fail(
                        state,
                        "Verification failed and the corrective execution limit was reached.",
                    )
                    return None
                return correction_job(state)
        if review_requested(state) and (
            not state.reviews or not state.reviews[-1].passed
        ):
            if not state.request.limits.reviews:
                _fail(
                    state,
                    "Independent review is required but this run allows zero reviews. Start a new run with review capacity.",
                )
                return None
            preview = state.routes.get("reviewer")
            if not state.dry_run or not preview or not preview.selected:
                return reviewer_job(state)
        if state.dry_run:
            state.status = "dry_run"
            state.summary = (
                "Plan and routes previewed. Execution and verification were skipped."
            )
        else:
            state.status = "completed"
            state.summary = "\n".join(
                [
                    *(item.summary for item in state.workers.values()),
                    *(item.summary for item in state.corrections),
                    *(item.summary for item in state.reviews),
                ]
            )
        state.job = None
        return None

    def _registry(self, state: WorkflowState, job: Job) -> RoutingConfig:
        registry = state.overrides.scoped(
            self.services.registry(),
            job.spec,
            worker=job.kind in ("worker", "correction"),
        )
        if state.request.backend == "codex":
            registry = registry.model_copy(
                update={
                    "models": [
                        model
                        for model in registry.models
                        if model.provider == "codex"
                        and model.provider_instance_id == "codex"
                    ]
                }
            )
        if job.kind != "reviewer":
            return registry
        used = {
            (record.selection.provider_instance_id, record.selection.model)
            for key, record in state.dispatches.items()
            if key.startswith(("worker:", "correction:"))
        }
        if state.dry_run:
            used.update(
                (
                    record.selected.selection.provider_instance_id,
                    record.selected.selection.model,
                )
                for key, record in state.routes.items()
                if key.startswith(("worker:", "correction:")) and record.selected
            )
        return registry.model_copy(
            update={
                "models": [
                    model
                    for model in registry.models
                    if (model.provider_instance_id, model.model) not in used
                ]
            }
        )

    def _quota(self) -> QuotaSnapshot | None:
        try:
            return self.services.quota()
        except AdapterError:
            return None

    def _catalog(self) -> T3Catalog | None:
        try:
            return self.services.catalog()
        except (OSError, ValidationError) as exc:
            raise CatalogError(
                "Unreadable or invalid T3 catalog. Refresh or replace it before retrying."
            ) from exc

    def _guard(self, state: WorkflowState, job: Job) -> bool:
        backend = self.services.t3
        blocker = None
        if isinstance(backend, CodexAdapter):
            blocker = backend.blocker
        elif state.trust_mode == "strict":
            blocker = (
                LIVE_BLOCKER
                if isinstance(backend, T3Adapter)
                else self.services.delegation_blocker
            )
        if blocker is not None:
            _pause(state, blocker)
            return False
        reason = job.approval_reason
        if (
            reason is None
            and job.kind in ("worker", "correction")
            and job.spec.risk == "high"
        ):
            reason = "This execution stage is classified as high risk."
        if reason is not None and job.key not in state.approved_jobs:
            state.approval_id = job.key
            _pause(state, f"Approval is required for {job.key}. {reason}")
            return False
        return True

    def route(self, state: WorkflowState) -> None:
        job = self._next_job(state)
        if job is None:
            return
        state.job = job
        if job.spec.risk == "high" and not state.request.limits.reviews:
            _fail(
                state,
                "High-risk work requires independent review. Start a new run with review capacity.",
            )
            return
        if not state.dry_run and not self._guard(state, job):
            return
        self.progress(f"{_progress_stage(job.key)} · Checking quota and availability")
        registry = self._registry(state, job)
        quota, catalog = self._quota(), self._catalog()
        if job.kind == "planner" and (state.overrides.model or state.overrides.effort):
            # Avoid spending a planner dispatch on an already impossible worker.
            spec = state.request.spec or TaskSpec(
                category="general", complexity="simple"
            )
            workers = state.overrides.scoped(registry, spec, worker=True)
            preview = route(
                spec,
                workers,
                quota,
                workers.policy,
                catalog=catalog,
                require_available=not state.dry_run or catalog is not None,
            )
            if not preview.selected:
                reasons = [item.admission.reason for item in preview.rejected]
                _pause(
                    state,
                    "Worker override unavailable. " + " ".join(dict.fromkeys(reasons)),
                )
                return
        recommendation, reuse = worker_recommendation(state, job)
        decision = route(
            job.spec,
            registry,
            quota,
            registry.policy,
            role=job.kind,
            preset=state.preset,
            recommendation=recommendation,
            reuse_planner=reuse,
            catalog=catalog,
            require_available=(state.overrides != Overrides() or job.kind == "reviewer")
            and (not state.dry_run or catalog is not None),
        )
        decision.difficulty = state.difficulty
        state.routes[job.key] = decision
        if decision.selected:
            selected = decision.selected
            effort = _progress_effort(selected.selection.options)
            suffix = f" ({effort})" if effort else ""
            self.progress(
                f"{_progress_stage(job.key)} · Selected {selected.provider} / {selected.selection.model}{suffix}"
            )
        elif job.kind == "reviewer":
            reasons = dict.fromkeys(item.admission.reason for item in decision.rejected)
            _pause(
                state,
                "No qualified independent reviewer. Check quota and availability or enable "
                "a qualified reviewer within the provider restriction. Use a different "
                "model from every worker and correction. " + " ".join(reasons),
            )
            return
        elif state.overrides != Overrides() or (
            state.preset and (not state.dry_run or job.kind == "planner")
        ):
            reasons = dict.fromkeys(item.admission.reason for item in decision.rejected)
            _pause(
                state,
                f"No eligible model for {job.key}. Check quota, catalog, profile options and restrictions. "
                + (
                    " ".join(reasons)
                    or "Check provider restrictions and independent review requirements."
                ),
            )
            return
        if state.dry_run:
            if not decision.selected:
                # Preserve the inspection-only exit code of unrestricted previews.
                state.status = "dry_run"
                state.summary = f"Blocked preview for {job.key}. {decision.explanation} Check enabled models, quota and catalog evidence."
            elif state.plan is None:
                state.status = "dry_run"
                state.summary = "Planner route previewed. No AI assessment was performed. Supply a structured plan to preview worker routes."
            return
        if decision.selected is None:
            _pause(state, f"No eligible model for {job.key}. {decision.explanation}")
            return
        state.phase = "dispatch"

    def dispatch(self, state: WorkflowState) -> None:
        job = state.job
        assert job is not None and not state.dry_run
        state.dispatches = self.journal.records(state.run_id)
        recorded = state.dispatches.get(job.key)
        if recorded is not None:
            state.phase = "reconcile" if recorded.result is None else "collect"
            return
        # A pre-upgrade checkpoint may contain a job built with weaker floors.
        # Only rebuild before reservation. Existing receipts always reconcile.
        rebuild = {
            "planner": planner_job,
            "correction": correction_job,
            "reviewer": reviewer_job,
        }.get(job.kind)
        if rebuild and rebuild(state) != job:
            state.phase = "route"
            return
        if not self._guard(state, job):
            return
        if len(state.dispatches) >= state.request.limits.dispatches:
            _fail(state, "The inference dispatch limit was reached.")
            return
        project_id = None
        if isinstance(self.services.t3, T3Adapter):
            try:
                self.services.t3.list_threads(state.request.project)
                project_id = t3_mcp.project_id(state.request.project)
            except CatalogError as exc:
                state.phase = "route"
                _pause(
                    state,
                    f"T3 project verification failed. {exc} Check strat doctor --project PATH for the target.",
                )
                return
            except AdapterError as exc:
                state.phase = "route"
                _pause(state, exc.error.detail)
                return
        decision = state.routes[job.key]
        assert decision.selected is not None
        checks: list[CandidateCheck] = []
        state.admissions[job.key] = checks
        title = f"orch {state.run_id} {job.key}"
        with TemporaryDirectory(prefix="schema-", dir=self.directory) as temporary:
            schema = Path(temporary) / "output.json"
            for candidate in (decision.selected, *decision.fallbacks):
                registry = self._registry(state, job)
                admission = check_admission(
                    job.spec,
                    registry,
                    candidate.selection,
                    self._quota(),
                    registry.policy,
                    role=job.kind,
                    preset=state.preset,
                    catalog=self._catalog(),
                )
                checks.append(
                    CandidateCheck(selection=candidate.selection, admission=admission)
                )
                if not admission.allowed:
                    continue
                document = (
                    planner_output_schema(state, registry)
                    if job.kind == "planner"
                    else _output_type(job).model_json_schema()
                )
                prompt = job_prompt(state, job, registry)
                if state.request.backend == "t3":
                    document = t3_output_schema(document)
                schema.write_text(json.dumps(document), encoding="utf-8")
                request = ThreadStartRequest(
                    project=state.request.project,
                    message=prompt,
                    selection=candidate.selection,
                    title=title,
                    wait=True,
                    output_schema_path=schema,
                )
                record = DispatchRecord(
                    title=title,
                    selection=candidate.selection,
                    expected_project_id=project_id,
                )
                if project_id is not None:
                    profile = next(
                        m
                        for m in registry.models
                        if (m.provider_instance_id, m.model)
                        == (
                            candidate.selection.provider_instance_id,
                            candidate.selection.model,
                        )
                    )
                    if (
                        state.trust_mode != "trusted"
                        or state.request.backend != "t3"
                        or profile.provider != candidate.provider
                        or profile.quota_pool != candidate.quota_pool
                    ):
                        _pause(state, "T3 dispatch identity changed since routing.")
                        return
                    runtime = t3_mcp.launch_mode(
                        profile.provider,
                        candidate.selection,
                        job.kind in ("worker", "correction"),
                    )
                    request = ManagedLaunch(
                        **request.model_dump(),
                        project_id=project_id,
                        runtime_mode=runtime,
                    )
                    record.runtime_mode = runtime
                if not self.journal.reserve(state.run_id, job.key, record):
                    if self.journal.cancelled(state.run_id):
                        state.status, state.reason = (
                            "cancelled",
                            "Workflow cancellation requested before dispatch.",
                        )
                        return
                    state.dispatches = self.journal.records(state.run_id)
                    state.phase = (
                        "reconcile"
                        if state.dispatches[job.key].result is None
                        else "collect"
                    )
                    return
                effort = _progress_effort(candidate.selection.options)
                runtime = record.runtime_mode or "unspecified"
                detail = f"{effort}, {runtime}" if effort else runtime
                self.progress(
                    f"{_progress_stage(job.key)} · Dispatching {candidate.selection.model} ({detail})"
                )
                result = self.services.t3.start(request)
                if (
                    result.state == "completed"
                    and isinstance(result.reply, str)
                    and result.reply.strip()
                ):
                    cleaned = sanitize(result.reply)
                    self.journal.save_response(
                        state.run_id,
                        job.key,
                        AgentResponse(
                            status="available",
                            thread_id=result.thread.thread_id
                            if result.thread
                            else None,
                            run_id=result.thread.run_id if result.thread else None,
                            text=cleaned,
                            char_count=len(cleaned),
                            message_count=1,
                            captured_at=datetime.now(UTC).isoformat(),
                        ),
                    )
                record.result = result.model_copy(update={"reply": None})
                self.journal.save_receipt(state.run_id, job.key, record)
                state.dispatches[job.key] = record
                state.phase = "collect"
                return
        state.phase = "route"
        reasons = dict.fromkeys(item.admission.reason for item in checks)
        hint = (
            " Check independent reviewer eligibility and availability."
            if job.kind == "reviewer"
            else ""
        )
        _pause(
            state,
            f"Every candidate failed dispatch admission for {job.key}. "
            + " ".join(reasons)
            + hint,
        )

    def _validate_output(
        self, state: WorkflowState, job: Job, raw: object
    ) -> ExecutionPlan | WorkerResult | ReviewResult:
        if job.kind == "planner":
            plan = parse_planner_output(state, raw)
            validate_plan(state, plan, self._registry(state, job))
            return plan
        output = _output_type(job).model_validate(raw)
        if isinstance(output, WorkerResult) and not output.approval_reason:
            observed = [item.criterion for item in output.criteria]
            if len(observed) != len(job.criteria) or set(observed) != set(job.criteria):
                raise ValueError(
                    "The result must report every assigned criterion exactly once."
                )
        return output

    def _capture_response(
        self, state: WorkflowState, job: Job, thread_id: str, run_id: str
    ) -> None:
        """Persist the final completed assistant message without failing the run."""
        if state.request.backend != "t3":
            return
        reader = getattr(self.services.t3, "read_run_assistant_message", None)
        if reader is None:
            return
        prior = self.journal.response(state.run_id, job.key)
        if prior is not None and prior.status == "available":
            return
        try:
            response = reader(thread_id, run_id)
            if response.status == "missing":
                time.sleep(0.5)
                response = reader(thread_id, run_id)
        except (
            AdapterError,
            CatalogError,
            OSError,
            TypeError,
            ValueError,
            RuntimeError,
        ):
            response = AgentResponse(
                status="error",
                thread_id=thread_id,
                run_id=run_id,
                captured_at=datetime.now(UTC).isoformat(),
                reason="Could not retrieve the original T3 response.",
            )
        self.journal.save_response(state.run_id, job.key, response)

    def collect(self, state: WorkflowState) -> None:
        job = state.job
        assert job is not None
        result = state.dispatches[job.key].result
        assert result is not None
        if result.state in ("submitted", "needs_input", "ambiguous") or (
            result.error is not None and result.error.kind == "missing_output"
        ):
            state.phase = "reconcile"
            if (
                state.trust_mode == "trusted"
                and state.request.backend == "t3"
                and result.state in ("submitted", "needs_input")
                and result.thread
                and result.thread.run_id
            ):
                return
            detail = result.error.detail if result.error else ""
            _pause(
                state,
                f"{job.key} requires T3 reconciliation after {result.state}. {detail}".rstrip(),
            )
            return
        if result.state != "completed":
            reason = result.error.detail if result.error else result.state
            _fail(state, f"Execution failed for {job.key}. {reason}")
            return
        if (
            state.request.backend == "t3"
            and result.thread
            and result.thread.run_id
            and self.journal.response(state.run_id, job.key) is None
        ):
            self._capture_response(
                state, job, result.thread.thread_id, result.thread.run_id
            )

        try:
            output = self._validate_output(state, job, result.output)
            if isinstance(output, ExecutionPlan):
                if output.mode in ("escalate", "clarify"):
                    state.advice = output
                else:
                    state.plan = output
            elif output.approval_reason:
                _pause(
                    state,
                    f"{job.key} completed but reported an unplanned action. {output.approval_reason}",
                )
                return
            elif isinstance(output, ReviewResult):
                state.reviews.append(output)
                if not output.passed:
                    state.verification.append(review_failure(output))
                    if len(state.reviews) >= state.request.limits.reviews:
                        _fail(state, "Independent review reported unresolved findings.")
                        return
            else:
                if job.kind == "correction":
                    state.corrections.append(output)
                    state.verification = []
                else:
                    state.workers[job.key] = output
        except (ValidationError, ValueError) as exc:
            detail = (
                exc.errors(include_input=False)[0]["msg"]
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            _fail(state, f"Invalid structured output for {job.key}. {detail}")
            return
        self.progress(f"{_progress_stage(job.key)} · Completed")
        state.job = None
        state.phase = "route"

    def verify(self, state: WorkflowState) -> None:
        self.progress(
            f"Verification · Checking worker evidence and {len(state.request.checks)} local checks"
        )
        reports = (
            {"correction": state.corrections[-1]}
            if state.corrections
            else state.workers
        )
        state.verification = [
            VerificationResult(
                check=f"{key}: {criterion.criterion}",
                source="worker",
                passed=criterion.passed,
                detail=criterion.evidence,
            )
            for key, report in reports.items()
            for criterion in report.criteria
        ]
        state.verification.extend(
            verify_local(state.request.project, check) for check in state.request.checks
        )
        state.phase = "route"

    def reconcile(self, state: WorkflowState) -> None:
        job = state.job
        assert job is not None
        # A crash can leave LangGraph one checkpoint behind the durable receipt.
        state.dispatches = self.journal.records(state.run_id)
        record = state.dispatches[job.key]
        if record.result and record.result.state in ("completed", "failed"):
            state.recovery_thread_id = state.recovery_output = None
            state.phase = "collect"
            return
        known = record.result.thread if record.result else None
        if (
            record.result
            and record.result.error
            and record.result.error.kind == "selection_mismatch"
        ):
            _pause(state, record.result.error.detail)
            return
        thread_id = known.thread_id if known is not None else state.recovery_thread_id
        if thread_id is None:
            _pause(
                state,
                f"A dispatch intent has no thread ID. Look for T3 thread title '{record.title}' before resuming.",
            )
            return
        expected_project = record.expected_project_id or (
            known.project_id if known else None
        )
        if state.request.backend == "t3" and not expected_project:
            _pause(
                state,
                "The original T3 project identity is unavailable. Check the original thread manually. No task was resubmitted.",
            )
            return
        observe = (
            state.trust_mode == "trusted"
            and state.request.backend == "t3"
            and known
            and known.run_id
            and record.result.state in ("submitted", "needs_input")
            and state.recovery_output is None
        )
        self.progress(f"{_progress_stage(job.key)} · Checking run status")
        waiting = False
        deadline = time.monotonic() + state.approval_wait_seconds
        while True:
            if self.journal.cancelled(state.run_id):
                state.status, state.reason = (
                    "cancelled",
                    "Workflow cancellation requested.",
                )
                return
            try:
                details = self.services.t3.show(thread_id, messages=0)
            except AdapterError as exc:
                _pause(state, f"T3 reconciliation failed. {exc.error.detail}")
                return
            thread = details.thread
            run_id = thread.latest_run_id
            if (
                thread.thread_id != thread_id
                or thread.title != record.title
                or not run_id
                or thread.provider_instance_id != record.selection.provider_instance_id
                or thread.model != record.selection.model
                or (
                    expected_project is not None
                    and thread.project_id != expected_project
                )
                or (
                    known and known.project_id and known.project_id != thread.project_id
                )
                or (thread.active_run_id is not None and thread.active_run_id != run_id)
                or (known and known.run_id and known.run_id != run_id)
                or (
                    (known is None or known.run_id is None)
                    and (thread.model_extra or {}).get("runCount") != 1
                )
            ):
                _pause(
                    state,
                    "The T3 thread does not identify the intended run uniquely. No task was resubmitted.",
                )
                return
            if observe and thread.needs_human and not waiting:
                self.progress(
                    f"{_progress_stage(job.key)} · Waiting for your response in T3"
                )
            waiting = thread.needs_human
            remaining = deadline - time.monotonic() if observe else None
            if observe and state.approval_wait_seconds and remaining < 0:
                _pause(state, "T3 wait timed out. Resume to check the original run.")
                return
            if not observe or thread.status not in {
                "preparing",
                "queued",
                "starting",
                "running",
                "waiting",
            }:
                break
            if remaining <= 0:
                _pause(state, "T3 wait timed out. Resume to check the original run.")
                return
            time.sleep(min(5, remaining))
        identity = ThreadIdentity(
            thread_id=thread_id, project_id=thread.project_id, run_id=run_id
        )
        # Pin a uniquely identified run even if a later read times out.
        if known is None or known.run_id is None:
            record.result = ExecutionResult(state="ambiguous", thread=identity)
            self.journal.save_receipt(state.run_id, job.key, record)
        state.recovery_thread_id = None
        raw = state.recovery_output
        state.recovery_output = None
        if (
            thread.status == "completed"
            and not thread.needs_human
            and not thread.active_run_id
        ):
            try:
                if raw is None:
                    if state.request.backend != "t3":
                        _pause(
                            state,
                            "Supply the original structured job result to resume.",
                        )
                        return
                    self.progress(f"{_progress_stage(job.key)} · Retrieving result")
                    raw = self.services.t3.read_run_output(thread_id, run_id)
                self._validate_output(state, job, raw)
            except AdapterError as exc:
                if exc.error.kind in ("timeout", "missing_output"):
                    self._capture_response(
                        state, job, identity.thread_id, identity.run_id
                    )
                reason = f"T3 result recovery failed. {exc.error.detail}"
                if exc.error.kind == "missing_output":
                    reason += " Supply the original structured job result with --result FILE or resume to check again."
                _pause(state, reason)
                return
            except ValueError:
                self._capture_response(state, job, identity.thread_id, identity.run_id)
                _pause(
                    state,
                    "The recovery output does not match the job schema or task requirements.",
                )
                return
            record.recovered = True
            record.result = ExecutionResult(
                state="completed",
                thread=identity,
                status="completed",
                output=raw,
            )
            state.phase = "collect"
        elif thread.status in _FAILED_RUNS:
            record.result = ExecutionResult(
                state="failed", thread=identity, status=thread.status
            )
            state.phase = "collect"
        else:
            if thread.needs_human:
                _pause(
                    state,
                    "T3 is waiting for human intervention on the original thread.",
                )
            else:
                _pause(
                    state,
                    f"T3 reports the original run as {thread.status}. Resume to check it again.",
                )
            return
        self.journal.save_receipt(state.run_id, job.key, record)
        if record.result and record.result.state == "completed" and identity.run_id:
            self._capture_response(state, job, identity.thread_id, identity.run_id)
