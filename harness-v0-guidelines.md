# Engineering Guidelines — Harness v0 (Python)

*Version 1.0 — the engineering source of truth for building the v0 harness.*

These guidelines govern **how** the v0 harness is built. The
[technical concept](./ai-harness-concept.md) remains the architectural source of
truth (**what** is built). Where this document and the concept conflict, the
**concept wins**, and the harmonisation is recorded in `DECISIONS.md`.

This is, deliberately, a manual run of the harness's own Stage 1b: we are
authoring by hand the guidelines artifact the harness would later generate. The
harness mandates TDD and a tests-green review gate, so its own codebase is held
to that same bar — that is the credibility test for the tool.

---

## 1. Tech stack and tooling

| Concern            | Choice                          | Notes                                   |
|--------------------|---------------------------------|-----------------------------------------|
| Language           | Python **3.12+**                | Modern typing, `match`, better generics.|
| Env + dependencies | **uv**                          | Fast, lockfile-based. Poetry acceptable.|
| Lint + format      | **ruff** (lint *and* format)    | Single tool; CI-enforced.               |
| Type checking      | **pyright** or `mypy --strict`  | **Strict mode is mandatory.**           |
| Tests              | **pytest** (+ `pytest-cov`)     | Coverage is a diagnostic, not a gate.   |
| Config + schemas   | **pydantic v2**                 | Validates config and journal JSON.      |
| CLI                | **typer**                       | Type-driven commands.                   |
| Subprocess / agent | stdlib `subprocess`             | Wraps `claude -p`; Docker via CLI.      |
| Logging            | stdlib `logging` → JSON lines   | `run.log` is structured (one JSON/line).|

**Execution model for v0 is synchronous.** The pipeline is sequential, so async
buys nothing yet. Async/parallel DAG branches are explicitly deferred to a later
harness version.

---

## 2. Project structure (src layout)

Module boundaries mirror the components in the concept, so a ticket can be
implemented with minimal context — one ticket touches roughly one module.

```
harness/
  pyproject.toml
  src/harness/
    # entry points
    cli.py              # typer commands (run, status, gate, resolve, ui, ...)
    setup_run.py        # checks before a run and the orchestrator for it
    worker.py           # a run in its own process, for the UI
    worker_client.py    # the UI server's side of a worker
    # configuration
    config.py           # pydantic config model + loader/validator
    config_store.py     # read and change harness.config.yaml
    presets.py          # named combinations of models and settings
    models_catalog.py   # the Claude models, prices and effort levels
    # the run
    orchestrator.py     # state machine over the folder; runs stages
    approvals.py        # results that still need the user's decision
    gates.py            # interactive gate handling (approve/edit/reject)
    recording.py        # budget check and run log around the adapters
    budget.py           # cost accounting + guard
    outcome.py          # every way a run can end, as data
    state.py            # where a project stands, as data
    # the project folder
    folder.py           # project-folder paths + typed read/write
    artifacts.py        # which files belong to which stage
    completion.py       # when a result counts as done
    increments.py       # increments and archiving
    interview_progress.py # the saved steps of the concept interview
    concept_change.py   # a proposed change to the approved concept
    drift.py            # open differences found by the final check
    phases.py           # what phasing.yaml says
    phase_activation.py # activating the next phase
    build_plan.py       # tickets, epics and their build order
    dag.py              # ticket DAG, cycle detection, topological sort
    freeze.py           # spec snapshot + content hashing
    contracts.py        # validated model-output contracts
    tree.py             # which files are the project's own
    # files, processes, isolation
    file_store.py       # safe writing of files the user edits
    shared_files.py     # files another process may have open
    lock.py             # one run per project at a time
    protected.py        # harness files an implementer call must not change
    sandbox.py          # file confinement + container code execution
    workspace.py        # workspaces for parallel sessions
    processes.py        # external commands that leave nothing running
    windows_job.py      # a Windows job object around a command
    editor.py           # text entry in the user's editor
    redact.py           # takes credentials out of shown texts
    prompts.py          # versioned template loader + renderer
    prompt_templates/   # default templates (package data; overridable
                        #   per project via prompts.template_dir)
    builtin_presets/    # the presets that come with the harness
    core/               # dependency-free primitives
      callbacks.py  clock.py  errors.py  hashing.py  ids.py
      markdown.py  names.py  session.py
    journal/            # the journal under journal/, one module per record
      _store.py         # shared lock and file handling
      decisions.py  escalations.py  gates.py  increments.py
      merges.py  rounds.py  run_log.py
    stages/
      base.py           # Stage contract (Protocol): inputs, outputs, run()
      text_call.py      # a text stage's model call, read as a contract
      requirements.py   # 0a  normalised requirements
      survey.py         # 0b  project survey
      concept.py        # 1a  concept
      interview.py      # 1a  its bounded interview
      guidelines.py     # 1b
      tickets.py        # 2   epics and tickets
      implement.py      # 3   driver of the implementation
      context.py        # what the parts of stage 3 share
      units.py          # one unit and its outcome
      dialogue.py       # implementer <-> reviewer rounds of a unit
      review.py         # the review gate
      epics.py          # acceptance tests and epic gate
      escalations.py    # escalations and what the answers mean
      final_check.py    # final pass against the requirements
      parallel.py       # parallel scheduling and integration
      takeover.py       # work a parallel run left behind
    adapters/
      text.py           # TextStageAdapter protocol
      anthropic_text.py # Messages API
      claude_code_text.py # text stages through the claude CLI
      coding.py         # CodingAgentAdapter protocol
      claude_code.py    # implementer and reviewer through claude -p
      claude_cli.py     # what both CLI adapters share
    ui/                 # harness ui
      server.py         # serves the page on this computer only
      app.py            # the routes
      guard.py          # who is served
      bodies.py         # request bodies
      failures.py       # errors as status and kind
      run_api.py        # API of the run page
      settings_api.py   # API of settings, documents and presets
      runs.py           # the worker run as the page shows it
      progress.py       # project state for the run page
      endings.py        # texts and options after a run
      stages.py         # stage names
      form.py           # settings form description
      documents.py      # the text files the page edits
      render.py         # documents for the approval page
      static/           # the page: ES modules, no build step
        shared/         # DOM, API, dialog, drafts
        settings/       # settings page
        run/            # run page
  tests/
    unit/               # behavior tests
    contract/           # adapter contract tests and smoke tests
    browser/            # the page in a real browser (Playwright)
    fakes/              # fake adapters and shared test helpers
    data/               # stored files from earlier versions
    test_e2e_*.py       # end-to-end pipeline tests
```

Rules of the structure:

- Test helpers used by more than one test module live in `tests/fakes` (fixtures
  in a `conftest.py`, the shared contract suites in `tests/contract`); a test
  module does not import from another test module.
- In `src/`, a module does not use another module's private members (names
  starting with `_`); what is needed elsewhere gets a public name.
- Ruff limits the complexity of a function to 12 (`C901`, checked in CI). Split a
  function that exceeds it; an exception is a `# noqa: C901` with the reason on
  the same line, and `src/` holds at most three.

---

## 3. Coding standards

- **Typed throughout.** Public functions and methods carry full type hints;
  strict type-checking passes with no ignores except where justified by an inline
  comment naming the reason.
- **Stages are pure functions over the folder.** A stage reads only its declared
  inputs and writes only its declared outputs. No stage reaches into another
  stage's files or carries hidden in-memory state between stages.
- **Side effects live behind adapters.** All network, subprocess, and container
  interaction is isolated behind the `TextStageAdapter` / `CodingAgentAdapter`
  protocols and `sandbox.py`. Business logic never calls a provider SDK or
  `subprocess` directly — it calls an adapter. This is the seam that makes the
  logic testable and the providers swappable.
- **The frozen spec is immutable.** Once `freeze.py` snapshots the spec, nothing
  rewrites it. Downstream stages read the frozen copy by hash.
- **Determinism is injected, not assumed.** Clock, UUID, and any randomness are
  passed in (or behind a small `Clock` interface) so behavior is
  reproducible and tests are stable.
- **Explicit over implicit.** No module-level mutable globals; config is passed
  in, not re-read ad hoc. Errors are raised as specific, typed exceptions, not
  bare `Exception`, and never silently swallowed.
- **Small surface per change.** Single-purpose modules with explicit typed
  interfaces — this is what lets a coding agent (and a human reviewer) work a
  ticket without loading the whole codebase into context.

---

## 4. Testing strategy

TDD is applied **where it fits**, not ceremonially. The rule is honest about this
codebase rather than mandating test-first uniformly and watching it get ignored
on the glue.

### 4.1 Test-first (write the failing test, then the code)

Apply to the deterministic logic with clear inputs and outputs — the heart of the
harness:

- `dag.py` — topological sort, cycle detection, build-order generation.
- `config.py` — validation, defaults, rejection of malformed config.
- `journal/` — write/read round-trips, and the resume-from-`progress.json`
  logic.
- `freeze.py` — snapshot + hash + invalidation.
- `budget.py` — cost accumulation, warn/halt thresholds.
- `orchestrator.py` — stage sequencing, gate handling, idempotent skip-on-unchanged.
- `prompts.py` — template rendering with variables.

### 4.2 Test-after, against fakes / contract tests

Apply to the thin glue over external systems, where "test-first" would mostly mean
testing your own mocks:

- Provider adapters (`anthropic_text.py`), the `claude -p` wrapper
  (`claude_code.py`), and `sandbox.py` container execution.
- These are validated by **contract tests**: a shared suite that any adapter
  implementation must pass against a double, ensuring every adapter honors its
  protocol's behavior identically. The real adapters are smoke-tested separately.

### 4.3 Fakes enable end-to-end pipeline tests

`tests/fakes/` provides a `FakeTextAdapter` and `FakeCodingAgent` so the
orchestrator's full pipeline can be exercised — concept → guidelines → freeze →
tickets → implement — **without real models, containers, or spend**. These fakes
are the workhorse for orchestration tests.

### 4.4 What counts as a meaningful test

The harness's review gate requires *tests green*, so "meaningful" must be defined
or the gate is hollow:

- A test asserts on **observable behavior / outputs**, not implementation details.
- A test must **fail if the behavior regresses** — a test that can't fail is not a
  test.
- **No vacuously-passing tests** to satisfy the gate.
- Edge cases are covered explicitly: empty DAG, cyclic DAG, missing input files,
  budget exceeded mid-run, crash-and-resume, gate rejection, retry-budget
  exhaustion.
- **Coverage is measured (`pytest-cov`) but not gated on a line percentage.** The
  bar is behavioral: every public behavior has a behavior-level test.

---

## 5. Workflow constraints

- **One ticket → one small change set → one PR.** Each PR maps to exactly one
  ticket and references its ID.
- **Commit messages** follow a conventional style and name the ticket
  (`feat(dag): topological sort with cycle detection [T-040]`).
- **DECISIONS.md (+ `decisions.json`)**: whenever a conflict or ambiguity is
  resolved during the build, record it — what was decided and why. Concept
  outranks guidelines in any conflict.
- **PROGRESS.md (+ `progress.json`)**: one entry per completed ticket — ticket ID,
  summary of what was implemented, and any deviations from the ticket and why.
  The journals are maintained **even though humans are building v0**, so that
  resumability and the journal format are exercised for real (dogfooding).
- **Definition of done** (per ticket): acceptance criteria met; tests meaningful
  and green; ruff and the type checker clean; journals updated; nothing
  implemented that the ticket marked out of scope.

### Review gate (applied to the harness's own construction)

Mirroring the gate the harness enforces on its targets, a ticket is complete only
when: (1) lint + strict types are clean, (2) its tests are green, and (3) a
reviewer confirms the change meets the acceptance criteria and respects
out-of-scope. We hold building the harness to exactly the standard the harness
imposes.

---

## 6. AI-coding-friendly rules

Because the harness exists to be driven by coding agents, its own codebase is
written to be agent-friendly — which, conveniently, also makes it
human-friendly:

- Explicit, typed interfaces at every module boundary, so a single ticket is
  implementable from the concept, the guidelines, the overview ticket, and the
  ticket itself — nothing more.
- Pure logic separated from side effects, so behavior can be implemented and
  tested in isolation.
- Deterministic, injected dependencies (clock, IDs), so generated tests are
  reproducible rather than flaky.
- No hidden global state and no implicit configuration reads, so an agent can
  reason locally about one module without surprises elsewhere.

---

## 7. Consolidation note

These guidelines were checked against the technical concept. No conflicts were
found at authoring time. Should implementation surface a conflict, the concept
prevails and the resolution is logged in `DECISIONS.md`.
