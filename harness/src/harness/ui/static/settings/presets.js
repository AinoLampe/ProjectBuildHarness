// Presets: choosing, saving and deleting them.
import { build } from "./page.js";
import { lock } from "./saving.js";
import { state, updates } from "./state.js";
import { changed, fail, refresh, validate } from "./status.js";
import { changes, dirty, fillDefaults, key } from "./values.js";
import { api } from "../shared/api.js";
import { dialog } from "../shared/dialog.js";
import { $, el } from "../shared/dom.js";

export async function loadPresets() {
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
export function presetPicker(id) {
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

export function headerActions() {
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
