// The log of the calls.
import { table } from "./progress.js";
import { part } from "./state.js";
import { api } from "../shared/api.js";
import { $, el } from "../shared/dom.js";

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

export function runLog() {
  // built once, so it stays open while the run goes on
  part("run-log", true, () => [el("details", { id: "log", ontoggle: fillLog },
    el("summary", {}, "Run log"),
    el("label", { class: "row" }, "Stage",
      el("select", { id: "log-stage", onchange: fillLog },
        el("option", { value: "" }, "all stages"))),
    el("div", { id: "log-entries" }))]);
  fillLog();
}
