# Tests

Dependency-free checks for the webchat app. Three of them drive a real
headless Brave/Chromium over the DevTools protocol (real DOM clicks and key
events, no exposed globals, no npm packages); the rest are stdlib-only Python
hitting the real HTTP surface.

## Suites

| Suite | What it proves | Needs | Checks |
|---|---|---|---|
| `verify_features.py` | Usage/stats shape, attachment extraction (docx/pptx/pdf), upload rejects (bad base64 / bad JSON / oversize / bad extension) return 400-413 not 500, non-local `Host` guard returns 403, delete route. Non-destructive: deletes only the docs it uploaded and never calls clear except through the 403 guard path. | app on 8090 | 20 |
| `library_smoke.py` | Full library backend: upload of all 8 supported formats, legacy JSON+base64 upload, rejections, list/fetch/delete, clear-all, model-control guard. Boots its **own throwaway copy** of `app.py` in a temp dir on a free port, so `POST /api/library/clear` can never touch your real library. | nothing running | 117 |
| `ui_smoke.mjs` | Core chat UI: send message over real SSE, markdown/code rendering, stop button, settings persistence and restore, conversation create/rename/delete, no page errors. | app + llama + CDP | 48 |
| `ui_library_smoke.mjs` | Features 3/4 in the real DOM: upload dialog, kind badges, extraction preview, per-doc delete, library count. Removes only documents it created. | app + llama + CDP | 44 |
| `plan_smoke.mjs` | Predicted-prompt (plan) card: chat intent detection, live SSE path, reload persistence, 2-query cap. | app + llama + CDP | varies |
| `effort_smoke.mjs` | Feature 1: thinking-effort selector persists, reaches the request, drives the live reasoning ("thinkbox") stream. | app + llama + CDP | varies |

Last full run 2026-11-13: 20/20, 117/117, 48/48, 44/44, all green.

## Running

```bash
# stdout suites, either order
python3 tests/verify_features.py
python3 tests/library_smoke.py          # -v also echoes the throwaway server log

# UI suites need a CDP browser (see below)
node tests/ui_smoke.mjs | tee /tmp/ui1.log
node tests/ui_library_smoke.mjs
```

Each suite snapshots `/api/conversations` and `/api/library` on start and only
deletes what the run itself created, so your chat history and documents are
left exactly as they were found.

## Headless browser setup (UI suites)

```bash
mkdir -p ~/snap/brave/common/cdp-profile
setsid nohup /snap/bin/brave --headless=new --remote-debugging-port=9222 \
  --user-data-dir=$HOME/snap/brave/common/cdp-profile \
  --no-first-run --no-default-browser-check --no-sandbox --disable-gpu \
  http://127.0.0.1:8090/ > /tmp/brave-cdp.log 2>&1 < /dev/null &

curl -s http://127.0.0.1:9222/json/list | grep '"url"'   # page target present?
```

Notes:

- The profile must live under `~/snap/brave/common/` for the Brave snap;
  `~/.cache` is not writable by the confined snap (`SingletonLock EACCES`).
- `connect("127.0.0.1:8090")` matches the page target by URL substring.
- `ui_smoke.mjs` and friends post real chat messages, so llama-server must be up.
  They stub `window.confirm` before destructive clicks and assert `window.__errs`
  is empty at the end.
- Settings they toggle are restored to their original values.

## Maintenance notes

- WAL: `app.py` opens every connection with `journal_mode=WAL` and calls
  `checkpoint_wal()` (a `PRAGMA wal_checkpoint(TRUNCATE)`) at startup and on
  shutdown, so `data/library.db-wal` is folded back and truncated each run.
  SIGTERM is mapped to the same path as Ctrl-C, which is why
  `kill -TERM <pid>` still logs `wal checkpointed (truncated)`. Before this,
  nothing checkpointed explicitly and the WAL could sit at a few MB, inflating
  the apparent data size (measured 4.16 MB -> 0, `data/` 4.9 MB -> 857 KB,
  docs unchanged). If the process is SIGKILLed the WAL can still be large; a
  manual `PRAGMA wal_checkpoint(TRUNCATE)` reclaims it with no data change.
- `kind='search'` docs are FTS-indexed web-search snippets that
  `knowledge_search()` can return as grounding evidence, so they are content,
  not clutter: 323 rows but only ~49 KB of text.
