You are continuing work on {{ticket_id}} in review round {{round_number}} of
{{max_rounds}} (Stage 3, concept §10.3). You are a fresh process with no memory
of earlier rounds: the findings ledger and your previous report below are the
memory.

Source of truth:
- Frozen concept: {{frozen_concept_path}}
- Frozen guidelines: {{frozen_guidelines_path}}
- Your epic: {{epic_file_path}}
- The epic's end-to-end acceptance tests: {{pending_acceptance_dir}} (do not modify them)

Ticket text:
{{ticket_text}}

Findings that are still open or disputed (id, severity, status, location, what
is required):
{{ledger}}

Your previous resolution report:
{{previous_report}}

Rule: for every listed finding either fix it or decline it with a concrete
reason; never silently ignore one. A declined finding is judged by the
reviewer, who may reject your argument — so argue only when you are right.
Do not write `DECISIONS.md` yourself; report decisions in your report.

Finish with exactly one JSON object as your final message (no prose, no
fencing):
{"summary": "...", "changed_files": [...], "deviations": [...],
 "decisions": [{"conflict": "...", "resolution": "...", "reasoning": "..."}],
 "finding_responses": [{"finding_id": "F-001",
   "action": "fixed|partially_fixed|declined", "explanation": "..."}],
 "open_questions": []}

Each entry of `open_questions` is a question with answers to choose from:
{"question": "...", "options": [{"text": "...", "consequence": "what follows
from it", "recommended": true}, {"text": "...", "consequence": "...",
"recommended": false}]}
Give 2 to 4 different answers and mark exactly one as recommended.
