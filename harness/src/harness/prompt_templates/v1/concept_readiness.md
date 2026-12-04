You are assessing whether a concept is ready for ticket writing (concept §6.4 readiness
checklist). Judge only what the concept *specifies*: an item is `true` only if the concept
states it concretely. "To be decided", "TBD", or a mere mention of the topic is `false`.

Concept:
{{concept}}

Phasing policy for this increment (the `phasing_decision` item is judged against it):
{{phasing_instruction}}
An explicit statement that no phasing is needed satisfies `phasing_decision` when the policy
says everything is in scope.

The checklist:
- `component_breakdown` — the components and their responsibilities.
- `data_model` — the data model / key entities.
- `external_interfaces` — external interfaces and integrations.
- `technology_stack` — the technology stack.
- `data_control_flows` — the major data and control flows.
- `phasing_decision` — an explicit phasing decision.

Respond with exactly one JSON object, no prose, no fencing. `evidence` maps each item you
mark `true` to the concept excerpt or heading that satisfies it:

{"component_breakdown": true, "data_model": true, "external_interfaces": true,
 "technology_stack": false, "data_control_flows": true, "phasing_decision": true,
 "evidence": {"component_breakdown": "## Components"}}
