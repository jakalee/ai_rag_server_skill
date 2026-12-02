"""Chunking: paragraph aware packing with word-aligned overlap. Deterministic."""
from dataclasses import dataclass
from typing import List

from .parsers import Section


@dataclass
class Chunk:
    text: str
    page_section: str
    ord: int


def _hard_slices(token: str, size: int) -> List[str]:
    return [token[i:i + size] for i in range(0, len(token), size)]


def _split_long(paragraph: str, budget: int) -> List[str]:
    pieces, cur = [], ""
    for word in paragraph.split():
        if len(word) > budget:
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.extend(_hard_slices(word, budget))
            continue
        cand = word if not cur else cur + " " + word
        if len(cand) <= budget:
            cur = cand
        else:
            pieces.append(cur)
            cur = word
    if cur:
        pieces.append(cur)
    return pieces


def _overlap_tail(text: str, overlap: int) -> str:
    if overlap <= 0 or len(text) <= overlap:
        return ""
    tail = text[-overlap:]
    if " " not in tail and "\n" not in tail:
        return ""
    cut = min((i for i in (tail.find(" "), tail.find("\n")) if i >= 0))
    return tail[cut + 1:].strip()


def _pack_section(text: str, max_chars: int, overlap: int) -> List[str]:
    budget = max(1, max_chars - overlap - 1)
    pieces: List[str] = []
    for para in (p.strip() for p in text.split("\n\n")):
        if not para:
            continue
        if len(para) <= max_chars:
            pieces.append(para)
        else:
            pieces.extend(_split_long(para, budget))
    chunks, cur = [], ""
    for piece in pieces:
        cand = piece if not cur else cur + "\n\n" + piece
        if len(cand) <= max_chars:
            cur = cand
            continue
        chunks.append(cur)
        tail = _overlap_tail(cur, overlap)
        cur = tail + " " + piece if tail and len(tail) + 1 + len(piece) <= max_chars else piece
    if cur:
        chunks.append(cur)
    return chunks


def chunk_sections(sections: List[Section], max_chars: int = 800, overlap: int = 100) -> List[Chunk]:
    if max_chars < 20:
        raise ValueError("max_chars too small")
    overlap = max(0, min(overlap, max_chars // 2))
    out: List[Chunk] = []
    for sec in sections:
        for text in _pack_section(sec.text.strip(), max_chars, overlap):
            out.append(Chunk(text=text, page_section=sec.label, ord=len(out)))
    return out
