// Starting, resuming, rebuilding and stopping a run.
import { act } from "./loop.js";
import { duration, part, run } from "./state.js";
import { select } from "../settings/page.js";
import { showTab } from "../settings/tabs.js";
import { $, el } from "../shared/dom.js";

export function goToSettings(group) {
  return () => {
    showTab("settings");
    select(group);
  };
}

export function startRun(fromStage) {
  return act("/api/run/start", { from_stage: fromStage });
}

// also offered by the ending of a run
export function confirmRebuild(stage) {
  const what = run.data.rebuild[stage];
  if (confirm(`Rebuild from ${stage}? ${what} are moved to spec/.invalidated/ and made again.`)) {
    startRun(stage);
  }
}

export function stopRun() {
  if (confirm("Stop the run? Finished stages and tickets are kept; "
    + "the step that is running now is done again when you resume.")) {
    act("/api/run/stop", {});
  }
}

export function controls(data) {
  const started = data.progress.started;
  const elsewhere = !data.running && data.holder;
  const from = [data.running, data.stopping, started, data.missing, data.holder, run.error];
  part("run-controls", from, () => {
    const missing = data.missing.map((what) => el("button", {
      type: "button",
      onclick: goToSettings(what === "config" ? "models" : "requirements"),
    }, what === "config" ? "Set up the settings" : "Write the requirements"));
    return [
      run.error && el("p", { class: "error", role: "alert" }, run.error),
      elsewhere && el("p", { class: "notice" },
        `A run is active in another process: ${data.holder}.`),
      el("p", { id: "activity", role: "status" }),
      !data.running && data.missing.length > 0
        && el("div", { class: "row" }, el("span", {}, "Before a run can start:"), ...missing),
      !data.running && !elsewhere && data.missing.length === 0 && el("div", { class: "row" },
        el("button", { type: "button", class: "primary", id: "start", onclick: () => startRun(null) },
          started ? "Resume" : "Start"),
        started && el("label", { class: "row" }, "Rebuild from",
          el("select", { id: "rebuild-stage" }, ...Object.keys(data.rebuild)
            .map((stage) => el("option", { value: stage }, stage)))),
        started && el("button", { type: "button", onclick: () => confirmRebuild($("rebuild-stage").value) }, "Rebuild")),
    ];
  });
  const activity = data.running ? `${data.activity} (${duration(data.seconds)})` : "No run is active.";
  if ($("activity") && $("activity").textContent !== activity) $("activity").textContent = activity;
  $("stop").hidden = !data.running;
  $("stop").disabled = data.stopping || run.busy;
}
