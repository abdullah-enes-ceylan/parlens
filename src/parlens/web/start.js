els.npmLogSelect.onchange = (e) => chooseLog(e.target.value);
els.refreshLogBtn.onclick = loadNpmLogs;
els.copyLogBtn.onclick = () => copyToClipboard(els.copyLogBtn, visibleLogText());

document.addEventListener("keydown", (e) => {
  if (els.askDialog.open || els.themeDialog.open || els.quotaDialog.open || els.updateDialog.open) return;  // the browser handles their keys
  const tag = (document.activeElement?.tagName || "").toLowerCase();
  if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey && !["input", "textarea", "select"].includes(tag)) {
    e.preventDefault();
    els.searchInput.focus();
  } else if ((e.key === "Enter" || e.key === " ") && document.activeElement?.getAttribute("role") === "button") {
    e.preventDefault();  // conversations and badges act like buttons
    document.activeElement.click();
  } else if (e.key === "Escape") {
    // The form for a new room is the last one to close, and not while the user writes something else.
    const closeForm = state.tab === "room" && els.newRoomForm.classList.contains("open") && !e.isComposing &&
      !state.roomOpenAgent && ![els.searchInput, els.roomInput].includes(document.activeElement) &&
      ![[els.shell, "nav-open"], [els.roomMenu, "open"], [els.filterPopover, "open"]].some(([el, name]) => el.classList.contains(name));
    setNavOpen(false);
    const agent = state.roomOpenAgent;
    if (agent && els.roomSettings.contains(document.activeElement)) {
      document.activeElement.blur();  // the settings are not redrawn while a menu of theirs has the focus
      openAgent("");
      els.roomSettings.querySelector(`.rs-btn[data-agent="${agent}"]`)?.focus();
    } else openAgent("");
    if (els.roomMenu.classList.contains("open")) { setRoomMenuOpen(false); els.roomMenuBtn.focus(); }
    if (els.filterPopover.classList.contains("open")) {
      setFilterOpen(false);
      els.filterBtn.focus();
    } else if (document.activeElement === els.searchInput) {
      els.searchInput.value = "";
      els.searchInput.blur();
      search("", 0);
    }
    if (closeForm) closeRoomForm();
  }
});

render();
(async () => {
  // Load the conversation list (and the newest conversation) first, then stream only
  // events newer than that snapshot — the full history is never downloaded.
  await Promise.all([refreshConversations(), refreshGlobalStats(), pollLive()]);
  render();
  connectSSE();
})();
pollJobs();
pollQuota();
pollUpdate();
pollQuestions();
