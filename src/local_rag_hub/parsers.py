"""Document parsers. Office formats use only the standard library (zip + XML); PDF and HWP are capability based."""
import csv
import html as html_lib
import importlib.util
import io
import json
import posixpath
import re
import struct
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Callable, Dict, List, Optional
from xml.etree import ElementTree as ET

from .errors import CapabilityError, ParseError, UnsupportedFormat

MAX_ZIP_UNCOMPRESSED = 300 * 1024 * 1024


@dataclass
class Section:
    label: str
    text: str


@dataclass
class ParsedDocument:
    title: str
    sections: List[Section]
    text: str
    meta: dict = field(default_factory=dict)


def _have_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


# ------------------------------------------------------------------ text helpers
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def decode_text(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    for enc in ("utf-8", "cp949"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", "replace")


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = _CTRL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _doc(title: str, sections: List[Section], meta: Optional[dict] = None) -> ParsedDocument:
    cleaned = [Section(s.label, normalize_text(s.text)) for s in sections]
    cleaned = [s for s in cleaned if s.text]
    text = "\n\n".join(s.text for s in cleaned)
    return ParsedDocument(title=normalize_text(title or ""), sections=cleaned, text=text, meta=meta or {})


# ------------------------------------------------------------------ plain formats
def _parse_txt(data: bytes, name: str) -> ParsedDocument:
    text = decode_text(data)
    return _doc("", [Section("", text)])


def _parse_md(data: bytes, name: str) -> ParsedDocument:
    text = decode_text(data)
    sections, label, buf, title = [], "", [], ""
    for line in text.split("\n"):
        m = re.match(r"^(#{1,6})\s+(.*\S)\s*#*\s*$", line)
        if m:
            if buf:
                sections.append(Section(label, "\n".join(buf)))
            label, buf = m.group(2).strip(), []
            if not title:
                title = label
        else:
            buf.append(line)
    sections.append(Section(label, "\n".join(buf)))
    return _doc(title, sections)


class _HtmlText(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "nav", "footer", "header", "aside", "svg"}
    BLOCK = {"p", "div", "br", "li", "tr", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul",
             "ol", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.in_title = False
        self.in_head = False
        self.heading = None
        self.title = ""
        self.sections: List[Section] = []
        self.label = ""
        self.buf: List[str] = []
        self.heading_buf: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "head":
            self.in_head = True
        if tag == "title":
            self.in_title = True
        if tag in self.SKIP:
            self.skip += 1
        if tag in ("h1", "h2", "h3"):
            self._flush()
            self.heading = tag
            self.heading_buf = []
        if tag in self.BLOCK:
            self.buf.append("\n")

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False
        if tag == "title":
            self.in_title = False
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == self.heading:
            self.label = " ".join("".join(self.heading_buf).split())
            self.buf.append(self.label + "\n")
            self.heading = None
        if tag in self.BLOCK:
            self.buf.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
            return
        if self.skip or self.in_head:
            return
        if self.heading:
            self.heading_buf.append(data)
        else:
            self.buf.append(data)

    def _flush(self):
        text = "".join(self.buf)
        if text.strip():
            self.sections.append(Section(self.label, text))
        self.buf = []

    def finish(self):
        self._flush()


def _parse_html(data: bytes, name: str) -> ParsedDocument:
    p = _HtmlText()
    p.feed(decode_text(data))
    p.close()
    p.finish()
    return _doc(html_lib.unescape(p.title).strip(), p.sections)


def _walk_json(obj, path="", out=None):
    out = [] if out is None else out
    if isinstance(obj, dict):
        for k, v in obj.items():
            _walk_json(v, "%s.%s" % (path, k) if path else str(k), out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _walk_json(v, "%s[%d]" % (path, i), out)
    elif obj is not None:
        out.append("%s: %s" % (path, obj))
    return out


def _parse_json(data: bytes, name: str) -> ParsedDocument:
    try:
        obj = json.loads(decode_text(data))
    except ValueError as e:
        raise ParseError("invalid JSON: %s" % e)
    title = obj.get("title") if isinstance(obj, dict) and isinstance(obj.get("title"), str) else ""
    return _doc(title, [Section("", "\n".join(_walk_json(obj)))])


def _parse_csv(data: bytes, name: str) -> ParsedDocument:
    text = decode_text(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        return _doc("", [])
    header = [h.strip() or "col%d" % i for i, h in enumerate(rows[0])]
    lines = [" | ".join("%s: %s" % (header[i] if i < len(header) else "col%d" % i, v.strip())
                        for i, v in enumerate(r) if v.strip()) for r in rows[1:]]
    return _doc("", [Section("rows", "\n".join(l for l in lines if l))])


def _parse_xml(data: bytes, name: str) -> ParsedDocument:
    if b"<!ENTITY" in data or b"<!DOCTYPE" in data and b"SYSTEM" in data:
        raise ParseError("XML with DOCTYPE/ENTITY declarations is rejected")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ParseError("invalid XML: %s" % e)
    parts = [t.strip() for t in root.itertext() if t and t.strip()]
    return _doc("", [Section("", "\n".join(parts))])


# ------------------------------------------------------------------ zip based office formats
def _open_zip(data: bytes) -> zipfile.ZipFile:
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ParseError("not a valid zip based document")
    if sum(i.file_size for i in z.infolist()) > MAX_ZIP_UNCOMPRESSED:
        raise ParseError("document expands to more than %d MB" % (MAX_ZIP_UNCOMPRESSED // 1048576))
    return z


def _read_xml(z: zipfile.ZipFile, name: str) -> ET.Element:
    raw = z.read(name)
    if b"<!ENTITY" in raw:
        raise ParseError("XML entity declarations are rejected")
    return ET.fromstring(raw)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _para_text(p: ET.Element, text_tags=("t",)) -> str:
    out = []
    for el in p.iter():
        ln = _local(el.tag)
        if ln in text_tags and el.text:
            out.append(el.text)
        elif ln == "tab":
            out.append(" ")
        elif ln in ("br", "cr"):
            out.append("\n")
    return "".join(out)


def _parse_docx(data: bytes, name: str) -> ParsedDocument:
    z = _open_zip(data)
    if "word/document.xml" not in z.namelist():
        raise ParseError("word/document.xml missing")
    root = _read_xml(z, "word/document.xml")
    sections, label, buf, title = [], "", [], ""
    for p in root.iter():
        if _local(p.tag) != "p":
            continue
        text = _para_text(p)
        style = ""
        for el in p.iter():
            if _local(el.tag) == "pStyle":
                style = next(iter(el.attrib.values()), "")
        if style.lower().startswith(("heading", "title")) and text.strip():
            if buf:
                sections.append(Section(label, "\n".join(buf)))
            label, buf = text.strip(), []
            title = title or label
        else:
            buf.append(text)
    sections.append(Section(label, "\n".join(buf)))
    return _doc(title, sections)


def _num_key(path: str):
    m = re.search(r"(\d+)\.xml$", path)
    return int(m.group(1)) if m else 0


def _parse_pptx(data: bytes, name: str) -> ParsedDocument:
    z = _open_zip(data)
    slides = sorted((n for n in z.namelist() if re.match(r"^ppt/slides/slide\d+\.xml$", n)), key=_num_key)
    if not slides:
        raise ParseError("no slides found")
    sections = []
    for i, n in enumerate(slides, 1):
        root = _read_xml(z, n)
        paras = [_para_text(p) for p in root.iter() if _local(p.tag) == "p"]
        sections.append(Section("slide %d" % i, "\n".join(paras)))
    return _doc("", sections)


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref or "")
    n = 0
    for ch in letters.group(0) if letters else "A":
        n = n * 26 + ord(ch) - 64
    return n - 1


def _parse_xlsx(data: bytes, name: str) -> ParsedDocument:
    z = _open_zip(data)
    names = z.namelist()
    shared: List[str] = []
    if "xl/sharedStrings.xml" in names:
        for si in _read_xml(z, "xl/sharedStrings.xml"):
            shared.append("".join(t.text or "" for t in si.iter() if _local(t.tag) == "t"))
    sheet_names, targets = [], {}
    if "xl/workbook.xml" in names:
        for el in _read_xml(z, "xl/workbook.xml").iter():
            if _local(el.tag) == "sheet":
                rid = next((v for k, v in el.attrib.items() if _local(k) == "id"), None)
                sheet_names.append((el.attrib.get("name", ""), rid))
    if "xl/_rels/workbook.xml.rels" in names:
        for el in _read_xml(z, "xl/_rels/workbook.xml.rels"):
            if el.attrib.get("Id") and el.attrib.get("Target"):
                tgt = el.attrib["Target"]
                targets[el.attrib["Id"]] = tgt.lstrip("/") if tgt.startswith("/") else posixpath.normpath("xl/" + tgt)
    sheet_files = sorted((n for n in names if re.match(r"^xl/worksheets/sheet\d+\.xml$", n)), key=_num_key)
    sections = []
    for idx, path in enumerate(sheet_files):
        label = "sheet %d" % (idx + 1)
        for nm, rid in sheet_names:
            if rid and targets.get(rid) == path:
                label = nm
                break
        else:
            if idx < len(sheet_names) and not targets:
                label = sheet_names[idx][0] or label
        rows = []
        for row in _read_xml(z, path).iter():
            if _local(row.tag) != "row":
                continue
            cells = {}
            for c in row:
                if _local(c.tag) != "c":
                    continue
                v = next((x.text for x in c if _local(x.tag) == "v"), None)
                t = c.attrib.get("t")
                if t == "s" and v is not None and v.isdigit() and int(v) < len(shared):
                    val = shared[int(v)]
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter() if _local(x.tag) == "t")
                else:
                    val = v or ""
                if val != "":
                    cells[_col_index(c.attrib.get("r", ""))] = val
            if cells:
                rows.append("\t".join(cells[k] for k in sorted(cells)))
        sections.append(Section(label, "\n".join(rows)))
    return _doc("", sections)


def _parse_hwpx(data: bytes, name: str) -> ParsedDocument:
    z = _open_zip(data)
    secs = sorted((n for n in z.namelist() if re.match(r"^Contents/section\d+\.xml$", n)), key=_num_key)
    if not secs:
        raise ParseError("no Contents/section*.xml found in HWPX")
    sections = []
    for n in secs:
        root = _read_xml(z, n)
        paras = [_para_text(p) for p in root.iter() if _local(p.tag) == "p"]
        sections.append(Section("section %d" % (_num_key(n) + 1), "\n".join(paras)))
    return _doc("", sections)


# ------------------------------------------------------------------ capability based formats
def _parse_pdf(data: bytes, name: str) -> ParsedDocument:
    if not _have_module("pypdf"):
        raise CapabilityError("PDF support needs the optional package 'pypdf' (pip install pypdf)", ["pypdf"])
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ParseError("encrypted PDF is not supported")
        sections = [Section("page %d" % i, page.extract_text() or "") for i, page in enumerate(reader.pages, 1)]
        title = ""
        try:
            title = (reader.metadata.title or "") if reader.metadata else ""
        except Exception:
            title = ""
    except ParseError:
        raise
    except Exception as e:
        raise ParseError("PDF could not be read: %s" % type(e).__name__)
    return _doc(title, sections)


def _parse_hwp(data: bytes, name: str) -> ParsedDocument:
    """HWP 5.x body text (experimental: plain text of paragraphs only)."""
    if not _have_module("olefile"):
        raise CapabilityError("HWP support needs the optional package 'olefile' (pip install olefile)", ["olefile"])
    import olefile
    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
        header = ole.openstream("FileHeader").read()
        flags = header[36] if len(header) > 36 else 0
        if flags & 2:
            raise ParseError("encrypted HWP documents are not supported")
        compressed = bool(flags & 1)
        streams = sorted((s for s in ole.listdir() if len(s) == 2 and s[0] == "BodyText" and s[1].startswith("Section")),
                         key=lambda s: int(re.sub(r"\D", "", s[1]) or 0))
        sections = []
        for s in streams:
            raw = ole.openstream(s).read()
            if compressed:
                raw = zlib.decompress(raw, -15)
            paras, i = [], 0
            while i + 4 <= len(raw):
                hdr = struct.unpack_from("<I", raw, i)[0]
                tag, size = hdr & 0x3FF, (hdr >> 20) & 0xFFF
                i += 4
                if size == 0xFFF:
                    size = struct.unpack_from("<I", raw, i)[0]
                    i += 4
                rec = raw[i:i + size]
                i += size
                if tag == 67:
                    txt = rec.decode("utf-16le", "ignore")
                    paras.append("".join(ch for ch in txt if ch >= " " or ch == "\n"))
            sections.append(Section("section %d" % (len(sections) + 1), "\n".join(paras)))
    except ParseError:
        raise
    except Exception as e:
        raise ParseError("HWP could not be read: %s" % type(e).__name__)
    return _doc("", sections, {"experimental": True})


_PARSERS: Dict[str, Callable[[bytes, str], ParsedDocument]] = {
    "txt": _parse_txt, "md": _parse_md, "markdown": _parse_md, "html": _parse_html, "htm": _parse_html,
    "json": _parse_json, "csv": _parse_csv, "xml": _parse_xml, "docx": _parse_docx, "pptx": _parse_pptx,
    "xlsx": _parse_xlsx, "hwpx": _parse_hwpx, "pdf": _parse_pdf, "hwp": _parse_hwp,
}
_REQUIRES = {"pdf": ["pypdf"], "hwp": ["olefile"]}


def extension_of(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def parse(name: str, data: bytes, max_bytes: Optional[int] = None) -> ParsedDocument:
    ext = extension_of(name)
    fn = _PARSERS.get(ext)
    if fn is None:
        raise UnsupportedFormat("unsupported file type: .%s" % ext if ext else "file has no extension")
    if max_bytes is not None and len(data) > max_bytes:
        raise ParseError("file is larger than the allowed %d bytes" % max_bytes)
    try:
        return fn(data, name)
    except (CapabilityError, ParseError, UnsupportedFormat):
        raise
    except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, struct.error) as e:
        raise ParseError("%s could not be parsed: %s" % (ext, type(e).__name__))


def capabilities() -> Dict[str, dict]:
    out = {}
    for ext in ("txt", "md", "html", "json", "csv", "xml", "docx", "pptx", "xlsx", "hwpx", "pdf", "hwp"):
        req = _REQUIRES.get(ext, [])
        avail = all(_have_module(m) for m in req)
        out[ext] = {"available": avail, "requires": req if not avail else [],
                    "note": "experimental: plain paragraph text only, not validated against real files here"
                    if ext == "hwp" else ("standard library parser" if not req else "optional dependency")}
    return out
