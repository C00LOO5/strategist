"""Policy commands edit a temporary registry without reading quota or provider state."""

import json
from unittest.mock import Mock

import pytest

from strategist import cli, configuration, management
from strategist.configuration import seconds
from strategist.routing.registry import RoutingConfig, RoutingPolicy
from strategist.schemas import TaskSpec


@pytest.fixture
def registry(confirmed_registry):
    return confirmed_registry


@pytest.mark.parametrize(
    "value,expected",
    [
        ("0", 0),
        ("30s", 30),
        ("15m", 900),
        ("8h", 28800),
        ("12h", 43200),
        ("24h", 86400),
    ],
)
def test_duration(value, expected):
    assert seconds(value) == expected


def test_policy_edit_reset_preserves_profiles_and_providers(registry, capsys):
    def config(*args):
        assert cli.main(["config", *args, "--registry", str(registry), "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    before = RoutingConfig.load(registry)
    before.providers["codex"] = False
    before.models[0].enabled = False
    registry.write_text(before.model_dump_json(), encoding="utf-8")
    assert config("list") == RoutingPolicy().model_dump()
    config("set", "interactive_wait_seconds", "12h")
    assert config("get", "interactive_wait_seconds") == {
        "interactive_wait_seconds": 43200
    }
    config("set", "quality_at", "62.5")
    config("reset", "quality_at")
    assert config("list")["quality_at"] == 50
    assert config("list")["interactive_wait_seconds"] == 43200
    config("reset", "--all")
    assert RoutingConfig.load(registry) == before


@pytest.mark.parametrize(
    "key,value",
    [
        ("max_quota_age_seconds", "301"),
        ("max_catalog_age_seconds", "6m"),
        ("max_catalog_age_seconds", "0"),
        ("quality_at", "25"),
        ("efficient_at", "10"),
        ("reserve_at", "nan"),
        ("unattended_wait_seconds", "86401"),
        ("interactive_wait_seconds", "-1"),
        ("interactive_wait_seconds", "1.5h"),
        ("interactive_wait_seconds", "1d"),
    ],
)
def test_bad_policy_is_atomic(registry, key, value):
    before = registry.read_bytes()
    assert cli.main(["config", "set", key, value, "--registry", str(registry)]) == 2
    assert registry.read_bytes() == before


def test_policy_replace_failure_keeps_original(registry, monkeypatch):
    before = registry.read_bytes()
    monkeypatch.setattr(
        configuration.os, "replace", Mock(side_effect=OSError("cannot replace"))
    )
    assert (
        cli.main(["config", "set", "quality_at", "65", "--registry", str(registry)])
        == 2
    )
    assert registry.read_bytes() == before


@pytest.mark.parametrize(
    "provider,key",
    [
        ("codex", "reasoningEffort"),
        ("antigravity", "thought_level"),
        ("opencode_go", "variant"),
    ],
)
def test_effort_is_scoped_to_worker_profiles(registry, provider, key):
    config = RoutingConfig.load(registry)
    args = cli._parser().parse_args(
        ["run", "test", "--provider", provider, "--effort", "high"]
    )
    task = TaskSpec(category="coding")
    override = management.overrides(args, config, task)
    scoped = override.scoped(config, task, worker=True)
    assert scoped.models
    assert all(
        m.provider == provider
        and any(o.id == key and o.value == "high" for o in m.default_options)
        for m in scoped.models
    )
    assert override.scoped(config, task, worker=False).models == [
        m for m in config.models if m.provider == provider
    ]
    assert config == RoutingConfig.load(registry)


def test_model_selector_and_unsupported_options(registry):
    config = RoutingConfig.load(registry)
    first = config.models[0]
    config.models.append(first.model_copy(update={"provider_instance_id": "second"}))
    task = TaskSpec(category="coding")

    def select(*args):
        return management.overrides(
            cli._parser().parse_args(["run", "test", *args]), config, task
        )

    with pytest.raises(ValueError, match="ambiguous"):
        select("--model", first.model)
    with pytest.raises(ValueError, match="ambiguous"):
        select("--model", first.model, "--provider", "antigravity")
    with pytest.raises(ValueError, match="effort"):
        select("--effort", "unsupported")
    exact = f"codex:second:{first.model}"
    assert select("--model", exact).instance == "second"
    config.models[-1].enabled = False
    with pytest.raises(ValueError, match="disabled"):
        select("--model", exact)
    with pytest.raises(ValueError, match="eligibility"):
        select("--provider", "opencode_free")
