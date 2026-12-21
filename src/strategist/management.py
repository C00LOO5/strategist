"""Manage local models, providers, quota and diagnostics without inference."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

from strategist import presets
from strategist.adapters import t3_mcp
from strategist.adapters.codex import (
    CODEX_BLOCKER,
    codex_authentication,
    codex_executable,
)
from strategist.adapters.quota import QuotaAdapter
from strategist.adapters.t3 import T3Adapter
from strategist.adapters.t3_catalog import T3Catalog
from strategist.configuration import active_registry, edit_registry, update_policy
from strategist.discovery import (
    GROUPS,
    DiscoveredModel,
    catalog_source,
    inventory,
    load_catalog,
    refresh,
)
from strategist.graph.runner import DEFAULT_DATABASE
from strategist.graph.workflow import LIVE_BLOCKER, TRUSTED_LIMITATION
from strategist.paths import ROOT
from strategist.routing.registry import (
    ModelEntry,
    Overrides,
    RoutingConfig,
    RoutingPolicy,
)
from strategist.routing.router import (
    catalog_is_current,
    check_admission,
    pool_capacity,
    quota_admission,
    quota_band,
    quota_is_current,
)
from strategist.schemas import (
    AdapterError,
    ModelOption,
    ProcessError,
    ProviderSelection,
    QuotaProvider,
    QuotaSnapshot,
    TaskSpec,
)

POOLS = {"codex": "codex", "antigravity": "gemini-models", "opencode_go": "opencode-go"}


def _flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    parser.add_argument("--registry", type=Path, default=argparse.SUPPRESS)


def add_commands(commands, models: argparse.ArgumentParser) -> None:
    _flags(models)
    actions = models.add_subparsers(dest="action")
    for action in (
        "list",
        "available",
        "enabled",
        "disabled",
        "refresh",
        "info",
        "enable",
        "disable",
        "configure",
    ):
        child = actions.add_parser(action)
        _flags(child)
        child.add_argument("--provider", choices=GROUPS)
        child.add_argument("--project", default=str(ROOT))
        if action in ("list", "available", "enabled", "disabled", "info", "refresh"):
            child.add_argument(
                "--catalog", type=Path, help="Use a captured T3 capability catalog."
            )
        if action == "available":
            child.add_argument(
                "--verbose",
                action="store_true",
                help="Include excluded models and reasons.",
            )
        if action in ("info", "enable", "disable", "configure"):
            child.add_argument("model")
        if action == "refresh":
            child.add_argument(
                "--login",
                action="store_true",
                help="Authorize read-only local T3 MCP access in your browser.",
            )
            child.add_argument(
                "--agy-list",
                type=Path,
                help="Import a saved Antigravity CLI model listing.",
            )
        if action == "configure":
            child.add_argument("--preferred-task", action="append")
            child.add_argument("--capability", action="append")
            child.add_argument(
                "--efficiency", choices=("efficient", "balanced", "premium")
            )
            child.add_argument("--allow-option", action="append", metavar="ID=VALUE")
            child.add_argument("--clear-option", action="append", metavar="ID")
            child.add_argument("--default-option", action="append", metavar="ID=VALUE")
            child.add_argument(
                "--confirm-subscription",
                metavar="EVIDENCE",
                help="Record independently verified model coverage for this account and pool.",
            )

    providers = commands.add_parser(
        "providers", help="Inspect or toggle logical provider groups."
    )
    actions = providers.add_subparsers(dest="action", required=True)
    for action in ("list", "info", "enable", "disable"):
        child = actions.add_parser(action)
        _flags(child)
        if action != "list":
            child.add_argument("provider", choices=GROUPS)
    quota = commands.add_parser(
        "quota", help="Show subscription allowance and quota windows."
    )
    _flags(quota)
    quota.add_argument("--provider", choices=GROUPS)
    quota.add_argument("--refresh", action="store_true")
    config = commands.add_parser(
        "config", help="Inspect configuration or edit individual policy settings."
    )
    subcommands = config.add_subparsers(dest="action", required=True)
    for action in ("show", "validate", "list", "get", "set", "reset", "presets"):
        command = subcommands.add_parser(action)
        _flags(command)
        if action == "presets":
            presets.add_commands(command, _flags)
        keys = tuple(RoutingPolicy.model_fields)
        if action in ("get", "set"):
            command.add_argument("key", choices=keys)
        if action == "set":
            command.add_argument(
                "value",
                help="Difficulty 0-5, percentage or duration, e.g. 30s, 15m, 8h.",
            )
        if action == "reset":
            target = command.add_mutually_exclusive_group(required=True)
            target.add_argument("key", nargs="?", metavar="KEY")
            target.add_argument(
                "--all",
                action="store_true",
                help="Reset the seven resource settings. Reset default_difficulty by name.",
            )
    doctor = commands.add_parser(
        "doctor", help="Check local readiness without inference."
    )
    _flags(doctor)
    doctor.add_argument("--project", default=str(ROOT))
    doctor.add_argument(
        "--catalog", type=Path, help="Check a captured T3 capability catalog."
    )


def policy_command(args) -> int:
    path = getattr(args, "registry", None)
    if args.action == "presets":
        config = RoutingConfig.load(active_registry(path))
        if args.operation:
            model = None
            if args.operation in ("primary", "add"):
                model, _ = _match([(m, None) for m in config.models], args.model, None)
            saved = presets.update(args, config, model)
            if saved is None:
                return 0
            config = saved
        selected = [
            p for p in config.presets if args.level is None or p.level == args.level
        ]
        if getattr(args, "json", False):
            _print(
                {
                    "default_difficulty": config.policy.default_difficulty,
                    "presets": [p.model_dump() for p in selected],
                }
            )
        else:
            print(f"Default difficulty {config.policy.default_difficulty}")
            if not selected:
                print("No presets in this registry. Using ordinary role priorities.")
            for preset in selected:
                print(presets.describe(preset))
        return 0
    key = getattr(args, "key", None)
    if key is not None and key not in RoutingPolicy.model_fields:
        raise ValueError("Unknown policy key. See strat config list.")
    if args.action in ("set", "reset"):
        policy = update_policy(path, key, getattr(args, "value", None))
    else:
        policy = RoutingConfig.load(active_registry(path)).policy
    data = policy.model_dump()
    if getattr(args, "json", False):
        _print(data if key is None else {key: data[key]})
    elif key:
        print(data[key])
    else:
        for name, value in data.items():
            print(f"{name:<28} {value}")
    return 0


def _print(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=True))


def _quota(
    provider: str | None = None, fresh: bool = False
) -> tuple[QuotaSnapshot | None, str | None]:
    if provider is not None and provider not in get_args(QuotaProvider):
        return None, "No subscription quota feed exists for this provider group."
    try:
        return QuotaAdapter().snapshot(provider=provider, refresh=fresh), None
    except AdapterError as exc:
        return None, f"Quota utility unavailable ({exc.error.kind})."


def _option(value: str) -> ModelOption:
    key, sep, choice = value.partition("=")
    if not sep or not choice:
        raise ValueError("Options must use ID=VALUE.")
    return ModelOption(id=key, value={"true": True, "false": False}.get(choice, choice))


def _selector(model: str, provider: str | None, instance: str | None) -> str:
    return f"{provider or 'other'}:{instance or '-'}:{model}"


def _inventory_entries(config: RoutingConfig, path: Path | None = None):
    found, omissions, native = inventory(path)
    entries = {
        (entry.provider_instance_id, entry.model): (entry, None)
        for entry in config.models
    }
    for item in [*found, *native.models]:
        key = item.instance, item.model
        previous = entries.get(key, (None, None))
        if previous[1] is None or item.source.endswith("t3_catalog"):
            entries[key] = (previous[0], item)
    return list(entries.values()), omissions, native


def _match(entries, model: str, provider: str | None):
    matches = []
    for entry, found in entries:
        name, group, instance = (
            (entry.model, entry.provider, entry.provider_instance_id)
            if entry
            else (found.model, found.provider, found.instance)
        )
        if provider not in (None, group):
            continue
        if model in (name, f"{group}:{name}", _selector(name, group, instance)):
            matches.append((entry, found))
    # Prefer the same exact T3 entry when a native inventory reports the same slug.
    bound = [item for item in matches if item[0] or item[1].instance]
    matches = bound or matches
    if len(matches) != 1:
        raise ValueError(
            "Model was not found or is ambiguous. Use the provider-qualified selector from models list."
        )
    return matches[0]


def overrides(args, registry: RoutingConfig, task: TaskSpec) -> Overrides:
    entry = None
    if args.model is not None:
        entry, _ = _match(
            [(m, None) for m in registry.models], args.model, args.provider
        )
    result = Overrides(
        provider=args.provider,
        model=entry.model if entry else None,
        instance=entry.provider_instance_id if entry else None,
        model_provider=entry.provider if entry else None,
        effort=args.effort,
    )
    scoped = result.scoped(registry, task, worker=True)
    if result != Overrides() and not any(
        m.enabled
        and scoped.providers.get(m.provider, True)
        and m.billing_verified
        and m.billing == "subscription"
        and m.provider in POOLS
        and m.model_evidence != "unverified"
        for m in scoped.models
    ):
        raise ValueError(
            "Selection is disabled or lacks verified subscription eligibility. Check strat models available --verbose."
        )
    return result


def _configure(
    entry: ModelEntry | None, found: DiscoveredModel | None, args
) -> ModelEntry:
    has_catalog = not (
        found is None
        or found.instance is None
        or found.provider is None
        or not found.source.endswith("t3_catalog")
    )
    if not has_catalog and (
        entry is None
        or args.allow_option
        or args.default_option
        or args.confirm_subscription
    ):
        raise ValueError(
            "An exact T3 catalog entry is required to configure model options or confirm coverage."
        )
    data = (
        entry.model_dump()
        if entry
        else {
            "provider": found.provider,
            "provider_instance_id": found.instance,
            "model": found.model,
            "quota_pool": POOLS.get(found.provider),
            "model_evidence": "t3_catalog",
        }
    )
    supported = (
        {option.id: list(option.values) for option in found.options or []}
        if found
        else {}
    )
    if data["provider"] == "codex" and "serviceTier" in supported:
        supported["serviceTier"] = [
            value for value in supported["serviceTier"] if value == "default"
        ]
    if args.allow_option:
        selected = {}
        for value in args.allow_option:
            option = _option(value)
            if option.value not in supported.get(option.id, []):
                raise ValueError("T3 does not advertise this allowed option value.")
            selected.setdefault(option.id, []).append(option.value)
        data["allowed_options"] = {**data.get("allowed_options", {}), **selected}
    elif entry is None:
        data["allowed_options"] = supported
    defaults = {item["id"]: item["value"] for item in data.get("default_options", [])}
    for key in args.clear_option or []:
        if data["provider"] == "codex" and key == "serviceTier":
            raise ValueError("Codex must retain its standard service tier.")
        data.get("allowed_options", {}).pop(key, None)
        defaults.pop(key, None)
    for item in args.default_option or []:
        option = _option(item)
        if option.value not in supported.get(option.id, []):
            raise ValueError("T3 does not advertise this default option value.")
        defaults[option.id] = option.value
    if data["provider"] == "codex" and "default" in supported.get("serviceTier", []):
        defaults["serviceTier"] = "default"
    if entry is None and found:
        for option in found.options or []:
            if option.id not in defaults and option.default in data.get(
                "allowed_options", {}
            ).get(option.id, []):
                defaults[option.id] = option.default
    data["default_options"] = [
        {"id": key, "value": value} for key, value in defaults.items()
    ]
    if args.confirm_subscription is not None:
        if not args.confirm_subscription.strip() or data["provider"] not in POOLS:
            raise ValueError(
                "Subscription confirmation requires evidence for a tracked subscription group."
            )
        data.update(
            billing="subscription",
            billing_verified=True,
            billing_note=args.confirm_subscription.strip(),
        )
    for key, value in (
        ("preferred_tasks", args.preferred_task),
        ("capabilities", args.capability),
        ("efficiency", args.efficiency),
    ):
        if value is not None:
            data[key] = value
    if has_catalog:
        for key, choices in data.get("allowed_options", {}).items():
            if not set(choices) <= set(supported.get(key, [])):
                raise ValueError(
                    "Configured values no longer match the T3 catalog. Use --allow-option or --clear-option."
                )
    return ModelEntry.model_validate(data)


def _t3_error(project: str) -> ProcessError | None:
    try:
        T3Adapter(timeout=10).list_threads(project)
    except AdapterError as exc:
        return exc.error
    return None


def _model_view(
    entry: ModelEntry | None,
    found: DiscoveredModel | None,
    config: RoutingConfig,
    snapshot: QuotaSnapshot | None,
    now: datetime,
    catalog: T3Catalog | None,
    t3_error: ProcessError | None,
) -> dict:
    model, provider, instance = (
        (entry.model, entry.provider, entry.provider_instance_id)
        if entry
        else (found.model, found.provider, found.instance)
    )
    enabled = entry is not None and entry.enabled
    billing = (
        entry is not None and entry.billing_verified and entry.billing == "subscription"
    )
    provider_enabled = config.providers.get(provider, True)
    task = TaskSpec(category="general", complexity="simple")
    quota = (
        quota_admission(
            entry,
            task,
            snapshot,
            config.policy,
            now,
        )
        if entry
        else None
    )
    admission = (
        check_admission(
            task,
            config,
            ProviderSelection(
                provider_instance_id=instance,
                model=model,
                options=entry.default_options,
            ),
            snapshot,
            config.policy,
            catalog=catalog,
            now=now,
        )
        if entry
        else None
    )
    eligible = bool(admission and admission.allowed and t3_error is None)
    if admission is None:
        reason = "No routing profile."
    elif not admission.allowed:
        reason = admission.reason
    elif t3_error is not None:
        reason = t3_error.detail
    else:
        reason = "Eligible for routing with default options. Use doctor --project PATH to check launch prerequisites."
    return {
        "selector": _selector(model, provider, instance),
        "model": model,
        "provider": provider,
        "instance": instance,
        "discovered": found is not None,
        "catalog_status": catalog.discovery_status(instance, model)
        if catalog and instance and catalog_is_current(catalog, config.policy, now)
        else "unavailable",
        "configured": entry is not None,
        "enabled": enabled,
        "provider_enabled": provider_enabled,
        "subscription_eligible": billing,
        "quota_eligible": quota.allowed if quota else None,
        "live_eligible": eligible,
        "trusted_live_eligible": eligible,
        "strict_live_eligible": False,
        "execution_lanes": {"t3": LIVE_BLOCKER, "codex": CODEX_BLOCKER}
        if provider == "codex"
        else {"t3": LIVE_BLOCKER},
        "reason": reason,
        "admission": admission.model_dump(mode="json") if admission else None,
        "quota": quota.model_dump(mode="json") if quota else None,
        "discovery": found.model_dump(mode="json") if found else None,
        "profile": entry.model_dump(mode="json") if entry else None,
    }


def model_command(args) -> int:
    registry = getattr(args, "registry", None)
    action = args.action
    provider = getattr(args, "provider", None)
    if action == "refresh":
        if args.catalog and args.login:
            raise ValueError("Choose either --login or --catalog FILE.")
        refresh(
            args.project,
            args.catalog,
            args.agy_list,
            login=args.login,
            config=RoutingConfig.load(active_registry(registry)),
        )
    if action in ("enable", "disable", "configure"):

        def mutate(config: RoutingConfig) -> None:
            entries, _, _ = _inventory_entries(config)
            entry, found = _match(entries, args.model, provider)
            if action == "configure":
                updated = _configure(entry, found, args)
                if entry is None:
                    config.models.append(updated)
                else:
                    config.models[config.models.index(entry)] = updated
            elif entry is None:
                raise ValueError(
                    "Configure a routing profile first with models configure."
                )
            else:
                entry.enabled = action == "enable"

        config = edit_registry(registry, mutate)
    else:
        config = RoutingConfig.load(active_registry(registry))
    catalog_path = None if action == "refresh" else getattr(args, "catalog", None)
    entries, omissions, native = _inventory_entries(config, catalog_path)
    snapshot, fault = _quota(provider)
    now = datetime.now(UTC)
    catalog = load_catalog(catalog_path)
    t3_error = _t3_error(args.project)
    if action in ("info", "configure", "enable", "disable"):
        _print(
            _model_view(
                *_match(entries, args.model, provider),
                config,
                snapshot,
                now,
                catalog,
                t3_error,
            )
        )
        return 0
    models = [
        _model_view(entry, found, config, snapshot, now, catalog, t3_error)
        for entry, found in entries
        if provider is None or provider == (entry.provider if entry else found.provider)
    ]
    if action == "available" and not args.verbose:
        models = [item for item in models if item["trusted_live_eligible"]]
    elif action in ("enabled", "disabled"):
        models = [
            item
            for item in models
            if item["configured"] and item["enabled"] == (action == "enabled")
        ]
    if getattr(args, "json", False):
        _print(
            {
                "models": models,
                "t3_catalog": omissions,
                "native_captured_at": native.captured_at.isoformat()
                if native.captured_at
                else None,
                "discovery_notes": native.notes,
                "quota_error": fault,
                "t3_connectivity_error": t3_error.model_dump(mode="json")
                if t3_error
                else None,
            }
        )
    else:
        if action == "available" and not models:
            print(
                "No models are currently eligible. Use models available --verbose for reasons."
            )
        for item in models:
            print(f"{item['selector']}  {item['reason']}")
        for item in omissions:
            if item["omitted_models"]:
                print(
                    f"T3 {item['instance']} omitted {item['omitted_models']} models from its catalog."
                )
        for note in native.notes:
            print(note)
    return 0


def provider_command(args) -> int:
    registry = getattr(args, "registry", None)
    if args.action in ("enable", "disable"):
        config = edit_registry(
            registry,
            lambda value: value.providers.update(
                {args.provider: args.action == "enable"}
            ),
        )
    else:
        config = RoutingConfig.load(active_registry(registry))
    found, _, native = inventory()
    snapshot, _ = _quota()
    ready = _provider_eligibility(
        config, snapshot, load_catalog(), _t3_error(str(ROOT))
    )
    result = [
        {
            "provider": provider,
            "enabled": config.providers.get(provider, True),
            "quota_pool": POOLS.get(provider),
            "t3_instances": sorted(
                {
                    item.instance
                    for item in found
                    if item.provider == provider and item.instance
                }
            ),
            "native_discovered": sum(
                model.provider == provider for model in native.models
            ),
            "configured_models": sum(
                model.provider == provider for model in config.models
            ),
            "enabled_models": sum(
                model.provider == provider and model.enabled for model in config.models
            ),
            "live_eligible": bool(ready[provider]["eligible_models"]),
            "execution_blocker": ready[provider]["reason"],
            "strict_live_eligible": False,
            "eligible_models": ready[provider]["eligible_models"],
        }
        for provider in GROUPS
    ]
    target = getattr(args, "provider", None)
    _print(
        result
        if target is None
        else next(item for item in result if item["provider"] == target)
    )
    return 0


def _percent(value: float | None) -> str:
    return f"{value:g}%" if value is not None else "unknown"


def quota_command(args) -> int:
    snapshot, fault = _quota(args.provider, args.refresh)
    if snapshot is None:
        _print({"state": "unavailable", "provider": args.provider, "reason": fault})
        return 3
    policy = RoutingConfig.load(active_registry(getattr(args, "registry", None))).policy
    bands = {}
    now = datetime.now(UTC)
    for name, provider in snapshot.providers.items():
        if not getattr(args, "json", False):
            print(f"{name}  {provider.state}  age {provider.age_seconds}s")
        bands[name] = {}
        for pool in provider.pools:
            status, remaining = pool_capacity(pool)
            if not quota_is_current(provider, policy, now):
                band = "unknown"
            elif remaining is None:
                band = status
            else:
                band = quota_band(remaining, policy)
            bands[name][pool.pool] = band
            if not getattr(args, "json", False):
                print(
                    f"  {pool.pool}  {_percent(pool.remaining_percent)}  {band}  {', '.join(pool.restrictions)}"
                )
                for window in pool.quota_windows:
                    print(
                        f"    {window.window_label}  {_percent(window.remaining_percent)}  {window.status}  reset {window.reset_at or 'unknown'}"
                    )
    if getattr(args, "json", False):
        _print(
            {**snapshot.model_dump(mode="json", by_alias=True), "routing_bands": bands}
        )
    return (
        0 if any(p.state != "unavailable" for p in snapshot.providers.values()) else 3
    )


def _provider_eligibility(
    config: RoutingConfig,
    snapshot: QuotaSnapshot | None,
    catalog: T3Catalog | None,
    t3_error: ProcessError | None,
) -> dict:
    now = datetime.now(UTC)
    result = {}
    for provider in GROUPS:
        profiles = [entry for entry in config.models if entry.provider == provider]
        models = [
            _model_view(entry, None, config, snapshot, now, catalog, t3_error)
            for entry in profiles
        ]
        eligible = [item["model"] for item in models if item["live_eligible"]]
        reasons = list(dict.fromkeys(item["reason"] for item in models))
        result[provider] = {
            "eligible_models": eligible,
            "eligible_selectors": [m["selector"] for m in models if m["live_eligible"]],
            "subscription_verified_models": sum(
                item["subscription_eligible"] for item in models
            ),
            "reason": None if eligible else " ".join(reasons) or "No routing profiles.",
        }
    return result


def _launch_checks(config: RoutingConfig, providers: dict, project: str) -> dict:
    try:
        t3_mcp.project_id(project)
    except t3_mcp.CatalogError as exc:
        return {"project_verified": False, "reason": str(exc), "grants": {}}
    checks = {}
    grants = {}

    def probe(model: ModelEntry, allow_full: bool) -> dict:
        try:
            runtime = t3_mcp.launch_mode(
                model.provider,
                ProviderSelection(
                    instanceId=model.provider_instance_id, model=model.model
                ),
                allow_full,
            )
            if runtime not in grants:
                try:
                    t3_mcp.check_launch_grant(runtime)
                    grants[runtime] = None
                except t3_mcp.CatalogError as exc:
                    grants[runtime] = str(exc)
            return {
                "runtime": runtime,
                "verified": grants[runtime] is None,
                "reason": grants[runtime],
            }
        except t3_mcp.CatalogError as exc:
            return {"verified": False, "reason": str(exc)}

    for model in config.models:
        selector = _selector(model.model, model.provider, model.provider_instance_id)
        if selector not in providers[model.provider]["eligible_selectors"]:
            continue
        checks[selector] = probe(model, True)
        if model.provider == "opencode_go" and {"reasoning", "review"}.intersection(
            model.capabilities
        ):
            checks[selector]["planning_review"] = probe(model, False)
    return {"project_verified": True, "grants": checks}


def doctor(args) -> int:
    args.project = str(Path(args.project).resolve())
    try:
        config = RoutingConfig.load(active_registry(getattr(args, "registry", None)))
    except (ValueError, OSError):
        config = None
    snapshot, fault = _quota()
    t3_error = _t3_error(args.project)
    catalog = None
    try:
        found, omissions, native = inventory(args.catalog)
        catalog = load_catalog(args.catalog)
        discovery = {
            "t3_models": len(found),
            "t3_catalog": omissions,
            "native_models": len(native.models),
            "notes": native.notes,
            "admission_catalog": {
                "source": catalog_source(catalog, args.catalog)
                if catalog
                else "unavailable",
                "captured_at": catalog.captured_at.isoformat()
                if catalog and catalog.captured_at
                else None,
                "current": bool(
                    catalog
                    and config
                    and catalog_is_current(catalog, config.policy, datetime.now(UTC))
                ),
            },
        }
    except (OSError, ValueError):
        discovery = {"status": "unavailable"}
    try:
        with closing(
            sqlite3.connect(
                f"{DEFAULT_DATABASE.as_uri()}?mode=ro"
                if DEFAULT_DATABASE.exists()
                else ":memory:",
                uri=True,
            )
        ) as db:
            storage = (
                "verified_existing"
                if DEFAULT_DATABASE.exists()
                else "sqlite_available_database_not_created"
            )
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                storage = "integrity_check_failed"
    except sqlite3.Error:
        storage = "unavailable"
    providers = _provider_eligibility(config, snapshot, catalog, None) if config else {}
    routing_ready = any(provider["eligible_models"] for provider in providers.values())
    launch = (
        _launch_checks(config, providers, args.project)
        if config and routing_ready and t3_error is None
        else {
            "project_verified": None,
            "grants": {},
            "reason": "No eligible route or T3 CLI connection.",
        }
    )
    trusted_ready = storage in (
        "verified_existing",
        "sqlite_available_database_not_created",
    ) and any(check["verified"] for check in launch["grants"].values())
    registration = "verified" if launch["project_verified"] else "unverified"
    if t3_error:
        action = t3_error.detail
        if action.startswith("The target is not registered"):
            registration = "unregistered"
    elif not config:
        action = "Check the routing registry."
    elif not discovery.get("admission_catalog", {}).get("current"):
        action = "Refresh the T3 catalog with strat models refresh."
    elif not routing_ready:
        action = "Inspect provider eligibility, billing and quota."
    elif not launch["project_verified"]:
        action = launch["reason"]
    elif not trusted_ready:
        action = "Check local storage and the launch grants for eligible routes."
    else:
        action = "Check the intended role and runtime before live dispatch."
    _print(
        {
            "python": sys.version.split()[0],
            "configuration_valid": config is not None,
            "t3_connectivity": t3_error.kind if t3_error else "read_verified",
            "t3_error": t3_error.model_dump(mode="json") if t3_error else None,
            "t3_project": args.project,
            "project_registration": registration,
            "next_action": action,
            "codex_executable_found": codex_executable() is not None,
            "native_codex_authentication": codex_authentication(),
            "quota": {
                name: {
                    "state": entry.state,
                    "fresh": bool(
                        config
                        and quota_is_current(entry, config.policy, datetime.now(UTC))
                    ),
                    "authentication_evidence": "live_quota_read"
                    if entry.state == "live"
                    else "unknown",
                }
                for name, entry in snapshot.providers.items()
            }
            if snapshot
            else {"error": fault},
            "billing": {
                "user_confirmed_model_profiles": sum(
                    item.billing_verified for item in config.models
                )
            }
            if config
            else {},
            "discovery": discovery,
            "sqlite": storage,
            "providers": providers,
            "routing_ready": routing_ready,
            "launch_checks": launch,
            "readiness_limit": "Trusted readiness covers at least one implementation route. Go planning and review require Auto. Check planning_review for those grants. Launch permissions and admission are checked again at dispatch.",
            "trusted_live_ready": trusted_ready,
            "strict_live_ready": False,
            "controlled_live_ready": False,
            "execution_lanes": {"t3": LIVE_BLOCKER, "codex": CODEX_BLOCKER},
            "trust_limitations": TRUSTED_LIMITATION,
        }
    )
    return 0 if config is not None else 2
