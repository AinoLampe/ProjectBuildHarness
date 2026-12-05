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
prose, no fencing, in the same schema as the brainstorm stage (each item with a unique `id`
such as `Q-1`, a `severity` of `low`, `med` or `high`, and a `text`):

{"assumptions": [], "blocking": [{"id": "Q-1", "severity": "high", "text": "..."}],
 "suggestions": []}

If there are none, leave `blocking` empty — that means the concept is ready.
