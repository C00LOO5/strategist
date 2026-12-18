import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from strategist.adapters import t3, t3_mcp
from strategist.schemas import (
    AdapterError,
    AgentExecutionRequest,
    ModelOption,
    ProviderSelection,
    ThreadStartRequest,
)

THREAD = "test-thread"
SCHEMA_ERROR = b"The output schema is not a usable JSON Schema.\r\n"
RUN = "test-run"
PROJECT = "test-project"


def test_isolated_launch_grants_and_revocation(tmp_path, monkeypatch):
    monkeypatch.setattr(t3_mcp, "STATE_DIR", tmp_path)
    monkeypatch.setenv("T3CODE_PORT", "3773")
    monkeypatch.setattr(t3_mcp, "_protect", lambda data, **kwargs: data)
    authorize = Mock(side_effect=["read", "auto", "go"])
    monkeypatch.setattr(t3_mcp, "_authorize", authorize)
    call = Mock(return_value={})
    monkeypatch.setattr(t3_mcp, "_call_tool", call)
    t3_mcp.read_capabilities(login=True)
    go = ProviderSelection(instanceId="opencode", model="opencode-go/glm-5.3")
    with pytest.raises(t3_mcp.AuthorizationError):
        t3_mcp.launch_mode("opencode_go", go)
    t3_mcp.manage_launch_grant("auto", revoke=False)
    assert t3_mcp.launch_mode("opencode_go", go) == "auto"
    t3_mcp.manage_launch_grant("opencode-go", revoke=False)
    assert authorize.call_args.args == (t3_mcp._FULL,)
    assert t3_mcp.launch_mode("opencode_go", go) == "full-access"
    assert t3_mcp.launch_mode("opencode_go", go, allow_full=False) == "auto"
    for provider in ("codex", "antigravity"):
        selection = ProviderSelection(instanceId=provider, model="example")
        assert t3_mcp.launch_mode(provider, selection) == "auto"
        t3_mcp.launch(
            selection=selection,
            runtime="auto",
            project=PROJECT,
            title="job",
            message="task",
            schema={},
        )
        assert call.call_args.args[0] == "auto"
    schema = tmp_path / "schema.json"
    schema.write_text("{}")
    request = t3.ManagedLaunch(
        project=".",
        project_id=PROJECT,
        runtime_mode="full-access",
        selection=go,
        title="job",
        message="task",
        output_schema_path=schema,
    )
    call.return_value = {
        "threadId": THREAD,
        "runId": RUN,
        "status": "running",
        "projectId": PROJECT,
        "modelSelection": go.model_dump(by_alias=True),
    }
    result = t3.T3Adapter().start(request)
    assert result.thread.run_id == RUN and result.state == "submitted"
    token, name, args = call.call_args.args
    assert (token, name, args["runtimeMode"]) == (
        "go",
        "t3_thread_launch",
        "full-access",
    )
    assert args["modelSelection"] == {
        "instanceId": "opencode",
        "model": go.model,
        "options": {},
    }
    call.side_effect = t3_mcp._Unauthorized("expired")
    call.reset_mock()
    assert t3.T3Adapter().start(request).state == "ambiguous"
    call.assert_called_once()
    call.side_effect = None
    t3_mcp.read_run_output(THREAD, RUN)
    assert call.call_args.args[:2] == ("read", "t3_thread_wait")
    post = Mock()
    monkeypatch.setattr(t3_mcp, "_post", post)
    t3_mcp.manage_launch_grant("opencode-go", revoke=True)
    post.assert_called_once_with("/oauth/mcp/revoke", {"token": "go"}, form=True)
    assert t3_mcp.launch_mode("opencode_go", go) == "auto"


@pytest.mark.parametrize(
    "instance,model",
    [
        ("codex", "opencode-go/x"),
        ("opencode", "opencode/free"),
        ("opencode", "ollama/x"),
        ("opencode", "opencode-go/"),
    ],
)
def test_reject_wrong_full_access_identity_before_decryption(
    monkeypatch, instance, model
):
    decrypt = Mock()
    monkeypatch.setattr(t3_mcp, "_open_grant", decrypt)
    selection = ProviderSelection(instanceId=instance, model=model)
    with pytest.raises(t3_mcp.CatalogError):
        t3_mcp.launch_mode("opencode_go", selection)
    with pytest.raises(t3_mcp.CatalogError):
        t3_mcp.launch(
            selection=selection,
            runtime="full-access",
            project=PROJECT,
            title="job",
            message="task",
            schema={},
        )
    decrypt.assert_not_called()


def test_project_lookup_fails_closed_on_ambiguous_root(tmp_path, monkeypatch):
    project = {"id": PROJECT, "workspaceRoot": str(tmp_path)}
    page = {"projects": [project], "nextCursor": None}
    monkeypatch.setattr(t3_mcp, "_authenticated", lambda read: read("read"))
    call = Mock(return_value=page)
    monkeypatch.setattr(t3_mcp, "_call_tool", call)
    assert t3_mcp.project_id(str(tmp_path)) == PROJECT
    call.assert_called_once_with("read", "t3_project_list", {"cursor": 0})
    page["projects"].append(project)
    with pytest.raises(t3_mcp.CatalogError):
        t3_mcp.project_id(str(tmp_path))


def finished(status="completed", **fields):
    return {
        "threadId": THREAD,
        "runId": RUN,
        "status": status,
        "reply": None,
        "error": None,
        **fields,
    }


def cli_result(document, exit_code=0, stderr=b""):
    return subprocess.CompletedProcess(
        [], exit_code, json.dumps(document).encode(), stderr
    )


@pytest.fixture
def mcp_read(tmp_path, monkeypatch):
    monkeypatch.setattr(t3_mcp, "STATE_DIR", tmp_path)
    monkeypatch.setenv("T3CODE_PORT", "3773")
    (tmp_path / "t3-mcp-3773.dpapi").write_bytes(b"fixture")
    monkeypatch.setattr(t3_mcp, "_open_grant", Mock(return_value="test-only"))
    monkeypatch.setattr(t3_mcp, "_authorize", Mock(side_effect=AssertionError("login")))
    post = Mock()
    monkeypatch.setattr(t3_mcp, "_post", post)

    def respond(result):
        post.side_effect = [
            {"id": 1, "result": {"protocolVersion": "2025-11-25"}},
            {},
            result if isinstance(result, Exception) else {"id": 2, "result": result},
        ]
        return post

    return respond


@pytest.mark.parametrize("as_text", [True, False])
def test_read_original_run_uses_only_bounded_mcp_wait(cli, mcp_read, as_text):
    adapter, run, _ = cli
    data = {
        "threadId": THREAD,
        "runId": RUN,
        "timedOut": False,
        "status": "completed",
        "resultRun": {"runId": RUN, "status": "completed"},
        "output": {"summary": "original"},
    }
    post = mcp_read(
        {"content": [{"type": "text", "text": json.dumps(data)}]}
        if as_text
        else {"structuredContent": data}
    )
    assert adapter.read_run_output(THREAD, RUN) == data["output"]
    calls = [call.args[1] for call in post.call_args_list]
    assert [call["method"] for call in calls] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert calls[-1]["params"] == {
        "name": "t3_thread_wait",
        "arguments": {
            "threadId": THREAD,
            "runId": RUN,
            "timeoutMs": 3000,
            "untilOutput": True,
        },
    }
    run.assert_not_called()


@pytest.mark.parametrize(
    "change,kind",
    [
        ({"threadId": "other"}, "invalid_response"),
        ({"runId": "other"}, "invalid_response"),
        ({"resultRun": {"runId": "other", "status": "completed"}}, "invalid_response"),
        ({"resultRun": {"runId": RUN, "status": "running"}}, "invalid_response"),
        ({"resultRun": None}, "invalid_response"),
        ({"status": "running"}, "invalid_response"),
        ({"timedOut": 0}, "invalid_response"),
        ({"timedOut": True}, "timeout"),
        ({}, "missing_output"),
    ],
)
def test_wait_requires_exact_completed_original_run(cli, mcp_read, change, kind):
    adapter, run, _ = cli
    data = {"threadId": THREAD, "runId": RUN, "timedOut": False, "status": "completed"}
    if change:
        data["output"] = {"summary": "unsafe"}
    mcp_read({"structuredContent": {**data, **change}})
    with pytest.raises(AdapterError) as error:
        adapter.read_run_output(THREAD, RUN)
    assert error.value.error.kind == kind
    run.assert_not_called()


@pytest.mark.parametrize(
    "response,kind",
    [
        (TimeoutError("private"), "timeout"),
        (t3_mcp._Unauthorized(t3_mcp._LOGIN), "authorization"),
        (
            {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": '{"code":"thread_not_found","message":"private"}',
                    }
                ],
            },
            "thread_not_found",
        ),
        ({"structuredContent": ["private"]}, "invalid_response"),
    ],
)
def test_wait_errors_are_sanitized_without_resubmission(cli, mcp_read, response, kind):
    adapter, run, _ = cli
    post = mcp_read(response)
    with pytest.raises(AdapterError) as error:
        adapter.read_run_output(THREAD, RUN)
    assert error.value.error.kind == kind
    assert "private" not in str(error.value)
    assert post.call_count == 3
    run.assert_not_called()


def test_deleted_thread_is_identified_before_output_read(cli):
    adapter, run, _ = cli
    run.return_value = subprocess.CompletedProcess(
        [],
        1,
        b"",
        b"Thread test-thread is no longer available. Thread ids belong to one environment.",
    )
    with pytest.raises(AdapterError) as error:
        adapter.show(THREAD, messages=0)
    assert error.value.error.kind == "thread_not_found"


@pytest.fixture
def cli(monkeypatch, tmp_path):
    executable = tmp_path / "T3 test.exe"
    monkeypatch.setattr(t3.shutil, "which", Mock(return_value=str(executable)))
    run = Mock()
    monkeypatch.setattr(t3.subprocess, "run", run)
    return t3.T3Adapter(base_dir=tmp_path / "T3 state", timeout=17), run, executable


@pytest.fixture
def selection():
    return ProviderSelection(
        provider_instance_id="test-instance",
        model="test-model",
        options=[
            ModelOption(id="reasoningEffort", value="high"),
            ModelOption(id="testFlag", value=False),
        ],
    )


def test_launch_grant_probe_is_read_only_and_never_opens_browser(monkeypatch, tmp_path):
    monkeypatch.setattr(t3_mcp, "STATE_DIR", tmp_path)
    monkeypatch.setattr(t3_mcp, "_authorize", Mock(side_effect=AssertionError("login")))
    monkeypatch.setattr(t3_mcp, "_launch_token", lambda path: path.name)
    call = Mock(return_value={"projects": []})
    monkeypatch.setattr(t3_mcp, "_call_tool", call)
    t3_mcp.check_launch_grant("auto")
    call.assert_called_once_with(
        t3_mcp._launch_path("auto").name, "t3_project_list", {"cursor": 0}
    )
    call.side_effect = t3_mcp.AuthorizationError("expired")
    with pytest.raises(t3_mcp.CatalogError, match="opencode-go login"):
        t3_mcp.check_launch_grant("full-access")
    assert call.call_count == 2


@pytest.mark.parametrize(
    "options",
    [
        {"reasoningEffort": "low", "testFlag": False},
        [{"id": "reasoningEffort", "value": "low"}, {"id": "testFlag", "value": False}],
        {"reasoningEffort": "high", "testFlag": 0},
        None,
    ],
)
def test_contradictory_receipt_options_are_held(
    selection, options, tmp_path, monkeypatch
):
    schema = tmp_path / "schema.json"
    schema.write_text("{}")
    request = t3.ManagedLaunch(
        project=".",
        project_id=PROJECT,
        runtime_mode="auto",
        selection=selection,
        title="job",
        message="task",
        output_schema_path=schema,
    )
    launch = Mock(
        return_value={
            "threadId": THREAD,
            "runId": RUN,
            "projectId": PROJECT,
            "status": "running",
            "modelSelection": {
                **selection.model_dump(by_alias=True),
                "options": options,
            },
        }
    )
    monkeypatch.setattr(t3_mcp, "launch", launch)
    result = t3.T3Adapter().start(request)
    assert result.state == "ambiguous" and result.error.kind == "selection_mismatch"
    assert result.thread.run_id == RUN
    launch.assert_called_once()


def test_t3_schema_only_removes_constraints_from_schema_nodes():
    schema = {
        "$defs": {"pattern": {"type": "string", "pattern": "^a", "minLength": 1}},
        "properties": {
            "pattern": {
                "items": {"anyOf": [{"pattern": "x"}, {"$ref": "#/$defs/pattern"}]}
            },
        },
        "required": ["pattern"],
        "additionalProperties": False,
        "default": {"pattern": "literal"},
        "examples": [{"pattern": "example"}],
    }
    original = json.dumps(schema)
    compatible = t3.t3_output_schema(schema)
    assert compatible == {
        **schema,
        "$defs": {"pattern": {"type": "string", "minLength": 1}},
        "properties": {
            "pattern": {"items": {"anyOf": [{}, {"$ref": "#/$defs/pattern"}]}}
        },
    }
    compatible["default"].clear()
    assert json.dumps(schema) == original


@pytest.mark.parametrize(
    "stdout,stderr,with_schema,rejected",
    [
        (b"", SCHEMA_ERROR, True, True),
        (b"", SCHEMA_ERROR, False, False),
        (b"", b"warning\n" + SCHEMA_ERROR, True, False),
        (b'{"threadId":"partial",', SCHEMA_ERROR, True, False),
        (b"", b"unclassified failure", True, False),
    ],
)
def test_only_exact_schema_launch_rejection_is_definitive(
    cli, selection, tmp_path, stdout, stderr, with_schema, rejected
):
    adapter, run, _ = cli
    run.return_value = subprocess.CompletedProcess([], 1, stdout, stderr)
    result = adapter.start(
        ThreadStartRequest(
            project=PROJECT,
            selection=selection,
            message="Plan",
            wait=True,
            output_schema_path=tmp_path / "output.json" if with_schema else None,
        )
    )
    run.assert_called_once()
    if rejected:
        assert result.state == "error" and result.error.kind == "schema_rejected"
        assert "before thread creation" in result.error.detail
    else:
        assert result.state == "ambiguous" and result.error.kind == "nonzero_exit"
    if stdout:
        assert result.thread.thread_id == "partial"


def test_submission_diagnostics_are_bounded_and_do_not_echo_secrets(cli, tmp_path):
    adapter, run, _ = cli
    private = (
        b"401 Unauthorized Authorization: Bearer private ENV=hidden " + b"x" * 5000
    )
    run.side_effect = [
        subprocess.CompletedProcess([], 1, b"", private),
        cli_result(finished("failed", error=private.decode()), 1),
        subprocess.CompletedProcess([], 1, b"", SCHEMA_ERROR),
    ]
    request = AgentExecutionRequest(
        message="Continue", wait=True, output_schema_path=tmp_path / "schema.json"
    )
    for state in ("ambiguous", "failed"):
        result = adapter.send(THREAD, request)
        assert result.state == state
        assert "authentication failed" in result.error.detail
        assert "[truncated]" in result.error.detail and len(result.error.detail) < 160
        assert (
            "private" not in result.model_dump_json()
            and "hidden" not in result.model_dump_json()
        )
    assert adapter.send(THREAD, request).state == "ambiguous"


def test_start_with_worktree_and_explicit_provider(cli, selection, tmp_path):
    adapter, run, executable = cli
    run.return_value = cli_result(
        {"threadId": THREAD, "projectId": PROJECT, "runId": RUN}
    )
    message = 'Line one: Grüße & %PATH% | "quoted"\nSecond line'
    project = str(tmp_path / "Repo & work %PATH%")
    result = adapter.start(
        ThreadStartRequest(
            project=project,
            selection=selection,
            message=message,
            worktree="refs/heads/main",
            branch="orchestration/test",
        )
    )

    assert result.state == "submitted"
    assert result.thread.thread_id == THREAD
    assert result.thread.project_id == PROJECT
    assert result.thread.run_id == RUN
    args, kwargs = run.call_args
    assert args[0] == [
        str(executable),
        "thread",
        "start",
        "--json",
        f"--base-dir={tmp_path / 'T3 state'}",
        "--provider=test-instance",
        "--model=test-model",
        '--title=Line one: Grüße & %PATH% | "quoted"',
        "--option=reasoningEffort=high",
        "--option=testFlag=false",
        "--worktree=refs/heads/main",
        "--branch=orchestration/test",
        "--",
        project,
        "-",
    ]
    assert kwargs["input"] == message.encode("utf-8")
    assert kwargs["timeout"] == 17
    assert kwargs["shell"] is False
    assert kwargs["env"]["T3CODE_TELEMETRY_ENABLED"] == "false"
    assert kwargs["env"]["T3CODE_OTEL_SDK_DISABLED"] == "true"
    assert kwargs["env"]["LANGSMITH_TRACING"] == "false"


def test_send_wait_returns_structured_output(cli, tmp_path):
    adapter, run, _ = cli
    schema_file = tmp_path / "output schema.json"
    schema_file.write_text('{"type":"object"}', encoding="utf-8")
    run.return_value = cli_result(finished(reply="Done", output={"verified": True}))
    result = adapter.send(
        THREAD,
        AgentExecutionRequest(
            message="Verify", wait=True, output_schema_path=schema_file
        ),
    )
    assert result.state == result.status == "completed"
    assert result.output == {"verified": True}
    assert result.reply == "Done"
    assert result.thread.run_id == RUN
    assert run.call_args.args[0][-5:] == [
        f"--output-schema={schema_file}",
        "--wait",
        "--",
        THREAD,
        "-",
    ]


@pytest.mark.parametrize("output_present", [False, True])
def test_structured_null_is_distinguished_from_missing_output(
    cli, tmp_path, output_present
):
    adapter, run, _ = cli
    fields = {"output": None} if output_present else {}
    run.return_value = cli_result(finished(**fields))
    result = adapter.send(
        THREAD,
        AgentExecutionRequest(
            message="Verify", wait=True, output_schema_path=tmp_path / "schema.json"
        ),
    )
    assert result.state == ("completed" if output_present else "error")
    assert ("output" in result.model_fields_set) == output_present
    if not output_present:
        assert result.error.kind == "missing_output"
        assert result.status == "completed"
        assert result.thread.thread_id == THREAD


def test_send_receipts_for_queued_message_and_answer(cli):
    adapter, run, _ = cli
    run.side_effect = [
        cli_result(
            {"threadId": THREAD, "runId": RUN, "status": "queued", "delivery": "queued"}
        ),
        cli_result(
            {"threadId": THREAD, "requestId": "test-request", "delivery": "answered"}
        ),
    ]
    request = AgentExecutionRequest(message="Continue")
    queued = adapter.send(THREAD, request)
    answered = adapter.send(THREAD, request)
    assert queued.state == answered.state == "submitted"
    assert queued.status == queued.delivery == "queued"
    assert queued.thread.run_id == RUN
    assert answered.delivery == "answered"
    assert answered.request_id == "test-request"


def test_read_thread_state_configuration_and_list(cli):
    adapter, run, _ = cli
    summary = {
        "threadId": THREAD,
        "projectId": PROJECT,
        "title": "Test",
        "status": "waiting",
        "latestRunId": RUN,
        "providerInstanceId": "test-instance",
        "model": "test-model",
    }
    run.side_effect = [
        cli_result(
            {
                "thread": {
                    **summary,
                    "pendingRequestCount": 1,
                    "activeRunId": RUN,
                    "branch": "test",
                    "worktreePath": "worktrees/test",
                },
                "messages": [{"role": "assistant", "runId": RUN, "text": "Continue?"}],
                "error": None,
            }
        ),
        cli_result(
            {
                "instanceId": "test-instance",
                "model": "test-model",
                "options": [{"id": "reasoningEffort", "value": "high"}],
            }
        ),
        cli_result(
            [
                {**summary, "waitingForInput": True},
                {**summary, "threadId": "another-thread"},
            ]
        ),
    ]
    details = adapter.show(THREAD, messages=2)
    config = adapter.configuration(THREAD)
    threads = adapter.list_threads(PROJECT)
    assert details.thread.needs_human
    assert details.thread.latest_run_id == details.thread.active_run_id == RUN
    assert details.thread.branch == "test"
    assert details.thread.worktree_path == "worktrees/test"
    assert details.messages[0].text == "Continue?"
    assert config.provider_instance_id == "test-instance"
    assert config.options[0].value == "high"
    assert [thread.needs_human for thread in threads] == [True, False]
    assert [call.args[0][-1] for call in run.call_args_list] == [
        THREAD,
        THREAD,
        "--project=test-project",
    ]
    assert "--messages=2" in run.call_args_list[0].args[0]
    assert all(
        call.kwargs["stdin"] == subprocess.DEVNULL for call in run.call_args_list
    )


def test_wait_detects_terminal_failure_and_human_input(cli):
    adapter, run, _ = cli
    run.side_effect = [
        cli_result(finished("failed", error="Provider rejected the turn"), 1),
        cli_result(finished("waiting"), 2),
        subprocess.CompletedProcess(
            [],
            1,
            b"",
            f"Thread {THREAD} is waiting on 2 questions. Answer them in T3 Code.\r\n".encode(),
        ),
    ]
    request = AgentExecutionRequest(message="Continue", wait=True)
    failure = adapter.send(THREAD, request)
    waiting = adapter.send(THREAD, request)
    multiple_questions = adapter.send(THREAD, request)
    assert failure.state == failure.status == "failed"
    assert failure.error.kind == "agent_run_failed"
    assert failure.error.detail == "Provider rejected the turn"
    assert waiting.state == multiple_questions.state == "needs_input"
    assert waiting.thread.run_id == RUN
    assert multiple_questions.thread.thread_id == THREAD


@pytest.mark.parametrize("exit_code, kind", [(0, "invalid_json"), (1, "nonzero_exit")])
def test_invalid_cli_output_after_send_is_ambiguous(cli, exit_code, kind):
    adapter, run, _ = cli
    run.return_value = subprocess.CompletedProcess(
        [], exit_code, b"not json", b"diagnostic"
    )
    result = adapter.send(THREAD, AgentExecutionRequest(message="Continue", wait=True))
    assert result.state == "ambiguous"
    assert result.error.kind == kind
    assert result.error.exit_code == exit_code
    assert result.thread.thread_id == THREAD
    run.assert_called_once()


def test_unexpected_wait_status_and_mismatched_thread_are_ambiguous(cli):
    adapter, run, _ = cli
    run.side_effect = [
        cli_result(finished("running")),
        cli_result(finished(threadId="other-thread")),
    ]
    request = AgentExecutionRequest(message="Continue", wait=True)
    unknown, mismatch = adapter.send(THREAD, request), adapter.send(THREAD, request)
    assert unknown.state == mismatch.state == "ambiguous"
    assert mismatch.thread.thread_id == THREAD
    assert mismatch.thread.run_id is None
    assert unknown.thread.run_id == RUN


@pytest.mark.parametrize(
    "stdout, thread_id, run_id",
    [
        (None, None, None),
        (b'{"threadId":', None, None),
        (b'{"threadId":"test-thread","runId":', THREAD, None),
        (b'{"threadId":"test-thread","runId":"test-run"}', THREAD, RUN),
    ],
)
def test_timed_out_start_never_resubmits_and_keeps_reported_id(
    cli, selection, stdout, thread_id, run_id
):
    adapter, run, _ = cli
    run.side_effect = subprocess.TimeoutExpired("t3", 17, output=stdout)
    result = adapter.start(
        ThreadStartRequest(
            project=PROJECT, selection=selection, message="Task", wait=True
        )
    )
    assert result.state == "ambiguous"
    assert result.error.kind == "timeout"
    if thread_id is not None:
        assert result.thread.thread_id == thread_id
        assert result.thread.run_id == run_id
    else:
        assert result.thread is None
    run.assert_called_once()


def test_timed_out_send_preserves_thread_and_read_timeout_is_an_error(cli):
    adapter, run, _ = cli
    run.side_effect = subprocess.TimeoutExpired("t3", 17)
    result = adapter.send(THREAD, AgentExecutionRequest(message="Task"))
    assert result.state == "ambiguous"
    assert result.thread.thread_id == THREAD
    run.assert_called_once()
    with pytest.raises(AdapterError) as error:
        adapter.show(THREAD)
    assert error.value.error.kind == "timeout"


@pytest.mark.parametrize("found", [False, True])
def test_missing_executable_is_a_pre_submission_error(cli, monkeypatch, found):
    adapter, run, _ = cli
    if found:
        run.side_effect = FileNotFoundError
    else:
        monkeypatch.setattr(t3.shutil, "which", Mock(return_value=None))
    result = adapter.send(THREAD, AgentExecutionRequest(message="Task"))
    assert result.state == "error"
    assert result.error.kind == "missing_executable"
    assert result.thread.thread_id == THREAD
    assert run.call_count == int(found)


@pytest.mark.parametrize(
    "stdout, exit_code, kind",
    [
        (b"non-json", 0, "invalid_json"),
        (b"{}", 0, "invalid_response"),
        (b"[]", 1, "nonzero_exit"),
    ],
)
def test_invalid_reads_raise_typed_errors(cli, stdout, exit_code, kind):
    adapter, run, _ = cli
    run.return_value = subprocess.CompletedProcess([], exit_code, stdout, b"")
    with pytest.raises(AdapterError) as error:
        adapter.list_threads(PROJECT)
    assert error.value.error.kind == kind


@pytest.mark.parametrize(
    "diagnostic, expected",
    [
        (b"SecretStoreSecureError; EPERM: path=PRIVATE", "denied access"),
        (b"No T3 Code project matches 'PRIVATE'", "not registered"),
        (b"connect ECONNREFUSED PRIVATE", "could not reach"),
        (b"403 Forbidden PRIVATE", "rejected"),
    ],
)
def test_read_errors_classify_host_failures_without_raw_stderr(
    cli, diagnostic, expected
):
    adapter, run, _ = cli
    run.return_value = subprocess.CompletedProcess([], 1, b"", diagnostic)
    with pytest.raises(AdapterError) as error:
        adapter.list_threads(PROJECT)
    detail = error.value.error
    assert detail.exit_code == 1 and detail.kind == "nonzero_exit"
    assert expected in detail.detail and "PRIVATE" not in detail.detail


def test_windows_desktop_shim_runs_electron_directly(cli, monkeypatch, tmp_path):
    adapter, run, _ = cli
    shim = tmp_path / "t3.cmd"
    electron = tmp_path / "T3 Code (Beta).exe"
    script = tmp_path / "resources" / "server.asar" / "bin.mjs"
    home = tmp_path / "default home"
    shim.write_text(
        "@echo off\nrem Written by T3 Code: runs the desktop app's bundled t3 CLI.\n"
        f'if not defined T3CODE_HOME set "T3CODE_HOME={home}"\n'
        f'"{electron}" "{script}" %*\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(t3.shutil, "which", Mock(return_value=str(shim)))
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    run.return_value = cli_result([])
    assert adapter.list_threads() == []
    command = run.call_args.args[0]
    assert command[:4] == [str(electron), str(script), "thread", "list"]
    assert run.call_args.kwargs["env"]["ELECTRON_RUN_AS_NODE"] == "1"
    assert Path(run.call_args.kwargs["env"]["T3CODE_HOME"]) == home
    assert run.call_args.kwargs["shell"] is False
