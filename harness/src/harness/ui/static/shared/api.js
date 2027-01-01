// The server, reached with the token of this run of `harness ui`.

function token() {
  const match = /token=([^&]+)/.exec(location.hash);
  if (match) {
    sessionStorage.setItem("token", match[1]);
    history.replaceState(null, "", location.pathname);
  }
  return sessionStorage.getItem("token") || "";
}
const TOKEN = token();

export async function api(address, body) {
  const options = { headers: { "X-Harness-Token": TOKEN } };
  if (body !== undefined) {
    options.method = "POST";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(address, options);
  } catch {
    throw new Error("The server does not answer. Is `harness ui` still running?");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || `The server answered ${response.status}.`);
    Object.assign(error, { kind: data.kind, issues: data.issues });
    throw error;
  }
  return data;
}
