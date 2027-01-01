// The looks to choose from. Before 3.0.0 there were only "dark" and "light".
const THEMES = ["plain", "soft", "chat"];
const OLD_THEMES = new Map([["dark", "plain"], ["light", "soft"]]);
function themeFrom(saved) {
  return THEMES.includes(saved) ? saved : OLD_THEMES.get(saved) || "plain";
}

const state = {
  lang: localStorage.getItem("agy_viewer_lang") || (navigator.language.startsWith("tr") ? "tr" : "en"),
  theme: themeFrom(localStorage.getItem("agy_viewer_theme")),
  tab: "stream",
  events: [],          // events of the selected conversation only
  seenSeq: new Set(),
  selectedConv: null,  // conversation key; content is loaded on demand
  followLatest: true,  // auto-switch to a newer conversation while viewing the newest one
  convs: [],           // lightweight summaries from /api/conversations
  convTotal: 0,
  convLimit: 10,
  convFolders: [],
  lastSeq: 0,
  loadingConv: false,
  globalStats: null,
  folderFilter: "ALL",
  kindFilter: "ALL",
  search: "",          // of the live stream; the other tabs have their own
  find: { room: "", logs: "" },
  online: null,        // null until the first connection
  loadError: false,    // the selected conversation could not be loaded
  autoScroll: true,
  collapsedCards: new Set(),
  openInfo: new Set(),    // messages whose details are open
  runningJobsCount: 0,
  live: { available: false, byTurn: new Map(), fetchedAt: 0 },  // /api/live snapshot
  service: null,  // does the Parlens service answer, or an MCP server's viewer?
  liveSeen: new Map(),  // turn_id -> last time /api/live reported it running
  npmLogs: [],
  selectedLog: null,
  logText: "",
  rooms: [],
  roomCaps: { claude_mode: "mcp", allowed_roots: [] },
  selectedRoom: null,
  roomMessages: [],
  roomTarget: "",         // an agent, "all" or "none"
  roomPicks: null,        // agents chosen for a new room
  roomBusy: {},           // agent -> whether it is working
  roomMeta: null,         // selected room, incl. per-agent settings
  quota: [],              // /api/quota: what is left, per agent
  roomOptions: null,      // /api/room-options
  roomOptionsLoading: false,
  modelFind: {},          // agent -> what is typed above its list of models
  roomOpenAgent: "",      // whose settings are open
};

function t(k) { return (I18N[state.lang] || I18N.en)[k] || k; }
const locale = () => state.lang === "tr" ? "tr-TR" : "en-US";

// An error the server gave, in the viewer's language if it has a code we know.
function errorText(data, status) {
  const text = Object.hasOwn(t("errors"), data.code || "") && t("errors")[data.code];
  if (!text) return data.error || `HTTP ${status}`;
  return text.replace(/\{(\w+)\}/g, (_, k) => {
    const v = (data.values || {})[k];
    if (k === "agent") return agentName(v);
    return typeof v === "number" ? `${Math.ceil(v / 1000).toLocaleString(locale())} KB` : String(v ?? "");
  });
}

// Every change the user makes goes through here. Never throws: { data } or { error, code }.
async function post(path, body = {}) {
  try {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await r.json().catch(() => ({}));
    return r.ok ? { data } : { error: errorText(data, r.status), code: data.code };
  } catch (_) { return { error: t("notReached") }; }
}
const roomPath = (room, what) => `/api/rooms/${encodeURIComponent(room)}/${what}`;

// Redraws part of the page and gives the keyboard focus back to the control that had it.
function keepFocus(box, draw) {
  const had = box.contains(document.activeElement) && document.activeElement;
  draw();
  if (!had || had.isConnected) return;
  const same = (el) => el.id === had.id && ["conv", "room", "act", "seq", "id", "agent", "field", "target", "log", "look"].every(k => el.dataset[k] === had.dataset[k]);
  [...box.querySelectorAll(had.tagName)].find(same)?.focus({ preventScroll: true });
}
function setHtml(box, html) {
  if (box._html === html) return;
  keepFocus(box, () => { box.innerHTML = html; });
  box._html = html;
}

// Why an agent wrote no reply, in the viewer's language (the same as no_reply_text in backends.py).
function noReplyText(info) {
  const name = (AGENTS[info.agent] || AGENTS.agy).name;
  const say = (k) => t(k).replace("{a}", name).replace("{m}", String(info.mode));
  const lines = [`**${say("noReplyTitle")}** ` + (info.denied ? say(info.command ? "noReplyCommand" : "noReplyDenied") : "")];
  lines.push(say(info.denied && info.mode !== "auto" ? "noReplyAuto" : "noReplyAgain"));
  const detail = info.command || info.detail;
  if (detail) lines.push(`${say(info.command ? "noReplyCommandLabel" : "noReplyDetailLabel")}: \`${String(detail).replace(/[\`\n]/g, " ")}\``);
  return lines.join("\n\n");
}

const els = {
  statusPill: document.getElementById("statusPill"),
  statusText: document.getElementById("statusText"),
  tabStream: document.getElementById("tabStream"),
  tabRoom: document.getElementById("tabRoom"),
  tabLogs: document.getElementById("tabLogs"),
  sidebarTitle: document.getElementById("sidebarTitle"),
  sessionCount: document.getElementById("sessionCount"),
  convList: document.getElementById("convList"),
  crumbText: document.getElementById("crumbText"),
  searchInput: document.getElementById("searchInput"),
  filterBtn: document.getElementById("filterBtn"),
  filterBtnLbl: document.getElementById("filterBtnLbl"),
  filterCount: document.getElementById("filterCount"),
  filterPopover: document.getElementById("filterPopover"),
  folderLbl: document.getElementById("folderLbl"),
  kindLbl: document.getElementById("kindLbl"),
  folderFilter: document.getElementById("folderFilter"),
  kindFilter: document.getElementById("kindFilter"),
  resetFiltersBtn: document.getElementById("resetFiltersBtn"),
  exportBtn: document.getElementById("exportBtn"),
  exportBtnLbl: document.getElementById("exportBtnLbl"),
  autoScrollBtn: document.getElementById("autoScrollBtn"),
  langBtn: document.getElementById("langBtn"),
  themeBtn: document.getElementById("themeBtn"),
  sidebar: document.querySelector(".sidebar"),
  sidebarResizer: document.getElementById("sidebarResizer"),
  toggleSidebarBtn: document.getElementById("toggleSidebarBtn"),
  shell: document.getElementById("shell"),
  offlineBar: document.getElementById("offlineBar"),
  filterWrap: document.getElementById("filterWrap"),
  navBackdrop: document.getElementById("navBackdrop"),
  kpiGrid: document.getElementById("kpiGrid"),
  stream: document.getElementById("stream"),
  contentScroll: document.getElementById("contentScroll"),
  streamSection: document.getElementById("streamSection"),
  roomSection: document.getElementById("roomSection"),
  logsSection: document.getElementById("logsSection"),
  permissionBar: document.getElementById("permissionBar"),
  updateBtn: document.getElementById("updateBtn"),
  updateBtnLbl: document.getElementById("updateBtnLbl"),
  updateDialog: document.getElementById("updateDialog"),
  updateTitle: document.getElementById("updateTitle"),
  updateBody: document.getElementById("updateBody"),
  updateNews: document.getElementById("updateNews"),
  updateNo: document.getElementById("updateNo"),
  updateYes: document.getElementById("updateYes"),
  newRoomToggleBtn: document.getElementById("newRoomToggleBtn"),
  sidebarHead: document.getElementById("sidebarHead"),
  sidebarLabel: document.getElementById("sidebarLabel"),
  sideStats: document.getElementById("sideStats"),
  crumbSub: document.getElementById("crumbSub"),
  roomMenuWrap: document.getElementById("roomMenuWrap"),
  roomMenuBtn: document.getElementById("roomMenuBtn"),
  roomMenu: document.getElementById("roomMenu"),
  agentBar: document.getElementById("agentBar"),
  roomSide: document.getElementById("roomSide"),
  sideAgents: document.getElementById("sideAgents"),
  sideAgentsLbl: document.getElementById("sideAgentsLbl"),
  sideFiles: document.getElementById("sideFiles"),
  sideRoom: document.getElementById("sideRoom"),
  segLabel: document.getElementById("segLabel"),
  roomSendLbl: document.getElementById("roomSendLbl"),
  npmLogTabs: document.getElementById("npmLogTabs"),
  themeDialog: document.getElementById("themeDialog"),
  quotaBtn: document.getElementById("quotaBtn"),
  quotaDialog: document.getElementById("quotaDialog"),
  quotaTitle: document.getElementById("quotaTitle"),
  quotaHint: document.getElementById("quotaHint"),
  quotaList: document.getElementById("quotaList"),
  quotaClose: document.getElementById("quotaClose"),
  themeTitle: document.getElementById("themeTitle"),
  themeList: document.getElementById("themeList"),
  themeNote: document.getElementById("themeNote"),
  themeClose: document.getElementById("themeClose"),
  roomRenameBtn: document.getElementById("roomRenameBtn"),
  roomDeleteBtn: document.getElementById("roomDeleteBtn"),
  askDialog: document.getElementById("askDialog"),
  askText: document.getElementById("askText"),
  askInput: document.getElementById("askInput"),
  askCancel: document.getElementById("askCancel"),
  askOk: document.getElementById("askOk"),
  newRoomForm: document.getElementById("newRoomForm"),
  newRoomClose: document.getElementById("newRoomClose"),
  roomNameLbl: document.getElementById("roomNameLbl"),
  roomFolderLbl: document.getElementById("roomFolderLbl"),
  roomNameInput: document.getElementById("roomNameInput"),
  roomFolderInput: document.getElementById("roomFolderInput"),
  roomSettings: document.getElementById("roomSettings"),
  createRoomBtn: document.getElementById("createRoomBtn"),
  roomAgentsLbl: document.getElementById("roomAgentsLbl"),
  roomAgentPicks: document.getElementById("roomAgentPicks"),
  roomStopBtn: document.getElementById("roomStopBtn"),
  roomFeed: document.getElementById("roomFeed"),
  roomTargetSeg: document.getElementById("roomTargetSeg"),
  roomHint: document.getElementById("roomHint"),
  roomInput: document.getElementById("roomInput"),
  roomSendBtn: document.getElementById("roomSendBtn"),
  npmLogSelect: document.getElementById("npmLogSelect"),
  npmLogContent: document.getElementById("npmLogContent"),
  refreshLogBtn: document.getElementById("refreshLogBtn"),
  copyLogBtn: document.getElementById("copyLogBtn"),
};

