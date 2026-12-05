#!/usr/bin/env python3
"""Smoke test for the document library backend (features 3 & 4).

Runs a throwaway copy of app.py in a temp dir on a free port and drives its
real HTTP surface: /api/stats shape, upload of every supported format, the
legacy JSON+base64 upload, rejections (bad ext / empty / no text / oversized),
list + per-doc fetch + delete, clear-all, and the non-local 403 guard.

Using its own instance means `POST /api/library/clear` can never touch the
library of the app you have running on 8090.  Stdlib only.

    python3 tests/library_smoke.py           # run
    python3 tests/library_smoke.py -v        # also echo the server log
"""
from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERBOSE = "-v" in sys.argv[1:]
BASE = ""
# every successful upload before the delete tests:
# 8 formats + roundtrip + json/base64 + sanitised traversal name
TOTAL_DOCS = 11
FAILED: list[str] = []
TMP = ""
PROC: subprocess.Popen | None = None


# ------------------------------------------------------------------ helpers
def check(name: str, ok: bool, detail: str = "") -> bool:
    mark = "PASS" if ok else "FAIL"
    line = f"[{mark}] {name}"
    if detail and not ok:
        line += f"  ({detail})"
    print(line, flush=True)
    if not ok:
        FAILED.append(name)
    return bool(ok)


def req(method: str, path: str, data: bytes | None = None,
        ctype: str | None = None):
    """Return (status, parsed json or decoded text)."""
    r = urllib.request.Request(BASE + path, data=data, method=method)
    if ctype:
        r.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            body, status = resp.read(), resp.status
    except urllib.error.HTTPError as e:
        body, status = e.read(), e.code
    try:
        return status, json.loads(body.decode("utf-8"))
    except Exception:
        return status, body.decode("utf-8", "replace")


def upload(name: str, raw: bytes, ctype: str = "application/octet-stream"):
    return req("POST", "/api/library/upload?name=" + urllib.parse.quote(name), raw, ctype)


def port_free() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def doc_count() -> int:
    _, stats = req("GET", "/api/stats")
    return ((stats or {}).get("docs") or {}).get("count", -1)


def knowledge_items() -> list:
    _, body = req("GET", "/api/knowledge")
    return (body or {}).get("items") or [] if isinstance(body, dict) else []


def make_docx(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/'
                   'package/2006/content-types"><Default Extension="xml" '
                   'ContentType="application/xml"/></Types>')
        z.writestr("word/document.xml",
                   '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats'
                   f'.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>{text}'
                   '</w:t></w:r></w:p></w:body></w:document>')
    return buf.getvalue()


def make_pptx(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    paras = "".join(f"<a:p><a:r><a:t>{ln}</a:t></a:r></a:p>" for ln in lines)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("ppt/slides/slide1.xml",
                   '<?xml version="1.0"?><p:sld xmlns:p="http://schemas.openxmlformats.org/'
                   'presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/'
                   f'drawingml/2006/main"><p:cSld><p:spTree>{paras}</p:spTree></p:cSld></p:sld>')
    return buf.getvalue()


def make_pdf(lines: list[str]) -> bytes:
    """Minimal valid PDF with an uncompressed text content stream."""
    def esc(s: str) -> str:
        return s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")

    ops = ["BT", "/F1 12 Tf", "14 TL", "72 720 Td"]
    for ln in lines:
        ops += [f"({esc(ln)}) Tj", "T*"]
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode() + b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


def raw_post(path: str, body: bytes, host: str) -> int:
    """Real HTTP over a socket so the Host header is whatever we say."""
    head = (f"POST {path} HTTP/1.1\r\nHost: {host}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n").encode()
    with socket.create_connection(("127.0.0.1", int(BASE.rsplit(":", 1)[1])), timeout=10) as s:
        s.sendall(head + body)
        chunks = []
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
    status_line = b"".join(chunks).split(b"\r\n", 1)[0].decode("latin-1")
    return int(status_line.split()[1])


# -------------------------------------------------------------------- setup
def start_server() -> None:
    global BASE, TMP, PROC
    TMP = tempfile.mkdtemp(prefix="libsmoke-")
    shutil.copy(os.path.join(ROOT, "app.py"), os.path.join(TMP, "app.py"))
    os.makedirs(os.path.join(TMP, "data"), exist_ok=True)
    port = port_free()
    BASE = f"http://127.0.0.1:{port}"
    env = dict(os.environ, PORT=str(port), HOST="127.0.0.1",
               LLAMA_URL="http://127.0.0.1:1")  # keep the startup probe offline
    log_path = os.path.join(TMP, "server.log")
    log = open(log_path, "wb")
    PROC = subprocess.Popen([sys.executable, "-u", "app.py"], cwd=TMP, env=env,
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    deadline = time.time() + 20
    while time.time() < deadline:
        if PROC.poll() is not None:
            break
        try:
            with urllib.request.urlopen(BASE + "/api/stats", timeout=2) as r:
                if r.status == 200:
                    print(f"isolated app.py on {BASE} (temp dir {TMP})\n")
                    return
        except Exception:
            time.sleep(0.2)
    tail = open(log_path, "rb").read()[-1500:].decode("utf-8", "replace")
    print(tail)
    raise SystemExit("server did not start")


def stop_server() -> None:
    if PROC and PROC.poll() is None:
        PROC.terminate()
        try:
            PROC.wait(timeout=5)
        except subprocess.TimeoutExpired:
            PROC.kill()
            PROC.wait(timeout=5)
    if VERBOSE and TMP:
        log = os.path.join(TMP, "server.log")
        if os.path.exists(log):
            print("\n-- server log --")
            print(open(log, "rb").read().decode("utf-8", "replace")[-4000:])
    if TMP and os.path.isdir(TMP):
        shutil.rmtree(TMP, ignore_errors=True)


# -------------------------------------------------------------------- tests
def test_stats_shape() -> None:
    print("-- /api/stats shape")
    status, stats = req("GET", "/api/stats")
    check("stats 200", status == 200, str(status))
    d = (stats or {}).get("docs") or {}
    check("stats.docs.count int", isinstance(d.get("count"), int), repr(d.get("count")))
    check("stats.docs.chars int", isinstance(d.get("chars"), int), repr(d.get("chars")))
    check("stats.docs.bytes int", isinstance(d.get("bytes"), int), repr(d.get("bytes")))
    check("stats.docs.kinds list", isinstance(d.get("kinds"), list), repr(d.get("kinds")))
    check("stats.conversations present",
          isinstance((stats or {}).get("conversations"), dict),
          str(list((stats or {}).keys())))
    check("stats.total_bytes int", isinstance((stats or {}).get("total_bytes"), int))
    check("fresh db has 0 docs", d.get("count") == 0, str(d.get("count")))
    check("fresh db kinds empty", d.get("kinds") == [], repr(d.get("kinds")))


def test_uploads() -> None:
    print("\n-- upload every supported format")
    cases = {
        "note.txt": b"plain text note about llamas\nsecond line\n",
        "table.csv": b"name,qty\nllama,3\nalpaca,7\n",
        "data.json": json.dumps({"a": 1, "b": "two"}).encode(),
        "readme.md": b"# Title\n\nSome *markdown* body.\n",
        "page.html": (b"<html><head><title>Doc</title></head>"
                      b"<body><p>hello html</p></body></html>"),
        "letter.docx": make_docx("docx body sample"),
        "report.pdf": make_pdf(["PDF sample line one", "and line two"]),
        "deck.pptx": make_pptx(["slide one bullet", "slide one second"]),
    }
    for name, raw in cases.items():
        status, body = upload(name, raw)
        ok = status == 200 and isinstance(body, dict) and body.get("ok") is True
        check(f"upload {name}", ok, f"{status} {body}")
        if not ok:
            continue
        check(f"  {name} reports name", body.get("name") == name, repr(body.get("name")))
        check(f"  {name} reports kind", body.get("kind") == name.rsplit(".", 1)[-1],
              repr(body.get("kind")))
        check(f"  {name} extracted text", body.get("chars", 0) > 0, repr(body.get("chars")))
        check(f"  {name} bytes echoed", body.get("bytes") == len(raw), repr(body.get("bytes")))
        check(f"  {name} preview non-empty", bool((body.get("preview") or "").strip()))

    # content actually survives round-trip for one text file
    status, body = upload("roundtrip.txt", b"round trip marker 8675309")
    check("roundtrip upload ok", status == 200, f"{status} {body}")
    items = knowledge_items()
    hit = next((i for i in items if i.get("title") == "roundtrip.txt"), None)
    check("roundtrip listed", hit is not None, str([i.get("title") for i in items]))
    if hit:
        status, doc = req("GET", f"/api/doc/{hit['id']}")
        check("roundtrip doc 200", status == 200, str(status))
        check("roundtrip text preserved", "8675309" in (doc or {}).get("text", ""),
              repr((doc or {}).get("text"))[:120])

    print("\n-- legacy json + base64 upload")
    payload = json.dumps({"name": "b64.txt",
                          "data": base64.b64encode(b"base64 body").decode()}).encode()
    status, body = req("POST", "/api/library/upload", payload, "application/json")
    check("json+base64 upload 200", status == 200 and body.get("ok"), f"{status} {body}")
    check("  name from body", (body or {}).get("name") == "b64.txt", repr((body or {}).get("name")))

    print("\n-- filename sanitising")
    status, body = upload("../../etc/passwd.txt", b"traversal attempt")
    check("traversal name accepted", status == 200, f"{status} {body}")
    check("  basename only", (body or {}).get("name") == "passwd.txt", repr((body or {}).get("name")))


def test_rejections() -> None:
    print("\n-- rejections")
    before = doc_count()
    status, body = upload("nope.exe", b"MZ binary")
    check("unsupported ext -> 400", status == 400, f"{status} {body}")
    check("  says unsupported", "unsupported" in json.dumps(body).lower(), str(body))
    status, body = upload("noext", b"whatever")
    check("missing ext -> 400", status == 400, f"{status} {body}")
    status, body = upload("empty.txt", b"")
    check("empty file -> 400", status == 400, f"{status} {body}")
    check("  says empty", "empty" in json.dumps(body).lower(), str(body))
    status, body = upload("blank.html", b"   \n\t  ")
    check("no extractable text -> 400", status == 400, f"{status} {body}")
    check("  says no text", "no text" in json.dumps(body).lower(), str(body))
    status, body = upload("broken.docx", b"not a zip at all")
    check("corrupt docx -> not 200", status != 200, f"{status} {body}")
    check("rejections left library unchanged", doc_count() == before, f"{before} -> {doc_count()}")


def test_oversized() -> None:
    print("\n-- oversized body -> 413")
    before = doc_count()
    big = b"x" * (25 * 1024 * 1024 + 4096)
    status, body = upload("huge.txt", big)
    check("oversized body -> 413", status == 413, f"{status} {body}")
    check("  says too large", "large" in json.dumps(body).lower(), str(body))
    check("oversized left library unchanged", doc_count() == before)


def test_stats_growth() -> None:
    print("\n-- stats after uploads")
    _, stats = req("GET", "/api/stats")
    d = (stats or {}).get("docs") or {}
    check(f"count == {TOTAL_DOCS} docs", d.get("count") == TOTAL_DOCS, str(d.get("count")))
    kinds = {k.get("kind"): k.get("count") for k in (d.get("kinds") or [])}
    for kind in ("txt", "csv", "json", "md", "html", "docx", "pdf", "pptx"):
        check(f"kinds has {kind}", kinds.get(kind, 0) >= 1, str(kinds))
    check("chars summed", d.get("chars", 0) > 100, str(d.get("chars")))
    check("bytes summed", d.get("bytes", 0) > 100, str(d.get("bytes")))
    total = sum(k.get("chars", 0) for k in d.get("kinds") or [])
    check("kinds chars sum to docs.chars", total == d.get("chars"), f"{total} vs {d.get('chars')}")


def test_list_and_delete() -> None:
    print("\n-- list, fetch, delete")
    items = knowledge_items()
    check("list has all docs", len(items) == TOTAL_DOCS, str(len(items)))
    check("list newest first", items and items[0].get("ts", 0) >= items[-1].get("ts", 0))
    check("list rows carry chars", all(isinstance(i.get("chars"), int) for i in items))
    check("list rows omit text", all("text" not in i for i in items), "text leaked into list")

    status, body = req("GET", "/api/knowledge?q=roundtrip")
    hit = ((body or {}).get("items") or []) if isinstance(body, dict) else []
    check("search filter narrows", len(hit) == 1 and hit[0].get("title") == "roundtrip.txt",
          str([h.get("title") for h in hit]))

    target = next((i for i in items if i.get("title") == "note.txt"), items[0])
    tid = target["id"]
    status, doc = req("GET", f"/api/doc/{tid}")
    check("get doc 200", status == 200, str(status))
    check("  doc has text", bool((doc or {}).get("text")), str(doc)[:120])
    check("  doc id matches", (doc or {}).get("id") == tid)

    status, body = req("DELETE", f"/api/doc/{tid}")
    check("delete doc 200", status == 200 and (body or {}).get("ok") is True, f"{status} {body}")
    check("doc gone from list", all(i["id"] != tid for i in knowledge_items()))
    check("count dropped by one", doc_count() == TOTAL_DOCS - 1, str(doc_count()))
    status, body = req("GET", f"/api/doc/{tid}")
    check("get deleted doc -> 404", status == 404, f"{status} {body}")
    status, body = req("DELETE", f"/api/doc/{tid}")
    check("re-delete stays 200 ok", status == 200 and (body or {}).get("ok") is True,
          f"{status} {body}")
    check("re-delete did not change count", doc_count() == TOTAL_DOCS - 1, str(doc_count()))


def test_clear() -> None:
    print("\n-- clear library")
    status, body = req("POST", "/api/library/clear", b"{}", "application/json")
    check("clear 200", status == 200 and (body or {}).get("ok") is True, f"{status} {body}")
    check(f"removed is {TOTAL_DOCS - 1}",
          (body or {}).get("removed") == TOTAL_DOCS - 1, str((body or {}).get("removed")))
    check("remaining is 0", (body or {}).get("remaining") == 0, str((body or {}).get("remaining")))
    check("count 0 after clear", doc_count() == 0, str(doc_count()))
    check("list empty after clear", knowledge_items() == [], str(knowledge_items()))
    _, stats = req("GET", "/api/stats")
    d = (stats or {}).get("docs") or {}
    check("stats chars reset", d.get("chars") == 0, str(d.get("chars")))
    check("stats kinds reset", d.get("kinds") == [], str(d.get("kinds")))
    status, body = req("POST", "/api/library/clear", b"{}", "application/json")
    check("clear when empty ok", status == 200 and (body or {}).get("removed") == 0,
          f"{status} {body}")


def test_local_guard() -> None:
    print("\n-- local-only guard (foreign Host header)")
    check("upload foreign Host -> 403",
          raw_post("/api/library/upload?name=x.txt", b"hello", "evil.example.com") == 403)
    check("clear foreign Host -> 403",
          raw_post("/api/library/clear", b"{}", "evil.example.com") == 403)
    check("model start foreign Host -> 403",
          raw_post("/api/model/start", b"{}", "evil.example.com") == 403)
    check("clear with real Host -> 200",
          raw_post("/api/library/clear", b"{}", f"127.0.0.1:{BASE.rsplit(':', 1)[1]}") == 200)
    check("library still empty", doc_count() == 0, str(doc_count()))


def test_static_served() -> None:
    print("\n-- static assets")
    try:
        with urllib.request.urlopen(BASE + "/", timeout=10) as r:
            html = r.read().decode("utf-8", "replace")
        code = r.status
    except urllib.error.HTTPError as e:
        html, code = e.read().decode("utf-8", "replace"), e.code
    # the isolated copy has no static/ dir, so either 200 or 404 is fine;
    # what matters is the server answers and the API is unaffected
    check("root responds", code in (200, 404), str(code))
    if code == 200:
        check("root looks like the app", "<html" in html.lower(), html[:80])


def main() -> int:
    start_server()
    try:
        test_stats_shape()
        test_uploads()
        test_rejections()
        test_oversized()
        test_stats_growth()
        test_list_and_delete()
        test_clear()
        test_local_guard()
        test_static_served()
    finally:
        stop_server()
    print()
    if FAILED:
        print(f"{len(FAILED)} FAILED:")
        for name in FAILED:
            print("  -", name)
        return 1
    print("all library backend checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
