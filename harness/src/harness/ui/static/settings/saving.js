// Loading, reviewing and saving; read-only while a run is active.
import { build } from "./page.js";
import { loadPresets } from "./presets.js";
import { state } from "./state.js";
import { fail, refresh, validate } from "./status.js";
import { showTab } from "./tabs.js";
import {
  changes,
  editedDocuments,
  fileValue,
  fillDefaults,
  same,
  settingChanges,
} from "./values.js";
import { api } from "../shared/api.js";
import { dialog } from "../shared/dialog.js";
import { $, diffBlock, el } from "../shared/dom.js";

export async function load(keepEntries) {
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

// what would be written; the settings only when some were changed
const edits = () => ({
  changes: settingChanges() ? changes() : [],
  documents: editedDocuments(),
});

export async function review() {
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
export function lock(on) {
  state.saving = on;
  for (const node of document.querySelectorAll("header, #nav, footer")) node.inert = on;
  $("main").inert = on || Boolean(state.locked);
}

export function setLocked(holder) {
  if (holder === state.locked) return;
  state.locked = holder;
  const note = $("lock-note");
  note.textContent = holder
    ? "A run is active: settings, presets and the requirements are read-only until it has ended."
    : "";
  note.dataset.on = holder ? "yes" : "";
  showTab();
  $("header-actions").inert = Boolean(holder);
  $("main").inert = Boolean(holder) || state.saving;
  if (state.config) refresh();
}

export async function save() {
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
