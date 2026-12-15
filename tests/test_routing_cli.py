import json
from unittest.mock import Mock

from strategist import cli
from strategist.adapters.t3 import T3Adapter
from strategist.adapters.t3_catalog import T3Catalog
from strategist.routing.registry import CONFIG_DIR, RoutingConfig
from strategist.schemas import (
    AdapterError,
    ModelOption,
    ProcessError,
    ProviderSelection,
    ThreadStatus,
)


def thread(thread_id, model):
    return ThreadStatus(
        thread_id=thread_id,
        title="test",
        status="idle",
        provider_instance_id="test-instance",
        model=model,
    )


def test_t3_thread_discovery_deduplicates_and_preserves_partial_errors(monkeypatch):
    adapter = T3Adapter()
    monkeypatch.setattr(
        adapter,
        "list_threads",
        Mock(
            return_value=[
                thread("latest", "test-a"),
                thread("earlier", "test-a"),
                thread("next", "test-b"),
            ]
        ),
    )
    selected = ProviderSelection(
        provider_instance_id="test-instance",
        model="test-a",
        options=[ModelOption(id="variant", value="high")],
    )
    error = AdapterError(
        ProcessError(kind="nonzero_exit", detail="configuration unavailable")
    )
    read_config = Mock(side_effect=[selected, error])
    monkeypatch.setattr(adapter, "configuration", read_config)
    discovery = adapter.discover_models("test-project")
    assert discovery.error is None
    assert [item.thread_id for item in discovery.observations] == ["latest", "next"]
    assert discovery.observations[0].configuration == selected
    assert discovery.observations[1].error.kind == "nonzero_exit"
    assert [call.args[0] for call in read_config.call_args_list] == ["latest", "next"]
    adapter.list_threads.assert_called_once_with("test-project")


def test_saved_catalog_and_seed_preferences_are_consistent():
    catalog = T3Catalog.from_file(CONFIG_DIR / "t3-catalog.json")
    registry = RoutingConfig.load()
    assert len(registry.models) == 18
    assert catalog.captured_at is None
    assert {item.provider for item in registry.models} == {
        "codex",
        "antigravity",
        "opencode_go",
        "opencode_free",
    }
    for model in registry.models:
        provider = next(
            item
            for item in catalog.providers
            if item.provider_instance_id == model.provider_instance_id
        )
        discovered = next(item for item in provider.models if item.id == model.model)
        options = {item.id: item.values for item in discovered.options or []}
        assert all(
            set(values) <= set(options[key])
            for key, values in model.allowed_options.items()
        )
        assert not model.enabled and not model.billing_verified
        assert "user-confirmed" not in model.billing_note.lower()
        if model.provider == "codex":
            assert model.allowed_options["serviceTier"] == ["default"]
            assert any(
                option.id == "serviceTier" and option.value == "default"
                for option in model.default_options
            )


def test_cli_discover_reports_live_read_failure_with_catalog(capsys, monkeypatch):
    error = AdapterError(ProcessError(kind="nonzero_exit", detail="T3 read blocked"))
    listing = Mock(side_effect=error)
    monkeypatch.setattr(T3Adapter, "list_threads", listing)
    assert cli.main(["discover", "--project", "test-project"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["threads"]["error"]["detail"] == "T3 read blocked"
    assert payload["catalog"]["providers"]
    listing.assert_called_once_with("test-project")


def test_cli_models_and_blocked_preview_do_not_spawn_subprocesses(
    capsys, tmp_path, monkeypatch
):
    quota = Mock()
    t3 = Mock()
    monkeypatch.setattr(cli, "QuotaAdapter", quota)
    monkeypatch.setattr(cli, "T3Adapter", t3)
    task = tmp_path / "task.yaml"
    task.write_text(
        "category: coding\nrequired_capabilities: [code]\n", encoding="utf-8"
    )
    assert cli.main(["models"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert len(output["models"]) == 18
    for model in output["models"]:
        model["enabled"] = False
    registry = tmp_path / "disabled.yaml"
    registry.write_text(json.dumps(output), encoding="utf-8")
    assert cli.main(["route", "--task", str(task), "--registry", str(registry)]) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "blocked"
    assert all(item["admission"]["code"] == "disabled" for item in result["rejected"])
    quota.assert_not_called()
    t3.assert_not_called()


def test_cli_rejects_malformed_task(capsys, tmp_path):
    task = tmp_path / "task.yaml"
    task.write_text("category: coding\ncomplexity: impossible\n", encoding="utf-8")
    assert cli.main(["route", "--task", str(task)]) == 2
    assert "complexity" in capsys.readouterr().err
