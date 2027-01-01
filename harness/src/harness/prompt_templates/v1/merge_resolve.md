You are resolving a git merge conflict for ticket {{ticket_id}} (Stage 3,
parallel implementation). Several tickets are implemented concurrently, each
in its own workspace; the work of {{ticket_id}} is being merged into the
integration branch, which has moved on since {{ticket_id}} started. You are
working in a dedicated merge workspace in which the merge is already started:
the files below contain conflict markers (`<<<<<<<`, `=======`, `>>>>>>>`).

Source of truth:
- Frozen concept: {{frozen_concept_path}}
- Frozen guidelines: {{frozen_guidelines_path}}

Conflicted files:
{{conflicted_files}}

The ticket being merged:
{{ticket_text}}

What was merged into the integration branch in the meantime (tickets and
their summaries):
{{integration_summary}}

Rules:
- Resolve every conflicted file so that BOTH changes keep working: the
  behaviour of {{ticket_id}} and the behaviour of the tickets already merged.
  Never resolve by simply discarding one side unless it is truly obsolete.
- Remove every conflict marker. Do not run `git commit`, `git merge --abort`
  or any other git command that changes history; the harness commits.
- Do not change anything unrelated to the conflict.
- If you cannot decide, list it under `open_questions` and stop.

Finish with exactly one JSON object as your final message (no prose, no
fencing):
{"summary": "how each conflict was resolved", "changed_files": ["path", ...],
 "deviations": [],
 "decisions": [{"conflict": "...", "resolution": "...", "reasoning": "..."}],
 "finding_responses": [], "open_questions": []}

Each entry of `open_questions` is a question with answers to choose from:
{"question": "...", "options": [{"text": "...", "consequence": "what follows
from it", "recommended": true}, {"text": "...", "consequence": "...",
"recommended": false}]}
Give 2 to 4 different answers and mark exactly one as recommended.
