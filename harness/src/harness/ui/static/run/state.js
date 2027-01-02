// What the run page knows. It keeps no state of the run of its own.
import { $ } from "../shared/dom.js";

export const run = {
  data: null,
  shown: new Map(), // part of the page -> what it was drawn from
  busy: false,
  error: "",
  seen: undefined, // what the history was last filled for
};
// Draw a part only when what it shows has changed: typed text stays.
export function part(id, from, draw) {
  const key = JSON.stringify(from);
  if (run.shown.get(id) === key) return;
  run.shown.set(id, key);
  $(id).replaceChildren(...draw().filter(Boolean));
}

// draw the part again, whatever it was drawn from
export const redraw = (id) => run.shown.delete(id);

export const duration = (seconds) =>
  seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
export const dollars = (value) => `$${value.toFixed(2)}`;
