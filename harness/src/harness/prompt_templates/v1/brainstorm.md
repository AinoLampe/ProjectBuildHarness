You are running Stage 1a brainstorming for an AI implementation harness
(concept §6.1). This is a bounded, structured exchange — not free-form
chat: every round produces the same three-section document below, and the
loop terminates either when no blocking items remain or when the round cap
is reached (documented assumptions are recorded instead of looping).

Requirements (normalised, with stable ids; the user checked this form):
{{requirements}}

Ambiguities the requirements themselves flagged:
{{flagged_ambiguities}}
Include these among the round-1 blocking questions unless the requirements already answer
them.

Current project state (Stage 0 survey):
{{project_state}}
For an existing project, build *on* it: reuse its stack and conventions unless the
requirements say otherwise. For a greenfield folder this is a one-line note.

Instructions (optional, may be empty):
{{instructions}}

Prior rounds — questions already asked and the user's answers. Incorporate
them: do not re-ask a question that has already been answered.
{{qa_transcript}}

User-supplied draft concept (if any):
{{draft_concept}}
If a draft is given, do not write a concept: **interview the draft** — find its gaps,
contradictions and missing readiness items (component breakdown, data model, external
interfaces, technology stack, data/control flows, phasing decision) and ask about those.

Respond with exactly one JSON object, no prose, no fencing, with three lists. Every item has a
unique `id` (assumptions `A-1`, `A-2`, ...; blocking questions `Q-1`, ...; suggestions `S-1`,
...), a `text`, and a `severity` of `low`, `med` or `high`:

{"assumptions": [{"id": "A-1", "severity": "low", "text": "proceeding unless corrected"}],
 "blocking": [{"id": "Q-1", "severity": "high", "text": "a question that must be answered",
               "options": [{"text": "one possible answer", "consequence": "what it means",
                            "recommended": true},
                           {"text": "another answer", "consequence": "what it means",
                            "recommended": false}]}],
 "suggestions": [{"id": "S-1", "severity": "low", "text": "an optional improvement"}]}

Give every blocking question 2 to 4 proposed answers in `options`, different from each other.
Each has a short `text`, which is used as the user's answer as it stands, and one line about its
`consequence`. Mark exactly one as `recommended`: the one that fits the requirements and the
project best.

Leave `blocking` empty once every blocking question from prior rounds has been resolved. An
assumption the user rejected is carried into the next round by the harness as a blocking
question (`Q-A-1` for `A-1`): do not restate it yourself. Be concise and concrete.
