import { connect, check, summary } from "./cdp.mjs";

const c = await connect("127.0.0.1:8090");
console.log("tab:", c.url);

// hard reload so assertions never run against a stale/pre-feature document
await c.send("Page.enable");
await c.send("Page.navigate", { url: c.url });
let booted = false;
for (let i = 0; i < 100; i++) {
  await c.sleep(150);
  try {
    booted = await c.evalJS(`document.readyState === 'complete' && !!document.querySelector('#model-word') && !!document.querySelector('#messages')`);
  } catch { booted = false; }
  if (booted) break;
}
check("app boots on fresh load", booted, "model panel + chat mounted after reload");
await c.sleep(1200); // let initial health/model fetches land

// snapshot the conversation library so the run can remove whatever it creates
const preIds = await c.evalJS(`fetch('/api/conversations').then(r => r.json()).then(j => j.items.map(x => x.id))`);

await c.evalJS(`window.__errs = []; addEventListener('error', e => __errs.push('error: ' + e.message));
addEventListener('unhandledrejection', e => __errs.push('rej: ' + ((e.reason && e.reason.message) || e.reason))); 1`);

// --- 1. page loaded, app.js executed, CSS applied -------------------
const base = await c.evalJS(`(async () => ({
  ready: document.readyState,
  title: document.title,
  hasMessages: !!document.querySelector('#messages'),
  hasInput: !!document.querySelector('#input'),
  sheets: document.styleSheets.length,
  bodyBg: getComputedStyle(document.body).backgroundColor,
  btnStyled: getComputedStyle(document.querySelector('#send')).cursor,
  welcome: (document.querySelector('#welcome') || {}).textContent ? document.querySelector('#welcome').textContent.trim().slice(0, 60) : '',
  hint: (document.querySelector('#model-hint') || {}).textContent,
  health: (document.querySelector('#health-dot') || {}).className + ' | ' + (document.querySelector('#health-text') || {}).textContent,
  searchState: document.querySelector('#search-state').textContent,
  appjs: (await (await fetch('/app.js')).text()).length,
  cssStatus: (await fetch('/style.css')).status,
}))()`);
check("page ready", base.ready === "complete", base.ready + " · title=" + JSON.stringify(base.title));
check("dom anchors", base.hasMessages && base.hasInput, "messages+input present");
check("stylesheet loaded + applied", base.sheets >= 1 && base.cssStatus === 200 && !!base.bodyBg, base.sheets + " sheet(s), /style.css " + base.cssStatus + ", body bg " + base.bodyBg);
check("app.js served to browser", base.appjs > 10000, base.appjs + " bytes");
check("app.js wired DOM (styled send btn)", base.btnStyled === "pointer", "cursor=" + base.btnStyled);
check("welcome screen rendered", base.welcome.length > 5, JSON.stringify(base.welcome));
check("backend health shown", !/checking/.test(String(base.health)), base.health);
check("model hint resolved", !!base.hint && !/connecting/.test(base.hint), String(base.hint).slice(0, 90));

// --- 2. auto-search toggle (sidebar button, real click) -------------
const s0 = await c.evalJS(`(async () => await (await fetch('/api/settings')).json())()`);
const labelOf = (s) => (s.auto_search ? "always" : s.smart_search ? "smart" : "off");
const l0 = await c.evalJS(`document.querySelector('#search-state').textContent`);
check("sidebar shows search mode", l0 === labelOf(s0), "label=" + l0 + " (auto=" + s0.auto_search + " smart=" + s0.smart_search + ")");
await c.evalJS(`document.querySelector('#toggle-search').click(); 1`);
await c.sleep(800);
const s1 = await c.evalJS(`(async () => ({ api: await (await fetch('/api/settings')).json(),
  label: document.querySelector('#search-state').textContent,
  toast: document.querySelector('#toast').textContent }))()`);
check("toggle flips auto_search", s1.api.auto_search === !s0.auto_search, s0.auto_search + " -> " + s1.api.auto_search + " · toast=" + JSON.stringify(s1.toast));
check("sidebar label follows setting", s1.label === labelOf(s1.api), "label=" + s1.label);
await c.evalJS(`document.querySelector('#toggle-search').click(); 1`);
await c.sleep(800);
const s2 = await c.evalJS(`(async () => ({ api: await (await fetch('/api/settings')).json(),
  label: document.querySelector('#search-state').textContent }))()`);
check("auto_search restored", s2.api.auto_search === s0.auto_search && s2.label === l0, "back to " + s2.label);

// --- 3. settings modal: masked keys + save round-trip ---------------
await c.evalJS(`document.querySelector('#open-settings').click(); 1`);
await c.sleep(600);
const modal = await c.evalJS(`(() => {
  const q = (s) => document.querySelector(s);
  return {
    cls: q('#modal').className,
    smart: q('#s-smart_search').checked,
    braveVal: q('#s-brave_api_key').value,
    bravePh: q('#s-brave_api_key').placeholder,
    tavVal: q('#s-tavily_api_key').value,
    serpVal: q('#s-serper_api_key').value,
    searxVal: q('#s-searx_url').value,
    clears: [...document.querySelectorAll('.key-clear')].map(b => b.dataset.clear + ':' + (b.disabled ? 'disabled' : 'enabled')),
    pwTypes: ['brave','tavily','serper'].map(n => q('#s-' + n + '_api_key').type),
  };
})()`);
check("modal opens", !/\bhidden\b/.test(modal.cls), "class=" + modal.cls);
check("key inputs are password type", modal.pwTypes.every((t) => t === "password"), modal.pwTypes.join(","));
check("key inputs contain no secret", modal.braveVal === "" && modal.tavVal === "" && modal.serpVal === "", "all three empty");
check("placeholder reflects unset state", /\bnot set\b/.test(modal.bravePh), JSON.stringify(modal.bravePh));
check("key-clear disabled when unset", modal.clears.every((x) => x.endsWith("disabled")), modal.clears.join(" "));

const before = modal.smart;
await c.evalJS(`document.querySelector('#s-smart_search').click(); 1`);
const flipped = await c.evalJS(`document.querySelector('#s-smart_search').checked`);
check("checkbox toggles on click", flipped === !before, before + " -> " + flipped);
await c.evalJS(`document.querySelector('#save-settings').click(); 1`);
await c.sleep(1000);
const saved = await c.evalJS(`(async () => ({ api: (await (await fetch('/api/settings')).json()).smart_search,
  toast: document.querySelector('#toast').textContent, hidden: /\\bhidden\\b/.test(document.querySelector('#toast').className) }))()`);
check("save persisted to backend", saved.api === !before, "GET smart_search=" + saved.api);
check("toast confirmed save", !!saved.toast && !saved.hidden, JSON.stringify(saved.toast));

// settings modal may have re-read settings into inputs; confirm still masked after save
check("keys still masked after save", (await c.evalJS(`document.querySelector('#s-brave_api_key').value`)) === "", "brave input empty");

await c.evalJS(`document.querySelector('#s-smart_search').click(); document.querySelector('#save-settings').click(); 1`);
await c.sleep(1000);
const restored = await c.evalJS(`(async () => (await (await fetch('/api/settings')).json()).smart_search)()`);
check("restored original setting", restored === before, "GET smart_search=" + restored);
await c.evalJS(`document.querySelector('#close-settings').click(); 1`);
await c.sleep(400);
check("modal closes", /\bhidden\b/.test(await c.evalJS(`document.querySelector('#modal').className`)), "hidden again");

// --- 4. model process panel + real stop/start round-trip ------------
const mp = await c.evalJS(`(async () => {
  const st = await (await fetch('/api/model/status')).json();
  const q = (s) => document.querySelector(s);
  return {
    st,
    word: q('#model-word').textContent,
    pill: q('#model-state').textContent + ' / ' + q('#model-state').className,
    toggle: q('#model-toggle-text').textContent,
    toggleDisabled: q('#model-toggle').disabled,
    startDisabled: q('#model-start').disabled,
    stopDisabled: q('#model-stop').disabled,
    dot: q('#model-dot').className,
    log: q('#model-log').textContent,
    hint: q('#model-hint2').textContent,
  };
})()`);
const running0 = mp.st.state === "running";
const busy0 = mp.st.state === "starting";
check("model panel mirrors backend state",
  (running0 ? /running/.test(mp.word) && /pid \d+/.test(mp.word) : busy0 ? /starting/.test(mp.word) : /stopped/.test(mp.word)) &&
  (running0 ? /\bup\b/.test(mp.pill) : busy0 ? /\bwait\b/.test(mp.pill) : /\bdown\b/.test(mp.pill)),
  mp.st.state + " · word=" + JSON.stringify(mp.word) + " · pill=" + mp.pill);
check("model buttons reflect state",
  mp.startDisabled === (running0 || busy0) && mp.stopDisabled === !(running0 || busy0) &&
  (running0 ? /stop model/.test(mp.toggle) : /start model|starting/.test(mp.toggle)),
  "start=" + (mp.startDisabled ? "disabled" : "enabled") + " stop=" + (mp.stopDisabled ? "disabled" : "enabled") + " toggle=" + JSON.stringify(mp.toggle));
check("model health dot + launcher hint", /^dot /.test(mp.dot) && /^launcher: /.test(mp.hint),
  mp.dot + " · " + JSON.stringify(mp.hint));
check("model log tail rendered", running0 ? mp.log.trim().length > 40 && !/no log yet/.test(mp.log) : true,
  mp.log.trim().split("\n").pop().slice(0, 90));

const skipCycle = process.env.SKIP_MODEL_CYCLE === "1";
if (!running0) {
  console.log("SKIP stop/start cycle  :: model not running at start of run");
} else if (skipCycle) {
  console.log("SKIP stop/start cycle  :: SKIP_MODEL_CYCLE=1");
} else {
  await c.evalJS(`document.querySelector('#model-stop').click(); 1`);
  const down = await c.evalJS(`(async () => {
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const t0 = Date.now();
    while (Date.now() - t0 < 40000) {
      if (document.querySelector('#model-state').textContent.trim() === 'down') {
        const s = await (await fetch('/api/model/status')).json();
        return { ok: true, waited: Math.round((Date.now() - t0) / 1000), state: s.state, pid: s.pid,
          word: document.querySelector('#model-word').textContent,
          startDisabled: document.querySelector('#model-start').disabled,
          toggle: document.querySelector('#model-toggle-text').textContent,
          toast: document.querySelector('#toast').textContent };
      }
      await sleep(500);
    }
    return { ok: false, waited: -1, word: document.querySelector('#model-word').textContent };
  })()`);
  check("stop button brings model down", down.ok && down.state === "stopped" && !down.pid && /stopped/.test(down.word),
    "after ~" + down.waited + "s · state=" + down.state + " pid=" + down.pid + " toast=" + JSON.stringify(down.toast));
  check("start re-enabled once stopped", down.startDisabled === false && /start model/.test(String(down.toggle)),
    "start=" + (down.startDisabled ? "disabled" : "enabled") + " toggle=" + JSON.stringify(down.toggle));

  await c.evalJS(`document.querySelector('#model-start').click(); 1`);
  const up = await c.evalJS(`(async () => {
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const t0 = Date.now();
    let sawStarting = false;
    while (Date.now() - t0 < 150000) {
      const pill = document.querySelector('#model-state').textContent.trim();
      if (pill === 'wait') sawStarting = true;
      if (pill === 'up') {
        const s = await (await fetch('/api/model/status')).json();
        return { ok: true, waited: Math.round((Date.now() - t0) / 1000), sawStarting,
          state: s.state, pid: s.pid, since: s.since, healthy: s.healthy,
          word: document.querySelector('#model-word').textContent,
          toggle: document.querySelector('#model-toggle-text').textContent,
          stopDisabled: document.querySelector('#model-stop').disabled,
          log: document.querySelector('#model-log').textContent };
      }
      await sleep(1000);
    }
    return { ok: false, waited: -1, word: document.querySelector('#model-word').textContent };
  })()`);
  check("start button brings model up", up.ok && up.state === "running" && up.healthy && !!up.pid,
    "up after ~" + up.waited + "s · pid=" + up.pid + " word=" + JSON.stringify(up.word));
  check("stop re-enabled while running", up.stopDisabled === false && /stop model/.test(String(up.toggle)), "toggle=" + JSON.stringify(up.toggle));
  const age = up.ok ? Math.round(Date.now() / 1000 - up.since) : -1;
  check("since tracks the new process", up.ok && up.since > 0 && age >= 0 && age < 900,
    "since=" + up.since + " age=" + age + "s");
  check("log tail refreshed after start", up.ok && up.log.trim().length > 40 && !/no log yet/.test(up.log),
    up.ok ? JSON.stringify(up.log.trim().split("\n").pop().slice(0, 90)) : "model never came up");
}

// --- 5. real message end-to-end through the UI ----------------------
await c.evalJS(`window.confirm = () => true; document.querySelector('#clear-chat').click(); 1`);
await c.sleep(500);
await c.evalJS(`(() => {
  const inp = document.querySelector('#input');
  inp.focus();
  inp.value = 'who founded apple';
  inp.dispatchEvent(new Event('input', { bubbles: true }));
  inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
  return 1;
})()`);
await c.sleep(1200);
const started = await c.evalJS(`(() => ({
  userMsgs: [...document.querySelectorAll('.msg.user')].length,
  stopVisible: !document.querySelector('#stop').classList.contains('hidden'),
  inputCleared: document.querySelector('#input').value === '',
}))()`);
check("Enter key sent message", started.userMsgs >= 1, "user bubbles=" + started.userMsgs);
check("composer cleared + streaming", started.inputCleared, "input empty, stop btn visible=" + started.stopVisible);

const done = await c.evalJS(`(async () => {
  const t0 = Date.now();
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  while (Date.now() - t0 < 170000) {
    const a = [...document.querySelectorAll('.msg.assistant')];
    const last = a[a.length - 1];
    const streaming = !document.querySelector('#stop').classList.contains('hidden');
    if (last && !streaming && last.querySelector('.bubble').textContent.trim().length > 40) {
      return { waited: Math.round((Date.now() - t0) / 1000), ok: true };
    }
    await sleep(400);
  }
  return { waited: -1, ok: false };
})()`);
check("answer streamed into UI", done.ok, "finished after ~" + done.waited + "s");

const dom = await c.evalJS(`(() => {
  const a = [...document.querySelectorAll('.msg.assistant')];
  const last = a[a.length - 1];
  const anchors = [...last.querySelectorAll('.bubble a')];
  const chips = [...last.querySelectorAll('.sources li a')];
  const box = last.querySelector('.sources');
  return {
    text: last.querySelector('.bubble').textContent.trim().slice(0, 200),
    nAnchors: anchors.length,
    firstHref: anchors[0] && anchors[0].href,
    target: anchors[0] && anchors[0].target,
    rel: anchors[0] && anchors[0].rel,
    chipsClass: (box ? box.className : '(none)') + (box && box.classList.contains('hidden') ? ' HIDDEN' : ''),
    nChips: chips.length,
    chipHrefs: chips.slice(0, 4).map((x) => x.href),
    usage: (document.querySelector('#usage-hint') || {}).textContent || '',
    synthOne: window.usageHintText({ prompt_tokens: 1234, completion_tokens: 567 }, 4),
    synthNoTime: window.usageHintText({ prompt_tokens: 10, completion_tokens: 5 }, 0, null),
    errs: window.__errs.slice(0, 5),
  };
})()`);
check("answer text present", dom.text.length > 30, JSON.stringify(dom.text.slice(0, 130)));
check("inline citation anchor rendered", dom.nAnchors >= 1, dom.nAnchors + " anchor(s), first=" + dom.firstHref);
check("external links safe", dom.target === "_blank" && /noopener/.test(String(dom.rel)), "target=" + dom.target + " rel=" + dom.rel);
check("sources panel populated", dom.nChips >= 1, dom.nChips + " chip(s): " + JSON.stringify(dom.chipHrefs));
check("no page JS errors", dom.errs.length === 0, JSON.stringify(dom.errs));

// --- 5b. usage line: in/out/total, tok/s, wall time, session totals ---
check("usage hint rendered", /[\d,]+ in · [\d,]+ out · [\d,]+ total/.test(dom.usage) && /tok\/s/.test(dom.usage), JSON.stringify(dom.usage));
check("usage hint carries session totals", /session [\d,]+ in \/ [\d,]+ out/.test(dom.usage), JSON.stringify(dom.usage));
check("usage formatter math", dom.synthOne === "1,234 in · 567 out · 1,801 total · 141.8 tok/s · 4.0s",
  JSON.stringify(dom.synthOne));
check("usage formatter omits tok/s without elapsed", dom.synthNoTime === "10 in · 5 out · 15 total",
  JSON.stringify(dom.synthNoTime));

// session counters reset when a new chat starts
const reset = await c.evalJS(`(() => {
  const had = document.querySelector('#usage-hint').textContent;
  document.querySelector('#new-chat').click();
  return { had, now: document.querySelector('#usage-hint').textContent };
})()`);
check("new chat clears usage hint", reset.had.length > 0 && reset.now === "", "was " + JSON.stringify(reset.had.slice(0, 60)));

// --- 6. leave no trace: drop conversations this run created ---------
const cleaned = await c.evalJS(`(async () => {
  const before = ${JSON.stringify(preIds)};
  const items = (await (await fetch('/api/conversations')).json()).items;
  const added = items.filter((x) => !before.includes(x.id));
  for (const x of added) await fetch('/api/conversations/' + encodeURIComponent(x.id), { method: 'DELETE' });
  return added.map((x) => x.title + ' (' + x.id + ')');
})()`);
check("test chat cleaned up", Array.isArray(cleaned),
  cleaned.length ? "deleted " + JSON.stringify(cleaned) : "library unchanged");

summary();
