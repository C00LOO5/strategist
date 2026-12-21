"""Read-only provider catalog and thread observation formats exposed by T3 Code."""

from pathlib import Path
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from strategist.schemas import Argument, ProcessError, ProviderSelection

MAX_SEARCHES = 12


class _CatalogModel(BaseModel):
    model_config = ConfigDict(strict=True, validate_by_name=True)


class CatalogOption(_CatalogModel):
    id: Argument
    values: list[str | bool]
    default: str | bool | None = None


class CatalogModel(_CatalogModel):
    id: Argument
    options: list[CatalogOption] | None = None


class CatalogProvider(_CatalogModel):
    provider_instance_id: Argument = Field(alias="providerInstanceId")
    driver_kind: Argument = Field(alias="driverKind")
    display_name: str | None = Field(default=None, alias="displayName")
    can_run_child_task: bool = Field(alias="canRunChildTask")
    constraints: list[str]
    models: list[CatalogModel]
    omitted_models: int | None = Field(default=None, ge=0, alias="omittedModels")


class T3Catalog(_CatalogModel):
    """The providers from orchestrator_capabilities, optionally timestamped at capture."""

    providers: list[CatalogProvider]
    captured_at: AwareDatetime | None = None
    source: str | None = None
    searches: dict[str, dict[str, str]] = Field(default_factory=dict)

    @property
    def remaining_searches(self) -> int:
        return max(0, MAX_SEARCHES - sum(map(len, self.searches.values())))

    def discovery_status(self, instance: str, model: str) -> str:
        provider = next(
            (p for p in self.providers if p.provider_instance_id == instance), None
        )
        if not provider:
            return "unavailable"
        if any(m.id == model for m in provider.models):
            return "discovered"
        return self.searches.get(instance, {}).get(
            model, "omitted" if provider.omitted_models else "missing"
        )

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        def unique(ids: list[str]) -> None:
            if len(set(ids)) != len(ids) or any(not item.strip() for item in ids):
                raise ValueError("Missing or duplicate catalog identifier.")

        if not any(provider.models for provider in self.providers):
            raise ValueError("Empty T3 catalog.")
        unique([provider.provider_instance_id for provider in self.providers])
        for provider in self.providers:
            unique([model.id for model in provider.models])
            for model in provider.models:
                unique([option.id for option in model.options or []])
        return self

    @classmethod
    def from_file(cls, path: Path) -> "T3Catalog":
        return cls.model_validate_json(path.read_text(encoding="utf-8-sig"))


class ThreadObservation(BaseModel):
    thread_id: str
    provider_instance_id: str
    model: str
    configuration: ProviderSelection | None = None
    error: ProcessError | None = None


class ThreadDiscovery(BaseModel):
    observations: list[ThreadObservation] = Field(default_factory=list)
    error: ProcessError | None = None
