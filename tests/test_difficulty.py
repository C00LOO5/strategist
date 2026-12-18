"""Offline difficulty policy, graph, admission and receipt regressions."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
import test_router as fixtures
import test_workflow as wf
from pydantic import ValidationError

from strategist import cli, management, output
from strategist.adapters.t3_catalog import T3Catalog
from strategist.graph import planning, workflow
from strategist.graph.models import (
    ExecutionPlan,
    Limits,
    WorkflowRequest,
    WorkflowState,
)
from strategist.graph.runner import WorkflowRunner, run_status
from strategist.routing.registry import ModelIdentity, Overrides, RoutingConfig
from strategist.routing.router import check_admission, route
from strategist.schemas import TaskSpec

QUOTAS = [(100, 100, 100), (23, 100, 69), (60, 20, 80), (15, 15, 80), (5, 5, 5)]
LUNA = "gpt-6-luna"
TERRA = "gpt-6.1-terra"
HYDROGEN = "gemini-4-hydrogen"
HAIKU = "opencode-go/claude-haiku-5-5"
GLM = "opencode-go/glm-5.4"
KIMI = "opencode-go/kimi-k3.1-pro"
SOL = "gpt-6.2-sol"
SOL61 = "gpt-6.1-sol"
ASTRA = "gpt-6.3-astra"
ASTRA62 = "gpt-6.2-astra"
REVIEW = {"passed": True, "summary": "Checked", "findings": []}


def quota(pcts=QUOTAS[0]):
    names = [
        ("codex", "codex"),
        ("antigravity", "gemini-models"),
        ("opencode_go", "opencode-go"),
    ]
    q = fixtures.snapshot(
        **{
            key: fixtures.provider([fixtures.pool(name, pct)])
            for (key, name), pct in zip(names, pcts, strict=True)
        }
    )
    q.generated_at = datetime.now(UTC)
    for provider in q.providers.values():
        provider.retrieved_at = q.generated_at
    return q


@pytest.fixture
def config(confirmed_registry):
    return RoutingConfig.load(confirmed_registry)


@pytest.fixture
def graph(config, tmp_path):
    fake = wf.FakeT3()
    services = workflow.WorkflowServices(
        lambda: config,
        quota,
        lambda: fixtures.catalog(*config.models, timestamp=datetime.now(UTC)),
        fake,
        delegation_blocker=None,
    )
    return WorkflowRunner(services, tmp_path / "difficulty.sqlite"), fake


def choose(config, level, role="planner", *, task=None, q=None, catalog=None, **kwargs):
    task = task or TaskSpec(category="coding", required_capabilities=["code"])
    if role == "planner":
        task = planning.planner_spec(task)
    elif role == "reviewer":
        task = planning.reviewer_spec(task)
    return route(
        task,
        config,
        q or quota(),
        config.policy,
        preset=config.preset(level),
        role=role,
        catalog=catalog
        or fixtures.catalog(*config.models, timestamp=datetime.now(UTC)),
        **kwargs,
    )


@pytest.mark.parametrize("level", range(6))
@pytest.mark.parametrize("scenario", range(5))
def test_offline_presets(config, level, scenario):
    planners = [
        [LUNA, HYDROGEN, SOL, SOL, ASTRA62, ASTRA],
        [HYDROGEN, HYDROGEN, KIMI, KIMI, GLM, GLM],
        [LUNA, TERRA, SOL, SOL, ASTRA62, ASTRA],
        [HAIKU, HAIKU, KIMI, KIMI, GLM, GLM],
        [None] * 6,
    ]
    primary = [SOL61, SOL61, KIMI, KIMI, ASTRA, ASTRA]
    reviewers = [primary, [KIMI] * 6, primary, [KIMI] * 6, [None] * 6]
    for role, expected in [("planner", planners), ("reviewer", reviewers)]:
        result = choose(config, level, role, q=quota(QUOTAS[scenario]))
        assert (
            result.selected.selection.model if result.selected else None
        ) == expected[scenario][level]
        assert result.difficulty == level
        if result.selected:
            assert "choice" in result.selected.reason


def test_all_preset_choices_and_public_defaults(config):
    public = RoutingConfig.load()
    assert len(public.presets) == 6 and public.presets == config.presets
    assert all(not m.enabled and not m.billing_verified for m in public.models)
    assert not choose(public, 2).selected
    for p in config.presets:
        for role in ("planner", "reviewer"):
            decision = choose(config, p.level, role)
            for candidate, choice in zip(
                p.choices(role), [decision.selected, *decision.fallbacks]
            ):
                assert (candidate.instance, candidate.model) == (
                    choice.selection.provider_instance_id,
                    choice.selection.model,
                )
                assert any(
                    opt.value == candidate.effort for opt in choice.selection.options
                )
    old = RoutingConfig.model_validate({"models": []})
    assert old.policy.default_difficulty == 2 and not old.presets
    state = WorkflowState.model_validate(
        {"run_id": "old", "request": wf.direct(), "dry_run": True}
    )
    assert state.preset is None and state.difficulty is None


@pytest.mark.parametrize("value", [-1, 6, True, "2", 2.5])
def test_bad_difficulty(config, value):
    with pytest.raises(ValidationError):
        WorkflowRequest(task="test", project=".", mode="auto", difficulty=value)
    with pytest.raises(ValidationError):
        type(config.policy).model_validate({"default_difficulty": value})


def test_config_cli_and_structured_task(confirmed_registry, capsys, tmp_path):
    args = ["--registry", str(confirmed_registry), "--json"]
    assert cli.main(["config", "set", "default_difficulty", "0", *args]) == 0
    assert json.loads(capsys.readouterr().out) == {"default_difficulty": 0}
    before = confirmed_registry.read_bytes()
    for bad in ("-1", "6", "2.0", "1h", "02"):
        assert cli.main(["config", "set", "default_difficulty", bad, *args]) == 2
        assert confirmed_registry.read_bytes() == before
        with pytest.raises(SystemExit):
            cli._parser().parse_args(["run", "task", "--difficulty", bad])
    capsys.readouterr()
    assert cli.main(["config", "presets", "3", *args]) == 0
    info = json.loads(capsys.readouterr().out)
    assert (
        info["default_difficulty"] == 0
        and info["presets"][0]["planner"][0]["model"] == SOL
    )
    path = tmp_path / "task.yaml"
    path.write_text("task: Test\nmode: auto\ndifficulty: 5\n", encoding="utf-8")
    request = ["run", "--task", str(path)]
    assert cli._request(cli._parser().parse_args(request)).difficulty == 5
    assert (
        cli._request(
            cli._parser().parse_args([*request, "--difficulty", "1"])
        ).difficulty
        == 1
    )


def test_preset_text_and_reset_scope(confirmed_registry, capsys):
    def command(*args):
        assert cli.main(["config", *args, "--registry", str(confirmed_registry)]) == 0
        return capsys.readouterr().out

    before = RoutingConfig.load(confirmed_registry)
    command("set", "default_difficulty", "0")
    command("set", "quality_at", "60")
    command("reset", "--all")
    edited = RoutingConfig.load(confirmed_registry)
    assert edited.policy.default_difficulty == 0 and edited.policy.quality_at == 50
    assert edited.presets == before.presets and edited.models == before.models
    all_presets = command("presets")
    assert "Default difficulty 0" in all_presets and "5 Very complex" in all_presets
    easy = command("presets", "0")
    assert "0 Easy" in easy and "1 Straightforward" not in easy
    assert "codex:codex:gpt-6-luna (low)" in easy
    assert "opencode_go:opencode:opencode-go/kimi-k3.1-pro (low)" in easy
    command("reset", "default_difficulty")
    assert RoutingConfig.load(confirmed_registry) == before


def test_order_fallback_and_admission(config):
    preset = config.preset(5)
    options = choose(config, 5).selected.selection
    task = planning.planner_spec(None)
    now = datetime.now(UTC)
    cat = fixtures.catalog(*config.models, timestamp=now)

    def admit(**kwargs):
        return check_admission(
            task,
            config,
            options,
            quota(),
            config.policy,
            role="planner",
            catalog=cat,
            **kwargs,
        )

    assert admit(preset=preset).allowed
    assert admit().code == "options"
    preset.planner[0].effort = "unavailable"
    assert choose(config, 5).selected.selection.model == ASTRA62
    assert admit(preset=preset).code == "options"
    preset.planner[0].effort = "xhigh"
    entry = next(m for m in config.models if m.model == ASTRA)
    entry.enabled = False
    assert choose(config, 5).selected.selection.model == ASTRA62
    entry.enabled = True
    profile = next(m for p in cat.providers for m in p.models if m.id == ASTRA)
    next(o for o in profile.options if o.id == "reasoningEffort").values.remove("xhigh")
    assert choose(config, 5, catalog=cat).selected.selection.model == ASTRA62
    assert admit(preset=preset).code == "options"
    cat.captured_at = now - timedelta(hours=1)
    assert not choose(config, 5, catalog=cat).selected
    assert not admit(preset=preset).allowed
    cat.providers.append(cat.providers[0])
    with pytest.raises(ValidationError):
        T3Catalog.model_validate(cat.model_dump(by_alias=True))
    assert not choose(
        config, 5, q=quota((0, 0, 0)), task=TaskSpec(category="coding", essential=True)
    ).selected
    assert not choose(
        config, 5, q=quota((5, 5, 5)), task=TaskSpec(category="coding", risk="high")
    ).selected
    assert choose(
        config, 5, q=quota((5, 5, 5)), task=TaskSpec(category="coding", essential=True)
    ).selected
    assert choose(config, 5, q=quota((15, 0, 0))).selected.selection.model == SOL
    assert (
        choose(
            config,
            5,
            q=quota((15, 0, 0)),
            task=TaskSpec(category="coding", risk="high"),
        ).selected.selection.model
        == ASTRA
    )


def test_model_advice_is_soft_and_implementation_is_dynamic(config):
    def worker(**kwargs):
        return choose(config, 0, "worker", **kwargs).selected.selection.model

    suggestion = ModelIdentity(provider="codex", instance="codex", model=LUNA)
    assert worker() == HYDROGEN
    assert worker(recommendation=suggestion) == LUNA
    assert worker(recommendation=suggestion, q=quota((0, 100, 100))) == HYDROGEN
    assert (
        worker(recommendation=suggestion, task=TaskSpec(category="coding", risk="high"))
        == SOL
    )
    assert choose(config, 5, "worker").selected.selection.model == HYDROGEN
    assert choose(config, 5, "correction").selected.selection.model == HYDROGEN
    config.presets[0].planner[0].instance = "other"
    assert choose(config, 0).selected.selection.model == HYDROGEN
    config.presets[0].planner.append(config.presets[0].planner[0])
    with pytest.raises(ValidationError):
        RoutingConfig.model_validate(config.model_dump())


def one_worker(review=False, reuse=False):
    data = wf.make_plan(review=review).model_dump()
    data["mode"] = "direct"
    data["workers"] = data["workers"][-1:]
    if reuse:
        data["workers"][0]["recommendation"] = "planner"
    return data


def advice(target=None):
    return {
        "mode": "escalate" if target is not None else "clarify",
        "assessment": wf.make_plan().assessment.model_dump(),
        "workers": [],
        "rationale": "Two interacting changes" if target is not None else "Which file?",
        "recommended_difficulty": target,
    }


@pytest.mark.parametrize("level", range(6))
def test_cli_graph_and_dispatch_match(
    config, graph, level, tmp_path, monkeypatch, capsys
):
    runner, fake = graph
    task = tmp_path / "spec.yaml"
    task.write_text(
        "category: coding\nrequired_capabilities: [code]\n", encoding="utf-8"
    )
    monkeypatch.setattr(cli.RoutingConfig, "load", lambda *_: config)
    monkeypatch.setattr(cli, "load_catalog", lambda _: runner.services.catalog())
    monkeypatch.setattr(cli.QuotaAdapter, "snapshot", lambda *a, **kw: quota())
    fake.output.side_effect = [
        one_worker(review=True),
        wf.evidence("Section 1 works"),
        REVIEW,
    ]
    done = runner.start(wf.delegated(mode="auto", difficulty=level), dry_run=False)
    assert done.status == "completed"
    for role, key in zip(("planner", "worker", "reviewer"), fake.keys, strict=True):
        assert (
            cli.main(
                [
                    "route",
                    "--task",
                    str(task),
                    "--role",
                    role,
                    "--difficulty",
                    str(level),
                ]
            )
            == 0
        )
        data = json.loads(capsys.readouterr().out)
        assert data["difficulty"] == level
        assert data["selected"]["selection"] == done.dispatches[
            key
        ].selection.model_dump(mode="json")
        assert done.admissions[key][0].admission.allowed
    assert json.loads(output.report(done, "json"))["difficulty"] == level
    assert "Difficulty" in output.report(done, "markdown")


def test_planner_reuse_is_a_separate_approved_worker(graph):
    runner, fake = graph
    plan = one_worker(review=True, reuse=True)
    plan["workers"][0]["approval_reason"] = "Review editing scope"
    fake.output.side_effect = [plan, wf.evidence("Section 1 works"), REVIEW]
    paused = runner.start(wf.delegated(mode="auto", difficulty=5), dry_run=False)
    assert paused.approval_id == "worker:item-1" and fake.keys == ["planner"]
    assert "without editing" in fake.started[0].message
    done = runner.resume(paused.run_id, live=True, approve=paused.approval_id)
    assert done.status == "completed"
    assert fake.keys == ["planner", "worker:item-1", "reviewer"]
    assert [r.selection.model for r in fake.started] == [ASTRA, ASTRA, ASTRA62]
    assert fake.started[0].selection.options != fake.started[1].selection.options
    assert len(done.dispatches) == 3 and done.verification[0].passed


def test_overrides_win_over_reuse_and_provider_scope_applies(config, graph):
    runner, fake = graph
    overrides = Overrides(
        provider="codex",
        model=LUNA,
        instance="codex",
        model_provider="codex",
        effort="low",
    )
    fake.output.side_effect = [
        one_worker(True, True),
        wf.evidence("Section 1 works"),
        REVIEW,
    ]
    done = runner.start(wf.delegated(mode="auto"), overrides=overrides, dry_run=False)
    assert done.status == "completed" and done.difficulty == 2
    assert [r.selection.model for r in fake.started] == [SOL, LUNA, SOL]
    assert [r.selection.options[0].value for r in fake.started] == [
        "medium",
        "low",
        "high",
    ]


def test_high_risk_even_at_zero_and_complex_review_policy(graph):
    runner, fake = graph
    high = wf.direct(
        difficulty=0, spec=TaskSpec(category="coding", complexity="simple", risk="high")
    )
    paused = runner.start(high, dry_run=False)
    assert paused.approval_id == "worker:direct" and not fake.started
    fake.output.side_effect = [wf.evidence("Task is complete"), REVIEW]
    done = runner.resume(paused.run_id, live=True, approve=paused.approval_id)
    assert done.status == "completed" and done.reviews[0].passed
    assert fake.started[0].selection.model != fake.started[1].selection.model
    for level, complexity, review in [
        (0, "simple", False),
        (5, "simple", False),
        (4, "complex", True),
        (3, "complex", False),
    ]:
        state = runner.start(
            wf.direct(
                difficulty=level,
                spec=TaskSpec(category="coding", complexity=complexity),
            )
        )
        assert ("reviewer" in state.routes) == review


def test_approved_increase_recovered_once_and_preserves_receipt(graph, config):
    runner, fake = graph
    config.policy.default_difficulty = 0
    fake.output.side_effect = [
        wf.interrupted(),
        one_worker(),
        wf.evidence("Section 1 works"),
    ]
    pending = runner.start(wf.delegated(mode="auto"), dry_run=False)
    fake.show.return_value = wf.thread_details(
        pending.dispatches["planner"], "completed"
    )
    fake.read_run_output.return_value = advice(4)
    state = runner.resume(pending.run_id, live=True)
    assert state.approval_id == "difficulty:4" and state.difficulty == 0
    config.policy.default_difficulty = 5
    assert run_status(state.run_id, runner.database).advice.recommended_difficulty == 4
    with pytest.raises(ValueError):
        runner.resume(state.run_id, live=True, approve="difficulty:5")
    with pytest.raises(ValueError):
        runner.approve(state.run_id)
    assert runner.resume(state.run_id, live=True).status == "paused"
    assert fake.keys == ["planner"]
    assert runner.approve(state.run_id, "difficulty:4").status == "paused"
    assert fake.keys == ["planner"]
    done = runner.resume(state.run_id, live=True)
    assert (
        done.status == "completed"
        and done.difficulty == 4
        and done.request.difficulty == 0
    )
    assert fake.keys == ["planner", "planner:2", "worker:item-1"]
    assert [r.selection.model for r in fake.started[:2]] == [LUNA, ASTRA62]
    assert done.dispatches["planner"].recovered
    assert done.dispatches["planner"].result.output == advice(4)
    with pytest.raises(ValueError):
        runner.resume(state.run_id, live=True)


def test_one_clarification_persists_preset_and_retains_approvals(graph, config):
    runner, fake = graph
    control = advice()
    control["approval_reason"] = "Confirm scope"
    fake.output.side_effect = [control, one_worker(), wf.evidence("Section 1 works")]
    state = runner.start(wf.delegated(mode="auto"), dry_run=False)
    assert state.status == "paused" and "Which file?" in state.reason
    config.preset(2).planner.reverse()
    assert runner.resume(state.run_id, live=True).status == "paused" and fake.keys == [
        "planner"
    ]
    with pytest.raises(ValueError):
        runner.resume(state.run_id, live=True, answer=" ")
    held = runner.resume(state.run_id, live=True, answer="example.py")
    assert held.approval_id == "worker:item-1"
    assert (
        "example.py" in fake.started[1].message
        and fake.started[1].selection.model == SOL
    )
    done = runner.resume(state.run_id, live=True, approve=held.approval_id)
    assert done.status == "completed" and "example.py" in fake.started[2].message
    assert done.answer == "example.py" and "answer" not in json.loads(
        output.report(done, "json")
    )


def test_followup_cannot_downgrade_high_risk_or_reuse_difficulty_approval(graph):
    runner, fake = graph
    request = advice(4)
    request["assessment"]["risk"] = "high"
    fake.output.side_effect = [
        request,
        one_worker(),
        wf.evidence("Section 1 works"),
        REVIEW,
    ]
    state = runner.start(wf.delegated(mode="auto"), dry_run=False)
    held = runner.resume(state.run_id, live=True, approve="difficulty:4")
    assert fake.keys == ["planner"] and held.approval_id == "planner:2"
    worker = runner.resume(state.run_id, live=True, approve="planner:2")
    assert worker.approval_id == "worker:item-1" and worker.job.spec.risk == "high"
    done = runner.resume(state.run_id, live=True, approve=worker.approval_id)
    assert done.status == "completed" and done.reviews


@pytest.mark.parametrize("limit,second", [(1, None), (8, advice(5)), (8, advice())])
def test_one_followup_and_dispatch_cap(graph, limit, second):
    runner, fake = graph
    fake.output.side_effect = [advice(3), second]
    paused = runner.start(
        wf.delegated(mode="auto", limits=Limits(dispatches=limit)), dry_run=False
    )
    done = runner.resume(paused.run_id, live=True, approve="difficulty:3")
    assert done.status == "failed" and len(fake.started) == min(limit, 2)


def test_self_reuse_tracks_actual_fallback_and_excludes_it_from_review(graph):
    runner, fake = graph
    # Codex becomes exhausted between route and the planner admission check.
    # It returns for the worker, so a stale primary would be eligible again.
    reads = 0

    def changing_quota():
        nonlocal reads
        reads += 1
        return quota((0, 100, 100)) if reads == 2 else quota()

    runner = WorkflowRunner(
        replace(runner.services, quota=changing_quota), runner.database
    )
    fake.output.side_effect = [
        one_worker(review=True, reuse=True),
        wf.evidence("Section 1 works"),
        REVIEW,
    ]
    done = runner.start(wf.delegated(mode="auto", difficulty=2), dry_run=False)
    assert done.status == "completed"
    assert done.routes["planner"].selected.selection.model == SOL
    assert [a.admission.allowed for a in done.admissions["planner"]] == [False, True]
    assert [r.selection.model for r in fake.started] == [KIMI, KIMI, SOL]
    assert len(done.dispatches) == 3
    assert "separate worker" in done.routes["worker:item-1"].explanation


def test_planner_reuse_falls_back_when_worker_is_unqualified(graph):
    runner, fake = graph
    plan = one_worker(reuse=True)
    plan["workers"][0]["assessment"]["complexity"] = "complex"
    fake.output.side_effect = [plan, wf.evidence("Section 1 works")]
    done = runner.start(wf.delegated(mode="auto", difficulty=0), dry_run=False)
    assert done.status == "completed"
    assert fake.started[0].selection.model == LUNA
    assert fake.started[1].selection.model != LUNA
    assert any(
        r.model == LUNA and r.admission.code == "complexity"
        for r in done.routes["worker:item-1"].rejected
    )


def test_go_auto_only_for_planning_and_review_in_preflight_and_graph(
    graph, config, monkeypatch, tmp_path
):
    runner, fake = graph
    mcp = workflow.t3_mcp
    grant = lambda kind: tmp_path / kind
    grant("opencode-go").touch()
    monkeypatch.setattr(mcp, "_launch_path", grant)
    monkeypatch.setattr(mcp, "project_id", lambda _: "test-project")
    checks = Mock()
    monkeypatch.setattr(mcp, "check_launch_grant", checks)
    selector = "opencode_go:opencode:" + KIMI
    providers = {m.provider: {"eligible_selectors": [selector]} for m in config.models}
    info = management._launch_checks(config, providers, ".")["grants"][selector]
    assert info["verified"] and info["runtime"] == "full-access"
    assert not info["planning_review"]["verified"]
    checks.assert_called_once_with("full-access")
    monkeypatch.setattr(workflow.T3Adapter, "list_threads", Mock(return_value=[]))
    monkeypatch.setattr(workflow.T3Adapter, "start", Mock(side_effect=fake.start))
    runner = WorkflowRunner(
        replace(runner.services, t3=workflow.T3Adapter()), runner.database
    )
    fake.output.side_effect = [
        one_worker(review=True),
        wf.evidence("Section 1 works"),
        REVIEW,
    ]
    paused = runner.start(
        wf.delegated(mode="auto"),
        trust_mode="trusted",
        dry_run=False,
        overrides=Overrides(provider="opencode_go"),
    )
    assert (
        paused.status == "paused" and not paused.dispatches and "Auto" in paused.reason
    )
    grant("auto").touch()
    done = runner.resume(paused.run_id, live=True)
    assert done.status == "completed"
    assert [r.runtime_mode for r in fake.started] == ["auto", "full-access", "auto"]


def test_catalog_parse_failure_cannot_turn_into_an_unverified_preview(graph):
    runner, fake = graph

    def ambiguous():
        item = runner.services.catalog().providers[0]
        return T3Catalog(providers=[item, item], captured_at=datetime.now(UTC))

    blocked = WorkflowRunner(
        replace(runner.services, catalog=ambiguous), runner.database
    )
    state = blocked.start(wf.delegated(mode="auto"))
    assert state.status == "paused" and "invalid T3 catalog" in state.reason
    assert not state.routes and not fake.started


def test_legacy_registry_keeps_ordinary_role_ranking(graph, config):
    config.presets = []
    runner, fake = graph
    state = runner.start(wf.delegated(mode="auto", difficulty=0))
    assert state.preset is None and state.status == "dry_run"
    assert state.routes["planner"].selected.selection.model == ASTRA
    assert not fake.started


def test_followup_schema_and_delegated_recommendations(graph):
    runner, fake = graph
    modes = []
    plan = wf.make_plan().model_dump()
    plan["workers"][-1]["recommendation"] = {
        "provider": "codex",
        "instance": "codex",
        "model": LUNA,
    }
    plan["workers"][0]["recommendation"] = {
        "provider": "codex",
        "instance": "codex",
        "model": "unlisted",
    }

    def respond(request):
        schema = json.loads(request.output_schema_path.read_text(encoding="utf-8"))
        if schema["title"] == "ExecutionPlan":
            modes.append(schema["properties"]["mode"]["enum"])
            return advice() if len(modes) == 1 else plan
        return fake.worker_response(request)

    fake.output.side_effect = respond
    state = runner.start(wf.delegated(difficulty=5), dry_run=False)
    assert state.status == "paused" and state.advice.mode == "clarify"
    done = runner.resume(state.run_id, live=True, answer="example.py")
    assert done.status == "completed"
    assert modes == [["delegated", "clarify"], ["delegated"]]
    assert fake.keys == ["planner", "planner:2", "worker:item-1", "worker:item-2"]
    assert [r.selection.model for r in fake.started[2:]] == [LUNA, HYDROGEN]


def test_no_lower_or_combined_recommendations(graph):
    runner, fake = graph
    fake.output.side_effect = [advice(2)]
    state = runner.start(wf.delegated(mode="auto"), dry_run=False)
    assert state.status == "failed" and fake.keys == ["planner"]
    with pytest.raises(ValidationError):
        ExecutionPlan.model_validate({**advice(4), "workers": one_worker()["workers"]})
    with pytest.raises(ValidationError):
        ExecutionPlan.model_validate({**one_worker(), "workers": []})


# The two contract violations seen in the live follow-up. Keep private project
# text and provider records out of the regression fixture.
SCHEDULE_ID = "implement_and_verify_schedule_merge"


@pytest.mark.parametrize("identifier", ["A", "x" * 32, SCHEDULE_ID, "A_0-" * 16])
def test_worker_id_round_trip_and_dependencies(identifier):
    plan = wf.make_plan().model_dump()
    dependent, first = plan["workers"]
    first["id"] = identifier
    dependent["depends_on"] = [identifier]
    restored = ExecutionPlan.model_validate_json(json.dumps(plan))
    assert [w.id for w in restored.ordered_workers()] == [identifier, dependent["id"]]
    assert restored.workers[0].depends_on == [identifier]


@pytest.mark.parametrize("bad", ["", "a" * 65, "a b", "a.b", "a/", "a:b", "ü", "id\n"])
def test_worker_ids_and_references_reject_invalid_values(bad):
    plan = wf.make_plan().model_dump()
    dependent, first = plan["workers"]
    first["id"] = bad
    dependent["depends_on"] = [bad]
    with pytest.raises(ValidationError) as error:
        ExecutionPlan.model_validate(plan)
    assert {e["loc"] for e in error.value.errors()} == {
        ("workers", 0, "depends_on", 0),
        ("workers", 1, "id"),
    }


@pytest.mark.parametrize(
    "fault", ["duplicate", "missing", "cycle", "repeated", "criteria"]
)
def test_long_id_preserves_graph_invariants(fault):
    plan = wf.make_plan().model_dump()
    dependent, first = plan["workers"]
    first["id"] = SCHEDULE_ID
    dependent["depends_on"] = [SCHEDULE_ID]
    if fault == "duplicate":
        dependent["id"] = SCHEDULE_ID
    elif fault == "missing":
        dependent["depends_on"] = [SCHEDULE_ID[:32]]
    elif fault == "cycle":
        first["depends_on"] = [dependent["id"]]
    elif fault == "repeated":
        dependent["depends_on"].append(SCHEDULE_ID)
    else:
        first["acceptance_criteria"] *= 2
    with pytest.raises(ValidationError):
        ExecutionPlan.model_validate(plan)


@pytest.mark.parametrize("plan", [one_worker(), wf.make_plan().model_dump(), advice()])
def test_only_escalation_may_set_target(plan):
    assert (
        ExecutionPlan.model_validate({**plan, "recommended_difficulty": None}).mode
        == plan["mode"]
    )
    with pytest.raises(ValidationError, match="requires recommended_difficulty"):
        ExecutionPlan.model_validate({**plan, "recommended_difficulty": 3})


@pytest.mark.parametrize("value", [None, -1, 6, True, 3.0, "3"])
def test_escalation_requires_valid_integer(value):
    with pytest.raises(ValidationError):
        ExecutionPlan.model_validate({**advice(3), "recommended_difficulty": value})


def test_planner_contract_for_each_strategy(config):
    state = WorkflowState(
        run_id="offline",
        request=wf.delegated(mode="auto", limits=Limits(workers=3)),
        dry_run=False,
        difficulty=3,
    )
    local = planning.planner_output_schema(state, config)
    schema = workflow.t3_output_schema(local)
    assert '"pattern":' in json.dumps(local) and '"pattern":' not in json.dumps(schema)
    for name in ("WorkItem", "DirectWorker"):
        props = schema["$defs"][name]["properties"]
        for field in [props["id"], props["depends_on"]["items"]]:
            assert (field["minLength"], field["maxLength"]) == (1, 64)
        assert props["depends_on"]["uniqueItems"]
        assert props["acceptance_criteria"]["uniqueItems"]
        assert props["acceptance_criteria"]["minItems"] == 1
        choices = props["recommendation"]["anyOf"]
        assert any(c.get("const") == "planner" for c in choices) == (
            name == "DirectWorker"
        )
    assert schema["$defs"]["DirectWorker"]["properties"]["depends_on"]["maxItems"] == 0
    bounds = {
        "direct": (1, 1),
        "delegated": (2, 3),
        "clarify": (0, 0),
        "escalate": (0, 0),
    }
    assert len(schema["oneOf"]) == 4
    for branch in schema["oneOf"]:
        props = branch["properties"]
        mode = props["mode"]["const"]
        workers = props["workers"]
        assert (workers["minItems"], workers["maxItems"]) == bounds[mode]
        assert {"mode", "workers", "assessment", "rationale"} <= set(branch["required"])
        assert ("recommended_difficulty" in branch["required"]) == (mode == "escalate")
        assert props["recommended_difficulty"] == (
            {"type": "integer", "minimum": 4, "maximum": 5}
            if mode == "escalate"
            else {"type": "null"}
        )
    state.request.limits.workers = 1
    state.difficulty = 5
    assert planning.planner_modes(state) == ["direct", "clarify"]


@pytest.mark.parametrize("target", [None, 3])
def test_original_followup_contract_and_receipt_recovery(graph, target):
    runner, fake = graph
    plan = one_worker(reuse=True)
    plan["workers"][0]["id"] = SCHEDULE_ID
    plan["recommended_difficulty"] = target
    original = json.dumps(plan)
    fake.output.side_effect = [
        advice(3),
        wf.interrupted(),
        wf.evidence("Section 1 works"),
    ]
    held = runner.start(wf.delegated(mode="auto", difficulty=1), dry_run=False)
    waiting = runner.resume(held.run_id, live=True, approve="difficulty:3")
    assert waiting.phase == "reconcile"
    receipt = waiting.dispatches["planner:2"]
    fake.show.return_value = wf.thread_details(receipt, "completed")
    fake.read_run_output.return_value = plan
    result = runner.resume(held.run_id, live=True)
    assert json.dumps(plan) == original
    assert result.difficulty == 3 and result.request.difficulty == 1
    assert result.approved_jobs == ["difficulty:3"]
    if target is not None:
        assert result.status == "paused" and result.phase == "reconcile"
        assert result.dispatches["planner:2"] == receipt
        assert fake.keys == ["planner", "planner:2"]
    else:
        assert result.status == "completed"
        assert result.dispatches["planner:2"].result.output == plan
        assert fake.keys == ["planner", "planner:2", "worker:" + SCHEDULE_ID]


def test_delegated_followup_long_ids_retain_approval_and_dependencies(graph):
    runner, fake = graph
    plan = wf.make_plan().model_dump()
    dependent, first = plan["workers"]
    identifier = "token_parser_" + "w" * 51
    first.update(id=identifier, approval_reason="Confirm change")
    dependent["depends_on"] = [identifier]

    def respond(request):
        if request.title.endswith(" planner"):
            return advice(3)
        if request.title.endswith(" planner:2"):
            assert "1 to 64 ASCII" in request.message
            assert "Authorized effective difficulty 3" in request.message
            assert "Set recommended_difficulty to null or omit it" in request.message
            assert '"recommended_difficulty":3' not in request.message
            schema = json.loads(request.output_schema_path.read_text(encoding="utf-8"))
            assert schema["properties"]["mode"]["enum"] == ["direct", "delegated"]
            assert all(
                b["properties"]["recommended_difficulty"] == {"type": "null"}
                for b in schema["oneOf"]
            )
            return plan
        return fake.worker_response(request)

    fake.output.side_effect = respond
    s = runner.start(wf.delegated(mode="auto", difficulty=1), dry_run=False)
    runner.resume(s.run_id, live=True, approve="difficulty:3")
    saved = run_status(s.run_id, runner.database)
    key = "worker:" + identifier
    assert saved.approval_id == key
    report = json.loads(output.report(saved, "json"))
    assert report["approval_id"] == key
    assert report["plan"]["workers"][0]["depends_on"] == [identifier]
    with pytest.raises(ValueError):
        runner.resume(s.run_id, live=True, approve=key[:39])
    done = runner.resume(s.run_id, live=True, approve=key)
    assert done.status == "completed"
    assert fake.keys == ["planner", "planner:2", key, "worker:item-2"]
    assert done.dispatches[key].title.endswith(key)
    assert done.admissions[key][-1].admission.allowed
