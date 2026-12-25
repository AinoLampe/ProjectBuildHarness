You are planning the Stage 2 epics from the frozen spec (concept section 9). Read in this order:

Frozen concept:
{{concept}}

Frozen guidelines:
{{guidelines}}

Current project state (Stage 0 survey):
{{project_state}}
For an existing project, build *on* it: reuse its stack and conventions unless the
requirements say otherwise. For a greenfield folder this is a one-line note.

Normalised requirements (stable ids; the user checked these):
{{requirements}}

Phasing scope:
{{phasing}}

Split the work into **epics**. An epic is a vertically cohesive slice of the concept that
delivers one externally observable capability (a feature, a bounded context, or a foundation
such as scaffolding/tooling) and can be verified on its own by an end-to-end acceptance test
that only passes once all of its tickets are done.

Rules:
- Always at least one epic. A small project is one epic. You decide how many; aim for 3-10
  tickets per epic.
- Epics may depend on other epics (`depends_on_epics`); the epic graph must be acyclic. Do not
  duplicate a foundation into several epics just to keep them independent.
- A ticket may later depend on a ticket of another epic only if its epic declares a dependency
  on that epic (the closure rule) — plan `depends_on_epics` accordingly.
- Every epic needs at least one acceptance scenario in Given/When/Then style, observable
  through the capability's public interface (not internals).
- Every epic lists the ids of the requirements it delivers in `requirement_ids` (for example
  `["R-001", "R-003"]`). Every requirement with priority `must` must be delivered by at least
  one epic; an epic may deliver several, and a requirement may be split across epics.
- `overview_md` is the overview ticket: the epic graph, a valid build order, and the
  conventions every ticket must follow (naming, file locations, testing expectations,
  definition of done). The harness appends the final epic and ticket listing itself.

Respond with exactly one JSON object, no prose, no fencing:

{"overview_md": "...",
 "epics": [{"id": "E01", "slug": "kebab-case (a-z, 0-9, hyphens)", "goal": "...", "capability": "...",
            "acceptance_scenarios": ["Given ... When ... Then ..."],
            "depends_on_epics": [], "definition_of_done": "...",
            "requirement_ids": ["R-001"]}]}
