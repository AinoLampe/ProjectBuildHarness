// Starting the run page.
import { stopRun } from "./controls.js";
import { poll } from "./loop.js";
import { $ } from "../shared/dom.js";

export function startRunPage() {
  $("stop").addEventListener("click", stopRun);
  // browsers only ask for the permission after a click
  $("notify").addEventListener("click", async () => {
    await Notification.requestPermission();
    await poll();
  });
  poll();
}
