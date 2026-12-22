"""Exercise the actual transient Rich display without sleeping or calling providers."""

from io import StringIO

import pytest
import test_presentation as fixtures
import test_workflow as wf
from rich.console import Console
from rich.text import Text

from strategist import cli, output
from strategist.graph.models import WorkflowState


def resumed():
    state = WorkflowState(
        run_id="a" * 32,
        request=wf.delegated(),
        dry_run=False,
        status="paused",
        plan=wf.make_plan(review=True),
        dispatches={"planner": fixtures.record("gpt-6.2-sol")},
    )
    return state


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    clock = [100.0]

    def create(state=None):
        stream = StringIO()
        p = output.StageProgress(stream, recorded=state)
        p.console = Console(
            file=stream,
            force_terminal=True,
            force_interactive=True,
            legacy_windows=False,
            width=80,
            height=24,
            get_time=lambda: clock[0],
        )
        p.live = True
        return p

    return create, clock


def snapshot(p, width=80):
    stream = StringIO()
    Console(file=stream, width=width, height=24, get_time=p.console.get_time).print(
        p.display.renderable
    )
    return stream.getvalue()


def test_plan_resume_corrections_and_finalization(live):
    create, clock = live
    state = resumed()
    original = state.model_dump()
    with create(state) as p:
        p("Worker (item-1) · Checking quota and availability")
        assert "1/4 stages · 25%" in snapshot(p)
        p("Worker (item-1) · Dispatching opencode-go/glm-5.4 (high, full-access)")
        clock[0] += 84
        text = snapshot(p)
        assert "01:24" in text and "GLM-5.4" in text and "full-access" in text
        assert "Reviewer  Pending" in text and "Correction" not in text
        p("Worker (item-1) · Completed")
        p("Worker (item-2) · Dispatching gemini-4-hydrogen (medium, auto)")
        assert "2/4 stages · 50%" in snapshot(p)
        p("Worker (item-2) · Completed")
        p("Verification · Checking worker evidence and 2 local checks")
        assert "3/4 stages" in snapshot(p)
        p("Correction 1 · Checking quota and availability")
        assert "3/5 stages" in snapshot(p)
        p("Correction 1 · Completed")
        p("Reviewer · Dispatching gpt-6.1-sol (medium, auto)")
        assert "4/5 stages" in snapshot(p)
        p("Reviewer · Completed")
        assert "%" not in snapshot(p)
    assert p.display is None and state.model_dump() == original
    assert "100%" not in p.console.file.getvalue()


@pytest.mark.parametrize("stage", ["Planner", "Worker"])
def test_unknown_plan_and_direct(live, stage):
    create, clock = live
    with create() as p:
        p("Strategist · Example · Difficulty 3")
        p(stage + " · Dispatching gpt-6.2-sol (high, auto)")
        before = snapshot(p)
        clock[0] += 1.25
        after = snapshot(p)
        assert "00:01" in after and "%" not in after
        assert before.splitlines()[-1][0] != after.splitlines()[-1][0]
        for width in (20, 38, 80):
            lines = snapshot(p, width).splitlines()
            assert all(len(line) <= width for line in lines)
            assert stage in " ".join(lines)


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_wait_reconciliation_and_cleanup(live, error):
    create, _ = live
    with pytest.raises(error), create(resumed()) as p:
        p("Worker (item-1) · Checking run status")
        assert "Checking existing run" in snapshot(p)
        p("Worker (item-1) · Waiting for your response in T3")
        waiting = snapshot(p)
        assert "Waiting for your response in T3" in waiting and "1/4 stages" in waiting
        p("Worker (item-1) · Checking run status")
        assert snapshot(p) == waiting
        p("Worker (item-1) · Retrieving result")
        assert "Retrieving result" in snapshot(p)
        raise error()
    raw = p.console.file.getvalue()
    assert p.display is None and "\x1b[?25l" in raw and "\x1b[?25h" in raw
    assert "\x1b[?1049h" not in raw


@pytest.mark.parametrize(
    "flag,tty", [("--quiet", True), ("--json", True), ("", False), ("--verbose", True)]
)
def test_cli_no_animation(flag, tty, monkeypatch, capsys):
    state, saved = fixtures.sample()

    def no_live(*args, **kwargs):
        pytest.fail("Live display must remain disabled")

    monkeypatch.setattr(output, "Live", no_live)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: tty)
    monkeypatch.setattr(cli.sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(cli, "run_status", lambda *_: state)
    monkeypatch.setattr(cli, "run_responses", lambda *_: saved)

    def resume(runner, *args, **kwargs):
        runner.services.progress("Planner · Checking quota")
        return state

    monkeypatch.setattr(cli.WorkflowRunner, "resume", resume)
    assert cli.main(["resume", state.run_id, "--live"] + ([flag] if flag else [])) == 0
    captured = capsys.readouterr()
    if flag == "--verbose":
        assert "Checking quota" in captured.err
    else:
        assert not captured.err
    if flag in ("--quiet", "--verbose"):
        assert "Empty CSV imports" in captured.out
    else:
        assert '"dispatches"' in captured.out


def test_paused_result_takes_over(live):
    create, _ = live
    state = resumed()
    state.approval_id = "worker:item-1"
    state.reason = "Review the proposed change."
    with create(state) as p:
        p("Worker (item-1) · Checking quota and availability")
    assert p.display is None
    text = Text.from_ansi(output.summary(state, color=True)).plain
    assert "PAUSED" in text and f"strat approve {state.run_id}" in text
