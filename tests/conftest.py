"""Use disposable registries for both fresh-install and confirmed-account tests."""

import pytest

from strategist import configuration
from strategist.routing.registry import RoutingConfig


@pytest.fixture(autouse=True)
def isolated_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(configuration, "LOCAL_REGISTRY", tmp_path / "personal.yaml")


@pytest.fixture
def confirmed_registry(tmp_path):
    config = RoutingConfig.load(configuration.DEFAULT_REGISTRY)
    for model in config.models:
        if model.provider in ("codex", "antigravity", "opencode_go"):
            model.enabled = True
            model.billing = "subscription"
            model.billing_verified = True
            model.billing_note = "Synthetic test subscription"
    path = tmp_path / "separate registry.yaml"
    path.write_text(config.model_dump_json(), encoding="utf-8")
    return path
