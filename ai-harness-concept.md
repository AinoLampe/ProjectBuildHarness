# AI Harness for Project Initialisation — Technical Concept

*Version 1.1 — implementation-ready specification (amended by T-600; see the Changelog at the end)*

This document specifies a system that takes project requirements and drives them
through to a reviewed, tested implementation, with human checkpoints where they
matter and autonomy everywhere else. It is the consolidated design agreed during
the brainstorming phase and is intended to be detailed enough to write tickets
against.

---

## 1. Goals and principles

**Goal.** The user supplies requirements (a document or inline prompt — or a draft
concept together with requirements) plus a local project folder, which may be empty
or may already contain a project. The harness produces an architectural concept,
engineering guidelines, epics and implementation tickets, and a working
implementation of **everything in the requirements** — with the user approving the
key milestones.

**Increments.** One run implements one *increment*: one immediate requirements
document applied to the current project folder. A later version of the requirements
is a new increment over the (now non-empty) folder; it is identified by the content
hash of `requirements.md` (T-620). Requirements are never deferred by the harness:
what is in `requirements.md` is built now.

**Cost principle.** The harness software is free. The only costs are model
inference (tokens), which depend entirely on the models the user selects.
Authentication is either a per-provider API key (pay-per-token) or, for Claude,
a subscription whose non-interactive "Agent SDK credit" covers headless runs
before overflowing to API rates. *Verify current pricing at run time — the
billing model for autonomous usage changed in mid-2026.*

**Design principles** (these shape every decision below):

1. **The project folder is the state.** Nothing important lives only in a chat
   context. Every stage reads files and writes files.
2. **Each stage is a pure function over the folder.** Stage *N* reads the
   artifacts of stage *N−1* and writes its own. This gives free resumability,
   single-stage replay, and trivial "fresh sessions" (a fresh session is just a
   model call whose context is only the declared input files).
3. **Artifacts are the source of truth**, not conversations. The concept is the
   *architectural* source of truth ("what to do"); the guidelines are the
   *engineering* source of truth ("how to do it").
4. **Two sources of truth, one precedence.** When concept and guidelines
   conflict, the concept wins.
5. **Spec freeze before implementation.** The agreed concept + guidelines are
   versioned and locked before any code is written.
6. **Model and agent choice everywhere**, selected per stage via configuration.
7. **Verification beats opinion.** Review gates run automated checks (tests, plus
   lint/types/build where the guidelines define them) *and* an LLM review, never
   an LLM review alone.
8. **Everything is observable and budgeted.** Every model call's prompt, model,
   token count and cost is logged; a per-run budget guard can halt the pipeline.

---

## 2. Architecture overview

```
requirements.md  +  project folder (empty or existing)
      │
      ▼
 Stage 0a requirements normalisation → Stage 0b project survey
      │
      ▼
┌─────────────────────────────────────────────────────────────┐
│ ORCHESTRATOR (CLI, external)                                 │
│  - state machine over the project folder                    │
│  - per-stage model/agent routing                            │
│  - human gates, retry budgets, budget guard, run log        │
└─────────────────────────────────────────────────────────────┘
   │            │              │                 │
   ▼            ▼              ▼                 ▼
 Stage 1a     Stage 1b      Stage 2           Stage 3
 Concept  →   Guidelines →  Tickets      →    Implementation
 (+brainstorm)(+consolidate)(overview+DAG)    (agent, sandboxed,
                                               review gates)
   │            │              │                 │
   ▼            ▼              ▼                 ▼
 concept.md   guidelines.md  tickets/*.md      src/ + journal/
```

Stage 0 (requirements normalisation, then the project survey) precedes Stage 1a. The
state machine is `requirements → survey → concept → guidelines → freeze → tickets →
implement`.

The orchestrator is a thin external program (Python or TypeScript CLI). It does
not "think" — it sequences stages, curates each stage's input context, calls the
configured model or agent, enforces gates and budgets, and records everything.
This is what makes non-Claude models possible: the concept, guidelines and ticket
stages are ordinary provider-API calls; only the implementation stage shells out
to a coding agent.

---

## 3. Project folder layout

The folder *is* the database. Canonical layout:

```
project/
  requirements.md            # user input (or attached document)
  instructions.md            # optional extra user instructions
  harness.config.yaml        # model/agent routing, gate policy, budgets, sandbox
  spec/
    requirements-normalised.md / .json  # Stage 0a output (T-680), derived + gated
    project-state.md / .json            # Stage 0b output — the project survey (T-610)
    increment.json           # the active increment: id + sha256(requirements.md) (T-620)
    concept.md               # Stage 1a output — architectural source of truth
    guidelines.md            # Stage 1b output — engineering source of truth
    checks.yaml              # check commands declared by the guidelines (T-700)
    open-questions.md        # Stage 1a brainstorming exchange (human-in-loop)
    phasing.yaml             # declared phases + active phase (single-phase by default)
    tickets/
      000-overview.md        # index ticket: epics, DAG, build order, conventions
      epics/E0N-<slug>.md    # one file per epic (goal, scenarios, requirement ids); slugs: a-z, 0-9, hyphens
      epics/E0N/acceptance/  # pending end-to-end acceptance tests (T-670)
      010-*.md ...           # one ticket per problem
    .lock/                   # frozen, versioned spec snapshots
    .history/<increment>/    # archived artifacts of earlier increments (never deleted)
    .invalidated/<version>/  # artifacts moved aside by a re-freeze or `--from`
  journal/
    DECISIONS.md             # human-readable conflict decisions
    decisions.json           # machine-readable mirror
    PROGRESS.md              # human-readable per-ticket progress
    progress.json            # machine-readable mirror (drives resumability)
    run.log                  # every prompt, model, tokens, cost, artifact hash
    tickets/<ticket-id>/     # round-NN-{resolution,review}.{json,md} (T-660)
    epics/<epic-id>/         # epic-unit rounds and acceptance-baseline.json (T-670)
  src/, tests/               # the implementation (the only thing the agent writes)
  tests/e2e/<epic-id>/       # activated epic acceptance tests (T-670)
```

A single rule keeps the system honest: **a stage may only read the input files
it declares and may only write the output files it declares.** Everything else is
off-limits to that stage.

---

## 4. Configuration (`harness.config.yaml`)

A mistake in the file ends every command that reads it with one message naming the file,
the field and the reason (for broken YAML, the line), and a non-zero exit code.

```yaml
project:
  name: my-project
  root: ./my-project
  requirements: ./my-project/requirements.md
  instructions: ./my-project/instructions.md   # optional
  mode: auto                 # auto | greenfield | existing (T-610)
  concept_draft: null        # optional user-supplied draft concept (T-630)

# Model/agent choice is per stage — choice everywhere.
# A text stage may set `max_tokens`, the output limit of one call (unset: no limit but the
# model's own maximum; API calls are streamed). The budget check before each call assumes
# the whole limit is used.
models:
  concept:    { provider: anthropic, model: claude-opus-4-8 }
  guidelines: { provider: anthropic, model: claude-sonnet-4-6 }
  tickets:    { provider: anthropic, model: claude-opus-4-8 }
  implement:  { agent: claude-code,  model: claude-sonnet-4-6 }
  review:     { agent: claude-code,  model: claude-opus-4-8 }   # stronger reviewer
  requirements: null         # text route for Stage 0a; defaults to the concept route (T-680)
  survey:       null         # agent route for Stage 0b; defaults to the review route (T-610)

requirements:
  mode: model                # model | passthrough (T-680)

gates:                       # all interactive by default (see §11)
  concept:    interactive    # mandatory
  guidelines: interactive    # may be set to auto_approve
  tickets:    interactive    # review tickets before implementation
  requirements: interactive  # the normalised requirements (T-680)
  survey:     interactive    # skipped automatically for a greenfield folder (T-610)
  phase_boundary: stop       # stop at the end of a declared phase

brainstorm:
  max_rounds: 3
  on_exhaust: proceed_with_documented_assumptions

implementation:
  order: dependency_graph    # topological sort of the overview DAG
  review:
    require_tests_green: true
    require_llm_review: true
  phasing: single            # single | concept_decides (T-620) — single is the default
  max_review_rounds: 3       # implementer/reviewer rounds per unit (T-660); replaces
                             # retry_budget, which stays a deprecated alias
                             # (max_review_rounds = retry_budget + 1)
  blocking_severities: [blocker, major]   # findings that block a pass (T-650)
  epics:
    acceptance_tests: true   # write end-to-end epic tests first (T-670)
  parallel_implementation_enabled: false   # implement independent tickets concurrently (PBH-2, §10.8)
  max_parallel_sessions: 2   # upper bound of concurrent sessions, 1..16; 1 = sequential
  parallel_link_paths: [.venv, node_modules]   # untracked dirs symlinked into each worktree
  on_exhaust: escalate_to_user

sandbox:
  file_confinement: project_root   # agent cannot read/write outside root
  code_execution: container        # untrusted generated code runs in a container
  network: offline                 # test commands: offline or full
  agent_network: full              # the agent process itself (T-740): offline or full
  agent_in_container: false        # opt-in: run `claude -p` inside the container (T-740)
  agent_env_passthrough: [ANTHROPIC_API_KEY]   # env names passed to the in-container agent
  container_image: harness.invalid/devcontainer:latest   # built from harness/docker/devcontainer
  user: host                       # host uid/gid, or `image` (rootless Docker)

budget:
  max_usd_per_run: 25
  warn_at_usd: 15
  session_reserve_usd: 2     # parallel mode: headroom reserved per in-flight session (PBH-7)

prompts:
  template_dir: ./harness/prompts  # versioned, optimised prompt templates
  version: v1
```

---

## 5. Stage contract and the orchestrator

Every stage implements the same interface, which is what makes the pipeline
replayable and resumable:

| Element        | Definition                                                        |
|----------------|-------------------------------------------------------------------|
| `inputs`       | The exact list of files the stage may read.                       |
| `outputs`      | The exact list of files the stage produces.                       |
| `model/agent`  | Resolved from `harness.config.yaml` for this stage.               |
| `prompt`       | A versioned template rendered with the stage's variables.         |
| `gate`         | Optional human checkpoint after the stage (approve / edit / reject)|
| `record`       | Appends to `run.log` and updates the machine-readable journal.     |

Of these, `inputs`, `outputs` and a `run()` that produces the outputs form the
stage's own (minimal) interface. Model/agent resolution, prompt rendering, the
gate, recording, and budget tracking are the **orchestrator's** responsibilities,
applied *around* each stage rather than implemented inside it.

The orchestrator is a state machine: `requirements → survey → concept → guidelines →
freeze → tickets → implement`. Before running any stage it checks the journal; if the stage's
outputs already exist and are unchanged, it is skipped (idempotency). On crash or
manual restart, the orchestrator reads `progress.json` and resumes at the first
incomplete unit of work.

"Fresh session for context management" is implemented structurally: each stage's
model call receives **only** its declared input files. The brainstorming chatter
of Stage 1a never reaches Stage 1b, because Stage 1b's only input is
`concept.md`.

---

Stage 0's survey has one declared-input exception: its input is "the project tree",
read through the inventory walker rather than a fixed file list. The normalised
requirements and the survey are frozen together with the spec (§8).

## 6.0 Stage 0 — requirements normalisation and project survey

### 6.0.1 Requirements normalisation (Stage 0a, T-680)

**Inputs:** `requirements.md`, optional `instructions.md`, optional draft concept.
**Outputs:** `spec/requirements-normalised.md` + `.json`. **Gate:** interactive.

The original `requirements.md` is **never modified** and stays the authority. The
normalised form is a derived, gated, frozen artifact: stable ids (`R-NNN`), one
verifiable statement per requirement, kind and priority, a **verbatim source quote**
per item, flagged ambiguities (`AMB-N`) and a coverage report (sentences no item
quotes; items whose quote is not in the original). The step may **restructure, never
reinterpret**: it adds no requirement, and anything it cannot classify is shown to
the user rather than dropped. `requirements.mode: passthrough` skips the model call.

### 6.0.2 Project survey (Stage 0b, T-610)

**Inputs:** the (normalised) requirements and the project tree. **Outputs:**
`spec/project-state.md` + `.json`. **Gate:** `interactive`, skipped automatically
for a greenfield folder.

A folder is **greenfield** when it contains nothing but harness-owned files
(`requirements.md`, `instructions.md`, `harness.config.yaml`, `spec/`, `journal/`);
anything else is an existing project. A greenfield survey is trivial and free (no
model call). For an existing project the harness builds a deterministic inventory
(directories, languages, manifests, test directories, prior increments) and makes
one read-only agent call that summarises architecture, conventions, entry points,
commands and risks. The survey is an input of the concept, guidelines and tickets
stages and is frozen with the spec.

**What belongs to the project.** The survey, the change detection of Stage 3 and the
protection of the harness's files use the same rules: tool caches, environments and `.git`
are ignored everywhere, `journal/` and the config only in the project root, and `dist/`,
`build/` and `target/` in the root or beside a package's manifest. In `spec/`, only what the
harness writes there is its own; a project's own files in that folder (e.g. RSpec or
Jasmine tests) stay part of the project, and the survey warns that the folder is shared.

## 6. Stage 1a — Architectural concept

**Inputs:** normalised requirements, `requirements.md`, optional `instructions.md`,
`spec/project-state.md`, optional draft concept (`project.concept_draft`).
**Outputs:** `spec/concept.md`, `spec/open-questions.md`, `spec/phasing.yaml`.
**Gate:** interactive (mandatory).

### 6.1 Bounded, structured brainstorming

Before writing anything, the model produces a structured `open-questions.md`
rather than free-form chatter. Each item is categorised and severity-tagged:

```markdown
## Assumptions (proceeding unless corrected)
- [low] Persistence is a single relational DB unless stated otherwise.

## Decisions needed (blocking)
- [high] Auth: session cookies or JWT? Affects the API layer design.

## Suggested improvements (optional)
- [med] Add rate limiting at the gateway; cheap insurance for a public API.
```

A blocking question can carry two to four proposed answers, each with its
consequence and one marked as recommended; the user chooses one, writes an own
answer or defers. An item that Claude sends as a plain sentence is accepted and
given an id.

Every item carries an id (`A-n`, `Q-n`, `S-n`). The session is **interactive** and
decided **per item**: the user can *answer*, *accept*, *reject* or *defer* it. Accepted
suggestions and rejected assumptions are recorded as decisions; a rejected assumption
becomes a blocking question in the next round; `defer` records "deferred to a later
increment". The concept writer receives question/answer **pairs**, never bare answers.
Ambiguities flagged by Stage 0a seed the first round.

**Draft-concept input (T-630).** If the user supplies a draft concept, the harness
skips the from-scratch write: the draft is interviewed (gaps, contradictions, missing
readiness items) and the answers are folded into it (revise, not rewrite).

The model incorporates the answers. The loop is **bounded** by `brainstorm.max_rounds`
(default 3). If unresolved blocking items remain after the cap, the harness does
**not** loop forever — it records explicit assumptions for each open item and
proceeds (`proceed_with_documented_assumptions`). This guarantees termination.

### 6.2 Writing and self-review

1. The model writes `concept.md` once all blocking questions are resolved or
   assumed.
2. It then runs a **self-review pass** checking the concept for inconsistencies,
   gaps, and whether it is specified enough to enable ticket writing. Any *new*
   blocking question discovered here re-enters the interactive loop (still
   subject to the round cap).
3. The concept is "ready" only when it satisfies an explicit readiness checklist
   (see 6.4). Readiness is the model's structured self-assessment with evidence
   (T-720); a failed item becomes a blocking question in the (shared, bounded)
   interview loop rather than aborting the stage.

### 6.3 Phasing (single-phase by default)

Requirements are **immediate**: everything in them is in scope for the increment. The
default `implementation.phasing: single` forbids the concept author from deferring
scope. The concept's `## Phasing` section is optional (its heading may be
numbered): a concept without it has no phases, and a concept that declares phases
is sent back once for folding and then rejected.

Phasing remains available, dormant, under `implementation.phasing: concept_decides`.
Then the concept author may declare phases and write `spec/phasing.yaml`:

```yaml
phases:
  - id: phase-1
    name: Core MVP
    scope: "Auth, project CRUD, single-user."
    active: true
  - id: phase-2
    name: Collaboration
    scope: "Sharing, real-time editing."
    active: false
stop_after_active_phase: true
```

With phasing declared, only the **active phase** is implemented and the harness
stops at the phase boundary awaiting a go-ahead; deferred-phase tickets are archived
under `spec/tickets/deferred/<phase>/` and promoted by `harness phase`. In `single`
mode no deferred tickets exist: later versions of the requirements are new
increments, which closes the former open item on cross-phase ticket archiving.

### 6.4 Concept readiness checklist (gate criteria)

The concept is approvable only if it specifies: the component breakdown and their
responsibilities; the data model / key entities; external interfaces and
integrations; the technology stack; the major data and control flows; non-
functional constraints (performance, security, scale) where the requirements
imply them; and, under `concept_decides`, a phasing decision. Where a concept
leaves phasing open there, the gate says so and nothing is phased; a concept
that loses phases already declared is refused.

---

## 7. Stage 1b — Engineering guidelines

**Inputs:** `spec/concept.md` and `spec/project-state.md` (fresh context — no
brainstorming history).
**Outputs:** `spec/concept.md` revised only with the user's approval,
`spec/guidelines.md`.
**Gate:** interactive, but may be configured to `auto_approve`.

1. **Generate guidelines** from the concept: general software best practices plus
   guidelines specific to this project's stack and needs, and explicitly
   AI-coding-friendly rules. Meaningful automated tests are mandated by default,
   with a test-first discipline applied where it fits the code, and the review
   gate requires them green. (How strictly test-first applies — versus test-after
   against fakes for thin glue over external systems — is a guideline-level
   refinement per codebase.) Alongside this: conventions for linting/formatting,
   error handling, logging, naming, commit/PR structure, and directory layout.
   This stage is largely autonomous; the user may be consulted but is not
   required.
2. **Consolidation check.** The guidelines and concept are checked for conflicts.
   If any exist, a harmonisation step resolves them — **the concept always wins**
   ("what" outranks "how"). Any change to the concept is recorded.
   A change to the concept is only proposed: it is shown with its reason and a diff and
   approved under the concept gate before anything is frozen. If the user rejects it, the
   approved concept stays exactly as it is and the guidelines are written again to fit it.
   `spec/phasing.yaml` follows every newly approved concept; the active phase stays.
3. The guidelines declare the project's **check commands** (test, lint, format, types,
   optional e2e) in a fenced YAML `checks:` block, extracted to `spec/checks.yaml`
   and frozen (T-700). They are seeded from the survey's detected commands.
4. Both artifacts are emitted for later use and added to the project folder.

---

## 8. Spec freeze

After the guidelines gate, the orchestrator snapshots `concept.md`, `guidelines.md`,
`project-state.md`, the normalised requirements and `checks.yaml` into `spec/.lock/<timestamp>/` with content hashes recorded in
`run.log`. Stages 2 and 3 reference the **frozen** spec. This prevents silent
drift between what the user approved and what gets built. Re-running an earlier
stage produces a new frozen version and invalidates downstream outputs.

---

## 9. Stage 2 — Epics and implementation tickets

**Inputs:** frozen `spec/concept.md`, `spec/guidelines.md`, `spec/project-state.md`,
the frozen normalised requirements, `spec/phasing.yaml`.
**Outputs:** `spec/tickets/000-overview.md`, `spec/tickets/epics/E0N-*.md`,
`spec/tickets/0NN-*.md`, plus a `tickets.zip`.
**Gate:** interactive (review the plan before implementation).

### 9.0 Two-level generation: epics, then tickets

One `epic_plan` call produces a validated `EpicPlan` (overview prose plus epics);
then one `epic_tickets` call per epic, in epic order, produces that epic's tickets.

An **epic** is a vertically cohesive slice of the concept delivering one externally
observable capability (a feature, a bounded context, or a foundation such as
scaffolding/tooling), verifiable on its own by an end-to-end acceptance test that can
only pass once all of its tickets are done. An epic has 3–10 tickets; every ticket
belongs to exactly one epic; **every increment has at least one epic** — a small
project is one epic. Each epic lists acceptance scenarios (Given/When/Then, observable
through the public interface) and the requirement ids (`R-NNN`) it delivers; every
`must` requirement must be covered by at least one epic.

**Epic DAG and closure rule.** Epics may depend on epics (acyclic). A ticket may
depend on a ticket of another epic **only if its epic declares a dependency on that
epic**. **Build order** = epics in topological order, then tickets in topological
order within each epic.

### 9.1 The overview / index ticket (`000-overview.md`)

Written first. It defines the **epic order and ticket ids per epic**, the dependency
graph, the build order and the conventions every ticket must follow.

### 9.2 Ticket schema

Each ticket is a markdown file with at least:

- **Goal**, **Creates / changes**, **Acceptance criteria**, **Out of scope**;
- **Connections** — blocks / relates to / depends on (ticket ids);
- **Tests** (`### Tests`, mandatory) — the test paths the review gate runs for it;
- **Epic** (`### Epic`, mandatory) — the id of the epic it belongs to.

### 9.3 Granularity rule

**One problem, one ticket.** Each ticket must be implementable and reviewable with
**minimal context**: from the concept, the guidelines, the overview, **its epic file**
and the ticket itself. Tickets that are too large are split; trivial tickets are merged.

### 9.4 Phase scoping

Only under `implementation.phasing: concept_decides`: tickets are written for the
active phase and later phases are archived (§6.3). In `single` mode this does not
apply.

---

## 10. Stage 3 — Implementation

**Inputs:** frozen `spec/concept.md`, frozen `spec/guidelines.md`, frozen
`spec/checks.yaml`, the epic files and all `spec/tickets/*.md`.
**Writes:** `src/`, `journal/DECISIONS.md` (+`decisions.json`),
`journal/PROGRESS.md` (+`progress.json`).
**Agent:** configured coding agent (default: Claude Code via the Agent SDK, run
headlessly with `claude -p`), running inside the sandbox (§12).

### 10.1 Bootstrapping prompt (injected once)

The agent is instructed to read, in order: the concept (architectural source of
truth), the guidelines (engineering source of truth), the overview ticket, then
the remaining tickets — to gain a complete picture before writing code. Conflicts
between documents are resolved by a reasonable decision **documented in
`DECISIONS.md`** (concept outranks guidelines). Anything genuinely ambiguous is
**escalated to the user before proceeding**, not guessed.

### 10.2 Dependency-ordered execution

Tickets are implemented in the **build order**: epics in topological order, tickets in
topological order within each epic — not in arbitrary order. This guarantees dependencies exist before their
dependents and opens the door to parallelising independent branches later.

### 10.3 Per-unit review dialogue (tests + LLM review)

A **unit** (a ticket `T-0NN`, `E0N::acceptance-test`, `E0N::close`, or
`__final_acceptance__`) is complete only when it passes both checks, exchanged in
**rounds**. A round is one implementer (IA) turn — code plus a `ResolutionReport` —
followed by the objective checks and, only if they are green, one reviewer (RA) turn
producing `ReviewFindings`. Both turns are **fresh `claude -p` processes**; the round
artifacts under `journal/tickets/<id>/round-NN-*` are the memory (principle 1).

The reviewer (like the survey) only has the tools `Read`, `Glob` and `Grep`, and loads no
settings and no MCP servers, so no setting of the user or project lets it change files. The
implementer loads the user's and project's settings as `claude` normally does.

The prompt reaches `claude -p` on standard input, not as an argument, so its length is not
limited by the operating system. Of each automated check's output at most 20,000 characters
go into a prompt: the end of stdout and of stderr, where stderr takes no more than half if
stdout needs the rest.

1. **Automated checks green (objective).** The unit's tests plus the check commands
   declared in `spec/checks.yaml` (default: pytest, ruff, pyright). A failure becomes
   synthetic `F-OBJ-N` blocker findings and the reviewer turn is skipped.
2. **LLM review (semantic).** A separate read-only reviewer returns the full findings
   **ledger**: findings with stable ids (`F-NNN`), a severity (`blocker` > `major` >
   `minor` > `nit`), category, location, required action and a status (`open`,
   `resolved`, `declined_accepted`, `declined_rejected`). Only findings in
   `implementation.blocking_severities` block a `pass`; every finding must still be
   fixed or explicitly declined. A `pass` with an open blocking finding is downgraded.
   An open finding the reviewer leaves out of its answer is carried over as `open`, so
   silence cannot resolve it; the harness's own `F-OBJ`/`F-RPT` findings are created
   anew each round instead.
   With `require_llm_review` switched off in the middle of a unit, nothing can verify such a
   finding: an open blocking one stops the unit with an escalation that offers to close it
   (accept or waive). With the review switched on again instead, the finding goes on into
   the next round after any answer. Findings that do not block are left open and the run
   names them.
3. **Fix or argue.** For every open or declined-rejected finding the IA's
   `ResolutionReport` carries a response (`fixed`, `partially_fixed`, `declined` +
   explanation). The reviewer settles each dispute in the next round
   (`declined_accepted` or `declined_rejected`). A missing or invalid report becomes a
   synthetic `F-RPT-N` finding.
4. **Single journal writer.** The implementer no longer writes `DECISIONS.md`; the
   report's `decisions` are written by the orchestrator. An implementer's open
   question is an `ambiguity` escalation **before** any review (§10.1: never guess).

**Changed files.** The reviewer gets the files the implementer call added, changed or
deleted (deleted ones are marked). The implementer must not write the harness's own files:
what it keeps in `spec/` (except the pending acceptance tests an acceptance-test unit writes), `journal/`,
`harness.config.yaml`, `requirements.md` and `instructions.md`. Changes there during a call
are undone, what was written is kept under `journal/reverted/<unit>/round-N/`, and the round
fails with the finding `F-OBJ-H1`. This also catches your own edits to these files made
while a call is running; they are kept there too. It is a safety net, not a sandbox.

- **Parallel mode:** besides the session's worktree, the project's own `spec/` and input
  files are compared with their state before an epic's sessions started, after every call,
  and restored; the run says so, and no unit is blamed, because the writer cannot be told.
  The project's `journal/` is **not**, because the harness writes it all the time.
- **Killed run:** while a call runs, the state before it is kept beside the project in
  `.<project>-harness-guard/`. The next `harness run` compares, saves the earlier versions
  in `journal/reverted/interrupted-<time>/`, names what differs and stops once. It changes
  nothing itself, because you may have edited files since.
- **Not seen:** writes elsewhere outside the working directory, files behind links that
  already existed. To prevent writes outside it, run the agent in the sandbox
  (`agent_in_container`); the host backend cannot.

### 10.4 Round cap and escalation with proposals

At most `implementation.max_review_rounds` (default 3) rounds run per unit. On
exhaustion the harness **stops and escalates** with the open ledger and a numbered list
of concrete **proposals** (accept the argument, waive, split, change approach, amend
the criteria), one of them recommended, that the user can pick with `harness resolve
--choose N`. Open questions of the implementer likewise come with proposed answers and a
recommendation (`--choose N` once per question, in their order). A resolved
escalation restarts the unit at round 1 with a fresh cap. Each completed round is
persisted, so a crash resumes at the next round.

The answer is binding for implementer and reviewer. `accept_argument` and `waive` close
the findings the proposal names: they stay in the journal as closed by the user and do not
block again. If no blocking finding is left and the checks pass, the unit is finished
without another round (in parallel mode the escalated code is kept on a
`harness/escalated-*` branch for this). Closures hold for the work they were given for:
after an edit of the ticket or a rebuild nothing is closed any more. Failed
tests, lint or type checks cannot be closed. All other answers are passed on as an
instruction only; the harness does not split or change tickets itself.

**Phases (§9.4).** Each phase ends with the gates of all epics that got new tickets, the
full test run and the final check. An epic without tickets in the active phase is not
started; a split epic's prompts and the final check name the tickets of later phases, so
that they are not judged yet. Only a phase that is followed by another one stops at the
boundary; after the last one the run ends as finished.

**Differences in the final check (§10.6).** When the final check finds unmet
requirements, the run finishes its work and ends with a warning (exit 4). The check does
not count as done, and every further `harness run` shows the difference until the user
answers with `harness resolve` (no `--ticket`):

- `--choose 1`: the next run writes one more epic with tickets for the missing
  requirements, implements and reviews them and repeats the check. `requirements.md` stays
  as it is and finished tickets stay finished. Without this choice no ticket is created.
- `--choose 2` or `--answer "..."`: the check runs again and is told what was accepted; an
  accepted difference is not reported again.

### 10.5 Journals (human- and machine-readable)

- **DECISIONS.md / decisions.json** — every conflict and the reasoning, so a
  human can audit and the orchestrator can reason about state.
- **PROGRESS.md / progress.json** — one entry per unit: unit ID, rounds used, summary of
  what was implemented, and any deviations from the ticket and why.
  `progress.json` is the basis for crash recovery and resumability.

### 10.6 Final acceptance pass (closing the loop)

After all tickets and epic gates pass, a final pass first runs the objective
regression net (all activated epic tests plus the full suite), then validates the
**assembled implementation against the original `requirements.md`** — not just against
the tickets — **per requirement id**: one `drift` finding per unmet id. Tickets can faithfully implement a concept that has drifted from what the
user actually asked for; this pass catches that. Then a confirmation prompt is
sent to the user.

### 10.7 Epic gate

R6: every epic is verified by an end-to-end test written **first** (TDD).

- **Acceptance-test unit (`E0N::acceptance-test`).** At epic start an IA turn writes
  tests for the epic's scenarios into the **pending** location
  `spec/tickets/epics/E0N/acceptance/` — outside the target's test tree so no ticket
  gate ever collects them. They are linted, executed once, and the expected red is
  recorded in `journal/epics/E0N/acceptance-baseline.json` (a *green* baseline is a
  `major` finding: the test does not test the epic). Then an RA review of the tests
  runs through the dialogue. Disabled by `implementation.epics.acceptance_tests: false`.
- **Gate at epic end (`E0N::close`).** The pending tests are activated into
  `tests/e2e/E0N/`; the e2e tests and the full suite plus linters must be green and an
  RA reviews the epic as a whole. On failure the §10.3 dialogue runs on the
  `E0N::close` unit (a weakened or deleted acceptance test is a `blocker`);
  exhaustion escalates with kind `epic_gate` and proposals.

### 10.8 Parallel implementation (PBH-2)

Off by default. With `implementation.parallel_implementation_enabled: true` and
`implementation.max_parallel_sessions` above 1, independent tickets are implemented
concurrently; with the switch off, or with a limit of 1, the run is the sequential
one described above, unchanged. Turning it on is recorded as a decision.

- **Batches.** `dag.py` derives waves of tickets whose dependencies are done (shown by
  `harness status` as *planned batches*). The scheduler does not wait for a whole wave:
  a ticket starts as soon as everything it depends on has been **merged**. Epics never
  overlap: the acceptance-test unit runs first and the close gate last, both as barriers
  on the integrated tree; the final full-suite check and acceptance pass stay at the end.
- **Isolation.** The project root becomes a git repository whose checked-out branch is
  the integration branch `harness/integration` (a baseline commit is made; `journal/`
  is never versioned). Every session works in its own git worktree on `harness/unit-<id>`,
  created from the current integration commit, with its own sandbox and container mount.
  Worktrees live next to the project in `.<project>-harness-worktrees/`. `git` is required.
- **Shared state.** Journal, run log and budget guard are guarded by locks. Before a
  session starts, `budget.session_reserve_usd` is reserved against `max_usd_per_run`, so
  N sessions together cannot overshoot the cap; when nothing more can be reserved, no new
  session starts and running ones finish. Run-log entries carry the session (unit id).
- **Integration.** A finished unit is merged in a separate merge worktree, one at a time;
  the full suite runs on the merged tree and only then is the integration branch advanced.
  On a conflict: (1) a resolver agent (`merge_resolve` prompt) resolves the markers and the
  normal checks plus reviewer rounds judge the resolution (unit `T-010::merge`); (2) if that
  fails — or the merged tree is red — the unit is re-implemented on the updated integration
  branch with a note; (3) if that fails too, an escalation of kind `merge_conflict` with
  proposals is raised. A re-implementation that does not pass review keeps its own
  escalation (with its findings and proposals). Either way the work of each attempt that changed
  something is kept on a `harness/escalated-*` branch, and the open escalation names it. Outcomes (clean /
  resolved / reimplemented / escalated) are in `journal/merges.json` and `harness status`.
- **Failure isolation and resume.** An escalated unit blocks only its transitive dependents
  (and later epics depending on its epic); independent work continues and all open
  escalations are returned as blocking questions at the end; `harness run` then says that it
  needs input and exits with 5, like a sequential run. On resume, merged units are
  skipped and leftover worktrees and unit branches are removed, so unfinished units start over.
  An error while merging (usage limit, budget, failed call) starts no new ticket, lets
  running sessions finish and ends the run; a finished unit that could not be merged is kept
  on `harness/pending-<unit>` and merged by the next run without implementing it again,
  unless what it was judged against has changed. Only parallel mode picks such a unit up. A
  sequential run stops before implementing anything (exit 7) and says so: switch parallel
  mode on again, or rename the branch to have the unit implemented anew. Held-back work whose
  ticket has changed since is moved to `harness/held-back-<unit>`, which no run deletes, and
  the unit is implemented again; either mode says so. After a git error while merging, the
  finished work is kept on such a branch too, and the escalation names it.
- **Switching to sequential mode.** A sequential run takes no record of a parallel session for
  work in the project. If the answered escalation's code is only on its branch, the run stops
  (exit 7) until it is merged, the branch is renamed (the unit is then implemented again, and
  the answer closes nothing without its code) or parallel mode is on again. The work of an
  interrupted unit is moved to `harness/held-back-<unit>`, and the unit is implemented again.
- **Prerequisites and limits.** The first parallel run turns the project root into a git
  repository on `harness/integration` and commits it as a baseline (except `journal/`,
  caches and secret files). An existing repository (also a git worktree) must have no
  uncommitted changes apart from the harness's own files (what it writes in `spec/`, `tests/e2e/<epic>/`, the concept draft,
  `requirements.md`, `instructions.md`, `harness.config.yaml`, `tickets.zip`); otherwise
  the run stops before committing anything (exit 7). Its history is kept, and the run
  says that the branch changed and how to get back. Secret files (`.env` and `.env.*`,
  `*.env`, `*.pem`, `*.key`, key stores, SSH keys, `credentials.json`, `secrets.*`; not
  `.example`/`.sample`/`.template`/`.dist`) are never committed by the harness, and the
  run names them; sessions therefore do not see them. Once on the integration branch,
  what lies in the project root is committed by the run. Unversioned dependency directories are symlinked
  from the project root into every worktree (`implementation.parallel_link_paths`, default
  `.venv` and `node_modules`; entries that do not exist are skipped, paths must be relative
  and inside the project). All sessions therefore share one environment: a unit that
  installs packages changes it for the others.
  A session's container mounts each of these directories read-only at the path it has on the
  computer, so a session running tests or an agent in a container cannot change what the
  others use; installing there, or a tool writing its cache inside `node_modules`, fails. An
  agent running on the computer itself can still write through the link. What was installed
  on the computer may not fit the container: a `.venv` created there points to the computer's
  Python (and on macOS holds macOS binaries, as `node_modules` may). Then build the
  dependencies into `sandbox.container_image` and remove the entry from
  `parallel_link_paths`. Nothing is mounted on Windows, where creating the links also needs
  Developer Mode or an elevated terminal (the run stops with a message otherwise), and `git` does not work inside a
  session's container, because the folder's `.git` points outside it. Links from inside such a
  directory back into the project (workspaces, editable installs) do not resolve either, and
  nothing is mounted for a project that itself lies under `/workspace`. Anything not listed is absent in the
  worktrees, so the test image must provide it. A unit that could not be integrated keeps its work on `harness/escalated-<unit>`
  (`-2`, `-3`, ... for further attempts; no kept branch is ever overwritten).
  Merge order among units that finish at the same moment is by ticket id; otherwise it
  follows completion order, so which of two overlapping units meets the conflict can vary.
- **Cost and limits.** Parallel sessions spend the budget — and, with a subscription,
  the usage limits (PBH-3) — faster; they do not make the run cheaper. Conflict handling
  adds agent calls. Raise `max_parallel_sessions` only when tickets are really independent.

---

## 11. Human-in-the-loop gates

Gates are **interactive** by default. At each gate the user can **approve**,
**edit** (modify the artifact, then approve), or **reject** (send it back with
feedback). An unknown answer or an abandoned edit asks again; it never rejects.
Gate policy is configurable per stage so a trusted, well-understood
project can run more autonomously (e.g. `guidelines: auto_approve`). The phase
boundary is itself a gate: `phase_boundary: stop` halts after the active phase.

The feedback of a rejection is used to create the result again, once: right away
during `harness run`, or on the next run after `harness gate --reject` or after a
second rejection, also with `auto_approve`. If any file of the result was edited since
the rejection (also a single ticket, epic or check file), nothing is generated again;
the result is shown for approval. `checks.yaml` and `phasing.yaml` are written from the
approved text: an edit to them is copied to `spec/.invalidated/` and the run says where
to make it. `harness phase` waits while a rejection of the concept or tickets is unused. Tickets of a rejected attempt are moved to
`spec/.invalidated/`.

`harness status` lists every approval, also the survey's, as the next run will see it:
`pending` when the file was changed, removed or left unfinished since the decision. The
survey of a greenfield folder is `not needed`.

| Gate            | Default     | Purpose                                            |
|-----------------|-------------|----------------------------------------------------|
| Requirements    | interactive | Show the normalised requirements (Stage 0a).       |
| Survey          | interactive | Show the project survey; skipped when greenfield.  |
| Concept         | interactive | Mandatory — the spec foundation.                   |
| Guidelines      | interactive | May be auto-approved.                              |
| Tickets         | interactive | Review the plan before code is written.            |
| Phase boundary  | stop        | Only with `phasing: concept_decides`.              |
| Epic gate       | automatic   | Epic e2e tests + review at the end of each epic.   |
| Escalation      | on demand   | Review rounds exhausted or ambiguity; carries numbered proposals (`harness resolve --choose N`). |

---

## 12. Sandboxing

Two distinct concerns, both required because the agent must run the tests (and
therefore execute generated code):

1. **File confinement.** The agent may only read/write inside the project root.
   Enforced via the agent's working-directory restriction and tool allow/deny
   rules (`--allowedTools`, permission rules). This protects the rest of the
   user's machine.
2. **Code-execution isolation.** Because the generated code is untrusted, tests
   and build commands run inside a **container** (a devcontainer/Docker image),
   with the project folder bind-mounted and **network disabled by default** (or
   full access only where dependency installation needs it). The strongest setting
   uses an ephemeral container per run.

The agent process itself needs the Anthropic API, so there are **two network
policies**: `sandbox.network` (test execution, offline by default) and
`sandbox.agent_network` (the agent; default `full`, as it needs its API). With
`sandbox.agent_in_container: true` the agent (`claude -p`) runs inside the container,
with credentials passed by environment *name* only (`sandbox.agent_env_passthrough`),
so confinement is enforced by the container rather than by tool deny-lists (T-740).

`sandbox` in the config selects the level. Both settings are `offline` or `full`; package
installation that needs the registry needs `full`. Limiting access to certain addresses is
not possible yet (§20).

**Setup problems are not test failures.** Before the first paid call, `harness run`
checks that Docker runs and the configured image is available (it pulls a missing
image), and stops otherwise. During a run, a container that cannot run a check
(Docker unreachable, `docker run` exit code 125, or Docker reporting with 126/127
that the command itself is not executable or missing) stops the run without using a review round;
the command exits with code 7 and the next `harness run` resumes. The same holds for
the in-container agent and reviewer. Exit codes 126/127 that come from inside a
running command (for example a test script calling a missing binary) stay an
ordinary failed check.

**A failed model call is not a result.** An implementer, reviewer or final-check call
that returns an error (or times out) uses no review round and is not recorded as done:
the run stops with the original message (exit code 8) and the next `harness run`
resumes. Rate limits and server or connection errors are first retried a few times with
backoff, in both backends. A timed-out implementer or reviewer call is not retried
automatically (it already ran for up to `implementation.agent_timeout_s`); running
again resumes it. An answer that arrived but is not the expected JSON is still
judged as before.

**A red acceptance baseline means that tests ran and failed.** For a test command
that names pytest directly (`pytest`, `python -m pytest`, `uv run pytest`), only
exit code 1 counts; collection errors and "no tests
collected" are returned to the test writer as a finding. Other test tools only tell
success from failure (also `make test` or `tox`, even if they run pytest), so for them every non-zero exit code (except the setup codes
above) counts as red.

**Time limits and stopping.** Every Claude call, test command and container has a time
limit. When it expires, and on Ctrl-C or SIGTERM, the whole process tree is ended and the
container removed. A test command that timed out is a failed check whose output says so; a
Claude call that timed out halts the run (`call_failed`) and the next run resumes the unit.

---

## 13. Model and agent pluggability

A uniform **adapter interface** decouples orchestration from providers:

- **`TextStageAdapter`** (concept, guidelines, tickets): `generate(prompt, files)
  -> GenerationResult`, where the result carries the generated text **and token
  usage** — so the run log (§14) and the budget guard have the numbers they need.
  Implementations: Anthropic, OpenAI, others — each behind the same interface, so
  adding a provider is configuration plus a small adapter, not a rewrite.
- **`CodingAgentAdapter`** (implementation): `run(workdir, prompt, sandbox) ->
  AgentResult`, carrying the outcome plus usage/cost. Implementations: Claude
  Code / Agent SDK (default), OpenCode, others.

Per-stage routing in `harness.config.yaml` means the concept can be written by
one model, tickets by another, and code by a third, including paid-subscription
models where the chosen provider supports it.

---

## 14. Observability, cost and budget

- **run.log** records, for every model/agent call: stage, provider, model,
  prompt template + version, input/output token counts, estimated cost, wall
  time, and the content hash of each artifact written. This is what makes prompt
  optimisation (an explicit project goal) measurable and A/B-testable.
- **Budget guard.** The orchestrator tracks cumulative spend against
  `budget.max_usd_per_run` and warns at `warn_at_usd` — important because a multi-stage,
  multi-model pipeline with review gates can be expensive. It starts no call whose worst
  case would exceed the cap. A call that was made is always counted and logged, also when
  it cost more than expected; after that no further call is started, in parallel sessions
  either.

---

## 15. Prompt management

Every injected prompt is a **versioned template file** under
`prompts.template_dir`, rendered with stage variables — never a hard-coded
string. This serves the project goal that "every injected prompt should be
optimised for an AI" and lets prompts be improved and compared without code
changes. Templates exist for: Stage 1a brainstorm, Stage 1a concept-write, Stage
1a self-review, Stage 1b guidelines, Stage 1b consolidation, Stage 2 tickets,
Stage 3 bootstrap, and Stage 3 review-gate. (Optimised first drafts of these can
be authored as the first implementation ticket of the harness itself.)

A text stage also declares its input documents. A document the rendered prompt already
contains (its placeholder on lines of its own) is not sent a second time; one it does not
contain, for example with an own template without the placeholder, or when the model is
asked again after an invalid answer, is attached ahead of the prompt under its file name.

---

## 16. Failure handling and resumability

- **Ambiguity** → ask the user before proceeding (never guess).
- **Conflict between documents** → reasonable decision, recorded in DECISIONS.md.
- **Review-gate failure** → retry up to the budget, then escalate to the user.
- **Crash / interruption** → resume from `progress.json`; completed, unchanged
  units are skipped; the first incomplete unit is re-run.
- **Changed spec or rebuilt stage** → progress and review rounds belong to the
  tickets they were made from. When the tickets are written anew (changed concept or
  guidelines, `--from tickets`), or with `--from implement`, they are moved to
  `spec/.invalidated/<version>/journal/` and every ticket and epic gate is
  implemented and reviewed again. The code stays; in such a rebuild an epic
  acceptance test that already passes is not a finding. Acceptance tests the earlier
  build added to `tests/e2e/` are moved aside with the results. A hand-edited ticket
  or epic is noticed by the hash kept with its result and is built again. An
  escalation and its answer apply only to the increment and the set of tickets they
  were raised for; older ones stay in the journal. An answer
  recorded without a build number (by an older harness) is not applied: where it
  would still count, the next run asks the question again.
- **Interrupted stage** → a stage counts as created only when all its steps have
  finished. It is marked in `journal/unfinished-stages.json` while it runs; an
  interrupted stage runs again and its partial output is moved to
  `spec/.invalidated/`. The message names each
  file, and says if it was changed after the harness wrote it (`journal/written.json`);
  the new result of such a stage is not approved without the user, also with
  `auto_approve`. A spec version without `manifest.json` (written last) is not
  a freeze and is replaced.
- **New increment** → a changed `requirements.md` starts a new increment; the previous
  spec is archived under `spec/.history/<increment>/`. A new increment is **refused**
  while any escalation is open.
- **Round-level crash** → each completed review round is persisted; a restarted run
  resumes at the next round with the ledger from disk.
- **Upstream change** → re-running an earlier stage re-freezes the spec and
  invalidates downstream outputs, forcing a clean rebuild from that point.

---

## 17. Entry point and interface

**CLI first.** It is the fastest path, is scriptable, and maps cleanly onto
interactive gates.

```
harness run    --project ./my-project        # run the full pipeline
harness run    --project ./my-project --from tickets   # resume from a stage
                                             # (requirements|concept|guidelines|tickets|implement)
harness run    --project ./my-project --answers-file answers.json   # scripted interview
harness survey --project ./my-project        # re-run Stage 0b
harness resolve --project ./my-project --ticket T-010 --choose 2    # pick a proposal
harness status --project ./my-project        # show journal / progress
harness gate   --project ./my-project --approve|--edit|--reject
```

**Web page.** `harness ui --project ./my-project` serves a local page for the
same flow: settings, start, stop and resume, the interview, approvals,
escalations, phases and progress (`harness/docs/settings-ui.md`). It has no
rules of its own. A run it starts is a worker process that executes the same
orchestrator and ends with the server; one run at a time can work on a project,
whether it was started on the page or in a terminal. Runs that outlive the
server, several projects or users and remote access are not part of it.

---

## 18. On "a single Claude Skill"

A single chat Skill is the wrong shape for the **whole** harness: a Skill runs in
one Claude context, cannot natively call non-Claude providers, and cannot give
true fresh sessions between stages — which breaks both the model-choice and the
context-management requirements. Skills are, however, the right shape for the
**behaviours inside** the harness (brainstorming, ticket-writing, the review
gate), which become reusable skill/subagent definitions the orchestrator injects.

If an all-Claude version were ever wanted (accepting the loss of multi-provider
choice), the viable form is not a chat Skill but **Claude Code / the Agent SDK as
the orchestrator itself**, using subagents — which carry isolated context — for
each stage. That is a legitimate v0.

---

## 19. Build roadmap for the harness

- **v0 — Walking skeleton.** CLI orchestrator; folder-as-state; Claude for all
  text stages and Claude Code for implementation; interactive gates; file
  confinement + container execution; run.log + budget guard. Single provider.
- **v1 — Increments, epics, review dialogue.** Requirements normalisation and project
  survey; the increment model; interviews with per-item decisions; epics with
  end-to-end acceptance tests; the implementer ↔ reviewer dialogue with findings and
  proposals; declared check commands; agent sandboxing.
- **v1.x — Pluggability.** Provider adapters beyond Anthropic; OpenCode as an
  alternative coding agent; prompt template versioning + A/B.
- **v2 — Scale and UX.** Parallel implementation of independent epics and DAG
  branches; web page for gates (`harness ui`).

---

## 20. Open items for future refinement

- Non-Python toolchains in the default container image (the Python image with `claude` is
  in `harness/docker/devcontainer`; see `harness/docs/container-image.md`).
- Limiting the container's network to certain addresses (a proxy or DNS filter in the
  image) is still open: `sandbox.network` and `sandbox.agent_network` are `offline` or
  `full`.
- Epic-level parallelism (the epic DAG already exposes independent epics).
- Optimised first-draft text for each prompt template (best produced as the
  harness's own first ticket).

---

## Changelog

**PBH-2** — §4 config (`parallel_implementation_enabled`, `max_parallel_sessions`,
`budget.session_reserve_usd`); new §10.8 parallel implementation.

**1.1 (T-600)**

- **§1 Goals** — input is requirements plus the current folder (empty or not); one run
  = one increment (R1, R2).
- **§2 Architecture** — Stage 0 precedes Stage 1a; new state machine (R1, T-680).
- **§3 Layout** — new spec artifacts, history, round journals, `tests/e2e/`.
- **§4 Config** — project mode/draft, requirements/survey routes and gates, phasing,
  `max_review_rounds`, blocking severities, epics, agent sandbox knobs.
- **§5 Stage contract** — the survey's project-tree input; Stage 0 listed.
- **§6.0 (new)** — requirements normalisation (T-680) and project survey (T-610).
- **§6.1 Interview** — per-item decisions, draft-concept input, structured readiness (R3).
- **§6.3 Phasing** — single-phase default, `concept_decides` opt-in; closes the
  cross-phase archiving item (R2).
- **§7 Guidelines** — declared check commands; survey as input (T-700, T-610).
- **§8 Freeze** — also snapshots survey, normalised requirements and checks.
- **§9 Stage 2** — epics, closure rule, two-level generation, mandatory `### Tests`
  and `### Epic` (R4).
- **§10.3–10.4** — review dialogue replaces the retry budget (R5).
- **§10.6 Final acceptance** — per requirement id, objective regression net first.
- **§10.7 (new)** — epic gate and acceptance tests (R6).
- **§11 Gate table** — requirements, survey, epic gate, escalation with proposals.
- **§12 Sandboxing** — agent network policy and in-container agent (T-740).
- **§16 Failure handling** — new-increment refusal, round-level resume.
- **§17 CLI** — `survey`, `resolve --choose`, `--answers-file`, `--from requirements`.
- **§19 Roadmap** — v1 redefined; pluggability to v1.x; parallel epics to v2.
- **§20 Open items** — removed cross-phase archiving and escalation UX; added epic
  parallelism, non-Python toolchains, allowlist enforcement.
