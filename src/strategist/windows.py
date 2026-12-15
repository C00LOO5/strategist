"""Install the existing uv-generated Windows launcher on the user PATH."""

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from strategist.configuration import atomic_text


def _number(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _paths() -> tuple[Path, Path, Path]:
    if os.name != "nt" or not os.environ.get("LOCALAPPDATA"):
        raise ValueError(
            "The user command installer requires Windows and LOCALAPPDATA."
        )
    directory = Path(os.environ["LOCALAPPDATA"]) / "Strategist" / "bin"
    return directory, directory / "strat.exe", directory / ".strategist-launcher.json"


def _same_dir(value: str, directory: Path) -> bool:
    return os.path.normcase(
        os.path.abspath(os.path.expandvars(value.strip(' "')))
    ) == os.path.normcase(str(directory.resolve()))


def _owned(target: Path, marker: Path) -> dict:
    if not target.is_file() or not marker.is_file():
        raise ValueError(
            "The destination contains an unrecognized launcher. Nothing was overwritten."
        )
    receipt = json.loads(marker.read_text(encoding="utf-8"))
    if receipt.get("format") != "strategist-launcher/1" or receipt.get(
        "sha256"
    ) != _number(target):
        raise ValueError(
            "The destination launcher no longer matches Strategist's install receipt."
        )
    return receipt


def _collisions(paths: str, allowed: tuple[Path, ...]) -> None:
    for folder in dict.fromkeys(paths.split(os.pathsep)):
        if not folder:
            continue
        directory = Path(os.path.expandvars(folder.strip(' "')))
        for extension in (".exe", ".cmd", ".bat", ".ps1", ".com", ""):
            path = directory / f"strat{extension}"
            if path.is_file() and path.resolve() not in allowed:
                raise ValueError(
                    f"Another strat command is already installed at {path}."
                )


def _read_user_path(key) -> tuple[str, int]:
    import winreg

    try:
        return winreg.QueryValueEx(key, "Path")
    except FileNotFoundError:
        return "", winreg.REG_EXPAND_SZ


def _notify_windows() -> None:
    import ctypes

    ctypes.windll.user32.SendMessageTimeoutW(
        0xFFFF, 0x001A, 0, ctypes.c_wchar_p("Environment"), 2, 1000, None
    )


def install() -> str:
    directory, target, marker = _paths()
    import winreg

    source = Path(sys.executable).with_name("strat.exe").resolve()
    if not source.is_file() or sys.prefix == sys.base_prefix:
        raise ValueError(
            "Run uv sync --locked in the checkout before installing its command."
        )
    prior = _owned(target, marker) if target.exists() or marker.exists() else {}
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        "Environment",
        0,
        winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE,
    ) as key:
        original, kind = _read_user_path(key)
        _collisions(
            os.environ.get("PATH", "") + os.pathsep + original,
            (source, target.resolve()),
        )
        exists = any(
            value and _same_dir(value, directory)
            for value in original.split(os.pathsep)
        )
        directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=directory, delete=False) as handle:
            temporary = Path(handle.name)
        try:
            shutil.copyfile(source, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        atomic_text(
            marker,
            json.dumps(
                {
                    "format": "strategist-launcher/1",
                    "sha256": _number(target),
                    "added_path": prior.get("added_path", False) or not exists,
                }
            ),
        )
        if not exists:
            winreg.SetValueEx(
                key,
                "Path",
                0,
                kind,
                os.pathsep.join(value for value in (original, str(directory)) if value),
            )
    _notify_windows()
    return f"Installed {target}. Open a new PowerShell to use strat."


def uninstall() -> str:
    directory, target, marker = _paths()
    import winreg

    if not target.exists() and not marker.exists():
        return "Strategist's Windows launcher is absent."
    receipt = _owned(target, marker)
    try:
        target.unlink()
    except PermissionError:
        raise ValueError(
            "Run uv run --locked strat uninstall from the checkout to remove the user launcher."
        ) from None
    if receipt.get("added_path"):
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            "Environment",
            0,
            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE,
        ) as key:
            original, kind = _read_user_path(key)
            parts = original.split(os.pathsep)
            for index in range(len(parts) - 1, -1, -1):
                if parts[index] and _same_dir(parts[index], directory):
                    parts.pop(index)
                    break
            winreg.SetValueEx(key, "Path", 0, kind, os.pathsep.join(parts))
        _notify_windows()
    marker.unlink()
    return "Removed Strategist's user launcher."
