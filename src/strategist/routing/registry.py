"""Human-edited routing preferences, billing attestations, and quota thresholds."""

from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from strategist.paths import CONFIG_DIR
from strategist.schemas import (
    Argument,
    ModelOption,
    RoutingProvider,
    TaskComplexity,
    TaskRisk,
    TaskSpec,
)


class _ConfigModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


Difficulty = Annotated[int, Field(ge=0, le=5)]


def parse_difficulty(value: str) -> int:
    if value not in ("0", "1", "2", "3", "4", "5"):
        raise ValueError("Difficulty must be a single digit from 0 to 5.")
    return int(value)


class RoutingPolicy(_ConfigModel):
    default_difficulty: Difficulty = 2
    unattended_wait_seconds: int = Field(default=28800, ge=0, le=86400)
    interactive_wait_seconds: int = Field(default=900, ge=0, le=86400)
    quality_at: Annotated[float, Field(gt=0, le=100)] = 50
    efficient_at: Annotated[float, Field(gt=0, le=100)] = 25
    reserve_at: Annotated[float, Field(gt=0, le=100)] = 10
    max_quota_age_seconds: Annotated[int, Field(gt=0, le=300)] = 300
    max_catalog_age_seconds: Annotated[int, Field(gt=0)] = 300

    @model_validator(mode="after")
    def ordered_thresholds(self) -> Self:
        if not self.quality_at > self.efficient_at > self.reserve_at:
            raise ValueError(
                "Thresholds must descend from quality to efficient to reserve."
            )
        return self


JobKind = Literal["planner", "worker", "correction", "reviewer"]
EFFORT_OPTIONS = {
    "codex": "reasoningEffort",
    "antigravity": "thought_level",
    "opencode_go": "variant",
}


class RolePreference(_ConfigModel):
    priority: int = Field(default=0, ge=0, le=100)
    effort: Argument | None = None


class ModelEntry(_ConfigModel):
    provider: RoutingProvider
    provider_instance_id: Argument
    model: Argument
    quota_pool: Argument | None = None
    enabled: bool = False
    billing: Literal["subscription", "free", "ineligible", "unverified"] = "unverified"
    billing_verified: bool = False
    model_evidence: Literal["t3_catalog", "manual", "unverified"] = "unverified"
    billing_note: str = ""
    capabilities: list[Argument] = Field(default_factory=list)
    preferred_tasks: list[Argument] = Field(default_factory=list)
    roles: dict[Literal["planner", "reviewer"], RolePreference] = Field(
        default_factory=dict
    )
    efficiency: Literal["efficient", "balanced", "premium"] = "balanced"
    max_complexity: TaskComplexity = "moderate"
    max_risk: TaskRisk = "low"
    context_tokens: int | None = Field(default=None, gt=0)
    allowed_options: dict[Argument, list[str | bool]] = Field(default_factory=dict)
    default_options: list[ModelOption] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent_mapping(self) -> Self:
        if self.provider == "opencode_free":
            if (
                self.quota_pool is not None
                or self.billing == "subscription"
                or not self.model.startswith("opencode/")
            ):
                raise ValueError(
                    "OpenCode Free has no reported subscription quota pool."
                )
        elif self.provider == "ollama":
            if self.quota_pool is not None or not self.model.startswith("ollama/"):
                raise ValueError(
                    "Ollama models use exact ollama/ IDs and have no subscription pool."
                )
            if self.billing_verified or self.billing == "subscription":
                raise ValueError("Ollama has no verified automatic admission policy.")
        elif self.provider == "opencode_go" and (
            self.quota_pool != "opencode-go"
            or not self.model.startswith("opencode-go/")
        ):
            raise ValueError(
                "Models under opencode-go/ share the opencode-go quota pool."
            )
        elif self.quota_pool is None:
            raise ValueError("A subscription provider requires a quota pool.")

        if self.billing_verified and self.billing not in ("subscription", "free"):
            raise ValueError(
                "Only subscription or free access can be verified for execution."
            )

        for preference in self.roles.values():
            if preference.effort is not None:
                key = EFFORT_OPTIONS.get(self.provider)
                if not key or preference.effort not in self.allowed_options.get(
                    key, []
                ):
                    raise ValueError("Role effort must be supported by this profile.")

        for option_id, choices in self.allowed_options.items():
            if not choices or len(set(choices)) != len(choices):
                raise ValueError(
                    f"Allowed values for {option_id!r} must be unique and nonempty."
                )
            for value in choices:
                ModelOption(id=option_id, value=value)
                if isinstance(value, str) and (
                    value != value.strip()
                    or value in ("", "true", "false")
                    or "\0" in value
                ):
                    raise ValueError(
                        f"T3 cannot pass {option_id!r} with that string value exactly."
                    )
        if len({option.id for option in self.default_options}) != len(
            self.default_options
        ):
            raise ValueError("Default option IDs must be unique.")
        for option in self.default_options:
            if option.value not in self.allowed_options.get(option.id, []):
                raise ValueError(
                    f"Default for {option.id!r} must be an allowed option value."
                )
        return self


class ModelRegistry(_ConfigModel):
    models: list[ModelEntry]
    providers: dict[RoutingProvider, bool] = Field(default_factory=dict)

    @model_validator(mode="after")
    def unique_models(self) -> Self:
        keys = {(item.provider_instance_id, item.model) for item in self.models}
        if len(keys) != len(self.models):
            raise ValueError("Each provider instance and model pair must be unique.")
        return self


class ModelIdentity(_ConfigModel):
    provider: RoutingProvider
    instance: Argument
    model: Argument

    def matches(self, entry: ModelEntry) -> bool:
        return (self.provider, self.instance, self.model) == (
            entry.provider,
            entry.provider_instance_id,
            entry.model,
        )


class PresetCandidate(ModelIdentity):
    effort: Argument

    @model_validator(mode="after")
    def effort_provider(self) -> Self:
        if self.provider not in EFFORT_OPTIONS:
            raise ValueError("Preset effort needs a provider with an effort option.")
        return self


class DifficultyPreset(_ConfigModel):
    level: Difficulty
    name: Argument
    description: Argument
    review: Literal["on_request", "complex"]
    planner: list[PresetCandidate] = Field(min_length=1)
    reviewer: list[PresetCandidate] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_choices(self) -> Self:
        for choices in (self.planner, self.reviewer):
            if len({(c.instance, c.model) for c in choices}) != len(choices):
                raise ValueError("Duplicate preset candidate in a role.")
        return self

    def choices(self, role: JobKind) -> list[PresetCandidate]:
        if role == "planner":
            return self.planner
        return self.reviewer if role == "reviewer" else []


class RoutingConfig(ModelRegistry):
    policy: RoutingPolicy = Field(default_factory=RoutingPolicy)
    presets: list[DifficultyPreset] = Field(default_factory=list)

    @model_validator(mode="after")
    def complete_presets(self) -> Self:
        if self.presets and sorted(p.level for p in self.presets) != list(range(6)):
            raise ValueError(
                "Configure exactly one preset per difficulty level 0 to 5."
            )
        return self

    def preset(self, level: int) -> DifficultyPreset | None:
        return next((p for p in self.presets if p.level == level), None)

    @classmethod
    def load(cls, path: Path = CONFIG_DIR / "models.yaml") -> Self:
        return cls.model_validate(read_yaml(path))


class OverrideError(ValueError):
    """A pinned selection cannot be satisfied by the current registry."""


class Overrides(_ConfigModel):
    provider: RoutingProvider | None = None
    model: Argument | None = None
    instance: Argument | None = None
    model_provider: RoutingProvider | None = None
    effort: Argument | None = None

    def scoped(
        self, registry: RoutingConfig, task: TaskSpec, *, worker: bool
    ) -> RoutingConfig:
        if not self.provider and not (worker and (self.model or self.effort)):
            return registry
        models = []
        for entry in registry.models:
            if self.provider and entry.provider != self.provider:
                continue
            if (
                worker
                and self.model
                and (entry.provider, entry.provider_instance_id, entry.model)
                != (self.model_provider, self.instance, self.model)
            ):
                continue
            if worker and self.effort:
                key = EFFORT_OPTIONS.get(entry.provider)
                if not key or self.effort not in entry.allowed_options.get(key, []):
                    continue
                if any(
                    o.id == key and o.value != self.effort
                    for o in task.required_options
                ):
                    continue
                options = [o for o in entry.default_options if o.id != key]
                options.append(ModelOption(id=key, value=self.effort))
                entry = entry.model_copy(update={"default_options": options})
            models.append(entry)
        if not models:
            raise OverrideError(
                "No matching profile. Check --provider, --model and supported --effort values against the task options with strat models info."
            )
        return registry.model_copy(update={"models": models})


def read_yaml(path: Path) -> object:
    # YAML 1.1 uses implicit words such as 'on' as booleans. Quote provider IDs and
    # option values if they have YAML syntax; strict schemas check the loaded types.
    return yaml.safe_load(path.read_text(encoding="utf-8-sig"))
