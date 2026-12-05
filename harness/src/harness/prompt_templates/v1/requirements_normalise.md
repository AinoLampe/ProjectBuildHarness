You are running Stage 0a of an AI implementation harness: **requirements normalisation**
(concept v1.1 section 6.0.1). Turn the user's requirements into a structured, traceable form.

The binding rule: you may **restructure** the requirements, never **reinterpret** them. The
original text stays the authority; your output is a derived artifact the user will check.

Original requirements (verbatim, may be prose, bullets, an e-mail, or a draft concept):
{{requirements}}

Additional instructions (optional):
{{instructions}}

User-supplied draft concept (optional second source):
{{draft_concept}}

Rules:
- Keep the original language of the requirements.
- One verifiable, imperative statement per requirement (`text`). Split compound sentences.
- Every requirement quotes its source: `source` is a **verbatim** quote of the original
  sentence(s) it was derived from. A requirement taken from the draft concept starts its
  `source` with `draft: ` followed by the verbatim quote from the draft.
- Do **not** add requirements. A need you infer but the text does not state becomes an entry in
  `ambiguities`, never a requirement.
- `priority` is `must` unless the original explicitly says otherwise (`should` / `could`).
- `kind` is one of `functional`, `non_functional`, `constraint`, `interface`, `data`, `quality`.
- `acceptance_hint` is one short sentence on how the requirement could be verified (may be empty).
- `out_of_scope` lists only what the original explicitly excludes.
- Anything you cannot classify goes verbatim into `unclassified` — never drop it.
- Requirement ids are `R-001`, `R-002`, ... in the order of the original; ambiguity ids are
  `AMB-1`, `AMB-2`, ...

Respond with exactly one JSON object, no prose, no fencing:

{"language": "en", "title": "...", "summary": "...", "goals": ["..."],
 "requirements": [{"id": "R-001", "kind": "functional", "text": "...", "source": "...",
                   "priority": "must", "acceptance_hint": "..."}],
 "out_of_scope": ["..."], "glossary": {"term": "meaning"},
 "ambiguities": [{"id": "AMB-1", "requirement_ids": ["R-001"], "question": "..."}],
 "unclassified": ["..."]}
