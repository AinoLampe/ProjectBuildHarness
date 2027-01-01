The epic gate of epic {{epic_id}} did not pass (Stage 3, concept section 10.7). You are a fresh
process with no memory of earlier work: this text, the files and the ledger are the memory.

Source of truth:
- Frozen concept: {{frozen_concept_path}}
- Frozen guidelines: {{frozen_guidelines_path}}

Epic:
{{epic_text}}

The epic's end-to-end acceptance tests are in `{{e2e_dir}}`. Failing output of the gate's
objective checks:
{{failing_output}}

Findings from the epic review (open or disputed):
{{ledger}}

Fix what fails. You may change the code **or** the tests, but the acceptance tests encode the
epic's scenarios: weakening, deleting or skipping one so that it passes is a `blocker` in the
reviewer's eyes — change a test only when it is genuinely wrong, and say why in your report.
For every listed finding either fix it or decline it with a concrete reason.
Do not write `DECISIONS.md` yourself; report decisions in your report.

Finish with exactly one JSON object as your final message (no prose, no fencing):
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
