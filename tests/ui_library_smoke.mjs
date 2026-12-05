// UI smoke for feature 3 (document upload/extraction) + feature 4 (library management).
// Drives the real DOM in a headless Brave/Chromium over CDP (see tests/README.md).
// Non-destructive: only removes documents this run created; the user's library is
// left exactly as it was found.
import { connect, check, summary } from "./cdp.mjs";

const c = await connect("127.0.0.1:8090");
console.log("tab:", c.url);

const TEXT = "UI smoke body. The zebra quokka marker 4711 lives here.";
const DOC = "ui_smoke_doc.txt";
const DOC2 = "ui_smoke_extra.md";
const DOC3 = "ui_smoke_third.csv";
const BAD = "ui_smoke_bad.exe";

const touched = [];   // ids created by this run
let preDocs = [];     // ids present before the run

async function waitFor(expr, ms = 12000, step = 120) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    let v = null;
    try { v = await c.evalJS(expr); } catch { v = null; }
    if (v) return v;
    await c.sleep(step);
  }
  return null;
}

// /api/knowledge caps items at LIBRARY_LIST_LIMIT (200) but reports the true total.
const apiLib = () => c.evalJS(`fetch('/api/knowledge').then(r => r.json()).then(j => ({ items: j.items || [], total: typeof j.total === 'number' ? j.total : (j.items || []).length }))`);
const apiDocs = async () => (await apiLib()).items;
const countApi = async () => (await apiLib()).total;
const countUi = () => c.evalJS(`Number((document.querySelector('#kb-count') || {}).textContent)`);
const statusText = () => c.evalJS(`(document.querySelector('#kb-status') || {}).textContent || ''`);
const click = (sel) => c.evalJS(`(() => { const n = document.querySelector(${JSON.stringify(sel)}); if (!n) return false; n.click(); return true; })()`);

// upload through the real file input (same path as the picker + drag&drop)
const upload = (name, body) => c.evalJS(`(() => {
  const f = new File([${JSON.stringify(body)}], ${JSON.stringify(name)}, { type: "text/plain" });
  const dt = new DataTransfer();
  dt.items.add(f);
  const inp = document.querySelector('#kb-file');
  const staged = dt.files.length;
  inp.files = dt.files;
  inp.dispatchEvent(new Event('change', { bubbles: true }));
  return staged;
})()`);

const uploadMany = (names, body) => c.evalJS(`(() => {
  const dt = new DataTransfer();
  for (const n of ${JSON.stringify(names)}) dt.items.add(new File([${JSON.stringify(body)}], n, { type: "text/plain" }));
  const inp = document.querySelector('#kb-file');
  const staged = dt.files.length;
  inp.files = dt.files;
  inp.dispatchEvent(new Event('change', { bubbles: true }));
  return staged;
})()`);

const settle = () => waitFor(`/✓ added|✕/.test((document.querySelector('#kb-status') || {}).textContent || '')`, 20000);

// ---------------------------------------------------------------- boot ----
await c.send("Page.enable");
const t0 = Date.now();
await c.send("Page.navigate", { url: c.url });
let booted = false;
for (let i = 0; i < 100; i++) {
  await c.sleep(150);
  try {
    booted = await c.evalJS(`document.readyState === 'complete' && !!document.querySelector('#messages') && !!document.querySelector('#kb-list')`);
  } catch { booted = false; }
  if (booted) break;
}
check("app boots on fresh load", booted, (Date.now() - t0) + "ms");
await c.sleep(1200);

await c.evalJS(`window.__errs = []; addEventListener('error', e => __errs.push('error: ' + e.message));
addEventListener('unhandledrejection', e => __errs.push('rej: ' + ((e.reason && e.reason.message) || e.reason))); 1`);
await c.evalJS(`window.__row = (name) => [...document.querySelectorAll('#kb-list .kb-item')].find(r => (r.querySelector('.label') || { textContent: '' }).textContent.includes(name)) || null; 1`);

preDocs = (await apiDocs()).map((d) => d.id);
const baseCount = await countApi();
const baseUi = await countUi();
const preConvs = await c.evalJS(`fetch('/api/conversations').then(r => r.json()).then(j => j.items.map(x => x.id))`);

try {
  // --- 1. sidebar library panel is mounted and in sync --------------
  const panel = await c.evalJS(`(() => {
    const q = (s) => document.querySelector(s);
    return {
      hasUpload: !!q('#kb-upload'),
      hasClear: !!q('#kb-clear'),
      hasInput: !!q('#kb-file'),
      inputHidden: q('#kb-file').classList.contains('hidden'),
      multiple: q('#kb-file').multiple,
      accept: q('#kb-file').getAttribute('accept') || '',
      count: Number(q('#kb-count').textContent),
      rows: q('#kb-list').querySelectorAll('.kb-item').length,
      more: (q('#kb-list').querySelector('.kb-more') || {}).textContent || '',
      empty: /pages I read land here/.test(q('#kb-list').textContent),
      dropHidden: q('#kb-drop').classList.contains('hidden'),
      status: q('#kb-status').textContent,
    };
  })()`);
  check("library panel mounted", panel.hasUpload && panel.hasClear && panel.hasInput, "upload+clear buttons, file input present");
  const acc = panel.accept.split(",").map((s) => s.trim()).filter(Boolean);
  check("file input is hidden, multiple, filters to document types", panel.inputHidden && panel.multiple && acc.includes(".txt") && acc.includes(".pdf") && acc.includes(".docx"), "hidden=" + panel.inputHidden + " multiple=" + panel.multiple + " accept=" + JSON.stringify(panel.accept));
  check("ui count matches api count", panel.count === baseCount, "ui=" + panel.count + " api=" + baseCount);
  check("list renders rows (capped at 40)", panel.rows === Math.min(40, baseCount) || (baseCount === 0 && panel.empty), panel.rows + " row(s) for " + baseCount + " docs");
  const moreOk = baseCount > panel.rows
    ? new RegExp("newest " + panel.rows + " of " + baseCount).test(panel.more)
    : panel.more === "";
  check("truncation note explains hidden rows", moreOk, JSON.stringify(panel.more));
  check("drop hint starts hidden", panel.dropHidden, "kb-drop hidden");

  // --- 2. drag & drop affordance ------------------------------------
  const enter = await c.evalJS(`(() => {
    const dt = new DataTransfer();
    dt.items.add(new File(["x"], "drag.txt", { type: "text/plain" }));
    window.dispatchEvent(new DragEvent('dragenter', { bubbles: true, cancelable: true, dataTransfer: dt }));
    return { overlay: document.querySelector('#drop-overlay').className, drop: document.querySelector('#kb-drop').className,
             types: Array.from(dt.types) };
  })()`);
  check("dragenter shows drop overlay", !/\bhidden\b/.test(enter.overlay) && !/\bhidden\b/.test(enter.drop), "overlay=" + enter.overlay + " · types=" + enter.types.join(","));
  const leave = await c.evalJS(`(() => {
    const dt = new DataTransfer();
    dt.items.add(new File(["x"], "drag.txt", { type: "text/plain" }));
    window.dispatchEvent(new DragEvent('dragleave', { bubbles: true, cancelable: true, dataTransfer: dt }));
    return { overlay: document.querySelector('#drop-overlay').className, drop: document.querySelector('#kb-drop').className };
  })()`);
  check("dragleave hides drop overlay", /\bhidden\b/.test(leave.overlay) && /\bhidden\b/.test(leave.drop), "overlay=" + leave.overlay);

  // --- 3. upload a text file through the picker path ----------------
  await c.evalJS(`document.querySelector('#kb-status').textContent = ''; 1`);
  const picked = await upload(DOC, TEXT);
  check("file input accepted the File", picked === 1, picked + " file(s) staged");
  const done = await settle();
  const afterAdd = await apiDocs();
  const countAfterAdd = await countApi();
  const added = afterAdd.find((d) => d.title === DOC);
  if (added) touched.push(added.id);
  const st1 = await statusText();
  check("single upload reports success", !!done && /✓ added 1 document/.test(st1), JSON.stringify(st1.slice(0, 120)));
  check("uploaded doc is in the library", !!added, added ? "id=" + added.id + " kind=" + added.kind + " chars=" + added.chars : "missing " + DOC);
  check("uploaded text was extracted", !!added && added.chars >= TEXT.length - 5, added ? added.chars + " chars stored for " + TEXT.length + " byte body" : "n/a");
  check("api count grew by one", countAfterAdd === baseCount + 1, baseCount + " -> " + countAfterAdd);
  const uiAfter = await countUi();
  check("sidebar count followed the upload", uiAfter === countAfterAdd, "ui=" + uiAfter);

  // --- 4. row rendering for the new doc ----------------------------
  const rowOk = await waitFor(`!!window.__row(${JSON.stringify(DOC)})`, 6000);
  const rowInfo = await c.evalJS(`(() => {
    const r = window.__row(${JSON.stringify(DOC)});
    if (!r) return null;
    return {
      ico: (r.querySelector('.ico') || {}).textContent,
      label: (r.querySelector('.label') || {}).textContent || '',
      host: (r.querySelector('.host') || {}).textContent || '',
      hasX: !!r.querySelector('.kb-x'),
      cursor: getComputedStyle(r).cursor,
    };
  })()`);
  check("new doc appears at the top of the list", !!rowOk, "row rendered without a reload");
  check("row shows a doc icon + title", !!rowInfo && rowInfo.ico.trim() === "📄" && rowInfo.label.includes(DOC), rowInfo ? "ico=" + rowInfo.ico.trim() + " label=" + JSON.stringify(rowInfo.label.slice(0, 60)) : "no row");
  check("row shows host + size meta", !!rowInfo && /chars/.test(rowInfo.host), rowInfo ? JSON.stringify(rowInfo.host) : "n/a");
  check("row has a delete button", !!rowInfo && rowInfo.hasX, "kb-x present");

  // --- 5. clicking a row opens the stored text in the chat ---------
  const msgsBefore = await c.evalJS(`document.querySelectorAll('#messages .msg').length`);
  await c.evalJS(`window.__row(${JSON.stringify(DOC)}).click(); 1`);
  const opened = await waitFor(`document.querySelectorAll('#messages .msg').length > ${msgsBefore}`, 6000);
  const openedView = await c.evalJS(`(() => {
    const n = document.querySelectorAll('#messages .msg');
    const last = n[n.length - 1];
    return {
      count: n.length,
      who: (last.querySelector('.who') || {}).textContent || '',
      bubble: (last.querySelector('.bubble') || {}).textContent || '',
      welcome: document.querySelector('#welcome') ? !document.querySelector('#welcome').classList.contains('hidden') : false,
    };
  })()`);
  check("clicking a row opens the document", !!opened, msgsBefore + " -> " + openedView.count + " message(s)");
  check("doc view is attributed to the library", /library ·/.test(openedView.who), JSON.stringify(openedView.who));
  check("doc view renders the extracted text", /zebra quokka marker 4711/.test(openedView.bubble), JSON.stringify(openedView.bubble.slice(0, 80)));

  // --- 6. multi-file upload ---------------------------------------
  await c.evalJS(`document.querySelector('#kb-status').textContent = ''; 1`);
  const staged = await uploadMany([DOC2, DOC3], TEXT + " (batch)");
  const batchDone = await settle();
  const batchText = await statusText();
  const afterBatch = await apiDocs();
  const countAfterBatch = await countApi();
  const b2 = afterBatch.find((d) => d.title === DOC2);
  const b3 = afterBatch.find((d) => d.title === DOC3);
  for (const d of [b2, b3]) if (d) touched.push(d.id);
  check("two files staged at once", staged === 2, staged + " file(s)");
  check("batch upload reports both", !!batchDone && /✓ added 2 documents/.test(batchText) && batchText.includes(DOC2) && batchText.includes(DOC3), JSON.stringify(batchText.slice(0, 140)));
  check("both batch docs stored", !!b2 && !!b3, (b2 ? b2.kind : "missing") + "/" + (b3 ? b3.kind : "missing") + " · count=" + countAfterBatch);
  check("batch kinds follow the extensions", !!b2 && !!b3 && b2.kind === "md" && b3.kind === "csv", b2 && b3 ? b2.kind + "," + b3.kind : "n/a");

  // --- 7. bad extension is rejected, library unchanged -------------
  await c.evalJS(`document.querySelector('#kb-status').textContent = ''; 1`);
  const countBeforeBad = await countApi();
  await upload(BAD, "MZ not a document");
  const badDone = await settle();
  const badStatus = await statusText();
  const countAfterBad = await countApi();
  check("bad extension surfaces an error", !!badDone && /✕/.test(badStatus) && badStatus.includes(BAD), JSON.stringify(badStatus.slice(0, 160)));
  check("bad upload leaves the library untouched", countAfterBad === countBeforeBad, countBeforeBad + " -> " + countAfterBad);
  check("bad upload is not in the db", !(await apiDocs()).some((d) => d.title === BAD), BAD + " absent");

  // --- 8. per-doc delete via the row button ------------------------
  await c.evalJS(`window.__origConfirm = window.confirm; window.confirm = () => true;
    window.__toast = document.querySelector('#toast'); window.__toast.textContent = ''; 1`);
  await c.evalJS(`(() => { const r = window.__row(${JSON.stringify(DOC2)}); r.querySelector('.kb-x').click(); return 1; })()`);
  const gone = await waitFor(`!(${JSON.stringify(null)}) && ![...document.querySelectorAll('#kb-list .kb-item')].some(r => ((r.querySelector('.label')||{}).textContent||'').includes(${JSON.stringify(DOC2)}))`, 8000);
  const afterDelete = await apiDocs();
  const countAfterDelete = await countApi();
  const delToast = await c.evalJS(`document.querySelector('#toast').textContent`);
  check("row delete removes the doc from the list", !!gone, "row for " + DOC2 + " gone");
  check("row delete removes it from the db", !afterDelete.some((d) => d.title === DOC2) && countAfterDelete === countAfterBad - 1, countAfterBad + " -> " + countAfterDelete);
  check("row delete toasts confirmation", /deleted/.test(delToast), JSON.stringify(delToast));
  check("row delete only touched that doc", afterDelete.some((d) => d.title === DOC) && afterDelete.some((d) => d.title === DOC3), "sibling uploads kept");

  // --- 9. context-menu delete ---------------------------------------
  await c.evalJS(`(() => { const r = window.__row(${JSON.stringify(DOC3)}); const e = new MouseEvent('contextmenu', { bubbles: true, cancelable: true }); r.oncontextmenu(e); return 1; })()`);
  const gone2 = await waitFor(`![...document.querySelectorAll('#kb-list .kb-item')].some(r => ((r.querySelector('.label')||{}).textContent||'').includes(${JSON.stringify(DOC3)}))`, 8000);
  const afterCtx = await apiDocs();
  const countAfterCtx = await countApi();
  check("context-menu delete works", !!gone2 && !afterCtx.some((d) => d.title === DOC3), "removed " + DOC3 + " · count=" + countAfterCtx);

  // --- 10. clear button is confirm-guarded --------------------------
  await c.evalJS(`window.confirm = () => false; document.querySelector('#kb-status').textContent = ''; 1`);
  await click("#kb-clear");
  await c.sleep(900);
  const afterCancel = await countApi();
  const cancelStatus = await statusText();
  check("cancelled clear leaves the library intact", afterCancel === countAfterCtx, countAfterCtx + " -> " + afterCancel);
  check("cancelled clear starts no work", !/clearing|removed/.test(cancelStatus), JSON.stringify(cancelStatus));

  // --- 11. stats panel reflects the library --------------------------
  const stats = await c.evalJS(`(async () => {
    const s = await (await fetch('/api/stats')).json();
    document.querySelector('#kb-stats').textContent = '';
    await (window.loadStats ? window.loadStats() : Promise.resolve());
    return { api: s.docs, cells: document.querySelectorAll('#kb-stats .stat-cell').length, text: document.querySelector('#kb-stats').textContent };
  })()`);
  check("stats endpoint reports docs", !!stats.api && typeof stats.api.count === "number", "docs.count=" + (stats.api && stats.api.count) + " bytes=" + (stats.api && stats.api.bytes));
  check("stats panel renders cells", stats.cells >= 3 && /documents/.test(stats.text), stats.cells + " cell(s) · " + JSON.stringify(stats.text.slice(0, 80)));
} catch (e) {
  check("ui library smoke threw", false, String((e && e.message) || e));
} finally {
  // ------------------------------------------------------------ cleanup --
  await c.evalJS(`if (window.__origConfirm) window.confirm = window.__origConfirm; 1`);
  const leftovers = (await apiDocs()).filter((d) => touched.includes(d.id)).map((d) => d.id);
  for (const id of leftovers) await c.evalJS(`fetch('/api/doc/${id}', { method: 'DELETE' }).then(r => r.status)`);
  await c.evalJS(`if (window.refreshLibrary) window.refreshLibrary(); 1`);
  await c.sleep(900);

  const finalDocs = await apiDocs();
  const finalIds = finalDocs.map((d) => d.id);
  const finalCount = await countApi();
  const missing = preDocs.filter((id) => !finalIds.includes(id));
  const stillThere = touched.filter((id) => finalIds.includes(id));
  check("cleanup removed every doc this run created", stillThere.length === 0, "created " + touched.length + ", still present " + stillThere.length + (stillThere.length ? " · ids " + stillThere.join(",") : ""));
  check("pre-existing docs untouched", missing.length === 0, preDocs.length + " before, " + finalIds.length + " after" + (missing.length ? " · missing " + missing.join(",") : ""));
  check("library count back to baseline", finalCount === baseCount, baseCount + " -> " + finalCount);
  const uiBack = await countUi();
  check("sidebar count re-synced", uiBack === baseCount, "ui=" + uiBack);

  const convIds = await c.evalJS(`fetch('/api/conversations').then(r => r.json()).then(j => j.items.map(x => x.id))`);
  check("no conversations were created", convIds.length === preConvs.length, preConvs.length + " -> " + convIds.length);

  const errs = await c.evalJS(`window.__errs || []`);
  check("no page errors during the run", errs.length === 0, errs.length ? errs.slice(0, 3).join(" | ") : "clean");
}

summary();
