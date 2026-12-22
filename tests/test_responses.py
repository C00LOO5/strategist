"""Focused synthetic tests for authentic response retrieval, storage and rendering."""

import json
import sqlite3
from unittest.mock import Mock

import pytest
import test_workflow as wf

from strategist import cli, output
from strategist.adapters import t3_mcp
from strategist.adapters.t3 import T3Adapter
from strategist.graph.models import ExecutionPlan, WorkflowState
from strategist.graph.planning import direct_plan, job_prompt, worker_job
from strategist.graph.runner import run_responses
from strategist.graph.storage import DispatchJournal
from strategist.redaction import sanitize, terminal_safe
from strategist.schemas import AdapterError, AgentResponse, ProcessError

setup = wf.setup
THREAD = "mcp:launch:synthetic-thread"
RUN = "run:thread:synthetic-thread:ordinal:1"
OTHER_RUN = "run:thread:synthetic-thread:ordinal:2"


def _thread_payload(
    items,
    *,
    thread_id=THREAD,
    status="completed",
    latest_run=RUN,
    active_run=None,
    has_more=False,
    earlier=None,
    recent_runs=None,
):
    payload = {
        "thread": {
            "threadId": thread_id,
            "status": status,
            "latestRunId": latest_run,
            "activeRunId": active_run,
        },
        "items": items,
        "hasMore": has_more,
    }
    if earlier is not None:
        payload["earlierPosition"] = earlier
    if recent_runs is not None:
        payload["recentRuns"] = recent_runs
    return payload


def _msg(
    text,
    *,
    item_id="item-final",
    run_id=RUN,
    msg_type="assistant_message",
    status="completed",
    position=10,
    truncated=False,
    next_offset=None,
):
    item = {
        "itemId": item_id,
        "runId": run_id,
        "type": msg_type,
        "status": status,
        "position": position,
        "text": text,
        "textTruncated": truncated,
    }
    if next_offset is not None:
        item["nextTextOffset"] = next_offset
    return item


def test_retrieves_final_message_and_excludes_commentary_and_other_runs(monkeypatch):
    sample = (
        "### Findings\n\n"
        "| Col A | Col B | Col C |\n"
        "|---|---|---|\n"
        "| α → β | value | ok |\n\n"
        "```diff\n+added line\n-removed line\n```"
    )
    items = [
        _msg("user prompt", item_id="u0", msg_type="user_message", position=0),
        _msg("internal thought", item_id="r1", msg_type="reasoning", position=1),
        _msg("tool json", item_id="t2", msg_type="dynamic_tool", position=2),
        _msg("Working on it...", item_id="a1", position=3),
        _msg("   ", item_id="a2", position=4),
        _msg(sample, item_id="a3", position=5),
        _msg("newer run reply", item_id="a4", run_id=OTHER_RUN, position=6),
    ]
    monkeypatch.setattr(
        t3_mcp,
        "read_thread_messages",
        Mock(return_value=_thread_payload(items, latest_run=OTHER_RUN)),
    )
    result = T3Adapter().read_run_assistant_message(THREAD, RUN)
    assert result.status == "available"
    assert result.thread_id == THREAD and result.run_id == RUN
    assert result.item_id == "a3"
    assert result.message_count == 2
    assert not result.truncated
    assert result.text == sample
    assert result.char_count == len(sample)


def test_rejects_mismatched_thread_and_incomplete_runs(monkeypatch):
    adapter = T3Adapter()
    monkeypatch.setattr(
        t3_mcp,
        "read_thread_messages",
        Mock(return_value=_thread_payload([], thread_id="wrong-thread")),
    )
    assert adapter.read_run_assistant_message(THREAD, RUN).status == "error"

    monkeypatch.setattr(
        t3_mcp,
        "read_thread_messages",
        Mock(return_value=_thread_payload([_msg("draft")], status="running")),
    )
    assert adapter.read_run_assistant_message(THREAD, RUN).status == "incomplete"

    monkeypatch.setattr(
        t3_mcp,
        "read_thread_messages",
        Mock(
            return_value=_thread_payload(
                [_msg("draft")],
                latest_run=OTHER_RUN,
                recent_runs=[{"runId": RUN, "status": "running"}],
            )
        ),
    )
    assert adapter.read_run_assistant_message(THREAD, RUN).status == "incomplete"

    monkeypatch.setattr(
        t3_mcp,
        "read_thread_messages",
        Mock(return_value=_thread_payload([_msg("draft")], active_run=RUN)),
    )
    assert adapter.read_run_assistant_message(THREAD, RUN).status == "incomplete"


def test_pagination_and_chunk_reassembly_and_loop_guards(monkeypatch):
    part1, part2, part3 = "ABCDE", "FGHIJ", "KLMNO"
    pages = [
        _thread_payload(
            [_msg("later run", item_id="other", run_id=OTHER_RUN, position=20)],
            latest_run=OTHER_RUN,
            has_more=True,
            earlier=20,
        ),
        _thread_payload(
            [
                _msg(
                    part1,
                    item_id="chunked",
                    position=10,
                    truncated=True,
                    next_offset=5,
                )
            ],
            latest_run=OTHER_RUN,
            has_more=False,
        ),
        _thread_payload(
            [
                _msg(
                    part2,
                    item_id="chunked",
                    position=10,
                    truncated=True,
                    next_offset=10,
                )
            ]
        ),
        _thread_payload([_msg(part3, item_id="chunked", position=10, truncated=False)]),
    ]
    read = Mock(side_effect=pages)
    monkeypatch.setattr(t3_mcp, "read_thread_messages", read)
    result = T3Adapter().read_run_assistant_message(THREAD, RUN, max_chars_per_item=5)
    assert result.status == "available"
    assert result.text == "ABCDEFGHIJKLMNO"
    assert read.call_count == 4

    # Repeating earlierPosition stops safely without looping.
    repeat_page = _thread_payload(
        [_msg("other", item_id="o", run_id=OTHER_RUN, position=5)],
        latest_run=OTHER_RUN,
        has_more=True,
        earlier=5,
    )
    repeat_mock = Mock(return_value=repeat_page)
    monkeypatch.setattr(t3_mcp, "read_thread_messages", repeat_mock)
    stopped = T3Adapter().read_run_assistant_message(THREAD, RUN, max_pages=5)
    assert stopped.status == "incomplete" and repeat_mock.call_count == 2

    # Repeating nextTextOffset stops safely without looping.
    bad_chunks = [
        _thread_payload(
            [_msg("ABC", item_id="bad", position=1, truncated=True, next_offset=3)]
        ),
        _thread_payload(
            [_msg("DEF", item_id="bad", position=1, truncated=True, next_offset=3)]
        ),
    ]
    monkeypatch.setattr(t3_mcp, "read_thread_messages", Mock(side_effect=bad_chunks))
    bad = T3Adapter().read_run_assistant_message(THREAD, RUN, max_chunks=5)
    assert bad.status == "incomplete" and bad.truncated and bad.text == "ABCDEF"


def test_bounded_truncation_and_error_mappings(monkeypatch):
    monkeypatch.setattr(
        t3_mcp,
        "read_thread_messages",
        Mock(
            return_value=_thread_payload(
                [
                    _msg(
                        "0123456789",
                        item_id="big",
                        position=1,
                        truncated=True,
                        next_offset=10,
                    )
                ]
            )
        ),
    )
    clipped = T3Adapter().read_run_assistant_message(THREAD, RUN, max_chars=6)
    assert (
        clipped.status == "truncated" and clipped.truncated and clipped.text == "012345"
    )

    for exc, expected in (
        (t3_mcp.ThreadNotFound("gone"), "unavailable"),
        (t3_mcp.AuthorizationError("denied"), "unavailable"),
        (t3_mcp.ReadTimeout("timeout"), "unavailable"),
        (t3_mcp.CatalogError("bad"), "error"),
    ):
        monkeypatch.setattr(t3_mcp, "read_thread_messages", Mock(side_effect=exc))
        res = T3Adapter().read_run_assistant_message(THREAD, RUN)
        assert res.status == expected and res.reason


def test_terminal_safe_and_secret_redaction():
    raw = (
        "Header → OK\r\n"
        "\x1b[31mRed\x1b[0m \x1b]0;spoof\x07\x08\u202ebidi\rOverwrite\n"
        "Authorization: Bearer super-secret-value\n"
        "| a | b |\n|---|---|\n| 1 | 2 |\n"
    )
    cleaned = terminal_safe(sanitize(raw))
    assert "super-secret-value" not in cleaned and "[redacted]" in cleaned
    assert "\x1b" not in cleaned and "\x08" not in cleaned and "\u202e" not in cleaned
    assert "\r" not in cleaned
    assert "Header → OK" in cleaned and "Red" in cleaned
    assert "| a | b |" in cleaned and "| 1 | 2 |" in cleaned


def test_storage_idempotency_and_historical_db_compatibility(tmp_path):
    db = tmp_path / "old.sqlite"
    # Create legacy schema without workflow_responses table.
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE workflow_dispatches (run_id TEXT NOT NULL, job_key TEXT NOT NULL, record TEXT NOT NULL, PRIMARY KEY (run_id, job_key))"
        )
    journal = DispatchJournal(db)
    assert journal.responses("0" * 32) == {}
    assert journal.response("0" * 32, "worker:direct") is None
    with sqlite3.connect(db) as con:
        tables = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert "workflow_responses" not in tables

    available = AgentResponse(
        status="available",
        thread_id=THREAD,
        run_id=RUN,
        text="authentic text",
        char_count=14,
        message_count=1,
    )
    missing = AgentResponse(
        status="missing", thread_id=THREAD, run_id=RUN, reason="late"
    )
    assert journal.save_response("0" * 32, "worker:direct", missing) is True
    assert journal.save_response("0" * 32, "worker:direct", available) is True
    # Must never downgrade saved authentic text to missing/unavailable.
    assert journal.save_response("0" * 32, "worker:direct", missing) is False
    saved = journal.response("0" * 32, "worker:direct")
    assert (
        saved is not None
        and saved.status == "available"
        and saved.text == "authentic text"
    )


def test_delayed_capture_crash_recovery_and_no_duplicate_inference(setup, monkeypatch):
    runner, fake, _ = setup
    monkeypatch.setattr("strategist.graph.workflow.time.sleep", lambda _: None)
    missing = AgentResponse(status="missing", reason="not flushed yet")
    delivered = AgentResponse(
        status="available",
        thread_id="known-thread",
        run_id="known-run",
        item_id="final-1",
        text="| A | B |\n|---|---|\n| 1 | 2 |\n\n```diff\n+ok\n```",
        char_count=42,
        message_count=1,
    )
    fake.read_run_assistant_message = Mock(side_effect=[missing, delivered])
    fake.output.side_effect = [wf.interrupted()]
    paused = runner.start(wf.direct(), dry_run=False)
    fake.show.return_value = wf.thread_details(
        paused.dispatches["worker:direct"], "completed"
    )
    fake.read_run_output.return_value = wf.evidence("Task is complete")
    done = runner.resume(paused.run_id, live=True)
    assert done.status == "completed"
    assert fake.read_run_assistant_message.call_count == 2
    saved = run_responses(done.run_id, runner.database)
    assert saved["worker:direct"].status == "available"
    assert "| A | B |" in saved["worker:direct"].text
    assert done.dispatches["worker:direct"].result.reply is None

    # Repeated resume fails cleanly because run is completed (no re-fetch or inference).
    with pytest.raises(ValueError, match="already completed"):
        runner.resume(done.run_id, live=True)
    assert fake.read_run_assistant_message.call_count == 2
    assert len(fake.keys) == 1

    # Simulate crash between save_receipt and save_response -> collect() recovers it.
    fake.read_run_assistant_message = Mock(return_value=delivered)
    done2_state = done.model_copy(update={"status": "running", "phase": "collect"})
    fake.keys.clear()
    with sqlite3.connect(runner.database) as con:
        con.execute("DELETE FROM workflow_responses WHERE run_id = ?", (done.run_id,))
    assert run_responses(done.run_id, runner.database) == {}
    journal = DispatchJournal(runner.database)
    from strategist.graph.workflow import _Nodes

    nodes = _Nodes(runner.database.parent, runner.services, journal)
    done2_state = WorkflowState.model_validate(done.model_dump(mode="json"))
    done2_state.status = "running"
    done2_state.phase = "collect"
    from strategist.graph.planning import worker_job

    done2_state.job = worker_job(done2_state, done2_state.plan.workers[0])
    nodes.collect(done2_state)
    assert fake.read_run_assistant_message.call_count == 1
    assert journal.response(done.run_id, "worker:direct").status == "available"


def test_output_modes_multi_worker_verification_and_markdown_fidelity(setup):
    runner, fake, _ = setup
    table_diff = (
        "### Evidence\n\n"
        "| Paper | Access | Status |\n"
        "|---|---|---|\n"
        "| Alpha | abstract-only | ok |\n\n"
        "```diff\n"
        "--- a/status.md\n"
        "+++ b/status.md\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
        "```"
    )
    plan = wf.make_plan(review=True)
    fake.output.side_effect = [
        plan.model_dump(),
        wf.evidence("Section 1 works"),
        wf.evidence("Section 2 works"),
        {"summary": "Independent check ok", "passed": True, "findings": []},
    ]
    state = runner.start(wf.delegated(), dry_run=False)
    responses = {
        "planner": AgentResponse(
            status="available",
            thread_id="t-p",
            run_id="r-p",
            text="Planner full rationale text.",
            char_count=28,
            message_count=1,
        ),
        "worker:item-1": AgentResponse(
            status="available",
            thread_id="t-1",
            run_id="r-1",
            text=table_diff,
            char_count=len(table_diff),
            message_count=1,
        ),
        "worker:item-2": AgentResponse(
            status="unavailable",
            thread_id="t-2",
            run_id="r-2",
            reason="T3 thread unavailable or deleted.",
        ),
        "reviewer": AgentResponse(
            status="available",
            thread_id="t-r",
            run_id="r-r",
            text="Review verdict: approved with no defects.",
            char_count=41,
            message_count=1,
        ),
    }

    default_out = output.summary(state, responses=responses)
    assert "Planner full rationale text." not in default_out
    assert "=== Worker (item-1) ===" in default_out
    assert "Paper" in default_out and "Access" in default_out and "Alpha" in default_out
    assert "chars," not in default_out
    assert "exceed 120 chars" not in default_out
    assert "Original T3 response unavailable" in default_out
    assert "Section 2 works" in default_out or "checked" in default_out
    assert "=== Reviewer ===" in default_out
    assert "Worker-reported criteria" in default_out
    assert "Independent local checks     None configured" in default_out
    assert "Independent review           Passed" in default_out
    assert "Next: strat report" in default_out

    verbose_out = output.summary(state, verbose=True, responses=responses)
    assert "=== Planner ===" in verbose_out
    assert "Planner full rationale text." in verbose_out
    assert "=== DIAGNOSTICS ===" in verbose_out

    quiet_out = output.summary(state, quiet=True, responses=responses)
    assert "Planner full rationale text." not in quiet_out
    assert "Paper" in quiet_out and "Alpha" in quiet_out
    assert "Managed dispatches:" not in quiet_out

    status_out = output.summary(state, responses=responses, include_responses=False)
    assert "Alpha" not in status_out
    assert "Responses" in status_out and "Worker (item-1)  available" in status_out

    machine_data = json.loads(output.machine(state, responses=responses))
    assert "output" not in machine_data["dispatches"]["worker:item-1"]["result"]
    assert "reply" not in machine_data["dispatches"]["worker:item-1"]["result"]
    assert (
        machine_data["response_availability"]["worker:item-1"]["status"] == "available"
    )
    assert machine_data["response_availability"]["worker:item-1"]["verified"] is True
    assert "text" not in machine_data["response_availability"]["worker:item-1"]

    md = output.report(state, "markdown", responses=responses)
    # Table and diff must appear verbatim at column 0 (no 4-space code indentation).
    assert "\n| Paper | Access | Status |\n" in md
    assert "\n```diff\n--- a/status.md\n" in md
    assert "## Verification" in md and "## Execution metadata" in md
    # Acceptance criteria appear once in deduplicated Verification section.
    assert md.count("**Section 1 works**") == 1
    assert "Not stored for this workflow" not in md  # explicit reason used instead
    assert "T3 thread unavailable or deleted." in md

    # Historical fallback when responses dict is empty.
    hist_md = output.report(state, "markdown", responses={})
    assert "Not stored for this workflow" in hist_md
    assert "checked" in hist_md

    # Report JSON keeps all keys and adds responses.
    rep_json = json.loads(output.report(state, "json", responses=responses))
    assert rep_json["responses"]["worker:item-1"]["text"] == table_diff


def test_planner_clarify_is_visible_by_default_and_status_cli(
    setup, monkeypatch, capsys
):
    runner, fake, _ = setup
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", runner.database)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    advice = ExecutionPlan.model_validate(
        {
            "assessment": {
                "category": "coding",
                "complexity": "simple",
                "risk": "low",
                "required_capabilities": ["reasoning"],
                "independent_review": False,
            },
            "mode": "clarify",
            "rationale": "Which target branch should be checked?",
            "workers": [],
        }
    )
    fake.output.side_effect = [advice.model_dump()]
    paused = runner.start(wf.delegated(), dry_run=False)
    responses = {
        "planner": AgentResponse(
            status="available",
            thread_id="t-p",
            run_id="r-p",
            text="Please clarify which target branch to inspect.",
            char_count=46,
            message_count=1,
        )
    }
    text = output.summary(paused, responses=responses)
    assert "Please clarify which target branch to inspect." in text
    assert cli.main(["status", paused.run_id]) == 0
    out = capsys.readouterr().out
    assert "PAUSED" in out and "Which target branch should be checked?" in out


@pytest.mark.parametrize(
    "failure_mode,expected_label",
    [
        ("timeout", "UNVERIFIED — structured output missing"),
        ("missing_output", "UNVERIFIED — structured output missing"),
        ("invalid", "UNVERIFIED — invalid structured output"),
    ],
)
def test_completed_run_without_valid_output_captures_unverified_and_recovers(
    setup, failure_mode, expected_label
):
    runner, fake, _ = setup
    unverified_text = (
        "# Sample Output\n\n"
        "| Type | Ordered | Mutable |\n"
        "|---|---|---|\n"
        "| list | Yes | Yes |\n\n"
        "```python\nprint('hello')\n```"
    )
    fake.read_run_assistant_message = Mock(
        return_value=AgentResponse(
            status="available",
            thread_id="known-t",
            run_id="known-r",
            item_id="msg-1",
            text=unverified_text,
            char_count=len(unverified_text),
            message_count=1,
        )
    )
    fake.output.side_effect = [wf.interrupted()]
    paused = runner.start(wf.direct(), dry_run=False)
    fake.show.return_value = wf.thread_details(
        paused.dispatches["worker:direct"], "completed"
    )
    if failure_mode in ("timeout", "missing_output"):
        fake.read_run_output.side_effect = AdapterError(
            ProcessError(
                kind=failure_mode,
                detail=(
                    "Timed out waiting for the original T3 output."
                    if failure_mode == "timeout"
                    else "T3 has not returned the original structured job result."
                ),
            )
        )
    else:
        fake.read_run_output.side_effect = None
        fake.read_run_output.return_value = {"wrong": "shape"}

    held = runner.resume(paused.run_id, live=True)
    assert held.status == "paused" and held.phase == "reconcile"
    assert held.dispatches["worker:direct"].result.state != "completed"
    assert not held.workers and len(fake.keys) == 1

    saved = run_responses(held.run_id, runner.database)
    assert saved["worker:direct"].status == "available"
    assert saved["worker:direct"].text == unverified_text

    default_out = output.summary(held, responses=saved)
    assert expected_label in default_out
    assert "Sample Output" in default_out
    assert "Do not treat this as accepted workflow completion." in default_out
    assert "1 unverified" in default_out

    status_out = output.summary(held, responses=saved, include_responses=False)
    assert expected_label in status_out and "print('hello')" not in status_out

    md = output.report(held, "markdown", responses=saved)
    assert f"### worker:direct ({expected_label})" in md
    assert "Unverified response:" in md
    assert "\n| Type | Ordered | Mutable |\n" in md

    mach = json.loads(output.machine(held, responses=saved))
    assert mach["response_availability"]["worker:direct"]["verified"] is False
    assert "text" not in mach["response_availability"]["worker:direct"]

    # Subsequent legitimate recovery upgrades the display to verified without duplication.
    fake.read_run_output.side_effect = None
    fake.read_run_output.return_value = wf.evidence("Task is complete")
    done = runner.resume(held.run_id, live=True)
    assert done.status == "completed" and len(fake.keys) == 1
    saved_after = run_responses(done.run_id, runner.database)
    assert saved_after["worker:direct"].text == unverified_text
    verified_out = output.summary(done, responses=saved_after)
    assert "UNVERIFIED" not in verified_out
    assert "=== Worker ===" in verified_out
    mach_after = json.loads(output.machine(done, responses=saved_after))
    assert mach_after["response_availability"]["worker:direct"]["verified"] is True


def test_rich_markdown_wide_table_markup_safety_and_color_toggle(setup, monkeypatch):
    runner, _, _ = setup
    wide = (
        "### Wide Evidence\n\n"
        "Literal [red]NOT MARKUP[/red] and [docs](https://example.invalid) → ok\n\n"
        "| Title | Identifier | Date | Status | Channel | Depth | Finding | Limitation |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| Paper One | arXiv:2404.01235 DOI:10.3847/1538-4357/ad6869 | 2024 | Peer-reviewed | web | abstract-only | Random Forest classifier | No full text |\n\n"
        "```diff\n"
        "--- a/file.py\n"
        "+++ b/file.py\n"
        "@@ -1 +1 @@\n"
        "-old_value\n"
        "+new_value\n"
        "```\n"
    )
    state = runner.start(wf.direct(), dry_run=False)
    responses = {
        "worker:direct": AgentResponse(
            status="available",
            thread_id="t1",
            run_id="r1",
            text=wide,
            char_count=len(wide),
            message_count=1,
        )
    }

    plain_100 = output.summary(state, responses=responses, color=False, width=100)
    assert "\x1b[" not in plain_100
    assert "[red]NOT MARKUP[/red]" in plain_100
    assert "https://example.invalid" in plain_100
    assert "10.3847/1538-4357/ad6869" in plain_100  # zero truncation!
    assert "arXiv:2404.01235" in plain_100
    assert "Random Forest classifier" in plain_100
    assert "No full text" in plain_100
    assert "…" not in plain_100
    assert "-old_value" in plain_100 and "+new_value" in plain_100

    colored = output.summary(state, responses=responses, color=True, width=160)
    assert "\x1b[" in colored
    assert "\x1b]8;" not in colored  # hyperlinks=False blocks OSC 8
    assert "10.3847/1538-4357/ad6869" in colored

    monkeypatch.setenv("NO_COLOR", "1")

    class _TTY:
        def isatty(self):
            return True

    assert output.supports_color(_TTY()) is False


def test_submission_instructions_are_provider_independent(setup):
    runner, _, _ = setup
    req = wf.direct()
    state = WorkflowState(
        run_id="0" * 32,
        request=req,
        dry_run=False,
        trust_mode="trusted",
    )
    state.plan = direct_plan(state)
    job = worker_job(state, state.plan.workers[0])
    prompt = job_prompt(state, job, runner.services.registry())
    assert "mcp__t3_code__" not in prompt
    assert "t3-code." not in prompt
    assert "provider-namespaced" in prompt
    assert "Do not guess nonexistent tool names" in prompt
    assert "complete human-readable final answer" in prompt


def test_response_controls_cannot_hide_credentials_or_escape_reports(setup):
    runner, _, _ = setup
    state = runner.start(wf.direct(), dry_run=False)
    raw = "Example\x1b[2J\n\npass\x1b[31mword=fixture-private\n\n&#x202e;end"
    saved = {"worker:direct": AgentResponse(status="available", text=raw)}
    assert "fixture-private" not in sanitize(raw)
    for result in (
        output.summary(state, responses=saved),
        output.report(state, "markdown", responses=saved),
        output.report(state, "json", responses=saved),
    ):
        assert "fixture-private" not in result and "\x1b" not in result
        assert "\u202e" not in result
    assert "Example" not in output.machine(state, responses=saved)
