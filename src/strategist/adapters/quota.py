"""Read normalized subscription allowances through the existing quota utility."""

import subprocess
import sys
from pathlib import Path

from pydantic import ValidationError

from strategist.adapters._environment import subprocess_environment
from strategist.paths import ROOT
from strategist.schemas import (
    AdapterError,
    ProcessError,
    QuotaProvider,
    QuotaSnapshot,
)

_SCRIPT = ROOT / "scripts" / "ai-quota.py"
_PROVIDERS = {"opencode_go", "codex", "antigravity"}


class QuotaAdapter:
    def __init__(self, *, timeout: float = 30, script_path: Path = _SCRIPT) -> None:
        self.timeout = timeout
        self.script_path = script_path.resolve()

    def snapshot(
        self, *, provider: QuotaProvider | None = None, refresh: bool = False
    ) -> QuotaSnapshot:
        """Use the utility's cache by default. Exit 3 still carries a quota snapshot."""
        if not self.script_path.is_file():
            raise AdapterError(
                ProcessError(
                    kind="missing_executable", detail="Quota utility file is missing."
                )
            )
        command = [sys.executable, str(self.script_path)]
        if provider is not None:
            command.extend(("--provider", provider))
        if refresh:
            command.append("--refresh")
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=self.timeout,
                env=subprocess_environment(),
                shell=False,
            )
        except FileNotFoundError:
            raise AdapterError(
                ProcessError(
                    kind="missing_executable", detail="Python executable is missing."
                )
            ) from None
        except subprocess.TimeoutExpired:
            raise AdapterError(
                ProcessError(kind="timeout", detail="The quota utility timed out.")
            ) from None
        except OSError:
            raise AdapterError(
                ProcessError(
                    kind="spawn_failed", detail="Could not start the quota utility."
                )
            ) from None

        if result.returncode not in (0, 3):
            raise AdapterError(
                ProcessError(
                    kind="nonzero_exit",
                    detail="The quota utility exited without reporting a snapshot.",
                    exit_code=result.returncode,
                )
            )

        try:
            snapshot = QuotaSnapshot.model_validate_json(result.stdout)
        except ValidationError as exc:
            invalid_json = exc.errors(include_input=False)[0]["type"] == "json_invalid"
            raise AdapterError(
                ProcessError(
                    kind="invalid_json" if invalid_json else "invalid_response",
                    detail="The quota utility did not return a valid ai-quota/1 snapshot.",
                    exit_code=result.returncode,
                )
            ) from None

        expected = _PROVIDERS if provider is None else {provider}
        unavailable = all(
            item.state == "unavailable" for item in snapshot.providers.values()
        )
        if snapshot.providers.keys() != expected or unavailable != (
            result.returncode == 3
        ):
            raise AdapterError(
                ProcessError(
                    kind="invalid_response",
                    detail="The quota snapshot disagrees with the requested providers or exit code.",
                    exit_code=result.returncode,
                )
            )
        return snapshot
