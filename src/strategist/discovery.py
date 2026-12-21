"""Provider catalogs, with source and completeness kept explicit."""

import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from strategist.adapters._environment import subprocess_environment
from strategist.adapters.codex import discover_codex
from strategist.adapters.t3 import T3Adapter
from strategist.adapters.t3_catalog import CatalogOption, CatalogProvider, T3Catalog
from strategist.adapters.t3_mcp import CatalogError, read_capabilities
from strategist.configuration import atomic_text
from strategist.paths import CONFIG_DIR, STATE_DIR
from strategist.routing.registry import RoutingConfig, RoutingPolicy
from strategist.routing.router import catalog_is_current
from strategist.schemas import AdapterError, RoutingProvider

BUNDLED_CATALOG = CONFIG_DIR / "t3-catalog.json"
CACHED_CATALOG = STATE_DIR / "t3-catalog.json"
NATIVE_INVENTORY = STATE_DIR / "model-inventory.json"
GROUPS = ("codex", "antigravity", "opencode_go", "opencode_free", "ollama")


class DiscoveredModel(BaseModel):
    provider: RoutingProvider | None
    instance: str | None = None
    model: str
    source: str
    options: list[CatalogOption] | None = None
    catalog_provider_available: bool | None = None
    constraints: list[str] = Field(default_factory=list)


class Inventory(BaseModel):
    captured_at: AwareDatetime | None = None
    models: list[DiscoveredModel] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


def group(driver: str, model: str) -> RoutingProvider | None:
    if driver == "codex":
        return "codex"
    if driver == "antigravity":
        return "antigravity"
    if driver == "opencode":
        if model.startswith("opencode-go/"):
            return "opencode_go"
        if model.startswith("ollama/"):
            return "ollama"
        if model.startswith("opencode/") and (
            model.endswith("-free") or model == "opencode/big-pickle"
        ):
            return "opencode_free"
    return None


def load_catalog(path: Path | None = None) -> T3Catalog | None:
    if path is not None:
        return T3Catalog.from_file(path)
    return T3Catalog.from_file(CACHED_CATALOG) if CACHED_CATALOG.is_file() else None


def _search(provider: CatalogProvider, slug: str) -> str:
    try:
        raw = read_capabilities(search=slug)
        if (
            not isinstance(raw, dict)
            or "captured_at" in raw
            or not isinstance(raw.get("providers"), list)
        ):
            return "unavailable"
        matches = [
            p
            for p in map(CatalogProvider.model_validate, raw["providers"])
            if p.provider_instance_id == provider.provider_instance_id
        ]
        if len(matches) != 1:
            return "ambiguous" if matches else "unavailable"
        found = matches[0]
        if (
            found.driver_kind != provider.driver_kind
            or found.constraints
            or not found.can_run_child_task
        ):
            return "unavailable"
        exact = [m for m in found.models if m.id == slug]
        if not exact:
            return "unavailable" if found.omitted_models else "missing"
        if len(exact) != 1:
            return "ambiguous"
        T3Catalog(providers=[found])
        provider.models.append(exact[0])
        return "resolved"
    except (CatalogError, ValueError):
        return "unavailable"


def _complete(
    catalog: T3Catalog, config: RoutingConfig | None, *, save=False
) -> T3Catalog:
    # One conservative timestamp and a finite search budget per capture.
    remaining = catalog.remaining_searches
    if config and catalog.source == "t3_mcp":
        providers = {p.provider_instance_id: p for p in catalog.providers}
        for entry in sorted(config.models, key=lambda m: not m.enabled):
            if remaining <= 0 or not catalog_is_current(
                catalog, config.policy, datetime.now(UTC)
            ):
                break
            instance, slug = entry.provider_instance_id, entry.model
            p = providers.get(instance)
            if (
                not p
                or not p.can_run_child_task
                or p.constraints
                or group(p.driver_kind, slug) != entry.provider
                or catalog.discovery_status(instance, slug) != "omitted"
            ):
                continue
            catalog.searches.setdefault(instance, {})[slug] = _search(p, slug)
            remaining -= 1
            save = True
    if save:
        try:
            atomic_text(
                CACHED_CATALOG, catalog.model_dump_json(by_alias=True, indent=2)
            )
        except OSError as exc:
            raise CatalogError("Could not save the T3 catalog.") from exc
    return catalog


def refresh_catalog(
    *, login: bool = False, config: RoutingConfig | None = None
) -> T3Catalog:
    response = read_capabilities(login=login)
    captured_at = datetime.now(UTC)
    try:
        catalog = T3Catalog.model_validate(response)
        if "captured_at" in catalog.model_fields_set or catalog.searches:
            raise ValueError("Unexpected timestamp on a live response")
    except ValueError as exc:
        raise CatalogError("T3 returned an invalid capability catalog.") from exc
    catalog.captured_at = captured_at
    catalog.source = "t3_mcp"
    return _complete(catalog, config, save=True)


def admission_catalog(
    policy: RoutingPolicy, path: Path | None = None, config: RoutingConfig | None = None
) -> T3Catalog:
    try:
        catalog = load_catalog(path)
    except (OSError, ValueError):
        if path is not None:
            raise CatalogError("The supplied T3 catalog could not be read.") from None
        catalog = None
    if catalog and catalog_is_current(catalog, policy, datetime.now(UTC)):
        return catalog if path is not None else _complete(catalog, config)
    if path is not None:
        # A supplied file may age out during a multi-stage workflow.
        try:
            cached = load_catalog()
        except (OSError, ValueError):
            cached = None
        if (
            cached
            and cached.source == "t3_mcp"
            and catalog_is_current(cached, policy, datetime.now(UTC))
        ):
            return _complete(cached, config)
    return refresh_catalog(config=config)


def catalog_source(catalog: T3Catalog, path: Path | None) -> str:
    if path is not None:
        return "imported"
    return "cached_t3_mcp" if catalog.source == "t3_mcp" else "cached_import"


def inventory(
    path: Path | None = None,
) -> tuple[list[DiscoveredModel], list[dict], Inventory]:
    seen = {}
    omissions = {}
    local = (
        Inventory.model_validate_json(NATIVE_INVENTORY.read_text(encoding="utf-8"))
        if NATIVE_INVENTORY.is_file()
        else Inventory()
    )
    for source, catalog in (
        (
            "bundled_t3_catalog",
            T3Catalog.from_file(BUNDLED_CATALOG) if BUNDLED_CATALOG.is_file() else None,
        ),
        ("captured_t3_catalog", load_catalog(path)),
    ):
        if catalog is None:
            continue
        for provider in catalog.providers:
            omissions[provider.provider_instance_id] = {
                "instance": provider.provider_instance_id,
                "omitted_models": provider.omitted_models or 0,
                "source": source,
                "evidence": "bundled"
                if source == "bundled_t3_catalog"
                else catalog_source(catalog, path),
                "captured_at": catalog.captured_at.isoformat()
                if catalog.captured_at and source != "bundled_t3_catalog"
                else None,
                "constraints": provider.constraints,
            }
            for model in provider.models:
                seen[provider.provider_instance_id, model.id] = DiscoveredModel(
                    provider=group(provider.driver_kind, model.id),
                    instance=provider.provider_instance_id,
                    model=model.id,
                    source=source,
                    options=model.options,
                    catalog_provider_available=provider.can_run_child_task
                    and not provider.constraints,
                    constraints=provider.constraints,
                )
    # Keep native evidence separate even when its model slug matches T3.
    return list(seen.values()), list(omissions.values()), local


def _opencode_models() -> list[DiscoveredModel]:
    cli = (
        shutil.which("opencode.cmd")
        or shutil.which("opencode.exe")
        or shutil.which("opencode")
    )
    if cli is None:
        raise ValueError("OpenCode executable was not found.")
    result = subprocess.run(
        [cli, "--standalone", "models"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=12,
        env=subprocess_environment(),
    )
    if result.returncode:
        raise ValueError("OpenCode model listing failed.")
    ids = {
        line.strip()
        for line in result.stdout.decode("utf-8").splitlines()
        if re.fullmatch(r"[\w.-]+/[\w./:@+-]+", line.strip(), re.ASCII)
    }
    if not ids:
        raise ValueError("OpenCode did not return recognizable model IDs.")
    return [
        DiscoveredModel(
            provider=group("opencode", model), model=model, source="opencode_cli"
        )
        for model in sorted(ids)
    ]


def refresh(
    project: str,
    catalog_path: Path | None,
    agy_path: Path | None,
    *,
    login: bool = False,
    config: RoutingConfig | None = None,
) -> Inventory:
    result = Inventory()
    if catalog_path is not None:
        captured = T3Catalog.from_file(catalog_path)
        captured.source = "imported"
        atomic_text(CACHED_CATALOG, captured.model_dump_json(by_alias=True, indent=2))
    else:
        try:
            refresh_catalog(login=login, config=config)
        except CatalogError as exc:
            result.notes.append(f"T3 capability refresh failed. {exc}")
    previous = inventory()[2]
    result.captured_at = datetime.now(UTC)

    def retain(source: str, note: str) -> None:
        result.notes.append(note)
        result.models.extend(item for item in previous.models if item.source == source)

    try:
        models = []
        for item in discover_codex():
            efforts = [
                entry["reasoningEffort"]
                for entry in item.get("supportedReasoningEfforts", [])
            ]
            options = (
                [
                    CatalogOption(
                        id="reasoningEffort",
                        values=efforts,
                        default=item.get("defaultReasoningEffort"),
                    )
                ]
                if efforts
                else None
            )
            models.append(
                DiscoveredModel(
                    provider="codex",
                    model=item["model"],
                    source="codex_app_server",
                    options=options,
                )
            )
        result.models.extend(models)
    except (AdapterError, ValueError, KeyError, TypeError, AttributeError):
        retain("codex_app_server", "Codex app-server model listing unavailable.")
    try:
        result.models.extend(_opencode_models())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        retain("opencode_cli", "OpenCode CLI model listing unavailable.")
    if agy_path is None:
        retain(
            "agy_cli_import",
            "Antigravity native models can be imported from a saved CLI listing. Its CLI has an account-level telemetry setting.",
        )
    else:
        ids = {
            match[1]
            for line in agy_path.read_text(encoding="utf-8-sig").splitlines()
            if (
                match := re.fullmatch(
                    r"\s*(?:[-*]\s+)?([a-z0-9][a-z0-9.-]+-[-a-z0-9.]+)\s+\S.*", line
                )
            )
        }
        if not ids:
            raise ValueError(
                "The Antigravity listing contains no recognizable model IDs."
            )
        result.models.extend(
            DiscoveredModel(
                provider="antigravity", model=model, source="agy_cli_import"
            )
            for model in sorted(ids)
        )

    try:
        observations = T3Adapter(timeout=12).discover_models(project)
        if observations.error:
            retain(
                "t3_thread",
                f"T3 thread observations unavailable ({observations.error.kind}).",
            )
        else:
            catalog = load_catalog()
            drivers = {
                p.provider_instance_id: p.driver_kind
                for p in (catalog.providers if catalog else [])
            }
            result.models.extend(
                DiscoveredModel(
                    provider=group(
                        drivers.get(
                            item.provider_instance_id, item.provider_instance_id
                        ),
                        item.model,
                    ),
                    instance=item.provider_instance_id,
                    model=item.model,
                    source="t3_thread",
                )
                for item in observations.observations
            )
    except (OSError, ValidationError):
        retain("t3_thread", "T3 thread observations unavailable.")
    atomic_text(NATIVE_INVENTORY, result.model_dump_json(indent=2))
    return result
