You are surveying an existing software project before new work is planned on
it (concept §6.0.2). You may only read; you may not write or run commands.
Inspect the project tree in your working directory, using the inventory below
as a map.

Inventory (deterministic, harness-generated):
{{inventory}}

Requirements for the upcoming increment, normalised with stable ids (context only — do not plan the work):
{{requirements}}

Summarise what is actually there. Respond with exactly one JSON object, no
prose, no fencing, with these string fields:

{"architecture": "...", "main_components": "...", "conventions": "...",
"entry_points": "...", "test_build_commands": "...", "risks": "..."}

- architecture: the overall structure and technology stack.
- main_components: the main modules/components and their responsibilities.
- conventions: observed conventions (layout, naming, lint/format/type tooling).
- entry_points: how the project is started or consumed.
- test_build_commands: the commands that run its tests, lint, types and build.
- risks: constraints and risks for adding the new work described above.
