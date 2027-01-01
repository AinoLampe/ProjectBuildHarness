// A question that needs an answer: its form and what the form says.
import { el } from "../shared/dom.js";
import { draftArea } from "../shared/drafts.js";

// the proposed answers as they are shown: the recommended one first
export const proposals = (item) =>
  [...(item.options || [])].sort((a, b) => Number(b.recommended) - Number(a.recommended));

// the space keeps the two words apart for a screen reader
export const proposalName = (option) => [el("span", {}, option.text), option.recommended && " ",
  option.recommended && el("strong", { class: "recommended" }, "Recommended")];

export const proposalOption = (input, option) => el("label", { class: "option" }, input,
  el("span", {}, ...proposalName(option),
    option.consequence && el("span", { class: "hint" }, option.consequence)));

export const ownOption = (input) => el("label", { class: "option" }, input, el("span", {}, "Own answer"));

// a question with proposed answers: one of them, an own answer or later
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
  // typing is choosing the own answer
  const text = draftArea({ rows: "3", id: `answer-${item.id}`, "aria-label": `Own answer to ${item.id}` },
    value.text, () => { own.checked = true; store(); });
  const field = el("fieldset", { class: "item", "data-item": item.id }, legend,
    ...proposals(item).map((option) => proposalOption(
      radio("option", pick === "option" && value.option === option.text,
        { "data-option": option.text }), option)),
    ownOption(own),
    text,
    el("label", { class: "option" }, radio("defer", pick === "defer"),
      el("span", {}, "Decide later")));
  return field;
}

// a question without proposed answers: a text or later
function openQuestion(item, legend, saved, keep) {
  const value = saved[item.id] || {};
  const store = () => keep(item.id, { text: text.value, defer: later.checked });
  const text = draftArea({ rows: "4", id: `answer-${item.id}`, "aria-label": `Answer to ${item.id}` },
    value.text, store);
  const later = el("input", {
    type: "checkbox", checked: value.defer === true,
    onchange: () => {
      text.disabled = later.checked;
      store();
    },
  });
  text.disabled = later.checked;
  return el("fieldset", { class: "item", "data-item": item.id }, legend, text,
    el("label", {}, later, " Decide later"));
}

export const blockingField = (item, legend, saved, keep) =>
  (proposals(item).length ? survey : openQuestion)(item, legend, saved, keep);

// what the user answered in `blockingField`, and whether anything is missing
export function blockingAnswer(item, field) {
  const defer = { entry: { id: item.id, decision: "defer" }, missing: false };
  const answer = (text, missing) =>
    ({ entry: { id: item.id, decision: "answer", text }, missing });
  const typed = () => field.querySelector("textarea").value.trim();
  if (!proposals(item).length) {
    if (field.querySelector("input").checked) return defer;
    const text = typed();
    return answer(text, !text);
  }
  const checked = field.querySelector("input:checked");
  if (checked?.value === "defer") return defer;
  const text = checked?.value === "option" ? checked.dataset.option : typed();
  return answer(text, !checked || !text);
}
