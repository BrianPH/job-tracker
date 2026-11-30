// Real panel (E2 MVP): lookup, save ("Opslaan"), generate, poll, review
// link, download links, handoff state. Reuses capture.js (unchanged
// since the E1 spike) for the active tab's url/title/html/text/selection.
//
// State kept in memory only -- re-derived from scratch every time the
// panel opens (init() runs on load), since activeTab only covers the tab
// that was active at the moment the toolbar icon was clicked, and the
// panel itself has no way to know in advance which tab that will be.

const VIEWS = [
  "not-connected", "loading", "capture-error", "not-tracked", "tracked",
  "generating", "draft", "handoff", "gen-error", "done", "network-error",
];

let pollTimer = null;
let session = { config: null, captured: null, jobId: null };

function showView(name) {
  for (const v of VIEWS) {
    document.getElementById(`view-${v}`).hidden = v !== name;
  }
}

function stopPolling() {
  if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function openOptionsPage() {
  chrome.runtime.openOptionsPage();
}

function openInJobTracker(jobId) {
  chrome.tabs.create({ url: `${session.config.serverUrl}/ingest?job_id=${encodeURIComponent(jobId)}` });
}

// --- server API ------------------------------------------------------- //

async function apiFetch(path, options = {}) {
  const res = await fetch(`${session.config.serverUrl}${path}`, {
    ...options,
    headers: {
      "Authorization": `Bearer ${session.config.apiToken}`,
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
  });
  if (!res.ok) {
    let detail = "";
    try {
      detail = (await res.json()).detail || "";
    } catch {
      // body wasn't JSON (or was empty) -- fall through with no detail
    }
    throw new Error(detail || `${res.status} ${res.statusText}`);
  }
  return res.json();
}

async function lookup(url) {
  return apiFetch("/api/v1/jobs/lookup", {
    method: "POST",
    body: JSON.stringify({ url }),
  });
}

async function ingest(captured) {
  return apiFetch("/api/v1/ingest", {
    method: "POST",
    body: JSON.stringify({
      url: captured.url, title: captured.title,
      html: captured.html, text: captured.text, selection: captured.selection,
    }),
  });
}

async function startGenerate(jobId) {
  return apiFetch(`/api/v1/jobs/${encodeURIComponent(jobId)}/generate`, { method: "POST" });
}

async function fetchGeneration(jobId) {
  return apiFetch(`/api/v1/jobs/${encodeURIComponent(jobId)}/generation`);
}

// --- capture ------------------------------------------------------------ //

async function captureActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id) {
    throw new Error("No active tab found.");
  }
  let injectionResults;
  try {
    injectionResults = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      files: ["capture.js"],
    });
  } catch (err) {
    throw new Error(
      "Could not read this tab. If you switched tabs after opening the " +
      "panel, click the toolbar icon again on this tab, then try again. " +
      "(" + err.message + ")"
    );
  }
  const captured = injectionResults?.[0]?.result;
  if (!captured) {
    throw new Error("Capture returned nothing -- this page may block content scripts.");
  }
  return captured;
}

// --- rendering per generation state ------------------------------------- //

function renderGeneration(gen) {
  stopPolling();
  switch (gen.state) {
    case "not_started":
      renderTracked();
      break;
    case "running":
      showView("generating");
      pollTimer = setInterval(pollGeneration, 3000);
      break;
    case "draft":
      showView("draft");
      document.getElementById("open-review").onclick = () => {
        chrome.tabs.create({ url: `${session.config.serverUrl}${gen.review_url}` });
      };
      break;
    case "handoff":
      document.getElementById("handoff-reason").textContent =
        gen.error || "Generation needs a human step (e.g. API credit exhausted).";
      showView("handoff");
      document.getElementById("open-in-tracker-2").onclick = () => openInJobTracker(session.jobId);
      break;
    case "error":
      document.getElementById("gen-error-message").textContent =
        gen.error || "Generation failed for an unknown reason.";
      showView("gen-error");
      document.getElementById("open-in-tracker-3").onclick = () => openInJobTracker(session.jobId);
      break;
    case "done": {
      document.getElementById("done-lang").textContent = (gen.lang || "").toUpperCase();
      showView("done");
      const [cv, letter] = gen.files || [];
      document.getElementById("download-cv").onclick = () => {
        if (cv) chrome.tabs.create({ url: `${session.config.serverUrl}${cv}` });
      };
      document.getElementById("download-letter").onclick = () => {
        if (letter) chrome.tabs.create({ url: `${session.config.serverUrl}${letter}` });
      };
      document.getElementById("open-in-tracker-4").onclick = () => openInJobTracker(session.jobId);
      break;
    }
    default:
      document.getElementById("gen-error-message").textContent =
        `Unrecognized generation state: ${gen.state}`;
      showView("gen-error");
      document.getElementById("open-in-tracker-3").onclick = () => openInJobTracker(session.jobId);
  }
}

async function pollGeneration() {
  try {
    const gen = await fetchGeneration(session.jobId);
    if (gen.state !== "running") {
      renderGeneration(gen);
    }
  } catch {
    // Transient network blip -- keep polling rather than surfacing every
    // single failed tick as an error.
  }
}

function renderTracked() {
  const job = session.job;
  document.getElementById("tr-title").textContent = job.title || "(no title)";
  document.getElementById("tr-company").textContent = job.company || "";
  document.getElementById("tr-status").textContent = job.status || "New";
  document.getElementById("tr-score").textContent =
    job.score === null || job.score === undefined ? "–" : job.score;
  showView("tracked");
  document.getElementById("generate").onclick = () => runGenerate(session.jobId);
  document.getElementById("open-in-tracker-1").onclick = () => openInJobTracker(session.jobId);
}

async function runGenerate(jobId) {
  showView("generating");
  try {
    await startGenerate(jobId);
  } catch (err) {
    showNetworkError(err);
    return;
  }
  pollTimer = setInterval(pollGeneration, 3000);
}

// --- not-tracked (save) flow --------------------------------------------- //

function renderNotTracked() {
  document.getElementById("nt-title").textContent = session.captured.title || "(no title)";
  document.getElementById("nt-url").textContent = session.captured.url;
  showView("not-tracked");
  document.getElementById("save-only").onclick = () => save(false);
  document.getElementById("save-and-generate").onclick = () => save(true);
}

async function save(andGenerate) {
  showView("loading");
  let job;
  try {
    job = await ingest(session.captured);
  } catch (err) {
    showNetworkError(err);
    return;
  }
  session.jobId = job.job_id;
  session.job = { ...job, score: null };
  if (andGenerate) {
    await runGenerate(session.jobId);
  } else {
    try {
      renderGeneration(await fetchGeneration(session.jobId));
    } catch (err) {
      showNetworkError(err);
    }
  }
}

// --- errors --------------------------------------------------------------- //

function showNetworkError(err) {
  stopPolling();
  document.getElementById("network-error-message").textContent =
    "Could not reach Job Tracker: " + err.message;
  showView("network-error");
}

// --- init ------------------------------------------------------------------ //

async function init() {
  stopPolling();
  const { serverUrl, apiToken } = await chrome.storage.local.get(["serverUrl", "apiToken"]);
  if (!serverUrl || !apiToken) {
    showView("not-connected");
    return;
  }
  session.config = { serverUrl, apiToken };

  showView("loading");
  try {
    session.captured = await captureActiveTab();
  } catch (err) {
    document.getElementById("capture-error-message").textContent = err.message;
    showView("capture-error");
    return;
  }

  try {
    const found = await lookup(session.captured.url);
    if (found.found) {
      session.jobId = found.job_id;
      session.job = found;
      renderGeneration(await fetchGeneration(session.jobId));
    } else {
      renderNotTracked();
    }
  } catch (err) {
    showNetworkError(err);
  }
}

document.getElementById("open-settings-1").addEventListener("click", openOptionsPage);
document.getElementById("open-settings-2").addEventListener("click", (e) => {
  e.preventDefault();
  openOptionsPage();
});
document.getElementById("retry-capture").addEventListener("click", init);
document.getElementById("retry-network").addEventListener("click", init);

// Sent by background.js on every toolbar-icon click, including when the
// panel is already open (sidePanel.open() no-ops then, so this message
// is the only signal that the user wants to re-capture -- e.g. after
// switching tabs while the panel stayed open).
chrome.runtime.onMessage.addListener((message) => {
  if (message?.type === "jobtracker-recapture") {
    init();
  }
});

init();
