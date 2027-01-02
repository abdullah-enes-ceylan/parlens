function countKPIs(eventsForStats) {
  let tokens = 0, cache = 0, errs = 0, cancelled = 0, elapsedSum = 0, elapsedN = 0;
  for (const ev of eventsForStats) {
    if (ev.event === "response") {
      if (typeof ev.tokens === "number") tokens += ev.tokens;
      if (typeof ev.cache_tokens === "number") cache += ev.cache_tokens;
      if (typeof ev.elapsed_s === "number") { elapsedSum += ev.elapsed_s; elapsedN += 1; }
    }
    if (isErrorEvent(ev)) errs += 1;
    else if (ev.event === "cancelled") cancelled += 1;
  }
  return { tokens, cache, errs, cancelled, elapsedSum, elapsedN };
}

// state.events holds only the selected conversation (loaded on demand), so the folder
// filter is applied server-side to the conversation list, not here.
function getFilteredEvents() {
  const q = state.search.trim().toLowerCase();
  return state.events.filter(ev => {
    if (state.kindFilter === "ERRORS" && !(isErrorEvent(ev) || ev.event === "cancelled")) return false;
    if (state.kindFilter === "FALLBACKS" && ev.event !== "fallback") return false;
    if (q) {
      const hay = `${ev.text || ""} ${ev.no_reply ? noReplyText(ev.no_reply) : ""} ${ev.folder || ""} ${ev.model || ""} ${ev.tool || ""} ${ev.conversation_id || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

// An MCP server also answers while the service is off (`service` is null until known).
function connectionState(online, service) {
  if (online === false) return "reconnecting";
  if (!online || service === null) return "connecting";
  return service ? "live" : "serviceOff";
}

function updateLabels() {
  // Browsers offer to translate by this; it must match the language actually shown.
  document.documentElement.lang = state.lang;
  updateTitle();
  const connection = connectionState(state.online, state.service);
  els.statusText.textContent = t(connection);
  els.statusPill.classList.toggle("offline", connection !== "live");
  els.statusPill.title = connection === "serviceOff" ? t("serviceOffHint") : "";
  if (els.offlineBar.textContent) els.offlineBar.textContent = t("offline");
  const short = state.theme === "chat";
  els.tabStream.textContent = t(short ? "tabStreamShort" : "tabStream");
  renderQuestionCount();
  els.tabLogs.textContent = t(short ? "tabLogsShort" : "tabLogs");
  updateHeading();
  renderThemes();
  renderQuota();
  renderUpdate();
  els.newRoomToggleBtn.textContent = t("newRoom");
  els.newRoomClose.title = t("close");
  els.newRoomClose.setAttribute("aria-label", t("close"));
  els.roomRenameBtn.textContent = t("roomRename");
  els.roomDeleteBtn.textContent = t("roomDelete");
  els.roomNameLbl.textContent = t("roomName");
  els.roomNameInput.placeholder = t("roomNamePh");
  els.roomFolderInput.placeholder = t("roomFolderPh");
  els.roomFolderLbl.textContent = t("roomFolder");
  roomSettingsSig = "";
  renderRoomSettings();
  els.createRoomBtn.textContent = t("create");
  els.roomSendLbl.textContent = t("send");
  els.roomSendBtn.setAttribute("aria-label", t("send"));
  els.segLabel.textContent = t("roomTo");
  els.roomAgentsLbl.textContent = t("roomAgents");
  els.sideAgentsLbl.textContent = t("roomAgents");
  renderRoomSide();
  renderRoomMembers();
  renderRoomPicks();
  els.roomInput.placeholder = t("roomInputPh");
  els.sidebarTitle.textContent = t(state.tab === "room" ? "tabRoom" : "conversations");
  els.themeBtn.textContent = t("themes");
  const searchPh = t({ stream: "searchPh", room: "searchRoomPh", logs: "searchLogPh" }[state.tab]);
  els.searchInput.placeholder = searchPh;
  els.filterBtnLbl.textContent = t("filter");
  els.folderLbl.textContent = t("folder");
  els.kindLbl.textContent = t("eventType");
  els.resetFiltersBtn.textContent = t("reset");
  els.exportBtnLbl.textContent = t("exportMd");
  els.autoScrollBtn.textContent = state.autoScroll ? t("autoScrollOn") : t("autoScrollOff");
  els.langBtn.textContent = state.lang.toUpperCase();
  for (const [el, key] of [
    [els.langBtn, "langTip"], [els.sidebarResizer, "resizerTip"], [els.roomMenuBtn, "roomMenu"],
  ]) { el.title = t(key); el.setAttribute("aria-label", t(key)); }
  syncMenuButton();
  els.themeBtn.title = t("themeTip");
  els.autoScrollBtn.title = t("autoScrollTip");
  els.autoScrollBtn.setAttribute("aria-pressed", String(state.autoScroll));
  els.searchInput.setAttribute("aria-label", searchPh);
  els.roomFeed.setAttribute("aria-label", t("tabRoom"));
  els.npmLogContent.setAttribute("aria-label", t("tabLogs"));
  els.roomTargetSeg.setAttribute("aria-label", t("roomTargets"));
  els.roomInput.setAttribute("aria-label", t("roomInputPh"));
  els.npmLogTabs.setAttribute("aria-label", t("tabLogs"));
  els.npmLogSelect.setAttribute("aria-label", t("tabLogs"));
  els.filterBtn.setAttribute("aria-label", t("filter"));
  els.exportBtn.setAttribute("aria-label", t("exportMd"));
  els.refreshLogBtn.textContent = t("refresh");
  if (els.copyLogBtn.dataset.label === undefined) els.copyLogBtn.textContent = t("copy");

  const curKind = state.kindFilter;
  setHtml(els.kindFilter, `
    <option value="ALL">${t("allKinds")}</option>
    <option value="ERRORS">${t("errorsOnly")}</option>
    <option value="FALLBACKS">${t("fallbacksOnly")}</option>
  `);
  els.kindFilter.value = curKind;

  const activeFilters = (state.folderFilter !== "ALL" ? 1 : 0) + (state.kindFilter !== "ALL" ? 1 : 0);
  els.filterCount.style.display = activeFilters ? "inline-flex" : "none";
  els.filterCount.textContent = String(activeFilters);
}

function renderFolderFilter() {
  const folders = state.convFolders;
  let html = `<option value="ALL">${t("allFolders")}</option>`;
  for (const f of folders) html += `<option value="${escHtml(f)}">${escHtml(f)}</option>`;
  setHtml(els.folderFilter, html);
  els.folderFilter.value = folders.includes(state.folderFilter) ? state.folderFilter : "ALL";
}

function renderKPIs(eventsForStats) {
  const { tokens, cache, errs, cancelled, elapsedSum, elapsedN } = countKPIs(eventsForStats);
  const denom = tokens + cache;
  const cachePct = denom > 0 ? ((cache / denom) * 100).toFixed(1) : "0.0";
  const average = elapsedN > 0 ? elapsedSum / elapsedN : 0;
  const allTime = state.globalStats ? ` · ${count(state.globalStats.total_tokens || 0)} ${t("totalAll")}` : "";
  const kpi = (value, label, tip, cls = "") =>
    `<div class="kpi ${cls}" title="${escHtml(tip)}"><span class="kpi-val">${escHtml(value)}</span><span class="kpi-label">${escHtml(t(label))}</span></div>`;
  setHtml(els.kpiGrid, kpi(count(tokens), "kpiTokens", `${cachePct}% ${t("kpiCache")}${allTime}`)
    + kpi(count(eventsForStats.length), "kpiMsgs", counted("sessions", state.convTotal))
    + kpi(seconds(average), "kpiLatency", `${state.runningJobsCount} ${t("kpiRunning")}`)
    + kpi(count(errs), "kpiErrors", `${cancelled} ${t("kpiCancelled")}`, errs ? "err" : ""));
  if (state.tab === "stream") els.sideStats.textContent = fill("sideStream", { t: count(tokens), s: seconds(average).split(" ")[0], n: count(errs) });
}

function fill(key, values) { return t(key).replace(/\{(\w+)\}/g, (_, k) => values[k]); }
function counted(key, n) { return fill(n === 1 ? `${key}One` : key, { n }); }  // "1 step", "2 steps"

function fmtConvDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay ? fmtTime(iso) : d.toLocaleDateString(locale(), {
    day: "2-digit", month: "short",
  });
}

function shortConvId(key) {
  return (key.startsWith("turn:") || key.startsWith("seq:")) ? t("newSession")
    : key.startsWith("ses_") ? key.slice(-4) : key.slice(0, 4);  // those begin with the time, so nearly the same
}

const TONES = 6;
function letterHtml(name) {
  const tone = [...String(name)].reduce((n, c) => (n * 31 + c.codePointAt(0)) >>> 0, 7) % TONES;
  return `<span class="conv-letter tone-${tone}" aria-hidden="true">${escHtml((String(name).trim()[0] || "?").toLocaleUpperCase(locale()))}</span>`;
}
function sideItem({ attr, id, selected, tip, name, letter, time, sub }) {
  return `
    <div class="conv-item ${selected ? "selected" : ""}" data-${attr}="${escHtml(id)}" title="${escHtml(tip || "")}" role="button" tabindex="0"${selected ? ' aria-current="true"' : ""}>
      ${letterHtml(letter)}<span class="conv-name">${escHtml(name)}</span><span class="conv-time">${time}</span><span class="conv-sub">${sub}</span>
    </div>
  `;
}

// Sidebar: the rooms in the room tab, else the conversations (lightweight summaries only).
function renderSidebar() {
  els.sessionCount.textContent = String(state.convTotal);
  if (state.tab === "room") { renderRoomList(); return; }
  const parts = state.convs.map(g => {
    const failed = g.errors ? `<span class="conv-err">${escHtml(fill("errCount", { n: g.errors }))}</span>` : "";
    return sideItem({
      attr: "conv", id: g.key, selected: state.selectedConv === g.key, tip: g.preview, letter: folderName(g.folder),
      name: `${folderName(g.folder)} · ${shortConvId(g.key)}`,
      time: `${failed ? `<span class="conv-err">${escHtml(fill("errCount", { n: g.errors }))} · </span>` : `<span class="conv-count">${g.count} · </span>`}${escHtml(fmtConvDate(g.last_ts))}`,
      sub: `${failed ? `${failed}, ` : ""}${escHtml(counted("msgCount", g.count))}`,
    });
  });
  if (state.convs.length < state.convTotal) {
    parts.push(`<div class="conv-more"><button class="btn sm ghost" id="showMoreConvBtn">${t("showMore")} (${state.convTotal - state.convs.length})</button></div>`);
  }
  updateHeading();
  patchList(els.convList, parts);
  els.convList.querySelectorAll(".conv-item").forEach(el => {
    el.onclick = () => {
      const isTop = !state.search.trim() && state.convs.length && state.convs[0].key === el.dataset.conv;
      selectConversation(el.dataset.conv, Boolean(isTop));
      if (state.tab !== "stream") switchTab("stream");
      setNavOpen(false);
    };
  });
  const moreBtn = document.getElementById("showMoreConvBtn");
  if (moreBtn) moreBtn.onclick = () => { state.convLimit += 10; refreshConversations(); };
}
function renderRoomList() {
  patchList(els.convList, state.rooms.map(rm => sideItem({
    attr: "room", id: rm.room_id, selected: rm.room_id === state.selectedRoom, tip: rm.folder, name: rm.name, letter: rm.name,
    time: `${openQuestions([rm]) ? `<span class="conv-asks" title="${escHtml(t("roomWaitsTip"))}">${escHtml(t("roomWaits"))}</span>` : escHtml(fmtConvDate(rm.updated_at || rm.created_at))}`,
    sub: escHtml(folderName(rm.folder)),
  })));
  els.convList.querySelectorAll(".conv-item").forEach(el => { el.onclick = () => openRoom(el.dataset.room); });
}

// The title above the messages, and a line about it: the folder, or who is writing in the room.
function updateHeading() {
  let title = t("tabLogs"), sub = state.npmLogs.length && state.selectedLog ? state.selectedLog : "", on = false;
  if (state.tab === "stream") {
    const conv = state.convs.find(g => g.key === state.selectedConv);
    title = conv ? `${folderName(conv.folder)} · ${shortConvId(conv.key)}` : state.selectedConv ? shortConvId(state.selectedConv) : t("conversations");
    sub = conv?.folder || "";
  } else if (state.tab === "room") {
    const busy = Object.keys(state.roomBusy).filter(id => state.roomBusy[id]);
    title = (state.selectedRoom && roomName()) || t("tabRoom");
    on = state.theme === "chat" && busy.length > 0;
    sub = on ? ta("writing", busy.map(agentName).join(", ")) : (state.selectedRoom && state.roomMeta?.folder) || "";
  }
  els.crumbText.textContent = title;
  els.crumbSub.textContent = sub;
  els.crumbSub.title = sub;
  els.crumbSub.classList.toggle("on", on);
}

function render() {
  updateLabels();
  renderFolderFilter();
  renderSidebar();

  if (state.loadingConv && !state.events.length) {
    renderKPIs([]);
    patchList(els.stream, [`<div class="empty"><p>${t("loadingConv")}</p></div>`]);
    return;
  }

  const completedTurns = new Set(
    state.events
      .filter(e => e.event === "response" || e.event === "error" || e.event === "cancelled")
      .map(e => e.turn_id).filter(Boolean)
  );

  const filtered = getFilteredEvents();
  renderKPIs(filtered);

  if (filtered.length === 0) {
    const why = state.loadError ? "notLoaded" : state.search.trim() || state.kindFilter !== "ALL" || state.folderFilter !== "ALL" ? "noMatches" : "";
    patchList(els.stream, [`<div class="empty">${why ? `<p>${t(why)}</p>` : `<h3>${t("emptyTitle")}</h3><p>${t("emptyBody")}</p>`}</div>`]);
    return;
  }

  const parts = [];
  for (const ev of filtered) {
    const isReq = ev.event === "request";
    const isFallback = ev.event === "fallback";
    const isCancel = ev.event === "cancelled";
    const isErr = isErrorEvent(ev);
    const agent = agentOf(ev);
    const cls = isReq ? "caller" : (isFallback ? "fallback" : ((isErr || isCancel) ? "error" : "agent"));
    const name = isReq ? escHtml(callerName(ev))
      : isFallback ? t("bridgeFallback")
      : escHtml(isCancel ? ta("agentCancelled", agent.name) : isErr ? ta("agentError", agent.name) : agent.name);

    const info = [];
    if (ev.tool) info.push(badge(ev.tool));
    if (isReq) {
      if (ev.caller_model) info.push(badge(ev.caller_model));
      const model = ev.model && ev.model !== "default" && ev.model !== "varsayılan" ? ev.model : "";
      info.push(badge(`${t("target")}: ${[agent.name, model].filter(Boolean).join(" · ")}`, "", t("targetTip")));
      if (ev.effort) info.push(badge(`${t("settingNames").effort}: ${ev.effort}`, "", t("effortTip")));
    } else if (ev.model) {
      info.push(badge(ev.model));
    }
    if (typeof ev.steps === "number" && ev.steps > 0) info.push(badge(counted("stepsDone", ev.steps)));
    if (ev.conversation_id) {
      info.push(`<span class="badge clickable" title="${escHtml(t("copyIdTip"))}" data-act="copy-id" role="button" tabindex="0" data-id="${escHtml(ev.conversation_id)}">${escHtml(ev.conversation_id.slice(0, 8))}</span>`);
    }
    const flags = [];
    if (ev.status && ev.status !== "SUCCESS") flags.push(badge(ev.status, "err"));
    if (ev.refused) flags.push(badge(t("refused"), "wait", `${t("refusedTip")} ${ev.refused}`));
    const facts = [];
    if (typeof ev.elapsed_s === "number") facts.push(seconds(ev.elapsed_s));
    if (typeof ev.tokens === "number") facts.push(`${count(ev.tokens)} ${t("tokens")}`);

    const rawText = ev.no_reply ? noReplyText(ev.no_reply) : String(ev.text || "");
    const isLong = rawText.length > 1400;
    const isCollapsed = isLong && state.collapsedCards.has(ev._seq);
    const kind = isReq ? callerKind(ev) : agent.logo;
    parts.push(messageHtml({
      cls: `${isFallback ? "msg-note" : `${isReq ? "side-r" : "side-l"} from-${kind}`}${isErr || isCancel ? " failed" : ""}`,
      mark: roleMark(cls, kind), name, nameTip: isReq ? callerTip(ev) : "", ts: ev.ts,
      facts, flags, info, infoKey: `e${ev._seq}`, copy: "copy-event", seq: ev._seq,
      body: cachedMarkdown(ev, rawText), bodyCls: isCollapsed ? "collapsed" : "",
      more: isLong ? `<button class="more-btn" data-act="collapse" data-seq="${escHtml(ev._seq)}">${isCollapsed ? t("expand") : t("collapse")}</button>` : "",
      files: filesHtml(ev.files),
    }));

    if (isReq && ev.turn_id && !completedTurns.has(ev.turn_id)) {
      if (isNoReply(ev)) {
        // No bridge process is running this call any more, yet no reply was recorded.
        parts.push(`<article class="card msg-note"><div class="card-body">${t("noReply")}</div></article>`);
        continue;
      }
      parts.push(pendingHtml({
        agent: agent.name, logo: agent.logo, attrs: ` data-pending-ts="${escHtml(ev.ts)}" data-turn="${escHtml(ev.turn_id)}"`,
        button: ev.job_id ? `<button class="btn sm destructive" data-act="cancel-job" data-job="${escHtml(ev.job_id)}">${t("cancelJob")}</button>` : "",
      }));
    }
  }

  const changed = patchList(els.stream, parts);
  updatePendingTimers();
  if (changed) followStream();
}
function followStream() {
  if (state.tab === "stream" && state.autoScroll && !hasSelectionIn(els.stream)) els.contentScroll.scrollTop = els.contentScroll.scrollHeight;
}

// An agent that is still working on its answer.
function pendingHtml({ agent, logo, attrs, button }) {
  const mark = roleMark("agent", logo);
  const [before, after] = t("working").split("{a}");
  return `
    <article class="card pending side-l from-${logo}"${attrs}>
      <span class="avatar" aria-hidden="true">${mark}</span>
      <span class="role" translate="no">${mark}<span><span class="suffix">${escHtml(before)}</span>${escHtml(agent)}<span class="suffix">${escHtml(after)}</span></span><span class="run" aria-hidden="true"></span></span>
      <div class="card-body live" translate="no" aria-live="off">${t("waiting")}</div>
      ${button}
    </article>
  `;
}

function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60), s = sec % 60;
  return m < 60 ? `${m}m ${s}s` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

// A pending request counts as "no reply" only when no bridge process reports it running:
// never seen running and older than 15s, or gone from the live list for 6s (grace period
// for the reply line to reach the viewer after the run ends).
function isNoReply(ev) {
  if (!state.live.available || !state.live.fetchedAt || state.live.byTurn.has(ev.turn_id)) return false;
  const seenAt = state.liveSeen.get(ev.turn_id);
  if (seenAt !== undefined) return Date.now() - seenAt > 6000;
  return (Date.now() - new Date(ev.ts).getTime()) / 1000 > 15;
}

function updatePendingTimers() {
  const cards = [...els.stream.querySelectorAll(".card.pending")];
  // A pending card whose run has ended without a reply: switch it to the "no reply" card.
  if (cards.some(card => isNoReply({ turn_id: card.dataset.turn, ts: card.dataset.pendingTs }))) { render(); return; }
  const sinceFetch = state.live.fetchedAt ? (Date.now() - state.live.fetchedAt) / 1000 : 0;
  for (const card of cards) {
    const run = state.live.byTurn.get(card.dataset.turn);
    showLive(card.querySelector(".live"), run, (Date.now() - new Date(card.dataset.pendingTs).getTime()) / 1000, run ? run.idle_s + sinceFetch : 0);
  }
}
setInterval(updatePendingTimers, 1000);

async function pollLive() {
  try {
    const r = await fetch("/api/live");
    if (!r.ok) return;
    const data = await r.json();
    const before = [...state.live.byTurn.keys()].sort().join(",");
    state.live = {
      available: Boolean(data.available),
      byTurn: new Map((data.runs || []).map(x => [x.turn_id, x])),
      fetchedAt: Date.now(),
    };
    els.tabLogs.hidden = data.npm_logs === false && state.tab !== "logs";  // most people never use npm here
    if (state.service !== data.service) {
      state.service = data.service;
      updateLabels();
    }
    for (const id of state.live.byTurn.keys()) state.liveSeen.set(id, state.live.fetchedAt);
    if (state.liveSeen.size > 500) state.liveSeen = new Map([...state.liveSeen].slice(-200));
    // The set of running calls changed (compare ids, not counts: one may end as another starts).
    if ([...state.live.byTurn.keys()].sort().join(",") !== before) render();
    else updatePendingTimers();
  } catch (_) {}
}
setInterval(pollLive, 3000);

// Folder permission requests from any bridge. Drawn only when the set changes, so a click
// never lands on a button that was just replaced.
let permissionSig = "";
let permissionCount = 0;
function updateTitle() {
  const n = permissionCount + openQuestions(state.rooms);
  document.title = (n ? `(${n}) ` : "") + `Parlens · ${t("pageTitle")}`;
}
let permissionDrawnAt = 0;
async function pollPermissions() {
  let requests;
  try {
    const r = await fetch("/api/permissions");
    if (!r.ok) return;
    requests = (await r.json()).requests || [];
  } catch (_) { return; }
  const sig = state.lang + requests.map(q => q.id).join(",");
  if (sig === permissionSig) return;
  permissionSig = sig;
  permissionDrawnAt = Date.now();
  permissionCount = requests.length;
  updateTitle();
  const html = requests.map(q => `
    <div class="perm">
      <div class="perm-text">
        <span class="role from-${callerKind(q)}">${roleMark("caller", callerKind(q))}${escHtml(callerName(q))}</span>
        ${escHtml(t("permAsk"))}
        <code>${escHtml(q.folder)}</code>
        <div class="perm-note">${escHtml(t("permNote"))}</div>
      </div>
      <div class="perm-actions">
        <button class="btn sm primary" data-act="permission" data-id="${escHtml(q.id)}" data-decision="session">${escHtml(t("permSession"))}</button>
        ${q.can_save ? `<button class="btn sm" data-act="permission" data-id="${escHtml(q.id)}" data-decision="always">${escHtml(t("permAlways"))}</button>` : ""}
        <button class="btn sm destructive" data-act="permission" data-id="${escHtml(q.id)}" data-decision="deny">${escHtml(t("permDeny"))}</button>
      </div>
    </div>`).join("");
  els.permissionBar.innerHTML = html;
}
setInterval(pollPermissions, 2000);
pollPermissions();

async function answerPermission(btn) {
  // A card just moved into this place: this click was meant for the one before it.
  if (Date.now() - permissionDrawnAt < 500) return;
  const box = btn.closest(".perm");
  box.querySelectorAll("button").forEach(b => { b.disabled = true; });
  const { error, code } = await post(`/api/permissions/${encodeURIComponent(btn.dataset.id)}`, { decision: btn.dataset.decision });
  if (error && code !== "permission_gone") {
    box.querySelector(".perm-note").textContent = error;
    box.querySelectorAll("button").forEach(b => { b.disabled = false; });
    return;
  }
  permissionSig = "";
  pollPermissions();
}

async function pollJobs() {
  try {
    const r = await fetch("/api/jobs");
    if (!r.ok) return;
    const jobs = await r.json();
    const running = jobs.filter(j => j.status === "RUNNING").length;
    if (running !== state.runningJobsCount) {
      state.runningJobsCount = running;
      render();
    }
  } catch (_) {}
}
setInterval(pollJobs, 3000);

