"""Local execution through T3 Code MCP and the installed thread CLI."""

import json
import re
import shutil
import subprocess
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import Field, JsonValue, TypeAdapter, ValidationError

from strategist.adapters import t3_mcp
from strategist.adapters._environment import subprocess_environment
from strategist.adapters.t3_catalog import ThreadDiscovery, ThreadObservation
from strategist.redaction import sanitize
from strategist.schemas import (
    AdapterError,
    AgentExecutionRequest,
    AgentResponse,
    Delivery,
    ExecutionResult,
    NonEmpty,
    ProcessError,
    ProviderSelection,
    RunStatus,
    ThreadDetails,
    ThreadIdentity,
    ThreadStartRequest,
    ThreadStatus,
)

_DESKTOP_SHIM = "rem Written by T3 Code: runs the desktop app's bundled t3 CLI."
_DESKTOP_COMMAND = re.compile(
    r'^"([^"\n]+\.exe)" "([^"\n]+\.mjs)" %\*$', re.MULTILINE | re.IGNORECASE
)
_DESKTOP_HOME = re.compile(
    r'^if not defined T3CODE_HOME set "T3CODE_HOME=([^"\n]+)"$', re.MULTILINE
)
_RECEIPT_THREAD_ID = re.compile(rb'^\s*\{\s*"threadId"\s*:\s*("(?:[^"\\]|\\.)*")')
_TERMINAL_ERRORS = {"failed", "cancelled", "interrupted", "rolled_back"}
_SCHEMA_REJECTION = b"The output schema is not a usable JSON Schema."


def t3_output_schema(schema: dict) -> dict:
    """T3 0.1.16 disallows regex checks. Keep them in local result validation."""

    def visit(node):
        if isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, dict):
            node.pop("pattern", None)
            # Only descend through schema keywords. Names and literal data
            # (including defaults, examples and const) can contain 'pattern'.
            for key in (
                "properties",
                "patternProperties",
                "$defs",
                "definitions",
                "dependentSchemas",
                "dependencies",
            ):
                for child in node.get(key, {}).values():
                    visit(child)
            for key in (
                "items",
                "prefixItems",
                "additionalItems",
                "contains",
                "additionalProperties",
                "unevaluatedProperties",
                "unevaluatedItems",
                "propertyNames",
                "contentSchema",
                "allOf",
                "anyOf",
                "oneOf",
                "not",
                "if",
                "then",
                "else",
            ):
                visit(node.get(key))

    compatible = deepcopy(schema)
    visit(compatible)
    return compatible


def _diagnostic(raw: bytes) -> str:
    """Persist only known diagnostic categories, never arbitrary CLI text."""
    sample = raw[:2048]
    for marker, message in (
        (_SCHEMA_REJECTION, "T3 reported an unusable output schema."),
        (b"SecretStoreSecureError", "T3 could not access its secrets directory."),
        (b"No T3 Code project matches", "T3 could not resolve the project."),
        (b"401 Unauthorized", "T3 authentication failed."),
        (b"403 Forbidden", "T3 denied access."),
        (b"ECONNREFUSED", "T3 connection refused."),
        (b"ETIMEDOUT", "T3 connection timed out."),
        (b"Provider rejected the turn", "Provider rejected the turn"),
    ):
        if marker in sample:
            break
    else:
        message = "Unrecognized T3 diagnostic withheld."
    return message + (" [truncated]" if len(raw) > len(sample) else "")


class _StartReceipt(ThreadIdentity):
    project_id: NonEmpty = Field(alias="projectId")
    run_id: NonEmpty | None = Field(alias="runId")


class _SendReceipt(ThreadIdentity):
    status: RunStatus
    run_id: NonEmpty = Field(alias="runId")
    delivery: Delivery


class _AnsweredReceipt(ThreadIdentity):
    request_id: NonEmpty = Field(alias="requestId")


class _WaitedRun(ThreadIdentity):
    run_id: NonEmpty = Field(alias="runId")
    status: RunStatus
    reply: str | None
    error: str | None
    output: JsonValue = None


def _identity(receipt: ThreadIdentity) -> ThreadIdentity:
    return ThreadIdentity(
        thread_id=receipt.thread_id,
        project_id=receipt.project_id,
        run_id=receipt.run_id,
    )


def _recover_identity(
    document: object, known_thread: ThreadIdentity | None
) -> ThreadIdentity | None:
    if not isinstance(document, dict):
        return known_thread
    thread_id = document.get("threadId")
    if not isinstance(thread_id, str) or not thread_id:
        return known_thread
    if known_thread is not None and thread_id != known_thread.thread_id:
        return known_thread
    project_id, run_id = document.get("projectId"), document.get("runId")
    return ThreadIdentity(
        thread_id=thread_id,
        project_id=project_id if isinstance(project_id, str) and project_id else None,
        run_id=run_id if isinstance(run_id, str) and run_id else None,
    )


def _read_receipt(stdout: bytes) -> tuple[object, bool]:
    try:
        return json.loads(stdout), True
    except ValueError:
        # T3 prints threadId first. A truncated receipt can still identify the thread.
        match = _RECEIPT_THREAD_ID.match(stdout)
        if match is not None:
            try:
                return {"threadId": json.loads(match[1])}, False
            except ValueError:
                pass
        return None, False


class ManagedLaunch(ThreadStartRequest):
    project_id: NonEmpty
    runtime_mode: Literal["auto", "full-access"]
    title: NonEmpty
    output_schema_path: Path


def _matching_options(chosen: dict, selection: ProviderSelection) -> bool:
    if "options" not in chosen:
        return True
    options = chosen["options"]
    if isinstance(options, list):
        try:
            parsed = ProviderSelection.model_validate(chosen)
        except ValidationError:
            return False
        options = {o.id: o.value for o in parsed.options}
    return (
        isinstance(options, dict)
        and all(type(value) in (str, bool) for value in options.values())
        and options == {o.id: o.value for o in selection.options}
    )


def _launch(request: ManagedLaunch) -> ExecutionResult:
    try:
        data = t3_mcp.launch(
            project=request.project_id,
            runtime=request.runtime_mode,
            selection=request.selection,
            title=request.title,
            message=request.message,
            schema=json.loads(request.output_schema_path.read_text(encoding="utf-8")),
        )
        receipt = _StartReceipt.model_validate(data)
        chosen = data.get("modelSelection")
        if (
            receipt.project_id != request.project_id
            or not receipt.run_id
            or not isinstance(chosen, dict)
            or chosen.get("instanceId") != request.selection.provider_instance_id
            or chosen.get("model") != request.selection.model
        ):
            raise ValueError
        if not _matching_options(chosen, request.selection):
            return ExecutionResult(
                state="ambiguous",
                thread=_identity(receipt),
                error=ProcessError(
                    kind="selection_mismatch",
                    detail="T3 returned different model options. Check the original thread manually. No task was resubmitted.",
                ),
            )
        status = data.get("status")
        return ExecutionResult(
            state="failed" if status in _TERMINAL_ERRORS else "submitted",
            thread=_identity(receipt),
            status=status,
        )
    except t3_mcp.CatalogError as exc:
        detail = str(exc)
    except (TypeError, ValueError, OSError):
        detail = "Invalid T3 launch receipt."
    return ExecutionResult(
        state="ambiguous", error=ProcessError(kind="invalid_response", detail=detail)
    )


class T3Adapter:
    def __init__(
        self,
        *,
        executable: str | Path = "t3",
        base_dir: Path | None = None,
        timeout: float = 120,
    ) -> None:
        self.executable = str(executable)
        self.base_dir = base_dir.resolve() if base_dir is not None else None
        self.timeout = timeout

    def start(self, request: ThreadStartRequest) -> ExecutionResult:
        """Start a visible T3 thread. By default, return the receipt before the run ends."""
        if isinstance(request, ManagedLaunch):
            return _launch(request)
        selection = request.selection
        # An explicit title prevents T3 from inferring that it should generate one.
        title = request.title or request.message.strip().splitlines()[0].strip()[:80]
        flags = [
            f"--provider={selection.provider_instance_id}",
            f"--model={selection.model}",
            f"--title={title}",
        ]
        for option in selection.options:
            value = option.value
            if isinstance(value, bool):
                value = "true" if value else "false"
            elif (
                value != value.strip()
                or value in ("", "true", "false")
                or "\0" in value
            ):
                raise ValueError(
                    f"T3 cannot pass {option.id!r} with that string value exactly."
                )
            flags.append(f"--option={option.id}={value}")
        if request.worktree is not None:
            flags.append(f"--worktree={request.worktree}")
        if request.branch is not None:
            flags.append(f"--branch={request.branch}")
        return self._submit("start", request, flags, request.project)

    def send(self, thread_id: str, request: AgentExecutionRequest) -> ExecutionResult:
        """Send a message, or answer a pending question as defined by T3."""
        known_thread = ThreadIdentity(thread_id=thread_id)
        return self._submit("send", request, [], thread_id, known_thread)

    def show(self, thread_id: str, *, messages: int = 10) -> ThreadDetails:
        if messages < 0:
            raise ValueError("The message count cannot be negative.")
        details = self._read(
            ["show", f"--messages={messages}", "--", thread_id],
            TypeAdapter(ThreadDetails),
        )
        if details.thread.thread_id != thread_id:
            raise AdapterError(
                ProcessError(
                    kind="invalid_response", detail="T3 returned a different thread ID."
                )
            )
        return details

    def read_run_output(self, thread_id: str, run_id: str) -> JsonValue:
        """Read only the completed original run. Never follow a continuation."""
        try:
            data = t3_mcp.read_run_output(thread_id, run_id)
        except t3_mcp.CatalogError as exc:
            kind = "invalid_response"
            if isinstance(exc, t3_mcp.AuthorizationError):
                kind = "authorization"
            elif isinstance(exc, t3_mcp.ThreadNotFound):
                kind = "thread_not_found"
            elif isinstance(exc, t3_mcp.ReadTimeout):
                kind = "timeout"
            raise AdapterError(ProcessError(kind=kind, detail=str(exc))) from None

        alternate = data.get("resultRun")
        if (
            data.get("threadId") != thread_id
            or data.get("runId") != run_id
            or (
                "resultRun" in data
                and (
                    not isinstance(alternate, dict)
                    or alternate.get("runId") != run_id
                    or alternate.get("status") != "completed"
                    or alternate.get("threadId", thread_id) != thread_id
                )
            )
        ):
            raise AdapterError(
                ProcessError(
                    kind="invalid_response",
                    detail="T3 did not identify the original thread and run uniquely.",
                )
            )
        if data.get("timedOut") is True:
            raise AdapterError(
                ProcessError(
                    kind="timeout",
                    detail="Timed out waiting for the original T3 output.",
                )
            )
        if data.get("timedOut") is not False or data.get("status") != "completed":
            raise AdapterError(
                ProcessError(
                    kind="invalid_response",
                    detail="T3 did not confirm completion of the original run.",
                )
            )
        if "output" not in data:
            raise AdapterError(
                ProcessError(
                    kind="missing_output",
                    detail="T3 has not returned the original structured job result.",
                )
            )
        return data["output"]

    def read_run_assistant_message(
        self,
        thread_id: str,
        run_id: str,
        *,
        max_chars: int = 200_000,
        max_pages: int = 10,
        max_chunks: int = 16,
        max_chars_per_item: int = 20_000,
    ) -> AgentResponse:
        """Retrieve the final completed assistant message for exactly one run."""

        def _now() -> str:
            return datetime.now(UTC).isoformat()

        def _result(status, reason=None, **extra) -> AgentResponse:
            return AgentResponse(
                status=status,
                thread_id=thread_id,
                run_id=run_id,
                captured_at=_now(),
                reason=reason,
                **extra,
            )

        def _valid_int(value: object) -> bool:
            return type(value) is int and value >= 0

        try:
            collected: dict[str, tuple[int, dict]] = {}
            before_position: int | None = None
            seen_before: set[int] = set()
            prev_before: int | None = None
            found_any = False

            for page_index in range(max_pages):
                data = t3_mcp.read_thread_messages(
                    thread_id,
                    before_position=before_position,
                    limit=20,
                    max_chars_per_item=min(max_chars_per_item, max_chars),
                )
                thread = data.get("thread")
                items = data.get("items")
                if (
                    not isinstance(thread, dict)
                    or thread.get("threadId") != thread_id
                    or not isinstance(items, list)
                ):
                    return _result(
                        "error",
                        "T3 did not confirm the original thread identity when reading messages.",
                    )
                if page_index == 0:
                    active = thread.get("activeRunId")
                    latest = thread.get("latestRunId")
                    if active == run_id or (
                        latest == run_id and thread.get("status") != "completed"
                    ):
                        return _result(
                            "incomplete",
                            "The original T3 run is not yet confirmed completed.",
                        )
                    recent = data.get("recentRuns")
                    if isinstance(recent, list):
                        for entry in recent:
                            if (
                                isinstance(entry, dict)
                                and entry.get("runId") == run_id
                                and entry.get("status") != "completed"
                            ):
                                return _result(
                                    "incomplete",
                                    "The original T3 run has not completed.",
                                )

                page_has_match = False
                for idx, item in enumerate(items):
                    if not isinstance(item, dict):
                        continue
                    if (
                        item.get("type") == "assistant_message"
                        and item.get("runId") == run_id
                        and item.get("status") == "completed"
                        and isinstance(item.get("text"), str)
                    ):
                        item_id = item.get("itemId")
                        position = item.get("position")
                        key = (
                            item_id
                            if isinstance(item_id, str) and item_id
                            else f"pos:{page_index}:{idx}"
                        )
                        order = position if _valid_int(position) else idx
                        collected.setdefault(key, (order, item))
                        page_has_match = True
                        found_any = True

                if found_any and not page_has_match:
                    break
                if not data.get("hasMore"):
                    break
                earlier = data.get("earlierPosition")
                if not _valid_int(earlier) or earlier in seen_before:
                    return _result(
                        "incomplete",
                        "T3 returned malformed or repeating message pagination.",
                    )
                if prev_before is not None and earlier >= prev_before:
                    return _result(
                        "incomplete",
                        "T3 pagination did not move backward cleanly.",
                    )
                seen_before.add(earlier)
                prev_before = earlier
                before_position = earlier
            else:
                if not found_any:
                    return _result(
                        "incomplete",
                        f"Reached the {max_pages}-page retrieval limit before finding this run's response.",
                    )

            ordered = sorted(collected.items(), key=lambda pair: (pair[1][0], pair[0]))
            nonempty = [
                (key, item)
                for key, (_, item) in ordered
                if item.get("text", "").strip()
            ]
            if not nonempty:
                return _result(
                    "missing",
                    "No completed assistant message was found for this run.",
                )

            item_key, target = nonempty[-1]
            item_id = (
                target.get("itemId")
                if isinstance(target.get("itemId"), str) and target.get("itemId")
                else None
            )
            raw_text = target["text"]
            parts = [raw_text]
            total_len = len(raw_text)
            truncated = bool(target.get("textTruncated"))
            next_offset = target.get("nextTextOffset")
            chunk_reason = None

            if total_len > max_chars:
                parts = [raw_text[:max_chars]]
                total_len = max_chars
                truncated = True
                chunk_reason = (
                    f"Response exceeded the {max_chars}-character retrieval bound."
                )
            elif truncated:
                if not item_id:
                    return _result(
                        "incomplete",
                        "T3 truncated the assistant message without an item ID for reassembly.",
                        text=sanitize("".join(parts)),
                        char_count=total_len,
                        truncated=True,
                        message_count=len(nonempty),
                    )
                prev_offset = 0
                for _ in range(max_chunks):
                    if not truncated:
                        break
                    if not _valid_int(next_offset) or next_offset <= prev_offset:
                        return _result(
                            "incomplete",
                            "T3 returned a malformed or repeating text offset.",
                            item_id=item_id,
                            text=sanitize("".join(parts)),
                            char_count=total_len,
                            truncated=True,
                            message_count=len(nonempty),
                        )
                    remaining = max_chars - total_len
                    if remaining <= 0:
                        chunk_reason = f"Response exceeded the {max_chars}-character retrieval bound."
                        break
                    chunk_data = t3_mcp.read_thread_messages(
                        thread_id,
                        item_id=item_id,
                        text_offset=next_offset,
                        max_chars_per_item=min(max_chars_per_item, remaining),
                    )
                    chunk_thread = chunk_data.get("thread")
                    chunk_items = chunk_data.get("items")
                    if (
                        not isinstance(chunk_thread, dict)
                        or chunk_thread.get("threadId") != thread_id
                        or not isinstance(chunk_items, list)
                    ):
                        return _result(
                            "incomplete",
                            "T3 did not confirm thread identity while reading message chunks.",
                            item_id=item_id,
                            text=sanitize("".join(parts)),
                            char_count=total_len,
                            truncated=True,
                            message_count=len(nonempty),
                        )
                    match = next(
                        (
                            c
                            for c in chunk_items
                            if isinstance(c, dict)
                            and c.get("itemId") == item_id
                            and c.get("runId") == run_id
                            and c.get("type") == "assistant_message"
                            and c.get("status") == "completed"
                            and isinstance(c.get("text"), str)
                        ),
                        None,
                    )
                    if match is None:
                        return _result(
                            "incomplete",
                            "T3 did not return the requested continuation chunk for this run.",
                            item_id=item_id,
                            text=sanitize("".join(parts)),
                            char_count=total_len,
                            truncated=True,
                            message_count=len(nonempty),
                        )
                    chunk_text = match["text"]
                    if not chunk_text:
                        return _result(
                            "incomplete",
                            "T3 returned an empty continuation chunk before completion.",
                            item_id=item_id,
                            text=sanitize("".join(parts)),
                            char_count=total_len,
                            truncated=True,
                            message_count=len(nonempty),
                        )
                    if total_len + len(chunk_text) > max_chars:
                        parts.append(chunk_text[: max_chars - total_len])
                        total_len = max_chars
                        truncated = True
                        chunk_reason = f"Response exceeded the {max_chars}-character retrieval bound."
                        break
                    parts.append(chunk_text)
                    total_len += len(chunk_text)
                    prev_offset = next_offset
                    truncated = bool(match.get("textTruncated"))
                    next_offset = match.get("nextTextOffset")
                else:
                    if truncated:
                        chunk_reason = (
                            f"Response exceeded the {max_chunks}-chunk retrieval bound."
                        )

            cleaned = sanitize("".join(parts))
            return _result(
                "truncated" if truncated else "available",
                chunk_reason if truncated else None,
                item_id=item_id
                or (item_key if not item_key.startswith("pos:") else None),
                text=cleaned,
                char_count=len(cleaned),
                truncated=truncated,
                message_count=len(nonempty),
            )
        except t3_mcp.ThreadNotFound:
            return _result("unavailable", "T3 thread unavailable or deleted.")
        except t3_mcp.AuthorizationError:
            return _result(
                "unavailable",
                "T3 read-only access was denied. Check strat models refresh --login.",
            )
        except t3_mcp.ReadTimeout:
            return _result("unavailable", "Timed out reading the original T3 response.")
        except t3_mcp.CatalogError as exc:
            return _result("error", str(exc))
        except (TypeError, KeyError, ValueError, AttributeError):
            return _result("error", "T3 returned an invalid message response.")

    def configuration(self, thread_id: str) -> ProviderSelection:
        """Read the selected model and its options through read-only 'configure'."""
        return self._read(
            ["configure", "--", thread_id], TypeAdapter(ProviderSelection)
        )

    def list_threads(self, project: str = ".") -> list[ThreadStatus]:
        return self._read(
            ["list", f"--project={project}"], TypeAdapter(list[ThreadStatus])
        )

    def discover_models(
        self, project: str = ".", *, limit: int = 20
    ) -> ThreadDiscovery:
        """Observe recent configured models. Thread options are individual selections."""
        try:
            threads = self.list_threads(project)
        except AdapterError as exc:
            return ThreadDiscovery(error=exc.error)

        observations = []
        seen = set()
        for thread in threads:
            key = (thread.provider_instance_id, thread.model)
            if key in seen:
                continue
            if len(observations) >= limit:
                break
            seen.add(key)
            item = ThreadObservation(
                thread_id=thread.thread_id,
                provider_instance_id=thread.provider_instance_id,
                model=thread.model,
            )
            try:
                item.configuration = self.configuration(thread.thread_id)
            except AdapterError as exc:
                item.error = exc.error
            observations.append(item)
        return ThreadDiscovery(observations=observations)

    def _launcher(self, environment: dict[str, str]) -> list[str]:
        executable = shutil.which(self.executable)
        if executable is None:
            raise AdapterError(
                ProcessError(
                    kind="missing_executable", detail="The T3 CLI could not be found."
                )
            )
        launcher = Path(executable).absolute()
        if launcher.suffix.lower() not in (".cmd", ".bat"):
            return [str(launcher)]

        # Launch Electron directly for the generated Windows shim. This keeps arguments
        # out of cmd.exe and makes the subprocess timeout apply to the CLI process itself.
        try:
            shim = launcher.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            shim = ""
        command = _DESKTOP_COMMAND.search(shim)
        home = _DESKTOP_HOME.search(shim)
        if _DESKTOP_SHIM not in shim.splitlines() or command is None or home is None:
            raise AdapterError(
                ProcessError(
                    kind="spawn_failed", detail="Unsupported T3 Windows batch launcher."
                )
            )
        if not environment.get("T3CODE_HOME"):
            environment["T3CODE_HOME"] = home[1]
        environment.update(
            ELECTRON_RUN_AS_NODE="1",
            T3CODE_CLI_PATH=str(launcher),
            T3CODE_DESKTOP_CLI_LAUNCHER="1",
        )
        return [command[1], command[2]]

    def _run(
        self, arguments: list[str], message: str | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        environment = subprocess_environment()
        command = [*self._launcher(environment), "thread", arguments[0], "--json"]
        if self.base_dir is not None:
            command.append(f"--base-dir={self.base_dir}")
        command.extend(arguments[1:])
        try:
            return subprocess.run(
                command,
                check=False,
                input=message.encode("utf-8") if message is not None else None,
                stdin=subprocess.DEVNULL if message is None else None,
                capture_output=True,
                timeout=self.timeout,
                env=environment,
                shell=False,
            )
        except FileNotFoundError:
            raise AdapterError(
                ProcessError(
                    kind="missing_executable", detail="The T3 executable is missing."
                )
            ) from None
        except OSError as exc:
            raise AdapterError(
                ProcessError(
                    kind="spawn_failed",
                    detail="Local permission denied starting the T3 CLI."
                    if isinstance(exc, PermissionError)
                    else "Could not start the T3 CLI.",
                )
            ) from None

    def _read[T](self, arguments: list[str], adapter: TypeAdapter[T]) -> T:
        try:
            result = self._run(arguments)
        except subprocess.TimeoutExpired:
            raise AdapterError(
                ProcessError(kind="timeout", detail="The T3 read timed out.")
            ) from None
        if result.returncode != 0:
            detail = "The T3 read failed."
            if (
                b"is no longer available. Thread ids belong to one environment"
                in result.stderr
            ):
                raise AdapterError(
                    ProcessError(
                        kind="thread_not_found",
                        detail="T3 thread unavailable or deleted.",
                        exit_code=result.returncode,
                    )
                )
            if b"SecretStoreSecureError" in result.stderr:
                detail = (
                    "T3 was denied access to its host data directory during startup. "
                    "Check from normal PowerShell outside the agent sandbox."
                    if re.search(
                        rb"EPERM|EACCES|access is denied", result.stderr, re.IGNORECASE
                    )
                    else "T3 could not initialize its secrets directory."
                )
            elif b"No T3 Code project matches" in result.stderr:
                detail = "The target is not registered in the running T3 Code instance. Add the exact target root in T3 and check strat doctor --project PATH."
            elif re.search(
                rb"EPERM|EACCES|access is denied", result.stderr, re.IGNORECASE
            ):
                detail = "T3 was denied access locally. Check host file permissions from normal PowerShell."
            elif re.search(rb"ECONNREFUSED|ETIMEDOUT", result.stderr):
                detail = "The T3 CLI could not reach the running T3 Code instance. Check that the local T3 service is running."
            elif re.search(
                rb"\b401 Unauthorized\b|\b403 Forbidden\b", result.stderr, re.IGNORECASE
            ):
                detail = "The running T3 Code instance rejected the CLI connection. Check CLI authentication."
            raise AdapterError(
                ProcessError(
                    kind="nonzero_exit",
                    detail=detail,
                    exit_code=result.returncode,
                )
            )
        try:
            return adapter.validate_python(json.loads(result.stdout))
        except ValueError as exc:
            kind = (
                "invalid_response"
                if isinstance(exc, ValidationError)
                else "invalid_json"
            )
            raise AdapterError(
                ProcessError(
                    kind=kind, detail="T3 did not return the expected JSON response."
                )
            ) from None

    def _submit(
        self,
        operation: str,
        request: AgentExecutionRequest,
        flags: list[str],
        target: str,
        known_thread: ThreadIdentity | None = None,
    ) -> ExecutionResult:
        if request.output_schema_path is not None:
            flags.append(f"--output-schema={request.output_schema_path.resolve()}")
        if request.wait:
            flags.append("--wait")
        try:
            result = self._run([operation, *flags, "--", target, "-"], request.message)
        except AdapterError as exc:
            return ExecutionResult(state="error", thread=known_thread, error=exc.error)
        except subprocess.TimeoutExpired as exc:
            document, _ = _read_receipt(exc.stdout or b"")
            return ExecutionResult(
                state="ambiguous",
                thread=_recover_identity(document, known_thread),
                error=ProcessError(
                    kind="timeout",
                    detail="The T3 CLI timed out. The run may still be active.",
                ),
            )

        document, valid_json = _read_receipt(result.stdout)
        identity = _recover_identity(document, known_thread)
        if (
            valid_json
            and isinstance(document, dict)
            and (known_thread is None or document.get("threadId") == target)
        ):
            try:
                outcome = _execution_result(
                    operation, request, document, result.returncode
                )
            except ValidationError:
                pass
            else:
                if outcome is not None:
                    return outcome

        if known_thread is not None and result.returncode == 1:
            stderr = result.stderr.decode("utf-8", errors="replace")
            question = rf"Thread {re.escape(target)} is waiting on \d+ questions\. Answer them in T3 Code\."
            if any(re.fullmatch(question, line) for line in stderr.splitlines()):
                return ExecutionResult(state="needs_input", thread=known_thread)

        # T3 validates the schema before creating a thread. Require the exact
        # launch error with no conflicting receipt or other output.
        if (
            operation == "start"
            and request.output_schema_path is not None
            and result.returncode == 1
            and not result.stdout.strip()
            and result.stderr.strip() == _SCHEMA_REJECTION
        ):
            return ExecutionResult(
                state="error",
                error=ProcessError(
                    kind="schema_rejected",
                    detail="T3 rejected the output schema before thread creation. "
                    "The output schema is not a usable JSON Schema.",
                    exit_code=1,
                ),
            )

        detail = "T3 did not confirm the submission or run outcome."
        if result.returncode != 0:
            kind = "nonzero_exit"
            if result.stderr:
                detail += " " + _diagnostic(result.stderr)
        else:
            kind = "invalid_response" if valid_json else "invalid_json"
        return ExecutionResult(
            state="ambiguous",
            thread=identity,
            error=ProcessError(
                kind=kind,
                detail=detail,
                exit_code=result.returncode,
            ),
        )


def _execution_result(
    operation: str, request: AgentExecutionRequest, document: dict, exit_code: int
) -> ExecutionResult | None:
    if request.wait and ("reply" in document or "error" in document):
        run = _WaitedRun.model_validate(document)
        identity = _identity(run)
        if run.status == "waiting" and exit_code == 2:
            return ExecutionResult(
                state="needs_input", thread=identity, status=run.status
            )
        if run.status in _TERMINAL_ERRORS and exit_code == 1:
            return ExecutionResult(
                state="failed",
                thread=identity,
                status=run.status,
                error=ProcessError(
                    kind="agent_run_failed",
                    detail=_diagnostic(run.error.encode("utf-8", errors="replace"))
                    if run.error
                    else f"The T3 run ended with status {run.status}.",
                    exit_code=exit_code,
                ),
            )
        if run.status == "completed" and exit_code == 0:
            if (
                request.output_schema_path is not None
                and "output" not in run.model_fields_set
            ):
                return ExecutionResult(
                    state="error",
                    thread=identity,
                    status=run.status,
                    reply=run.reply,
                    error=ProcessError(
                        kind="missing_output",
                        detail="T3 completed without returning schema output.",
                    ),
                )
            return ExecutionResult(
                state="completed",
                thread=identity,
                status=run.status,
                reply=run.reply,
                **({"output": run.output} if "output" in run.model_fields_set else {}),
            )
        return None

    if exit_code != 0:
        return None
    if operation == "start":
        receipt = _StartReceipt.model_validate(document)
        if not request.wait or receipt.run_id is None:
            return ExecutionResult(state="submitted", thread=_identity(receipt))
    elif document.get("delivery") == "answered":
        answer = _AnsweredReceipt.model_validate(document)
        return ExecutionResult(
            state="submitted",
            thread=_identity(answer),
            delivery="answered",
            request_id=answer.request_id,
        )
    elif not request.wait:
        sent = _SendReceipt.model_validate(document)
        return ExecutionResult(
            state="submitted",
            thread=_identity(sent),
            status=sent.status,
            delivery=sent.delivery,
        )
    return None
