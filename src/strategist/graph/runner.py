"""Start, inspect, and resume workflow checkpoints in the local state directory."""

import re
from pathlib import Path
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langsmith import tracing_context
from pydantic import JsonValue

from strategist.graph.models import (
    ExecutionPlan,
    TrustMode,
    WorkflowRequest,
    WorkflowState,
)
from strategist.graph.storage import DispatchJournal, run_lock
from strategist.graph.workflow import WorkflowServices, blocked_result, build_graph
from strategist.paths import STATE_DIR
from strategist.routing.registry import Overrides

# Preserve the Milestone 3 database filename and checkpoint channel.
DEFAULT_DATABASE = STATE_DIR / "orchestration.sqlite"


def _config(run_id: str, request: WorkflowRequest | None = None) -> dict:
    if re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
        raise ValueError("Invalid workflow run ID.")
    config = {"configurable": {"thread_id": run_id}}
    if request is not None:
        config["recursion_limit"] = 16 + 8 * (
            request.limits.dispatches + request.limits.workers
        )
    return config


def _read(saver: SqliteSaver, run_id: str, database: Path) -> WorkflowState:
    checkpoint = saver.get_tuple(_config(run_id))
    if checkpoint is None:
        raise ValueError(f"Workflow {run_id} was not found.")
    state = checkpoint.checkpoint["channel_values"].get("workflow")
    if state is None:
        raise ValueError(f"Workflow {run_id} has no saved state.")
    result = WorkflowState.model_validate(state)
    journal = DispatchJournal(database)
    result.dispatches = journal.records(run_id)
    if journal.cancelled(run_id) and result.status in ("running", "paused"):
        result.status, result.reason = (
            "cancelled",
            "Workflow cancellation requested. No new dispatch may start.",
        )
    return result


class WorkflowRunner:
    def __init__(
        self, services: WorkflowServices, database: Path = DEFAULT_DATABASE
    ) -> None:
        self.services = services
        self.database = database.resolve()

    def start(
        self,
        request: WorkflowRequest,
        *,
        dry_run: bool = True,
        plan: ExecutionPlan | None = None,
        trust_mode: TrustMode = "strict",
        unattended: bool = True,
        wait: int | None = None,
        overrides: Overrides | None = None,
    ) -> WorkflowState:
        if not dry_run and plan is not None:
            raise ValueError("A supplied plan is available for dry-run previews only.")
        project = Path(request.project)
        if project.is_dir():
            request = request.model_copy(update={"project": str(project.resolve())})
        config = self.services.registry()
        policy = config.policy
        level = (
            request.difficulty
            if request.difficulty is not None
            else policy.default_difficulty
        )
        request = request.model_copy(update={"difficulty": level})
        window = (
            policy.unattended_wait_seconds
            if unattended
            else policy.interactive_wait_seconds
        )
        state = WorkflowState(
            difficulty=level,
            preset=config.preset(level),
            unattended=unattended,
            overrides=overrides or Overrides(),
            approval_wait_seconds=window if wait is None else wait,
            run_id=uuid4().hex,
            request=request,
            dry_run=dry_run,
            plan=plan,
            trust_mode=trust_mode,
        )
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with (
            run_lock(self.database, state.run_id),
            SqliteSaver.from_conn_string(str(self.database)) as saver,
        ):
            return self._invoke(saver, state)

    def _invoke(
        self, saver: SqliteSaver, state: WorkflowState, *, replay: bool = False
    ) -> WorkflowState:
        saver.setup()
        saver.conn.execute("PRAGMA synchronous=FULL")
        graph = build_graph(saver, self.database, self.services)
        values = None if replay else {"workflow": state.model_dump(mode="json")}
        with tracing_context(enabled=False):
            result = graph.invoke(
                values, _config(state.run_id, state.request), durability="sync"
            )
        return WorkflowState.model_validate(result["workflow"])

    def resume(
        self,
        run_id: str,
        *,
        live: bool = False,
        approve: str | None = None,
        answer: str | None = None,
        recovery_thread_id: str | None = None,
        recovery_output: JsonValue = None,
        project: str | None = None,
    ) -> WorkflowState:
        _config(run_id)
        if not self.database.is_file():
            raise ValueError(f"Workflow {run_id} was not found.")
        with (
            run_lock(self.database, run_id),
            SqliteSaver.from_conn_string(str(self.database)) as saver,
        ):
            state = _read(saver, run_id, self.database)
            if state.status not in ("running", "paused"):
                raise ValueError(f"Workflow {run_id} is already {state.status}.")
            if not state.dry_run and not live:
                raise ValueError(
                    "Resuming a live workflow requires an explicit --live request."
                )
            if state.status == "running":
                if (
                    approve is not None
                    or answer is not None
                    or recovery_thread_id is not None
                    or recovery_output is not None
                    or project is not None
                ):
                    raise ValueError(
                        "Resume the interrupted checkpoint before supplying approval or recovery data."
                    )
                return self._invoke(saver, state, replay=True)
            if answer is not None:
                if (
                    not answer.strip()
                    or state.phase != "route"
                    or not state.advice
                    or state.advice.mode != "clarify"
                    or state.answer is not None
                    or state.approval_id
                    or state.plan is not None
                    or approve is not None
                ):
                    raise ValueError(
                        "Provide a nonempty answer only for a pending planner question."
                    )
                state.answer = answer.strip()
            if approve is not None and state.approval_id != approve:
                raise ValueError(
                    "The supplied approval does not match the pending workflow stage."
                )
            if state.approval_id is not None and approve is None:
                return state
            if blocked_result(state):
                if (
                    project is not None
                    or recovery_thread_id is not None
                    or recovery_output is not None
                ):
                    raise ValueError(
                        "A completed blocked result cannot be replaced by reconciliation or a project change."
                    )
                return state
            if project is not None:
                if state.dispatches:
                    raise ValueError(
                        "An existing dispatch binds this run to its original project."
                    )
                if not Path(project).is_dir():
                    raise ValueError(
                        "The replacement project must be an existing directory."
                    )
                if state.approved_jobs or approve:
                    raise ValueError(
                        "A project change requires a new run once stage approval has been given."
                    )
                state.request.project = str(Path(project).resolve())
            if approve is not None:
                state.approved_jobs.append(approve)
                state.approval_id = None
            if recovery_thread_id is not None or recovery_output is not None:
                if state.phase != "reconcile":
                    raise ValueError(
                        "Recovery data applies only to a workflow paused for T3 reconciliation."
                    )
                record = state.dispatches[state.job.key] if state.job else None
                identity = record.result.thread if record and record.result else None
                if identity is not None and recovery_thread_id not in (
                    None,
                    identity.thread_id,
                ):
                    raise ValueError(
                        "The supplied thread ID differs from the saved dispatch receipt."
                    )
                state.recovery_thread_id = recovery_thread_id
                state.recovery_output = recovery_output
            state.status, state.reason = "running", None
            return self._invoke(saver, state)

    def approve(self, run_id: str, stage: str | None = None) -> WorkflowState:
        _config(run_id)
        if not self.database.is_file():
            raise ValueError(f"Workflow {run_id} was not found.")
        with (
            run_lock(self.database, run_id),
            SqliteSaver.from_conn_string(str(self.database)) as saver,
        ):
            state = _read(saver, run_id, self.database)
            if (
                state.status != "paused"
                or not state.approval_id
                or (state.approval_id.startswith("difficulty:") and not stage)
                or stage not in (None, state.approval_id)
            ):
                raise ValueError("The run has no matching pending stage approval.")
            state.approved_jobs.append(state.approval_id)
            state.reason = (
                f"Approved {state.approval_id}. Resume explicitly to continue."
            )
            state.approval_id = None
            return self._invoke(saver, state)


from strategist.schemas import AgentResponse


def run_responses(
    run_id: str, database: Path = DEFAULT_DATABASE
) -> dict[str, AgentResponse]:
    _config(run_id)
    if not database.is_file():
        return {}
    return DispatchJournal(database).responses(run_id)


def run_status(run_id: str, database: Path = DEFAULT_DATABASE) -> WorkflowState:
    if not database.is_file():
        raise ValueError(f"Workflow {run_id} was not found.")
    with SqliteSaver.from_conn_string(str(database)) as saver:
        return _read(saver, run_id, database)


def list_runs(database: Path = DEFAULT_DATABASE) -> list[WorkflowState]:
    if not database.is_file():
        return []
    with SqliteSaver.from_conn_string(str(database)) as saver:
        ids = dict.fromkeys(
            item.config["configurable"]["thread_id"]
            for item in saver.list(None)
            if "workflow" in item.checkpoint["channel_values"]
        )
        return [_read(saver, run_id, database) for run_id in ids]


def cancel_run(run_id: str, database: Path = DEFAULT_DATABASE) -> dict:
    before = run_status(run_id, database)
    if before.status in ("running", "paused"):
        DispatchJournal(database).cancel(run_id)
    state = run_status(run_id, database)
    last = next(reversed(state.dispatches.values()), None)
    receipt = last.result if last else None
    terminal = receipt is not None and receipt.status in {
        "completed",
        "failed",
        "interrupted",
        "cancelled",
        "rolled_back",
    }
    return {
        "run_id": run_id,
        "status": state.status,
        "new_dispatches_blocked": state.status
        in ("cancelled", "completed", "failed", "dry_run"),
        "provider_cancellation_requested": False,
        "provider_termination": "confirmed_terminal"
        if terminal
        else "unknown"
        if last
        else "no_dispatch_recorded",
        "thread": receipt.thread.model_dump(mode="json")
        if receipt and receipt.thread
        else None,
    }
