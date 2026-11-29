// Injected into the active tab via chrome.scripting.executeScript({files:
// ["capture.js"]}) -- runs in the PAGE's context, not the side panel's, so
// it can read the DOM directly (handles client-rendered pages: Workday,
// SuccessFactors, LUMC-style SPAs). The IIFE's return value becomes
// executeScript's InjectionResult.result for this frame.
//
// innerText (not outerHTML/textContent) is the fallback vacancy text:
// it already skips hidden elements, which reduces how much hidden-text
// prompt-injection content a vacancy page could later feed into the
// tailor prompt (see the plan's Risks table).
(() => {
  return {
    url: location.href,
    title: document.title,
    html: document.documentElement.outerHTML,
    text: document.body.innerText,
    selection: window.getSelection().toString(),
  };
})();
