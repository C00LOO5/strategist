"""Read-only native discovery and a fail-closed Codex execution adapter."""

import json
import os
import queue
import shutil
import subprocess
import threading
from pathlib import Path
from time import monotonic

from strategist import __version__
from strategist.adapters._environment import subprocess_environment
from strategist.schemas import (
    AdapterError,
    ExecutionResult,
    ProcessError,
    ThreadIdentity,
    ThreadStartRequest,
)

CODEX_BLOCKER = (
    "Native Codex is blocked pending verification of its effective project and managed tool configuration, "
    "worker process restrictions, and prevention of provider-side model reroutes."
)


def codex_executable() -> str | None:
    direct = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if direct or os.name != "nt":
        return direct
    shim = shutil.which("codex.cmd")
    if shim:
        vendor = Path(shim).parent / "node_modules" / "@openai"
        return next(
            (str(path) for path in sorted(vendor.glob("*/vendor/*/bin/codex.exe"))),
            None,
        ) or next(
            (
                str(path)
                for path in sorted(
                    vendor.glob("codex/node_modules/@openai/*/vendor/*/bin/codex.exe")
                )
            ),
            None,
        )
    return None


def _environment() -> dict[str, str]:
    return {
        key: value
        for key, value in subprocess_environment().items()
        if not key.upper().startswith(("OPENAI_", "AZURE_OPENAI_", "CODEX_"))
        or key.upper() == "CODEX_HOME"
    }


def codex_authentication() -> str:
    executable = codex_executable()
    if not executable:
        return "unavailable"
    try:
        result = subprocess.run(
            [executable, "login", "status"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=8,
            env=_environment(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if (
        result.returncode == 0
        and b"logged in using chatgpt" in (result.stdout + result.stderr).lower()
    ):
        return "chatgpt_sign_in_reported"
    return "unknown"


_AUTH_CONFIG = (
    'forced_login_method="chatgpt"',
    'model_provider="openai"',
    "analytics.enabled=false",
    "feedback.enabled=false",
)
_EXEC_CONFIG = (
    *_AUTH_CONFIG,
    'service_tier="default"',
    "agents.enabled=false",
    "features.shell_tool=false",
    "features.apps=false",
    "features.plugins=false",
    "features.skill_mcp_dependency_install=false",
    "features.fast_mode=false",
    "features.ultrafast_mode=false",
    "mcp_servers={}",
    "sandbox_workspace_write.network_access=false",
    'web_search="disabled"',
    'approval_policy="on-request"',
)


def _overrides(settings: tuple[str, ...]) -> list[str]:
    return [arg for setting in settings for arg in ("-c", setting)]


def _error(kind, detail: str, exit_code: int | None = None) -> ProcessError:
    return ProcessError(kind=kind, detail=detail, exit_code=exit_code)


class CodexAdapter:
    @property
    def blocker(self) -> str:
        return CODEX_BLOCKER

    def __init__(self, *, timeout: float = 120) -> None:
        self.timeout = timeout

    def start(self, request: ThreadStartRequest) -> ExecutionResult:
        if self.blocker:
            return ExecutionResult(
                state="error", error=_error("spawn_failed", self.blocker)
            )
        return self._execute(request)

    def _execute(self, request: ThreadStartRequest) -> ExecutionResult:
        executable = codex_executable()
        if not executable:
            return ExecutionResult(
                state="error",
                error=_error("missing_executable", "Codex executable not found."),
            )
        options = {item.id: item.value for item in request.selection.options}
        effort = options.get("reasoningEffort")
        if (
            request.selection.provider_instance_id != "codex"
            or options.get("serviceTier") != "default"
            or set(options) - {"reasoningEffort", "serviceTier"}
            or not isinstance(effort, str)
            or request.worktree is not None
            or not request.wait
        ):
            return ExecutionResult(
                state="error",
                error=_error(
                    "invalid_response", "Unsupported Codex lane selection or mode."
                ),
            )
        cmd = [
            executable,
            "exec",
            "--ignore-user-config",
            "--strict-config",
            "--json",
            "--color",
            "never",
            "--sandbox",
            "workspace-write",
            "--cd",
            request.project,
            "--model",
            request.selection.model,
            *_overrides(
                (*_EXEC_CONFIG, f"model_reasoning_effort={json.dumps(effort)}")
            ),
        ]
        if request.output_schema_path is not None:
            cmd.extend(("--output-schema", str(request.output_schema_path.resolve())))
        try:
            result = subprocess.run(
                [*cmd, "-"],
                input=request.message.encode("utf-8"),
                capture_output=True,
                timeout=self.timeout,
                env=_environment(),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return parse_receipt(
                exc.output or b"",
                None,
                structured=request.output_schema_path is not None,
            )
        except OSError:
            return ExecutionResult(
                state="error", error=_error("spawn_failed", "Could not start Codex.")
            )
        return parse_receipt(
            result.stdout,
            result.returncode,
            structured=request.output_schema_path is not None,
        )

    def show(self, thread_id: str, *, messages: int = 0):
        raise AdapterError(
            _error(
                "invalid_response",
                "Native Codex terminal run identity cannot yet be verified for reconciliation.",
            )
        )


def parse_receipt(
    stdout: bytes, code: int | None, *, structured: bool
) -> ExecutionResult:
    identity = None
    terminal = None
    message = None
    invalid = False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            invalid = True
            continue
        if not isinstance(event, dict):
            invalid = True
            continue
        kind = event.get("type")
        if (
            kind == "thread.started"
            and isinstance(event.get("thread_id"), str)
            and event["thread_id"]
        ):
            identity = ThreadIdentity(thread_id=event["thread_id"])
        elif kind in ("turn.completed", "turn.failed"):
            terminal = kind
        elif (
            kind == "item.completed"
            and isinstance(event.get("item"), dict)
            and event["item"].get("type") == "agent_message"
        ):
            message = event["item"].get("text")
    if code is None:
        return ExecutionResult(
            state="ambiguous",
            thread=identity,
            error=_error("timeout", "Codex timed out; reconcile before retrying."),
        )
    if terminal == "turn.failed":
        return ExecutionResult(
            state="failed",
            thread=identity,
            status="failed",
            error=_error("agent_run_failed", "Codex reported a failed turn.", code),
        )
    if code != 0 or terminal != "turn.completed" or identity is None or invalid:
        return ExecutionResult(
            state="ambiguous",
            thread=identity,
            error=_error(
                "invalid_response", "Codex did not return a definitive receipt.", code
            ),
        )
    if structured:
        try:
            output = json.loads(message or "")
        except (ValueError, TypeError):
            return ExecutionResult(
                state="error",
                thread=identity,
                status="completed",
                error=_error(
                    "missing_output", "Codex completed without valid structured output."
                ),
            )
        return ExecutionResult(
            state="completed", thread=identity, status="completed", output=output
        )
    return ExecutionResult(
        state="completed", thread=identity, status="completed", reply=message
    )


def discover_codex(timeout: float = 12) -> list[dict]:
    """Use only initialize and paginated model/list on a private stdio app-server."""
    exe = codex_executable()
    if not exe:
        raise AdapterError(_error("missing_executable", "Codex executable not found."))
    try:
        proc = subprocess.Popen(
            [exe, "app-server", "--stdio", *_overrides(_AUTH_CONFIG)],
            env=_environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise AdapterError(
            _error("spawn_failed", "Could not start Codex discovery.")
        ) from None
    lines: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
    assert proc.stdin is not None and proc.stdout is not None
    deadline = monotonic() + timeout

    def read() -> None:
        try:
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    def send(data: dict) -> None:
        proc.stdin.write((json.dumps(data) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def call(id_: int, method: str, params: dict) -> dict:
        send({"id": id_, "method": method, "params": params})
        while True:
            line = lines.get(timeout=max(0, deadline - monotonic()))
            if line is None:
                raise ValueError("closed")
            event = json.loads(line)
            if event.get("id") == id_:
                return event["result"]
            if "id" in event and "method" in event:
                send(
                    {
                        "id": event["id"],
                        "error": {"code": -32601, "message": "Unsupported request"},
                    }
                )

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        call(
            1,
            "initialize",
            {"clientInfo": {"name": "strategist", "version": __version__}},
        )
        send({"method": "initialized"})
        data: list[dict] = []
        cursor = None
        seen = set()
        for id_ in range(2, 102):
            page = call(
                id_,
                "model/list",
                {
                    "limit": 100,
                    "includeHidden": False,
                    "cursor": cursor,
                    "modelProvider": "openai",
                },
            )
            data.extend(page["data"])
            cursor = page["nextCursor"]
            if cursor is None:
                return data
            if cursor in seen:
                break
            seen.add(cursor)
        raise ValueError("pagination did not finish")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, queue.Empty):
        raise AdapterError(
            _error(
                "invalid_response",
                "Codex model discovery did not return a complete catalog.",
            )
        ) from None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3)
        reader.join(timeout=3)
        proc.stdin.close()
        proc.stdout.close()
