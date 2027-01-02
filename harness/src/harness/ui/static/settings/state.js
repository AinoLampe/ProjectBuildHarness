// What the settings page knows: the server's answers and the pending changes.

export const state = {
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
// functions that bring one part of the page up to date
export const updates = [];
// {path: "a.b", element, group} where an issue can be shown
export const slots = [];
// `controller` ends the window listeners of the page that is built over
export const built = { controller: new AbortController() };
