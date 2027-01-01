"use strict";
// The settings page. It holds the pending changes; every rule about what is
// valid lives in the server.

const $ = (id) => document.getElementById(id);
const key = (path) => JSON.stringify(path);
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const isObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

const state = {
  form: null,
  catalogue: null,
  config: null,
  pending: new Map(), // key(path) -> {path, value} or {path, unset: true}
  // a new project: the pending changes that are default models, not the user's
  defaulted: new Set(),
  touched: new Set(), // key(path) of what the user or a preset has set
  issues: [],
  conflict: false,
  message: "",
  group: "models",
  presets: [],
  brokenPresets: [],
  documents: [], // the text files as on disk
  texts: new Map(), // name -> edited text, while it differs from the file
  theirs: new Set(), // edited texts whose file changed on disk; the user decides
  saving: false,
  locked: null, // who is running, while settings are read-only
};
let updates = []; // functions that bring one part of the page up to date
let slots = []; // {path: "a.b", element, group} where an issue can be shown

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value !== false && value !== null && value !== undefined) {
      node.setAttribute(name, value === true ? "" : value);
    }
  }
  node.append(...children.filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

// ---- server ---------------------------------------------------------------

function token() {
  const match = /token=([^&]+)/.exec(location.hash);
  if (match) {
    sessionStorage.setItem("token", match[1]);
    history.replaceState(null, "", location.pathname);
  }
  return sessionStorage.getItem("token") || "";
}
const TOKEN = token();

async function api(address, body) {
  const options = { headers: { "X-Harness-Token": TOKEN } };
  if (body !== undefined) {
    options.method = "POST";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(address, options);
  } catch {
    throw new Error("The server does not answer. Is `harness ui` still running?");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || `The server answered ${response.status}.`);
    Object.assign(error, { kind: data.kind, issues: data.issues });
    throw error;
  }
  return data;
}

// ---- values ---------------------------------------------------------------

function applyTo(data, change) {
  let node = data;
  const trail = [];
  for (const name of change.path.slice(0, -1)) {
    if (!isObject(node[name])) {
      if (change.unset) return;
      node[name] = {};
    }
    trail.push([node, name]);
    node = node[name];
  }
  const last = change.path[change.path.length - 1];
  if (!change.unset) node[last] = structuredClone(change.value);
  else if (last in node) {
    delete node[last];
    while (trail.length && !Object.keys(node).length) {
      const [parent, name] = trail.pop();
      delete parent[name];
      node = parent;
    }
  }
}

function lookup(data, path) {
  let node = data;
  for (const name of path) {
    if (!isObject(node) || !Object.hasOwn(node, name)) return undefined;
    node = node[name];
  }
  return node;
}

function current(changes = state.pending.values()) {
  const data = structuredClone(state.config.values);
  for (const change of changes) applyTo(data, change);
  return data;
}

const get = (path) => lookup(current(), path);
const fileValue = (path) => lookup(state.config.values, path);

function forget(path) {
  // drop pending changes at, below and unsetting above `path`
  for (const [name, change] of state.pending) {
    const shorter = Math.min(change.path.length, path.length);
    const related = same(change.path.slice(0, shorter), path.slice(0, shorter));
    if (related && (change.path.length >= path.length || change.unset)) state.pending.delete(name);
  }
}

// The user has decided about `path`: no default replaces it.
function touch(path) {
  state.touched.add(key(path));
  state.defaulted.delete(key(path));
}

const touched = (path) => path.some((_, i) => state.touched.has(key(path.slice(0, i + 1))));

// The default models of a new project, for the way Claude is reached. They
// replace the earlier defaults, never what the user has set.
function fillDefaults() {
  for (const name of state.defaulted) state.pending.delete(name);
  state.defaulted.clear();
  if (state.config.exists) return;
  for (const [stage, route] of Object.entries(state.catalogue.defaults[backend()] || {})) {
    for (const [name, value] of Object.entries(route)) {
      const path = ["models", stage, name];
      // `provider` and `agent` follow from the backend: changes() adds them
      if (["provider", "agent"].includes(name) || touched(path)) continue;
      state.pending.set(key(path), { path, value });
      state.defaulted.add(key(path));
    }
  }
}

// how many changes are the user's own, and would be lost
const settingChanges = () => [...state.pending.keys()]
  .filter((name) => !state.defaulted.has(name)).length;

function set(path, value) {
  touch(path);
  forget(path);
  if (!same(value, fileValue(path))) state.pending.set(key(path), { path, value });
}

function unset(path) {
  touch(path);
  forget(path);
  if (fileValue(path) !== undefined) state.pending.set(key(path), { path, unset: true });
}

const backend = () => get(["runtime", "backend"]) || "api";

// What has to go with the pending changes, so that the stages fit the way
// Claude is reached: the user never edits `provider` or `agent`.
function changes() {
  const result = [...state.pending.values()];
  const data = current();
  const switched = state.pending.has(key(["runtime", "backend"]));
  for (const stage of state.form.stages) {
    const route = lookup(data, ["models", stage.id]);
    if (!isObject(route)) continue;
    const touched = result.some((c) => c.path[0] === "models" && c.path[1] === stage.id);
    if (!switched && !touched && state.config.exists) continue;
    const at = (name) => ["models", stage.id, name];
    if (stage.kind === "agent") {
      if (route.agent === undefined) result.push({ path: at("agent"), value: "claude-code" });
    } else if (backend() === "api") {
      if (route.provider !== "anthropic") {
        result.push({ path: at("provider"), value: "anthropic" });
      }
    } else if (![undefined, "claude-code"].includes(route.provider)) {
      result.push({ path: at("provider"), unset: true });
    }
  }
  return result;
}

const dirty = () => settingChanges() > 0 || state.texts.size > 0;

const editedDocuments = () => state.documents.filter((d) => state.texts.has(d.name))
  .map((d) => ({ name: d.name, text: state.texts.get(d.name), fingerprint: d.fingerprint }));

// Back to what is on disk, after asking.
function discard() {
  const count = settingChanges() + state.texts.size;
  const names = [...state.texts.keys()].map((name) => `${name}.md`).join(" and ");
  const what = `${count} unsaved change${count === 1 ? "" : "s"}`
    + (names ? `, including your text in ${names}` : "");
  if (!count || confirm(`Discard ${what}? This cannot be undone.`)) load(false);
}

// ---- validation and status -------------------------------------------------

let timer = null;
let sequence = 0;

function changed() {
  state.message = "";
  refresh();
  clearTimeout(timer);
  timer = setTimeout(validate, 250);
}

async function validate() {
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

function refresh() {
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

// ---- controls -------------------------------------------------------------

function showValue(input, value) {
  if (document.activeElement === input) return;
  input.value = value === undefined || value === null ? "" : String(value);
}

const number = (text) => (text.trim() !== "" && Number.isFinite(Number(text)) ? Number(text) : text);

function slot(path, group) {
  const element = el("div", { class: "error", "data-error": path });
  slots.push({ path, element, group });
  return element;
}

function mark(input, path) {
  input.classList.toggle("changed", state.pending.has(key(path)));
}

function defaultText(field) {
  if (field.default === null || field.default === undefined) return "not set";
  if (Array.isArray(field.default)) return field.default.join(", ") || "none";
  if (field.type === "rates") return "none";
  return String(field.default);
}

function textInput(path, attributes, parse = (text) => text) {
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

function fieldBlock(field, group) {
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

// ---- models ---------------------------------------------------------------

const catalogueModel = (id) => state.catalogue.models.find((m) => m.id === id);

// the names a model field offers: the short names only with the subscription
const modelChoices = () => [
  ...(backend() === "api" ? [] : state.catalogue.aliases.map((a) => ({ id: a, name: a }))),
  ...state.catalogue.models,
];

// A text field with its own list of models. Typing narrows the list to what
// contains the text; any other name can still be typed.
function modelInput(id, label, attributes) {
  const listId = `${id}-list`;
  const input = el("input", { type: "text", role: "combobox", autocomplete: "off",
    "aria-autocomplete": "list", "aria-expanded": "false", "aria-controls": listId, ...attributes });
  const list = el("ul", { id: listId, role: "listbox", class: "models",
    "aria-label": label, hidden: true });
  let options = [];
  let active = -1;

  const close = () => {
    list.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    active = -1;
  };
  // fixed to the window: the table around it scrolls sideways
  const place = () => {
    if (list.hidden) return;
    const at = input.getBoundingClientRect();
    const below = window.innerHeight - at.bottom;
    const up = below < 200 && at.top > below;
    list.style.left = `${at.left}px`;
    list.style.minWidth = `${at.width}px`;
    list.style.top = up ? "auto" : `${at.bottom}px`;
    list.style.bottom = up ? `${window.innerHeight - at.top}px` : "auto";
    list.style.maxHeight = `${Math.max(100, Math.min(240, (up ? at.top : below) - 8))}px`;
  };
  const highlight = (index) => {
    active = index;
    options.forEach((option, i) => option.setAttribute("aria-selected", String(i === index)));
    if (index < 0) input.removeAttribute("aria-activedescendant");
    else {
      input.setAttribute("aria-activedescendant", options[index].id);
      options[index].scrollIntoView({ block: "nearest" });
    }
  };
  const choose = (value) => {
    input.value = value;
    input.dispatchEvent(new Event("input"));
    close();
  };
  const open = (typed) => {
    const wanted = typed.toLowerCase();
    options = modelChoices()
      .filter((m) => m.id.toLowerCase().includes(wanted) || m.name.toLowerCase().includes(wanted))
      .map((m, i) => el("li", { id: `${listId}-${i}`, role: "option", "data-value": m.id,
        onclick: () => choose(m.id) },
      el("span", {}, m.id), m.name !== m.id && " ",
      m.name !== m.id && el("span", { class: "hint" }, m.name)));
    list.replaceChildren(...options);
    if (!options.length) return close();
    list.hidden = false;
    input.setAttribute("aria-expanded", "true");
    highlight(-1);
    place();
  };
  input.addEventListener("input", () => open(input.value));
  // opening shows every model, also when the field has a value
  input.addEventListener("click", () => { if (list.hidden) open(""); });
  input.addEventListener("blur", close);
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (list.hidden) return open("");
      const step = event.key === "ArrowDown" ? 1 : -1;
      highlight(active < 0 && step < 0 ? options.length - 1
        : (active + step + options.length) % options.length);
    } else if (event.key === "Enter" && !list.hidden && active >= 0) {
      event.preventDefault();
      choose(options[active].dataset.value);
    } else if (event.key === "Escape" && !list.hidden) {
      event.preventDefault();
      close();
    }
  });
  // the field keeps the focus while the list is used with the mouse
  list.addEventListener("mousedown", (event) => event.preventDefault());
  window.addEventListener("scroll", place, { capture: true, passive: true, signal: built.signal });
  window.addEventListener("resize", place, { signal: built.signal });
  return { input, box: el("div", { class: "combo" }, input, list) };
}

// what a name stands for, when it is not the full name of a listed model
// `text`: the model is used by the API itself, which takes no short names
function modelNote(input, name, text = true) {
  const note = el("div", { class: "hint model-note", id: `${input.id}-note` });
  input.setAttribute("aria-describedby", note.id);
  let shown = null;
  return { note, update: () => {
    const value = name() || "";
    const api = text && backend() === "api";
    if (shown === key([value, api])) return;
    shown = key([value, api]);
    const alias = state.catalogue.aliases.includes(value);
    if (alias && !api) {
      note.replaceChildren(`Claude Code uses its current model of the ${value} family.`);
    } else if (alias) {
      const full = state.catalogue.newest[value];
      note.replaceChildren("With an API key a full name is needed. ",
        el("button", { type: "button", onclick: () => {
          input.value = full;
          input.dispatchEvent(new Event("input"));
          input.dispatchEvent(new Event("blur"));
        } }, `Use ${full}`));
    } else if (value && !catalogueModel(value)) {
      note.replaceChildren("The harness does not know this model.");
    } else note.replaceChildren();
  } };
}

function stageRow(stage) {
  const at = (name) => ["models", stage.id, name];
  const fallback = state.form.stages.find((s) => s.id === stage.fallback);
  const { input: model, box } = modelInput(`model-${stage.id}`, `Models for ${stage.label}`, {
    id: `model-${stage.id}`, "data-path": `models.${stage.id}.model`,
    "aria-label": `${stage.label}: model`,
    placeholder: fallback ? `as ${fallback.label}` : "required" });
  const { note, update: updateNote } = modelNote(model, () => get(at("model")),
    stage.kind === "text");
  updates.push(updateNote);
  model.addEventListener("input", () => {
    if (model.value !== "") set(at("model"), model.value);
    else if (fallback) unset(["models", stage.id]); // the whole stage falls back
    else unset(at("model"));
    changed();
  });
  const price = el("div", { class: "hint" });
  const priceFields = el("div", { class: "row" });
  for (const [name, label] of [["input_per_mtok_usd", "input"], ["output_per_mtok_usd", "output"]]) {
    const input = el("input", { type: "text", inputmode: "decimal", size: 8,
      "data-rate-of": `${stage.id}.${label}`,
      "aria-label": `${stage.label}: ${label} price per million tokens`,
      placeholder: `${label} USD` });
    input.addEventListener("input", () => {
      const rateTable = structuredClone(get(["budget", "model_rates"]) || {});
      const rate = rateTable[model.value] || {};
      if (input.value === "") delete rate[name];
      else rate[name] = number(input.value);
      if (Object.keys(rate).length) rateTable[model.value] = rate;
      else delete rateTable[model.value];
      if (Object.keys(rateTable).length) set(["budget", "model_rates"], rateTable);
      else unset(["budget", "model_rates"]);
      changed();
    });
    updates.push(() => showValue(input, get(["budget", "model_rates", model.value, name])));
    priceFields.append(input);
  }
  const priceError = slot("", "models");
  const priceSlot = slots[slots.length - 1];

  const effort = el("select", { "data-path": `models.${stage.id}.effort`,
    "aria-label": `${stage.label}: effort` });
  effort.addEventListener("change", () => {
    if (effort.value === "") unset(at("effort"));
    else set(at("effort"), effort.value);
    changed();
  });
  const maxTokens = stage.kind === "text"
    ? textInput(at("max_tokens"), { inputmode: "numeric", "data-path": `models.${stage.id}.max_tokens`,
      "aria-label": `${stage.label}: max output` }, number)
    : null;

  updates.push(() => {
    showValue(model, get(at("model")));
    mark(model, at("model"));
    const id = get(at("model"));
    const known = catalogueModel(id);
    const all = state.form.fields.find((f) => f.path === "models.*.effort").choices;
    const levels = known ? known.effort_levels : all;
    const value = get(at("effort")) ?? "";
    const options = [["", "default"], ...levels.map((l) => [l, l])];
    if (value && !levels.includes(value)) options.push([value, `${value} (not supported)`]);
    if (effort.dataset.options !== key(options)) {
      effort.replaceChildren(...options.map(([v, text]) => el("option", { value: v }, text)));
      effort.dataset.options = key(options);
    }
    effort.value = value;
    mark(effort, at("effort"));
    const inactive = Boolean(fallback) && !id;
    effort.disabled = inactive;
    if (maxTokens) {
      maxTokens.disabled = inactive;
      maxTokens.placeholder = inactive ? "" : "no limit";
    }
    const api = backend() === "api";
    price.textContent = api && known
      ? `$${known.input_per_mtok_usd} / $${known.output_per_mtok_usd} per million tokens` : "";
    priceFields.hidden = !(api && stage.kind === "text" && id && !known);
    priceSlot.path = priceFields.hidden ? "-" : `budget.model_rates.${id}`;
    priceError.dataset.error = priceSlot.path;
  });

  return el("tr", {},
    el("th", { scope: "row" }, stage.label, el("div", { class: "hint" }, stage.help)),
    el("td", {}, box, note, price, priceFields, priceError, slot(`models.${stage.id}.model`, "models"),
      slot(`models.${stage.id}`, "models")),
    el("td", {}, effort, slot(`models.${stage.id}.effort`, "models")),
    el("td", { class: "narrow" }, maxTokens || "–",
      slot(`models.${stage.id}.max_tokens`, "models")));
}

function modelsSection() {
  const backendBox = el("fieldset", {}, el("legend", {}, "How Claude is reached"));
  for (const [value, text] of [["claude_subscription", "Claude subscription"], ["api", "API key"]]) {
    const radio = el("input", { type: "radio", name: "backend", value,
      "data-path": "runtime.backend",
      onchange: () => { set(["runtime", "backend"], value); fillDefaults(); changed(); } });
    updates.push(() => { radio.checked = backend() === value; });
    backendBox.append(el("label", {}, radio, ` ${text} `));
  }
  backendBox.append(el("div", { class: "hint" },
    "Keys and logins are never entered here; set them up in your environment."),
    slot("runtime.backend", "models"));

  const { input: forAll, box: forAllBox } = modelInput("all-model", "Models for all stages",
    { id: "all-model" });
  const { note: forAllNote, update: updateForAll } = modelNote(forAll, () => forAll.value);
  forAll.addEventListener("input", updateForAll);
  updates.push(updateForAll);
  const apply = el("button", { type: "button", id: "all-apply", onclick: () => {
    if (!forAll.value) return;
    for (const stage of state.form.stages) {
      if (!stage.fallback || get(["models", stage.id, "model"])) {
        set(["models", stage.id, "model"], forAll.value);
      }
    }
    changed();
  } }, "Set");

  return [
    backendBox,
    el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, ...["Stage", "Model", "Effort", "Max output"]
        .map((t) => el("th", { scope: "col" }, t)))),
      el("tbody", {}, ...state.form.stages.map(stageRow)))),
    el("div", { class: "row" }, el("label", { for: "all-model" }, "Set all stages to"),
      forAllBox, apply),
    forAllNote,
    slot("models", "models"),
  ];
}

// ---- presets ---------------------------------------------------------------

async function loadPresets() {
  try {
    const result = await api("/api/presets");
    state.presets = result.presets;
    state.brokenPresets = result.broken;
  } catch (error) {
    state.message = error.message;
  }
}

// no preset name has a control character, so this is none of them
const NO_PRESET = "\u001f";
const NO_PRESET_HELP = "Sets the balanced default models for the way you reach Claude. "
  + "The budget and all other settings stay as they are.";

// A preset menu with its Apply button; the choice only fills the form.
function presetPicker(id) {
  const menu = el("select", { id, "aria-label": "Preset" });
  menu.append(el("option", { value: "" }, "Choose a preset …"),
    el("option", { value: NO_PRESET }, "No preset (balanced defaults)"));
  for (const [label, builtin] of [["Built-in", true], ["Your own", false]]) {
    const presets = state.presets.filter((p) => p.builtin === builtin);
    if (presets.length) {
      menu.append(el("optgroup", { label },
        ...presets.map((p) => el("option", { value: p.name }, p.name))));
    }
  }
  const description = el("span", { class: "hint", id: `${id}-description` });
  const apply = el("button", { type: "button", id: `${id}-apply`, disabled: true,
    onclick: () => applyPreset(menu.value) }, "Apply");
  menu.addEventListener("change", () => {
    const preset = state.presets.find((p) => p.name === menu.value);
    if (menu.value === NO_PRESET) description.textContent = NO_PRESET_HELP;
    else description.textContent = preset ? preset.description : "";
    refresh();
  });
  updates.push(() => { apply.disabled = !menu.value || Boolean(state.config.yaml_error); });
  return { menu, apply, description };
}

async function applyPreset(name) {
  const none = name === NO_PRESET;
  if (state.config.exists && dirty() &&
      !confirm("Apply the preset? It replaces your unsaved changes in the settings it contains.")) {
    return;
  }
  lock(true);
  try {
    const result = await api("/api/presets/apply",
      { name: none ? null : name, changes: [...state.pending.values()] });
    takePreset(new Map(result.changes.map((c) => [key(c.path), c])), result.sections, none);
  } catch (error) {
    fail(error);
    return;
  } finally {
    lock(false);
  }
  const said = state.message;
  changed();
  if (none) {
    state.message = said;
    refresh();
  }
}

// The pending changes after a preset. In a new project, "No preset" brings the
// defaults back; the models of a preset are a choice and stay.
function takePreset(pending, sections, none) {
  state.pending = pending;
  if (none) {
    state.touched = new Set([...state.touched].filter((name) => JSON.parse(name)[0] !== "models"));
    if (!state.config.exists) {
      for (const [name, change] of state.pending) {
        if (change.path[0] === "models") state.pending.delete(name);
      }
    }
    state.defaulted.clear();
  } else if (sections.includes("models")) {
    state.defaulted.clear();
    state.touched.add(key(["models"]));
  }
  fillDefaults();
  if (none) {
    state.message = state.config.exists
      ? "The models are the balanced defaults. The budget and other settings are unchanged."
      : "";
  }
}

function headerActions() {
  const { menu, apply, description } = presetPicker("preset");
  const remove = el("button", { type: "button", id: "preset-delete", onclick: async () => {
    if (!confirm(`Delete your preset “${menu.value}”?`)) return;
    try {
      await api("/api/presets/delete", { name: menu.value });
    } catch (error) {
      fail(error);
      return;
    }
    await reloadPresets("Preset deleted.");
  } }, "Delete preset");
  updates.push(() => {
    const preset = state.presets.find((p) => p.name === menu.value);
    remove.hidden = !preset || preset.builtin;
  });
  const save = el("button", { type: "button", id: "preset-save", onclick: savePresetDialog },
    "Save as preset");
  updates.push(() => { save.disabled = Boolean(state.config.yaml_error); });
  $("header-actions").replaceChildren(menu, " ", apply, " ", remove, " ", save, " ", description);
}

async function reloadPresets(message) {
  await loadPresets();
  state.message = message;
  build();
  await validate();
  state.message = message;
  refresh();
}

function savePresetDialog() {
  const name = el("input", { type: "text", id: "preset-name", maxlength: 80 });
  const about = el("input", { type: "text", id: "preset-about", size: 50 });
  const problem = el("div", { class: "error", role: "alert" });
  const submit = el("button", { type: "button", class: "primary", onclick: async () => {
    const body = { name: name.value, description: about.value, changes: changes() };
    try {
      try {
        await api("/api/presets/save", body);
      } catch (error) {
        if (error.kind !== "exists" ||
            !confirm(`You already have a preset “${name.value.trim()}”. Overwrite it?`)) {
          throw error;
        }
        await api("/api/presets/save", { ...body, overwrite: true });
      }
    } catch (error) {
      problem.textContent = error.message;
      return;
    }
    $("dialog").close();
    await reloadPresets("Preset saved.");
  } }, "Save preset");
  dialog("Save as preset", [
    el("p", {}, "The preset holds the settings shown now. Project details are not included."),
    el("div", { class: "field" }, el("label", { for: "preset-name" }, "Name"), name),
    el("div", { class: "field" }, el("label", { for: "preset-about" }, "Description"), about),
    problem,
  ], [submit]);
}

// ---- first-time setup -------------------------------------------------------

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

// ---- requirements and instructions -----------------------------------------

const DOCUMENTS = {
  requirements: ["Requirements (requirements.md)",
    "What should be built, in your own words. The harness starts from this text."],
  instructions: ["Instructions (instructions.md)",
    "Optional. Guides only the structuring of the requirements and the concept interview. " +
    "Coding and escalation rules belong in the guidelines (edit them at the guidelines " +
    "approval); rules for the implementer can also go in a CLAUDE.md in the project folder, " +
    "which the reviewer does not load (commit it for parallel sessions). Changing only this does not start a new increment " +
    "or generate approved stages again."],
};

function documentBlock(document_, id) {
  const [label, help] = DOCUMENTS[document_.name];
  const name = document_.name;
  const stored = () => state.documents.find((d) => d.name === name);
  const area = el("textarea", { id, rows: 14, "data-document": name,
    disabled: Boolean(document_.error) });
  area.addEventListener("input", () => {
    if (area.value === stored().text) state.texts.delete(name);
    else state.texts.set(name, area.value);
    changed();
  });
  const empty = el("div", { class: "hint", "data-empty": name });
  updates.push(() => {
    const text = state.texts.get(name) ?? stored().text;
    if (document.activeElement !== area) area.value = text;
    area.classList.toggle("changed", state.texts.has(name));
    empty.textContent = name === "requirements" && !text.trim()
      ? "requirements.md is empty. `harness run` needs your requirements." : "";
  });
  const choose = (mine) => () => {
    state.theirs.delete(name);
    if (!mine) {
      state.texts.delete(name);
      area.value = stored().text;
    }
    changed();
  };
  const onDisk = el("pre", { class: "disk" });
  const decide = el("div", { class: "notice", "data-theirs": name },
    el("p", {}, "This file changed on disk while you edited it. Which text do you want?"),
    el("details", {}, el("summary", {}, "Show the file on disk"), onDisk),
    el("button", { type: "button", onclick: choose(true) }, "Keep my text"), " ",
    el("button", { type: "button", onclick: choose(false) }, "Use the file on disk"));
  updates.push(() => {
    decide.hidden = !state.theirs.has(name);
    onDisk.textContent = stored().text;
  });
  return el("div", { class: "field" }, el("label", { for: id }, label), decide, area,
    el("div", { class: "hint" }, help), empty,
    el("div", { class: "error" }, document_.error || ""));
}

// ---- page -----------------------------------------------------------------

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

function select(group) {
  state.group = group;
  for (const node of $("main").children) {
    if (node.dataset.group) node.hidden = node.dataset.group !== group;
  }
  for (const button of $("nav").children) {
    if (button.dataset.group === group) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
}

// ends the window listeners of the page that is built over
let built = new AbortController();

function build() {
  built.abort();
  built = new AbortController();
  updates = [];
  slots = [];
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

async function load(keepEntries) {
  const before = new Map(state.documents.map((d) => [d.name, d.fingerprint]));
  try {
    state.config = await api("/api/config");
    const result = await api("/api/documents");
    state.documents = result.documents;
  } catch (error) {
    $("banner").replaceChildren(el("div", {}, error.message));
    return;
  }
  if (!keepEntries) {
    state.defaulted.clear();
    state.touched.clear();
    state.pending.clear();
    state.texts.clear();
    state.theirs.clear();
  }
  for (const [name, change] of state.pending) {
    const there = fileValue(change.path);
    if (change.unset ? there === undefined : same(change.value, there)) state.pending.delete(name);
  }
  for (const { name, text, fingerprint } of state.documents) {
    if (state.texts.get(name) === text) state.texts.delete(name);
    if (!state.texts.has(name)) state.theirs.delete(name);
    else if (before.get(name) !== fingerprint) state.theirs.add(name);
  }
  fillDefaults();
  state.conflict = false;
  state.message = "";
  state.issues = state.config.issues;
  setLocked(state.config.locked);
  await loadPresets();
  build();
  await validate();
}

// ---- dialog, review, save -------------------------------------------------

function dialog(title, body, actions) {
  $("dialog-title").textContent = title;
  $("dialog-body").replaceChildren(...body);
  const close = el("button", { type: "button", onclick: () => $("dialog").close() }, "Close");
  $("dialog-actions").replaceChildren(...actions, close);
  $("dialog").showModal();
}

const fail = (error) => {
  if (error.kind === "conflict") state.conflict = true;
  else state.message = error.message;
  if (error.issues) state.issues = error.issues;
  refresh();
};

// what would be written; the settings only when some were changed
const edits = () => ({
  changes: settingChanges() ? changes() : [],
  documents: editedDocuments(),
});

function diffBlock(title, text) {
  const lines = text.split("\n").map((line) => {
    const kind = /^\+(?!\+\+)/.test(line) ? "add" : /^-(?!--)/.test(line) ? "del" : "";
    return el("span", { class: kind }, `${line}\n`);
  });
  return [el("h3", {}, title), el("pre", { class: "diff" }, ...lines)];
}

async function review() {
  try {
    const result = await api("/api/preview", edits());
    const blocks = result.diff ? diffBlock("harness.config.yaml", result.diff) : [];
    for (const { name, diff } of result.documents) blocks.push(...diffBlock(`${name}.md`, diff));
    dialog("Changes", blocks.length ? blocks : [el("p", {}, "Nothing would change.")], []);
  } catch (error) {
    fail(error);
  }
}

const NEW_INCREMENT = "You changed the requirements. The next `harness run` starts a new " +
  "increment: the current spec and progress are archived. Open escalations stop that run " +
  "until you resolve them. Save?";

// Nothing can be changed while a save is on its way or while a run is active.
function lock(on) {
  state.saving = on;
  for (const node of document.querySelectorAll("header, #nav, footer")) node.inert = on;
  $("main").inert = on || Boolean(state.locked);
}

function setLocked(holder) {
  if (holder === state.locked) return;
  state.locked = holder;
  const note = $("lock-note");
  note.textContent = holder
    ? "A run is active: settings, presets and the requirements are read-only until it has ended."
    : "";
  note.dataset.on = holder ? "yes" : "";
  showTab(currentTab);
  $("header-actions").inert = Boolean(holder);
  $("main").inert = Boolean(holder) || state.saving;
  if (state.config) refresh();
}

async function save() {
  lock(true);
  refresh();
  try {
    await write();
  } finally {
    lock(false);
    refresh();
  }
}

async function write() {
  const body = { ...edits(), fingerprint: state.config.fingerprint };
  try {
    // asked every time: a run may have started an increment since the page loaded
    if (state.texts.has("requirements")) {
      const result = await api("/api/preview", edits());
      if (result.new_increment && !confirm(NEW_INCREMENT)) return;
    }
    await api("/api/save", body);
  } catch (error) {
    if (error.kind === "partial") await load(true);
    fail(error);
    return;
  }
  await load(false);
  state.message = "Saved.";
  refresh();
}

// ---- the two areas -------------------------------------------------------

let currentTab = sessionStorage.getItem("tab") || "run";

function showTab(tab) {
  currentTab = tab;
  sessionStorage.setItem("tab", tab);
  const settings = tab === "settings";
  $("run-view").hidden = settings;
  for (const node of document.querySelectorAll(".layout, footer, #header-actions, #banner")) {
    node.hidden = !settings;
  }
  $("lock-note").hidden = !(settings && $("lock-note").dataset.on);
  for (const button of $("tabs").children) {
    if (button.dataset.tab === tab) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
}

async function start() {
  for (const button of $("tabs").children) {
    button.addEventListener("click", () => showTab(button.dataset.tab));
  }
  showTab(currentTab);
  try {
    [state.form, state.catalogue] = await Promise.all([api("/api/form"), api("/api/models")]);
  } catch (error) {
    $("main").replaceChildren();
    $("banner").replaceChildren(el("div", {}, error.message));
    return;
  }
  $("discard").addEventListener("click", discard);
  $("review").addEventListener("click", review);
  $("save").addEventListener("click", save);
  $("copy").addEventListener("click", () =>
    navigator.clipboard.writeText($("run-command").textContent));
  window.addEventListener("beforeunload", (event) => {
    if (dirty()) event.preventDefault();
  });
  await load(false);
}

start();
