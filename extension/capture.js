// Injected into the active tab via chrome.scripting.executeScript({files:
// ["capture.js"]}) -- runs in the PAGE's context, not the side panel's, so
// it can read the DOM directly (handles client-rendered pages: Workday,
// SuccessFactors, LUMC-style SPAs). executeScript's InjectionResult.result
// is the script's overall COMPLETION value, not specifically "whatever the
// IIFE returns" -- here that happens to be the same thing because this
// expression statement is the only (and therefore last) statement in the
// file, but a later edit that appends another top-level statement after
// this one would silently change or null the result.
//
// innerText (not outerHTML/textContent) is the fallback vacancy text:
// it already skips hidden elements, which reduces how much hidden-text
// prompt-injection content a vacancy page could later feed into the
// tailor prompt.
//
// document.body and window.getSelection() can both be null on documents
// executeScript was never really meant for (e.g. a bare XML/SVG response
// with no HTML body) -- optional-chained so a weird document degrades to
// an empty string/selection instead of throwing out of the injected
// script, which the side panel would otherwise only be able to report as
// an opaque "capture returned nothing".
(() => {
  return {
    url: location.href,
    title: document.title,
    html: document.documentElement.outerHTML,
    text: document.body?.innerText ?? "",
    selection: window.getSelection()?.toString() ?? "",
  };
})();
