"""Offline capability, planning and operator regression cases."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
import test_difficulty as levels
import test_workflow as wf

from strategist import cli, discovery, management, output
from strategist.adapters import t3_mcp
from strategist.adapters.t3_catalog import MAX_SEARCHES
from strategist.graph import planning
from strategist.routing.registry import RoutingConfig
from strategist.routing.router import _availability
from strategist.schemas import ModelOption

setup = wf.setup


def test_preset_fallback_and_exact_restoration(
    confirmed_registry, tmp_path, monkeypatch
):
    config = RoutingConfig.load(confirmed_registry)
    cat = levels.fixtures.catalog(*config.models, timestamp=datetime.now(UTC))
    codex = next(p for p in cat.providers if p.provider_instance_id == "codex")
    target = next(m for m in codex.models if m.id == levels.ASTRA62)
    codex.models.remove(target)
    codex.omitted_models = 1
    cat.source = "t3_mcp"
    assert levels.choose(config, 4, catalog=cat).selected.selection.model == levels.GLM
    response = listing("codex", "codex", [])
    response["providers"][0]["models"] = [target.model_dump()]
    monkeypatch.setattr(discovery, "read_capabilities", Mock(return_value=response))
    monkeypatch.setattr(discovery, "CACHED_CATALOG", tmp_path / "cache.json")
    discovery._complete(cat, config)
    assert (
        levels.choose(config, 4, catalog=cat).selected.selection.model == levels.ASTRA62
    )
    next(m for m in config.models if m.model == levels.ASTRA62).enabled = False
    assert levels.choose(config, 4, catalog=cat).selected.selection.model == levels.GLM


def listing(instance, driver, ids, omitted=0):
    return {
        "providers": [
            {
                "providerInstanceId": instance,
                "driverKind": driver,
                "canRunChildTask": True,
                "constraints": [],
                "omittedModels": omitted,
                "models": [
                    {"id": slug, "options": [{"id": "effort", "values": ["high"]}]}
                    for slug in ids
                ],
            }
        ]
    }


@pytest.mark.parametrize(
    "slug",
    ["gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-astra", "opencode-go/gemini-4-argon"],
)
def test_shortlist_exact_capture_and_reuse(slug, tmp_path, monkeypatch):
    go = slug.startswith("opencode-go/")
    driver = "opencode" if go else "codex"
    instance = "primary"
    model = wf.make_model(
        instance,
        slug,
        "opencode_go" if go else "codex",
        "opencode-go" if go else "codex",
        [],
    )
    config = RoutingConfig(models=[model])
    read = Mock(
        side_effect=[
            listing(instance, driver, ["other"], 2),
            listing(instance, driver, [slug + "-similar", slug]),
        ]
    )
    monkeypatch.setattr(discovery, "read_capabilities", read)
    monkeypatch.setattr(discovery, "CACHED_CATALOG", tmp_path / "cache.json")
    cat = discovery.admission_catalog(config.policy, None, config)
    assert [m.id for m in cat.providers[0].models] == ["other", slug]
    assert read.call_args.kwargs == {"search": slug}
    assert discovery.admission_catalog(config.policy, None, config) == cat
    assert read.call_count == 2


@pytest.mark.parametrize(
    "reserved",
    [
        "independent_reviewer",
        "Formal-Reviewer",
        "FORMAL_INDEPENDENT_REVIEW",
        "formal-independent-reviewer",
    ],
)
def test_review_role_is_reserved_but_specialist_checks_allowed(reserved):
    plan = wf.make_plan(review=True)
    item = plan.workers[0]
    item.assessment = item.assessment.model_copy(update={"category": "review"})
    item.id = reserved
    state = wf.WorkflowState(run_id="offline", request=wf.delegated(), dry_run=True)
    with pytest.raises(ValueError, match="formal"):
        planning.validate_plan(state, plan)
    item.id = "audit_review_sources"
    planning.validate_plan(state, plan)


def test_ordinary_worker_cannot_supply_formal_review(setup):
    runner, fake, _ = setup
    plan = wf.make_plan(review=True)
    plan.workers[0].id = "independent_reviewer"
    plan.workers[0].instruction = "Perform independent review of section two"
    fake.output.side_effect = [
        plan.model_dump(),
        wf.evidence("Section 1 works"),
        wf.evidence("Section 2 works"),
        {"passed": True, "summary": "Reviewed", "findings": []},
    ]
    done = runner.start(wf.delegated(), dry_run=False)
    assert done.status == "completed" and len(done.reviews) == 1
    assert fake.keys[-2:] == ["worker:independent_reviewer", "reviewer"]
    reviewer = done.dispatches["reviewer"].selection
    for key in done.dispatches:
        if key.startswith("worker:"):
            worker = done.dispatches[key].selection
            assert (reviewer.provider_instance_id, reviewer.model) != (
                worker.provider_instance_id,
                worker.model,
            )


def test_option_pairs_redact_the_associated_value():
    request = wf.direct()
    request.spec.required_options = [
        ModelOption(id="api_key", value="synthetic-sensitive-value"),
        ModelOption(id="effort", value="high"),
    ]
    state = wf.WorkflowState(run_id="offline", request=request, dry_run=True)
    rendered = output.machine(state)
    assert "synthetic-sensitive-value" not in rendered
    assert (
        json.loads(rendered)["request"]["spec"]["required_options"][1]["value"]
        == "high"
    )


def test_approval_is_concise_and_redirectable(setup, monkeypatch, capsys):
    runner, fake, _ = setup
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", runner.database)
    for tty, flags in [(True, []), (False, []), (True, ["--json"])]:
        held = runner.start(
            wf.direct(spec=wf.TaskSpec(category="coding", risk="high")), dry_run=False
        )
        monkeypatch.setattr(cli.sys.stdout, "isatty", Mock(return_value=tty))
        assert cli.main(["approve", held.run_id, *flags]) == 0
        text = capsys.readouterr().out
        if tty and not flags:
            assert "APPROVED" in text and "worker:direct" in text and "caller" in text
            assert "strat resume" in text and len(text) < 900
        else:
            assert json.loads(text)["approved_jobs"] == ["worker:direct"]
    assert not fake.started


def test_verbose_approval_keeps_sensitive_scope_private(setup, monkeypatch, capsys):
    runner, fake, _ = setup
    held = runner.start(
        wf.direct(task="Inspect notes\nAPI_KEY=HIDDEN", approval_reason="Check access"),
        dry_run=False,
    )
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", runner.database)
    assert cli.main(["approve", held.run_id, "--verbose"]) == 0
    text = capsys.readouterr().out
    assert (
        "HIDDEN" not in text and "Observation window" in text and "Check access" in text
    )
    assert not fake.started


@pytest.mark.parametrize(
    "response,status",
    [
        (listing("test-codex", "codex", ["worker-model", "worker-model"]), "ambiguous"),
        (listing("test-codex", "codex", ["worker-model-long"]), "missing"),
        (listing("test-codex", "codex", ["worker-model-long"], 1), "unavailable"),
        (listing("wrong", "codex", ["worker-model"]), "unavailable"),
        (listing("test-codex", "opencode", ["worker-model"]), "unavailable"),
        ({"providers": []}, "unavailable"),
        ({"providers": [{}]}, "unavailable"),
        (
            dict(listing("test-codex", "codex", ["worker-model"]), captured_at="old"),
            "unavailable",
        ),
        (discovery.CatalogError("temporary"), "unavailable"),
    ],
)
def test_uncertain_lookup_never_promotes_or_renews(
    tmp_path, monkeypatch, response, status
):
    config = RoutingConfig(models=[wf.WORKER])
    path = tmp_path / "cache.json"
    monkeypatch.setattr(discovery, "CACHED_CATALOG", path)
    cat = discovery.T3Catalog.model_validate(
        listing("test-codex", "codex", ["another"], 2)
    )
    cat.source = "t3_mcp"
    cat.captured_at = datetime.now(UTC) - timedelta(seconds=30)
    path.write_text(cat.model_dump_json())
    read = Mock(side_effect=[response])
    monkeypatch.setattr(discovery, "read_capabilities", read)
    for _ in range(2):
        found = discovery.admission_catalog(config.policy, None, config)
        assert found.captured_at == cat.captured_at
        assert found.discovery_status("test-codex", "worker-model") == status
        assert not _availability(
            wf.WORKER, [], found, config.policy, datetime.now(UTC)
        ).allowed
    read.assert_called_once()


def test_budget_prioritizes_enabled_and_distinguishes_unsearched(tmp_path, monkeypatch):
    models = [
        wf.WORKER.model_copy(update={"model": f"entry-{i}", "enabled": i != 0})
        for i in range(16)
    ]
    config = RoutingConfig(models=models)
    monkeypatch.setattr(discovery, "CACHED_CATALOG", tmp_path / "catalog.json")
    read = Mock(return_value=listing("test-codex", "codex", ["other"], 16))
    monkeypatch.setattr(discovery, "read_capabilities", read)
    cat = discovery.refresh_catalog(config=config)
    assert discovery.admission_catalog(config.policy, None, config) == cat
    assert [call.kwargs["search"] for call in read.call_args_list[1:]] == [
        m.model for m in models[1:13]
    ]
    assert cat.discovery_status("test-codex", models[1].model) == "unavailable"
    for entry in [models[0], *models[13:]]:
        assert cat.discovery_status("test-codex", entry.model) == "omitted"
        result = _availability(entry, [], cat, config.policy, datetime.now(UTC))
        assert not result.allowed and "budget exhausted" in result.reason


def test_fresh_explicit_import_never_supplements(tmp_path, monkeypatch):
    config = RoutingConfig(models=[wf.WORKER])
    cat = discovery.T3Catalog.model_validate(
        listing("test-codex", "codex", ["other"], 2)
    )
    cat.captured_at = datetime.now(UTC)
    cat.source = "t3_mcp"
    path = tmp_path / "explicit.json"
    path.write_text(cat.model_dump_json())
    read = Mock(side_effect=AssertionError("unexpected discovery"))
    monkeypatch.setattr(discovery, "read_capabilities", read)
    assert discovery.admission_catalog(config.policy, path, config) == cat
    read.assert_not_called()


def test_budget_options_and_stale_capture(tmp_path, monkeypatch):
    models = [wf.WORKER.model_copy(update={"model": f"model-{i}"}) for i in range(16)]
    config = RoutingConfig(models=models)
    monkeypatch.setattr(discovery, "CACHED_CATALOG", tmp_path / "catalog.json")
    read = Mock(
        side_effect=lambda **kw: listing(
            "test-codex", "codex", [kw.get("search", "another")], 16
        )
    )
    monkeypatch.setattr(discovery, "read_capabilities", read)
    cat = discovery.refresh_catalog(config=config)
    assert discovery.admission_catalog(config.policy, None, config) == cat
    assert read.call_count == 1 + MAX_SEARCHES
    assert cat.discovery_status("test-codex", models[-1].model) == "omitted"
    now = datetime.now(UTC)

    def check(value):
        return _availability(
            models[0], [ModelOption(id="effort", value=value)], cat, config.policy, now
        )

    assert check("high") is None and check("max").code == "options"
    cat.captured_at -= timedelta(hours=1)
    assert check("high").code == "availability_unverified"


def test_search_uses_read_only_capability_tool(monkeypatch):
    call = Mock(return_value={})
    monkeypatch.setattr(t3_mcp, "_authenticated", lambda fn: fn("fixture"))
    monkeypatch.setattr(t3_mcp, "_call_tool", call)
    t3_mcp.read_capabilities(search="slug")
    call.assert_called_once_with(
        "fixture", "orchestrator_capabilities", {"search": "slug"}
    )


def test_restricted_scope_and_environment_handoff(setup):
    runner, fake, _ = setup
    plan = wf.make_plan()
    plan.workers[
        -1
    ].approval_reason = "Disclose additional scratch path outside the allowed files"
    failed = wf.evidence("Section 1 works", passed=False, detail="socket access denied")
    failed["summary"] = "Partial data retained"
    fake.output.side_effect = [
        plan.model_dump(),
        failed,
        wf.evidence("Section 2 works"),
        wf.evidence("Section 1 works", "Section 2 works"),
    ]
    task = "Read-only sources. Only write final.md and expressly permitted local scratch tmp/check."
    held = runner.start(wf.delegated(task=task), dry_run=False)
    assert fake.keys == ["planner"] and "additional scratch" in held.reason
    done = runner.resume(held.run_id, live=True, approve=held.approval_id)
    assert done.status == "completed"
    planner, worker, dependent, repair = [r.message for r in fake.started]
    assert "aspirational targets" in planner and "intermediate checks" in planner
    assert "Strategist alone" in planner and "independent_review" in planner
    for message in (planner, worker, dependent, repair):
        assert task in message and "Read-only means no writes" in message
        assert (
            "cannot grant access" in message and "actual execution context" in message
        )
        assert "unchanged channel" in message and "invalid data" in message
    for message in (dependent, repair):
        assert "socket access denied" in message and "Partial data retained" in message


def test_inherited_approval_explanation(setup):
    runner, fake, _ = setup
    plan = wf.make_plan()
    plan.assessment = plan.assessment.model_copy(update={"risk": "high"})
    fake.output.side_effect = [plan.model_dump()]
    held = runner.start(wf.delegated(), dry_run=False)
    text = output.summary(held)
    assert (
        "inherited plan=high" in text
        and "worker=low" in text
        and "effective=high" in text
    )
    assert "tool permissions remain separate" in text and fake.keys == ["planner"]


def test_unregistered_target_resumes_after_registration(setup, monkeypatch, tmp_path):
    runner, fake, _ = setup
    error = wf.ProcessError(
        kind="nonzero_exit",
        detail="The target is not registered in the running T3 Code instance.",
    )
    monkeypatch.setattr(
        wf.T3Adapter, "list_threads", Mock(side_effect=[wf.AdapterError(error), []])
    )
    monkeypatch.setattr(wf.T3Adapter, "start", fake.start)
    monkeypatch.setattr(t3_mcp, "project_id", lambda _: "registered")
    monkeypatch.setattr(t3_mcp, "launch_mode", lambda *_: "auto")
    runner = wf.WorkflowRunner(
        wf.replace(runner.services, t3=wf.T3Adapter()), runner.database
    )
    held = runner.start(
        wf.direct(project=str(tmp_path)), dry_run=False, trust_mode="trusted"
    )
    assert not held.dispatches and not fake.started and "not registered" in held.reason
    done = runner.resume(held.run_id, live=True)
    assert (
        done.run_id == held.run_id
        and done.status == "completed"
        and fake.keys == ["worker:direct"]
    )


def test_doctor_names_missing_target(monkeypatch, confirmed_registry, tmp_path, capsys):
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", tmp_path / "unused")
    monkeypatch.setattr(management, "DEFAULT_DATABASE", tmp_path / "empty")
    monkeypatch.setattr(
        management,
        "_t3_error",
        lambda _: wf.ProcessError(
            kind="nonzero_exit",
            detail="The target is not registered. Add the exact target root in T3.",
        ),
    )
    monkeypatch.setattr(management, "_quota", lambda: (None, None))
    monkeypatch.setattr(management, "codex_authentication", lambda: "unknown")
    monkeypatch.setattr(discovery, "CACHED_CATALOG", tmp_path / "catalog.json")
    monkeypatch.setattr(discovery, "NATIVE_INVENTORY", tmp_path / "inventory.json")
    assert (
        cli.main(
            [
                "doctor",
                "--registry",
                str(confirmed_registry),
                "--project",
                str(tmp_path),
            ]
        )
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    assert (
        data["project_registration"] == "unregistered"
        and not data["trusted_live_ready"]
    )
    assert "exact target" in data["next_action"] and data["t3_project"] == str(
        tmp_path.resolve()
    )


def test_preview_does_not_claim_launch_readiness(setup):
    runner, fake, _ = setup
    preview = runner.start(wf.direct())
    assert "registration unchecked" in output.summary(preview)
    assert (
        "Quota may be queried unless supplied"
        in json.loads(output.machine(preview))["preview"]
    )
    assert not fake.started
