"""Offline difficulty preference management. Admission remains in the router."""

import argparse
import sys
from difflib import unified_diff

from strategist import configuration
from strategist.routing.registry import (
    EFFORT_OPTIONS,
    DifficultyPreset,
    ModelEntry,
    PresetCandidate,
    RoutingConfig,
    parse_difficulty,
)

ROLES = {"planner": "reasoning", "reviewer": "review"}
REVIEWS = ("on_request", "complex")
ACTIONS = {
    "primary": "Replace the primary model and effort.",
    "add": "Append a fallback model and effort.",
    "remove": "Remove a fallback by position (2 or higher).",
    "move": "Move a fallback to another fallback position.",
    "effort": "Set effort by position (1 is primary).",
    "review": "Set review preference within the shipped safety floor.",
    "reset": "Restore one level or --all from shipped presets.",
    "edit": "Edit one level in a terminal and preview changes before saving.",
}


def add_commands(parser, flags):
    parser.description = (
        "Show all presets, inspect a level (0-5) or edit local preferences."
    )
    parser.set_defaults(operation=None, level=None)
    commands = parser.add_subparsers(metavar="LEVEL|ACTION")
    for level in range(6):
        cmd = commands.add_parser(str(level), help=f"Show level {level}.")
        flags(cmd)
        cmd.set_defaults(level=level)
    for action, help_text in ACTIONS.items():
        cmd = commands.add_parser(action, help=help_text, description=help_text)
        cmd.set_defaults(operation=action)
        flags(cmd)
        if action == "reset":
            target = cmd.add_mutually_exclusive_group(required=True)
            target.add_argument("level", nargs="?", type=parse_difficulty)
            target.add_argument("--all", action="store_true")
            continue
        cmd.add_argument("level", type=parse_difficulty)
        if action == "review":
            cmd.add_argument("preference", choices=REVIEWS)
        elif action != "edit":
            cmd.add_argument("role", choices=ROLES)
            if action in ("primary", "add"):
                cmd.add_argument(
                    "model", help="Unique model name or provider:instance:model"
                )
            else:
                cmd.add_argument("position", type=int)
            if action == "move":
                cmd.add_argument("destination", type=int)
            if action in ("primary", "add", "effort"):
                cmd.add_argument("effort")


def describe(preset: DifficultyPreset) -> str:
    lines = [
        f"{preset.level} {preset.name} | {preset.description} | review {preset.review}"
    ]
    for role in ROLES:
        lines.append(f"  {role}")
        for i, c in enumerate(preset.choices(role), 1):
            label = "primary" if i == 1 else "fallback"
            lines.append(
                f"    {i} {label} {c.provider}:{c.instance}:{c.model} ({c.effort})"
            )
    return "\n".join(lines)


def _efforts(model: ModelEntry) -> list[str]:
    key = EFFORT_OPTIONS.get(model.provider)
    return (
        [v for v in model.allowed_options.get(key, []) if isinstance(v, str)]
        if key
        else []
    )


def _entry(config, candidate):
    for entry in config.models:
        if candidate.matches(entry):
            return entry
    raise ValueError(
        f"Unregistered candidate {candidate.provider}:{candidate.instance}:{candidate.model}."
    )


def _warning(config, entry):
    reasons = []
    if not entry.enabled or not config.providers.get(entry.provider, True):
        reasons.append("disabled")
    if not entry.billing_verified:
        reasons.append("billing unconfirmed")
    return ", ".join(reasons)


def _validate(config, preset, default):
    if default.review == "complex" and preset.review != "complex":
        raise ValueError(
            f"Level {preset.level} requires the complex review preference."
        )
    for role, capability in ROLES.items():
        for candidate in preset.choices(role):
            entry = _entry(config, candidate)
            if capability not in entry.capabilities:
                raise ValueError(f"{entry.model} lacks {capability} for {role}.")
            efforts = _efforts(entry)
            if candidate.effort not in efforts:
                raise ValueError(
                    f"Unsupported effort for {entry.model}. Registered choices: {', '.join(efforts) or 'none'}."
                )


def _index(position: int, choices, *, primary=False):
    first = 1 if primary else 2
    if len(choices) < first:
        raise ValueError("No fallbacks. Add a fallback first.")
    if not first <= position <= len(choices):
        raise ValueError(f"Use a position from {first} to {len(choices)}.")
    return position - 1


def _change(preset, args, model, default, config):
    """Apply one command to a copy so a rejected edit leaves the draft intact."""
    draft = preset.model_copy(deep=True)
    action = args.operation
    if action == "reset":
        draft = default.model_copy(deep=True)
    elif action == "review":
        draft.review = args.preference
    else:
        choices = draft.choices(args.role)
        if action in ("primary", "add"):
            candidate = PresetCandidate(
                provider=model.provider,
                instance=model.provider_instance_id,
                model=model.model,
                effort=args.effort,
            )
            others = choices[1:] if action == "primary" else choices
            if any(c.matches(model) for c in others):
                raise ValueError(
                    "Duplicate candidate. Remove the existing fallback before promoting it."
                )
            if action == "primary":
                choices[0] = candidate
            else:
                choices.append(candidate)
        else:
            index = _index(args.position, choices, primary=action == "effort")
            if action == "effort":
                choices[index].effort = args.effort
            elif action == "remove":
                choices.pop(index)
            elif action == "move":
                destination = _index(args.destination, choices)
                choices.insert(destination, choices.pop(index))
    _validate(config, draft, default)
    return draft


def _ask(prompt):
    answer = input(prompt + " > ").strip()
    if answer.lower() in ("discard", "q"):
        raise EOFError
    return answer


def _number(prompt):
    value = _ask(prompt)
    if not value.isascii() or not value.isdecimal():
        raise ValueError("Enter a number.")
    return int(value)


def _pick(prompt, choices):
    if not choices:
        raise ValueError("No registered choices for this role.")
    for i, label in enumerate(choices, 1):
        print(f"  {i} {label}")
    return _index(_number(prompt), choices, primary=True)


def _prompt(action, config, preset, default):
    args = argparse.Namespace(operation=action)
    model = None
    if action == "review":
        options = ("complex",) if default.review == "complex" else REVIEWS
        args.preference = options[_pick("Review preference", options)]
    elif action != "reset":
        args.role = list(ROLES)[_pick("Role", ROLES)]
        choices = preset.choices(args.role)
        if action in ("primary", "add"):
            models = [
                m
                for m in config.models
                if ROLES[args.role] in m.capabilities and _efforts(m)
            ]
            labels = [
                f"{m.provider}:{m.provider_instance_id}:{m.model}  {_warning(config, m)}"
                for m in models
            ]
            model = models[_pick("Registered model", labels)]
        else:
            args.position = _number("Candidate position")
            if action == "move":
                args.destination = _number("New fallback position")
            elif action == "effort":
                model = _entry(
                    config, choices[_index(args.position, choices, primary=True)]
                )
        if model:
            efforts = _efforts(model)
            args.effort = efforts[_pick("Effort", efforts)]
    return args, model


def _edit(config, original, default):
    draft = original
    try:
        while True:
            print(describe(draft))
            action = _ask(
                "primary / add / remove / move / effort / review / reset / save / discard"
            ).lower()
            if action == "save":
                if draft == original:
                    print("Nothing changed.")
                    return None
                print("Pending changes")
                print(
                    "\n".join(
                        unified_diff(
                            describe(original).splitlines(),
                            describe(draft).splitlines(),
                            "saved",
                            "draft",
                            lineterm="",
                            n=1,
                        )
                    )
                )
                if _ask("Type yes to save").lower() == "yes":
                    return draft
                continue
            if action not in ACTIONS or action == "edit":
                print("Choose a listed action. Enter discard at any prompt to exit.")
                continue
            try:
                args, model = _prompt(action, config, draft, default)
                draft = _change(draft, args, model, default, config)
            except ValueError as exc:
                print(exc)
    except (KeyboardInterrupt, EOFError):
        print("\nDiscarded. No changes written.")
        return None


def update(
    args, config: RoutingConfig, model: ModelEntry | None
) -> RoutingConfig | None:
    path = getattr(args, "registry", None)
    if (
        path or configuration.LOCAL_REGISTRY
    ).resolve() == configuration.DEFAULT_REGISTRY.resolve():
        raise ValueError(
            "Shipped defaults are read-only. Omit --registry or use a local copy."
        )
    defaults = RoutingConfig.load(configuration.DEFAULT_REGISTRY)
    if args.operation == "reset" and args.all:
        proposed = defaults.presets
    else:
        original = config.preset(args.level)
        default = defaults.preset(args.level)
        if not original:
            raise ValueError(
                "No presets. Use strat config presets reset --all to install shipped presets."
            )
        if args.operation == "edit":
            if (
                getattr(args, "json", False)
                or not sys.stdin.isatty()
                or not sys.stdout.isatty()
            ):
                raise ValueError(
                    "Use an interactive terminal without --json or see strat config presets --help for scripted edits."
                )
            draft = _edit(config, original, default)
            if draft is None:
                return None
        else:
            draft = _change(original, args, model, default, config)
        proposed = [draft if p.level == args.level else p for p in config.presets]

    warnings = set()
    for preset in proposed:
        _validate(config, preset, defaults.preset(preset.level))
        if args.level is None or preset.level == args.level:
            for candidate in preset.planner + preset.reviewer:
                warning = _warning(config, _entry(config, candidate))
                if warning:
                    warnings.add(
                        f"{candidate.provider}:{candidate.instance}:{candidate.model} ({warning})"
                    )

    def commit(current):
        if current != config:
            raise ValueError(
                "Registry changed during editing. Reopen it and reapply your changes."
            )
        current.presets = proposed

    saved = configuration.edit_registry(path, commit)
    for warning in sorted(warnings):
        print(f"Warning: {warning}", file=sys.stderr)
    print(
        "Live quota and catalog availability were not checked. Dispatch requires current evidence.",
        file=sys.stderr,
    )
    return saved
