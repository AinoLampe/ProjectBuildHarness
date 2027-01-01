"""Each stage's real `max_tokens` reaches the pre-call headroom check (T-710)."""

import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

import harness.adapters.anthropic_text as anthropic_text
import harness.cli as cli_module
import harness.orchestrator as orchestrator_module
import harness.presets as presets_module
from harness import setup_run
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.adapters.text import GenerationResult, TokenUsage
from harness.budget import BudgetGuard, estimate_cost_usd
from harness.config import load_config
from harness.core.clock import FrozenClock
from harness.core.errors import AdapterError, BudgetExceeded
from harness.folder import ProjectFolder
from harness.models_catalog import max_output_tokens
from tests.fakes.configs import CONFIG_YAML
from tests.fakes.pipeline import setup_orchestrator
from tests.fakes.scripts import FIXED, item, normalised_json

# the model's own maximum: what an unset `max_tokens` means (PBH-93)
MODEL_MAX = 128_000

TICKETS_32K = CONFIG_YAML.replace(
    "tickets:    { provider: anthropic, model: claude-opus-4-8 }",
    "tickets:    { provider: anthropic, model: claude-opus-4-8, max_tokens: 32000 }",
)


class SpyGuard(BudgetGuard):
    """Records every headroom check as `(model, max_output_tokens)`."""

    def __init__(self, *, max_usd_per_run: float, warn_at_usd: float) -> None:
        super().__init__(max_usd_per_run=max_usd_per_run, warn_at_usd=warn_at_usd)
        self.checks: list[tuple[str, int]] = []

    def check_headroom(self, model: str, *, est_input_tokens: int, max_output_tokens: int) -> None:
        self.checks.append((model, max_output_tokens))
        super().check_headroom(
            model, est_input_tokens=est_input_tokens, max_output_tokens=max_output_tokens
        )


def spied(tmp_path: Path, config_text: str, *, max_usd: float = 1000.0):  # noqa: ANN202
    orchestrator, folder, text, _coding = setup_orchestrator(tmp_path, config_text=config_text)
    spy = SpyGuard(max_usd_per_run=max_usd, warn_at_usd=max_usd)
    orchestrator.budget_guard = spy
    return orchestrator, folder, text, spy


def test_the_configured_ceiling_reaches_the_headroom_check_of_its_own_stage(
    tmp_path: Path,
) -> None:
    orchestrator, _folder, text, spy = spied(tmp_path, TICKETS_32K)

    orchestrator.run()

    by_template = dict(
        zip((name for name, _v in text.templates), (c[1] for c in spy.checks), strict=True)
    )
    assert by_template["epic_plan"] == 32000
    assert by_template["epic_tickets"] == 32000
    assert by_template["brainstorm"] == MODEL_MAX  # other stages unaffected
    assert by_template["guidelines"] == MODEL_MAX


def test_an_unset_max_tokens_is_the_models_maximum_everywhere(tmp_path: Path) -> None:
    orchestrator, _folder, _text, spy = spied(tmp_path, CONFIG_YAML)

    orchestrator.run()

    assert spy.checks
    assert {ceiling for _model, ceiling in spy.checks} == {MODEL_MAX}


def test_a_call_that_only_fits_at_a_lower_ceiling_halts_before_the_adapter(
    tmp_path: Path,
) -> None:
    # a configured limit of 16000 output tokens fits under this cap, 32000 do not
    limited = TICKETS_32K.replace(
        "guidelines: { provider: anthropic, model: claude-sonnet-4-6 }",
        "guidelines: { provider: anthropic, model: claude-sonnet-4-6, max_tokens: 16000 }",
    ).replace(
        "concept:    { provider: anthropic, model: claude-opus-4-8 }",
        "concept:    { provider: anthropic, model: claude-opus-4-8, max_tokens: 16000 }",
    )
    assert limited.count("max_tokens: 16000") == 2
    cap = estimate_cost_usd("claude-opus-4-8", input_tokens=20_000, output_tokens=16_000)
    assert estimate_cost_usd("claude-opus-4-8", input_tokens=0, output_tokens=32000) > cap
    orchestrator, folder, text, _spy = spied(tmp_path, limited, max_usd=cap)

    with pytest.raises(BudgetExceeded):
        orchestrator.run()

    templates = [name for name, _v in text.templates]
    assert "guidelines" in templates  # earlier stages with a lower ceiling ran fine
    assert "epic_plan" not in templates  # the tickets call never reached the adapter
    assert not (folder.spec_tickets_dir / "000-overview.md").exists()


def test_without_a_limit_the_budget_is_checked_against_the_models_maximum(
    tmp_path: Path,
) -> None:
    cap = estimate_cost_usd("claude-opus-4-8", input_tokens=0, output_tokens=MODEL_MAX)
    orchestrator, _folder, text, _spy = spied(tmp_path, CONFIG_YAML, max_usd=cap)

    with pytest.raises(BudgetExceeded):
        orchestrator.run()

    assert text.templates == []


def test_the_requirements_route_ceiling_is_used_for_stage_0a(tmp_path: Path) -> None:
    config = CONFIG_YAML.replace("mode: passthrough", "mode: model").replace(
        "review:     { agent: claude-code,  model: claude-opus-4-8 }",
        "review:     { agent: claude-code,  model: claude-opus-4-8 }\n"
        "  requirements: { provider: anthropic, model: claude-sonnet-4-6, max_tokens: 9000 }",
    )
    orchestrator, _folder, text, spy = spied(tmp_path, config)
    text.queue(
        GenerationResult(
            text=normalised_json([item("R-001", "Build a thing.", "build a thing")]),
            usage=TokenUsage(1, 1),
        ),
        front=True,
    )

    orchestrator.run()

    assert text.templates[0][0] == "requirements_normalise"
    assert spy.checks[0] == ("claude-sonnet-4-6", 9000)


def test_the_placeholder_constant_is_gone() -> None:
    assert not hasattr(orchestrator_module, "_DEFAULT_MAX_OUTPUT_TOKENS_ESTIMATE")
    source = Path(orchestrator_module.__file__).read_text(encoding="utf-8")
    assert "_DEFAULT_MAX_OUTPUT_TOKENS_ESTIMATE" not in source


@pytest.mark.parametrize(
    ("model", "subscription", "expected"),
    [
        ("claude-opus-5-6", False, 128_000),
        ("claude-haiku-4-5", False, 64_000),
        ("claude-haiku-4-5", True, 64_000),
        # not listed: the API refuses too high a value, `claude` lowers it
        ("claude-unknown-9", False, 64_000),
        ("claude-unknown-9", True, 128_000),
        ("opus", True, 128_000),
    ],
)
def test_no_limit_means_the_models_maximum(model: str, subscription: bool, expected: int) -> None:
    assert max_output_tokens(model, subscription=subscription) == expected


@pytest.mark.parametrize(("configured", "expected"), [(None, 64_000), (1234, 1234)])
def test_both_adapters_send_the_limit_or_the_models_maximum(
    configured: int | None, expected: int
) -> None:
    sent: list[int] = []

    class Stop(Exception):
        pass

    class Messages:
        def stream(self, *, max_tokens: int, **_: object) -> None:
            sent.append(max_tokens)
            raise Stop

    class Client:
        messages = Messages()

    api = anthropic_text.AnthropicTextAdapter(
        Client(),  # type: ignore[arg-type]
        "claude-haiku-4-5",
        configured,
    )
    with pytest.raises(AdapterError):
        api.generate("hi", {})
    cli = ClaudeCodeTextAdapter("claude-haiku-4-5", configured, environ={})

    assert sent == [expected]
    assert cli.max_tokens == expected


@pytest.mark.parametrize(("model", "expected"), [("opus", "128000"), ("claude-haiku-4-5", "64000")])
def test_claude_is_told_the_models_maximum(model: str, expected: str) -> None:
    seen: list[str] = []

    def runner(
        command: list[str], cwd: Path, stdin: str, env: Mapping[str, str]
    ) -> "subprocess.CompletedProcess[str]":
        seen.append(env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"])
        return subprocess.CompletedProcess(command, 0, '{"is_error": false, "result": "x"}', "")

    ClaudeCodeTextAdapter(model, process_runner=runner, environ={}).generate("hi", {})

    assert seen == [expected]


def test_the_builtin_presets_set_no_limit() -> None:
    presets = sorted(Path(presets_module.__file__).with_name("builtin_presets").glob("*.yaml"))

    assert presets
    for preset in presets:
        assert "max_tokens" not in preset.read_text(encoding="utf-8"), preset.name


def test_cli_builds_a_separate_adapter_for_a_configured_requirements_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness.config import ModelRoute

    class Marker:
        def __init__(self, route: ModelRoute) -> None:
            self.route = route

        def generate(
            self,
            prompt: str,
            files: dict[str, str],
            *,
            template_name: str = "",
            template_version: str = "",
        ) -> GenerationResult:
            return GenerationResult(text="", usage=TokenUsage(0, 0))

    monkeypatch.setattr(setup_run, "_from_route", Marker)
    config_text = CONFIG_YAML.replace(
        "review:     { agent: claude-code,  model: claude-opus-4-8 }",
        "review:     { agent: claude-code,  model: claude-opus-4-8 }\n"
        "  requirements: { provider: anthropic, model: claude-sonnet-4-6, max_tokens: 9000 }",
    )
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "x")
    path = tmp_path / "harness.config.yaml"
    path.write_text(config_text, encoding="utf-8")

    built = cli_module.build_orchestrator(folder, load_config(path), FrozenClock(FIXED))

    assert isinstance(built.requirements_adapter, Marker)
    assert built.requirements_adapter.route.max_tokens == 9000
    assert isinstance(built.concept_adapter, Marker)
    assert built.concept_adapter.route.model == "claude-opus-4-8"
