// What the run waits for: an approval, or an interview round.
import { interview } from "./interview.js";
import { act } from "./loop.js";
import { part, run } from "./state.js";
import { api } from "../shared/api.js";
import { diffBlock, el } from "../shared/dom.js";
import { draft, draftArea, dropDraft, storeDraft } from "../shared/drafts.js";

export const RESULTS = {
  requirements: "Normalised requirements",
  survey: "Project survey",
  concept: "Concept",
  guidelines: "Guidelines",
  tickets: "Tickets",
};

// the server renders the Markdown, without raw HTML
export function rendered(html) {
  const node = el("div", { class: "document" });
  node.innerHTML = html;
  return node;
}

export const readable = (documents) => documents.map((d) =>
  el("details", { "data-document": d.name }, el("summary", {}, d.name), rendered(d.html)));

function rejectionNote(request) {
  if (request.change_reason !== null) {
    return "Rejecting keeps the approved concept; the guidelines are adapted to it.";
  }
  if (request.last_attempt) {
    return `The ${request.stage} stage has run again already: rejecting this version ends the run.`;
  }
  const again = request.stage === "concept" ? " The interview starts again." : "";
  return `The ${request.stage} stage runs once more with your feedback; rejecting the next `
    + `version ends the run.${again}`;
}

function approval(request) {
  const key = `draft:${run.data.project}:approval:${request.stage}`;
  const kept = draft(key);
  const saved = kept.base === request.text ? kept : { base: request.text };
  const keep = (name, value) => {
    saved[name] = value;
    storeDraft(key, saved);
  };
  const card = el("div", { class: "card", id: "approval" });
  const work = el("div", { id: "work" });
  const choices = el("div", { class: "row" });
  const problem = el("p", { class: "error", role: "alert" }, "");
  const show = (...nodes) => work.replaceChildren(...nodes);
  const button = (label, onclick, primary) =>
    el("button", { type: "button", class: primary ? "primary" : "", onclick }, label);

  const send = async (fields) => {
    await act("/api/run/decision", { id: request.id, ...fields });
    if (run.error) problem.textContent = run.error;
    else dropDraft(key);
  };

  const start = () => {
    show();
    choices.replaceChildren(
      button("Approve", () => send({ decision: "approve" }), true),
      button("Edit", edit),
      button("Reject", reject));
  };

  function edit() {
    const text = draftArea({ rows: "24", "aria-label": "Changed text" },
      saved.text ?? request.text, (typed) => keep("text", typed));
    show(text);
    choices.replaceChildren(button("Review changes", () => review(text.value), true),
      button("Cancel", start));
    text.focus();
  }

  async function review(text) {
    let changes;
    try {
      changes = await api("/api/run/approval/diff", { id: request.id, text });
    } catch (error) {
      problem.textContent = error.message;
      return;
    }
    show(...(changes.diff ? diffBlock("Your changes", changes.diff)
      : [el("p", {}, "Nothing is changed: this approves the text as it is.")]));
    choices.replaceChildren(
      button("Approve this version",
        () => send({ decision: "edit", edited_artifact: text }), true),
      button("Back to editing", edit));
  }

  function reject() {
    const text = draftArea({ rows: "5", id: "feedback" }, saved.feedback,
      (typed) => keep("feedback", typed));
    show(el("p", { class: "hint" }, rejectionNote(request)),
      el("label", { for: "feedback" }, "What should be different?"), text);
    choices.replaceChildren(button("Send rejection", () => {
      if (!text.value.trim()) {
        problem.textContent = "A rejection needs feedback.";
        text.focus();
      } else send({ decision: "reject", feedback: text.value });
    }, true), button("Cancel", start));
    text.focus();
  }

  const body = el("div", {}, el("p", {}, "Loading …"));
  api("/api/run/approval", { id: request.id }).then((details) => {
    body.replaceChildren(...[
      details.diff_rejected && diffBlock("Changes to the version you rejected",
        details.diff_rejected),
      details.diff_approved && diffBlock("Changes to the approved concept",
        details.diff_approved),
      rendered(details.html),
      details.documents.length > 0 && el("div", {}, el("h3", {}, "Epics and tickets"),
        ...readable(details.documents)),
    ].flat().filter(Boolean));
  }, (error) => body.replaceChildren(el("p", { class: "error" }, error.message)));

  const title = RESULTS[request.stage] || request.stage;
  const changing = request.change_reason !== null;
  card.append(...[
    el("h2", {}, changing ? "A change to the approved concept" : `Approve: ${title}`),
    changing && el("p", { class: "notice" }, "This is not a second attempt after a rejection. "
      + "Implementing the guidelines needs a change to the concept you approved. Reason: "
      + request.change_reason),
    request.second_attempt && el("p", { class: "notice" },
      `A new version after your rejection. Your feedback was: ${request.feedback}`),
    request.replaced_edits.length > 0 && el("p", { class: "notice warning" },
      `An interrupted stage replaced files you had edited: ${request.replaced_edits.join(", ")}`),
    body, work, problem, choices,
  ].filter(Boolean));
  start();
  return card;
}

// the open request of the run: what it waits for from the user
export function request(data) {
  const open = data.running ? data.request : null;
  part("run-request", [open, data.request_error], () => {
    if (!open) return [];
    const why = data.request_error && el("p", { class: "error", role: "alert" },
      `That was not accepted: ${data.request_error}`);
    return [why, open.type === "interview" ? interview(open) : approval(open)];
  });
}
