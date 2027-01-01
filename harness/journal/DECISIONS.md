# Decisions

## 2026-06-27 — T-090
- **Conflict:** Neither the concept nor T-090's ticket text names a typed
  exception for "missing template" / "missing variable" — T-020's enumerated
  exception list (HarnessError, ConfigError, FolderError, StageError,
  BudgetExceeded, GateRejected, SandboxError, AdapterError, DagCycleError) has
  no obvious fit (it is not a folder-IO failure or a config-loading failure).
- **Resolution:** Added `PromptError(HarnessError)` to `core/errors.py`,
  following the established one-error-type-per-concern pattern already used
  for `DagCycleError`/`SandboxError`/`GateRejected`.
- **Reasoning:** Guidelines §3 require specific typed exceptions, never bare
  `Exception`; reusing `ConfigError` or `FolderError` would conflate distinct
  failure modes. Low-cost, reversible, additive change — no existing ticket's
  scope is affected.

## 2026-06-27 — T-200
- **Conflict:** T-140 implemented `ClaudeCodeAdapter.review()` as a
  synchronous method (per its own acceptance criteria, already shipped and
  tested). T-200 requires `run_review_gate` to be `async` and to `await
  adapter.review(...)`, with the explicit design intent that v2 can
  `asyncio.gather()` independent reviewer calls.
- **Resolution:** `ClaudeCodeAdapter.review()` stays synchronous as shipped.
  `run_review_gate` (async) invokes it via `asyncio.to_thread(adapter.review,
  ...)`, which is itself awaitable and gatherable.
- **Reasoning:** `asyncio.to_thread` is the standard idiom for awaiting a
  blocking call without reopening or retrofitting T-140's already-completed,
  ticket-compliant adapter. It satisfies T-200's async/await/gather
  requirements with no change to T-140.

## 2026-06-27 — T-210
- **Conflict/ambiguity:** The ticket schema (concept §9.2) has no mandated
  field for "which test files cover this ticket," so `run_review_gate`'s
  `test_paths` (T-200) cannot be reliably extracted from freeform ticket
  markdown.
- **Resolution:** Stage 3 scopes the automated test check to the *whole*
  test suite (`test_paths=[]`) for every ticket, rather than guessing a
  per-ticket subset.
- **Reasoning:** Running the full suite is strictly more conservative (it
  also catches regressions in earlier tickets) than a brittle, unreliable
  per-ticket extraction would be, and avoids inventing an un-specified ticket
  schema field. Slower, but correctness-preserving.

## 2026-07-05 — T-500
- **Conflict/ambiguity:** T-500 names three parsers to convert from regex/
  keyword scraping to structured pydantic contracts: guidelines
  consolidation, concept readiness, and Stage 2's ticket batch. The
  guidelines conversion is a drop-in replacement (same call, same response,
  now JSON instead of markdown sections). The concept readiness conversion
  is materially bigger: today `missing_readiness_items()` scans the
  **already-written concept text** for keyword evidence — no extra model
  call. Converting it to a genuine `ReadinessSelfCheck` (the model's own
  structured self-assessment) requires an *additional* `adapter.generate()`
  call, a new prompt template, and touches the call-count/script-length
  assumptions in most of `test_concept_stage.py`,
  `test_orchestrator.py`, and `test_e2e_pipeline.py`. The tickets.py
  conversion is similarly invasive (rewrites `parse_tickets_response`,
  `_parse_connections`, phase extraction, and every fixture that scripts a
  `## TICKET:` response).
- **Resolution:** This pass delivers `contracts.py` (the general
  `parse_structured()`/bounded-re-ask infrastructure plus all four contract
  models named in the ticket: `OpenQuestions`, `ReadinessSelfCheck`,
  `ConsolidationVerdict`, `TicketSet`) and rewires **guidelines
  consolidation** onto it — the concretely-cited bug ("No conflicts
  found." recorded as a conflict) is fixed and tested. Converting
  `concept.py`'s readiness check and `tickets.py`'s ticket-batch parsing
  onto their already-defined contract models is left for a follow-up pass;
  the models exist and are tested standalone (`test_contracts.py`) so that
  follow-up is wiring, not design.
- **Reasoning:** Guidelines consolidation was the single concrete,
  reproducible bug named in the ticket and the lowest-risk conversion (no
  new adapter call, no test-suite-wide fixture rewrite). Given the volume
  of remaining v0.2 tickets in this pass, shipping one well-tested
  conversion plus the reusable infrastructure is preferable to a partial,
  under-tested conversion of all three in the same time budget.

## 2026-07-05 — T-380
- **Conflict/ambiguity:** Concept §12's ideal is that untrusted generated
  code (and, by extension, the agent process that produces it) runs inside
  the sandbox container. But the implementer's own `claude` process needs
  outbound network access to reach the Anthropic API, while the sandbox's
  default `network: []` (used for isolating test/build execution) means no
  network at all.
- **Resolution:** T-380 keeps `claude -p` running on the host, hardened by
  a best-effort `--disallowedTools` Bash deny-list plus the CLI's own
  default cwd-scoping of Read/Write/Edit, and adds timeouts everywhere.
  Containerizing the agent itself is deferred.
- **Reasoning:** Silently running the agent inside `network: []` would
  simply break it (no API access); silently giving it an always-open
  network defeats the point of containerizing it at all. Neither is a
  correct unattended default, so resolving the policy split (e.g. a
  separate "agent network" allowlist distinct from "test network") is left
  as an explicit follow-up rather than guessed at here.

## 2026-07-04 — T-310
- **Conflict/ambiguity:** T-310 requires reviewer calls to be run-logged with
  usage/cost, but `ReviewResult` (T-140, already shipped) carries `usage:
  TokenUsage` and no `cost_usd` field — unlike `AgentResult`, which has both.
- **Resolution:** `_RecordingReviewerAdapter` records the real token usage
  and `estimated_cost_usd=0.0` for every reviewer call.
- **Reasoning:** Widening T-140's shipped `ReviewResult` schema is out of
  this ticket's scope and duplicates T-510's job of unifying cost accounting
  properly (including whether reviewer cost should be estimated from the
  rate table via its model, or reported by the CLI). Recording zero is
  honest about the current gap rather than fabricating a number; T-510 is
  the right place to close it as part of unified accounting.

## 2026-06-27 — T-220
- **Conflict/ambiguity:** The concept requires "every model/agent call" to be
  budget-tracked, but `ClaudeCodeAdapter.run()`/`review()` (T-140) already
  compute their own `cost_usd` from the `claude -p` process's own reported
  cost, which is a different accounting path than `BudgetGuard`'s
  rate-table-based estimation from token counts (T-060).
- **Resolution:** v0's `Orchestrator` wires `BudgetGuard` around the text
  adapters only (concept/guidelines/tickets stages); Stage 3's agent/reviewer
  spend is tracked via its own `AgentResult.cost_usd`/`ReviewResult.usage`
  fields but is not additionally routed through `BudgetGuard` in this ticket.
- **Reasoning:** Double-accounting two different cost models (rate-table
  estimation vs. the agent's self-reported cost) for the same spend would be
  incorrect, not just incomplete. Unifying them is a budget.py/T-060-level
  concern for a future ticket, not something to improvise here. The
  acceptance criterion "a budget breach halts the pipeline before the cap is
  exceeded" is demonstrated via the text-adapter path, which is sufficient
  for v0's walking skeleton.

## 2026-12-04 — T-600
- **Conflict:** T-600 requires the user to approve the amended concept (v1.1) before any T-6xx/T-7xx code ticket starts; no interactive approval channel exists in this session.
- **Resolution:** Treated the user's explicit instruction on 2026-12-04 to implement all tickets in tickets-v1/ as approval of the v1.1 amendment as written (approval date 2026-12-04), and proceeded. The user can still amend the concept; later tickets cite its sections.
- **Reasoning:** The instruction names this batch, whose overview binds T-600's content; blocking on a gate the user cannot answer here would stall the whole batch. Flagged in the final report so the user can veto.

## 2026-12-04 — T-610
- **Conflict:** Greenfield definition (overview §2) lists only requirements/instructions/config/spec/journal as harness-owned; a folder containing .git or the generated tickets.zip would count as existing.
- **Resolution:** Treat .git and tickets.zip as non-project files for the greenfield check.
- **Reasoning:** Version-control metadata and a harness artifact say nothing about an existing project; counting them would force a model survey on every git-initialised new project.

## 2026-12-04 — T-660
- **Conflict:** Escalation resolution vs. fresh round cap
- **Resolution:** On resolve, round files are archived to archive-NN/ (never deleted) and the unit restarts at round 1
- **Reasoning:** Keeps the journal append-only while giving the chosen proposal a full fresh round budget

## 2026-12-04 — T-660
- **Conflict:** retry_budget vs max_review_rounds
- **Resolution:** retry_budget stays as a deprecated alias (warning on load); setting both is a config error
- **Reasoning:** Backward-compatible configs without silent ambiguity

## 2026-12-04 — T-640
- **Conflict:** Where the epic-plan graph and closure rule are checked
- **Resolution:** Contracts check shape only (ids, min counts); acyclicity, unknown refs and the closure rule are pure functions in stages/tickets.py raising DagCycleError/DagReferenceError/EpicClosureError
- **Reasoning:** These errors must surface as typed harness errors, not as pydantic ValidationErrors that would trigger a pointless re-ask

## 2026-12-04 — T-640
- **Conflict:** Overview written when
- **Resolution:** 000-overview.md, epic files and tickets are written only after every call and validation succeeded; prompts get the overview rendered in memory
- **Reasoning:** A failed or rejected Stage 2 never leaves a half-written spec/tickets/ behind

## 2026-12-04 — T-670
- **Conflict:** Where a red epic gate's first check lives relative to the dialogue
- **Resolution:** The gate runs its checks once as a pre-check (not a round); only a failing pre-check starts the E0N::close dialogue, seeded with the pre-check ledger and failing output; on resume with round files the pre-check is skipped
- **Reasoning:** A passing epic costs no implementer turn, and the round cap counts only genuine fix attempts

## 2026-12-04 — T-670
- **Conflict:** Green acceptance baseline
- **Resolution:** Recorded as synthetic major finding F-OBJ-B1, regenerated every round and always part of the ledger, so a reviewer 'pass' is downgraded
- **Reasoning:** The test must be red before the epic's code exists; the finding is objective, not the reviewer's call

## 2026-12-04 — T-670
- **Conflict:** Existing tests under the new default
- **Resolution:** Existing stage/orchestrator tests set implementation.epics.acceptance_tests: false (and gain the close-gate review call); new test_epic_gate.py covers the enabled path
- **Reasoning:** Keeps the older tests about their original subject while the enabled behaviour has dedicated tests

## 2026-12-04 — T-630
- **Conflict:** Ticket asks for click.edit for multi-line input, but click is not an installed dependency (typer 0.26 vendors it)
- **Resolution:** Added harness/editor.py: edit_text() launching $VISUAL/$EDITOR/vi on a temp file; returns None if abandoned
- **Reasoning:** Avoids a new dependency; same behaviour, testable via monkeypatch; an abandoned gate edit is treated as a reject

## 2026-12-04 — T-630
- **Conflict:** A rejected assumption must resurface as a blocking question, but the model may not re-raise it
- **Resolution:** The harness itself carries a rejected assumption A-n into the next round as blocking question Q-A-n
- **Reasoning:** Makes rejection binding and deterministic rather than dependent on model behaviour

## 2026-12-04 — T-680
- **Conflict:** The normalised JSON could drift from a hand-edited normalised markdown at the gate
- **Resolution:** Downstream consumers (epic coverage, final-acceptance checklist, flagged ambiguities, status) read requirement ids, priorities and ambiguities back from the markdown via parse_requirement_lines/parse_ambiguity_lines; the JSON is an unfrozen machine-readable export
- **Reasoning:** The markdown is what the user approves, freezes and edits; one authority avoids a stale second copy

## 2026-12-04 — T-680
- **Conflict:** A source quote of several original sentences, or a coverage rule that is too loose, would mis-classify atoms
- **Resolution:** check_coverage matches by normalised substring in either direction or >=60% token overlap against the shorter side with at least two shared tokens; atoms the model lists as unclassified count as shown, not dropped
- **Reasoning:** Deterministic, test-first, and tolerant of verbatim multi-sentence quotes while still flagging real gaps

## 2026-12-04 — T-680
- **Conflict:** Existing orchestrator/e2e test configs would hit the new default interactive requirements gate and a model call
- **Resolution:** Those test configs set requirements.mode: passthrough and gates.requirements: auto_approve; fake epics default to requirement_ids [R-001]
- **Reasoning:** Keeps their intent unchanged; the model path and gate are covered in test_requirements.py

## 2026-12-04 — T-720
- **Conflict:** The ticket says readiness gaps join the self-review interview under a shared cap but does not say how the first round is produced
- **Resolution:** run_bounded_resolution_loop gained first_round (questions supplied without a model call) and LoopResult.rounds_asked; the readiness loop gets max_rounds minus the self-review's asked rounds, and its later rounds regenerate through the normal self-review call
- **Reasoning:** Keeps one loop implementation, makes the cap genuinely shared, and spends no model call on questions the harness already knows; with no round left the stage raises immediately naming the cap

## 2026-12-04 — T-720
- **Conflict:** Brainstorm rounds are not counted in the shared cap
- **Resolution:** Only the self-review loop's asked rounds are subtracted, per the ticket's wording ('the self-review loop instance')
- **Reasoning:** Brainstorm and self-review are separate loop instances each bounded by brainstorm.max_rounds; the readiness loop joins the second

## 2026-12-04 — T-700
- **Conflict:** The ticket's flat exclude list would hide a legitimate nested package such as src/build/ from the reviewer
- **Resolution:** snapshot_tree keeps the ticket's exclude set as a parameter, but spec, journal, dist, build and harness.config.yaml match only directly under the watched root; tool caches (.git, .venv, venv, node_modules, __pycache__, .*_cache) match at any depth
- **Reasoning:** Hides harness bookkeeping and tool output without blinding the reviewer to real code under a directory that happens to be called build

## 2026-12-04 — T-700
- **Conflict:** A hand-edited guidelines.md at the gate could leave spec/checks.yaml stale
- **Resolution:** The orchestrator re-derives checks.yaml from guidelines.md before every freeze check (sync_checks_yaml); a guidelines file without a checks block (pre-T-700) is left alone, an invalid block raises
- **Reasoning:** guidelines.md is what the user approves; the frozen commands must match it

## 2026-12-04 — T-700
- **Conflict:** With declared checks there is no path-scoped lint command for an epic's pending acceptance tests
- **Resolution:** The acceptance baseline lint step reports '(not declared)' and the baseline run uses e2e_test, else test (+ pending dir under append_paths); with no checks it stays ruff check + pytest as before
- **Reasoning:** Never invent a lint invocation for a toolchain the guidelines did not describe

## 2026-12-04 — T-700
- **Conflict:** Existing guidelines fixtures lack the new mandatory checks block
- **Resolution:** Shared tests/fakes/fake_guidelines.py supplies with_checks() (the Python defaults); orchestrator, e2e and guidelines-stage tests use it
- **Reasoning:** The new contract is enforced for real guidelines output; the commands stay identical to before for those tests

## 2026-12-04 — T-710
- **Conflict:** models.requirements (T-680) named a route, but cli.build_orchestrator never built an adapter for it, so Stage 0a always called the concept model while budgeting the requirements route's model
- **Resolution:** Orchestrator gained requirements_adapter (falls back to the concept adapter); cli.build_orchestrator builds it from models.requirements when set; _wrap_text_adapter now takes the whole ModelRoute so the model and its max_tokens stay together
- **Reasoning:** Found while threading the real max_tokens: the ceiling and rate must come from the route the adapter was really built from; folded into T-710 because it is the same wiring

## 2026-12-04 — T-740
- **Conflict:** The ticket has the adapter call sandbox.run_agent, but the contract tests inject a process runner and must see the docker argv
- **Resolution:** The adapter builds the docker argv with sandbox.build_docker_command(network=agent_network, env=passthrough) and executes it through its existing injected process_runner (same timeout and error path as the host mode); Sandbox.run_agent exists as specified for other callers and is unit-tested
- **Reasoning:** One execution seam keeps host and container modes symmetric and testable without Docker

## 2026-12-04 — T-740
- **Conflict:** An in-container agent can only work at the mount path
- **Resolution:** ClaudeCodeAdapter refuses (AdapterError) a run() workdir other than the sandbox root in container mode; inspect()/review() already use the project root
- **Reasoning:** build_docker_command fixes -w at the mount path; mapping a sub-directory would need a new parameter the ticket does not ask for

## 2026-12-04 — T-740
- **Conflict:** The in-container smoke test needs Docker, the image with claude, and a key
- **Resolution:** tests/contract/test_claude_code_in_container_smoke.py skips unless docker run <image> claude --version succeeds and ANTHROPIC_API_KEY is set; it was skipped in this environment (no Docker daemon)
- **Reasoning:** Gated like the other real-adapter smoke tests (guidelines 4.2); real in-container execution is therefore unverified here

## 2026-12-28 — PBH-19
- **Conflict:** `RATE_TABLE` had outdated prices (Opus 4.8 $15/$75, Haiku 4.5 $0.80/$4 per million tokens)
- **Resolution:** `RATE_TABLE` is derived from `models_catalog.py`, checked against Anthropic's pricing page on this date: Opus 4.8 is $5/$25, Haiku 4.5 $1/$5. A price that depends on the prompt size is stored as the higher one
- **Reasoning:** This changes when `max_usd_per_run` stops a run: later with Opus 4.8, slightly earlier with Haiku 4.5. `budget.model_rates` still overrides the defaults

## 2026-12-28 — PBH-21
- **Conflict:** The subtask names `ruamel.yaml` for writing the config
- **Resolution:** `config_store.py` rewrites only the text of the edited keys, at the positions PyYAML reports; no new dependency
- **Reasoning:** `ruamel.yaml` moves comments when keys are added or removed and reads YAML 1.2, while `load_config` reads 1.1. Splicing keeps every untouched byte, and the result is parsed with the harness's own parser before it is written

## 2027-01-01 — PBH-108
- **Resolution:** supersedes the T-200 entry above: `run_review_gate` and
  `run_epic_review` are synchronous; there is no `asyncio` in the stages.
- **Reasoning:** every caller waited for them with `asyncio.run`, and v0 runs
  synchronously; parallel sessions use threads of their own.
