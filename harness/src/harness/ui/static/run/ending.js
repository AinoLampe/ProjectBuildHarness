// How a run ended and what can be done now.
import { confirmRebuild, goToSettings, startRun } from "./controls.js";
import { act } from "./loop.js";
import { dollars, part, run } from "./state.js";
import { $, el } from "../shared/dom.js";

// endings whose messages are technical; the explanation says what happened
const DETAILS = ["harness_error", "unexpected_error", "unusable_answer"];

// what each option of the server does
const ACTIONS = {
  resume: () => startRun(null),
  rebuild: (option) => confirmRebuild(option.target),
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

export function result(data) {
  const ending = !data.running && data.result;
  part("run-result", [ending, data.progress.state?.escalations.length,
    data.progress.next_phase], () => {
    if (!ending) return [];
    const messages = ending.messages.map((m) => el("p", {}, m));
    return [el("div", { class: "card", id: "ending", "data-kind": ending.kind },
      el("h2", {}, ending.headline || ending.kind),
      el("p", { class: "explanation" }, ending.explanation),
      ...(DETAILS.includes(ending.kind)
        ? [el("details", {}, el("summary", {}, "Technical details"), ...messages)] : messages),
      choices(ending.options || []),
      ending.kind.startsWith("finished") && summary(data))];
  });
}
