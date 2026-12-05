/* qwen-webchat frontend — vanilla JS, no build step */
(() => {
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};

/* ------------------------------------------------------------------ state */
const state = {
  convId: null,
  messages: [],          // {role, content, sources?, trace?}
  settings: {},
  autoSearch: false,
  searchOnce: false,
  busy: false,
  controller: null,
  learned: 0,
  model: null,           // last /api/model/status payload
};

/* ------------------------------------------------------------------ utils */
function toast(msg, ms = 2200) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add("hidden"), ms);
}

const fmtNum = n => (n == null ? "0" : n.toLocaleString());

// usage line: in / out / total for this reply, throughput, wall time, session totals
function usageHintText(usage, elapsed, session) {
  const u = usage || {};
  const pin = u.prompt_tokens || 0;
  const pout = u.completion_tokens || 0;
  const tot = pin + pout;
  const parts = [
    `${fmtNum(pin)} in · ${fmtNum(pout)} out · ${fmtNum(tot)} total`,
  ];
  if (elapsed > 0) {
    parts.push(`${(pout / elapsed).toFixed(1)} tok/s`);
    parts.push(`${Number(elapsed).toFixed(1)}s`);
  }
  if (session && (session.in || session.out)) {
    parts.push(
      `session ${fmtNum(session.in)} in / ${fmtNum(session.out)} out`,
    );
  }
  return parts.join(" · ");
}

// fold one reply's usage into the session counters and render the hint
function noteUsage(usage, elapsed) {
  const u = usage || {};
  const s = state.session || (state.session = { in: 0, out: 0 });
  s.in += u.prompt_tokens || 0;
  s.out += u.completion_tokens || 0;
  return usageHintText(u, elapsed, s);
}

function timeAgo(ts) {
  const s = Math.max(1, Math.floor(Date.now() / 1000 - ts));
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h ago";
  return Math.floor(s / 86400) + "d ago";
}

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function hostOf(url) {
  try { return new URL(url).hostname.replace(/^www\./, ""); } catch { return url || ""; }
}

/* -------------------------------------------------------------- markdown */
/* Small, safe renderer: escapes everything first, then applies structure. */
function renderMarkdown(src) {
  const blocks = [];
  let text = String(src || "").replace(/\r\n/g, "\n");

  // fenced code -> placeholder
  text = text.replace(/```([\w+-]*)\n?([\s\S]*?)(?:```|$)/g, (_m, lang, code) => {
    const i = blocks.length;
    blocks.push({ lang: lang || "", code: code.replace(/\n$/, "") });
    return `\u0000BLOCK${i}\u0000`;
  });

  const lines = text.split("\n");
  const out = [];
  let i = 0;
  let para = [];

  const flushPara = () => {
    if (!para.length) return;
    out.push(`<p>${inline(para.join(" "))}</p>`);
    para = [];
  };

  const blockRe = /^\u0000BLOCK(\d+)\u0000$/;

  while (i < lines.length) {
    const line = lines[i];

    // placeholder-only line
    const bm = line.trim().match(blockRe);
    if (bm) {
      flushPara();
      const b = blocks[+bm[1]];
      out.push(
        `<pre class="code${b.lang ? " has-lang" : ""}"><code data-lang="${escapeHtml(b.lang)}">` +
        escapeHtml(b.code) +
        `</code><span class="code-lang">${escapeHtml(b.lang)}</span>` +
        `<button class="copy-btn">copy</button></pre>`
      );
      i++; continue;
    }

    if (!line.trim()) { flushPara(); i++; continue; }

    // heading
    let m = line.match(/^(#{1,6})\s+(.*)$/);
    if (m) {
      flushPara();
      const lvl = Math.min(6, m[1].length);
      out.push(`<h${lvl}>${inline(m[2])}</h${lvl}>`);
      i++; continue;
    }

    // hr
    if (/^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/.test(line)) {
      flushPara(); out.push("<hr>"); i++; continue;
    }

    // blockquote
    if (/^\s*>\s?/.test(line)) {
      flushPara();
      const buf = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        buf.push(lines[i].replace(/^\s*>\s?/, ""));
        i++;
      }
      out.push(`<blockquote>${inline(buf.join(" "))}</blockquote>`);
      continue;
    }

    // table
    if (/\|/.test(line) && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1])) {
      flushPara();
      const rows = [];
      const splitRow = r => r.replace(/^\s*\|/, "").replace(/\|\s*$/, "").split("|").map(c => c.trim());
      const head = splitRow(line);
      i += 2;
      while (i < lines.length && /\|/.test(lines[i]) && lines[i].trim()) {
        rows.push(splitRow(lines[i])); i++;
      }
      out.push(
        "<table><thead><tr>" + head.map(h => `<th>${inline(h)}</th>`).join("") + "</tr></thead><tbody>" +
        rows.map(r => "<tr>" + r.map(c => `<td>${inline(c)}</td>`).join("") + "</tr>").join("") +
        "</tbody></table>"
      );
      continue;
    }

    // lists
    if (/^\s*([-*+]|\d+[.)])\s+/.test(line)) {
      flushPara();
      const ordered = /^\s*\d+[.)]\s+/.test(line);
      const items = [];
      while (i < lines.length && /^\s*([-*+]|\d+[.)])\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*([-*+]|\d+[.)])\s+/, ""));
        i++;
        // continuation lines
        while (i < lines.length && lines[i].trim() && !/^\s*([-*+]|\d+[.)])\s+/.test(lines[i]) &&
               !/^\s*(#{1,6}\s|>\s?)/.test(lines[i]) && !blockRe.test(lines[i].trim())) {
          items[items.length - 1] += " " + lines[i].trim();
          i++;
        }
      }
      const tag = ordered ? "ol" : "ul";
      out.push(`<${tag}>` + items.map(t => `<li>${inline(t)}</li>`).join("") + `</${tag}>`);
      continue;
    }

    para.push(line.trim());
    i++;
  }
  flushPara();
  return out.join("\n");

  function inline(s) {
    let t = escapeHtml(s);
    // inline code first (protect content)
    const codes = [];
    t = t.replace(/`([^`]+)`/g, (_m, c) => {
      codes.push(c);
      return `\u0001C${codes.length - 1}\u0001`;
    });
    // links [text](url)
    t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      (_m, label, url) => `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`);
    // bare urls
    t = t.replace(/(^|[\s(])(https?:\/\/[^\s<)\]]+)/g,
      (_m, pre, url) => `${pre}<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`);
    // bold / italic / strike
    t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    t = t.replace(/(^|[\s(])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    t = t.replace(/(^|[\s(])_([^_\n]+)_/g, "$1<em>$2</em>");
    t = t.replace(/~~([^~]+)~~/g, "<del>$1</del>");
    // restore inline code
    t = t.replace(/\u0001C(\d+)\u0001/g, (_m, n) => `<code>${codes[+n]}</code>`);
    return t;
  }
}

/* ---------------------------------------------------------------- messages */
const messagesEl = $("#messages");

function scrollBottom(force = false) {
  const near = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 220;
  if (force || near) messagesEl.scrollTop = messagesEl.scrollHeight;
}

function hideWelcome() {
  const w = $("#welcome");
  if (w) w.style.display = "none";
}
function showWelcome() {
  const w = $("#welcome");
  if (w) w.style.display = "";
}

function addUserMessage(text) {
  hideWelcome();
  const node = el("div", "msg user");
  node.innerHTML = `<div class="avatar">you</div><div class="body">
      <div class="who">you</div><div class="bubble"></div></div>`;
  node.querySelector(".bubble").textContent = text;
  messagesEl.appendChild(node);
  scrollBottom(true);
}

function addAssistantShell() {
  const node = el("div", "msg assistant");
  node.innerHTML = `<div class="avatar">q</div><div class="body">
      <div class="who">qwen36</div>
      <div class="planbox hidden"></div>
      <div class="activity hidden"></div>
      <div class="thinkbox hidden"><details open><summary>thinking…</summary><pre class="thinktext"></pre></details></div>
      <div class="bubble"><span class="statusline"><span class="spinner"></span><span class="statustext">thinking…</span></span></div>
      <div class="sources hidden"></div>
      <div class="tracebox hidden"></div>
      <div class="msg-actions"></div>
    </div>`;
  messagesEl.appendChild(node);
  scrollBottom(true);
  return {
    node,
    activity: node.querySelector(".activity"),
    think: node.querySelector(".thinkbox"),
    thinkDetails: node.querySelector(".thinkbox details"),
    thinkText: node.querySelector(".thinktext"),
    thinkRaw: "",
    planbox: node.querySelector(".planbox"),
    bubble: node.querySelector(".bubble"),
    sources: node.querySelector(".sources"),
    tracebox: node.querySelector(".tracebox"),
    actions: node.querySelector(".msg-actions"),
    raw: "",
    finished: false,
  };
}

/* the "smart predicted prompt" preview: what the model was told to expect */
function renderPlan(m, plan) {
  if (!m || !m.planbox || !plan) return;
  const list = (arr, cls) => (arr && arr.length)
    ? `<ul class="${cls}">` + arr.map(x => `<li>${escapeHtml(x)}</li>`).join("") + `</ul>`
    : "";
  const promptBlock = plan.prompt
    ? `<details class="plan-prompt"><summary>predicted prompt · ${plan.prompt.length} chars</summary>
         <pre>${escapeHtml(plan.prompt)}</pre></details>`
    : `<div class="plan-note">chat intent · no prompt injected</div>`;
  m.planbox.innerHTML = `
    <div class="plan-head">
      <span class="plan-badge">${escapeHtml(plan.label || plan.task || "plan")}</span>
      <span class="plan-subject">${escapeHtml(plan.subject || "")}</span>
      <span class="plan-conf ${escapeHtml(plan.confidence || "")}">${escapeHtml(plan.confidence || "")}</span>
      <span class="plan-web">${plan.needs_web ? "web" : "no web"}</span>
    </div>
    <div class="plan-body">
      ${list(plan.sub_questions, "plan-subs")}
      ${(plan.queries && plan.queries.length)
        ? `<div class="plan-note">${plan.searched ? "searched" : "search plan"}</div>`
        : ""}
      ${list(plan.queries, "plan-queries")}
      ${promptBlock}
    </div>`;
  m.planbox.classList.remove("hidden");
}

function setStatus(m, text) {
  m.statusline = m.statusline || m.bubble.querySelector(".statusline");
  if (!m.statusline) return;
  if (m.statusline.parentNode !== m.bubble) m.bubble.appendChild(m.statusline);
  const t = m.statusline.querySelector(".statustext");
  if (t) t.textContent = text;
  m.statusline.classList.remove("hidden");
}

function clearStatus(m) {
  const s = m.bubble.querySelector(".statusline");
  if (s) s.remove();
}

const TOOL_META = {
  web_search: { ico: "🔍", label: "web search" },
  fetch_url: { ico: "📄", label: "read page" },
  search_knowledge: { ico: "🗂", label: "library search" },
};

function toolRow(m, name, args, running) {
  const meta = TOOL_META[name] || { ico: "🛠", label: name };
  const row = el("div", "tool" + (running ? " running" : ""));
  const q = args && (args.query || args.url) ? String(args.query || args.url) : "";
  row.innerHTML =
    `<span class="ico">${running ? "◐" : meta.ico}</span>` +
    `<span class="name">${escapeHtml(meta.label)}</span>` +
    (q ? `<span class="summary">${escapeHtml(q.slice(0, 90))}</span>` : "");
  m.activity.classList.remove("hidden");
  m.activity.appendChild(row);
  scrollBottom();
  return row;
}

function toolDone(row, summary, ok = true) {
  if (!row) return;
  row.classList.remove("running");
  if (!ok) row.classList.add("failed");
  const meta = row.querySelector(".ico");
  if (meta) meta.textContent = ok ? "✓" : "✕";
  if (summary) {
    let s = row.querySelector(".summary");
    if (!s) { s = el("span", "summary"); row.appendChild(s); }
    s.textContent = " · " + summary;
  }
  scrollBottom();
}

function renderSources(m, sources) {
  if (!sources || !sources.length) return;
  const seen = new Set();
  const uniq = sources.filter(s => s && s.url && !seen.has(s.url) && seen.add(s.url));
  if (!uniq.length) return;
  m.sources.classList.remove("hidden");
  m.sources.innerHTML =
    `<div class="hdr">sources · ${uniq.length}</div><ol>` +
    uniq.map(s => `<li><a href="${escapeHtml(s.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(s.title || hostOf(s.url))}</a><span class="u">${escapeHtml(hostOf(s.url))}</span></li>`).join("") +
    `</ol>`;
}

function renderTrace(m, trace) {
  if (!trace || !trace.length || !m.tracebox) return;
  const rows = trace.map(t => {
    const ico = (TOOL_META[t.name] || {}).ico || "⚙";
    const arg = t.args && (t.args.query || t.args.url) || "";
    return `<li><span class="ico">${ico}</span><span class="nm">${escapeHtml(t.name)}</span>` +
      (arg ? `<span class="arg">${escapeHtml(String(arg))}</span>` : "") + `</li>`;
  }).join("");
  m.tracebox.classList.remove("hidden");
  m.tracebox.innerHTML =
    `<details><summary>steps · ${trace.length}</summary><ol>${rows}</ol></details>`;
}

function addMsgActions(m) {
  if (m.actions.childElementCount) return;
  m.actions.innerHTML = `<button class="icon-btn" data-act="copy" title="Copy">⧉</button>
    <button class="icon-btn" data-act="regen" title="Regenerate">↻</button>`;
  m.actions.querySelector('[data-act="copy"]').onclick = () => {
    navigator.clipboard.writeText(m.raw).then(() => toast("copied"));
  };
  m.actions.querySelector('[data-act="regen"]').onclick = () => regenerate(m);
}

function addError(text) {
  hideWelcome();
  const node = el("div", "msg error");
  node.innerHTML = `<div class="avatar">!</div><div class="body"><div class="who">error</div>
    <div class="bubble"></div></div>`;
  node.querySelector(".bubble").textContent = text;
  messagesEl.appendChild(node);
  scrollBottom(true);
}

function renderWholeConversation() {
  messagesEl.querySelectorAll(".msg").forEach(n => n.remove());
  if (!state.messages.length) { showWelcome(); return; }
  hideWelcome();
  for (const msg of state.messages) {
    if (msg.role === "user") addUserMessage(msg.content);
    else if (msg.role === "assistant") {
      const m = addAssistantShell();
      clearStatus(m);
      m.raw = msg.content || "";
      m.bubble.innerHTML = renderMarkdown(m.raw);
      m.finished = true;
      if (msg.sources) renderSources(m, msg.sources);
      if (msg.plan) renderPlan(m, msg.plan);
      if (msg.trace) renderTrace(m, msg.trace);
      if (msg.content) addMsgActions(m);
    }
  }
  scrollBottom(true);
}

/* ---------------------------------------------------------------- streaming */
function saveConversation() {
  const title = (state.messages.find(x => x.role === "user") || {}).content || "New chat";
  fetch("/api/conversations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      id: state.convId,
      title: title.slice(0, 80).replace(/\s+/g, " "),
      messages: state.messages,
    }),
  }).then(() => loadConversations()).catch(() => {});
}

async function send(text, opts = {}) {
  text = (text || "").trim();
  if (!text || state.busy) return;

  if (!state.convId) state.convId = String(Date.now());
  const autoSearchOnce = state.searchOnce || opts.autoSearch === true;
  state.searchOnce = false;
  $("#search-once").classList.remove("on");

  state.messages.push({ role: "user", content: text });
  addUserMessage(text);
  $("#input").value = "";
  autosize();

  state.busy = true;
  $("#send").classList.add("hidden");
  $("#stop").classList.remove("hidden");

  const m = addAssistantShell();
  m.raw = "";
  m.error = null;
  let activityRows = {};
  let sources = [];
  let trace = [];
  let usage = null;
  let plan = null;

  const payload = {
    messages: state.messages.map(x => ({ role: x.role, content: x.content })),
  };
  if (autoSearchOnce) payload.auto_search = true;
  const s = state.settings;
  payload.temperature = s.temperature;
  payload.top_p = s.top_p;
  payload.top_k = s.top_k;
  payload.max_tokens = s.max_tokens;
  payload.max_tool_calls = s.max_tool_calls;
  payload.context_chars = s.context_chars;
  payload.effort = s.effort || "off";

  state.controller = new AbortController();
  let firstDelta = true;

  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: state.controller.signal,
    });
    if (!res.ok || !res.body) throw new Error("HTTP " + res.status);

    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const raw = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 2);
        if (!raw.startsWith("data:")) continue;
        let ev;
        try { ev = JSON.parse(raw.slice(5).trim()); } catch { continue; }
        handleEvent(ev);
      }
    }
  } catch (err) {
    if (err.name === "AbortError") {
      if (m.raw) finish(false);
      else { m.node.remove(); }
    } else {
      m.node.remove();
      addError("Could not reach the local server: " + err.message);
    }
  } finally {
    state.busy = false;
    state.controller = null;
    $("#send").classList.remove("hidden");
    $("#stop").classList.add("hidden");
    scrollBottom();
  }

  function handleEvent(ev) {
    if (ev.type === "plan") {
      plan = ev.plan || null;
      renderPlan(m, plan);
      return;
    }
    if (ev.type === "status") {
      setStatus(m, ev.text + "…");
      return;
    }
    if (ev.type === "tool_start") {
      clearStatus(m);
      const row = toolRow(m, ev.name, ev.args, true);
      activityRows[ev.name + (ev.args && ev.args.query ? ev.args.query : ev.args && ev.args.url || "")] = row;
      activityRows["_last"] = row;
      if (firstDelta) { firstDelta = false; }
      return;
    }
    if (ev.type === "tool_end") {
      toolDone(activityRows["_last"], ev.summary, !(ev.summary || "").startsWith("failed"));
      if (ev.sources && ev.sources.length) {
        sources = sources.concat(ev.sources);
        renderSources(m, sources);
      }
      return;
    }
    if (ev.type === "delta") {
      if (m.thinkRaw && m.thinkDetails) m.thinkDetails.open = false;
      if (firstDelta) { clearStatus(m); firstDelta = false; }
      m.bubble.classList.add("cursor");
      m.raw += ev.text;
      m.bubble.innerHTML = renderMarkdown(m.raw);
      scrollBottom();
      return;
    }
    if (ev.type === "reasoning") {
      if (!m.think) return;
      firstDelta = false;
      m.think.classList.remove("hidden");
      m.thinkRaw += ev.text;
      m.thinkText.textContent = m.thinkRaw;
      setStatus(m, "thinking…");
      scrollBottom();
      return;
    }
    if (ev.type === "done") {
      usage = ev.usage;
      if (ev.plan) { plan = ev.plan; renderPlan(m, plan); }
      if (ev.sources && ev.sources.length) { sources = ev.sources; renderSources(m, sources); }
      if (ev.text) m.raw = ev.text;
      finish(true, ev);
      return;
    }
    if (ev.type === "error") {
      clearStatus(m);
      m.error = ev.message || "something went wrong";
      finish(false);
      return;
    }
  }

  // error bubble: message + inline recovery actions (start model / retry)
  function renderChatError(m) {
    const down = /not reachable|offline|connection refused|failed to connect/i.test(m.error);
    m.bubble.innerHTML = `<div class="chat-error">⚠ ${escapeHtml(m.error)}</div>
      <div class="chat-error-actions">${down ? `<button class="pill-btn" data-act="start">⏻ start model</button>` : ""}
      <button class="pill-btn" data-act="retry">↻ retry</button></div>`;
    const startBtn = m.bubble.querySelector('[data-act="start"]');
    if (startBtn) startBtn.onclick = () => { startBtn.disabled = true; modelAction("start"); };
    m.bubble.querySelector('[data-act="retry"]').onclick = () => retryLast(m);
  }

  // retry after an error: resend the trailing user turn (failed assistant turn
  // was never committed to state.messages)
  function retryLast(m) {
    if (state.busy) return;
    let lastUser = -1;
    for (let i = state.messages.length - 1; i >= 0; i--) {
      if (state.messages[i].role === "user") { lastUser = i; break; }
    }
    if (lastUser < 0) return;
    const text = state.messages[lastUser].content;
    state.messages = state.messages.slice(0, lastUser);
    renderWholeConversation();
    send(text);
  }

  function finish(ok, ev) {
    m.finished = true;
    m.bubble.classList.remove("cursor");
    if (m.thinkRaw && m.think) {
      const sum = m.think.querySelector("summary");
      if (sum) sum.textContent = `thought · ${m.thinkRaw.length.toLocaleString()} chars`;
      if (m.thinkDetails) m.thinkDetails.open = false;
    }
    clearStatus(m);
    if (m.error) {
      m.node.classList.add("error");
      const who = m.node.querySelector(".who");
      if (who) who.textContent = "error";
      renderChatError(m);
    } else {
      m.bubble.innerHTML = renderMarkdown(m.raw || "(no response)");
      wireCodeCopy(m.bubble);
    }
    if (ok && m.raw) addMsgActions(m);
    if (ok && ev && ev.trace) { trace = ev.trace; renderTrace(m, trace); }

    if (usage) $("#usage-hint").textContent = noteUsage(usage, ev && ev.elapsed);
    if (ok && m.raw) {
      state.messages.push({
        role: "assistant",
        content: m.raw,
        sources: sources.length ? sources : undefined,
        trace: trace && trace.length ? trace : undefined,
        plan: plan || undefined,
      });
      saveConversation();
    }
    scrollBottom();
  }
}

function wireCodeCopy(root) {
  root.querySelectorAll("pre.code .copy-btn").forEach(btn => {
    btn.onclick = () => {
      const code = btn.parentElement.querySelector("code");
      navigator.clipboard.writeText(code.textContent).then(() => {
        btn.textContent = "copied";
        setTimeout(() => (btn.textContent = "copy"), 1200);
      });
    };
  });
}

function regenerate(m) {
  if (state.busy) return;
  const idx = state.messages.findIndex(x => x.role === "assistant" && x.content === m.raw);
  if (idx < 0) return;
  // drop this assistant turn and everything after, then resend last user msg
  state.messages = state.messages.slice(0, idx);
  let lastUser = -1;
  for (let i = state.messages.length - 1; i >= 0; i--) {
    if (state.messages[i].role === "user") { lastUser = i; break; }
  }
  if (lastUser < 0) return;
  const text = state.messages[lastUser].content;
  state.messages = state.messages.slice(0, lastUser);
  renderWholeConversation();
  send(text);
}

/* ------------------------------------------------------------------ health */
async function checkHealth() {
  try {
    const r = await fetch("/api/health");
    const h = await r.json();
    const dot = $("#health-dot");
    dot.className = "dot " + (h.llama ? "ok" : "bad");
    const model = (h.models && h.models[0]) || "qwen36";
    $("#health-text").textContent = h.llama
      ? `${model} · llama.cpp`
      : "llama-server offline";
    $("#model-hint").textContent = h.llama ? `⚡ ${model} @ 8080` : "⚠ llama-server offline at 8080";
    $("#kb-count").textContent = fmtNum(h.knowledge);
    if (h.model) applyModelState(h.model);
    if (h.knowledge !== state.learned) {
      state.learned = h.knowledge;
      loadKnowledge();
    }
    return h;
  } catch {
    $("#health-dot").className = "dot bad";
    $("#health-text").textContent = "backend offline";
    const mdot = $("#model-dot");
    if (mdot) mdot.className = "dot bad";
    const mword = $("#model-word");
    if (mword) mword.textContent = "backend offline";
    return null;
  }
}

/* ------------------------------------------------------------- conversations */
/* ----------------------------------------------------------- model process */
function applyModelState(m) {
  if (!m) return;
  state.model = m;
  const st = m.state || "stopped";
  const busy = st === "starting";
  const running = st === "running";

  const toggle = $("#model-toggle");
  const toggleText = $("#model-toggle-text");
  const pill = $("#model-state");
  if (toggle) toggle.disabled = busy || (!running && !m.can_start);
  if (toggleText) toggleText.textContent = running ? "⏹ stop model" : busy ? "… starting" : "⏻ start model";
  if (pill) {
    pill.textContent = running ? "up" : busy ? "wait" : "down";
    pill.className = "pill " + (running ? "on" : busy ? "wait" : "off");
  }

  const dot = $("#model-dot");
  if (dot) dot.className = "dot " + (m.healthy ? "ok" : busy ? "warn" : "bad");
  const word = $("#model-word");
  if (word) {
    word.textContent = m.healthy
      ? `running${m.pid ? " · pid " + m.pid : ""}`
      : busy ? "starting up…" : "stopped";
  }
  const detail = $("#model-detail");
  if (detail) detail.textContent = m.healthy ? "healthy" : busy ? "loading" : "not loaded";

  const start = $("#model-start");
  const stop = $("#model-stop");
  if (start) start.disabled = running || busy || !m.can_start;
  if (stop) stop.disabled = !running && !busy;

  const hint = $("#model-hint2");
  if (hint) {
    hint.textContent = m.error
      ? "⚠ " + m.error
      : m.start_cmd
      ? "launcher: " + m.start_cmd
      : "no start script found (set LLAMA_START_CMD)";
  }
  const log = $("#model-log");
  if (log) {
    const tail = (m.log_tail || "").trim();
    log.textContent = tail || "no log yet";
    log.scrollTop = log.scrollHeight;
  }
}

async function loadModelStatus() {
  try {
    const r = await fetch("/api/model/status");
    applyModelState(await r.json());
  } catch { /* backend offline; checkHealth handles the badge */ }
}

async function modelAction(kind) {
  toast(kind === "start" ? "starting model…" : "stopping model…", 4000);
  ["#model-start", "#model-stop", "#model-toggle"].forEach(sel => {
    const el = $(sel);
    if (el) el.disabled = true;
  });
  try {
    const r = await fetch("/api/model/" + kind, { method: "POST" });
    const d = await r.json();
    if (!r.ok || d.ok === false) toast("✕ " + (d.error || d.note || kind + " failed"), 5000);
    else toast(kind === "stop" ? "model stopped" : "model launching…", 2500);
    applyModelState(d);
  } catch (e) {
    toast("✕ " + e.message, 5000);
  }
  // a start takes a few seconds to become healthy; keep polling
  const deadline = Date.now() + (kind === "start" ? 90000 : 15000);
  while (Date.now() < deadline) {
    await new Promise(res => setTimeout(res, 2000));
    let s = null;
    try {
      s = await (await fetch("/api/model/status")).json();
    } catch { continue; }
    applyModelState(s);
    if (kind === "start" ? s.healthy : s.state === "stopped" && !s.pid) break;
  }
  checkHealth();
}

async function loadConversations() {
  try {
    const r = await fetch("/api/conversations");
    const { items } = await r.json();
    const box = $("#conv-list");
    box.innerHTML = "";
    if (!items || !items.length) {
      box.innerHTML = `<div class="muted" style="padding:8px 9px">no chats yet</div>`;
      return;
    }
    for (const c of items) {
      const row = el("div", "conv" + (c.id === state.convId ? " active" : ""));
      row.innerHTML = `<span class="label">${escapeHtml(c.title || "untitled")}</span>`;
      row.title = `${c.title}\n${timeAgo(c.updated)}`;
      row.onclick = () => openConversation(c.id);
      row.oncontextmenu = async e => {
        e.preventDefault();
        if (!confirm(`Delete "${c.title}"?`)) return;
        await fetch("/api/conversations/" + encodeURIComponent(c.id), { method: "DELETE" });
        if (state.convId === c.id) newChat();
        loadConversations();
      };
      box.appendChild(row);
    }
  } catch { /* ignore */ }
}

async function openConversation(id) {
  if (state.busy) return toast("wait for the reply to finish");
  const r = await fetch("/api/conversations/" + encodeURIComponent(id));
  if (!r.ok) return toast("could not load chat");
  const c = await r.json();
  state.convId = c.id;
  state.messages = (c.messages || []).filter(x => x.role === "user" || x.role === "assistant");
  $("#chat-title").textContent = c.title || "chat";
  renderWholeConversation();
  loadConversations();
  closeSidebarOnMobile();
}

function newChat() {
  if (state.busy && state.controller) state.controller.abort();
  state.convId = null;
  state.messages = [];
  $("#chat-title").textContent = "New chat";
  state.session = { in: 0, out: 0 };
  $("#usage-hint").textContent = "";
  renderWholeConversation();
  loadConversations();
  $("#input").focus();
  closeSidebarOnMobile();
}

/* ---------------------------------------------------------------- knowledge */
const bytesFmt = n => {
  n = n || 0;
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB";
  if (n < 1024 * 1024 * 1024) return (n / 1048576).toFixed(1) + " MB";
  return (n / 1073741824).toFixed(2) + " GB";
};

function libStatus(msg) {
  const a = $("#kb-status");
  if (a) a.textContent = msg || "";
  const b = $("#kb-drop");
  if (b && msg) { b.textContent = msg; b.classList.remove("hidden"); }
}

function libStatusDone(msg) {
  const a = $("#kb-status");
  if (a) a.textContent = msg || "";
  const b = $("#kb-drop");
  if (b) b.classList.add("hidden");
}

async function loadKnowledge() {
  try {
    const r = await fetch("/api/knowledge");
    const { items, total, limit, truncated } = await r.json();
    const box = $("#kb-list");
    box.innerHTML = "";
    if (!items || !items.length) {
      box.innerHTML = `<div class="muted" style="padding:8px 9px">pages I read land here</div>`;
      return;
    }
    const shown = items.slice(0, 40);
    for (const d of shown) {
      const row = el("div", "kb-item");
      row.innerHTML =
        `<span class="ico">${d.kind === "search" ? "🔎" : "📄"}</span>` +
        `<span class="label">${escapeHtml(d.title || d.url)}<span class="host">${escapeHtml(hostOf(d.url))} · ${fmtNum(d.chars)} chars</span></span>` +
        `<button class="kb-x" title="Remove from library">×</button>`;
      row.onclick = () => openDoc(d);
      const x = row.querySelector(".kb-x");
      x.onclick = async e => {
        e.stopPropagation();
        if (!confirm(`Delete "${d.title || d.url}" from the library?`)) return;
        const res = await fetch("/api/doc/" + d.id, { method: "DELETE" });
        if (!res.ok) return toast("delete failed");
        toast("deleted");
        refreshLibrary();
      };
      row.oncontextmenu = async e => {
        e.preventDefault();
        if (!confirm(`Forget "${d.title || d.url}"?`)) return;
        await fetch("/api/doc/" + d.id, { method: "DELETE" });
        refreshLibrary();
      };
      box.appendChild(row);
    }
    const totalN = typeof total === "number" ? total : items.length;
    if (totalN > shown.length) {
      const more = el("div", "kb-more muted");
      more.textContent = truncated
        ? `newest ${shown.length} of ${fmtNum(totalN)} · older items hidden`
        : `showing newest ${shown.length} of ${fmtNum(totalN)}`;
      box.appendChild(more);
    }
  } catch { /* ignore */ }
}

async function loadStats() {
  const box = $("#kb-stats");
  if (!box) return;
  try {
    const r = await fetch("/api/stats");
    const s = await r.json();
    const docs = s.docs || {};
    const kinds = (docs.kinds || [])
      .filter(k => k.kind !== "page" && k.kind !== "search")
      .map(k => `${k.kind}×${k.count}`).join(" · ");
    box.innerHTML =
      `<div class="stat-cell"><b>${fmtNum(docs.count)}</b><span>documents</span></div>` +
      `<div class="stat-cell"><b>${bytesFmt(docs.bytes)}</b><span>text in library</span></div>` +
      `<div class="stat-cell"><b>${bytesFmt(s.total_bytes)}</b><span>total on disk</span></div>` +
      `<div class="stat-cell"><b>${bytesFmt(s.log_bytes)}</b><span>logs</span></div>` +
      (kinds ? `<div class="stat-cell"><b>${escapeHtml(kinds)}</b><span>uploads by type</span></div>` : "");
  } catch {
    box.innerHTML = `<div class="stat-cell"><b>–</b><span>stats unavailable</span></div>`;
  }
}

/* Upload one File as the raw request body; the server sniffs the extension. */
async function uploadFile(file) {
  const r = await fetch("/api/library/upload?name=" + encodeURIComponent(file.name), {
    method: "POST",
    // never send application/json: the server would try to base64-decode it
    headers: { "Content-Type": "application/octet-stream" },
    body: file,
  });
  let d = {};
  try { d = await r.json(); } catch { d = {}; }
  if (!r.ok || d.error) throw new Error(d.error || ("upload failed (" + r.status + ")"));
  return d;
}

async function uploadFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const ok = [];
  const bad = [];
  for (let i = 0; i < files.length; i++) {
    const f = files[i];
    const tag = files.length > 1 ? `${i + 1}/${files.length} · ` : "";
    libStatus(`⏳ ${tag}${f.name}`);
    try {
      const d = await uploadFile(f);
      ok.push(`${d.name} (${fmtNum(d.chars)} chars)`);
    } catch (e) {
      bad.push(`${f.name}: ${e.message}`);
    }
  }
  const parts = [];
  if (ok.length) parts.push(`✓ added ${ok.length} document${ok.length > 1 ? "s" : ""}: ${ok.join(", ")}`);
  if (bad.length) parts.push(`✕ ${bad.join(" · ")}`);
  libStatusDone(parts.join(" — "));
  toast(ok.length ? "library updated" : "upload failed", ok.length ? 2200 : 4000);
  refreshLibrary();
}

function refreshLibrary() {
  loadKnowledge();
  loadStats();
  checkHealth();
}

async function clearLibrary() {
  if (!confirm("Delete every document in the library? This cannot be undone.")) return;
  libStatus("⏳ clearing library…");
  try {
    const r = await fetch("/api/library/clear", { method: "POST" });
    const d = await r.json();
    if (!r.ok || d.error) throw new Error(d.error || "clear failed");
    libStatusDone(`✓ removed ${d.removed} document${d.removed === 1 ? "" : "s"}`);
    toast("library cleared");
  } catch (e) {
    libStatusDone("✕ " + e.message);
    toast("clear failed", 4000);
  }
  refreshLibrary();
}

async function openDoc(d) {
  const r = await fetch("/api/doc/" + d.id);
  if (!r.ok) return toast("could not open page");
  const doc = await r.json();
  $("#modal").classList.add("hidden");
  hideWelcome();
  const node = el("div", "msg assistant");
  node.innerHTML = `<div class="avatar">🗂</div><div class="body">
      <div class="who">library · ${escapeHtml(hostOf(doc.url))}</div>
      <div class="bubble"></div></div>`;
  const bubble = node.querySelector(".bubble");
  bubble.innerHTML =
    `<p><a href="${escapeHtml(doc.url)}" target="_blank" rel="noopener noreferrer"><strong>${escapeHtml(doc.title || doc.url)}</strong></a></p>` +
    `<p style="color:var(--fg-mute);font-size:12.5px">${escapeHtml(doc.url)} · stored ${escapeHtml(new Date(doc.ts * 1000).toLocaleString())}</p>` +
    renderMarkdown(doc.text.slice(0, 6000) + (doc.text.length > 6000 ? "\n\n… (truncated)" : ""));
  messagesEl.appendChild(node);
  scrollBottom(true);
}

/* ----------------------------------------------------------------- settings */
const RANGE_KEYS = ["temperature", "top_p", "top_k", "max_tokens", "max_tool_calls", "context_chars"];
const TEXT_KEYS = ["searx_url"];
const SECRET_KEYS = ["brave_api_key", "tavily_api_key", "serper_api_key"];
const EFFORTS = ["off", "low", "medium", "high"];
const EFFORT_HINTS = {
  off: "off · answers immediately",
  low: "low · short think (~1k tokens)",
  medium: "medium · moderate think (~3k tokens)",
  high: "high · think as long as needed",
};
let effortDraft = "off";

function setEffortUI(level) {
  if (!EFFORTS.includes(level)) level = "off";
  effortDraft = level;
  for (const b of document.querySelectorAll("#s-effort button")) {
    b.setAttribute("aria-checked", b.dataset.effort === level ? "true" : "false");
  }
  const hint = $("#effort-hint");
  if (hint) hint.textContent = EFFORT_HINTS[level];
}

async function loadSettings() {
  try {
    const r = await fetch("/api/settings");
    state.settings = await r.json();
  } catch { state.settings = {}; }
  syncSettingsUI();
}

function syncSettingsUI() {
  const s = state.settings;
  for (const k of RANGE_KEYS) {
    const inp = $("#s-" + k);
    if (!inp) continue;
    if (s[k] != null) inp.value = s[k];
    $("#v-" + k).textContent = inp.value;
  }
  $("#s-auto_search").checked = !!s.auto_search;
  $("#s-smart_search").checked = !!s.smart_search;
  $("#s-learn_pages").checked = !!s.learn_pages;
  setEffortUI(s.effort || "off");
  $("#search-state").textContent =
    s.auto_search ? "always" : (s.smart_search ? "smart" : "off");
  for (const k of TEXT_KEYS) {
    const inp = $("#s-" + k);
    if (inp) inp.value = s[k] || "";
  }
  for (const k of SECRET_KEYS) {
    const inp = $("#s-" + k);
    if (!inp) continue;
    inp.value = "";
    inp.placeholder = s["has_" + k] ? "•••• saved · leave blank to keep" : "not set";
    const btn = document.querySelector('.key-clear[data-clear="' + k + '"]');
    if (btn) btn.disabled = !s["has_" + k];
  }
}

function collectSettings() {
  const s = { ...state.settings };
  for (const k of RANGE_KEYS) s[k] = Number($("#s-" + k).value);
  s.auto_search = $("#s-auto_search").checked;
  s.smart_search = $("#s-smart_search").checked;
  s.learn_pages = $("#s-learn_pages").checked;
  s.effort = effortDraft;
  for (const k of TEXT_KEYS) {
    const inp = $("#s-" + k);
    if (inp) s[k] = inp.value.trim();
  }
  for (const k of SECRET_KEYS) {
    const inp = $("#s-" + k);
    if (!inp) continue;
    const v = inp.value.trim();
    if (v) s[k] = v;          // blank keeps whatever the server already stored
    else delete s[k];
  }
  return s;
}

function openSettings() {
  syncSettingsUI();
  loadStats();
  $("#modal").classList.remove("hidden");
}
function closeSettings() { $("#modal").classList.add("hidden"); }

async function forgetKey(key) {
  if (!state.settings["has_" + key]) return;
  const label = key.replace("_api_key", "");
  if (!confirm("Forget the saved " + label + " API key?")) return;
  try {
    const r = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ [key]: null }),
    });
    if (r.ok) state.settings = await r.json();
    syncSettingsUI();
    toast(label + " key removed");
  } catch {
    toast("could not remove key");
  }
}

/* ------------------------------------------------------------------- layout */
function closeSidebarOnMobile() {
  if (window.matchMedia("(max-width: 820px)").matches) $("#sidebar").classList.add("collapsed");
}

function autosize() {
  const t = $("#input");
  t.style.height = "auto";
  t.style.height = Math.min(220, t.scrollHeight) + "px";
}

/* -------------------------------------------------------------------- wiring */
function init() {
  // sidebar
  $("#new-chat").onclick = newChat;
  $("#hamburger").onclick = () => $("#sidebar").classList.toggle("collapsed");
  $("#open-settings").onclick = openSettings;
  $("#close-settings").onclick = closeSettings;
  $("#modal").addEventListener("click", e => { if (e.target.id === "modal") closeSettings(); });

  $("#toggle-search").onclick = async () => {
    state.settings.auto_search = !state.settings.auto_search;
    syncSettingsUI();
    await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_search: state.settings.auto_search }),
    });
    toast("auto-search " + (state.settings.auto_search ? "on" : "off"));
  };

  $("#search-once").onclick = () => {
    state.searchOnce = !state.searchOnce;
    $("#search-once").classList.toggle("on", state.searchOnce);
    toast(state.searchOnce ? "will search the web for the next message" : "search for next message off");
    $("#input").focus();
  };

  $("#clear-chat").onclick = () => {
    if (!state.messages.length) return;
    if (!confirm("Clear this conversation?")) return;
    const id = state.convId;
    state.messages = [];
    state.convId = null;
    renderWholeConversation();
    $("#chat-title").textContent = "New chat";
    if (id) fetch("/api/conversations/" + encodeURIComponent(id), { method: "DELETE" }).then(loadConversations);
  };

  // settings sliders
  for (const k of RANGE_KEYS) {
    const inp = $("#s-" + k);
    if (inp) inp.oninput = () => ($("#v-" + k).textContent = inp.value);
  }
  for (const btn of document.querySelectorAll("#s-effort button")) {
    btn.onclick = () => setEffortUI(btn.dataset.effort);
  }
  $("#save-settings").onclick = async () => {
    const s = collectSettings();
    state.settings = s;
    await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(s),
    });
    syncSettingsUI();
    closeSettings();
    toast("settings saved");
  };

  for (const btn of document.querySelectorAll(".key-clear")) {
    btn.onclick = () => forgetKey(btn.dataset.clear);
  }

  // learn
  $("#learn-go").onclick = async () => {
    const url = $("#learn-url").value.trim();
    if (!url) return;
    const st = $("#learn-status");
    st.textContent = "fetching…";
    try {
      const r = await fetch("/api/learn", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });
      const d = await r.json();
      if (d.error) { st.textContent = "✕ " + d.error; return; }
      st.textContent = `✓ learned "${d.title}" (${fmtNum(d.chars)} chars)`;
      $("#learn-url").value = "";
      checkHealth();
    } catch (e) {
      st.textContent = "✕ " + e.message;
    }
  };
  $("#learn-url").addEventListener("keydown", e => {
    if (e.key === "Enter") { e.preventDefault(); $("#learn-go").click(); }
  });

  // ---- library: upload button, file picker, drag & drop, clear ----
  const fileInput = $("#kb-file");
  const pickFiles = () => fileInput.click();
  if ($("#kb-upload")) $("#kb-upload").onclick = pickFiles;
  if ($("#kb-upload2")) $("#kb-upload2").onclick = pickFiles;
  fileInput.addEventListener("change", () => {
    uploadFiles(fileInput.files);
    fileInput.value = "";
  });
  if ($("#kb-clear")) $("#kb-clear").onclick = clearLibrary;
  if ($("#kb-clear2")) $("#kb-clear2").onclick = clearLibrary;

  const overlay = $("#drop-overlay");
  const dropHint = $("#kb-drop");
  let dragDepth = 0;
  const hasFiles = e =>
    e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files");
  const showDrop = () => {
    if (overlay) overlay.classList.remove("hidden");
    if (dropHint) { dropHint.textContent = "drop files here to add them"; dropHint.classList.remove("hidden"); }
  };
  const hideDrop = () => {
    if (overlay) overlay.classList.add("hidden");
    if (dropHint) dropHint.classList.add("hidden");
  };
  window.addEventListener("dragenter", e => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth++;
    showDrop();
  });
  window.addEventListener("dragover", e => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "copy";
  });
  window.addEventListener("dragleave", e => {
    if (!hasFiles(e)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) hideDrop();
  });
  window.addEventListener("drop", e => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth = 0;
    hideDrop();
    uploadFiles(e.dataTransfer.files);
  });

  // composer
  const input = $("#input");
  input.addEventListener("input", autosize);
  input.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!state.busy) send(input.value);
    }
  });
  $("#send").onclick = () => send(input.value);
  $("#stop").onclick = () => { if (state.controller) state.controller.abort(); };

  // model process control
  const toggleModel = () => {
    const st = (state.model && state.model.state) || "stopped";
    if (st === "running" || st === "starting") modelAction("stop");
    else modelAction("start");
  };
  const mToggle = $("#model-toggle");
  if (mToggle) mToggle.onclick = toggleModel;
  const mStart = $("#model-start"), mStop = $("#model-stop");
  if (mStart) mStart.onclick = () => modelAction("start");
  if (mStop) mStop.onclick = () => modelAction("stop");

  messagesEl.addEventListener("click", e => {
    const chip = e.target.closest(".chip");
    if (chip) send(chip.textContent);
    const cp = e.target.closest("pre.code .copy-btn");
    if (cp) {
      const code = cp.parentElement.querySelector("code");
      navigator.clipboard.writeText(code.textContent).then(() => {
        cp.textContent = "copied";
        setTimeout(() => (cp.textContent = "copy"), 1200);
      });
    }
  });

  // keyboard shortcuts
  document.addEventListener("keydown", e => {
    if (e.key === "Escape") { closeSettings(); $("#sidebar").classList.add("collapsed"); }
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); newChat(); }
    if ((e.metaKey || e.ctrlKey) && e.key === "/") { e.preventDefault(); openSettings(); }
  });

  loadSettings();
  checkHealth();
  loadModelStatus();
  loadConversations();
  loadKnowledge();
  loadStats();
  // small debug surface so smoke tests can drive panels directly
  window.refreshLibrary = refreshLibrary;
  window.loadKnowledge = loadKnowledge;
  window.loadStats = loadStats;
  window.usageHintText = usageHintText;
  window.noteUsage = noteUsage;
  setInterval(checkHealth, 20000);
  if (window.matchMedia("(max-width: 820px)").matches) $("#sidebar").classList.add("collapsed");
  input.focus();
}

document.addEventListener("DOMContentLoaded", init);
})();
