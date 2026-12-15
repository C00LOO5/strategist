import json
import queue
import runpy
import subprocess
import sys
from unittest.mock import Mock

import pytest

from strategist.adapters import quota
from strategist.schemas import AdapterError

STAMP = "2026-12-14T09:43:19Z"


@pytest.fixture
def utility(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return runpy.run_path(str(quota._SCRIPT))


def test_cache_is_user_local_and_setup_needs_explicit_option(utility, tmp_path, capsys):
    assert utility["CACHE_DIR"] == tmp_path / "Strategist" / "quota"
    with pytest.raises(SystemExit) as stopped:
        utility["build_parser"]().parse_args(["--setup", "synthetic-marker"])
    assert stopped.value.code == 2
    assert "synthetic-marker" not in capsys.readouterr().err
    with pytest.raises(SystemExit):
        utility["build_parser"]().parse_args(["--setup"])


@pytest.mark.parametrize(
    "bad", [True, False, -1, 101, float("nan"), float("inf"), "25", []]
)
def test_malformed_observations_cannot_become_capacity(utility, bad):
    for function, args in (
        ("_codex_pool", ("codex", {"primary": {"usedPercent": bad}}, {})),
        ("_codex_pool", ("codex", {"individualLimit": {"remainingPercent": bad}}, {})),
        ("_opencode_pools", ({"rolling": {"percent": bad, "status": "ok"}},)),
        (
            "_antigravity_pools",
            (
                {
                    "command": {
                        "data": {"groups": [{"buckets": [{"remaining_fraction": bad}]}]}
                    }
                },
            ),
        ),
    ):
        with pytest.raises(utility["ProviderError"], match="unexpected_response"):
            utility[function](*args)


def test_normalized_provider_units_and_unknown_windows(utility):
    codex = utility["_codex_pool"]("codex", {"primary": {"usedPercent": 75}}, {})
    assert codex["remaining_percent"] == 25
    go = utility["_opencode_pools"](
        {
            "rolling": {"percent": 75, "status": "ok"},
            "weekly": {"percent": None, "status": "ok"},
        }
    )[0]
    assert (
        go["status"] == "unknown" and go["quota_windows"][0]["remaining_percent"] == 25
    )
    agy = utility["_antigravity_pools"](
        {"command": {"data": {"groups": [{"buckets": [{"remaining_fraction": 0.25}]}]}}}
    )[0]
    assert agy["remaining_percent"] == 25


@pytest.mark.parametrize(
    "label",
    [
        "password=",
        "refresh_token=",
        "Cookie: ",
        "Authorization: Basic ",
        "unclassified provider message ",
    ],
)
def test_quota_errors_withhold_provider_messages(utility, monkeypatch, label):
    marker = "synthetic-marker"
    raw = label + marker
    codex = utility["_codex_pool"]("codex", {"rateLimitReachedType": raw}, {})
    go = utility["_opencode_pools"]({"rolling": {"status": raw, "percent": 50}})
    assert marker not in json.dumps([codex, go])
    assert codex["restrictions"] and go[0]["status"] == "restricted"
    if not label.startswith("unclassified"):
        assert marker not in utility["_sanitize_text"](raw)
    responses = queue.Queue()
    responses.put(json.dumps({"id": 2, "error": {"message": raw}}).encode())
    with pytest.raises(utility["ProviderError"]) as failure:
        utility["_rpc_await"](Mock(), responses, 2, float("inf"))
    assert failure.value.kind == "rpc_error"
    assert marker not in str(failure.value.to_dict())
    monkeypatch.setattr(utility["shutil"], "which", lambda _: "test-agy")
    monkeypatch.setattr(
        subprocess,
        "run",
        Mock(return_value=subprocess.CompletedProcess([], 7, b"", raw.encode())),
    )
    with pytest.raises(utility["ProviderError"]) as failure:
        utility["fetch_antigravity"]()
    detail = failure.value.to_dict()["detail"]
    assert "exit 7" in detail and marker not in detail


def window(id_, remaining, status, **fields):
    return {
        "window": id_,
        "window_label": id_,
        "remaining_percent": remaining,
        "status": status,
        "reset_at": STAMP,
        "reset_at_passed": True,
        **fields,
    }


def pool(id_, remaining, status, windows, **fields):
    return {
        "pool": id_,
        "label": id_,
        "remaining_percent": remaining,
        "status": status,
        "quota_windows": windows,
        "restrictions": [],
        **fields,
    }


def provider(pools, *, state="cached", **fields):
    return {
        "state": state,
        "fresh": state in ("cached", "live"),
        "stale": state == "stale",
        "retrieved_at": None if state == "unavailable" else STAMP,
        "age_seconds": {"live": 0, "cached": 120, "stale": 420, "unavailable": None}[
            state
        ],
        "error": None,
        "pools": pools,
        **fields,
    }


def cli_result(providers, exit_code=0):
    document = {
        "schema": "ai-quota/1",
        "generated_at": STAMP,
        "providers": providers,
        "caveats": ["Free hosted model allowance remains unknown."],
    }
    return subprocess.CompletedProcess(
        [], exit_code, json.dumps(document).encode(), b""
    )


@pytest.fixture
def run(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(quota.subprocess, "run", mock)
    return mock


def test_preserves_pool_and_window_restrictions_and_shared_subscription_allowances(run):
    run.return_value = cli_result(
        {
            "codex": provider(
                [
                    pool(
                        "codex",
                        12,
                        "restricted",
                        [
                            window(
                                "primary", 50, "available", window_duration_mins=300
                            ),
                            window(
                                "secondary", 12, "available", window_duration_mins=10080
                            ),
                        ],
                        restrictions=["ordinary_usage_disallowed"],
                        provider_reported={"ordinary_usage_allowed": False},
                        credits={"unlimited": True},
                    ),
                    pool(
                        "other-codex-bucket",
                        40,
                        "exhausted",
                        [window("primary", 40, "available")],
                        restrictions=["workspace_owner_usage_limit_reached"],
                    ),
                ]
            ),
            "antigravity": provider(
                [
                    pool(
                        "gemini-models",
                        0,
                        "exhausted",
                        [
                            window("weekly", 0, "exhausted", bucket_id="gemini-weekly"),
                            window("5h", 100, "available", bucket_id="gemini-5h"),
                        ],
                    )
                ],
                state="live",
                cache_write_failed=True,
            ),
            "opencode_go": provider(
                [
                    pool(
                        "opencode-go",
                        None,
                        "unknown",
                        [
                            window(
                                "rolling",
                                None,
                                "unknown",
                                reset_at="provider date",
                                reset_at_passed=False,
                            ),
                            window(
                                "weekly", None, "unknown", provider_status="unknown"
                            ),
                            window("monthly", None, "unknown"),
                        ],
                    )
                ]
            ),
        }
    )
    result = quota.QuotaAdapter().snapshot()
    assert result.schema_version == "ai-quota/1"
    assert result.caveats == ["Free hosted model allowance remains unknown."]
    codex = result.providers["codex"]
    assert codex.state == "cached" and codex.fresh
    restricted, exhausted = codex.pools
    assert restricted.status == "restricted"
    assert restricted.remaining_percent == 12
    assert restricted.restrictions == ["ordinary_usage_disallowed"]
    assert restricted.provider_reported == {"ordinary_usage_allowed": False}
    assert restricted.credits == {"unlimited": True}
    assert exhausted.status == "exhausted" and exhausted.remaining_percent == 40
    agy = result.providers["antigravity"]
    assert agy.cache_write_failed
    (gemini,) = agy.pools
    assert gemini.pool == "gemini-models" and gemini.status == "exhausted"
    assert [w.bucket_id for w in gemini.quota_windows] == ["gemini-weekly", "gemini-5h"]
    assert gemini.quota_windows[0].reset_at_passed is True
    (go,) = result.providers["opencode_go"].pools
    assert go.status == "unknown" and go.remaining_percent is None
    assert [w.window for w in go.quota_windows] == ["rolling", "weekly", "monthly"]
    assert go.quota_windows[0].reset_at == "provider date"
    assert "--refresh" not in run.call_args.args[0]


def test_stale_data_keeps_last_observation_and_sanitized_error(run):
    run.return_value = cli_result(
        {
            "codex": provider(
                [
                    pool(
                        "codex",
                        None,
                        "unknown",
                        [
                            window(
                                "secondary",
                                None,
                                "unknown",
                                last_observed_status="exhausted",
                                last_observed_remaining_percent=0,
                            )
                        ],
                        stale=True,
                        last_observed_status="exhausted",
                        last_observed_remaining_percent=0,
                    )
                ],
                state="stale",
                error={"type": "timeout", "detail": "provider deadline"},
            )
        }
    )
    state = quota.QuotaAdapter().snapshot(provider="codex").providers["codex"]
    assert state.stale and not state.fresh
    assert state.error.type == "timeout"
    assert state.age_seconds == 420
    for item in (state.pools[0], state.pools[0].quota_windows[0]):
        assert item.remaining_percent is None
        assert item.status == "unknown"
        assert item.last_observed_status == "exhausted"
        assert item.last_observed_remaining_percent == 0


def test_unavailable_quota_is_a_valid_snapshot_on_exit_three(run):
    run.return_value = cli_result(
        {
            "antigravity": provider(
                [], state="unavailable", error={"type": "cli_not_found"}
            )
        },
        3,
    )
    state = (
        quota.QuotaAdapter().snapshot(provider="antigravity").providers["antigravity"]
    )
    assert state.state == "unavailable"
    assert state.error.type == "cli_not_found"
    assert not state.fresh and not state.stale
    assert state.pools == []


def test_reports_unavailable_provider_alongside_live_and_cached(run):
    run.return_value = cli_result(
        {
            "opencode_go": provider(
                [], state="unavailable", error={"type": "network_error"}
            ),
            "codex": provider([pool("codex", None, "unknown", [])]),
            "antigravity": provider(
                [
                    pool(
                        "gemini-models",
                        50,
                        "available",
                        [window("5h", 50, "available")],
                    )
                ],
                state="live",
            ),
        }
    )
    result = quota.QuotaAdapter().snapshot()
    assert result.providers["opencode_go"].state == "unavailable"
    assert result.providers["codex"].state == "cached"
    assert result.providers["antigravity"].state == "live"


def test_utility_path_is_independent_of_current_directory(run, monkeypatch, tmp_path):
    run.return_value = cli_result({"codex": provider([], state="unavailable")}, 3)
    monkeypatch.chdir(tmp_path)
    adapter = quota.QuotaAdapter(timeout=8)
    adapter.snapshot(provider="codex", refresh=True)
    args, kwargs = run.call_args
    assert adapter.script_path.is_file()
    assert args[0] == [
        sys.executable,
        str(adapter.script_path),
        "--provider",
        "codex",
        "--refresh",
    ]
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 8
    assert kwargs["env"]["OTEL_SDK_DISABLED"] == "true"


@pytest.mark.parametrize(
    "stdout, exit_code, kind",
    [
        (b"not json", 0, "invalid_json"),
        (b"{}", 3, "invalid_response"),
        (b"{}", 2, "nonzero_exit"),
    ],
)
def test_quota_process_errors_are_distinct_from_provider_unavailability(
    run, stdout, exit_code, kind
):
    run.return_value = subprocess.CompletedProcess([], exit_code, stdout, b"ignored")
    with pytest.raises(AdapterError) as error:
        quota.QuotaAdapter().snapshot()
    assert error.value.error.kind == kind
    assert error.value.error.exit_code == exit_code


@pytest.mark.parametrize(
    "side_effect, kind",
    [
        (FileNotFoundError(), "missing_executable"),
        (subprocess.TimeoutExpired("python", 30), "timeout"),
        (PermissionError(), "spawn_failed"),
    ],
)
def test_quota_subprocess_start_and_timeout_errors(run, side_effect, kind):
    run.side_effect = side_effect
    with pytest.raises(AdapterError) as error:
        quota.QuotaAdapter().snapshot()
    assert error.value.error.kind == kind


def test_missing_quota_script_never_spawns(run, tmp_path):
    with pytest.raises(AdapterError) as error:
        quota.QuotaAdapter(script_path=tmp_path / "missing.py").snapshot()
    assert error.value.error.kind == "missing_executable"
    run.assert_not_called()


@pytest.mark.parametrize(
    "summary, exit_code",
    [
        (provider([], state="unavailable"), 0),
        (provider([pool("codex", 5, "available", [])], state="stale"), 0),
        (provider([pool("codex", 101, "available", [])]), 0),
        (provider([]), 3),
    ],
)
def test_rejects_inconsistent_quota_data(run, summary, exit_code):
    run.return_value = cli_result({"codex": summary}, exit_code)
    with pytest.raises(AdapterError) as error:
        quota.QuotaAdapter().snapshot(provider="codex")
    assert error.value.error.kind == "invalid_response"
