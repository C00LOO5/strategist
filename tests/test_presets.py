"""Preset changes use disposable registries and offline routing evidence."""

import json
import sys

import pytest
from test_difficulty import KIMI, SOL, SOL61, choose, quota

from strategist import cli, configuration
from strategist.graph.models import WorkflowRequest, WorkflowState
from strategist.graph.planning import review_requested
from strategist.routing.registry import RoutingConfig
from strategist.schemas import TaskSpec


def command(path, *args):
    return cli.main(["config", "presets", *args, "--registry", str(path)])


def terminal(monkeypatch, *replies):
    answers = iter(replies)

    def respond(prompt):
        print(prompt)
        answer = next(answers)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr("builtins.input", respond)
    for stream in (sys.stdin, sys.stdout):
        monkeypatch.setattr(stream, "isatty", lambda: True)


def test_order_and_reset_scopes(confirmed_registry, capsys):
    path = confirmed_registry
    configuration.update_policy(path, "default_difficulty", "1")
    configuration.update_policy(path, "quality_at", "60")
    before = RoutingConfig.load(path)
    assert command(path, "primary", "3", "planner", SOL61, "medium", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {
        "default_difficulty": 1,
        "presets": [RoutingConfig.load(path).preset(3).model_dump()],
    }
    assert data["presets"][0]["planner"][0] == {
        "provider": "codex",
        "instance": "codex",
        "model": SOL61,
        "effort": "medium",
    }
    assert command(path, "add", "3", "planner", SOL, "low") == 0
    assert command(path, "move", "3", "planner", "5", "2") == 0
    assert command(path, "effort", "3", "planner", "2", "high") == 0
    assert command(path, "remove", "3", "planner", "3") == 0
    assert command(path, "review", "2", "complex") == 0
    edited = RoutingConfig.load(path)
    assert edited.preset(3).planner[1:] == [
        before.preset(3).planner[0],
        *before.preset(3).planner[2:],
    ]
    assert edited.preset(3).planner[0].model == SOL61
    assert edited.preset(2).review == "complex"
    assert command(path, "reset", "3") == 0
    single = RoutingConfig.load(path)
    assert single.preset(3) == before.preset(3)
    assert single.preset(2) == edited.preset(2)
    assert command(path, "reset", "--all") == 0
    assert RoutingConfig.load(path) == before


@pytest.mark.parametrize(
    "args,expected",
    [
        ("add 3 reviewer gpt-6-luna high", "lacks review"),
        ("primary 3 planner opencode-go/mimo-v2.6-flash high", "lacks reasoning"),
        ("primary 3 planner missing low", "not found"),
        ("add 3 planner gpt-6.2-sol high", "Duplicate"),
        ("primary 3 reviewer gpt-6.2-sol medium", "Duplicate"),
        ("effort 3 reviewer 1 medium", "Unsupported effort"),
        ("add 3 planner gpt-6-luna fake", "Unsupported effort"),
        ("move 3 planner 2 1", "position"),
        ("remove 3 reviewer 1", "position"),
        ("effort 3 planner 0 high", "position"),
        ("review 4 on_request", "complex"),
        ("review 5 on_request", "complex"),
    ],
)
def test_bad_edits_do_not_write(confirmed_registry, capsys, args, expected):
    before = confirmed_registry.read_bytes()
    assert command(confirmed_registry, *args.split()) == 2
    assert expected in capsys.readouterr().err
    assert confirmed_registry.read_bytes() == before


@pytest.mark.parametrize(
    "args", ["reset 3 --all", "reset", "review 2 off", "edit 6", "review 03 complex"]
)
def test_invalid_syntax(confirmed_registry, args):
    before = confirmed_registry.read_bytes()
    with pytest.raises(SystemExit) as exc:
        command(confirmed_registry, *args.split())
    assert exc.value.code == 2
    assert confirmed_registry.read_bytes() == before


def test_resolve_ambiguous_names_and_protect_last_candidate(confirmed_registry):
    path = confirmed_registry
    config = RoutingConfig.load(path)
    model = next(m for m in config.models if m.model == SOL61)
    config.models.append(model.model_copy(update={"provider_instance_id": "second"}))
    config.preset(3).planner = config.preset(3).planner[:1]
    path.write_text(config.model_dump_json(), encoding="utf-8")
    assert command(path, "primary", "3", "planner", SOL61, "high") == 2
    assert command(path, "remove", "3", "planner", "1") == 2
    assert RoutingConfig.load(path) == config
    assert (
        command(path, "primary", "3", "planner", f"codex:second:{SOL61}", "high") == 0
    )
    assert RoutingConfig.load(path).preset(3).planner[0].instance == "second"


def test_public_copy_and_legacy_registry(
    capsys, confirmed_registry, monkeypatch, tmp_path
):
    default = tmp_path / "bundled.yaml"
    default.write_bytes(configuration.DEFAULT_REGISTRY.read_bytes())
    monkeypatch.setattr(configuration, "DEFAULT_REGISTRY", default)
    original = default.read_bytes()
    assert command(default, "reset", "--all") == 2
    assert cli.main(["config", "presets", "review", "3", "complex"]) == 0
    err = capsys.readouterr().err
    assert "disabled" in err and "billing unconfirmed" in err and "quota" in err
    fresh = RoutingConfig.load(configuration.LOCAL_REGISTRY)
    assert fresh.models == RoutingConfig.load(default).models
    assert choose(fresh, 3).selected is None
    assert default.read_bytes() == original
    config = RoutingConfig.load(confirmed_registry)
    config.presets = []
    confirmed_registry.write_text(config.model_dump_json(), encoding="utf-8")
    assert command(confirmed_registry, "reset", "3") == 2
    assert command(confirmed_registry, "reset", "--all") == 0
    assert (
        RoutingConfig.load(confirmed_registry).presets
        == RoutingConfig.load(default).presets
    )


def test_atomic_replace_failure(confirmed_registry, monkeypatch):
    original = confirmed_registry.read_bytes()

    def fail(source, destination):
        assert destination == confirmed_registry
        assert RoutingConfig.load(source).preset(2).review == "complex"
        raise OSError("no space")

    monkeypatch.setattr(configuration.os, "replace", fail)
    assert command(confirmed_registry, "review", "2", "complex") == 2
    assert confirmed_registry.read_bytes() == original


def test_empty_list_cannot_be_saved(confirmed_registry):
    config = RoutingConfig.load(confirmed_registry)
    config.preset(3).reviewer.clear()
    confirmed_registry.write_text(config.model_dump_json(), encoding="utf-8")
    before = confirmed_registry.read_bytes()
    assert command(confirmed_registry, "review", "3", "complex") == 2
    assert confirmed_registry.read_bytes() == before


def test_editor_reset(confirmed_registry, monkeypatch):
    original = RoutingConfig.load(confirmed_registry)
    assert command(confirmed_registry, "review", "3", "complex") == 0
    terminal(monkeypatch, "reset", "save", "yes")
    assert command(confirmed_registry, "edit", "3") == 0
    assert RoutingConfig.load(confirmed_registry) == original


def test_editor_save(confirmed_registry, monkeypatch, capsys):
    path = confirmed_registry
    original = RoutingConfig.load(path)
    terminal(
        monkeypatch,
        "review",
        "2",
        "reset",
        "primary",
        "1",
        "5",
        "2",
        "add",
        "1",
        "3",
        "1",
        "move",
        "1",
        "5",
        "2",
        "remove",
        "1",
        "3",
        "effort",
        "2",
        "1",
        "2",
        "review",
        "2",
        "save",
        "no",
        "save",
        "yes",
    )
    assert command(path, "edit", "3") == 0
    output = capsys.readouterr().out
    for part in [
        "1 primary",
        "2 fallback",
        "Registered model",
        "codex:codex:",
        "Pending changes",
        "-3 Hard",
        "+3 Hard",
    ]:
        assert part in output
    changed = RoutingConfig.load(path).preset(3)
    assert [(c.model, c.effort) for c in changed.planner[:2]] == [
        (SOL61, "medium"),
        (SOL, "low"),
    ]
    assert changed.planner[2:] == original.preset(3).planner[2:]
    assert changed.reviewer[0].effort == "low"
    assert changed.review == "complex"


@pytest.mark.parametrize("stop", ["discard", KeyboardInterrupt(), EOFError()])
def test_editor_discard_at_confirmation(confirmed_registry, monkeypatch, stop):
    before = confirmed_registry.read_bytes()
    terminal(monkeypatch, "review", "2", "save", stop)
    assert command(confirmed_registry, "edit", "3") == 0
    assert confirmed_registry.read_bytes() == before


def test_editor_conflict(confirmed_registry, monkeypatch, capsys):
    terminal(monkeypatch)
    answers = iter(["review", "2", "save", "yes"])

    def respond(prompt):
        if "yes" in prompt:
            configuration.update_policy(confirmed_registry, "default_difficulty", "5")
        return next(answers)

    monkeypatch.setattr("builtins.input", respond)
    assert command(confirmed_registry, "edit", "3") == 2
    assert "Registry changed" in capsys.readouterr().err
    after = RoutingConfig.load(confirmed_registry)
    assert (
        after.policy.default_difficulty == 5 and after.preset(3).review == "on_request"
    )


def test_non_terminal(confirmed_registry, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert command(confirmed_registry, "edit", "3") == 2
    assert "strat config presets --help" in capsys.readouterr().err
    terminal(monkeypatch)
    assert command(confirmed_registry, "edit", "3", "--json") == 2


def test_custom_preferences_and_snapshot(confirmed_registry):
    path = confirmed_registry
    before = RoutingConfig.load(path)
    state = WorkflowState(
        run_id="offline",
        dry_run=True,
        difficulty=3,
        preset=before.preset(3),
        request=WorkflowRequest(
            task="example",
            project=".",
            mode="auto",
            spec=TaskSpec(category="coding", risk="high"),
        ),
    )
    snapshot = state.model_dump_json()
    assert review_requested(state)
    for role, original in [("planner", SOL), ("reviewer", KIMI)]:
        assert choose(before, 3, role).selected.selection.model == original
        assert command(path, "primary", "3", role, SOL61, "medium") == 0
        config = RoutingConfig.load(path)
        assert choose(config, 3, role).selected.selection.model == SOL61
        assert choose(config, 3, role, q=quota((0, 0, 0))).selected is None
        assert (
            choose(config, 3, role, q=quota((0, 100, 100))).selected.selection.model
            != SOL61
        )
        model = next(m for m in config.models if m.model == SOL61)
        model.billing_verified = False
        assert choose(config, 3, role).selected.selection.model != SOL61
        model.billing_verified = True
        model.enabled = False
        assert choose(config, 3, role).selected.selection.model != SOL61
    after = RoutingConfig.load(path)
    assert choose(before, 3, "worker").selected == choose(after, 3, "worker").selected
    assert (
        WorkflowState.model_validate_json(snapshot).preset
        == before.preset(3)
        != after.preset(3)
    )
