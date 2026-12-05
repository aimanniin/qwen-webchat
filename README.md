# qwen webchat

A chat front-end for a local `llama-server` (llama.cpp) that runs on your own
machine. One Python file, standard library plus `requests`, no front-end build.

```bash
LLAMA_URL=http://127.0.0.1:8080 PORT=8090 python3 app.py
# http://127.0.0.1:8090
```

Point `LLAMA_URL` at an OpenAI-compatible `llama-server`. If a start script is
present (`start-qwen*.sh`, `start-llama.sh`) the UI can start and stop the model
process for you.

## What it does

- **Streaming chat** against llama-server, with stop/retry and token accounting.
- **Tool calls** — the model can call `web_search`, `fetch_url` and
  `recall_knowledge`, with an effort setting that controls how eagerly it reaches
  for them.
- **A personal web library.** Every page it reads is stored in SQLite and indexed
  with FTS5, so it can quote something it read days ago without touching the
  network again. The library is browsable and searchable in the UI.
- **Persisted conversations** and settings in `data/`.
- **Model control.** Start or stop the llama-server process from the UI and see
  its log.
- **Loopback only.** Requests from non-local peers are rejected.

```
qwen-webchat/
├── app.py            server: routes, streaming proxy, tools, library, model control
├── static/           the UI (index.html, app.js, style.css)
├── tests/            headless smoke tests (CDP) + Python checks
└── data/             runtime: SQLite library, settings, logs (gitignored)
```

## Test

```bash
python3 tests/library_smoke.py          # library + FTS5 round trip
node tests/ui_smoke.mjs                 # headless UI smoke test
```

## Requirements

- Python 3.10+ and `requests`
- A llama.cpp `llama-server` build serving an OpenAI-compatible API
- A model loaded in that server (the scripts here default to a Qwen build)
