// Minimal CDP driver over Node's global WebSocket (no deps).
export async function connect(match) {
  const list = await (await fetch("http://127.0.0.1:9222/json/list")).json();
  const t = list.find((x) => x.type === "page" && x.url.includes(match));
  if (!t) throw new Error("no page matching " + match + " in " + JSON.stringify(list.map((x) => x.url)));
  const ws = new WebSocket(t.webSocketDebuggerUrl);
  await new Promise((res, rej) => {
    ws.addEventListener("open", res, { once: true });
    ws.addEventListener("error", rej, { once: true });
  });
  let id = 0;
  const pending = new Map();
  ws.addEventListener("message", (e) => {
    const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) {
      pending.get(m.id)(m);
      pending.delete(m.id);
    }
  });
  const send = (method, params = {}) =>
    new Promise((res) => {
      const i = ++id;
      pending.set(i, res);
      ws.send(JSON.stringify({ id: i, method, params }));
    });
  const evalJS = async (expression, awaitPromise = true) => {
    const r = await send("Runtime.evaluate", {
      expression,
      awaitPromise,
      returnByValue: true,
      userGesture: true,
    });
    if (r.error) throw new Error("cdp error " + JSON.stringify(r.error));
    const ex = r.result && r.result.exceptionDetails;
    if (ex) throw new Error("page exception: " + (ex.exception && ex.exception.description || ex.text));
    return r.result && r.result.result ? r.result.result.value : undefined;
  };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  return { send, evalJS, sleep, url: t.url, close: () => ws.close() };
}
export const results = [];
export function check(name, ok, detail) {
  results.push({ name, ok: !!ok, detail });
  console.log((ok ? "PASS " : "FAIL ") + name + (detail ? "  :: " + detail : ""));
  return ok;
}
export function summary() {
  const bad = results.filter((r) => !r.ok);
  console.log("\n" + (results.length - bad.length) + "/" + results.length + " checks passed");
  process.exit(bad.length ? 1 : 0);
}
