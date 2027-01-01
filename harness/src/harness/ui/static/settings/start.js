// Starting the settings page.
import { load, review, save } from "./saving.js";
import { state } from "./state.js";
import { discard } from "./status.js";
import { showTab } from "./tabs.js";
import { dirty } from "./values.js";
import { api } from "../shared/api.js";
import { $, el } from "../shared/dom.js";

export async function startSettings() {
  for (const button of $("tabs").children) {
    button.addEventListener("click", () => showTab(button.dataset.tab));
  }
  showTab();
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
