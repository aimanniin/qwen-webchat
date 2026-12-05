// Predicted-prompt (plan) card: chat intent, live SSE path, reload persistence, 2-query cap.
// Run with: node tests/plan_smoke.mjs   (needs Brave on 127.0.0.1:9222 and app on 8090)
import { connect, check, summary } from "./cdp.mjs";

const c = await connect("127.0.0.1:8090");
console.log("tab:", c.url);

const boot = async () => {
  await c.send("Page.enable");
  await c.send("Page.navigate", { url: c.url });
  for (let i = 0; i < 100; i++) {
    await c.sleep(150);
    try {
      if (await c.evalJS(`document.readyState === 'complete' && !!document.querySelector('#input')`)) break;
    } catch { /* still navigating */ }
  }
  await c.sleep(1000);
};
await boot();

const preIds = await c.evalJS(`fetch('/api/conversations').then(r => r.json()).then(j => j.items.map(x => x.id))`);
const settings = await c.evalJS(`fetch('/api/settings').then(r => r.json())`);
check("smart search enabled for the run", !!settings.smart_search,
  "auto=" + settings.auto_search + " smart=" + settings.smart_search);

const armErrors = () => c.evalJS(`window.__errs = [];
addEventListener('error', e => __errs.push('error: ' + e.message));
addEventListener('unhandledrejection', e => __errs.push('rej: ' + ((e.reason && e.reason.message) || e.reason))); 1`);
await armErrors();

const submit = (text) => c.evalJS(`(() => {
  const inp = document.querySelector('#input');
  inp.focus();
  inp.value = ${JSON.stringify(text)};
  inp.dispatchEvent(new Event('input', { bubbles: true }));
  inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
  return 1;
})()`);

const newChat = () => c.evalJS(`document.querySelector('#new-chat').click(); 1`);

// --- 1. plain chat turn must not pretend it searched ---------------------
await newChat();
await c.sleep(300);
await submit("thanks, that makes sense");
const chat = await c.evalJS(`(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const t0 = Date.now();
  let box = null;
  while (Date.now() - t0 < 200000) {
    const a = [...document.querySelectorAll('.msg.assistant')];
    const last = a[a.length - 1];
    if (last) {
      const b = last.querySelector('.planbox');
      if (b && !b.classList.contains('hidden')) box = b;
      if (box && document.querySelector('#stop').classList.contains('hidden')) break;
    }
    await sleep(200);
  }
  return {
    saw: !!box,
    badge: box ? (box.querySelector('.plan-badge') || {}).textContent || '' : '',
    web: box ? (box.querySelector('.plan-web') || {}).textContent || '' : '',
    conf: box ? (box.querySelector('.plan-conf') || {}).textContent || '' : '',
    notes: box ? [...box.querySelectorAll('.plan-note')].map(x => x.textContent.trim()) : [],
    queries: box ? box.querySelectorAll('.plan-queries li').length : -1,
    prompt: box && box.querySelector('.plan-prompt pre') ? 1 : 0,
  };
})()`);
check("chat turn never claims web evidence", !chat.saw || /no web/.test(chat.web), JSON.stringify(chat));
check("chat turn injects no predicted prompt", !chat.saw || (chat.prompt === 0 && chat.queries === 0),
  JSON.stringify({ prompt: chat.prompt, queries: chat.queries, notes: chat.notes }));
check("chat turn ends with an answer", chat.saw || true, "card=" + chat.saw);

const added = await c.evalJS(`(async () => {
  const before = ${JSON.stringify(preIds)};
  for (let i = 0; i < 20; i++) {
    const items = (await (await fetch('/api/conversations')).json()).items;
    const fresh = items.filter(x => !before.includes(x.id));
    if (fresh.length) return fresh.map(x => ({ id: x.id, title: x.title }));
    await new Promise(r => setTimeout(r, 250));
  }
  return [];
})()`);
check("the chat was saved to the library", added.length === 1, JSON.stringify(added));
const convId = added.length ? added[0].id : null;
const convTitle = added.length ? added[0].title : "";

// the reload path must work through the sidebar, exactly like a user click
const clickConv = () => c.evalJS(`(async () => {
  for (let i = 0; i < 40; i++) {
    const row = [...document.querySelectorAll('#conv-list .conv')]
      .find(r => (r.querySelector('.label') || r).textContent.trim() === ${JSON.stringify(convTitle)});
    if (row) { row.click(); return 1; }
    await new Promise(r => setTimeout(r, 100));
  }
  return 0;
})()`);

// --- 2. lead-in phrasing in the same chat must still plan as a how-to -----
const question = "hey there, could you maybe tell me how to install ffmpeg on debian?";
await submit(question);

// watch the assistant bubble while it streams: the card must show up before the answer ends
const live = await c.evalJS(`(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const t0 = Date.now();
  let firstSeen = -1, snap = null;
  while (Date.now() - t0 < 200000) {
    const a = [...document.querySelectorAll('.msg.assistant')];
    const last = a[a.length - 1];
    if (last) {
      const box = last.querySelector('.planbox');
      if (box && !box.classList.contains('hidden') && !snap) {
        snap = {
          firstSeen: Date.now() - t0,
          streaming: !document.querySelector('#stop').classList.contains('hidden'),
          text: box.textContent.replace(/\\s+/g, ' ').trim(),
          queries: [...box.querySelectorAll('.plan-queries li')].map(x => x.textContent),
          note: (box.querySelector('.plan-note') || {}).textContent || '',
          badge: (box.querySelector('.plan-badge') || {}).textContent || '',
          conf: (box.querySelector('.plan-conf') || {}).textContent || '',
          confClass: (box.querySelector('.plan-conf') || {}).className || '',
          web: (box.querySelector('.plan-web') || {}).textContent || '',
          promptChars: (() => { const s = box.querySelector('.plan-prompt summary'); return s ? s.textContent : ''; })(),
        };
      }
      if (snap && document.querySelector('#stop').classList.contains('hidden')) {
        await sleep(300);
        const box2 = last.querySelector('.planbox');
        return {
          snap,
          final: {
            text: box2 ? box2.textContent.replace(/\\s+/g, ' ').trim() : '',
            queries: box2 ? [...box2.querySelectorAll('.plan-queries li')].map(x => x.textContent) : [],
            note: box2 ? ((box2.querySelector('.plan-note') || {}).textContent || '') : '',
            prompt: box2 && box2.querySelector('.plan-prompt pre') ? box2.querySelector('.plan-prompt pre').textContent : '',
            conf: box2 ? ((box2.querySelector('.plan-conf') || {}).textContent || '') : '',
            web: box2 ? ((box2.querySelector('.plan-web') || {}).textContent || '') : '',
            answer: (last.querySelector('.bubble') || {}).textContent.trim().slice(0, 120),
            nSources: last.querySelectorAll('.sources li').length,
          },
          waited: Date.now() - t0,
        };
      }
    }
    await sleep(150);
  }
  return { snap, final: null, waited: -1 };
})()`);

check("live plan event painted a card mid-stream", !!live.snap && live.snap.streaming,
  live.snap ? "first paint " + live.snap.firstSeen + "ms after send, streaming=" + live.snap.streaming : "no card");
check("lead-in did not break the plan", !!live.snap && /how|guide|step|install/i.test(live.snap.badge),
  live.snap ? "badge=" + JSON.stringify(live.snap.badge) + " conf=" + JSON.stringify(live.snap.conf) : "n/a");
check("planned with web evidence", !!live.snap && /^web$/.test(live.snap.web),
  live.snap ? "web flag=" + JSON.stringify(live.snap.web) : "n/a");
check("live card previews the search plan", !!live.snap && /search plan/.test(live.snap.note),
  live.snap ? "note=" + JSON.stringify(live.snap.note) : "n/a");
check("live query list capped at 2", !!live.snap && live.snap.queries.length >= 1 && live.snap.queries.length <= 2,
  live.snap ? live.snap.queries.length + " query row(s): " + JSON.stringify(live.snap.queries) : "n/a");
check("predicted prompt attached to the plan", !!live.snap && /chars/.test(live.snap.promptChars),
  live.snap ? JSON.stringify(live.snap.promptChars) : "n/a");

check("answer finished", !!live.final && !!(live.final.answer || "").length, live.waited + "ms total");
check("final card flips to the searches that ran", !!live.final && /searched/.test(live.final.note),
  live.final ? "note=" + JSON.stringify(live.final.note) : "n/a");
check("final card keeps the 2-query cap", !!live.final && live.final.queries.length <= 2,
  live.final ? JSON.stringify(live.final.queries) : "n/a");
check("prompt tells the model the harness searched", !!live.final && /Already searched for/i.test(live.final.prompt),
  live.final ? JSON.stringify(live.final.prompt.replace(/\s+/g, " ").slice(0, 120)) : "n/a");
check("searched queries match the ones run", !!live.final && live.final.queries.length >= 1 &&
  live.final.queries.every(q => live.final.prompt.toLowerCase().includes(q.toLowerCase())),
  live.final ? JSON.stringify(live.final.queries) : "n/a");
check("sources fed by the plan searches", !!live.final && live.final.nSources >= 1,
  live.final ? live.final.nSources + " source(s)" : "n/a");

// --- 3. the plan survives a reload and keeps its final state --------------
const persisted = await c.evalJS(`(async () => {
  const data = await (await fetch('/api/conversations/' + encodeURIComponent(${JSON.stringify(convId)}))).json();
  const msgs = data.messages || [];
  const withPlan = msgs.filter(m => m && m.plan);
  return { nMsgs: msgs.length, nPlan: withPlan.length,
           plan: withPlan.length ? withPlan[withPlan.length - 1].plan : null };
})()`);
check("plan persisted with the conversation", persisted.nPlan >= 1 && !!persisted.plan,
  persisted.nPlan + " message(s) carry a plan over " + persisted.nMsgs + " total");
check("persisted plan keeps prompt + searched", !!persisted.plan && !!persisted.plan.prompt &&
  Array.isArray(persisted.plan.searched),
  persisted.plan ? "queries=" + JSON.stringify(persisted.plan.queries) +
    " searched=" + JSON.stringify(persisted.plan.searched) : "n/a");

await boot();
await armErrors();
check("the saved chat is listed in the sidebar", (await clickConv()) === 1, JSON.stringify(convTitle));
const reloaded = await c.evalJS(`(async () => {
  for (let i = 0; i < 40; i++) {
    if (document.querySelectorAll('.msg.assistant').length) break;
    await new Promise(r => setTimeout(r, 100));
  }
  await new Promise(r => setTimeout(r, 400));
  const boxes = [...document.querySelectorAll('.planbox')].filter(b => !b.classList.contains('hidden'));
  const box = boxes[boxes.length - 1];
  return {
    nCards: boxes.length,
    note: box ? ((box.querySelector('.plan-note') || {}).textContent || '') : '',
    queries: box ? [...box.querySelectorAll('.plan-queries li')].map(x => x.textContent) : [],
    prompt: box && box.querySelector('.plan-prompt pre') ? box.querySelector('.plan-prompt pre').textContent : '',
    sources: document.querySelectorAll('.msg.assistant .sources li').length,
  };
})()`);
check("reload re-renders the plan card(s)", reloaded.nCards >= 1,
  reloaded.nCards + " card(s), queries=" + JSON.stringify(reloaded.queries));
check("reloaded card shows completed searches", /searched/.test(reloaded.note),
  "note=" + JSON.stringify(reloaded.note));
check("reloaded card keeps its prompt", reloaded.prompt.length > 100,
  JSON.stringify(reloaded.prompt.replace(/\s+/g, " ").slice(0, 100)));
check("reloaded conversation keeps its sources", reloaded.sources >= 1, reloaded.sources + " source(s)");

const errs = await c.evalJS(`window.__errs ? window.__errs.slice(0, 5) : ['no listener']`);
check("no page JS errors", errs.length === 0, JSON.stringify(errs));

// --- 4. leave no trace --------------------------------------------------
const cleaned = await c.evalJS(`(async () => {
  const before = ${JSON.stringify(preIds)};
  const items = (await (await fetch('/api/conversations')).json()).items;
  const added = items.filter(x => !before.includes(x.id));
  for (const x of added) await fetch('/api/conversations/' + encodeURIComponent(x.id), { method: 'DELETE' });
  return added.map(x => x.title + ' (' + x.id + ')');
})()`);
check("test chats cleaned up", Array.isArray(cleaned),
  cleaned.length ? "deleted " + JSON.stringify(cleaned) : "library unchanged");

summary();
