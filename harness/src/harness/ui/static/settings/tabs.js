// The two areas of the page.
import { $ } from "../shared/dom.js";

let currentTab = sessionStorage.getItem("tab") || "run";

export function showTab(tab = currentTab) {
  currentTab = tab;
  sessionStorage.setItem("tab", tab);
  const settings = tab === "settings";
  $("run-view").hidden = settings;
  for (const node of document.querySelectorAll(".layout, footer, #header-actions, #banner")) {
    node.hidden = !settings;
  }
  $("lock-note").hidden = !(settings && $("lock-note").dataset.on);
  for (const button of $("tabs").children) {
    if (button.dataset.tab === tab) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
}
