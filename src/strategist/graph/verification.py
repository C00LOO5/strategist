"""Read-only checks explicitly requested by the caller."""

import subprocess
from pathlib import Path

from strategist.graph.models import LocalCheck, VerificationResult


def verify_local(project: str, check: LocalCheck) -> VerificationResult:
    label = check.kind if check.path is None else f"{check.kind} {check.path}"
    root = Path(project).resolve()
    try:
        if not root.is_dir():
            raise ValueError("Local verification requires a target project directory.")
        if check.kind == "git_diff_check":
            result = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--check",
                    "HEAD",
                    "--",
                    ".",
                ],
                cwd=root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                timeout=30,
            )
            passed = result.returncode == 0
            detail = (
                "Git diff check passed."
                if passed
                else "Git diff check failed against HEAD."
            )
        else:
            relative = Path(check.path or "")
            target = (root / relative).resolve()
            if relative.is_absolute() or not target.is_relative_to(root):
                raise ValueError(
                    "Verification paths must stay inside the target project."
                )
            if check.kind == "path_exists":
                passed = target.exists()
                detail = "Path exists." if passed else "Path is missing."
            else:
                passed = (check.text or "") in target.read_text(encoding="utf-8-sig")
                detail = (
                    "Expected text was found."
                    if passed
                    else "Expected text is missing."
                )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        passed, detail = False, str(exc)
    return VerificationResult(check=label, source="local", passed=passed, detail=detail)
