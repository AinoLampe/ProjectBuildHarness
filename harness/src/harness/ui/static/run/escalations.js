// The questions of a stopped run, and the next phase.
import { ownOption, proposalOption, proposals } from "./blocking.js";
import { act } from "./loop.js";
import { table } from "./progress.js";
import { part, run } from "./state.js";
import { el } from "../shared/dom.js";
import { draft, draftArea, storeDraft } from "../shared/drafts.js";

function escalation(record, running) {
  const key = `draft:${run.data.project}:escalation:${record.ticket}:${record.timestamp}`;
  const name = `choice-${record.ticket || "run"}`;
  const answer = (fields) => act("/api/run/resolve",
    { ticket: record.ticket, timestamp: record.timestamp, ...fields });
  const saved = draft(key);
  const keep = () => storeDraft(key, saved);
  const text = draftArea({ rows: "4", "aria-label": `Answer for ${record.ticket || "the run"}` },
    saved.text, (typed) => { saved.text = typed; keep(); });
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
    // typing is choosing the own answer
    const text = draftArea({ rows: "3", "aria-label": `Own answer to ${label}` },
      value.text, (typed) => {
        if (own) own.checked = true;
        store({ pick: "own", text: typed });
      });
    const field = el("fieldset", { class: "item" },
      el("legend", {}, `${index + 1}. ${question.question}`),
      ...proposals(question).map((option, number) => proposalOption(
        el("input", { type: "radio", name, value: number + 1,
          checked: value.pick === String(number + 1),
          onchange: () => store({ pick: String(number + 1) }) }), option)),
      own && ownOption(own),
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

export function questions(data) {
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
