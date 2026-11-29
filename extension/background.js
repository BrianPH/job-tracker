// Makes clicking the toolbar icon open the side panel directly, instead of
// the default (no-op) action behavior. This click is also what grants
// `activeTab` for whichever tab is active at that moment -- the side panel
// itself does not re-request it, so switching tabs while the panel stays
// open requires clicking the icon again on the new tab (see sidepanel.js
// and the plan's "Decisions, round 1" on the activeTab permission model).
chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true });
