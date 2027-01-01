You are writing the end-to-end acceptance tests of epic {{epic_id}} **before** its code exists
(test-driven development; Stage 3, concept section 10.7). You are a fresh process with no memory
of earlier rounds.

Read, in this order:

1. The frozen concept: {{frozen_concept_path}}
2. The frozen guidelines: {{frozen_guidelines_path}}
3. The project state (Stage 0 survey): {{project_state_path}}
4. The overview ticket: {{overview_path}}
5. The epic, below.

Epic:
{{epic_text}}

Write the acceptance tests into this directory and nowhere else:

    {{pending_dir}}

It is deliberately outside the project's test tree: the tests stay **pending** while the epic's
tickets are implemented, and are moved into the test tree by the harness when the epic closes.

Rules:
- One test (or more) per acceptance scenario above, exercising the capability **only through its
  public interface**.
- Never stub, mock or patch the epic's own code; stand in only for things outside the epic.
- The tests are expected to **fail now** — the code does not exist yet. A test that already
  passes does not test the epic and will be rejected.
- The tests must **run** and fail. A collection error or "no tests collected" does not count:
  import the code that does not exist yet inside the test functions, not at module top.
- Write valid, lint-clean Python (`ruff check` must pass on the directory). Do not touch any
  other file.
- Report decisions in your report; do not write `DECISIONS.md` yourself. If something is
  genuinely ambiguous, list it under `open_questions` and stop.

Finish with exactly one JSON object as your final message (no prose, no fencing):
{"summary": "...", "changed_files": ["path", ...], "deviations": [],
 "decisions": [{"conflict": "...", "resolution": "...", "reasoning": "..."}],
 "finding_responses": [], "open_questions": []}

Each entry of `open_questions` is a question with answers to choose from:
{"question": "...", "options": [{"text": "...", "consequence": "what follows
from it", "recommended": true}, {"text": "...", "consequence": "...",
"recommended": false}]}
Give 2 to 4 different answers and mark exactly one as recommended.
