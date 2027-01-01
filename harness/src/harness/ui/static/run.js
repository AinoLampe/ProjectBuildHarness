"use strict";
// The run page. It shows what the server reports and sends what the user
// decides; it keeps no state of the run of its own.

const run = {
  data: null,
  shown: new Map(), // part of the page -> what it was drawn from
  busy: false,
  error: "",
};
const STAGES = [
  ["requirements", "Requirements"],
  ["survey", "Survey"],
  ["concept", "Concept"],
  ["guidelines", "Guidelines"],
  ["freeze", "Freeze"],
  ["tickets", "Tickets"],
  ["implement", "Implement"],
];

// Draw a part only when what it shows has changed: typed text stays.
function part(id, from, draw) {
  const key = JSON.stringify(from);
  if (run.shown.get(id) === key) return;
  run.shown.set(id, key);
  $(id).replaceChildren(...draw().filter(Boolean));
}

const duration = (seconds) =>
  seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
const dollars = (value) => `$${value.toFixed(2)}`;

async function act(address, body) {
  run.busy = true;
  run.error = "";
  try {
    await api(address, body);
  } catch (error) {
    run.error = error.message;
  }
  run.busy = false;
  await poll();
}

// ---- controls --------------------------------------------------------------

function goToSettings(group) {
  return () => {
    showTab("settings");
    select(group);
  };
}

function startRun(fromStage) {
  return act("/api/run/start", { from_stage: fromStage });
}

function rebuild() {
  const stage = $("rebuild-stage").value;
  const what = run.data.rebuild[stage];
  if (confirm(`Rebuild from ${stage}? ${what} are moved to spec/.invalidated/ and made again.`)) {
    startRun(stage);
  }
}

function stopRun() {
  if (confirm("Stop the run? Finished stages and tickets are kept; "
    + "the step that is running now is done again when you resume.")) {
    act("/api/run/stop", {});
  }
}

function controls(data) {
  const started = data.progress.started;
  const elsewhere = !data.running && data.holder;
  const from = [data.running, data.stopping, started, data.missing, data.holder, run.error];
  part("run-controls", from, () => {
    const missing = data.missing.map((what) => el("button", {
      type: "button",
      onclick: goToSettings(what === "config" ? "models" : "requirements"),
    }, what === "config" ? "Set up the settings" : "Write the requirements"));
    return [
      run.error && el("p", { class: "error", role: "alert" }, run.error),
      elsewhere && el("p", { class: "notice" },
        `A run is active in another process: ${data.holder}.`),
      el("p", { id: "activity", role: "status" }),
      !data.running && data.missing.length > 0
        && el("div", { class: "row" }, el("span", {}, "Before a run can start:"), ...missing),
      !data.running && !elsewhere && data.missing.length === 0 && el("div", { class: "row" },
        el("button", { type: "button", class: "primary", id: "start", onclick: () => startRun(null) },
          started ? "Resume" : "Start"),
        started && el("label", { class: "row" }, "Rebuild from",
          el("select", { id: "rebuild-stage" }, ...Object.keys(data.rebuild)
            .map((stage) => el("option", { value: stage }, stage)))),
        started && el("button", { type: "button", onclick: rebuild }, "Rebuild")),
    ];
  });
  const activity = data.running ? `${data.activity} (${duration(data.seconds)})` : "No run is active.";
  if ($("activity") && $("activity").textContent !== activity) $("activity").textContent = activity;
  $("stop").hidden = !data.running;
  $("stop").disabled = data.stopping || run.busy;
}

// ---- the interview ---------------------------------------------------------

const PARTS = {
  first: "First interview",
  self_review: "Self-review of the concept",
  readiness: "Readiness check",
};
const KINDS = [
  ["blocking", "Questions that need an answer"],
  ["assumptions", "Assumptions"],
  ["suggestions", "Suggestions"],
];
const CHOICES = [["accept", "Accept"], ["reject", "Reject"], ["defer", "Decide later"]];

// what was typed and not sent, kept over a reload of the page
const draftKey = (round) => `draft:${run.data.project}:${JSON.stringify(round)}`;

function draft(key) {
  try {
    return JSON.parse(localStorage.getItem(key)) || {};
  } catch {
    return {};
  }
}

// the proposed answers as they are shown: the recommended one first
const proposals = (item) =>
  [...(item.options || [])].sort((a, b) => Number(b.recommended) - Number(a.recommended));

// the space keeps the two words apart for a screen reader
const proposalName = (option) => [el("span", {}, option.text), option.recommended && " ",
  option.recommended && el("strong", { class: "recommended" }, "Recommended")];

// a blocking question with proposed answers: one of them, an own answer or later
function survey(item, legend, saved, keep) {
  const value = saved[item.id] || {};
  // a draft of an earlier version has only `text` and `defer`
  const pick = value.pick || (value.defer ? "defer" : value.text ? "own" : "");
  const name = `answer-of-${item.id}`;
  let chosen = value.option;
  const store = () => {
    const checked = field.querySelector("input[type=radio]:checked");
    if (checked?.dataset.option !== undefined) chosen = checked.dataset.option;
    keep(item.id, { pick: checked?.value || "", option: chosen, text: text.value });
  };
  const radio = (kind, checked, more = {}) =>
    el("input", { type: "radio", name, value: kind, checked, onchange: store, ...more });
  const own = radio("own", pick === "own");
  const text = el("textarea", {
    rows: "3", id: `answer-${item.id}`, "aria-label": `Own answer to ${item.id}`,
    // typing is choosing the own answer
    oninput: () => { own.checked = true; store(); },
  });
  text.value = value.text || "";
  const field = el("fieldset", { class: "item", "data-item": item.id }, legend,
    ...proposals(item).map((option) => el("label", { class: "option" },
      radio("option", pick === "option" && value.option === option.text,
        { "data-option": option.text }),
      el("span", {}, ...proposalName(option),
        option.consequence && el("span", { class: "hint" }, option.consequence)))),
    el("label", { class: "option" }, own, el("span", {}, "Own answer")),
    text,
    el("label", { class: "option" }, radio("defer", pick === "defer"),
      el("span", {}, "Decide later")));
  return field;
}

function itemField(item, kind, saved, keep) {
  const value = saved[item.id] || {};
  const legend = el("legend", {}, `${item.id} (${item.severity}): ${item.text}`);
  if (kind === "blocking" && proposals(item).length) return survey(item, legend, saved, keep);
  if (kind === "blocking") {
    const text = el("textarea", {
      rows: "4", id: `answer-${item.id}`, "aria-label": `Answer to ${item.id}`,
      oninput: () => keep(item.id, { text: text.value, defer: later.checked }),
    });
    text.value = value.text || "";
    const later = el("input", {
      type: "checkbox", checked: value.defer === true,
      onchange: () => {
        text.disabled = later.checked;
        keep(item.id, { text: text.value, defer: later.checked });
      },
    });
    text.disabled = later.checked;
    return el("fieldset", { class: "item", "data-item": item.id }, legend, text,
      el("label", {}, later, " Decide later"));
  }
  const chosen = value.decision || "accept";
  return el("fieldset", { class: "item", "data-item": item.id }, legend,
    el("div", { class: "row" }, ...CHOICES.map(([decision, label]) => el("label", {},
      el("input", {
        type: "radio", name: `decide-${item.id}`, value: decision, checked: chosen === decision,
        onchange: () => keep(item.id, { decision }),
      }), ` ${label}`))));
}

function answersOf(round, form) {
  const items = [];
  const missing = [];
  for (const [kind] of KINDS) {
    for (const item of round[kind]) {
      const field = form.querySelector(`[data-item="${CSS.escape(item.id)}"]`);
      if (kind !== "blocking") {
        items.push({ id: item.id, decision: field.querySelector("input:checked").value });
      } else if (proposals(item).length) {
        const checked = field.querySelector("input:checked");
        const text = checked?.value === "option"
          ? checked.dataset.option : field.querySelector("textarea").value.trim();
        if (checked?.value === "defer") items.push({ id: item.id, decision: "defer" });
        else {
          if (!checked || !text) missing.push(item.id);
          items.push({ id: item.id, decision: "answer", text });
        }
      } else if (field.querySelector("input").checked) {
        items.push({ id: item.id, decision: "defer" });
      } else {
        const text = field.querySelector("textarea").value.trim();
        if (!text) missing.push(item.id);
        items.push({ id: item.id, decision: "answer", text });
      }
    }
  }
  return { items, missing };
}

function interview(request) {
  const round = request.round;
  const key = draftKey(round);
  const saved = draft(key);
  const keep = (id, value) => {
    saved[id] = value;
    localStorage.setItem(key, JSON.stringify(saved));
  };
  const problem = el("p", { class: "error", role: "alert" }, "");
  const form = el("form", {
    class: "card", id: "interview",
    onsubmit: async (event) => {
      event.preventDefault();
      const { items, missing } = answersOf(round, form);
      if (missing.length) {
        problem.textContent = `Answer these or mark them "Decide later": ${missing.join(", ")}`;
        const open = form.querySelector(`[data-item="${CSS.escape(missing[0])}"]`);
        // the text field of an own answer, else the first choice
        const own = open.querySelector('input[value="own"]:checked');
        (own || !open.querySelector('input[type="radio"]')
          ? open.querySelector("textarea") : open.querySelector("input")).focus();
        return;
      }
      await act("/api/run/answers", { id: request.id, answers: { items } });
      if (!run.error) localStorage.removeItem(key);
    },
  },
  el("h2", {}, `${PARTS[round.part] || "Interview"}, round ${round.round}`),
  el("p", { class: "hint" }, "Claude goes on with your answers. An assumption you reject "
    + "becomes a question in the next round; \"Decide later\" records it as open."),
  ...KINDS.flatMap(([kind, title]) => round[kind].length
    ? [el("h3", {}, title), ...round[kind].map((item) => itemField(item, kind, saved, keep))]
    : []),
  problem,
  el("button", { type: "submit", class: "primary" }, "Send answers"));
  return form;
}

function answered(rounds) {
  return rounds.map(({ asked, answers }) => {
    const items = new Map(KINDS.flatMap(([kind]) => asked[kind]).map((item) => [item.id, item]));
    return el("div", { class: "card" },
      el("h3", {}, `${PARTS[asked.part] || "Interview"}, round ${asked.round}`),
      el("dl", {}, ...answers.items.flatMap((a) => [
        el("dt", {}, `${a.id}: ${items.get(a.id)?.text || ""}`),
        el("dd", {}, a.decision === "answer" ? a.text : a.decision),
        items.get(a.id)?.options?.length && el("dd", { class: "offered" }, "Proposed answers:",
          el("ul", {}, ...proposals(items.get(a.id)).map((option) => el("li", {},
            ...proposalName(option),
            option.consequence && el("span", { class: "hint" }, ` ${option.consequence}`))))),
      ])));
  });
}

function history(data) {
  // built once, so a section that is being read stays open
  part("run-history", true, () => [["approved", "Approved results"],
    ["earlier", "Earlier interview rounds"]].map(([id, title]) => el("details", {
    id, ontoggle: (event) => event.target.open && fill(event.target),
  }, el("summary", {}, title), el("div", {}))));
  const seen = JSON.stringify([data.progress.state?.increment, data.running,
    data.request ? data.request.id : data.stage]);
  if (run.seen !== undefined && run.seen !== seen) {
    for (const section of $("run-history").querySelectorAll(":scope > details[open]")) {
      fill(section);
    }
  }
  run.seen = seen;
}

// ---- approvals ---------------------------------------------------------------

const RESULTS = {
  requirements: "Normalised requirements",
  survey: "Project survey",
  concept: "Concept",
  guidelines: "Guidelines",
  tickets: "Tickets",
};

// the server renders the Markdown, without raw HTML
function rendered(html) {
  const node = el("div", { class: "document" });
  node.innerHTML = html;
  return node;
}

const readable = (documents) => documents.map((d) =>
  el("details", { "data-document": d.name }, el("summary", {}, d.name), rendered(d.html)));

function rejectionNote(request) {
  if (request.change_reason !== null) {
    return "Rejecting keeps the approved concept; the guidelines are adapted to it.";
  }
  if (request.last_attempt) {
    return `The ${request.stage} stage has run again already: rejecting this version ends the run.`;
  }
  const again = request.stage === "concept" ? " The interview starts again." : "";
  return `The ${request.stage} stage runs once more with your feedback; rejecting the next `
    + `version ends the run.${again}`;
}

function approval(request) {
  const key = `draft:${run.data.project}:approval:${request.stage}`;
  const kept = draft(key);
  const saved = kept.base === request.text ? kept : { base: request.text };
  const keep = (name, value) => {
    saved[name] = value;
    localStorage.setItem(key, JSON.stringify(saved));
  };
  const card = el("div", { class: "card", id: "approval" });
  const work = el("div", { id: "work" });
  const choices = el("div", { class: "row" });
  const problem = el("p", { class: "error", role: "alert" }, "");
  const show = (...nodes) => work.replaceChildren(...nodes);
  const button = (label, onclick, primary) =>
    el("button", { type: "button", class: primary ? "primary" : "", onclick }, label);

  const send = async (fields) => {
    await act("/api/run/decision", { id: request.id, ...fields });
    if (run.error) problem.textContent = run.error;
    else localStorage.removeItem(key);
  };

  const start = () => {
    show();
    choices.replaceChildren(
      button("Approve", () => send({ decision: "approve" }), true),
      button("Edit", edit),
      button("Reject", reject));
  };

  function edit() {
    const text = el("textarea", { rows: "24", "aria-label": "Changed text",
      oninput: () => keep("text", text.value) });
    text.value = saved.text ?? request.text;
    show(text);
    choices.replaceChildren(button("Review changes", () => review(text.value), true),
      button("Cancel", start));
    text.focus();
  }

  async function review(text) {
    let changes;
    try {
      changes = await api("/api/run/approval/diff", { id: request.id, text });
    } catch (error) {
      problem.textContent = error.message;
      return;
    }
    show(...(changes.diff ? diffBlock("Your changes", changes.diff)
      : [el("p", {}, "Nothing is changed: this approves the text as it is.")]));
    choices.replaceChildren(
      button("Approve this version",
        () => send({ decision: "edit", edited_artifact: text }), true),
      button("Back to editing", edit));
  }

  function reject() {
    const text = el("textarea", { rows: "5", id: "feedback",
      oninput: () => keep("feedback", text.value) });
    text.value = saved.feedback || "";
    show(el("p", { class: "hint" }, rejectionNote(request)),
      el("label", { for: "feedback" }, "What should be different?"), text);
    choices.replaceChildren(button("Send rejection", () => {
      if (!text.value.trim()) {
        problem.textContent = "A rejection needs feedback.";
        text.focus();
      } else send({ decision: "reject", feedback: text.value });
    }, true), button("Cancel", start));
    text.focus();
  }

  const body = el("div", {}, el("p", {}, "Loading …"));
  api("/api/run/approval", { id: request.id }).then((details) => {
    body.replaceChildren(...[
      details.diff_rejected && diffBlock("Changes to the version you rejected",
        details.diff_rejected),
      details.diff_approved && diffBlock("Changes to the approved concept",
        details.diff_approved),
      rendered(details.html),
      details.documents.length > 0 && el("div", {}, el("h3", {}, "Epics and tickets"),
        ...readable(details.documents)),
    ].flat().filter(Boolean));
  }, (error) => body.replaceChildren(el("p", { class: "error" }, error.message)));

  const title = RESULTS[request.stage] || request.stage;
  const changing = request.change_reason !== null;
  card.append(...[
    el("h2", {}, changing ? "A change to the approved concept" : `Approve: ${title}`),
    changing && el("p", { class: "notice" }, "This is not a second attempt after a rejection. "
      + "Implementing the guidelines needs a change to the concept you approved. Reason: "
      + request.change_reason),
    request.second_attempt && el("p", { class: "notice" },
      `A new version after your rejection. Your feedback was: ${request.feedback}`),
    request.replaced_edits.length > 0 && el("p", { class: "notice warning" },
      `An interrupted stage replaced files you had edited: ${request.replaced_edits.join(", ")}`),
    body, work, problem, choices,
  ].filter(Boolean));
  start();
  return card;
}

// the two sections with what was decided before, filled when they are open
async function fill(section) {
  const approved = section.id === "approved";
  const found = await api(approved ? "/api/run/approved" : "/api/run/interview");
  // drawn again only when it differs: what was opened inside stays open
  const from = JSON.stringify(found);
  if (section.dataset.from === from) return;
  section.dataset.from = from;
  const nested = () => [...section.querySelectorAll("details")];
  const name = (node) => node.dataset.result || node.dataset.document;
  const opened = new Set(nested().filter((node) => node.open).map(name));
  const shown = approved
    ? found.results.map((r) => el("details", { "data-result": r.stage },
      el("summary", {}, RESULTS[r.stage] || r.stage), rendered(r.html), ...readable(r.documents)))
    : answered(found.rounds);
  const none = approved ? "Nothing is approved yet." : "No answered interview rounds.";
  section.querySelector("div").replaceChildren(...(shown.length ? shown : [el("p", {}, none)]));
  for (const node of nested()) node.open = opened.has(name(node));
}

// the open request of the run: what it waits for from the user
function request(data) {
  const open = data.running ? data.request : null;
  part("run-request", [open, data.request_error], () => {
    if (!open) return [];
    const why = data.request_error && el("p", { class: "error", role: "alert" },
      `That was not accepted: ${data.request_error}`);
    return [why, open.type === "interview" ? interview(open) : approval(open)];
  });
}

// ---- questions of a stopped run ---------------------------------------------

function escalation(record, running) {
  const key = `draft:${run.data.project}:escalation:${record.ticket}:${record.timestamp}`;
  const name = `choice-${record.ticket || "run"}`;
  const answer = (fields) => act("/api/run/resolve",
    { ticket: record.ticket, timestamp: record.timestamp, ...fields });
  const saved = draft(key);
  const keep = () => localStorage.setItem(key, JSON.stringify(saved));
  const text = el("textarea", { rows: "4", "aria-label": `Answer for ${record.ticket || "the run"}`,
    oninput: () => { saved.text = text.value; keep(); } });
  text.value = saved.text || "";
  const problem = el("p", { class: "error", role: "alert" }, "");
  const title = record.drift ? "Final check: differences from the requirements (no ticket)"
    : record.ticket ? `${record.ticket}: ${record.kind.replaceAll("_", " ")}`
      : `The run: ${record.kind.replaceAll("_", " ")}`;
  return el("div", { class: "card", "data-escalation": record.ticket || "run" },
    el("h2", {}, title),
    el("pre", { class: "text" }, record.context),
    record.branches.length > 0 && el("p", { class: "notice" },
      `Work is kept on: ${record.branches.join(", ")}`),
    table("Open findings", ["Id", "Severity", "Where", "What"],
      record.ledger.filter((f) => f.status === "open")
        .map((f) => [f.id, f.severity, f.location, f.description])),
    record.drift && el("p", { class: "hint" },
      "This stays here until it is answered. The next run repeats the final check and takes "
      + "your answer into account."),
    running && el("p", { class: "hint" }, "It can be answered when the run has ended."),
    !running && record.questions.some((q) => q.options.length)
      && questionForm(record, saved, keep, answer, problem),
    !running && record.proposals.length > 0 && el("fieldset", {}, el("legend", {}, "Proposals"),
      // the recommended one first; each keeps its number
      ...[...record.proposals].sort((a, b) => Number(b.recommended) - Number(a.recommended))
        .map((p) => el("div", { class: "item" },
        el("label", {}, el("input", { type: "radio", name, value: p.id }),
          ` ${p.id}. ${p.title}`, p.recommended && " ",
          p.recommended && el("strong", { class: "recommended" }, "Recommended")),
        el("p", {}, p.description), el("p", { class: "hint" }, p.effect))),
      el("button", { type: "button", onclick: (event) => {
        const chosen = event.target.parentElement.querySelector("input:checked");
        if (chosen) answer({ choose: Number(chosen.value) });
        else problem.textContent = "Choose a proposal first.";
      } }, "Choose this proposal")),
    !running && el("div", {}, el("p", {}, "Or answer in your own words:"), text,
      el("button", { type: "button", onclick: () => {
        if (text.value.trim()) answer({ answer: text.value });
        else problem.textContent = "Write an answer first.";
      } }, "Send answer")),
    problem);
}

// each question of the implementer: a proposed answer or an own one
function questionForm(record, saved, keep, answer, problem) {
  saved.picks ||= [];
  const fields = record.questions.map((question, index) => {
    const value = saved.picks[index] || {};
    const label = `question ${index + 1} of ${record.ticket || "the run"}`;
    const name = `question-${record.ticket || "run"}-${index}`;
    const store = (more) => {
      saved.picks[index] = { ...saved.picks[index], ...more };
      keep();
    };
    const own = question.options.length > 0 && el("input", { type: "radio", name, value: "own",
      checked: value.pick === "own", onchange: () => store({ pick: "own" }) });
    const text = el("textarea", { rows: "3", "aria-label": `Own answer to ${label}`,
      // typing is choosing the own answer
      oninput: () => {
        if (own) own.checked = true;
        store({ pick: "own", text: text.value });
      } });
    text.value = value.text || "";
    const field = el("fieldset", { class: "item" },
      el("legend", {}, `${index + 1}. ${question.question}`),
      ...proposals(question).map((option, number) => el("label", { class: "option" },
        el("input", { type: "radio", name, value: number + 1,
          checked: value.pick === String(number + 1),
          onchange: () => store({ pick: String(number + 1) }) }),
        el("span", {}, ...proposalName(option),
          option.consequence && el("span", { class: "hint" }, option.consequence)))),
      own && el("label", { class: "option" }, own, el("span", {}, "Own answer")),
      text);
    const given = () => {
      const checked = field.querySelector("input:checked")?.value;
      if (checked && checked !== "own") return Number(checked);
      return (checked === "own" || !own) ? text.value.trim() : "";
    };
    return { field, given };
  });
  return el("div", {}, ...fields.map((f) => f.field),
    el("button", { type: "button", class: "primary", onclick: () => {
      const answers = fields.map((f) => f.given());
      const missing = answers.findIndex((given) => !given);
      if (missing < 0) answer({ answers });
      else problem.textContent = `Answer question ${missing + 1} first.`;
    } }, "Send answers"));
}

function questions(data) {
  const open = data.progress.state?.escalations || [];
  const next = data.progress.next_phase;
  part("run-questions", [open, next, data.running], () => [
    ...open.map((record) => escalation(record, data.running)),
    !data.running && open.length > 0 && el("p", { class: "notice" },
      "A run can be resumed with open questions; what depends on them stays blocked."),
    !data.running && next && open.length === 0 && el("div", { class: "card", id: "phase" },
      el("h2", {}, `Next phase: ${next.name}`),
      el("p", {}, "The active phase is implemented. Activating the next one adds its tickets; "
        + "then resume."),
      el("button", { type: "button", class: "primary",
        onclick: () => act("/api/run/phase", { phase: next.id }) }, `Activate ${next.name}`)),
  ]);
}

// ---- progress --------------------------------------------------------------

function stageList(data) {
  const state = data.progress.state;
  if (!state) return null;
  return el("ul", { class: "stages", id: "stages" }, ...STAGES.map(([id, name]) => {
    let text = state.approvals[id] || "";
    if (id === "implement") text = state.implementation;
    if (id === "freeze") text = "";
    if (data.running && data.stage === id) {
      text = data.request ? "waiting for you" : "running";
    }
    return el("li", { "data-stage": id, class: data.running && data.stage === id ? "current" : "" },
      el("span", { class: "name" }, name), el("span", {}, text));
  }));
}

function table(caption, headings, rows) {
  if (!rows.length) return null;
  return el("div", { class: "table-wrap" }, el("h3", {}, caption), el("table", {},
    el("thead", {}, el("tr", {}, ...headings.map((h) => el("th", {}, h)))),
    el("tbody", {}, ...rows.map((row) => el("tr", {}, ...row.map((c) => el("td", {}, String(c))))))));
}

function progress(data) {
  const info = data.progress;
  const state = info.state;
  if (state) {
    const spent = info.subscription
      ? `${dollars(state.spend_total)} usage (information only)` : `${dollars(state.spend_total)} spent`;
    if ($("spent").textContent !== spent) $("spent").textContent = spent;
  }
  part("run-progress", [info, data.stage, data.running, Boolean(data.request)], () => {
    if (!state) return [info.problem && el("p", { class: "error" }, info.problem)];
    return [
      info.branch_note && el("p", { class: "notice" }, info.branch_note),
      info.own_spec_folder && el("p", { class: "notice warning" },
        "The project has a spec/ folder of its own; the harness writes there too."),
      stageList(data),
      !info.subscription && state.spend_latest !== null && el("p", {},
        `Latest run: ${dollars(state.spend_latest)} of ${dollars(info.budget_usd)} budget`),
      table("Epics", ["Epic", "Done", "Open", "Acceptance tests", "Gate"],
        state.epics.map((e) => [e.id, e.done, e.pending, e.acceptance, e.gate])),
      table("Finished", ["Ticket", "Review rounds", "Summary"],
        state.tickets.map((t) => [t.id, t.rounds, t.summary])),
      table("In review", ["Ticket", "Review rounds", "Open findings", "Disputed"],
        state.in_review.map((u) => [u.id, u.rounds, u.open, u.declined_rejected])),
      table("Parallel sessions", ["Ticket", "State", "Review rounds"],
        state.sessions.map((s) => [s.unit, s.state, s.rounds])),
      table("Merges", ["Ticket", "Outcome"], state.merges.map((m) => [m.unit, m.status])),
      table("Decisions", ["Ticket", "Decision"],
        state.decisions.map((d) => [d.ticket || "", d.resolution])),
    ];
  });
}

function notes(data) {
  part("run-notes", data.notes, () => data.notes.length ? [
    el("h3", {}, "Warnings and notices"),
    el("ul", {}, ...data.notes.map((n) =>
      el("li", { class: n.kind === "warning" ? "warning" : "" }, n.text))),
  ] : []);
}

// ---- how a run ended -------------------------------------------------------

// the headline per way a run can end; what to do about it comes from the server
const ENDINGS = {
  finished: "Finished.",
  finished_with_warnings: "Finished, with open points.",
  escalation: "Stopped: a decision of yours is needed.",
  phase_boundary: "The active phase is implemented.",
  usage_limit: "Paused: the usage limit of the Claude subscription was reached.",
  budget_reached: "Stopped: the budget of this run is reached.",
  rejected_twice: "Stopped: the result was rejected a second time.",
  preflight_failed: "Stopped: a check before the run failed.",
  container_unavailable: "Stopped: Docker or the container image is not available.",
  call_failed: "Stopped: a call to Claude failed.",
  unusable_answer: "Stopped: Claude's answer could not be used.",
  project_not_ready: "Stopped: the project is not ready.",
  files_changed: "Stopped: files of the harness were changed during a run that was killed.",
  invalid_config: "Stopped: the settings are not valid.",
  harness_error: "Stopped: the run failed.",
  unexpected_error: "Stopped: an unexpected error.",
  project_busy: "Not started: another run is working on this project.",
  stopped: "Stopped. Finished stages and tickets are kept.",
};
// endings whose messages are technical; the explanation says what happened
const DETAILS = ["harness_error", "unexpected_error", "unusable_answer"];

// what each option of the server does
const ACTIONS = {
  resume: () => startRun(null),
  rebuild: (option) => {
    const what = run.data.rebuild[option.target];
    if (confirm(`Rebuild from ${option.target}? ${what} are moved to spec/.invalidated/ `
      + "and made again.")) startRun(option.target);
  },
  settings: (option) => goToSettings(option.target)(),
  document: (option) => {
    goToSettings("requirements")();
    $(`doc-${option.target}`)?.focus();
  },
  answer: () => {
    $("run-questions").scrollIntoView();
    $("run-questions").querySelector("textarea, input")?.focus();
  },
  phase: (option) => act("/api/run/phase", { phase: option.target }),
  log: () => {
    const section = $("log");
    section.open = true;
    section.scrollIntoView();
    section.querySelector("summary").focus();
  },
  copy: () => navigator.clipboard.writeText(run.data.result.messages.join("\n")),
};

function choices(options) {
  return el("ul", { class: "options" }, ...options.map((option, index) => el("li", {},
    el("button", { type: "button", class: index === 0 ? "primary" : "",
      "data-action": option.action, onclick: () => ACTIONS[option.action](option) },
    option.label),
    el("span", { class: "hint" }, `${index === 0 ? "Recommended. " : ""}${option.effect}`),
    option.command && el("code", {}, option.command))));
}

function summary(data) {
  const state = data.progress.state;
  if (!state) return null;
  const open = state.escalations.length;
  const whole = !data.progress.next_phase && !open && state.implementation === "finished";
  const tickets = state.tickets.filter((t) => t.id.startsWith("T-")).length;
  return el("p", {}, `${tickets} ticket(s) finished, ${dollars(state.spend_total)} `
    + `${data.progress.subscription ? "usage (information only)" : "spent"}. `
    + (whole ? "The project is finished." : open ? `${open} question(s) are still open.` : ""));
}

function result(data) {
  const ending = !data.running && data.result;
  part("run-result", [ending, data.progress.state?.escalations.length,
    data.progress.next_phase], () => {
    if (!ending) return [];
    const messages = ending.messages.map((m) => el("p", {}, m));
    return [el("div", { class: "card", id: "ending", "data-kind": ending.kind },
      el("h2", {}, ENDINGS[ending.kind] || ending.kind),
      el("p", { class: "explanation" }, ending.explanation),
      ...(DETAILS.includes(ending.kind)
        ? [el("details", {}, el("summary", {}, "Technical details"), ...messages)] : messages),
      choices(ending.options || []),
      ending.kind.startsWith("finished") && summary(data))];
  });
}

// ---- the run log -------------------------------------------------------------

async function fillLog() {
  const section = $("log");
  if (!section?.open) return;
  let found;
  try {
    found = await api("/api/run/log");
  } catch (error) {
    found = { entries: [], problem: error.message };
  }
  const wanted = $("log-stage").value;
  const from = JSON.stringify([found, wanted]);
  if (section.dataset.from === from) return;
  section.dataset.from = from;
  const stages = [...new Set(found.entries.map((e) => e.stage))].sort();
  if (wanted && !stages.includes(wanted)) stages.push(wanted);
  $("log-stage").replaceChildren(el("option", { value: "" }, "all stages"),
    ...stages.map((stage) => el("option", { value: stage }, stage)));
  $("log-stage").value = wanted;
  const shown = found.entries.filter((e) => !wanted || e.stage === wanted);
  $("log-entries").replaceChildren(...[
    found.problem && el("p", { class: "notice warning" }, found.problem),
    table("Calls, newest first", ["Time", "Stage", "Model", "Tokens in / out", "Cost", "Session"],
      shown.map((e) => [new Date(e.time).toLocaleString(), e.stage, e.model,
        `${e.input_tokens} / ${e.output_tokens}`, `$${e.cost_usd.toFixed(4)}`, e.session || ""])),
    !shown.length && el("p", {}, "No runs recorded."),
  ].filter(Boolean));
}

function runLog() {
  // built once, so it stays open while the run goes on
  part("run-log", true, () => [el("details", { id: "log", ontoggle: fillLog },
    el("summary", {}, "Run log"),
    el("label", { class: "row" }, "Stage",
      el("select", { id: "log-stage", onchange: fillLog },
        el("option", { value: "" }, "all stages"))),
    el("div", { id: "log-entries" }))]);
  fillLog();
}

// ---- telling the user ------------------------------------------------------

const TITLE = document.title;
const mayAsk = () => "Notification" in window && Notification.permission === "default";

// what waits for the user now; `id` is the same after a reload
function waiting(data) {
  const events = [];
  if (data.running && data.request) {
    const what = data.request.type === "interview" ? "An interview round" : "An approval";
    events.push({ id: data.request.id, mark: "(!)", text: `${what} is waiting for you.` });
  }
  for (const record of data.progress.state?.escalations || []) {
    events.push({
      id: `${record.ticket}:${record.timestamp}`, mark: "(!)",
      text: `A question about ${record.ticket || "the run"} is waiting for you.`,
    });
  }
  if (!data.running && data.result) {
    const headline = ENDINGS[data.result.kind] || data.result.kind;
    events.push({ id: data.result.id, mark: "(done)", text: `The run has ended. ${headline}` });
  }
  return events;
}

function notify(data) {
  const events = waiting(data);
  const mark = events.some((e) => e.mark === "(!)") ? "(!)" : events[0]?.mark;
  const title = mark ? `${mark} ${TITLE}` : TITLE;
  if (document.title !== title) document.title = title;
  $("notify").hidden = !mayAsk();
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  // shared by the tabs, so each event is told once
  const key = `notified:${data.project}`;
  const told = new Set(draft(key).ids || []);
  const fresh = events.filter((e) => !told.has(e.id));
  if (!fresh.length) return;
  for (const event of fresh) told.add(event.id);
  localStorage.setItem(key, JSON.stringify({ ids: [...told].slice(-100) }));
  for (const event of fresh) new Notification(TITLE, { body: event.text, tag: event.id });
}

// ---- the loop --------------------------------------------------------------

let polling = null;

async function poll() {
  clearTimeout(polling);
  try {
    run.data = await api("/api/run");
    $("connection").hidden = true;
    $("run-view").classList.remove("stale");
  } catch (error) {
    $("connection").hidden = false;
    $("connection").textContent = `${error.message} What is shown may be out of date.`;
    $("run-view").classList.add("stale");
    $("stop").disabled = true;
    run.shown.delete("run-controls");
    polling = setTimeout(poll, 2000);
    return;
  }
  const data = run.data;
  setLocked(data.holder);
  controls(data);
  request(data);
  questions(data);
  result(data);
  history(data);
  runLog();
  progress(data);
  notes(data);
  notify(data);
  polling = setTimeout(poll, 1000);
}

$("stop").addEventListener("click", stopRun);
// browsers only ask for the permission after a click
$("notify").addEventListener("click", async () => {
  await Notification.requestPermission();
  await poll();
});
poll();
