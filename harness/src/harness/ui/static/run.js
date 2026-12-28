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
  project_not_ready: "Stopped: the project is not ready.",
  files_changed: "Stopped: files of the harness were changed during a run that was killed.",
  invalid_config: "Stopped: the settings are not valid.",
  harness_error: "Stopped: the run failed.",
  unexpected_error: "Stopped: an unexpected error.",
  project_busy: "Not started: another run is working on this project.",
  stopped: "Stopped. Finished stages and tickets are kept.",
};

function result(data) {
  part("run-result", [data.running, data.result], () => {
    const ending = !data.running && data.result;
    if (!ending) return [];
    return [el("div", { class: "card", id: "ending" },
      el("h2", {}, ENDINGS[ending.kind] || ending.kind),
      ...ending.messages.map((m) => el("p", {}, m)))];
  });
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
  result(data);
  progress(data);
  notes(data);
  polling = setTimeout(poll, 1000);
}

$("stop").addEventListener("click", stopRun);
poll();
