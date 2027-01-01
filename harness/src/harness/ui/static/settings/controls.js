// One control per kind of setting.
import { slots, state, updates } from "./state.js";
import { changed } from "./status.js";
import { get, key, set, unset } from "./values.js";
import { el } from "../shared/dom.js";

export function showValue(input, value) {
  if (document.activeElement === input) return;
  input.value = value === undefined || value === null ? "" : String(value);
}

export const number = (text) => (text.trim() !== "" && Number.isFinite(Number(text)) ? Number(text) : text);

export function slot(path, group) {
  const element = el("div", { class: "error", "data-error": path });
  slots.push({ path, element, group });
  return element;
}

export function mark(input, path) {
  input.classList.toggle("changed", state.pending.has(key(path)));
}

function defaultText(field) {
  if (field.default === null || field.default === undefined) return "not set";
  if (Array.isArray(field.default)) return field.default.join(", ") || "none";
  if (field.type === "rates") return "none";
  return String(field.default);
}

export function textInput(path, attributes, parse = (text) => text) {
  const input = el("input", { type: "text", ...attributes });
  input.addEventListener("input", () => {
    if (input.value === "") unset(path);
    else set(path, parse(input.value));
    changed();
  });
  updates.push(() => {
    showValue(input, get(path));
    mark(input, path);
  });
  return input;
}

function choice(path, field, id) {
  const select = el("select", { id, "data-path": path.join(".") });
  const none = field.required ? "choose …" : `default (${defaultText(field)})`;
  select.append(el("option", { value: "" }, none));
  for (const value of field.choices) select.append(el("option", { value }, value));
  select.addEventListener("change", () => {
    if (select.value === "") unset(path);
    else set(path, select.value);
    changed();
  });
  updates.push(() => {
    const value = get(path);
    select.querySelector("[data-other]")?.remove();
    const text = value === undefined ? "" : JSON.stringify(value).replace(/^"|"$/g, "");
    if (value !== undefined && !field.choices.includes(value)) {
      select.append(el("option", { value: text, "data-other": true }, `not valid: ${text}`));
    }
    select.value = text;
    mark(select, path);
  });
  return select;
}

function checkbox(path, field, id) {
  const input = el("input", { type: "checkbox", id, "data-path": path.join(".") });
  input.addEventListener("change", () => {
    set(path, input.checked);
    changed();
  });
  updates.push(() => {
    input.checked = Boolean(get(path) ?? field.default);
    mark(input, path);
  });
  return input;
}

function multi(path, field, id) {
  const box = el("div", { class: "row", id, role: "group", "aria-label": field.label });
  for (const value of field.choices) {
    const input = el("input", { type: "checkbox", value, "data-path": path.join(".") });
    input.addEventListener("change", () => {
      const chosen = [...box.querySelectorAll("input:checked")].map((i) => i.value);
      set(path, chosen);
      changed();
    });
    updates.push(() => {
      const chosen = get(path) ?? field.default ?? [];
      input.checked = Array.isArray(chosen) && chosen.includes(value);
      mark(input, path);
    });
    box.append(el("label", {}, input, ` ${value}`));
  }
  return box;
}

function lines(path, field, id) {
  const area = el("textarea", { id, rows: 3, "data-path": path.join(".") });
  area.addEventListener("input", () => {
    set(path, area.value.split("\n").map((l) => l.trim()).filter(Boolean));
    changed();
  });
  updates.push(() => {
    const value = get(path) ?? field.default ?? [];
    if (document.activeElement !== area) {
      area.value = Array.isArray(value) ? value.join("\n") : String(value);
    }
    mark(area, path);
  });
  return area;
}

function rates(path, id) {
  const box = el("div", { id });
  let shown = null;
  const rows = () => Object.entries(get(path) || {});
  const store = () => {
    const table = {};
    for (const row of box.querySelectorAll("[data-rate]")) {
      const [name, input, output] = row.querySelectorAll("input");
      if (name.value) {
        table[name.value] = {
          input_per_mtok_usd: number(input.value),
          output_per_mtok_usd: number(output.value),
        };
      }
    }
    if (Object.keys(table).length) set(path, table);
    else unset(path);
    shown = key(Object.keys(table));
    changed();
  };
  const row = (name, rate) => {
    const field = (value, label) =>
      el("input", { type: "text", value: value ?? "", "aria-label": label, oninput: store });
    const line = el("div", { class: "row", "data-rate": true },
      field(name, "Model ID"),
      field(rate.input_per_mtok_usd, "Input price per million tokens"),
      field(rate.output_per_mtok_usd, "Output price per million tokens"));
    line.append(el("button", { type: "button", onclick: () => { line.remove(); store(); } },
      "Remove"));
    return line;
  };
  updates.push(() => {
    const names = key(rows().map(([name]) => name));
    if (box.contains(document.activeElement) || names === shown) return;
    shown = names;
    box.replaceChildren(
      el("div", { class: "hint" }, "Model ID, input price, output price"),
      ...rows().map(([name, rate]) => row(name, rate)),
      el("button", { type: "button", onclick: (event) => {
        box.insertBefore(row("", {}), event.target);
      } }, "Add a model price"));
  });
  return box;
}

export function fieldBlock(field, group) {
  const path = field.path.split(".");
  const id = `f-${field.path}`;
  let control;
  if (field.type === "enum") control = choice(path, field, id);
  else if (field.type === "bool") control = checkbox(path, field, id);
  else if (field.type === "multi") control = multi(path, field, id);
  else if (field.type === "list") control = lines(path, field, id);
  else if (field.type === "rates") control = rates(path, id);
  else {
    const numeric = field.type === "int" || field.type === "float";
    control = textInput(path, {
      id, "data-path": field.path, inputmode: numeric ? "decimal" : null,
      placeholder: field.required ? "required" : `default: ${defaultText(field)}`,
    }, numeric ? number : undefined);
  }
  const reset = el("button", { type: "button", "data-reset": field.path,
    "aria-label": `Reset ${field.label} to default`,
    onclick: () => { unset(path); changed(); } }, "Reset to default");
  updates.push(() => { reset.hidden = field.required || get(path) === undefined; });
  if (field.path === "implementation.max_review_rounds") {
    updates.push(() => {
      const old = get(["implementation", "retry_budget"]);
      control.placeholder = typeof old === "number"
        ? `from retry_budget: ${old + 1}` : `default: ${defaultText(field)}`;
    });
  }
  const title = field.type === "rates" || field.type === "multi" ? "div" : "label";
  return el("div", { class: "field" },
    el(title, title === "label" ? { for: id } : { class: "title" }, field.label),
    el("div", { class: "row" }, control, reset),
    el("div", { class: "hint" }, `${field.help} Default: ${defaultText(field)}.`),
    slot(field.path, group));
}
