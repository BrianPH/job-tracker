// Opens the side panel for the clicked tab's window.
//
// Deliberately NOT using chrome.sidePanel.setPanelBehavior({
// openPanelOnActionClick: true }): that auto-opens the panel on an icon
// click, but the click is consumed by the side panel API itself rather
// than dispatched as chrome.action.onClicked -- and activeTab is only
// granted on the recognized "user invokes the extension" gestures
// (onClicked firing being one of them). Confirmed in practice: with
// setPanelBehavior alone, chrome.scripting.executeScript in the panel
// failed with "Cannot access contents of the page. Extension manifest
// must request permission to access the respective host." -- activeTab
// had never actually been granted.
//
// Handling onClicked explicitly and calling sidePanel.open() from inside
// it is the documented-safe pattern: onClicked IS a recognized
// activeTab-granting gesture, and sidePanel.open() must be called
// synchronously within it (no `await` before this call) to still count
// as happening within that user gesture.
chrome.action.onClicked.addListener((tab) => {
  if (tab.windowId === undefined) return;
  // Synchronous, no await before it -- see the comment above.
  chrome.sidePanel.open({ windowId: tab.windowId });

  // sidePanel.open() is a no-op if the panel is already open for this
  // window (switching tabs with the panel pinned open, then clicking the
  // icon again on the new tab): no error, but also no page (re)load, so
  // sidepanel.js's own init()-on-load would never fire again. Each
  // onClicked DOES freshly grant activeTab for whichever tab is active
  // now, though, so tell the (possibly already-open) panel to recapture
  // -- this is what makes "click the icon again on the new tab" actually
  // work, not just the first-open case.
  //
  // windowId is included because chrome.runtime.sendMessage reaches
  // every extension page, not just the side panel in THIS window -- a
  // click in window A would otherwise also make a panel open in window B
  // try to recapture a tab it was never granted activeTab for.
  // sidepanel.js checks this against its own window before acting.
  chrome.runtime.sendMessage({ type: "jobtracker-recapture", windowId: tab.windowId }).catch(() => {
    // No receiver yet (panel's first open, still loading its own
    // init()) -- harmless, that initial load already covers it.
  });
});
