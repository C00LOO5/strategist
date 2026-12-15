import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from strategist import cli, discovery, management, windows
from strategist.adapters import t3_mcp
from strategist.adapters.codex import CODEX_BLOCKER, CodexAdapter, parse_receipt
from strategist.adapters.t3_catalog import T3Catalog, ThreadDiscovery
from strategist.configuration import DEFAULT_REGISTRY
from strategist.graph.runner import cancel_run
from strategist.routing.registry import RoutingConfig
from strategist.routing.router import route
from strategist.schemas import (
    ProviderSelection,
    QuotaSnapshot,
    TaskSpec,
    ThreadStartRequest,
)


def measured():
    now = datetime.now(UTC)
    return QuotaSnapshot.model_validate(
        {
            "schema": "ai-quota/1",
            "generated_at": now,
            "providers": {
                "codex": {
                    "state": "live",
                    "fresh": True,
                    "stale": False,
                    "retrieved_at": now,
                    "age_seconds": 0,
                    "error": None,
                    "pools": [
                        {
                            "pool": "codex",
                            "label": "Codex",
                            "credits": {"has_credits": False, "unlimited": False},
                            "provider_reported": {
                                "ordinary_usage_allowed": True,
                                "spend_control_reached": False,
                            },
                            "remaining_percent": 50,
                            "status": "available",
                            "restrictions": [],
                            "quota_windows": [
                                {
                                    "window": "weekly",
                                    "window_label": "Weekly",
                                    "status": "available",
                                    "remaining_percent": 50,
                                    "reset_at": "2026-12-20T12:00:00Z",
                                    "reset_at_passed": False,
                                }
                            ],
                        }
                    ],
                }
            },
            "caveats": [],
        }
    )


@pytest.fixture
def local(monkeypatch, tmp_path, confirmed_registry):
    registry = confirmed_registry
    monkeypatch.setattr(t3_mcp, "STATE_DIR", tmp_path)
    monkeypatch.setattr(management, "DEFAULT_DATABASE", tmp_path / "history.sqlite")
    monkeypatch.setattr(discovery, "CACHED_CATALOG", tmp_path / "catalog.json")
    monkeypatch.setattr(discovery, "NATIVE_INVENTORY", tmp_path / "inventory.json")
    monkeypatch.setattr(cli, "DEFAULT_DATABASE", tmp_path / "history.sqlite")
    monkeypatch.setattr(management.T3Adapter, "list_threads", Mock(return_value=[]))
    return registry


def test_fresh_checkout_requires_both_confirmation_and_enablement(
    local, monkeypatch, capsys
):
    original = DEFAULT_REGISTRY.read_bytes()
    monkeypatch.setattr(management, "_quota", Mock(return_value=(measured(), None)))
    catalog = T3Catalog.from_file(discovery.BUNDLED_CATALOG)
    catalog.captured_at = datetime.now(UTC)
    discovery.CACHED_CATALOG.write_text(
        catalog.model_dump_json(by_alias=True), encoding="utf-8"
    )
    start = Mock(side_effect=AssertionError("unexpected dispatch"))
    monkeypatch.setattr(cli.T3Adapter, "start", start)
    monkeypatch.setattr(cli.QuotaAdapter, "snapshot", Mock(side_effect=measured))
    assert cli.main(["run", "sample", "--live", "--json"]) == 3
    assert not json.loads(capsys.readouterr().out)["dispatches"]
    start.assert_not_called()
    model = "gpt-6.2-sol"

    def edit(*args):
        assert cli.main(["models", *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert not edit("enable", model)["live_eligible"]
    edit("disable", model)
    confirmed = edit("configure", model, "--confirm-subscription", "Synthetic coverage")
    assert confirmed["subscription_eligible"] and not confirmed["live_eligible"]
    assert edit("enable", model)["live_eligible"]
    assert DEFAULT_REGISTRY.read_bytes() == original


@pytest.mark.parametrize("defect", ["constraints", "provider", "model", "option"])
def test_live_and_imported_catalog_require_the_same_evidence(
    local, tmp_path, monkeypatch, defect
):
    payload = json.loads(discovery.BUNDLED_CATALOG.read_text(encoding="utf-8"))
    providers = payload["providers"]
    if defect == "constraints":
        del providers[0]["constraints"]
    else:
        models = providers[0]["models"]
        items = {
            "provider": providers,
            "model": models,
            "option": models[0]["options"],
        }[defect]
        items.append(items[0])
    monkeypatch.setattr(discovery, "read_capabilities", Mock(return_value=payload))
    with pytest.raises(t3_mcp.CatalogError):
        discovery.refresh_catalog()
    payload["captured_at"] = datetime.now(UTC).isoformat()
    source = tmp_path / "import.json"
    source.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(t3_mcp.CatalogError):
        discovery.admission_catalog(RoutingConfig.load(local).policy, source)
    with pytest.raises(ValueError):
        discovery.refresh(".", source, None)
    assert not discovery.CACHED_CATALOG.exists()


@pytest.mark.parametrize(
    "args",
    [
        ["run", "sample", "--l"],
        ["run", "sample", "--liv"],
        ["resume", "0" * 32, "--li"],
        ["models", "refresh", "--lo"],
        ["models", "configure", "test", "--confirm-sub", "example"],
    ],
)
def test_authorization_flags_require_complete_names(args):
    with pytest.raises(SystemExit) as stopped:
        cli._parser().parse_args(args)
    assert stopped.value.code == 2


@pytest.mark.parametrize(
    "field", ["password=", "refresh_token=", "Cookie: ", "Authorization: Basic "]
)
def test_errors_never_echo_invalid_input(tmp_path, capsys, field):
    path = tmp_path / "bad.yaml"
    value = field + "synthetic-marker"
    for content, expected in (
        (json.dumps({"category": "general", "complexity": value}), "complexity"),
        (json.dumps({"category": "general", value: value}), "extra_forbidden"),
        ("category: [" + value, "YAML"),
    ):
        path.write_text(content, encoding="utf-8")
        assert cli.main(["route", "--task", str(path)]) == 2
        out = capsys.readouterr()
        assert expected in out.err and "synthetic-marker" not in out.err and not out.out


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
def test_redirected_json_preserves_unicode(local, monkeypatch, encoding):
    monkeypatch.setattr(cli.QuotaAdapter, "snapshot", Mock(side_effect=measured))
    message = "Check \u4e2d\u6587 \U0001f680"

    def invoke(*args):
        stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding)
        monkeypatch.setattr(sys, "stdout", stream)
        stderr = io.StringIO()
        monkeypatch.setattr(sys, "stderr", stderr)
        assert cli.main(list(args)) == 0
        stream.flush()
        assert not stderr.getvalue()
        return json.loads(stream.buffer.getvalue())

    run = invoke("run", message, "--registry", str(local))
    assert run["request"]["task"] == message
    assert invoke("status", run["run_id"], "--json")["request"]["task"] == message
    assert invoke("report", run["run_id"], "--format", "json")["task"] == message


def test_provider_enable_disable_persists_without_changing_models(
    local, capsys, monkeypatch
):
    monkeypatch.setattr(management, "_quota", Mock(return_value=(measured(), None)))
    path = str(local)
    assert cli.main(["providers", "disable", "codex", "--registry", path]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not result["enabled"] and result["enabled_models"] == 7
    config = RoutingConfig.load(local)
    assert config.providers["codex"] is False
    assert all(model.enabled for model in config.models if model.provider == "codex")
    decision = route(TaskSpec(category="coding"), config, measured(), config.policy)
    assert all(
        item.admission.code == "provider_disabled"
        for item in decision.rejected
        if item.provider_instance_id == "codex"
    )
    assert cli.main(["providers", "enable", "codex", "--registry", path]) == 0
    assert RoutingConfig.load(local).providers["codex"]


def test_configure_enable_and_disable_leave_billing_and_admission_intact(
    local, capsys, monkeypatch
):
    monkeypatch.setattr(management, "_quota", Mock(return_value=(measured(), None)))
    flags = ["--registry", str(local)]
    model = "opencode-go/beam-contributor"
    assert (
        cli.main(
            [
                "models",
                "configure",
                model,
                "--preferred-task",
                "docs",
                "--efficiency",
                "efficient",
                "--default-option",
                "variant=low",
                *flags,
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["configured"] and not result["enabled"]
    assert result["profile"]["preferred_tasks"] == ["docs"]
    assert cli.main(["models", "enable", model, *flags]) == 0
    enabled = json.loads(capsys.readouterr().out)
    assert (
        enabled["enabled"]
        and not enabled["subscription_eligible"]
        and not enabled["live_eligible"]
    )
    assert cli.main(["models", "disable", enabled["selector"], *flags]) == 0
    assert not json.loads(capsys.readouterr().out)["enabled"]
    original = local.read_bytes()
    assert (
        cli.main(
            [
                "models",
                "configure",
                model,
                "--default-option",
                "variant=made-up",
                *flags,
            ]
        )
        == 2
    )
    assert local.read_bytes() == original


def test_model_list_reports_omissions_and_logical_groups(local, capsys, monkeypatch):
    monkeypatch.setattr(management, "_quota", Mock(return_value=(None, "Unavailable")))
    assert cli.main(["models", "list", "--json", "--registry", str(local)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert any(
        item["provider"] == "ollama" and not item["live_eligible"]
        for item in report["models"]
    )
    assert any(not item["configured"] for item in report["models"])
    assert any(item["omitted_models"] == 30 for item in report["t3_catalog"])


def test_models_available_and_doctor_require_t3_quota_and_current_catalog(
    local, capsys, monkeypatch
):
    quota = Mock(return_value=(measured(), None))
    t3_error = Mock(return_value=None)
    monkeypatch.setattr(management, "_quota", quota)
    monkeypatch.setattr(management, "_t3_error", t3_error)
    monkeypatch.setattr(
        management, "codex_authentication", Mock(return_value="unknown")
    )
    registry = ["--registry", str(local)]
    bundle = T3Catalog.from_file(discovery.BUNDLED_CATALOG)
    path = discovery.CACHED_CATALOG
    path.write_text(bundle.model_dump_json(by_alias=True), encoding="utf-8")

    def report(*args):
        assert cli.main([*args, *registry]) == 0
        return json.loads(capsys.readouterr().out)

    assert report("models", "available", "--json")["models"] == []
    assert not report("doctor")["trusted_live_ready"]
    timestamped = bundle.model_copy(update={"captured_at": datetime.now(UTC)})
    path.write_text(timestamped.model_dump_json(by_alias=True), encoding="utf-8")
    model_report = report("models", "available", "--json")
    assert len(model_report["models"]) == 7
    assert all(
        item["provider"] == "codex" and item["live_eligible"]
        for item in model_report["models"]
    )
    missing = report("doctor")
    assert missing["routing_ready"] and not missing["trusted_live_ready"]
    assert not missing["launch_checks"]["project_verified"]
    monkeypatch.setattr(t3_mcp, "project_id", lambda _: "matched")
    assert not report("doctor")["trusted_live_ready"]
    monkeypatch.setattr(t3_mcp, "launch_mode", lambda *_: "auto")
    check = Mock(side_effect=t3_mcp.CatalogError("Grant unavailable."))
    monkeypatch.setattr(t3_mcp, "check_launch_grant", check)
    assert not report("doctor")["trusted_live_ready"]
    check.assert_called_once_with("auto")
    check.side_effect = None
    diagnostic = report("doctor")
    assert diagnostic["trusted_live_ready"] and not diagnostic["strict_live_ready"]
    assert diagnostic["providers"]["codex"]["eligible_models"]
    assert not diagnostic["providers"]["antigravity"]["eligible_models"]
    assert diagnostic["discovery"]["admission_catalog"]["source"] == "cached_import"
    assert (
        report("doctor", "--catalog", str(path))["discovery"]["admission_catalog"][
            "source"
        ]
        == "imported"
    )
    verbose = report("models", "available", "--verbose", "--json")["models"]
    assert any(item["reason"] == "No routing profile." for item in verbose)
    assert any(
        item["admission"] and item["admission"]["code"] == "disabled"
        for item in verbose
    )

    t3_error.return_value = management.ProcessError(
        kind="nonzero_exit", detail="Host unavailable."
    )
    assert report("models", "available", "--json")["models"] == []
    offline = report("doctor")
    assert offline["routing_ready"] and not offline["trusted_live_ready"]
    assert offline["launch_checks"]["project_verified"] is None
    t3_error.return_value = None
    timestamped.captured_at -= timedelta(minutes=6)
    path.write_text(timestamped.model_dump_json(by_alias=True), encoding="utf-8")
    assert report("models", "available", "--json")["models"] == []


def test_quota_refresh_filter_windows_and_band(local, capsys, monkeypatch):
    snapshot = Mock(return_value=measured())
    monkeypatch.setattr(management.QuotaAdapter, "snapshot", snapshot)
    assert (
        cli.main(
            [
                "quota",
                "--provider",
                "codex",
                "--refresh",
                "--json",
                "--registry",
                str(local),
            ]
        )
        == 0
    )
    snapshot.assert_called_once_with(provider="codex", refresh=True)
    report = json.loads(capsys.readouterr().out)
    assert report["routing_bands"] == {"codex": {"codex": "quality"}}
    assert report["providers"]["codex"]["pools"][0]["quota_windows"][0][
        "reset_at"
    ].endswith("Z")
    assert cli.main(["quota", "--provider", "ollama", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["state"] == "unavailable"


def test_refresh_imports_t3_and_native_catalog_without_inference(
    local, capsys, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        discovery,
        "discover_codex",
        Mock(
            return_value=[
                {
                    "model": "model-from-codex",
                    "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
                }
            ]
        ),
    )
    monkeypatch.setattr(discovery, "_opencode_models", Mock(return_value=[]))
    monkeypatch.setattr(
        discovery.T3Adapter, "discover_models", Mock(return_value=ThreadDiscovery())
    )
    monkeypatch.setattr(management, "_quota", Mock(return_value=(None, None)))
    catalog = tmp_path / "input.json"
    catalog.write_text(
        discovery.BUNDLED_CATALOG.read_text(encoding="utf-8"), encoding="utf-8-sig"
    )
    agy = tmp_path / "antigravity.txt"
    agy.write_text("gemini-4-hydrogen-low Gemini 4 Hydrogen (Low)\n", encoding="utf-8")
    assert (
        cli.main(
            [
                "models",
                "refresh",
                "--catalog",
                str(catalog),
                "--agy-list",
                str(agy),
                "--json",
                "--registry",
                str(local),
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert discovery.load_catalog().captured_at is None
    assert {"model-from-codex", "gemini-4-hydrogen-low"} <= {
        item["model"] for item in report["models"]
    }
    assert not any(
        item["configured"]
        for item in report["models"]
        if item["model"] == "model-from-codex"
    )


@pytest.mark.parametrize("scope", ["orchestration:read", t3_mcp._AUTO, t3_mcp._FULL])
def test_login_uses_loopback_pkce_and_separate_scopes(monkeypatch, scope):
    browser = Mock(return_value=True)
    monkeypatch.setattr(t3_mcp.webbrowser, "open", browser)
    monkeypatch.setenv("T3CODE_PORT", "3773")
    post = Mock(
        side_effect=[
            {"client_id": "test-client"},
            {
                "access_token": "test-grant",
                "token_type": "Bearer",
                "scope": scope,
            },
        ]
    )
    monkeypatch.setattr(t3_mcp, "_post", post)

    def server(address, handler):
        assert address == ("127.0.0.1", 0)
        listener = Mock(server_port=3456)

        def redirect():
            query = parse_qs(urlsplit(browser.call_args.args[0]).query)
            callback = Mock(path=f"/callback?state={query['state'][0]}&code=test-code")
            handler.do_GET(callback)
            callback.send_response.assert_called_once_with(200)

        listener.handle_request.side_effect = redirect
        return nullcontext(listener)

    monkeypatch.setattr(t3_mcp, "HTTPServer", server)
    assert t3_mcp._authorize(scope) == "test-grant"
    url = urlsplit(browser.call_args.args[0])
    assert url.netloc == "localhost:3773" and url.path == "/oauth/mcp/authorize"
    query = parse_qs(url.query)
    assert query["scope"] == [t3_mcp._AUTO if scope == t3_mcp._FULL else scope]
    assert query["redirect_uri"] == ["http://127.0.0.1:3456/callback"]
    exchange = post.call_args.args[1]
    assert exchange["code"] == "test-code"
    assert exchange["resource"] == query["resource"][0] == "http://localhost:3773/mcp"
    digest = hashlib.sha256(exchange["code_verifier"].encode()).digest()
    assert query["code_challenge"] == [
        base64.urlsafe_b64encode(digest).decode().rstrip("=")
    ]


@pytest.mark.parametrize(
    "replacement, statuses",
    [(False, [401]), (True, [401, 401]), (True, [403])],
)
def test_mcp_auth_recovery_is_bounded_and_redacted(
    monkeypatch, tmp_path, capsys, replacement, statuses
):
    monkeypatch.setattr(t3_mcp, "STATE_DIR", tmp_path)
    monkeypatch.setenv("T3CODE_PORT", "3773")
    path = tmp_path / "t3-mcp-3773.dpapi"
    path.write_bytes(base64.b64encode(b"first"))
    monkeypatch.setattr(t3_mcp, "_protect", lambda data, **kwargs: data)
    browser = Mock(side_effect=AssertionError("Unexpected interactive login"))
    monkeypatch.setattr(t3_mcp.webbrowser, "open", browser)
    client = Mock()
    monkeypatch.setattr(t3_mcp, "HTTPConnection", Mock(return_value=client))
    responses = iter(statuses)

    def deny():
        if replacement:
            path.write_bytes(
                base64.b64encode(f"new-{client.request.call_count}".encode())
            )
        return Mock(status=next(responses))

    client.getresponse.side_effect = deny
    with pytest.raises(t3_mcp.CatalogError, match="--login") as failure:
        t3_mcp.read_capabilities()
    assert client.request.call_count == len(statuses)
    assert "first" not in str(failure.value)
    assert capsys.readouterr() == ("", "")
    browser.assert_not_called()


def test_401_uses_a_concurrently_reauthorized_grant_once(monkeypatch, tmp_path):
    monkeypatch.setattr(t3_mcp, "STATE_DIR", tmp_path)
    monkeypatch.setenv("T3CODE_PORT", "3773")
    path = tmp_path / "t3-mcp-3773.dpapi"
    path.write_bytes(base64.b64encode(b"old"))
    monkeypatch.setattr(t3_mcp, "_protect", lambda data, **kwargs: data)
    seen = []

    def read(token):
        seen.append(token)
        if len(seen) == 1:
            path.write_bytes(base64.b64encode(b"new"))
            raise t3_mcp._Unauthorized("Sign in")
        return {"providers": []}

    monkeypatch.setattr(t3_mcp, "_capabilities", read)
    assert t3_mcp.read_capabilities() == {"providers": []}
    assert seen == ["old", "new"]


def test_automatic_catalog_uses_only_read_only_mcp_and_real_capture_time(
    local, capsys, monkeypatch, tmp_path
):
    source = T3Catalog.from_file(discovery.BUNDLED_CATALOG)
    providers = [provider.model_dump(by_alias=True) for provider in source.providers]
    providers[0]["constraints"] = ["Reported constraint"]
    response = {"providers": providers}
    post = Mock(
        side_effect=[
            {"id": 1, "result": {"protocolVersion": "2025-11-25"}},
            {},
            {"id": 2, "result": {"structuredContent": response}},
        ]
    )
    monkeypatch.setattr(t3_mcp, "_post", post)
    monkeypatch.setattr(t3_mcp, "STATE_DIR", tmp_path)
    monkeypatch.setattr(t3_mcp, "_protect", Mock(return_value=b"test-only"))
    monkeypatch.setenv("T3CODE_PORT", "3773")
    (tmp_path / "t3-mcp-3773.dpapi").write_bytes(b"dGVzdA==")
    monkeypatch.setattr(discovery, "discover_codex", Mock(return_value=[]))
    monkeypatch.setattr(discovery, "_opencode_models", Mock(return_value=[]))
    monkeypatch.setattr(
        discovery.T3Adapter, "discover_models", Mock(return_value=ThreadDiscovery())
    )
    monkeypatch.setattr(
        discovery.T3Adapter, "start", Mock(side_effect=AssertionError("Inference"))
    )
    monkeypatch.setattr(management, "_quota", Mock(return_value=(measured(), None)))
    before = datetime.now(UTC)
    assert cli.main(["models", "refresh", "--json", "--registry", str(local)]) == 0
    result = json.loads(capsys.readouterr().out)
    captured = discovery.load_catalog()
    assert before <= captured.captured_at <= datetime.now(UTC)
    assert captured.source == "t3_mcp"
    assert captured.model_dump(by_alias=True)["providers"] == providers
    assert result["t3_catalog"][0]["evidence"] == "cached_t3_mcp"
    codex = [item for item in result["models"] if item["provider"] == "codex"]
    assert codex and all(
        item["admission"]["code"] == "provider_unavailable" for item in codex
    )
    calls = [call.args[1] for call in post.call_args_list]
    assert [call["method"] for call in calls] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert calls[-1]["params"] == {"name": "orchestrator_capabilities", "arguments": {}}
    assert "test-only" not in discovery.CACHED_CATALOG.read_text(encoding="utf-8")
    assert discovery.admission_catalog(RoutingConfig.load(local).policy) == captured
    assert post.call_count == 3


def test_fresh_mcp_catalog_cannot_override_billing_or_quota(local, monkeypatch, capsys):
    source = T3Catalog.from_file(discovery.BUNDLED_CATALOG)
    monkeypatch.setattr(
        discovery,
        "read_capabilities",
        Mock(
            return_value={
                "providers": [
                    provider.model_dump(by_alias=True) for provider in source.providers
                ]
            }
        ),
    )
    config = RoutingConfig.load(local)
    config.models[0].billing_verified = False
    local.write_text(config.model_dump_json(), encoding="utf-8")
    discovery.admission_catalog(config.policy)
    monkeypatch.setattr(management, "_quota", Mock(return_value=(measured(), None)))
    assert (
        cli.main(
            ["models", "available", "--verbose", "--json", "--registry", str(local)]
        )
        == 0
    )
    items = json.loads(capsys.readouterr().out)["models"]
    by_id = {item["model"]: item for item in items if item["configured"]}
    assert by_id[config.models[0].model]["admission"]["code"] == "billing"
    assert by_id[config.models[1].model]["trusted_live_eligible"]
    assert not by_id["gemini-4-hydrogen"]["trusted_live_eligible"]
    assert by_id["gemini-4-hydrogen"]["admission"]["code"].startswith("quota_")


@pytest.mark.parametrize(
    "bad_response",
    [
        {"providers": []},
        {"providers": [{}]},
        {"providers": "bad"},
        None,
    ],
)
def test_failed_catalog_read_preserves_previous_timestamp_and_denies_stale_data(
    local, monkeypatch, bad_response
):
    old = T3Catalog.from_file(discovery.BUNDLED_CATALOG)
    old.captured_at = datetime.now(UTC) - timedelta(minutes=10)
    previous = old.model_dump_json(by_alias=True).encode()
    discovery.CACHED_CATALOG.write_bytes(previous)
    read = Mock(return_value=bad_response)
    if bad_response is None:
        read.side_effect = t3_mcp.CatalogError("T3 sign-in required.")
    monkeypatch.setattr(discovery, "read_capabilities", read)
    with pytest.raises(t3_mcp.CatalogError):
        discovery.admission_catalog(RoutingConfig.load(local).policy)
    assert discovery.CACHED_CATALOG.read_bytes() == previous
    read.side_effect = None
    read.return_value = json.loads(previous)
    with pytest.raises(t3_mcp.CatalogError):
        discovery.refresh_catalog()
    assert discovery.CACHED_CATALOG.read_bytes() == previous


@pytest.mark.parametrize("input_kind", ["argument", "file", "stdin"])
def test_natural_language_from_other_directory_is_a_provisional_preview(
    local, capsys, monkeypatch, tmp_path, input_kind
):
    unrelated = tmp_path / "caller folder"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    monkeypatch.setattr(cli.QuotaAdapter, "snapshot", Mock(return_value=measured()))
    start = Mock(side_effect=AssertionError("No live inference"))
    monkeypatch.setattr(cli.T3Adapter, "start", start)
    text = 'Find the "missing" tests & summarize them.'
    if input_kind == "argument":
        args = [text]
    elif input_kind == "file":
        prompt = unrelated / "prompt file.txt"
        prompt.write_text(text, encoding="utf-8-sig")
        args = ["--prompt-file", str(prompt)]
    else:
        monkeypatch.setattr(sys, "stdin", io.StringIO(text))
        args = ["--stdin"]
    assert cli.main(["run", *args, "--mode", "direct", "--registry", str(local)]) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["request"]["task"] == text and run["request"]["project"] == str(
        unrelated
    )
    assert run["request"]["mode"] == "direct" and run["status"] == "dry_run"
    assert list(run["routes"]) == ["planner"] and "No AI assessment" in run["summary"]
    start.assert_not_called()


def test_controlled_native_lane_is_blocked_and_cancellation_does_not_claim_termination(
    local, capsys, monkeypatch
):
    launch = Mock(side_effect=AssertionError("No native inference"))
    monkeypatch.setattr(CodexAdapter, "_execute", launch)
    assert (
        cli.main(
            [
                "run",
                "Read a README",
                "--live",
                "--backend",
                "codex",
                "--registry",
                str(local),
            ]
        )
        == 3
    )
    paused = json.loads(capsys.readouterr().out)
    assert paused["reason"] == CODEX_BLOCKER
    assert cli.main(["cancel", paused["run_id"]]) == 0
    cancelled = json.loads(capsys.readouterr().out)
    assert (
        cancelled["new_dispatches_blocked"]
        and not cancelled["provider_cancellation_requested"]
    )
    assert cancelled["provider_termination"] == "no_dispatch_recorded"
    assert cancel_run(paused["run_id"], cli.DEFAULT_DATABASE)["status"] == "cancelled"
    assert cli.main(["resume", paused["run_id"], "--live"]) == 2
    launch.assert_not_called()


def test_native_codex_command_and_jsonl_receipts(tmp_path, monkeypatch):
    args = ThreadStartRequest(
        project=str(tmp_path),
        message="Inspect",
        wait=True,
        output_schema_path=tmp_path / "result.json",
        selection=ProviderSelection(
            provider_instance_id="codex",
            model="exact-model",
            options=[
                {"id": "reasoningEffort", "value": "medium"},
                {"id": "serviceTier", "value": "default"},
            ],
        ),
    )
    events = b'{"type":"thread.started","thread_id":"native-thread"}\n{"type":"item.completed","item":{"type":"agent_message","text":"{\\"ok\\":true}"}}\n{"type":"turn.completed"}\n'
    assert parse_receipt(events, None, structured=True).state == "ambiguous"
    monkeypatch.setattr(
        "strategist.adapters.codex.codex_executable", lambda: "codex.exe"
    )
    mocked = Mock(return_value=subprocess.CompletedProcess([], 0, events, b""))
    monkeypatch.setattr("strategist.adapters.codex.subprocess.run", mocked)
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    result = CodexAdapter()._execute(args)
    assert (
        result.state == "completed"
        and result.thread.thread_id == "native-thread"
        and result.output == {"ok": True}
    )
    command = mocked.call_args.args[0]
    assert {
        "--ignore-user-config",
        "agents.enabled=false",
        "features.shell_tool=false",
        "mcp_servers={}",
        'forced_login_method="chatgpt"',
        "exact-model",
        'model_reasoning_effort="medium"',
    } <= set(command)
    assert "OPENAI_API_KEY" not in mocked.call_args.kwargs["env"]


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher")
def test_copied_windows_launcher_forwards_argv_and_stdin(tmp_path, local):
    source = Path(sys.executable).with_name("strat.exe")
    if not source.is_file():
        pytest.skip("uv project launcher is not installed")
    bin_dir = tmp_path / "test bin"
    bin_dir.mkdir()
    launcher = bin_dir / "strat.exe"
    shutil.copyfile(source, launcher)
    caller = tmp_path / "caller"
    caller.mkdir()
    result = subprocess.run(
        [launcher, "config", "validate", "--registry", local],
        cwd=caller,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0 and json.loads(result.stdout)["registry"] == str(
        local
    )
    result = subprocess.run(
        [launcher, "run", "--stdin", "--project", ""],
        cwd=caller,
        input="Unicode task: über".encode(),
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert (
        result.returncode == 2
        and b"project" in result.stderr
        and b"task\r\n" not in result.stderr
    )


def test_global_launcher_refuses_a_name_collision(tmp_path):
    (tmp_path / "strat.cmd").write_text("@echo off", encoding="ascii")
    with pytest.raises(ValueError, match="Another strat command"):
        windows._collisions(str(tmp_path), ())


@pytest.mark.skipif(os.name != "nt", reason="Windows user PATH installer")
def test_install_and_uninstall_only_own_executable_and_user_path(tmp_path, monkeypatch):
    import winreg

    launcher = Path(sys.executable).with_name("strat.exe")
    if not launcher.is_file():
        pytest.skip("uv project launcher is not installed")
    monkeypatch.setenv("PATH", str(launcher.parent))
    directory = tmp_path / "user bin"
    target, marker = directory / "strat.exe", directory / ".strategist-launcher.json"
    monkeypatch.setattr(windows, "_paths", lambda: (directory, target, marker))
    monkeypatch.setattr(windows, "_notify_windows", Mock())
    values = {"Path": str(tmp_path / "existing path")}
    open_key = Mock(side_effect=lambda *args: nullcontext("mock user environment"))
    monkeypatch.setattr(winreg, "CreateKeyEx", open_key)
    monkeypatch.setattr(
        winreg, "QueryValueEx", lambda key, name: (values[name], winreg.REG_EXPAND_SZ)
    )
    monkeypatch.setattr(
        winreg,
        "SetValueEx",
        lambda key, name, reserved, kind, value: values.update({name: value}),
    )
    original = values["Path"]
    assert "Installed" in windows.install()
    assert target.read_bytes() == launcher.read_bytes()
    assert values["Path"].split(os.pathsep) == [original, str(directory)]
    assert "Installed" in windows.install()
    assert values["Path"].split(os.pathsep) == [original, str(directory)]
    assert "Removed" in windows.uninstall()
    assert not target.exists() and values["Path"] == original
    assert all(
        call.args[0] == winreg.HKEY_CURRENT_USER for call in open_key.call_args_list
    )
