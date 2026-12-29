const NARROW = window.matchMedia("(max-width: 900px)");
const WIDE = window.matchMedia("(min-width: 1180px)");  // room for a third column
function applyTheme() {
  document.documentElement.setAttribute("data-theme", state.theme);
  placeParts();
}
// Two parts have another place in some themes.
function placeParts() {
  const inRoom = state.tab === "room";
  const side = inRoom && state.theme !== "chat" && WIDE.matches && Boolean(state.roomMeta);
  els.shell.classList.toggle("on-room", inRoom);
  els.shell.classList.toggle("room-side-on", side);
  const agentsIn = side ? els.sideAgents : els.agentBar;
  if (els.roomSettings.parentElement !== agentsIn) agentsIn.append(els.roomSettings);
  const newRoomIn = state.theme === "chat" ? els.sidebarHead : els.sidebarLabel;
  if (els.newRoomToggleBtn.parentElement !== newRoomIn) newRoomIn.append(els.newRoomToggleBtn);
  els.newRoomToggleBtn.hidden = !inRoom;
  els.sessionCount.hidden = inRoom;
}
WIDE.addEventListener("change", placeParts);
applyTheme();

// Sidebar collapse & drag-resize (200px - 440px)
const SIDEBAR_MIN = 200, SIDEBAR_MAX = 440;
function setNavOpen(open) {  // the sidebar as a drawer, on narrow screens only
  if (els.shell.classList.contains("nav-open") === open) return;
  els.shell.classList.toggle("nav-open", open);
  document.querySelector(".main").inert = open;  // it lies behind the menu
  syncMenuButton();
  (open ? els.tabStream : els.toggleSidebarBtn).focus();
}
function syncMenuButton() {
  const open = NARROW.matches ? els.shell.classList.contains("nav-open") : !els.sidebar.classList.contains("collapsed");
  els.toggleSidebarBtn.setAttribute("aria-expanded", String(open));
  els.toggleSidebarBtn.title = t(open ? "menuHide" : "menuShow");
  els.toggleSidebarBtn.setAttribute("aria-label", els.toggleSidebarBtn.title);
  document.getElementById("menuLbl").textContent = t("menu");
}
function setSidebarWidth(w, save) {
  w = Math.max(SIDEBAR_MIN, Math.min(SIDEBAR_MAX, w));
  document.documentElement.style.setProperty("--sidebar-w", `${w}px`);
  els.sidebarResizer.setAttribute("aria-valuenow", String(w));
  if (save) localStorage.setItem("agy_sidebar_w", String(w));
}
function resetSidebarWidth() {  // to the width the theme has
  document.documentElement.style.removeProperty("--sidebar-w");
  localStorage.removeItem("agy_sidebar_w");
  els.sidebarResizer.setAttribute("aria-valuenow", String(els.sidebar.offsetWidth));
}
function initSidebarControls() {
  const savedW = Number(localStorage.getItem("agy_sidebar_w"));
  els.sidebarResizer.setAttribute("aria-valuemin", String(SIDEBAR_MIN));
  els.sidebarResizer.setAttribute("aria-valuemax", String(SIDEBAR_MAX));
  if (savedW >= SIDEBAR_MIN && savedW <= SIDEBAR_MAX) setSidebarWidth(savedW);
  else els.sidebarResizer.setAttribute("aria-valuenow", String(els.sidebar.offsetWidth));
  if (localStorage.getItem("agy_sidebar_collapsed") === "1") {
    els.sidebar.classList.add("collapsed");
  }
  syncMenuButton();
  els.toggleSidebarBtn.onclick = () => {
    if (NARROW.matches) { setNavOpen(!els.shell.classList.contains("nav-open")); return; }
    const collapsed = els.sidebar.classList.toggle("collapsed");
    localStorage.setItem("agy_sidebar_collapsed", collapsed ? "1" : "0");
    syncMenuButton();
  };
  els.navBackdrop.onclick = () => setNavOpen(false);
  NARROW.addEventListener("change", () => { setNavOpen(false); syncMenuButton(); });
  let dragging = false;
  els.sidebarResizer.addEventListener("mousedown", (e) => {
    e.preventDefault();
    dragging = true;
    els.sidebar.classList.add("resizing");
    els.sidebarResizer.classList.add("active");
    document.body.style.cursor = "col-resize";
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    setSidebarWidth(e.clientX - els.sidebar.getBoundingClientRect().left);
  });
  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    els.sidebar.classList.remove("resizing");
    els.sidebarResizer.classList.remove("active");
    document.body.style.cursor = "";
    const cur = parseInt(getComputedStyle(els.sidebar).width, 10);
    if (!isNaN(cur)) setSidebarWidth(cur, true);
  });
  els.sidebarResizer.addEventListener("keydown", (e) => {
    const step = { ArrowLeft: -16, ArrowRight: 16 }[e.key];
    if (!step && e.key !== "Home") return;
    e.preventDefault();
    if (step) setSidebarWidth(els.sidebar.offsetWidth + step, true); else resetSidebarWidth();
  });
  els.sidebarResizer.addEventListener("dblclick", resetSidebarWidth);
}
initSidebarControls();

