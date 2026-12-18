import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from strategist import cli, discovery, management, output
from strategist.adapters.t3 import T3Adapter
from strategist.adapters.t3_catalog import T3Catalog
from strategist.graph import planning, workflow
from strategist.graph.models import (
    Assessment,
    DispatchRecord,
    ExecutionPlan,
    Limits,
    LocalCheck,
    WorkflowRequest,
    WorkflowState,
    WorkItem,
)
from strategist.graph.runner import WorkflowRunner, cancel_run, list_runs, run_status
from strategist.graph.storage import run_lock
from strategist.graph.verification import verify_local
from strategist.routing.registry import ModelEntry, RoutingConfig
from strategist.schemas import (
    AdapterError,
    ExecutionResult,
    ProcessError,
    QuotaSnapshot,
    TaskSpec,
    ThreadDetails,
    ThreadIdentity,
    ThreadStatus,
)


class FakeT3:
    def __init__(self):
        self.started = []
        self.output = Mock(side_effect=self.worker_response)
        self.show = Mock()
        self.read_run_output = Mock()

    @staticmethod
    def worker_response(request):
        criteria = json.loads(
            request.message.split("evidence:\n", 1)[-1].split("\n\n", 1)[0]
        )
        return evidence(*criteria)

    def start(self, request):
        self.started.append(request)
        assert request.wait and request.worktree is None
        schema = json.loads(request.output_schema_path.read_text(encoding="utf-8"))
        assert schema["type"] == "object"
        if schema["title"] == "ExecutionPlan":
            assert '"pattern":' not in json.dumps(schema)
            assert '"pattern":' in json.dumps(ExecutionPlan.model_json_schema())
        output = self.output(request)
        if isinstance(output, ExecutionResult):
            return output
        return ExecutionResult(
            state="completed",
            status="completed",
            output=output,
            reply="Omit transcript",
            thread=ThreadIdentity(
                thread_id=f"thread-{len(self.started)}",
                run_id=f"run-{len(self.started)}",
            ),
        )

    @property
    def keys(self):
        return [item.title.rsplit(" ", 1)[-1] for item in self.started]


def evidence(*criteria, passed=True, detail="checked"):
    return {
        "summary": detail,
        "criteria": [
            {"criterion": criterion, "passed": passed, "evidence": detail}
            for criterion in criteria
        ],
    }


def make_model(instance, slug, provider, pool, tasks):
    return ModelEntry(
        provider=provider,
        provider_instance_id=instance,
        model=slug,
        quota_pool=pool,
        enabled=True,
        billing="subscription",
        billing_verified=True,
        model_evidence="t3_catalog",
        capabilities=["code", "reasoning", "review"],
        preferred_tasks=tasks,
        max_risk="high",
        max_complexity="complex",
    )


WORKER = make_model(
    "test-codex", "worker-model", "codex", "codex", ["coding", "planning"]
)
ALTERNATIVE = make_model(
    "test-agy", "alternative", "antigravity", "gemini-models", ["review"]
)


def snapshot(codex=80, antigravity=80):
    now = datetime.now(UTC)
    reports = {}
    for provider, pool, amount in (
        ("codex", "codex", codex),
        ("antigravity", "gemini-models", antigravity),
    ):
        status = "available" if amount else "exhausted"
        reports[provider] = {
            "state": "live",
            "fresh": True,
            "stale": False,
            "retrieved_at": now,
            "age_seconds": 0,
            "error": None,
            "pools": [
                {
                    "pool": pool,
                    "label": pool,
                    **(
                        {
                            "credits": {"has_credits": False, "unlimited": False},
                            "provider_reported": {
                                "ordinary_usage_allowed": True,
                                "spend_control_reached": False,
                            },
                        }
                        if provider == "codex"
                        else {}
                    ),
                    "status": status,
                    "remaining_percent": amount,
                    "restrictions": [],
                    "quota_windows": [
                        {
                            "window": "weekly",
                            "window_label": "weekly",
                            "status": status,
                            "remaining_percent": amount,
                            "reset_at": None,
                            "reset_at_passed": False,
                        }
                    ],
                }
            ],
        }
    return QuotaSnapshot.model_validate(
        {
            "schema": "ai-quota/1",
            "generated_at": now,
            "providers": reports,
            "caveats": [],
        }
    )


def catalog(*profiles):
    return T3Catalog.model_validate(
        {
            "captured_at": datetime.now(UTC),
            "providers": [
                {
                    "providerInstanceId": model.provider_instance_id,
                    "driverKind": model.provider,
                    "canRunChildTask": True,
                    "constraints": [],
                    "models": [
                        {
                            "id": model.model,
                            "options": [
                                {"id": key, "values": values}
                                for key, values in model.allowed_options.items()
                            ],
                        }
                    ],
                }
                for model in profiles or (WORKER, ALTERNATIVE)
            ],
        }
    )


@pytest.fixture
def setup(tmp_path):
    fake = FakeT3()
    quota = Mock(side_effect=snapshot)
    registry = Mock(return_value=RoutingConfig(models=[WORKER, ALTERNATIVE]))
    services = workflow.WorkflowServices(
        registry, quota, catalog, fake, delegation_blocker=None
    )
    return WorkflowRunner(services, tmp_path / "runs.sqlite"), fake, quota


def direct(**fields):
    return WorkflowRequest.model_validate(
        {
            "task": "Implement a bounded change",
            "project": ".",
            "mode": "direct",
            "spec": TaskSpec(category="coding", required_capabilities=["code"]),
            "acceptance_criteria": ["Task is complete"],
            **fields,
        }
    )


def test_worker_override_survives_resume_and_correction(setup):
    runner, fake, _ = setup
    config = runner.services.registry()
    args = cli._parser().parse_args(["run", "test", "--model", ALTERNATIVE.model])
    overrides = management.overrides(args, config, direct().spec)
    fake.output.side_effect = [
        evidence("Task is complete", passed=False),
        evidence("Task is complete"),
        {"passed": True, "summary": "Reviewed", "findings": []},
    ]
    request = direct(approval_reason="Confirm edits")
    request.spec.independent_review = True
    paused = runner.start(request, dry_run=False, wait=43200, overrides=overrides)
    assert paused.approval_id and not fake.started
    config.policy.unattended_wait_seconds = 0
    correction = runner.resume(paused.run_id, live=True, approve=paused.approval_id)
    assert correction.approval_id == "correction:1"
    done = runner.resume(paused.run_id, live=True, approve=correction.approval_id)
    assert done.status == "completed" and done.approval_wait_seconds == 43200
    assert done.overrides == overrides
    assert [r.selection.model for r in fake.started] == [
        ALTERNATIVE.model,
        ALTERNATIVE.model,
        WORKER.model,
    ]


def test_restricted_provider_cannot_fallback_or_reuse_reviewer(setup):
    runner, fake, quota = setup
    config = runner.services.registry()
    args = cli._parser().parse_args(["run", "task", "--provider", "codex"])
    overrides = management.overrides(args, config, direct().spec)
    quota.side_effect = lambda: snapshot(codex=0)
    request = direct()
    request.spec.independent_review = True
    paused = runner.start(request, dry_run=False, overrides=overrides)
    assert paused.status == "paused" and not fake.started
    quota.side_effect = snapshot
    held = runner.resume(paused.run_id, live=True)
    assert held.status == "paused" and held.job.kind == "reviewer"
    assert fake.keys == ["worker:direct"] and not held.routes["worker:direct"].fallbacks


def test_worker_override_preflight_preserves_planner_choice(setup):
    runner, fake, quota = setup
    args = cli._parser().parse_args(["run", "task", "--model", ALTERNATIVE.model])
    overrides = management.overrides(args, runner.services.registry(), direct().spec)
    quota.side_effect = lambda: snapshot(antigravity=0)
    held = runner.start(delegated(), dry_run=False, overrides=overrides)
    assert held.status == "paused" and not fake.started
    quota.side_effect = snapshot
    fake.output.side_effect = [
        make_plan().model_dump(),
        evidence("Section 1 works"),
        evidence("Section 2 works"),
    ]
    done = runner.resume(held.run_id, live=True)
    assert done.status == "completed", done.reason
    assert [r.selection.model for r in fake.started] == [
        WORKER.model,
        ALTERNATIVE.model,
        ALTERNATIVE.model,
    ]


def test_project_history_and_latest_resume(setup, tmp_path, monkeypatch, capsys):
    runner, _, _ = setup
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", runner.database)
    monkeypatch.chdir(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    pending = runner.start(direct(approval_reason="Confirm"), dry_run=False)
    done = runner.start(direct(), dry_run=False)
    unrelated = runner.start(
        direct(project=str(other), approval_reason="Confirm"), dry_run=False
    )

    def invoke(*args, code=0):
        assert cli.main([*args, "--json"]) == code
        out = capsys.readouterr()
        return json.loads(out.out), out.err

    assert invoke("status", "--latest")[0]["run_id"] == done.run_id
    assert (
        invoke("status", "--latest", "--project", str(other))[0]["run_id"]
        == unrelated.run_id
    )
    rows, _ = invoke("runs", "--project", ".", "--status", "paused", "--limit", "1")
    assert [s["run_id"] for s in rows] == [pending.run_id]
    assert invoke("runs", "--limit", "1")[0][0]["run_id"] == unrelated.run_id
    resumed, err = invoke("resume", "--latest", "--live", code=3)
    assert resumed["run_id"] == pending.run_id and pending.run_id in err
    assert (
        cli.main(
            ["resume", "--latest", "--project", str(tmp_path / "missing"), "--live"]
        )
        == 2
    )


def test_reports_are_offline_and_exclude_sensitive_fields(
    setup, tmp_path, monkeypatch, capsys
):
    runner, fake, _ = setup
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", runner.database)
    monkeypatch.setattr(
        cli.QuotaAdapter, "snapshot", Mock(side_effect=AssertionError("quota"))
    )
    monkeypatch.setattr(cli, "T3Adapter", Mock(side_effect=AssertionError("T3")))
    fake.output.side_effect = [
        evidence(
            "Task is complete", detail="Verified file\nAuthorization: Bearer HIDDEN"
        )
    ]
    done = runner.start(
        direct(
            project=str(tmp_path),
            task="Inspect files\nAPI_KEY=HIDDEN",
            checks=[LocalCheck(kind="path_exists", path=".")],
        ),
        dry_run=False,
    )
    original = set(tmp_path.iterdir())
    assert (
        cli.main(["report", "--latest", "--project", str(tmp_path), "--format", "json"])
        == 0
    )
    text = capsys.readouterr().out
    data = json.loads(text)
    assert data["task"].startswith("Inspect files") and data["workers"] and data["plan"]
    assert {v["source"] for v in data["verification"]} == {"worker", "local"}
    assert (
        "HIDDEN" not in text
        and "Authorization" not in text
        and "recovery_output" not in text
    )
    assert set(tmp_path.iterdir()) == original
    path = tmp_path / "report.md"
    args = ["report", done.run_id, "--format", "markdown", "--output", str(path)]
    assert cli.main(args) == 0
    markdown = path.read_text(encoding="utf-8")
    assert (
        "HIDDEN" not in markdown
        and "Review before public sharing" in markdown
        and "Verified file" in markdown
    )
    assert cli.main(args) == 2
    assert "HIDDEN" in run_status(done.run_id, runner.database).request.task


@pytest.mark.parametrize("name", ["tokenizer", "authorization", "credential"])
def test_report_preserves_stage_identity_and_cleans_values(setup, name):
    runner, fake, _ = setup
    fake.output.side_effect = [
        evidence("Task is complete", detail="password=synthetic-marker")
    ]
    state = runner.start(direct(), dry_run=False)
    state.plan.workers[0].id = name
    key = f"worker:{name}"
    for collection in (state.workers, state.routes, state.dispatches):
        collection[key] = collection.pop("worker:direct")
    rendered = output.report(state, "json")
    data = json.loads(rendered)
    assert data["dispatch_count"] == 1
    assert data["plan"]["workers"][0]["id"] == name
    for field in ("selections", "dispatches", "workers"):
        assert list(data[field]) == [key]
    markdown = output.report(state, "markdown")
    assert key in markdown and "synthetic-marker" not in markdown + rendered


def test_preview_overrides_require_catalog_match_and_retry_same_stage(
    setup, monkeypatch, tmp_path, capsys
):
    runner, fake, _ = setup
    config = runner.services.registry()
    current = catalog()
    current.providers[0].models.clear()
    monkeypatch.setattr(cli.RoutingConfig, "load", runner.services.registry)
    monkeypatch.setattr(cli, "load_catalog", lambda _: current)
    spec = tmp_path / "task.yaml"
    spec.write_text(direct().spec.model_dump_json(), encoding="utf-8")
    quota = tmp_path / "quota.json"
    quota.write_text(snapshot().model_dump_json(by_alias=True), encoding="utf-8")
    args = [
        "route",
        "--task",
        str(spec),
        "--quota-json",
        str(quota),
        "--model",
        WORKER.model,
    ]
    assert cli.main(args) == 3
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["selected"] is None and not blocked["fallbacks"]
    runner = WorkflowRunner(
        replace(runner.services, catalog=lambda: current), runner.database
    )
    overrides = management.overrides(
        cli._parser().parse_args(args), config, direct().spec
    )
    held = runner.start(direct(), overrides=overrides)
    assert held.status == "paused"
    assert runner.resume(held.run_id).status == "paused"
    current = catalog()
    assert cli.main(args) == 0
    assert (
        json.loads(capsys.readouterr().out)["selected"]["selection"]["model"]
        == WORKER.model
    )
    assert runner.resume(held.run_id).status == "dry_run" and not fake.started


def test_terminal_progress_json_and_quiet(setup, monkeypatch, capsys):
    runner, fake, _ = setup
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", runner.database)
    monkeypatch.setattr(cli.RoutingConfig, "load", runner.services.registry)
    monkeypatch.setattr(cli.QuotaAdapter, "snapshot", Mock(side_effect=snapshot))
    monkeypatch.setattr(cli, "admission_catalog", lambda *_: catalog())
    monkeypatch.setattr(cli, "T3Adapter", lambda: fake)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True)
    task = runner.database.parent / "request.json"
    task.write_text(direct().model_dump_json(), encoding="utf-8")
    command = [
        "run",
        "--task",
        str(task),
        "--live",
        "--wait",
        "12h",
        "--model",
        WORKER.model,
    ]
    assert cli.main(command) == 0
    out = capsys.readouterr()
    assert "Worker-reported" in out.out and "COMPLETED" in out.out
    assert (
        "Checking quota" in out.err
        and "Dispatching" in out.err
        and "Verification" in out.err
    )
    assert cli.main([*command, "--json"]) == 0
    out = capsys.readouterr()
    data = json.loads(out.out)
    assert data["approval_wait_seconds"] == 43200 and not out.err
    assert cli.main(["status", data["run_id"], "--verbose"]) == 0
    assert "Options" in capsys.readouterr().out
    assert cli.main([*command, "--quiet"]) == 0
    out = capsys.readouterr()
    assert "COMPLETED" in out.out and not out.err
    before = len(fake.started)
    assert cli.main([*command, "--wait", "25h"]) == 2 and len(fake.started) == before


def delegated(**fields):
    return WorkflowRequest.model_validate(
        {
            "task": "Build two dependent sections",
            "project": ".",
            "mode": "delegated",
            **fields,
        }
    )


def make_plan(review=False, *, count=2):
    assessment = Assessment(
        category="coding",
        complexity="moderate",
        risk="low",
        required_capabilities=["code"],
        independent_review=review,
    )
    return ExecutionPlan(
        assessment=assessment,
        mode="delegated",
        rationale="Each section can be checked separately.",
        workers=[
            WorkItem(
                id=f"item-{idx}",
                instruction=f"Implement section {idx}",
                assessment=assessment,
                depends_on=[f"item-{idx - 1}"] if idx > 1 else [],
                acceptance_criteria=[f"Section {idx} works"],
            )
            for idx in reversed(range(1, count + 1))
        ],
    )


@pytest.mark.parametrize("mode", ["auto", "delegated"])
def test_planner_keeps_caller_floors_and_bootstraps_without_inference(mode):
    given = TaskSpec(
        category="coding",
        complexity="complex",
        risk="high",
        essential=True,
        context_tokens=64000,
        preferred_model=WORKER.model,
    )
    state = WorkflowState(
        run_id="offline", request=delegated(mode=mode, spec=given), dry_run=True
    )
    job = planning.planner_job(state)
    assert job.spec == TaskSpec(
        category="planning",
        complexity="complex",
        risk="high",
        essential=True,
        context_tokens=64000,
        required_capabilities=["reasoning"],
        independent_review=True,
    )
    assert job.approval_reason
    state.request.spec = None
    assert planning.planner_job(state).spec == TaskSpec(
        category="planning",
        complexity="moderate",
        risk="low",
        required_capabilities=["reasoning"],
    )


@pytest.mark.parametrize("source", ["caller", "overall", "worker"])
def test_whole_plan_floors_and_mandatory_review(source):
    given = TaskSpec(
        category="coding",
        essential=True,
        context_tokens=10000,
        required_capabilities=["code"],
    )
    plan = make_plan()
    plan.assessment = plan.assessment.model_copy(
        update={"required_capabilities": ["reasoning"]}
    )
    plan.workers[0].assessment = plan.workers[0].assessment.model_copy(
        update={"required_capabilities": ["analysis"]}
    )
    highest = {
        "caller": given,
        "overall": plan.assessment,
        "worker": plan.workers[0].assessment,
    }[source]
    highest.complexity = "complex"
    highest.risk = "high"
    state = WorkflowState(
        run_id="offline", request=delegated(spec=given), dry_run=True, plan=plan
    )
    assert planning.review_requested(state)
    for job in (planning.correction_job(state), planning.reviewer_job(state)):
        assert job.spec.complexity == "complex" and job.spec.risk == "high"
        assert job.spec.essential and job.spec.context_tokens == 10000
        expected = {"analysis", "code", "reasoning"}
        if job.kind == "reviewer":
            expected.add("review")
        assert set(job.spec.required_capabilities) == expected
    if source == "worker":
        other = planning.worker_job(state, plan.workers[1])
        assert other.spec.complexity == "moderate" and other.spec.risk == "low"


def test_high_risk_never_starts_with_zero_review_budget(setup):
    runner, fake, _ = setup
    request = direct(
        spec=TaskSpec(category="coding", risk="high"), limits=Limits(reviews=0)
    )
    result = runner.start(request, dry_run=False)
    assert result.status == "failed" and "review capacity" in result.reason
    assert not fake.started and not result.dispatches


def test_high_risk_requires_qualified_reviewer_even_without_review_flags(setup):
    runner, fake, _ = setup
    config = runner.services.registry()
    config.models[1] = ALTERNATIVE.model_copy(update={"max_risk": "medium"})
    request = direct(spec=TaskSpec(category="coding", risk="high"))
    preview = runner.start(request)
    assert (
        preview.status == "paused"
        and "qualified independent reviewer" in preview.reason
    )
    assert runner.resume(preview.run_id).status == "paused"
    paused = runner.start(request, dry_run=False)
    assert paused.approval_id == "worker:direct" and not fake.started
    held = runner.resume(paused.run_id, live=True, approve=paused.approval_id)
    assert held.status == "paused" and "qualified independent reviewer" in held.reason
    assert held.routes["reviewer"].rejected[0].admission.code == "risk"
    config.models[1] = ALTERNATIVE
    fake.output.side_effect = [{"passed": True, "summary": "Reviewed", "findings": []}]
    done = runner.resume(held.run_id, live=True)
    assert done.status == "completed" and done.reviews[0].passed
    assert fake.keys == ["worker:direct", "reviewer"]
    assert fake.started[-1].selection.model == ALTERNATIVE.model


def test_review_excludes_both_worker_and_different_correction_identity(setup):
    runner, fake, quota = setup
    quota.side_effect = lambda: snapshot(codex=0 if len(fake.started) == 1 else 80)
    fake.output.side_effect = [
        evidence("Task is complete", passed=False),
        evidence("Task is complete"),
    ]
    result = runner.start(
        direct(spec=TaskSpec(category="coding", independent_review=True)), dry_run=False
    )
    assert [r.selection.model for r in fake.started] == [
        WORKER.model,
        ALTERNATIVE.model,
    ]
    assert (
        result.status == "paused" and "qualified independent reviewer" in result.reason
    )
    assert not result.routes["reviewer"].selected and not result.reviews


def test_role_cli_graph_and_admission_match_with_worker_override(
    setup, monkeypatch, capsys
):
    runner, fake, _ = setup
    config = runner.services.registry()
    entries = []
    for profile, key in [(WORKER, "reasoningEffort"), (ALTERNATIVE, "thought_level")]:
        data = profile.model_dump()
        data.update(
            allowed_options={key: ["low", "medium", "high"]},
            default_options=[{"id": key, "value": "medium"}],
        )
        if profile == ALTERNATIVE:
            data["roles"] = {
                "planner": {"priority": 98, "effort": "high"},
                "reviewer": {"priority": 95, "effort": "medium"},
            }
        entries.append(ModelEntry.model_validate(data))
    config.models = entries
    current = catalog(*entries)
    runner = WorkflowRunner(
        replace(runner.services, catalog=lambda: current), runner.database
    )
    monkeypatch.setattr(cli.RoutingConfig, "load", runner.services.registry)
    monkeypatch.setattr(cli, "load_catalog", lambda _: current)
    task = runner.database.parent / "spec.json"
    task.write_text(direct().spec.model_dump_json(), encoding="utf-8")
    quota = runner.database.parent / "quota.json"
    quota.write_text(snapshot().model_dump_json(by_alias=True), encoding="utf-8")
    command = ["route", "--task", str(task), "--quota-json", str(quota)]
    flags = ["--model", WORKER.model, "--effort", "low"]
    overrides = management.overrides(
        cli._parser().parse_args(["run", "task", *flags]), config, direct().spec
    )
    fake.output.side_effect = [
        make_plan(review=True).model_dump(),
        evidence("Section 1 works", passed=False),
        evidence("Section 2 works"),
        evidence("Section 1 works", "Section 2 works"),
        {"passed": True, "summary": "Reviewed", "findings": []},
    ]
    state = runner.start(
        delegated(spec=direct().spec), overrides=overrides, dry_run=False
    )
    assert state.status == "completed"
    assert fake.keys == [
        "planner",
        "worker:item-1",
        "worker:item-2",
        "correction:1",
        "reviewer",
    ]
    for key, dispatched, effort in zip(
        fake.keys, fake.started, ["high", "low", "low", "low", "medium"], strict=True
    ):
        role = key.split(":")[0]
        worker = role in ("worker", "correction")
        args = [*command, "--role", role]
        assert cli.main(args + (flags if worker else [])) == 0
        choice = json.loads(capsys.readouterr().out)["selected"]["selection"]
        assert choice == dispatched.selection.model_dump(mode="json")
        assert choice["model"] == (WORKER if worker else ALTERNATIVE).model
        assert choice["options"][0]["value"] == effort
        check = state.admissions[key][0]
        assert check.admission.allowed and check.selection == dispatched.selection
        if not worker:
            assert cli.main([*args, *flags]) == 2
            assert "only to workers" in capsys.readouterr().err
    assert all(m.default_options[0].value == "medium" for m in entries)


def test_legacy_job_is_requalified_only_before_reservation(setup):
    runner, fake, _ = setup
    spec = TaskSpec(category="design", complexity="complex", risk="high")
    state = WorkflowState.model_validate(
        {
            "run_id": "legacy",
            "request": delegated(spec=spec).model_dump(),
            "dry_run": False,
            "phase": "dispatch",
            "job": {
                "key": "planner",
                "kind": "planner",
                "spec": {
                    "category": "planning",
                    "required_capabilities": ["reasoning"],
                },
            },
        }
    )
    journal = Mock()
    journal.records.return_value = {}
    nodes = workflow._Nodes(runner.database.parent, runner.services, journal)
    nodes.dispatch(state)
    assert state.phase == "route"
    original = state.job
    nodes.route(state)
    assert state.job.spec.risk == "high" and state.approval_id == "planner"
    state.job = original
    state.phase = "dispatch"
    state.status = "running"
    journal.records.return_value = {
        "planner": DispatchRecord.model_validate(
            {
                "title": "old planner",
                "selection": {
                    "provider_instance_id": WORKER.provider_instance_id,
                    "model": WORKER.model,
                },
                "result": {"state": "completed", "output": make_plan().model_dump()},
            }
        )
    }
    nodes.dispatch(state)
    assert state.phase == "collect" and state.dispatches["planner"].runtime_mode is None
    nodes.collect(state)
    assert state.plan and state.phase == "route" and not fake.started
    journal.reserve.assert_not_called()


def test_direct_execution_has_one_routed_agent_and_verification(setup):
    runner, fake, _ = setup
    result = runner.start(direct(), dry_run=False)
    assert result.status == "completed"
    assert fake.keys == ["worker:direct"]
    assert result.routes["worker:direct"].selected.selection.model == WORKER.model
    assert result.admissions["worker:direct"][0].admission.allowed
    assert result.dispatches["worker:direct"].result.thread.thread_id == "thread-1"
    assert result.dispatches["worker:direct"].result.reply is None
    assert result.verification[0].passed and result.verification[0].source == "worker"
    assert result.summary == "checked"


def test_planning_worker_dependencies_and_independent_review(setup, monkeypatch):
    runner, fake, _ = setup
    admission = Mock(wraps=workflow.check_admission)
    monkeypatch.setattr(workflow, "check_admission", admission)
    fake.output.side_effect = [
        make_plan(review=True).model_dump(),
        evidence("Section 1 works", detail="first"),
        evidence("Section 2 works"),
        {"summary": "Independent review passed", "passed": True, "findings": []},
    ]
    state = runner.start(delegated(), dry_run=False)
    assert state.status == "completed"
    assert fake.keys == ["planner", "worker:item-1", "worker:item-2", "reviewer"]
    assert "first" in fake.started[2].message
    assert [call.args[0].category for call in admission.call_args_list] == [
        "planning",
        "coding",
        "coding",
        "review",
    ]
    assert fake.started[0].selection.model == WORKER.model
    assert fake.started[-1].selection.model == ALTERNATIVE.model
    assert all(checks[-1].admission.allowed for checks in state.admissions.values())
    assert len(state.reviews) == 1 and "Independent review passed" in state.summary


def test_planner_pauses_when_its_admission_rejects_availability(setup):
    runner, fake, _ = setup
    svc = workflow.WorkflowServices(
        runner.services.registry,
        runner.services.quota,
        lambda: None,
        fake,
        delegation_blocker=None,
    )
    state = WorkflowRunner(svc, runner.database).start(delegated(), dry_run=False)
    assert state.status == "paused"
    assert not fake.started and not state.dispatches
    assert all(
        check.admission.code == "availability_unverified"
        for check in state.admissions["planner"]
    )


@pytest.mark.parametrize(
    "invalid",
    [
        "cycle",
        "unknown_dependency",
        "model_selection",
        "too_many",
        "missing_requirement",
        "invalid_id",
        "invalid_capability",
    ],
)
def test_invalid_planner_output_never_reaches_a_worker(setup, invalid):
    runner, fake, _ = setup
    proposal = make_plan(count=5 if invalid == "too_many" else 2).model_dump()
    request = delegated()
    if invalid == "cycle":
        proposal["workers"][-1]["depends_on"] = ["item-2"]
    elif invalid == "unknown_dependency":
        proposal["workers"][0]["depends_on"] = ["missing"]
    elif invalid == "model_selection":
        proposal["workers"][0]["assessment"]["preferred_model"] = "injected-model"
    elif invalid == "missing_requirement":
        request = delegated(acceptance_criteria=["Keep audited interface working"])
    elif invalid == "invalid_id":
        proposal["workers"][-1]["id"] = "bad/id"
    elif invalid == "invalid_capability":
        proposal["workers"][0]["assessment"]["required_capabilities"] = [
            "bad\x00capability"
        ]
    fake.output.side_effect = [proposal]
    state = runner.start(request, dry_run=False)
    assert state.status == "failed"
    assert "Invalid structured output" in state.reason
    assert fake.keys == ["planner"]


@pytest.fixture
def acceptance_plan():
    # Representative unsupported routing labels with abbreviated project prose.
    assessment = {
        "category": "acceptance_review",
        "complexity": "moderate",
        "risk": "low",
        "required_capabilities": [
            "read_only_git_inspection",
            "code_and_documentation_review",
            "technical_verification",
        ],
        "independent_review": False,
    }
    return {
        "assessment": assessment,
        "mode": "delegated",
        "rationale": "A single capable reviewer can inspect the entire diff.",
        "workers": [
            {
                "id": "acceptance-reviewer",
                "instruction": "Perform a bounded, strictly read-only acceptance review.",
                "assessment": dict(assessment),
                "depends_on": [],
                "acceptance_criteria": [
                    "Initial and final git status and in-memory diff digest recorded and confirmed identical."
                ],
                "approval_reason": None,
            }
        ],
        "approval_reason": None,
    }


def test_recorded_auto_plan_reports_every_unsupported_label(setup, acceptance_plan):
    runner, fake, _ = setup
    fake.output.side_effect = [acceptance_plan]
    state = runner.start(delegated(mode="auto"), dry_run=False)
    assert state.status == "failed" and fake.keys == ["planner"]
    assert state.plan is None
    assert "acceptance_review" in state.reason
    for cap in acceptance_plan["assessment"]["required_capabilities"]:
        assert cap in state.reason
    assert state.dispatches["planner"].result.output == acceptance_plan
    assert acceptance_plan["mode"] == "delegated"


@pytest.mark.parametrize("label", ["direct", "delegated"])
def test_auto_single_worker_routes_without_changing_receipt(
    setup, acceptance_plan, label
):
    runner, fake, _ = setup
    acceptance_plan["mode"] = label
    worker = acceptance_plan["workers"][0]
    for item in (acceptance_plan, worker):
        item["assessment"].update(category="review", required_capabilities=["review"])

    def respond(request):
        if request.title.endswith(" planner"):
            assert "direct requires exactly one worker" in request.message
            assert "delegated requires at least two workers" in request.message
            schema = json.loads(request.output_schema_path.read_text(encoding="utf-8"))
            fields = schema["$defs"]["Assessment"]["properties"]
            for choices in (
                fields["category"]["enum"],
                fields["required_capabilities"]["items"]["enum"],
            ):
                assert json.dumps(choices) in request.message
            assert fields["category"]["enum"] == ["coding", "planning", "review"]
            assert fields["required_capabilities"]["items"]["enum"] == [
                "code",
                "reasoning",
                "review",
            ]
            return acceptance_plan
        return evidence(*worker["acceptance_criteria"])

    fake.output.side_effect = respond
    state = runner.start(
        delegated(mode="auto", acceptance_criteria=worker["acceptance_criteria"]),
        dry_run=False,
    )
    assert state.status == "completed"
    assert state.plan.model_dump() == {**acceptance_plan, "mode": "direct"}
    assert state.dispatches["planner"].result.output["mode"] == label
    assert fake.keys == ["planner", "worker:acceptance-reviewer"]
    assert fake.started[1].selection.model == ALTERNATIVE.model
    assert state.admissions[fake.keys[1]][0].admission.allowed


@pytest.mark.parametrize(
    "mode,label",
    [("direct", "delegated"), ("delegated", "direct"), ("delegated", "delegated")],
)
def test_explicit_mode_never_rewritten(setup, mode, label):
    runner, fake, _ = setup
    proposal = make_plan().model_dump()
    proposal["workers"] = proposal["workers"][-1:]
    proposal["mode"] = label
    fake.output.side_effect = [proposal]
    state = runner.start(delegated(mode=mode, natural_language=True), dry_run=False)
    assert state.status == "failed" and fake.keys == ["planner"]
    assert f"caller requires {mode} mode" in fake.started[0].message


def test_impossible_delegated_limit_fails_before_planning(setup):
    runner, fake, _ = setup
    state = runner.start(delegated(limits=Limits(workers=1)), dry_run=False)
    assert state.status == "failed" and not fake.started


def test_fallback_is_readmitted_against_new_quota(setup):
    runner, fake, quota = setup
    quota.side_effect = [snapshot(), snapshot(codex=0), snapshot(codex=0)]
    state = runner.start(direct(), dry_run=False)
    assert state.status == "completed"
    assert state.routes["worker:direct"].selected.selection.model == WORKER.model
    assert fake.started[0].selection.model == ALTERNATIVE.model
    assert [item.admission.code for item in state.admissions["worker:direct"]] == [
        "quota_exhausted",
        "eligible",
    ]


def test_quota_exhaustion_and_resume_do_not_repeat_prior_workers(setup):
    runner, fake, quota = setup
    spent = False

    def quota_now():
        return snapshot(codex=0, antigravity=0) if spent else snapshot()

    def response(request):
        nonlocal spent
        if request.title.endswith(" planner"):
            return make_plan().model_dump()
        if request.title.endswith("worker:item-1"):
            spent = True
        return fake.worker_response(request)

    quota.side_effect = quota_now
    fake.output.side_effect = response
    paused = runner.start(delegated(), dry_run=False)
    assert paused.status == "paused" and "No eligible model" in paused.reason
    assert fake.keys == ["planner", "worker:item-1"]
    with pytest.raises(ValueError, match="explicit --live"):
        runner.resume(paused.run_id)
    spent = False
    done = runner.resume(paused.run_id, live=True)
    assert done.status == "completed"
    assert fake.keys == ["planner", "worker:item-1", "worker:item-2"]


def test_total_dispatch_cap_and_independent_review_limit(setup):
    runner, fake, _ = setup
    spec = TaskSpec(category="coding", independent_review=True)
    capped = runner.start(direct(spec=spec, limits=Limits(dispatches=1)), dry_run=False)
    assert capped.status == "failed" and "dispatch limit" in capped.reason
    assert fake.keys == ["worker:direct"]
    capped_reviews = runner.start(
        direct(spec=spec, limits=Limits(reviews=0)), dry_run=False
    )
    assert capped_reviews.status == "failed" and "zero reviews" in capped_reviews.reason
    assert fake.keys == ["worker:direct", "worker:direct"]


def test_requested_independent_review_can_fail(setup):
    runner, fake, _ = setup
    fake.output.side_effect = [
        evidence("Task is complete"),
        {"passed": False, "summary": "Review failed", "findings": ["Missing behavior"]},
    ]
    state = runner.start(
        direct(spec=TaskSpec(category="coding", independent_review=True)), dry_run=False
    )
    assert state.status == "failed" and "review" in state.reason
    assert fake.keys == ["worker:direct", "reviewer"]


def test_extra_review_requires_a_new_routed_dispatch_after_correction(setup):
    runner, fake, _ = setup
    fake.output.side_effect = [
        evidence("Task is complete"),
        {"passed": False, "summary": "Review failed", "findings": ["Missing behavior"]},
        evidence("Task is complete", detail="Corrected missing behavior"),
        {"passed": True, "summary": "Second review passed", "findings": []},
    ]
    state = runner.start(
        direct(
            spec=TaskSpec(category="coding", independent_review=True),
            limits=Limits(reviews=2),
        ),
        dry_run=False,
    )
    assert state.status == "completed"
    assert fake.keys == ["worker:direct", "reviewer", "correction:1", "reviewer:2"]
    assert state.admissions["reviewer:2"][0].admission.allowed


def test_local_verification_failure_triggers_one_routed_correction(setup, tmp_path):
    runner, fake, _ = setup
    marker = tmp_path / "report.txt"

    def response(request):
        if request.title.endswith("correction:1"):
            marker.write_text("verified content", encoding="utf-8")
        return fake.worker_response(request)

    fake.output.side_effect = response
    state = runner.start(
        direct(
            project=str(tmp_path),
            checks=[
                LocalCheck(kind="text_contains", path="report.txt", text="verified")
            ],
        ),
        dry_run=False,
    )
    assert state.status == "completed"
    assert fake.keys == ["worker:direct", "correction:1"]
    assert state.admissions["correction:1"][0].admission.allowed
    assert len(state.corrections) == 1 and state.verification[-1].source == "local"


def test_failed_verification_never_loops_past_the_correction_limit(setup):
    runner, fake, _ = setup
    fake.output.side_effect = [evidence("Task is complete", passed=False)] * 2
    state = runner.start(direct(), dry_run=False)
    assert fake.keys == ["worker:direct", "correction:1"]
    assert state.status == "failed" and "Verification failed" in state.reason


def test_local_checks_reject_paths_outside_the_target_project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    check = verify_local(str(root), LocalCheck(kind="path_exists", path="../outside"))
    assert not check.passed and "inside the target project" in check.detail


def test_approval_is_bound_to_the_paused_stage(setup):
    runner, fake, _ = setup
    state = runner.start(
        direct(approval_reason="The requested operation is destructive."), dry_run=False
    )
    assert state.status == "paused" and state.approval_id == "worker:direct"
    assert not fake.started
    with pytest.raises(ValueError, match="does not match"):
        runner.resume(state.run_id, live=True, approve="worker:other")
    assert runner.resume(state.run_id, live=True).status == "paused"
    done = runner.resume(state.run_id, live=True, approve=state.approval_id)
    assert done.status == "completed" and fake.keys == ["worker:direct"]


def test_reported_unexpected_scope_expansion_pauses_without_retry(setup):
    runner, fake, _ = setup
    fake.output.side_effect = [
        {
            **evidence(),
            "approval_reason": "The task needs permission to change another project.",
        }
    ]
    state = runner.start(direct(), dry_run=False)
    assert state.status == "paused" and "unplanned action" in state.reason
    assert runner.resume(state.run_id, live=True).status == "paused"
    assert fake.keys == ["worker:direct"]


def test_approval_is_persisted_without_dispatch_until_explicit_resume(setup):
    runner, fake, _ = setup
    paused = runner.start(direct(approval_reason="Critical operation"), dry_run=False)
    approved = runner.approve(paused.run_id, paused.approval_id)
    assert approved.status == "paused" and not fake.started
    assert run_status(paused.run_id, runner.database).approved_jobs == ["worker:direct"]
    assert runner.resume(paused.run_id, live=True).status == "completed"
    assert fake.keys == ["worker:direct"]


def test_cancel_with_active_intent_blocks_next_job_and_reports_unknown(setup):
    runner, fake, _ = setup
    cancellation = []

    def respond(request):
        if request.title.endswith(" planner"):
            run_id = request.title.split()[1]
            cancellation.append(cancel_run(run_id, runner.database))
            return make_plan().model_dump()
        pytest.fail("A cancelled workflow must not start a worker.")

    fake.output.side_effect = respond
    finished = runner.start(delegated(), dry_run=False)
    assert finished.status == "cancelled" and fake.keys == ["planner"]
    assert cancellation[0]["provider_termination"] == "unknown"
    assert not cancellation[0]["provider_cancellation_requested"]
    assert (
        cancel_run(finished.run_id, runner.database)["provider_termination"]
        == "confirmed_terminal"
    )


def thread_details(record, status, *, run_id="run-known", pending=0):
    return ThreadDetails(
        thread=ThreadStatus(
            thread_id="known",
            project_id="project",
            title=record.title,
            status=status,
            provider_instance_id=record.selection.provider_instance_id,
            model=record.selection.model,
            latest_run_id=run_id,
            pending_request_count=pending,
            runCount=1,
        ),
        messages=[],
        error=None,
    )


def test_ambiguous_dispatch_reconciles_matching_run_before_accepting_output(setup):
    runner, fake, _ = setup
    fake.read_run_output.side_effect = AdapterError(
        ProcessError(kind="missing_output", detail="No output yet.")
    )
    fake.output.side_effect = [
        ExecutionResult(
            state="ambiguous",
            thread=ThreadIdentity(
                thread_id="known", run_id="run-known", project_id="project"
            ),
        )
    ]
    paused = runner.start(direct(), dry_run=False)
    assert paused.status == "paused" and paused.phase == "reconcile"
    record = paused.dispatches["worker:direct"]
    fake.show.side_effect = [
        thread_details(record, "running"),
        thread_details(record, "completed", run_id="different"),
        thread_details(record, "completed"),
        thread_details(record, "completed"),
    ]
    assert "original run as running" in runner.resume(paused.run_id, live=True).reason
    assert "does not identify" in runner.resume(paused.run_id, live=True).reason
    assert (
        "Supply the original structured job result"
        in runner.resume(paused.run_id, live=True).reason
    )
    result = runner.resume(
        paused.run_id, live=True, recovery_output=evidence("Task is complete")
    )
    assert result.status == "completed" and fake.keys == ["worker:direct"]
    fake.show.assert_called_with("known", messages=0)
    fake.read_run_output.assert_called_once_with("known", "run-known")


def interrupted():
    return ExecutionResult(
        state="needs_input",
        status="waiting",
        thread=ThreadIdentity(
            thread_id="known", run_id="run-known", project_id="project"
        ),
    )


@pytest.mark.parametrize("initial", ["submitted", "needs_input"])
def test_automatic_continuation_keeps_lock_and_receipt(setup, monkeypatch, initial):
    runner, fake, _ = setup
    fake.output.side_effect = [interrupted().model_copy(update={"state": initial})]
    statuses = iter(["waiting", "running", "completed"])

    def show(thread_id, messages):
        state = list_runs(runner.database)[0]
        record = state.dispatches["worker:direct"]
        assert record.result.thread.thread_id == thread_id == "known"
        with pytest.raises(ValueError, match="active coordinator"):
            runner.resume(state.run_id, live=True)
        status = next(statuses)
        return thread_details(record, status, pending=int(status == "waiting"))

    fake.show.side_effect = show
    fake.read_run_output.return_value = evidence("Task is complete")
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 5, 10]
    monkeypatch.setattr(workflow, "time", clock)
    state = runner.start(direct(), dry_run=False, trust_mode="trusted")
    assert state.status == "completed" and state.unattended
    assert state.approval_wait_seconds == 28800
    assert clock.sleep.call_count == 2
    assert fake.keys == ["worker:direct"]
    fake.read_run_output.assert_called_once_with("known", "run-known")


def test_timeout_and_manual_resume_preserve_preference(setup, monkeypatch):
    runner, fake, _ = setup
    runner.services.registry().policy.interactive_wait_seconds = 3
    fake.output.side_effect = [interrupted()]

    def waiting(*args, **kwargs):
        return thread_details(
            list_runs(runner.database)[0].dispatches["worker:direct"],
            "waiting",
            pending=1,
        )

    fake.show.side_effect = waiting
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 3, 5, 5]
    monkeypatch.setattr(workflow, "time", clock)
    state = runner.start(
        direct(), dry_run=False, trust_mode="trusted", unattended=False
    )
    assert state.status == "paused" and "timed out" in state.reason
    clock.sleep.assert_called_once_with(3)
    fake.show.side_effect = None
    fake.show.return_value = thread_details(
        state.dispatches["worker:direct"], "completed"
    )
    fake.read_run_output.return_value = evidence("Task is complete")
    done = runner.resume(state.run_id, live=True)
    assert done.status == "completed" and not done.unattended
    assert done.approval_wait_seconds == 3 and fake.keys == ["worker:direct"]
    old = done.model_dump(
        exclude={"unattended", "approval_wait_seconds", "trust_mode", "overrides"}
    )
    old["dispatches"]["worker:direct"].pop("runtime_mode")
    old["dispatches"]["worker:direct"].pop("recovered")
    restored = type(done).model_validate(old)
    assert restored.unattended and restored.trust_mode == "strict"


@pytest.mark.parametrize(
    "status", ["failed", "cancelled", "interrupted", "rolled_back"]
)
def test_automatic_continuation_stops_at_terminal_failure(setup, status):
    runner, fake, _ = setup
    fake.output.side_effect = [interrupted()]
    fake.show.side_effect = lambda *a, **k: thread_details(
        list_runs(runner.database)[0].dispatches["worker:direct"], status
    )
    state = runner.start(direct(), dry_run=False, trust_mode="trusted")
    assert state.status == "failed" and fake.keys == ["worker:direct"]
    fake.read_run_output.assert_not_called()


def test_cli_wait_preference():
    parser = cli._parser()
    for flags, expected in [
        ([], True),
        (["--interactive"], False),
        (["--unattended"], True),
    ]:
        assert (
            parser.parse_args(["run", "task", "--live", *flags]).unattended is expected
        )
    with pytest.raises(SystemExit):
        parser.parse_args(["run", "task", "--interactive", "--unattended"])


def test_recover_planner_then_reviewer_without_repeating_dispatch(setup):
    runner, fake, _ = setup
    proposal = make_plan(review=True).model_dump()
    proposal["workers"] = proposal["workers"][-1:]
    review = {"passed": True, "summary": "Verified", "findings": []}
    fake.output.side_effect = [
        interrupted(),
        evidence("Section 1 works"),
        interrupted(),
    ]
    fake.read_run_output.side_effect = [proposal, review]
    state = runner.start(delegated(mode="auto"), dry_run=False)
    fake.show.return_value = thread_details(state.dispatches["planner"], "completed")
    state = runner.resume(state.run_id, live=True)
    assert state.plan.mode == "direct"
    assert state.dispatches["planner"].result.output == proposal
    assert state.status == "paused" and state.job.key == "reviewer"
    fake.show.return_value = thread_details(state.dispatches["reviewer"], "completed")
    done = runner.resume(state.run_id, live=True)
    assert done.status == "completed" and done.reviews[0].passed
    assert fake.keys == ["planner", "worker:item-1", "reviewer"]
    assert fake.read_run_output.call_count == 2
    with pytest.raises(ValueError, match="already completed"):
        runner.resume(state.run_id, live=True)
    assert len(fake.started) == 3


def test_wait_for_approval_then_recover_worker_after_missing_output(setup):
    runner, fake, _ = setup
    fake.output.side_effect = [interrupted()]
    state = runner.start(direct(), dry_run=False)
    record = state.dispatches["worker:direct"]
    fake.show.side_effect = [
        thread_details(record, "waiting", pending=1),
        thread_details(record, "running"),
        thread_details(record, "completed"),
        thread_details(record, "completed"),
    ]
    fake.read_run_output.side_effect = [
        AdapterError(ProcessError(kind="missing_output", detail="No output yet.")),
        evidence("Task is complete"),
    ]
    for reason in ("human intervention", "running", "No output yet"):
        paused = runner.resume(state.run_id, live=True)
        assert paused.status == "paused" and reason in paused.reason
        assert paused.dispatches["worker:direct"].result == record.result
    assert fake.read_run_output.call_count == 1
    assert runner.resume(state.run_id, live=True).status == "completed"
    assert fake.keys == ["worker:direct"]


@pytest.mark.parametrize(
    "output", [None, {"summary": "partial"}, evidence("wrong criterion")]
)
def test_invalid_recovery_cannot_replace_worker_receipt(setup, output):
    runner, fake, _ = setup
    fake.output.side_effect = [interrupted()]
    state = runner.start(direct(), dry_run=False)
    record = state.dispatches["worker:direct"]
    fake.show.return_value = thread_details(record, "completed")
    fake.read_run_output.return_value = output
    paused = runner.resume(state.run_id, live=True)
    assert paused.status == "paused" and "job schema" in paused.reason
    assert paused.dispatches["worker:direct"].result == record.result
    assert fake.keys == ["worker:direct"]


def test_recovery_rechecks_planner_contract(setup, acceptance_plan):
    runner, fake, _ = setup
    fake.output.side_effect = [interrupted()]
    state = runner.start(delegated(mode="auto"), dry_run=False)
    fake.show.return_value = thread_details(state.dispatches["planner"], "completed")
    fake.read_run_output.return_value = acceptance_plan
    paused = runner.resume(state.run_id, live=True)
    assert paused.status == "paused" and paused.plan is None
    assert fake.keys == ["planner"]


@pytest.mark.parametrize("kind", ["authorization", "timeout", "thread_not_found"])
def test_recovery_read_failure_holds_the_original_dispatch(setup, kind):
    runner, fake, _ = setup
    fake.output.side_effect = [interrupted()]
    state = runner.start(direct(), dry_run=False)
    record = state.dispatches["worker:direct"]
    error = AdapterError(ProcessError(kind=kind, detail="Read unavailable."))
    if kind == "thread_not_found":
        fake.show.side_effect = error
    else:
        fake.show.return_value = thread_details(record, "completed")
        fake.read_run_output.side_effect = error
    paused = runner.resume(state.run_id, live=True)
    assert paused.status == "paused" and paused.phase == "reconcile"
    assert "Read unavailable" in paused.reason
    assert paused.dispatches["worker:direct"] == record
    assert fake.read_run_output.call_count == (0 if kind == "thread_not_found" else 1)
    assert fake.keys == ["worker:direct"]


def test_recovered_receipt_survives_interrupted_checkpoint(setup, monkeypatch):
    runner, fake, _ = setup
    fake.output.side_effect = [interrupted()]
    state = runner.start(direct(), dry_run=False)
    fake.show.return_value = thread_details(
        state.dispatches["worker:direct"], "completed"
    )
    fake.read_run_output.return_value = evidence("Task is complete")
    save = workflow.DispatchJournal.save_receipt

    def crash(journal, run_id, key, record):
        save(journal, run_id, key, record)
        raise RuntimeError("interrupted recovery")

    monkeypatch.setattr(workflow.DispatchJournal, "save_receipt", crash)
    with pytest.raises(RuntimeError, match="interrupted recovery"):
        runner.resume(state.run_id, live=True)
    reopened = WorkflowRunner(runner.services, runner.database)
    done = reopened.resume(state.run_id, live=True)
    assert done.status == "completed" and fake.keys == ["worker:direct"]
    fake.show.assert_called_once()
    fake.read_run_output.assert_called_once_with("known", "run-known")


def test_crash_after_intent_never_resubmits_after_reopening_sqlite(setup, monkeypatch):
    runner, fake, _ = setup
    monkeypatch.setattr(T3Adapter, "list_threads", Mock(return_value=[]))
    monkeypatch.setattr(T3Adapter, "start", fake.start)
    monkeypatch.setattr(T3Adapter, "show", fake.show)
    monkeypatch.setattr(workflow.t3_mcp, "project_id", lambda _: "project")
    monkeypatch.setattr(workflow.t3_mcp, "launch_mode", lambda *_: "auto")
    runner = WorkflowRunner(replace(runner.services, t3=T3Adapter()), runner.database)
    fake.output.side_effect = RuntimeError("crash after external submission")
    with pytest.raises(RuntimeError, match="crash after external submission"):
        runner.start(direct(), dry_run=False, trust_mode="trusted")
    (old,) = list_runs(runner.database)
    assert old.status == "running" and old.dispatches["worker:direct"].result is None
    assert old.dispatches["worker:direct"].expected_project_id == "project"
    reopened = WorkflowRunner(runner.services, runner.database)
    state = reopened.resume(old.run_id, live=True)
    assert state.status == "paused" and "no thread ID" in state.reason
    assert run_status(old.run_id, runner.database).status == "paused"
    fake.show.return_value = thread_details(
        state.dispatches["worker:direct"], "completed"
    )
    for wrong in ("unrelated", None):
        fake.show.return_value.thread.project_id = wrong
        held = reopened.resume(
            old.run_id,
            live=True,
            recovery_thread_id="known",
            recovery_output=evidence("Task is complete"),
        )
        assert (
            held.status == "paused" and held.dispatches["worker:direct"].result is None
        )
    fake.show.return_value.thread.project_id = "project"
    done = reopened.resume(
        old.run_id,
        live=True,
        recovery_thread_id="known",
        recovery_output=evidence("Task is complete"),
    )
    assert done.status == "completed" and fake.keys == ["worker:direct"]


def test_mismatched_selection_cannot_be_overridden_by_manual_recovery(setup):
    runner, fake, _ = setup
    fake.output.side_effect = [
        ExecutionResult(
            state="ambiguous",
            thread=ThreadIdentity(
                thread_id="known", project_id="project", run_id="run-known"
            ),
            error=ProcessError(
                kind="selection_mismatch", detail="Different model options."
            ),
        )
    ]
    held = runner.start(direct(), dry_run=False)
    assert held.status == "paused"
    again = runner.resume(
        held.run_id, live=True, recovery_output=evidence("Task is complete")
    )
    assert again.status == "paused" and "Different model options" in again.reason
    fake.show.assert_not_called()
    assert fake.keys == ["worker:direct"]


def test_legacy_intent_missing_project_never_binds_to_user_supplied_thread(setup):
    runner, fake, _ = setup
    fake.output.side_effect = RuntimeError("interrupted")
    with pytest.raises(RuntimeError):
        runner.start(direct(), dry_run=False)
    (old,) = list_runs(runner.database)
    record = old.dispatches["worker:direct"]
    legacy = record.model_dump(
        exclude={"expected_project_id", "runtime_mode", "recovered"}
    )
    assert type(record).model_validate(legacy).expected_project_id is None
    runner.resume(old.run_id, live=True)
    held = runner.resume(
        old.run_id,
        live=True,
        recovery_thread_id="known",
        recovery_output=evidence("Task is complete"),
    )
    assert held.status == "paused" and "project identity" in held.reason
    fake.show.assert_not_called()
    assert fake.keys == ["worker:direct"]


def test_crash_after_receipt_reuses_the_saved_result(setup, monkeypatch):
    runner, fake, _ = setup
    original = workflow.DispatchJournal.save_receipt

    def save_then_crash(journal, run_id, key, record):
        original(journal, run_id, key, record)
        raise RuntimeError("checkpoint interrupted after receipt")

    monkeypatch.setattr(workflow.DispatchJournal, "save_receipt", save_then_crash)
    with pytest.raises(RuntimeError, match="checkpoint interrupted after receipt"):
        runner.start(direct(), dry_run=False)
    (state,) = list_runs(runner.database)
    assert state.dispatches["worker:direct"].result.state == "completed"
    done = runner.resume(state.run_id, live=True)
    assert done.status == "completed" and fake.keys == ["worker:direct"]


def test_resume_cannot_use_another_coordinators_checkpoint(setup):
    runner, fake, _ = setup
    state = runner.start(direct(approval_reason="Special approval"), dry_run=False)
    with (
        run_lock(runner.database, state.run_id),
        pytest.raises(ValueError, match="active coordinator"),
    ):
        runner.resume(state.run_id, live=True, approve=state.approval_id)
    assert not fake.started


def test_dry_runs_preview_worker_and_planner_routes_without_inference(setup):
    runner, fake, _ = setup
    planned = runner.start(delegated(), plan=make_plan(review=True))
    pending = runner.start(delegated())
    assert planned.status == pending.status == "dry_run"
    assert list(planned.routes) == ["worker:item-1", "worker:item-2", "reviewer"]
    assert list(pending.routes) == ["planner"]
    assert not planned.verification and not planned.dispatches
    assert not fake.started


def test_real_t3_live_is_blocked_even_when_registry_and_quota_are_available(
    setup, monkeypatch
):
    runner, _, quota = setup
    start = Mock(side_effect=AssertionError("No live inference"))
    monkeypatch.setattr(T3Adapter, "start", start)
    services = workflow.WorkflowServices(
        runner.services.registry, quota, catalog, T3Adapter(), delegation_blocker=None
    )
    strict = WorkflowRunner(services, runner.database)
    state = strict.start(direct(), dry_run=False, trust_mode="strict")
    assert state.status == "paused" and "delegation" in state.reason
    assert strict.resume(state.run_id, live=True).trust_mode == "strict"
    assert not state.dispatches
    start.assert_not_called()
    quota.assert_not_called()


@pytest.mark.parametrize("driver", ["opencode", "codex"])
def test_go_launch_requires_admission_before_access(
    setup, tmp_path, monkeypatch, driver
):
    runner, _, quota = setup
    go = make_model(
        "opencode", "opencode-go/glm-5.3", "opencode_go", "opencode-go", ["coding"]
    )
    runner.services.registry.return_value = RoutingConfig(models=[go])
    snapshot_go = snapshot()
    pool = snapshot_go.providers.pop("codex")
    pool.pools[0].pool = go.quota_pool
    pool.pools[0].credits = pool.pools[0].provider_reported = None
    pool.pools[0].quota_windows[0].provider_status = "ok"
    snapshot_go.providers["opencode_go"] = pool
    quota.side_effect = lambda: snapshot_go
    current = catalog()
    provider = current.providers[0]
    provider.provider_instance_id = go.provider_instance_id
    provider.driver_kind = driver
    provider.models[0].id = go.model
    runner = WorkflowRunner(
        replace(runner.services, t3=T3Adapter(), catalog=lambda: current),
        runner.database,
    )
    mcp = workflow.t3_mcp
    monkeypatch.setattr(mcp, "STATE_DIR", tmp_path)
    monkeypatch.setattr(mcp, "_protect", lambda data, **kw: data)
    monkeypatch.setattr(mcp, "_authorize", lambda scope: "go-token")
    mcp.manage_launch_grant("opencode-go", revoke=False)
    monkeypatch.setattr(mcp, "project_id", lambda _: "project")
    monkeypatch.setattr(T3Adapter, "list_threads", Mock(return_value=[]))

    def launch(token, name, args):
        state = list_runs(runner.database)[0]
        record = state.dispatches["worker:direct"]
        assert record.runtime_mode == "full-access" and record.result is None
        assert record.expected_project_id == "project"
        assert token == "go-token" and name == "t3_thread_launch"
        assert args["runtimeMode"] == "full-access" and args["title"] == record.title
        return {
            "projectId": "project",
            "threadId": "known",
            "runId": "run-known",
            "modelSelection": args["modelSelection"],
            "status": "running",
        }

    call = Mock(side_effect=launch)
    monkeypatch.setattr(mcp, "_call_tool", call)

    def show(*a, **k):
        record = list_runs(runner.database)[0].dispatches["worker:direct"]
        assert record.result.thread.run_id == "run-known"
        details = thread_details(record, "completed")
        details.thread.project_id = "project"
        return details

    monkeypatch.setattr(T3Adapter, "show", show)
    monkeypatch.setattr(
        T3Adapter, "read_run_output", Mock(return_value=evidence("Task is complete"))
    )
    state = runner.start(direct(), dry_run=False, trust_mode="trusted")
    if driver == "opencode":
        assert state.status == "completed", state.reason
        call.assert_called_once()
    else:
        assert state.status == "paused" and not state.dispatches
        call.assert_not_called()


def test_trusted_t3_routes_every_stage_with_behavioral_constraints(setup, monkeypatch):
    monkeypatch.setattr(workflow.t3_mcp, "project_id", lambda _: "project")
    monkeypatch.setattr(workflow.t3_mcp, "launch_mode", lambda *_: "auto")
    runner, fake, _ = setup
    read = Mock(return_value=[])
    monkeypatch.setattr(T3Adapter, "list_threads", read)
    monkeypatch.setattr(T3Adapter, "start", fake.start)
    fake.output.side_effect = [
        make_plan(review=True).model_dump(),
        evidence("Section 1 works", passed=False),
        evidence("Section 2 works"),
        evidence("Section 1 works", "Section 2 works"),
        {"summary": "Independent review passed", "passed": True, "findings": []},
    ]
    trusted = WorkflowRunner(
        replace(
            runner.services, t3=T3Adapter(), delegation_blocker=workflow.LIVE_BLOCKER
        ),
        runner.database,
    )
    state = trusted.start(delegated(), dry_run=False, trust_mode="trusted")
    assert state.status == "completed" and state.trust_mode == "trusted"
    assert fake.keys == [
        "planner",
        "worker:item-1",
        "worker:item-2",
        "correction:1",
        "reviewer",
    ]
    assert read.call_count == len(fake.keys)
    assert all(checks[-1].admission.allowed for checks in state.admissions.values())
    for request in fake.started:
        assert request.runtime_mode == "auto"
        assert "t3_submit_output" in request.message
        for control in (
            "Do not independently delegate work",
            "invoke subagents or other AI models",
            "launch external AI agent CLIs",
            "substitute the assigned model",
            "Return work to Strategist for further routing",
            "Do not perform destructive or out-of-scope actions",
            "use paid overage, commit, or push",
        ):
            assert control in request.message


def test_trusted_t3_rechecks_billing_quota_and_host_before_reserving(
    setup, monkeypatch
):
    monkeypatch.setattr(workflow.t3_mcp, "project_id", lambda _: "project")
    monkeypatch.setattr(workflow.t3_mcp, "launch_mode", lambda *_: "auto")
    runner, fake, quota = setup
    read = Mock(
        side_effect=AdapterError(
            ProcessError(kind="nonzero_exit", detail="Host unavailable.")
        )
    )
    monkeypatch.setattr(T3Adapter, "list_threads", read)
    monkeypatch.setattr(T3Adapter, "start", fake.start)
    config = RoutingConfig(
        models=[WORKER.model_copy(update={"billing_verified": False})]
    )
    runner.services.registry.return_value = config
    trusted = WorkflowRunner(replace(runner.services, t3=T3Adapter()), runner.database)
    state = trusted.start(direct(), dry_run=False, trust_mode="trusted")
    assert state.status == "paused" and not state.dispatches and not read.called
    assert state.routes["worker:direct"].rejected[0].admission.code == "billing"

    config.models = [WORKER]
    quota.side_effect = lambda: snapshot(codex=0)
    state = trusted.resume(state.run_id, live=True)
    assert state.trust_mode == "trusted"
    assert state.routes["worker:direct"].rejected[0].admission.code == "quota_exhausted"
    assert not state.dispatches and not read.called

    quota.side_effect = snapshot
    state = trusted.resume(state.run_id, live=True)
    assert state.status == "paused" and state.reason == "Host unavailable."
    assert not state.dispatches and not fake.started
    read.side_effect = None
    state = trusted.resume(state.run_id, live=True)
    assert state.status == "completed" and state.trust_mode == "trusted"
    assert len(fake.started) == 1


def test_catalog_refresh_is_rechecked_between_jobs_and_on_resume(
    setup, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(workflow.t3_mcp, "project_id", lambda _: "project")
    monkeypatch.setattr(workflow.t3_mcp, "launch_mode", lambda *_: "auto")
    runner, fake, _ = setup
    cache = tmp_path / "capabilities.json"
    monkeypatch.setattr(discovery, "CACHED_CATALOG", cache)
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", runner.database)
    monkeypatch.setattr(cli.RoutingConfig, "load", runner.services.registry)
    monkeypatch.setattr(cli.QuotaAdapter, "snapshot", Mock(side_effect=snapshot))
    monkeypatch.setattr(T3Adapter, "list_threads", Mock(return_value=[]))
    fresh = catalog().model_dump(exclude={"captured_at", "source"}, by_alias=True)
    read = Mock(
        side_effect=[
            fresh,
            discovery.CatalogError("T3 unavailable."),
            fresh,
            fresh,
            fresh,
            fresh,
        ]
    )
    monkeypatch.setattr(discovery, "read_capabilities", read)
    fake.output.side_effect = [
        make_plan(review=True).model_dump(),
        evidence("Section 1 works", passed=False),
        evidence("Section 2 works"),
        evidence("Section 1 works", "Section 2 works"),
        {"summary": "Reviewed", "passed": True, "findings": []},
    ]

    def dispatch(request):
        assert discovery.load_catalog().captured_at > datetime.now(UTC) - timedelta(
            minutes=5
        )
        expired = discovery.load_catalog()
        expired.captured_at -= timedelta(minutes=6)
        cache.write_text(expired.model_dump_json(), encoding="utf-8")
        return fake.start(request)

    monkeypatch.setattr(T3Adapter, "start", Mock(side_effect=dispatch))
    assert cli.main(["run", "Test refresh", "--mode", "delegated", "--live"]) == 3
    paused = json.loads(capsys.readouterr().out)
    assert "T3 unavailable" in paused["reason"]
    assert list(paused["dispatches"]) == ["planner"]
    assert cli.main(["resume", paused["run_id"], "--live"]) == 0
    completed = json.loads(capsys.readouterr().out)
    assert completed["status"] == "completed"
    assert fake.keys == [
        "planner",
        "worker:item-1",
        "worker:item-2",
        "correction:1",
        "reviewer",
    ]
    assert read.call_count == 6
    assert all(
        checks[-1]["admission"]["allowed"]
        for checks in completed["admissions"].values()
    )


def test_cli_runs_status_list_resume_and_default_dry_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", tmp_path / "cli.sqlite")
    start = Mock(side_effect=AssertionError("No live inference"))
    monkeypatch.setattr(T3Adapter, "start", start)
    monkeypatch.setattr(cli, "load_catalog", Mock(return_value=None))
    monkeypatch.setattr(cli, "admission_catalog", Mock(return_value=None))
    monkeypatch.setattr(T3Adapter, "list_threads", Mock(return_value=[]))
    monkeypatch.setattr(cli.QuotaAdapter, "snapshot", Mock(side_effect=snapshot))
    task = tmp_path / "request.json"
    task.write_text(direct().model_dump_json(), encoding="utf-8")
    quotas = tmp_path / "quota.json"
    quotas.write_text(snapshot().model_dump_json(by_alias=True), encoding="utf-8-sig")
    assert cli.main(["run", "--task", str(task), "--quota-json", str(quotas)]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["status"] == "dry_run"
    assert cli.main(["run", "--task", str(task), "--live"]) == 3
    live = json.loads(capsys.readouterr().out)
    assert (
        live["status"] == "paused"
        and not live["dispatches"]
        and live["trust_mode"] == "trusted"
    )
    assert cli.main(["run", "Strict acceptance check", "--live", "--strict"]) == 3
    strict = json.loads(capsys.readouterr().out)
    assert strict["trust_mode"] == "strict" and "delegation" in strict["reason"]
    assert cli.main(["status", live["run_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert cli.main(["resume", live["run_id"], "--live"]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert cli.main(["runs"]) == 0
    assert {item["run_id"] for item in json.loads(capsys.readouterr().out)} == {
        live["run_id"],
        dry["run_id"],
        strict["run_id"],
    }
    start.assert_not_called()


def test_direct_request_requires_structured_acceptance_criteria():
    with pytest.raises(ValidationError, match="Direct mode requires"):
        WorkflowRequest(task="Incomplete request", project=".")
