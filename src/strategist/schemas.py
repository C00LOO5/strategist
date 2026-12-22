"""Request and result contracts for the local orchestration adapters."""

from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

NonEmpty = Annotated[str, StringConstraints(min_length=1)]
Argument = Annotated[str, StringConstraints(min_length=1, pattern=r"^[^\x00]+$")]


class _WireModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="allow", validate_by_name=True)


class ModelOption(_WireModel):
    id: Argument
    value: str | bool

    @field_validator("id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        if not value.strip() or value != value.strip() or "=" in value:
            raise ValueError("An option ID must be nonempty and contain no '='.")
        return value


class ProviderSelection(_WireModel):
    provider_instance_id: Argument = Field(alias="instanceId")
    model: Argument
    options: list[ModelOption] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_options(self) -> Self:
        if len({option.id for option in self.options}) != len(self.options):
            raise ValueError("Model option IDs must be unique.")
        return self


RoutingProvider = Literal[
    "codex", "antigravity", "opencode_go", "opencode_free", "ollama"
]
TaskComplexity = Literal["simple", "moderate", "complex"]
TaskRisk = Literal["low", "medium", "high"]


class TaskSpec(BaseModel):
    """The information a planner must provide to the deterministic router."""

    model_config = ConfigDict(strict=True, extra="forbid")

    category: Argument
    complexity: TaskComplexity = "moderate"
    risk: TaskRisk = "low"
    required_capabilities: list[Argument] = Field(default_factory=list)
    context_tokens: int | None = Field(default=None, gt=0)
    preferred_provider: RoutingProvider | None = None
    preferred_model: Argument | None = None
    required_options: list[ModelOption] = Field(default_factory=list)
    essential: bool = False
    independent_review: bool = False

    @model_validator(mode="after")
    def unique_options(self) -> Self:
        if len({option.id for option in self.required_options}) != len(
            self.required_options
        ):
            raise ValueError("Required option IDs must be unique.")
        return self


class AgentExecutionRequest(BaseModel):
    """Use a schema file to request structured output and wait to retrieve it."""

    model_config = ConfigDict(extra="forbid")

    message: Argument
    wait: bool = False
    output_schema_path: Path | None = None

    @field_validator("message")
    @classmethod
    def nonblank_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("The message must contain non-whitespace text.")
        return value


class ThreadStartRequest(AgentExecutionRequest):
    project: Argument
    selection: ProviderSelection
    title: Argument | None = None
    worktree: Argument | None = None
    branch: Argument | None = None

    @model_validator(mode="after")
    def branch_needs_worktree(self) -> Self:
        if self.branch is not None and self.worktree is None:
            raise ValueError("A branch name requires a worktree base ref.")
        return self


RunStatus = Literal[
    "preparing",
    "queued",
    "starting",
    "running",
    "waiting",
    "completed",
    "interrupted",
    "failed",
    "cancelled",
    "rolled_back",
]
Delivery = Literal["started", "queued", "steered", "restarted", "answered"]


class ThreadIdentity(_WireModel):
    thread_id: NonEmpty = Field(alias="threadId")
    project_id: NonEmpty | None = Field(default=None, alias="projectId")
    run_id: NonEmpty | None = Field(default=None, alias="runId")


class ThreadStatus(ThreadIdentity):
    title: str
    status: RunStatus | Literal["idle"]
    provider_instance_id: NonEmpty = Field(alias="providerInstanceId")
    model: NonEmpty
    latest_run_id: NonEmpty | None = Field(default=None, alias="latestRunId")
    active_run_id: NonEmpty | None = Field(default=None, alias="activeRunId")
    pending_request_count: int = Field(default=0, ge=0, alias="pendingRequestCount")
    waiting_for_input: bool = Field(default=False, alias="waitingForInput")
    branch: str | None = None
    worktree_path: str | None = Field(default=None, alias="worktreePath")

    @property
    def needs_human(self) -> bool:
        # A run can be waiting on background work, so use the request indicators.
        return self.waiting_for_input or self.pending_request_count > 0


class ThreadMessage(_WireModel):
    role: Literal["user", "assistant", "system"]
    run_id: NonEmpty | None = Field(alias="runId")
    text: str


class ThreadDetails(_WireModel):
    thread: ThreadStatus
    messages: list[ThreadMessage]
    error: str | None


class ProcessError(BaseModel):
    kind: Literal[
        "missing_executable",
        "spawn_failed",
        "timeout",
        "nonzero_exit",
        "schema_rejected",
        "invalid_json",
        "invalid_response",
        "selection_mismatch",
        "agent_run_failed",
        "missing_output",
        "authorization",
        "thread_not_found",
    ]
    detail: str
    exit_code: int | None = None


class AdapterError(RuntimeError):
    """The subprocess or its response could not be used."""

    def __init__(self, error: ProcessError) -> None:
        self.error = error
        super().__init__(error.detail)


class ExecutionResult(BaseModel):
    """An ambiguous submission may be active. Reconcile it before sending again."""

    state: Literal[
        "submitted", "completed", "failed", "needs_input", "ambiguous", "error"
    ]
    thread: ThreadIdentity | None = None
    status: RunStatus | None = None
    delivery: Delivery | None = None
    request_id: str | None = None
    reply: str | None = None
    output: JsonValue = None
    error: ProcessError | None = None


ResponseStatus = Literal[
    "available",
    "missing",
    "unavailable",
    "incomplete",
    "truncated",
    "error",
]


class AgentResponse(BaseModel):
    """Authentic user-facing final assistant message stored separately from output."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: ResponseStatus
    thread_id: str | None = None
    run_id: str | None = None
    item_id: str | None = None
    text: str | None = None
    char_count: int = Field(default=0, ge=0)
    truncated: bool = False
    message_count: int = Field(default=0, ge=0)
    captured_at: str | None = None
    reason: str | None = None


QuotaProvider = Literal["opencode_go", "codex", "antigravity"]
QuotaStatus = Literal["unknown", "available", "restricted", "exhausted"]
Percent = Annotated[float, Field(ge=0, le=100)]


class QuotaWindow(_WireModel):
    window: NonEmpty
    window_label: str
    status: QuotaStatus
    remaining_percent: Percent | None
    # The utility deliberately preserves provider reset strings it cannot parse.
    reset_at: str | None
    reset_at_passed: bool
    window_duration_mins: float | None = None
    bucket_id: JsonValue = None
    label: JsonValue = None
    provider_status: JsonValue = None
    last_observed_status: QuotaStatus | None = None
    last_observed_remaining_percent: Percent | None = None


class AllowancePool(_WireModel):
    """A provider-reported allowance, potentially shared by multiple models."""

    pool: NonEmpty
    label: NonEmpty
    status: QuotaStatus
    remaining_percent: Percent | None
    quota_windows: list[QuotaWindow]
    restrictions: list[str]
    provider_reported: dict[str, JsonValue] | None = None
    credits: dict[str, JsonValue] | None = None
    individual_limit: dict[str, JsonValue] | None = None
    stale: bool = False
    last_observed_status: QuotaStatus | None = None
    last_observed_remaining_percent: Percent | None = None


class QuotaProviderError(_WireModel):
    type: NonEmpty
    detail: str | None = None


class ProviderQuota(_WireModel):
    state: Literal["live", "cached", "stale", "unavailable"]
    fresh: bool
    stale: bool
    retrieved_at: AwareDatetime | None
    age_seconds: Annotated[int, Field(ge=0)] | None
    error: QuotaProviderError | None
    pools: list[AllowancePool]
    cache_write_failed: bool = False

    @model_validator(mode="after")
    def consistent_state(self) -> Self:
        if self.stale != (self.state == "stale"):
            raise ValueError("Provider state and stale flag disagree.")
        if self.fresh and self.state in ("stale", "unavailable"):
            raise ValueError("Stale or unavailable quota cannot be fresh.")
        if self.state == "unavailable" and self.pools:
            raise ValueError("Unavailable quota cannot contain allowance pools.")
        if self.stale:
            for pool in self.pools:
                for entry in (pool, *pool.quota_windows):
                    if entry.status != "unknown" or entry.remaining_percent is not None:
                        raise ValueError(
                            "Current quota must be unknown in a stale snapshot."
                        )
        return self


class QuotaSnapshot(_WireModel):
    schema_version: Literal["ai-quota/1"] = Field(alias="schema")
    generated_at: AwareDatetime
    providers: Annotated[dict[QuotaProvider, ProviderQuota], Field(min_length=1)]
    caveats: list[str]
