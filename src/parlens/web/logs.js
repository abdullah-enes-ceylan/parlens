function visibleLogText() {
  const q = state.find.logs.trim().toLowerCase();
  return q ? state.logText.split("\n").filter(l => l.toLowerCase().includes(q)).join("\n") : state.logText;
}
function logHtml(text) {
  return text.split("\n").map(l => {
    const [, time, rest] = /^(\[?\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?\]?)?(.*)$/.exec(l) || [null, "", l];
    const kind = /\b(error|err!|failed|fatal)\b/i.test(rest) ? "err" : /\bwarn(ing)?\b/i.test(rest) ? "warn" : "";
    return (time ? `<span class="log-time">${escHtml(time)}</span>` : "") + (kind ? `<span class="log-${kind}">${escHtml(rest)}</span>` : escHtml(rest));
  }).join("\n");
}
function renderNpmLog() {
  const text = state.npmLogs.length ? visibleLogText() : "";
  if (text) els.npmLogContent.innerHTML = logHtml(text);
  else els.npmLogContent.textContent = !state.npmLogs.length ? t("noLogs") : state.logText ? t("noMatches") : "";
}
// A few logs are buttons, many of them a menu.
const LOG_TABS = 5;
function renderLogPicker() {
  const many = state.npmLogs.length > LOG_TABS;
  els.npmLogSelect.hidden = !many;
  const size = (l) => `${(l.size / 1024).toLocaleString(locale(), { maximumFractionDigits: 1 })} KB`;
  setHtml(els.npmLogTabs, many ? "" : state.npmLogs.map(l =>
    `<button data-log="${escHtml(l.name)}" title="${escHtml(size(l))}" aria-pressed="${l.name === state.selectedLog}" class="${l.name === state.selectedLog ? "active" : ""}">${escHtml(l.name.replace(/\.log$/, ""))}</button>`).join(""));
  els.npmLogTabs.querySelectorAll("button").forEach(b => { b.onclick = () => chooseLog(b.dataset.log); });
  setHtml(els.npmLogSelect, many ? state.npmLogs.map(l => `<option value="${escHtml(l.name)}">${escHtml(l.name)} (${size(l)})</option>`).join("") : "");
  if (many) els.npmLogSelect.value = state.selectedLog;
  updateHeading();
}
function chooseLog(name) {
  state.selectedLog = name;
  renderLogPicker();
  fetchSelectedNpmLog();
}

async function loadNpmLogs() {
  try {
    const r = await fetch("/api/npm-logs");
    if (!r.ok) throw new Error();
    state.npmLogs = await r.json();
    if (!state.npmLogs.length) {
      state.logText = "";
      renderLogPicker();
      renderNpmLog();
      return;
    }
    if (!state.selectedLog || !state.npmLogs.some(l => l.name === state.selectedLog)) {
      state.selectedLog = state.npmLogs[0].name;
    }
    renderLogPicker();
    await fetchSelectedNpmLog();
  } catch (_) { if (!state.logText) els.npmLogContent.textContent = t("notLoaded"); }
}

async function fetchSelectedNpmLog() {
  const name = state.selectedLog;
  if (!name) return;
  try {
    const r = await fetch(`/api/npm-logs/${encodeURIComponent(name)}`);
    if (!r.ok) throw new Error();
    const text = await r.text();
    if (state.selectedLog !== name) return;  // another one was chosen meanwhile
    state.logText = text;
    renderNpmLog();
    els.npmLogContent.scrollTop = els.npmLogContent.scrollHeight;
  } catch (_) {
    state.logText = "";
    els.npmLogContent.textContent = t("notLoaded");
  }
}

function switchTab(tab) {
  state.tab = tab;
  for (const [btn, name] of [[els.tabStream, "stream"], [els.tabRoom, "room"], [els.tabLogs, "logs"]]) {
    if (tab === name) btn.setAttribute("aria-current", "page"); else btn.removeAttribute("aria-current");
  }
  els.tabStream.classList.toggle("active", tab === "stream");
  els.tabRoom.classList.toggle("active", tab === "room");
  els.tabLogs.classList.toggle("active", tab === "logs");
  els.streamSection.style.display = tab === "stream" ? "block" : "none";
  els.roomSection.classList.toggle("active", tab === "room");
  els.contentScroll.classList.toggle("fill", tab !== "stream");
  els.logsSection.classList.toggle("active", tab === "logs");
  els.filterWrap.style.display = tab === "stream" ? "" : "none";
  setFilterOpen(false);
  setRoomMenuOpen(false);
  els.searchInput.value = tab === "stream" ? state.search : state.find[tab];
  placeParts();
  syncRoomButtons();
  updateLabels();
  renderSidebar();
  if (tab === "logs") {
    els.sideStats.textContent = "";
    loadNpmLogs();
  } else if (tab === "room") {
    loadRooms();
  } else {
    render();
    followStream();
  }
}

