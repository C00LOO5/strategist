"""Inspect models, preview routes, and manage local orchestration runs."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import yaml
from pydantic import ValidationError

from strategist import __version__, management, output
from strategist.adapters import t3_mcp
from strategist.adapters.codex import CodexAdapter
from strategist.adapters.quota import QuotaAdapter
from strategist.adapters.t3 import T3Adapter
from strategist.adapters.t3_catalog import T3Catalog
from strategist.configuration import active_registry, seconds
from strategist.discovery import admission_catalog, load_catalog
from strategist.graph.models import ExecutionPlan, WorkflowRequest, WorkflowState
from strategist.graph.planning import planner_spec, reviewer_spec
from strategist.graph.runner import (
    DEFAULT_DATABASE,
    WorkflowRunner,
    cancel_run,
    list_runs,
    run_responses,
    run_status,
)
from strategist.graph.workflow import WorkflowServices
from strategist.routing.registry import CONFIG_DIR, RoutingConfig, read_yaml
from strategist.routing.router import route
from strategist.schemas import AdapterError, QuotaSnapshot, TaskSpec


def _display(parser):
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument(
        "--json", action="store_true", help="Print structured JSON without progress."
    )
    flags.add_argument(
        "--quiet", action="store_true", help="Only show the outcome and next actions."
    )
    flags.add_argument(
        "--verbose",
        action="store_true",
        help="Include routing and verification details.",
    )


def _target(parser):
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("run_id", nargs="?")
    target.add_argument(
        "--latest",
        action="store_true",
        help="Select the most recently checkpointed matching workflow in this project.",
    )


class _Parser(argparse.ArgumentParser):
    # argparse uses this same class when creating nested subparsers.
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        # argparse normally echoes invalid values and unrecognized arguments.
        if message.startswith("argument "):
            message = message.split(":", 1)[0] + ": invalid argument. See --help."
        elif not message.startswith(
            ("the following arguments are required", "one of the arguments")
        ):
            message = "Invalid arguments. See --help."
        super().error(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="strat", description="Strategist local quota-aware coding orchestration"
    )
    parser.add_argument(
        "--version", action="version", version=f"Strategist {__version__}"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    models = commands.add_parser(
        "models", help="Discover, inspect, and configure model profiles."
    )
    management.add_commands(commands, models)
    grant = commands.add_parser("t3-access", help="Manage separate T3 launch consent.")
    grant.add_argument("mode", choices=["auto", "opencode-go"])
    grant.add_argument("action", choices=["login", "revoke"])

    discover = commands.add_parser(
        "discover", help="Print the T3 catalog and observed thread configurations."
    )
    discover.add_argument("--project", default=".")
    discover.add_argument(
        "--catalog", type=Path, default=CONFIG_DIR / "t3-catalog.json"
    )
    discover.add_argument(
        "--catalog-only",
        action="store_true",
        help="Read the catalog file without querying T3 threads.",
    )

    preview = commands.add_parser(
        "route", help="Preview a routing decision as JSON with no inference."
    )
    preview.add_argument(
        "--task", type=Path, required=True, help="Task YAML or JSON file."
    )
    preview.add_argument("--registry", type=Path)
    preview.add_argument(
        "--role",
        choices=("planner", "worker", "correction", "reviewer"),
        default="worker",
        help="Preview one job role. Review previews have no prior dispatch history.",
    )
    preview.add_argument(
        "--catalog", type=Path, help="Optional captured T3 capability catalog JSON."
    )
    quota = preview.add_mutually_exclusive_group()
    quota.add_argument(
        "--quota-json", type=Path, help="Read a saved quota snapshot for the preview."
    )
    quota.add_argument(
        "--refresh", action="store_true", help="Bypass the quota utility's cache once."
    )

    run = commands.add_parser(
        "run", help="Record a dry run or request controlled live execution."
    )
    run.add_argument(
        "prompt", nargs="?", help="Natural-language task. Use - for standard input."
    )
    inputs = run.add_mutually_exclusive_group()
    inputs.add_argument("--task", type=Path, help="Workflow request YAML or JSON file.")
    inputs.add_argument("--prompt-file", type=Path, help="UTF-8 task text file.")
    inputs.add_argument(
        "--stdin", action="store_true", help="Read task text from standard input."
    )
    run.add_argument(
        "--project",
        help="Target project directory. Defaults to the caller's directory.",
    )
    run.add_argument("--mode", choices=("auto", "direct", "delegated"))
    run.add_argument("--backend", choices=("t3", "codex"))
    run.add_argument("--plan", type=Path, help="Structured plan for a dry run.")
    run.add_argument(
        "--quota-json", type=Path, help="Saved quota snapshot for a dry run."
    )
    mode = run.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Preview without inference (default)."
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Authorize trusted live execution subject to admission checks.",
    )
    run.add_argument(
        "--strict", action="store_true", help="Require verified execution isolation."
    )

    preference = run.add_mutually_exclusive_group()
    preference.add_argument(
        "--unattended",
        dest="unattended",
        action="store_true",
        default=True,
        help="Use unattended observation (default 8h).",
    )
    preference.add_argument(
        "--interactive",
        dest="unattended",
        action="store_false",
        help="Use interactive observation (default 15m).",
    )
    resume = commands.add_parser(
        "resume", help="Continue a paused or interrupted workflow run."
    )
    _target(resume)
    run.add_argument(
        "--wait",
        metavar="DURATION",
        help="Approval continuation window per dispatch (e.g. 12h), not a total workflow timeout.",
    )
    for command in (run, preview):
        command.add_argument(
            "--difficulty",
            choices=list("012345"),
            help="Human-selected task difficulty (registry default 2), independent of risk.",
        )
        command.add_argument(
            "--provider",
            choices=management.GROUPS,
            help="Restrict every stage to this provider.",
        )
        command.add_argument(
            "--model",
            help="Pin implementation and correction workers to a model selector.",
        )
        command.add_argument(
            "--effort",
            help="Require this configured effort for workers and corrections.",
        )
    resume.add_argument(
        "--live",
        action="store_true",
        help="Explicitly resume a recorded live workflow.",
    )
    resume.add_argument(
        "--project", help="Scope --latest, or rebind an undispatched explicit ID."
    )
    resume.add_argument(
        "--approve", help="Exact pending approval ID shown in run status."
    )
    resume.add_argument(
        "--answer",
        help="Answer the pending planner question and permit one follow-up planning dispatch.",
    )
    resume.add_argument(
        "--thread-id", help="T3 thread ID discovered during reconciliation."
    )
    resume.add_argument(
        "--result",
        type=Path,
        help="Original structured T3 result JSON for reconciliation.",
    )

    for command in (run, resume):
        command.add_argument("--registry", type=Path)
        command.add_argument(
            "--catalog", type=Path, help="Current captured T3 capability catalog JSON."
        )

    status = commands.add_parser("status", help="Inspect a recorded workflow.")
    report = commands.add_parser(
        "report",
        help="Render a saved workflow without inference. Review before sharing.",
    )
    report.add_argument("--format", choices=("markdown", "json"), default="markdown")
    report.add_argument(
        "--output", type=Path, help="Write a new file instead of stdout."
    )
    for command in (status, report):
        _target(command)
        command.add_argument(
            "--project", help="Project root for --latest (default current directory)."
        )
    runs = commands.add_parser(
        "runs", help="List workflows by latest checkpoint first."
    )
    runs.add_argument("--limit", type=int)
    runs.add_argument(
        "--status",
        choices=("running", "paused", "failed", "cancelled", "completed", "dry_run"),
    )
    runs.add_argument("--project", help="Only show this project root.")
    for command in (run, resume, status, runs):
        _display(command)
    approve = commands.add_parser(
        "approve", help="Record the pending stage approval without dispatching."
    )
    approve.add_argument("run_id")
    _display(approve)
    approve.add_argument("--stage", help="Require this exact stage ID.")
    cancel = commands.add_parser(
        "cancel",
        help="Prevent further dispatches and report any provider termination evidence.",
    )
    cancel.add_argument("run_id")
    commands.add_parser(
        "install", help="Install the Windows user command from this checkout."
    )
    commands.add_parser(
        "uninstall", help="Remove the Windows user command installed by Strategist."
    )
    return parser


def _machine(args) -> bool:
    return args.json or (not sys.stdout.isatty() and not (args.verbose or args.quiet))


def _print_text(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(
            text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        )


def _show_run(
    state: WorkflowState,
    args,
    *,
    responses=None,
    include_responses: bool = True,
) -> int:
    if _machine(args):
        print(output.machine(state, responses=responses))
    else:
        _print_text(
            output.summary(
                state,
                verbose=args.verbose,
                quiet=args.quiet,
                responses=responses,
                include_responses=include_responses,
                color=output.supports_color(sys.stdout),
            )
        )
    return {"paused": 3, "failed": 1, "cancelled": 3}.get(state.status, 0)


def _stdin_text() -> str:
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:
        return sys.stdin.read().removeprefix("\ufeff")
    raw = stream.read()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode(sys.stdin.encoding or "utf-8")


def _request(args: argparse.Namespace) -> WorkflowRequest:
    if args.prompt is not None and (args.task or args.prompt_file or args.stdin):
        raise ValueError("Provide the task through exactly one input source.")
    if args.task:
        data = read_yaml(args.task)
        if not isinstance(data, dict):
            raise ValueError("The task file must contain a workflow request object.")
        data = {"project": str(Path.cwd()), **data}
    else:
        if args.prompt_file:
            text = args.prompt_file.read_text(encoding="utf-8-sig")
        elif (
            args.stdin
            or args.prompt == "-"
            or (args.prompt is None and not sys.stdin.isatty())
        ):
            text = _stdin_text()
        elif args.prompt is not None:
            text = args.prompt
        else:
            raise ValueError("Provide a prompt, --task, --prompt-file, or --stdin.")
        data = {
            "task": text,
            "project": str(Path.cwd()),
            "natural_language": True,
            "mode": "auto",
        }
    for key in ("project", "mode", "backend"):
        value = getattr(args, key)
        if value is not None:
            data[key] = value
    if args.difficulty is not None:
        data["difficulty"] = int(args.difficulty)
    return WorkflowRequest.model_validate(data)


def _history(project: str | None):
    root = Path(project).resolve() if project else None
    for state in list_runs(DEFAULT_DATABASE):
        saved = Path(state.request.project)
        if root is None or (saved.is_absolute() and saved.resolve() == root):
            yield state


def _workflow_commands(args: argparse.Namespace) -> int:
    if getattr(args, "latest", False):
        project = args.project or "."
        for state in _history(project):
            if args.command == "resume" and (
                state.status not in ("running", "paused")
                or state.dry_run != (not args.live)
            ):
                continue
            args.run_id = state.run_id
            args.project = None
            break
        else:
            raise ValueError(
                "No matching workflow in this project. Check strat runs --project ."
            )
    elif args.command in ("status", "report") and args.project:
        raise ValueError("--project requires --latest for status and report.")
    if args.command == "report":
        text = output.report(
            run_status(args.run_id, DEFAULT_DATABASE),
            args.format,
            responses=run_responses(args.run_id, DEFAULT_DATABASE),
        )
        if args.output:
            with args.output.open("x", encoding="utf-8") as file:
                print(text, file=file)
        else:
            _print_text(text)
        return 0
    if args.command == "status":
        _show_run(
            run_status(args.run_id, DEFAULT_DATABASE),
            args,
            responses=run_responses(args.run_id, DEFAULT_DATABASE),
            include_responses=False,
        )
        return 0
    if args.command == "runs":
        if args.limit is not None and args.limit < 1:
            raise ValueError("--limit must be positive.")
        history = [
            s
            for s in _history(args.project)
            if not args.status or s.status == args.status
        ][: args.limit]
        if not _machine(args):
            for state in history:
                print(
                    output.summary(state, verbose=True)
                    if args.verbose
                    else f"{state.run_id}  {state.status:<10}  {state.request.project}"
                )
            if not history and not args.quiet:
                print("No matching workflows.")
            return 0
        print(
            json.dumps(
                [
                    output.sanitize(
                        state.model_dump(
                            mode="json",
                            include={
                                "run_id",
                                "status",
                                "phase",
                                "dry_run",
                                "difficulty",
                                "trust_mode",
                                "summary",
                                "reason",
                            },
                        )
                    )
                    for state in history
                ],
                indent=2,
            )
        )
        return 0
    if args.command == "cancel":
        print(json.dumps(cancel_run(args.run_id, DEFAULT_DATABASE), indent=2))
        return 0

    quota_path: Path | None = getattr(args, "quota_json", None)
    if (
        getattr(args, "live", False)
        and args.command == "run"
        and (args.plan is not None or quota_path is not None)
    ):
        raise ValueError(
            "Supplied plans and saved quota files are only available for dry runs."
        )

    def quotas() -> QuotaSnapshot:
        if quota_path is not None:
            return QuotaSnapshot.model_validate_json(
                quota_path.read_text(encoding="utf-8-sig")
            )
        return QuotaAdapter().snapshot()

    def registry() -> RoutingConfig:
        return RoutingConfig.load(active_registry(getattr(args, "registry", None)))

    def catalog() -> T3Catalog | None:
        path = getattr(args, "catalog", None)
        if getattr(args, "live", False):
            config = registry()
            return admission_catalog(config.policy, path, config)
        return load_catalog(path)

    recorded = (
        None if args.command == "run" else run_status(args.run_id, DEFAULT_DATABASE)
    )
    request = _request(args) if recorded is None else recorded.request
    adapter = CodexAdapter() if request.backend == "codex" else T3Adapter()

    timeline = output.StageProgress(sys.stderr, verbose=args.verbose, recorded=recorded)

    def progress(message: str) -> None:
        if args.command != "approve" and not args.quiet and not _machine(args):
            timeline(message)

    runner = WorkflowRunner(
        WorkflowServices(registry, quotas, catalog, adapter, progress=progress),
        DEFAULT_DATABASE,
    )
    if args.command == "run":
        plan = ExecutionPlan.model_validate(read_yaml(args.plan)) if args.plan else None
        overrides = management.overrides(
            args, registry(), request.spec or TaskSpec(category="general")
        )
        wait = seconds(args.wait) if args.wait is not None else None
        if wait is not None and wait > 86400:
            raise ValueError("--wait must be between 0 and 86400 seconds.")
        with timeline:
            result_state = runner.start(
                request,
                overrides=overrides,
                wait=wait,
                dry_run=not args.live,
                unattended=args.unattended,
                plan=plan,
                trust_mode="strict" if args.strict else "trusted",
            )
        return _show_run(
            result_state,
            args,
            responses=run_responses(result_state.run_id, DEFAULT_DATABASE),
        )
    if args.command == "approve":
        assert recorded is not None
        if (
            recorded.approval_id
            and recorded.approval_id.startswith("difficulty:")
            and not args.stage
        ):
            raise ValueError(
                f"Explicitly authorize the difficulty change with --stage {recorded.approval_id}."
            )
        stage = args.stage or recorded.approval_id
        if stage is None:
            raise ValueError("The run has no pending stage approval.")
        approved = runner.approve(args.run_id, stage)
        if _machine(args):
            print(output.machine(approved))
        else:
            print(output.approval_summary(approved, stage, recorded.reason))
            if args.verbose:
                print(output.summary(approved, verbose=True))
        return 0

    if args.latest:
        print(
            f"Resolved workflow {args.run_id} in {request.project!a}", file=sys.stderr
        )
    recovery = (
        json.loads(args.result.read_text(encoding="utf-8-sig")) if args.result else None
    )
    with timeline:
        result_state = runner.resume(
            args.run_id,
            live=args.live,
            approve=args.approve,
            answer=args.answer,
            recovery_thread_id=args.thread_id,
            recovery_output=recovery,
            project=args.project,
        )
    return _show_run(
        result_state,
        args,
        responses=run_responses(result_state.run_id, DEFAULT_DATABASE),
    )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "t3-access":
            t3_mcp.manage_launch_grant(args.mode, revoke=args.action == "revoke")
            return 0
        if args.command in (
            "run",
            "resume",
            "status",
            "runs",
            "approve",
            "cancel",
            "report",
        ):
            return _workflow_commands(args)
        if args.command == "config" and args.action not in ("show", "validate"):
            return management.policy_command(args)
        if args.command in ("install", "uninstall"):
            from strategist.windows import install, uninstall

            print(install() if args.command == "install" else uninstall())
            return 0
        if args.command == "models" and args.action is not None:
            return management.model_command(args)
        if args.command == "providers":
            return management.provider_command(args)
        if args.command == "quota":
            return management.quota_command(args)
        if args.command == "doctor":
            return management.doctor(args)
        if args.command == "discover":
            catalog = T3Catalog.from_file(args.catalog)
            live = (
                None if args.catalog_only else T3Adapter().discover_models(args.project)
            )
            print(
                json.dumps(
                    {
                        "catalog": catalog.model_dump(mode="json", by_alias=True),
                        "threads": live.model_dump(mode="json")
                        if live is not None
                        else None,
                    },
                    indent=2,
                )
            )
            return 0

        registry_path = active_registry(getattr(args, "registry", None))
        registry = RoutingConfig.load(registry_path)
        if args.command == "config" and args.action == "validate":
            print(
                json.dumps(
                    {
                        "valid": True,
                        "registry": str(registry_path),
                        "models": len(registry.models),
                    },
                    indent=2,
                )
            )
            return 0
        if args.command == "config":
            print(registry.model_dump_json(indent=2, ensure_ascii=True))
            return 0
        if args.command == "models":
            print(registry.model_dump_json(indent=2, ensure_ascii=True))
            return 0

        task = TaskSpec.model_validate(read_yaml(args.task))
        difficulty = (
            int(args.difficulty)
            if args.difficulty is not None
            else registry.policy.default_difficulty
        )
        worker = args.role in ("worker", "correction")
        if not worker and (args.model or args.effort):
            raise ValueError(
                "--model and --effort apply only to workers and corrections."
            )
        if args.role == "planner":
            task = planner_spec(task)
        elif args.role == "reviewer":
            task = reviewer_spec(task)
        overrides = management.overrides(args, registry, task)
        registry = overrides.scoped(registry, task, worker=worker)
        catalog = load_catalog(args.catalog)

        def preview(snapshot):
            return route(
                task,
                registry,
                snapshot,
                registry.policy,
                role=args.role,
                preset=registry.preset(difficulty),
                catalog=catalog,
                require_available=bool(args.provider or args.model or args.effort)
                and catalog is not None,
            )

        decision = preview(None)
        if args.quota_json is not None:
            quota = QuotaSnapshot.model_validate_json(
                args.quota_json.read_text(encoding="utf-8-sig")
            )
            decision = preview(quota)
        elif decision.refresh_providers or args.refresh:
            try:
                quota = QuotaAdapter().snapshot(refresh=args.refresh)
            except AdapterError as exc:
                decision.warnings.append(f"Quota query failed ({exc.error.kind}).")
            else:
                decision = preview(quota)
        decision.difficulty = difficulty
        decision.warnings.append(
            "Routing preview only. Project registration and live launch grants were not checked."
        )
        if not registry.presets and not worker:
            decision.warnings.append(
                "This registry has no presets. Using ordinary role priorities."
            )
        print(decision.model_dump_json(indent=2, ensure_ascii=True))
        return 0 if decision.status == "selected" else 3
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_context=False)[0]
        # Unknown keys may themselves be private. Keep only the schema location.
        path = issue["loc"]
        if issue["type"] == "extra_forbidden":
            path = path[:-1]
        fields = []
        for part in path:
            if fields and fields[-1] in ("providers", "allowed_options"):
                break
            fields.append(str(part))
        location = ".".join(fields) or exc.title
        detail = (
            "Check the field requirements."
            if issue["type"] in ("value_error", "json_invalid")
            else issue["msg"]
        )
        message = f"Invalid {location} ({issue['type']}). {detail}"
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        message = "Invalid YAML" + (
            f" at line {mark.line + 1}, column {mark.column + 1}." if mark else "."
        )
    except json.JSONDecodeError as exc:
        message = f"Invalid JSON at line {exc.lineno}, column {exc.colno}."
    except UnicodeError:
        message = "Text encoding error. Use UTF-8 input and output."
    except (OSError, sqlite3.Error) as exc:
        message = f"{type(exc).__name__}. Check file paths, access and storage."
    except (t3_mcp.CatalogError, ValueError) as exc:
        message = str(exc)
    print(f"strat: {output.sanitize(message)}", file=sys.stderr)
    return 2
