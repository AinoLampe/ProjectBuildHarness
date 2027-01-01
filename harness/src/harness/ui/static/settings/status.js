// Checking the pending changes and saying where the page stands.
import { load } from "./saving.js";
import { slots, state, updates } from "./state.js";
import { changes, settingChanges } from "./values.js";
import { api } from "../shared/api.js";
import { $, el } from "../shared/dom.js";

// Back to what is on disk, after asking.
export function discard() {
  const count = settingChanges() + state.texts.size;
  const names = [...state.texts.keys()].map((name) => `${name}.md`).join(" and ");
  const what = `${count} unsaved change${count === 1 ? "" : "s"}`
    + (names ? `, including your text in ${names}` : "");
  if (!count || confirm(`Discard ${what}? This cannot be undone.`)) load(false);
}

let timer = null;
let sequence = 0;

export function changed() {
  state.message = "";
  refresh();
  clearTimeout(timer);
  timer = setTimeout(validate, 250);
}

export async function validate() {
  const mine = ++sequence;
  if (state.config.yaml_error) return;
  let issues;
  try {
    if (state.pending.size) issues = (await api("/api/config/validate", { changes: changes() })).issues;
    else issues = state.config.issues;
  } catch (error) {
    issues = [{ field: "", message: error.message }];
  }
  if (mine !== sequence) return;
  state.issues = issues;
  refresh();
}

function showIssues() {
  for (const slot of slots) slot.element.textContent = "";
  const general = [];
  const groups = new Set();
  for (const issue of state.issues) {
    const best = new Map(); // group -> the closest place in it
    for (const slot of slots) {
      const fits = issue.field === slot.path || issue.field.startsWith(`${slot.path}.`);
      if (fits && !(best.get(slot.group)?.path.length >= slot.path.length)) {
        best.set(slot.group, slot);
      }
    }
    for (const { element, group } of best.values()) {
      element.textContent += `${element.textContent ? " " : ""}${issue.message}`;
      groups.add(group);
    }
    if (!best.size) {
      // a new project: don't list what is simply not filled in yet
      general.push(issue.field ? `${issue.field}: ${issue.message}` : issue.message);
    }
  }
  for (const button of $("nav").children) {
    button.classList.toggle("has-error", groups.has(button.dataset.group));
  }
  return general;
}

function banner(general) {
  const items = [];
  const reload = (keep, label) =>
    el("button", { type: "button", onclick: () => load(keep) }, label);
  if (state.config.yaml_error) {
    items.push(el("div", {}, `${state.config.yaml_error} Correct the file, then `,
      reload(true, "Reload"), "."));
  }
  if (state.conflict) {
    items.push(el("div", {},
      "A file was changed elsewhere after this page loaded it. Nothing was saved. ",
      reload(true, "Reload the file and keep my entries"), " ",
      el("button", { type: "button", onclick: discard }, "Discard my entries")));
  }
  if (state.message) items.push(el("div", {}, state.message));
  for (const broken of state.brokenPresets) {
    items.push(el("div", {}, `The preset file ${broken.file} cannot be used: ${broken.message}`));
  }
  for (const text of general) items.push(el("div", {}, text));
  const node = $("banner");
  const signature = items.map((i) => i.textContent).join("\n");
  if (node.dataset.signature !== signature) {
    node.replaceChildren(...items);
    node.dataset.signature = signature;
  }
}

export function refresh() {
  for (const update of updates) update();
  banner(showIssues());
  const count = settingChanges() + state.texts.size;
  // a text can be saved whatever is wrong with the settings
  const errors = settingChanges() > 0 && state.issues.length > 0;
  $("status").textContent = count
    ? `${count} unsaved change${count === 1 ? "" : "s"}${errors ? " – correct the errors" : ""}`
    : "No unsaved changes";
  const broken = Boolean(state.config.yaml_error) && settingChanges() > 0;
  $("discard").disabled = !count;
  $("review").disabled = !count || broken;
  $("save").disabled = !count || errors || broken || state.theirs.size > 0 || state.saving
    || Boolean(state.locked);
}

export const fail = (error) => {
  if (error.kind === "conflict") state.conflict = true;
  else state.message = error.message;
  if (error.issues) state.issues = error.issues;
  refresh();
};
