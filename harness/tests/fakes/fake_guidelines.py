"""Scripted guidelines text (T-700): prose plus the mandatory fenced
`checks:` block the Stage 1b contract now demands."""

CHECKS_BLOCK = """```yaml
checks:
  test: [pytest]
  lint: [ruff, check, .]
  format: [ruff, format, --check, .]
  types: [pyright]
  test_scope_style: append_paths
  e2e_test: null
```"""


def with_checks(text: str = "# Guidelines", block: str = CHECKS_BLOCK) -> str:
    """`text` followed by a `checks:` block (the Python defaults by default)."""
    return f"{text}\n\n{block}\n"
