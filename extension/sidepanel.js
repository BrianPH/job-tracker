// Real panel (E2 MVP): lookup, save ("Opslaan"), generate, poll, review
// link, download links, handoff state. Reuses capture.js (unchanged
// since the E1 spike) for the active tab's url/title/html/text/selection.
//
// State kept in memory only -- re-derived from scratch every time the
// panel opens (init() runs on load), since activeTab only covers the tab
// that was active at the moment the toolbar icon was clicked, and the
// panel itself has no way to know in advance which tab that will be.
//
// Rapid toolbar-icon clicks (each one fires a fresh init(), see the
// recapture listener below) can leave an OLDER init()'s async
// continuation resolving after a NEWER one already repainted the view --
// without a guard, the stale one can re-render over the fresh view or
// start a second, orphaned poll interval nothing ever clears. `currentRun`
// is a monotonic counter; every async flow (init, runGenerate, save,
// pollGeneration) captures it into a local `run` at the point the user
// gesture started and checks `isStaleRun(run)` before each DOM/timer
// mutation, bailing out silently if a newer run has since started.

const VIEWS = [
  "not-connected", "loading", "capture-error", "not-tracked", "tracked",
  "generating", "draft", "handoff", "gen-error", "done", "network-error",
];

let pollTimer = null;
let currentRun = 0;
let session = { config: null, captured: null, jobId: null, job: null };

function isStaleRun(run) {
  return run !== currentRun;
}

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
    const err = new Error(detail || `${res.status} ${res.statusText}`);
    // Set whenever a response actually came back, however unsuccessful
    // (403 bad token, 400 bad input, 422 thin content, ...) -- callers
    // use this to tell "the server said no, for an actionable reason"
    // apart from a real connectivity failure (fetch() rejecting before
    // any response exists, where err.status stays undefined).
    err.status = res.status;
    throw err;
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

async function startGenerate(jobId, language, instructions) {
  return apiFetch(`/api/v1/jobs/${encodeURIComponent(jobId)}/generate`, {
    method: "POST",
    // language: "" (the "Auto" <option>) means "no override" server-side
    // too -- send null rather than an empty string so GenerateRequest's
    // Optional[Literal["nl","en"]] accepts it instead of 422ing on "".
    body: JSON.stringify({ language: language || null, instructions: instructions || "" }),
  });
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

function renderGeneration(gen, run) {
  if (isStaleRun(run)) return;
  stopPolling();
  switch (gen.state) {
    case "not_started":
      renderTracked(run);
      break;
    case "running":
      showView("generating");
      pollTimer = setInterval(() => pollGeneration(run), 3000);
      break;
    case "draft":
      showView("draft");
      document.getElementById("open-review").onclick = () => {
        chrome.tabs.create({ url: `${session.config.serverUrl}${gen.review_url}` });
      };
      document.getElementById("open-in-tracker-5").onclick = () => openInJobTracker(session.jobId);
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

async function pollGeneration(run) {
  // No stopPolling() here on a stale run: `pollTimer` is a single global
  // with no owner, and by construction a newer run already cleared
  // whatever timer belonged to THIS run when it started -- calling
  // stopPolling() again from a stale tick that is still executing could
  // clear the NEWER run's live timer instead.
  if (isStaleRun(run)) return;
  let gen;
  try {
    gen = await fetchGeneration(session.jobId);
  } catch {
    // Transient network blip -- keep polling rather than surfacing every
    // single failed tick as an error.
    return;
  }
  if (isStaleRun(run)) return;
  if (gen.state !== "running") {
    renderGeneration(gen, run);
  }
}

function renderTracked(run) {
  if (isStaleRun(run)) return;
  const job = session.job;
  document.getElementById("tr-title").textContent = job.title || "(no title)";
  document.getElementById("tr-company").textContent = job.company || "";
  document.getElementById("tr-status").textContent = job.status || "New";
  document.getElementById("tr-score").textContent =
    job.score === null || job.score === undefined ? "–" : job.score;
  showView("tracked");
  document.getElementById("generate").onclick = () => {
    // Read at click time, not render time -- the user may have typed
    // into these fields after the view was rendered.
    const language = document.getElementById("tr-language").value;
    const instructions = document.getElementById("tr-instructions").value.trim();
    runGenerate(session.jobId, run, language, instructions);
  };
  document.getElementById("open-in-tracker-1").onclick = () => openInJobTracker(session.jobId);
}

async function runGenerate(jobId, run, language, instructions) {
  if (isStaleRun(run)) return;
  showView("generating");
  try {
    await startGenerate(jobId, language, instructions);
  } catch (err) {
    if (isStaleRun(run)) return;
    showApiError(err);
    return;
  }
  if (isStaleRun(run)) return;
  pollTimer = setInterval(() => pollGeneration(run), 3000);
}

// --- not-tracked (save) flow --------------------------------------------- //

function renderNotTracked(run) {
  if (isStaleRun(run)) return;
  document.getElementById("nt-title").textContent = session.captured.title || "(no title)";
  document.getElementById("nt-url").textContent = session.captured.url;
  showView("not-tracked");
  document.getElementById("save-only").onclick = () => save(false, run);
  document.getElementById("save-and-generate").onclick = () => {
    const language = document.getElementById("nt-language").value;
    const instructions = document.getElementById("nt-instructions").value.trim();
    save(true, run, language, instructions);
  };
}

async function save(andGenerate, run, language, instructions) {
  if (isStaleRun(run)) return;
  showView("loading");
  let job;
  try {
    job = await ingest(session.captured);
  } catch (err) {
    if (isStaleRun(run)) return;
    showApiError(err);
    return;
  }
  if (isStaleRun(run)) return;
  session.jobId = job.job_id;
  session.job = { ...job, score: null };
  if (andGenerate) {
    await runGenerate(session.jobId, run, language, instructions);
  } else {
    try {
      const gen = await fetchGeneration(session.jobId);
      if (isStaleRun(run)) return;
      renderGeneration(gen, run);
    } catch (err) {
      if (isStaleRun(run)) return;
      showApiError(err);
    }
  }
}

// --- errors --------------------------------------------------------------- //

function showApiError(err) {
  stopPolling();
  // err.status is only set in apiFetch() when a response actually came
  // back (see there) -- a non-2xx status from the server (403 bad
  // token, 400 bad input, 422 "could not extract enough vacancy text,
  // select the text and try again") is a different, actionable kind of
  // failure from fetch() itself rejecting (DNS, connection refused, the
  // configured origin was never granted permission, ...), and framing
  // the server's own actionable answer as "could not reach" would bury
  // the one piece of information the user needs (e.g. "select the
  // vacancy text" for a thin-content 422).
  const prefix = err.status ? "" : "Could not reach Job Tracker: ";
  document.getElementById("network-error-message").textContent = prefix + err.message;
  showView("network-error");
}

// --- init ------------------------------------------------------------------ //

async function init() {
  const run = ++currentRun;
  stopPolling();
  const { serverUrl, apiToken } = await chrome.storage.local.get(["serverUrl", "apiToken"]);
  if (isStaleRun(run)) return;
  if (!serverUrl || !apiToken) {
    showView("not-connected");
    return;
  }
  session.config = { serverUrl, apiToken };

  showView("loading");
  let captured;
  try {
    captured = await captureActiveTab();
  } catch (err) {
    if (isStaleRun(run)) return;
    document.getElementById("capture-error-message").textContent = err.message;
    showView("capture-error");
    return;
  }
  if (isStaleRun(run)) return;
  session.captured = captured;

  try {
    const found = await lookup(session.captured.url);
    if (isStaleRun(run)) return;
    if (found.found) {
      session.jobId = found.job_id;
      session.job = found;
      const gen = await fetchGeneration(session.jobId);
      if (isStaleRun(run)) return;
      renderGeneration(gen, run);
    } else {
      renderNotTracked(run);
    }
  } catch (err) {
    if (isStaleRun(run)) return;
    showApiError(err);
  }
}

document.getElementById("open-settings-1").addEventListener("click", openOptionsPage);
document.getElementById("open-settings-2").addEventListener("click", (e) => {
  e.preventDefault();
  openOptionsPage();
});
document.getElementById("retry-capture").addEventListener("click", init);
document.getElementById("retry-network").addEventListener("click", init);

// This panel instance's own window -- used below to ignore a recapture
// broadcast meant for a side panel open in a DIFFERENT window. Resolved
// eagerly (not lazily inside the listener) so it is very unlikely to
// still be unset by the time the first message could possibly arrive;
// `myWindowId === null` is treated as "not resolved yet" and fails open
// (still recaptures) rather than silently dropping the very first click.
let myWindowId = null;
chrome.windows.getCurrent().then((w) => { myWindowId = w.id; });

// Sent by background.js on every toolbar-icon click, including when the
// panel is already open (sidePanel.open() no-ops then, so this message
// is the only signal that the user wants to re-capture -- e.g. after
// switching tabs while the panel stayed open). Side panels are per-window,
// but chrome.runtime.sendMessage reaches every extension page regardless
// of window -- without the windowId check, clicking the icon in window A
// would also make a panel open in window B try to recapture a tab it has
// no activeTab grant for, and fail with a capture error for no reason
// visible to whoever is looking at window B.
chrome.runtime.onMessage.addListener((message) => {
  if (message?.type !== "jobtracker-recapture") return;
  if (myWindowId !== null && message.windowId !== myWindowId) return;
  init();
});

init();
