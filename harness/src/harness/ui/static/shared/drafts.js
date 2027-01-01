// What was typed and not sent, kept over a reload of the page.
import { el } from "./dom.js";

export function draft(key) {
  try {
    return JSON.parse(localStorage.getItem(key)) || {};
  } catch {
    return {};
  }
}

export const storeDraft = (key, value) => localStorage.setItem(key, JSON.stringify(value));
export const dropDraft = (key) => localStorage.removeItem(key);

// a text area that hands what is typed to `store`
export function draftArea(attributes, value, store) {
  const text = el("textarea", { ...attributes, oninput: () => store(text.value) });
  text.value = value || "";
  return text;
}
