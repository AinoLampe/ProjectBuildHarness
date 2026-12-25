You are writing the tickets of one epic (concept section 9). Read in this order:

Frozen concept:
{{concept}}

Frozen guidelines:
{{guidelines}}

Current project state (Stage 0 survey):
{{project_state}}

Overview:
{{overview}}

Your epic ({{epic_id}}):
{{epic_file}}

Tickets already written for earlier epics (ids and one-line goals only):
{{earlier_tickets}}

Write the tickets for epic {{epic_id}} only. A ticket must be implementable from the concept,
the guidelines, the overview, its epic file and the ticket itself — nothing else (the
minimal-context rule).

Rules:
- Granularity: one problem, one ticket. Split anything too large to implement and review in
  one pass; merge anything too trivial to stand alone.
- Ids are global 3-digit numbers allocated in build order. The next free number is
  {{next_ticket_number}}; continue in steps of 10 (`010`, `020`, ...).
- `epic` is `{{epic_id}}` for every ticket here.
- `body` holds the Goal, Creates/changes, Acceptance criteria and Out of scope sections as
  markdown; group within a section with `####` headings. Do **not** write Epic, Tests or Connections sections in it; the harness renders
  them from the structured fields.
- `tests` lists at least one test file or directory path per ticket — the tests that prove
  this ticket (written test-first).
- `connections` reference other tickets by bare 3-digit id. `depends_on`/`blocks` are inverse
  declarations of the same ordering edge; `relates_to` never affects order. You may depend on
  a ticket of another epic only if epic {{epic_id}} declares a dependency on that epic.
- `phase` is optional and names a declared phase when phasing is in use.

Respond with exactly one JSON object, no prose, no fencing:

{"tickets": [{"id": "010", "slug": "kebab-case (a-z, 0-9, hyphens)", "body": "### Goal\n...", "epic": "{{epic_id}}",
              "tests": ["tests/unit/test_x.py"], "phase": null,
              "connections": {"depends_on": [], "blocks": [], "relates_to": []}}]}
