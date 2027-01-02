// Telling the user that something waits for them.
import { $ } from "../shared/dom.js";
import { draft, storeDraft } from "../shared/drafts.js";

const TITLE = document.title;
const mayAsk = () => "Notification" in window && Notification.permission === "default";

// what waits for the user now; `id` is the same after a reload
function waiting(data) {
  const events = [];
  if (data.running && data.request) {
    const what = data.request.type === "interview" ? "An interview round" : "An approval";
    events.push({ id: data.request.id, mark: "(!)", text: `${what} is waiting for you.` });
  }
  for (const record of data.progress.state?.escalations || []) {
    events.push({
      id: `${record.ticket}:${record.timestamp}`, mark: "(!)",
      text: `A question about ${record.ticket || "the run"} is waiting for you.`,
    });
  }
  if (!data.running && data.result) {
    const headline = data.result.headline || data.result.kind;
    events.push({ id: data.result.id, mark: "(done)", text: `The run has ended. ${headline}` });
  }
  return events;
}

export function notify(data) {
  const events = waiting(data);
  const mark = events.some((e) => e.mark === "(!)") ? "(!)" : events[0]?.mark;
  const title = mark ? `${mark} ${TITLE}` : TITLE;
  if (document.title !== title) document.title = title;
  $("notify").hidden = !mayAsk();
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  // shared by the tabs, so each event is told once
  const key = `notified:${data.project}`;
  const told = new Set(draft(key).ids || []);
  const fresh = events.filter((e) => !told.has(e.id));
  if (!fresh.length) return;
  for (const event of fresh) told.add(event.id);
  storeDraft(key, { ids: [...told].slice(-100) });
  for (const event of fresh) new Notification(TITLE, { body: event.text, tag: event.id });
}
