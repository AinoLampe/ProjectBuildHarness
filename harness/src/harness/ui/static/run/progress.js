// How far the project is, and what the run warns about.
import { dollars, part } from "./state.js";
import { $, el } from "../shared/dom.js";

function stageList(data) {
  const state = data.progress.state;
  if (!state) return null;
  return el("ul", { class: "stages", id: "stages" }, ...data.stages.map(({ id, name }) => {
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

export function table(caption, headings, rows) {
  if (!rows.length) return null;
  return el("div", { class: "table-wrap" }, el("h3", {}, caption), el("table", {},
    el("thead", {}, el("tr", {}, ...headings.map((h) => el("th", {}, h)))),
    el("tbody", {}, ...rows.map((row) => el("tr", {}, ...row.map((c) => el("td", {}, String(c))))))));
}

export function progress(data) {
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

export function notes(data) {
  part("run-notes", data.notes, () => data.notes.length ? [
    el("h3", {}, "Warnings and notices"),
    el("ul", {}, ...data.notes.map((n) =>
      el("li", { class: n.kind === "warning" ? "warning" : "" }, n.text))),
  ] : []);
}
