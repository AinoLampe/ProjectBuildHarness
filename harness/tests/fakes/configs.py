"""Harness configs the tests share (PBH-96)."""

VALID_CONFIG = """
project:
  name: test-project
  root: .
  requirements: requirements.md

models:
  concept:    { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets:    { provider: anthropic, model: claude-opus-4-8 }
  implement:  { agent: claude-code,  model: claude-sonnet-4-6 }
  review:     { agent: claude-code,  model: claude-opus-4-8 }
"""


CONFIG_YAML = """
project:
  name: e2e-project
  root: .
  requirements: requirements.md

models:
  concept:    { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets:    { provider: anthropic, model: claude-opus-4-8 }
  implement:  { agent: claude-code,  model: claude-sonnet-4-6 }
  review:     { agent: claude-code,  model: claude-opus-4-8 }

gates:
  requirements: auto_approve
  concept: auto_approve
  guidelines: auto_approve
  tickets: auto_approve
  phase_boundary: stop

budget:
  max_usd_per_run: 1000
  warn_at_usd: 900

requirements:
  mode: passthrough

implementation:
  epics:
    acceptance_tests: false
"""


# The same project, run on a Claude subscription (PBH-3): aliases instead of
# rate-table models, no API provider, and no USD budget enforcement.
SUBSCRIPTION_CONFIG_YAML = (
    CONFIG_YAML.replace("models:\n", "runtime:\n  backend: claude_subscription\n\nmodels:\n", 1)
    .replace("{ provider: anthropic, model: claude-opus-4-8 }", "{ model: opus }")
    .replace("{ provider: anthropic, model: claude-sonnet-4-6 }", "{ model: sonnet }")
    .replace(
        "{ agent: claude-code,  model: claude-sonnet-4-6 }", "{ agent: claude-code, model: sonnet }"
    )
    .replace(
        "{ agent: claude-code,  model: claude-opus-4-8 }", "{ agent: claude-code, model: opus }"
    )
)


PARALLEL_CONFIG = (
    CONFIG_YAML + "  parallel_implementation_enabled: true\n  max_parallel_sessions: 2\n"
)

# for the settings: a comment that saving must keep
UI_CONFIG = """\
project: { name: a, root: ., requirements: requirements.md }
# keep me
models:
  concept: { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets: { provider: anthropic, model: claude-opus-4-8 }
  implement: { agent: claude-code, model: claude-sonnet-4-6 }
  review: { agent: claude-code, model: claude-opus-4-8 }
"""
