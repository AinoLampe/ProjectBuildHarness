// What was decided before: approved results and answered rounds.
import { RESULTS, readable, rendered } from "./approval.js";
import { answered } from "./interview.js";
import { part, run } from "./state.js";
import { api } from "../shared/api.js";
import { $, el } from "../shared/dom.js";

export function earlier(data) {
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
