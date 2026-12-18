"""Terminal summaries and offline reports derived from workflow records."""

import json
import re
from collections import Counter

from strategist.graph.models import STEP_ID_MAX, WorkflowState
from strategist.graph.workflow import TRUSTED_LIMITATION


def next_action(state: WorkflowState) -> str:
    if state.status not in {"paused", "running"}:
        return (
            "Review the failure before starting another run."
            if state.status == "failed"
            else ""
        )
    resume = f"strat resume {state.run_id}" + ("" if state.dry_run else " --live")
    if state.approval_id and state.approval_id.startswith("difficulty:"):
        return f"Review the recommendation. If authorized, {resume} --approve {state.approval_id}"
    if (
        state.advice
        and state.advice.mode == "clarify"
        and not state.answer
        and state.phase == "route"
    ):
        return f'Provide the missing information with {resume} --answer "..."'
    if state.approval_id:
        return f"Review {state.approval_id}. If authorized, strat approve {state.run_id} then {resume}"
    if state.status == "running":
        return f"Check T3. If the coordinator stopped, use {resume}"
    if state.phase == "reconcile":
        return f"Check the original thread in T3 before {resume}"
    return resume


def selections(state: WorkflowState) -> dict:
    stages = {}
    for key in dict.fromkeys([*state.routes, *state.dispatches]):
        record = state.dispatches.get(key)
        route = state.routes.get(key)
        candidates = (
            [route.selected, *route.fallbacks] if route and route.selected else []
        )
        selection = (
            record.selection
            if record
            else candidates[0].selection
            if candidates
            else None
        )
        if not selection:
            continue
        provider = next(
            (c.provider for c in candidates if c.selection == selection), None
        )
        stages[key] = {
            "provider": provider,
            "instance": selection.provider_instance_id,
            "model": selection.model,
            "options": {o.id: o.value for o in selection.options},
            "runtime": record.runtime_mode if record else None,
        }
    return stages


def summary(state: WorkflowState, *, verbose: bool = False, quiet: bool = False) -> str:
    lines = [
        f"{state.status.upper()}  {state.run_id}  {state.request.project}",
        f"Managed dispatches: {len(state.dispatches)}",
    ]
    if not quiet:
        if state.difficulty is not None:
            lines.append(
                f"Difficulty {state.difficulty} {state.preset.name if state.preset else '(ordinary role priorities)'}"
            )
        for key, item in selections(state).items():
            runtime = item["runtime"] or (
                "preview" if state.dry_run else "runtime unrecorded"
            )
            if (
                state.dry_run
                and state.routes[key].selected.availability == "unverified"
            ):
                runtime += ", availability unverified"
            lines.append(
                f"{key}  {item['provider'] or item['instance']} / {item['model']}  ({runtime})"
            )
            if verbose:
                lines.append(f"  Options: {item['options']}")
        if verbose:
            lines.append(
                f"Observation window: {state.approval_wait_seconds}s per dispatch"
            )
            for key, route in state.routes.items():
                lines.append(f"{key}  {route.explanation}")
                for rejected in route.rejected:
                    lines.append(
                        f"  Excluded {rejected.model}: {rejected.admission.reason}"
                    )
            for key, record in state.dispatches.items():
                result = record.result
                lines.append(f"{key}  {result.state if result else 'intent only'}")
            lines.extend(
                f"{v.source}  {v.check}  {v.detail}" for v in state.verification
            )
        if state.summary:
            lines.append(state.summary if verbose else state.summary[:500])
    counts = Counter(v.source for v in state.verification)
    if counts:
        for source, label in (
            ("worker", "Worker-reported"),
            ("local", "Local checks"),
            ("reviewer", "Reviewer findings"),
        ):
            if counts[source]:
                passed = sum(v.passed for v in state.verification if v.source == source)
                lines.append(f"{label}: {passed}/{counts[source]} passed")
    else:
        lines.append("Verification: no results recorded")
    if state.reviews:
        lines.append(
            "Independent review: "
            + ("passed" if state.reviews[-1].passed else "failed")
        )
    if state.reason:
        lines.append(state.reason)
    if action := next_action(state):
        lines.append(f"Next: {action}")
    return "\n".join(lines)


# Never serialize transport envelopes, raw tool output, recovery input or credentials.
# Free text is still project data and may contain information only its owner recognizes.
_SECRET = re.compile(
    r"(?i)(?:authorization|cookie|password|passwd|secret|credential|api[-_ ]?key|token|private[-_ ]?key|access[-_ ]?key)"
)
_PATTERN = re.compile(
    r"(?i)\b(?:bearer|basic)\s+\S+|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|eyJ)[\w.\-]+|://[^/\s]+:[^/\s]+@"
)


def _clean(value, field=None):
    if isinstance(value, dict):
        return {
            key: _clean(item, key)
            for key, item in value.items()
            if (
                field in {"workers", "selections", "dispatches"}
                or not _SECRET.search(key)
            )
            and key.lower() not in {"auth", "headers", "proxy", "env", "environment"}
        }
    if isinstance(value, list):
        return [_clean(item, field) for item in value]
    if isinstance(value, str):
        # Validated plan identifiers and stage references are structural.
        if field in {"id", "depends_on", "approval_id"} and re.fullmatch(
            rf"(?:worker:)?[a-zA-Z0-9_-]{{1,{STEP_ID_MAX}}}", value
        ):
            return value
        value = re.sub(
            r"(?is)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)",
            "[redacted]",
            value,
        )
        return "\n".join(
            "[redacted]" if _SECRET.search(line) or _PATTERN.search(line) else line
            for line in value.split("\n")
        )
    return value


def _details(value, indent="    "):
    """Indent recorded text so project content cannot add Markdown links or HTML."""
    if isinstance(value, dict):
        for key, item in value.items():
            if item is None or item == [] or item == {}:
                continue
            label = " ".join(key.splitlines())
            if isinstance(item, (dict, list)) or len(str(item).splitlines()) != 1:
                yield f"{indent}{label}"
                yield from _details(item, indent + "  ")
            else:
                yield f"{indent}{label}  {item}"
    elif isinstance(value, list):
        for index, item in enumerate(value, 1):
            if isinstance(item, dict):
                yield f"{indent}{index}."
                yield from _details(item, indent + "  ")
            else:
                yield from _details(item, indent)
    else:
        for line in str(value).splitlines():
            yield indent + line


def report(state: WorkflowState, fmt: str) -> str:
    data = state.model_dump(
        mode="json",
        include={
            "run_id",
            "status",
            "phase",
            "dry_run",
            "trust_mode",
            "approval_wait_seconds",
            "difficulty",
            "advice",
            "unattended",
            "overrides",
            "plan",
            "workers",
            "reviews",
            "corrections",
            "verification",
            "summary",
            "reason",
            "approval_id",
        },
    )
    dispatches = {}
    for key, record in state.dispatches.items():
        result = record.result
        dispatches[key] = {
            "outcome": result.state if result else "intent only",
            "status": result.status if result else None,
            "recovered": record.recovered,
            "error": result.error.detail if result and result.error else None,
        }
    data.update(
        initial_difficulty=state.request.difficulty,
        difficulty_name=state.preset.name if state.preset else None,
        review_policy=state.preset.review if state.preset else None,
        dispatch_count=len(dispatches),
        task=state.request.task,
        project=state.request.project,
        selections=selections(state),
        dispatches=dispatches,
        limitations=TRUSTED_LIMITATION
        + (
            " Full access permits filesystem and shell operations outside the project."
            if any(d.runtime_mode == "full-access" for d in state.dispatches.values())
            else ""
        ),
        next_action=next_action(state),
        warning="Reports may contain project-specific information. Review before public sharing.",
    )
    data = _clean(data)
    if fmt == "json":
        return json.dumps(data, indent=2, ensure_ascii=True)
    lines = [
        f"# Strategist workflow {state.run_id}",
        "",
        f"**{state.status.upper()}** · {state.phase} · Managed dispatches {len(dispatches)}",
        "",
        data["warning"],
    ]
    data["overrides"] = {
        key: value for key, value in data["overrides"].items() if value is not None
    }
    for key in (
        "task",
        "project",
        "initial_difficulty",
        "difficulty",
        "difficulty_name",
        "review_policy",
        "advice",
        "trust_mode",
        "overrides",
        "approval_wait_seconds",
        "reason",
        "next_action",
        "summary",
        "plan",
        "selections",
        "dispatches",
        "workers",
        "corrections",
        "reviews",
        "verification",
        "limitations",
    ):
        value = data[key]
        if value is None or (
            not value
            and key not in ("approval_wait_seconds", "difficulty", "initial_difficulty")
        ):
            continue
        lines.extend(
            ["", "## " + key.replace("_", " ").capitalize(), "", *_details(value)]
        )
    return "\n".join(lines)
