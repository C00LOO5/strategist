"""Atomic, validated configuration writes."""

import os
import re
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from strategist.graph.storage import run_lock
from strategist.paths import CONFIG_DIR, STATE_DIR
from strategist.routing.registry import RoutingConfig, RoutingPolicy, parse_difficulty

DEFAULT_REGISTRY = CONFIG_DIR / "models.yaml"
LOCAL_REGISTRY = STATE_DIR / "models.yaml"


def seconds(value: str) -> int:
    match = re.fullmatch(r"([0-9]+)([smh]?)", value)
    if not match:
        raise ValueError("Use integer seconds or a duration such as 30s, 15m or 8h.")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]


def update_policy(
    path: Path | None, key: str | None, value: str | None
) -> RoutingPolicy:
    defaults = RoutingPolicy().model_dump()

    def modify(config: RoutingConfig) -> None:
        data = config.policy.model_dump()
        if key is None:
            # Keep reset --all scoped to the original seven resource settings.
            data.update(
                {k: v for k, v in defaults.items() if k != "default_difficulty"}
            )
        elif value is None:
            data[key] = defaults[key]
        elif key == "default_difficulty":
            data[key] = parse_difficulty(value)
        elif key.endswith("_seconds"):
            data[key] = seconds(value)
            if key == "max_catalog_age_seconds" and data[key] > 300:
                raise ValueError(
                    "Catalog freshness cannot exceed 300 seconds via config set."
                )
        else:
            try:
                data[key] = float(value)
            except ValueError:
                raise ValueError("Provide a numeric percentage.") from None
        config.policy = RoutingPolicy.model_validate(data)

    return edit_registry(path, modify).policy


def active_registry(path: Path | None) -> Path:
    return (
        path
        if path is not None
        else LOCAL_REGISTRY
        if LOCAL_REGISTRY.is_file()
        else DEFAULT_REGISTRY
    )


def atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        except OSError:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def edit_registry(
    path: Path | None, modify: Callable[[RoutingConfig], None]
) -> RoutingConfig:
    target = path or LOCAL_REGISTRY
    target.parent.mkdir(parents=True, exist_ok=True)
    path = target
    with run_lock(path.resolve(), "configuration"):
        source = (
            DEFAULT_REGISTRY if path == LOCAL_REGISTRY and not path.is_file() else path
        )
        config = RoutingConfig.load(source)
        modify(config)
        data = config.model_dump(mode="json")
        validated = RoutingConfig.model_validate(data)
        atomic_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        return validated
