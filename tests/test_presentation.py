"""Offline presentation fixtures. No provider, graph or journal access."""

from io import StringIO

import pytest
import test_workflow as wf
from rich.console import Console

from strategist import output
from strategist.graph.models import (
    DispatchRecord,
    ReviewResult,
    WorkerResult,
    WorkflowState,
)
from strategist.schemas import (
    AgentResponse,
    ExecutionResult,
    ModelOption,
    ProviderSelection,
)


def record(model, effort="high", runtime="auto"):
    return DispatchRecord(
        title="Example",
        selection=ProviderSelection(
            instanceId="example",
            model=model,
            options=[ModelOption(id="reasoningEffort", value=effort)],
        ),
        runtime_mode=runtime,
        result=ExecutionResult(state="completed"),
    )


def sample():
    state = WorkflowState(
        run_id="a" * 32,
        request=wf.direct(),
        dry_run=False,
        status="completed",
        difficulty=3,
    )
    state.request.project = "csv-demo"
    state.dispatches = {
        "planner": record("gpt-6.2-sol"),
        "worker:parser": record("opencode-go/glm-5.4", "high", "full-access"),
        "worker:tests": record("gemini-4-hydrogen", "medium"),
        "reviewer": record("gpt-6.1-sol", "medium"),
    }
    answers = [
        "Split the change into parser and regression coverage.",
        "Empty CSV imports now return **zero rows**.",
        "Added regression tests for empty and header-only files.",
        "Both cases are covered. I found no blocking issues.",
    ]
    saved = {
        k: AgentResponse(status="available", text=t, char_count=len(t))
        for k, t in zip(state.dispatches, answers)
    }
    state.workers = {
        k: WorkerResult.model_validate(wf.evidence(k, detail=saved[k].text))
        for k in state.dispatches
        if k.startswith("worker:")
    }
    state.reviews = [ReviewResult(summary=answers[-1], passed=True, findings=[])]
    return state, saved


def test_allocation_and_modes():
    state, saved = sample()
    before = output.machine(state, responses=saved)
    text = output.summary(state, responses=saved)
    assert "4 dispatches" in text and "Workers   2" in text
    assert (
        text.index("GPT-6.2 Sol (High)")
        < text.index("Empty CSV")
        < text.index("Verification")
    )
    assert "Full Access" in text and "example" not in text
    assert text.endswith("strat report " + state.run_id)
    verbose = output.summary(state, responses=saved, verbose=True)
    assert "example / opencode-go/glm-5.4" in verbose and "planner" in verbose
    quiet = output.summary(state, responses=saved, quiet=True)
    assert "Empty CSV" in quiet and "Full Access" in quiet
    assert all(
        x not in quiet for x in ("dispatches", "Verification", "strat report", "GPT-")
    )
    status = output.summary(state, responses=saved, include_responses=False)
    assert (
        "Empty CSV" not in status and "Verification" in status and "Workers" in status
    )
    assert before == output.machine(state, responses=saved)


def test_grouping_followup_and_corrections():
    state, saved = sample()
    state.dispatches.update(
        {
            "planner:2": record("gpt-6.2-sol"),
            "worker:more": record("gemini-4-hydrogen", "medium"),
            "worker:docs": record("gemini-4-hydrogen", "high"),
            "correction:1": record("gpt-6.1-sol"),
        }
    )
    text = output.summary(state, responses=saved, width=120)
    assert (
        "8 dispatches" in text and "Planner      2" in text and "Workers      4" in text
    )
    assert (
        "2× Gemini 4 Hydrogen (Medium)" in text and "Gemini 4 Hydrogen (High)" in text
    )
    assert "Corrections" in text


def test_admission_and_unconfirmed():
    state = WorkflowState(
        run_id="a" * 32,
        request=wf.direct(),
        dry_run=False,
        status="failed",
        reason="Quota exhausted",
    )
    state.overrides.model = "gpt-6.2-sol"
    text = output.summary(state, width=48)
    assert "0 dispatches" in text and "Requested" in text and "Verification" not in text
    state.status = "paused"
    state.dispatches["worker:direct"] = record("other").model_copy(
        update={"result": None}
    )
    text = output.summary(state)
    assert "Unconfirmed" in text and "Workers" not in text and "0 dispatches" in text
    assert f"strat resume {state.run_id} --live" in text


@pytest.mark.parametrize("live", [True, False])
def test_progress_cleanup_and_polling(live):
    stream = StringIO()
    with pytest.raises(KeyboardInterrupt), output.StageProgress(stream) as progress:
        progress.live = live
        progress.console = Console(
            file=stream,
            force_terminal=live,
            legacy_windows=False,
            width=100,
            color_system="standard" if live else None,
        )
        for event in (
            "Checking quota",
            "Selected candidate",
            "Dispatching slug (high, full-access)",
            "Checking run status",
            "Checking run status",
            "Retrieving result",
        ):
            progress("Worker · " + event)
        raise KeyboardInterrupt
    text = stream.getvalue()
    assert (
        "full-access" in text and "candidate" not in text and "Checking run" not in text
    )
    assert text.endswith("\n") and ("\x1b" in text) == live
