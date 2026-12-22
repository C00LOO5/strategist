"""Local T3 OAuth with isolated read, Auto and opt-in Go launch grants."""

import base64
import hashlib
import json
import os
import secrets
import subprocess
import sys
import webbrowser
from collections.abc import Callable
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit

from strategist import __version__
from strategist.adapters._environment import subprocess_environment
from strategist.configuration import atomic_text
from strategist.paths import STATE_DIR
from strategist.schemas import ProviderSelection

_SCOPE = "orchestration:read"
_LOGIN = "Authorize read-only T3 access with strat models refresh --login."


class CatalogError(Exception):
    """A safe, user-facing catalog failure without OAuth or response data."""


class AuthorizationError(CatalogError):
    """The read-only grant is unavailable or insufficient."""


class _Unauthorized(AuthorizationError):
    """The MCP server rejected the supplied bearer grant."""


class ThreadNotFound(CatalogError):
    """The requested thread is no longer available on this host."""


class ReadTimeout(CatalogError):
    """The local MCP request timed out."""


def _origin() -> str:
    port = os.environ.get("T3CODE_PORT", "3773")
    if not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise CatalogError("Invalid local T3CODE_PORT.")
    return f"http://localhost:{int(port)}"


def _protect(value: bytes, *, decrypt: bool = False) -> bytes:
    # CurrentUser DPAPI. Pass data through pipes, never command arguments or logs.
    operation = "Unprotect" if decrypt else "Protect"
    script = f"""
        $ErrorActionPreference = 'Stop'
        Add-Type -AssemblyName System.Security
        $bytes = [Convert]::FromBase64String([Console]::In.ReadToEnd())
        $result = [Security.Cryptography.ProtectedData]::{operation}(
            $bytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        [Console]::Out.Write([Convert]::ToBase64String($result))
    """
    powershell = (
        Path(os.environ["SystemRoot"])
        / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
        check=False,
        input=base64.b64encode(value),
        capture_output=True,
        timeout=10,
        env=subprocess_environment(),
    )
    if result.returncode or not result.stdout:
        raise CatalogError("Windows could not protect or open the Strategist T3 grant.")
    return base64.b64decode(result.stdout, validate=True)


def _post(
    path: str, body: dict, headers: dict | None = None, *, form: bool = False
) -> dict:
    # Connect directly to loopback. Never proxy a grant or follow a redirect.
    origin = urlsplit(_origin())
    connection = HTTPConnection("127.0.0.1", origin.port, timeout=10)
    request_headers = {
        "Host": origin.netloc,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/x-www-form-urlencoded"
        if form
        else "application/json",
        **(headers or {}),
    }
    try:
        connection.request(
            "POST", path, urlencode(body) if form else json.dumps(body), request_headers
        )
        response = connection.getresponse()
        if response.status == 401 and path == "/mcp":
            raise _Unauthorized(_LOGIN)
        if response.status in (401, 403):
            raise AuthorizationError(_LOGIN)
        if response.status not in (200, 201, 202):
            raise CatalogError(f"T3 rejected {path} (HTTP {response.status}).")
        if headers is not None and (session := response.getheader("Mcp-Session-Id")):
            headers["Mcp-Session-Id"] = session
        if response.status == 202 or path == "/oauth/mcp/revoke":
            return {}
        if response.getheader("Content-Type", "").startswith("text/event-stream"):
            for line in response:
                if line.startswith(b"data:"):
                    event = json.loads(line[5:])
                    if event.get("id") == body.get("id"):
                        return event
            raise CatalogError("The T3 MCP stream ended before returning a result.")
        return json.load(response)
    finally:
        connection.close()


_AUTO = _SCOPE + " orchestration:operate"
_FULL = _AUTO + " settings:write source-control:write"


def _authorize(scope: str = _SCOPE) -> str:
    # T3 advertises read and operate. The user's consent choice determines
    # the runtime ceiling and additional scopes in the token response.
    requested = _SCOPE if scope == _SCOPE else _AUTO
    name, access = {
        _SCOPE: ("Strategist catalog", "Read only"),
        _AUTO: ("Strategist Auto", "Auto"),
        _FULL: ("Strategist OpenCode Go", "Full access"),
    }[scope]
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    code = None

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # The redirect contains a single-use authorization code.

        def do_GET(self):
            nonlocal code
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path != "/callback" or query.get("state") != [state]:
                self.send_error(400)
                return
            code = query.get("code", [""])[0]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Return to Strategist to check T3 authorization.")

    resource = _origin() + "/mcp"
    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        registration = _post(
            "/oauth/mcp/register",
            {
                "client_name": name,
                "redirect_uris": [redirect],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": requested,
            },
        )
        client = {
            "client_id": registration["client_id"],
            "redirect_uri": redirect,
            "resource": resource,
        }
        params = {
            **client,
            "response_type": "code",
            "state": state,
            "scope": requested,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        print(
            f"Approve {access} for {name} in T3 within three minutes.",
            file=sys.stderr,
        )
        if not webbrowser.open(_origin() + "/oauth/mcp/authorize?" + urlencode(params)):
            raise CatalogError(
                "Open the Strategist sign-in from an interactive Windows session."
            )
        deadline = monotonic() + 180
        while code is None and monotonic() < deadline:
            server.timeout = max(0, deadline - monotonic())
            server.handle_request()
    if not code:
        raise CatalogError("T3 sign-in timed out or was declined.")
    grant = _post(
        "/oauth/mcp/token",
        {
            **client,
            "code": code,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        form=True,
    )
    if (
        set(grant.get("scope", "").split()) != set(scope.split())
        or grant["token_type"].lower() != "bearer"
    ):
        raise CatalogError("T3 did not grant the requested MCP scope.")
    token = grant["access_token"]
    if not isinstance(token, str) or not token or not token.isprintable():
        raise CatalogError("T3 returned an invalid access token.")
    return token


def _call_tool(token: str, name: str, arguments: dict) -> dict:
    headers = {"Authorization": f"Bearer {token}"}

    def call(method: str, params: dict, request_id: int) -> dict:
        message = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        response = _post("/mcp", message, headers)
        if response.get("id") != request_id or "error" in response:
            raise CatalogError(f"T3 MCP failed during {method}.")
        return response["result"]

    init = call(
        "initialize",
        {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "strategist", "version": __version__},
        },
        1,
    )
    headers["MCP-Protocol-Version"] = init["protocolVersion"]
    _post("/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers)
    result = call("tools/call", {"name": name, "arguments": arguments}, 2)
    if "structuredContent" in result:
        data = result["structuredContent"]
    else:
        content = result.get("content")
        if not (
            isinstance(content, list)
            and len(content) == 1
            and content[0].get("type") == "text"
        ):
            raise CatalogError("T3 MCP returned no structured result.")
        data = json.loads(content[0]["text"])
    if not isinstance(data, dict):
        raise CatalogError("T3 MCP returned an invalid tool response.")
    if result.get("isError") or data.get("_tag") == "OrchestratorMcpFailure":
        if data.get("code") == "thread_not_found":
            raise ThreadNotFound("T3 thread unavailable or deleted.")
        if data.get("code") == "capability_denied":
            raise AuthorizationError(_LOGIN)
        raise CatalogError("T3 refused the MCP request.")
    return data


def _capabilities(token: str) -> dict:
    return _call_tool(token, "orchestrator_capabilities", {})


def _open_grant(encrypted: bytes) -> str:
    return _protect(base64.b64decode(encrypted, validate=True), decrypt=True).decode()


def _authenticated(read: Callable[[str], dict], *, login: bool = False) -> dict:
    try:
        path = STATE_DIR / f"t3-mcp-{urlsplit(_origin()).port}.dpapi"
        if login:
            token = _authorize()
            encrypted = base64.b64encode(_protect(token.encode()))
            atomic_text(path, encrypted.decode())
        elif path.is_file():
            encrypted = path.read_bytes()
            token = _open_grant(encrypted)
        else:
            raise AuthorizationError(_LOGIN)
        try:
            return read(token)
        except _Unauthorized:
            # T3 0.1.16 only supports authorization_code. Another process may
            # have completed explicit sign-in while this read was in flight.
            if not path.is_file() or (latest := path.read_bytes()) == encrypted:
                raise
            replacement = _open_grant(latest)
            if replacement == token:
                raise
            return read(replacement)
    except (TimeoutError, subprocess.TimeoutExpired):
        raise ReadTimeout("The local T3 MCP read timed out.") from None
    except (OSError, HTTPException, subprocess.SubprocessError):
        raise CatalogError(
            "Could not reach local T3 MCP or open the Windows grant."
        ) from None
    except (TypeError, KeyError, ValueError, AttributeError):
        raise CatalogError("T3 MCP returned an invalid response or grant.") from None


def read_capabilities(*, login: bool = False, search: str | None = None) -> dict:
    if search is not None:
        return _authenticated(
            lambda token: _call_tool(
                token, "orchestrator_capabilities", {"search": search}
            )
        )
    return _authenticated(_capabilities, login=login)


def _launch_path(mode: str) -> Path:
    if mode not in ("auto", "opencode-go"):
        raise ValueError("Invalid T3 launch grant.")
    return STATE_DIR / f"t3-{mode}-{urlsplit(_origin()).port}.dpapi"


def _launch_token(path: Path) -> str:
    # Bind the protected payload to its purpose and port even if files are moved.
    name, separator, token = _open_grant(path.read_bytes()).partition("\n")
    if name != path.name or not separator or not token or not token.isprintable():
        raise CatalogError("Invalid T3 launch grant for this runtime.")
    return token


def manage_launch_grant(mode: str, *, revoke: bool) -> None:
    path = _launch_path(mode)
    try:
        if revoke:
            if path.is_file():
                token = _launch_token(path)
                _post("/oauth/mcp/revoke", {"token": token}, form=True)
                path.unlink()
            return
        token = _authorize(_FULL if mode == "opencode-go" else _AUTO)
        payload = f"{path.name}\n{token}".encode()
        atomic_text(path, base64.b64encode(_protect(payload)).decode())
    except (
        OSError,
        HTTPException,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        raise CatalogError("Could not update the T3 launch grant.") from None


def project_id(project: str) -> str:
    """Resolve the exact registered root with the read-only grant."""
    root = Path(project).resolve()
    matches = []
    cursor = 0
    for _ in range(100):
        page = _authenticated(
            lambda token, offset=cursor: _call_tool(
                token, "t3_project_list", {"cursor": offset}
            )
        )
        projects = page.get("projects")
        if not isinstance(projects, list) or "nextCursor" not in page:
            break
        for item in projects:
            if not isinstance(item, dict):
                raise CatalogError("Invalid T3 project.")
            path = item.get("workspaceRoot")
            if (
                isinstance(path, str)
                and Path(path).is_absolute()
                and Path(path).resolve() == root
                and not item.get("archivedAt")
                and not item.get("deletedAt")
            ):
                matches.append(item.get("id"))
        following = page["nextCursor"]
        if following is None:
            if len(matches) == 1 and isinstance(matches[0], str) and matches[0]:
                return matches[0]
            break
        if type(following) is not int or following <= cursor:
            break
        cursor = following
    raise CatalogError(
        "Expected one active T3 project matching the exact project root."
    )


def _go_model(selection: ProviderSelection) -> bool:
    return (
        selection.provider_instance_id == "opencode"
        and selection.model.startswith("opencode-go/")
        and bool(selection.model.removeprefix("opencode-go/").strip())
    )


def launch_mode(
    provider: str, selection: ProviderSelection, allow_full: bool = True
) -> str:
    if provider == "opencode_go":
        if not _go_model(selection):
            raise CatalogError(
                "OpenCode Go requires the opencode instance and an exact Go model."
            )
        if allow_full and _launch_path("opencode-go").is_file():
            return "full-access"
    elif provider not in ("codex", "antigravity"):
        raise CatalogError("Unsupported T3 launch provider.")
    if not _launch_path("auto").is_file():
        raise AuthorizationError("Authorize Auto with strat t3-access auto login.")
    return "auto"


def check_launch_grant(runtime: str) -> None:
    """Test the selected grant with a read-only request, without launching or signing in."""
    mode = {"auto": "auto", "full-access": "opencode-go"}[runtime]
    try:
        token = _launch_token(_launch_path(mode))
        page = _call_tool(token, "t3_project_list", {"cursor": 0})
        if not isinstance(page.get("projects"), list):
            raise CatalogError("T3 could not verify the launch grant.")
    except (
        OSError,
        HTTPException,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        CatalogError,
    ):
        raise CatalogError(
            f"Launch grant unverified. Check strat t3-access {mode} login."
        ) from None


def launch(
    *,
    selection: ProviderSelection,
    runtime: str,
    project: str,
    title: str,
    message: str,
    schema: dict,
) -> dict:
    """One attempt only. Never replay a launch on an authorization or transport error."""
    if runtime == "full-access" and _go_model(selection):
        mode = "opencode-go"
    elif runtime == "auto":
        mode = "auto"
    else:
        raise CatalogError("Invalid T3 launch identity or runtime.")
    arguments = {
        "projectId": project,
        "title": title,
        "message": message,
        "clientRequestId": hashlib.sha256(title.encode()).hexdigest(),
        "runtimeMode": runtime,
        "generateTitle": False,
        "outputSchema": schema,
        "modelSelection": {
            "instanceId": selection.provider_instance_id,
            "model": selection.model,
            "options": {o.id: o.value for o in selection.options},
        },
    }
    try:
        token = _launch_token(_launch_path(mode))
        return _call_tool(token, "t3_thread_launch", arguments)
    except AuthorizationError:
        raise AuthorizationError(
            f"Check T3 consent with strat t3-access {mode} login."
        ) from None
    except (
        OSError,
        HTTPException,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        raise CatalogError(
            "T3 launch receipt unavailable. Check the original thread."
        ) from None


def read_run_output(thread_id: str, run_id: str) -> dict:
    """One bounded wait for the requested run, never the latest run by default."""
    arguments = {
        "threadId": thread_id,
        "runId": run_id,
        "untilOutput": True,
        "timeoutMs": 3000,
    }
    return _authenticated(lambda token: _call_tool(token, "t3_thread_wait", arguments))


def read_thread_messages(
    thread_id: str,
    *,
    before_position: int | None = None,
    item_id: str | None = None,
    text_offset: int | None = None,
    limit: int = 20,
    max_chars_per_item: int = 20000,
) -> dict:
    """Read thread messages with the existing read-only orchestration:read grant."""
    arguments: dict = {
        "threadId": thread_id,
        "view": "messages",
        "limit": limit,
        "maxCharsPerItem": max_chars_per_item,
    }
    if before_position is not None:
        arguments["beforePosition"] = before_position
    if item_id is not None:
        arguments["itemId"] = item_id
    if text_offset is not None:
        arguments["textOffset"] = text_offset
    return _authenticated(lambda token: _call_tool(token, "t3_thread_read", arguments))
