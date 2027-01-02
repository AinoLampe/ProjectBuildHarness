// The one dialog of the page.
import { $, el } from "./dom.js";

export function dialog(title, body, actions) {
  $("dialog-title").textContent = title;
  $("dialog-body").replaceChildren(...body);
  const close = el("button", { type: "button", onclick: () => $("dialog").close() }, "Close");
  $("dialog-actions").replaceChildren(...actions, close);
  $("dialog").showModal();
}
