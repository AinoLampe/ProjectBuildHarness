"""`build_orchestrator` selects adapters from `runtime.backend` (PBH-14): per
stage routes and fallbacks are kept, the stages themselves are untouched, and
the backend is journaled and shown by `harness status`."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

import harness.cli as cli_module
from harness.adapters.anthropic_text import AnthropicTextAdapter
from harness.adapters.claude_code import ClaudeCodeAdapter
from harness.adapters.claude_code_text import ClaudeCodeTextAdapter
from harness.cli import app
from harness.config import HarnessConfig, load_config
from harness.core.clock import FrozenClock
from harness.folder import ProjectFolder
from harness.journal import read_decisions

FIXED = datetime(2026, 1, 1, tzinfo=UTC)

HEAD = """
project:
  name: test-project
  root: .
  requirements: requirements.md
"""

API_MODELS = """
models:
  concept:    { provider: anthropic, model: claude-opus-4-8, max_tokens: 9000 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets:    { provider: anthropic, model: claude-haiku-4-5 }
  implement:  { agent: claude-code,  model: claude-sonnet-4-6 }
  review:     { agent: claude-code,  model: claude-opus-4-8 }
"""

SUB_MODELS = """
runtime:
  backend: claude_subscription
models:
  concept:    { model: opus, max_tokens: 9000 }
  guidelines: { model: sonnet }
  tickets:    { model: haiku }
  implement:  { agent: claude-code, model: sonnet }
  review:     { agent: claude-code, model: opus }
"""


def make(tmp_path: Path, text: str) -> tuple[ProjectFolder, HarnessConfig]:
    folder = ProjectFolder(tmp_path)
    folder.write_text(folder.requirements_md, "x")
    folder.write_text(folder.harness_config_yaml, text)
    return folder, load_config(folder.harness_config_yaml)


@pytest.fixture(autouse=True)
def _fake_api_client(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    def build(
        cls: type[AnthropicTextAdapter],
        model: str,
        max_tokens: int = 4096,
        effort: str | None = None,
    ) -> AnthropicTextAdapter:
        return cls(None, model, max_tokens, effort=effort)  # type: ignore[arg-type]

    monkeypatch.setattr(AnthropicTextAdapter, "from_api_key", classmethod(build))


def test_api_backend_builds_anthropic_text_adapters_with_route_models(tmp_path: Path) -> None:
    folder, config = make(tmp_path, HEAD + API_MODELS)
    built = cli_module.build_orchestrator(folder, config, FrozenClock(FIXED))

    assert isinstance(built.concept_adapter, AnthropicTextAdapter)
    assert isinstance(built.guidelines_adapter, AnthropicTextAdapter)
    assert isinstance(built.tickets_adapter, AnthropicTextAdapter)
    assert built.requirements_adapter is None
    assert built.concept_adapter._model == "claude-opus-4-8"  # pyright: ignore[reportPrivateUsage]
    assert built.concept_adapter._max_tokens == 9000  # pyright: ignore[reportPrivateUsage]
    assert built.tickets_adapter._model == "claude-haiku-4-5"  # pyright: ignore[reportPrivateUsage]
    coding = built.coding_adapter
    assert isinstance(coding, ClaudeCodeAdapter)
    assert coding.subscription is False
    assert built.budget_guard.enforcing is True


def test_subscription_backend_builds_claude_code_adapters_with_the_same_routes(
    tmp_path: Path,
) -> None:
    folder, config = make(tmp_path, HEAD + SUB_MODELS)
    built = cli_module.build_orchestrator(folder, config, FrozenClock(FIXED))

    concept, guidelines, tickets = (
        built.concept_adapter,
        built.guidelines_adapter,
        built.tickets_adapter,
    )
    assert isinstance(concept, ClaudeCodeTextAdapter)
    assert isinstance(guidelines, ClaudeCodeTextAdapter)
    assert isinstance(tickets, ClaudeCodeTextAdapter)
    assert (concept.model, concept.max_tokens) == ("opus", 9000)
    assert guidelines.model == "sonnet"
    assert tickets.model == "haiku"
    coding = built.coding_adapter
    assert isinstance(coding, ClaudeCodeAdapter)
    assert coding.subscription is True
    assert (coding.implement_model, coding.review_model) == ("sonnet", "opus")
    assert built.reviewer_adapter is coding
    assert built.inspector_adapter is coding  # survey falls back to the review route
    assert built.budget_guard.enforcing is False


def test_subscription_backend_keeps_the_requirements_and_survey_routes(tmp_path: Path) -> None:
    extra = SUB_MODELS.replace(
        "review:     { agent: claude-code, model: opus }",
        "review:     { agent: claude-code, model: opus }\n"
        "  survey:     { agent: claude-code, model: haiku }\n"
        "  requirements: { model: sonnet }",
    )
    folder, config = make(tmp_path, HEAD + extra)
    built = cli_module.build_orchestrator(folder, config, FrozenClock(FIXED))

    assert isinstance(built.requirements_adapter, ClaudeCodeTextAdapter)
    assert built.requirements_adapter.model == "sonnet"
    inspector = built.inspector_adapter
    assert isinstance(inspector, ClaudeCodeAdapter)
    assert inspector is not built.coding_adapter
    assert inspector.review_model == "haiku"
    assert inspector.subscription is True


def test_subscription_container_agent_gets_the_oauth_token_name(tmp_path: Path) -> None:
    folder, config = make(tmp_path, HEAD + SUB_MODELS + "sandbox:\n  agent_in_container: true\n")
    built = cli_module.build_orchestrator(folder, config, FrozenClock(FIXED))
    coding = built.coding_adapter
    assert isinstance(coding, ClaudeCodeAdapter)
    assert coding.agent_env_passthrough == ["CLAUDE_CODE_OAUTH_TOKEN"]


# -- journal + status ----------------------------------------------------------


def test_status_shows_the_backend(tmp_path: Path) -> None:
    make(tmp_path, HEAD + API_MODELS)
    api = CliRunner().invoke(app, ["status", "--project", str(tmp_path)])
    assert "Backend: api" in api.output

    make(tmp_path, HEAD + SUB_MODELS)
    sub = CliRunner().invoke(app, ["status", "--project", str(tmp_path)])
    assert "Backend: claude_subscription" in sub.output


def test_backend_decision_is_recorded_once_per_change(tmp_path: Path) -> None:
    from tests.fakes.configs import SUBSCRIPTION_CONFIG_YAML
    from tests.fakes.pipeline import build_orchestrator

    orchestrator, folder, _text, _coding = build_orchestrator(
        tmp_path, config_text=SUBSCRIPTION_CONFIG_YAML
    )
    orchestrator.run()
    orchestrator.run()  # a resume must not repeat the decision

    backend = [d for d in read_decisions(folder) if d.resolution.startswith("runtime.backend:")]
    assert [d.resolution for d in backend] == ["runtime.backend: claude_subscription (was api)"]


def test_no_backend_decision_for_the_default_api_backend(tmp_path: Path) -> None:
    from tests.fakes.pipeline import build_orchestrator

    orchestrator, folder, _text, _coding = build_orchestrator(tmp_path)
    orchestrator.run()
    assert not [d for d in read_decisions(folder) if "backend" in d.resolution]
