// --- A newer version of Parlens (updates.py) --------------------------------
const NEWS_URL = "https://github.com/abdullah-enes-ceylan/parlens/releases/tag/v";
const UPDATE_SILENT_S = 90;  // the service needs a few seconds to come back

// What the dialog shows. `step`: "" (the question), one of these, done, refused, failed or silent.
const UPDATE_STEPS = ["working", "waiting", "restarting"];  // installs, waits for agents, the service restarts
function updateView(said, step, text) {
  const v = said?.newer || "", c = said?.current || "";
  const box = s => s ? `<pre>${escHtml(s)}</pre>` : "";
  if (UPDATE_STEPS.includes(step)) {
    const at = step === "working" ? 0 : 1;
    const names = ["updateStepInstall", step === "waiting" ? "updateStepWait" : "updateStepRestart", "updateStepReady"];
    const list = names.map((name, i) => `<li class="${i < at ? "ok" : i === at ? "now" : ""}"${i === at ? ' aria-current="step"' : ""}>${escHtml(t(name))}</li>`);
    return { title: t("updateWorking"), html: `<ol class="update-steps">${list.join("")}</ol><p>${escHtml(t("updateWorkingText"))}</p>` };
  }
  if (step === "done") return { title: fill("updateDone", { c }), html: `<p>${escHtml(t("updateApps"))}</p>${said?.connect ? `<p>${escHtml(t("updateCommands"))}</p>${box(said.connect)}` : ""}` };
  if (step === "refused") return { title: t("updateNotNow"), html: `<p>${escHtml(text)}</p>`, news: v, yes: said?.can ? t("updateAgain") : "" };
  if (step === "failed") return { title: t("updateFailed"), html: `<p>${escHtml(fill("updateKept", { c }))}</p>${box(text)}`, news: v, yes: said?.can ? t("updateAgain") : "" };
  if (step === "silent") return { title: t("updateSilent"), html: `<p>${escHtml(t("updateSilentText"))}</p>${box("parlens service start --open")}` };
  if (said?.can) return { title: fill("updateOut", { v }), html: `<p>${escHtml(fill("updateHave", { c }))}</p>`, news: v, yes: t("updateDo") };
  return { title: fill("updateOut", { v }), html: `<p>${escHtml(t(said?.command ? "updateHow" : "updateOther"))}</p>${box(said?.command)}`, news: v };
}
// --- (end of update) ---
let updateSaid = null;
let updateStep = sessionStorage.getItem("parlens_updated") ? "done" : "";  // kept over the reload after an update
let updateText = "";
let updateSilentSince = 0;
const updateRuns = () => ["working", "waiting", "restarting"].includes(updateStep);

function renderUpdate() {
  els.updateBtn.hidden = !updateSaid?.newer && !updateRuns();
  const label = t(updateRuns() ? "updateWorking" : "updateBtn");
  els.updateBtnLbl.textContent = label;
  els.updateBtn.title = label;
  els.updateBtn.setAttribute("aria-label", label);
  const view = updateView(updateSaid, updateStep, updateText);
  els.updateTitle.textContent = view.title;
  setHtml(els.updateBody, view.html);
  els.updateNews.hidden = !view.news;
  els.updateNews.textContent = t("updateNews");
  if (view.news) els.updateNews.href = NEWS_URL + encodeURIComponent(view.news);
  els.updateYes.hidden = !view.yes;
  els.updateYes.textContent = view.yes || "";
  els.updateNo.textContent = t(view.yes ? "cancel" : "close");
}
function openUpdate() {
  if (!els.updateDialog.open) els.updateDialog.showModal();
  (els.updateYes.hidden ? els.updateNo : els.updateYes).focus();
}
els.updateBtn.onclick = () => {
  if (updateStep === "done") updateStep = "";
  renderUpdate();
  openUpdate();
};
els.updateNo.onclick = () => els.updateDialog.close();
els.updateDialog.onclick = (e) => { if (e.target === els.updateDialog) els.updateDialog.close(); };  // beside it
els.updateDialog.onclose = () => { if (!updateRuns()) { updateStep = updateText = ""; renderUpdate(); } };
els.updateYes.onclick = async () => {
  els.updateYes.disabled = true;
  const { error } = await post("/api/update");
  els.updateYes.disabled = false;
  updateStep = error ? "refused" : "working";
  updateText = error || "";
  updateSilentSince = 0;
  renderUpdate();
  openUpdate();
  if (!error) pollUpdate();
};

// The server asks PyPI only because of this: when the page was opened, and every few hours while it stays open.
let updateTimer = null;
let updateOpened = true;
async function pollUpdate() {
  let next = 3600000;
  if (updateRuns() || !document.hidden) {
    let said = null;
    try {
      const r = await fetch(updateOpened ? "/api/update?opened=1" : "/api/update");
      updateOpened = false;
      if (r.ok) said = await r.json();
    } catch (_) {}
    if (said) {
      updateSaid = said;
      updateSilentSince = 0;
      const run = said.run?.state;
      if (run === "working" || run === "waiting") updateStep = said.run.step === "restart" ? "restarting" : run;  // also one started in another tab
      else if (updateRuns()) {
        if (run === "done") {  // this page is still the one of the old version
          sessionStorage.setItem("parlens_updated", "1");
          location.reload();
          return;
        }
        updateStep = "failed";
        updateText = said.run?.text || "";
        openUpdate();
      }
      if (said.asking) next = 3000;
      renderUpdate();
    } else if (updateRuns()) {
      updateSilentSince ||= Date.now();
      updateStep = "restarting";  // the service is away only for that
      renderUpdate();
      if (Date.now() - updateSilentSince > UPDATE_SILENT_S * 1000) { updateStep = "silent"; renderUpdate(); openUpdate(); }
    }
    if (updateRuns()) next = 1500;
    if (updateStep === "done" && said && sessionStorage.getItem("parlens_updated")) {
      sessionStorage.removeItem("parlens_updated");
      openUpdate();
    }
  }
  clearTimeout(updateTimer);
  updateTimer = setTimeout(pollUpdate, next);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) pollUpdate(); });

