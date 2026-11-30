// Settings page: server URL + API token, stored in chrome.storage.local
// and read by sidepanel.js. Also the ONLY place that requests the host
// permission the side panel's fetch() calls need.
//
// manifest.json declares "optional_host_permissions": ["http://*/*",
// "https://*/*"] -- that is the ceiling of what CAN be requested, not
// what gets granted. chrome.permissions.request() below only ever asks
// for the single origin the user actually typed (e.g.
// "http://192.168.1.50:8000/*"), and Chrome's permission prompt is
// scoped to exactly that origin. The broad manifest entries exist only
// because Chrome requires a requested pattern to match something
// already declared there; the actual grant stays narrow, matching the
// plan's "no blanket <all_urls>" rule.

const serverUrlInput = document.getElementById("server-url");
const apiTokenInput = document.getElementById("api-token");
const statusEl = document.getElementById("status");

function setStatus(message, kind) {
  statusEl.textContent = message;
  statusEl.className = kind || "";
}

function normalizeServerUrl(raw) {
  const trimmed = (raw || "").trim().replace(/\/+$/, "");
  let url;
  try {
    url = new URL(trimmed);
  } catch {
    throw new Error("Not a valid URL.");
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error("URL must start with http:// or https://");
  }
  if (url.pathname !== "/" && url.pathname !== "") {
    throw new Error("URL must not contain a path -- just scheme://host:port");
  }
  return { serverUrl: `${url.protocol}//${url.host}`, originPattern: `${url.protocol}//${url.host}/*` };
}

async function ensureHostPermission(originPattern) {
  // chrome.permissions.request() must run within the click handler's
  // transient-activation window to avoid a silent refusal -- an
  // `await chrome.permissions.contains(...)` before it (even just to
  // skip the prompt when already granted) risks consuming that window
  // first. request() itself already resolves true with no prompt when
  // the permission is already granted, so there is no need for a
  // separate contains() pre-check at all: call it directly, as the
  // very first thing this function does.
  return chrome.permissions.request({ origins: [originPattern] });
}

async function loadSaved() {
  const { serverUrl, apiToken } = await chrome.storage.local.get(["serverUrl", "apiToken"]);
  if (serverUrl) serverUrlInput.value = serverUrl;
  if (apiToken) apiTokenInput.value = apiToken;
}

async function save() {
  let normalized;
  try {
    normalized = normalizeServerUrl(serverUrlInput.value);
  } catch (err) {
    setStatus(err.message, "error");
    return;
  }
  const apiToken = apiTokenInput.value.trim();
  if (!apiToken) {
    setStatus("API token is required.", "error");
    return;
  }

  const granted = await ensureHostPermission(normalized.originPattern);
  if (!granted) {
    setStatus(
      "Permission for " + normalized.serverUrl + " was not granted -- " +
      "the panel cannot reach the server without it.", "error"
    );
    return;
  }

  await chrome.storage.local.set({ serverUrl: normalized.serverUrl, apiToken });
  setStatus("Saved.", "ok");
}

async function testConnection() {
  let normalized;
  try {
    normalized = normalizeServerUrl(serverUrlInput.value);
  } catch (err) {
    setStatus(err.message, "error");
    return;
  }
  const apiToken = apiTokenInput.value.trim();
  if (!apiToken) {
    setStatus("API token is required.", "error");
    return;
  }

  const granted = await ensureHostPermission(normalized.originPattern);
  if (!granted) {
    setStatus("Permission for " + normalized.serverUrl + " was not granted.", "error");
    return;
  }

  setStatus("Testing...", "");
  try {
    const res = await fetch(normalized.serverUrl + "/api/v1/health", {
      headers: { "Authorization": "Bearer " + apiToken },
    });
    if (res.ok) {
      setStatus("Connected -- " + normalized.serverUrl + " is reachable with this token.", "ok");
    } else if (res.status === 403) {
      setStatus("Reached the server, but the token was rejected (403).", "error");
    } else {
      setStatus("Reached the server, but got an unexpected status: " + res.status, "error");
    }
  } catch (err) {
    setStatus(
      "Could not reach " + normalized.serverUrl + ". Check the URL, that " +
      "the server is running, and that this computer is on the same " +
      "network. (" + err.message + ")", "error"
    );
  }
}

document.getElementById("save").addEventListener("click", save);
document.getElementById("test").addEventListener("click", testConnection);
loadSaved();
