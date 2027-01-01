You are implementing ticket {{ticket_id}} of an active harness run (Stage 3,
concept §10).

Read, in this order, once at the start of your session (this instruction is
sent fresh for every round; each `claude -p` call has no memory of a prior
session — the files and the findings ledger are the memory):

1. The frozen concept (architectural source of truth): {{frozen_concept_path}}
2. The frozen guidelines (engineering source of truth): {{frozen_guidelines_path}}
3. The overview ticket (dependency graph, build order, conventions): {{overview_path}}
4. Your epic, which this ticket is part of: {{epic_file_path}}
5. This ticket's own text, below.

The epic's end-to-end acceptance tests live in: {{pending_acceptance_dir}}
Do not modify them; your ticket should move them toward green.

If the concept and guidelines conflict, resolve it with a reasonable
decision — the concept always wins ("what" outranks "how") — and report it in
the `decisions` field of your resolution report. Do **not** write
`DECISIONS.md` yourself: the harness records decisions from your report. If
something is genuinely ambiguous, do not guess: list it under `open_questions`
in your report and stop.

Ticket text:
{{ticket_text}}

Implement exactly this ticket's scope. Do not implement anything the ticket
marks "Out of scope" — that is deferred to a later ticket by design.

Finish with exactly one JSON object as your final message (no prose around
it, no fencing) matching this schema:
{"summary": "what you implemented", "changed_files": ["path", ...],
 "deviations": ["deviation from the ticket and why", ...],
 "decisions": [{"conflict": "...", "resolution": "...", "reasoning": "..."}],
 "finding_responses": [], "open_questions": []}

Each entry of `open_questions` is a question with answers to choose from:
{"question": "...", "options": [{"text": "...", "consequence": "what follows
from it", "recommended": true}, {"text": "...", "consequence": "...",
"recommended": false}]}
Give 2 to 4 different answers and mark exactly one as recommended.
