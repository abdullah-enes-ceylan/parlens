// --- What is left of each agent's quota (quota.py) --------------------------
const QUOTA_LOW = 10;  // percent
const isLow = (q) => q.left !== null && q.left < QUOTA_LOW;
const percent = (n) => (n / 100).toLocaleString(locale(), { style: "percent" });
const isoOf = (sec) => new Date(sec * 1000).toISOString();
function quotaMoment(sec) {  // always with the time of day
  const day = fmtConvDate(isoOf(sec)), time = fmtTime(isoOf(sec));
  return day === time ? time : `${day} ${time}`;
}
function quotaWindow(minutes) {
  if (minutes === 10080) return t("quotaWeek");
  if (minutes % 1440 === 0) return counted("quotaDays", minutes / 1440);
  return minutes % 60 === 0 ? counted("quotaHours", minutes / 60) : fill("quotaMinutes", { n: minutes });
}
function leftHtml(q) {  // `left` is null if the limit was renewed since: nobody said how much is left now
  return q ? `<span class="quota-left${isLow(q) ? " low" : ""}">${escHtml(percent(q.left))}</span>` : `<span class="quota-left quota-unknown">${escHtml(t("quotaUnknown"))}</span>`;
}
// Every agent is asked every few minutes, unless it fails.
const isOld = (a) => Date.now() / 1000 - a.observed_at > 900;
// One line per agent: the limit that ends first; of two that are equal, the one that is renewed later.
function quotaLine(a) {
  const { name, logo } = agentOf(a);
  const known = a.limits.filter(q => q.main && q.left !== null).sort((x, y) => x.left - y.left || (y.resets_at || 0) - (x.resets_at || 0));
  const mark = a.limits.some(q => !q.main && isLow(q)) ? `<span class="quota-mark" title="${escHtml(t("quotaOtherLow"))}">!</span>` : "";
  const old = isOld(a);
  return `<span class="quota-line">${roleMark("agent", logo)}<span class="quota-name"><span>${escHtml(name)}</span> ${mark}</span>
    ${leftHtml(known[0])}<span class="quota-when">${known[0]?.resets_at ? escHtml(fmtConvDate(isoOf(known[0].resets_at))) : ""}</span>
    ${old ? `<span class="quota-asof">${escHtml(fill("quotaAsOf", { t: quotaMoment(a.observed_at) }))}</span>` : ""}</span>`;
}
function quotaDetails(a) {
  const { name, logo } = agentOf(a);
  let group = "";
  const rows = a.limits.map(q => {
    const head = q.group && q.group !== group ? `<span class="quota-group">${escHtml(Object.hasOwn(t("quotaGroups"), q.group) ? t("quotaGroups")[q.group] : q.group)}</span>` : "";
    group = q.group;
    const when = q.left === null ? t("quotaRenewed") : q.resets_at ? quotaMoment(q.resets_at) : "";
    return `${head}<span>${escHtml(quotaWindow(q.minutes))}</span> ${leftHtml(q.left === null ? null : q)}<span class="quota-when">${escHtml(when)}</span>`;
  });
  return `<section class="quota-box"><div class="quota-head"><span class="role" translate="no">${roleMark("agent", logo)}${escHtml(name)}</span>
    <span class="quota-asof">${escHtml(fill("quotaAsOf", { t: quotaMoment(a.observed_at) }))}</span></div>
    ${rows.join("")}${isOld(a) ? `<span class="quota-note">${escHtml(t("quotaOld"))}</span>` : ""}</section>`;
}
// --- (end of quota) ---
function renderQuota() {
  els.quotaBtn.hidden = !state.quota.length;
  setHtml(els.quotaBtn, `<span class="quota-title">${escHtml(t("quota"))}</span>${state.quota.map(quotaLine).join("")}`);
  els.quotaTitle.textContent = t("quota");
  els.quotaHint.textContent = t("quotaHint");
  els.quotaClose.textContent = t("close");
  setHtml(els.quotaList, state.quota.map(quotaDetails).join(""));
}
els.quotaBtn.onclick = () => { setNavOpen(false); els.quotaDialog.showModal(); els.quotaClose.focus(); pollQuota(true); };
els.quotaClose.onclick = () => els.quotaDialog.close();
els.quotaDialog.onclick = (e) => { if (e.target === els.quotaDialog) els.quotaDialog.close(); };  // beside it

// Asked every minute, and only while somebody can see it: the server asks the agents because of it.
let quotaTimer = null, quotaAsked = 0;
async function pollQuota(opened = false) {  // `opened`: for the window, so ask the agents again if it was more than a minute ago
  let next = 60000;
  const mine = ++quotaAsked;  // an older question that is answered later changes nothing
  clearTimeout(quotaTimer);
  if (!document.hidden) {
    try {
      const r = await fetch(opened ? "/api/quota?opened=1" : "/api/quota");
      if (r.ok) {
        const data = await r.json();
        if (mine !== quotaAsked) return;
        state.quota = data.agents;
        if (data.refreshing) next = 2000;  // agy is still answering
        renderQuota();
      }
    } catch (_) {}
  }
  if (mine !== quotaAsked) return;
  quotaTimer = setTimeout(pollQuota, next);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) pollQuota(); });

