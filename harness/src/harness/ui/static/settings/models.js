// Which model each stage uses.
import { mark, number, showValue, slot, textInput } from "./controls.js";
import { built, slots, state, updates } from "./state.js";
import { changed } from "./status.js";
import { backend, fillDefaults, get, key, set, unset } from "./values.js";
import { el } from "../shared/dom.js";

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
  window.addEventListener("scroll", place, { capture: true, passive: true, signal: built.controller.signal });
  window.addEventListener("resize", place, { signal: built.controller.signal });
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

export function modelsSection() {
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
