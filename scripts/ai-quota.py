#!/usr/bin/env python3
"""Read-only subscription quota reporter for the local multi-provider AI setup.

Providers: OpenCode Go (HTTPS usage endpoint), Codex (app-server JSON-RPC over
stdio), Antigravity (``agy usage --json``).

The utility never performs inference, never reads provider auth files, never
redeems credits and never prints credentials. Output is normalized JSON that
separates provider-reported availability from percentage arithmetic.
"""

from __future__ import annotations

import argparse
import ctypes
import getpass
import json
import os
import queue
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "ai-quota/1"
CACHE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Strategist" / "quota"
CACHE_TTL_SECONDS = 300
PROVIDER_TIMEOUT = 15.0
USER_AGENT = "ai-quota/1.0"

OPENCODE_USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
OPENCODE_CRED_TARGET = "AIQuota/OpenCodeGo"

PROVIDERS = ("opencode_go", "codex", "antigravity")
PROVIDER_ALIASES = {
    "opencode": "opencode_go",
    "opencode-go": "opencode_go",
    "opencode_go": "opencode_go",
    "opencodego": "opencode_go",
    "codex": "codex",
    "antigravity": "antigravity",
    "agy": "antigravity",
}

CAVEATS = {
    "opencode_go": (
        "OpenCode Go: free hosted models have no verified independent quota; "
        "this report covers subscription allowance only."
    ),
    "codex": "Codex: available paid credits are never treated as authorization to spend them.",
}
CAVEAT_OLLAMA = (
    "Ollama: no subscription quota exists; hardware and model availability are "
    "not established by this utility."
)

_SEVERITY = {"available": 0, "unknown": 1, "restricted": 2, "exhausted": 3}
_EXHAUSTING_REACHED = {
    "rate_limit_reached",
    "workspace_owner_usage_limit_reached",
    "workspace_member_usage_limit_reached",
}
_SECRET_RE = re.compile(
    r"(?i)authorization|bearer\s|basic\s|cookie|passw(?:or)?d|secret|token|api[-_ ]?key|sk-|eyJ[A-Za-z0-9._-]{16,}"
)


# --------------------------------------------------------------------------
# errors / small helpers
# --------------------------------------------------------------------------


class ProviderError(Exception):
    """Sanitized, reportable provider failure."""

    def __init__(self, kind: str, detail: object | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.detail = detail

    def to_dict(self) -> dict:
        out: dict = {"type": self.kind}
        if self.detail not in (None, ""):
            out["detail"] = _sanitize_text(self.detail)
        return out


def _sanitize_text(value: object, limit: int = 200) -> str:
    text = " ".join(str(value).split())
    if _SECRET_RE.search(text):
        return "<redacted>"
    return text[:limit]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_from_unix(value: object) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    try:
        return _iso(datetime.fromtimestamp(float(value), tz=timezone.utc))
    except (OverflowError, OSError, ValueError):
        return None


def _iso_from_string(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return _iso(parsed)


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _num(value: object) -> object | None:
    if not isinstance(value, (int, float)):
        return None
    rounded = round(float(value), 2)
    return int(rounded) if rounded.is_integer() else rounded


def _observation(value: object, maximum: int = 100) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= maximum:
        raise ProviderError("unexpected_response", "invalid quota observation; refresh quota")
    return float(value)


def _worst(statuses: list[str]) -> str:
    if not statuses:
        return "unknown"
    return max(statuses, key=lambda s: _SEVERITY.get(s, 0))


def _duration_label(minutes: object) -> str | None:
    if not isinstance(minutes, (int, float)) or minutes <= 0:
        return None
    mins = int(minutes)
    if mins % 1440 == 0:
        return f"{mins // 1440}d"
    if mins % 60 == 0:
        return f"{mins // 60}h"
    return f"{mins}m"


def _slug(value: object, fallback: str = "pool") -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return text or fallback


# --------------------------------------------------------------------------
# Windows Credential Manager (ctypes)
# --------------------------------------------------------------------------

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168

if sys.platform == "win32":  # pragma: no cover - platform specific
    import ctypes.wintypes as _wt

    class _CREDENTIAL_ATTRIBUTEW(ctypes.Structure):
        _fields_ = [
            ("Keyword", _wt.LPWSTR),
            ("Flags", _wt.DWORD),
            ("ValueSize", _wt.DWORD),
            ("Value", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", _wt.DWORD), ("dwHighDateTime", _wt.DWORD)]

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", _wt.DWORD),
            ("Type", _wt.DWORD),
            ("TargetName", _wt.LPWSTR),
            ("Comment", _wt.LPWSTR),
            ("LastWritten", _FILETIME),
            ("CredentialBlobSize", _wt.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", _wt.DWORD),
            ("AttributeCount", _wt.DWORD),
            ("Attributes", ctypes.POINTER(_CREDENTIAL_ATTRIBUTEW)),
            ("TargetAlias", _wt.LPWSTR),
            ("UserName", _wt.LPWSTR),
        ]

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _advapi32.CredReadW.argtypes = [
        _wt.LPCWSTR,
        _wt.DWORD,
        _wt.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    _advapi32.CredReadW.restype = _wt.BOOL
    _advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), _wt.DWORD]
    _advapi32.CredWriteW.restype = _wt.BOOL
    _advapi32.CredDeleteW.argtypes = [_wt.LPCWSTR, _wt.DWORD, _wt.DWORD]
    _advapi32.CredDeleteW.restype = _wt.BOOL
    _advapi32.CredFree.argtypes = [ctypes.c_void_p]
    _advapi32.CredFree.restype = None


def _require_windows() -> None:
    if sys.platform != "win32":
        raise ProviderError("unsupported_platform", "Windows Credential Manager unavailable")


def read_credential(target: str) -> str | None:
    """Return the stored secret, or None when the target does not exist."""
    _require_windows()
    ptr = ctypes.POINTER(_CREDENTIALW)()
    if not _advapi32.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(ptr)):
        err = ctypes.get_last_error()
        if err == _ERROR_NOT_FOUND:
            return None
        raise ProviderError("credential_error", f"CredRead failed ({err})")
    try:
        cred = ptr.contents
        if not cred.CredentialBlobSize or not cred.CredentialBlob:
            return ""
        raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        try:
            return raw.decode("utf-8", "strict")
        except UnicodeDecodeError:
            raise ProviderError("credential_error", "stored credential is not valid UTF-8") from None
    finally:
        _advapi32.CredFree(ctypes.cast(ptr, ctypes.c_void_p))


def write_credential(target: str, secret: str, username: str = "ai-quota") -> None:
    _require_windows()
    blob = secret.encode("utf-8")
    buf = ctypes.create_string_buffer(blob, len(blob))
    cred = _CREDENTIALW()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.Comment = "AI quota utility read-only credential"
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.AttributeCount = 0
    cred.Attributes = None
    cred.TargetAlias = None
    cred.UserName = username
    if not _advapi32.CredWriteW(ctypes.byref(cred), 0):
        err = ctypes.get_last_error()
        raise ProviderError("credential_error", f"CredWrite failed ({err})")


def delete_credential(target: str) -> bool:
    """Remove a stored credential (used by tests and manual rotation)."""
    _require_windows()
    if _advapi32.CredDeleteW(target, CRED_TYPE_GENERIC, 0):
        return True
    err = ctypes.get_last_error()
    if err == _ERROR_NOT_FOUND:
        return False
    raise ProviderError("credential_error", f"CredDelete failed ({err})")


# --------------------------------------------------------------------------
# OpenCode Go
# --------------------------------------------------------------------------


class _RedirectRejected(Exception):
    pass


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        raise _RedirectRejected()


def _opencode_usage_document(key: str) -> dict:
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
        urllib.request.HTTPSHandler(context=ctx),
    )
    request = urllib.request.Request(
        OPENCODE_USAGE_URL,
        method="GET",
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with opener.open(request, timeout=PROVIDER_TIMEOUT) as response:
            final = urllib.parse.urlsplit(response.geturl())
            if final.scheme != "https" or final.hostname != "opencode.ai":
                raise ProviderError("redirect_rejected", "response origin is not the verified endpoint")
            body = response.read(1_000_000)
    except _RedirectRejected:
        raise ProviderError("redirect_rejected", "endpoint attempted an HTTP redirect")
    except urllib.error.HTTPError as exc:
        detail = "unauthorized" if exc.code in (401, 403) else "endpoint rejected the request"
        raise ProviderError("http_error", f"status {exc.code}: {detail}") from None
    except urllib.error.URLError:
        raise ProviderError("network_error", "usage endpoint connection failed") from None
    except (TimeoutError, OSError) as exc:
        raise ProviderError("network_error", exc.__class__.__name__) from None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProviderError("invalid_json", "usage endpoint returned non-JSON data") from None


def _opencode_pools(document: object) -> list[dict]:
    if not isinstance(document, dict):
        raise ProviderError("unexpected_response", "usage payload is not an object")
    usage = document.get("usage")
    if not isinstance(usage, dict):
        usage = document
    windows: list[dict] = []
    for name in ("rolling", "weekly", "monthly"):
        item = usage.get(name)
        if item is None:
            continue
        if not isinstance(item, dict):
            raise ProviderError("unexpected_response", "invalid Go quota window")
        percent = _observation(item.get("percent"))
        remaining = 100 - percent if percent is not None else None
        provider_status = item.get("status")
        if provider_status is not None and str(provider_status).lower() != "ok":
            provider_status = "restricted"
        if remaining is None or provider_status is None:
            status = "unknown"
        elif remaining <= 0:
            status = "exhausted"
        elif provider_status == "restricted":
            status = "restricted"
        else:
            status = "available"
        windows.append(
            {
                "window": name,
                "window_label": name,
                "remaining_percent": _num(remaining),
                "reset_at": _iso_from_string(item.get("resetsAt")),
                "status": status,
                "provider_status": provider_status,
            }
        )
    if not windows:
        raise ProviderError("unexpected_response", "usage payload has no quota windows")
    known = [w["remaining_percent"] for w in windows if isinstance(w["remaining_percent"], (int, float))]
    return [
        {
            "pool": "opencode-go",
            "label": "OpenCode Go",
            "status": _worst([w["status"] for w in windows]),
            "remaining_percent": _num(min(known)) if known else None,
            "quota_windows": windows,
            "restrictions": [
                f"provider_status:{w['provider_status']}"
                for w in windows
                if w["provider_status"] is not None and str(w["provider_status"]).lower() != "ok"
            ],
        }
    ]


def fetch_opencode() -> dict:
    key = read_credential(OPENCODE_CRED_TARGET)
    if not key:
        raise ProviderError(
            "credential_missing",
            "no stored key; from the checkout run: python scripts/ai-quota.py --setup-opencode",
        )
    document = _opencode_usage_document(key)
    return {"retrieved_at": _iso(_utcnow()), "pools": _opencode_pools(document)}


# --------------------------------------------------------------------------
# Codex app-server
# --------------------------------------------------------------------------


def _find_codex_executable() -> str | None:
    override = os.environ.get("AI_QUOTA_CODEX_BIN")
    if override:
        if Path(override).is_file():
            return override
        raise ProviderError("cli_not_found", "AI_QUOTA_CODEX_BIN does not point to a file")
    for name in ("codex.exe", "codex"):
        found = shutil.which(name)
        if found and found.lower().endswith(".exe"):
            return found
    roots: list[Path] = []
    shim = shutil.which("codex")
    if shim:
        roots.append(Path(shim).parent)
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.append(Path(appdata) / "npm")
    seen: set[Path] = set()
    for root in roots:
        if root in seen:
            continue
        seen.add(root)
        patterns = (
            "node_modules/@openai/codex/node_modules/@openai/*/vendor/*/bin/codex.exe",
            "node_modules/@openai/codex/vendor/*/bin/codex.exe",
            "node_modules/@openai/*/vendor/*/bin/codex.exe",
        )
        for pattern in patterns:
            for candidate in sorted(root.glob(pattern)):
                if candidate.is_file():
                    return str(candidate)
    return None


def _terminate_process(proc: subprocess.Popen) -> None:
    if proc is None:
        return
    try:
        if proc.stdin:
            proc.stdin.close()
    except OSError:
        pass
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass


def _start_stdout_reader(stream, sink: "queue.Queue") -> None:
    def _run() -> None:
        try:
            for raw in iter(stream.readline, b""):
                sink.put(raw)
        except (OSError, ValueError):
            pass
        finally:
            sink.put(None)

    threading.Thread(target=_run, name="ai-quota-codex-stdout", daemon=True).start()


def _rpc_send(proc: subprocess.Popen, payload: dict) -> None:
    assert proc.stdin is not None
    try:
        proc.stdin.write(
            (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        )
        proc.stdin.flush()
    except (OSError, ValueError) as exc:
        raise ProviderError("protocol_error", f"write failed: {exc.__class__.__name__}") from None


def _rpc_await(proc: subprocess.Popen, sink: "queue.Queue", want_id: int, deadline: float) -> dict:
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderError("timeout", f"no response to request {want_id} within {PROVIDER_TIMEOUT:g}s")
        try:
            raw = sink.get(timeout=remaining)
        except queue.Empty:
            continue
        if raw is None:
            raise ProviderError("protocol_error", "app-server closed stdout before responding")
        try:
            message = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        if "method" in message and "id" in message:
            # Server-initiated request: refuse politely so both sides unblock.
            _rpc_send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32601, "message": "unsupported by ai-quota"},
                },
            )
            continue
        if message.get("id") != want_id:
            continue
        error = message.get("error")
        if isinstance(error, dict):
            raise ProviderError("rpc_error", "Codex rejected the quota request; check account sign-in")
        result = message.get("result")
        if not isinstance(result, dict):
            raise ProviderError("protocol_error", "response result is not an object")
        return result


def _codex_read_rate_limits(proc: subprocess.Popen) -> dict:
    sink: "queue.Queue" = queue.Queue()
    assert proc.stdout is not None
    _start_stdout_reader(proc.stdout, sink)
    deadline = time.monotonic() + PROVIDER_TIMEOUT

    _rpc_send(
        proc,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "ai-quota", "title": "AI Quota Utility", "version": "1.0"}
            },
        },
    )
    _rpc_await(proc, sink, 1, deadline)
    _rpc_send(proc, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
    _rpc_send(
        proc,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "account/rateLimits/read",
            "params": {"excludeResetCreditDetails": True, "supportsLunaReserve": False},
        },
    )
    return _rpc_await(proc, sink, 2, deadline)


def _codex_pool(pool_id: str, snapshot: dict, top: dict) -> dict:
    windows: list[dict] = []
    for name in ("primary", "secondary"):
        item = snapshot.get(name)
        if item is None:
            continue
        if not isinstance(item, dict):
            raise ProviderError("unexpected_response", "invalid Codex quota window")
        used = _observation(item.get("usedPercent"))
        remaining = 100 - used if used is not None else None
        if remaining is None:
            status = "unknown"
        elif remaining <= 0:
            status = "exhausted"
        else:
            status = "available"
        minutes = item.get("windowDurationMins")
        minutes = minutes if isinstance(minutes, (int, float)) else None
        windows.append(
            {
                "window": name,
                "window_label": _duration_label(minutes) or name,
                "window_duration_mins": minutes,
                "remaining_percent": _num(remaining),
                "reset_at": _iso_from_unix(item.get("resetsAt")),
                "status": status,
            }
        )

    status = _worst([w["status"] for w in windows]) if windows else "unknown"
    reached = snapshot.get("rateLimitReachedType")
    if reached is not None and (not isinstance(reached, str) or reached not in _EXHAUSTING_REACHED):
        reached = "unrecognized_restriction"
    restrictions: list[str] = []
    if isinstance(reached, str) and reached:
        restrictions.append(reached)
    if snapshot.get("spendControlReached") is True:
        restrictions.append("spend_control_reached")
    ordinary = top.get("ordinaryUsageAllowed")
    if ordinary is False:
        restrictions.append("ordinary_usage_disallowed")

    if isinstance(reached, str) and reached in _EXHAUSTING_REACHED:
        status = "exhausted"
    elif restrictions and status == "available":
        status = "restricted"

    known = [w["remaining_percent"] for w in windows if isinstance(w["remaining_percent"], (int, float))]
    pool = {
        "pool": pool_id,
        "label": snapshot.get("limitName") or "Codex",
        "status": status,
        "remaining_percent": _num(min(known)) if known else None,
        "quota_windows": windows,
        "restrictions": restrictions,
        "provider_reported": {
            "plan_type": snapshot.get("planType"),
            "ordinary_usage_allowed": ordinary,
            "spend_control_reached": snapshot.get("spendControlReached"),
            "rate_limit_reached_type": reached,
        },
    }
    credits = snapshot.get("credits")
    if isinstance(credits, dict):
        # Informational only: never interpreted as spending authorization.
        pool["credits"] = {
            "has_credits": credits.get("hasCredits"),
            "unlimited": credits.get("unlimited"),
        }
    individual = snapshot.get("individualLimit")
    if individual is not None and not isinstance(individual, dict):
        raise ProviderError("unexpected_response", "invalid individual limit")
    if isinstance(individual, dict):
        pool["individual_limit"] = {
            "remaining_percent": _num(_observation(individual.get("remainingPercent"))),
            "limit": individual.get("limit"),
            "used": individual.get("used"),
            "unit": individual.get("unit"),
            "reset_at": _iso_from_unix(individual.get("resetsAt")),
        }
    return pool


def _codex_pools(result: dict) -> list[dict]:
    pools: list[dict] = []
    buckets = result.get("rateLimitsByLimitId")
    if isinstance(buckets, dict) and buckets:
        for key, snapshot in buckets.items():
            if isinstance(snapshot, dict):
                pools.append(_codex_pool(str(snapshot.get("limitId") or key), snapshot, result))
    else:
        snapshot = result.get("rateLimits")
        if isinstance(snapshot, dict):
            pools.append(_codex_pool(str(snapshot.get("limitId") or "codex"), snapshot, result))
    if not pools:
        raise ProviderError("unexpected_response", "no rate-limit buckets in response")
    return pools


def fetch_codex() -> dict:
    executable = _find_codex_executable()
    if not executable:
        raise ProviderError(
            "cli_not_found",
            "codex executable not found; set AI_QUOTA_CODEX_BIN to codex.exe",
        )
    proc = None
    try:
        proc = subprocess.Popen(
            [executable, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        raise ProviderError("spawn_failed", exc.__class__.__name__) from None
    try:
        result = _codex_read_rate_limits(proc)
    finally:
        _terminate_process(proc)
    return {"retrieved_at": _iso(_utcnow()), "pools": _codex_pools(result)}


# --------------------------------------------------------------------------
# Antigravity
# --------------------------------------------------------------------------


def _antigravity_pools(document: object) -> list[dict]:
    if not isinstance(document, dict):
        raise ProviderError("unexpected_response", "usage payload is not an object")
    command = document.get("command")
    command = command if isinstance(command, dict) else {}
    data = command.get("data")
    data = data if isinstance(data, dict) else {}
    groups = data.get("groups")
    if not isinstance(groups, list):
        raise ProviderError("unexpected_response", "command.data.groups missing")
    pools: list[dict] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        label = str(group.get("name") or "Antigravity")
        windows: list[dict] = []
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                raise ProviderError("unexpected_response", "invalid Antigravity quota bucket")
            fraction = _observation(bucket.get("remaining_fraction"), 1)
            remaining = fraction * 100 if fraction is not None else None
            if remaining is None:
                status = "unknown"
            elif remaining <= 0:
                status = "exhausted"
            else:
                status = "available"
            windows.append(
                {
                    "window": str(bucket.get("window") or bucket.get("id") or "window"),
                    "window_label": str(bucket.get("window") or bucket.get("id") or "window"),
                    "bucket_id": bucket.get("id"),
                    "label": bucket.get("name"),
                    "remaining_percent": _num(remaining),
                    "reset_at": _iso_from_string(bucket.get("reset_time")),
                    "status": status,
                }
            )
        known = [w["remaining_percent"] for w in windows if isinstance(w["remaining_percent"], (int, float))]
        pools.append(
            {
                "pool": _slug(label, "group"),
                "label": label,
                "status": _worst([w["status"] for w in windows]) if windows else "unknown",
                "remaining_percent": _num(min(known)) if known else None,
                "quota_windows": windows,
                "restrictions": [],
            }
        )
    if not pools:
        raise ProviderError("unexpected_response", "no quota groups reported")
    return pools


def fetch_antigravity() -> dict:
    executable = shutil.which("agy")
    if not executable:
        raise ProviderError("cli_not_found", "agy executable not found on PATH")
    try:
        completed = subprocess.run(
            [executable, "usage", "--json"],
            capture_output=True,
            timeout=PROVIDER_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ProviderError("timeout", f"agy usage exceeded {PROVIDER_TIMEOUT:g}s") from None
    except OSError as exc:
        raise ProviderError("spawn_failed", exc.__class__.__name__) from None
    if completed.returncode != 0:
        raise ProviderError(
            "cli_error",
            f"agy usage failed (exit {completed.returncode}); check account sign-in",
        )
    try:
        document = json.loads(completed.stdout.decode("utf-8", "replace"))
    except ValueError:
        raise ProviderError("invalid_json", "agy usage did not return JSON") from None
    return {"retrieved_at": _iso(_utcnow()), "pools": _antigravity_pools(document)}


FETCHERS = {
    "opencode_go": fetch_opencode,
    "codex": fetch_codex,
    "antigravity": fetch_antigravity,
}


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------


def _cache_path(provider: str) -> Path:
    return CACHE_DIR / f"{provider}.json"


def load_cache(provider: str) -> dict | None:
    path = _cache_path(provider)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        return None
    if document.get("provider") != provider:
        return None
    entry = document.get("entry")
    if not isinstance(entry, dict) or not isinstance(entry.get("pools"), list):
        return None
    if _parse_iso(entry.get("retrieved_at")) is None:
        return None
    return entry


def save_cache(provider: str, entry: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"schema": SCHEMA, "provider": provider, "entry": entry},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    handle, temp_name = tempfile.mkstemp(dir=str(CACHE_DIR), prefix=f".{provider}-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, _cache_path(provider))
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _age_seconds(retrieved_at: object, now: datetime) -> int | None:
    parsed = _parse_iso(retrieved_at)
    if parsed is None:
        return None
    return max(0, int((now - parsed).total_seconds()))


# --------------------------------------------------------------------------
# normalization for output
# --------------------------------------------------------------------------


def _decorate_reset_flags(pools: list[dict], now: datetime) -> list[dict]:
    decorated: list[dict] = []
    for pool in pools:
        copy = dict(pool)
        windows = []
        for window in pool.get("quota_windows") or []:
            item = dict(window)
            reset = _parse_iso(item.get("reset_at"))
            item["reset_at_passed"] = bool(reset is not None and reset <= now)
            windows.append(item)
        copy["quota_windows"] = windows
        decorated.append(copy)
    return decorated


def _mark_unknown(pool: dict) -> dict:
    copy = dict(pool)
    copy["last_observed_status"] = pool.get("status")
    copy["last_observed_remaining_percent"] = pool.get("remaining_percent")
    copy["status"] = "unknown"
    copy["remaining_percent"] = None
    copy["stale"] = True
    windows = []
    for window in pool.get("quota_windows") or []:
        item = dict(window)
        item["last_observed_status"] = window.get("status")
        item["last_observed_remaining_percent"] = window.get("remaining_percent")
        item["status"] = "unknown"
        item["remaining_percent"] = None
        windows.append(item)
    copy["quota_windows"] = windows
    return copy


def _provider_entry(
    state: str,
    entry: dict,
    now: datetime,
    error: dict | None = None,
    cache_write_failed: bool = False,
) -> dict:
    retrieved_at = entry.get("retrieved_at")
    age = _age_seconds(retrieved_at, now)
    pools = entry.get("pools") or []
    if state == "stale":
        pools = [_mark_unknown(pool) for pool in pools]
    fresh = state in ("live", "cached") and age is not None and age <= CACHE_TTL_SECONDS
    out = {
        "state": state,
        "fresh": fresh,
        "stale": bool(state == "stale"),
        "retrieved_at": retrieved_at,
        "age_seconds": age,
        "error": error,
        "pools": _decorate_reset_flags(pools, now),
    }
    if cache_write_failed:
        out["cache_write_failed"] = True
    return out


def _unavailable(now: datetime, error: dict, cache_write_failed: bool = False) -> dict:
    out = {
        "state": "unavailable",
        "fresh": False,
        "stale": False,
        "retrieved_at": None,
        "age_seconds": None,
        "error": error,
        "pools": [],
    }
    if cache_write_failed:
        out["cache_write_failed"] = True
    return out


def resolve_provider(provider: str, refresh: bool) -> dict:
    now = _utcnow()
    cached = load_cache(provider)
    if not refresh and cached is not None:
        age = _age_seconds(cached.get("retrieved_at"), now)
        if age is not None and age <= CACHE_TTL_SECONDS:
            return _provider_entry("cached", cached, now)

    try:
        fresh_entry = FETCHERS[provider]()
    except ProviderError as exc:
        if cached is not None:
            return _provider_entry("stale", cached, now, error=exc.to_dict())
        return _unavailable(now, exc.to_dict())
    except Exception as exc:  # defensive: never leak raw payloads
        error = ProviderError("internal_error", exc.__class__.__name__).to_dict()
        if cached is not None:
            return _provider_entry("stale", cached, now, error=error)
        return _unavailable(now, error)

    write_failed = False
    try:
        save_cache(provider, fresh_entry)
    except OSError:
        write_failed = True
    return _provider_entry("live", fresh_entry, now, cache_write_failed=write_failed)


def collect(providers: list[str], refresh: bool) -> dict:
    now = _utcnow()
    results: dict[str, dict] = {}
    executor = ThreadPoolExecutor(max_workers=max(1, min(3, len(providers))))
    try:
        futures = {executor.submit(resolve_provider, provider, refresh): provider for provider in providers}
        try:
            for future in as_completed(futures, timeout=PROVIDER_TIMEOUT + 3):
                provider = futures[future]
                try:
                    results[provider] = future.result()
                except Exception as exc:
                    results[provider] = _unavailable(
                        now, ProviderError("internal_error", exc.__class__.__name__).to_dict()
                    )
        except TimeoutError:
            error = ProviderError("timeout", f"no result within {PROVIDER_TIMEOUT:g}s").to_dict()
            for future, provider in futures.items():
                if provider not in results:
                    results[provider] = _unavailable(now, error)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    ordered = {provider: results[provider] for provider in providers if provider in results}
    caveats = [CAVEATS[p] for p in providers if p in CAVEATS]
    if set(providers) == set(PROVIDERS):
        caveats.append(CAVEAT_OLLAMA)
    return {
        "schema": SCHEMA,
        "generated_at": _iso(_utcnow()),
        "providers": ordered,
        "caveats": caveats,
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def setup_opencode() -> int:
    if sys.platform != "win32":
        print("Windows Credential Manager is required.", file=sys.stderr)
        return 1
    print(
        "Storing the OpenCode Go API key in Windows Credential Manager "
        f"(target {OPENCODE_CRED_TARGET}). Input is hidden."
    )
    try:
        first = getpass.getpass("OpenCode Go API key: ")
        second = getpass.getpass("Confirm API key: ")
    except (EOFError, KeyboardInterrupt):
        print("Setup cancelled; nothing stored.", file=sys.stderr)
        return 1
    if first != second:
        print("Keys did not match; nothing stored.", file=sys.stderr)
        return 1
    key = first.strip()
    if not 8 <= len(key) <= 4096:
        print("Key length looks wrong; nothing stored.", file=sys.stderr)
        return 1
    if any(ch.isspace() for ch in key) or not key.isprintable():
        print("Key contains whitespace or non-printable characters; nothing stored.", file=sys.stderr)
        return 1
    try:
        write_credential(OPENCODE_CRED_TARGET, key)
    except ProviderError as exc:
        print(f"Failed to store credential: {exc.to_dict()}", file=sys.stderr)
        return 1
    except Exception as exc:  # defensive: never echo the key
        print(f"Failed to store credential: {exc.__class__.__name__}", file=sys.stderr)
        return 1
    print("Stored. From the checkout verify with: python scripts/ai-quota.py --provider opencode_go --pretty")
    return 0


class _QuotaParser(argparse.ArgumentParser):
    def error(self, message):
        if message.startswith("unknown provider;"):
            super().error(message)
        super().error("Invalid quota arguments. See --help.")


def build_parser() -> argparse.ArgumentParser:
    parser = _QuotaParser(
        prog="ai-quota.py", allow_abbrev=False,
        description="Read-only, sanitized subscription quota report for OpenCode Go, Codex and Antigravity.",
    )
    parser.add_argument(
        "--provider",
        metavar="NAME",
        help="Query one provider: opencode_go | codex | antigravity",
    )
    parser.add_argument("--refresh", action="store_true", help="Bypass the 5-minute cache")
    parser.add_argument("--pretty", action="store_true", help="Indented, human-readable JSON")
    parser.add_argument(
        "--setup-opencode",
        action="store_true",
        help="Interactively store the OpenCode Go API key in Windows Credential Manager",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.setup_opencode:
        return setup_opencode()

    if args.provider:
        provider = PROVIDER_ALIASES.get(args.provider.strip().lower())
        if provider is None:
            parser.error(f"unknown provider; choose from {', '.join(PROVIDERS)}")
        providers = [provider]
    else:
        providers = list(PROVIDERS)

    document = collect(providers, refresh=args.refresh)
    if args.pretty:
        text = json.dumps(document, indent=2, ensure_ascii=True)
    else:
        text = json.dumps(document, separators=(",", ":"), ensure_ascii=True)
    print(text)
    usable = any(
        document["providers"][p]["state"] in ("live", "cached", "stale") for p in document["providers"]
    )
    return 0 if usable else 3


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
