"""Terminal summaries and offline reports derived from workflow records."""

import io
import json
import os
import shutil
import textwrap
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from rich import box
from rich.console import Console, ConsoleOptions, RenderResult
from rich.live import Live
from rich.markdown import Markdown, TableElement
from rich.progress_bar import ProgressBar
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from strategist.graph.models import WorkerResult, WorkflowState
from strategist.graph.planning import criterion_origins, review_requested
from strategist.graph.workflow import TRUSTED_LIMITATION, blocked_result, review_failure
from strategist.redaction import sanitize, terminal_safe
from strategist.schemas import AgentResponse

_DEFAULT_WIDTH = 100
_MIN_COL_WIDTH = 14


def supports_color(stream=None) -> bool:
    """Return True only for an interactive terminal that permits ANSI color."""
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    target = stream
    return bool(target is not None and getattr(target, "isatty", lambda: False)())


def _terminal_width(width: int | None = None) -> int:
    if width is not None and width >= 40:
        return width
    try:
        cols = shutil.get_terminal_size((_DEFAULT_WIDTH, 24)).columns
    except OSError:
        cols = _DEFAULT_WIDTH
    return max(40, cols)


def stage_label(key: str) -> str:
    """Convert an internal job key into a concise, readable heading."""
    if key == "planner":
        return "Planner"
    if key.startswith("planner:"):
        return "Planner (follow-up)"
    if key == "worker:direct":
        return "Worker"
    if key.startswith("worker:"):
        return f"Worker ({key.split(':', 1)[1]})"
    if key.startswith("correction:"):
        return f"Correction {key.split(':', 1)[1]}"
    if key == "reviewer":
        return "Reviewer"
    if key.startswith("reviewer:"):
        return f"Reviewer {key.split(':', 1)[1]}"
    return key


class _FidelityTableElement(TableElement):
    """Render Markdown tables cleanly without truncating cell values."""

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        headers: list[str] = []
        if self.header is not None and self.header.row is not None:
            headers = [cell.content.plain for cell in self.header.row.cells]
        rows: list[list[Text]] = []
        if self.body is not None:
            for row in self.body.rows:
                rows.append([element.content for element in row.cells])

        num_cols = len(headers) or (len(rows[0]) if rows else 0)
        if num_cols == 0:
            return

        # Compute column widths: prefer an aligned Rich table when columns stay
        # readable without slicing identifiers/DOIs into vertical fragments.
        usable = max(40, options.max_width - (num_cols + 1))
        per_col = usable // num_cols
        max_token = 0
        for row_cells in rows:
            for cell in row_cells:
                for token in cell.plain.split():
                    max_token = max(max_token, len(token))
        fits_table = (num_cols <= 5 and per_col >= _MIN_COL_WIDTH) or (
            per_col >= 22 and max_token <= per_col
        )

        if fits_table:
            table = Table(
                box=box.SIMPLE,
                pad_edge=False,
                style="markdown.table.border",
                show_edge=True,
                collapse_padding=True,
                expand=False,
            )
            if self.header is not None and self.header.row is not None:
                for column in self.header.row.cells:
                    heading = column.content.copy()
                    heading.stylize("markdown.table.header")
                    table.add_column(heading, overflow="fold", no_wrap=False)
            for row_cells in rows:
                table.add_row(*row_cells)
            yield table
            return

        # Ultra-wide tables: render each row as a readable record block so zero
        # columns, URLs, DOIs, or findings are truncated or dropped.
        for index, row_cells in enumerate(rows, 1):
            if index > 1:
                yield Text("")
            title_val = row_cells[0].plain.strip() if row_cells else ""
            header_text = f"[{index}] {title_val}" if title_val else f"[{index}]"
            yield Text(header_text, style="bold")
            start = 1 if title_val and len(headers) == len(row_cells) else 0
            for col_idx in range(start, len(row_cells)):
                col_name = (
                    headers[col_idx] if col_idx < len(headers) else f"Col {col_idx + 1}"
                )
                val = row_cells[col_idx].plain.strip()
                if val:
                    line = Text("  ")
                    line.append(f"{col_name}: ", style="bold dim")
                    line.append(val)
                    yield line


class _SafeMarkdown(Markdown):
    """Markdown renderer with fidelity-preserving tables and disabled OSC 8 links."""

    elements: ClassVar[dict[str, type]] = {
        **Markdown.elements,
        "table_open": _FidelityTableElement,
    }


def _render_markdown(
    text: str, *, width: int | None = None, color: bool = False
) -> str:
    """Render sanitized Markdown safely with Rich; fall back to plain text on error."""
    clean = terminal_safe(sanitize(text))
    target_width = _terminal_width(width)
    buf = io.StringIO()
    try:
        console = Console(
            file=buf,
            width=target_width,
            force_terminal=color,
            color_system="auto" if color else None,
            no_color=not color,
            highlight=False,
            markup=False,
            soft_wrap=False,
        )
        console.print(
            _SafeMarkdown(
                clean,
                code_theme="ansi_dark" if color else "none",
                hyperlinks=False,
            )
        )
        # Markdown numeric entities can reintroduce directional overrides.
        rendered = (
            buf.getvalue()
            .rstrip("\n")
            .translate(
                dict.fromkeys(
                    [0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)]
                )
            )
        )
        return "\n".join(line.rstrip() for line in rendered.splitlines())
    except Exception:  # noqa: BLE001 — fall back to safe plain text on any render quirk
        return clean


def _style(text: str, code: str, *, color: bool) -> str:
    if not color or not text:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _status_badge(status: str, *, blocked: bool, color: bool) -> str:
    if blocked:
        return _style("PAUSED (BLOCKED)", "1;33", color=color)
    label = status.upper()
    code = {
        "completed": "1;32",
        "paused": "1;33",
        "failed": "1;31",
        "cancelled": "2;33",
        "running": "1;36",
        "dry_run": "2",
    }.get(status, "1")
    return _style(label, code, color=color)


def next_action(state: WorkflowState) -> str:
    if blocked_result(state):
        return (
            "Leave this run paused. No stage approval is pending. Resume cannot advance "
            "a completed result. Inspect the report and obtain separate permission for "
            "any follow-up work."
        )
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
        return f"Review {state.approval_id}. If authorized, strat approve {state.run_id} --stage {state.approval_id} then {resume}"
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


def _effort_label(options: dict) -> str | None:
    for key in ("thought_level", "reasoningEffort", "variant", "effort"):
        value = options.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def approval_summary(
    state: WorkflowState, stage: str, reason: str | None, *, pending=False
) -> str:
    job = state.job
    risk = {}
    if state.request.spec:
        risk["caller"] = state.request.spec.risk
    if state.advice:
        risk["planner advice"] = state.advice.assessment.risk
    scope = state.request.task
    if state.plan:
        risk["inherited plan"] = state.plan.assessment.risk
        for item in state.plan.workers:
            if stage == f"worker:{item.id}":
                risk["worker"] = item.assessment.risk
                scope = item.instruction
            elif job and job.kind == "correction":
                risk["highest worker"] = max(
                    risk.get("highest worker", "low"),
                    item.assessment.risk,
                    key=("low", "medium", "high").index,
                )
                scope = "Only recorded verification failures within the original task."
    if stage.startswith("difficulty:"):
        scope = "Change difficulty and authorize one new planning dispatch."
    elif job:
        risk["effective"] = job.spec.risk
        if job.kind == "planner":
            scope = "Planning only within the original task."

    def short(value):
        text = " ".join(terminal_safe(sanitize(value)).split())
        return text if len(text) <= 180 else text[:177] + "..."

    lines = [
        f"Strategist stage {'PENDING' if pending else 'APPROVED'}  {state.run_id}  {stage}",
        "Reason: "
        + (
            terminal_safe(sanitize(reason))
            if pending and reason
            else short(
                (reason or "Stage decision").removeprefix(
                    f"Approval is required for {stage}. "
                )
            )
        ),
        "Scope (excerpt): " + short(scope),
        "Risk: "
        + (", ".join(f"{key}={value}" for key, value in risk.items()) or "unassessed"),
        "T3 runtime and tool permissions remain separate.",
    ]
    if not pending:
        lines.extend(["Execution has not resumed.", "Next: " + next_action(state)])
    return "\n".join(lines)


def _tally(criteria) -> str:
    if not criteria:
        return "no countable criteria"
    return f"{sum(item.passed for item in criteria)}/{len(criteria)} passed"


def _provisional(state: WorkflowState) -> dict | None:
    blocked = blocked_result(state)
    provisional = None
    if blocked:
        job = state.job
        record = state.dispatches[job.key]
        provisional = {
            "job": job.key,
            "execution": "completed",
            "recovered": record.recovered,
            "reason": blocked.approval_reason,
            "summary": blocked.summary,
        }
        if isinstance(blocked, WorkerResult):
            counts = Counter(item.criterion for item in blocked.criteria)
            assigned = set(job.criteria)
            valid = [
                item
                for item in blocked.criteria
                if item.criterion in assigned and counts[item.criterion] == 1
            ]
            provisional.update(
                tally=_tally(valid),
                criteria=[item.model_dump() for item in valid],
                missing=[c for c in job.criteria if counts[c] != 1],
                excluded_claims=len(blocked.criteria) - len(valid),
            )
            if job.kind == "correction":
                previous = state.corrections[-1:] or state.workers.values()
                passed = {
                    c.criterion
                    for report in previous
                    for c in report.criteria
                    if c.passed
                }
                provisional["previously_passed"] = [
                    c.criterion for c in valid if not c.passed and c.criterion in passed
                ]
        else:
            provisional["findings"] = blocked.findings
    return provisional


def _reporting_state(state: WorkflowState) -> WorkflowState:
    """Older terminal rejections stored the review without its failed check."""
    if (
        state.status == "failed"
        and state.reviews
        and not state.reviews[-1].passed
        and len(state.reviews) >= state.request.limits.reviews
        and not any(v.source == "reviewer" and not v.passed for v in state.verification)
    ):
        return state.model_copy(
            update={
                "verification": [*state.verification, review_failure(state.reviews[-1])]
            }
        )
    return state


def _diagnostics(state: WorkflowState) -> dict:
    provisional = _provisional(state)
    original = [c for worker in state.workers.values() for c in worker.criteria]
    review = "not required" if state.plan else "undetermined"
    if review_requested(state):
        review = "outstanding"
    if state.reviews and state.reviews[-1].passed:
        review = "passed"
    elif state.reviews and state.status == "failed":
        review = "failed"
    origins = criterion_origins(state)
    repeated = sum(row["duplicate"] for row in origins)
    conflicts = sum(row["conflicting_verdicts"] for row in origins)
    return {
        "progress": "blocked" if provisional else state.status,
        "preview": "Routing preview only. Catalog offline. Quota may be queried unless supplied. T3 registration unchecked. Live readiness unverified. Run strat doctor --project PATH for the target."
        if state.dry_run
        else None,
        "next_action": next_action(state),
        "provisional": provisional,
        "verification_summary": {
            "original_workers": _tally(original) if original else None,
            "accepted_corrections": {
                f"correction:{i}": _tally(item.criteria)
                for i, item in enumerate(state.corrections, 1)
            },
            "outstanding": [
                item.check for item in state.verification if not item.passed
            ],
            "formal_review": review,
        },
        "criterion_origins": origins,
        "criterion_notice": (
            f"{repeated} repeated criteria, {conflicts} with conflicting worker verdicts. "
            "Check stage requirements for conflicts or possible supersession. "
            "No requirements were waived."
            if repeated
            or (
                state.plan
                and len(state.plan.workers) > 1
                and (
                    state.corrections or (state.job and state.job.kind == "correction")
                )
            )
            else None
        ),
    }


def _unverified_label(
    state: WorkflowState, key: str, provisional_job: str | None
) -> str | None:
    """Return an explicit warning label when a saved response lacks validated output."""
    if key == provisional_job:
        return "provisional, unaccepted"
    reason = state.reason or ""
    record = state.dispatches.get(key)
    result = record.result if record else None
    is_current_job = state.job is not None and state.job.key == key
    invalid_current = is_current_job and (
        "does not match the job schema" in reason
        or reason.startswith("Invalid structured output")
    )
    if invalid_current:
        return "UNVERIFIED — invalid structured output"
    if result is None or result.state != "completed" or result.error is not None:
        if (
            result
            and result.error
            and result.error.kind in ("missing_output", "timeout")
        ):
            return "UNVERIFIED — structured output missing"
        if is_current_job and (
            "Timed out waiting for the original T3 output" in reason
            or "original structured job result" in reason
            or "missing_output" in reason
        ):
            return "UNVERIFIED — structured output missing"
        return "UNVERIFIED — structured output not validated"
    return None


def _response_availability(
    state: WorkflowState, responses: Mapping[str, AgentResponse] | None
) -> dict[str, dict]:
    items = responses or {}
    provisional = _provisional(state)
    provisional_job = provisional["job"] if provisional else None
    return {
        key: {
            "status": item.status,
            "char_count": item.char_count,
            "truncated": item.truncated,
            "message_count": item.message_count,
            "verified": _unverified_label(state, key, provisional_job) is None,
        }
        for key, item in items.items()
        if key in state.dispatches
    }


def _completed_stage_keys(state: WorkflowState) -> list[str]:
    return [
        key
        for key, record in state.dispatches.items()
        if record.result is not None and record.result.state == "completed"
    ]


def _unverified_response_keys(
    state: WorkflowState,
    responses: Mapping[str, AgentResponse] | None,
    provisional_job: str | None,
) -> list[str]:
    saved = responses or {}
    completed = set(_completed_stage_keys(state))
    return [
        key
        for key in state.dispatches
        if key in saved
        and key not in completed
        and saved[key].text
        and _unverified_label(state, key, provisional_job) is not None
    ]


def _stage_summary_text(state: WorkflowState, key: str) -> str | None:
    if key in state.workers:
        return state.workers[key].summary
    if key.startswith("correction:"):
        index = int(key.split(":", 1)[1]) - 1 if key.split(":", 1)[1].isdigit() else -1
        if 0 <= index < len(state.corrections):
            return state.corrections[index].summary
    if key == "reviewer" or key.startswith("reviewer:"):
        index = 0
        if ":" in key and key.split(":", 1)[1].isdigit():
            index = int(key.split(":", 1)[1]) - 1
        if 0 <= index < len(state.reviews):
            review = state.reviews[index]
            if review.findings:
                return "\n".join(dict.fromkeys([review.summary, *review.findings]))
            return review.summary
    if key.startswith("planner"):
        if state.advice and (not state.plan or key == "planner"):
            return state.advice.rationale
        if state.plan:
            return state.plan.rationale
    return None


def _is_planner_outcome(state: WorkflowState, key: str) -> bool:
    if not key.startswith("planner"):
        return False
    if state.advice is not None and state.plan is None:
        return True
    non_planner = [
        k for k in _completed_stage_keys(state) if not k.startswith("planner")
    ]
    return not non_planner


def _target_response_keys(
    state: WorkflowState, *, include_planner: bool = False
) -> list[str]:
    keys = _completed_stage_keys(state)
    selected = []
    for key in keys:
        if key.startswith("planner"):
            if include_planner or _is_planner_outcome(state, key):
                selected.append(key)
        else:
            selected.append(key)
    return selected


def _response_counts(
    state: WorkflowState,
    responses: Mapping[str, AgentResponse] | None,
    provisional_job: str | None,
) -> str | None:
    if state.dry_run:
        return None
    saved = responses or {}
    completed = _completed_stage_keys(state)
    unverified_keys = _unverified_response_keys(state, saved, provisional_job)
    if not completed and not unverified_keys:
        return None
    available = sum(
        1
        for key in completed
        if key in saved
        and saved[key].status == "available"
        and _unverified_label(state, key, provisional_job) is None
    )
    truncated = sum(
        1 for key in completed if key in saved and saved[key].status == "truncated"
    )
    invalid_completed = sum(
        1
        for key in completed
        if key in saved and _unverified_label(state, key, provisional_job) is not None
    )
    missing = len(completed) - available - truncated - invalid_completed
    if completed and available == len(completed) and not unverified_keys:
        return f"{available}/{len(completed)} saved"
    parts = []
    if available:
        parts.append(f"{available} saved")
    if truncated:
        parts.append(f"{truncated} truncated")
    if invalid_completed:
        parts.append(f"{invalid_completed} unverified")
    if unverified_keys:
        parts.append(f"{len(unverified_keys)} unverified")
    if missing:
        parts.append(f"{missing} unavailable/not saved")
    return ", ".join(parts)


def _verification_block(
    state: WorkflowState,
    diagnostics: dict,
    responses: Mapping[str, AgentResponse] | None,
    *,
    color: bool = False,
) -> list[str]:
    verification = diagnostics["verification_summary"]
    provisional = diagnostics["provisional"]
    provisional_job = provisional["job"] if provisional else None
    lines = [_style("Verification", "1", color=color)]
    if verification["original_workers"]:
        lines.append(
            f"  Worker-reported criteria     {verification['original_workers']}"
        )
    for key, tally in verification["accepted_corrections"].items():
        lines.append(f"  Accepted {key:<19} {tally}")
    if (
        not verification["original_workers"]
        and not verification["accepted_corrections"]
    ):
        lines.append("  Worker-reported criteria     None recorded")
    local_checks = [v for v in state.verification if v.source == "local"]
    lines.append(
        f"  Independent local checks     {_tally(local_checks)}"
        if local_checks
        else "  Independent local checks     None configured"
    )
    review_state = verification["formal_review"]
    review_checks = [v for v in state.verification if v.source == "reviewer"]
    review_label = {
        "not required": "Not performed",
        "undetermined": "Not performed",
        "outstanding": "Outstanding",
        "passed": f"Passed ({_tally(review_checks)})" if review_checks else "Passed",
        "failed": f"Failed ({_tally(review_checks)})" if review_checks else "Failed",
    }[review_state]
    lines.append(f"  Independent review           {review_label}")
    if verification["outstanding"]:
        lines.append(
            f"  Checks outstanding           {len(verification['outstanding'])}"
        )
    if counts := _response_counts(state, responses, provisional_job):
        lines.append(f"  Original responses           {counts}")
    return lines


def _format_response_section(
    state: WorkflowState,
    key: str,
    response: AgentResponse | None,
    provisional_job: str | None,
    *,
    verbose: bool = False,
    color: bool = False,
    width: int | None = None,
    quiet: bool = False,
    show_completion: bool = False,
) -> list[str]:
    """Render one stage deliverable using Rich Markdown without truncating content."""
    unverified = _unverified_label(state, key, provisional_job)
    name = stage_label(key)
    heading_title = f"{name} ({unverified})" if unverified else name
    if show_completion and not unverified:
        heading_title += " · COMPLETED"
    lines: list[str] = []

    if response is not None and response.text:
        clean_rendered = _render_markdown(response.text, width=width, color=color)
        heading_code = (
            "1;33"
            if unverified or response.status in ("truncated", "incomplete")
            else "1;36"
        )
        suffix = " (truncated)" if response.status == "truncated" else ""
        lines.append(
            _style(
                heading_title + suffix
                if quiet or (color and not verbose)
                else f"=== {heading_title}{suffix} ===",
                heading_code,
                color=color,
            )
        )
        if unverified and unverified != "provisional, unaccepted":
            lines.append(
                _style(
                    "Note: Authentic T3 response captured, but structured output was not validated. "
                    "Do not treat this as accepted workflow completion.",
                    "33",
                    color=color,
                )
            )
        lines.append(clean_rendered)
        if response.status == "truncated":
            detail = terminal_safe(sanitize(response.reason or "Retrieval bound hit."))
            lines.append(
                _style(
                    f"[Response truncated at {response.char_count:,} chars: {detail}]",
                    "33",
                    color=color,
                )
            )
        elif response.status == "incomplete":
            detail = terminal_safe(
                sanitize(response.reason or "Response may be incomplete.")
            )
            lines.append(_style(f"[Response incomplete: {detail}]", "33", color=color))
        elif verbose:
            line_count = len(response.text.splitlines())
            lines.append(
                _style(
                    f"--- End {name} ({response.char_count:,} chars, {line_count} lines) ---",
                    "2",
                    color=color,
                )
            )
        return lines

    reason = (
        terminal_safe(sanitize(response.reason))
        if response is not None and response.reason
        else "Not saved for this run."
    )
    status_label = response.status if response is not None else "unavailable"
    lines.append(_style(heading_title, "1;33", color=color))
    lines.append(f"Original T3 response {status_label}: {reason}")
    fallback = _stage_summary_text(state, key)
    if fallback is None and key == provisional_job:
        provisional = _provisional(state)
        fallback = provisional["summary"] if provisional else None
    if fallback:
        lines.append("Structured summary (from validated output):")
        lines.append(_render_markdown(fallback, width=width, color=color))
    return lines


@dataclass(frozen=True)
class _StageFrame:
    """Immutable snapshot for Rich's refresh thread."""

    header: str
    started: float
    spinner: Spinner
    rows: tuple[tuple[str, str], ...]
    stage: str
    event: str
    known: bool
    completed: int

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        now = console.get_time()
        minutes, seconds = divmod(int(max(0, now - self.started)), 60)
        elapsed = f"{minutes:02}:{seconds:02}"
        width = options.max_width
        total = len(self.rows)
        if self.header and console.height >= 6:
            yield Text(self.header, style="bold", no_wrap=True, overflow="ellipsis")
        if self.known and total > 1 and self.completed < total and width >= 32:
            stats = f"{self.completed}/{total} stages · {100 * self.completed // total}% · {elapsed}"
            meter = Table.grid(padding=(0, 1))
            if width >= len(stats) + 9:
                meter.add_column(width=min(22, width - len(stats) - 1))
                meter.add_column()
                meter.add_row(
                    ProgressBar(
                        total,
                        self.completed,
                        complete_style="cyan",
                        style="bright_black",
                    ),
                    Text(stats),
                )
                yield meter
            else:
                yield Text(stats)
        else:
            yield Text(f"Elapsed {elapsed}", style="dim")

        # Keep the active operation visible even in a short pane.
        limit = max(0, min(6, console.height - 6))
        finished = self.rows[: self.completed]
        pending = self.rows[self.completed :]
        visible = finished[-limit:] if limit else ()
        pad = min(
            18, width // 4, max((len(label) for label, _ in self.rows), default=0)
        )
        for label, model in visible:
            yield Text.assemble(
                ("✓ ", "green"),
                (f"{label:<{pad}}", "bold cyan"),
                "  ",
                model,
                no_wrap=True,
                overflow="ellipsis",
            )
        if self.event and self.event != "Completed":
            waiting = self.event.startswith("Waiting")
            line = Text("Ⅱ", "yellow") if waiting else self.spinner.render(now)
            line.append(f" {self.stage:<{pad}}  ", "bold cyan")
            line.append(
                self.event,
                "yellow" if waiting or "full-access" in self.event else "default",
            )
            yield line
        for label, _ in pending[: max(0, limit - len(visible))]:
            if label != self.stage:
                yield Text(
                    f"○ {label}  Pending",
                    style="dim",
                    no_wrap=True,
                    overflow="ellipsis",
                )


class StageProgress:
    """Render existing progress messages, with a plan only when already available."""

    def __init__(self, stream, *, verbose=False, recorded: WorkflowState | None = None):
        self.console = Console(
            file=stream,
            highlight=False,
            markup=False,
            no_color=not supports_color(stream),
        )
        self.verbose = verbose
        encoding = getattr(stream, "encoding", None) or "utf-8"
        self.unicode = encoding.lower().replace("-", "") in {"utf8", "utf8sig"}
        self.live = (
            supports_color(stream)
            and self.unicode
            and self.console.is_interactive
            and not self.console.legacy_windows
            and not verbose
        )
        self.display = None
        self.spinner = Spinner("dots", style="cyan", speed=0.32)
        self.started = None
        self.last = None
        self.number = 0
        self.stage = None
        self.header = ""
        self.models = {}
        self.done = {}
        self.planned = {}
        if recorded and not recorded.dry_run:
            self._resume(recorded)

    def _resume(self, recorded: WorkflowState):
        """Seed the timeline from the checkpoint the CLI already loaded."""
        self.header = terminal_safe(
            f"Strategist · {Path(recorded.request.project).name} · Resume"
        )
        # A completed receipt alone doesn't establish acceptance.
        accepted = set(recorded.workers)
        accepted.update(f"correction:{i + 1}" for i in range(len(recorded.corrections)))
        accepted.update(
            "reviewer" if i == 0 else f"reviewer:{i + 1}"
            for i in range(len(recorded.reviews))
        )
        if recorded.plan:
            self.planned = dict.fromkeys(
                terminal_safe(stage_label(f"worker:{item.id}"))
                for item in recorded.plan.ordered_workers()
            )
            if review_requested(recorded) and recorded.request.limits.reviews:
                self.planned["Reviewer"] = None
        for key, record in recorded.dispatches.items():
            label = terminal_safe(stage_label(key))
            selection = record.selection
            effort = _effort_label({o.id: o.value for o in selection.options})
            model = _model_name(selection.model)
            if effort:
                model += f" ({effort.capitalize()})"
            if record.runtime_mode == "full-access":
                model += " · full-access"
            self.models[label] = terminal_safe(model)
            if key in accepted or (
                key.startswith("planner")
                and recorded.plan
                and record.result
                and record.result.state == "completed"
                and not record.result.error
            ):
                self.done[label] = self.models[label]

    def __enter__(self):
        self.started = self.console.get_time()
        return self

    def __exit__(self, kind, *_):
        self.finish()
        if kind is KeyboardInterrupt and self.live:
            self.console.print("Interrupted", style="yellow")

    def finish(self):
        if self.display:
            self.display.stop()
            self.display = None

    def __call__(self, message):
        message = terminal_safe(message)
        stage, sep, event = message.partition(" · ")
        if not self.unicode:
            message = message.encode("ascii", "replace").decode()
            stage = stage.encode("ascii", "replace").decode()
            event = event.encode("ascii", "replace").decode()
        if not sep:
            self.finish()
            self.console.print(message)
            return
        if not self.verbose:
            if event.startswith("Selected ") or self.last == (stage, event):
                return
            if event == "Checking run status":
                if self.stage == stage:
                    return
                event = "Checking existing run"
        self.last = stage, event
        if stage == "Strategist":
            if not self.live:
                self.console.print(message)
                return
            self.header = message
            stage, event = "Workflow", "Preparing"
        if stage != self.stage:
            self.number += 1
            self.stage = stage
        if not self.live or self.console.is_dumb_terminal:
            line = Text(f"  {self.number:02}  {stage}", style="bold cyan")
            line.append(
                (" · " if self.unicode else " - ") + event,
                style="yellow"
                if "full-access" in event or "Waiting" in event
                else "default",
            )
            self.console.print(line, soft_wrap=True)
            return

        if event.startswith("Dispatching "):
            raw = event.removeprefix("Dispatching ")
            model, sep, details = raw.rpartition(" (")
            effort, comma, runtime = details.removesuffix(")").rpartition(", ")
            if comma:
                details = f"{effort.capitalize()}, {runtime})"
            self.models[stage] = _model_name(model) + sep + details if sep else raw
            event = self.models[stage]
        elif event == "Completed":
            self.done[stage] = self.models.get(stage, "")
        elif (
            event
            in {
                "Checking existing run",
                "Retrieving result",
                "Waiting for your response in T3",
            }
            and stage in self.models
        ):
            event += " · " + self.models[stage]
        if self.planned and stage.startswith(("Correction ", "Reviewer")):
            self.planned[stage] = None
        pending = [(name, "") for name in self.planned if name not in self.done]
        known = len(self.planned) > 1 and (
            stage in self.planned or stage == "Verification"
        )
        if self.started is None:
            self.started = self.console.get_time()
        frame = _StageFrame(
            self.header,
            self.started,
            self.spinner,
            (*self.done.items(), *pending),
            stage,
            event,
            known,
            len(self.done),
        )
        if self.display is None:
            self.display = Live(
                frame,
                console=self.console,
                refresh_per_second=4,
                transient=True,
                redirect_stdout=False,
                redirect_stderr=False,
            )
            self.display.start(refresh=True)
        else:
            self.display.update(frame, refresh=True)


def _model_name(model: str) -> str:
    slug = model.removeprefix("opencode-go/")
    family, _, version = slug.partition("-")
    brand = {
        "gpt": "GPT",
        "glm": "GLM",
        "gemini": "Gemini",
        "deepseek": "DeepSeek",
        "claude": "Claude",
        "kimi": "Kimi",
    }.get(family)
    if not brand or not version:
        return model
    separator = "-" if family in {"gpt", "glm"} else " "
    return brand + separator + version.replace("-", " ").title()


def _confirmed(record) -> bool:
    result = record.result
    return bool(
        result
        and (
            result.state in {"submitted", "completed", "needs_input", "failed"}
            or (result.thread and result.thread.run_id)
        )
    )


def _allocation(state, stages, *, verbose, color, width):
    """Use journal selections, never route candidates, for actual dispatch counts."""
    confirmed = [key for key, record in state.dispatches.items() if _confirmed(record)]
    rows = []
    groups = {}
    names = {}
    for item in stages.values():
        names.setdefault(_model_name(item["model"]), set()).add(
            (item["provider"] or item["instance"], item["model"])
        )
    for key in dict.fromkeys([*state.dispatches, *stages]):
        item = stages[key]
        model = item["model"]
        provider = item["provider"] or item["instance"]
        name = _model_name(model)
        if verbose or len(names[name]) > 1:
            name = f"{provider} / {model}"
        effort = _effort_label(item["options"])
        if effort:
            name += f" ({effort.capitalize()})"
        runtime = item["runtime"]
        if runtime == "full-access":
            name += " · Full Access"
        elif not runtime and key in confirmed and not verbose:
            name += " · runtime unknown"
        if verbose:
            name += f"  [{item['instance']}, {runtime or 'runtime unrecorded'}]"
        if key not in confirmed:
            label = (
                "Preview"
                if state.dry_run
                else "Unconfirmed"
                if key in state.dispatches
                else "Selected only"
            )
            rows.append((label, f"{key if verbose else stage_label(key)} · {name}"))
        elif verbose:
            rows.append((f"├─ {len(rows) + 1:02} {key}", name))
        else:
            role = key.split(":")[0]
            groups.setdefault(role, Counter())[name] += 1
    for role, models in groups.items():
        total = sum(models.values())
        label = {"worker": "Workers", "correction": "Corrections"}.get(
            role, role.capitalize()
        )
        count = f"{total} · " if role == "worker" or total > 1 else ""
        details = ", ".join(
            f"{n}× {name}" if n > 1 and len(models) > 1 else name
            for name, n in models.items()
        )
        rows.append((label, count + details))
    if not confirmed and state.overrides.model:
        effort = state.overrides.effort
        rows.append(
            ("Requested", state.overrides.model + (f" ({effort})" if effort else ""))
        )
    pad = max((len(label) for label, _ in rows), default=0)
    lines = []
    for label, value in rows:
        prefix = f"  {label:<{pad}}  "
        parts = textwrap.wrap(
            terminal_safe(value),
            max(16, width - len(prefix)),
            break_long_words=False,
            break_on_hyphens=False,
        )
        lines.append(
            _style(prefix, "36", color=color) + ("\n" + " " * len(prefix)).join(parts)
        )
    return len(confirmed), lines


def summary(
    state: WorkflowState,
    *,
    verbose: bool = False,
    quiet: bool = False,
    responses: Mapping[str, AgentResponse] | None = None,
    include_responses: bool = True,
    color: bool = False,
    width: int | None = None,
) -> str:
    state = _reporting_state(state)
    diagnostics = _diagnostics(state)
    verification = diagnostics["verification_summary"]
    provisional = diagnostics["provisional"]
    saved = responses or {}
    provisional_job = provisional["job"] if provisional else None
    lines: list[str] = []

    stage_items = selections(state)
    count, allocation = _allocation(
        state, stage_items, verbose=verbose, color=color, width=_terminal_width(width)
    )
    badge = _status_badge(state.status, blocked=bool(provisional), color=color)
    if not quiet:
        project = Path(state.request.project).name or state.request.project
        meta = [project]
        if state.difficulty is not None:
            meta.append(f"Difficulty {state.difficulty}")
        meta.append(f"{count} dispatch" + ("" if count == 1 else "es"))
        if not state.dry_run:
            meta.append(state.trust_mode)
        if state.status == "completed":
            badge = _style("✓", "32", color=color) + " " + badge
        header = " · ".join(meta)
        if len(header) + len(state.status) + 4 > _terminal_width(width):
            header = meta[0] + "\n  " + " · ".join(meta[1:])
        lines.append(badge + "  " + header)
        lines.extend(allocation)
        if verbose or state.status != "completed":
            lines.append(_style(f"Run  {state.run_id}", "2", color=color))
    elif state.status != "completed" or not include_responses:
        lines.append(f"{badge}  {state.run_id}")
    if quiet and any(
        r.runtime_mode == "full-access" for r in state.dispatches.values()
    ):
        lines.append("Runtime permission: Full Access")
    if diagnostics["preview"]:
        lines.append(diagnostics["preview"])
    if state.approval_id:
        lines.append(
            approval_summary(state, state.approval_id, state.reason, pending=True)
        )

    # Authentic user-facing agent results (completed + unverified captured responses)
    unverified_keys = _unverified_response_keys(state, saved, provisional_job)
    if include_responses and not state.dry_run:
        target_keys = _target_response_keys(state, include_planner=verbose)
        display_keys = [*target_keys, *unverified_keys]
        if display_keys:
            for key in display_keys:
                if lines:
                    lines.append("")
                lines.extend(
                    _format_response_section(
                        state,
                        key,
                        saved.get(key),
                        provisional_job,
                        verbose=verbose,
                        quiet=quiet,
                        show_completion=quiet
                        and key == display_keys[0]
                        and state.status == "completed",
                        color=color,
                        width=width,
                    )
                )
        elif state.summary:
            lines.append("")
            lines.append(_render_markdown(state.summary, width=width, color=color))
    elif not include_responses:
        # Concise operational status: show response availability without full text.
        if state.advice and state.advice.mode in ("clarify", "escalate"):
            lines.append("")
            lines.append(terminal_safe(sanitize(state.advice.rationale)))
        elif state.summary and state.dry_run:
            lines.append("")
            lines.append(terminal_safe(sanitize(state.summary)))
        completed = _completed_stage_keys(state)
        status_keys = [*completed, *unverified_keys]
        if quiet:
            status_keys = [
                key
                for key in status_keys
                if _unverified_label(state, key, provisional_job)
            ]
        if (
            status_keys
            and not verbose
            and all(
                key in saved
                and saved[key].status == "available"
                and not _unverified_label(state, key, provisional_job)
                for key in status_keys
            )
        ):
            lines.append(
                f"  Responses  {len(status_keys)}/{len(status_keys)} available"
            )
        elif status_keys and not state.dry_run:
            lines.append("")
            lines.append(_style("Responses", "1", color=color))
            for key in status_keys:
                resp = saved.get(key)
                label = stage_label(key)
                unver = _unverified_label(state, key, provisional_job)
                availability = resp.status if resp else "not saved"
                lines.append(
                    f"  {label}  {availability}" + (f" ({unver})" if unver else "")
                )
    elif state.summary and include_responses:
        lines.append("")
        lines.append(_render_markdown(state.summary, width=width, color=color))

    # Verification block
    if not quiet and (
        state.workers
        or state.verification
        or state.reviews
        or state.corrections
        or provisional
        or unverified_keys
    ):
        block = _verification_block(state, diagnostics, saved, color=color)
        if not include_responses and block[-1].startswith("  Original responses"):
            block.pop()
        if color:
            for i, row in enumerate(block[1:], 1):
                label, sep, value = row.strip().partition("  ")
                if sep:
                    block[i] = (
                        _style(f"  {label:<25}  ", "36", color=True) + value.strip()
                    )
        lines.extend(["", *block])
    elif quiet:
        for check in state.verification:
            if not check.passed and check.source == "local":
                lines.append(
                    terminal_safe(sanitize(f"Failed: {check.check} · {check.detail}"))
                )

    # Reviewer failure findings, notices, provisional block & warnings
    reviewer_shown_fallback = (
        include_responses
        and not state.dry_run
        and any(
            (key == "reviewer" or key.startswith("reviewer:"))
            and (key not in saved or not saved[key].text)
            for key in _target_response_keys(state, include_planner=verbose)
        )
    )
    if (
        verification["formal_review"] == "failed"
        and not verbose
        and not reviewer_shown_fallback
    ):
        for check in state.verification:
            if check.source == "reviewer" and not check.passed:
                lines.append("")
                lines.append(_style("Reviewer findings:", "1;31", color=color))
                lines.append(terminal_safe(sanitize(check.detail)))
    if diagnostics["criterion_notice"]:
        lines.append("")
        lines.append(diagnostics["criterion_notice"])
    if provisional:
        origin = "Recovered" if provisional["recovered"] else "Completed"
        lines.append("")
        lines.append(
            _style(
                f"Further progress blocked. {origin} {stage_label(provisional['job'])} (provisional)",
                "1;33",
                color=color,
            )
        )
        if "tally" in provisional:
            lines.append(
                f"Provisional evidence: {provisional['tally']}, "
                f"{len(provisional['missing'])} missing or disputed, "
                f"{provisional['excluded_claims']} excluded claims"
            )
        if changed := provisional.get("previously_passed"):
            lines.append(
                f"Check {len(changed)} previously passing criteria now reported as failed. "
                "The provisional verdicts do not replace earlier checks."
            )
        lines.append(terminal_safe(sanitize(provisional["reason"])))
        if verbose:
            lines.extend(_details(sanitize(provisional)))
    elif state.reason and not state.approval_id:
        lines.append("")
        lines.append(terminal_safe(sanitize(state.reason)))

    # Verbose diagnostics grouped cleanly AFTER the answer
    if verbose:
        lines.append("")
        lines.append(_style("=== DIAGNOSTICS ===", "1", color=color))
        lines.append(f"Project path: {state.request.project}")
        lines.append(f"Observation window: {state.approval_wait_seconds}s per dispatch")
        for key, item in stage_items.items():
            lines.append(f"  {key} Options: {item['options']}")
        for key, route in state.routes.items():
            lines.append(f"{key}  {route.explanation}")
            for rejected in route.rejected:
                lines.append(
                    f"  Excluded {rejected.model}: {rejected.admission.reason}"
                )
        for key, record in state.dispatches.items():
            result = record.result
            resp = saved.get(key)
            thread_note = (
                f" · thread={result.thread.thread_id}"
                if result and result.thread
                else ""
            )
            resp_note = (
                f" · response={resp.status} ({resp.char_count:,} chars)"
                if resp is not None
                else ""
            )
            lines.append(
                f"{key}  {result.state if result else 'intent only'}{thread_note}{resp_note}"
            )
        if state.verification:
            lines.append("Verification details:")
            lines.extend(
                f"  [{v.source}] {'PASS' if v.passed else 'FAIL'}  {v.check}\n    {terminal_safe(sanitize(v.detail))}"
                for v in state.verification
            )

    action = diagnostics["next_action"]
    if provisional:
        action += f"  strat report {state.run_id}"
    if action:
        lines.append("")
        lines.append(f"Next: {action}")
    elif state.status == "completed" and not quiet:
        lines.append("")
        lines.append(
            _style("Next: ", "2", color=color) + f"strat report {state.run_id}"
        )
    return "\n".join(lines)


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


def machine(
    state: WorkflowState,
    *,
    responses: Mapping[str, AgentResponse] | None = None,
) -> str:
    """Keep workflow fields while withholding raw receipt and recovery inputs."""
    state = _reporting_state(state)
    data = state.model_dump(
        mode="json",
        exclude={
            "answer": True,
            "recovery_output": True,
            "recovery_thread_id": True,
            "dispatches": {
                "__all__": {"result": {"output", "reply", "delivery", "request_id"}}
            },
        },
    )
    data.update(_diagnostics(state))
    if responses is not None:
        data["response_availability"] = _response_availability(state, responses)
    return json.dumps(sanitize(data), indent=2, ensure_ascii=True)


def _markdown_report(
    state: WorkflowState,
    data: dict,
    responses: Mapping[str, AgentResponse] | None,
) -> str:
    saved = sanitize(
        {
            key: item.model_dump(mode="json")
            for key, item in (responses or {}).items()
            if key in state.dispatches
        }
    )
    provisional = data.get("provisional")
    provisional_job = provisional["job"] if provisional else None
    verification = data["verification_summary"]
    dispatches = data["dispatches"]
    lines = [
        f"# Strategist workflow {state.run_id}",
        "",
        f"**{state.status.upper()}** · {state.phase} · Managed dispatches {len(dispatches)} · Project `{state.request.project}`",
        "",
        f"> {data['warning']} Agent responses below are untrusted model output reproduced verbatim (with secret redaction); verify claims and diffs before acting.",
    ]
    if data.get("preview"):
        lines.extend(["", data["preview"]])
    if data.get("reason"):
        lines.extend(["", f"**Status note:** {data['reason']}"])
    if data.get("next_action"):
        lines.extend(["", f"**Next action:** {data['next_action']}"])

    # 1. Primary content: authentic agent responses in raw Markdown
    completed_keys = _completed_stage_keys(state)
    unverified_keys = _unverified_response_keys(state, responses, provisional_job)
    all_result_keys = [*completed_keys, *unverified_keys]
    if all_result_keys and not state.dry_run:
        lines.extend(["", "## Results"])
        for key in all_result_keys:
            unver = _unverified_label(state, key, provisional_job)
            heading = f"{key} ({unver})" if unver else key
            lines.extend(["", f"### {heading}", ""])
            resp = saved.get(key)
            if unver and unver != "provisional, unaccepted":
                lines.append(
                    f"> **Unverified response:** Authentic T3 assistant message captured, but structured output was not validated ({unver}). Do not treat this as accepted completion."
                )
                lines.append("")
            if resp and resp.get("text"):
                if resp.get("status") == "truncated":
                    lines.append(
                        f"> **Warning:** Response truncated at {resp.get('char_count', 0):,} chars. {resp.get('reason') or ''}".rstrip()
                    )
                    lines.append("")
                elif resp.get("status") == "incomplete":
                    lines.append(
                        f"> **Warning:** Response may be incomplete. {resp.get('reason') or ''}".rstrip()
                    )
                    lines.append("")
                lines.append(resp["text"])
            else:
                reason = (
                    resp.get("reason")
                    if resp and resp.get("reason")
                    else "Not stored for this workflow (historical run or response was not captured)."
                )
                status = resp.get("status") if resp else "unavailable"
                lines.append(f"*Original T3 response {status}: {reason}*")
                fallback = _stage_summary_text(state, key)
                if fallback:
                    lines.extend(
                        [
                            "",
                            "**Validated structured summary:**",
                            "",
                            sanitize(fallback),
                        ]
                    )
    elif data.get("summary"):
        lines.extend(["", "## Summary", "", data["summary"]])

    # 2. Verification (clear separation, deduplicated criteria)
    lines.extend(["", "## Verification", ""])
    lines.extend(
        f"- {line.strip()}"
        for line in _verification_block(state, data, responses, color=False)[1:]
    )
    if data.get("criterion_notice"):
        lines.extend(["", f"> {data['criterion_notice']}"])
    if provisional:
        lines.extend(["", "### Provisional blocked result", "", *_details(provisional)])

    # Deduplicated acceptance criteria & worker verdicts
    origins = data.get("criterion_origins") or []
    correction_maps = [
        {c["criterion"]: c for c in corr.get("criteria", [])}
        for corr in data.get("corrections", [])
    ]
    if origins:
        lines.extend(["", "### Acceptance criteria and evidence", ""])
        for index, row in enumerate(origins, 1):
            criterion_text = row["criterion"]
            lines.append(f"{index}. **{criterion_text}**")
            for origin in row["origins"]:
                job_label = origin["job"]
                if "passed" in origin:
                    verdict = "PASS" if origin["passed"] else "FAIL"
                    evidence = origin.get("evidence", "")
                    lines.append(
                        f"   - `{job_label}` — **{verdict}** (worker-reported): {evidence}"
                    )
                else:
                    lines.append(f"   - `{job_label}` — pending/missing")
            for corr_idx, cmap in enumerate(correction_maps, 1):
                if criterion_text in cmap:
                    entry = cmap[criterion_text]
                    verdict = "PASS" if entry["passed"] else "FAIL"
                    lines.append(
                        f"   - `correction:{corr_idx}` — **{verdict}** (worker-reported): {entry['evidence']}"
                    )

    local_checks = [v for v in data.get("verification", []) if v["source"] == "local"]
    if local_checks:
        lines.extend(["", "### Independent local checks", ""])
        for check in local_checks:
            verdict = "PASS" if check["passed"] else "FAIL"
            lines.append(f"- **{verdict}** `{check['check']}` — {check['detail']}")

    reviews = data.get("reviews") or []
    if reviews:
        lines.extend(["", "### Independent reviews", ""])
        for idx, review in enumerate(reviews, 1):
            verdict = "PASSED" if review["passed"] else "FAILED"
            lines.append(f"- **Review {idx}: {verdict}** — {review['summary']}")
            for finding in review.get("findings") or []:
                lines.append(f"  - {finding}")
    elif verification["formal_review"] == "failed":
        lines.extend(["", "### Independent review findings", ""])
        for check in data.get("verification", []):
            if check["source"] == "reviewer" and not check["passed"]:
                lines.append(f"- {check['detail']}")

    # 3. Limitations
    lines.extend(["", "## Limitations", "", data["limitations"]])

    # 4. Original task
    lines.extend(["", "## Task", "", *_details(data["task"])])

    # 5. Execution metadata (compact)
    lines.extend(["", "## Execution metadata", ""])
    meta_rows = [
        ("Project", data["project"]),
        ("Initial difficulty", data["initial_difficulty"]),
        ("Difficulty", data["difficulty"]),
        ("Difficulty name", data["difficulty_name"]),
        ("Review policy", data["review_policy"]),
        ("Trust mode", data["trust_mode"]),
        ("Approval wait (s)", data["approval_wait_seconds"]),
        ("Progress", data["progress"]),
    ]
    for label, value in meta_rows:
        if value is not None:
            lines.append(f"- **{label}:** {value}")
    overrides = {
        key: value for key, value in data["overrides"].items() if value is not None
    }
    if overrides:
        lines.append(f"- **Overrides:** `{json.dumps(overrides, ensure_ascii=True)}`")
    if data.get("selections"):
        lines.extend(["", "### Models and dispatches", ""])
        for key in dict.fromkeys([*data["selections"], *dispatches]):
            sel = data["selections"].get(key) or {}
            disp = dispatches.get(key) or {}
            resp = saved.get(key)
            unver = _unverified_label(state, key, provisional_job)
            model_desc = (
                f"{sel.get('provider') or sel.get('instance')} / {sel.get('model')} ({sel.get('runtime') or 'unrecorded'})"
                if sel
                else "unrecorded"
            )
            outcome = disp.get("outcome", "none")
            if resp:
                resp_desc = (
                    f"{resp.get('status')} ({resp.get('char_count', 0):,} chars)"
                    + (f", {unver}" if unver else "")
                )
            else:
                resp_desc = "not stored"
            lines.append(
                f"- `{key}` — {model_desc} · outcome: {outcome} · response: {resp_desc}"
            )
            if disp.get("error"):
                lines.append(f"  - Error: {disp['error']}")
            if resp and resp.get("thread_id"):
                lines.append(
                    f"  - Source: thread `{resp['thread_id']}`, run `{resp.get('run_id')}`"
                    + (f", item `{resp['item_id']}`" if resp.get("item_id") else "")
                )
    if data.get("plan") and data["plan"].get("rationale"):
        lines.extend(
            ["", "### Plan rationale", "", *_details(data["plan"]["rationale"])]
        )
    if data.get("advice"):
        lines.extend(["", "### Planner advice", "", *_details(data["advice"])])
    return "\n".join(lines)


def report(
    state: WorkflowState,
    fmt: str,
    *,
    responses: Mapping[str, AgentResponse] | None = None,
) -> str:
    state = _reporting_state(state)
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
        **_diagnostics(state),
        warning="Reports may contain project-specific information. Review before public sharing.",
    )
    data = sanitize(data)
    if fmt == "json":
        if responses is not None:
            data["responses"] = sanitize(
                {
                    key: item.model_dump(mode="json")
                    for key, item in responses.items()
                    if key in state.dispatches
                }
            )
        return json.dumps(data, indent=2, ensure_ascii=True)
    return terminal_safe(_markdown_report(state, data, responses))
