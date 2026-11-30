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
  if (tab.windowId !== undefined) {
    chrome.sidePanel.open({ windowId: tab.windowId });
  }
});
