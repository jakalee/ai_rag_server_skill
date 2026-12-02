"""Slice 3: parsers, chunker, embeddings, provenance verification."""
import io
import json
import zipfile

import pytest

from local_rag_hub import parsers
from local_rag_hub.chunker import chunk_sections
from local_rag_hub.embeddings import HashEmbedding, cosine, from_bytes, get_embedding, to_bytes
from local_rag_hub.errors import CapabilityError, UnsupportedFormat
from local_rag_hub.verification import evaluate


# ------------------------------------------------------------------ fixture builders
def make_zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"


def docx_bytes(paragraphs):
    body = "".join('<w:p><w:r><w:t>%s</w:t></w:r></w:p>' % p if not p.startswith("#") else
                   '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>%s</w:t></w:r></w:p>' % p[1:]
                   for p in paragraphs)
    xml = '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="%s"><w:body>%s</w:body></w:document>' % (W, body)
    return make_zip({"word/document.xml": xml, "[Content_Types].xml": "<Types/>"})


def pptx_bytes(slides):
    files = {"[Content_Types].xml": "<Types/>"}
    for i, text in enumerate(slides, 1):
        files["ppt/slides/slide%d.xml" % i] = ('<p:sld xmlns:p="p" xmlns:a="%s"><a:p><a:r><a:t>%s</a:t></a:r></a:p></p:sld>'
                                                % (A, text))
    return make_zip(files)


def xlsx_bytes(rows):
    shared = "".join("<si><t>%s</t></si>" % c for r in rows for c in r)
    idx, cells = 0, ""
    for ri, r in enumerate(rows, 1):
        cs = ""
        for ci, _ in enumerate(r):
            cs += '<c r="%s%d" t="s"><v>%d</v></c>' % ("ABCDEFG"[ci], ri, idx)
            idx += 1
        cells += '<row r="%d">%s</row>' % (ri, cs)
    sheet = '<worksheet xmlns="x"><sheetData>%s</sheetData></worksheet>' % cells
    wb = '<workbook xmlns="x" xmlns:r="r"><sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>'
    return make_zip({"xl/sharedStrings.xml": '<sst xmlns="x">%s</sst>' % shared, "xl/worksheets/sheet1.xml": sheet,
                     "xl/workbook.xml": wb})


def hwpx_bytes(paragraphs):
    xml = '<hs:sec xmlns:hs="hs" xmlns:hp="hp">%s</hs:sec>' % "".join(
        "<hp:p><hp:run><hp:t>%s</hp:t></hp:run></hp:p>" % p for p in paragraphs)
    return make_zip({"Contents/section0.xml": xml, "mimetype": "application/hwp+zip"})


def pdf_bytes(text):
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"]
    stream = "BT /F1 18 Tf 20 100 Td (%s) Tj ET" % text
    objs.append("<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += ("%d 0 obj\n%s\nendobj\n" % (i, o)).encode("latin-1")
    xref = len(out)
    out += ("xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)).encode()
    for off in offsets:
        out += ("%010d 00000 n \n" % off).encode()
    out += ("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)).encode()
    return out


# ------------------------------------------------------------------ parsers
def test_txt_utf8_and_cp949_fallback():
    assert parsers.parse("a.txt", "안녕하세요 세계".encode("utf-8")).text == "안녕하세요 세계"
    assert parsers.parse("b.txt", "한국어 문서".encode("cp949")).text == "한국어 문서"
    assert parsers.parse("c.txt", "﻿hello".encode("utf-8")).text == "hello"


def test_markdown_sections_and_title():
    doc = parsers.parse("n.md", b"# Title One\nintro\n\n## Part A\nalpha text\n\n## Part B\nbeta text\n")
    assert doc.title == "Title One"
    labels = [s.label for s in doc.sections]
    assert "Part A" in labels and "Part B" in labels
    assert "alpha text" in [s.text for s in doc.sections if s.label == "Part A"][0]


def test_html_strips_scripts_and_decodes():
    html = (b"<html><head><title>My Page</title><style>.x{}</style></head><body><nav>menu</nav>"
            b"<script>alert('x')</script><h1>Head</h1><p>Caf&eacute; &amp; more</p></body></html>")
    doc = parsers.parse("p.html", html)
    assert doc.title == "My Page"
    assert "alert" not in doc.text and ".x{}" not in doc.text
    assert "Café & more" in doc.text and "Head" in doc.text


def test_json_csv_xml():
    j = parsers.parse("d.json", json.dumps({"title": "T", "items": [{"name": "alpha"}, {"name": "beta"}]}).encode())
    assert "alpha" in j.text and "beta" in j.text and "name" in j.text
    c = parsers.parse("t.csv", "name,desc\nwidget,a small part\ngadget,a big part\n".encode())
    assert "name: widget" in c.text and "desc: a big part" in c.text
    x = parsers.parse("d.xml", b"<root><item id='1'>first</item><item>second</item></root>")
    assert "first" in x.text and "second" in x.text


def test_docx_pptx_xlsx_hwpx_stdlib():
    d = parsers.parse("a.docx", docx_bytes(["#Intro", "first paragraph", "second paragraph"]))
    assert "first paragraph" in d.text and d.sections[0].label == "Intro"
    p = parsers.parse("a.pptx", pptx_bytes(["slide one text", "slide two text"]))
    assert [s.label for s in p.sections] == ["slide 1", "slide 2"]
    x = parsers.parse("a.xlsx", xlsx_bytes([["name", "qty"], ["bolt", "10"]]))
    assert "bolt" in x.text and x.sections[0].label == "Data"
    h = parsers.parse("a.hwpx", hwpx_bytes(["한글 문서 첫 문단", "둘째 문단"]))
    assert "한글 문서 첫 문단" in h.text and "둘째 문단" in h.text


def test_pdf_with_pypdf():
    pytest.importorskip("pypdf")
    doc = parsers.parse("a.pdf", pdf_bytes("Hello PDF World"))
    assert "Hello PDF World" in doc.text
    assert doc.sections[0].label == "page 1"


def test_pdf_without_pypdf_reports_capability(monkeypatch):
    monkeypatch.setattr(parsers, "_have_module", lambda name: False)
    with pytest.raises(CapabilityError) as e:
        parsers.parse("a.pdf", b"%PDF-1.4")
    assert "pypdf" in str(e.value)


def test_hwp_requires_olefile(monkeypatch):
    monkeypatch.setattr(parsers, "_have_module", lambda name: False)
    with pytest.raises(CapabilityError) as e:
        parsers.parse("a.hwp", b"\xd0\xcf\x11\xe0")
    assert "olefile" in str(e.value)


def test_unknown_extension_and_corrupt_zip():
    with pytest.raises(UnsupportedFormat):
        parsers.parse("a.exe", b"MZ")
    with pytest.raises(parsers.ParseError):
        parsers.parse("a.docx", b"not a zip")


def test_capabilities_table_is_truthful(monkeypatch):
    caps = parsers.capabilities()
    for ext in ("txt", "md", "html", "json", "csv", "xml", "docx", "pptx", "xlsx", "hwpx"):
        assert caps[ext]["available"] is True
    monkeypatch.setattr(parsers, "_have_module", lambda name: False)
    caps = parsers.capabilities()
    assert caps["pdf"]["available"] is False and "pypdf" in caps["pdf"]["requires"]
    assert caps["hwp"]["available"] is False and "olefile" in caps["hwp"]["requires"]


def test_normalize_text():
    assert parsers.normalize_text("  a \t b\r\n\r\n\r\n\r\nc\x00d  ") == "a b\n\ncd"
    import unicodedata
    nfd = unicodedata.normalize("NFD", "한글")
    assert parsers.normalize_text(nfd) == unicodedata.normalize("NFC", "한글")


# ------------------------------------------------------------------ chunker
def test_chunker_respects_max_and_labels():
    sections = [parsers.Section("A", "para one. " * 60), parsers.Section("B", "short text")]
    chunks = chunk_sections(sections, max_chars=200, overlap=30)
    assert all(len(c.text) <= 200 for c in chunks)
    assert chunks[-1].page_section == "B" and chunks[-1].text == "short text"
    assert [c.ord for c in chunks] == list(range(len(chunks)))
    assert chunks[0].page_section == "A"


def test_chunker_overlap_and_determinism():
    text = " ".join("word%d" % i for i in range(300))
    a = chunk_sections([parsers.Section("", text)], max_chars=300, overlap=60)
    b = chunk_sections([parsers.Section("", text)], max_chars=300, overlap=60)
    assert [c.text for c in a] == [c.text for c in b]
    assert len(a) > 2
    tail = a[0].text.split()[-2:]
    assert all(t in a[1].text for t in tail)


def test_chunker_empty_and_long_token():
    assert chunk_sections([parsers.Section("", "   ")], 100, 10) == []
    chunks = chunk_sections([parsers.Section("", "x" * 1000)], max_chars=100, overlap=10)
    assert all(len(c.text) <= 100 for c in chunks) and len(chunks) >= 10


# ------------------------------------------------------------------ embeddings
def test_hash_embedding_deterministic_and_normalized():
    e = HashEmbedding(dim=128)
    v1, v2 = e.embed("전기 모터 설계 문서"), e.embed("전기 모터 설계 문서")
    assert v1 == v2 and len(v1) == 128
    assert abs(sum(x * x for x in v1) ** 0.5 - 1.0) < 1e-6
    assert e.embed("") == [0.0] * 128


def test_hash_embedding_similarity_ordering():
    e = HashEmbedding()
    q = e.embed("motor winding design guide")
    near = e.embed("a guide about winding design of a motor")
    far = e.embed("quarterly sales revenue spreadsheet")
    assert cosine(q, near) > cosine(q, far)
    korean_q, korean_near, korean_far = e.embed("모터 권선 설계"), e.embed("권선 설계 방법 안내"), e.embed("분기 매출 보고")
    assert cosine(korean_q, korean_near) > cosine(korean_q, korean_far)


def test_embedding_bytes_roundtrip_and_registry():
    e = get_embedding("hash")
    v = e.embed("roundtrip")
    back = from_bytes(to_bytes(v))
    assert len(back) == len(v) and max(abs(a - b) for a, b in zip(v, back)) < 1e-6
    with pytest.raises(CapabilityError):
        get_embedding("sentence-transformers", _have=lambda name: False)
    with pytest.raises(ValueError):
        get_embedding("nope")


# ------------------------------------------------------------------ verification
def meta(**kw):
    base = {"origin": "web", "location": "https://docs.example.com/a", "content_hash": "abc", "http_status": 200,
            "tls_verified": True, "publisher": "Example Docs", "modified_at": 1700000000.0, "author": "",
            "duplicate": False, "corroborating_sources": 0}
    base.update(kw)
    return base


def prov(**kw):
    base = {"trust_level": "general", "verification_policy": "basic", "allowed_publishers": [], "exclude_failed": False}
    base.update(kw)
    return base


def test_blocked_trust_is_failed_and_excluded():
    v = evaluate(prov(trust_level="blocked", verification_policy="off"), meta())
    assert v["status"] == "failed" and v["excluded"] is True


def test_off_policy_is_unverified_never_excluded():
    v = evaluate(prov(verification_policy="off", exclude_failed=True), meta(http_status=500))
    assert v["status"] == "unverified" and v["excluded"] is False


def test_basic_web_statuses():
    assert evaluate(prov(), meta())["status"] == "verified"
    assert evaluate(prov(), meta(publisher="", modified_at=None))["status"] == "partial"
    assert evaluate(prov(), meta(http_status=404))["status"] == "failed"
    assert evaluate(prov(), meta(content_hash=""))["status"] == "failed"


def test_private_origins():
    for origin in ("local", "email", "sql"):
        v = evaluate(prov(), meta(origin=origin, http_status=None, tls_verified=None, publisher=""))
        assert v["status"] == "private"


def test_internal_policy_confirms_trusted_internal_sources():
    m = meta(origin="local", http_status=None, tls_verified=None, publisher="")
    assert evaluate(prov(verification_policy="internal", trust_level="approved"), m)["status"] == "verified"
    assert evaluate(prov(verification_policy="internal", trust_level="official"), m)["status"] == "verified"
    assert evaluate(prov(verification_policy="internal", trust_level="general"), m)["status"] == "private"


def test_strict_requires_https_tls_and_known_publisher():
    p = prov(verification_policy="strict", allowed_publishers=["Example Docs"])
    assert evaluate(p, meta())["status"] == "verified"
    assert evaluate(p, meta(location="http://docs.example.com/a"))["status"] == "failed"
    assert evaluate(p, meta(tls_verified=False))["status"] == "failed"
    assert evaluate(p, meta(publisher="Someone Else"))["status"] == "failed"
    assert evaluate(prov(verification_policy="strict"), meta(publisher=""))["status"] in ("failed", "partial")


def test_strict_exclusion_only_when_enabled():
    bad = meta(location="http://x.example/a")
    assert evaluate(prov(verification_policy="strict", exclude_failed=True), bad)["excluded"] is True
    assert evaluate(prov(verification_policy="strict", exclude_failed=False), bad)["excluded"] is False


def test_corroborated_needs_two_sources():
    p = prov(verification_policy="corroborated")
    assert evaluate(p, meta(corroborating_sources=2))["status"] == "verified"
    assert evaluate(p, meta(corroborating_sources=1))["status"] == "partial"
    assert evaluate(p, meta(corroborating_sources=0))["status"] == "partial"


def test_duplicate_flag_is_reported():
    v = evaluate(prov(), meta(duplicate=True))
    assert v["checks"]["duplicate"] is True and any("copy" in r.lower() or "duplicate" in r.lower() for r in v["reasons"])


def test_result_shape_and_disclaimer():
    v = evaluate(prov(), meta())
    assert set(v) >= {"status", "checks", "reasons", "excluded", "policy", "scope"}
    assert "origin" in v["scope"].lower() and "fact" in v["scope"].lower()      # provenance != factual truth
