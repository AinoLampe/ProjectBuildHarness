// requirements.md and instructions.md.
import { state, updates } from "./state.js";
import { changed } from "./status.js";
import { el } from "../shared/dom.js";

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

export function documentBlock(document_, id) {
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
