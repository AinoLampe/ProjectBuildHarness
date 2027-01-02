// Asking the server once a second and drawing what it says.
import { request } from "./approval.js";
import { controls } from "./controls.js";
import { result } from "./ending.js";
import { questions } from "./escalations.js";
import { earlier } from "./history.js";
import { runLog } from "./log.js";
import { notify } from "./notify.js";
import { notes, progress } from "./progress.js";
import { redraw, run } from "./state.js";
import { setLocked } from "../settings/saving.js";
import { api } from "../shared/api.js";
import { $ } from "../shared/dom.js";

export async function act(address, body) {
  run.busy = true;
  run.error = "";
  try {
    await api(address, body);
  } catch (error) {
    run.error = error.message;
  }
  run.busy = false;
  await poll();
}

let polling = null;

export async function poll() {
  clearTimeout(polling);
  try {
    run.data = await api("/api/run");
    $("connection").hidden = true;
    $("run-view").classList.remove("stale");
  } catch (error) {
    $("connection").hidden = false;
    $("connection").textContent = `${error.message} What is shown may be out of date.`;
    $("run-view").classList.add("stale");
    $("stop").disabled = true;
    redraw("run-controls");
    polling = setTimeout(poll, 2000);
    return;
  }
  const data = run.data;
  setLocked(data.holder);
  controls(data);
  request(data);
  questions(data);
  result(data);
  earlier(data);
  runLog();
  progress(data);
  notes(data);
  notify(data);
  polling = setTimeout(poll, 1000);
}
