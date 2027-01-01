// The pending changes, and the values they lead to.
import { state } from "./state.js";

export const key = (path) => JSON.stringify(path);
export const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const isObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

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

export function lookup(data, path) {
  let node = data;
  for (const name of path) {
    if (!isObject(node) || !Object.hasOwn(node, name)) return undefined;
    node = node[name];
  }
  return node;
}

export function current(changes = state.pending.values()) {
  const data = structuredClone(state.config.values);
  for (const change of changes) applyTo(data, change);
  return data;
}

export const get = (path) => lookup(current(), path);
export const fileValue = (path) => lookup(state.config.values, path);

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
export function fillDefaults() {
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
export const settingChanges = () => [...state.pending.keys()]
  .filter((name) => !state.defaulted.has(name)).length;

export function set(path, value) {
  touch(path);
  forget(path);
  if (!same(value, fileValue(path))) state.pending.set(key(path), { path, value });
}

export function unset(path) {
  touch(path);
  forget(path);
  if (fileValue(path) !== undefined) state.pending.set(key(path), { path, unset: true });
}

export const backend = () => get(["runtime", "backend"]) || "api";

// What has to go with the pending changes, so that the stages fit the way
// Claude is reached: the user never edits `provider` or `agent`.
export function changes() {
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

export const dirty = () => settingChanges() > 0 || state.texts.size > 0;

export const editedDocuments = () => state.documents.filter((d) => state.texts.has(d.name))
  .map((d) => ({ name: d.name, text: state.texts.get(d.name), fingerprint: d.fingerprint }));
