// What the open tab shows, with its search and filter.
// The files that changed while an agent worked (see changes.py).
const FILE_SIGNS = [["added", "+"], ["changed", "~"], ["deleted", "\u2212"]];
function fileList(files) {
  return FILE_SIGNS.flatMap(([kind, sign]) => (files?.[kind] || []).map(name => `${sign} ${name}`))
    .concat(files?.more ? [t("filesMore").replace("{n}", files.more)] : []);
}
function fileItem(line) {
  return `<li${line[0] === "+" ? ' class="new"' : line[0] === "\u2212" ? ' class="gone"' : ""}>${escHtml(line)}</li>`;
}
function filesHtml(files) {
  const list = fileList(files);
  if (!list.length) return "";
  const n = list.length + (files.more ? files.more - 1 : 0);
  const items = `<ul>${list.map(fileItem).join("")}</ul>`;
  return `<div class="files" translate="no" title="${escHtml(t("filesTip"))}">` +  // a long list is opened by the user
    `${n > 6 ? `<details><summary>${escHtml(t("filesMany").replace("{n}", n))}</summary>${items}</details>` : items}</div>`;
}
function filesText(files) {
  const list = fileList(files);
  return list.length ? `\n${list.map(line => `- ${line}`).join("\n")}\n` : "";
}
// end of the file list

function exportStream() {
  return getFilteredEvents().map(ev => {
    const who = ev.event === "request" ? `${callerName(ev)} -> ${agentOf(ev).name}` : `${agentOf(ev).name} -> ${callerName(ev)} (${ev.event})`;
    return `### [${ev.ts || ""}] ${who} (${ev.tool || "ask_agy"} | ${ev.mode || ""} | ${ev.model || "default"})\n\n${ev.text || ""}\n${filesText(ev.files)}`;
  }).join("\n---\n\n");
}
function exportRoom() {
  const parts = visibleRoomMessages().map(m => {
    const to = Array.isArray(m.targets) && m.targets.length ? ` -> ${m.targets.map(agentName).join(", ")}` : "";
    return `### [${m.ts || ""}] ${roomSender(m)}${to}${m.model ? ` (${m.model})` : ""}\n\n${m.sender === "system" ? roomNoteText(m) : m.text || ""}\n${filesText(m.files)}`;
  });
  return parts.length ? [`# ${roomName()}\n\n${(state.roomMeta && state.roomMeta.folder) || ""}\n`, ...parts].join("\n---\n\n") : "";
}
els.exportBtn.onclick = () => {
  const text = { stream: exportStream, room: exportRoom, logs: visibleLogText }[state.tab]();
  if (!text) { notify(t("nothingToExport")); return; }
  const day = new Date().toLocaleDateString("sv-SE");  // the local day as 2026-12-31
  const name = { stream: `parlens-${day}.md`, room: `parlens-room-${day}.md`, logs: state.selectedLog }[state.tab];
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: `text/${state.tab === "logs" ? "plain" : "markdown"};charset=utf-8` }));
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
};

