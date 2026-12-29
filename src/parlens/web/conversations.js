// --- Lazy conversation loading ---------------------------------------------

// Which conversation to open by itself, if any. Not while searching: the results change with every
// letter, and the open one is being read. A filter is chosen once; the newest one in it is followed.
function nextAutoConversation(convs, selectedConv, followLatest, searching) {
  const top = convs[0];
  if (!top) return null;
  if (!selectedConv) return top.key;
  if (!searching && followLatest && top.key !== selectedConv) return top.key;
  return null;
}

let convRefreshSeq = 0;
async function refreshConversations() {
  const reqId = ++convRefreshSeq;
  const params = new URLSearchParams({ limit: String(state.convLimit), offset: "0" });
  if (state.folderFilter !== "ALL") params.set("folder", state.folderFilter);
  if (state.kindFilter !== "ALL") params.set("kind", state.kindFilter);
  if (state.search.trim()) params.set("q", state.search.trim());
  try {
    const r = await fetch(`/api/conversations?${params}`);
    if (!r.ok || reqId !== convRefreshSeq) return;
    const data = await r.json();
    if (reqId !== convRefreshSeq) return;
    state.convs = data.items || [];
    state.convTotal = data.total || 0;
    state.convFolders = data.folders || [];
    state.lastSeq = Math.max(state.lastSeq, data.last_seq || 0);
  } catch (_) { return; }

  const nextKey = nextAutoConversation(state.convs, state.selectedConv, state.followLatest, Boolean(state.search.trim()));
  if (nextKey) {
    await selectConversation(nextKey, state.followLatest);
    return;
  }
  render();
}

let convRefreshTimer = null;
function scheduleConvRefresh(delay = 400) {
  clearTimeout(convRefreshTimer);
  convRefreshTimer = setTimeout(refreshConversations, delay);
}

async function refreshGlobalStats() {
  try {
    const r = await fetch("/api/stats");
    if (r.ok) state.globalStats = await r.json();
  } catch (_) {}
}

async function selectConversation(key, followLatest = false) {
  state.selectedConv = key;
  state.followLatest = followLatest;
  state.events = [];
  state.seenSeq = new Set();
  state.loadingConv = true;
  state.loadError = false;
  render();
  try {
    const r = await fetch(`/api/conversations/${encodeURIComponent(key)}/events`);
    if (!r.ok) throw new Error();
    const evs = await r.json();
    if (state.selectedConv !== key) return;  // user clicked elsewhere meanwhile
    // Merge with anything SSE already delivered for this conversation while loading.
    for (const ev of evs) {
      if (ev._seq && state.seenSeq.has(ev._seq)) continue;
      if (ev._seq) state.seenSeq.add(ev._seq);
      state.events.push(ev);
    }
    state.events.sort((a, b) => (a._seq || 0) - (b._seq || 0));
  } catch (_) { if (state.selectedConv === key) state.loadError = true; }
  if (state.selectedConv === key) {
    state.loadingConv = false;
    render();
  }
}

function ingestEvent(ev) {
  if (!ev || typeof ev !== "object") return;
  if (ev._seq) state.lastSeq = Math.max(state.lastSeq, ev._seq);
  // A brand-new conversation is keyed "turn:<id>" until agy assigns its id; follow the rename.
  if (ev.turn_id && state.selectedConv === `turn:${ev.turn_id}` && ev._conv && ev._conv !== state.selectedConv) {
    state.selectedConv = ev._conv;
  }
  if (ev._conv && ev._conv === state.selectedConv) {
    if (!(ev._seq && state.seenSeq.has(ev._seq))) {
      if (ev._seq) state.seenSeq.add(ev._seq);
      state.events.push(ev);
      render();
    }
  }
  scheduleConvRefresh();
  if (ev.event === "response") refreshGlobalStats();
}

function connectSSE() {
  // Only stream events newer than what the conversation list already accounts for.
  const es = new EventSource(`/events?since=${state.lastSeq}`);
  es.onopen = () => {
    const back = state.online === false;
    setOnline(true);
    pollLive();
    if (!back) return;
    // Fetch what came meanwhile. The open conversation too: the list may already have moved
    // state.lastSeq past events that this stream then leaves out.
    refreshConversations();
    if (state.selectedConv) selectConversation(state.selectedConv, state.followLatest);
    if (state.tab === "room") loadRooms();
    if (state.tab === "logs") loadNpmLogs();
  };
  es.onmessage = (msg) => {
    try { ingestEvent(JSON.parse(msg.data)); } catch (_) {}
  };
  es.onerror = () => {
    setOnline(false);
    // After an answer that isn't a stream the browser gives up; only a lost connection is retried.
    if (es.readyState === EventSource.CLOSED) setTimeout(connectSSE, 3000);
  };
}

let offlineTimer = null;
function setOnline(on) {
  if (state.online === on) return;
  state.online = on;
  if (!on) state.service = null;  // something else may answer next
  clearTimeout(offlineTimer);
  // Not at once: a restart of the service takes a moment.
  if (on) els.offlineBar.textContent = "";
  else offlineTimer = setTimeout(() => { els.offlineBar.textContent = t("offline"); }, 4000);
  updateLabels();
}

