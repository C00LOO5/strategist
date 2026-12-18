import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from strategist import cli
from strategist.adapters.t3_catalog import T3Catalog
from strategist.routing.registry import (
    ModelEntry,
    ModelRegistry,
    RoutingConfig,
    RoutingPolicy,
)
from strategist.routing.router import check_admission, route
from strategist.schemas import (
    ModelOption,
    ProviderSelection,
    QuotaSnapshot,
    TaskSpec,
)

NOW = datetime(2026, 12, 14, 14, tzinfo=UTC)
POLICY = RoutingPolicy()


def model(**overrides):
    values = {
        "provider": "codex",
        "provider_instance_id": "test-codex",
        "model": "model-a",
        "quota_pool": "codex",
        "enabled": True,
        "billing": "subscription",
        "billing_verified": True,
        "model_evidence": "t3_catalog",
        "capabilities": ["code"],
        "max_risk": "high",
        "max_complexity": "complex",
        "context_tokens": 64000,
        "allowed_options": {"effort": ["normal", "advanced"]},
        "default_options": [{"id": "effort", "value": "normal"}],
        **overrides,
    }
    return ModelEntry.model_validate(values)


def go_model(slug, **overrides):
    return model(
        **{
            "provider": "opencode_go",
            "provider_instance_id": "test-opencode",
            "model": f"opencode-go/{slug}",
            "quota_pool": "opencode-go",
            **overrides,
        }
    )


def window(id_, remaining, status="available", **fields):
    return {
        "window": id_,
        "window_label": id_,
        "remaining_percent": remaining,
        "status": status,
        "reset_at": None,
        "reset_at_passed": False,
        **fields,
    }


def pool(id_, remaining, **fields):
    return {
        "pool": id_,
        "label": id_,
        "remaining_percent": remaining,
        "status": "available",
        "quota_windows": [
            window(
                "weekly",
                remaining,
                provider_status="ok" if id_ == "opencode-go" else None,
            )
        ],
        "restrictions": [],
        **(
            {
                "credits": {"has_credits": False, "unlimited": False},
                "provider_reported": {
                    "ordinary_usage_allowed": True,
                    "spend_control_reached": False,
                },
            }
            if id_ == "codex"
            else {}
        ),
        **fields,
    }


def provider(pools, **fields):
    return {
        "state": "cached",
        "fresh": True,
        "stale": False,
        "retrieved_at": NOW,
        "age_seconds": 0,
        "error": None,
        "pools": pools,
        **fields,
    }


def quota(remaining=100, **fields):
    return snapshot(codex=provider([pool("codex", remaining, **fields)]))


def snapshot(**providers):
    return QuotaSnapshot.model_validate(
        {
            "schema": "ai-quota/1",
            "generated_at": NOW,
            "providers": providers,
            "caveats": [],
        }
    )


def catalog(*models, timestamp=NOW, can_run=True):
    providers = {}
    for item in models:
        driver = "opencode" if item.provider.startswith("opencode") else item.provider
        entry = providers.setdefault(
            item.provider_instance_id,
            {
                "providerInstanceId": item.provider_instance_id,
                "driverKind": driver,
                "canRunChildTask": can_run,
                "constraints": [],
                "models": [],
            },
        )
        entry["models"].append(
            {
                "id": item.model,
                "options": [
                    {"id": key, "values": values}
                    for key, values in item.allowed_options.items()
                ],
            }
        )
    return T3Catalog.model_validate(
        {"captured_at": timestamp, "providers": list(providers.values())}
    )


def preview(task, models, quota_data, policy=POLICY, **kwargs):
    return route(
        task, ModelRegistry(models=models), quota_data, policy, now=NOW, **kwargs
    )


@pytest.mark.parametrize(
    "remaining, band, expected",
    [
        (100, "quality", "selected"),
        (50, "quality", "selected"),
        (49.99, "efficient", "selected"),
        (25, "efficient", "selected"),
        (24.99, "reserve", "selected"),
        (10, "reserve", "selected"),
        (9.99, "essential_only", "blocked"),
        (0.01, "essential_only", "blocked"),
        (0, None, "blocked"),
    ],
)
def test_exact_quota_boundaries(remaining, band, expected):
    result = preview(TaskSpec(category="coding"), [model()], quota(remaining))
    assert result.status == expected
    observed_band = (
        result.selected.quota_band
        if result.selected
        else result.rejected[0].admission.quota_band
    )
    assert observed_band == band
    if remaining == 0:
        assert result.rejected[0].admission.code == "quota_exhausted"


def test_overrides_thresholds_and_selects_efficient_models_in_conservation_band():
    quality = model(model="preferred", preferred_tasks=["coding"], efficiency="premium")
    efficient = model(model="efficient", efficiency="efficient")
    task = TaskSpec(category="coding")
    assert (
        preview(task, [quality, efficient], quota(50)).selected.selection.model
        == "preferred"
    )
    assert (
        preview(task, [quality, efficient], quota(49)).selected.selection.model
        == "efficient"
    )
    custom = RoutingPolicy(quality_at=40, efficient_at=30, reserve_at=20)
    assert (
        preview(task, [quality, efficient], quota(40), custom).selected.selection.model
        == "preferred"
    )


@pytest.mark.parametrize(
    "remaining, risk, essential, code",
    [
        (24.99, "medium", False, "quota_reserve"),
        (10, "high", False, "eligible"),
        (10, "low", True, "eligible"),
        (9.99, "high", False, "quota_essential_only"),
        (9.99, "low", True, "eligible"),
        (0, "high", True, "quota_exhausted"),
    ],
)
def test_reserve_and_essential_only_apply_before_preferences(
    remaining, risk, essential, code
):
    chosen = model(model="preferred", efficiency="premium")
    task = TaskSpec(
        category="coding", risk=risk, essential=essential, preferred_model="preferred"
    )
    result = preview(task, [chosen], quota(remaining))
    if code == "eligible":
        assert result.selected.selection.model == "preferred"
    else:
        assert result.rejected[0].admission.code == code


@pytest.mark.parametrize(
    "changes, code",
    [
        (
            {"status": "restricted", "restrictions": ["ordinary_usage_disallowed"]},
            "quota_restricted",
        ),
        ({"status": "exhausted"}, "quota_exhausted"),
        (
            {
                "quota_windows": [
                    window("weekly", 80),
                    window("short", 0, reset_at_passed=True),
                ]
            },
            "quota_exhausted",
        ),
        (
            {
                "quota_windows": [
                    window("weekly", 80),
                    window("short", 45, "restricted"),
                ]
            },
            "quota_restricted",
        ),
        (
            {"quota_windows": [window("weekly", 80), window("short", None, "unknown")]},
            "quota_unknown",
        ),
        ({"provider_reported": {"ordinary_usage_allowed": False}}, "quota_restricted"),
        ({"individual_limit": {"remaining_percent": 0}}, "quota_exhausted"),
        ({"credits": {"has_credits": True}}, "billing"),
        ({"credits": None}, "billing"),
        ({"credits": {"has_credits": False}}, "billing"),
        ({"credits": {"has_credits": False, "unlimited": True}}, "billing"),
        ({"credits": {"has_credits": 0, "unlimited": False}}, "billing"),
        ({"provider_reported": None}, "billing"),
        ({"provider_reported": {"ordinary_usage_allowed": True}}, "billing"),
        (
            {
                "provider_reported": {
                    "ordinary_usage_allowed": True,
                    "spend_control_reached": True,
                }
            },
            "quota_restricted",
        ),
        (
            {
                "provider_reported": {
                    "ordinary_usage_allowed": "true",
                    "spend_control_reached": False,
                }
            },
            "billing",
        ),
        ({"stale": True}, "quota_stale"),
        ({"individual_limit": {"remaining_percent": False}}, "quota_unknown"),
    ],
)
def test_all_quota_windows_and_provider_restrictions_apply(changes, code):
    result = preview(
        TaskSpec(category="coding", essential=True), [model()], quota(80, **changes)
    )
    assert result.rejected[0].admission.code == code


def test_lowest_reported_window_and_individual_limit_determine_band():
    supplied = quota(
        90,
        quota_windows=[window("short", 40), window("weekly", 70)],
        individual_limit={"remaining_percent": 20},
    )
    assert (
        preview(TaskSpec(category="coding"), [model()], supplied).selected.quota_band
        == "reserve"
    )


@pytest.mark.parametrize(
    "bad", [True, False, -1, 101, float("inf"), float("nan"), "50"]
)
def test_normalized_pool_and_window_percentages_are_strict(bad):
    with pytest.raises(ValidationError):
        quota(bad)
    with pytest.raises(ValidationError):
        quota(50, quota_windows=[window("weekly", bad)])


def test_go_requires_window_status_without_codex_credit_flags():
    evidence = snapshot(opencode_go=provider([pool("opencode-go", 50)]))
    task = TaskSpec(category="coding")
    assert preview(task, [go_model("a")], evidence).selected
    evidence.providers["opencode_go"].pools[0].quota_windows[0].provider_status = None
    assert (
        preview(task, [go_model("a")], evidence).rejected[0].admission.code
        == "quota_unknown"
    )


def test_shared_go_pool_excludes_every_model_in_that_pool():
    models = [go_model("a"), go_model("b"), model()]
    supplied = snapshot(
        opencode_go=provider([pool("opencode-go", 0)]),
        codex=provider([pool("codex", 50)]),
    )
    choice = preview(
        TaskSpec(category="coding", preferred_provider="opencode_go"), models, supplied
    )
    assert choice.selected.provider == "codex"
    assert not choice.fallbacks
    assert [item.admission.code for item in choice.rejected] == [
        "quota_exhausted",
        "quota_exhausted",
    ]


@pytest.mark.parametrize(
    "quota_provider, code",
    [
        (
            provider(
                [],
                state="unavailable",
                fresh=False,
                age_seconds=None,
                retrieved_at=None,
            ),
            "quota_unavailable",
        ),
        (
            provider(
                [pool("codex", None, status="unknown", quota_windows=[])],
                state="stale",
                stale=True,
                fresh=False,
            ),
            "quota_stale",
        ),
        (
            provider([pool("codex", None, status="unknown", quota_windows=[])]),
            "quota_unknown",
        ),
        (
            provider([pool("codex", 80)], retrieved_at=NOW - timedelta(seconds=301)),
            "quota_stale",
        ),
        (provider([pool("codex", 80)], age_seconds=301), "quota_stale"),
        (provider([pool("codex", 80), pool("codex", 70)]), "quota_unknown"),
    ],
)
def test_unknown_stale_unavailable_and_ambiguous_pools(quota_provider, code):
    result = preview(
        TaskSpec(category="coding"), [model()], snapshot(codex=quota_provider)
    )
    assert result.status == "blocked"
    assert result.refresh_providers == ["codex"]
    assert result.rejected[0].admission.code == code


def test_an_alternative_can_be_selected_while_other_quota_is_unknown():
    result = preview(TaskSpec(category="coding"), [go_model("a"), model()], quota(54))
    assert result.selected.provider == "codex"
    assert result.refresh_providers == ["opencode_go"]


@pytest.mark.parametrize("age, allowed", [(299, True), (300, True), (301, False)])
def test_quota_age_boundary(age, allowed):
    state = provider(
        [pool("codex", 50)], retrieved_at=NOW - timedelta(seconds=age), age_seconds=age
    )
    result = preview(TaskSpec(category="coding"), [model()], snapshot(codex=state))
    assert (result.status == "selected") == allowed


@pytest.mark.parametrize(
    "model_changes, task_changes, code",
    [
        ({"enabled": False}, {}, "disabled"),
        ({"billing_verified": False}, {}, "billing"),
        ({"billing": "ineligible", "billing_verified": False}, {}, "billing"),
        ({"model_evidence": "unverified"}, {}, "model_unverified"),
        ({"max_risk": "low"}, {"risk": "high"}, "risk"),
        ({"max_complexity": "simple"}, {"complexity": "complex"}, "complexity"),
        ({}, {"required_capabilities": ["vision"]}, "capabilities"),
        ({"context_tokens": None}, {"context_tokens": 1}, "context"),
        ({}, {"context_tokens": 64001}, "context"),
        ({}, {"required_options": [{"id": "effort", "value": "high"}]}, "options"),
        (
            {},
            {"required_options": [{"id": "thought_level", "value": "normal"}]},
            "options",
        ),
    ],
)
def test_hard_requirements_override_explicit_preferences(
    model_changes, task_changes, code
):
    task = TaskSpec.model_validate(
        {
            "category": "coding",
            "preferred_provider": "codex",
            "preferred_model": "model-a",
            **task_changes,
        }
    )
    result = preview(task, [model(**model_changes)], quota(80))
    assert result.status == "blocked"
    assert result.rejected[0].admission.code == code


def test_free_visibility_does_not_imply_unlimited_quota():
    free = model(
        provider="opencode_free",
        model="opencode/test-free",
        billing="free",
        quota_pool=None,
    )
    result = preview(TaskSpec(category="coding"), [free], quota(100))
    assert result.status == "blocked"
    assert not result.refresh_providers
    assert result.rejected[0].admission.code == "quota_untracked"


def test_provider_and_exact_model_preferences_and_supported_options():
    codex = model()
    go = go_model("a")
    supplied = snapshot(
        opencode_go=provider([pool("opencode-go", 50)]),
        codex=provider([pool("codex", 99)]),
    )
    task = TaskSpec(
        category="coding",
        preferred_provider="opencode_go",
        independent_review=True,
        required_options=[ModelOption(id="effort", value="advanced")],
    )
    choice = preview(task, [go, codex], supplied)
    assert choice.selected.provider == "opencode_go"
    assert choice.selected.selection.options[0].value == "advanced"
    assert choice.selected.allowed_options == {"effort": ["normal", "advanced"]}
    assert choice.fallbacks[0].provider == "codex"
    assert choice.independent_review
    assert any("Independent review" in warning for warning in choice.warnings)
    specific = task.model_copy(update={"preferred_model": "model-a"})
    assert preview(specific, [go, codex], supplied).selected.provider == "codex"


def test_ties_use_exact_ids_and_ignore_raw_percentages_across_providers():
    a = model(provider_instance_id="test-z", model="a")
    b = go_model("b", provider_instance_id="test-a")
    c = go_model("a", provider_instance_id="test-a")
    supplied = snapshot(
        opencode_go=provider([pool("opencode-go", 50)]),
        codex=provider([pool("codex", 99)]),
    )
    for models in ([a, b, c], [c, b, a]):
        choice = preview(TaskSpec(category="coding"), models, supplied)
        assert choice.selected.selection.model == c.model
        assert [candidate.selection.model for candidate in choice.fallbacks] == [
            b.model,
            a.model,
        ]


def test_revalidation_of_a_fallback_uses_current_quota_catalog_and_registry():
    a, b = model(), go_model("b")
    registry = ModelRegistry(models=[a, b])
    task = TaskSpec(category="coding", preferred_provider="codex")
    both = snapshot(
        codex=provider([pool("codex", 90)]),
        opencode_go=provider([pool("opencode-go", 90)]),
    )
    choice = route(task, registry, both, POLICY, catalog=catalog(a, b), now=NOW)
    assert choice.selected.availability == "advertised"
    selection = choice.fallbacks[0].selection
    current_catalog = catalog(a, b)

    def admit(
        quota_data=both,
        available=current_catalog,
        current=registry,
        candidate=selection,
    ):
        return check_admission(
            task, current, candidate, quota_data, POLICY, catalog=available, now=NOW
        )

    assert admit().allowed
    spent = snapshot(opencode_go=provider([pool("opencode-go", 0)]))
    assert admit(quota_data=spent).code == "quota_exhausted"
    assert (
        admit(available=catalog(a, b, timestamp=NOW - timedelta(seconds=301))).code
        == "availability_unverified"
    )
    assert admit(available=catalog(a)).code == "availability_unverified"
    assert admit(available=None).code == "availability_unverified"
    assert admit(available=catalog(a, b, can_run=False)).code == "provider_unavailable"
    assert (
        admit(
            current=ModelRegistry(models=[a, b.model_copy(update={"enabled": False})])
        ).code
        == "disabled"
    )
    assert (
        admit(
            current=ModelRegistry(
                models=[a, b.model_copy(update={"billing_verified": False})]
            )
        ).code
        == "billing"
    )
    assert admit(current=ModelRegistry(models=[a])).code == "unregistered"
    assert (
        admit(
            candidate=ProviderSelection(
                provider_instance_id=b.provider_instance_id, model=b.model
            )
        ).code
        == "options"
    )


def test_catalog_can_deny_changed_options_and_codex_priority_is_never_admitted():
    item = model()
    changed = model(allowed_options={"effort": ["other"]}, default_options=[])
    result = preview(
        TaskSpec(category="coding"), [item], quota(), catalog=catalog(changed)
    )
    assert result.rejected[0].admission.code == "options"
    unavailable = preview(
        TaskSpec(category="coding"),
        [item],
        quota(),
        catalog=catalog(item, can_run=False),
    )
    assert unavailable.rejected[0].admission.code == "provider_unavailable"
    item = model(
        allowed_options={"serviceTier": ["default", "priority"]}, default_options=[]
    )
    request = TaskSpec(
        category="coding",
        required_options=[ModelOption(id="serviceTier", value="priority")],
    )
    assert preview(request, [item], quota()).rejected[0].admission.code == "billing"


@pytest.mark.parametrize(
    "bad_route",
    [
        {"policy": {"quality_at": 20, "efficient_at": 40}},
        {"policy": {"max_quota_age_seconds": 301}},
        {"policy": {"reserve_at": 0}},
        {"policy": {"unexpected": True}},
        {"models": [{"provider": "codex"}]},
        {"models": "all"},
    ],
)
def test_malformed_registry_configuration(tmp_path, bad_route):
    path = tmp_path / "models.yaml"
    path.write_text(json.dumps({"models": [], **bad_route}), encoding="utf-8")
    with pytest.raises(ValidationError):
        RoutingConfig.load(path)


def test_duplicate_models_and_independent_go_pools_are_invalid():
    with pytest.raises(ValidationError):
        ModelRegistry(models=[model(), model()])
    with pytest.raises(ValidationError):
        go_model("a", quota_pool="model-a")


def test_cli_selects_from_a_windows_quota_file_without_network(
    tmp_path, capsys, monkeypatch
):
    registry_path = tmp_path / "models.yaml"
    registry_path.write_text(
        ModelRegistry(models=[model()]).model_dump_json(), encoding="utf-8-sig"
    )
    task_path = tmp_path / "task.yaml"
    task_path.write_text(
        "category: coding\nrequired_capabilities: [code]\n", encoding="utf-8-sig"
    )
    quota_path = tmp_path / "quota.json"
    measured = quota(55)
    now = datetime.now(UTC)
    measured.generated_at = measured.providers["codex"].retrieved_at = now
    quota_path.write_text(measured.model_dump_json(by_alias=True), encoding="utf-8-sig")
    quota_adapter = Mock()
    t3_adapter = Mock()
    monkeypatch.setattr(cli, "QuotaAdapter", quota_adapter)
    monkeypatch.setattr(cli, "T3Adapter", t3_adapter)
    assert (
        cli.main(
            [
                "route",
                "--task",
                str(task_path),
                "--registry",
                str(registry_path),
                "--quota-json",
                str(quota_path),
            ]
        )
        == 0
    )
    decision = json.loads(capsys.readouterr().out)
    assert decision["selected"]["selection"]["model"] == "model-a"
    assert decision["selected"]["quota_band"] == "quality"
    assert decision["selected"]["availability"] == "unverified"
    quota_adapter.assert_not_called()
    t3_adapter.assert_not_called()


def role_profile(name="z", **fields):
    return model(
        **{
            "model": name,
            "efficiency": "premium",
            "capabilities": ["reasoning", "review", "code"],
            "allowed_options": {"reasoningEffort": ["low", "medium", "high"]},
            "default_options": [{"id": "reasoningEffort", "value": "low"}],
            "roles": {
                "planner": {"priority": 95, "effort": "high"},
                "reviewer": {"priority": 80, "effort": "medium"},
            },
            **fields,
        }
    )


@pytest.mark.parametrize(
    "role,effort",
    [
        ("planner", "high"),
        ("reviewer", "medium"),
        ("worker", "low"),
        ("correction", "low"),
    ],
)
def test_role_effort_checked_at_preview_and_admission(role, effort):
    item = role_profile()
    task = TaskSpec(category="coding")
    models = ModelRegistry(models=[item])
    result = preview(task, [item], quota(), role=role, catalog=catalog(item))
    selection = result.selected.selection
    assert selection.options == [ModelOption(id="reasoningEffort", value=effort)]

    def admit():
        return check_admission(
            task,
            models,
            selection,
            quota(),
            POLICY,
            role=role,
            catalog=catalog(item),
            now=NOW,
        )

    assert admit().allowed
    selection.options = []
    assert admit().code == "options"
    item.allowed_options["reasoningEffort"].remove(effort)
    with pytest.raises(ValidationError):
        ModelRegistry(models=[item])


def test_invalid_role_configuration_or_current_option_evidence():
    for roles in (
        {"planner": {"effort": "unknown"}},
        {"reviewer": {"priority": 101}},
        {"coding": {"priority": 50}},
    ):
        with pytest.raises(ValidationError):
            role_profile(roles=roles)
    item = role_profile()
    limited = role_profile(allowed_options={"reasoningEffort": ["low"]}, roles={})
    task = TaskSpec(category="coding")
    for role in ("planner", "reviewer"):
        result = preview(task, [item], quota(), role=role, catalog=catalog(limited))
        assert not result.selected and result.rejected[0].admission.code == "options"
        selected = preview(task, [item], quota(), role=role).selected.selection
        check = check_admission(
            task,
            ModelRegistry(models=[item]),
            selected,
            quota(),
            POLICY,
            role=role,
            catalog=catalog(limited),
            now=NOW,
        )
        assert check.code == "options"
        assert not preview(
            task, [item], quota(), role=role, catalog=catalog(model())
        ).selected
        assert not preview(task, [model()], quota(), role=role).selected


@pytest.mark.parametrize("role", ["planner", "reviewer"])
@pytest.mark.parametrize(
    "pct,risk,essential,code",
    [
        (25, "low", False, "eligible"),
        (24, "low", False, "quota_reserve"),
        (10, "high", False, "eligible"),
        (10, "low", True, "eligible"),
        (9, "high", False, "quota_essential_only"),
        (1, "low", True, "eligible"),
        (0, "high", True, "quota_exhausted"),
    ],
)
def test_role_priority_never_overrides_admission(role, pct, risk, essential, code):
    item = role_profile()
    task = TaskSpec(category="design", risk=risk, essential=essential)
    decision = preview(task, [item], quota(pct), role=role)
    assert bool(decision.selected) == (code == "eligible")
    selection = preview(task, [item], quota(), role=role).selected.selection
    check = check_admission(
        task,
        ModelRegistry(models=[item]),
        selection,
        quota(pct),
        POLICY,
        role=role,
        catalog=catalog(item),
        now=NOW,
    )
    assert check.code == code


@pytest.mark.parametrize("role", ["planner", "reviewer"])
def test_quality_and_efficient_policy_uses_explicit_preferences(role):
    strong = role_profile()
    balanced = role_profile("b", efficiency="balanced", roles={role: {"priority": 60}})
    cheap = role_profile(
        "a",
        efficiency="efficient",
        preferred_tasks=["coding"],
        roles={role: {"priority": 10}},
    )
    profiles = [cheap, balanced, strong]

    def pick(pct, complexity="simple"):
        task = TaskSpec(category="coding", complexity=complexity)
        return preview(task, profiles, quota(pct), role=role).selected.selection.model

    assert pick(50) == "z"
    assert pick(49) == "b"
    assert pick(25, "complex") == "z"
    assert pick(24) == "b"
    cheap.roles[role].priority = 100
    assert pick(50) == "a"
    for q, code in [
        (quota(100, stale=True), "quota_stale"),
        (quota(100, credits={"has_credits": True, "unlimited": False}), "billing"),
    ]:
        result = preview(TaskSpec(category="review"), profiles, q, role=role)
        assert not result.selected and {i.admission.code for i in result.rejected} == {
            code
        }


@pytest.mark.parametrize("role", ["worker", "correction", "planner", "reviewer"])
def test_band_breaks_efficient_ties_without_comparing_percentages(role):
    first = role_profile(efficiency="efficient")
    other = go_model(
        "second",
        efficiency="efficient",
        capabilities=first.capabilities,
        roles={"planner": {"priority": 95}, "reviewer": {"priority": 80}},
    )

    def pick(pct):
        q = snapshot(
            codex=provider([pool("codex", pct)]),
            opencode_go=provider([pool("opencode-go", 100)]),
        )
        return preview(
            TaskSpec(category="coding"), [other, first], q, role=role
        ).selected.provider

    assert pick(49) == "opencode_go"
    assert pick(50) == "codex"


def test_bundled_roles_are_inert_until_confirmed_and_optional_for_legacy_profiles(
    confirmed_registry,
):
    public = RoutingConfig.load()
    assert all(not m.enabled and not m.billing_verified for m in public.models)
    assert not preview(
        TaskSpec(category="planning"), public.models, quota(), role="planner"
    ).selected
    legacy = model(capabilities=["reasoning"])
    assert not legacy.roles
    assert (
        preview(
            TaskSpec(category="planning"), [legacy], quota(), role="planner"
        ).selected.selection.options
        == legacy.default_options
    )
    active = RoutingConfig.load(confirmed_registry)
    q = snapshot(
        codex=provider([pool("codex", 100)]),
        antigravity=provider([pool("gemini-models", 100)]),
        opencode_go=provider([pool("opencode-go", 100)]),
    )
    for role, expected in [
        ("planner", "gpt-6.3-astra"),
        ("reviewer", "gpt-6.2-astra"),
        ("worker", "gemini-4-hydrogen"),
        ("correction", "gemini-4-hydrogen"),
    ]:
        choice = preview(
            TaskSpec(category="coding", required_capabilities=["code"]),
            active.models,
            q,
            role=role,
            catalog=catalog(*active.models),
        )
        assert choice.selected.selection.model == expected
