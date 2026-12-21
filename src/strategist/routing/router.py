"""Choose among eligible models and independently recheck a planned dispatch."""

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from strategist.adapters.t3_catalog import T3Catalog
from strategist.routing.registry import (
    EFFORT_OPTIONS,
    DifficultyPreset,
    JobKind,
    ModelEntry,
    ModelIdentity,
    ModelRegistry,
    RoutingPolicy,
)
from strategist.schemas import (
    AllowancePool,
    ModelOption,
    ProviderQuota,
    ProviderSelection,
    QuotaProvider,
    QuotaSnapshot,
    RoutingProvider,
    TaskSpec,
)

QuotaBand = Literal["quality", "efficient", "reserve", "essential_only"]
_RISKS = ("low", "medium", "high")
_COMPLEXITIES = ("simple", "moderate", "complex")
_EFFICIENCIES = ("efficient", "balanced", "premium")
_BANDS = ("quality", "efficient", "reserve", "essential_only")
_REFRESH_REASONS = {"quota_unknown", "quota_stale", "quota_unavailable"}
_DRIVERS = {
    "codex": "codex",
    "antigravity": "antigravity",
    "opencode_go": "opencode",
    "opencode_free": "opencode",
    "ollama": "opencode",
}


class Admission(BaseModel):
    allowed: bool = False
    code: str
    reason: str
    quota_band: QuotaBand | None = None


class RoutingCandidate(BaseModel):
    provider: RoutingProvider
    selection: ProviderSelection
    quota_pool: str
    quota_band: QuotaBand
    availability: Literal["advertised", "unverified"]
    allowed_options: dict[str, list[str | bool]]
    reason: str


class RejectedModel(BaseModel):
    provider_instance_id: str
    model: str
    admission: Admission


class RoutingDecision(BaseModel):
    difficulty: int | None = None
    status: Literal["selected", "blocked"]
    selected: RoutingCandidate | None = None
    fallbacks: list[RoutingCandidate] = Field(default_factory=list)
    rejected: list[RejectedModel] = Field(default_factory=list)
    explanation: str
    warnings: list[str] = Field(default_factory=list)
    refresh_providers: list[QuotaProvider] = Field(default_factory=list)
    independent_review: bool = False


def _selection(
    model: ModelEntry, task: TaskSpec, role: JobKind, preset: DifficultyPreset | None
) -> tuple[ProviderSelection, int | None]:
    options = {option.id: option for option in model.default_options}
    preference = model.roles.get(role)
    effort = preference.effort if preference else None
    position = None
    if preset:
        for index, candidate in enumerate(preset.choices(role)):
            if candidate.matches(model):
                position, effort = index, candidate.effort
                break
    if effort is not None:
        key = EFFORT_OPTIONS[model.provider]
        options[key] = ModelOption(id=key, value=effort)
    options.update((option.id, option) for option in task.required_options)
    return ProviderSelection(
        provider_instance_id=model.provider_instance_id,
        model=model.model,
        options=[options[key] for key in sorted(options)],
    ), position


def _eligibility(
    model: ModelEntry,
    task: TaskSpec,
    options: list[ModelOption],
    registry: ModelRegistry,
    role: JobKind,
) -> Admission | None:
    if not registry.providers.get(model.provider, True):
        return Admission(
            code="provider_disabled", reason="The provider group is disabled."
        )
    if not model.enabled:
        return Admission(code="disabled", reason="The registry entry is disabled.")
    billing = "free" if model.provider == "opencode_free" else "subscription"
    if not model.billing_verified or model.billing != billing:
        return Admission(
            code="billing",
            reason="Subscription or free billing is unverified for this instance.",
        )
    if model.model_evidence == "unverified":
        return Admission(
            code="model_unverified",
            reason="The model identifier has no verification evidence.",
        )
    if _RISKS.index(task.risk) > _RISKS.index(model.max_risk):
        return Admission(
            code="risk", reason="The task exceeds the configured risk ceiling."
        )
    if _COMPLEXITIES.index(task.complexity) > _COMPLEXITIES.index(model.max_complexity):
        return Admission(
            code="complexity",
            reason="The task exceeds the configured complexity ceiling.",
        )
    required = set(task.required_capabilities)
    if role == "planner":
        required.add("reasoning")
    elif role == "reviewer":
        required.add("review")
    missing = sorted(required.difference(model.capabilities))
    if missing:
        return Admission(
            code="capabilities",
            reason="Missing required capabilities: " + ", ".join(missing),
        )
    if (
        task.context_tokens is not None
        and (model.context_tokens or 0) < task.context_tokens
    ):
        return Admission(
            code="context", reason="The configured context limit cannot cover the task."
        )
    for option in options:
        if option.value not in model.allowed_options.get(option.id, []):
            return Admission(
                code="options",
                reason="The configured model cannot use a requested option value.",
            )
        if (
            model.provider == "codex"
            and option.id == "serviceTier"
            and option.value != "default"
        ):
            return Admission(
                code="billing",
                reason="Only the standard Codex service tier is permitted.",
            )
    return None


def _availability(
    model: ModelEntry,
    options: list[ModelOption],
    catalog: T3Catalog | None,
    policy: RoutingPolicy,
    now: datetime,
) -> Admission | None:
    if catalog is None or not catalog_is_current(catalog, policy, now):
        return Admission(
            code="availability_unverified",
            reason="A current T3 capability catalog is required for dispatch.",
        )
    providers = [
        item
        for item in catalog.providers
        if item.provider_instance_id == model.provider_instance_id
    ]
    if len(providers) != 1:
        return Admission(
            code="availability_unverified",
            reason="The current catalog does not identify a unique provider instance.",
        )
    provider = providers[0]
    if (
        provider.driver_kind != _DRIVERS[model.provider]
        or not provider.can_run_child_task
        or provider.constraints
    ):
        return Admission(
            code="provider_unavailable",
            reason="The current T3 catalog reports provider constraints or a driver mismatch.",
        )
    listed = [item for item in provider.models if item.id == model.model]
    if len(listed) != 1:
        return Admission(
            code="availability_unverified",
            reason={
                "omitted": (
                    "T3 search budget exhausted. This omitted identity was not searched. "
                    "Supply a fresh catalog containing the exact model."
                    if not catalog.remaining_searches
                    else "The abbreviated T3 listing omitted this identity. Refresh model discovery."
                ),
                "missing": "The exact model ID is missing from the T3 catalog.",
                "ambiguous": "T3 returned ambiguous exact model evidence.",
            }.get(
                catalog.discovery_status(model.provider_instance_id, model.model),
                "Exact T3 discovery evidence is unavailable. Retry discovery later.",
            ),
        )
    support = {item.id: item.values for item in listed[0].options or []}
    for option in options:
        if option.value not in support.get(option.id, []):
            return Admission(
                code="options",
                reason="The current T3 catalog does not advertise a requested option value.",
            )
    return None


def catalog_is_current(
    catalog: T3Catalog, policy: RoutingPolicy, now: datetime
) -> bool:
    return catalog.captured_at is not None and (
        0
        <= (now - catalog.captured_at).total_seconds()
        <= policy.max_catalog_age_seconds
    )


def quota_admission(
    model: ModelEntry,
    task: TaskSpec,
    quota: QuotaSnapshot | None,
    policy: RoutingPolicy,
    now: datetime,
) -> Admission:
    if model.provider in ("opencode_free", "ollama"):
        return Admission(
            code="quota_untracked",
            reason="No automatic admission policy exists for this provider group.",
        )
    provider = quota.providers.get(model.provider) if quota is not None else None
    if provider is None or provider.state == "unavailable":
        return Admission(
            code="quota_unavailable",
            reason="The provider has no usable quota snapshot.",
        )
    if not quota_is_current(provider, policy, now):
        return Admission(
            code="quota_stale",
            reason="The quota snapshot is stale or exceeds the policy age limit.",
        )

    pools = [pool for pool in provider.pools if pool.pool == model.quota_pool]
    if len(pools) != 1:
        return Admission(
            code="quota_unknown",
            reason="The mapped quota pool is missing or ambiguous.",
        )
    pool = pools[0]
    if pool.stale:
        return Admission(
            code="quota_stale",
            reason="The quota pool is stale. Refresh quota before dispatch.",
        )
    status, binding = pool_capacity(pool)
    if status in ("exhausted", "restricted"):
        return Admission(
            code=f"quota_{status}", reason=f"The provider quota is {status}."
        )
    credits = pool.credits or {}
    if model.provider == "codex" and any(
        credits.get(key) is True for key in ("has_credits", "unlimited")
    ):
        return Admission(
            code="billing",
            reason="Codex reports credits that could be used after the included allowance.",
        )
    if model.provider == "codex":
        reported = pool.provider_reported or {}
        if (
            credits.get("has_credits") is not False
            or credits.get("unlimited") is not False
            or reported.get("ordinary_usage_allowed") is not True
            or reported.get("spend_control_reached") is not False
            or reported.get("rate_limit_reached_type") is not None
        ):
            return Admission(
                code="billing",
                reason="Codex spending or credit evidence is incomplete or inconsistent. Check the account and refresh quota.",
            )
    if model.provider == "opencode_go" and any(
        window.provider_status is None for window in pool.quota_windows
    ):
        return Admission(
            code="quota_unknown",
            reason="Go window status is missing. Refresh quota before dispatch.",
        )
    if binding is None:
        return Admission(
            code="quota_unknown",
            reason="An applicable quota window or limit has unknown allowance.",
        )
    band = quota_band(binding, policy)
    if (
        band == "reserve"
        and model.efficiency == "premium"
        and not (task.essential or task.risk == "high")
    ):
        return Admission(
            code="quota_reserve",
            quota_band=band,
            reason="Premium capacity is reserved for essential or high-risk work.",
        )
    if band == "essential_only" and not task.essential:
        return Admission(
            code="quota_essential_only",
            quota_band=band,
            reason="The pool is reserved for essential work below the lowest threshold.",
        )
    return Admission(
        allowed=True,
        code="eligible",
        quota_band=band,
        reason=f"The binding quota is in the {band.replace('_', ' ')} band.",
    )


def quota_is_current(
    provider: ProviderQuota, policy: RoutingPolicy, now: datetime
) -> bool:
    return (
        provider.state in ("live", "cached")
        and provider.error is None
        and provider.fresh
        and not provider.stale
        and provider.retrieved_at is not None
        and provider.age_seconds is not None
        and provider.age_seconds <= policy.max_quota_age_seconds
        and 0
        <= (now - provider.retrieved_at).total_seconds()
        <= policy.max_quota_age_seconds
    )


def pool_capacity(pool: AllowancePool) -> tuple[str, float | None]:
    if pool.stale:
        return "unknown", None
    entries = [pool, *pool.quota_windows]
    reported = pool.provider_reported or {}
    individual = pool.individual_limit
    remaining = [entry.remaining_percent for entry in entries]
    if individual is not None:
        percent = individual.get("remaining_percent")
        remaining.append(
            percent if type(percent) in (int, float) and 0 <= percent <= 100 else None
        )

    if any(entry.status == "exhausted" for entry in entries) or 0 in remaining:
        return "exhausted", None
    if (
        pool.restrictions
        or any(entry.status == "restricted" for entry in entries)
        or reported.get("ordinary_usage_allowed") is False
        or reported.get("spend_control_reached") is True
        or reported.get("rate_limit_reached_type")
        or any(
            window.provider_status is not None
            and str(window.provider_status).lower() != "ok"
            for window in pool.quota_windows
        )
    ):
        return "restricted", None
    if (
        not pool.quota_windows
        or any(entry.status != "available" for entry in entries)
        or None in remaining
    ):
        return "unknown", None

    return "available", min(percent for percent in remaining if percent is not None)


def quota_band(percent: float, policy: RoutingPolicy) -> QuotaBand:
    if percent >= policy.quality_at:
        return "quality"
    if percent >= policy.efficient_at:
        return "efficient"
    if percent >= policy.reserve_at:
        return "reserve"
    return "essential_only"


def check_admission(
    task: TaskSpec,
    registry: ModelRegistry,
    selection: ProviderSelection,
    quota: QuotaSnapshot | None,
    policy: RoutingPolicy,
    *,
    role: JobKind = "worker",
    preset: DifficultyPreset | None = None,
    catalog: T3Catalog | None = None,
    now: datetime | None = None,
) -> Admission:
    """Revalidate the exact selection immediately before dispatch, including fallbacks."""
    now = now if now is not None else datetime.now(UTC)
    model = next(
        (
            item
            for item in registry.models
            if (item.provider_instance_id, item.model)
            == (selection.provider_instance_id, selection.model)
        ),
        None,
    )
    if model is None:
        return Admission(
            code="unregistered",
            reason="The exact provider instance and model are absent from the registry.",
        )
    expected, _ = _selection(model, task, role, preset)
    if {op.id: op.value for op in selection.options} != {
        op.id: op.value for op in expected.options
    }:
        return Admission(
            code="options",
            reason="The dispatch options differ from the current task and registry selection.",
        )
    denial = _eligibility(model, task, expected.options, registry, role)
    if denial is not None:
        return denial
    quota_check = quota_admission(model, task, quota, policy, now)
    if not quota_check.allowed:
        return quota_check
    return _availability(model, expected.options, catalog, policy, now) or quota_check


def route(
    task: TaskSpec,
    registry: ModelRegistry,
    quota: QuotaSnapshot | None,
    policy: RoutingPolicy,
    *,
    role: JobKind = "worker",
    preset: DifficultyPreset | None = None,
    recommendation: ModelIdentity | None = None,
    reuse_planner: bool = False,
    catalog: T3Catalog | None = None,
    require_available: bool = False,
    now: datetime | None = None,
) -> RoutingDecision:
    """Preview a selection without I/O. Quota percentages only determine local bands."""
    now = now if now is not None else datetime.now(UTC)
    candidates = []
    rejected = []
    refresh = set()
    for model in sorted(
        registry.models, key=lambda item: (item.provider_instance_id, item.model)
    ):
        selection, position = _selection(model, task, role, preset)
        availability = None
        policy_check = _eligibility(
            model, task, selection.options, registry, role
        ) or quota_admission(model, task, quota, policy, now)
        if policy_check.code in _REFRESH_REASONS and model.provider not in (
            "opencode_free",
            "ollama",
        ):
            refresh.add(model.provider)
        if policy_check.allowed:
            availability = _availability(model, selection.options, catalog, policy, now)
            if availability is not None and (
                availability.code != "availability_unverified"
                or require_available
                or (catalog is not None and (preset or role in ("planner", "reviewer")))
            ):
                policy_check = availability
        if (
            not policy_check.allowed
            or policy_check.quota_band is None
            or model.quota_pool is None
        ):
            rejected.append(
                RejectedModel(
                    provider_instance_id=model.provider_instance_id,
                    model=model.model,
                    admission=policy_check,
                )
            )
            continue

        preferred_model = task.preferred_model == model.model
        preferred_provider = task.preferred_provider == model.provider
        conserve = (
            policy_check.quota_band != "quality" and model.efficiency != "efficient"
        )
        band = policy_check.quota_band
        band_rank = _BANDS.index(band)
        preference = model.roles.get(role)
        priority = preference.priority if preference else 0
        preferred_task = not priority and task.category in model.preferred_tasks
        # A positive role priority opts into the preferred group. Neutral
        # profiles retain the ordinary ordering, including older registries.
        role_key = (1,)
        reasons = [policy_check.reason]
        # Conserve scarcer bands before comparing configured positions.
        preset_key = (1,)
        if position is not None:
            preset_key = (0, band_rank, position)
            reasons.append(
                f"Difficulty {preset.level}, {role} choice {position + 1}, ordered within quota band."
            )
        recommended = (
            role == "worker"
            and recommendation is not None
            and recommendation.matches(model)
        )
        if recommended:
            reasons.append(
                "Planner requested its model for a separate worker dispatch."
                if reuse_planner
                else "Planner recommendation breaks otherwise equal worker choices."
            )
        if priority and position is None:
            class_rank = 0
            if band == "efficient" and task.complexity != "complex":
                class_rank = ("balanced", "efficient", "premium").index(
                    model.efficiency
                )
                reasons.append(
                    "Routine work in the efficient band favours balanced profiles."
                )
            role_key = (0, band_rank, class_rank, -priority)
            reasons.append(f"Configured {role} priority {priority}.")
        key = (
            not preferred_model,
            not preferred_provider,
            not (reuse_planner and recommended),
            preset_key,
            role_key,
            conserve,
            not preferred_task,
            _EFFICIENCIES.index(model.efficiency),
            band_rank,
            not recommended,
            model.provider_instance_id,
            model.model,
        )
        if preferred_model or preferred_provider:
            reasons.append("Matches an explicit task preference.")
        if preferred_task:
            reasons.append(f"Preferred for {task.category} tasks.")
        if model.efficiency == "efficient" and policy_check.quota_band != "quality":
            reasons.append("Efficient option under the current quota band.")
        candidates.append(
            (
                key,
                RoutingCandidate(
                    provider=model.provider,
                    selection=selection,
                    quota_pool=model.quota_pool,
                    quota_band=policy_check.quota_band,
                    allowed_options=model.allowed_options,
                    availability="advertised" if availability is None else "unverified",
                    reason=" ".join(reasons),
                ),
            )
        )

    ordered = [item for _, item in sorted(candidates, key=lambda pair: pair[0])]
    warnings = []
    if ordered:
        warnings.append(
            "Recheck current quota and T3 availability before dispatching any candidate."
        )
    if refresh:
        warnings.append(
            "Some quota is unknown, stale, or unavailable. Refresh only if a new query is warranted."
        )
    needs_review = role != "reviewer" and (
        task.independent_review
        or task.risk == "high"
        or (
            preset is not None
            and preset.review == "complex"
            and task.complexity == "complex"
        )
    )
    if needs_review:
        warnings.append(
            "Independent review is required and needs a separate routing decision."
        )
    return RoutingDecision(
        difficulty=preset.level if preset else None,
        status="selected" if ordered else "blocked",
        selected=ordered[0] if ordered else None,
        fallbacks=ordered[1:],
        rejected=rejected,
        explanation=ordered[0].reason
        if ordered
        else "No configured model meets task, billing, and quota requirements.",
        warnings=warnings,
        refresh_providers=sorted(refresh),
        independent_review=needs_review,
    )
