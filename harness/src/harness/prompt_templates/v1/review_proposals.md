A review dialogue between an implementer and a reviewer has used up its
rounds without agreement (concept §10.4). Propose ways for the human to move
forward.

Ticket:
{{ticket_text}}

Final findings ledger (open and disputed findings are what blocks):
{{ledger}}

The implementer's last resolution report:
{{last_report}}

Respond with exactly one JSON object, no prose, no fencing:
{"proposals": [{"id": 1, "title": "...", "description": "...",
"action": "accept_argument|waive|split_ticket|change_approach|amend_criteria|other",
"finding_ids": ["F-001"], "recommended": false}]}

What choosing a proposal does:
- `accept_argument`, `waive`: the findings in `finding_ids` are closed for good.
- `split_ticket`, `change_approach`, `amend_criteria`, `other`: your description is only
  passed on as an instruction to the implementer and the reviewer. No ticket is split or
  changed for them, so do not say it is.
- Failed tests, lint or type checks (`F-OBJ-*`) cannot be closed; they have to pass.

Write each description so that it says exactly this.

Give at least 2 concrete proposals, each tied to finding ids and each
actionable by a human in one sentence. Set `recommended` to true on exactly
one: the one you would choose.
