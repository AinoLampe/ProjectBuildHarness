// A round of the interview, and the rounds answered before.
import { blockingAnswer, blockingField, proposalName, proposals } from "./blocking.js";
import { act } from "./loop.js";
import { run } from "./state.js";
import { el } from "../shared/dom.js";
import { draft, dropDraft, storeDraft } from "../shared/drafts.js";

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

const draftKey = (round) => `draft:${run.data.project}:${JSON.stringify(round)}`;

function itemField(item, kind, saved, keep) {
  const value = saved[item.id] || {};
  const legend = el("legend", {}, `${item.id} (${item.severity}): ${item.text}`);
  if (kind === "blocking") return blockingField(item, legend, saved, keep);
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
        continue;
      }
      const answer = blockingAnswer(item, field);
      if (answer.missing) missing.push(item.id);
      items.push(answer.entry);
    }
  }
  return { items, missing };
}

export function interview(request) {
  const round = request.round;
  const key = draftKey(round);
  const saved = draft(key);
  const keep = (id, value) => {
    saved[id] = value;
    storeDraft(key, saved);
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
      if (!run.error) dropDraft(key);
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

export function answered(rounds) {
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
