"""Behavioural tests for the config model + loader (T-030)."""

from pathlib import Path

import pytest
import yaml

from harness.config import HarnessConfig, load_config, validate_config
from harness.core.errors import ConfigError

SAMPLE_YAML = """
project:
  name: my-project
  root: ./my-project
  requirements: ./my-project/requirements.md
  instructions: ./my-project/instructions.md

models:
  concept:    { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets:    { provider: anthropic, model: claude-opus-4-8 }
  implement:  { agent: claude-code,  model: claude-sonnet-4-6 }
  review:     { agent: claude-code,  model: claude-opus-4-8 }

gates:
  concept:    interactive
  guidelines: interactive
  tickets:    interactive
  phase_boundary: stop

brainstorm:
  max_rounds: 3
  on_exhaust: proceed_with_documented_assumptions

implementation:
  order: dependency_graph
  review:
    require_tests_green: true
    require_llm_review: true
  retry_budget: 2
  on_exhaust: escalate_to_user

sandbox:
  file_confinement: project_root
  code_execution: container
  network: offline
  container_image: harness.invalid/devcontainer:latest

budget:
  max_usd_per_run: 25
  warn_at_usd: 15

prompts:
  template_dir: ./harness/prompts
  version: v1
"""

MINIMAL_YAML = """
project:
  name: my-project
  root: ./my-project
  requirements: ./my-project/requirements.md

models:
  concept:    { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets:    { provider: anthropic, model: claude-opus-4-8 }
  implement:  { agent: claude-code,  model: claude-sonnet-4-6 }
  review:     { agent: claude-code,  model: claude-opus-4-8 }
"""


def write(tmp_path: Path, text: str) -> Path:
    config_path = tmp_path / "harness.config.yaml"
    config_path.write_text(text, encoding="utf-8")
    return config_path


def test_sample_config_round_trips(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, SAMPLE_YAML))
    assert isinstance(config, HarnessConfig)
    assert config.project.name == "my-project"
    assert config.models.concept.provider == "anthropic"
    assert config.models.concept.model == "claude-opus-4-8"
    assert config.models.implement.agent == "claude-code"
    assert config.sandbox.network == "offline"
    assert config.budget.max_usd_per_run == 25
    assert config.prompts.version == "v1"


def test_defaults_are_applied_when_sections_are_omitted(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MINIMAL_YAML))
    assert config.gates.concept == "interactive"
    assert config.gates.phase_boundary == "stop"
    assert config.brainstorm.max_rounds == 3
    assert config.brainstorm.on_exhaust == "proceed_with_documented_assumptions"
    assert config.implementation.max_review_rounds == 3
    assert config.implementation.retry_budget is None
    assert config.implementation.blocking_severities == ["blocker", "major"]
    assert config.implementation.phasing == "single"
    assert config.implementation.on_exhaust == "escalate_to_user"
    assert config.implementation.agent_timeout_s == 1800.0
    assert config.budget.max_usd_per_run == 25
    assert config.budget.warn_at_usd == 15
    assert config.sandbox.file_confinement == "project_root"
    assert config.sandbox.ephemeral is True
    assert config.sandbox.command_timeout_s == 1800.0


def test_sandbox_ephemeral_and_timeouts_are_configurable(tmp_path: Path) -> None:
    custom = (
        MINIMAL_YAML
        + "\nsandbox:\n  ephemeral: false\n  command_timeout_s: 60\n"
        + "\nimplementation:\n  agent_timeout_s: 120\n"
    )
    config = load_config(write(tmp_path, custom))
    assert config.sandbox.ephemeral is False
    assert config.sandbox.command_timeout_s == 60
    assert config.implementation.agent_timeout_s == 120


def test_per_stage_routing_is_accessible(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, SAMPLE_YAML))
    assert config.models.tickets.model == "claude-opus-4-8"
    assert config.models.review.agent == "claude-code"


def test_missing_required_field_raises_config_error_naming_field(tmp_path: Path) -> None:
    broken = MINIMAL_YAML.replace("name: my-project", "")
    with pytest.raises(ConfigError, match="project.name"):
        load_config(write(tmp_path, broken))


def test_unknown_top_level_stage_raises_config_error(tmp_path: Path) -> None:
    broken = MINIMAL_YAML + "\nbogus_section:\n  foo: bar\n"
    with pytest.raises(ConfigError, match="bogus_section"):
        load_config(write(tmp_path, broken))


def test_bad_type_raises_config_error_naming_field(tmp_path: Path) -> None:
    broken = MINIMAL_YAML + "\nbudget:\n  max_usd_per_run: not-a-number\n"
    with pytest.raises(ConfigError, match="budget.max_usd_per_run"):
        load_config(write(tmp_path, broken))


def test_text_stage_with_non_anthropic_provider_is_rejected(tmp_path: Path) -> None:
    broken = MINIMAL_YAML.replace(
        "concept:    { provider: anthropic, model: claude-opus-4-8 }",
        "concept:    { provider: openai, model: gpt-5 }",
    )
    with pytest.raises(ConfigError, match="anthropic"):
        load_config(write(tmp_path, broken))


def test_implement_stage_with_non_claude_code_agent_is_rejected(tmp_path: Path) -> None:
    broken = MINIMAL_YAML.replace(
        "implement:  { agent: claude-code,  model: claude-sonnet-4-6 }",
        "implement:  { agent: opencode,  model: claude-sonnet-4-6 }",
    )
    with pytest.raises(ConfigError, match="claude-code"):
        load_config(write(tmp_path, broken))


def test_missing_config_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "does-not-exist.yaml")


def test_warn_at_usd_above_max_usd_per_run_is_rejected(tmp_path: Path) -> None:
    broken = MINIMAL_YAML + "\nbudget:\n  max_usd_per_run: 10\n  warn_at_usd: 20\n"
    with pytest.raises(ConfigError, match="warn_at_usd"):
        load_config(write(tmp_path, broken))


def test_unrated_model_for_a_text_stage_is_rejected(tmp_path: Path) -> None:
    broken = MINIMAL_YAML.replace(
        "concept:    { provider: anthropic, model: claude-opus-4-8 }",
        "concept:    { provider: anthropic, model: claude-unreleased-9 }",
    )
    with pytest.raises(ConfigError, match="models.concept.model"):
        load_config(write(tmp_path, broken))


def test_max_tokens_is_optional_per_model_route(tmp_path: Path) -> None:
    with_max_tokens = MINIMAL_YAML.replace(
        "concept:    { provider: anthropic, model: claude-opus-4-8 }",
        "concept:    { provider: anthropic, model: claude-opus-4-8, max_tokens: 16384 }",
    )
    config = load_config(write(tmp_path, with_max_tokens))
    assert config.models.concept.max_tokens == 16384
    assert config.models.guidelines.max_tokens is None


def test_custom_model_rates_satisfy_the_rate_requirement(tmp_path: Path) -> None:
    custom = MINIMAL_YAML.replace(
        "concept:    { provider: anthropic, model: claude-opus-4-8 }",
        "concept:    { provider: anthropic, model: claude-unreleased-9 }",
    )
    custom += (
        "\nbudget:\n  model_rates:\n    claude-unreleased-9:\n"
        "      input_per_mtok_usd: 5.0\n      output_per_mtok_usd: 25.0\n"
    )
    config = load_config(write(tmp_path, custom))
    assert config.budget.model_rates["claude-unreleased-9"].input_per_mtok_usd == 5.0


def _with_impl_block(tmp_path: Path, body: str) -> Path:
    return write(tmp_path, MINIMAL_YAML + "\nimplementation:\n" + body)


def test_retry_budget_alone_maps_to_max_review_rounds_plus_one_and_warns(
    tmp_path: Path,
) -> None:
    warnings: list[str] = []
    path = _with_impl_block(tmp_path, "  retry_budget: 2\n")
    config = load_config(path, on_warning=warnings.append)
    assert config.implementation.max_review_rounds == 3
    assert len(warnings) == 1 and "deprecated" in warnings[0]


def test_retry_budget_and_max_review_rounds_together_is_a_config_error(tmp_path: Path) -> None:
    path = _with_impl_block(tmp_path, "  retry_budget: 2\n  max_review_rounds: 4\n")
    with pytest.raises(ConfigError, match="max_review_rounds"):
        load_config(path)


def test_max_review_rounds_alone_does_not_warn(tmp_path: Path) -> None:
    warnings: list[str] = []
    path = _with_impl_block(tmp_path, "  max_review_rounds: 5\n")
    assert load_config(path, on_warning=warnings.append).implementation.max_review_rounds == 5
    assert warnings == []


def test_unknown_blocking_severity_is_rejected(tmp_path: Path) -> None:
    path = _with_impl_block(tmp_path, "  blocking_severities: [catastrophic]\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_survey_route_must_be_an_agent_route(tmp_path: Path) -> None:
    text = MINIMAL_YAML.replace(
        "models:\n", "models:\n  survey: { provider: anthropic, model: claude-opus-4-8 }\n"
    )
    with pytest.raises(ConfigError, match="survey"):
        load_config(write(tmp_path, text))


def test_epic_acceptance_tests_default_on_and_can_be_switched_off(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, MINIMAL_YAML)).implementation.epics.acceptance_tests
    off = _with_impl_block(tmp_path, "  epics:\n    acceptance_tests: false\n")
    assert not load_config(off).implementation.epics.acceptance_tests


def test_unknown_epics_key_is_rejected(tmp_path: Path) -> None:
    path = _with_impl_block(tmp_path, "  epics:\n    acceptance_test: false\n")
    with pytest.raises(ConfigError):
        load_config(path)


def test_parallel_defaults_keep_sequential_behaviour(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MINIMAL_YAML))
    assert config.implementation.parallel_implementation_enabled is False
    assert config.implementation.max_parallel_sessions == 2
    assert config.implementation.parallel_active is False


def test_parallel_switch_and_limit_are_loaded(tmp_path: Path) -> None:
    config = load_config(
        _with_impl_block(
            tmp_path, "  parallel_implementation_enabled: true\n  max_parallel_sessions: 4\n"
        )
    )
    assert config.implementation.parallel_active is True
    assert config.implementation.max_parallel_sessions == 4


def test_parallel_with_one_session_is_not_active(tmp_path: Path) -> None:
    config = load_config(
        _with_impl_block(
            tmp_path, "  parallel_implementation_enabled: true\n  max_parallel_sessions: 1\n"
        )
    )
    assert config.implementation.parallel_implementation_enabled is True
    assert config.implementation.parallel_active is False


@pytest.mark.parametrize("value", [0, -1, 17])
def test_invalid_max_parallel_sessions_names_the_field(tmp_path: Path, value: int) -> None:
    path = _with_impl_block(tmp_path, f"  max_parallel_sessions: {value}\n")
    with pytest.raises(ConfigError, match="max_parallel_sessions"):
        load_config(path)


def test_non_boolean_parallel_switch_names_the_field(tmp_path: Path) -> None:
    path = _with_impl_block(tmp_path, "  parallel_implementation_enabled: maybe\n")
    with pytest.raises(ConfigError, match="parallel_implementation_enabled"):
        load_config(path)


def test_session_reserve_default_and_validation(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, MINIMAL_YAML)).budget.session_reserve_usd == 2.0
    bad = write(tmp_path, MINIMAL_YAML + "\nbudget:\n  session_reserve_usd: 0\n")
    with pytest.raises(ConfigError, match="session_reserve_usd"):
        load_config(bad)


def test_parallel_link_paths_default_and_override(tmp_path: Path) -> None:
    default = load_config(write(tmp_path, MINIMAL_YAML))
    assert default.implementation.parallel_link_paths == [".venv", "node_modules"]
    custom = load_config(_with_impl_block(tmp_path, "  parallel_link_paths: [vendor, .tox]\n"))
    assert custom.implementation.parallel_link_paths == ["vendor", ".tox"]
    none = load_config(_with_impl_block(tmp_path, "  parallel_link_paths: []\n"))
    assert none.implementation.parallel_link_paths == []


@pytest.mark.parametrize("entry", ["/abs/path", "../outside", "a/../../b", ".git", ""])
def test_unsafe_parallel_link_paths_are_rejected(tmp_path: Path, entry: str) -> None:
    path = _with_impl_block(tmp_path, f"  parallel_link_paths: ['{entry}']\n")
    with pytest.raises(ConfigError, match="parallel_link_paths"):
        load_config(path)


# -- runtime.backend (PBH-11) ------------------------------------------------

SUBSCRIPTION_YAML = """
project:
  name: my-project
  root: ./my-project
  requirements: ./my-project/requirements.md

runtime:
  backend: claude_subscription

models:
  concept:    { model: opus }
  guidelines: { provider: claude-code, model: sonnet }
  tickets:    { model: claude-opus-4-8 }
  requirements: { model: haiku }
  implement:  { agent: claude-code, model: sonnet }
  review:     { agent: claude-code, model: opus }
"""


def test_backend_defaults_to_api_and_existing_configs_stay_valid(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, MINIMAL_YAML))
    assert config.runtime.backend == "api"
    assert config.subscription_mode is False
    assert config.agent_env_passthrough == ["ANTHROPIC_API_KEY"]


def test_subscription_mode_allows_aliases_without_rates_and_derived_provider(
    tmp_path: Path,
) -> None:
    config = load_config(write(tmp_path, SUBSCRIPTION_YAML))
    assert config.subscription_mode is True
    assert config.models.concept.model == "opus"
    assert config.models.concept.provider is None
    assert config.models.guidelines.provider == "claude-code"
    assert config.models.text_routes()["requirements"].model == "haiku"


def test_api_mode_still_requires_a_rate_for_aliases(tmp_path: Path) -> None:
    broken = MINIMAL_YAML.replace("claude-opus-4-8 }\n  guid", "opus }\n  guid")
    with pytest.raises(ConfigError, match="models.concept.model"):
        load_config(write(tmp_path, broken))


def test_api_mode_rejects_claude_code_provider_with_hint(tmp_path: Path) -> None:
    broken = MINIMAL_YAML.replace(
        "concept:    { provider: anthropic,", "concept:    { provider: claude-code,"
    )
    with pytest.raises(ConfigError, match="runtime.backend: claude_subscription"):
        load_config(write(tmp_path, broken))


def test_subscription_mode_rejects_anthropic_provider(tmp_path: Path) -> None:
    broken = SUBSCRIPTION_YAML.replace(
        "concept:    { model: opus }", "concept: { provider: anthropic, model: opus }"
    )
    with pytest.raises(ConfigError, match="does not fit runtime.backend"):
        load_config(write(tmp_path, broken))


def test_unknown_backend_is_rejected(tmp_path: Path) -> None:
    broken = MINIMAL_YAML + "\nruntime:\n  backend: openai\n"
    with pytest.raises(ConfigError, match="runtime.backend"):
        load_config(write(tmp_path, broken))


def test_subscription_mode_defaults_container_passthrough_to_oauth_token(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, SUBSCRIPTION_YAML))
    assert config.agent_env_passthrough == ["CLAUDE_CODE_OAUTH_TOKEN"]


def test_subscription_mode_explicit_passthrough_is_kept(tmp_path: Path) -> None:
    text = SUBSCRIPTION_YAML + "\nsandbox:\n  agent_env_passthrough: [MY_TOKEN]\n"
    assert load_config(write(tmp_path, text)).agent_env_passthrough == ["MY_TOKEN"]


def test_subscription_mode_rejects_api_key_passthrough_in_container(tmp_path: Path) -> None:
    text = (
        SUBSCRIPTION_YAML
        + "\nsandbox:\n  agent_in_container: true\n  agent_env_passthrough: [ANTHROPIC_API_KEY]\n"
    )
    with pytest.raises(ConfigError, match="CLAUDE_CODE_OAUTH_TOKEN"):
        load_config(write(tmp_path, text))


def test_text_stage_with_agent_is_rejected_in_both_modes(tmp_path: Path) -> None:
    broken = SUBSCRIPTION_YAML.replace(
        "concept:    { model: opus }", "concept: { agent: claude-code, model: opus }"
    )
    with pytest.raises(ConfigError, match="must not set 'agent'"):
        load_config(write(tmp_path, broken))


def test_shipped_subscription_example_config_is_valid() -> None:
    example = Path(__file__).parents[2] / "examples" / "harness.config.subscription.yaml"
    config = load_config(example)
    assert config.subscription_mode
    assert config.models.text_routes()["concept"].model == "opus"


def test_subscription_mode_rejects_any_api_credential_passthrough_in_container(
    tmp_path: Path,
) -> None:
    text = (
        SUBSCRIPTION_YAML
        + "\nsandbox:\n  agent_in_container: true\n"
        + "  agent_env_passthrough: [ANTHROPIC_AUTH_TOKEN]\n"
    )
    with pytest.raises(ConfigError, match="ANTHROPIC_AUTH_TOKEN"):
        load_config(write(tmp_path, text))


# --- per-field issues (PBH-18) -------------------------------------------------


def issue_fields(tmp_path: Path, text: str) -> list[str]:
    config, issues = validate_config(yaml.safe_load(text), tmp_path)
    assert config is None
    return [issue.field for issue in issues]


def test_errors_of_several_sections_are_all_reported(tmp_path: Path) -> None:
    text = MINIMAL_YAML + (
        "\nbudget: { max_usd_per_run: -1 }\n"
        "brainstorm: { max_rounds: -1 }\n"
        "sandbox: { network: maybe }\n"
    )

    assert set(issue_fields(tmp_path, text)) == {
        "budget.max_usd_per_run",
        "brainstorm.max_rounds",
        "sandbox.network",
    }
    with pytest.raises(ConfigError) as error:
        load_config(write(tmp_path, text))
    assert all(name in str(error.value) for name in ("max_usd_per_run", "max_rounds", "network"))


@pytest.mark.parametrize(
    ("section", "field"),
    [
        ("implementation: { max_review_rounds: 0 }", "implementation.max_review_rounds"),
        ("implementation: { retry_budget: -1 }", "implementation.retry_budget"),
        ("implementation: { agent_timeout_s: 0 }", "implementation.agent_timeout_s"),
        ("implementation: { max_parallel_sessions: 0 }", "implementation.max_parallel_sessions"),
        (
            "implementation: { parallel_link_paths: [ok, ../x] }",
            "implementation.parallel_link_paths.1",
        ),
        (
            "implementation: { retry_budget: 1, max_review_rounds: 2 }",
            "implementation.retry_budget",
        ),
        ("sandbox: { command_timeout_s: -5 }", "sandbox.command_timeout_s"),
        ("brainstorm: { max_rounds: -1 }", "brainstorm.max_rounds"),
        ("budget: { max_usd_per_run: -1, warn_at_usd: -2 }", "budget.warn_at_usd"),
        ("budget: { max_usd_per_run: .nan }", "budget.max_usd_per_run"),
        ("budget: { warn_at_usd: 30 }", "budget.warn_at_usd"),
        ("budget: { session_reserve_usd: 0 }", "budget.session_reserve_usd"),
        (
            "budget: { model_rates: { m: { input_per_mtok_usd: -1, output_per_mtok_usd: 1 } } }",
            "budget.model_rates.m.input_per_mtok_usd",
        ),
    ],
)
def test_a_value_that_makes_no_sense_names_its_field(
    tmp_path: Path, section: str, field: str
) -> None:
    assert field in issue_fields(tmp_path, MINIMAL_YAML + "\n" + section + "\n")


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        (
            "model: claude-opus-4-8 }\n  guidelines",
            "model: '  ' }\n  guidelines",
            "models.concept.model",
        ),
        (
            "concept:    { provider: anthropic,",
            "concept:    { max_tokens: 0, provider: anthropic,",
            "models.concept.max_tokens",
        ),
        (
            "concept:    { provider: anthropic,",
            "concept:    { provider: other,",
            "models.concept.provider",
        ),
        (
            "concept:    { provider: anthropic,",
            "concept:    { agent: claude-code, provider: anthropic,",
            "models.concept.agent",
        ),
        ("implement:  { agent: claude-code,", "implement:  { agent: x,", "models.implement.agent"),
        (
            "review:     { agent: claude-code,",
            "review:     { provider: anthropic, agent: claude-code,",
            "models.review.provider",
        ),
        (
            "model: claude-opus-4-8 }\n  guidelines",
            "model: nope }\n  guidelines",
            "models.concept.model",
        ),
    ],
)
def test_a_model_rule_names_its_field(tmp_path: Path, old: str, new: str, field: str) -> None:
    assert old in MINIMAL_YAML
    assert field in issue_fields(tmp_path, MINIMAL_YAML.replace(old, new, 1))


def test_rules_across_sections_are_reported_together(tmp_path: Path) -> None:
    text = MINIMAL_YAML.replace("provider: anthropic, model: claude-opus-4-8", "model: nope", 1)

    assert issue_fields(tmp_path, text) == ["models.concept.provider", "models.concept.model"]


@pytest.mark.parametrize(("text", "reason"), [("", "empty"), ("- a\n- b\n", "settings such as")])
def test_empty_or_not_a_mapping(tmp_path: Path, text: str, reason: str) -> None:
    with pytest.raises(ConfigError, match=reason):
        load_config(write(tmp_path, text))


def test_the_subscription_example_still_loads() -> None:
    example = Path(__file__).parents[2] / "examples" / "harness.config.subscription.yaml"

    assert load_config(example).subscription_mode
