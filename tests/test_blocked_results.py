"""Offline execution and reporting across a completed but blocked receipt."""

import json
from unittest.mock import Mock

import pytest
import test_workflow as wf

from strategist import cli, output
from strategist.graph import workflow
from strategist.graph.runner import WorkflowRunner, cancel_run, run_status
from strategist.schemas import TaskSpec

setup = wf.setup
REASON = "A separate permission is needed for the source."


def checked_request(**kwargs):
    return wf.direct(
        spec=TaskSpec(category="coding", independent_review=True), **kwargs
    )


def blocked(**fields):
    return {**wf.evidence("Task is complete"), "approval_reason": REASON, **fields}


def test_completed_block_is_stable_across_restart_and_cancellation(setup, monkeypatch):
    runner, fake, quota = setup
    fake.output.side_effect = [blocked()]
    held = runner.start(wf.direct(), dry_run=False)
    assert held.status == "paused" and held.approval_id is None
    assert "strat resume" not in output.next_action(held)
    assert "blocked" in output.summary(held).lower()
    before = runner.database.read_bytes()
    reopened = WorkflowRunner(runner.services, runner.database)
    monkeypatch.setattr(reopened, "_invoke", Mock(side_effect=AssertionError))
    count = quota.call_count
    for _ in range(2):
        assert reopened.resume(held.run_id, live=True) == held
    with pytest.raises(ValueError, match="pending"):
        reopened.approve(held.run_id)
    with pytest.raises(ValueError, match="approval"):
        reopened.resume(held.run_id, live=True, approve=held.job.key)
    with pytest.raises(ValueError, match="reconciliation"):
        reopened.resume(held.run_id, live=True, recovery_output=wf.evidence())
    assert before == runner.database.read_bytes()
    assert fake.keys == ["worker:direct"] and quota.call_count == count
    fake.show.assert_not_called()
    fake.read_run_output.assert_not_called()
    cancel_run(held.run_id, runner.database)
    assert run_status(held.run_id, runner.database).status == "cancelled"
    with pytest.raises(ValueError, match="cancelled"):
        reopened.resume(held.run_id, live=True)


def test_recovered_correction_is_provisional_in_every_view(setup, monkeypatch, capsys):
    runner, fake, _ = setup
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", runner.database)
    plan = wf.make_plan(review=True)
    for item in plan.workers:
        item.acceptance_criteria.append("Check links")
    fake.output.side_effect = [
        plan.model_dump(),
        wf.evidence("Section 1 works", "Check links"),
        wf.evidence("Section 2 works", "Check links", passed=False),
        wf.interrupted(),
    ]
    state = runner.start(wf.delegated(), dry_run=False)
    assert state.phase == "reconcile" and "strat resume" in output.next_action(state)
    key = "correction:1"
    fake.show.return_value = wf.thread_details(state.dispatches[key], "completed")
    raw = blocked(
        summary="Partial inspection\nAuthorization: Bearer HIDDEN",
        criteria=[
            *wf.evidence("Check links", detail="API_KEY=HIDDEN")["criteria"],
            *wf.evidence("Section 2 works", passed=False)["criteria"],
        ],
    )
    fake.read_run_output.return_value = raw
    held = runner.resume(state.run_id, live=True)
    assert held.dispatches[key].recovered and held.dispatches[key].result.output == raw
    assert held.verification == state.verification and not held.corrections
    assert held.reviews == [] and held.status == "paused"
    before = runner.database.read_bytes()
    for _ in range(2):
        for args in [
            ["status", held.run_id, "--verbose"],
            ["status", held.run_id, "--json"],
            ["report", held.run_id, "--format", "markdown"],
            ["report", held.run_id, "--format", "json"],
        ]:
            assert cli.main(args) == 0
            text = capsys.readouterr().out
            assert "HIDDEN" not in text and "strat resume" not in text
            assert REASON in text and "Partial inspection" in text
            assert "outstanding" in text and "provisional" in text.lower()
            if args[-1] in {"json", "--json"}:
                data = json.loads(text)
                assert data["status"] == "paused" and data["progress"] == "blocked"
                assert data["verification_summary"]["original_workers"] == "2/4 passed"
                assert data["verification_summary"]["formal_review"] == "outstanding"
                assert data["provisional"]["job"] == key
                assert data["provisional"]["tally"] == "1/2 passed"
                assert data["provisional"]["missing"] == ["Section 1 works"]
                assert data["corrections"] == []
                assert "output" not in data["dispatches"][key].get("result", {})
            else:
                assert "2/4 passed" in text and "1/2 passed" in text
        assert runner.resume(held.run_id, live=True) == held
    assert runner.database.read_bytes() == before
    fake.show.assert_called_once()
    fake.read_run_output.assert_called_once()
    assert fake.keys == ["planner", "worker:item-1", "worker:item-2", key]


def test_correction_keeps_stage_evidence_and_passes_repairs_to_review(setup):
    runner, fake, _ = setup
    plan = wf.make_plan(review=True)
    first = "At draft stage the index is pending"
    last = "At delivery the index exists"
    shared = "Validate index"
    plan.workers[1].acceptance_criteria = [first, shared]
    plan.workers[0].acceptance_criteria = [last, shared]
    fake.output.side_effect = [
        plan.model_dump(),
        wf.evidence(first, shared, detail="draft inspected"),
        wf.evidence(last, shared, passed=False, detail="delivery missing"),
        wf.evidence(first, last, shared, detail="index repaired"),
        {"passed": True, "summary": "Independently confirmed", "findings": []},
    ]
    done = runner.start(wf.delegated(acceptance_criteria=[last]), dry_run=False)
    assert done.status == "completed"
    correction, reviewer = fake.started[-2:]
    for text in [
        first,
        last,
        shared,
        "worker:item-1",
        "worker:item-2",
        "draft inspected",
        "delivery missing",
        "conflict",
    ]:
        assert text in correction.message
    assert "index repaired" in reviewer.message and "correction:1" in reviewer.message
    data = json.loads(output.report(done, "json"))
    assert data["verification_summary"]["original_workers"] == "2/4 passed"
    assert data["verification_summary"]["accepted_corrections"] == {
        "correction:1": "3/3 passed"
    }
    assert data["verification_summary"]["formal_review"] == "passed"
    assert data["provisional"] is None
    origins = {row["criterion"]: row for row in data["criterion_origins"]}
    assert origins[last]["caller_required"] and not origins[first]["caller_required"]
    assert origins[shared]["duplicate"] and origins[shared]["conflicting_verdicts"]
    assert {item["job"] for item in origins[shared]["origins"]} == {
        "worker:item-1",
        "worker:item-2",
    }
    assert "conflict" in output.summary(done).lower()


def test_legacy_collect_pause_uses_receipt_without_new_checkpoint_fields(setup):
    runner, fake, _ = setup
    fake.output.side_effect = [blocked()]
    held = runner.start(wf.direct(), dry_run=False)
    legacy = held.model_dump(mode="json")
    legacy["reason"] = (
        "worker:direct reported an unplanned action requiring approval. " + REASON
    )
    legacy["dispatches"]["worker:direct"].pop("recovered")
    restored = wf.WorkflowState.model_validate(legacy)
    assert not restored.corrections and restored.approval_id is None
    assert workflow.blocked_result(restored).approval_reason == REASON
    assert "strat resume" not in output.next_action(restored)
    assert "blocked" in output.summary(restored)
    assert "progress" not in restored.model_dump()


def test_original_and_provisional_denominators_stay_separate(setup):
    runner, fake, _ = setup
    plan = wf.make_plan(review=True, count=4)
    criteria = [f"Inspect component {i}" for i in range(31)]
    assignments = [
        criteria[:8],
        criteria[8:16],
        criteria[16:24],
        criteria[24:] + criteria[:2],
    ]
    for item, texts in zip(plan.ordered_workers(), assignments, strict=True):
        item.acceptance_criteria = texts

    # Two repeated checks pass at both stages. Three more originally passing
    # checks are disputed by the follow-up, which cannot replace those results.
    def verdicts(texts, threshold):
        report = wf.evidence(*texts)
        for item in report["criteria"]:
            item["passed"] = criteria.index(item["criterion"]) < threshold
        return report

    fake.output.side_effect = [
        plan.model_dump(),
        *(verdicts(texts, 18) for texts in assignments),
        wf.interrupted(),
    ]
    paused = runner.start(wf.delegated(), dry_run=False)
    fake.show.return_value = wf.thread_details(
        paused.dispatches["correction:1"], "completed"
    )
    fake.read_run_output.return_value = blocked(**verdicts(criteria, 15))
    state = runner.resume(paused.run_id, live=True)
    text = output.summary(state)
    assert "20/33 passed" in text and "15/31 passed" in text
    assert "3 previously passing" in text
    info = json.loads(output.report(state, "json"))
    assert info["provisional"]["previously_passed"] == criteria[15:18]
    assert len(info["verification_summary"]["outstanding"]) == 13
    assert not info["verification_summary"]["accepted_corrections"]
    assert info["verification_summary"]["formal_review"] == "outstanding"
    assert len(info["criterion_origins"]) == 31
    assert sum(row["duplicate"] for row in info["criterion_origins"]) == 2
    assert not state.corrections and len(state.dispatches) == 6


def test_clean_completion_has_no_provisional_evidence_or_outstanding_checks(setup):
    runner, fake, _ = setup
    done = runner.start(wf.direct(), dry_run=False)
    data = json.loads(output.machine(done))
    assert data["status"] == data["progress"] == "completed"
    assert data["provisional"] is None and not data["next_action"]
    assert data["verification_summary"]["outstanding"] == []
    assert data["verification_summary"]["formal_review"] == "not required"
    assert fake.keys == ["worker:direct"]


def test_pending_and_ambiguous_are_distinct_from_completed_block(setup):
    runner, fake, _ = setup
    pending = runner.start(wf.direct(approval_reason="Check access"), dry_run=False)
    assert pending.approval_id == "worker:direct"
    assert "strat approve" in output.next_action(pending)
    fake.output.side_effect = [
        wf.interrupted().model_copy(update={"state": "ambiguous", "output": blocked()})
    ]
    uncertain = runner.resume(pending.run_id, live=True, approve=pending.approval_id)
    assert uncertain.phase == "reconcile"
    assert "original thread" in output.next_action(uncertain)
    for state in (pending, uncertain):
        assert json.loads(output.machine(state))["provisional"] is None
        assert workflow.blocked_result(state) is None


@pytest.mark.parametrize(
    "bad",
    [
        wf.evidence(),
        wf.evidence("different"),
        {"approval_reason": REASON, "criteria": []},
        blocked(criteria=[{"passed": "yes"}]),
    ],
)
def test_invalid_or_incomplete_ordinary_result_is_never_provisional(setup, bad):
    runner, fake, _ = setup
    fake.output.side_effect = [bad]
    invalid = runner.start(wf.direct(), dry_run=False)
    assert invalid.status == "failed"
    assert "Invalid structured output" in invalid.reason
    assert json.loads(output.machine(invalid))["provisional"] is None
    assert not invalid.workers


def test_disputed_and_unassigned_claims_cannot_inflate_provisional_tally(setup):
    runner, fake, _ = setup
    raw = blocked(**wf.evidence("Task is complete", "Task is complete", "unexpected"))
    fake.output.side_effect = [raw]
    state = runner.start(wf.direct(), dry_run=False)
    data = json.loads(output.report(state, "json"))
    assert data["provisional"]["excluded_claims"] == 3
    assert data["provisional"]["tally"] == "no countable criteria"
    assert data["provisional"]["missing"] == ["Task is complete"]
    assert not state.verification and not state.workers
    assert state.dispatches["worker:direct"].result.output == raw


def test_even_a_passing_review_with_new_scope_is_outstanding(setup):
    runner, fake, _ = setup
    fake.output.side_effect = [
        wf.evidence("Task is complete"),
        {
            "passed": True,
            "summary": "Partial audit",
            "findings": ["Access limited"],
            "approval_reason": REASON,
        },
    ]
    held = runner.start(checked_request(), dry_run=False)
    data = json.loads(output.report(held, "json"))
    assert data["verification_summary"]["formal_review"] == "outstanding"
    assert data["provisional"]["findings"] == ["Access limited"]
    assert held.status == "paused" and not held.reviews
    assert runner.resume(held.run_id, live=True) == held
    assert fake.keys == ["worker:direct", "reviewer"]


def test_recovery_crash_preserves_completed_block_and_never_rereads(setup, monkeypatch):
    runner, fake, _ = setup
    fake.output.side_effect = [wf.interrupted()]
    waiting = runner.start(wf.direct(), dry_run=False)
    fake.show.return_value = wf.thread_details(
        waiting.dispatches["worker:direct"], "completed"
    )
    fake.read_run_output.return_value = blocked()
    save = workflow.DispatchJournal.save_receipt

    def interrupt(journal, run_id, key, record):
        save(journal, run_id, key, record)
        raise RuntimeError("after receipt")

    monkeypatch.setattr(workflow.DispatchJournal, "save_receipt", interrupt)
    with pytest.raises(RuntimeError, match="after receipt"):
        runner.resume(waiting.run_id, live=True)
    reopened = WorkflowRunner(runner.services, runner.database)
    held = reopened.resume(waiting.run_id, live=True)
    assert held.status == "paused" and workflow.blocked_result(held)
    assert held.dispatches["worker:direct"].result.thread.thread_id == "known"
    assert reopened.resume(held.run_id, live=True) == held
    fake.show.assert_called_once()
    fake.read_run_output.assert_called_once()
    assert fake.keys == ["worker:direct"]


def test_sanitized_views_do_not_expose_transport_or_recovery_inputs(setup):
    runner, fake, _ = setup
    fake.output.side_effect = [blocked(approval_reason=REASON + "\npassword=HIDDEN")]
    held = runner.start(wf.direct(), dry_run=False)
    result = held.dispatches[held.job.key].result
    result.reply = "HIDDEN transcript"
    result.request_id = "HIDDEN transport"
    held.recovery_output = {"manual": "HIDDEN recovery"}
    held.recovery_thread_id = "HIDDEN thread"
    held.answer = "HIDDEN answer"
    for text in [
        output.machine(held),
        output.summary(held, verbose=True),
        output.report(held, "json"),
        output.report(held, "markdown"),
    ]:
        assert "HIDDEN" not in text and REASON in text and "[redacted]" in text
    assert result.reply == "HIDDEN transcript"
