// E1 spike only: capture the active tab and show text lengths. No server
// call yet -- that's E2 (see /workspace/plans/job-tracker-browser-extension.md).

const errorEl = document.getElementById("error");
const resultEl = document.getElementById("result");

function showError(message) {
  errorEl.textContent = message;
  errorEl.style.display = "block";
  resultEl.hidden = true;
}

async function captureActiveTab() {
  errorEl.style.display = "none";

  // activeTab was granted when the user clicked the toolbar icon to open
  // this panel (see background.js) -- it covers whichever tab was active
  // at THAT moment. If the user switched tabs since, this query still
  // finds the new active tab, but scripting.executeScript on it will
  // fail (no activeTab grant for it yet) -- surfaced below as an error
  // rather than silently capturing the wrong tab.
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id) {
    showError("No active tab found.");
    return;
  }

  let injectionResults;
  try {
    injectionResults = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      files: ["capture.js"],
    });
  } catch (err) {
    showError(
      "Could not read this tab. If you switched tabs after opening the " +
      "panel, click the toolbar icon again on this tab, then try again. " +
      "(" + err.message + ")"
    );
    return;
  }

  const captured = injectionResults?.[0]?.result;
  if (!captured) {
    showError("Capture returned nothing -- this page may block content scripts.");
    return;
  }

  document.getElementById("url").textContent = captured.url;
  document.getElementById("title").textContent = captured.title || "(none)";
  document.getElementById("html-len").textContent =
    `${captured.html.length.toLocaleString()} chars`;
  document.getElementById("text-len").textContent =
    `${captured.text.length.toLocaleString()} chars`;
  document.getElementById("selection-len").textContent =
    captured.selection.length
      ? `${captured.selection.length.toLocaleString()} chars`
      : "(nothing selected)";
  resultEl.hidden = false;
}

document.getElementById("capture").addEventListener("click", captureActiveTab);
