// --- Room settings bar (per-agent model, effort, mode) ------------------------

const AGY_LEVEL_RE = /^(.+)-(none|low|medium|high|xhigh|max)$/;
const LEVEL_ORDER = ["none", "low", "medium", "high", "xhigh", "max"];

function agyBase(model) {
  const m = AGY_LEVEL_RE.exec(String(model || ""));
  return m ? m[1] : String(model || "");
}

function pickLevel(levels, wanted) {
  if (!levels.length) return null;
  if (levels.includes(wanted)) return wanted;
  if (levels.includes("medium")) return "medium";
  return levels[Math.floor(levels.length / 2)];
}

function optionTags(items, current) {
  // items: [{value, label, disabled}]; the current value is kept even if the list lost it.
  const list = items.slice();
  if (current && !list.some(i => i.value === current)) list.unshift({ value: current, label: current });
  return list.map(i =>
    `<option value="${escHtml(i.value)}"${i.value === current ? " selected" : ""}${i.disabled ? " disabled" : ""}>${escHtml(i.label)}</option>`
  ).join("");
}

// Free models have tight limits, and some learn from what they are sent. (Big Pickle doesn't say so in its name.)
const FREE_MODEL_RE = /(?:^|[-_:/ ])free(?:$|[#:])|\/big-pickle\b/i;
const MANY_MODELS = 15;  // from here on the list gets a search box

// The <option>s for a list of model ids, grouped by provider where they name one ("provider/model").
// `find`: only the ones with all these words. `none`: the label for no model, if that is possible.
function modelTags(models, current, find = "", none = null) {
  const words = find.toLowerCase().split(/\s+/).filter(Boolean);
  const all = current && !models.includes(current) ? [current, ...models] : models;  // the current one always stays
  const found = models.filter(m => words.every(w => m.toLowerCase().includes(w)));
  const tag = (value, label) => `<option value="${escHtml(value)}"${value === current ? " selected" : ""}>${escHtml(label)}</option>`;
  const groups = new Map();
  for (const m of all) {
    if (m !== current && !found.includes(m)) continue;
    const at = m.indexOf("/");
    const group = at > 0 ? m.slice(0, at) : "";
    groups.set(group, (groups.get(group) || "") + tag(m, m.slice(at > 0 ? at + 1 : 0)));
  }
  return (none === null ? "" : tag("", none)) +
    [...groups].map(([group, tags]) => group ? `<optgroup label="${escHtml(group)}">${tags}</optgroup>` : tags).join("") +
    (words.length && !found.length ? `<option disabled>${escHtml(t("noMatches"))}</option>` : "");
}
// "gemini-4-neon" and "openrouter/qwen/qwen3" are too long for a line with the agent's name; the menu has them in full.
function shortModel(model) {
  return model.replace(/^[^/]+\//, "").replace(/^(gemini-(\d[\d.]*-)?|claude-)(?=[a-z])/, "");
}

// An agent's list of models can fail once; the server asks again after a while.
const listMissing = (options) => Object.values(options || {}).some(o => o?.available && o.models && !o.models.length);
async function loadRoomOptions(refresh = false) {
  if (state.roomOptionsLoading) return;
  if (state.roomOptions && !refresh && !listMissing(state.roomOptions)) return;
  state.roomOptionsLoading = true;
  roomSettingsSig = "";
  renderRoomSettings();
  try {
    const r = await fetch(refresh ? "/api/room-options?refresh=1" : "/api/room-options");
    if (r.ok) state.roomOptions = await r.json();
  } catch (_) {
  } finally {
    state.roomOptionsLoading = false;
    roomSettingsSig = "";
    renderRoomSettings();
  }
}

// The members of the open room, and what the server says about every agent it knows.
function roomMembers() { return (state.roomMeta && state.roomMeta.members) || []; }
function agentName(id) { return (AGENTS[id] || { name: String(id) }).name; }
function agentMark(id) { return roleMark("agent", (AGENTS[id] || { logo: "other" }).logo); }
function agentInstalled(id) { return ((state.roomCaps.agents || []).find(a => a.id === id) || {}).installed !== false; }
function agentWarning(id) {
  if (agentInstalled(id)) return "";
  return id === "claude" ? t("roomClaudeDesktop") : ta("roomNoCli", agentName(id));
}

// The buttons that choose who a message is for.
let roomMembersSig = "";
// The message box is as high as its text, up to its max-height; most browsers do that by themselves.
function sizeRoomInput() {
  if (CSS.supports("field-sizing", "content")) return;
  els.roomInput.style.height = "auto";
  els.roomInput.style.height = `${els.roomInput.scrollHeight + 2}px`;  // with its border
}
function renderRoomMembers() {
  sizeRoomInput();  // called whenever the text changes
  const members = roomMembers();
  if (state.roomTarget !== "all" && state.roomTarget !== "none" && !members.includes(state.roomTarget)) {
    state.roomTarget = members[0] || "";
  }
  const typed = typedTargets(els.roomInput.value);
  const goesTo = typed && state.roomTarget !== "none" ? typed : null;
  const active = (id) => goesTo ? goesTo.includes(id) : id === state.roomTarget;
  const sig = JSON.stringify([state.lang, state.selectedRoom, members, state.roomCaps.agents, state.roomTarget, typed]);
  if (sig === roomMembersSig) return;
  roomMembersSig = sig;
  if (!members.length) {
    setHtml(els.roomTargetSeg, "");
    els.roomHint.textContent = "";
    return;
  }
  const targets = [["all", t("everyone")], ...members.map(id => [id, agentName(id)]), ["none", t("roomNote")]];
  setHtml(els.roomTargetSeg, targets.map(([id, label]) =>
    `<button data-target="${escHtml(id)}" aria-pressed="${active(id)}" class="${active(id) ? "active" : ""}"` +
    `${id === "none" ? ` title="${escHtml(t("roomNoteHint"))}"` : ""}>${escHtml(label)}</button>`
  ).join(""));
  els.roomTargetSeg.querySelectorAll("button").forEach(b => {
    b.onclick = () => { state.roomTarget = b.dataset.target; renderRoomMembers(); };
  });
  const absent = (goesTo || []).filter(id => id !== "all" && !members.includes(id));
  els.roomHint.textContent = absent.length ? ta("roomAbsent", absent.map(agentName).join(", "))
    : goesTo ? ta("roomTyped", goesTo.map(id => id === "all" ? "@all" : agentName(id)).join(", "))
    : state.roomTarget === "none" ? t(typed ? "roomTypedNote" : "roomNoteHint") : "";
}

// The agents (or ["all"]) named with @ in a message; null if there are none. The same rules as
// resolve_targets in room.py, which decides: this only shows it while the user types.
const MENTION_RE = /(?<![\p{L}\p{N}_])@(all|herkes|both|ikisi|agy|antigravity|gemini|claude|codex|opencode)(?![\p{L}\p{N}_'’]|[.-][\p{L}\p{N}_])/giu;
function typedTargets(text) {
  const names = [...text.matchAll(MENTION_RE)].map(m => m[1].toLowerCase());
  if (!names.length) return null;
  if (names.some(n => ["all", "herkes", "both", "ikisi"].includes(n))) return ["all"];
  return [...new Set(names.map(n => n === "antigravity" || n === "gemini" ? "agy" : n))];
}
els.roomInput.addEventListener("input", () => renderRoomMembers());

async function changeRoomMember(agent, member) {
  const room = state.selectedRoom;
  if (!room) return;
  const { error } = await post(roomPath(room, "members"), { agent, member });
  if (error) notify(error);
  await loadRoomMessages();
  renderRoomFeed(true);
}

// The agents for a new room: the installed ones of the usual two, unless the user chooses others.
function renderRoomPicks() {
  const agents = state.roomCaps.agents || [];
  if (!state.roomPicks && agents.length) {
    const usable = agents.filter(a => a.installed).map(a => a.id);
    const usual = usable.filter(id => id === "agy" || id === "claude");
    state.roomPicks = new Set(usual.length >= 2 ? usual : usable.slice(0, 2));
  }
  const picks = state.roomPicks || new Set();
  setHtml(els.roomAgentPicks, agents.map(a => {
    const can = a.installed || a.id === "claude";
    const note = a.installed ? "" : ` (${t("roomNotInstalled")})`;
    return `<button type="button" class="member pick" data-agent="${escHtml(a.id)}" aria-pressed="${picks.has(a.id)}"` +
      `${can ? "" : " disabled"} title="${escHtml(agentWarning(a.id))}">${agentMark(a.id)}${escHtml(agentName(a.id) + note)}</button>`;
  }).join("") + (picks.size < 2 ? `<span class="note">${escHtml(t("roomAgentsMin"))}</span>` : ""));
  els.createRoomBtn.disabled = picks.size < 2;
  els.roomAgentPicks.querySelectorAll("button").forEach(b => {
    b.onclick = () => {
      if (!picks.delete(b.dataset.agent)) picks.add(b.dataset.agent);
      renderRoomPicks();
    };
  });
}

let roomSettingsSig = "";
function renderRoomSettings() {
  const box = els.roomSettings;
  if (!box) return;
  const meta = state.roomMeta;
  const opts = state.roomOptions;
  const sig = JSON.stringify([state.lang, meta && meta.room_id, meta && meta.agents, roomMembers(), state.roomCaps.agents, !!opts, state.roomOptionsLoading, state.roomOpenAgent]);
  if (sig === roomSettingsSig) return;
  // Don't rebuild while the user has a menu open.
  if (box.contains(document.activeElement) && ["SELECT", "INPUT"].includes(document.activeElement.tagName)) return;
  roomSettingsSig = sig;
  if (!meta || !meta.agents) { box.hidden = true; box.innerHTML = ""; return; }
  box.hidden = false;
  const reload = `<button class="btn sm ghost" data-reload="1">${escHtml(t("roomRefreshModels"))}</button>`;
  const modeLabels = t("roomModeLabels");
  const modeItems = (opts?.modes || []).map(m => ({ value: m, label: (modeLabels && modeLabels[m]) || m }));

  const agySelects = (cur) => {
    const fams = opts?.agy?.families || [];
    const base = agyBase(cur.model);
    const fam = fams.find(f => f.base === base);
    const levels = fam ? fam.levels : [];
    const level = levels.length ? (cur.effort || pickLevel(levels, null)) : "";
    return {
      model: optionTags(fams.map(f => ({
        value: f.base, label: f.blocked ? `${f.label} (${t("roomModelBlocked")})` : f.label, disabled: f.blocked,
      })), base),
      effort: levels.length ? optionTags(levels.map(l => ({ value: l, label: l })), level) : `<option>—</option>`,
      noModel: !opts?.agy?.available, noEffort: !levels.length, noMode: false,
    };
  };
  const otherSelects = (id, cur) => {
    const o = opts?.[id] || {};
    // Claude always has a model here; another agent may run its own default one, or wait until one is chosen.
    const none = id === "claude" || (o.needs_model && cur.model) ? null : t(o.needs_model ? "roomModelChoose" : "roomModelDefault");
    const efforts = o.efforts || [];
    return {
      model: modelTags(o.models || [], cur.model || "", state.modelFind[id], none), many: (o.models || []).length > MANY_MODELS, none,
      effort: efforts.length || !o.available ? optionTags(efforts.map(e => ({ value: e, label: e })), cur.effort || "") : `<option>—</option>`,
      noModel: !o.available, noEffort: !o.available || !efforts.length, noMode: !o.available,
    };
  };
  const members = roomMembers();
  const names = t("settingNames");
  const rows = members.map(id => {
    const cur = meta.agents[id] || {};
    const open = state.roomOpenAgent === id;
    const mustChoose = opts?.[id]?.needs_model && !cur.model;
    const warning = agentWarning(id) || (mustChoose ? ta("roomNeedsModel", agentName(id)) : "");
    const model = (id === "agy" ? agyBase(cur.model) : cur.model) || t(mustChoose ? "roomModelChoose" : "roomModelDefault");
    // In parts, so that a long name of a model is cut and never what the agent may do.
    const mode = mustChoose ? "" : (state.theme === "plain" ? " · " : ", ") + (t("roomModeShort")[cur.mode] || cur.mode);
    const now = shortModel(model) + mode;
    const head = `<button class="rs-btn" data-agent="${escHtml(id)}" data-id="open" aria-expanded="${open}" aria-label="${escHtml(`${agentName(id)}: ${now}`)}" title="${escHtml(warning || now)}">` +
      `<span class="rs-mark">${agentMark(id)}</span><span class="rs-name">${escHtml(agentName(id))}</span><span class="rs-now">${warning ? '<span class="rs-warn">⚠ </span>' : ""}<span class="rs-model">${escHtml(shortModel(model))}</span><span class="rs-mode">${escHtml(mode)}</span></span></button>`;
    if (!open) return `<div class="rs-agent">${head}</div>`;
    let fields = `<span class="note">${escHtml(t(state.roomOptionsLoading ? "roomSettingsLoading" : "roomOptionsFailed"))}</span>`;
    if (opts) {
      const sel = id === "agy" ? agySelects(cur) : otherSelects(id, cur);
      const field = (name, items, off) => `<label class="field"><span class="note">${escHtml(names[name])}</span>` +
        `<select class="select" data-agent="${escHtml(id)}" data-field="${name}"${off ? " disabled" : ""}>${items}</select></label>`;
      const find = sel.many ? `<input class="room-input" type="search" data-agent="${escHtml(id)}" data-field="find" autocomplete="off" spellcheck="false"` +
        ` placeholder="${escHtml(t("roomModelFind"))}" aria-label="${escHtml(t("roomModelFind"))}" value="${escHtml(state.modelFind[id] || "")}">` : "";
      const free = FREE_MODEL_RE.test(cur.model || "") ? `<span class="note warn">${escHtml(t("roomModelFree"))}</span>` : "";
      fields = find + field("model", sel.model, sel.noModel) + free + field("effort", sel.effort, sel.noEffort) + field("mode", optionTags(modeItems, cur.mode), sel.noMode) +
        `<span class="note">${escHtml(sel.noModel && id === "claude" ? t("roomSettingsDesktop") : warning || t("roomSettingsHint"))}</span>`;
    }
    const leave = members.length > 2
      ? `<button class="btn sm" data-agent="${escHtml(id)}" data-id="leave" title="${escHtml(ta("roomLeave", agentName(id)))}">${escHtml(t("roomLeaveBtn"))}</button>` : "";
    return `<div class="rs-agent">${head}<div class="rs-panel">${fields}<div class="rs-end">${leave}${reload}</div></div></div>`;
  });
  const others = (state.roomCaps.agents || []).filter(a => !members.includes(a.id) && (a.installed || a.id === "claude"));
  if (others.length) rows.push(`<div class="rs-join">${others.map(a =>
    `<button class="btn sm" data-agent="${escHtml(a.id)}" data-id="join" title="${escHtml(ta("roomJoin", agentName(a.id)))}">+ ${escHtml(agentName(a.id))}</button>`).join("")}</div>`);

  keepFocus(box, () => { box.innerHTML = rows.join(""); });
  box.querySelectorAll("select[data-agent]").forEach(sel => { sel.onchange = () => onRoomSettingChange(sel); });
  box.querySelectorAll("input[data-field=find]").forEach(input => {
    input.oninput = () => {  // only the menu below it changes: the box keeps the focus
      const id = input.dataset.agent;
      state.modelFind[id] = input.value;
      const { model } = otherSelects(id, meta.agents[id] || {});
      input.parentElement.querySelector("select[data-field=model]").innerHTML = model;
    };
  });
  box.querySelectorAll("button[data-id]").forEach(b => {
    b.onclick = () => b.dataset.id === "open" ? openAgent(state.roomOpenAgent === b.dataset.agent ? "" : b.dataset.agent)
      : changeRoomMember(b.dataset.agent, b.dataset.id === "join");
  });
  box.querySelectorAll("button[data-reload]").forEach(b => { b.onclick = () => loadRoomOptions(true); });
}
function openAgent(id) {
  if (state.roomOpenAgent === id) return;
  state.roomOpenAgent = id;
  renderRoomSettings();
}
// As chips above the messages, the settings lie over the page: a click elsewhere closes them.
document.addEventListener("click", (e) => {
  if (state.roomOpenAgent && els.agentBar.contains(els.roomSettings) && !e.composedPath().includes(els.roomSettings)) openAgent("");
});

// The column beside a room: what its agents changed, and its numbers.
const SIDE_FILES = 12;
function renderRoomSide() {
  const msgs = state.roomMessages;
  const files = new Map();
  for (const m of msgs) for (const [kind, sign] of FILE_SIGNS) for (const name of m.files?.[kind] || []) {
    files.delete(name);  // the last change counts, and comes last
    files.set(name, sign);
  }
  const list = [...files].reverse();
  els.sideFiles.hidden = !list.length;
  setHtml(els.sideFiles, `<h2>${escHtml(fill(list.length === 1 ? "filesOne" : "filesMany", { n: list.length }))}</h2><ul title="${escHtml(t("filesTip"))}">` +
    list.slice(0, SIDE_FILES).map(([name, sign]) => fileItem(`${sign} ${name}`)).join("") +
    (list.length > SIDE_FILES ? `<li>${escHtml(fill("filesMore", { n: list.length - SIDE_FILES }))}</li>` : "") + "</ul>");
  const timed = msgs.filter(m => typeof m.elapsed_s === "number" && m.sender !== "system");
  const average = timed.length ? timed.reduce((n, m) => n + m.elapsed_s, 0) / timed.length : 0;
  const tokens = msgs.reduce((n, m) => n + (typeof m.tokens === "number" ? m.tokens : 0), 0);
  const stat = (value, key) => `<div class="side-stat"><b>${escHtml(value)}</b><span>${escHtml(t(key))}</span></div>`;
  setHtml(els.sideRoom, `<h2>${escHtml(t("thisRoom"))}</h2><div class="side-stats-list">${stat(count(msgs.length), "kpiMsgs")}${stat(count(tokens), "kpiTokens")}${stat(seconds(average), "kpiLatency")}</div>`);
  if (state.tab === "room") els.sideStats.textContent = state.roomMeta ? fill("sideRoom", { t: count(tokens), s: seconds(average).split(" ")[0] }) : "";
}

async function onRoomSettingChange(sel) {
  const meta = state.roomMeta;
  if (!meta) return;
  const agent = sel.dataset.agent;
  const field = sel.dataset.field;
  const body = { agent };
  if (agent === "agy" && (field === "model" || field === "effort")) {
    const fams = (state.roomOptions && state.roomOptions.agy && state.roomOptions.agy.families) || [];
    const cur = meta.agents.agy || {};
    const base = field === "model" ? sel.value : agyBase(cur.model);
    const fam = fams.find(f => f.base === base);
    const levels = fam ? fam.levels : [];
    const level = field === "effort" ? sel.value : pickLevel(levels, cur.effort);
    body.model = level ? `${base}-${level}` : base;
  } else {
    body[field] = sel.value;
  }
  sel.blur();  // the bar is not redrawn while one of its menus has the focus
  const { error } = await post(roomPath(meta.room_id, "settings"), body);
  roomSettingsSig = "";
  await loadRoomMessages();
  renderRoomFeed(true);
  if (error) notify(error);
  else if (document.activeElement === document.body) {
    els.roomSettings.querySelector(`select[data-agent="${agent}"][data-field="${field}"]`)?.focus();
  }
}

// A bridge's fallback viewer has no rooms (they run in the Parlens service).
function setRoomsAvailable(on) {
  state.roomsAvailable = on;
  const composer = document.querySelector("#roomSection .composer");
  if (composer) composer.style.display = on ? "" : "none";
  els.newRoomToggleBtn.disabled = !on;
  if (!on) openRoomForm(false);
}
function openRoomForm(open) {
  els.newRoomForm.classList.toggle("open", open);
  els.newRoomToggleBtn.setAttribute("aria-expanded", String(open));
}
// What was typed stays, for a form closed by mistake.
function closeRoomForm() {
  openRoomForm(false);
  const hidden = NARROW.matches || els.sidebar.classList.contains("collapsed");  // the button is in the menu
  (hidden ? els.toggleSidebarBtn : els.newRoomToggleBtn).focus();
}

// Instead of the messages, when the rooms can't be shown.
function roomFeedError(error) {
  roomFeedSig = "";
  patchList(els.roomFeed, [`<div class="empty"><h3>${t("tabRoom")}</h3><p style="overflow-wrap:anywhere">${escHtml(error)}</p></div>`]);
}

let roomsAsked = 0;
async function loadRooms() {
  loadRoomOptions();
  roomsAsked++;
  try {
    const r = await fetch("/api/rooms");
    if (!r.ok) {
      roomFeedError(errorText(await r.json(), r.status));
      return;
    }
    const data = await r.json();
    state.roomCaps = data.capabilities || state.roomCaps;
    state.rooms = data.rooms || [];
    setRoomsAvailable(data.rooms_available !== false);
    renderQuestionCount();
    renderRoomPicks();
    if (!els.roomFolderInput.value && state.roomCaps.allowed_roots?.length) {
      els.roomFolderInput.value = state.roomCaps.allowed_roots[0];
    }
    if (!state.rooms.length) {
      showRoom(null);
      state.roomMessages = [];
      state.roomMeta = null;
      roomChanged();
      return;
    }
    if (!state.selectedRoom || !state.rooms.some(rm => rm.room_id === state.selectedRoom)) {
      showRoom(state.rooms[0].room_id);
    }
    renderSidebar();
    await loadRoomMessages();
  } catch (_) { if (!state.roomMessages.length) roomFeedError(t("notReached")); }
}

async function loadRoomMessages() {
  const room = state.selectedRoom;
  if (!room) return;
  try {
    // Only what is new since the last poll; everything when another room was opened.
    const known = state.roomMeta && state.roomMeta.room_id === room ? state.roomMessages : [];
    const since = known.length ? known[known.length - 1]._seq : 0;
    const r = await fetch(`/api/rooms/${encodeURIComponent(room)}/messages?since_seq=${since}`);
    if (r.status === 404 && state.selectedRoom === room) {  // deleted, maybe in another window
      showRoom(null);
      loadRooms();
      return;
    }
    if (!r.ok) {
      if (state.selectedRoom === room) roomFeedError(errorText(await r.json(), r.status));
      return;
    }
    const data = await r.json();
    if (state.selectedRoom !== room) return;  // another room was opened meanwhile
    const have = state.roomMeta && state.roomMeta.room_id === room ? state.roomMessages : [];
    const last = have.length ? have[have.length - 1]._seq : 0;  // a parallel poll may have been faster
    if (since > last) return;
    state.roomMessages = have.concat((data.messages || []).filter(m => m._seq > last));
    state.roomBusy = (data.room && data.room.busy) || {};
    state.roomMeta = data.room || null;
    const listed = state.rooms.findIndex(rm => rm.room_id === room);
    if (listed >= 0 && data.room) state.rooms[listed] = { ...state.rooms[listed], ...data.room };
    renderQuestionCount();
    roomChanged();
    updateRoomLive();
  } catch (_) {}
}
// The text that was typed but not sent stays with its room.
const roomDrafts = new Map();
function showRoom(id) {
  if (id === state.selectedRoom) return;
  if (state.selectedRoom) roomDrafts.set(state.selectedRoom, els.roomInput.value);
  state.selectedRoom = id;
  els.roomInput.value = roomDrafts.get(id) || "";
  renderRoomMembers();
}
// Draws everything about the open room; each part only if it changed.
function roomChanged() {
  if (state.tab !== "room") return;
  placeParts();
  renderSidebar();
  updateHeading();
  renderRoomMembers();
  renderRoomSettings();
  renderRoomSide();
  renderRoomFeed();
}
async function openRoom(id) {
  setNavOpen(false);
  if (id === state.selectedRoom) return;
  showRoom(id);
  state.roomOpenAgent = "";
  renderSidebar();
  await loadRoomMessages();
  renderRoomFeed(true);
}

// A question of an agent (questions.py). The words are the agent's, so it stands in its message, and a
// button shows exactly what it sends. Only the newest one of an agent can be answered.
// Without the blocks at its end that are shown in another way.
function textShown(m) {
  const at = [m.question && "```question", m.decisions && "```decision"].filter(Boolean).map(b => m.text.lastIndexOf(b)).filter(n => n >= 0);
  return at.length ? m.text.slice(0, Math.min(...at)).trimEnd() : m.text;
}
// What an agent wrote to DECISIONS.md with this message (decisions.py). The user can take it back.
function decisionsHtml(m) {
  const now = state.roomMeta && state.roomMeta.decisions, there = d => !now || now.includes(d);  // none: it can't be read right now
  const plain = d => escHtml(d.replace(/ \([^()]*, \d{4}-\d\d-\d\d\)$/, ""));  // who and when stands above the message
  return (m.decisions || []).map((d, i) => there(d)
    ? `<div class="room-decision"><span><b>${escHtml(t("roomDecided"))}</b> ${plain(d)}</span>
        <button class="btn" data-act="undecide" data-msg="${escHtml(m.id)}" data-index="${i}" title="${escHtml(t("roomUndecideTip"))}">${escHtml(t("roomUndecide"))}</button></div>`
    : `<div class="room-decision gone"><span><b>${escHtml(t("roomUndecided"))}</b> <s>${plain(d)}</s></span></div>`).join("");
}
function questionHtml(m, agent) {
  const q = m.question;
  if (!q) return "";
  const open = ((state.roomMeta && state.roomMeta.questions) || {})[agent] === m.id;
  const options = q.options.map((o, i) => open
    ? `<button class="btn" data-act="answer" data-msg="${escHtml(m.id)}" data-option="${i}">${escHtml(o)}</button>`
    : `<li>${escHtml(o)}</li>`).join("");
  return `<div class="room-question${open ? " open" : ""}">
    <div class="rq-who">${escHtml(ta(open ? "roomAsks" : "roomAsked", agentName(agent)))}</div>
    <p class="rq-text">${escHtml(q.text)}</p>
    ${open ? `<div class="rq-options" role="group" aria-label="${escHtml(q.text)}">${options}</div>` : `<ul class="rq-options">${options}</ul>`}
  </div>`;
}
const openQuestions = rooms => rooms.reduce((n, rm) => n + Object.keys(rm.questions || {}).length, 0);
// --- (end of questions)
async function answerQuestion(btn) {
  const all = btn.closest(".rq-options").querySelectorAll("button");
  all.forEach(b => { b.disabled = true; });  // one answer for a double click
  const { error } = await post(roomPath(state.selectedRoom, "answer"), { message: btn.dataset.msg, option: Number(btn.dataset.option) });
  if (error) { notify(error); all.forEach(b => { b.disabled = false; }); }
  await loadRoomMessages();
  renderRoomFeed(!error);
}

async function undecide(btn) {
  btn.disabled = true;
  const { error } = await post(roomPath(state.selectedRoom, "decision"), { message: btn.dataset.msg, remove: Number(btn.dataset.index) });
  if (error) { notify(error); btn.disabled = false; }
  await loadRoomMessages();
  renderRoomFeed(false);
}

let roomFeedSig = "";
function roomFeedSignature() {
  const last = state.roomMessages[state.roomMessages.length - 1];
  return [
    state.selectedRoom, state.lang, state.roomMessages.length, state.roomsAvailable ? 1 : 0,
    last ? last._seq : 0, JSON.stringify(state.roomBusy),
    JSON.stringify((state.roomMeta && state.roomMeta.queued) || {}), JSON.stringify((state.roomMeta && state.roomMeta.questions) || {}), JSON.stringify(state.roomMeta && state.roomMeta.decisions), state.find.room,
  ].join("|");
}

function renderRoomFeed(forceScroll = false) {
  // Polling runs every 1.5s: only touch the DOM when something actually changed,
  // otherwise text selection and the user's scroll position would be destroyed.
  const sig = roomFeedSignature();
  if (!forceScroll && sig === roomFeedSig) return;
  roomFeedSig = sig;
  const feed = els.roomFeed;
  const wasNearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80;
  const prevScrollTop = feed.scrollTop;
  renderRoomFeedDom();
  if (forceScroll || (wasNearBottom && !hasSelectionIn(feed))) feed.scrollTop = feed.scrollHeight;
  else feed.scrollTop = prevScrollTop;
}

// A note of the room itself, in the viewer's language where it has one for it.
function roomNoteText(m) {
  if (m.no_reply) return noReplyText(m.no_reply);
  if (m.agent && typeof m.member === "boolean") return ta(m.member ? "roomJoined" : "roomLeft", agentName(m.agent));
  if (m.agent && m.absent) return ta("roomAbsent", agentName(m.agent));
  if (m.agent && m.settings) {
    return ta("roomSettingsNote", agentName(m.agent)).replace("{s}", () => Object.entries(m.settings).map(([k, v]) => `${t("settingNames")[k] || k} ${(k === "mode" && t("roomModeLabels")[v]) || v || t("roomModelDefault")}`).join(", "));
  }
  if (m.waiting_desktop) return t("roomWaitingDesktop");
  if (m.agent && m.interrupted) return ta("roomInterrupted", agentName(m.agent)) + (m.may_have_changed ? ` ${t("roomInterruptedFiles")}` : "");
  if (m.agent && m.failed) {
    return ta("roomFailed", agentName(m.agent)).replace("{r}", () => m.reason) + (m.partial_above ? ` ${t("roomPartialAbove")}` : "");
  }
  return m.text;
}

function roomSender(m) {
  if (m.sender === "system") return "Parlens";
  if (m.sender === "guest") return callerName({ caller: m });
  return !m.sender || m.sender === "user" ? t("you") : agentName(m.sender === "antigravity" ? "agy" : m.sender);
}
function visibleRoomMessages() {
  const q = state.find.room.trim().toLowerCase();
  if (!q) return state.roomMessages;
  return state.roomMessages.filter(m => `${roomSender(m)} ${m.sender === "system" ? roomNoteText(m) : m.text || ""} ${m.model || ""}`.toLowerCase().includes(q));
}

function busyAgents() { return Object.keys(state.roomBusy).filter(id => state.roomBusy[id]); }
function syncRoomButtons() {
  const open = state.tab === "room" && Boolean(state.selectedRoom);
  const working = busyAgents();
  els.roomMenuWrap.hidden = !open;
  els.roomStopBtn.hidden = !open || !working.length;
  els.roomStopBtn.textContent = t(working.length > 1 ? "stopAll" : "stop");
}
function renderRoomFeedDom() {
  const working = busyAgents();
  const anyBusy = working.length > 0;
  syncRoomButtons();
  if (!state.selectedRoom || (!state.roomMessages.length && !anyBusy)) {
    const msg = state.roomsAvailable === false ? t("roomServiceDown") : t(state.selectedRoom ? "roomReady" : "roomEmpty");
    patchList(els.roomFeed, [`<div class="empty"><h3>${t("tabRoom")}</h3><p>${escHtml(msg)}</p></div>`]);
    return;
  }
  const parts = [];
  const messages = visibleRoomMessages();
  if (!messages.length && state.roomMessages.length) parts.push(`<div class="empty"><p>${t("noMatches")}</p></div>`);
  for (const m of messages) {
    const sender = m.sender || "user";
    const key = `r${m._seq}`;
    if (sender === "system") {
      const failed = m.status === "ERROR";
      parts.push(messageHtml({
        cls: failed ? "msg-note failed" : "msg-note", mark: roleMark(failed ? "error" : "agent", "parlens"), name: "Parlens", ts: m.ts, infoKey: key,
        copy: "copy-room", seq: m._seq, body: cachedMarkdown(m, roomNoteText(m)), files: filesHtml(m.files),
      }));
      continue;
    }
    const mine = sender === "user";
    const guest = sender === "guest";  // an MCP client other than Claude, e.g. Codex
    const agent = sender === "antigravity" ? "agy" : sender;  // unless it is the user or a guest
    const kind = mine ? "parlens" : guest ? callerKind({ caller: m }) : (AGENTS[agent] || { logo: "other" }).logo;
    const flags = [], info = [], facts = [];
    if (guest) flags.push(badge(t("roomGuest"), "", t("roomGuestTip")));
    if (mine) {
      const queued = (state.roomMeta && state.roomMeta.queued) || {};
      const who = Object.keys(queued).filter(a => (queued[a] || []).includes(m.id)).map(agentName);
      if (who.length) flags.push(badge(`${t("roomQueued")} ${who.join(", ")}`, "wait", t("roomQueuedTip")));
      if (Array.isArray(m.targets)) info.push(badge(`${t("roomTo")}: ${m.targets.map(agentName).join(", ") || t("roomNote")}`));
    }
    if (m.partial) flags.push(badge(t("roomPartial"), "err", t("roomPartialTip")));
    if (m.model) info.push(badge(m.model));
    if (typeof m.elapsed_s === "number") facts.push(seconds(m.elapsed_s));
    if (typeof m.tokens === "number") facts.push(`${count(m.tokens)} ${t("tokens")}`);
    parts.push(messageHtml({
      cls: mine ? "side-r msg-me from-other" : `side-l from-${kind}`, mark: roleMark(guest ? "caller" : "agent", kind),
      name: escHtml(roomSender(m)), ts: m.ts, facts, flags, info, infoKey: key,
      copy: "copy-room", seq: m._seq, body: cachedMarkdown(m, textShown(m)) + decisionsHtml(m) + questionHtml(m, agent), files: filesHtml(m.files),
    }));
  }
  for (const id of working) {
    parts.push(pendingHtml({
      agent: agentName(id), logo: (AGENTS[id] || { logo: "other" }).logo, attrs: ` data-agent="${escHtml(id)}"`,
      button: `<button class="btn sm destructive" data-act="stop-agent" data-agent="${escHtml(id)}" aria-label="${escHtml(ta("stopAgent", agentName(id)))}">${t("stop")}</button>`,
    }));
  }
  patchList(els.roomFeed, parts);
  updateRoomLive();
}

// Live step of a running room turn, updated in place on every poll (no re-render, so
// text selection and scrolling are left alone).
function updateRoomLive() {
  const live = (state.roomMeta && state.roomMeta.live) || {};
  els.roomFeed.querySelectorAll(".card.pending").forEach(card => {
    const run = live[card.dataset.agent];
    showLive(card.querySelector(".live"), run, run ? run.elapsed_s || 0 : NaN, run ? run.idle_s || 0 : 0);
  });
}

setInterval(() => {
  if (state.tab === "room" && state.selectedRoom) loadRoomMessages();
}, 1500);

// An agent may ask something in a room that isn't open, or while another tab is shown.
let questionsSig = "";
async function pollQuestions() {
  const asked = ++roomsAsked;
  let data;
  try {
    const r = await fetch("/api/rooms");
    if (!r.ok) return;
    data = await r.json();
  } catch (_) { return; }
  if (asked !== roomsAsked) return;  // a newer list is on its way or here
  const open = state.tab === "room" && state.roomMeta;  // the open room is asked for more often, so what is known is newer
  state.rooms = data.rooms_available === false ? [] : (data.rooms || []).map(rm => open && rm.room_id === open.room_id ? { ...rm, ...open } : rm);
  const sig = JSON.stringify(state.rooms.map(rm => [rm.room_id, rm.questions || {}]));
  if (sig === questionsSig) return;
  questionsSig = sig;
  renderQuestionCount();
  if (state.tab === "room") renderSidebar();
}
function renderQuestionCount() {
  const n = openQuestions(state.rooms);
  els.tabRoom.textContent = t("tabRoom") + (n ? ` (${n})` : "");
  els.tabRoom.title = n ? t("roomWaitsTip") : "";
  updateTitle();
}
setInterval(pollQuestions, 5000);

