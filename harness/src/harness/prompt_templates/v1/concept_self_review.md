Review the following concept for inconsistencies, gaps, and whether it is
specified enough to enable ticket writing (concept §6.2, §6.4's readiness
checklist: component breakdown, data model, external interfaces, technology
stack, data/control flows, and an explicit phasing decision).

{{concept}}

Current project state (Stage 0 survey):
{{project_state}}
For an existing project, build *on* it: reuse its stack and conventions unless the
requirements say otherwise. For a greenfield folder this is a one-line note.

Prior rounds — questions already asked and the user's answers. Incorporate
them: do not re-ask a question that has already been answered.
{{qa_transcript}}

List any *new* blocking questions discovered. Respond with exactly one JSON object, no
prose, no fencing, with three lists. Every entry of every list is an object, never a plain
sentence, with a unique `id` (assumptions `A-1`, `A-2`, ...; blocking questions `Q-1`, ...;
suggestions `S-1`, ...), a `text`, and a `severity` of `low`, `med` or `high`:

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

If there are no blocking questions, leave `blocking` empty — that means the concept is ready.
