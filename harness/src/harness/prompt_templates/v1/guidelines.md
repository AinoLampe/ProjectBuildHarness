You are writing `spec/guidelines.md`, the engineering source of truth, from
the following frozen-soon concept (your *only* input — concept §7):

{{concept}}

Current project state (Stage 0 survey):
{{project_state}}
For an existing project, build *on* it: reuse its stack and conventions unless the
requirements say otherwise. For a greenfield folder this is a one-line note.

Besides the prose, the guidelines **must** end with one fenced YAML block that declares the
project's automated check commands — the review gate runs exactly these, so they must work
in this project's toolchain. Seed them from the project state's detected commands for an
existing project; choose the stack's standard tools otherwise. Each value is one command as
a list of arguments; leave a list empty (`[]`) if the project has no such check.

```yaml
checks:
  test: [pytest]
  lint: [ruff, check, .]
  format: [ruff, format, --check, .]
  types: [pyright]
  test_scope_style: append_paths   # append_paths: the gate appends the ticket's test paths
  e2e_test: null                   # optional: the command for an epic's end-to-end tests
```

Produce general best practices plus stack/project-specific rules and
explicitly AI-coding-friendly rules. Mandate meaningful automated tests with a
test-first discipline where it fits, and require them green at the review
gate. Cover lint/format, error handling, logging, naming, commit/PR
structure, and directory layout.
