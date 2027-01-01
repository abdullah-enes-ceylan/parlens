function escHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function renderMarkdown(md) {
  const src = String(md ?? "");
  const codeBlocks = [], inline = [];
  const aside = (info, code) =>
    `\u0000CODE${codeBlocks.push({ lang: info.trim().split(/\s/)[0] || "code", code: code.replace(/\n$/, "") }) - 1}\u0000`;
  // A block ends at a line with at least as many backticks as it began with, so one may contain another.
  let text = src.replace(/[\u0000\u0001]/g, "")
    .replace(/(^|\n)[ \t]*(`{3,})([^\n`]*)\n((?:[^\n]*\n)*?)[ \t]*\2`*[ \t]*(?=\n|$)/g, (_, before, _f, info, code) => before + aside(info, code))
    .replace(/```(?:([^\s`]*)\n)?([\s\S]*?)```/g, (_, info, code) => aside(info || "", code));

  text = escHtml(text);
  // Set inline code aside too, or * inside it would turn into bold or italics.
  text = text.replace(/`([^`\n]+)`/g, (_, code) => `\u0001${inline.push(code) - 1}\u0001`);
  text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  text = text.replace(/(^|[^*\w])\*(?!\s)([^*\n]*[^*\s])\*(?![*\w])/g, "$1<em>$2</em>");
  text = text.replace(/\u0001(\d+)\u0001/g, (_, i) => `<code translate="no">${inline[Number(i)]}</code>`);

  const lines = text.split("\n");
  const out = [];
  let inUl = false, inOl = false;
  const closeLists = () => {
    if (inUl) { out.push("</ul>"); inUl = false; }
    if (inOl) { out.push("</ol>"); inOl = false; }
  };

  const renderCode = (blk) =>
    `<div class="code-wrap" translate="no"><div class="code-bar"><span>${escHtml(blk.lang)}</span><button class="btn sm ghost" data-act="copy-code">${t("copy")}</button></div><pre><code>${escHtml(blk.code)}</code></pre></div>`;

  for (const line of lines) {
    const m = line.match(/^\u0000CODE(\d+)\u0000$/);
    if (m) {
      closeLists();
      out.push(renderCode(codeBlocks[Number(m[1])]));
      continue;
    }
    if (/^#{1,4}\s+/.test(line)) {
      closeLists();
      const lvl = line.match(/^(#+)/)[1].length;
      out.push(`<h${lvl}>${line.replace(/^#+\s+/, "")}</h${lvl}>`);
    } else if (/^&gt;\s?/.test(line)) {
      closeLists();
      out.push(`<blockquote>${line.replace(/^&gt;\s?/, "")}</blockquote>`);
    } else if (/^\s*[-*]\s+/.test(line)) {
      if (inOl) { out.push("</ol>"); inOl = false; }
      if (!inUl) { out.push("<ul>"); inUl = true; }
      out.push(`<li>${line.replace(/^\s*[-*]\s+/, "")}</li>`);
    } else if (/^\s*\d+\.\s+/.test(line)) {
      if (inUl) { out.push("</ul>"); inUl = false; }
      if (!inOl) { out.push("<ol>"); inOl = true; }
      out.push(`<li>${line.replace(/^\s*\d+\.\s+/, "")}</li>`);
    } else if (line.trim() === "") {
      closeLists();
    } else {
      closeLists();
      out.push(`<p>${line}</p>`);
    }
  }
  closeLists();

  return out.join("\n").replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => renderCode(codeBlocks[Number(idx)]));
}

// Do something that changes the height of messages, and show the same ones as before.
function keepPlace(box, list, change) {
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  const offset = (el) => el.getBoundingClientRect().top - box.getBoundingClientRect().top;
  const i = [...list.children].findIndex(el => offset(el) + el.getBoundingClientRect().bottom - el.getBoundingClientRect().top > 0);
  const from = i < 0 ? 0 : offset(list.children[i]);
  change();
  if (atEnd) box.scrollTop = box.scrollHeight;
  else if (list.children[i]) box.scrollTop += offset(list.children[i]) - from;
}
// The messages of the open page and what scrolls them.
function keepMessagesPlace(change) {
  if (state.tab === "room") keepPlace(els.roomFeed, els.roomFeed, change);
  else keepPlace(els.contentScroll, els.stream, change);
}

// Show `parts` (one HTML string per element) in `box`, touching only the elements that
// changed. Rebuilding everything would drop the user's text selection, focus and scroll.
function patchList(box, parts) {
  let changed;
  keepFocus(box, () => { changed = patchParts(box, parts); });
  return changed;
}
function patchParts(box, parts) {
  parts = parts.map(p => p.trim());
  const old = box._parts && box.children.length === box._parts.length ? box._parts : null;
  if (!old) {
    box.innerHTML = parts.join("");
    box._parts = parts;
    return true;
  }
  let start = 0, oldEnd = old.length, newEnd = parts.length;
  while (start < oldEnd && start < newEnd && old[start] === parts[start]) start++;
  while (oldEnd > start && newEnd > start && old[oldEnd - 1] === parts[newEnd - 1]) { oldEnd--; newEnd--; }
  if (start === oldEnd && start === newEnd) return false;
  const next = box.children[oldEnd] || null;
  for (const el of [...box.children].slice(start, oldEnd)) el.remove();
  const tpl = document.createElement("template");
  tpl.innerHTML = parts.slice(start, newEnd).join("");
  box.insertBefore(tpl.content, next);
  box._parts = parts;
  return true;
}

// Cache rendered Markdown per message object so re-renders (filters, live polls, collapse)
// don't re-parse every message; WeakMap drops entries as soon as another conversation loads.
const mdCache = new WeakMap();
function cachedMarkdown(item, rawText) {
  const text = String(rawText ?? "");
  const hit = mdCache.get(item);
  if (hit && hit.text === text && hit.lang === state.lang) return hit.html;
  const html = renderMarkdown(text);
  mdCache.set(item, { text, lang: state.lang, html });
  return html;
}

// A question or message in the page. `value` given: asks for a text and returns it. Otherwise
// true for OK; with `notice` there is nothing to cancel. null: cancelled.
function ask(text, { value, ok, notice } = {}) {
  const dlg = els.askDialog;
  els.askText.textContent = text;
  els.askInput.style.display = value === undefined ? "none" : "";
  els.askInput.disabled = value === undefined;
  els.askInput.value = value || "";
  els.askCancel.style.display = notice ? "none" : "";
  els.askCancel.textContent = t("cancel");
  els.askOk.textContent = ok || t("ok");
  dlg.returnValue = "";
  if (!dlg.open) dlg.showModal();
  if (value !== undefined) els.askInput.select(); else els.askOk.focus();
  return new Promise(resolve => {
    dlg.onclose = () => resolve(dlg.returnValue !== "ok" ? null : value === undefined ? true : els.askInput.value);
  });
}
els.askInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); els.askDialog.close("ok"); }  // the first button is Cancel
});
const notify = (text) => ask(text, { notice: true });

function hasSelectionIn(box) {
  const s = window.getSelection();
  return Boolean(s && !s.isCollapsed && box.contains(s.anchorNode));
}

function copyToClipboard(btn, text) {
  const copying = navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject();
  copying.then(() => {
    // Remember the label once, so a second click can't restore "Copied" as the label.
    if (btn.dataset.label === undefined) btn.dataset.label = btn.textContent;
    btn.textContent = t("copied");
    clearTimeout(btn._copyTimer);
    btn._copyTimer = setTimeout(() => {
      btn.textContent = btn.dataset.label;
      delete btn.dataset.label;
    }, 1400);
  }, () => notify(t("copyFailed")));
}

function toggleCollapse(seq) {
  if (state.collapsedCards.has(seq)) state.collapsedCards.delete(seq);
  else state.collapsedCards.add(seq);
  render();
}

function toggleInfo(key) {
  if (!state.openInfo.delete(key)) state.openInfo.add(key);
  if (state.tab === "room") renderRoomFeedDom(); else render();
}

async function cancelJob(btn, jobId) {
  btn.disabled = true;
  btn.textContent = t("cancelling");
  const { error } = await post(`/api/jobs/${encodeURIComponent(jobId)}/cancel`);
  if (!error) return;
  btn.disabled = false;
  btn.textContent = t("cancelJob");
  notify(error);
}

// Buttons inside rendered messages say what they do in data-act and which message they
// belong to in data-seq; the text itself is read from state. Never put message text into an
// inline handler (onclick="..."): it would run as code. The page's CSP blocks those as well.
const CARD_ACTIONS = {
  "copy-event": btn => copyMessage(btn, state.events),
  "copy-room": btn => copyMessage(btn, state.roomMessages),
  "copy-code": btn => copyToClipboard(btn, btn.closest(".code-wrap")?.querySelector("code")?.textContent || ""),
  "copy-id": btn => copyToClipboard(btn, btn.dataset.id),
  "collapse": btn => toggleCollapse(Number(btn.dataset.seq)),
  "info": btn => toggleInfo(btn.dataset.id),
  "cancel-job": btn => cancelJob(btn, btn.dataset.job),
  "permission": btn => answerPermission(btn),
  "stop-agent": btn => stopRoom(btn, { agent: btn.dataset.agent }),
  "answer": btn => answerQuestion(btn),
  "undecide": btn => undecide(btn),
};

function copyMessage(btn, messages) {
  const msg = messages.find(m => String(m._seq) === btn.dataset.seq);
  if (msg) copyToClipboard(btn, String(msg.text || ""));
}

// One message, in every theme: the parts are the same, the theme arranges them. `name` is only
// who wrote it; everything else that is known about it is in `info` and shown on demand.
function messageHtml({ cls, mark, name, nameTip, ts, facts = [], flags = [], info = [], infoKey, copy, seq, body, bodyCls = "", more = "", files = "" }) {
  const open = info.length > 0 && state.openInfo.has(infoKey);
  const meta = [`<span class="time" title="${escHtml(fmtFull(ts))}">${escHtml(fmtTime(ts))}</span>`, ...facts.map(f => `<span>${escHtml(f)}</span>`)];
  return `
    <article class="card ${cls}">
      <span class="avatar" aria-hidden="true">${mark}</span>
      <span class="role" translate="no"${nameTip ? ` title="${escHtml(nameTip)}"` : ""}>${mark}${name}</span>
      <span class="meta" translate="no">${meta.join("")}</span>
      <div class="card-body ${bodyCls}">${body}</div>
      ${more}${files}
      ${flags.length ? `<div class="flags" translate="no">${flags.join("")}</div>` : ""}
      ${open ? `<div class="info" translate="no">${info.join("")}</div>` : ""}
      <div class="acts" translate="no">
        ${info.length ? `<button class="btn sm ghost" data-act="info" data-id="${escHtml(infoKey)}" aria-expanded="${open}">${t("details")}</button>` : ""}
        <button class="btn sm ghost" data-act="${copy}" data-seq="${escHtml(seq)}">${t("copy")}</button>
      </div>
    </article>
  `;
}
const badge = (text, cls = "", tip = "") => `<span class="badge ${cls}"${tip ? ` title="${escHtml(tip)}"` : ""}>${escHtml(text)}</span>`;
const seconds = (n) => `${n.toLocaleString(locale(), { minimumFractionDigits: 1, maximumFractionDigits: 1 })} ${t("sec")}`;
const count = (n) => n.toLocaleString(locale());

// What a running agent does, as one line; amber once half of the watchdog window passed in silence.
function showLive(el, run, elapsed, idle) {
  const parts = [run?.current || t("waiting")];
  if (run) parts.push(counted("stepsDone", run.steps || 0));
  if (!isNaN(elapsed)) parts.push(fmtDur(elapsed));
  if (idle >= 10) parts.push(t("lastSignal").replace("{t}", fmtDur(idle)));
  el.textContent = parts.join(" · ");
  const limit = run?.watchdog_idle_s || 0;
  el.title = limit ? t("watchdogTip").replace("{m}", Math.round(limit / 60)) : "";
  el.classList.toggle("late", Boolean(limit) && idle > limit / 2);
}

document.addEventListener("click", (e) => {
  const btn = e.target.closest?.("[data-act]");
  if (btn && Object.hasOwn(CARD_ACTIONS, btn.dataset.act)) CARD_ACTIONS[btn.dataset.act](btn);
});

// Who sent a request: the MCP client's own name (see caller.py). Lines logged before callers
// were recorded have no `caller` at all and were always shown as Claude.
const isClaudeApp = ev => /^local-agent-mode-/i.test(ev.caller?.client || "");  // logged as unknown before 3.0.1
function callerName(ev) {
  if (!("caller" in ev) || isClaudeApp(ev)) return "Claude";
  return ev.caller?.name || t("mcpClient");
}

function callerKind(ev) {
  if (!("caller" in ev) || isClaudeApp(ev)) return "claude";
  return ["claude", "codex", "opencode", "cursor", "antigravity"].includes(ev.caller?.kind) ? ev.caller.kind : "other";
}

// The mark next to a name: the app's logo, or a dot where there is none (the user, unknown
// clients) or where the colour says something else (errors, fallbacks).
function roleMark(cls, kind) {
  const logo = cls === "antigravity" ? "antigravity" : ((cls === "caller" || cls === "agent") && kind !== "other" ? kind : "");
  return logo ? `<span class="role-icon ${logo}" aria-hidden="true"></span>` : `<span class="role-dot ${cls}"></span>`;
}

// The agent an event was sent to or came from. Older events have no `agent`: all agy's.
const AGENTS = {
  agy: { name: "Antigravity", logo: "antigravity" },
  claude: { name: "Claude", logo: "claude" },
  codex: { name: "Codex", logo: "codex" },
  opencode: { name: "OpenCode", logo: "opencode" },
};
function agentOf(ev) {
  const id = ev.agent || "agy";
  return AGENTS[id] || { name: String(id), logo: "other" };
}
function ta(key, name) { return t(key).replace("{a}", () => name); }  // text with an agent's name

function callerTip(ev) {
  const c = ev.caller;
  return c?.client ? `${c.client} ${c.version || ""}`.trim() : "";
}

function folderName(p) {
  if (!p) return "-";
  const parts = String(p).replace(/\\/g, "/").split("/").filter(Boolean);
  return parts[parts.length - 1] || p;
}

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString(state.lang === "tr" ? "tr-TR" : "en-US", {
    hour: "2-digit", minute: "2-digit", hour12: false,
  });
}
function fmtFull(iso) {
  const d = new Date(iso || NaN);
  return isNaN(d.getTime()) ? "" : d.toLocaleString(locale());
}

function isErrorEvent(ev) {
  return ev.event === "error" || (ev.event === "response" && Boolean(ev.status) && ev.status !== "SUCCESS");
}

