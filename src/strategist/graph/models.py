"""Structured workflow inputs, agent outputs, and checkpoint state."""

from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

from strategist.routing.registry import (
    Difficulty,
    DifficultyPreset,
    JobKind,
    ModelIdentity,
    Overrides,
)
from strategist.routing.router import Admission, RoutingDecision
from strategist.schemas import (
    Argument,
    ExecutionResult,
    ProviderSelection,
    TaskComplexity,
    TaskRisk,
    TaskSpec,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
STEP_ID_MAX = 64
# T3 drops regex patterns. Keep length bounds as separate JSON Schema keywords.
StepID = Annotated[
    str,
    StringConstraints(
        min_length=1, max_length=STEP_ID_MAX, pattern=r"^[a-zA-Z0-9_-]+$"
    ),
]
Phase = Literal["assess", "route", "dispatch", "collect", "verify", "reconcile"]
TrustMode = Literal["trusted", "strict"]


class WorkflowModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Limits(WorkflowModel):
    workers: int = Field(default=4, ge=1)
    reviews: int = Field(default=1, ge=0)
    corrections: int = Field(default=1, ge=0)
    dispatches: int = Field(default=8, ge=1)


class Assessment(WorkflowModel):
    category: Text
    complexity: TaskComplexity
    risk: TaskRisk
    required_capabilities: list[Argument]
    independent_review: bool


class WorkItem(WorkflowModel):
    recommendation: ModelIdentity | Literal["planner"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    id: StepID
    instruction: Text
    assessment: Assessment
    depends_on: list[StepID] = Field(json_schema_extra={"uniqueItems": True})
    acceptance_criteria: list[Text] = Field(
        min_length=1, json_schema_extra={"uniqueItems": True}
    )
    approval_reason: Text | None = None

    @model_validator(mode="after")
    def unique_requirements(self) -> Self:
        if len(set(self.acceptance_criteria)) != len(self.acceptance_criteria):
            raise ValueError("A worker's acceptance criteria must be unique.")
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError("A worker's dependencies must be unique.")
        return self


class ExecutionPlan(WorkflowModel):
    assessment: Assessment
    mode: Literal["direct", "delegated", "clarify", "escalate"]
    recommended_difficulty: Difficulty | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    rationale: Text
    workers: list[WorkItem]
    approval_reason: Text | None = None

    @model_validator(mode="after")
    def valid_dependencies(self) -> Self:
        if (self.mode == "escalate") != (self.recommended_difficulty is not None):
            raise ValueError(
                "Escalation requires recommended_difficulty. Omit it or use null for all other modes."
            )
        if self.mode in ("clarify", "escalate"):
            if self.workers:
                raise ValueError(
                    "A planning question or escalation cannot authorize work."
                )
            return self
        if not self.workers:
            raise ValueError("An execution plan requires workers.")
        if self.mode != "direct" and any(
            w.recommendation == "planner" for w in self.workers
        ):
            raise ValueError("Planner reuse requires one direct worker.")
        if (self.mode == "direct") != (len(self.workers) == 1):
            raise ValueError(
                "A direct plan needs one worker and a delegated plan needs at least two."
            )
        ids = {item.id for item in self.workers}
        if len(ids) != len(self.workers):
            raise ValueError("Worker IDs must be unique.")
        if any(set(item.depends_on) - ids for item in self.workers):
            raise ValueError("Worker dependencies must name workers in this plan.")
        self.ordered_workers()
        return self

    def ordered_workers(self) -> list[WorkItem]:
        pending = list(self.workers)
        ordered = []
        resolved = set()
        while pending:
            item = next(
                (worker for worker in pending if set(worker.depends_on) <= resolved),
                None,
            )
            if item is None:
                raise ValueError("Worker dependencies contain a cycle.")
            pending.remove(item)
            ordered.append(item)
            resolved.add(item.id)
        return ordered


class LocalCheck(WorkflowModel):
    kind: Literal["git_diff_check", "path_exists", "text_contains"]
    path: Text | None = None
    text: str | None = None

    @model_validator(mode="after")
    def valid_parameters(self) -> Self:
        if self.kind == "git_diff_check" and (
            self.path is not None or self.text is not None
        ):
            raise ValueError(
                "git_diff_check uses the target project and takes no path or text."
            )
        if self.kind == "path_exists" and (self.path is None or self.text is not None):
            raise ValueError("path_exists requires a path only.")
        if self.kind == "text_contains" and (self.path is None or not self.text):
            raise ValueError("text_contains requires both a path and nonempty text.")
        return self


class WorkflowRequest(WorkflowModel):
    difficulty: Difficulty | None = None
    task: Text
    project: Argument
    mode: Literal["auto", "direct", "delegated"] = "direct"
    natural_language: bool = False
    backend: Literal["t3", "codex"] = "t3"
    spec: TaskSpec | None = None
    acceptance_criteria: list[Text] = Field(default_factory=list)
    checks: list[LocalCheck] = Field(default_factory=list)
    approval_reason: Text | None = None
    limits: Limits = Field(default_factory=Limits)

    @field_validator("project")
    @classmethod
    def nonblank_project(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("The target project must contain non-whitespace text.")
        return value

    @model_validator(mode="after")
    def direct_requires_specification(self) -> Self:
        if (
            self.mode == "direct"
            and not self.natural_language
            and (self.spec is None or not self.acceptance_criteria)
        ):
            raise ValueError(
                "Direct mode requires a task spec and acceptance criteria."
            )
        if len(set(self.acceptance_criteria)) != len(self.acceptance_criteria):
            raise ValueError("Acceptance criteria must be unique.")
        return self


class CriterionResult(WorkflowModel):
    criterion: Text
    passed: bool
    evidence: Text


class WorkerResult(WorkflowModel):
    summary: Text
    criteria: list[CriterionResult]
    approval_reason: Text | None = None


class ReviewResult(WorkflowModel):
    passed: bool
    summary: Text
    findings: list[Text]
    approval_reason: Text | None = None


class VerificationResult(WorkflowModel):
    check: Text
    source: Literal["worker", "local", "reviewer"]
    passed: bool
    detail: Text


class Job(WorkflowModel):
    key: str
    kind: JobKind
    spec: TaskSpec
    criteria: list[str] = Field(default_factory=list)
    approval_reason: str | None = None


class DispatchRecord(WorkflowModel):
    expected_project_id: Argument | None = None
    recovered: bool | None = None
    runtime_mode: Literal["auto", "full-access"] | None = None
    title: str
    selection: ProviderSelection
    result: ExecutionResult | None = None


class CandidateCheck(WorkflowModel):
    selection: ProviderSelection
    admission: Admission


class WorkflowState(WorkflowModel):
    # Older checkpoints have neither difficulty nor a preset. Never retrofit them.
    difficulty: Difficulty | None = None
    preset: DifficultyPreset | None = None
    advice: ExecutionPlan | None = None
    answer: Text | None = None
    run_id: str
    request: WorkflowRequest
    dry_run: bool
    # Checkpoints without a recorded choice predate trusted execution.
    trust_mode: TrustMode = "strict"
    unattended: bool = True
    approval_wait_seconds: int = Field(default=28800, ge=0, le=86400)
    overrides: Overrides = Field(default_factory=Overrides)
    status: Literal[
        "running", "paused", "failed", "completed", "dry_run", "cancelled"
    ] = "running"
    phase: Phase = "assess"
    plan: ExecutionPlan | None = None
    job: Job | None = None
    routes: dict[str, RoutingDecision] = Field(default_factory=dict)
    admissions: dict[str, list[CandidateCheck]] = Field(default_factory=dict)
    dispatches: dict[str, DispatchRecord] = Field(default_factory=dict)
    workers: dict[str, WorkerResult] = Field(default_factory=dict)
    corrections: list[WorkerResult] = Field(default_factory=list)
    reviews: list[ReviewResult] = Field(default_factory=list)
    verification: list[VerificationResult] = Field(default_factory=list)
    summary: str | None = None
    reason: str | None = None
    approval_id: str | None = None
    approved_jobs: list[str] = Field(default_factory=list)
    recovery_thread_id: str | None = None
    recovery_output: JsonValue = None
