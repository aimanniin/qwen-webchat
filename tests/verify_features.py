#!/usr/bin/env python3
"""Acceptance check for usage/stats/clear/attachment features against the live app.

Non-destructive: uploads its own docs (then deletes them) and never clears the
library -- the clear endpoint is probed only through the Host guard (403 path).
"""
import io
import json
import os
import sqlite3
import sys
import urllib.request
import zipfile

BASE = "http://127.0.0.1:8090"
DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "library.db")
ok = fail = 0
ids = []
docs = None


def check(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  PASS {name} {extra}")
    else:
        fail += 1
        print(f"  FAIL {name} {extra}")


def req(path, method="GET", data=None, headers=None):
    h = {"Host": "127.0.0.1:8090"}
    h.update(headers or {})
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body}


def make_docx(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("word/document.xml",
                   '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   "<w:body><w:p><w:r><w:t>" + text + "</w:t></w:r></w:p></w:body></w:document>")
    return buf.getvalue()


def make_pptx(text):
    buf = io.BytesIO()
    ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("ppt/slides/slide1.xml",
                   f'<?xml version="1.0"?><p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="{ns}">'
                   "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r>"
                   f"<a:t>{text}</a:t>"
                   "</a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>")
    return buf.getvalue()


def make_pdf(text):
    body = f"BT /F1 24 Tf 72 700 Td ({text}) Tj ET".encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(body)).encode() + b" >>\nstream\n" + body + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offs:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def ingest(name, payload, marker):
    st, js = req("/api/library/upload?name=" + urllib.request.quote(name), "POST", payload,
                 {"Content-Type": "application/octet-stream"})
    check(f"upload {name} -> 200", st == 200, f"status={st}")
    check(f"{name} text extracted", js.get("chars", 0) > 0 and marker in js.get("preview", ""),
          f"chars={js.get('chars')} err={js.get('error')}")
    if js.get("id"):
        ids.append(js["id"])
    st2, kl = req("/api/knowledge?q=" + urllib.request.quote(name))
    for it in kl.get("items", []):
        if name in (it.get("title") or "") or name in (it.get("url") or ""):
            ids.append(it["id"])
    return js


try:
    print("== /api/stats matches sqlite ==")
    st, s = req("/api/stats")
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    docs, chars = con.execute("select count(*), coalesce(sum(length(text)),0) from docs").fetchone()
    con.close()
    check("stats 200", st == 200, f"{st}")
    sd = s.get("docs") or {}
    check("docs count matches sqlite", sd.get("count") == docs, f"api={sd.get('count')} db={docs}")
    check("chars matches sqlite", sd.get("chars") == chars, f"api={sd.get('chars')} db={chars}")
    check("db_bytes > 0", (s.get("db_bytes") or 0) > 0, f"{s.get('db_bytes')}")
    check("total_bytes >= db_bytes", (s.get("total_bytes") or 0) >= (s.get("db_bytes") or 0))

    print("== attachment extraction end to end ==")
    before = docs
    ingest("verify-attach.docx", make_docx("ALPHA DOCX MARKER"), "ALPHA DOCX MARKER")
    ingest("verify-slides.pptx", make_pptx("BRAVO PPTX MARKER"), "BRAVO PPTX MARKER")
    ingest("verify-attach.pdf", make_pdf("CHARLIE PDF MARKER"), "CHARLIE PDF MARKER")
    st, s2 = req("/api/stats")
    check("library grew by 3", (s2.get("docs") or {}).get("count") == before + 3,
          f"{(s2.get('docs') or {}).get('count')}")

    st, js = req("/api/library/upload?name=verify.bin", "POST", b"\x00\x01binary", {"Content-Type": "application/octet-stream"})
    check("unsupported type -> 400", st == 400, f"{st} {js.get('error')}")

    print("== malformed upload bodies rejected ==")
    st, js = req("/api/library/upload", "POST", b'{"name":"x.txt","data":"!!!not-base64!!!"}',
                 {"Content-Type": "application/json"})
    check("bad base64 -> 400", st == 400, f"{st} {js.get('error')}")
    st, js = req("/api/library/upload", "POST", b"{oops", {"Content-Type": "application/json"})
    check("bad json -> 400", st == 400, f"{st} {js.get('error')}")
    st, js = req("/api/library/upload?name=verify-big.txt", "POST", b"x" * (26 * 1024 * 1024),
                 {"Content-Type": "application/octet-stream"})
    check("oversize body -> 413", st == 413, f"{st} {js.get('error')}")
    st, sm = req("/api/stats")
    check("library unchanged by rejects", (sm.get("docs") or {}).get("count") == before + 3,
          f"{(sm.get('docs') or {}).get('count')}")

    print("== clear endpoint guard (no deletion) ==")
    st, js = req("/api/library/clear", "POST", b"{}", {"Host": "evil.example", "Content-Type": "application/json"})
    check("foreign Host -> 403", st == 403, f"{st}")
    st, s3 = req("/api/stats")
    check("library untouched after 403", (s3.get("docs") or {}).get("count") == before + 3,
          f"{(s3.get('docs') or {}).get('count')}")
finally:
    print("== cleanup uploads ==")
    for i in sorted(set(ids)):
        st, _ = req(f"/api/doc/{i}", "DELETE")
        print(f"  delete doc {i} -> {st}")
    try:
        st, s4 = req("/api/stats")
        now = (s4.get("docs") or {}).get("count")
        print(f"  docs now {now} (baseline {docs})")
        check("count back to baseline", now == docs, f"{now}")
    except Exception as e:
        print(f"  cleanup stats probe failed: {e}")

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
