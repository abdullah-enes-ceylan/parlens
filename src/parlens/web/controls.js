// Listeners
for (const [btn, name] of [[els.tabStream, "stream"], [els.tabRoom, "room"], [els.tabLogs, "logs"]]) {
  btn.onclick = () => { switchTab(name); setNavOpen(false); };
}

els.newRoomToggleBtn.onclick = () => {
  setNavOpen(false);
  openRoomForm(!els.newRoomForm.classList.contains("open"));
  if (els.newRoomForm.classList.contains("open")) els.roomNameInput.focus();
};
els.newRoomClose.onclick = closeRoomForm;
async function createRoom() {
  const folder = els.roomFolderInput.value.trim();
  if (!folder) { els.roomFolderInput.focus(); return; }
  if (els.createRoomBtn.disabled) return;
  els.createRoomBtn.disabled = true;  // one room for a double click
  const { data, error } = await post("/api/rooms", {
    name: els.roomNameInput.value.trim(), folder, members: [...(state.roomPicks || [])],
  });
  els.createRoomBtn.disabled = false;
  if (error) { notify(error); return; }
  openRoomForm(false);
  els.roomNameInput.value = "";
  showRoom(data.room_id);
  await loadRooms();
  els.roomInput.focus();
}
els.createRoomBtn.onclick = createRoom;
for (const input of [els.roomNameInput, els.roomFolderInput]) {
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); createRoom(); } });
}

async function sendRoomMessage() {
  const text = els.roomInput.value.trim(), room = state.selectedRoom;
  if (!text || !room) return;
  els.roomInput.value = "";
  renderRoomMembers();
  // Names typed with @ decide, unless the message is a note.
  const target = typedTargets(text) && state.roomTarget !== "none" ? null : state.roomTarget || "none";
  const { error } = await post(roomPath(room, "messages"), { text, target });
  if (error) {  // not sent: give the text back instead of losing it
    const back = (now) => now ? `${text}\n${now}` : text;
    if (room === state.selectedRoom) els.roomInput.value = back(els.roomInput.value);
    else roomDrafts.set(room, back(roomDrafts.get(room)));  // another room was opened meanwhile
    renderRoomMembers();
    notify(`${t("roomNotSent")} ${error}`);
    return;
  }
  await loadRoomMessages();
  renderRoomFeed(true);
}
els.roomSendBtn.onclick = sendRoomMessage;

// `room`: the one the question was about. While it is open, another room may take its place.
async function changeRoom(room, action, body) {
  const { error } = await post(roomPath(room, action), body);
  if (error) { notify(error); return; }
  await loadRooms();
  renderRoomFeed(true);
}
const roomName = () => (state.rooms.find(rm => rm.room_id === state.selectedRoom) || {}).name || "";
els.roomRenameBtn.onclick = async () => {
  setRoomMenuOpen(false);
  const room = state.selectedRoom;
  const name = await ask(t("roomRenameAsk"), { value: roomName(), ok: t("roomRename") });
  if (name && name.trim()) await changeRoom(room, "rename", { name: name.trim() });
};
els.roomDeleteBtn.onclick = async () => {
  setRoomMenuOpen(false);
  const room = state.selectedRoom;
  if (await ask(ta("roomDeleteAsk", roomName()), { ok: t("roomDelete") })) await changeRoom(room, "delete", {});
};
els.roomInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendRoomMessage();
  }
});
async function stopRoom(btn, who = {}) {
  if (!state.selectedRoom) return;
  btn.disabled = true;
  const { error } = await post(roomPath(state.selectedRoom, "cancel"), who);
  btn.disabled = false;
  if (error) notify(error);
  await loadRoomMessages();
}
els.roomStopBtn.onclick = () => stopRoom(els.roomStopBtn);

function setFilterOpen(open) {
  els.filterPopover.classList.toggle("open", open);
  els.filterBtn.setAttribute("aria-expanded", String(open));
}
els.filterBtn.onclick = () => setFilterOpen(!els.filterPopover.classList.contains("open"));
function setRoomMenuOpen(open) {
  els.roomMenu.classList.toggle("open", open);
  els.roomMenuBtn.setAttribute("aria-expanded", String(open));
}
els.roomMenuBtn.onclick = () => setRoomMenuOpen(!els.roomMenu.classList.contains("open"));
document.addEventListener("click", (e) => {
  if (!els.filterWrap.contains(e.target)) setFilterOpen(false);
  if (!els.roomMenuWrap.contains(e.target)) setRoomMenuOpen(false);
});

els.folderFilter.onchange = (e) => { state.folderFilter = e.target.value; refreshConversations(); };
els.kindFilter.onchange = (e) => { state.kindFilter = e.target.value; render(); refreshConversations(); };
els.resetFiltersBtn.onclick = () => {
  state.folderFilter = "ALL";
  state.kindFilter = "ALL";
  render();
  refreshConversations();
};
let searchTimer = null;
function search(text, delay = 250) {
  clearTimeout(searchTimer);
  if (state.tab === "stream") {
    state.search = text;
    clearTimeout(convRefreshTimer);
    const run = () => { if (state.tab === "stream") render(); refreshConversations(); };
    if (delay <= 0) run();
    else searchTimer = setTimeout(run, delay);
    return;
  }
  const tab = state.tab;
  state.find[tab] = text;
  const run = () => {
    if (state.tab !== tab) return;
    if (tab === "room") renderRoomFeed(); else renderNpmLog();
  };
  if (delay <= 0) run();
  else searchTimer = setTimeout(run, delay);
}
els.searchInput.oninput = (e) => search(e.target.value, e.target.value ? 250 : 0);

els.autoScrollBtn.onclick = () => {
  state.autoScroll = !state.autoScroll;
  updateLabels();
};

els.langBtn.onclick = () => {
  state.lang = state.lang === "tr" ? "en" : "tr";
  localStorage.setItem("agy_viewer_lang", state.lang);
  // Drawn from what is here, so that it also works while Parlens doesn't answer.
  keepMessagesPlace(() => {
    render();
    if (state.tab === "room") renderRoomFeed();
  });
  if (state.tab === "logs") {
    renderLogPicker();
    if (state.logText) renderNpmLog(); else loadNpmLogs();
  }
  pollPermissions();
};

// The panel where the look is chosen; it changes at once.
const THUMB = '<span class="thumb-side"><i></i><i></i><i></i></span><span class="thumb-main"><i></i><i></i><i></i></span>';
function renderThemes() {
  els.themeTitle.textContent = t("themes");
  els.themeNote.textContent = t("themeNote");
  els.themeClose.textContent = t("close");
  setHtml(els.themeList, THEMES.map(id => `
    <button class="theme-card" data-look="${id}" aria-pressed="${id === state.theme}">
      <span class="thumb ${id}" aria-hidden="true">${THUMB}</span>
      <span class="theme-text"><span><b>${escHtml(t("themeNames")[id])}</b><small>${escHtml(t("themeTexts")[id])}</small></span>${id === state.theme ? `<span class="theme-on">${escHtml(t("themeOn"))}</span>` : ""}</span>
    </button>`).join(""));
  els.themeList.querySelectorAll("button").forEach(b => { b.onclick = () => setTheme(b.dataset.look); });
}
function setTheme(theme) {
  state.theme = themeFrom(theme);
  localStorage.setItem("agy_viewer_theme", state.theme);
  keepMessagesPlace(() => { applyTheme(); updateLabels(); });
}
els.themeBtn.onclick = () => {
  setNavOpen(false);
  els.themeDialog.showModal();
  els.themeList.querySelector('[aria-pressed="true"]').focus();
};
els.themeClose.onclick = () => els.themeDialog.close();
els.themeDialog.onclick = (e) => { if (e.target === els.themeDialog) els.themeDialog.close(); };  // beside it

