#!/usr/bin/env python3
"""
Qwen Web Chat - a localhost chat UI for llama-server with live web access.

Backend responsibilities:
  * proxy streaming chat completions to llama-server (OpenAI-compatible)
  * give the model tools: web_search, fetch_url, recall_knowledge
  * keep a personal "web library" (SQLite + FTS5) of pages the model read
  * persist conversations
  * serve the static UI

No third-party packages are required beyond `requests`.
"""

from __future__ import annotations

import base64
import binascii
import html
import io
import ipaddress
import json
import os
import re
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import zipfile
import zlib
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.etree import ElementTree as ET

import requests

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
DB_PATH = DATA / "library.db"
SETTINGS_PATH = DATA / "settings.json"
LIBRARY_LIST_LIMIT = 200  # /api/knowledge returns at most this many rows

LLAMA_URL = os.environ.get("LLAMA_URL", "http://127.0.0.1:8080").rstrip("/")
PORT = int(os.environ.get("PORT", "8090"))
HOST = os.environ.get("HOST", "127.0.0.1")

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

DEFAULT_SETTINGS = {
    "temperature": 0.6,
    "top_p": 0.95,
    "top_k": 20,
    "max_tokens": 4096,
    "effort": "off",            # thinking budget: off | low | medium | high
    "smart_search": True,       # auto-search question-shaped turns
    "auto_search": False,       # force a web search on every user turn
    "learn_pages": True,        # store fetched pages in the library
    "max_tool_calls": 6,
    "context_chars": 60000,
    # web search credentials (all optional; keyless providers are the fallback)
    "brave_api_key": "",
    "tavily_api_key": "",
    "serper_api_key": "",
    "searx_url": "",
}

# --------------------------------------------------------------------------
# tiny helpers
# --------------------------------------------------------------------------


def log(*a):
    print("[qwen-webchat]", *a, file=sys.stderr, flush=True)


def now_iso():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    try:
        if SETTINGS_PATH.exists():
            s.update(json.loads(SETTINGS_PATH.read_text()))
    except Exception:
        pass
    return normalize_settings(s)


def save_settings(s: dict):
    SETTINGS_PATH.write_text(json.dumps(s, indent=2))


SECRET_SETTINGS = ("brave_api_key", "tavily_api_key", "serper_api_key")

# name -> (type, low, high) for numeric/toggle settings
SETTING_BOUNDS = {
    "temperature": (float, 0.0, 2.0),
    "top_p": (float, 0.01, 1.0),
    "top_k": (int, 1, 200),
    "max_tokens": (int, 128, 32768),
    "auto_search": (bool, None, None),
    "smart_search": (bool, None, None),
    "learn_pages": (bool, None, None),
    "max_tool_calls": (int, 1, 20),
    "context_chars": (int, 2000, 200000),
}

# string settings limited to a fixed vocabulary
SETTING_ENUMS = {
    "effort": ("off", "low", "medium", "high"),
}

# how each effort level is expressed to llama-server. The process is started
# with --reasoning off, so "off" simply keeps the template default; anything
# higher sends a per-request chat_template_kwargs.enable_thinking override
# plus a reasoning token budget (llama.cpp forces the model out of its
# thinking block once the budget is spent).
EFFORT_LEVELS = {
    "off": {"think": False, "budget": None},
    "low": {"think": True, "budget": 1024},
    "medium": {"think": True, "budget": 3072},
    "high": {"think": True, "budget": None},
}


def _as_bool(v, default=False) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    t = str(v).strip().lower()
    if t in ("1", "true", "yes", "on"):
        return True
    if t in ("0", "false", "no", "off", ""):
        return False
    return default


def coerce_setting(key: str, value):
    """Convert one incoming setting to its proper type, keeping the default on junk."""
    default = DEFAULT_SETTINGS.get(key)
    if key in SECRET_SETTINGS or key == "searx_url":
        return "" if value is None else str(value).strip()
    if key in SETTING_ENUMS:
        t = str(value if value is not None else "").strip().lower()
        return t if t in SETTING_ENUMS[key] else default
    spec = SETTING_BOUNDS.get(key)
    if not spec:
        return value
    typ, low, high = spec
    if typ is bool:
        return _as_bool(value, bool(default))
    try:
        out = typ(str(value).strip())
    except (TypeError, ValueError):
        return default
    if low is not None and out < low:
        out = low
    if high is not None and out > high:
        out = high
    return out


def normalize_settings(s: dict) -> dict:
    """Fix types/clamps and drop unknown keys (stale or hand-edited files)."""
    out = {}
    for k, default in DEFAULT_SETTINGS.items():
        out[k] = coerce_setting(k, s.get(k, default))
    return out


def public_settings(s: dict) -> dict:
    """Settings safe to hand to the browser: secrets replaced by a has_ flag."""
    out = dict(s)
    for k in SECRET_SETTINGS:
        out["has_" + k] = bool(s.get(k))
        out[k] = ""
    return out


def clip(text: str, n: int) -> str:
    text = text or ""
    if len(text) <= n:
        return text
    return text[:n] + f"\n... [truncated {len(text) - n} chars]"


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------


def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def checkpoint_wal():
    """Fold the WAL back into the main db file and truncate it.

    Every connection enables WAL but nothing checkpoints explicitly, so after a
    burst of writes (uploads, search grounding) data/library.db-wal can sit at
    several MB until SQLite's autocheckpoint hits its ~1000-page threshold.
    Running this at startup and shutdown keeps the on-disk footprint bounded
    and makes `du data/` reflect the real library size. Never raises.
    """
    try:
        with db() as conn:
            busy, _log, _ckpt = conn.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not busy:
            log("wal checkpointed (truncated)")
    except sqlite3.Error as e:
        log(f"wal checkpoint skipped: {e}")


def init_db():
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS docs(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT UNIQUE,
                title TEXT,
                text TEXT,
                kind TEXT,
                ts REAL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
                title, text, content='docs', content_rowid='id',
                tokenize='porter unicode61'
            );
            CREATE TRIGGER IF NOT EXISTS docs_ai AFTER INSERT ON docs BEGIN
                INSERT INTO docs_fts(rowid, title, text)
                VALUES (new.id, new.title, new.text);
            END;
            CREATE TRIGGER IF NOT EXISTS docs_ad AFTER DELETE ON docs BEGIN
                INSERT INTO docs_fts(docs_fts, rowid, title, text)
                VALUES ('delete', old.id, old.title, old.text);
            END;
            CREATE TRIGGER IF NOT EXISTS docs_au AFTER UPDATE ON docs BEGIN
                INSERT INTO docs_fts(docs_fts, rowid, title, text)
                VALUES ('delete', old.id, old.title, old.text);
                INSERT INTO docs_fts(rowid, title, text)
                VALUES (new.id, new.title, new.text);
            END;

            CREATE TABLE IF NOT EXISTS conversations(
                id TEXT PRIMARY KEY,
                title TEXT,
                messages TEXT,
                updated REAL
            );
            """
        )


def save_doc(url: str, title: str, text: str, kind: str = "page"):
    if not text or not text.strip():
        return None
    with db() as conn:
        conn.execute(
            """INSERT INTO docs(url,title,text,kind,ts) VALUES(?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET
                 title=excluded.title, text=excluded.text,
                 kind=excluded.kind, ts=excluded.ts""",
            (url, title or url, text, kind, time.time()),
        )
        row = conn.execute("SELECT id FROM docs WHERE url=?", (url,)).fetchone()
    return row[0] if row else None


def knowledge_search(q: str, limit: int = 5):
    terms = [t for t in re.findall(r"[A-Za-z0-9_]{3,}", q.lower())][:12]
    # drop the most common filler words so FTS doesn't match everything
    stop = {
        "the", "and", "for", "what", "how", "who", "when", "where", "why",
        "does", "did", "can", "you", "your", "with", "this", "that", "from",
        "about", "are", "was", "were", "have", "has", "had", "not", "but",
        "tell", "give", "please", "search", "look", "find", "info",
    }
    terms = [t for t in terms if t not in stop] or terms
    if not terms:
        return []
    match = " OR ".join(f'"{t}"' for t in terms)
    try:
        with db() as conn:
            rows = conn.execute(
                """SELECT d.id, d.url, d.title, d.kind,
                          snippet(docs_fts, 1, '', '', ' ... ', 28) AS snip
                   FROM docs_fts
                   JOIN docs d ON d.id = docs_fts.rowid
                   WHERE docs_fts MATCH ?
                   ORDER BY bm25(docs_fts)
                   LIMIT ?""",
                (match, limit),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error as e:
        log("knowledge_search error:", e)
        return []


def knowledge_list(q: str = "", limit: int = LIBRARY_LIST_LIMIT):
    with db() as conn:
        if q.strip():
            return [dict(r) for r in conn.execute(
                "SELECT id,url,title,kind,ts,length(text) AS chars FROM docs "
                "WHERE title LIKE ? OR url LIKE ? ORDER BY ts DESC LIMIT ?",
                (f"%{q}%", f"%{q}%", limit),
            )]
        return [dict(r) for r in conn.execute(
            "SELECT id,url,title,kind,ts,length(text) AS chars FROM docs "
            "ORDER BY ts DESC LIMIT ?", (limit,),
        )]


def knowledge_count(q: str = "") -> int:
    try:
        with db() as conn:
            if q.strip():
                return conn.execute(
                    "SELECT count(*) FROM docs WHERE title LIKE ? OR url LIKE ?",
                    (f"%{q}%", f"%{q}%"),
                ).fetchone()[0]
            return conn.execute("SELECT count(*) FROM docs").fetchone()[0]
    except Exception:
        return 0


def knowledge_delete(doc_id: int):
    with db() as conn:
        conn.execute("DELETE FROM docs WHERE id=?", (doc_id,))


def knowledge_clear() -> int:
    """Drop every stored page/file. Returns how many docs were removed."""
    with db() as conn:
        n = conn.execute("SELECT count(*) FROM docs").fetchone()[0]
        conn.execute("DELETE FROM docs")
        # keep the FTS index tight after a bulk delete
        try:
            conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('optimize')")
        except sqlite3.Error:
            pass
    return int(n or 0)


def _file_bytes(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def storage_stats() -> dict:
    """Where the bytes live: sqlite (docs + conversations), WAL, logs."""
    docs = {"count": 0, "chars": 0, "bytes": 0, "kinds": []}
    convs = {"count": 0, "chars": 0, "bytes": 0}
    try:
        with db() as conn:
            r = conn.execute(
                "SELECT count(*), coalesce(sum(length(text)),0), "
                "coalesce(sum(length(cast(text AS blob))),0) FROM docs"
            ).fetchone()
            docs = {"count": r[0], "chars": r[1], "bytes": r[2], "kinds": []}
            docs["kinds"] = [
                {"kind": k or "page", "count": c, "chars": ch or 0}
                for k, c, ch in conn.execute(
                    "SELECT coalesce(kind,'page'), count(*), coalesce(sum(length(text)),0) "
                    "FROM docs GROUP BY 1 ORDER BY 2 DESC"
                )
            ]
            r = conn.execute(
                "SELECT count(*), coalesce(sum(length(messages)),0), "
                "coalesce(sum(length(cast(messages AS blob))),0) FROM conversations"
            ).fetchone()
            convs = {"count": r[0], "chars": r[1], "bytes": r[2]}
    except sqlite3.Error as e:
        log("storage_stats error:", e)

    db_bytes = _file_bytes(DB_PATH)
    wal_bytes = _file_bytes(DB_PATH.with_name(DB_PATH.name + "-wal"))
    shm_bytes = _file_bytes(DB_PATH.with_name(DB_PATH.name + "-shm"))
    logs = {}
    for name in ("app.log", "llama-server.log", "llama-start.log"):
        p = DATA / name
        if p.exists():
            logs[name] = _file_bytes(p)
    log_bytes = sum(logs.values())
    total = db_bytes + wal_bytes + shm_bytes + log_bytes
    return {
        "db_bytes": db_bytes,
        "wal_bytes": wal_bytes,
        "shm_bytes": shm_bytes,
        "log_bytes": log_bytes,
        "logs": logs,
        "total_bytes": total,
        "docs": docs,
        "conversations": convs,
        "data_dir": str(DATA),
    }


# --------------------------------------------------------------------------
# attachment text extraction (stdlib only: no pdfminer, no python-docx)
# --------------------------------------------------------------------------

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
DRAIN_MAX_BYTES = 256 * 1024 * 1024  # how much refused body we'll swallow to reply
TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log",
    ".py", ".js", ".ts", ".css", ".xml", ".yaml", ".yml", ".ini", ".rst",
}
HTML_EXTS = {".html", ".htm", ".xhtml"}
DOC_EXTS = {".pdf", ".docx", ".pptx"} | TEXT_EXTS | HTML_EXTS


def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _xml_paragraphs(root, para_tag: str, text_tag: str) -> list[str]:
    """Collect text from ooxml runs, one entry per paragraph."""
    out = []
    for p in root.iter():
        if not p.tag.endswith(para_tag):
            continue
        buf = "".join(t.text or "" for t in p.iter() if t.tag.endswith(text_tag))
        buf = re.sub(r"[ \t]+", " ", buf).strip()
        if buf:
            out.append(buf)
    return out


def _docx_text(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = [n for n in z.namelist() if re.fullmatch(r"word/(document|footnotes|endnotes)\.xml", n)]
        if "word/document.xml" not in names:
            raise ValueError("not a .docx (missing word/document.xml)")
        names.sort(key=lambda n: n != "word/document.xml")
        blocks = []
        for n in names:
            root = ET.fromstring(z.read(n))
            blocks.extend(_xml_paragraphs(root, "}p", "}t"))
    return "\n".join(blocks)


def _pptx_text(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        slides = [n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
        if not slides:
            raise ValueError("not a .pptx (no slides found)")
        slides.sort(key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
        blocks = []
        for i, n in enumerate(slides, 1):
            root = ET.fromstring(z.read(n))
            lines = _xml_paragraphs(root, "}p", "}t")
            if lines:
                blocks.append(f"--- slide {i} ---")
                blocks.extend(lines)
        # speaker notes carry real text too
        notes = [n for n in z.namelist() if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", n)]
        notes.sort(key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
        for i, n in enumerate(notes, 1):
            root = ET.fromstring(z.read(n))
            lines = _xml_paragraphs(root, "}p", "}t")
            if lines:
                blocks.append(f"--- notes {i} ---")
                blocks.extend(lines)
    return "\n".join(blocks)


def _pdf_unescape(lit: bytes) -> str:
    out = bytearray()
    i = 0
    while i < len(lit):
        c = lit[i]
        if c == 0x5C and i + 1 < len(lit):  # backslash
            n = lit[i + 1]
            simple = {0x6E: 10, 0x72: 13, 0x74: 9, 0x62: 8, 0x66: 12,
                      0x28: 0x28, 0x29: 0x29, 0x5C: 0x5C}
            if n in simple:
                out.append(simple[n])
                i += 2
                continue
            m = re.match(rb"[0-7]{1,3}", lit[i + 1:i + 4])
            if m:
                out.append(int(m.group(0), 8) & 0xFF)
                i += 1 + len(m.group(0))
                continue
            i += 2
            continue
        out.append(c)
        i += 1
    return bytes(out).decode("cp1252", "replace")


def _pdf_hex_text(h: bytes) -> str:
    digits = re.sub(rb"[^0-9A-Fa-f]", b"", h)
    if len(digits) % 2:
        digits += b"0"
    try:
        raw = bytes.fromhex(digits.decode("ascii"))
    except ValueError:
        return ""
    if len(raw) >= 2 and len(raw) % 2 == 0 and raw[0] == 0:
        try:
            return raw.decode("utf-16-be")
        except UnicodeDecodeError:
            pass
    return raw.decode("cp1252", "replace")


PDF_TOKEN = re.compile(
    rb"\((?:\\.|[^\\()])*\)"          # literal string
    rb"|<[0-9A-Fa-f\s]{2,}>"          # hex string
    rb"|\[|\]"                        # array delimiters
    rb"|\bT[djJmL\*]\b"               # text positioning / showing ops
    rb"|\bET\b|\bTD\b|\bTf\b",
    re.S,
)


def _pdf_content_text(content: bytes) -> str:
    """Best-effort text from a decoded PDF content stream."""
    parts: list[str] = []
    line: list[str] = []
    for m in PDF_TOKEN.finditer(content):
        tok = m.group(0)
        if tok.startswith(b"("):
            line.append(_pdf_unescape(tok[1:-1]))
        elif tok.startswith(b"<"):
            line.append(_pdf_hex_text(tok[1:-1]))
        elif tok in (b"Td", b"TD", b"T*", b"ET", b"'", b'"'):
            if line:
                parts.append("".join(line).strip())
                line = []
        # Tj / TJ / Tf / [ ] carry no line break
    if line:
        parts.append("".join(line).strip())
    return "\n".join(p for p in parts if p)


def _pdf_chunks(raw: bytes):
    """Yield decoded stream payloads (FlateDecode or raw)."""
    for m in re.finditer(rb"stream\r?\n", raw):
        start = m.end()
        end = raw.find(b"endstream", start)
        if end < 0:
            break
        chunk = raw[start:end].rstrip(b"\r\n")
        yield chunk
        # PNG/TIFF predictors are not handled; plain zlib covers most writers
        try:
            yield zlib.decompress(chunk)
        except zlib.error:
            pass


def _pdf_text(raw: bytes) -> str:
    if b"%PDF" not in raw[:1024]:
        raise ValueError("not a PDF (missing %PDF header)")
    blocks = []
    seen = set()
    for chunk in _pdf_chunks(raw):
        if b"BT" not in chunk and b"Tj" not in chunk and b"TJ" not in chunk:
            continue
        txt = _pdf_content_text(chunk)
        if not txt.strip():
            continue
        key = txt[:80]
        if key in seen:
            continue
        seen.add(key)
        blocks.append(txt)
        if sum(len(b) for b in blocks) > 2_000_000:
            break
    if not blocks:
        raise ValueError(
            "no selectable text in this PDF (scanned image?); OCR is not supported"
        )
    return "\n".join(blocks)


def extract_attachment(name: str, raw: bytes) -> dict:
    """Turn an uploaded file into plain text ready for the docs table."""
    safe = Path(name or "upload").name
    ext = Path(safe).suffix.lower()
    if ext not in DOC_EXTS:
        raise ValueError(
            f"unsupported file type {ext or '(none)'} - use "
            + ", ".join(sorted(DOC_EXTS))
        )
    if not raw:
        raise ValueError("empty file")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError(f"file too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)")
    if ext == ".pdf":
        text = _pdf_text(raw)
    elif ext == ".docx":
        text = _docx_text(raw)
    elif ext == ".pptx":
        text = _pptx_text(raw)
    elif ext in HTML_EXTS:
        title, text = html_to_text(_decode_text(raw))
        if title and not safe:
            safe = title
    else:
        text = _decode_text(raw)
    text = re.sub(r"\n{3,}", "\n\n", text.replace("\r\n", "\n").replace("\r", "\n")).strip()
    if not text:
        raise ValueError("no text could be extracted from this file")
    return {"name": safe, "ext": ext, "text": text, "chars": len(text),
            "bytes": len(raw)}


def conv_save(cid: str, title: str, messages: list):
    with db() as conn:
        conn.execute(
            """INSERT INTO conversations(id,title,messages,updated)
               VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                 title=excluded.title, messages=excluded.messages,
                 updated=excluded.updated""",
            (cid, title, json.dumps(messages, ensure_ascii=False), time.time()),
        )


def conv_list():
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id,title,updated FROM conversations ORDER BY updated DESC LIMIT 200"
        )]


def conv_get(cid: str):
    with db() as conn:
        r = conn.execute(
            "SELECT id,title,messages,updated FROM conversations WHERE id=?", (cid,)
        ).fetchone()
        if not r:
            return None
        d = dict(r)
        d["messages"] = json.loads(d["messages"] or "[]")
        return d


def conv_delete(cid: str):
    with db() as conn:
        conn.execute("DELETE FROM conversations WHERE id=?", (cid,))


# --------------------------------------------------------------------------
# html -> readable text
# --------------------------------------------------------------------------

SKIP_TAGS = {
    "script", "style", "noscript", "nav", "header", "footer", "aside", "form",
    "svg", "iframe", "template", "button", "select", "option", "canvas",
}
BLOCK_TAGS = {
    "p", "div", "br", "li", "tr", "section", "article", "pre", "blockquote",
    "h1", "h2", "h3", "h4", "h5", "h6", "table", "dl", "dt", "dd", "hr",
    "main", "figure", "figcaption", "ul", "ol", "td", "th",
}


class Extract(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.title = ""
        self._in_title = False
        self._chunks: list[str] = []
        self._buf: list[str] = []

    def _flush(self):
        txt = "".join(self._buf)
        self._buf = []
        txt = re.sub(r"[ \t\r\f\v]+", " ", txt).strip()
        if txt:
            self._chunks.append(txt)

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag in SKIP_TAGS:
            self.skip += 1
        if tag in BLOCK_TAGS:
            self._flush()

    def handle_startendtag(self, tag, attrs):
        if tag in BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in SKIP_TAGS and self.skip:
            self.skip -= 1
        if tag in BLOCK_TAGS:
            self._flush()

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self.skip:
            return
        self._buf.append(data)

    def text(self) -> str:
        self._flush()
        out = []
        seen = set()
        for line in self._chunks:
            if len(line) < 2:
                continue
            key = line[:80]
            if key in seen:  # repeated nav junk
                continue
            seen.add(key)
            out.append(line)
        return "\n".join(out)


def html_to_text(raw: str):
    p = Extract()
    try:
        p.feed(raw)
        p.close()
    except Exception:
        pass
    return html.unescape(p.title).strip(), p.text()


# --------------------------------------------------------------------------
# web search backends
# --------------------------------------------------------------------------

SEARCH_CACHE: dict[str, tuple[float, list]] = {}
SEARCH_CACHE_TTL = 900


def _cache_get(key):
    hit = SEARCH_CACHE.get(key)
    if hit and time.time() - hit[0] < SEARCH_CACHE_TTL:
        return hit[1]
    return None


def _cache_put(key, val):
    if len(SEARCH_CACHE) > 300:
        SEARCH_CACHE.clear()
    SEARCH_CACHE[key] = (time.time(), val)


def _decode_bing(href: str) -> str:
    return html.unescape(href)


SEARCH_HEADERS = dict(HEADERS)
SEARCH_HEADERS["Accept"] = "application/json, text/plain, */*"

STOPWORDS = {
    "the", "a", "an", "of", "in", "on", "for", "to", "and", "or", "is", "are",
    "was", "were", "what", "who", "when", "where", "why", "how", "which", "do",
    "does", "did", "it", "its", "that", "this", "with", "from", "about", "as",
    "at", "by", "be", "been", "me", "tell", "give", "show", "please", "can",
    "you", "i", "my", "we", "us", "there", "their", "will", "should",
}

# how much to trust a hit that came from each engine when ranking locally
ENGINE_WEIGHT = {
    "brave": 1.0, "tavily": 1.0, "serper": 1.0, "searx": 0.8,
    "wikipedia": 0.6, "mwmbl": 0.4, "marginalia": 0.4,
}


def _clean_query(query: str) -> str:
    """Strip chatty wrappers the model likes to add before searching."""
    q = (query or "").strip()
    q = re.sub(
        r"^(?:please\s+)?(?:can\s+you\s+)?(?:search\s+(?:the\s+)?(?:web|internet)"
        r"(?:\s+for)?|web\s*search|google|look\s+up|find\s+out\s+about)\s*[:\-]?\s*",
        "", q, flags=re.I,
    )
    q = re.sub(r"\s+", " ", q).strip().strip("\"'")
    return q[:400]


_QUESTION_LEAD = re.compile(
    r"^\s*(?:"
    r"who\s+(?:is|was|are|were|wrote|created|made|invented|founded|discovered|"
    r"developed|directed|composed|painted|built|owns|won)\b"
    r"|what(?:'s|\s+is|\s+are|\s+was|\s+were|\s+does|\s+do)\b"
    r"|where\s+(?:is|are|was|were|can|do|does)\b"
    r"|when\s+(?:is|was|did|does|do|will)\b"
    r"|why\s+(?:is|are|was|does|do|did)\b"
    r"|how\s+(?:do|does|did|can|could|to|much|many|long|old|far|big|tall)\b"
    r"|which\s+(?:is|are|was|were)\b"
    r"|is\s+there\b|are\s+there\b"
    r"|(?:tell|explain)\s+me\s+about\b"
    r")\s*",
    re.I,
)


def _subject(query: str) -> str:
    """The bare phrase a question is about: "who wrote Dune?" -> "dune"."""
    q = _clean_query(query)
    stripped = _QUESTION_LEAD.sub("", q, count=1)
    stripped = re.sub(r"^(?:a|an|the)\s+", "", stripped.strip(), flags=re.I)
    return re.sub(r"\?+\s*$", "", stripped).strip()


def _keyword_query(query: str) -> str:
    """Turn a question into the bare keyword phrase keyword engines index well.

    Wikipedia/Mwmbl/Marginalia match words, not intent, so "what is a vector
    database" finds noise while "vector database" finds the article. API engines
    that understand questions (Brave/Tavily/Serper) keep the original phrasing.
    """
    q = _clean_query(query)
    stripped = _subject(query)
    if len(stripped) < 3:
        return q
    hint = _INTENT_QUERY_HINT.get(_query_intent(query) or "", "")
    if hint:
        low = stripped.lower()
        already = any(w in low.split() for w in hint.split())
        # "who wrote the lyrics to yesterday" already names the work type
        wrong_kind = any(w in low.split() for w in _INTENT_HINT_SKIP.get(hint, ()))
        if not already and not wrong_kind:
            return f"{stripped} {hint}"
    return stripped


# Keyword engines cannot infer "who wrote X" from the bare subject: "dune"
# returns the franchise hub, "dune novel author" returns "Dune (novel)".
_INTENT_QUERY_HINT = {
    "author": "novel author",
    "director": "film director",
    "composer": "composer",
    "artist": "painting",
    "inventor": "invention",
    "founder": "company founder",
}

# Appending "novel author" to a song or play question pulls the wrong page.
_INTENT_HINT_SKIP = {
    "novel author": (
        "song", "lyrics", "album", "single", "poem", "poetry", "play",
        "screenplay", "script", "story", "book", "novel", "essay", "memoir",
    ),
}


def _tokens(text: str) -> set:
    words = re.findall(r"[a-z0-9\u00c0-\u024f']+", (text or "").lower())
    return {w for w in words if len(w) > 1 and w not in STOPWORDS}


# What kind of page actually answers "who wrote X" style questions. A hit that
# matches the subject but carries none of these words in its title is usually a
# hub, franchise, or disambiguation page ("Dune") rather than the work page
# ("Dune (novel)") whose lede names the author.
_INTENT_TITLE_WORDS = {
    "author": (
        "novel", "book", "novella", "short story", "poem", "poetry", "memoir",
        "novelist", "author", "writer", "song", "single", "album", "lyrics",
        "songwriter", "screenplay", "libretto", "essay", "play",
    ),
    "director": ("film", "movie", "documentary", "series", "episode", "director"),
    "composer": (
        "symphony", "concerto", "composition", "opera", "album", "song",
        "soundtrack", "composer", "score", "quartet",
    ),
    "artist": ("painting", "portrait", "mural", "sculpture", "fresco", "artist"),
    "inventor": ("invention", "device", "patent", "engine", "machine", "inventor"),
    "founder": ("company", "corporation", "organization", "brand", "startup"),
}

_INTENT_PATTERNS = (
    ("author", re.compile(
        r"\bwho\s+(?:wrote|authored|penned|composed\s+the\s+(?:lyrics|words))\b"
        r"|\bwho\s+is\s+the\s+(?:author|writer|songwriter|playwright|poet)\b"
        r"|\b(?:author|writer)\s+of\b"
        r"|\bwho\s+wrote\s+the\s+(?:book|novel|song|lyrics|story|poem|script)\b",
        re.I)),
    ("director", re.compile(
        r"\bwho\s+(?:directed|made|filmed)\b"
        r"|\bwho\s+is\s+the\s+(?:director|filmmaker)\b"
        r"|\bdirector\s+of\b", re.I)),
    ("composer", re.compile(
        r"\bwho\s+(?:composed|scored)\b"
        r"|\bwho\s+is\s+the\s+(?:composer|conductor)\b", re.I)),
    ("artist", re.compile(
        r"\bwho\s+(?:painted|sculpted|drew|illustrated)\b"
        r"|\bwho\s+is\s+the\s+artist\b", re.I)),
    ("inventor", re.compile(
        r"\bwho\s+(?:invented|discovered|designed|engineered)\b"
        r"|\bwho\s+is\s+the\s+(?:inventor|discoverer)\b", re.I)),
    ("founder", re.compile(
        r"\bwho\s+(?:founded|co-founded|started|owns|created)\b"
        r"|\bfounder\s+of\b", re.I)),
)


def _query_intent(query: str) -> str | None:
    """Classify a short question so ranking can prefer the page that answers it."""
    q = (query or "").strip()
    if not q or len(q) > 160:
        return None
    for name, pattern in _INTENT_PATTERNS:
        if pattern.search(q):
            return name
    return None


def _has_intent_word(title: str, words) -> bool:
    """Whole-word check: "play" must not match "PlayStation" or "display"."""
    t = (title or "").lower()
    if not t or not words:
        return False
    pat = r"(?<![a-z])(?:" + "|".join(re.escape(w) for w in words) + r")(?![a-z])"
    return re.search(pat, t) is not None


_CHITCHAT = re.compile(
    r"^\s*(?:hi|hey|hello|yo|sup|thanks|thank\s+you|ok(?:ay)?|cool|nice|great"
    r"|perfect|bye|good\s+(?:morning|afternoon|evening|night)|lol|haha)"
    r"[\s!.,?]*$",
    re.I,
)

_NO_SEARCH = re.compile(
    r"```"
    r"|\b(?:write|rewrite|refactor|debug|optimi[sz]e|translate|convert)\b[^.]{0,60}"
    r"\b(?:code|function|script|program|python|javascript|js|sql|regex|query)\b"
    r"|\b(?:invent|make\s+up|pretend|imagine|story\s+about|poem\s+about)\b"
    r"|\b(?:joke|pun|haiku|limerick|riddle)\b"
    r"|\bhow\s+(?:do|can|should)\s+i\b[^.]{0,80}\bin\s+(?:python|javascript|js"
    r"|typescript|sql|rust|go|java|c\+\+|css|html|bash|regex)\b",
    re.I,
)

_FRESH_WORDS = re.compile(
    r"\b(?:latest|current|currently|today|tonight|tomorrow|yesterday|nowadays"
    r"|recent|recently|newest|updated|price|prices|cost|release[sd]?"
    r"|version|scores?|standings|schedule[sd]?|news|weather|forecast"
    r"|stock|share\s+price|exchange\s+rate|inflation|unemployment|election"
    r"|who\s+is\s+the\s+(?:president|prime\s+minister|ceo|chairman|king|queen)\b"
    r"|how\s+much\s+(?:is|are|does|do)\b)\b",
    re.I,
)

_FACT_PHRASE = re.compile(
    r"\b(?:capital|population|currency|area|language|flag|anthem)\s+of\b"
    r"|\bhow\s+(?:tall|high|long|old|far|big|heavy|deep)\b"
    r"|\b(?:when|where|who|which)\s+(?:did|was|were|is|are|invented|wrote|founded)\b",
    re.I,
)


def needs_web_search(text: str) -> bool:
    """Should a chat turn pull fresh web context without the user asking?

    Local models happily answer "who wrote dune" from memory and get details
    wrong, so question-shaped asks get grounded automatically. Chit-chat, code
    work, and creative writing are skipped because results only add noise.
    """
    t = (text or "").strip()
    if len(t) < 8 or len(t) > 600:
        return False
    if _CHITCHAT.match(t) or _NO_SEARCH.search(t):
        return False
    # "so how do i install X" is the same ask as "how do i install X": the
    # conversational lead-in carries no signal, so read past it
    core = _plan_core(t) or t
    if (_QUESTION_LEAD.match(t) or t.endswith("?") or _query_intent(t)
            or _QUESTION_LEAD.match(core)):
        return True
    return bool(_FRESH_WORDS.search(core) or _FACT_PHRASE.search(core))


# --------------------------------------------------------------------------
# smart predicted prompt: read the ask before the model does
# --------------------------------------------------------------------------
#
# A small model answers best when the question is decomposed for it. This
# builds a plan from the raw user turn - what kind of ask it is, which
# sub-questions it implies, the queries worth searching, and the shape the
# final answer should take - then hands that plan to the model as context and
# to the browser as a preview. Everything here is regex + heuristics: no extra
# model call, no network.

PLAN_MAX_QUERIES = 4
# how many of those a single chat turn may actually run (keyless engines throttle)
PLAN_CHAT_QUERIES = 2

# (name, human label, detector) - first match wins, specific before general
_PLAN_TASKS = (
    ("code", "code", re.compile(
        r"```|\b(?:traceback|stack ?trace|segfault|refactor|regex|sql|"
        r"code|function|script|compile|debug|unit test|api endpoint)\b", re.I)),
    ("math", "calculation", re.compile(
        r"\b(?:calculate|solve|compute|derivative|integral|probability|"
        r"how many|percent|percentage)\b|[\d)]\s*[-+*/^]\s*[\d(]", re.I)),
    ("compare", "comparison", re.compile(
        r"\b(?:vs\.?|versus|compared (?:to|with)|difference between|"
        r"better than|which is better|pros and cons)\b", re.I)),
    ("current", "current facts", re.compile(
        r"\b(?:latest|newest|current|today|tonight|this (?:week|month|year)|"
        r"right now|as of|news|release date|price of|stock|weather|"
        r"who won|score)\b", re.I)),
    ("howto", "how-to", re.compile(
        r"\b(?:how (?:do|to|can|should)|steps? to|set ?up|install|configure|"
        r"fix|enable|migrate|deploy)\b", re.I)),
    ("cause", "explanation", re.compile(
        r"\b(?:why|what causes?|reason (?:for|behind)|how come)\b", re.I)),
    ("list", "list", re.compile(
        r"\b(?:list|examples? of|name (?:some|a few)|give me \d+|top \d+|"
        r"enumerate|what are (?:the|some))\b", re.I)),
    ("creative", "creative", re.compile(
        r"\b(?:write (?:me )?(?:a|an|some) (?:poem|story|song|essay|joke)|"
        r"brainstorm|imagine|fiction|draft (?:a|an))\b", re.I)),
    ("definition", "definition", re.compile(
        r"\b(?:what is|what are|who is|who was|define|meaning of|"
        r"tell me about|explain the|"
        r"(?:explain|describe)\s+(?!(?:why|how come|what causes?)\b))\b", re.I)),
)

_PLAN_OUTLINES = {
    "current": ["One-line answer with the date it is true as of",
                "The freshest facts, each with its source link",
                "What is still unconfirmed or may change soon"],
    "compare": ["Verdict in one sentence",
                "{a} on its own terms",
                "{b} on its own terms",
                "Where each one wins, and the deciding criterion"],
    "howto": ["The shortest working path, in one sentence",
              "Numbered steps in the order they must happen",
              "The step people usually get wrong, and the check that proves it worked"],
    "definition": ["Plain-language definition in one sentence",
                   "A concrete example",
                   "Where it matters / how it is commonly confused"],
    "cause": ["The direct cause in one sentence",
              "The mechanism or evidence behind it",
              "Competing explanations and what the sources do not settle"],
    "list": ["Scope: what is being listed and how it is ordered",
             "The items, grouped",
             "A one-line note on the weakest-sourced entry"],
    "code": ["What the code must do, restated in one line",
             "The code itself",
             "How to run or verify it",
             "Edge cases and failure modes"],
    "math": ["The answer, up front",
             "The working, one step per line",
             "Sanity check / assumptions"],
    "creative": ["The piece itself",
                 "One line on the choices made (tone, form)"],
    "general": ["The direct answer first, in one or two sentences",
                "Supporting detail the question actually asked for",
                "What could not be confirmed, if anything"],
}

_PLAN_GUARDRAILS = {
    "current": ["Every date, version, price and name must come from a tool result.",
                "If no result states the figure, write that the sources do not show it."],
    "compare": ["Give both sides the same depth - do not favour the first item named.",
                "Name the criterion that decides the comparison instead of hedging."],
    "howto": ["Do not invent commands, flags or menu paths; if a step is not in the "
              "sources or your training, mark it as needing verification."],
    "list": ["Never pad the list to hit a count. Fewer, sourced items beat a full set of guesses."],
    "code": ["State assumptions about the environment; do not claim the code was run if it was not."],
    "math": ["Show the arithmetic; do not present a computed number without its inputs."],
    "creative": ["No sourcing needed; keep invented facts clearly fictional."],
}

_PLAN_CONF = re.compile(
    r"\b(?:i think|i believe|not sure|maybe|probably|guess|something like)\b", re.I)

# pure small talk: nothing to search for, nothing to outline
_PLAN_CHAT = re.compile(
    r"^(?:hi|hey|hello|yo|sup|hiya|howdy|good (?:morning|afternoon|evening)|"
    r"thanks|thank you|thx|ty|ok|okay|cool|nice|got it|great|"
    r"how are you|what'?s up|who are you|are you there|"
    r"bye|goodbye|see you|lol|haha|yes|no|sure|wtf)\b"
    r"|^(?:can you )?(?:help|assist) me\??$|^(?:test|ping|there)\b", re.I)

# filler that can open a real question: "ok now explain rank fusion"
# words that always open a chat turn and never open a topic
_PLAN_CHAT_LEAD = re.compile(
    r"^(?:please|kindly|ok|okay|alright|there(?=\s*,)|oh|ah|hmm|mm|yeah|"
    r"hi|hey|hello|yo|sup|hiya|"
    r"howdy|good (?:morning|afternoon|evening)|thanks|thank you|thx|ty|"
    r"got it)\b[\s,!.?]*(?:then\b[\s,!.?]*)?", re.I)

# words that open a chat turn but are also ordinary nouns/adjectives ("well water
# testing", "great lakes weather"), so only strip them when a function word that
# cannot continue a noun phrase follows
_PLAN_CHAT_FILLER = re.compile(
    r"^(?:so|well|now|cool|nice|great|sure|right)\b\s*"
    r"(?:,|:|\b(?:i|i'm|im|you|you're|we|it|it's|that|that's|this|there|then|about|"
    r"what|how|why|when|where|which|who|can|could|should|would|will|do|does|did|is|"
    r"are|was|were|let|lets|anyway|anyhow|also|maybe|perhaps)\b)[\s,!.?]*", re.I)

# the "..." of a thank-you turn: "thanks, that makes sense"
_PLAN_CHAT_ACK = re.compile(
    r"^(?:(?:that|this|it|you)\s+)?(?:makes?\s+sense|works?|worked|helps?|helped|"
    r"is\s+(?:great|cool|awesome|amazing|perfect|clear|fine)|"
    r"sounds?\s+(?:good|great|right|fine)|got\s+it)\b", re.I)

_PLAN_CHAT_TAIL = ("", "there", "all", "everyone", "everybody", "guys", "folks",
                   "again", "so much", "a lot", "for the help", "for your help")

# words that may follow an acknowledgement without making it a real question
_PLAN_CHAT_TAIL_WORDS = frozenset({
    "then", "too", "now", "for", "the", "your", "a", "lot", "so", "much",
    "help", "advice", "answer", "answers", "man", "buddy", "friend", "mate",
    "to", "me", "very", "really", "totally", "it", "all", "again", "both",
    "well", "good", "great", "perfect"})


def _plan_strip_chat(t: str) -> str:
    for _ in range(4):
        m = _PLAN_CHAT_LEAD.match(t or "") or _PLAN_CHAT_FILLER.match(t or "")
        if not m or not m.end():
            break
        t = t[m.end():]
    return (t or "").strip()


def _plan_core(text: str) -> str:
    """The ask minus chat lead-ins and request frames ("there, could you maybe ...")."""
    t = (text or "").strip()
    for _ in range(3):
        nxt = _plan_strip_chat(_PLAN_FRAME.sub("", _plan_strip_chat(t)).strip())
        if not nxt or nxt == t:
            break
        t = nxt
    return t


def _plan_raw_query(text: str) -> str:
    """Question-shaped ask with only the conversational wrapping removed."""
    t = _plan_core(_clean_query(text))
    t = re.sub(r"^(?:maybe|possibly|perhaps|just|anyway|ok|okay|please)\b[\s,]+",
               "", t, flags=re.I)
    t = re.sub(r"^(?:tell|show|explain)\s+me\s+(?:about\s+)?", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" ?.")

# request frames carry no task signal: "can you tell me how to X" is a how-to
_PLAN_FRAME = re.compile(
    r"^(?:(?:please|kindly|hey|hi)\s+)?"
    r"(?:(?:can|could|would|will)\s+(?:you|i|we)\s+)?"
    r"(?:(?:i\s+(?:want|need)\s+to\s+know|i'm\s+(?:wondering|curious))\s+)?"
    r"(?:please\s+)?", re.I)


def _plan_ack_only(rest: str) -> bool:
    """True when the text is nothing but an acknowledgement ("that makes sense")."""
    ack = _PLAN_CHAT_ACK.match(rest or "")
    if not ack:
        return False
    words = re.findall(r"[a-z']+", (rest or "")[ack.end():].lower())
    return all(w in _PLAN_CHAT_TAIL_WORDS for w in words)


def _plan_task(text: str) -> str:
    t = _PLAN_FRAME.sub("", text or "").strip()
    core = _plan_strip_chat(t)
    if not core.strip(" ,.!?-"):
        return "chat"
    for name, _label, rx in _PLAN_TASKS:
        if rx.search(core):
            return name
    if _plan_ack_only(t):
        return "chat"
    m = _PLAN_CHAT.match(t or "")
    if m:
        rest = (t or "")[m.end():].strip(" ,.!?-'\"")
        if _plan_ack_only(rest):
            # "thanks, that makes sense" -- the tail is just an acknowledgement
            return "chat"
        # otherwise the greeting has to be the whole message: "nice hash mining"
        # opens with a small-talk word but is a real topic
        if rest in _PLAN_CHAT_TAIL and len(core.split()) <= 3:
            return "chat"
    return "general"


def _plan_label(task: str) -> str:
    if task == "chat":
        return "small talk"
    for name, label, _rx in _PLAN_TASKS:
        if name == task:
            return label
    return "question"


def _plan_entities(text: str) -> list:
    """Names, quoted terms, years and figures the answer has to be right about."""
    out = []

    def add(v):
        v = (v or "").strip(" ,.;:!?\"'()[]")
        if len(v) >= 2 and v.lower() not in (x.lower() for x in out):
            out.append(v)

    for m in re.findall(r"[\"“'‘]([^\"”'’]{2,60})[\"”'’]", text):
        add(m)
    for m in re.findall(
            r"\b(?:[A-Z][\w'’-]+(?:\s+(?:of|the|de|van|and)?\s*[A-Z][\w'’-]+)*)\b", text):
        add(m)
    for m in re.findall(r"\b(?:1[6-9]\d{2}|20\d{2})\b", text):
        add(m)
    for m in re.findall(r"\b\d+(?:[.,]\d+)?\s?(?:%|kg|km|mi|gb|tb|mb|ms|"
                        r"usd|eur|gbp|dollars?|euros?|people|users?)\b", text, re.I):
        add(m)
    return out[:6]


def _plan_head(text: str) -> str:
    """Reduce an ask to the bare phrase worth searching."""
    t = _clean_query(text)
    lead = (
        r"(?:can|could|would|will|do|does|did|should)\s+(?:you|i|we|one)\s+"
        r"(?:(?:please|maybe|possibly|perhaps|just)\s+)*",
        r"(?:please|kindly|hey|hi)\s+(?:can|could|would)\s+(?:you|i)\s+(?:(?:please|maybe|possibly|perhaps|just)\s+)*",
        r"i\s+(?:am|'m)\s+(?:wondering|curious)\s+(?:about\s+)?",
        r"(?:maybe|possibly|perhaps|just|anyway|ok|okay)\b[\s,]+",
        r"(?:you|i)\s+(?:can|could|would|will)\s+"
        r"(?:(?:please|maybe|possibly|perhaps|just)\s+)*",
        r"right(?=\s*,)\s*,?\s*",
        r"what(?:'s|s)\s+(?:the\s+)?",
        r"what\s+about\s+",
        r"(?:best|easiest|quickest|fastest|simplest|proper|correct|right)\s+way\s+to\s+",
        r"(?:explain|describe|define|clarify)\s+(?:to\s+me\s+)?(?:about\s+)?",
        r"how\s+(?:do|does|can|would|should)\s+(?:i|you|we|one)\s+",
        r"how\s+to\s+", r"how\s+",
        r"what\s+(?:is|are|was|were)\s+(?:the\s+)?",
        r"what\s+(?:does|do)\s+",
        r"why\s+(?:is|are|does|do|did)\s+", r"why\s+",
        r"who\s+(?:wrote|made|invented|created|is|was)\s+", r"who\s+",
        r"when\s+(?:did|was|is|will)\s+", r"where\s+(?:is|was|can)\s+",
        r"which\s+(?:is|one\s+is)\s+",
        r"(?:give|show|list)\s+me\s+(?:\d+\s+)?(?:some\s+)?(?:examples?\s+of\s+|ways?\s+to\s+|reasons?\s+(?:why\s+)?)?",
        r"(?:tell|explain)\s+me\s+(?:about\s+)?",
        r"(?:latest|current|newest)\s+",
        r"(?:i|we|you)\s+(?:want|need)\s+to\s+",
    )
    for _ in range(3):
        stripped = re.sub(r"^(?:please\s+)?(?:" + "|".join(lead) + ")", "", t, flags=re.I)
        if stripped == t:
            break
        t = stripped
    t = re.sub(r"^(?:the|a|an)\s+(?=\S.*\s)", "", t, flags=re.I)
    t = re.sub(r"\s+(?:to|for|with)\s+me$", "", t, flags=re.I)
    t = re.sub(r"^(?:really|actually|just|also|right|anyway|ok|okay)\b[\s,]*", "", t, flags=re.I)
    t = t.replace('"', " ")
    return re.sub(r"\s+", " ", t).strip(" ?.")[:90]


def _plan_side(text: str) -> str:
    """One side of a comparison: the noun phrase, minus trailing qualifiers."""
    t = re.sub(r"^(?:which|what|who|should i (?:use|pick|choose)|do i use|is)\b",
               "", text, flags=re.I).strip(" ,:?.")
    t = re.sub(r"\b(?:is\s+)?(?:better|best|faster|cheaper|worse)\b", "", t, flags=re.I)
    out = re.split(r"\s+(?:for|on|in|with|when|if|at|to|under)\s+", t,
                   maxsplit=1, flags=re.I)[0].strip(" ,:?.")
    return (out or t).strip()[:60]


def _plan_compare_sides(text: str):
    m = re.search(r"\s+(?:vs\.?|versus|compared (?:to|with)|or)\s+", text, re.I)
    if not m:
        m = re.search(r"\bdifference between\s+(.+?)\s+and\s+(.+)$", text, re.I)
        if m:
            return m.group(1).strip(" ?."), m.group(2).strip(" ?.")
        return "", ""
    left = text[:m.start()].strip(" ?.")
    right = text[m.end():].strip(" ?.")
    # keep the left side short: "which is better for gaming, x" -> "x"
    left = re.sub(r"^(?:which|what|who)\b.*?[,:]\s*", "", left, flags=re.I) or left
    right = re.split(r"[,.?]| - |\bbecause\b", right)[0].strip() or right
    return _plan_side(left), _plan_side(right)


def _plan_queries(task: str, subject: str, text: str, sides=()) -> list:
    """Search strings worth running for this ask, best first."""
    if task == "chat":
        return []
    head = _plan_head(text) or subject or text
    a, b = sides if len(sides) == 2 else ("", "")
    if task == "compare" and a and b:
        cands = [f"{a} vs {b}", f"{a} vs {b} differences",
                 f"{a} specifications", f"{b} specifications"]
    else:
        raw_q = _plan_raw_query(text) or subject
        # a question-shaped ask searches better verbatim than as a bare phrase
        if head and head != raw_q and (text or "").strip().endswith("?"):
            cands = [raw_q, head]
        else:
            cands = [head] if head else [raw_q]
    if task == "current":
        yr = time.strftime("%Y")
        cands += [f"{head} {yr}", f"{head} news"]
    elif task == "howto":
        cands += [f"{head} step by step", f"{head} troubleshooting"]
    elif task == "cause":
        cands += [f"{head} reason", f"{head} mechanism"]
    elif task == "definition":
        cands += [f"{head} example", f"{head} explained"]
    elif task == "list":
        cands += [f"{head} list", f"{head} ranked"]
    elif task == "code":
        cands += [f"{head} documentation", f"{head} error"]
    elif task == "general":
        cands += [subject, f"{head} facts"]
    seen, kept = [], []
    for q in cands:
        q = re.sub(r"\s+", " ", (q or "")).strip(" ?")
        if len(q) < 3:
            continue
        toks = set(re.findall(r"\w+", q.lower()))
        # a candidate that only repeats words we already search is noise
        if any(toks <= prev for prev in seen):
            continue
        seen.append(toks)
        kept.append(q[:120])
    if len(kept) < 2:
        kept.append(f"{kept[0] if kept else subject} facts")
    return kept[:PLAN_MAX_QUERIES]


def _plan_subquestions(task: str, subject: str, sides=()) -> list:
    a, b = sides if len(sides) == 2 else ("", "")
    if task == "compare" and a and b:
        return [f"What is {a} good at?", f"What is {b} good at?",
                f"What actually separates {a} from {b}?"]
    if task == "current":
        return [f"What is the current state of {subject}?",
                "Is the source from this month or older?"]
    if task == "howto":
        return [f"What are the required steps for {subject}?",
                "What breaks most often, and how is it detected?"]
    if task == "cause":
        return [f"What is the accepted cause of {subject}?",
                "Is there a competing explanation?"]
    if task == "definition":
        return [f"What exactly is {subject}?", f"What is a concrete example of {subject}?"]
    if task == "list":
        return [f"What is the scope of {subject}?",
                "Which items are actually sourced?"]
    if task == "code":
        return ["What is the exact API or signature involved?",
                "What error case must be handled?"]
    return [f"What is being asked about {subject}?"] if subject else []


def build_plan(text: str, history: list | None = None) -> dict:
    """Turn one user turn into an answering plan. Pure, cheap, no I/O."""
    raw = (text or "").strip()
    task = _plan_task(raw)
    # greetings and filler ("ok now ...") carry no task signal, and they pollute
    # the subject and the search strings, so plan on the stripped core
    core = _plan_core(raw) or raw
    subject = (_plan_head(core) or _subject(core) or _clean_query(core) or core)[:120]
    sides = _plan_compare_sides(core) if task == "compare" else ("", "")
    if sides[0] and sides[1]:
        subject = f"{sides[0]} vs {sides[1]}"[:120]
    outline = [s.format(a=sides[0] or "option A", b=sides[1] or "option B")
               for s in _PLAN_OUTLINES.get(task, _PLAN_OUTLINES["general"])]
    guard = list(_PLAN_GUARDRAILS.get(task, []))
    guard.append("Answer the literal question; do not restate the plan or the outline "
                 "as prose - the reader only sees the answer.")

    needs_web = needs_web_search(raw)
    fresh = bool(re.search(
        r"\b(?:latest|newest|current|today|this (?:week|month|year)|price|"
        r"version|release|news|who won)\b", raw, re.I))
    hedge = bool(_PLAN_CONF.search(raw))
    confidence = "high" if (len(raw) > 11 and not needs_web
                            and task in ("code", "math", "creative", "howto")) else "medium"
    if hedge or len(raw) < 12 or fresh:
        confidence = "low"

    if task == "chat":
        # nothing to research, nothing to outline, nothing to hedge about
        subject, needs_web, fresh, confidence = raw[:120], False, False, "low"

    plan = {
        "task": task,
        "label": _plan_label(task),
        "subject": subject[:120],
        "entities": _plan_entities(core),
        "sides": [s for s in sides if s],
        "queries": _plan_queries(task, subject, core, sides),
        "sub_questions": _plan_subquestions(task, subject, sides)[:4],
        "outline": outline,
        "guardrails": guard,
        "needs_web": needs_web,
        "needs_fresh": fresh,
        "confidence": confidence,
    }
    plan["prompt"] = render_plan_prompt(plan)
    return plan


def render_plan_prompt(plan: dict) -> str:
    """The system-context block that makes the model answer in layers."""
    if not plan or not plan.get("outline"):
        return ""
    if plan.get("task") == "chat":
        return ""
    lines = ["Answer plan for the user's latest message (built before you reply; "
             "follow it silently):", ""]
    lines.append(f"- Ask type: {plan['label']}")
    if plan.get("subject"):
        lines.append(f"- Question is about: {plan['subject']}")
    if plan.get("entities"):
        lines.append("- Details that must be exactly right: "
                     + ", ".join(plan["entities"]))
    lines.append("- Cover these sub-questions, in this order:")
    for q in plan.get("sub_questions", []):
        lines.append(f"    {q}")
    lines.append("- Shape of the answer:")
    for i, step in enumerate(plan["outline"], 1):
        lines.append(f"    {i}. {step}")
    if plan.get("queries"):
        searched = plan.get("searched") or []
        if searched:
            lines.append("- Already searched for you this turn: "
                         + "; ".join(searched))
        else:
            lines.append("- Search strings planned for this turn (run by the harness, "
                         "not by you): " + "; ".join(plan["queries"]))
    if plan.get("guardrails"):
        lines.append("- Non-negotiables for this ask type:")
        for g in plan["guardrails"]:
            lines.append(f"    * {g}")
    lines.append("If a sub-question is not answered by the context you were given, say so "
                 "in one short line and move on. Never invent detail to complete the shape.")
    return "\n".join(lines)


def public_plan(plan: dict | None) -> dict | None:
    """The trimmed shape the browser uses for the predicted-prompt preview."""
    if not plan:
        return None
    out = {k: plan.get(k) for k in (
        "task", "label", "subject", "queries", "sub_questions", "outline",
        "needs_web", "confidence", "prompt", "searched")}
    if out.get("searched"):
        # once the harness has really run the searches, the card shows those
        out["queries"] = list(out["searched"])
    return out


def _norm_url(url: str) -> str:
    try:
        p = urllib.parse.urlparse((url or "").strip())
    except Exception:
        return url or ""
    host = (p.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return (host + p.path.rstrip("/")) or (url or "")


def _strip_tags(raw: str, limit: int = 320) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    txt = html.unescape(re.sub(r"\s+", " ", txt)).strip()
    return txt[:limit]


def _join_spans(value) -> str:
    """Mwmbl returns highlighted text as a list of {value, is_bold} spans."""
    if isinstance(value, list):
        return "".join(str(part.get("value", "")) for part in value if isinstance(part, dict))
    return str(value or "")


def brave_search(query: str, count: int = 8, key: str = ""):
    r = requests.get(
        "https://api.search.brave.com/res/v1/web/search",
        params={"q": query, "count": min(max(count, 1), 20), "safesearch": "moderate"},
        headers={**SEARCH_HEADERS, "X-Subscription-Token": key,
                 "Accept-Encoding": "gzip"},
        timeout=15,
    )
    r.raise_for_status()
    out = []
    for item in ((r.json().get("web") or {}).get("results") or [])[:count]:
        out.append({
            "title": _strip_tags(item.get("title"), 200),
            "url": item.get("url", ""),
            "snippet": _strip_tags(item.get("description"), 400),
            "engine": "brave",
        })
    return [x for x in out if x["url"]]


def tavily_search(query: str, count: int = 8, key: str = ""):
    r = requests.post(
        "https://api.tavily.com/search",
        json={"api_key": key, "query": query, "max_results": max(count, 3),
              "search_depth": "basic", "include_answer": True},
        headers={**SEARCH_HEADERS, "Authorization": f"Bearer {key}"},
        timeout=20,
    )
    r.raise_for_status()
    data = r.json()
    out = []
    for item in (data.get("results") or [])[:count]:
        out.append({
            "title": _strip_tags(item.get("title"), 200),
            "url": item.get("url", ""),
            "snippet": _strip_tags(item.get("content"), 400),
            "engine": "tavily",
        })
    answer = (data.get("answer") or "").strip()
    if answer and out:
        out.insert(0, {"title": "Tavily answer", "url": out[0]["url"],
                       "snippet": _strip_tags(answer, 500), "engine": "tavily"})
    return [x for x in out if x["url"]]


def serper_search(query: str, count: int = 8, key: str = ""):
    r = requests.post(
        "https://google.serper.dev/search",
        json={"q": query, "num": min(max(count, 1), 20)},
        headers={**SEARCH_HEADERS, "X-API-KEY": key,
                 "Content-Type": "application/json"},
        timeout=15,
    )
    r.raise_for_status()
    data = r.json()
    out = []
    box = ((data.get("answerBox") or {}).get("answer")
           or (data.get("answerBox") or {}).get("snippet"))
    for item in (data.get("organic") or [])[:count]:
        out.append({
            "title": _strip_tags(item.get("title"), 200),
            "url": item.get("link", ""),
            "snippet": _strip_tags(item.get("snippet"), 400),
            "engine": "serper",
        })
    if box and out:
        out.insert(0, {"title": "Google answer box", "url": out[0]["url"],
                       "snippet": _strip_tags(box, 500), "engine": "serper"})
    return [x for x in out if x["url"]]


def searx_search(query: str, count: int = 8, base: str = ""):
    r = requests.get(
        base.rstrip("/") + "/search",
        params={"q": query, "format": "json", "language": "en-US", "safesearch": 1},
        headers=SEARCH_HEADERS, timeout=20,
    )
    r.raise_for_status()
    out = []
    for item in (r.json().get("results") or [])[:count]:
        out.append({
            "title": _strip_tags(item.get("title"), 200),
            "url": item.get("url", ""),
            "snippet": _strip_tags(item.get("content"), 400),
            "engine": "searx",
        })
    return [x for x in out if x["url"]]


def wikipedia_search(query: str, count: int = 5):
    r = requests.get(
        "https://en.wikipedia.org/w/api.php",
        params={
            "action": "query", "list": "search",
            "srsearch": _keyword_query(query),
            "format": "json", "srlimit": max(1, min(count, 10)),
            "srprop": "snippet",
        },
        headers=SEARCH_HEADERS, timeout=12,
    )
    r.raise_for_status()
    out = []
    for item in ((r.json().get("query") or {}).get("search") or []):
        title = item.get("title", "")
        if not title:
            continue
        out.append({
            "title": title,
            "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")),
            "snippet": _strip_tags(item.get("snippet"), 400),
            "engine": "wikipedia",
        })
    return out


def mwmbl_search(query: str, count: int = 8):
    r = requests.get(
        "https://api.mwmbl.org/api/v1/search/",
        params={"s": _keyword_query(query)},
        headers=SEARCH_HEADERS, timeout=12,
    )
    r.raise_for_status()
    data = r.json()
    items = data.get("results") if isinstance(data, dict) else data
    out = []
    for item in (items or [])[:count]:
        url = item.get("url", "")
        if not url:
            continue
        out.append({
            "title": _strip_tags(_join_spans(item.get("title")), 200),
            "url": url,
            "snippet": _strip_tags(_join_spans(item.get("extract")), 400),
            "engine": "mwmbl",
        })
    return out


def marginalia_search(query: str, count: int = 8):
    r = requests.get(
        "https://api.marginalia.nu/public/search/" + urllib.parse.quote(_keyword_query(query)),
        headers=SEARCH_HEADERS, timeout=12,
    )
    r.raise_for_status()
    out = []
    for item in ((r.json().get("results") or []))[:count]:
        url = item.get("url", "")
        if not url:
            continue
        out.append({
            "title": _strip_tags(item.get("title"), 200),
            "url": url,
            "snippet": _strip_tags(item.get("description"), 400),
            "engine": "marginalia",
        })
    return out


def _merge_rank(results: list, query: str, count: int) -> list:
    """Dedupe by host+path, then fuse rankings with reciprocal rank fusion.

    Each backend already orders its own hits far better than token overlap can
    (Wikipedia's search, for instance, puts the answer page first), so the
    engine rank is the primary signal. Our own scoring only (a) rewards exact
    query phrase matches, (b) weights engines by trust, and (c) drops hits that
    share nothing with the query.
    """
    q_tok = _tokens(query)
    phrase = " ".join(re.findall(r"[a-z0-9\u00c0-\u024f']+", (query or "").lower()))
    intent = _query_intent(query)
    intent_words = _INTENT_TITLE_WORDS.get(intent or "", ())
    # "who wrote 1984": every 1984 novel blurb literally reads "a 1984 novel
    # by ...", so intent boosts promote coincidence. Wikipedia's own ordering
    # already answers this one, so leave the ranks alone.
    if re.fullmatch(r"(?:1[0-9]{3}|20[0-9]{2})", _subject(query)):
        intent_words = ()
    best: dict = {}
    for r in results:
        u = _norm_url(r.get("url", ""))
        if not u:
            continue
        prev = best.get(u)
        if prev is None or len(r.get("snippet") or "") > len(prev.get("snippet") or ""):
            if prev is not None:
                r = {**r, "_rank": min(r.get("_rank", 99), prev.get("_rank", 99))}
            best[u] = r

    K = 40.0
    scored = []
    for r in best.values():
        engine = r.get("_engine") or r.get("engine") or ""
        weight = ENGINE_WEIGHT.get(engine, 0.3)
        rank = min(int(r.get("_rank", 99)), 99)
        score = weight / (K + rank)

        t_hit = len(q_tok & _tokens(r.get("title", "")))
        b_hit = len(q_tok & _tokens(r.get("snippet", "")))
        if q_tok and not (t_hit or b_hit):
            continue  # shares nothing with the query: junk
        if phrase:
            if phrase in (r.get("title") or "").lower():
                score += 0.4 * weight
            if phrase in (r.get("snippet") or "").lower():
                score += 0.15 * weight
        if intent_words:
            if _has_intent_word(r.get("title", ""), intent_words):
                # "who wrote dune" -> "Dune (novel)", not the franchise hub
                score += 0.08 * weight
            snip_l = (r.get("snippet") or "").lower()
            if " by " in snip_l and _has_intent_word(snip_l, intent_words):
                # "... is a novel by George Orwell": attribution in the blurb
                score += 0.05 * weight
        scored.append((score, rank, r.get("url", ""), r))
    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    out = []
    for _, _, _, r in scored[:count]:
        out.append({k: v for k, v in r.items() if not k.startswith("_")})
    return out


def search_web(query: str, count: int = 8, diag: list | None = None):
    """Search the web through JSON APIs only (no HTML scraping).

    Keyed APIs (brave / tavily / serper / searx) win when configured and return
    enough hits; otherwise merge the keyless backends (wikipedia / mwmbl /
    marginalia) and rank locally by query overlap.
    """
    q = _clean_query(query)
    if not q:
        return []
    key = f"{q}|{count}"
    cached = _cache_get(key)
    if cached is not None:
        if diag is not None:
            diag.append({"engine": "cache", "count": len(cached)})
        return cached

    setting = load_settings()
    results: list = []

    def run(name, fn):
        try:
            got = fn(q, count) or []
        except Exception as e:
            log(f"search: {name} failed: {type(e).__name__}: {e}")
            if diag is not None:
                diag.append({"engine": name, "count": 0,
                             "error": f"{type(e).__name__}: {e}"[:200]})
            return False
        if diag is not None:
            diag.append({"engine": name, "count": len(got)})
        for i, item in enumerate(got):
            if isinstance(item, dict):
                item.setdefault("_rank", i)
                item.setdefault("_engine", name)
        results.extend(got)
        return len(got) >= min(count, 5)

    chain = (
        ("brave", setting.get("brave_api_key"),
         lambda q_, n: brave_search(q_, n, setting["brave_api_key"])),
        ("tavily", setting.get("tavily_api_key"),
         lambda q_, n: tavily_search(q_, n, setting["tavily_api_key"])),
        ("serper", setting.get("serper_api_key"),
         lambda q_, n: serper_search(q_, n, setting["serper_api_key"])),
        ("searx", setting.get("searx_url"),
         lambda q_, n: searx_search(q_, n, setting["searx_url"])),
    )
    for name, enabled, fn in chain:
        if enabled and str(enabled).strip() and run(name, fn):
            break

    if len(results) < count:
        run("wikipedia", wikipedia_search)
    if len(results) < count:
        run("mwmbl", mwmbl_search)
    if len(results) < count:
        run("marginalia", marginalia_search)

    merged = _merge_rank(results, q, count)
    _cache_put(key, merged)
    return merged


# --------------------------------------------------------------------------
# page fetching
# --------------------------------------------------------------------------


def url_is_safe(url: str) -> tuple[bool, str]:
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return False, "unparseable url"
    if p.scheme not in ("http", "https"):
        return False, "only http/https allowed"
    host = p.hostname
    if not host:
        return False, "no host"
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False, "dns lookup failed"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False, "refusing to fetch private/local addresses"
    return True, ""


META_CHARSET_RE = re.compile(
    rb"""<meta[^>]+charset\s*=\s*["']?\s*([a-zA-Z0-9_\-]+)""", re.I
)


def decode_body(raw: bytes, ctype: str = "") -> str:
    """Decode a page body preferring a declared charset over guessing.

    servers often omit charset or send latin-1 while the bytes are UTF-8, which
    is what produced mojibake like 'ReykjavÃ­k'. So try, in order: the charset in
    the Content-Type header, the <meta charset> in the document, then UTF-8, and
    only then fall back to lossy CODEPAGE guesses.
    """
    cands = []
    m = re.search(r"charset\s*=\s*[\"']?([\w\-]+)", ctype or "", re.I)
    if m:
        cands.append(m.group(1))
    m = META_CHARSET_RE.search(raw[:4096])
    if m:
        cands.append(m.group(1).decode("ascii", "ignore"))
    cands += ["utf-8", "cp1252"]
    seen = set()
    for name in cands:
        name = name.strip().lower()
        if not name or name in seen:
            continue
        seen.add(name)
        if name in ("iso-8859-1", "latin-1", "latin1", "ascii", "us-ascii"):
            # ambiguous: only trust real UTF-8 first, handled by ordering below
            continue
        try:
            return raw.decode(name)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "ignore")


def fetch_page(url: str, max_bytes: int = 3_000_000):
    ok, why = url_is_safe(url)
    if not ok:
        raise ValueError(why)
    r = requests.get(url, headers=HEADERS, timeout=20, stream=True,
                     allow_redirects=True)
    r.raise_for_status()
    ctype = (r.headers.get("Content-Type") or "").lower()
    if not any(t in ctype for t in ("text/html", "text/plain", "xhtml", "xml", "json")):
        raise ValueError(f"unsupported content-type: {ctype or 'unknown'}")
    raw = b""
    for chunk in r.iter_content(65536):
        raw += chunk
        if len(raw) > max_bytes:
            break
    body = decode_body(raw, ctype)
    if "html" in ctype or body.lstrip().startswith("<"):
        title, text = html_to_text(body)
    else:
        title, text = "", body
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
        if m:
            title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    title = title or url
    return {"url": r.url or url, "title": title, "text": text,
            "chars": len(text), "content_type": ctype}


# --------------------------------------------------------------------------
# llama-server client
# --------------------------------------------------------------------------


class StreamAborted(Exception):
    pass


def llama_health():
    try:
        r = requests.get(f"{LLAMA_URL}/health", timeout=3)
        return r.status_code == 200
    except Exception:
        return False


def llama_models():
    try:
        r = requests.get(f"{LLAMA_URL}/v1/models", timeout=5)
        r.raise_for_status()
        ms = r.json().get("data", [])
        return [m.get("id") for m in ms]
    except Exception:
        return []


# --------------------------------------------------------------------------
# llama-server control (start / stop the model process from the UI)
# --------------------------------------------------------------------------

LLAMA_START_CMD = os.environ.get("LLAMA_START_CMD", "").strip()
LLAMA_STOP_TIMEOUT = float(os.environ.get("LLAMA_STOP_TIMEOUT", "12") or 12)
MODEL_START_SCRIPTS = ("start-qwen-fast.sh", "start-qwen.sh", "start-llama.sh",
                       "start-model.sh")
MODEL_PROC_NAMES = ("llama-server", "llama_server")
MODEL_LOG = DATA / "llama-server.log"
MODEL_LOG_MAX = 2_000_000

_model_lock = threading.Lock()
_model_state = {"last_start": 0.0, "last_error": ""}


def _proc_argv(pid: int) -> list:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except Exception:
        return []
    return [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]


def _pid_alive(pid: int) -> bool:
    """True when pid exists, is signalable by us, and is not a zombie."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
        st = stat.rsplit(") ", 1)[-1].split(" ", 1)[0]
        return st not in ("Z", "X", "x")
    except Exception:
        return True


def find_llama_pids() -> list:
    """Every llama-server style process on this machine (self excluded)."""
    me = os.getpid()
    pids = []
    try:
        entries = os.listdir("/proc")
    except Exception:
        return pids
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == me:
            continue
        argv = _proc_argv(pid)
        if not argv:
            continue
        exe = os.path.basename(argv[0])
        if any(exe.startswith(n) for n in MODEL_PROC_NAMES):
            pids.append(pid)
    return sorted(pids)


def model_pid():
    """llama-server pid, preferring the one serving our configured port."""
    pids = find_llama_pids()
    if not pids:
        return None
    port = urllib.parse.urlparse(LLAMA_URL).port or 8080
    want = str(port)
    for pid in pids:
        argv = _proc_argv(pid)
        for i, a in enumerate(argv):
            if a in ("--port", "-p") and i + 1 < len(argv) and argv[i + 1] == want:
                return pid
            if a == f"--port={want}":
                return pid
    return pids[0]


def model_log_tail(lines: int = 10, limit: int = 6000) -> str:
    try:
        with MODEL_LOG.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit))
            chunk = f.read().decode("utf-8", "replace")
    except Exception:
        return ""
    rows = [ln.rstrip() for ln in chunk.splitlines() if ln.strip()]
    return "\n".join(rows[-lines:])


def proc_start_epoch(pid) -> float:
    """Wall-clock start time of a pid, from /proc (<pid>/stat + btime)."""
    if not pid:
        return 0.0
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read().decode("utf-8", "replace")
        fields = stat[stat.rindex(")") + 2:].split()
        ticks = float(fields[19])  # starttime, field 22 overall
        btime = 0.0
        with open("/proc/stat", "rb") as f:
            for line in f.read().decode("utf-8", "replace").splitlines():
                if line.startswith("btime "):
                    btime = float(line.split()[1])
                    break
        hz = float(os.sysconf("SC_CLK_TCK")) or 100.0
        return btime + ticks / hz
    except Exception:
        return 0.0


def _model_log_rotate():
    try:
        if MODEL_LOG.exists() and MODEL_LOG.stat().st_size > MODEL_LOG_MAX:
            MODEL_LOG.replace(MODEL_LOG.with_suffix(".log.1"))
    except Exception:
        pass


def model_start_command() -> str:
    """Command used to launch the model: LLAMA_START_CMD or ~/start-*.sh."""
    if LLAMA_START_CMD:
        return LLAMA_START_CMD
    home = Path.home()
    for name in MODEL_START_SCRIPTS:
        p = home / name
        if p.is_file() and os.access(p, os.R_OK):
            return f"bash {shlex.quote(str(p))}"
    return ""


def model_status() -> dict:
    healthy = llama_health()
    pid = model_pid()
    cmd = model_start_command()
    with _model_lock:
        started = _model_state["last_start"]
        err = _model_state["last_error"]
    state = "running" if healthy else ("starting" if pid else "stopped")
    since = int(started) if started else int(proc_start_epoch(pid))
    return {
        "state": state,
        "healthy": healthy,
        "pid": pid,
        "start_cmd": cmd,
        "can_start": bool(cmd),
        "since": since,
        "log_path": str(MODEL_LOG),
        "log_tail": model_log_tail(),
        "error": "" if healthy else err,
    }


def model_start() -> dict:
    st = model_status()
    if st["healthy"]:
        return {**st, "ok": True, "note": "already running"}
    if st["pid"]:
        return {**st, "ok": True, "note": f"already starting (pid {st['pid']})"}
    cmd = st["start_cmd"]
    if not cmd:
        msg = ("no start command: set LLAMA_START_CMD, or add one of "
               + ", ".join(MODEL_START_SCRIPTS) + f" to {Path.home()}")
        with _model_lock:
            _model_state["last_error"] = msg
        return {**st, "ok": False, "error": msg}
    _model_log_rotate()
    try:
        MODEL_LOG.parent.mkdir(parents=True, exist_ok=True)
        with MODEL_LOG.open("ab") as logf:
            logf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} start: {cmd} ===\n".encode())
            logf.flush()
            proc = subprocess.Popen(
                cmd, shell=True, cwd=str(Path.home()),
                stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True,
            )
    except Exception as e:
        msg = f"could not launch model: {e}"
        with _model_lock:
            _model_state["last_error"] = msg
        log("model start failed", cmd, e)
        return {**st, "ok": False, "error": msg}
    with _model_lock:
        _model_state["last_start"] = time.time()
        _model_state["last_error"] = ""
    log("model start", cmd, "launcher pid", proc.pid)
    out = model_status()
    if not out["healthy"]:
        out["state"] = "starting"
    return {**out, "ok": True, "note": "starting", "launcher_pid": proc.pid}


def model_stop() -> dict:
    pids = find_llama_pids()
    if not pids:
        with _model_lock:
            _model_state["last_start"] = 0.0
        return {**model_status(), "ok": True, "note": "not running", "signalled": []}
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            log("model stop SIGTERM", pid)
        except ProcessLookupError:
            pass
        except Exception as e:
            log("model stop signal error", pid, e)
    deadline = time.time() + LLAMA_STOP_TIMEOUT
    while time.time() < deadline and any(_pid_alive(p) for p in pids):
        time.sleep(0.2)
    killed = [p for p in pids if _pid_alive(p)]
    for pid in killed:
        try:
            os.kill(pid, signal.SIGKILL)
            log("model stop SIGKILL", pid)
        except Exception:
            pass
    if killed:
        time.sleep(0.5)
    for _ in range(24):
        if not llama_health():
            break
        time.sleep(0.25)
    with _model_lock:
        _model_state["last_start"] = 0.0
    out = model_status()
    still = model_pid()
    return {**out, "ok": not still, "note": "stopped",
            "signalled": pids, "killed": killed,
            "error": "" if not still else f"could not stop pid {still}"}


TOOL_OPEN = "<tool_call>"
TOOL_CLOSE = "</tool_call>"
TOOL_BLOCK_RE = re.compile(r"<tool_call>.*?</tool_call>", re.S)


def strip_tool_markup(text: str) -> str:
    """Remove raw <tool_call>...</tool_call> blocks the model may emit as text."""
    return TOOL_BLOCK_RE.sub("", text or "").strip()


URL_IN_TEXT_RE = re.compile(r"https?://\S+")


def ensure_source_links(text: str, sources: list) -> str:
    """Guarantee a citation when the answer rests on fetched results.

    Sources are real tool results, so appending them is never an invented
    citation. Only fires when the model forgot to link anything.
    """
    if not sources or URL_IN_TEXT_RE.search(text or ""):
        return text
    seen = set()
    lines = []
    for s in sources:
        url = (s or {}).get("url") or ""
        if not url or url in seen:
            continue
        seen.add(url)
        title = ((s or {}).get("title") or url).replace("[", "(").replace("]", ")")
        lines.append(f"- [{title}]({url})")
        if len(lines) >= 3:
            break
    if not lines:
        return text
    body = (text or "").rstrip()
    return (body + "\n\n" if body else "") + "Sources:\n" + "\n".join(lines)


class ToolTagFilter:
    """Drop <tool_call> markup from streamed text, holding back partial tags."""

    def __init__(self, emit):
        self.emit = emit
        self.pending = ""
        self.inside = False
        self.dropped = False

    def feed(self, text: str):
        if not text:
            return
        self.pending += text
        while self.pending:
            if self.inside:
                i = self.pending.find(TOOL_CLOSE)
                if i < 0:
                    self.pending = ""
                    return
                self.pending = self.pending[i + len(TOOL_CLOSE):]
                self.inside = False
                continue
            i = self.pending.find(TOOL_OPEN)
            if i >= 0:
                if i:
                    self.emit(self.pending[:i])
                self.pending = self.pending[i + len(TOOL_OPEN):]
                self.inside = True
                self.dropped = True
                continue
            keep = 0
            for n in range(min(len(TOOL_OPEN) - 1, len(self.pending)), 0, -1):
                if self.pending.endswith(TOOL_OPEN[:n]):
                    keep = n
                    break
            if keep:
                head = self.pending[:-keep]
                if head:
                    self.emit(head)
                self.pending = self.pending[-keep:]
            else:
                self.emit(self.pending)
                self.pending = ""
            return

    def flush(self):
        if self.pending and not self.inside:
            self.emit(self.pending)
        self.pending = ""
        self.inside = False


def stream_completion(messages, tools=None, temperature=0.6, top_p=0.95,
                      top_k=20, max_tokens=4096, on_delta=None, effort="off",
                      on_reasoning=None):
    """Stream one assistant turn. Returns dict with content/tool_calls/usage."""
    payload = {
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": temperature,
        "top_p": top_p,
        "top_k": top_k,
        "max_tokens": max_tokens,
    }
    # Reasoning control is per-request: chat_template_kwargs merges over the
    # server's CLI defaults, so enable_thinking flips the template even though
    # llama-server was started with --reasoning off. The budget caps how long
    # the model may think before llama.cpp forces it out of the think block.
    spec = EFFORT_LEVELS.get(str(effort or "off").strip().lower())
    if spec:
        payload["chat_template_kwargs"] = {"enable_thinking": spec["think"]}
        if spec["think"] and spec["budget"] is not None:
            payload["reasoning_budget_tokens"] = spec["budget"]
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    content: list[str] = []
    reasoning: list[str] = []
    calls: dict[int, dict] = {}
    usage = {}
    finish = None

    try:
        r = requests.post(f"{LLAMA_URL}/v1/chat/completions", json=payload,
                          stream=True, timeout=(10, 900))
    except requests.exceptions.ConnectionError:
        raise RuntimeError(
            f"llama-server is not reachable at {LLAMA_URL}. "
            "Use ⏻ start model below, or run start-qwen-fast.sh."
        )
    with r:
        if r.status_code != 200:
            detail = r.text[:500]
            raise RuntimeError(f"llama-server {r.status_code}: {detail}")
        for chunk in r.iter_lines(decode_unicode=False):
            if not chunk:
                continue
            # requests defaults text/event-stream to latin-1, which turns
            # "café" into "cafÃ©". Decode the raw bytes as UTF-8 ourselves.
            raw = chunk.decode("utf-8", "replace")
            if not raw.startswith("data:"):
                continue
            data = raw[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            if obj.get("usage"):
                usage = obj["usage"]
            for ch in obj.get("choices") or []:
                d = ch.get("delta") or {}
                think = d.get("reasoning_content") or d.get("reasoning")
                if think:
                    reasoning.append(think)
                    if on_reasoning:
                        on_reasoning(think)
                txt = d.get("content")
                if txt:
                    content.append(txt)
                    if on_delta:
                        on_delta(txt)
                for tc in d.get("tool_calls") or []:
                    i = tc.get("index", 0)
                    slot = calls.setdefault(
                        i, {"id": "", "type": "function",
                            "function": {"name": "", "arguments": ""}}
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    f = tc.get("function") or {}
                    if f.get("name"):
                        slot["function"]["name"] = f["name"]
                    if f.get("arguments"):
                        slot["function"]["arguments"] += f["arguments"]
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]
    tool_calls = [calls[k] for k in sorted(calls)]
    return {"content": "".join(content), "tool_calls": tool_calls,
            "reasoning": "".join(reasoning),
            "usage": usage, "finish_reason": finish}


# --------------------------------------------------------------------------
# tools
# --------------------------------------------------------------------------

TOOLS_SPEC = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the live internet. Use this for current events, news, "
                "software versions, prices, documentation, or any fact you are "
                "not sure about. Returns titles, URLs and snippets."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "search query"},
                    "num_results": {"type": "integer",
                                    "description": "how many results (1-10)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": (
                "Download a web page and return its readable text. Use after "
                "web_search to read a promising result in depth. The page is "
                "also saved to the user's personal library for later recall."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "absolute http(s) URL"},
                    "max_chars": {"type": "integer",
                                  "description": "max characters to return (default 8000)"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_knowledge",
            "description": (
                "Search the user's personal library: pages previously read or "
                "explicitly saved. Use it before searching the web again on a "
                "topic you may have already researched."
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
]


def run_tool(name: str, args: dict, settings: dict, emit, collect=None):
    """Execute a tool. emit(dict) pushes an SSE event to the browser.
    If `collect` is a list, every source from tool_end events is appended to it
    so the final `done` event can report the full source list."""
    if collect is not None:
        _raw_emit = emit

        def emit(evt):
            for s in evt.get("sources") or []:
                if s.get("url") and s not in collect:
                    collect.append(s)
            _raw_emit(evt)

    if name == "web_search":
        q = (args.get("query") or "").strip()
        n = int(args.get("num_results") or 6)
        n = max(1, min(n, 10))
        emit({"type": "tool_start", "name": name, "args": {"query": q}})
        results = search_web(q, n)
        if settings.get("learn_pages"):
            for r in results:
                if r.get("snippet"):
                    save_doc(r["url"], r["title"], r["snippet"], kind="search")
        sources = [{"title": r["title"], "url": r["url"]} for r in results]
        emit({"type": "tool_end", "name": name,
              "summary": f"{len(results)} results for “{q}”",
              "sources": sources})
        if not results:
            return "No results found. The search engines may be rate limiting; try a different query."
        lines = [f"Search results for: {q}", ""]
        for i, r in enumerate(results, 1):
            lines.append(f"{i}. {r['title']}")
            lines.append(f"   URL: {r['url']}")
            if r.get("snippet"):
                lines.append(f"   {r['snippet']}")
        return "\n".join(lines)

    if name == "fetch_url":
        url = (args.get("url") or "").strip()
        limit = int(args.get("max_chars") or 8000)
        limit = max(1000, min(limit, 20000))
        emit({"type": "tool_start", "name": name, "args": {"url": url}})
        try:
            page = fetch_page(url)
        except Exception as e:
            emit({"type": "tool_end", "name": name, "summary": f"failed: {e}",
                  "sources": []})
            return f"Failed to fetch {url}: {e}"
        if settings.get("learn_pages"):
            save_doc(page["url"], page["title"], page["text"], kind="page")
        emit({"type": "tool_end", "name": name,
              "summary": f"read “{page['title']}” ({page['chars']} chars)",
              "sources": [{"title": page["title"], "url": page["url"]}]})
        return (f"Content of {page['url']}\nTitle: {page['title']}\n\n"
                + clip(page["text"], limit))

    if name == "recall_knowledge":
        q = (args.get("query") or "").strip()
        emit({"type": "tool_start", "name": name, "args": {"query": q}})
        hits = knowledge_search(q, 5)
        emit({"type": "tool_end", "name": name,
              "summary": f"{len(hits)} saved notes",
              "sources": [{"title": h["title"], "url": h["url"]} for h in hits]})
        if not hits:
            return "Nothing in the library matched. You may need to search the web."
        out = ["Saved library matches:", ""]
        for i, h in enumerate(hits, 1):
            out.append(f"{i}. {h['title']} — {h['url']}")
            out.append(f"   {h['snip']}")
        return "\n".join(out)

    return f"Unknown tool: {name}"


# --------------------------------------------------------------------------
# prompt building
# --------------------------------------------------------------------------

SYSTEM_TEMPLATE = """You are a helpful, sharp assistant running locally on the user's machine ({model}).
Current date and time: {now}.

You have live internet access through tools:
- `web_search` — search the web (current events, versions, prices, docs, anything you are unsure about).
- `fetch_url` — read a specific page in depth. Pages you read are saved to the user's library.
- `recall_knowledge` — search the user's personal library of previously read pages.

Rules:
1. If the answer depends on current/recent facts, prices, software versions, or specific sources, call `web_search` first. Do not answer from memory when accuracy matters.
2. When snippets are not enough, call `fetch_url` on the best 1-3 links.
3. Cite sources as markdown links: [title](url). Never invent URLs.
4. Be concise and direct. Use markdown. Do not narrate your tool use beyond a short line.
5. If tools fail or return nothing useful, say so plainly instead of guessing.
6. The user's language: reply in the language they write in.
7. Ground every specific fact (dates, version numbers, prices, statistics, names) in the tool output you received. Never fill gaps with remembered or invented details - if the tool results do not state it, say the source did not show it. A short, sourced answer beats a detailed guess.
8. Do not list items (release histories, changelogs, tables) unless every entry appears in the tool output. Do not extrapolate a pattern such as "every release is ~2 months apart".
"""


def build_system_messages(settings: dict, history: list, user_query: str,
                          forced_results=None, plan=None):
    model = (llama_models() or ["local model"])[0]
    sysmsg = SYSTEM_TEMPLATE.format(model=model, now=now_iso())

    extra = []
    plan_prompt = (plan or {}).get("prompt") or ""
    if plan_prompt:
        extra.append(plan_prompt)
    if forced_results:
        lines = ["Live web results for the user's latest message "
                 "(fetched automatically just now). Base your answer on these "
                 "and cite them as markdown links [title](url). Every answer "
                 "must contain at least one such link to the result it relies "
                 "on - no bare statement of facts without a source link:", ""]
        for i, r in enumerate(forced_results, 1):
            lines.append(f"{i}. {r['title']}")
            lines.append(f"   URL: {r['url']}")
            if r.get("snippet"):
                lines.append(f"   {r['snippet']}")
        extra.append("\n".join(lines))

    hits = knowledge_search(user_query, 3)
    if hits:
        lines = ["Relevant notes from the user's saved library:", ""]
        for h in hits:
            lines.append(f"- {h['title']} ({h['url']}): {h['snip']}")
        extra.append("\n".join(lines))

    if not forced_results and not hits:
        extra.append("No tool has been called yet this turn. If you answer from "
                     "your own knowledge, answer plainly and do NOT add markdown "
                     "links, URLs or citations - you have no source to cite.")

    msgs = [{"role": "system", "content": sysmsg}]
    for e in extra:
        msgs.append({"role": "system", "content": e})
    return msgs


def trim_history(history: list, budget: int) -> list:
    """Keep the newest messages that fit in ~budget chars, without orphaning
    tool results from their tool_calls."""
    out = []
    total = 0
    for m in reversed(history):
        size = len(m.get("content") or "")
        for tc in m.get("tool_calls") or []:
            size += len(json.dumps(tc))
        if out and total + size > budget:
            break
        out.append(m)
        total += size
    out.reverse()
    # drop leading tool/assistant-with-tool_calls orphans
    while out and out[0].get("role") == "tool":
        out.pop(0)
    if out and out[0].get("role") == "assistant" and out[0].get("tool_calls"):
        out.pop(0)
    return out


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------


def json_response(handler, obj, status=200):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def read_json(handler):
    n = int(handler.headers.get("Content-Length") or 0)
    if not n:
        return {}
    return json.loads(handler.rfile.read(n).decode("utf-8"))


def drain_body(handler, n: int) -> None:
    """Throw away a body we refused, so the client can read our error reply.

    Without this the socket closes mid-upload and the browser reports a network
    failure instead of "file too large".  Chunked, so a huge upload still can't
    cost us RAM.  Bounded by DRAIN_MAX_BYTES because we don't owe a stranger an
    unlimited read.
    """
    left = min(n, DRAIN_MAX_BYTES)
    try:
        while left > 0:
            chunk = handler.rfile.read(min(65536, left))
            if not chunk:
                break
            left -= len(chunk)
    except Exception:
        pass


def read_raw(handler) -> bytes:
    """Read a binary request body, capped so a stray upload can't eat RAM."""
    n = int(handler.headers.get("Content-Length") or 0)
    if n <= 0:
        return b""
    if n > MAX_UPLOAD_BYTES + 1024:
        drain_body(handler, n)
        raise ValueError(f"body too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)")
    return handler.rfile.read(n)


def is_local_request(handler) -> bool:
    """Only allow process control from a local browser tab on this host."""
    try:
        peer = handler.client_address[0]
    except Exception:
        return False
    if peer not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        return False
    allowed = {"127.0.0.1", "localhost", "::1", HOST}
    host = (handler.headers.get("Host") or "").strip()
    try:
        name = urllib.parse.urlsplit(f"//{host}").hostname or ""
    except Exception:
        return False
    return not name or name in allowed


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "qwen-webchat/1.0"

    def log_message(self, fmt, *args):
        pass

    # ---------------- static ----------------
    def serve_static(self, path: str):
        if path in ("/", ""):
            path = "/index.html"
        if path.startswith("/static/"):
            path = path[len("/static"):]
        rel = path.lstrip("/")
        target = (STATIC / rel).resolve()
        if not str(target).startswith(str(STATIC.resolve())) or not target.is_file():
            self.send_error(404, "not found")
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".json": "application/json",
            ".png": "image/png",
        }.get(target.suffix, "application/octet-stream")
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # ---------------- routing ----------------
    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(p.query)
        try:
            if p.path == "/api/health":
                return json_response(self, {
                    "llama": llama_health(),
                    "models": llama_models(),
                    "knowledge": knowledge_count(),
                    "llama_url": LLAMA_URL,
                    "model": model_status(),
                })
            if p.path == "/api/settings":
                return json_response(self, public_settings(load_settings()))
            if p.path == "/api/model/status":
                return json_response(self, model_status())
            if p.path == "/api/stats":
                return json_response(self, storage_stats())
            if p.path == "/api/conversations":
                return json_response(self, {"items": conv_list()})
            if p.path.startswith("/api/conversations/"):
                c = conv_get(p.path.rsplit("/", 1)[-1])
                if not c:
                    return json_response(self, {"error": "not found"}, 404)
                return json_response(self, c)
            if p.path == "/api/knowledge":
                q = (qs.get("q") or [""])[0]
                items = knowledge_list(q)
                total = knowledge_count(q)
                return json_response(self, {"items": items, "total": total,
                                            "limit": LIBRARY_LIST_LIMIT,
                                            "truncated": len(items) < total})
            if p.path.startswith("/api/doc/"):
                doc_id = int(p.path.rsplit("/", 1)[-1])
                with db() as conn:
                    r = conn.execute("SELECT id,url,title,text,kind,ts FROM docs WHERE id=?",
                                     (doc_id,)).fetchone()
                if not r:
                    return json_response(self, {"error": "not found"}, 404)
                return json_response(self, dict(r))
            if p.path == "/api/search":
                q = (qs.get("q") or [""])[0]
                try:
                    n = max(1, min(20, int((qs.get("n") or ["8"])[0])))
                except ValueError:
                    n = 8
                diag: list = [] if "1" in (qs.get("diag") or [""]) else None
                t0 = time.time()
                results = search_web(q, n, diag)
                out = {"query": q, "count": len(results), "results": results,
                       "ms": int((time.time() - t0) * 1000)}
                if diag is not None:
                    out["diag"] = diag
                return json_response(self, out)
            return self.serve_static(p.path)
        except BrokenPipeError:
            pass
        except Exception as e:
            log("GET error", p.path, e)
            try:
                json_response(self, {"error": str(e)}, 500)
            except Exception:
                pass

    def do_DELETE(self):
        p = urllib.parse.urlparse(self.path)
        try:
            if p.path.startswith("/api/conversations/"):
                conv_delete(p.path.rsplit("/", 1)[-1])
                return json_response(self, {"ok": True})
            if p.path.startswith("/api/doc/"):
                knowledge_delete(int(p.path.rsplit("/", 1)[-1]))
                return json_response(self, {"ok": True})
            return json_response(self, {"error": "not found"}, 404)
        except Exception as e:
            return json_response(self, {"error": str(e)}, 500)

    def do_POST(self):
        p = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(p.query)
        try:
            if p.path == "/api/chat":
                return self.handle_chat()
            if p.path in ("/api/model/start", "/api/model/stop"):
                if not is_local_request(self):
                    return json_response(self, {"error": "local access only"}, 403)
                result = model_start() if p.path.endswith("/start") else model_stop()
                return json_response(self, result, 200 if result.get("ok") else 500)
            if p.path == "/api/settings":
                s = load_settings()
                body = read_json(self)
                for k in DEFAULT_SETTINGS:
                    if k in body:
                        # blank secret = "leave the stored one alone"
                        if k in SECRET_SETTINGS and not str(body.get(k) or "").strip():
                            # explicit null clears a stored key; "" keeps it
                            if body.get(k) is None:
                                s[k] = ""
                            continue
                        s[k] = coerce_setting(k, body[k])
                s = normalize_settings(s)
                save_settings(s)
                return json_response(self, public_settings(s))
            if p.path == "/api/search":
                body = read_json(self)
                q = (body.get("query") or "").strip()
                if not q:
                    return json_response(self, {"error": "empty query"}, 400)
                try:
                    n = max(1, min(20, int(body.get("count") or 8)))
                except (TypeError, ValueError):
                    n = 8
                diag: list = [] if body.get("diag") else None
                t0 = time.time()
                results = search_web(q, n, diag)
                out = {"query": q, "count": len(results), "results": results,
                       "ms": int((time.time() - t0) * 1000)}
                if diag is not None:
                    out["diag"] = diag
                return json_response(self, out)
            if p.path == "/api/learn":
                body = read_json(self)
                url = (body.get("url") or "").strip()
                if not url:
                    return json_response(self, {"error": "url required"}, 400)
                page = fetch_page(url)
                save_doc(page["url"], page["title"], page["text"], kind="page")
                return json_response(self, {"ok": True, "title": page["title"],
                                            "url": page["url"], "chars": page["chars"]})
            if p.path == "/api/library/clear":
                if not is_local_request(self):
                    return json_response(self, {"error": "local access only"}, 403)
                removed = knowledge_clear()
                log("library cleared:", removed, "docs")
                return json_response(self, {"ok": True, "removed": removed,
                                            "remaining": knowledge_count()})
            if p.path == "/api/library/upload":
                if not is_local_request(self):
                    return json_response(self, {"error": "local access only"}, 403)
                try:
                    raw = read_raw(self)
                except ValueError as e:
                    self.close_connection = True  # stream is short; don't reuse it
                    return json_response(self, {"error": str(e)}, 413)
                name = (qs.get("name") or [""])[0]
                ctype = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    try:
                        body = json.loads(raw.decode("utf-8")) if raw else {}
                        name = body.get("name") or name
                        raw = base64.b64decode(body.get("data") or "")
                    except (ValueError, binascii.Error) as e:
                        return json_response(self, {"error": f"bad upload body: {e}"}, 400)
                try:
                    doc = extract_attachment(name, raw)
                except ValueError as e:
                    return json_response(self, {"error": str(e)}, 400)
                url = "upload://" + doc["name"]
                doc_id = save_doc(url, doc["name"], doc["text"],
                                  kind=doc["ext"].lstrip("."))
                return json_response(self, {
                    "ok": True, "id": doc_id, "name": doc["name"],
                    "kind": doc["ext"].lstrip("."),
                    "chars": doc["chars"], "bytes": doc["bytes"],
                    "preview": doc["text"][:600],
                    "knowledge": knowledge_count()})
            if p.path == "/api/conversations":
                body = read_json(self)
                cid = body.get("id") or str(int(time.time() * 1000))
                conv_save(cid, body.get("title") or "New chat",
                          body.get("messages") or [])
                return json_response(self, {"id": cid})
            return json_response(self, {"error": "not found"}, 404)
        except BrokenPipeError:
            pass
        except Exception as e:
            log("POST error", p.path, e, traceback.format_exc(limit=2))
            try:
                json_response(self, {"error": str(e)}, 500)
            except Exception:
                pass

    # ---------------- chat ----------------
    def sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def sse(self, obj):
        try:
            self.wfile.write(b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            raise StreamAborted()

    def handle_chat(self):
        body = read_json(self)
        history = body.get("messages") or []
        settings = load_settings()
        for k in ("temperature", "top_p", "top_k", "max_tokens",
                  "effort",
                  "auto_search", "smart_search", "learn_pages",
                  "max_tool_calls", "context_chars"):
            if k in body:
                settings[k] = body[k]

        effort = str(settings.get("effort") or "off").strip().lower()
        if effort not in EFFORT_LEVELS:
            effort = "off"

        if not history:
            return json_response(self, {"error": "messages required"}, 400)

        self.sse_start()
        trace = []
        sources = []

        try:
            last_user = ""
            for m in reversed(history):
                if m.get("role") == "user":
                    last_user = m.get("content") or ""
                    break

            forced = None
            plan = build_plan(last_user) if last_user else None
            want_search = bool(settings.get("auto_search")) or (
                bool(settings.get("smart_search", True)) and (
                    needs_web_search(last_user)
                    or bool((plan or {}).get("needs_web"))
                )
            )
            if plan and plan.get("task") != "chat":
                shown = public_plan(plan)
                if want_search and shown.get("queries"):
                    # show what will actually run, not the full wish list
                    shown["queries"] = shown["queries"][:PLAN_CHAT_QUERIES]
                self.sse({"type": "plan", "plan": shown})

            if want_search and last_user:
                # the plan's own search strings beat the raw sentence, so use them
                # first and keep the sentence only as a fallback
                queries = []
                for q in (plan or {}).get("queries") or []:
                    q = (q or "").strip()
                    if q and q.lower() not in {x.lower() for x in queries}:
                        queries.append(q)
                if not queries:
                    queries = [last_user]
                queries = queries[:PLAN_CHAT_QUERIES]  # keyless engines dislike bursts

                forced = []
                seen_urls = set()
                for qi, query in enumerate(queries):
                    if qi:
                        self.sse({"type": "status",
                                  "text": f"searching for “{query}”"})
                        time.sleep(2.5)
                    else:
                        self.sse({"type": "status", "text": "searching the web"})
                    try:
                        got = search_web(query, 6)
                    except Exception as e:
                        log("auto search failed:", e)
                        got = []
                    fresh_hits = []
                    for r in got:
                        key = _norm_url(r.get("url"))
                        if not key or key in seen_urls:
                            continue
                        seen_urls.add(key)
                        fresh_hits.append(r)
                    if settings.get("learn_pages"):
                        for r in fresh_hits:
                            if r.get("snippet"):
                                save_doc(r["url"], r["title"], r["snippet"],
                                         kind="search")
                    sources.extend({"title": r["title"], "url": r["url"]}
                                   for r in fresh_hits)
                    self.sse({"type": "tool_end", "name": "web_search",
                              "summary": f"{len(fresh_hits)} results for “{query}”",
                              "sources": sources})
                    trace.append({"name": "web_search", "args": {"query": query},
                                  "summary": (f"{len(fresh_hits)} auto results"
                                              + ("" if settings.get("auto_search")
                                                 else " (smart)"))})
                    forced.extend(fresh_hits)
                forced = forced[:10] or None
                if plan:
                    # tell the model what was really searched, not what was planned
                    plan["searched"] = list(queries)
                    plan["prompt"] = render_plan_prompt(plan)

            convo = build_system_messages(settings, history, last_user, forced,
                                          plan=plan)
            convo += trim_history(history, int(settings.get("context_chars") or 60000))

            max_rounds = int(settings.get("max_tool_calls") or 6)
            total_usage = {"prompt_tokens": 0, "completion_tokens": 0}
            started = time.time()
            final_text = ""
            nudge = ("Tool budget is exhausted. Answer the user's request now "
                     "using the information you already gathered. Do not call "
                     "any more tools.")

            for round_i in range(max_rounds + 1):
                if round_i == max_rounds:
                    # last chance: no tools
                    tools = None
                    convo.append({"role": "user", "content": nudge})
                else:
                    tools = TOOLS_SPEC

                self.sse({"type": "status", "text": "thinking"})

                flt = ToolTagFilter(lambda t: self.sse({"type": "delta", "text": t}))

                res = stream_completion(
                    convo,
                    tools=tools,
                    temperature=float(settings["temperature"]),
                    top_p=float(settings["top_p"]),
                    top_k=int(settings["top_k"]),
                    max_tokens=int(settings["max_tokens"]),
                    on_delta=flt.feed,
                    on_reasoning=lambda t: self.sse({"type": "reasoning", "text": t}),
                    effort=effort,
                )
                flt.flush()
                u = res.get("usage") or {}
                for k in total_usage:
                    total_usage[k] += int(u.get(k) or 0)

                if res["tool_calls"]:
                    clean = strip_tool_markup(res["content"])
                    convo.append({"role": "assistant",
                                  "content": clean or "",
                                  "tool_calls": res["tool_calls"]})
                    if clean:
                        final_text += clean + "\n\n"
                    for tc in res["tool_calls"]:
                        fn = tc["function"]["name"]
                        try:
                            args = json.loads(tc["function"]["arguments"] or "{}")
                        except json.JSONDecodeError:
                            args = {}
                        try:
                            result = run_tool(fn, args, settings, self.sse, sources)
                        except StreamAborted:
                            raise
                        except Exception as e:
                            result = f"Tool {fn} failed: {e}"
                            self.sse({"type": "tool_end", "name": fn,
                                      "summary": f"failed: {e}", "sources": []})
                        trace.append({"name": fn, "args": args,
                                      "summary": (result.splitlines() or [""])[0][:200]})
                        convo.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                                      "name": fn, "content": clip(result, 16000)})
                    continue

                final_text += strip_tool_markup(res["content"])
                break

            if not final_text.strip():
                # the model may have emitted only tool markup; force a plain answer
                convo.append({"role": "user", "content": nudge})
                flt = ToolTagFilter(lambda t: self.sse({"type": "delta", "text": t}))
                res = stream_completion(
                    convo, tools=None,
                    temperature=float(settings["temperature"]),
                    top_p=float(settings["top_p"]),
                    top_k=int(settings["top_k"]),
                    max_tokens=int(settings["max_tokens"]),
                    on_delta=flt.feed,
                    on_reasoning=lambda t: self.sse({"type": "reasoning", "text": t}),
                    effort=effort,
                )
                flt.flush()
                u = res.get("usage") or {}
                for k in total_usage:
                    total_usage[k] += int(u.get(k) or 0)
                final_text = strip_tool_markup(res["content"]).strip()
            if not final_text.strip():
                final_text = "I gathered results but could not compose an answer. Please try rephrasing."

            final_text = ensure_source_links(final_text, sources)

            self.sse({"type": "done",
                      "text": final_text,
                      "trace": trace,
                      "sources": sources,
                      "plan": public_plan(plan) if plan else None,
                      "effort": effort,
                      "usage": total_usage,
                      "elapsed": round(time.time() - started, 2)})
        except StreamAborted:
            log("client disconnected mid-stream")
        except Exception as e:
            log("chat error:", e, traceback.format_exc(limit=3))
            try:
                self.sse({"type": "error", "message": str(e)})
            except StreamAborted:
                pass


def _on_sigterm(signum, frame):
    # Treat SIGTERM like Ctrl-C so the finally block (server_close +
    # wal checkpoint) still runs when the process is stopped by `kill`.
    raise KeyboardInterrupt


def main():
    init_db()
    checkpoint_wal()
    # quick startup probe so the user knows what is happening
    up = llama_health()
    log(f"llama-server at {LLAMA_URL}: {'up' if up else 'DOWN (start it with start-qwen-fast.sh)'}")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    signal.signal(signal.SIGTERM, _on_sigterm)
    log(f"listening on http://{HOST}:{PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("shutting down")
    finally:
        srv.server_close()
        checkpoint_wal()


if __name__ == "__main__":
    main()
