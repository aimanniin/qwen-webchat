// Feature 1 smoke: thinking-effort selector persists, hits the request, and
// drives the live reasoning ("thinkbox") stream in the real DOM.
import { connect, check, summary } from "./cdp.mjs";

const c = await connect("127.0.0.1:8090");
console.log("tab:", c.url);

await c.send("Page.enable");
await c.send("Page.navigate", { url: c.url });
let booted = false;
for (let i = 0; i < 100; i++) {
  await c.sleep(150);
  try {
    booted = await c.evalJS(`document.readyState === 'complete' && !!document.querySelector('#input') && !!document.querySelector('#s-effort')`);
  } catch { booted = false; }
  if (booted) break;
}
check("app boots with effort control", booted, "composer + #s-effort mounted");
await c.sleep(1000);

const preIds = await c.evalJS(`fetch('/api/conversations').then(r => r.json()).then(j => j.items.map(x => x.id))`);
const preSettings = await c.evalJS(`fetch('/api/settings').then(r => r.json())`);

await c.evalJS(`window.__errs = []; addEventListener('error', e => __errs.push('error: ' + e.message));
addEventListener('unhandledrejection', e => __errs.push('rej: ' + ((e.reason && e.reason.message) || e.reason))); 1`);

// wait for the async /api/settings fetch to paint the selector
await c.evalJS(`(async () => {
  const t0 = Date.now();
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  while (Date.now() - t0 < 15000) {
    if (document.querySelector('#s-effort button[aria-checked="true"]')) return true;
    await sleep(150);
  }
  return false;
})()`);

// --- 1. selector reflects stored setting -----------------------------
const ui0 = await c.evalJS(`(() => ({
  buttons: [...document.querySelectorAll('#s-effort button')].map(b => b.dataset.effort),
  checked: (() => { const b = document.querySelector('#s-effort button[aria-checked="true"]'); return b ? b.getAttribute('data-effort') : null; })(),
  hint: document.querySelector('#effort-hint').textContent,
}))()`);
check("four effort levels offered", JSON.stringify(ui0.buttons) === JSON.stringify(["off", "low", "medium", "high"]), JSON.stringify(ui0.buttons));
check("selector shows saved effort", ui0.checked === (preSettings.effort || "off"), "ui=" + ui0.checked + " api=" + preSettings.effort + " · hint=" + JSON.stringify(ui0.hint));

// --- 2. save "low" through the modal, verify it persists -------------
const setEffort = async (level) => {
  await c.evalJS(`document.querySelector('#open-settings').click(); 1`);
  await c.sleep(400);
  await c.evalJS(`document.querySelector('#s-effort button[data-effort="${level}"]').click(); 1`);
  await c.sleep(150);
  await c.evalJS(`document.querySelector('#save-settings').click(); 1`);
  await c.sleep(900);
};
await setEffort("low");
const saved = await c.evalJS(`(async () => ({
  api: (await (await fetch('/api/settings')).json()).effort,
  checked: (document.querySelector('#s-effort button[aria-checked="true"]') || {}).dataset.effort,
}))()`);
check("effort saved as low", saved.api === "low" && saved.checked === "low", "api=" + saved.api + " ui=" + saved.checked);

await c.send("Page.navigate", { url: c.url });
for (let i = 0; i < 60; i++) {
  await c.sleep(200);
  if (await c.evalJS(`document.readyState === 'complete' && !!document.querySelector('#input')`)) break;
}
await c.sleep(900);
await c.evalJS(`window.__errs = []; addEventListener('error', e => __errs.push('error: ' + e.message));
addEventListener('unhandledrejection', e => __errs.push('rej: ' + ((e.reason && e.reason.message) || e.reason))); 1`);
const reloaded = await c.evalJS(`(async () => ({
  api: (await (await fetch('/api/settings')).json()).effort,
  checked: (document.querySelector('#s-effort button[aria-checked="true"]') || {}).dataset.effort,
}))()`);
check("effort survives reload", reloaded.api === "low" && reloaded.checked === "low", "api=" + reloaded.api + " ui=" + reloaded.checked);

// --- 3. effort=low: reasoning streams into the thinkbox --------------
await c.evalJS(`window.confirm = () => true; document.querySelector('#clear-chat').click(); 1`);
await c.sleep(400);
await c.evalJS(`(() => {
  const inp = document.querySelector('#input');
  inp.focus();
  inp.value = 'What is 17*23? Answer briefly.';
  inp.dispatchEvent(new Event('input', { bubbles: true }));
  inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
  return 1;
})()`);

// wait for the first reasoning event to reach the DOM
const sawThink = await c.evalJS(`(async () => {
  const t0 = Date.now();
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  while (Date.now() - t0 < 90000) {
    const box = [...document.querySelectorAll('.msg.assistant .thinkbox')].pop();
    if (box && !box.classList.contains('hidden') && (box.querySelector('.thinktext').textContent || '').length > 4) {
      const det = box.querySelector('details');
      return { ok: true, waited: Math.round((Date.now() - t0) / 1000),
               len: box.querySelector('.thinktext').textContent.length,
               openDuringStream: det ? det.open : null,
               summary: box.querySelector('summary').textContent };
    }
    await sleep(250);
  }
  return { ok: false };
})()`);
check("reasoning streams into thinkbox", sawThink.ok, sawThink.ok ? sawThink.len + " chars after ~" + sawThink.waited + "s, open=" + sawThink.openDuringStream + " · " + JSON.stringify(sawThink.summary) : "no reasoning text appeared");

const doneLow = await c.evalJS(`(async () => {
  const t0 = Date.now();
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  while (Date.now() - t0 < 170000) {
    const streaming = !document.querySelector('#stop').classList.contains('hidden');
    const last = [...document.querySelectorAll('.msg.assistant')].pop();
    if (last && !streaming && last.querySelector('.bubble').textContent.trim().length > 4) {
      const box = last.querySelector('.thinkbox');
      return {
        ok: true, waited: Math.round((Date.now() - t0) / 1000),
        text: last.querySelector('.bubble').textContent.trim().slice(0, 120),
        thinkHidden: box ? box.classList.contains('hidden') : null,
        detailsOpen: box ? box.querySelector('details').open : null,
        summary: box ? box.querySelector('summary').textContent : '',
        thinkLen: box ? box.querySelector('.thinktext').textContent.length : 0,
      };
    }
    await sleep(400);
  }
  return { ok: false };
})()`);
check("low-effort answer completed", doneLow.ok, doneLow.ok ? "~" + doneLow.waited + "s · " + JSON.stringify(String(doneLow.text).slice(0, 90)) : "timed out");
check("thinkbox kept and auto-collapsed", doneLow.ok && doneLow.thinkHidden === false && doneLow.detailsOpen === false && doneLow.thinkLen > 0,
  doneLow.ok ? "hidden=" + doneLow.thinkHidden + " open=" + doneLow.detailsOpen + " chars=" + doneLow.thinkLen + " · " + JSON.stringify(doneLow.summary) : "n/a");

// --- 4. effort=off: no reasoning, no thinkbox ------------------------
await setEffort("off");
const off = await c.evalJS(`(async () => ({ api: (await (await fetch('/api/settings')).json()).effort }))()`);
check("effort switched back to off", off.api === "off", "api=" + off.api);

await c.evalJS(`window.confirm = () => true; document.querySelector('#clear-chat').click(); 1`);
await c.sleep(400);
await c.evalJS(`(() => {
  const inp = document.querySelector('#input');
  inp.focus();
  inp.value = 'Name one primary colour. One word.';
  inp.dispatchEvent(new Event('input', { bubbles: true }));
  inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
  return 1;
})()`);

const doneOff = await c.evalJS(`(async () => {
  const t0 = Date.now();
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  while (Date.now() - t0 < 170000) {
    const streaming = !document.querySelector('#stop').classList.contains('hidden');
    const last = [...document.querySelectorAll('.msg.assistant')].pop();
    if (last && !streaming && last.querySelector('.bubble').textContent.trim().length > 0) {
      const box = last.querySelector('.thinkbox');
      return {
        ok: true, waited: Math.round((Date.now() - t0) / 1000),
        text: last.querySelector('.bubble').textContent.trim().slice(0, 80),
        hasBox: !!box,
        boxHidden: box ? box.classList.contains('hidden') : null,
        thinkLen: box ? box.querySelector('.thinktext').textContent.length : 0,
        errs: window.__errs.slice(0, 4),
      };
    }
    await sleep(400);
  }
  return { ok: false };
})()`);
check("off-effort answer completed", doneOff.ok, doneOff.ok ? "~" + doneOff.waited + "s · " + JSON.stringify(String(doneOff.text).slice(0, 70)) : "timed out");
check("no reasoning UI when effort off", doneOff.ok && doneOff.thinkLen === 0 && (doneOff.hasBox === false || doneOff.boxHidden === true),
  doneOff.ok ? "box=" + doneOff.hasBox + " hidden=" + doneOff.boxHidden + " chars=" + doneOff.thinkLen : "n/a");
check("no page JS errors", (doneOff.errs || []).length === 0, JSON.stringify(doneOff.errs || []));

// --- 5. restore settings + remove test conversations ----------------
await c.evalJS(`fetch('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ effort: ${JSON.stringify(preSettings.effort || "off")} }) }).then(r => r.status)`);
const restored = await c.evalJS(`(async () => (await (await fetch('/api/settings')).json()).effort)()`);
check("effort restored", restored === (preSettings.effort || "off"), restored);

const cleaned = await c.evalJS(`(async () => {
  const before = ${JSON.stringify(preIds)};
  const items = (await (await fetch('/api/conversations')).json()).items;
  const added = items.filter((x) => !before.includes(x.id));
  for (const x of added) await fetch('/api/conversations/' + encodeURIComponent(x.id), { method: 'DELETE' });
  return added.map((x) => x.title + ' (' + x.id + ')');
})()`);
check("test chats cleaned up", Array.isArray(cleaned), cleaned.length ? "deleted " + JSON.stringify(cleaned) : "library unchanged");

c.close();
summary();
