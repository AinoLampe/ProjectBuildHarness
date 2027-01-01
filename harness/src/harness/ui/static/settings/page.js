// The settings page, built from what the server describes.
import { fieldBlock } from "./controls.js";
import { documentBlock } from "./documents.js";
import { modelsSection } from "./models.js";
import { headerActions, presetPicker } from "./presets.js";
import { built, slots, state, updates } from "./state.js";
import { refresh } from "./status.js";
import { backend, lookup } from "./values.js";
import { $, el } from "../shared/dom.js";

function setup() {
  const name = state.form.fields.find((f) => f.path === "project.name");
  const { menu, apply, description } = presetPicker("setup-preset");
  return el("div", { id: "setup", class: "notice" },
    el("h2", {}, "Set up this project"),
    el("p", {}, "This project is not set up yet. Enter a name, adjust what you like and save. " +
      "The models are balanced defaults; a preset is optional."),
    fieldBlock(name, "setup"),
    el("div", { class: "row" }, menu, apply, description),
    documentBlock(state.documents.find((d) => d.name === "requirements"), "setup-requirements"));
}

function section(group) {
  const fields = state.form.fields.filter((f) => f.group === group.id &&
    !f.path.startsWith("models.*") && f.path !== "runtime.backend" &&
    !f.only_when_creating);
  const nodes = [el("h2", {}, group.label)];
  if (group.id === "requirements") {
    nodes.push(...state.documents.map((d) => documentBlock(d, `doc-${d.name}`)));
  }
  if (group.id === "models") nodes.push(...modelsSection());
  if (group.id === "budget") {
    const notice = el("p", { class: "notice" },
      "With the Claude subscription these limits are not enforced.");
    updates.push(() => { notice.hidden = backend() === "api"; });
    nodes.push(notice);
  }
  nodes.push(...fields.filter((f) => !f.advanced).map((f) => fieldBlock(f, group.id)));
  const advanced = fields.filter((f) => f.advanced);
  if (advanced.length) {
    nodes.push(el("details", {}, el("summary", {}, "Advanced"),
      ...advanced.map((f) => fieldBlock(f, group.id))));
  }
  return el("section", { "data-group": group.id }, ...nodes);
}

function groups() {
  return state.form.groups;
}

export function select(group) {
  state.group = group;
  for (const node of $("main").children) {
    if (node.dataset.group) node.hidden = node.dataset.group !== group;
  }
  for (const button of $("nav").children) {
    if (button.dataset.group === group) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
}

export function build() {
  built.controller.abort();
  built.controller = new AbortController();
  updates.length = 0;
  slots.length = 0;
  $("nav").replaceChildren(...groups().map((g) =>
    el("button", { type: "button", "data-group": g.id, onclick: () => select(g.id) }, g.label)));
  const unnamed = !state.config.yaml_error && !lookup(state.config.values, ["project", "name"]);
  $("main").replaceChildren(...(unnamed ? [setup()] : []), ...groups().map(section));
  headerActions();
  if (state.config.yaml_error) {
    for (const node of document.querySelectorAll("main input, main select, main textarea, main button")) {
      node.disabled = true;
    }
  }
  $("project-path").textContent = state.config.project;
  const project = state.config.project;
  $("run-command").textContent = `harness run --project ${
    /^[\w./\\:~-]+$/.test(project) ? project : `"${project}"`}`;
  select(state.group);
  refresh();
}
